"""Signature and behaviour parity between sync and async path methods."""

import inspect
import sys

import pytest

from panpath import CloudPath, LocalPath, PanPath


def _param(func, name):
    params = inspect.signature(func).parameters
    assert name in params, f"{func.__qualname__} has no parameter {name!r}"
    return params[name]


def _assert_optional(func, name, default, kind=inspect.Parameter.POSITIONAL_OR_KEYWORD):
    param = _param(func, name)
    assert param.default == default
    assert param.kind is kind


def _assert_keyword_only(func, name, default):
    _assert_optional(func, name, default, inspect.Parameter.KEYWORD_ONLY)


def test_local_exists_signature():
    _assert_keyword_only(LocalPath.a_exists, "follow_symlinks", True)


def test_cloud_exists_signature():
    _assert_keyword_only(CloudPath.a_exists, "follow_symlinks", True)


def test_panpath_exists_signature():
    _assert_keyword_only(PanPath.a_exists, "follow_symlinks", True)


def test_local_glob_signatures():
    _assert_keyword_only(LocalPath.a_glob, "case_sensitive", None)
    _assert_keyword_only(LocalPath.a_rglob, "case_sensitive", None)


def test_local_read_text_signature():
    _assert_optional(LocalPath.a_read_text, "encoding", None)
    _assert_optional(LocalPath.a_read_text, "errors", None)


def test_local_write_text_signature():
    _assert_optional(LocalPath.a_write_text, "encoding", None)
    _assert_optional(LocalPath.a_write_text, "errors", None)
    _assert_optional(LocalPath.a_write_text, "newline", None)


def test_local_resolve_signature():
    _assert_optional(LocalPath.a_resolve, "strict", False)


def test_local_walk_signature():
    _assert_optional(LocalPath.a_walk, "top_down", True)
    _assert_optional(LocalPath.a_walk, "on_error", None)
    _assert_optional(LocalPath.a_walk, "follow_symlinks", False)


def test_local_stat_signature():
    _assert_keyword_only(LocalPath.a_stat, "follow_symlinks", True)


def test_cloud_symlink_to_signature():
    _assert_optional(CloudPath.symlink_to, "target_is_directory", False)


def test_cloud_touch_signature():
    _assert_optional(CloudPath.touch, "mode", 0o666)


@pytest.mark.asyncio
async def test_a_exists_dangling_symlink(tmp_path):
    target = tmp_path / "missing.txt"
    link = LocalPath(tmp_path / "link.txt")
    link.symlink_to(target)

    assert await link.a_exists() is False
    assert await link.a_exists(follow_symlinks=False) is True

    real = LocalPath(tmp_path / "real.txt")
    real.write_text("x")
    assert await real.a_exists(follow_symlinks=False) is True


@pytest.mark.asyncio
async def test_a_glob_case_sensitive(tmp_path):
    root = LocalPath(tmp_path / "root")
    (root / "sub").mkdir(parents=True)
    (root / "Foo.TXT").write_text("x")
    (root / "sub" / "Bar.txt").write_text("y")

    insensitive = {p.name async for p in root.a_glob("*.txt", case_sensitive=False)}
    assert insensitive == {"Foo.TXT"}

    sensitive = {p.name async for p in root.a_glob("*.txt", case_sensitive=True)}
    assert sensitive == set()

    literal = {
        p.name async for p in root.a_glob("foo.txt", case_sensitive=False)
    }
    assert literal == {"Foo.TXT"}

    rglob = {
        p.relative_to(root).as_posix()
        async for p in root.a_rglob("*.txt", case_sensitive=False)
    }
    assert rglob == {"Foo.TXT", "sub/Bar.txt"}

    if sys.version_info >= (3, 12):
        for pattern in ("*.txt", "foo.txt", "SUB/bar.txt"):
            expected = {
                p.relative_to(root).as_posix()
                for p in root.glob(pattern, case_sensitive=False)
            }
            actual = {
                p.relative_to(root).as_posix()
                async for p in root.a_glob(pattern, case_sensitive=False)
            }
            assert actual == expected


@pytest.mark.asyncio
async def test_a_resolve_strict(tmp_path):
    missing = LocalPath(tmp_path / "missing")
    assert await missing.a_resolve() == missing.resolve()
    assert await missing.a_resolve(strict=False) == missing.resolve()
    with pytest.raises(FileNotFoundError):
        await missing.a_resolve(strict=True)


@pytest.mark.asyncio
async def test_a_walk_top_down_false_and_on_error(tmp_path):
    root = LocalPath(tmp_path / "root")
    (root / "keep" / "leaf").mkdir(parents=True)
    (root / "keep" / "leaf" / "a.txt").write_text("a")
    (root / "skip" / "nested").mkdir(parents=True)
    (root / "skip" / "nested" / "b.txt").write_text("b")

    bottom_up = [d async for d, _, _ in root.a_walk(top_down=False)]
    assert bottom_up[-1] == root
    assert bottom_up.index(root / "keep" / "leaf") < bottom_up.index(root / "keep")
    assert bottom_up.index(root / "keep") < bottom_up.index(root)
    assert bottom_up.index(root / "skip" / "nested") < bottom_up.index(root / "skip")
    assert bottom_up.index(root / "skip") < bottom_up.index(root)

    missing = LocalPath(tmp_path / "missing")
    errors = []
    assert [row async for row in missing.a_walk(on_error=errors.append)] == []
    assert len(errors) == 1
    assert isinstance(errors[0], FileNotFoundError)


@pytest.mark.asyncio
async def test_a_walk_follow_symlinks(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "ext.txt").write_text("ext")

    root = LocalPath(tmp_path / "root")
    root.mkdir()
    (root / "local.txt").write_text("local")
    (root / "linkdir").symlink_to(outside, target_is_directory=True)

    no_follow = [row async for row in root.a_walk(follow_symlinks=False)]
    assert len(no_follow) == 1
    _, dirnames, filenames = no_follow[0]
    assert dirnames == []
    assert sorted(filenames) == ["linkdir", "local.txt"]

    follow = [
        (d, sorted(ds), sorted(fs))
        async for d, ds, fs in root.a_walk(follow_symlinks=True)
    ]
    assert follow == [
        (root, ["linkdir"], ["local.txt"]),
        (root / "linkdir", [], ["ext.txt"]),
    ]


@pytest.mark.asyncio
async def test_a_read_write_text_errors_and_newline(tmp_path):
    bad = LocalPath(tmp_path / "bad.txt")
    bad.write_bytes(b"a\xffb")
    assert await bad.a_read_text(encoding="utf-8", errors="replace") == "a�b"

    replaced = LocalPath(tmp_path / "replaced.txt")
    await replaced.a_write_text("caf\xe9", encoding="ascii", errors="replace")
    assert replaced.read_bytes() == b"caf?"

    text = LocalPath(tmp_path / "line.txt")
    await text.a_write_text("a\nb\n", newline="\r\n")
    assert text.read_bytes() == b"a\r\nb\r\n"
    assert await text.a_read_text() == "a\nb\n"
