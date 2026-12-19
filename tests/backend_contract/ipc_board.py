"""Read a described board through the IPC backend, from an in-memory KiCad."""

from collections.abc import Sequence
from types import SimpleNamespace

import pytest

from .support import Board, Part


def ipc_board(
    modules: SimpleNamespace, parts: Sequence[Part], _request: pytest.FixtureRequest
) -> Board:
    """Hold the parts in a fake KiCad and read them through ``IpcBackend``.

    A failing write changes the footprint and then fails; undo then puts the
    footprint back unless the test says it cannot be.
    """
    from ..ipc_fake import FakeKiCad  # noqa: PLC0415

    kicad = FakeKiCad(parts, board_filename="board.kicad_pcb")
    connection = modules.ipc_client.Connection(kicad)
    backend = modules.ipc.IpcBackend(connection, version=(10, 99, 0))

    def close() -> None:
        kicad.documents.clear()

    def fail_writes(reference: str, restore: bool = True) -> None:
        kicad.fail_writes.add(reference)
        if not restore:
            kicad.unrestorable.add(reference)

    def place(key: str) -> int:
        keys = modules.api.footprint_keys(fp.id.value for fp in kicad.footprints)
        return keys.index(key)

    def delete(key: str) -> None:
        del kicad.footprints[place(key)]

    def move_first(key: str) -> None:
        kicad.footprints.insert(0, kicad.footprints.pop(place(key)))

    return Board(backend, close, fail_writes, delete, move_first)
