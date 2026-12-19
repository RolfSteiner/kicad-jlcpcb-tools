"""The open board as the SWIG calls the fabrication code makes see it.

BOM and placement files are made by code written against SWIG's ``BOARD``,
``FOOTPRINT`` and ``PAD``. These adapters answer the few calls that code
makes from KiCad's IPC API, so its rotation, offset and pad-centre rules stay
one code path for every KiCad. Each call reads the live board; nothing is
cached beyond one ``Footprints()`` read.
"""

from typing import Any, Optional

from kipy.proto.board import (
    board_commands_pb2 as board_commands,
    board_types_pb2 as board_types,
)

from . import read
from .client import Connection

BoardLayer = board_types.BoardLayer
_PAD_ATTRIBUTES = {"pth": 0, "smd": 1, "conn": 2, "npth": 3}  # PAD_ATTRIB values
_BACK_COPPER = 31  # SWIG's B_Cu on KiCad 9 and 10; only "not 0" matters to callers


class Point:
    """A point in nanometres."""

    def __init__(self, x: int, y: int) -> None:
        self.x = x
        self.y = y


class Angle:
    """An angle, as SWIG's ``EDA_ANGLE`` answers ``AsDegrees``."""

    def __init__(self, degrees: float) -> None:
        self._degrees = degrees

    def AsDegrees(self) -> float:  # noqa: N802
        """Return the angle in degrees."""
        return self._degrees


class LibId:
    """A footprint's library id, as SWIG's ``LIB_ID`` names its item."""

    def __init__(self, name: str) -> None:
        self._name = name

    def GetLibItemName(self) -> str:  # noqa: N802
        """Return the footprint's name, without its library."""
        return self._name


class Box:
    """A box in nanometres, merged and centred by KiCad's own integer arithmetic.

    SWIG's ``BOX2I.Merge`` keeps the smallest box holding both; ``GetCenter``
    adds half the size, cut to a whole nanometre, to the corner.
    """

    def __init__(self, x0: int, y0: int, x1: int, y1: int) -> None:
        self.x0, self.y0, self.x1, self.y1 = x0, y0, x1, y1

    def Merge(self, other: "Box") -> None:  # noqa: N802
        """Grow to hold ``other`` too."""
        self.x0 = min(self.x0, other.x0)
        self.y0 = min(self.y0, other.y0)
        self.x1 = max(self.x1, other.x1)
        self.y1 = max(self.y1, other.y1)

    def GetCenter(self) -> Point:  # noqa: N802
        """Return the middle of the box."""
        return Point(
            self.x0 + (self.x1 - self.x0) // 2, self.y0 + (self.y1 - self.y0) // 2
        )


class _Read:
    """One read of the board's footprints, with pad boxes fetched on first need."""

    def __init__(self, connection: Connection, document: Any) -> None:
        self.connection = connection
        self.document = document
        self.footprints = read.footprints(connection, document)
        self._boxes: Optional[dict[str, tuple[int, int, int, int]]] = None  # noqa: UP045

    def pad_box(self, pad_id: str) -> tuple[int, int, int, int]:
        """Return KiCad's box for a pad, asking for every pad's box at once."""
        if self._boxes is None:
            ids = [
                pad.id for footprint in self.footprints for pad in read.pads(footprint)
            ]
            measured = read.boxes(self.connection, self.document, ids) if ids else []
            self._boxes = {kiid.value: box for kiid, box in zip(ids, measured)}
        return self._boxes[pad_id]


class IpcPad:
    """A pad, answering what the position and BOM code asks of SWIG's ``PAD``."""

    def __init__(self, pad: Any, snapshot: _Read, side_copper: int) -> None:
        self._pad = pad
        self._read = snapshot
        self._copper = read.on_copper(pad, read.pad_land(pad, side_copper))

    def GetAttribute(self) -> int:  # noqa: N802
        """Return the pad's kind as SWIG's PAD_ATTRIB number."""
        return _PAD_ATTRIBUTES[read.PAD_KINDS.get(self._pad.type, "smd")]

    def IsOnCopperLayer(self) -> bool:  # noqa: N802
        """Return whether the pad has copper."""
        return self._copper

    def GetBoundingBox(self) -> Box:  # noqa: N802
        """Return KiCad's own box of the pad, as a box that can be merged."""
        return Box(*self._read.pad_box(self._pad.id.value))


class IpcFootprint:
    """A footprint, answering what the BOM and placement code asks of SWIG's."""

    def __init__(self, footprint: Any, snapshot: _Read) -> None:
        self._footprint = footprint
        self._read = snapshot

    def GetReference(self) -> str:  # noqa: N802
        """Return the reference."""
        return self._footprint.reference_field.text.text.text

    def GetValue(self) -> str:  # noqa: N802
        """Return the value."""
        return self._footprint.value_field.text.text.text

    def GetFPID(self) -> LibId:  # noqa: N802
        """Return the library id."""
        return LibId(self._footprint.definition.id.entry_name)

    def GetLayer(self) -> int:  # noqa: N802
        """Return 0 for the front and another number for the back, as SWIG does."""
        return _BACK_COPPER if read.is_bottom(self._footprint) else 0

    def GetOrientation(self) -> Angle:  # noqa: N802
        """Return the angle as KiCad reports it."""
        return Angle(float(self._footprint.orientation.value_degrees))

    def GetPosition(self) -> Point:  # noqa: N802
        """Return the footprint's anchor."""
        position = self._footprint.position
        return Point(position.x_nm, position.y_nm)

    def IsDNP(self) -> bool:  # noqa: N802
        """Return whether the footprint is marked do not populate."""
        return bool(self._footprint.attributes.do_not_populate)

    def Pads(self) -> list[IpcPad]:  # noqa: N802
        """Return the footprint's pads."""
        side = (
            BoardLayer.BL_B_Cu
            if read.is_bottom(self._footprint)
            else BoardLayer.BL_F_Cu
        )
        return [IpcPad(pad, self._read, side) for pad in read.pads(self._footprint)]


class DesignSettings:
    """The board's design settings the plugin reads."""

    def __init__(self, connection: Connection, document: Any) -> None:
        self._connection = connection
        self._document = document

    def GetAuxOrigin(self) -> Point:  # noqa: N802
        """Return the drill and place file origin."""
        x, y = read.origin(
            self._connection, self._document, board_commands.BoardOriginType.BOT_DRILL
        )
        return Point(x, y)


class IpcBoard:
    """The open board, read from KiCad on every call."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def _document(self) -> Any:
        return read.open_document(self._connection)

    def GetFileName(self) -> str:  # noqa: N802
        """Return the board's file."""
        return read.board_file(self._document())

    def GetDesignSettings(self) -> DesignSettings:  # noqa: N802
        """Return the design settings."""
        return DesignSettings(self._connection, self._document())

    def Footprints(self) -> list[IpcFootprint]:  # noqa: N802
        """Read every footprint of the board now."""
        document = self._document()
        snapshot = _Read(self._connection, document)
        return [IpcFootprint(footprint, snapshot) for footprint in snapshot.footprints]
