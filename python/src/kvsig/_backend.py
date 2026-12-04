"""Which implementation backs the public API: pure Python or ``kvsig_native``.

``KVSIG_IMPL`` selects it: ``python`` (never load the native module),
``native`` (it must load, or importing kvsig raises) or ``auto`` (the default:
native when ``kvsig_native`` is installed and compatible, else Python).
"""

from __future__ import annotations

import importlib
import os
import warnings
from types import ModuleType

#: The version of the interface between this package and ``kvsig_native``.
#: 2: ``Ids`` gained the component ids of decision 0006.
NATIVE_ABI = 2

ENV_VAR = "KVSIG_IMPL"
_CHOICES = ("python", "native", "auto")


def _select() -> tuple[str, ModuleType | None]:
    want = os.environ.get(ENV_VAR, "auto").strip().lower() or "auto"
    if want not in _CHOICES:
        raise ImportError(f"{ENV_VAR}={want!r} is not one of {', '.join(_CHOICES)}")
    if want == "python":
        return "python", None
    try:
        mod = importlib.import_module("kvsig_native")
    except ImportError as e:
        if want == "native":
            raise ImportError(
                f"{ENV_VAR}=native, but the kvsig_native module is not installed "
                "(pip install 'kvsig[native]')"
            ) from e
        return "python", None
    abi = getattr(mod, "ABI", None)
    if abi != NATIVE_ABI:
        msg = f"kvsig_native has interface version {abi!r}, this kvsig needs {NATIVE_ABI}"
        if want == "native":
            raise ImportError(msg)
        warnings.warn(f"{msg}; using the pure-Python implementation", RuntimeWarning, stacklevel=3)
        return "python", None
    return "native", mod


IMPL, native = _select()
