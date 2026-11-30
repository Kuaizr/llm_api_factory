import os
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from app.db import migrations
from app.db.models import RoutingRule
from app.services.access_keys import access_key_preview, hash_access_key, is_hashed_access_key


@pytest.mark.asyncio
async def test_schema_migrations_are_recorded_and_not_reapplied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    async def noop_encrypt_existing_secret_rows(_conn) -> None:  # noqa: ANN001
        return None

    monkeypatch.setattr(migrations, "_encrypt_existing_secret_rows", noop_encrypt_existing_secret_rows)
    monkeypatch.setattr(
        migrations,
        "SCHEMA_MIGRATIONS",
        (
            migrations.SchemaMigration(
                migration_id="test_once",
                statements=(
                    "CREATE TABLE migration_probe (id INTEGER PRIMARY KEY, value INTEGER)",
                    "INSERT INTO migration_probe (id, value) VALUES (1, 42)",
                ),
            ),
        ),
    )

    await migrations.apply_schema_updates(engine)
    await migrations.apply_schema_updates(engine)

    async with engine.connect() as conn:
        migration_ids = (
            await conn.execute(text("SELECT migration_id FROM schema_migrations"))
        ).scalars().all()
        probe_values = (
            await conn.execute(text("SELECT value FROM migration_probe"))
        ).scalars().all()

    assert migration_ids == ["test_once"]
    assert probe_values == [42]

    await engine.dispose()


def test_schema_migration_table_uses_postgresql_timestamp() -> None:
    sql = migrations._schema_migrations_table_sql("postgresql")

    assert "applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL" in sql
    assert "DATETIME" not in sql


def test_migration_statements_are_dialect_specific() -> None:
    migration = migrations.SchemaMigration(
        migration_id="dialect_specific",
        statements=("SELECT 1",),
        sqlite_only=("SELECT 'sqlite'",),
        pg_only=("SELECT 'pg'",),
    )

    assert migrations._migration_statements(migration, "sqlite") == (
        "SELECT 1",
        "SELECT 'sqlite'",
    )
    assert migrations._migration_statements(migration, "postgresql") == (
        "SELECT 1",
        "SELECT 'pg'",
    )


def test_historical_sqlite_migrations_do_not_run_on_postgresql() -> None:
    pg_statements = {
        migration.migration_id: migrations._migration_statements(migration, "postgresql")
        for migration in migrations.SCHEMA_MIGRATIONS
    }

    identity_sql = "\n".join(pg_statements.pop("20261129_routing_rule_identity"))
    assert pg_statements == {
        "20260705_legacy_schema_updates": (),
        "20260705_audit_logs": (),
        "20260705_request_attempt_log_composite_indexes": (),
        "20260705_hash_factory_access_keys": (),
        "20260705_dump_index_cache_and_interactions": (
            "ALTER TABLE dump_index ADD COLUMN cached_tokens INTEGER",
            "ALTER TABLE dump_index ADD COLUMN previous_interaction_id VARCHAR(128)",
            "CREATE INDEX IF NOT EXISTS ix_dump_prev_interaction ON dump_index(previous_interaction_id)",
        ),
        "20260706_request_log_cache_metadata": (
            "ALTER TABLE request_logs ADD COLUMN cached_tokens INTEGER",
            "ALTER TABLE request_logs ADD COLUMN is_cache_hit BOOLEAN DEFAULT FALSE",
        ),
        "20261130_routing_rule_identity_pg_default": (
            "ALTER TABLE routing_rules ALTER COLUMN rule_identity SET DEFAULT gen_random_uuid()::text",
        ),
    }
    assert "gen_random_uuid()::text" in identity_sql
    assert "ALTER COLUMN rule_identity SET NOT NULL" in identity_sql
    assert "CREATE UNIQUE INDEX" in identity_sql
    assert "CREATE TRIGGER routing_rules_identity_immutable" in identity_sql
    assert "randomblob" not in identity_sql


@pytest.fixture
def postgres_migration_url() -> str:
    url = os.getenv("TEST_POSTGRES_DATABASE_URL")
    if not url:
        pytest.skip("set TEST_POSTGRES_DATABASE_URL to a disposable postgresql+asyncpg database")
    return url


@pytest.mark.asyncio
@pytest.mark.parametrize("starting_schema", ["fresh", "master", "identity_already_applied"])
async def test_postgres_rule_identity_default_accepts_legacy_inserts(
    postgres_migration_url: str,
    starting_schema: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema = f"migration_test_{uuid4().hex}"
    admin_engine = create_async_engine(postgres_migration_url)
    engine = create_async_engine(
        postgres_migration_url, connect_args={"server_settings": {"search_path": schema}}
    )
    identity_select = text("SELECT rule_identity FROM routing_rules ORDER BY id")
    # The old ORM supplies these fields but doesn't include rule_identity.
    legacy_insert_sql = """
        INSERT INTO routing_rules (model_pattern, group_name, priority, is_active,
                                   dump_enabled, target_key_ids_json)
        VALUES ('.*', :group_name, 10, true, false, '[]')
    """
    legacy_insert_returning = text(legacy_insert_sql + "RETURNING rule_identity")
    try:
        async with admin_engine.begin() as conn:
            await conn.execute(text(f"CREATE SCHEMA {schema}"))
        async with engine.begin() as conn:
            if starting_schema != "fresh":
                await conn.execute(text("""
                    CREATE TABLE routing_rules (
                        id SERIAL PRIMARY KEY,
                        model_pattern VARCHAR(128) NOT NULL,
                        group_name VARCHAR(64) NOT NULL,
                        priority INTEGER NOT NULL,
                        is_active BOOLEAN NOT NULL,
                        dump_enabled BOOLEAN NOT NULL,
                        dump_path VARCHAR(1024),
                        target_key_ids_json TEXT NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                    )
                    """))
                await conn.execute(text(legacy_insert_sql), {"group_name": "existing"})
            # App startup creates missing tables before applying numbered migrations.
            await conn.run_sync(RoutingRule.metadata.create_all)

        original_identities = []
        if starting_schema == "identity_already_applied":
            with monkeypatch.context() as previous_release:
                previous_release.setattr(
                    migrations,
                    "SCHEMA_MIGRATIONS",
                    tuple(m for m in migrations.SCHEMA_MIGRATIONS
                          if m.migration_id <= "20261129_routing_rule_identity"),
                )
                await migrations.apply_schema_updates(engine)
            async with engine.begin() as conn:
                original_identities = (await conn.execute(identity_select)).scalars().all()
                assert len(original_identities) == 1
                with pytest.raises(IntegrityError, match="violates not-null constraint"):
                    async with conn.begin_nested():
                        await conn.execute(legacy_insert_returning, {"group_name": "before-fix"})

        await migrations.apply_schema_updates(engine)
        await migrations.apply_schema_updates(engine)
        async with engine.begin() as conn:
            existing = (await conn.execute(identity_select)).scalars().all()
            assert len(existing) == (0 if starting_schema == "fresh" else 1)
            if original_identities:
                assert existing == original_identities
            inserted = [
                (await conn.execute(legacy_insert_returning, {"group_name": name})).scalar_one()
                for name in ("legacy-one", "legacy-two")
            ]
            identities = [*existing, *inserted]
            assert len(set(identities)) == len(identities)
            assert all(UUID(identity).version == 4 for identity in identities)
            with pytest.raises(IntegrityError, match="routing rule identity is immutable"):
                async with conn.begin_nested():
                    await conn.execute(text("""
                        UPDATE routing_rules SET rule_identity = DEFAULT WHERE group_name = 'legacy-one'
                        """))
            await conn.execute(text("UPDATE routing_rules SET priority = 20 WHERE group_name = 'legacy-one'"))
            assert (await conn.execute(identity_select)).scalars().all() == identities
    finally:
        await engine.dispose()
        try:
            async with admin_engine.begin() as conn:
                await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        finally:
            await admin_engine.dispose()


@pytest.mark.asyncio
async def test_sqlite_only_migration_runs_on_sqlite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    async def noop_encrypt_existing_secret_rows(_conn) -> None:  # noqa: ANN001
        return None

    monkeypatch.setattr(migrations, "_encrypt_existing_secret_rows", noop_encrypt_existing_secret_rows)
    monkeypatch.setattr(
        migrations,
        "SCHEMA_MIGRATIONS",
        (
            migrations.SchemaMigration(
                migration_id="sqlite_only",
                sqlite_only=(
                    "CREATE TABLE dialect_sqlite_probe (id INTEGER PRIMARY KEY, value INTEGER)",
                    "INSERT INTO dialect_sqlite_probe (id, value) VALUES (1, 7)",
                ),
                pg_only=("CREATE TABLE pg_probe (id INTEGER PRIMARY KEY)",),
            ),
        ),
    )

    await migrations.apply_schema_updates(engine)

    async with engine.connect() as conn:
        probe_values = (
            await conn.execute(text("SELECT value FROM dialect_sqlite_probe"))
        ).scalars().all()

    assert probe_values == [7]

    await engine.dispose()


@pytest.mark.asyncio
async def test_request_attempt_log_composite_index_migration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    async def noop_encrypt_existing_secret_rows(_conn) -> None:  # noqa: ANN001
        return None

    migration = next(
        item
        for item in migrations.SCHEMA_MIGRATIONS
        if item.migration_id == "20260705_request_attempt_log_composite_indexes"
    )
    monkeypatch.setattr(migrations, "_encrypt_existing_secret_rows", noop_encrypt_existing_secret_rows)
    monkeypatch.setattr(migrations, "SCHEMA_MIGRATIONS", (migration,))

    async with engine.begin() as conn:
        await conn.execute(
            text(
                """
                CREATE TABLE request_attempt_logs (
                    id INTEGER PRIMARY KEY,
                    model_alias VARCHAR(128),
                    endpoint_id INTEGER,
                    api_key_id INTEGER,
                    outcome VARCHAR(32),
                    created_at DATETIME
                )
                """
            )
        )

    await migrations.apply_schema_updates(engine)

    async with engine.connect() as conn:
        index_rows = await conn.execute(text("PRAGMA index_list(request_attempt_logs)"))
        index_names = {row[1] for row in index_rows}

    assert "ix_request_attempt_logs_model_alias_created_at" in index_names
    assert "ix_request_attempt_logs_endpoint_id_created_at" in index_names
    assert "ix_request_attempt_logs_api_key_id_created_at" in index_names
    assert "ix_request_attempt_logs_outcome_created_at" in index_names

    await engine.dispose()


@pytest.mark.asyncio
async def test_schema_update_hashes_existing_factory_access_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    async def noop_encrypt_existing_secret_rows(_conn) -> None:  # noqa: ANN001
        return None

    migration = next(
        item
        for item in migrations.SCHEMA_MIGRATIONS
        if item.migration_id == "20260705_hash_factory_access_keys"
    )
    monkeypatch.setattr(migrations, "_encrypt_existing_secret_rows", noop_encrypt_existing_secret_rows)
    monkeypatch.setattr(migrations, "SCHEMA_MIGRATIONS", (migration,))

    async with engine.begin() as conn:
        await conn.execute(
            text(
                """
                CREATE TABLE factory_access_keys (
                    id INTEGER PRIMARY KEY,
                    name VARCHAR(128),
                    key VARCHAR(128) NOT NULL UNIQUE,
                    rule_groups_json TEXT DEFAULT '[]',
                    is_active BOOLEAN DEFAULT 1,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
        )
        await conn.execute(
            text(
                """
                INSERT INTO factory_access_keys (id, name, key, rule_groups_json, is_active)
                VALUES (1, 'client', 'rk-plain', '["default"]', 1)
                """
            )
        )

    await migrations.apply_schema_updates(engine)

    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT key, key_preview FROM factory_access_keys WHERE id = 1")
            )
        ).mappings().one()

    assert row["key"] == hash_access_key("rk-plain")
    assert is_hashed_access_key(row["key"])
    assert row["key_preview"] == access_key_preview("rk-plain")

    await engine.dispose()
