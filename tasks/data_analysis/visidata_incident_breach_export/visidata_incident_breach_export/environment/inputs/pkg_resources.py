"""Minimal compatibility surface required by Debian's VisiData launcher."""

from __future__ import annotations

import importlib
from pathlib import Path


def resource_filename(package: str, resource: str) -> str:
    module = importlib.import_module(package)
    module_file = getattr(module, "__file__", None)
    if module_file is None:
        raise ValueError(f"package has no filesystem location: {package}")
    return str(Path(module_file).resolve().parent / resource)
