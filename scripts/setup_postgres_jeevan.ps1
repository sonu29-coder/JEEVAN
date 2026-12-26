<#
.SYNOPSIS
  Safely grants least-privilege access for role 'jeevan' inside the existing
  PostgreSQL 18 'JEEVAN' database (dedicated 'jeevan_app' schema so legacy
  PostGIS tables in 'public' are never modified or dropped), runs Alembic
  migrations, and migrates + verifies all 19 SQLite tables (1,720 rows).

.NOTES
  - Prompts for the 'postgres' password securely (never echoed or written to disk).
  - Does NOT drop, truncate, overwrite, or create duplicate databases/tables.
  - Does NOT weaken pg_hba.conf authentication.
#>

$ErrorActionPreference = "Stop"

$PsqlPath = "C:\Program Files\PostgreSQL\18\bin\psql.exe"
if (-not (Test-Path $PsqlPath)) {
    throw "psql.exe not found at $PsqlPath"
}

$RepoRoot = Split-Path -Parent $PSScriptRoot
$PythonExe = Join-Path $RepoRoot "backend\venv\Scripts\python.exe"
if (-not (Test-Path $PythonExe)) {
    throw "Backend virtualenv Python not found at $PythonExe"
}

Write-Host "=== JEEVAN PostgreSQL 18 Setup (Non-Destructive) ===" -ForegroundColor Cyan
Write-Host "Target DB     : JEEVAN (localhost:5432)"
Write-Host "App role      : jeevan"
Write-Host "Target schema : jeevan_app (keeps legacy public.* tables untouched)"
Write-Host ""

$SecurePw = Read-Host -Prompt "Enter PostgreSQL 'postgres' admin password" -AsSecureString
$Bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($SecurePw)
try {
    $PlainPw = [Runtime.InteropServices.Marshal]::PtrToStringAuto($Bstr)
    $env:PGPASSWORD = $PlainPw

    $Sql = @"
\set ON_ERROR_STOP on
SELECT 'legacy_audit_logs' AS table_name, COUNT(*) AS rows FROM public.audit_logs
UNION ALL SELECT 'legacy_blood_banks', COUNT(*) FROM public.blood_banks
UNION ALL SELECT 'legacy_donors', COUNT(*) FROM public.donors
UNION ALL SELECT 'legacy_users', COUNT(*) FROM public.users;

CREATE SCHEMA IF NOT EXISTS jeevan_app AUTHORIZATION jeevan;
GRANT CONNECT ON DATABASE "JEEVAN" TO jeevan;
GRANT USAGE, CREATE ON SCHEMA jeevan_app TO jeevan;
GRANT USAGE ON SCHEMA public TO jeevan;
GRANT SELECT ON TABLE public.spatial_ref_sys TO jeevan;
GRANT SELECT ON TABLE public.audit_logs, public.blood_banks, public.donors, public.users TO jeevan;
ALTER DEFAULT PRIVILEGES FOR ROLE jeevan IN SCHEMA jeevan_app GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO jeevan;
ALTER DEFAULT PRIVILEGES FOR ROLE jeevan IN SCHEMA jeevan_app GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO jeevan;
ALTER ROLE jeevan IN DATABASE "JEEVAN" SET search_path TO jeevan_app, public;
"@

    Write-Host "`n[1/3] Inspecting legacy public tables & creating jeevan_app schema..." -ForegroundColor Yellow
    $Sql | & $PsqlPath -h localhost -p 5432 -U postgres -d JEEVAN -v ON_ERROR_STOP=1
    if ($LASTEXITCODE -ne 0) {
        throw "psql failed with exit code $LASTEXITCODE"
    }
}
finally {
    Remove-Item Env:PGPASSWORD -ErrorAction SilentlyContinue
    if ($Bstr -ne [IntPtr]::Zero) {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($Bstr)
    }
    $PlainPw = $null
}

Write-Host "`n[2/3] Running Alembic migrations + migrating all 1,720 SQLite rows..." -ForegroundColor Yellow
$env:PYTHONPATH = $RepoRoot
Push-Location $RepoRoot
try {
    & $PythonExe (Join-Path $RepoRoot "scripts\migrate_sqlite_to_postgres.py")
    if ($LASTEXITCODE -ne 0) {
        throw "Migration script failed with exit code $LASTEXITCODE"
    }

    Write-Host "`n[3/3] Verifying SQLAlchemy connection, row counts, FKs, and rolled-back CRUD..." -ForegroundColor Yellow
    & $PythonExe (Join-Path $RepoRoot "scripts\verify_postgres_migration.py")
    if ($LASTEXITCODE -ne 0) {
        throw "Verification script failed with exit code $LASTEXITCODE"
    }
}
finally {
    Pop-Location
}

Write-Host "`nDONE: PostgreSQL 18 migration complete and verified. Legacy public.* tables were preserved untouched." -ForegroundColor Green
