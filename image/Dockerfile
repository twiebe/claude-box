# syntax=docker/dockerfile:1

# uv, Go and OpenTofu all come out of their official images rather than an
# installer script: uv is only packaged from Debian forky/sid onwards, trixie's
# Go is 1.24 while upstream is at 1.26 - a gap Go's own toolchain policy does
# not expect - and OpenTofu is in no Debian suite at all, which leaves upstream's
# image as the only source that is neither `curl | sh` nor a release tarball off
# GitHub. Each gets a stage of its own because `COPY --from=` does not expand
# variables.
#
# The version ARGs sit here, before the first FROM, because that is the only
# place a global ARG exists: the global scope ends at the first FROM, and an ARG
# after it belongs to that stage alone. Declared further down, GO_VERSION would
# expand to the empty string and the build would fail with
# `invalid reference format` on "golang:-trixie".
#
# The values below are a floor, not the intent: cb looks up the newest release of
# each and passes it in with --build-arg, so a build gets current toolchains
# without anyone editing this file. They still have to be concrete here. A moving
# tag - golang:trixie, uv:latest - is re-resolved on every build, which would put
# a Go release in the middle of a `cb update-claude` that meant to redo one npm
# install and invalidate every layer below Go. These are what a bare
# `docker build` in this directory gets, and what cb falls back to when a lookup
# is down; bump them when the gap gets embarrassing, not routinely.
#
# WITH_GO, WITH_TOFU, WITH_KUBERNETES, WITH_PYTHON and WITH_CDS are global for
# the same reason. Unlike
# the other toggles they cannot be a shell condition inside a RUN: all of them
# arrive by COPY --from, and an `if` would have to copy the payload in and
# delete it afterwards, which leaves it in the layer. The stage aliases below
# pick an empty directory instead, so `go`, `tofu`, `kubernetes` and `cds` name
# something either way and the COPY lines further down need no knowledge of the
# toggle.
ARG UV_VERSION=0.12.1
ARG GO_VERSION=1.26.5
ARG TOFU_VERSION=1.12.6
ARG KUBECTL_VERSION=1.37.1
ARG TASK_VERSION=3.54.0
ARG CDS_VERSION=0.57.0
ARG WITH_GO=0
ARG WITH_TOFU=0
ARG WITH_KUBERNETES=0
ARG WITH_PYTHON=0
ARG WITH_CDS=0

# Same shape as tofu below: the uv image is scratch with /uv and /uvx in it.
FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv-bin
FROM node:26-trixie-slim AS python-1
COPY --from=uv-bin /uv /uvx /opt/uv/
FROM node:26-trixie-slim AS python-0
RUN mkdir -p /opt/uv
FROM python-${WITH_PYTHON} AS uv

FROM golang:${GO_VERSION}-trixie AS go-1
FROM node:26-trixie-slim AS go-0
RUN mkdir -p /usr/local/go
FROM go-${WITH_GO} AS go

# The -minimal tag is what upstream documents for exactly this use: it carries
# the tofu binary at /usr/local/bin/tofu and nothing else - no shell, so no RUN
# can happen in it. Hence the extra stage below: the enabled variant is a plain
# node layer that lifts the binary into a directory of its own, because the
# alias trick needs both variants to offer the same path and the disabled one
# has no file to offer.
FROM ghcr.io/opentofu/opentofu:${TOFU_VERSION}-minimal AS tofu-bin
FROM node:26-trixie-slim AS tofu-1
COPY --from=tofu-bin /usr/local/bin/tofu /opt/tofu/tofu
FROM node:26-trixie-slim AS tofu-0
RUN mkdir -p /opt/tofu
FROM tofu-${WITH_TOFU} AS tofu

# Same shape as tofu: registry.k8s.io/kubectl is distroless, carries the binary
# at /bin/kubectl, and its tag keeps the "v" that cb strips from the version.
FROM registry.k8s.io/kubectl:v${KUBECTL_VERSION} AS kubectl-bin
FROM node:26-trixie-slim AS kubernetes-1
COPY --from=kubectl-bin /bin/kubectl /opt/kubernetes/kubectl
FROM node:26-trixie-slim AS kubernetes-0
RUN mkdir -p /opt/kubernetes
FROM kubernetes-${WITH_KUBERNETES} AS kubernetes

# cdsctl, the command line of OVHcloud's CDS, built from source. Upstream's
# last binary release is 0.54.1 while its tags and servers moved on to 0.57,
# and a cdsctl that old can start runs but fails on history, status, jobs and
# events against a current server.
#
# A shallow git clone of the tag rather than the module proxy that go-task
# comes from: the cds module redirects two of its own packages to
# subdirectories via replace directives, which `go install <pkg>@<version>`
# refuses, and those subdirectories carry go.mod files of their own, so the
# proxy's module zip leaves them out and a build from it cannot resolve them.
#
# The flags are those of upstream's cli/cdsctl/Makefile for its -nokeychain
# variant: static, and without the keychain, because a box has no D-Bus and no
# secret-tool for the keychain build to talk to. Log in with CDS_API_URL and
# CDS_TOKEN in the environment. The -X values are what `cdsctl version` shows,
# and the server compares that version with its own.
FROM golang:${GO_VERSION}-trixie AS cds-1
ARG CDS_VERSION
RUN git clone --quiet --depth 1 --branch v${CDS_VERSION} \
      https://github.com/ovh/cds /src/cds \
    && cd /src/cds/cli/cdsctl \
    && CGO_ENABLED=0 go build -trimpath -tags nokeychain -ldflags "-s -w \
         -X github.com/ovh/cds/sdk.VERSION=${CDS_VERSION} \
         -X github.com/ovh/cds/sdk.GOOS=$(go env GOOS) \
         -X github.com/ovh/cds/sdk.GOARCH=$(go env GOARCH) \
         -X github.com/ovh/cds/sdk.GITHASH=$(git rev-parse HEAD) \
         -X github.com/ovh/cds/sdk.BUILDTIME=$(date -u +%d/%m/%y-%H:%M:%S) \
         -X github.com/ovh/cds/sdk.BINARY=cdsctl" \
         -o /opt/cds/cdsctl .
FROM node:26-trixie-slim AS cds-0
RUN mkdir -p /opt/cds
FROM cds-${WITH_CDS} AS cds

# go-task, the `task` next to just: both are what projects reach for instead of
# make, and a Taskfile.yml is as common now as a justfile. Not a feature: a
# checkout with a Taskfile can do nothing without it, and ~45 MB is small next
# to what the features cost. just comes from apt; task is in no Debian suite,
# so it is built here from the Go module proxy with the same Go as above, which
# keeps it off GitHub release downloads. Only the binary and its zsh completion
# leave the stage.
FROM golang:${GO_VERSION}-trixie AS task
ARG TASK_VERSION
RUN CGO_ENABLED=0 GOBIN=/opt/task go install -trimpath -ldflags='-s -w' \
      github.com/go-task/task/v3/cmd/task@v${TASK_VERSION} \
    && /opt/task/task --completion zsh > /opt/task/_task

# Debian trixie rather than Alpine: projects get built inside this container,
# and musl costs more there than Alpine's fresher packages gain. Every tool
# comes from the distro repos - no `wget | sh`, no GitHub release downloads.
# The only exceptions are claude-code (npm, the whole point of the box) plus uv,
# Go, OpenTofu and kubectl, all copied out of official images (see above),
# go-task, built from the Go module proxy in a stage of its own, and cdsctl,
# built from a git clone of its tag in another.
FROM node:26-trixie-slim

# Feature toggles (WITH_*) default to off, every one of them and every one added
# later: a toolchain is in the image because someone asked for it, never because
# it happened to exist when the image was first built. cb passes a --build-arg
# per feature from `cb image-config`; a bare `docker build` in this directory
# produces the same lean image cb builds for a fresh install.
ARG TZ=Europe/Berlin
ENV TZ="$TZ"

# C.UTF-8 works without locale-gen. The previous setup exported
# LC_ALL=en_US.UTF-8 without ever generating that locale, so every invocation
# ran into "Cannot set LC_ALL to default locale". For de_DE.UTF-8, install
# `locales` and generate the locale during the build.
ENV LANG=C.UTF-8

# Not read by cb - kept because tools probe it to tell a throwaway container
# apart from a workstation, Claude Code among them.
ENV DEVCONTAINER=true
ENV CLAUDE_CODE_FORCE_SYNC_OUTPUT=1

# Base image scope: what Claude Code needs plus what building code needs.
# Anything that is per-project or personal taste (starship, direnv, language
# toolchains beyond the ones below) belongs in the project, not here.
# trixie versions as of this commit:
#   git-delta 0.18.2  fzf 0.60.3  gh 2.46.0
#   cmake 3.31.6  curl 8.14.1  sqlite3 3.46.1
#
# Python, ffmpeg and pandoc are not in this list: each is a feature, further
# down.
#
# Every entry below names the command that breaks without it. The ones added
# most recently:
#   cmake    `cargo build` in any crate with a CMake-driven -sys dependency.
#            Not a niche case: audiopus_sys, aws-lc-sys and friends all shell
#            out to it from build.rs and fail with "is `cmake` not installed?"
#            before a single line of the crate itself compiles. The box already
#            ships build-essential, pkg-config, clang and cbindgen - cmake was
#            the one hole left in that set.
#   curl     Anything probing a local endpoint: `curl localhost:3000/health`
#            during a manual smoke test, and most upstream install snippets.
#            Missing entirely, not merely unlinked.
#   sqlite3  `sqlite3 <db> '<query>'` - checking SQL semantics by hand against
#            a dev database, which the app's own binary cannot answer.
#   time     `/usr/bin/time -v <cmd>` - wall clock, peak RSS and exit status for
#            a whole command or pipeline. zsh's `time` is a builtin that reports
#            none of that, so measuring what a build or a test run actually
#            costs otherwise means timestamping by hand.
#   iproute2        `ss -ltnp` - which process listens on a port, when a dev
#                   server will not start or a test cannot connect.
#   netcat-openbsd  `nc -zv host port` - whether something answers at all,
#                   below the protocol curl speaks.
#   openssh-client  `git push` over ssh, with the host's agent from
#                   `cb --ssh`; without it git has no ssh to call.
#   gnupg           `git commit -S` and `git verify-commit`, with the host's
#                   agent and public keys from `cb --gpg`; the private
#                   keys stay on the host.
RUN apt-get update && apt-get install -y --no-install-recommends \
  build-essential \
  ca-certificates \
  cmake \
  curl \
  fzf \
  gh \
  git \
  gnupg \
  git-lfs \
  git-delta \
  iproute2 \
  jq \
  just \
  less \
  lua5.4 \
  netcat-openbsd \
  openssh-client \
  pkg-config \
  procps \
  sqlite3 \
  sudo \
  time \
  tmux \
  tzdata \
  vim \
  zsh \
  && rm -rf /var/lib/apt/lists/*

# Rust costs ~1.5 GB with its toolchain, which is why it is the first thing
# worth leaving off in a box that never builds Rust. Off by default like every
# feature; `cb image-config rust true` turns it on.
#
# just is not here - it is a general task runner that merely ships next to Rust
# in Debian, and losing it with --without-rust would be a surprise. It sits in
# the base apt block above.
#
# The other four are what `cargo xwin build` shells out to, further down:
#   lld          `lld-link`, the linker it sets for the MSVC target.
#   llvm         `llvm-lib`, the archiver it sets for C dependencies. cargo-xwin
#                can only fall back on the toolchain's llvm-ar if the llvm-tools
#                component is installed, which it is not.
#   nasm         Assembly in -sys crates, such as aws-lc-sys on x86_64-windows.
#   ninja-build  The generator it forces on every CMake-driven -sys crate.
ARG WITH_RUST=0
RUN if [ "$WITH_RUST" = 1 ]; then \
      apt-get update \
      && apt-get install -y --no-install-recommends \
        rustup clang cbindgen lld llvm nasm ninja-build \
      && rm -rf /var/lib/apt/lists/*; \
    fi

# Docker-in-Docker, used by boxes started with CB_DIND=true. Only the binaries
# live here; the daemon is started per container by cb-dockerd, because the
# image has no init to run the systemd unit this package ships and because
# nothing of /var/lib/docker may end up in a layer.
#
# docker-cli is a Recommends of docker.io and would be dropped by
# --no-install-recommends; containerd, runc and iptables are hard dependencies
# and come along on their own. fuse-overlayfs is the storage driver for the
# normal case - see cb-dockerd for why overlay2 is not.
#
# docker-compose is trixie's 2.26.1, i.e. Compose v2. It installs the CLI
# plugin at /usr/libexec/docker/cli-plugins/docker-compose and symlinks
# /usr/bin/docker-compose to it, so `docker compose up` and the older
# `docker-compose up` are the same binary. Without it `docker compose` exits
# with "'compose' is not a docker command", which is what any project driving
# its dev stack from a compose file hits first.
#
# It comes from trixie main like everything else here; Docker's own apt repo is
# not needed and would break the no-third-party-repo rule at the top of this
# file. Note the name: docker-compose-v2 is a Ubuntu package and does not exist
# in Debian.
#
# docker-buildx is the BuildKit client. Without it `docker build` falls back to
# the deprecated classic builder, and anything asking for BuildKit - cb itself
# when run inside a box, any Dockerfile with a `# syntax` line or COPY --chmod -
# fails with "BuildKit is enabled but the buildx component is missing".
ARG WITH_DOCKER=0
RUN if [ "$WITH_DOCKER" = 1 ]; then \
      apt-get update \
      && apt-get install -y --no-install-recommends \
        docker.io \
        docker-cli \
        docker-buildx \
        docker-compose \
        fuse-overlayfs \
      && rm -rf /var/lib/apt/lists/*; \
    fi

# Replaces zsh-in-docker, which downloaded a script from GitHub that wrote its
# own ~/.zshrc with powerlevel10k, TERM=xterm and a bash-only PROMPT_COMMAND.
# This is a small global config built from what apt installed anyway.
# /etc/zsh/zshrc is sourced BEFORE ~/.zshrc, so a shell config of your own
# inside the container overrides this without conflicting.
# Deliberately written without a single '$' so nothing gets expanded at build
# time; '<(...)' does the same job as '$(...)' when sourcing.
RUN cat >> /etc/zsh/zshrc <<'ZSHRC'

# --- claude-box ---
HISTSIZE=50000
SAVEHIST=50000
setopt hist_ignore_all_dups hist_reduce_blanks inc_append_history
unsetopt share_history

autoload -Uz compinit && compinit

command -v fzf >/dev/null && source <(fzf --zsh)

PROMPT='%F{cyan}box%f %~ %# '
ZSHRC

ARG USERNAME=node

# sudo used to be a no-op: no sudoers entry, and node has no password.
# Either do it properly or leave the package out.
#
# The env_keep line keeps CB_DIND across sudo, which would otherwise drop the
# environment cb-dockerd reads it from - both for cb-entry, which starts it at
# the beginning of every box, and for reaching it by hand.
RUN printf 'Defaults env_keep += "CB_DIND"\n%s ALL=(ALL) NOPASSWD:ALL\n' "$USERNAME" > /etc/sudoers.d/$USERNAME \
  && chmod 0440 /etc/sudoers.d/$USERNAME

# dockerd creates its socket as root:docker with mode 0660, so this membership
# is all that stands between node and "permission denied while trying to connect
# to the Docker daemon socket". groupadd -f because the docker.io package has
# usually created the group already.
RUN groupadd -f docker && usermod -aG docker "$USERNAME"

# /workspaces is only the parent - the repo is bind-mounted into
# /workspaces/<project> at runtime, and Docker creates that subdirectory itself.
RUN mkdir -p /usr/local/share/npm-global /commandhistory /workspaces /home/node/.claude \
  && chown -R $USERNAME:$USERNAME /usr/local/share/npm-global /commandhistory /workspaces /home/node/.claude

WORKDIR /workspaces
USER $USERNAME

ENV NPM_CONFIG_PREFIX=/usr/local/share/npm-global
ENV PATH=$PATH:/usr/local/share/npm-global/bin
ENV SHELL=/bin/zsh
ENV EDITOR=vim
ENV VISUAL=vim
ENV COLORTERM=truecolor

# Lives on the persistent volume.
ENV HISTFILE=/commandhistory/.zsh_history

# The toolchain download happens here, as node - cbindgen and just already
# come from apt, so there is nothing to build via cargo. Deliberately ahead of
# claude-code: this layer is ~1.5 GB and must not be invalidated by a version
# bump of the layer below it.
ENV CARGO_HOME=/home/node/.cargo
ENV RUSTUP_HOME=/home/node/.rustup
ENV PATH=/home/node/.cargo/bin:$PATH
ARG WITH_RUST=0
RUN if [ "$WITH_RUST" = 1 ]; then rustup default stable; fi

# ~250 MB, and above claude-code for the same cache reason as Rust.
#
# GOPATH stays at its default (/home/node/go); only its bin/ needs to be on PATH
# so that binaries from `go install` are runnable.
COPY --from=go /usr/local/go /usr/local/go
ENV PATH=/usr/local/go/bin:/home/node/go/bin:$PATH

# sqlx-cli, for projects whose schema is managed by SQLx. Without it
# `sqlx database reset`, `sqlx migrate run` and `cargo sqlx prepare` - the
# commands behind the usual `make reset-db` and `make prepare` targets - cannot
# run at all.
#
# rustls rather than the default native-tls, which is what keeps libssl-dev out
# of the image; the rest of the default feature set is unchanged. `sqlite` is
# the bundled build, so it compiles libsqlite3 itself with the C toolchain from
# build-essential.
#
# --locked builds against the crate's own Cargo.lock, so the pin below fixes the
# whole dependency tree and not just the top-level version. 0.9.0 wants
# rustc >= 1.94, which `rustup default stable` above satisfies.
#
# The registry cache is dropped afterwards: it is ~300 MB of index and .crate
# files that go stale long before the image is rebuilt, and cargo refetches what
# a project actually needs.
#
# Part of the rust feature rather than a feature of its own: a box with Rust
# is a box that may meet an SQLx schema, and the toggle only ever meant "rust,
# and remember to also turn this on".
#
# Above claude-code for the usual cache reason - this is a from-source build of
# several minutes and must not be redone for a claude-code release.
ARG SQLX_VERSION=0.9.0
RUN if [ "$WITH_RUST" = 1 ]; then \
      cargo install sqlx-cli@${SQLX_VERSION} --locked \
        --no-default-features \
        --features rustls,postgres,mysql,sqlite,completions,sqlx-toml \
      && rm -rf "$CARGO_HOME/registry" "$CARGO_HOME/git"; \
    fi

# cargo-xwin, for `cargo xwin build --target x86_64-pc-windows-msvc` without a
# Windows machine. Its apt dependencies are in the rust block further up.
#
# The Microsoft CRT and Windows SDK are not in the image: cargo-xwin downloads
# them on first use, and using it means accepting Microsoft's license for them.
# That decision belongs to whoever runs the build, not to the image.
#
# --locked and the registry cleanup as for sqlx-cli above. 0.23.1 wants
# rustc >= 1.89. Below sqlx-cli so that a bump here does not rebuild it.
ARG CARGO_XWIN_VERSION=0.23.1
RUN if [ "$WITH_RUST" = 1 ]; then \
      rustup target add x86_64-pc-windows-msvc \
      && cargo install cargo-xwin@${CARGO_XWIN_VERSION} --locked \
      && rm -rf "$CARGO_HOME/registry" "$CARGO_HOME/git"; \
    fi

# Cargo's target directory, moved off the bind mount.
#
# /workspaces/<project> is a bind mount of the host checkout, which on macOS is
# virtiofs. Building there is slow and, worse, corrupts .rlibs. An ENV rather
# than a line in /etc/zsh/zshrc so it reaches every process - a non-interactive
# `cb exec cargo test`, a build an editor spawns, a hook - and not only
# interactive shells.
#
# One directory per box rather than per project, which is what a box already is:
# the workspace path cb mounts at is unique per repo, so a box holds one
# checkout. Not a volume, deliberately: this is rebuildable state, and every
# run starts from a clean slate.
#
# Must stay BELOW the `cargo install` above, otherwise that build's
# intermediates land here and ship inside the image.
ENV CARGO_TARGET_DIR=/home/node/.cache/cargo-target

# The shared libraries Chromium dlopen()s at startup - libnss3, the libatk and
# libgtk set, the fonts - and nothing else. Without them a browser that is
# installed perfectly well refuses to launch, and the failure reads like a
# broken test suite rather than a missing package.
#
# This apt install is the only part of a Playwright setup that needs root,
# which is the whole reason it is baked in. A project installs its own browser
# fine as node; `install-deps` is the step that otherwise leaves it reaching
# for `sudo npx playwright install-deps chromium` by hand.
#
# No browser binary here, deliberately. Playwright resolves the browser
# revision from the @playwright/test version a project has installed, and
# `playwright install` removes revisions it does not need - so a baked-in
# browser is ~110 MB that the first project run deletes. Projects download
# their own, once per revision per machine: cb mounts a volume shared by every
# box over the directory created below.
#
# @latest rather than a pin for the same reason: the apt package list for
# chromium barely moves between Playwright releases, and nothing here is
# supposed to track any project's lockfile.
#
# The `apt-get update` is not redundant. install-deps shells out to `apt-get
# install` without refreshing first, and every apt block above ends by wiping
# /var/lib/apt/lists - so without this the build dies on "Unable to locate
# package libnss3" for two dozen packages that trixie does in fact carry.
#
# Stays this low in the file even though it is now a small layer: a change here
# must not invalidate the Rust toolchain and the sqlx-cli build above it.
#
# The feature is called playwright-deps rather than playwright because that is
# all it is. Under the old name Claude in a box went looking for Playwright,
# found no module, no package and an empty browser cache, and concluded the
# feature was missing. The note below closes the rest of that gap: it goes to
# /etc/claude-code/CLAUDE.md, the managed-policy memory Claude Code loads on
# Linux in every session, because ~/.claude is the host's directory
# bind-mounted in and nothing written there at build time would survive. A
# stub `playwright` binary was the alternative and does not work: npx resolves
# the package, not PATH, and a venv's own entry point shadows anything here.
ARG WITH_PLAYWRIGHT_DEPS=0
RUN <<'EOF'
set -e
[ "$WITH_PLAYWRIGHT_DEPS" = 1 ] || exit 0
sudo apt-get update
sudo npx --yes playwright@latest install-deps chromium
sudo rm -rf /var/lib/apt/lists/* /root/.npm
sudo mkdir -p /etc/claude-code
sudo tee /etc/claude-code/CLAUDE.md >/dev/null <<'NOTE'
# Playwright in this box

The system libraries Chromium needs are already installed (the image's
playwright-deps feature). Playwright itself and its browsers are not: install
them per project, at the version the project pins.

- Node: `npm install` (or `npm i -D @playwright/test` if the project has none),
  then `npx playwright install chromium`.
- Python: inside a venv, `pip install playwright`, then
  `playwright install chromium`.

Do not run `playwright install-deps` or `install --with-deps`: that needs root
and is already done. Browsers go to ~/.cache/ms-playwright, a volume every box
shares, so a revision some box already downloaded is there to reuse.
NOTE
EOF

# The mount point of cb's shared browser volume, created here so that it and
# ~/.cache above it belong to node. Docker copies the mount point's ownership
# into a fresh volume; without the directory it creates both as root, and
# neither `playwright install` nor cargo (CARGO_TARGET_DIR) can write there.
# Unconditional because cb mounts the volume whatever the image was built with.
RUN mkdir -p /home/node/.cache/ms-playwright

# OpenTofu, for a checkout whose infrastructure is code: `tofu init`,
# `tofu plan` and `tofu apply` against its .tf files. Not in Debian, so it comes
# out of upstream's -minimal image via the stages at the top of this file.
#
# A directory rather than the bare binary into /usr/local/bin, and an ENV to
# reach it: that is the same shape as Go above, and it is what makes
# --without-tofu a no-op instead of a build failure - the disabled stage hands
# over an empty directory, and copying one costs nothing. The PATH entry then
# names a directory that exists but is empty, exactly as /usr/local/go does.
#
# ~100 MB of static Go binary, so it sits below the layers above it that are
# expensive to redo, and a TOFU_VERSION bump invalidates this layer alone.
COPY --from=tofu /opt/tofu /opt/tofu
ENV PATH=/opt/tofu:$PATH

# kubectl and kustomize, for a checkout that deploys to Kubernetes:
# `kustomize build overlays/dev | kubectl apply -f -`, `kubectl diff -k`.
#
# kubectl comes out of upstream's image like tofu, not from trixie, because of
# its version skew policy: a client is supported against servers one minor
# version either side of it, and trixie's 1.32 is five minors behind upstream -
# old enough that clusters on a current release are outside that window.
#
# kustomize has no such policy to break, so it stays with the apt rule at the
# top of this file. The standalone binary rather than only the copy embedded in
# `kubectl kustomize`: that one can build but not `kustomize edit`, and
# Makefiles and CI scripts call `kustomize` by name.
#
# No kubeconfig here: cluster credentials are per project and per person, and
# the box gets them the same way it gets any other secret, not from the image.
#
# Small layers, below everything expensive, so a KUBECTL_VERSION bump
# invalidates them and the claude-code layer alone.
COPY --from=kubernetes /opt/kubernetes /opt/kubernetes
ENV PATH=/opt/kubernetes:$PATH
ARG WITH_KUBERNETES=0
RUN if [ "$WITH_KUBERNETES" = 1 ]; then \
      sudo apt-get update \
      && sudo apt-get install -y --no-install-recommends kustomize \
      && sudo rm -rf /var/lib/apt/lists/*; \
    fi

# cdsctl, from its stage at the top. Same shape as tofu: a directory on PATH that
# is empty when the feature is off. A static binary of ~25 MB, so it sits down
# here where a CDS_VERSION bump invalidates nothing expensive.
COPY --from=cds /opt/cds /opt/cds
ENV PATH=/opt/cds:$PATH

# Python: trixie's python3 with pip and venv, uv, and IPython.
#
# python3 is marked externally-managed (PEP 668), so a bare `pip3 install`
# outside a virtualenv refuses to touch the system site-packages. That is the
# intended behaviour - use `python3 -m venv` or uv. python3-pip is here for use
# *inside* those environments, python3-venv for creating them.
#
# IPython is a `uv tool install` rather than trixie's ipython3, so it tracks
# upstream like uv itself does. Installed as root into /opt/uv-tools with its
# entry point in /usr/local/bin, so it is on every PATH and does not live under
# /home/node; pinned to the apt interpreter so uv never downloads one of its own.
#
# uv arrives by COPY --from like tofu, which is why the stage picked at the top
# decides whether there is a uv at all; the apt and IPython half is a plain RUN.
# Low in the file: small layers, and a UV_VERSION bump must not invalidate
# anything expensive.
COPY --from=uv /opt/uv /opt/uv
ENV PATH=/opt/uv:$PATH
ARG WITH_PYTHON=0
RUN if [ "$WITH_PYTHON" = 1 ]; then \
      sudo apt-get update \
      && sudo apt-get install -y --no-install-recommends \
           python3 python3-pip python3-venv \
      && sudo rm -rf /var/lib/apt/lists/* \
      && sudo env UV_TOOL_DIR=/opt/uv-tools UV_TOOL_BIN_DIR=/usr/local/bin \
           /opt/uv/uv tool install --no-cache --python /usr/bin/python3 ipython; \
    fi

# ffmpeg and pandoc used to sit in the base apt block, where together they were
# half of its download: ffmpeg alone pulls in 231 packages, llvm and mesa among
# them, 111 of the block's 270 MB; pandoc is 26 MB to fetch and 200 MB on disk.
# As features they cost nothing in a box that never converts media or documents.
#
# Two layers rather than one, so toggling either redoes only its own, and low in
# the file for the same reason as everything around them: a toggle here must not
# invalidate the Rust toolchain or the sqlx-cli build.
ARG WITH_FFMPEG=0
RUN if [ "$WITH_FFMPEG" = 1 ]; then \
      sudo apt-get update \
      && sudo apt-get install -y --no-install-recommends ffmpeg \
      && sudo rm -rf /var/lib/apt/lists/*; \
    fi

ARG WITH_PANDOC=0
RUN if [ "$WITH_PANDOC" = 1 ]; then \
      sudo apt-get update \
      && sudo apt-get install -y --no-install-recommends pandoc \
      && sudo rm -rf /var/lib/apt/lists/*; \
    fi

# openscad-mcad is only a Recommends of openscad, so --no-install-recommends
# would leave out the library that `use <MCAD/...>` expects.
#
# xvfb and xauth are for PNG previews. A box has no display, and without one
# `openscad -o x.png` prints no error, segfaults (exit 139) and leaves a 0-byte
# file; it needs `xvfb-run -a openscad -o x.png x.scad`. STL needs no display.
# xauth is a separate package that xvfb-run dies without.
ARG WITH_OPENSCAD=0
RUN if [ "$WITH_OPENSCAD" = 1 ]; then \
      sudo apt-get update \
      && sudo apt-get install -y --no-install-recommends \
        openscad openscad-mcad xvfb xauth \
      && sudo rm -rf /var/lib/apt/lists/*; \
    fi

# go-task, from its stage at the top. Down here because the binary changes with
# every TASK_VERSION and GO_VERSION bump, and that must not invalidate anything
# expensive. The completion goes where Debian's zsh looks for vendor ones, next
# to just's.
COPY --from=task /opt/task/task /usr/local/bin/task
COPY --from=task /opt/task/_task /usr/share/zsh/vendor-completions/_task

# The only COPYs from the build context, and the reason they sit this low: a
# COPY is cached on the content of what it copies, so every edit to one of these
# scripts invalidates the layer and everything below it. Further up - where
# cb-dockerd used to be - "below it" meant the Rust toolchain, the Go copy, the
# from-source sqlx-cli build and the Playwright apt layer, so fixing a comment in
# a 90-line shell script cost a multi-GB rebuild. Nothing between here and the
# top needs either file: both are read at container start, never during the
# build. cb-entry is what cb runs as every box's command; it starts cb-dockerd.
# cb-say is `say`, which a box started with --speak uses to speak on the host.
# cb-relay is how a box started with --gpg, or with --ssh-key, on the Mac
# reaches the host's gpg agent or cb's ssh filter.
COPY --chmod=0755 cb-dockerd /usr/local/bin/cb-dockerd
COPY --chmod=0755 cb-entry /usr/local/bin/cb-entry
COPY --chmod=0755 cb-say /usr/local/bin/say
COPY --chmod=0755 cb-relay /usr/local/bin/cb-relay

# Skills every box offers, among them /speak, which tells Claude how and when to
# use `say`. They go to the managed-policy directory for the reason the
# Playwright note does: ~/.claude is the host's, bind-mounted in, and nothing
# written there at build time survives. Claude Code loads skills from
# /etc/claude-code/.claude/skills like from ~/.claude/skills.
COPY skills/ /etc/claude-code/.claude/skills/

# claude-code is not in this file. It changes more often than everything above
# together, and cb installs it from Dockerfile.claude on top of the image this
# file produces (claude-box:base), so `cb update-claude` never builds a layer
# of this one - not even when the build cache for it is gone.

# What this image was actually built with, so `docker inspect` can answer it.
# cb reads this label rather than its own state file: the file only remembers
# what to build next time and may be lost or hand-edited, while the label
# travels with the image it describes.
#
# Last instructions on purpose - a LABEL is metadata and rebuilding it costs
# nothing, so it must not sit above a layer that is expensive to redo.
ARG WITH_GO
ARG WITH_TOFU
ARG WITH_CDS
LABEL cb.features="cds=${WITH_CDS},docker=${WITH_DOCKER},ffmpeg=${WITH_FFMPEG},go=${WITH_GO},kubernetes=${WITH_KUBERNETES},openscad=${WITH_OPENSCAD},pandoc=${WITH_PANDOC},playwright-deps=${WITH_PLAYWRIGHT_DEPS},python=${WITH_PYTHON},rust=${WITH_RUST},tofu=${WITH_TOFU}"

# Which versions those features came out at. Worth recording now that cb resolves
# them instead of this file fixing them: "what uv is in the box" otherwise has no
# answer short of running it. Re-declared because the global ARGs above ended at
# the first FROM, same as WITH_GO and WITH_TOFU.
ARG UV_VERSION
ARG CDS_VERSION
ARG GO_VERSION
ARG KUBECTL_VERSION
ARG TASK_VERSION
ARG TOFU_VERSION
LABEL cb.versions="cds=${CDS_VERSION},go=${GO_VERSION},kubectl=${KUBECTL_VERSION},task=${TASK_VERSION},tofu=${TOFU_VERSION},uv=${UV_VERSION}"

# cb-entry starts cb-relay for the ssh filter (CB_SSH_ADDR). cb asks for this
# before it relies on that on the Mac: an older image would start the box
# without the agent and say nothing.
LABEL cb.ssh-relay=1
