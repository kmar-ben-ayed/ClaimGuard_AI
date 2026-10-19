$ErrorActionPreference = "Stop"

$backendRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $backendRoot ".venv\Scripts\python.exe"
$composeFile = Join-Path $backendRoot "docker-compose.db.yml"
$envFile = Join-Path $backendRoot ".env"

if (-not (Test-Path $python)) {
    throw "Backend virtual environment is missing: $python"
}
if (-not (Test-Path $envFile)) {
    throw "Create backend\.env before rebuilding the demo database."
}

Push-Location $backendRoot
try {
    $settingsJson = & $python -c "import json; from dotenv import dotenv_values; from sqlalchemy.engine import make_url; e=dotenv_values('.env'); print(json.dumps({'database': e.get('POSTGRES_DB', ''), 'owner': e.get('POSTGRES_USER', 'cg_owner'), 'port': e.get('POSTGRES_PORT', '5432'), 'migration': ({'database': make_url(e['MIGRATION_DATABASE_URL']).database, 'host': make_url(e['MIGRATION_DATABASE_URL']).host, 'port': str(make_url(e['MIGRATION_DATABASE_URL']).port or 5432)} if e.get('MIGRATION_DATABASE_URL') else {}), 'application': ({'database': make_url(e['DATABASE_URL']).database, 'host': make_url(e['DATABASE_URL']).host, 'port': str(make_url(e['DATABASE_URL']).port or 5432)} if e.get('DATABASE_URL') else {})}))"
    if ($LASTEXITCODE -ne 0) {
        throw "Could not inspect backend database target settings."
    }
    $settings = $settingsJson | ConvertFrom-Json
    $database = [string]$settings.database
    $port = [string]$settings.port
    if ($database -notmatch '^[A-Za-z0-9_]+_demo$' -or $database -eq "claimguard") {
        throw "Set POSTGRES_DB to a dedicated name ending in _demo; the primary database is never reset."
    }
    foreach ($url in @($settings.migration, $settings.application)) {
        if ($url.database -ne $database -or
            $url.host -notin @("localhost", "127.0.0.1", "::1") -or
            $url.port -ne $port) {
            throw "DATABASE_URL and MIGRATION_DATABASE_URL must target the local compose demo database."
        }
    }

    $confirmation = Read-Host "This removes the local PostgreSQL volume for '$database'. Type '$database' to continue"
    if ($confirmation -cne $database) {
        throw "Demo rebuild cancelled."
    }

    & docker compose -f $composeFile up -d --wait
    if ($LASTEXITCODE -ne 0) {
        throw "Could not start the local PostgreSQL service."
    }

    $backupDirectory = Join-Path $backendRoot "backups"
    New-Item -ItemType Directory -Path $backupDirectory -Force | Out-Null
    $stamp = Get-Date -Format "yyyyMMdd-HHmmss"
    $backupPath = Join-Path $backupDirectory "pre-demo-reset-$stamp.dump"
    $containerBackup = "/tmp/claimguard-pre-demo-reset.dump"
    & docker exec claimguard-db pg_dump -U ([string]$settings.owner) -Fc -f $containerBackup $database
    if ($LASTEXITCODE -ne 0) {
        throw "Pre-reset PostgreSQL backup failed; the volume was not removed."
    }
    & docker cp "claimguard-db:$containerBackup" $backupPath
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $backupPath) -or (Get-Item $backupPath).Length -eq 0) {
        throw "Could not copy the pre-reset backup; the volume was not removed."
    }
    & docker exec claimguard-db rm -f $containerBackup

    & docker compose -f $composeFile down -v
    if ($LASTEXITCODE -ne 0) {
        throw "Could not remove the demo database volume."
    }
    & docker compose -f $composeFile up -d --wait
    if ($LASTEXITCODE -ne 0) {
        throw "Could not start the clean demo database."
    }

    & $python -m db.migrate
    if ($LASTEXITCODE -ne 0) {
        throw "Database migrations failed."
    }
    & $python -m auth.seed_admin
    if ($LASTEXITCODE -ne 0) {
        throw "Administrator seeding failed."
    }
    & $python -m db.backfill
    if ($LASTEXITCODE -ne 0) {
        throw "Reference-data and demo-claim backfill failed."
    }
    Write-Host "Demo database rebuilt. Pre-reset backup: $backupPath"
}
finally {
    Pop-Location
}
