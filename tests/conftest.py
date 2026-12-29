import os
from collections.abc import Iterator

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy.engine import make_url

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")


@pytest.fixture(scope="session")
def database() -> str:
    """Rebuild the test database from the migrations. Returns a psycopg connection string."""
    if not TEST_DATABASE_URL:
        pytest.fail("Set TEST_DATABASE_URL (see README)")
    url = make_url(TEST_DATABASE_URL)
    if not (url.database or "").endswith("_test"):
        pytest.fail("The test database name must end with _test, because it is erased")
    os.environ["DATABASE_URL"] = TEST_DATABASE_URL
    os.environ["JWT_SECRET_KEY"] = "test-secret-with-at-least-32-characters"
    dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
    config = Config("alembic.ini")
    command.upgrade(config, "head")
    # Also proves that the downgrade of the booking migrations works.
    command.downgrade(config, "010_reviews_misc")
    command.upgrade(config, "head")
    return dsn


@pytest.fixture
def db(database: str) -> Iterator[psycopg.Connection]:
    """A connection whose changes are rolled back at the end of the test."""
    with psycopg.connect(database) as conn:
        yield conn
        conn.rollback()


@pytest.fixture
def client(database: str) -> Iterator[TestClient]:
    from agendou_api.main import app

    with TestClient(app) as test_client:
        yield test_client
