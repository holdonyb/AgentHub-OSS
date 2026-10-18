"""Reclaim one verified, reproducible DB copy; keep all reports and source DBs.

Dry-run is the default. Only round-2.db or a completed smoke's run/smoke.db under
the specifically owned October 18 rehearsal root can ever be unlinked.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import subprocess

OWNED = Path("/opt/agenthub-rehearsal-20261018")


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def within_owned(path):
    owned = OWNED.resolve(strict=True)
    if OWNED.is_symlink() or owned != OWNED:
        raise RuntimeError("Owned root was redirected")
    resolved = path.resolve(strict=True)
    if resolved == owned or not resolved.is_relative_to(owned) or path.is_symlink():
        raise RuntimeError("Only a strict child of the owned rehearsal root is allowed")
    # Reject even internal ancestor symlink redirection to keep the named target
    # concrete and reviewable. No recursive deletion or pathname glob is used.
    for ancestor in [path, *path.parents]:
        if ancestor == owned:
            break
        if ancestor.is_symlink():
            raise RuntimeError("Symlinked reclamation path is not allowed")
    return resolved


def verify_database(path, expected):
    resolved = within_owned(path)
    if not resolved.is_file() or any(Path(str(resolved) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise RuntimeError("Only closed standalone database copies are eligible")
    if digest(resolved) != expected:
        raise RuntimeError("Database hash does not match retained evidence")
    return resolved


def plan(kind, directory, retained_source):
    directory = within_owned(directory)
    report_file = within_owned(directory / "result.json")
    report = json.loads(report_file.read_text(encoding="utf-8"))
    if kind == "round2":
        marker = within_owned(directory / "REHEARSAL_ONLY")
        if not marker.is_file() or report["status"] != "schema_rehearsal_passed_pending_isolated_api_and_old_binary_rollback":
            raise RuntimeError("The two-round rehearsal has not passed")
        rounds = {item["number"]: item for item in report["rounds"]}
        if set(rounds) != {1, 2} or rounds[1]["after"]["schema_semantic_sha256"] != rounds[2]["after"]["schema_semantic_sha256"]:
            raise RuntimeError("Both independent migration results are required")
        verify_database(retained_source, report["snapshot_sha256"])
        verify_database(directory / "rollback-restored.db", report["snapshot_sha256"])
        verify_database(directory / "round-1.db", rounds[1]["database_sha256"])
        target = verify_database(directory / "round-2.db", rounds[2]["database_sha256"])
    elif kind == "smoke":
        if report["status"] != "isolated_http_smoke_passed" or report.get("server_stopped") is not True:
            raise RuntimeError("The isolated API smoke has not completed safely")
        verify_database(retained_source, report["source_database_sha256"])
        target = verify_database(directory / "smoke.db", report["smoke_database_sha256"])
        if directory.name != "run":
            raise RuntimeError("Unexpected smoke output layout")
    else:
        raise RuntimeError("Unknown reclamation kind")
    if target == retained_source.resolve():
        raise RuntimeError("The retained source cannot be reclaimed")
    return {"kind": kind, "target": str(target), "sha256": digest(target),
            "reclaimable_bytes": target.stat().st_size, "retained_report": str(report_file),
            "retained_source": str(retained_source.resolve())}


def execute_verified_plan(value):
    target = verify_database(Path(value["target"]), value["sha256"])
    record = target.parent / (target.name + ".reclaimed.json")
    with record.open("x", encoding="utf-8") as stream:
        json.dump({**value, "status": "verified_unlink_requested"}, stream, indent=2)
    target.unlink()  # One exact, previously validated regular file; never recursive.
    record.write_text(json.dumps({**value, "status": "reclaimed"}, indent=2) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("round2", "smoke"))
    parser.add_argument("directory", type=Path)
    parser.add_argument("--retained-source", type=Path, required=True)
    parser.add_argument("--unit", help="Required for smoke: its exact completed systemd unit")
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    if args.kind == "smoke":
        if not args.unit or not args.unit.startswith("agenthub-") or "/" in args.unit:
            raise SystemExit("An exact AgentHub smoke unit is required")
        state = dict(line.split("=", 1) for line in subprocess.run(
            ["systemctl", "show", args.unit, "--property=LoadState,ActiveState,Result"],
            text=True, capture_output=True, check=True).stdout.splitlines() if "=" in line)
        # Successful transient units may already have been garbage-collected.
        # The sealed DB hash and completed application report are still required.
        if state.get("ActiveState") != "inactive" or not (
            state.get("Result") == "success" or state.get("LoadState") == "not-found"
        ):
            raise SystemExit("The smoke unit must be inactive and successful before reclaiming its DB")
    value = plan(args.kind, args.directory, args.retained_source)
    if args.execute:
        execute_verified_plan(value)
    print(json.dumps({**value, "status": "reclaimed" if args.execute else "dry_run"}, indent=2))


if __name__ == "__main__":
    main()
