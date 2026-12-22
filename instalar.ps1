<#
.SYNOPSIS
  Instala TerraMod en QGIS desde esta carpeta.
.DESCRIPTION
  Copia solo lo que el plugin necesita para funcionar. La version instalada
  se mueve antes a tmp\respaldos (se conservan los 2 mas recientes). Si algo
  falla, se restaura la version anterior.
.EXAMPLE
  .\instalar.ps1
.EXAMPLE
  .\instalar.ps1 -Destino C:\prueba\terra_mod
#>
param(
    [string]$Destino = (Join-Path $env:APPDATA 'QGIS\QGIS3\profiles\default\python\plugins\terra_mod')
)
$ErrorActionPreference = 'Stop'

$raiz      = $PSScriptRoot
$tmp       = Join-Path $raiz 'tmp'
$respaldos = Join-Path $tmp 'respaldos'
$marca     = Get-Date -Format 'yyyyMMdd_HHmmss'
$nuevo     = Join-Path $tmp "instalacion_$marca"
$respaldo  = Join-Path $respaldos "terra_mod_$marca"

# --- Comprobaciones: no reemplazar una carpeta que no sea TerraMod ---
$Destino = [IO.Path]::GetFullPath($Destino).TrimEnd('\')
if ((Split-Path $Destino -Leaf) -ne 'terra_mod') {
    throw "El destino debe ser una carpeta llamada terra_mod: $Destino"
}
if ($Destino -eq $raiz.TrimEnd('\')) {
    throw 'El destino es la misma carpeta del proyecto.'
}
$existe = Test-Path -LiteralPath $Destino
if ($existe) {
    $meta = Join-Path $Destino 'metadata.txt'
    if (-not (Test-Path -LiteralPath $meta) -or
        -not (Select-String -LiteralPath $meta -Pattern '^name=TerraMod\s*$' -Quiet)) {
        throw "La carpeta existe, pero no contiene TerraMod: $Destino"
    }
}

# --- Preparar la version nueva ---
New-Item -ItemType Directory -Force -Path $nuevo, $respaldos | Out-Null
try {
    Get-ChildItem -LiteralPath $raiz -File |
        Where-Object {
            ($_.Extension -in '.py', '.ui' -and $_.Name -ne 'plugin_upload.py') -or
            $_.Name -in 'metadata.txt', 'icon.png', 'LICENSE', 'README.md'
        } | Copy-Item -Destination $nuevo
    foreach ($carpeta in 'data', 'i18n') {
        Copy-Item -LiteralPath (Join-Path $raiz $carpeta) -Destination $nuevo -Recurse
    }
    foreach ($archivo in '__init__.py', 'metadata.txt', 'terra_mod.py') {
        if (-not (Test-Path -LiteralPath (Join-Path $nuevo $archivo))) {
            throw "Falta $archivo en la version nueva."
        }
    }

    # --- Reemplazar ---
    New-Item -ItemType Directory -Force -Path (Split-Path $Destino -Parent) | Out-Null
    if ($existe) { Move-Item -LiteralPath $Destino -Destination $respaldo }
    try {
        Move-Item -LiteralPath $nuevo -Destination $Destino
    } catch {
        if ($existe -and -not (Test-Path -LiteralPath $Destino)) {
            Move-Item -LiteralPath $respaldo -Destination $Destino
        }
        throw
    }
} finally {
    if (Test-Path -LiteralPath $nuevo) { Remove-Item -LiteralPath $nuevo -Recurse -Force }
}

# --- Conservar solo los 2 respaldos mas recientes ---
Get-ChildItem -LiteralPath $respaldos -Directory -Filter 'terra_mod_*' |
    Sort-Object Name -Descending | Select-Object -Skip 2 |
    Remove-Item -Recurse -Force

Write-Host "TerraMod instalado en: $Destino"
if ($existe) { Write-Host "Version anterior en:   $respaldo" }
if (Get-Process -Name 'qgis*' -ErrorAction SilentlyContinue) {
    Write-Host 'QGIS esta abierto: reinicialo o recarga el plugin para ver los cambios.'
}
