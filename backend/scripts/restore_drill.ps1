param(
    [Parameter(Mandatory = $true)]
    [string]$BackupPath
)

$ErrorActionPreference = "Stop"
$backendRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $backendRoot ".venv\Scripts\python.exe"
$composeFile = Join-Path $backendRoot "docker-compose.db.yml"
$resolvedBackup = (Resolve-Path $BackupPath).Path

if (-not (Test-Path $python)) {
    throw "Backend virtual environment is missing: $python"
}

$restoreDatabase = "cg_restore_drill_" + (Get-Date -Format "yyyyMMddHHmmss")
$containerBackup = "/tmp/$restoreDatabase.dump"
Push-Location $backendRoot
try {
    $settingsJson = & $python -c "import json; from dotenv import dotenv_values; from sqlalchemy.engine import make_url; e=dotenv_values('.env'); u=make_url(e['DATABASE_URL']); print(json.dumps({'owner': e.get('POSTGRES_USER', 'cg_owner'), 'database': u.database, 'host': u.host, 'port': str(u.port or 5432)}))"
    if ($LASTEXITCODE -ne 0) {
        throw "Could not inspect the configured local PostgreSQL connection."
    }
    $settings = $settingsJson | ConvertFrom-Json
    if ($settings.host -notin @("localhost", "127.0.0.1", "::1")) {
        throw "Restore drills are restricted to the local PostgreSQL service."
    }

    & docker compose -f $composeFile up -d --wait
    if ($LASTEXITCODE -ne 0) {
        throw "Could not start the local PostgreSQL service."
    }
    & docker cp $resolvedBackup "claimguard-db:$containerBackup"
    if ($LASTEXITCODE -ne 0) {
        throw "Could not copy the backup into the local PostgreSQL container."
    }
    & docker exec claimguard-db createdb -U ([string]$settings.owner) $restoreDatabase
    if ($LASTEXITCODE -ne 0) {
        throw "Could not create the isolated restore-drill database."
    }

    try {
        & docker exec claimguard-db pg_restore -U ([string]$settings.owner) -d $restoreDatabase $containerBackup
        if ($LASTEXITCODE -ne 0) {
            throw "pg_restore failed for the scratch database."
        }
        & $python -c "import os, pytest; from dotenv import dotenv_values; from sqlalchemy.engine import make_url; url=make_url(dotenv_values('.env')['DATABASE_URL']).set(database='$restoreDatabase'); os.environ['TEST_DATABASE_URL']=url.render_as_string(hide_password=False); os.environ['PYTHONPATH']='src'; raise SystemExit(pytest.main(['-q', 'tests/test_pg_ingestion_store.py::test_development_dataset_matches_legacy_golden_response']))"
        if ($LASTEXITCODE -ne 0) {
            throw "Golden-response restore verification failed."
        }
        Write-Host "Restore drill passed for $restoreDatabase."
    }
    finally {
        & docker exec claimguard-db dropdb -U ([string]$settings.owner) $restoreDatabase
        & docker exec claimguard-db rm -f $containerBackup
    }
}
finally {
    Pop-Location
}
