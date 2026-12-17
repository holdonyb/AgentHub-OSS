"""Explicit human resource authorization and durable execution delegation.

Space membership is a role ceiling, never a grant to every machine/project.
Delegations capture grant epochs so revoke/regrant cannot resurrect queued work.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
import json
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any

from fastapi import HTTPException
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session, load_only

from app.core.config import get_settings
from app.core.deps import Actor, ROLE_RANK
from app.core.json import dumps_json, loads_json
from app.models import (
    AgentSession, AgentTask, Job, ProjectGrant, ResourceAccessBootstrap, ResourceAccessDelegation,
    Space, SpaceMembership, User, Worker, WorkerGrant, WorkProject, WorkspaceBinding,
    WorkRun, WorkRunControl, WorkTaskHead, utcnow,
)

PROJECT_CAPABILITIES = frozenset({
    "project.read", "project.manage", "work.create", "work.dispatch", "work.review", "agent.use",
    "session.read", "session.input", "session.control", "file.read", "file.write", "file.download",
})
WORKER_CAPABILITIES = frozenset({
    "worker.read", "worker.execute", "worker.infer", "worker.manage", "session.read", "session.input",
    "session.control", "file.read", "file.write", "file.download",
    "worker.remote_view", "worker.remote_control", "worker.remote_unattended",
})
REMOTE_ADMIN_BACKFILL_CAPABILITIES = frozenset({
    "worker.remote_view", "worker.remote_control", "worker.remote_unattended",
})
INFERENCE_ONLY_CAPABILITIES = frozenset({"worker.read", "worker.infer", "worker.manage"})
INFERENCE_ONLY_CREATOR_CAPABILITIES = frozenset({"worker.read", "worker.manage"})
READ_ACTIONS = frozenset({"project.read", "worker.read", "session.read", "file.read", "file.download"})
SNAPSHOT_JOB_KINDS = frozenset({"workspace_snapshot_prepare", "workspace_snapshot_apply"})
RESERVED_JOB_KINDS = frozenset({"work_execute", "workspace_prepare", "workspace_verify", "assistant_inference"}) | SNAPSHOT_JOB_KINDS
WORKSPACE_ROOT_REQUIRED_JOB_KINDS = frozenset({
    "session_start",
    "session_fork",
    "workspace_snapshot_prepare",
    "workspace_snapshot_apply",
    "workspace_verify",
})
TARGET_SESSION_REQUIRED_JOB_KINDS = frozenset({
    "session_input",
    "send_input",
    "session_fork",
    "session_btw",
    "session_interrupt",
    "session_terminate",
    "session_control",
    "session_fast_state_refresh",
    "session_fast_toggle",
})


def _deny(message: str = "Resource access is not granted", *, status: int = 403):
    raise HTTPException(status_code=status, detail={"code": "RESOURCE_ACCESS_DENIED", "message": message})


def load_delegated_actor(db: Session, space_id: str, actor_id: str) -> Actor:
    user = db.get(User, actor_id, populate_existing=True)
    space = db.get(Space, space_id, populate_existing=True)
    membership = db.scalar(select(SpaceMembership).where(
        SpaceMembership.space_id == space_id, SpaceMembership.user_id == actor_id,
    ).execution_options(populate_existing=True))
    if user is None or not user.is_active or space is None or space.archived_at is not None or membership is None:
        _deny("The delegating member no longer has access")
    return Actor("user", actor_id, "delegated", user=user, space_id=space_id,
                 space_role=membership.role, space=space, space_membership=membership)


def _member(db: Session, actor: Actor, action: str) -> Actor:
    if actor.actor_type != "user" or not actor.space_id:
        _deny()
    current = load_delegated_actor(db, str(actor.space_id), actor.actor_id)
    rank = ROLE_RANK.get(current.space_role or "", 0)
    required = 10 if action in READ_ACTIONS else 20
    if action in {"worker.manage", "worker.remote_unattended"}:
        required = 30
    elif action in {"worker.remote_view", "worker.remote_control"}:
        required = 20
    if rank < required:
        _deny("Your current Space role does not permit this action")
    return current


def initialize_space_access(db: Session, space_id: str) -> ResourceAccessBootstrap:
    """Run once at migration/Space creation, never infer personal mode repeatedly."""
    marker = db.get(ResourceAccessBootstrap, space_id)
    if marker is not None:
        return marker
    members = db.execute(select(SpaceMembership, User).join(User, User.id == SpaceMembership.user_id)
                         .where(SpaceMembership.space_id == space_id)).all()
    if not members:
        # A new installation can register a Worker before its first owner.
        # Leave initialization pending until bootstrap_owner creates membership.
        return ResourceAccessBootstrap(space_id=space_id, legacy_owner_id=None)
    owner_id = None
    if len(members) == 1 and members[0][1].is_active and members[0][0].role in {"owner", "admin"}:
        owner_id = members[0][1].id
    marker = ResourceAccessBootstrap(space_id=space_id, legacy_owner_id=owner_id)
    db.add(marker)
    db.flush()
    if owner_id:
        for worker in db.scalars(select(Worker).where(Worker.space_id == space_id)):
            grant_worker_creator(db, worker, owner_id)
        for project in db.scalars(select(WorkProject).where(WorkProject.space_id == space_id)):
            grant_project_creator(db, project, owner_id)
    return marker


def bootstrap_resource_access(engine) -> None:
    with Session(engine) as db:
        flushed_changes = False
        for space_id in db.scalars(select(Space.space_id)).all():
            if db.get(ResourceAccessBootstrap, space_id) is not None:
                continue
            if db.scalar(select(SpaceMembership.id).where(SpaceMembership.space_id == space_id).limit(1)):
                initialize_space_access(db, space_id)
                if db.get(ResourceAccessBootstrap, space_id) is not None:
                    flushed_changes = True
        for grant, worker, membership in db.execute(
            select(WorkerGrant, Worker, SpaceMembership)
            .join(
                Worker,
                and_(
                    Worker.space_id == WorkerGrant.space_id,
                    Worker.worker_id == WorkerGrant.worker_id,
                ),
            )
            .join(
                SpaceMembership,
                and_(
                    SpaceMembership.space_id == WorkerGrant.space_id,
                    SpaceMembership.user_id == WorkerGrant.user_id,
                ),
            )
            .where(
                WorkerGrant.state == "active",
                SpaceMembership.role.in_(("owner", "admin")),
            )
        ):
            if inference_only_worker(worker):
                continue
            current_caps = set(loads_json(grant.capabilities_json, []))
            if not {"worker.manage", "worker.execute"}.issubset(current_caps):
                continue
            if not REMOTE_ADMIN_BACKFILL_CAPABILITIES.issubset(current_caps):
                grant.capabilities_json = dumps_json(sorted(current_caps | REMOTE_ADMIN_BACKFILL_CAPABILITIES))
        if flushed_changes or db.new or db.dirty or db.deleted:
            db.commit()


def grant_worker_creator(db: Session, worker: Worker, user_id: str | None) -> WorkerGrant | None:
    """Provision once for a real enrollment creator, never revive a revoked row."""
    if not user_id or not worker.space_id:
        return None
    try:
        creator = _member(db, load_delegated_actor(db, worker.space_id, user_id), "worker.execute")
    except HTTPException:
        return None
    existing = db.scalar(select(WorkerGrant).where(WorkerGrant.space_id == worker.space_id,
        WorkerGrant.worker_id == worker.worker_id, WorkerGrant.user_id == user_id))
    if existing is not None:
        return existing
    db.flush()
    if inference_only_worker(worker):
        initial_capabilities = INFERENCE_ONLY_CREATOR_CAPABILITIES
    else:
        rank = ROLE_RANK.get(creator.space_role or "", 0)
        initial_capabilities = (
            WORKER_CAPABILITIES
            if rank >= 30
            else (WORKER_CAPABILITIES - {"worker.remote_unattended"})
        )
    grant = WorkerGrant(space_id=worker.space_id, worker_id=worker.worker_id, user_id=user_id,
                        capabilities_json=dumps_json(sorted(initial_capabilities)), created_by=user_id)
    db.add(grant)
    db.flush()
    return grant


def grant_project_creator(db: Session, project: WorkProject, user_id: str) -> ProjectGrant | None:
    try:
        _member(db, load_delegated_actor(db, project.space_id, user_id), "work.create")
    except HTTPException:
        return None
    existing = db.scalar(select(ProjectGrant).where(ProjectGrant.space_id == project.space_id,
        ProjectGrant.project_id == project.project_id, ProjectGrant.user_id == user_id))
    if existing is not None:
        return existing
    db.flush()
    grant = ProjectGrant(space_id=project.space_id, project_id=project.project_id, user_id=user_id,
                         capabilities_json=dumps_json(sorted(PROJECT_CAPABILITIES)), created_by=user_id)
    db.add(grant)
    db.flush()
    return grant


def _capable(grant, action: str, *, inference_only: bool = False, now: datetime | None = None) -> bool:
    if grant is None or grant.state != "active":
        return False
    if getattr(grant, "expires_at", None) is not None and grant.expires_at <= (now or utcnow()):
        return False
    capabilities = loads_json(grant.capabilities_json, [])
    # Legacy project grants used work.* without a separate project.read bit.
    # Reading project metadata is implied by an explicit Work/project action.
    if action == "project.read":
        return bool(set(capabilities) & PROJECT_CAPABILITIES)
    if action == "worker.read":
        allowed = INFERENCE_ONLY_CAPABILITIES if inference_only else WORKER_CAPABILITIES
        return bool(set(capabilities) & allowed)
    if inference_only and action not in INFERENCE_ONLY_CAPABILITIES:
        return False
    return action in capabilities


def require_project_access(db: Session, actor: Actor, project_id: str, action: str = "work.dispatch") -> ProjectGrant:
    if action not in PROJECT_CAPABILITIES:
        _deny()
    _member(db, actor, action)
    project = db.scalar(select(WorkProject).where(WorkProject.space_id == actor.space_id,
                         WorkProject.project_id == project_id).execution_options(populate_existing=True))
    if project is None:
        _deny(status=404)
    grant = db.scalar(select(ProjectGrant).where(ProjectGrant.space_id == actor.space_id,
        ProjectGrant.project_id == project_id, ProjectGrant.user_id == actor.actor_id)
        .execution_options(populate_existing=True))
    if not _capable(grant, action):
        _deny(status=404 if action in READ_ACTIONS else 403)
    # Archived projects remain inspectable/manageable; dispatch and edits stop.
    if project.archived_at is not None and action not in READ_ACTIONS | {"project.manage"}:
        _deny("The project is archived")
    return grant


def _path_parts(value: str):
    is_forward_unc = (
        value.startswith("//")
        and not value.startswith("///")
        and bool(PureWindowsPath(value).drive)
    )
    windows = bool("\\" in value or (len(value) > 1 and value[1] == ":") or is_forward_unc)
    path = PureWindowsPath(value) if windows else PurePosixPath(value)
    if not path.is_absolute() or ".." in path.parts:
        _deny("Invalid workspace root")
    parts = tuple(part.casefold() for part in path.parts) if windows else path.parts
    return windows, parts


def _contains_root(parent: str, child: str) -> bool:
    p_windows, p = _path_parts(parent)
    c_windows, c = _path_parts(child)
    return p_windows == c_windows and c[:len(p)] == p


def worker_discovered_session_roots(db: Session, space_id: str | None, worker_id: str) -> list[str]:
    from app.privacy_deletion_models import SessionPrivacyTombstone

    if not space_id or not worker_id:
        return []
    rows = db.scalars(
        select(AgentSession.workspace_root)
        .where(
            AgentSession.space_id == space_id,
            AgentSession.worker_id == worker_id,
            AgentSession.workspace_root.is_not(None),
            AgentSession.workspace_root != "",
            ~AgentSession.session_id.in_(
                select(SessionPrivacyTombstone.session_id).where(
                    SessionPrivacyTombstone.space_id == space_id
                )
            ),
        )
        .distinct()
    ).all()
    return [r.strip() for r in rows if isinstance(r, str) and r.strip()]


def worker_effective_roots(db: Session, worker: Worker) -> list[str]:
    raw_roots = loads_json(worker.workspace_roots_json, [])
    configured = [r.strip() for r in raw_roots if isinstance(r, str) and r.strip()] if isinstance(raw_roots, list) else []
    if not configured:
        return []
    seen = set(configured)
    merged = list(configured)
    for root in worker_discovered_session_roots(db, worker.space_id, worker.worker_id):
        if root not in seen:
            seen.add(root)
            merged.append(root)
    return merged


def _worker_allows_workspace_root(
    worker: Worker,
    workspace_root: str,
    *,
    db: Session | None = None,
    extra_allowed_roots: Iterable[str] = (),
) -> bool:
    raw_roots = loads_json(worker.workspace_roots_json, [])
    if not isinstance(raw_roots, list):
        return True
    registered_roots = [root.strip() for root in raw_roots if isinstance(root, str) and root.strip()]
    if not registered_roots:
        return True
    for registered in registered_roots:
        try:
            if _contains_root(registered, workspace_root):
                return True
        except HTTPException:
            continue
    candidates = list(extra_allowed_roots)
    if not candidates and db is not None:
        candidates = worker_discovered_session_roots(db, worker.space_id, worker.worker_id)
    for discovered in candidates:
        try:
            if _contains_root(discovered, workspace_root):
                return True
        except HTTPException:
            continue
    return False


def extract_extra_workspace_dirs(controls: Mapping[str, Any] | None) -> list[str]:
    if controls is None:
        return []
    if not isinstance(controls, Mapping):
        _deny("Invalid session controls", status=400)
    raw = controls.get("extra_workspace_dirs")
    if raw is None:
        return []
    if not isinstance(raw, list):
        _deny("Invalid extra_workspace_dirs", status=400)
    cleaned: list[str] = []
    for item in raw:
        if (
            not isinstance(item, str)
            or not item.strip()
            or any(ch == "," or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in item)
        ):
            _deny("Invalid extra workspace directory", status=400)
        cleaned_item = item.strip()
        if cleaned_item.startswith("-"):
            _deny("Invalid extra workspace directory", status=400)
        cleaned.append(cleaned_item)
    return cleaned


def require_extra_workspace_dirs_access(
    db: Session,
    actor: Actor,
    worker_id: str | None,
    action: str,
    controls: Mapping[str, Any] | None,
) -> list[str]:
    extra_dirs = extract_extra_workspace_dirs(controls)
    if not extra_dirs:
        return []
    if not worker_id or not worker_id.strip():
        _deny("Worker is required when extra_workspace_dirs are specified", status=400)
    for extra_dir in extra_dirs:
        require_worker_access(db, actor, worker_id.strip(), action, extra_dir)
    return extra_dirs


def _bound_projects(db: Session, space_id: str, worker_id: str, root: str) -> list[str]:
    # Inactive bindings still protect their private roots from falling back to
    # Worker-wide access after unbinding. All overlapping projects must permit it.
    return sorted({row.project_id for row in db.scalars(select(WorkspaceBinding).where(
        WorkspaceBinding.space_id == space_id, WorkspaceBinding.worker_id == worker_id,
    )) if _contains_root(row.workspace_root, root) or _contains_root(root, row.workspace_root)})


def inference_only_worker(worker: Worker) -> bool:
    return (worker.worker_id in get_settings().inference_only_worker_ids
            or loads_json(worker.capabilities_json, {}).get("assistant_inference_only_v1") is True)


def require_worker_access(db: Session, actor: Actor, worker_id: str, action: str,
                          workspace_root: str | None = None) -> WorkerGrant:
    if action not in WORKER_CAPABILITIES:
        _deny()
    _member(db, actor, action)
    worker = db.scalar(select(Worker).where(Worker.space_id == actor.space_id, Worker.worker_id == worker_id))
    if worker is None:
        _deny(status=404)
    is_inference_only = inference_only_worker(worker)
    if is_inference_only and action not in INFERENCE_ONLY_CAPABILITIES:
        _deny("This worker only runs model inference", status=404 if action in READ_ACTIONS else 403)
    grant = db.scalar(select(WorkerGrant).where(WorkerGrant.space_id == actor.space_id,
        WorkerGrant.worker_id == worker_id, WorkerGrant.user_id == actor.actor_id)
        .execution_options(populate_existing=True))
    if not _capable(grant, action, inference_only=is_inference_only):
        _deny(status=404 if action in READ_ACTIONS else 403)
    if workspace_root:
        _path_parts(workspace_root)
        allow_discovered = action.startswith("session.")
        if not _worker_allows_workspace_root(worker, workspace_root, db=db if allow_discovered else None):
            _deny("Workspace root is not registered for this worker")
        project_action = "work.dispatch" if action == "worker.execute" else "project.read" if action == "worker.read" else action
        if project_action in PROJECT_CAPABILITIES:
            for project_id in _bound_projects(db, str(actor.space_id), worker_id, workspace_root):
                require_project_access(db, actor, project_id, project_action)
    return grant


def require_worker_inference(db: Session, actor: Actor, worker_id: str) -> tuple[WorkerGrant, str]:
    try:
        return require_worker_access(db, actor, worker_id, "worker.infer"), "worker.infer"
    except HTTPException as error:
        if error.status_code != 403:
            raise
        # Older installations granted execution on full Workers for native inference.
        # The execution permission is unavailable on inference-only Workers.
        return require_worker_access(db, actor, worker_id, "worker.execute"), "worker.execute"


def require_session_access(db: Session, actor: Actor, session_id: str,
                           action: str = "session.read") -> AgentSession:
    session = db.scalar(select(AgentSession).where(AgentSession.space_id == actor.space_id,
                                                   AgentSession.session_id == session_id))
    if session is None:
        _deny(status=404)
    if session.mode == "open_ingest" and not (session.worker_id or "").strip():
        if not action.startswith("session."):
            _deny(status=404 if action in READ_ACTIONS else 403)
        _member(db, actor, action)
    else:
        require_worker_access(db, actor, session.worker_id, action, session.workspace_root)
    from app.privacy_deletion import guard_session_content
    guard_session_content(db, actor.space_id, session_id, lock=action not in READ_ACTIONS)
    if session.session_role == "subagent" or session.parent_session_id:
        visited: set[str] = {session.session_id}
        current_parent_id = (session.parent_session_id or "").strip()
        depth = 0
        while current_parent_id:
            if current_parent_id in visited or depth >= 8:
                _deny(status=404 if action in READ_ACTIONS else 403)
            visited.add(current_parent_id)
            depth += 1
            ancestor = db.scalar(
                select(AgentSession).where(
                    AgentSession.space_id == actor.space_id,
                    AgentSession.session_id == current_parent_id,
                )
            )
            if ancestor is not None:
                if ancestor.mode == "open_ingest" and not (ancestor.worker_id or "").strip():
                    if not action.startswith("session."):
                        _deny(status=404 if action in READ_ACTIONS else 403)
                    _member(db, actor, action)
                else:
                    require_worker_access(db, actor, ancestor.worker_id, action, ancestor.workspace_root)
            guard_session_content(db, actor.space_id, current_parent_id, lock=False)
            if ancestor is None:
                break
            current_parent_id = (ancestor.parent_session_id or "").strip()
    return session


def visible_worker_ids(db: Session, actor: Actor, action: str = "worker.read") -> list[str]:
    _member(db, actor, action)
    visible: list[str] = []
    for grant, worker in db.execute(
        select(WorkerGrant, Worker)
        .join(Worker, and_(Worker.space_id == WorkerGrant.space_id, Worker.worker_id == WorkerGrant.worker_id))
        .where(WorkerGrant.space_id == actor.space_id, WorkerGrant.user_id == actor.actor_id)
    ):
        is_inference_only = inference_only_worker(worker)
        if is_inference_only and action not in INFERENCE_ONLY_CAPABILITIES:
            continue
        if _capable(grant, action, inference_only=is_inference_only):
            visible.append(grant.worker_id)
    return visible


def visible_project_ids(db: Session, actor: Actor, action: str = "project.read") -> list[str]:
    _member(db, actor, action)
    return [g.project_id for g in db.scalars(select(ProjectGrant).where(
        ProjectGrant.space_id == actor.space_id, ProjectGrant.user_id == actor.actor_id)) if _capable(g, action)]


class _PrefixTrieNode:
    __slots__ = ("is_terminal", "children")

    def __init__(self) -> None:
        self.is_terminal = False
        self.children: dict[str, _PrefixTrieNode] = {}


class _PathPrefixTrie:
    """Component-accurate path prefix lookup keyed by (is_windows, normalized_parts)."""

    __slots__ = ("exact", "roots")

    def __init__(self) -> None:
        self.exact: set[tuple[bool, tuple[str, ...]]] = set()
        self.roots: dict[bool, _PrefixTrieNode] = {}

    def add(self, key: tuple[bool, tuple[str, ...]]) -> None:
        self.exact.add(key)
        win, parts = key
        node = self.roots.get(win)
        if node is None:
            node = _PrefixTrieNode()
            self.roots[win] = node
        for part in parts:
            if node.is_terminal:
                return
            child = node.children.get(part)
            if child is None:
                child = _PrefixTrieNode()
                node.children[part] = child
            node = child
        node.is_terminal = True

    def contains_ancestor_or_equal(self, key: tuple[bool, tuple[str, ...]]) -> bool:
        if key in self.exact:
            return True
        win, parts = key
        node = self.roots.get(win)
        if node is None:
            return False
        if node.is_terminal:
            return True
        for part in parts:
            node = node.children.get(part)
            if node is None:
                return False
            if node.is_terminal:
                return True
        return node.is_terminal


class _BindingTrieNode:
    __slots__ = ("terminal_projects", "subtree_projects", "children")

    def __init__(self) -> None:
        self.terminal_projects: set[str] = set()
        self.subtree_projects: set[str] = set()
        self.children: dict[str, _BindingTrieNode] = {}


class _BindingOverlapTrie:
    """Component-accurate ancestor-or-descendant overlap lookup for WorkspaceBindings."""

    __slots__ = ("roots",)

    def __init__(self) -> None:
        self.roots: dict[bool, _BindingTrieNode] = {}

    def add(self, project_id: str, key: tuple[bool, tuple[str, ...]]) -> None:
        win, parts = key
        node = self.roots.get(win)
        if node is None:
            node = _BindingTrieNode()
            self.roots[win] = node
        node.subtree_projects.add(project_id)
        for part in parts:
            child = node.children.get(part)
            if child is None:
                child = _BindingTrieNode()
                node.children[part] = child
            node = child
            node.subtree_projects.add(project_id)
        node.terminal_projects.add(project_id)

    def overlapping_projects(self, key: tuple[bool, tuple[str, ...]]) -> set[str]:
        win, parts = key
        node = self.roots.get(win)
        if node is None:
            return set()
        matched: set[str] = set()
        if node.terminal_projects:
            matched.update(node.terminal_projects)
        for part in parts:
            node = node.children.get(part)
            if node is None:
                return matched
            if node.terminal_projects:
                matched.update(node.terminal_projects)
        if node.subtree_projects:
            matched.update(node.subtree_projects)
        return matched


class _ListingAccessSnapshot:
    """Request-local authorization snapshot for read listings.

    Never shared across requests or used for mutations. Preserves live membership,
    worker/project grant expiry, inference-only capability isolation, and inactive
    workspace-binding root protection identically to per-row checks.
    """

    def __init__(
        self,
        db: Session,
        actor: Actor,
        base_action: str = "worker.read",
        *,
        now: datetime | None = None,
        _verified_in_snapshot: bool = False,
    ):
        self.db = db
        self.actor = actor
        self.space_id = str(actor.space_id)
        self.now = now
        if _verified_in_snapshot:
            if (
                actor.actor_type != "user"
                or not actor.space_id
                or actor.user is None
                or not actor.user.is_active
                or actor.space is None
                or actor.space.archived_at is not None
                or actor.space_membership is None
            ):
                _deny("The delegating member no longer has access")
            self._member_actor = actor
            self._check_role_for_action(base_action)
        else:
            self._member_actor = _member(db, actor, base_action)
        self._checked_actions: set[str] = {base_action}
        self._parts_cache: dict[str, tuple[bool, tuple[str, ...]] | None] = {}
        self._project_cache: dict[tuple[str, str], bool] = {}
        self._worker_base_cache: dict[tuple[str, str], bool] = {}
        self._root_cache: dict[tuple[str, str, str | None], bool] = {}

        self._workers: dict[str, tuple[Worker, WorkerGrant]] = {}
        self._worker_raw_roots: dict[str, list[str]] = {}
        self._worker_unrestricted_roots: dict[str, bool] = {}
        self._worker_registered_tries: dict[str, _PathPrefixTrie] = {}
        for grant, worker in db.execute(
            select(WorkerGrant, Worker)
            .join(Worker, and_(Worker.space_id == WorkerGrant.space_id, Worker.worker_id == WorkerGrant.worker_id))
            .where(WorkerGrant.space_id == actor.space_id, WorkerGrant.user_id == actor.actor_id)
        ):
            wid = worker.worker_id
            self._workers[wid] = (worker, grant)
            raw_roots = loads_json(worker.workspace_roots_json, [])
            if not isinstance(raw_roots, list):
                self._worker_unrestricted_roots[wid] = True
            else:
                reg_roots = [r.strip() for r in raw_roots if isinstance(r, str) and r.strip()]
                if not reg_roots:
                    self._worker_unrestricted_roots[wid] = True
                else:
                    self._worker_unrestricted_roots[wid] = False
                    self._worker_raw_roots[wid] = reg_roots

        self._projects_loaded = False
        self._project_scalars: dict[str, tuple[str, str, datetime | None]] = {}
        self._project_versions: dict[str, int] = {}

        self._bindings_loaded = False
        self._bindings_by_worker: dict[str, list[tuple[str, str]]] = {}
        self._binding_rows: list[tuple[str, str, str, str]] = []
        self._binding_tries_by_worker: dict[str, _BindingOverlapTrie] = {}
        self._worker_has_invalid_binding: set[str] = set()
        self._session_roots_loaded = False
        self._session_roots_by_worker: dict[str, list[str]] = {}
        self._discovered_tries_by_worker: dict[str, _PathPrefixTrie] = {}

    def _ensure_worker_registered_trie(self, wid: str) -> _PathPrefixTrie | None:
        trie = self._worker_registered_tries.get(wid)
        if trie is not None:
            return trie
        reg_roots = self._worker_raw_roots.get(wid)
        if not reg_roots:
            return None
        trie = _PathPrefixTrie()
        for reg in reg_roots:
            norm = self._normalized_parts(reg)
            if norm is not None:
                trie.add(norm)
        self._worker_registered_tries[wid] = trie
        return trie

    def _ensure_projects_loaded(self) -> None:
        if self._projects_loaded:
            return
        self._projects_loaded = True
        for project_id, state, capabilities_json, archived_at, version in self.db.execute(
            select(
                ProjectGrant.project_id,
                ProjectGrant.state,
                ProjectGrant.capabilities_json,
                WorkProject.archived_at,
                ProjectGrant.version,
            )
            .join(
                WorkProject,
                and_(
                    WorkProject.space_id == ProjectGrant.space_id,
                    WorkProject.project_id == ProjectGrant.project_id,
                ),
            )
            .where(
                ProjectGrant.space_id == self.actor.space_id,
                ProjectGrant.user_id == self.actor.actor_id,
            )
        ):
            self._project_scalars[project_id] = (
                state,
                capabilities_json,
                archived_at,
            )
            self._project_versions[project_id] = int(version or 1)

    @property
    def _projects(self) -> dict[str, tuple[str, str, datetime | None]]:
        self._ensure_projects_loaded()
        return self._project_scalars

    def _ensure_bindings_loaded(self) -> None:
        if self._bindings_loaded:
            return
        self._bindings_loaded = True
        if not self._workers:
            return
        worker_keys = list(self._workers.keys())
        for worker_id, project_id, workspace_root, state in self.db.execute(
            select(
                WorkspaceBinding.worker_id,
                WorkspaceBinding.project_id,
                WorkspaceBinding.workspace_root,
                WorkspaceBinding.state,
            )
            .where(
                WorkspaceBinding.space_id == self.actor.space_id,
                WorkspaceBinding.worker_id.in_(worker_keys),
            )
        ):
            self._bindings_by_worker.setdefault(worker_id, []).append((project_id, workspace_root))
            self._binding_rows.append((worker_id, project_id, workspace_root, state))
            norm_bound = self._normalized_parts(workspace_root) if isinstance(workspace_root, str) else None
            if norm_bound is None:
                self._worker_has_invalid_binding.add(worker_id)
            else:
                btrie = self._binding_tries_by_worker.get(worker_id)
                if btrie is None:
                    btrie = _BindingOverlapTrie()
                    self._binding_tries_by_worker[worker_id] = btrie
                btrie.add(project_id, norm_bound)

    def _normalized_parts(self, raw_path: str) -> tuple[bool, tuple[str, ...]] | None:
        if raw_path in self._parts_cache:
            return self._parts_cache[raw_path]
        try:
            parsed = _path_parts(raw_path)
        except HTTPException:
            parsed = None
        self._parts_cache[raw_path] = parsed
        return parsed

    def seed_session_roots_from_rows(
        self,
        session_rows: Iterable[tuple[Any, ...]],
        tombstoned_ids: set[str],
    ) -> None:
        if self._session_roots_loaded:
            return
        self._session_roots_loaded = True
        if not self._workers:
            return
        seen_per_worker: dict[str, set[str]] = {}
        for row in session_rows:
            sid, wid, s_root = row[0], row[1], row[2]
            if sid in tombstoned_ids or wid not in self._workers:
                continue
            if self._worker_unrestricted_roots.get(wid, True):
                continue
            if not isinstance(s_root, str):
                continue
            cleaned = s_root.strip()
            if not cleaned:
                continue
            worker_seen = seen_per_worker.setdefault(wid, set())
            if cleaned in worker_seen:
                continue
            worker_seen.add(cleaned)
            self._session_roots_by_worker.setdefault(wid, []).append(cleaned)
            norm = self._normalized_parts(cleaned)
            if norm is not None:
                dtrie = self._discovered_tries_by_worker.get(wid)
                if dtrie is None:
                    dtrie = _PathPrefixTrie()
                    self._discovered_tries_by_worker[wid] = dtrie
                dtrie.add(norm)

    def _ensure_session_roots_loaded(self) -> None:
        if self._session_roots_loaded:
            return
        self._session_roots_loaded = True
        restricted_worker_keys = [
            wid for wid in self._workers if not self._worker_unrestricted_roots.get(wid, True)
        ]
        if not restricted_worker_keys:
            return
        from app.privacy_deletion_models import SessionPrivacyTombstone

        for worker_id, s_root in self.db.execute(
            select(AgentSession.worker_id, AgentSession.workspace_root)
            .where(
                AgentSession.space_id == self.actor.space_id,
                AgentSession.worker_id.in_(restricted_worker_keys),
                AgentSession.workspace_root.is_not(None),
                AgentSession.workspace_root != "",
                ~AgentSession.session_id.in_(
                    select(SessionPrivacyTombstone.session_id).where(
                        SessionPrivacyTombstone.space_id == self.actor.space_id
                    )
                ),
            )
            .distinct()
        ):
            if isinstance(s_root, str) and s_root.strip():
                cleaned = s_root.strip()
                self._session_roots_by_worker.setdefault(worker_id, []).append(cleaned)
                norm = self._normalized_parts(cleaned)
                if norm is not None:
                    dtrie = self._discovered_tries_by_worker.get(worker_id)
                    if dtrie is None:
                        dtrie = _PathPrefixTrie()
                        self._discovered_tries_by_worker[worker_id] = dtrie
                    dtrie.add(norm)

    def _check_role_for_action(self, action: str) -> None:
        rank = ROLE_RANK.get(self._member_actor.space_role or "", 0)
        required = 10 if action in READ_ACTIONS else 20
        if action in {"worker.manage", "worker.remote_unattended"}:
            required = 30
        elif action in {"worker.remote_view", "worker.remote_control"}:
            required = 20
        if rank < required:
            _deny("Your current Space role does not permit this action")

    def _ensure_action_role(self, action: str) -> None:
        if action not in self._checked_actions:
            self._check_role_for_action(action)
            self._checked_actions.add(action)

    def visible_worker_ids(self, action: str = "worker.read") -> list[str]:
        self._ensure_action_role(action)
        visible: list[str] = []
        for worker_id, (worker, grant) in self._workers.items():
            is_inf = inference_only_worker(worker)
            if is_inf and action not in INFERENCE_ONLY_CAPABILITIES:
                continue
            if _capable(grant, action, inference_only=is_inf, now=self.now):
                visible.append(worker_id)
        return visible

    def project_allowed(self, project_id: str, action: str = "project.read") -> bool:
        pkey = (project_id, action)
        if pkey in self._project_cache:
            return self._project_cache[pkey]
        allowed = self._compute_project_allowed(project_id, action)
        self._project_cache[pkey] = allowed
        return allowed

    def _compute_project_allowed(self, project_id: str, action: str) -> bool:
        if action not in PROJECT_CAPABILITIES:
            return False
        try:
            self._ensure_action_role(action)
        except HTTPException:
            return False
        self._ensure_projects_loaded()
        entry = self._project_scalars.get(project_id)
        if entry is None:
            return False
        state, capabilities_json, archived_at = entry
        if state != "active":
            return False
        capabilities = loads_json(capabilities_json, [])
        if action == "project.read":
            if not (set(capabilities) & PROJECT_CAPABILITIES):
                return False
        elif action not in capabilities:
            return False
        if archived_at is not None and action not in READ_ACTIONS | {"project.manage"}:
            return False
        return True

    def worker_inference_allowed(self, worker_id: str) -> bool:
        return self.worker_allowed(worker_id, "worker.infer") or self.worker_allowed(worker_id, "worker.execute")

    def _worker_base_allowed(self, worker_id: str, action: str) -> bool:
        bkey = (worker_id, action)
        if bkey in self._worker_base_cache:
            return self._worker_base_cache[bkey]
        if action not in WORKER_CAPABILITIES:
            self._worker_base_cache[bkey] = False
            return False
        try:
            self._ensure_action_role(action)
        except HTTPException:
            self._worker_base_cache[bkey] = False
            return False
        entry = self._workers.get(worker_id)
        if entry is None:
            self._worker_base_cache[bkey] = False
            return False
        worker, grant = entry
        is_inf = inference_only_worker(worker)
        if is_inf and action not in INFERENCE_ONLY_CAPABILITIES:
            self._worker_base_cache[bkey] = False
            return False
        ok = _capable(grant, action, inference_only=is_inf, now=self.now)
        self._worker_base_cache[bkey] = ok
        return ok

    def worker_allowed(self, worker_id: str, action: str, workspace_root: str | None = None) -> bool:
        cache_key = (worker_id, action, workspace_root)
        if cache_key in self._root_cache:
            return self._root_cache[cache_key]
        allowed = self._compute_worker_allowed(worker_id, action, workspace_root)
        self._root_cache[cache_key] = allowed
        return allowed

    def _compute_worker_allowed(self, worker_id: str, action: str, workspace_root: str | None) -> bool:
        if not self._worker_base_allowed(worker_id, action):
            return False
        if workspace_root:
            ws_norm = self._normalized_parts(workspace_root)
            if ws_norm is None:
                return False
            if not self._worker_unrestricted_roots.get(worker_id, True):
                reg_trie = self._ensure_worker_registered_trie(worker_id)
                in_reg = reg_trie is not None and reg_trie.contains_ancestor_or_equal(ws_norm)
                if not in_reg:
                    if not action.startswith("session."):
                        return False
                    self._ensure_session_roots_loaded()
                    disc_trie = self._discovered_tries_by_worker.get(worker_id)
                    if disc_trie is None or not disc_trie.contains_ancestor_or_equal(ws_norm):
                        return False
            project_action = "work.dispatch" if action == "worker.execute" else "project.read" if action == "worker.read" else action
            if project_action in PROJECT_CAPABILITIES:
                self._ensure_bindings_loaded()
                if worker_id in self._worker_has_invalid_binding:
                    return False
                btrie = self._binding_tries_by_worker.get(worker_id)
                if btrie is not None:
                    for project_id in btrie.overlapping_projects(ws_norm):
                        if not self.project_allowed(project_id, project_action):
                            return False
        return True


def _authorized_session_scope(
    db: Session,
    actor: Actor,
    action: str = "session.read",
    *,
    snapshot: _ListingAccessSnapshot | None = None,
) -> tuple[list[str], bool]:
    from app.privacy_deletion_models import SessionPrivacyTombstone
    snap = snapshot or _ListingAccessSnapshot(db, actor, action)
    worker_ids = set(snap.visible_worker_ids(action))
    allow_open_ingest = action.startswith("session.")
    if allow_open_ingest:
        try:
            snap._ensure_action_role(action)
        except HTTPException:
            allow_open_ingest = False
    if not worker_ids and not allow_open_ingest:
        return [], False
    tombstoned_ids = set(
        db.scalars(
            select(SessionPrivacyTombstone.session_id).where(
                SessionPrivacyTombstone.space_id == actor.space_id
            )
        ).all()
    )
    rows = db.execute(
        select(
            AgentSession.session_id,
            AgentSession.worker_id,
            AgentSession.workspace_root,
            AgentSession.mode,
            AgentSession.session_role,
            AgentSession.parent_session_id,
        ).where(AgentSession.space_id == actor.space_id)
    ).all()
    if not rows:
        return [], True
    if action.startswith("session."):
        snap.seed_session_roots_from_rows(rows, tombstoned_ids)

    wid_root_cache: dict[tuple[str, str | None], bool] = {}
    has_subagents = any(r[4] == "subagent" or r[5] for r in rows)
    by_id = {row[0]: row for row in rows} if has_subagents else {}

    def _row_allowed(row_tuple) -> bool:
        sid, wid, root, mode, _srole, _pid = row_tuple
        if sid in tombstoned_ids:
            return False
        if mode == "open_ingest" and not (wid or "").strip():
            return allow_open_ingest
        if wid not in worker_ids:
            return False
        wr_key = (wid, root)
        allowed = wid_root_cache.get(wr_key)
        if allowed is None:
            allowed = snap.worker_allowed(wid, action, root)
            wid_root_cache[wr_key] = allowed
        return allowed

    ids: list[str] = []
    for row_tuple in rows:
        session_id, _worker_id, _root, _mode, session_role, parent_session_id = row_tuple
        if not _row_allowed(row_tuple):
            continue
        if session_role == "subagent" or parent_session_id:
            ancestors_ok = True
            visited: set[str] = {session_id}
            current_parent_id = (parent_session_id or "").strip()
            depth = 0
            while current_parent_id:
                if current_parent_id in visited or depth >= 8:
                    ancestors_ok = False
                    break
                visited.add(current_parent_id)
                depth += 1
                if current_parent_id in tombstoned_ids:
                    ancestors_ok = False
                    break
                ancestor_row = by_id.get(current_parent_id)
                if ancestor_row is None:
                    break
                if not _row_allowed(ancestor_row):
                    ancestors_ok = False
                    break
                current_parent_id = (ancestor_row[5] or "").strip()
            if not ancestors_ok:
                continue
        ids.append(session_id)
    all_space_authorized = (not tombstoned_ids) and (len(ids) == len(rows))
    return ids, all_space_authorized


def _authorized_session_ids(
    db: Session,
    actor: Actor,
    action: str = "session.read",
    *,
    snapshot: _ListingAccessSnapshot | None = None,
) -> list[str]:
    ids, _ = _authorized_session_scope(db, actor, action, snapshot=snapshot)
    return ids


def filter_sessions_query(db: Session, actor: Actor, query, action: str = "session.read"):
    ids, all_space_authorized = _authorized_session_scope(db, actor, action)
    if not ids:
        return query.filter(AgentSession.space_id == actor.space_id, AgentSession.session_id.in_([]))
    if all_space_authorized:
        return query.filter(AgentSession.space_id == actor.space_id)
    return query.filter(AgentSession.space_id == actor.space_id, AgentSession.session_id.in_(ids))


def _epoch(grant, action: str) -> dict:
    is_worker = isinstance(grant, WorkerGrant)
    return {"kind": "worker" if is_worker else "project", "grant_id":
            grant.worker_grant_id if is_worker else grant.project_grant_id,
            "resource_id": grant.worker_id if is_worker else grant.project_id,
            "action": action, "version": grant.version}


def visible_session_ids(
    db: Session,
    actor: Actor,
    action: str = "session.read",
    *,
    _snapshot: _ListingAccessSnapshot | None = None,
) -> list[str]:
    return _authorized_session_ids(db, actor, action, snapshot=_snapshot)


class _JobListingAccess:
    """Read decisions scoped to one listing, never shared with writes or later requests."""

    def __init__(
        self,
        db: Session,
        actor: Actor,
        session_ids: set[str] | None = None,
        *,
        snapshot: _ListingAccessSnapshot | None = None,
    ):
        self.db, self.actor = db, actor
        self.snapshot = snapshot or _ListingAccessSnapshot(db, actor, "worker.read")
        self.sessions = session_ids
        self.decisions: dict[tuple, bool] = {}
        self.run_projects: dict[str, str | None] = {}

    def session(self, session_id: str):
        if self.sessions is None:
            self.sessions = set(_authorized_session_ids(self.db, self.actor, "session.read", snapshot=self.snapshot))
        if session_id not in self.sessions:
            _deny(status=404)

    def check(self, function, *args):
        if function is require_worker_access:
            worker_id, action = args[0], args[1]
            root = args[2] if len(args) > 2 else None
            if not self.snapshot.worker_allowed(worker_id, action, root):
                _deny(status=404)
            return
        if function is require_project_access:
            project_id, action = args[0], args[1]
            if not self.snapshot.project_allowed(project_id, action):
                _deny(status=404)
            return
        if function is require_worker_inference:
            if not self.snapshot.worker_inference_allowed(args[0]):
                _deny(status=404)
            return
        key = (function, *args)
        if key not in self.decisions:
            try:
                function(self.db, self.actor, *args)
                self.decisions[key] = True
            except HTTPException:
                self.decisions[key] = False
        if not self.decisions[key]:
            _deny(status=404)

    def run_project(self, run_id: str | None) -> str | None:
        if not run_id:
            return None
        if run_id not in self.run_projects:
            self.run_projects[run_id] = self.db.scalar(select(WorkRun.project_id).where(
                WorkRun.space_id == self.actor.space_id,
                WorkRun.run_id == run_id,
            ))
        return self.run_projects[run_id]


def _exceeds_json_container_depth(raw: str, max_depth: int = 64) -> bool:
    depth = 0
    in_str = False
    i = 0
    n = len(raw)
    while i < n:
        if in_str:
            q = raw.find('"', i)
            bs = raw.find("\\", i)
            if q == -1 and bs == -1:
                break
            if bs != -1 and (q == -1 or bs < q):
                i = bs + 2
            else:
                in_str = False
                i = q + 1
        else:
            ch = raw[i]
            if ch == '"':
                in_str = True
            elif ch == "{" or ch == "[":
                depth += 1
                if depth > max_depth:
                    return True
            elif ch == "}" or ch == "]":
                if depth > 0:
                    depth -= 1
            i += 1
    return False


def _load_job_payload_object_or_deny(
    raw: str | None,
    *,
    max_depth: int = 64,
) -> dict[str, Any]:
    if raw in (None, ""):
        return {}
    if "\x00" in raw or _exceeds_json_container_depth(raw, max_depth):
        _deny(status=404)
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    except (ValueError, RecursionError):
        _deny(status=404)
    if not isinstance(parsed, dict):
        return {}
    return parsed


def payload_handoff_truthy_py(
    raw: str | None,
    *,
    max_depth: int = 64,
) -> bool:
    try:
        obj = _load_job_payload_object_or_deny(raw, max_depth=max_depth)
    except HTTPException:
        return False
    return bool(obj.get("handoff_authorization"))


def require_job_access(db: Session, actor: Actor, job: Job, *, write: bool = False,
                       _listing: _JobListingAccess | None = None) -> None:
    if _listing is not None and write:
        raise ValueError("Listing decisions cannot authorize writes")
    def check(function, *args):
        if _listing is None:
            return function(db, actor, *args)
        return _listing.check(function, *args)

    if job.space_id != actor.space_id or not job.worker_id:
        _deny(status=404)
    if job.worker_id == "open-connector":
        if not job.target_session_id:
            _deny(status=404)
        if _listing is None:
            require_session_access(db, actor, job.target_session_id, "session.control" if write else "session.read")
        else:
            _listing.session(job.target_session_id)
        return
    if job.kind == "assistant_inference":
        if job.created_by != actor.actor_id:
            _deny(status=404)
        check(require_worker_inference, job.worker_id)
        return
    parsed_payload = _load_job_payload_object_or_deny(job.payload_json)
    if job.kind == "session_fork" and parsed_payload.get("handoff_authorization"):
        # Explicit handoffs can contain the sender's private model context.
        if job.created_by != actor.actor_id:
            _deny(status=404)
        from app.session_handoff import revalidate_handoff
        try:
            revalidate_handoff(db, actor, job)
        except HTTPException:
            _deny(status=404)
    if job.target_session_id:
        if _listing is None:
            require_session_access(db, actor, job.target_session_id, "session.control" if write else "session.read")
        else:
            _listing.session(job.target_session_id)
    read_action = "file.read" if job.kind.startswith("file_") else "worker.manage" if job.kind.startswith("provider_") else "session.read"
    raw_payload_root = parsed_payload.get("workspace_root")
    effective_root = job.workspace_root or (
        raw_payload_root.strip() if isinstance(raw_payload_root, str) and raw_payload_root.strip() else None
    )
    raw_payload_sid = parsed_payload.get("target_session_id") or parsed_payload.get("session_id")
    effective_sid = job.target_session_id or (
        raw_payload_sid.strip() if isinstance(raw_payload_sid, str) and raw_payload_sid.strip() else None
    )
    raw_source_sid = parsed_payload.get("source_session_id")
    if raw_source_sid is not None:
        if not isinstance(raw_source_sid, str) or not raw_source_sid.strip() or raw_source_sid.strip() != effective_sid:
            _deny(status=404 if _listing is not None else 403)
    if effective_sid and not job.target_session_id:
        if _listing is None:
            require_session_access(db, actor, effective_sid, "session.control" if write else "session.read")
        else:
            _listing.session(effective_sid)
    check(require_worker_access, job.worker_id, "worker.execute" if write else read_action, effective_root)
    if "extra_workspace_dirs" in (job.payload_json or ""):
        controls = parsed_payload.get("controls")
        for extra_dir in extract_extra_workspace_dirs(controls if isinstance(controls, Mapping) else None):
            check(require_worker_access, job.worker_id, "worker.execute" if write else read_action, extra_dir)
    # Payloads/results may contain file bytes or project data; target Worker
    # metadata permission alone is insufficient to reveal these contents.
    if job.kind.startswith("file_"):
        check(require_worker_access, job.worker_id, "file.write" if write else "file.read", effective_root)
    execution = parsed_payload.get("work_execution") if "work_execution" in (job.payload_json or "") else None
    if isinstance(execution, dict):
        if _listing is not None:
            project_id = _listing.run_project(execution.get("run_id"))
        else:
            run = db.scalar(select(WorkRun).where(WorkRun.space_id == actor.space_id,
                                                  WorkRun.run_id == execution.get("run_id")))
            project_id = run.project_id if run is not None else None
        if project_id is None:
            _deny(status=404)
        check(require_project_access, project_id, "work.dispatch" if write else "project.read")


def filter_jobs_query(
    db: Session,
    actor: Actor,
    query,
    *,
    _session_ids: set[str] | None = None,
    _snapshot: _ListingAccessSnapshot | None = None,
    target_session_id: str | None = None,
    limit: int | None = None,
    order_by=None,
):
    snap = _snapshot or _ListingAccessSnapshot(db, actor, "worker.read")
    worker_ids = snap.visible_worker_ids("worker.read")
    if not worker_ids:
        return query.filter(Job.space_id == actor.space_id, Job.job_id.in_([]))
    listing = _JobListingAccess(db, actor, _session_ids, snapshot=snap)
    stmt = select(
        Job.space_id,
        Job.job_id,
        Job.worker_id,
        Job.kind,
        Job.target_session_id,
        Job.workspace_root,
        Job.payload_json,
        Job.created_by,
    ).where(
        Job.space_id == actor.space_id,
        Job.worker_id.in_(worker_ids),
    )
    if target_session_id is not None:
        stmt = stmt.where(Job.target_session_id == target_session_id)
    if order_by is not None:
        stmt = stmt.order_by(*order_by)
    ids: list[str] = []
    # Stream bounded scalar rows (zero ORM InstanceState cycles); stop early once `limit` authorized jobs are gathered.
    batch_size = max(16, min((limit or 64) * 2, 200))
    stream = db.execute(stmt.execution_options(yield_per=batch_size))
    try:
        for job_row in stream:
            try:
                require_job_access(db, actor, job_row, _listing=listing)
                ids.append(job_row.job_id)
                if limit is not None and len(ids) >= limit:
                    break
            except HTTPException:
                pass
    finally:
        stream.close()
    return query.filter(Job.space_id == actor.space_id, Job.job_id.in_(ids))


def require_task_access(db: Session, actor: Actor, task: AgentTask, *, write: bool = False):
    if task.space_id != actor.space_id:
        _deny(status=404)
    head = db.scalar(select(WorkTaskHead).where(WorkTaskHead.space_id == actor.space_id,
                                              WorkTaskHead.task_id == task.task_id))
    if head:
        require_project_access(db, actor, head.project_id, "work.review" if write else "project.read")
    if task.target_worker_id:
        require_worker_access(db, actor, task.target_worker_id, "worker.execute" if write else "session.read", task.workspace_root)
    elif head is None and task.created_by != actor.actor_id:
        _deny(status=404)


def filter_tasks_query(db: Session, actor: Actor, query):
    snap = _ListingAccessSnapshot(db, actor, "worker.read")
    head_projects = dict(db.execute(
        select(WorkTaskHead.task_id, WorkTaskHead.project_id).where(WorkTaskHead.space_id == actor.space_id)
    ).all())
    ids: list[str] = []
    for task_id, target_worker_id, workspace_root, created_by in db.execute(
        select(AgentTask.task_id, AgentTask.target_worker_id, AgentTask.workspace_root, AgentTask.created_by)
        .where(AgentTask.space_id == actor.space_id)
    ):
        project_id = head_projects.get(task_id)
        if project_id and not snap.project_allowed(project_id, "project.read"):
            continue
        if target_worker_id:
            if not snap.worker_allowed(target_worker_id, "session.read", workspace_root):
                continue
        elif project_id is None and created_by != actor.actor_id:
            continue
        ids.append(task_id)
    return query.filter(AgentTask.space_id == actor.space_id, AgentTask.task_id.in_(ids))


def require_work_resource_access(db: Session, actor: Actor, kind: str, resource_id: str,
                                 action: str = "project.read"):
    from app import models
    mapping = {"task": (models.WorkTaskHead, "task_head_id"), "run": (models.WorkRun, "run_id"),
               "step": (models.WorkStep, "step_id"), "review": (models.WorkReviewDecision, "review_decision_id"),
               "evidence": (models.WorkArtifactEvidence, "artifact_evidence_id"),
               "handoff": (models.WorkHandoff, "handoff_id"), "adoption": (models.WorkAdoptionRun, "adoption_run_id"),
               "lease": (models.WorkStepLease, "lease_id")}
    if kind == "project":
        return require_project_access(db, actor, resource_id, action)
    model, field = mapping[kind]
    row = db.scalar(select(model).where(model.space_id == actor.space_id, getattr(model, field) == resource_id))
    if row is None:
        _deny(status=404)
    if hasattr(row, "project_id"):
        return require_project_access(db, actor, row.project_id, action)
    if hasattr(row, "run_id"):
        return require_work_resource_access(db, actor, "run", row.run_id, action)
    if hasattr(row, "task_head_id"):
        return require_work_resource_access(db, actor, "task", row.task_head_id, action)
    _deny(status=404)


def _snapshot_source_job(db: Session, job: Job, payload: dict) -> Job:
    from app.models import WorkExecutionLink, WorkspaceSnapshot
    link_id = payload.get("source_execution_link_id")
    if job.kind == "workspace_snapshot_apply":
        snapshot = db.scalar(select(WorkspaceSnapshot).where(WorkspaceSnapshot.space_id == job.space_id,
            WorkspaceSnapshot.snapshot_id == payload.get("snapshot_id")))
        if snapshot is None or snapshot.project_id != payload.get("project_id"):
            _deny("Snapshot source is no longer available")
        link_id = snapshot.source_execution_link_id
    link = db.scalar(select(WorkExecutionLink).where(WorkExecutionLink.space_id == job.space_id,
        WorkExecutionLink.execution_link_id == link_id))
    run = db.get(WorkRun, link.run_id) if link is not None else None
    source = db.scalar(select(Job).where(Job.space_id == job.space_id, Job.job_id == link.job_id)) if link is not None and link.job_id else None
    if (run is None or run.space_id != job.space_id or run.project_id != payload.get("project_id")
        or source is None or source.space_id != job.space_id or source.job_id == job.job_id
        or source.kind in SNAPSHOT_JOB_KINDS):
        _deny("Snapshot has no current source execution")
    revalidate_job_authorization(db, source)
    return source


def _job_requirements(db: Session, job: Job, actor: Actor, project_id: str | None = None) -> list[dict]:
    payload = loads_json(job.payload_json, {})
    if not isinstance(payload, dict) or not job.worker_id:
        _deny("Job has no authorized target")
    if job.kind == "assistant_inference" and not job.target_session_id and not job.workspace_root:
        grant, action = require_worker_inference(db, actor, job.worker_id)
        return [_epoch(grant, action)]
    if job.kind == "assistant_inference":
        _deny("Model inference cannot bind a machine session or workspace")
    if job.kind.startswith("provider_"):
        worker = db.scalar(select(Worker).where(Worker.space_id == actor.space_id, Worker.worker_id == job.worker_id))
        if worker is not None and inference_only_worker(worker):
            _deny("This worker only runs model inference")
    if job.kind in SNAPSHOT_JOB_KINDS:
        _snapshot_source_job(db, job, payload)
        project_id = payload.get("project_id")
    action = ("worker.manage" if job.kind.startswith("provider_") else
              "worker.execute" if isinstance(payload.get("work_execution"), dict) or job.kind == "workspace_prepare" else
              "file.write" if job.kind in {"file_write", "file_upload", "file_create", "file_mkdir", "file_rename", "file_delete", "file_transfer_apply"} else
              "file.download" if job.kind in {"file_download", "file_transfer_prepare"} else
              "file.read" if job.kind.startswith("file_") else
              "session.control" if job.kind in {"session_interrupt", "session_terminate", "session_control", "session_fast_state_refresh", "session_fast_toggle"} else
              "session.input" if job.kind in {"send_input", "session_input", "session_btw"} else "worker.execute")
    raw_payload_root = payload.get("workspace_root")
    payload_root = raw_payload_root.strip() if isinstance(raw_payload_root, str) and raw_payload_root.strip() else None
    top_root = job.workspace_root.strip() if isinstance(job.workspace_root, str) and job.workspace_root.strip() else None
    if top_root and payload_root and _path_parts(top_root) != _path_parts(payload_root):
        _deny("Job workspace_root does not match payload", status=400)
    root = top_root or payload_root

    raw_payload_sid = payload.get("target_session_id") or payload.get("session_id")
    payload_sid = raw_payload_sid.strip() if isinstance(raw_payload_sid, str) and raw_payload_sid.strip() else None
    top_sid = job.target_session_id.strip() if isinstance(job.target_session_id, str) and job.target_session_id.strip() else None
    if top_sid and payload_sid and top_sid != payload_sid:
        _deny("Job target_session_id does not match payload", status=400)
    target_session_id = top_sid or payload_sid

    if job.kind in WORKSPACE_ROOT_REQUIRED_JOB_KINDS and not root:
        raise HTTPException(
            status_code=400,
            detail={"code": "WORKSPACE_ROOT_REQUIRED", "message": f"{job.kind} requires workspace_root"},
        )
    if job.kind in TARGET_SESSION_REQUIRED_JOB_KINDS and not target_session_id:
        raise HTTPException(
            status_code=400,
            detail={"code": "TARGET_SESSION_REQUIRED", "message": f"{job.kind} requires target_session_id"},
        )
    raw_source_sid = payload.get("source_session_id")
    if raw_source_sid is not None:
        if not isinstance(raw_source_sid, str) or not raw_source_sid.strip():
            _deny("Invalid source_session_id", status=400)
        if raw_source_sid.strip() != target_session_id:
            _deny("Job source_session_id does not match target_session_id", status=403)
    if job.kind.startswith("file_") and not root:
        raise HTTPException(
            status_code=400,
            detail={"code": "WORKSPACE_TARGET_REQUIRED", "message": "File jobs require a worker and registered workspace root"},
        )

    source_requirements = []
    if target_session_id:
        from app.privacy_deletion import guard_session_content
        guard_session_content(db, actor.space_id, target_session_id, lock=True)
        session_action = action if action.startswith("session.") else "session.read"
        session = require_session_access(db, actor, target_session_id, session_action)
        if session.session_role == "subagent" or session.parent_session_id:
            visited_parents: set[str] = {session.session_id}
            current_parent_id = (session.parent_session_id or "").strip()
            depth = 0
            while current_parent_id:
                if current_parent_id in visited_parents or depth >= 8:
                    _deny("Subagent hierarchy cycle or depth limit exceeded")
                visited_parents.add(current_parent_id)
                depth += 1
                ancestor = db.scalar(
                    select(AgentSession).where(
                        AgentSession.space_id == actor.space_id,
                        AgentSession.session_id == current_parent_id,
                    )
                )
                if ancestor is None:
                    break
                if (ancestor.worker_id or "").strip():
                    anc_grant = require_worker_access(
                        db, actor, ancestor.worker_id, session_action, ancestor.workspace_root
                    )
                    source_requirements.append(_epoch(anc_grant, session_action))
                    if session_action in PROJECT_CAPABILITIES and ancestor.workspace_root:
                        for pid in _bound_projects(
                            db, str(actor.space_id), ancestor.worker_id, ancestor.workspace_root
                        ):
                            source_requirements.append(
                                _epoch(require_project_access(db, actor, pid, session_action), session_action)
                            )
                current_parent_id = (ancestor.parent_session_id or "").strip()
        if job.kind == "session_fork":
            source_requirements.append(_epoch(require_worker_access(db, actor, session.worker_id,
                "session.read", session.workspace_root), "session.read"))
            for pid in _bound_projects(db, str(actor.space_id), session.worker_id, session.workspace_root):
                source_requirements.append(_epoch(require_project_access(db, actor, pid, "session.read"), "session.read"))
        elif session.worker_id != job.worker_id or (root and root != session.workspace_root):
            _deny("Job target does not match its session")
        else:
            root = session.workspace_root
    grant = require_worker_access(db, actor, job.worker_id, action, root)
    requirements = [_epoch(grant, action), *source_requirements]
    projects = _bound_projects(db, str(actor.space_id), job.worker_id, root) if root else []
    controls = payload.get("controls")
    extra_dirs = extract_extra_workspace_dirs(controls if isinstance(controls, Mapping) else None)
    for extra_dir in extra_dirs:
        require_worker_access(db, actor, job.worker_id, action, extra_dir)
        projects.extend(_bound_projects(db, str(actor.space_id), job.worker_id, extra_dir))
    if job.kind == "workspace_prepare":
        project_id = payload.get("project_id")
        if not isinstance(project_id, str):
            _deny("Workspace preparation has no project")
        requirements.append(_epoch(require_project_access(db, actor, project_id, "project.manage"), "project.manage"))
    execution = payload.get("work_execution")
    if isinstance(execution, dict):
        run = db.scalar(select(WorkRun).where(WorkRun.space_id == actor.space_id,
                          WorkRun.run_id == execution.get("run_id")))
        if run is None:
            _deny("Work execution has no current project")
        project_id = run.project_id
    if project_id:
        projects.append(project_id)
    project_action = "work.dispatch" if action == "worker.execute" else action
    for pid in sorted(set(projects)):
        requirements.append(_epoch(require_project_access(db, actor, pid, project_action), project_action))
    deduped_requirements: list[dict] = []
    seen_req_keys: set[tuple] = set()
    for req in requirements:
        req_key = (req["kind"], req["grant_id"], req["resource_id"], req["action"], req["version"])
        if req_key not in seen_req_keys:
            seen_req_keys.add(req_key)
            deduped_requirements.append(req)
    return deduped_requirements


def _external_delegation(db: Session, *, run_id: str | None = None, task_id: str | None = None) -> dict | None:
    if not run_id and not task_id:
        return None
    from app.external.service import external_delegation_for_run, external_delegation_for_task
    return external_delegation_for_run(db, run_id) if run_id else external_delegation_for_task(db, task_id)


def _save_delegation(db: Session, actor: Actor, resource_type: str, resource_id: str,
                     requirements: list[dict], *, external: dict | None = None) -> ResourceAccessDelegation:
    row = db.scalar(select(ResourceAccessDelegation).where(ResourceAccessDelegation.space_id == actor.space_id,
        ResourceAccessDelegation.resource_type == resource_type, ResourceAccessDelegation.resource_id == resource_id))
    context = {"schema": "resource-access.delegation.v1", "grants": requirements}
    if external is not None:
        if external.get("user_id") != actor.actor_id or external.get("space_id") != actor.space_id:
            _deny("External delegation principal does not match")
        from app.external.service import revalidate_external_delegation
        revalidate_external_delegation(db, external)
        context["external"] = external
    if row is not None:
        # Existing envelopes are immutable. Capturing again must never refresh epochs.
        _revalidate_delegation(db, row)
        if row.actor_id != actor.actor_id or loads_json(row.context_json, {}) != context:
            _deny("Delegation identity cannot be replaced")
        return row
    row = ResourceAccessDelegation(space_id=str(actor.space_id), resource_type=resource_type,
        resource_id=resource_id, actor_id=actor.actor_id, context_json=dumps_json(context))
    db.add(row)
    db.flush()
    return row


def _revalidate_delegation(db: Session, row: ResourceAccessDelegation) -> Actor:
    actor = load_delegated_actor(db, row.space_id, row.actor_id)
    context = loads_json(row.context_json, {})
    if context.get("schema") != "resource-access.delegation.v1" or not context.get("grants"):
        _deny("Invalid execution delegation")
    for requirement in context["grants"]:
        if requirement["kind"] == "worker":
            grant = require_worker_access(db, actor, requirement["resource_id"], requirement["action"])
            grant_id = grant.worker_grant_id
        else:
            grant = require_project_access(db, actor, requirement["resource_id"], requirement["action"])
            grant_id = grant.project_grant_id
        if grant_id != requirement["grant_id"] or grant.version != requirement["version"]:
            _deny("Execution authorization was changed; start a new execution explicitly")
    if "external" in context:
        from app.external.service import revalidate_external_delegation
        external = context["external"]
        if not isinstance(external, dict) or external.get("user_id") != actor.actor_id or external.get("space_id") != actor.space_id:
            _deny("Invalid external delegation principal")
        revalidate_external_delegation(db, external)
    return actor


def capture_job_authorization(db: Session, job: Job, actor: Actor, project_id: str | None = None):
    if job.space_id != actor.space_id or job.created_by != actor.actor_id:
        _deny("Job principal does not match its creator")
    payload = loads_json(job.payload_json, {})
    execution = payload.get("work_execution") if isinstance(payload, dict) else None
    external = _external_delegation(db, run_id=execution.get("run_id") if isinstance(execution, dict) else None,
        task_id=payload.get("task_id") if isinstance(payload, dict) else None)
    if job.kind in SNAPSHOT_JOB_KINDS:
        source = _snapshot_source_job(db, job, payload)
        source_delegation = db.scalar(select(ResourceAccessDelegation).where(
            ResourceAccessDelegation.space_id == source.space_id, ResourceAccessDelegation.resource_type == "job",
            ResourceAccessDelegation.resource_id == source.job_id))
        external = loads_json(source_delegation.context_json, {}).get("external")
    return _save_delegation(db, actor, "job", job.job_id, _job_requirements(db, job, actor, project_id), external=external)


def revalidate_job_authorization(db: Session, job: Job) -> Actor:
    row = db.scalar(select(ResourceAccessDelegation).where(ResourceAccessDelegation.space_id == job.space_id,
        ResourceAccessDelegation.resource_type == "job", ResourceAccessDelegation.resource_id == job.job_id))
    if row is None:
        # Pre-ACL queued jobs have no durable human delegation. Do not infer one
        # at claim time, particularly after revoke/re-authorize.
        _deny("This job needs to be submitted again with current resource access")
    actor = _revalidate_delegation(db, row)
    if actor.actor_id != job.created_by:
        _deny("Job creator changed")
    current = _job_requirements(db, job, actor)
    previous = loads_json(row.context_json, {})["grants"]
    if current != previous:
        _deny("Job authorization target changed")
    if job.kind == "assistant_inference":
        from app.assistant_execution import validate_job
        validate_job(db, job)
    if job.kind == "session_fork":
        from app.session_handoff import revalidate_handoff
        revalidate_handoff(db, actor, job)
    execution = loads_json(job.payload_json, {}).get("work_execution")
    if isinstance(execution, dict):
        run = db.scalar(select(WorkRun).where(WorkRun.space_id == job.space_id, WorkRun.run_id == execution.get("run_id")))
        if run:
            from app.assistant_work import revalidate_origin
            revalidate_origin(db, run.task_head_id)
            from app.organization_runtime import work_guard
            work_guard(db, job.space_id, run.task_head_id, profile_id=execution.get("profile_id"))
    return actor


def capture_snapshot_job_authorization(db: Session, actor: Actor, job_id: str):
    job = db.scalar(select(Job).where(Job.space_id == actor.space_id, Job.job_id == job_id))
    if job is None:
        return
    if job.kind not in SNAPSHOT_JOB_KINDS:
        _deny("Invalid snapshot job")
    source = _snapshot_source_job(db, job, loads_json(job.payload_json, {}))
    if job.created_by not in {source.worker_id, actor.actor_id}:
        _deny("Snapshot principal cannot be replaced")
    job.created_by = actor.actor_id
    capture_job_authorization(db, job, actor)


def capture_run_control_authorization(db: Session, control: WorkRunControl, actor: Actor, project_id: str, *, replace: bool = False):
    requirements = [_epoch(require_project_access(db, actor, project_id, "work.dispatch"), "work.dispatch")]
    if replace:
        row = db.scalar(select(ResourceAccessDelegation).where(ResourceAccessDelegation.space_id == actor.space_id,
            ResourceAccessDelegation.resource_type == "run_control", ResourceAccessDelegation.resource_id == control.control_id))
        if row:
            db.delete(row)
            db.flush()
    return _save_delegation(db, actor, "run_control", control.control_id,
        requirements, external=_external_delegation(db, run_id=control.run_id))


def revalidate_run_control_authorization(db: Session, control: WorkRunControl) -> Actor:
    run = db.scalar(select(WorkRun).where(WorkRun.space_id == control.space_id, WorkRun.run_id == control.run_id))
    if run:
        from app.assistant_work import revalidate_origin
        revalidate_origin(db, run.task_head_id)
        from app.organization_runtime import work_guard
        work_guard(db, control.space_id, run.task_head_id)
    row = db.scalar(select(ResourceAccessDelegation).where(ResourceAccessDelegation.space_id == control.space_id,
        ResourceAccessDelegation.resource_type == "run_control", ResourceAccessDelegation.resource_id == control.control_id))
    if row is None:
        _deny("This run needs a new explicit authorization")
    return _revalidate_delegation(db, row)


def _schedule_job(schedule) -> Job:
    payload = loads_json(schedule.payload_json, {})
    if schedule.job_kind in RESERVED_JOB_KINDS or not isinstance(payload, dict) or "work_execution" in payload:
        _deny("Use the Work execution endpoint")
    raw_sid = payload.get("target_session_id") or payload.get("session_id")
    raw_root = payload.get("workspace_root")
    return Job(
        space_id=schedule.space_id,
        kind=schedule.job_kind,
        worker_id=schedule.target_worker_id,
        target_session_id=raw_sid.strip() if isinstance(raw_sid, str) and raw_sid.strip() else None,
        workspace_root=raw_root.strip() if isinstance(raw_root, str) and raw_root.strip() else None,
        payload_json=schedule.payload_json,
        created_by=schedule.created_by,
    )


def require_schedule_access(db: Session, actor: Actor, schedule, *, write: bool = False) -> None:
    require_job_access(db, actor, _schedule_job(schedule), write=write)


def capture_schedule_authorization(db: Session, schedule, actor: Actor, *, replace: bool = False):
    requirements = _job_requirements(db, _schedule_job(schedule), actor)
    if replace:
        # Only an explicit authenticated schedule edit can renew delegation.
        row = db.scalar(select(ResourceAccessDelegation).where(ResourceAccessDelegation.space_id == actor.space_id,
            ResourceAccessDelegation.resource_type == "schedule", ResourceAccessDelegation.resource_id == schedule.schedule_id))
        if row:
            db.delete(row)
            db.flush()
    schedule.created_by = actor.actor_id
    return _save_delegation(db, actor, "schedule", schedule.schedule_id, requirements)


def revalidate_schedule_authorization(db: Session, schedule) -> Actor:
    row = db.scalar(select(ResourceAccessDelegation).where(ResourceAccessDelegation.space_id == schedule.space_id,
        ResourceAccessDelegation.resource_type == "schedule", ResourceAccessDelegation.resource_id == schedule.schedule_id))
    if row is None or row.actor_id != schedule.created_by:
        _deny("This schedule needs an explicit access confirmation")
    actor = _revalidate_delegation(db, row)
    if _job_requirements(db, _schedule_job(schedule), actor) != loads_json(row.context_json, {})["grants"]:
        _deny("Schedule target changed")
    return actor


def capture_transfer_authorization(db: Session, transfer, actor: Actor):
    action = "file.write" if transfer.direction == "upload" else "file.download"
    requirements = [_epoch(require_worker_access(db, actor, transfer.worker_id, action, transfer.workspace_root), action)]
    for project_id in _bound_projects(db, transfer.space_id, transfer.worker_id, transfer.workspace_root):
        requirements.append(_epoch(require_project_access(db, actor, project_id, action), action))
    return _save_delegation(db, actor, "file_transfer", transfer.transfer_id, requirements)


def revalidate_transfer_authorization(db: Session, transfer):
    row = db.scalar(select(ResourceAccessDelegation).where(ResourceAccessDelegation.space_id == transfer.space_id,
        ResourceAccessDelegation.resource_type == "file_transfer", ResourceAccessDelegation.resource_id == transfer.transfer_id))
    if row is None or row.actor_id != transfer.created_by:
        _deny("Create a new transfer with current access")
    return _revalidate_delegation(db, row)


def filter_schedules_query(db: Session, actor: Actor, query):
    from app.models import Schedule
    ids = []
    for schedule in db.scalars(select(Schedule).where(Schedule.space_id == actor.space_id)):
        try:
            require_job_access(db, actor, _schedule_job(schedule))
            ids.append(schedule.schedule_id)
        except HTTPException:
            pass
    return query.filter(Schedule.space_id == actor.space_id, Schedule.schedule_id.in_(ids))


def require_source_access(
    db: Session,
    actor: Actor,
    source_type: str,
    source_id: str,
    *,
    organization_enabled: bool | None = None,
):
    from app.models import AgentPermission, FileTransfer, Schedule
    if source_type in {"organization_objective", "organization_responsibility"}:
        enabled = get_settings().organization_enabled if organization_enabled is None else organization_enabled
        if not enabled:
            _deny(status=404)
        from app.organization_models import OrganizationObjective, OrganizationResponsibility
        model = OrganizationObjective if source_type == "organization_objective" else OrganizationResponsibility
        row = db.scalar(select(model).where(model.space_id == actor.space_id, model.id == source_id))
        if row is None:
            _deny(status=404)
        project_ids = sorted(set(loads_json(row.project_ids_json, [])))
        if not project_ids:
            _deny(status=404)
        for pid in project_ids:
            require_project_access(db, actor, pid, "project.read")
        return row
    if source_type == "session":
        return require_session_access(db, actor, source_id)
    if source_type == "worker":
        return require_worker_access(db, actor, source_id, "worker.read")
    if source_type in {"project", "work_project"}:
        return require_project_access(db, actor, source_id, "project.read")
    if source_type in {"work_task", "work_run", "work_step", "work_review", "work_evidence"}:
        return require_work_resource_access(db, actor, source_type.removeprefix("work_"), source_id)
    model_key = {"job": (Job, Job.job_id), "task": (AgentTask, AgentTask.task_id),
        "permission": (AgentPermission, AgentPermission.permission_id),
        "file_transfer": (FileTransfer, FileTransfer.transfer_id), "schedule": (Schedule, Schedule.schedule_id)}
    if source_type not in model_key:
        _deny(status=404)
    model, key = model_key[source_type]
    row = db.scalar(select(model).where(model.space_id == actor.space_id, key == source_id))
    if row is None:
        _deny(status=404)
    if source_type == "job":
        return require_job_access(db, actor, row)
    if source_type == "task":
        return require_task_access(db, actor, row)
    if source_type == "permission":
        return require_session_access(db, actor, row.session_id)
    if source_type == "file_transfer":
        if row.created_by != actor.actor_id:
            _deny(status=404)
        return require_worker_access(db, actor, row.worker_id, "file.read", row.workspace_root)
    return require_job_access(db, actor, _schedule_job(row))


def filter_events_query(db: Session, actor: Actor, query):
    from app.models import (
        AgentPermission, Event, FileTransfer, Schedule, WorkArtifactEvidence,
        WorkReviewDecision, WorkStep,
    )
    # Authorize source resources, never materialize historical Event IDs. Keep
    # ordering, time windows and LIMIT in SQL even for millions of audit rows.
    # All decisions are request-local; later polls recheck grants and tombstones.
    private_sources = {"session", "worker", "project", "work_project", "work_task", "work_run", "work_step",
                       "work_review", "work_evidence", "job", "task", "permission", "file_transfer", "schedule"}
    sessions = filter_sessions_query(db, actor, db.query(AgentSession.session_id)).statement
    session_ids = set(db.scalars(sessions))
    workers = select(Worker.worker_id).where(
        Worker.space_id == actor.space_id, Worker.worker_id.in_(visible_worker_ids(db, actor)))
    projects = select(WorkProject.project_id).where(
        WorkProject.space_id == actor.space_id, WorkProject.project_id.in_(visible_project_ids(db, actor)))
    runs = select(WorkRun.run_id).where(WorkRun.space_id == actor.space_id, WorkRun.project_id.in_(projects))

    def source(kinds, ids):
        return and_(Event.source_type.in_(kinds), Event.source_id.in_(ids))

    visible = [
        source(["session"], sessions), source(["worker"], workers),
        source(["project", "work_project"], projects), source(["work_run"], runs),
        source(["work_task"], select(WorkTaskHead.task_head_id).where(
            WorkTaskHead.space_id == actor.space_id, WorkTaskHead.project_id.in_(projects))),
        source(["permission"], select(AgentPermission.permission_id).where(
            AgentPermission.space_id == actor.space_id, AgentPermission.session_id.in_(sessions))),
        source(["job"], filter_jobs_query(db, actor, db.query(Job.job_id), _session_ids=session_ids).statement),
        source(["task"], filter_tasks_query(db, actor, db.query(AgentTask.task_id)).statement),
        source(["schedule"], filter_schedules_query(db, actor, db.query(Schedule.schedule_id)).statement),
        and_(Event.source_type.not_in(private_sources), Event.actor_id == actor.actor_id),
    ]
    for kind, model, key in [
        ("work_step", WorkStep, WorkStep.step_id),
        ("work_review", WorkReviewDecision, WorkReviewDecision.review_decision_id),
        ("work_evidence", WorkArtifactEvidence, WorkArtifactEvidence.artifact_evidence_id),
    ]:
        visible.append(source([kind], select(key).where(model.space_id == actor.space_id, model.run_id.in_(runs))))

    transfer_ids = []
    transfer_roots = {}
    for transfer_id, worker_id, root in db.execute(select(
        FileTransfer.transfer_id, FileTransfer.worker_id, FileTransfer.workspace_root,
    ).where(FileTransfer.space_id == actor.space_id, FileTransfer.created_by == actor.actor_id)):
        key = (worker_id, root)
        if key not in transfer_roots:
            try:
                require_worker_access(db, actor, worker_id, "file.read", root)
                transfer_roots[key] = True
            except HTTPException:
                transfer_roots[key] = False
        if transfer_roots[key]:
            transfer_ids.append(transfer_id)
    visible.append(source(["file_transfer"], transfer_ids))
    return query.filter(Event.space_id == actor.space_id, or_(*visible))


def visible_organization_source_ids(
    db: Session,
    actor: Actor,
    *,
    organization_enabled: bool | None = None,
    _snapshot: _ListingAccessSnapshot | None = None,
) -> tuple[list[str], list[str]]:
    enabled = get_settings().organization_enabled if organization_enabled is None else organization_enabled
    if not enabled or not actor.space_id:
        return [], []
    from app.organization_models import OrganizationObjective, OrganizationResponsibility
    if _snapshot is not None:
        allowed_projects = {
            pid for pid in _snapshot._projects if _snapshot.project_allowed(pid, "project.read")
        }
    else:
        allowed_projects = set(visible_project_ids(db, actor))
    if not allowed_projects:
        return [], []
    objectives = [
        row.id
        for row in db.scalars(select(OrganizationObjective).where(OrganizationObjective.space_id == actor.space_id))
        if (pids := loads_json(row.project_ids_json, [])) and set(pids) <= allowed_projects
    ]
    responsibilities = [
        row.id
        for row in db.scalars(select(OrganizationResponsibility).where(OrganizationResponsibility.space_id == actor.space_id))
        if (pids := loads_json(row.project_ids_json, [])) and set(pids) <= allowed_projects
    ]
    return objectives, responsibilities


def notification_access_allowed(
    db: Session,
    record,
    *,
    organization_enabled: bool | None = None,
) -> bool:
    try:
        actor = load_delegated_actor(db, record.space_id, record.recipient_user_id)
        if record.session_id:
            require_session_access(db, actor, record.session_id)
            if record.source_type == "permission" and record.source_id:
                require_source_access(
                    db,
                    actor,
                    "permission",
                    record.source_id,
                    organization_enabled=organization_enabled,
                )
            elif record.source_type == "session" and record.source_id and record.source_id != record.session_id:
                require_session_access(db, actor, record.source_id)
            elif record.source_type == "job" and record.source_id:
                job_row = db.scalar(
                    select(Job).where(Job.space_id == actor.space_id, Job.job_id == record.source_id)
                )
                if job_row is not None:
                    require_job_access(db, actor, job_row)
        else:
            require_source_access(
                db,
                actor,
                record.source_type,
                record.source_id,
                organization_enabled=organization_enabled,
            )
        return True
    except HTTPException:
        return False


def require_worker_work_access(db: Session, actor: Actor, *, project_id: str | None = None,
                              run_id: str | None = None, execution_link_id: str | None = None,
                              execution_id: str | None = None, workspace_root: str | None = None,
                              prepare_only: bool = False) -> Actor:
    """A Worker token identifies a machine, not a human project delegation."""
    from app.models import WorkExecutionLink
    if actor.actor_type != "worker":
        _deny()
    jobs = select(Job).where(Job.space_id == actor.space_id, Job.worker_id == actor.actor_id)
    link = None
    if execution_link_id or execution_id:
        link_query = select(WorkExecutionLink).where(WorkExecutionLink.space_id == actor.space_id)
        link_query = link_query.where(WorkExecutionLink.execution_link_id == execution_link_id) if execution_link_id else link_query.where(WorkExecutionLink.execution_id == execution_id)
        link = db.scalar(link_query)
        if link is None or not link.job_id:
            _deny()
        linked_run = db.scalar(select(WorkRun).where(WorkRun.space_id == actor.space_id, WorkRun.run_id == link.run_id))
        if (linked_run is None or (run_id and run_id != link.run_id)
            or (project_id and project_id != linked_run.project_id)):
            _deny("Execution does not belong to the requested project or run")
        jobs = jobs.where(Job.job_id == link.job_id)
        run_id = link.run_id
    for job in db.scalars(jobs):
        payload = loads_json(job.payload_json, {})
        if not isinstance(payload, dict):
            continue
        if workspace_root and (not job.workspace_root or _path_parts(job.workspace_root) != _path_parts(workspace_root)):
            continue
        execution = payload.get("work_execution")
        if job.kind == "workspace_prepare" or job.kind in SNAPSHOT_JOB_KINDS:
            if run_id or project_id != payload.get("project_id"):
                continue
            if prepare_only and job.kind != "workspace_prepare":
                continue
        else:
            if prepare_only:
                continue
            if not isinstance(execution, dict):
                # Operator-bound legacy Jobs have no work_execution payload.
                # Project/run-only endpoints must resolve their server-created
                # links too; a Worker token or task_id alone never delegates work.
                links = select(WorkExecutionLink).join(WorkRun,
                    (WorkRun.space_id == WorkExecutionLink.space_id) &
                    (WorkRun.run_id == WorkExecutionLink.run_id)).where(
                    WorkExecutionLink.space_id == actor.space_id,
                    WorkExecutionLink.job_id == job.job_id)
                if link is not None:
                    links = links.where(WorkExecutionLink.execution_link_id == link.execution_link_id)
                if run_id:
                    links = links.where(WorkRun.run_id == run_id)
                if project_id:
                    links = links.where(WorkRun.project_id == project_id)
                if link is None and not run_id and not project_id:
                    continue
                for candidate in db.scalars(links):
                    delegation = db.scalar(select(ResourceAccessDelegation).where(
                        ResourceAccessDelegation.space_id == actor.space_id,
                        ResourceAccessDelegation.resource_type == "execution_link",
                        ResourceAccessDelegation.resource_id == candidate.execution_link_id))
                    if delegation is None:
                        continue
                    try:
                        delegated = _revalidate_delegation(db, delegation)
                        revalidate_job_authorization(db, job)
                        return delegated
                    except HTTPException:
                        continue
                continue
            if run_id and execution.get("run_id") != run_id:
                continue
            run = db.scalar(select(WorkRun).where(WorkRun.space_id == actor.space_id,
                                                  WorkRun.run_id == execution.get("run_id")))
            if run is None or (project_id and run.project_id != project_id):
                continue
        try:
            return revalidate_job_authorization(db, job)
        except HTTPException:
            continue
    _deny("Worker has no current human delegation for this project")


def capture_execution_link_authorization(db: Session, actor: Actor, execution_link_id: str):
    from app.models import WorkExecutionLink
    link = db.scalar(select(WorkExecutionLink).where(WorkExecutionLink.space_id == actor.space_id,
                                                   WorkExecutionLink.execution_link_id == execution_link_id))
    if link is None or not link.job_id:
        _deny()
    job = db.scalar(select(Job).where(Job.space_id == actor.space_id, Job.job_id == link.job_id))
    if job is None:
        _deny()
    revalidate_job_authorization(db, job)
    require_job_access(db, actor, job, write=True)
    from app.privacy_deletion import guard_runtime_content, guard_session_content
    if link.session_id:
        guard_session_content(db, actor.space_id, link.session_id, lock=True)
    if link.runtime_id:
        guard_runtime_content(db, str(actor.space_id), link.runtime_id)
    project_grant = require_work_resource_access(db, actor, "run", link.run_id, "work.dispatch")
    worker_grant = require_worker_access(db, actor, str(job.worker_id), "worker.execute", job.workspace_root)
    return _save_delegation(db, actor, "execution_link", execution_link_id,
                            [_epoch(project_grant, "work.dispatch"), _epoch(worker_grant, "worker.execute")])
