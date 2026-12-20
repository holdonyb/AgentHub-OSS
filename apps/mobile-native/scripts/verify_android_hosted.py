from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path

EXPECTATION_FLAG = "--expect-hosted-app-url="
EXPO_CONFIG_ASSET = "assets/app.config"


def fail(message: str) -> int:
    print(message, file=sys.stderr)
    return 1


def embedded_hosted_app_url(archive: zipfile.ZipFile) -> tuple[bool, str]:
    try:
        raw = archive.read(EXPO_CONFIG_ASSET)
    except KeyError:
        return False, ""
    config = json.loads(raw.decode("utf-8"))
    extra = config.get("extra") if isinstance(config, dict) else None
    agenthub = extra.get("agenthub") if isinstance(extra, dict) else None
    value = agenthub.get("hostedAppUrl") if isinstance(agenthub, dict) else None
    return True, value.strip() if isinstance(value, str) else ""


def main() -> int:
    if len(sys.argv) != 3 or not sys.argv[2].startswith(EXPECTATION_FLAG):
        return fail(
            "usage: verify_android_hosted.py <apk-path> "
            "--expect-hosted-app-url=<canonical-origin-or-empty>"
        )

    apk_path = Path(sys.argv[1]).resolve()
    expected = sys.argv[2][len(EXPECTATION_FLAG):].strip()
    if not apk_path.is_file():
        return fail(f"APK not found: {apk_path}")

    try:
        with zipfile.ZipFile(apk_path) as archive:
            has_config, embedded = embedded_hosted_app_url(archive)
    except (zipfile.BadZipFile, ValueError) as error:
        return fail(f"Unable to read the Expo config embedded in the APK: {error}")

    print(
        f"verify_android_hosted: expected={expected or 'none'} "
        f"embedded={embedded or 'none'} config={'present' if has_config else 'missing'}"
    )

    if expected and not has_config:
        return fail(
            f"APK does not contain {EXPO_CONFIG_ASSET}, so the hosted app URL requested by "
            "AGENTHUB_HOSTED_APP_URL cannot be confirmed"
        )
    if embedded != expected:
        if not expected:
            return fail(
                "APK embeds a hosted app URL although AGENTHUB_HOSTED_APP_URL is not set; "
                "a self-hosted build must not ship a hosted default"
            )
        return fail(
            "APK hosted app URL does not match AGENTHUB_HOSTED_APP_URL: "
            f"embedded={embedded or 'none'} expected={expected}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
