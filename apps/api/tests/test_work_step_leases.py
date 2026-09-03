from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import Base, create_db_engine, create_session_local
from app.core.work_graph import canonical_sha256
from app.models import (
    AgentGrant,
    AgentProfile,
    RuntimeConversation,
    RuntimeInstance,
    Space,
    User,
    WorkCheckpoint,
    WorkExecutionLink,
    WorkHandoff,
    WorkHandoffReceipt,
    WorkProject,
    WorkRun,
    WorkStep,
    WorkTaskHead,
    WorkTaskRevision,
    Worker,
    utcnow,
)
from app.orchestration_service import (
    AcquireWorkStepLeaseCommand,
    OrchestrationServiceError,
    ReassignWorkStepLeaseCommand,
    RevokeWorkStepLeaseCommand,
    WorkStepLeaseService,
)


@pytest.fixture()
def lease_session_factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(
        f"sqlite+pysqlite:///{(tmp_path / 'step-leases.db').as_posix()}"
    )
    Base.metadata.create_all(engine)
    session_local = create_session_local(engine)
    criteria = [
        {"key": "tests", "text": "Tests pass", "verification_contract": "automated_test"}
    ]
    with session_local() as db:
        db.add_all(
            [
                User(
                    id="usr-owner",
                    email="owner@lease.test",
                    password_hash="not-used",
                    role="admin",
                ),
                User(
                    id="usr-private",
                    email="private@lease.test",
                    password_hash="not-used",
                    role="member",
                ),
            ]
        )
        db.flush()
        db.add(Space(space_id="spc-lease", name="Lease", slug="lease"))
        db.flush()
        db.add(
            Worker(
                space_id="spc-lease",
                worker_id="worker-a",
                machine_name="Worker A",
                os="linux",
                token_hash="worker-token-hash",
                reachable_backends_json='["codex"]',
                workspace_roots_json='["/work"]',
                capabilities_json="{}",
                status="online",
            )
        )
        db.add(
            WorkProject(
                project_id="wpr-lease",
                space_id="spc-lease",
                name="Lease project",
                created_by="usr-owner",
            )
        )
        db.add(
            RuntimeConversation(
                conversation_id="cnv-lease",
                space_id="spc-lease",
                provider="codex",
                provider_scope_ref="worker-a",
                provider_conversation_ref="codex-conversation",
                compat_session_id="session-lease",
                active_generation=2,
            )
        )
        db.flush()
        db.add(
            RuntimeInstance(
                runtime_id="rtm-lease",
                space_id="spc-lease",
                conversation_id="cnv-lease",
                generation=2,
                owner_worker_id="worker-a",
                adapter_name="codex",
                adapter_version="1",
                protocol_version="1",
                lifecycle_state="active",
            )
        )
        db.add_all(
            [
                WorkTaskHead(
                    task_head_id="wth-lease",
                    space_id="spc-lease",
                    project_id="wpr-lease",
                    task_id="tsk-lease",
                    current_task_revision_id="wtr-lease",
                    current_run_id=None,
                ),
                WorkTaskRevision(
                    task_revision_id="wtr-lease",
                    space_id="spc-lease",
                    task_head_id="wth-lease",
                    project_id="wpr-lease",
                    task_id="tsk-lease",
                    revision_number=1,
                    canonical_title="Implement lease",
                    canonical_brief_markdown="Fence every attempt",
                    acceptance_criteria_json='[{"key":"tests","text":"Tests pass","verification_contract":"automated_test"}]',
                    criterion_schema_version=1,
                    criterion_digest=canonical_sha256(criteria),
                    envelope_sha256=canonical_sha256({"task": "lease"}),
                    source_classification="created",
                    created_by_actor_class="user",
                    created_by_actor_id="usr-owner",
                ),
            ]
        )
        db.flush()
        db.add(
            WorkRun(
                run_id="wrn-lease",
                space_id="spc-lease",
                project_id="wpr-lease",
                task_head_id="wth-lease",
                task_id="tsk-lease",
                based_on_task_version=1,
                task_revision_id="wtr-lease",
                task_revision_digest=canonical_sha256({"task": "lease"}),
                criterion_snapshot_digest=canonical_sha256(criteria),
                revision=1,
                version=1,
                state="active",
            )
        )
        db.flush()
        head = db.get(WorkTaskHead, "wth-lease")
        assert head is not None
        head.current_run_id = "wrn-lease"
        db.flush()
        db.add(
            WorkStep(
                step_id="wst-lease",
                space_id="spc-lease",
                run_id="wrn-lease",
                key="implement",
                kind="implement",
                title="Implement",
                objective_markdown="Implement safely",
                required_capabilities_json='["code","git"]',
                authority_policy_json='{"ceiling":"write_workspace"}',
                execution_state="not_started",
            )
        )
        db.add(
            AgentProfile(
                profile_id="apf-space-codex",
                space_id="spc-lease",
                display_name="Codex Builder",
                owner_type="space",
                provider="codex",
                worker_selector_json='{"worker_ids":["worker-a"]}',
                capabilities_json='["code","git"]',
                allowed_roles_json='["implementer"]',
                max_concurrency=1,
                cost_priority=10,
                status="ready",
                created_by="usr-owner",
            )
        )
        db.commit()
    try:
        yield session_local
    finally:
        engine.dispose()


def _command(mutation_id: str = "mut-lease", **overrides: object) -> AcquireWorkStepLeaseCommand:
    values: dict[str, object] = {
        "mutation_id": mutation_id,
        "step_id": "wst-lease",
        "expected_step_version": 1,
        "attempt_number": 1,
        "profile_id": "apf-space-codex",
        "worker_id": "worker-a",
        "runtime_id": "rtm-lease",
        "runtime_generation": 2,
        "role": "implementer",
        "lease_ttl_seconds": 300,
        "handoff_id": None,
        "observed_handoff_sha256": None,
    }
    values.update(overrides)
    return AcquireWorkStepLeaseCommand(**values)  # type: ignore[arg-type]


def _seed_accepted_handoff(
    db: Session, *, handoff_digest: str = "a" * 64, step_version: int = 1
) -> None:
    db.add(
        WorkExecutionLink(
            execution_link_id="wel-reassign-source",
            space_id="spc-lease",
            run_id="wrn-lease",
            step_id="wst-lease",
            attempt_number=1,
            execution_id="execution-reassign-source",
            runtime_id="rtm-lease",
            runtime_generation=2,
            link_reason="reassignment-source",
        )
    )
    db.flush()
    db.add(
        WorkCheckpoint(
            checkpoint_id="wcp-reassign-source",
            space_id="spc-lease",
            task_head_id="wth-lease",
            run_id="wrn-lease",
            step_id="wst-lease",
            task_version=1,
            run_version=1,
            step_version=step_version,
            execution_link_id="wel-reassign-source",
            runtime_id="rtm-lease",
            runtime_generation=2,
            summary_markdown="Continue",
            state_json="{}",
            payload_schema="checkpoint.v1",
            envelope_sha256="b" * 64,
        )
    )
    db.flush()
    db.add(
        WorkHandoff(
            handoff_id="who-reassign-source",
            space_id="spc-lease",
            task_head_id="wth-lease",
            run_id="wrn-lease",
            step_id="wst-lease",
            task_version=1,
            run_version=1,
            step_version=step_version,
            source_checkpoint_id="wcp-reassign-source",
            execution_link_id="wel-reassign-source",
            runtime_id="rtm-lease",
            runtime_generation=2,
            objective_markdown="Continue implementation",
            constraints_json="[]",
            acceptance_criteria_json='[{"key":"tests","text":"Tests pass"}]',
            unresolved_risks_json="[]",
            artifact_refs_json="[]",
            checkpoint_refs_json='["wcp-reassign-source"]',
            workspace_context_json="{}",
            requested_role="implementer",
            authority_policy_json='{"ceiling":"write_workspace"}',
            required_capabilities_json='["code","git"]',
            envelope_schema="handoff.v1",
            envelope_sha256=handoff_digest,
        )
    )
    db.flush()
    db.add(
        WorkHandoffReceipt(
            handoff_receipt_id="whr-reassign-source",
            space_id="spc-lease",
            handoff_id="who-reassign-source",
            receiver_worker_id="worker-a",
            receiver_provider="codex",
            receiver_runtime_id="rtm-lease",
            receiver_runtime_generation=2,
            mutation_id="mut-reassign-handoff-ack",
            observed_envelope_sha256=handoff_digest,
            decision="accepted",
            reason_classification="accepted",
        )
    )
    db.commit()


def test_acquire_is_fenced_idempotent_and_one_lease_per_attempt(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        service = WorkStepLeaseService(db)
        created = service.acquire(
            space_id="spc-lease", actor_id="usr-owner", command=_command()
        )
        replay = service.acquire(
            space_id="spc-lease", actor_id="usr-owner", command=_command()
        )
    assert replay == created
    assert created.state == "active"
    assert created.lease_epoch == 1
    assert created.runtime_generation == 2

    with lease_session_factory() as db:
        with pytest.raises(OrchestrationServiceError, match="STEP_LEASE_ATTEMPT_EXISTS"):
            WorkStepLeaseService(db).acquire(
                space_id="spc-lease",
                actor_id="usr-owner",
                command=_command("mut-lease-duplicate", expected_step_version=2),
            )


def test_revoke_is_idempotent_versioned_and_tenant_scoped(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        service = WorkStepLeaseService(db)
        lease = service.acquire(
            space_id="spc-lease", actor_id="usr-owner", command=_command()
        )
        command = RevokeWorkStepLeaseCommand(
            mutation_id="mut-revoke-lease",
            expected_version=1,
            reason="manual_reassignment",
        )
        revoked = service.revoke(
            space_id="spc-lease",
            actor_id="usr-owner",
            lease_id=lease.lease_id,
            command=command,
        )
        replay = service.revoke(
            space_id="spc-lease",
            actor_id="usr-owner",
            lease_id=lease.lease_id,
            command=command,
        )
        assert replay == revoked
        assert revoked.state == "revoked"
        assert revoked.version == 2
        assert revoked.terminal_reason == "manual_reassignment"

        with pytest.raises(OrchestrationServiceError, match="STEP_LEASE_NOT_FOUND"):
            service.revoke(
                space_id="spc-other",
                actor_id="usr-owner",
                lease_id=lease.lease_id,
                command=RevokeWorkStepLeaseCommand(
                    mutation_id="mut-cross-space-revoke",
                    expected_version=2,
                    reason="cross_space",
                ),
            )


def test_reassign_atomically_revokes_source_and_acquires_next_attempt(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        service = WorkStepLeaseService(db)
        source = service.acquire(
            space_id="spc-lease", actor_id="usr-owner", command=_command()
        )
        _seed_accepted_handoff(db, step_version=2)
        command = ReassignWorkStepLeaseCommand(
            mutation_id="mut-reassign-lease",
            expected_version=1,
            expected_step_version=2,
            profile_id="apf-space-codex",
            worker_id="worker-a",
            runtime_id="rtm-lease",
            runtime_generation=2,
            role="implementer",
            lease_ttl_seconds=300,
            handoff_id="who-reassign-source",
            observed_handoff_sha256="a" * 64,
            reason="operator_override",
        )
        replacement = service.reassign(
            space_id="spc-lease",
            actor_id="usr-owner",
            lease_id=source.lease_id,
            command=command,
        )
        replay = service.reassign(
            space_id="spc-lease",
            actor_id="usr-owner",
            lease_id=source.lease_id,
            command=command,
        )
        assert replay == replacement
        assert replacement.attempt_number == 2
        assert replacement.lease_epoch == 2
        assert replacement.resulting_step_version == 3
        leases = service.list_leases(space_id="spc-lease", step_id="wst-lease")
        assert [(item.attempt_number, item.state) for item in leases] == [
            (1, "revoked"),
            (2, "active"),
        ]


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"expected_step_version": 2}, "STEP_LEASE_STALE_VERSION"),
        ({"worker_id": "worker-b"}, "STEP_LEASE_WORKER_MISMATCH"),
        ({"runtime_generation": 1}, "STEP_LEASE_RUNTIME_FENCED"),
    ],
)
def test_acquire_rejects_stale_or_wrong_execution_identity(
    lease_session_factory: sessionmaker[Session],
    overrides: dict[str, object],
    code: str,
) -> None:
    with lease_session_factory() as db:
        with pytest.raises(OrchestrationServiceError, match=code):
            WorkStepLeaseService(db).acquire(
                space_id="spc-lease",
                actor_id="usr-owner",
                command=_command(f"mut-{code}", **overrides),
            )


def test_revoked_personal_grant_fails_closed(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        db.add(
            AgentProfile(
                profile_id="apf-private",
                space_id="spc-lease",
                display_name="Private",
                owner_type="user",
                owner_user_id="usr-private",
                provider="codex",
                worker_selector_json='{"worker_ids":["worker-a"]}',
                capabilities_json='["code","git"]',
                allowed_roles_json='["implementer"]',
                max_concurrency=1,
                cost_priority=10,
                status="ready",
                created_by="usr-private",
            )
        )
        db.flush()
        db.add(
            AgentGrant(
                grant_id="agr-revoked",
                space_id="spc-lease",
                profile_id="apf-private",
                scope_type="project",
                scope_key="project:wpr-lease",
                project_id="wpr-lease",
                allowed_roles_json='["implementer"]',
                authority_ceiling="write_workspace",
                state="revoked",
                created_by="usr-private",
                revoked_at=utcnow(),
            )
        )
        db.commit()
        with pytest.raises(
            OrchestrationServiceError, match="STEP_LEASE_AGENT_NOT_AUTHORIZED"
        ):
            WorkStepLeaseService(db).acquire(
                space_id="spc-lease",
                actor_id="usr-owner",
                command=_command("mut-revoked", profile_id="apf-private"),
            )


def test_expired_personal_grant_fails_closed(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        db.add(
            AgentProfile(
                profile_id="apf-expired",
                space_id="spc-lease",
                display_name="Expired private profile",
                owner_type="user",
                owner_user_id="usr-private",
                provider="codex",
                worker_selector_json='{"worker_ids":["worker-a"]}',
                capabilities_json='["code","git"]',
                allowed_roles_json='["implementer"]',
                max_concurrency=1,
                cost_priority=10,
                status="ready",
                created_by="usr-private",
            )
        )
        db.flush()
        db.add(
            AgentGrant(
                grant_id="agr-expired",
                space_id="spc-lease",
                profile_id="apf-expired",
                scope_type="project",
                scope_key="project:wpr-lease",
                project_id="wpr-lease",
                allowed_roles_json='["implementer"]',
                authority_ceiling="write_workspace",
                state="active",
                created_by="usr-private",
                expires_at=utcnow() - timedelta(seconds=1),
            )
        )
        db.commit()
        with pytest.raises(
            OrchestrationServiceError, match="STEP_LEASE_AGENT_NOT_AUTHORIZED"
        ):
            WorkStepLeaseService(db).acquire(
                space_id="spc-lease",
                actor_id="usr-owner",
                command=_command("mut-expired", profile_id="apf-expired"),
            )


def test_profile_capacity_and_worker_availability_fail_closed(
    lease_session_factory: sessionmaker[Session],
) -> None:
    with lease_session_factory() as db:
        service = WorkStepLeaseService(db)
        service.acquire(
            space_id="spc-lease", actor_id="usr-owner", command=_command()
        )
        db.add(
            WorkStep(
                step_id="wst-capacity",
                space_id="spc-lease",
                run_id="wrn-lease",
                key="capacity",
                kind="test",
                title="Capacity",
                objective_markdown="Prove the concurrency ceiling",
                required_capabilities_json='["code","git"]',
                authority_policy_json='{"ceiling":"write_workspace"}',
                execution_state="not_started",
            )
        )
        db.commit()
        with pytest.raises(
            OrchestrationServiceError, match="STEP_LEASE_CAPACITY_EXHAUSTED"
        ):
            service.acquire(
                space_id="spc-lease",
                actor_id="usr-owner",
                command=_command(
                    "mut-capacity", step_id="wst-capacity", expected_step_version=1
                ),
            )

    with lease_session_factory() as db:
        worker = (
            db.query(Worker)
            .filter(Worker.space_id == "spc-lease", Worker.worker_id == "worker-a")
            .one()
        )
        worker.status = "offline"
        db.commit()
        with pytest.raises(
            OrchestrationServiceError, match="STEP_LEASE_WORKER_UNAVAILABLE"
        ):
            WorkStepLeaseService(db).acquire(
                space_id="spc-lease",
                actor_id="usr-owner",
                command=_command(
                    "mut-offline-worker",
                    step_id="wst-capacity",
                    expected_step_version=1,
                ),
            )


def test_handoff_digest_must_be_acknowledged_by_exact_receiver(
    lease_session_factory: sessionmaker[Session],
) -> None:
    handoff_digest = "a" * 64
    with lease_session_factory() as db:
        db.add(
            WorkExecutionLink(
                execution_link_id="wel-source",
                space_id="spc-lease",
                run_id="wrn-lease",
                step_id="wst-lease",
                attempt_number=1,
                execution_id="execution-source",
                runtime_id="rtm-lease",
                runtime_generation=2,
                link_reason="source",
            )
        )
        db.flush()
        db.add(
            WorkCheckpoint(
                checkpoint_id="wcp-source",
                space_id="spc-lease",
                task_head_id="wth-lease",
                run_id="wrn-lease",
                step_id="wst-lease",
                task_version=1,
                run_version=1,
                step_version=1,
                execution_link_id="wel-source",
                runtime_id="rtm-lease",
                runtime_generation=2,
                summary_markdown="Continue",
                state_json="{}",
                payload_schema="checkpoint.v1",
                envelope_sha256="b" * 64,
            )
        )
        db.flush()
        db.add(
            WorkHandoff(
                handoff_id="who-source",
                space_id="spc-lease",
                task_head_id="wth-lease",
                run_id="wrn-lease",
                step_id="wst-lease",
                task_version=1,
                run_version=1,
                step_version=1,
                source_checkpoint_id="wcp-source",
                execution_link_id="wel-source",
                runtime_id="rtm-lease",
                runtime_generation=2,
                objective_markdown="Continue implementation",
                constraints_json="[]",
                acceptance_criteria_json='[{"key":"tests","text":"Tests pass"}]',
                unresolved_risks_json="[]",
                artifact_refs_json="[]",
                checkpoint_refs_json='["wcp-source"]',
                workspace_context_json="{}",
                requested_role="implementer",
                authority_policy_json='{"ceiling":"write_workspace"}',
                required_capabilities_json='["code","git"]',
                envelope_schema="handoff.v1",
                envelope_sha256=handoff_digest,
            )
        )
        db.commit()
        with pytest.raises(
            OrchestrationServiceError, match="STEP_LEASE_HANDOFF_NOT_ACKNOWLEDGED"
        ):
            WorkStepLeaseService(db).acquire(
                space_id="spc-lease",
                actor_id="usr-owner",
                command=_command(
                    "mut-handoff-unacked",
                    attempt_number=2,
                    handoff_id="who-source",
                    observed_handoff_sha256=handoff_digest,
                ),
            )

        db.add(
            WorkHandoffReceipt(
                handoff_receipt_id="whr-source",
                space_id="spc-lease",
                handoff_id="who-source",
                receiver_worker_id="worker-a",
                receiver_provider="codex",
                receiver_runtime_id="rtm-lease",
                receiver_runtime_generation=2,
                mutation_id="mut-handoff-ack",
                observed_envelope_sha256=handoff_digest,
                decision="accepted",
                reason_classification="accepted",
            )
        )
        db.commit()
        lease = WorkStepLeaseService(db).acquire(
            space_id="spc-lease",
            actor_id="usr-owner",
            command=_command(
                "mut-handoff-accepted",
                attempt_number=2,
                handoff_id="who-source",
                observed_handoff_sha256=handoff_digest,
            ),
        )
        assert lease.handoff_id == "who-source"
