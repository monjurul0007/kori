from collections.abc import Iterator

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from kori.config import get_settings

BEFORE, AFTER = "0005", "0006"


@pytest.fixture
def scratch() -> Iterator[tuple[Config, Engine]]:
    """A scratch database, so the migration can be run against rows created before it."""
    base = make_url(get_settings().database_url)
    name = f"{base.database}_fallback_test"
    url = base.set(database=name)
    admin = create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    cfg = Config("alembic.ini")
    cfg.attributes["url"] = url.render_as_string(hide_password=False)
    engine = create_engine(url)
    yield cfg, engine
    engine.dispose()
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    admin.dispose()


def _add_user(conn: Connection, email: str) -> str:
    return str(
        conn.execute(
            text(
                "INSERT INTO users (email, password_hash, display_name) "
                "VALUES (:e, 'x', 'A') RETURNING id"
            ),
            {"e": email},
        ).scalar_one()
    )


def _add_category(
    conn: Connection, user_id: str, name: str, kind: str, archived: bool = False
) -> None:
    conn.execute(
        text(
            "INSERT INTO categories (user_id, name, kind, archived_at) "
            "VALUES (:u, :n, :k, CASE WHEN :a THEN now() END)"
        ),
        {"u": user_id, "n": name, "k": kind, "a": archived},
    )


def _fallbacks(conn: Connection, user_id: str) -> dict[str, tuple[str, bool]]:
    rows = conn.execute(
        text(
            "SELECT kind, name, archived_at IS NOT NULL FROM categories "
            "WHERE user_id = :u AND is_fallback"
        ),
        {"u": user_id},
    )
    return {kind: (name, archived) for kind, name, archived in rows}


def test_existing_other_categories_are_flagged_and_missing_ones_created(
    scratch: tuple[Config, Engine],
) -> None:
    cfg, engine = scratch
    command.upgrade(cfg, BEFORE)
    with engine.begin() as conn:
        has_both = _add_user(conn, "both@example.com")
        _add_category(conn, has_both, "OTHER", "expense")  # any case matches
        _add_category(conn, has_both, "Other Income", "income")
        archived_only = _add_user(conn, "archived@example.com")
        _add_category(conn, archived_only, "Other", "expense", archived=True)
        none_at_all = _add_user(conn, "none@example.com")
        _add_category(conn, none_at_all, "Food", "expense")

    command.upgrade(cfg, AFTER)

    with engine.connect() as conn:
        assert _fallbacks(conn, has_both) == {
            "expense": ("OTHER", False),
            "income": ("Other Income", False),
        }
        # An archived "Other" can't be the fallback, so a fresh active one is created.
        assert _fallbacks(conn, archived_only) == {
            "expense": ("Other", False),
            "income": ("Other Income", False),
        }
        assert _fallbacks(conn, none_at_all) == {
            "expense": ("Other", False),
            "income": ("Other Income", False),
        }
        total = conn.execute(
            text("SELECT count(*) FROM categories WHERE name ILIKE 'other' AND user_id = :u"),
            {"u": has_both},
        ).scalar_one()
        assert total == 1


def test_database_allows_one_fallback_per_user_and_kind(scratch: tuple[Config, Engine]) -> None:
    cfg, engine = scratch
    command.upgrade(cfg, AFTER)
    with engine.begin() as conn:
        user_id = _add_user(conn, "one@example.com")
        conn.execute(
            text(
                "INSERT INTO categories (user_id, name, kind, is_fallback) "
                "VALUES (:u, 'A', 'expense', true)"
            ),
            {"u": user_id},
        )
    with (
        pytest.raises(IntegrityError, match="uq_categories_user_id_kind_fallback"),
        engine.begin() as conn,
    ):
        conn.execute(
            text(
                "INSERT INTO categories (user_id, name, kind, is_fallback) "
                "VALUES (:u, 'B', 'expense', true)"
            ),
            {"u": user_id},
        )


def test_migration_round_trips(scratch: tuple[Config, Engine]) -> None:
    cfg, engine = scratch
    command.upgrade(cfg, AFTER)
    command.downgrade(cfg, BEFORE)
    with engine.connect() as conn:
        columns = conn.execute(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'categories' AND column_name = 'is_fallback'"
            )
        ).all()
    assert columns == []
    command.upgrade(cfg, AFTER)
