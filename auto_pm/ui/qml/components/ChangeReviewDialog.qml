// Current-project review only. The original scope approval stays in PendingScopeCard.
import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../theme"

Dialog {
    id: review
    objectName: "changeReviewDialog"
    required property string projectId
    property var catalog: ({})
    property var detail: ({})
    readonly property var scope: detail.scope || ({})
    readonly property bool chosen: !!detail.number
    readonly property var risks: scope.risks || [detail.risk, detail.mitigation].filter(Boolean)
    readonly property string problem: catalog.problem || detail.problem || ""

    parent: Overlay.overlay
    anchors.centerIn: parent
    width: Math.min(1120, parent ? parent.width - 40 : 860)
    height: Math.min(760, parent ? parent.height - 40 : 560)
    modal: true
    palette.button: "#203047"
    palette.buttonText: Theme.textPrimary
    palette.window: Theme.surface
    palette.windowText: Theme.textPrimary
    palette.text: Theme.textPrimary
    palette.base: Theme.surface
    palette.highlight: "#165d5b"
    palette.highlightedText: Theme.textPrimary
    padding: Theme.spacingLg
    background: Rectangle { color: Theme.background; radius: Theme.radiusLg; border.color: Theme.border }

    function clearReview() {
        detail = {}
        catalog = {}
        selector.currentIndex = -1
    }
    function reload() {
        clearReview()
        catalog = pmCockpitBridge.readChangeReview(projectId, "", "")
        selector.currentIndex = -1
    }
    onAboutToShow: reload()
    onClosed: clearReview()
    onProjectIdChanged: if (visible) { clearReview(); close() }

    component Note: Text {
        Layout.fillWidth: true
        textFormat: Text.PlainText
        wrapMode: Text.Wrap
        font.pixelSize: Theme.fontSizeMd
        color: Theme.textSecondary
    }

    contentItem: ColumnLayout {
        spacing: Theme.spacingMd
        RowLayout {
            Layout.fillWidth: true
            spacing: Theme.spacingMd
            Note {
                text: "变更审批详情"
                font.pixelSize: Theme.fontSizeXxl
                font.bold: true
                color: Theme.textPrimary
                Layout.fillWidth: false
            }
            Note {
                objectName: "reviewSource"
                Layout.fillWidth: false
                text: review.catalog.source ? review.catalog.project + "  /  " + review.catalog.source : "来源未核验"
                color: "#77dfce"
            }
            Note {
                text: review.catalog.name !== review.catalog.project ? (review.catalog.name || "") : ""
                elide: Text.ElideMiddle
                maximumLineCount: 1
            }
            Button { text: "重新核对"; objectName: "reviewReload"; onClicked: review.reload() }
            Button { text: "关闭"; objectName: "reviewClose"; onClicked: review.close() }
        }
        RowLayout {
            spacing: Theme.spacingMd
            ComboBox {
                id: selector
                objectName: "reviewChangeNumber"
                Accessible.name: "选择当前工程的变更单"
                Layout.preferredWidth: 254
                textRole: "number"
                indicator: Text {
                    x: selector.width - width - Theme.spacingMd
                    anchors.verticalCenter: parent.verticalCenter
                    text: "▾"
                    color: Theme.textSecondary
                    font.pixelSize: Theme.fontSizeLg
                }
                currentIndex: -1
                displayText: currentIndex < 0 ? "选择一笔变更" : currentText
                model: review.catalog.rows || []
                enabled: count > 0
                onCurrentIndexChanged: review.detail = {}
                onActivated: function(index) {
                    review.detail = {}
                    var item = model[index]
                    if (index === currentIndex && item)
                        review.detail = pmCockpitBridge.readChangeReview(review.projectId, item.number, item.selection)
                }
            }
            Note {
                objectName: "reviewStatus"
                text: review.chosen ? "单据状态 · " + review.detail.status + "    工单审批 · "
                      + (review.scope.stage || "未核验") : "只读查看 · 不会改变工程或审批状态"
                color: review.chosen ? Theme.textPrimary : Theme.textSecondary
            }
        }
        Note {
            objectName: "reviewMessage"
            Layout.fillHeight: true
            visible: !review.chosen
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            color: review.problem || !selector.count ? Theme.warning : Theme.textSecondary
            text: review.problem || (!selector.count ? "未核验到可选变更，请核对本工程的变更来源。"
                   : "请从上方选择变更编号，核对本单内容与审批依据。")
        }
        RowLayout {
            visible: review.chosen
            Layout.fillWidth: true
            Layout.fillHeight: true
            spacing: Theme.spacingMd
            ChangeDetailPanel {
                objectName: "reviewSheet"
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.minimumWidth: 0
                reviewOnly: true
                changeNumber: review.detail.number || ""
                projectId: review.projectId
                changeDetail: review.detail
            }
            ScrollView {
                id: evidence
                Layout.preferredWidth: Math.round(review.availableWidth * 0.37)
                Layout.minimumWidth: 0
                Layout.fillHeight: true
                clip: true
                contentWidth: availableWidth
                ColumnLayout {
                    width: evidence.availableWidth
                    spacing: Theme.spacingMd
                    Card {
                        Layout.fillWidth: true
                        objectName: "reviewTimeline"
                        title: "本单进度"
                        plainBody: true
                        bodyText: "申请日期  " + (review.detail.date || "未核验") + "\n"
                            + (review.scope.request ? "请求  " + review.scope.request
                                + "\n范围卡第 " + review.scope.revision + " 版\n提交于 " + review.scope.submitted
                                : (review.scope.problem || "工单审批未核验"))
                    }
                    Card {
                        Layout.fillWidth: true
                        objectName: "reviewSpecifications"
                        title: "范围卡引用的规范"
                        plainBody: true
                        bodyText: ((review.scope.specs || []).length ? review.scope.specs.join("\n") + "\n" : "")
                            + (review.scope.specNote || "规范依据未核验")
                            + "\n项目采用的快照、适用条款和原文差异须另行核对。"
                    }
                    Card {
                        Layout.fillWidth: true
                        title: "影响与风险"
                        plainBody: true
                        bodyText: ((review.detail.impact || []).length ? review.detail.impact.join("、") : "影响范围未核验")
                            + "\n" + (review.risks.length ? review.risks.join("\n") : "风险未核验")
                    }
                }
            }
        }
        Note {
            visible: review.chosen
            objectName: "reviewStop"
            color: Theme.warning
            text: "未获明确批准，Agent 不得开工。证据不足或规范无法核验时，先补证再继续。"
        }
        Note {
            font.pixelSize: Theme.fontSizeSm
            text: "只读 · 单据流转不代表工单获批。采用快照、审批、执行、验收和发布分别办理。"
        }
    }
}
