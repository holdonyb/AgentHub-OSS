"""Check the actual hosted binaries before preparing a fresh downloads directory."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import zipfile

ROOT = Path(__file__).resolve().parents[1]
WINDOWS = os.name == "nt"


def output(*args: str | Path) -> str:
    return subprocess.check_output(args, cwd=ROOT, encoding="utf-8", errors="replace")


def digest(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(chunk)
    return sha.hexdigest()


def verify_windows(path: Path, seven_zip: str, url: str, version: str) -> None:
    # Inspect the portable installer itself, never a potentially stale win-unpacked.
    with TemporaryDirectory() as tmp:
        archive = Path(tmp) / "app.7z"
        with archive.open("wb") as stream:
            subprocess.run([seven_zip, "x", "-so", str(path), "$PLUGINSDIR/app-64.7z"],
                           stdout=stream, check=True)
        output(seven_zip, "e", "-y", "-o" + tmp, archive, "resources/app.asar")
        config = json.loads(output(
            "node", "--input-type=module", "-e",
            """import { extractFile } from '@electron/asar';
const get = (file) => JSON.parse(extractFile(process.argv[1], file).toString());
console.log(JSON.stringify([get('package.json').version, get('dist/hosted-distribution.json').hostedAppUrl]));""",
            Path(tmp) / "app.asar",
        ))
        if config != [version, url]:
            raise ValueError("Windows client version or hosted origin mismatch")


def verify_android(path: Path, sdk: Path, native: bool, signer: str, url: str, version: str) -> None:
    aapt = sdk / ("aapt2.exe" if WINDOWS else "aapt2")
    sign_tool = sdk / ("apksigner.bat" if WINDOWS else "apksigner")
    certs = output(sign_tool, "verify", "--print-certs", path)
    fingerprints = re.findall(r"^Signer #\d+ certificate SHA-256 digest: ([\da-fA-F]+)$", certs, re.M)
    if [item.lower() for item in fingerprints] != [signer]:
        raise ValueError(f"{path.name}: unexpected APK signing certificate")
    pkg = "dev.myagenthub.mobile" if native else "xin.ifix.agenthub"
    info = output(aapt, "dump", "badging", path).splitlines()[0]
    if not info.startswith(f"package: name='{pkg}' ") or f" versionName='{version}'" not in info:
        raise ValueError(f"{path.name}: application id or version mismatch")
    if native:
        with zipfile.ZipFile(path) as archive:
            embedded = json.loads(archive.read("assets/app.config"))["extra"]["agenthub"]["hostedAppUrl"]
        if embedded != url:
            raise ValueError("Native Android hosted origin mismatch")
        output(sys.executable, ROOT / "apps/mobile-native/scripts/verify_android_runtime.py", path)
    else:
        resources = output(aapt, "dump", "resources", path)
        values = re.findall(r'string/agenthub_hosted_app_url\s+\(\) "([^"]*)"', resources)
        if values != [url]:
            raise ValueError("WebView Android hosted origin mismatch")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hosted-app-url", required=True)
    parser.add_argument("--output", type=Path, required=True, help="New directory named downloads")
    parser.add_argument("--windows", type=Path, required=True)
    parser.add_argument("--native", type=Path, required=True)
    parser.add_argument("--webview", type=Path, required=True)
    parser.add_argument("--android-build-tools", required=True, type=Path)
    parser.add_argument("--signer-sha256", required=True, help="Pinned Android release certificate fingerprint")
    parser.add_argument("--seven-zip", default="7z")
    args = parser.parse_args()
    url = output(sys.executable, ROOT / "scripts/hosted-deploy.py", "normalize-url", args.hosted_app_url).strip()
    version = json.loads((ROOT / "package.json").read_bytes())["version"]
    target = args.output.absolute()
    signer = args.signer_sha256.lower().replace(":", "")
    if not re.fullmatch(r"[0-9a-f]{64}", signer):
        parser.error("expected a SHA-256 certificate fingerprint")
    if target.name != "downloads" or target.exists() or target.is_symlink():
        parser.error("--output must be a new directory named downloads")
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent) as tmp:
        stage = Path(tmp) / "downloads"
        (stage / "desktop").mkdir(parents=True)
        packages = {}
        lines = []
        for platform, src, name in [
            ("win-x64", args.windows, f"desktop/AgentHub-{version}-x64.exe"),
            ("android-native", args.native, "agenthub-native-android-release.apk"),
            ("android-webview", args.webview, "agenthub-android-release.apk"),
        ]:
            file = stage / name
            shutil.copyfile(src, file)
            if platform == "win-x64":
                verify_windows(file, args.seven_zip, url, version)
            else:
                verify_android(file, args.android_build_tools.resolve(), platform == "android-native", signer, url, version)
            sha = digest(file)
            packages[platform] = {"filename": file.name, "size": file.stat().st_size, "sha256": sha}
            lines.append(f"{sha}  {file.name}\n")
        manifest = {
            "channel": "hosted", "version": version, "tag": "v" + version,
            "hosted_app_url": url, "packages": packages,
            "published_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        }
        (stage / "desktop/desktop-updates-manifest.json").write_bytes((json.dumps(manifest, indent=2) + "\n").encode())
        (stage / "SHA256SUMS").write_bytes("".join(lines).encode())
        stage.rename(target)
        print(f"Verified hosted clients for {url} v{version}\n{''.join(lines)}", end="")


if __name__ == "__main__":
    main()
