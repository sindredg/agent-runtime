# The image of a `claude_code` job's container (ADR 0042, ADR 0044). The worker
# starts one container from it per claim, with no network, a read-only root
# and no capabilities. It adds the coding agent's command line and `tini` to
# Debian's slim base: no Node.js, npm, git or build tools.
#
# The command line is the native binary npm publishes per platform. Its
# version and its two checksums, each given twice below, move together, by hand.

# BuildKit checks each download's sha256 as it fetches it.
FROM scratch AS cli-amd64
ADD --checksum=sha256:1c89f2f1e0bee93742cff8de9181fc07c702ce0651f1492bb3b97487d3a84af1 \
    https://registry.npmjs.org/@anthropic-ai/claude-code-linux-x64/-/claude-code-linux-x64-2.1.332.tgz /cli.tgz

FROM scratch AS cli-arm64
ADD --checksum=sha256:171a15f1192f411094f606a6602d11617e20d69984733ded2a79e85d9f5cc236 \
    https://registry.npmjs.org/@anthropic-ai/claude-code-linux-arm64/-/claude-code-linux-arm64-2.1.332.tgz /cli.tgz

# The target platform's package. `COPY --from` takes no variable, so a stage
# picks it. DL3006 asks for a tagged image; this names a stage of this file.
# hadolint ignore=DL3006
FROM cli-${TARGETARCH} AS cli

# Pinned by digest, the same base as the sandbox image. Runs on the target
# platform: the checksum is the target's.
FROM debian:trixie-20261123-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0 AS unpack
ARG TARGETARCH
COPY --from=cli /cli.tgz /tmp/cli.tgz
# The sha256 of each package file, from the file whose npm integrity (sha512)
# matched, checked again before it is unpacked. Another platform has no
# command line here.
RUN case "$TARGETARCH" in \
        amd64) sum=1c89f2f1e0bee93742cff8de9181fc07c702ce0651f1492bb3b97487d3a84af1 ;; \
        arm64) sum=171a15f1192f411094f606a6602d11617e20d69984733ded2a79e85d9f5cc236 ;; \
        *) echo "no coding agent for $TARGETARCH" >&2; exit 1 ;; \
    esac \
    && echo "$sum  /tmp/cli.tgz" > /tmp/cli.sha256 \
    && sha256sum --check --strict /tmp/cli.sha256 \
    && tar -xzf /tmp/cli.tgz -C /tmp package/claude

FROM debian:trixie-20261123-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0
# The subreaper below `timeout`, which the worker runs as PID 1 (ADR 0044).
RUN apt-get update \
    && apt-get install -y --no-install-recommends tini=0.19.0-3+b8 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=unpack --chmod=755 /tmp/package/claude /usr/local/bin/claude
# The worker sets the container's user to its own uid; this is the stack's.
USER 10001:10001
WORKDIR /workspace
