"""Property tests for historical panpath fix families.

Split by family into helper modules to keep each file readable while this
module remains the collection entry point.
"""

from ._properties_clients import (
    test_async_client_lifecycle,
    test_cloud_symlink_metadata_roundtrip,
    test_error_mapping,
    test_gcs_copy_timeout_size_decides,
    test_pagination_returns_every_key_once,
    test_touch_preserves_existing_object,
)
from ._properties_local import (
    test_local_copy_metadata_tolerance,
    test_local_glob_parity,
    test_local_walk_matches_pathlib_and_skips_symlink_dirs,
)
from ._properties_paths import (
    test_cloud_path_algebra_preserves_clients,
    test_gcs_async_glob_keeps_directory_prefix,
    test_gs_walk_yields_no_empty_names,
    test_rename_cross_storage_directory_copies_subtree,
    test_scheme_normalization_and_cross_storage,
)

__all__ = [
    "test_async_client_lifecycle",
    "test_cloud_path_algebra_preserves_clients",
    "test_cloud_symlink_metadata_roundtrip",
    "test_error_mapping",
    "test_gcs_async_glob_keeps_directory_prefix",
    "test_gcs_copy_timeout_size_decides",
    "test_gs_walk_yields_no_empty_names",
    "test_local_copy_metadata_tolerance",
    "test_local_glob_parity",
    "test_local_walk_matches_pathlib_and_skips_symlink_dirs",
    "test_pagination_returns_every_key_once",
    "test_rename_cross_storage_directory_copies_subtree",
    "test_scheme_normalization_and_cross_storage",
    "test_touch_preserves_existing_object",
]
