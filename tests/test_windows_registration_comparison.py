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
