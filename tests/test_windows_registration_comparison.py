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
