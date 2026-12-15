"""Shared fakes and Hypothesis helpers for property tests."""

import io
from types import SimpleNamespace

from botocore.exceptions import ClientError
from gcloud.aio.storage.storage import ResponseError
from hypothesis import settings, strategies as st

from panpath.clients import SyncClient
from panpath.cloud import CloudPath
from panpath.gs_async_client import AsyncGSClient
from panpath.s3_async_client import AsyncS3Client
from panpath.s3_client import S3Client

_name = st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=6)
_key_part = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-", min_size=1, max_size=6)
_SETTINGS = settings(max_examples=50, deadline=None)


class _GSResponseError(ResponseError):
    """Minimal ResponseError with a chosen HTTP status (including None)."""

    def __init__(self, status=None, message="synthetic"):
        self.status = status
        self.message = message
        self.args = (message,)
        self.request_info = SimpleNamespace(real_url="https://example.invalid")


class _GSStorage:
    """In-memory GCS Storage double: metadata, listing pages, copy, errors."""

    def __init__(self, page_size=1000):
        self.objects = {}
        self.page_size = page_size
        self.download_error = None
        self.delete_error = None
        self.copy_error = None
        self.copy_kwargs = None
        self.upload_calls = []

    def put(self, name, data=b"", metadata=None):
        self.objects[name] = {"data": bytes(data), "metadata": dict(metadata or {})}

    async def download_metadata(self, bucket_name, blob_name):
        if blob_name not in self.objects:
            raise _GSResponseError(404)
        obj = self.objects[blob_name]
        return {
            "name": blob_name,
            "size": str(len(obj["data"])),
            "metadata": dict(obj["metadata"]),
        }

    async def download(self, bucket_name, blob_name, timeout=None):
        if self.download_error is not None:
            raise self.download_error
        if blob_name not in self.objects:
            raise _GSResponseError(404)
        return self.objects[blob_name]["data"]

    async def upload(self, bucket_name, blob_name, data, metadata=None, timeout=None):
        self.upload_calls.append((bucket_name, blob_name, data, timeout))
        self.put(blob_name, data, metadata)

    async def delete(self, bucket_name, blob_name):
        if self.delete_error is not None:
            raise self.delete_error
        if blob_name not in self.objects:
            raise _GSResponseError(404)
        del self.objects[blob_name]

    async def patch_metadata(self, bucket_name, blob_name, metadata=None):
        if blob_name not in self.objects:
            raise _GSResponseError(404)
        if metadata and "metadata" in metadata:
            self.objects[blob_name]["metadata"].update(metadata["metadata"])

    async def list_objects(self, bucket_name, params=None):
        params = params or {}
        prefix = params.get("prefix", "") or ""
        names = sorted(name for name in self.objects if name.startswith(prefix))
        prefixes = []
        if params.get("delimiter"):
            items = []
            seen = set()
            for name in names:
                rest = name[len(prefix) :]
                if "/" in rest:
                    sub = prefix + rest.split("/", 1)[0] + "/"
                    if sub not in seen:
                        seen.add(sub)
                        prefixes.append(sub)
                else:
                    items.append(name)
            names = items
        start = int(params.get("pageToken", "0") or 0)
        size = int(params.get("maxResults", self.page_size))
        chunk = names[start : start + size]
        response = {"items": [{"name": name} for name in chunk]}
        if prefixes:
            response["prefixes"] = sorted(prefixes)
        if start + size < len(names):
            response["nextPageToken"] = str(start + size)
        return response

    async def copy(self, *args, **kwargs):
        self.copy_kwargs = kwargs
        if self.copy_error is not None:
            raise self.copy_error
        src_blob = args[1]
        self.objects[kwargs.get("new_name")] = dict(self.objects[src_blob])


class _GSClient(AsyncGSClient):
    def __init__(self, storage):
        self.storage = storage

    async def _get_client(self):
        return self.storage


class _S3Raw:
    def __init__(self):
        self.objects = {}
        self.put_calls = 0
        self.get_object_error = None

    def put_object(self, Bucket, Key, Body=b"", Metadata=None):
        self.put_calls += 1
        self.objects[(Bucket, Key)] = {
            "Body": bytes(Body),
            "Metadata": dict(Metadata or {}),
        }

    def head_object(self, Bucket, Key):
        obj = self.objects.get((Bucket, Key))
        if obj is None:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {"Metadata": dict(obj["Metadata"]), "ContentLength": len(obj["Body"])}

    def get_object(self, Bucket, Key):
        if self.get_object_error is not None:
            raise self.get_object_error
        obj = self.objects[(Bucket, Key)]
        return {"Body": io.BytesIO(obj["Body"])}

    def copy_object(self, Bucket, Key, CopySource, Metadata=None, MetadataDirective=None):
        src = self.objects[(CopySource["Bucket"], CopySource["Key"])]
        self.objects[(Bucket, Key)] = {
            "Body": src["Body"],
            "Metadata": dict(Metadata if Metadata is not None else src["Metadata"]),
        }


class _S3AsyncRaw:
    def __init__(self, error):
        self.error = error

    async def get_object(self, **kwargs):
        raise self.error


class _S3AsyncClient(AsyncS3Client):
    def __init__(self, raw):
        self.raw = raw

    async def _get_client(self):
        return self.raw


def _s3_client(raw):
    client = object.__new__(S3Client)
    client._client = raw
    return client


class _GSSyncBucket:
    def __init__(self, names):
        self.names = names

    def list_blobs(self, prefix=""):
        return [SimpleNamespace(name=n) for n in self.names if n.startswith(prefix)]


class _GSSyncStorage:
    def __init__(self, names):
        self.names = names

    def bucket(self, name):
        return _GSSyncBucket(self.names)


_SyncBase = type(
    "_SyncBase",
    (SyncClient,),
    {name: (lambda self, *args, **kwargs: None) for name in SyncClient.__abstractmethods__},
)


class _MemClient(_SyncBase):
    prefix = ("mem",)

    def __init__(self):
        self.files = {}
        self.dirs = set()

    def exists(self, path):
        bucket, key = self._parse_path(path)
        clean = key.strip("/")
        if (bucket, clean) in self.dirs or (bucket, key) in self.files:
            return True
        return any(b == bucket and k.startswith(clean + "/") for b, k in self.files)

    def is_dir(self, path):
        bucket, key = self._parse_path(path)
        clean = key.strip("/")
        return (bucket, clean) in self.dirs or any(
            b == bucket and k.startswith(clean + "/") for b, k in self.files
        )

    def list_dir(self, path):
        bucket, key = self._parse_path(path)
        prefix = key.strip("/")
        if prefix:
            prefix += "/"
        entries = set()
        for b, k in self.files:
            if b != bucket or not k.startswith(prefix):
                continue
            rest = k[len(prefix) :]
            if not rest:
                continue
            if "/" in rest:
                entries.add(f"mem://{bucket}/{prefix}{rest.split('/', 1)[0]}")
            else:
                entries.add(f"mem://{bucket}/{prefix}{rest}")
        for b, k in self.dirs:
            if b != bucket or not k.startswith(prefix):
                continue
            rest = k[len(prefix) :]
            if rest and "/" not in rest:
                entries.add(f"mem://{bucket}/{prefix}{rest}")
        return sorted(entries)

    def open(self, path, mode="r", encoding=None, **kwargs):
        if "r" not in mode:
            raise NotImplementedError("memory double is read-only")
        bucket, key = self._parse_path(path)
        if (bucket, key) in self.files:
            return io.BytesIO(self.files[(bucket, key)])
        if self.is_dir(path):
            raise IsADirectoryError(path)
        raise FileNotFoundError(path)

    def delete(self, path):
        bucket, key = self._parse_path(path)
        if (bucket, key) not in self.files:
            raise FileNotFoundError(path)
        del self.files[(bucket, key)]

    def rmdir(self, path):
        bucket, key = self._parse_path(path)
        clean = key.strip("/")
        if (bucket, clean) not in self.dirs:
            raise FileNotFoundError(path)
        self.dirs.remove((bucket, clean))


class _MemPath(CloudPath):
    @classmethod
    def _create_default_client(cls):
        raise NotImplementedError

    @classmethod
    def _create_default_async_client(cls):
        raise NotImplementedError


async def _collect(agen):
    return [item async for item in agen]
