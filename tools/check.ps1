[CmdletBinding()]
param([switch]$Integration)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $python)) {
    throw "Project environment is missing. Run uv sync --locked first."
}

function Invoke-Check {
    param([string]$Name, [string]$Executable, [string[]]$Arguments)
    Write-Host "`n$Name"
    & $Executable @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Name failed (exit $LASTEXITCODE)." }
}

function New-TestSecret {
    [Convert]::ToHexString(
        [Security.Cryptography.RandomNumberGenerator]::GetBytes(32)
    ).ToLowerInvariant()
}

Push-Location $root
try {
    Invoke-Check "Python lint" $python @("-m", "ruff", "check", ".")
    Invoke-Check "Python formatting" $python @("-m", "ruff", "format", "--check", ".")
    Invoke-Check "Python types" $python @("-m", "mypy", "src")
    Invoke-Check "Offline regression" $python @(
        "-m", "pytest", "-m", "not integration and not live", "--disable-socket", "-q"
    )
    Invoke-Check "Frontend types" "npm" @("run", "typecheck")
    Invoke-Check "Frontend build" "npm" @("run", "build")

    if ($Integration) {
        $names = @(
            "POSTGRES_PASSWORD", "SUBSEA_DB_PORT", "SUBSEA_DB_ADMIN_PASSWORD",
            "SUBSEA_DB_APP_PASSWORD", "SUBSEA_DB_TOOL_PASSWORD",
            "SUBSEA_DB_CHECKPOINT_PASSWORD", "SUBSEA_OPERATOR_PASSWORD",
            "SUBSEA_RUNTIME_DIR", "SUBSEA_TELEMETRY_ENABLED",
            "SUBSEA_LANGFUSE_ENABLED", "SUBSEA_TRACE_CONTENT"
        )
        $previous = @{}
        foreach ($name in $names) {
            $previous[$name] = [Environment]::GetEnvironmentVariable($name, "Process")
        }
        $container = "subsea-regression-" + [Guid]::NewGuid().ToString("N")
        $runtime = Join-Path ([IO.Path]::GetTempPath()) $container
        $started = $false
        $runtimeCreated = $false
        try {
            $env:POSTGRES_PASSWORD = New-TestSecret
            $env:SUBSEA_DB_ADMIN_PASSWORD = $env:POSTGRES_PASSWORD
            $env:SUBSEA_DB_APP_PASSWORD = New-TestSecret
            $env:SUBSEA_DB_TOOL_PASSWORD = New-TestSecret
            $env:SUBSEA_DB_CHECKPOINT_PASSWORD = New-TestSecret
            $env:SUBSEA_OPERATOR_PASSWORD = New-TestSecret
            $env:SUBSEA_RUNTIME_DIR = $runtime
            $env:SUBSEA_TELEMETRY_ENABLED = "0"
            $env:SUBSEA_LANGFUSE_ENABLED = "0"
            $env:SUBSEA_TRACE_CONTENT = "0"
            New-Item -ItemType Directory -Path $runtime | Out-Null
            $runtimeCreated = $true
            Invoke-Check "Isolated PostgreSQL" "docker" @(
                "run", "--detach", "--rm", "--pull=never", "--name", $container,
                "--publish", "127.0.0.1::5432",
                "--env", "POSTGRES_USER=subsea_admin", "--env", "POSTGRES_DB=subsea",
                "--env", "POSTGRES_PASSWORD",
                "postgres@sha256:ca0bd484cb98bf4b24eb1010e73fb3fcbd6714d240fbc1a10eea5b7dbecb641d"
            )
            $started = $true
            $binding = & docker port $container "5432/tcp"
            if ($LASTEXITCODE -ne 0 -or $binding -notmatch '^127\.0\.0\.1:(\d+)$') {
                throw "Could not resolve the isolated PostgreSQL port."
            }
            $env:SUBSEA_DB_PORT = $Matches[1]
            $ready = $false
            for ($attempt = 0; $attempt -lt 60; $attempt++) {
                & docker exec $container pg_isready -U subsea_admin -d subsea *> $null
                if ($LASTEXITCODE -eq 0) { $ready = $true; break }
                Start-Sleep -Seconds 1
            }
            if (-not $ready) { throw "Isolated PostgreSQL did not become ready." }
            Invoke-Check "Test database migrations" $python @("-m", "subsea_copilot.cli", "migrate")
            Invoke-Check "Database regression" $python @(
                "-m", "pytest", "-m", "integration and not live", "-q"
            )
        } finally {
            $stopFailed = $false
            if ($started) {
                & docker stop $container | Out-Null
                $stopFailed = $LASTEXITCODE -ne 0
            }
            foreach ($name in $names) {
                [Environment]::SetEnvironmentVariable($name, $previous[$name], "Process")
            }
            if ($runtimeCreated) {
                Remove-Item -LiteralPath $runtime -Recurse -Force
            }
            if ($stopFailed) { throw "Could not stop test container $container." }
        }
    }
} finally {
    Pop-Location
}
