"""The one door to KiCad's IPC API, with a short list of what may pass.

The plugin talks to KiCad through raw protocol messages and never through
``kipy``'s item wrappers: those lag KiCad's server and cannot read every board
(kicad-python 0.8.0 fails on a footprint holding a reference point). Only the
commands named in ``ALLOWED`` are sent, so a new use of the API is a visible
change here.
"""

from collections.abc import Iterator
from contextlib import contextmanager
import logging
import os
import threading
from typing import Any, Optional, TypeVar

from kipy.client import KiCadClient
from kipy.errors import ApiError, ConnectionError as KipyConnectionError
from kipy.proto.common import ApiStatusCode, commands

from .. import BackendError, BoardChanged

_LOGGER = logging.getLogger(__name__)

# The commands the plugin sends, by message name.
ALLOWED = frozenset(
    {
        "GetVersion",
        "GetOpenDocuments",
        "GetItems",
        "GetBoundingBox",
        "GetBoardOrigin",
        "BeginCommit",
        "EndCommit",
        "UpdateItems",
        "RunAction",
    }
)
# Commands only the fabrication path may send, inside ``Connection.fabrication()``:
# they change nothing of the board's content except its zone fills, or read what
# the export needs.
FABRICATION_ONLY = frozenset(
    {
        "RefillZones",
        "Ping",
        "SaveDocumentToString",
        "GetKiCadBinaryPath",
        "GetBoardEnabledLayers",
        "GetBoardLayerName",
    }
)
# The one editor action the plugin runs: undo, to take back a write it made
# and could not verify. Dropping a commit after items were updated leaves
# KiCad's groups pointing at stale footprints, so a bad write is committed and
# undone instead.
UNDO_ACTION = "common.Interactive.undo"

BUSY = "KiCad is busy; close any open dialog in the PCB editor and try again."
LOST = "The connection to KiCad was lost. Reopen JLCPCB Tools."
NO_SOCKET = (
    "JLCPCB Tools must be started from KiCad's PCB editor: KiCad did not say "
    "which instance to talk to (KICAD_API_SOCKET is not set)."
)

R = TypeVar("R")


class Busy(BackendError):
    """KiCad answered that it is busy: a tool or dialog is open, or it is filling zones.

    It is raised before KiCad does anything with the request, so nothing was
    staged or changed by the call that got it.
    """


class Connection:
    """Send allowed commands to KiCad, on the thread that made the connection.

    ``client`` is anything with ``send(command, response_type)``, as
    ``kipy.client.KiCadClient`` has. The plugin runs on the wx main thread
    and so does every call; a call from another thread is refused, so a
    worker thread cannot talk to KiCad while the window does.
    """

    def __init__(self, client: Any) -> None:
        self._client = client
        self._thread = threading.current_thread()
        self._fabricating = 0

    @contextmanager
    def fabrication(self) -> Iterator[None]:
        """Allow the commands only fabrication sends, for the block."""
        self._fabricating += 1
        try:
            yield
        finally:
            self._fabricating -= 1

    @contextmanager
    def patience(self, timeout_ms: int) -> Iterator[None]:
        """Wait up to ``timeout_ms`` for each answer in the block.

        A large batch takes KiCad longer than a read does. It sets the
        socket's own timeouts, so a client without a socket (a test) is
        unaffected.
        """
        socket = getattr(self._client, "_conn", None)
        if socket is None:
            yield
            return
        before = (socket.recv_timeout, socket.send_timeout)
        socket.recv_timeout = socket.send_timeout = timeout_ms
        try:
            yield
        finally:
            socket.recv_timeout, socket.send_timeout = before

    def send(self, command: Any, response_type: type[R]) -> R:
        """Send one command and return KiCad's answer.

        Raise BackendError for a command that is not allowed, a call from
        another thread, a busy KiCad or a lost connection; ApiError passes
        through otherwise.
        """
        name = type(command).__name__
        if name not in ALLOWED and not (name in FABRICATION_ONLY and self._fabricating):
            raise BackendError(f"The IPC command {name} is not allowed")
        if name == "RunAction" and command.action != UNDO_ACTION:
            raise BackendError(f"The editor action {command.action} is not allowed")
        if threading.current_thread() is not self._thread:
            raise BackendError(
                "KiCad may only be called from the thread that opened it"
            )
        try:
            return self._client.send(command, response_type)
        except ApiError as error:
            if getattr(error, "code", None) == ApiStatusCode.AS_BUSY:
                raise Busy(BUSY) from error
            raise
        except KipyConnectionError as error:
            raise BackendError(f"{LOST} ({error})") from error


def socket_from_environment() -> str:
    """Return the socket KiCad gave this plugin, or raise BackendError.

    Never fall back to a default socket: that would be some other KiCad
    instance than the one that started the plugin.
    """
    socket = os.environ.get("KICAD_API_SOCKET", "")
    if not socket:
        raise BackendError(NO_SOCKET)
    return socket


def connect(
    socket: Optional[str] = None,  # noqa: UP045
    *,
    timeout_ms: int = 10_000,
) -> tuple[Connection, tuple[int, int, int], str]:
    """Connect to the KiCad that started the plugin.

    Return the connection, the server's (major, minor, patch) and its full
    version text.
    """
    socket = socket if socket is not None else socket_from_environment()
    client = KiCadClient(
        socket,
        "jlcpcb-tools",
        os.environ.get("KICAD_API_TOKEN", ""),
        timeout_ms,
    )
    connection = Connection(client)
    try:
        answer = connection.send(commands.GetVersion(), commands.GetVersionResponse)
    except BackendError:
        raise
    except Exception as error:
        raise BoardChanged(f"KiCad did not answer ({error})") from error
    version = answer.version
    return (
        connection,
        (version.major, version.minor, version.patch),
        version.full_version,
    )
