<#
.SYNOPSIS
  Ejecuta las pruebas de los calculos de TerraMod con el Python de QGIS.
.EXAMPLE
  .\probar.ps1
.EXAMPLE
  .\probar.ps1 -PythonQgis 'C:\Program Files\QGIS 3.44\bin\python-qgis-ltr.bat'
#>
param(
    [string]$PythonQgis = (Join-Path $env:USERPROFILE 'OSGeo4W\bin\python-qgis-ltr.bat')
)
if (-not (Test-Path -LiteralPath $PythonQgis)) {
    throw "No se encontro el Python de QGIS: $PythonQgis. Indicalo con -PythonQgis."
}
$env:QT_QPA_PLATFORM = 'offscreen'
$env:PYTHONDONTWRITEBYTECODE = '1'
& $PythonQgis -W ignore (Join-Path $PSScriptRoot 'test\test_movimiento_tierras.py')
exit $LASTEXITCODE
