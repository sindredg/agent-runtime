# One image for every service: api, worker, migrate, the fake provider, the
# fake tracker, the fake forge and the fake receiver. packages/ holds code they
# share, the access-review generator and the forge tools.
# Each compose service runs it with a different command.

# Images are pinned by digest; the tag is kept for readability.
FROM ghcr.io/astral-sh/uv:0.13.8@sha256:5cc1805e2426484abca4ad46ea783bab281fdb225fd82d8ce6d66a81254bac85 AS uv

FROM python:3.15.2-slim-trixie@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS build
COPY --from=uv /uv /usr/local/bin/uv
# Use the image's Python instead of downloading one, compile bytecode at build
# time for faster starts, and copy files because the cache mount is another filesystem.
ENV UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy
WORKDIR /app
# Dependencies first, without the project code, so this layer is rebuilt only
# when the lock file changes.
COPY pyproject.toml uv.lock .python-version ./
COPY packages/access_review/pyproject.toml packages/access_review/
COPY packages/allowed_hosts/pyproject.toml packages/allowed_hosts/
COPY packages/forge_tools/pyproject.toml packages/forge_tools/
COPY services/fake_forge/pyproject.toml services/fake_forge/
COPY services/fake_provider/pyproject.toml services/fake_provider/
COPY services/fake_receiver/pyproject.toml services/fake_receiver/
COPY services/fake_tracker/pyproject.toml services/fake_tracker/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --all-packages --no-install-workspace
COPY README.md LICENSE ./
COPY src/ src/
COPY packages/ packages/
COPY services/ services/
# --no-editable installs the packages into .venv, so the final image needs
# only .venv and not the source tree.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --all-packages --no-editable

FROM python:3.15.2-slim-trixie@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e
# Everything runs from /app/.venv. The base image's pip, and the wheel that
# ensurepip keeps to install it again, are removed: nothing uses them, and pip
# carries packages of its own. -B writes no bytecode for what pip imports.
# tests/integration/test_runtime_image.py fails if an installed distribution,
# a package archive or pip is left outside /app/.venv.
# Services run as an unprivileged user with a fixed ID. /workspaces is where
# the compose stack mounts the volume for job workspaces: a new volume takes
# its owner from this directory, so the worker can write to it.
RUN python3 -B -m pip uninstall --yes --root-user-action=ignore pip \
    && rm /usr/local/lib/python3.*/ensurepip/_bundled/pip-*.whl \
    && useradd --system --uid 10001 --no-create-home runtime \
    && mkdir /workspaces \
    && chown 10001 /workspaces
COPY --from=build /app/.venv /app/.venv
# The migrate service runs alembic from /app: its configuration is in
# pyproject.toml and the migration scripts are not part of the installed package.
COPY pyproject.toml /app/
COPY migrations/ /app/migrations/
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1
USER 10001
WORKDIR /app
