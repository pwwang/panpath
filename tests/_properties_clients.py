"""Property tests for cloud client fix families (errors, copy, symlinks, touch,
pagination, lifecycle)."""

import asyncio
from functools import partial

import pytest
from botocore.exceptions import ClientError
from hypothesis import given, strategies as st

from panpath.clients import AsyncClient
from panpath.gs_async_client import GCS_COPY_MAX_BYTES_PER_CALL, GCS_COPY_TIMEOUT

from ._properties_fakes import (
    _GSClient,
    _GSResponseError,
    _GSStorage,
    _SETTINGS,
    _S3AsyncClient,
    _S3AsyncRaw,
    _S3Raw,
    _key_part,
    _name,
    _s3_client,
)


@_SETTINGS
@given(
    status=st.one_of(st.sampled_from([401, 403, 404]), st.integers(100, 599), st.none()),
    code=st.one_of(
        st.sampled_from(["NoSuchKey", "NoSuchBucket", "404", "AccessDenied", "Forbidden", "403"]),
        st.text(
            alphabet=st.characters(min_codepoint=33, max_codepoint=126),
            min_size=1,
            max_size=10,
        ),
    ),
)
def test_error_mapping(status, code):
    """Rule: async GCS read/delete map HTTP 404 to FileNotFoundError and 401/403
    to PermissionError chained from the original; S3 reads map not-found and
    access-denied codes the same way; every other error propagates unchanged.

    Guards cc5d96f (GCS async HTTP mapping) and 0200578 (S3 PermissionError).
    """
    gcs_error = _GSResponseError(status)
    gcs_expected = (
        FileNotFoundError if status == 404 else PermissionError if status in (401, 403) else None
    )
    storage = _GSStorage()
    storage.download_error = gcs_error
    storage.delete_error = gcs_error
    gcs = _GSClient(storage)

    async def check_gcs(operation):
        if gcs_expected is None:
            with pytest.raises(type(gcs_error)) as exc_info:
                await operation()
            assert exc_info.value is gcs_error
        else:
            with pytest.raises(gcs_expected) as exc_info:
                await operation()
            assert exc_info.value.__cause__ is gcs_error

    async def gcs_calls():
        await check_gcs(partial(gcs.read_bytes, "gs://b/k"))
        await check_gcs(partial(gcs.delete, "gs://b/k"))

    asyncio.run(gcs_calls())

    plain = RuntimeError("plain backend failure")
    storage.download_error = plain
    with pytest.raises(RuntimeError) as exc_info:
        asyncio.run(gcs.read_bytes("gs://b/k"))
    assert exc_info.value is plain

    s3_expected = (
        FileNotFoundError
        if code in ("NoSuchKey", "NoSuchBucket", "404")
        else PermissionError if code in ("AccessDenied", "Forbidden", "403") else None
    )

    def sync_read():
        error = ClientError({"Error": {"Code": code}}, "GetObject")
        raw = _S3Raw()
        raw.get_object_error = error
        client = _s3_client(raw)
        return error, lambda: client.read_bytes("s3://b/k")

    def async_read():
        error = ClientError({"Error": {"Code": code}}, "GetObject")
        client = _S3AsyncClient(_S3AsyncRaw(error))

        def operation():
            asyncio.run(client.read_bytes("s3://b/k"))

        return error, operation

    for make_read in (sync_read, async_read):
        error, operation = make_read()
        if s3_expected is None:
            with pytest.raises(ClientError) as exc_info:
                operation()
            assert exc_info.value is error
        elif s3_expected is FileNotFoundError:
            with pytest.raises(FileNotFoundError):
                operation()
        else:
            with pytest.raises(PermissionError) as exc_info:
                operation()
            assert exc_info.value.__cause__ is error


@_SETTINGS
@given(
    src_size=st.integers(min_value=1, max_value=256),
    case=st.sampled_from(["match", "mismatch", "missing"]),
    delta=st.integers(min_value=1, max_value=16),
    exc_type=st.sampled_from([TimeoutError, asyncio.TimeoutError]),
)
def test_gcs_copy_timeout_size_decides(src_size, case, delta, exc_type):
    """Rule: GCS server-side copy uses a long timeout and a per-call rewrite
    cap; on TimeoutError it succeeds iff the destination size now matches the
    source, otherwise raises a descriptive TimeoutError.

    Guards 9867f1c (let large GCS server-side copies outlive the 10s default).
    """
    storage = _GSStorage()
    storage.put("src", b"x" * src_size)
    if case != "missing":
        target_size = src_size if case == "match" else src_size + delta
        storage.put("dst", b"y" * target_size)
    storage.copy_error = exc_type()
    client = _GSClient(storage)

    if case == "match":
        asyncio.run(client.copy("gs://bucket/src", "gs://bucket/dst"))
    else:
        with pytest.raises(TimeoutError) as exc_info:
            asyncio.run(client.copy("gs://bucket/src", "gs://bucket/dst"))
        message = str(exc_info.value)
        assert "timed out" in message
        assert str(GCS_COPY_TIMEOUT) in message

    assert storage.copy_kwargs is not None
    assert storage.copy_kwargs.get("timeout") == GCS_COPY_TIMEOUT
    assert storage.copy_kwargs.get("params", {}).get("maxBytesRewrittenPerCall") == str(
        GCS_COPY_MAX_BYTES_PER_CALL
    )


@_SETTINGS
@given(parent=_name, link=_name, target=_name, abs_name=_name)
def test_cloud_symlink_metadata_roundtrip(parent, link, target, abs_name):
    """Rule: S3 symlinks write both metadata key spellings, read either one and
    prefer the hyphenated key on conflict; S3 and GCS resolve relative targets
    from the link's parent while leaving absolute targets unchanged.

    Guards 19353e5, d1db3c5 (S3 metadata keys/relative links) and d603319 (GCS
    async relative links).
    """
    raw = _S3Raw()
    s3 = _s3_client(raw)
    link_uri = f"s3://bucket/{parent}/{link}"
    expected_rel = f"s3://bucket/{parent}/{target}"
    s3.symlink_to(link_uri, target)
    meta = raw.objects[("bucket", f"{parent}/{link}")]["Metadata"]
    assert meta["symlink-target"] == target
    assert meta["symlink_target"] == target
    assert s3.is_symlink(link_uri)
    assert s3.readlink(link_uri) == expected_rel

    abs_target = f"s3://other/{abs_name}"
    abs_uri = f"s3://bucket/{parent}/abs"
    s3.symlink_to(abs_uri, abs_target)
    assert s3.readlink(abs_uri) == abs_target

    legacy_uri = f"s3://bucket/{parent}/legacy"
    raw.objects[("bucket", f"{parent}/legacy")] = {
        "Body": b"",
        "Metadata": {"symlink_target": target},
    }
    assert s3.is_symlink(legacy_uri)
    assert s3.readlink(legacy_uri) == expected_rel

    conflict_uri = f"s3://bucket/{parent}/conflict"
    raw.objects[("bucket", f"{parent}/conflict")] = {
        "Body": b"",
        "Metadata": {"symlink-target": target, "symlink_target": target + "_old"},
    }
    assert s3.readlink(conflict_uri) == expected_rel

    storage = _GSStorage()
    gcs = _GSClient(storage)

    async def gcs_roundtrip():
        gcs_uri = f"gs://bucket/{parent}/{link}"
        await gcs.symlink_to(gcs_uri, target)
        assert await gcs.is_symlink(gcs_uri)
        assert await gcs.readlink(gcs_uri) == f"gs://bucket/{parent}/{target}"
        gcs_abs_uri = f"gs://bucket/{parent}/abs"
        gcs_abs_target = f"gs://other/{abs_name}"
        await gcs.symlink_to(gcs_abs_uri, gcs_abs_target)
        assert await gcs.readlink(gcs_abs_uri) == gcs_abs_target

    asyncio.run(gcs_roundtrip())


@_SETTINGS
@given(payload=st.binary(min_size=1, max_size=64), key=_key_part)
def test_touch_preserves_existing_object(payload, key):
    """Rule: touch(exist_ok=True) leaves an existing object untouched and
    touch(exist_ok=False) raises FileExistsError without modifying it.

    Guards 2708910 (preserve existing cloud objects on touch(exist_ok=True)).
    """
    for exist_ok in (True, False):
        raw = _S3Raw()
        raw.put_object(Bucket="bucket", Key=key, Body=payload)
        raw.put_calls = 0
        s3 = _s3_client(raw)
        uri = f"s3://bucket/{key}"
        if exist_ok:
            s3.touch(uri, exist_ok=True)
        else:
            with pytest.raises(FileExistsError):
                s3.touch(uri, exist_ok=False)
        assert raw.objects[("bucket", key)]["Body"] == payload
        assert raw.put_calls == 0

        storage = _GSStorage()
        storage.put(key, payload)
        storage.upload_calls.clear()
        gcs = _GSClient(storage)

        async def check_gcs():
            if exist_ok:
                await gcs.touch(f"gs://bucket/{key}", exist_ok=True)
            else:
                with pytest.raises(FileExistsError):
                    await gcs.touch(f"gs://bucket/{key}", exist_ok=False)

        asyncio.run(check_gcs())
        assert storage.objects[key]["data"] == payload
        assert storage.upload_calls == []


@_SETTINGS
@given(
    count=st.integers(min_value=1001, max_value=1050),
    page_size=st.integers(min_value=50, max_value=400),
    prefix=_name,
)
def test_pagination_returns_every_key_once(count, page_size, prefix):
    """Rule: paginated GCS listings follow nextPageToken until exhausted and
    return every key exactly once.

    Guards 368b0f6 (paginate GCS async listings).
    """
    storage = _GSStorage(page_size=page_size)
    dir_name = f"dir_{prefix}"
    for index in range(count):
        storage.put(f"{dir_name}/f_{index:05d}.txt")
    client = _GSClient(storage)
    got = asyncio.run(client.list_dir(f"gs://bucket/{dir_name}"))
    expected = [f"gs://bucket/{dir_name}/f_{index:05d}.txt" for index in range(count)]
    assert len(got) == count
    assert sorted(got) == expected
    assert len(set(got)) == len(got)


class _FakeSDK:
    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.closed = False

    async def close(self):
        self.closed = True


_AsyncBase = type(
    "_AsyncBase",
    (AsyncClient,),
    {name: (lambda self, *args, **kwargs: None) for name in AsyncClient.__abstractmethods__},
)


class _LifecycleClient(_AsyncBase):
    prefix = ("prop",)

    def __init__(self):
        super().__init__()

    async def _create_client(self):
        return _FakeSDK()

    def _is_client_closed(self, client):
        return client.closed


async def _fetch_async_client(client):
    return await client._get_client()


async def _replace_closed_async_client(client):
    old = await client._get_client()
    old.closed = True
    new = await client._get_client()
    return old, new


@_SETTINGS
@given(n_loops=st.integers(min_value=2, max_value=3))
def test_async_client_lifecycle(n_loops):
    """Rule: async SDK clients are cached per event loop, loop teardown closes
    only that loop's client, and a cached closed client is replaced before it
    is handed out.

    Guards 19353e5 (squashed per-loop cache/loop teardown/closed-client fixes).
    """
    client = _LifecycleClient()
    loops = [asyncio.new_event_loop() for _ in range(n_loops)]
    try:
        sdks = []
        for loop in loops:
            sdk = loop.run_until_complete(_fetch_async_client(client))
            assert sdk.loop is loop
            assert not sdk.closed
            assert loop.run_until_complete(_fetch_async_client(client)) is sdk
            sdks.append(sdk)

        assert len({id(sdk) for sdk in sdks}) == n_loops
        loops[0].run_until_complete(loops[0].shutdown_asyncgens())
        assert sdks[0].closed
        assert not any(sdk.closed for sdk in sdks[1:])

        old, new = loops[1].run_until_complete(_replace_closed_async_client(client))
        assert old is sdks[1]
        assert new is not old
        assert not new.closed
        assert loops[1].run_until_complete(_fetch_async_client(client)) is new
        for loop, sdk in zip(loops[2:], sdks[2:]):
            assert loop.run_until_complete(_fetch_async_client(client)) is sdk
            assert not sdk.closed

        for loop in loops:
            loop.run_until_complete(loop.shutdown_asyncgens())
        assert all(sdk.closed for sdk in sdks)
        assert new.closed
    finally:
        for loop in loops:
            loop.close()
