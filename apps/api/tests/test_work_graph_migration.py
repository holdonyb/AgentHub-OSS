from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import threading
import lzma
from datetime import datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy import CheckConstraint, ForeignKeyConstraint, inspect, text
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateIndex, CreateTable
from conftest import drop_tables_after_work_graph_baseline, isolated_schema_metadata

from app import models
from app.core.database import Base, create_db_engine


ROOT = Path(__file__).resolve().parents[3]
API_ROOT = ROOT / "apps" / "api"
WORK_GRAPH_TABLES = {
    "work_projects",
    "work_task_heads",
    "work_task_revisions",
    "work_task_relations",
    "work_runs",
    "work_steps",
    "work_step_dependencies",
    "work_execution_links",
    "work_checkpoints",
    "work_handoffs",
    "work_handoff_receipts",
    "work_review_decisions",
    "work_artifact_evidence",
    "work_artifact_verifications",
    "work_mutation_receipts",
    "work_adoption_runs",
    "work_adoption_items",
    "work_shadow_comparisons",
}

def _drop_post_0010_tables(engine: sa.Engine) -> None:
    """Keep historical migration tests at an internally consistent revision."""
    drop_tables_after_work_graph_baseline(engine)

EXPECTED_COLUMNS = {
    "work_projects": {
        "project_id", "space_id", "name", "description_markdown", "version", "graph_version",
        "created_by", "created_at", "updated_at", "archived_at",
    },
    "work_task_heads": {
        "task_head_id", "space_id", "project_id", "task_id", "version",
        "projection_revision", "lifecycle_state", "execution_state", "review_state",
        "attention_state", "current_run_id", "latest_review_decision_id",
        "current_task_revision_id", "compat_source_updated_at", "compat_projected_at",
        "created_at", "updated_at",
    },
    "work_task_revisions": {
        "task_revision_id", "space_id", "task_head_id", "project_id", "task_id",
        "revision_number", "predecessor_task_revision_id", "canonical_title",
        "canonical_brief_markdown", "acceptance_criteria_json", "criterion_schema_version",
        "criterion_digest", "envelope_sha256", "source_classification",
        "created_by_actor_class", "created_by_actor_id", "created_at",
    },
    "work_task_relations": {
        "relation_id", "space_id", "project_id", "source_task_head_id",
        "target_task_head_id", "kind", "created_by", "created_at",
    },
    "work_runs": {
        "run_id", "space_id", "project_id", "task_head_id", "task_id",
        "based_on_task_version", "task_revision_id", "task_revision_digest",
        "criterion_snapshot_digest", "revision", "predecessor_run_id", "version",
        "topology_revision", "state", "activated_at", "terminal_at", "terminal_reason",
        "created_at", "updated_at",
    },
    "work_steps": {
        "step_id", "space_id", "run_id", "key", "kind", "custom_subtype", "title",
        "objective_markdown", "version", "sequence_hint", "execution_state",
        "terminal_reason", "required_capabilities_json", "authority_policy_json",
        "created_at", "updated_at",
    },
    "work_step_dependencies": {
        "step_dependency_id", "space_id", "run_id", "prerequisite_step_id",
        "dependent_step_id", "created_at",
    },
    "work_execution_links": {
        "execution_link_id", "space_id", "run_id", "step_id", "attempt_number",
        "execution_id", "job_id", "session_id", "runtime_id", "runtime_generation",
        "predecessor_execution_link_id", "supersession_reason", "linked_at", "link_reason",
    },
    "work_checkpoints": {
        "checkpoint_id", "space_id", "task_head_id", "run_id", "step_id", "task_version",
        "run_version", "step_version", "predecessor_checkpoint_id", "execution_link_id",
        "execution_id", "runtime_id", "runtime_generation", "summary_markdown", "state_json",
        "payload_schema", "envelope_sha256", "created_at",
    },
    "work_handoffs": {
        "handoff_id", "space_id", "task_head_id", "run_id", "step_id", "task_version",
        "run_version", "step_version", "source_checkpoint_id", "execution_link_id",
        "runtime_id", "runtime_generation", "objective_markdown", "constraints_json",
        "acceptance_criteria_json", "unresolved_risks_json", "artifact_refs_json",
        "checkpoint_refs_json", "workspace_context_json", "requested_role",
        "authority_policy_json", "required_capabilities_json", "receiver_worker_selector",
        "receiver_provider_selector", "receiver_runtime_selector", "envelope_schema",
        "envelope_sha256", "created_at",
    },
    "work_handoff_receipts": {
        "handoff_receipt_id", "space_id", "handoff_id", "receiver_worker_id",
        "receiver_provider", "receiver_runtime_id", "receiver_runtime_generation",
        "mutation_id", "observed_envelope_sha256", "decision", "reason_classification",
        "created_at",
    },
    "work_review_decisions": {
        "review_decision_id", "space_id", "task_head_id", "run_id", "proposal_id",
        "predecessor_review_decision_id", "decision", "task_version", "run_revision",
        "task_revision_id", "task_revision_digest", "criterion_snapshot_digest",
        "artifact_evidence_ids_json", "artifact_set_digest", "note_markdown",
        "reviewer_actor_class", "reviewer_actor_id", "created_at",
    },
    "work_artifact_evidence": {
        "artifact_evidence_id", "space_id", "artifact_id", "task_head_id", "run_id",
        "step_id", "checkpoint_id", "execution_link_id", "execution_id", "runtime_id",
        "runtime_generation", "content_kind", "source_kind", "mime_type", "byte_size",
        "sha256", "captured_at", "hash_verified_at_creation", "criterion_snapshot_digest",
        "criterion_keys_json", "created_at",
    },
    "work_artifact_verifications": {
        "artifact_verification_id", "space_id", "artifact_evidence_id", "artifact_sha256",
        "criterion_snapshot_digest", "criterion_key", "predecessor_artifact_verification_id",
        "sequence", "decision", "verifier_actor_class", "verifier_actor_id",
        "reason_classification", "created_at",
    },
    "work_mutation_receipts": {
        "receipt_id", "space_id", "mutation_id", "actor_class", "actor_id", "operation",
        "request_sha256", "response_json", "response_bytes", "http_status", "target_type",
        "target_id", "target_version", "created_at", "updated_at",
    },
    "work_adoption_runs": {
        "adoption_run_id", "space_id", "project_id", "selection_schema_version",
        "selection_json", "selection_sha256", "classifier_name", "classifier_version",
        "classifier_sha256", "state", "cursor_after_task_id", "selected_count",
        "processed_count", "adopted_count", "no_op_count", "reconciled_count",
        "quarantined_count", "version", "started_at", "updated_at", "completed_at",
    },
    "work_adoption_items": {
        "adoption_item_id", "space_id", "adoption_run_id", "source_task_id",
        "source_updated_at", "source_sha256", "adoption_revision",
        "predecessor_adoption_item_id", "task_head_id", "outcome", "classification_code",
        "created_at",
    },
    "work_shadow_comparisons": {
        "shadow_comparison_id", "space_id", "source_mutation_id", "source_audit_id",
        "task_id", "classifier_name", "classifier_version", "source_status",
        "canonical_status", "source_sha256", "canonical_sha256", "classification",
        "created_at",
    },
}


def _alembic_config(database_url: str, monkeypatch: pytest.MonkeyPatch) -> Config:
    monkeypatch.setenv("AGENTHUB_DATABASE_URL", database_url)
    return Config(str(API_ROOT / "alembic.ini"))


def _sqlite_url(path: Path) -> str:
    return f"sqlite+pysqlite:///{path.as_posix()}"


def test_sqlite_version_apply_commit_is_limited_to_maintenance_downgrade_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = _sqlite_url(tmp_path / "version-apply-boundary.db")
    config = _alembic_config(database_url, monkeypatch)
    observed: list[tuple[str, tuple[str, ...], bool, bool]] = []
    config.attributes["work_graph_version_apply_probe"] = observed.append

    command.upgrade(config, "head")
    command.downgrade(config, "0008_file_transfers")
    command.upgrade(config, "head")

    assert (
        "0013_workspace_snapshots_v1", ("0012_workspace_graph_v1",), False, True
    ) in observed
    assert (
        "0012_workspace_graph_v1", ("0011_work_graph_v2_compat",), False, True
    ) in observed
    assert (
        "0011_work_graph_v2_compat", ("0010_work_graph_v2",), False, True
    ) in observed
    assert (
        "0011_work_graph_v2_compat", ("0010_work_graph_v2",), True, False
    ) in observed
    assert any(up_revision == "0009_runtime_fabric_v1" for up_revision, _, _, _ in observed)
    assert not [
        event for event in observed
        if event[0] == "0009_runtime_fabric_v1" and event[3]
    ]


def test_non_0011_migration_failure_does_not_trigger_sqlite_version_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = _sqlite_url(tmp_path / "non-0011-failure-boundary.db")
    config = _alembic_config(database_url, monkeypatch)
    observed: list[tuple[str, tuple[str, ...], bool, bool]] = []
    config.attributes["work_graph_version_apply_probe"] = observed.append
    command.upgrade(config, "head")
    command.downgrade(config, "0008_file_transfers")
    observed.clear()
    failed = False

    def fail_runtime_conversations(_connection, _cursor, statement, _parameters, _context, _executemany):
        nonlocal failed
        if not failed and "create table runtime_conversations" in statement.lower():
            failed = True
            raise RuntimeError("injected runtime fabric create failure")

    sa.event.listen(sa.engine.Engine, "before_cursor_execute", fail_runtime_conversations)
    try:
        with pytest.raises(RuntimeError, match="injected runtime fabric create failure"):
            command.upgrade(config, "0009_runtime_fabric_v1")
    finally:
        sa.event.remove(sa.engine.Engine, "before_cursor_execute", fail_runtime_conversations)

    engine = create_db_engine(database_url)
    try:
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0008_file_transfers"
        assert "runtime_conversations" not in set(inspect(engine).get_table_names())
    finally:
        engine.dispose()
    assert not observed


# Immutable fixtures captured from the audited pre-release 0010 revisions.  They
# deliberately execute no live migration/ORM module and require no Git history.
# The source digests catch accidental fixture edits before any schema is created.
_HISTORICAL_0010_FIXTURE_ARCHIVE = (
    "{Wp48S^xk9=GL@E0stWa8~^|S5YJf5<YC$_LR|noh>B*zsMbQVreV?`P&%1R4nvEivyrlsSZ?73wByQXR<V_MtNtT`q7NOorzDfNoy0=^QBq;T22N;mDIWU^"
    "<DBA!_x!$U{i6LF$%<TbLFmj^S67v<9igp9>&<1H%l<BX8H^-Wyxob>%03a36sQ0j*=@-!=l<Mut3}(L$_DN3aTtiXwxK@pn%Z_<zS~;?*(H_afpezskFxA{"
    "vOAy2lW_RL6T-JDdqSz9zolfVRxH0i^h8%z7s2OnSlJUIwNZBl6TMatp|Ok&|EZgaL)N~=f#cNz<%QRi@}@4QtuWkZ&qvut)ClhyF{s^WY!IVbqxceZ>U4O)"
    "9}SfOCVBh07rbRhj>Lx35o!D-rXK+7Wdv2@fcOS;k0)pUAg2rL?XqhhbGLG$HV~jEcWWBM%qnJBR7_zCk^rIuBa=2+t`%+PPNv_N-^VbUX{T#sTiaw3>+XrA"
    "0d%~P@7ekd#b9AkY7IDGUA`Gss$1VMc(0NOY$IqnRKZ;~OGn&R5h=C;!@8Uz3KInaZ~LES4bk~!YbtR+13GOSIIXo_P)soBAX*ume##X5xBmwo3}UoMvTqd^"
    "9Rm7DRZ-rsBF04r9L3>00vde_I&$vdFN82>LvsV7k8k#N6TU;3u8-77y6_5jzF#6g7SkYxvExok|CrGR4_BZ%4g&gH$agnQXz}voW-$y`5i*V*c-hJPupVsA"
    "`cUR`yD{b%xBAh-x6NM5;y-ms#(qf6+}p<<vW#_yRflPOz!9;#-~5i`cg0o0l-F!TM|{KANFIB82x52ss!CaQk2x~TMqvn95K)^0P(ob0HDwMLFW|1HCv=-_"
    "RZM)7DyyPzdJ^XZ{g;$hF%EYZG@-33(8hejNg*8&+QH@%)`q*|cD3}%6StNS)novdJ?jwdcZyws`#C1rEhjT+#`jF_wEX24udZriF-&{qU8n9<9!8aHkVs2I"
    ";TYfcPaeExJ$wuy-C{nskrYSI&U-LGYUhEyn6?!go5Hzk*PW!}c~rSXa)v(OWj7{uA@t(O508K9z(tqK8+^H;>Sq@JU1~izb=6xIb)5Ktu>g#iGG~w#OyM-|"
    "4Z8p~xUCgpg4;lLD4V7DWBOQa#yoi}XtRQ5QEc0DlW`CVD(iyCR>BaA`Y>7G;cbAOl?lzz>;Nl!kyqV)j6;%P<z0*!<u6bb?hNeDoa5@Q3(j>G>#))x?xwI&"
    "he-$Jl7wMfHz10)hRs)_uo<)CypPraue^B4BUXscla_wSAj01KC(;)Lm81zJR^o2#QA_3wfvR%p>o!iG;J^>te(5s(-r8l2ROHgAEoraN*Skwb+L9}UJ^U$&"
    "ySGE;^`#xbpHXO_&PuKHDb3gXmctb9Zen71M4m!DFe)^kEk4ikrtgp74ZlVtVnb_3LN;j!Iz;b_m}&eCCzjA6sRYxS9<MO&yklYV$iIz9O8sU+6Z;I5x?QRv"
    ";%g+n4&;G0NOl2meHg-AWA~N|Cl&>g>?nE&U8zvwdCo?xE-5aLETZ#zfjVhn$99epV0>z{25a+fE~y`n60UKP5UmCL-n1?(kn{Kmr+)TXj0{LKO4LWP#HP6X"
    "978`md&--p@wfhv=udhFOor#=@uH;_)QN}jKwnKU1-%WnF)27WQY!0n2tgNBfRVtsdUUD&UU*?r4dI11YcF!!PwNipONih&q&h%8L7J|s@i;9BG@&aDj`7g)"
    "i~L-%f$||8=?nQG`WY5VGQYexs$m-X_l>!8=Ck2!;_H*-x7dNCNL~Mz)h}B~93kNuSg(k^)F4PAN1-&*Kq&gI=?#}t53s<oQ`44`N?OJ0f9;VRRZMDAX3Hro"
    "H!uN1d>0@}1S(OLGsg>1_E2tbha&=gJn=~G{|G+}QtiIYjCii@brE^HCEfuXX#xDGFY*);=*^_<ui?cvevMnKe?XchAcl=VBAe1I_W9v8jB5cZbYrP`s-%@C"
    "laxA+RWS7ByuUT$_t<9auTvy$qMW7*8SL?hUD1-w5{)CQTk>-e<*YG4E#K%m<;f7F8pLWow<s<urYtcz<e@5J^nxX{$px2?&XbqpNC@Y5DUZ^VB8RzwgMh45"
    "d6^4mZ*8j9|LM@z#{_8FCt6lrrl1*v{N+T~(G^)#>Bb|6d-dE@U6dpu>S}_*U<w*uVq4?VnH9qPO0}tZ)tLw!tDQ&ca#`J<`rEeh`8gMqVcYDwQbFS%ECRo5"
    "!-6`j<5vFW>JTQ{roA;rZD2`g#FabD#s61e#Om9e^Kf?>>3r$j_@O$rAvMbk>VyRp`#gs40k&YoX0puG4kitgl&K!jSc$Q64^{!hPUnV9^Ha$-5Mc^8QfOF+"
    "R${xcYcmmJ(fz7E@!Qnknrx1yc1qGr8Sn^26%m!pNoq!1un15m!%Ws9u>8f=EP~JN+Qa>j7P0*()rpdgkrRWduU7<KW8MZCnWpW6mfo)k*i16$Z{Zt<4Ut^1"
    "Ad}aQB?AD@1$<M_A{wbU*YyXR8#gc^-BQNjwm0*yN6o6N#d~7&ZN&hk*B7WQ?jipqw_vNLrR&#%vG#$XT>@2cqTw@I@m#Z~<MP;WC1bh#>rwJ0Mq?qjfxyO~"
    "6KreA_F*cEBi%<*IGN44pb8@0x8@pM!kJY7RK_t2t(ZRTvWBvfzXzJoJCfpUd*<<z{{i<jIMegaq!lgZjp0*}KO=?TA_k`sw1rcTC%bpWrw2;Ji-7*<)Te}y"
    "py&h0p1gW(0$*m>45{tPwNnJ=X@<xG?O+PUhb7VlzwhnE=o>Yk%~=Nbe*|!8HWOOGlUm{VPSzD4QEK>VehLeW$OyiO-sk#dv;OeV)Fh<l55SFht7FDWg7aB;"
    "R)xT9V1QQve!&C|Aakj=GUSUWS^%nu*l;<;tX{Plw$A~opnWw;Jx#u$^4&61IbjZnvVX<kFQ5sG63$?D&T$)P&WDyJ%hGHuywv$gTj`1J8En~~bH`Cf@yWG_"
    "qjmd)Qd&b1a2HF=sGG6KuyniTP3kJU&uV4lCN=f8x_u62Ja^{t8*wLG%G0mrnuPNkPV^2)oLk~I(rG5`(ULBERf{oGur@u)hp2tK1B%}Bf;=eo>&9uPua%PC"
    "oK1N7LkhEnslz!EE0ON23LzIr%pV}p+qbAR7hs8Mntv7kDS4DdnHQzJV^V~F(<aOx&d3)DEP2fPc(1<uH}K9uNIT6J!P={iB9B;7&8k`Uc#SEA>bI~FD%tsG"
    "4Pn)P(1a@uH~Q=lZ>|g8lrxaE##PIw$uW=WXC^%$q5@uhRf~86m64v=Xq47FFfF@@wOmYWYMJZi2AQ_>4E&&VvyT`!@`g_4D=0w-Xcy0tS)Yd)GA^BFxht+l"
    "6q|i0{<GBZB8F+S1#<$EoWRt{$*-ZdJqI^b&I|071rZ*>PCTtWOoAo2(DjdZMAFb2TX=iQTcW`qjsqavZ4NQa1}6xrlar0hRz?F#OIA4aQZ*fnEbXuX99wu;"
    "8u8BHHQeugcWE5MY2+R&pWD+MB-`XSG%B8XUojmw4o8lfPjo-<<6p$U1_XZ;1$qPNq&A9aqmKtQkdH%8-vk~QkAAjAnq~z}CYM;%f{s<EZ~Vu39Aze!`4ABN"
    "0s80QyTRUp0tQhqhZNtSR9zmek+D3vlymo6H?xaWqi&<zc7x~dG+(>ui}w*ei-)JfuMg)qES;)mn%FyGYrj=V&*KTN`an)OZFQZejfCbDFK}P--uwW!%&aH5"
    "@QeAdlpj(k`_4?(b6`uxr6?wu)*5q3%ph&k%14{dS}=1Q2u7ilc$)ImVcUNL%sVShgQWfCcH?C9VwEMof)G#{0TcU!5kH(xn7<@A1LAy8&5`t594&WMdWw>G"
    "%;8_F2kH2(8pRQ(_`&~pDgO0z+j2<nUMm*m+9F<eNBA)xNkd1_&S*75c)uq=bY3C%Vz=7gZW5*tukd|MV<ci7YNw_*+-8BhA(h|)%{ws*WPO{fr^LJMBgu7F"
    "4-R-Z)+~pnppa)mi^Q>cP;|jpzb)-8xXPA~WuqB|*gxS?{pUdguUo!L>ySpv3P7-Ir1bPI;HNVQ&@E@&K^q-8{wz>knU5|lSoehVk>-=7Ya6>X&pn4Ox)|3A"
    "T757pSI-&xu&=+2icM|7VIz%DR*l?X;L%~o(K<tYrl_NZDWOt}0~<vM9XNgE@v0hST-p>r<M#2s)K#IzNcPiWoMzIpfZ<h~^a;inFnT(@Ne~MK2{<Mg@IZ3X"
    "%Nc@d2jmPuBt}DL^R6LuWKJdf;q#`rtnqk-c~hZ_dAQg3U_A5DR>LvN%wu6;Yzi#pOEy7H)j43$P<gaVqjNJ{D7gEm%lMyOYIa3*N53&_yU@|*?Ves-LMgov"
    "vVGX;DPww4V#49s)sz-|$iv@{%;C20VhMviMUz1r9;q>jxC>w=TTnfw4n?O9l9ek5T0sR>a~r=CkB-u3Ye|>;jNIMjNn|$N0P1JP1K(OGA8auL@^V5IFdM=r"
    "!w=SC1efVe<E0NS=7JP=%pD(VhpEH>NUoiVn^KneM-Wp`h5mrL%l0snEdn$PKsFI$D5`^r6Vsk(kki2>csTJhU(1{-wF@LbVAg^b%0|f7lsWb=jS}yQ$ofSi"
    "75;OGY|-vNCk98ie^+XyMEQ-irxP=eN}V|Bm+2EV!7x^|+ohe-Iq5TR$yoWM;MfqQuSOrH2t!U1N%pH05I-o$7v0nQU(?|euk|;3F7Y;_CIys28)Jnpgme=g"
    "`B2XckU^My(}%4+qdJFqT#8nW(bV5eKaZ!`7Q|$Yn+e-;t!po~EZ<8`vlo0Tp}xofq4<<(!OR=0Xc?<H_gA_lMG;|T_iO!4m}tm&Z=DA4JYjH%Kp36qMS6<p"
    "-)C!xQ`Y^~pY))%)%o>f>*r8{(`*6IGgsb0%W-ZtZ^~7PG&%a3t^Y89OP@3#k5NN{IZ7f)v0&Q8>cneoUYJXPJW}wHpeja>xjW%-#B;Z?2JAK8dQ1LI5upc#"
    "{NUQ*$>(%;51YH{%)?T85cI6(6?>*6LiVxh_7vSFmVQOQuP;IB?GJy_#@4?W!uR^~_ZpS~+sPc#kcykzY4!g}E^!O1Y?z}r2p-gLLE5}a8<NR>IVknKC$83s"
    "v1bzdU7{?!B>uGyP&YlRke)W=Q2ij{lFBKy0B1x(?jJ4AS$8x6_%zDW^aRgi^`4g1KI8f-O6bD<So`cy;<p#U)V9KL1iU1*^yGZC5GqSt%a<O=q-^F7picX$"
    "p7@#}dq#bS@2x${<o2gq&_aNyb@Xwlsq0Xi5`+D3Zk`mQyrRkeWEt0SxDXu9?)e#h@zw*ryK1%Dz@OUYJNfP`<35<~HGyv$r~SoMZj5CcYw&EiQRJ+UGO^=*"
    "15M&(J-f`OV&UNmWzd&&t4o(qHkA7!x~M(Aa}LdWENWZyD~a11h}`;gO@u1}BDZW2jrrmOu1dWgpb5BQB(snTv!65L+n^t%nOvpoQ24fg5iO;&)j>|gDW~@^"
    "e97U8TQ6YS>58KHe1tC5e#0~`v#XV3$BSWMHxRcNqYm2E(H0@kFTKEnGqN+J<U;{;_>Wqg^&;p;Xxjdzc}qHBJjBB4G%u1*KQ9a}#__C>>~-aI5z)yn)DIcy"
    "I(Z89>QuY{2XCMBeEbZ;)TBjFf82ZF+Zv*vN?sBlIwuRSpDx|WBAcBfYZz24X)sq!4fRH)cmhNme%bKxWKi)&oCX5!+X1^F%76U~DRONwyOYu`+dcS`v~IZM"
    "Hf8JVI3k(K)>yRQfkt4g$oWDY(eSJ#Vh8s;D6(3i^8JYiMs6j@<S6m%wswSP4E`-6Xz%S$!X&b%j;eqjg3W4cUe6-)o+@QG5re(^?kLs3k|&OEW1O^!hJ=n7"
    "NYfQJO+Q>R7^P|=g-I>LHb7C6vjYg@=X*=|vYs{9_ahYc#L)H0Toh961J{zT4IFD5oDb@s8eW=2LgMj<981s@NI{e$Y?g!~6BVTM2X@}nM3ON+ANVga$c3-*"
    "o?R`uY@ns^oFN)NXXamjm6)%^7ERjNAll+AZnB5Y<u;kvvmUg-5Ji$27ca{B?i)rX=Y3v`Bln9zgT9?p2p42{$%mZ)El%ovT<Qb+3d}`kauNS06_BphyN6`O"
    ";ZA*snob(XdH_<&3osc(^Jm-*KR?30Y@TU>D2CJJfK<I3tvBl{LZn&v6KrD}ICsN#^7parw;pb|Gwm7aL|w2($<0P3FMvR@aj^DMe7#G6$vPx&8k|0XW|-PP"
    "am>U$XL5DC7jXbEiDnG%RL>q|hB16)%A43-q7XnRl8ECqe%sN3)QT@tS>6y_4=VuijC>Ns9+Upz?|v~^(;MoXCW6pcEXS2(sCV$B&G&w{>uE@=^WS0jhUG5K"
    "2!ip!9Byc3pF)nuGpdqZ>@eo`5&qSK#MMJePsO+$_Q`0>$j!bXe}ugenSgw1wsr5;E3?IT!&2Jjb_cu1UHjKdqVcZ|$=G|8quf=*UAyVfO}^wxq^9^H-q^N`"
    "H~Y;zdySKO9!Hoc3+ijgP*EbF$Fh+=VwPjp==6%8ss!@+RzK1#h`4Um^MM8;ja{bM02@P*@&b?vU#6Qpp*rOH_zA+nZ0K{xsbfvM;^@_NfPm;Dh4k~M-jl7~"
    "5R8ttyEllKnF_<Euk*4*YY1k~P?EwEhxrQ5ZrWV^(g8JOjR~oxY_Y7&f%~S@l3ZaJ_<5EzdxLRY$iwtnLE2m9q>*%rZN4%ADBezNs@Iq3!pgN^{KK8qu{5!_"
    "pj}8qr{SNVgj8_=qP&rKoR{A9N>pT3nLQN6hZ;Z~6{PhWAogTvf>v`xE;Ugb6<Nc-Rvy^iGD$Q6v>pJ;u&1xjHL*%eJEv;z+O#)y54wh*i!QaLr)O@L4B48q"
    "MpvN%S)hS^>{c~4hYn&yhZRuT^2)AYi(0%Q7{7jP)<tRbwobdOH$sExXAO23ZgI#Tv$$mGX&ddfajqgJ#j}rv!tVE2TGRdok&t@dP57xt%HqwS9^s{BK?r_E"
    "kTc6x{g}4tQlp$pRG??#(nj+<zdeGc`xX;mR~AY?YlbPO#%9i*$F1?9m8?UYw@=s>=t}q(;8h1M5a`2>c<Ua1wD)Z_AhPCCtxJ+6ru{{4!N})&)`z11I$s0N"
    "AnO8LiWj44L7!?~cC?B`erlMR5DxWIt(WUZ>+J{m%giI2SL_SN|GBA`cV2Apvwbqv@^6is&tJ^1Bw5Z&>`6`*?TbyLEDzALtmIyb8IR+B$xplx)2N(|sQYRx"
    "F;Qdo_g&%9W5$HmT>%0ddh&sz?R$pk3@XEXc3<cl^(Ag`YE1dCy1tjT@fZxdM8fQ8t~~?)>UFZUln})Uzdbq<00&gWByzyqoshnQnViW#o%n;N?wx+Y4AU|Y"
    "-G{hmz6q@qa7O$KxNr720RY|UAWn&4pXH&*T=z=4v04${_i&3af*!imW&>Hco49PoN4v+js;FQ15Z|};%dhh}F>CoQQ0HqCp_5^LXo0-*83al$^MussX3Vah"
    "jpup+1{*a8q%9C2B$!ETB-K=K&I$fmQ%&oTdqDN*FTbNH%bGM;4*w=TK!BsOGR<dbtdL7`Nw=r)VAkKGAv&KqYqGd=zV2{~qi@4OJwE)nPVo*jnkf8=Xv7gj"
    "p8$4i6czZZi#CgcupNLAJLm+Nt!7{h#pJkp$rE}2$CD@41jR6Z1FS%qcvC&YtZ{Sl^fbGL`-(15f#<MG7GqUW87TF6mCwm63&|x`mxwy^6hB89I4<mzG3AbD"
    "F?}9Dhop2rA<(#T3Y`;ju~$Y!`0Myoit1YV>Y?W^?d@N@O5>?$xQdVbK?^9yfvt|S@N^B$04G&N)67^iP%ND;pN*vxm$<yY7#3}OH`K_g%49ZF+8OkISdSgB"
    "{RIT8SuM#FtanB@`L==P5BM!rt5*5_g${BE<+x;;$I|wF0>fdAwCEcpXhfCm;l-(ay6=J>9-JGU<M|nLof%7#_!`Ep{I2lCJ1F~Fx;UgP8)O1N;=a_!|4#5V"
    "ueBpw0FOw>DRS{LpizkU=fg*<Q^|gVN&G`2I`WsGcPdhKrrA<AKRO%v__F6Bjso2|u+IDo7f)z8;$|{F52p}ZQ#_k_G;doV3qsvBUv-bO*`}8A=rbN^2;U_l"
    ">$p~W$M6E2{&w&iDa3^0H<&%K!Go$m^sTcVW4w|7-Hk|-Z8NK9aOYU9BzQMGfS2*v&o#m2r<2+oK3GVb_I->%ZGAmQX2KI|^JjieEyd;d(es&vUIAiF+IApd"
    "ScRya3ofKm22%h}u8`r(Osg49{Pnm5*+*$G(+bH__iB(cS%`<@l9H7$?Yn3P&$&y0$#N$Ki@&TH&rB=5nKwr=^b9r%s8b4zAlkjp{-)bcp<n^jAHegSz7R8m"
    "h8X57eXU%Yt=0=3dcsP9Ex5zyqy<M9d!zFY?LFx-Ljl9l5!d`SMr=g@8O>RK@Uau6`CqB8FDCL%o)IKm9R0GHn@=%?@;OcL)T#7#7XBx5+L#S8i*sVneq;1c"
    "k~<Bf)9`xMJw4uAdiw8F8ZR4~&9E5FYo(X0mLkZFcY5MxF3p+PY*5<_cAU8Ts<0T=s1|KEke*A}z5S@k8dt9GYWAW74nwJui+TFIA-#(&-C}An^t|pkK)m&s"
    "C;{VO&>Sdge~yMnIf_48rR~CwiO*zo1bmfCUq0UmbE7QZYKZ4vyZ`iRhY+o&(X+k4OU?*}naEi1H<grg5xCrA?X5P9HPCb4<Cmpjk#&&DAd8}G>hvv&t+n?6"
    "7vV6aN;8P#TCA2qh&VKtqM;b}B6({!@pu=m3%D0R@Ez_H3n0wi`*AAn_h;^rduEVj9jG{3KCy&qR9bT{%J(h=Ub=Z|QTYsBPMe<6n!y9+61Sel;`d>-D-beE"
    "soI;!6{iOaVmGQplFGSex7al=@KY{jke9;#1O}sdsdEi7HzKduZ!$MysLIt+kRhCP>U)pjFjubULEYA+J&d9`E%7#XqsBJ(*4*$0!hD`XR7z`IXK17%gn$-v"
    "d6Z=ymZevzH{D{0Ps?*cWY_<%k-+Pk23zImw+OeJ>7ze>Vl1#;KlF(Reg@!$2*cd9O|#%}>)(PVw))Fk2#H+(&L_O<TkB}TH8eCuM6b(*D5Vg@6N$8mLQZU^"
    "2F)~<0J5sET>4qA2FIWaJtuJB*P>E&;iZWKI37~KVb65|?)o$*>uiAA?h}Cvxb5<|qoc1IdFElP<?jXaUpS9xZg0sxFOpkObc?_a57ryxV|!*BXaT2%I`$>-"
    "%2J}JyBh@mKnphtx8Hzl(G%`k-3~)?s}H+8wNg&eMj4hcf{*|$u;0b5rSy(c82IJY2*Z=Ee{hI*{xa&Yf6$Loy;7qpPd;}HnY%bH*0#N1(f2m5VQIe7AoK02"
    "l8Ox`@oTg3<gk_h5orm&hCG}{?iH`Ws%Dl6%}CRxOU}|h7jE#$|D$*h9PbSKDnene*|(u@jBgxOfkr^RYKH2~XHT2{FnDs^3k@EUf*cQAd9y-jS^-K1F(A-Y"
    "*N)3Pi_JN7<tn3XOidUUZ=;&KYeAD$Ezs$?fyreU4DgjjM25q>TB$T;fpWntD4jRKdNbo09sV#46T8<<?CIg#anY`KVs(QOx&$rMk!sB0;6fWy;b3{}fJzaq"
    "^9e-3M0E+^<KtsM;gpMYQoQh6@l(wPe*U4qHF)aEtto4Y8@ML=>M>odLS|<LpLj25ZllLls}>Z`q)1sUBTX=OEXSAtx8cJl*;8unkz8r)87L%!*`SshNhou-"
    "3UrV%w|D8|MbAVw!^!=(SaerK96@|k>Atp<OR!C%)pxb!K+0Meaa+{MaHB^NEgM*D&Y;UyL_UQXiH`!|Fxg<TwUQ)Kxzhg~)SIEt+(XMleZH>lo3TT+JLWp}"
    "Rf<?w?MGdpKzCSAa6|jmFi5Kc|FI;<L2l#4noTu`Pup=-aTJB;d9O-R<}7*J_we}V+Hr)=Sq*`!#F)ChkRwttrswiw`2XzanyPDnlgCQf^~TO-1-&lc5r!)="
    "%_sph>@<rSF_1g0QY6TUvIN-}bRx6i7w<iNoPqwzw?JrRDEGvG<1CC963A{>PoyxX#<rwikl%-uGjPZh(eR(cZ1pPGx-GXJa=SrCdQ4IJN@*~pN>bC*lr=;{"
    "x(XbkBPp3$e$CUL*CF(RBEW<X8Bykg7S|aPAoM!n9aG|gX1uN{!L!97y|Mg+H#+2P^A#&2MLGpf`ufI|W}I6?0Us;NR`mc@f&b-hWhn6?w@p6TzOPt9c<x5w"
    "mLY=T0N+NQFf~A{Db2UkXT>brwsnGn9(h{?l!UjE%Y76(e^BjH3vY&Y&!kHGEX>(X!m$@}D|@Bk)xqlTaxX0e*D-YX#VPH}(GPIGG}s|Ryxi(k`0~|83~gb)"
    "<mT;kF;0D0@qw$D!3JU5X^I1*$*LtXzNE(cutug8u;7GD^@W22wwr$UBpeU+z;%q?X5LbwjXG!C>QC(y>?gk9D4UU!-h3U-YPeDFR{_GcwEqIA5L_xWS+w%r"
    "PZ{2`xmFxrXZqTw^UZ8!q(_K(fx`s+m9|+~2DQ^CUQd2y_a6+qfuPT9R=wdy=<>eggHnMRw0A7-i)Eq3e}I{Hal18igvCi}PSWvlwOX@*Ol5`zNX9)|@YHmy"
    "ZGmYc&#6d#8|^yhyW8Zb2FmSR+`_H-OP(>hE}cI-PG>LB-5;E_5Ri<mm93j2%^x9wfwGX(HK4sF+ScpklFjEZCWjlK(P}skk?erQJS0V>2_?oY!y~lN(DE-*"
    "Dx4zdaKqaI_b$H3FwQj9`_W%q#DU8+fH)2rM$K1CITueP%JN7Wg;P?03W4;Tf~;p&s0^!4I>b}nx>jVx{7-n)P5?H!<rSE+mZuo}PqKbq{vSBWRbN70|5>)3"
    "4iFfpdqF>XpC>02YwoeWK4RGdYTQnM{1QSc;g{{8D`)O!-w6N;kBA+jYAh?FuM(QFo+9bhYC`|W1=MWsNxlG!Q0&4%J5Y6yU#}Y{y*Hvf5^JHA!Lb0A<G+C1"
    "!7y#f;K0|nbMN32zipf~d`^U~raRzy*M!~$Iv1J;z@P<ZSzf3jkM)t-{hz?>pj{4T!mag)+w<ITk%ZhLlJ%y9r@1A93}R;`NRpR3W{#4IB;@=v1>ZEb*RE0}"
    "M!JVXj#snd0D!iGL6zvDusQ7{-v`Qbjs?3Y@&b-l+<yti%vD5;ikO3&omxB!<BdMXmu&WIcnr9_c5%vt71o9=?ClBTA7hKJJ4}hP-g6`lnhyV#N;0E&tH_aj"
    "qcUizpg7K8J>qGZ+I~sZz&lPLVlq3%IhZOpB%f9HkW;Z$FWemOtBeo|#x{`8w7|pyW%A*HnyY=5s@|7Y82w8z=PosyrH{=CQD0Qtd5Q$wiR<XxS64`f;%*b$"
    "*Ba2qWGy<;zbWx#*`EU-{2WBSz=(}`#ZsdeyTN^8&D`OjB&(ev-FHsV&C%p6DM%mSO|ho6N%u<Xu!Ij|l$M~$JDsTIadoFftm!~Y|BEe-W2QL@!eJ$`H^eEZ"
    ";sq~!C-bi&U;J%lZ@{-u;&K;whp{UUhV-!eIV)(S-l>vrF7x73MwR;VYnCUMO@t~W#L1IGe8>{<UgPoKNo*yd-Wic-bf=$23jFLyxB$)8uD<w23zwFjt;3Hf"
    "kkWJQHkeBT&_|R0st55A%$=*m=asyb$bMU9oIf4g1$Oze?wR_D?0)bT!6preD?>W#r)6IzKqu6eE@xYc2z;I&(N>%|Tmv){k|*urQv$bimPD^oa+SyT75IYl"
    "fnb|t++W_1pEC@V^9#60s?51<PPU|}Y1EbE+U0x+k#c(X4duVq9f`4#PVKHw#&}&9$2>ebWJXR1_WR1@`db_*;>il@_EY(~-0noDcQxF>|JF~#SR&w@>X^||"
    "H}<o4di*GA(tzL-wGS!hG6G1x7c}J>EbGY9g6JJW$H)Gcs~VxMr-qJe1xh!N61fAlAp)f)4LTL^!mD$rQ|~4+m_N+6@Kth*F{-s{Tz4`A^kJ!s!B&H5dOf3g"
    "yDugjqp%9F{%3hpVj}nw(<h<U+nkwQdTsEwOiKAoW49Jj{BN3082B_HyW5AT8f3?@`ZFrMZ6!f$T%{H@;~xsJR|LRVzX3+p2OfJ69?WZ>s)Lg?#6waMTy@`d"
    "-&d8hgsjAfrQ9%Gbp7+oyYyk`j@9PgUXA3M=pF7c{D3nYLs`mo!Fkb|a$57-D8p#YkmPXdC`u!fTulu;O`jLV36S!k%FWog1rK4dLZZypBp?6yVmMz#*`FZ;"
    "(}J^uWUQg~{k(wMwU)lsp;gSbgi%_C)2&*BhT|nyft&0-jLgm``&j5goLmznq3HvcJv+l;i!)~hirG*5S28Pr|L;$k4s*k|FcyU4|Aq{xGbED5sJ_3-V3@<_"
    "izC>q9Up!%`HH#gSEXcZvDtA8*%7-A8dFI3`WKW>W8JVXZgtcLl;jc%DD<<RD{6a<R!ei|_#d9Oasxwh;O1MAONO)3SFe-wdn3Zq)#mOQnzQ3xCp~~w?}LTy"
    "nyx)pZiU+wL(1MOkQPW~sJBh=6+0x99OiXJ(A@l2xrkdi&VNCaIe|^9;E~NyW0%E;WYn|RiS?KN5M*1ip(&+QN7SC*Va+N<RPsle6up#D(#%MGt5D}FdPq47"
    "DvV2C?pH=lQ6Ou07(S(mNKh_9(QVji^hB)1hH+^Io&jy9CO$N)%8#NUijWV9j9KIqt>QXjpal=QK`c^oLk7iNO*S9^6%PNLsRl045(3pr{?Wh6ru)bUH}6H4"
    "Y~uyoi4*QfzAPHfLqeG!<>?y`(+<ZpqF>}zXGiTtChV2PV!5)~!_lSXD6MO0SJbLW1HCzW8)U{hhbHUoo}pV?Kc(3?6Xe$a4_Uz7=|{2(@cMU46cOSO2iAoR"
    "yGNDzUK(#<69xLht&}E%u-#UCE&&)u{E*q=F^%Cb>%N#&c;Y%~2nUg#uLxaetbzb*j&4SL7@Ql!uBMDpOxd)_hAbmEI91Vt(>H)`TS2U6EYyWD#wdS5`IE}j"
    "H(CNLZQ=GlQfe!DwLN}AREwoa&!fY)uKCeQuP&23Ghf`4`$r}1Z|9WeN%cEdITf+do-gjH8FT+iOyKje3G86yNX)y=-z<|Py@C|@4O%Z%BPD4-Bk&`RQ$5rd"
    "@-<@t^GT^4fz)4PF2dz_h)qZNzcaHk|G|i<-$ucbVjZTyFaWS2$Ge@*(tBNzCL40~frn`U?y_5aZi(XKa1>ihgUexIsTs$h)mYZhKu!gL`BVbbN?AeRfwRw#"
    "mr6Q|u^3RYL#sgA*z$g*nYm?qUU1;ZuA$B%1sy+03&6IM<;bybPyW5dV*Y++a+AuuC&A-T70E?EhzuVbC>?R6UhR4L>s)F5_mk#Jg@%9EGq+eh@4JPlwX2MG"
    "W<tAqXY^5}$#q?>Q~ln8+g#D^UST<so0GkTFjq&?eOL(krp}eKkK+=<+#u0nc(v3&BXmDTwFW+<71I~LeuOYa`)l1$t)DTBeJf)pWyNJ!;FRjiZ+R|ydD$0P"
    "JDk?w4(mxWdS&ZImjuMpHfY4xshW30c1^vu-yk_6nY<y0SqPye&2<X9=0L=sHt{!N4wwKQb8C~8Pf&{hMgD>04^6k9(yE64$W@ND@emz#yOgG4bR=7p2?u#u"
    "R?JUoM_m{KOlUi5Hl_sr!u1gWPT4#Hb4L_GF@$kHtxe%4PmICdhy2clEk0(rsxsSnXrfn&tZJpMNT{K{VO;8g07rW*Q2Dv2o3|y3$o{^^I$(YNDcC^7omWt2"
    "L{AAPfQIcg#ho6t>a{gzHXHdxktsJyEf}NYy?1id3n%ko|0cCY#5!2`IvENeC*l?KnE?TQLoqs-)3}TzyZE6h{W*OG35hig+KXN+v4hRC)$V~n1nH0Zu^>2("
    "p1cx%j1&bdLRA29Xg~YNd;Z1YE138w8w;4GPG&>&EHlSwxyH`q6)3(T76@J&C%;w6Wx?qTpHK)A0+NoyTmY^Dh;uvSvZpZ<{U1S<E09$UUZCg>91#Hey8L9a"
    "C<-MAyR@g%&pq`ei5*x@{9JE+I|t@$kNm}3)M*$Aue3G*3^2D|@L{HivLFZDQ?Fnm@?-e2te#Pkt>=!OsLuX#+#aPZtTE*@$?qc0Kx?1qF9=l{2O*RW<ZnNL"
    "t>sV#cPp&0AL-ki9Gw0K_abk%$%ZB(j)q-H=*%A_ZjEMK{za~PNUX6C<|UML_b2lhNdw7X5FW}j%;_HWc&pj&>;NF!QV|O!+_Jq{??}+cB!tHWOL6W&pWSm*"
    "C*ApTutvF}zu!RY{OZT@6OLNFwPDJ>KibpEjY{-)FRXjCjN=({xXzK3$J`jmFzPKS7ABi@wN<(24+B-)a8LjbNM<L65uQ`aHwu)*%QQ>VPRAE!;gRU1`Kh+E"
    "QfF@%WQ;`7$zOzBiV=H_S$a**jW3HU!xSj^ygqpn5Y(NmAy2BP$7$cU2W1n6DmCb6(V0d+JI*e=9x~g};u3_vTtK&rMUa9J<}pR#j&_t#T~k6}dbn~B23gWh"
    "Xc6fgQkm9gVy5uj=Y5>5f$U;_WkFH>mJ^u;Z3hnS`Bq984gN~J3dE7`$}mSt<`$1naIfC2L?ZY1|F|SD;aYZrW%ST!%_}S(gQyQedN}+u-e4t^P_0rKfD~ki"
    "K0;OCOi}L;3KFGQnW@DL9})ELbDd^gAo}L&L(6?>d|b>dr*9Fyv+VeMw0Zz!fKh5!#gS1;I%+ZXH)mQ`<leC+0ySn~9F2u`9<K&Q8ia~GMXxcxPV)mQ-cM`T"
    "yl1o`Cq=x&A(DDiQvKd``TOZHfII@(#ID(mHhzJ^3OA;4E4<&eZX3RRfWg^!jeFVv6tces8(wf;Uls&J^Ct1gVHW{gx6=-Wde?A^Tp`A>kHQ6%9W!yrpwX_O"
    "lwzJQDW|o#vY@j}(*#%jJ+IicPQsNS8PIyaMvC6%JV;qL>o7&)?vccnU({E4)$mTfPpn>e@g+!<b&j3ihrGb}o7dra2>f{qO^(Ju73qXe(SNjCdktyeqMjO}"
    "6N(Dr)ilmkIk?&i)L)TT=V)`HmrfK=y=9`zLdNi~DCv$I+EZH5B_ULK)NK<^`%}J7DncBA+}hlLZ(AcUkZvX<7Wy}6j=}Cm^Th`_SH7f!_$atG$Sa96O&hpH"
    "L3%3sx+aYxUn`g<v(aC(OQo$n#D@~HVI8q_p=^F1TXhx==m>U^wF^r>jL+uM$KPN>n|?;8yhtn2Mr%HHyo#EuB%gq0c?mie@A!0N(TIBF`P4OcjdC;um9ch0"
    "=YT{~8Zc@8>f>g-gD^+>7gPIB8}b@W8dwASy`2S_?J~Lt10$eTB(AmZXXh=b|Ma;(cm@>sqC7HPp$J5<^x;oL<x!!<qA;Fe%jZURChR)J@WkcAhQmss@2HyJ"
    ";K@!p&2cwgxdgHrj97{1ngWSmT@T-*jO+8kVW5^l-DELr8?0+m)L~*-FRY<8YjmBH7)snU-a{M`lS_laMF0Q*d~0znz}M$B00G`y+rtq6*}mr|vBYQl0ssI2"
    "00dcD"
)
_HISTORICAL_0010_FIXTURES = json.loads(
    lzma.decompress(base64.b85decode(_HISTORICAL_0010_FIXTURE_ARCHIVE)).decode("utf-8")
)
HISTORICAL_0010_REVISIONS = frozenset(_HISTORICAL_0010_FIXTURES["sources"])


def _create_historical_0010_fixture(
    engine: sa.Engine, historical_revision: str, *, project_version_server_default: str | None = None
) -> None:
    """Create an exact, empty historical 0010 shape without importing live ORM metadata."""
    source = _HISTORICAL_0010_FIXTURES["sources"][historical_revision]
    assert (
        hashlib.sha256(source.encode("utf-8")).hexdigest()
        == _HISTORICAL_0010_FIXTURES["sha256"][historical_revision]
    )
    namespace: dict[str, object] = {"__name__": f"historical_0010_{historical_revision}"}
    exec(compile(source, f"historical_0010_{historical_revision}.py", "exec"), namespace)
    metadata = namespace["MIGRATION_METADATA"]
    assert isinstance(metadata, sa.MetaData)
    if project_version_server_default is not None:
        metadata.tables["work_projects"].c.version.server_default = sa.DefaultClause(
            sa.text(project_version_server_default)
        )
    metadata.create_all(bind=engine, tables=[metadata.tables[name] for name in sorted(WORK_GRAPH_TABLES)])


def _fk_shapes(table_name: str) -> set[tuple[tuple[str, ...], str, tuple[str, ...]]]:
    table = Base.metadata.tables[table_name]
    return {
        (
            tuple(constraint.column_keys),
            constraint.referred_table.name,
            tuple(element.target_fullname.rsplit(".", 1)[1] for element in constraint.elements),
        )
        for constraint in table.constraints
        if isinstance(constraint, ForeignKeyConstraint)
    }


def _index_names(table_name: str) -> set[str]:
    return {index.name for index in Base.metadata.tables[table_name].indexes}


def _index_columns(table_name: str, index_name: str) -> tuple[str, ...]:
    index = next(index for index in Base.metadata.tables[table_name].indexes if index.name == index_name)
    return tuple(column.name for column in index.columns)


def _check_sql(table_name: str) -> str:
    table = Base.metadata.tables[table_name]
    return "\n".join(
        str(constraint.sqltext)
        for constraint in table.constraints
        if isinstance(constraint, CheckConstraint)
    )


def test_work_graph_models_are_exact_additive_tenant_tables() -> None:
    assert {
        name
        for name in Base.metadata.tables
        if name.startswith("work_")
        and name not in {"work_run_controls", "work_step_leases"}
    } == WORK_GRAPH_TABLES
    for table_name in WORK_GRAPH_TABLES:
        table = Base.metadata.tables[table_name]
        assert set(table.c.keys()) == EXPECTED_COLUMNS[table_name]
        assert table.c.space_id.nullable is False
        assert "spaces.space_id" in {
            foreign_key.target_fullname for foreign_key in table.c.space_id.foreign_keys
        }
        public_id = next(column.name for column in table.primary_key.columns)
        assert any(
            index.unique and tuple(column.name for column in index.columns) == (
                "space_id", public_id
            )
            for index in table.indexes
        )


def test_new_graph_references_use_tenant_composite_foreign_keys() -> None:
    expected = {
        "work_task_heads": {
            (("space_id", "project_id"), "work_projects", ("space_id", "project_id")),
            (("space_id", "current_task_revision_id"), "work_task_revisions", ("space_id", "task_revision_id")),
            (("space_id", "current_run_id"), "work_runs", ("space_id", "run_id")),
            (("space_id", "latest_review_decision_id"), "work_review_decisions", ("space_id", "review_decision_id")),
        },
        "work_runs": {
            (("space_id", "project_id"), "work_projects", ("space_id", "project_id")),
            (("space_id", "task_head_id"), "work_task_heads", ("space_id", "task_head_id")),
            (("space_id", "task_revision_id"), "work_task_revisions", ("space_id", "task_revision_id")),
            (("space_id", "predecessor_run_id"), "work_runs", ("space_id", "run_id")),
        },
        "work_steps": {
            (("space_id", "run_id"), "work_runs", ("space_id", "run_id")),
        },
        "work_step_dependencies": {
            (("space_id", "run_id"), "work_runs", ("space_id", "run_id")),
            (("space_id", "run_id", "prerequisite_step_id"), "work_steps", ("space_id", "run_id", "step_id")),
            (("space_id", "run_id", "dependent_step_id"), "work_steps", ("space_id", "run_id", "step_id")),
        },
        "work_artifact_verifications": {
            (("space_id", "artifact_evidence_id"), "work_artifact_evidence", ("space_id", "artifact_evidence_id")),
            (("space_id", "predecessor_artifact_verification_id"), "work_artifact_verifications", ("space_id", "artifact_verification_id")),
        },
        "work_execution_links": {
            (("space_id", "run_id", "step_id"), "work_steps", ("space_id", "run_id", "step_id")),
        },
        "work_checkpoints": {
            (("space_id", "run_id", "step_id"), "work_steps", ("space_id", "run_id", "step_id")),
        },
        "work_handoffs": {
            (("space_id", "run_id", "step_id"), "work_steps", ("space_id", "run_id", "step_id")),
        },
        "work_artifact_evidence": {
            (("space_id", "run_id", "step_id"), "work_steps", ("space_id", "run_id", "step_id")),
        },
    }
    for table_name, required in expected.items():
        assert required.issubset(_fk_shapes(table_name))

    for table_name in WORK_GRAPH_TABLES:
        for constrained, referred_table, _referred in _fk_shapes(table_name):
            if referred_table in WORK_GRAPH_TABLES:
                assert constrained[0] == "space_id"
                assert len(constrained) >= 2

    assert Base.metadata.tables["work_task_heads"].c.current_task_revision_id.nullable is False
    assert Base.metadata.tables["work_handoffs"].c.source_checkpoint_id.nullable is False


def test_self_referential_tenant_foreign_keys_are_deferred_until_indexes_exist() -> None:
    expected_names = {
        "fk_work_task_revisions_predecessor",
        "fk_work_runs_predecessor",
        "fk_work_execution_links_predecessor",
        "fk_work_checkpoints_predecessor",
        "fk_work_review_decisions_proposal",
        "fk_work_review_decisions_predecessor",
        "fk_work_artifact_verifications_predecessor",
        "fk_work_adoption_items_predecessor",
    }
    observed = {
        constraint.name: constraint.use_alter
        for table_name in WORK_GRAPH_TABLES
        for constraint in Base.metadata.tables[table_name].constraints
        if isinstance(constraint, ForeignKeyConstraint)
        and constraint.referred_table is Base.metadata.tables[table_name]
    }

    assert observed == {name: True for name in expected_names}


def test_stable_uniques_partial_indexes_and_checks_are_declared() -> None:
    assert "uq_work_task_heads_space_task" in _index_names("work_task_heads")
    assert "uq_work_task_relations_logical" in _index_names("work_task_relations")
    assert "uq_work_task_relations_parent" in _index_names("work_task_relations")
    assert "uq_work_runs_active_task" in _index_names("work_runs")
    assert "uq_work_steps_run_key" in _index_names("work_steps")
    assert "uq_work_steps_run_step" in _index_names("work_steps")
    assert "uq_work_step_dependencies_edge" in _index_names("work_step_dependencies")
    assert "uq_work_execution_links_step_attempt" in _index_names("work_execution_links")
    assert "uq_work_execution_links_execution_attempt" in _index_names("work_execution_links")
    assert _index_columns(
        "work_execution_links", "uq_work_execution_links_execution_attempt"
    ) == ("space_id", "execution_id")
    assert _index_columns(
        "work_execution_links", "uq_work_execution_links_job"
    ) == ("space_id", "job_id")
    assert "uq_work_artifact_evidence_artifact" in _index_names("work_artifact_evidence")
    assert "uq_work_mutation_receipts_space_mutation" in _index_names("work_mutation_receipts")

    assert "graph_version >= 1" in _check_sql("work_projects")
    assert "version >= 1" in _check_sql("work_projects")
    assert "version >= 1" in _check_sql("work_task_heads")
    assert "projection_revision >= 1" in _check_sql("work_task_heads")
    assert "kind IN ('parent', 'blocks', 'related')" in _check_sql("work_task_relations")
    assert "source_task_head_id <> target_task_head_id" in _check_sql("work_task_relations")
    assert "state IN ('draft', 'active', 'succeeded', 'failed', 'cancelled', 'superseded')" in _check_sql("work_runs")
    assert "kind IN ('plan', 'research', 'implement', 'test', 'review', 'release', 'custom')" in _check_sql("work_steps")
    assert "prerequisite_step_id <> dependent_step_id" in _check_sql("work_step_dependencies")
    assert "execution_id IS NOT NULL OR job_id IS NOT NULL" in _check_sql("work_execution_links")
    assert "runtime_id IS NULL AND runtime_generation IS NULL" in _check_sql("work_execution_links")
    assert "length(envelope_sha256) = 64" in _check_sql("work_task_revisions")
    assert "length(envelope_sha256) = 64" in _check_sql("work_checkpoints")
    assert "length(envelope_sha256) = 64" in _check_sql("work_handoffs")
    assert "length(sha256) = 64" in _check_sql("work_artifact_evidence")
    assert "response_bytes <= 65536" in _check_sql("work_mutation_receipts")
    assert "outcome IN ('adopted', 'no_op', 'reconciled', 'quarantined')" in _check_sql("work_adoption_items")
    assert "classification IN ('match', 'expected_divergence', 'unknown', 'contradiction')" in _check_sql("work_shadow_comparisons")


@pytest.mark.parametrize("path", ["fresh", "upgrade", "bootstrap"])
def test_project_content_version_is_independent_and_defaults_to_one_across_migration_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    database_url = _sqlite_url(tmp_path / f"project-content-version-{path}.db")
    config = _alembic_config(database_url, monkeypatch)
    if path == "fresh":
        command.upgrade(config, "head")
    elif path == "upgrade":
        command.upgrade(config, "0009_runtime_fabric_v1")
        command.upgrade(config, "0010_work_graph_v2")
    else:
        engine = create_db_engine(database_url)
        Base.metadata.create_all(engine)
        engine.dispose()
        command.stamp(config, "0009_runtime_fabric_v1")
        command.upgrade(config, "0010_work_graph_v2")

    project = Base.metadata.tables["work_projects"]
    assert project.c.version.nullable is False
    assert project.c.version.default.arg == 1
    assert "ck_work_projects_version" in {
        constraint.name for constraint in project.constraints if isinstance(constraint, CheckConstraint)
    }

    engine = create_db_engine(database_url)
    try:
        with engine.begin() as connection:
            connection.execute(
                Base.metadata.tables["spaces"].insert().values(
                    space_id="space-content-version", name="Content version", slug=f"content-version-{path}"
                )
            )
            connection.execute(
                project.insert().values(
                    project_id="project-content-version", space_id="space-content-version",
                    name="Content version", description_markdown="", graph_version=1,
                    created_by="operator", created_at=datetime(2026, 8, 13), updated_at=datetime(2026, 8, 13),
                )
            )
        with engine.connect() as connection:
            assert connection.execute(
                sa.select(project.c.version).where(project.c.project_id == "project-content-version")
            ).scalar_one() == 1
    finally:
        engine.dispose()


@pytest.mark.parametrize("historical_revision", sorted(HISTORICAL_0010_REVISIONS))
def test_immutable_0011_rebuilds_each_empty_historical_0010_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, historical_revision: str
) -> None:
    def no_subprocess(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("historical 0010 fixtures must not invoke subprocess or git")

    monkeypatch.setattr(subprocess, "run", no_subprocess)
    monkeypatch.setattr(subprocess, "check_output", no_subprocess)
    database_url = _sqlite_url(tmp_path / f"historical-{historical_revision}.db")
    config = _alembic_config(database_url, monkeypatch)
    command.upgrade(config, "head")
    command.downgrade(config, "0010_work_graph_v2")
    bootstrap = create_db_engine(database_url)
    try:
        Base.metadata.drop_all(bootstrap, tables=[Base.metadata.tables[name] for name in WORK_GRAPH_TABLES])
    finally:
        bootstrap.dispose()
    command.stamp(config, "0009_runtime_fabric_v1")
    engine = create_db_engine(database_url)
    try:
        _create_historical_0010_fixture(engine, historical_revision)
    finally:
        engine.dispose()
    command.stamp(config, "0010_work_graph_v2")

    command.upgrade(config, "head")

    engine = create_db_engine(database_url)
    try:
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0034_hosted_identity_and_quota"
            assert connection.execute(text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'work_projects'")) .scalar_one().upper().find("DEFAULT 1") >= 0
    finally:
        engine.dispose()


def test_0011_fresh_path_has_database_project_version_default_for_raw_sql(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = _sqlite_url(tmp_path / "raw-sql-default.db")
    config = _alembic_config(database_url, monkeypatch)
    command.upgrade(config, "head")
    engine = create_db_engine(database_url)
    try:
        now = datetime(2026, 8, 13)
        with engine.begin() as connection:
            connection.execute(
                Base.metadata.tables["spaces"].insert().values(
                    space_id="space-default", name="Default", slug="default", mode="private"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO work_projects "
                    "(project_id, space_id, name, description_markdown, graph_version, created_by, created_at, updated_at) "
                    "VALUES ('project-default', 'space-default', 'Default', '', 1, 'operator', :now, :now)"
                ),
                {"now": now},
            )
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version FROM work_projects WHERE project_id = 'project-default'")) .scalar_one() == 1
    finally:
        engine.dispose()


def test_0011_rejects_empty_historical_project_version_default_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = _sqlite_url(tmp_path / "0011-project-default-drift.db")
    config = _alembic_config(database_url, monkeypatch)
    command.upgrade(config, "head")
    command.downgrade(config, "0010_work_graph_v2")
    engine = create_db_engine(database_url)
    try:
        Base.metadata.drop_all(engine, tables=[Base.metadata.tables[name] for name in WORK_GRAPH_TABLES])
        _create_historical_0010_fixture(engine, "d57", project_version_server_default="0")
    finally:
        engine.dispose()
    with pytest.raises(RuntimeError, match="incompatible Work Graph V2 schema"):
        command.upgrade(config, "head")
    engine = create_db_engine(database_url)
    try:
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0010_work_graph_v2"
            ddl = connection.execute(text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'work_projects'")) .scalar_one()
            assert "DEFAULT 0" in ddl.upper()
    finally:
        engine.dispose()


def test_0011_empty_downgrade_restores_pre_0011_shape_and_reupgrades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = _sqlite_url(tmp_path / "0011-empty-downgrade.db")
    config = _alembic_config(database_url, monkeypatch)
    command.upgrade(config, "head")
    command.downgrade(config, "0010_work_graph_v2")
    engine = create_db_engine(database_url)
    try:
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0010_work_graph_v2"
            ddl = connection.execute(text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'work_projects'")) .scalar_one()
            assert "DEFAULT 1" not in ddl.upper()
    finally:
        engine.dispose()
    command.upgrade(config, "head")
    engine = create_db_engine(database_url)
    try:
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0034_hosted_identity_and_quota"
    finally:
        engine.dispose()


def test_0011_populated_downgrade_refuses_without_schema_or_version_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = _sqlite_url(tmp_path / "0011-populated-refusal.db")
    config = _alembic_config(database_url, monkeypatch)
    command.upgrade(config, "head")
    engine = create_db_engine(database_url)
    try:
        with engine.begin() as connection:
            connection.execute(Base.metadata.tables["spaces"].insert().values(space_id="space-refusal", name="Refusal", slug="refusal", mode="private"))
            connection.execute(
                Base.metadata.tables["work_projects"].insert().values(
                    project_id="project-refusal", space_id="space-refusal", name="Refusal",
                    description_markdown="", graph_version=1, created_by="operator",
                    created_at=datetime(2026, 8, 13), updated_at=datetime(2026, 8, 13),
                )
            )
        with pytest.raises(RuntimeError, match="refuses to downgrade non-empty Work Graph V2 schema"):
            command.downgrade(config, "0010_work_graph_v2")
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0011_work_graph_v2_compat"
            assert connection.execute(text("SELECT count(*) FROM work_projects")).scalar_one() == 1
    finally:
        engine.dispose()


@pytest.mark.parametrize("mutation", ["partial", "unknown", "collation_index"])
def test_0011_rejects_drift_without_dropping_historical_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    database_url = _sqlite_url(tmp_path / f"0011-drift-{mutation}.db")
    config = _alembic_config(database_url, monkeypatch)
    command.upgrade(config, "head")
    command.downgrade(config, "0010_work_graph_v2")
    engine = create_db_engine(database_url)
    try:
        if mutation == "partial":
            Base.metadata.tables["work_steps"].drop(engine)
        elif mutation == "unknown":
            with engine.begin() as connection:
                connection.execute(text("CREATE TABLE work_manual_shape (id INTEGER PRIMARY KEY)"))
        else:
            with engine.begin() as connection:
                connection.execute(text("DROP INDEX uq_work_task_heads_space_task"))
                connection.execute(text("CREATE UNIQUE INDEX uq_work_task_heads_space_task ON work_task_heads (space_id, task_id COLLATE NOCASE)"))
    finally:
        engine.dispose()
    with pytest.raises(RuntimeError, match="(?:partial|unknown|incompatible) Work Graph V2 schema"):
        command.upgrade(config, "head")
    engine = create_db_engine(database_url)
    try:
        tables = set(inspect(engine).get_table_names())
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0010_work_graph_v2"
        if mutation == "partial":
            assert "work_steps" not in tables
        elif mutation == "unknown":
            assert "work_manual_shape" in tables
        else:
            assert "work_task_heads" in tables
    finally:
        engine.dispose()


def test_shadow_comparison_is_payload_free() -> None:
    forbidden_fragments = ("payload", "body", "content", "brief", "artifact", "path", "workspace")
    columns = Base.metadata.tables["work_shadow_comparisons"].c.keys()
    assert not [name for name in columns if any(fragment in name for fragment in forbidden_fragments)]


def _seed_run(session: Session, *, state: str = "active", run_id: str = "run-a") -> None:
    now = datetime(2026, 8, 13, 0, 0, 0)
    session.add(models.Space(space_id="space-a", name="A", slug="a"))
    session.add(models.Space(space_id="space-b", name="B", slug="b"))
    session.flush()
    session.execute(
        Base.metadata.tables["work_projects"].insert().values(
            project_id="project-a", space_id="space-a", name="Project", description_markdown="",
            graph_version=1, created_by="operator", created_at=now, updated_at=now,
        )
    )
    session.execute(
        Base.metadata.tables["work_task_heads"].insert().values(
            task_head_id="head-a", space_id="space-a", project_id="project-a", task_id="task-a",
            version=1, projection_revision=1, lifecycle_state="active", execution_state="not_started",
            review_state="not_requested", attention_state="none", current_task_revision_id="revision-a",
            created_at=now, updated_at=now,
        )
    )
    session.execute(
        Base.metadata.tables["work_task_revisions"].insert().values(
            task_revision_id="revision-a", space_id="space-a", task_head_id="head-a",
            project_id="project-a", task_id="task-a", revision_number=1,
            canonical_title="Task", canonical_brief_markdown="Brief", acceptance_criteria_json="[]",
            criterion_schema_version=1, criterion_digest="a" * 64, envelope_sha256="b" * 64,
            source_classification="created", created_by_actor_class="operator",
            created_by_actor_id="user-a", created_at=now,
        )
    )
    session.execute(
        Base.metadata.tables["work_task_heads"].update().where(
            Base.metadata.tables["work_task_heads"].c.task_head_id == "head-a"
        ).values(current_task_revision_id="revision-a")
    )
    session.execute(
        Base.metadata.tables["work_runs"].insert().values(
            run_id=run_id, space_id="space-a", project_id="project-a", task_head_id="head-a",
            task_id="task-a", based_on_task_version=1, task_revision_id="revision-a",
            task_revision_digest="b" * 64, criterion_snapshot_digest="a" * 64, revision=1,
            version=1, topology_revision=0, state=state, activated_at=now if state == "active" else None,
            created_at=now, updated_at=now,
        )
    )
    session.commit()


def test_sqlite_rejects_cross_tenant_new_table_links_and_duplicate_active_run(tmp_path: Path) -> None:
    engine = create_db_engine(_sqlite_url(tmp_path / "constraints.db"))
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            _seed_run(session)
            now = datetime(2026, 8, 13, 0, 0, 0)
            with pytest.raises(IntegrityError):
                session.execute(
                    Base.metadata.tables["work_steps"].insert().values(
                        step_id="step-cross", space_id="space-b", run_id="run-a", key="implement",
                        kind="implement", title="Implement", objective_markdown="", version=1,
                        sequence_hint=0, execution_state="not_started", required_capabilities_json="[]",
                        authority_policy_json="{}", created_at=now, updated_at=now,
                    )
                )
                session.commit()
            session.rollback()

            with pytest.raises(IntegrityError):
                session.execute(
                    Base.metadata.tables["work_runs"].insert().values(
                        run_id="run-b", space_id="space-a", project_id="project-a", task_head_id="head-a",
                        task_id="task-a", based_on_task_version=1, task_revision_id="revision-a",
                        task_revision_digest="b" * 64, criterion_snapshot_digest="a" * 64,
                        revision=2, version=1, topology_revision=0, state="active",
                        activated_at=now, created_at=now, updated_at=now,
                    )
                )
                session.commit()
    finally:
        engine.dispose()


def _insert_step(session: Session, *, step_id: str, run_id: str, key: str) -> None:
    now = datetime(2026, 8, 13, 0, 0, 0)
    session.execute(
        Base.metadata.tables["work_steps"].insert().values(
            step_id=step_id, space_id="space-a", run_id=run_id, key=key,
            kind="implement", title="Implement", objective_markdown="", version=1,
            sequence_hint=0, execution_state="not_started", required_capabilities_json="[]",
            authority_policy_json="{}", created_at=now, updated_at=now,
        )
    )


def test_sqlite_rejects_dependency_steps_from_a_different_run(tmp_path: Path) -> None:
    engine = create_db_engine(_sqlite_url(tmp_path / "dependency-run-scope.db"))
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as session:
            _seed_run(session)
            now = datetime(2026, 8, 13, 0, 0, 0)
            session.execute(
                Base.metadata.tables["work_runs"].insert().values(
                    run_id="run-b", space_id="space-a", project_id="project-a", task_head_id="head-a",
                    task_id="task-a", based_on_task_version=1, task_revision_id="revision-a",
                    task_revision_digest="b" * 64, criterion_snapshot_digest="a" * 64, revision=2,
                    predecessor_run_id="run-a", version=1, topology_revision=0, state="draft",
                    created_at=now, updated_at=now,
                )
            )
            _insert_step(session, step_id="step-b-prerequisite", run_id="run-b", key="prerequisite")
            _insert_step(session, step_id="step-b-dependent", run_id="run-b", key="dependent")
            session.commit()

            with pytest.raises(IntegrityError):
                session.execute(
                    Base.metadata.tables["work_step_dependencies"].insert().values(
                        step_dependency_id="dependency-cross-run", space_id="space-a", run_id="run-a",
                        prerequisite_step_id="step-b-prerequisite", dependent_step_id="step-b-dependent",
                        created_at=now,
                    )
                )
                session.commit()
            session.rollback()

            session.execute(
                Base.metadata.tables["work_step_dependencies"].insert().values(
                    step_dependency_id="dependency-same-run", space_id="space-a", run_id="run-b",
                    prerequisite_step_id="step-b-prerequisite", dependent_step_id="step-b-dependent",
                    created_at=now,
                )
            )
            session.commit()
    finally:
        engine.dispose()


def _insert_execution_link(
    session: Session, *, execution_link_id: str, run_id: str, step_id: str,
    attempt_number: int, execution_id: str | None = None, job_id: str | None = None,
) -> None:
    now = datetime(2026, 8, 13, 0, 0, 0)
    session.execute(
        Base.metadata.tables["work_execution_links"].insert().values(
            execution_link_id=execution_link_id, space_id="space-a", run_id=run_id,
            step_id=step_id, attempt_number=attempt_number, execution_id=execution_id,
            job_id=job_id, linked_at=now, link_reason="test",
        )
    )


def test_sqlite_rejects_cross_run_step_provenance_and_duplicate_job_link(tmp_path: Path) -> None:
    engine = create_db_engine(_sqlite_url(tmp_path / "run-step-provenance.db"))
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as session:
            _seed_run(session)
            now = datetime(2026, 8, 13, 0, 0, 0)
            session.execute(
                Base.metadata.tables["work_runs"].insert().values(
                    run_id="run-b", space_id="space-a", project_id="project-a", task_head_id="head-a",
                    task_id="task-a", based_on_task_version=1, task_revision_id="revision-a",
                    task_revision_digest="b" * 64, criterion_snapshot_digest="a" * 64, revision=2,
                    predecessor_run_id="run-a", version=1, topology_revision=0, state="draft",
                    created_at=now, updated_at=now,
                )
            )
            _insert_step(session, step_id="step-a", run_id="run-a", key="implement-a")
            _insert_step(session, step_id="step-b", run_id="run-b", key="implement-b")
            _insert_execution_link(
                session, execution_link_id="link-a", run_id="run-a", step_id="step-a",
                attempt_number=1, execution_id="execution-a",
            )
            _insert_execution_link(
                session, execution_link_id="link-b", run_id="run-b", step_id="step-b",
                attempt_number=1, execution_id="execution-b",
            )
            session.execute(
                Base.metadata.tables["work_checkpoints"].insert().values(
                    checkpoint_id="checkpoint-a", space_id="space-a", task_head_id="head-a", run_id="run-a",
                    step_id="step-a", task_version=1, run_version=1, step_version=1,
                    execution_link_id="link-a", summary_markdown="", state_json="{}", payload_schema="v1",
                    envelope_sha256="c" * 64, created_at=now,
                )
            )
            session.commit()

            for table_name, values in (
                ("work_execution_links", {
                    "execution_link_id": "link-cross", "attempt_number": 2, "execution_id": "execution-cross",
                    "linked_at": now, "link_reason": "test",
                }),
                ("work_checkpoints", {
                    "checkpoint_id": "checkpoint-cross", "task_head_id": "head-a", "task_version": 1,
                    "run_version": 1, "step_version": 1, "execution_link_id": "link-a",
                    "summary_markdown": "", "state_json": "{}", "payload_schema": "v1",
                    "envelope_sha256": "d" * 64, "created_at": now,
                }),
                ("work_handoffs", {
                    "handoff_id": "handoff-cross", "task_head_id": "head-a", "task_version": 1,
                    "run_version": 1, "step_version": 1, "source_checkpoint_id": "checkpoint-a",
                    "execution_link_id": "link-a", "objective_markdown": "", "constraints_json": "{}",
                    "acceptance_criteria_json": "[]", "unresolved_risks_json": "[]", "artifact_refs_json": "[]",
                    "checkpoint_refs_json": "[]", "workspace_context_json": "{}", "requested_role": "worker",
                    "authority_policy_json": "{}", "required_capabilities_json": "[]", "envelope_schema": "v1",
                    "envelope_sha256": "e" * 64, "created_at": now,
                }),
                ("work_artifact_evidence", {
                    "artifact_evidence_id": "evidence-cross", "artifact_id": "artifact-cross", "task_head_id": "head-a",
                    "execution_link_id": "link-a", "content_kind": "report", "source_kind": "worker",
                    "mime_type": "text/plain", "byte_size": 0, "sha256": "f" * 64, "captured_at": now,
                    "hash_verified_at_creation": True, "criterion_snapshot_digest": "a" * 64,
                    "criterion_keys_json": "[]", "created_at": now,
                }),
            ):
                with pytest.raises(IntegrityError):
                    session.execute(
                        Base.metadata.tables[table_name].insert().values(
                            space_id="space-a", run_id="run-a", step_id="step-b", **values
                        )
                    )
                    session.commit()
                session.rollback()

            _insert_execution_link(
                session, execution_link_id="link-job-a", run_id="run-a", step_id="step-a",
                attempt_number=2, job_id="job-shared",
            )
            session.commit()
            with pytest.raises(IntegrityError):
                _insert_execution_link(
                    session, execution_link_id="link-job-b", run_id="run-b", step_id="step-b",
                    attempt_number=2, job_id="job-shared",
                )
                session.commit()
            session.rollback()

            _insert_execution_link(
                session, execution_link_id="link-b-second", run_id="run-b", step_id="step-b",
                attempt_number=2, execution_id="execution-b-second",
            )
            session.commit()
    finally:
        engine.dispose()


def test_sqlite_binds_evidence_references_to_the_same_run_and_step(tmp_path: Path) -> None:
    engine = create_db_engine(_sqlite_url(tmp_path / "evidence-reference-provenance.db"))
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as session:
            _seed_run(session)
            now = datetime(2026, 8, 13)
            session.execute(Base.metadata.tables["work_runs"].insert().values(
                run_id="run-b", space_id="space-a", project_id="project-a", task_head_id="head-a",
                task_id="task-a", based_on_task_version=1, task_revision_id="revision-a",
                task_revision_digest="b" * 64, criterion_snapshot_digest="a" * 64, revision=2,
                predecessor_run_id="run-a", version=1, topology_revision=0, state="draft",
                created_at=now, updated_at=now,
            ))
            _insert_step(session, step_id="step-a", run_id="run-a", key="a")
            _insert_step(session, step_id="step-b", run_id="run-b", key="b")
            _insert_execution_link(session, execution_link_id="link-a", run_id="run-a", step_id="step-a", attempt_number=1, execution_id="execution-a")
            _insert_execution_link(session, execution_link_id="link-b", run_id="run-b", step_id="step-b", attempt_number=1, execution_id="execution-b")
            for checkpoint_id, run_id, step_id, link_id in (
                ("checkpoint-a", "run-a", "step-a", "link-a"),
                ("checkpoint-b", "run-b", "step-b", "link-b"),
            ):
                session.execute(Base.metadata.tables["work_checkpoints"].insert().values(
                    checkpoint_id=checkpoint_id, space_id="space-a", task_head_id="head-a", run_id=run_id,
                    step_id=step_id, task_version=1, run_version=1, step_version=1, execution_link_id=link_id,
                    summary_markdown="", state_json="{}", payload_schema="v1", envelope_sha256="c" * 64,
                    created_at=now,
                ))
            session.commit()

            with pytest.raises(IntegrityError):
                session.execute(Base.metadata.tables["work_checkpoints"].insert().values(
                    checkpoint_id="checkpoint-cross-link", space_id="space-a", task_head_id="head-a", run_id="run-a",
                    step_id="step-a", task_version=1, run_version=1, step_version=1, execution_link_id="link-b",
                    summary_markdown="", state_json="{}", payload_schema="v1", envelope_sha256="d" * 64,
                    created_at=now,
                ))
                session.commit()
            session.rollback()

            handoff_values = {
                "handoff_id": "handoff", "space_id": "space-a", "task_head_id": "head-a", "run_id": "run-a", "step_id": "step-a",
                "task_version": 1, "run_version": 1, "step_version": 1, "objective_markdown": "", "constraints_json": "{}",
                "acceptance_criteria_json": "[]", "unresolved_risks_json": "[]", "artifact_refs_json": "[]", "checkpoint_refs_json": "[]",
                "workspace_context_json": "{}", "requested_role": "worker", "authority_policy_json": "{}", "required_capabilities_json": "[]",
                "envelope_schema": "v1", "envelope_sha256": "e" * 64, "created_at": now,
            }
            session.execute(Base.metadata.tables["work_handoffs"].insert().values(
                **handoff_values, source_checkpoint_id="checkpoint-a", execution_link_id="link-a"
            ))
            evidence_values = {
                "artifact_evidence_id": "evidence", "artifact_id": "artifact", "space_id": "space-a", "task_head_id": "head-a",
                "run_id": "run-a", "step_id": "step-a", "content_kind": "report", "source_kind": "worker", "mime_type": "text/plain",
                "byte_size": 0, "sha256": "f" * 64, "captured_at": now, "hash_verified_at_creation": True,
                "criterion_snapshot_digest": "a" * 64, "criterion_keys_json": "[]", "created_at": now,
            }
            session.execute(Base.metadata.tables["work_artifact_evidence"].insert().values(
                **evidence_values, checkpoint_id="checkpoint-a", execution_link_id="link-a"
            ))
            session.commit()
            for table_name, values in (
                ("work_handoffs", {**handoff_values, "handoff_id": "handoff-cross", "source_checkpoint_id": "checkpoint-b", "execution_link_id": "link-b"}),
                ("work_artifact_evidence", {**evidence_values, "artifact_evidence_id": "evidence-cross", "artifact_id": "artifact-cross", "checkpoint_id": "checkpoint-b", "execution_link_id": "link-b"}),
            ):
                with pytest.raises(IntegrityError):
                    session.execute(Base.metadata.tables[table_name].insert().values(**values))
                    session.commit()
                session.rollback()
    finally:
        engine.dispose()


def test_sqlite_enforces_shadow_identity_xor_and_nullable_idempotency(tmp_path: Path) -> None:
    engine = create_db_engine(_sqlite_url(tmp_path / "shadow-idempotency.db"))
    table = Base.metadata.tables["work_shadow_comparisons"]
    now = datetime(2026, 8, 13)

    def values(identifier: str, **source: str | None) -> dict[str, object]:
        return {
            "shadow_comparison_id": identifier, "space_id": "space-a", "task_id": "task-a",
            "classifier_name": "shadow", "classifier_version": 1, "source_status": "queued",
            "canonical_status": "queued", "source_sha256": "a" * 64, "canonical_sha256": "b" * 64,
            "classification": "match", "created_at": now, **source,
        }

    try:
        Base.metadata.create_all(engine)
        with Session(engine) as session:
            session.add(models.Space(space_id="space-a", name="A", slug="a"))
            session.commit()
            session.execute(table.insert().values(**values("mutation-ok", source_mutation_id="mutation-a", source_audit_id=None)))
            session.execute(table.insert().values(**values("audit-ok", source_mutation_id=None, source_audit_id="audit-a")))
            session.commit()
            for invalid in (
                values("mutation-duplicate", source_mutation_id="mutation-a", source_audit_id=None),
                values("audit-duplicate", source_mutation_id=None, source_audit_id="audit-a"),
                values("neither", source_mutation_id=None, source_audit_id=None),
                values("both", source_mutation_id="mutation-b", source_audit_id="audit-b"),
            ):
                with pytest.raises(IntegrityError):
                    session.execute(table.insert().values(**invalid))
                    session.commit()
                session.rollback()
    finally:
        engine.dispose()


def test_postgresql_ddl_compiles_all_tables_and_partial_indexes() -> None:
    dialect = postgresql.dialect()
    for table_name in WORK_GRAPH_TABLES:
        assert "CREATE TABLE" in str(CreateTable(Base.metadata.tables[table_name]).compile(dialect=dialect))
    indexes = {
        index.name: str(CreateIndex(index).compile(dialect=dialect))
        for table_name in WORK_GRAPH_TABLES
        for index in Base.metadata.tables[table_name].indexes
    }
    assert "WHERE state = 'active'" in indexes["uq_work_runs_active_task"]
    assert "WHERE kind = 'parent'" in indexes["uq_work_task_relations_parent"]
    assert "WHERE execution_id IS NOT NULL" in indexes["uq_work_execution_links_execution_attempt"]
    assert "WHERE job_id IS NOT NULL" in indexes["uq_work_execution_links_job"]


def test_postgres_fixture_ddl_preserves_shared_sqlite_foreign_keys() -> None:
    # SQLAlchemy AddConstraint/DropConstraint isolate ALTER-based constraints
    # from inline CREATE TABLE by mutating their _create_rule. Only the fixture
    # copy should receive those changes, never the ORM used by SQLite tests.
    before = {name: str(CreateTable(Base.metadata.tables[name]).compile(dialect=sqlite.dialect()))
              for name in WORK_GRAPH_TABLES}
    assert "fk_work_adoption_items_predecessor" in before["work_adoption_items"]
    metadata = isolated_schema_metadata()
    statements = []
    engine = sa.create_mock_engine("postgresql://", lambda statement, *args, **kwargs:
        statements.append(str(statement.compile(dialect=postgresql.dialect()))))
    metadata.create_all(engine, checkfirst=False)
    metadata.drop_all(engine, checkfirst=False)
    assert any("ALTER TABLE work_adoption_items" in statement for statement in statements)
    after = {name: str(CreateTable(Base.metadata.tables[name]).compile(dialect=sqlite.dialect()))
             for name in WORK_GRAPH_TABLES}
    assert after == before


def test_sqlite_ddl_uses_only_322_compatible_constructs(tmp_path: Path) -> None:
    engine = create_db_engine(_sqlite_url(tmp_path / "sqlite-322.db"))
    emitted: list[str] = []
    sa.event.listen(engine, "before_cursor_execute", lambda _c, _u, statement, _p, _x, _m: emitted.append(statement))
    try:
        Base.metadata.create_all(engine)
    finally:
        engine.dispose()
    ddl = "\n".join(statement for statement in emitted if "work_" in statement.lower()).upper()
    assert "CREATE TABLE" in ddl
    for unsupported in (" RETURNING ", " GENERATED ", " NULLS NOT DISTINCT ", " STRICT "):
        assert unsupported not in ddl


def test_migration_fresh_head_repeat_upgrade_and_downgrade_preserve_old_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = _sqlite_url(tmp_path / "fresh.db")
    config = _alembic_config(database_url, monkeypatch)
    command.upgrade(config, "head")
    command.upgrade(config, "head")
    engine = create_db_engine(database_url)
    try:
        inspector = inspect(engine)
        assert WORK_GRAPH_TABLES.issubset(inspector.get_table_names())
        for table_name in WORK_GRAPH_TABLES:
            model_table = Base.metadata.tables[table_name]
            assert {column["name"] for column in inspector.get_columns(table_name)} == set(
                model_table.c.keys()
            )
            assert tuple(inspector.get_pk_constraint(table_name)["constrained_columns"]) == tuple(
                column.name for column in model_table.primary_key.columns
            )
            assert {
                (tuple(fk["constrained_columns"]), fk["referred_table"], tuple(fk["referred_columns"]))
                for fk in inspector.get_foreign_keys(table_name)
            } == _fk_shapes(table_name)
            assert {check["name"] for check in inspector.get_check_constraints(table_name)} == {
                constraint.name
                for constraint in model_table.constraints
                if isinstance(constraint, CheckConstraint)
            }
            assert {index["name"] for index in inspector.get_indexes(table_name)} == _index_names(
                table_name
            )
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0034_hosted_identity_and_quota"
    finally:
        engine.dispose()

    command.downgrade(config, "0009_runtime_fabric_v1")
    engine = create_db_engine(database_url)
    try:
        tables = set(inspect(engine).get_table_names())
        assert not (tables & WORK_GRAPH_TABLES)
        assert {"spaces", "agent_tasks", "runtime_conversations"}.issubset(tables)
    finally:
        engine.dispose()


def test_migration_upgrades_0009_to_0010_and_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database_url = _sqlite_url(tmp_path / "versioned.db")
    config = _alembic_config(database_url, monkeypatch)
    command.upgrade(config, "head")
    command.downgrade(config, "0009_runtime_fabric_v1")
    command.upgrade(config, "0010_work_graph_v2")
    command.downgrade(config, "0009_runtime_fabric_v1")
    engine = create_db_engine(database_url)
    try:
        assert not (WORK_GRAPH_TABLES & set(inspect(engine).get_table_names()))
    finally:
        engine.dispose()


def test_migration_downgrade_refuses_nonempty_work_graph_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = _sqlite_url(tmp_path / "nonempty-downgrade.db")
    config = _alembic_config(database_url, monkeypatch)
    command.upgrade(config, "head")
    engine = create_db_engine(database_url)
    try:
        now = datetime(2026, 8, 13, 0, 0, 0)
        with engine.begin() as connection:
            connection.execute(
                Base.metadata.tables["spaces"].insert().values(space_id="space-downgrade", name="D", slug="d")
            )
            connection.execute(
                Base.metadata.tables["work_projects"].insert().values(
                    project_id="project-downgrade", space_id="space-downgrade", name="Project",
                    description_markdown="", graph_version=1, created_by="operator",
                    created_at=now, updated_at=now,
                )
            )
        with pytest.raises(RuntimeError, match="refuses to downgrade non-empty Work Graph V2 schema"):
            command.downgrade(config, "0009_runtime_fabric_v1")
        inspector = inspect(engine)
        assert WORK_GRAPH_TABLES.issubset(inspector.get_table_names())
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0011_work_graph_v2_compat"
    finally:
        engine.dispose()


def test_migration_sqlite_upgrade_create_failure_compensates_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = _sqlite_url(tmp_path / "upgrade-create-failure.db")
    config = _alembic_config(database_url, monkeypatch)
    command.upgrade(config, "head")
    command.downgrade(config, "0009_runtime_fabric_v1")
    failed = False

    def fail_work_steps(_connection, _cursor, statement, _parameters, _context, _executemany):
        nonlocal failed
        if not failed and "create table work_steps" in statement.lower():
            failed = True
            raise RuntimeError("injected create work_steps failure")

    sa.event.listen(sa.engine.Engine, "before_cursor_execute", fail_work_steps)
    try:
        with pytest.raises(RuntimeError, match="injected create work_steps failure"):
            command.upgrade(config, "0010_work_graph_v2")
    finally:
        sa.event.remove(sa.engine.Engine, "before_cursor_execute", fail_work_steps)

    engine = create_db_engine(database_url)
    try:
        tables = set(inspect(engine).get_table_names())
        assert not (tables & WORK_GRAPH_TABLES)
        assert {"spaces", "runtime_conversations"}.issubset(tables)
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0009_runtime_fabric_v1"
    finally:
        engine.dispose()

    command.upgrade(config, "0010_work_graph_v2")
    engine = create_db_engine(database_url)
    try:
        assert WORK_GRAPH_TABLES.issubset(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def test_migration_rejects_sqlite_index_collation_fingerprint_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = _sqlite_url(tmp_path / "collation-fingerprint.db")
    engine = create_db_engine(database_url)
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(text("DROP INDEX uq_work_task_heads_space_task"))
        connection.execute(
            text(
                "CREATE UNIQUE INDEX uq_work_task_heads_space_task "
                "ON work_task_heads (space_id, task_id COLLATE NOCASE)"
            )
        )
    engine.dispose()
    config = _alembic_config(database_url, monkeypatch)
    command.stamp(config, "0009_runtime_fabric_v1")
    with pytest.raises(RuntimeError, match="incompatible Work Graph V2 schema shape"):
        command.upgrade(config, "0010_work_graph_v2")


def test_migration_sqlite_downgrade_fences_concurrent_write_and_recovers_drop_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = _sqlite_url(tmp_path / "downgrade-fence.db")
    config = _alembic_config(database_url, monkeypatch)
    command.upgrade(config, "head")
    engine = create_db_engine(database_url)
    with engine.begin() as connection:
        connection.execute(Base.metadata.tables["spaces"].insert().values(space_id="space-fence", name="F", slug="f"))
    engine.dispose()
    write_outcomes: list[str] = []
    attempted_write = False
    failed_drop = False

    def race_and_fail(_connection, _cursor, statement, _parameters, _context, _executemany):
        nonlocal attempted_write, failed_drop
        # Head can include unrelated DROP statements before revision 0011.
        # Probe the actual Work Graph DDL while its maintenance lock is held.
        if "drop table work_steps" not in statement.lower():
            return
        if not attempted_write:
            attempted_write = True
            competitor = sa.create_engine(database_url, connect_args={"timeout": 0.05})
            try:
                with competitor.connect() as connection:
                    transaction = connection.begin()
                    try:
                        connection.execute(
                            Base.metadata.tables["work_projects"].insert().values(
                                project_id="project-race", space_id="space-fence", name="Race",
                                description_markdown="", graph_version=1, created_by="operator",
                                created_at=datetime(2026, 8, 13), updated_at=datetime(2026, 8, 13),
                            )
                        )
                    except OperationalError as exc:
                        assert "locked" in str(exc.orig).lower(), exc
                        write_outcomes.append("blocked")
                    else:
                        write_outcomes.append("accepted")
                    finally:
                        transaction.rollback()
            finally:
                competitor.dispose()
        if not failed_drop:
            failed_drop = True
            raise RuntimeError("injected drop work_steps failure")

    sa.event.listen(sa.engine.Engine, "before_cursor_execute", race_and_fail)
    try:
        with pytest.raises(RuntimeError, match="downgrade failed; empty schema restored and retry is safe"):
            command.downgrade(config, "0009_runtime_fabric_v1")
    finally:
        sa.event.remove(sa.engine.Engine, "before_cursor_execute", race_and_fail)
    assert write_outcomes == ["blocked"]
    engine = create_db_engine(database_url)
    try:
        assert WORK_GRAPH_TABLES.issubset(inspect(engine).get_table_names())
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0011_work_graph_v2_compat"
    finally:
        engine.dispose()
    command.downgrade(config, "0009_runtime_fabric_v1")


def test_migration_adopts_exact_orm_bootstrap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database_url = _sqlite_url(tmp_path / "bootstrap.db")
    engine = create_db_engine(database_url)
    Base.metadata.create_all(engine)
    engine.dispose()
    config = _alembic_config(database_url, monkeypatch)
    command.stamp(config, "0009_runtime_fabric_v1")
    command.upgrade(config, "0010_work_graph_v2")
    engine = create_db_engine(database_url)
    try:
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0010_work_graph_v2"
    finally:
        engine.dispose()


def test_migration_rejects_partial_shape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database_url = _sqlite_url(tmp_path / "partial.db")
    config = _alembic_config(database_url, monkeypatch)
    command.upgrade(config, "head")
    command.downgrade(config, "0009_runtime_fabric_v1")
    engine = create_db_engine(database_url)
    Base.metadata.tables["work_projects"].create(engine)
    engine.dispose()
    with pytest.raises(RuntimeError, match="partial Work Graph V2 schema"):
        command.upgrade(config, "0010_work_graph_v2")


@pytest.mark.parametrize("mutation", ["extra_column", "wrong_index", "unknown_table"])
def test_migration_rejects_unknown_or_incompatible_fingerprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    database_url = _sqlite_url(tmp_path / f"bad-{mutation}.db")
    engine = create_db_engine(database_url)
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        if mutation == "extra_column":
            connection.execute(text("ALTER TABLE work_projects ADD COLUMN unexpected TEXT"))
        elif mutation == "wrong_index":
            connection.execute(text("DROP INDEX uq_work_task_heads_space_task"))
            connection.execute(text("CREATE INDEX uq_work_task_heads_space_task ON work_task_heads (space_id)"))
        else:
            connection.execute(text("CREATE TABLE work_unknown_shape (id INTEGER PRIMARY KEY)"))
    engine.dispose()
    config = _alembic_config(database_url, monkeypatch)
    command.stamp(config, "0009_runtime_fabric_v1")
    with pytest.raises(RuntimeError, match="(?:unknown|incompatible) Work Graph V2 schema"):
        command.upgrade(config, "0010_work_graph_v2")


@pytest.mark.skipif(not os.getenv("AGENTHUB_TEST_POSTGRES_URL"), reason="AGENTHUB_TEST_POSTGRES_URL is not set")
def test_postgresql_downgrade_locks_before_final_empty_preflight(
    monkeypatch: pytest.MonkeyPatch, isolated_postgres_url: str,
) -> None:
    database_url = isolated_postgres_url
    engine = create_db_engine(database_url)
    metadata = isolated_schema_metadata()
    config = _alembic_config(database_url, monkeypatch)
    worker_start = threading.Event()
    worker_attempted = threading.Event()
    worker_done = threading.Event()
    worker_outcomes: list[str] = []
    locked_tables: list[str] = []

    def clean() -> None:
        metadata.drop_all(engine)
        with engine.begin() as connection:
            connection.execute(text("DROP TABLE IF EXISTS alembic_version"))

    def writer() -> None:
        worker_start.wait(timeout=10)
        writer_engine = create_db_engine(database_url)
        try:
            with writer_engine.connect() as connection:
                transaction = connection.begin()
                try:
                    worker_attempted.set()
                    connection.execute(
                        Base.metadata.tables["work_projects"].insert().values(
                            project_id="project-postgres-race", space_id="space-postgres-fence",
                            name="Race", description_markdown="", graph_version=1,
                            created_by="operator", created_at=datetime(2026, 8, 13),
                            updated_at=datetime(2026, 8, 13),
                        )
                    )
                    transaction.commit()
                    worker_outcomes.append("committed")
                except Exception as exc:
                    transaction.rollback()
                    worker_outcomes.append(type(exc).__name__)
        finally:
            writer_engine.dispose()
            worker_done.set()

    def after_lock(connection, _cursor, statement, _parameters, _context, _executemany):
        if connection.dialect.name != "postgresql" or "LOCK TABLE" not in statement.upper():
            return
        locked_tables.append(statement)
        if len(locked_tables) == len(WORK_GRAPH_TABLES):
            worker_start.set()
            assert worker_attempted.wait(timeout=5), "writer did not attempt after the final maintenance lock"

    worker = threading.Thread(target=writer, daemon=True)
    sa.event.listen(sa.engine.Engine, "after_cursor_execute", after_lock)
    try:
        clean()
        metadata.create_all(engine)
        _drop_post_0010_tables(engine)
        with engine.begin() as connection:
            connection.execute(
                Base.metadata.tables["spaces"].insert().values(
                    space_id="space-postgres-fence", name="F", slug="postgres-fence"
                )
            )
        command.stamp(config, "0010_work_graph_v2")
        worker.start()
        command.downgrade(config, "0009_runtime_fabric_v1")
        assert worker_done.wait(timeout=10), "writer did not release after downgrade"
        assert worker_outcomes != ["committed"]
        assert not (WORK_GRAPH_TABLES & set(inspect(engine).get_table_names()))
    finally:
        sa.event.remove(sa.engine.Engine, "after_cursor_execute", after_lock)
        worker_start.set()
        worker.join(timeout=10)
        clean()
        engine.dispose()


@pytest.mark.skipif(not os.getenv("AGENTHUB_TEST_POSTGRES_URL"), reason="AGENTHUB_TEST_POSTGRES_URL is not set")
def test_postgresql_real_migration_matrix_requires_opt_in(
    monkeypatch: pytest.MonkeyPatch, isolated_postgres_url: str,
) -> None:
    database_url = isolated_postgres_url
    assert database_url.startswith("postgresql")
    engine = create_db_engine(database_url)
    metadata = isolated_schema_metadata()
    config = _alembic_config(database_url, monkeypatch)

    def clean() -> None:
        metadata.drop_all(engine)
        with engine.begin() as connection:
            connection.execute(text("DROP TABLE IF EXISTS alembic_version"))

    try:
        # Exercise the actual empty-database bootstrap path. Historical migrations
        # before the supported 0009 baseline are not a production bootstrap path.
        clean()
        command.upgrade(config, "head")
        assert WORK_GRAPH_TABLES.issubset(inspect(engine).get_table_names())
        command.downgrade(config, "0009_runtime_fabric_v1")
        command.upgrade(config, "0010_work_graph_v2")
        command.upgrade(config, "0010_work_graph_v2")
        command.upgrade(config, "head")
        command.downgrade(config, "0009_runtime_fabric_v1")
        assert not (WORK_GRAPH_TABLES & set(inspect(engine).get_table_names()))

        clean()
        metadata.create_all(engine)
        _drop_post_0010_tables(engine)
        command.stamp(config, "0009_runtime_fabric_v1")
        command.upgrade(config, "0010_work_graph_v2")
        assert WORK_GRAPH_TABLES.issubset(inspect(engine).get_table_names())

        command.downgrade(config, "0009_runtime_fabric_v1")
        metadata.tables["work_projects"].create(engine)
        with pytest.raises(RuntimeError, match="partial Work Graph V2 schema"):
            command.upgrade(config, "0010_work_graph_v2")

        clean()
        metadata.create_all(engine)
        _drop_post_0010_tables(engine)
        with engine.begin() as connection:
            connection.execute(text("ALTER TABLE work_projects ADD COLUMN unexpected TEXT"))
        command.stamp(config, "0009_runtime_fabric_v1")
        with pytest.raises(RuntimeError, match="incompatible Work Graph V2 schema shape"):
            command.upgrade(config, "0010_work_graph_v2")

        clean()
        metadata.create_all(engine)
        _drop_post_0010_tables(engine)
        with engine.begin() as connection:
            connection.execute(text("DROP INDEX uq_work_task_heads_space_task"))
            connection.execute(text("CREATE INDEX uq_work_task_heads_space_task ON work_task_heads (space_id)"))
        command.stamp(config, "0009_runtime_fabric_v1")
        with pytest.raises(RuntimeError, match="incompatible Work Graph V2 schema shape"):
            command.upgrade(config, "0010_work_graph_v2")
    finally:
        clean()
        engine.dispose()
