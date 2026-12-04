// Default screen for a non-technical decision maker.
import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../components" as Components
import "../theme"

Item {
    id: root

    property var cards: []
    property var activities: []
    property var notices: []
    property var planningDraft: null
    property var startBusyByMission: ({})
    property var closeBusyByMission: ({})
    property var pendingCards: []
    property var planningWorkflow: []
    property var boards: []
    property var approveBusyByRequest: ({})
    property string statusMessage: ""
    // A failed action (start, approval, acceptance, closure) stays on screen until the user dismisses it;
    // statusMessage is cleared by every snapshot refresh and must never be the only place a failure is shown.
    property string actionAlert: ""
    readonly property string selectedProjectId: planningProject.currentValue || ""
    signal copyHandoffRequested(string projectId, string requestId)
    signal planningDraftRequested(string projectId, string objective, string acceptanceText, string kind)
    signal recheckRequested()
    signal draftInputChanged()
    signal evidenceRequested(string projectId)
    signal startConfirmed(string missionId)
    signal acceptanceConfirmed(string missionId, bool pinRequired)
    signal focusRequested(var choice)
    signal syncRetryRequested(string missionId)
    signal scopeApprovalConfirmed(string requestId, string planHash, bool pinRequired)
    signal actionAlertDismissed()

    function isStartBusy(missionId) {
        return missionId && startBusyByMission[missionId] === true
    }

    function setStartBusy(missionId, busy) {
        if (!missionId)
            return
        var next = Object.assign({}, startBusyByMission)
        if (busy)
            next[missionId] = true
        else
            delete next[missionId]
        startBusyByMission = next
    }

    function isCloseBusy(missionId) {
        return !!missionId && closeBusyByMission[missionId] === true
    }

    function setCloseBusy(missionId, busy) {
        if (!missionId)
            return
        var next = Object.assign({}, closeBusyByMission)
        if (busy)
            next[missionId] = true
        else
            delete next[missionId]
        closeBusyByMission = next
    }

    function requestSyncRetry(missionId) {
        if (!missionId || isCloseBusy(missionId))
            return
        setCloseBusy(missionId, true)
        syncRetryRequested(missionId)
    }

    function isApproveBusy(requestId) {
        return !!requestId && approveBusyByRequest[requestId] === true
    }

    function setApproveBusy(requestId, busy) {
        if (!requestId)
            return
        var next = Object.assign({}, approveBusyByRequest)
        if (busy)
            next[requestId] = true
        else
            delete next[requestId]
        approveBusyByRequest = next
    }

    function requestScopeApproval(requestId, planHash, pinRequired) {
        if (!requestId || !planHash || isApproveBusy(requestId))
            return
        scopeApprovalConfirmed(requestId, planHash, pinRequired)
    }

    // An approved card leaves the pending list with the next snapshot; until then it stays busy so that
    // it cannot be clicked a second time. Forget the busy flag of every card that is no longer listed.
    onPendingCardsChanged: {
        var listed = {}
        for (var i = 0; i < pendingCards.length; i++)
            listed[pendingCards[i].request_id] = true
        var next = {}
        var changed = false
        for (var key in approveBusyByRequest) {
            if (listed[key] === true)
                next[key] = true
            else
                changed = true
        }
        if (changed)
            approveBusyByRequest = next
    }

    function requestStart(missionId) {
        if (!missionId || isStartBusy(missionId))
            return
        setStartBusy(missionId, true)
        startConfirmed(missionId)
    }

    Flickable {
        anchors.fill: parent
        anchors.margins: Theme.spacingLg
        contentWidth: width
        contentHeight: content.implicitHeight
        clip: true

        ColumnLayout {
            id: content
            width: parent.width
            spacing: Theme.spacingMd

            Text {
                text: "我的驾驶舱"
                color: Theme.textPrimary
                font.pixelSize: Theme.fontSizeXl
                font.bold: true
                Layout.fillWidth: true
            }
            Text {
                text: "你只需要确认开始与最终验收；其余执行、分流和证据整理由 PM 驾驶舱处理。"
                color: Theme.textSecondary
                font.pixelSize: Theme.fontSizeSm
                wrapMode: Text.WordWrap
                Layout.fillWidth: true
            }

            GroupBox {
                title: "提出新目标"
                Layout.fillWidth: true

                ColumnLayout {
                    spacing: Theme.spacingSm

                    ComboBox {
                        id: planningProject
                        objectName: "planningProject"
                        Layout.fillWidth: true
                        model: root.cards
                        textRole: "project_name"
                        valueRole: "project_id"
                        onActivated: root.draftInputChanged()
                    }
                    ComboBox {
                        id: planningKind
                        objectName: "planningKind"
                        Layout.fillWidth: true
                        displayText: currentIndex >= 0 ? currentText : "请先选择这件事的类型"
                        currentIndex: -1
                        model: [
                            { "label": "迭代：新功能或改进", "value": "iteration" },
                            { "label": "缺陷：修一个错", "value": "bug" },
                            { "label": "紧急：现场急活", "value": "urgent" },
                            { "label": "技术债：还一笔旧账", "value": "debt" }
                        ]
                        textRole: "label"
                        valueRole: "value"
                        onActivated: root.draftInputChanged()
                    }
                    TextField {
                        id: planningObjective
                        objectName: "planningObjective"
                        Layout.fillWidth: true
                        placeholderText: "要达成什么目标？"
                        onTextEdited: root.draftInputChanged()
                    }
                    TextArea {
                        id: planningAcceptance
                        objectName: "planningAcceptance"
                        Layout.fillWidth: true
                        Layout.preferredHeight: 96
                        placeholderText: "明确验收条件；每行一条"
                        wrapMode: TextEdit.Wrap
                        onTextChanged: root.draftInputChanged()
                    }
                    Button {
                        objectName: "savePlanningDraft"
                        text: "保存规划草稿"
                        enabled: planningProject.currentIndex >= 0 && planningKind.currentIndex >= 0
                        onClicked: root.planningDraftRequested(
                            planningProject.currentValue || "",
                            planningObjective.text,
                            planningAcceptance.text,
                            planningKind.currentValue || ""
                        )
                    }
                    ColumnLayout {
                        visible: root.planningDraft !== null
                        Layout.fillWidth: true
                        Text {
                            text: root.planningDraft
                                  ? "项目：" + root.planningDraft.project_id : ""
                            color: Theme.textPrimary
                        }
                        Text {
                            text: root.planningDraft
                                  ? "目标：" + root.planningDraft.objective : ""
                            color: Theme.textPrimary
                            wrapMode: Text.WordWrap
                            Layout.fillWidth: true
                        }
                        Text {
                            text: root.planningDraft
                                  ? "验收：" + root.planningDraft.acceptance_criteria.join("；") : ""
                            color: Theme.textPrimary
                            wrapMode: Text.WordWrap
                            Layout.fillWidth: true
                        }
                        Text {
                            text: root.planningDraft
                                  ? "PRE_AUTH · " + root.planningDraft.scope_status : ""
                            color: Theme.textSecondary
                        }
                    }
                }
            }

            Rectangle {
                visible: root.statusMessage !== ""
                color: Theme.backgroundTertiary
                radius: Theme.radiusSm
                Layout.fillWidth: true
                implicitHeight: message.implicitHeight + Theme.spacingSm * 2
                Text {
                    id: message
                    anchors.fill: parent
                    anchors.margins: Theme.spacingSm
                    text: root.statusMessage
                    color: Theme.textPrimary
                    font.pixelSize: Theme.fontSizeSm
                    wrapMode: Text.WordWrap
                }
            }

            Repeater {
                model: root.planningWorkflow.filter(function(item) { return item.revision === 0 })
                delegate: ColumnLayout {
                    required property var modelData
                    Layout.fillWidth: true
                    Text {
                        objectName: "savedPlanningDraftRow"
                        Layout.fillWidth: true
                        color: Theme.textPrimary
                        font.pixelSize: Theme.fontSizeSm
                        wrapMode: Text.WordWrap
                        textFormat: Text.PlainText
                        text: modelData.project_id + " · " + modelData.objective + "\n"
                              + (modelData.next_action === "LOCAL_DRAFT_ONLY" ? "本地草稿 · " : "待 Agent 编制范围 · ")
                              + modelData.request_id
                    }
                    Button {
                        objectName: "copyPlanningHandoff"
                        visible: modelData.next_action === "PREPARE_SCOPE"
                        text: "复制给 Agent"
                        onClicked: root.copyHandoffRequested(modelData.project_id, modelData.request_id)
                    }
                }
            }

            Repeater {
                model: root.pendingCards
                delegate: Components.PendingScopeCard {
                    Layout.fillWidth: true
                    card: modelData
                    busy: root.isApproveBusy(modelData.request_id)
                    onRecheckRequested: root.recheckRequested()
                    onApproveRequested: root.requestScopeApproval(modelData.request_id, modelData.plan_hash, modelData.approval_pin_required === true)
                }
            }

            Repeater {
                model: root.boards
                delegate: Components.MissionBoard {
                    Layout.fillWidth: true
                    board: modelData
                    onFocusRequested: function(choice) { root.focusRequested(choice) }
                }
            }

            Components.ActivityTimeline {
                Layout.fillWidth: true
                activities: root.activities
            }

            Repeater {
                model: root.cards
                delegate: ColumnLayout {
                    Layout.fillWidth: true
                    spacing: Theme.spacingXs
                    Components.PmConfirmationCard {
                        Layout.fillWidth: true
                        card: modelData
                        busy: root.isStartBusy(modelData.mission_id)
                        onStartConfirmed: root.requestStart(modelData.mission_id)
                        onRecheckRequested: root.recheckRequested()
                        onAcceptanceConfirmed: root.acceptanceConfirmed(modelData.mission_id, modelData.acceptance_pin_required === true)
                    }
                    Text {
                        visible: modelData.completion_state === "PENDING_SYNC"
                        text: modelData.completion_note || ""
                        color: Theme.warning
                        font.pixelSize: Theme.fontSizeSm
                        wrapMode: Text.WordWrap
                        Layout.fillWidth: true
                    }
                    Components.PrimaryButton {
                        objectName: "retrySyncButton"
                        visible: modelData.completion_state === "PENDING_SYNC"
                        enabled: !root.isCloseBusy(modelData.mission_id)
                        text: root.isCloseBusy(modelData.mission_id) ? "正在同步…" : "重试同步"
                        Layout.alignment: Qt.AlignRight
                        onClicked: root.requestSyncRetry(modelData.mission_id)
                    }
                    Text {
                        objectName: "completedLabel"
                        visible: modelData.completion_state === "COMPLETED"
                        text: "已完成并同步台账"
                        color: Theme.success
                        font.pixelSize: Theme.fontSizeSm
                        Layout.fillWidth: true
                    }
                    Components.PrimaryButton {
                        text: "查看证据"
                        type: "ghost"
                        Layout.alignment: Qt.AlignRight
                        onClicked: root.evidenceRequested(modelData.project_id)
                    }
                }
            }

            Repeater {
                model: root.notices
                delegate: Text {
                    text: "提示：" + modelData
                    color: Theme.warning
                    font.pixelSize: Theme.fontSizeSm
                    wrapMode: Text.WordWrap
                    Layout.fillWidth: true
                }
            }
        }
    }
    Rectangle {
        id: actionAlertBanner
        objectName: "actionAlertBanner"
        visible: root.actionAlert !== ""
        z: 5
        anchors.top: parent.top
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.margins: Theme.spacingSm
        color: Theme.backgroundTertiary
        border.color: Theme.error
        border.width: 2
        radius: Theme.radiusMd
        implicitHeight: alertRow.implicitHeight + Theme.spacingMd * 2
        height: implicitHeight
        RowLayout {
            id: alertRow
            anchors.fill: parent
            anchors.margins: Theme.spacingMd
            spacing: Theme.spacingMd
            Text {
                objectName: "actionAlertText"
                text: "⚠ " + root.actionAlert
                color: Theme.error
                font.pixelSize: Theme.fontSizeMd
                font.bold: true
                wrapMode: Text.WordWrap
                Layout.fillWidth: true
            }
            Components.PrimaryButton {
                objectName: "actionAlertDismiss"
                text: "知道了"
                type: "ghost"
                Layout.alignment: Qt.AlignVCenter
                onClicked: root.actionAlertDismissed()
            }
        }
    }
}
