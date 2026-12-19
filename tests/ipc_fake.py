"""A KiCad that speaks the IPC API from memory, for tests of the IPC backend.

It answers the commands the plugin sends with real protocol messages, so the
reader is tested against what ``kipy`` can parse. Boards are described with the
contract tests' ``Part``. Import this module only after ``kipy`` is known to be
installed.
"""

from collections.abc import Sequence
import itertools
import math
from typing import Any, Optional

from google.protobuf.any_pb2 import Any as AnyMessage
from kipy.errors import ApiError
from kipy.proto.board import board_types_pb2 as bt
from kipy.proto.common import ApiStatusCode, commands
from kipy.proto.common.commands import editor_commands_pb2 as editor
from kipy.proto.common.types import DocumentType, KiCadObjectType, base_types_pb2

from .backend_contract.support import MM, Part, board_point, courtyard_box, uuid_owner

LAYER = bt.BoardLayer


def pack(message: Any) -> AnyMessage:
    """Wrap a message the way KiCad lists items."""
    wrapped = AnyMessage()
    wrapped.Pack(message)
    return wrapped


_TEXTS = itertools.count(1)


def _text(text: str, visible: bool = True) -> bt.BoardText:
    """Build the board text a field holds, numbered as KiCad numbers it."""
    value = bt.BoardText()
    value.id.value = f"text-{next(_TEXTS)}"
    value.text.text = text
    value.text.attributes.visible = visible
    return value


def _field(name: str, text: str, visible: bool) -> bt.Field:
    """Build one footprint field."""
    field = bt.Field()
    field.name = name
    field.text.CopyFrom(_text(text, visible))
    field.visible = visible
    return field


def _pad(part: Part, spec: Any, index: int) -> bt.Pad:
    """Build one pad where KiCad would have it on the board."""
    pad = bt.Pad()
    pad.id.value = f"pad-{part.reference}-{index}"
    pad.number = spec.number
    pad.type = {
        "smd": bt.PT_SMD,
        "pth": bt.PT_PTH,
        "npth": bt.PT_NPTH,
        "conn": bt.PT_EDGE_CONNECTOR,
    }[spec.kind]
    x, y = board_point(part, spec.at)
    pad.position.x_nm, pad.position.y_nm = x, y
    stack = pad.pad_stack
    stack.angle.value_degrees = spec.angle + part.angle
    side = LAYER.BL_B_Cu if part.side == "bottom" else LAYER.BL_F_Cu
    if spec.kind == "pth":
        stack.layers.extend([LAYER.BL_F_Cu, LAYER.BL_B_Cu])
    elif spec.kind != "npth":
        stack.layers.append(side)
    land = stack.copper_layers.add()
    land.layer = side
    land.shape = bt.PSS_RECTANGLE
    land.size.x_nm, land.size.y_nm = round(spec.size[0] * MM), round(spec.size[1] * MM)
    if spec.kind in {"pth", "npth"}:
        stack.drill.diameter.x_nm = stack.drill.diameter.y_nm = round(0.8 * MM)
    pad.symbol_pin.name = spec.pin_function
    return pad


def footprint(parts: Sequence[Part], index: int) -> bt.FootprintInstance:
    """Build the footprint a part describes, as KiCad reports it."""
    part = parts[index]
    fp = bt.FootprintInstance()
    fp.id.value = f"uuid-{uuid_owner(parts, index)}"
    x, y = board_point(part, (0.0, 0.0))
    fp.position.x_nm, fp.position.y_nm = x, y
    fp.orientation.value_degrees = part.angle
    fp.layer = LAYER.BL_B_Cu if part.side == "bottom" else LAYER.BL_F_Cu
    library, _, name = part.footprint.partition(":")
    fp.definition.id.library_nickname = library
    fp.definition.id.entry_name = name
    fp.reference_field.CopyFrom(_field("Reference", part.reference, True))
    fp.reference_field.text.layer = (
        LAYER.BL_B_SilkS if part.side == "bottom" else LAYER.BL_F_SilkS
    )
    fp.value_field.CopyFrom(_field("Value", part.value, True))
    fp.datasheet_field.CopyFrom(_field("Datasheet", "", False))
    fp.description_field.CopyFrom(_field("Description", "", False))
    for field_name, text in part.fields:
        fp.definition.items.append(
            pack(_field(field_name, text, field_name not in part.hidden))
        )
    fp.attributes.do_not_populate = part.dnp
    fp.attributes.exclude_from_bill_of_materials = part.exclude_from_bom
    fp.attributes.exclude_from_position_files = part.exclude_from_pos
    for number, spec in enumerate(part.pads):
        fp.definition.items.append(pack(_pad(part, spec, number)))
    if part.courtyard:
        shape = bt.BoardGraphicShape()
        shape.id.value = f"courtyard-{part.reference}"
        shape.layer = LAYER.BL_F_CrtYd
        shape.shape.attributes.stroke.width.value_nm = round(part.courtyard_stroke * MM)
        fp.definition.items.append(pack(shape))
        # A text on the courtyard layer, which bounds no courtyard.
        note = bt.BoardText()
        note.id.value = f"note-{part.reference}"
        note.text.text = "note"
        note.layer = LAYER.BL_F_CrtYd
        fp.definition.items.append(pack(note))
    return fp


class FakeKiCad:
    """Stand in for ``KiCadClient``: ``send(command, response_type)``.

    ``footprints`` are KiCad's footprints in order; ``boxes`` hold the box
    KiCad answers for an item id, as (x0, y0, x1, y1). ``busy`` makes every
    call fail as a busy KiCad does, ``documents`` is what is open, and
    ``sent`` lists the names of the commands received.

    Writes behave as KiCad 10.99's do where the spike found out how: an
    update is staged until the commit ends (reads see the old footprints
    until then), an updated footprint is replaced whole, a new field is
    numbered by KiCad and moves in front of the footprint's other items, one
    commit is one undo step, and an empty commit has none. ``fail_writes``
    makes the update of a footprint fail after it was staged; with
    ``unrestorable`` too, undo leaves that footprint as written. ``ignore_updates``
    makes KiCad answer OK and change nothing,
    ``alter_on_update`` makes it change another footprint, and ``undo_fails``
    makes the undo action fail. ``refuse_updates`` makes KiCad refuse every
    item, changing none, and ``on_commit`` runs when a commit is closed.
    """

    def __init__(
        self,
        parts: Sequence[Part] = (),
        *,
        board_filename: str = "board.kicad_pcb",
        project_path: str = "/project",
        origin: tuple[int, int] = (0, 0),
        texts: Sequence[Any] = (),
        shapes: Sequence[Any] = (),
        zones: Sequence[Any] = (),
    ) -> None:
        self.footprints = [footprint(parts, index) for index in range(len(parts))]
        self.boxes: dict[str, tuple[int, int, int, int]] = {}
        for part in parts:
            if part.courtyard:
                self.boxes[f"courtyard-{part.reference}"] = courtyard_box(part)
        self.origin = origin
        self.texts = list(texts)
        self.shapes = list(shapes)
        self.zones = list(zones)
        self.text = "(kicad_pcb (version 1))\n"
        self.cli_path = "/kicad/bin/kicad-cli"
        self.copper_layers = 2
        self.layer_names = {}
        self.refills = 0
        self.busy_pings = 0
        self.fill_fails = False
        self.busy = False
        self.sent: list[str] = []
        self.version = (10, 99, 0)
        self.undo_stack: list[list[bt.FootprintInstance]] = []
        self._open: Optional[list[bt.FootprintInstance]] = None
        self.commits: list[str] = []
        self.drops = 0
        self.fail_writes: set[str] = set()
        self.unrestorable: set[str] = set()
        self.ignore_updates = False
        self.alter_on_update = False
        self.undo_fails = False
        self.refuse_updates = False
        self.on_commit: Optional[Any] = None
        self.on_begin: Optional[Any] = None
        self.update_error: Optional[Exception] = None
        self.busy_drops = 0
        self.new_field_angle: Optional[float] = None
        self._numbered = 0
        self._staged: dict[str, bt.FootprintInstance] = {}
        self._failed = False
        document = base_types_pb2.DocumentSpecifier()
        document.type = DocumentType.DOCTYPE_PCB
        document.board_filename = board_filename
        document.project.path = project_path
        self.documents = [document]

    def add_pad_boxes(self) -> None:
        """Give every pad the axis-aligned box of its size about its centre."""
        for fp in self.footprints:
            for item in fp.definition.items:
                if not item.Is(bt.Pad.DESCRIPTOR):
                    continue
                pad = bt.Pad()
                item.Unpack(pad)
                land = pad.pad_stack.copper_layers[0]
                angle = math.radians(pad.pad_stack.angle.value_degrees)
                width, height = land.size.x_nm, land.size.y_nm
                half_x = (
                    abs(width * math.cos(angle)) + abs(height * math.sin(angle))
                ) / 2
                half_y = (
                    abs(width * math.sin(angle)) + abs(height * math.cos(angle))
                ) / 2
                self.boxes[pad.id.value] = (
                    round(pad.position.x_nm - half_x),
                    round(pad.position.y_nm - half_y),
                    round(pad.position.x_nm + half_x),
                    round(pad.position.y_nm + half_y),
                )

    def send(self, command: Any, response_type: Any) -> Any:
        """Answer one command as KiCad does."""
        name = type(command).__name__
        self.sent.append(name)
        if self.busy:
            raise ApiError("busy", "busy", ApiStatusCode.AS_BUSY)
        handler = getattr(self, f"_{name}", None)
        if handler is None:
            raise ApiError(f"unhandled {name}", "", ApiStatusCode.AS_UNHANDLED)
        response = response_type()
        handler(command, response)
        return response

    def _GetVersion(self, _command: Any, response: Any) -> None:  # noqa: N802
        response.version.major, response.version.minor, response.version.patch = (
            self.version
        )
        response.version.full_version = "{}.{}.{}-test".format(*self.version)

    def _GetOpenDocuments(self, _command: Any, response: Any) -> None:  # noqa: N802
        if not self.documents:
            raise ApiError("no handler available", "no handler available")
        response.documents.extend(self.documents)

    def _GetItems(self, command: Any, response: Any) -> None:  # noqa: N802
        wanted = set(command.types)
        if KiCadObjectType.KOT_PCB_FOOTPRINT in wanted:
            response.items.extend(pack(fp) for fp in self.footprints)
        if KiCadObjectType.KOT_PCB_TEXT in wanted:
            response.items.extend(pack(text) for text in self.texts)
        if KiCadObjectType.KOT_PCB_ZONE in wanted:
            response.items.extend(pack(zone) for zone in self.zones)
        if KiCadObjectType.KOT_PCB_SHAPE in wanted:
            response.items.extend(pack(shape) for shape in self.shapes)

    def _GetBoundingBox(self, command: Any, response: Any) -> None:  # noqa: N802
        response.items.extend(command.items)
        for kiid in command.items:
            x0, y0, x1, y1 = self.boxes[kiid.value]
            box = response.boxes.add()
            box.position.x_nm, box.position.y_nm = x0, y0
            box.size.x_nm, box.size.y_nm = x1 - x0, y1 - y0

    def _copies(self) -> list[bt.FootprintInstance]:
        """Return a copy of the footprints."""
        copies = []
        for footprint in self.footprints:
            copy = bt.FootprintInstance()
            copy.CopyFrom(footprint)
            copies.append(copy)
        return copies

    def _BeginCommit(self, _command: Any, response: Any) -> None:  # noqa: N802
        if self.on_begin is not None:
            self.on_begin()
        if self._open is not None:
            raise ApiError("a commit is open", "", ApiStatusCode.AS_BAD_REQUEST)
        self._open = self._copies()
        self._staged = {}
        self._failed = False
        response.id.value = f"commit-{len(self.commits)}"

    def _EndCommit(self, command: Any, _response: Any) -> None:  # noqa: N802
        before, self._open = self._open, None
        staged, self._staged = self._staged, {}
        if before is None:
            raise ApiError("no commit is open", "", ApiStatusCode.AS_BAD_REQUEST)
        if command.action == editor.CommitAction.CMA_DROP:
            if self.busy_drops:
                self.busy_drops -= 1
                self._open, self._staged = before, staged
                raise ApiError("busy", "busy", ApiStatusCode.AS_BUSY)
            self.drops += 1
            return
        # KiCad applies what was staged when the commit ends.
        self.commits.append(command.message)
        for place, footprint in enumerate(self.footprints):
            if footprint.id.value in staged:
                self.footprints[place] = staged[footprint.id.value]
        if self.alter_on_update and staged:
            self.footprints[-1].value_field.text.text.text = "altered"
        if self.on_commit is not None:
            self.on_commit()
        if [fp.SerializeToString() for fp in before] != [
            fp.SerializeToString() for fp in self.footprints
        ]:
            self.undo_stack.append(before)

    def _UpdateItems(self, command: Any, response: Any) -> None:  # noqa: N802
        if self._open is None:
            raise ApiError("no commit is open", "", ApiStatusCode.AS_BAD_REQUEST)
        if self.update_error is not None:
            raise self.update_error
        for item in command.items:
            new = bt.FootprintInstance()
            item.Unpack(new)
            result = response.updated_items.add()
            if not any(fp.id.value == new.id.value for fp in self.footprints):
                result.status.code = editor.ItemStatusCode.ISC_NONEXISTENT
                continue
            result.status.code = editor.ItemStatusCode.ISC_OK
            if self.refuse_updates:
                result.status.code = editor.ItemStatusCode.ISC_INVALID_DATA
                result.status.error_message = "invalid data"
                continue
            if self.ignore_updates:
                continue
            # KiCad numbers a field it is given and keeps fields first.
            fields, others = [], []
            for each in new.definition.items:
                if each.Is(bt.Field.DESCRIPTOR):
                    field = bt.Field()
                    each.Unpack(field)
                    if not field.text.id.value:
                        self._numbered += 1
                        field.text.id.value = f"numbered-{self._numbered}"
                        field.id.SetInParent()
                        if self.new_field_angle is not None:
                            field.text.text.attributes.angle.value_degrees = (
                                self.new_field_angle
                            )
                    fields.append(pack(field))
                else:
                    others.append(each)
            del new.definition.items[:]
            new.definition.items.extend(fields + others)
            self._staged[new.id.value] = new
            if new.reference_field.text.text.text in self.fail_writes:
                self._failed = True
        if self._failed:
            raise ApiError("KiCad refused the write", "", ApiStatusCode.AS_BAD_REQUEST)

    def _RunAction(self, command: Any, response: Any) -> None:  # noqa: N802
        if command.action != "common.Interactive.undo" or not self.undo_stack:
            response.status = commands.RunActionStatus.RAS_INVALID
            return
        if self.undo_fails:
            raise ApiError("undo failed", "", ApiStatusCode.AS_BAD_REQUEST)
        restored = self.undo_stack.pop()
        stuck = {
            fp.id.value: fp
            for fp in self.footprints
            if fp.reference_field.text.text.text in self.unrestorable
        }
        self.footprints = [stuck.get(fp.id.value, fp) for fp in restored]
        response.status = commands.RunActionStatus.RAS_OK

    def _GetKiCadBinaryPath(self, _command: Any, response: Any) -> None:  # noqa: N802
        response.path = self.cli_path

    def _SaveDocumentToString(self, _command: Any, response: Any) -> None:  # noqa: N802
        response.contents = self.text

    def _RefillZones(self, _command: Any, _response: Any) -> None:  # noqa: N802
        self.refills += 1
        self.busy_pings = 2
        if not self.fill_fails:
            for zone in self.zones:
                if zone.type == bt.ZT_COPPER and not zone.filled_polygons:
                    for layer in zone.layers:
                        filled = zone.filled_polygons.add()
                        filled.layer = layer
                        polygon = filled.shapes.polygons.add()
                        for x, y in ((0, 0), (1, 0), (1, 1)):
                            node = polygon.outline.nodes.add()
                            node.point.x_nm, node.point.y_nm = x, y

    def _Ping(self, _command: Any, _response: Any) -> None:  # noqa: N802
        if self.busy_pings:
            self.busy_pings -= 1
            raise ApiError("busy", "busy", ApiStatusCode.AS_BUSY)

    def _GetBoardEnabledLayers(self, _command: Any, response: Any) -> None:  # noqa: N802
        response.copper_layer_count = self.copper_layers
        response.layers.extend(
            self.layer_names or {LAYER.BL_F_Cu: "F.Cu", LAYER.BL_B_Cu: "B.Cu"}
        )

    def _GetBoardLayerName(self, command: Any, response: Any) -> None:  # noqa: N802
        names = self.layer_names or {LAYER.BL_F_Cu: "F.Cu", LAYER.BL_B_Cu: "B.Cu"}
        response.name = names[command.layer]

    def _GetBoardOrigin(self, _command: Any, response: Any) -> None:  # noqa: N802
        response.x_nm, response.y_nm = self.origin


def copper_zone(  # noqa: PLR0917
    layers: Sequence[int],
    name: str = "",
    net: str = "GND",
    rule_area: bool = False,
    teardrop: bool = False,
    filled: bool = False,
) -> bt.Zone:
    """Build a zone with no fill: a copper zone, or a rule area."""
    zone = bt.Zone()
    zone.id.value = f"zone-{name or net}"
    zone.type = (
        bt.ZT_RULE_AREA if rule_area else bt.ZT_TEARDROP if teardrop else bt.ZT_COPPER
    )
    zone.filled = filled
    zone.layers.extend(layers)
    zone.name = name
    zone.copper_settings.net.name = net
    polygon = zone.outline.polygons.add()
    for x, y in ((0, 0), (10_000_000, 0), (10_000_000, 10_000_000), (0, 10_000_000)):
        node = polygon.outline.nodes.add()
        node.point.x_nm, node.point.y_nm = x, y
    return zone


def silk_text(text: str, x_mm: float, y_mm: float, layer: int) -> bt.BoardText:
    """Build a board text."""
    item = bt.BoardText()
    item.text.text = text
    item.text.position.x_nm = round(x_mm * MM)
    item.text.position.y_nm = round(y_mm * MM)
    item.layer = layer
    return item


def silk_rectangle(  # noqa: PLR0917
    x0: float, y0: float, x1: float, y1: float, layer: int, filled: bool = True
) -> bt.BoardGraphicShape:
    """Build a rectangle in millimetres."""
    shape = bt.BoardGraphicShape()
    shape.layer = layer
    rectangle = shape.shape.rectangle
    rectangle.top_left.x_nm, rectangle.top_left.y_nm = round(x0 * MM), round(y0 * MM)
    rectangle.bottom_right.x_nm = round(x1 * MM)
    rectangle.bottom_right.y_nm = round(y1 * MM)
    shape.shape.attributes.fill.fill_type = (
        base_types_pb2.GFT_FILLED if filled else base_types_pb2.GFT_UNFILLED
    )
    return shape
