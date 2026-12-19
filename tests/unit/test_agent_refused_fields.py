"""An `agent` job whose stored spec holds a field the kind refuses fails before any model call.

The API refuses such a submission. A row that reached the table another way
is refused again by the worker, with the API's reason.
"""

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from runtime.store import held
from runtime.store.jobs import Job
from runtime.store.kinds import JobKind
from runtime.store.status import JobStatus
from runtime.store.steps import StepKind
from runtime.tools.base import ToolRegistry
from runtime.worker import agent
from runtime.worker.halt import Halt
from runtime.worker.lease import Lease

JOB = uuid.UUID("01a1d655-88bd-7468-afc4-5ca3a1947907")


class NoCalls:
    """A provider that records each model call it is asked for."""

    def __init__(self) -> None:
        self.calls: list[Any] = []

    async def complete(self, request: Any) -> Any:
        self.calls.append(request)
        raise AssertionError("no model call is expected")


def stored_job(spec: dict[str, Any]) -> Job:
    now = datetime.now(UTC)
    return Job(
        id=JOB,
        status=JobStatus.RUNNING,
        spec=spec,
        token_budget=1000,
        tokens_used=0,
        deadline=now + timedelta(hours=1),
        not_before=None,
        lease_owner="w",
        lease_expires_at=None,
        lease_epoch=1,
        takeovers=0,
        cancel_requested=False,
        error=None,
        created_at=now,
        kind=JobKind.AGENT,
    )


def run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, spec: dict[str, Any]
) -> tuple[JobStatus, list[str], NoCalls]:
    """The worker's run of the stored job: its status, the errors it wrote, the provider."""
    errors: list[str] = []

    async def fail(engine: Any, *, job_id: UUID, lease_epoch: int, error: str, tokens: int) -> Any:
        errors.append(error)
        return type("Written", (), {"seq": 1, "kind": StepKind.ERROR})()

    async def no_steps(engine: Any, job_id: UUID) -> list[Any]:
        return []

    async def an_hour(engine: Any, deadline: datetime) -> float:
        return 3600.0

    monkeypatch.setattr(held, "fail", fail)
    monkeypatch.setattr(agent, "_read_log", no_steps)
    monkeypatch.setattr(agent, "seconds_until", an_hour)
    provider = NoCalls()
    settings = agent.AgentSettings(
        default_model="m", max_tokens=100, workspace_root=tmp_path / "workspaces"
    )
    status = asyncio.run(
        agent._run(
            None,  # type: ignore[arg-type]
            provider,  # type: ignore[arg-type]
            ToolRegistry([]),
            stored_job(spec),
            settings,
            Lease(JOB, 1, timedelta(seconds=30), claimed_at=time.monotonic()),
            asyncio.Event(),
            Halt(JOB),
        )
    )
    return status, errors, provider


def test_a_stored_agent_job_with_skills_fails_with_the_apis_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    status, errors, provider = run(monkeypatch, tmp_path, {"prompt": "go", "skills": ["hello"]})

    assert status is JobStatus.FAILED
    assert errors == [
        "the job's spec does not fit its kind: skills is refused for kind agent:"
        " a skill needs a general agent kind, such as claude_code (ADR 0046)"
    ]
    assert provider.calls == []
    # Failed before its workspace was made.
    assert not (tmp_path / "workspaces").exists()
