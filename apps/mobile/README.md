# AgentHub Android APK

This is a thin Capacitor Android wrapper for AgentHub.

On first launch, the APK asks for your AgentHub server URL before opening the login screen.

Supported first-launch targets:

```text
https://agenthub.example.com
https://agenthub.tailnet-name.ts.net
http://100.x.y.z:8019
http://192.168.x.y:8019
```

Public internet hosts must use HTTPS. Plain HTTP is only accepted for localhost, LAN, and Tailscale-style private addresses.

## Hosted distribution

A release can optionally embed one trusted hosted AgentHub origin. A fresh install then opens the hosted Web console directly (registration on the very first launch) instead of the server setup screen:

```powershell
$env:AGENTHUB_HOSTED_APP_URL = "https://<your-hosted-app-host>"
npm run web:build
npm run mobile:build:release
```

- `scripts/build-apk.mjs` validates the value before Gradle starts and `android/app/build.gradle` re-checks it. It must be a bare public HTTPS origin; reserved example, test, and local-only domains are rejected. An unset value ships no default.
- A server the user already saved always wins. The setup screen offers both `使用 AgentHub 云端` and the self-hosted address form, and the console is reloaded when the choice changes.
- When the console cannot be reached, the wrapper offers `重试` and `服务器设置`.
- The Web console can call `window.AgentHubAndroid.distributionMode()` (`"hosted"` or `"self-hosted"`) and `window.AgentHubAndroid.openServerSetup()` to surface a server switch.

See [`docs/HOSTED_CLIENTS.md`](../../docs/HOSTED_CLIENTS.md) for the full contract and caveats.

Build APKs through GitHub Actions or locally with an Android SDK:

```powershell
npm run web:build
npm run mobile:build:debug
npm run mobile:build:release
```

APK outputs:

```text
apps/mobile/android/app/build/outputs/apk/debug/app-debug.apk
apps/mobile/android/app/build/outputs/apk/release/app-release.apk
```

To keep phone updates installable without uninstalling the existing app, debug and release builds can both use the same AgentHub signing key. Provide these environment variables before building:

```text
AGENTHUB_ANDROID_KEYSTORE_FILE
AGENTHUB_ANDROID_KEYSTORE_PASSWORD
AGENTHUB_ANDROID_KEY_ALIAS
AGENTHUB_ANDROID_KEY_PASSWORD
```

GitHub Actions reads the same values from repository secrets, with the keystore stored as `AGENTHUB_ANDROID_KEYSTORE_BASE64`.

The public release flow publishes Android assets when you cut a version tag that matches `v*`. Download the packaged APK from the matching GitHub Release.

Publish your signed debug APK to your own download path:

```powershell
npm run mobile:build:debug
```
