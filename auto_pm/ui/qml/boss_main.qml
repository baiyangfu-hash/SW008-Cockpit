// Safe default entry. The legacy professional workbench is available only through --advanced.
import QtQuick
import QtQuick.Controls
import QtQuick.Dialogs as NativeDialogs
import QtQuick.Layouts
import "views" as Views
import "components" as Components
import "theme"

ApplicationWindow {
    id: root

    width: 1280
    height: 820
    minimumWidth: 900
    minimumHeight: 600
    visible: true
    title: "我的驾驶舱"
    color: Theme.background

    property var studio: ({ mode: "" })

    function refreshStudio() {
        studio = pmCockpitBridge.studioInfo()
    }

    readonly property bool canRegisterLocal: typeof localWorkspaceRegistration !== "undefined" && localWorkspaceRegistration.available
    readonly property string currentProjectId: cockpitView.selectedProjectId || ""

    function selectRegisteredProject(projectId) {
        cockpitView.selectRegisteredProject(projectId)
    }

    function registerLocalFolder(folder) {
        var response = localWorkspaceRegistration.registerFolder(folder)
        if (response.success) {
            root.clearActionAlert("registration")
            root.statusMessage = response.message
            root.refreshSnapshot()
        } else {
            root.raiseActionAlert("registration", response.message)
        }
    }

    NativeDialogs.FolderDialog {
        id: localFolderDialog
        title: "选择要登记的工作空间或子工程目录"
        onAccepted: root.registerLocalFolder(selectedFolder)
    }

    header: ToolBar {
        visible: typeof personalWorkspacePicker !== "undefined" || !!root.studio.mode || root.canRegisterLocal || typeof updateCheckBridge !== "undefined"
        height: visible ? implicitHeight : 0
        RowLayout {
            anchors.fill: parent
            ToolButton {
                visible: root.canRegisterLocal
                text: "本地登记…"
                Accessible.name: text
                ToolTip.visible: hovered
                ToolTip.text: "选择工作空间本身或其中的工程目录，仅登记在本机。"
                onClicked: {
                    localFolderDialog.currentFolder = localWorkspaceRegistration.workspaceUrl
                    localFolderDialog.open()
                }
            }
            Label {
                Layout.fillWidth: true
                Layout.leftMargin: 12
                text: typeof personalWorkspacePath !== "undefined" ? personalWorkspacePath : ""
                elide: Text.ElideMiddle
            }
            Label {
                visible: !!root.studio.mode
                text: root.studio.recoveryHint ? "已暂停 · 原维修待复核" : root.studio.workspaceHint ? "本地草稿 · 主办领单需受管 Git 工作空间" : ({ ACTIVE: "工作室营业中", PAUSED: "已暂停 · 可保存私人草稿",
                         MAINTENANCE: "本人维修中", ERROR: "状态无法核验" })[root.studio.mode] || ""
                Accessible.description: root.studio.recoveryHint || root.studio.workspaceHint || root.studio.message || ""
                ToolTip.visible: modeHover.hovered && !!(root.studio.recoveryHint || root.studio.workspaceHint || root.studio.message)
                ToolTip.text: root.studio.recoveryHint || root.studio.workspaceHint || root.studio.message || ""
                HoverHandler { id: modeHover }
            }
            Button {
                objectName: "studioModeButton"
                visible: !root.studio.recoveryHint && !root.studio.workspaceHint && (root.studio.mode === "ACTIVE" || root.studio.mode === "PAUSED")
                enabled: !!cockpitView.selectedProjectId
                text: root.studio.mode === "ACTIVE" ? "暂停营业" : "恢复营业"
                Accessible.name: text
                onClicked: {
                    var action = root.studio.mode === "ACTIVE" ? "pause" : "resume"
                    if (action === "resume") {
                        var result = pmCockpitBridge.resumePersonalStudio(root.currentProjectId)
                        if (!result.needsProof) {
                            if (result.success)
                                root.clearActionAlert("studio")
                            else
                                root.raiseActionAlert("studio", result.message)
                            root.refreshStudio()
                            return
                        }
                        enrollmentDialog.refresh()
                        if (!enrollmentDialog.stateInfo.ready) {
                            enrollmentDialog.open()
                            return
                        }
                    }
                    proofDialog.request(action, cockpitView.selectedProjectId, "")
                }
            }
            Button {
                objectName: "projectCenterButton"
                visible: typeof personalWorkspacePicker !== "undefined"
                text: "工程中心"
                Accessible.name: text
                onClicked: personalWorkspacePicker.chooseWorkspace()
            }
            Button {
                objectName: "checkUpdateButton"
                visible: typeof updateCheckBridge !== "undefined"
                text: "检查更新"
                Accessible.name: text
                ToolTip.visible: hovered
                ToolTip.text: "仅只读查询官方 GitHub Release 最新正式版，不自动下载或覆盖本机程序。"
                onClicked: {
                    updateCheckDialog.open()
                    if (!root.downloader || root.downloadInfo.stage === "idle")
                        updateCheckBridge.checkForUpdates()
                }
            }
        }
    }

    property var snapshot: ({ projects: [], activities: [], notices: [] })
    property var planningDraft: null
    property string statusMessage: ""
    property string lastDraftMessage: ""
    property string snapshotProblem: ""
    // Failed actions remain visible even when the user starts another action.
    property string actionAlert: ""
    property string actionAlertKey: ""
    // The standalone window owns its bridge: closing or destroying it seals the bridge for good. An embedding host sets this to false so that
    // unloading the view only pauses the refresh; the host then seals the bridge itself when it really closes.
    property bool closesBridgeOnDestruction: true

    function refreshSnapshot() {
        if (typeof pmCockpitBridge === "undefined") {
            snapshotProblem = "驾驶舱桥接尚未连接。"
            return
        }
        var response = pmCockpitBridge.requestSnapshot()
        if (!response.accepted && !response.busy) {
            snapshotProblem = response.message || "无法读取驾驶舱状态。"
        }
    }

    function raiseActionAlert(key, text) {
        actionAlertKey = key
        actionAlert = text
    }

    function clearActionAlert(key) {
        if (actionAlertKey !== key)
            return
        actionAlertKey = ""
        actionAlert = ""
    }

    readonly property string evidenceLoadingMessage: "正在读取证据…"

    function showEvidence(projectId) {
        if (typeof pmCockpitBridge === "undefined") {
            statusMessage = "驾驶舱桥接尚未连接。"
            return
        }
        var response = pmCockpitBridge.requestEvidence(projectId)
        statusMessage = response.accepted
            ? evidenceLoadingMessage
            : (response.message || "无法读取证据。")
    }

    function canAutoFocusOnApprove(requestId) {
        var cards = (root.snapshot && root.snapshot.pending_cards) || []
        var card = null
        for (var i = 0; i < cards.length; i++) {
            if (cards[i].request_id === requestId) {
                card = cards[i]
                break
            }
        }
        if (!card || !((card.allowed_providers || []).length > 0))
            return false
        var boards = (root.snapshot && root.snapshot.boards) || []
        for (var j = 0; j < boards.length; j++) {
            if (boards[j].project_id === card.project_id)
                return !((boards[j].active || []).length > 0)
        }
        return true
    }

    function submitScope(requestId, planHash, pin, focusIfEmpty) {
        if (cockpitView.isApproveBusy(requestId))
            return
        cockpitView.setApproveBusy(requestId, true)
        var response = pmCockpitBridge.approveScope(requestId, planHash, pin, !!focusIfEmpty)
        root.statusMessage = response.message || "范围未能提交批准。"
        if (!response.accepted) {
            cockpitView.setApproveBusy(requestId, false)
            if (!response.busy)
                root.raiseActionAlert("approve:" + requestId, "批准失败：" + root.statusMessage)
        }
    }

    function submitAcceptance(missionId, pin) {
        var response = pmCockpitBridge.confirmAcceptance(missionId, pin)
        root.statusMessage = response.message || "已记录最终验收。"
        if (response.success && response.closing)
            cockpitView.setCloseBusy(missionId, true)
        else if (response.success)
            root.raiseActionAlert("close:" + missionId, "需求 " + missionId
                + "：验收已记录，但收尾没能开始。请关闭驾驶舱窗口，再由主执行重试收口。")
        else
            root.raiseActionAlert("accept:" + missionId, "需求 " + missionId + " 验收没有记录："
                + (response.message || "原因不明。") + " 请不要重复点击，关闭窗口后交主执行处理。")
        root.refreshSnapshot()
    }

    readonly property var downloader: typeof updateCheckBridge !== "undefined" ? updateCheckBridge.download : null
    readonly property var downloadInfo: downloader ? downloader.info : ({stage: "idle"})
    NativeDialogs.FolderDialog {
        id: downloadFolder
        objectName: "updateDownloadFolder"
        title: "选择保存更新包的目录"
        onAccepted: confirmDownload.open()
    }
    Dialog {
        id: confirmDownload
        objectName: "confirmDownload"
        modal: true
        anchors.centerIn: parent
        width: 470
        title: "确认下载到本地"
        contentItem: Label {
            text: "将保存 SW008-Cockpit-Windows-x64.zip 至\n" + downloadFolder.selectedFolder +
                  "\n不会覆盖同名文件或自动安装。"
            textFormat: Text.PlainText
            wrapMode: Text.WrapAnywhere
        }
        footer: DialogButtonBox {
            Button { text: "返回"; DialogButtonBox.buttonRole: DialogButtonBox.RejectRole }
            Button { text: "确认下载"; objectName: "confirmDownloadButton"; DialogButtonBox.buttonRole: DialogButtonBox.AcceptRole }
        }
        onAccepted: root.downloader.start(downloadFolder.selectedFolder)
    }
    Dialog {
        id: cancelDownload
        width: 410
        objectName: "cancelDownload"
        title: "取消下载"
        modal: true
        anchors.centerIn: parent
        contentItem: Label { text: "停止下载并清理本次任务的临时文件？" }
        footer: DialogButtonBox {
            Button { text: "返回"; DialogButtonBox.buttonRole: DialogButtonBox.RejectRole }
            Button { text: "确认取消"; objectName: "confirmCancelButton"; DialogButtonBox.buttonRole: DialogButtonBox.AcceptRole }
        }
        onAccepted: root.downloader.cancel()
    }

    Dialog {
        id: updateCheckDialog
        objectName: "updateCheckDialog"
        modal: true
        closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
        anchors.centerIn: parent
        width: Math.min(root.width - 80, 560)
        title: "检查更新"
        height: Math.min(root.height - 40, updateContent.implicitHeight + 150)

        contentItem: ScrollView {
            clip: true
            contentWidth: availableWidth
            ColumnLayout {
                id: updateContent
                width: parent.width
                spacing: Theme.spacingSm
                Label {
                    objectName: "updateCheckVersion"
                    text: typeof updateCheckBridge === "undefined"
                        ? ""
                        : ("当前版本：v" + updateCheckBridge.currentVersion
                           + (updateCheckBridge.latestVersion ? "    官方最新：v" + updateCheckBridge.latestVersion : ""))
                    textFormat: Text.PlainText
                    font.bold: true
                    wrapMode: Text.WordWrap
                    Layout.fillWidth: true
                }
                Label {
                    objectName: "updateCheckStatus"
                    text: typeof updateCheckBridge !== "undefined" ? updateCheckBridge.message : ""
                    textFormat: Text.PlainText
                    wrapMode: Text.WordWrap
                    Layout.fillWidth: true
                }
                Label {
                    objectName: "updateCheckSha256"
                    visible: typeof updateCheckBridge !== "undefined" && !!updateCheckBridge.zipSha256
                    text: visible ? "便携包 SHA-256（SW008-Cockpit-Windows-x64.zip）：" + updateCheckBridge.zipSha256 : ""
                    textFormat: Text.PlainText
                    wrapMode: Text.WrapAnywhere
                    Layout.fillWidth: true
                }
                Label {
                    objectName: "updateCheckNotes"
                    visible: typeof updateCheckBridge !== "undefined" && !!updateCheckBridge.notesSummary
                    text: visible ? "发布说明摘要：\n" + updateCheckBridge.notesSummary : ""
                    textFormat: Text.PlainText
                    wrapMode: Text.WordWrap
                    Layout.fillWidth: true
                }
                Label {
                    objectName: "updateCheckTargetUrl"
                    visible: typeof updateCheckBridge !== "undefined" && !!updateCheckBridge.actionUrl
                    text: visible ? "官方发布页地址：" + updateCheckBridge.actionUrl : ""
                    textFormat: Text.PlainText
                    wrapMode: Text.WrapAnywhere
                    Layout.fillWidth: true
                }
                Label {
                    objectName: "updateCheckCopyStatus"
                    visible: typeof updateCheckBridge !== "undefined" && !!updateCheckBridge.copyStatus
                    text: visible ? updateCheckBridge.copyStatus : ""
                    textFormat: Text.PlainText
                    wrapMode: Text.WrapAnywhere
                    Layout.fillWidth: true
                }
                Label {
                    objectName: "updateCheckBoundaryNotice"
                    text: "选目录并确认后才下载。不覆盖、不安装。通过浏览器手动下载的包需自行校验。"
                    textFormat: Text.PlainText
                    wrapMode: Text.WordWrap
                    opacity: 0.78
                    Layout.fillWidth: true
                }
            }
        }
        footer: ColumnLayout {
            spacing: Theme.spacingSm
            Label {
                objectName: "downloadStatus"
                Layout.fillWidth: true
                Layout.maximumHeight: 88
                Layout.leftMargin: 12
                Layout.rightMargin: 12
                text: root.downloadInfo.text || ""
                visible: !!text
                textFormat: Text.PlainText
                wrapMode: Text.WrapAnywhere
                elide: Text.ElideMiddle
            }
            ProgressBar {
                objectName: "downloadProgress"
                visible: root.downloadInfo.stage === "transfer"
                value: Math.max(0, root.downloadInfo.fraction || 0)
                Layout.fillWidth: true
            }
            RowLayout {
                Layout.fillWidth: true
                visible: root.downloader && root.downloader.available
                Button {
                    objectName: "downloadLocalButton"
                    visible: root.downloader && !root.downloader.retained
                    text: "下载到本地…"
                    onClicked: downloadFolder.open()
                }
                Button {
                    objectName: "pauseDownloadButton"
                    visible: ["metadata", "transfer", "verifying"].indexOf(root.downloadInfo.stage) >= 0
                    text: "暂停"
                    onClicked: root.downloader.pause()
                }
                Button {
                    objectName: "resumeDownloadButton"
                    visible: ["paused", "restart"].indexOf(root.downloadInfo.stage) >= 0
                    text: root.downloadInfo.stage === "paused" ? "继续下载" : "重新开始"
                    onClicked: root.downloader.continueTask()
                }
                Button {
                    objectName: "cancelDownloadButton"
                    visible: root.downloader && root.downloader.retained && root.downloadInfo.stage !== "cancelling"
                    text: "取消下载"
                    onClicked: cancelDownload.open()
                }
                Label {
                    Layout.fillWidth: true
                    text: "关闭弹窗继续下载。退出或切换工程暂停，重启不自动续传。"
                    wrapMode: Text.WordWrap
                    opacity: 0.78
                }
            }
            RowLayout {
                Layout.fillWidth: true
                Button {
                    objectName: "recheckUpdateButton"
                    text: "重新检查"
                    enabled: typeof updateCheckBridge !== "undefined" && !updateCheckBridge.checking && !root.downloader.retained
                    onClicked: updateCheckBridge.checkForUpdates()
                }
                Button {
                    objectName: "copyReleaseUrlButton"
                    text: "复制地址"
                    Accessible.name: "复制地址"
                    visible: typeof updateCheckBridge !== "undefined"
                    enabled: typeof updateCheckBridge !== "undefined" && !updateCheckBridge.checking
                    onClicked: updateCheckBridge.copyOfficialReleasesUrl()
                }
                Item { Layout.fillWidth: true }
                Button {
                    objectName: "openReleasePageButton"
                    text: typeof updateCheckBridge !== "undefined" && !!updateCheckBridge.releaseUrl
                        ? "打开官方发布页"
                        : "打开官方 Releases 页"
                    Accessible.name: text
                    visible: typeof updateCheckBridge !== "undefined"
                    enabled: typeof updateCheckBridge !== "undefined" && !updateCheckBridge.checking
                    onClicked: updateCheckBridge.openReleasePage()
                }
                Button {
                    objectName: "closeUpdateDialogButton"
                    text: "关闭"
                    onClicked: updateCheckDialog.close()
                }
            }
        }
    }

    Dialog {
        id: enrollmentDialog
        objectName: "studioEnrollmentDialog"
        title: "恢复营业 · 本人登记"
        modal: true
        anchors.centerIn: parent
        width: Math.min(560, root.width - 48)
        property var stateInfo: ({})
        property string project: ""
        property bool instructions: false
        property string notice: ""

        function refresh() {
            project = root.currentProjectId
            stateInfo = pmCockpitBridge.studioEnrollment(project)
            notice = ""
            instructions = false
            enrollmentName.clear()
        }

        onClosed: enrollmentName.clear()
        contentItem: ColumnLayout {
            spacing: Theme.spacingSm
            Label {
                Layout.fillWidth: true
                textFormat: Text.PlainText
                wrapMode: Text.WrapAnywhere
                text: "原控制根  " + (enrollmentDialog.stateInfo.root || "未核验")
            }
            Label {
                objectName: "studioEnrollmentState"
                Layout.fillWidth: true
                textFormat: Text.PlainText
                wrapMode: Text.Wrap
                text: enrollmentDialog.stateInfo.message || ""
            }
            RowLayout {
                visible: !!enrollmentDialog.stateInfo.canEnroll
                TextField {
                    id: enrollmentName
                    objectName: "studioEnrollmentName"
                    Layout.fillWidth: true
                    maximumLength: 80
                    placeholderText: "本人姓名"
                    Accessible.name: placeholderText
                }
                Button {
                    objectName: "studioEnrollmentOpen"
                    text: "打开本人登记"
                    enabled: !!enrollmentName.text.trim() && enrollmentDialog.project === root.currentProjectId
                    onClicked: {
                        enrollmentDialog.notice = pmCockpitBridge.startStudioEnrollment(
                            enrollmentDialog.project, enrollmentName.text)
                        enrollmentName.clear()
                    }
                }
            }
            Label {
                Layout.fillWidth: true
                visible: !!text
                textFormat: Text.PlainText
                wrapMode: Text.Wrap
                text: enrollmentDialog.notice
            }
            Label {
                Layout.fillWidth: true
                objectName: "studioEnrollmentCommitHint"
                visible: enrollmentDialog.instructions
                textFormat: Text.PlainText
                wrapMode: Text.WrapAnywhere
                text: enrollmentDialog.stateInfo.commitTarget
                    ? qsTr("请本人核对原控制根下的 %1 和负责人编号，确认无误后按原治理流程提交。提交后核对 key ID，再另行恢复营业。").arg(enrollmentDialog.stateInfo.commitTarget)
                    : "尚未核实待提交的登记文件。请暂停提交，核对原控制根和登记状态后点击「重新检查」。"
            }
        }
        footer: RowLayout {
            Button {
                objectName: "studioEnrollmentClose"
                text: "返回"
                onClicked: enrollmentDialog.close()
            }
            Item { Layout.fillWidth: true }
            Button {
                objectName: "studioEnrollmentInstructions"
                visible: ["first", "pending", "changed"].indexOf(enrollmentDialog.stateInfo.kind) >= 0
                text: "查看提交说明"
                onClicked: {
                    if (!enrollmentDialog.instructions)
                        enrollmentDialog.stateInfo = pmCockpitBridge.studioEnrollment(enrollmentDialog.project)
                    enrollmentDialog.instructions = !enrollmentDialog.instructions
                }
            }
            Button {
                objectName: "studioEnrollmentRefresh"
                text: "重新检查"
                onClicked: enrollmentDialog.refresh()
            }
            Button {
                objectName: "studioEnrollmentResume"
                visible: !!enrollmentDialog.stateInfo.ready
                text: "恢复营业…"
                onClicked: {
                    enrollmentDialog.refresh()
                    if (enrollmentDialog.stateInfo.ready) {
                        enrollmentDialog.close()
                        proofDialog.request("resume", enrollmentDialog.project, "")
                    }
                }
            }
        }
    }

    onCurrentProjectIdChanged: {
        if (enrollmentDialog && enrollmentDialog.visible)
            enrollmentDialog.close()
    }

    Dialog {
        id: proofDialog
        objectName: "humanProofDialog"
        modal: true
        closePolicy: Popup.CloseOnEscape
        anchors.centerIn: parent
        title: ({ scope: "批准范围", accept: "确认最终验收", focus: "选择当前任务",
                  pause: "暂停工作室", resume: "恢复工作室营业", triage: "本人确认分诊去向",
                  rejectTriage: "本人退回分诊建议" })[action] || ""
        property string action
        property string targetId
        property string projectId
        property string targetHash
        property var focusChoice: null
        property bool canAutoFocus: false

        function requestFocus(choice) {
            if (opened)
                return
            focusChoice = choice
            focusSummary.clear()
            request("focus", choice.target, "")
        }

        function request(kind, id, hash, project) {
            if (opened)
                return
            action = kind
            targetId = id
            targetHash = hash
            projectId = project || ""
            canAutoFocus = (kind === "scope") && root.canAutoFocusOnApprove(id)
            approveAndFocusCheckBox.checked = canAutoFocus
            proofInput.clear()
            open()
        }

        onOpened: proofInput.forceActiveFocus()
        onClosed: {
            proofInput.clear()
            action = ""
            targetId = ""
            targetHash = ""
            projectId = ""
            focusChoice = null
            canAutoFocus = false
            approveAndFocusCheckBox.checked = false
            focusSummary.clear()
        }

        function submit() {
            if (!submitProof.enabled)
                return
            // Keep input local to this action. It never goes in the snapshot or the Agent's environment.
            var pin = proofInput.text
            proofInput.clear()
            var kind = action
            var id = targetId
            var hash = targetHash
            var project = projectId
            var choice = focusChoice
            var summary = focusSummary.text.trim()
            var focusOnEmpty = (kind === "scope") && canAutoFocus && approveAndFocusCheckBox.checked
            close()
            if (kind === "scope")
                root.submitScope(id, hash, pin, focusOnEmpty)
            else if (kind === "triage" || kind === "rejectTriage")
                cockpitView.reviewDaily(project, id, hash, pin, kind === "rejectTriage")
            else if (kind === "accept")
                root.submitAcceptance(id, pin)
            else if (kind === "focus" && choice) {
                var changed = pmCockpitBridge.focusManualTicket(choice.project, choice.target, choice.targetVersion,
                                                               choice.prior, choice.priorVersion, summary, pin)
                if (changed.success) {
                    root.clearActionAlert("focus")
                    root.statusMessage = changed.message
                } else {
                    root.raiseActionAlert("focus", changed.message || "任务未能切换，请刷新。")
                }
                root.refreshSnapshot()
            } else if (kind === "pause" || kind === "resume") {
                var outcome = pmCockpitBridge.setStudioMode(id, kind, pin)
                if (outcome.success)
                    root.clearActionAlert("studio")
                else
                    root.raiseActionAlert("studio", outcome.message || "工作室状态切换失败。")
                root.refreshStudio()
            }
            pin = ""
        }

        contentItem: ColumnLayout {
            spacing: Theme.spacingSm
            Label {
                visible: proofDialog.action === "focus" && !!proofDialog.focusChoice
                text: !visible ? "" : (proofDialog.focusChoice.priorTitle
                    ? "放下「" + proofDialog.focusChoice.priorTitle + "」，转办「" + proofDialog.focusChoice.targetTitle + "」。"
                    : "选定「" + proofDialog.focusChoice.targetTitle + "」为当前任务。选定后请在看板核对领单条件。")
                textFormat: Text.PlainText
                wrapMode: Text.WordWrap
                Layout.fillWidth: true
            }
            TextField {
                id: focusSummary
                objectName: "focusCheckpointSummary"
                visible: proofDialog.action === "focus" && !!proofDialog.focusChoice && !!proofDialog.focusChoice.prior
                placeholderText: "当前任务做到哪一步？"
                Accessible.name: "当前任务断点"
                Layout.fillWidth: true
            }
            Label {
                objectName: "studioEnrollmentWarning"
                visible: proofDialog.action === "resume" && enrollmentDialog.stateInfo.kind === "changed"
                text: visible ? enrollmentDialog.stateInfo.message : ""
                textFormat: Text.PlainText
                Layout.maximumWidth: 400
                wrapMode: Text.Wrap
            }
            CheckBox {
                id: approveAndFocusCheckBox
                objectName: "approveAndFocusCheckBox"
                visible: proofDialog.action === "scope" && proofDialog.canAutoFocus
                checked: false
                text: "当前无在办任务：批准后同时设为当前办理任务（一次口令，不自动开工或建 Run）"
                Accessible.name: text
                Layout.fillWidth: true
                Layout.maximumWidth: 420
                contentItem: Text {
                    text: approveAndFocusCheckBox.text
                    font: approveAndFocusCheckBox.font
                    color: approveAndFocusCheckBox.palette.windowText
                    wrapMode: Text.WordWrap
                    verticalAlignment: Text.AlignVCenter
                    leftPadding: approveAndFocusCheckBox.indicator.width + Math.max(approveAndFocusCheckBox.spacing, 8)
                }
            }
            Label {
                text: "请输入本人的批准口令。"
                Layout.fillWidth: true
            }
            TextField {
                id: proofInput
                objectName: "humanProofInput"
                Layout.fillWidth: true
                echoMode: TextInput.Password
                inputMethodHints: Qt.ImhHiddenText | Qt.ImhSensitiveData | Qt.ImhNoPredictiveText
                Accessible.name: "批准口令"
                onAccepted: proofDialog.submit()
            }
        }
        footer: RowLayout {
            Item { Layout.fillWidth: true }
            Button {
                text: "取消"
                onClicked: proofDialog.reject()
            }
            Button {
                id: submitProof
                objectName: "humanProofSubmit"
                text: "确认"
                enabled: proofInput.length > 0 && (!focusSummary.visible || focusSummary.text.trim().length > 0)
                onClicked: proofDialog.submit()
            }
        }
    }

    Views.BossCockpitView {
        id: cockpitView
        onSwitchingProject: {
            if (root.downloader)
                root.downloader.stopForSwitch()
        }
        anchors.fill: parent
        cards: root.snapshot.projects || []
        activities: root.snapshot.activities || []
        notices: root.snapshot.notices || []
        pendingCards: root.snapshot.pending_cards || []
        planningWorkflow: root.snapshot.planning_workflow || []
        boards: root.snapshot.boards || []
        planningDraft: root.planningDraft
        github: pmCockpitBridge.githubIntegration
        statusMessage: [root.statusMessage, root.snapshotProblem].filter(function(s) { return s !== "" }).join("\n")
        actionAlert: root.actionAlert
        onScopeError: function(message) {
            if (message) root.raiseActionAlert("daily-scope", message)
            else root.clearActionAlert("daily-scope")
        }
        onDailyDecisionRequested: function(projectId, itemId, hash, reject) {
            proofDialog.request(reject ? "rejectTriage" : "triage", itemId, hash, projectId)
        }
        onActionAlertDismissed: root.clearActionAlert(root.actionAlertKey)
        onRecheckRequested: root.refreshSnapshot()
        onCopyHandoffRequested: function(projectId, requestId) {
            root.statusMessage = pmCockpitBridge.copyPlanningHandoff(projectId, requestId)
        }
        onDraftInputChanged: {
            root.planningDraft = null
            if (root.statusMessage === root.lastDraftMessage)
                root.statusMessage = ""
            root.lastDraftMessage = ""
        }
        onPlanningDraftRequested: function(projectId, objective, acceptanceText, kind) {
            var response = pmCockpitBridge.createPlanningDraft(
                projectId, objective, acceptanceText, kind
            )
            root.lastDraftMessage = response.message || "草稿未保存。"
            root.statusMessage = root.lastDraftMessage
            root.planningDraft = response.success ? response.draft : null
            if (response.success) root.refreshSnapshot()
        }
        onEvidenceRequested: root.showEvidence(projectId)
        onFocusRequested: function(choice) { proofDialog.requestFocus(choice) }
        onScopeApprovalConfirmed: function(requestId, planHash, pinRequired) {
            if (pinRequired)
                proofDialog.request("scope", requestId, planHash)
            else
                root.submitScope(requestId, planHash, "")
        }
        onStartConfirmed: function(missionId) {
            var response = pmCockpitBridge.startExecution(missionId)
            root.statusMessage = response.message || "任务未能启动。"
            if (!response.accepted) {
                cockpitView.setStartBusy(missionId, false)
                if (!response.busy)
                    root.raiseActionAlert("start:" + missionId, "需求 " + missionId + " 启动失败：" + root.statusMessage)
            }
        }
        onAcceptanceConfirmed: function(missionId, pinRequired) {
            if (pinRequired)
                proofDialog.request("accept", missionId, "")
            else
                root.submitAcceptance(missionId, "")
        }
        onSyncRetryRequested: function(missionId) {
            var response = pmCockpitBridge.retryClosure(missionId)
            root.statusMessage = response.message || "未能提交同步请求。"
            if (!response.accepted) {
                cockpitView.setCloseBusy(missionId, false)
                if (!response.busy)
                    root.raiseActionAlert("close:" + missionId, "需求 " + missionId + " 重试同步没能开始：" + root.statusMessage)
            }
        }
    }

    Connections {
        target: pmCockpitBridge
        function onDailyQueueChanged(projectId, result) {
            if (projectId !== cockpitView.selectedProjectId)
                return
            if (result.success) {
                if (JSON.stringify(result.queue) !== JSON.stringify(cockpitView.dailyQueue))
                    cockpitView.dailyQueue = result.queue
            } else {
                cockpitView.dailyReceipt = "分诊收件箱暂不可读：" + result.message
            }
        }
        function onStudioChanged() { root.refreshStudio() }
        function onSnapshotFinished(response) {
            root.refreshStudio()
            if (response.success) {
                root.snapshot = response.snapshot
                root.snapshotProblem = ""
            } else {
                root.snapshotProblem = response.message || "状态刷新失败；已保留上次可信结果。"
            }
        }
        function onEvidenceFinished(response) {
            if (response.success) {
                evidenceDrawer.openEvidence(response.evidence)
                if (root.statusMessage === root.evidenceLoadingMessage)
                    root.statusMessage = ""
            } else {
                root.statusMessage = response.message || "无法读取证据。"
            }
        }
        function onClosureFinished(missionId, completed, message) {
            cockpitView.setCloseBusy(missionId, false)
            root.statusMessage = message || (completed ? "已完成。" : "同步未完成。")
            if (completed) {
                root.clearActionAlert("close:" + missionId)
                root.clearActionAlert("accept:" + missionId)
            } else {
                root.raiseActionAlert("close:" + missionId, "需求 " + missionId + " " + root.statusMessage)
            }
            root.refreshSnapshot()
        }
        function onScopeApprovalFinished(requestId, success, message) {
            if (!success)
                cockpitView.setApproveBusy(requestId, false)
            root.statusMessage = message || (success ? "范围已批准，请在看板核对领单条件。" : "范围未能批准。")
            if (success)
                root.clearActionAlert("approve:" + requestId)
            else
                root.raiseActionAlert("approve:" + requestId, root.statusMessage)
            root.refreshSnapshot()
        }
        function onStartFinished(missionId, success, message) {
            cockpitView.setStartBusy(missionId, false)
            root.statusMessage = message || (success ? "任务已启动。" : "任务启动失败。")
            if (success)
                root.clearActionAlert("start:" + missionId)
            else
                root.raiseActionAlert("start:" + missionId, "需求 " + missionId + "：" + root.statusMessage)
            if (success)
                root.refreshSnapshot()
        }
    }

    Components.EvidenceDrawer {
        id: evidenceDrawer
        z: 10
        width: Math.min(parent.width - Theme.spacingXl * 2, 820)
        anchors.horizontalCenter: parent.horizontalCenter
        anchors.top: parent.top
        anchors.topMargin: Theme.spacingXl
        onCloseRequested: opened = false
    }

    Component.onCompleted: {
        pmCockpitBridge.startSnapshotRefresh()
        if (pmCockpitBridge.githubIntegration)
            pmCockpitBridge.githubIntegration.refresh()
    }
    onClosing: function(close) {
        if (root.closesBridgeOnDestruction) {
            pmCockpitBridge.beginShutdown()
            if (typeof updateCheckBridge !== "undefined")
                updateCheckBridge.close()
        }
    }
    Component.onDestruction: {
        if (root.closesBridgeOnDestruction) {
            pmCockpitBridge.beginShutdown()
            if (typeof updateCheckBridge !== "undefined")
                updateCheckBridge.close()
        } else {
            pmCockpitBridge.stopSnapshotRefresh()
        }
    }
}
