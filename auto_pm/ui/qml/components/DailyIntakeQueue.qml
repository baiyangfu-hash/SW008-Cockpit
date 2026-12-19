pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../theme"

ColumnLayout {
    id: root
    property var notes: []
    property var items: []
    property var scope: null
    property string activeNoteId: ""
    signal resumeNote(var note)
    signal decide(var item, bool reject)
    signal openScope(var item)
    signal copyScope(string itemId)
    signal submitScope(string itemId, string ticketHash, var fields)
    onScopeChanged: if (editScope.checked) editScope.checked = false

    readonly property var routes: ({DISCUSSION: "讨论", LOG: "轻改日志", CARD: "轻卡", FORMAL: "正式范围卡"})
    readonly property var stages: ({PROPOSED:"待本人确认", CONFIRMED:"已确认", REJECTED:"已退回",
                                     PLANNED:"已提交范围", FILED:"已留档"})
    readonly property var positions: ({AFTER_CURRENT:"排在当前事项之后", INBOX_WAIT:"留在收件箱",
                                       REJECT:"建议退回", INTERRUPT_NOW:"建议优先处理"})

    Label {
        visible: root.notes.length > 0 || root.items.length > 0
        text: "本工程收件箱"
        color: Theme.textPrimary
        font.bold: true
    }
    Repeater {
        model: root.notes
        delegate: RowLayout {
            id: pendingNote
            required property var modelData
            Layout.fillWidth: true
            Label {
                Layout.fillWidth: true
                color: Theme.textPrimary
                text: "待整理原话 · " + pendingNote.modelData.note_id
                      + (root.activeNoteId === pendingNote.modelData.note_id ? "（已在上方表单载入）" : "")
                      + "\n" + pendingNote.modelData.original_words
                textFormat: Text.PlainText
                wrapMode: Text.WordWrap
            }
            Button {
                text: root.activeNoteId === pendingNote.modelData.note_id ? "重新载入原需求" : "载入原需求"
                Accessible.name: text
                objectName: "resumeDailyNote"
                ToolTip.visible: hovered
                ToolTip.text: "仅把此条原话回填到上方表单，不会提交；补齐信息后请点表单里的「继续提交分诊」。"
                onClicked: root.resumeNote(pendingNote.modelData)
            }
        }
    }
    Repeater {
        model: root.items
        delegate: ColumnLayout {
            id: inboxItem
            required property var modelData
            Layout.fillWidth: true
            Label {
                objectName: "dailyItemSummary"
                Layout.fillWidth: true
                color: Theme.textPrimary
                textFormat: Text.PlainText
                wrapMode: Text.WordWrap
                text: (root.stages[inboxItem.modelData.status] || inboxItem.modelData.status) + " · "
                      + (root.routes[inboxItem.modelData.route] || inboxItem.modelData.route || "") + " · " + inboxItem.modelData.item_id
                      + "\n" + inboxItem.modelData.original_words
                      + (inboxItem.modelData.reason ? "\n" + inboxItem.modelData.reason : "")
                      + (root.positions[inboxItem.modelData.disposition] ? "\n" + root.positions[inboxItem.modelData.disposition] : "")
                      + ((inboxItem.modelData.acceptance || []).length ? "\n验收条件　" + inboxItem.modelData.acceptance.join("、") : "")
                      + ((inboxItem.modelData.files || []).length ? "\n材料　" + inboxItem.modelData.files.join("、") : "")
            }
            RowLayout {
                visible: inboxItem.modelData.status === "PROPOSED"
                Button {
                    objectName: "confirmDailyItem"
                    text: "本人确认办理方式"
                    enabled: inboxItem.modelData.disposition !== "REJECT"
                    onClicked: root.decide(inboxItem.modelData, false)
                }
                Button {
                    objectName: "rejectDailyItem"
                    text: "退回"
                    onClicked: root.decide(inboxItem.modelData, true)
                }
            }
            Button {
                objectName: "openDailyScope"
                visible: inboxItem.modelData.route === "FORMAL" && inboxItem.modelData.status === "CONFIRMED"
                text: "查看七栏范围草稿"
                onClicked: root.openScope(inboxItem.modelData)
            }
        }
    }

    GroupBox {
        visible: root.scope !== null
        Layout.fillWidth: true
        title: "七栏范围草稿"
        ColumnLayout {
            width: parent.width
            Label {
                Layout.fillWidth: true
                color: Theme.textSecondary
                textFormat: Text.PlainText
                wrapMode: Text.WordWrap
                text: root.scope ? root.scope.project_id + " · " + root.scope.request_id + " · 推荐轨道 " + root.scope.track : ""
            }
            Repeater {
                model: root.scope ? [
                    ["需求原话", root.scope.original_words],
                    ["可改范围", (root.scope.scope || []).join("、")],
                    ["申报清单", (root.scope.declared || []).join("、")],
                    ["安全回路", root.scope.safety_circuit],
                    ["验收命令与退出码", (root.scope.acceptance_checks || []).map(function(c) { return c.command + " → " + c.expected_exit_code }).join("\n")],
                    ["风险", (root.scope.risks || []).join("、")],
                    ["回退办法", root.scope.rollback]
                ] : []
                delegate: Label {
                    required property var modelData
                    color: Theme.textPrimary
                    text: modelData[0] + "　" + (modelData[1] || "待补")
                    textFormat: Text.PlainText
                    wrapMode: Text.WordWrap
                    Layout.fillWidth: true
                }
            }
            Label {
                visible: !!root.scope && !!(root.scope.acceptance_criteria || []).length
                color: Theme.textPrimary
                text: root.scope ? "已有验收条件　" + (root.scope.acceptance_criteria || []).join("、") : ""
                textFormat: Text.PlainText
                wrapMode: Text.WordWrap
                Layout.fillWidth: true
            }
            Label {
                visible: !!root.scope && !!root.scope.spec_problem
                color: Theme.warning
                text: root.scope ? (root.scope.spec_problem || "") : ""
                textFormat: Text.PlainText
                wrapMode: Text.WordWrap
                Layout.fillWidth: true
            }
            Label {
                visible: !!root.scope && !!(root.scope.spec_sources || []).length
                Layout.fillWidth: true
                color: Theme.textSecondary
                textFormat: Text.PlainText
                wrapMode: Text.WordWrap
                text: root.scope ? "适用规范　" + (root.scope.spec_sources || []).map(
                    function(s) { return s[0] + " " + s[1] }).join("、") : ""
            }
            CheckBox {
                id: editScope
                objectName: "editDailyScope"
                text: "我来补齐并送审"
                contentItem: Text {
                    text: editScope.text
                    font: editScope.font
                    color: Theme.textPrimary
                    verticalAlignment: Text.AlignVCenter
                    leftPadding: editScope.indicator.width + Math.max(editScope.spacing, 8)
                }
            }
            Loader {
                active: editScope.checked && root.scope !== null
                visible: active
                Layout.fillWidth: true
                sourceComponent: DailyScopeEditor {
                    scope: root.scope
                    onSubmit: function(fields) { root.submitScope(root.scope.inbox_id, root.scope.ticket_hash, fields) }
                }
            }
            Button {
                visible: !editScope.checked
                objectName: "copyDailyScope"
                text: "复制范围草稿给 Agent"
                onClicked: root.copyScope(root.scope.inbox_id)
            }
        }
    }
}
