from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from chainlit.auth import get_current_user
from chainlit.data.base import BaseDataLayer
from chainlit.server import app
from chainlit.types import PageInfo, PaginatedResponse, ThreadOwner
from chainlit.user import PersistedUser

USER = PersistedUser(
    id="alice-id", identifier="alice", createdAt="2026-01-01T00:00:00Z"
)
THREAD_ID = "11111111-1111-4111-8111-111111111111"


@pytest.mark.asyncio
async def test_bulk_delete_tombstones_and_invalidates_every_owned_thread():
    app.dependency_overrides[get_current_user] = lambda: USER
    layer = AsyncMock(spec=BaseDataLayer)
    layer.list_threads.side_effect = [
        PaginatedResponse(
            pageInfo=PageInfo(
                hasNextPage=False, startCursor=THREAD_ID, endCursor=THREAD_ID
            ),
            data=[{"id": THREAD_ID, "createdAt": "2026-01-01T00:00:00Z"}],
        ),
    ]
    layer.get_thread_owner.return_value = ThreadOwner(
        user_id=USER.id, identifier=USER.identifier
    )
    layer.delete_all_threads.return_value = 1
    session = SimpleNamespace(invalidate_thread=AsyncMock())
    client = TestClient(app)

    try:
        with (
            patch("chainlit.server.get_data_layer", return_value=layer),
            patch("chainlit.server.managed_thread_ids_for", return_value=set()),
            patch(
                "chainlit.server.shared_managed_thread_ids",
                AsyncMock(return_value=set()),
            ),
            patch("chainlit.server.supersede_thread_approvals", AsyncMock()),
            patch("chainlit.server.persist_thread_deleted", AsyncMock()) as persist,
            patch(
                "chainlit.server.WebsocketSession.sessions_for_thread",
                return_value=[session],
            ),
        ):
            response = client.delete("/project/threads")
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        client.close()

    assert response.status_code == 200
    persist.assert_awaited_once_with(THREAD_ID)
    session.invalidate_thread.assert_awaited_once()
    layer.delete_all_threads.assert_awaited_once_with(USER.id)
