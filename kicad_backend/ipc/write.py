"""Write component edits to the board through KiCad's IPC API, as one undo step.

A batch is checked against the footprints as just read, written with one
``UpdateItems`` inside one commit, and read back. Every footprint is then
compared with what the edit should have left: only the edited paths may
differ, and every other footprint must be as it was. A write that does not
read back so is taken back.

KiCad is never asked to drop a commit after items were updated: that leaves
the board's groups pointing at stale footprints. A bad write is committed and
undone instead, and the footprints are read again to check the undo.
"""

from collections.abc import Sequence
import time
from typing import Any, Optional

from google.protobuf.any_pb2 import Any as AnyMessage
from kipy.proto.board import board_types_pb2 as board_types
from kipy.proto.common import commands
from kipy.proto.common.commands import editor_commands_pb2 as editor

from .. import (
    EDIT_RECOVERY_FAILED,
    BackendError,
    EditRecoveryFailed,
    EditRejected,
    StaleTarget,
)
from ..edits import check_batch, check_unshared, edited_state, same_state
from ..records import ComponentEdit, ComponentState, footprint_keys, footprint_revision
from . import read
from .client import UNDO_ACTION, Busy, Connection

# What KiCad is given to take a batch: at least this long, and this long for each footprint.
MIN_UPDATE_MS = 30_000
PER_ITEM_MS = 400
# How long a commit that KiCad will not close is retried before the user is told.
DROP_SECONDS = 5.0
DROP_INTERVAL = 0.25
COMMIT_STILL_OPEN = (
    "KiCad did not close the edit it was given, so a change may still be open "
    "in the PCB editor. Close any dialog or tool there, check Edit > Undo and "
    "inspect the board, then reopen JLCPCB Tools."
)
OTHERS_CHANGED = (
    "JLCPCB Tools wrote {label} to the board, but something else on the board "
    "changed while it did, so the write was not undone automatically (that undo "
    "could have taken back your own action). Check Edit > Undo in the PCB editor "
    "and inspect the board before editing."
)

_BUILT_IN = {
    "Reference": "reference_field",
    "Value": "value_field",
    "Datasheet": "datasheet_field",
    "Description": "description_field",
}


def _pack(message: Any) -> AnyMessage:
    """Wrap a message the way KiCad lists items."""
    wrapped = AnyMessage()
    wrapped.Pack(message)
    return wrapped


def _own_fields(footprint: Any) -> list[tuple[int, Any]]:
    """Return the footprint's own fields, with their place among its items."""
    found = []
    for index, item in enumerate(footprint.definition.items):
        if item.Is(board_types.Field.DESCRIPTOR):
            field = board_types.Field()
            item.Unpack(field)
            found.append((index, field))
    return found


def _new_field(footprint: Any, name: str, text: str) -> Any:
    """Build a field as KiCad's own scripting adds one.

    It is shown, on the silkscreen of the footprint's side, at the footprint's
    anchor and in the size of its reference. KiCad numbers the field and its
    text itself.
    """
    field = board_types.Field()
    field.name = name
    field.text.CopyFrom(footprint.reference_field.text)
    field.text.ClearField("id")
    field.text.text.position.CopyFrom(footprint.position)
    field.text.text.attributes.angle.value_degrees = 0
    field.text.text.attributes.mirrored = False
    field.text.text.attributes.visible = True
    field.text.text.text = text
    field.visible = True
    return field


def edited(footprint: Any, edit: ComponentEdit) -> Any:
    """Return a copy of the footprint with the edit's fields and flags written.

    A field that is set is set in every field of that name; one the footprint
    lacks is added. Visibility is the field's own ``visible``.
    """
    new = board_types.FootprintInstance()
    new.CopyFrom(footprint)
    for name, text in edit.set_fields:
        if name in _BUILT_IN:
            getattr(new, _BUILT_IN[name]).text.text.text = text
            continue
        found = False
        for index, field in _own_fields(new):
            if field.name == name:
                field.text.text.text = text
                new.definition.items[index].Pack(field)
                found = True
        if not found:
            new.definition.items.append(_pack(_new_field(new, name, text)))
    for name, shown in edit.field_visibility:
        if name in _BUILT_IN:
            getattr(new, _BUILT_IN[name]).visible = shown
            continue
        for index, field in _own_fields(new):
            if field.name == name:
                field.visible = shown
                new.definition.items[index].Pack(field)
    for name, value in edit.flags:
        if name == "exclude_from_bom":
            new.attributes.exclude_from_bill_of_materials = value
        elif name == "exclude_from_pos":
            new.attributes.exclude_from_position_files = value
    return new


def comparable(footprint: Any, added: Sequence[str] = ()) -> bytes:
    """Return a footprint's bytes with only what KiCad decides itself set aside.

    KiCad numbers a field it is given (the field's id and its text's id) and
    keeps a footprint's items in an order of its own. Fields named in
    ``added`` are new, so their numbers are cleared; the items are sorted.
    Nothing else is masked.
    """
    view = board_types.FootprintInstance()
    view.CopyFrom(footprint)
    items = []
    for item in view.definition.items:
        if item.Is(board_types.Field.DESCRIPTOR):
            field = board_types.Field()
            item.Unpack(field)
            if field.name in added:
                field.ClearField("id")
                field.text.ClearField("id")
            item = _pack(field)
        items.append((item.type_url, item.value))
    items.sort()
    del view.definition.items[:]
    for type_url, value in items:
        packed = AnyMessage()
        packed.type_url, packed.value = type_url, value
        view.definition.items.append(packed)
    return view.SerializeToString(deterministic=True)


class Target:
    """One footprint to write: as read, as it should read after, and its state then."""

    def __init__(
        self, footprint: Any, edit: ComponentEdit, state: ComponentState
    ) -> None:
        self.before = footprint
        self.after = edited(footprint, edit)
        self.state = state
        self.added = tuple(
            name
            for name, _text in edit.set_fields
            if name not in _BUILT_IN
            and all(field.name != name for _i, field in _own_fields(footprint))
        )


def prepare(footprints: Sequence[Any], edits: Sequence[ComponentEdit]) -> list[Target]:
    """Check the whole batch against the footprints; keep the edits that change them."""
    batch = check_batch(edits)
    uuids = [footprint.id.value for footprint in footprints]
    keys = footprint_keys(uuids)
    found = dict(zip(keys, footprints))
    counts = {uuid: uuids.count(uuid) for uuid in set(uuids)}
    targets = []
    try:
        for edit in batch:
            if edit.key not in found:
                raise StaleTarget(
                    "A footprint to edit is no longer on the board; nothing was written."
                )
            footprint = found[edit.key]
            reference = footprint.reference_field.text.text.text
            check_unshared(reference, counts[footprint.id.value])
            before = read.state(footprint)
            revision = footprint_revision(
                footprint.id.value,
                counts[footprint.id.value],
                read.lib_id(footprint),
                read.schematic_path(footprint),
                "bottom" if read.is_bottom(footprint) else "top",
                before,
            )
            if revision != edit.based_on:
                raise StaleTarget(
                    f"Footprint {reference} changed since it was read, or another "
                    "took its key; nothing was written."
                )
            state = edited_state(before, edit)
            if not same_state(state, before):
                targets.append(Target(footprint, edit, state))
    except BackendError:
        raise
    except Exception as error:
        raise EditRejected(str(error)) from error
    return targets


def _verify(
    footprints: Sequence[Any], targets: Sequence[Target], pre: Sequence[Any]
) -> Optional[str]:  # noqa: UP045
    """Return what is wrong with the board after the write, or None when it is right."""
    after = {footprint.id.value: footprint for footprint in footprints}
    if len(footprints) != len(pre) or set(after) != {fp.id.value for fp in pre}:
        return "the set of footprints changed"
    touched = {target.before.id.value: target for target in targets}
    for footprint in pre:
        now = after[footprint.id.value]
        target = touched.get(footprint.id.value)
        added = target.added if target else ()
        wanted = target.after if target else footprint
        reference = footprint.reference_field.text.text.text
        if comparable(now, added) != comparable(wanted, added):
            return f"footprint {reference} does not read back as written"
        if target and not same_state(read.state(now), target.state):
            return f"footprint {reference} holds another state"
    return None


def _begin(connection: Connection) -> Any:
    return connection.send(editor.BeginCommit(), editor.BeginCommitResponse).id


def _end(connection: Connection, commit: Any, action: int, message: str = "") -> None:
    end = editor.EndCommit()
    end.id.CopyFrom(commit)
    end.action = action
    end.message = message
    connection.send(end, editor.EndCommitResponse)


def _undo(connection: Connection) -> None:
    connection.send(commands.RunAction(action=UNDO_ACTION), commands.RunActionResponse)


def _unchanged(
    connection: Connection, document: Any, pre: Sequence[Any]
) -> Optional[bool]:  # noqa: UP045
    """Return whether the board holds exactly the footprints in ``pre``; None if unreadable."""
    try:
        return _verify(read.footprints(connection, document), (), pre) is None
    except Exception:
        return None


def _only_ours_changed(
    connection: Connection,
    document: Any,
    pre: Sequence[Any],
    targets: Sequence[Target],
) -> bool:
    """Return whether the board differs from before the write only by what was written.

    Every footprint but the targets must be as it was, and each target must be
    as it was or exactly as written. A target in a third state was changed by
    the user, whose step is then the last one to undo.
    """
    touched = {target.before.id.value: target for target in targets}
    try:
        now = {fp.id.value: fp for fp in read.footprints(connection, document)}
    except Exception:
        return False
    if len(now) != len(pre):
        return False
    for fp in pre:
        if fp.id.value not in now:
            return False
        target = touched.get(fp.id.value)
        seen = comparable(now[fp.id.value], target.added if target else ())
        if seen == comparable(fp):
            continue
        if target is None or seen != comparable(target.after, target.added):
            return False
    return True


def _take_back(  # noqa: PLR0917
    connection: Connection,
    document: Any,
    pre: Sequence[Any],
    targets: Sequence[Target],
    problem: str,
    label: str,
) -> None:
    """Undo the commit just made, check the board is as it was, and raise.

    Raise EditRejected with the problem when the board is as before, and
    EditRecoveryFailed when it is not. If the commit changed nothing there is
    nothing to undo, and undoing would take back the user's last action, so
    the board is left alone. The same goes when anything but the targets has
    changed since the write began: the last undo step may then be the user's
    own, so nothing is undone and the user is told where to look.
    """
    state = _unchanged(connection, document, pre)
    if state is False:
        if not _only_ours_changed(connection, document, pre, targets):
            raise EditRecoveryFailed(OTHERS_CHANGED.format(label=label))
        try:
            _undo(connection)
        except Exception as error:
            raise EditRecoveryFailed(EDIT_RECOVERY_FAILED) from error
        state = _unchanged(connection, document, pre)
    if state:
        raise EditRejected(f"KiCad did not take the edit: {problem}")
    raise EditRecoveryFailed(EDIT_RECOVERY_FAILED)


def _drop(
    connection: Connection,
    commit: Any,
    problem: str,
    error: Optional[Exception] = None,  # noqa: UP045
) -> None:
    """Close a commit in which KiCad took nothing, and raise.

    KiCad only stages what ``UpdateItems`` sends until the commit ends, so
    dropping it then changes nothing. It must not be used for a commit that
    was staged and accepted: that leaves KiCad's groups holding stale footprints.
    Raise ``error`` when given, else EditRejected.
    """
    deadline = time.monotonic() + DROP_SECONDS
    while True:
        try:
            _end(connection, commit, editor.CommitAction.CMA_DROP)
            break
        except Busy as failure:
            # KiCad that was busy for the update is probably busy for this too.
            if time.monotonic() > deadline:
                raise EditRecoveryFailed(COMMIT_STILL_OPEN) from failure
            time.sleep(DROP_INTERVAL)
        except Exception as failure:
            raise EditRecoveryFailed(COMMIT_STILL_OPEN) from failure
    if error is not None:
        raise error
    raise EditRejected(f"KiCad did not take the edit: {problem}")


def write(
    connection: Connection,
    document: Any,
    footprints: Sequence[Any],
    targets: Sequence[Target],
    label: str,
) -> None:
    """Write the targets in one commit and check them; take a bad write back.

    KiCad stages the update until the commit ends, so the footprints are
    read and compared after it. Raise EditRejected when the write failed and
    the board is as before, and EditRecoveryFailed when it could not be put
    back. A commit is dropped only while nothing was staged: before the
    update is sent, when KiCad answers busy, or when it refused every item.
    Any other failure of the update may have staged items, so the commit is
    ended, read back and, if it changed anything, undone; an empty commit
    leaves no undo step.
    """
    commit = _begin(connection)
    try:
        current = read.footprints(connection, document)
    except Exception as error:
        _drop(connection, commit, "", error)
    if _verify(current, (), footprints) is not None:
        # Nothing is staged yet, so the commit is dropped and the user's change kept.
        _drop(
            connection,
            commit,
            "",
            StaleTarget(
                "The board changed while the edit was being prepared; nothing was written."
            ),
        )
    update = editor.UpdateItems()
    update.header.document.CopyFrom(document)
    for target in targets:
        update.items.append(_pack(target.after))
    problem: Optional[str] = None  # noqa: UP045
    answer = None
    try:
        with connection.patience(max(MIN_UPDATE_MS, PER_ITEM_MS * len(targets))):
            answer = connection.send(update, editor.UpdateItemsResponse)
    except Busy as error:
        _drop(connection, commit, "", error)
    except Exception as error:
        problem = str(error) or type(error).__name__
    if answer is not None:
        results = list(answer.updated_items)
        refused = [r for r in results if r.status.code != editor.ItemStatusCode.ISC_OK]
        if len(refused) == len(results):
            _drop(
                connection,
                commit,
                refused[0].status.error_message if refused else "KiCad took no item",
            )
        if refused or len(results) != len(targets):
            problem = "KiCad refused part of the batch"
    # KiCad may still be working through a slow batch: the rest waits as long.
    with connection.patience(max(MIN_UPDATE_MS, PER_ITEM_MS * len(targets))):
        try:
            _end(connection, commit, editor.CommitAction.CMA_COMMIT, label)
        except Exception as error:
            raise EditRecoveryFailed(EDIT_RECOVERY_FAILED) from error
        if problem is None:
            try:
                problem = _verify(
                    read.footprints(connection, document), targets, footprints
                )
            except Exception as error:
                problem = f"the footprints could not be read back ({error})"
        if problem is not None:
            _take_back(connection, document, footprints, targets, problem, label)


__all__ = ["Target", "comparable", "edited", "prepare", "write"]
