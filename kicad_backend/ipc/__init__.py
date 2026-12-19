"""The board backend over KiCad's IPC API, for KiCad builds without Python scripting.

It reads the board as ``read`` describes and writes part assignments as
``write`` describes.
"""

from collections.abc import Sequence
from typing import Any, Optional

from kipy.proto.common.types import base_types_pb2

from .. import BOARD_UNREAD, BoardChanged, BoardLock, BoardUnread, Unsupported
from ..records import BoardInfo, BoardSnapshot, ComponentEdit
from . import read, write
from .client import Connection

# The KiCad version whose write behaviour was checked; an older server is not written to.
FIRST_WRITABLE_KICAD = (10, 99)
# Set to False to leave the board unwritten; assignments then say so and stop.
WRITES_ENABLED = True
NOT_WRITABLE = (
    "This KiCad version is not known to take part assignments over its IPC API "
    "yet, so nothing was written."
)
WRITES_OFF = (
    "Writing part assignments to the board is switched off in this build, so "
    "nothing was written."
)


class IpcBackend:
    """Read the board open in KiCad's PCB editor through the IPC API.

    ``lock`` is the board's lock, shared with the rest of the plugin; without
    one the backend keeps a lock of its own.
    """

    def __init__(
        self,
        connection: Connection,
        *,
        version: tuple[int, int, int],
        lock: Optional[BoardLock] = None,  # noqa: UP045
    ) -> None:
        self._connection = connection
        self._version = version
        self.lock = lock if lock is not None else BoardLock()

    def document(self) -> base_types_pb2.DocumentSpecifier:
        """Return the open PCB document, or raise BoardChanged when KiCad has none."""
        return read.open_document(self._connection)

    def info(self) -> BoardInfo:
        """Identify the open board without reading its footprints."""
        return read.board_info(self.document())

    def snapshot(self) -> BoardSnapshot:
        """Read every footprint of the open board in its Default state."""
        return read.snapshot(self._connection, self.document())

    def _check_writable(self) -> None:
        """Refuse a KiCad older than the one writes were checked against."""
        if not WRITES_ENABLED:
            raise Unsupported(WRITES_OFF)
        if self._version[:2] < FIRST_WRITABLE_KICAD:
            raise Unsupported(NOT_WRITABLE)

    def _targets(
        self, edits: Sequence[ComponentEdit]
    ) -> tuple[Any, list[Any], list[Any]]:
        """Admit the open board, read its footprints and check the batch against them."""
        document = self.document()
        self.lock.admit(read.board_token(document))
        footprints = read.footprints(self._connection, document)
        return document, footprints, write.prepare(footprints, edits)

    def edits_needed(self, edits: Sequence[ComponentEdit]) -> bool:
        """Check a batch against the board without writing anything."""
        with self.lock.watch():
            self.lock.check()
            self._check_writable()
            return bool(self._targets(edits)[2])

    def apply(self, label: str, edits: Sequence[ComponentEdit]) -> BoardSnapshot:
        """Write a batch as one commit, one undo step in KiCad, then read the board again.

        The batch is checked against the footprints just read before anything
        is written, and every footprint is compared with what the write should
        leave. A write that KiCad does not take, or that does not read back as
        written, is taken back; one that cannot be taken back raises
        EditRecoveryFailed. A read that fails once the write is kept, or finds
        another board, raises BoardUnread. The board is never saved.
        """
        with self.lock.watch():
            self.lock.check()
            self._check_writable()
            document, footprints, targets = self._targets(edits)
            if not targets:
                return self.snapshot()
            write.write(self._connection, document, footprints, targets, label)
            try:
                if read.board_token(self.document()) != read.board_token(document):
                    raise BoardChanged("KiCad now has another board")
                return self.snapshot()
            except Exception as error:
                raise BoardUnread(f"{BOARD_UNREAD} ({error})") from error


__all__ = ["FIRST_WRITABLE_KICAD", "IpcBackend", "NOT_WRITABLE", "WRITES_OFF"]
