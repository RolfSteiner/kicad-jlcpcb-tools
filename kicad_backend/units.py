"""KiCad's unit helpers for code that must run where ``pcbnew`` does not exist.

They give what the SWIG module's own functions give, whole nanometres from
millimetres by cutting, and a point that cuts as ``wxPoint`` does.
"""

PAD_ATTRIB_NPTH = 3  # PAD_ATTRIB values: PTH=0, SMD=1, CONN=2, NPTH=3


def FromMM(millimetres: float) -> int:  # noqa: N802
    """Return whole nanometres for millimetres, cut towards zero as KiCad does."""
    return int(millimetres * 1_000_000)


def ToMM(nanometres: float) -> float:  # noqa: N802
    """Return millimetres for nanometres."""
    return nanometres / 1_000_000


class wxPoint:  # noqa: N801
    """A point of whole nanometres; fractions are cut towards zero, as ``wxPoint`` cuts them."""

    def __init__(self, x: float, y: float) -> None:
        self.x = int(x)
        self.y = int(y)
