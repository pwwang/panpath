"""Unit tests for pure-Python fast paths and path invariants."""

from pathlib import Path, PurePosixPath
from typing import Any

import pytest

from panpath import AzurePath, CloudPath, GSPath, LocalPath, PanPath, S3Path
from panpath._path_probe import classify_listed_names
from panpath.azure_client import AzureBlobClient
from panpath.base import _parse_uri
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


class TestPanPathFactoryWithExistingInstance:
    """2.1: PanPath(existing, ...) joins without mutating existing."""

    def test_cloudpath_single_arg_is_identity_and_multi_arg_joins(self):
        sync_sentinel: Any = object()
        async_sentinel: Any = object()
        g = GSPath("gs://bucket/a", client=sync_sentinel, async_client=async_sentinel)
        orig_str = str(g)
        orig_hash = hash(g)
        orig_raw = list(g._raw_paths) if hasattr(g, "_raw_paths") else None

        assert PanPath(g) is g

        g2 = PanPath(g, "extra")
        g3 = PanPath(g, "b", "c")
        g4 = PanPath(g, "/abs")

        assert g2 is not g
        assert isinstance(g2, GSPath)
        assert str(g2) == "gs://bucket/a/extra"
        assert g2 == GSPath("gs://bucket/a/extra")
        assert g2._client is sync_sentinel
        assert g2._async_client is async_sentinel

        assert str(g3) == "gs://bucket/a/b/c"
        assert str(g4) == "gs://bucket/a/abs"

        # Original instance must remain completely untouched
        assert str(g) == orig_str
        assert hash(g) == orig_hash
        if orig_raw is not None:
            assert g._raw_paths == orig_raw

    def test_localpath_single_arg_is_identity_and_multi_arg_joins(self):
        lp = PanPath("/tmp/a")
        orig_str = str(lp)
        orig_hash = hash(lp)
        orig_raw = list(lp._raw_paths) if hasattr(lp, "_raw_paths") else None

        assert PanPath(lp) is lp

        lp2 = PanPath(lp, "b", "c")
        assert lp2 is not lp
        assert isinstance(lp2, LocalPath)
        assert str(lp2) == "/tmp/a/b/c"
        assert lp2 == Path("/tmp/a/b/c")

        assert str(lp) == orig_str
        assert hash(lp) == orig_hash
        if orig_raw is not None:
            assert lp._raw_paths == orig_raw


class TestUpperCaseSchemes:
    """2.2: Upper-case and mixed-case schemes normalize to lower-case."""

    @pytest.mark.parametrize(
        "raw_uri,expected_uri,expected_cls",
        [
            ("GS://bucket/a", "gs://bucket/a", GSPath),
            ("Gs://bucket/a/b", "gs://bucket/a/b", GSPath),
            ("S3://bucket/a", "s3://bucket/a", S3Path),
            ("AZ://container/blob", "az://container/blob", AzurePath),
            ("AZURE://container/blob", "azure://container/blob", AzurePath),
            ("Azure://container/blob", "azure://container/blob", AzurePath),
        ],
    )
    def test_uppercase_scheme_normalized(self, raw_uri, expected_uri, expected_cls):
        p = PanPath(raw_uri)
        lower = PanPath(expected_uri)
        assert isinstance(p, expected_cls)
        assert str(p) == expected_uri
        assert p == lower
        assert hash(p) == hash(lower)
        assert p.parts[0] == lower.parts[0]

    def test_uppercase_scheme_with_extra_args(self):
        p = PanPath("GS://bucket/a", "b")
        assert isinstance(p, GSPath)
        assert str(p) == "gs://bucket/a/b"
        assert p == PanPath("gs://bucket/a/b")


class TestCrossStorageOp:
    """2.3: _is_cross_storage_op agrees with backend class across all scheme spellings."""

    def test_exhaustive_scheme_matrix(self):
        uris = [
            "s3://b/a",
            "S3://b/a",
            "gs://b/a",
            "GS://b/a",
            "az://b/a",
            "AZ://b/a",
            "azure://b/a",
            "AZURE://b/a",
            "file:///tmp/a",
            "FILE:///tmp/a",
            "/tmp/a",
        ]
        for src in uris:
            for dst in uris:
                expected = type(PanPath(src)) is not type(PanPath(dst))
                assert CloudPath._is_cross_storage_op(src, dst) is expected, (src, dst)

    def test_az_and_azure_keep_distinct_prefix_and_str(self):
        az = PanPath("az://container/blob")
        azure = PanPath("azure://container/blob")
        assert str(az) == "az://container/blob"
        assert az.cloud_prefix == "az://container"
        assert az.parts[0] == "az:"
        assert str(azure) == "azure://container/blob"
        assert azure.cloud_prefix == "azure://container"
        assert azure.parts[0] == "azure:"


class TestFileLocalhostAuthority:
    """2.4: file://localhost/... strips the localhost authority cleanly."""

    @pytest.mark.parametrize(
        "uri,expected",
        [
            ("file://localhost/tmp/a", "/tmp/a"),
            ("file://LOCALHOST/tmp/a", "/tmp/a"),
            ("FILE://localhost/tmp/a", "/tmp/a"),
            ("file://localhost/", "/"),
            ("file://localhost", "/"),
            ("file:///tmp/a", "/tmp/a"),
            ("file:///localhost/tmp/a", "/localhost/tmp/a"),
            ("/tmp/a", "/tmp/a"),
        ],
    )
    def test_file_uri_to_local_path(self, uri, expected):
        p = PanPath(uri)
        assert isinstance(p, LocalPath)
        assert str(p) == expected

    def test_parse_uri_preserves_localhost_prefix_dirname(self):
        assert _parse_uri("file://localhost_dir/a") == (None, "localhost_dir/a")


class TestPanPathStubsRaiseNotImplemented:
    """2.5: Base PanPath async stubs raise NotImplementedError instead of returning None."""

    @pytest.mark.parametrize(
        "method,args",
        [
            ("a_unlink", ()),
            ("a_mkdir", ()),
            ("a_touch", ()),
            ("a_rmdir", ()),
            ("a_symlink_to", ("/target",)),
            ("a_rmtree", ()),
        ],
    )
    async def test_stub_raises_not_implemented(self, method, args):
        dummy = object()
        fn = getattr(PanPath, method)
        with pytest.raises(NotImplementedError):
            await fn(dummy, *args)
