"""Read-only PLC preview through the real project center in an isolated Qt process."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.production_guards
@pytest.mark.parametrize("case", ["mismatch", "gap", "missing", "unknown", "unbound", "verified"])
@pytest.mark.parametrize("font", ["default", "wide"])
def test_plc_creation_guidance(tmp_path: Path, case: str, font: str) -> None:
    import auto_pm

    profile = tmp_path / "profile"
    profile.mkdir()
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software")
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        env[key] = str(profile)
    child = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", __file__, str(tmp_path),
         str(Path(auto_pm.__file__).resolve().parents[1]), case, font],
        env=env, capture_output=True, encoding="utf-8", timeout=45,
    )
    assert child.returncode == 0, child.stdout + child.stderr
    if case != "verified":
        assert json.loads(child.stdout)["case"] == case
        print(child.stdout, end="")


def _exercise(base: Path, case: str, font: str) -> None:
    from PySide6.QtCore import QTimer
    from PySide6.QtGui import QFont
    from PySide6.QtWidgets import (
        QApplication,
        QComboBox,
        QDialog,
        QLabel,
        QLineEdit,
        QPlainTextEdit,
        QPushButton,
    )

    from auto_pm.domain.spec.core.vault import bind_spec_vault
    from auto_pm.ui.personal_cockpit import PersonalCockpit

    assert Path.home().resolve() == base / "profile"
    destination = base / "Synthetic testing" / "Project directory"
    destination.mkdir(parents=True)
    vault = base / "SyntheticVault"
    key = "PLC-SYNTH" if case != "missing" else "PLC-SYNTH-LINE-INTEGRATION-LONG-IDENTIFIER-101"
    if case != "unbound":
        vault.mkdir()
        item = {"domain": "plc", "lifecycle": "draft" if case == "gap" else "stable",
                "version": {"mismatch": "2.0", "unknown": "pending"}.get(case, "1.0"),
                "canonical_path": "absent.md" if case == "missing" else "source.md"}
        (vault / "spec_registry.json").write_text(
            json.dumps({"specs": {key: item}}), encoding="utf-8",
        )
        (vault / "source.md").write_text(
            "---\nspec_id: PLC-SYNTH\nversion: '1.0'\n---\nSynthetic body\n", encoding="utf-8",
        )
        bind_spec_vault(vault)

    def snapshot() -> dict[Path, bytes | None]:
        return {p: p.read_bytes() if p.is_file() else None for p in base.rglob("*")}

    app = QApplication([])
    session = PersonalCockpit(base / "no-example", lambda: None)
    failures: list[Exception] = []
    visited: list[str] = []
    before = snapshot()

    def read_source() -> None:
        reader = app.activeModalWidget()
        assert isinstance(reader, QDialog)
        try:
            body = reader.findChild(QPlainTextEdit)
            assert body is not None and body.isReadOnly()
            text = body.toPlainText()
            assert "spec vault show" in text and "规范登记和适用原文" in text
            assert "绑定后仍须核验" in text and "重新核验" in text
            assert not any(s in text for s in (str(base), vault.name, "source.md", "absent.md", "Synthetic body", "pending"))
            if case == "missing":
                assert "原文缺失" in text and key in text
            if case == "mismatch":
                assert "版本不符" in text and "PLC-SYNTH（登记 2.0）" in text and "1.0" not in text
            visited.append("source")
        except Exception as error:
            failures.append(error)
        finally:
            reader.reject()

    def inspect_form() -> None:
        form = app.activeModalWidget()
        assert isinstance(form, QDialog)
        try:
            form.resize(480, 212)
            fields = {field.accessibleName(): field for field in form.findChildren(QLineEdit)}
            fields["工程名称"].setText("Synthetic")
            fields["存放目录"].setText(str(destination))
            stack = form.findChild(QComboBox, "newProjectType")
            message = form.findChild(QLabel, "newProjectMessage")
            assert stack is not None and message is not None
            if font == "wide":
                # Exercise the Windows overflow even on hosts with narrower glyphs.
                sample = "PLC 新建要求已核验的规范（plc-starter） · 未绑定规范库，适用项未核验"
                wide = message.font()
                advance = message.fontMetrics().horizontalAdvance(sample)
                wide.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, max(0, 520 - advance) / len(sample))
                message.setFont(wide)
                assert message.fontMetrics().horizontalAdvance(sample) > 458
            stack.setCurrentIndex(stack.findData("plc"))
            app.processEvents()
            buttons = {b.text(): b for b in form.findChildren(QPushButton)}
            create = buttons["创建并打开"]
            source, recheck = buttons["查看规范来源…"], buttons["重新核验"]
            text = message.text()
            assert "plc-starter" in text and create.isEnabled() == (case == "verified")
            if case == "verified":
                assert "PLC-SYNTH 1.0" in text and not source.isVisible() and not recheck.isVisible()
            else:
                reason = {"mismatch": "版本不符", "unknown": "版本未知", "missing": "原文缺失",
                          "gap": "缺少生效的 PLC 适用项", "unbound": "未绑定规范库"}[case]
                assert reason in text and "适用项未核验" in text and "本地绑定和适用项后重新核验" in text
                assert ("外部库已绑定" in text) == (case != "unbound")
                assert ("版本不符" in text) == ("PLC-SYNTH（登记 2.0）" in text) == (case == "mismatch")
                assert "1.0" not in text and "pending" not in text and str(base) not in text
                widths = [message.fontMetrics().horizontalAdvance(line) for line in text.splitlines()]
                assert form.width() == 480
                assert max(widths) <= message.contentsRect().width(), (widths, message.contentsRect().width())
                scope = form.findChild(QLabel, "newProjectNumberingRoot")
                assert scope is not None and scope.height() >= scope.heightForWidth(scope.width())
                assert message.height() >= message.heightForWidth(message.width())
                for widget in (scope, message, source, recheck, create, buttons["取消"]):
                    assert widget.isVisible() and widget.visibleRegion().boundingRect() == widget.rect()
                    if widget is not message:
                        assert not widget.geometry().intersects(message.geometry())
                print(json.dumps({"case": case, "font": font, "window": form.size().toTuple(), "message": text,
                                  "label": message.geometry().getRect(), "line_px": widths,
                                  "required_height": message.heightForWidth(message.width())}, ensure_ascii=False))
                QTimer.singleShot(0, read_source)
                source.click()
                recheck.click()
                assert not create.isEnabled() and message.text() == text and snapshot() == before
            stack.setCurrentIndex(stack.findData("python"))
            app.processEvents()
            assert create.isEnabled() and "python-starter" in message.text()
            assert "PLC" not in message.text() + message.toolTip() and not source.accessibleDescription()
            assert message.minimumHeight() == 0
            assert not source.isVisible() and not recheck.isVisible()
            assert fields["存放目录"].text() == str(destination)
            buttons["取消"].click()
            assert not form.isVisible()
            visited.append("cancel")
        except Exception as error:
            failures.append(error)
        finally:
            form.reject()

    def center() -> None:
        lobby = app.activeModalWidget()
        assert isinstance(lobby, QDialog)
        try:
            new_project = lobby.findChild(QPushButton, "createTypedProject")
            assert new_project is not None and new_project.isEnabled()
            QTimer.singleShot(0, inspect_form)
            new_project.click()
        except Exception as error:
            failures.append(error)
        finally:
            lobby.reject()

    QTimer.singleShot(0, center)
    assert not session.choose_folder()
    if failures:
        raise failures[0]
    assert visited == (["cancel"] if case == "verified" else ["source", "cancel"])
    assert snapshot() == before and session.workspace is None


if __name__ == "__main__":
    sys.path.insert(0, sys.argv[2])
    _exercise(Path(sys.argv[1]).resolve(), sys.argv[3], sys.argv[4])
