#!/usr/bin/env python3
"""Conformance adapter for the Rust core (``kvsig_native``) behind the Python API.

The same protocol and the same library calls as ``python_adapter.py``, with the
native backend forced: if ``kvsig_native`` is not installed this fails loudly
instead of quietly testing the pure-Python code.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ["KVSIG_IMPL"] = "native"
sys.path.insert(0, str(Path(__file__).resolve().parent))

import kvsig  # noqa: E402
import python_adapter  # noqa: E402

assert kvsig.IMPL == "native", "the native backend did not load"


_handle = python_adapter.handle


def handle(req):
    out = _handle(req)
    if req.get("op") == "info" and out.get("ok"):
        import kvsig_native

        out["name"] = "kvsig-native"
        out["version"] = kvsig_native.__version__
    return out


if __name__ == "__main__":
    python_adapter.handle = handle
    python_adapter.main()
