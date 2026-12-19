"""What the window needs of KiCad's IPC API beyond reading footprints.

``IpcHost`` is the window's one handle on the IPC session: it names the board,
makes the backend, says which features this KiCad cannot offer, and counts the
order-number placeholders on the silkscreen. ``NoPcbnew`` stands where the
window keeps the ``pcbnew`` module on other KiCads and raises on any use of it,
so a call that was never ported fails loudly instead of quietly doing nothing.
"""

import logging
import time
from typing import Any, Optional

from google.protobuf.empty_pb2 import Empty
from kipy.proto.board import (
    board_commands_pb2 as board_commands,
    board_types_pb2 as board_types,
)
from kipy.proto.common import commands
from kipy.proto.common.types import KiCadObjectType, base_types_pb2

from .. import BackendError, BoardLock
from ..unavailable import unavailable_message
from . import IpcBackend, read
from .board import IpcBoard
from .client import Busy, Connection

_PLACEHOLDER_TEXT = "JLCJLCJLCJLC"
_BARCODE_SIZES_MM = ((5, 5), (8, 8), (10, 10))
_SERIAL_SIZES_MM = ((10, 2), (2, 10))
_SILK_LAYERS = frozenset(
    {board_types.BoardLayer.BL_F_SilkS, board_types.BoardLayer.BL_B_SilkS}
)


class NoPcbnew:
    """The ``pcbnew`` module's place on a KiCad that has none: every use raises."""

    def __getattr__(self, name: str) -> Any:
        """Refuse any attribute, so ``getattr(..., None)`` probes see none."""
        raise AttributeError(
            f"This KiCad has no Python scripting, so pcbnew.{name} does not exist"
        )


class IpcHost:
    """The window's handle on one KiCad IPC session."""

    pcbnew = NoPcbnew()

    def __init__(
        self, connection: Connection, version: tuple[int, int, int], text: str
    ) -> None:
        self.connection = connection
        self.version = version
        self.text = text
        self.board = IpcBoard(connection)

    def version_text(self) -> str:
        """Return KiCad's version for the log and the schematic's header."""
        return self.text

    def unavailable(self, feature: str) -> Optional[str]:  # noqa: UP045
        """Return why a feature is off on this KiCad, or None for one that is not off."""
        return unavailable_message(feature, self.version)

    def board_identity(self) -> str:
        """Name the open board; see ``read.board_token`` for what that cannot tell."""
        return read.board_token(read.open_document(self.connection))

    def board_file_name(self) -> str:
        """Return the open board's file."""
        return read.board_file(read.open_document(self.connection))

    def backend(self, lock: BoardLock) -> IpcBackend:
        """Return the board backend, sharing the window's board lock."""
        return IpcBackend(self.connection, version=self.version, lock=lock)

    def count_order_placeholders(self, logger: logging.Logger) -> int:
        """Count the JLC order, 2D barcode and serial placeholders on the silkscreen."""
        document = read.open_document(self.connection)
        count = 0
        for text in self._items(
            document, KiCadObjectType.KOT_PCB_TEXT, board_types.BoardText
        ):
            if (
                text.layer in _SILK_LAYERS
                and text.text.text.strip() == _PLACEHOLDER_TEXT
            ):
                logger.info(
                    "Found placeholder for order number at %.1f/%.1f.",
                    text.text.position.x_nm / 1e6,
                    text.text.position.y_nm / 1e6,
                )
                count += 1
        for shape in self._items(
            document, KiCadObjectType.KOT_PCB_SHAPE, board_types.BoardGraphicShape
        ):
            if shape.layer not in _SILK_LAYERS or not shape.shape.HasField("rectangle"):
                continue
            if shape.shape.attributes.fill.fill_type != base_types_pb2.GFT_FILLED:
                continue
            rectangle = shape.shape.rectangle
            width = abs(rectangle.bottom_right.x_nm - rectangle.top_left.x_nm) / 1e6
            height = abs(rectangle.bottom_right.y_nm - rectangle.top_left.y_nm) / 1e6
            centre = (
                (rectangle.top_left.x_nm + rectangle.bottom_right.x_nm) / 2e6,
                (rectangle.top_left.y_nm + rectangle.bottom_right.y_nm) / 2e6,
            )
            if (width, height) in _BARCODE_SIZES_MM:
                logger.info(
                    "Found placeholder for 2D barcode (%dmm x %dmm) at %.1f/%.1f.",
                    width,
                    height,
                    *centre,
                )
                count += 1
            if (width, height) in _SERIAL_SIZES_MM:
                logger.info(
                    "Found placeholder for serial number at %.1f/%.1f.", *centre
                )
                count += 1
        return count

    def _items(self, document: Any, kind: int, message: Any) -> list[Any]:
        """Read every board item of one kind, unpacked as ``message``."""
        return list(read.unpacked(read.items(self.connection, document, kind), message))

    # What fabrication needs: all of it read-only, except the refill of zones.

    def cli_path(self) -> str:
        """Return the path of the kicad-cli of the KiCad running, as KiCad says it, never one from PATH."""
        with self.connection.fabrication():
            return self.connection.send(
                commands.GetKiCadBinaryPath(binary_name="kicad-cli"),
                commands.PathResponse,
            ).path

    def board_text(self) -> str:
        """Return the open board as KiCad would save it, without saving anything."""
        document = read.open_document(self.connection)
        command = commands.SaveDocumentToString()
        command.document.CopyFrom(document)
        with self.connection.fabrication():
            return self.connection.send(
                command, commands.SavedDocumentResponse
            ).contents

    def refill_zones(self, timeout: float = 120.0, interval: float = 0.25) -> None:
        """Refill every zone of the open board, in memory, as KiCad's own fill does.

        It leaves the board modified and filled; it is no undo step. The SWIG
        path's refill before plotting leaves the same behind. KiCad answers
        busy while it fills, so this waits for it to finish.
        """
        command = board_commands.RefillZones()
        command.board.CopyFrom(read.open_document(self.connection))
        deadline = time.monotonic() + timeout
        with self.connection.fabrication():
            self.connection.send(command, Empty)
            while True:
                time.sleep(interval)
                try:
                    self.connection.send(commands.Ping(), Empty)
                    return
                except Busy as error:
                    if time.monotonic() > deadline:
                        raise BackendError(
                            "KiCad did not finish refilling the zones"
                        ) from error

    def zones(self) -> list[board_types.Zone]:
        """Read every zone of the open board."""
        document = read.open_document(self.connection)
        return self._items(document, KiCadObjectType.KOT_PCB_ZONE, board_types.Zone)

    def enabled_layers(self) -> tuple[int, list[tuple[str, str]]]:
        """Return the copper layer count and (KiCad's name, the board's name) of each enabled layer."""
        document = read.open_document(self.connection)
        command = board_commands.GetBoardEnabledLayers()
        command.board.CopyFrom(document)
        with self.connection.fabrication():
            answer = self.connection.send(
                command, board_commands.BoardEnabledLayersResponse
            )
            names = []
            for layer in answer.layers:
                ask = board_commands.GetBoardLayerName()
                ask.board.CopyFrom(document)
                ask.layer = layer
                board_name = self.connection.send(
                    ask, board_commands.BoardLayerNameResponse
                ).name
                names.append((read.standard_layer_name(layer), board_name))
        return answer.copper_layer_count, names
