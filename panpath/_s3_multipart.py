"""Pure-Python helpers and constants for S3 multipart streaming uploads."""

from __future__ import annotations

import time
import warnings
from typing import List, Optional

# AWS S3 multipart upload constraints
S3_MIN_PART_SIZE = 5 * 1024 * 1024  # 5 MiB minimum for every non-final part
S3_MAX_UPLOAD_PART_SIZE = 64 * 1024 * 1024  # 64 MiB cap per upload_part call
S3_MAX_COPY_PART_SIZE = 5 * 1024 * 1024 * 1024  # 5 GiB max single upload_part_copy
S3_COPY_SLICE_SIZE = 1024 * 1024 * 1024  # 1 GiB slice when existing object > 5 GiB


def is_s3_not_found(exc: Exception) -> bool:
    """Return True if an S3 ClientError indicates the object does not exist."""
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return False
    return (
        response.get("Error", {}).get("Code") in ("NoSuchKey", "404")
        or response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404
    )


def s3_copy_part_ranges(total_size: int) -> List[Optional[str]]:
    """Compute ``CopySourceRange`` headers to copy an existing object into parts.

    - ``total_size <= 0``: empty list (nothing to copy).
    - ``total_size <= 5 GiB``: ``[None]`` (single ``upload_part_copy`` without range).
    - ``total_size > 5 GiB``: 1 GiB slices while ``remaining > 5 GiB``, followed by a
      single final slice of ``remaining`` bytes (strictly in ``(4 GiB, 5 GiB]``, so
      always ``>= 5 MiB`` and ``<= 5 GiB``).
    """
    if total_size <= 0:
        return []
    if total_size <= S3_MAX_COPY_PART_SIZE:
        return [None]

    ranges: List[Optional[str]] = []
    start = 0
    while total_size - start > S3_MAX_COPY_PART_SIZE:
        end = start + S3_COPY_SLICE_SIZE - 1
        ranges.append(f"bytes={start}-{end}")
        start = end + 1
    ranges.append(f"bytes={start}-{total_size - 1}")
    return ranges


def s3_upload_wait_seconds(
    upload_interval: float,
    last_upload_time: Optional[float],
) -> float:
    """Return seconds to sleep before the next S3 upload call (0.0 if none)."""
    if upload_interval <= 0 or last_upload_time is None:
        return 0.0
    remaining = upload_interval - (time.time() - last_upload_time)
    return remaining if remaining > 0 else 0.0


def warn_if_upload_threshold(upload_count: int, threshold: int) -> None:
    """Emit ResourceWarning when actual S3 upload count hits ``threshold``."""
    if upload_count == threshold:
        warnings.warn(
            f"File handle has flushed {upload_count} times. "
            "Consider using larger chunk_size or buffering writes to reduce "
            "cloud API calls. Set upload_warning_threshold=-1 to suppress "
            "this warning.",
            ResourceWarning,
            stacklevel=4,
        )
