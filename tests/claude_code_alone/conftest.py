"""What all twins of one run share: the provider, the key and the records' folder."""

import os
import secrets
import time
from collections.abc import Iterator
from uuid import uuid4

import pytest

import claude_code_project
from claude_code_delivery import forge, settings
from claude_code_workers import NO_IMAGE, image_present

from .twin import RECORDS, SERIES_SECONDS, Series, twins


@pytest.fixture(scope="session")
def series() -> Iterator[Series]:
    began = time.monotonic()
    for task in twins(os.environ):
        # Another model or a wrong specification ends the run here, before anything starts.
        provider = settings.provider(os.environ, task.model)
        task.submission()
    key = os.environ.pop("CLAUDE_API_KEY", "")
    if provider == "fake":
        key = secrets.token_urlsafe(32)  # The scan then looks for a value that is really there.
    folder = RECORDS / provider
    if folder.exists():
        folder.rename(folder.with_name(f"{provider}-{uuid4()}"))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(claude_code_project, "keyed", lambda: True)
        if not image_present():
            pytest.fail(NO_IMAGE)
        forge.start()
        yield Series(provider, key, began + SERIES_SECONDS[provider])
