import pytest
from installed_management_probe import changed_windows_registrations


def test_empty_run_container_has_no_startup_entry():
    empty_sha = "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"
    missing = {"count": 0, "sha256": empty_sha, "present": False}
    empty = {**missing, "present": True}
    entry = {"count": 1, "sha256": "synthetic-value-digest", "present": True}
    updated = {**entry, "sha256": "changed-synthetic-value-digest"}

    def changed(before, after, section="HKCU-64-Run"):
        return changed_windows_registrations({section: before}, {section: after})

    assert changed(missing, empty) == []
    assert changed(empty, missing) == []
    assert changed(missing, entry) == ["HKCU-64-Run"]
    assert changed(entry, empty) == ["HKCU-64-Run"]
    assert changed(entry, updated) == ["HKCU-64-Run"]
    assert changed(missing, empty, section="Startup-user") == ["Startup-user"]
    assert changed(entry, updated, section="TaskScheduler") == ["TaskScheduler"]
    assert changed_windows_registrations({"HKCU-64-Run": missing}, {}) == ["HKCU-64-Run"]


def test_task_definitions_distinguish_registration_notes_from_execution():
    from installed_management_probe import (
        scheduled_task_differences,
        scheduled_tasks_snapshot,
        verify_task_sentinel,
    )

    xml = """<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task" version="1.2">
    <RegistrationInfo><Date>first</Date><Description>synthetic note</Description><SecurityDescriptor>acl-old</SecurityDescriptor></RegistrationInfo>
    <Triggers><TimeTrigger><StartBoundary>2030-01-01T00:00:00</StartBoundary></TimeTrigger></Triggers>
    <Principals><Principal><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
    <Settings><Enabled>false</Enabled></Settings>
    <Actions><Exec><Command>synthetic-private-command</Command><Arguments>  sensitive arg  </Arguments></Exec></Actions>
    <Extension>future scheduler field</Extension>
    </Task>"""

    def snapshot(
        definition: str,
        path: str = r"\synthetic task",
        dacl: str = "synthetic-dacl",
        enabled: bool = False,
    ):
        return scheduled_tasks_snapshot(
            [{"path": path, "xml": definition, "dacl": dacl, "enabled": enabled}]
        )

    original = snapshot(xml)
    assert "synthetic-private-command" not in str(original)
    assert "sensitive arg" not in str(original)
    assert "synthetic task" not in str(original)
    (key,) = original["tasks"]

    def changes(other):
        return scheduled_task_differences(original["tasks"], other["tasks"])

    note = snapshot(xml.replace("first", "second").replace("synthetic note", "updated description"))
    diff = changes(note)
    assert diff["registration_metadata"] == {key: ["Date", "Description"]}
    assert not diff["execution"]
    assert changed_windows_registrations({"TaskScheduler": original}, {"TaskScheduler": note}) == []
    assert original["tasks"][key]["xml_sha256"] != note["tasks"][key]["xml_sha256"]

    for old, new, field in (
        ("sensitive arg", "different arg", "Actions"),
        ("  sensitive arg  ", "sensitive arg", "Actions"),
        ("2030-01-01", "2030-01-02", "Triggers"),
        ("LeastPrivilege", "HighestAvailable", "Principals"),
        ("false", "true", "Settings"),
        ("acl-old", "acl-new", "RegistrationInfo"),
        ("future scheduler field", "new scheduler value", "Extension"),
        ('version="1.2"', 'version="1.3"', "root_attributes"),
    ):
        updated = snapshot(xml.replace(old, new))
        assert changes(updated)["execution"] == {key: [field]}
        assert changed_windows_registrations(
            {"TaskScheduler": original}, {"TaskScheduler": updated}
        ) == ["TaskScheduler"]

    assert changes(snapshot(xml, dacl="updated-acl"))["execution"] == {key: ["dacl"]}
    assert changes(snapshot(xml, enabled=True))["execution"] == {key: ["effective_enabled"]}
    sentinel = {"path": r"\synthetic task", **original["tasks"][key]}
    verify_task_sentinel(original["tasks"], sentinel)
    with pytest.raises(AssertionError, match="xml_sha256"):
        verify_task_sentinel(note["tasks"], sentinel)
    with pytest.raises(AssertionError, match="dacl_sha256"):
        verify_task_sentinel(snapshot(xml, dacl="updated-acl")["tasks"], sentinel)
    assert changes(scheduled_tasks_snapshot([]))["execution"] == {key: ["removed"]}
    renamed = changes(snapshot(xml, path=r"\other task"))["execution"]
    assert sorted(renamed.values()) == [["added"], ["removed"]]
    assert changes(snapshot(xml.replace("\n    ", "\n        ")))["xml_representation"] == [key]


@pytest.mark.parametrize("case", ["spp", "push", "print implicit", "print explicit"])
def test_native_maintenance_needs_exact_identity_leaf_and_audit(monkeypatch, case):
    import installed_management_probe as probe

    path = {"spp": probe.SPP, "push": probe.PUSH}.get(case, probe.PRINT)
    old_time, new_time = "2030-01-01T12:10:03", "2030-01-01T12:10:10"
    if case == "spp":
        old_time += "+00:00"
        new_time += "+00:00"
    trigger = "CalendarTrigger" if case == "spp" else "TimeTrigger"
    old_setting = "<Enabled>true</Enabled>" if case == "print explicit" else ""
    xml = (
        '<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
        '<Principals><Principal id="fixture"/></Principals>'
        "<Actions><Exec><Command>synthetic command</Command></Exec></Actions>"
        f"<Settings>{old_setting}<Hidden>true</Hidden></Settings>"
        f"<Triggers><{trigger}><StartBoundary>{old_time}</StartBoundary>"
        f"<Delay>PT1M</Delay></{trigger}></Triggers></Task>"
    )
    proof = {
        "verified": True,
        "taskFileSecurity": "private fixture ACL",
        "imageHash": "fixture image",
    }
    original = {"path": path, "xml": xml, "proof": proof, "enabled": True}
    key = probe.text_digest(path)
    before = probe.scheduled_tasks_snapshot([original])
    pins = before["tasks"][key]["execution"]
    # Synthetic XML cannot qualify under the shipped native action/principal fingerprints.
    assert before["tasks"][key]["native"]["verified"] is False
    monkeypatch.setitem(probe.NATIVE_TASKS, path, (pins["Actions"], pins["Principals"]))
    before = probe.scheduled_tasks_snapshot([original])
    assert "private fixture ACL" not in str(before)
    if path == probe.PRINT:
        altered = xml.replace(old_setting + "<Hidden>", "<Enabled>false</Enabled><Hidden>")
    else:
        altered = xml.replace(old_time, new_time)
    update = {**original, "xml": altered, "enabled": path != probe.PRINT}
    event = {
        "id": 4701 if path == probe.PRINT else 4702,
        "client_pid_sha256": probe.text_digest("synthetic pid"),
        "subject_sha256": probe.text_digest("S-1-5-20" if path == probe.SPP else "S-1-5-18"),
        "event_local_second_sha256": probe.text_digest(new_time),
        "window_seconds": 15,
    }

    if path == probe.SPP:
        event["new_start_boundary_sha256"] = probe.text_digest(new_time)

    def accepted(row, events):
        after = probe.scheduled_tasks_snapshot([row])
        audit = {key: events}
        after["audit_events"] = audit
        differences = probe.scheduled_task_differences(before["tasks"], after["tasks"], audit)
        changed = probe.changed_windows_registrations(
            {"TaskScheduler": before}, {"TaskScheduler": after}
        )
        assert bool(changed) == bool(differences["execution"])
        return key in differences["host_maintenance_control_match"]

    assert accepted(update, [event])
    assert not accepted(update, [])
    assert not accepted(update, [event, event])
    assert not accepted(update, [{**event, "client_pid_sha256": None}])
    assert not accepted(update, [{**event, "id": 4698}])
    for src, dst in [
        ("synthetic command", "other command"),
        ("fixture", "other principal"),
        ("PT1M", "PT3M"),
        ("Hidden>true", "Hidden>false"),
        ("<StartBoundary>", '<StartBoundary extra="x">'),
    ]:
        assert not accepted({**update, "xml": altered.replace(src, dst)}, [event])
    assert not accepted(
        {**update, "proof": {**proof, "taskFileSecurity": "different ACL"}}, [event]
    )
    assert not accepted({**update, "proof": {**proof, "verified": False}}, [event])
    assert not accepted({**update, "path": path.lower()}, [event])
    if path != probe.PRINT:
        assert not accepted(update, [{**event, "subject_sha256": probe.text_digest("wrong SID")}])
        assert not accepted(
            {**update, "xml": altered.replace(new_time, new_time.replace("12:10:10", "12:10:01"))},
            [event],
        )
    if path == probe.SPP:
        utc_base = new_time.removesuffix("+00:00")
        assert accepted(update, [{**event, "new_start_boundary_sha256": probe.text_digest(utc_base + "Z")}])
        for bad in (utc_base, utc_base + "+01:00", utc_base.replace("12:10:10", "12:10:11") + "Z"):
            assert not accepted(update, [{**event, "new_start_boundary_sha256": probe.text_digest(bad)}])
        assert not accepted(update, [{**event, "window_seconds": 1}])
        earlier = old_time.replace("12:10:03", "12:10:01")
        earlier_row = {**original, "xml": xml.replace(old_time, earlier)}
        audited_earlier = {**event, "new_start_boundary_sha256": probe.text_digest(earlier)}
        assert accepted(earlier_row, [audited_earlier])
        assert not accepted(earlier_row, [event])
        assert not accepted(earlier_row, [{**audited_earlier, "window_seconds": 1}])
        assert not accepted(earlier_row, [{**audited_earlier, "new_start_boundary_sha256": probe.text_digest(old_time)}])
        three_seconds = old_time.replace("12:10:03", "12:10:00")
        assert accepted(
            {**original, "xml": xml.replace(old_time, three_seconds)},
            [{**audited_earlier, "new_start_boundary_sha256": probe.text_digest(three_seconds)}],
        )
        too_early = old_time.replace("12:10:03", "12:09:40")
        assert not accepted(
            {**original, "xml": xml.replace(old_time, too_early)},
            [{**audited_earlier, "new_start_boundary_sha256": probe.text_digest(too_early)}],
        )
        another_day = old_time.replace("2030-01-01", "2029-12-31")
        assert not accepted(
            {**original, "xml": xml.replace(old_time, another_day)},
            [{**audited_earlier, "new_start_boundary_sha256": probe.text_digest(another_day), "window_seconds": 90000}],
        )
        assert not accepted(update, [{key: value for key, value in event.items() if key != "new_start_boundary_sha256"}])
    if path == probe.PUSH:
        assert not accepted(
            update, [{**event, "event_local_second_sha256": probe.text_digest(old_time)}]
        )
    if path == probe.PRINT:
        assert not accepted({**update, "enabled": True}, [event])
