#!/usr/bin/env node
/**
 * Phase 3 Web Encrypted Read-Only Local Cache — Multi-Window Chromium Harness
 *
 * Modes:
 *   --mode security-audit          [--out <path>]   (Gate G3-2)
 *   --mode revocation-and-rollover [--out <path>]   (Gate G3-3)
 *   --mode benchmark [--runs 10]   [--out <path>]   (Gate G3-4)
 */

import { spawn } from 'node:child_process';
import {
  cpSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  rmSync,
  writeFileSync,
} from 'node:fs';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import process from 'node:process';
import { fileURLToPath } from 'node:url';
import WebSocket from 'ws';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const repoRoot = path.resolve(__dirname, '..');

const FROZEN_COLD_BASELINE_R7_P50_MS = 1585.95;
const SECONDARY_ENDPOINTS = [
  '/api/workers',
  '/api/jobs',
  '/api/schedules',
  '/api/providers',
  '/api/permissions',
  '/api/notifications',
  '/api/secrets',
  '/api/tasks',
];

function parseArgs(argv) {
  const out = { mode: '', runs: 10, outPath: '' };
  for (let i = 2; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === '--mode' && argv[i + 1]) {
      out.mode = argv[++i];
    } else if (arg.startsWith('--mode=')) {
      out.mode = arg.slice('--mode='.length);
    } else if (arg === '--runs' && argv[i + 1]) {
      out.runs = Number.parseInt(argv[++i], 10);
    } else if (arg.startsWith('--runs=')) {
      out.runs = Number.parseInt(arg.slice('--runs='.length), 10);
    } else if (arg === '--out' && argv[i + 1]) {
      out.outPath = argv[++i];
    } else if (arg.startsWith('--out=')) {
      out.outPath = arg.slice('--out='.length);
    }
  }
  if (!['security-audit', 'revocation-and-rollover', 'benchmark'].includes(out.mode)) {
    throw new Error(
      `Invalid or missing --mode "${out.mode}". Expected: security-audit | revocation-and-rollover | benchmark`,
    );
  }
  if (!Number.isInteger(out.runs) || out.runs < 1) {
    throw new Error(`Invalid --runs value: ${out.runs}`);
  }
  return out;
}

function resolveScratchRoot() {
  const winScratch = 'C:\\Temp\\agenthub-p3-scratch';
  if (process.platform === 'win32') {
    try {
      mkdirSync(winScratch, { recursive: true });
      return mkdtempSync(path.join(winScratch, 'bench_work_'));
    } catch {
      // Fallback to os.tmpdir()
    }
  }
  return mkdtempSync(path.join(os.tmpdir(), 'agenthub-p3-bench-'));
}

function resolvePythonExe() {
  const envPy = process.env.PYTHON_EXE;
  if (envPy && existsSync(envPy)) return envPy;
  const candidates =
    process.platform === 'win32'
      ? [
          path.join(repoRoot, '.venv', 'Scripts', 'python.exe'),
          path.resolve(repoRoot, '..', '..', '.venv', 'Scripts', 'python.exe'),
          'E:\\Work\\AgentHub-OSS\\.venv\\Scripts\\python.exe',
        ]
      : [
          path.join(repoRoot, '.venv', 'bin', 'python'),
          path.resolve(repoRoot, '..', '..', '.venv', 'bin', 'python'),
          'python3',
        ];
  for (const c of candidates) {
    if (c === 'python3' || existsSync(c)) return c;
  }
  throw new Error('Unable to locate Python .venv executable');
}

function resolveChromeExe() {
  const envChrome = process.env.CHROME_BIN;
  if (envChrome && existsSync(envChrome)) return envChrome;
  const candidates =
    process.platform === 'win32'
      ? [
          'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
          'C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe',
          'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
        ]
      : process.platform === 'darwin'
        ? ['/Applications/Google Chrome.app/Contents/MacOS/Google Chrome']
        : ['/usr/bin/google-chrome', '/usr/bin/google-chrome-stable', '/usr/bin/chromium-browser', '/usr/bin/chromium'];
  for (const c of candidates) {
    if (existsSync(c)) return c;
  }
  throw new Error('Unable to locate Chrome/Chromium executable');
}

async function getFreePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on('error', reject);
    srv.listen(0, '127.0.0.1', () => {
      const addr = srv.address();
      const port = typeof addr === 'object' && addr ? addr.port : 0;
      srv.close((err) => (err ? reject(err) : resolve(port)));
    });
  });
}

function round2(n) {
  return Math.round(n * 100) / 100;
}

function computeQuantiles(samples) {
  if (!Array.isArray(samples) || samples.length === 0) {
    throw new Error('computeQuantiles requires non-empty sample array');
  }
  const sorted = [...samples].sort((a, b) => a - b);
  const n = sorted.length;
  const r7 = (q) => {
    if (n === 1) return round2(sorted[0]);
    const idx = q * (n - 1);
    const lo = Math.floor(idx);
    const hi = Math.ceil(idx);
    const frac = idx - lo;
    return round2(sorted[lo] + frac * (sorted[hi] - sorted[lo]));
  };
  const nr = (q) => {
    const idx = Math.min(n - 1, Math.max(0, Math.ceil(q * n) - 1));
    return round2(sorted[idx]);
  };
  return {
    runs: n,
    rawSamplesMs: samples.map(round2),
    linearInterpolation: {
      p50Ms: r7(0.5),
      p95Ms: r7(0.95),
      maxMs: round2(sorted[n - 1]),
      minMs: round2(sorted[0]),
    },
    nearestRank: {
      p50Ms: nr(0.5),
      p95Ms: nr(0.95),
      maxMs: round2(sorted[n - 1]),
    },
  };
}

function assertCond(cond, message) {
  if (!cond) {
    throw new Error(`Assertion failed: ${message}`);
  }
}

function safeRmDir(dirPath) {
  for (let attempt = 0; attempt < 10; attempt += 1) {
    try {
      rmSync(dirPath, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
      return;
    } catch {
      // Wait briefly on Windows if SQLite WAL / Chrome handle is releasing
      Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 150);
    }
  }
  try {
    rmSync(dirPath, { recursive: true, force: true });
  } catch {
    // Best-effort scratch cleanup
  }
}

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

function cloneChromeProfileDir(srcDir, dstDir) {
  cpSync(srcDir, dstDir, {
    recursive: true,
    filter: (src) => {
      const base = path.basename(src);
      if (
        base === 'SingletonLock' ||
        base === 'SingletonCookie' ||
        base === 'SingletonSocket' ||
        base === 'DevToolsActivePort' ||
        base === 'lockfile' ||
        base === 'LOCK'
      ) {
        // Keep LevelDB LOCK files? Wait: LevelDB creates an empty `LOCK` file that is unlocked once Chrome exits,
        // so keeping or omitting `LOCK` is fine; only skip Chrome top-level Singleton*/DevToolsActivePort!
        return base === 'LOCK';
      }
      return true;
    },
  });
}

// ============================================================================
// Inline Python FastAPI + Static SPA Server
// ============================================================================

const PYTHON_SERVER_CODE = String.raw`
import datetime as dt
import json
import mimetypes
import os
from pathlib import Path
import sys

repo_root = Path(os.environ["BENCH_REPO_ROOT"])
sys.path.insert(0, str(repo_root / "apps" / "api"))
sys.path.insert(0, str(repo_root))
sys.path.insert(0, str(repo_root / "packages" / "protocol"))
sys.path.insert(0, str(repo_root / "workers" / "shared"))

from sqlalchemy import event, text
import uvicorn

from app.core.database import reset_database
from app.core.json import dumps_json
from app.core.phase2_ddl import SYNC_RESTORE_ID_SETTING
from app.core.resource_access import initialize_space_access
from app.core.security import hash_password, hash_token
from app.factory import create_app
from app.models import (
    AgentSession,
    AgentTimeline,
    SessionToken,
    SettingEntry,
    Space,
    SpaceMembership,
    User,
    Worker,
    WorkerGrant,
)

dist_dir = repo_root / "apps" / "web" / "dist"
seed_kind = os.environ.get("BENCH_SEED_KIND", "none")
port = int(os.environ["BENCH_PORT"])
reset_db = os.environ.get("BENCH_RESET_DB", "1") == "1"

fastapi_app = create_app()

if reset_db:
    reset_database(fastapi_app.state.db_engine)

PASSWORD = "Correct Horse Battery Staple 42"
PW_HASH = hash_password(PASSWORD)

def seed_benchmark():
    base_ts = dt.datetime(2026, 12, 1, 0, 0, 0)
    space_id = "sp_p3_bench"
    owner_id = "u_p3_bench_owner"
    worker_id = "wrk-p3-bench"
    with fastapi_app.state.SessionLocal() as db:
        db.add(User(id=owner_id, email="owner.bench@example.com", password_hash=PW_HASH, role="owner"))
        db.add(Space(space_id=space_id, slug="sp-p3-bench", name="Phase3 Bench Space", mode="private"))
        db.flush()
        db.add(SpaceMembership(space_id=space_id, user_id=owner_id, role="owner"))
        db.flush()
        initialize_space_access(db, space_id)
        db.add(
            Worker(
                space_id=space_id,
                worker_id=worker_id,
                machine_name="BenchHost",
                os="windows",
                status="online",
                token_hash=hash_token("wtok-bench"),
                workspace_roots_json=dumps_json(["E:/Work/AgentHub"]),
                reachable_backends_json=dumps_json(["codex"]),
            )
        )
        db.flush()
        db.add(
            WorkerGrant(
                space_id=space_id,
                worker_id=worker_id,
                user_id=owner_id,
                created_by=owner_id,
                capabilities_json=dumps_json(["session.control", "session.read", "worker.manage", "worker.read"]),
                version=1,
                state="active",
            )
        )
        sessions = []
        for idx in range(1, 4001):
            sid = f"ses_p3_{idx:04d}"
            ts = base_ts + dt.timedelta(seconds=idx)
            sessions.append(
                AgentSession(
                    space_id=space_id,
                    session_id=sid,
                    worker_id=worker_id,
                    backend="codex",
                    workspace_root="E:/Work/AgentHub",
                    project_name="AgentHub",
                    namespace="default",
                    mode="direct_reply",
                    runtime_session_ref=sid,
                    status="idle",
                    session_role="primary",
                    title=f"Bench Session {idx:04d}",
                    display_title=f"Bench Session {idx:04d}",
                    activity_summary=f"Summary {idx:04d}",
                    last_message="SEQ_120_LATEST_CONFIRMED_MARKER" if idx == 4000 else f"Last {idx:04d}",
                    last_role="assistant",
                    last_activity_at=ts,
                    updated_at=ts,
                    created_at=ts,
                )
            )
        db.bulk_save_objects(sessions)
        tl_rows = []
        for seq in range(1, 121):
            tl_ts = base_ts + dt.timedelta(seconds=3880 + seq)
            marker = (
                f"Confirmed message {seq} :: SEQ_120_LATEST_CONFIRMED_MARKER"
                if seq == 120
                else f"Confirmed message {seq}"
            )
            tl_rows.append(
                AgentTimeline(
                    space_id=space_id,
                    session_id="ses_p3_4000",
                    seq=seq,
                    item_type="user_message" if seq % 2 == 1 else "assistant_message",
                    role="user" if seq % 2 == 1 else "assistant",
                    status="completed",
                    text=marker,
                    payload_json="{}",
                    created_at=tl_ts,
                    updated_at=tl_ts,
                )
            )
        db.bulk_save_objects(tl_rows)
        db.commit()

def seed_revocation():
    base_ts = dt.datetime(2026, 12, 1, 0, 0, 0)
    owner_id = "u_p3_owner"
    viewer_id = "u_p3_viewer"
    space_id = "sp_p3_rev"
    with fastapi_app.state.SessionLocal() as db:
        db.add_all([
            User(id=owner_id, email="owner.g33@example.com", password_hash=PW_HASH, role="owner"),
            User(id=viewer_id, email="viewer.g33@example.com", password_hash=PW_HASH, role="viewer"),
            Space(space_id=space_id, slug="sp-p3-rev", name="Phase3 Revocation Space", mode="team"),
        ])
        db.flush()
        db.add_all([
            SpaceMembership(space_id=space_id, user_id=owner_id, role="owner"),
            SpaceMembership(space_id=space_id, user_id=viewer_id, role="viewer"),
        ])
        db.flush()
        initialize_space_access(db, space_id)
        db.add_all([
            Worker(
                space_id=space_id,
                worker_id="wrk-p3-alpha",
                machine_name="Alpha",
                os="linux",
                status="online",
                token_hash=hash_token("wtok-alpha"),
                workspace_roots_json=dumps_json(["/srv/unbound-alpha"]),
                reachable_backends_json=dumps_json(["codex"]),
            ),
            Worker(
                space_id=space_id,
                worker_id="wrk-p3-beta",
                machine_name="Beta",
                os="linux",
                status="online",
                token_hash=hash_token("wtok-beta"),
                workspace_roots_json=dumps_json(["/srv/unbound-beta"]),
                reachable_backends_json=dumps_json(["codex"]),
            ),
        ])
        db.flush()
        owner_caps = ["session.control", "session.read", "worker.manage", "worker.read"]
        for wid in ("wrk-p3-alpha", "wrk-p3-beta"):
            db.add(
                WorkerGrant(
                    space_id=space_id,
                    worker_id=wid,
                    user_id=owner_id,
                    created_by=owner_id,
                    capabilities_json=dumps_json(owner_caps),
                    version=1,
                    state="active",
                )
            )

        def add_s(sid, wid, ws, ts_offset_sec, role="primary", parent_id=None, archived=False):
            ts = base_ts + dt.timedelta(seconds=ts_offset_sec)
            db.add(
                AgentSession(
                    space_id=space_id,
                    session_id=sid,
                    worker_id=wid,
                    backend="codex",
                    workspace_root=ws,
                    project_name="UnboundProj",
                    namespace="default",
                    mode="direct_reply",
                    runtime_session_ref=sid,
                    status="idle",
                    session_role=role,
                    parent_session_id=parent_id,
                    subagent_role="helper" if role == "subagent" else None,
                    title=f"Title {sid}",
                    display_title=f"Title {sid}",
                    last_message=f"SENTINEL_TL_{sid}_SEQ_5",
                    last_role="assistant",
                    last_activity_at=ts,
                    updated_at=ts,
                    created_at=ts,
                    archived_at=ts if archived else None,
                )
            )
            return ts

        c = 1
        for i in range(1, 48):
            add_s(f"ses_alpha_act_{i:02d}", "wrk-p3-alpha", "/srv/unbound-alpha", c); c += 1
        for i in range(1, 4):
            add_s(f"ses_alpha_sub_{i:02d}", "wrk-p3-alpha", "/srv/unbound-alpha", c, role="subagent", parent_id="ses_alpha_act_01"); c += 1
        for i in range(1, 16):
            add_s(f"ses_alpha_arc_{i:02d}", "wrk-p3-alpha", "/srv/unbound-alpha", c, archived=True); c += 1
        for i in range(1, 6):
            add_s(f"ses_alpha_arc_sub_{i:02d}", "wrk-p3-alpha", "/srv/unbound-alpha", c, role="subagent", parent_id="ses_alpha_arc_01", archived=True); c += 1

        add_s("ses_beta_p01", "wrk-p3-beta", "/srv/unbound-beta", 200)
        add_s("ses_beta_c01", "wrk-p3-beta", "/srv/unbound-beta", 201, role="subagent", parent_id="ses_beta_p01")
        add_s("ses_beta_c02", "wrk-p3-beta", "/srv/unbound-beta", 202, role="subagent", parent_id="ses_beta_c01")
        for i in range(3, 8):
            add_s(f"ses_beta_c{i:02d}", "wrk-p3-beta", "/srv/unbound-beta", 200 + i, role="subagent", parent_id="ses_beta_p01")

        # Make ses_beta_act_01 newest (offset 532 down to 501) so deterministic selection picks ses_beta_act_01!
        for i in range(1, 33):
            add_s(f"ses_beta_act_{i:02d}", "wrk-p3-beta", "/srv/unbound-beta", 533 - i)
        for i in range(1, 26):
            add_s(f"ses_beta_arc_{i:02d}", "wrk-p3-beta", "/srv/unbound-beta", 350 - i, archived=True)

        named_18 = [
            "ses_alpha_act_01", "ses_alpha_act_02", "ses_alpha_act_03",
            "ses_alpha_arc_01", "ses_alpha_arc_02",
            "ses_beta_p01", "ses_beta_c01", "ses_beta_c02",
            *[f"ses_beta_act_{i:02d}" for i in range(1, 8)],
            *[f"ses_beta_arc_{i:02d}" for i in range(1, 4)],
        ]
        for tl_sid in named_18:
            for seq in range(1, 6):
                tl_ts = base_ts + dt.timedelta(minutes=15, seconds=seq)
                db.add(
                    AgentTimeline(
                        space_id=space_id,
                        session_id=tl_sid,
                        seq=seq,
                        item_type="assistant_message",
                        role="assistant",
                        status="completed",
                        text=f"SENTINEL_TL_{tl_sid}_SEQ_{seq}",
                        payload_json="{}",
                        created_at=tl_ts,
                        updated_at=tl_ts,
                    )
                )

        # Also seed sp_p3_205 for pinned-timestamp 205/201 dual-tail-page warm drain!
        sp_205 = "sp_p3_205"
        db.add(Space(space_id=sp_205, slug="sp-p3-205", name="205 Fixture Space", mode="private"))
        db.flush()
        db.add(SpaceMembership(space_id=sp_205, user_id=owner_id, role="owner"))
        db.flush()
        initialize_space_access(db, sp_205)
        db.add(
            Worker(
                space_id=sp_205,
                worker_id="wrk-205",
                machine_name="W205",
                os="linux",
                status="online",
                token_hash=hash_token("wtok-205"),
                workspace_roots_json=dumps_json(["/srv/205"]),
                reachable_backends_json=dumps_json(["codex"]),
            )
        )
        db.flush()
        db.add(
            WorkerGrant(
                space_id=sp_205,
                worker_id="wrk-205",
                user_id=owner_id,
                created_by=owner_id,
                capabilities_json=dumps_json(owner_caps),
                version=1,
                state="active",
            )
        )
        for idx in range(1, 206):
            sid_k = f"s{idx:03d}"
            if idx >= 202:
                init_ts = dt.datetime(2026, 12, 1, 0, 0, 206 - idx)
            else:
                init_ts = dt.datetime(2026, 12, 1, 0, 1, 0) + dt.timedelta(seconds=202 - idx)
            db.add(
                AgentSession(
                    space_id=sp_205,
                    session_id=sid_k,
                    worker_id="wrk-205",
                    backend="codex",
                    workspace_root="/srv/205",
                    project_name="P205",
                    namespace="default",
                    mode="direct_reply",
                    runtime_session_ref=sid_k,
                    status="idle",
                    title=sid_k,
                    display_title=sid_k,
                    last_message=f"SENTINEL_205_{sid_k}",
                    last_role="assistant",
                    last_activity_at=init_ts,
                    updated_at=init_ts,
                    created_at=init_ts,
                )
            )
        for seq in range(1, 4):
            ts_s001 = dt.datetime(2026, 12, 1, 0, 5, seq)
            db.add(
                AgentTimeline(
                    space_id=sp_205,
                    session_id="s001",
                    seq=seq,
                    item_type="assistant_message",
                    role="assistant",
                    status="completed",
                    text=f"SENTINEL_S001_SEQ_{seq}",
                    payload_json="{}",
                    created_at=ts_s001,
                    updated_at=ts_s001,
                )
            )
        db.commit()

def seed_security():
    owner_id = "u_sec_1"
    user2_id = "u_sec_2"
    with fastapi_app.state.SessionLocal() as db:
        db.add_all([
            User(id=owner_id, email="u1.sec@example.com", password_hash=PW_HASH, role="owner"),
            User(id=user2_id, email="u2.sec@example.com", password_hash=PW_HASH, role="owner"),
            Space(space_id="sp_S", slug="sp-sec-s", name="Space S", mode="team"),
            Space(space_id="sp_T", slug="sp-sec-t", name="Space T", mode="team"),
        ])
        db.flush()
        db.add_all([
            SpaceMembership(space_id="sp_S", user_id=owner_id, role="owner"),
            SpaceMembership(space_id="sp_T", user_id=owner_id, role="owner"),
            SpaceMembership(space_id="sp_S", user_id=user2_id, role="owner"),
        ])
        db.flush()
        initialize_space_access(db, "sp_S")
        initialize_space_access(db, "sp_T")
        db.commit()

if reset_db:
    if seed_kind == "benchmark":
        seed_benchmark()
    elif seed_kind == "revocation":
        seed_revocation()
    elif seed_kind == "security":
        seed_security()

# Internal test-control endpoints ONLY mounted for revocation/rollover DB mutations (205/201 & restore_id)
async def _read_json_body(receive):
    chunks = []
    while True:
        msg = await receive()
        chunks.append(msg.get("body", b""))
        if not msg.get("more_body", False):
            break
    raw = b"".join(chunks)
    return json.loads(raw.decode("utf-8")) if raw else {}

async def combined_asgi_app(scope, receive, send):
    if scope["type"] != "http":
        await fastapi_app(scope, receive, send)
        return
    req_path = scope.get("path", "/")
    if req_path == "/__bench_admin/apply_205_mutations" and scope["method"] == "POST":
        with fastapi_app.state.SessionLocal() as db:
            ts_arch = dt.datetime(2026, 12, 1, 1, 0, 0)
            db.query(AgentSession).filter(
                AgentSession.space_id == "sp_p3_205",
                AgentSession.session_id == "s002",
            ).update({"archived_at": ts_arch, "updated_at": ts_arch})
            l_order = ["s001", *[f"s{k:03d}" for k in range(3, 202)]]
            base_2h = dt.datetime(2026, 12, 1, 2, 0, 0)
            for j, sid_u in enumerate(l_order):
                ts_u = base_2h + dt.timedelta(seconds=200 - j)
                db.query(AgentSession).filter(
                    AgentSession.space_id == "sp_p3_205",
                    AgentSession.session_id == sid_u,
                ).update({"updated_at": ts_u, "last_activity_at": ts_u})
            db.commit()
        body = b'{"ok":true}'
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": body})
        return

    if req_path == "/__bench_admin/rotate_restore_id" and scope["method"] == "POST":
        payload = await _read_json_body(receive)
        new_id = str(payload.get("restore_id", "f" * 32))
        with fastapi_app.state.SessionLocal() as db:
            db.execute(
                text(
                    "UPDATE setting_entries SET value_json = :val "
                    "WHERE scope_type = 'system' AND scope_id = 'global' AND key = :k"
                ),
                {"val": json.dumps(new_id), "k": SYNC_RESTORE_ID_SETTING},
            )
            db.commit()
        body = b'{"ok":true}'
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": body})
        return

    if req_path == "/__bench_admin/revoke_user_sessions" and scope["method"] == "POST":
        payload = await _read_json_body(receive)
        uid = str(payload.get("user_id", ""))
        now_utc = dt.datetime.utcnow()
        with fastapi_app.state.SessionLocal() as db:
            db.query(SessionToken).filter(SessionToken.user_id == uid).update({"revoked_at": now_utc})
            db.commit()
        body = b'{"ok":true}'
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": body})
        return

    if req_path == "/__bench_admin/set_cache_disabled" and scope["method"] == "POST":
        payload = await _read_json_body(receive)
        fastapi_app.state.settings.readonly_local_cache_disabled = bool(payload.get("disabled", True))
        body = b'{"ok":true}'
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": body})
        return

    if req_path.startswith("/api"):
        await fastapi_app(scope, receive, send)
        return

    rel = req_path.lstrip("/")
    candidate = (dist_dir / rel).resolve() if rel else (dist_dir / "index.html").resolve()
    try:
        candidate.relative_to(dist_dir.resolve())
    except ValueError:
        candidate = (dist_dir / "index.html").resolve()

    if not candidate.is_file():
        if req_path.startswith("/downloads/"):
            await send({"type": "http.response.start", "status": 404, "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": b'{"detail":"not found"}'})
            return
        candidate = (dist_dir / "index.html").resolve()

    ctype, _ = mimetypes.guess_type(str(candidate))
    if candidate.suffix == ".js" or candidate.suffix == ".mjs":
        ctype = "application/javascript; charset=utf-8"
    elif candidate.suffix == ".css":
        ctype = "text/css; charset=utf-8"
    elif candidate.suffix == ".html":
        ctype = "text/html; charset=utf-8"
    elif candidate.suffix == ".svg":
        ctype = "image/svg+xml"
    elif not ctype:
        ctype = "application/octet-stream"

    data = candidate.read_bytes()
    await send({
        "type": "http.response.start",
        "status": 200,
        "headers": [
            (b"content-type", ctype.encode("latin-1")),
            (b"content-length", str(len(data)).encode("latin-1")),
            (b"cache-control", b"no-cache"),
        ],
    })
    await send({"type": "http.response.body", "body": data})

if __name__ == "__main__":
    uvicorn.run(combined_asgi_app, host="127.0.0.1", port=port, log_level="warning")
`;

async function startAgentHubServer({
  workDir,
  dbFileName = 'bench.db',
  seedKind = 'none',
  resetDb = true,
  extraEnv = {},
}) {
  const port = await getFreePort();
  const dbPath = path.join(workDir, dbFileName).replace(/\\/g, '/');
  const pythonExe = resolvePythonExe();
  const origin = `http://127.0.0.1:${port}`;

  const child = spawn(pythonExe, ['-u', '-c', PYTHON_SERVER_CODE], {
    cwd: repoRoot,
    stdio: ['ignore', 'pipe', 'pipe'],
    env: {
      ...process.env,
      PYTHONDONTWRITEBYTECODE: '1',
      BENCH_REPO_ROOT: repoRoot,
      BENCH_PORT: String(port),
      BENCH_SEED_KIND: seedKind,
      BENCH_RESET_DB: resetDb ? '1' : '0',
      AGENTHUB_DATABASE_URL: `sqlite+pysqlite:///${dbPath}`,
      AGENTHUB_BOOTSTRAP_TOKEN: 'bootstrap-bench-token',
      AGENTHUB_WORKER_REGISTRATION_TOKEN: 'worker-bench-token',
      AGENTHUB_COOKIE_SECURE: 'false',
      AGENTHUB_RATE_LIMIT_ENABLED: 'false',
      AGENTHUB_WORK_GRAPH_V2_API_ENABLED: 'true',
      AGENTHUB_INBOX_ACL_OMISSION_ENABLED: 'true',
      AGENTHUB_CORS_ORIGINS: JSON.stringify([origin]),
      AGENTHUB_FILE_TRANSFER_DIR: path.join(workDir, 'transfers'),
      ...extraEnv,
    },
  });

  let stderrBuf = '';
  child.stderr.on('data', (chunk) => {
    stderrBuf += chunk.toString('utf8');
  });

  const deadline = Date.now() + 30_000;
  let ready = false;
  while (Date.now() < deadline) {
    if (child.exitCode !== null) {
      throw new Error(`Python server exited prematurely (${child.exitCode}):\n${stderrBuf}`);
    }
    try {
      const res = await fetch(`${origin}/api/auth/me`);
      if (res.status === 401 || res.status === 200) {
        ready = true;
        break;
      }
    } catch {
      // Server still booting
    }
    await sleep(80);
  }
  if (!ready) {
    child.kill();
    throw new Error(`Timed out waiting for AgentHub server at ${origin}:\n${stderrBuf}`);
  }

  return {
    port,
    origin,
    dbPath,
    async stop() {
      if (child.exitCode !== null) return;
      child.kill();
      await Promise.race([
        new Promise((r) => child.once('exit', r)),
        sleep(3_000),
      ]);
    },
  };
}

// ============================================================================
// Minimal Multi-Window Headless Chrome CDP Client
// ============================================================================

async function launchHeadlessChrome(profileDir) {
  mkdirSync(profileDir, { recursive: true });
  const chromeExe = resolveChromeExe();
  const args = [
    '--headless=new',
    '--remote-debugging-port=0',
    `--user-data-dir=${profileDir}`,
    '--no-first-run',
    '--no-default-browser-check',
    '--disable-background-networking',
    '--disable-sync',
    '--disable-extensions',
    '--disable-default-apps',
    '--disable-popup-blocking',
    '--disable-component-update',
    '--disable-gpu',
    '--disable-software-rasterizer',
    '--disable-renderer-backgrounding',
    '--disable-background-timer-throttling',
    '--disable-backgrounding-occluded-windows',
    '--disable-ipc-flooding-protection',
    '--mute-audio',
    '--window-size=1440,900',
    'about:blank',
  ];

  const child = spawn(chromeExe, args, {
    stdio: ['ignore', 'pipe', 'pipe'],
    env: process.env,
  });

  const wsEndpoint = await new Promise((resolve, reject) => {
    let errText = '';
    const timer = setTimeout(() => {
      reject(new Error(`Timed out waiting for Chrome DevTools WS:\n${errText}`));
    }, 20_000);

    const onChunk = (chunk) => {
      errText += chunk.toString('utf8');
      const m = /DevTools listening on (ws:\/\/[^\r\n]+)/.exec(errText);
      if (m) {
        clearTimeout(timer);
        child.stderr.off('data', onChunk);
        resolve(m[1].trim());
      }
    };
    child.stderr.on('data', onChunk);
    child.once('exit', (code) => {
      clearTimeout(timer);
      reject(new Error(`Chrome exited before DevTools WS (${code}):\n${errText}`));
    });
  });

  const ws = new WebSocket(wsEndpoint, { perMessageDeflate: false });
  await new Promise((resolve, reject) => {
    ws.once('open', resolve);
    ws.once('error', reject);
  });

  let nextMsgId = 1;
  const pendingById = new Map();
  const sessionEventHandlers = new Map();

  ws.on('message', (raw) => {
    const msg = JSON.parse(raw.toString('utf8'));
    if (typeof msg.id === 'number') {
      const p = pendingById.get(msg.id);
      if (p) {
        pendingById.delete(msg.id);
        if (msg.error) p.reject(new Error(`CDP ${p.method} error: ${JSON.stringify(msg.error)}`));
        else p.resolve(msg.result);
      }
      return;
    }
    if (msg.sessionId && msg.method) {
      const list = sessionEventHandlers.get(msg.sessionId);
      if (list) {
        for (const fn of list) fn(msg.method, msg.params ?? {});
      }
    }
  });

  const sendCdp = (method, params = {}, sessionId = undefined) =>
    new Promise((resolve, reject) => {
      const id = nextMsgId++;
      pendingById.set(id, { method, resolve, reject });
      const payload = sessionId ? { id, method, params, sessionId } : { id, method, params };
      ws.send(JSON.stringify(payload), (err) => {
        if (err) {
          pendingById.delete(id);
          reject(err);
        }
      });
    });

  const versionInfo = await sendCdp('Browser.getVersion');
  let claimedInitialTarget = false;

  async function openWindow({ initScript = '', url = '' } = {}) {
    let targetId = null;
    if (!claimedInitialTarget) {
      claimedInitialTarget = true;
      const { targetInfos } = await sendCdp('Target.getTargets');
      const existingPage = (targetInfos || []).find(
        (t) => t.type === 'page' && (t.url === 'about:blank' || t.url === ''),
      );
      if (existingPage) {
        targetId = existingPage.targetId;
      }
    }
    if (!targetId) {
      const created = await sendCdp('Target.createTarget', {
        url: 'about:blank',
        newWindow: true,
      });
      targetId = created.targetId;
    }
    const { sessionId } = await sendCdp('Target.attachToTarget', {
      targetId,
      flatten: true,
    });

    const netByReqId = new Map();
    const handlers = [];
    sessionEventHandlers.set(sessionId, handlers);

    handlers.push((method, params) => {
      if (method === 'Network.requestWillBeSent') {
        netByReqId.set(params.requestId, {
          requestId: params.requestId,
          method: params.request?.method ?? 'GET',
          url: params.request?.url ?? '',
          status: 0,
          encodedDataLength: 0,
        });
      } else if (method === 'Network.responseReceived') {
        const rec = netByReqId.get(params.requestId);
        if (rec) rec.status = params.response?.status ?? 0;
      } else if (method === 'Network.loadingFinished') {
        const rec = netByReqId.get(params.requestId);
        if (rec) rec.encodedDataLength = params.encodedDataLength ?? 0;
      }
    });

    await sendCdp('Target.activateTarget', { targetId });
    await sendCdp('Page.enable', {}, sessionId);
    await sendCdp('Page.bringToFront', {}, sessionId);
    await sendCdp('Runtime.enable', {}, sessionId);
    await sendCdp('Network.enable', {}, sessionId);

    if (initScript) {
      await sendCdp(
        'Page.addScriptToEvaluateOnNewDocument',
        { source: initScript },
        sessionId,
      );
    }

    const win = {
      targetId,
      sessionId,
      send: (m, p = {}) => sendCdp(m, p, sessionId),
      getNetworkLog: () => Array.from(netByReqId.values()),
      clearNetworkLog: () => netByReqId.clear(),
      async setCookie({ name, value, url: cookieUrl, httpOnly = true }) {
        const expires = Math.floor(Date.now() / 1000) + 86400 * 7;
        await sendCdp(
          'Network.setCookie',
          { name, value, url: cookieUrl, path: '/', httpOnly, expires },
          sessionId,
        );
      },
      async setAuthCookies(auth, cookieUrl) {
        const expires = Math.floor(Date.now() / 1000) + 86400 * 7;
        await sendCdp(
          'Network.setCookie',
          { name: 'agenthub_session', value: auth.cookieVal, url: cookieUrl, path: '/', httpOnly: true, expires },
          sessionId,
        );
        if (auth.csrfCookieVal) {
          await sendCdp(
            'Network.setCookie',
            { name: 'agenthub_csrf', value: auth.csrfCookieVal, url: cookieUrl, path: '/', httpOnly: false, expires },
            sessionId,
          );
        }
      },
      async clearBrowserCookies() {
        await sendCdp('Network.clearBrowserCookies', {}, sessionId);
      },
      async navigate(targetUrl) {
        const loadDone = new Promise((resolve) => {
          const listener = (m) => {
            if (m === 'Page.loadEventFired') {
              const idx = handlers.indexOf(listener);
              if (idx >= 0) handlers.splice(idx, 1);
              resolve();
            }
          };
          handlers.push(listener);
          setTimeout(() => {
            const idx = handlers.indexOf(listener);
            if (idx >= 0) handlers.splice(idx, 1);
            resolve();
          }, 10_000);
        });
        await sendCdp('Page.navigate', { url: targetUrl }, sessionId);
        await loadDone;
      },
      async reload() {
        const loadDone = new Promise((resolve) => {
          const listener = (m) => {
            if (m === 'Page.loadEventFired') {
              const idx = handlers.indexOf(listener);
              if (idx >= 0) handlers.splice(idx, 1);
              resolve();
            }
          };
          handlers.push(listener);
          setTimeout(() => {
            const idx = handlers.indexOf(listener);
            if (idx >= 0) handlers.splice(idx, 1);
            resolve();
          }, 10_000);
        });
        await sendCdp('Page.reload', { ignoreCache: false }, sessionId);
        await loadDone;
      },
      async eval(expression) {
        const res = await sendCdp(
          'Runtime.evaluate',
          {
            expression,
            awaitPromise: true,
            returnByValue: true,
          },
          sessionId,
        );
        if (res.exceptionDetails) {
          const desc =
            res.exceptionDetails.exception?.description ||
            res.exceptionDetails.text ||
            JSON.stringify(res.exceptionDetails);
          throw new Error(`Page eval error: ${desc}`);
        }
        return res.result?.value;
      },
      async waitFor(predicateExpr, timeoutMs = 20_000, pollMs = 40) {
        const deadline = Date.now() + timeoutMs;
        let lastVal = null;
        while (Date.now() < deadline) {
          try {
            lastVal = await win.eval(predicateExpr);
            if (lastVal) return lastVal;
          } catch {
            // Navigation in progress
          }
          await sleep(pollMs);
        }
        throw new Error(`Timed out (${timeoutMs}ms) waiting for: ${predicateExpr}`);
      },
      async close() {
        sessionEventHandlers.delete(sessionId);
        await sendCdp('Target.closeTarget', { targetId }).catch(() => undefined);
      },
    };

    if (url) {
      await win.navigate(url);
    }
    return win;
  }

  async function gracefulClose() {
    if (child.exitCode !== null) {
      ws.close();
      return;
    }
    const exited = new Promise((r) => child.once('exit', r));
    await sendCdp('Browser.close').catch(() => undefined);
    await Promise.race([exited, sleep(5_000)]);
    if (child.exitCode === null) {
      child.kill();
      await Promise.race([exited, sleep(2_000)]);
    }
    try {
      ws.close();
    } catch {
      // Ignore
    }
  }

  return {
    browserVersion: versionInfo.product || 'Chrome',
    openWindow,
    gracefulClose,
  };
}

function extractSetCookieValue(res, cookieName = 'agenthub_session') {
  const setCookies =
    typeof res.headers.getSetCookie === 'function'
      ? res.headers.getSetCookie()
      : [res.headers.get('set-cookie')].filter(Boolean);
  for (const raw of setCookies) {
    const m = new RegExp(`${cookieName}=([^;]+)`).exec(raw);
    if (m) return m[1];
  }
  return '';
}

async function apiLoginFromNode(origin, email, password = 'Correct Horse Battery Staple 42') {
  const res = await fetch(`${origin}/api/auth/login`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email, password }),
  });
  if (!res.ok) {
    throw new Error(`Login failed for ${email}: ${res.status} ${await res.text()}`);
  }
  const cookieVal = extractSetCookieValue(res, 'agenthub_session');
  const csrfCookieVal = extractSetCookieValue(res, 'agenthub_csrf');
  const body = await res.json();
  return { cookieVal, csrfCookieVal, body };
}

// ============================================================================
// Mode 1: G3-2 Multi-Window Security Audit (`--mode security-audit`)
// ============================================================================

async function runSecurityAuditMode(workDir) {
  const server = await startAgentHubServer({
    workDir,
    dbFileName: 'security.db',
    seedKind: 'security',
  });

  try {
    const profileWebLocks = path.join(workDir, 'chrome_security_locks');
    const browser = await launchHeadlessChrome(profileWebLocks);
    let securityReport;

    try {
      // Open Window A & Window B in the SAME Chrome profile (real shared IDB + Web Locks + BroadcastChannel!)
      const winA = await browser.openWindow({ url: `${server.origin}/` });
      const winB = await browser.openWindow({ url: `${server.origin}/` });
      const winC = await browser.openWindow({ url: `${server.origin}/` });

      await winA.waitFor('Boolean(window.__AGENTHUB_RO_CACHE_DEBUG__)');
      await winB.waitFor('Boolean(window.__AGENTHUB_RO_CACHE_DEBUG__)');
      await winC.waitFor('Boolean(window.__AGENTHUB_RO_CACHE_DEBUG__)');

      const u1Login = await apiLoginFromNode(server.origin, 'u1.sec@example.com');

      // 1) WebCrypto non-extractable keys + 4,000 summaries + 21->20 LRU timelines + open_ingest "" + raw fast_mode vs patched negative + 0 sentinels
      const cryptoAndC3Audit = await winA.eval(`(async () => {
        const dbg = window.__AGENTHUB_RO_CACHE_DEBUG__;
        const ops = dbg.ops;
        dbg.resetMetrics();
        dbg.setAuditForbiddenSentinels([
          'SECRET_VALUE_LEAK',
          'RAW_TOOL_RESULT_BLOB',
          'OPTIMISTIC_DRAFT_TEXT',
        ]);

        const origin = window.location.origin;
        const tag = ${JSON.stringify(u1Login.body.issued_session_tag)};
        const metaInit = await ops.runTIssueTx({
          issuedSessionTag: tag,
          userId: 'u_sec_1',
          normalizedOrigin: origin,
          spaceId: 'sp_S',
        });
        const krRes = await ops.installPreparedKeyringTx({
          webPolicyBinding: ops.captureWebPolicyBinding(metaInit, origin, 'u_sec_1'),
        });
        const kr = krRes.keyring;
        const nonExtractable = kr.aesKey.extractable === false && kr.hmacKey.extractable === false;

        const scopeS = await ops.deriveScopeHash(
          kr.hmacKey,
          ops.buildCanonicalScope(origin, 'u_sec_1', 'sp_S'),
        );
        const scopeT = await ops.deriveScopeHash(
          kr.hmacKey,
          ops.buildCanonicalScope(origin, 'u_sec_1', 'sp_T'),
        );

        const mkSes = (id, spaceId, idx, extra = {}) => ({
          space_id: spaceId,
          session_id: id,
          backend: 'codex',
          worker_id: 'wrk-sec',
          workspace_root: '/srv/sec',
          project_name: 'SecProj',
          namespace: 'default',
          mode: 'direct_reply',
          runtime_session_ref: id,
          status: 'idle',
          session_role: 'primary',
          parent_session_id: null,
          subagent_role: null,
          execution_status: 'idle',
          execution_status_source: 'worker',
          execution_status_seq: 1,
          execution_status_observed_at: '2026-12-07T00:00:00Z',
          attention_status: 'seen',
          attention_reason: '',
          attention_revision: 1,
          attention_changed_at: '2026-12-07T00:00:00Z',
          title: 'Title ' + id,
          display_title: 'Title ' + id,
          custom_title: null,
          heuristic_title: 'Title ' + id,
          llm_title: null,
          activity_summary: 'Sum ' + id,
          last_message: 'Msg ' + id,
          last_activity_at: '2026-12-07T01:00:00Z',
          last_role: 'assistant',
          controls: { model: 'gpt-5', yolo: false, secret_ref: 'SECRET_VALUE_LEAK' },
          runtime_metadata: { debug_secret: 'SECRET_VALUE_LEAK' },
          metadata: { raw_secret: 'SECRET_VALUE_LEAK' },
          archived_at: null,
          updated_at: new Date(Date.UTC(2026, 11, 7, 1, 0, 0) + idx * 1000).toISOString(),
          ...extra,
        });

        // Open ingest session with worker_id === "", omitted latest_session_id vs present, and raw fast_mode
        const openIngestRaw = mkSes('ses_open_ingest_1', 'sp_S', 4001, {
          mode: 'open_ingest',
          worker_id: '',
          runtime_metadata: {
            fast_mode: {
              state: 'enabled',
              supported: true,
              service_tier: 'flex',
              reasoning_effort: 'high',
              observed_at: '2026-12-07T01:00:00Z',
              error_code: null,
              error_text: null,
            },
            leak: 'SECRET_VALUE_LEAK',
          },
        });
        const fastPos = ops.projectSessionSummaryForCache(openIngestRaw, { allowRawServerFastMode: true });
        const fastNeg = ops.projectSessionSummaryForCache(openIngestRaw, { allowRawServerFastMode: false });

        const sessions4000 = Array.from({ length: 3999 }, (_, i) =>
          mkSes('ses_s_' + String(i + 1).padStart(4, '0'), 'sp_S', i + 1),
        );
        sessions4000.push(openIngestRaw);

        const getMeta = async () => {
          const db = await ops.openReadonlyCacheDb();
          const tx = db.transaction(['keyrings'], 'readonly');
          const req = tx.objectStore('keyrings').get('__meta__');
          const m = await new Promise((res, rej) => {
            req.onsuccess = () => res(req.result);
            req.onerror = () => rej(req.error);
          });
          db.close();
          return ops.normalizeCacheMeta(m);
        };

        const mNow = await getMeta();
        const ownerS = ops.captureSourceOwner({
          meta: mNow,
          normalizedOrigin: origin,
          userId: 'u_sec_1',
          spaceId: 'sp_S',
          scopeHash: scopeS,
        });
        await ops.persistInboxCheckpointInScope({
          sourceOwner: ownerS,
          archivedView: false,
          paginationComplete: true,
          inboxCursor: openIngestRaw.updated_at + '|ses_open_ingest_1',
          aclToken: 'at2_' + 'a'.repeat(40),
          rawSessions: sessions4000,
          allowRawServerFastMode: true,
        });

        // Seed 21 timelines in sp_S -> LRU caps at 20!
        const baseNowMs = Date.now();
        for (let t = 1; t <= 21; t += 1) {
          const sid = 'ses_s_' + String(t).padStart(4, '0');
          const row = {
            session_id: sid,
            seq: 1,
            item_type: 'assistant_message',
            role: 'assistant',
            status: 'completed',
            tool_call_id: null,
            tool_name: null,
            text: 'Confirmed-' + sid,
            payload: { summary: 'clean', result: 'RAW_TOOL_RESULT_BLOB' },
            created_at: '2026-12-07T01:00:01.000000Z',
            updated_at: '2026-12-07T01:00:01.000000Z',
          };
          const td2 = 'td2_' + (await ops.sha256Utf8Hex(JSON.stringify([[
            sid, 1, 'assistant_message', 'assistant', 'completed', null, null, 'Confirmed-' + sid, { summary: 'clean' }, row.created_at, row.updated_at
          ]])));
          const mLoop = await getMeta();
          await ops.persistTimelineInScope({
            sourceOwner: ops.captureSourceOwner({
              meta: mLoop,
              normalizedOrigin: origin,
              userId: 'u_sec_1',
              spaceId: 'sp_S',
              scopeHash: scopeS,
            }),
            sessionId: sid,
            rawItems: [row],
            isSingleFullSessionSync: true,
            hasMore: false,
            timelineDigest: td2,
            nextAfterSeq: 1,
            nextAfterCursor: row.updated_at + '|1',
            nowMs: baseNowMs + t * 100,
          });
        }

        // Also seed Space T checkpoint & timeline
        const metaT = await ops.switchActiveSpaceTx({ nextSpaceId: 'sp_T' });
        const ownerT = ops.captureSourceOwner({
          meta: metaT,
          normalizedOrigin: origin,
          userId: 'u_sec_1',
          spaceId: 'sp_T',
          scopeHash: scopeT,
        });
        const sesT1 = mkSes('ses_t_0001', 'sp_T', 10);
        await ops.persistInboxCheckpointInScope({
          sourceOwner: ownerT,
          archivedView: false,
          paginationComplete: true,
          inboxCursor: sesT1.updated_at + '|ses_t_0001',
          aclToken: 'at2_' + 'b'.repeat(40),
          rawSessions: [sesT1],
          allowRawServerFastMode: true,
        });

        // Inspect raw IDB records for opaque PKs and 0 plaintext leaks
        const dbInspect = await ops.openReadonlyCacheDb();
        const txRec = dbInspect.transaction(['records'], 'readonly');
        const allRecs = await new Promise((res, rej) => {
          const r = txRec.objectStore('records').getAll();
          r.onsuccess = () => res(r.result);
          r.onerror = () => rej(r.error);
        });
        dbInspect.close();
        const dec = new TextDecoder();
        let rawCipherSentinelHits = 0;
        let nonOpaquePkCount = 0;
        for (const r of allRecs) {
          if (!/^[0-9a-f]{64}:[0-9a-f]{64}$/.test(r.pk)) nonOpaquePkCount += 1;
          const rawTxt = dec.decode(r.ciphertext);
          if (
            rawTxt.includes('SECRET_VALUE_LEAK') ||
            rawTxt.includes('RAW_TOOL_RESULT_BLOB') ||
            rawTxt.includes('OPTIMISTIC_DRAFT_TEXT') ||
            rawTxt.includes('ses_open_ingest_1')
          ) {
            rawCipherSentinelHits += 1;
          }
        }

        const hydS = await ops.hydrateCandidateSnapshotFromScope({
          normalizedOrigin: origin,
          userId: 'u_sec_1',
          spaceId: 'sp_S',
        });

        // 3-Axis classifier checks including non-string array digest ["<64-hex>"] -> D-InvalidRemainder!
        const liveNow = await ops.queryLiveReadersFromLocks();
        const mCur = await getMeta();
        const arrDigestClass = ops.classifyScopedOpById({
          id: 'arr_dig_1',
          rawCmdText: JSON.stringify({
            sourceOwner: ownerS,
            rootSessionId: 'ses_s_0002',
            rootSessionHash: 'a'.repeat(64),
            reason: 'acl_revoke',
            revocationProofKind: 'inbox_token',
            revokedTokenDigest: ['b'.repeat(64)],
          }),
          waitEnvText: null,
          meta: mCur,
          liveReaders: liveNow,
          policyState: 'allowed',
          scopeManifestReadable: true,
        });
        const holdNoopClass = ops.classifyScopedOpById({
          id: 'hold_noop_1',
          rawCmdText: JSON.stringify({
            sourceOwner: ownerS,
            rootSessionId: 'ses_s_0002',
            rootSessionHash: 'a'.repeat(64),
            reason: 'acl_revoke',
            revocationProofKind: 'concrete_error_no_token',
            revokedTokenDigest: null,
          }),
          waitEnvText: null,
          meta: mCur,
          liveReaders: liveNow,
          policyState: 'memory_noop',
          scopeManifestReadable: true,
        });

        // Hold-On-MemoryNoop preserves pending evict-op without deleting it!
        localStorage.setItem('agenthub.ro-cache-evict-op.noop_keep_1', '{"corrupt":true}');
        await ops.runScopedRecoveryCycle({
          candidateScopeHash: scopeT,
          policyProvider: () => 'memory_noop',
        });
        const noopPreservedPendingKey =
          localStorage.getItem('agenthub.ro-cache-evict-op.noop_keep_1') !== null;
        localStorage.removeItem('agenthub.ro-cache-evict-op.noop_keep_1');

        const metrics = dbg.getMetrics();
        return {
          nonExtractable,
          fastModePositiveState: fastPos?.runtime_metadata?.fast_mode?.state ?? null,
          fastModeNegativeEmpty: Object.keys(fastNeg?.runtime_metadata ?? {}).length === 0,
          openIngestEmptyWorkerAccepted: fastPos?.worker_id === '',
          hydratedSessionCountS: hydS.candidate?.activeCheckpoint?.items?.length ?? 0,
          hydratedTimelineCountS: Object.keys(hydS.candidate?.timelinesBySessionId ?? {}).length,
          oldestTimelineEvicted: !('ses_s_0001' in (hydS.candidate?.timelinesBySessionId ?? {})),
          rawCipherSentinelHits,
          nonOpaquePkCount,
          metricsForbiddenCountsZero:
            metrics.rawCiphertextForbiddenSentinelCount === 0 &&
            metrics.decryptedProjectionForbiddenSentinelCount === 0,
          arrDigestClassKind: arrDigestClass.kind,
          holdNoopClassKind: holdNoopClass.kind,
          noopPreservedPendingKey,
          scopeS,
          scopeT,
          installedGen: kr.installedGen,
        };
      })()`);

      assertCond(cryptoAndC3Audit.nonExtractable, 'WebCrypto keys must be non-extractable');
      assertCond(cryptoAndC3Audit.fastModePositiveState === 'enabled', 'Raw server fast_mode must project');
      assertCond(cryptoAndC3Audit.fastModeNegativeEmpty, 'Client-patched fast_mode must be excluded');
      assertCond(cryptoAndC3Audit.openIngestEmptyWorkerAccepted, 'open_ingest worker_id === "" must be accepted');
      assertCond(cryptoAndC3Audit.hydratedSessionCountS === 4000, 'Expected 4,000 cached summaries in S');
      assertCond(cryptoAndC3Audit.hydratedTimelineCountS === 20 && cryptoAndC3Audit.oldestTimelineEvicted, 'Expected 20 LRU timelines');
      assertCond(cryptoAndC3Audit.rawCipherSentinelHits === 0 && cryptoAndC3Audit.nonOpaquePkCount === 0, 'Expected 0 plaintext sentinel hits & 100% opaque PKs');
      assertCond(cryptoAndC3Audit.arrDigestClassKind === 'D-InvalidRemainder', 'Array digest must fall into D-InvalidRemainder');
      assertCond(cryptoAndC3Audit.holdNoopClassKind === 'Hold-On-MemoryNoop' && cryptoAndC3Audit.noopPreservedPendingKey, 'memory_noop must preserve pending eviction keys');

      // 2) Multi-Window Foreign `S` Uncommitted Eviction Non-Blocking `T` Reveal + Pre/Post-Registration S->T & S->T->S Switch!
      // Window B holds a LIVE frozen reader lock in Space S (without auto-acking!)
      const winBReaderId = await winB.eval(`(async () => {
        const ops = window.__AGENTHUB_RO_CACHE_DEBUG__.ops;
        const rB = new ops.CacheReaderRegistrationHandle('reader-winB-frozen');
        await rB.ensureAliveSharedLock();
        rB.setTarget('sp_S', ${JSON.stringify(cryptoAndC3Audit.scopeS)});
        localStorage.setItem(
          'agenthub.ro-cache-reader-reg.v2:' + rB.readerId,
          JSON.stringify({
            readerId: rB.readerId,
            installedGen: ${cryptoAndC3Audit.installedGen},
            scopeHash: ${JSON.stringify(cryptoAndC3Audit.scopeS)},
            visible: true,
            updatedAtMs: Date.now(),
          }),
        );
        window.__FROZEN_S_READER__ = rB;
        return rB.readerId;
      })()`);

      const multiWindowV2Audit = await winA.eval(`(async () => {
        const dbg = window.__AGENTHUB_RO_CACHE_DEBUG__;
        const ops = dbg.ops;
        dbg.resetMetrics();
        const origin = window.location.origin;
        const scopeS = ${JSON.stringify(cryptoAndC3Audit.scopeS)};
        const scopeT = ${JSON.stringify(cryptoAndC3Audit.scopeT)};

        const rA = new ops.CacheReaderRegistrationHandle('reader-winA-switch');
        await rA.ensureAliveSharedLock();

        // Pre/Post-registration S -> T & S -> T -> S switch compensation
        await ops.switchActiveSpaceTx({ nextSpaceId: 'sp_S', readerId: rA.readerId });
        const hydS1 = await ops.hydrateCandidateSnapshotFromScope({
          normalizedOrigin: origin,
          userId: 'u_sec_1',
          spaceId: 'sp_S',
        });
        rA.setTarget('sp_S', scopeS);
        const postRegRej = await ops.runV0ToV2CandidateReveal({
          reader: rA,
          candSnap: hydS1.candidate,
          policyProvider: () => 'allowed',
          onBeforeFlushSyncHook: () => {
            // Synchronous switch S -> T AFTER visible=true registration, BEFORE flushSync!
            rA.setTarget('sp_T', scopeT);
          },
          publishWithFlushSync: () => {},
        });
        const regAfterReject = JSON.parse(
          localStorage.getItem('agenthub.ro-cache-reader-reg.v2:' + rA.readerId) || 'null',
        );

        // Switch foreground to T and inject an UNCOMMITTED evict-op on foreign space S while Window B holds S reader lock frozen!
        const metaT = await ops.switchActiveSpaceTx({ nextSpaceId: 'sp_T' });
        const ownerSForEvict = ops.captureSourceOwner({
          meta: metaT,
          normalizedOrigin: origin,
          userId: 'u_sec_1',
          spaceId: 'sp_S',
          scopeHash: scopeS,
        });
        localStorage.setItem(
          'agenthub.ro-cache-evict-op.foreign_s_uncommitted_1',
          JSON.stringify({
            schemaVersion: 2,
            evictOpId: 'foreign_s_uncommitted_1',
            sourceOwner: ownerSForEvict,
            rootSessionId: 'ses_s_0002',
            reason: 'acl_revoke',
            revocationProofKind: 'concrete_error_no_token',
            revokedTokenDigest: null,
          }),
        );

        const hydT = await ops.hydrateCandidateSnapshotFromScope({
          normalizedOrigin: origin,
          userId: 'u_sec_1',
          spaceId: 'sp_T',
        });
        rA.setTarget('sp_T', scopeT);
        const detachedForeignWaitPromises = [];
        let tPublishedBeforeFrozenSResumed = false;
        const tReveal = await ops.runV0ToV2CandidateReveal({
          reader: rA,
          candSnap: hydT.candidate,
          policyProvider: () => 'allowed',
          detachedForeignWaitPromises,
          publishWithFlushSync: () => {
            tPublishedBeforeFrozenSResumed = true;
          },
        });
        await rA.dispose();
        const m = dbg.getMetrics();
        return {
          postRegRej,
          regVisibleAfterReject: regAfterReject?.visible ?? null,
          tReveal,
          tPublishedBeforeFrozenSResumed,
          detachedForeignWaitCount: detachedForeignWaitPromises.length,
          stalePublications: m.stalePublications,
          registrationsLeftVisibleAfterRejectedReveals: m.registrationsLeftVisibleAfterRejectedReveals,
        };
      })()`);

      assertCond(
        multiWindowV2Audit.postRegRej.revealed === false &&
          multiWindowV2Audit.regVisibleAfterReject === false &&
          multiWindowV2Audit.stalePublications === 0 &&
          multiWindowV2Audit.registrationsLeftVisibleAfterRejectedReveals === 0,
        'Post-registration S->T switch must skip flushSync (0 stale pubs) and atomically compensate visible=false',
      );
      assertCond(
        multiWindowV2Audit.tReveal.revealed === true && multiWindowV2Audit.tPublishedBeforeFrozenSResumed,
        'T reader must positively reveal T without blocking on frozen Window B reader in S',
      );

      // Now test Multi-Window Escalation Branch 7 Crash Recovery (Window B still holds live reader lock!)
      const branch7MultiWin = await winA.eval(`(async () => {
        const dbg = window.__AGENTHUB_RO_CACHE_DEBUG__;
        const ops = dbg.ops;
        dbg.resetMetrics();
        // Inject wholly unassignable corrupt evict-op
        localStorage.setItem('agenthub.ro-cache-evict-op.esc_mw_1', '{"wholly_corrupt":true}');
        const escRun = await ops.runScopedRecoveryCycle({
          candidateScopeHash: null,
          policyProvider: () => 'allowed',
          sameScopeWaitTimeoutMs: 60, // Window B hasn't acked yet -> remains in unsettledRetireOps!
        });
        const adminDeletesAfterFirst = dbg.getMetrics().adminDeletes;

        const db1 = await ops.openReadonlyCacheDb();
        const m1 = ops.normalizeCacheMeta(
          await new Promise((res) => {
            const req = db1.transaction(['keyrings'], 'readonly').objectStore('keyrings').get('__meta__');
            req.onsuccess = () => res(req.result);
          }),
        );
        db1.close();
        const unsetEntry = m1.unsettledRetireOps.find(
          (u) => u.retireOpId === 'retire-from-escalate:esc_mw_1',
        );

        // Simulate crash before raw evict-op removal by re-planting raw evict-op.<id>
        localStorage.setItem('agenthub.ro-cache-evict-op.esc_mw_1', '{"wholly_corrupt":true}');
        return {
          adminDeletesAfterFirst,
          hasEscalatedId: m1.escalatedEvictOpIds.includes('esc_mw_1'),
          typedUnsettledEntry: unsetEntry ?? null,
        };
      })()`);

      assertCond(
        branch7MultiWin.adminDeletesAfterFirst === 1 &&
          branch7MultiWin.hasEscalatedId &&
          branch7MultiWin.typedUnsettledEntry?.retireOpId === 'retire-from-escalate:esc_mw_1' &&
          branch7MultiWin.typedUnsettledEntry.participantReaderIds.includes(winBReaderId),
        'Branch 7 escalation must write full typed retire-from-escalate:<id> including live Window B readerId',
      );

      // Run two concurrent recovery helpers (Window A & Window C) while Window B acknowledges midway!
      const [helperA, helperC] = await Promise.all([
        winA.eval(`(async () => {
          const ops = window.__AGENTHUB_RO_CACHE_DEBUG__.ops;
          await ops.runScopedRecoveryCycle({ candidateScopeHash: null, policyProvider: () => 'allowed', sameScopeWaitTimeoutMs: 120 });
          return ops.runAcyclicRetireRecovery({ waitTimeoutMs: 2000 });
        })()`),
        winC.eval(`(async () => {
          const ops = window.__AGENTHUB_RO_CACHE_DEBUG__.ops;
          await ops.runScopedRecoveryCycle({ candidateScopeHash: null, policyProvider: () => 'allowed', sameScopeWaitTimeoutMs: 120 });
          return ops.runAcyclicRetireRecovery({ waitTimeoutMs: 2000 });
        })()`),
        (async () => {
          await sleep(80);
          await winB.eval(`(async () => {
            await window.__FROZEN_S_READER__.hideAndAckPendingOps();
            await window.__FROZEN_S_READER__.dispose();
          })()`);
        })(),
      ]);

      const postEscCheck = await winA.eval(`(async () => {
        const dbg = window.__AGENTHUB_RO_CACHE_DEBUG__;
        const ops = dbg.ops;
        const db = await ops.openReadonlyCacheDb();
        const m = ops.normalizeCacheMeta(
          await new Promise((res) => {
            const req = db.transaction(['keyrings'], 'readonly').objectStore('keyrings').get('__meta__');
            req.onsuccess = () => res(req.result);
          }),
        );
        db.close();
        return {
          adminDeletesTotal: dbg.getMetrics().adminDeletes,
          settledHasEscalate: m.settledRetireOpIds.some(
            (s) => s.retireOpId === 'retire-from-escalate:esc_mw_1',
          ),
          unsettledCount: m.unsettledRetireOps.length,
        };
      })()`);
      assertCond(
        postEscCheck.adminDeletesTotal === 1 &&
          postEscCheck.settledHasEscalate &&
          postEscCheck.unsettledCount === 0,
        'Concurrent helpers after Branch 7 crash must perform 0 second wipes and settle once Window B acks',
      );

      securityReport = {
        cryptoAndC3Audit,
        multiWindowV2Audit,
        branch7MultiWin: { ...branch7MultiWin, helperA, helperC, postEscCheck },
      };
    } finally {
      await browser.gracefulClose();
    }

    // 3) Real Lockless Multi-Window Chromium Audit (`delete Navigator.prototype.locks` on all documents!)
    const profileLockless = path.join(workDir, 'chrome_security_lockless');
    const locklessBrowser = await launchHeadlessChrome(profileLockless);
    try {
      const locklessInit = `
        try {
          delete Navigator.prototype.locks;
          Object.defineProperty(navigator, 'locks', { value: undefined, configurable: true });
        } catch {}
      `;
      const tab1 = await locklessBrowser.openWindow({
        initScript: locklessInit,
        url: `${server.origin}/`,
      });
      const tab2 = await locklessBrowser.openWindow({
        initScript: locklessInit,
        url: `${server.origin}/`,
      });
      await tab1.waitFor('Boolean(window.__AGENTHUB_RO_CACHE_DEBUG__)');
      await tab2.waitFor('Boolean(window.__AGENTHUB_RO_CACHE_DEBUG__)');

      const loginLockless = await apiLoginFromNode(server.origin, 'u1.sec@example.com');
      await tab1.setAuthCookies(loginLockless, server.origin);

      const writer1 = await tab1.eval('window.__AGENTHUB_RO_CACHE_DEBUG__.getWriterId()');
      const writer2 = await tab2.eval('window.__AGENTHUB_RO_CACHE_DEBUG__.getWriterId()');
      assertCond(writer1 !== writer2 && /^[0-9a-f]{32}$/.test(writer1), 'Distinct 128-bit writerIds per tab');

      const writerRotated = await tab1.eval(`(() => {
        window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }));
        return window.__AGENTHUB_RO_CACHE_DEBUG__.getWriterId();
      })()`);
      assertCond(writerRotated !== writer1, 'pageshow persisted=true must rotate writerId');

      // Step B 401 AUTH_REQUIRED -> Step C settlement against REAL FastAPI headers!
      // Revoke DB SessionToken right before Step B POST /api/auth/logout fires so /api/auth/logout returns 401 AUTH_REQUIRED while keeping the rejected cookie in Chrome's jar!
      const stepB401Tuple = await tab1.eval(`(async () => {
        const dbg = window.__AGENTHUB_RO_CACHE_DEBUG__;
        const ops = dbg.ops;
        dbg.resetMetrics();
        let observedStepBStatus = 0;
        const customFetcher = async (input, init) => {
          const u = typeof input === 'string' ? input : input.url;
          if (u.endsWith('/api/auth/logout')) {
            await fetch('/__bench_admin/revoke_user_sessions', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ user_id: 'u_sec_1' }),
            });
            const res401 = await fetch(input, init);
            observedStepBStatus = res401.status;
            return res401;
          }
          return fetch(input, init);
        };
        const settled = await ops.runCompensatingSignOutSettlement({
          fetcher: customFetcher,
        });
        const m = dbg.getMetrics();
        return {
          scenario: 'step_b_401_to_step_c',
          stepBStatus: observedStepBStatus,
          settlementOutcome: settled.outcome,
          settlementId: settled.settlementId,
          settledInboundCookieTag: settled.settledInboundCookieTag,
          extraProbes: m.locklessExtraProbes,
          logoutCalls: m.locklessLogoutCalls,
          slotWrites: m.locklessSlotWrites,
        };
      })()`);

      assertCond(
        stepB401Tuple.stepBStatus === 401 &&
          stepB401Tuple.settlementOutcome === 'settled_signed_out' &&
          stepB401Tuple.extraProbes === 2 &&
          stepB401Tuple.logoutCalls === 1,
        `Step B 401 must transition to Step C in 1 round: ${JSON.stringify(stepB401Tuple)}`,
      );

      // Cross-Document settlementId reconciliation in Tab 2:
      // 1. Stale in-flight response (dispatchSettlementId = null != cur.settlementId) -> triggers 1 fresh bare probe!
      // 2. Subsequent steady-state response under cur.settlementId with same rejected cookie tag -> 0 probes / 0 slot writes / 0 logout!
      const crossDocTuple = await tab2.eval(`(async () => {
        const dbg = window.__AGENTHUB_RO_CACHE_DEBUG__;
        const ops = dbg.ops;
        dbg.resetMetrics();
        const cur = dbg.getSharedSignedOutSettlement();
        const staleRes = await ops.reconcileCrossDocumentSignedOutObservation({
          dispatchSettlementId: null,
          provenance: {
            status: 401,
            credentialSelected: 'cookie',
            authenticatedActorMode: 'unauthenticated',
            inboundCookieTag: cur.settledInboundCookieTag,
            headersValid: true,
            dispatchSettlementId: null,
          },
        });
        const afterStale = dbg.getMetrics();

        dbg.resetMetrics();
        const steadyRes = await ops.reconcileCrossDocumentSignedOutObservation({
          dispatchSettlementId: cur.settlementId,
          provenance: {
            status: 401,
            credentialSelected: 'cookie',
            authenticatedActorMode: 'unauthenticated',
            inboundCookieTag: cur.settledInboundCookieTag,
            headersValid: true,
            dispatchSettlementId: cur.settlementId,
          },
        });
        const afterSteady = dbg.getMetrics();
        return {
          staleAction: staleRes.action,
          staleExtraProbes: afterStale.locklessExtraProbes,
          steadyAction: steadyRes.action,
          steadyExtraProbes: afterSteady.locklessExtraProbes,
          steadySlotWrites: afterSteady.locklessSlotWrites,
          steadyLogoutCalls: afterSteady.locklessLogoutCalls,
        };
      })()`);

      assertCond(
        crossDocTuple.staleExtraProbes === 1 &&
          crossDocTuple.steadyAction === 'silent_steady_state' &&
          crossDocTuple.steadyExtraProbes === 0 &&
          crossDocTuple.steadySlotWrites === 0 &&
          crossDocTuple.steadyLogoutCalls === 0,
        `Cross-document settlementId check failed: ${JSON.stringify(crossDocTuple)}`,
      );

      // Reload Tab 2 with surviving sign-out witness & rejected cookie still in jar -> 3 consecutive 401 polls must stay 0/0/0!
      await tab2.reload();
      await tab2.waitFor('Boolean(window.__AGENTHUB_RO_CACHE_DEBUG__)');
      const reloadSteadyTuple = await tab2.eval(`(async () => {
        const dbg = window.__AGENTHUB_RO_CACHE_DEBUG__;
        const ops = dbg.ops;
        dbg.resetMetrics();
        const cur = dbg.getSharedSignedOutSettlement();
        for (let i = 0; i < 3; i += 1) {
          const r = await fetch('/api/auth/me', { credentials: 'include', cache: 'no-store' });
          await r.text();
          await ops.reconcileCrossDocumentSignedOutObservation({
            dispatchSettlementId: cur.settlementId,
            provenance: {
              status: r.status,
              credentialSelected: r.headers.get('X-AgentHub-Credential-Selected') || 'unknown',
              authenticatedActorMode: r.headers.get('X-AgentHub-Authenticated-Actor-Mode') || 'unknown',
              inboundCookieTag: r.headers.get('X-AgentHub-Inbound-Cookie-Tag') || 'unknown',
              headersValid: true,
              dispatchSettlementId: cur.settlementId,
            },
          });
        }
        const m = dbg.getMetrics();
        return {
          scenario: 'reload_surviving_witness_3_polls',
          stepBStatus: null,
          settlementOutcome: 'silent_steady_state',
          extraProbes: m.locklessExtraProbes,
          logoutCalls: m.locklessLogoutCalls,
          slotWrites: m.locklessSlotWrites,
        };
      })()`);

      assertCond(
        reloadSteadyTuple.extraProbes === 0 &&
          reloadSteadyTuple.logoutCalls === 0 &&
          reloadSteadyTuple.slotWrites === 0,
        `Reload with surviving witness must have 0/0/0 overhead: ${JSON.stringify(reloadSteadyTuple)}`,
      );

      securityReport.locklessMultiWindow = {
        writerIdsDistinct: true,
        bfcacheRotated: true,
        archivedFiveTuples: [stepB401Tuple, reloadSteadyTuple],
        crossDocTuple,
      };
    } finally {
      await locklessBrowser.gracefulClose();
    }

    return {
      schema: 'agenthub.phase3.security_audit.v1',
      capturedAtUtc: new Date().toISOString(),
      passed: true,
      ...securityReport,
    };
  } finally {
    await server.stop();
  }
}

// ============================================================================
// Mode 2: G3-3 Revocation, Privacy Deletion & Rollover (`--mode revocation-and-rollover`)
// ============================================================================

async function runRevocationAndRolloverMode(workDir) {
  const server = await startAgentHubServer({
    workDir,
    dbFileName: 'revocation.db',
    seedKind: 'revocation',
  });

  try {
    const ownerAuth = await apiLoginFromNode(server.origin, 'owner.g33@example.com');
    const viewerAuth = await apiLoginFromNode(server.origin, 'viewer.g33@example.com');
    const ownerHeaders = {
      'Content-Type': 'application/json',
      Cookie: `agenthub_session=${ownerAuth.cookieVal}`,
      'X-CSRF-Token': ownerAuth.body.csrf_token,
      'X-AgentHub-Space': 'sp_p3_rev',
    };

    // 1. Provision viewer grants via exact frozen routes (version = 1)
    for (const [wid, mutId] of [
      ['wrk-p3-alpha', 'mut-p3-g33-alpha-v1'],
      ['wrk-p3-beta', 'mut-p3-g33-beta-v1'],
    ]) {
      const gr = await fetch(`${server.origin}/api/resource-access/v1/workers/${wid}/grants`, {
        method: 'POST',
        headers: ownerHeaders,
        body: JSON.stringify({
          mutation_id: mutId,
          expected_version: 0,
          user_id: 'u_p3_viewer',
          state: 'active',
          capabilities: ['session.read', 'worker.read'],
        }),
      });
      const grJson = await gr.json();
      assertCond(gr.status === 200 && grJson.version === 1, `Expected grant v1 200 on ${wid}`);
    }

    const named18 = [
      'ses_alpha_act_01',
      'ses_alpha_act_02',
      'ses_alpha_act_03',
      'ses_alpha_arc_01',
      'ses_alpha_arc_02',
      'ses_beta_p01',
      'ses_beta_c01',
      'ses_beta_c02',
      ...Array.from({ length: 7 }, (_, i) => `ses_beta_act_${String(i + 1).padStart(2, '0')}`),
      ...Array.from({ length: 3 }, (_, i) => `ses_beta_arc_${String(i + 1).padStart(2, '0')}`),
    ];

    // Helper to warm an identity's Chrome profile with limit=50 & all 18 sealed timelines
    async function warmIdentityProfile(role, auth, profileDir) {
      const browser = await launchHeadlessChrome(profileDir);
      try {
        const initLimit50 = `
          window.__AGENTHUB_INBOX_SYNC_PAGE_LIMIT__ = 50;
          if (!localStorage.getItem('agenthub.appMode')) {
            localStorage.setItem('agenthub.appMode', 'session');
          }
          if (!sessionStorage.getItem('agenthub.active-space.v1')) {
            sessionStorage.setItem('agenthub.active-space.v1', 'sp_p3_rev');
          }
        `;
        const win = await browser.openWindow({ initScript: initLimit50 });
        await win.setAuthCookies(auth, server.origin);
        await win.navigate(`${server.origin}/`);
        await win.waitFor(
          `Boolean(document.querySelector("aside.session-list [data-session-id='ses_beta_act_01']"))`,
        );

        // Ensure both active & archived checkpoints + all 18 named timelines are sealed in IDB!
        const warmSummary = await win.eval(`(async () => {
          const ops = window.__AGENTHUB_RO_CACHE_DEBUG__.ops;
          const origin = window.location.origin;
          const userId = ${JSON.stringify(role === 'viewer' ? 'u_p3_viewer' : 'u_p3_owner')};
          const spaceId = 'sp_p3_rev';
          const named18 = ${JSON.stringify(named18)};

          // Wait for App's initial cold active seed to settle first
          for (let attempt = 0; attempt < 100; attempt += 1) {
            const h = await ops.hydrateCandidateSnapshotFromScope({ normalizedOrigin: origin, userId, spaceId });
            if (h.candidate?.activeCheckpoint?.items?.length === 90) break;
            await new Promise((r) => setTimeout(r, 50));
          }

          const settingsRes = await fetch('/api/settings', {
            credentials: 'include',
            headers: { 'X-AgentHub-Space': spaceId },
          }).then((r) => r.json());
          const contToken = settingsRes.options?.cache_continuity_token || '';

          const getOwner = async () => {
            const db = await ops.openReadonlyCacheDb();
            const kr = await new Promise((res) => {
              const req = db.transaction(['keyrings'], 'readonly').objectStore('keyrings').get('__keyring__');
              req.onsuccess = () => res(req.result);
            });
            const meta = ops.normalizeCacheMeta(
              await new Promise((res) => {
                const req = db.transaction(['keyrings'], 'readonly').objectStore('keyrings').get('__meta__');
                req.onsuccess = () => res(req.result);
              }),
            );
            db.close();
            const scopeHash = await ops.deriveScopeHash(
              kr.hmacKey,
              ops.buildCanonicalScope(origin, userId, spaceId),
            );
            return ops.captureSourceOwner({
              meta,
              normalizedOrigin: origin,
              userId,
              spaceId,
              scopeHash,
            });
          };

          // Drain archived view with limit=50 & seal archived checkpoint
          let arcCur = '';
          let arcPages = 0;
          let arcItems = [];
          let arcLast = null;
          while (true) {
            arcPages += 1;
            const p = await fetch(
              '/api/sync/inbox?archived=true&cursor=' + encodeURIComponent(arcCur) + '&updated_after=&session_after=&known_acl_token=&limit=50',
              { credentials: 'include', headers: { 'X-AgentHub-Space': spaceId } },
            ).then((r) => r.json());
            arcLast = p;
            arcItems.push(...p.items);
            if (!p.has_more) break;
            arcCur = p.cursor;
          }
          await ops.persistInboxCheckpointInScope({
            sourceOwner: await getOwner(),
            archivedView: true,
            paginationComplete: true,
            inboxCursor: arcLast.cursor,
            aclToken: arcLast.acl_token,
            continuityToken: contToken,
            rawSessions: arcItems,
            expandedRegrantPage: arcLast,
            allowRawServerFastMode: true,
          });

          // Seal all 18 named timelines via /api/sync/session/<sid>?after_seq=0&limit=200
          for (const sid of named18) {
            const syncPayload = await fetch(
              '/api/sync/session/' + encodeURIComponent(sid) + '?after_seq=0&limit=200',
              { credentials: 'include', headers: { 'X-AgentHub-Space': spaceId } },
            ).then((r) => r.json());
            await ops.persistTimelineInScope({
              sourceOwner: await getOwner(),
              sessionId: sid,
              parentSessionId: syncPayload.session.parent_session_id ?? null,
              rawItems: syncPayload.items,
              isSingleFullSessionSync: true,
              hasMore: Boolean(syncPayload.has_more),
              timelineDigest: syncPayload.timeline_digest,
              nextAfterSeq: syncPayload.next_after_seq,
              nextAfterCursor: syncPayload.next_after_cursor ?? '',
            });
          }

          const checkHyd = await ops.hydrateCandidateSnapshotFromScope({
            normalizedOrigin: origin,
            userId,
            spaceId,
          });
          return {
            activeCount: checkHyd.candidate.activeCheckpoint.items.length,
            archivedCount: checkHyd.candidate.archivedCheckpoint.items.length,
            sealedTimelinesCount: Object.keys(checkHyd.candidate.timelinesBySessionId).length,
            initialAclToken: checkHyd.candidate.activeCheckpoint.aclToken,
          };
        })()`);

        assertCond(
          warmSummary.activeCount === 90 &&
            warmSummary.archivedCount === 45 &&
            warmSummary.sealedTimelinesCount === 18,
          `Initial warm seed mismatch for ${role}: ${JSON.stringify(warmSummary)}`,
        );
        return warmSummary;
      } finally {
        await browser.gracefulClose();
      }
    }

    const viewerProfileDir = path.join(workDir, 'profile_g33_viewer');
    const ownerProfileDir = path.join(workDir, 'profile_g33_owner');
    const viewerInit = await warmIdentityProfile('viewer', viewerAuth, viewerProfileDir);
    const ownerInit = await warmIdentityProfile('owner', ownerAuth, ownerProfileDir);

    // 2. Grant version sequence: v2 (revoked) -> v3 (re-granted, restores initial ACL proof!) -> v4 (revoked) + privacy delete ses_beta_p01!
    const rV2 = await fetch(`${server.origin}/api/resource-access/v1/workers/wrk-p3-alpha/grants`, {
      method: 'POST',
      headers: ownerHeaders,
      body: JSON.stringify({
        mutation_id: 'mut-p3-g33-alpha-v2',
        expected_version: 1,
        user_id: 'u_p3_viewer',
        state: 'revoked',
        capabilities: ['session.read', 'worker.read'],
      }),
    });
    assertCond(rV2.status === 200 && (await rV2.json()).version === 2, 'Expected alpha v2');

    const rV3 = await fetch(`${server.origin}/api/resource-access/v1/workers/wrk-p3-alpha/grants`, {
      method: 'POST',
      headers: ownerHeaders,
      body: JSON.stringify({
        mutation_id: 'mut-p3-g33-alpha-v3',
        expected_version: 2,
        user_id: 'u_p3_viewer',
        state: 'active',
        capabilities: ['session.read', 'worker.read'],
      }),
    });
    assertCond(rV3.status === 200 && (await rV3.json()).version === 3, 'Expected alpha v3');

    const vRegrantCheck = await fetch(`${server.origin}/api/sync/inbox?limit=50`, {
      headers: {
        Cookie: `agenthub_session=${viewerAuth.cookieVal}`,
        'X-AgentHub-Space': 'sp_p3_rev',
      },
    }).then((r) => r.json());
    assertCond(
      vRegrantCheck.acl_token === viewerInit.initialAclToken,
      'Re-grant v3 must restore initial viewer acl_token',
    );

    const rV4 = await fetch(`${server.origin}/api/resource-access/v1/workers/wrk-p3-alpha/grants`, {
      method: 'POST',
      headers: ownerHeaders,
      body: JSON.stringify({
        mutation_id: 'mut-p3-g33-alpha-v4',
        expected_version: 3,
        user_id: 'u_p3_viewer',
        state: 'revoked',
        capabilities: ['session.read', 'worker.read'],
      }),
    });
    assertCond(rV4.status === 200 && (await rV4.json()).version === 4, 'Expected alpha v4');

    const betaP01 = await fetch(`${server.origin}/api/sync/session/ses_beta_p01`, {
      headers: ownerHeaders,
    }).then((r) => r.json());
    const delResp = await fetch(`${server.origin}/api/privacy/v1/sessions/ses_beta_p01/delete`, {
      method: 'POST',
      headers: ownerHeaders,
      body: JSON.stringify({
        mutation_id: 'mut-p3-g33-del-beta-p01',
        expected_updated_at: betaP01.session.updated_at,
      }),
    });
    assertCond(delResp.status === 200, `Expected 200 on privacy delete ses_beta_p01`);

    // 3. Reopen viewer (57 IDs: 32/25, 2 pages/view, 10/10 survivors) & owner (127 IDs: 82/45, 3 pages/view, 15/15 survivors)!
    async function verifyPostMutationIdentity(role, profileDir) {
      const browser = await launchHeadlessChrome(profileDir);
      try {
        const win = await browser.openWindow({
          initScript: `
            window.__AGENTHUB_INBOX_SYNC_PAGE_LIMIT__ = 50;
            sessionStorage.setItem('agenthub.active-space.v1', 'sp_p3_rev');
          `,
        });
        await win.navigate(`${server.origin}/`);
        await win.waitFor(
          `Boolean(document.querySelector("section.message-block[aria-label='Transcript']")?.textContent?.includes('SENTINEL_TL_ses_beta_act_01_SEQ_5'))`,
        );

        const netLog = win.getNetworkLog();
        const timelineCalls = netLog.filter((r) => /\/api\/sessions\/[^/]+\/timeline/.test(r.url)).length;
        const fullSessionsCalls = netLog.filter((r) => {
          try {
            return new URL(r.url).pathname === '/api/sessions';
          } catch {
            return false;
          }
        }).length;

        const metricsAndIdb = await win.eval(`(async () => {
          const dbg = window.__AGENTHUB_RO_CACHE_DEBUG__;
          const ops = dbg.ops;
          const m = dbg.getMetrics();
          const userId = ${JSON.stringify(role === 'viewer' ? 'u_p3_viewer' : 'u_p3_owner')};
          const hyd = await ops.hydrateCandidateSnapshotFromScope({
            normalizedOrigin: window.location.origin,
            userId,
            spaceId: 'sp_p3_rev',
          });
          return {
            metrics: m,
            activeCount: hyd.candidate.activeCheckpoint.items.length,
            archivedCount: hyd.candidate.archivedCheckpoint.items.length,
            survivingTimelineIds: Object.keys(hyd.candidate.timelinesBySessionId).sort(),
          };
        })()`);

        // Cutpoint 4: Offline reopen check (block /api/* via Fetch/Network or offline window)
        const offlineWin = await browser.openWindow({
          initScript: `
            window.fetch = async () => { throw new Error('OFFLINE_CUTPOINT_4'); };
          `,
          url: `${server.origin}/`,
        });
        await offlineWin.waitFor('Boolean(window.__AGENTHUB_RO_CACHE_DEBUG__)');
        const cutpoint4OfflineIds = await offlineWin.eval(`(async () => {
          const ops = window.__AGENTHUB_RO_CACHE_DEBUG__.ops;
          const userId = ${JSON.stringify(role === 'viewer' ? 'u_p3_viewer' : 'u_p3_owner')};
          const hyd = await ops.hydrateCandidateSnapshotFromScope({
            normalizedOrigin: window.location.origin,
            userId,
            spaceId: 'sp_p3_rev',
          });
          return Object.keys(hyd.candidate?.timelinesBySessionId ?? {}).sort();
        })()`);

        return {
          role,
          timelineCalls,
          fullSessionsCalls,
          ...metricsAndIdb,
          cutpoint4OfflineIds,
        };
      } finally {
        await browser.gracefulClose();
      }
    }

    const viewerPost = await verifyPostMutationIdentity('viewer', viewerProfileDir);
    const ownerPost = await verifyPostMutationIdentity('owner', ownerProfileDir);

    assertCond(
      viewerPost.activeCount === 32 &&
        viewerPost.archivedCount === 25 &&
        viewerPost.metrics.dualViewScanRequests === 4 &&
        viewerPost.metrics.limit1ProbeRequests === 1 &&
        viewerPost.metrics.perSessionValidationRequests === 10 &&
        viewerPost.metrics.preRefillSurvivorHits === 10 &&
        viewerPost.metrics.freshContentWrites === 0 &&
        viewerPost.timelineCalls === 0 &&
        viewerPost.fullSessionsCalls === 0 &&
        viewerPost.survivingTimelineIds.length === 10 &&
        viewerPost.cutpoint4OfflineIds.length === 10 &&
        !viewerPost.survivingTimelineIds.includes('ses_alpha_act_01') &&
        !viewerPost.survivingTimelineIds.includes('ses_beta_p01') &&
        !viewerPost.survivingTimelineIds.includes('ses_beta_c01') &&
        !viewerPost.survivingTimelineIds.includes('ses_beta_c02'),
      `Viewer G3-3 verification failed: ${JSON.stringify(viewerPost)}`,
    );

    assertCond(
      ownerPost.activeCount === 82 &&
        ownerPost.archivedCount === 45 &&
        ownerPost.metrics.dualViewScanRequests === 6 &&
        ownerPost.metrics.limit1ProbeRequests === 1 &&
        ownerPost.metrics.perSessionValidationRequests === 15 &&
        ownerPost.metrics.preRefillSurvivorHits === 15 &&
        ownerPost.metrics.freshContentWrites === 0 &&
        ownerPost.timelineCalls === 0 &&
        ownerPost.fullSessionsCalls === 0 &&
        ownerPost.survivingTimelineIds.length === 15 &&
        ownerPost.cutpoint4OfflineIds.length === 15 &&
        ownerPost.survivingTimelineIds.includes('ses_alpha_act_01') &&
        !ownerPost.survivingTimelineIds.includes('ses_beta_p01') &&
        !ownerPost.survivingTimelineIds.includes('ses_beta_c01') &&
        !ownerPost.survivingTimelineIds.includes('ses_beta_c02'),
      `Owner G3-3 verification failed: ${JSON.stringify(ownerPost)}`,
    );

    // 4. Pinned-timestamp 205/201 dual-tail-page warm drain + continuity-token DB restore rotation!
    const profile205Dir = path.join(workDir, 'profile_205');
    let drain205Report;
    {
      const b205 = await launchHeadlessChrome(profile205Dir);
      try {
        const w = await b205.openWindow({
          initScript: `
            if (!localStorage.getItem('agenthub.appMode')) localStorage.setItem('agenthub.appMode', 'session');
            sessionStorage.setItem('agenthub.active-space.v1', 'sp_p3_205');
          `,
        });
        await w.setAuthCookies(ownerAuth, server.origin);
        await w.navigate(`${server.origin}/`);
        await w.waitFor(`Boolean(document.querySelector("aside.session-list [data-session-id='s001']"))`);
        // Wait until cold seed seals all 205 active sessions & s001 timeline
        await w.waitFor(`(async () => {
          const h = await window.__AGENTHUB_RO_CACHE_DEBUG__.ops.hydrateCandidateSnapshotFromScope({
            normalizedOrigin: window.location.origin,
            userId: 'u_p3_owner',
            spaceId: 'sp_p3_205',
          });
          return h.candidate?.activeCheckpoint?.items?.length === 205 && Boolean(h.candidate?.timelinesBySessionId?.s001);
        })()`);
      } finally {
        await b205.gracefulClose();
      }

      // Apply the 201 server mutations (s002 archived @ 01:00:00Z, [s001, s003..s201] @ 02:00:01Z..02:03:20Z)
      await fetch(`${server.origin}/__bench_admin/apply_205_mutations`, { method: 'POST' });

      const b205Warm = await launchHeadlessChrome(profile205Dir);
      try {
        const wWarm = await b205Warm.openWindow({
          initScript: `sessionStorage.setItem('agenthub.active-space.v1', 'sp_p3_205');`,
          url: `${server.origin}/`,
        });
        await wWarm.waitFor(
          `Boolean(document.querySelector("section.message-block[aria-label='Transcript']")?.textContent?.includes('SENTINEL_S001_SEQ_3'))`,
        );
        const pubSnap = await wWarm.eval(`(() => {
          const snap = window.__AGENTHUB_RO_CACHE_DEBUG__.ops.globalProtectedCacheStore.getSnapshot();
          return {
            count: snap.sessions.length,
            selectedSessionId: snap.selectedSessionId,
            hasS002: snap.sessions.some((s) => s.session_id === 's002'),
            firstId: snap.sessions[0]?.session_id ?? null,
            lastId: snap.sessions[snap.sessions.length - 1]?.session_id ?? null,
          };
        })()`);
        const sessionsCalls = wWarm
          .getNetworkLog()
          .filter((r) => new URL(r.url).pathname === '/api/sessions').length;
        drain205Report = { ...pubSnap, sessionsFullListCalls: sessionsCalls };
      } finally {
        await b205Warm.gracefulClose();
      }
    }

    assertCond(
      drain205Report.count === 204 &&
        drain205Report.selectedSessionId === 's001' &&
        !drain205Report.hasS002 &&
        drain205Report.firstId === 's001' &&
        drain205Report.lastId === 's205' &&
        drain205Report.sessionsFullListCalls === 0,
      `205/201 warm drain failed: ${JSON.stringify(drain205Report)}`,
    );

    // Rotate restore_id -> continuityToken changes -> triggers 1 full cold rebuild (0 survivor renewals!)
    await fetch(`${server.origin}/__bench_admin/rotate_restore_id`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ restore_id: '9'.repeat(32) }),
    });
    let continuityRotationReport;
    {
      const bCont = await launchHeadlessChrome(profile205Dir);
      try {
        const wCont = await bCont.openWindow({
          initScript: `sessionStorage.setItem('agenthub.active-space.v1', 'sp_p3_205');`,
          url: `${server.origin}/`,
        });
        await wCont.waitFor(`Boolean(document.querySelector("aside.session-list [data-session-id='s001']"))`);
        const m = await wCont.eval(`window.__AGENTHUB_RO_CACHE_DEBUG__.getMetrics()`);
        const fullSessionsCalls = wCont
          .getNetworkLog()
          .filter((r) => new URL(r.url).pathname === '/api/sessions').length;
        continuityRotationReport = {
          fullSessionsCalls,
          positiveReveals: m.positiveReveals,
          dualViewScanRequests: m.dualViewScanRequests,
          limit1ProbeRequests: m.limit1ProbeRequests,
          perSessionValidationRequests: m.perSessionValidationRequests,
          timelineBackfillRequests: m.timelineBackfillRequests,
          preRefillSurvivorHits: m.preRefillSurvivorHits,
          freshContentWrites: m.freshContentWrites,
        };
      } finally {
        await bCont.gracefulClose();
      }
    }
    assertCond(
      continuityRotationReport.fullSessionsCalls === 1 &&
        continuityRotationReport.preRefillSurvivorHits === 0 &&
        continuityRotationReport.positiveReveals === 0,
      `Continuity-token rotation must trigger 1 cold rebuild with 0 renewals: ${JSON.stringify(continuityRotationReport)}`,
    );

    return {
      schema: 'agenthub.phase3.revocation_and_rollover.v1',
      capturedAtUtc: new Date().toISOString(),
      passed: true,
      viewerPost,
      ownerPost,
      drain205Report,
      continuityRotationReport,
    };
  } finally {
    await server.stop();
  }
}

// ============================================================================
// Mode 3: G3-4 Benchmark (`--mode benchmark --runs 10`)
// ============================================================================

function buildBenchInstrumentationScript({ setDefaultSessionMode = true } = {}) {
  return `
    (() => {
      ${
        setDefaultSessionMode
          ? `if (!localStorage.getItem('agenthub.appMode')) { localStorage.setItem('agenthub.appMode', 'session'); }`
          : ''
      }
      const secondaryRequired = new Set(${JSON.stringify(SECONDARY_ENDPOINTS)});
      const secondaryDone = new Set();
      const state = {
        t0MeDoneMs: null,
        t1InteractiveRafMs: null,
        hydrationAfterMeMs: null,
        sessionsFullListBeforeSecondaryDone: 0,
        allSecondaryDone: false,
        firstWarmInboxDecodedUtf8Bytes: null,
        done: false,
        requests: [],
      };
      window.__P3_BENCH__ = state;

      const checkDone = () => {
        if (state.t1InteractiveRafMs !== null && state.allSecondaryDone) {
          state.done = true;
        }
      };

      const startRafObserver = () => {
        const step = () => {
          const hasRow = Boolean(
            document.querySelector("aside.session-list [data-session-id='ses_p3_4000']"),
          );
          const transcriptEl = document.querySelector("section.message-block[aria-label='Transcript']");
          const hasMarker = Boolean(
            transcriptEl &&
              transcriptEl.textContent &&
              transcriptEl.textContent.includes('SEQ_120_LATEST_CONFIRMED_MARKER'),
          );
          if (hasRow && hasMarker && state.t0MeDoneMs !== null && state.t1InteractiveRafMs === null) {
            state.t1InteractiveRafMs = performance.now();
            state.hydrationAfterMeMs = state.t1InteractiveRafMs - state.t0MeDoneMs;
            checkDone();
            return;
          }
          requestAnimationFrame(step);
        };
        requestAnimationFrame(step);
      };

      const origFetch = window.fetch.bind(window);
      const utf8Enc = new TextEncoder();

      window.fetch = async (input, init) => {
        const rawUrl = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
        const parsed = new URL(rawUrl, window.location.origin);
        const pathname = parsed.pathname;
        const method = (init?.method || 'GET').toUpperCase();

        if (pathname === '/api/sessions' && method === 'GET' && !state.allSecondaryDone) {
          state.sessionsFullListBeforeSecondaryDone += 1;
        }

        const reqStartMs = performance.now();
        const response = await origFetch(input, init);
        const reqHeaderMs = performance.now();

        if (pathname === '/api/auth/me' && response.status === 200 && state.t0MeDoneMs === null) {
          const clone = response.clone();
          clone.text().then(() => {
            if (state.t0MeDoneMs === null) {
              state.t0MeDoneMs = performance.now();
              startRafObserver();
            }
          }).catch(() => {});
        } else if (pathname === '/api/sync/inbox' && response.status === 200 && state.firstWarmInboxDecodedUtf8Bytes === null) {
          const clone = response.clone();
          clone.text().then((txt) => {
            if (state.firstWarmInboxDecodedUtf8Bytes === null) {
              state.firstWarmInboxDecodedUtf8Bytes = utf8Enc.encode(txt).byteLength;
              state.firstWarmInboxDoneMs = performance.now();
            }
          }).catch(() => {});
        }

        if (secondaryRequired.has(pathname) && response.ok) {
          const clone = response.clone();
          clone.text().then(() => {
            secondaryDone.add(pathname);
            if (secondaryDone.size >= secondaryRequired.size && !state.allSecondaryDone) {
              state.allSecondaryDone = true;
              checkDone();
            }
          }).catch(() => {});
        }

        state.requests.push({
          method,
          pathname,
          search: parsed.search,
          status: response.status,
          startMs: Math.round(reqStartMs * 100) / 100,
          headerMs: Math.round(reqHeaderMs * 100) / 100,
        });
        return response;
      };
    })();
  `;
}

async function runBenchmarkMode(workDir, runs) {
  const server = await startAgentHubServer({
    workDir,
    dbFileName: 'benchmark.db',
    seedKind: 'benchmark',
  });

  let browserVersion = 'Chrome';
  try {
    const ownerAuth = await apiLoginFromNode(server.origin, 'owner.bench@example.com');

    // 1. Run N independent cold_network Chrome profiles
    const coldRuns = [];
    for (let i = 0; i < runs; i += 1) {
      const coldDir = path.join(workDir, `cold_profile_${i}`);
      const browser = await launchHeadlessChrome(coldDir);
      browserVersion = browser.browserVersion;
      try {
        const win = await browser.openWindow({
          initScript: buildBenchInstrumentationScript({ setDefaultSessionMode: true }),
        });
        await win.setAuthCookies(ownerAuth, server.origin);
        await win.navigate(`${server.origin}/`);
        const bench = await win.waitFor('window.__P3_BENCH__?.done ? window.__P3_BENCH__ : null', 30_000, 25);
        coldRuns.push({
          runIndex: i,
          t0MeDoneMs: round2(bench.t0MeDoneMs),
          t1InteractiveRafMs: round2(bench.t1InteractiveRafMs),
          coldHydrationAfterMeMs: round2(bench.hydrationAfterMeMs),
          sessionsFullListRequestCount: bench.sessionsFullListBeforeSecondaryDone,
        });
      } finally {
        await browser.gracefulClose();
        safeRmDir(coldDir);
      }
    }

    // 2. Build warm_seed_base profile containing 4,000 cached summaries + 120-item sealed ses_p3_4000 timeline!
    const warmSeedBaseDir = path.join(workDir, 'warm_seed_base');
    {
      const seedBrowser = await launchHeadlessChrome(warmSeedBaseDir);
      try {
        const win = await seedBrowser.openWindow({
          initScript: `if (!localStorage.getItem('agenthub.appMode')) localStorage.setItem('agenthub.appMode', 'session');`,
        });
        await win.setAuthCookies(ownerAuth, server.origin);
        await win.navigate(`${server.origin}/`);
        await win.waitFor(`(async () => {
          if (!window.__AGENTHUB_RO_CACHE_DEBUG__) return false;
          const h = await window.__AGENTHUB_RO_CACHE_DEBUG__.ops.hydrateCandidateSnapshotFromScope({
            normalizedOrigin: window.location.origin,
            userId: 'u_p3_bench_owner',
            spaceId: 'sp_p3_bench',
          });
          const cpLen = h.candidate?.activeCheckpoint?.items?.length ?? 0;
          const tl = h.candidate?.timelinesBySessionId?.ses_p3_4000;
          return cpLen === 4000 && Boolean(tl && tl.sealedComplete && tl.items.length === 120);
        })()`, 45_000, 100);
      } finally {
        await seedBrowser.gracefulClose();
      }
    }

    // Clone 10 independent warm_cache profiles up front from the flushed warm_seed_base
    const warmProfileDirs = [];
    for (let i = 0; i < runs; i += 1) {
      const dst = path.join(workDir, `warm_profile_${i}`);
      cloneChromeProfileDir(warmSeedBaseDir, dst);
      warmProfileDirs.push(dst);
    }

    // 3. Run N independent cloned warm_cache Chrome profiles
    const warmRuns = [];
    for (let i = 0; i < runs; i += 1) {
      const browser = await launchHeadlessChrome(warmProfileDirs[i]);
      try {
        const win = await browser.openWindow({
          initScript: buildBenchInstrumentationScript({ setDefaultSessionMode: false }),
        });
        await win.navigate(`${server.origin}/`);
        const bench = await win.waitFor('window.__P3_BENCH__?.done ? window.__P3_BENCH__ : null', 25_000, 20);
        const cacheMetrics = await win.eval('window.__AGENTHUB_RO_CACHE_DEBUG__.getMetrics()');
        const netLog = win.getNetworkLog();
        const firstInboxNet = netLog.find((r) => {
          try {
            return new URL(r.url).pathname === '/api/sync/inbox';
          } catch {
            return false;
          }
        });

        warmRuns.push({
          runIndex: i,
          t0MeDoneMs: round2(bench.t0MeDoneMs),
          t1InteractiveRafMs: round2(bench.t1InteractiveRafMs),
          warmHydrationAfterMeMs: round2(bench.hydrationAfterMeMs),
          firstWarmInboxDoneMs: bench.firstWarmInboxDoneMs ? round2(bench.firstWarmInboxDoneMs) : null,
          sessionsFullListRequestCount: bench.sessionsFullListBeforeSecondaryDone,
          firstWarmInboxDecodedUtf8Bytes: bench.firstWarmInboxDecodedUtf8Bytes,
          firstWarmInboxEncodedBytes: firstInboxNet?.encodedDataLength ?? 0,
          businessHits: cacheMetrics.businessHits,
          actualBusinessDecrypts: cacheMetrics.actualBusinessDecrypts,
        });
      } finally {
        await browser.gracefulClose();
        safeRmDir(warmProfileDirs[i]);
      }
    }

    // 4. Populated-Disable Restart & Pending-Wipe + Policy-Enabled Restart Zeroing Verification!
    // Note: Web cache scopes & origin bindings include port, so we stop the normal server or run pending-wipe first on same server,
    // then restart on the SAME port (or test populated-disable via local admin disable AND remote AGENTHUB_READONLY_LOCAL_CACHE_DISABLED)!
    // Wait: let's run pending-wipe restart on `server.origin` FIRST, then test populated-disable restart by cloning `warm_seed_base` and starting a server with `AGENTHUB_READONLY_LOCAL_CACHE_DISABLED=true`!
    // Even better: does `remote_policy_disable` check `webPolicyBinding.normalizedOrigin`? YES (`matchesWebPolicyBinding` checks `boundNormalizedOrigin === webPolicyBinding.normalizedOrigin`)!
    // So restarting the server on the EXACT SAME PORT (after stopping `server`) with `AGENTHUB_READONLY_LOCAL_CACHE_DISABLED=true` preserves the exact `http://127.0.0.1:<port>` origin of `warm_seed_base`!

    // 4a. Pending-wipe + policy-enabled restart on `server.origin`
    const pendingWipeDir = path.join(workDir, 'pending_wipe_profile');
    cloneChromeProfileDir(warmSeedBaseDir, pendingWipeDir);
    let pendingWipeCheck;
    {
      const bWipe = await launchHeadlessChrome(pendingWipeDir);
      try {
        const w = await bWipe.openWindow({
          initScript: `
            if (!sessionStorage.getItem('__injected_pending_wipe__')) {
              sessionStorage.setItem('__injected_pending_wipe__', '1');
              localStorage.setItem(
                'agenthub.ro-cache-retire-op.bench_pending_wipe_1',
                JSON.stringify({
                  retireOpId: 'bench_pending_wipe_1',
                  cause: { kind: 'local_admin_disable' },
                  phase: 'prepared',
                  targetMaxGen: 99,
                  participantReaderIds: [],
                }),
              );
            }
          `,
          url: `${server.origin}/`,
        });
        await w.waitFor(
          `Boolean(document.querySelector("aside.session-list [data-session-id='ses_p3_4000']"))`,
        );
        pendingWipeCheck = await w.eval(`(async () => {
          const ops = window.__AGENTHUB_RO_CACHE_DEBUG__.ops;
          const db = await ops.openReadonlyCacheDb();
          const allRecs = await new Promise((res) => {
            const req = db.transaction(['records'], 'readonly').objectStore('records').getAll();
            req.onsuccess = () => res(req.result);
          });
          const meta = ops.normalizeCacheMeta(
            await new Promise((res) => {
              const req = db.transaction(['keyrings'], 'readonly').objectStore('keyrings').get('__meta__');
              req.onsuccess = () => res(req.result);
            }),
          );
          db.close();
          const preWipeGen1Records = allRecs.filter((r) => r.installedGen === 1).length;
          return {
            preWipeGen1Records,
            minValidGenAfterWipe: meta.minValidGen,
            settledPendingOp: meta.settledRetireOpIds.some((s) => s.retireOpId === 'bench_pending_wipe_1'),
          };
        })()`);
      } finally {
        await bWipe.gracefulClose();
        safeRmDir(pendingWipeDir);
      }
    }

    // 4b. Populated-disable restart (`readonly_local_cache_disabled = true` on the live server!)
    await fetch(`${server.origin}/__bench_admin/set_cache_disabled`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ disabled: true }),
    });

    let populatedDisableCheck;
    {
      const popDisableDir = path.join(workDir, 'populated_disable_profile');
      cloneChromeProfileDir(warmSeedBaseDir, popDisableDir);
      const bDis = await launchHeadlessChrome(popDisableDir);
      try {
        const w = await bDis.openWindow({ url: `${server.origin}/` });
        await w.waitFor(
          `Boolean(document.querySelector("aside.session-list [data-session-id='ses_p3_4000']"))`,
        );
        populatedDisableCheck = await w.eval(`(async () => {
          const ops = window.__AGENTHUB_RO_CACHE_DEBUG__.ops;
          const db = await ops.openReadonlyCacheDb();
          const recCount = await new Promise((res) => {
            const req = db.transaction(['records'], 'readonly').objectStore('records').count();
            req.onsuccess = () => res(req.result);
          });
          const kr = await new Promise((res) => {
            const req = db.transaction(['keyrings'], 'readonly').objectStore('keyrings').get('__keyring__');
            req.onsuccess = () => res(req.result);
          });
          const m = window.__AGENTHUB_RO_CACHE_DEBUG__.getMetrics();
          db.close();
          return {
            remainingRecordsCount: recCount,
            keyringDeleted: kr === undefined,
            businessDecrypts: m.actualBusinessDecrypts,
            businessHits: m.businessHits,
            businessWrites: m.businessWrites,
          };
        })()`);
      } finally {
        await bDis.gracefulClose();
        safeRmDir(popDisableDir);
      }
    }

    const coldStats = computeQuantiles(coldRuns.map((r) => r.coldHydrationAfterMeMs));
    const warmStats = computeQuantiles(warmRuns.map((r) => r.warmHydrationAfterMeMs));

    const warmP50 = warmStats.linearInterpolation.p50Ms;
    const warmP95 = warmStats.linearInterpolation.p95Ms;
    const coldP50 = coldStats.linearInterpolation.p50Ms;

    const dropVsFrozenBaselinePct = round2(
      ((FROZEN_COLD_BASELINE_R7_P50_MS - warmP50) / FROZEN_COLD_BASELINE_R7_P50_MS) * 100,
    );
    const dropVsSameRoundColdPct = round2(((coldP50 - warmP50) / coldP50) * 100);
    const maxWarmInboxDecodedUtf8Bytes = Math.max(
      ...warmRuns.map((r) => r.firstWarmInboxDecodedUtf8Bytes ?? Infinity),
    );

    const coldSessionsEvery1 = coldRuns.every((r) => r.sessionsFullListRequestCount === 1);
    const warmSessionsEvery0 = warmRuns.every(
      (r) => r.sessionsFullListRequestCount === 0 && r.businessHits >= 1,
    );
    const populatedDisableZeroed =
      populatedDisableCheck.remainingRecordsCount === 0 &&
      populatedDisableCheck.keyringDeleted === true &&
      populatedDisableCheck.businessDecrypts === 0 &&
      populatedDisableCheck.businessHits === 0 &&
      populatedDisableCheck.businessWrites === 0;
    const pendingWipeZeroed =
      pendingWipeCheck.preWipeGen1Records === 0 &&
      pendingWipeCheck.minValidGenAfterWipe >= 2 &&
      pendingWipeCheck.settledPendingOp === true;

    assertCond(coldSessionsEvery1, 'Every cold_network run must issue exactly 1 /api/sessions request');
    assertCond(warmSessionsEvery0, 'Every warm_cache run must issue 0 /api/sessions requests and hit cache');
    assertCond(
      maxWarmInboxDecodedUtf8Bytes <= 1024,
      `First warm /api/sync/inbox decoded UTF-8 bytes (${maxWarmInboxDecodedUtf8Bytes}) must be <= 1024`,
    );
    assertCond(warmP50 <= 50, `warm_cache R-7 p50 (${warmP50}ms) must be <= 50ms`);
    assertCond(warmP95 <= 100, `warm_cache R-7 p95 (${warmP95}ms) must be <= 100ms`);
    assertCond(
      dropVsFrozenBaselinePct >= 70,
      `Drop vs frozen 1585.95ms (${dropVsFrozenBaselinePct}%) must be >= 70%`,
    );
    assertCond(
      dropVsSameRoundColdPct >= 70,
      `Drop vs same-round cold p50 (${dropVsSameRoundColdPct}%) must be >= 70%`,
    );
    assertCond(populatedDisableZeroed, `Populated-disable restart failed: ${JSON.stringify(populatedDisableCheck)}`);
    assertCond(pendingWipeZeroed, `Pending-wipe restart failed: ${JSON.stringify(pendingWipeCheck)}`);

    return {
      schema: 'agenthub.phase3.web_cache_benchmark.v1',
      capturedAtUtc: new Date().toISOString(),
      passed: true,
      host: {
        platform: process.platform,
        nodeVersion: process.version,
        browserVersion,
      },
      frozenBaselineColdR7P50Ms: FROZEN_COLD_BASELINE_R7_P50_MS,
      coldNetwork: {
        ...coldStats,
        sessionsFullListRequestsPerRun: coldRuns.map((r) => r.sessionsFullListRequestCount),
        allRuns: coldRuns,
      },
      warmCache: {
        ...warmStats,
        sessionsFullListRequestsPerRun: warmRuns.map((r) => r.sessionsFullListRequestCount),
        firstWarmInboxDecodedUtf8BytesPerRun: warmRuns.map((r) => r.firstWarmInboxDecodedUtf8Bytes),
        firstWarmInboxEncodedBytesPerRun: warmRuns.map((r) => r.firstWarmInboxEncodedBytes),
        maxFirstWarmInboxDecodedUtf8Bytes: maxWarmInboxDecodedUtf8Bytes,
        dropVsFrozenBaselinePct,
        dropVsSameRoundColdPct,
        allRuns: warmRuns,
      },
      restartZeroingAudits: {
        populatedDisableRestart: populatedDisableCheck,
        pendingWipePolicyEnabledRestart: pendingWipeCheck,
      },
    };
  } finally {
    await server.stop();
  }
}

async function main() {
  const { mode, runs, outPath } = parseArgs(process.argv);
  const workDir = resolveScratchRoot();
  try {
    let result;
    if (mode === 'security-audit') {
      result = await runSecurityAuditMode(workDir);
    } else if (mode === 'revocation-and-rollover') {
      result = await runRevocationAndRolloverMode(workDir);
    } else {
      result = await runBenchmarkMode(workDir, runs);
    }

    const formatted = JSON.stringify(result, null, 2);
    if (outPath) {
      mkdirSync(path.dirname(path.resolve(outPath)), { recursive: true });
      writeFileSync(path.resolve(outPath), `${formatted}\n`, 'utf8');
      console.log(`[bench-phase3-cache] ${mode} PASSED -> ${path.resolve(outPath)}`);
    } else {
      console.log(formatted);
    }
  } finally {
    safeRmDir(workDir);
  }
}

main().catch((err) => {
  console.error('[bench-phase3-cache] FAILED:', err);
  process.exit(1);
});
