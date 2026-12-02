param(
    [string]$WorkerRoot = (Split-Path -Parent $PSScriptRoot),
    [string]$WorkerId = $env:AGENTHUB_WORKER_ID,
    [string]$ApiBaseUrl = $(if ($env:AGENTHUB_API_URL) { $env:AGENTHUB_API_URL } else { $env:AGENTHUB_BASE_URL }),
    [string]$AllowedUserSid = ""
)

$ErrorActionPreference = "Stop"

$isAdmin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator
)
if (-not $isAdmin) {
    throw "Installing the AgentHub Windows Secure Desktop Service requires an elevated Administrator PowerShell session."
}

$resolvedRoot = (Resolve-Path -LiteralPath $WorkerRoot).Path
$envScript = Join-Path $resolvedRoot ".runtime\windows-worker.env.ps1"
if (Test-Path -LiteralPath $envScript) {
    . $envScript
    if ([string]::IsNullOrWhiteSpace($WorkerId)) {
        $WorkerId = $env:AGENTHUB_WORKER_ID
    }
    if ([string]::IsNullOrWhiteSpace($ApiBaseUrl)) {
        $ApiBaseUrl = if ($env:AGENTHUB_API_URL) { $env:AGENTHUB_API_URL } else { $env:AGENTHUB_BASE_URL }
    }
}

$workerCfgPath = Join-Path $resolvedRoot "worker-config.json"
if (Test-Path -LiteralPath $workerCfgPath) {
    $workerCfg = Get-Content -LiteralPath $workerCfgPath -Raw | ConvertFrom-Json
    if ([string]::IsNullOrWhiteSpace($WorkerId) -and $workerCfg.worker_id) {
        $WorkerId = [string]$workerCfg.worker_id
    }
    if ([string]::IsNullOrWhiteSpace($ApiBaseUrl) -and $workerCfg.base_url) {
        $ApiBaseUrl = [string]$workerCfg.base_url
    }
}

if ([string]::IsNullOrWhiteSpace($WorkerId)) {
    $WorkerId = $env:COMPUTERNAME
}
if ([string]::IsNullOrWhiteSpace($ApiBaseUrl)) {
    throw "ApiBaseUrl is required (provide -ApiBaseUrl or configure base_url in worker-config.json)."
}
if ([string]::IsNullOrWhiteSpace($AllowedUserSid)) {
    $AllowedUserSid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
}

$cscCandidates = @(
    Join-Path ($env:SystemRoot) "Microsoft.NET\Framework64\v4.0.30319\csc.exe"
    Join-Path ($env:SystemRoot) "Microsoft.NET\Framework\v4.0.30319\csc.exe"
)
$cscPath = $cscCandidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if (-not $cscPath) {
    throw ".NET Framework 4.x csc.exe was not found."
}

$nativeDir = Join-Path $resolvedRoot "workers\local-windows\agenthub_windows_worker\native"
$serviceCs = Join-Path $nativeDir "AgentHubRemoteService.cs"
$agentSources = @(
    (Join-Path $nativeDir "NativeInterop.cs"),
    (Join-Path $nativeDir "InputAndUi.cs"),
    (Join-Path $nativeDir "DesktopAgentMain.cs")
)
foreach ($src in @($serviceCs) + $agentSources) {
    if (-not (Test-Path -LiteralPath $src)) {
        throw "Missing native source file: $src"
    }
}

# Install strictly into root-protected ProgramData directory (never inside user-writable WorkerRoot).
$bridgeParent = Join-Path $env:ProgramData "AgentHub"
$bridgeDir = Join-Path $bridgeParent "RemoteBridge"
New-Item -ItemType Directory -Force -Path $bridgeDir | Out-Null

$serviceName = "AgentHubRemoteBridge"
$existing = Get-Service -Name $serviceName -ErrorAction SilentlyContinue
if ($existing -and $existing.Status -ne "Stopped") {
    Stop-Service -Name $serviceName -Force
    Start-Sleep -Seconds 1
}

& takeown.exe /F $bridgeParent /A /R /D Y | Out-Null
& icacls.exe $bridgeParent /inheritance:r /grant:r "*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F" "*${AllowedUserSid}:(OI)(CI)RX" | Out-Null
& icacls.exe $bridgeDir /inheritance:r /grant:r "*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F" "*${AllowedUserSid}:(OI)(CI)RX" | Out-Null

$serviceExe = Join-Path $bridgeDir "AgentHubRemoteService.exe"
& $cscPath /nologo /optimize+ /target:exe `
    /r:System.dll /r:System.Core.dll /r:System.ServiceProcess.dll /r:System.Web.Extensions.dll `
    "/out:$serviceExe" $serviceCs
if ($LASTEXITCODE -ne 0) {
    throw "Failed to compile AgentHubRemoteService.exe"
}

$agentExe = Join-Path $bridgeDir "AgentHubDesktopAgent.exe"
& $cscPath /nologo /optimize+ /unsafe /target:exe `
    /r:System.dll /r:System.Core.dll /r:System.Drawing.dll /r:System.Windows.Forms.dll /r:System.Web.Extensions.dll `
    "/out:$agentExe" @agentSources
if ($LASTEXITCODE -ne 0) {
    throw "Failed to compile protected AgentHubDesktopAgent.exe"
}

$configJson = @{
    worker_id    = $WorkerId.Trim()
    api_base_url = $ApiBaseUrl.Trim()
    allowed_sid  = $AllowedUserSid.Trim()
} | ConvertTo-Json -Compress
$configPath = Join-Path $bridgeDir "bridge-config.json"
Set-Content -LiteralPath $configPath -Value $configJson -Encoding UTF8

& icacls.exe $bridgeDir /inheritance:r /grant:r "*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F" "*${AllowedUserSid}:(OI)(CI)RX" | Out-Null

if (-not $existing) {
    & sc.exe create $serviceName binPath= "`"$serviceExe`"" start= auto DisplayName= "AgentHub Remote Desktop Bridge ($WorkerId)" | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to register service $serviceName"
    }
} else {
    & sc.exe config $serviceName binPath= "`"$serviceExe`"" start= auto | Out-Null
}

Start-Service -Name $serviceName
Write-Output "AgentHubRemoteBridge service installed at '$bridgeDir' and running for worker '$WorkerId'."
