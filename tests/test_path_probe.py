"""Unit tests for the shared single-listing ``path_info`` classifier."""

import pytest

from panpath._path_probe import classify_listed_names


@pytest.mark.parametrize(
    "names, expected",
    [
        pytest.param([], (False, False), id="no-names"),
        pytest.param(["dir"], (True, False), id="exact-match"),
        pytest.param(["dir/"], (True, True), id="directory-marker"),
        pytest.param(["dir/x"], (True, True), id="child"),
        pytest.param(["dirx"], (False, False), id="string-prefix-sibling"),
        pytest.param(["directory/x", "dir2"], (False, False), id="siblings-only"),
        pytest.param(["dir", "dir/x"], (True, True), id="file-and-child"),
    ],
)
def test_classify_listed_names(names, expected):
    """The classifier maps listed names onto ``(exists, is_dir)``."""
    assert classify_listed_names(names, "dir") == expected


def test_classify_listed_names_dir_wins_over_file():
    """A key that is both an object and a prefix is reported as a directory."""
    assert classify_listed_names(iter(["dir", "dir/x"]), "dir") == (True, True)
