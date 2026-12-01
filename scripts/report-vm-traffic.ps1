param(
    [Parameter(Mandatory = $true)]
    [string]$HostName,
    [string]$User = "root",
    [Parameter(Mandatory = $true)]
    [string]$KeyPath,
    [string]$Port = "22",
    [string]$Interface = ""
)

$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $PSScriptRoot
$scriptPath = Join-Path $repoRoot "scripts/report-vm-traffic.sh"

if (!(Test-Path -LiteralPath $scriptPath)) {
    throw "Missing report script: $scriptPath"
}

if (!(Test-Path -LiteralPath $KeyPath)) {
    throw "Missing SSH key: $KeyPath"
}

$remotePath = "/tmp/agenthub-report-vm-traffic.sh"
scp -i $KeyPath -P $Port $scriptPath "$User@$HostName`:$remotePath"
if ($LASTEXITCODE -ne 0) {
    throw "scp failed with exit code $LASTEXITCODE"
}

$remoteCommand = if ($Interface) { "bash $remotePath '$Interface'" } else { "bash $remotePath" }
ssh -i $KeyPath -p $Port "$User@$HostName" $remoteCommand
if ($LASTEXITCODE -ne 0) {
    throw "ssh failed with exit code $LASTEXITCODE"
}
