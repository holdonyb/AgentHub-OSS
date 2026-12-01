#requires -Version 7.0
<#
Prepare an isolated source snapshot with package junctions to an existing install.
Preparation never installs packages or runs tests. A separate -RunDirectory call
runs only the selected unit/type suite, sequentially. No APK/Electron build or UI.
The dependency checkout must stay unchanged while a snapshot is being validated.
#>
[CmdletBinding(DefaultParameterSetName = 'Prepare')]
param(
    [Parameter(ParameterSetName = 'Prepare')]
    [string]$SourceRoot = (Split-Path (Split-Path $PSScriptRoot -Parent) -Parent),
    [Parameter(Mandatory, ParameterSetName = 'Prepare')]
    [string]$DependencyRoot,
    [Parameter(Mandatory, ParameterSetName = 'Prepare')]
    [string]$NodeExe,
    [Parameter(Mandatory, ParameterSetName = 'Prepare')]
    [string]$TempRoot,
    [Parameter(ParameterSetName = 'Prepare')]
    [string]$PythonExe,
    [Parameter(Mandatory, ParameterSetName = 'Run')]
    [string]$RunDirectory,
    [Parameter(ParameterSetName = 'Run')]
    [ValidateSet('all', 'native-node', 'native-jest', 'native-types', 'desktop-tests', 'desktop-types', 'mobile-tests', 'client-tests', 'worker-tests')]
    [string]$Suite = 'all'
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false

function Full-Path([string]$Value) { [IO.Path]::TrimEndingDirectorySeparator([IO.Path]::GetFullPath($Value)) }
function Assert-Child([string]$Value, [string]$Parent) {
    $prefix = (Full-Path $Parent).TrimEnd('\', '/') + [IO.Path]::DirectorySeparatorChar
    if (-not (Full-Path $Value).StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Path escapes the owned directory: $Value"
    }
}
function Read-Json([string]$Path) { Get-Content -LiteralPath $Path -Raw | ConvertFrom-Json -AsHashtable }
function Write-Json([string]$Path, $Value) {
    $Value | ConvertTo-Json -Depth 12 | Set-Content -LiteralPath $Path -Encoding utf8
}
function Node-Version([string]$Executable) {
    $version = & $Executable --version
    if ($LASTEXITCODE -ne 0 -or $version -notmatch '^v22\.(\d+)\.' -or [int]$Matches[1] -lt 12) {
        throw 'Use an explicit Node 22 executable, version 22.12 or newer.'
    }
    return $version.Trim()
}

if ($PSCmdlet.ParameterSetName -eq 'Prepare') {
    $SourceRoot = (Resolve-Path -LiteralPath $SourceRoot).Path
    $DependencyRoot = (Resolve-Path -LiteralPath $DependencyRoot).Path
    $NodeExe = (Resolve-Path -LiteralPath $NodeExe).Path
    $TempRoot = Full-Path $TempRoot
    if (-not $PythonExe) { $PythonExe = Join-Path $SourceRoot '.venv/Scripts/python.exe' }
    $PythonExe = (Resolve-Path -LiteralPath $PythonExe).Path
    $nodeVersion = Node-Version $NodeExe
    $package = Read-Json (Join-Path $SourceRoot 'package.json')
    $lock = Read-Json (Join-Path $SourceRoot 'package-lock.json')
    $workspaces = @($package.workspaces)
    $aliases = @{}
    foreach ($workspace in $workspaces) {
        $workspacePackage = Read-Json (Join-Path $SourceRoot "$workspace/package.json")
        $aliases[$workspacePackage.name] = $workspace
    }

    # Audit all package junctions before writing. Never reuse a whole node_modules:
    # its workspace aliases would silently resolve the dependency checkout's code.
    $links = [Collections.Generic.List[object]]::new()
    foreach ($layer in @('') + $workspaces) {
        $relativeModules = if ($layer) { "$layer/node_modules" } else { 'node_modules' }
        $modules = Join-Path $DependencyRoot $relativeModules
        if (-not (Test-Path -LiteralPath $modules -PathType Container)) { continue }
        foreach ($entry in Get-ChildItem -LiteralPath $modules -Directory) {
            if ($entry.Name.StartsWith('.')) { continue }
            $packages = if ($entry.Name.StartsWith('@')) { @(Get-ChildItem -LiteralPath $entry.FullName -Directory) } else { @($entry) }
            foreach ($installed in $packages) {
                $name = if ($entry.Name.StartsWith('@')) { "$($entry.Name)/$($installed.Name)" } else { $installed.Name }
                if ($aliases.ContainsKey($name)) { continue }
                $relative = "$relativeModules/$name"
                $expected = $lock.packages[$relative]
                if (-not $expected -or -not $expected.version) { continue }
                $actual = Read-Json (Join-Path $installed.FullName 'package.json')
                if ($actual.version -ne $expected.version) { throw "Dependency version mismatch at $relative : $($actual.version) != $($expected.version)" }
                $links.Add(@{ path = $relative; target = $installed.FullName; version = $actual.version })
            }
        }
    }
    $required = @(
        'node_modules/jest', 'node_modules/typescript', 'node_modules/uuid',
        'apps/mobile-native/node_modules/react', 'apps/mobile-native/node_modules/react-native',
        'apps/mobile-native/node_modules/expo', 'apps/mobile-native/node_modules/expo-audio',
        'apps/mobile-native/node_modules/jest-expo', 'apps/mobile-native/node_modules/@react-native/jest-preset',
        'apps/mobile-native/node_modules/react-test-renderer', 'apps/mobile-native/node_modules/typescript',
        'apps/desktop/node_modules/electron', 'apps/desktop/node_modules/vitest',
        'apps/mobile/node_modules/vitest', 'packages/client-core/node_modules/vitest',
        'packages/worker-cli/node_modules/vitest'
    )
    foreach ($requiredPath in $required) {
        if ($requiredPath -notin $links.path) { throw "Required package unavailable: $requiredPath. No install or shared-node modification was attempted." }
    }

    $files = @(& git -C $SourceRoot -c core.quotepath=false ls-files --cached --others --exclude-standard | Sort-Object -Unique)
    if ($LASTEXITCODE -ne 0) { throw 'Cannot inventory current working source.' }
    $inventory = [Collections.Generic.List[object]]::new()
    $totalBytes = 0L
    foreach ($relative in $files) {
        # Explicit exclusions also protect against accidentally tracked local output.
        if ($relative -match '(^|/)(node_modules|\.git|\.venv|\.deps|\.runtime|output|__pycache__)(/|$)' -or
            $relative -match '(^|/)\.env($|\.(?!example$|sample$))') { continue }
        $source = Join-Path $SourceRoot $relative
        Assert-Child $source $SourceRoot
        if (-not (Test-Path -LiteralPath $source -PathType Leaf)) { continue } # working-tree deletion
        $item = Get-Item -LiteralPath $source
        if ($item.LinkType) { throw "Source file is a link; inspect it before copying: $relative" }
        $totalBytes += $item.Length
        if ($totalBytes -gt 128MB) { throw 'Source snapshot exceeds 128 MiB; inspect inventory before continuing.' }
        $inventory.Add(@{ path = $relative; bytes = $item.Length; sha256 = (Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash })
    }
    $run = Join-Path $TempRoot ('client-compat-' + [guid]::NewGuid().ToString('N'))
    Assert-Child $run $TempRoot
    if (Test-Path -LiteralPath $run) { throw 'Refusing to reuse an existing directory.' }
    $snapshot = Join-Path $run 'source'
    New-Item -ItemType Directory -Path $snapshot -Force | Out-Null
    foreach ($file in $inventory) {
        $destination = Join-Path $snapshot $file.path
        Assert-Child $destination $snapshot
        New-Item -ItemType Directory -Path (Split-Path $destination -Parent) -Force | Out-Null
        Copy-Item -LiteralPath (Join-Path $SourceRoot $file.path) -Destination $destination
        if ((Get-FileHash -LiteralPath $destination -Algorithm SHA256).Hash -ne $file.sha256) {
            throw 'Source changed during snapshot creation; discard this new snapshot and prepare again.'
        }
    }
    foreach ($link in $links) {
        $destination = Join-Path $snapshot $link.path
        Assert-Child $destination $snapshot
        New-Item -ItemType Directory -Path (Split-Path $destination -Parent) -Force | Out-Null
        if (Test-Path -LiteralPath $destination) { throw "Refusing to overwrite $destination" }
        New-Item -ItemType Junction -Path $destination -Target $link.target | Out-Null
    }
    foreach ($name in $aliases.Keys) {
        $destination = Join-Path $snapshot "node_modules/$name"
        $target = Join-Path $snapshot $aliases[$name]
        Assert-Child $destination $snapshot
        Assert-Child $target $snapshot
        New-Item -ItemType Directory -Path (Split-Path $destination -Parent) -Force | Out-Null
        if (Test-Path -LiteralPath $destination) { throw "Workspace alias unexpectedly exists: $name" }
        New-Item -ItemType Junction -Path $destination -Target $target | Out-Null
    }
    foreach ($directory in @('temp', 'cache', 'logs')) {
        New-Item -ItemType Directory -Path (Join-Path $run $directory) | Out-Null
    }
    $manifest = @{ schema = 'agenthub.client-compatibility.v1'; run_directory = $run; source_directory = $snapshot;
        original_source = $SourceRoot; dependency_root = $DependencyRoot; node_exe = $NodeExe; node_version = $nodeVersion;
        python_exe = $PythonExe; created_at = [DateTime]::UtcNow.ToString('o'); source_bytes = $totalBytes;
        files = $inventory.ToArray(); dependencies = $links.ToArray(); workspace_aliases = $aliases }
    Write-Json (Join-Path $run 'owner.json') $manifest
    Write-Host "Prepared only: $run"
    Write-Host "Source files: $($inventory.Count); bytes: $totalBytes; package junctions: $($links.Count)"
    Write-Host 'No install, tests, build, UI or device validation ran. Use -RunDirectory with -Suite for serial validation.'
    return
}

$run = (Resolve-Path -LiteralPath $RunDirectory).Path
$owner = Read-Json (Join-Path $run 'owner.json')
if ($owner.schema -ne 'agenthub.client-compatibility.v1' -or (Full-Path $owner.run_directory) -ne $run -or
    (Split-Path $run -Leaf) -notmatch '^client-compat-[0-9a-f]{32}$') { throw 'Not an owned compatibility snapshot.' }
$snapshot = Full-Path $owner.source_directory
Assert-Child $snapshot $run
if ((Node-Version $owner.node_exe) -ne $owner.node_version) { throw 'Node version changed after preparation.' }
foreach ($file in $owner.files) {
    $path = Join-Path $snapshot $file.path
    Assert-Child $path $snapshot
    if ((Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -ne $file.sha256) { throw "Snapshot source changed: $($file.path)" }
}
foreach ($dependency in $owner.dependencies) {
    $path = Join-Path $snapshot $dependency.path
    Assert-Child $path $snapshot
    $item = Get-Item -LiteralPath $path
    if ($item.LinkType -ne 'Junction' -or (Full-Path $item.Target) -ne (Full-Path $dependency.target) -or
        (Read-Json (Join-Path $path 'package.json')).version -ne $dependency.version) { throw "Dependency changed: $($dependency.path)" }
}
foreach ($name in $owner.workspace_aliases.Keys) {
    $alias = Get-Item -LiteralPath (Join-Path $snapshot "node_modules/$name")
    $expected = Join-Path $snapshot $owner.workspace_aliases[$name]
    if ($alias.LinkType -ne 'Junction' -or (Full-Path $alias.Target) -ne (Full-Path $expected)) { throw "Workspace alias escaped snapshot: $name" }
}
$savedEnvironment = @{}
$environment = @{
    PATH = (Split-Path $owner.node_exe -Parent) + [IO.Path]::PathSeparator + $env:PATH;
    TEMP = (Join-Path $run 'temp'); TMP = (Join-Path $run 'temp'); TMPDIR = (Join-Path $run 'temp');
    npm_config_cache = (Join-Path $run 'cache/npm'); AGENTHUB_TEST_PYTHON = $owner.python_exe;
    PYTHONDONTWRITEBYTECODE = '1'; EXPO_NO_TELEMETRY = '1'; CI = '1'
}
$checks = @(
    @{ name = 'native-node'; cwd = 'apps/mobile-native'; args = @('scripts/run-node-tests.mjs') },
    # Windows/Expo's first rendered screen can include cold lazy-module transforms.
    # Keep every assertion; allow that test-only startup cost in serial validation.
    @{ name = 'native-jest'; cwd = 'apps/mobile-native'; args = @((Join-Path $snapshot 'node_modules/jest/bin/jest.js'), '--runInBand', '--testTimeout', '20000', '--cacheDirectory', (Join-Path $run 'cache/jest')) },
    @{ name = 'native-types'; cwd = 'apps/mobile-native'; args = @('node_modules/typescript/bin/tsc', '--noEmit', '-p', 'tsconfig.json') },
    @{ name = 'desktop-tests'; cwd = 'apps/desktop'; args = @('node_modules/vitest/vitest.mjs', 'run', '--maxWorkers=1', '--no-file-parallelism') },
    @{ name = 'desktop-types'; cwd = 'apps/desktop'; args = @((Join-Path $snapshot 'node_modules/typescript/bin/tsc'), '--noEmit', '-p', 'tsconfig.json') },
    @{ name = 'mobile-tests'; cwd = 'apps/mobile'; args = @('node_modules/vitest/vitest.mjs', 'run', '--maxWorkers=1', '--no-file-parallelism') },
    @{ name = 'client-tests'; cwd = 'packages/client-core'; args = @('node_modules/vitest/vitest.mjs', 'run', '--maxWorkers=1', '--no-file-parallelism') },
    @{ name = 'worker-tests'; cwd = 'packages/worker-cli'; args = @('node_modules/vitest/vitest.mjs', 'run', '--maxWorkers=1', '--no-file-parallelism') }
)
try {
    foreach ($name in $environment.Keys) {
        $savedEnvironment[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
        [Environment]::SetEnvironmentVariable($name, $environment[$name], 'Process')
    }
    foreach ($check in $checks) {
        if ($Suite -ne 'all' -and $Suite -ne $check.name) { continue }
        $log = Join-Path $run "logs/$($check.name).log"
        $started = [DateTime]::UtcNow.ToString('o')
        $savedGitEnvironment = @{}
        $indexEvidence = $null
        Push-Location (Join-Path $snapshot $check.cwd)
        try {
            if ($check.name -eq 'mobile-tests') {
                # This suite's sole Git operation is the read-only ls-files
                # mode assertion for android/gradlew. A source copy has no .git;
                # point that read at the real integration index, never invent a
                # new index or infer executable bits from the Windows filesystem.
                $gitDirectory = & git -C $owner.original_source rev-parse --absolute-git-dir
                if ($LASTEXITCODE -ne 0) { throw 'Cannot resolve original integration Git index.' }
                $gitDirectory = Full-Path $gitDirectory.Trim()
                $indexPath = Join-Path $gitDirectory 'index'
                if (-not (Test-Path -LiteralPath $indexPath -PathType Leaf)) { throw 'Original integration Git index is unavailable.' }
                $indexEvidence = @{ path = $indexPath; sha256 = (Get-FileHash -LiteralPath $indexPath -Algorithm SHA256).Hash }
                $gitEnvironment = @{ GIT_DIR = $gitDirectory; GIT_WORK_TREE = $snapshot;
                    GIT_INDEX_FILE = $indexPath; GIT_OPTIONAL_LOCKS = '0' }
                foreach ($name in $gitEnvironment.Keys) {
                    $savedGitEnvironment[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
                    [Environment]::SetEnvironmentVariable($name, $gitEnvironment[$name], 'Process')
                }
            }
            Write-Host "Running $($check.name) against copied integration source"
            $arguments = $check.args
            & $owner.node_exe @arguments 2>&1 | Tee-Object -FilePath $log
            $code = $LASTEXITCODE
        } finally {
            foreach ($name in $savedGitEnvironment.Keys) { [Environment]::SetEnvironmentVariable($name, $savedGitEnvironment[$name], 'Process') }
            Pop-Location
        }
        Write-Json (Join-Path $run "logs/$($check.name).result.json") @{
            suite = $check.name; exit_code = $code; started_at = $started; finished_at = [DateTime]::UtcNow.ToString('o');
            source_manifest = (Join-Path $run 'owner.json'); log = $log; git_index_evidence = $indexEvidence;
            scope = 'Unit/type checks only; no signed build or real device validation'
        }
        if ($code -ne 0) { throw "$($check.name) failed with exit $code; see $log" }
    }
} finally {
    foreach ($name in $savedEnvironment.Keys) { [Environment]::SetEnvironmentVariable($name, $savedEnvironment[$name], 'Process') }
}
