"""Findings for what KiCad's IPC API cannot do, shown before generating."""

from collections.abc import Mapping
from typing import Any

from .generation_review import Finding, drc_failed_finding


def unavailable_findings(host: Any, settings: Mapping[str, Any]) -> list[Finding]:
    """Say why a forced DRC cannot run on this KiCad, when the settings ask for one."""
    if settings.get("gerber", {}).get("force_drc", False):
        return [drc_failed_finding(host.unavailable("Forced DRC") or "")]
    return []
