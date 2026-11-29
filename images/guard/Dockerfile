# The guard of a scoped tool call (ADR 0009). The worker starts one per call.
# It sets nftables rules in its own network namespace and waits; the tool
# container joins that namespace without the right to change them. Small on
# purpose: a shell and nftables.

# Pinned by digest, the same base as the sandbox image.
FROM debian:trixie-20261123-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0
RUN apt-get update \
    && apt-get install -y --no-install-recommends nftables=1.1.3-1 \
    && rm -rf /var/lib/apt/lists/*
