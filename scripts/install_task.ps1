<#
.SYNOPSIS
Install, verify, or uninstall Windows integration for qq-group-digest without UAC.

.DESCRIPTION
Registers the HKCU qqdigest:// URI protocol handler, creates or updates the daily
Windows Scheduled Task (default 21:00 local time running pythonw.exe -B run_daily.pyw),
and creates the two Desktop shortcuts (reader and manual generator).

.PARAMETER Uninstall
Remove the scheduled task, HKCU protocol handler, and Desktop shortcuts.

.PARAMETER Verify
Check that the protocol handler, scheduled task, and Desktop shortcuts are configured.

.PARAMETER DailyTime
Daily local trigger time in HH:mm format (default: 21:00).

.PARAMETER TaskName
Windows Scheduled Task name (default: QQGroupDailyDigest).

.PARAMETER ProtocolScheme
Custom URI protocol scheme name (default: qqdigest).

.PARAMETER PythonwPath
Path to pythonw.exe used for headless execution.

.PARAMETER DesktopDir
Override Desktop directory for shortcuts (defaults to current user's Desktop).

.PARAMETER RegistryClassesRoot
Registry root for the URI protocol key (default: HKCU:\Software\Classes).

.PARAMETER Help
Show detailed script help and exit without modifying the system.

.EXAMPLE
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\install_task.ps1

.EXAMPLE
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\install_task.ps1 -Verify

.EXAMPLE
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\install_task.ps1 -Uninstall
#>
param(
    [switch]$Uninstall,
    [switch]$Verify,
    [string]$DailyTime = "21:00",
    [string]$TaskName = "QQGroupDailyDigest",
    [string]$ProtocolScheme = "qqdigest",
    [string]$PythonwPath = "",
    [string]$DesktopDir = "",
    [string]$RegistryClassesRoot = "HKCU:\Software\Classes",
    [switch]$Help
)

if ($Help) {
    Get-Help $MyInvocation.MyCommand.Path -Detailed
    exit 0
}

$ErrorActionPreference = "Stop"
$env:PYTHONDONTWRITEBYTECODE = "1"
$env:PYTHONUTF8 = "1"

try {
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
} catch {
}

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ProjectRoot = Split-Path -Parent $ScriptDir
$OpenDigestPyw = Join-Path $ScriptDir "open_digest.pyw"
$RunDailyPyw = Join-Path $ScriptDir "run_daily.pyw"

if ([string]::IsNullOrWhiteSpace($DesktopDir)) {
    $DesktopDir = [Environment]::GetFolderPath("Desktop")
}

# Build Chinese names via Unicode codepoints so PS 5.1 (CP936) handles UTF-8 no-BOM cleanly.
$ReadShortcutName = ([string][char]0x4ECA + [char]0x65E5 + "QQ" + [char]0x7FA4 + [char]0x65E5 + [char]0x62A5 + ".lnk")
$RunShortcutName = ([string][char]0x7ACB + [char]0x5373 + [char]0x751F + [char]0x6210 + "QQ" + [char]0x7FA4 + [char]0x65E5 + [char]0x62A5 + ".lnk")
$ReadShortcutDesc = ([string][char]0x6253 + [char]0x5F00 + [char]0x4ECA + [char]0x65E5 + "QQ" + [char]0x7FA4 + [char]0x65E5 + [char]0x62A5)
$RunShortcutDesc = ([string][char]0x7ACB + [char]0x5373 + [char]0x751F + [char]0x6210 + [char]0x4ECA + [char]0x65E5 + "QQ" + [char]0x7FA4 + [char]0x65E5 + [char]0x62A5)

$ReadShortcutPath = Join-Path $DesktopDir $ReadShortcutName
$RunShortcutPath = Join-Path $DesktopDir $RunShortcutName
$ProtocolRegPath = Join-Path $RegistryClassesRoot $ProtocolScheme

function Resolve-PythonwPath {
    param([string]$ExplicitPath = "")
    if (-not [string]::IsNullOrWhiteSpace($ExplicitPath)) {
        if (Test-Path -LiteralPath $ExplicitPath) {
            return $ExplicitPath
        }
        throw "pythonw.exe not found at explicit path: $ExplicitPath"
    }
    if (-not [string]::IsNullOrWhiteSpace($env:QQ_DIGEST_PYTHONW) -and (Test-Path -LiteralPath $env:QQ_DIGEST_PYTHONW)) {
        return $env:QQ_DIGEST_PYTHONW
    }
    if (-not [string]::IsNullOrWhiteSpace($env:QQ_DIGEST_PYTHON) -and (Test-Path -LiteralPath $env:QQ_DIGEST_PYTHON)) {
        $sibling = Join-Path (Split-Path -Parent $env:QQ_DIGEST_PYTHON) "pythonw.exe"
        if (Test-Path -LiteralPath $sibling) {
            return $sibling
        }
    }
    $candidates = Get-Command pythonw.exe -All -ErrorAction SilentlyContinue | Where-Object {
        $_.Source -and ($_.Source -notlike "*\WindowsApps\pythonw.exe")
    }
    $first = $candidates | Select-Object -First 1
    if ($null -ne $first) {
        return $first.Source
    }
    $pyLauncher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($null -ne $pyLauncher) {
        $resolved = (& $pyLauncher.Source -3 -c "import sys, pathlib; p = pathlib.Path(sys.executable).with_name('pythonw.exe'); print(p if p.is_file() else '')" 2>$null | Select-Object -First 1).Trim()
        if ($LASTEXITCODE -eq 0 -and -not [string]::IsNullOrWhiteSpace($resolved) -and (Test-Path -LiteralPath $resolved)) {
            return $resolved
        }
    }
    throw "No usable pythonw.exe found. Install Python 3.11+ on PATH, pass -PythonwPath, or set QQ_DIGEST_PYTHONW."
}

$PythonwPath = Resolve-PythonwPath -ExplicitPath $PythonwPath

function Remove-InstalledArtifacts {
    $existingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($null -ne $existingTask) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Output "[REMOVED] ScheduledTask: $TaskName"
    } else {
        Write-Output "[OK] ScheduledTask absent: $TaskName"
    }

    if (Test-Path -LiteralPath $ProtocolRegPath) {
        Remove-Item -LiteralPath $ProtocolRegPath -Recurse -Force
        Write-Output "[REMOVED] Protocol handler: $ProtocolRegPath"
    } else {
        Write-Output "[OK] Protocol handler absent: $ProtocolRegPath"
    }

    foreach ($lnk in @($ReadShortcutPath, $RunShortcutPath)) {
        if (Test-Path -LiteralPath $lnk) {
            Remove-Item -LiteralPath $lnk -Force
            Write-Output "[REMOVED] Shortcut: $lnk"
        } else {
            Write-Output "[OK] Shortcut absent: $lnk"
        }
    }
}

function Test-InstalledArtifacts {
    $failures = 0

    $cmdKeyPath = Join-Path $ProtocolRegPath "shell\open\command"
    if (-not (Test-Path -LiteralPath $ProtocolRegPath)) {
        Write-Output "[FAIL] Protocol key missing: $ProtocolRegPath"
        $failures++
    } elseif (-not (Test-Path -LiteralPath $cmdKeyPath)) {
        Write-Output "[FAIL] Protocol command key missing: $cmdKeyPath"
        $failures++
    } else {
        $rootProps = Get-ItemProperty -LiteralPath $ProtocolRegPath
        $cmdProps = Get-ItemProperty -LiteralPath $cmdKeyPath
        $cmdValue = [string]$cmdProps.'(default)'
        $hasUrlProtocol = $null -ne $rootProps.PSObject.Properties['URL Protocol']
        if ($hasUrlProtocol -and $cmdValue -like "*open_digest.pyw*" -and $cmdValue -like "*%1*") {
            Write-Output "[PASS] Protocol ${ProtocolScheme}:// -> $cmdValue"
        } else {
            Write-Output "[FAIL] Protocol handler misconfigured: $cmdValue"
            $failures++
        }
    }

    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($null -eq $task) {
        Write-Output "[FAIL] ScheduledTask missing: $TaskName"
        $failures++
    } else {
        $act = $task.Actions | Select-Object -First 1
        $cfg = $task.Settings
        $actOk = ($null -ne $act) -and ($act.Execute -ieq $PythonwPath) -and ($act.Arguments -like "*run_daily.pyw*")
        $cfgOk = ($cfg.StartWhenAvailable -eq $true) -and ($cfg.DisallowStartIfOnBatteries -eq $false) -and ($cfg.StopIfGoingOnBatteries -eq $false)
        $stateOk = ($task.State -ne "Disabled")
        if ($actOk -and $cfgOk -and $stateOk) {
            Write-Output "[PASS] ScheduledTask $TaskName ($($task.State), Limit=$($cfg.ExecutionTimeLimit), Daily=$DailyTime)"
        } else {
            Write-Output "[FAIL] ScheduledTask $TaskName settings mismatch (State=$($task.State), StartWhenAvailable=$($cfg.StartWhenAvailable), DisallowBatteries=$($cfg.DisallowStartIfOnBatteries), StopBatteries=$($cfg.StopIfGoingOnBatteries))"
            $failures++
        }
    }

    $ws = New-Object -ComObject WScript.Shell
    if (Test-Path -LiteralPath $ReadShortcutPath) {
        $sc1 = $ws.CreateShortcut($ReadShortcutPath)
        if ($sc1.TargetPath -ieq $PythonwPath -and $sc1.Arguments -like "*open_digest.pyw*") {
            Write-Output "[PASS] Shortcut $ReadShortcutPath -> $($sc1.TargetPath)"
        } else {
            Write-Output "[FAIL] Shortcut target mismatch: $($sc1.TargetPath)"
            $failures++
        }
    } else {
        Write-Output "[FAIL] Missing shortcut: $ReadShortcutPath"
        $failures++
    }

    if (Test-Path -LiteralPath $RunShortcutPath) {
        $sc2 = $ws.CreateShortcut($RunShortcutPath)
        if (($sc2.TargetPath -ieq $PythonwPath) -and ($sc2.Arguments -like "*run_daily.pyw*")) {
            Write-Output "[PASS] Shortcut $RunShortcutPath -> $($sc2.TargetPath) $($sc2.Arguments)"
        } else {
            Write-Output "[FAIL] Shortcut command mismatch: $($sc2.TargetPath) $($sc2.Arguments)"
            $failures++
        }
    } else {
        Write-Output "[FAIL] Missing shortcut: $RunShortcutPath"
        $failures++
    }

    if ($failures -gt 0) {
        exit 1
    }
    exit 0
}

function Install-AllArtifacts {
    if (-not (Test-Path -LiteralPath $PythonwPath)) {
        $fallback = Get-Command pythonw.exe -ErrorAction SilentlyContinue
        if ($null -ne $fallback) {
            $PythonwPath = $fallback.Source
        } else {
            throw "pythonw.exe not found at $PythonwPath"
        }
    }

    if (-not (Test-Path -LiteralPath $OpenDigestPyw)) {
        throw "Missing script: $OpenDigestPyw"
    }
    if (-not (Test-Path -LiteralPath $RunDailyPyw)) {
        throw "Missing script: $RunDailyPyw"
    }

    # 1. Register HKCU URI protocol handler (zero UAC)
    $defaultIconPath = Join-Path $ProtocolRegPath "DefaultIcon"
    $cmdRegPath = Join-Path $ProtocolRegPath "shell\open\command"
    New-Item -Path $ProtocolRegPath -Force | Out-Null
    Set-ItemProperty -LiteralPath $ProtocolRegPath -Name "(Default)" -Value "URL:$ProtocolScheme"
    New-ItemProperty -LiteralPath $ProtocolRegPath -Name "URL Protocol" -Value "" -PropertyType String -Force | Out-Null

    New-Item -Path $defaultIconPath -Force | Out-Null
    Set-ItemProperty -LiteralPath $defaultIconPath -Name "(Default)" -Value "`"$PythonwPath`",0"

    New-Item -Path $cmdRegPath -Force | Out-Null
    $openCommand = "`"$PythonwPath`" -B `"$OpenDigestPyw`" `"%1`""
    Set-ItemProperty -LiteralPath $cmdRegPath -Name "(Default)" -Value $openCommand
    Write-Output "[OK] Registered HKCU protocol ${ProtocolScheme}://"

    # 2. Register daily Windows Scheduled Task (21:00 local time, headless pythonw -B)
    $action = New-ScheduledTaskAction `
        -Execute $PythonwPath `
        -Argument "-B `"$RunDailyPyw`"" `
        -WorkingDirectory $ProjectRoot
    $trigger = New-ScheduledTaskTrigger -Daily -At $DailyTime
    $settings = New-ScheduledTaskSettingsSet `
        -StartWhenAvailable `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit (New-TimeSpan -Minutes 20) `
        -MultipleInstances IgnoreNew
    $principal = New-ScheduledTaskPrincipal `
        -UserId $env:USERNAME `
        -LogonType Interactive `
        -RunLevel Limited

    Register-ScheduledTask `
        -TaskName $TaskName `
        -Action $action `
        -Trigger $trigger `
        -Settings $settings `
        -Principal $principal `
        -Description "Daily illustrated QQ group digest generator" `
        -Force | Out-Null
    Write-Output "[OK] Registered ScheduledTask $TaskName at $DailyTime"

    # 3. Create Desktop shortcuts
    if (-not (Test-Path -LiteralPath $DesktopDir)) {
        New-Item -ItemType Directory -Path $DesktopDir -Force | Out-Null
    }
    $ws = New-Object -ComObject WScript.Shell

    $scRead = $ws.CreateShortcut($ReadShortcutPath)
    $scRead.TargetPath = $PythonwPath
    $scRead.Arguments = "-B `"$OpenDigestPyw`""
    $scRead.WorkingDirectory = $ProjectRoot
    $scRead.WindowStyle = 7
    $scRead.Description = $ReadShortcutDesc
    $scRead.IconLocation = (Join-Path $ProjectRoot 'templates\art\postcat.ico') + ',0'
    $scRead.Save()
    Write-Output "[OK] Created Desktop shortcut: $ReadShortcutPath"

    $scRun = $ws.CreateShortcut($RunShortcutPath)
    $scRun.TargetPath = $PythonwPath
    $scRun.Arguments = "-B `"$RunDailyPyw`""
    $scRun.WorkingDirectory = $ProjectRoot
    $scRun.WindowStyle = 7
    $scRun.Description = $RunShortcutDesc
    $scRun.Save()
    Write-Output "[OK] Created Desktop shortcut: $RunShortcutPath"
}

if ($Uninstall) {
    Remove-InstalledArtifacts
    exit 0
}

if ($Verify) {
    Test-InstalledArtifacts
}

Install-AllArtifacts
Test-InstalledArtifacts
