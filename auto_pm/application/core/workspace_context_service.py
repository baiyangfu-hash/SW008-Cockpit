"""Resolve bounded workspace identity from explicit topology evidence."""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from auto_pm.application.core.local_project_registration import (
    local_children,
    local_member_for_path,
    local_registration_evidence,
    read_local_project,
)
from auto_pm.application.core.personal_project import REGISTRY, personal_project_mapping
from auto_pm.application.core.project_scanner import ProjectScanner
from auto_pm.contracts.workspace_context import (
    ContextEvidence,
    ContextProject,
    WorkspaceContext,
    WorkspaceProjectMapping,
    WorkspaceRegistry,
)
from auto_pm.infrastructure.git_timeout import run_git_bounded_text
from auto_pm.infrastructure.personal_workspace import (
    PersonalRegistrationAccessError,
    PersonalWorkspaceError,
    business_type_registration_path,
    personal_registration_access,
    personal_state_root,
    read_personal_business_type,
    read_personal_stack,
    stack_registration_path,
)


class WorkspaceContextError(RuntimeError):
    """Raised when an invocation cannot be assigned safely to one project."""


class WorkspaceContextService:
    """Resolve context without global scans, session text inference, or latest state."""

    _DEFAULT_REGISTRY = REGISTRY

    def __init__(
        self,
        workspace_root: str,
        registry_path: str | Path | None = None,
        package_file_provider: Callable[[], str | Path | None] | None = None,
        execution_root: str | Path | None = None,
        candidate_release_id: str = "",
        exact_tree_checker: Callable[[Path, str], tuple[bool, str]] | None = None,
    ) -> None:
        # D-157: an explicit, read-only pre-check of a release that is installed but not switched to yet (see _candidate_precheck).
        self._candidate_release_id = candidate_release_id.strip()
        self._exact_tree_checker = exact_tree_checker
        self._workspace_root = Path(workspace_root).resolve()
        self._execution_root = Path(execution_root or workspace_root).resolve()
        if not self._execution_root.is_dir():
            raise WorkspaceContextError("execution_root 不存在或不是目录")
        selected = Path(registry_path) if registry_path is not None else self._DEFAULT_REGISTRY
        self._registry_path = (
            selected.resolve() if selected.is_absolute() else (self._workspace_root / selected).resolve()
        )
        self._require_workspace_path(self._registry_path, "Workspace Registry")
        self._scanner = ProjectScanner(str(self._workspace_root))
        self._package_file_provider = package_file_provider or self._loaded_package_file

    def resolve(
        self,
        project_id: str = "",
        start_path: str | Path | None = None,
        *,
        require_personal: bool = False,
        require_team: bool = False,
    ) -> WorkspaceContext:
        """Return a context.v2 identity card from the registry and a local anchor."""
        candidate_path = Path(start_path) if start_path is not None else Path.cwd()
        candidate_path = candidate_path.resolve()
        self._require_workspace_path(candidate_path, "调用目录")
        local = None if require_team else self._personal_mapping()
        if local is not None:
            if project_id.strip():
                mapping = self._registered_local_mapping(local, project_id.strip())
            else:
                slot = personal_state_root(self._workspace_root)
                if slot is None:
                    raise WorkspaceContextError("原工作空间的个人登记已改变。")
                try:
                    mapping = local_member_for_path(self._workspace_root, slot, candidate_path) or local
                except (OSError, ValueError, RuntimeError) as error:
                    raise WorkspaceContextError(f"无法核验本地工程登记：{error}") from error
            return self._personal_context(mapping, project_id.strip())
        if require_personal:
            raise WorkspaceContextError("无法核验原个人登记。请在原用户会话的工程中心核对当前状态。")
        _, mappings = self._load_registry(team_handoff=require_team)

        if project_id.strip():
            mapping = self._mapping_for_id(project_id.strip(), mappings)
            project_path, project = self._project_from_mapping(mapping)
            source: Literal["explicit", "directory"] = "explicit"
        else:
            project_path, project = self._project_for_directory(candidate_path)
            mapping = self._mapping_for_id(project.project_id, mappings)
            registered_path = self._mapped_directory(mapping.project_root, "project_root")
            if registered_path != project_path:
                raise WorkspaceContextError(
                    f"目录锚点与 Workspace Registry 冲突: {self._relative(project_path)}"
                )
            source = "directory"

        development_root = self._mapped_directory(mapping.development_root, "development_root")
        if development_root != project_path:
            raise WorkspaceContextError("development_root 必须与已验证项目根一致")
        control_id, control_session = self._control_mapping(mapping, mappings)
        runtime_root = self._optional_mapped_directory(mapping.runtime_root, "runtime_root")
        configured_release_id, release_pointer = self._release_pointer(runtime_root)
        (
            effective_release_id,
            runtime_load_path,
            runtime_fallback_reason,
            loaded_package_file,
        ) = self._runtime_identity(runtime_root, configured_release_id)
        candidate_commit = self._candidate_commit() if self._execution_root != self._workspace_root else ""
        conflicts = self._runtime_conflicts(
            runtime_root,
            configured_release_id,
            effective_release_id,
            runtime_fallback_reason,
            candidate_commit,
        )
        precheck = ""
        if self._candidate_release_id and conflicts == ("RUNTIME_IDENTITY_DIVERGENCE",):
            refusals = self._candidate_precheck_refusals(runtime_root, configured_release_id, effective_release_id)
            if refusals:
                conflicts = (*conflicts, *refusals)
            else:
                conflicts = ()
                precheck = self._candidate_release_id
        anchor = self._anchor_file(project_path)
        read_set = self._read_set(
            self._registry_path,
            anchor,
            release_pointer,
            loaded_package_file,
        )
        runtime_relative = self._relative(runtime_root) if runtime_root else ""
        evidence_id = self._evidence_id(
            project.project_id,
            read_set,
            control_id,
            runtime_relative,
            configured_release_id,
            effective_release_id,
            runtime_load_path,
            runtime_fallback_reason,
            conflicts,
            str(self._workspace_root),
            str(self._execution_root),
            candidate_commit,
            precheck,
        )
        return WorkspaceContext(
            workspace_root=str(self._workspace_root),
            control_root=str(self._workspace_root),
            execution_root=str(self._execution_root),
            candidate_commit=candidate_commit,
            resolution_source=source,
            subject_project_id=project.project_id,
            subject=ContextProject(
                project_id=project.project_id,
                name=project.name,
                path=self._relative(project_path),
                stack=project.stack,
                phase=project.phase,
                source=project.source,
            ),
            control_project_id=control_id,
            control_pm_session=self._relative(control_session) if control_session else "",
            development_root=self._relative(development_root),
            runtime_root=runtime_relative,
            release_id=configured_release_id,
            configured_release_id=configured_release_id,
            effective_release_id=effective_release_id,
            runtime_load_path=runtime_load_path,
            runtime_fallback_reason=runtime_fallback_reason,
            read_set=tuple(read_set),
            evidence_id=evidence_id,
            conflicts=conflicts,
        )

    def _personal_mapping(self) -> WorkspaceProjectMapping | None:
        if self._registry_path != self._workspace_root / self._DEFAULT_REGISTRY:
            return None
        try:
            return personal_project_mapping(self._workspace_root)
        except (OSError, PersonalWorkspaceError) as error:
            raise WorkspaceContextError(str(error)) from error

    def _local_mappings(self, root_mapping: WorkspaceProjectMapping) -> tuple[WorkspaceProjectMapping, ...]:
        slot = personal_state_root(self._workspace_root)
        if slot is None:
            raise WorkspaceContextError("原工作空间的个人登记已改变。")
        try:
            return (root_mapping, *local_children(self._workspace_root, slot))
        except (OSError, ValueError, RuntimeError) as error:
            raise WorkspaceContextError(f"无法核验本地工程登记：{error}") from error

    def _registered_local_mapping(self, local: WorkspaceProjectMapping, requested: str) -> WorkspaceProjectMapping:
        if requested == local.project_id:
            return local
        slot = personal_state_root(self._workspace_root)
        if slot is None:
            raise WorkspaceContextError("原工作空间的个人登记已改变。")
        try:
            return read_local_project(self._workspace_root, slot, requested)
        except PersonalRegistrationAccessError:
            raise
        except PersonalWorkspaceError as error:
            raise WorkspaceContextError(str(error)) from error
        except (OSError, ValueError, RuntimeError) as error:
            raise WorkspaceContextError("无法核验所选个人工程登记，请核对原记录。") from error

    def _personal_context(self, mapping: WorkspaceProjectMapping, requested: str) -> WorkspaceContext:
        root = self._workspace_root
        state = personal_state_root(root)
        if state is None:
            raise WorkspaceContextError("个人工程登记已改变，请重新打开工程。")
        anchor = state / "identity.json"
        project_root = root / mapping.project_root
        known = self._scanner.try_identify_project(str(project_root))
        try:
            with personal_registration_access():
                registered_type = read_personal_business_type(state) if project_root == root else ""
                registered_stack = read_personal_stack(state) if project_root == root else ""
                evidence = [ContextEvidence(path=str(anchor), sha256=self._sha256(anchor))]
                if registered_type:
                    btype_path = business_type_registration_path(state)
                    evidence.append(ContextEvidence(path=str(btype_path), sha256=self._sha256(btype_path)))
                if registered_stack:
                    stack_path = stack_registration_path(state)
                    evidence.append(ContextEvidence(path=str(stack_path), sha256=self._sha256(stack_path)))
                if project_root != root:
                    member = local_registration_evidence(state, mapping.project_id)
                    evidence.append(ContextEvidence(path=str(member), sha256=self._sha256(member)))
        except PersonalRegistrationAccessError:
            raise
        except PersonalWorkspaceError as error:
            raise WorkspaceContextError(str(error)) from error
        except OSError as error:
            raise WorkspaceContextError("无法核验个人登记证据，请在工程中心核对原登记。") from error
        if registered_type and registered_stack:
            raise WorkspaceContextError(
                f"已登记业务类型 {registered_type} 与显式技术栈 {registered_stack} 互斥冲突，请核对原工程。"
            )
        if registered_type and known is not None and known.stack not in ("", "unknown"):
            raise WorkspaceContextError(
                f"已登记业务类型 {registered_type} 与工程原有技术栈 {known.stack} 冲突，请核对原工程。"
            )
        if registered_stack and known is not None and known.stack not in ("", "unknown"):
            if known.stack.strip().lower() != registered_stack:
                raise WorkspaceContextError(
                    f"已确认技术栈 {registered_stack} 与工程原有技术栈 {known.stack} 冲突，请核对原工程。"
                )
        resolved_stack = registered_stack or (known.stack if known and known.stack else "unknown")
        candidate = self._candidate_commit() if root != self._execution_root else ""
        identity = self._evidence_id(
            mapping.project_id, evidence, "", "", "", "", "", "", (),
            str(root), str(self._execution_root), candidate,
        )
        return WorkspaceContext(
            workspace_root=str(root), control_root=str(root), execution_root=str(self._execution_root),
            candidate_commit=candidate, resolution_source="explicit" if requested else "directory",
            subject_project_id=mapping.project_id,
            subject=ContextProject(
                project_id=mapping.project_id, name=known.name if known else project_root.name,
                path=mapping.project_root, source="personal-workspace",
                stack=resolved_stack,
                business_type=registered_type, phase=known.phase if known else "",
            ),
            development_root=mapping.development_root, read_set=tuple(evidence), evidence_id=identity,
        )

    def registered_project_path(self, project_id: str, *, registry_text: str | None = None) -> Path:
        """Verify a repair target independently of the business ledger and runtime release."""
        if registry_text is None:
            local = self._personal_mapping()
            if local is not None:
                return self._workspace_root / self._registered_local_mapping(local, project_id).project_root
        _, mappings = self._load_registry() if registry_text is None else self._parse_registry(registry_text)
        mapping = self._mapping_for_id(project_id, mappings)
        path, _ = self._project_from_mapping(mapping)
        if self._mapped_directory(mapping.development_root, "development_root") != path:
            raise WorkspaceContextError("维修目标与已登记开发目录不符")
        return path

    def active_project_mappings(self) -> tuple[WorkspaceProjectMapping, ...]:
        """The original workspace's declared projects, including its verified personal root."""
        local = self._personal_mapping()
        if local is not None:
            return self._local_mappings(local)
        _, mappings = self._load_registry()
        return tuple(mapping for mapping in mappings.values() if mapping.status != "deleted")

    def workspace_runtime_conflicts(self) -> tuple[str, ...]:
        """Roster changes and hook installation belong to the original workspace."""
        if self._execution_root != self._workspace_root:
            raise WorkspaceContextError("工作区操作须从原控制根办理，请重新打开登记的工作区。")
        mappings = self.active_project_mappings()
        if not mappings:
            raise WorkspaceContextError("工作区缺少有效工程登记。")
        conflicts: list[str] = []
        for mapping in mappings:
            context = self.resolve(project_id=mapping.project_id, start_path=self._workspace_root)
            conflicts.extend(f"{mapping.project_id}: {reason}" for reason in context.conflicts)
        return tuple(conflicts)

    def registered_project_ids(self, *, registry_text: str | None = None) -> tuple[str, ...]:
        """Read-only list of the project ids the Workspace Registry declares."""

        if registry_text is not None:
            return tuple(self._parse_registry(registry_text)[1])
        local = self._personal_mapping()
        return tuple(p.project_id for p in self._local_mappings(local)) if local is not None else tuple(self._load_registry()[1])

    def _load_registry(
        self, *, team_handoff: bool = False,
    ) -> tuple[WorkspaceRegistry, dict[str, WorkspaceProjectMapping]]:
        if not self._registry_path.is_file():
            recovery = (
                "请在原工作空间核对团队名册，再从工程中心重新复制入口。"
                if team_handoff else
                "（个人单工程请先运行 `auto-pm -w <工程目录> studio open` 绑定个人工作区，或在桌面端选择该工程目录）"
            )
            raise WorkspaceContextError(f"Workspace Registry 不存在: {self._relative(self._registry_path)}。{recovery}")
        return self._parse_registry(self._read_text(self._registry_path))

    @staticmethod
    def _parse_registry(text: str) -> tuple[WorkspaceRegistry, dict[str, WorkspaceProjectMapping]]:
        try:
            registry = WorkspaceRegistry.model_validate_json(text)
        except ValueError as error:
            raise WorkspaceContextError("Workspace Registry schema 无效") from error
        mappings: dict[str, WorkspaceProjectMapping] = {}
        for mapping in registry.projects:
            if mapping.project_id in mappings:
                raise WorkspaceContextError(
                    f"Workspace Registry 存在重复项目: {mapping.project_id}"
                )
            mappings[mapping.project_id] = mapping
        return registry, mappings

    @staticmethod
    def _mapping_for_id(
        project_id: str,
        mappings: dict[str, WorkspaceProjectMapping],
    ) -> WorkspaceProjectMapping:
        mapping = mappings.get(project_id)
        if mapping is None:
            raise WorkspaceContextError(
                f"项目未登记到 Workspace Registry: {project_id}。"
                f"处理：由用户或主执行在控制根登记（main.py project register {project_id}，可先加 --dry-run 预览），"
                "agent 请勿自行登记；登记表会留下未提交改动，提交后才能开 Run，否则 pm verify 会拒绝"
            )
        return mapping

    def _project_from_mapping(self, mapping: WorkspaceProjectMapping) -> tuple[Path, Any]:
        project_path = self._mapped_directory(mapping.project_root, "project_root")
        project = self._scanner.try_identify_project(str(project_path))
        if project is None:
            raise WorkspaceContextError(f"登记路径缺少项目锚点: {self._relative(project_path)}")
        if project.project_id != mapping.project_id:
            raise WorkspaceContextError(
                f"登记项目与目录锚点不一致: {mapping.project_id} != {project.project_id}"
            )
        return project_path, project

    def _project_for_directory(self, start_path: Path) -> tuple[Path, Any]:
        for path in self._ancestors_within_workspace(start_path):
            project = self._scanner.try_identify_project(str(path))
            if project is not None:
                return path, project
        raise WorkspaceContextError("调用目录未解析到项目；请提供项目编号或从项目目录执行命令")

    def _ancestors_within_workspace(self, start_path: Path) -> list[Path]:
        paths: list[Path] = []
        current = start_path
        while True:
            paths.append(current)
            if current == self._workspace_root:
                return paths
            current = current.parent

    def _control_mapping(
        self,
        mapping: WorkspaceProjectMapping,
        mappings: dict[str, WorkspaceProjectMapping],
    ) -> tuple[str, Path | None]:
        control_id = mapping.control_project_id.strip()
        control_session_value = mapping.control_pm_session.strip()
        if not control_id and not control_session_value:
            return "", None
        if not control_id or not control_session_value:
            raise WorkspaceContextError(
                "Workspace Registry 必须同时声明 control_project_id 与 control_pm_session"
            )
        if control_id not in mappings:
            raise WorkspaceContextError(f"控制项目未登记到 Workspace Registry: {control_id}")
        control_session = self._mapped_file(control_session_value, "control_pm_session")
        if control_session.stem != f"PM_SESSION_{control_id}":
            raise WorkspaceContextError("control_project_id 与 control_pm_session 不一致")
        return control_id, control_session

    def _mapped_directory(self, value: str, label: str) -> Path:
        path = self._mapped_path(value, label)
        if not path.is_dir():
            raise WorkspaceContextError(f"{label} 不存在或不是目录: {self._relative(path)}")
        return path

    def _optional_mapped_directory(self, value: str, label: str) -> Path | None:
        return self._mapped_directory(value, label) if value.strip() else None

    def _mapped_file(self, value: str, label: str) -> Path:
        path = self._mapped_path(value, label)
        if not path.is_file():
            raise WorkspaceContextError(f"{label} 不存在或不是文件: {self._relative(path)}")
        return path

    def _mapped_path(self, value: str, label: str) -> Path:
        candidate = Path(value.strip())
        if not value.strip() or candidate.is_absolute():
            raise WorkspaceContextError(f"{label} 必须是非空工作区相对路径")
        path = (self._workspace_root / candidate).resolve()
        self._require_workspace_path(path, label)
        return path

    def _release_pointer(self, runtime_root: Path | None) -> tuple[str, Path | None]:
        if runtime_root is None:
            return "", None
        pointer = runtime_root / "active_release.json"
        if not pointer.is_file():
            raise WorkspaceContextError(
                f"runtime_root 缺少 active_release.json: {self._relative(runtime_root)}"
            )
        try:
            data = json.loads(self._read_text(pointer))
        except json.JSONDecodeError as error:
            raise WorkspaceContextError("active_release.json 不是有效 JSON") from error
        release_id = data.get("release_id", "")
        if not isinstance(release_id, str) or not release_id.strip():
            raise WorkspaceContextError("active_release.json 缺少非空字符串 release_id")
        release_root = runtime_root / "releases" / release_id
        if not release_root.is_dir():
            raise WorkspaceContextError(f"active release 不存在: {self._relative(release_root)}")
        return release_id, pointer

    def _runtime_identity(
        self,
        runtime_root: Path | None,
        configured_release_id: str,
    ) -> tuple[str, str, str, Path | None]:
        """Derive the active package identity from the module already loaded by Python."""
        if runtime_root is None:
            return "", "", "", None
        try:
            package_file_value = self._package_file_provider()
        except Exception:
            return "", "", "loaded_package_file_unavailable", None
        if not isinstance(package_file_value, (str, Path)) or not str(package_file_value).strip():
            return "", "", "loaded_package_file_unavailable", None

        try:
            package_file = Path(package_file_value).resolve()
        except (OSError, ValueError):
            return "", "", "loaded_package_file_unavailable", None
        if not package_file.is_file():
            return "", "", "loaded_package_file_unavailable", None
        try:
            package_file.relative_to(self._execution_root)
        except ValueError:
            return "", "", "loaded_package_outside_workspace", None

        load_path = self._execution_relative(package_file)
        if self._execution_root != self._workspace_root:
            return "", load_path, "", package_file
        releases_root = (runtime_root / "releases").resolve()
        try:
            release_relative = package_file.relative_to(releases_root)
        except ValueError:
            return "", load_path, "loaded_package_outside_runtime_releases", package_file

        parts = release_relative.parts
        if len(parts) != 3 or parts[1:] != ("auto_pm", "__init__.py"):
            return "", load_path, "loaded_package_not_release_package", package_file
        effective_release_id = parts[0]
        if not effective_release_id:
            return "", load_path, "loaded_package_release_id_unavailable", package_file
        return effective_release_id, load_path, "", package_file

    @staticmethod
    def _runtime_conflicts(
        runtime_root: Path | None,
        configured_release_id: str,
        effective_release_id: str,
        runtime_fallback_reason: str,
        candidate_commit: str = "",
    ) -> tuple[str, ...]:
        if runtime_root is None:
            return ()
        if runtime_fallback_reason:
            return ("RUNTIME_IDENTITY_UNVERIFIED",)
        if candidate_commit:
            return () if not effective_release_id else ("RUNTIME_IDENTITY_DIVERGENCE",)
        if effective_release_id != configured_release_id:
            return ("RUNTIME_IDENTITY_DIVERGENCE",)
        return ()

    def _candidate_precheck_refusals(
        self, runtime_root: Path | None, configured_release_id: str, effective_release_id: str
    ) -> tuple[str, ...]:
        """Why the explicit ``--candidate-release`` may NOT lift the divergence (empty = every condition holds).

        D-157: a release that is installed but not switched to yet runs from ``releases/<id>`` while the pointer still names the
        old one, so the loaded id and the configured id differ by design.  Only a command that writes nothing but its own output
        folder (``gate run``) may ask for this, by name, and all four hold: the candidate is in the deployment manifest; its
        files match the manifest exactly; the code actually loaded IS that candidate; and the live (pointer) release is itself
        intact.  Anything else keeps the plain divergence refusal.
        """

        candidate = self._candidate_release_id
        if runtime_root is None:
            return ("RUNTIME_IDENTITY_CANDIDATE_NOT_ELIGIBLE: 没有 runtime_root",)
        refusals: list[str] = []
        try:
            manifest = json.loads(self._read_text(runtime_root / "deployment_manifest.json"))
            listed = isinstance(manifest.get("releases"), dict) and candidate in manifest["releases"]
        except (WorkspaceContextError, json.JSONDecodeError, AttributeError):
            listed = False
        if not listed:
            refusals.append(f"RUNTIME_IDENTITY_CANDIDATE_NOT_IN_MANIFEST: {candidate}")
        if effective_release_id != candidate:
            refusals.append(f"RUNTIME_IDENTITY_CANDIDATE_NOT_LOADED: 实际加载的是 {effective_release_id or '未知'}，不是 {candidate}")
        checker = self._exact_tree_checker or self._default_exact_tree_checker
        for label, release in (("CANDIDATE_TREE_MISMATCH", candidate), ("LIVE_RELEASE_NOT_INTACT", configured_release_id)):
            try:
                intact, detail = checker(runtime_root, release)
            except Exception as error:  # a checker that cannot run is a refusal, never a pass
                intact, detail = False, str(error)
            if not intact:
                refusals.append(f"RUNTIME_IDENTITY_{label}: {release}（{detail}）")
        return tuple(refusals)

    @staticmethod
    def _default_exact_tree_checker(base: Path, release_id: str) -> tuple[bool, str]:
        from auto_pm.application.core.release_deploy_check import exact_tree_ok

        return exact_tree_ok(base, release_id)

    @staticmethod
    def _loaded_package_file() -> str | None:
        package = sys.modules.get("auto_pm")
        module_file = getattr(package, "__file__", None) if package is not None else None
        return module_file if isinstance(module_file, str) else None

    def _read_set(self, *paths: Path | None) -> list[ContextEvidence]:
        unique: list[Path] = []
        for path in paths:
            if path is not None and path not in unique:
                unique.append(path)
        evidence: list[ContextEvidence] = []
        for path in unique:
            try:
                display_path = self._relative(path)
            except WorkspaceContextError:
                try:
                    display_path = "execution_root/" + path.resolve().relative_to(
                        self._execution_root
                    ).as_posix()
                except ValueError as error:
                    raise WorkspaceContextError("运行时证据不属于 control_root 或 execution_root") from error
            evidence.append(ContextEvidence(path=display_path, sha256=self._sha256(path)))
        return evidence

    def _execution_relative(self, path: Path) -> str:
        try:
            return path.resolve().relative_to(self._execution_root).as_posix()
        except ValueError:
            return str(path.resolve())

    def _candidate_commit(self) -> str:
        result = run_git_bounded_text(
            ["git", "-C", str(self._execution_root), "rev-parse", "--verify", "HEAD"],
            default_timeout=60.0,
            error_cls=WorkspaceContextError,
            where=self._execution_root,
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            raise WorkspaceContextError("execution_root 不能证明 Git candidate commit")
        value = result.stdout.strip()
        if len(value) != 40 or any(character not in "0123456789abcdef" for character in value):
            raise WorkspaceContextError("execution_root candidate commit 无效")
        return value

    def _anchor_file(self, project_path: Path) -> Path:
        for name in (".copier-answers.yml", ".plc.json"):
            candidate = project_path / name
            if candidate.is_file():
                return candidate
        sessions = [path for path in project_path.glob("PM_SESSION_*.md")
                    if ProjectScanner.is_pm_session_anchor(path.name) and path.is_file()]
        if len(sessions) == 1:
            return sessions[0]
        raise WorkspaceContextError(f"项目缺少唯一可验证锚点: {self._relative(project_path)}")

    @staticmethod
    def _sha256(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    @staticmethod
    def _evidence_id(
        project_id: str,
        read_set: list[ContextEvidence],
        control_id: str,
        runtime_root: str,
        configured_release_id: str,
        effective_release_id: str,
        runtime_load_path: str,
        runtime_fallback_reason: str,
        conflicts: tuple[str, ...],
        control_root: str = "",
        execution_root: str = "",
        candidate_commit: str = "",
        candidate_release_precheck: str = "",
    ) -> str:
        payload = {
            "project_id": project_id,
            "control_project_id": control_id,
            "runtime_root": runtime_root,
            "configured_release_id": configured_release_id,
            "effective_release_id": effective_release_id,
            "runtime_load_path": runtime_load_path,
            "runtime_fallback_reason": runtime_fallback_reason,
            "conflicts": conflicts,
            "control_root": control_root,
            "execution_root": execution_root,
            "candidate_commit": candidate_commit,
            "read_set": [entry.model_dump() for entry in read_set],
        }
        if candidate_release_precheck:  # only added when used, so every existing evidence id stays the same
            payload["candidate_release_precheck"] = candidate_release_precheck
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]
        return f"CTX-{digest.upper()}"

    @staticmethod
    def _read_text(path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            raise WorkspaceContextError(f"无法读取文件: {path}") from error

    def _require_workspace_path(self, path: Path, label: str) -> None:
        try:
            path.relative_to(self._workspace_root)
        except ValueError as error:
            raise WorkspaceContextError(f"{label}位于工作空间外，拒绝解析: {path}") from error

    def _relative(self, path: Path) -> str:
        self._require_workspace_path(path, "路径")
        return path.relative_to(self._workspace_root).as_posix()
