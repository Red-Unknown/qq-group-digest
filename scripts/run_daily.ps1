<#
.SYNOPSIS
PowerShell 5.1 wrapper for qq_digest.cli with UTF-8, PYTHONPATH, and zero-bytecode setup.

.DESCRIPTION
Configures UTF-8 console/Python I/O, prepends src/ to PYTHONPATH, disables __pycache__
generation, and forwards all arguments to `python -B -m qq_digest.cli`.
When invoked without arguments, defaults to `run --since-cursor`.
Pass `--help` or `-h` (or `<subcommand> --help`) to view qq-digest CLI help.

.PARAMETER CliArgs
Arguments forwarded directly to `qq_digest.cli` (default: `run --since-cursor`).
Pass `-Help` or `-?` to display this wrapper script's PowerShell help.

.EXAMPLE
.\scripts\run_daily.ps1 --help

.EXAMPLE
.\scripts\run_daily.ps1 doctor --json

.EXAMPLE
.\scripts\run_daily.ps1 preview --hours 24 --no-ai

.EXAMPLE
.\scripts\run_daily.ps1 run --since-cursor
#>
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$CliArgs
)

if ($null -ne $CliArgs -and $CliArgs.Count -eq 1 -and ($CliArgs[0] -ieq "-Help" -or $CliArgs[0] -eq "-?")) {
    Get-Help $MyInvocation.MyCommand.Path -Detailed
    exit 0
}

$ErrorActionPreference = "Stop"

$env:PYTHONDONTWRITEBYTECODE = "1"
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

try {
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
} catch {
}

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ProjectRoot = Split-Path -Parent $ScriptDir
$SrcDir = Join-Path $ProjectRoot "src"

if ([string]::IsNullOrWhiteSpace($env:PYTHONPATH)) {
    $env:PYTHONPATH = $SrcDir
} else {
    $parts = $env:PYTHONPATH -split ";"
    if ($parts -notcontains $SrcDir) {
        $env:PYTHONPATH = "$SrcDir;$($env:PYTHONPATH)"
    }
}

function Resolve-PythonExe {
    if (-not [string]::IsNullOrWhiteSpace($env:QQ_DIGEST_PYTHON) -and (Test-Path -LiteralPath $env:QQ_DIGEST_PYTHON)) {
        return $env:QQ_DIGEST_PYTHON
    }
    $candidates = Get-Command python.exe -All -ErrorAction SilentlyContinue | Where-Object {
        $_.Source -and ($_.Source -notlike "*\WindowsApps\python.exe")
    }
    $first = $candidates | Select-Object -First 1
    if ($null -ne $first) {
        return $first.Source
    }
    $pyLauncher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($null -ne $pyLauncher) {
        $resolved = (& $pyLauncher.Source -3 -c "import sys; print(sys.executable)" 2>$null | Select-Object -First 1).Trim()
        if ($LASTEXITCODE -eq 0 -and -not [string]::IsNullOrWhiteSpace($resolved) -and (Test-Path -LiteralPath $resolved)) {
            return $resolved
        }
    }
    throw "No usable python.exe found. Install Python 3.11+ on PATH or set QQ_DIGEST_PYTHON."
}

$PythonExe = Resolve-PythonExe

$ForwardArgs = @()
if ($null -ne $CliArgs -and $CliArgs.Count -gt 0) {
    $ForwardArgs = $CliArgs
} else {
    $ForwardArgs = @("run", "--since-cursor")
}

& $PythonExe -B -m qq_digest.cli @ForwardArgs
exit $LASTEXITCODE
