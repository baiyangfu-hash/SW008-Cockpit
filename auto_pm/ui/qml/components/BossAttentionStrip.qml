// Prioritized top strip surfacing the single next decision waiting on the user.
import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../theme"

Rectangle {
    id: root
    objectName: "bossAttentionStrip"

    property var cards: []
    property var pendingCards: []
    property var dailyQueue: ({ notes: [], items: [] })
    property var boards: []
    property string selectedProjectId: ""
    property var approveBusyByRequest: ({})
    property var startBusyByMission: ({})

    signal acceptRequested(string missionId, bool pinRequired)
    signal approveScopeRequested(string requestId, string planHash, bool pinRequired)
    signal confirmTriageRequested(string projectId, string itemId, string ticketHash)
    signal focusRequested(var choice)

    function computeState() {
        var acceptList = []
        var scopeList = []
        var triageList = []
        var focusList = []
        var rawNoteList = (root.dailyQueue && root.dailyQueue.notes) ? root.dailyQueue.notes : []

        // Enumerate EVERY ACCEPTANCE_PENDING mission from snapshot.boards (same source of truth
        // as CLI `pm today`), so an active mission A never masks pending-acceptance mission B.
        var projectBoards = root.boards || []
        for (var b = 0; b < projectBoards.length; b++) {
            var board = projectBoards[b]
            if (!board)
                continue
            var waiting = board.waiting || []
            var prior = (board.active && board.active.length > 0) ? board.active[0] : null
            for (var w = 0; w < waiting.length; w++) {
                var mission = waiting[w]
                if (!mission)
                    continue
                if (mission.acceptance_pending === true && mission.mission_id) {
                    acceptList.push({
                        kind: "accept",
                        label: "待你验收",
                        buttonText: "确认验收",
                        projectId: board.project_id || "",
                        projectName: board.project_name || board.project_id || "项目",
                        title: mission.title || mission.mission_id,
                        detail: mission.note || mission.state_label || "",
                        missionId: mission.mission_id,
                        pinRequired: mission.acceptance_pin_required === true,
                        actionable: mission.can_accept === true,
                        blockedReason: mission.can_accept === true ? "" : (mission.note || mission.state_label || "暂不可验收")
                    })
                }
                if (mission.can_focus === true) {
                    focusList.push({
                        kind: "focus_mission",
                        label: "待选当前任务",
                        buttonText: "选为当前任务",
                        projectId: board.project_id || "",
                        projectName: board.project_name || board.project_id || "项目",
                        title: mission.title || mission.mission_id,
                        detail: mission.note || mission.state_label || "",
                        actionable: true,
                        blockedReason: "",
                        focusChoice: {
                            project: board.project_id,
                            target: mission.mission_id,
                            targetTitle: mission.title,
                            targetVersion: mission.version,
                            prior: prior ? prior.mission_id : "",
                            priorVersion: prior ? prior.version : 0,
                            priorTitle: prior ? prior.title : ""
                        }
                    })
                }
            }
        }

        var pending = root.pendingCards || []
        for (var j = 0; j < pending.length; j++) {
            var scope = pending[j]
            if (!scope || !scope.request_id)
                continue
            scopeList.push({
                kind: "approve_scope",
                label: "待你批范围",
                buttonText: "批准范围",
                projectId: scope.project_id || "",
                projectName: scope.project_name || scope.project_id || "项目",
                title: scope.objective || scope.request_id,
                detail: (scope.scope_paths || []).join("、"),
                requestId: scope.request_id,
                planHash: scope.plan_hash || "",
                pinRequired: scope.approval_pin_required === true,
                actionable: scope.can_approve === true,
                blockedReason: scope.can_approve === true ? "" : (scope.approve_blocked_reason || "暂不可批准")
            })
        }

        var inboxItems = (root.dailyQueue && root.dailyQueue.items) ? root.dailyQueue.items : []
        for (var k = 0; k < inboxItems.length; k++) {
            var item = inboxItems[k]
            if (!item || item.status !== "PROPOSED")
                continue
            triageList.push({
                kind: "confirm_triage",
                label: "待你确分诊",
                buttonText: "确认办理方式",
                projectId: item.project_id || root.selectedProjectId || "",
                projectName: item.project_id || root.selectedProjectId || "当前工程",
                title: item.original_words || item.title || item.item_id,
                detail: item.reason || "",
                itemId: item.item_id || "",
                ticketHash: item.ticket_hash || "",
                actionable: item.disposition !== "REJECT",
                blockedReason: item.disposition === "REJECT" ? "分诊建议退回，请在下方收件箱核对退回" : ""
            })
        }

        var rawList = []
        for (var r = 0; r < rawNoteList.length; r++) {
            var note = rawNoteList[r]
            if (!note)
                continue
            rawList.push({
                kind: "raw_note",
                label: "待整理原话",
                buttonText: "",
                projectId: note.project_id || root.selectedProjectId || "",
                projectName: note.project_id || root.selectedProjectId || "当前工程",
                title: note.title || note.original_words || note.note_id || "未整理原话",
                detail: "请在下方收件箱点「载入原需求」回填表单，补齐后点「继续提交分诊」",
                actionable: false,
                blockedReason: ""
            })
        }

        var combined = acceptList.concat(scopeList, triageList, rawList, focusList)
        var actionableItems = []
        var passiveItems = []
        for (var x = 0; x < combined.length; x++) {
            if (combined[x].actionable)
                actionableItems.push(combined[x])
            else
                passiveItems.push(combined[x])
        }
        var ordered = actionableItems.concat(passiveItems)
        return {
            acceptCount: acceptList.length,
            scopeCount: scopeList.length,
            triageCount: triageList.length,
            rawNoteCount: rawList.length,
            focusCount: focusList.length,
            total: ordered.length,
            primary: ordered.length > 0 ? ordered[0] : null
        }
    }

    readonly property var summary: computeState()
    readonly property int totalAttention: summary.total
    readonly property var primaryItem: summary.primary
    readonly property bool primaryBusy: {
        if (!primaryItem)
            return false
        if (primaryItem.kind === "approve_scope")
            return !!(root.approveBusyByRequest && root.approveBusyByRequest[primaryItem.requestId] === true)
        if (primaryItem.kind === "accept")
            return !!(root.startBusyByMission && root.startBusyByMission[primaryItem.missionId] === true)
        return false
    }

    visible: totalAttention > 0
    implicitHeight: visible ? content.implicitHeight + Theme.spacingMd * 2 : 0
    color: Theme.surface
    radius: Theme.radiusMd
    border.color: primaryItem && primaryItem.kind === "accept" ? Theme.accent : Theme.primary
    border.width: 2

    function triggerPrimary() {
        var item = root.primaryItem
        if (!item || !item.actionable || root.primaryBusy)
            return
        if (item.kind === "accept")
            root.acceptRequested(item.missionId, item.pinRequired)
        else if (item.kind === "approve_scope")
            root.approveScopeRequested(item.requestId, item.planHash, item.pinRequired)
        else if (item.kind === "confirm_triage")
            root.confirmTriageRequested(item.projectId, item.itemId, item.ticketHash)
        else if (item.kind === "focus_mission")
            root.focusRequested(item.focusChoice)
    }

    ColumnLayout {
        id: content
        anchors.fill: parent
        anchors.margins: Theme.spacingMd
        spacing: Theme.spacingXs

        RowLayout {
            Layout.fillWidth: true
            spacing: Theme.spacingSm
            Text {
                objectName: "bossAttentionTitle"
                text: "要你出手（共 " + root.totalAttention + " 件）"
                color: Theme.textPrimary
                font.pixelSize: Theme.fontSizeMd
                font.bold: true
            }
            Text {
                objectName: "bossAttentionSummary"
                text: "待验收 " + root.summary.acceptCount
                      + " · 待批范围 " + root.summary.scopeCount
                      + " · 待确分诊 " + root.summary.triageCount
                      + " · 待整理原话 " + root.summary.rawNoteCount
                      + " · 待选聚焦 " + root.summary.focusCount
                color: Theme.textSecondary
                font.pixelSize: Theme.fontSizeSm
                Layout.fillWidth: true
                elide: Text.ElideRight
            }
        }

        RowLayout {
            Layout.fillWidth: true
            spacing: Theme.spacingMd
            ColumnLayout {
                Layout.fillWidth: true
                spacing: 2
                Text {
                    objectName: "bossAttentionHeadline"
                    text: root.primaryItem
                          ? ("现在最该你办的一件：[" + root.primaryItem.label + "] "
                             + root.primaryItem.projectName + " · " + root.primaryItem.title)
                          : ""
                    color: Theme.textPrimary
                    font.pixelSize: Theme.fontSizeSm
                    font.bold: true
                    wrapMode: Text.WordWrap
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                }
                Text {
                    visible: !!root.primaryItem && (!!root.primaryItem.blockedReason || !!root.primaryItem.detail)
                    text: !root.primaryItem ? ""
                          : (root.primaryItem.blockedReason || root.primaryItem.detail)
                    color: root.primaryItem && root.primaryItem.blockedReason ? Theme.warning : Theme.textSecondary
                    font.pixelSize: Theme.fontSizeSm
                    wrapMode: Text.WordWrap
                    textFormat: Text.PlainText
                    Layout.fillWidth: true
                }
            }
            PrimaryButton {
                objectName: "bossAttentionPrimaryButton"
                visible: !!root.primaryItem && !!root.primaryItem.buttonText
                enabled: !!root.primaryItem && root.primaryItem.actionable && !root.primaryBusy
                loading: root.primaryBusy
                type: root.primaryItem && root.primaryItem.kind === "accept" ? "accent" : "primary"
                text: root.primaryItem ? root.primaryItem.buttonText : ""
                onClicked: root.triggerPrimary()
            }
        }
    }
}
