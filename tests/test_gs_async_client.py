import pytest
import sys
from aiohttp import RequestInfo
from gcloud.aio.storage import Storage
from gcloud.aio.storage.constants import DEFAULT_TIMEOUT
from gcloud.aio.storage.storage import ResponseError
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL
from panpath import PanPath
from panpath.exceptions import NoStatError
from panpath.gs_async_client import AsyncGSClient
from .conftest import GCS_BUCKET
from .utils import async_generator_to_list


def _make_response_error(status: int, message: str = "") -> ResponseError:
    request_info = RequestInfo(
        URL("https://storage.googleapis.com/storage/v1/b/bucket/o/blob"),
        "GET",
        CIMultiDictProxy(CIMultiDict()),
    )
    err = ResponseError(request_info, (), status=status, message=message)
    assert type(err) is ResponseError
    return err


def _stub_copy_probes(monkeypatch, client):
    """Make copy()'s pre-flight probes succeed without touching the network."""

    async def exists(path):
        return True

    async def is_symlink(path):
        return False

    async def is_dir(path):
        return False

    monkeypatch.setattr(client, "exists", exists)
    monkeypatch.setattr(client, "is_symlink", is_symlink)
    monkeypatch.setattr(client, "is_dir", is_dir)


@pytest.fixture
async def testdir(request):
    """Fixture to auto-clean test artifacts after test."""
    requestid = hash((request.node.name, sys.executable, sys.version_info)) & 0xFFFFFFFF
    client = AsyncGSClient()
    outdir = f"gs://{GCS_BUCKET}/panpath-test-{requestid}"
    await client.mkdir(outdir, exist_ok=True)
    yield outdir
    # Cleanup
    await client.rmtree(outdir, ignore_errors=True)


def test_asyncgsclient_init():
    """Test AsyncGSClient initialization."""
    client = AsyncGSClient()
    assert client is not None
    assert isinstance(client, AsyncGSClient)


async def test_asyncgsclient_get_client():
    """Test getting async storage client."""
    client = AsyncGSClient()
    storage = await client._get_client()
    assert isinstance(storage, Storage)

    storage2 = await client._get_client()
    assert storage is storage2  # Should return cached storage

    await storage.close()  # Simulate closed session
    storage3 = await client._get_client()

    assert storage is not storage3  # Should create new storage after close

    await client.close()
    assert client._client is None


@pytest.mark.parametrize(
    "path,results",
    [
        ("gs://bucket/blob.txt", ("bucket", "blob.txt")),
        ("gs://mybucket/path/to/blob.txt", ("mybucket", "path/to/blob.txt")),
    ],
)
def test_asyncgsclient_parse_gs_path(path, results):
    """Test parsing GCS paths."""
    client = AsyncGSClient()
    bucket, blob_path = client._parse_path(path)
    assert (bucket, blob_path) == results


async def test_asyncgsclient_exists():
    """Test the exists method of AsyncGSClient."""
    client = AsyncGSClient()
    # Note: This test assumes that the bucket and blob do not exist.
    exists = await client.exists("gs://nonexistent-bucket-12345/nonexistent-blob.txt")
    assert exists is False

    exists = await client.exists(f"gs://{GCS_BUCKET}/readonly.txt")
    assert exists is True

    async with client:  # auto close
        exists = await client.exists(f"gs://{GCS_BUCKET}")
        assert exists is True

    # new inner storage will be recreated
    exists = await client.exists(f"gs://{GCS_BUCKET}/")
    assert exists is True

    exists = await client.exists(f"gs://{GCS_BUCKET}/nonexistent/")
    assert exists is False


async def test_asyncgsclient_read_bytes():
    """Test reading bytes from a blob using AsyncGSClient."""
    client = AsyncGSClient()
    with pytest.raises(FileNotFoundError):
        await client.read_bytes("gs://nonexistent-bucket-12345/nonexistent-blob.txt")

    content = await client.read_bytes(f"gs://{GCS_BUCKET}/readonly.txt")
    assert content == b"123"


async def test_asyncgsclient_read_text():
    """Test reading text from a blob using AsyncGSClient."""
    client = AsyncGSClient()
    with pytest.raises(FileNotFoundError):
        await client.read_text("gs://nonexistent-bucket-12345/nonexistent-blob.txt")

    content = await client.read_text(
        f"gs://{GCS_BUCKET}/readonly.txt", encoding="utf-8"
    )
    assert content == "123"


async def test_asyncgsclient_read_bytes_maps_404_to_file_not_found(testdir, monkeypatch):
    """404 responses on download map to FileNotFoundError chained from ResponseError."""
    async with AsyncGSClient() as client:
        path = f"{testdir}/missing.txt"
        storage = await client._get_client()

        async def missing_download(*args, **kwargs):
            raise _make_response_error(404, "Not Found")

        monkeypatch.setattr(storage, "download", missing_download)
        with pytest.raises(FileNotFoundError, match="GCS blob not found") as excinfo:
            await client.read_bytes(path)
        assert isinstance(excinfo.value.__cause__, ResponseError)
        assert excinfo.value.__cause__.status == 404


@pytest.mark.parametrize("status", [401, 403])
async def test_asyncgsclient_read_bytes_raises_permission_error(testdir, monkeypatch, status):
    """401/403 responses on download map to PermissionError chained from ResponseError."""
    async with AsyncGSClient() as client:
        path = f"{testdir}/denied.txt"
        await client.write_bytes(path, b"secret")
        storage = await client._get_client()

        async def denied_download(*args, **kwargs):
            raise _make_response_error(status, "Access Denied")

        monkeypatch.setattr(storage, "download", denied_download)
        with pytest.raises(PermissionError, match="GCS access denied") as excinfo:
            await client.read_bytes(path)
        assert isinstance(excinfo.value.__cause__, ResponseError)
        assert excinfo.value.__cause__.status == status


async def test_asyncgsclient_read_bytes_reraises_server_error(testdir, monkeypatch):
    """5xx ResponseError on download propagates unchanged with its status intact."""
    async with AsyncGSClient() as client:
        path = f"{testdir}/server-error.txt"
        storage = await client._get_client()

        async def failing_download(*args, **kwargs):
            raise _make_response_error(500, "Internal Server Error")

        monkeypatch.setattr(storage, "download", failing_download)
        with pytest.raises(ResponseError) as excinfo:
            await client.read_bytes(path)
        assert type(excinfo.value) is ResponseError
        assert excinfo.value.status == 500


async def test_asyncgsclient_read_bytes_reraises_none_status(testdir, monkeypatch):
    """ResponseError with status=None degrades gracefully and re-raises unchanged."""
    async with AsyncGSClient() as client:
        path = f"{testdir}/none-status.txt"
        storage = await client._get_client()

        async def failing_download(*args, **kwargs):
            err = _make_response_error(500, "Unknown")
            err.status = None  # type: ignore[assignment]
            raise err

        monkeypatch.setattr(storage, "download", failing_download)
        with pytest.raises(ResponseError) as excinfo:
            await client.read_bytes(path)
        assert type(excinfo.value) is ResponseError
        assert excinfo.value.status is None


async def test_asyncgsclient_read_bytes_propagates_timeout_error(testdir, monkeypatch):
    """Non-HTTP exceptions like TimeoutError on download propagate unchanged."""
    async with AsyncGSClient() as client:
        path = f"{testdir}/timeout.txt"
        storage = await client._get_client()

        async def timeout_download(*args, **kwargs):
            raise TimeoutError("timed out")

        monkeypatch.setattr(storage, "download", timeout_download)
        with pytest.raises(TimeoutError):
            await client.read_bytes(path)


async def test_asyncgsclient_mkdir(request):
    """Test creating a 'directory' in GCS using AsyncGSClient."""
    requestid = hash((request.node.name, sys.executable, sys.version_info)) & 0xFFFFFFFF
    client = AsyncGSClient()
    path = f"gs://{GCS_BUCKET}/mkdir-{requestid}/"
    await client.mkdir(f"{path}/subdir", exist_ok=True, parents=True)
    try:
        assert await client.exists(f"{path}/subdir")
        assert await client.is_dir(f"{path}/subdir")

        # exist_ok test
        await client.mkdir(f"{path}/subdir", exist_ok=True)

        # exist_ok test
        with pytest.raises(FileExistsError):
            await client.mkdir(f"{path}/subdir", exist_ok=False)

        # parents=False test
        with pytest.raises(FileNotFoundError):
            await client.mkdir(f"{path}/newdir/subdir", exist_ok=True, parents=False)
    finally:
        # Clean up by deleting the created blobs
        await client.rmtree(
            f"gs://{GCS_BUCKET}/mkdir-{requestid}", ignore_errors=True
        )


async def test_asyncgsclient_get_set_metadata(testdir):
    """Test getting metadata of a blob using AsyncGSClient."""
    client = AsyncGSClient()
    data = b"Metadata test data"
    path = f"{testdir}/metadata_blob.txt"
    await client.write_bytes(path, data)

    with pytest.raises(Exception):
        await client.get_metadata(f"{testdir}/nonexistent_blob.txt")

    metadata = await client.get_metadata(path)
    assert isinstance(metadata, dict)

    await client.set_metadata(path, {"custom_key": "custom_value"})
    metadata = (await client.get_metadata(path))["metadata"]
    assert "custom_key" in metadata
    assert metadata["custom_key"] == "custom_value"


async def test_asyncgsclient_symlink(testdir):
    """Test creating and reading a symlink using AsyncGSClient."""
    client = AsyncGSClient()
    target_path = f"{testdir}/target_blob.txt"
    symlink_path = f"{testdir}/symlink_blob.txt"
    data = b"Symlink target data"
    await client.write_bytes(target_path, data)

    await client.symlink_to(symlink_path, target_path)
    # Verify symlink
    is_symlink = await client.is_symlink(symlink_path)
    assert is_symlink is True

    assert not await client.is_symlink(f"{testdir}/nonexistent_symlink.txt")

    resolved_path = await client.readlink(symlink_path)
    assert resolved_path == target_path

    # Verify reading symlinked blob
    content = await client.read_bytes(resolved_path)
    assert content == data

    with pytest.raises(ValueError):
        await client.readlink(resolved_path)

    # relative symlink
    target_path = "target_blob.txt"
    await client.symlink_to(symlink_path, target_path)
    resolved_path = await client.readlink(symlink_path)
    assert resolved_path == f"{testdir}/target_blob.txt"
    assert await client.read_bytes(resolved_path) == data


async def test_asyncgsclient_glob(testdir):
    """Test globbing blobs using AsyncGSClient."""
    client = AsyncGSClient()
    dirpath = f"{testdir}/globtest"
    await client.mkdir(dirpath, exist_ok=True, parents=True)

    # Create some blobs
    blob_names = ["file1.txt", "file2.log", "data/file3.txt", "data/file4.log"]
    for name in blob_names:
        await client.write_text(f"{dirpath}/{name}", "data", encoding="utf-8")

    # Test globbing
    txt_files = await async_generator_to_list(client.glob(dirpath, "**/*.txt"))
    txt_file_names = sorted([path.rstrip("/").split("/")[-1] for path in txt_files])
    assert txt_file_names == sorted(["file1.txt", "file3.txt"])

    txt_files2 = await async_generator_to_list(client.glob(dirpath, "*.txt"))
    txt_file_names2 = sorted([path.rstrip("/").split("/")[-1] for path in txt_files2])
    assert txt_file_names2 == sorted(["file1.txt"])

    log_files = await async_generator_to_list(client.glob(dirpath, "**/*.log"))
    log_file_names = sorted([path.rstrip("/").split("/")[-1] for path in log_files])
    assert log_file_names == sorted(["file2.log", "file4.log"])

    log_files2 = await async_generator_to_list(client.glob(dirpath, "*.log"))
    log_file_names2 = sorted([path.rstrip("/").split("/")[-1] for path in log_files2])
    assert log_file_names2 == sorted(["file2.log"])

    files = await async_generator_to_list(client.glob(dirpath, "**"))
    assert len(files) >= 4  # At least the files we created


async def test_asyncgsclient_walk(testdir):
    """Test walking blobs using AsyncGSClient."""
    client = AsyncGSClient()
    dirpath = f"{testdir}/walktest"
    await client.mkdir(dirpath, exist_ok=True, parents=True)

    # Create some blobs
    blob_names = ["file1.txt", "subdir/file2.txt", "subdir/nested/file3.txt"]
    for name in blob_names:
        await client.write_text(f"{dirpath}/{name}", "data", encoding="utf-8")

    all_items = []
    async for root, dirs, files in client.walk(dirpath):
        all_items.append((root, dirs, files))

    all_roots = [item[0].split("/")[-1] for item in all_items]
    assert sorted(all_roots) == sorted(["walktest", "subdir", "nested"])

    all_dirs = [item[1] for item in all_items]
    assert all_dirs == [["subdir"], ["nested"], []]

    all_files = [item[2] for item in all_items]
    assert all_files == [["file1.txt"], ["file2.txt"], ["file3.txt"]]


async def test_asyncgsclient_touch(testdir):
    """Test touching a blob using AsyncGSClient."""
    client = AsyncGSClient()
    path = f"{testdir}/touched_blob.txt"

    # Touch new file
    await client.touch(path, exist_ok=True)
    assert await client.exists(path)
    content = await client.read_bytes(path)
    assert content == b""

    # Touch existing non-empty file with exist_ok=True preserves bytes
    data = b"existing async gcs content"
    await client.write_bytes(path, data)
    await client.touch(path, exist_ok=True)
    assert await client.read_bytes(path) == data

    # Touch existing file with exist_ok=False raises and preserves bytes
    with pytest.raises(FileExistsError):
        await client.touch(path, exist_ok=False)
    assert await client.read_bytes(path) == data


async def test_asyncgsclient_rename(testdir):
    """Test renaming a blob using AsyncGSClient."""
    client = AsyncGSClient()
    source_path = f"{testdir}/source_blob.txt"
    target_path = f"{testdir}/target_blob.txt"
    data = b"Data to rename"
    await client.write_bytes(source_path, data)

    # Rename blob
    await client.rename(source_path, target_path)

    # Verify source no longer exists
    assert not await client.exists(source_path)

    # Verify target exists with correct content
    assert await client.exists(target_path)
    content = await client.read_bytes(target_path)
    assert content == data

    # Rename non-existent blob
    with pytest.raises(FileNotFoundError):
        await client.rename(f"{testdir}/nonexistent_blob.txt", f"{testdir}/new_blob.txt")


async def test_asyncgsclient_rename_succeeds_when_exists_is_denied(testdir, monkeypatch):
    """Rename does not rely on exists(), which reports denied probes as False."""
    client = AsyncGSClient()
    source_path = f"{testdir}/exists-denied-source.txt"
    target_path = f"{testdir}/exists-denied-target.txt"
    await client.write_bytes(source_path, b"rename me")

    async def deny_exists(path):
        return False

    monkeypatch.setattr(client, "exists", deny_exists)
    await client.rename(source_path, target_path)

    assert await client.read_bytes(target_path) == b"rename me"


async def test_asyncgsclient_rmdir(testdir):
    """Test removing a blob using AsyncGSClient."""
    client = AsyncGSClient()
    path = f"{testdir}/blob_to_remove"
    await client.mkdir(path, exist_ok=True, parents=True)

    # Verify it exists
    assert await client.exists(path)

    # Remove the blob
    await client.rmdir(path)

    # Verify it no longer exists
    assert not await client.exists(path)

    with pytest.raises(FileNotFoundError):
        await client.rmdir(path)

    await client.mkdir(path, exist_ok=True, parents=True)
    await client.write_text(f"{path}/file.txt", "data", encoding="utf-8")
    with pytest.raises(OSError):
        await client.rmdir(path)


async def test_asyncgsclient_rmtree(testdir):
    """Test removing a directory tree using AsyncGSClient."""
    client = AsyncGSClient()
    dirpath = f"{testdir}/tree_to_remove"

    with pytest.raises(FileNotFoundError):
        await client.rmtree(dirpath)

    await client.rmtree(dirpath, ignore_errors=True)
    await client.mkdir(dirpath, exist_ok=True, parents=True)

    # Create some blobs
    blob_names = ["file1.txt", "subdir/file2.txt", "subdir/nested/file3.txt"]
    for name in blob_names:
        await client.write_text(f"{dirpath}/{name}", "data", encoding="utf-8")

    with pytest.raises(NotADirectoryError):
        await client.rmtree(f"{dirpath}/file1.txt")

    await client.rmtree(f"{dirpath}/file1.txt", ignore_errors=True)

    # Verify blobs exist
    for name in blob_names:
        assert await client.exists(f"{dirpath}/{name}")

    # Remove the directory tree
    await client.rmtree(dirpath)

    # Verify blobs no longer exist
    for name in blob_names:
        assert not await client.exists(f"{dirpath}/{name}")

    # Removing non-existent directory should not raise error
    await client.rmtree(dirpath, ignore_errors=True)


async def test_asyncgsclient_copy(testdir):
    """Test copying a blob using AsyncGSClient."""
    client = AsyncGSClient()
    source_path = f"{testdir}/source_blob.txt"
    target_path = f"{testdir}/target_blob.txt"
    data = b"Data to copy"
    await client.write_bytes(source_path, data)

    # Copy blob
    await client.copy(source_path, target_path)

    # Verify source exists
    assert await client.exists(source_path)

    # Verify target exists with correct content
    assert await client.exists(target_path)
    content = await client.read_bytes(target_path)
    assert content == data

    # Copy non-existent blob
    with pytest.raises(FileNotFoundError):
        await client.copy(f"{testdir}/nonexistent_blob.txt", f"{testdir}/new_blob.txt")

    # follow_symlinks test
    symlink_path = f"{testdir}/symlink_blob.txt"
    await client.symlink_to(symlink_path, source_path)
    await client.copy(symlink_path, f"{testdir}/copied_from_symlink.txt", follow_symlinks=True)
    assert await client.read_bytes(f"{testdir}/copied_from_symlink.txt") == data

    # error if dir
    dirpath = f"{testdir}/some_dir"
    await client.mkdir(dirpath, exist_ok=True, parents=True)
    with pytest.raises(IsADirectoryError):
        await client.copy(dirpath, f"{testdir}/copy_of_dir")


async def test_copy_passes_timeout_and_bounded_chunk(monkeypatch):
    """Server-side copy must outlive gcloud-aio's 10s default and bound each POST."""
    async with AsyncGSClient() as client:
        storage = await client._get_client()
        _stub_copy_probes(monkeypatch, client)
        captured = {}

        async def fake_copy(*args, **kwargs):
            captured.update(kwargs)
            return {}

        monkeypatch.setattr(storage, "copy", fake_copy)

        await client.copy("gs://bucket/src.bin", "gs://bucket/dst.bin")

        assert captured["timeout"] >= 600
        assert captured["timeout"] > DEFAULT_TIMEOUT
        assert captured["params"]["maxBytesRewrittenPerCall"] == str(64 * 1024 * 1024)


async def test_copy_treats_timeout_as_success_when_destination_complete(monkeypatch):
    """A client timeout does not fail the copy when GCS finished the rewrite."""
    async with AsyncGSClient() as client:
        storage = await client._get_client()
        _stub_copy_probes(monkeypatch, client)

        async def timeout_copy(*args, **kwargs):
            raise TimeoutError()

        async def matching_metadata(*args, **kwargs):
            return {"size": "1234"}

        monkeypatch.setattr(storage, "copy", timeout_copy)
        monkeypatch.setattr(storage, "download_metadata", matching_metadata)

        assert await client.copy("gs://bucket/src.bin", "gs://bucket/dst.bin") is None


async def test_copy_reraises_timeout_when_destination_incomplete(monkeypatch):
    """An incomplete destination keeps the timeout but with a useful message."""
    async with AsyncGSClient() as client:
        storage = await client._get_client()
        _stub_copy_probes(monkeypatch, client)

        async def timeout_copy(*args, **kwargs):
            raise TimeoutError()

        async def partial_metadata(bucket, blob, **kwargs):
            return {"size": "1234" if blob == "src.bin" else "12"}

        monkeypatch.setattr(storage, "copy", timeout_copy)
        monkeypatch.setattr(storage, "download_metadata", partial_metadata)

        with pytest.raises(TimeoutError) as excinfo:
            await client.copy("gs://bucket/src.bin", "gs://bucket/dst.bin")

        assert isinstance(excinfo.value, OSError)
        assert str(excinfo.value)
        assert "timed out" in str(excinfo.value).lower()


async def test_rename_passes_timeout_and_bounded_chunk(monkeypatch):
    """rename() shares the bounded, generous-timeout server-side copy."""
    async with AsyncGSClient() as client:
        storage = await client._get_client()
        captured = {}

        async def fake_copy(*args, **kwargs):
            captured.update(kwargs)
            return {}

        async def fake_delete(*args, **kwargs):
            return None

        monkeypatch.setattr(storage, "copy", fake_copy)
        monkeypatch.setattr(storage, "delete", fake_delete)

        await client.rename("gs://bucket/src.bin", "gs://bucket/dst.bin")

        assert captured["timeout"] >= 600
        assert captured["timeout"] > DEFAULT_TIMEOUT
        assert captured["params"]["maxBytesRewrittenPerCall"] == str(64 * 1024 * 1024)


async def test_copy_fallback_path_uses_generous_timeout(monkeypatch):
    """download/upload fallback for unsupported copy must not inherit the 10s default."""
    async with AsyncGSClient() as client:
        storage = await client._get_client()
        _stub_copy_probes(monkeypatch, client)
        captured = {}

        async def unsupported_copy(*args, **kwargs):
            raise _make_response_error(501, "Not Implemented")

        async def fake_download(*args, **kwargs):
            captured["download"] = kwargs
            return b"data"

        async def fake_upload(*args, **kwargs):
            captured["upload"] = kwargs
            return {}

        monkeypatch.setattr(storage, "copy", unsupported_copy)
        monkeypatch.setattr(storage, "download", fake_download)
        monkeypatch.setattr(storage, "upload", fake_upload)

        await client.copy("gs://bucket/src.bin", "gs://bucket/dst.bin")

        assert captured["download"]["timeout"] >= 600
        assert captured["download"]["timeout"] > DEFAULT_TIMEOUT
        assert captured["upload"]["timeout"] >= 600
        assert captured["upload"]["timeout"] > DEFAULT_TIMEOUT


async def test_asyncgsclient_rmtree_keeps_sibling_prefixes(testdir):
    """rmtree('.../data') must not delete '.../data-archive' or '.../database'."""
    client = AsyncGSClient()
    target = f"{testdir}/data"
    siblings = {f"{testdir}/data-archive": b"archive", f"{testdir}/database": b"db"}
    await client.mkdir(target, exist_ok=True)
    await client.write_bytes(f"{target}/keep.txt", b"target")
    for path, data in siblings.items():
        await client.mkdir(path, exist_ok=True)
        await client.write_bytes(f"{path}/keep.txt", data)

    await client.rmtree(target)

    # The requested tree is gone...
    assert not await client.exists(f"{target}/keep.txt")
    assert not await client.exists(target)
    # ...and its string-prefix siblings still hold their objects.
    for path, data in siblings.items():
        assert await client.read_bytes(f"{path}/keep.txt") == data


async def test_asyncgsclient_copytree(testdir):
    """Test copying a directory tree using AsyncGSClient."""
    client = AsyncGSClient()
    source_dir = f"{testdir}/source_tree"
    target_dir = f"{testdir}/target_tree"
    await client.mkdir(source_dir, exist_ok=True, parents=True)

    # Create some blobs
    blob_names = ["file1.txt", "subdir/file2.txt", "subdir/nested/file3.txt"]
    for name in blob_names:
        await client.write_text(f"{source_dir}/{name}", "data", encoding="utf-8")

    # Copy the directory tree
    await client.copytree(source_dir, target_dir)

    # Verify blobs exist in target
    for name in blob_names:
        assert await client.exists(f"{target_dir}/{name}")
        content = await client.read_text(f"{target_dir}/{name}", encoding="utf-8")
        assert content == "data"

    # Copy non-existent directory
    with pytest.raises(FileNotFoundError):
        await client.copytree(f"{testdir}/nonexistent_tree", f"{testdir}/new_tree")

    # symlink test
    symlink_dir = f"{testdir}/symlink_tree"
    await client.symlink_to(symlink_dir, source_dir)
    await client.copytree(symlink_dir, f"{testdir}/copied_from_symlink_tree", follow_symlinks=True)
    for name in blob_names:
        assert await client.exists(f"{testdir}/copied_from_symlink_tree/{name}")
        content = await client.read_text(
            f"{testdir}/copied_from_symlink_tree/{name}", encoding="utf-8"
        )
        assert content == "data"

    # error if source not dir
    file_path = f"{testdir}/some_file.txt"
    await client.write_text(file_path, "data", encoding="utf-8")
    with pytest.raises(NotADirectoryError):
        await client.copytree(file_path, f"{testdir}/copy_of_file_tree")


async def test_asyncgsclient_write_bytes(testdir):
    """Test writing bytes to a blob using AsyncGSClient."""
    client = AsyncGSClient()
    data = b"Test data"
    path = f"{testdir}/uploaded_blob.txt"
    await client.write_bytes(path, data)

    # Verify by reading back
    content = await client.read_bytes(path)
    assert content == data


async def test_asyncgsclient_write_text(testdir):
    """Test writing text to a blob using AsyncGSClient."""
    client = AsyncGSClient()
    data = "Hello, PanPath!"
    path = f"{testdir}/uploaded_text_blob.txt"
    await client.write_text(path, data, encoding="utf-8")

    # Verify by reading back
    content = await client.read_text(path, encoding="utf-8")
    assert content == data


async def test_asyncgsclient_delete(testdir):
    """Test deleting a blob using AsyncGSClient."""
    client = AsyncGSClient()
    data = b"Data to delete"
    path = f"{testdir}/blob_to_delete.txt"
    await client.write_bytes(path, data)

    # Verify it exists
    assert await client.exists(path)

    # Delete the blob
    await client.delete(path)

    # Verify it no longer exists
    assert not await client.exists(path)

    with pytest.raises(FileNotFoundError):
        await client.delete(path)

    dirpath = f"{testdir}/subdir"
    await client.mkdir(dirpath, exist_ok=True, parents=True)
    with pytest.raises(IsADirectoryError):
        await client.delete(dirpath)


async def test_asyncgsclient_delete_maps_404_to_file_not_found(testdir, monkeypatch):
    """404 responses on delete map to FileNotFoundError chained from ResponseError."""
    async with AsyncGSClient() as client:
        path = f"{testdir}/missing_delete.txt"
        storage = await client._get_client()

        async def missing_delete(*args, **kwargs):
            raise _make_response_error(404, "Not Found")

        monkeypatch.setattr(storage, "delete", missing_delete)
        with pytest.raises(FileNotFoundError, match="GCS blob not found") as excinfo:
            await client.delete(path)
        assert isinstance(excinfo.value.__cause__, ResponseError)
        assert excinfo.value.__cause__.status == 404


@pytest.mark.parametrize("status", [401, 403])
async def test_asyncgsclient_delete_raises_permission_error(testdir, monkeypatch, status):
    """401/403 responses on delete map to PermissionError chained from ResponseError."""
    async with AsyncGSClient() as client:
        path = f"{testdir}/denied_delete.txt"
        await client.write_bytes(path, b"secret")
        storage = await client._get_client()

        async def denied_delete(*args, **kwargs):
            raise _make_response_error(status, "Access Denied")

        monkeypatch.setattr(storage, "delete", denied_delete)
        with pytest.raises(PermissionError, match="GCS access denied") as excinfo:
            await client.delete(path)
        assert isinstance(excinfo.value.__cause__, ResponseError)
        assert excinfo.value.__cause__.status == status


async def test_asyncgsclient_delete_reraises_server_error(testdir, monkeypatch):
    """5xx ResponseError on delete propagates unchanged with its status intact."""
    async with AsyncGSClient() as client:
        path = f"{testdir}/server_error_delete.txt"
        await client.write_bytes(path, b"secret")
        storage = await client._get_client()

        async def failing_delete(*args, **kwargs):
            raise _make_response_error(500, "Internal Server Error")

        monkeypatch.setattr(storage, "delete", failing_delete)
        with pytest.raises(ResponseError) as excinfo:
            await client.delete(path)
        assert type(excinfo.value) is ResponseError
        assert excinfo.value.status == 500


async def test_asyncgsclient_delete_propagates_timeout_error(testdir, monkeypatch):
    """Non-HTTP exceptions like TimeoutError on delete propagate unchanged."""
    async with AsyncGSClient() as client:
        path = f"{testdir}/timeout_delete.txt"
        await client.write_bytes(path, b"secret")
        storage = await client._get_client()

        async def timeout_delete(*args, **kwargs):
            raise TimeoutError("timed out")

        monkeypatch.setattr(storage, "delete", timeout_delete)
        with pytest.raises(TimeoutError):
            await client.delete(path)


async def test_asyncgsclient_list_dir(testdir):
    """Test listing blobs in a 'directory' using AsyncGSClient."""
    client = AsyncGSClient()
    dirpath = f"{testdir}/listdir"
    await client.mkdir(dirpath, exist_ok=True, parents=True)

    # Create some blobs
    blob_names = ["file1.txt", "file2.txt", "subdir/file3.txt"]
    for name in blob_names:
        await client.write_text(f"{dirpath}/{name}", "data", encoding="utf-8")

    assert await client.is_dir(f"{dirpath}/subdir")

    # List directory
    items = await client.list_dir(dirpath)
    item_names = sorted([item.rstrip("/").split("/")[-1] for item in items])
    expected_names = sorted(["file1.txt", "file2.txt", "subdir"])
    assert item_names == expected_names


async def test_asyncgsclient_is_dir_file(testdir):
    """Test is_dir method of AsyncGSClient."""
    client = AsyncGSClient()
    assert await client.is_dir(f"gs://{GCS_BUCKET}")  # existing bucket
    assert not await client.is_file(f"gs://{GCS_BUCKET}")
    assert await client.is_dir(testdir)
    assert not await client.is_file(testdir)
    assert not await client.is_dir(f"{testdir}/nonexistent")

    file_path = f"{testdir}/somefile.txt"
    await client.write_text(file_path, "data", encoding="utf-8")
    assert not await client.is_dir(file_path)
    assert await client.is_file(file_path)

    assert not await client.is_file(f"{testdir}/nonexistent")
    assert not await client.is_dir(f"{testdir}/nonexistent")


async def test_asyncgsclient_path_info(testdir):
    """path_info answers from one listing and agrees with exists()/is_dir()."""
    client = AsyncGSClient()

    file_path = f"{testdir}/probe_file.txt"
    await client.write_text(file_path, "data", encoding="utf-8")

    marker_dir = f"{testdir}/probe_marker_dir"
    await client.mkdir(marker_dir, exist_ok=True)

    markerless_dir = f"{testdir}/probe_markerless"
    await client.write_text(f"{markerless_dir}/child.txt", "data", encoding="utf-8")

    both = f"{testdir}/probe_both"
    await client.write_text(both, "data", encoding="utf-8")
    await client.write_text(f"{both}/child.txt", "data", encoding="utf-8")

    missing = f"{testdir}/probe_missing"
    root = f"gs://{GCS_BUCKET}"

    for path in (file_path, marker_dir, missing, root, both):
        assert await client.path_info(path) == (
            await client.exists(path),
            await client.is_dir(path),
        )

    # A markerless directory has no object for exists() to find; its children
    # are exactly what path_info's single listing sees, so it reports a dir.
    assert await client.path_info(markerless_dir) == (True, True)
    assert (await client.exists(markerless_dir), await client.is_dir(markerless_dir)) == (
        False,
        True,
    )

    # The path object delegates to the async and sync clients.
    path = PanPath(file_path)
    assert await path.a_path_info() == (True, False)
    assert path.path_info() == (True, False)


async def test_asyncgsclient_stat(testdir):
    """Test stat method of AsyncGSClient."""
    client = AsyncGSClient()
    file_path = f"{testdir}/statfile.txt"
    data = b"Stat data"
    await client.write_bytes(file_path, data)

    stat_result = await client.stat(file_path)
    assert stat_result.st_size == len(data)

    with pytest.raises(NoStatError):
        await client.stat(f"{testdir}/nonexistent.txt")


async def test_asyncgsclient_open_mode_error(testdir):
    """Test opening a blob with invalid mode using AsyncGSClient."""
    client = AsyncGSClient()
    file_path = f"{testdir}/openmodeerror.txt"

    with pytest.raises(ValueError):
        client.open(file_path, mode="invalidmode")


async def test_asyncgsclient_open_write(testdir):
    """Test opening a blob for writing using AsyncGSClient."""
    client = AsyncGSClient()
    file_path = f"{testdir}/openwrite.txt"

    async with client.open(file_path, mode="wb") as f:
        await f.write(b"Open read data")
        with pytest.raises(ValueError):
            async for _ in f:
                pass
        with pytest.raises(ValueError):
            await f.tell()
        with pytest.raises(ValueError):
            await f.seek(0)

    assert await client.read_bytes(file_path) == b"Open read data"

    # chunked write
    async with client.open(file_path, mode="wb") as f:
        await f.write(b"Open ")
        await f.write(b"read ")
        await f.write("data")

    assert await client.read_bytes(file_path) == b"Open read data"

    with pytest.raises(FileNotFoundError):
        async with client.open(f"{testdir}/nonexistent.txt", mode="rb") as f:
            pass


async def test_asyncgsclient_open_append(testdir):
    """Test opening a blob for appending using AsyncGSClient."""
    client = AsyncGSClient()
    file_path = f"{testdir}/openappend.txt"

    await client.write_bytes(file_path, b"Existing ")

    async with client.open(file_path, mode="ab") as f:
        await f.write(b"Append")
        with pytest.raises(ValueError):
            await f.read()
        with pytest.raises(ValueError):
            await f.readline()

    assert await client.read_bytes(file_path) == b"Existing Append"

    # chunked write
    async with client.open(file_path, mode="a") as f:
        await f.write("Append2 ")
        await f.write("Append3")

    assert await client.read_bytes(file_path) == b"Existing AppendAppend2 Append3"

    async with client.open(f"{testdir}/nonexistent.txt", mode="a") as f:
        await f.write(b"New data")

    assert await client.read_bytes(f"{testdir}/nonexistent.txt") == b"New data"


async def test_asyncgsclient_open_read(testdir):
    """Test opening a blob for reading using AsyncGSClient."""
    client = AsyncGSClient()
    file_path = f"{testdir}/openread.txt"
    data = b"Open read data"
    await client.write_bytes(file_path, data)

    async with client.open(file_path, mode="rb") as f:
        content = await f.read()
        assert content == data
        with pytest.raises(ValueError):
            await f.write(b"more data")

    # chunked read
    async with client.open(file_path, mode="rb") as f:
        chunk = await f.read(4)
        assert chunk == data[:4]
        chunk = await f.read(4)
        assert chunk == data[4:8]
        chunk = await f.read()
        assert chunk == data[8:]

    # chunked read text
    lines = ["line1\n", "line2\n", "line3"]
    async with client.open(file_path, mode="w") as f:
        await f.writelines(lines)
    async with client.open(file_path, mode="r", encoding="utf-8") as f:
        line = await f.readline()
        assert line == "line1\n"
        line = await f.readline()
        assert line == "line2\n"
        rest = await f.readline(size=3)
        assert rest == "lin"

    # readlines
    async with client.open(file_path, mode="r", encoding="utf-8") as f:
        lines = await f.readlines()
        assert lines == ["line1\n", "line2\n", "line3"]

    # loop
    async with client.open(file_path, mode="r", encoding="utf-8") as f:
        lines = []
        async for line in f:
            lines.append(line)
        assert lines == ["line1\n", "line2\n", "line3"]

    f = client.open(file_path, mode="rb")
    await f.close()
    assert f.closed

    with pytest.raises(ValueError):
        await f.read()
    with pytest.raises(ValueError):
        await f.readline()
    with pytest.raises(ValueError):
        await f.write(b"more data")
    with pytest.raises(ValueError):
        await f.tell()
    with pytest.raises(ValueError):
        await f.seek(0)

    f = client.open(file_path, mode="wb")
    await f.close()
    await f.close()  # closing again should be fine
    with pytest.raises(ValueError):
        await f.write(b"more data")

    with pytest.raises(FileNotFoundError):
        async with client.open(f"{testdir}/nonexistent.txt", mode="rb") as f:
            pass


async def test_asyncgsclient_tell_seek(testdir):
    """Test tell and seek methods of AsyncGSClient."""
    client = AsyncGSClient()
    file_path = f"{testdir}/tellseek.txt"
    data = b"0123456789"
    await client.write_bytes(file_path, data)

    async with client.open(file_path, mode="rb") as f:
        pos = await f.tell()
        assert pos == 0

        chunk = await f.read(4)
        assert chunk == b"0123"
        pos = await f.tell()
        assert pos == 4

        with pytest.raises(OSError):
            # can't do backward seek in streaming read
            await f.seek(2)

        chunk = await f.read(3)
        assert chunk == b"456"
        pos = await f.tell()
        assert pos == 7

        await f.seek(1, whence=1)
        chunk = await f.read(2)
        assert chunk == b"89"
        pos = await f.tell()
        assert pos == 10

        await f.seek(0)
        chunk = await f.read()
        assert chunk == data
        pos = await f.tell()
        assert pos == len(data)

        with pytest.raises(OSError):
            await f.seek(0, whence=2)

        with pytest.raises(ValueError):
            await f.seek(0, whence=3)

    async with client.open(file_path, mode="r", encoding="utf-8") as f:
        pos = await f.tell()
        assert pos == 0

        chunk = await f.read(4)
        assert chunk == "0123"
        pos = await f.tell()
        assert pos == 4

        with pytest.raises(OSError):
            # can't do backward seek in streaming read
            await f.seek(2)

        chunk = await f.read(3)
        assert chunk == "456"
        pos = await f.tell()
        assert pos == 7

        await f.seek(0)
        chunk = await f.read()
        assert chunk == data.decode("utf-8")
        pos = await f.tell()
        assert pos == len(data)


async def test_asyncgsclient_flush_noop_on_empty_write_buffer(testdir):
    """Test that flush is a no-op when write buffer is empty."""
    client = AsyncGSClient()
    file_path = f"{testdir}/flushnoop.txt"

    async with client.open(file_path, mode="wb") as f:
        # Directly call flush without writing anything
        await f.flush()

    # Verify that the file was created and is empty
    content = await client.read_bytes(file_path)
    assert content == b""


async def test_asyncgsclient_write_flush_counter(testdir):
    """Test that flush updates the write counter correctly."""
    client = AsyncGSClient()
    file_path = f"{testdir}/writeflushcounter.txt"

    async with client.open(
        file_path,
        mode="wb",
        chunk_size=4,
        upload_warning_threshold=2,
    ) as f:
        await f.write(b"123")
        # not reached chunk size yet, so flush should be no-op
        assert f._upload_count == 0

        await f.write(b"4")
        content = await client.read_bytes(file_path)
        assert content == b"1234"

        # reached chunk size, so flush should have uploaded once
        assert f._upload_count == 1

        with pytest.warns(ResourceWarning):
            await f.write(b"5678")

        # reached chunk size again, so flush should have uploaded twice
        assert f._upload_count == 2

    content = await client.read_bytes(file_path)
    assert content == b"12345678"
