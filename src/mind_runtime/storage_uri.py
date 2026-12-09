"""RFC 8089 SQLite read-only URI helper and cross-platform atomic link fallback.

``Path.resolve().as_uri()`` properly percent-encodes ``#`` (``%23``), spaces
(``%20``), ``?`` (``%3F``), ``%`` (``%25``), and Windows drive letters.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path

_LINK_FALLBACK_ERRNOS = frozenset({errno.EPERM, errno.EACCES, errno.EXDEV})
_LINK_FALLBACK_WINERRORS = frozenset({1, 5, 17, 1314})


def sqlite_readonly_uri(path: str | Path) -> str:
    """Build a percent-encoded ``file://...`` SQLite read-only URI."""
    resolved = Path(path).resolve()
    return f"{resolved.as_uri()}?mode=ro"


def link_or_exclusive_copy(src: Path, dst: Path) -> None:
    """Hard-link ``src`` to ``dst``, falling back to fsynced ``xb`` copy if unsupported.

    Preserves ``FileExistsError`` semantics when ``dst`` already exists.
    """
    try:
        os.link(src, dst)
        return
    except FileExistsError:
        raise
    except OSError as exc:
        winerr = getattr(exc, "winerror", None)
        if exc.errno not in _LINK_FALLBACK_ERRNOS and winerr not in _LINK_FALLBACK_WINERRORS:
            raise
    data = src.read_bytes()
    with open(dst, "xb") as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
