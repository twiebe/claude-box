"""Unit tests for the pure half of cb.

Everything that shells out to docker is out of scope; what is covered here is
the logic that decides *what* docker gets called with, which is the part that
used to fail silently in the zsh version.

cb has no .py extension - it is an executable on PATH - so it is loaded by path
rather than imported by name.
"""

import contextlib
import importlib.util
import io
import json
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

CB_PATH = Path(__file__).resolve().parents[1] / "bin" / "cb"


def _load_cb():
    spec = importlib.util.spec_from_loader(
        "cb", importlib.machinery.SourceFileLoader("cb", str(CB_PATH))
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cb = _load_cb()

# Two well-formed fingerprints, of no key in particular.
FINGERPRINT_A = "SHA256:" + "A" * 43
FINGERPRINT_B = "SHA256:" + "B" * 43


def setUpModule():
    """No test reads or writes the real config or state: those that care set
    their own, and the rest land here."""
    global _sandbox, _saved_env
    _sandbox = tempfile.TemporaryDirectory()
    _saved_env = {k: os.environ.get(k) for k in ("XDG_CONFIG_HOME", "XDG_STATE_HOME")}
    os.environ["XDG_CONFIG_HOME"] = os.path.join(_sandbox.name, "config")
    os.environ["XDG_STATE_HOME"] = os.path.join(_sandbox.name, "state")


def tearDownModule():
    for key, value in _saved_env.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    _sandbox.cleanup()


def isolate_config(test, path):
    """Point XDG_CONFIG_HOME at `path` for the length of `test`."""
    saved = os.environ.get("XDG_CONFIG_HOME")
    os.environ["XDG_CONFIG_HOME"] = str(path)
    test.addCleanup(
        lambda: os.environ.pop("XDG_CONFIG_HOME", None)
        if saved is None
        else os.environ.__setitem__("XDG_CONFIG_HOME", saved)
    )


class SlugTest(unittest.TestCase):
    """The slug names the container and the workspace path inside the box, so it
    has to survive being used as a hostname: [a-z0-9-] only, and neither leading
    nor trailing dashes."""

    def test_passes_through_a_plain_name(self):
        self.assertEqual(cb.slug("myrepo"), "myrepo")

    def test_lowercases(self):
        self.assertEqual(cb.slug("MyRepo"), "myrepo")

    def test_keeps_inner_dashes(self):
        self.assertEqual(cb.slug("claude-box"), "claude-box")

    def test_replaces_disallowed_characters_with_dashes(self):
        self.assertEqual(cb.slug("my_repo.git"), "my-repo-git")

    def test_collapses_runs_of_dashes(self):
        self.assertEqual(cb.slug("my___repo"), "my-repo")

    def test_trims_leading_dashes(self):
        # ~/.dotfiles must not become "-dotfiles": that is an invalid hostname
        # and reads badly as /workspaces/-dotfiles.
        self.assertEqual(cb.slug(".dotfiles"), "dotfiles")

    def test_trims_trailing_dashes(self):
        self.assertEqual(cb.slug("repo."), "repo")

    def test_falls_back_when_nothing_survives(self):
        self.assertEqual(cb.slug("..."), "box")

    def test_falls_back_on_an_empty_name(self):
        self.assertEqual(cb.slug(""), "box")


class PathHashTest(unittest.TestCase):
    """The hash tells two checkouts with the same directory name apart."""

    def test_is_eight_hex_characters(self):
        digest = cb.path_hash("/home/user/git/repo")
        self.assertEqual(len(digest), 8)
        self.assertRegex(digest, r"\A[0-9a-f]{8}\Z")

    def test_is_stable(self):
        self.assertEqual(
            cb.path_hash("/home/user/git/repo"),
            cb.path_hash("/home/user/git/repo"),
        )

    def test_differs_between_paths_with_the_same_basename(self):
        self.assertNotEqual(
            cb.path_hash("/home/user/git/repo"),
            cb.path_hash("/home/user/tmp/repo"),
        )

    def test_matches_the_zsh_implementation(self):
        # The zsh version took the first 8 characters of `shasum -a 256` over
        # $PWD. Existing containers are named with it, so cb has to agree or it
        # would start a second box for a directory that already has one.
        self.assertEqual(cb.path_hash("/home/node/git/dotfiles"), "50184199")


class ContainerNameTest(unittest.TestCase):
    def test_joins_the_prefix_slug_and_hash(self):
        name = cb.container_name("/home/user/git/My_Repo")
        self.assertEqual(name, "cb-my-repo-" + cb.path_hash("/home/user/git/My_Repo"))


class WorkspaceTest(unittest.TestCase):
    """The workspace path is what the container name and the settings file are
    hashed from, so a directory has to have one spelling however it was reached.
    On Fedora Atomic desktops /home is a symlink to /var/home, and $PWD keeps
    whichever of the two the shell went through."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.real = base / "real"
        self.real.mkdir()
        self.link = base / "link"
        self.link.symlink_to(self.real)

        self.addCleanup(os.chdir, os.getcwd())
        self.addCleanup(os.environ.pop, "PWD", None)
        os.chdir(str(self.real))

    def test_ignores_a_symlinked_pwd(self):
        os.environ["PWD"] = str(self.link)
        self.assertEqual(cb.current_workspace(), str(self.real))

    def test_entering_through_the_symlink_is_the_same_workspace(self):
        os.chdir(str(self.link))
        os.environ["PWD"] = str(self.link)
        self.assertEqual(cb.current_workspace(), str(self.real))

    def test_does_not_need_pwd(self):
        os.environ.pop("PWD", None)
        self.assertEqual(cb.current_workspace(), str(self.real))


class AdoptSettingsTest(unittest.TestCase):
    """Settings written while cb hashed the shell's spelling move to the real
    path, or the box would silently start without them."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.real = base / "var-home" / "repo"
        self.real.mkdir(parents=True)
        (base / "home").symlink_to(base / "var-home")
        self.spelled = str(base / "home" / "repo")

        state = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = str(base / "state")
        self.addCleanup(
            lambda: os.environ.pop("XDG_STATE_HOME")
            if state is None
            else os.environ.__setitem__("XDG_STATE_HOME", state)
        )
        isolate_config(self, str(base / "config"))

    def store(self, path, **settings):
        cb.save_settings(cb.settings_path(path), settings, path)

    def adopt(self):
        with contextlib.redirect_stderr(io.StringIO()):
            cb.adopt_settings()

    def test_moves_a_symlinked_spelling_to_the_real_path(self):
        self.store(self.spelled, docker=True)
        self.adopt()
        stored = cb.load_settings(cb.settings_path(str(self.real)))
        self.assertTrue(stored["docker"])
        self.assertEqual(stored["path"], str(self.real))
        self.assertFalse(os.path.exists(cb.settings_path(self.spelled)))

    def test_the_real_paths_own_settings_win(self):
        self.store(self.spelled, docker=True)
        self.store(str(self.real), docker=False)
        self.adopt()
        self.assertFalse(cb.load_settings(cb.settings_path(str(self.real)))["docker"])
        self.assertTrue(cb.load_settings(cb.settings_path(self.spelled))["docker"])

    def test_leaves_a_real_path_alone(self):
        self.store(str(self.real), docker=True)
        before = os.listdir(os.path.dirname(cb.settings_path(str(self.real))))
        self.adopt()
        self.assertEqual(
            os.listdir(os.path.dirname(cb.settings_path(str(self.real)))), before
        )

    def test_a_dry_run_changes_nothing(self):
        self.store(self.spelled, docker=True)
        cb.DRY_RUN = True
        self.addCleanup(setattr, cb, "DRY_RUN", False)
        with contextlib.redirect_stdout(io.StringIO()):
            self.adopt()
        self.assertTrue(os.path.exists(cb.settings_path(self.spelled)))
        self.assertFalse(os.path.exists(cb.settings_path(str(self.real))))


class PortableConfigTest(unittest.TestCase):
    """The config is synced between machines whose home directories differ in
    OS and user name, so paths under home are stored relative to it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        isolate_config(self, self.base / "config")
        state = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = str(self.base / "state")
        self.addCleanup(os.environ.__setitem__, "XDG_STATE_HOME", state)
        self.use_home(self.base / "Users" / "thomas")

    def use_home(self, home, spelled=None):
        """Make `home` the home directory, $HOME spelling it as `spelled`."""
        os.makedirs(home, exist_ok=True)
        saved = os.environ.get("HOME")
        os.environ["HOME"] = str(spelled or home)
        self.addCleanup(os.environ.__setitem__, "HOME", saved)
        self.home = str(home)
        return self.home

    def adopt(self):
        with contextlib.redirect_stderr(io.StringIO()):
            cb.adopt_settings()

    def test_a_path_under_home_is_stored_relative_to_it(self):
        self.assertEqual(cb.portable_path(self.home + "/src/x"), "~/src/x")
        self.assertEqual(cb.portable_path(self.home), "~")
        self.assertEqual(cb.local_path("~/src/x"), self.home + "/src/x")

    def test_a_path_elsewhere_stays_absolute(self):
        self.assertEqual(cb.portable_path("/opt/x"), "/opt/x")
        self.assertEqual(cb.portable_path(self.home + "x/y"), self.home + "x/y")
        self.assertEqual(cb.local_path("/opt/x"), "/opt/x")

    def test_a_symlinked_home_matches_both_spellings(self):
        # Bazzite: /home -> /var/home, $HOME may say either.
        real = self.base / "var" / "home" / "twiebe"
        os.makedirs(real)
        (self.base / "home").symlink_to(self.base / "var" / "home")
        self.use_home(real, spelled=self.base / "home" / "twiebe")
        self.assertEqual(cb.portable_path(str(real) + "/src/x"), "~/src/x")
        self.assertEqual(
            cb.portable_path(str(self.base / "home" / "twiebe" / "src")), "~/src"
        )
        self.assertEqual(cb.local_path("~/src"), str(real) + "/src")

    def test_the_same_checkout_finds_its_settings_on_another_machine(self):
        mac = self.home + "/src/x"
        on_mac = cb.settings_path(mac)
        cb.save_settings(on_mac, {"docker": True}, mac)
        self.assertEqual(cb.load_settings(on_mac)["path"], "~/src/x")

        linux = self.use_home(self.base / "var" / "home" / "twiebe") + "/src/x"
        self.assertEqual(cb.settings_path(linux), on_mac)
        self.assertTrue(cb.load_settings(cb.settings_path(linux))["docker"])

    def test_mount_sources_under_home_are_stored_relative_to_it(self):
        source = self.home + "/notes"
        os.makedirs(source)
        spec = cb.format_mount((source, "/workspaces/notes", True))
        self.assertEqual(spec, "~/notes:/workspaces/notes:ro")
        self.assertEqual(
            cb.parse_mount(spec, "/"), (source, "/workspaces/notes", True)
        )

    def test_settings_move_from_the_state_directory(self):
        workspace = self.home + "/src/x"
        state = self.base / "state" / "claude-box"
        os.makedirs(state / "projects")
        (state / "settings.json").write_text(
            json.dumps({"mounts": [self.home + "/notes:/n"]})
        )
        (state / "image.json").write_text(json.dumps({"rust": True}))
        old_name = cb.container_name(workspace) + ".json"
        (state / "projects" / old_name).write_text(
            json.dumps({"version": 1, "path": workspace, "docker": True,
                        "mounts": [self.home + "/lib:/l:ro"]})
        )
        (state / "speech.json").write_text("{}")

        self.adopt()

        self.assertEqual(
            cb.load_settings(cb.global_settings_path())["mounts"], ["~/notes:/n"]
        )
        self.assertEqual(cb.read_json(cb.image_state_path()), {"rust": True})
        stored = cb.load_settings(cb.settings_path(workspace))
        self.assertEqual(stored["path"], "~/src/x")
        self.assertEqual(stored["mounts"], ["~/lib:/l:ro"])
        self.assertTrue(stored["docker"])
        self.assertEqual(
            sorted(os.listdir(self.base / "config" / "claude-box" / "projects")),
            [os.path.basename(cb.settings_path(workspace))],
        )
        self.assertEqual(sorted(os.listdir(state)), ["speech.json"])

    def test_the_config_directorys_own_files_win(self):
        state = self.base / "state" / "claude-box"
        os.makedirs(state)
        (state / "image.json").write_text(json.dumps({"rust": True}))
        cb.write_json(cb.image_state_path(), {"rust": False})
        self.adopt()
        self.assertEqual(cb.read_json(cb.image_state_path()), {"rust": False})
        self.assertTrue((state / "image.json").exists())

    def test_adopting_twice_changes_nothing(self):
        workspace = self.home + "/src/x"
        cb.save_settings(cb.settings_path(workspace), {"docker": True}, workspace)
        self.adopt()
        path = cb.settings_path(workspace)
        before = (os.path.getmtime(path), Path(path).read_text())
        self.adopt()
        self.assertEqual((os.path.getmtime(path), Path(path).read_text()), before)

    def test_a_move_keeps_paths_under_home_relative(self):
        source, target = self.home + "/old", self.home + "/new"
        cb.save_settings(cb.settings_path(source), {"docker": True}, source)
        other = "/opt/other"
        cb.save_settings(
            cb.settings_path(other), {"mounts": [source + "/lib:/l"]}, other
        )
        moves = {old: (new, data) for old, new, data in cb.settings_moves(source, target)}
        new, data = moves[cb.settings_path(source)]
        self.assertEqual(new, cb.settings_path(target))
        self.assertEqual(data["path"], "~/new")
        self.assertEqual(moves[cb.settings_path(other)][1]["mounts"], ["~/new/lib:/l"])

    def test_prune_keeps_a_relative_path_that_exists(self):
        workspace = self.home + "/src/x"
        os.makedirs(workspace)
        cb.save_settings(cb.settings_path(workspace), {"docker": True}, workspace)
        with contextlib.redirect_stdout(io.StringIO()):
            cb.prune_settings()
        self.assertTrue(os.path.exists(cb.settings_path(workspace)))


class ResolveSettingsTest(unittest.TestCase):
    """Flag beats file beats default, and every answer carries where it came
    from so `cb config` can show it."""

    def test_falls_back_to_defaults(self):
        resolved = cb.resolve_settings(stored={}, overrides={})
        self.assertEqual(resolved["docker"], (False, "default"))
        self.assertEqual(resolved["force"], (False, "default"))

    def test_stored_value_wins_over_the_default(self):
        resolved = cb.resolve_settings(stored={"docker": True}, overrides={})
        self.assertEqual(resolved["docker"], (True, "file"))

    def test_flag_wins_over_the_stored_value(self):
        resolved = cb.resolve_settings(stored={"docker": True}, overrides={"docker": False})
        self.assertEqual(resolved["docker"], (False, "flag"))

    def test_an_unset_flag_does_not_override(self):
        # --docker and --no-docker share one destination; absent means None,
        # which must not read as False.
        resolved = cb.resolve_settings(stored={"docker": True}, overrides={"docker": None})
        self.assertEqual(resolved["docker"], (True, "file"))

    def test_ignores_unknown_keys_in_the_file(self):
        resolved = cb.resolve_settings(stored={"dind": True}, overrides={})
        self.assertNotIn("dind", resolved)

    def test_global_value_wins_over_the_default(self):
        resolved = cb.resolve_settings({}, {}, global_stored={"speak": True})
        self.assertEqual(resolved["speak"], (True, "global"))

    def test_directory_value_wins_over_the_global_one(self):
        resolved = cb.resolve_settings(
            {"speak": False}, {}, global_stored={"speak": True}
        )
        self.assertEqual(resolved["speak"], (False, "file"))

    def test_flag_wins_over_the_global_value(self):
        resolved = cb.resolve_settings(
            {}, {"speak": False}, global_stored={"speak": True}
        )
        self.assertEqual(resolved["speak"], (False, "flag"))


class GlobalConfigTest(unittest.TestCase):
    """`cb config --global` sets what every directory gets unless it says
    otherwise."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.workspace = str(base / "repo")
        os.makedirs(self.workspace)
        state = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = str(base / "state")
        self.addCleanup(
            lambda: os.environ.pop("XDG_STATE_HOME")
            if state is None
            else os.environ.__setitem__("XDG_STATE_HOME", state)
        )
        isolate_config(self, str(base / "config"))
        self.addCleanup(setattr, cb, "current_workspace", cb.current_workspace)
        cb.current_workspace = lambda: self.workspace

    def config(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cb.cmd_config({}, list(args))
        return out.getvalue()

    def test_set_writes_the_global_file(self):
        self.config("--global", "speak", "true")
        self.assertIs(cb.load_settings(cb.global_settings_path())["speak"], True)
        self.assertFalse(os.path.exists(cb.settings_path(self.workspace)))

    def test_a_directory_without_its_own_value_gets_the_global_one(self):
        self.config("--global", "speak", "true")
        self.assertIn("speak true (global)", self.config("speak"))
        self.assertEqual(cb.box_settings(self.workspace, {
            key: None for key in cb.SETTINGS_DEFAULTS
        })["speak"], (True, "global"))

    def test_a_directory_value_beats_the_global_one(self):
        self.config("--global", "speak", "true")
        self.config("speak", "false")
        self.assertIn("speak false (file)", self.config("speak"))

    def test_global_show_ignores_the_directory(self):
        self.config("speak", "true")
        self.assertIn("speak false (default)", self.config("--global", "speak"))

    def test_global_listing_shows_every_setting(self):
        self.config("--global", "docker", "true")
        out = self.config("--global")
        self.assertRegex(out, r"docker\s+true\s+\(global\)")
        self.assertRegex(out, r"speak\s+false\s+\(default\)")

    def test_the_directory_listing_shows_global_values(self):
        self.config("--global", "speak", "true")
        self.assertRegex(self.config(), r"speak\s+true\s+\(global\)")

    def test_global_refuses_prune(self):
        with self.assertRaises(cb.UsageError):
            self.config("--global", "--prune")


class SettingsRoundTripTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Path(self.tmp.name)

    def test_missing_file_reads_as_empty(self):
        self.assertEqual(cb.load_settings(self.store / "absent.json"), {})

    def test_unreadable_json_reads_as_empty(self):
        # A hand-edited file with a stray comma must not stop a box from
        # starting; the defaults are safe ones.
        path = self.store / "broken.json"
        path.write_text("{not json")
        self.assertEqual(cb.load_settings(path), {})

    def test_saved_settings_are_read_back(self):
        path = self.store / "box.json"
        cb.save_settings(path, {"docker": True}, workspace="/home/user/git/repo")
        self.assertEqual(cb.load_settings(path)["docker"], True)

    def test_save_records_the_workspace_for_pruning(self):
        path = self.store / "box.json"
        cb.save_settings(path, {}, workspace="/home/user/git/repo")
        self.assertEqual(cb.load_settings(path)["path"], "/home/user/git/repo")

    def test_save_merges_into_what_is_already_there(self):
        path = self.store / "box.json"
        cb.save_settings(path, {"docker": True}, workspace="/w")
        cb.save_settings(path, {"force": True}, workspace="/w")
        stored = cb.load_settings(path)
        self.assertEqual((stored["docker"], stored["force"]), (True, True))

    def test_save_ignores_unset_overrides(self):
        path = self.store / "box.json"
        cb.save_settings(path, {"docker": True}, workspace="/w")
        cb.save_settings(path, {"docker": None}, workspace="/w")
        self.assertEqual(cb.load_settings(path)["docker"], True)


class DryRunTest(unittest.TestCase):
    """--dry-run prints what would happen. A `cb config` that still writes the
    file has changed something, which is exactly what it promised not to do."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Path(self.tmp.name)
        cb.DRY_RUN = True
        self.addCleanup(setattr, cb, "DRY_RUN", False)

    def test_settings_are_not_written(self):
        path = self.store / "box.json"
        with contextlib.redirect_stdout(io.StringIO()):
            cb.save_settings(path, {"docker": True}, workspace="/w")
        self.assertFalse(path.exists())


class PickSubcommandTest(unittest.TestCase):
    """`cb` forwards its line to claude, so the first token decides whether the
    line belongs to cb at all."""

    def test_no_arguments_means_run(self):
        self.assertEqual(cb.pick_subcommand([]), ("run", []))

    def test_a_leading_subcommand_is_taken(self):
        self.assertEqual(cb.pick_subcommand(["ls", "."]), ("ls", ["."]))

    def test_anything_else_is_up_with_claude_arguments(self):
        self.assertEqual(cb.pick_subcommand(["-c"]), ("run", ["-c"]))

    def test_a_subcommand_name_later_on_the_line_belongs_to_claude(self):
        # `cb -p down` asks claude about something called down; it is not
        # a subcommand.
        self.assertEqual(cb.pick_subcommand(["-p", "down"]), ("run", ["-p", "down"]))


class LeadingFlagsTest(unittest.TestCase):
    """`cb --docker shell` is a shell with docker, not claude asked about
    "shell": cb's own flags may come before the subcommand."""

    def test_subcommand_after_a_toggle(self):
        self.assertEqual(cb.pick_subcommand(["--docker", "shell"]), ("shell", ["--docker"]))

    def test_subcommand_after_a_value_flag(self):
        self.assertEqual(
            cb.pick_subcommand(["-v", "/x", "shell"]), ("shell", ["-v", "/x"])
        )

    def test_the_value_of_a_value_flag_is_not_a_subcommand(self):
        # A directory called ls is a mount source, not the ls command.
        self.assertEqual(cb.pick_subcommand(["-v", "ls"]), ("run", ["-v", "ls"]))

    def test_a_claude_flag_still_ends_the_search(self):
        self.assertEqual(cb.pick_subcommand(["-c", "shell"]), ("run", ["-c", "shell"]))

    def test_removed_word_after_a_flag_is_refused(self):
        def started(flags, command):
            raise AssertionError("started a box for " + repr(command))

        self.addCleanup(setattr, cb, "start", cb.start)
        cb.start = started
        with self.assertRaises(cb.UsageError):
            cb.main(["--docker", "down"])

    def test_dry_run_before_exec(self):
        self.addCleanup(setattr, cb, "DRY_RUN", False)
        for name, value in (
            ("running_boxes", lambda: [("cb-a-1-abcd", "now", "/w")]),
            ("current_workspace", lambda: "/w"),
        ):
            self.addCleanup(setattr, cb, name, getattr(cb, name))
            setattr(cb, name, value)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cb.main(["--dry-run", "exec", "ls", "--dry-run"])
        line = out.getvalue().strip()
        self.assertTrue(line.startswith("+ docker exec"), line)
        self.assertTrue(line.endswith("cb-a-1-abcd ls --dry-run"), line)


class ExtractFlagsTest(unittest.TestCase):
    """cb owns a small reserved set and forwards everything else. The reserved
    flags are recognised wherever they appear, because the rest of the line
    belongs to claude and cannot be reordered around them."""

    def test_leaves_claude_arguments_alone(self):
        flags, rest = cb.extract_flags(["-c", "--model", "opus"])
        self.assertEqual(rest, ["-c", "--model", "opus"])

    def test_unset_toggles_are_none_not_false(self):
        # None means "not given" and leaves the stored setting alone; False
        # means --no-docker and overrides it.
        flags, _ = cb.extract_flags([])
        self.assertIsNone(flags["docker"])

    def test_docker_sets_the_toggle(self):
        flags, rest = cb.extract_flags(["--docker"])
        self.assertEqual((flags["docker"], rest), (True, []))

    def test_ssh_sets_the_toggle(self):
        flags, rest = cb.extract_flags(["--ssh"])
        self.assertIs(flags["ssh"], True)
        self.assertEqual(rest, [])

    def test_no_ssh_clears_the_toggle(self):
        flags, _ = cb.extract_flags(["--no-ssh"])
        self.assertIs(flags["ssh"], False)

    def test_ssh_is_unset_without_the_flag(self):
        flags, _ = cb.extract_flags([])
        self.assertIsNone(flags["ssh"])

    def test_ssh_agent_is_the_old_name_of_ssh(self):
        self.assertIs(cb.extract_flags(["--ssh-agent"])[0]["ssh"], True)
        self.assertIs(cb.extract_flags(["--no-ssh-agent"])[0]["ssh"], False)

    def test_ssh_key_collects_its_values(self):
        flags, rest = cb.extract_flags(["--ssh-key", "a.pub", "-c", "--ssh-key", "b.pub"])
        self.assertEqual((flags["ssh_keys"], rest), (["a.pub", "b.pub"], ["-c"]))

    def test_ssh_key_needs_a_value(self):
        with self.assertRaises(cb.UsageError):
            cb.extract_flags(["--ssh-key"])

    def test_gpg_sets_the_toggle(self):
        flags, rest = cb.extract_flags(["--gpg"])
        self.assertIs(flags["gpg"], True)
        self.assertEqual(rest, [])

    def test_no_gpg_clears_the_toggle(self):
        flags, _ = cb.extract_flags(["--no-gpg"])
        self.assertIs(flags["gpg"], False)

    def test_gpg_agent_is_the_old_name_of_gpg(self):
        self.assertIs(cb.extract_flags(["--gpg-agent"])[0]["gpg"], True)
        self.assertIs(cb.extract_flags(["--no-gpg-agent"])[0]["gpg"], False)

    def test_speak_sets_the_toggle(self):
        flags, rest = cb.extract_flags(["--speak"])
        self.assertEqual((flags["speak"], rest), (True, []))

    def test_no_speak_clears_the_toggle(self):
        flags, _ = cb.extract_flags(["--no-speak"])
        self.assertIs(flags["speak"], False)

    def test_speak_is_unset_without_the_flag(self):
        flags, _ = cb.extract_flags([])
        self.assertIsNone(flags["speak"])

    def test_no_docker_clears_the_toggle(self):
        flags, _ = cb.extract_flags(["--no-docker"])
        self.assertIs(flags["docker"], False)

    def test_a_reserved_flag_is_taken_from_the_middle_of_the_line(self):
        flags, rest = cb.extract_flags(["-p", "--docker", "hello"])
        self.assertEqual((flags["docker"], rest), (True, ["-p", "hello"]))

    def test_force_sets_the_toggle(self):
        flags, _ = cb.extract_flags(["--force"])
        self.assertIs(flags["force"], True)

    def test_yes_defaults_to_false(self):
        flags, _ = cb.extract_flags([])
        self.assertIs(flags["yes"], False)

    def test_yes_is_recognised(self):
        flags, rest = cb.extract_flags(["-y"])
        self.assertEqual((flags["yes"], rest), (True, []))

    def test_double_dash_ends_cb_parsing(self):
        # The escape hatch for reaching claude's own --help, and for any flag
        # cb might later want to reserve.
        flags, rest = cb.extract_flags(["--", "--docker", "--help"])
        self.assertEqual(rest, ["--docker", "--help"])
        self.assertIsNone(flags["docker"])

    def test_double_dash_does_not_undo_earlier_flags(self):
        flags, rest = cb.extract_flags(["--docker", "--", "-c"])
        self.assertEqual((flags["docker"], rest), (True, ["-c"]))

    def test_help_is_cbs_own(self):
        flags, _ = cb.extract_flags(["--help"])
        self.assertIs(flags["help"], True)

    def test_volumes_default_to_empty(self):
        flags, _ = cb.extract_flags([])
        self.assertEqual(flags["volumes"], [])

    def test_volume_takes_the_next_argument(self):
        flags, rest = cb.extract_flags(["-v", "../lib", "-c"])
        self.assertEqual((flags["volumes"], rest), (["../lib"], ["-c"]))

    def test_volume_long_form_and_repetition(self):
        flags, _ = cb.extract_flags(["--volume", "/a", "-v", "/b:ro"])
        self.assertEqual(flags["volumes"], ["/a", "/b:ro"])

    def test_volume_without_a_value_is_refused(self):
        # `cb -v` meaning claude's --version must not start a box.
        with self.assertRaises(cb.UsageError):
            cb.extract_flags(["-v"])

    def test_v_after_double_dash_is_claudes(self):
        flags, rest = cb.extract_flags(["--", "-v"])
        self.assertEqual((flags["volumes"], rest), ([], ["-v"]))

    def test_port_takes_the_next_argument_and_repeats(self):
        flags, rest = cb.extract_flags(["--port", "8080:80", "-c", "--port", "53/udp"])
        self.assertEqual((flags["ports"], rest), (["8080:80", "53/udp"], ["-c"]))

    def test_port_without_a_value_names_the_port_form(self):
        with self.assertRaisesRegex(cb.UsageError, "CONTAINER"):
            cb.extract_flags(["--port"])

    def test_p_stays_claudes_print(self):
        flags, rest = cb.extract_flags(["-p", "hi"])
        self.assertEqual((flags["ports"], rest), ([], ["-p", "hi"]))

    def test_value_of_port_is_not_a_subcommand(self):
        self.assertEqual(cb.pick_subcommand(["--port", "8080", "ls"])[0], "ls")
        self.assertEqual(cb.pick_subcommand(["--port", "ls"])[0], "run")


class FeatureFlagsTest(unittest.TestCase):
    def test_unmentioned_features_are_none(self):
        overrides, _ = cb.extract_feature_flags([])
        self.assertIsNone(overrides["rust"])

    def test_with_enables(self):
        overrides, rest = cb.extract_feature_flags(["--with-go"])
        self.assertEqual((overrides["go"], rest), (True, []))

    def test_without_disables(self):
        overrides, _ = cb.extract_feature_flags(["--without-playwright-deps"])
        self.assertIs(overrides["playwright-deps"], False)

    def test_leaves_other_arguments_alone(self):
        _, rest = cb.extract_feature_flags(["--no-cache", "--without-go"])
        self.assertEqual(rest, ["--no-cache"])


class ResolveFeaturesTest(unittest.TestCase):
    """Features are a property of the one shared image. Everything is off by
    default, including features added later, so a toolchain is only there when
    asked for - and a bare `docker build` in image/ produces the
    same lean image."""

    def test_everything_defaults_to_off(self):
        features = cb.resolve_features(stored={}, overrides={})
        self.assertEqual(set(features), set(cb.IMAGE_FEATURES))
        self.assertFalse(any(features.values()))

    def test_dockerfile_defaults_match(self):
        dockerfile = (CB_PATH.parents[1] / "image" / "Dockerfile").read_text()
        for feature in cb.IMAGE_FEATURES:
            arg = "WITH_" + feature.upper().replace("-", "_")
            self.assertIn("ARG {}=0".format(arg), dockerfile)
            self.assertNotIn("ARG {}=1".format(arg), dockerfile)

    def test_stored_answer_is_remembered(self):
        features = cb.resolve_features(stored={"go": False}, overrides={})
        self.assertIs(features["go"], False)

    def test_flag_beats_the_stored_answer(self):
        features = cb.resolve_features(stored={"go": False}, overrides={"go": True})
        self.assertIs(features["go"], True)

    def test_sqlx_is_no_feature_of_its_own(self):
        # sqlx-cli comes with rust. A stored "sqlx" decides nothing.
        self.assertNotIn("sqlx", cb.IMAGE_FEATURES)
        features = cb.resolve_features(stored={"sqlx": True}, overrides={})
        self.assertNotIn("sqlx", features)

    def test_a_sqlx_flag_says_where_it_went(self):
        for flag in ("--with-sqlx", "--without-sqlx"):
            with self.assertRaisesRegex(cb.UsageError, "part of rust"):
                cb.extract_feature_flags([flag])

    def test_an_old_label_with_sqlx_still_reads(self):
        self.assertEqual(cb.parse_feature_label("rust=1,sqlx=1"), {"rust": True})


class FeatureLabelTest(unittest.TestCase):
    """The image carries its own feature set, so `docker inspect` answers what
    an image has even when the state file is gone."""

    def test_round_trips(self):
        features = cb.resolve_features(stored={"go": False}, overrides={})
        self.assertEqual(cb.parse_feature_label(cb.feature_label(features)), features)

    def test_reads_the_written_form(self):
        parsed = cb.parse_feature_label("rust=1,go=0")
        self.assertEqual(parsed, {"rust": True, "go": False})

    def test_a_missing_label_is_empty(self):
        self.assertEqual(cb.parse_feature_label(""), {})
        self.assertEqual(cb.parse_feature_label(None), {})

    def test_ignores_unknown_and_malformed_entries(self):
        parsed = cb.parse_feature_label("rust=1,nonsense,zig=1")
        self.assertEqual(parsed, {"rust": True})


class FeatureBuildArgsTest(unittest.TestCase):
    def test_renders_one_arg_per_feature(self):
        args = cb.feature_build_args({"rust": True, "go": False})
        self.assertEqual(args, ["WITH_GO=0", "WITH_RUST=1"])


class ParseVersionTest(unittest.TestCase):
    """Each toolchain announces its newest release in a shape of its own. The
    fetch is out of scope; what is covered is reading the answer, and surviving
    one that does not arrive or does not look the way it should."""

    def test_reads_uv_from_pypi(self):
        self.assertEqual(cb.parse_uv_version({"info": {"version": "0.12.1"}}), "0.12.1")

    def test_reads_go_from_the_download_index(self):
        payload = [
            {"version": "go1.26.5", "stable": True},
            {"version": "go1.25.9", "stable": True},
        ]
        # The tag is golang:<version>-trixie, so the "go" prefix has to come off.
        self.assertEqual(cb.parse_go_version(payload), "1.26.5")

    def test_skips_an_unstable_go_release(self):
        payload = [
            {"version": "go1.27rc1", "stable": False},
            {"version": "go1.26.5", "stable": True},
        ]
        self.assertEqual(cb.parse_go_version(payload), "1.26.5")

    def test_reads_tofu_from_its_latest_release(self):
        # The tag is <version>-minimal, so the "v" has to come off.
        self.assertEqual(cb.parse_github_release({"tag_name": "v1.12.6"}), "1.12.6")

    def test_reads_kubectl_from_its_latest_release(self):
        # The Dockerfile adds the "v" back for registry.k8s.io/kubectl, so the
        # stored version stays comparable with the other toolchains.
        self.assertEqual(cb.parse_github_release({"tag_name": "v1.37.1"}), "1.37.1")
        self.assertIn("kubectl", cb.TOOLCHAINS)

    def test_reads_cds_from_the_go_module_proxy(self):
        # Not GitHub's latest release: that stopped at 0.54.1, too old for a
        # current server. The Dockerfile puts the "v" back for the git tag.
        payload = {"Version": "v0.57.0", "Time": "2026-04-15T10:02:59Z"}
        self.assertEqual(cb.parse_go_proxy_version(payload), "0.57.0")
        self.assertIn("proxy.golang.org", cb.TOOLCHAINS["cds"][1])

    def test_reads_task_from_the_go_module_proxy(self):
        payload = {"Version": "v3.54.0", "Time": "2026-10-01T20:21:39Z"}
        self.assertEqual(cb.parse_go_proxy_version(payload), "3.54.0")
        self.assertIn("task", cb.TOOLCHAINS)

    def test_nothing_arrived(self):
        for parse in (
            cb.parse_uv_version,
            cb.parse_go_version,
            cb.parse_go_proxy_version,
            cb.parse_github_release,
        ):
            self.assertIsNone(parse(None))

    def test_something_unexpected_arrived(self):
        # A lookup that answers HTML, an error document, or a renamed field must
        # leave the pinned default in the Dockerfile standing.
        for parse, junk in (
            (cb.parse_uv_version, {"message": "Not Found"}),
            (cb.parse_go_version, []),
            (cb.parse_go_version, [{"stable": False}]),
            (cb.parse_github_release, {"tag_name": ""}),
            (cb.parse_go_proxy_version, {"Version": ""}),
        ):
            self.assertIsNone(parse(junk))


class BuildEnvTest(unittest.TestCase):
    """The Dockerfile cannot be built by the classic builder, and the failure it
    gets there lands at a COPY near the end - after the Rust toolchain, the
    sqlx-cli build and the Playwright layer."""

    def test_asks_for_buildkit(self):
        self.assertEqual(cb.build_env()["DOCKER_BUILDKIT"], "1")

    def test_overrides_an_explicit_refusal(self):
        # A DOCKER_BUILDKIT=0 exported for some other project would otherwise
        # buy a twenty-minute build that was never going to work.
        self.addCleanup(os.environ.pop, "DOCKER_BUILDKIT", None)
        os.environ["DOCKER_BUILDKIT"] = "0"
        self.assertEqual(cb.build_env()["DOCKER_BUILDKIT"], "1")

    def test_keeps_the_rest_of_the_environment(self):
        # docker needs PATH, HOME and DOCKER_HOST like any other command.
        self.addCleanup(os.environ.pop, "CB_TEST_MARKER", None)
        os.environ["CB_TEST_MARKER"] = "kept"
        self.assertEqual(cb.build_env()["CB_TEST_MARKER"], "kept")


class VersionLabelTest(unittest.TestCase):
    """The image records what it was built with, so `cb config` can answer "what
    uv is in the box" without running it - and still answer after the state file
    is gone."""

    def test_reads_the_written_form(self):
        parsed = cb.parse_version_label("claude=2.1.267,go=1.27.1,uv=0.12.12")
        self.assertEqual(parsed, {"claude": "2.1.267", "go": "1.27.1", "uv": "0.12.12"})

    def test_a_missing_label_is_empty(self):
        self.assertEqual(cb.parse_version_label(""), {})
        self.assertEqual(cb.parse_version_label(None), {})

    def test_ignores_unknown_and_empty_entries(self):
        # An image predating a toolchain leaves its ARG expanding to nothing.
        parsed = cb.parse_version_label("go=1.27.1,zig=0.14.0,tofu=,nonsense")
        self.assertEqual(parsed, {"go": "1.27.1"})


class VersionBuildArgsTest(unittest.TestCase):
    def test_renders_the_arg_each_toolchain_is_pinned_by(self):
        args = cb.version_build_args({"go": "1.26.5", "uv": "0.12.1"})
        self.assertEqual(args, ["GO_VERSION=1.26.5", "UV_VERSION=0.12.1"])

    def test_ignores_a_toolchain_it_knows_nothing_about(self):
        self.assertEqual(cb.version_build_args({"zig": "0.14.0"}), [])

    def test_renders_nothing_when_nothing_was_resolved(self):
        # No --build-arg means the Dockerfile's own pin applies.
        self.assertEqual(cb.version_build_args({}), [])


class StoredVersionsTest(unittest.TestCase):
    """What the last build settled on. Read back so `cb update-claude` rebuilds
    against the same toolchains and stays a one-layer update."""

    def test_reads_what_was_remembered(self):
        self.assertEqual(
            cb.stored_versions({"versions": {"go": "1.26.5"}}), {"go": "1.26.5"}
        )

    def test_a_file_without_versions_reads_as_empty(self):
        self.assertEqual(cb.stored_versions({"rust": True}), {})

    def test_a_hand_mangled_versions_key_reads_as_empty(self):
        self.assertEqual(cb.stored_versions({"versions": "1.26.5"}), {})

    def test_drops_an_unknown_toolchain(self):
        self.assertEqual(cb.stored_versions({"versions": {"zig": "0.14.0"}}), {})

    def test_drops_an_empty_value(self):
        self.assertEqual(cb.stored_versions({"versions": {"go": None}}), {})


class RefreshVersionsTest(unittest.TestCase):
    """A lookup that fails must not throw away the version the image already
    has - that would silently roll a toolchain back to the Dockerfile's pin."""

    def setUp(self):
        self.addCleanup(setattr, cb, "latest_versions", cb.latest_versions)

    def test_takes_what_upstream_answers(self):
        cb.latest_versions = lambda: {"go": "1.27.0"}
        self.assertEqual(cb.refresh_versions({"versions": {"go": "1.26.5"}})["go"], "1.27.0")

    def test_keeps_what_was_remembered_when_a_lookup_fails(self):
        cb.latest_versions = lambda: {}
        self.assertEqual(cb.refresh_versions({"versions": {"go": "1.26.5"}})["go"], "1.26.5")

    def test_keeps_the_others_when_only_one_lookup_answers(self):
        cb.latest_versions = lambda: {"uv": "0.13.0"}
        refreshed = cb.refresh_versions({"versions": {"go": "1.26.5", "uv": "0.12.1"}})
        self.assertEqual(refreshed, {"go": "1.26.5", "uv": "0.13.0"})


class ImageBuildTest(unittest.TestCase):
    """Two images: claude-box:base holds everything but claude-code, and
    claude-box:latest is base plus one npm install. update-claude only ever
    builds the second, so nothing that happened to the build cache of the first
    can make it rebuild Rust or Playwright.

    The docker commands are recorded rather than run.
    """

    def setUp(self):
        self.builds = []
        self.images = {cb.BASE_IMAGE, cb.CB_IMAGE}
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        state = Path(self.tmp.name) / "image.json"
        state.write_text('{"rust": false, "versions": {"go": "1.26.5"}}')

        def record(argv, env=None, quiet=False, check=True):
            self.builds.append(list(argv))
            return 0

        for name, value in (
            ("image_state_path", lambda: str(state)),
            ("image_exists", lambda image=cb.CB_IMAGE: image in self.images),
            ("latest_versions", lambda: {"go": "9.9.9"}),
            ("claude_version", lambda: "2.0.0"),
            ("run", record),
        ):
            self.addCleanup(setattr, cb, name, getattr(cb, name))
            setattr(cb, name, value)

    def quietly(self, function, *args):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return function(*args)

    def tags(self):
        return [flag_values(argv, "--tag") for argv in self.builds]

    def test_build_image_builds_base_then_claude(self):
        cb.build_image({"rust": True}, {"go": "1.26.5"})
        self.assertEqual(self.tags(), [[cb.BASE_IMAGE], [cb.CB_IMAGE]])

    def test_the_base_build_knows_nothing_of_claude(self):
        cb.build_image({"rust": True}, {"go": "1.26.5"})
        base = self.builds[0]
        self.assertEqual(flag_values(base, "--file"), [])
        self.assertFalse(any(a.startswith("CLAUDE_CODE_VERSION=") for a in base))
        self.assertIn("GO_VERSION=1.26.5", flag_values(base, "--build-arg"))

    def test_the_claude_build_starts_from_base(self):
        cb.build_image({"rust": True}, {})
        claude = self.builds[1]
        self.assertEqual(flag_values(claude, "--file"), [cb.CLAUDE_DOCKERFILE])
        self.assertIn("CLAUDE_CODE_VERSION=2.0.0", flag_values(claude, "--build-arg"))
        self.assertIn("BASE_IMAGE=" + cb.BASE_IMAGE, flag_values(claude, "--build-arg"))

    def test_no_cache_applies_to_the_base(self):
        cb.build_image({}, {}, no_cache=True)
        self.assertIn("--no-cache", self.builds[0])

    def test_update_claude_builds_only_the_claude_layer(self):
        self.quietly(cb.cmd_update_claude, {"yes": False}, [])
        self.assertEqual(self.tags(), [[cb.CB_IMAGE]])
        self.assertEqual(flag_values(self.builds[0], "--file"), [cb.CLAUDE_DOCKERFILE])

    def test_update_claude_without_a_base_refuses(self):
        # Building the base here would be exactly the rebuild this command
        # exists to avoid.
        self.images = {cb.CB_IMAGE}
        with self.assertRaises(cb.CbError):
            self.quietly(cb.cmd_update_claude, {"yes": False}, [])
        self.assertEqual(self.builds, [])

    def test_ensure_image_leaves_a_complete_pair_alone(self):
        self.quietly(cb.ensure_image)
        self.assertEqual(self.builds, [])

    def test_ensure_image_builds_both_without_a_base(self):
        # Also the upgrade path: an install from before the split has only
        # claude-box:latest.
        self.images = {cb.CB_IMAGE}
        self.quietly(cb.ensure_image)
        self.assertEqual(self.tags(), [[cb.BASE_IMAGE], [cb.CB_IMAGE]])
        self.assertIn("GO_VERSION=9.9.9", flag_values(self.builds[0], "--build-arg"))

    def test_ensure_image_builds_only_claude_when_base_is_there(self):
        self.images = {cb.BASE_IMAGE}
        self.quietly(cb.ensure_image)
        self.assertEqual(self.tags(), [[cb.CB_IMAGE]])


class ImageConfigTest(unittest.TestCase):
    """`cb image-config` reads and writes image.json and builds nothing."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "image.json"
        self.state.write_text('{"tofu": false, "versions": {"go": "1.26.5"}}')
        self.built = {feature: True for feature in cb.IMAGE_FEATURES}

        def no_build(*args, **kwargs):
            raise AssertionError("image-config must not build")

        for name, value in (
            ("image_state_path", lambda: str(self.state)),
            ("image_features", lambda: self.built),
            ("run", no_build),
        ):
            self.addCleanup(setattr, cb, name, getattr(cb, name))
            setattr(cb, name, value)

    def image_config(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cb.cmd_image_config({"yes": False}, list(args))
        return out.getvalue()

    def stored(self):
        return cb.read_json(str(self.state))

    def test_lists_every_feature_with_its_source(self):
        out = self.image_config()
        self.assertIn("tofu", out)
        self.assertRegex(out, r"tofu\s+false\s+\(file\)")
        self.assertRegex(out, r"rust\s+false\s+\(default\)")
        self.assertIn("go 1.26.5", out)

    def test_flags_a_feature_the_image_disagrees_with(self):
        self.built["rust"] = False
        out = self.image_config("tofu")
        self.assertIn("image has true", out)
        self.assertNotIn("image has", self.image_config("rust"))

    def test_set_keeps_versions_and_other_features(self):
        self.image_config("rust", "false")
        self.assertEqual(
            self.stored(),
            {"tofu": False, "rust": False, "versions": {"go": "1.26.5"}},
        )

    def test_refuses_sqlx_and_says_where_it_went(self):
        with self.assertRaisesRegex(cb.UsageError, "part of rust"):
            self.image_config("sqlx", "true")
        self.assertNotIn("sqlx", self.stored())

    def test_drops_a_stored_sqlx_on_the_next_write(self):
        self.state.write_text('{"rust": true, "sqlx": true}')
        self.image_config("tofu", "true")
        self.assertEqual(self.stored(), {"rust": True, "tofu": True})

    def test_refuses_unknown_feature_and_bad_value(self):
        with self.assertRaises(cb.UsageError):
            self.image_config("cobol", "true")
        with self.assertRaises(cb.UsageError):
            self.image_config("rust", "yes")

    def test_rebuild_image_uses_what_was_set(self):
        self.image_config("playwright-deps", "false")
        features = cb.resolve_features(self.stored(), {})
        self.assertFalse(features["playwright-deps"])
        self.assertFalse(features["tofu"])


class ImageVersionsTest(unittest.TestCase):
    def test_claude_comes_from_its_own_label(self):
        labels = {cb.VERSION_LABEL: "go=1.26.5,uv=0.1", cb.CLAUDE_LABEL: "2.0.0"}
        self.addCleanup(setattr, cb, "image_label", cb.image_label)
        cb.image_label = lambda name, image=cb.CB_IMAGE: labels.get(name)
        self.assertEqual(
            cb.image_versions(), {"go": "1.26.5", "uv": "0.1", "claude": "2.0.0"}
        )


class IsEnabledTest(unittest.TestCase):
    """A box bind-mounts the directory it starts in and hands it to an agent
    with permissions loosened, so the gate is what stops a stray cd from
    exposing $HOME. Directories opt in through a tag file."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.root = self.base / "git"
        self.repo = self.root / "repo"
        (self.repo / ".git").mkdir(parents=True)
        self.plain = self.root / "plain"
        self.plain.mkdir()

    def tag(self, where, mode):
        (where / cb.TAG_FILE).write_text(mode + "\n")

    def test_no_tag_anywhere_is_refused(self):
        self.assertFalse(cb.is_enabled(str(self.repo)))

    def test_all_enables_the_directory_itself(self):
        self.tag(self.root, "all")
        self.assertTrue(cb.is_enabled(str(self.root)))

    def test_all_enables_any_directory_below(self):
        self.tag(self.root, "all")
        deep = self.plain / "a" / "b"
        deep.mkdir(parents=True)
        self.assertTrue(cb.is_enabled(str(deep)))

    def test_git_enables_a_checkout_below(self):
        self.tag(self.root, "git")
        self.assertTrue(cb.is_enabled(str(self.repo)))

    def test_git_refuses_a_directory_without_git(self):
        self.tag(self.root, "git")
        self.assertFalse(cb.is_enabled(str(self.plain)))

    def test_git_refuses_a_subdirectory_of_a_checkout(self):
        self.tag(self.root, "git")
        sub = self.repo / "src"
        sub.mkdir()
        self.assertFalse(cb.is_enabled(str(sub)))

    def test_git_accepts_a_worktree_with_a_git_file(self):
        self.tag(self.root, "git")
        worktree = self.root / "worktree"
        worktree.mkdir()
        (worktree / ".git").write_text("gitdir: /somewhere\n")
        self.assertTrue(cb.is_enabled(str(worktree)))

    def test_the_nearest_tag_wins(self):
        self.tag(self.base, "all")
        self.tag(self.root, "git")
        self.assertFalse(cb.is_enabled(str(self.plain)))
        self.assertTrue(cb.is_enabled(str(self.base)))

    def test_disable_overrides_a_tag_further_up(self):
        self.tag(self.base, "all")
        self.tag(self.root, "disable")
        self.assertFalse(cb.is_enabled(str(self.repo)))
        self.assertTrue(cb.is_enabled(str(self.base)))

    def test_a_tag_below_disable_enables_again(self):
        self.tag(self.base, "disable")
        self.tag(self.root, "git")
        self.assertTrue(cb.is_enabled(str(self.repo)))

    def test_a_tag_below_does_not_reach_up(self):
        self.tag(self.repo, "all")
        self.assertFalse(cb.is_enabled(str(self.root)))

    def _symlinked_checkout(self):
        elsewhere = self.base / "elsewhere"
        (elsewhere / "repo" / ".git").mkdir(parents=True)
        home = self.base / "home"
        home.mkdir()
        (home / "git").symlink_to(elsewhere)
        return home, elsewhere

    def test_a_tag_above_a_symlink_does_not_reach_its_real_directory(self):
        # The symlink must not carry an enabled tree's permission to whatever it
        # points at.
        home, _ = self._symlinked_checkout()
        self.tag(home, "git")
        self.assertFalse(cb.is_enabled(str(home / "git" / "repo")))

    def test_a_tag_above_the_real_directory_governs_the_symlink(self):
        home, elsewhere = self._symlinked_checkout()
        self.tag(elsewhere, "git")
        self.assertTrue(cb.is_enabled(str(home / "git" / "repo")))

    def test_an_unknown_mode_is_an_error(self):
        self.tag(self.root, "everything")
        with self.assertRaises(cb.UsageError):
            cb.is_enabled(str(self.repo))


class EnableCommandTest(unittest.TestCase):
    """cb enable, disable and enabled write, remove and read the tag."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.addCleanup(setattr, cb, "current_workspace", cb.current_workspace)
        cb.current_workspace = lambda: str(self.base)

    def run_quietly(self, command, args):
        with contextlib.redirect_stdout(io.StringIO()):
            return command({}, args)

    def test_enable_defaults_to_the_current_directory(self):
        self.run_quietly(cb.cmd_enable, ["all"])
        self.assertEqual((self.base / cb.TAG_FILE).read_text(), "all\n")

    def test_enable_takes_a_directory_relative_to_here(self):
        (self.base / "sub").mkdir()
        self.run_quietly(cb.cmd_enable, ["git", "sub"])
        self.assertEqual((self.base / "sub" / cb.TAG_FILE).read_text(), "git\n")

    def test_enable_overwrites_the_mode(self):
        self.run_quietly(cb.cmd_enable, ["all"])
        self.run_quietly(cb.cmd_enable, ["git"])
        self.assertEqual((self.base / cb.TAG_FILE).read_text(), "git\n")

    def test_enable_needs_a_known_mode(self):
        for args in ([], ["some"], ["disable"], ["all", "a", "b"]):
            with self.assertRaises(cb.UsageError):
                cb.cmd_enable({}, args)

    def test_enable_refuses_a_missing_directory(self):
        with self.assertRaises(cb.CbError):
            cb.cmd_enable({}, ["all", "absent"])

    def test_disable_writes_a_disable_tag(self):
        self.run_quietly(cb.cmd_enable, ["all"])
        (self.base / "sub").mkdir()
        self.run_quietly(cb.cmd_disable, ["sub"])
        self.assertEqual((self.base / "sub" / cb.TAG_FILE).read_text(), "disable\n")
        self.assertFalse(cb.is_enabled(str(self.base / "sub")))

    def test_untag_removes_the_tag(self):
        self.run_quietly(cb.cmd_enable, ["all"])
        self.run_quietly(cb.cmd_untag, [])
        self.assertFalse((self.base / cb.TAG_FILE).exists())

    def test_untag_leaves_a_parent_tag_alone(self):
        self.run_quietly(cb.cmd_enable, ["all"])
        (self.base / "sub").mkdir()
        with self.assertRaises(cb.CbError):
            cb.cmd_untag({}, ["sub"])
        self.assertTrue((self.base / cb.TAG_FILE).exists())

    def test_enabled_exits_by_the_answer(self):
        self.assertEqual(self.run_quietly(cb.cmd_enabled, []), 1)
        self.run_quietly(cb.cmd_enable, ["all"])
        self.assertEqual(self.run_quietly(cb.cmd_enabled, []), 0)

    def test_the_words_are_subcommands(self):
        for word in ("enable", "disable", "untag", "enabled"):
            self.assertEqual(cb.pick_subcommand([word])[0], word)


def flag_values(argv, flag):
    """Every value that follows `flag` in `argv`.

    `--label` and `--mount` appear several times in one command line, so asking
    for "the" value would hide exactly the case worth asserting on.
    """
    return [argv[i + 1] for i, arg in enumerate(argv[:-1]) if arg == flag]


class WorkspaceFolderTest(unittest.TestCase):
    """The checkout is mounted at a path unique per repo: everything Claude
    keys by project - transcripts, memory, permissions, prompt history - is
    keyed by this path, so a fixed /workspace would make every box one
    project."""

    def test_is_the_slug_under_workspaces(self):
        self.assertEqual(cb.workspace_folder("/home/u/git/My_Repo"), "/workspaces/my-repo")

    def test_carries_no_hash(self):
        # It shows up in the prompt and in every path Claude prints, so it stays
        # readable; two repos with the same directory name share one identity.
        self.assertEqual(cb.workspace_folder("/home/u/tmp/repo"), "/workspaces/repo")


class ResolvePathTest(unittest.TestCase):
    def test_resolves_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            (base / "real").mkdir()
            (base / "link").symlink_to(base / "real")
            self.assertEqual(cb.resolve_path("link/x", str(base)), str(base / "real" / "x"))

    def test_joins_a_relative_path_onto_the_base(self):
        self.assertEqual(cb.resolve_path("../data", "/nowhere/u/repo"), "/nowhere/u/data")

    def test_keeps_an_absolute_path(self):
        self.assertEqual(cb.resolve_path("/nowhere/x/", "/nowhere/u/repo"), "/nowhere/x")

    def test_expands_the_home_directory(self):
        self.assertEqual(
            cb.resolve_path("~/data", "/w"),
            os.path.join(os.path.realpath(os.path.expanduser("~")), "data"),
        )


class ParseMountTest(unittest.TestCase):
    """SRC[:DST][:ro|rw], with DST defaulting to the way the workspace itself is
    placed: /workspaces/<slug of the basename>."""

    WS = "/nowhere/u/repo"

    def test_source_only_lands_next_to_the_workspace(self):
        self.assertEqual(
            cb.parse_mount("/nowhere/u/My_Lib", self.WS),
            ("/nowhere/u/My_Lib", "/workspaces/my-lib", False),
        )

    def test_relative_source_is_resolved_against_the_workspace(self):
        self.assertEqual(cb.parse_mount("../lib", self.WS)[0], "/nowhere/u/lib")

    def test_explicit_target(self):
        self.assertEqual(
            cb.parse_mount("/data:/mnt/data", self.WS), ("/data", "/mnt/data", False)
        )

    def test_read_only_without_target(self):
        self.assertEqual(
            cb.parse_mount("/data:ro", self.WS), ("/data", "/workspaces/data", True)
        )

    def test_read_only_with_target(self):
        self.assertEqual(
            cb.parse_mount("/data:/mnt/d:ro", self.WS), ("/data", "/mnt/d", True)
        )

    def test_rw_is_accepted_and_is_the_default(self):
        self.assertEqual(cb.parse_mount("/data:rw", self.WS)[2], False)

    def test_refuses_a_relative_target(self):
        with self.assertRaises(cb.UsageError):
            cb.parse_mount("/data:mnt", self.WS)

    def test_refuses_an_empty_target(self):
        with self.assertRaises(cb.UsageError):
            cb.parse_mount("/data:", self.WS)

    def test_refuses_an_empty_source(self):
        with self.assertRaises(cb.UsageError):
            cb.parse_mount(":/mnt", self.WS)

    def test_refuses_too_many_parts(self):
        with self.assertRaises(cb.UsageError):
            cb.parse_mount("/a:/b:/c", self.WS)

    def test_refuses_a_comma(self):
        # docker reads --mount as CSV.
        with self.assertRaises(cb.UsageError):
            cb.parse_mount("/a,b", self.WS)

    def test_round_trips_through_format(self):
        mount = ("/data", "/mnt/d", True)
        self.assertEqual(cb.parse_mount(cb.format_mount(mount), "/"), mount)


class MountValueTest(unittest.TestCase):
    def test_bind(self):
        self.assertEqual(
            cb.mount_value(("/a", "/b", False)), "type=bind,source=/a,target=/b"
        )

    def test_read_only(self):
        self.assertEqual(
            cb.mount_value(("/a", "/b", True)), "type=bind,source=/a,target=/b,readonly"
        )


class MergeMountsTest(unittest.TestCase):
    def test_keeps_both_lists(self):
        merged = cb.merge_mounts([("/a", "/x", False)], [("/b", "/y", False)])
        self.assertEqual(merged, [("/a", "/x", False), ("/b", "/y", False)])

    def test_a_run_mount_replaces_a_persistent_one_on_the_same_target(self):
        merged = cb.merge_mounts([("/a", "/x", False)], [("/a", "/x", True)])
        self.assertEqual(merged, [("/a", "/x", True)])

    def test_two_run_mounts_on_one_target_are_refused(self):
        with self.assertRaises(cb.UsageError):
            cb.merge_mounts([], [("/a", "/x", False), ("/b", "/x", False)])


class CheckTargetsTest(unittest.TestCase):
    WS = "/home/u/git/repo"

    def check(self, target):
        cb.check_targets([("/src", target, False)], cb.fixed_targets(self.WS))

    def test_accepts_a_sibling_of_the_workspace(self):
        self.check("/workspaces/other")

    def test_refuses_the_workspace_folder(self):
        with self.assertRaises(cb.UsageError):
            self.check("/workspaces/repo")

    def test_refuses_a_path_inside_a_fixed_target(self):
        with self.assertRaises(cb.UsageError):
            self.check("/home/node/.claude/skills")

    def test_refuses_a_path_above_a_fixed_target(self):
        # Mounting over /home/node would hide ~/.claude and the browser cache.
        with self.assertRaises(cb.UsageError):
            self.check("/home/node")

    def test_a_shared_prefix_is_not_nesting(self):
        self.check("/commandhistory-extra")


class RequireSourcesTest(unittest.TestCase):
    def test_accepts_an_existing_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            cb.require_sources([(tmp, "/x", False)])

    def test_refuses_a_missing_source(self):
        with self.assertRaises(cb.CbError):
            cb.require_sources([("/does/not/exist", "/x", False)])


class HistoryVolumeTest(unittest.TestCase):
    def test_is_named_after_the_path_hash(self):
        self.assertEqual(cb.history_volume("/w"), "cb-history-" + cb.path_hash("/w"))

    def test_differs_between_checkouts_with_the_same_name(self):
        self.assertNotEqual(
            cb.history_volume("/home/u/git/repo"), cb.history_volume("/home/u/tmp/repo")
        )


class EnsureHistoryVolumeTest(unittest.TestCase):
    """podman refuses `volume create` on a name it has, so cb asks first."""

    def ensure(self, inspected):
        ran = []
        for name, value in (
            ("capture", lambda argv: inspected),
            ("run", lambda argv, **kwargs: ran.append(argv)),
        ):
            self.addCleanup(setattr, cb, name, getattr(cb, name))
            setattr(cb, name, value)
        cb.ensure_history_volume("/w")
        return ran

    def test_creates_a_missing_volume_with_its_folder_label(self):
        ran = self.ensure(None)
        self.assertEqual(ran[0][:3], ["docker", "volume", "create"])
        self.assertIn("{}=/w".format(cb.FOLDER_LABEL), ran[0])
        self.assertEqual(ran[0][-1], cb.history_volume("/w"))

    def test_leaves_an_existing_volume_alone(self):
        self.assertEqual(self.ensure("[{}]"), [])

    def test_scratch_volume_is_labelled_the_same_way(self):
        ran = []
        for name, value in (
            ("capture", lambda argv: None),
            ("run", lambda argv, **kwargs: ran.append(argv)),
        ):
            self.addCleanup(setattr, cb, name, getattr(cb, name))
            setattr(cb, name, value)
        cb.ensure_scratch_volume("/w")
        self.assertIn("{}=/w".format(cb.FOLDER_LABEL), ran[0])
        self.assertEqual(ran[0][-1], "cb-scratch-" + cb.path_hash("/w"))


class ContainerEnvTest(unittest.TestCase):
    """Baked in at creation time, so a later bare `cb` brings the box back up
    the way it was made."""

    def setUp(self):
        for name in cb.PASSTHROUGH_ENV:
            self.addCleanup(os.environ.pop, name, None)
            os.environ.pop(name, None)

    def test_spells_dind_the_way_the_shell_script_reads_it(self):
        # cb-dockerd tests `[ "$CB_DIND" = true ]`.
        self.assertEqual(cb.container_env(docker=True)["CB_DIND"], "true")

    def test_says_false_without_docker(self):
        self.assertEqual(cb.container_env(docker=False)["CB_DIND"], "false")

    def test_points_claude_at_the_shared_config(self):
        self.assertEqual(
            cb.container_env(docker=False)["CLAUDE_CONFIG_DIR"], cb.BOX_CLAUDE_DIR
        )

    def test_keeps_playwright_from_deleting_other_boxes_browsers(self):
        self.assertEqual(
            cb.container_env(docker=False)["PLAYWRIGHT_SKIP_BROWSER_GC"], "1"
        )

    def test_passes_the_hosts_terminal_through(self):
        os.environ["TERM_PROGRAM"] = "ghostty"
        self.assertEqual(cb.container_env(docker=False)["TERM_PROGRAM"], "ghostty")

    def test_omits_a_host_variable_that_is_not_set(self):
        # ${localEnv:} used to hand over an empty value, which reads as "set to
        # nothing" rather than "unset" to anything probing it.
        self.assertNotIn("TERM_PROGRAM", cb.container_env(docker=False))


class RunArgvTest(unittest.TestCase):
    """One box per run: docker run --rm, the command in the foreground."""

    def setUp(self):
        self.workspace = "/home/u/git/repo"
        self.argv = cb.run_argv(
            self.workspace, docker=False, mounts=[], command=["claude", "-c"],
            tty=False, suffix="abcd",
        )

    def test_removes_the_container_when_the_command_ends(self):
        self.assertEqual(self.argv[:4], ["docker", "run", "--rm", "--init"])

    def test_keeps_stdin_open(self):
        self.assertIn("--interactive", self.argv)

    def test_names_the_container_after_the_box_plus_a_suffix(self):
        self.assertEqual(
            flag_values(self.argv, "--name"), [cb.container_name(self.workspace) + "-abcd"]
        )

    def test_two_runs_get_two_names(self):
        a = cb.run_argv(self.workspace, False, [], ["zsh"], tty=False)
        b = cb.run_argv(self.workspace, False, [], ["zsh"], tty=False)
        self.assertNotEqual(flag_values(a, "--name"), flag_values(b, "--name"))

    def test_hostname_has_no_suffix(self):
        # The prompt stays the same from run to run.
        self.assertEqual(
            flag_values(self.argv, "--hostname"), [cb.container_name(self.workspace)]
        )

    def test_labels(self):
        labels = flag_values(self.argv, "--label")
        self.assertIn("{}={}".format(cb.BOX_LABEL, cb.BOX_GENERATION), labels)
        self.assertIn("{}={}".format(cb.FOLDER_LABEL, self.workspace), labels)

    def test_mounts_checkout_claude_dir_history_and_browsers(self):
        mounts = flag_values(self.argv, "--mount")
        self.assertIn(
            "type=bind,source={},target={}".format(
                self.workspace, cb.workspace_folder(self.workspace)
            ),
            mounts,
        )
        self.assertIn(
            "type=bind,source={},target={}".format(cb.HOST_CLAUDE_DIR, cb.BOX_CLAUDE_DIR),
            mounts,
        )
        self.assertIn(
            "type=volume,source={},target=/commandhistory".format(
                cb.history_volume(self.workspace)
            ),
            mounts,
        )
        self.assertIn(
            "type=volume,source=cb-playwright,target=/home/node/.cache/ms-playwright",
            mounts,
        )

    def test_adds_extra_mounts(self):
        argv = cb.run_argv(
            self.workspace, False, [("/data", "/mnt/d", True)], ["zsh"], tty=False
        )
        self.assertIn(
            "type=bind,source=/data,target=/mnt/d,readonly", flag_values(argv, "--mount")
        )

    def test_starts_in_the_workspace_folder(self):
        self.assertEqual(
            flag_values(self.argv, "--workdir"), [cb.workspace_folder(self.workspace)]
        )

    def test_renders_the_environment(self):
        self.assertIn("CB_DIND=false", flag_values(self.argv, "--env"))

    def test_privileged_only_with_docker(self):
        self.assertNotIn("--privileged", self.argv)
        self.assertIn(
            "--privileged", cb.run_argv(self.workspace, True, [], ["zsh"], tty=False)
        )

    def test_no_podman_flags_by_default(self):
        self.assertFalse(any(a.startswith("--userns") for a in self.argv))
        self.assertNotIn("--security-opt", self.argv)

    def test_rootless_podman_maps_the_host_user_onto_node(self):
        argv = cb.run_argv(self.workspace, False, [], ["zsh"], tty=False, podman=True)
        self.assertIn("--userns=keep-id:uid=1000,gid=1000", argv)
        self.assertEqual(flag_values(argv, "--security-opt"), ["label=disable"])

    def test_rootless_podman_lifts_the_thread_limit(self):
        argv = cb.run_argv(self.workspace, False, [], ["zsh"], tty=False, podman=True)
        self.assertIn("--pids-limit=-1", argv)
        self.assertNotIn("--pids-limit=-1", self.argv)

    def test_tty_and_term_when_there_is_a_terminal(self):
        self.addCleanup(os.environ.pop, "TERM", None)
        os.environ["TERM"] = "xterm-ghostty"
        argv = cb.run_argv(self.workspace, False, [], ["zsh"], tty=True)
        self.assertIn("--tty", argv)
        self.assertIn("TERM=xterm-ghostty", flag_values(argv, "--env"))

    def test_no_tty_without_a_terminal(self):
        self.assertNotIn("--tty", self.argv)

    def test_refuses_a_workspace_path_with_a_comma(self):
        with self.assertRaises(cb.UsageError):
            cb.run_argv("/home/u/git/a,b", False, [], ["zsh"], tty=False)

    def test_no_ssh_agent_by_default(self):
        self.assertFalse(any("SSH_AUTH_SOCK" in e for e in flag_values(self.argv, "--env")))
        self.assertFalse(
            any(cb.BOX_SSH_AUTH_SOCK in m for m in flag_values(self.argv, "--mount"))
        )

    def test_ssh_mounts_and_env_are_passed_through(self):
        argv = cb.run_argv(
            self.workspace, False, [], ["zsh"], tty=False,
            ssh=(
                [("/host/agent", cb.BOX_SSH_AUTH_SOCK, False)],
                {"SSH_AUTH_SOCK": cb.BOX_SSH_AUTH_SOCK},
            ),
        )
        self.assertIn(
            "type=bind,source=/host/agent,target=" + cb.BOX_SSH_AUTH_SOCK,
            flag_values(argv, "--mount"),
        )
        self.assertIn(
            "SSH_AUTH_SOCK=" + cb.BOX_SSH_AUTH_SOCK, flag_values(argv, "--env")
        )

    def test_no_scratch_volume_unless_asked(self):
        self.assertFalse(
            any(cb.BOX_SCRATCH_DIR in m for m in flag_values(self.argv, "--mount"))
        )

    def test_scratch_volume_is_per_checkout(self):
        argv = cb.run_argv(self.workspace, False, [], ["zsh"], tty=False, scratch=True)
        self.assertIn(
            "type=volume,source=cb-scratch-{},target=/tmp/claude-1000".format(
                cb.path_hash(self.workspace)
            ),
            flag_values(argv, "--mount"),
        )

    def test_no_gpg_agent_by_default(self):
        self.assertFalse(
            any(cb.BOX_GNUPG_DIR in m for m in flag_values(self.argv, "--mount"))
        )

    def test_gpg_mounts_and_env_are_passed_through(self):
        argv = cb.run_argv(
            self.workspace, False, [], ["zsh"], tty=False,
            gpg=(
                [("/host/gnupg", cb.BOX_GNUPG_KEYS, True)],
                {"CB_GPG_ADDR": "host.docker.internal:4711", "CB_GPG_TOKEN": "t"},
            ),
        )
        self.assertIn(
            "type=bind,source=/host/gnupg,target=/run/cb-gnupg/keys,readonly",
            flag_values(argv, "--mount"),
        )
        env = flag_values(argv, "--env")
        self.assertIn("CB_GPG_ADDR=host.docker.internal:4711", env)
        self.assertIn("CB_GPG_TOKEN=t", env)

    def test_no_speech_by_default(self):
        self.assertFalse(any("CB_SPEAK_SOCKET" in e for e in flag_values(self.argv, "--env")))
        self.assertFalse(
            any(cb.BOX_SPEAK_DIR in m for m in flag_values(self.argv, "--mount"))
        )

    def test_speech_mounts_the_socket_directory_and_names_the_socket(self):
        argv = cb.run_argv(
            self.workspace, False, [], ["zsh"], tty=False,
            speaker=("unix", "/run/user/1000/x"),
        )
        self.assertIn(
            "type=bind,source=/run/user/1000/x,target=" + cb.BOX_SPEAK_DIR,
            flag_values(argv, "--mount"),
        )
        self.assertIn(
            "CB_SPEAK_SOCKET={}/speak.sock".format(cb.BOX_SPEAK_DIR),
            flag_values(argv, "--env"),
        )

    def test_speech_over_tcp_names_the_address(self):
        argv = cb.run_argv(
            self.workspace, False, [], ["zsh"], tty=False,
            speaker=("tcp", "host.docker.internal:4711"),
        )
        self.assertIn(
            "CB_SPEAK_ADDR=host.docker.internal:4711", flag_values(argv, "--env")
        )
        self.assertFalse(
            any(cb.BOX_SPEAK_DIR in m for m in flag_values(argv, "--mount"))
        )

    def test_no_ports_by_default(self):
        self.assertEqual(flag_values(self.argv, "--publish"), [])

    def test_publishes_ports(self):
        argv = cb.run_argv(
            self.workspace, False, [], ["zsh"], tty=False,
            ports=[("", "8080", "80", "tcp"), ("127.0.0.1", "", "53", "udp")],
        )
        self.assertEqual(
            flag_values(argv, "--publish"), ["8080:80", "127.0.0.1::53/udp"]
        )

    def test_ends_with_the_image_the_entrypoint_and_the_command(self):
        self.assertEqual(self.argv[-4:], [cb.CB_IMAGE, cb.CB_ENTRY, "claude", "-c"])


class RootlessPodmanTest(unittest.TestCase):
    """podman-docker is told apart by what `docker --version` says."""

    def answer(self, version, euid=1000):
        self.addCleanup(setattr, cb, "capture", cb.capture)
        cb.capture = lambda argv: version
        self.addCleanup(setattr, cb.os, "geteuid", cb.os.geteuid)
        cb.os.geteuid = lambda: euid
        return cb.rootless_podman()

    def test_podman_as_a_user(self):
        self.assertTrue(self.answer("podman version 5.2.2\n"))

    def test_podman_as_root(self):
        self.assertFalse(self.answer("podman version 5.2.2\n", euid=0))

    def test_docker(self):
        self.assertFalse(self.answer("Docker version 26.1.5, build a72d7cd\n"))

    def test_no_docker_answer(self):
        self.assertFalse(self.answer(None))


class CmdRunTest(unittest.TestCase):
    """The run path end to end, with the side effects recorded."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.realpath(self.tmp.name)
        self.workspace = os.path.join(self.root, "repo")
        os.mkdir(self.workspace)
        self.replaced = []
        self.scratched = []
        self.scratch = True
        settings = os.path.join(self.tmp.name, "settings.json")
        for name, value in (
            ("current_workspace", lambda: self.workspace),
            ("settings_path", lambda path: settings),
            ("global_settings_path", lambda: os.path.join(self.tmp.name, "global.json")),
            ("is_enabled", lambda path: True),
            ("ensure_image", lambda: None),
            ("check_docker_feature", lambda docker: None),
            ("ensure_claude_dir", lambda: None),
            ("ensure_history_volume", lambda workspace: None),
            ("ensure_scratch_volume", self.scratched.append),
            ("scratch_supported", lambda: self.scratch),
            ("rootless_podman", lambda: False),
            ("replace_process", self.replaced.append),
        ):
            self.addCleanup(setattr, cb, name, getattr(cb, name))
            setattr(cb, name, value)

    def flags(self, **overrides):
        flags, _ = cb.extract_flags([])
        flags.update(overrides)
        return flags

    def test_run_starts_claude_with_its_arguments(self):
        cb.cmd_run(self.flags(), ["--continue"])
        self.assertEqual(self.replaced[0][-2:], ["claude", "--continue"])

    def test_shell_starts_zsh(self):
        cb.cmd_shell(self.flags(), [])
        self.assertEqual(self.replaced[0][-1], "zsh")

    def test_shell_rejects_arguments(self):
        with self.assertRaises(cb.UsageError):
            cb.cmd_shell(self.flags(), ["ls"])

    def test_per_run_mount_is_added(self):
        cb.cmd_run(self.flags(volumes=[self.root + ":/mnt/t"]), [])
        self.assertIn(
            "type=bind,source={},target=/mnt/t".format(self.root),
            flag_values(self.replaced[0], "--mount"),
        )

    def test_per_run_port_is_published(self):
        cb.cmd_run(self.flags(ports=["3000:3000"]), [])
        self.assertEqual(flag_values(self.replaced[0], "--publish"), ["3000:3000"])

    def test_stored_ports_are_published_and_a_run_port_replaces_one(self):
        cb.save_settings(
            cb.settings_path(self.workspace), {"ports": ["8080:80", "9000:9000"]},
            self.workspace,
        )
        cb.cmd_run(self.flags(ports=["8080:81"]), [])
        self.assertEqual(
            flag_values(self.replaced[0], "--publish"), ["8080:81", "9000:9000"]
        )

    def test_bad_port_stops_before_docker(self):
        with self.assertRaises(cb.UsageError):
            cb.cmd_run(self.flags(ports=["http"]), [])
        self.assertEqual(self.replaced, [])

    def test_missing_mount_source_stops_before_docker(self):
        with self.assertRaises(cb.CbError):
            cb.cmd_run(self.flags(volumes=["/does/not/exist"]), [])
        self.assertEqual(self.replaced, [])

    def test_gate_applies_on_every_run(self):
        cb.is_enabled = lambda path: False
        with self.assertRaises(cb.UsageError):
            cb.cmd_run(self.flags(), [])

    def test_flags_apply_to_this_run_only(self):
        # Persisting is `cb config`'s job; a flag must not change the next run.
        self.addCleanup(setattr, cb.sys, "platform", cb.sys.platform)
        cb.sys.platform = "darwin"
        cb.cmd_run(self.flags(docker=True, force=True, ssh=True), [])
        self.assertIn("--privileged", self.replaced[0])
        self.assertEqual(cb.load_settings(cb.settings_path(self.workspace)), {})

    def test_stored_ssh_is_used(self):
        self.addCleanup(setattr, cb.sys, "platform", cb.sys.platform)
        cb.sys.platform = "darwin"
        cb.save_settings(cb.settings_path(self.workspace), {"ssh": True}, self.workspace)
        cb.cmd_run(self.flags(), [])
        self.assertIn("SSH_AUTH_SOCK=" + cb.BOX_SSH_AUTH_SOCK, flag_values(self.replaced[0], "--env"))

    def test_a_stored_ssh_agent_from_before_the_rename_is_used(self):
        self.addCleanup(setattr, cb.sys, "platform", cb.sys.platform)
        cb.sys.platform = "darwin"
        with open(cb.settings_path(self.workspace), "w") as handle:
            json.dump({"ssh-agent": True}, handle)
        cb.cmd_run(self.flags(), [])
        self.assertIn("SSH_AUTH_SOCK=" + cb.BOX_SSH_AUTH_SOCK, flag_values(self.replaced[0], "--env"))

    def test_no_ssh_flag_beats_the_stored_setting(self):
        cb.save_settings(cb.settings_path(self.workspace), {"ssh": True}, self.workspace)
        cb.cmd_run(self.flags(ssh=False), [])
        self.assertFalse(
            any("SSH_AUTH_SOCK" in e for e in flag_values(self.replaced[0], "--env"))
        )

    def ssh_started(self):
        started = []
        self.addCleanup(setattr, cb, "start_ssh", cb.start_ssh)
        cb.start_ssh = lambda keys, name: started.append(keys) or ([], {"SSH_AUTH_SOCK": "/s"})
        return started

    def test_ssh_key_turns_ssh_on_with_that_key_only(self):
        started = self.ssh_started()
        cb.save_settings(
            cb.settings_path(self.workspace), {"ssh-keys": [FINGERPRINT_B]}, self.workspace
        )
        cb.cmd_run(self.flags(ssh_keys=[FINGERPRINT_A]), [])
        self.assertEqual(started, [[FINGERPRINT_A]])

    def test_stored_ssh_keys_alone_do_not_turn_ssh_on(self):
        started = self.ssh_started()
        cb.save_settings(
            cb.settings_path(self.workspace), {"ssh-keys": [FINGERPRINT_A]}, self.workspace
        )
        cb.cmd_run(self.flags(), [])
        self.assertEqual(started, [])

    def test_stored_ssh_keys_apply_with_ssh(self):
        started = self.ssh_started()
        cb.save_settings(
            cb.settings_path(self.workspace),
            {"ssh": True, "ssh-keys": [FINGERPRINT_A]}, self.workspace,
        )
        cb.cmd_run(self.flags(), [])
        self.assertEqual(started, [[FINGERPRINT_A]])

    def test_no_ssh_beats_ssh_key(self):
        started = self.ssh_started()
        cb.cmd_run(self.flags(ssh=False, ssh_keys=[FINGERPRINT_A]), [])
        self.assertEqual(started, [])

    def test_unreadable_ssh_key_stops_before_docker(self):
        self.ssh_started()
        with self.assertRaises(cb.UsageError):
            cb.cmd_run(self.flags(ssh_keys=[os.path.join(self.root, "nope.pub")]), [])
        self.assertEqual(self.replaced, [])

    def test_scratch_volume_is_created_and_mounted(self):
        cb.cmd_run(self.flags(), [])
        self.assertEqual(self.scratched, [self.workspace])
        self.assertIn(
            "type=volume,source={},target=/tmp/claude-1000".format(
                cb.scratch_volume(self.workspace)
            ),
            flag_values(self.replaced[0], "--mount"),
        )

    def test_an_image_without_the_label_gets_no_scratch_volume(self):
        # Its /tmp/claude-1000 would come up root-owned and unwritable.
        self.scratch = False
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            cb.cmd_run(self.flags(), [])
        self.assertEqual(self.scratched, [])
        self.assertFalse(
            any(cb.BOX_SCRATCH_DIR in m for m in flag_values(self.replaced[0], "--mount"))
        )
        self.assertIn("cb update-claude", err.getvalue())

    def test_global_mounts_reach_docker(self):
        lib = os.path.join(self.root, "lib")
        os.mkdir(lib)
        cb.save_global_settings({"mounts": [lib + ":/mnt/lib:ro"]})
        cb.cmd_run(self.flags(), [])
        self.assertIn(
            "type=bind,source={},target=/mnt/lib,readonly".format(lib),
            flag_values(self.replaced[0], "--mount"),
        )

    def test_global_mount_on_the_checkouts_folder_stops_before_docker(self):
        lib = os.path.join(self.root, "lib")
        os.mkdir(lib)
        cb.save_global_settings({"mounts": [lib + ":/workspaces/repo"]})
        with self.assertRaises(cb.UsageError):
            cb.cmd_run(self.flags(), [])
        self.assertEqual(self.replaced, [])

    def test_stored_gpg_agent_is_used(self):
        mount = ("/host/gnupg", cb.BOX_GNUPG_KEYS, True)
        self.addCleanup(setattr, cb, "start_gpg_agent", cb.start_gpg_agent)
        cb.start_gpg_agent = lambda: ([mount], {})
        cb.save_settings(cb.settings_path(self.workspace), {"gpg": True}, self.workspace)
        cb.cmd_run(self.flags(), [])
        self.assertIn(cb.mount_value(mount), flag_values(self.replaced[0], "--mount"))

    def test_no_gpg_agent_without_the_setting(self):
        self.addCleanup(setattr, cb, "start_gpg_agent", cb.start_gpg_agent)
        cb.start_gpg_agent = lambda: self.fail("asked for the gpg agent")
        cb.cmd_run(self.flags(), [])


    def speaking(self):
        self.addCleanup(setattr, cb.sys, "platform", cb.sys.platform)
        cb.sys.platform = "linux"
        self.addCleanup(os.environ.pop, "XDG_RUNTIME_DIR", None)
        os.environ["XDG_RUNTIME_DIR"] = self.root
        self.speakers = []
        self.addCleanup(setattr, cb, "start_speaker", cb.start_speaker)
        def start_speaker(directory, command):
            self.speakers.append((directory, command))
            if directory is None:
                return ("tcp", "host.docker.internal:4711")
            return ("unix", directory)

        cb.start_speaker = start_speaker

    def test_speak_starts_a_speaker_for_this_box_and_mounts_it(self):
        self.speaking()
        cb.cmd_run(self.flags(speak=True), [])
        suffix = flag_values(self.replaced[0], "--name")[0].rsplit("-", 1)[1]
        directory = os.path.join(
            self.root, "claude-box", "speak",
            "{}-{}".format(cb.path_hash(self.workspace), suffix),
        )
        self.assertEqual([d for d, _ in self.speakers], [directory])
        self.assertIn(
            "type=bind,source={},target={}".format(directory, cb.BOX_SPEAK_DIR),
            flag_values(self.replaced[0], "--mount"),
        )

    def test_stored_speak_is_used(self):
        self.speaking()
        cb.save_settings(cb.settings_path(self.workspace), {"speak": True}, self.workspace)
        cb.cmd_run(self.flags(), [])
        self.assertEqual(len(self.speakers), 1)

    def test_no_speak_flag_beats_the_stored_setting(self):
        self.speaking()
        cb.save_settings(cb.settings_path(self.workspace), {"speak": True}, self.workspace)
        cb.cmd_run(self.flags(speak=False), [])
        self.assertEqual(self.speakers, [])
        self.assertFalse(
            any("CB_SPEAK_SOCKET" in e for e in flag_values(self.replaced[0], "--env"))
        )

    def test_speak_uses_the_hosts_command_when_it_names_one(self):
        self.speaking()
        self.addCleanup(os.environ.pop, "CB_SPEAK_COMMAND", None)
        os.environ["CB_SPEAK_COMMAND"] = "piper | pw-play -"
        cb.cmd_run(self.flags(speak=True), [])
        self.assertEqual(self.speakers[0][1], "piper | pw-play -")

    def test_speak_on_the_mac_goes_over_tcp(self):
        self.speaking()
        cb.sys.platform = "darwin"
        cb.cmd_run(self.flags(speak=True), [])
        self.assertEqual(self.speakers[0][0], None)
        self.assertIn(
            "CB_SPEAK_ADDR=host.docker.internal:4711",
            flag_values(self.replaced[0], "--env"),
        )

    def test_speak_elsewhere_stops_before_docker(self):
        self.speaking()
        cb.sys.platform = "win32"
        with self.assertRaises(cb.UsageError):
            cb.cmd_run(self.flags(speak=True), [])
        self.assertEqual((self.replaced, self.speakers), ([], []))

    def test_speak_with_too_long_a_socket_path_stops_before_docker(self):
        self.speaking()
        deep = os.path.join(self.root, "x" * 90)
        os.mkdir(deep)
        os.environ["XDG_RUNTIME_DIR"] = deep
        with self.assertRaises(cb.UsageError):
            cb.cmd_run(self.flags(speak=True), [])
        self.assertEqual((self.replaced, self.speakers), ([], []))

    def test_speak_without_a_runtime_dir_stops_before_docker(self):
        self.speaking()
        del os.environ["XDG_RUNTIME_DIR"]
        with self.assertRaises(cb.UsageError):
            cb.cmd_run(self.flags(speak=True), [])
        self.assertEqual((self.replaced, self.speakers), ([], []))


class SpeakCommandTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.environ.pop, "CB_SPEAK_COMMAND", None)
        os.environ.pop("CB_SPEAK_COMMAND", None)

        self.addCleanup(setattr, cb.sys, "platform", cb.sys.platform)
        cb.sys.platform = "linux"

    def test_defaults_to_speech_dispatcher_on_linux(self):
        self.assertIn("spd-say", cb.speak_command())

    def test_defaults_to_say_on_the_mac(self):
        cb.sys.platform = "darwin"
        self.assertTrue(cb.speak_command().startswith("say "))

    def test_an_empty_variable_is_the_default(self):
        os.environ["CB_SPEAK_COMMAND"] = "  "
        self.assertIn("spd-say", cb.speak_command())


class ServeSpeechTest(unittest.TestCase):
    """The host half of `say`: text in on a socket, the speech command run
    with it on stdin, one after another."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name
        self.socket = os.path.join(self.dir, "speak.sock")
        self.out = os.path.join(self.dir, "spoken")
        self.lock = os.path.join(self.dir, "lock")
        self.running = True

    def serve(self, command=None, quiet=None):
        command = command or "cat >> {}; echo >> {}".format(self.out, self.out)
        listener = cb.unix_listener(self.socket)
        thread = threading.Thread(
            target=cb.serve_speech,
            args=(listener, command, lambda: self.running, self.lock, quiet),
            kwargs={"poll": 0.02},
        )
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(setattr, self, "running", False)
        for _ in range(200):
            if os.path.exists(self.socket):
                return thread
            time.sleep(0.01)
        self.fail("no socket")

    def say(self, data):
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.connect(self.socket)
        client.sendall(data)
        client.shutdown(socket.SHUT_WR)
        client.recv(1)
        client.close()

    def spoken(self, count):
        for _ in range(300):
            if os.path.exists(self.out):
                lines = open(self.out).read().splitlines()
                if len(lines) >= count:
                    return lines
            time.sleep(0.01)
        self.fail("nothing spoken")

    def test_speaks_each_message_in_order(self):
        self.serve()
        self.say("Hallo Thomas".encode())
        self.say(b"zweitens")
        self.assertEqual(self.spoken(2), ["Hallo Thomas", "zweitens"])

    def test_text_never_reaches_a_shell(self):
        self.serve()
        self.say(b"$(touch pwned) `touch pwned`; touch pwned")
        self.spoken(1)
        self.assertFalse(os.path.exists(os.path.join(os.getcwd(), "pwned")))
        self.assertFalse(os.path.exists(os.path.join(self.dir, "pwned")))

    def test_cuts_overlong_text(self):
        self.serve()
        self.say(b"a" * (cb.SPEAK_MAX_BYTES * 3))
        self.assertEqual(len(self.spoken(1)[0]), cb.SPEAK_MAX_BYTES)

    def test_skips_blank_messages(self):
        self.serve()
        self.say(b"  \n")
        self.say(b"echt")
        self.assertEqual(self.spoken(1), ["echt"])

    def test_survives_a_failing_command(self):
        self.serve(command="read x; [ \"$x\" = boom ] && exit 3; echo \"$x\" >> {}".format(self.out))
        self.say(b"boom")
        self.say(b"weiter")
        self.assertEqual(self.spoken(1), ["weiter"])

    def test_others_can_connect(self):
        # A rootful docker box is not necessarily the host user.
        self.serve()
        self.assertEqual(os.stat(self.socket).st_mode & 0o777, 0o666)

    def test_tcp_listens_on_loopback_only(self):
        listener = cb.tcp_listener()
        self.addCleanup(listener.close)
        self.assertEqual(listener.getsockname()[0], "127.0.0.1")
        self.assertNotEqual(listener.getsockname()[1], 0)

    def test_removes_the_socket_when_the_box_is_gone(self):
        thread = self.serve()
        self.running = False
        thread.join(5)
        self.assertFalse(os.path.exists(self.socket))

    def test_drops_what_arrives_while_speech_is_off(self):
        quiet = os.path.join(self.dir, "speech.json")
        cb.write_json(quiet, {"off": True})
        self.serve(quiet=quiet)
        self.say(b"im Meeting nicht")
        time.sleep(0.2)
        os.remove(quiet)
        self.say(b"jetzt wieder")
        self.assertEqual(self.spoken(1), ["jetzt wieder"])


class SpeechSwitchTest(unittest.TestCase):
    """`cb speech`: one file in the state directory that every speaker reads
    before it speaks."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(os.environ.pop, "XDG_STATE_HOME", None)
        os.environ["XDG_STATE_HOME"] = self.tmp.name
        self.path = cb.speech_state_path()
        os.makedirs(os.path.dirname(self.path))

    def speech(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cb.cmd_speech({}, list(args)), 0)
        return out.getvalue().strip()

    def test_on_without_any_file(self):
        self.assertIsNone(cb.speech_quiet_until(self.path))
        self.assertEqual(self.speech(), "speech: on")

    def test_off_holds_until_on(self):
        self.assertIn("off", self.speech("off"))
        self.assertEqual(cb.speech_quiet_until(self.path, now=1e12), float("inf"))
        self.assertEqual(self.speech("on"), "speech: on")
        self.assertFalse(os.path.exists(self.path))

    def test_pause_counts_from_now(self):
        before = time.time()
        self.assertIn("paused until", self.speech("pause", "30m"))
        until = cb.speech_quiet_until(self.path)
        self.assertGreaterEqual(until, before + 1800)
        self.assertLessEqual(until, time.time() + 1800)

    def test_a_new_pause_replaces_the_old_one_even_if_shorter(self):
        self.speech("pause", "2h")
        self.speech("pause", "5m")
        self.assertLessEqual(cb.speech_quiet_until(self.path), time.time() + 300)

    def test_a_pause_that_is_over_is_on(self):
        cb.write_json(self.path, {"until": time.time() - 1})
        self.assertIsNone(cb.speech_quiet_until(self.path))
        self.assertEqual(self.speech(), "speech: on")

    def test_a_broken_file_is_on(self):
        with open(self.path, "w") as handle:
            handle.write("{nope")
        self.assertIsNone(cb.speech_quiet_until(self.path))

    def test_durations(self):
        for text, seconds in [("30m", 1800), ("2h", 7200), ("1h30m", 5400),
                              ("90s", 90), ("45", 2700), ("1H", 3600)]:
            self.assertEqual(cb.parse_duration(text), seconds, text)

    def test_bad_durations_are_refused(self):
        for text in ["", "m", "0m", "soon", "1d", "-5m", "30 m"]:
            with self.assertRaises(cb.UsageError, msg=text):
                cb.parse_duration(text)

    def test_pause_needs_a_duration(self):
        with self.assertRaises(cb.UsageError):
            cb.cmd_speech({}, ["pause"])

    def test_unknown_action_is_refused(self):
        with self.assertRaises(cb.UsageError):
            cb.cmd_speech({}, ["leise"])

    def test_is_a_subcommand(self):
        self.assertEqual(cb.pick_subcommand(["speech", "off"])[0], "speech")


def ssh_blob(key_type, body):
    """A key blob as the agent protocol carries it: the type, then `body`."""
    return struct.pack(">I", len(key_type)) + key_type + body


def ssh_str(data):
    return struct.pack(">I", len(data)) + data


def identities(*keys):
    """An identities answer listing (blob, comment) pairs."""
    return (
        bytes([cb.SSH_AGENT_IDENTITIES_ANSWER])
        + struct.pack(">I", len(keys))
        + b"".join(ssh_str(blob) + ssh_str(comment) for blob, comment in keys)
    )


def sign_request(blob):
    return bytes([cb.SSH_AGENTC_SIGN_REQUEST]) + ssh_str(blob) + ssh_str(b"data") + b"\0\0\0\0"


class SshKeyTest(unittest.TestCase):
    """--ssh-key names a key by fingerprint or by its public key file."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.blob = ssh_blob(b"ssh-ed25519", ssh_str(b"k" * 32))
        self.pub = os.path.join(self.tmp.name, "id_test.pub")
        with open(self.pub, "w") as handle:
            handle.write("ssh-ed25519 {} me@host\n".format(
                cb.base64.b64encode(self.blob).decode()))

    def test_a_fingerprint_is_taken_as_it_is(self):
        self.assertEqual(cb.ssh_key_fingerprint(FINGERPRINT_A), FINGERPRINT_A)

    def test_a_malformed_fingerprint_is_refused(self):
        with self.assertRaises(cb.UsageError):
            cb.ssh_key_fingerprint("SHA256:short")

    def test_a_public_key_file_gives_its_fingerprint(self):
        self.assertEqual(cb.ssh_key_fingerprint(self.pub), cb.ssh_fingerprint(self.blob))

    def test_a_private_key_file_stands_for_the_pub_beside_it(self):
        self.assertEqual(
            cb.ssh_key_fingerprint(self.pub[:-len(".pub")]), cb.ssh_fingerprint(self.blob)
        )

    def test_a_missing_file_is_refused(self):
        with self.assertRaises(cb.UsageError):
            cb.ssh_key_fingerprint(os.path.join(self.tmp.name, "nope.pub"))

    def test_a_file_without_a_key_is_refused(self):
        with open(self.pub, "w") as handle:
            handle.write("not a key\n")
        with self.assertRaises(cb.UsageError):
            cb.ssh_key_fingerprint(self.pub)

    def test_the_list_must_be_a_list(self):
        with self.assertRaises(cb.CbError):
            cb.ssh_key_fingerprints(FINGERPRINT_A)

    @unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
    def test_the_fingerprint_is_the_one_ssh_keygen_prints(self):
        key = os.path.join(self.tmp.name, "real")
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key], check=True
        )
        printed = subprocess.run(
            ["ssh-keygen", "-l", "-f", key + ".pub"], check=True,
            capture_output=True, text=True,
        ).stdout.split()[1]
        self.assertEqual(cb.ssh_key_fingerprint(key + ".pub"), printed)


class AgentRouterTest(unittest.TestCase):
    """What the filter lets through to the host's agents, and to which."""

    def setUp(self):
        self.allowed_blob = ssh_blob(b"ssh-ed25519", b"allowed")
        self.other_blob = ssh_blob(b"ssh-ed25519", b"other")
        self.second_blob = ssh_blob(b"ssh-ed25519", b"second")
        self.allowed = {
            cb.ssh_fingerprint(self.allowed_blob), cb.ssh_fingerprint(self.second_blob)
        }
        self.asked = []
        self.agents = {
            "/first": [(self.allowed_blob, b"a"), (self.other_blob, b"o")],
            "/second": [(self.second_blob, b"s"), (self.allowed_blob, b"dup")],
        }

    def ask(self, upstream, request):
        self.asked.append((upstream, request[0]))
        if upstream not in self.agents:
            return None
        if request[0] == cb.SSH_AGENTC_REQUEST_IDENTITIES:
            return identities(*self.agents[upstream])
        if request[0] == cb.SSH_AGENTC_SIGN_REQUEST:
            return b"\x0esig from " + upstream.encode()
        return b"\x06"

    def router(self, allowed="default", upstreams=("/first", "/second")):
        allowed = self.allowed if allowed == "default" else allowed
        return cb.AgentRouter(upstreams, allowed, ask=self.ask)

    def answer(self, request, **kwargs):
        with contextlib.redirect_stdout(io.StringIO()):
            return self.router(**kwargs).answer(request)

    def test_the_list_joins_the_agents_and_keeps_the_allowed_keys(self):
        reply = self.answer(bytes([cb.SSH_AGENTC_REQUEST_IDENTITIES]))
        self.assertEqual(
            reply, identities((self.allowed_blob, b"a"), (self.second_blob, b"s"))
        )

    def test_without_a_filter_the_list_has_every_key_once(self):
        reply = self.answer(bytes([cb.SSH_AGENTC_REQUEST_IDENTITIES]), allowed=None)
        self.assertEqual(
            reply,
            identities(
                (self.allowed_blob, b"a"), (self.other_blob, b"o"), (self.second_blob, b"s")
            ),
        )

    def test_a_key_is_signed_by_the_agent_that_holds_it(self):
        router = self.router()
        router.answer(bytes([cb.SSH_AGENTC_REQUEST_IDENTITIES]))
        self.assertEqual(router.answer(sign_request(self.second_blob)), b"\x0esig from /second")
        self.assertEqual(router.answer(sign_request(self.allowed_blob)), b"\x0esig from /first")

    def test_a_sign_request_without_a_list_first_finds_its_agent(self):
        self.assertEqual(self.answer(sign_request(self.second_blob)), b"\x0esig from /second")

    def test_another_key_does_not_sign_and_no_agent_is_asked(self):
        reply = self.answer(sign_request(self.other_blob))
        self.assertEqual((reply, self.asked), (bytes([cb.SSH_AGENT_FAILURE]), []))

    def test_a_key_no_agent_holds_does_not_sign(self):
        self.allowed.add(cb.ssh_fingerprint(b"\0\0\0\x01xnope"))
        reply = self.answer(sign_request(b"\0\0\0\x01xnope"))
        self.assertEqual(reply, bytes([cb.SSH_AGENT_FAILURE]))

    def test_an_agent_that_cannot_be_reached_is_left_out(self):
        reply = self.answer(
            bytes([cb.SSH_AGENTC_REQUEST_IDENTITIES]), upstreams=("/gone", "/second")
        )
        self.assertEqual(
            reply, identities((self.second_blob, b"s"), (self.allowed_blob, b"dup"))
        )

    def test_changing_an_agent_is_refused_even_without_a_filter(self):
        # add identity, remove identity, remove all, lock
        for kind in (17, 18, 19, 22):
            request = bytes([kind]) + ssh_str(self.other_blob)
            self.assertEqual(self.answer(request, allowed=None), bytes([cb.SSH_AGENT_FAILURE]))
        self.assertEqual(self.asked, [])

    def test_session_bind_goes_to_every_agent(self):
        request = bytes([cb.SSH_AGENTC_EXTENSION]) + ssh_str(b"session-bind@openssh.com")
        self.assertEqual(self.answer(request), b"\x06")
        self.assertEqual([upstream for upstream, _ in self.asked], ["/first", "/second"])

    def test_other_extensions_are_refused(self):
        request = bytes([cb.SSH_AGENTC_EXTENSION]) + ssh_str(b"query")
        self.assertEqual(self.answer(request), bytes([cb.SSH_AGENT_FAILURE]))
        self.assertEqual(self.asked, [])

    def test_a_truncated_sign_request_is_refused(self):
        request = bytes([cb.SSH_AGENTC_SIGN_REQUEST]) + b"\0\0\0\x50abc"
        self.assertEqual(self.answer(request), bytes([cb.SSH_AGENT_FAILURE]))


class SshUpstreamsTest(unittest.TestCase):
    """Which agents the filter stands in front of."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name

    def sock(self, name):
        path = os.path.join(self.root, name)
        Path(path).touch()
        return path

    def test_config_hosts_skip_patterns_and_follow_includes(self):
        Path(self.root, "extra").write_text("Host included\n")
        config = Path(self.root, "config")
        config.write_text(
            "# Host commented\n"
            "Host github.com *.corp !bad work\n"
            "  IdentityAgent \"~/a b/agent.sock\"\n"
            "Include {}/extr*\n"
            "Host=eq\n"
            "Host \"broken\n"
            "Include {}/config\n".format(self.root, self.root)
        )
        self.assertEqual(
            cb.ssh_config_hosts(str(config)), ["github.com", "work", "included", "eq"]
        )

    def ssh_g(self, stdout):
        self.addCleanup(setattr, cb.subprocess, "run", cb.subprocess.run)
        cb.subprocess.run = lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout, "")

    def test_identity_agent_reads_ssh_g(self):
        self.ssh_g("user me\nidentityagent /Users/me/Library/Group Containers/t/agent.sock\n")
        self.assertEqual(
            cb.identity_agent("github.com"), "/Users/me/Library/Group Containers/t/agent.sock"
        )

    def test_identity_agent_none_and_the_default_are_no_agent_of_their_own(self):
        for value in ("none", "SSH_AUTH_SOCK"):
            self.ssh_g("identityagent {}\n".format(value))
            self.assertIsNone(cb.identity_agent("x"))
        self.ssh_g("user me\n")
        self.assertIsNone(cb.identity_agent("x"))

    def test_identity_agent_may_name_a_variable(self):
        self.ssh_g("identityagent $CB_TEST_AGENT\n")
        self.addCleanup(os.environ.pop, "CB_TEST_AGENT", None)
        os.environ["CB_TEST_AGENT"] = "/run/agent"
        self.assertEqual(cb.identity_agent("x"), "/run/agent")

    def upstreams(self, agents, auth_sock):
        for name, value in (
            ("identity_agent", lambda host: agents.get(host)),
            ("ssh_config_hosts", lambda path: ["github.com", "work"]),
        ):
            self.addCleanup(setattr, cb, name, getattr(cb, name))
            setattr(cb, name, value)
        saved = os.environ.get("SSH_AUTH_SOCK")
        self.addCleanup(
            lambda: os.environ.pop("SSH_AUTH_SOCK", None)
            if saved is None else os.environ.__setitem__("SSH_AUTH_SOCK", saved)
        )
        if auth_sock:
            os.environ["SSH_AUTH_SOCK"] = auth_sock
        else:
            os.environ.pop("SSH_AUTH_SOCK", None)
        return cb.ssh_upstreams()

    def test_upstreams_are_the_default_agent_then_the_configs_once_each(self):
        default, onepassword, work = self.sock("d"), self.sock("1p"), self.sock("w")
        agents = {cb.SSH_ANY_HOST: onepassword, "github.com": onepassword, "work": work}
        self.assertEqual(self.upstreams(agents, default), [default, onepassword, work])

    def test_agents_that_do_not_exist_are_left_out(self):
        onepassword = self.sock("1p")
        agents = {cb.SSH_ANY_HOST: onepassword, "work": os.path.join(self.root, "gone")}
        self.assertEqual(
            self.upstreams(agents, os.path.join(self.root, "launchd")), [onepassword]
        )

    def test_no_agent_at_all_is_none(self):
        self.assertEqual(self.upstreams({}, None), [])


class StartSshTest(unittest.TestCase):
    """What a box gets of the host's ssh agent on each platform."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.agent = os.path.join(self.tmp.name, "agent.sock")
        Path(self.agent).touch()
        self.filters = []
        self.relays = []
        self.label = "1"
        self.addCleanup(setattr, cb.sys, "platform", cb.sys.platform)
        for key, value in (("SSH_AUTH_SOCK", self.agent), ("XDG_RUNTIME_DIR", self.tmp.name)):
            self.addCleanup(
                lambda key=key, saved=os.environ.get(key): os.environ.pop(key, None)
                if saved is None else os.environ.__setitem__(key, saved)
            )
            os.environ[key] = value
        for name, value in (
            ("start_ssh_filter", lambda d, u, a, c=None: self.filters.append((d, u, a))),
            ("start_ssh_relay", lambda u, a, c=None: self.relays.append((u, a)) or {"CB_SSH_ADDR": "x"}),
            ("warn_missing_ssh_keys", lambda u, a: None),
            ("image_label", lambda name: self.label),
            ("identity_agent", lambda host: None),
        ):
            self.addCleanup(setattr, cb, name, getattr(cb, name))
            setattr(cb, name, value)

    def test_mac_without_keys_uses_the_vms_host_service(self):
        cb.sys.platform = "darwin"
        self.assertEqual(
            cb.start_ssh([], "box"),
            (
                [("/run/host-services/ssh-auth.sock", cb.BOX_SSH_AUTH_SOCK, False)],
                {"SSH_AUTH_SOCK": cb.BOX_SSH_AUTH_SOCK},
            ),
        )
        self.assertEqual((self.filters, self.relays), ([], []))

    def test_mac_with_keys_relays_the_filter(self):
        cb.sys.platform = "darwin"
        self.assertEqual(cb.start_ssh([FINGERPRINT_A], "box"), ([], {"CB_SSH_ADDR": "x"}))
        self.assertEqual(self.relays, [([self.agent], {FINGERPRINT_A})])

    def test_mac_with_keys_and_an_old_image_is_refused(self):
        cb.sys.platform = "darwin"
        self.label = None
        with self.assertRaises(cb.UsageError):
            cb.start_ssh([FINGERPRINT_A], "box")

    def test_linux_mounts_the_filters_directory(self):
        cb.sys.platform = "linux"
        directory = os.path.join(self.tmp.name, "claude-box", "ssh", "box")
        self.assertEqual(
            cb.start_ssh([FINGERPRINT_A], "box"),
            (
                [(directory, "/run/cb-ssh", False)],
                {"SSH_AUTH_SOCK": "/run/cb-ssh/agent.sock"},
            ),
        )
        self.assertEqual(self.filters, [(directory, [self.agent], {FINGERPRINT_A})])

    def test_linux_without_keys_filters_nothing_out(self):
        cb.sys.platform = "linux"
        cb.start_ssh([], "box")
        self.assertIsNone(self.filters[0][2])

    def test_no_agent_on_the_host_is_refused(self):
        cb.sys.platform = "linux"
        del os.environ["SSH_AUTH_SOCK"]
        with self.assertRaises(cb.UsageError):
            cb.start_ssh([], "box")

    def test_other_platforms_are_refused(self):
        cb.sys.platform = "win32"
        with self.assertRaises(cb.UsageError):
            cb.start_ssh([], "box")


@unittest.skipUnless(
    shutil.which("ssh-agent") and shutil.which("ssh-add") and shutil.which("ssh-keygen"),
    "needs openssh-client",
)
class OwnSshAgentTest(unittest.TestCase):
    """A host without an agent: the box gets one of its own, with the keys in
    ~/.ssh that need no passphrase."""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="cbhome")
        self.addCleanup(shutil.rmtree, self.home, True)
        os.makedirs(os.path.join(self.home, ".ssh"))
        saved = os.environ.get("HOME")
        self.addCleanup(os.environ.__setitem__, "HOME", saved)
        os.environ["HOME"] = self.home
        self.stderr = io.StringIO()
        redirect = contextlib.redirect_stderr(self.stderr)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

    def key(self, name, passphrase=""):
        path = os.path.join(self.home, ".ssh", name)
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", passphrase, "-C", name, "-f", path],
            check=True,
        )
        return path

    def start(self, allowed):
        sock, stop = cb.start_own_ssh_agent(allowed)
        self.addCleanup(stop)
        listed = subprocess.run(
            ["ssh-add", "-L"], env=dict(os.environ, SSH_AUTH_SOCK=sock),
            capture_output=True, text=True, timeout=10,
        ).stdout
        return sorted(line.split()[-1] for line in listed.splitlines())

    def fingerprint(self, path):
        return cb.ssh_key_fingerprint(path + ".pub")

    def test_a_passphrase_is_told_apart(self):
        self.assertTrue(cb.ssh_key_unlocked(self.key("plain")))
        self.assertFalse(cb.ssh_key_unlocked(self.key("locked", "secret")))

    def test_the_default_keys_without_a_passphrase_are_loaded(self):
        self.key("id_ed25519")
        self.key("id_rsa", "secret")
        self.key("other")
        self.assertEqual(self.start(None), ["id_ed25519"])
        self.assertIn("id_rsa has a passphrase", self.stderr.getvalue())

    def test_named_keys_are_found_by_fingerprint(self):
        self.key("id_ed25519")
        deploy = self.key("deploy")
        self.assertEqual(self.start({self.fingerprint(deploy)}), ["deploy"])

    def test_a_named_key_with_a_passphrase_is_refused(self):
        locked = self.key("deploy", "secret")
        with self.assertRaises(cb.UsageError):
            cb.start_own_ssh_agent({self.fingerprint(locked)})

    def test_no_key_without_a_passphrase_is_refused(self):
        self.key("id_ed25519", "secret")
        with self.assertRaises(cb.UsageError):
            cb.start_own_ssh_agent(None)

    def test_stopping_ends_the_agent(self):
        self.key("id_ed25519")
        sock, stop = cb.start_own_ssh_agent(None)
        stop()
        self.assertFalse(os.path.exists(sock))


@unittest.skipUnless(
    shutil.which("ssh-agent") and shutil.which("ssh-add") and shutil.which("ssh-keygen"),
    "needs openssh-client",
)
class SshFilterEndToEndTest(unittest.TestCase):
    """The filter between OpenSSH's own tools and two real ssh-agents, the
    way a Mac has launchd's and 1Password's."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cbssh")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.agents = [self.agent("first"), self.agent("second")]
        self.keys = {}
        for name, agent in (("allowed", 0), ("other", 0), ("second", 1)):
            key = os.path.join(self.tmp, name)
            subprocess.run(
                ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", key],
                check=True,
            )
            self.ssh(["ssh-add", "-q", key], self.agents[agent])
            # Only the agent has it now: ssh-keygen -Y sign would otherwise
            # read the file beside the .pub and never ask the agent.
            os.unlink(key)
            self.keys[name] = key

        allowed = {
            cb.ssh_key_fingerprint(self.keys[name] + ".pub") for name in ("allowed", "second")
        }
        self.filtered = os.path.join(self.tmp, "filter.sock")
        listener = cb.unix_listener(self.filtered)
        self.running = True
        thread = threading.Thread(
            target=cb.serve_threads,
            args=(
                listener,
                lambda conn: cb.serve_ssh_connection(conn, self.agents, allowed),
                lambda: self.running,
            ),
            kwargs={"poll": 0.05},
            daemon=True,
        )
        thread.start()
        # Cleanups run last first: stop the loop, then wait for it.
        self.addCleanup(thread.join, 5)
        self.addCleanup(setattr, self, "running", False)

    def agent(self, name):
        path = os.path.join(self.tmp, name + ".sock")
        agent = subprocess.Popen(
            ["ssh-agent", "-D", "-a", path],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(agent.wait)
        self.addCleanup(agent.terminate)
        for _ in range(100):
            if os.path.exists(path):
                break
            time.sleep(0.02)
        return path

    def ssh(self, argv, sock, check=True):
        env = dict(os.environ, SSH_AUTH_SOCK=sock)
        # A timeout, so a filter that stops answering fails the test instead
        # of hanging the suite.
        return subprocess.run(
            argv, env=env, capture_output=True, text=True, check=check, timeout=10,
            stdin=subprocess.DEVNULL,
        )

    def sign(self, name):
        data = os.path.join(self.tmp, "data")
        Path(data).write_text("x")
        return self.ssh(
            ["ssh-keygen", "-Y", "sign", "-n", "git", "-f", self.keys[name] + ".pub", data],
            self.filtered, check=False,
        )

    def test_the_allowed_keys_of_both_agents_are_listed(self):
        listed = self.ssh(["ssh-add", "-L"], self.filtered).stdout
        self.assertIn(" allowed", listed)
        self.assertIn(" second", listed)
        self.assertNotIn(" other", listed)

    def test_each_allowed_key_signs_through_its_agent(self):
        self.assertEqual(self.sign("allowed").returncode, 0)
        self.assertEqual(self.sign("second").returncode, 0)

    def test_the_other_key_does_not_sign(self):
        self.assertNotEqual(self.sign("other").returncode, 0)

    def test_the_box_cannot_remove_keys(self):
        self.ssh(["ssh-add", "-D"], self.filtered, check=False)
        counts = [
            len(self.ssh(["ssh-add", "-L"], agent).stdout.splitlines())
            for agent in self.agents
        ]
        self.assertEqual(counts, [2, 1])


class ConfigSshKeysTest(unittest.TestCase):
    """`cb config ssh-keys` and the settings' old names."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.workspace = str(base / "repo")
        os.makedirs(self.workspace)
        isolate_config(self, str(base / "config"))
        self.addCleanup(setattr, cb, "current_workspace", cb.current_workspace)
        cb.current_workspace = lambda: self.workspace
        self.pub = str(base / "k.pub")
        blob = ssh_blob(b"ssh-ed25519", ssh_str(b"k" * 32))
        Path(self.pub).write_text(
            "ssh-ed25519 {} c\n".format(cb.base64.b64encode(blob).decode()))

    def config(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cb.cmd_config({}, list(args))
        return out.getvalue()

    def stored(self):
        return cb.load_settings(cb.settings_path(self.workspace))

    def test_keys_are_stored_as_a_list(self):
        self.config("ssh-keys", "{},{}".format(FINGERPRINT_A, self.pub))
        self.assertEqual(self.stored()["ssh-keys"], [FINGERPRINT_A, self.pub])

    def test_none_clears_them(self):
        self.config("ssh-keys", FINGERPRINT_A)
        self.config("ssh-keys", "none")
        self.assertEqual(self.stored()["ssh-keys"], [])

    def test_a_bad_key_is_refused_and_nothing_written(self):
        with self.assertRaises(cb.UsageError):
            self.config("ssh-keys", "SHA256:nope")
        self.assertEqual(self.stored(), {})

    def test_show_lists_them(self):
        self.config("ssh-keys", FINGERPRINT_A)
        self.assertIn("ssh-keys {} (file)".format(FINGERPRINT_A), self.config("ssh-keys"))
        self.assertRegex(self.config(), r"ssh-keys\s+SHA256:A+\s+\(file\)")

    def test_unset_shows_none(self):
        self.assertIn("ssh-keys none (default)", self.config("ssh-keys"))

    def test_old_names_set_the_new_setting(self):
        self.config("ssh-agent", "true")
        self.config("gpg-agent", "true")
        self.assertEqual(
            (self.stored().get("ssh"), self.stored().get("gpg")), (True, True)
        )

    def test_a_file_with_old_names_is_rewritten_with_new_ones(self):
        path = cb.settings_path(self.workspace)
        os.makedirs(os.path.dirname(path))
        Path(path).write_text(json.dumps({"ssh-agent": True, "gpg-agent": True}))
        self.config("speak", "true")
        stored = json.loads(Path(path).read_text())
        self.assertEqual(
            {k: stored.get(k) for k in ("ssh", "gpg", "ssh-agent", "gpg-agent")},
            {"ssh": True, "gpg": True, "ssh-agent": None, "gpg-agent": None},
        )


class StartGpgAgentTest(unittest.TestCase):
    """What a box gets of the host's gpg: the key export always, the socket
    mounted on Linux, a relay on the Mac."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = os.path.join(self.tmp.name, "gnupg home")
        os.mkdir(self.home)
        self.socket = os.path.join(self.home, "S.gpg-agent.extra")
        Path(self.socket).touch()
        self.launched = []
        self.exported = []
        self.relayed = []
        dirs = {"agent-extra-socket": self.socket.replace(" ", "%20")}
        self.addCleanup(setattr, cb.sys, "platform", cb.sys.platform)
        for name, value in (
            ("run", lambda argv, **kwargs: self.launched.append(argv)),
            ("capture", lambda argv: dirs[argv[-1]] + "\n"),
            ("gpg_keys_dir", lambda: "/state/gnupg"),
            ("export_gpg_keys", self.exported.append),
            ("start_gpg_relay", lambda path: self.relayed.append(path) or {"CB_GPG_ADDR": "x"}),
        ):
            self.addCleanup(setattr, cb, name, getattr(cb, name))
            setattr(cb, name, value)

    def test_linux_mounts_the_extra_socket(self):
        cb.sys.platform = "linux"
        self.assertEqual(
            cb.start_gpg_agent(),
            (
                [
                    ("/state/gnupg", "/run/cb-gnupg/keys", True),
                    (self.socket, "/run/cb-gnupg/S.gpg-agent", False),
                ],
                {},
            ),
        )
        self.assertEqual(self.exported, ["/state/gnupg"])
        self.assertEqual(self.relayed, [])

    def test_mac_relays_instead_of_mounting_the_socket(self):
        cb.sys.platform = "darwin"
        mounts, env = cb.start_gpg_agent()
        self.assertEqual(mounts, [("/state/gnupg", "/run/cb-gnupg/keys", True)])
        self.assertEqual(env, {"CB_GPG_ADDR": "x"})
        self.assertEqual(self.relayed, [self.socket])

    def test_starts_the_agent_first(self):
        cb.sys.platform = "linux"
        cb.start_gpg_agent()
        self.assertEqual(self.launched, [["gpgconf", "--launch", "gpg-agent"]])

    def test_missing_socket_is_refused(self):
        cb.sys.platform = "linux"
        os.unlink(self.socket)
        with self.assertRaises(cb.CbError):
            cb.start_gpg_agent()
        self.assertEqual(self.exported, [])

    def test_missing_gpgconf_is_refused(self):
        cb.sys.platform = "linux"

        def missing(argv, **kwargs):
            raise cb.MissingBinary(argv[0])
        cb.run = missing
        with self.assertRaises(cb.UsageError):
            cb.start_gpg_agent()


class GpgRelayTest(unittest.TestCase):
    """The host side of the Mac's relay, against a stand-in agent that echoes."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.agent_path = os.path.join(self.tmp.name, "agent.sock")
        agent = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        agent.bind(self.agent_path)
        agent.listen(4)
        self.addCleanup(agent.close)

        def echo():
            while True:
                try:
                    conn, _ = agent.accept()
                except OSError:
                    return
                with conn:
                    conn.sendall(b"OK hello\n")
                    while True:
                        data = conn.recv(1024)
                        if not data:
                            break
                        conn.sendall(data)
        threading.Thread(target=echo, daemon=True).start()

        self.listener = cb.tcp_listener()
        self.port = self.listener.getsockname()[1]
        self.running = True
        self.addCleanup(setattr, self, "running", False)
        threading.Thread(
            target=cb.serve_gpg,
            args=(self.listener, self.agent_path, "secret", lambda: self.running, 0.05),
            daemon=True,
        ).start()

    def talk(self, opening):
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as conn:
            conn.sendall(opening)
            conn.shutdown(socket.SHUT_WR)
            data = b""
            while True:
                try:
                    chunk = conn.recv(1024)
                except ConnectionResetError:
                    return data
                if not chunk:
                    return data
                data += chunk

    def test_token_opens_the_way_to_the_agent(self):
        self.assertEqual(self.talk(b"secret\nSIGN\n"), b"OK hello\nSIGN\n")

    def test_wrong_token_is_closed_unheard(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.talk(b"guess!\nSIGN\n"), b"")


class RemovedSubcommandTest(unittest.TestCase):
    """Habit types `cb down`. That must not become a claude prompt."""

    def test_removed_words_are_refused_with_a_pointer(self):
        for word in ("up", "down", "recreate"):
            with self.assertRaises(cb.UsageError):
                cb.main([word])

    def test_double_dash_still_reaches_claude(self):
        name, rest = cb.pick_subcommand(["--", "down"])
        self.assertEqual(name, "run")


class MountCommandTest(unittest.TestCase):
    """Remembered mounts round-trip through the per-workspace settings file."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.realpath(self.tmp.name)
        self.workspace = os.path.join(self.root, "repo")
        self.lib = os.path.join(self.root, "lib")
        os.mkdir(self.workspace)
        os.mkdir(self.lib)
        self.settings = os.path.join(self.tmp.name, "settings.json")
        self.global_settings = os.path.join(self.tmp.name, "global.json")
        for name, value in (
            ("current_workspace", lambda: self.workspace),
            ("settings_path", lambda path: self.settings),
            ("global_settings_path", lambda: self.global_settings),
        ):
            self.addCleanup(setattr, cb, name, getattr(cb, name))
            setattr(cb, name, value)

    def mount(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cb.cmd_mount({"yes": False}, list(args))
        return out.getvalue()

    def stored(self):
        return cb.stored_mounts(cb.load_settings(self.settings))

    def stored_globally(self):
        return cb.stored_mounts(cb.load_settings(self.global_settings))

    def test_global_add_writes_the_global_file(self):
        self.mount("--global", "add", "../lib:ro")
        self.assertEqual(self.stored_globally(), [(self.lib, "/workspaces/lib", True)])
        self.assertEqual(self.stored(), [])

    def test_global_flag_may_follow_the_action(self):
        self.mount("add", "--global", "--ro", "../lib")
        self.assertEqual(self.stored_globally(), [(self.lib, "/workspaces/lib", True)])

    def test_global_add_keeps_global_settings(self):
        cb.save_global_settings({"speak": True})
        self.mount("--global", "add", "../lib")
        self.assertIs(cb.load_settings(self.global_settings)["speak"], True)

    def test_global_add_ignores_the_current_checkouts_folder(self):
        # Where the box starts decides that folder, so only a start can check it.
        self.mount("--global", "add", "../lib:/workspaces/repo")
        self.assertEqual(self.stored_globally(), [(self.lib, "/workspaces/repo", False)])

    def test_global_add_still_refuses_a_fixed_target(self):
        with self.assertRaises(cb.UsageError):
            self.mount("--global", "add", "../lib:/home/node/.claude")

    def test_ls_shows_global_mounts_marked(self):
        self.mount("--global", "add", "../lib")
        self.assertIn("/workspaces/lib  rw  (global)", self.mount("ls"))

    def test_global_ls_shows_only_global_mounts(self):
        self.mount("--global", "add", "../lib")
        self.mount("add", "../lib:/mnt/lib")
        listed = self.mount("--global", "ls")
        self.assertIn("/workspaces/lib", listed)
        self.assertNotIn("/mnt/lib", listed)
        self.assertNotIn("(global)", listed)

    def test_directory_mount_replaces_the_global_one_on_its_target(self):
        self.mount("--global", "add", "../lib")
        self.mount("add", "--ro", "../lib")
        self.assertEqual(
            cb.directory_mounts(self.workspace),
            [((self.lib, "/workspaces/lib", True), "file")],
        )

    def test_directory_rm_points_at_global(self):
        self.mount("--global", "add", "../lib")
        with self.assertRaisesRegex(cb.CbError, "--global"):
            self.mount("rm", "../lib")
        self.assertEqual(len(self.stored_globally()), 1)

    def test_global_rm_and_prune(self):
        other = os.path.join(self.root, "other")
        os.mkdir(other)
        self.mount("--global", "add", "../lib", "../other")
        self.mount("--global", "rm", "../lib")
        self.assertEqual(self.stored_globally(), [(other, "/workspaces/other", False)])
        self.mount("--global", "prune")
        self.assertEqual(self.stored_globally(), [])

    def test_global_mount_of_the_checkout_itself_is_left_out_there(self):
        self.mount("--global", "add", ".")
        self.assertEqual(cb.directory_mounts(self.workspace), [])
        self.assertEqual(len(cb.directory_mounts(self.lib)), 1)

    def test_a_missing_remembered_source_stops_the_box(self):
        self.mount("add", "../lib")
        os.rmdir(self.lib)
        with self.assertRaises(cb.CbError):
            cb.box_mounts(self.workspace, [])

    def test_skip_missing_drops_a_missing_remembered_source(self):
        other = os.path.join(self.root, "other")
        os.mkdir(other)
        self.mount("--global", "add", "../lib")
        self.mount("add", "../other")
        os.rmdir(self.lib)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            mounts = cb.box_mounts(self.workspace, [], skip_missing=True)
        self.assertEqual(mounts, [(other, "/workspaces/other", False)])
        self.assertIn(self.lib, err.getvalue())

    def test_skip_missing_still_refuses_a_missing_run_mount(self):
        with self.assertRaises(cb.CbError):
            cb.box_mounts(self.workspace, ["../nope"], skip_missing=True)

    def test_skip_missing_mounts_is_a_setting(self):
        cb.save_global_settings({"skip-missing-mounts": True})
        self.assertEqual(
            cb.directory_settings(self.workspace)["skip-missing-mounts"],
            (True, "global"),
        )

    def test_a_single_file_can_be_mounted(self):
        rc = os.path.join(self.root, "npmrc")
        Path(rc).touch()
        self.mount("--global", "add", "--ro", rc + ":/home/node/.npmrc")
        self.assertEqual(self.stored_globally(), [(rc, "/home/node/.npmrc", True)])

    def test_add_stores_the_resolved_spec(self):
        self.mount("add", "../lib:ro")
        self.assertEqual(self.stored(), [(self.lib, "/workspaces/lib", True)])

    def test_add_ro_flag_makes_it_readonly_without_a_target(self):
        self.mount("add", "--ro", "../lib")
        self.assertEqual(self.stored(), [(self.lib, "/workspaces/lib", True)])

    def test_add_ro_flag_may_follow_the_spec(self):
        self.mount("add", "../lib:/mnt/lib", "--ro")
        self.assertEqual(self.stored(), [(self.lib, "/mnt/lib", True)])

    def test_add_ro_flag_refuses_an_explicit_rw(self):
        with self.assertRaises(cb.UsageError):
            self.mount("add", "--ro", "../lib:rw")
        self.assertEqual(self.stored(), [])

    def test_ls_lists_them(self):
        self.mount("add", "../lib")
        self.assertIn("/workspaces/lib", self.mount("ls"))

    def test_rm_by_source(self):
        self.mount("add", "../lib")
        self.mount("rm", "../lib")
        self.assertEqual(self.stored(), [])

    def test_rm_by_target(self):
        self.mount("add", "../lib")
        self.mount("rm", "/workspaces/lib")
        self.assertEqual(self.stored(), [])

    def test_rm_by_target_ignores_a_symlink_of_that_name_on_the_host(self):
        # The target is a path in the box. Here it is a symlink on the host too,
        # and resolving it there would miss the mount.
        link = os.path.join(self.root, "link")
        os.symlink(self.lib, link)
        self.mount("add", "../lib:" + link)
        self.mount("rm", link)
        self.assertEqual(self.stored(), [])

    def test_rm_unknown_is_an_error(self):
        with self.assertRaises(cb.CbError):
            self.mount("rm", "/nothing")

    def test_add_refuses_a_missing_source_and_stores_nothing(self):
        with self.assertRaises(cb.CbError):
            self.mount("add", "../nope")
        self.assertEqual(self.stored(), [])

    def test_add_refuses_a_taken_target(self):
        self.mount("add", "../lib")
        with self.assertRaises(cb.UsageError):
            self.mount("add", self.tmp.name + ":/workspaces/lib")

    def test_add_refuses_a_fixed_target(self):
        with self.assertRaises(cb.UsageError):
            self.mount("add", "../lib:/home/node/.claude")

    def test_add_keeps_other_settings(self):
        cb.save_settings(self.settings, {"docker": True}, self.workspace)
        self.mount("add", "../lib")
        self.assertIs(cb.load_settings(self.settings)["docker"], True)

    def test_add_takes_several_specs(self):
        other = os.path.join(self.root, "other")
        os.mkdir(other)
        self.mount("add", "../lib", "../other:/mnt/other")
        self.assertEqual(
            self.stored(),
            [(self.lib, "/workspaces/lib", False), (other, "/mnt/other", False)],
        )

    def test_add_ro_flag_applies_to_every_spec(self):
        self.mount("add", "--ro", "../lib", "../lib:/mnt/lib")
        self.assertEqual(
            self.stored(),
            [(self.lib, "/workspaces/lib", True), (self.lib, "/mnt/lib", True)],
        )

    def test_add_stores_nothing_if_one_spec_fails(self):
        with self.assertRaises(cb.CbError):
            self.mount("add", "../lib", "../nope")
        self.assertEqual(self.stored(), [])

    def test_add_refuses_two_specs_on_one_target(self):
        with self.assertRaises(cb.UsageError):
            self.mount("add", "../lib", self.tmp.name + ":/workspaces/lib")
        self.assertEqual(self.stored(), [])

    def test_rm_takes_several(self):
        other = os.path.join(self.root, "other")
        os.mkdir(other)
        self.mount("add", "../lib", "../other")
        self.mount("rm", "../lib", "/workspaces/other")
        self.assertEqual(self.stored(), [])

    def test_rm_removes_nothing_if_one_is_unknown(self):
        self.mount("add", "../lib")
        with self.assertRaises(cb.CbError):
            self.mount("rm", "../lib", "/nothing")
        self.assertEqual(self.stored(), [(self.lib, "/workspaces/lib", False)])

    def test_add_and_rm_need_an_argument(self):
        for action in ("add", "rm"):
            with self.assertRaises(cb.UsageError):
                self.mount(action)

    def test_prune_removes_every_mount(self):
        other = os.path.join(self.root, "other")
        os.mkdir(other)
        self.mount("add", "../lib", "../other")
        self.mount("prune")
        self.assertEqual(self.stored(), [])

    def test_prune_keeps_other_settings(self):
        cb.save_settings(self.settings, {"docker": True}, self.workspace)
        self.mount("add", "../lib")
        self.mount("prune")
        self.assertIs(cb.load_settings(self.settings)["docker"], True)

    def test_prune_without_mounts_says_so(self):
        self.assertIn("no mounts", self.mount("prune"))

    def test_prune_takes_no_arguments(self):
        with self.assertRaises(cb.UsageError):
            self.mount("prune", "../lib")

    def test_unknown_action(self):
        with self.assertRaises(cb.UsageError):
            self.mount("purge")

    def test_config_refuses_to_set_mounts(self):
        with self.assertRaises(cb.UsageError):
            cb.set_setting("mounts", "true")


class VolumePruneTest(unittest.TestCase):
    """Which docker commands `cb volume prune` issues, recorded rather than run."""

    def setUp(self):
        self.commands = []
        self.volumes = {"cb-playwright"}
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dangling = (
            "cb-history-aaaa\t/gone/checkout\n"
            "cb-history-bbbb\t{}\n"
            "cb-history-cccc\t\n"
            "not-cb-history-dddd\t/gone\n"
            "cb-scratch-aaaa\t/gone/checkout\n"
            "cb-scratch-bbbb\t{}\n"
        ).format(self.tmp.name, self.tmp.name)

        def record(argv, quiet=False, check=True):
            self.commands.append(list(argv))
            return 0

        def fake_capture(argv):
            if argv[:4] == ["docker", "volume", "inspect", "--format"]:
                return "".join(
                    line + "\n" for line in self.dangling.splitlines()
                    if line.split("\t")[0] in argv[5:]
                )
            if argv[:3] == ["docker", "volume", "inspect"]:
                return "[]" if argv[3] in self.volumes else None
            if argv[:4] == ["docker", "volume", "ls", "-q"]:
                return "".join(line.split("\t")[0] + "\n" for line in self.dangling.splitlines())
            raise AssertionError(argv)

        for name, value in (("run", record), ("capture", fake_capture)):
            self.addCleanup(setattr, cb, name, getattr(cb, name))
            setattr(cb, name, value)

    def prune(self, target):
        with contextlib.redirect_stdout(io.StringIO()):
            return cb.cmd_volume({"yes": True}, ["prune", target])

    def test_playwright_empties_the_volume_instead_of_removing_it(self):
        # Every box has it mounted, so docker would refuse the removal.
        self.prune("playwright")
        self.assertEqual(self.commands, [cb.empty_volume_argv("cb-playwright")])

    def test_playwright_leaves_the_history_alone(self):
        self.prune("playwright")
        self.assertFalse(any(argv[:3] == ["docker", "volume", "rm"] for argv in self.commands))

    def test_all_removes_scratchpads_of_gone_checkouts_only(self):
        self.prune("all")
        removed = [argv for argv in self.commands if argv[:3] == ["docker", "volume", "rm"]]
        self.assertTrue(any("cb-scratch-aaaa" in argv for argv in removed))
        self.assertFalse(any("cb-scratch-bbbb" in argv for argv in removed))

    def test_all_removes_history_of_gone_checkouts_only(self):
        self.prune("all")
        removed = [argv for argv in self.commands if argv[:3] == ["docker", "volume", "rm"]]
        self.assertTrue(any("cb-history-aaaa" in argv for argv in removed))

    def test_all_keeps_history_of_an_existing_checkout(self):
        # Every history volume is dangling between runs now.
        self.prune("all")
        removed = [a for a in self.commands if a[:3] == ["docker", "volume", "rm"]]
        self.assertFalse(any("cb-history-bbbb" in argv for argv in removed))

    def test_all_keeps_unlabelled_history(self):
        self.prune("all")
        removed = [a for a in self.commands if a[:3] == ["docker", "volume", "rm"]]
        self.assertFalse(any("cb-history-cccc" in argv for argv in removed))

    def test_all_says_what_it_skipped(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cb.cmd_volume({"yes": True}, ["prune", "all"])
        self.assertIn("skipped (no label): cb-history-cccc", out.getvalue())

    def test_does_nothing_when_there_is_nothing(self):
        self.volumes = set()
        self.dangling = ""
        self.prune("all")
        self.assertEqual(self.commands, [])

    def test_refuses_an_unknown_target(self):
        with self.assertRaises(cb.UsageError):
            cb.cmd_volume({"yes": True}, ["prune", "history"])

    def test_refuses_without_a_target(self):
        with self.assertRaises(cb.UsageError):
            cb.cmd_volume({"yes": True}, ["prune"])

    def test_asks_before_touching_anything(self):
        # No terminal to answer on, which confirm() takes as a no.
        self.addCleanup(setattr, cb.sys, "stdin", cb.sys.stdin)
        cb.sys.stdin = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(cb.CbError):
            cb.cmd_volume({"yes": False}, ["prune", "all"])
        self.assertEqual(self.commands, [])


class ExecArgvTest(unittest.TestCase):
    def test_runs_the_command_in_the_named_box(self):
        argv = cb.exec_argv("cb-repo-1234abcd", ["claude", "-c"], tty=False)
        self.assertEqual(argv[-3:], ["cb-repo-1234abcd", "claude", "-c"])

    def test_allocates_a_tty_when_there_is_one(self):
        argv = cb.exec_argv("cb-box", ["zsh"], tty=True)
        self.assertIn("--tty", argv)

    def test_asks_for_no_tty_when_there_is_none(self):
        # `docker exec -t` fails outright with "the input device is not a TTY",
        # which is the normal case for a hook or a script.
        argv = cb.exec_argv("cb-box", ["zsh"], tty=False)
        self.assertNotIn("--tty", argv)
        self.assertIn("--interactive", argv)

    def test_forwards_the_terminal_type(self):
        # docker exec otherwise hands the command a bare TERM=xterm, which costs
        # tmux and vim inside the box their colours.
        self.addCleanup(os.environ.pop, "TERM", None)
        os.environ["TERM"] = "xterm-ghostty"
        argv = cb.exec_argv("cb-box", ["zsh"], tty=True)
        self.assertIn("TERM=xterm-ghostty", flag_values(argv, "--env"))

    def test_omits_the_terminal_type_when_unset(self):
        self.addCleanup(os.environ.pop, "TERM", None)
        os.environ.pop("TERM", None)
        argv = cb.exec_argv("cb-box", ["zsh"], tty=True)
        self.assertEqual(flag_values(argv, "--env"), [])

    def test_omits_the_terminal_type_without_a_tty(self):
        # Nothing that is not drawing on a terminal has an opinion about TERM.
        self.addCleanup(os.environ.pop, "TERM", None)
        os.environ["TERM"] = "xterm-ghostty"
        argv = cb.exec_argv("cb-box", ["true"], tty=False)
        self.assertEqual(flag_values(argv, "--env"), [])


class RunningBoxesTest(unittest.TestCase):
    """Boxes from the long-lived lifecycle carry cb.box=1 and idle forever. They
    must not be what `cb exec` picks or `cb ls` lists."""

    def test_asks_only_for_this_generation(self):
        asked = []

        def fake_capture(argv):
            asked.append(argv)
            return ""

        self.addCleanup(setattr, cb, "capture", cb.capture)
        cb.capture = fake_capture
        cb.running_boxes()
        self.assertIn(
            "label={}={}".format(cb.BOX_LABEL, cb.BOX_GENERATION), asked[0]
        )
        self.assertNotEqual(cb.BOX_GENERATION, "1")


class ParsePsRowsTest(unittest.TestCase):
    def test_reads_name_started_and_folder(self):
        rows = cb.parse_ps_rows("cb-a-1-abcd\t5 minutes ago\t/home/u/git/a\n")
        self.assertEqual(rows, [("cb-a-1-abcd", "5 minutes ago", "/home/u/git/a")])

    def test_says_nothing_rather_than_blank_without_a_folder(self):
        self.assertEqual(cb.parse_ps_rows("x\tnow\t\n")[0][2], "-")

    def test_skips_blank_lines(self):
        self.assertEqual(cb.parse_ps_rows("\n\n"), [])


class PickBoxTest(unittest.TestCase):
    """Which running box `cb exec` goes into."""

    ROWS = [
        ("cb-a-11111111-abcd", "1m", "/home/u/git/a"),
        ("cb-a-11111111-ef01", "2m", "/home/u/git/a"),
        ("cb-b-22222222-1234", "3m", "/home/u/git/b"),
        ("cb-c-33333333-abcd", "4m", "/home/u/git/c"),
    ]

    def test_the_only_box_of_the_workspace(self):
        self.assertEqual(cb.pick_box(self.ROWS, "/home/u/git/b", None), "cb-b-22222222-1234")

    def test_no_box_for_the_workspace(self):
        with self.assertRaises(cb.CbError):
            cb.pick_box(self.ROWS, "/home/u/git/z", None)

    def test_several_boxes_name_them(self):
        with self.assertRaises(cb.CbError) as caught:
            cb.pick_box(self.ROWS, "/home/u/git/a", None)
        self.assertIn("cb-a-11111111-ef01", str(caught.exception))

    def test_by_full_name(self):
        self.assertEqual(
            cb.pick_box(self.ROWS, "/x", "cb-a-11111111-ef01"), "cb-a-11111111-ef01"
        )

    def test_by_suffix(self):
        self.assertEqual(cb.pick_box(self.ROWS, "/x", "ef01"), "cb-a-11111111-ef01")

    def test_ambiguous_suffix_is_refused(self):
        with self.assertRaises(cb.CbError):
            cb.pick_box(self.ROWS, "/x", "abcd")

    def test_unknown_name(self):
        with self.assertRaises(cb.CbError):
            cb.pick_box(self.ROWS, "/x", "9999")


class SplitExecArgsTest(unittest.TestCase):
    def test_plain_command(self):
        self.assertEqual(cb.split_exec_args(["ls", "-n"]), (None, ["ls", "-n"]))

    def test_leading_name(self):
        self.assertEqual(cb.split_exec_args(["-n", "abcd", "zsh"]), ("abcd", ["zsh"]))

    def test_needs_a_command(self):
        with self.assertRaises(cb.UsageError):
            cb.split_exec_args(["-n", "abcd"])

    def test_needs_a_name_after_n(self):
        with self.assertRaises(cb.UsageError):
            cb.split_exec_args(["-n"])


class LsTargetTest(unittest.TestCase):
    def test_no_argument_lists_everything(self):
        self.assertIsNone(cb.ls_folder([], "/home/u/git/a"))

    def test_dot_is_the_workspace(self):
        self.assertEqual(cb.ls_folder(["."], "/nowhere/u/a"), "/nowhere/u/a")

    def test_relative_is_against_the_workspace(self):
        self.assertEqual(cb.ls_folder(["../b"], "/nowhere/u/a"), "/nowhere/u/b")

    def test_more_than_one_is_refused(self):
        with self.assertRaises(cb.UsageError):
            cb.ls_folder([".", ".."], "/home/u/git/a")


class RunningBoxFolderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        (base / "real").mkdir()
        (base / "link").symlink_to(base / "real")
        self.base = base

    def boxes(self, folder):
        self.addCleanup(setattr, cb, "capture", cb.capture)
        cb.capture = lambda argv: "cb-a-1-abcd\tnow\t{}\n".format(folder)
        return cb.running_boxes()

    def test_a_box_labelled_with_a_symlink_belongs_to_the_real_path(self):
        rows = self.boxes(self.base / "link")
        self.assertEqual(rows, [("cb-a-1-abcd", "now", str(self.base / "real"))])

    def test_a_box_without_a_folder_stays_without_one(self):
        self.assertEqual(self.boxes("")[0][2], "-")


class FormatTableTest(unittest.TestCase):
    def test_writes_a_header(self):
        lines = cb.format_table([]).splitlines()
        self.assertEqual(lines[0].split(), ["NAME", "STARTED", "FOLDER"])

    def test_keeps_the_header_when_there_is_nothing_to_list(self):
        self.assertEqual(len(cb.format_table([]).splitlines()), 1)

    def test_pads_to_the_widest_cell(self):
        table = cb.format_table([("short", "Up", "/a"), ("much-longer", "Up", "/b")])
        first, second = table.splitlines()[1:]
        self.assertEqual(first.index("Up"), second.index("Up"))


if __name__ == "__main__":
    unittest.main()


class RelocateTest(unittest.TestCase):
    def test_the_moved_directory_itself(self):
        self.assertEqual(cb.relocate("/a/repo", "/a/repo", "/b/new"), "/b/new")

    def test_a_directory_below_it(self):
        self.assertEqual(cb.relocate("/a/repo/sub", "/a/repo", "/b/new"), "/b/new/sub")

    def test_a_shared_prefix_is_not_below(self):
        self.assertIsNone(cb.relocate("/a/repo2", "/a/repo", "/b/new"))


class MvCommandTest(unittest.TestCase):
    """`cb mv` end to end: the directory on disk, the settings store and Claude's
    project directory for real, docker recorded rather than run."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = self.root = os.path.realpath(self.tmp.name)
        self.source = os.path.join(root, "old")
        self.target = os.path.join(root, "new")
        self.lib = os.path.join(self.source, "lib")
        os.makedirs(self.lib)
        self.commands = []
        self.boxes = []
        self.volumes = []

        def record(argv, quiet=False, check=True):
            self.commands.append(list(argv))
            return 0

        def fake_capture(argv):
            if argv[:4] == ["docker", "volume", "ls", "-q"]:
                return "".join(name + "\n" for name, _ in self.volumes)
            if argv[:4] == ["docker", "volume", "inspect", "--format"]:
                return "".join(
                    "{}\t{}\n".format(*v) for v in self.volumes if v[0] in argv[5:]
                )
            if argv[:3] == ["docker", "volume", "inspect"]:
                known = [name for name, _ in self.volumes]
                return "[{}]" if argv[3] in known else None
            raise AssertionError(argv)

        for name, value in (
            ("current_workspace", lambda: root),
            ("run", record),
            ("capture", fake_capture),
            ("running_boxes", lambda: self.boxes),
            ("HOST_CLAUDE_DIR", os.path.join(root, "claude")),
        ):
            self.addCleanup(setattr, cb, name, getattr(cb, name))
            setattr(cb, name, value)
        state = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = os.path.join(root, "state")
        self.addCleanup(
            lambda: os.environ.pop("XDG_STATE_HOME")
            if state is None
            else os.environ.__setitem__("XDG_STATE_HOME", state)
        )
        isolate_config(self, os.path.join(root, "config"))

    def mv(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cb.cmd_mv({"yes": False}, list(args))
        return out.getvalue()

    def test_moves_the_directory(self):
        self.mv("old", "new")
        self.assertTrue(os.path.isdir(os.path.join(self.target, "lib")))
        self.assertFalse(os.path.exists(self.source))

    def test_moves_into_an_existing_directory(self):
        os.mkdir(self.target)
        self.mv("old", "new")
        self.assertTrue(os.path.isdir(os.path.join(self.target, "old", "lib")))

    def test_moves_the_settings_file_and_its_path(self):
        cb.save_settings(cb.settings_path(self.source), {"docker": True}, self.source)
        self.mv("old", "new")
        self.assertFalse(os.path.exists(cb.settings_path(self.source)))
        stored = cb.load_settings(cb.settings_path(self.target))
        self.assertEqual(stored["path"], self.target)
        self.assertIs(stored["docker"], True)

    def test_moves_the_settings_of_a_box_below(self):
        cb.save_settings(cb.settings_path(self.lib), {"force": True}, self.lib)
        self.mv("old", "new")
        moved = os.path.join(self.target, "lib")
        self.assertEqual(cb.load_settings(cb.settings_path(moved))["path"], moved)

    def test_follows_a_mount_from_inside_in_another_box(self):
        other = os.path.join(self.root, "other")
        cb.save_settings(
            cb.settings_path(other),
            {"mounts": [cb.format_mount((self.lib, "/workspaces/lib", True))]},
            other,
        )
        self.mv("old", "new")
        self.assertEqual(
            cb.stored_mounts(cb.load_settings(cb.settings_path(other))),
            [(os.path.join(self.target, "lib"), "/workspaces/lib", True)],
        )

    def test_a_default_mount_target_follows_its_source(self):
        other = os.path.join(self.root, "other")
        cb.save_settings(
            cb.settings_path(other),
            {"mounts": [cb.format_mount((self.source, "/workspaces/old", False))]},
            other,
        )
        self.mv("old", "new")
        self.assertEqual(
            cb.stored_mounts(cb.load_settings(cb.settings_path(other))),
            [(self.target, "/workspaces/new", False)],
        )

    def test_leaves_unrelated_settings_alone(self):
        other = os.path.join(self.root, "other")
        cb.save_settings(cb.settings_path(other), {"docker": True}, other)
        before = os.path.getmtime(cb.settings_path(other))
        self.mv("old", "new")
        self.assertEqual(os.path.getmtime(cb.settings_path(other)), before)

    def test_copies_the_history_volume_and_removes_the_old_one(self):
        old = cb.history_volume(self.source)
        self.volumes = [(old, self.source), ("cb-history-ffff", "/elsewhere")]
        self.mv("old", "new")
        new = cb.history_volume(self.target)
        self.assertEqual(
            self.commands,
            [
                ["docker", "volume", "create", "--label",
                 "cb.folder=" + self.target, new],
                cb.copy_volume_argv(old, new),
                ["docker", "volume", "rm", old],
            ],
        )

    def test_copies_the_scratch_volume_and_renames_the_project_inside(self):
        old = cb.scratch_volume(self.source)
        self.volumes = [(old, self.source)]
        self.mv("old", "new")
        new = cb.scratch_volume(self.target)
        self.assertEqual(
            self.commands,
            [
                ["docker", "volume", "create", "--label",
                 "cb.folder=" + self.target, new],
                cb.copy_volume_argv(old, new),
                cb.rename_scratch_argv(new, "/workspaces/old", "/workspaces/new"),
                ["docker", "volume", "rm", old],
            ],
        )

    def test_scratch_of_a_box_below_keeps_its_project_name(self):
        # lib moves along but keeps its basename, and with it its folder.
        old = cb.scratch_volume(self.lib)
        self.volumes = [(old, self.lib)]
        self.mv("old", "new")
        self.assertFalse(any("sh" in argv and "-c" in argv for argv in self.commands))

    def test_rename_scratch_escapes_like_claude_code(self):
        argv = cb.rename_scratch_argv("v", "/workspaces/old", "/workspaces/new.x")
        self.assertEqual(argv[-2:], ["-workspaces-old", "-workspaces-new-x"])
        self.assertEqual(argv[argv.index("--user") + 1], "root")

    def test_copies_the_history_as_root(self):
        # The image runs as node; the new volume belongs to root.
        argv = cb.copy_volume_argv("old", "new")
        self.assertEqual(argv[argv.index("--user") + 1], "root")

    def test_finds_an_unlabelled_history_by_name(self):
        old = cb.history_volume(self.source)
        self.volumes = [(old, "")]
        self.mv("old", "new")
        self.assertIn(["docker", "volume", "rm", old], self.commands)

    def test_refuses_a_taken_history_volume_before_moving(self):
        self.volumes = [
            (cb.history_volume(self.source), self.source),
            (cb.history_volume(self.target), "/gone"),
        ]
        with self.assertRaises(cb.CbError):
            self.mv("old", "new")
        self.assertTrue(os.path.isdir(self.source))

    def test_refuses_while_a_box_runs_below(self):
        self.boxes = [("cb-lib-1234-abcd", "1 minute ago", self.lib)]
        with self.assertRaises(cb.CbError):
            self.mv("old", "new")
        self.assertTrue(os.path.isdir(self.source))

    def test_refuses_an_existing_target(self):
        os.makedirs(os.path.join(self.target, "old"))
        with self.assertRaises(cb.CbError):
            self.mv("old", "new")

    def test_refuses_a_move_into_itself(self):
        with self.assertRaises(cb.UsageError):
            self.mv("old", "old/lib/deeper")

    def test_refuses_a_missing_source(self):
        with self.assertRaises(cb.CbError):
            self.mv("nope", "new")

    def test_needs_two_arguments(self):
        with self.assertRaises(cb.UsageError):
            self.mv("old")

    def test_moves_claudes_project_directory_with_the_folder(self):
        old = cb.claude_project_dir("/workspaces/old")
        os.makedirs(old)
        self.mv("old", "new")
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.isdir(cb.claude_project_dir("/workspaces/new")))

    def test_keeps_claudes_project_directory_when_another_checkout_shares_it(self):
        old = cb.claude_project_dir("/workspaces/old")
        os.makedirs(old)
        self.volumes = [("cb-history-ffff", "/elsewhere/old")]
        out = self.mv("old", "new")
        self.assertTrue(os.path.isdir(old))
        self.assertIn("shared", out)

    def test_keeps_claudes_project_directory_when_the_new_one_exists(self):
        old = cb.claude_project_dir("/workspaces/old")
        os.makedirs(old)
        os.makedirs(cb.claude_project_dir("/workspaces/new"))
        self.mv("old", "new")
        self.assertTrue(os.path.isdir(old))

    def write_claude_config(self, projects):
        path = cb.claude_config_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as handle:
            json.dump({"userID": "u", "projects": projects}, handle)
        os.chmod(path, 0o600)
        return path

    def read_claude_config(self):
        with open(cb.claude_config_path()) as handle:
            return json.load(handle)

    def test_moves_claudes_project_entry_with_the_folder(self):
        # Trust, allowedTools and mcpServers live there, keyed by the folder.
        path = self.write_claude_config({"/workspaces/old": {"hasTrustDialogAccepted": True}})
        out = self.mv("old", "new")
        config = self.read_claude_config()
        self.assertEqual(config["projects"], {"/workspaces/new": {"hasTrustDialogAccepted": True}})
        self.assertEqual(config["userID"], "u")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertIn("/workspaces/old -> /workspaces/new", out)

    def test_keeps_claudes_project_entry_when_the_new_one_exists(self):
        projects = {"/workspaces/old": {"a": 1}, "/workspaces/new": {"b": 2}}
        self.write_claude_config(projects)
        self.mv("old", "new")
        self.assertEqual(self.read_claude_config()["projects"], projects)

    def test_keeps_claudes_project_entry_when_another_checkout_shares_it(self):
        projects = {"/workspaces/old": {"a": 1}}
        self.write_claude_config(projects)
        self.volumes = [("cb-history-ffff", "/elsewhere/old")]
        self.mv("old", "new")
        self.assertEqual(self.read_claude_config()["projects"], projects)

    def test_moves_without_a_claude_config(self):
        self.mv("old", "new")
        self.assertFalse(os.path.exists(cb.claude_config_path()))

    def test_dry_run_leaves_claudes_project_entry(self):
        projects = {"/workspaces/old": {"a": 1}}
        self.write_claude_config(projects)
        self.addCleanup(setattr, cb, "DRY_RUN", False)
        cb.DRY_RUN = True
        self.mv("old", "new")
        self.assertEqual(self.read_claude_config()["projects"], projects)

    def test_dry_run_changes_nothing(self):
        cb.save_settings(cb.settings_path(self.source), {"docker": True}, self.source)
        self.addCleanup(setattr, cb, "DRY_RUN", False)
        cb.DRY_RUN = True
        self.mv("old", "new")
        self.assertTrue(os.path.isdir(self.source))
        self.assertTrue(os.path.exists(cb.settings_path(self.source)))

    def test_is_a_subcommand(self):
        self.assertEqual(cb.pick_subcommand(["mv", "a", "b"]), ("mv", ["a", "b"]))


class ParsePortTest(unittest.TestCase):
    """docker's -p spec, checked before docker sees it."""

    def test_host_and_container(self):
        self.assertEqual(cb.parse_port("8080:80"), ("", "8080", "80", "tcp"))

    def test_container_only(self):
        self.assertEqual(cb.parse_port("80"), ("", "", "80", "tcp"))

    def test_ip_host_container_and_protocol(self):
        self.assertEqual(
            cb.parse_port("127.0.0.1:53:53/udp"), ("127.0.0.1", "53", "53", "udp")
        )

    def test_ip_without_host_port(self):
        self.assertEqual(cb.parse_port("127.0.0.1::80"), ("127.0.0.1", "", "80", "tcp"))

    def test_ipv6(self):
        self.assertEqual(cb.parse_port("[::1]:8080:80"), ("[::1]", "8080", "80", "tcp"))

    def test_ranges(self):
        self.assertEqual(
            cb.parse_port("8000-8002:9000-9002"), ("", "8000-8002", "9000-9002", "tcp")
        )

    def test_host_range_for_one_container_port(self):
        self.assertEqual(cb.parse_port("8000-8010:80")[1], "8000-8010")

    def test_refuses_ranges_of_different_length(self):
        with self.assertRaises(cb.UsageError):
            cb.parse_port("8000-8001:9000-9002")

    def test_refuses_out_of_range_and_reversed(self):
        for spec in ("0", "65536", "8080:70000", "90-80"):
            with self.assertRaises(cb.UsageError, msg=spec):
                cb.parse_port(spec)

    def test_refuses_garbage_and_unknown_protocol(self):
        for spec in ("", "http", "80:", "a:80", "1:2:3", "80/icmp"):
            with self.assertRaises(cb.UsageError, msg=spec):
                cb.parse_port(spec)

    def test_round_trips(self):
        for spec in ("80", "8080:80", "127.0.0.1::80", "[::1]:8080:80/udp"):
            self.assertEqual(cb.format_port(cb.parse_port(spec)), spec)

    def test_tcp_is_left_implicit(self):
        self.assertEqual(cb.format_port(cb.parse_port("8080:80/tcp")), "8080:80")


class MergePortsTest(unittest.TestCase):
    def test_a_run_port_replaces_a_remembered_one_on_the_same_host_port(self):
        merged = cb.merge_ports(
            [cb.parse_port("8080:80")], [cb.parse_port("8080:81")]
        )
        self.assertEqual(merged, [cb.parse_port("8080:81")])

    def test_another_protocol_is_another_port(self):
        merged = cb.merge_ports([cb.parse_port("53:53")], [cb.parse_port("53:53/udp")])
        self.assertEqual(len(merged), 2)

    def test_two_run_ports_on_one_host_port_are_refused(self):
        with self.assertRaises(cb.UsageError):
            cb.merge_ports([], [cb.parse_port("8080:80"), cb.parse_port("8080:81")])


class PortCommandTest(unittest.TestCase):
    """Remembered ports round-trip through the per-workspace settings file."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.settings = os.path.join(self.tmp.name, "settings.json")
        for name, value in (
            ("current_workspace", lambda: self.tmp.name),
            ("settings_path", lambda path: self.settings),
        ):
            self.addCleanup(setattr, cb, name, getattr(cb, name))
            setattr(cb, name, value)

    def port(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cb.cmd_port({"yes": False}, list(args))
        return out.getvalue()

    def stored(self):
        return cb.load_settings(self.settings).get("ports")

    def test_add_stores_the_normalised_spec(self):
        self.port("add", "8080:80/tcp")
        self.assertEqual(self.stored(), ["8080:80"])

    def test_add_refuses_a_taken_host_port(self):
        self.port("add", "8080:80")
        with self.assertRaises(cb.UsageError):
            self.port("add", "8080:81")

    def test_add_refuses_garbage_and_stores_nothing(self):
        with self.assertRaises(cb.UsageError):
            self.port("add", "http")
        self.assertIsNone(self.stored())

    def test_ls_lists_them(self):
        self.port("add", "8080:80")
        self.assertEqual(self.port("ls"), "8080:80\n")

    def test_rm_by_spec_or_host_port(self):
        self.port("add", "8080:80")
        self.port("add", "9000:9000")
        self.port("rm", "8080:80")
        self.port("rm", "9000")
        self.assertEqual(self.stored(), [])

    def test_rm_unknown_is_an_error(self):
        with self.assertRaises(cb.CbError):
            self.port("rm", "1234")

    def test_config_refuses_to_set_ports(self):
        with self.assertRaises(cb.UsageError):
            cb.set_setting("ports", "true")

    def test_is_a_subcommand(self):
        self.assertEqual(cb.pick_subcommand(["port", "ls"]), ("port", ["ls"]))
