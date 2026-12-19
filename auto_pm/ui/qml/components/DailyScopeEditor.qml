pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../theme"

ColumnLayout {
    id: form
    required property var scope
    signal submit(var fields)
    readonly property bool isDesk: channel.currentValue === "desk"
    readonly property var providerOptions: scope.available_providers || []

    function lines(value) {
        return value.split("\n").map(function(line) { return line.trim() }).filter(function(line) { return !!line })
    }
    function submitFields() {
        var checks = []
        for (let i = 0; i < checksList.count; ++i) {
            const row = checksList.itemAt(i) as CheckRow
            checks.push({command:row.command, expected_exit_code:row.exitCode})
        }
        submit({scope:lines(paths.text), declared:lines(declared.text), acceptance_criteria:lines(criteria.text),
                acceptance_checks:checks, risks:lines(risks.text), non_goals:lines(nonGoals.text),
                safety_circuit:safety.currentText, rollback:rollback.text.trim(), adapter:isDesk ? "manual" : channel.currentValue,
                approved_model:isDesk || channel.currentValue === "manual" ? "manual" : modelName.text.trim(),
                allowed_providers:isDesk ? [provider.currentText] : [],
                prerequisite_work_ids:isDesk ? lines(prerequisites.text) : []})
    }

    Label { text: "可改文件（每行一个，路径相对工作空间）"; color: Theme.textPrimary }
    TextArea {
        id: paths
        objectName: "dailyScopePaths"
        Layout.fillWidth: true
        text: form.scope.scope.join("\n")
        wrapMode: TextEdit.Wrap
    }
    Label { text: "申报改动文件（每行一个）"; color: Theme.textPrimary }
    TextArea {
        id: declared
        objectName: "dailyScopeDeclared"
        Layout.fillWidth: true
        text: form.scope.declared.join("\n")
        wrapMode: TextEdit.Wrap
    }
    RowLayout {
        Label { text: "涉及安全回路"; color: Theme.textPrimary }
        ComboBox {
            id: safety
            objectName: "dailyScopeSafety"
            model: ["否", "是"]
            currentIndex: -1
            displayText: currentIndex < 0 ? "请选择" : currentText
        }
    }
    Label { text: "验收条件（每行一条）"; color: Theme.textPrimary }
    TextArea {
        id: criteria
        objectName: "dailyScopeCriteria"
        Layout.fillWidth: true
        text: form.scope.acceptance_criteria.join("\n")
        wrapMode: TextEdit.Wrap
    }
    Repeater {
        id: checksList
        // Keep existing command inputs when a criterion is reworded.
        model: form.lines(criteria.text).length
        delegate: CheckRow {}
    }
    component CheckRow: RowLayout {
        id: checkRow
        required property int index
        property alias command: check.text
        property alias exitCode: code.value
        Layout.fillWidth: true
        TextField {
            id: check
            objectName: "dailyScopeCheck" + checkRow.index
            Layout.fillWidth: true
            placeholderText: "第 " + (checkRow.index + 1) + " 条验收的运行命令"
        }
        Label { text: "通过退出码"; color: Theme.textPrimary }
        SpinBox {
            id: code
            from: 0
            to: 255
            editable: true
        }
    }
    TextArea {
        id: risks
        objectName: "dailyScopeRisks"
        Layout.fillWidth: true
        placeholderText: "实际风险（每行一条）"
        wrapMode: TextEdit.Wrap
    }
    TextArea {
        id: rollback
        objectName: "dailyScopeRollback"
        Layout.fillWidth: true
        placeholderText: "回退办法"
        wrapMode: TextEdit.Wrap
    }
    TextArea {
        id: nonGoals
        objectName: "dailyScopeNonGoals"
        Layout.fillWidth: true
        placeholderText: "本次明确不做什么（每行一条）"
        wrapMode: TextEdit.Wrap
    }
    RowLayout {
        Label { text: "执行方式"; color: Theme.textPrimary }
        ComboBox {
            id: channel
            objectName: "dailyScopeAdapter"
            textRole: "label"
            valueRole: "value"
            model: [{label:"手动执行",value:"manual"},{label:"指定 Agent 领单",value:"desk"},{label:"Codex",value:"codex"},{label:"Trae",value:"trae"}]
        }
        TextField {
            id: modelName
            visible: !form.isDesk && channel.currentValue !== "manual"
            Layout.fillWidth: true
            placeholderText: "授权使用的模型"
        }
    }
    ColumnLayout {
        visible: form.isDesk
        Layout.fillWidth: true
        Label { text: "授权主办"; color: Theme.textPrimary }
        ComboBox {
            id: provider
            objectName: "dailyDeskProvider"
            model: form.providerOptions
            currentIndex: -1
            displayText: currentIndex < 0 ? "从本工作室名册选择主办" : currentText
        }
        Label {
            Layout.fillWidth: true
            color: Theme.textSecondary
            wrapMode: Text.WordWrap
            text: form.scope.roster_problem || "未列出的 Agent 须先登记。领取工单时会核验该主办的本机凭据。"
        }
        TextArea {
            id: prerequisites
            objectName: "dailyDeskPrerequisites"
            Layout.fillWidth: true
            placeholderText: "领取前须完成的 Work 编号（可选，每行一个）"
        }
    }
    Button {
        objectName: "submitDailyScope"
        enabled: !form.isDesk || (provider.currentIndex >= 0 && !!provider.currentText)
        text: "提交本人审阅"
        onClicked: form.submitFields()
    }
}
