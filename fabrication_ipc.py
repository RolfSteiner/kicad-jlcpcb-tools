"""Fabrication files on a KiCad that is read through its IPC API.

``IpcFabrication`` is ``Fabrication`` over adapters that answer the SWIG calls
the BOM and placement code makes, so rotations, offsets and pad centres are
worked out by the same code as everywhere. Gerber and drill files are made by
the ``kicad-cli`` of the KiCad that is running: the open board is exported as
text, without saving it, into a temporary project beside a copy of its
project file, and plotted from there. Nothing is written beside the user's
board except the finished files in the plugin's own output folders.
"""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any, Optional

from .copper_zones import EmptyCopperZone
from .fabrication import Fabrication
from .kicad_backend import BackendError

# The kicad_backend.ipc package needs kicad-python, which a KiCad with Python
# scripting does not have, so it is imported only where this class is used.

# What kicad-cli may take to plot a board; a plot that takes longer is stopped.
CLI_TIMEOUT_SECONDS = 600


class ExportRefused(BackendError):
    """The Gerbers or drill files are not made, and the message says why."""


def cli_path(path: str) -> str:
    """Return the kicad-cli path KiCad gave, once it is checked to be a file."""
    if not path or not Path(path).is_file():
        raise ExportRefused(
            f"kicad-cli was not found for the running KiCad ({path or 'no path'}), so "
            "no Gerber or drill files can be made."
        )
    return path


class IpcFabrication(Fabrication):
    """Generate the BOM, placement, Gerber and drill files from the board KiCad's IPC API reads."""

    def __init__(self, parent: Any, host: Any) -> None:
        super().__init__(parent, host.board)
        self.host = host

    # -- zones

    def fill_zone_regions(self, board: Any = None) -> list[EmptyCopperZone]:  # noqa: ARG002
        """Optionally refill every zone, then return the copper zones with no fill.

        Refilling changes the open board in memory and is no undo step; the
        SWIG path's refill leaves the same behind. Rule areas have no copper
        to fill and are not listed.
        """
        from .kicad_backend.ipc import read  # noqa: PLC0415

        refill = self.parent.settings.get("gerber", {}).get("fill_zones", True)
        if refill:
            self.logger.info(
                "Refilling zones in the open board, as KiCad's Fill all zones does; "
                "this is not an undo step."
            )
            self.host.refill_zones()
        regions = []
        for index, zone in enumerate(self.host.zones()):
            teardrop = zone.type == read.board_types.ZT_TEARDROP
            if zone.type != read.board_types.ZT_COPPER and not teardrop:
                continue
            filled = {
                polygons.layer
                for polygons in zone.filled_polygons
                if any(polygon.outline.nodes for polygon in polygons.shapes.polygons)
            }
            for layer in zone.layers:
                if layer in filled or not read.copper_layer(layer):
                    continue
                regions.append(self._empty_zone(zone, layer, index, refill))
        findings = []
        for region in regions:
            # As on the SWIG path, a generated teardrop KiCad marks filled is
            # only logged; every other empty zone is a finding.
            if region.is_informational_teardrop:
                self.logger.info(
                    "Empty generated teardrop; KiCad marks it filled with no "
                    "refill required: %s; %s; %s; %s; %s",
                    region.label,
                    region.identity_text,
                    region.location_text,
                    region.dimensions_text,
                    region.fill_status_text,
                )
            else:
                findings.append(region)
        return findings

    def _empty_zone(
        self, zone: Any, layer: int, index: int, refill: bool
    ) -> EmptyCopperZone:
        """Copy what the review shows of a zone layer that holds no copper."""
        from .kicad_backend.ipc import read  # noqa: PLC0415

        contours = tuple(
            tuple((node.point.x_nm, node.point.y_nm) for node in polygon.outline.nodes)
            for polygon in zone.outline.polygons
        )
        return EmptyCopperZone(
            zone_id=zone.id.value or f"zone-{index + 1}",
            net_name=str(zone.copper_settings.net.name or "no net"),
            layer_id=int(layer),
            layer_name=read.standard_layer_name(layer),
            contours=tuple(contour for contour in contours if len(set(contour)) >= 3),
            is_teardrop=zone.type == read.board_types.ZT_TEARDROP,
            zone_name=zone.name,
            is_filled=bool(zone.filled),
            needs_refill=False if refill else None,
            refill_performed=refill,
        )

    # -- kicad-cli

    def _stem(self) -> str:
        return Path(self.filename).stem

    def _run(self, command: list[str]) -> None:
        """Run kicad-cli; raise with its own words when it fails."""
        self.logger.debug("Running %s", " ".join(command))
        done = subprocess.run(  # noqa: S603
            command,
            capture_output=True,
            text=True,
            timeout=CLI_TIMEOUT_SECONDS,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        if done.returncode != 0:
            detail = (done.stderr or done.stdout).strip().splitlines()
            raise RuntimeError(
                f"kicad-cli failed ({done.returncode}): {detail[-1] if detail else ''}"
            )

    def _project_copy(self, folder: Path) -> Path:
        """Write the open board and a copy of its project settings into ``folder``.

        The board is exported as text from the open editor, so unsaved changes
        and fresh fills are in it, and the user's own file is neither read nor
        changed. The project file and design rules go along, since they hold
        the stackup, net classes and rules the plots use.
        """
        source = Path(self.path) / self.filename
        board = folder / self.filename
        board.write_bytes(self.host.board_text().encode("utf-8"))
        for suffix in (".kicad_pro", ".kicad_dru"):
            original = source.with_suffix(suffix)
            if original.is_file():
                shutil.copyfile(original, board.with_suffix(suffix))
        return board

    # -- Gerbers and drill files
    #
    # What kicad-cli plots differently from the SWIG path was checked against
    # KiCad 10.0.5 on boards with every case below, on outer and inner copper:
    #  * NPTH pads that have copper layers: a round or oval pad whose land is
    #    the size of its hole is left off the copper layers by both, and one
    #    with copper beyond the hole is flashed by both, so SWIG's
    #    SetSkipPlotNPTH_Pads needs no counterpart and nothing is refused.
    #  * The plot settings stored in the board (plot on all layers, Gerber
    #    precision, negative, mirror, attributes, pad numbers, DNP handling):
    #    the SWIG plot controller ignores them all, so none is passed on and
    #    kicad-cli is not given --board-plot-params.
    #  * Zone fills are KiCad's own: 10.99 keeps 0.25 mm (the hole clearance)
    #    from a non-plated slot where 10.0.5 keeps 0.5 mm (the zone
    #    clearance); the fill is the same as kicad-cli's own --check-zones.

    def generate_geber(self, layer_count: Optional[int] = None) -> None:  # noqa: UP045
        """Plot the Gerbers JLCPCB asks for, with the SWIG path's names and options."""
        from .kicad_backend.ipc import plan  # noqa: PLC0415

        self._require_output_snapshot()
        self.validate_generation()
        copper, enabled = self.host.enabled_layers()
        layers = plan.plot_plan(layer_count, enabled, copper)
        stem = self._stem()
        for layer in layers:
            name = plan.gerber_file_name(stem, layer)
            if len(name.encode()) > 255:
                raise ValueError(
                    f"Gerber filename for {layer.description} exceeds 255 bytes. "
                    "Shorten the board filename or custom layer name before generating."
                )
        cli = cli_path(self.host.cli_path())
        for old in os.listdir(self.gerberdir):
            os.remove(os.path.join(self.gerberdir, old))
        with tempfile.TemporaryDirectory(prefix="jlcpcb-plot-") as temporary:
            folder = Path(temporary)
            board = self._project_copy(folder)
            # One run for each layer, so that each file is known by the layer
            # it came from, not by a name kicad-cli picks.
            for index, layer in enumerate(layers):
                output = folder / f"out{index}"
                self._run(
                    plan.gerber_command(
                        cli, board, output, [layer], self.parent.settings
                    )
                )
                made = [path for path in output.iterdir() if path.suffix == ".gbr"]
                if len(made) != 1:
                    raise RuntimeError(f"Could not plot {layer.description}")
                shutil.move(
                    made[0], Path(self.gerberdir) / plan.gerber_file_name(stem, layer)
                )
                self.logger.info("Successfully plotted %s", layer.description)

    def generate_excellon(self) -> None:
        """Write the Excellon drill files and their maps, with the SWIG path's names."""
        from .kicad_backend.ipc import plan  # noqa: PLC0415

        self._require_output_snapshot()
        self.validate_generation()
        cli = cli_path(self.host.cli_path())
        with tempfile.TemporaryDirectory(prefix="jlcpcb-drill-") as temporary:
            folder = Path(temporary)
            board = self._project_copy(folder)
            output = folder / "out"
            self._run(plan.drill_command(cli, board, output))
            wanted = [
                f"{self._stem()}-{kind}{ending}"
                for kind in ("PTH", "NPTH")
                for ending in (".drl", "-drl_map.pdf")
            ]
            made = {path.name: path for path in output.iterdir()}
            missing = [name for name in wanted if name not in made]
            if missing:
                raise RuntimeError(
                    "Could not generate complete drill and map files: "
                    + ", ".join(missing)
                )
            for name in wanted:
                shutil.move(made[name], Path(self.gerberdir) / name)
        self.logger.info("Finished generating Excellon files")
