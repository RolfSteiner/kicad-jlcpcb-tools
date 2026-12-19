"""Read the open board through KiCad's IPC API into records.

Footprints are read as raw ``FootprintInstance`` messages, whole, and turned
into the same immutable records the SWIG backend returns. Nothing returned
holds a protocol message.
"""

from collections.abc import Iterable, Iterator, Sequence
import hashlib
import json
import os
from typing import Any, Optional

from kipy.errors import ApiError
from kipy.proto.board import (
    board_commands_pb2 as board_commands,
    board_types_pb2 as board_types,
)
from kipy.proto.common import commands
from kipy.proto.common.commands import editor_commands_pb2 as editor
from kipy.proto.common.types import DocumentType, KiCadObjectType, base_types_pb2

from .. import BoardChanged
from ..records import (
    BoardInfo,
    BoardSnapshot,
    ComponentRecord,
    ComponentState,
    CourtyardShape,
    FieldRecord,
    PadRecord,
    VariantDefinition,
    component_state,
)
from .client import Connection

BoardLayer = board_types.BoardLayer
PAD_KINDS = {
    board_types.PT_PTH: "pth",
    board_types.PT_SMD: "smd",
    board_types.PT_EDGE_CONNECTOR: "conn",
    board_types.PT_NPTH: "npth",
}
_PAD_SHAPES = {
    board_types.PSS_CIRCLE: "circle",
    board_types.PSS_RECTANGLE: "rect",
    board_types.PSS_OVAL: "oval",
    board_types.PSS_TRAPEZOID: "trapezoid",
    board_types.PSS_ROUNDRECT: "roundrect",
    board_types.PSS_CHAMFEREDRECT: "chamfered_rect",
    board_types.PSS_CUSTOM: "custom",
}
_COURTYARD_LAYERS = frozenset({BoardLayer.BL_F_CrtYd, BoardLayer.BL_B_CrtYd})
_BOX_CHUNK = 400  # items per GetBoundingBox call


def copper_layer(layer: int) -> bool:
    """Return whether a board layer is a copper layer, front, back or inner."""
    return BoardLayer.Name(layer).endswith("_Cu")


def open_document(connection: Connection) -> base_types_pb2.DocumentSpecifier:
    """Return the first PCB document KiCad has open.

    Raise BoardChanged when there is none: KiCad answers "no handler" while
    only its project manager is open.
    """
    try:
        answer = connection.send(
            commands.GetOpenDocuments(type=DocumentType.DOCTYPE_PCB),
            commands.GetOpenDocumentsResponse,
        )
    except ApiError as error:
        raise BoardChanged(f"KiCad has no PCB open ({error})") from error
    for document in answer.documents:
        if document.type == DocumentType.DOCTYPE_PCB:
            return document
    raise BoardChanged("KiCad has no PCB open")


def standard_layer_name(layer: int) -> str:
    """Return KiCad's own untranslated name of a layer, such as "F.Cu" or "Edge.Cuts"."""
    return BoardLayer.Name(layer).removeprefix("BL_").replace("_", ".")


def board_file(document: base_types_pb2.DocumentSpecifier) -> str:
    """Return the board's file: KiCad names the file, and the project's folder."""
    return os.path.join(document.project.path, document.board_filename)


def board_token(document: base_types_pb2.DocumentSpecifier) -> str:
    """Name the board by its project folder and file.

    KiCad's API has no identity for an open board, so a board closed and
    reopened under the same name cannot be told from the one before.
    """
    parts = [document.project.path, document.board_filename]
    return hashlib.sha256(json.dumps(parts).encode("utf-8")).hexdigest()


def board_info(document: base_types_pb2.DocumentSpecifier) -> BoardInfo:
    """Describe a PCB document as a board."""
    return BoardInfo(board_token(document), board_file(document))


def items(
    connection: Connection, document: base_types_pb2.DocumentSpecifier, kind: int
) -> list[Any]:
    """Read every board item of one KiCad object type, still packed."""
    command = editor.GetItems()
    command.header.document.CopyFrom(document)
    command.types.append(kind)
    return list(connection.send(command, editor.GetItemsResponse).items)


def footprints(
    connection: Connection, document: base_types_pb2.DocumentSpecifier
) -> list[board_types.FootprintInstance]:
    """Read every footprint of the board, in KiCad's order."""
    found = []
    for item in items(connection, document, KiCadObjectType.KOT_PCB_FOOTPRINT):
        footprint = board_types.FootprintInstance()
        if not item.Unpack(footprint):
            raise BoardChanged("KiCad answered with an item that is not a footprint")
        found.append(footprint)
    return found


def origin(
    connection: Connection,
    document: base_types_pb2.DocumentSpecifier,
    kind: int,
) -> tuple[int, int]:
    """Read one of the board's origins, in nanometres."""
    command = board_commands.GetBoardOrigin()
    command.board.CopyFrom(document)
    command.type = kind
    answer = connection.send(command, base_types_pb2.Vector2)
    return answer.x_nm, answer.y_nm


def boxes(
    connection: Connection,
    document: base_types_pb2.DocumentSpecifier,
    ids: Sequence[Any],
) -> list[tuple[int, int, int, int]]:
    """Return KiCad's own bounding box (x0, y0, x1, y1) of each item, by id.

    The boxes are the items' own, without any text they hold, as the SWIG
    ``GetBoundingBox`` gives them.
    """
    found: list[tuple[int, int, int, int]] = []
    for start in range(0, len(ids), _BOX_CHUNK):
        command = editor.GetBoundingBox()
        command.header.document.CopyFrom(document)
        command.items.extend(ids[start : start + _BOX_CHUNK])
        command.mode = editor.BoundingBoxMode.BBM_ITEM_ONLY
        answer = connection.send(command, editor.GetBoundingBoxResponse)
        if len(answer.boxes) != len(command.items):
            raise BoardChanged("KiCad returned the wrong number of bounding boxes")
        for box in answer.boxes:
            found.append(
                (
                    box.position.x_nm,
                    box.position.y_nm,
                    box.position.x_nm + box.size.x_nm,
                    box.position.y_nm + box.size.y_nm,
                )
            )
    return found


def unpacked(packed: Iterable[Any], message: Any) -> Iterator[Any]:
    """Yield the packed items of one message type, unpacked; skip the others."""
    for item in packed:
        if item.Is(message.DESCRIPTOR):
            found = message()
            item.Unpack(found)
            yield found


def items_of(footprint: Any, message: Any) -> Iterator[Any]:
    """Yield the footprint's definition items of one message type, unpacked."""
    return unpacked(footprint.definition.items, message)


def pads(footprint: Any) -> list[Any]:
    """Return the footprint's pads, in KiCad's order."""
    return list(items_of(footprint, board_types.Pad))


def courtyard_shapes(footprint: Any) -> list[Any]:
    """Return the shapes drawn on the footprint's courtyard layers, in order."""
    return [
        shape
        for shape in items_of(footprint, board_types.BoardGraphicShape)
        if shape.layer in _COURTYARD_LAYERS
    ]


def schematic_path(footprint: Any) -> str:
    """Return the symbol's KIID path as KiCad prints it: "" or "/uuid/uuid"."""
    path = [kiid.value for kiid in footprint.symbol_path.path]
    return "/" + "/".join(path) if path else ""


def is_bottom(footprint: Any) -> bool:
    """Return whether the footprint sits on the back of the board."""
    return footprint.layer == BoardLayer.BL_B_Cu


def _field(field: Any) -> FieldRecord:
    """Read one footprint field."""
    return FieldRecord(field.name, field.text.text.text, bool(field.visible))


def fields(footprint: Any) -> list[FieldRecord]:
    """Read the footprint's fields in KiCad's order: the four built in, then its own."""
    built_in = (
        footprint.reference_field,
        footprint.value_field,
        footprint.datasheet_field,
        footprint.description_field,
    )
    return [_field(field) for field in built_in] + [
        _field(field) for field in items_of(footprint, board_types.Field)
    ]


def on_copper(pad: Any, land: Any) -> bool:
    """Return whether the pad has copper, as KiCad's ``PAD.IsOnCopperLayer`` does.

    A pad with no hole plating, an NPTH, has copper only where its land is
    larger than its hole: its round land's width, or either side of an oval
    one's, past the drill. Another shape counts as copper whenever it has a
    copper layer.
    """
    stack = pad.pad_stack
    if not any(copper_layer(layer) for layer in stack.layers):
        return False
    if pad.type != board_types.PT_NPTH or land is None:
        return True
    drill = stack.drill.diameter
    if land.shape == board_types.PSS_CIRCLE:
        return land.size.x_nm > drill.x_nm
    if land.shape == board_types.PSS_OVAL:
        return land.size.x_nm > drill.x_nm or land.size.y_nm > drill.y_nm
    return True


def pad_land(pad: Any, side_copper: int) -> Any:
    """Return the pad's land on ``side_copper``, or its first land, or None."""
    lands = list(pad.pad_stack.copper_layers)
    for land in lands:
        if land.layer == side_copper:
            return land
    return lands[0] if lands else None


def _pad(pad: Any, side_copper: int) -> PadRecord:
    """Read one pad as KiCad has it on the board."""
    stack = pad.pad_stack
    land = pad_land(pad, side_copper)
    drill = stack.drill.diameter
    return PadRecord(
        PAD_KINDS.get(pad.type, "smd"),
        drill.x_nm > 0 or drill.y_nm > 0,
        pad.number,
        (pad.position.x_nm, pad.position.y_nm),
        (land.size.x_nm, land.size.y_nm) if land is not None else (0, 0),
        float(stack.angle.value_degrees),
        _PAD_SHAPES.get(land.shape, "") if land is not None else "",
        pad.symbol_pin.name,
        on_copper(pad, land),
    )


def state(footprint: Any) -> ComponentState:
    """Read a footprint's own fields and flags: its Default state."""
    attributes = footprint.attributes
    return component_state(
        fields(footprint),
        dnp=attributes.do_not_populate,
        exclude_from_bom=attributes.exclude_from_bill_of_materials,
        exclude_from_pos=attributes.exclude_from_position_files,
    )


def lib_id(footprint: Any) -> str:
    """Return the footprint's library id as "Lib:Name"."""
    definition = footprint.definition.id
    if not definition.library_nickname:
        return definition.entry_name
    return f"{definition.library_nickname}:{definition.entry_name}"


def record(
    footprint: Any,
    courtyard_boxes: Optional[dict[str, tuple[int, int, int, int]]],  # noqa: UP045
) -> ComponentRecord:
    """Turn a footprint into a record; its Default state is the only one KiCad's API gives.

    ``courtyard_boxes`` holds KiCad's box for each courtyard shape, by id.
    """
    bottom = is_bottom(footprint)
    side_copper = BoardLayer.BL_B_Cu if bottom else BoardLayer.BL_F_Cu
    shapes = tuple(
        CourtyardShape(
            (courtyard_boxes or {})[shape.id.value],
            shape.shape.attributes.stroke.width.value_nm,
        )
        for shape in courtyard_shapes(footprint)
    )
    return ComponentRecord(
        footprint.id.value,
        footprint.reference_field.text.text.text,
        lib_id(footprint),
        schematic_path(footprint),
        "bottom" if bottom else "top",
        (footprint.position.x_nm, footprint.position.y_nm),
        float(footprint.orientation.value_degrees),
        tuple(_pad(pad, side_copper) for pad in pads(footprint)),
        shapes,
        {"": state(footprint)},
    )


def snapshot(
    connection: Connection, document: base_types_pb2.DocumentSpecifier
) -> BoardSnapshot:
    """Read every footprint of the board, in its Default state."""
    found = footprints(connection, document)
    ids = [shape.id for footprint in found for shape in courtyard_shapes(footprint)]
    measured = boxes(connection, document, ids) if ids else []
    by_id = {kiid.value: box for kiid, box in zip(ids, measured)}
    return BoardSnapshot(
        board_info(document),
        (VariantDefinition("", "Default"),),
        tuple(record(footprint, by_id) for footprint in found),
    )
