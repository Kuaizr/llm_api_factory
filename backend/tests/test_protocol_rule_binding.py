import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1.route_helpers import _build_routing_rule_out
from app.api.v1.route_models import RoutingRuleCreate, RoutingRuleOut, RoutingRuleUpdate
from app.core.config import ProtocolAdapterRuleBinding, Settings
from app.db import migrations
from app.db.models import APIKey, Endpoint, ModelMap, RoutingRule
from app.services import router as router_module


@pytest.mark.parametrize("change", ["legacy", "missing-id", "bad-id", "wrong-version", "unknown-direction", "extra", "bad-key"])
def test_invalid_settings_reject_instead_of_leaving_an_unbound_optin(monkeypatch, change):
    entry = {"direction": "chat->message", "rule_identity": str(uuid4())}
    mapping = {"17": entry}
    if change == "legacy":
        mapping = {"17": entry["direction"]}
    elif change == "missing-id":
        del entry["rule_identity"]
    elif change == "bad-id":
        entry["rule_identity"] = "bad"
    elif change == "wrong-version":
        entry["rule_identity"] = "00000000-0000-1000-8000-000000000000"
    elif change == "unknown-direction":
        entry["direction"] = "chat->unknown"
    elif change == "extra":
        entry["extra"] = True
    else:
        mapping = {"0": entry}
    monkeypatch.setenv("LLM_PROTOCOL_ADAPTER_RULES", json.dumps(mapping))
    with pytest.raises(ValidationError):
        Settings()


def test_binding_uses_integer_lookup_and_defaults_off(monkeypatch):
    monkeypatch.delenv("LLM_PROTOCOL_ADAPTER_RULES", raising=False)
    assert Settings().protocol_adapter_rules == {}
    identity = str(uuid4())
    monkeypatch.setenv("LLM_PROTOCOL_ADAPTER_RULES", json.dumps({"17": {"direction": "chat->message", "rule_identity": identity}}))
    assert Settings().protocol_adapter_rules == {17: ProtocolAdapterRuleBinding(direction="chat->message", rule_identity=identity)}


def test_identity_is_admin_output_only():
    identity = str(uuid4())
    with pytest.raises(ValidationError, match="rule_identity"):
        RoutingRuleCreate(model_pattern=".*", target_key_ids=[], rule_identity=identity)
    with pytest.raises(ValidationError, match="rule_identity"):
        RoutingRuleUpdate(rule_identity=identity)
    schema = RoutingRuleOut.model_json_schema()
    assert schema["properties"]["rule_identity"]["readOnly"]
    assert "rule_identity" in schema["required"]


@pytest.mark.asyncio
async def test_sqlite_bootstrap_assigns_default_identity(db_session, db_engine):
    if db_engine.dialect.name != "sqlite":
        pytest.skip("the legacy default row is bootstrapped only on SQLite")
    default_rule = (await db_session.scalars(select(RoutingRule).where(RoutingRule.group_name == "default"))).one()
    assert UUID(default_rule.rule_identity).version == 4
    assert _build_routing_rule_out(default_rule, [], "weighted_round_robin", ["chat"]).rule_identity == default_rule.rule_identity


@pytest.mark.asyncio
async def test_legacy_sqlite_backfills_distinct_stable_ids_and_guards_updates(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    identity_migration = next(m for m in migrations.SCHEMA_MIGRATIONS if m.migration_id == "20261129_routing_rule_identity")
    monkeypatch.setattr(migrations, "SCHEMA_MIGRATIONS", (identity_migration,))
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE TABLE routing_rules (id INTEGER PRIMARY KEY, group_name TEXT NOT NULL)"))
            await conn.execute(text("INSERT INTO routing_rules VALUES (7, 'default'), (8, 'pair')"))
        await migrations.apply_schema_updates(engine)
        async with engine.begin() as conn:
            before = (await conn.execute(text("SELECT id, rule_identity FROM routing_rules ORDER BY id"))).all()
            assert [row.id for row in before] == [7, 8]
            assert len({row.rule_identity for row in before}) == 2
            assert all(str(parsed := UUID(row.rule_identity)) == row.rule_identity and parsed.version == 4 for row in before)
            for stmt, params, diagnosis in (
                ("INSERT INTO routing_rules (group_name) VALUES ('no-identity')", {}, "identity is required"),
                ("INSERT INTO routing_rules (group_name, rule_identity) VALUES ('duplicate', :uuid)", {"uuid": before[0].rule_identity}, "UNIQUE"),
                ("UPDATE routing_rules SET rule_identity = :uuid WHERE id = 7", {"uuid": str(uuid4())}, "identity is immutable"),
                ("UPDATE routing_rules SET rule_identity = NULL WHERE id = 7", {}, "identity is immutable"),
            ):
                with pytest.raises(IntegrityError, match=diagnosis):
                    async with conn.begin_nested():
                        await conn.execute(text(stmt), params)
            await conn.execute(text("UPDATE routing_rules SET group_name = 'renamed' WHERE id = 8"))
        await migrations.apply_schema_updates(engine)
        async with engine.connect() as conn:
            assert (await conn.execute(text("SELECT id, rule_identity FROM routing_rules ORDER BY id"))).all() == before
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_reused_sqlite_primary_key_cannot_dispatch_under_stale_optin(db_engine, monkeypatch):
    if db_engine.dialect.name != "sqlite":
        pytest.skip("the test reproduces SQLite INTEGER PRIMARY KEY reuse")
    session_factory = async_sessionmaker(db_engine, expire_on_commit=False)
    binding_settings = Settings(protocol_adapter_rules={})
    monkeypatch.setattr(router_module, "get_settings", lambda: binding_settings)
    available = AsyncMock(return_value={})
    router = router_module.ModelRouter(SimpleNamespace(are_available=available))

    async def candidates(session, source):
        chosen, group = await router.get_candidates(session, "alias", "pair", adapter_source_protocol=source)
        assert group == "pair"
        return chosen

    def bind(value):
        return ProtocolAdapterRuleBinding(direction="chat->message", rule_identity=value)

    async with session_factory() as session:
        endpoints = [Endpoint(name=provider, base_url=f"https://{provider}.invalid", provider=provider) for provider in ("anthropic", "openai")]
        session.add_all(endpoints)
        await session.flush()
        keys = [APIKey(endpoint_id=endpoint.id, key="test-token") for endpoint in endpoints]
        session.add_all([*keys, *(ModelMap(endpoint_id=endpoint.id, model_alias="alias", real_model="target") for endpoint in endpoints)])
        await session.flush()
        ids = [key.id for key in keys]
        config = json.dumps({"target_key_ids": ids, "exposure_formats": ["chat"]})
        old = RoutingRule(group_name="pair", model_pattern="^alias$", target_key_ids_json=config)
        session.add(old)
        await session.commit()
        old_id, old_identity = old.id, old.rule_identity
        binding_settings.protocol_adapter_rules[old_id] = bind(old_identity)

    async with session_factory() as session:
        got = await candidates(session, "chat")
        assert [(c.api_key.id, c.adapter_target_protocol) for c in got] == [(ids[0], "message")]
        old = await session.get(RoutingRule, old_id)
        old.priority = 25
        await session.commit()
        await session.refresh(old)
        assert old.rule_identity == old_identity
        assert _build_routing_rule_out(old, ids, "weighted_round_robin", ["chat"]).rule_identity == old_identity
        await session.delete(old)
        await session.commit()
        replacement = RoutingRule(group_name="pair", model_pattern="^alias$", target_key_ids_json=config)
        session.add(replacement)
        await session.commit()
        assert replacement.id == old_id and replacement.rule_identity != old_identity
        replacement_identity = replacement.rule_identity

    async with session_factory() as session:
        available.reset_mock()
        assert await candidates(session, "chat") == []
        available.assert_not_awaited()
        assert {c.adapter_target_protocol for c in await candidates(session, "message")} == {None}
        binding_settings.protocol_adapter_rules.clear()
        assert {c.adapter_target_protocol for c in await candidates(session, "chat")} == {None}
        binding_settings.protocol_adapter_rules[old_id] = bind(replacement_identity)
        assert [(c.api_key.id, c.adapter_target_protocol) for c in await candidates(session, "chat")] == [(ids[0], "message")]
