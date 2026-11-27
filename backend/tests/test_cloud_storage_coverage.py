import asyncio
import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from google.api_core.exceptions import NotFound

from chainlit.data.utils import delete_storage_objects, queue_until_user_message


def _azure_blob_module():
    return importlib.import_module("chainlit.data.storage_clients.azure_blob")


def _azure_blob_client(module):
    container = MagicMock()
    service = MagicMock()
    service.get_container_client.return_value = container
    with patch.object(
        module.AsyncBlobServiceClient,
        "from_connection_string",
        return_value=service,
    ) as from_connection_string:
        client = module.AzureBlobStorageClient("container", "account", "key")
    return client, container, service, from_connection_string


def test_azure_blob_connection_string_and_read_url():
    module = _azure_blob_module()
    client, _container, service, from_connection_string = _azure_blob_client(module)
    connection = from_connection_string.call_args.args[0]
    assert "AccountName=account" in connection
    assert "AccountKey=key" in connection
    service.get_container_client.assert_called_once_with("container")

    with patch.object(module, "generate_blob_sas", return_value="token"):
        url = asyncio.run(client.get_read_url("path/file.txt"))
    assert url == (
        "https://account.blob.core.windows.net/container/path/file.txt?token"
    )

    client.storage_key = None
    with pytest.raises(Exception, match="Not using Azure Storage"):
        asyncio.run(client.get_read_url("path/file.txt"))


@pytest.mark.asyncio
async def test_azure_blob_upload_and_delete():
    module = _azure_blob_module()
    client, container, _, _ = _azure_blob_client(module)
    blob = MagicMock()
    blob.get_blob_properties = AsyncMock(
        return_value=SimpleNamespace(
            size=5,
            last_modified="now",
            etag="etag",
            content_settings=SimpleNamespace(content_type="text/plain"),
        )
    )
    blob.upload_blob = AsyncMock()
    container.get_blob_client.return_value = blob

    with patch.object(module, "generate_blob_sas", return_value="token"):
        result = await client.upload_file(
            "file.txt", "hello", "text/plain", content_disposition="inline"
        )
    assert result["object_key"] == "file.txt"
    assert result["size"] == 5
    assert blob.upload_blob.await_args.args[0] == b"hello"
    assert blob.upload_blob.await_args.kwargs["overwrite"] is True

    blob.delete_blob = AsyncMock()
    assert await client.delete_file("file.txt") is True
    blob.delete_blob.side_effect = module.ResourceNotFoundError("missing")
    assert await client.delete_file("file.txt") is True
    blob.delete_blob.side_effect = RuntimeError("db")
    assert await client.delete_file("file.txt") is False

    container.close = AsyncMock()
    client.service_client.close = AsyncMock()
    await client.close()
    container.close.assert_awaited_once()
    client.service_client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_azure_blob_upload_failure_is_wrapped():
    module = _azure_blob_module()
    client, container, _, _ = _azure_blob_client(module)
    container.get_blob_client.side_effect = RuntimeError("bad")
    with pytest.raises(Exception, match="Failed to upload file to Azure Blob Storage"):
        await client.upload_file("file.txt", b"data")


def _gcs_module():
    return importlib.import_module("chainlit.data.storage_clients.gcs")


def _gcs_client(module, *, service_account_credentials=False):
    bucket = MagicMock()
    client = MagicMock()
    client.bucket.return_value = bucket
    if service_account_credentials:
        with (
            patch.object(
                module.service_account.Credentials,
                "from_service_account_info",
                return_value="credential",
            ) as from_info,
            patch.object(
                module.storage, "Client", return_value=client
            ) as storage_client,
        ):
            instance = module.GCSStorageClient(
                "bucket", "project", "email@example.com", "key"
            )
        from_info.assert_called_once()
        assert storage_client.call_args.kwargs["project"] == "project"
    else:
        with (
            patch.object(module, "default", return_value=("credential", "adc-project")),
            patch.object(
                module.storage, "Client", return_value=client
            ) as storage_client,
        ):
            instance = module.GCSStorageClient("bucket")
        assert storage_client.call_args.kwargs["project"] == "adc-project"
    return instance, bucket, client


def test_gcs_credentials_and_read_url():
    module = _gcs_module()
    instance, bucket, client = _gcs_client(module, service_account_credentials=True)
    bucket.blob.return_value.generate_signed_url.return_value = "https://signed"
    assert instance.sync_get_read_url("file") == "https://signed"
    bucket.blob.assert_called_with("file")
    client.close.assert_not_called()


def test_gcs_sync_upload_and_delete_paths():
    module = _gcs_module()
    instance, bucket, _ = _gcs_client(module)
    blob = MagicMock()
    blob.exists.return_value = False
    blob.generate_signed_url.return_value = "https://signed"
    bucket.blob.return_value = blob

    result = instance.sync_upload_file("file", "hello", "text/plain")
    assert result["url"] == "https://signed"
    blob.upload_from_string.assert_called_once_with(b"hello", content_type="text/plain")

    blob.exists.return_value = True
    with pytest.raises(Exception, match="already exists"):
        instance.sync_upload_file("file", b"hello", overwrite=False)

    assert instance.sync_delete_file("file") is True
    blob.delete.side_effect = NotFound("missing")
    assert instance.sync_delete_file("file") is True
    blob.delete.side_effect = RuntimeError("db")
    assert instance.sync_delete_file("file") is False


@pytest.mark.asyncio
async def test_gcs_async_wrappers_and_close():
    module = _gcs_module()
    instance, _bucket, client = _gcs_client(module)
    with patch.object(module, "make_async", lambda fn: AsyncMock(side_effect=fn)):
        assert (await instance.upload_file("file", b"data"))["object_key"] == "file"
        assert await instance.delete_file("file") is True
    await instance.close()
    client.close.assert_called_once()


@pytest.mark.asyncio
async def test_delete_storage_objects_reports_failures():
    client = SimpleNamespace(delete_file=AsyncMock(return_value=True))
    await delete_storage_objects(client, ["a", "b"])
    assert client.delete_file.await_count == 2

    await delete_storage_objects(None, ["a"])

    client.delete_file.return_value = False
    with pytest.raises(RuntimeError, match="Failed to delete 1 storage object"):
        await delete_storage_objects(client, ["a"])


@pytest.mark.asyncio
async def test_queue_until_user_message_queues_and_executes():
    from chainlit.context import context_var

    @queue_until_user_message()
    async def persist(self, value):
        return value * 2

    class FakeSession:
        pass

    session = FakeSession()
    session.id = "s1"
    session.has_first_interaction = False
    session.thread_queues = {}

    with patch("chainlit.data.utils.WebsocketSession", FakeSession):
        token = context_var.set(SimpleNamespace(session=session))
        try:
            assert await persist(object(), 3) is None
            queued = session.thread_queues["persist"]
            assert len(queued) == 1

            session.has_first_interaction = True
            assert await persist(object(), 4) == 8
        finally:
            context_var.reset(token)
