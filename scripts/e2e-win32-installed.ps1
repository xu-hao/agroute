<#
.SYNOPSIS
End-to-end verification of the installed agroute wheel on native Windows in isolated state.

.DESCRIPTION
Installs the built agroute wheel into a fresh temporary virtual environment, isolates every
user/config/state/provider directory from the real workstation, and exercises agr usage,
candidates, plan, exec, send (live Named Pipe and detached --resume), close, list, show,
and all session hooks through the installed agr.exe entry point in PowerShell.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$WheelPath
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$utf8NoBom = [System.Text.UTF8Encoding]::new($false)
[Console]::InputEncoding = $utf8NoBom
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom

function Assert-True {
    param(
        [Parameter(Mandatory = $true)][bool]$Condition,
        [Parameter(Mandatory = $true)][string]$Message
    )
    if (-not $Condition) {
        throw "Assertion failed: $Message"
    }
}

function Write-Utf8File {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][AllowEmptyString()][string]$Content
    )
    $parent = Split-Path -Parent $Path
    if ($parent -and -not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    [System.IO.File]::WriteAllText($Path, $Content, $utf8NoBom)
}

function Invoke-Agr {
    param(
        [Parameter(Mandatory = $true)][string[]]$Arguments
    )
    $errFile = Join-Path $tmpRoot ("agr-stderr-" + [Guid]::NewGuid().ToString('N') + '.log')
    try {
        $output = & agr @Arguments 2>$errFile
        $exitCode = $LASTEXITCODE
        $text = (@($output) | ForEach-Object { $_.ToString() }) -join "`n"
        $errText = if (Test-Path -LiteralPath $errFile) { Get-Content -LiteralPath $errFile -Raw } else { '' }
        if ($exitCode -ne 0) {
            throw "agr $($Arguments -join ' ') failed (exit $exitCode):`nSTDOUT:`n$text`nSTDERR:`n$errText"
        }
        return $text
    }
    finally {
        if (Test-Path -LiteralPath $errFile) {
            Remove-Item -LiteralPath $errFile -Force -ErrorAction SilentlyContinue
        }
    }
}

function Invoke-AgrHook {
    param(
        [Parameter(Mandatory = $true)][string]$EventName,
        [Parameter(Mandatory = $true)][string]$HostName,
        [Parameter(Mandatory = $true)][hashtable]$Payload
    )
    $json = $Payload | ConvertTo-Json -Depth 10 -Compress
    $errFile = Join-Path $tmpRoot ("agr-hook-stderr-" + [Guid]::NewGuid().ToString('N') + '.log')
    try {
        $output = $json | & agr hook $EventName --host $HostName --no-user-config 2>$errFile
        $exitCode = $LASTEXITCODE
        $text = (@($output) | ForEach-Object { $_.ToString() }) -join "`n"
        $errText = if (Test-Path -LiteralPath $errFile) { Get-Content -LiteralPath $errFile -Raw } else { '' }
        if ($exitCode -ne 0) {
            throw "agr hook $EventName failed (exit $exitCode):`nSTDOUT:`n$text`nSTDERR:`n$errText"
        }
        return ($text | ConvertFrom-Json)
    }
    finally {
        if (Test-Path -LiteralPath $errFile) {
            Remove-Item -LiteralPath $errFile -Force -ErrorAction SilentlyContinue
        }
    }
}

$resolvedWheel = (Resolve-Path -LiteralPath $WheelPath).Path
$repoCheckout = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$fakeWorkerSource = Join-Path $repoCheckout 'tests\fixtures\fake_host_worker.py'
Assert-True (Test-Path -LiteralPath $fakeWorkerSource) "Missing fixture: $fakeWorkerSource"

$baseTemp = [System.IO.Path]::GetTempPath()
$tmpRoot = Join-Path $baseTemp ("agroute-win32-e2e-" + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $tmpRoot -Force | Out-Null
$tmpRoot = (& python -c "import pathlib, sys; print(pathlib.Path(sys.argv[1]).resolve())" $tmpRoot).Trim()

$envNames = @(
    'PATH', 'PYTHONPATH', 'VIRTUAL_ENV',
    'HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA', 'TEMP', 'TMP',
    'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_STATE_HOME', 'XDG_RUNTIME_DIR',
    'CODEX_HOME', 'CLAUDE_CONFIG_DIR', 'CLAUDE_CODE_TMPDIR', 'CLAUDE_ENV_FILE',
    'AGROUTE_STATE_DIR', 'AGROUTE_USER_CONFIG', 'AGROUTE_SPOOL_DIR',
    'AGROUTE_AGY_STATE_DIR', 'AGROUTE_CODEX_STATE_DIR', 'AGROUTE_RUNTIME_DIR',
    'AGROUTE_SESSION_ID', 'ANTHROPIC_DEFAULT_SONNET_MODEL',
    'FAKE_LOG', 'FAKE_STEPS', 'FAKE_STEP_S'
)
$savedEnv = @{}
foreach ($name in $envNames) {
    $savedEnv[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
}

$execProc = $null
$resumedPid = $null
$pushed = $false

try {
    $userHome = Join-Path $tmpRoot 'home'
    $appdata = Join-Path $tmpRoot 'appdata'
    $localAppdata = Join-Path $tmpRoot 'localappdata'
    $isolatedTemp = Join-Path $tmpRoot 'temp'
    $codexHome = Join-Path $tmpRoot 'codex-home'
    $claudeHome = Join-Path $tmpRoot 'claude-home'
    $spoolDir = Join-Path $tmpRoot 'spool'
    $agyState = Join-Path $tmpRoot 'agy-state'
    $fakeBin = Join-Path $tmpRoot 'fake-bin'
    $repo = Join-Path $tmpRoot 'repo'
    $venvDir = Join-Path $tmpRoot 'venv'

    foreach ($dir in @($userHome, $appdata, $localAppdata, $isolatedTemp, $codexHome, $claudeHome, $spoolDir, $agyState, $fakeBin, $repo)) {
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
    }

    # Build isolated venv from system Python before redirecting user/config env vars.
    & python -m venv --system-site-packages $venvDir
    Assert-True ($LASTEXITCODE -eq 0) "Failed to create virtual environment at $venvDir"

    $venvScripts = Join-Path $venvDir 'Scripts'
    $venvPython = Join-Path $venvScripts 'python.exe'
    $agrExe = Join-Path $venvScripts 'agr.exe'

    # Isolate every user/config/state/provider root from the real machine.
    foreach ($clearName in @(
        'PYTHONPATH', 'VIRTUAL_ENV', 'XDG_RUNTIME_DIR',
        'AGROUTE_STATE_DIR', 'AGROUTE_USER_CONFIG', 'AGROUTE_RUNTIME_DIR',
        'AGROUTE_SESSION_ID', 'CLAUDE_ENV_FILE'
    )) {
        Remove-Item -Path "Env:$clearName" -ErrorAction SilentlyContinue
    }
    $env:HOME = $userHome
    $env:USERPROFILE = $userHome
    $env:APPDATA = $appdata
    $env:LOCALAPPDATA = $localAppdata
    $env:TEMP = $isolatedTemp
    $env:TMP = $isolatedTemp
    $env:XDG_CONFIG_HOME = $appdata
    $env:XDG_DATA_HOME = $localAppdata
    $env:XDG_STATE_HOME = $localAppdata
    $env:CODEX_HOME = $codexHome
    $env:CLAUDE_CONFIG_DIR = $claudeHome
    $env:CLAUDE_CODE_TMPDIR = Join-Path $isolatedTemp 'claude-tasks'
    $env:AGROUTE_SPOOL_DIR = $spoolDir
    $env:AGROUTE_AGY_STATE_DIR = $agyState
    $env:AGROUTE_CODEX_STATE_DIR = $codexHome
    $env:ANTHROPIC_DEFAULT_SONNET_MODEL = 'claude-sonnet-4-6'

    & $venvPython -m pip install --quiet --no-deps $resolvedWheel
    Assert-True ($LASTEXITCODE -eq 0) "Failed to install wheel $resolvedWheel"
    Assert-True (Test-Path -LiteralPath $agrExe) "Installed console script missing: $agrExe"
    Assert-True (-not (Test-Path -LiteralPath (Join-Path $venvScripts 'agroute.exe'))) "Unexpected agroute.exe entry point"

    $env:PATH = "$venvScripts;$fakeBin;$($env:PATH)"
    $resolvedAgr = (Get-Command agr).Source
    Assert-True ([string]::Equals($resolvedAgr, $agrExe, [System.StringComparison]::OrdinalIgnoreCase)) `
        "Expected 'agr' on PATH to resolve to $agrExe, got $resolvedAgr"

    # Initialize an isolated Git repository outside the source checkout.
    & git -C $repo init -q
    Assert-True ($LASTEXITCODE -eq 0) "git init failed in $repo"
    New-Item -ItemType Directory -Path (Join-Path $repo '.git\howhard') -Force | Out-Null

    Push-Location -LiteralPath $repo
    $pushed = $true

    # Create an isolated user config file under APPDATA so agr paths proves Windows root resolution.
    $isolatedUserConfig = Join-Path $appdata 'agroute\config.toml'
    Write-Utf8File $isolatedUserConfig "# isolated win32 e2e user config`n"

    # Verify paths stay strictly inside the isolated Windows roots.
    $paths = (Invoke-Agr @('paths', '--json')) | ConvertFrom-Json
    Assert-True (-not [string]::IsNullOrEmpty($paths.user_config_path)) "Expected non-empty user_config_path"
    Assert-True ($paths.user_config_path.StartsWith($appdata, [System.StringComparison]::OrdinalIgnoreCase)) `
        "Expected user_config_path under $appdata, got $($paths.user_config_path)"
    Assert-True ($paths.capture_root.StartsWith($repo, [System.StringComparison]::OrdinalIgnoreCase)) `
        "Expected capture_root under $repo, got $($paths.capture_root)"
    Assert-True ($paths.state_root.StartsWith($repo, [System.StringComparison]::OrdinalIgnoreCase)) `
        "Expected state_root under $repo, got $($paths.state_root)"

    # Seed isolated provider model catalogs.
    Write-Utf8File (Join-Path $codexHome 'models_cache.json') (@{
        models = @(
            @{
                slug = 'gpt-5.4'
                visibility = 'list'
                priority = 1
                default_reasoning_level = 'medium'
                supported_reasoning_levels = @(@{ effort = 'medium' }, @{ effort = 'high' })
            }
        )
    } | ConvertTo-Json -Depth 10)

    Write-Utf8File (Join-Path $claudeHome 'cache\model-catalog\catalog.json') (@{
        version = 2
        catalog = @{
            config = @{
                models = @(
                    @{
                        id = 'claude-sonnet-4-6'
                        short_name = 'Sonnet'
                        section = 'main'
                        quick_select = $true
                        runtime = @{
                            effort_levels = @('medium', 'high')
                            default_effort = 'medium'
                        }
                    }
                )
            }
        }
    } | ConvertTo-Json -Depth 10)

    Write-Utf8File (Join-Path $spoolDir 'agy_models_cache.json') (@{
        format = 'agroute-agy-models-cache-v1'
        fetched_at = 9999999999.0
        candidates = @(
            @{ model = 'gemini-2.5-pro'; effort = 'high'; tier = 'pro' }
        )
    } | ConvertTo-Json -Depth 10)

    # Local usage probe script and project config requiring explicit Win32 DACL-protected approval.
    $probePy = Join-Path $tmpRoot 'usage_probe.py'
    Write-Utf8File $probePy @"
from pathlib import Path
import sys
Path(sys.argv[1]).write_text('probed:' + sys.argv[2], encoding='utf-8')
print('5h limit: 12% used (resets 2099-01-01T05:00:00Z)')
print('7d limit: 8% used (resets 2099-01-07T00:00:00Z)')
"@
    $probeMarker = Join-Path $tmpRoot 'probe-claude.txt'
    $probeCmdJson = (@($venvPython, $probePy, $probeMarker, 'claude') | ConvertTo-Json -Compress)
    Write-Utf8File (Join-Path $repo 'agroute.toml') @"
[agents.claude]
usage_probe_cmd = $probeCmdJson
"@

    $trust = (Invoke-Agr @('config', 'trust', '--no-user-config')) | ConvertFrom-Json
    Assert-True ($trust.status -eq 'approved') "Expected config trust approval, got $($trust.status)"
    Assert-True (Test-Path -LiteralPath (Join-Path $appdata 'agroute\approvals.json')) `
        "Expected approvals.json inside isolated APPDATA"

    # 1. agr usage (ingest, set, probe via Win32 Job Object + LockFileEx, show)
    $codexEventFile = Join-Path $tmpRoot 'codex-usage.jsonl'
    Write-Utf8File $codexEventFile ((@{
        type = 'event_msg'
        payload = @{
            type = 'token_count'
            rate_limits = @{
                primary = @{
                    used_percent = 98.0
                    window_minutes = 300
                    resets_at = '2099-01-01T05:00:00Z'
                }
            }
        }
    } | ConvertTo-Json -Depth 10 -Compress) + "`n")

    $null = Invoke-Agr @('usage', 'ingest', '--agent', 'codex', '--file', $codexEventFile, '--no-user-config', '--json')
    $null = Invoke-Agr @(
        'usage', 'set', '--agent', 'agy',
        '--session-used-pct', '15', '--session-reset-at', '2099-01-01T05:00:00Z',
        '--weekly-used-pct', '10', '--weekly-reset-at', '2099-01-07T00:00:00Z',
        '--no-user-config', '--json'
    )
    $probed = (Invoke-Agr @('usage', 'probe', '--agent', 'claude', '--no-user-config', '--json')) | ConvertFrom-Json
    Assert-True (Test-Path -LiteralPath $probeMarker) "Claude usage probe did not execute"
    Assert-True ((Get-Content -LiteralPath $probeMarker -Raw) -eq 'probed:claude') "Unexpected probe marker content"
    $usageShow = (Invoke-Agr @('usage', 'show', '--no-user-config', '--json')) | ConvertFrom-Json
    Assert-True ($null -ne $usageShow.agents.claude -and $null -ne $usageShow.agents.agy -and $null -ne $usageShow.agents.codex) `
        "usage show missing expected agents"

    # 2. agr candidates (exhausted codex filtered out; agy & claude eligible)
    $candidatesFile = Join-Path $tmpRoot 'candidates.json'
    $cands = (Invoke-Agr @('candidates', '--host', 'agy', '--output', $candidatesFile, '--no-user-config', '--json')) | ConvertFrom-Json
    $models = @($cands.candidates | ForEach-Object { $_.model })
    Assert-True ($models -contains 'agy/gemini-2.5-pro') "Missing agy/gemini-2.5-pro in candidates"
    Assert-True ($models -contains 'claude/claude-sonnet-4-6') "Missing claude/claude-sonnet-4-6 in candidates"
    Assert-True (-not ($models | Where-Object { $_ -like 'codex/*' })) "Exhausted codex model should be excluded"

    # 3. agr plan (CLI route + native Claude route with session_id)
    $cliDecisionFile = Join-Path $tmpRoot 'decision-cli.json'
    $cliDecisionId = '1' * 64
    Write-Utf8File $cliDecisionFile (@{
        decision_id = $cliDecisionId
        chosen = @{ model = 'claude/claude-sonnet-4-6'; effort = 'high' }
        cap_met = $true
        needs_review = $false
    } | ConvertTo-Json -Depth 10)
    $planCli = (Invoke-Agr @(
        'plan', '--host', 'agy', '--decision', $cliDecisionFile,
        '--prompt', 'win32 e2e initial task', '--no-user-config', '--json'
    )) | ConvertFrom-Json
    Assert-True ($planCli.execution_mode -eq 'cli') "Expected cli execution_mode"
    $cliRouteId = $planCli.route_id

    $nativeDecisionFile = Join-Path $tmpRoot 'decision-native.json'
    $nativeDecisionId = '2' * 64
    Write-Utf8File $nativeDecisionFile (@{
        decision_id = $nativeDecisionId
        chosen = @{ model = 'claude/claude-sonnet-4-6'; effort = 'high' }
        cap_met = $true
        needs_review = $false
    } | ConvertTo-Json -Depth 10)
    $planNative = (Invoke-Agr @(
        'plan', '--host', 'claude', '--decision', $nativeDecisionFile,
        '--prompt', 'win32 e2e native hook task', '--session-id', 'win-e2e-sess-1',
        '--no-user-config', '--json'
    )) | ConvertFrom-Json
    Assert-True ($planNative.execution_mode -eq 'native') "Expected native execution_mode"
    $nativeRouteId = $planNative.route_id

    # 4. agr exec + agr send (live Win32 Named Pipe steer AND detached --resume after turn exit)
    $workerDir = Join-Path $tmpRoot 'worker-fixtures'
    New-Item -ItemType Directory -Path $workerDir -Force | Out-Null
    Copy-Item -LiteralPath $fakeWorkerSource -Destination (Join-Path $workerDir 'fake_host_worker.py')
    $claudeRunner = Join-Path $fakeBin 'claude_runner.py'
    $workerDirEscaped = $workerDir.Replace('\', '\\')
    Write-Utf8File $claudeRunner @"
import sys
sys.path.insert(0, '$workerDirEscaped')
import fake_host_worker
raise SystemExit(fake_host_worker.main('claude'))
"@
    $claudeCmd = Join-Path $fakeBin 'claude.cmd'
    Write-Utf8File $claudeCmd "@echo off`r`n`"$venvPython`" `"$claudeRunner`" %*`r`n"

    $fakeLog = Join-Path $tmpRoot 'worker.jsonl'
    $env:FAKE_LOG = $fakeLog
    $env:FAKE_STEPS = '25'
    $env:FAKE_STEP_S = '0.2'

    $emptyStdin = Join-Path $tmpRoot 'empty-stdin.txt'
    Write-Utf8File $emptyStdin ''
    $execStdout = Join-Path $tmpRoot 'exec-stdout.log'
    $execStderr = Join-Path $tmpRoot 'exec-stderr.log'
    $execOutJsonl = Join-Path $tmpRoot 'exec-output.jsonl'

    $execProc = Start-Process -FilePath $agrExe `
        -ArgumentList @('exec', $cliRouteId, '--no-user-config', '--output-file', $execOutJsonl) `
        -WorkingDirectory $repo `
        -RedirectStandardInput $emptyStdin `
        -RedirectStandardOutput $execStdout `
        -RedirectStandardError $execStderr `
        -NoNewWindow -PassThru

    $metaPath = Join-Path $paths.state_root "exec\$cliRouteId.json"
    $deadline = [DateTime]::UtcNow.AddSeconds(20)
    $startedTurn = $false
    while ([DateTime]::UtcNow -lt $deadline) {
        if ($execProc.HasExited) {
            $errText = if (Test-Path -LiteralPath $execStderr) { Get-Content -LiteralPath $execStderr -Raw } else { '' }
            throw "agr exec exited prematurely with code $($execProc.ExitCode): $errText"
        }
        if ((Test-Path -LiteralPath $metaPath) -and (Test-Path -LiteralPath $fakeLog)) {
            $logText = Get-Content -LiteralPath $fakeLog -Raw
            if ($logText -and $logText.Contains('"turn_started"')) {
                $startedTurn = $true
                break
            }
        }
        Start-Sleep -Milliseconds 50
    }
    Assert-True $startedTurn "Timed out waiting for agr exec worker to start turn"

    $meta = (Get-Content -LiteralPath $metaPath -Raw) | ConvertFrom-Json
    Assert-True ($meta.steerable -eq $true) "Expected steerable exec channel on Windows"
    Assert-True ($meta.socket.StartsWith('\\.\pipe\agroute-')) "Expected Win32 Named Pipe socket, got $($meta.socket)"
    Assert-True ($meta.exec_process.pid -gt 0 -and -not [string]::IsNullOrEmpty($meta.exec_process.start_token) -and -not [string]::IsNullOrEmpty($meta.exec_process.boot_id)) `
        "Expected real Win32 exec_process identity"

    # Live steer over the owner-verified Win32 Named Pipe.
    $liveSend = (Invoke-Agr @('send', $cliRouteId, 'live followup over named pipe', '--no-user-config')) | ConvertFrom-Json
    Assert-True ($liveSend.mode -eq 'live') "Expected live send mode, got $($liveSend.mode)"
    Assert-True ($liveSend.delivery -eq 'stdin' -and $liveSend.protocol -eq 'claude-stream-json') `
        "Expected claude-stream-json stdin delivery on live Named Pipe send"

    Assert-True ($execProc.WaitForExit(20000)) "Timed out waiting for first agr exec turn to exit"
    Assert-True ($execProc.ExitCode -eq 0) "First agr exec exited with $($execProc.ExitCode)"

    # Detached --resume after turn completion.
    $env:FAKE_STEPS = '1'
    $env:FAKE_STEP_S = '0.05'
    $resumedSend = (Invoke-Agr @('send', $cliRouteId, 'resumed turn after exit', '--no-user-config')) | ConvertFrom-Json
    Assert-True ($resumedSend.mode -eq 'resumed') "Expected resumed send mode, got $($resumedSend.mode)"
    $resumedPid = [int]$resumedSend.exec_pid
    Assert-True ($resumedPid -gt 0) "Expected positive resumed exec_pid"

    $resumeDeadline = [DateTime]::UtcNow.AddSeconds(20)
    $resumeLogged = $false
    while ([DateTime]::UtcNow -lt $resumeDeadline) {
        $logText = if (Test-Path -LiteralPath $fakeLog) { Get-Content -LiteralPath $fakeLog -Raw } else { '' }
        $procAlive = $null -ne (Get-Process -Id $resumedPid -ErrorAction SilentlyContinue)
        if ($logText -and $logText.Contains('resumed turn after exit') -and (-not $procAlive)) {
            $resumeLogged = $true
            break
        }
        Start-Sleep -Milliseconds 50
    }
    Assert-True $resumeLogged "Timed out waiting for resumed agr exec turn to complete"

    $fullWorkerLog = Get-Content -LiteralPath $fakeLog -Raw
    Assert-True ($fullWorkerLog.Contains('win32 e2e initial task')) "Worker log missing initial prompt"
    Assert-True ($fullWorkerLog.Contains('live followup over named pipe')) "Worker log missing live Named Pipe message"
    Assert-True ($fullWorkerLog.Contains('resumed turn after exit')) "Worker log missing resumed turn message"

    # 5. Session hooks through installed agr.exe
    $claudeEnvFile = Join-Path $tmpRoot 'claude.env'
    $env:CLAUDE_ENV_FILE = $claudeEnvFile
    $null = Invoke-AgrHook -EventName 'session-start' -HostName 'claude' -Payload @{
        session_id = 'win-e2e-sess-1'
        cwd = $repo
    }
    Assert-True (Test-Path -LiteralPath $claudeEnvFile) "session-start did not write CLAUDE_ENV_FILE"
    $envBytes = [System.IO.File]::ReadAllBytes($claudeEnvFile)
    $envText = [System.Text.Encoding]::UTF8.GetString($envBytes)
    Assert-True ($envText.Contains('AGROUTE_SESSION_ID=win-e2e-sess-1')) "CLAUDE_ENV_FILE missing session export"
    Assert-True (-not $envText.Contains("`r")) "CLAUDE_ENV_FILE must use LF-only line endings"

    $null = Invoke-AgrHook -EventName 'post-tool' -HostName 'claude' -Payload @{
        session_id = 'win-e2e-sess-1'
        cwd = $repo
        tool_name = 'Agent'
        tool_input = @{
            prompt = "run task`n`nagroute-route: $nativeRouteId"
            run_in_background = $true
        }
        tool_response = @{
            agentId = 'agent-win-1'
            status = 'async_launched'
        }
    }
    $null = Invoke-AgrHook -EventName 'subagent-start' -HostName 'claude' -Payload @{
        session_id = 'win-e2e-sess-1'
        cwd = $repo
        agent_id = 'agent-win-1'
    }
    $stopOut = Invoke-AgrHook -EventName 'stop' -HostName 'claude' -Payload @{
        session_id = 'win-e2e-sess-1'
        cwd = $repo
        stop_hook_active = $false
    }
    Assert-True ($stopOut.decision -eq 'block') "Expected stop hook to remind about open route"
    Assert-True ($stopOut.reason.Contains($nativeRouteId)) "Stop reminder missing native route id"
    Assert-True ($stopOut.reason.Contains('launch linked')) "Stop reminder did not reflect linked native launch"
    Assert-True ($stopOut.reason.Contains('Push-Location -LiteralPath')) "Expected PowerShell Stop reminder on Windows"

    $null = Invoke-AgrHook -EventName 'subagent-stop' -HostName 'claude' -Payload @{
        session_id = 'win-e2e-sess-1'
        cwd = $repo
        agent_id = 'agent-win-1'
    }
    $null = Invoke-AgrHook -EventName 'session-end' -HostName 'claude' -Payload @{
        session_id = 'win-e2e-sess-1'
        cwd = $repo
    }

    # 6. agr close with supported howhard observation receipt + cancelled native route
    $obsId = 'win32-e2e-cli-obs'
    Write-Utf8File (Join-Path $repo '.git\howhard\pending.jsonl') ((@{
        id = $obsId
        decision_id = $null
        observed_at = '2099-01-01T00:10:00+00:00'
        outcome = 'clean'
        model = 'claude/claude-sonnet-4-6'
        effort = 'high'
        tokens = 12345
        seconds = 3.2
        cost_usd = 0.04
        credit_usd = 0.40
        note = 'Verified on native Windows installed wheel'
    } | ConvertTo-Json -Depth 10 -Compress) + "`n")

    $closedCli = (Invoke-Agr @('close', $cliRouteId, '--obs', $obsId, '--no-user-config', '--json')) | ConvertFrom-Json
    Assert-True ($closedCli.close_status -eq 'done') "Expected cli close_status=done"
    Assert-True ($closedCli.linked_execution_id -eq $obsId) "Expected linked_execution_id=$obsId"

    $closedNative = (Invoke-Agr @('close', $nativeRouteId, '--status', 'cancelled', '--note', 'win32 e2e done', '--no-user-config', '--json')) | ConvertFrom-Json
    Assert-True ($closedNative.close_status -eq 'cancelled') "Expected native close_status=cancelled"

    # 7. agr list & agr show
    $listed = (Invoke-Agr @('list', '--no-user-config', '--json')) | ConvertFrom-Json
    Assert-True (@($listed.routes).Count -eq 2) "Expected 2 recorded routes, got $(@($listed.routes).Count)"
    $listText = Invoke-Agr @('list', '--no-user-config')
    Assert-True ($listText.Contains($cliRouteId) -and $listText.Contains($nativeRouteId)) "Plain agr list missing routes"

    $shownCli = (Invoke-Agr @('show', $cliRouteId, '--no-user-config', '--json')) | ConvertFrom-Json
    Assert-True ($shownCli.route_status -eq 'done') "Expected route_status=done"
    Assert-True ($shownCli.outcome -eq 'clean') "Expected linked outcome=clean, got $($shownCli.outcome)"
    Assert-True ($shownCli.outcome_source -eq 'linked_raw') "Expected outcome_source=linked_raw"
    Assert-True ($shownCli.worker_process.pid -gt 0 -and -not [string]::IsNullOrEmpty($shownCli.worker_process.start_token) -and -not [string]::IsNullOrEmpty($shownCli.worker_process.boot_id)) `
        "Expected real Win32 worker_process identity in agr show"

    Write-Output "Verified installed Windows wheel E2E workflow in PowerShell ($cliRouteId, $nativeRouteId)"
}
finally {
    if ($execProc -and -not $execProc.HasExited) {
        try { $execProc.Kill() } catch {}
        try { $execProc.WaitForExit(5000) | Out-Null } catch {}
    }
    if ($resumedPid) {
        $p = Get-Process -Id $resumedPid -ErrorAction SilentlyContinue
        if ($p) {
            try { Stop-Process -Id $resumedPid -Force -ErrorAction SilentlyContinue } catch {}
        }
    }
    if ($pushed) {
        Pop-Location
    }
    foreach ($name in $envNames) {
        if ($null -eq $savedEnv[$name]) {
            Remove-Item -Path "Env:$name" -ErrorAction SilentlyContinue
        }
        else {
            [Environment]::SetEnvironmentVariable($name, $savedEnv[$name], 'Process')
        }
    }
    for ($attempt = 0; $attempt -lt 10; $attempt++) {
        if (-not (Test-Path -LiteralPath $tmpRoot)) {
            break
        }
        try {
            Remove-Item -LiteralPath $tmpRoot -Recurse -Force -ErrorAction Stop
        }
        catch {
            Start-Sleep -Milliseconds 200
        }
    }
    if (Test-Path -LiteralPath $tmpRoot) {
        throw "Failed to clean up temporary E2E directory: $tmpRoot"
    }
}
