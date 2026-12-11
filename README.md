# claude-box

`cb` runs Claude Code in a throwaway Docker container - a *box* - with the
current directory mounted in. Every invocation is a fresh `docker run --rm`: the
box lives exactly as long as the claude (or shell) it was started for, and
several boxes can run for the same checkout at once.

What survives a run lives outside the container:

- **`~/.claude`** from the host is bind-mounted into every box, so login,
  `settings.json`, plugins and per-project history are set up once and shared.
- **The checkout** is mounted at `/workspaces/<name>`, unique per repo, so
  Claude keeps transcripts, memory and trust per project as it does on the host.
- **Shell history** is a Docker volume per checkout (`cb-history-<hash>`).
- **Claude Code's temporary directory** (`/tmp/claude-1000`, scratchpads
  included) is a Docker volume per checkout too (`cb-scratch-<hash>`), so a
  resumed session finds its scratchpad again. It needs an image from
  `cb update-claude` on or after this change; an older one starts without it
  and says so.
- **Playwright browsers** are one volume shared by every box (`cb-playwright`).

The image is based on `node:26-trixie-slim` with git, gh, build-essential,
cmake, just, go-task and the usual command-line tools. Heavier toolchains are
opt-in [image features](#image-features-cb-image-config).

## Install

```sh
git clone https://github.com/twiebe/claude-box.git ~/.local/share/claude-box
~/.local/share/claude-box/install.sh
```

`install.sh` symlinks `bin/cb` into `~/.local/bin` and the zsh completion
`completions/_cb` into `~/.local/share/zsh/site-functions`. Override the
targets with `CB_BIN_DIR` and `CB_COMPLETION_DIR`. For the completion to load,
that directory has to be on `fpath` before `compinit` runs:

```zsh
fpath=("${XDG_DATA_HOME:-$HOME/.local/share}/zsh/site-functions" $fpath)
```

`install.sh` is safe to run again. To update, `git pull` in the checkout - the
links point into it. `uninstall.sh` removes the links and lists what cb created
(images, volumes, settings) without touching it.

Requirements: Python 3 and Docker with BuildKit - Docker Desktop, OrbStack, or
docker plus buildx on Linux. Rootless podman via podman-docker works too.

## Quick start

```sh
cd ~/git/myproject
cb enable git ~/git   # allow boxes at the top of any git checkout under ~/git
cb                    # builds the image on first use, then starts claude
```

Arguments cb does not know, or anything after `--`, go to claude:

```sh
cb --continue         # same as cb run --continue
cb -- -p "fix the failing test"
cb shell              # zsh instead of claude
```

## Where boxes may start

A box hands the directory it is started in to an agent, so starting one in the
wrong place - `$HOME`, `/`, wherever a stray `cd` landed - is the expensive
mistake. cb refuses unless a tag file (`.CLAUDEBOXDIR.TAG`) in the directory or
one of its parents allows it:

```sh
cb enable all [DIR]   # boxes anywhere in DIR and below
cb enable git [DIR]   # only in directories that are the top of a git checkout
cb disable [DIR]      # nowhere in DIR and below, whatever is above
cb untag [DIR]        # remove DIR's tag; the next one up applies again
cb enabled [DIR]      # whether a box may start here, and which tag decides
```

DIR defaults to the current directory, and the nearest tag wins. `--force`
skips the check for one run; `cb config force true` skips it for every run in
this directory.

## Box settings: `cb config`

Each directory has its own settings, stored under
`~/.config/claude-box/projects/`. A flag applies to that run only;
`cb config` makes it stick. `cb config --global` sets a default for every
directory that has no value of its own, stored in
`~/.config/claude-box/settings.json`. Flag beats directory setting beats
global setting beats default (all off).

A directory is identified by its real path, with every symlink resolved, so
`/home/you/repo` and `/var/home/you/repo` on Fedora Atomic desktops are one box
with one set of settings. The same goes for `cb enable` tags: the ones that count
sit at or above the real directory, not above a symlink leading to it.

`~/.config/claude-box/` (or `$XDG_CONFIG_HOME/claude-box/`) holds only what
you told cb - settings, mounts, ports, image features - and can be synced
between machines, macOS and Linux alike. Paths under the home directory are
stored as `~/...`, so `~/src/repo` finds its settings whether home is
`/Users/thomas` or `/var/home/twiebe`. What belongs to one machine stays in
`~/.local/state/claude-box/`. Settings from before this move from there to
the config directory the next time cb runs.

| Setting     | Flag                             | Effect                                                                                           |
| ----------- | -------------------------------- | ------------------------------------------------------------------------------------------------ |
| `docker`    | `--docker` / `--no-docker`       | Runs a Docker daemon inside the box, as a privileged container. Needs the `docker` image feature. |
| `ssh`       | `--ssh` / `--no-ssh`             | Forwards the host's ssh agent, so `git push` over ssh works. Keys stay in the agent. Linux and macOS. |
| `ssh-keys`  | `--ssh-key KEY` (repeatable)     | Only these keys of the agent, see below. `--ssh-key` implies `--ssh`. |
| `gpg`       | `--gpg` / `--no-gpg`             | Forwards the host's gpg agent and public keys, so `git commit -S` works. Private keys stay on the host. Needs gnupg on the host. Linux and macOS. |
| `force`     | `--force`                        | Starts even where no tag allows it.                                                              |
| `speak`     | `--speak` / `--no-speak`         | Lets `say` in the box speak on the host, see [Speech](#speech-cb---speak). Linux and macOS.       |
| `skip-missing-mounts` |                        | Skips a remembered mount whose source is not on this machine, with a warning, instead of refusing to start. For one config synced to several machines. `-v` still refuses a missing source. |

`--ssh-agent` and `--gpg-agent` still work as the old names of `--ssh` and
`--gpg`, and settings files that say `ssh-agent` or `gpg-agent` are read as
`ssh` and `gpg`.

`ssh` on macOS, without `ssh-keys`, hands the box the agent OrbStack and
Docker Desktop offer in their VM, with every key in it. Everywhere else, and
on macOS with `ssh-keys`, cb puts a filter in front of every agent on the
host: `$SSH_AUTH_SOCK`, and each `IdentityAgent` that `ssh -G` reports for
the hosts in `~/.ssh/config` (and for `Host *`), such as 1Password's or
Secretive's. The box sees their keys as one agent's, and each signature is
made by the agent that holds the key. It sees and signs with the listed keys
only, or every key where none are listed, and cannot add, remove or lock
keys. On Linux the
filter's socket is mounted; on macOS it is relayed over TCP with a token, like
the gpg agent, which needs an image from `cb rebuild-image` after this change.
The filter logs to `~/.local/state/claude-box/ssh-filter.log`.

Where no agent runs on the host, cb starts one for the box, behind the
filter, and ends it with the box. It holds the keys in `~/.ssh` that need no
passphrase: the listed ones, found by their `.pub`, or the ones `ssh-add`
loads by default (`id_ed25519`, `id_rsa`, ...). cb asks for no passphrase. A
default key that has one is skipped with a warning, and a listed one stops
the run: start an agent and `ssh-add` it.

A key is named by its fingerprint as `ssh-add -l` prints it, or by its public
key file (a private key file stands for the `.pub` beside it):

```sh
cb --ssh-key ~/.ssh/deploy_repo.pub                    # this run only
cb config ssh-keys SHA256:abc...,~/.ssh/github.pub     # every run here
cb config ssh-keys none                                # every key again
```

`--ssh-key` replaces the stored keys for that run. The agent cannot limit a
key to some repositories, since what it signs names none; a deploy key per
repository, given with `--ssh-key`, does that on the server.

`gpg` gives the box the agent's extra socket (`gpgconf --list-dirs
agent-extra-socket`), which can sign and decrypt but not export or change keys.
On Linux the socket is bind-mounted. On macOS a socket on the Mac's filesystem
does not reach the VM the box runs in, so cb relays it over TCP on the Mac's
loopback, the way it does for `say`; every connection has to present a token
cb hands only to that box, and the relay logs to
`~/.local/state/claude-box/gpg-relay.log`. The public keys and ownertrust are
exported with `gpg --export` at every start and imported into the box's own
keyring, which also works where gpg keeps them in keyboxd. The box's gpg runs
with `no-autostart`, so an unreachable agent is an error, not a silent local
agent without keys. On Linux, if the host's agent restarts, boxes started before
lose it until they are restarted; the Mac's relay reconnects on its own.

```sh
cb config                  # every setting for this directory, and where its value comes from
cb config docker           # one setting
cb config docker true      # remember it
cb config --prune          # drop settings of directories that no longer exist
cb config --global         # the global defaults, and where each comes from
cb config --global speak true   # every directory speaks unless it says otherwise
```

A global `force true` turns off the directory gate everywhere, like
`cb enable all /` would.

`cb config` also shows how many mounts and ports are remembered, and which
features and tool versions the current image was built with.

## Extra mounts: `cb mount` and `-v`

The checkout is always mounted. Other directories - a sibling repo, a data
directory - are added per run with `-v`, or remembered for every run in this
directory with `cb mount`:

```sh
cb -v ../shared-lib                      # this run only
cb mount add ../shared-lib               # every run started here
cb mount add --ro ~/datasets/big         # read-only
cb mount add ~/notes:/notes              # at an explicit path in the box
cb mount add ../lib-a ../lib-b           # several at once
cb mount ls
cb mount rm ../shared-lib                # by source or by target
cb mount rm ../lib-a /workspaces/lib-b   # several at once
cb mount prune                           # forget every mount of this directory
```

The spec is `SRC[:DST][:ro]`, close to docker's `-v`. Relative sources are
resolved against the current directory. Without `DST` a mount lands at
`/workspaces/<name of SRC>` - the path it would have in its own box, so
Claude's per-project state lines up between the two. A `-v` on a remembered
target replaces that mount for one run, for example to make it read-only once.
`add` and `rm` with several arguments change all of them or, if one fails,
none; `add --ro` makes every one of them read-only.

`--global` remembers mounts for every directory, stored next to the global
settings in `~/.config/claude-box/settings.json`:

```sh
cb mount --global add --ro ~/.npmrc:/home/node/.npmrc
cb mount --global ls                     # only the global ones
cb mount --global rm ~/.npmrc
cb mount --global prune
```

A box gets the global mounts, then the directory's, then the run's `-v`; each
replaces an earlier one on the same target. `cb mount ls` shows what a box in
the current directory gets, global mounts marked `(global)`. A global mount of a
checkout at its usual `/workspaces/<name>` is left out in that checkout, since
cb mounts it there anyway; any other global mount on the checkout's folder stops
the box with an error.

A remembered mount whose source is missing stops the box too. When the same
config is synced to machines that do not all have every directory,
`cb config --global skip-missing-mounts true` skips those with a warning instead.

Single files can be mounted too. Give them an explicit `DST`, since the
default `/workspaces/<name>` is rarely where a file belongs. A file mount holds
on to the file it found at the start: a tool that saves by writing a new file
and renaming it over the old one (many editors, `sed -i`, git) leaves the box
with the old content until it is restarted. Mount the directory instead when
the box has to follow such changes.

## Published ports: `cb port` and `--port`

To reach a dev server in the box from the host, publish its port. Specs use
docker's `-p` syntax, `[IP:][HOST:]CONTAINER[/PROTO]`, ranges allowed:

```sh
cb --port 3000                           # this run; docker picks a free host port
cb port add 127.0.0.1:8080:8080          # every run, fixed host port, localhost only
cb port add 5173:5173
cb port ls
cb port rm 8080                          # by spec or by host port
```

Without an IP the port listens on every interface of the host. Without a host
port docker picks one, and `docker port <box>` shows which. Remembered ports
apply to every box of the checkout, so a second box fails on a fixed host port
the first one holds.

## Speech: `cb --speak`

A box started with `--speak` (or `cb config speak true`, or
`cb config --global speak true` for every box) can talk: `say TEXT`, or
`echo TEXT | say`, inside it speaks on the host. cb forks a small speaker
for the box before it starts docker, and the speaker ends with the box.

- The text goes to the speech command on stdin and never into a command line,
  so whatever an agent says is only ever heard. More than 4 KiB is cut.
- `say` returns once the text is delivered; the host speaks it afterwards.
  Boxes take turns, so two never talk at once.
- On Linux the speaker listens on a unix socket under `$XDG_RUNTIME_DIR`,
  whose directory is mounted at `/run/cb-speak`. On macOS the box runs in a VM
  no such socket reaches, so the speaker listens on `127.0.0.1` and the box
  reaches it as `host.docker.internal` (OrbStack and Docker Desktop).

The speech command is a line for `sh` that reads the text on stdin. The
default is `spd-say --wait --pipe-mode` on Linux and `say -f -` on macOS; set
`CB_SPEAK_COMMAND` on the host for another voice, for example
[Piper](https://github.com/OHF-Voice/piper1-gpl) with the German voice
Thorsten:

```sh
python3 -m venv ~/.local/share/piper/venv
~/.local/share/piper/venv/bin/pip install piper-tts
~/.local/share/piper/venv/bin/python -m piper.download_voices --data-dir ~/.local/share/piper de_DE-thorsten-high
ln -s ~/.local/share/piper/venv/bin/piper ~/.local/bin/piper    # or anywhere on PATH
```

On Linux, streamed to PipeWire:

```sh
export CB_SPEAK_COMMAND='piper -m ~/.local/share/piper/de_DE-thorsten-high.onnx --output-raw 2>/dev/null | pw-play --raw --format s16 --rate 22050 --channels 1 -'
```

On macOS, through a WAV file, since `afplay` cannot read stdin:

```sh
export CB_SPEAK_COMMAND='d=$(mktemp -d) && piper -m ~/.local/share/piper/de_DE-thorsten-high.onnx -f "$d/say.wav" 2>/dev/null && afplay "$d/say.wav"; rm -rf "$d"'
```

Claude does not speak on its own just because it can: the image ships a
`/speak` skill, and a session talks only after `/speak` (sparse: when done, or
waiting for you), `/speak chatty` (plus short status updates) - `/speak off`
ends it. It speaks German, for the German voice, and opens each message with a
"Huhu, ich bin's wieder." or the like, so the first words are not lost. The skill lives in `image/skills/`,
which the image copies to `/etc/claude-code/.claude/skills/`, so every box has
it whatever host it runs on.

For a meeting, `cb speech` on the host quiets every box at once, the running
ones included:

```sh
cb speech pause 30m    # quiet for 30 minutes from now (2h, 1h30m, 90s, 45 = minutes)
cb speech off          # quiet until `cb speech on`
cb speech on
cb speech              # on, off, or paused until when
```

A new pause replaces the one before, counted from now. What a box says
meanwhile is dropped, not saved up for later. The switch is `speech.json` in
`~/.local/state/claude-box/`, which the speakers read before each message.

What the speaker has to say about failures goes to `speak.log` in
`~/.local/state/claude-box/`. `say` itself is part of the image, so an image
built before this feature needs a `cb rebuild-image`.

## Image features: `cb image-config`

All boxes share one image, `claude-box:latest`, which is Claude Code on top of
`claude-box:base`. Toolchains are features of the base image, all off by
default:

| Feature           | Adds                                                                     |
| ----------------- | ------------------------------------------------------------------------ |
| `cds`             | cdsctl, the CDS command line, built from the newest tag at build time    |
| `docker`          | docker engine and buildx, for `cb --docker`                              |
| `ffmpeg`          | ffmpeg                                                                   |
| `go`              | Go, newest release at build time                                         |
| `kubernetes`      | kubectl (upstream, current) and kustomize                                |
| `openscad`        | OpenSCAD with MCAD, xvfb for PNG (`xvfb-run -a openscad -o x.png x.scad`) |
| `pandoc`          | pandoc                                                                   |
| `playwright-deps` | the system libraries Chromium needs for Playwright, not Playwright itself |
| `python`          | python3, pip, venv, uv and IPython                                       |
| `rust`            | rustup with stable, clang, cbindgen, sqlx-cli, cargo-xwin for Windows (MSVC) builds |
| `tofu`            | OpenTofu, newest release at build time                                   |

`cb image-config` only records what the next build should contain. Nothing is
rebuilt until asked:

```sh
cb image-config                # every feature, and where the image on disk differs
cb image-config rust true
cb rebuild-image               # build with the recorded features
```

Or in one step, which records the choice as well:

```sh
cb rebuild-image --with-rust --without-go
cb rebuild-image --no-cache    # from scratch, e.g. for newer apt packages
```

The choice is kept in `~/.config/claude-box/image.json`. The image also
carries it as a label, so `docker inspect` remains the authority on what was
actually built.

`cb update-claude` installs the newest Claude Code on top of the existing base
image - seconds instead of a full rebuild. Running boxes keep their version
until they exit.

## Working with running boxes

```sh
cb ls [DIR]              # running boxes, all or those of DIR
cb exec CMD…             # run CMD in this directory's box
cb exec -n NAME CMD…     # in a specific box, by name or its last 4 characters
```

## Housekeeping

```sh
cb volume prune playwright   # empty the shared browser cache
cb volume prune all          # that, plus shell history and scratchpads of
                             # checkouts that are gone
cb mv SRC DST                # move a checkout along with its settings, mounts,
                             # shell history, scratchpads and Claude history
```

`--dry-run` makes any command print what it would run instead of running it;
`-y` answers prompts with yes. `cb --help` has the full reference.

## Repository layout

- `bin/cb` - the CLI; finds `image/` relative to its own real path
- `image/` - the Dockerfiles and the scripts copied into the image;
  `image/skills/` holds the Claude Code skills every box offers
- `completions/_cb` - zsh completion
- `tests/` - `python3 -m unittest discover -s tests`
- `install.sh`, `uninstall.sh`
