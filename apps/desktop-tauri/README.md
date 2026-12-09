# `@agenthub/desktop-tauri` (Experimental Branch Only)

Self-contained Tauri v2 desktop client experiment for AgentHub (`exp/desktop-tauri-v2`).

- Production desktop releases continue to use `apps/desktop` (Electron).
- Pinned Cargo dependency graph (`Cargo.lock`):
  - `tauri = "=2.13.0"` (`features = ["tray-icon", "dynamic-acl"]`)
  - `tauri-utils = "=2.11.0"`
  - `urlpattern = "=0.6.0"`
  - `wry = "=0.58.2"`
  - `http = "=1.3.1"`

## Commands

```bash
npm ci
npm test
npm run typecheck
cargo test --manifest-path src-tauri/Cargo.toml --locked
npx tauri build -- --locked
node scripts/verify-release-runtime.mjs
```
