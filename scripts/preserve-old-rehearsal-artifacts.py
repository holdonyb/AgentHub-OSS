"""Preserve the inspected old API code/venv only inside this owned rehearsal.

No service is stopped, no production file is written, and no database is opened.
The copied venv retains its /usr/local Python 3.10 base interpreter/standard library.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import tarfile

OWNED = Path("/opt/agenthub-rehearsal-20261018")
LIVE = Path("/opt/agenthub")
COMMIT = "b1eb9f97eb916378a3e4c3ab5f8ea2c98f68e4b1"
SOURCE_PATHS = ("apps/api", "packages/protocol", "workers/shared")


def digest(path):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def contained(path, parent):
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def reject_private_name(parts):
    return any(part.startswith(".env") or part in {".git", ".runtime"} for part in parts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", default="old-b1eb9f9")
    args = parser.parse_args()
    if Path(args.name).name != args.name or args.name in {"", ".", ".."}:
        raise SystemExit("Output name must be one new directory component")
    if OWNED.is_symlink() or OWNED.resolve(strict=True) != OWNED:
        raise SystemExit("Owned rehearsal root must already exist without symlink redirection")
    output = OWNED / args.name
    if output.exists() or output.is_symlink():
        raise SystemExit("Old-artifact output must be new")
    environment = {key: value for key, value in os.environ.items()
                   if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LANG"}}
    environment["GIT_OPTIONAL_LOCKS"] = "0"
    def git(*arguments):
        return subprocess.run(["git", "-c", "safe.directory=" + str(LIVE), "-C", str(LIVE), *arguments], env=environment,
                              text=True, capture_output=True, check=True).stdout.strip()
    if git("rev-parse", "HEAD") != COMMIT or git("status", "--porcelain", "--untracked-files=no"):
        raise SystemExit("Live code no longer matches the inspected clean commit")
    venv_source = LIVE / ".venv"
    if venv_source.is_symlink() or not venv_source.is_dir():
        raise SystemExit("Unexpected production venv layout")
    symlinks, source_files = {}, []
    for parent, directories, files in os.walk(venv_source, followlinks=False):
        for name in directories + files:
            path = Path(parent) / name
            relative = path.relative_to(venv_source)
            if reject_private_name(relative.parts):
                raise SystemExit("Unexpected private configuration in venv")
            if path.is_symlink():
                target = path.resolve(strict=True)
                if not (contained(target, venv_source) or contained(target, Path("/usr/local"))):
                    raise SystemExit("Venv symlink escapes the approved venv/base runtime")
                symlinks[relative.as_posix()] = os.readlink(path)
            elif path.is_file():
                source_files.append((path, relative, path.stat().st_size))
    required = sum(size for _, _, size in source_files) + 512 * 1024 * 1024
    if shutil.disk_usage(OWNED).free < required:
        raise SystemExit("Insufficient space to preserve the old runtime safely")
    output.mkdir(mode=0o700)
    archive = output / "old-source.tar"
    with archive.open("xb") as stream:
        subprocess.run(["git", "-c", "safe.directory=" + str(LIVE), "-C", str(LIVE), "archive", "--format=tar", COMMIT, *SOURCE_PATHS],
                       env=environment, stdout=stream, check=True)
    checkout = output / "checkout"
    checkout.mkdir(mode=0o700)
    source_manifest = {}
    with tarfile.open(archive) as bundle:
        for member in bundle:
            name = PurePosixPath(member.name)
            if name.is_absolute() or ".." in name.parts or reject_private_name(name.parts):
                raise SystemExit("Unexpected source archive path")
            destination = checkout.joinpath(*name.parts)
            if member.isdir():
                destination.mkdir(parents=True, exist_ok=True, mode=0o700)
            elif member.isfile():
                destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                with bundle.extractfile(member) as source, destination.open("xb") as target:
                    shutil.copyfileobj(source, target)
                destination.chmod(0o700 if member.mode & 0o111 else 0o600)
                source_manifest[name.as_posix()] = digest(destination)
            else:
                raise SystemExit("Source archive links/devices are not allowed")
    venv = output / "venv"
    shutil.copytree(venv_source, venv, symlinks=True)
    for name, link in symlinks.items():
        # Internal absolute links must resolve inside the copied venv. The known
        # /usr/local interpreter/stdlib links intentionally retain that base.
        path = venv / name
        if Path(link).is_absolute() and contained(Path(link), venv_source):
            target = venv / Path(link).relative_to(venv_source)
            path.unlink()
            path.symlink_to(os.path.relpath(target, path.parent))
    copied_files = {}
    for source, relative, _ in source_files:
        target = venv / relative
        source_hash = digest(source)
        if digest(target) != source_hash:
            raise SystemExit("Old venv changed while it was being copied")
        copied_files[relative.as_posix()] = source_hash
        if target.suffix == ".pth" and "/opt/agenthub" in target.read_text(encoding="utf-8", errors="replace"):
            raise SystemExit("Copied venv has an editable path into inaccessible production")
    probe_code = """import importlib.metadata,json,sqlite3,sys
assert sys.version_info[:2] == (3,10)
assert sys.base_prefix == '/usr/local'
assert not any(p == '/opt/agenthub' or p.startswith('/opt/agenthub/') for p in sys.path)
print(json.dumps({'python':sys.version.split()[0],'sqlite':sqlite3.sqlite_version,'prefix':sys.prefix,
 'base_prefix':sys.base_prefix,'packages':{d.metadata['Name']:d.version for d in importlib.metadata.distributions()}}))
"""
    probe = subprocess.run([str(venv / "bin/python"), "-I", "-B", "-c", probe_code],
                           env=environment, text=True, capture_output=True, check=True)
    base_python = Path("/usr/local/bin/python3.10").resolve(strict=True)
    report = {"status": "old_api_artifacts_preserved_not_deployed", "commit": COMMIT,
              "source_archive_sha256": digest(archive), "source_file_count": len(source_manifest),
              "venv_file_count": len(copied_files), "runtime": json.loads(probe.stdout),
              "base_python_sha256": digest(base_python), "base_runtime_dependency": "/usr/local",
              "excluded": [".env", ".runtime", "database", "tokens", "untracked files", "built Web assets"],
              "free_bytes_after": shutil.disk_usage(OWNED).free}
    (output / "file-hashes.json").write_text(json.dumps({"source": source_manifest, "venv": copied_files, "venv_symlinks": symlinks}, indent=2) + "\n")
    (output / "preservation-result.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
