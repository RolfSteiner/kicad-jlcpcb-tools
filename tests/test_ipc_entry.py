"""The toolbar entry for a KiCad without Python scripting."""

import ast
from collections.abc import Iterator
import json
from pathlib import Path
import subprocess
import sys
from types import ModuleType, SimpleNamespace

import pytest

from .wx_harness import ROOT, load_siblings

pytest.importorskip("kipy")


@pytest.fixture
def entry() -> Iterator[SimpleNamespace]:
    """Load the entry module under a scoped name."""
    with load_siblings(
        "_ipc_entry_tests", ("ipc_entry", "kicad_backend"), {}
    ) as loaded:
        yield SimpleNamespace(entry=loaded["ipc_entry"], api=loaded["kicad_backend"])


def fake_wx(shown: list) -> ModuleType:
    """Return a ``wx`` that records the dialogs it is asked to show."""
    wx = ModuleType("wx")
    wx.OK, wx.ICON_ERROR = 4, 512
    wx.App = lambda _redirect=False: SimpleNamespace(MainLoop=lambda: None)
    wx.MessageBox = lambda message, *_args: shown.append(message)
    return wx


def test_a_missing_wxpython_is_named(
    entry: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without wx the plugin says which interpreter setting to look at."""
    monkeypatch.setitem(sys.modules, "wx", None)
    shown: list = []

    code = entry.entry.main(show=lambda message, *_wx: shown.append(message))

    assert code == 1
    assert shown == [entry.entry.WX_MISSING]
    assert "Preferences > Plugins" in shown[0]


def test_a_kicad_with_python_scripting_is_pointed_to_its_own_button(
    entry: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On KiCad 10.0 the IPC button is refused and the scripting plugin named."""
    dialogs: list = []
    monkeypatch.setitem(sys.modules, "wx", fake_wx(dialogs))
    shown: list = []

    code = entry.entry.main(
        connect=lambda: (object(), (10, 0, 5), "10.0.5"),
        show=lambda message, *_wx: shown.append(message),
    )

    assert code == 1
    assert shown == [
        "On KiCad 10.0 use the JLCPCB Tools button of KiCad's scripting "
        "plugins; this button is for KiCad builds without Python scripting "
        "(10.99 and newer)."
    ]


def test_a_missing_socket_is_reported_and_nothing_connects(
    entry: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Started by hand, without KiCad's socket, the entry refuses; it never guesses one."""
    monkeypatch.setitem(sys.modules, "wx", fake_wx([]))
    monkeypatch.delenv("KICAD_API_SOCKET", raising=False)
    shown: list = []

    code = entry.entry.main(show=lambda message, *_wx: shown.append(message))

    assert code == 1
    assert "KICAD_API_SOCKET" in shown[0]


def test_the_launcher_never_touches_pcbnew(tmp_path: Path) -> None:
    """Even where another KiCad's ``pcbnew`` imports, the launcher blocks it first.

    A ``pcbnew`` module that records its own import is on the path; running
    the launcher up to its entry must neither import it nor run the SWIG
    plugin.
    """
    marker = tmp_path / "pcbnew-imported"
    shadow = tmp_path / "shadow"
    shadow.mkdir()
    (shadow / "pcbnew.py").write_text(f"open({str(marker)!r}, 'w').close()\n")
    program = (
        "import runpy, sys\n"
        f"runpy.run_path({str(ROOT / 'ipc_plugin.py')!r}, run_name='imported')\n"
        "assert sys.modules['pcbnew'] is None\n"
        "assert 'kicad_jlcpcb_tools.ipc_entry' in sys.modules\n"
        "assert 'kicad_jlcpcb_tools.plugin' not in sys.modules\n"
        "assert not any(name.endswith('.mainwindow') for name in sys.modules)\n"
        "print('launcher ok')\n"
    )
    done = subprocess.run(
        [sys.executable, "-B", "-c", program],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(shadow), "SYSTEMROOT": "C:\\Windows"},
        check=False,
    )

    assert done.returncode == 0, done.stderr
    assert "launcher ok" in done.stdout
    assert not marker.exists()


def test_the_window_modules_import_without_pcbnew() -> None:
    """With ``pcbnew`` blocked, the window, fabrication and schematic modules still import."""
    pytest.importorskip("wx")
    program = (
        "import importlib, runpy, sys\n"
        f"runpy.run_path({str(ROOT / 'ipc_plugin.py')!r}, run_name='imported')\n"
        "for name in ('mainwindow', 'fabrication', 'fabrication_ipc',"
        " 'schematicexport', 'kicad_backend.ipc.host'):\n"
        "    importlib.import_module('kicad_jlcpcb_tools.' + name)\n"
        "assert sys.modules['pcbnew'] is None\n"
        "print('imports ok')\n"
    )
    done = subprocess.run(
        [sys.executable, "-B", "-c", program],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode == 0, done.stderr[-2000:]
    assert "imports ok" in done.stdout


def test_the_window_imports_without_kipy_or_pcbnew_where_kicad_has_scripting() -> None:
    """A KiCad with Python scripting has no kicad-python: the window modules must not need it."""
    pytest.importorskip("wx")
    program = (
        "import importlib, sys, types\n"
        "sys.modules['kipy'] = None\n"
        f"package = types.ModuleType('jlc'); package.__path__ = [{str(ROOT)!r}]\n"
        f"sys.path.append({str(ROOT / 'lib')!r})\n"
        "sys.modules['jlc'] = package\n"
        "stub = types.ModuleType('pcbnew'); stub.__getattr__ = lambda name: 0\n"
        "sys.modules['pcbnew'] = stub\n"
        "for name in ('mainwindow', 'fabrication_ipc', 'ipc_findings'):\n"
        "    importlib.import_module('jlc.' + name)\n"
        "print('imports ok')\n"
    )
    done = subprocess.run(
        [sys.executable, "-B", "-c", program],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode == 0, done.stderr[-2000:]
    assert "imports ok" in done.stdout


def test_a_pcbnew_that_fails_to_import_is_a_real_error(tmp_path: Path) -> None:
    """Only a blocked or absent pcbnew falls back to the stand-ins; a broken one surfaces."""
    shadow = tmp_path / "shadow"
    shadow.mkdir()
    (shadow / "pcbnew.py").write_text("raise ImportError('pcbnew is broken here')\n")
    program = (
        "import importlib, sys, types\n"
        f"package = types.ModuleType('jlc'); package.__path__ = [{str(ROOT)!r}]\n"
        f"sys.path.append({str(ROOT / 'lib')!r})\n"
        "sys.modules['jlc'] = package\n"
        "importlib.import_module('jlc.fabrication')\n"
    )
    done = subprocess.run(
        [sys.executable, "-B", "-c", program],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(shadow), "SYSTEMROOT": "C:\\Windows"},
        check=False,
    )

    assert done.returncode != 0
    assert "pcbnew is broken here" in done.stderr


def test_the_manifest_is_valid_and_points_at_the_launcher() -> None:
    """KiCad's own schema accepts the manifest; its entrypoint and icon exist."""
    jsonschema = pytest.importorskip("jsonschema")
    schemas = pytest.importorskip("kipy.packaging").__path__[0]
    schema = json.loads((Path(schemas) / "schemas" / "api.v1.schema.json").read_text())
    manifest = json.loads((ROOT / "plugin.json").read_text())

    jsonschema.validate(manifest, schema)

    (action,) = manifest["actions"]
    assert manifest["runtime"]["type"] == "python"
    assert action["scopes"] == ["pcb"]
    assert (ROOT / action["entrypoint"]).is_file()
    assert all((ROOT / icon).is_file() for icon in action["icons-light"])
    requirements = (ROOT / "requirements.txt").read_text()
    assert "kicad-python==0.8.0" in requirements.splitlines()


def test_the_window_has_few_ipc_branches() -> None:
    """The window keeps its IPC branches few, so upstream changes merge cleanly."""
    tree = ast.parse((ROOT / "mainwindow.py").read_text(encoding="utf-8"))

    def mentions_ipc(node: ast.AST) -> bool:
        return any(
            (isinstance(item, ast.Attribute) and item.attr == "ipc")
            or (isinstance(item, ast.Name) and item.id in {"ipc_host", "_ipc_of"})
            for item in ast.walk(node)
        )

    branches = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.If, ast.IfExp)) and mentions_ipc(node.test)
    ]

    assert len(branches) <= 20
