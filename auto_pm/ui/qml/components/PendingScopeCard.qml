// User-facing card for one persisted scope that waits for the user's single approval.
import QtQuick
import QtQuick.Layouts
import "../theme"

Rectangle {
    id: root

    property var card: ({})
    property bool busy: false
    signal approveRequested()
    signal recheckRequested()

    readonly property bool approvable: !!card && card.can_approve === true

    readonly property bool continuingApproval: !!card && card.approval_stage === "RESUME_APPROVAL"
    readonly property bool authorizedWaiting: !!card && card.approval_stage === "AUTHORIZED_AWAITING_WORK"

    implicitHeight: content.implicitHeight + Theme.spacingLg * 2
    color: Theme.surface
    radius: Theme.radiusMd
    border.color: Theme.primary
    border.width: 1

    function lines(values) {
        return values && values.length > 0 ? values.join("；") : "无"
    }

    ColumnLayout {
        id: content
        anchors.fill: parent
        anchors.margins: Theme.spacingLg
        spacing: Theme.spacingSm

        RowLayout {
            Layout.fillWidth: true
            Text {
                text: (root.continuingApproval ? "审批中断，可接续 · "
                       : root.authorizedWaiting ? "已批准，待开工 · "
                       : root.approvable ? "待您批准的范围 · " : "范围已保存 · ")
                      + (card && card.project_name ? card.project_name : "项目")
                color: Theme.textPrimary
                font.pixelSize: Theme.fontSizeLg
                font.bold: true
                Layout.fillWidth: true
                elide: Text.ElideRight
            }
            Text {
                objectName: "pendingRevision"
                text: card && card.revision ? "第 " + card.revision + " 版" : ""
                color: Theme.textSecondary
                font.pixelSize: Theme.fontSizeSm
            }
        }

        Repeater {
            model: [
                { label: "目标", value: card && card.objective ? card.objective : "-" },
                { label: "验收", value: lines(card ? card.acceptance_criteria : []) },
                { label: "改动范围", value: lines(card ? card.scope_paths : []) },
                { label: "风险", value: lines(card ? card.risks : []) },
                { label: "不做什么", value: lines(card ? card.non_goals : []) },
                { label: "执行者", value: card && (card.allowed_providers || []).length
                        ? "指定主办　" + card.allowed_providers.join("、") : (card && card.executor ? card.executor + "（独立工作树）" : "-") },
                { label: "起草人", value: card && card.submitted_by ? card.submitted_by : "-" }
            ]
            delegate: RowLayout {
                Layout.fillWidth: true
                spacing: Theme.spacingSm
                Text {
                    text: modelData.label + "："
                    color: Theme.textSecondary
                    font.pixelSize: Theme.fontSizeSm
                    Layout.alignment: Qt.AlignTop
                }
                Text {
                    text: modelData.value
                    color: Theme.textPrimary
                    font.pixelSize: Theme.fontSizeSm
                    wrapMode: Text.WordWrap
                    Layout.fillWidth: true
                }
            }
        }

        Text {
            objectName: "scopeClaimNotice"
            visible: !!card && !!card.claim_notice
            text: visible ? card.claim_notice : ""
            textFormat: Text.PlainText
            wrapMode: Text.Wrap
            color: Theme.textPrimary
            Layout.fillWidth: true
        }

        Text {
            objectName: "scopePrerequisites"
            visible: !!card && !!(card.prerequisite_work_ids || []).length
            text: visible ? "领取前须完成　" + card.prerequisite_work_ids.join("、") : ""
            color: Theme.textSecondary
            wrapMode: Text.WordWrap
            Layout.fillWidth: true
        }

        Text {
            objectName: "scopeSpecFingerprint"
            visible: !!card && !!card.spec_content_sha256 && card.spec_content_sha256.length > 0
            text: visible ? "范围卡 SHA256：" + card.plan_hash + "\n规范原文 SHA256：\n"
                            + card.spec_content_sha256.map(function(pair) { return pair.join("  ") }).join("\n") : ""
            color: Theme.textSecondary
            font.pixelSize: Theme.fontSizeSm
            wrapMode: Text.WrapAnywhere
            Layout.fillWidth: true
        }

        Text {
            objectName: "approverLabel"
            text: card && card.needs_policy_repair ? "当前负责人：环境维护者" :
                card && card.approver ? "批准人：" + card.approver :
                card && card.approval_pin_required ? "批准人：以本人输入的口令为准" : "批准人：未配置"
            color: Theme.textSecondary
            font.pixelSize: Theme.fontSizeSm
            Layout.fillWidth: true
        }

        Text {
            objectName: "approveBlockedReason"
            visible: !root.approvable
            text: card && card.approve_blocked_reason ? card.approve_blocked_reason : ""
            color: Theme.warning
            font.pixelSize: Theme.fontSizeSm
            wrapMode: Text.WordWrap
            Layout.fillWidth: true
        }

        PrimaryButton {
            objectName: "approveScopeButton"
            visible: root.approvable
            text: root.busy ? "正在核验范围…" : root.continuingApproval ? "凭原批准继续"
                  : root.authorizedWaiting ? "完成工单登记" : "批准范围"
            enabled: root.approvable && !root.busy
            loading: root.busy
            Layout.alignment: Qt.AlignRight
            onClicked: root.approveRequested()
        }

        PrimaryButton {
            objectName: "recheckScopeButton"
            visible: !!card && !root.approvable
            text: "重新检查"
            type: "secondary"
            Layout.alignment: Qt.AlignRight
            onClicked: root.recheckRequested()
        }
    }
}
