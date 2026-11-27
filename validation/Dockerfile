# Build with a named python314 context containing a relocatable CPython 3.14.10 installation.
FROM ubuntu:24.04@sha256:562111b88caa79c71391c0c4d3c2114a7d5c35915c20561fd893cb1e07929e6b
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates git build-essential cmake ninja-build pkg-config \
    python3.12 python3.12-dev python3.12-venv ffmpeg flac zsh curl \
    iproute2 procps binutils-arm-none-eabi libpipewire-0.3-dev libavahi-client-dev \
    && rm -rf /var/lib/apt/lists/*
COPY --from=python314 . /opt/python314/
RUN ln -sf /usr/bin/python3.12 /usr/bin/python3 && \
    ln -s /opt/python314/bin/python3.14 /usr/local/bin/python3.14 && \
    test "$(python3.12 --version)" = 'Python 3.12.3' && \
    test "$(python3.14 --version)" = 'Python 3.14.10'
