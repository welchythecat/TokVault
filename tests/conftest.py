"""Shared pytest fixtures.

Unit tests run against an in-memory SQLite database so they need no services.
Integration tests (marked ``integration``) use the real PostgreSQL/Redis/S3 stack.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


def pytest_configure(config):
    config.addinivalue_line("markers", "integration: needs the docker-compose datastores")
    config.addinivalue_line("markers", "network: talks to public services (OpenTimestamps calendars)")


@pytest.fixture(scope="session")
def fixtures_dir() -> Path:
    return FIXTURES


@pytest.fixture(autouse=True)
def _test_environment(monkeypatch):
    """Keep tests off the developer's .env and away from real services."""
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("SECRET_KEY", "test-secret")
    monkeypatch.setenv("REQUIRE_POW_FOR_ANONYMOUS", "true")


@pytest.fixture()
def sqlite_session():
    """An isolated in-memory database with the full schema."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.models import Base

    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )

    # The PostgreSQL-only search_vector column maps to a plain string on SQLite
    # (see app.models), so the full schema can be created as-is.
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = Session()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()
