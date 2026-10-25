# Back up the local PostgreSQL database to backend\backups\ (git-ignored).
#   .\scripts\backup.ps1                         uses POSTGRES_DB / POSTGRES_USER from backend\.env
#   .\scripts\backup.ps1 -Container claimguard-db
# The dump is in PostgreSQL's custom format: restore it with restore_drill.ps1 first to prove it works.
param(
    [string]$Container = "claimguard-db",
    [string]$Database = "",
    [string]$Owner = ""
)

$ErrorActionPreference = "Stop"
$backendRoot = Split-Path -Parent $PSScriptRoot
$envFile = Join-Path $backendRoot ".env"
$settings = @{}
if (Test-Path $envFile) {
    foreach ($line in Get-Content $envFile) {
        if ($line -match '^\s*([A-Z_]+)\s*=\s*(.*)\s*$') { $settings[$Matches[1]] = $Matches[2] }
    }
}
if (-not $Database) { $Database = if ($settings["POSTGRES_DB"]) { $settings["POSTGRES_DB"] } else { "claimguard" } }
if (-not $Owner) { $Owner = if ($settings["POSTGRES_USER"]) { $settings["POSTGRES_USER"] } else { "cg_owner" } }

$folder = Join-Path $backendRoot "backups"
New-Item -ItemType Directory -Path $folder -Force | Out-Null
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$target = Join-Path $folder "$Database-$stamp.dump"
$inContainer = "/tmp/claimguard-backup-$stamp.dump"

# Row-level security is forced on the app's tables (migration 0004): the dump acts as the app's
# own "system" identity and applies the policies, so every row is included.
# For an encrypted backup with retention and an off-site copy, use: python -m db.backup create
& docker exec -e "PGOPTIONS=-c claimguard.role=system -c claimguard.actor=backup" $Container pg_dump -U $Owner -Fc --enable-row-security -f $inContainer $Database
if ($LASTEXITCODE -ne 0) { throw "pg_dump failed; no backup was written." }
try {
    & docker cp "${Container}:$inContainer" $target
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $target) -or (Get-Item $target).Length -eq 0) {
        throw "Could not copy the backup out of the container."
    }
}
finally {
    & docker exec $Container rm -f $inContainer | Out-Null
}
Write-Host "Backup written: $target"
