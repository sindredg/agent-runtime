"""The claim names the kinds a worker runs as constants in its SQL."""

from collections.abc import Iterable
from datetime import timedelta

import pytest
from sqlalchemy.dialects import postgresql

from runtime.store.jobs import claim_statement
from runtime.store.kinds import DEFAULT_KINDS, JobKind

LEASE = timedelta(seconds=30)


def sql(kinds: Iterable[JobKind]) -> str:
    compiled = claim_statement("w1", LEASE, kinds).compile(
        dialect=postgresql.dialect(),  # type: ignore[no-untyped-call]
        compile_kwargs={"render_postcompile": True},
    )
    return " ".join(str(compiled).split())


def test_the_claim_picks_only_the_kinds_it_is_given() -> None:
    assert "jobs.kind IN ('agent')" in sql([JobKind.AGENT])
    assert "jobs.kind IN ('agent', 'claude_code')" in sql([JobKind.AGENT, JobKind.CLAUDE_CODE])


def test_the_claim_picks_agent_jobs_by_default() -> None:
    assert DEFAULT_KINDS == (JobKind.AGENT,)
    default = claim_statement("w1", LEASE).compile(
        dialect=postgresql.dialect(),  # type: ignore[no-untyped-call]
        compile_kwargs={"render_postcompile": True},
    )
    assert " ".join(str(default).split()) == sql(DEFAULT_KINDS)


def test_a_claim_without_a_kind_is_refused() -> None:
    with pytest.raises(ValueError, match="at least one kind"):
        claim_statement("w1", LEASE, ())
