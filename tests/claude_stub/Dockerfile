# A stand-in for the coding agent's image, for the tests of `claude_code`
# jobs only: claude.py runs as `claude`, with no model behind it.

# Pinned by digest; the tag is kept for readability. The runtime's own base
# image, which has the `timeout` and `sh` the job's container runs.
FROM python:3.15.2-slim-trixie@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e
# The worker runs `tini` below `timeout`, as in the coding agent's image.
RUN apt-get update \
    && apt-get install -y --no-install-recommends tini=0.19.0-3+b8 \
    && rm -rf /var/lib/apt/lists/*
COPY --chmod=755 claude.py /usr/local/bin/claude
# The worker sets the container's user; this is the stack's.
USER 10001:10001
WORKDIR /workspace
