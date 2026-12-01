"""Async S3 client implementation."""

from __future__ import annotations

import asyncio
import os
import re
import time
import weakref
from typing import TYPE_CHECKING, Any, AsyncGenerator, Dict, List, Optional, Tuple, Union

from panpath._path_probe import classify_listed_names
from panpath._s3_multipart import (
    S3_MAX_UPLOAD_PART_SIZE,
    S3_MIN_PART_SIZE,
    is_s3_not_found,
    s3_copy_part_ranges,
    s3_upload_wait_seconds,
    warn_if_upload_threshold,
)
from panpath.clients import AsyncClient, AsyncFileHandle
from panpath.exceptions import MissingDependencyError, NoStatError
from panpath.s3_client import _normalise_symlink_metadata

if TYPE_CHECKING:
    import aioboto3  # type: ignore[import-untyped]
    from aiobotocore.client import AioBaseClient  # type: ignore[import-untyped, unused-ignore]
    from botocore.exceptions import ClientError  # type: ignore[import-untyped, unused-ignore]

try:
    import aioboto3
    from aiobotocore.client import AioBaseClient
    from botocore.exceptions import ClientError

    HAS_AIOBOTO3 = True
except ImportError:
    HAS_AIOBOTO3 = False
    ClientError = Exception


class AsyncS3Client(AsyncClient):
    """Asynchronous S3 client implementation using aioboto3."""

    prefix = ("s3",)
    # See S3Client: write hyphenated key, fall back to legacy underscore key on reads.
    symlink_target_metaname = "symlink-target"
    _legacy_symlink_target_metaname = "symlink_target"

    def __init__(self, **kwargs: Any):
        """Initialize async S3 client.

        Args:
            **kwargs: Additional arguments passed to aioboto3.Session
        """
        if not HAS_AIOBOTO3:
            raise MissingDependencyError(
                backend="async S3",
                package="aioboto3",
                extra="async-s3",
            )
        super().__init__()
        self._kwargs = kwargs
        self._closed_clients: weakref.WeakSet[Any] = weakref.WeakSet()
        self._used_clients: weakref.WeakSet[Any] = weakref.WeakSet()

    async def _create_client(self) -> AioBaseClient:
        """Create a new aioboto3 S3 client."""
        return await aioboto3.Session(**self._kwargs).client("s3").__aenter__()

    async def _close_client(self, client: Any) -> None:
        """Close the underlying aioboto3 S3 client and mark it closed."""
        try:
            self._closed_clients.add(client)
        except TypeError:  # pragma: no cover
            pass
        await super()._close_client(client)

    def _is_client_closed(self, client: Any) -> bool:
        if client in self._closed_clients:
            return True
        try:
            sessions = client._endpoint.http_session._sessions
        except Exception:  # pragma: no cover
            return False
        if sessions:
            try:
                self._used_clients.add(client)
            except TypeError:  # pragma: no cover
                pass
            return False
        return client in self._used_clients

    async def _get_client(self) -> AioBaseClient:
        """Get or create shared client."""
        return await super()._get_client()

    async def exists(self, path: str) -> bool:
        """Check if S3 object exists."""
        bucket, key = self.__class__._parse_path(path)
        client = await self._get_client()
        if not key:
            try:
                await client.head_bucket(Bucket=bucket)
                return True
            except ClientError:
                return False

        try:
            await client.head_object(Bucket=bucket, Key=key)
            return True
        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code")
            # Common error codes for "not found"
            if error_code in ("404", "NoSuchKey", "NoSuchBucket", "AccessDenied", "Forbidden"):
                # Check if it's a directory (with trailing slash)
                if key.endswith("/"):
                    return False
                try:
                    await client.head_object(
                        Bucket=bucket,
                        Key=key + "/",
                    )
                    return True
                except ClientError:
                    return False
            # For other errors, re-raise
            if error_code not in ("403",):  # pragma: no cover
                raise
            return False

    async def read_bytes(self, path: str) -> bytes:
        """Read S3 object as bytes."""
        bucket, key = self.__class__._parse_path(path)
        client = await self._get_client()
        try:
            response = await client.get_object(Bucket=bucket, Key=key)
            async with response["Body"] as stream:
                return await stream.read()  # type: ignore[no-any-return]
        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code")
            if error_code in ("NoSuchKey", "NoSuchBucket", "404"):
                raise FileNotFoundError(f"S3 object not found: {path}")
            if error_code in ("AccessDenied", "Forbidden", "403"):
                raise PermissionError(f"S3 access denied: {path}") from e
            raise

    async def write_bytes(  # type: ignore[override]
        self,
        path: str,
        data: bytes,
    ) -> None:
        """Write bytes to S3 object."""
        bucket, key = self.__class__._parse_path(path)
        client = await self._get_client()
        await client.put_object(Bucket=bucket, Key=key, Body=data)

    async def delete(self, path: str) -> None:
        """Delete S3 object."""
        bucket, key = self.__class__._parse_path(path)
        client = await self._get_client()

        if await self.is_dir(path):
            raise IsADirectoryError(f"Path is a directory: {path}")

        if not await self.exists(path):
            raise FileNotFoundError(f"S3 object not found: {path}")

        try:
            await client.delete_object(Bucket=bucket, Key=key)
        except ClientError:  # pragma: no cover
            raise

    async def list_dir(self, path: str) -> list[str]:
        """List S3 objects with prefix."""
        bucket, prefix = self.__class__._parse_path(path)
        if prefix and not prefix.endswith("/"):
            prefix += "/"

        results = []
        client = await self._get_client()
        paginator = client.get_paginator("list_objects_v2")
        async for page in paginator.paginate(
            Bucket=bucket,
            Prefix=prefix,
            Delimiter="/",
        ):
            # List "subdirectories"
            for common_prefix in page.get("CommonPrefixes", []):
                results.append(f"{self.prefix[0]}://{bucket}/{common_prefix['Prefix'].rstrip('/')}")
            # List files
            for obj in page.get("Contents", []):
                key = obj["Key"]
                if key != prefix:
                    results.append(f"{self.prefix[0]}://{bucket}/{key}")
        return results

    async def list_dir_details(self, path: str) -> list[tuple[str, bool, Optional[os.stat_result]]]:
        """List S3 entries with ``(uri, is_dir, stat_result)`` from paginated ``list_objects_v2``."""
        bucket, prefix = self.__class__._parse_path(path)
        if prefix and not prefix.endswith("/"):
            prefix += "/"

        results: list[tuple[str, bool, Optional[os.stat_result]]] = []
        seen: set[str] = set()
        client = await self._get_client()
        paginator = client.get_paginator("list_objects_v2")
        async for page in paginator.paginate(Bucket=bucket, Prefix=prefix, Delimiter="/"):
            for common_prefix in page.get("CommonPrefixes", []):
                entry = f"{self.prefix[0]}://{bucket}/{common_prefix['Prefix'].rstrip('/')}"
                if entry not in seen:
                    seen.add(entry)
                    results.append((entry, True, None))
            for obj in page.get("Contents", []):
                key = obj["Key"]
                if key == prefix:
                    continue
                is_dir = key.endswith("/")
                clean_key = key.rstrip("/") if is_dir else key
                entry = f"{self.prefix[0]}://{bucket}/{clean_key}"
                if entry in seen:
                    continue
                seen.add(entry)
                lm = obj.get("LastModified")
                mtime = lm.timestamp() if lm is not None else None
                st = os.stat_result(
                    (  # type: ignore[arg-type]
                        None,
                        None,
                        f"{self.prefix[0]}://",
                        None,
                        None,
                        None,
                        int(obj.get("Size", 0)),
                        None,
                        mtime,
                        None,
                    )
                )
                results.append((entry, is_dir, st))
        return results

    async def is_dir(self, path: str) -> bool:
        """Check if S3 path is a directory."""
        bucket, key = self.__class__._parse_path(path)
        if not key:
            return True

        prefix = key if key.endswith("/") else key + "/"
        client = await self._get_client()
        response = await client.list_objects_v2(
            Bucket=bucket,
            Prefix=prefix,
            MaxKeys=1,
        )
        return "Contents" in response or "CommonPrefixes" in response

    async def is_file(self, path: str) -> bool:
        """Check if S3 path is a file."""
        bucket, key = self.__class__._parse_path(path)
        if not key:
            return False

        client = await self._get_client()
        try:
            await client.head_object(Bucket=bucket, Key=key)
            return True
        except ClientError:
            return False

    async def path_info(self, path: str) -> Tuple[bool, bool]:
        """Return ``(exists, is_dir)`` for an S3 path from one listing request."""
        bucket, blob_key = self.__class__._parse_path(path)
        key = blob_key.rstrip("/")
        if not key:
            return (True, True) if await self.exists(path) else (False, False)

        client = await self._get_client()
        try:
            response = await client.list_objects_v2(Bucket=bucket, Prefix=key, MaxKeys=3)
        except ClientError as e:
            if is_s3_not_found(e):
                return False, False
            raise  # pragma: no cover
        return classify_listed_names(
            (obj["Key"] for obj in response.get("Contents", [])),
            key,
        )

    async def stat(self, path: str) -> os.stat_result:
        """Get S3 object metadata."""
        bucket, key = self.__class__._parse_path(path)
        client = await self._get_client()
        try:
            response = await client.head_object(Bucket=bucket, Key=key)
        except ClientError as e:  # pragma: no cover
            if e.response["Error"]["Code"] == "404":
                raise FileNotFoundError(f"S3 object not found: {path}")
            raise
        except Exception:  # pragma: no cover
            raise NoStatError(f"Cannot retrieve stat for: {path}")
        else:
            return os.stat_result(
                (  # type: ignore[arg-type]
                    None,  # mode
                    None,  # ino
                    f"{self.prefix[0]}://",  # dev
                    None,  # nlink
                    None,  # uid
                    None,  # gid
                    response.get("ContentLength", 0),  # size
                    None,  # atime
                    (
                        response.get("LastModified").timestamp()
                        if response.get("LastModified")
                        else None
                    ),  # mtime
                    None,  # ctime
                )
            )

    def open(
        self,
        path: str,
        mode: str = "r",
        encoding: Optional[str] = None,
        **kwargs: Any,
    ) -> "S3AsyncFileHandle":
        """Open S3 object and return async file handle with streaming support.

        Args:
            path: S3 path (s3://bucket/key)
            mode: File mode ('r', 'w', 'rb', 'wb', 'a', 'ab')
            encoding: Text encoding (for text modes)
            **kwargs: Additional arguments (chunk_size, upload_warning_threshold,
                upload_interval supported)

        Returns:
            S3AsyncFileHandle with streaming support
        """
        # Validate mode
        if mode not in ("r", "w", "rb", "wb", "a", "ab"):
            raise ValueError(f"Unsupported mode: {mode}")

        bucket, key = self.__class__._parse_path(path)
        return S3AsyncFileHandle(
            client_factory=self._get_client,
            bucket=bucket,
            blob=key,
            prefix=self.prefix[0],
            mode=mode,
            encoding=encoding,
            **kwargs,
        )

    async def mkdir(self, path: str, parents: bool = False, exist_ok: bool = False) -> None:
        """Create a directory marker (empty object with trailing slash).

        Args:
            path: S3 path (s3://bucket/path)
            parents: If True, create parent directories as needed
            exist_ok: If True, don't raise error if directory already exists
        """
        bucket, key = self.__class__._parse_path(path)

        # Ensure key ends with / for directory marker
        if key and not key.endswith("/"):
            key += "/"

        # Clean up any double slashes in the key
        # while '//' in key:
        #     key = key.replace('//', '/')
        key = re.sub(r"/+", "/", key)

        # Check parent directories if parents=False
        if not parents and key:
            parent_key = "/".join(key.rstrip("/").split("/")[:-1])
            if parent_key:
                parent_key += "/"
                parent_path = f"{self.prefix[0]}://{bucket}/{parent_key}"
                if not await self.exists(parent_path):
                    raise FileNotFoundError(f"Parent directory does not exist: {parent_path}")

        # Check if it already exists
        client = await self._get_client()
        try:
            await client.head_object(Bucket=bucket, Key=key)
            if not exist_ok:
                raise FileExistsError(f"Directory already exists: {path}")
            return
        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code")
            # Treat 404 and 403 as "doesn't exist" for mkdir
            if error_code not in ("404", "403", "NoSuchKey", "Forbidden"):  # pragma: no cover
                raise

        # Create empty directory marker
        await client.put_object(Bucket=bucket, Key=key, Body=b"")

    async def get_metadata(self, path: str) -> dict[str, Any]:
        """Get object metadata.

        Args:
            path: S3 path

        Returns:
            Dictionary containing response metadata including 'Metadata' key with user metadata
        """
        bucket, key = self.__class__._parse_path(path)
        client = await self._get_client()
        try:
            response = await client.head_object(Bucket=bucket, Key=key)
            return response  # type: ignore[no-any-return]
        except ClientError as e:
            if e.response["Error"]["Code"] == "404":
                raise FileNotFoundError(f"S3 object not found: {path}")
            raise  # pragma: no cover

    async def set_metadata(self, path: str, metadata: dict[str, str]) -> None:
        """Set object metadata.

        Args:
            path: S3 path
            metadata: Dictionary of metadata key-value pairs
        """
        bucket, key = self.__class__._parse_path(path)
        client = await self._get_client()
        # S3 requires copying object to itself to update metadata
        await client.copy_object(
            Bucket=bucket,
            Key=key,
            CopySource={"Bucket": bucket, "Key": key},
            Metadata=_normalise_symlink_metadata(
                metadata,
                self.__class__.symlink_target_metaname,
                self.__class__._legacy_symlink_target_metaname,
            ),
            MetadataDirective="REPLACE",
        )

    async def is_symlink(self, path: str) -> bool:
        """Check if object is a symlink (has symlink-target metadata).

        Args:
            path: S3 path

        Returns:
            True if symlink metadata exists
        """
        try:
            metadata = await self.get_metadata(path)
            user_meta: Any = metadata.get("Metadata", {})
            return (
                self.__class__.symlink_target_metaname in user_meta
                or self.__class__._legacy_symlink_target_metaname in user_meta
            )
        except FileNotFoundError:
            return False

    async def readlink(self, path: str) -> str:
        """Read symlink target from metadata.

        Args:
            path: S3 path

        Returns:
            Symlink target path
        """
        metadata = await self.get_metadata(path)
        user_meta: Any = metadata.get("Metadata", {})
        # Prefer the current key explicitly; `or` would fall back on an empty value.
        if self.__class__.symlink_target_metaname in user_meta:
            target = user_meta[self.__class__.symlink_target_metaname]
        else:
            target = user_meta.get(self.__class__._legacy_symlink_target_metaname)
        if not target:
            raise ValueError(f"Not a symlink: {path!r}")

        if any(target.startswith(f"{p}://") for p in self.prefix):
            return target  # type: ignore[no-any-return]

        # relative path - construct full path
        path = path.rstrip("/").rsplit("/", 1)[0]
        return f"{path}/{target}"

    async def symlink_to(self, path: str, target: str) -> None:
        """Create symlink by storing target in metadata.

        Args:
            path: S3 path for the symlink
            target: Target path the symlink should point to
        """
        bucket, key = self.__class__._parse_path(path)

        client = await self._get_client()
        # Create empty object with symlink metadata. Write the legacy key too so
        # 0.4.12 clients (which read only symlink_target) can resolve the link.
        await client.put_object(
            Bucket=bucket,
            Key=key,
            Body=b"",
            Metadata={
                self.__class__.symlink_target_metaname: target,
                self.__class__._legacy_symlink_target_metaname: target,
            },
        )

    async def glob(  # type: ignore[override]
        self,
        path: str,
        pattern: str,
    ) -> AsyncGenerator[str, None]:
        """Glob for files matching pattern.

        Args:
            path: Base S3 path
            pattern: Glob pattern (e.g., "*.txt", "**/*.py")

        Returns:
            List of matching paths (as PanPath objects or strings)
        """
        from fnmatch import fnmatch

        bucket, prefix = self.__class__._parse_path(path)

        client = await self._get_client()
        # Handle recursive patterns
        if "**" in pattern:
            # Recursive search - list all objects under prefix
            paginator = client.get_paginator("list_objects_v2")
            pages = paginator.paginate(Bucket=bucket, Prefix=prefix)

            # Extract the pattern part after **
            pattern_parts = pattern.split("**/")
            if len(pattern_parts) > 1:
                file_pattern = pattern_parts[-1]
            else:
                file_pattern = "*"

            async for page in pages:
                for obj in page.get("Contents", []):
                    key = obj["Key"]
                    if fnmatch(key, f"*{file_pattern}"):
                        path_str = f"{self.prefix[0]}://{bucket}/{key}"
                        yield path_str
        else:
            # Non-recursive - list objects with delimiter
            prefix_with_slash = f"{prefix}/" if prefix and not prefix.endswith("/") else prefix
            response = await client.list_objects_v2(
                Bucket=bucket, Prefix=prefix_with_slash, Delimiter="/"
            )

            for obj in response.get("Contents", []):
                key = obj["Key"]
                if fnmatch(key, f"{prefix_with_slash}{pattern}"):
                    path_str = f"{self.prefix[0]}://{bucket}/{key}"
                    yield path_str

    async def walk(  # type: ignore[override]
        self,
        path: str,
    ) -> AsyncGenerator[tuple[str, list[str], list[str]], None]:
        """Walk directory tree.

        Args:
            path: Base S3 path

        Yields:
            Tuples of (dirpath, dirnames, filenames)
        """
        bucket, prefix = self.__class__._parse_path(path)

        # List all objects under prefix
        if prefix and not prefix.endswith("/"):
            prefix += "/"

        client = await self._get_client()
        paginator = client.get_paginator("list_objects_v2")
        pages = paginator.paginate(Bucket=bucket, Prefix=prefix)

        # Organize into directory structure
        dirs: dict[str, tuple[set[str], set[str]]] = {}  # dirpath -> (subdirs, files)

        async for page in pages:
            for obj in page.get("Contents", []):
                key = obj["Key"]
                # Get relative path from prefix
                rel_path = key[len(prefix) :] if prefix else key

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

                    for i in range(len(parts) - 1):
                        dir_path = (
                            f"{path}/" + "/".join(parts[: i + 1])
                            if path
                            else "/".join(parts[: i + 1])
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

        # Yield tuples
        for d, (subdirs, files) in sorted(dirs.items()):
            yield (d, sorted(subdirs), sorted(filter(None, files)))

    async def touch(self, path: str, exist_ok: bool = True) -> None:
        """Create an empty file if it does not exist.

        Leaves existing files untouched when exist_ok is True.

        Args:
            path: S3 path
            exist_ok: If False, raise FileExistsError if file exists
        """
        if await self.exists(path):
            if not exist_ok:
                raise FileExistsError(f"File already exists: {path}")
            return

        bucket, key = self.__class__._parse_path(path)
        client = await self._get_client()
        await client.put_object(Bucket=bucket, Key=key, Body=b"")

    async def rename(self, src: str, dst: str) -> None:
        """Rename/move file.

        Args:
            src: Source S3 path
            dst: Target S3 path
        """
        # Rename an object, preserving permission errors on the operation itself.
        src_bucket, src_key = self.__class__._parse_path(src)
        dst_bucket, dst_key = self.__class__._parse_path(dst)

        client = await self._get_client()
        try:
            response = await client.list_objects_v2(
                Bucket=src_bucket, Prefix=src_key, MaxKeys=1
            )
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code")
            if code in ("404", "NoSuchBucket"):
                raise FileNotFoundError(f"Source not found: {src}") from e
            if code not in ("403", "AccessDenied", "Forbidden"):
                raise
        else:
            if not any(obj["Key"] == src_key for obj in response.get("Contents", [])):
                raise FileNotFoundError(f"Source not found: {src}")

        # Copy object
        try:
            await client.copy_object(
                Bucket=dst_bucket,
                Key=dst_key,
                CopySource={"Bucket": src_bucket, "Key": src_key},
            )
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NoSuchBucket"):
                raise FileNotFoundError(f"Source not found: {src}") from e
            raise

        # Delete source
        await client.delete_object(Bucket=src_bucket, Key=src_key)

    async def rmdir(self, path: str) -> None:
        """Remove directory marker.

        Args:
            path: S3 path
        """
        bucket, key = self.__class__._parse_path(path)

        # Ensure key ends with / for directory marker
        if key and not key.endswith("/"):
            key += "/"

        client = await self._get_client()
        # client.delete_object will not raise error if object doesn't exist
        if not await self.exists(path):
            raise FileNotFoundError(f"Directory not found: {path}")

        # Check if it is empty
        if await self.is_dir(path) and await self.list_dir(path):
            raise OSError(f"Directory not empty: {path}")

        await client.delete_object(Bucket=bucket, Key=key)

    async def rmtree(
        self, path: str, ignore_errors: bool = False, onerror: Optional[Any] = None
    ) -> None:
        """Remove directory and all its contents recursively.

        Args:
            path: S3 path
            ignore_errors: If True, errors are ignored
            onerror: Callable that accepts (function, path, excinfo)
        """
        bucket, prefix = self.__class__._parse_path(path)

        # Ensure prefix ends with / for directory listing
        if prefix and not prefix.endswith("/"):
            prefix += "/"

        delete_objs = None
        try:
            client = await self._get_client()
            # List all objects with this prefix
            objects_to_delete = []
            paginator = client.get_paginator("list_objects_v2")
            async for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
                if "Contents" in page:
                    objects_to_delete.extend([{"Key": obj["Key"]} for obj in page["Contents"]])

            # Delete in batches (max 1000 per request)
            async def _delete_objs() -> None:
                if objects_to_delete:
                    for i in range(0, len(objects_to_delete), 1000):
                        batch = objects_to_delete[i : i + 1000]
                        await client.delete_objects(
                            Bucket=bucket,
                            Delete={"Objects": batch},
                        )

            delete_objs = _delete_objs
            await delete_objs()
        except Exception:  # pragma: no cover
            if ignore_errors:
                return
            if onerror is not None:
                import sys

                onerror(delete_objs, path, sys.exc_info())
            else:
                raise

    async def copy(self, src: str, dst: str, follow_symlinks: bool = True) -> None:
        """Copy file to target.

        Args:
            src: Source S3 path
            dst: Target S3 path
            follow_symlinks: If False, symlinks are copied as symlinks (not dereferenced)
        """
        if not await self.exists(src):
            raise FileNotFoundError(f"Source not found: {src}")

        if follow_symlinks and await self.is_symlink(src):
            src = await self.readlink(src)

        # Check if source is a directory
        if await self.is_dir(src):
            raise IsADirectoryError(f"Source is a directory: {src}")

        src_bucket, src_key = self.__class__._parse_path(src)
        tgt_bucket, tgt_key = self.__class__._parse_path(dst)

        client = await self._get_client()
        # Use S3's native copy operation
        await client.copy_object(
            Bucket=tgt_bucket, Key=tgt_key, CopySource={"Bucket": src_bucket, "Key": src_key}
        )

    async def copytree(self, src: str, dst: str, follow_symlinks: bool = True) -> None:
        """Copy directory tree to target recursively.

        Args:
            src: Source S3 path
            dst: Target S3 path
            follow_symlinks: If False, symlinks are copied as symlinks (not dereferenced)
        """
        # Check if source exists (or is a prefix-only directory)
        if not await self.exists(src) and not await self.is_dir(src):
            raise FileNotFoundError(f"Source not found: {src}")

        if follow_symlinks and await self.is_symlink(src):
            src = await self.readlink(src)

        # Check if source is a directory
        if not await self.is_dir(src):
            raise NotADirectoryError(f"Source is not a directory: {src}")

        src_bucket, src_prefix = self.__class__._parse_path(src)
        tgt_bucket, tgt_prefix = self.__class__._parse_path(dst)

        # Ensure prefixes end with / for directory operations
        if src_prefix and not src_prefix.endswith("/"):
            src_prefix += "/"
        if tgt_prefix and not tgt_prefix.endswith("/"):
            tgt_prefix += "/"

        client = await self._get_client()
        # List all objects with source prefix
        paginator = client.get_paginator("list_objects_v2")
        sem = asyncio.Semaphore(16)

        async def _copy_one(src_key: str) -> None:
            rel_path = src_key[len(src_prefix) :]
            tgt_key = tgt_prefix + rel_path
            async with sem:
                await client.copy_object(
                    Bucket=tgt_bucket,
                    Key=tgt_key,
                    CopySource={"Bucket": src_bucket, "Key": src_key},
                )

        async for page in paginator.paginate(
            Bucket=src_bucket,
            Prefix=src_prefix,
        ):
            if "Contents" not in page:  # pragma: no cover
                continue

            await asyncio.gather(*(_copy_one(obj["Key"]) for obj in page["Contents"]))


class _EmptyS3Stream:
    """Empty stream returned when a range request starts at or past EOF."""

    async def read(self, size: int = -1) -> bytes:
        return b""


class S3AsyncFileHandle(AsyncFileHandle):
    """Async file handle for S3 with streaming support.

    Uses aioboto3's streaming API for reads and S3 Multipart Upload (plus
    server-side ``upload_part_copy`` for large appends) for writes.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._part_buffer: bytearray = bytearray()
        self._multipart_upload_id: Optional[str] = None
        self._multipart_parts: List[Dict[str, Any]] = []
        self._append_initialized: bool = False
        self._aborted: bool = False

    async def _create_stream(self) -> Any:
        """Create the underlying stream for reading or writing."""
        client: AioBaseClient = await self._client_factory()
        response = await client.get_object(Bucket=self._bucket, Key=self._blob)
        return response["Body"]

    async def _create_stream_at(self, offset: int = 0) -> Any:
        """Create a ranged S3 read stream starting at ``offset`` bytes."""
        if offset <= 0:
            return await self._create_stream()
        client: AioBaseClient = await self._client_factory()
        try:
            response = await client.get_object(
                Bucket=self._bucket,
                Key=self._blob,
                Range=f"bytes={offset}-",
            )
            return response["Body"]
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code")
            status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if status == 416 or code in ("InvalidRange", "416"):
                self._eof = True
                return _EmptyS3Stream()
            raise

    @classmethod
    def _exception_as_filenotfound(cls, exception: Exception) -> bool:
        """Check if exception indicates blob does not exist."""
        return isinstance(exception, ClientError) and exception.response.get("Error", {}).get(
            "Code"
        ) in (
            "NoSuchKey",
            "NoSuchBucket",
            "404",
        )

    async def _throttle_upload(self) -> None:
        """Respect ``upload_interval`` before an actual S3 upload API call."""
        wait = s3_upload_wait_seconds(self._upload_interval, self._last_upload_time)
        if wait > 0:
            await asyncio.sleep(wait)

    def _record_upload(self) -> None:
        """Record an actual S3 upload API call and emit threshold warning."""
        self._last_upload_time = time.time()
        self._upload_count += 1
        warn_if_upload_threshold(self._upload_count, self._upload_warning_threshold)

    async def _put_object(self, body: bytes) -> None:
        """Upload a single (< 5 MiB or empty) object via ``put_object``."""
        client: AioBaseClient = self._client
        await self._throttle_upload()
        await client.put_object(Bucket=self._bucket, Key=self._blob, Body=body)
        self._record_upload()

    async def _ensure_multipart_started(self) -> str:
        """Lazily create an S3 multipart upload and return its UploadId."""
        if self._multipart_upload_id is None:
            client: AioBaseClient = self._client
            resp = await client.create_multipart_upload(
                Bucket=self._bucket,
                Key=self._blob,
            )
            self._multipart_upload_id = str(resp["UploadId"])
        return self._multipart_upload_id

    async def _upload_part(self, part_data: bytes) -> None:
        """Upload one part to the active multipart upload."""
        client: AioBaseClient = self._client
        upload_id = await self._ensure_multipart_started()
        part_number = len(self._multipart_parts) + 1
        await self._throttle_upload()
        resp = await client.upload_part(
            Bucket=self._bucket,
            Key=self._blob,
            PartNumber=part_number,
            UploadId=upload_id,
            Body=part_data,
        )
        self._multipart_parts.append({"PartNumber": part_number, "ETag": resp["ETag"]})
        self._record_upload()

    async def _abort_multipart(self) -> None:
        """Best-effort abort of any active multipart upload, suppressing cleanup errors."""
        upload_id = self._multipart_upload_id
        self._multipart_upload_id = None
        self._multipart_parts.clear()
        self._part_buffer.clear()
        self._aborted = True
        if upload_id is not None and self._client is not None:
            client: AioBaseClient = self._client
            try:
                await client.abort_multipart_upload(
                    Bucket=self._bucket,
                    Key=self._blob,
                    UploadId=upload_id,
                )
            except Exception:
                pass

    async def _init_append(self) -> None:
        """Inspect existing object once for append mode without O(N^2) rewrites."""
        client: AioBaseClient = self._client
        try:
            head = await client.head_object(Bucket=self._bucket, Key=self._blob)
        except ClientError as e:
            if is_s3_not_found(e):
                self._append_initialized = True
                return
            raise

        content_length = int(head.get("ContentLength", 0))
        if content_length == 0:
            self._append_initialized = True
            return

        if content_length < S3_MIN_PART_SIZE:
            response = await client.get_object(Bucket=self._bucket, Key=self._blob)
            existing_data = await response["Body"].read()
            self._part_buffer.extend(existing_data)
            self._append_initialized = True
            return

        # Existing object >= 5 MiB: copy server-side via upload_part_copy (zero get_object)
        try:
            upload_id = await self._ensure_multipart_started()
            for copy_range in s3_copy_part_ranges(content_length):
                part_number = len(self._multipart_parts) + 1
                kwargs: Dict[str, Any] = {
                    "Bucket": self._bucket,
                    "Key": self._blob,
                    "PartNumber": part_number,
                    "UploadId": upload_id,
                    "CopySource": {"Bucket": self._bucket, "Key": self._blob},
                }
                if copy_range is not None:
                    kwargs["CopySourceRange"] = copy_range
                await self._throttle_upload()
                resp = await client.upload_part_copy(**kwargs)
                self._multipart_parts.append(
                    {
                        "PartNumber": part_number,
                        "ETag": resp["CopyPartResult"]["ETag"],
                    }
                )
                self._record_upload()
        except Exception:
            await self._abort_multipart()
            raise
        self._append_initialized = True

    async def _upload(self, data: Union[str, bytes]) -> None:
        """Stage written bytes and stream >= 5 MiB parts via S3 multipart upload."""
        if isinstance(data, str):
            data = data.encode(self._encoding)
        if not data:
            return

        self._first_write = False
        if self._is_append and not self._append_initialized:
            await self._init_append()

        self._part_buffer.extend(data)
        try:
            while len(self._part_buffer) >= S3_MIN_PART_SIZE:
                part_size = min(len(self._part_buffer), S3_MAX_UPLOAD_PART_SIZE)
                part_data = bytes(self._part_buffer[:part_size])
                await self._upload_part(part_data)
                del self._part_buffer[:part_size]
        except Exception:
            await self._abort_multipart()
            raise

    async def flush(self) -> None:
        """Flush write buffer into staging buffer, uploading parts once >= 5 MiB."""
        if self._closed:
            raise ValueError("I/O operation on closed file")
        if not self._is_write or not self._write_buffer:
            return

        if self._is_binary:
            data: Union[bytes, str] = bytes(self._write_buffer)  # type: ignore[arg-type]
        else:
            data = "".join(self._write_buffer)  # type: ignore[arg-type]
        self._write_buffer = bytearray() if self._is_binary else []
        await self._upload(data)

    async def _finalize_write(self) -> None:
        """Complete active multipart upload or write staged < 5 MiB object."""
        if self._aborted:
            return

        client: AioBaseClient = self._client
        if self._multipart_upload_id is not None:
            if self._part_buffer:
                await self._upload_part(bytes(self._part_buffer))
                self._part_buffer.clear()
            await client.complete_multipart_upload(
                Bucket=self._bucket,
                Key=self._blob,
                UploadId=self._multipart_upload_id,
                MultipartUpload={"Parts": list(self._multipart_parts)},
            )
            self._multipart_upload_id = None
            self._multipart_parts.clear()
            return

        if self._is_append and not self._append_initialized:
            # No bytes were ever written in append mode: create empty object only if missing.
            try:
                await client.head_object(Bucket=self._bucket, Key=self._blob)
                return
            except ClientError as e:
                if not is_s3_not_found(e):
                    raise

        await self._put_object(bytes(self._part_buffer))
        self._part_buffer.clear()
        self._first_write = False

    async def close(self) -> None:
        """Close the file and finalize any pending S3 upload."""
        if self._closed:
            return
        try:
            if self._is_write and self._client is not None:
                await self.flush()
                await self._finalize_write()
        except Exception:
            await self._abort_multipart()
            raise
        finally:
            self._write_buffer = bytearray() if self._is_binary else []
            self._part_buffer.clear()
            self._closed = True

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """Exit async context manager, aborting in-progress writes on error."""
        if exc_type is not None and self._is_write:
            try:
                await self._abort_multipart()
            finally:
                self._write_buffer = bytearray() if self._is_binary else []
                self._part_buffer.clear()
                self._closed = True
                await self._close_stream()
                self._stream = None
                self._client = None
            return
        await super().__aexit__(exc_type, exc_val, exc_tb)
