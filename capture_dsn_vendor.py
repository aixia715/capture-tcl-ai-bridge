"""Locate the vendored capture-dsn-cli tree and put it on sys.path.

A git checkout keeps the library at ``vendor/capture-dsn-cli``. ``install.ps1``
copies the modules the bridge imports to the same directory as this file
(``C:\\tclpython`` by default), which is already the script directory Python
puts on ``sys.path``.
"""

from __future__ import annotations

from pathlib import Path
import sys


VENDOR_RELATIVE = Path("vendor") / "capture-dsn-cli"


class CaptureDsnVendorError(RuntimeError):
    """capture-dsn-cli is not importable from this installation."""


class CaptureDsnError(RuntimeError):
    """A failure safe to show to an agent or a CLI user."""


def vendor_root(anchor: Path | None = None) -> Path:
    """Return the directory that contains ``capture_tcl.py``."""

    here = (anchor or Path(__file__)).resolve().parent
    candidates = (here / VENDOR_RELATIVE, here)
    for candidate in candidates:
        if (candidate / "capture_tcl.py").is_file() and (
            candidate / "capture_circuit" / "__init__.py"
        ).is_file():
            return candidate
    raise CaptureDsnVendorError(
        "capture-dsn-cli is not available. From a git checkout run: "
        "git submodule update --init"
    )


def ensure_import_path(anchor: Path | None = None) -> Path:
    """Insert the vendored tree at the front of ``sys.path`` and return it."""

    root = vendor_root(anchor)
    entry = str(root)
    if entry not in sys.path:
        sys.path.insert(0, entry)
    return root
