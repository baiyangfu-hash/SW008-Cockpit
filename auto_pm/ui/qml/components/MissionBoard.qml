import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../theme"

Rectangle {
    id: root

    property var board: ({})
    signal copyDeskRequested(string projectId, string missionId)
    signal focusRequested(var choice)

    readonly property var columns: [
        { key: "active", label: "在干", hint: "同一时刻只有一张" },
        { key: "waiting", label: "待处理", hint: "待批准、开工、验收或处理阻塞" },
        { key: "parked", label: "搁着", hint: "断点已记，等你说拿回哪张" },
        { key: "closed", label: "已关", hint: "最近的几张" }
    ]

    function cardsOf(key) {
        return board && board[key] ? board[key] : []
    }

    implicitHeight: content.implicitHeight + Theme.spacingMd * 2
    color: Theme.surface
    radius: Theme.radiusMd
    border.color: Theme.border
    border.width: 1

    ColumnLayout {
        id: content
        anchors.fill: parent
        anchors.margins: Theme.spacingMd
        spacing: Theme.spacingSm

        Text {
            objectName: "boardTitle"
            text: (board && board.project_name ? board.project_name : "项目")
                  + " · 开着 " + (board && board.open_count !== undefined ? board.open_count : 0)
                  + " / " + (board && board.open_limit ? board.open_limit : 8) + " 张"
            color: Theme.textPrimary
            font.pixelSize: Theme.fontSizeLg
            font.bold: true
            Layout.fillWidth: true
            elide: Text.ElideRight
        }
        Text {
            objectName: "boardOverLimit"
            visible: !!board && board.open_count >= board.open_limit
            text: "已到 " + (board ? board.open_limit : 8) + " 张上限：再开新卡要你一句话放行。"
            color: Theme.warning
            font.pixelSize: Theme.fontSizeSm
            wrapMode: Text.WordWrap
            Layout.fillWidth: true
        }

        RowLayout {
            Layout.fillWidth: true
            spacing: Theme.spacingSm

            Repeater {
                model: root.columns
                delegate: ColumnLayout {
                    id: column
                    objectName: "boardColumn_" + modelData.key
                    readonly property var cards: root.cardsOf(modelData.key)
                    Layout.fillWidth: true
                    Layout.preferredWidth: 1
                    Layout.alignment: Qt.AlignTop
                    spacing: Theme.spacingXs

                    Text {
                        objectName: "boardColumnHeader"
                        text: modelData.label + "（" + column.cards.length + "）"
                        color: Theme.textPrimary
                        font.pixelSize: Theme.fontSizeMd
                        font.bold: true
                    }
                    Text {
                        text: modelData.hint
                        color: Theme.textMuted
                        font.pixelSize: Theme.fontSizeXs
                        wrapMode: Text.WordWrap
                        Layout.fillWidth: true
                    }
                    Text {
                        visible: column.cards.length === 0
                        text: "—"
                        color: Theme.textMuted
                        font.pixelSize: Theme.fontSizeSm
                    }
                    Repeater {
                        model: column.cards
                        delegate: Rectangle {
                            objectName: modelData.stale ? "boardCardStale" : "boardCard"
                            Layout.fillWidth: true
                            implicitHeight: cardText.implicitHeight + Theme.spacingSm * 2
                            radius: Theme.radiusSm
                            color: Theme.backgroundTertiary
                            border.width: 1
                            border.color: modelData.stale ? Theme.warning : Theme.borderSubtle

                            ColumnLayout {
                                id: cardText
                                anchors.fill: parent
                                anchors.margins: Theme.spacingSm
                                spacing: 2
                                Button {
                                    objectName: "copyDeskOrder"
                                    Layout.maximumWidth: cardText.width
                                    readonly property var providers: (root.board.desk_providers || {})[modelData.mission_id] || []
                                    visible: providers.length > 0
                                    text: "复制给 " + providers.join("、")
                                    Accessible.name: text + "，" + modelData.title
                                    onClicked: root.copyDeskRequested(root.board.project_id, modelData.mission_id)
                                }
                                Text {
                                    text: modelData.title
                                    color: Theme.textPrimary
                                    font.pixelSize: Theme.fontSizeSm
                                    font.bold: true
                                    wrapMode: Text.WordWrap
                                    Layout.fillWidth: true
                                }
                                Text {
                                    text: modelData.state_label
                                    color: Theme.textSecondary
                                    font.pixelSize: Theme.fontSizeXs
                                    Layout.fillWidth: true
                                }
                                Text {
                                    objectName: "boardCardWorkstationStatus"
                                    visible: !!modelData.workstation_status
                                    text: "工位状态：" + (modelData.workstation_status || "")
                                    textFormat: Text.PlainText
                                    Accessible.name: text
                                    color: Theme.textPrimary
                                    font.pixelSize: Theme.fontSizeXs
                                    wrapMode: Text.WordWrap
                                    Layout.fillWidth: true
                                }
                                Text {
                                    objectName: "boardCardRunId"
                                    visible: !!modelData.run_id
                                    text: "运行号：" + (modelData.run_id || "")
                                    textFormat: Text.PlainText
                                    Accessible.name: text
                                    color: Theme.textSecondary
                                    font.pixelSize: Theme.fontSizeXs
                                    wrapMode: Text.WrapAnywhere
                                    Layout.fillWidth: true
                                }
                                Text {
                                    objectName: "boardCardWorkstationPath"
                                    visible: !!modelData.workstation_path
                                    text: "隔离工位：" + (modelData.workstation_path || "")
                                    textFormat: Text.PlainText
                                    Accessible.name: text
                                    color: Theme.textSecondary
                                    font.pixelSize: Theme.fontSizeXs
                                    wrapMode: Text.WrapAnywhere
                                    Layout.fillWidth: true
                                }
                                Text {
                                    visible: !!modelData.note
                                    text: modelData.note || ""
                                    color: modelData.stale ? Theme.warning : Theme.textSecondary
                                    font.pixelSize: Theme.fontSizeXs
                                    wrapMode: Text.WordWrap
                                    Layout.fillWidth: true
                                }
                                Button {
                                    objectName: "focusManualTicketButton"
                                    visible: modelData.can_focus === true
                                    text: "选为当前任务"
                                    onClicked: {
                                        var prior = root.board.active[0]
                                        root.focusRequested({
                                            project: root.board.project_id,
                                            target: modelData.mission_id,
                                            targetTitle: modelData.title,
                                            targetVersion: modelData.version,
                                            prior: prior ? prior.mission_id : "",
                                            priorVersion: prior ? prior.version : 0,
                                            priorTitle: prior ? prior.title : ""
                                        })
                                    }
                                }
                            }
                        }
                    }
                    Text {
                        visible: modelData.key === "closed" && !!root.board && root.board.closed_hidden > 0
                        text: root.board ? "另有 " + root.board.closed_hidden + " 张更早的已关卡" : ""
                        color: Theme.textMuted
                        font.pixelSize: Theme.fontSizeXs
                    }
                }
            }
        }
    }
}
