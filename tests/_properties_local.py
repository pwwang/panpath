"""Property tests for local filesystem fix families (copy metadata, walk, glob)."""

import asyncio
import errno
import os
import shutil
import tempfile
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import pytest
from hypothesis import given, strategies as st

from panpath import LocalPath

from ._properties_fakes import _SETTINGS, _collect, _name

_TOLERATED_ERRNOS = frozenset(
    value
    for value in (
        errno.EPERM,
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
    )
    if value is not None
)
_OTHER_ERRNOS = sorted(set(errno.errorcode) - _TOLERATED_ERRNOS)


@_SETTINGS
@given(
    errnum=st.one_of(
        st.sampled_from(sorted(_TOLERATED_ERRNOS)),
        st.sampled_from(_OTHER_ERRNOS),
    ),
    payload=st.binary(min_size=0, max_size=64),
    extra=st.binary(min_size=0, max_size=32),
)
def test_local_copy_metadata_tolerance(errnum, payload, extra):
    """Rule: local copy and copytree swallow metadata refusals only for
    EPERM/ENOTSUP/EOPNOTSUPP; contents are preserved and every other errno
    still propagates.

    Guards 9cfb75d (tolerate refused metadata updates in local copy/copytree).
    """
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        src = LocalPath(str(root / "src.bin"))
        dst = LocalPath(str(root / "dst.bin"))
        src.write_bytes(payload)
        tree_src = LocalPath(str(root / "tree_src"))
        tree_dst = LocalPath(str(root / "tree_dst"))
        tree_src.mkdir()
        (tree_src / "a.bin").write_bytes(payload)
        (tree_src / "sub").mkdir()
        (tree_src / "sub" / "b.bin").write_bytes(extra)

        error = OSError(errnum, os.strerror(errnum))
        with patch.object(shutil, "copystat", side_effect=error) as mocked:
            if errnum in _TOLERATED_ERRNOS:
                src.copy(dst)
                assert dst.read_bytes() == payload
                tree_src.copytree(tree_dst)
                assert (tree_dst / "a.bin").read_bytes() == payload
                assert (tree_dst / "sub" / "b.bin").read_bytes() == extra
                assert mocked.called
            else:
                with pytest.raises(OSError) as exc_info:
                    src.copy(dst)
                assert exc_info.value.errno == errnum
                with pytest.raises(OSError) as exc_info:
                    tree_src.copytree(tree_dst)
                assert exc_info.value.errno == errnum


def _rel(root, path):
    return str(Path(str(path)).relative_to(str(root)))


def _reference_walk(root):
    root_path = Path(root)
    rows = {}

    def visit(directory):
        dirnames = []
        filenames = []
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    dirnames.append(entry.name)
                else:
                    filenames.append(entry.name)
        rows[str(Path(directory).relative_to(root_path))] = (
            sorted(dirnames),
            sorted(filenames),
        )
        for name in dirnames:
            visit(os.path.join(directory, name))

    visit(str(root_path))
    return rows


@_SETTINGS
@given(a=_name, b=_name, c=_name, d=_name)
def test_local_walk_matches_pathlib_and_skips_symlink_dirs(a, b, c, d):
    """Rule: LocalPath.walk matches Path.walk's top-down rows and never
    descends into symlinked directories by default; a_walk agrees with it.

    Guards 2708910 (Path.walk semantics/backport) and the symlink-safe a_walk
    fix bundled into 19353e5.
    """
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        root = LocalPath(str(tmp_path / "root"))
        outside = tmp_path / "outside"
        root.mkdir()
        outside.mkdir()
        (outside / "outside.txt").write_bytes(b"outside")
        file_a = f"f_{a}"
        file_b = f"g_{b}"
        dir_a = f"d_{c}"
        sub = f"s_{d}"
        link = f"l_{a}"
        (root / file_a).write_bytes(b"root")
        (root / dir_a).mkdir()
        (root / dir_a / file_b).write_bytes(b"nested")
        (root / dir_a / sub).mkdir()
        (root / dir_a / sub / "leaf.txt").write_bytes(b"leaf")
        os.symlink(str(outside), str(root / link), target_is_directory=True)

        expected = _reference_walk(str(root))
        rows = {
            _rel(root, path): (sorted(dirs), sorted(files))
            for path, dirs, files in root.walk()
        }
        assert rows == expected
        if hasattr(Path, "walk"):
            pathlib_rows = {
                _rel(root, path): (sorted(dirs), sorted(files))
                for path, dirs, files in Path(str(root)).walk()
            }
            assert rows == pathlib_rows
        async_rows = {
            _rel(root, path): (sorted(dirs), sorted(files))
            for path, dirs, files in asyncio.run(_collect(root.a_walk()))
        }
        assert async_rows == expected
        root_key = _rel(root, root)
        assert link in rows[root_key][1]
        assert link not in rows[root_key][0]
        assert _rel(root, root / link) not in rows
        assert all(name for dirs, files in rows.values() for name in dirs + files)


def _make_glob_tree(root):
    files = [
        "x.txt",
        "y.txt",
        "sub/x.txt",
        "sub/y.txt",
        "sub/z.log",
        "sub/deep/x.txt",
        "sub/deep/y.txt",
        "a/x.txt",
        "a/y.txt",
        "a/deep/x.txt",
        "file_a.txt",
        "a.txt",
        "ab.txt",
        ".hidden",
        ".hidden.txt",
    ]
    for rel in files:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")


_glob_leaf = st.sampled_from(["*", "*.txt", "?.txt", "sub", "a", "deep", "missing"])
_glob_nonstar = st.lists(_glob_leaf, min_size=2, max_size=3)
_glob_pattern = st.one_of(
    st.just("**/**"),
    _glob_nonstar.map("/".join),
    st.tuples(st.just(["**"]), _glob_nonstar).map(lambda pair: "/".join(pair[0] + pair[1])),
    st.tuples(_glob_nonstar, st.just(["**"])).map(lambda pair: "/".join(pair[0] + pair[1])),
)
_rglob_pattern = st.one_of(
    st.just("**"),
    _glob_nonstar.map("/".join),
)


@_SETTINGS
@given(glob_pattern=_glob_pattern, rglob_pattern=_rglob_pattern)
def test_local_glob_parity(glob_pattern, rglob_pattern):
    """Rule: LocalPath.a_glob/a_rglob yields the same matches and
    multiplicities as pathlib's glob/rglob, including directory prefixes.

    Guards 19353e5 (squashed a_glob directory-prefix fix) and 2708910
    (deduplicate '**' subdirectories).
    """
    with tempfile.TemporaryDirectory() as tmp:
        root = LocalPath(str(Path(tmp) / "root"))
        root.mkdir()
        _make_glob_tree(root)
        expected = [str(path.relative_to(root)) for path in root.glob(glob_pattern)]
        actual = [
            str(path.relative_to(root))
            for path in asyncio.run(_collect(root.a_glob(glob_pattern)))
        ]
        assert Counter(actual) == Counter(expected)
        expected_r = [str(path.relative_to(root)) for path in root.rglob(rglob_pattern)]
        actual_r = [
            str(path.relative_to(root))
            for path in asyncio.run(_collect(root.a_rglob(rglob_pattern)))
        ]
        assert Counter(actual_r) == Counter(expected_r)
