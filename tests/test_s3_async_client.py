import pytest
import sys
from panpath import PanPath
from panpath.s3_async_client import AsyncS3Client, ClientError
from .utils import async_generator_to_list

from .conftest import S3_BUCKET


@pytest.fixture
async def testdir(request):
    """Fixture to auto-clean test artifacts after test."""
    requestid = hash((request.node.name, sys.executable, sys.version_info)) & 0xFFFFFFFF
    client = AsyncS3Client()
    outdir = f"s3://{S3_BUCKET}/test-{requestid}"
    await client.mkdir(outdir, exist_ok=True)
    yield outdir
    # Cleanup
    await client.rmtree(outdir, ignore_errors=True)


def test_asyncs3client_init():
    """Test AsyncS3Client initialization."""
    client = AsyncS3Client()
    assert client is not None
    assert isinstance(client, AsyncS3Client)


async def test_asyncs3client_get_client():
    """Test getting async S3 client."""
    client = AsyncS3Client()

    # open the client
    await client.read_bytes(f"{S3_BUCKET}/readonly.txt")

    client1 = await client._get_client()
    assert client1 is not None

    client2 = await client._get_client()
    assert client1 is client2

    await client1.close()
    client3 = await client._get_client()
    assert client3 is not client1

    await client.close()
    assert client._client is None


@pytest.mark.parametrize(
    "path,results",
    [
        ("s3://bucket/blob.txt", ("bucket", "blob.txt")),
        ("s3://mybucket/path/to/blob.txt", ("mybucket", "path/to/blob.txt")),
    ],
)
def test_asyncs3client_parse_s3_path(path, results):
    """Test parsing S3 paths."""
    client = AsyncS3Client()
    bucket, key = client._parse_path(path)
    assert (bucket, key) == results


async def test_asyncs3client_exists():
    """Test checking existence of buckets and objects using AsyncS3Client."""
    client = AsyncS3Client()
    # Note: This test assumes that the bucket and object do not exist.
    exists = await client.exists("s3://nonexistent-bucket-12345/nonexistent-blob.txt")
    assert exists is False

    assert not await client.exists("s3://nonexistent-bucket-12345")

    exists = await client.exists(f"s3://{S3_BUCKET}/readonly.txt")
    assert exists is True

    async with client:  # auto close
        exists = await client.exists(f"s3://{S3_BUCKET}")
        assert exists is True

    # new inner client will be recreated
    exists = await client.exists(f"s3://{S3_BUCKET}/")
    assert exists is True

    exists = await client.exists(f"s3://{S3_BUCKET}/nonexistent/")
    assert exists is False


async def test_asyncs3client_read_bytes():
    """Test reading bytes from an object using AsyncS3Client."""
    client = AsyncS3Client()
    # Live AWS returns AccessDenied (ClientError) for a missing bucket;
    # moto returns NoSuchBucket, which panpath maps to FileNotFoundError.
    with pytest.raises((ClientError, FileNotFoundError)):
        await client.read_bytes("s3://nonexistent-bucket-12345/nonexistent-blob.txt")
    with pytest.raises(FileNotFoundError):
        await client.read_bytes(f"s3://{S3_BUCKET}/nonexistent-blob.txt")

    content = await client.read_bytes(f"s3://{S3_BUCKET}/readonly.txt")
    assert content == b"123"


async def test_asyncs3client_read_text():
    """Test reading text from an object using AsyncS3Client."""
    client = AsyncS3Client()
    with pytest.raises((ClientError, FileNotFoundError)):
        await client.read_text("s3://nonexistent-bucket-12345/nonexistent-blob.txt")
    with pytest.raises(FileNotFoundError):
        await client.read_text(f"s3://{S3_BUCKET}/nonexistent-blob.txt")

    content = await client.read_text(f"s3://{S3_BUCKET}/readonly.txt", encoding="utf-8")
    assert content == "123"


@pytest.mark.parametrize("code", ["AccessDenied", "Forbidden", "403"])
async def test_asyncs3client_read_bytes_raises_permission_error(testdir, monkeypatch, code):
    """Denied GetObject calls surface as PermissionError, chained to the ClientError."""
    client = AsyncS3Client()
    path = f"{testdir}/denied.txt"
    await client.write_bytes(path, b"secret")
    underlying = await client._get_client()

    async def deny_get_object(**kwargs):
        raise ClientError({"Error": {"Code": code, "Message": "denied"}}, "GetObject")

    monkeypatch.setattr(underlying, "get_object", deny_get_object)
    with pytest.raises(PermissionError, match="S3 access denied") as excinfo:
        await client.read_bytes(path)
    assert isinstance(excinfo.value.__cause__, ClientError)


@pytest.mark.parametrize("code", ["NoSuchKey", "NoSuchBucket"])
async def test_asyncs3client_read_bytes_keeps_not_found_mapping(testdir, monkeypatch, code):
    """Not-found codes still map to FileNotFoundError."""
    client = AsyncS3Client()
    path = f"{testdir}/missing.txt"
    underlying = await client._get_client()

    async def missing_get_object(**kwargs):
        raise ClientError({"Error": {"Code": code, "Message": "missing"}}, "GetObject")

    monkeypatch.setattr(underlying, "get_object", missing_get_object)
    with pytest.raises(FileNotFoundError):
        await client.read_bytes(path)


async def test_asyncs3client_read_bytes_passes_through_unrelated_error(testdir, monkeypatch):
    """Codes outside the mapping propagate as the original ClientError."""
    client = AsyncS3Client()
    path = f"{testdir}/throttled.txt"
    underlying = await client._get_client()

    async def throttled_get_object(**kwargs):
        raise ClientError({"Error": {"Code": "SlowDown", "Message": "slow down"}}, "GetObject")

    monkeypatch.setattr(underlying, "get_object", throttled_get_object)
    with pytest.raises(ClientError) as excinfo:
        await client.read_bytes(path)
    assert excinfo.value.response["Error"]["Code"] == "SlowDown"


async def test_asyncs3client_mkdir(testdir):
    """Test creating a 'directory' in S3 using AsyncS3Client."""
    client = AsyncS3Client()
    await client.mkdir(f"{testdir}/subdir", exist_ok=True, parents=True)

    assert await client.exists(f"{testdir}/subdir")
    assert await client.is_dir(f"{testdir}/subdir")

    # exist_ok test
    await client.mkdir(f"{testdir}/subdir", exist_ok=True)

    # exist_ok test
    with pytest.raises(FileExistsError):
        await client.mkdir(f"{testdir}/subdir", exist_ok=False)

    # parents=False test
    with pytest.raises(FileNotFoundError):
        await client.mkdir(f"{testdir}/newdir/subdir", exist_ok=True, parents=False)


async def test_asyncs3client_get_set_metadata(testdir):
    """Test getting metadata of an object using AsyncS3Client."""
    client = AsyncS3Client()
    data = b"Metadata test data"
    path = f"{testdir}/metadata_blob.txt"
    await client.write_bytes(path, data)

    with pytest.raises(FileNotFoundError):
        await client.get_metadata(f"{testdir}/nonexistent_blob.txt")

    metadata = await client.get_metadata(path)
    assert isinstance(metadata, dict)
    assert "ContentLength" in metadata

    # Hyphens, not underscores: S3 user metadata travels as HTTP headers and
    # underscore keys are dropped by many servers.
    await client.set_metadata(path, {"custom-key": "custom-value"})
    metadata = await client.get_metadata(path)
    assert "custom-key" in metadata.get("Metadata", {})
    assert metadata["Metadata"]["custom-key"] == "custom-value"


@pytest.mark.parametrize(
    "metadata",
    [
        {"symlink_target": "s3://bucket/target.txt"},
        {"symlink-target": "s3://bucket/target.txt"},
        {"symlink_target": "s3://bucket/target.txt", "symlink-target": "s3://bucket/target.txt"},
    ],
    ids=["legacy-only", "hyphen-only", "both-equal"],
)
async def test_asyncs3client_set_metadata_writes_both_symlink_keys(testdir, metadata):
    """Rewriting metadata always leaves both symlink spellings agreeing on disk."""
    client = AsyncS3Client()
    path = f"{testdir}/rewritten_symlink"
    await client.touch(path)

    await client.set_metadata(path, metadata)

    user_meta = (await client.get_metadata(path))["Metadata"]
    assert user_meta["symlink-target"] == "s3://bucket/target.txt"
    assert user_meta["symlink_target"] == "s3://bucket/target.txt"
    assert await client.readlink(path) == "s3://bucket/target.txt"


async def test_asyncs3client_set_metadata_prefers_hyphen_on_conflict(testdir):
    """Conflicting spellings are reconciled to the hyphen key, which readlink prefers."""
    client = AsyncS3Client()
    path = f"{testdir}/conflicting_symlink"
    await client.touch(path)

    await client.set_metadata(
        path, {"symlink-target": "s3://bucket/new.txt", "symlink_target": "s3://bucket/old.txt"}
    )

    user_meta = (await client.get_metadata(path))["Metadata"]
    assert user_meta["symlink-target"] == "s3://bucket/new.txt"
    assert user_meta["symlink_target"] == "s3://bucket/new.txt"
    assert await client.readlink(path) == "s3://bucket/new.txt"


async def test_asyncs3client_set_metadata_does_not_invent_a_symlink(testdir):
    """Plain metadata stays plain, and the caller's dict is never mutated."""
    client = AsyncS3Client()
    path = f"{testdir}/plain_metadata"
    await client.touch(path)
    metadata = {"custom-key": "v"}

    await client.set_metadata(path, metadata)

    user_meta = (await client.get_metadata(path))["Metadata"]
    assert user_meta == {"custom-key": "v"}
    assert "symlink-target" not in user_meta
    assert "symlink_target" not in user_meta
    assert not await client.is_symlink(path)
    assert metadata == {"custom-key": "v"}


async def test_asyncs3client_set_metadata_preserves_custom_keys(testdir):
    """A custom key alongside a symlink key survives, and the caller's dict is unchanged."""
    client = AsyncS3Client()
    path = f"{testdir}/custom_plus_symlink"
    await client.touch(path)
    metadata = {"custom-key": "custom-value", "symlink_target": "s3://bucket/target.txt"}

    await client.set_metadata(path, metadata)

    user_meta = (await client.get_metadata(path))["Metadata"]
    assert user_meta["custom-key"] == "custom-value"
    assert user_meta["symlink-target"] == "s3://bucket/target.txt"
    assert user_meta["symlink_target"] == "s3://bucket/target.txt"
    assert metadata == {"custom-key": "custom-value", "symlink_target": "s3://bucket/target.txt"}


async def test_asyncs3client_set_metadata_presence_not_truthiness(testdir):
    """An empty-string target still counts as present and is mirrored."""
    client = AsyncS3Client()
    path = f"{testdir}/empty_symlink"
    await client.touch(path)

    await client.set_metadata(path, {"symlink_target": ""})

    user_meta = (await client.get_metadata(path))["Metadata"]
    assert "symlink-target" in user_meta
    assert user_meta["symlink-target"] == ""
    assert user_meta["symlink_target"] == ""


async def test_asyncs3client_symlink(testdir):
    """Test creating and reading a symlink using AsyncS3Client."""
    client = AsyncS3Client()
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

    # Verify reading symlinked object
    content = await client.read_bytes(resolved_path)
    assert content == data

    with pytest.raises(ValueError):
        await client.readlink(resolved_path)

    # relative symlink test
    relative_target = "target_blob.txt"
    await client.symlink_to(symlink_path, relative_target)
    resolved_path = await client.readlink(symlink_path)
    assert resolved_path == f"{testdir}/target_blob.txt"
    content = await client.read_bytes(resolved_path)
    assert content == data


async def test_asyncs3client_symlink_writes_both_metadata_keys(testdir, monkeypatch):
    """New symlinks expose metadata readable by current and legacy clients."""
    client = AsyncS3Client()
    path = f"{testdir}/both-keys-link"
    target = f"{testdir}/target.txt"
    sent = {}
    underlying = await client._get_client()
    real_put_object = underlying.put_object

    async def record_put_object(**kwargs):
        sent.update(kwargs)
        return await real_put_object(**kwargs)

    monkeypatch.setattr(underlying, "put_object", record_put_object)
    try:
        await client.symlink_to(path, target)
    finally:
        monkeypatch.setattr(underlying, "put_object", real_put_object)

    assert sent["Metadata"] == {"symlink-target": target, "symlink_target": target}


async def test_asyncs3client_legacy_symlink_metadata(monkeypatch):
    """Legacy S3 symlinks written with underscore symlink_target still resolve."""
    assert AsyncS3Client.symlink_target_metaname == "symlink-target"
    client = AsyncS3Client()

    async def _meta_abs(path):
        return {"Metadata": {"symlink_target": "s3://bucket/target.txt"}}

    monkeypatch.setattr(client, "get_metadata", _meta_abs)
    assert await client.is_symlink("s3://bucket/dir/link.txt") is True
    assert await client.readlink("s3://bucket/dir/link.txt") == "s3://bucket/target.txt"

    async def _meta_rel(path):
        return {"Metadata": {"symlink_target": "target.txt"}}

    monkeypatch.setattr(client, "get_metadata", _meta_rel)
    assert await client.is_symlink("s3://bucket/dir/link.txt") is True
    assert await client.readlink("s3://bucket/dir/link.txt") == "s3://bucket/dir/target.txt"

    async def _meta_both(path):
        return {
            "Metadata": {
                "symlink-target": "s3://bucket/new.txt",
                "symlink_target": "s3://bucket/old.txt",
            }
        }

    monkeypatch.setattr(client, "get_metadata", _meta_both)
    assert await client.readlink("s3://bucket/dir/link.txt") == "s3://bucket/new.txt"

    async def _meta_empty_new(path):
        return {"Metadata": {"symlink-target": "", "symlink_target": "old.txt"}}

    # Precedence is by presence, not truthiness: `or` would return the legacy target.
    monkeypatch.setattr(client, "get_metadata", _meta_empty_new)
    with pytest.raises(ValueError):
        await client.readlink("s3://bucket/dir/link.txt")


async def test_asyncs3client_glob(testdir):
    """Test globbing objects using AsyncS3Client."""
    client = AsyncS3Client()
    dirpath = f"{testdir}/globtest"
    await client.mkdir(dirpath, exist_ok=True, parents=True)

    # Create some objects
    blob_names = ["file1.txt", "file2.log", "data/file3.txt", "data/file4.log"]
    for name in blob_names:
        await client.write_text(f"{dirpath}/{name}", "data", encoding="utf-8")

    # Test globbing
    txt_files = await async_generator_to_list(
        client.glob(dirpath, "**/*.txt")
    )
    txt_file_names = sorted([path.rstrip("/").split("/")[-1] for path in txt_files])
    assert txt_file_names == sorted(["file1.txt", "file3.txt"])

    txt_files2 = await async_generator_to_list(client.glob(dirpath, "*.txt"))
    txt_file_names2 = sorted([path.rstrip("/").split("/")[-1] for path in txt_files2])
    assert txt_file_names2 == sorted(["file1.txt"])

    log_files = await async_generator_to_list(
        client.glob(dirpath, "**/*.log")
    )
    log_file_names = sorted([path.rstrip("/").split("/")[-1] for path in log_files])
    assert log_file_names == sorted(["file2.log", "file4.log"])

    log_files2 = await async_generator_to_list(client.glob(dirpath, "*.log"))
    log_file_names2 = sorted([path.rstrip("/").split("/")[-1] for path in log_files2])
    assert log_file_names2 == sorted(["file2.log"])

    files = await async_generator_to_list(client.glob(dirpath, "**"))
    assert len(files) >= 4  # At least the files we created


async def test_asyncs3client_walk(testdir):
    """Test walking objects using AsyncS3Client."""
    client = AsyncS3Client()
    dirpath = f"{testdir}/walktest"
    await client.mkdir(dirpath, exist_ok=True, parents=True)

    # Create some objects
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


async def test_asyncs3client_touch(testdir):
    """Test touching an object using AsyncS3Client."""
    client = AsyncS3Client()
    path = f"{testdir}/touched_blob.txt"

    # Touch new file
    await client.touch(path, exist_ok=True)
    assert await client.exists(path)
    content = await client.read_bytes(path)
    assert content == b""

    # Touch existing non-empty file with exist_ok=True preserves bytes
    data = b"existing async s3 content"
    await client.write_bytes(path, data)
    await client.touch(path, exist_ok=True)
    assert await client.read_bytes(path) == data

    # Touch existing file with exist_ok=False raises and preserves bytes
    with pytest.raises(FileExistsError):
        await client.touch(path, exist_ok=False)
    assert await client.read_bytes(path) == data



async def test_asyncs3client_rename(testdir):
    """Test renaming an object using AsyncS3Client."""
    client = AsyncS3Client()
    source_path = f"{testdir}/source_blob.txt"
    target_path = f"{testdir}/target_blob.txt"
    data = b"Data to rename"
    await client.write_bytes(source_path, data)

    # Rename object
    await client.rename(source_path, target_path)

    # Verify source no longer exists
    assert not await client.exists(source_path)

    # Verify target exists with correct content
    assert await client.exists(target_path)
    content = await client.read_bytes(target_path)
    assert content == data

    # Rename non-existent object
    with pytest.raises(FileNotFoundError):
        await client.rename(f"{testdir}/nonexistent_blob.txt", f"{testdir}/new_blob.txt")


async def test_asyncs3client_rename_succeeds_when_head_object_is_denied(testdir, monkeypatch):
    """Rename can proceed when HeadObject is denied but copy/delete are allowed."""
    client = AsyncS3Client()
    source = f"{testdir}/head-denied-source.txt"
    target = f"{testdir}/head-denied-target.txt"
    await client.write_bytes(source, b"rename me")
    underlying = await client._get_client()
    original_head_object = underlying.head_object

    async def deny_head_object(**kwargs):
        raise ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "denied"}}, "HeadObject"
        )

    monkeypatch.setattr(underlying, "head_object", deny_head_object)
    try:
        await PanPath(source, async_client=client).a_rename(target)
    finally:
        monkeypatch.setattr(underlying, "head_object", original_head_object)

    assert await client.read_bytes(target) == b"rename me"


async def test_asyncs3client_rename_markerless_directory(testdir):
    """A prefix-only directory has no marker; a_rename must still move it."""
    client = AsyncS3Client()
    source = f"{testdir}/markerless"
    target = f"{testdir}/renamed"
    await client.write_bytes(f"{source}/a.txt", b"data")

    source_path = PanPath(source)
    assert await source_path.a_is_dir()
    assert not await source_path.a_exists()  # prefix-only: no directory marker

    await source_path.a_rename(target)

    assert not await source_path.a_is_dir()
    moved = [item.name async for item in PanPath(target).a_iterdir()]
    assert moved == ["a.txt"]
    assert await PanPath(f"{target}/a.txt").a_read_bytes() == b"data"


async def test_asyncs3client_rename_missing_path_raises(testdir):
    """A genuinely missing a_rename source still raises FileNotFoundError."""
    with pytest.raises(FileNotFoundError):
        await PanPath(f"{testdir}/missing").a_rename(f"{testdir}/renamed-missing")


async def test_asyncs3client_rmdir(testdir):
    """Test removing a directory using AsyncS3Client."""
    client = AsyncS3Client()
    path = f"{testdir}/blob_to_remove"
    await client.mkdir(path, exist_ok=True, parents=True)

    await client.write_text(f"{path}/file.txt", "data", encoding="utf-8")
    with pytest.raises(OSError):
        await client.rmdir(path)

    await client.delete(f"{path}/file.txt")

    # Verify it exists
    assert await client.exists(path)

    # Remove the directory marker
    await client.rmdir(path)

    # Verify it no longer exists
    assert not await client.exists(path)

    with pytest.raises(FileNotFoundError):
        await client.rmdir(path)


async def test_asyncs3client_rmtree(testdir):
    """Test removing a directory tree using AsyncS3Client."""
    client = AsyncS3Client()
    dirpath = f"{testdir}/tree_to_remove"
    await client.mkdir(dirpath, exist_ok=True, parents=True)

    # Create some objects
    blob_names = ["file1.txt", "subdir/file2.txt", "subdir/nested/file3.txt"]
    for name in blob_names:
        await client.write_text(f"{dirpath}/{name}", "data", encoding="utf-8")

    # Verify they exist
    for name in blob_names:
        assert await client.exists(f"{dirpath}/{name}")

    # Remove the directory tree
    await client.rmtree(dirpath)

    # Verify they no longer exist
    for name in blob_names:
        assert not await client.exists(f"{dirpath}/{name}")


async def test_asyncs3client_rmtree_keeps_sibling_prefixes(testdir):
    """rmtree('.../data') must not delete '.../data-archive' or '.../database'."""
    client = AsyncS3Client()
    target = f"{testdir}/data"
    siblings = {f"{testdir}/data-archive": b"archive", f"{testdir}/database": b"db"}
    await client.write_bytes(f"{target}/keep.txt", b"target")
    for path, data in siblings.items():
        await client.write_bytes(f"{path}/keep.txt", data)

    await client.rmtree(target)

    # The requested tree is gone...
    assert not await client.exists(f"{target}/keep.txt")
    assert not await client.is_dir(target)
    # ...and its string-prefix siblings still hold their objects.
    for path, data in siblings.items():
        assert await client.read_bytes(f"{path}/keep.txt") == data


async def test_asyncs3client_copy(testdir):
    """Test copying an object using AsyncS3Client."""
    client = AsyncS3Client()
    source_path = f"{testdir}/source_copy.txt"
    target_path = f"{testdir}/target_copy.txt"
    data = b"Data to copy"
    await client.write_bytes(source_path, data)

    # Copy object
    await client.copy(source_path, target_path)

    # Verify both exist with same content
    assert await client.exists(source_path)
    assert await client.exists(target_path)
    content = await client.read_bytes(target_path)
    assert content == data

    # Copy directory should raise error
    dirpath = f"{testdir}/subdir"
    await client.mkdir(dirpath, exist_ok=True, parents=True)
    with pytest.raises(IsADirectoryError):
        await client.copy(dirpath, f"{testdir}/copy_of_dir")

    with pytest.raises(FileNotFoundError):
        await client.copy(f"{testdir}/nonexistent_copy.txt", f"{testdir}/new_copy.txt")

    # symlink test
    symlink_path = f"{testdir}/symlink_to_source.txt"
    await client.symlink_to(symlink_path, source_path)
    await client.copy(symlink_path, f"{testdir}/copy_of_symlink.txt", follow_symlinks=True)
    assert await client.exists(f"{testdir}/copy_of_symlink.txt")
    content = await client.read_bytes(f"{testdir}/copy_of_symlink.txt")
    assert content == data


async def test_asyncs3client_copytree(testdir):
    """Test copying a directory tree using AsyncS3Client."""
    client = AsyncS3Client()
    source_dir = f"{testdir}/source_tree"
    target_dir = f"{testdir}/target_tree"
    await client.mkdir(source_dir, exist_ok=True, parents=True)

    # Create some objects
    blob_names = ["file1.txt", "subdir/file2.txt", "subdir/nested/file3.txt"]
    for name in blob_names:
        await client.write_text(f"{source_dir}/{name}", "data", encoding="utf-8")

    # Copy the directory tree
    await client.copytree(source_dir, target_dir)

    # Verify objects exist in target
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


async def test_asyncs3client_write_bytes(testdir):
    """Test writing bytes to an object using AsyncS3Client."""
    client = AsyncS3Client()
    data = b"Test data"
    path = f"{testdir}/uploaded_blob.txt"
    await client.write_bytes(path, data)

    # Verify by reading back
    content = await client.read_bytes(path)
    assert content == data


async def test_asyncs3client_write_text(testdir):
    """Test writing text to an object using AsyncS3Client."""
    client = AsyncS3Client()
    data = "Hello, PanPath!"
    path = f"{testdir}/uploaded_text_blob.txt"
    await client.write_text(path, data, encoding="utf-8")

    # Verify by reading back
    content = await client.read_text(path, encoding="utf-8")
    assert content == data


async def test_asyncs3client_delete(testdir):
    """Test deleting an object using AsyncS3Client."""
    client = AsyncS3Client()
    data = b"Data to delete"
    path = f"{testdir}/blob_to_delete.txt"
    await client.write_bytes(path, data)

    # Verify it exists
    assert await client.exists(path)

    # Delete the object
    await client.delete(path)

    # Verify it no longer exists
    assert not await client.exists(path)

    with pytest.raises(FileNotFoundError):
        await client.delete(path)

    dirpath = f"{testdir}/subdir"
    await client.mkdir(dirpath, exist_ok=True, parents=True)
    with pytest.raises(IsADirectoryError):
        await client.delete(dirpath)


async def test_asyncs3client_list_dir(testdir):
    """Test listing objects in a 'directory' using AsyncS3Client."""
    client = AsyncS3Client()
    dirpath = f"{testdir}/listdir"
    await client.mkdir(dirpath, exist_ok=True, parents=True)

    # Create some objects
    blob_names = ["file1.txt", "file2.txt", "subdir/file3.txt"]
    for name in blob_names:
        await client.write_text(f"{dirpath}/{name}", "data", encoding="utf-8")

    assert await client.is_dir(f"{dirpath}/subdir")

    # List directory
    items = await client.list_dir(dirpath)
    item_names = sorted([item.rstrip("/").split("/")[-1] for item in items])
    expected_names = sorted(["file1.txt", "file2.txt", "subdir"])
    assert item_names == expected_names


async def test_asyncs3client_is_dir_file(testdir):
    """Test is_dir method of AsyncS3Client."""
    client = AsyncS3Client()
    assert await client.is_dir(f"s3://{S3_BUCKET}")  # existing bucket
    assert not await client.is_file(f"s3://{S3_BUCKET}")
    assert await client.is_dir(testdir)
    assert not await client.is_file(testdir)
    assert not await client.is_dir(f"{testdir}/nonexistent")

    file_path = f"{testdir}/somefile.txt"
    await client.write_text(file_path, "data", encoding="utf-8")
    assert not await client.is_dir(file_path)
    assert await client.is_file(file_path)

    assert not await client.is_file(f"{testdir}/nonexistent")
    assert not await client.is_dir(f"{testdir}/nonexistent")


async def test_asyncs3client_stat(testdir):
    """Test stat method of AsyncS3Client."""
    client = AsyncS3Client()
    file_path = f"{testdir}/statfile.txt"
    data = b"Stat data"
    await client.write_bytes(file_path, data)

    stat_result = await client.stat(file_path)
    assert stat_result.st_size == len(data)

    with pytest.raises(FileNotFoundError):
        await client.stat(f"{testdir}/nonexistent.txt")


async def test_asyncs3client_open_mode_error(testdir):
    """Test opening an object with invalid mode using AsyncS3Client."""
    client = AsyncS3Client()
    file_path = f"{testdir}/openmodeerror.txt"

    with pytest.raises(ValueError):
        client.open(file_path, mode="invalidmode")


async def test_asyncs3client_open_write(testdir):
    """Test opening an object for writing using AsyncS3Client."""
    client = AsyncS3Client()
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


async def test_asyncs3client_open_append(testdir):
    """Test opening an object for appending using AsyncS3Client."""
    client = AsyncS3Client()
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


async def test_asyncs3client_open_read(testdir):
    """Test opening an object for reading using AsyncS3Client."""
    client = AsyncS3Client()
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


async def test_asyncs3client_tell_seek(testdir):
    """Test tell and seek methods of AsyncS3Client."""
    client = AsyncS3Client()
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


async def test_asyncs3client_open_offset_and_range_seek(testdir):
    """Test offset= range open, 416/InvalidRange EOF, and large forward seek range reopen."""
    client = AsyncS3Client()
    file_path = f"{testdir}/range_payload.bin"
    payload = b"0123456789" + (b"A" * (128 * 1024)) + b"END!"
    await client.write_bytes(file_path, payload)

    async with client.open(file_path, mode="rb", offset=5) as f:
        assert await f.tell() == 5
        head = await f.read(5)
        assert head == b"56789"
        await f.seek(len(payload) - 4)
        assert await f.read() == b"END!"

    # Offset at or past EOF returns EOF cleanly (handles InvalidRange / 416)
    async with client.open(file_path, mode="rb", offset=len(payload)) as f:
        assert await f.read() == b""

    async with client.open(file_path, mode="rb", offset=len(payload) + 100) as f:
        assert await f.read() == b""


async def test_asyncs3client_list_dir_details_and_markerless_copytree(testdir):
    """Test list_dir_details and markerless copytree on S3."""
    client = AsyncS3Client()
    src = f"{testdir}/markerless_src"
    await client.write_bytes(f"{src}/alpha.txt", b"hello")
    await client.write_bytes(f"{src}/sub/beta.bin", b"0123456789")

    assert not await client.exists(src)
    assert await client.is_dir(src)

    details = await client.list_dir_details(src)
    by_name = {entry.rstrip("/").split("/")[-1]: (is_dir, st) for entry, is_dir, st in details}
    assert set(by_name.keys()) == {"alpha.txt", "sub"}
    assert by_name["alpha.txt"][0] is False
    assert by_name["alpha.txt"][1] is not None
    assert by_name["alpha.txt"][1].st_size == 5
    assert isinstance(by_name["alpha.txt"][1].st_mtime, float)
    assert by_name["sub"][0] is True

    dst = f"{testdir}/markerless_dst"
    await client.copytree(src, dst)
    assert await client.read_bytes(f"{dst}/alpha.txt") == b"hello"
    assert await client.read_bytes(f"{dst}/sub/beta.bin") == b"0123456789"
