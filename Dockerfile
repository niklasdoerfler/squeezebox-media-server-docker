FROM ghcr.io/lms-community/lyrionmusicserver:dev
LABEL maintainer="Niklas Dörfler <niklas@doerfler-el.de>"

ENV WAVIN_BACKEND pulse
ENV WAVIN_SNAPSERVER_HOST pulse
ENV WAVIN_PULSEAUDIO_SERVER pulse

RUN apt-get update && \
    apt-get -y install \
        curl \
        wget \
        nano \
        faad \
        flac \
        lame \
        sox \
        libio-socket-ssl-perl \
        tzdata \
        pulseaudio \
        libavahi-client3 \
        libcrypt-openssl-rsa-perl \
        xauth \
        python3 \
        python3-numpy && \
    apt-get clean

# Pick the package matching the base image's Debian release and CPU architecture
ARG SNAPCLIENT_VERSION="0.35.0"
RUN . /etc/os-release && \
    export DOWNLOAD_URL="https://github.com/snapcast/snapcast/releases/download/v${SNAPCLIENT_VERSION}/snapclient_${SNAPCLIENT_VERSION}-1_$(dpkg --print-architecture)_${VERSION_CODENAME}_with-pulse.deb" && \
    echo "Downloading ${DOWNLOAD_URL}" && \
    wget "${DOWNLOAD_URL}" -O 'snapclient.deb' && \
    apt-get update && \
    apt-get install -y ./snapclient.deb && \
    rm snapclient.deb && \
    apt-get clean

COPY waveinput/ /lms/Plugins/WaveInput/

EXPOSE 3483 3483/udp 9000 9090

COPY entrypoint.sh /entrypoint.sh
COPY squeezebox-runner.sh /squeezebox-runner.sh
RUN chmod +x /entrypoint.sh /squeezebox-runner.sh
ENTRYPOINT ["/entrypoint.sh"]
