# Prove a backup can be restored: load it into a NEW scratch database on the same server,
# check the audit chain there, then drop the scratch database. The real database is never touched.
#   .\scripts\restore_drill.ps1 -BackupPath backups\claimguard-20261020-120000.dump
param(
    [Parameter(Mandatory = $true)]
    [string]$BackupPath,
    [string]$Container = "claimguard-db",
    [string]$Owner = "",
    [int]$Port = 0
)

$ErrorActionPreference = "Stop"
$backendRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $backendRoot ".venv\Scripts\python.exe"
$resolvedBackup = (Resolve-Path $BackupPath).Path
$envFile = Join-Path $backendRoot ".env"
$settings = @{}
if (Test-Path $envFile) {
    foreach ($line in Get-Content $envFile) {
        if ($line -match '^\s*([A-Z_]+)\s*=\s*(.*)\s*$') { $settings[$Matches[1]] = $Matches[2] }
    }
}
if (-not $Owner) { $Owner = if ($settings["POSTGRES_USER"]) { $settings["POSTGRES_USER"] } else { "cg_owner" } }
if (-not $Port) { $Port = if ($settings["POSTGRES_PORT"]) { [int]$settings["POSTGRES_PORT"] } else { 5432 } }
$password = $env:POSTGRES_PASSWORD
if (-not $password) { $password = $settings["POSTGRES_PASSWORD"] }
if (-not $password) { throw "Set POSTGRES_PASSWORD (backend\.env or the environment) for the drill's owner login." }

$scratch = "cg_restore_drill_" + (Get-Date -Format "yyyyMMddHHmmss")
$inContainer = "/tmp/$scratch.dump"
& docker cp $resolvedBackup "${Container}:$inContainer"
if ($LASTEXITCODE -ne 0) { throw "Could not copy the backup into the container." }
try {
    & docker exec $Container createdb -U $Owner $scratch
    if ($LASTEXITCODE -ne 0) { throw "Could not create the scratch database $scratch." }
    try {
        # Restored rows pass the row-level security policies as the app's own "system" identity.
        & docker exec -e "PGOPTIONS=-c claimguard.role=system -c claimguard.actor=restore-drill" $Container pg_restore -U $Owner --no-owner -d $scratch $inContainer
        if ($LASTEXITCODE -ne 0) { throw "pg_restore failed for the scratch database." }
        $env:DRILL_URL = "postgresql://${Owner}:$password@127.0.0.1:$Port/$scratch"
        $env:PYTHONPATH = Join-Path $backendRoot "src"
        & $python -c "import os, sys; from audit.pg_store import PostgresAuditStore; from audit.chain import verify_chain; e = PostgresAuditStore(os.environ['DRILL_URL']).all_entries(); ok, bad = verify_chain(e); print(f'Restored audit chain: {len(e)} events, valid={ok}'); sys.exit(0 if ok else 1)"
        if ($LASTEXITCODE -ne 0) { throw "The restored audit chain does not verify." }
        Write-Host "Restore drill passed for $resolvedBackup."
    }
    finally {
        Remove-Item Env:DRILL_URL -ErrorAction SilentlyContinue
        & docker exec $Container dropdb -U $Owner --force $scratch | Out-Null
    }
}
finally {
    & docker exec $Container rm -f $inContainer | Out-Null
}
