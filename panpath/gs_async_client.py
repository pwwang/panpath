"""Async Google Cloud Storage client implementation."""

from __future__ import annotations

import asyncio
import datetime
import os
import sys
from typing import TYPE_CHECKING, Any, AsyncGenerator, Optional, Tuple, Union, cast

from panpath._path_probe import classify_listed_names
from panpath.clients import AsyncClient, AsyncFileHandle
from panpath.exceptions import MissingDependencyError, NoStatError

if TYPE_CHECKING:
    from gcloud.aio.storage import Storage
    from gcloud.aio.storage.storage import ResponseError  # type: ignore[attr-defined]

try:
    # Monkey-patch SCOPES before importing Storage
    # Must patch the actual storage module, not the package __init__
    import gcloud.aio.storage.storage as _storage_module

    _storage_module.SCOPES = [
        # We need full control to update metadata
        "https://www.googleapis.com/auth/devstorage.full_control",
    ]

    from gcloud.aio.storage import Storage
    from gcloud.aio.storage.storage import ResponseError  # type: ignore[attr-defined]

    HAS_GCLOUD_AIO = True
except ImportError:
    HAS_GCLOUD_AIO = False
    ResponseError = Exception  # type: ignore[misc, assignment, unused-ignore]


# GCS rewrites a large object over several POSTs, and gcloud-aio applies the
# timeout to each one. Its 10s default aborts rewrites that are still making
# progress, so give each POST room and cap how much it may rewrite.
GCS_COPY_TIMEOUT = 600
GCS_COPY_MAX_BYTES_PER_CALL = 64 * 1024 * 1024


def _parse_iso_timestamp(value: Optional[str]) -> Optional[float]:
    """Parse an ISO-8601 timestamp string into POSIX seconds."""
    if not value:
        return None
    return datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _map_response_error(exception: ResponseError, path: str) -> Optional[OSError]:
    """Map GCS HTTP error statuses to standard OS exceptions."""
    status = getattr(exception, "status", None)
    if status is None:
        return None
    if status == 404:
        return FileNotFoundError(f"GCS blob not found: {path}")
    if status in (401, 403):
        return PermissionError(f"GCS access denied: {path}")
    return None


class AsyncGSClient(AsyncClient):
    """Asynchronous Google Cloud Storage client implementation."""

    prefix = ("gs",)
    symlink_target_metaname = "gcsfuse_symlink_target"

    def __init__(self, **kwargs: Any):
        """Initialize async GCS client.

        Args:
            **kwargs: Additional arguments
        """
        if not HAS_GCLOUD_AIO:
            raise MissingDependencyError(
                backend="async Google Cloud Storage",
                package="gcloud-aio-storage",
                extra="async-gs",
            )
        super().__init__()
        self._kwargs = kwargs

    async def _create_client(self) -> Storage:
        """Create a new gcloud-aio Storage client."""
        return Storage(**self._kwargs)

    def _is_client_closed(self, client: Any) -> bool:
        try:
            return bool(client.session.session.closed)
        except (AttributeError, RuntimeError):  # pragma: no cover
            return True

    async def _get_client(self) -> Storage:
        """Get or create shared storage client for the AsyncGSClient."""
        return cast("Storage", await super()._get_client())

    async def exists(self, path: str) -> bool:
        """Check if GCS blob exists."""
        storage = await self._get_client()
        bucket_name, blob_name = self.__class__._parse_path(path)
        if not blob_name:
            # check if the bucket exists
            try:
                await storage.get_bucket_metadata(bucket_name + "/")
                return True
            except Exception:  # pragma: no cover
                return False

        try:
            await storage.download_metadata(bucket_name, blob_name)
            return True
        except Exception:
            if blob_name.endswith("/"):
                return False
            try:
                await storage.download_metadata(bucket_name, f"{blob_name}/")
                return True
            except Exception:
                return False

    async def read_bytes(self, path: str) -> bytes:
        """Read GCS blob as bytes."""
        storage = await self._get_client()
        bucket_name, blob_name = self.__class__._parse_path(path)

        try:
            data = await storage.download(bucket_name, blob_name)
            return data
        except ResponseError as e:
            mapped = _map_response_error(e, path)
            if mapped is not None:
                raise mapped from e
            raise

    async def write_bytes(  # type: ignore[override]
        self,
        path: str,
        data: bytes,
    ) -> None:
        """Write bytes to GCS blob."""
        storage = await self._get_client()
        bucket_name, blob_name = self.__class__._parse_path(path)
        await storage.upload(bucket_name, blob_name, data)

    async def delete(self, path: str) -> None:
        """Delete GCS blob."""
        storage = await self._get_client()
        bucket_name, blob_name = self.__class__._parse_path(path)

        if await self.is_dir(path):
            raise IsADirectoryError(f"Path is a directory: {path}")

        try:
            await storage.delete(bucket_name, blob_name)
        except ResponseError as e:
            mapped = _map_response_error(e, path)
            if mapped is not None:
                raise mapped from e
            raise

    async def _iter_list_pages(
        self,
        bucket_name: str,
        params: Optional[dict[str, Any]] = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Iterate through paginated GCS ``list_objects`` responses."""
        storage = await self._get_client()
        page_params: dict[str, Any] = dict(params) if params else {}
        while True:
            response = await storage.list_objects(bucket_name, params=page_params)
            yield response
            next_token = response.get("nextPageToken")
            if not next_token:
                break
            page_params["pageToken"] = next_token

    async def list_dir(self, path: str) -> list[str]:
        """List GCS blobs with prefix."""
        bucket_name, prefix = self.__class__._parse_path(path)

        if prefix and not prefix.endswith("/"):
            prefix += "/"

        results = []
        seen: set[str] = set()
        try:
            async for blobs in self._iter_list_pages(
                bucket_name, params={"prefix": prefix, "delimiter": "/"}
            ):
                # Add prefixes (directories)
                for prefix_item in blobs.get("prefixes", []):
                    entry = f"{self.prefix[0]}://{bucket_name}/{prefix_item.rstrip('/')}"
                    if entry not in seen:
                        seen.add(entry)
                        results.append(entry)

                # Add items (files)
                for item in blobs.get("items", []):
                    name = item["name"]
                    if name != prefix:
                        entry = f"{self.prefix[0]}://{bucket_name}/{name}"
                        if entry not in seen:
                            seen.add(entry)
                            results.append(entry)

        except Exception:  # pragma: no cover
            pass

        return results

    async def list_dir_details(self, path: str) -> list[tuple[str, bool, Optional[os.stat_result]]]:
        """List GCS entries with ``(uri, is_dir, stat_result)`` from a single paginated listing."""
        bucket_name, prefix = self.__class__._parse_path(path)
        if prefix and not prefix.endswith("/"):
            prefix += "/"

        results: list[tuple[str, bool, Optional[os.stat_result]]] = []
        seen: set[str] = set()
        try:
            async for blobs in self._iter_list_pages(
                bucket_name, params={"prefix": prefix, "delimiter": "/"}
            ):
                for prefix_item in blobs.get("prefixes", []):
                    entry = f"{self.prefix[0]}://{bucket_name}/{prefix_item.rstrip('/')}"
                    if entry not in seen:
                        seen.add(entry)
                        results.append((entry, True, None))

                for item in blobs.get("items", []):
                    name = item["name"]
                    if name == prefix:
                        continue
                    is_dir = name.endswith("/")
                    clean_name = name.rstrip("/") if is_dir else name
                    entry = f"{self.prefix[0]}://{bucket_name}/{clean_name}"
                    if entry in seen:
                        continue
                    seen.add(entry)
                    mtime = _parse_iso_timestamp(item.get("updated"))
                    ctime = _parse_iso_timestamp(item.get("timeCreated"))
                    st = os.stat_result(
                        (  # type: ignore[arg-type]
                            None,
                            None,
                            f"{self.prefix[0]}://",
                            None,
                            None,
                            None,
                            int(item.get("size", 0)),
                            mtime,
                            mtime,
                            ctime,
                        )
                    )
                    results.append((entry, is_dir, st))
        except Exception:  # pragma: no cover
            pass

        return results

    async def is_dir(self, path: str) -> bool:
        """Check if GCS path is a directory."""
        storage = await self._get_client()
        bucket_name, blob_name = self.__class__._parse_path(path)
        if not blob_name and await self.exists(path):
            return True

        blob_name = blob_name if blob_name.endswith("/") else blob_name + "/"
        try:
            # First check if directory marker exists
            await storage.download_metadata(bucket_name, blob_name)
            return True
        except Exception:
            # If no marker, check if any objects exist with this prefix
            try:
                response = await storage.list_objects(
                    bucket_name,
                    params={"prefix": blob_name, "maxResults": 1},  # type: ignore[dict-item]
                )
                return len(response.get("items", [])) > 0
            except Exception:  # pragma: no cover
                return False

    async def is_file(self, path: str) -> bool:
        """Check if GCS path is a file."""
        return not await self.is_dir(path) and await self.exists(path)

    async def path_info(self, path: str) -> Tuple[bool, bool]:
        """Return ``(exists, is_dir)`` for a GCS path from one listing request."""
        bucket_name, blob_name = self.__class__._parse_path(path)
        key = blob_name.rstrip("/")
        if not key:
            return (True, True) if await self.exists(path) else (False, False)

        storage = await self._get_client()
        try:
            response = await storage.list_objects(
                bucket_name,
                params={"prefix": key, "maxResults": 3},  # type: ignore[dict-item]
            )
        except Exception:  # pragma: no cover - matches exists()/is_dir()
            return False, False
        return classify_listed_names(
            (item["name"] for item in response.get("items", [])),
            key,
        )

    async def stat(self, path: str) -> os.stat_result:
        """Get GCS blob metadata."""
        storage = await self._get_client()
        bucket_name, blob_name = self.__class__._parse_path(path)

        metadata = None
        try:
            metadata = await storage.download_metadata(bucket_name, blob_name)
        except Exception as e:
            if blob_name.endswith("/"):  # pragma: no cover
                raise NoStatError(str(path)) from e
            try:
                metadata = await storage.download_metadata(bucket_name, f"{blob_name}/")
            except Exception:
                raise NoStatError(str(path)) from e

        if not metadata:  # pragma: no cover
            raise NoStatError(str(path))

        ctime = _parse_iso_timestamp(metadata.get("timeCreated"))
        mtime = _parse_iso_timestamp(metadata.get("updated"))
        return os.stat_result(
            (  # type: ignore[arg-type]
                None,  # mode
                None,  # ino
                f"{self.prefix[0]}://",  # dev,
                None,  # nlink,
                None,  # uid,
                None,  # gid,
                int(metadata.get("size", 0)),  # size,
                # atime
                mtime,
                # mtime
                mtime,
                # ctime
                ctime,
            )
        )

    def open(
        self,
        path: str,
        mode: str = "r",
        encoding: Optional[str] = None,
        **kwargs: Any,
    ) -> "GSAsyncFileHandle":
        """Open GCS blob and return async file handle with streaming support.

        Args:
            path: GCS path (gs://bucket/blob)
            mode: File mode ('r', 'w', 'rb', 'wb', 'a', 'ab')
            encoding: Text encoding (for text modes)
            **kwargs: Additional arguments (chunk_size, upload_warning_threshold,
                upload_interval supported)

        Returns:
            GSAsyncFileHandle with streaming support
        """
        if mode not in ("r", "rb", "w", "wb", "a", "ab"):
            raise ValueError(f"Unsupported mode '{mode}'. Use 'r', 'rb', 'w', 'wb', 'a', or 'ab'.")

        bucket_name, blob_name = self.__class__._parse_path(path)
        return GSAsyncFileHandle(
            client_factory=self._get_client,
            bucket=bucket_name,
            blob=blob_name,
            prefix=self.prefix[0],
            mode=mode,
            encoding=encoding,
            **kwargs,
        )

    async def mkdir(self, path: str, parents: bool = False, exist_ok: bool = False) -> None:
        """Create a directory marker (empty blob with trailing slash).

        Args:
            path: GCS path (gs://bucket/path)
            parents: If True, create parent directories as needed
            exist_ok: If True, don't raise error if directory already exists
        """
        bucket_name, blob_name = self.__class__._parse_path(path)

        # Ensure path ends with / for directory marker
        if blob_name and not blob_name.endswith("/"):
            blob_name += "/"

        # Check if it already exists
        if await self.exists(f"{self.prefix[0]}://{bucket_name}/{blob_name}"):
            if not exist_ok:
                raise FileExistsError(f"Directory already exists: {path}")
            return

        # check parents
        if blob_name:  # not bucket root
            parent_path = "/".join(blob_name.rstrip("/").split("/")[:-1])
            if parent_path:
                parent_exists = await self.exists(
                    f"{self.prefix[0]}://{bucket_name}/{parent_path}/"
                )
                if not parent_exists:
                    if not parents:
                        raise FileNotFoundError(f"Parent directory does not exist: {path}")
                    # Create parent directories recursively
                    await self.mkdir(
                        f"{self.prefix[0]}://{bucket_name}/{parent_path}/",
                        parents=True,
                        exist_ok=True,
                    )

        # Create empty directory marker
        storage = await self._get_client()
        await storage.upload(bucket_name, blob_name, b"")

    async def get_metadata(self, path: str) -> dict[str, str]:
        """Get blob metadata.

        Args:
            path: GCS path

        Returns:
            Dictionary of metadata key-value pairs
        """
        bucket_name, blob_name = self.__class__._parse_path(path)
        storage = await self._get_client()

        # Get object metadata
        return await storage.download_metadata(bucket_name, blob_name)

    async def set_metadata(self, path: str, metadata: dict[str, str]) -> None:
        """Set blob metadata.

        Args:
            path: GCS path
            metadata: Dictionary of metadata key-value pairs
        """
        bucket_name, blob_name = self.__class__._parse_path(path)
        storage = await self._get_client()

        # Update metadata using patch
        metadata = {"metadata": metadata}  # type: ignore[dict-item]
        await storage.patch_metadata(bucket_name, blob_name, metadata=metadata)

    async def readlink(self, path: str) -> str:
        """Read symlink target from metadata.

        Args:
            path: GCS path

        Returns:
            Symlink target path
        """
        metadata = await self.get_metadata(path)
        target = metadata.get("metadata", {}).get(  # type: ignore[union-attr, call-overload]
            self.__class__.symlink_target_metaname,
            None,
        )
        if not target:
            raise ValueError(f"Not a symlink: {path!r}")

        if any(target.startswith(f"{prefix}://") for prefix in self.__class__.prefix):
            return target  # type: ignore[no-any-return]

        # relative path - construct full path
        path = path.rstrip("/").rsplit("/", 1)[0]
        return f"{path}/{target}"

    async def symlink_to(self, path: str, target: str) -> None:
        """Create symlink by storing target in metadata.

        Args:
            path: GCS path for the symlink
            target: Target path the symlink should point to
        """
        bucket_name, blob_name = self.__class__._parse_path(path)
        storage = await self._get_client()

        # Create empty blob first
        await storage.upload(bucket_name, blob_name, b"")

        # Then set the symlink metadata
        await self.set_metadata(path, {self.__class__.symlink_target_metaname: target})

    async def glob(  # type: ignore[override]
        self,
        path: str,
        pattern: str,
    ) -> AsyncGenerator[str, None]:
        """Glob for files matching pattern.

        Args:
            path: Base GCS path
            pattern: Glob pattern (e.g., "*.txt", "**/*.py")

        Returns:
            List of matching PanPath objects or strings
        """
        from fnmatch import fnmatch

        bucket_name, prefix = self.__class__._parse_path(path)

        # Handle recursive patterns
        if "**" in pattern:
            # Recursive search - list all blobs under prefix
            blob_prefix = prefix if prefix else None
            # Extract the pattern part after **
            pattern_parts = pattern.split("**/")
            if len(pattern_parts) > 1:
                file_pattern = pattern_parts[-1]
            else:
                file_pattern = "*"

            async for response in self._iter_list_pages(
                bucket_name, params={"prefix": blob_prefix} if blob_prefix else {}
            ):
                for item in response.get("items", []):
                    blob_name = item["name"]
                    if fnmatch(blob_name, f"*{file_pattern}"):
                        yield f"{self.prefix[0]}://{bucket_name}/{blob_name}"
        else:
            # Non-recursive - list blobs with delimiter
            blob_prefix = f"{prefix}/" if prefix and not prefix.endswith("/") else prefix
            params = (
                {"prefix": blob_prefix, "delimiter": "/"} if blob_prefix else {"delimiter": "/"}
            )
            async for response in self._iter_list_pages(bucket_name, params=params):
                for item in response.get("items", []):
                    blob_name = item["name"]
                    if fnmatch(blob_name, f"{blob_prefix}{pattern}"):
                        yield f"{self.prefix[0]}://{bucket_name}/{blob_name}"

    async def walk(  # type: ignore[override]
        self,
        path: str,
    ) -> AsyncGenerator[tuple[str, list[str], list[str]], None]:
        """Walk directory tree.

        Args:
            path: Base GCS path

        Yields:
            Tuples of (dirpath, dirnames, filenames)
        """

        bucket_name, blob_prefix = self.__class__._parse_path(path)

        # List all blobs under prefix
        prefix = blob_prefix if blob_prefix else ""
        if prefix and not prefix.endswith("/"):
            prefix += "/"

        items: list[dict[str, Any]] = []
        async for response in self._iter_list_pages(
            bucket_name, params={"prefix": prefix} if prefix else {}
        ):
            items.extend(response.get("items", []))

        # Organize into directory structure
        dirs: dict[str, tuple[set[str], set[str]]] = {}  # dirpath -> (subdirs, files)

        for item in items:
            blob_name = item["name"]
            # Get relative path from prefix
            rel_path = blob_name[len(prefix) :] if prefix else blob_name

            # Split into directory and filename
            parts = rel_path.split("/")
            if len(parts) == 1:
                # File in root
                if path not in dirs:
                    dirs[path] = (set(), set())
                if parts[0]:  # Skip empty strings
                    dirs[path][1].add(parts[0])
            else:
                # File in subdirectory
                # First, ensure root directory exists and add the first subdir to it
                if path not in dirs:  # pragma: no cover
                    dirs[path] = (set(), set())
                if parts[0]:  # Add first-level subdirectory to root
                    dirs[path][0].add(parts[0])

                # Process all intermediate directories
                for i in range(len(parts) - 1):
                    dir_path = (
                        f"{path}/" + "/".join(parts[: i + 1]) if path else "/".join(parts[: i + 1])
                    )
                    if dir_path not in dirs:
                        dirs[dir_path] = (set(), set())

                    # Add subdirectory if not last part
                    if i < len(parts) - 2:
                        dirs[dir_path][0].add(parts[i + 1])

                # Add file to its parent directory
                parent_dir = f"{path}/" + "/".join(parts[:-1]) if path else "/".join(parts[:-1])
                if parent_dir not in dirs:  # pragma: no cover
                    dirs[parent_dir] = (set(), set())
                if parts[-1]:  # Skip empty strings
                    dirs[parent_dir][1].add(parts[-1])

        # Yield each directory tuple
        for d, (subdirs, files) in sorted(dirs.items()):
            yield (d, sorted(subdirs), sorted(filter(None, files)))

    async def touch(
        self,
        path: str,
        exist_ok: bool = True,
    ) -> None:
        """Create an empty file if it does not exist.

        Leaves existing files untouched when exist_ok is True.

        Args:
            path: GCS path
            exist_ok: If False, raise FileExistsError if file exists
        """
        if await self.exists(path):
            if not exist_ok:
                raise FileExistsError(f"File already exists: {path}")
            return

        bucket_name, blob_name = self.__class__._parse_path(path)
        storage = await self._get_client()
        await storage.upload(bucket_name, blob_name, b"")

    async def _destination_matches_source(
        self,
        storage: Storage,
        src_bucket: str,
        src_blob: str,
        tgt_bucket: str,
        tgt_blob: str,
    ) -> bool:
        """Check whether a timed-out copy still produced the complete object."""
        try:
            src_meta = await storage.download_metadata(src_bucket, src_blob)
            tgt_meta = await storage.download_metadata(tgt_bucket, tgt_blob)
        except Exception:
            return False
        src_size = src_meta.get("size")
        tgt_size = tgt_meta.get("size")
        if src_size is None or tgt_size is None:
            return False
        return int(tgt_size) == int(src_size)

    async def _copy_blob_server_side(
        self,
        storage: Storage,
        src: str,
        src_bucket: str,
        src_blob: str,
        tgt_bucket: str,
        tgt_blob: str,
    ) -> None:
        """Copy a GCS object using server-side rewriteTo, falling back only if unsupported."""
        copy_fn = getattr(storage, "copy", None)
        if copy_fn is not None:
            try:
                await copy_fn(
                    src_bucket,
                    src_blob,
                    tgt_bucket,
                    new_name=tgt_blob,
                    params={
                        "maxBytesRewrittenPerCall": str(GCS_COPY_MAX_BYTES_PER_CALL)
                    },
                    timeout=GCS_COPY_TIMEOUT,
                )
                return
            except (asyncio.TimeoutError, TimeoutError) as e:
                # GCS may finish the rewrite after the client gives up.
                if await self._destination_matches_source(
                    storage, src_bucket, src_blob, tgt_bucket, tgt_blob
                ):
                    return
                raise TimeoutError(
                    f"GCS copy of {src} timed out after {GCS_COPY_TIMEOUT}s"
                ) from e
            except Exception as e:
                status = getattr(e, "status", None)
                if status not in (405, 501):
                    mapped = _map_response_error(cast("ResponseError", e), src)
                    if mapped is not None:
                        raise mapped from e
                    raise

        try:
            data = await storage.download(
                src_bucket, src_blob, timeout=GCS_COPY_TIMEOUT
            )
        except (asyncio.TimeoutError, TimeoutError) as e:
            raise TimeoutError(
                f"GCS copy of {src} timed out after {GCS_COPY_TIMEOUT}s"
            ) from e
        except Exception as e:
            mapped = _map_response_error(cast("ResponseError", e), src)
            if mapped is not None:
                raise mapped from e
            raise
        await storage.upload(
            tgt_bucket, tgt_blob, data, timeout=GCS_COPY_TIMEOUT
        )

    async def rename(self, src: str, dst: str) -> None:
        """Rename/move file.

        Args:
            src: Source GCS path
            dst: Target GCS path
        """
        src_bucket_name, src_blob_name = self.__class__._parse_path(src)
        tgt_bucket_name, tgt_blob_name = self.__class__._parse_path(dst)

        storage = await self._get_client()
        await self._copy_blob_server_side(
            storage,
            src,
            src_bucket_name,
            src_blob_name,
            tgt_bucket_name,
            tgt_blob_name,
        )

        # Delete source
        await storage.delete(src_bucket_name, src_blob_name)

    async def rmdir(self, path: str) -> None:
        """Remove directory marker.

        Args:
            path: GCS path
        """
        bucket_name, blob_name = self.__class__._parse_path(path)

        # Ensure path ends with / for directory marker
        if blob_name and not blob_name.endswith("/"):
            blob_name += "/"

        # Check if it is empty
        if await self.is_dir(path) and await self.list_dir(path):
            raise OSError(f"Directory not empty: {path}")

        storage = await self._get_client()

        try:
            await storage.delete(bucket_name, blob_name)
        except Exception:
            raise FileNotFoundError(f"Directory not found: {path}")

    async def rmtree(
        self, path: str, ignore_errors: bool = False, onerror: Optional[Any] = None
    ) -> None:
        """Remove directory and all its contents recursively.

        Args:
            path: GCS path
            ignore_errors: If True, errors are ignored
            onerror: Callable that accepts (function, path, excinfo)
        """
        if not await self.exists(path) and not await self.is_dir(path):
            if ignore_errors:
                return
            else:
                raise FileNotFoundError(f"Path not found: {path}")

        if not await self.is_dir(path):
            if ignore_errors:
                return
            else:
                raise NotADirectoryError(f"Path is not a directory: {path}")

        bucket_name, prefix = self.__class__._parse_path(path)

        # Ensure prefix ends with / for directory listing
        if prefix and not prefix.endswith("/"):
            prefix += "/"

        delete_fn = None
        try:
            storage = await self._get_client()

            # List all blobs with this prefix across all pages
            blob_names: list[str] = []
            async for page in self._iter_list_pages(bucket_name, params={"prefix": prefix}):
                blob_names.extend(item["name"] for item in page.get("items", []))

            # Delete all blobs with bounded concurrency
            sem = asyncio.Semaphore(16)

            async def _delete_one(name: str) -> None:
                async with sem:
                    await storage.delete(bucket_name, name)

            async def _delete_fn() -> None:
                if blob_names:
                    await asyncio.gather(*(_delete_one(name) for name in blob_names))

            delete_fn = _delete_fn
            await delete_fn()
        except Exception:  # pragma: no cover
            if ignore_errors:
                return
            if onerror is not None:
                onerror(delete_fn, path, sys.exc_info())
            else:
                raise

    async def copy(self, src: str, dst: str, follow_symlinks: bool = True) -> None:
        """Copy file to target.

        Args:
            src: Source GCS path
            dst: Target GCS path
            follow_symlinks: If False, symlinks are copied as symlinks (not dereferenced)
        """
        if not await self.exists(src):
            raise FileNotFoundError(f"Source not found: {src}")

        if follow_symlinks and await self.is_symlink(src):
            src = await self.readlink(src)

        if await self.is_dir(src):
            raise IsADirectoryError(f"Source is a directory: {src}")

        src_bucket_name, src_blob_name = self.__class__._parse_path(src)
        tgt_bucket_name, tgt_blob_name = self.__class__._parse_path(dst)

        storage = await self._get_client()
        await self._copy_blob_server_side(
            storage,
            src,
            src_bucket_name,
            src_blob_name,
            tgt_bucket_name,
            tgt_blob_name,
        )

    async def copytree(self, src: str, dst: str, follow_symlinks: bool = True) -> None:
        """Copy directory tree to target recursively.

        Args:
            src: Source GCS path
            dst: Target GCS path
            follow_symlinks: If False, symlinks are copied as symlinks (not dereferenced)
        """
        if not await self.exists(src) and not await self.is_dir(src):
            raise FileNotFoundError(f"Source not found: {src}")

        if follow_symlinks and await self.is_symlink(src):
            src = await self.readlink(src)

        if not await self.is_dir(src):
            raise NotADirectoryError(f"Source is not a directory: {src}")

        src_bucket_name, src_prefix = self.__class__._parse_path(src)
        tgt_bucket_name, tgt_prefix = self.__class__._parse_path(dst)

        # Ensure prefixes end with / for directory operations
        if src_prefix and not src_prefix.endswith("/"):
            src_prefix += "/"
        if tgt_prefix and not tgt_prefix.endswith("/"):
            tgt_prefix += "/"

        storage = await self._get_client()
        src_blob_names: list[str] = []
        async for page in self._iter_list_pages(src_bucket_name, params={"prefix": src_prefix}):
            src_blob_names.extend(item["name"] for item in page.get("items", []))

        sem = asyncio.Semaphore(16)

        async def _copy_one(src_blob_name: str) -> None:
            rel_path = src_blob_name[len(src_prefix) :]
            tgt_blob_name = tgt_prefix + rel_path
            async with sem:
                await self._copy_blob_server_side(
                    storage,
                    f"{self.prefix[0]}://{src_bucket_name}/{src_blob_name}",
                    src_bucket_name,
                    src_blob_name,
                    tgt_bucket_name,
                    tgt_blob_name,
                )

        if src_blob_names:
            await asyncio.gather(*(_copy_one(name) for name in src_blob_names))


class _EmptyGSStream:
    """Empty stream returned when a range request starts at or past EOF."""

    async def read(self, size: int = -1) -> bytes:
        return b""


class GSAsyncFileHandle(AsyncFileHandle):
    """Async file handle for GCS with chunked streaming support.

    Uses range requests for reading to avoid loading entire blobs.
    """

    async def _create_stream(self):  # type: ignore[no-untyped-def]
        """Create a GSAsyncReadStream for this file handle."""
        return await self._client.download_stream(  # type: ignore[union-attr]
            self._bucket,
            self._blob,
        )

    async def _create_stream_at(self, offset: int = 0):  # type: ignore[no-untyped-def]
        """Create a ranged GSAsyncReadStream starting at ``offset`` bytes."""
        if offset <= 0:
            return await self._create_stream()  # type: ignore[no-untyped-call]
        try:
            return await self._client.download_stream(  # type: ignore[union-attr]
                self._bucket,
                self._blob,
                headers={"Range": f"bytes={offset}-"},
            )
        except Exception as e:
            if getattr(e, "status", None) == 416:
                self._eof = True
                return _EmptyGSStream()
            raise

    @classmethod
    def _exception_as_filenotfound(cls, exception: Exception) -> bool:
        """Check if exception indicates blob does not exist."""
        status = getattr(exception, "status", None)
        if status is not None:
            return bool(status == 404)
        return False

    async def _upload(self, data: Union[str, bytes]) -> None:
        """Upload data to GCS blob using append semantics.

        This method appends data using GCS compose.
        For 'w' mode on first write, it overwrites. Subsequently it appends.
        For 'a' mode, it always appends.

        Args:
            data: Data to upload
                (will be appended to existing content after first write)
        """
        if isinstance(data, str):
            data = data.encode(self._encoding)

        storage: Storage = self._client  # type: ignore[assignment]

        # For 'w' mode on first write, overwrite existing content
        if self._first_write and not self._is_append:
            self._first_write = False
            # Simple overwrite
            await storage.upload(self._bucket, self._blob, data)
            return

        self._first_write = False

        # For subsequent writes or append mode, use compose to append
        # Check if the original blob exists
        try:
            await storage.download_metadata(self._bucket, self._blob)
            blob_exists = True
        except Exception:
            blob_exists = False

        if not blob_exists:
            # If blob doesn't exist, just upload the new data
            await storage.upload(self._bucket, self._blob, data)
        else:
            # Upload new data to a temporary blob
            # Use upload count to ensure unique temp blob names across multiple flushes
            temp_blob = f"{self._blob}.tmp.{os.getpid()}.{self._upload_count}"
            await storage.upload(
                self._bucket,
                temp_blob,
                data,
            )

            try:
                # Use compose API to concatenate original + new data
                await storage.compose(
                    bucket=self._bucket,
                    object_name=self._blob,
                    source_object_names=[self._blob, temp_blob],
                )
            except Exception as e:  # pragma: no cover
                raise IOError(f"Failed to append data to GCS blob: {self._blob}") from e
            finally:
                # Clean up the temporary blob
                await storage.delete(self._bucket, temp_blob)
