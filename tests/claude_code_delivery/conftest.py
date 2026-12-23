"""The same two workers and isolated database on either provider."""

import os
import secrets
import time
from collections.abc import Iterator
from contextlib import ExitStack

import pytest

import claude_code_project
from claude_code_workers import COMPOSE_FILE, FAKE_PROVIDER, IMAGE, NO_IMAGE, image_present, started
from integration.conftest import fake_provider_url as fake_provider_url
from integration.conftest import stack_database_url as stack_database_url
from runtime.provider.messages import CLAUDE_API_URL

from . import forge, settings
from .watch import Run, attempt


@pytest.fixture(scope="session")
def delivery(stack_database_url: str, fake_provider_url: str) -> Iterator[Run]:
    began = time.monotonic()
    provider = settings.provider(os.environ)
    key = os.environ.pop("CLAUDE_API_KEY", "")
    if provider == "fake":
        key = secrets.token_urlsafe(32)
    print("submissions 0", flush=True)
    files = [COMPOSE_FILE, settings.OVERLAY]
    url = FAKE_PROVIDER
    if provider == "claude":
        files.append(settings.HERE.parent / "claude_code_keyed" / "compose.claude.yml")
        url = CLAUDE_API_URL
    with pytest.MonkeyPatch.context() as patch, ExitStack() as stack:
        patch.setattr(claude_code_project, "keyed", lambda: True)
        if not image_present():
            pytest.fail(NO_IMAGE)
        forge.start()
        os.environ["CLAUDE_API_KEY"] = key
        try:
            workers = stack.enter_context(
                started(stack_database_url, fake_provider_url, IMAGE, files=files, provider_url=url)
            )
        finally:
            os.environ.pop("CLAUDE_API_KEY", None)
        run = Run(workers, provider, began=began)
        with attempt(run.record, "setup"):
            run.repository = forge.set_up("delivery-" + secrets.token_hex(8))
            workers.env.update(run.repository.settings())
            workers.up(settings.WORKERS)
        yield run
