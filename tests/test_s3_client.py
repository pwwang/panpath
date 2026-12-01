import pytest
import sys
from panpath import PanPath
from panpath.s3_client import S3Client, ClientError

from .conftest import S3_BUCKET


@pytest.fixture
def testdir(request):
    """Fixture to auto-clean test artifacts after test."""
    requestid = hash((request.node.name, sys.executable, sys.version_info)) & 0xFFFFFFFF
    client = S3Client()
    outdir = f"s3://{S3_BUCKET}/test-{requestid}"
    client.mkdir(outdir, exist_ok=True)
    yield outdir
    # Cleanup
    client.rmtree(outdir, ignore_errors=True)


def test_s3client_init():
    """Test S3Client initialization."""
    client = S3Client()
    assert client is not None
    assert isinstance(client, S3Client)


@pytest.mark.parametrize(
    "path,results",
    [
        ("s3://bucket/blob.txt", ("bucket", "blob.txt")),
        ("s3://mybucket/path/to/blob.txt", ("mybucket", "path/to/blob.txt")),
    ],
)
def test_s3client_parse_path(path, results):
    """Test parsing S3 paths."""
    bucket, key = S3Client._parse_path(path)
    assert (bucket, key) == results


def test_s3client_exists():
    """Test checking existence of buckets and objects using S3Client."""
    client = S3Client()
    # Note: This test assumes that the bucket and object do not exist.
    exists = client.exists("s3://nonexistent-bucket-12345/nonexistent-blob.txt")
    assert exists is False

    assert not client.exists("s3://nonexistent-bucket-12345")

    exists = client.exists(f"s3://{S3_BUCKET}/readonly.txt")
    assert exists is True

    exists = client.exists(f"s3://{S3_BUCKET}")
    assert exists is True

    exists = client.exists(f"s3://{S3_BUCKET}/")
    assert exists is True

    exists = client.exists(f"s3://{S3_BUCKET}/nonexistent/")
    assert exists is False


def test_s3client_read_bytes():
    """Test reading bytes from an object using S3Client."""
    client = S3Client()
    # Live AWS returns AccessDenied (ClientError) for a missing bucket;
    # moto returns NoSuchBucket, which panpath maps to FileNotFoundError.
    with pytest.raises((ClientError, FileNotFoundError)):
        client.read_bytes("s3://nonexistent-bucket-12345/nonexistent-blob.txt")
    with pytest.raises(FileNotFoundError):
        client.read_bytes(f"s3://{S3_BUCKET}/nonexistent-blob.txt")

    content = client.read_bytes(f"s3://{S3_BUCKET}/readonly.txt")
    assert content == b"123"


def test_s3client_read_text():
    """Test reading text from an object using S3Client."""
    client = S3Client()
    with pytest.raises((ClientError, FileNotFoundError)):
        client.read_text("s3://nonexistent-bucket-12345/nonexistent-blob.txt")
    with pytest.raises(FileNotFoundError):
        client.read_text(f"s3://{S3_BUCKET}/nonexistent-blob.txt")

    content = client.read_text(f"s3://{S3_BUCKET}/readonly.txt", encoding="utf-8")
    assert content == "123"


@pytest.mark.parametrize("code", ["AccessDenied", "Forbidden", "403"])
def test_s3client_read_bytes_raises_permission_error(testdir, monkeypatch, code):
    """Denied GetObject calls surface as PermissionError, chained to the ClientError."""
    client = S3Client()
    path = f"{testdir}/denied.txt"
    client.write_bytes(path, b"secret")

    def deny_get_object(**kwargs):
        raise ClientError({"Error": {"Code": code, "Message": "denied"}}, "GetObject")

    monkeypatch.setattr(client._client, "get_object", deny_get_object)
    with pytest.raises(PermissionError, match="S3 access denied") as excinfo:
        client.read_bytes(path)
    assert isinstance(excinfo.value.__cause__, ClientError)


def test_s3client_read_text_raises_permission_error(testdir, monkeypatch):
    """PanPath.read_text reaches read_bytes, so users see PermissionError, not ClientError."""
    client = S3Client()
    path = f"{testdir}/denied.txt"
    client.write_bytes(path, b"secret")

    def deny_get_object(**kwargs):
        raise ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "denied"}}, "GetObject"
        )

    monkeypatch.setattr(client._client, "get_object", deny_get_object)
    with pytest.raises(PermissionError):
        PanPath(path, client=client).read_text()


@pytest.mark.parametrize("code", ["NoSuchKey", "NoSuchBucket"])
def test_s3client_read_bytes_keeps_not_found_mapping(testdir, monkeypatch, code):
    """Not-found codes still map to FileNotFoundError."""
    client = S3Client()
    path = f"{testdir}/missing.txt"

    def missing_get_object(**kwargs):
        raise ClientError({"Error": {"Code": code, "Message": "missing"}}, "GetObject")

    monkeypatch.setattr(client._client, "get_object", missing_get_object)
    with pytest.raises(FileNotFoundError):
        client.read_bytes(path)


def test_s3client_read_bytes_passes_through_unrelated_error(testdir, monkeypatch):
    """Codes outside the mapping propagate as the original ClientError."""
    client = S3Client()
    path = f"{testdir}/throttled.txt"

    def throttled_get_object(**kwargs):
        raise ClientError({"Error": {"Code": "SlowDown", "Message": "slow down"}}, "GetObject")

    monkeypatch.setattr(client._client, "get_object", throttled_get_object)
    with pytest.raises(ClientError) as excinfo:
        client.read_bytes(path)
    assert excinfo.value.response["Error"]["Code"] == "SlowDown"


def test_s3client_exists_false_when_denied(testdir, monkeypatch):
    """exists() answers "can I see it": AccessDenied stays a False, not a raise."""
    client = S3Client()
    path = f"{testdir}/denied.txt"
    client.write_bytes(path, b"secret")

    def deny_head_object(**kwargs):
        raise ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "denied"}}, "HeadObject"
        )

    monkeypatch.setattr(client._client, "head_object", deny_head_object)
    assert client.exists(path) is False


def test_s3client_mkdir(testdir):
    """Test creating a 'directory' in S3 using S3Client."""
    client = S3Client()
    client.mkdir(f"{testdir}/subdir", exist_ok=True, parents=True)

    assert client.exists(f"{testdir}/subdir")
    assert client.is_dir(f"{testdir}/subdir")

    # exist_ok test
    client.mkdir(f"{testdir}/subdir", exist_ok=True)

    # exist_ok test
    with pytest.raises(FileExistsError):
        client.mkdir(f"{testdir}/subdir", exist_ok=False)

    # parents=False test
    with pytest.raises(FileNotFoundError):
        client.mkdir(f"{testdir}/newdir/subdir", exist_ok=True, parents=False)


def test_s3client_get_set_metadata(testdir):
    """Test getting metadata of an object using S3Client."""
    client = S3Client()
    data = b"Metadata test data"
    path = f"{testdir}/metadata_blob.txt"
    client.write_bytes(path, data)

    with pytest.raises(FileNotFoundError):
        client.get_metadata(f"{testdir}/nonexistent_blob.txt")

    metadata = client.get_metadata(path)
    assert isinstance(metadata, dict)

    client.set_metadata(path, {"custom-key": "custom-value"})
    metadata = client.get_metadata(path)
    assert "custom-key" in metadata.get("Metadata", {})
    assert metadata.get("Metadata", {})["custom-key"] == "custom-value"


@pytest.mark.parametrize(
    "metadata",
    [
        {"symlink_target": "s3://bucket/target.txt"},
        {"symlink-target": "s3://bucket/target.txt"},
        {"symlink_target": "s3://bucket/target.txt", "symlink-target": "s3://bucket/target.txt"},
    ],
    ids=["legacy-only", "hyphen-only", "both-equal"],
)
def test_s3client_set_metadata_writes_both_symlink_keys(testdir, metadata):
    """Rewriting metadata always leaves both symlink spellings agreeing on disk."""
    client = S3Client()
    path = f"{testdir}/rewritten_symlink"
    client.touch(path)

    client.set_metadata(path, metadata)

    user_meta = client.get_metadata(path)["Metadata"]
    assert user_meta["symlink-target"] == "s3://bucket/target.txt"
    assert user_meta["symlink_target"] == "s3://bucket/target.txt"
    assert client.readlink(path) == "s3://bucket/target.txt"


def test_s3client_set_metadata_prefers_hyphen_on_conflict(testdir):
    """Conflicting spellings are reconciled to the hyphen key, which readlink prefers."""
    client = S3Client()
    path = f"{testdir}/conflicting_symlink"
    client.touch(path)

    client.set_metadata(
        path, {"symlink-target": "s3://bucket/new.txt", "symlink_target": "s3://bucket/old.txt"}
    )

    user_meta = client.get_metadata(path)["Metadata"]
    assert user_meta["symlink-target"] == "s3://bucket/new.txt"
    assert user_meta["symlink_target"] == "s3://bucket/new.txt"
    assert client.readlink(path) == "s3://bucket/new.txt"


def test_s3client_set_metadata_does_not_invent_a_symlink(testdir):
    """Plain metadata stays plain, and the caller's dict is never mutated."""
    client = S3Client()
    path = f"{testdir}/plain_metadata"
    client.touch(path)
    metadata = {"custom-key": "v"}

    client.set_metadata(path, metadata)

    user_meta = client.get_metadata(path)["Metadata"]
    assert user_meta == {"custom-key": "v"}
    assert "symlink-target" not in user_meta
    assert "symlink_target" not in user_meta
    assert not client.is_symlink(path)
    assert metadata == {"custom-key": "v"}


def test_s3client_set_metadata_preserves_custom_keys(testdir):
    """A custom key alongside a symlink key survives, and the caller's dict is unchanged."""
    client = S3Client()
    path = f"{testdir}/custom_plus_symlink"
    client.touch(path)
    metadata = {"custom-key": "custom-value", "symlink_target": "s3://bucket/target.txt"}

    client.set_metadata(path, metadata)

    user_meta = client.get_metadata(path)["Metadata"]
    assert user_meta["custom-key"] == "custom-value"
    assert user_meta["symlink-target"] == "s3://bucket/target.txt"
    assert user_meta["symlink_target"] == "s3://bucket/target.txt"
    assert metadata == {"custom-key": "custom-value", "symlink_target": "s3://bucket/target.txt"}


def test_s3client_set_metadata_presence_not_truthiness(testdir):
    """An empty-string target still counts as present and is mirrored."""
    client = S3Client()
    path = f"{testdir}/empty_symlink"
    client.touch(path)

    client.set_metadata(path, {"symlink_target": ""})

    user_meta = client.get_metadata(path)["Metadata"]
    assert "symlink-target" in user_meta
    assert user_meta["symlink-target"] == ""
    assert user_meta["symlink_target"] == ""


def test_s3client_symlink(testdir):
    """Test creating and reading a symlink using S3Client."""
    client = S3Client()
    target_path = f"{testdir}/target_blob.txt"
    symlink_path = f"{testdir}/symlink_blob.txt"
    data = b"Symlink target data"
    client.write_bytes(target_path, data)

    client.symlink_to(symlink_path, target_path)

    # Verify symlink
    is_symlink = client.is_symlink(symlink_path)
    assert is_symlink is True

    assert not client.is_symlink(f"{testdir}/nonexistent_symlink.txt")

    resolved_path = client.readlink(symlink_path)
    assert resolved_path == target_path

    # Verify reading symlinked object
    content = client.read_bytes(resolved_path)
    assert content == data

    with pytest.raises(ValueError):
        client.readlink(resolved_path)

    # relative symlink
    relative_target = "target_blob.txt"
    client.symlink_to(symlink_path, relative_target)
    resolved_path = client.readlink(symlink_path)
    assert resolved_path == f"{testdir}/target_blob.txt"
    assert client.read_bytes(resolved_path) == data


def test_s3client_symlink_writes_both_metadata_keys(testdir, monkeypatch):
    """New symlinks expose metadata readable by current and legacy clients."""
    client = S3Client()
    path = f"{testdir}/both-keys-link"
    target = f"{testdir}/target.txt"
    sent = {}
    real_put_object = client._client.put_object

    def record_put_object(**kwargs):
        sent.update(kwargs)
        return real_put_object(**kwargs)

    monkeypatch.setattr(client._client, "put_object", record_put_object)
    client.symlink_to(path, target)

    assert sent["Metadata"] == {"symlink-target": target, "symlink_target": target}
    assert client.is_symlink(path)
    assert client.readlink(path) == target


def test_s3client_legacy_symlink_metadata(monkeypatch):
    """Legacy S3 symlinks written with underscore symlink_target still resolve."""
    assert S3Client.symlink_target_metaname == "symlink-target"
    client = S3Client()

    # Absolute legacy target
    monkeypatch.setattr(
        client,
        "get_metadata",
        lambda path: {"Metadata": {"symlink_target": "s3://bucket/target.txt"}},
    )
    assert client.is_symlink("s3://bucket/dir/link.txt") is True
    assert client.readlink("s3://bucket/dir/link.txt") == "s3://bucket/target.txt"

    # Relative legacy target
    monkeypatch.setattr(
        client,
        "get_metadata",
        lambda path: {"Metadata": {"symlink_target": "target.txt"}},
    )
    assert client.is_symlink("s3://bucket/dir/link.txt") is True
    assert client.readlink("s3://bucket/dir/link.txt") == "s3://bucket/dir/target.txt"

    # Current hyphenated key takes precedence when both are present
    monkeypatch.setattr(
        client,
        "get_metadata",
        lambda path: {
            "Metadata": {
                "symlink-target": "s3://bucket/new.txt",
                "symlink_target": "s3://bucket/old.txt",
            }
        },
    )
    assert client.readlink("s3://bucket/dir/link.txt") == "s3://bucket/new.txt"

    # Precedence is by presence, not truthiness: `or` would return the legacy target.
    monkeypatch.setattr(
        client,
        "get_metadata",
        lambda path: {"Metadata": {"symlink-target": "", "symlink_target": "old.txt"}},
    )
    with pytest.raises(ValueError):
        client.readlink("s3://bucket/dir/link.txt")


def test_s3client_glob(testdir):
    """Test globbing objects using S3Client."""
    client = S3Client()
    dirpath = f"{testdir}/globtest"
    client.mkdir(dirpath, exist_ok=True, parents=True)

    # Create some objects
    blob_names = ["file1.txt", "file2.log", "data/file3.txt", "data/file4.log"]
    for name in blob_names:
        client.write_text(f"{dirpath}/{name}", "data", encoding="utf-8")

    # Test globbing
    txt_files = client.glob(dirpath, "**/*.txt")
    txt_file_names = sorted([path.rsplit("/")[-1] for path in txt_files])
    assert txt_file_names == sorted(["file1.txt", "file3.txt"])

    txt_files2 = client.glob(dirpath, "*.txt")
    txt_file_names2 = sorted([path.rsplit("/")[-1] for path in txt_files2])
    assert txt_file_names2 == sorted(["file1.txt"])

    log_files = client.glob(dirpath, "**/*.log")
    log_file_names = sorted([path.rsplit("/")[-1] for path in log_files])
    assert log_file_names == sorted(["file2.log", "file4.log"])

    log_files2 = client.glob(dirpath, "*.log")
    log_file_names2 = sorted([path.rsplit("/")[-1] for path in log_files2])
    assert log_file_names2 == sorted(["file2.log"])

    files = client.glob(dirpath, "**")
    assert len(list(files)) >= 4  # At least the files we created


def test_s3client_walk(testdir):
    """Test walking objects using S3Client."""
    client = S3Client()
    dirpath = f"{testdir}/walktest"
    client.mkdir(dirpath, exist_ok=True, parents=True)

    # Create some objects
    blob_names = ["file1.txt", "subdir/file2.txt", "subdir/nested/file3.txt"]
    for name in blob_names:
        client.write_text(f"{dirpath}/{name}", "data", encoding="utf-8")

    all_items = []
    for root, dirs, files in client.walk(dirpath):
        all_items.append((root, dirs, files))

    all_roots = [item[0].split("/")[-1] for item in all_items]
    assert sorted(all_roots) == sorted(["walktest", "subdir", "nested"])

    all_dirs = [item[1] for item in all_items]
    assert all_dirs == [["subdir"], ["nested"], []]

    all_files = [item[2] for item in all_items]
    assert all_files == [["file1.txt"], ["file2.txt"], ["file3.txt"]]


def test_s3client_touch(testdir):
    """Test touching an object using S3Client."""
    client = S3Client()
    path = f"{testdir}/touched_blob.txt"

    # Touch new file
    client.touch(path, exist_ok=True)
    assert client.exists(path)
    content = client.read_bytes(path)
    assert content == b""

    # Touch existing non-empty file with exist_ok=True preserves bytes
    data = b"existing s3 content"
    client.write_bytes(path, data)
    client.touch(path, exist_ok=True)
    assert client.read_bytes(path) == data

    # Touch existing file with exist_ok=False raises and preserves bytes
    with pytest.raises(FileExistsError):
        client.touch(path, exist_ok=False)
    assert client.read_bytes(path) == data


def test_s3client_rename(testdir):
    """Test renaming an object using S3Client."""
    client = S3Client()
    source_path = f"{testdir}/source_blob.txt"
    target_path = f"{testdir}/target_blob.txt"
    data = b"Data to rename"
    client.write_bytes(source_path, data)

    # Rename object
    client.rename(source_path, target_path)

    # Verify source no longer exists
    assert not client.exists(source_path)

    # Verify target exists with correct content
    assert client.exists(target_path)
    content = client.read_bytes(target_path)
    assert content == data


def test_s3client_rename_succeeds_when_head_object_is_denied(testdir, monkeypatch):
    """Rename can proceed when HeadObject is denied but copy/delete are allowed."""
    client = S3Client()
    source = f"{testdir}/head-denied-source.txt"
    target = f"{testdir}/head-denied-target.txt"
    client.write_bytes(source, b"rename me")

    def deny_head_object(**kwargs):
        raise ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "denied"}}, "HeadObject"
        )

    monkeypatch.setattr(client._client, "head_object", deny_head_object)
    PanPath(source, client=client).rename(target)

    assert client.read_bytes(target) == b"rename me"


def test_s3client_rename_markerless_directory(testdir):
    """A prefix-only directory has no marker; rename must still move it."""
    client = S3Client()
    source = f"{testdir}/markerless"
    target = f"{testdir}/renamed"
    client.write_bytes(f"{source}/a.txt", b"data")

    source_path = PanPath(source)
    assert source_path.is_dir()
    assert not source_path.exists()  # prefix-only: no directory marker object

    source_path.rename(target)

    assert not source_path.is_dir()
    assert [item.name for item in PanPath(target).iterdir()] == ["a.txt"]
    assert PanPath(f"{target}/a.txt").read_bytes() == b"data"


def test_s3client_rename_missing_path_raises(testdir):
    """A genuinely missing rename source still raises FileNotFoundError."""
    with pytest.raises(FileNotFoundError):
        PanPath(f"{testdir}/missing").rename(f"{testdir}/renamed-missing")


def test_s3client_rmdir(testdir):
    """Test removing a directory using S3Client."""
    client = S3Client()
    path = f"{testdir}/blob_to_remove"
    client.mkdir(path, exist_ok=True, parents=True)

    client.write_text(f"{path}/file.txt", "data", encoding="utf-8")

    # S3Client doesn't check if directory is empty before removing
    with pytest.raises(OSError):
        client.rmdir(path)

    # So we need to delete files first
    client.delete(f"{path}/file.txt")

    # Verify it exists
    assert client.exists(path)

    # Remove the directory marker
    client.rmdir(path)

    # Verify it no longer exists
    assert not client.exists(path)

    with pytest.raises(FileNotFoundError):
        client.rmdir(path)


def test_s3client_rmtree(testdir):
    """Test removing a directory tree using S3Client."""
    client = S3Client()
    dirpath = f"{testdir}/tree_to_remove"
    client.mkdir(dirpath, exist_ok=True, parents=True)

    # Create some objects
    blob_names = ["file1.txt", "subdir/file2.txt", "subdir/nested/file3.txt"]
    for name in blob_names:
        client.write_text(f"{dirpath}/{name}", "data", encoding="utf-8")

    # Verify they exist
    for name in blob_names:
        assert client.exists(f"{dirpath}/{name}")

    # Remove the directory tree
    client.rmtree(dirpath)

    # Verify they no longer exist
    for name in blob_names:
        assert not client.exists(f"{dirpath}/{name}")


def test_s3client_rmtree_keeps_sibling_prefixes(testdir):
    """rmtree('.../data') must not delete '.../data-archive' or '.../database'."""
    client = S3Client()
    target = f"{testdir}/data"
    siblings = {f"{testdir}/data-archive": b"archive", f"{testdir}/database": b"db"}
    client.write_bytes(f"{target}/keep.txt", b"target")
    for path, data in siblings.items():
        client.write_bytes(f"{path}/keep.txt", data)

    client.rmtree(target)

    # The requested tree is gone...
    assert not client.exists(f"{target}/keep.txt")
    assert not client.is_dir(target)
    # ...and its string-prefix siblings still hold their objects.
    for path, data in siblings.items():
        assert client.read_bytes(f"{path}/keep.txt") == data


def test_s3client_copy(testdir):
    """Test copying an object using S3Client."""
    client = S3Client()
    source_path = f"{testdir}/source_copy.txt"
    target_path = f"{testdir}/target_copy.txt"
    data = b"Data to copy"
    client.write_bytes(source_path, data)

    with pytest.raises(FileNotFoundError):
        client.copy(f"{testdir}/nonexistent.txt", target_path)

    with pytest.raises(IsADirectoryError):
        client.copy(testdir, target_path)

    # Copy object
    client.copy(source_path, target_path)

    # Verify both exist with same content
    assert client.exists(source_path)
    assert client.exists(target_path)
    content = client.read_bytes(target_path)
    assert content == data

    # symlink test
    symlink_path = f"{testdir}/symlink_to_source.txt"
    client.symlink_to(symlink_path, source_path)
    client.copy(symlink_path, f"{testdir}/copy_of_symlink.txt", follow_symlinks=True)
    assert client.exists(f"{testdir}/copy_of_symlink.txt")
    content = client.read_bytes(f"{testdir}/copy_of_symlink.txt")
    assert content == data


def test_s3client_copytree(testdir):
    """Test copying a directory tree using S3Client."""
    client = S3Client()
    source_dir = f"{testdir}/source_tree"
    target_dir = f"{testdir}/target_tree"
    client.mkdir(source_dir, exist_ok=True, parents=True)

    # Create some objects
    blob_names = ["file1.txt", "subdir/file2.txt", "subdir/nested/file3.txt"]
    for name in blob_names:
        client.write_text(f"{source_dir}/{name}", "data", encoding="utf-8")

    with pytest.raises(NotADirectoryError):
        client.copytree(f"{source_dir}/file1.txt", target_dir)

    with pytest.raises(FileNotFoundError):
        client.copytree(f"{source_dir}/nonexistent", target_dir)

    # Copy the directory tree
    client.copytree(source_dir, target_dir)

    # Verify objects exist in target
    for name in blob_names:
        assert client.exists(f"{target_dir}/{name}")
        content = client.read_text(f"{target_dir}/{name}", encoding="utf-8")
        assert content == "data"

    # symlink test
    symlink_dir = f"{testdir}/symlink_tree"
    client.symlink_to(symlink_dir, source_dir)
    client.copytree(symlink_dir, f"{testdir}/copied_from_symlink_tree", follow_symlinks=True)
    for name in blob_names:
        assert client.exists(f"{testdir}/copied_from_symlink_tree/{name}")
        content = client.read_text(f"{testdir}/copied_from_symlink_tree/{name}", encoding="utf-8")
        assert content == "data"


def test_s3client_write_bytes(testdir):
    """Test writing bytes to an object using S3Client."""
    client = S3Client()
    data = b"Test data"
    path = f"{testdir}/uploaded_blob.txt"
    client.write_bytes(path, data)

    # Verify by reading back
    content = client.read_bytes(path)
    assert content == data


def test_s3client_write_text(testdir):
    """Test writing text to an object using S3Client."""
    client = S3Client()
    data = "Hello, PanPath!"
    path = f"{testdir}/uploaded_text_blob.txt"
    client.write_text(path, data, encoding="utf-8")

    # Verify by reading back
    content = client.read_text(path, encoding="utf-8")
    assert content == data


def test_s3client_delete(testdir):
    """Test deleting an object using S3Client."""
    client = S3Client()
    data = b"Data to delete"
    path = f"{testdir}/blob_to_delete.txt"
    client.write_bytes(path, data)

    with pytest.raises(IsADirectoryError):
        client.delete(testdir)

    # Verify it exists
    assert client.exists(path)

    # Delete the object
    client.delete(path)

    # Verify it no longer exists
    assert not client.exists(path)

    with pytest.raises(FileNotFoundError):
        client.delete(path)


def test_s3client_list_dir(testdir):
    """Test listing objects in a 'directory' using S3Client."""
    client = S3Client()
    dirpath = f"{testdir}/listdir"
    client.mkdir(dirpath, exist_ok=True, parents=True)

    # Create some objects
    blob_names = ["file1.txt", "file2.txt", "subdir/file3.txt"]
    for name in blob_names:
        client.write_text(f"{dirpath}/{name}", "data", encoding="utf-8")

    assert client.is_dir(f"{dirpath}/subdir")

    # List directory
    items = list(client.list_dir(dirpath))
    item_names = sorted([item.rstrip("/").split("/")[-1] for item in items])
    expected_names = sorted(["file1.txt", "file2.txt", "subdir"])
    assert item_names == expected_names


def test_s3client_is_dir_file(testdir):
    """Test is_dir method of S3Client."""
    client = S3Client()
    assert client.is_dir(f"s3://{S3_BUCKET}")  # existing bucket
    assert not client.is_file(f"s3://{S3_BUCKET}")
    assert client.is_dir(testdir)
    assert not client.is_file(testdir)
    assert not client.is_dir(f"{testdir}/nonexistent")

    file_path = f"{testdir}/somefile.txt"
    client.write_text(file_path, "data", encoding="utf-8")
    assert not client.is_dir(file_path)
    assert client.is_file(file_path)

    assert not client.is_file(f"{testdir}/nonexistent")
    assert not client.is_dir(f"{testdir}/nonexistent")


def test_s3client_stat(testdir):
    """Test stat method of S3Client."""
    client = S3Client()
    file_path = f"{testdir}/statfile.txt"
    data = b"Stat data"
    client.write_bytes(file_path, data)

    stat_result = client.stat(file_path)
    assert stat_result.st_size == len(data)
    assert stat_result.st_mtime is not None
    assert stat_result.st_dev == "s3://"

    with pytest.raises(FileNotFoundError):
        client.stat(f"{testdir}/nonexistent.txt")


def test_s3client_open_mode_error(testdir):
    """Test opening an object with invalid mode using S3Client."""
    client = S3Client()
    file_path = f"{testdir}/openmodeerror.txt"

    with pytest.raises(ValueError):
        client.open(file_path, mode="invalidmode")


def test_s3client_open_write(testdir):
    """Test opening an object for writing using S3Client."""
    client = S3Client()
    file_path = f"{testdir}/openwrite.txt"

    with client.open(file_path, mode="wb") as f:
        f.write(b"Open write data")

    assert client.read_bytes(file_path) == b"Open write data"

    # chunked write
    with client.open(file_path, mode="wb") as f:
        f.write(b"Open ")
        f.write(b"write ")
        f.write(b"data")

    assert client.read_bytes(file_path) == b"Open write data"

    # Test text mode write
    with client.open(file_path, mode="w", encoding="utf-8") as f:
        f.write("Text data")

    assert client.read_bytes(file_path) == b"Text data"


def test_s3client_open_append(testdir):
    """Test opening an object for appending using S3Client."""
    client = S3Client()
    file_path = f"{testdir}/openappend.txt"

    client.write_bytes(file_path, b"Existing ")

    # S3SyncFileHandle now supports true appending
    with client.open(file_path, mode="ab") as f:
        f.write(b"Append")

    # Should append to existing content
    assert client.read_bytes(file_path) == b"Existing Append"

    # chunked write
    with client.open(file_path, mode="a") as f:
        f.write("Append2 ")
        f.write("Append3")

    assert client.read_bytes(file_path) == b"Existing AppendAppend2 Append3"

    # New file with append mode
    with client.open(f"{testdir}/nonexistent.txt", mode="a") as f:
        f.write("New data")

    assert client.read_bytes(f"{testdir}/nonexistent.txt") == b"New data"


def test_s3client_open_read(testdir):
    """Test opening an object for reading using S3Client."""
    client = S3Client()
    file_path = f"{testdir}/openread.txt"
    data = b"Open read data"
    client.write_bytes(file_path, data)

    with client.open(file_path, mode="rb") as f:
        content = f.read()
        assert content == data

    # Test text mode read
    with client.open(file_path, mode="r", encoding="utf-8") as f:
        content = f.read()
        assert content == data.decode("utf-8")

    # Test reading non-existent file
    with pytest.raises(FileNotFoundError):
        with client.open(f"{testdir}/nonexistent.txt", mode="rb") as f:
            pass


def _spy_s3_client(raw_client):
    """Wrap boto3 S3 client methods to record call counts while forwarding to moto."""
    from contextlib import ExitStack
    from unittest.mock import patch

    ops = (
        "put_object",
        "get_object",
        "head_object",
        "create_multipart_upload",
        "upload_part",
        "upload_part_copy",
        "complete_multipart_upload",
        "abort_multipart_upload",
    )
    stack = ExitStack()
    mocks = {}
    for op in ops:
        mocks[op] = stack.enter_context(patch.object(raw_client, op, wraps=getattr(raw_client, op)))
    return stack, mocks


def test_s3client_multipart_small_write_single_put(testdir):
    """Writes < 5 MiB across multiple flushes stage in RAM and call put_object once."""
    import time

    client = S3Client()
    file_path = f"{testdir}/small_stream.bin"
    one_mib = 1024 * 1024
    chunks = [bytes([i]) * one_mib for i in range(3)]

    stack, mocks = _spy_s3_client(client._client)
    t0 = time.monotonic()
    with stack:
        # Default upload_interval=1.0 must NOT sleep on RAM staging flushes
        with client.open(file_path, mode="wb", chunk_size=one_mib) as f:
            for chunk in chunks:
                f.write(chunk)
    elapsed = time.monotonic() - t0

    assert elapsed < 1.5
    assert mocks["put_object"].call_count == 1
    assert mocks["get_object"].call_count == 0
    assert mocks["head_object"].call_count == 0
    assert mocks["create_multipart_upload"].call_count == 0
    assert mocks["upload_part"].call_count == 0
    assert mocks["complete_multipart_upload"].call_count == 0
    assert client.read_bytes(file_path) == b"".join(chunks)


def test_s3client_multipart_large_stream_and_exact_multiple(testdir):
    """Writes >= 5 MiB stream via multipart upload with O(N / 5 MiB) RPCs and 0 get_object."""
    client = S3Client()
    one_mib = 1024 * 1024

    # 12 MiB with 1 MiB chunks -> 3 parts (5 + 5 + 2 MiB)
    file_path = f"{testdir}/large_12m.bin"
    chunks = [bytes([i + 1]) * one_mib for i in range(12)]
    stack, mocks = _spy_s3_client(client._client)
    with stack:
        with client.open(file_path, mode="wb", chunk_size=one_mib, upload_interval=0) as f:
            for chunk in chunks:
                f.write(chunk)

    assert mocks["put_object"].call_count == 0
    assert mocks["get_object"].call_count == 0
    assert mocks["create_multipart_upload"].call_count == 1
    assert mocks["upload_part"].call_count == 3
    assert mocks["complete_multipart_upload"].call_count == 1
    assert client.read_bytes(file_path) == b"".join(chunks)

    # Exact 10 MiB multiple of 5 MiB -> 2 parts, no empty trailing upload_part
    exact_path = f"{testdir}/exact_10m.bin"
    exact_chunks = [bytes([i + 20]) * one_mib for i in range(10)]
    stack, mocks = _spy_s3_client(client._client)
    with stack:
        with client.open(exact_path, mode="wb", chunk_size=one_mib, upload_interval=0) as f:
            for chunk in exact_chunks:
                f.write(chunk)

    assert mocks["put_object"].call_count == 0
    assert mocks["get_object"].call_count == 0
    assert mocks["create_multipart_upload"].call_count == 1
    assert mocks["upload_part"].call_count == 2
    assert mocks["complete_multipart_upload"].call_count == 1
    assert client.read_bytes(exact_path) == b"".join(exact_chunks)


def test_s3client_multipart_text_utf8_across_boundary(testdir):
    """Text mode 'w' and 'a' preserve multi-byte UTF-8 characters spanning the 5 MiB boundary."""
    client = S3Client()
    file_path = f"{testdir}/utf8_boundary.txt"
    five_mib = 5 * 1024 * 1024

    # Place a 4-byte emoji right across byte 5_242_880 (5 MiB)
    prefix = "a" * (five_mib - 2)
    boundary = "😀é中"
    suffix = "z" * 1024
    initial_text = prefix + boundary + suffix

    with client.open(file_path, mode="w", encoding="utf-8", chunk_size=1, upload_interval=0) as f:
        f.write(prefix)
        f.write(boundary)
        f.write(suffix)

    assert client.read_text(file_path, encoding="utf-8") == initial_text

    # Append more UTF-8 text server-side (>= 5 MiB existing object)
    appended = "\n日本語🚀end"
    with client.open(file_path, mode="a", encoding="utf-8", upload_interval=0) as f:
        f.write(appended)

    assert client.read_text(file_path, encoding="utf-8") == initial_text + appended


def test_s3client_empty_files_and_empty_flush(testdir):
    """Verify empty file creation, empty append no-op, empty flush before write, and idempotency."""
    client = S3Client()

    # Empty 'wb' (no writes)
    empty_wb = f"{testdir}/empty_wb.bin"
    stack, mocks = _spy_s3_client(client._client)
    with stack:
        with client.open(empty_wb, mode="wb"):
            pass
    assert mocks["put_object"].call_count == 1
    assert mocks["create_multipart_upload"].call_count == 0
    assert client.read_bytes(empty_wb) == b""

    # Empty 'wb' with explicit flush() only
    empty_wb_flush = f"{testdir}/empty_wb_flush.bin"
    stack, mocks = _spy_s3_client(client._client)
    with stack:
        with client.open(empty_wb_flush, mode="wb") as f:
            f.flush()
    assert mocks["put_object"].call_count == 1
    assert client.read_bytes(empty_wb_flush) == b""

    # Empty 'ab' on nonexistent -> creates empty object
    empty_ab_new = f"{testdir}/empty_ab_new.bin"
    with client.open(empty_ab_new, mode="ab"):
        pass
    assert client.read_bytes(empty_ab_new) == b""

    # Empty 'ab' on existing -> does not rewrite or download
    existing = f"{testdir}/existing_keep.bin"
    client.write_bytes(existing, b"original")
    stack, mocks = _spy_s3_client(client._client)
    with stack:
        with client.open(existing, mode="ab"):
            pass
    assert mocks["get_object"].call_count == 0
    assert mocks["put_object"].call_count == 0
    assert client.read_bytes(existing) == b"original"

    # Text 'a' writing only empty string on existing -> does not rewrite or download
    stack, mocks = _spy_s3_client(client._client)
    with stack:
        with client.open(existing, mode="a") as f:
            f.write("")
    assert mocks["get_object"].call_count == 0
    assert mocks["put_object"].call_count == 0
    assert client.read_bytes(existing) == b"original"

    # Empty flush() followed by write() in 'ab' preserves existing object
    with client.open(existing, mode="ab") as f:
        f.flush()
        f.write(b"")
        f.write(b"_tail")
    assert client.read_bytes(existing) == b"original_tail"

    # Read handle flush is no-op; closed handle flush raises; double close is idempotent
    with client.open(existing, mode="rb") as f:
        f.flush()
        f.close()
        f.close()
        with pytest.raises(ValueError):
            f.flush()


def test_s3client_append_small_upgrade_and_server_side_copy(testdir):
    """Test append for 0-byte, < 5 MiB (+small / +6 MiB upgrade), and >= 5 MiB server-side copy."""
    client = S3Client()
    one_mib = 1024 * 1024

    # 1. Existing 0-byte object -> 0 get_object
    zero_path = f"{testdir}/append_zero.bin"
    client.write_bytes(zero_path, b"")
    stack, mocks = _spy_s3_client(client._client)
    with stack:
        with client.open(zero_path, mode="ab", upload_interval=0) as f:
            f.write(b"abc")
    assert mocks["get_object"].call_count == 0
    assert mocks["put_object"].call_count == 1
    assert client.read_bytes(zero_path) == b"abc"

    # 2. Existing < 5 MiB + small tail -> 1 get_object, 1 put_object, 0 multipart
    small_path = f"{testdir}/append_small.bin"
    client.write_bytes(small_path, b"head-")
    stack, mocks = _spy_s3_client(client._client)
    with stack:
        with client.open(small_path, mode="ab", upload_interval=0) as f:
            f.write(b"tail")
    assert mocks["get_object"].call_count == 1
    assert mocks["put_object"].call_count == 1
    assert mocks["create_multipart_upload"].call_count == 0
    assert client.read_bytes(small_path) == b"head-tail"

    # 3. Existing < 5 MiB + 6 MiB append -> 1 get_object, upgrades cleanly to multipart
    upgrade_path = f"{testdir}/append_upgrade.bin"
    seed = b"SEED" * 256
    client.write_bytes(upgrade_path, seed)
    appended = b"X" * (6 * one_mib)
    stack, mocks = _spy_s3_client(client._client)
    with stack:
        with client.open(upgrade_path, mode="ab", chunk_size=one_mib, upload_interval=0) as f:
            for i in range(6):
                f.write(appended[i * one_mib : (i + 1) * one_mib])
    assert mocks["get_object"].call_count == 1
    assert mocks["put_object"].call_count == 0
    assert mocks["create_multipart_upload"].call_count == 1
    assert mocks["complete_multipart_upload"].call_count == 1
    assert client.read_bytes(upgrade_path) == seed + appended

    # 4. Existing >= 5 MiB + 4-byte tail -> 0 get_object, server-side upload_part_copy!
    large_path = f"{testdir}/append_large.bin"
    existing_large = b"L" * (5 * one_mib + 123)
    client.write_bytes(large_path, existing_large)
    stack, mocks = _spy_s3_client(client._client)
    with stack:
        with client.open(large_path, mode="ab", upload_interval=0) as f:
            f.write(b"tail")
    assert mocks["get_object"].call_count == 0
    assert mocks["put_object"].call_count == 0
    assert mocks["upload_part_copy"].call_count == 1
    assert mocks["upload_part"].call_count == 1
    assert mocks["complete_multipart_upload"].call_count == 1
    assert client.read_bytes(large_path) == existing_large + b"tail"


def test_s3client_multipart_abort_on_errors_and_context_exception(testdir):
    """Multipart uploads are aborted on user exceptions and S3 API errors."""
    from unittest.mock import patch

    client = S3Client()
    one_mib = 1024 * 1024

    def _active_uploads_for(path: str):
        bucket, key = S3Client._parse_path(path)
        uploads = client._client.list_multipart_uploads(Bucket=bucket).get("Uploads", [])
        return [u for u in uploads if u["Key"] == key]

    # 1. User exception inside `with` after multipart upload started
    ctx_err_path = f"{testdir}/abort_ctx.bin"
    stack, mocks = _spy_s3_client(client._client)
    with stack:
        with pytest.raises(RuntimeError, match="user boom"):
            with client.open(ctx_err_path, mode="wb", chunk_size=one_mib, upload_interval=0) as f:
                f.write(b"A" * (6 * one_mib))
                raise RuntimeError("user boom")
    assert mocks["abort_multipart_upload"].call_count == 1
    assert mocks["complete_multipart_upload"].call_count == 0
    assert _active_uploads_for(ctx_err_path) == []
    assert not client.exists(ctx_err_path)

    # 2. Error during upload_part
    part_err_path = f"{testdir}/abort_part.bin"
    with patch.object(client._client, "upload_part", side_effect=RuntimeError("part fail")):
        with patch.object(
            client._client,
            "abort_multipart_upload",
            wraps=client._client.abort_multipart_upload,
        ) as abort_spy:
            with pytest.raises(RuntimeError, match="part fail"):
                with client.open(
                    part_err_path, mode="wb", chunk_size=one_mib, upload_interval=0
                ) as f:
                    f.write(b"B" * (6 * one_mib))
            assert abort_spy.call_count == 1
    assert _active_uploads_for(part_err_path) == []

    # 3. Error during complete_multipart_upload
    complete_err_path = f"{testdir}/abort_complete.bin"
    with patch.object(
        client._client, "complete_multipart_upload", side_effect=RuntimeError("complete fail")
    ):
        with patch.object(
            client._client,
            "abort_multipart_upload",
            wraps=client._client.abort_multipart_upload,
        ) as abort_spy:
            with pytest.raises(RuntimeError, match="complete fail"):
                with client.open(
                    complete_err_path, mode="wb", chunk_size=one_mib, upload_interval=0
                ) as f:
                    f.write(b"C" * (6 * one_mib))
            assert abort_spy.call_count == 1
    assert _active_uploads_for(complete_err_path) == []

    # 4. Error during upload_part_copy in >= 5 MiB append (and abort error suppressed)
    copy_err_path = f"{testdir}/abort_copy.bin"
    original = b"O" * (5 * one_mib)
    client.write_bytes(copy_err_path, original)
    with patch.object(client._client, "upload_part_copy", side_effect=RuntimeError("copy fail")):
        with patch.object(
            client._client, "abort_multipart_upload", side_effect=RuntimeError("abort fail")
        ) as abort_mock:
            with pytest.raises(RuntimeError, match="copy fail"):
                with client.open(copy_err_path, mode="ab", upload_interval=0) as f:
                    f.write(b"tail")
            assert abort_mock.call_count == 1
    assert client.read_bytes(copy_err_path) == original


def test_s3client_multipart_rate_limit_and_warning_threshold(testdir):
    """upload_interval sleeps and upload_warning_threshold apply per actual S3 upload."""
    from unittest.mock import patch

    client = S3Client()
    file_path = f"{testdir}/rate_limit.bin"
    one_mib = 1024 * 1024

    with patch("panpath.s3_client.time.sleep") as mock_sleep:
        with pytest.warns(ResourceWarning, match="flushed 2 times"):
            with client.open(
                file_path,
                mode="wb",
                chunk_size=one_mib,
                upload_interval=0.5,
                upload_warning_threshold=2,
            ) as f:
                # Two writes: Part 1 (5 MiB) + final Part 2 (1 MiB) = 2 actual uploads
                f.write(b"R" * (5 * one_mib))
                f.write(b"R" * one_mib)
        assert mock_sleep.call_count == 1
    assert client.read_bytes(file_path) == b"R" * (6 * one_mib)
