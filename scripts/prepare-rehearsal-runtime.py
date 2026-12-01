"""Build a new, offline stage venv from an explicitly supplied modern Python.

Run with the host Python if necessary. This never replaces a system interpreter,
changes a running service, reads .env, or installs anything into production.
The operator supplies an independently verified Python distribution and wheels.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]
PROBE = """
import json, sqlite3, sys
if sys.version_info < (3, 11) or sqlite3.sqlite_version_info < (3, 35, 0):
    raise SystemExit('Separate Python >= 3.11 / SQLite >= 3.35 required for rehearsal')
db=sqlite3.connect(':memory:')
db.execute('PRAGMA foreign_keys=ON')
db.execute('CREATE TABLE parent(space TEXT, ident TEXT, UNIQUE(space,ident))')
db.execute('CREATE TABLE child(space TEXT, ident TEXT, FOREIGN KEY(space,ident) REFERENCES parent(space,ident))')
db.execute("INSERT INTO parent VALUES ('synthetic','parent')")
db.execute("INSERT INTO child VALUES ('synthetic','parent')")
try:
    db.execute("INSERT INTO child VALUES ('other','parent')")
except sqlite3.IntegrityError:
    pass
else:
    raise SystemExit('SQLite foreign-key enforcement is unavailable')
assert db.execute('PRAGMA foreign_key_check').fetchall() == []
print(json.dumps({'python':sys.version.split()[0], 'sqlite':sqlite3.sqlite_version,
                 'executable':sys.executable, 'base_prefix':sys.base_prefix, 'foreign_keys':'enforced'}))
"""


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as source:
        for part in iter(lambda: source.read(1024 * 1024), b""):
            result.update(part)
    return result.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", type=Path, required=True)
    parser.add_argument("--python-sha256", required=True)
    parser.add_argument("--wheelhouse", type=Path, required=True)
    parser.add_argument("--wheel-manifest", type=Path, required=True,
                        help="JSON object mapping every wheel filename to its approved SHA256")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    python = args.python.resolve(strict=True)
    if not args.python.is_absolute() or digest(python) != args.python_sha256:
        raise SystemExit("Interpreter must be an absolute path with the approved SHA256")
    wheelhouse = args.wheelhouse.resolve(strict=True)
    manifest = json.loads(args.wheel_manifest.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or not manifest:
        raise SystemExit("A nonempty reviewed wheel manifest is required")
    actual = {path.name for path in wheelhouse.iterdir()}
    if actual != set(manifest):
        raise SystemExit("Wheelhouse must contain exactly the manifest files")
    for name, expected in manifest.items():
        path = wheelhouse / name
        if Path(name).name != name or not name.endswith(".whl") or path.is_symlink() or digest(path) != expected:
            raise SystemExit("Wheelhouse verification failed")
    environment = {key: value for key, value in os.environ.items()
                   if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME", "LANG"}}
    probe = subprocess.run([str(python), "-I", "-c", PROBE], env=environment, text=True, capture_output=True, check=True)
    source_runtime = json.loads(probe.stdout)
    output = args.output.parent.resolve(strict=True) / args.output.name
    if output.exists() or output.is_symlink():
        raise SystemExit("Stage runtime output must be a new directory")
    output.mkdir(mode=0o700)
    (output / "STAGE_RUNTIME_ONLY").write_text("No production service has been switched to this runtime.\n", encoding="utf-8")
    venv = output / "venv"
    subprocess.run([str(python), "-I", "-m", "venv", "--copies", str(venv)], env=environment, check=True)
    executable = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    with (output / "dependency-install.log").open("x", encoding="utf-8") as log:
        subprocess.run([str(executable), "-I", "-m", "pip", "--isolated", "install", "--no-index",
                        "--only-binary=:all:", "--find-links", str(wheelhouse),
                        "-r", str(ROOT / "apps/api/requirements.txt")],
                       env=environment, check=True, stdout=log, stderr=subprocess.STDOUT)
        subprocess.run([str(executable), "-I", "-m", "pip", "--isolated", "check"],
                       env=environment, check=True, stdout=log, stderr=subprocess.STDOUT)
    staged = subprocess.run([str(executable), "-I", "-c", PROBE], env=environment, capture_output=True, text=True, check=True)
    frozen = subprocess.run([str(executable), "-I", "-m", "pip", "--isolated", "freeze", "--all"],
                            env=environment, capture_output=True, text=True, check=True)
    (output / "requirements-resolved.txt").write_text(frozen.stdout, encoding="utf-8")
    report = {"status": "stage_runtime_prepared_not_deployed", "source_runtime": source_runtime,
              "stage_runtime": json.loads(staged.stdout), "source_python_sha256": args.python_sha256,
              "requirements_sha256": digest(ROOT / "apps/api/requirements.txt"), "wheels": manifest}
    (output / "runtime-result.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
