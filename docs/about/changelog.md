# Changelog

## [0.5.3]

- perf: fast CloudPath operations and six path invariants (#14)
- test: property tests for fix families + async signature parity (#15)

## [0.5.2]

- fix: let large GCS server-side copies outlive the 10s default
- test: align GCS fake storage with copy/download/upload kwargs

## [0.5.1]

- fix: tolerate refused metadata updates in local copy and copytree (#12)

## [0.5.0]

- perf: stream S3 writes with multipart upload and server-side upload_part_copy append (#10)
- perf: answer (exists, is_dir) from a single listing in path_info (#11)

## [0.4.14]

- fix(tests): unbreak CI under moto 5.2.6 request-only setup_class (#9)
- fix: paginate GCS async listings and support markerless/concurrent tree ops
- perf: use server-side rewriteTo copy on GCS and optimize cross-storage chunking
- feat,fix: add AsyncClient.list_dir_details and normalize cloud stat timestamps
- perf: support HTTP Range stream opens and large forward seek reopens
- test: add S3 and offline unit tests for pagination, timestamps, range reads, and copy

## [0.4.13]

- fix: preserve existing cloud object content and metadata on `touch(exist_ok=True)` across all sync/async cloud clients
- fix: avoid yielding subdirectories twice in `LocalPath.a_glob("**")` and `a_rglob("**")` on Python 3.13+
- fix: match `pathlib.Path.walk()` semantics and parameters in `LocalPath.walk()` backport on Python < 3.12
- fix: drop `aiofiles` gate from `LocalPath.a_rmtree()` and delegate local `a_copytree()` to `copytree()`
- fix: preserve directory symlinks in `LocalPath.copytree()` when `follow_symlinks=False`
- fix: raise `PermissionError` when S3 `read_bytes()` is access-denied
- fix: map GCS async HTTP errors (`404` -> `FileNotFoundError`, `401`/`403` -> `PermissionError`) instead of raising `FileNotFoundError` for all errors
- fix: raise `FileNotFoundError` instead of `google.cloud.exceptions.NotFound` from `GSSyncFileHandle`
- fix: use hyphenated `symlink-target` S3 user metadata key with backward-compatible read fallback and dual-key writes
- fix: fix `CloudPath.rename()` for directories, markerless cloud directories, string targets, missing sources, and denied existence probes
- fix: fix `LocalPath.a_walk()` top-down ordering and avoid recursing into symlinked directories
- fix: fix `LocalPath.a_resolve()`, `a_copy()`, `rmtree()`, and `a_rmtree()` semantics and symlink handling
- fix: fix `LocalPath.__init__` on Python 3.12+ and preserve legacy `_expception_as_filenotfound` file handle hook spelling
- fix: deduplicate and cache async SDK clients per event loop in `AsyncClient`, preventing closed-loop retention and `close()` races
- perf: stream `LocalPath.a_glob()` and `a_rglob()` lazily via `os.scandir` with constant memory and remove unnecessary `aiofiles` gates from `a_resolve`/`a_copy`/`a_glob`/`a_rglob`
- build: require `azure-storage-blob[aio]` for `async-azure`, `all-async`, and `all` extras and add Python 3.13/3.14 classifiers
- build: drop unused `typing-extensions` runtime dependency and run strict `mypy` in CI
- ci: add Python 3.14 to build matrix, gate PyPI deploy on build matrix, verify tag version against package/wheel version, and pass PyPI credentials via environment variables
- test: run cloud storage tests against local emulators (moto, gcp-storage-emulator, Azurite) by default with `PANPATH_LIVE=1` opt-in
- docs: update client configuration, exception handling, and local emulator endpoint documentation

## [0.4.12]

- fix: ensure `CloudPath.relative_to()` returns a local path
- fix: raise `NotFound` when blob does not exist in `GSSyncFileHandle`
- refactor: remove unsupported `mode` parameter from `touch()` methods in cloud clients
- build: switch build backend to `hatchling` with dynamic version from `panpath/__init__.py`
- chore: update locked dependencies
- docs: add project logo

## [0.4.11]

- chore: migrate from poetry to uv
- style: fix type annotations

## [0.4.10]

- test: skip Azure Blob Storage tests temporarily as the account is expired
- refactor: unify client type handling in Azure, GCS, and S3 path implementations to save package loading time

## [0.4.9]

- fix: enhance symlink resolution in AsyncGSClient to handle relative paths
- fix: improve symlink handling in S3 client to support relative paths

## [0.4.8]

- feat: add copy, copytree, rmdir, and rmtree methods to LocalPath for enhanced file and directory management
- fix: filter out empty values from files in directory yield with walk for all clients
- fix: fix sync rename for cross storage op with directories
- fix: fix subdirectories not included in gs sync walk
- feat: add synchronous rename method to LocalPath with corresponding test
- feat: implement async and sync cross-storage operations for copy and rename in LocalPath
- feat: add backported walk method for directory traversal in LocalPath
- fix: update walk method to use iterator instead of list in LocalPath

## [0.4.7]

- fix: update gcloud-aio-storage version to 9.5 in pyproject.toml (supporting storage.compose)
- fix: ensure unique temporary blob names and cleanup in upload methods for GSAsyncFileHandle and GSSyncFileHandle to avoid rate limit for object mutation operations
- fix: remove unnecessary type ignore comments for PanPath instantiation in cloud and local path implementations

## [0.4.6]

- fix: update loop cleanup registration attributes for Azure, Google Cloud, and S3 clients
- feat: implement upload methods with append semantics for Azure, Google Cloud, and S3 clients; add upload warning threshold

## [0.4.5]

- feat: add follow_symlinks parameter to a_stat methods for better symlink handling

## [0.4.4]

- fix: update async file copying logic to use async for and correct path handling

## [0.4.3]

- fix: correct variable name in fnmatch condition for blob retrieval in AsyncGSClient

## [0.4.2]

- chore: update a_glob method to return AsyncGenerator for asynchronous path matching
- refactor: remove _return_panpath parameter from glob and walk methods in Azure, GS, and S3 clients
- fix: update return types to use AsyncGenerator and Iterator for async methods in path classes
- fix: remove redundant a_replace abstract method from PanPath class
- style: update method signatures to include additional parameters and return types across various clients

## [0.4.1]

- chore: add missing_ok parameter to a_unlink method for optional error handling
- feat: update typing hints to use Iterator for glob and walk methods in GSClient and S3Client

## [0.4.0]

- fix: correct async file read method in README example
- feat: refactor async client methods and enhance LocalPath functionality

## [0.3.0]

### 🚀 New Features

#### Async File Handle Enhancements
- **`tell()` and `seek()` methods**: Added `tell()` and `seek()` methods to async file handle classes for S3, GCS, and Azure clients, enabling better control over file position during async read/write operations

#### Resource Management
- **Async cleanup for GCS**: Implemented async cleanup for active storage instances in `AsyncGSClient`, improving resource management and preventing resource leaks

### 🔧 Refactoring & Architecture Improvements

#### Client Architecture
- **Optimized async client architecture**: Refactored cloud async clients (Azure, GCS, S3) for better code organization and maintainability
- **Sync client refactoring**: Refactored synchronous clients with improved structure and enhanced test coverage
- **Base client classes**: Introduced base `Client`, `SyncClient`, and `AsyncClient` classes for better code reuse and consistency across cloud providers

#### Code Quality
- **Enhanced error handling**: Improved error handling and path parsing logic across all client classes
- **Better code organization**: Consolidated common methods in base classes, reducing code duplication

### 🐛 Bug Fixes

- **Cloud async clients**: Fixed various issues in cloud async clients for more reliable async operations
- **Warning suppression**: Added warning suppression for `FutureWarning` in Google Cloud Storage import

### 🧪 Testing Improvements

- **Increased test coverage**: Significantly improved test coverage across all modules
- **Comprehensive test suites**: Added extensive test suites for all client classes:
  - `AzureBlobClient` tests covering initialization, path parsing, file operations, metadata, symlinks, and directory operations
  - `GSClient` tests with comprehensive coverage of GCS operations
  - `S3Client` tests with thorough validation of S3 operations
  - New `test_cloudpath.py` with 1000+ lines of comprehensive tests
- **Edge case coverage**: Enhanced tests to cover edge cases and error scenarios for robust validation

### 📊 Statistics

- **Test improvements**: Added 2,000+ lines of comprehensive tests
- **Code consolidation**: Removed redundant test files, streamlining the test suite
- **Coverage increase**: Improved overall code coverage with better test organization

---

## [0.2.0] - 2025-12-18

### Overview

Version 0.2.0 represents a major refactoring and enhancement of PanPath, focusing on improved architecture, better async support, and enhanced cloud provider implementations. This release includes significant internal reorganization while maintaining API compatibility.

### 🚀 New Features

#### Enhanced Async File Handle Support
- **Async file handles for all cloud providers**: Implemented native async file handle support for Azure, Google Cloud Storage, and S3 clients
- **Dedicated storage instances**: Enhanced `AsyncGSClient` to manage dedicated Storage instances for file handles, improving resource management and performance

#### Optimized Path Initialization
- **Instance caching**: PanPath now returns existing instances when initialized with the same path, reducing memory overhead and improving performance
- **Python version compatibility**: Enhanced `LocalPath` and `PanPath` initialization to better handle different Python versions

### 🔧 Refactoring & Architecture Improvements

#### Code Organization
- **Base module restructuring**: Renamed `base` module to `cloud` for better clarity and semantic meaning
- **New path classes**: Introduced dedicated path classes for cloud providers:
  - `AzurePath` (renamed from `AzureBlobPath` for consistency)
  - `GSPath` for Google Cloud Storage
  - `S3Path` for Amazon S3
- **Base classes consolidation**: Created `CloudPath` and `AsyncCloudPath` base classes to encapsulate common functionality for synchronous and asynchronous cloud path operations

#### Import Structure Updates
- Updated import paths from `panpath.base` to `panpath.cloud`
- Refactored cloud path implementations (S3, GCS, Azure) to inherit from new base classes
- Consolidated imports across test files to streamline dependencies

#### Registry Improvements
- Registered new path classes in the registry for better URI handling
- Enhanced path routing and resolution

### 📚 Documentation

#### API Documentation
- **mkapi integration**: Adopted mkapi for automated API documentation generation
- **Updated examples**: Refreshed async file reading examples for consistency in PanPath usage
- **Enhanced styling**: Added custom CSS for improved documentation presentation

#### Documentation Updates
- Updated documentation for new path classes and methods
- Improved clarity in async operations guide
- Enhanced provider-specific documentation (S3, GCS, Azure)

### 🧪 Testing Improvements

#### Test Suite Enhancements
- Updated test cases to utilize PanPath for both sync and async operations
- Removed redundant tests for invalid modes and path equality checks
- Enhanced async method checks in tests for S3 and local paths
- Consolidated test dependencies and improved test organization

### 🔄 Breaking Changes

#### Module Renames
- ⚠️ **Import path change**: `panpath.base` → `panpath.cloud`
  - If you were directly importing from `panpath.base`, update to `panpath.cloud`
  - Example: `from panpath.cloud import CloudPath, AsyncCloudPath`

#### Class Renames
- ⚠️ **AzureBlobPath** → **AzurePath**
  - For consistency with other providers (S3Path, GSPath)
  - Direct usage of class names should be updated

### 📊 Statistics

- **61 files changed**: 2,899 insertions, 3,717 deletions
- **Net reduction**: ~800 lines of code while adding significant functionality
- **Improved code quality**: Better separation of concerns and cleaner architecture

## [0.1.0] - 2025-12-17

### Added

- **Core Features**
  - Unified `PanPath` interface for local and cloud storage
  - Support for Amazon S3, Google Cloud Storage, and Azure Blob Storage
  - Synchronous and asynchronous operation modes
  - Pathlib-compatible interface for local files
  - Lazy client loading for better performance

- **Path Operations**
  - All standard pathlib operations (`read_text`, `write_text`, `exists`, etc.)
  - Path manipulation (`parent`, `name`, `stem`, `suffix`, `with_*`)
  - Pattern matching (`glob`, `rglob`, `match`)
  - Directory traversal (`iterdir`, `walk`)

- **Bulk Operations**
  - `rmtree()` - Remove directory and all contents
  - `copy()` - Copy files with cross-storage support
  - `copytree()` - Copy entire directory trees
  - `rename()` - Enhanced rename with cross-storage support

- **Cloud Features**
  - Server-side copy optimization (same-backend transfers)
  - Cross-storage transfers (copy between different cloud providers)
  - Automatic multipart upload for large files
  - Cloud-specific properties (`cloud_prefix`, `key`, `bucket`)

- **Async Support**
  - Full async/await support for all operations
  - `AsyncPanPath` for always-async usage
  - Async context managers for file operations
  - Parallel async operations with `asyncio.gather`

- **Developer Experience**
  - Type hints throughout
  - Optional dependencies (install only what you need)
  - Comprehensive test suite with 114+ passing tests
  - Cloudpathlib compatibility layer

- **Documentation**
  - Complete Material for MkDocs documentation
  - Getting started guides
  - User guide with examples
  - Provider-specific documentation
  - API reference
  - Migration guides from pathlib and cloudpathlib

### Changed

- N/A (initial release)

### Deprecated

- N/A (initial release)

### Removed

- N/A (initial release)

### Fixed

- N/A (initial release)

### Security

- N/A (initial release)

## [Unreleased]

### Planned Features

- File caching support
- Progress callbacks for bulk operations
- Streaming uploads and downloads
- Additional cloud provider support
- Performance optimizations
- Enhanced error messages

---

## Release Notes

### Version 0.1.0 - Initial Release

This is the initial release of PanPath, providing a unified interface for working with local and cloud storage.

**Highlights:**

✨ **Unified API** - Same interface for local files, S3, GCS, and Azure
⚡ **Async Support** - Full async/await for high-performance I/O
🔄 **Cross-Storage** - Copy files between different cloud providers
📦 **Optional Dependencies** - Install only what you need
🎯 **Pathlib Compatible** - Drop-in replacement for pathlib.Path

**Supported Operations:**

- Reading and writing files (text and binary)
- Path manipulation and querying
- Directory operations (list, walk, glob)
- Bulk operations (copy, move, delete trees)
- Cross-storage transfers
- Async and sync modes

**Supported Backends:**

- Local filesystem
- Amazon S3 (sync and async)
- Google Cloud Storage (sync and async)
- Azure Blob Storage (sync and async)

**Installation:**

```bash
pip install panpath[all]
```

**Quick Example:**

```python
from panpath import PanPath

# Works the same for local and cloud
local = PanPath("/tmp/file.txt")
s3 = PanPath("s3://bucket/file.txt")
gs = PanPath("gs://bucket/file.txt")

# Same operations
for path in [local, s3, gs]:
    path.write_text("Hello, PanPath!")
    print(path.read_text())
```

---

## Contributing

See [CONTRIBUTING.md](contributing.md) for information on how to contribute to PanPath.

## Links

- [PyPI](https://pypi.org/project/panpath/)
- [GitHub Repository](https://github.com/pwwang/panpath)
- [Documentation](https://pwwang.github.io/panpath)
- [Issue Tracker](https://github.com/pwwang/panpath/issues)
