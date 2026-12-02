<#
.SYNOPSIS
    Respaldo diario de PostgreSQL para Obras_API (RNF-DIS-01: RPO <= 24 h, RTO <= 4 h).
.DESCRIPTION
    Lee DATABASE_URL o PGHOST/PGPORT/PGDATABASE/PGUSER/PGPASSWORD desde .env,
    genera un respaldo fechado con pg_dump en .\backups\ y muestra el comando
    de restauración con pg_restore / psql.
#>
[CmdletBinding()]
param(
    [switch]$PlainSql
)

$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent $PSScriptRoot
$EnvFile = Join-Path $RootDir ".env"
$BackupDir = Join-Path $RootDir "backups"

if (Test-Path $EnvFile) {
    Get-Content $EnvFile | ForEach-Object {
        $line = $_.Trim()
        if ($line -and -not $line.StartsWith("#") -and $line.Contains("=")) {
            $parts = $line.Split("=", 2)
            $key = $parts[0].Trim()
            $val = $parts[1].Trim().Trim('"').Trim("'")
            if (-not [Environment]::GetEnvironmentVariable($key, "Process")) {
                [Environment]::SetEnvironmentVariable($key, $val, "Process")
            }
        }
    }
}

if (-not (Get-Command pg_dump -ErrorAction SilentlyContinue)) {
    Write-Error "No se encontró 'pg_dump' en el PATH. Agrega la carpeta bin de PostgreSQL (ej. C:\Program Files\PostgreSQL\16\bin)."
    exit 1
}

New-Item -ItemType Directory -Path $BackupDir -Force | Out-Null

$Timestamp = (Get-Date).ToUniversalTime().ToString("yyyyMMdd_HHmmss")
$Extension = if ($PlainSql) { "sql" } else { "dump" }
$BackupFile = Join-Path $BackupDir "obras_backup_$Timestamp.$Extension"

$DatabaseUrl = [Environment]::GetEnvironmentVariable("DATABASE_URL", "Process")

if ($DatabaseUrl) {
    $PgUri = $DatabaseUrl -replace "^postgresql\+psycopg2://", "postgresql://"
    $PgUri = $PgUri -replace "^postgresql\+psycopg://", "postgresql://"

    Write-Host "Generando respaldo desde DATABASE_URL en: $BackupFile" -ForegroundColor Cyan
    if ($PlainSql) {
        & pg_dump --format=plain --no-owner --no-acl --file="$BackupFile" "$PgUri"
    } else {
        & pg_dump --format=custom --no-owner --no-acl --file="$BackupFile" "$PgUri"
    }

    if ($LASTEXITCODE -ne 0) {
        Write-Error "pg_dump finalizó con código de salida $LASTEXITCODE."
        exit $LASTEXITCODE
    }

    $RestoreCmd = if ($PlainSql) {
        "psql `"$PgUri`" -f `"$BackupFile`""
    } else {
        "pg_restore --clean --if-exists --no-owner --no-acl --dbname=`"$PgUri`" `"$BackupFile`""
    }
    $AltCmd = "psql `"$PgUri`" -f respaldo.sql"
} else {
    $PgHost = if ($env:PGHOST) { $env:PGHOST } else { "localhost" }
    $PgPort = if ($env:PGPORT) { $env:PGPORT } else { "5432" }
    $PgDb   = if ($env:PGDATABASE) { $env:PGDATABASE } else { "obras" }
    $PgUser = if ($env:PGUSER) { $env:PGUSER } else { "postgres" }

    Write-Host "Generando respaldo de $PgDb@${PgHost}:${PgPort} en: $BackupFile" -ForegroundColor Cyan
    if ($PlainSql) {
        & pg_dump --format=plain --no-owner --no-acl -h $PgHost -p $PgPort -U $PgUser -d $PgDb --file="$BackupFile"
    } else {
        & pg_dump --format=custom --no-owner --no-acl -h $PgHost -p $PgPort -U $PgUser -d $PgDb --file="$BackupFile"
    }

    if ($LASTEXITCODE -ne 0) {
        Write-Error "pg_dump finalizó con código de salida $LASTEXITCODE."
        exit $LASTEXITCODE
    }

    $RestoreCmd = if ($PlainSql) {
        "psql -h $PgHost -p $PgPort -U $PgUser -d $PgDb -f `"$BackupFile`""
    } else {
        "pg_restore --clean --if-exists --no-owner --no-acl -h $PgHost -p $PgPort -U $PgUser -d $PgDb `"$BackupFile`""
    }
    $AltCmd = "psql -h $PgHost -p $PgPort -U $PgUser -d $PgDb -f respaldo.sql"
}

$SizeKB = [Math]::Round((Get-Item $BackupFile).Length / 1KB, 2)
Write-Host ""
Write-Host "Respaldo completado exitosamente ($SizeKB KB): $BackupFile" -ForegroundColor Green
Write-Host "Comando de restauración:" -ForegroundColor Yellow
Write-Host "  $RestoreCmd"
if (-not $PlainSql) {
    Write-Host "Alternativa para respaldos en SQL plano (-PlainSql):" -ForegroundColor DarkGray
    Write-Host "  $AltCmd"
}
