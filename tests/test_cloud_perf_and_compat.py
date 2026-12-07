"""Offline unit tests for panpath pagination, stat timestamps, range reads, server-side copy, and cross-storage chunking."""

from __future__ import annotations

import datetime
import io
import os
import sys
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from panpath import CloudPath
from panpath.clients import AsyncClient
from panpath.gs_async_client import (
    GCS_COPY_MAX_BYTES_PER_CALL,
    GCS_COPY_TIMEOUT,
    AsyncGSClient,
    HAS_GCLOUD_AIO,
)
from panpath.gs_client import GSClient, HAS_GCS
from panpath.azure_async_client import AsyncAzureBlobClient, HAS_AZURE_AIO
from panpath.azure_client import AzureBlobClient, HAS_AZURE
from panpath.s3_async_client import AsyncS3Client
from types import SimpleNamespace

from .conftest import S3_BUCKET


class _FakeResponseError(Exception):
    def __init__(self, status: int, message: str = "error") -> None:
        super().__init__(message)
        self.status = status


class _FakeGSStream:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self._pos = 0
        self.closed = False

    async def read(self, size: int = -1) -> bytes:
        if self._pos >= len(self._data):
            return b""
        if size is None or size < 0:
            chunk = self._data[self._pos :]
            self._pos = len(self._data)
            return chunk
        chunk = self._data[self._pos : self._pos + size]
        self._pos += len(chunk)
        return chunk

    async def close(self) -> None:
        self.closed = True


class _FakeStorage:
    def __init__(
        self,
        blobs: Dict[str, Tuple[str, bytes]],
        *,
        support_copy: bool = True,
        page_size: int = 400,
    ) -> None:
        # blobs: {key: (iso_updated, content)}
        self.blobs = dict(blobs)
        self.support_copy = support_copy
        self.page_size = page_size
        self.copy_calls: List[Tuple[str, str, str, Optional[str]]] = []
        self.copy_kwargs: List[Dict[str, Any]] = []
        self.download_calls: List[Tuple[str, str]] = []
        self.download_kwargs: List[Dict[str, Any]] = []
        self.upload_calls: List[Tuple[str, str, int]] = []
        self.upload_kwargs: List[Dict[str, Any]] = []
        self.range_requests: List[Tuple[str, str, Optional[dict]]] = []
        self.session = type("_Sess", (), {"session": type("_Inner", (), {"closed": False})()})()

    async def get_bucket_metadata(self, bucket: str) -> dict:
        return {"name": bucket.rstrip("/")}

    async def download_metadata(self, bucket: str, blob: str) -> dict:
        if blob not in self.blobs:
            raise _FakeResponseError(404, f"Missing {blob}")
        updated, data = self.blobs[blob]
        return {
            "name": blob,
            "size": str(len(data)),
            "updated": updated,
            "timeCreated": updated,
        }

    async def list_objects(self, bucket: str, params: Optional[dict] = None) -> dict:
        params = params or {}
        prefix = params.get("prefix", "")
        delimiter = params.get("delimiter")
        offset = int(params.get("pageToken", "0")) if params.get("pageToken") else 0

        items_all: List[dict] = []
        prefixes_seen: List[str] = []
        seen_pfx = set()
        for key in sorted(self.blobs):
            if not key.startswith(prefix):
                continue
            rest = key[len(prefix) :]
            if delimiter and delimiter in rest:
                sub = prefix + rest.split(delimiter, 1)[0] + delimiter
                if sub not in seen_pfx:
                    seen_pfx.add(sub)
                    prefixes_seen.append(sub)
            else:
                updated, data = self.blobs[key]
                items_all.append(
                    {
                        "name": key,
                        "size": str(len(data)),
                        "updated": updated,
                        "timeCreated": updated,
                    }
                )

        # Slice items across pages to force multi-page nextPageToken handling
        end = offset + self.page_size
        page_items = items_all[offset:end]
        resp: Dict[str, Any] = {"items": page_items}
        if offset == 0 and prefixes_seen:
            resp["prefixes"] = prefixes_seen
        if end < len(items_all):
            resp["nextPageToken"] = str(end)
        return resp

    async def download(
        self, bucket: str, blob: str, *, timeout: Optional[float] = None
    ) -> bytes:
        self.download_calls.append((bucket, blob))
        self.download_kwargs.append({"timeout": timeout})
        if blob not in self.blobs:
            raise _FakeResponseError(404, "not found")
        return self.blobs[blob][1]

    async def download_stream(
        self, bucket: str, blob: str, headers: Optional[dict] = None
    ) -> _FakeGSStream:
        self.range_requests.append((bucket, blob, headers))
        if blob not in self.blobs:
            raise _FakeResponseError(404, "not found")
        data = self.blobs[blob][1]
        if headers and "Range" in headers:
            spec = headers["Range"]
            start = int(spec.split("=", 1)[1].split("-", 1)[0])
            if start >= len(data):
                raise _FakeResponseError(416, "Requested Range Not Satisfiable")
            return _FakeGSStream(data[start:])
        return _FakeGSStream(data)

    async def upload(
        self, bucket: str, blob: str, data: bytes, *, timeout: Optional[float] = None
    ) -> None:
        raw = bytes(data) if not isinstance(data, str) else data.encode("utf-8")
        self.upload_calls.append((bucket, blob, len(raw)))
        self.upload_kwargs.append({"timeout": timeout})
        self.blobs[blob] = ("2026-01-02T03:04:05.500000Z", raw)

    async def delete(self, bucket: str, blob: str) -> None:
        if blob not in self.blobs:
            raise _FakeResponseError(404, "not found")
        del self.blobs[blob]

    async def copy(
        self,
        bucket: str,
        blob: str,
        destination_bucket: str,
        *,
        new_name: Optional[str] = None,
        params: Optional[dict] = None,
        timeout: Optional[float] = None,
    ) -> dict:
        self.copy_calls.append((bucket, blob, destination_bucket, new_name))
        self.copy_kwargs.append({"params": params, "timeout": timeout})
        if not self.support_copy:
            raise _FakeResponseError(405, "Method Not Allowed")
        if blob not in self.blobs:
            raise _FakeResponseError(404, "not found")
        tgt = new_name or blob
        self.blobs[tgt] = self.blobs[blob]
        return {"resource": {"name": tgt}}


class _MockGSAsyncClient(AsyncGSClient):
    def __init__(self, fake_storage: _FakeStorage, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._fake_storage = fake_storage

    async def _create_client(self) -> Any:
        return self._fake_storage

    def _is_client_closed(self, client: Any) -> bool:
        return False


def _skip_if_no_gcs_async() -> None:
    if not HAS_GCLOUD_AIO:
        pytest.skip("gcloud-aio-storage unavailable on this Python runtime")


def _skip_if_no_gcs_sync() -> None:
    if not HAS_GCS:
        pytest.skip("google-cloud-storage not installed")


def _skip_if_no_azure() -> None:
    if not HAS_AZURE_AIO or not HAS_AZURE:
        pytest.skip("azure-storage-blob not installed")


async def test_gs_async_pagination_over_1000_blobs() -> None:
    _skip_if_no_gcs_async()
    blobs = {f"bigdir/f_{i:04d}.txt": ("2026-01-02T03:04:05Z", b"x") for i in range(1050)}
    blobs["bigdir/nested/deep.txt"] = ("2026-01-02T03:04:05Z", b"deep")
    storage = _FakeStorage(blobs, page_size=350)
    client = _MockGSAsyncClient(storage)

    entries = await client.list_dir("gs://bkt/bigdir")
    assert len(entries) == 1051

    details = await client.list_dir_details("gs://bkt/bigdir")
    assert len(details) == 1051
    for _, is_dir, st in details:
        if not is_dir and st is not None:
            assert isinstance(st.st_mtime, float)
            assert isinstance(st.st_ctime, float)

    matched = [m async for m in client.glob("gs://bkt/bigdir", "*.txt")]
    assert len(matched) == 1050

    walked = [w async for w in client.walk("gs://bkt/bigdir")]
    assert len(walked[0][2]) == 1050
    assert walked[0][1] == ["nested"]

    # Markerless copytree + rmtree across >1000 objects
    await client.copytree("gs://bkt/bigdir", "gs://bkt/bigcopy")
    assert len([k for k in storage.blobs if k.startswith("bigcopy/")]) == 1051
    assert len(storage.download_calls) == 0  # used server-side copy!

    await client.rmtree("gs://bkt/bigdir")
    assert not any(k.startswith("bigdir/") for k in storage.blobs)


async def test_gs_async_server_side_copy_and_fallback() -> None:
    _skip_if_no_gcs_async()
    blobs = {"src.bin": ("2026-01-02T03:04:05Z", b"server-copy-payload")}
    storage = _FakeStorage(blobs, support_copy=True)
    client = _MockGSAsyncClient(storage)

    await client.copy("gs://bkt/src.bin", "gs://bkt/dst.bin")
    assert len(storage.copy_calls) == 1
    assert len(storage.download_calls) == 0
    assert len(storage.upload_calls) == 0
    assert storage.blobs["dst.bin"][1] == b"server-copy-payload"

    copy_kwargs = storage.copy_kwargs[0]
    assert copy_kwargs["timeout"] > 10  # gcloud-aio's default is 10s
    assert copy_kwargs["params"]["maxBytesRewrittenPerCall"] == str(
        GCS_COPY_MAX_BYTES_PER_CALL
    )

    # 405 unsupported copy falls back transparently to download+upload
    storage_fb = _FakeStorage(blobs, support_copy=False)
    client_fb = _MockGSAsyncClient(storage_fb)
    await client_fb.copy("gs://bkt/src.bin", "gs://bkt/dst2.bin")
    assert len(storage_fb.copy_calls) == 1
    assert storage_fb.copy_kwargs[0]["timeout"] == GCS_COPY_TIMEOUT
    assert storage_fb.download_calls == [("bkt", "src.bin")]
    assert storage_fb.download_kwargs == [{"timeout": GCS_COPY_TIMEOUT}]
    assert storage_fb.upload_kwargs == [{"timeout": GCS_COPY_TIMEOUT}]
    assert storage_fb.blobs["dst2.bin"][1] == b"server-copy-payload"


async def test_gs_async_stat_timestamps_and_range_seek() -> None:
    _skip_if_no_gcs_async()
    payload = b"0123456789" + (b"Z" * 16384) + b"TAIL"
    blobs = {"sub/data.bin": ("2026-01-02T03:04:05Z", payload)}
    storage = _FakeStorage(blobs)
    client = _MockGSAsyncClient(storage)

    st = await client.stat("gs://bkt/sub/data.bin")
    assert isinstance(st.st_mtime, float)
    assert isinstance(st.st_atime, float)
    assert isinstance(st.st_ctime, float)
    assert st.st_size == len(payload)

    # Open with offset directly -> single Range stream starting at 10 + len("Z"*16384)
    tail_offset = len(payload) - 4
    async with client.open("gs://bkt/sub/data.bin", mode="rb", offset=tail_offset) as fh:
        assert await fh.tell() == tail_offset
        assert await fh.read() == b"TAIL"
    assert storage.range_requests[-1][2] == {"Range": f"bytes={tail_offset}-"}

    # Large forward seek > chunk_size reopens via HTTP Range
    async with client.open("gs://bkt/sub/data.bin", mode="rb", chunk_size=1024) as fh:
        await fh.seek(tail_offset)
        assert await fh.read() == b"TAIL"
    assert storage.range_requests[-1][2] == {"Range": f"bytes={tail_offset}-"}

    # 416 at EOF returns empty bytes cleanly
    async with client.open("gs://bkt/sub/data.bin", mode="rb", offset=len(payload)) as fh:
        assert await fh.read() == b""


def test_sync_gs_and_azure_stat_timestamps_are_floats() -> None:
    _skip_if_no_gcs_sync()
    _skip_if_no_azure()

    dt_up = datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc)
    dt_cr = datetime.datetime(2026, 1, 1, 0, 0, 0, tzinfo=datetime.timezone.utc)

    gs_client = object.__new__(GSClient)
    fake_blob = MagicMock(size=42, updated=dt_up, time_created=dt_cr)
    fake_bucket = MagicMock()
    fake_bucket.get_blob.return_value = fake_blob
    gs_client._client = MagicMock()
    gs_client._client.bucket.return_value = fake_bucket
    gs_client._client.get_bucket.return_value = fake_bucket
    gs_st = gs_client.stat("gs://bkt/file.txt")
    assert isinstance(gs_st.st_mtime, float)
    assert isinstance(gs_st.st_atime, float)
    assert isinstance(gs_st.st_ctime, float)

    az_client = object.__new__(AzureBlobClient)
    fake_props = MagicMock(size=99, last_modified=dt_up, creation_time=dt_cr)
    fake_blob_client = MagicMock()
    fake_blob_client.get_blob_properties.return_value = fake_props
    az_client._client = MagicMock()
    az_client._client.get_blob_client.return_value = fake_blob_client
    az_st = az_client.stat("az://cnt/file.txt")
    assert isinstance(az_st.st_mtime, float)
    assert isinstance(az_st.st_atime, float)
    assert isinstance(az_st.st_ctime, float)


async def test_azure_async_range_stat_list_dir_details_and_markerless_ops() -> None:
    _skip_if_no_azure()
    dt_up = datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc)
    dt_cr = datetime.datetime(2026, 1, 1, 0, 0, 0, tzinfo=datetime.timezone.utc)
    blobs: Dict[str, bytes] = {
        "mdir/a.bin": b"0123456789tail",
        "mdir/sub/b.txt": b"hi",
    }

    class _FakeDownloader:
        def __init__(self, data: bytes) -> None:
            self._data = data

        async def chunks(self) -> AsyncGenerator[bytes, None]:
            if self._data:
                yield self._data

        async def readall(self) -> bytes:
            return self._data

    class _FakeHttp416(Exception):
        status_code = 416
        error_code = "InvalidRange"

    class _FakeBlobClient:
        def __init__(self, name: str) -> None:
            self._name = name

        async def exists(self) -> bool:
            return self._name in blobs

        async def get_blob_properties(self) -> Any:
            if self._name not in blobs:
                raise FileNotFoundError(self._name)
            return MagicMock(size=len(blobs[self._name]), last_modified=dt_up, creation_time=dt_cr)

        async def download_blob(self, offset: Optional[int] = None) -> _FakeDownloader:
            data = blobs[self._name]
            if offset is not None:
                if offset >= len(data):
                    raise _FakeHttp416("InvalidRange")
                data = data[offset:]
            return _FakeDownloader(data)

        async def upload_blob(self, data: Any, overwrite: bool = True) -> None:
            blobs[self._name] = bytes(data)

        async def delete_blob(self) -> None:
            blobs.pop(self._name, None)

        async def start_copy_from_url(self, url: str) -> None:
            # Copy source from url suffix in fake container
            src_name = url.split("/", 4)[-1]
            blobs[self._name] = blobs[src_name]

        @property
        def url(self) -> str:
            return f"https://fake.blob.core.windows.net/cnt/{self._name}"

    class _FakeContainerClient:
        async def exists(self) -> bool:
            return True

        async def walk_blobs(
            self, name_starts_with: str = "", delimiter: str = "/"
        ) -> AsyncGenerator[Any, None]:
            seen_pfx = set()
            for key in sorted(blobs):
                if not key.startswith(name_starts_with):
                    continue
                rest = key[len(name_starts_with) :]
                if delimiter and delimiter in rest:
                    pfx = name_starts_with + rest.split(delimiter, 1)[0] + delimiter
                    if pfx not in seen_pfx:
                        seen_pfx.add(pfx)
                        yield SimpleNamespace(prefix=pfx)
                else:
                    yield SimpleNamespace(
                        name=key,
                        size=len(blobs[key]),
                        last_modified=dt_up,
                        creation_time=dt_cr,
                    )

        async def list_blobs(
            self, name_starts_with: str = "", timeout: Optional[int] = None
        ) -> AsyncGenerator[Any, None]:
            for key in sorted(blobs):
                if key.startswith(name_starts_with):
                    yield SimpleNamespace(
                        name=key,
                        size=len(blobs[key]),
                        last_modified=dt_up,
                        creation_time=dt_cr,
                    )

    class _FakeBlobServiceClient:
        def get_blob_client(self, container: str, blob: str) -> _FakeBlobClient:
            return _FakeBlobClient(blob)

        def get_container_client(self, container: str) -> _FakeContainerClient:
            return _FakeContainerClient()

    class _MockAsyncAzureClient(AsyncAzureBlobClient):
        async def _create_client(self) -> Any:
            return _FakeBlobServiceClient()

        def _is_client_closed(self, client: Any) -> bool:
            return False

    client = _MockAsyncAzureClient()
    st = await client.stat("az://cnt/mdir/a.bin")
    assert isinstance(st.st_mtime, float)
    details = await client.list_dir_details("az://cnt/mdir")
    assert len(details) == 2

    async with client.open("az://cnt/mdir/a.bin", mode="rb", offset=10) as fh:
        assert await fh.read() == b"tail"
    async with client.open("az://cnt/mdir/a.bin", mode="rb", offset=100) as fh:
        assert await fh.read() == b""

    await client.copytree("az://cnt/mdir", "az://cnt/mdir_copy")
    assert blobs["mdir_copy/sub/b.txt"] == b"hi"
    await client.rmtree("az://cnt/mdir")
    assert "mdir/a.bin" not in blobs


def test_cross_storage_passes_chunk_size_and_zero_upload_interval(tmp_path: Any) -> None:
    open_calls: List[Tuple[str, dict]] = []

    class _FakeSyncHandle:
        def __init__(self, buf: bytearray) -> None:
            self._buf = buf

        def __enter__(self) -> "_FakeSyncHandle":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def read(self, n: int = -1) -> bytes:
            return bytes(self._buf)

        def write(self, data: bytes) -> int:
            self._buf.extend(data)
            return len(data)

    written = bytearray()
    src_file = tmp_path / "src.bin"
    src_file.write_bytes(b"hello cross storage")

    dst = MagicMock(spec=CloudPath)

    def fake_open(mode: str = "r", **kwargs: Any) -> _FakeSyncHandle:
        open_calls.append((mode, kwargs))
        return _FakeSyncHandle(written)

    dst.open.side_effect = fake_open

    CloudPath._copy_cross_storage(src_file, dst, chunk_size=262144)
    assert bytes(written) == b"hello cross storage"
    assert open_calls == [("wb", {"chunk_size": 262144, "upload_interval": 0})]


async def test_async_cross_storage_passes_chunk_size_and_zero_upload_interval(
    tmp_path: Any,
) -> None:
    open_calls: List[Tuple[str, dict]] = []
    written = bytearray()

    class _FakeAsyncHandle:
        async def __aenter__(self) -> "_FakeAsyncHandle":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def write(self, data: bytes) -> int:
            written.extend(data)
            return len(data)

    src_file = tmp_path / "src.bin"
    src_file.write_bytes(b"async cross storage payload")

    dst = MagicMock(spec=CloudPath)

    def fake_a_open(mode: str = "r", **kwargs: Any) -> _FakeAsyncHandle:
        open_calls.append((mode, kwargs))
        return _FakeAsyncHandle()

    dst.a_open.side_effect = fake_a_open

    from panpath import PanPath

    await CloudPath._a_copy_cross_storage(PanPath(src_file), dst, chunk_size=524288)
    assert bytes(written) == b"async cross storage payload"
    assert open_calls == [("wb", {"chunk_size": 524288, "upload_interval": 0})]


def test_s3_copy_part_ranges_and_helpers() -> None:
    """Pure-Python CopySourceRange slicing for <= 5 GiB and > 5 GiB objects."""
    from panpath._s3_multipart import (
        S3_MAX_COPY_PART_SIZE,
        S3_MIN_PART_SIZE,
        is_s3_not_found,
        s3_copy_part_ranges,
        s3_upload_wait_seconds,
    )

    gib = 1024 * 1024 * 1024
    assert s3_copy_part_ranges(0) == []
    assert s3_copy_part_ranges(-10) == []
    assert s3_copy_part_ranges(S3_MIN_PART_SIZE) == [None]
    assert s3_copy_part_ranges(S3_MAX_COPY_PART_SIZE) == [None]

    for total in (5 * gib + 1, 6 * gib, 10 * gib, 10 * gib + 123):
        ranges = s3_copy_part_ranges(total)
        assert len(ranges) >= 2
        expected_start = 0
        for r in ranges:
            assert r is not None and r.startswith("bytes=")
            start_s, end_s = r[len("bytes=") :].split("-")
            start, end = int(start_s), int(end_s)
            assert start == expected_start
            slice_size = end - start + 1
            assert S3_MIN_PART_SIZE <= slice_size <= S3_MAX_COPY_PART_SIZE
            expected_start = end + 1
        assert expected_start == total

    # is_s3_not_found helper
    class _FakeErr(Exception):
        def __init__(self, response: Any) -> None:
            self.response = response

    assert is_s3_not_found(_FakeErr({"Error": {"Code": "NoSuchKey"}})) is True
    assert is_s3_not_found(_FakeErr({"Error": {"Code": "404"}})) is True
    assert is_s3_not_found(_FakeErr({"ResponseMetadata": {"HTTPStatusCode": 404}})) is True
    assert is_s3_not_found(_FakeErr({"Error": {"Code": "403"}})) is False
    assert is_s3_not_found(RuntimeError("not a client error")) is False

    # s3_upload_wait_seconds helper
    assert s3_upload_wait_seconds(0, 1.0) == 0.0
    assert s3_upload_wait_seconds(1.0, None) == 0.0
    assert s3_upload_wait_seconds(1.0, 0.0) == 0.0


def test_s3_sync_append_over_5gib_copy_ranges_and_error_guards() -> None:
    """S3SyncFileHandle passes CopySourceRange slices for > 5 GiB objects and guards errors."""
    from botocore.exceptions import ClientError
    from panpath._s3_multipart import S3_MIN_PART_SIZE
    from panpath.s3_client import S3SyncFileHandle

    gib = 1024 * 1024 * 1024
    total_size = 5 * gib + 1

    mock_client = MagicMock()
    mock_client.head_object.return_value = {"ContentLength": total_size}
    mock_client.create_multipart_upload.return_value = {"UploadId": "u-5gib"}
    mock_client.upload_part_copy.side_effect = [
        {"CopyPartResult": {"ETag": f'"copy-{i}"'}} for i in range(1, 3)
    ]
    mock_client.upload_part.return_value = {"ETag": '"tail-3"'}

    with S3SyncFileHandle(
        client=mock_client, bucket="b", blob="big.bin", prefix="s3", mode="ab", upload_interval=0
    ) as f:
        f.write(b"tail")

    assert mock_client.get_object.call_count == 0
    copy_calls = mock_client.upload_part_copy.call_args_list
    assert len(copy_calls) == 2
    assert copy_calls[0].kwargs["PartNumber"] == 1
    assert copy_calls[0].kwargs["CopySourceRange"] == f"bytes=0-{gib - 1}"
    assert copy_calls[1].kwargs["PartNumber"] == 2
    assert copy_calls[1].kwargs["CopySourceRange"] == f"bytes={gib}-{total_size - 1}"
    mock_client.upload_part.assert_called_once_with(
        Bucket="b", Key="big.bin", PartNumber=3, UploadId="u-5gib", Body=b"tail"
    )
    mock_client.complete_multipart_upload.assert_called_once_with(
        Bucket="b",
        Key="big.bin",
        UploadId="u-5gib",
        MultipartUpload={
            "Parts": [
                {"PartNumber": 1, "ETag": '"copy-1"'},
                {"PartNumber": 2, "ETag": '"copy-2"'},
                {"PartNumber": 3, "ETag": '"tail-3"'},
            ]
        },
    )

    # Non-404 ClientError on head_object propagates in _init_append and empty-append close
    forbidden = ClientError({"Error": {"Code": "403", "Message": "Forbidden"}}, "HeadObject")
    err_client = MagicMock()
    err_client.head_object.side_effect = forbidden
    with pytest.raises(ClientError):
        with S3SyncFileHandle(
            client=err_client, bucket="b", blob="k", prefix="s3", mode="ab", upload_interval=0
        ) as f:
            f.write(b"x")
    with pytest.raises(ClientError):
        with S3SyncFileHandle(
            client=err_client, bucket="b", blob="k", prefix="s3", mode="ab", upload_interval=0
        ):
            pass

    # Catching an upload_part error inside `with` must not publish partial object on close()
    abort_client = MagicMock()
    abort_client.create_multipart_upload.return_value = {"UploadId": "u-abort"}
    abort_client.upload_part.side_effect = RuntimeError("part boom")
    with S3SyncFileHandle(
        client=abort_client,
        bucket="b",
        blob="k",
        prefix="s3",
        mode="wb",
        chunk_size=S3_MIN_PART_SIZE,
        upload_interval=0,
    ) as f:
        with pytest.raises(RuntimeError, match="part boom"):
            f.write(b"Z" * S3_MIN_PART_SIZE)
    assert abort_client.abort_multipart_upload.call_count == 1
    assert abort_client.put_object.call_count == 0
    assert abort_client.complete_multipart_upload.call_count == 0


async def test_s3_async_append_over_5gib_copy_ranges_and_error_guards() -> None:
    """S3AsyncFileHandle passes CopySourceRange slices for > 5 GiB objects and guards errors."""
    from botocore.exceptions import ClientError
    from panpath._s3_multipart import S3_MIN_PART_SIZE
    from panpath.s3_async_client import S3AsyncFileHandle

    gib = 1024 * 1024 * 1024
    total_size = 5 * gib + 1

    mock_client = AsyncMock()
    mock_client.head_object.return_value = {"ContentLength": total_size}
    mock_client.create_multipart_upload.return_value = {"UploadId": "u-5gib-async"}
    mock_client.upload_part_copy.side_effect = [
        {"CopyPartResult": {"ETag": f'"copy-{i}"'}} for i in range(1, 3)
    ]
    mock_client.upload_part.return_value = {"ETag": '"tail-3"'}

    async def factory() -> Any:
        return mock_client

    async with S3AsyncFileHandle(
        client_factory=factory,
        bucket="b",
        blob="big.bin",
        prefix="s3",
        mode="ab",
        upload_interval=0,
    ) as f:
        await f.write(b"tail")

    assert mock_client.get_object.call_count == 0
    copy_calls = mock_client.upload_part_copy.call_args_list
    assert len(copy_calls) == 2
    assert copy_calls[0].kwargs["PartNumber"] == 1
    assert copy_calls[0].kwargs["CopySourceRange"] == f"bytes=0-{gib - 1}"
    assert copy_calls[1].kwargs["PartNumber"] == 2
    assert copy_calls[1].kwargs["CopySourceRange"] == f"bytes={gib}-{total_size - 1}"
    mock_client.upload_part.assert_called_once_with(
        Bucket="b", Key="big.bin", PartNumber=3, UploadId="u-5gib-async", Body=b"tail"
    )
    mock_client.complete_multipart_upload.assert_called_once_with(
        Bucket="b",
        Key="big.bin",
        UploadId="u-5gib-async",
        MultipartUpload={
            "Parts": [
                {"PartNumber": 1, "ETag": '"copy-1"'},
                {"PartNumber": 2, "ETag": '"copy-2"'},
                {"PartNumber": 3, "ETag": '"tail-3"'},
            ]
        },
    )

    # Non-404 ClientError on head_object propagates in _init_append and empty-append close
    forbidden = ClientError({"Error": {"Code": "403", "Message": "Forbidden"}}, "HeadObject")
    err_client = AsyncMock()
    err_client.head_object.side_effect = forbidden

    async def err_factory() -> Any:
        return err_client

    with pytest.raises(ClientError):
        async with S3AsyncFileHandle(
            client_factory=err_factory,
            bucket="b",
            blob="k",
            prefix="s3",
            mode="ab",
            upload_interval=0,
        ) as f:
            await f.write(b"x")
    with pytest.raises(ClientError):
        async with S3AsyncFileHandle(
            client_factory=err_factory,
            bucket="b",
            blob="k",
            prefix="s3",
            mode="ab",
            upload_interval=0,
        ):
            pass

    # Catching an upload_part error inside `async with` must not publish partial object on close()
    abort_client = AsyncMock()
    abort_client.create_multipart_upload.return_value = {"UploadId": "u-abort-async"}
    abort_client.upload_part.side_effect = RuntimeError("part boom")

    async def abort_factory() -> Any:
        return abort_client

    async with S3AsyncFileHandle(
        client_factory=abort_factory,
        bucket="b",
        blob="k",
        prefix="s3",
        mode="wb",
        chunk_size=S3_MIN_PART_SIZE,
        upload_interval=0,
    ) as f:
        with pytest.raises(RuntimeError, match="part boom"):
            await f.write(b"Z" * S3_MIN_PART_SIZE)
    assert abort_client.abort_multipart_upload.call_count == 1
    assert abort_client.put_object.call_count == 0
    assert abort_client.complete_multipart_upload.call_count == 0


async def test_path_info_issues_one_listing_and_no_point_probes() -> None:
    """path_info answers from one capped listing, with no per-path metadata/HEAD probes."""
    _skip_if_no_gcs_async()
    storage = _FakeStorage({"mdir/child.txt": ("2026-01-02T03:04:05Z", b"x")})
    gs_client = _MockGSAsyncClient(storage)

    with (
        patch.object(storage, "list_objects", wraps=storage.list_objects) as gs_list,
        patch.object(storage, "download_metadata", wraps=storage.download_metadata) as gs_meta,
    ):
        assert await gs_client.path_info("gs://bkt/missing") == (False, False)
        assert gs_list.call_count == 1
        assert gs_list.call_args.kwargs["params"] == {"prefix": "missing", "maxResults": 3}
        assert gs_meta.call_count == 0

        gs_list.reset_mock()
        assert await gs_client.path_info("gs://bkt/mdir") == (True, True)
        assert gs_list.call_count == 1
        assert gs_list.call_args.kwargs["params"] == {"prefix": "mdir", "maxResults": 3}
        assert gs_meta.call_count == 0

    s3_client = AsyncS3Client()
    raw = await s3_client._get_client()
    prefix = f"panpath-probe-{os.getpid()}"
    await s3_client.write_bytes(f"s3://{S3_BUCKET}/{prefix}/child.txt", b"x")
    try:
        with (
            patch.object(raw, "list_objects_v2", wraps=raw.list_objects_v2) as s3_list,
            patch.object(raw, "head_object", wraps=raw.head_object) as s3_head,
        ):
            assert await s3_client.path_info(
                f"s3://{S3_BUCKET}/{prefix}-missing"
            ) == (False, False)
            assert s3_list.call_count == 1
            assert s3_list.call_args.kwargs["MaxKeys"] == 3
            assert s3_head.call_count == 0

            s3_list.reset_mock()
            assert await s3_client.path_info(f"s3://{S3_BUCKET}/{prefix}") == (True, True)
            assert s3_list.call_count == 1
            assert s3_list.call_args.kwargs["MaxKeys"] == 3
            assert s3_head.call_count == 0
    finally:
        await s3_client.delete(f"s3://{S3_BUCKET}/{prefix}/child.txt")
        await s3_client.close()
