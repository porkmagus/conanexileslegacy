FROM ubuntu:24.04

LABEL maintainer="Paul Steinlechner"

ENV TIMEZONE=Europe/Vienna \
    DEBIAN_FRONTEND=noninteractive \
    CONANEXILES_MASTERSERVER=1 \
    CONANEXILES_Game_RconPlugin_RconEnabled=0 \
    CONANEXILES_Game_RconPlugin_RconPassword= \
    CONANEXILES_Game_RconPlugin_RconPort=25575 \
    CONANEXILES_Game_RconPlugin_RconMaxKarma=60 \
    CONANEXILES_Engine_Core.Log_LogStreaming=Warning \
    CONANEXILES_Engine_Core.Log_LogModController=Warning \
    CONANEXILES_Engine_Core.Log_LoglevelActorContainer=Warning \
    CONANEXILES_Game_/Script/ConanSandbox.ConanGameMode_PeriodicBackupInterval=900

RUN dpkg --add-architecture i386 \
    && apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates crudini python3 python3-rcon redis-tools supervisor unzip curl xvfb xauth wget rsync net-tools wine wine64 wine32:i386 lib32gcc-s1 lib32stdc++6 fonts-wine x11vnc strace cabextract procps tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && ln -s /usr/bin/wine /usr/local/bin/wine64

WORKDIR /
COPY . /

RUN ln -snf /usr/share/zoneinfo/$TIMEZONE /etc/localtime \
    && echo $TIMEZONE > /etc/timezone \
    && chmod +x /entrypoint.sh \
    && cd /usr/bin/ \
    && chmod +x conanexiles_controller rconcli steamcmd_setup

EXPOSE 7777/udp 7778/udp 27015/udp 25575/tcp

VOLUME ["/conanexiles"]

ENTRYPOINT ["/entrypoint.sh"]
CMD ["supervisord", "-c", "/etc/supervisor/supervisord.conf"]
