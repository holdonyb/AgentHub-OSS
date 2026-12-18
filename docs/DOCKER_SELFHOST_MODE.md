# Docker self-host mode

Use this mode when you want AgentHub on one machine, but you do not want to install Python, Node.js, nginx, or systemd directly on that host.

This is the recommended path when:

- you already use Docker and want the smallest reproducible setup
- you do not need built-in HTTPS termination inside AgentHub itself
- you are fine exposing AgentHub through `http://localhost:8080`, a LAN IP, a Tailscale address, or your own reverse proxy

For a small always-on VM, this is also the simplest reproducible control-plane
package. The API and Web console run in containers and the SQLite data volume
survives container replacement. A local Worker remains a separate process on
the machine that owns the files.

This mode is separate from:

- [LOCAL_SERVER_MODE.md](LOCAL_SERVER_MODE.md) for direct host installs
- [SELF_HOST_QUICKSTART.md](SELF_HOST_QUICKSTART.md) for the VM path with nginx + certbot

## What Docker mode includes

The official compose stack gives you:

- one API container
- one nginx container that serves the built Web console
- same-origin `/api` proxying
- downloadable worker bundles at `/downloads/workers/*`
- feature flags for the Organization, Work Graph, Runtime Fabric, and
  Orchestration APIs enabled by default
- a loopback-only Web bind by default, with an optional Caddy public profile

It does not include:

- automatic Let's Encrypt
- public-domain HTTPS termination
- external database or object storage

It deliberately does not mount a user's home directory into the API. A server
cannot access local files just because it is running in Docker. The user must
enroll a Worker and choose explicit workspace roots. This is the boundary that
keeps a cloud control plane from becoming an unreviewed remote shell.

For public internet access, put Docker mode behind your own reverse proxy or switch to the VM path.

## One-command quick start

On an Ubuntu/Debian VM with Docker already installed, run from a checkout:

```bash
sudo bash scripts/install-docker-selfhost.sh \
  --install-root /opt/agenthub
```

The installer creates stable secrets once, preserves them on re-runs, starts
the stack, waits for `/healthz`, and prints where to read the one-time owner
bootstrap token. To use a public domain with automatic HTTPS, point DNS at the
VM first and run:

```bash
sudo bash scripts/install-docker-selfhost.sh \
  --domain agenthub.example.com \
  --public-base-url https://agenthub.example.com \
  --public \
  --install-root /opt/agenthub
```

For a fresh VM the installer can install Docker itself. The website publishes
the standalone entrypoint:

```bash
curl -fsSL https://myagenthub.dev/install-docker.sh | sudo bash -s -- \
  --install-root /opt/agenthub
```

The downloaded bootstrap pins the source ref to `main` by default. Set
`AGENTHUB_SOURCE_REF` when testing a release branch.

Each installation uses the Compose project name `agenthub` by default. When
several isolated teams share one Docker host, give each installation a unique
`--project-name` so its network and named volumes cannot collide.

### Windows Docker Desktop

On Windows, install Docker Desktop with the WSL2 backend first. In PowerShell,
download the reviewed bootstrap to a local file, then run it:

```powershell
Invoke-WebRequest https://myagenthub.dev/install-docker.ps1 -OutFile .\install-docker.ps1
powershell -ExecutionPolicy Bypass -File .\install-docker.ps1 `
  -InstallRoot "$env:USERPROFILE\AgentHub"
```

The script forwards `-ProjectName`, `-Domain`, `-PublicBaseUrl`, `-HttpPort`,
`-Public`, and `-SkipBuild` to the same Windows Docker installer. The default
Web entry is `http://localhost:8080`. Windows local-file access still happens
through an explicitly enrolled Worker and selected workspace roots.

## Manual quick start

1. Create `.env` from `.env.example`.
2. Set at least these values:

```env
AGENTHUB_DATABASE_URL=sqlite+pysqlite:////var/lib/agenthub/agenthub.db
AGENTHUB_BOOTSTRAP_TOKEN=change-me-on-first-start
AGENTHUB_SECRET_ENCRYPTION_KEY=replace-with-a-stable-random-secret
AGENTHUB_PUBLIC_BASE_URL=http://localhost:8080
AGENTHUB_COOKIE_SECURE=false
AGENTHUB_CORS_ORIGINS=http://localhost:8080
```

3. Start the stack:

```bash
docker compose -f deploy/docker-compose.selfhost.yml up -d --build
```

4. Open:

```text
http://localhost:8080
```

5. Create the first owner with `AGENTHUB_BOOTSTRAP_TOKEN`.

The default SQLite volume is intended for one small AgentHub server. It keeps
the first install configuration-free and is suitable for a small team. When
concurrent writes, retention, or horizontal replicas become important, set
`AGENTHUB_DATABASE_URL` in `.env` to a managed PostgreSQL URL and keep the
same compose stack. File transfers still remain on the persistent volume until
an object-storage backend is introduced.

## Common variants

### Tailscale / private URL

If Docker mode is only for your own machines, set:

```env
AGENTHUB_PUBLIC_BASE_URL=http://100.x.y.z:8080
AGENTHUB_CORS_ORIGINS=http://100.x.y.z:8080
AGENTHUB_COOKIE_SECURE=false
AGENTHUB_HTTP_BIND=0.0.0.0
```

If you front it with HTTPS on a tailnet DNS name or reverse proxy, switch `AGENTHUB_PUBLIC_BASE_URL` to `https://...` and set `AGENTHUB_COOKIE_SECURE=true`.

`AGENTHUB_CORS_ORIGINS` accepts either a single origin string like `http://localhost:8080` or a JSON array if you need multiple origins.

### Public reverse proxy

If another proxy terminates HTTPS in front of Docker mode:

- publish only the proxy to the public internet
- keep the compose stack on private ports
- point the proxy at the `web` container

### Built-in Caddy profile

The public profile is useful when this VM is the whole deployment:

```bash
AGENTHUB_DOMAIN=agenthub.example.com \
AGENTHUB_PUBLIC_BASE_URL=https://agenthub.example.com \
docker compose --profile public -f deploy/docker-compose.selfhost.yml up -d --build
```

Caddy owns ports 80 and 443 and stores its ACME state in named volumes. The
Web container remains loopback-bound on port 8080 and is reachable by Caddy
only over the internal Compose network.

## Backup, update, and rollback

The SQLite database and file transfers live in the `agenthub-data` named
volume. Before an update, create a portable archive from the running volume:

```bash
docker run --rm \
  -v agenthub_agenthub-data:/data:ro \
  -v "$PWD/backups:/backup" \
  alpine:3.20 tar -czf /backup/agenthub-$(date -u +%Y%m%dT%H%M%SZ).tgz -C /data .
```

Then pull the intended source ref and re-run the installer. Keep the previous
source directory until `/healthz`, owner login, and one Worker health check
pass. Roll back by restoring the previous source and running `docker compose
up -d --build` again. Never delete the named volume during an application
update.

## Validation

After `docker compose` is up:

```bash
curl http://localhost:8080/healthz
curl http://localhost:8080/downloads/workers/worker-bundles-manifest.json
```

Then:

1. log in
2. add a worker
3. run one `health_check` or one short session reply

For a repeatable check from the host:

```bash
bash scripts/check-docker-selfhost.sh --base-url http://127.0.0.1:8080
```

## When to use VM mode instead

Switch to [SELF_HOST_QUICKSTART.md](SELF_HOST_QUICKSTART.md) when you need:

- automatic certbot and nginx provisioning
- a public HTTPS domain from the start
- a more conventional always-on Linux server shape
