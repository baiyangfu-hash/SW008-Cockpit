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
    // Action failures have their own dismissible notice.
    property string actionAlert: ""
    property var github: null
    property string selectedProjectId: ""
    signal switchingProject()
    function switchSelection(nextId) {
        if (selectedProjectId !== nextId) {
            switchingProject()
            selectedProjectId = nextId
        }
    }
    property var projectChoices: []
    property var dailyQueue: ({ notes: [], items: [] })
    property var dailyScope: null
    property string rawNoteId: ""
    property string dailyReceipt: ""
    property string dailyReceiptTone: "info"
    property bool routingInitialized: false
    property bool _mutatingDailyForm: false
    property var _pendingReloadNote: null
    property string _pendingDiscardKind: ""
    property var _pendingDiscardFields: []
    readonly property var _dailyRouteLabels: ({DISCUSSION: "讨论", LOG: "轻改日志", CARD: "轻卡", FORMAL: "正式范围卡"})
    property string _watchedProjectId: ""
    function boardCardKey(card) {
        return [
            card.mission_id || "",
            card.version || 0,
            card.state_label || "",
            card.workstation_status || "",
            card.run_id || "",
            card.workstation_owner || "",
            card.workstation_path || "",
            card.workstation_branch || "",
            card.note || "",
            card.acceptance_pending === true ? "1" : "0",
            card.can_accept === true ? "1" : "0",
            card.can_focus === true ? "1" : "0"
        ].join(":")
    }
    readonly property string onboardingDataFingerprint: (
        (dailyQueue && dailyQueue.notes
         ? dailyQueue.notes.map(function(n) { return n.note_id || "" }).join(",")
         : "") + "|"
        + (dailyQueue && dailyQueue.items
           ? dailyQueue.items.map(function(i) { return (i.item_id || "") + ":" + (i.status || "") + ":" + (i.route || "") }).join(",")
           : "") + "|"
        + pendingCards.filter(function(c) { return !selectedProjectId || c.project_id === selectedProjectId }).map(function(c) {
            return (c.request_id || "") + ":" + (c.revision || 0) + ":" + (c.approval_stage || "") + ":" + (c.can_approve === true ? "1" : "0") + ":" + (c.plan_hash || "")
        }).join(",") + "|"
        + planningWorkflow.filter(function(w) { return !selectedProjectId || w.project_id === selectedProjectId }).map(function(w) {
            return (w.request_id || "") + ":" + (w.revision || 0) + ":" + (w.next_action || "")
        }).join(",") + "|"
        + boards.filter(function(b) { return !selectedProjectId || b.project_id === selectedProjectId }).map(function(b) {
            var all = [].concat(b.active || [], b.waiting || [], b.parked || [], b.closed || [])
            return (b.project_id || "") + ":" + all.map(boardCardKey).join(";")
        }).join(",") + "|"
        + cards.filter(function(c) { return !selectedProjectId || c.project_id === selectedProjectId }).map(function(c) {
            return (c.project_id || "") + ":" + (c.mission_id || "") + ":" + (c.progress || "") + ":" + (c.current_owner || "") + ":" + (c.user_action || "") + ":" + (c.completion_state || "")
        }).join(",")
    )
    onOnboardingDataFingerprintChanged: {
        if (selectedProjectId && selectedProjectId === _watchedProjectId)
            onboardingWizard.reload(selectedProjectId)
    }
    signal scopeError(string message)
    signal dailyDecisionRequested(string projectId, string itemId, string ticketHash, bool reject)

    onCardsChanged: {
        var choices = cards.map(function(c) { return {project_id:c.project_id, project_name:c.project_name} })
        if (JSON.stringify(choices) === JSON.stringify(projectChoices))
            return
        var target = selectedProjectId || (typeof initialPersonalProjectId !== "undefined" ? initialPersonalProjectId : "")
        var chosen = choices.findIndex(function(c) { return c.project_id === target })
        projectChoices = choices
        planningProject.currentIndex = chosen < 0 ? (choices.length ? 0 : -1) : chosen
        switchSelection(planningProject.currentValue || "")
    }

    function selectRegisteredProject(projectId) {
        var index = projectChoices.findIndex(function(c) { return c.project_id === projectId })
        if (index >= 0) {
            planningProject.currentIndex = index
            switchSelection(projectId)
        }
    }

    function clearDailyInput() {
        _mutatingDailyForm = true
        try {
            rawNoteId = ""
            planningObjective.clear()
            planningAcceptance.clear()
            optionsOpen.checked = false
            routingInitialized = false
            planningKind.currentIndex = -1
        } finally {
            _mutatingDailyForm = false
        }
    }

    function markDailyEdited() {
        if (_mutatingDailyForm)
            return
        if (dailyReceipt !== "") {
            dailyReceipt = ""
            dailyReceiptTone = "info"
        }
    }

    function unsavedDailyInputs() {
        var filled = []
        if (!rawNoteId && planningObjective.text.trim())
            filled.push("需求原话")
        if (!rawNoteId && planningKind.currentIndex >= 0)
            filled.push("类别")
        if (planningAcceptance.text.trim())
            filled.push("验收条件")
        var advanced = routing.item
        if (advanced) {
            if (advanced.route && advanced.route !== "AUTO")
                filled.push("办理方式")
            if (advanced.domain && advanced.domain.trim())
                filled.push("技术域")
            if (advanced.files && advanced.files.trim())
                filled.push("拟改文件")
            var currentKind = (planningKind.currentValue || "iteration").toUpperCase()
            if (currentKind === "CHANGE" && advanced.changeAction && advanced.changeAction !== "MODIFY")
                filled.push("变更动作")
            if (currentKind === "URGENT" && advanced.urgentCriterion)
                filled.push("紧急原因")
        }
        return filled
    }

    function applyResumeNote(note) {
        if (!note)
            return
        _mutatingDailyForm = true
        try {
            clearDailyInput()
            _mutatingDailyForm = true
            rawNoteId = note.note_id
            planningObjective.text = note.original_words
            planningKind.currentIndex = planningKind.indexOfValue((note.kind_hint || "iteration").toLowerCase())
            planningAcceptance.clear()
            optionsOpen.checked = true
            dailyReceiptTone = "info"
            dailyReceipt = "已载入原话 " + note.note_id + " 到上方表单（尚未提交）。补齐信息后请点「继续提交分诊」。"
            entryScroll.contentY = 0
        } finally {
            _mutatingDailyForm = false
        }
    }

    function requestResumeNote(note) {
        var filled = unsavedDailyInputs()
        if (filled.length > 0) {
            _pendingReloadNote = note
            _pendingDiscardKind = "reload"
            _pendingDiscardFields = filled
            discardDailyDialog.open()
            return
        }
        applyResumeNote(note)
    }

    function requestClearDaily() {
        var filled = unsavedDailyInputs()
        if (filled.length > 0) {
            _pendingReloadNote = null
            _pendingDiscardKind = "clear"
            _pendingDiscardFields = filled
            discardDailyDialog.open()
            return
        }
        clearDailyInput()
        dailyReceipt = ""
        dailyReceiptTone = "info"
    }

    Dialog {
        id: discardDailyDialog
        objectName: "discardDailyDialog"
        parent: Overlay.overlay
        anchors.centerIn: parent
        width: Math.min(520, parent ? parent.width - 48 : 480)
        modal: true
        closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
        padding: Theme.spacingLg
        palette.button: "#203047"
        palette.buttonText: Theme.textPrimary
        palette.window: Theme.surface
        palette.windowText: Theme.textPrimary
        background: Rectangle {
            color: Theme.background
            radius: Theme.radiusLg
            border.color: Theme.warning
            border.width: 1
        }
        onClosed: {
            root._pendingReloadNote = null
            root._pendingDiscardKind = ""
            root._pendingDiscardFields = []
        }

        contentItem: ColumnLayout {
            spacing: Theme.spacingMd
            Text {
                text: root._pendingDiscardKind === "reload" ? "确认重新载入原需求？" : "确认清空并另提一件事？"
                color: Theme.textPrimary
                font.pixelSize: Theme.fontSizeLg
                font.bold: true
                textFormat: Text.PlainText
                Layout.fillWidth: true
            }
            Text {
                objectName: "discardDailyMessage"
                color: Theme.textSecondary
                font.pixelSize: Theme.fontSizeSm
                wrapMode: Text.WordWrap
                textFormat: Text.PlainText
                Layout.fillWidth: true
                text: root._pendingDiscardKind === "reload" && root._pendingReloadNote
                      ? ("载入原话 " + root._pendingReloadNote.note_id
                         + " 将清空当前表单里尚未提交的补填内容：" + root._pendingDiscardFields.join("、")
                         + "。\n\n如要提交当前补填内容，请点「取消（保留已填）」返回表单，然后点击「继续提交分诊」。")
                      : ("切换到新事项将清空当前表单里尚未提交的补填内容：" + root._pendingDiscardFields.join("、")
                         + "。\n已保留的原话仍会留在下方收件箱，不会丢失。")
            }
            RowLayout {
                Layout.fillWidth: true
                Item { Layout.fillWidth: true }
                Button {
                    objectName: "discardDailyCancel"
                    text: "取消（保留已填）"
                    Accessible.name: text
                    onClicked: discardDailyDialog.close()
                }
                Button {
                    objectName: "discardDailyConfirm"
                    text: root._pendingDiscardKind === "reload" ? "清空并载入" : "清空并另提"
                    Accessible.name: text
                    onClicked: {
                        var kind = root._pendingDiscardKind
                        var note = root._pendingReloadNote
                        discardDailyDialog.close()
                        if (kind === "reload" && note) {
                            root.applyResumeNote(note)
                        } else {
                            root.clearDailyInput()
                            root.dailyReceipt = ""
                            root.dailyReceiptTone = "info"
                        }
                    }
                }
            }
        }
    }

    Components.ChangeReviewDialog {
        id: review
        projectId: root.selectedProjectId
    }

    onSelectedProjectIdChanged: {
        if (discardDailyDialog.visible)
            discardDailyDialog.close()
        dailyQueue = {notes:[], items:[]}
        dailyScope = null
        dailyReceipt = ""
        dailyReceiptTone = "info"
        clearDailyInput()
        pmCockpitBridge.watchDailyQueue(selectedProjectId)
        _watchedProjectId = selectedProjectId
        onboardingWizard.reload(selectedProjectId)
    }

    function captureDaily() {
        var advanced = routing.item
        var outcome = pmCockpitBridge.captureDailyNote(
            selectedProjectId, planningObjective.text, (planningKind.currentValue || "iteration").toUpperCase(),
            rawNoteId, advanced ? advanced.route : "AUTO", advanced ? advanced.files : "",
            planningAcceptance.text, advanced ? advanced.domain : "",
            advanced ? advanced.changeAction : "MODIFY", advanced ? advanced.urgentCriterion : "")
        if (!outcome.success) {
            _mutatingDailyForm = true
            try {
                rawNoteId = outcome.note_id || rawNoteId
                optionsOpen.checked = true
                dailyReceiptTone = "error"
                dailyReceipt = (rawNoteId ? rawNoteId + " · 原话已保留（尚未生成分诊单）。" : "") + outcome.message
            } finally {
                _mutatingDailyForm = false
            }
            return
        }
        var routeLabel = _dailyRouteLabels[outcome.item.route] || outcome.item.route || ""
        clearDailyInput()
        dailyReceiptTone = "success"
        dailyReceipt = outcome.item.item_id + " · 已提出分诊建议"
            + (routeLabel ? "（" + routeLabel + "）" : "") + "。请在下方收件箱核对并确认或退回。"
    }

    function reviewDaily(projectId, itemId, hash, pin, reject) {
        if (projectId !== selectedProjectId) {
            dailyReceiptTone = "error"
            dailyReceipt = "所选工程已改变，请重新打开原工程的分诊单。"
            return
        }
        var outcome = pmCockpitBridge.decideDailyItem(projectId, itemId, hash, pin, reject)
        dailyReceiptTone = outcome.success ? "success" : "error"
        dailyReceipt = outcome.success
            ? (itemId + (reject ? " · 已退回，不会建工单。" : " · 已确认办理方式。"))
            : outcome.message
        if (outcome.success && !reject && outcome.item.route === "FORMAL")
            showScope(itemId)
    }

    function showScope(itemId) {
        var result = pmCockpitBridge.dailyScope(selectedProjectId, itemId)
        dailyScope = result.success ? result.scope : null
        if (!result.success) {
            dailyReceiptTone = "error"
            dailyReceipt = result.message
        }
    }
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
        id: entryScroll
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
                text: "先选工程，写下想办的事。你可以确认分诊建议，也可以先保存私人草稿。"
                color: Theme.textSecondary
                font.pixelSize: Theme.fontSizeSm
                wrapMode: Text.WordWrap
                Layout.fillWidth: true
            }

            Components.BossAttentionStrip {
                Layout.fillWidth: true
                cards: root.cards
                pendingCards: root.pendingCards
                dailyQueue: root.dailyQueue
                boards: root.boards
                selectedProjectId: root.selectedProjectId
                approveBusyByRequest: root.approveBusyByRequest
                startBusyByMission: root.startBusyByMission
                onAcceptRequested: function(missionId, pinRequired) {
                    root.acceptanceConfirmed(missionId, pinRequired)
                }
                onApproveScopeRequested: function(requestId, planHash, pinRequired) {
                    root.requestScopeApproval(requestId, planHash, pinRequired)
                }
                onConfirmTriageRequested: function(projectId, itemId, ticketHash) {
                    root.dailyDecisionRequested(projectId, itemId, ticketHash, false)
                }
                onFocusRequested: function(choice) {
                    root.focusRequested(choice)
                }
            }

            Components.OnboardingWizardCard {
                id: onboardingWizard
                Layout.fillWidth: true
                projectId: root.selectedProjectId
            }

            GroupBox {
                title: "提出一件事"
                Layout.fillWidth: true

                ColumnLayout {
                    width: parent.width
                    spacing: Theme.spacingSm

                    RowLayout {
                        Layout.fillWidth: true
                        spacing: Theme.spacingSm

                        ComboBox {
                            id: planningProject
                            objectName: "planningProject"
                            Layout.fillWidth: true
                            model: root.projectChoices
                            textRole: "project_name"
                            valueRole: "project_id"
                            onActivated: { root.switchSelection(currentValue || ""); root.draftInputChanged() }
                        }
                        Button {
                            objectName: "changeReviewButton"
                            text: "变更详情"
                            Accessible.name: text
                            enabled: !!root.selectedProjectId
                            onClicked: review.open()
                        }
                        Button {
                            id: copyProjectOnboardButton
                            objectName: "copyProjectOnboardButton"
                            text: "复制项目入门入口给 Agent"
                            Accessible.name: text
                            enabled: !!root.selectedProjectId
                            onClicked: {
                                var outcome = pmCockpitBridge.copyProjectOnboardHandoff(root.selectedProjectId)
                                if (outcome.success) {
                                    root.dailyReceiptTone = "info"
                                    root.dailyReceipt = outcome.message
                                } else {
                                    root.scopeError(outcome.message || "无法复制项目入门入口。")
                                }
                            }
                        }
                    }
                    Rectangle {
                        objectName: "activeRawNoteBanner"
                        visible: !!root.rawNoteId
                        Layout.fillWidth: true
                        color: "#102436"
                        border.color: Theme.secondary
                        border.width: 1
                        radius: Theme.radiusSm
                        implicitHeight: visible ? activeRawNoteText.implicitHeight + 12 : 0
                        Text {
                            id: activeRawNoteText
                            anchors.fill: parent
                            anchors.margins: 6
                            color: Theme.textPrimary
                            font.pixelSize: Theme.fontSizeSm
                            wrapMode: Text.WordWrap
                            textFormat: Text.PlainText
                            text: "正在补填已保留原话 " + root.rawNoteId
                                  + " · 补齐信息后请点下方「继续提交分诊」（同一原话不会重复建单）"
                        }
                    }
                    ComboBox {
                        id: planningKind
                        objectName: "planningKind"
                        Layout.fillWidth: true
                        enabled: !root.rawNoteId
                        displayText: currentIndex >= 0 ? currentText : "类别（可选，默认迭代）"
                        currentIndex: -1
                        model: [
                            { "label": "迭代：新功能或改进", "value": "iteration" },
                            { "label": "缺陷：修一个错", "value": "bug" },
                            { "label": "紧急：现场急活", "value": "urgent" },
                            { "label": "技术债：还一笔旧账", "value": "debt" },
                            { "label": "变更：调整已有功能", "value": "change" }
                        ]
                        textRole: "label"
                        valueRole: "value"
                        onActivated: { root.draftInputChanged(); root.markDailyEdited() }
                    }
                    TextArea {
                        id: planningObjective
                        objectName: "planningObjective"
                        Layout.fillWidth: true
                        color: Theme.textPrimary
                        placeholderTextColor: Theme.textMuted
                        placeholderText: "请用自己的话写下要办的事"
                        readOnly: !!root.rawNoteId
                        wrapMode: TextEdit.Wrap
                        background: Rectangle {
                            color: planningObjective.readOnly ? "#111b2e" : Theme.surface
                            border.color: planningObjective.activeFocus ? Theme.secondary : Theme.border
                            border.width: 1
                            radius: Theme.radiusSm
                        }
                        onTextChanged: { root.draftInputChanged(); root.markDailyEdited() }
                    }
                    TextArea {
                        id: planningAcceptance
                        objectName: "planningAcceptance"
                        Layout.fillWidth: true
                        Layout.preferredHeight: 96
                        color: Theme.textPrimary
                        placeholderTextColor: Theme.textMuted
                        placeholderText: "已知验收条件（可选，每行一条）"
                        wrapMode: TextEdit.Wrap
                        background: Rectangle {
                            color: Theme.surface
                            border.color: planningAcceptance.activeFocus ? Theme.secondary : Theme.border
                            border.width: 1
                            radius: Theme.radiusSm
                        }
                        onTextChanged: { root.draftInputChanged(); root.markDailyEdited() }
                    }
                    CheckBox {
                        id: optionsOpen
                        objectName: "dailyOptions"
                        text: "补充材料或办理方式"
                        contentItem: Text {
                            text: optionsOpen.text
                            font: optionsOpen.font
                            color: Theme.textPrimary
                            verticalAlignment: Text.AlignVCenter
                            leftPadding: optionsOpen.indicator.width + Math.max(optionsOpen.spacing, 8)
                        }
                        onCheckedChanged: if (checked) root.routingInitialized = true
                    }
                    Loader {
                        id: routing
                        active: root.routingInitialized
                        visible: optionsOpen.checked
                        Layout.fillWidth: true
                        sourceComponent: Components.DailyRoutingOptions {
                            kind: (planningKind.currentValue || "iteration").toUpperCase()
                        }
                    }
                    Connections {
                        target: routing.item
                        function onInputEdited() { root.markDailyEdited() }
                    }
                    RowLayout {
                        Button {
                            objectName: "submitDailyNote"
                            text: root.rawNoteId ? "继续提交分诊" : "提出并分诊"
                            enabled: !!root.selectedProjectId && !!planningObjective.text.trim()
                            onClicked: root.captureDaily()
                        }
                        Button {
                            objectName: "savePlanningDraft"
                            text: "保存规划草稿"
                            enabled: !root.rawNoteId && planningProject.currentIndex >= 0 && planningKind.currentIndex >= 0
                                     && planningKind.currentValue !== "change"
                            onClicked: root.planningDraftRequested(
                                root.selectedProjectId, planningObjective.text, planningAcceptance.text,
                                planningKind.currentValue || "")
                        }
                        Button {
                            objectName: "clearDailyNoteButton"
                            text: "另提一件事"
                            visible: !!root.rawNoteId
                            onClicked: root.requestClearDaily()
                        }
                    }
                    Rectangle {
                        objectName: "dailyReceiptBanner"
                        visible: !!root.dailyReceipt
                        Layout.fillWidth: true
                        radius: Theme.radiusSm
                        color: root.dailyReceiptTone === "error"
                               ? "#2c1518"
                               : (root.dailyReceiptTone === "success" ? "#0f2922" : "#102436")
                        border.color: root.dailyReceiptTone === "error"
                                      ? Theme.error
                                      : (root.dailyReceiptTone === "success" ? Theme.success : Theme.secondary)
                        border.width: 1
                        implicitHeight: visible ? dailyReceiptLabel.implicitHeight + 12 : 0
                        Label {
                            id: dailyReceiptLabel
                            objectName: "dailyReceipt"
                            anchors.fill: parent
                            anchors.margins: 6
                            visible: !!root.dailyReceipt
                            color: Theme.textPrimary
                            text: root.dailyReceipt
                            textFormat: Text.PlainText
                            wrapMode: Text.WordWrap
                        }
                    }
                    ColumnLayout {
                        visible: root.planningDraft !== null
                        Layout.fillWidth: true
                        Text {
                            objectName: "planningDraftReceipt"
                            text: root.planningDraft
                                  ? "项目：" + root.planningDraft.project_id + " · 草稿号：" + root.planningDraft.request_id : ""
                            color: Theme.textPrimary
                            wrapMode: Text.WrapAnywhere
                            Layout.fillWidth: true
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

            GroupBox {
                title: "GitHub（可选）"
                Layout.fillWidth: true

                ColumnLayout {
                    width: parent.width
                    spacing: Theme.spacingXs

                    RowLayout {
                        spacing: Theme.spacingSm
                        Button {
                            objectName: "githubGoOfflineButton"
                            text: "进入离线模式"
                            enabled: !!root.github && root.github.active
                            onClicked: root.github.setActive(false)
                        }
                        Button {
                            objectName: "githubGoOnlineButton"
                            text: "尝试上线"
                            enabled: !!root.github && root.github.state !== "checking"
                            onClicked: {
                                if (root.github.active)
                                    root.github.refresh()
                                else
                                    root.github.setActive(true)
                            }
                        }
                    }
                    Label {
                        objectName: "githubConnectionStatus"
                        Layout.fillWidth: true
                        color: Theme.textSecondary
                        wrapMode: Text.WordWrap
                        textFormat: Text.PlainText
                        text: root.github ? root.github.message : ""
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
                    objectName: "cockpitStatusMessage"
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
                        Accessible.role: Accessible.StaticText
                        Accessible.name: text
                        Accessible.ignored: false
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

            Components.DailyIntakeQueue {
                Layout.fillWidth: true
                notes: root.dailyQueue.notes || []
                items: root.dailyQueue.items || []
                scope: root.dailyScope
                activeNoteId: root.rawNoteId
                onResumeNote: function(note) { root.requestResumeNote(note) }
                onDecide: function(item, reject) {
                    root.dailyDecisionRequested(root.selectedProjectId, item.item_id, item.ticket_hash, reject)
                }
                onSubmitScope: function(itemId, hash, fields) {
                    var response = pmCockpitBridge.submitDailyScope(root.selectedProjectId, itemId, hash, fields)
                    if (response.success) {
                        root.scopeError("")
                        root.dailyScope = null
                        root.dailyReceiptTone = "success"
                        root.dailyReceipt = response.card.request_id + " · 已送审 " + response.card.change_id
                    } else {
                        root.dailyReceiptTone = "error"
                        root.dailyReceipt = response.message
                        root.scopeError(response.message)
                    }
                }
                onOpenScope: function(item) { root.showScope(item.item_id) }
                onCopyScope: function(itemId) {
                    var copyResult = pmCockpitBridge.copyDailyScope(root.selectedProjectId, itemId)
                    root.dailyReceiptTone = copyResult.success ? "info" : "error"
                    root.dailyReceipt = copyResult.message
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
                    onCopyDeskRequested: function(projectId, missionId) {
                        var result = pmCockpitBridge.copyDeskHandoff(projectId, missionId)
                        if (!result.success) root.scopeError(result.message)
                        root.dailyReceipt = result.message
                    }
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
