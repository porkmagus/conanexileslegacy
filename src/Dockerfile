# syntax=docker/dockerfile:1
#
# Conan Exiles Legacy (UE4) dedicated server, Windows depot through Wine.
#
# Base: Ubuntu 26.04 LTS "Resolute Raccoon", pinned by digest. The digest is the
# identity; Dependabot bumps it and CI rebuilds the candidate before anything is
# promoted. 24.04 remains reproducible with
#   docker build --build-arg UBUNTU_IMAGE=ubuntu:24.04 ...
# which is the control build for comparing userspace changes on one host/kernel.
ARG UBUNTU_IMAGE=ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd
# The labels are separate arguments because Docker cannot split a reference
# into name and digest. tools/check_base_labels.py fails the build if they drift
# from UBUNTU_IMAGE, so a Dependabot digest bump cannot leave a lying label.
ARG BASE_NAME=ubuntu:26.04
ARG BASE_DIGEST=sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd

# --------------------------------------------------------------------------
# Python dependencies: built once, installed into a root-owned venv, then
# copied into the runtime image without pip, setuptools or a build toolchain.
# --------------------------------------------------------------------------
FROM ${UBUNTU_IMAGE} AS python-deps

SHELL ["/bin/bash", "-o", "pipefail", "-c"]
ARG DEBIAN_FRONTEND=noninteractive
# Ubuntu's archive occasionally stalls on IPv6 from CI runners; bound every
# fetch and retry instead of hanging a build for ten minutes.
ARG APT_OPTS="-o Acquire::Retries=3 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 -o Acquire::ForceIPv4=true"

RUN apt-get $APT_OPTS update \
    && apt-get $APT_OPTS install -y --no-install-recommends \
        ca-certificates \
        python3 \
        python3-venv \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /tmp/requirements.txt
RUN python3 -m venv /opt/conand/venv \
    && /opt/conand/venv/bin/python -m pip install \
        --disable-pip-version-check \
        --no-cache-dir \
        --require-hashes \
        --only-binary=:all: \
        -r /tmp/requirements.txt \
    && rm -f /tmp/requirements.txt \
    # The runtime never installs anything: drop pip, setuptools and their
    # console scripts so they cannot be used to mutate the venv at runtime.
    && rm -rf /opt/conand/venv/lib/python*/site-packages/pip \
              /opt/conand/venv/lib/python*/site-packages/pip-* \
              /opt/conand/venv/lib/python*/site-packages/setuptools \
              /opt/conand/venv/lib/python*/site-packages/setuptools-* \
              /opt/conand/venv/lib/python*/site-packages/_distutils_hack \
              /opt/conand/venv/lib/python*/site-packages/pkg_resources \
              /opt/conand/venv/bin/pip \
              /opt/conand/venv/bin/pip3 \
              /opt/conand/venv/bin/pip3.*

# --------------------------------------------------------------------------
# Runtime image
# --------------------------------------------------------------------------
FROM ${UBUNTU_IMAGE} AS runtime

ARG VERSION=1.3.0
ARG REVISION=unknown
ARG CREATED=unknown
# Redeclared here so the values are in scope for LABEL: an ARG declared before
# the first FROM is only available to FROM lines until it is redeclared.
ARG BASE_NAME
ARG BASE_DIGEST

LABEL org.opencontainers.image.title="Conan Exiles Legacy — Dedicated Server for Docker" \
      org.opencontainers.image.description="Legacy (UE4) Conan Exiles dedicated server under Wine: verified Legacy installs, portable server bundles, reproducible mod locks, configuration profiles, player-aware scheduled restarts, WAL-safe local and encrypted offsite backups, read-only metrics and a real A2S health check." \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.source="https://github.com/porkmagus/conanexileslegacy" \
      org.opencontainers.image.url="https://github.com/porkmagus/conanexileslegacy" \
      org.opencontainers.image.documentation="https://github.com/porkmagus/conanexileslegacy#readme" \
      org.opencontainers.image.base.name="docker.io/library/${BASE_NAME}" \
      org.opencontainers.image.base.digest="${BASE_DIGEST}" \
      org.opencontainers.image.vendor="Porkmagus" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.created="${CREATED}"

SHELL ["/bin/bash", "-o", "pipefail", "-c"]
ARG DEBIAN_FRONTEND=noninteractive
ARG APT_OPTS="-o Acquire::Retries=3 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 -o Acquire::ForceIPv4=true"
ARG STEAMCMD_URL=https://steamcdn-a.akamaihd.net/client/installer/steamcmd_linux.tar.gz
# Wine selection. The default is the distribution's security-maintained build
# with 32-bit Wine installed (the v1.2 behaviour). Both alternatives are
# experimental and are not the default:
#   WINE32=0      omit wine32:i386. Measured: 1.903 GB vs 2.682 GB (saves
#                 779 MB) because it also drops the i386 dependency set; a win64
#                 prefix and `wine cmd` work without it, but the real game is
#                 unqualified, so this is not the default.
#   WINE_FLAVOR=winehq  use WineHQ stable from its signed repository (resolute,
#                 amd64-only). Measured installed size is larger than the distro
#                 package, so it is not selected.
ARG WINE_FLAVOR=distro
ARG WINE32=1

ENV LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    TZ=UTC \
    HOME=/home/conan \
    WINEPREFIX=/wine \
    WINEARCH=win64 \
    WINEDEBUG=-all \
    WINEDLLOVERRIDES="mscoree,mshtml=" \
    PYTHONPATH=/opt/conand \
    PATH=/opt/conand/venv/bin:/opt/steamcmd:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

# Only what the runtime needs: Wine, a headless X server, Python and SteamCMD's
# 32-bit loader. No VNC, no Redis, no supervisor, no crudini, no pip.
# Wine 10 is Ubuntu's security-maintained stable; see
# docs/development/v1.3-dependencies.md for the WineHQ comparison and measured
# sizes.
# hadolint ignore=DL3008,DL3015
RUN set -eux; \
    case "$WINE_FLAVOR" in distro|winehq) ;; *) echo "unknown WINE_FLAVOR=$WINE_FLAVOR"; exit 1 ;; esac; \
    case "$WINE32" in 0|1) ;; *) echo "WINE32 must be 0 or 1"; exit 1 ;; esac; \
    dpkg --add-architecture i386; \
    apt-get $APT_OPTS update; \
    # The base image pins package versions from its build date. `install` does
    # not upgrade packages that are already present, so a CVE fixed in a newer
    # security pocket (for example glibc 2.43-2ubuntu2.8) would never arrive.
    # Upgrade first, keep conffiles: this is the "cold build fetches current
    # security packages" rule. It shares the install layer below, so the cost is
    # build-time fetch and a larger layer, not an extra layer. Plain `upgrade`
    # never adds or removes packages: a fix that needs a new binary package
    # must be added to the install list by hand.
    apt-get $APT_OPTS -y -o "Dpkg::Options::=--force-confold" upgrade; \
    base="age ca-certificates curl tar gzip locales procps python3 sqlite3 tzdata xauth xvfb lib32gcc-s1 lib32stdc++6"; \
    if [ "$WINE_FLAVOR" = "winehq" ]; then \
        apt-get $APT_OPTS install -y --no-install-recommends $base gnupg; \
        install -d -m 0755 /etc/apt/keyrings; \
        curl --fail --silent --show-error --location --proto '=https' --tlsv1.2 \
            https://dl.winehq.org/wine-builds/winehq.key \
            | gpg --dearmor --yes -o /etc/apt/keyrings/winehq-archive.key; \
        chmod 0644 /etc/apt/keyrings/winehq-archive.key; \
        printf '%s\n' \
            'Types: deb' \
            'URIs: https://dl.winehq.org/wine-builds/ubuntu' \
            'Suites: resolute' \
            'Components: main' \
            'Architectures: amd64' \
            'Signed-By: /etc/apt/keyrings/winehq-archive.key' \
            > /etc/apt/sources.list.d/winehq.sources; \
        apt-get $APT_OPTS update; \
        apt-get $APT_OPTS install -y --install-recommends winehq-stable; \
    else \
        packages="$base wine wine64"; \
        if [ "$WINE32" = "1" ]; then packages="$packages wine32:i386"; fi; \
        apt-get $APT_OPTS install -y --no-install-recommends $packages; \
    fi; \
    command -v wine >/dev/null || { echo "the selected Wine flavour did not install a wine command"; exit 1; }; \
    locale-gen C.UTF-8; \
    rm -rf /var/lib/apt/lists/*; \
    ln -sf /usr/bin/wine /usr/local/bin/wine64

# The 26.04 base ships Canonical's pebble service manager as a 10.6 MB Go binary
# (not dpkg-owned). This container runs its own supervisor and never starts it;
# the unused binary only carries a stale Go stdlib with seven open CVEs, so it
# and its empty state directory are removed. `test` keeps that promise honest.
RUN rm -rf /usr/bin/pebble /var/lib/pebble \
    && test ! -e /usr/bin/pebble

RUN useradd --system --create-home --user-group --shell /usr/sbin/nologin conan \
    && mkdir -p /opt/steamcmd /conanexiles /backups /run/conand /var/lib/conand \
    && curl --fail --silent --show-error --location \
        --proto '=https' --tlsv1.2 \
        --retry 3 --retry-all-errors \
        "$STEAMCMD_URL" \
        | tar --extract --gzip --directory /opt/steamcmd \
    && chown -R conan:conan /opt/steamcmd /conanexiles /backups /home/conan /var/lib/conand

# Runtime dependencies are hash-locked and pre-installed; nothing is installed
# at runtime and no service user can write to the venv.
COPY --from=python-deps /opt/conand/venv /opt/conand/venv

WORKDIR /
COPY cond /opt/conand/cond
COPY bin/conand /usr/local/bin/conand
COPY usr/bin/rconcli /usr/bin/rconcli
COPY entrypoint.sh /entrypoint.sh
COPY install.txt /install.txt

# `conand doctor` reports the base reference from /etc/conand-image.json, which
# this RUN writes from the build arguments (no registry access at runtime).
RUN chmod 0755 /entrypoint.sh /usr/local/bin/conand /usr/bin/rconcli \
    && python3 -c "import sys; sys.path.insert(0, '/opt/conand'); import cond.cli" \
    && python3 -c "import boto3, prometheus_client" \
    && /usr/local/bin/conand --version \
    && test -w /conanexiles && test -w /backups \
    && printf '{"base_name":"%s","base_digest":"%s","version":"%s","revision":"%s"}\n' \
        "$BASE_NAME" "$BASE_DIGEST" "$VERSION" "$REVISION" > /etc/conand-image.json

VOLUME ["/conanexiles", "/wine", "/backups"]
EXPOSE 7777/udp 7778/udp 27015/udp 25575/tcp

# SIGTERM is translated by the runtime into the game's normal Ctrl+C path.
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=30s --timeout=15s --start-period=3600s --retries=3 \
    CMD ["/usr/local/bin/conand", "healthcheck"]

ENTRYPOINT ["/entrypoint.sh"]
CMD ["serve"]
