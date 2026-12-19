"""Open the JLCPCB Tools window on a KiCad that is read through its IPC API."""

from collections.abc import Callable
import sys
from typing import Any, Optional

# The oldest KiCad this entry is for: builds without Python scripting.
FIRST_IPC_ONLY_KICAD = (10, 99)

WX_MISSING = (
    "JLCPCB Tools needs wxPython in the Python interpreter KiCad runs plugins "
    "with (Preferences > Plugins). It was not found."
)


def old_kicad_message(version: tuple[int, int, int]) -> str:
    """Say which button to use on a KiCad that still has Python scripting."""
    return (
        f"On KiCad {version[0]}.{version[1]} use the JLCPCB Tools button of "
        "KiCad's scripting plugins; this button is for KiCad builds without "
        "Python scripting (10.99 and newer)."
    )


def show_message(message: str, wx: Optional[Any] = None) -> None:  # noqa: UP045
    """Tell the user, in a dialog where one can be shown, and always on stderr."""
    print(message, file=sys.stderr)  # noqa: T201
    if wx is not None:
        wx.MessageBox(message, "JLCPCB Tools", wx.OK | wx.ICON_ERROR)
    elif sys.platform == "win32":
        import ctypes  # noqa: PLC0415

        ctypes.windll.user32.MessageBoxW(0, message, "JLCPCB Tools", 0x10)


def main(
    connect: Optional[Callable[[], Any]] = None,  # noqa: UP045
    show: Callable[..., None] = show_message,
) -> int:
    """Connect to the KiCad that started the plugin and run the window.

    Return the process exit code. ``connect`` and ``show`` are for tests.
    """
    try:
        import wx  # noqa: PLC0415
    except ImportError:
        show(WX_MISSING)
        return 1
    # An app first: the dialogs below and the window need one.
    app = wx.App(False)
    try:
        from .kicad_backend import BackendError  # noqa: PLC0415
        from .kicad_backend.ipc import client  # noqa: PLC0415
        from .kicad_backend.ipc.host import IpcHost  # noqa: PLC0415

        try:
            connection, version, text = (connect or client.connect)()
        except BackendError as error:
            show(str(error), wx)
            return 1
        if version[:2] < FIRST_IPC_ONLY_KICAD:
            show(old_kicad_message(version), wx)
            return 1
        from .mainwindow import JLCPCBTools  # noqa: PLC0415

        window = JLCPCBTools(None, ipc_host=IpcHost(connection, version, text))
    except Exception as error:  # a window that cannot open must say why
        show(f"JLCPCB Tools could not start: {error}", wx)
        return 1
    window.Center()
    window.Show()
    app.MainLoop()
    return 0
