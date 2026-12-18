param(
    [string]$SourceRef = $(if ($env:AGENTHUB_SOURCE_REF) { $env:AGENTHUB_SOURCE_REF } else { "main" }),
    [string]$Repository = $(if ($env:AGENTHUB_REPO_URL) { $env:AGENTHUB_REPO_URL } else { "https://github.com/holdonyb/AgentHub-OSS.git" }),
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$InstallerArgs
)

$ErrorActionPreference = "Stop"
$repositoryBase = if ($Repository.EndsWith(".git")) { $Repository.Substring(0, $Repository.Length - 4) } else { $Repository }
$archiveUrl = "$repositoryBase/archive/refs/heads/$SourceRef.zip"
$tempRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("agenthub-docker-install-" + [guid]::NewGuid().ToString("N"))
$archivePath = Join-Path $tempRoot "source.zip"
New-Item -ItemType Directory -Force -Path $tempRoot | Out-Null
try {
    Invoke-WebRequest -UseBasicParsing -Uri $archiveUrl -OutFile $archivePath
    Expand-Archive -LiteralPath $archivePath -DestinationPath $tempRoot -Force
    $sourceRoot = Get-ChildItem -LiteralPath $tempRoot -Directory | Where-Object Name -Like "AgentHub-OSS-*" | Select-Object -First 1
    if (-not $sourceRoot -or -not (Test-Path (Join-Path $sourceRoot.FullName "scripts\install-docker-selfhost.ps1"))) {
        throw "Unable to fetch AgentHub source from $archiveUrl"
    }
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $sourceRoot.FullName "scripts\install-docker-selfhost.ps1") @InstallerArgs
    if ($LASTEXITCODE -ne 0) { throw "AgentHub Docker installer failed with exit code $LASTEXITCODE" }
}
finally {
    Remove-Item -LiteralPath $tempRoot -Recurse -Force -ErrorAction SilentlyContinue
}
