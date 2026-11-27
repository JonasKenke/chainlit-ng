from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from chainlit.config import config
from chainlit.data.acl import ThreadAccess, authorize_thread_read
from chainlit.user import PersistedUser

USER = PersistedUser(id="p1", identifier="alice", createdAt="now")


@pytest.fixture(autouse=True)
def restore_flags():
    original = config.features.thread_grants
    yield
    config.features.thread_grants = original


def _layer(**methods):
    layer = SimpleNamespace(thread_grants_supported=True, **methods)
    for name, value in methods.items():
        setattr(layer, name, value)
    return layer


@pytest.mark.asyncio
async def test_authorize_thread_read_without_data_layer():
    with patch("chainlit.data.acl.get_data_layer", return_value=None):
        assert await authorize_thread_read("t1", USER) is ThreadAccess.NONE


@pytest.mark.asyncio
async def test_legacy_owner_and_ownerless_paths():
    config.features.thread_grants = False
    layer = _layer()
    assert (
        await authorize_thread_read(
            "t1", USER, thread={"userIdentifier": "alice"}, data_layer=layer
        )
        is ThreadAccess.OWNER
    )
    assert (
        await authorize_thread_read(
            "t1", USER, thread={"userIdentifier": None}, data_layer=layer
        )
        is ThreadAccess.OWNERLESS
    )


@pytest.mark.asyncio
async def test_legacy_author_lookup_failure_is_missing():
    config.features.thread_grants = False
    layer = _layer(get_thread_author=AsyncMock(side_effect=ValueError("missing")))
    assert (
        await authorize_thread_read("t1", USER, data_layer=layer)
        is ThreadAccess.MISSING
    )

    layer = _layer(get_thread_author=AsyncMock(side_effect=RuntimeError("db")))
    with pytest.raises(RuntimeError):
        await authorize_thread_read("t1", USER, data_layer=layer)

    assert (
        await authorize_thread_read(
            "t1", USER, data_layer=layer, allow_public_share=True
        )
        is ThreadAccess.NONE
    )


@pytest.mark.asyncio
async def test_strict_owner_and_public_share_paths():
    config.features.thread_grants = True
    owner = SimpleNamespace(user_id="p1", identifier=None)
    layer = _layer(get_thread_owner=AsyncMock(return_value=owner))
    assert (
        await authorize_thread_read("t1", USER, data_layer=layer) is ThreadAccess.OWNER
    )

    thread = {"metadata": {"is_shared": True}}
    config.features.thread_grants = False
    assert (
        await authorize_thread_read(
            "t1", USER, thread=thread, data_layer=_layer(), allow_public_share=True
        )
        is ThreadAccess.PUBLIC
    )


@pytest.mark.asyncio
async def test_thread_grant_read_access():
    config.features.thread_grants = True
    owner = SimpleNamespace(user_id="owner", identifier=None)
    grant = SimpleNamespace(
        role="read", grantee_user_id="p1", grantee_user_created_at="now"
    )
    layer = _layer(
        get_thread_owner=AsyncMock(return_value=owner),
        get_thread_grant=AsyncMock(return_value=grant),
    )
    assert (
        await authorize_thread_read("t1", USER, data_layer=layer) is ThreadAccess.SHARED
    )

    layer.get_thread_grant.side_effect = RuntimeError("db")
    assert (
        await authorize_thread_read("t1", USER, data_layer=layer) is ThreadAccess.NONE
    )
