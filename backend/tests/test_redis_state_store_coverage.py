from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest

from chainlit.state_store.base import LockNotAcquired, StateStoreError
from chainlit.state_store.redis import (
    _INCREMENT_SCRIPT,
    _RENEW_LOCK_SCRIPT,
    _SET_ADD_SCRIPT,
    RedisStateStore,
    _ttl_ms,
)


def _store(prefix="chainlit"):
    redis = SimpleNamespace(
        ping=AsyncMock(return_value=True),
        get=AsyncMock(return_value=b"value"),
        set=AsyncMock(return_value=True),
        delete=AsyncMock(return_value=1),
        exists=AsyncMock(return_value=1),
        pexpire=AsyncMock(return_value=True),
        eval=AsyncMock(return_value=1),
        srem=AsyncMock(return_value=1),
        smembers=AsyncMock(return_value=[b"a", "b"]),
        publish=AsyncMock(return_value=1),
        pubsub=MagicMock(),
        aclose=AsyncMock(),
    )
    with patch("redis.asyncio.Redis.from_url", return_value=redis):
        store = RedisStateStore("redis://localhost", prefix=prefix)
    return store, redis


def test_ttl_ms_validates_and_converts():
    assert _ttl_ms(None) is None
    assert _ttl_ms(0.5) == 500
    assert _ttl_ms(0.0001) == 1
    with pytest.raises(ValueError, match="ttl must be positive"):
        _ttl_ms(0)


def test_store_key_validation_and_prefix():
    store, _ = _store("prefix")
    assert store._key("k") == "prefix:k"
    with pytest.raises(ValueError, match="non-empty string"):
        store._key("")
    with pytest.raises(ValueError, match="non-empty string"):
        store._key(None)

    bare, _ = _store("")
    assert bare._key("k") == "k"


@pytest.mark.asyncio
async def test_basic_redis_operations():
    store, redis = _store()
    assert await store.ping() is True
    assert await store.get("k") == b"value"
    await store.set("k", b"v", ttl=1)
    redis.set.assert_awaited_with("chainlit:k", b"v", px=1000)

    assert await store.set_if_absent("k", b"v") is True
    redis.set.assert_awaited_with("chainlit:k", b"v", nx=True, px=None)

    await store.delete("a", "b")
    redis.delete.assert_awaited_with("chainlit:a", "chainlit:b")
    await store.delete()
    redis.delete.assert_awaited_once()

    assert await store.exists("k") is True
    await store.expire("k", 2)
    redis.pexpire.assert_awaited_with("chainlit:k", 2000)
    await store.expire("k", 0)
    redis.delete.assert_awaited_with("chainlit:k")


@pytest.mark.asyncio
async def test_set_and_increment_operations():
    store, redis = _store()
    await store.set_add("s", "member", ttl=1)
    redis.eval.assert_awaited_with(_SET_ADD_SCRIPT, 1, "chainlit:s", "member", "1000")

    await store.set_remove("s", "member")
    redis.srem.assert_awaited_with("chainlit:s", "member")

    assert await store.set_members("s") == {"a", "b"}

    assert await store.increment("counter", 2, ttl=0.5) == 1
    redis.eval.assert_awaited_with(_INCREMENT_SCRIPT, 1, "chainlit:counter", "2", "500")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "args", "kwargs", "message"),
    [
        ("set", ("k", "not-bytes"), {}, "values must be bytes"),
        ("set_if_absent", ("k", "not-bytes"), {}, "values must be bytes"),
        ("set_add", ("s", 1), {}, "set members must be strings"),
        ("increment", ("c", True), {}, "must be an integer"),
        ("increment", ("c", "1"), {}, "must be an integer"),
        ("publish", ("ch", "not-bytes"), {}, "messages must be bytes"),
    ],
)
async def test_redis_operations_reject_invalid_arguments(method, args, kwargs, message):
    store, _ = _store()
    with pytest.raises(TypeError, match=message):
        await getattr(store, method)(*args, **kwargs)


@pytest.mark.asyncio
async def test_publish_and_subscribe():
    store, redis = _store()
    await store.publish("ch", b"payload")
    redis.publish.assert_awaited_with("chainlit:ch", b"payload")

    async def listen():
        yield {"type": "subscribe"}
        yield {"type": "message", "data": b"one"}
        yield {"type": "message", "data": 2}
        yield {"type": "message", "data": None}

    pubsub = SimpleNamespace(
        subscribe=AsyncMock(),
        listen=listen,
        unsubscribe=AsyncMock(),
        aclose=AsyncMock(),
    )
    redis.pubsub.return_value = pubsub
    messages = [message async for message in store.subscribe("ch")]
    assert messages == [b"one", b"2"]
    pubsub.subscribe.assert_awaited_with("chainlit:ch")
    pubsub.unsubscribe.assert_awaited_with("chainlit:ch")
    pubsub.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_lock_acquire_renew_and_release():
    store, redis = _store()
    redis.set.return_value = True
    async with store.lock("k", ttl=2):
        redis.set.assert_awaited_with("chainlit:k", ANY, nx=True, px=2000)

    lock = store.lock("k", ttl=2)
    lock._token = "token"
    redis.eval.side_effect = [1, 1]
    assert await lock.renew() is True
    await lock.__aexit__(None, None, None)
    assert redis.eval.await_args_list[1].args[0] == _RENEW_LOCK_SCRIPT


@pytest.mark.asyncio
async def test_lock_fails_immediately_when_contended():
    store, redis = _store()
    redis.set.return_value = False
    with pytest.raises(LockNotAcquired):
        async with store.lock("k"):
            pass

    with pytest.raises(LockNotAcquired):
        async with store.lock("k", wait=0.001):
            pass

    lock = store.lock("k")
    lock._token = "token"
    redis.eval.return_value = 0
    assert await lock.renew() is False


@pytest.mark.asyncio
async def test_closed_store_fails_closed():
    store, redis = _store()
    await store.close()
    await store.close()
    redis.aclose.assert_awaited_once()

    with pytest.raises(StateStoreError):
        await store.ping()
    with pytest.raises(StateStoreError):
        await store.get("k")
    with pytest.raises(StateStoreError):
        await store.set("k", b"v")
    with pytest.raises(StateStoreError):
        await store.delete("k")
    with pytest.raises(StateStoreError):
        store.lock("k")
