from types import SimpleNamespace

import pytest

from chainlit.discord import app as discord_app
from chainlit.teams import app as teams_app
from chainlit.user import PersistedUser


class MemoryUsers:
    def __init__(self, users=None):
        self.users = users or {}

    async def get_user(self, identifier):
        return self.users.get(identifier)

    async def create_user(self, user):
        persisted = self.users.get(user.identifier)
        if persisted is None:
            persisted = PersistedUser(
                id=f"id-{len(self.users)}",
                identifier=user.identifier,
                createdAt="2026-01-01T00:00:00Z",
                metadata=user.metadata,
            )
            self.users[user.identifier] = persisted
        else:
            persisted.metadata = user.metadata
        return persisted


@pytest.fixture(autouse=True)
def clear_identity_caches():
    discord_app.users_by_discord_id.clear()
    teams_app.users_by_teams_id.clear()
    yield
    discord_app.users_by_discord_id.clear()
    teams_app.users_by_teams_id.clear()


@pytest.mark.asyncio
async def test_discord_uses_immutable_id_instead_of_mutable_username(monkeypatch):
    layer = MemoryUsers()
    monkeypatch.setattr(discord_app, "get_data_layer", lambda: layer)

    first = await discord_app.get_user(SimpleNamespace(id=1, name="same-name"))
    second = await discord_app.get_user(SimpleNamespace(id=2, name="same-name"))

    assert first.identifier == "discord:1"
    assert second.identifier == "discord:2"
    assert first.id != second.id
    assert second.metadata["id"] == 2


@pytest.mark.asyncio
async def test_discord_recycled_username_does_not_inherit_old_account(monkeypatch):
    layer = MemoryUsers()
    monkeypatch.setattr(discord_app, "get_data_layer", lambda: layer)

    victim = await discord_app.get_user(SimpleNamespace(id=1, name="recycled"))
    attacker = await discord_app.get_user(SimpleNamespace(id=2, name="recycled"))

    assert attacker.id != victim.id
    assert victim.metadata["id"] == 1
    assert attacker.metadata["id"] == 2


@pytest.mark.asyncio
async def test_discord_legacy_row_is_reused_only_for_matching_platform_id(monkeypatch):
    legacy = PersistedUser(
        id="legacy-id",
        identifier="discord_same-name",
        createdAt="2025-01-01T00:00:00Z",
        metadata={"id": 1, "name": "same-name"},
    )
    layer = MemoryUsers({legacy.identifier: legacy})
    monkeypatch.setattr(discord_app, "get_data_layer", lambda: layer)

    same_user = await discord_app.get_user(SimpleNamespace(id=1, name="same-name"))
    different_user = await discord_app.get_user(SimpleNamespace(id=2, name="same-name"))

    assert same_user.id == "legacy-id"
    assert different_user.identifier == "discord:2"
    assert different_user.id != "legacy-id"


@pytest.mark.asyncio
async def test_teams_uses_tenant_and_immutable_account_id(monkeypatch):
    monkeypatch.setenv("TEAMS_APP_TENANT_ID", "tenant-a")
    layer = MemoryUsers()
    monkeypatch.setattr(teams_app, "get_data_layer", lambda: layer)

    first = await teams_app.get_user(SimpleNamespace(id="account-1", name="Same Name"))
    second = await teams_app.get_user(SimpleNamespace(id="account-2", name="Same Name"))

    assert first.identifier == "teams:tenant-a:account-1"
    assert second.identifier == "teams:tenant-a:account-2"
    assert first.id != second.id


@pytest.mark.asyncio
async def test_teams_legacy_row_is_reused_only_for_matching_account_id(monkeypatch):
    monkeypatch.delenv("TEAMS_APP_TENANT_ID", raising=False)
    legacy = PersistedUser(
        id="legacy-teams-id",
        identifier="teams_Same Name",
        createdAt="2025-01-01T00:00:00Z",
        metadata={"id": "account-1", "name": "Same Name"},
    )
    layer = MemoryUsers({legacy.identifier: legacy})
    monkeypatch.setattr(teams_app, "get_data_layer", lambda: layer)

    same_user = await teams_app.get_user(
        SimpleNamespace(id="account-1", name="Same Name")
    )
    different_user = await teams_app.get_user(
        SimpleNamespace(id="account-2", name="Same Name")
    )

    assert same_user.id == "legacy-teams-id"
    assert different_user.identifier == "teams:account-2"
    assert different_user.id != "legacy-teams-id"


@pytest.mark.asyncio
async def test_discord_profile_name_change_refreshes_cached_metadata(monkeypatch):
    layer = MemoryUsers()
    monkeypatch.setattr(discord_app, "get_data_layer", lambda: layer)

    first = await discord_app.get_user(SimpleNamespace(id=1, name="old-name"))
    second = await discord_app.get_user(SimpleNamespace(id=1, name="new-name"))

    assert second.id == first.id
    assert second.identifier == "discord:1"
    assert second.metadata["name"] == "new-name"


@pytest.mark.asyncio
async def test_discord_identity_cache_is_bounded(monkeypatch):
    monkeypatch.setattr(discord_app, "MAX_IDENTITY_CACHE_SIZE", 2)
    layer = MemoryUsers()
    monkeypatch.setattr(discord_app, "get_data_layer", lambda: layer)

    for user_id in (1, 2, 3):
        await discord_app.get_user(SimpleNamespace(id=user_id, name=f"u{user_id}"))

    assert len(discord_app.users_by_discord_id) == 2
    assert 1 not in discord_app.users_by_discord_id
    assert set(discord_app.users_by_discord_id) == {2, 3}


@pytest.mark.asyncio
async def test_teams_tenant_change_rebinds_cached_identity(monkeypatch):
    layer = MemoryUsers()
    monkeypatch.setattr(teams_app, "get_data_layer", lambda: layer)

    monkeypatch.setenv("TEAMS_APP_TENANT_ID", "tenant-a")
    first = await teams_app.get_user(SimpleNamespace(id="acct-1", name="Alice"))
    monkeypatch.setenv("TEAMS_APP_TENANT_ID", "tenant-b")
    second = await teams_app.get_user(SimpleNamespace(id="acct-1", name="Alice"))

    assert first.identifier == "teams:tenant-a:acct-1"
    assert second.identifier == "teams:tenant-b:acct-1"
    assert second.id != first.id


@pytest.mark.asyncio
async def test_teams_identity_cache_is_bounded(monkeypatch):
    monkeypatch.setattr(teams_app, "MAX_IDENTITY_CACHE_SIZE", 2)
    monkeypatch.delenv("TEAMS_APP_TENANT_ID", raising=False)
    layer = MemoryUsers()
    monkeypatch.setattr(teams_app, "get_data_layer", lambda: layer)

    for user_id in ("a1", "a2", "a3"):
        await teams_app.get_user(SimpleNamespace(id=user_id, name=user_id))

    assert len(teams_app.users_by_teams_id) == 2
    assert set(teams_app.users_by_teams_id) == {"a2", "a3"}
