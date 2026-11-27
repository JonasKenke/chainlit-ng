from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

import chainlit.server as server_module
from chainlit.auth import get_current_user
from chainlit.data.acl import ThreadAccess
from chainlit.data.base import BaseDataLayer
from chainlit.server import app
from chainlit.types import ThreadGrant
from chainlit.user import PersistedUser, User

USER = PersistedUser(id="p1", identifier="alice", createdAt="now")


@pytest.fixture
def client():
    app.dependency_overrides[get_current_user] = lambda: USER
    yield TestClient(app)
    app.dependency_overrides.clear()


def _layer(**methods):
    layer = AsyncMock(spec=BaseDataLayer)
    for name, value in methods.items():
        setattr(layer, name, value)
    return layer


def test_feedback_route_requires_data_layer(client):
    with patch("chainlit.server.get_data_layer", return_value=None):
        response = client.put(
            "/feedback",
            json={"feedback": {"forId": "s1", "value": 1}, "sessionId": "sess"},
        )
    assert response.status_code == 500


def test_feedback_route_upserts_feedback(client):
    layer = _layer(upsert_feedback=AsyncMock(return_value="f1"))
    with patch("chainlit.server.get_data_layer", return_value=layer):
        response = client.put(
            "/feedback",
            json={"feedback": {"forId": "s1", "value": 1}, "sessionId": "sess"},
        )
    assert response.status_code == 200
    layer.upsert_feedback.assert_awaited_once()


def test_share_thread_route_validates_and_updates_metadata(client):
    with patch("chainlit.server.get_data_layer", return_value=None):
        response = client.put(
            "/project/thread/share", json={"threadId": "t1", "isShared": True}
        )
    assert response.status_code == 400

    layer = _layer(
        get_thread=AsyncMock(return_value={"metadata": "not json"}),
        get_thread_author=AsyncMock(return_value="alice"),
        update_thread=AsyncMock(),
    )
    with (
        patch("chainlit.server.get_data_layer", return_value=layer),
        patch("chainlit.data.get_data_layer", return_value=layer),
        patch("chainlit.data.acl.get_data_layer", return_value=layer),
    ):
        response = client.put(
            "/project/thread/share", json={"threadId": "t1", "isShared": True}
        )
    assert response.status_code == 200
    metadata = layer.update_thread.await_args.kwargs["metadata"]
    assert metadata["is_shared"] is True
    assert "shared_at" in metadata


def test_get_thread_maps_persistence_errors(client):
    layer = _layer(get_thread=AsyncMock(side_effect=RuntimeError("db")))
    with (
        patch("chainlit.server.get_data_layer", return_value=layer),
        patch.object(
            server_module,
            "authorize_thread_read",
            AsyncMock(return_value=ThreadAccess.OWNER),
        ),
    ):
        response = client.get("/project/thread/t1")
    assert response.status_code == 500


def test_get_user_threads_requires_persisted_user(client):
    app.dependency_overrides[get_current_user] = lambda: User(identifier="bob")
    layer = _layer(get_user=AsyncMock(return_value=None))
    try:
        with patch("chainlit.server.get_data_layer", return_value=layer):
            response = client.post(
                "/project/threads",
                json={"pagination": {"first": 10}, "filter": {}},
            )
    finally:
        app.dependency_overrides[get_current_user] = lambda: USER
    assert response.status_code == 404


def test_bulk_thread_delete_handles_legacy_and_unsupported_layers(client):
    layer = _layer(
        list_threads=AsyncMock(side_effect=NotImplementedError),
        delete_all_threads=AsyncMock(return_value=2),
    )
    with (
        patch("chainlit.server.get_data_layer", return_value=layer),
        patch("chainlit.server.managed_thread_ids_for", return_value=set()),
        patch(
            "chainlit.server.shared_managed_thread_ids",
            AsyncMock(return_value=set()),
        ),
        patch("chainlit.server.supersede_thread_approvals", AsyncMock()),
        patch("chainlit.server.persist_thread_deleted", AsyncMock()),
        patch("chainlit.server.clear_persisted_thread_deleted", AsyncMock()),
        patch("chainlit.session.WebsocketSession.sessions_for_user", return_value=[]),
        patch("chainlit.session.WebsocketSession.sessions_for_thread", return_value=[]),
    ):
        response = client.delete("/project/threads")
    assert response.status_code == 200
    assert response.json()["deleted"] == 2

    layer.delete_all_threads.side_effect = NotImplementedError("unsupported")
    with (
        patch("chainlit.server.get_data_layer", return_value=layer),
        patch("chainlit.server.managed_thread_ids_for", return_value=set()),
        patch(
            "chainlit.server.shared_managed_thread_ids",
            AsyncMock(return_value=set()),
        ),
        patch("chainlit.session.WebsocketSession.sessions_for_user", return_value=[]),
        patch("chainlit.session.WebsocketSession.sessions_for_thread", return_value=[]),
    ):
        response = client.delete("/project/threads")
    assert response.status_code == 501


def test_feedback_route_maps_upsert_failures(client):
    layer = _layer(upsert_feedback=AsyncMock(side_effect=RuntimeError("db")))
    with patch("chainlit.server.get_data_layer", return_value=layer):
        response = client.put(
            "/feedback",
            json={"feedback": {"forId": "s1", "value": 1}, "sessionId": "sess"},
        )
    assert response.status_code == 500


def _grants_layer(**methods):
    layer = SimpleNamespace(thread_grants_supported=True, **methods)
    return layer


def test_list_thread_grants_route(client):
    grant = ThreadGrant(
        thread_id="t1",
        grantee_user_id="p2",
        grantee_user_created_at="now",
        grantee_identifier="bob",
        granted_by_user_id="p1",
        granted_at="now",
    )
    layer = _grants_layer(list_thread_grants=AsyncMock(return_value=[grant]))
    with (
        patch("chainlit.server._thread_grants_layer", return_value=layer),
        patch("chainlit.server._require_owner_or_404", AsyncMock()),
    ):
        response = client.get("/project/thread/t1/grants")
    assert response.status_code == 200
    assert response.json()[0]["grantee_user_id"] == "p2"
    assert response.headers["cache-control"] == "private, no-store"


def test_create_thread_grant_route_branches(client):
    grantee = PersistedUser(id="p2", identifier="bob", createdAt="now")
    layer = _grants_layer(
        get_user_for_acl=AsyncMock(return_value=grantee),
        list_thread_grants=AsyncMock(return_value=[]),
        create_thread_grant=AsyncMock(),
    )
    with (
        patch("chainlit.server._thread_grants_layer", return_value=layer),
        patch("chainlit.server._require_owner_or_404", AsyncMock()),
    ):
        response = client.post("/project/thread/t1/grants", json={"grantee": "alice"})
        assert response.status_code == 400

        response = client.post("/project/thread/t1/grants", json={"grantee": "bob"})
        assert response.status_code == 200
    layer.create_thread_grant.assert_awaited_once()

    layer.get_user_for_acl.return_value = None
    with (
        patch("chainlit.server._thread_grants_layer", return_value=layer),
        patch("chainlit.server._require_owner_or_404", AsyncMock()),
    ):
        response = client.post("/project/thread/t1/grants", json={"grantee": "missing"})
    assert response.status_code == 200


def test_delete_thread_grant_route(client):
    layer = _grants_layer(delete_thread_grant=AsyncMock())
    with (
        patch("chainlit.server._thread_grants_layer", return_value=layer),
        patch("chainlit.server._require_owner_or_404", AsyncMock()),
    ):
        response = client.delete("/project/thread/t1/grants/p2")
    assert response.status_code == 200
    layer.delete_thread_grant.assert_awaited_once_with("t1", "p2")


def test_delete_thread_route_cleans_up_tombstones(client):
    layer = _layer(
        delete_thread=AsyncMock(side_effect=RuntimeError("db")),
        get_thread_author=AsyncMock(return_value="alice"),
    )
    with (
        patch("chainlit.server.get_data_layer", return_value=layer),
        patch("chainlit.data.acl.get_data_layer", return_value=layer),
        patch("chainlit.server.supersede_thread_approvals", AsyncMock()),
        patch("chainlit.server.persist_thread_deleted", AsyncMock()),
        patch("chainlit.server.clear_persisted_thread_deleted", AsyncMock()),
    ):
        with pytest.raises(RuntimeError, match="db"):
            client.request("DELETE", "/project/thread", json={"threadId": "t1"})


def _threads_response(ids):
    return SimpleNamespace(
        to_dict=lambda: {
            "data": [{"id": thread_id, "name": "thread"} for thread_id in ids],
            "pageInfo": {"hasNextPage": False, "startCursor": None, "endCursor": None},
        }
    )


def test_get_user_threads_public_path(client):
    layer = _layer(list_threads=AsyncMock(return_value=_threads_response(["t1"])))
    with (
        patch("chainlit.server.get_data_layer", return_value=layer),
        patch("chainlit.server._thread_grants_active", return_value=False),
        patch("chainlit.server.live_interaction_ids", AsyncMock(return_value=set())),
        patch(
            "chainlit.server.public_thread", side_effect=lambda thread, **kwargs: thread
        ),
    ):
        response = client.post(
            "/project/threads",
            json={"pagination": {"first": 10}, "filter": {}},
        )
    assert response.status_code == 200
    assert response.json()["data"][0]["id"] == "t1"


def test_get_user_threads_grants_path_filters_unauthorized(client):
    layer = _layer(list_threads=AsyncMock(return_value=_threads_response(["t1", "t2"])))
    with (
        patch("chainlit.server.get_data_layer", return_value=layer),
        patch("chainlit.server._thread_grants_active", return_value=True),
        patch("chainlit.server.live_interaction_ids", AsyncMock(return_value=set())),
        patch(
            "chainlit.server.authorize_thread_read",
            AsyncMock(side_effect=[ThreadAccess.OWNER, ThreadAccess.NONE]),
        ),
        patch(
            "chainlit.server.public_thread", side_effect=lambda thread, **kwargs: thread
        ),
    ):
        response = client.post(
            "/project/threads",
            json={"pagination": {"first": 10}, "filter": {}},
        )
    assert response.status_code == 200
    assert [item["id"] for item in response.json()["data"]] == ["t1"]


def test_bulk_delete_enumerates_thread_pages(client):
    layer = _layer(
        get_thread_owner=AsyncMock(return_value=SimpleNamespace(user_id="p1")),
        list_threads=AsyncMock(
            return_value=SimpleNamespace(
                data=[{"id": "t1"}],
                pageInfo=SimpleNamespace(hasNextPage=False, endCursor=None),
            )
        ),
        delete_all_threads=AsyncMock(return_value=1),
    )
    with (
        patch("chainlit.server.get_data_layer", return_value=layer),
        patch("chainlit.server.managed_thread_ids_for", return_value=set()),
        patch(
            "chainlit.server.shared_managed_thread_ids", AsyncMock(return_value=set())
        ),
        patch("chainlit.server.supersede_thread_approvals", AsyncMock()),
        patch("chainlit.server.persist_thread_deleted", AsyncMock()),
        patch("chainlit.server.clear_persisted_thread_deleted", AsyncMock()),
        patch("chainlit.session.WebsocketSession.sessions_for_user", return_value=[]),
        patch("chainlit.session.WebsocketSession.sessions_for_thread", return_value=[]),
    ):
        response = client.delete("/project/threads")
    assert response.status_code == 200
    assert response.json()["deleted"] == 1
