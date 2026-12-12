# syntax=docker/dockerfile:1
#
# Conan Exiles Legacy (UE4) dedicated server, Windows depot through Wine.
# Ubuntu 24.04 ships Wine 9.x, which is what this fork has been validated on.
FROM ubuntu:24.04

ARG VERSION=1.2.0
ARG REVISION=unknown
ARG CREATED=unknown

LABEL org.opencontainers.image.title="Conan Exiles Legacy — Dedicated Server for Docker" \
      org.opencontainers.image.description="Legacy (UE4) Conan Exiles dedicated server under Wine: verified Legacy installs, Workshop collections, atomic mod generations, player-aware scheduled restarts, WAL-safe local and encrypted offsite backups, read-only metrics and a real A2S health check." \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.source="https://github.com/porkmagus/conanexileslegacy" \
      org.opencontainers.image.url="https://github.com/porkmagus/conanexileslegacy" \
      org.opencontainers.image.documentation="https://github.com/porkmagus/conanexileslegacy#readme" \
      org.opencontainers.image.base.name="docker.io/library/ubuntu:24.04" \
      org.opencontainers.image.vendor="Porkmagus" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.created="${CREATED}"

ARG DEBIAN_FRONTEND=noninteractive
ARG STEAMCMD_URL=https://steamcdn-a.akamaihd.net/client/installer/steamcmd_linux.tar.gz

ENV LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    TZ=UTC \
    HOME=/home/conan \
    WINEPREFIX=/wine \
    WINEARCH=win64 \
    WINEDEBUG=-all \
    WINEDLLOVERRIDES="mscoree,mshtml=" \
    PATH=/opt/steamcmd:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

# Only what the runtime needs: Wine, a headless X server, Python and SteamCMD's
# 32-bit loader. No VNC, no Redis, no supervisor, no crudini.
# hadolint ignore=DL3008,DL3015
RUN dpkg --add-architecture i386 \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
        age \
        ca-certificates \
        curl \
        tar \
        gzip \
        locales \
        procps \
        python3 \
        python3-pip \
        sqlite3 \
        tzdata \
        xauth \
        xvfb \
        wine \
        wine64 \
        wine32:i386 \
        lib32gcc-s1 \
        lib32stdc++6 \
    && locale-gen C.UTF-8 \
    && rm -rf /var/lib/apt/lists/* \
    && ln -sf /usr/bin/wine /usr/local/bin/wine64

RUN useradd --system --create-home --user-group --shell /usr/sbin/nologin conan \
    && mkdir -p /opt/steamcmd /conanexiles /backups /run/conand /var/lib/conand \
    && curl --fail --silent --show-error --location --retry 3 "$STEAMCMD_URL" \
        | tar --extract --gzip --directory /opt/steamcmd \
    && chown -R conan:conan /opt/steamcmd /conanexiles /backups /home/conan /var/lib/conand

WORKDIR /
# Runtime dependencies are hash-locked; see src/requirements.txt. They are only
# imported when the matching feature is enabled.
COPY requirements.txt /tmp/requirements.txt
RUN python3 -m pip install --no-cache-dir --require-hashes --break-system-packages \
        --disable-pip-version-check -r /tmp/requirements.txt \
    && rm -f /tmp/requirements.txt

COPY cond /opt/conand/cond
COPY bin/conand /usr/local/bin/conand
COPY usr/bin/rconcli /usr/bin/rconcli
COPY entrypoint.sh /entrypoint.sh
COPY install.txt /install.txt

RUN chmod 0755 /entrypoint.sh /usr/local/bin/conand /usr/bin/rconcli \
    && python3 -c "import sys; sys.path.insert(0, '/opt/conand'); import cond.cli" \
    && /usr/local/bin/conand --version

VOLUME ["/conanexiles", "/wine", "/backups"]
EXPOSE 7777/udp 7778/udp 27015/udp 25575/tcp

# SIGTERM is translated by the runtime into the game's normal Ctrl+C path.
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=30s --timeout=15s --start-period=3600s --retries=3 \
    CMD ["/usr/local/bin/conand", "healthcheck"]

ENTRYPOINT ["/entrypoint.sh"]
CMD ["serve"]
