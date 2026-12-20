"""Shared pytest fixtures for PostgreSQL 16 + pgvector and email test doubles."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from src.core.config import Settings
from src.core.db import create_db_engine, create_session_factory
from tests.doubles.email_double import MockImapServer, MockResendServer

DEFAULT_TEST_DB_URL = "postgresql+asyncpg://juab:juab_dev_password@localhost:5432/juab"


def get_test_database_url() -> str:
    return (
        os.environ.get("JUAB_TEST_DATABASE_URL")
        or os.environ.get("DATABASE_URL")
        or DEFAULT_TEST_DB_URL
    )


def _run_alembic_upgrade(db_url: str) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = Config(str(repo_root / "alembic.ini"))
    cfg.set_main_option("script_location", str(repo_root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(cfg, "head")


@pytest.fixture(scope="session")
def test_database_url() -> str:
    url = get_test_database_url()
    _run_alembic_upgrade(url)
    return url


@pytest.fixture
async def db_engine(test_database_url: str) -> AsyncIterator[AsyncEngine]:
    settings = Settings(DATABASE_URL=test_database_url, ENVIRONMENT="test")
    engine = create_db_engine(settings)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
async def session_factory(
    db_engine: AsyncEngine,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    factory = create_session_factory(db_engine)
    async with factory() as session, session.begin():
        await session.execute(
            text(
                "TRUNCATE TABLE spend_ledger, bounce_suppression, email_outbox, applied_ledger, jobs CASCADE"
            )
        )
    yield factory


@pytest.fixture
def mock_resend() -> Iterator[MockResendServer]:
    server = MockResendServer().start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
async def mock_imap(mock_resend: MockResendServer) -> AsyncIterator[MockImapServer]:
    imap = await MockImapServer(mock_resend.state).start()
    try:
        yield imap
    finally:
        await imap.stop()
