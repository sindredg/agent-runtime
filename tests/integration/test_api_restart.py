"""A warm API connection pool survives a restart of its Postgres server."""

import asyncio

import asyncpg
from sqlalchemy import make_url

from .conftest import alembic
from .test_api import serving
from .test_backup import Server, _answers, compose
from .test_backup import new_server as new_server


def test_first_list_after_postgres_restarts(new_server: Server) -> None:
    alembic(new_server.owner_url, "upgrade", "head")
    app_url = make_url(new_server.owner_url).set(username="runtime_app")

    async def run() -> None:
        owner = await asyncpg.connect(new_server.owner_url)
        try:
            # The password is the fixture's random hex string, generated for this server.
            await owner.execute(f"ALTER ROLE runtime_app LOGIN PASSWORD '{app_url.password}'")
        finally:
            await owner.close()
        async with serving(app_url.render_as_string(hide_password=False)) as api:
            first = await api.client.get("/jobs")
            assert first.status_code == 200
            await asyncio.to_thread(compose, new_server.compose, "restart", "postgres")
            await _answers(new_server.owner_url)
            after = await api.client.get("/jobs")
            assert after.status_code == 200
            assert after.json() == first.json()

    asyncio.run(run())
