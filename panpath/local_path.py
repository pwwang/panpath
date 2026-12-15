"""Local filesystem path implementation."""
# pyright: reportPossiblyUnboundVariable=false

import asyncio
import errno
import fnmatch
import os
import re
import shutil
import sys
import threading
from pathlib import Path, PosixPath, WindowsPath
from typing import Any, AsyncGenerator, Callable, Iterator, List, Optional, Tuple, Union
from panpath.base import PanPath
from panpath.cloud import CloudPath
from panpath.exceptions import MissingDependencyError

# Determine the concrete Path class for the current platform
_ConcretePath = WindowsPath if os.name == "nt" else PosixPath

# How many glob matches may be produced ahead of the async consumer.
_GLOB_BUFFER = 16
_GLOB_END = object()

# pathlib's glob changed shape over the supported versions. Each flag below
# selects the running interpreter's behaviour; the measurements behind them
# are recorded in tests/test_audit_fixes.py.
#
# 3.13+: '**' matches zero or more segments and, as the last segment, yields
#        files as well as directories.
# before: '**' is the directory itself plus every real subdirectory, so a
#        trailing '**' yields directories only.
_STARSTAR_MATCHES_FILES = sys.version_info >= (3, 13)
# 3.12+ matches a literal pattern segment against directory entries (so a
# broken symlink matches); before that it calls exists() and follows the link.
_LITERAL_MATCHES_BROKEN_LINKS = sys.version_info >= (3, 12)
# Trailing slashes mean "directories only" from 3.11; before that the parser
# silently drops them.
_TRAILING_SLASH_IS_DIRONLY = sys.version_info >= (3, 11)

# Characters pathlib treats as wildcards. Deliberately not fnmatch's set:
# fnmatch also treats ']' specially, pathlib does not.
_MAGIC = re.compile(r"[*?[]")


def _has_magic(segment: str) -> bool:
    return _MAGIC.search(segment) is not None


def _match_everything(name: str) -> bool:
    return True


def _compile_segment(segment: str, case_sensitive: bool = True) -> Callable[[str], Any]:
    """Compile one path component to a full-match matcher.

    ``fnmatch.translate`` is what pathlib itself compiles, and a directory
    entry name can never contain a path separator, so the extra separator
    handling in newer pathlib's ``glob.translate`` is moot here.
    """
    if segment == "*":
        return _match_everything
    flags = 0 if case_sensitive else re.IGNORECASE
    return re.compile(fnmatch.translate(segment), flags).match


def _subdirs(directory: Path) -> List[Path]:
    """Return the real (non-symlink) subdirectories of ``directory``.

    Only names are collected, and the scandir handle is closed before the
    caller recurses: an open handle per tree level would exhaust file
    descriptors on deep trees (the reason pathlib materialises entries too).
    """
    found: List[Path] = []
    try:
        scandir_it = os.scandir(str(directory))
    except OSError:
        return found
    with scandir_it:
        for entry in scandir_it:
            try:
                if entry.is_dir(follow_symlinks=False):
                    found.append(directory / entry.name)
            except OSError:
                continue
    return found


def _iter_real_dirs(directory: Path) -> Iterator[Path]:
    """Yield ``directory`` and every real (non-symlink) directory below it.

    This is pathlib's definition of what a '**' segment expands to: symlinked
    directories are never entered, which also makes symlink cycles harmless.
    ``directory`` itself is yielded even when it is a symlink, matching
    pathlib's explicit starting point.
    """
    yield directory
    for child in _subdirs(directory):
        yield from _iter_real_dirs(child)


def _iter_entries_recursive(directory: Path) -> Iterator[Path]:
    """Yield ``directory`` and all entries below it, not entering symlinks.

    The 3.13+ definition of a trailing '**': every file and directory, with
    symlinked directories yielded but not descended into.
    """
    yield directory
    children = []
    try:
        scandir_it = os.scandir(str(directory))
    except OSError:
        return
    with scandir_it:
        for entry in scandir_it:
            child = directory / entry.name
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                is_dir = False
            if is_dir:
                children.append(child)
            else:
                yield child
    for child in children:
        yield from _iter_entries_recursive(child)


def _select(
    directory: Path,
    parts: List[str],
    index: int,
    trailing: bool,
    case_sensitive: bool = True,
) -> Iterator["Path"]:
    """Yield paths under ``directory`` matching ``parts[index:]``."""
    part = parts[index]
    last = index == len(parts) - 1

    if part == "**":
        if not last:
            # Zero or more real directories; the rest of the pattern selects
            # from each of them, so 'sub/**/*.txt' also matches directly
            # inside 'sub/'. (Adjacent '**' parts were collapsed beforehand,
            # as pathlib does.)
            for start in _iter_real_dirs(directory):
                yield from _select(start, parts, index + 1, trailing, case_sensitive)
        elif _STARSTAR_MATCHES_FILES:
            if trailing:
                # 3.13+ still honours a trailing slash: directories only.
                for start in _iter_real_dirs(directory):
                    yield start
            else:
                yield from _iter_entries_recursive(directory)
        else:
            for start in _iter_real_dirs(directory):
                yield start
        return

    if _has_magic(part) or not case_sensitive:
        match = _compile_segment(part, case_sensitive)
        # A wildcard in a non-terminal position only descends into
        # directories; note is_dir() follows symlinks, so '*/*.txt' does look
        # inside a symlinked directory, exactly as pathlib's selectors do.
        dir_only = not last or trailing
        try:
            scandir_it = os.scandir(str(directory))
        except OSError:  # missing, or not a directory
            return
        with scandir_it:
            if last:
                for entry in scandir_it:
                    try:
                        if match(entry.name) and (
                            not trailing or entry.is_dir()
                        ):
                            yield directory / entry.name
                    except OSError:
                        continue
                return
            # Collect this level's matching child names, then close the
            # handle before recursing: one open descriptor per tree level
            # would exhaust file descriptors on deep trees.
            children = []
            for entry in scandir_it:
                try:
                    if match(entry.name) and entry.is_dir():
                        children.append(directory / entry.name)
                except OSError:
                    continue
        for child in children:
            yield from _select(child, parts, index + 1, trailing, case_sensitive)
        return

    # Literal name: one stat instead of listing the directory.
    child = directory / part
    try:
        if not last:
            found = child.is_dir()
        elif trailing:
            found = os.path.isdir(child)
        elif _LITERAL_MATCHES_BROKEN_LINKS:
            found = os.path.lexists(child)
        else:
            found = os.path.exists(child)
    except OSError:
        found = False
    if not found:
        return
    if last:
        yield child
    else:
        yield from _select(child, parts, index + 1, trailing, case_sensitive)


def _scandir_glob(
    base: Path,
    pattern: str,
    *,
    case_sensitive: Optional[bool] = None,
) -> Iterator[Path]:
    """Yield ``base``-relative ``pattern`` matches, streaming from ``scandir``.

    Match set and errors are those of ``base.glob(pattern)``; only the order
    (which pathlib leaves unspecified anyway) and the memory profile differ.
    Nothing proportional to the tree size is built: each pattern segment is
    resolved by one ``os.scandir`` pass over one directory, and only the
    directories on the current path are held open.
    """
    if case_sensitive is None:
        case_sensitive = os.name != "nt"
    path = Path(pattern)
    if path.anchor:
        raise NotImplementedError("Non-relative patterns are unsupported")
    # Path() parsing already drops '.' and empty components, as pathlib's
    # glob parsing does; only a pattern of nothing but those is left empty.
    parts = list(path.parts)
    if not parts:
        raise ValueError("Unacceptable pattern: {!r}".format(pattern))
    if not _STARSTAR_MATCHES_FILES and any("**" in part and part != "**" for part in parts):
        # 3.9-3.12 reject '**' embedded in a larger segment; 3.13+ treats it
        # as an ordinary pair of wildcards.
        raise ValueError("Invalid pattern: '**' can only be an entire path component")

    # Consecutive '**' parts match exactly what one does; pathlib collapses
    # them too (and de-duplicates on the versions that do not).
    parts = [part for i, part in enumerate(parts) if part != "**" or i == 0 or parts[i - 1] != "**"]

    trailing = (
        _TRAILING_SLASH_IS_DIRONLY
        and bool(pattern)
        and pattern[-1] in (os.sep, os.altsep or os.sep)
    )

    # pathlib checks the starting point is a directory before selecting; a
    # missing or non-directory base matches nothing, even for '**'.
    try:
        if not base.is_dir():
            return
    except OSError:
        return
    yield from _select(base, parts, 0, trailing, case_sensitive)


try:
    import aiofiles  # type: ignore[import-untyped]
    import aiofiles.os  # type: ignore[import-untyped]

    HAS_AIOFILES = True
except ImportError:
    HAS_AIOFILES = False


# Metadata failures that mean "this filesystem will not let me set metadata"
# rather than "the data transfer failed". Kept in one place so the sync and
# async copy paths cannot disagree.
_COPYSTAT_TOLERATED_ERRNOS = frozenset(
    value
    for value in (
        errno.EPERM,
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
    )
    if value is not None
)


def _copystat_best_effort(
    src: Union[str, "Path"],
    dst: Union[str, "Path"],
    follow_symlinks: bool,
) -> None:
    """Copy metadata from src to dst, forgiving metadata-only refusals.

    ``shutil.copystat`` runs after the file contents have already been
    transferred. Some filesystems -- FUSE mounts such as gcsfuse, and some
    container or network volumes -- permit writes but refuse metadata
    mutations with ``EPERM`` or ``ENOTSUP``/``EOPNOTSUPP``. Because the data
    is already in place, those specific errnos are swallowed and the
    timestamp is best-effort. Every other ``OSError`` -- including ``ENOSPC``,
    ``EACCES`` on a write, and a missing source -- still propagates, since
    forgiving it could leave truncated or missing output. ``EACCES`` is
    deliberately not swallowed: no filesystem was found that permits the data
    write but refuses ``utime`` with it.
    """
    try:
        shutil.copystat(str(src), str(dst), follow_symlinks=follow_symlinks)
    except OSError as exc:
        if exc.errno not in _COPYSTAT_TOLERATED_ERRNOS:
            raise


class LocalPath(_ConcretePath, PanPath):  # type: ignore[valid-type, misc]
    """Local filesystem path (drop-in replacement for pathlib.Path).

    Inherits from the platform-specific concrete path class (PosixPath/WindowsPath)
    and PanPath for full compatibility. The concrete class must come first in MRO
    to ensure proper _flavour attribute inheritance in Python 3.10.
    Includes both sync methods (from Path) and async methods with a_ prefix.
    """

    def __init__(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        """Initialize LocalPath.

        Skip initialization if already initialized (to avoid double-init when created via PanPath
        factory).
        """
        if hasattr(self, "_raw_paths"):
            # Already initialized in __new__, skip
            return
        # Python 3.9-3.11: Path.__new__ fully initializes the object and
        # __init__ is object.__init__, which accepts no arguments.
        # Python 3.12+: PurePath.__new__ only allocates; PurePath.__init__
        # builds _raw_paths from the arguments.
        if sys.version_info >= (3, 12):
            super().__init__(*args)
        elif sys.version_info < (3, 12):
            super().__init__()

    async def a_touch(self, mode: int = 0o666, exist_ok: bool = True) -> None:
        """Create the file if it does not exist or update the modification time (async)."""
        if not HAS_AIOFILES:
            raise MissingDependencyError(
                backend="async local paths",
                package="aiofiles",
                extra="all-async",
            )

        if await self.a_exists() and not exist_ok:
            raise FileExistsError(f"File {self} already exists.")

        async with aiofiles.open(str(self), mode="a"):
            pass
        os.chmod(str(self), mode)

    async def a_rename(self, target: Union[str, "Path"]) -> "PanPath":
        """Rename the file or directory to target.

        Args:
            target: New path

        Returns:
            New path instance
        """
        target_str = str(target)
        if CloudPath._is_cross_storage_op(str(self), target_str):
            if await self.a_is_dir():
                await CloudPath._a_copytree_cross_storage(str(self), target_str)
                await self.a_rmtree()
            else:
                await CloudPath._a_copy_cross_storage(self, target_str)
                await self.a_unlink()
        else:
            if not HAS_AIOFILES:
                raise MissingDependencyError(
                    backend="async local paths",
                    package="aiofiles",
                    extra="all-async",
                )
            await aiofiles.os.rename(str(self), target_str)
        return PanPath(target_str)

    async def a_replace(self, target: Union[str, "Path"]) -> "PanPath":
        """Rename the file or directory to target, overwriting if target exists.

        Args:
            target: New path

        Returns:
            New path instance
        """
        return await self.a_rename(target)

    async def a_resolve(self, strict: bool = False) -> "PanPath":
        """Resolve to an absolute path, following symlinks (async)."""
        # Pure path arithmetic plus at most one readlink; no thread hop needed.
        return self.resolve(strict=strict)

    async def a_copy(self, target: Union[str, "Path"], follow_symlinks: bool = True) -> "PanPath":
        """Copy file to target.

        Can copy between cloud and local paths.

        File contents are always preserved; metadata (timestamps and mode) is
        applied best-effort. A destination filesystem that refuses metadata
        updates with EPERM or ENOTSUP/EOPNOTSUPP does not turn a successful
        data transfer into an error; all other failures propagate.

        Args:
            target: Destination path (can be cloud or local)

        Returns:
            Target path instance
        """

        target_str = str(target)
        # Check if cross-storage operation
        if CloudPath._is_cross_storage_op(str(self), target_str):
            await CloudPath._a_copy_cross_storage(self, target_str, follow_symlinks=follow_symlinks)
        else:
            # The sync local copy is genuinely blocking; keep it off the loop.
            await asyncio.to_thread(
                self._copy_local, target_str, follow_symlinks=follow_symlinks
            )

        return PanPath(target_str)

    async def a_copytree(
        self,
        target: Union[str, "Path"],
        follow_symlinks: bool = True,
    ) -> "PanPath":
        """Recursively copy the directory and all its contents to the target path.

        File contents are always preserved; per-entry metadata (timestamps and
        mode) is applied best-effort. A destination filesystem that refuses
        metadata updates with EPERM or ENOTSUP/EOPNOTSUPP does not turn a
        successful data transfer into an error; all other failures propagate.

        Args:
            target: Destination PanPath to copy to.
            follow_symlinks: If True, copies the contents of symlinks.

        Returns:
            The copied PanPath instance.
        """
        target_str = str(target)

        if CloudPath._is_cross_storage_op(str(self), target_str):
            await CloudPath._a_copytree_cross_storage(
                self,
                target_str,
                follow_symlinks=follow_symlinks,
            )
        else:
            # The sync copytree already preserves symlinks and copystat without
            # following; one thread hop beats a thread hop per entry.
            await asyncio.to_thread(self.copytree, target, follow_symlinks=follow_symlinks)

        return PanPath(target)

    async def a_walk(  # type: ignore[override]
        self,
        top_down: bool = True,
        on_error: Optional[Callable[[OSError], object]] = None,
        follow_symlinks: bool = False,
    ) -> AsyncGenerator[Tuple["LocalPath", List[str], List[str]], None]:
        """Asynchronously walk the directory tree.

        Args:
            top_down: If True, yield directories before their subdirectories.
            on_error: Optional callback invoked with an OSError if scanning fails.
            follow_symlinks: If True, traverse symbolic links to directories.

        Yields:
            Tuples of (dirpath, dirnames, filenames)
        """
        if not HAS_AIOFILES:
            raise MissingDependencyError(
                backend="async local paths",
                package="aiofiles",
                extra="all-async",
            )
        try:
            entries = await aiofiles.os.listdir(str(self))
        except OSError as error:
            if on_error is not None:
                on_error(error)
            return
        dirnames = []
        filenames = []
        for entry in entries:
            path = self / entry
            if follow_symlinks:
                is_dir = await path.a_is_dir()
            else:
                is_dir = not await path.a_is_symlink() and await path.a_is_dir()
            if is_dir:
                dirnames.append(entry)
            else:
                filenames.append(entry)
        if top_down:
            yield (self, dirnames, filenames)
        for dirname in dirnames:
            async for sub in (self / dirname).a_walk(
                top_down=top_down,
                on_error=on_error,
                follow_symlinks=follow_symlinks,
            ):
                yield sub
        if not top_down:
            yield (self, dirnames, filenames)

    async def a_readlink(self) -> "LocalPath":
        """Asynchronously read the target of a symbolic link.

        Returns:
            The path to which the symbolic link points.
        """
        if not HAS_AIOFILES:
            raise MissingDependencyError(
                backend="async local paths",
                package="aiofiles",
                extra="all-async",
            )

        return PanPath(await aiofiles.os.readlink(str(self)))  # type: ignore[return-value]

    async def a_symlink_to(
        self,
        target: Union[str, "Path"],
        target_is_directory: bool = False,
    ) -> None:
        """Asynchronously create a symbolic link pointing to target.

        Args:
            target: The target path the symbolic link points to.
            target_is_directory: Whether the target is a directory.
        """
        if not HAS_AIOFILES:
            raise MissingDependencyError(
                backend="async local paths",
                package="aiofiles",
                extra="all-async",
            )

        await aiofiles.os.symlink(str(target), str(self), target_is_directory=target_is_directory)

    async def a_glob(  # type: ignore[override]
        self,
        pattern: str,
        *,
        case_sensitive: Optional[bool] = None,
    ) -> AsyncGenerator["LocalPath", None]:
        """Asynchronously yield paths matching the glob pattern.

        Args:
            pattern: Glob pattern (relative)

        Yields:
            Matching LocalPath instances
        """
        # No aiofiles gate: this method never calls aiofiles. The scandir walk
        # runs on a worker thread purely to keep the event loop free of
        # blocking syscalls, not because it needs aiofiles.
        if not pattern:
            raise ValueError("Unacceptable pattern: {!r}".format(pattern))

        # Walk in a producer thread that hands matches over one at a time. The
        # semaphore bounds how far the producer may run ahead of the consumer.
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[Any] = asyncio.Queue()
        slots = threading.Semaphore(_GLOB_BUFFER)
        stop = threading.Event()
        errors: List[BaseException] = []

        def _produce() -> None:
            try:
                matches = (
                    _scandir_glob(self, pattern)
                    if case_sensitive is None
                    else _scandir_glob(self, pattern, case_sensitive=case_sensitive)
                )
                try:
                    for match in matches:
                        if stop.is_set():
                            return
                        slots.acquire()
                        if stop.is_set():
                            return
                        try:
                            loop.call_soon_threadsafe(queue.put_nowait, match)
                        except RuntimeError:  # event loop closed
                            return
                finally:
                    # 3.13+ returns a map object, which has no close().
                    close = getattr(matches, "close", None)
                    if close is not None:
                        close()
                if not stop.is_set():
                    loop.call_soon_threadsafe(queue.put_nowait, _GLOB_END)
            except BaseException as exc:
                if not stop.is_set():
                    errors.append(exc)
                    try:
                        loop.call_soon_threadsafe(queue.put_nowait, _GLOB_END)
                    except RuntimeError:  # event loop closed
                        pass

        thread = threading.Thread(target=_produce, name="panpath-a_glob", daemon=True)
        thread.start()
        try:
            while True:
                item = await queue.get()
                slots.release()
                if item is _GLOB_END:
                    if errors:
                        raise errors[0]
                    return
                yield item
        finally:
            stop.set()
            # Wake a producer blocked on slots.acquire() so it observes stop.
            slots.release()

    async def a_rglob(  # type: ignore[override]
        self,
        pattern: str,
        *,
        case_sensitive: Optional[bool] = None,
    ) -> AsyncGenerator["LocalPath", None]:
        """Recursively yield all existing files matching the given pattern.

        Args:
            pattern: Glob pattern (relative)

        Yields:
            Matching LocalPath instances
        """
        # No aiofiles gate: like a_glob, this path never calls aiofiles.
        if not pattern:
            raise ValueError("Unacceptable pattern: {!r}".format(pattern))

        # use a_glob to implement rglob; closing the inner generator on early
        # exit stops its worker thread instead of leaving it walking.
        paths = self.a_glob(f"**/{pattern}", case_sensitive=case_sensitive)
        try:
            async for path in paths:
                yield path
        finally:
            await paths.aclose()

    # Async I/O operations (prefixed with a_)
    async def a_exists(self, *, follow_symlinks: bool = True) -> bool:
        """Check if path exists (async)."""
        if not HAS_AIOFILES:
            raise MissingDependencyError(
                backend="async local paths",
                package="aiofiles",
                extra="all-async",
            )
        if not follow_symlinks:
            return await asyncio.to_thread(os.path.lexists, str(self))
        return await aiofiles.os.path.exists(str(self))  # type: ignore[no-any-return]

    async def a_is_file(self) -> bool:
        """Check if path is a file (async)."""
        if not HAS_AIOFILES:
            raise MissingDependencyError(
                backend="async local paths",
                package="aiofiles",
                extra="all-async",
            )

        return await aiofiles.os.path.isfile(str(self))  # type: ignore[no-any-return]

    async def a_is_dir(self) -> bool:
        """Check if path is a directory (async)."""
        if not HAS_AIOFILES:
            raise MissingDependencyError(
                backend="async local paths",
                package="aiofiles",
                extra="all-async",
            )

        return await aiofiles.os.path.isdir(str(self))  # type: ignore[no-any-return]

    async def a_path_info(self) -> Tuple[bool, bool]:
        """Return ``(exists, is_dir)`` for this path (async)."""
        if not HAS_AIOFILES:
            raise MissingDependencyError(
                backend="async local paths",
                package="aiofiles",
                extra="all-async",
            )

        return (
            await aiofiles.os.path.exists(str(self)),
            await aiofiles.os.path.isdir(str(self)),
        )

    async def a_read_bytes(self) -> bytes:
        """Read file as bytes (async)."""
        if not HAS_AIOFILES:
            raise MissingDependencyError(
                backend="async local paths",
                package="aiofiles",
                extra="all-async",
            )

        async with aiofiles.open(str(self), mode="rb") as f:
            return await f.read()  # type: ignore[no-any-return]

    async def a_read_text(
        self,
        encoding: Optional[str] = None,
        errors: Optional[str] = None,
    ) -> str:
        """Read file as text (async)."""
        if not HAS_AIOFILES:
            raise MissingDependencyError(
                backend="async local paths",
                package="aiofiles",
                extra="all-async",
            )

        async with aiofiles.open(
            str(self), mode="r", encoding=encoding, errors=errors
        ) as f:
            return await f.read()  # type: ignore[no-any-return]

    async def a_write_bytes(self, data: bytes) -> int:
        """Write bytes to file (async)."""
        if not HAS_AIOFILES:
            raise MissingDependencyError(
                backend="async local paths",
                package="aiofiles",
                extra="all-async",
            )

        async with aiofiles.open(str(self), mode="wb") as f:
            return await f.write(data)  # type: ignore[no-any-return]

    async def a_write_text(
        self,
        data: str,
        encoding: Optional[str] = None,
        errors: Optional[str] = None,
        newline: Optional[str] = None,
    ) -> int:
        """Write text to file (async)."""
        if not HAS_AIOFILES:
            raise MissingDependencyError(
                backend="async local paths",
                package="aiofiles",
                extra="all-async",
            )

        async with aiofiles.open(
            str(self),
            mode="w",
            encoding=encoding,
            errors=errors,
            newline=newline,
        ) as f:
            return await f.write(data)  # type: ignore[no-any-return]

    async def a_is_symlink(self) -> bool:
        """Check if path is a symlink (async)."""
        if not HAS_AIOFILES:
            raise MissingDependencyError(
                backend="async local paths",
                package="aiofiles",
                extra="all-async",
            )

        return await aiofiles.os.path.islink(str(self))  # type: ignore[no-any-return]

    async def a_unlink(self, missing_ok: bool = False) -> None:
        """Delete file (async)."""
        if not HAS_AIOFILES:
            raise MissingDependencyError(
                backend="async local paths",
                package="aiofiles",
                extra="all-async",
            )

        try:
            await aiofiles.os.remove(str(self))
        except FileNotFoundError:
            if not missing_ok:
                raise

    async def a_mkdir(
        self,
        mode: int = 0o777,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        """Create directory (async)."""
        if not HAS_AIOFILES:
            raise MissingDependencyError(
                backend="async local paths",
                package="aiofiles",
                extra="all-async",
            )

        if parents:
            await aiofiles.os.makedirs(str(self), mode=mode, exist_ok=exist_ok)
        else:
            try:
                await aiofiles.os.mkdir(str(self), mode=mode)
            except FileExistsError:
                if not exist_ok:
                    raise

    async def a_rmdir(self) -> None:
        """Remove empty directory (async)."""
        if not HAS_AIOFILES:
            raise MissingDependencyError(
                backend="async local paths",
                package="aiofiles",
                extra="all-async",
            )

        await aiofiles.os.rmdir(str(self))

    async def a_rmtree(
        self, ignore_errors: bool = False, onerror: Optional[Any] = None
    ) -> None:
        """Recursively remove directory and its contents (async).

        Args:
            ignore_errors: If True, errors during removal are ignored.
            onerror: Callable that accepts (function, path, excinfo).
        """
        # No aiofiles gate: shutil.rmtree runs in a thread, aiofiles is unused.
        await asyncio.to_thread(
            shutil.rmtree, str(self), ignore_errors=ignore_errors, onerror=onerror
        )

    async def a_iterdir(  # type: ignore[override]
        self,
    ) -> AsyncGenerator["LocalPath", None]:
        """List directory contents (async)."""
        if not HAS_AIOFILES:
            raise MissingDependencyError(
                backend="async local paths",
                package="aiofiles",
                extra="all-async",
            )

        for item in await aiofiles.os.listdir(str(self)):
            yield self / item

    async def a_stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
        """Get file stats (async)."""
        if not HAS_AIOFILES:
            raise MissingDependencyError(
                backend="async local paths",
                package="aiofiles",
                extra="all-async",
            )

        return await aiofiles.os.stat(  # type: ignore[no-any-return]
            str(self),
            follow_symlinks=follow_symlinks,
        )

    def a_open(  # type: ignore[override]
        self,
        mode: str = "r",
        buffering: int = -1,
        encoding: Optional[str] = None,
        errors: Optional[str] = None,
        newline: Optional[str] = None,
    ) -> Any:
        """Open file and return async file handle.

        Returns:
            Async file handle from aiofiles
        """
        if not HAS_AIOFILES:
            raise MissingDependencyError(
                backend="async local paths",
                package="aiofiles",
                extra="all-async",
            )

        return aiofiles.open(
            str(self),
            mode=mode,
            buffering=buffering,
            encoding=encoding,
            errors=errors,
            newline=newline,
        )

    def path_info(self) -> Tuple[bool, bool]:
        """Return ``(exists, is_dir)`` for this path."""
        return os.path.exists(str(self)), os.path.isdir(str(self))

    def rename(self, target: Union[str, "Path"]) -> "PanPath":  # type: ignore[override]
        """Rename the file or directory to target.

        Args:
            target: New path

        Returns:
            New path instance
        """
        target_str = str(target)
        if CloudPath._is_cross_storage_op(str(self), target_str):
            if self.is_dir():
                CloudPath._copytree_cross_storage(self, target_str)
                self.rmtree()
            else:
                CloudPath._copy_cross_storage(self, target_str)
                self.unlink()
        else:
            os.rename(str(self), target_str)

        return PanPath(target_str)

    def _copy_local(self, target: Union[str, "Path"], follow_symlinks: bool = True) -> None:
        """Copy local file contents, then apply metadata best-effort."""
        target_str = str(target)
        shutil.copyfile(str(self), target_str, follow_symlinks=follow_symlinks)
        _copystat_best_effort(str(self), target_str, follow_symlinks)

    def copy(self, target: Union[str, "Path"], follow_symlinks: bool = True) -> "PanPath":
        """Copy file to target.

        Can copy between cloud and local paths.

        File contents are always preserved; metadata (timestamps and mode) is
        applied best-effort. A destination filesystem that refuses metadata
        updates with EPERM or ENOTSUP/EOPNOTSUPP does not turn a successful
        data transfer into an error; all other failures propagate.

        Args:
            target: Destination path (can be cloud or local)
            follow_symlinks: If True, follow symbolic links

        Returns:
            Target path instance
        """
        target_str = str(target)
        if CloudPath._is_cross_storage_op(str(self), target_str):
            CloudPath._copy_cross_storage(self, target_str, follow_symlinks=follow_symlinks)
        else:
            self._copy_local(target, follow_symlinks=follow_symlinks)

        return PanPath(target)

    def copytree(
        self,
        target: Union[str, "Path"],
        follow_symlinks: bool = True,
    ) -> "PanPath":
        """Recursively copy the directory and all its contents to the target path.

        File contents are always preserved; per-entry metadata (timestamps and
        mode) is applied best-effort. A destination filesystem that refuses
        metadata updates with EPERM or ENOTSUP/EOPNOTSUPP does not turn a
        successful data transfer into an error; all other failures propagate.

        Args:
            target: Destination PanPath to copy to.
            follow_symlinks: If True, copies the contents of symlinks.

        Returns:
            The copied PanPath instance.
        """
        target_str = str(target)
        if CloudPath._is_cross_storage_op(str(self), target_str):
            CloudPath._copytree_cross_storage(self, target_str, follow_symlinks=follow_symlinks)
        else:
            target = PanPath(target)

            target.mkdir(parents=True, exist_ok=True)

            for entry in self.iterdir():
                src_path = entry
                dest_path = target / entry.name

                is_dir = src_path.is_dir()
                if is_dir and (follow_symlinks or not src_path.is_symlink()):
                    src_path.copytree(dest_path, follow_symlinks=follow_symlinks)
                elif is_dir:
                    # Preserve directory symlinks verbatim instead of recursing.
                    os.symlink(
                        os.readlink(str(src_path)),
                        str(dest_path),
                        target_is_directory=True,
                    )
                    _copystat_best_effort(
                        str(src_path), str(dest_path), follow_symlinks=False
                    )
                else:
                    src_path.copy(dest_path, follow_symlinks=follow_symlinks)

        return PanPath(target)

    def rmdir(self) -> None:
        """Remove empty directory."""
        os.rmdir(str(self))

    def rmtree(self, ignore_errors: bool = False, onerror: Optional[Any] = None) -> None:
        """Recursively remove directory and its contents.

        Args:
            ignore_errors: If True, errors during removal are ignored.
            onerror: Callable that accepts (function, path, excinfo).
        """
        shutil.rmtree(str(self), ignore_errors=ignore_errors, onerror=onerror)

    # backports, walk is introduced in Python 3.12
    def walk(
        self,
        top_down: bool = True,
        on_error: Optional[Callable[[OSError], object]] = None,
        follow_symlinks: bool = False,
    ) -> Iterator[Tuple["LocalPath", List[str], List[str]]]:
        """Walk the directory tree.

        Args:
            top_down: If True, yield directories before their subdirectories.
            on_error: Optional callback invoked with an OSError if scanning fails.
            follow_symlinks: If True, traverse symbolic links to directories.

        Yields:
            Tuples of (dirpath, dirnames, filenames)
        """
        if sys.version_info >= (3, 12):
            yield from Path.walk(
                self,
                top_down=top_down,
                on_error=on_error,
                follow_symlinks=follow_symlinks,
            )
            return
        elif sys.version_info < (3, 12):
            paths: List[Union["LocalPath", Tuple["LocalPath", List[str], List[str]]]] = [self]

            while paths:
                path = paths.pop()
                if isinstance(path, tuple):
                    yield path
                    continue

                try:
                    scandir_it = os.scandir(str(path))
                except OSError as error:
                    if on_error is not None:
                        on_error(error)
                    continue

                with scandir_it:
                    dirnames: List[str] = []
                    filenames: List[str] = []
                    for entry in scandir_it:
                        try:
                            is_dir = entry.is_dir(follow_symlinks=follow_symlinks)
                        except OSError:
                            is_dir = False

                        if is_dir:
                            dirnames.append(entry.name)
                        else:
                            filenames.append(entry.name)

                if top_down:
                    yield path, dirnames, filenames
                else:
                    paths.append((path, dirnames, filenames))

                paths.extend(path / d for d in reversed(dirnames))
