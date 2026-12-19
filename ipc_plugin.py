"""Start JLCPCB Tools from KiCad's toolbar on a KiCad without Python scripting.

KiCad runs this file as a script. The plugin's folder name is not an
importable name, so the package is loaded from its path. ``pcbnew`` is
blocked first: the interpreter may be able to import the module of another
KiCad, and this plugin must never touch it.
"""

import importlib.util
import os
import sys

sys.modules["pcbnew"] = None  # ensure nothing here imports another KiCad's pcbnew

_HERE = os.path.dirname(os.path.abspath(__file__))
_SPEC = importlib.util.spec_from_file_location(
    "kicad_jlcpcb_tools",
    os.path.join(_HERE, "__init__.py"),
    submodule_search_locations=[_HERE],
)
_PACKAGE = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _PACKAGE
_SPEC.loader.exec_module(_PACKAGE)

from kicad_jlcpcb_tools import ipc_entry  # noqa: E402

if __name__ == "__main__":
    sys.exit(ipc_entry.main())
