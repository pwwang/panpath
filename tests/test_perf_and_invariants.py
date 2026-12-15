"""Unit tests for pure-Python fast paths and path invariants."""

from pathlib import Path, PurePosixPath
from typing import Any

import pytest

from panpath import AzurePath, GSPath, S3Path
from panpath._path_probe import classify_listed_names
from panpath.azure_client import AzureBlobClient
from panpath.gs_client import GSClient
from panpath.s3_client import S3Client


class TestCloudPathRelativeTo:
    """1.1: CloudPath.relative_to tuple fast path and error contract."""

    def test_relative_to_descendant(self):
        p = GSPath("gs://bucket/a/b/c")
        rel = p.relative_to(GSPath("gs://bucket/a"))
        assert isinstance(rel, Path)
        assert type(rel) is type(Path("b/c"))
        assert rel == Path("b/c")

    def test_relative_to_equal_paths(self):
        p = GSPath("gs://bucket/a/b")
        rel = p.relative_to(GSPath("gs://bucket/a/b"))
        assert isinstance(rel, Path)
        assert type(rel) is type(Path("."))
        assert rel == Path(".")

        root = GSPath("gs://bucket")
        assert root.relative_to(GSPath("gs://bucket")) == Path(".")

    def test_relative_to_bucket_root(self):
        p = S3Path("s3://bucket/dir/file.txt")
        assert p.relative_to(S3Path("s3://bucket")) == Path("dir/file.txt")

    def test_relative_to_deeper_other_raises(self):
        p = GSPath("gs://bucket/a")
        with pytest.raises(ValueError, match="is not relative to"):
            p.relative_to(GSPath("gs://bucket/a/b"))

    def test_relative_to_non_prefix_sibling_raises(self):
        p = GSPath("gs://bucket/dir1/file.txt")
        with pytest.raises(ValueError, match="is not relative to"):
            p.relative_to(GSPath("gs://bucket/dir2"))

    def test_relative_to_different_bucket_raises(self):
        p = GSPath("gs://bucket1/a")
        with pytest.raises(ValueError, match="is not relative to"):
            p.relative_to(GSPath("gs://bucket2/a"))

    def test_relative_to_wrong_type_raises(self):
        p = GSPath("gs://bucket/a/b")
        with pytest.raises(TypeError, match="different type"):
            p.relative_to(Path("/local/a"))
        with pytest.raises(TypeError, match="different type"):
            p.relative_to("gs://bucket/a")
        with pytest.raises(TypeError, match="different type"):
            p.relative_to(S3Path("s3://bucket/a"))


class TestCloudPathJoinsAndRoots:
    """1.2, 1.3, 1.4: Fast joins, leading slash stripping, and bucket-root bounds."""

    def test_truediv_and_joinpath_variants(self):
        base = GSPath("gs://b/a")

        assert base / "c" == GSPath("gs://b/a/c")
        assert hash(base / "c") == hash(GSPath("gs://b/a/c"))
        assert str(base / "c") == "gs://b/a/c"

        assert base / "c/d" == GSPath("gs://b/a/c/d")
        assert base / PurePosixPath("c/d") == GSPath("gs://b/a/c/d")
        assert base / "" == base
        assert base / "." == base
        assert base / "./c" == GSPath("gs://b/a/c")

        assert base.joinpath() == base
        assert base.joinpath("", ".") == base
        assert base.joinpath("x", PurePosixPath("y/z")) == GSPath("gs://b/a/x/y/z")

    def test_truediv_and_joinpath_reject_non_pathlike(self):
        base = GSPath("gs://b/a")
        with pytest.raises(TypeError):
            _ = base / 123
        with pytest.raises(TypeError):
            _ = base / b"bytes"
        with pytest.raises(TypeError):
            base.joinpath(123)
        with pytest.raises(TypeError):
            base.joinpath(b"bytes")

    def test_leading_slash_stripped_on_join(self):
        base = GSPath("gs://b/a")
        assert str(base / "/abs") == "gs://b/a/abs"
        assert str(base / "///abs/sub") == "gs://b/a/abs/sub"
        assert str(base / "/") == "gs://b/a"
        assert str(base / PurePosixPath("/abs")) == "gs://b/a/abs"
        assert str(base / Path("/abs/sub")) == "gs://b/a/abs/sub"

        assert str(base.joinpath("/x", "/y")) == "gs://b/a/x/y"
        assert str(base.joinpath(PurePosixPath("/x"), Path("/y/z"))) == "gs://b/a/x/y/z"

    def test_parent_and_parents_stop_at_bucket_root(self):
        root = GSPath("gs://b")
        assert root.parent is root
        assert str(root.parent) == "gs://b"
        assert root.parents == ()

        deep = S3Path("s3://bucket/a/b/c/d")
        assert isinstance(deep.parents, tuple)
        assert deep.parents == (
            S3Path("s3://bucket/a/b/c"),
            S3Path("s3://bucket/a/b"),
            S3Path("s3://bucket/a"),
            S3Path("s3://bucket"),
        )
        assert deep.parent == S3Path("s3://bucket/a/b/c")
        assert S3Path("s3://bucket/a").parent == S3Path("s3://bucket")
        assert S3Path("s3://bucket/a").parents == (S3Path("s3://bucket"),)

    def test_joined_and_parent_paths_support_with_methods(self):
        # Exercises pathlib's internal _parts representation across Python 3.9-3.14.
        joined = GSPath("gs://b/dir") / "old.txt"
        assert str(joined.with_name("new.md")) == "gs://b/dir/new.md"
        assert str(joined.with_suffix(".csv")) == "gs://b/dir/old.csv"
        assert str(joined.with_stem("renamed")) == "gs://b/dir/renamed.txt"

        parent = GSPath("gs://b/dir/sub/file.txt").parent
        assert str(parent.with_name("other")) == "gs://b/dir/other"


class TestClientPreservation:
    """1.7: Bound sync and async clients survive all pathlib-derived operations."""

    @pytest.mark.parametrize(
        "cls,uri",
        [
            (GSPath, "gs://bucket/a/b/file.txt"),
            (S3Path, "s3://bucket/a/b/file.txt"),
            (AzurePath, "az://container/a/b/file.txt"),
        ],
    )
    def test_clients_preserved_across_operations(self, cls, uri):
        sync_sentinel: Any = object()
        async_sentinel: Any = object()
        p = cls(uri, client=sync_sentinel, async_client=async_sentinel)

        derived = [
            p.parent,
            *p.parents,
            p / "child",
            p / "/abs",
            p.joinpath("x", "/y"),
            p.absolute(),
            p.with_name("other.md"),
            p.with_suffix(".csv"),
            p.with_stem("renamed"),
        ]
        for result in derived:
            assert isinstance(result, cls)
            assert result._client is sync_sentinel
            assert result._async_client is async_sentinel

    def test_with_methods_keep_pathlib_validation(self):
        p = GSPath("gs://bucket/dir/file.txt")
        with pytest.raises(ValueError):
            p.with_name("")
        with pytest.raises(ValueError):
            p.with_name("a/b")
        with pytest.raises(ValueError):
            p.with_suffix("nodot")


class TestClientParsePathAndProbe:
    """1.5 & 1.6: Case-insensitive _parse_path and classify_listed_names."""

    @pytest.mark.parametrize(
        "client_cls,path,expected",
        [
            (GSClient, "gs://b/k", ("b", "k")),
            (GSClient, "GS://b/k", ("b", "k")),
            (GSClient, "Gs://b//a///c", ("b", "a/c")),
            (S3Client, "s3://b/k", ("b", "k")),
            (S3Client, "S3://b/k", ("b", "k")),
            (AzureBlobClient, "az://c/blob", ("c", "blob")),
            (AzureBlobClient, "AZ://c/blob", ("c", "blob")),
            (AzureBlobClient, "azure://c/blob", ("c", "blob")),
            (AzureBlobClient, "AZURE://c//a///b", ("c", "a/b")),
            (AzureBlobClient, "AzUrE://c/blob", ("c", "blob")),
        ],
    )
    def test_parse_path_case_insensitive_and_slashes(self, client_cls, path, expected):
        assert client_cls._parse_path(path) == expected

    def test_classify_listed_names_multiple_entries(self):
        names = [f"other/{i}" for i in range(50)] + ["target/child.txt"]
        assert classify_listed_names(names, "target") == (True, True)
        assert classify_listed_names([f"target{i}" for i in range(20)], "target") == (False, False)
        assert classify_listed_names(["a", "target", "b"], "target") == (True, False)
