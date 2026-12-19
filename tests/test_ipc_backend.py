"""The IPC backend's connection, reads and refusals, against an in-memory KiCad."""

from collections.abc import Iterator
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

pytest.importorskip("kipy")

from kipy.errors import ApiError  # noqa: E402
from kipy.proto.board import board_types_pb2 as bt  # noqa: E402
from kipy.proto.common import ApiStatusCode, commands  # noqa: E402

from .backend_contract.support import PadSpec, Part  # noqa: E402
from .ipc_fake import FakeKiCad  # noqa: E402
from .wx_harness import load_siblings  # noqa: E402


@pytest.fixture
def ipc() -> Iterator[SimpleNamespace]:
    """Load the IPC backend under a scoped name; no pcbnew import is needed."""
    with load_siblings(
        "_ipc_backend_tests",
        (
            "kicad_backend",
            "kicad_backend.records",
            "kicad_backend.ipc",
            "kicad_backend.ipc.client",
            "kicad_backend.ipc.read",
            "kicad_backend.ipc.write",
            "kicad_backend.ipc.host",
        ),
        {},
    ) as modules:
        yield SimpleNamespace(
            api=modules["kicad_backend"],
            backend=modules["kicad_backend.ipc"],
            client=modules["kicad_backend.ipc.client"],
            read=modules["kicad_backend.ipc.read"],
            write=modules["kicad_backend.ipc.write"],
            host=modules["kicad_backend.ipc.host"],
        )


def backend_for(ipc: SimpleNamespace, kicad: FakeKiCad, **options: object):
    """Return an IPC backend over a fake KiCad."""
    options.setdefault("version", (10, 99, 0))
    return ipc.backend.IpcBackend(ipc.client.Connection(kicad), **options)


def test_only_allowed_commands_are_sent(ipc: SimpleNamespace) -> None:
    """A command outside the list is refused before it reaches KiCad."""
    kicad = FakeKiCad()
    connection = ipc.client.Connection(kicad)

    with pytest.raises(ipc.api.BackendError, match="not allowed"):
        connection.send(commands.Ping(), commands.GetVersionResponse)

    assert kicad.sent == []


def test_a_call_from_another_thread_is_refused(ipc: SimpleNamespace) -> None:
    """KiCad is only called from the thread that connected, the window's."""
    kicad = FakeKiCad()
    connection = ipc.client.Connection(kicad)
    errors = []

    def call() -> None:
        try:
            connection.send(commands.GetVersion(), commands.GetVersionResponse)
        except Exception as error:
            errors.append(error)

    thread = threading.Thread(target=call)
    thread.start()
    thread.join()

    assert [type(error) for error in errors] == [ipc.api.BackendError]
    assert kicad.sent == []


def test_a_busy_kicad_is_reported_in_plain_words(ipc: SimpleNamespace) -> None:
    """KiCad's busy status becomes an error that says what to do."""
    kicad = FakeKiCad([Part("R1")])
    kicad.busy = True

    with pytest.raises(ipc.api.BackendError, match="KiCad is busy"):
        backend_for(ipc, kicad).snapshot()


def test_other_api_errors_pass_through(ipc: SimpleNamespace) -> None:
    """An error KiCad gives for a command that failed is not renamed."""

    class Refusing:
        def send(self, _command: object, _response_type: object) -> None:
            raise ApiError("refused", "refused", ApiStatusCode.AS_BAD_REQUEST)

    connection = ipc.client.Connection(Refusing())

    with pytest.raises(ApiError, match="refused"):
        connection.send(commands.GetVersion(), commands.GetVersionResponse)


def test_no_board_open_raises_board_changed(ipc: SimpleNamespace) -> None:
    """KiCad's "no handler" and an empty list both mean there is no board."""
    kicad = FakeKiCad([Part("R1")])
    backend = backend_for(ipc, kicad)
    kicad.documents.clear()

    with pytest.raises(ipc.api.BoardChanged):
        backend.info()
    with pytest.raises(ipc.api.BoardChanged):
        backend.snapshot()


def test_the_board_token_names_the_project_and_file(ipc: SimpleNamespace) -> None:
    """The same board reads the same token; another file or folder reads another."""
    first = backend_for(ipc, FakeKiCad(project_path="/a", board_filename="x.kicad_pcb"))
    again = backend_for(ipc, FakeKiCad(project_path="/a", board_filename="x.kicad_pcb"))
    other_folder = backend_for(
        ipc, FakeKiCad(project_path="/b", board_filename="x.kicad_pcb")
    )
    other_file = backend_for(
        ipc, FakeKiCad(project_path="/a", board_filename="y.kicad_pcb")
    )

    assert first.info() == again.info()
    assert first.info().board_token not in {
        other_folder.info().board_token,
        other_file.info().board_token,
    }
    assert Path(first.info().file_name) == Path("/a") / "x.kicad_pcb"


def test_a_replaced_board_trips_the_shared_lock(ipc: SimpleNamespace) -> None:
    """The session's check refuses a board that is not the one the lock was made for."""
    kicad = FakeKiCad([Part("R1")])
    lock = ipc.api.BoardLock(backend_for(ipc, kicad).info().board_token)
    backend = backend_for(ipc, kicad, lock=lock)
    kicad.documents[0].board_filename = "other.kicad_pcb"

    with pytest.raises(ipc.api.BoardChanged):
        lock.admit(backend.info().board_token)

    assert lock.tripped


def named(ipc: SimpleNamespace, kicad: FakeKiCad, *references: str):
    """Return the backend, its snapshot and the footprints with these references."""
    backend = backend_for(ipc, kicad)
    snapshot = backend.snapshot()
    found = [
        next(c for c in snapshot.components if c.reference == reference)
        for reference in references
    ]
    return backend, snapshot, found


def assign(ipc: SimpleNamespace, record: object, text: str = "C9") -> object:
    """Return an edit that sets a footprint's LCSC field."""
    return ipc.api.default_edit(record, set_fields=(("LCSC", text),))


def test_a_kicad_older_than_the_checked_one_is_not_written_to(
    ipc: SimpleNamespace,
) -> None:
    """The server version is checked before the first write; nothing is sent for an older one."""
    kicad = FakeKiCad([Part("R1")])
    backend = ipc.backend.IpcBackend(ipc.client.Connection(kicad), version=(10, 0, 5))
    (r1,) = backend.snapshot().components
    kicad.sent.clear()

    with pytest.raises(ipc.api.Unsupported):
        backend.apply("assign", [assign(ipc, r1)])
    with pytest.raises(ipc.api.Unsupported):
        backend.edits_needed([assign(ipc, r1)])

    assert kicad.sent == []


def test_a_batch_is_one_commit_and_one_undo_step(ipc: SimpleNamespace) -> None:
    """Three footprints change in one commit named for the action; the board is never saved."""
    kicad = FakeKiCad([Part("R1"), Part("R2"), Part("R3")])
    backend, snapshot, found = named(ipc, kicad, "R1", "R2", "R3")
    kicad.sent.clear()

    after = backend.apply("Assign LCSC", [assign(ipc, record) for record in found])

    assert kicad.sent.count("BeginCommit") == 1
    assert kicad.sent.count("UpdateItems") == 1
    assert kicad.sent.count("EndCommit") == 1
    assert kicad.commits == ["Assign LCSC"]
    assert len(kicad.undo_stack) == 1
    assert kicad.drops == 0
    assert not {"SaveDocument", "SaveCopyOfDocument", "RunAction"} & set(kicad.sent)
    assert [c.default.fields["LCSC"].text for c in after.components] == ["C9"] * 3


def test_a_batch_that_changes_nothing_opens_no_commit(ipc: SimpleNamespace) -> None:
    """KiCad marks the board modified for every commit, so a no-op is not sent."""
    kicad = FakeKiCad([Part("R1", fields=(("LCSC", "C9"),))])
    backend, _snapshot, (r1,) = named(ipc, kicad, "R1")
    kicad.sent.clear()

    assert backend.edits_needed([assign(ipc, r1)]) is False
    backend.apply("Assign LCSC", [assign(ipc, r1)])

    assert "BeginCommit" not in kicad.sent


def test_a_new_field_is_written_as_kicads_scripting_writes_one(
    ipc: SimpleNamespace,
) -> None:
    """Shown, on the footprint's side, at its anchor and unmirrored, numbered by KiCad."""
    kicad = FakeKiCad([Part("R1", side="bottom", at=(5.0, 6.0), angle=77.0)])
    backend, _snapshot, (r1,) = named(ipc, kicad, "R1")

    after = backend.apply("Assign LCSC", [assign(ipc, r1)])

    (written,) = [
        field
        for _i, field in ipc.write._own_fields(kicad.footprints[0])
        if field.name == "LCSC"
    ]
    assert after.get(r1.key).default.fields["LCSC"].visible is True
    assert written.text.layer == bt.BoardLayer.BL_B_SilkS
    assert (written.text.text.position.x_nm, written.text.text.position.y_nm) == (
        5_000_000,
        6_000_000,
    )
    assert written.text.text.attributes.mirrored is False
    assert written.text.id.value.startswith("numbered-")


def test_a_write_kicad_ignores_is_rejected_and_nothing_is_undone(
    ipc: SimpleNamespace,
) -> None:
    """KiCad says OK and changes nothing: the write is rejected.

    An empty commit leaves no undo step, so undoing would take back the
    user's last action; the board is left alone, and the commit is not dropped
    since KiCad accepted the update.
    """
    kicad = FakeKiCad([Part("R1")])
    backend, snapshot, (r1,) = named(ipc, kicad, "R1")
    kicad.ignore_updates = True

    with pytest.raises(ipc.api.EditRejected, match="does not read back"):
        backend.apply("Assign LCSC", [assign(ipc, r1)])

    assert kicad.drops == 0
    assert "RunAction" not in kicad.sent
    assert backend.snapshot() == snapshot
    assert not backend.lock.tripped


def test_a_write_that_alters_another_footprint_is_not_undone(
    ipc: SimpleNamespace,
) -> None:
    """Only the edited paths of the target may differ, and no other footprint at all.

    Another footprint that changed while the write went on may be the user's
    own action, which an undo would take back: nothing is undone, and the
    message says where to look.
    """
    kicad = FakeKiCad([Part("R1"), Part("R2")])
    backend, _snapshot, (r1,) = named(ipc, kicad, "R1")
    kicad.alter_on_update = True

    with pytest.raises(ipc.api.EditRecoveryFailed, match="Edit > Undo"):
        backend.apply("Assign LCSC", [assign(ipc, r1)])

    assert "RunAction" not in kicad.sent
    assert backend.lock.tripped


def test_a_user_edit_between_the_commit_and_the_read_back_is_not_undone(
    ipc: SimpleNamespace,
) -> None:
    """The user moves a part right after the commit: their action is the last undo step."""
    kicad = FakeKiCad([Part("R1"), Part("R2")])
    backend, _snapshot, (r1,) = named(ipc, kicad, "R1")

    def user_edit() -> None:
        kicad.footprints[1].position.x_nm += 1_000_000

    kicad.on_commit = user_edit

    with pytest.raises(ipc.api.EditRecoveryFailed, match="Edit > Undo"):
        backend.apply("Assign LCSC", [assign(ipc, r1)])

    assert "RunAction" not in kicad.sent
    assert kicad.undo_stack  # the user's step is still there to be taken back by them


def test_a_user_edit_between_the_first_read_and_the_commit_writes_nothing(
    ipc: SimpleNamespace,
) -> None:
    """A footprint changed after the batch was checked is not written over."""
    kicad = FakeKiCad([Part("R1"), Part("R2")])
    backend, _snapshot, (r1,) = named(ipc, kicad, "R1")
    kicad.on_begin = lambda: setattr(
        kicad.footprints[0].value_field.text.text, "text", "22k"
    )

    with pytest.raises(ipc.api.StaleTarget, match="changed while"):
        backend.apply("Assign LCSC", [assign(ipc, r1)])

    assert kicad.footprints[0].value_field.text.text.text == "22k"
    assert kicad.commits == [] and kicad.drops == 1
    assert "RunAction" not in kicad.sent


def test_an_update_that_fails_after_staging_is_ended_and_taken_back(
    ipc: SimpleNamespace,
) -> None:
    """An error from UpdateItems may have staged items: the commit is ended, not dropped."""
    kicad = FakeKiCad([Part("R1")])
    backend, snapshot, (r1,) = named(ipc, kicad, "R1")
    kicad.fail_writes.add("R1")

    with pytest.raises(ipc.api.EditRejected):
        backend.apply("Assign LCSC", [assign(ipc, r1)])

    assert kicad.drops == 0
    assert kicad.commits == ["Assign LCSC"]
    assert "RunAction" in kicad.sent
    assert backend.snapshot() == snapshot


def test_an_update_that_fails_with_nothing_staged_leaves_an_empty_commit(
    ipc: SimpleNamespace,
) -> None:
    """A failure that staged nothing is not dropped; an empty commit adds no undo step."""
    kicad = FakeKiCad([Part("R1")])
    backend, snapshot, (r1,) = named(ipc, kicad, "R1")
    kicad.update_error = ApiError("bad", "bad", ApiStatusCode.AS_BAD_REQUEST)

    with pytest.raises(ipc.api.EditRejected):
        backend.apply("Assign LCSC", [assign(ipc, r1)])

    assert kicad.drops == 0
    assert kicad.undo_stack == []
    assert "RunAction" not in kicad.sent
    assert backend.snapshot() == snapshot


def test_a_busy_update_is_dropped_and_reported_as_busy(ipc: SimpleNamespace) -> None:
    """Busy is answered before anything is staged, so the commit is dropped."""
    kicad = FakeKiCad([Part("R1")])
    backend, snapshot, (r1,) = named(ipc, kicad, "R1")
    kicad.update_error = ApiError("busy", "busy", ApiStatusCode.AS_BUSY)

    with pytest.raises(ipc.client.Busy):
        backend.apply("Assign LCSC", [assign(ipc, r1)])

    assert kicad.drops == 1
    assert backend.snapshot() == snapshot
    assert not backend.lock.tripped


def test_a_first_field_on_a_rotated_bottom_footprint_reads_back(
    ipc: SimpleNamespace,
) -> None:
    """KiCad may give the new field the footprint's angle; the read-back accepts what it sent.

    On KiCad 10.99 the proto read back holds the angle that was sent (0) while
    the saved file writes the footprint's own; the fake models the proto.
    """
    kicad = FakeKiCad([Part("R1", side="bottom", angle=77.0, at=(5.0, 6.0))])
    backend, _snapshot, (r1,) = named(ipc, kicad, "R1")

    after = backend.apply("Assign LCSC", [assign(ipc, r1)])

    assert after.get(r1.key).default.fields["LCSC"].text == "C9"


def test_the_busy_status_is_its_own_error(ipc: SimpleNamespace) -> None:
    """Only a busy answer is a Busy; a lost connection is another BackendError."""
    assert issubclass(ipc.client.Busy, ipc.api.BackendError)

    class Lost:
        def send(self, _command: object, _response_type: object) -> None:
            raise ipc.client.KipyConnectionError("gone")

    with pytest.raises(ipc.api.BackendError) as raised:
        ipc.client.Connection(Lost()).send(
            commands.GetVersion(), commands.GetVersionResponse
        )
    assert not isinstance(raised.value, ipc.client.Busy)


def test_a_large_batch_gets_a_longer_wait(ipc: SimpleNamespace) -> None:
    """The socket's timeouts are raised while an update is sent, and put back."""
    socket = SimpleNamespace(recv_timeout=10_000, send_timeout=10_000)
    client = SimpleNamespace(_conn=socket)
    connection = ipc.client.Connection(client)

    with connection.patience(60_000):
        assert (socket.recv_timeout, socket.send_timeout) == (60_000, 60_000)

    assert (socket.recv_timeout, socket.send_timeout) == (10_000, 10_000)


def test_the_zone_refill_waits_only_while_kicad_is_busy(
    ipc: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lost connection ends the wait at once; a busy answer is waited out."""
    monkeypatch.setattr(ipc.host.time, "sleep", lambda _seconds: None)
    kicad = FakeKiCad([Part("R1")])
    host = ipc.host.IpcHost(ipc.client.Connection(kicad), (10, 99, 0), "10.99.0")

    host.refill_zones()
    assert kicad.sent.count("Ping") == 3  # busy twice, then done

    kicad.sent.clear()
    kicad.busy_pings = 5

    def lost(*_args: object, **_kwargs: object) -> None:
        raise ipc.client.KipyConnectionError("gone")

    real = kicad.send

    def send(command: object, response_type: object) -> object:
        if type(command).__name__ == "Ping":
            lost()
        return real(command, response_type)

    host.connection._client = SimpleNamespace(send=send)
    with pytest.raises(ipc.api.BackendError, match="connection to KiCad was lost"):
        host.refill_zones(timeout=2.0)


def test_a_refused_write_that_changed_nothing_closes_the_commit(
    ipc: SimpleNamespace,
) -> None:
    """When KiCad refuses every item, nothing was replaced and the commit may be dropped."""
    kicad = FakeKiCad([Part("R1")])
    backend, snapshot, (r1,) = named(ipc, kicad, "R1")
    kicad.refuse_updates = True

    with pytest.raises(ipc.api.EditRejected, match="invalid data"):
        backend.apply("Assign LCSC", [assign(ipc, r1)])

    assert kicad.drops == 1
    assert kicad.undo_stack == []
    assert backend.snapshot() == snapshot


def test_an_undo_that_fails_trips_the_lock(ipc: SimpleNamespace) -> None:
    """A bad write that cannot be undone refuses the board until the plugin is reopened."""
    kicad = FakeKiCad([Part("R1")])
    backend, _snapshot, (r1,) = named(ipc, kicad, "R1")
    kicad.fail_writes.add("R1")  # the write lands as written, then errors
    kicad.undo_fails = True

    with pytest.raises(ipc.api.EditRecoveryFailed):
        backend.apply("Assign LCSC", [assign(ipc, r1)])

    assert backend.lock.reason == ipc.api.EDIT_RECOVERY_FAILED


def test_a_busy_kicad_writes_nothing(ipc: SimpleNamespace) -> None:
    """A tool or dialog in the editor makes KiCad answer busy; nothing is begun."""
    kicad = FakeKiCad([Part("R1")])
    backend, _snapshot, (r1,) = named(ipc, kicad, "R1")
    edit = assign(ipc, r1)
    kicad.sent.clear()
    kicad.busy = True

    with pytest.raises(ipc.api.BackendError, match="KiCad is busy"):
        backend.apply("Assign LCSC", [edit])

    kicad.busy = False
    assert "UpdateItems" not in kicad.sent
    assert not backend.lock.tripped


def test_a_board_that_vanishes_after_the_write_is_unread(ipc: SimpleNamespace) -> None:
    """The write was kept; the board cannot be read again, so it is refused."""
    kicad = FakeKiCad([Part("R1")])
    backend, _snapshot, (r1,) = named(ipc, kicad, "R1")
    kicad.on_commit = kicad.documents.clear

    with pytest.raises(ipc.api.BoardUnread):
        backend.apply("Assign LCSC", [assign(ipc, r1)])

    assert backend.lock.tripped


def test_the_comparison_masks_only_what_kicad_numbers_itself(
    ipc: SimpleNamespace,
) -> None:
    """A new field's ids and the item order do not count; any other change does."""
    kicad = FakeKiCad([Part("R1", fields=(("LCSC", "C1"),), pads=(PadSpec("1"),))])
    original = kicad.footprints[0]
    comparable = ipc.write.comparable
    edit = ipc.api.ComponentEdit("k", "r", set_fields=(("MPN", "x"),))
    new = ipc.write.edited(original, edit)
    server = bt.FootprintInstance()
    server.CopyFrom(new)
    items = list(server.definition.items)
    del server.definition.items[:]
    server.definition.items.extend(reversed(items))
    for _index, field in ipc.write._own_fields(server):
        if field.name == "MPN":
            field.id.SetInParent()
            field.text.id.value = "numbered-1"
            server.definition.items[_index].Pack(field)

    assert comparable(server, ("MPN",)) == comparable(new, ("MPN",))
    assert comparable(server) != comparable(new)  # without saying it is new
    # an existing field's id, a pad, a value and an attribute are not masked
    for change in (
        lambda fp: setattr(fp.reference_field.text.id, "value", "other"),
        lambda fp: setattr(fp.value_field.text.text, "text", "other"),
        lambda fp: setattr(fp.attributes, "exclude_from_bill_of_materials", True),
        lambda fp: setattr(fp.position, "x_nm", 7),
    ):
        moved = bt.FootprintInstance()
        moved.CopyFrom(server)
        change(moved)
        assert comparable(moved, ("MPN",)) != comparable(server, ("MPN",))


def test_an_npth_pad_has_copper_only_beyond_its_hole(ipc: SimpleNamespace) -> None:
    """KiCad's own rule: a bare hole's land must be larger than its drill."""

    def pad(shape: int, width: int, height: int) -> bt.Pad:
        built = bt.Pad()
        built.type = bt.PT_NPTH
        built.pad_stack.layers.append(bt.BoardLayer.BL_F_Cu)
        built.pad_stack.drill.diameter.x_nm = built.pad_stack.drill.diameter.y_nm = 3000
        land = built.pad_stack.copper_layers.add()
        land.layer = bt.BoardLayer.BL_F_Cu
        land.shape = shape
        land.size.x_nm, land.size.y_nm = width, height
        return built

    def copper(built: bt.Pad) -> bool:
        return ipc.read.on_copper(built, built.pad_stack.copper_layers[0])

    assert copper(pad(bt.PSS_CIRCLE, 3000, 3000)) is False
    assert copper(pad(bt.PSS_CIRCLE, 3500, 3500)) is True
    assert copper(pad(bt.PSS_OVAL, 3000, 3000)) is False
    assert copper(pad(bt.PSS_OVAL, 3000, 3200)) is True
    plated = pad(bt.PSS_CIRCLE, 3000, 3000)
    plated.type = bt.PT_PTH
    assert copper(plated) is True
    bare = pad(bt.PSS_CIRCLE, 4000, 4000)
    del bare.pad_stack.layers[:]
    assert copper(bare) is False


def test_pads_and_courtyard_ask_kicad_for_boxes_once(ipc: SimpleNamespace) -> None:
    """One bounding-box call covers every courtyard shape of the board."""
    parts = [
        Part("R1", pads=(PadSpec("1"),), courtyard=(-1.0, -1.0, 1.0, 1.0)),
        Part("R2", courtyard=(-1.0, -1.0, 1.0, 1.0), at=(5.0, 5.0)),
    ]
    kicad = FakeKiCad(parts)

    backend_for(ipc, kicad).snapshot()

    assert kicad.sent.count("GetBoundingBox") == 1
    assert kicad.sent.count("GetItems") == 1


def test_a_footprint_with_an_unknown_item_still_reads(ipc: SimpleNamespace) -> None:
    """Items this reader does not know, a reference point among them, are passed over."""
    kicad = FakeKiCad([Part("R1")])
    unknown = commands.GetVersionResponse()
    unknown.version.major = 1
    from .ipc_fake import pack  # noqa: PLC0415

    kicad.footprints[0].definition.items.append(pack(unknown))

    (record,) = backend_for(ipc, kicad).snapshot().components

    assert record.reference == "R1"


def test_connect_names_the_server_version(
    ipc: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``connect`` returns the version KiCad reports and uses the given socket."""
    made = {}

    def fake_client(socket: str, name: str, token: str, timeout: int) -> FakeKiCad:
        made.update(socket=socket, name=name, timeout=timeout)
        return FakeKiCad()

    monkeypatch.setattr(ipc.client, "KiCadClient", fake_client)

    _connection, version, text = ipc.client.connect("ipc:///tmp/x.sock", timeout_ms=5)

    assert version == (10, 99, 0)
    assert text == "10.99.0-test"
    assert made["socket"] == "ipc:///tmp/x.sock"
    assert made["timeout"] == 5


def test_connect_never_falls_back_to_a_default_socket(
    ipc: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the socket KiCad named, there is no connection to make."""
    monkeypatch.delenv("KICAD_API_SOCKET", raising=False)

    with pytest.raises(ipc.api.BackendError, match="KICAD_API_SOCKET"):
        ipc.client.connect()


def test_the_host_words_a_disabled_feature(ipc: SimpleNamespace) -> None:
    """The message names the feature and the KiCad, and says where to go instead."""
    host = ipc.host.IpcHost(ipc.client.Connection(FakeKiCad()), (10, 99, 0), "10.99.0")

    assert host.unavailable("Design variants") == (
        "Design variants needs KiCad's Python scripting, which KiCad 10.99 no "
        "longer has. It is switched off here; use KiCad 7 to 10 for it."
    )
    assert host.unavailable("Generate") is None


def test_the_stand_in_for_pcbnew_raises_on_any_use(ipc: SimpleNamespace) -> None:
    """A call nobody ported fails loudly, and getattr with a default still works."""
    stub = ipc.host.IpcHost.pcbnew

    with pytest.raises(AttributeError):
        stub.GetBoard()
    assert getattr(stub, "GetSettingsManager", None) is None


def test_order_number_placeholders_are_counted_on_the_silkscreen(
    ipc: SimpleNamespace,
) -> None:
    """The text, a filled 5, 8 or 10 mm square and a filled 10 x 2 mm bar count; others do not."""
    from .ipc_fake import silk_rectangle, silk_text  # noqa: PLC0415

    front, back = bt.BoardLayer.BL_F_SilkS, bt.BoardLayer.BL_B_SilkS
    kicad = FakeKiCad(
        texts=[
            silk_text(" JLCJLCJLCJLC ", 1, 1, front),
            silk_text("JLCJLCJLCJLC", 1, 1, bt.BoardLayer.BL_F_Fab),
            silk_text("hello", 1, 1, front),
        ],
        shapes=[
            silk_rectangle(0, 0, 5, 5, back),
            silk_rectangle(0, 0, 10, 2, front),
            silk_rectangle(0, 0, 6, 6, front),
            silk_rectangle(0, 0, 8, 8, front, filled=False),
            silk_rectangle(0, 0, 8, 8, bt.BoardLayer.BL_F_Fab),
        ],
    )
    host = ipc.host.IpcHost(ipc.client.Connection(kicad), (10, 99, 0), "10.99.0")
    logger = SimpleNamespace(info=lambda *_args: None)

    assert host.count_order_placeholders(logger) == 3


def test_a_busy_drop_is_retried_until_the_commit_closes(
    ipc: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """KiCad that was busy for the update may be busy for the drop; it is retried briefly."""
    monkeypatch.setattr(ipc.write.time, "sleep", lambda _seconds: None)
    kicad = FakeKiCad([Part("R1")])
    backend, snapshot, (r1,) = named(ipc, kicad, "R1")
    kicad.update_error = ApiError("busy", "busy", ApiStatusCode.AS_BUSY)
    kicad.busy_drops = 2

    with pytest.raises(ipc.client.Busy):
        backend.apply("Assign LCSC", [assign(ipc, r1)])

    assert kicad.drops == 1 and kicad._open is None
    assert backend.snapshot() == snapshot
    assert not backend.lock.tripped


def test_a_commit_that_will_not_close_is_reported_and_trips_the_lock(
    ipc: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the drop stays busy, the user is told a change may still be open."""
    monkeypatch.setattr(ipc.write.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(ipc.write, "DROP_SECONDS", 0.0)
    kicad = FakeKiCad([Part("R1")])
    backend, _snapshot, (r1,) = named(ipc, kicad, "R1")
    kicad.update_error = ApiError("busy", "busy", ApiStatusCode.AS_BUSY)
    kicad.busy_drops = 10**6

    with pytest.raises(ipc.api.EditRecoveryFailed, match="may still be open"):
        backend.apply("Assign LCSC", [assign(ipc, r1)])

    assert backend.lock.tripped


def test_the_end_of_the_commit_and_the_read_back_wait_as_long_as_the_update(
    ipc: SimpleNamespace,
) -> None:
    """After a slow update, KiCad is still given the long timeout, not the short one."""
    kicad = FakeKiCad([Part("R1")])
    socket = SimpleNamespace(recv_timeout=10_000, send_timeout=10_000)
    seen: list[tuple[str, int]] = []

    class Timed:
        _conn = socket

        def send(self, command: object, response_type: object) -> object:
            seen.append((type(command).__name__, socket.recv_timeout))
            return kicad.send(command, response_type)

    backend = ipc.backend.IpcBackend(
        ipc.client.Connection(Timed()), version=(10, 99, 0)
    )
    (r1,) = backend.snapshot().components
    seen.clear()

    backend.apply("Assign LCSC", [assign(ipc, r1)])

    long = {name: ms for name, ms in seen if ms > 10_000}
    assert {"UpdateItems", "EndCommit"} <= set(long)
    after_update = seen[[name for name, _ in seen].index("UpdateItems") :]
    commit_to_read_back = after_update[
        : [n for n, _ in after_update].index("EndCommit") + 2
    ]
    assert all(ms > 10_000 for _name, ms in commit_to_read_back)
    assert socket.recv_timeout == 10_000  # put back afterwards


def test_a_user_edit_to_a_target_after_the_commit_is_not_undone(
    ipc: SimpleNamespace,
) -> None:
    """A target in neither its old nor its written state was changed by the user."""
    kicad = FakeKiCad([Part("R1")])
    backend, _snapshot, (r1,) = named(ipc, kicad, "R1")
    kicad.ignore_updates = False

    def user_edit() -> None:
        kicad.footprints[0].value_field.text.text.text = "user's value"

    kicad.on_commit = user_edit
    kicad.alter_on_update = False

    with pytest.raises(ipc.api.EditRecoveryFailed, match="Edit > Undo"):
        backend.apply("Assign LCSC", [assign(ipc, r1)])

    assert "RunAction" not in kicad.sent
