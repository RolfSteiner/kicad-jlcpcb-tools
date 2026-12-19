"""Gerbers and drill files from a board read through the IPC API, with kicad-cli."""

from collections.abc import Iterator
import logging
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

pytest.importorskip("kipy")

from kipy.proto.board import board_types_pb2 as bt  # noqa: E402

from .backend_contract.support import PadSpec, Part  # noqa: E402
from .ipc_fake import FakeKiCad, copper_zone  # noqa: E402
from .wx_harness import load_correction_modules  # noqa: E402

PACKAGE = "_ipc_export_tests"
LAYER = bt.BoardLayer


@pytest.fixture
def modules() -> Iterator[SimpleNamespace]:
    """Load the real fabrication code where there is no ``pcbnew`` to import."""
    with load_correction_modules(
        package=PACKAGE,
        names=(
            "fabrication",
            "fabrication_ipc",
            "kicad_backend.ipc.host",
            "kicad_backend.ipc.client",
            "kicad_backend.ipc.plan",
        ),
        replacements={"pcbnew": None},
    ) as loaded:
        yield loaded


def plan_module() -> SimpleNamespace:
    """Return the scoped plan module."""
    return sys.modules[f"{PACKAGE}.kicad_backend.ipc.plan"]


def names(layers: list) -> list[tuple[str, str]]:
    """Return (suffix, KiCad layer name) of each planned layer."""
    return [(layer.suffix, layer.layer) for layer in layers]


# -- the plan

TOP = [
    ("CuTop", "F.Cu"),
    ("SilkTop", "F.SilkS"),
    ("MaskTop", "F.Mask"),
    ("PasteTop", "F.Paste"),
]
BOTTOM = [
    ("CuBottom", "B.Cu"),
    ("SilkBottom", "B.SilkS"),
    ("MaskBottom", "B.Mask"),
    ("PasteBottom", "B.Paste"),
]
EDGE = [("EdgeCuts", "Edge.Cuts")]


@pytest.mark.parametrize(
    "count,expected",
    [
        (1, TOP + [("SilkBottom", "B.SilkS")] + EDGE),
        (2, TOP + BOTTOM + EDGE),
        (4, TOP + [("CuIn1", "In1.Cu"), ("CuIn2", "In2.Cu")] + BOTTOM + EDGE),
        (
            6,
            TOP + [(f"CuIn{n}", f"In{n}.Cu") for n in (1, 2, 3, 4)] + BOTTOM + EDGE,
        ),
    ],
)
def test_the_plan_is_the_swig_paths(
    modules: SimpleNamespace, count: int, expected: list
) -> None:
    """The layers, their order and their file suffixes, as ``_plot_layers`` has them."""
    assert names(plan_module().plot_plan(count, [], 2)) == expected


def test_the_plan_takes_the_boards_layer_count_when_none_is_chosen(
    modules: SimpleNamespace,
) -> None:
    """Auto uses the copper layers the board has."""
    assert len(plan_module().plot_plan(None, [], 4)) == 11
    assert len(plan_module().plot_plan(0, [], 2)) == 9


def test_jlc_layers_are_added_by_the_boards_name_for_them(
    modules: SimpleNamespace,
) -> None:
    """A layer the user named with JLC_ is plotted last, its suffix the name in capitals."""
    enabled = [("F.Cu", "F.Cu"), ("User.1", "jlc_Extra"), ("User.2", "notes")]

    plan = plan_module().plot_plan(2, enabled, 2)

    assert names(plan)[-1] == ("JLC_EXTRA", "User.1")
    assert len(plan) == 10
    assert plan_module().gerber_file_name("board", plan[-1]) == "board-JLC_EXTRA.gbr"
    assert plan_module().gerber_file_name("board", plan[0]) == "board-CuTop.gbr"


def test_the_gerber_command_names_every_option(modules: SimpleNamespace) -> None:
    """Nothing is left to kicad-cli's defaults: each option the SWIG path sets is given."""
    plan = plan_module()
    layer = plan.PlotLayer("CuTop", "F.Cu", "Top layer")

    command = plan.gerber_command(
        "cli", Path("b.kicad_pcb"), Path("out"), [layer], {"gerber": {}}
    )

    assert command == [
        "cli",
        "pcb",
        "export",
        "gerbers",
        "--output",
        "out",
        "--layers",
        "F.Cu",
        "--no-protel-ext",
        "--use-drill-file-origin",
        "--precision",
        "6",
        "--subtract-soldermask",
        "b.kicad_pcb",
    ]


def test_the_gerber_command_follows_the_plugin_settings(
    modules: SimpleNamespace,
) -> None:
    """Values, references and the mask over the silkscreen are the user's choices."""
    plan = plan_module()
    layer = plan.PlotLayer("SilkTop", "F.SilkS", "Silk top")
    settings = {
        "gerber": {
            "plot_values": False,
            "plot_references": False,
            "subtract_mask_from_silk": False,
        }
    }

    command = plan.gerber_command("cli", Path("b"), Path("o"), [layer], settings)

    assert "--exclude-value" in command
    assert "--exclude-refdes" in command
    assert "--subtract-soldermask" not in command
    assert not {"--no-x2", "--no-netlist", "--disable-aperture-macros"} & set(command)
    assert not {"--sketch-pads-on-fab-layers", "--include-border-title"} & set(command)


def test_the_drill_command_is_the_swig_paths(modules: SimpleNamespace) -> None:
    """Millimetres, decimal zeros, the plot origin, separate PTH and NPTH files, PDF maps."""
    command = plan_module().drill_command("cli", Path("b.kicad_pcb"), Path("out"))

    assert command == [
        "cli",
        "pcb",
        "export",
        "drill",
        "--output",
        "out",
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
        "b.kicad_pcb",
    ]


# -- running it


class Cli:
    """Stand in for kicad-cli: write the files the real one would, and note what it was given."""

    def __init__(self, fail: bool = False) -> None:
        self.calls: list[list[str]] = []
        self.projects: list[tuple[Path, list[str]]] = []
        self.fail = fail

    def __call__(self, command: list[str], **_options: object) -> SimpleNamespace:
        """Run one command as kicad-cli would."""
        self.calls.append(command)
        board = Path(command[-1])
        self.projects.append(
            (
                board,
                sorted(
                    path.name
                    for path in board.parent.iterdir()
                    if path.name.startswith("board.")
                ),
            )
        )
        output = Path(command[command.index("--output") + 1])
        output.mkdir(parents=True, exist_ok=True)
        if self.fail:
            return SimpleNamespace(returncode=2, stdout="", stderr="boom: no board\n")
        stem = board.stem
        if command[3] == "gerbers":
            layer = command[command.index("--layers") + 1]
            (output / f"{stem}-{layer.replace('.', '_')}.gbr").write_text("G04*\n")
            (output / f"{stem}-job.gbrjob").write_text("{}")
        else:
            for kind in ("PTH", "NPTH"):
                (output / f"{stem}-{kind}.drl").write_text("M48\n")
                (output / f"{stem}-{kind}-drl_map.pdf").write_text("%PDF")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def make(
    modules: SimpleNamespace,
    tmp_path: Path,
    cli: Cli,
    monkeypatch: pytest.MonkeyPatch,
    *,
    zones: tuple = (),
    settings: dict | None = None,
    copper: int = 2,
):
    """Return a fabrication over a fake KiCad whose kicad-cli is ``cli``."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "board.kicad_pro").write_text("{}")
    (project / "board.kicad_dru").write_text("(version 1)")
    (project / "other.txt").write_text("not for kicad-cli")
    kicad = FakeKiCad(
        [Part("R1", pads=(PadSpec("1"),))],
        board_filename="board.kicad_pcb",
        project_path=str(project),
        zones=zones,
    )
    kicad.copper_layers = copper
    kicad.cli_path = str(tmp_path / "cli.exe")
    (tmp_path / "cli.exe").write_text("")
    host_module = sys.modules[f"{PACKAGE}.kicad_backend.ipc.host"]
    client = sys.modules[f"{PACKAGE}.kicad_backend.ipc.client"]
    host = host_module.IpcHost(client.Connection(kicad), (10, 99, 0), "10.99.0")
    parent = SimpleNamespace(settings=settings or {}, store=SimpleNamespace())
    monkeypatch.setattr(subprocess, "run", cli)
    return modules.fabrication_ipc.IpcFabrication(parent, host), kicad, project


def test_gerbers_are_plotted_from_a_temporary_copy_and_named_as_the_swig_path_names_them(
    modules: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One run per layer; the files land in the Gerber folder, nothing else is left."""
    cli = Cli()
    fabrication, kicad, project = make(modules, tmp_path, cli, monkeypatch)
    before = sorted(path.name for path in project.iterdir())

    fabrication.generate_geber(2)

    written = sorted(path.name for path in Path(fabrication.gerberdir).iterdir())
    assert written == sorted(
        f"board-{suffix}.gbr" for suffix, _layer in TOP + BOTTOM + EDGE
    )
    assert len(cli.calls) == 9
    assert cli.calls[0][0] == str(tmp_path / "cli.exe")  # the one KiCad named
    for board, files in cli.projects:
        # the copy holds the board, its project file and rules, nothing else of the project
        assert files == ["board.kicad_dru", "board.kicad_pcb", "board.kicad_pro"]
        assert board.parent != project
        assert not board.parent.exists()  # cleaned up
    assert (
        sorted(path.name for path in project.iterdir()) == before
    )  # nothing beside the board
    assert "SaveDocumentToString" in kicad.sent
    assert "SaveDocument" not in kicad.sent


def test_old_gerbers_are_cleared_first_as_the_swig_path_does(
    modules: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale file of an earlier plot does not end up in the archive."""
    fabrication, _kicad, _project = make(modules, tmp_path, Cli(), monkeypatch)
    stale = Path(fabrication.gerberdir) / "board-Old.gbr"
    stale.write_text("old")

    fabrication.generate_geber(2)

    assert not stale.exists()


def test_the_drill_files_are_named_as_the_swig_path_names_them(
    modules: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PTH and NPTH files and their PDF maps, one kicad-cli run, a temporary copy."""
    cli = Cli()
    fabrication, _kicad, _project = make(modules, tmp_path, cli, monkeypatch)

    fabrication.generate_excellon()

    assert sorted(path.name for path in Path(fabrication.gerberdir).iterdir()) == [
        "board-NPTH-drl_map.pdf",
        "board-NPTH.drl",
        "board-PTH-drl_map.pdf",
        "board-PTH.drl",
    ]
    assert len(cli.calls) == 1
    assert not cli.projects[0][0].parent.exists()


def test_the_archive_holds_what_the_swig_path_archives(
    modules: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The base zip step takes every Gerber and drill file from the Gerber folder."""
    import zipfile  # noqa: PLC0415

    fabrication, _kicad, _project = make(modules, tmp_path, Cli(), monkeypatch)
    fabrication.generate_geber(2)
    fabrication.generate_excellon()

    archive = fabrication.zip_gerber_excellon()

    with zipfile.ZipFile(archive) as zipped:
        assert sorted(zipped.namelist()) == sorted(
            [f"board-{suffix}.gbr" for suffix, _layer in TOP + BOTTOM + EDGE]
            + [
                "board-NPTH-drl_map.pdf",
                "board-NPTH.drl",
                "board-PTH-drl_map.pdf",
                "board-PTH.drl",
            ]
        )


def test_a_kicad_cli_that_fails_says_so_and_leaves_no_copy(
    modules: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its own last words are in the error, and the temporary project is removed."""
    cli = Cli(fail=True)
    fabrication, _kicad, _project = make(modules, tmp_path, cli, monkeypatch)

    with pytest.raises(RuntimeError, match="kicad-cli failed.*boom: no board"):
        fabrication.generate_geber(2)

    assert not cli.projects[0][0].parent.exists()


def test_a_missing_kicad_cli_refuses_with_a_message(
    modules: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the CLI of the running KiCad there are no Gerbers; nothing is searched on PATH."""
    cli = Cli()
    fabrication, kicad, _project = make(modules, tmp_path, cli, monkeypatch)
    kicad.cli_path = str(tmp_path / "absent.exe")

    for step in (lambda: fabrication.generate_geber(2), fabrication.generate_excellon):
        with pytest.raises(
            modules.fabrication_ipc.ExportRefused, match="kicad-cli was not found"
        ):
            step()

    assert cli.calls == []


def test_a_name_too_long_for_a_file_is_refused_before_plotting(
    modules: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The 255-byte limit is checked as the SWIG path checks it."""
    cli = Cli()
    fabrication, _kicad, _project = make(modules, tmp_path, cli, monkeypatch)
    fabrication.filename = "x" * 250 + ".kicad_pcb"

    with pytest.raises(ValueError, match="exceeds 255 bytes"):
        fabrication.generate_geber(2)

    assert cli.calls == []


def test_the_copper_layer_count_comes_from_the_board_when_none_is_chosen(
    modules: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Auto plots a 4-layer board with its two inner layers."""
    cli = Cli()
    fabrication, _kicad, _project = make(modules, tmp_path, cli, monkeypatch, copper=4)

    fabrication.generate_geber(None)

    assert len(cli.calls) == 11


# -- zones


def test_an_empty_copper_zone_is_an_error_finding_after_the_refill(
    modules: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """KiCad refills, and a zone that still holds no copper is listed; rule areas are not."""
    zones = (
        copper_zone([LAYER.BL_F_Cu], "empty"),
        copper_zone([LAYER.BL_B_Cu], "keepout", rule_area=True),
    )
    fabrication, kicad, _project = make(
        modules, tmp_path, Cli(), monkeypatch, zones=zones
    )
    kicad.fill_fails = True

    regions = fabrication.fill_zone_regions()

    assert kicad.refills == 1
    assert [(r.zone_name, r.layer_name, r.net_name) for r in regions] == [
        ("empty", "F.Cu", "GND")
    ]
    assert regions[0].refill_performed is True
    assert regions[0].contours


def test_a_refilled_zone_is_not_listed(
    modules: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a good refill every copper layer of the zone holds copper."""
    zones = (copper_zone([LAYER.BL_F_Cu, LAYER.BL_B_Cu], "pour"),)
    fabrication, kicad, _project = make(
        modules, tmp_path, Cli(), monkeypatch, zones=zones
    )

    assert fabrication.fill_zone_regions() == []
    assert kicad.sent.count("RefillZones") == 1
    assert "Ping" in kicad.sent  # it waited for the fill


def test_without_the_refill_setting_zones_are_only_checked(
    modules: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refill is optional, as on the SWIG path; the check is not."""
    zones = (copper_zone([LAYER.BL_F_Cu], "empty"),)
    fabrication, kicad, _project = make(
        modules,
        tmp_path,
        Cli(),
        monkeypatch,
        zones=zones,
        settings={"gerber": {"fill_zones": False}},
    )

    regions = fabrication.fill_zone_regions()

    assert kicad.refills == 0
    assert [r.layer_name for r in regions] == ["F.Cu"]
    assert regions[0].refill_performed is False


def test_the_refill_is_logged_as_leaving_the_board_changed(
    modules: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The log says the refill is not an undo step."""
    fabrication, _kicad, _project = make(modules, tmp_path, Cli(), monkeypatch)

    with caplog.at_level(logging.INFO):
        fabrication.fill_zone_regions()

    assert "not an undo step" in caplog.text


def test_the_export_commands_are_refused_outside_the_fabrication_path(
    modules: SimpleNamespace,
) -> None:
    """Refill, save-to-string and the rest only go through ``Connection.fabrication()``."""
    client = sys.modules[f"{PACKAGE}.kicad_backend.ipc.client"]
    connection = client.Connection(FakeKiCad())
    host_module = sys.modules[f"{PACKAGE}.kicad_backend.ipc.host"]
    host = host_module.IpcHost(connection, (10, 99, 0), "10.99.0")
    from kipy.proto.board import board_commands_pb2 as board_commands  # noqa: PLC0415

    with pytest.raises(client.BackendError, match="not allowed"):
        connection.send(board_commands.RefillZones(), board_commands.RefillZones)
    assert host.board_text()  # inside its own context it is allowed
    with pytest.raises(client.BackendError, match="not allowed"):
        connection.send(board_commands.RefillZones(), board_commands.RefillZones)


def test_a_filled_teardrop_is_logged_and_another_is_a_finding(
    modules: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """As on the SWIG path: an empty generated teardrop KiCad marks filled is not a finding."""
    zones = (
        copper_zone([LAYER.BL_F_Cu], "informational", teardrop=True, filled=True),
        copper_zone([LAYER.BL_B_Cu], "unfilled", teardrop=True, filled=False),
    )
    fabrication, kicad, _project = make(
        modules, tmp_path, Cli(), monkeypatch, zones=zones
    )
    kicad.fill_fails = True

    with caplog.at_level(logging.INFO):
        regions = fabrication.fill_zone_regions()

    assert [(r.zone_name, r.is_teardrop) for r in regions] == [("unfilled", True)]
    assert "Empty generated teardrop" in caplog.text


def test_the_boards_stored_plot_settings_are_not_passed_on(
    modules: SimpleNamespace,
) -> None:
    """The SWIG plot controller ignores what the board stores, so kicad-cli must too.

    Checked on KiCad 10.0.5 with a board storing plot-on-all-layers for
    Edge.Cuts, Gerber precision 5, negative, mirror, no Gerber attributes and
    more: its Gerbers equal those of the same board with default settings.
    """
    plan = plan_module()
    layer = plan.PlotLayer("CuTop", "F.Cu", "Top layer")

    command = plan.gerber_command("cli", Path("b"), Path("o"), [layer], {})

    assert "--board-plot-params" not in command
    assert "--common-layers" not in command
    assert command[command.index("--precision") + 1] == "6"
