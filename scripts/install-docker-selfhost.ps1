param(
    [string]$InstallRoot = "$env:USERPROFILE\AgentHub",
    [string]$ProjectName = "agenthub",
    [string]$SourceRoot = (Split-Path -Parent $PSScriptRoot),
    [string]$PublicBaseUrl = "",
    [string]$Domain = "",
    [int]$HttpPort = 8080,
    [switch]$Public,
    [switch]$SkipBuild
)

$ErrorActionPreference = "Stop"

function Require-Command {
    param([string]$Name)
    if (-not (Get-Command $Name -ErrorAction SilentlyContinue)) {
        throw "Required command '$Name' was not found. Install Docker Desktop and retry."
    }
}

function New-RandomBytes {
    param([int]$Length)
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $bytes = New-Object byte[] $Length
        $rng.GetBytes($bytes)
        return $bytes
    }
    finally {
        $rng.Dispose()
    }
}

function ConvertTo-Base64Url {
    param([byte[]]$Bytes)
    return [Convert]::ToBase64String($Bytes).TrimEnd("=").Replace("+", "-").Replace("/", "_")
}

function ConvertTo-LowerHex {
    param([byte[]]$Bytes)
    return ([BitConverter]::ToString($Bytes).Replace("-", "")).ToLowerInvariant()
}

Require-Command "docker"
docker compose version | Out-Null
if (-not (Test-Path -LiteralPath $SourceRoot)) {
    throw "SourceRoot does not exist: $SourceRoot"
}
if ($ProjectName -notmatch '^[a-z0-9][a-z0-9_-]*$') {
    throw "ProjectName must contain only lowercase letters, numbers, hyphens, or underscores."
}
if ($Public -and [string]::IsNullOrWhiteSpace($Domain)) {
    throw "-Public requires -Domain"
}

$source = (Resolve-Path -LiteralPath $SourceRoot).Path
New-Item -ItemType Directory -Force -Path $InstallRoot | Out-Null
$target = (Resolve-Path -LiteralPath $InstallRoot).Path
if ($source -ne $target) {
    # Copy only the AgentHub tree. Do not use /MIR because InstallRoot can be a
    # shared ProgramData directory containing unrelated applications.
    & robocopy.exe $source $target /E /XD .git .runtime data node_modules apps\web\node_modules apps\mobile\node_modules apps\desktop\node_modules apps\web\dist /XF .env *.db *.log | Out-Null
    if ($LASTEXITCODE -gt 7) { throw "robocopy failed with exit code $LASTEXITCODE" }
}

$envPath = Join-Path $target ".env"
if (-not (Test-Path -LiteralPath $envPath)) {
    $secure = if ($Public) { "true" } else { "false" }
    $effectiveUrl = $PublicBaseUrl
    if ([string]::IsNullOrWhiteSpace($effectiveUrl)) {
        $effectiveUrl = if ($Domain) { "https://$Domain" } else { "http://localhost:$HttpPort" }
    }
    $bootstrap = ConvertTo-Base64Url (New-RandomBytes 36)
    $worker = ConvertTo-Base64Url (New-RandomBytes 36)
    $secret = ConvertTo-LowerHex (New-RandomBytes 32)
    @(
        "AGENTHUB_ENVIRONMENT=production"
        "AGENTHUB_DATABASE_URL=sqlite+pysqlite:////var/lib/agenthub/agenthub.db"
        "AGENTHUB_BOOTSTRAP_TOKEN=$bootstrap"
        "AGENTHUB_WORKER_REGISTRATION_TOKEN=$worker"
        "AGENTHUB_SECRET_ENCRYPTION_KEY=$secret"
        "AGENTHUB_PUBLIC_BASE_URL=$effectiveUrl"
        "AGENTHUB_COOKIE_SECURE=$secure"
        "AGENTHUB_CORS_ORIGINS=$effectiveUrl"
        "AGENTHUB_RUNTIME_FABRIC_ENABLED=true"
        "AGENTHUB_WORK_GRAPH_ENABLED=true"
        "AGENTHUB_WORK_GRAPH_V2_API_ENABLED=true"
        "AGENTHUB_WORK_GRAPH_V2_CANONICAL_WRITES_ENABLED=true"
        "AGENTHUB_ORGANIZATION_ENABLED=true"
        "AGENTHUB_ORCHESTRATION_V1_API_ENABLED=true"
        "AGENTHUB_ORCHESTRATION_V1_WRITES_ENABLED=true"
        "AGENTHUB_ORCHESTRATION_V1_SCHEDULER_ENABLED=false"
        "AGENTHUB_HTTP_BIND=127.0.0.1"
        "AGENTHUB_HTTP_PORT=$HttpPort"
        "AGENTHUB_DOMAIN=$Domain"
    ) | Set-Content -LiteralPath $envPath -Encoding ascii
}

Push-Location $target
try {
    $effectiveUrl = $PublicBaseUrl
    if ([string]::IsNullOrWhiteSpace($effectiveUrl)) {
        $effectiveUrl = if ($Domain) { "https://$Domain" } else { "http://localhost:$HttpPort" }
    }
    $composeArgs = @("compose", "-p", $ProjectName, "--env-file", $envPath, "-f", "deploy/docker-compose.selfhost.yml")
    if ($Public) { $composeArgs += "--profile"; $composeArgs += "public" }
    $composeArgs += "up"; $composeArgs += "-d"
    if (-not $SkipBuild) { $composeArgs += "--build" }
    & docker @composeArgs
    if ($LASTEXITCODE -ne 0) { throw "docker compose up failed with exit code $LASTEXITCODE" }
} finally {
    Pop-Location
}

$healthUrl = "http://127.0.0.1:$HttpPort/healthz"
for ($attempt = 0; $attempt -lt 60; $attempt++) {
    try {
        $health = Invoke-WebRequest -UseBasicParsing -Uri $healthUrl -TimeoutSec 5
        if ($health.StatusCode -eq 200) { break }
    }
    catch {
        if ($attempt -eq 59) { throw "AgentHub did not become healthy at $healthUrl" }
    }
    Start-Sleep -Seconds 2
}

Write-Host "AgentHub Docker is starting at $effectiveUrl"
Write-Host "Read the one-time owner token with: Get-Content '$envPath' | Select-String AGENTHUB_BOOTSTRAP_TOKEN"
