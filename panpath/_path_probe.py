"""Classification shared by the single-listing ``path_info`` probes."""

from typing import Iterable, Tuple


def classify_listed_names(names: Iterable[str], key: str) -> Tuple[bool, bool]:
    """Return ``(exists, is_dir)`` for *key* from a prefix listing of *names*.

    An exact match means *key* is an object; any ``key + "/"`` name (a
    directory marker or a child) means it is a directory. A directory wins
    when both exist, matching the ``is_dir``-first semantics of the old
    ``(exists(), is_dir())`` pair. Names that merely share the string prefix
    (such as ``key + "x"``) are ignored.
    """
    exists = False
    is_dir = False
    prefix = f"{key}/"
    for name in names:
        if name == key:
            exists = True
        elif name.startswith(prefix):
            exists = True
            is_dir = True
    return exists, is_dir
