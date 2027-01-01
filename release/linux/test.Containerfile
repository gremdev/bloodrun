# Runs the terminal tests on the Linux program.
FROM docker.io/library/ubuntu:24.04
RUN apt-get update \
  && apt-get install -y --no-install-recommends ca-certificates curl git procps python3 \
  && rm -rf /var/lib/apt/lists/*
