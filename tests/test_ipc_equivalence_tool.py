"""The geometric Gerber comparison the equivalence gate relies on."""

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parent.parent


def load() -> ModuleType:
    """Load the comparison tool, which is a script and not a package."""
    spec = importlib.util.spec_from_file_location(
        "ipc_equivalence_compare", ROOT / "tools" / "ipc_equivalence" / "compare.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


HEADER = "%FSLAX46Y46*%\n%MOMM*%\n"


def gerber(apertures: str, body: str) -> str:
    """Build a small Gerber from aperture definitions and drawing words."""
    return f"{HEADER}{apertures}\n{body}\nM02*\n"


def square(side_nm: int, shift_nm: int = 0) -> str:
    """Return a dark region: a square of the given side, its corner shifted."""
    a, b = shift_nm, shift_nm + side_nm
    return (
        "G36*\n"
        f"X{a}Y{a}D02*\nG01*\nX{b}Y{a}D01*\nX{b}Y{b}D01*\nX{a}Y{b}D01*\nX{a}Y{a}D01*\n"
        "G37*"
    )


def test_aperture_numbers_and_order_do_not_count() -> None:
    """The same flashes under other numbers, in another order, are the same Gerber."""
    tool = load()
    left = gerber(
        "%ADD10C,0.5*%\n%ADD11R,1X2*%",
        "D10*\nX1000000Y2000000D03*\nD11*\nX3000000Y4000000D03*",
    )
    right = gerber(
        "%ADD12R,1X2*%\n%ADD13C,0.5*%",
        "D12*\nX3000000Y4000000D03*\nD13*\nX1000000Y2000000D03*",
    )

    assert tool.gerber(left) == tool.gerber(right)


def test_a_moved_or_resized_flash_counts() -> None:
    """A flash a micrometre away, or of another size, is a difference."""
    tool = load()
    base = gerber("%ADD10C,0.5*%", "D10*\nX1000000Y2000000D03*")
    moved = gerber("%ADD10C,0.5*%", "D10*\nX1001000Y2000000D03*")
    larger = gerber("%ADD10C,0.6*%", "D10*\nX1000000Y2000000D03*")

    assert tool.gerber(base) != tool.gerber(moved)
    assert tool.gerber(base) != tool.gerber(larger)


def test_regions_may_differ_by_nanometres_but_not_by_a_visible_sliver() -> None:
    """A zone fill that differs by 3 nm is the same copper; one 50 um larger is not."""
    pytest.importorskip("shapely")
    tool = load()
    base = gerber("", square(10_000_000))
    tiny = gerber("", square(10_000_003))
    larger = gerber("", square(10_050_000))

    assert tool.region_difference(base, tiny)[1] is False
    assert tool.region_difference(base, larger)[1] is True


def test_clear_regions_take_copper_away() -> None:
    """A clear-polarity region removes what an earlier dark one drew."""
    pytest.importorskip("shapely")
    tool = load()
    solid = gerber("", "%LPD*%\n" + square(10_000_000))
    holed = gerber(
        "",
        "%LPD*%\n" + square(10_000_000) + "\n%LPC*%\n" + square(4_000_000, 3_000_000),
    )

    area, thick = tool.region_difference(solid, holed)

    assert thick is True
    assert area == pytest.approx(16.0)


def test_drill_hits_and_slots_are_compared_by_tool_and_place() -> None:
    """Excellon files match when tools, hits and slot ends do, whatever the tool numbers."""
    tool = load()
    first = "M48\nT1C0.800\n%\nT1\nX1.0Y2.0\nT2C1.2\nT2\nG00X5.0Y5.0\nM15\nG01X5.0Y8.0\nM16\n"
    second = "M48\nT3C1.2\nT5C0.800\n%\nT5\nX1.0Y2.0\nT3\nG00X5.0Y8.0\nM15\nG01X5.0Y5.0\nM16\n"
    other = first.replace("X1.0Y2.0", "X1.0Y2.1")

    assert tool.excellon(first) == tool.excellon(second)
    assert tool.excellon(first) != tool.excellon(other)
