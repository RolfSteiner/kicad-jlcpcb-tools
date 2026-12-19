"""What to plot and drill for JLCPCB, and the kicad-cli command lines that do it.

The SWIG path (``Fabrication._plot_layers`` and ``generate_excellon``) is the
reference: the layer set, the file names and every plot option here are the
ones it sets, written out one by one rather than taken from kicad-cli's
defaults. Layers are named, never numbered.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional


@dataclass(frozen=True)
class PlotLayer:
    """One Gerber to make: its file suffix, KiCad's name for the layer, a description."""

    suffix: str  # the file is "<board stem>-<suffix>.gbr"
    layer: str  # KiCad's own untranslated name, such as "F.Cu"
    description: str


def plot_plan(
    layer_count: Optional[int],  # noqa: UP045
    enabled_layers: Sequence[tuple[str, str]],
    copper_layer_count: int,
) -> list[PlotLayer]:
    """Return the Gerbers to make, in the order and under the names the SWIG path uses.

    ``layer_count`` is the user's choice, or None for the board's own
    ``copper_layer_count``. ``enabled_layers`` are (KiCad's name, the board's
    name) of every enabled layer, from which the ones named with "JLC_" are
    added, their suffix being the board's name in capitals.
    """
    count = layer_count or copper_layer_count
    top = [
        PlotLayer("CuTop", "F.Cu", "Top layer"),
        PlotLayer("SilkTop", "F.SilkS", "Silk top"),
        PlotLayer("MaskTop", "F.Mask", "Mask top"),
        PlotLayer("PasteTop", "F.Paste", "Paste top"),
    ]
    silk_bottom = PlotLayer("SilkBottom", "B.SilkS", "Silk bottom")
    bottom = [
        PlotLayer("CuBottom", "B.Cu", "Bottom layer"),
        silk_bottom,
        PlotLayer("MaskBottom", "B.Mask", "Mask bottom"),
        PlotLayer("PasteBottom", "B.Paste", "Paste bottom"),
    ]
    if count == 1:
        plan = top + [silk_bottom]
    elif count == 2:
        plan = top + bottom
    else:
        plan = (
            top
            + [
                PlotLayer(f"CuIn{layer}", f"In{layer}.Cu", f"Inner layer {layer}")
                for layer in range(1, count - 1)
            ]
            + bottom
        )
    plan.append(PlotLayer("EdgeCuts", "Edge.Cuts", "Edges"))
    for standard, board_name in enabled_layers:
        if "JLC_" in board_name.upper():
            name = board_name.upper()
            plan.append(PlotLayer(name, standard, name))
    return plan


def gerber_file_name(stem: str, layer: PlotLayer) -> str:
    """Return the file name the SWIG path gives this layer."""
    return f"{stem}-{layer.suffix.strip()}.gbr"


def cli_layer_file_name(stem: str, layer: PlotLayer) -> str:
    """Return the name kicad-cli gives the file of a layer, before it is renamed."""
    return f"{stem}-{layer.layer.replace('.', '_')}.gbr"


def gerber_command(
    cli: str,
    board: Path,
    output: Path,
    layers: Sequence[PlotLayer],
    settings: Mapping[str, Any],
) -> list[str]:
    """Build the kicad-cli command for the Gerbers; every option is explicit.

    The options are the SWIG path's: values and references as the plugin
    settings say, no sketched pads, KiCad's own file extension, X2 with
    netlist attributes and aperture macros, the drill and place origin, no
    border, and the mask taken from the silkscreen as the settings say.
    """
    gerber = settings.get("gerber", {})
    command = [
        cli,
        "pcb",
        "export",
        "gerbers",
        "--output",
        str(output),
        "--layers",
        ",".join(layer.layer for layer in layers),
        "--no-protel-ext",
        "--use-drill-file-origin",
        "--precision",
        "6",
    ]
    if not gerber.get("plot_values", True):
        command.append("--exclude-value")
    if not gerber.get("plot_references", True):
        command.append("--exclude-refdes")
    if gerber.get("subtract_mask_from_silk", True):
        command.append("--subtract-soldermask")
    command.append(str(board))
    return command


def drill_command(cli: str, board: Path, output: Path) -> list[str]:
    """Build the kicad-cli command for the Excellon files and their maps.

    The SWIG path writes millimetres, decimal zeros, no mirror, a full header,
    the drill and place origin, plated and unplated holes in files of their
    own, and a PDF map of each.
    """
    return [
        cli,
        "pcb",
        "export",
        "drill",
        "--output",
        str(output),
        "--format",
        "excellon",
        "--drill-origin",
        "plot",
        "--excellon-zeros-format",
        "decimal",
        "--excellon-units",
        "mm",
        "--excellon-oval-format",
        "route",
        "--excellon-separate-th",
        "--generate-map",
        "--map-format",
        "pdf",
        str(board),
    ]
