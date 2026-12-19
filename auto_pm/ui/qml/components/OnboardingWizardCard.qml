// Read-only main-window onboarding summary and report dialog aligned with CLI `agent onboard`.
import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../theme"

Rectangle {
    id: root
    objectName: "onboardingWizardCard"

    property string projectId: ""
    property var summary: null
    property var reportPayload: ({})

    readonly property bool hasProject: root.projectId !== ""
    readonly property bool hasSummary: root.summary !== null && root.summary !== undefined
    readonly property bool isVerified: hasSummary && root.summary.ok === true
    readonly property var blockedItems: hasSummary && root.summary.blocked_items ? root.summary.blocked_items : []
    readonly property var warningItems: hasSummary && root.summary.warning_items ? root.summary.warning_items : []
    readonly property bool hasBlocked: blockedItems.length > 0 || (hasSummary && !isVerified)

    visible: root.hasProject
    Layout.fillWidth: true
    color: Theme.surface
    radius: Theme.radiusMd
    border.color: hasBlocked ? Theme.error : (warningItems.length > 0 ? Theme.warning : Theme.secondary)
    border.width: 1
    implicitHeight: visible ? cardBody.implicitHeight + Theme.spacingMd * 2 : 0

    function reload(targetProjectId) {
        var pid = (typeof targetProjectId === "string") ? targetProjectId : root.projectId
        if (!pid) {
            summary = null
            return
        }
        if (typeof pmCockpitBridge === "undefined")
            return
        summary = pmCockpitBridge.readOnboardingSummary(pid)
    }

    function clearReport() {
        reportPayload = {}
    }

    function openReport() {
        if (!root.projectId || typeof pmCockpitBridge === "undefined")
            return
        reportPayload = pmCockpitBridge.readOnboardingReport(root.projectId)
        reportDialog.open()
    }

    onProjectIdChanged: {
        if (reportDialog.visible) {
            clearReport()
            reportDialog.close()
        }
        if (!projectId)
            summary = null
    }

    function toneColor(tone) {
        if (tone === "pass")
            return Theme.success
        if (tone === "blocked")
            return Theme.error
        if (tone === "warn")
            return Theme.warning
        return Theme.textMuted
    }

    component StatusChip: Rectangle {
        id: chip
        property string labelText: ""
        property string tone: "unchecked"
        color: Theme.backgroundTertiary
        radius: Theme.radiusSm
        border.color: root.toneColor(chip.tone)
        border.width: 1
        implicitHeight: chipRow.implicitHeight + 10
        implicitWidth: cardBody.width > 0 ? Math.min(chipRow.implicitWidth + 16, cardBody.width) : chipRow.implicitWidth + 16

        RowLayout {
            id: chipRow
            anchors.centerIn: parent
            spacing: 6
            Rectangle {
                width: 7
                height: 7
                radius: 4
                color: root.toneColor(chip.tone)
            }
            Text {
                text: chip.labelText
                color: Theme.textPrimary
                font.pixelSize: Theme.fontSizeSm
                textFormat: Text.PlainText
                elide: Text.ElideRight
                maximumLineCount: 1
                Layout.maximumWidth: cardBody.width > 60 ? cardBody.width - 36 : 420
            }
        }
    }

    component WizardButton: Button {
        id: wbtn
        property bool accent: false
        implicitHeight: 30
        leftPadding: 12
        rightPadding: 12
        contentItem: Text {
            text: wbtn.text
            font.pixelSize: Theme.fontSizeSm
            font.bold: wbtn.accent
            color: !wbtn.enabled ? Theme.textMuted : (wbtn.accent ? "#082f49" : Theme.textPrimary)
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
        }
        background: Rectangle {
            radius: Theme.radiusSm
            color: !wbtn.enabled
                   ? Theme.backgroundTertiary
                   : (wbtn.accent
                      ? (wbtn.hovered ? "#7dd3fc" : "#38bdf8")
                      : (wbtn.hovered ? "#2b4160" : "#1e293b"))
            border.color: wbtn.accent ? "#38bdf8" : "#334155"
            border.width: 1
        }
    }

    ColumnLayout {
        id: cardBody
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.top: parent.top
        anchors.margins: Theme.spacingMd
        spacing: Theme.spacingSm

        RowLayout {
            Layout.fillWidth: true
            spacing: Theme.spacingSm

            Text {
                text: "入门向导 · 只读体检"
                color: "#77dfce"
                font.pixelSize: Theme.fontSizeMd
                font.bold: true
                textFormat: Text.PlainText
            }
            Text {
                objectName: "onboardingIdentityLine"
                Layout.fillWidth: true
                color: Theme.textSecondary
                font.pixelSize: Theme.fontSizeSm
                textFormat: Text.PlainText
                elide: Text.ElideMiddle
                maximumLineCount: 1
                text: root.hasSummary && root.summary.identity_line
                      ? root.summary.identity_line
                      : (root.projectId ? "工程 " + root.projectId : "")
            }
            WizardButton {
                objectName: "refreshOnboardingWizard"
                text: "刷新体检"
                Accessible.name: text
                enabled: root.hasProject
                onClicked: root.reload(root.projectId)
            }
            WizardButton {
                objectName: "openMainOnboardReport"
                text: "查看只读体检报告"
                Accessible.name: text
                accent: true
                enabled: root.hasProject
                onClicked: root.openReport()
            }
        }

        Text {
            objectName: "onboardingHandoffHeadline"
            Layout.fillWidth: true
            color: Theme.textPrimary
            font.pixelSize: Theme.fontSizeMd
            font.bold: true
            wrapMode: Text.WordWrap
            textFormat: Text.PlainText
            text: root.hasSummary
                  ? (root.summary.handoff_summary
                     + (root.summary.open_counts_text
                        && root.summary.handoff_summary.indexOf(root.summary.open_counts_text) < 0
                        ? "  ·  " + root.summary.open_counts_text : ""))
                  : "正在读取本工程只读体检状态…"
        }

        Text {
            objectName: "onboardingNextStep"
            Layout.fillWidth: true
            color: root.hasBlocked ? Theme.warning : Theme.secondary
            font.pixelSize: Theme.fontSizeSm
            wrapMode: Text.WordWrap
            textFormat: Text.PlainText
            text: root.hasSummary ? ("下一步：" + root.summary.next_step) : ""
            visible: text !== ""
        }

        Flow {
            Layout.fillWidth: true
            spacing: Theme.spacingSm
            visible: root.hasSummary

            StatusChip {
                objectName: "onboardingGitStatus"
                labelText: "Git：" + (root.hasSummary ? (root.summary.git_status || "未核验") : "")
                tone: root.hasSummary ? (root.summary.git_tone || "unchecked") : "unchecked"
            }
            StatusChip {
                objectName: "onboardingSpecStatus"
                labelText: "规范：" + (root.hasSummary ? (root.summary.spec_status || "未核验") : "")
                tone: root.hasSummary ? (root.summary.spec_tone || "unchecked") : "unchecked"
            }
            StatusChip {
                objectName: "onboardingApprovalStatus"
                labelText: "审批：" + (root.hasSummary ? (root.summary.approval_status || "未核验") : "")
                tone: root.hasSummary ? (root.summary.approval_tone || "unchecked") : "unchecked"
            }
        }

        Text {
            objectName: "onboardingBlockedText"
            Layout.fillWidth: true
            visible: root.blockedItems.length > 0
            color: Theme.error
            font.pixelSize: Theme.fontSizeSm
            wrapMode: Text.WordWrap
            textFormat: Text.PlainText
            text: root.blockedItems.map(function(line) { return "阻断 · " + line }).join("\n")
        }

        Text {
            objectName: "onboardingWarningText"
            Layout.fillWidth: true
            visible: root.warningItems.length > 0
            color: Theme.warning
            font.pixelSize: Theme.fontSizeSm
            wrapMode: Text.WordWrap
            textFormat: Text.PlainText
            text: root.warningItems.map(function(line) { return "提醒 · " + line }).join("\n")
        }

        Text {
            objectName: "onboardingBoundaryNote"
            Layout.fillWidth: true
            color: Theme.textMuted
            font.pixelSize: Theme.fontSizeSm
            wrapMode: Text.WordWrap
            textFormat: Text.PlainText
            text: root.hasSummary && root.summary.read_boundary_note
                  ? root.summary.read_boundary_note
                  : "只读体检 · 不改工程文件、不建 Git、不要求连 GitHub、不授权 Agent 开工"
        }
    }

    Dialog {
        id: reportDialog
        objectName: "mainOnboardReportDialog"
        parent: Overlay.overlay
        anchors.centerIn: parent
        width: Math.min(920, parent ? parent.width - 48 : 820)
        height: Math.min(680, parent ? parent.height - 48 : 560)
        modal: true
        closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
        padding: Theme.spacingLg
        background: Rectangle {
            color: Theme.background
            radius: Theme.radiusLg
            border.color: Theme.border
        }

        onClosed: root.clearReport()

        contentItem: ColumnLayout {
            spacing: Theme.spacingSm

            RowLayout {
                Layout.fillWidth: true
                spacing: Theme.spacingSm
                Text {
                    objectName: "mainOnboardReportTitle"
                    Layout.fillWidth: true
                    text: root.reportPayload.title || "只读体检报告"
                    color: Theme.textPrimary
                    font.pixelSize: Theme.fontSizeLg
                    font.bold: true
                    textFormat: Text.PlainText
                    elide: Text.ElideMiddle
                }
                WizardButton {
                    objectName: "mainOnboardReportReload"
                    text: "重新核对"
                    Accessible.name: text
                    onClicked: {
                        root.reload(root.projectId)
                        root.reportPayload = pmCockpitBridge.readOnboardingReport(root.projectId)
                    }
                }
                WizardButton {
                    objectName: "mainOnboardReportClose"
                    text: "关闭"
                    Accessible.name: text
                    onClicked: reportDialog.close()
                }
            }

            Rectangle {
                Layout.fillWidth: true
                color: "#2b2822"
                border.color: "#514330"
                border.width: 1
                radius: Theme.radiusSm
                implicitHeight: reportNoticeLabel.implicitHeight + Theme.spacingSm * 2

                Text {
                    id: reportNoticeLabel
                    objectName: "mainOnboardReportNotice"
                    anchors.fill: parent
                    anchors.margins: Theme.spacingSm
                    text: root.reportPayload.notice || "查看报告不授权 Agent 开工。"
                    color: "#f5d499"
                    font.pixelSize: Theme.fontSizeSm
                    wrapMode: Text.WordWrap
                    textFormat: Text.PlainText
                }
            }

            ScrollView {
                Layout.fillWidth: true
                Layout.fillHeight: true
                clip: true
                contentWidth: availableWidth
                ScrollBar.horizontal.policy: ScrollBar.AsNeeded
                ScrollBar.vertical.policy: ScrollBar.AsNeeded

                TextArea {
                    objectName: "mainOnboardReportText"
                    Accessible.name: "驾驶舱入门体检报告"
                    readOnly: true
                    selectByMouse: true
                    wrapMode: TextEdit.Wrap
                    textFormat: TextEdit.PlainText
                    color: Theme.textPrimary
                    selectionColor: "#165d5b"
                    selectedTextColor: Theme.textPrimary
                    font.pixelSize: Theme.fontSizeSm
                    padding: Theme.spacingMd
                    text: root.reportPayload.markdown || ""
                    background: Rectangle {
                        color: Theme.surface
                        radius: Theme.radiusMd
                        border.color: Theme.border
                    }
                }
            }
        }
    }
}
