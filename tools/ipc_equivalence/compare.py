"""Compare two Gerber or Excellon files by geometry, not by text.

A Gerber is reduced to a multiset of primitives: flashes, draws, arcs and
region contours, each with its aperture's shape, its polarity and its
coordinates in the file's own integer units. Aperture numbering, ordering of
operations, X2 attributes, comments and dates do not count. Excellon files
are reduced to drill hits and slots by tool diameter. Usage:

    python compare.py A_DIR B_DIR   # files with equal names are compared

Known, explained difference between KiCad 10.0.5 and 10.99: next to a
non-plated slot or hole the 10.99 zone fill keeps 0.25 mm (the hole clearance)
where 10.0.5 keeps 0.5 mm (the zone clearance), which shows as a region
difference thicker than 10 um.
"""

from collections import Counter
import math
from pathlib import Path
import re
import sys

# nm; zone fills are computed by each KiCad and differ by nanometres
REGION_QUANTUM = 1000
# Split a Gerber into statements: extended commands %...% and plain words ending in *
_STATEMENT = re.compile(r"%([^%]*)%|([^%*]*)\*")
_COORDINATES = re.compile(
    r"(?:G0[123])?(?:X(-?\d+))?(?:Y(-?\d+))?(?:I(-?\d+))?(?:J(-?\d+))?(?:D0?([123]))?$"
)


def _snap(value: int) -> int:
    return round(value / REGION_QUANTUM)


def _snap_segment(seg: tuple) -> tuple:
    if seg[0] == "line":
        return ("line", tuple(sorted(tuple(_snap(c) for c in p) for p in seg[1])))
    return (
        "arc",
        tuple(sorted(tuple(_snap(c) for c in p) for p in seg[1])),
        seg[2],
        tuple(_snap(c) for c in seg[3]),
    )


def gerber(
    text: str, snap_regions: bool = False, with_regions: bool = False
) -> Counter:
    """Return the multiset of primitives a Gerber draws.

    Region contours, which is what a zone fill is, are compared to within
    ``REGION_QUANTUM`` nanometres when ``snap_regions`` is set.
    """
    macros: dict[str, str] = {}
    apertures: dict[str, str] = {}
    prims: Counter = Counter()
    x = y = 0
    aperture = ""
    polarity = "D"
    mode = "G01"
    region: list = []
    in_region = False
    statements = []
    for match in _STATEMENT.finditer(text.replace("\r", "")):
        if match.group(1) is not None:
            statements.append(("ext", match.group(1)))
        elif match.group(2).strip():
            statements.append(("word", match.group(2).strip()))
    fs = re.compile(r"FSLAX(\d)(\d)Y(\d)(\d)")
    pending_macro = None
    for kind, content in statements:
        if kind == "ext":
            for part in [p for p in content.split("*") if p.strip()]:
                part = part.strip()
                if part.startswith("MO"):
                    pass
                elif part.startswith("AM"):
                    pending_macro = part[2:]
                    macros[pending_macro] = ""
                elif pending_macro and not part.startswith(
                    (
                        "AD",
                        "AB",
                        "LP",
                        "FS",
                        "TF",
                        "TA",
                        "TO",
                        "TD",
                        "LM",
                        "LR",
                        "LS",
                        "SR",
                    )
                ):
                    macros[pending_macro] += part + ";"
                elif part.startswith("AD"):
                    pending_macro = None
                    m = re.match(r"ADD(\d+)([^,]+)(?:,(.*))?", part)
                    num, name, params = m.group(1), m.group(2), m.group(3) or ""
                    if name in ("C", "R", "O", "P"):  # standard apertures
                        apertures["D" + num] = f"{name}:{params}"
                    else:
                        apertures["D" + num] = f"{name}:{macros.get(name, '')}:{params}"
                elif part.startswith("LP"):
                    polarity = part[2:]
                elif part.startswith("FS"):
                    assert fs.match(part), part
            continue
        word = content
        pending_macro = None
        if word in ("G01", "G02", "G03"):
            mode = word
            continue
        if word == "G75":
            continue
        if word == "G36":
            in_region, region = True, []
            continue
        if word == "G37":
            in_region = False
            if with_regions:
                if snap_regions:
                    region = [_snap_segment(seg) for seg in region]
                prims[("region", polarity, tuple(sorted(region)))] += 1
            continue
        m = _COORDINATES.match(word)
        if m and any(m.groups()):
            nx = int(m.group(1)) if m.group(1) is not None else x
            ny = int(m.group(2)) if m.group(2) is not None else y
            op = m.group(5)
            i = int(m.group(3) or 0)
            j = int(m.group(4) or 0)
            if word[:3] in ("G01", "G02", "G03"):
                mode = word[:3]
            if op == "3":
                prims[
                    ("flash", polarity, apertures.get(aperture, aperture), nx, ny)
                ] += 1
            elif op == "1":
                ends = tuple(sorted(((x, y), (nx, ny))))
                if mode == "G01":
                    seg = ("line", ends)
                else:
                    seg = (
                        "arc",
                        tuple(sorted(((x, y), (nx, ny)))),
                        mode
                        if (x, y) <= (nx, ny)
                        else ("G03" if mode == "G02" else "G02"),
                        (i, j) if (x, y) <= (nx, ny) else (x + i - nx, y + j - ny),
                    )
                if in_region:
                    region.append(seg)
                else:
                    prims[
                        ("draw", polarity, apertures.get(aperture, aperture), seg)
                    ] += 1
            x, y = nx, ny
            continue
        m = re.match(r"D(\d+)$", word)
        if m and int(m.group(1)) >= 10:
            aperture = "D" + m.group(1)
    return prims


def _arc_points(start, end, i, j, mode):
    """Sample an arc drawn from ``start`` to ``end`` about start + (i, j)."""
    cx, cy = start[0] + i, start[1] + j
    a0 = math.atan2(start[1] - cy, start[0] - cx)
    a1 = math.atan2(end[1] - cy, end[0] - cx)
    radius = math.hypot(start[0] - cx, start[1] - cy)
    if mode == "G03":
        while a1 <= a0:
            a1 += 2 * math.pi
    else:
        while a1 >= a0:
            a1 -= 2 * math.pi
    steps = max(2, int(abs(a1 - a0) / math.radians(1)))
    return [
        (
            cx + radius * math.cos(a0 + (a1 - a0) * k / steps),
            cy + radius * math.sin(a0 + (a1 - a0) * k / steps),
        )
        for k in range(1, steps + 1)
    ]


def region_geometry(text: str):
    """Return the copper the Gerber's regions leave, in millimetres (shapely).

    Regions are folded in file order: a dark one adds, a clear one takes away.
    Several contours in one region are taken as even-odd, so inner ones are holes.
    """
    from shapely.geometry import Polygon  # noqa: PLC0415
    from shapely.ops import unary_union  # noqa: PLC0415

    result = Polygon()
    polarity, mode = "D", "G01"
    x = y = 0
    contours: list = []
    in_region = False
    for match in _STATEMENT.finditer(text.replace("\r", "")):
        if match.group(1) is not None:
            for part in match.group(1).split("*"):
                if part.startswith("LP"):
                    polarity = part[2:].strip()
            continue
        word = match.group(2).strip()
        if word in ("G01", "G02", "G03"):
            mode = word
        elif word == "G36":
            in_region, contours = True, []
        elif word == "G37":
            in_region = False
            shape = Polygon()
            for contour in contours:
                if len(contour) >= 3:
                    shape = shape.symmetric_difference(Polygon(contour).buffer(0))
            result = (
                result.union(shape) if polarity == "D" else result.difference(shape)
            )
        else:
            m = _COORDINATES.match(word)
            if not (m and any(m.groups())):
                continue
            if word[:3] in ("G01", "G02", "G03"):
                mode = word[:3]
            nx = int(m.group(1)) if m.group(1) is not None else x
            ny = int(m.group(2)) if m.group(2) is not None else y
            if in_region:
                if m.group(5) == "2":
                    contours.append([(nx / 1e6, ny / 1e6)])
                elif m.group(5) == "1":
                    if not contours:
                        contours.append([(x / 1e6, y / 1e6)])
                    if mode == "G01":
                        contours[-1].append((nx / 1e6, ny / 1e6))
                    else:
                        arc = _arc_points(
                            (x / 1e6, y / 1e6),
                            (nx / 1e6, ny / 1e6),
                            int(m.group(3) or 0) / 1e6,
                            int(m.group(4) or 0) / 1e6,
                            mode,
                        )
                        contours[-1].extend(arc)
            x, y = nx, ny
    return unary_union([result])


def region_difference(
    left: str, right: str, thickness_mm: float = 0.01
) -> tuple[float, bool]:
    """Return the area where two files' regions differ (mm2) and whether any difference is thicker than ``thickness_mm``."""
    a, b = region_geometry(left), region_geometry(right)
    difference = a.symmetric_difference(b)
    return difference.area, not difference.buffer(-thickness_mm / 2).is_empty


def excellon(text: str) -> Counter:
    """Return the multiset of drill hits and slots, by tool diameter."""
    tools: dict[str, str] = {}
    current = ""
    hits: Counter = Counter()
    last = None
    routing = False
    slot_start = None
    for raw in text.replace("\r", "").split("\n"):
        line = raw.strip()
        if not line or line.startswith(";"):
            continue
        m = re.match(r"T(\d+)C([\d.]+)", line)
        if m:
            tools["T" + str(int(m.group(1)))] = m.group(2)
            continue
        m = re.match(r"T(\d+)$", line)
        if m:
            current = tools.get("T" + str(int(m.group(1))), "")
            continue
        if line == "M15":
            routing = True
            continue
        if line == "M16":
            routing = False
            if slot_start is not None and last is not None:
                hits[("slot", current, tuple(sorted((slot_start, last))))] += 1
            slot_start = None
            continue
        m = re.match(
            r"(G0[015]|G85)?X(-?[\d.]+)Y(-?[\d.]+)(?:G85X(-?[\d.]+)Y(-?[\d.]+))?$", line
        )
        if m:
            point = (float(m.group(2)), float(m.group(3)))
            if m.group(4):
                hits[
                    (
                        "slot",
                        current,
                        tuple(sorted((point, (float(m.group(4)), float(m.group(5)))))),
                    )
                ] += 1
            elif m.group(1) == "G00":
                slot_start = point
                last = point
            elif m.group(1) == "G01" and routing:
                last = point
            else:
                hits[("hit", current, point)] += 1
    return hits


def compare_dirs(a: Path, b: Path) -> dict[str, tuple[int, int, float, bool]]:
    """Return, per file, how many primitives only A and only B have, and how their regions differ.

    The region difference is ``region_difference``'s, for Gerbers only. A
    file missing from B counts as (-1, -1).
    """
    result = {}
    for path in sorted(a.iterdir()):
        other = b / path.name
        if path.suffix not in (".gbr", ".drl"):
            continue
        if not other.exists():
            result[path.name] = (-1, -1, 0.0, False)
            continue
        left_text = path.read_text(errors="replace")
        right_text = other.read_text(errors="replace")
        parse = gerber if path.suffix == ".gbr" else excellon
        left, right = parse(left_text), parse(right_text)
        area, thick = (
            region_difference(left_text, right_text)
            if path.suffix == ".gbr"
            else (0.0, False)
        )
        result[path.name] = (
            sum((left - right).values()),
            sum((right - left).values()),
            area,
            thick,
        )
    return result


if __name__ == "__main__":
    for name, (only_a, only_b, area, thick) in compare_dirs(
        Path(sys.argv[1]), Path(sys.argv[2])
    ).items():
        flag = "" if (only_a, only_b) == (0, 0) and not thick else "  <-- DIFFERENT"
        print(  # noqa: T201
            f"{name:28} only-A {only_a:5} only-B {only_b:5}  fill-diff {area:9.5f} mm2 {'THICK' if thick else 'thin(<10um)'}{flag}"
        )
