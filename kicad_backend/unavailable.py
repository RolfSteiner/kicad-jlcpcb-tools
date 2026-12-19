"""What a KiCad without Python scripting cannot do, in words for the user.

This module needs neither ``kipy`` nor ``pcbnew``, so any KiCad's plugin can
import it.
"""

from typing import Optional

# Features that need KiCad's Python scripting, switched off on such a KiCad.
IPC_DISABLED = (
    "Controlled impedance",
    "Design variants",
    "Forced DRC",
    "Selecting footprints in the PCB editor",
    "Copper zone preview",
)


def unavailable_message(feature: str, version: tuple[int, int, int]) -> Optional[str]:  # noqa: UP045
    """Return why a feature is off on this KiCad, or None for one that is not off."""
    if feature not in IPC_DISABLED:
        return None
    return (
        f"{feature} needs KiCad's Python scripting, which KiCad "
        f"{version[0]}.{version[1]} no longer has. It is switched off here; "
        "use KiCad 7 to 10 for it."
    )
