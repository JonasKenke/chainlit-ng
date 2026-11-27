import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from chainlit.config import config


def _factory():
    return importlib.import_module("chainlit.data")


@pytest.fixture(autouse=True)
def reset_data_layer_factory():
    module = _factory()
    original_layer = module._data_layer
    original_initialized = module._data_layer_initialized
    module._data_layer = None
    module._data_layer_initialized = False
    yield
    module._data_layer = original_layer
    module._data_layer_initialized = original_initialized


def test_get_data_layer_warns_on_manual_assignment():
    module = _factory()
    manual = MagicMock()
    module._data_layer = manual
    with pytest.warns(DeprecationWarning, match="manually"):
        assert module.get_data_layer() is manual


def test_get_data_layer_uses_configured_callback(monkeypatch):
    module = _factory()
    layer = MagicMock()
    monkeypatch.setattr(config.code, "data_layer", lambda: layer, raising=False)
    assert module.get_data_layer() is layer


def test_get_data_layer_warns_about_legacy_literal_key(monkeypatch):
    module = _factory()
    monkeypatch.setattr(config.code, "data_layer", None, raising=False)
    monkeypatch.setenv("LITERAL_API_KEY", "legacy")
    with pytest.warns(UserWarning, match="LITERAL_API_KEY"):
        assert module.get_data_layer() is None


@pytest.mark.parametrize(
    ("env", "expected_client"),
    [
        (
            {
                "APP_AWS_REGION": "eu-central-1",
                "APP_AWS_ACCESS_KEY": "key",
                "APP_AWS_SECRET_KEY": "secret",
            },
            "S3StorageClient",
        ),
        ({"APP_GCS_PROJECT_ID": "project"}, "GCSStorageClient"),
        (
            {
                "APP_AZURE_STORAGE_ACCOUNT": "account",
                "APP_AZURE_STORAGE_ACCESS_KEY": "key",
            },
            "AzureBlobStorageClient",
        ),
        (
            {
                "APP_AWS_REGION": "eu-central-1",
                "APP_AWS_ACCESS_KEY": "key",
                "APP_AWS_SECRET_KEY": "secret",
                "APP_GCS_PROJECT_ID": "project",
            },
            None,
        ),
    ],
)
def test_get_data_layer_builds_database_backed_layer(monkeypatch, env, expected_client):
    module = _factory()
    monkeypatch.setattr(config.code, "data_layer", None, raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql://localhost/db")
    monkeypatch.setenv("BUCKET_NAME", "bucket")
    for key in (
        "APP_AWS_REGION",
        "APP_AWS_ACCESS_KEY",
        "APP_AWS_SECRET_KEY",
        "DEV_AWS_ENDPOINT",
        "APP_GCS_PROJECT_ID",
        "APP_GCS_CLIENT_EMAIL",
        "APP_GCS_PRIVATE_KEY",
        "APP_AZURE_STORAGE_ACCOUNT",
        "APP_AZURE_STORAGE_ACCESS_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    created = {}

    def make_client(**kwargs):
        created["kwargs"] = kwargs
        return MagicMock()

    targets = {
        "S3StorageClient": "chainlit.data.storage_clients.s3.S3StorageClient",
        "GCSStorageClient": "chainlit.data.storage_clients.gcs.GCSStorageClient",
        "AzureBlobStorageClient": "chainlit.data.storage_clients.azure_blob.AzureBlobStorageClient",
    }
    patches = []
    if expected_client:
        patches.append(patch(targets[expected_client], side_effect=make_client))
    else:
        patches.append(patch("warnings.warn"))

    with (
        patches[0],
        patch("chainlit.data.chainlit_data_layer.ChainlitDataLayer") as data_layer_cls,
    ):
        layer = module.get_data_layer()
    if expected_client:
        assert "kwargs" in created
    else:
        assert created == {}
    assert layer is data_layer_cls.return_value


def _azure_module():
    return importlib.import_module("chainlit.data.storage_clients.azure")


def _azure_client(module, *args, **kwargs):
    async def noop(*a, **k):
        return None

    methods = {name: noop for name in module.AzureStorageClient.__abstractmethods__}
    concrete = type("ConcreteAzureStorageClient", (module.AzureStorageClient,), methods)
    return concrete(*args, **kwargs)


@pytest.mark.asyncio
async def test_azure_storage_client_upload_and_close():
    module = _azure_module()
    file_client = SimpleNamespace(
        url="https://account.dfs/core/file", upload_data=MagicMock()
    )
    container = SimpleNamespace(
        get_file_client=MagicMock(return_value=file_client), close=MagicMock()
    )
    service = SimpleNamespace(
        get_file_system_client=MagicMock(return_value=container), close=MagicMock()
    )
    with patch.object(module, "DataLakeServiceClient", return_value=service):
        client = _azure_client(module, "https://account", "container", "cred", "?sig=x")

    result = await client.upload_file("key", b"data", "text/plain")
    assert result == {
        "object_key": "key",
        "url": "https://account.dfs/core/file?sig=x",
    }
    assert container.get_file_client.call_args.args == ("key",)
    await client.close()
    container.close.assert_called_once()
    service.close.assert_called_once()


@pytest.mark.asyncio
async def test_azure_storage_client_fails_closed_on_upload_error():
    module = _azure_module()
    container = SimpleNamespace(
        get_file_client=MagicMock(side_effect=RuntimeError("bad"))
    )
    service = SimpleNamespace(get_file_system_client=MagicMock(return_value=container))
    with patch.object(module, "DataLakeServiceClient", return_value=service):
        client = _azure_client(module, "https://account", "container", "cred")
    assert await client.upload_file("key", b"data") == {}


def test_azure_storage_client_survives_init_failure():
    module = _azure_module()
    with patch.object(module, "DataLakeServiceClient", side_effect=RuntimeError("bad")):
        client = _azure_client(module, "https://account", "container", "cred")
    assert not hasattr(client, "container_client")


def _s3_module():
    return importlib.import_module("chainlit.data.storage_clients.s3")


def _s3_client(module, client=None):
    client = client or MagicMock()
    with patch.object(module.boto3, "client", return_value=client):
        instance = module.S3StorageClient("bucket", region_name="eu-central-1")
    return instance, client


@pytest.mark.asyncio
async def test_s3_storage_client_read_and_upload_urls():
    module = _s3_module()
    client = MagicMock()
    client.generate_presigned_url.return_value = "https://signed"
    instance, client = _s3_client(module, client)
    with patch.object(module, "make_async", lambda fn: AsyncMock(side_effect=fn)):
        assert await instance.get_read_url("file") == "https://signed"
        result = await instance.upload_file("file", b"data", "text/plain")
    assert result["object_key"] == "file"
    assert result["url"].startswith("https://bucket.s3.")


@pytest.mark.asyncio
async def test_s3_storage_client_handles_failures():
    module = _s3_module()
    client = MagicMock()
    client.generate_presigned_url.side_effect = RuntimeError("bad")
    client.put_object.side_effect = RuntimeError("bad")
    client.delete_object.side_effect = RuntimeError("bad")
    instance, client = _s3_client(module, client)
    assert instance.sync_get_read_url("file") == "file"
    assert instance.sync_upload_file("file", b"data") == {}
    assert instance.sync_delete_file("file") is False

    client.put_object.side_effect = None
    result = instance.sync_upload_file(
        "file", b"data", "text/plain", content_disposition='attachment; filename="f"'
    )
    assert client.put_object.call_args.kwargs["ContentDisposition"] == (
        'attachment; filename="f"'
    )
    assert result["object_key"] == "file"


@pytest.mark.asyncio
async def test_s3_storage_client_delete_and_close():
    module = _s3_module()
    client = MagicMock()
    client.close = AsyncMock()
    instance, client = _s3_client(module, client)
    with patch.object(module, "make_async", lambda fn: AsyncMock(side_effect=fn)):
        assert await instance.delete_file("file") is True
    client.delete_object.assert_called_once_with(Bucket="bucket", Key="file")
    await instance.close()
    client.close.assert_awaited_once()


def test_s3_storage_client_survives_init_failure():
    module = _s3_module()
    with patch.object(module.boto3, "client", side_effect=RuntimeError("bad")):
        instance = module.S3StorageClient("bucket")
    assert not hasattr(instance, "client")
