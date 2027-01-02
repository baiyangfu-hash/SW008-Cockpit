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
    property bool stackConfirmBusy: false
    property string stackConfirmFeedback: ""
    property bool stackConfirmError: false

    readonly property bool hasProject: root.projectId !== ""
    readonly property bool hasSummary: root.summary !== null && root.summary !== undefined
    readonly property bool isVerified: hasSummary && root.summary.ok === true
    readonly property bool canConfirmPersonalStack: (
        hasSummary
        && isVerified
        && root.summary.source === "personal-workspace"
        && root.summary.is_personal_root === true
        && root.summary.stack === "unknown"
        && !(root.summary.business_type)
    )
    readonly property var blockedItems: hasSummary && root.summary.blocked_items ? root.summary.blocked_items : []
    readonly property var warningItems: hasSummary && root.summary.warning_items ? root.summary.warning_items : []
    readonly property string warningSummary: hasSummary && root.summary.warning_summary ? root.summary.warning_summary : ""
    readonly property bool hasBlocked: blockedItems.length > 0 || (hasSummary && !isVerified)

    visible: root.hasProject
    Layout.fillWidth: true
    color: Theme.surface
    radius: Theme.radiusMd
    border.color: hasBlocked ? Theme.error : (warningItems.length > 0 ? Theme.warning : Theme.secondary)
    border.width: 1
    implicitHeight: visible ? cardBody.implicitHeight + 20 : 0

    function reload(targetProjectId) {
        var pid = (typeof targetProjectId === "string") ? targetProjectId : root.projectId
        if (!pid) {
            summary = null
            return
        }
        if (typeof pmCockpitBridge === "undefined")
            return
        pmCockpitBridge.requestOnboardingSummary(pid)
    }

    function confirmPersonalStack(stackName) {
        if (!root.projectId || typeof pmCockpitBridge === "undefined" || root.stackConfirmBusy)
            return
        if (!root.canConfirmPersonalStack)
            return
        stackConfirmBusy = true
        stackConfirmError = false
        stackConfirmFeedback = ""
        var outcome = pmCockpitBridge.confirmPersonalStack(root.projectId, stackName)
        stackConfirmBusy = false
        if (outcome && outcome.success) {
            stackConfirmError = false
            stackConfirmFeedback = outcome.message || ("已确认当前个人工程技术栈为 " + stackName)
            root.reload(root.projectId)
        } else {
            stackConfirmError = true
            stackConfirmFeedback = (outcome && outcome.message) ? outcome.message : "技术栈确认失败。"
        }
    }

    function clearReport() {
        reportPayload = {}
    }

    function openReport() {
        if (!root.projectId || typeof pmCockpitBridge === "undefined")
            return
        reportPayload = {
            title: "只读体检报告",
            notice: "正在只读核验当前工程，不改文件、不授权 Agent 开工…",
            markdown: "正在读取只读体检报告…"
        }
        reportDialog.open()
        pmCockpitBridge.requestOnboardingReport(root.projectId)
    }

    Connections {
        target: typeof pmCockpitBridge !== "undefined" ? pmCockpitBridge : null
        function onOnboardingSummaryFinished(pid, payload) {
            if (pid === root.projectId)
                root.summary = payload
        }
        function onOnboardingReportFinished(pid, payload) {
            if (pid === root.projectId)
                root.reportPayload = payload
        }
    }

    onProjectIdChanged: {
        summary = null
        stackConfirmBusy = false
        stackConfirmFeedback = ""
        stackConfirmError = false
        if (reportDialog.visible) {
            clearReport()
            reportDialog.close()
        }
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
        implicitHeight: chipRow.implicitHeight + 6
        implicitWidth: cardBody.width > 0 ? Math.min(chipRow.implicitWidth + 14, cardBody.width) : chipRow.implicitWidth + 14

        RowLayout {
            id: chipRow
            anchors.centerIn: parent
            spacing: 5
            Rectangle {
                width: 6
                height: 6
                radius: 3
                color: root.toneColor(chip.tone)
            }
            Text {
                text: chip.labelText
                color: Theme.textPrimary
                font.pixelSize: Theme.fontSizeSm
                textFormat: Text.PlainText
                elide: Text.ElideRight
                maximumLineCount: 1
                Layout.maximumWidth: cardBody.width > 60 ? cardBody.width - 32 : 420
            }
        }
    }

    component WizardButton: Button {
        id: wbtn
        property bool accent: false
        implicitHeight: 28
        leftPadding: 10
        rightPadding: 10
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
        anchors.leftMargin: 12
        anchors.rightMargin: 12
        anchors.topMargin: 10
        spacing: 5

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

        RowLayout {
            Layout.fillWidth: true
            spacing: Theme.spacingSm
            Text {
                objectName: "onboardingHandoffHeadline"
                color: Theme.textPrimary
                font.pixelSize: Theme.fontSizeMd
                font.bold: true
                textFormat: Text.PlainText
                elide: Text.ElideRight
                maximumLineCount: 1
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
                textFormat: Text.PlainText
                elide: Text.ElideRight
                maximumLineCount: 1
                text: root.hasSummary ? ("下一步：" + root.summary.next_step) : ""
                visible: text !== ""
            }
        }

        Flow {
            Layout.fillWidth: true
            spacing: 6
            visible: root.hasSummary

            StatusChip {
                objectName: "onboardingStackStatus"
                labelText: "技术栈：" + (root.hasSummary ? (root.summary.stack || "unknown") : "")
                tone: root.hasSummary
                      ? ((root.summary.stack && root.summary.stack !== "unknown") || root.summary.business_type ? "pass" : "warn")
                      : "unchecked"
            }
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

        Rectangle {
            objectName: "personalStackConfirmBox"
            Layout.fillWidth: true
            visible: root.canConfirmPersonalStack || !!root.stackConfirmFeedback
            color: root.stackConfirmError ? "#2c1518" : (root.canConfirmPersonalStack ? "#2b2822" : "#0f2922")
            border.color: root.stackConfirmError ? Theme.error : (root.canConfirmPersonalStack ? "#514330" : Theme.success)
            border.width: 1
            radius: Theme.radiusSm
            implicitHeight: visible ? stackConfirmBody.implicitHeight + 12 : 0

            ColumnLayout {
                id: stackConfirmBody
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                anchors.leftMargin: 8
                anchors.rightMargin: 8
                anchors.topMargin: 6
                spacing: 6

                RowLayout {
                    Layout.fillWidth: true
                    spacing: Theme.spacingSm
                    visible: root.canConfirmPersonalStack

                    Text {
                        objectName: "personalStackConfirmPrompt"
                        Layout.fillWidth: true
                        color: "#f5d499"
                        font.pixelSize: Theme.fontSizeSm
                        wrapMode: Text.WordWrap
                        textFormat: Text.PlainText
                        text: "尚未确认技术栈（当前为 unknown，暂不能领单）。请显式确认（仅写入个人工作区，不改原工程文件）："
                    }
                    WizardButton {
                        objectName: "confirmPersonalStackPythonButton"
                        text: "确认为 Python"
                        Accessible.name: text
                        enabled: root.canConfirmPersonalStack && !root.stackConfirmBusy
                        onClicked: root.confirmPersonalStack("python")
                    }
                    WizardButton {
                        objectName: "confirmPersonalStackPlcButton"
                        text: "确认为 PLC"
                        Accessible.name: text
                        enabled: root.canConfirmPersonalStack && !root.stackConfirmBusy
                        onClicked: root.confirmPersonalStack("plc")
                    }
                }

                Text {
                    objectName: "personalStackConfirmFeedback"
                    Layout.fillWidth: true
                    visible: !!root.stackConfirmFeedback
                    color: root.stackConfirmError ? Theme.error : Theme.textPrimary
                    font.pixelSize: Theme.fontSizeSm
                    wrapMode: Text.WordWrap
                    textFormat: Text.PlainText
                    text: root.stackConfirmFeedback
                }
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
            elide: Text.ElideRight
            maximumLineCount: 1
            textFormat: Text.PlainText
            text: root.warningSummary || ("提醒 · " + root.warningItems.join("；"))
            ToolTip.visible: warnHover.hovered && root.warningItems.length > 0
            ToolTip.text: root.warningItems.join("\n")
            HoverHandler { id: warnHover }
        }

        Text {
            objectName: "onboardingBoundaryNote"
            Layout.fillWidth: true
            color: Theme.textMuted
            font.pixelSize: Theme.fontSizeSm
            elide: Text.ElideRight
            maximumLineCount: 1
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
                        pmCockpitBridge.requestOnboardingReport(root.projectId)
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
