import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../theme"

ColumnLayout {
    id: root
    property string kind: ""
    property alias files: fileInput.text
    readonly property string route: routeChoice.currentValue || "AUTO"
    readonly property string domain: domainInput.text
    readonly property string changeAction: actionChoice.currentValue || "MODIFY"
    readonly property string urgentCriterion: urgent.currentValue || ""
    property bool _ready: false
    signal inputEdited()

    Component.onCompleted: _ready = true

    function notifyEdited() {
        if (_ready)
            inputEdited()
    }

    RowLayout {
        Label { text: "希望怎样办理"; color: Theme.textPrimary }
        ComboBox {
            id: routeChoice
            objectName: "dailyRoute"
            textRole: "label"
            valueRole: "value"
            model: [
                {label:"由驾驶舱推荐", value:"AUTO"},
                {label:"只讨论", value:"DISCUSSION"},
                {label:"记录本人已完成的改动", value:"LOG"},
                {label:"留一张轻卡", value:"CARD"},
                {label:"编制正式范围卡", value:"FORMAL"}
            ]
            onActivated: root.notifyEdited()
        }
        Label { text: "技术域"; color: Theme.textPrimary; visible: root.kind !== "" }
        TextField {
            id: domainInput
            objectName: "dailyDomain"
            visible: root.kind !== ""
            Layout.preferredWidth: 260
            color: Theme.textPrimary
            placeholderTextColor: Theme.textMuted
            placeholderText: "如 SCPT / PLC（工程未声明时填写）"
            maximumLength: 4
            background: Rectangle {
                color: Theme.surface
                border.color: domainInput.activeFocus ? Theme.secondary : Theme.border
                border.width: 1
                radius: Theme.radiusSm
            }
            onTextChanged: root.notifyEdited()
        }
    }
    RowLayout {
        visible: root.kind === "CHANGE" || root.kind === "URGENT"
        Label { text: root.kind === "CHANGE" ? "变更动作" : "紧急原因"; color: Theme.textPrimary }
        ComboBox {
            id: actionChoice
            objectName: "dailyChangeAction"
            visible: root.kind === "CHANGE"
            textRole: "label"
            valueRole: "value"
            model: [{label:"修改",value:"MODIFY"},{label:"新增",value:"ADD"},{label:"减少",value:"REDUCE"},
                    {label:"冻结",value:"FREEZE"},{label:"删除",value:"REMOVE"}]
            onActivated: root.notifyEdited()
        }
        ComboBox {
            id: urgent
            objectName: "dailyUrgentReason"
            visible: root.kind === "URGENT"
            currentIndex: -1
            displayText: currentIndex < 0 ? "请选择原因" : currentText
            textRole: "label"
            valueRole: "value"
            model: [{label:"安全风险",value:"SAFETY"},{label:"数据丢失",value:"DATA_LOSS"},
                    {label:"全部阻断",value:"BLOCKS_ALL"},{label:"输出错误",value:"WRONG_OUTPUT"}]
            onActivated: root.notifyEdited()
        }
    }
    TextArea {
        id: fileInput
        objectName: "dailyFiles"
        Layout.fillWidth: true
        color: Theme.textPrimary
        placeholderTextColor: Theme.textMuted
        placeholderText: "拟改的已有文件（可选，每行一个工程内路径）"
        wrapMode: TextEdit.Wrap
        background: Rectangle {
            color: Theme.surface
            border.color: fileInput.activeFocus ? Theme.secondary : Theme.border
            border.width: 1
            radius: Theme.radiusSm
        }
        onTextChanged: root.notifyEdited()
    }
}
