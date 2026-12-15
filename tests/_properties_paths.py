"""Property tests for cloud path, scheme, walk, glob and rename fix families."""

import asyncio
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from hypothesis import given, strategies as st

from panpath import LocalPath, PanPath, registry
from panpath.azure_client import AzureBlobClient
from panpath.cloud import CloudPath
from panpath.gs_client import GSClient
from panpath.s3_client import S3Client

from ._properties_fakes import (
    _GSClient,
    _GSStorage,
    _GSSyncStorage,
    _MemClient,
    _MemPath,
    _SETTINGS,
    _collect,
    _key_part,
    _name,
)


@_SETTINGS
@given(d=_name, s=_name, t=_name, f=_name, g=_name)
def test_gs_walk_yields_no_empty_names(d, s, t, f, g):
    """Rule: GCS walk includes every subdirectory once and never reports an
    empty filename, even when directory-marker objects are present.

    Guards fe2ef0d (filter empty walk filenames) and a2e54e5 (GS sync walk
    subdirectories).
    """
    root_dir = f"d_{d}"
    sub = f"s_{s}"
    sub2 = f"t_{t}"
    file1 = f"f_{f}"
    file2 = f"g_{g}"
    names = [
        f"{root_dir}/",
        f"{root_dir}/{file1}",
        f"{root_dir}/{sub}/",
        f"{root_dir}/{sub}/{file2}",
        f"{root_dir}/{sub}/{sub2}/",
    ]
    client = object.__new__(GSClient)
    client._client = _GSSyncStorage(names)
    root_uri = f"gs://bucket/{root_dir}"
    rows = {path: (dirs, files) for path, dirs, files in client.walk(root_uri)}
    expected = {
        root_uri: ([sub], [file1]),
        f"{root_uri}/{sub}": ([sub2], [file2]),
        f"{root_uri}/{sub}/{sub2}": ([], []),
    }
    assert rows == expected
    assert all(name for dirs, files in rows.values() for name in dirs + files)


@_SETTINGS
@given(dir_part=_key_part, file_prefix=_name)
def test_gcs_async_glob_keeps_directory_prefix(dir_part, file_prefix):
    """Rule: non-recursive async GCS glob matches only blobs under the given
    directory, never matching the directory prefix without its slash.

    Guards 4509232 (use blob_prefix in fnmatch condition).
    """
    root_dir = f"d_{dir_part}"
    f1 = f"{file_prefix}_a.txt"
    f2 = f"{file_prefix}_b.txt"
    other = f"{file_prefix}_c.log"
    storage = _GSStorage()
    storage.put(f"{root_dir}/{f1}")
    storage.put(f"{root_dir}/{f2}")
    storage.put(f"{root_dir}/{other}")
    storage.put(f"{root_dir}/sub/{f1}")
    storage.put(f"other/{f1}")
    client = _GSClient(storage)
    pattern = f"{file_prefix}*.txt"
    expected = [
        f"gs://bucket/{root_dir}/{f1}",
        f"gs://bucket/{root_dir}/{f2}",
    ]
    root_uri = f"gs://bucket/{root_dir}"
    for base in (root_uri, root_uri + "/"):
        got = asyncio.run(_collect(client.glob(base, pattern)))
        assert sorted(got) == sorted(expected)


@_SETTINGS
@given(
    scheme=st.sampled_from(["gs", "s3", "az", "azure"]),
    bucket=_key_part,
    key_parts=st.lists(_key_part, min_size=2, max_size=4),
)
def test_cloud_path_algebra_preserves_clients(scheme, bucket, key_parts):
    """Rule: cloud path joins, parents and with_* preserve class and bound sync
    and async clients; joins never escape the bucket; relative_to matches
    pathlib on key parts and raises ValueError/TypeError on bad operands.

    Guards 349a7d6 (fast CloudPath joins/parts and client preservation).
    """
    key_parts = list(key_parts)
    key_parts[-1] = key_parts[-1] + ".txt"
    uri = f"{scheme}://{bucket}/" + "/".join(key_parts)
    cls = type(PanPath(f"{scheme}://{bucket}/x"))
    sync_sentinel = object()
    async_sentinel = object()
    path = cls(uri, client=sync_sentinel, async_client=async_sentinel)

    assert PanPath(path) is path
    joined_extra = PanPath(path, "extra")
    assert type(joined_extra) is cls
    assert str(joined_extra) == uri + "/extra"
    assert joined_extra._client is sync_sentinel
    assert joined_extra._async_client is async_sentinel

    derived = [
        path.parent,
        *path.parents,
        path / "/abs",
        path.joinpath("x", "/y/z"),
        path.with_name("other.md"),
        path.with_suffix(".csv"),
        path.with_stem("renamed"),
    ]
    for result in derived:
        assert type(result) is cls
        assert result._client is sync_sentinel
        assert result._async_client is async_sentinel
    assert (path / "/abs").parts[:2] == path.parts[:2]
    assert (path / "/abs").parts[-1] == "abs"
    assert path.joinpath("x", "/y/z").parts == path.parts + ("x", "y", "z")

    root = cls(f"{scheme}://{bucket}")
    assert root.parent is root
    assert root.parents == ()

    for cut in (0, len(key_parts) // 2, len(key_parts)):
        base_uri = f"{scheme}://{bucket}"
        if cut:
            base_uri += "/" + "/".join(key_parts[:cut])
        relative = path.relative_to(cls(base_uri))
        expected = Path(*key_parts[cut:]) if key_parts[cut:] else Path(".")
        assert isinstance(relative, Path)
        assert relative == expected

    with pytest.raises(ValueError):
        path.relative_to(cls(f"{scheme}://otherbucket/x"))
    other_cls = type(PanPath("gs://other/x" if scheme != "gs" else "s3://other/x"))
    with pytest.raises(TypeError):
        path.relative_to(other_cls(f"{scheme}://{bucket}/x"))


@_SETTINGS
@given(
    scheme=st.sampled_from(["gs", "s3", "az", "azure"]),
    mask=st.integers(min_value=0, max_value=31),
    bucket=_key_part,
    key_parts=st.lists(_key_part, min_size=1, max_size=3),
)
def test_scheme_normalization_and_cross_storage(scheme, mask, bucket, key_parts):
    """Rule: URI schemes normalize to lower case in the PanPath factory and in
    client path parsing, and cross-storage detection agrees with path class
    identity across mixed-case and alias spellings.

    Guards 349a7d6 (scheme normalization and case-insensitive client parsing).
    """
    raw_scheme = "".join(
        char.upper() if (mask >> index) & 1 else char
        for index, char in enumerate(scheme)
    )
    key = "/".join(key_parts)
    raw_uri = f"{raw_scheme}://{bucket}/{key}"
    lower_uri = f"{scheme}://{bucket}/{key}"
    path = PanPath(raw_uri)
    lower = PanPath(lower_uri)
    assert type(path) is type(lower)
    assert str(path) == lower_uri
    assert path == lower
    assert path.parts[0] == lower.parts[0]

    client_cls = {
        "gs": GSClient,
        "s3": S3Client,
        "az": AzureBlobClient,
        "azure": AzureBlobClient,
    }[scheme]
    assert client_cls._parse_path(raw_uri) == (bucket, key)
    assert client_cls._parse_path(lower_uri) == (bucket, key)

    extra = PanPath(raw_uri, "extra")
    assert str(extra) == f"{lower_uri}/extra"

    other = PanPath("s3://other/x")
    assert CloudPath._is_cross_storage_op(raw_uri, "s3://other/x") is (
        type(path) is not type(other)
    )
    assert CloudPath._is_cross_storage_op(raw_uri, "/local/x") is True


@_SETTINGS
@given(
    files=st.lists(
        st.tuples(_name, st.binary(min_size=1, max_size=20)),
        min_size=1,
        max_size=3,
        unique_by=lambda item: item[0],
    ),
    subdir=_name,
    nested_file=_name,
    nested_data=st.binary(min_size=1, max_size=20),
)
def test_rename_cross_storage_directory_copies_subtree(
    files, subdir, nested_file, nested_data
):
    """Rule: renaming a cloud directory to another storage moves its whole
    subtree, removes the source tree, and returns the destination path.

    Guards 35c8018 (sync cross-storage rename for directories).
    """
    mem = _MemClient()
    source_uri = "mem://bucket/src"
    dir_name = f"dir_{subdir}"
    nested_name = f"nest_{nested_file}"
    mem.dirs.update({("bucket", "src"), ("bucket", f"src/{dir_name}")})
    expected = {}
    for name, data in files:
        rel = f"file_{name}"
        mem.files[("bucket", f"src/{rel}")] = data
        expected[rel] = data
    nested_rel = f"{dir_name}/{nested_name}"
    mem.files[("bucket", f"src/{nested_rel}")] = nested_data
    expected[nested_rel] = nested_data

    _MemPath._default_client = mem
    try:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            registry._REGISTRY, {"mem": _MemPath}
        ):
            target = LocalPath(str(Path(tmp) / "dst"))
            source = _MemPath(source_uri, client=mem)
            result = source.rename(target)
            assert Path(str(result)) == Path(str(target))
            for rel, data in expected.items():
                assert (Path(tmp) / "dst" / rel).read_bytes() == data
            assert not any(key.startswith("src/") for _, key in mem.files)
            assert not source.exists()
    finally:
        _MemPath._default_client = None
