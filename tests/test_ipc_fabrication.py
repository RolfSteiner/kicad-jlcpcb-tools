"""BOM and placement files made from a board read through the IPC API."""

from collections.abc import Iterator
import csv
from importlib import import_module
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

pytest.importorskip("kipy")

from .backend_contract.support import MM, PadSpec, Part  # noqa: E402
from .ipc_fake import FakeKiCad  # noqa: E402
from .wx_harness import load_correction_modules  # noqa: E402

PACKAGE = "_ipc_fabrication_tests"
ORIGIN = (1 * MM, 2 * MM)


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
        ),
        replacements={"pcbnew": None},
    ) as loaded:
        yield loaded


def two_pads(width: float = 0.9, height: float = 0.95) -> tuple[PadSpec, ...]:
    """Return the two pads of a small passive, 1.6 mm apart."""
    return (
        PadSpec("1", at=(-0.8, 0.0), size=(width, height)),
        PadSpec("2", at=(0.8, 0.0), size=(width, height)),
    )


def make(
    modules: SimpleNamespace,
    tmp_path: Path,
    parts: list[Part],
    *,
    corrections: tuple = (),
    store_parts: dict | None = None,
):
    """Return a fabrication over a fake KiCad holding ``parts``, and the fake."""
    kicad = FakeKiCad(
        parts,
        board_filename="board.kicad_pcb",
        project_path=str(tmp_path),
        origin=ORIGIN,
    )
    kicad.add_pad_boxes()
    host_module = sys.modules[f"{PACKAGE}.kicad_backend.ipc.host"]
    client = sys.modules[f"{PACKAGE}.kicad_backend.ipc.client"]
    host = host_module.IpcHost(client.Connection(kicad), (10, 99, 0), "10.99.0")
    store = store_parts or {
        part.reference: {
            "reference": part.reference,
            "value": part.value,
            "footprint": part.footprint.partition(":")[2],
            "lcsc": "C123",
            "exclude_from_bom": int(part.exclude_from_bom),
            "exclude_from_pos": int(part.exclude_from_pos),
            "is_dnp": part.dnp,
        }
        for part in parts
    }
    snapshot = modules.library.CorrectionSnapshot(
        db_path=str(tmp_path / "corrections.db"),
        scope="global",
        rows=(),
        corrections=corrections,
        issues=(),
    )
    parent = SimpleNamespace(
        settings={},
        library=SimpleNamespace(read_correction_data=lambda: snapshot),
        store=SimpleNamespace(
            get_part=store.get,
            read_all=lambda: list(store.values()),
            read_bom_parts=lambda parts=None: [  # noqa: ARG005
                {
                    "refs": ",".join(store),
                    "value": "10k",
                    "footprint": "R_0603",
                    "lcsc": "C123",
                }
            ],
        ),
    )
    return modules.fabrication_ipc.IpcFabrication(parent, host), kicad


def cpl(fabrication) -> list[dict[str, str]]:
    """Write and read the placement file."""
    fabrication.generate_cpl()
    with Path(fabrication.get_cpl_csv_path()).open(newline="") as stream:
        return list(csv.DictReader(stream))


@pytest.mark.parametrize(
    "angle,side,rotation",
    [
        (0.0, "top", "0.0"),
        (90.0, "top", "90.0"),
        (-90.0, "top", "-90.0"),
        (-45.0, "top", "-45.0"),
        (0.0, "bottom", "180.0"),
        (-90.0, "bottom", "270.0"),
    ],
)
def test_placement_rows_follow_the_swig_rules(
    modules: SimpleNamespace,
    tmp_path: Path,
    angle: float,
    side: str,
    rotation: str,
) -> None:
    """Rotation, side, origin and pad centre are what the SWIG code would write.

    A bottom footprint's angle is mirrored on the Y axis; the position is the
    middle of the box round its soldered pads, less the board's aux origin,
    with Y inverted.
    """
    part = Part(
        "R1",
        footprint="Lib:R_0603",
        pads=two_pads(),
        at=(10.0, 20.0),
        angle=angle,
        side=side,
    )
    fabrication, _ = make(modules, tmp_path, [part])

    (row,) = cpl(fabrication)

    assert row["Designator"] == "R1"
    assert row["Package"] == "R_0603"
    assert row["Rotation"] == rotation
    assert row["Layer"] == side
    assert (row["Mid X"], row["Mid Y"]) == ("9.000000", "-18.000000")


def test_the_pad_centre_uses_integer_box_arithmetic(
    modules: SimpleNamespace, tmp_path: Path
) -> None:
    """Odd-nanometre box extents are halved to whole nanometres, not as floats.

    The two pad boxes span x 9_200_000 to 11_600_001 and y 19_524_999 to
    20_475_002 nm. Half of an odd span is cut: the centre is x 10_400_000
    and y 20_000_000, where float arithmetic gives .5 on both.
    """
    part = Part("R1", footprint="Lib:R_0603", pads=two_pads(), at=(10.0, 20.0))
    fabrication, kicad = make(modules, tmp_path, [part])
    kicad.boxes["pad-R1-0"] = (9_200_000, 19_525_000, 10_100_001, 20_475_000)
    kicad.boxes["pad-R1-1"] = (10_700_000, 19_524_999, 11_600_001, 20_475_002)

    (row,) = cpl(fabrication)

    assert (row["Mid X"], row["Mid Y"]) == ("9.400000", "-18.000000")


def test_the_integer_centre_is_cut_before_the_origin_is_taken_off(
    modules: SimpleNamespace, tmp_path: Path
) -> None:
    """Left of the origin an odd span still halves down, not towards zero.

    The pad boxes span x -2_400_001 to 0 nm: the centre is -1_200_001, so
    Mid X is -2.200001 once the 1 mm origin is taken off. Halving as a float
    gives -1_200_000.5 and then -2.200000.
    """
    part = Part("R1", footprint="Lib:R_0603", pads=two_pads(), at=(0.0, 0.0))
    fabrication, kicad = make(modules, tmp_path, [part])
    kicad.boxes["pad-R1-0"] = (-2_400_001, 0, -1_500_000, 1_000_000)
    kicad.boxes["pad-R1-1"] = (-1_000_000, 0, 0, 1_000_000)

    (row,) = cpl(fabrication)

    assert (row["Mid X"], row["Mid Y"]) == ("-2.200001", "1.500000")


def test_a_part_with_no_soldered_pad_sits_at_its_anchor(
    modules: SimpleNamespace, tmp_path: Path
) -> None:
    """Only bare holes: the footprint's own position stands in for a pad centre."""
    part = Part(
        "H1",
        footprint="Lib:M3",
        pads=(PadSpec("", "npth", size=(0.8, 0.8)),),
        at=(10.0, 20.0),
    )
    fabrication, _ = make(modules, tmp_path, [part])

    (row,) = cpl(fabrication)

    assert (row["Mid X"], row["Mid Y"]) == ("9.000000", "-18.000000")


def test_do_not_populate_parts_are_left_out_of_both_files(
    modules: SimpleNamespace, tmp_path: Path
) -> None:
    """A part marked DNP on the board is in neither the placement file nor the BOM."""
    parts = [
        Part("R1", footprint="Lib:R_0603", pads=two_pads()),
        Part("R2", footprint="Lib:R_0603", pads=two_pads(), dnp=True, at=(5.0, 5.0)),
        Part(
            "R3",
            footprint="Lib:R_0603",
            pads=two_pads(),
            exclude_from_pos=True,
            at=(8.0, 8.0),
        ),
    ]
    fabrication, _ = make(modules, tmp_path, parts)

    rows = cpl(fabrication)
    groups = fabrication.prepare_bom()

    assert [row["Designator"] for row in rows] == ["R1"]
    assert [group.references for group in groups] == [("R1", "R3")]


def test_a_correction_turns_the_part_as_for_swig(
    modules: SimpleNamespace, tmp_path: Path
) -> None:
    """A rotation correction is added to the rotation read from KiCad."""
    part = Part("R1", footprint="Lib:R_0603", pads=two_pads(), angle=90.0)
    fabrication, _ = make(
        modules,
        tmp_path,
        [part],
        corrections=(modules.data.Correction("R1", 180, (0, 0)),),
    )

    (row,) = cpl(fabrication)

    assert row["Rotation"] == "270.0"


def test_an_ordinary_generation_reads_the_board_live(
    modules: SimpleNamespace, tmp_path: Path
) -> None:
    """The frozen rows are checked against the board again before writing."""
    part = Part("R1", footprint="Lib:R_0603", pads=two_pads(), at=(10.0, 20.0))
    fabrication, kicad = make(modules, tmp_path, [part])

    output = fabrication.begin_ordinary_generation(())
    fabrication.write_cpl(output.cpl_rows)
    fabrication.end_ordinary_generation()

    assert (
        Path(fabrication.get_cpl_csv_path())
        .read_text()
        .splitlines()[1]
        .startswith("R1,10k,R_0603,9.000000")
    )
    assert "GetOpenDocuments" in kicad.sent


def test_a_moved_part_stops_the_generation(
    modules: SimpleNamespace, tmp_path: Path
) -> None:
    """A footprint moved in KiCad between the read and the write is not written."""
    part = Part("R1", footprint="Lib:R_0603", pads=two_pads(), at=(10.0, 20.0))
    fabrication, kicad = make(modules, tmp_path, [part])
    output = fabrication.begin_ordinary_generation(())

    kicad.footprints[0].position.x_nm += 1000
    for item in kicad.footprints[0].definition.items:
        item.Clear()

    with pytest.raises(RuntimeError, match="changed during generation"):
        fabrication.write_cpl(output.cpl_rows)


def test_the_review_lists_only_the_forced_drc_that_cannot_run(
    modules: SimpleNamespace,
) -> None:
    """Gerbers are made now; only a forced DRC, which needs scripting, is reported."""
    ipc_findings = import_module(f"{PACKAGE}.ipc_findings")
    host = SimpleNamespace(unavailable=lambda feature: f"{feature} is off")

    plain = ipc_findings.unavailable_findings(host, {})
    forced = ipc_findings.unavailable_findings(host, {"gerber": {"force_drc": True}})

    assert plain == []
    assert [f.check for f in forced] == ["DRC"]
    assert "Forced DRC is off" in forced[0].detail
