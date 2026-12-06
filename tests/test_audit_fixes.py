"""Regression tests for audit fixes."""

import asyncio
from collections import Counter
import errno
import gc
import io
import os
import subprocess
import sys
import threading
import tracemalloc
import warnings
import weakref

import pytest

import panpath
import panpath.cloud as cloud_module
import panpath.local_path as local_path_module
from panpath import CloudPath, LocalPath, PanPath
from panpath.clients import AsyncClient, AsyncFileHandle, SyncFileHandle
from panpath.exceptions import MissingDependencyError


class _MemHandle(SyncFileHandle):
    """In-memory SyncFileHandle for exercising the buffered read path."""

    def __init__(self, data: bytes, **kwargs):
        super().__init__(client=None, bucket="b", blob="k", prefix="mem", **kwargs)
        self._data = data

    @classmethod
    def _exception_as_filenotfound(cls, exception):
        return isinstance(exception, FileNotFoundError)

    def _create_stream(self):
        return io.BytesIO(self._data)

    def _upload(self, data):
        pass


class _LegacySpellingHandle(SyncFileHandle):
    """Third-party shape written against the 0.4.12 hook spelling."""

    @classmethod
    def _expception_as_filenotfound(cls, exception):
        return isinstance(exception, FileNotFoundError)

    def _create_stream(self):
        return io.BytesIO(b"")

    def _upload(self, data):
        pass


class _CorrectedSpellingHandle(SyncFileHandle):
    """Subclass using the corrected hook spelling."""

    @classmethod
    def _exception_as_filenotfound(cls, exception):
        return isinstance(exception, FileNotFoundError)

    def _create_stream(self):
        return io.BytesIO(b"")

    def _upload(self, data):
        pass


def test_file_handle_accepts_both_hook_spellings():
    """Legacy and corrected hook spellings must both allow construction."""
    legacy = _LegacySpellingHandle(client=None, bucket="b", blob="k", prefix="mem")
    corrected = _CorrectedSpellingHandle(client=None, bucket="b", blob="k", prefix="mem")

    assert legacy._exception_as_filenotfound(FileNotFoundError())
    assert corrected._expception_as_filenotfound(FileNotFoundError())


async def test_async_file_handle_accepts_both_hook_spellings():
    """The async base class must accept both hook spellings too."""
    class LegacyAsyncHandle(AsyncFileHandle):
        @classmethod
        def _expception_as_filenotfound(cls, exception):
            return isinstance(exception, FileNotFoundError)

        async def _create_stream(self):
            return None

        async def _upload(self, data):
            pass

    class CorrectedAsyncHandle(AsyncFileHandle):
        @classmethod
        def _exception_as_filenotfound(cls, exception):
            return isinstance(exception, FileNotFoundError)

        async def _create_stream(self):
            return None

        async def _upload(self, data):
            pass

    async def factory():
        return None

    for handle_cls in (LegacyAsyncHandle, CorrectedAsyncHandle):
        handle_cls(client_factory=factory, bucket="b", blob="k", prefix="mem")


def test_sync_read_consumes_readline_buffer():
    """read() must return data left in the buffer by readline()."""
    handle = _MemHandle(b"line1\nline2\nline3", mode="rb")
    handle._stream = handle._create_stream()

    assert handle.readline() == b"line1\n"
    assert handle.read(3) == b"lin"
    assert handle.read() == b"e2\nline3"
    assert handle.read() == b""


def test_all_names_are_bound():
    """__all__ must expose the exact expected public surface and bind every name."""
    expected = {"PanPath", "CloudPath", "LocalPath", "S3Path", "GSPath", "AzurePath"}
    assert set(panpath.__all__) == expected
    for name in panpath.__all__:
        assert hasattr(panpath, name), name


async def test_a_resolve_returns_absolute_path(tmp_path, monkeypatch):
    """a_resolve() must match Path.resolve(), not return a relative path."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "f.txt").write_text("x")

    resolved = await PanPath("f.txt").a_resolve()
    assert resolved == tmp_path / "f.txt"
    assert resolved.is_absolute()


async def test_a_walk_is_top_down(tmp_path):
    """a_walk() must yield the parent directory before its subdirectories."""
    root = LocalPath(tmp_path / "root")
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "f.txt").write_text("x")
    (root / "g.txt").write_text("y")

    dirs = [d for d, _, _ in [entry async for entry in root.a_walk()]]
    assert dirs == [root, root / "sub"]


async def test_a_walk_does_not_follow_dir_symlink_cycle(tmp_path):
    """a_walk() must not recurse into directory symlinks (matching Path.walk on 3.12+)."""
    root = LocalPath(tmp_path / "tree")
    a = root / "a"
    b = a / "b"
    b.mkdir(parents=True)
    (a / "f1.txt").write_text("1")
    (b / "f2.txt").write_text("2")
    (b / "loop").symlink_to(a, target_is_directory=True)

    cap = 50
    async_rows = []
    async for row in root.a_walk():
        async_rows.append(row)
        if len(async_rows) >= cap:
            break

    sync_rows = list(root.walk())
    assert len(async_rows) == len(sync_rows) == 3
    assert [d for d, _, _ in async_rows] == [d for d, _, _ in sync_rows]
    assert all(isinstance(d, LocalPath) for d, _, _ in sync_rows)

    norm = lambda rows: [(d, sorted(ds), sorted(fs)) for d, ds, fs in rows]  # noqa: E731
    assert norm(async_rows) == norm(sync_rows)
    # Path.walk (3.12+) classifies directory symlinks as filenames, never dirnames.
    _, b_dirs, b_files = async_rows[-1]
    assert "loop" not in b_dirs
    assert "loop" in b_files


def test_walk_follow_symlinks(tmp_path):
    """walk() treats dir symlinks as files by default and descends when follow_symlinks=True."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "ext.txt").write_text("ext")

    root = LocalPath(tmp_path / "root")
    root.mkdir()
    (root / "local.txt").write_text("local")
    (root / "linkdir").symlink_to(outside, target_is_directory=True)

    no_follow = list(root.walk(follow_symlinks=False))
    assert len(no_follow) == 1
    dirpath, dirnames, filenames = no_follow[0]
    assert isinstance(dirpath, LocalPath)
    assert dirpath == root
    assert dirnames == []
    assert sorted(filenames) == ["linkdir", "local.txt"]

    follow = list(root.walk(follow_symlinks=True))
    assert all(isinstance(d, LocalPath) for d, _, _ in follow)
    assert [(d, sorted(ds), sorted(fs)) for d, ds, fs in follow] == [
        (root, ["linkdir"], ["local.txt"]),
        (root / "linkdir", [], ["ext.txt"]),
    ]


def test_walk_top_down_false_and_pruning(tmp_path):
    """walk() supports bottom-up traversal (top_down=False) and in-place dirnames pruning."""
    root = LocalPath(tmp_path / "root")
    (root / "keep" / "leaf").mkdir(parents=True)
    (root / "keep" / "leaf" / "a.txt").write_text("a")
    (root / "skip" / "nested").mkdir(parents=True)
    (root / "skip" / "nested" / "b.txt").write_text("b")

    bottom_up = [d for d, _, _ in root.walk(top_down=False)]
    assert all(isinstance(d, LocalPath) for d in bottom_up)
    assert bottom_up.index(root / "keep" / "leaf") < bottom_up.index(root / "keep")
    assert bottom_up.index(root / "keep") < bottom_up.index(root)
    assert bottom_up.index(root / "skip" / "nested") < bottom_up.index(root / "skip")
    assert bottom_up.index(root / "skip") < bottom_up.index(root)
    assert bottom_up[-1] == root

    visited = []
    for dirpath, dirnames, _ in root.walk(top_down=True):
        visited.append(dirpath)
        if "skip" in dirnames:
            dirnames.remove("skip")
    assert all(isinstance(d, LocalPath) for d in visited)
    assert visited == [root, root / "keep", root / "keep" / "leaf"]


def test_walk_on_error(tmp_path):
    """walk() invokes on_error when scanning fails and skips the error when on_error is None."""
    missing = LocalPath(tmp_path / "does_not_exist")
    assert list(missing.walk()) == []

    errors = []
    assert list(missing.walk(on_error=errors.append)) == []
    assert len(errors) == 1
    assert isinstance(errors[0], FileNotFoundError)


async def test_a_glob_keeps_directory_prefix(tmp_path):
    """a_glob('sub/**/*.txt') must only match under sub/, like glob()."""
    root = LocalPath(tmp_path / "root")
    (root / "sub" / "deep").mkdir(parents=True)
    (root / "sub" / "x.txt").write_text("x")
    (root / "sub" / "deep" / "y.txt").write_text("y")
    (root / "other.txt").write_text("o")

    matches = [m async for m in root.a_glob("sub/**/*.txt")]
    got = sorted(p.relative_to(root).as_posix() for p in matches)
    assert got == ["sub/deep/y.txt", "sub/x.txt"]


def test_rmtree_accepts_ignore_errors(tmp_path):
    """LocalPath.rmtree must ignore missing paths only when ignore_errors=True."""
    missing = LocalPath(tmp_path / "missing")
    missing.rmtree(ignore_errors=True)
    assert not missing.exists()
    with pytest.raises(FileNotFoundError):
        missing.rmtree()


async def test_a_rmtree_does_not_follow_dir_symlinks(tmp_path):
    """a_rmtree must unlink a directory symlink, not delete its target."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    tree = LocalPath(tmp_path / "tree")
    tree.mkdir()
    (tree / "link").symlink_to(outside, target_is_directory=True)

    await tree.a_rmtree()

    assert not tree.exists()
    assert (outside / "keep.txt").exists()


def _make_glob_tree(root, count):
    root.mkdir(parents=True)
    for i in range(count):
        sub = root / f"d{i % 10}"
        sub.mkdir(exist_ok=True)
        (sub / f"f{i}.txt").write_text("x")


@pytest.mark.parametrize("method, pattern", [("a_glob", "**/*.txt"), ("a_rglob", "*.txt")])
async def test_glob_takes_only_what_the_consumer_asks_for(
    tmp_path, method, pattern, monkeypatch
):
    """One match then aclose() must stop the walk within the buffer bound."""
    produced = []
    exhausted = threading.Event()
    real_walk = local_path_module._scandir_glob

    def _recording_walk(base, pat):
        try:
            for match in real_walk(base, pat):
                produced.append(match)
                yield match
        finally:
            exhausted.set()

    monkeypatch.setattr(local_path_module, "_scandir_glob", _recording_walk)

    root = LocalPath(tmp_path / "tree")
    _make_glob_tree(root, 400)

    agen = getattr(root, method)(pattern)
    first = await agen.__anext__()
    assert first.suffix == ".txt"

    await agen.aclose()

    assert exhausted.wait(timeout=5.0), "the producer kept walking after the consumer left"
    assert len(produced) < 200, f"walked {len(produced)} of 400 matches for one result"


async def test_a_glob_propagates_walk_errors(tmp_path, monkeypatch):
    """An error from the walk must surface in the consumer, after prior matches."""
    real_select = local_path_module._select

    def _exploding_select(*args, **kwargs):
        yield from real_select(*args, **kwargs)
        raise RuntimeError("walk failed")

    monkeypatch.setattr(local_path_module, "_select", _exploding_select)

    root = LocalPath(tmp_path / "boom")
    root.mkdir()
    (root / "a.txt").write_text("x")

    agen = root.a_glob("*.txt")
    assert (await agen.__anext__()).name == "a.txt"
    with pytest.raises(RuntimeError, match="walk failed"):
        await agen.__anext__()


def _make_differential_tree(root):
    """Tree covering wildcards, literals, dotfiles, symlinks and nested dirs."""
    for name, text in [
        ("sub/deep/y.txt", "y"),
        ("sub/deep/z.log", "z"),
        ("sub/x.txt", "x"),
        ("a/x.txt", "x"),
        ("top.txt", "t"),
        ("file_a.txt", "a"),
        ("fx.txt", "f"),
        ("a.txt", "a"),
        ("ab.txt", "a"),
        (".hidden", "h"),
        (".hidden.txt", "h"),
    ]:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    (root / "broken.txt").symlink_to(root / "nope.txt")
    (root / "flink.txt").symlink_to(root / "top.txt")
    outside = root.parent / "outside"
    (outside / "od").mkdir(parents=True, exist_ok=True)
    (outside / "z.txt").write_text("z")
    (outside / "od" / "w.txt").write_text("w")
    (root / "dirlink").symlink_to(outside, target_is_directory=True)
    (root / "loop").symlink_to(root, target_is_directory=True)


GLOB_DIFFERENTIAL_PATTERNS = [
    "*.txt",
    "file_*.txt",
    "sub/**/*.txt",
    "**/*.txt",
    "*/*.txt",
    "sub/*",
    "sub/x.txt",
    "does/not/exist.txt",
    "[fx]*.txt",
    "?.txt",
    "??.txt",
    "*",
    "**",
    "**/**",
    "sub/**",
    "sub/",
    "*/",
    "sub/*/",
    "**/*/",
    "**/deep/*.txt",
    "nope/../x.txt",
    "broken.txt",
    "dirlink/**/*.txt",
    "*/**/*.txt",
]


@pytest.mark.parametrize("pattern", GLOB_DIFFERENTIAL_PATTERNS)
async def test_a_glob_matches_pathlib(tmp_path, pattern):
    """a_glob must yield the same entries and multiplicities as pathlib.Path.glob."""
    root = LocalPath(tmp_path / "root")
    _make_differential_tree(root)

    expected = list(root.glob(pattern))
    actual = [p async for p in root.a_glob(pattern)]

    assert len(expected) == len(set(expected))
    assert len(actual) == len(set(actual))
    assert Counter(actual) == Counter(expected)


@pytest.mark.parametrize("pattern", ["*.txt", "**", "**/**", "sub/**", "dirlink/*.txt"])
async def test_a_rglob_matches_pathlib(tmp_path, pattern):
    """a_rglob must yield the same entries and multiplicities as pathlib.Path.rglob."""
    root = LocalPath(tmp_path / "root")
    _make_differential_tree(root)

    expected = list(root.rglob(pattern))
    actual = [p async for p in root.a_rglob(pattern)]

    assert len(expected) == len(set(expected))
    assert len(actual) == len(set(actual))
    assert Counter(actual) == Counter(expected)


async def test_a_glob_does_not_follow_symlinked_directories(tmp_path):
    """'**' must see a symlinked directory but never enter it (all versions).

    Measured on 3.9/3.10/3.11/3.12/3.13/3.14: no pathlib version's '**'
    descends into a symlinked directory, so neither does a_glob. A '*'
    segment, which pathlib resolves with a plain is_dir(), does follow one.
    """
    root = LocalPath(tmp_path / "tree")
    outside = tmp_path / "outside"
    (outside / "od").mkdir(parents=True)
    (outside / "z.txt").write_text("z")
    (outside / "od" / "w.txt").write_text("w")
    root.mkdir()
    (root / "loop").symlink_to(root, target_is_directory=True)
    (root / "dirlink").symlink_to(outside, target_is_directory=True)
    (root / "top.txt").write_text("t")

    for pattern in ("**/*.txt", "**", "**/"):
        assert {p async for p in root.a_glob(pattern)} == set(root.glob(pattern))
        assert "dirlink/z.txt" not in {
            p.relative_to(root).as_posix() async for p in root.a_glob(pattern)
        }

    # A '*' segment is resolved with a plain is_dir(), which follows the
    # link, so pathlib does look one level inside a symlinked directory.
    one_level = {p async for p in root.a_glob("*/*.txt")}
    assert one_level == set(root.glob("*/*.txt"))
    assert {p.relative_to(root).as_posix() for p in one_level} == {
        "dirlink/z.txt",
        "loop/top.txt",
    }


def _make_wide_tree(root, count):
    root.mkdir(parents=True)
    for i in range(count):
        sub = root / f"d{i % 10}"
        sub.mkdir(exist_ok=True)
        (sub / f"f{i}.txt").write_text("x")


async def test_a_glob_allocates_constant_memory_before_first_match(tmp_path):
    """Taking one match must not allocate memory proportional to the tree.

    A small tree and one 100x larger must peak within a few KiB of each
    other; the old eager source allocated ~200 B per file (5889 KiB for
    30000 files, ~600 KiB for 3000).
    """
    small = LocalPath(tmp_path / "small")
    _make_wide_tree(small, 300)
    large = LocalPath(tmp_path / "large")
    _make_wide_tree(large, 30000)

    async def peak_before_first_match(root):
        tracemalloc.start()
        try:
            agen = root.a_glob("**/*.txt")
            try:
                await agen.__anext__()
                return tracemalloc.get_traced_memory()[1]
            finally:
                await agen.aclose()
        finally:
            tracemalloc.stop()

    small_peak = await peak_before_first_match(small)
    large_peak = await peak_before_first_match(large)

    assert large_peak < 100 * 1024, f"peak before first match was {large_peak / 1024:.1f} KiB"
    # 100x the tree must not mean meaningfully more allocation. Allow 32 KiB
    # of slack for interpreter noise between the two runs.
    assert large_peak - small_peak < 32 * 1024, (
        f"300 files peaked at {small_peak / 1024:.1f} KiB but 30000 at "
        f"{large_peak / 1024:.1f} KiB; memory still scales with the tree"
    )


async def test_a_resolve_and_a_copy_work_without_aiofiles(tmp_path, monkeypatch):
    """a_resolve/a_copy use no aiofiles; only the aiofiles-backed methods may gate."""
    monkeypatch.setattr(local_path_module, "HAS_AIOFILES", False)

    src = LocalPath(tmp_path / "f.txt")
    src.write_text("data")

    assert await src.a_resolve() == src.resolve()

    dst = LocalPath(tmp_path / "copy.txt")
    await src.a_copy(dst)
    assert dst.read_text() == "data"

    for method in (src.a_stat, src.a_read_text, src.a_read_bytes, src.a_exists):
        with pytest.raises(MissingDependencyError) as excinfo:
            await method()
        assert excinfo.value.package == "aiofiles"


async def test_a_glob_and_a_rglob_work_without_aiofiles(tmp_path, monkeypatch):
    """The scandir walk uses no aiofiles, so neither glob may gate on it."""
    monkeypatch.setattr(local_path_module, "HAS_AIOFILES", False)

    root = LocalPath(tmp_path / "root")
    _make_glob_tree(root, 3)

    expected = {root / f"d{i}" / f"f{i}.txt" for i in range(3)}
    assert {p async for p in root.a_glob("*/*.txt")} == expected
    assert {p async for p in root.a_rglob("*.txt")} == expected


async def test_a_rmtree_and_a_copytree_work_without_aiofiles(tmp_path, monkeypatch):
    """a_rmtree and local a_copytree run via shutil threads, so they must not gate."""
    monkeypatch.setattr(local_path_module, "HAS_AIOFILES", False)

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")

    src = LocalPath(tmp_path / "src")
    (src / "sub").mkdir(parents=True)
    (src / "sub" / "f.txt").write_text("data")
    _symlink_or_skip(outside, src / "link")

    missing = LocalPath(tmp_path / "missing")
    seen = []
    await missing.a_rmtree(onerror=lambda func, path, exc: seen.append((func, path, exc)))
    assert [exc[0] for _, _, exc in seen] == [FileNotFoundError]
    await missing.a_rmtree(ignore_errors=True)

    dst = tmp_path / "dst"
    result = await src.a_copytree(str(dst), follow_symlinks=False)
    assert str(result) == str(dst)
    assert (dst / "sub" / "f.txt").read_text() == "data"
    assert os.path.islink(dst / "link")
    assert os.readlink(dst / "link") == os.readlink(src / "link")
    assert _files_without_following(dst) == [str(dst / "sub" / "f.txt")]

    await src.a_rmtree()
    assert not src.exists()
    assert (outside / "keep.txt").exists()

    probe = LocalPath(tmp_path / "probe.txt")
    probe.write_text("probe")
    for method in (probe.a_stat, probe.a_read_text, probe.a_read_bytes, probe.a_exists):
        with pytest.raises(MissingDependencyError) as excinfo:
            await method()
        assert excinfo.value.package == "aiofiles"


async def test_a_copy_honours_follow_symlinks(tmp_path):
    """a_copy(follow_symlinks=False) must copy the link itself."""
    src = tmp_path / "src.txt"
    src.write_text("data")
    link = LocalPath(tmp_path / "link.txt")
    link.symlink_to(src)

    not_followed = LocalPath(tmp_path / "copy_link.txt")
    await link.a_copy(not_followed, follow_symlinks=False)
    assert not_followed.is_symlink()

    followed = LocalPath(tmp_path / "copy_followed.txt")
    await link.a_copy(followed, follow_symlinks=True)
    assert not followed.is_symlink()
    assert followed.read_text() == "data"


class _FakeSDKClient:
    """In-memory async SDK client recording close() calls and their loop."""

    def __init__(self, fail_close: bool = False):
        self.stale = False
        self.fail_close = fail_close
        self.closed = False
        self.closed_on_loop = None
        self.closed_event = threading.Event()

    async def close(self):
        self.closed_on_loop = asyncio.get_running_loop()
        self.closed = True
        self.closed_event.set()
        if self.fail_close:
            raise RuntimeError("close failed")


_ConcreteAsyncBase = type(
    "_ConcreteAsyncBase",
    (AsyncClient,),
    {name: lambda self, *a, **kw: None for name in AsyncClient.__abstractmethods__},
)


class _LifecycleAsyncClient(_ConcreteAsyncBase):
    """Concrete AsyncClient using _FakeSDKClient to exercise _get_client()."""

    prefix = ("fake",)

    def __init__(self, fail_close: bool = False):
        super().__init__()
        self._fail_close = fail_close

    async def _create_client(self):
        return _FakeSDKClient(fail_close=self._fail_close)

    def _is_client_closed(self, client):
        return client.stale or client.closed


async def test_async_client_closes_stale_client_on_same_loop():
    """Replacing a stale client on the same loop awaits close and survives errors."""
    client = _LifecycleAsyncClient(fail_close=True)
    try:
        sdk1 = await client._get_client()
        sdk1.stale = True

        sdk2 = await client._get_client()
        assert sdk2 is not sdk1
        assert sdk1.closed is True
        assert sdk1.closed_on_loop is asyncio.get_running_loop()
    finally:
        client._fail_close = False
        if client._client is not None:
            client._client.fail_close = False
        await client.close()


def test_async_client_drops_client_from_closed_and_stopped_loops():
    """Replacing a client whose old loop is closed or not running drops it cleanly."""
    # Case 1: old loop is closed
    client = _LifecycleAsyncClient()
    loop1 = asyncio.new_event_loop()
    try:
        sdk1 = loop1.run_until_complete(client._get_client())
    finally:
        loop1.close()

    async def _reacquire(c):
        try:
            return await c._get_client()
        finally:
            await c.close()

    sdk2 = asyncio.run(_reacquire(client))
    assert sdk2 is not sdk1
    assert sdk1.closed is False

    # Case 2: old loop is open but not running (cannot schedule/await without hanging)
    client2 = _LifecycleAsyncClient()
    loop2 = asyncio.new_event_loop()
    try:
        sdk3 = loop2.run_until_complete(client2._get_client())
        sdk4 = asyncio.run(_reacquire(client2))
        assert sdk4 is not sdk3
        assert sdk3.closed is False
    finally:
        loop2.close()


def test_concurrent_first_use_from_two_loops_gets_per_loop_clients():
    """Concurrent first use on two loops must build one client each and keep both."""
    created = []
    lock = threading.Lock()
    arrived = threading.Semaphore(0)
    release = threading.Event()

    class _RacingCreateClient(_LifecycleAsyncClient):
        async def _create_client(self):
            # Hold both creators until both loops are inside creation.
            arrived.release()
            release.wait(timeout=5)
            sdk = _FakeSDKClient()
            with lock:
                created.append(sdk)
            return sdk

    client = _RacingCreateClient()
    loops = [asyncio.new_event_loop(), asyncio.new_event_loop()]
    threads = [
        threading.Thread(target=loop.run_forever, daemon=True) for loop in loops
    ]
    for thread in threads:
        thread.start()

    try:
        futures = [
            asyncio.run_coroutine_threadsafe(client._get_client(), loop) for loop in loops
        ]
        assert arrived.acquire(timeout=5), "both loops did not start creating"
        assert arrived.acquire(timeout=5), "both loops did not start creating"
        release.set()
        first, second = [future.result(timeout=10) for future in futures]

        assert len(created) == 2
        assert first is not second
        assert first.closed is False
        assert second.closed is False

        # Each loop keeps its own client; acquiring on one never evicts the other.
        again = [
            asyncio.run_coroutine_threadsafe(client._get_client(), loop).result(timeout=5)
            for loop in loops
        ]
        assert again[0] is first
        assert again[1] is second

        # Loop teardown must close only that loop's client.
        asyncio.run_coroutine_threadsafe(loops[0].shutdown_asyncgens(), loops[0]).result(
            timeout=5
        )
        assert first.closed is True
        assert first.closed_on_loop is loops[0]
        assert second.closed is False

        still = asyncio.run_coroutine_threadsafe(
            client._get_client(), loops[1]
        ).result(timeout=5)
        assert still is second
        assert still.closed is False
    finally:
        release.set()
        try:
            asyncio.run_coroutine_threadsafe(client.close(), loops[1]).result(timeout=5)
        except Exception:
            pass
        for loop in loops:
            if not loop.is_closed():
                loop.call_soon_threadsafe(loop.stop)
        for thread in threads:
            thread.join(timeout=5)
        for loop in loops:
            if not loop.is_closed():
                loop.close()


async def test_async_client_keeps_a_client_per_running_loop():
    """Each running loop gets and keeps its own SDK client; close() closes all."""
    loop1 = asyncio.new_event_loop()
    started = threading.Event()

    def _run_loop():
        asyncio.set_event_loop(loop1)
        loop1.call_soon(started.set)
        loop1.run_forever()

    thread = threading.Thread(target=_run_loop, daemon=True)
    thread.start()
    assert started.wait(timeout=5.0)

    client = _LifecycleAsyncClient()
    try:
        sdk1 = asyncio.run_coroutine_threadsafe(client._get_client(), loop1).result(
            timeout=5.0
        )
        sdk2 = await client._get_client()

        assert sdk2 is not sdk1
        assert sdk1.closed is False

        sdk1_again = asyncio.run_coroutine_threadsafe(
            client._get_client(), loop1
        ).result(timeout=5.0)
        assert sdk1_again is sdk1

        await client.close()
        assert sdk2.closed is True
        assert sdk1.closed_event.wait(timeout=2.0), "old client was not closed on its loop"
        assert sdk1.closed is True
        assert sdk1.closed_on_loop is loop1
    finally:
        loop1.call_soon_threadsafe(loop1.stop)
        thread.join(timeout=5.0)
        loop1.close()


def test_closed_loop_is_collectable_after_client_is_dropped():
    """A closed loop must not be pinned by the cleanup registry."""
    loop = asyncio.new_event_loop()
    client = _LifecycleAsyncClient()
    loop.run_until_complete(client._get_client())
    loop.close()
    loop_ref = weakref.ref(loop)

    del loop, client
    gc.collect()
    gc.collect()

    assert loop_ref() is None, "closed event loop is still retained"


async def test_async_client_get_client_single_flight():
    """Concurrent _get_client() calls share one _create_client() invocation."""
    created = []

    class _SlowCreateClient(_LifecycleAsyncClient):
        async def _create_client(self):
            await asyncio.sleep(0.05)
            sdk = _FakeSDKClient()
            created.append(sdk)
            return sdk

    client = _SlowCreateClient()
    try:
        results = await asyncio.gather(*(client._get_client() for _ in range(10)))
        assert len(created) == 1
        assert len(results) == 10
        assert all(sdk is created[0] for sdk in results)
    finally:
        await client.close()

    assert created[0].closed is True


async def test_async_client_get_client_retries_after_creation_failure():
    """A failed in-flight creation must clear _client_task so retries succeed."""
    attempts = 0

    class _FlakyCreateClient(_LifecycleAsyncClient):
        async def _create_client(self):
            nonlocal attempts
            attempts += 1
            await asyncio.sleep(0.01)
            if attempts == 1:
                raise RuntimeError("transient creation failure")
            return _FakeSDKClient()

    client = _FlakyCreateClient()
    try:
        results = await asyncio.gather(
            *(client._get_client() for _ in range(5)),
            return_exceptions=True,
        )
        assert attempts == 1
        assert all(isinstance(r, RuntimeError) for r in results)
        assert client._client is None

        sdk = await client._get_client()
        assert attempts == 2
        assert sdk is client._client
    finally:
        await client.close()


async def test_close_during_creation_never_returns_a_closed_client():
    """A close that races creation must cause retry instead of returning its dead result."""
    entered = asyncio.Event()
    release = asyncio.Event()
    created = []

    class _GatedCreateClient(_LifecycleAsyncClient):
        async def _create_client(self):
            if not created:
                entered.set()
                await release.wait()
            sdk = _FakeSDKClient()
            created.append(sdk)
            return sdk

    client = _GatedCreateClient()
    get_task = asyncio.create_task(client._get_client())
    try:
        await entered.wait()
        await client.close()
        release.set()

        active = await get_task
        assert created[0].closed is True
        assert active is client._client
        assert active.closed is False
    finally:
        release.set()
        if not get_task.done():
            get_task.cancel()
        await asyncio.gather(get_task, return_exceptions=True)
        await client.close()

    assert all(sdk.closed for sdk in created)


async def test_repeated_close_during_creation_terminates_with_an_error():
    """Repeated invalidation during creation is bounded and closes every result."""
    created = []

    class _SelfClosingCreateClient(_LifecycleAsyncClient):
        async def _create_client(self):
            sdk = _FakeSDKClient()
            created.append(sdk)
            await self.close()
            return sdk

    client = _SelfClosingCreateClient()
    with pytest.raises(RuntimeError, match="client closed during creation"):
        await client._get_client()

    assert created
    assert all(sdk.closed for sdk in created)
    assert client._client is None


async def test_cancelled_waiter_does_not_cancel_shared_creation():
    """Cancelling one waiter must leave the shared creation running and cached."""
    entered = asyncio.Event()
    release = asyncio.Event()
    created = []

    class _GatedCreateClient(_LifecycleAsyncClient):
        async def _create_client(self):
            entered.set()
            await release.wait()
            sdk = _FakeSDKClient()
            created.append(sdk)
            return sdk

    client = _GatedCreateClient()
    waiter = asyncio.create_task(client._get_client())
    try:
        await entered.wait()
        creation = client._client_task
        assert creation is not None

        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter

        release.set()
        sdk = await asyncio.wait_for(creation, timeout=1.0)
        assert len(created) == 1
        assert sdk is created[0]
        assert client._client is created[0]
        assert client._client_task is None
        assert created[0].closed is False
    finally:
        release.set()
        if not waiter.done():
            waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
        await client.close()

    assert created[0].closed is True


async def test_cancelled_shared_creation_raises_clear_error_for_every_waiter():
    """Cancelling the shared creation must fail waiters with a clear error, not a hang."""
    entered = asyncio.Event()

    class _HangingCreateClient(_LifecycleAsyncClient):
        async def _create_client(self):
            entered.set()
            await asyncio.Event().wait()

    client = _HangingCreateClient()
    waiters = [asyncio.create_task(client._get_client()) for _ in range(2)]
    await entered.wait()

    creation = client._client_task
    assert creation is not None
    creation.cancel()

    results = await asyncio.wait_for(
        asyncio.gather(*waiters, return_exceptions=True), timeout=1.0
    )
    assert all(isinstance(r, RuntimeError) for r in results), results
    assert all("client creation was cancelled" in str(r) for r in results)
    assert client._client is None
    assert client._client_task is None


async def test_cancelled_creation_still_closes_the_invalidated_client():
    """A close-invalidated client is closed even if the creation task is cancelled mid-close."""
    entered = asyncio.Event()
    release = asyncio.Event()
    close_entered = asyncio.Event()
    close_release = asyncio.Event()
    created = []

    class _SlowCloseClient(_LifecycleAsyncClient):
        async def _create_client(self):
            entered.set()
            await release.wait()
            sdk = _FakeSDKClient()
            created.append(sdk)
            return sdk

        async def _close_client(self, client):
            close_entered.set()
            await close_release.wait()
            await super()._close_client(client)

    client = _SlowCloseClient()
    waiter = asyncio.create_task(client._get_client())
    try:
        await entered.wait()
        creation = client._client_task
        assert creation is not None
        await client.close()
        release.set()
        await asyncio.wait_for(close_entered.wait(), timeout=1.0)

        creation.cancel()

        results = await asyncio.wait_for(
            asyncio.gather(waiter, return_exceptions=True), timeout=1.0
        )
        assert isinstance(results[0], RuntimeError), results
        assert client._client is None

        close_release.set()
        for _ in range(100):
            if created and created[0].closed:
                break
            await asyncio.sleep(0.01)
        assert created[0].closed is True
    finally:
        release.set()
        close_release.set()
        if not waiter.done():
            waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)


async def test_async_client_close_wins_over_in_flight_creation():
    """close() during _create_client() must not deadlock and must never hand out the dead result."""
    entered = asyncio.Event()
    release = asyncio.Event()
    created = []

    class _GatedCreateClient(_LifecycleAsyncClient):
        async def _create_client(self):
            if not entered.is_set():
                entered.set()
                await release.wait()
            sdk = _FakeSDKClient()
            created.append(sdk)
            return sdk

    client = _GatedCreateClient()
    get_task = asyncio.create_task(client._get_client())
    try:
        await entered.wait()

        # close() must return immediately without waiting for creation to finish.
        await asyncio.wait_for(client.close(), timeout=1.0)
        assert client._client is None

        # A subsequent _get_client() after close() must succeed.
        reused = await asyncio.wait_for(client._get_client(), timeout=1.0)
        assert client._client is reused
        assert reused.closed is False

        # The pre-close waiter retries and shares the live client instead of
        # being handed the closed one.
        release.set()
        active = await get_task
        assert active is reused
        assert active.closed is False
        stale = [sdk for sdk in created if sdk is not reused]
        assert len(stale) == 1
        assert stale[0].closed is True

        await client.close()
        assert client._client is None
        assert reused.closed is True
    finally:
        release.set()
        if not get_task.done():
            get_task.cancel()
        await asyncio.gather(get_task, return_exceptions=True)


async def test_async_client_close_during_creation_retries_with_live_client():
    """When close() lands mid-creation, the waiter retries and caches only a live client."""
    entered = asyncio.Event()
    release = asyncio.Event()
    created = []

    class _GatedCreateClient(_LifecycleAsyncClient):
        async def _create_client(self):
            if not created:
                entered.set()
                await release.wait()
            sdk = _FakeSDKClient()
            created.append(sdk)
            return sdk

    client = _GatedCreateClient()
    get_task = asyncio.create_task(client._get_client())
    await entered.wait()

    await asyncio.wait_for(client.close(), timeout=1.0)
    release.set()
    active = await get_task

    assert len(created) == 2
    assert created[0].closed is True
    assert active is created[1]
    assert active is client._client
    assert active.closed is False

    await client.close()
    assert all(sdk.closed for sdk in created)


def _run_pytest_with_emulator_error(
    tmp_path,
    allow_missing=False,
    module_name="test_s3_client.py",
    live=False,
    backend="s3",
    expected_unavailable=False,
):
    """Run a cloud module through the real collection hook with a saved error."""
    harness_path = os.path.join(os.path.dirname(__file__), "conftest.py")
    script = [
        "import importlib.util",
        f"spec = importlib.util.spec_from_file_location('harness', {harness_path!r})",
        "harness = importlib.util.module_from_spec(spec)",
        "spec.loader.exec_module(harness)",
        f"harness._emulator_errors[{backend!r}] = 'RuntimeError: emulator broke'",
    ]
    if expected_unavailable:
        script.append(
            "harness._expected_unavailable['gs'] = "
            "'gcp-storage-emulator requires Python >= 3.10'"
        )
    script.extend(
        [
            "def pytest_collection_modifyitems(config, items):",
            "    harness.pytest_collection_modifyitems(config, items)",
        ]
    )
    (tmp_path / "conftest.py").write_text("\n".join(script) + "\n")
    (tmp_path / module_name).write_text("def test_placeholder(): pass\n")
    env = os.environ.copy()
    if live:
        env["PANPATH_LIVE"] = "1"
    else:
        env.pop("PANPATH_LIVE", None)
    env.pop("PANPATH_ALLOW_MISSING_EMULATORS", None)
    if allow_missing:
        env["PANPATH_ALLOW_MISSING_EMULATORS"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--no-header", "-o", "addopts="],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
    )


def test_emulator_start_failure_fails_pytest_by_default(tmp_path):
    """A recorded cloud startup error must make the child pytest run fail."""
    result = _run_pytest_with_emulator_error(tmp_path)

    assert result.returncode != 0, result.stdout + result.stderr
    assert "s3" in result.stdout + result.stderr
    assert "RuntimeError: emulator broke" in result.stdout + result.stderr
    assert "PANPATH_ALLOW_MISSING_EMULATORS=1" in result.stdout + result.stderr


def test_emulator_start_failure_can_be_skipped_explicitly(tmp_path):
    """Developers can explicitly permit tests to skip without emulators."""
    result = _run_pytest_with_emulator_error(tmp_path, allow_missing=True)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 skipped" in result.stdout + result.stderr


def test_local_module_is_not_blocked_by_emulator_error(tmp_path):
    """Pure-local modules remain runnable when a cloud emulator is missing."""
    result = _run_pytest_with_emulator_error(
        tmp_path, module_name="test_local.py"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout + result.stderr


def test_live_mode_ignores_recorded_emulator_error(tmp_path):
    """Live mode does not use emulators, even with a recorded startup error."""
    result = _run_pytest_with_emulator_error(tmp_path, live=True)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout + result.stderr


def test_gcs_is_explicitly_unavailable_before_python_310(tmp_path):
    """The Python 3.9 GCS exception is narrow and carries its version reason."""
    result = _run_pytest_with_emulator_error(
        tmp_path,
        module_name="test_gs_client.py",
        backend="gs",
        expected_unavailable=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 skipped" in result.stdout + result.stderr


def test_panpath_local_ignores_client_kwargs():
    """PanPath/LocalPath local construction must not forward client kwargs to PurePath."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        p1 = PanPath("/tmp/x", client=None)
        p2 = PanPath("/tmp/x", async_client=None)
        p3 = PanPath("file:///tmp/x", client=None, async_client=None)
        p4 = LocalPath("/tmp/x", client=None)

    for p in (p1, p2, p3, p4):
        assert isinstance(p, LocalPath)
        assert str(p) == "/tmp/x"


async def test_cloudpath_readlink_local_target_omits_client_kwargs(monkeypatch):
    """CloudPath.readlink/a_readlink must not pass client kwargs for local targets."""

    class _StubSyncClient:
        def __init__(self, target):
            self.target = target

        def readlink(self, path):
            return self.target

    class _StubAsyncClient:
        def __init__(self, target):
            self.target = target

        async def readlink(self, path):
            return self.target

    class _StubCloudPath(CloudPath):
        @classmethod
        def _create_default_client(cls):
            raise NotImplementedError

        @classmethod
        def _create_default_async_client(cls):
            raise NotImplementedError

    calls = []
    real_panpath = PanPath

    def _spy_panpath(*args, **kwargs):
        calls.append((args, kwargs))
        return real_panpath(*args, **kwargs)

    monkeypatch.setattr(cloud_module, "PanPath", _spy_panpath)

    sync_client = _StubSyncClient("/tmp/local_target.txt")
    async_client = _StubAsyncClient("file:///tmp/local_target.txt")
    link = _StubCloudPath("s3://bucket/link", client=sync_client, async_client=async_client)

    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        sync_target = link.readlink()
        async_target = await link.a_readlink()

    assert isinstance(sync_target, LocalPath)
    assert str(sync_target) == "/tmp/local_target.txt"
    assert isinstance(async_target, LocalPath)
    assert str(async_target) == "/tmp/local_target.txt"
    assert calls == [
        (("/tmp/local_target.txt",), {}),
        (("file:///tmp/local_target.txt",), {}),
    ]

    # Cloud targets still preserve client and async_client.
    calls.clear()
    sync_client.target = "s3://bucket/real.txt"
    async_client.target = "s3://bucket/real.txt"
    cloud_sync = link.readlink()
    cloud_async = await link.a_readlink()
    assert str(cloud_sync) == "s3://bucket/real.txt"
    assert str(cloud_async) == "s3://bucket/real.txt"
    assert calls == [
        (("s3://bucket/real.txt",), {"client": sync_client, "async_client": async_client}),
        (("s3://bucket/real.txt",), {"client": sync_client, "async_client": async_client}),
    ]


def _symlink_or_skip(target, link_path):
    """Create a symlink, skipping the test where the platform forbids it."""
    try:
        os.symlink(str(target), str(link_path))
    except (OSError, NotImplementedError) as exc:  # pragma: no cover - platform dependent
        pytest.skip(f"symlinks unavailable: {exc}")


def _files_without_following(root):
    """Regular files under root, never descending into symlinked directories."""
    found = []
    for dirpath, _, filenames in os.walk(root, followlinks=False):
        found.extend(os.path.join(dirpath, name) for name in filenames)
    return sorted(found)


def test_copytree_not_following_preserves_directory_symlinks(tmp_path):
    """follow_symlinks=False must copy the link, not the linked directory."""
    external = tmp_path / "external"
    external.mkdir()
    (external / "secret.txt").write_text("external")

    src = tmp_path / "src"
    (src / "real").mkdir(parents=True)
    (src / "real" / "real.txt").write_text("content")
    _symlink_or_skip(src / "real", src / "linkdir")
    _symlink_or_skip(external, src / "extdir")
    _symlink_or_skip(".", src / "loop")

    dst = tmp_path / "dst"
    result = PanPath(src).copytree(str(dst), follow_symlinks=False)

    assert isinstance(result, LocalPath)
    assert str(result) == str(dst)
    assert os.path.islink(dst / "linkdir")
    assert os.readlink(dst / "linkdir") == os.readlink(src / "linkdir")
    assert os.path.islink(dst / "extdir")
    assert os.readlink(dst / "extdir") == os.readlink(src / "extdir")
    # A self-referential link is copied, not entered, so this cannot recurse.
    assert os.path.islink(dst / "loop")
    assert os.readlink(dst / "loop") == "."
    # Linked directories' contents were not duplicated into dst.
    assert _files_without_following(dst) == [str(dst / "real" / "real.txt")]


def test_copytree_not_following_keeps_relative_directory_symlinks_relative(tmp_path):
    """A relative directory link keeps its exact target after the copy."""
    src = tmp_path / "src"
    (src / "real").mkdir(parents=True)
    (src / "real" / "real.txt").write_text("content")
    (src / "sub").mkdir()
    _symlink_or_skip("real", src / "rellink")
    _symlink_or_skip("../real", src / "sub" / "nested_link")

    dst = tmp_path / "dst"
    PanPath(src).copytree(dst, follow_symlinks=False)

    assert os.path.islink(dst / "rellink")
    assert not os.path.isabs(os.readlink(dst / "rellink"))
    assert os.readlink(dst / "rellink") == "real"
    assert os.path.islink(dst / "sub" / "nested_link")
    assert os.readlink(dst / "sub" / "nested_link") == "../real"


def test_copytree_following_symlinks_copies_directory_contents(tmp_path):
    """The default follow_symlinks=True still materialises linked directories."""
    src = tmp_path / "src"
    (src / "real").mkdir(parents=True)
    (src / "real" / "real.txt").write_text("content")
    _symlink_or_skip(src / "real", src / "linkdir")

    dst = tmp_path / "dst"
    result = PanPath(src).copytree(dst)

    assert isinstance(result, LocalPath)
    assert str(result) == str(dst)
    assert not os.path.islink(dst / "linkdir")
    assert os.path.isdir(dst / "linkdir")
    assert (dst / "linkdir" / "real.txt").read_text() == "content"


def test_copytree_not_following_preserves_file_symlinks(tmp_path):
    """Current behaviour: a file symlink is copied as a link, target unchanged."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "target.txt").write_text("content")
    _symlink_or_skip("target.txt", src / "linkfile")

    dst = tmp_path / "dst"
    PanPath(src).copytree(dst, follow_symlinks=False)

    assert os.path.islink(dst / "linkfile")
    assert os.readlink(dst / "linkfile") == "target.txt"
    assert (dst / "linkfile").read_text() == "content"


async def test_a_copytree_not_following_preserves_directory_symlinks(tmp_path):
    """a_copytree(follow_symlinks=False) must copy the link, not the linked directory."""
    external = tmp_path / "external"
    external.mkdir()
    (external / "secret.txt").write_text("external")

    src = tmp_path / "src"
    (src / "real").mkdir(parents=True)
    (src / "real" / "real.txt").write_text("content")
    _symlink_or_skip(src / "real", src / "linkdir")
    _symlink_or_skip(external, src / "extdir")
    _symlink_or_skip(".", src / "loop")

    dst = tmp_path / "dst"
    result = await PanPath(src).a_copytree(str(dst), follow_symlinks=False)

    assert isinstance(result, LocalPath)
    assert str(result) == str(dst)
    assert os.path.islink(dst / "linkdir")
    assert os.readlink(dst / "linkdir") == os.readlink(src / "linkdir")
    assert os.path.islink(dst / "extdir")
    assert os.readlink(dst / "extdir") == os.readlink(src / "extdir")
    # A self-referential link is copied, not entered, so this cannot recurse.
    assert os.path.islink(dst / "loop")
    assert os.readlink(dst / "loop") == "."
    # Linked directories' contents were not duplicated into dst.
    assert _files_without_following(dst) == [str(dst / "real" / "real.txt")]


async def test_a_copytree_not_following_keeps_relative_directory_symlinks_relative(
    tmp_path,
):
    """A relative directory link keeps its exact target after the async copy."""
    src = tmp_path / "src"
    (src / "real").mkdir(parents=True)
    (src / "real" / "real.txt").write_text("content")
    (src / "sub").mkdir()
    _symlink_or_skip("real", src / "rellink")
    _symlink_or_skip("../real", src / "sub" / "nested_link")

    dst = tmp_path / "dst"
    await PanPath(src).a_copytree(dst, follow_symlinks=False)

    assert os.path.islink(dst / "rellink")
    assert not os.path.isabs(os.readlink(dst / "rellink"))
    assert os.readlink(dst / "rellink") == "real"
    assert os.path.islink(dst / "sub" / "nested_link")
    assert os.readlink(dst / "sub" / "nested_link") == "../real"


async def test_a_copytree_following_symlinks_copies_directory_contents(tmp_path):
    """The default follow_symlinks=True still materialises linked directories."""
    src = tmp_path / "src"
    (src / "real").mkdir(parents=True)
    (src / "real" / "real.txt").write_text("content")
    _symlink_or_skip(src / "real", src / "linkdir")

    dst = tmp_path / "dst"
    result = await PanPath(src).a_copytree(dst)

    assert isinstance(result, LocalPath)
    assert str(result) == str(dst)
    assert not os.path.islink(dst / "linkdir")
    assert os.path.isdir(dst / "linkdir")
    assert (dst / "linkdir" / "real.txt").read_text() == "content"


async def test_a_copytree_not_following_preserves_file_symlinks(tmp_path):
    """A file symlink is copied as a link, target unchanged."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "target.txt").write_text("content")
    _symlink_or_skip("target.txt", src / "linkfile")

    dst = tmp_path / "dst"
    await PanPath(src).a_copytree(dst, follow_symlinks=False)

    assert os.path.islink(dst / "linkfile")
    assert os.readlink(dst / "linkfile") == "target.txt"
    assert (dst / "linkfile").read_text() == "content"


async def test_async_s3_client_fresh_not_reported_closed():
    """Fresh AsyncS3Client SDK client has no sessions yet and must not be treated as closed."""
    from panpath.s3_async_client import AsyncS3Client

    client = AsyncS3Client(
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    try:
        sdk1 = await client._get_client()
        assert client._is_client_closed(sdk1) is False

        sdk2 = await client._get_client()
        sdk3 = await client._get_client()
        assert sdk1 is sdk2 is sdk3
        assert client._is_client_closed(object()) is False
    finally:
        await client.close()

    assert client._is_client_closed(sdk1) is True


def _deny_utime(monkeypatch, predicate=None):
    """Make os.utime raise EPERM, as metadata-restricted FUSE mounts do."""
    real_utime = os.utime

    def deny(path, *args, **kwargs):
        if predicate is None or predicate(path, *args, **kwargs):
            raise PermissionError(errno.EPERM, "Operation not permitted", str(path))
        return real_utime(path, *args, **kwargs)

    monkeypatch.setattr(os, "utime", deny)


def test_copy_tolerates_utime_eperm(tmp_path, monkeypatch):
    """A refused timestamp update must not discard successfully copied data."""
    src = tmp_path / "src.txt"
    src.write_text("payload")
    dst = tmp_path / "dst.txt"

    _deny_utime(monkeypatch)
    result = PanPath(src).copy(dst)

    assert isinstance(result, LocalPath)
    assert str(result) == str(dst)
    assert dst.read_text() == "payload"


def test_copytree_tolerates_utime_eperm(tmp_path, monkeypatch):
    """A multi-directory tree still lands when utime is refused everywhere."""
    src = tmp_path / "src"
    (src / "a").mkdir(parents=True)
    (src / "a" / "one.txt").write_text("one")
    (src / "b").mkdir()
    (src / "b" / "two.txt").write_text("two")
    (src / "root.txt").write_text("root")
    (src / "empty").mkdir()

    dst = tmp_path / "dst"
    _deny_utime(monkeypatch)
    PanPath(src).copytree(dst)

    assert (dst / "root.txt").read_text() == "root"
    assert (dst / "a" / "one.txt").read_text() == "one"
    assert (dst / "b" / "two.txt").read_text() == "two"
    assert (dst / "empty").is_dir()


def test_copy_still_raises_on_write_failure(tmp_path):
    """Tolerating metadata errors must not hide a real data-transfer failure."""
    src = tmp_path / "src.txt"
    src.write_text("payload")

    with pytest.raises(FileNotFoundError):
        PanPath(src).copy(tmp_path / "missing" / "dst.txt")

    with pytest.raises(FileNotFoundError):
        PanPath(tmp_path / "nope.txt").copy(tmp_path / "dst.txt")


def test_copytree_tolerates_utime_eperm_on_directory_symlink(tmp_path, monkeypatch):
    """The directory-symlink copystat branch is best-effort too."""
    src = tmp_path / "src"
    (src / "real").mkdir(parents=True)
    (src / "real" / "real.txt").write_text("content")
    _symlink_or_skip(src / "real", src / "linkdir")

    real_utime = os.utime

    def deny_symlink_utime(path, *args, **kwargs):
        if kwargs.get("follow_symlinks") is False and os.path.islink(str(path)):
            raise PermissionError(errno.EPERM, "Operation not permitted", str(path))
        return real_utime(path, *args, **kwargs)

    # copystat only calls a follow_symlinks-capable function that is registered
    # here; without this it silently substitutes a no-op for the replacement.
    monkeypatch.setattr(os, "utime", deny_symlink_utime)
    monkeypatch.setattr(
        os, "supports_follow_symlinks", os.supports_follow_symlinks | {deny_symlink_utime}
    )

    dst = tmp_path / "dst"
    PanPath(src).copytree(dst, follow_symlinks=False)

    assert os.path.islink(dst / "linkdir")
    assert os.readlink(dst / "linkdir") == os.readlink(src / "linkdir")
    assert (dst / "real" / "real.txt").read_text() == "content"


async def test_a_copytree_tolerates_utime_eperm(tmp_path, monkeypatch):
    """The async tree copy delegates to the same tolerant metadata path."""
    src = tmp_path / "src"
    (src / "a").mkdir(parents=True)
    (src / "a" / "one.txt").write_text("one")
    (src / "root.txt").write_text("root")

    dst = tmp_path / "dst"
    _deny_utime(monkeypatch)
    result = await PanPath(src).a_copytree(dst)

    assert isinstance(result, LocalPath)
    assert str(result) == str(dst)
    assert (dst / "root.txt").read_text() == "root"
    assert (dst / "a" / "one.txt").read_text() == "one"


def test_copy_still_preserves_mtime_when_permitted(tmp_path):
    """Metadata is still applied wherever the filesystem allows it."""
    src = tmp_path / "src.txt"
    src.write_text("payload")
    stamp_ns = 1_600_000_000_000_000_000
    os.utime(src, ns=(stamp_ns, stamp_ns))
    dst = tmp_path / "dst.txt"

    PanPath(src).copy(dst)

    assert dst.stat().st_mtime_ns == stamp_ns
