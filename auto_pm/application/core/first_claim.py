"""Read-only first-claim guidance. The dispatch service remains the authority."""
from pathlib import Path

from auto_pm.application.core.workspace_context_service import (
    WorkspaceContextError,
    WorkspaceContextService,
)
from auto_pm.contracts.execution_adapter import execution_role_for_stack
from auto_pm.infrastructure.personal_workspace import PersonalWorkspaceError

STACK_REVIEW = "暂不能领单，请负责人核对原工程登记的技术栈和受控业务类型。"


def claim_role(stack: str, business_type: str) -> tuple[str, str]:
    """Do not infer a role from the filing domain, or require an advisory role pack."""
    if not stack or not stack.strip():
        return "", "执行技术栈缺失。" + STACK_REVIEW
    try:
        return execution_role_for_stack(stack, business_type=business_type).value, ""
    except ValueError:
        label = "执行技术栈未识别（unknown）。" if stack == "unknown" else "执行技术栈无法匹配。"
        return "", label + STACK_REVIEW


def project_claim_role(root: Path, project_id: str) -> tuple[str, str]:
    try:
        subject = WorkspaceContextService(str(root)).resolve(project_id=project_id, start_path=root).subject
    except (WorkspaceContextError, PersonalWorkspaceError, OSError, ValueError):
        return "", "原工程登记未核验。" + STACK_REVIEW
    return claim_role(subject.stack, subject.business_type)
