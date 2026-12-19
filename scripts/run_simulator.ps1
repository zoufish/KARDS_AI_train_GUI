# Start the bundled simulator locally (original engine; no modifications).
param([string]$Url = 'http://127.0.0.1:8642', [switch]$Build)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$project = Join-Path $root 'kards-sim-main\KardsSim\KardsSim.csproj'
if ($Build -or -not (Test-Path (Join-Path $root '.tools\dotnet\dotnet.exe'))) {
    if (-not (Get-Command dotnet -ErrorAction SilentlyContinue)) { throw 'Install .NET 10 SDK, then rerun with -Build (or provide the built KardsSim.exe).' }
    & dotnet build $project -c Release -p:RestoreIgnoreFailedSources=true
    if ($LASTEXITCODE -ne 0) { throw 'Simulator build failed.' }
}
$bin = Join-Path $root 'kards-sim-main\KardsSim\bin\Release\net10.0\KardsSim.exe'
if ($Build -and (Get-Command dotnet -ErrorAction SilentlyContinue) -and -not (Test-Path $bin)) {
    # Follow source metadata if the simulator upgrades its target framework.
    $bin = (Get-ChildItem (Join-Path $root 'kards-sim-main\KardsSim\bin\Release') -Recurse -Filter 'KardsSim.exe' | Select-Object -First 1 -ExpandProperty FullName)
}
if (-not (Test-Path $bin)) { throw 'Build the simulator first (scripts\setup_simulator.ps1).' }
Push-Location (Join-Path $root 'kards-sim-main')
try { & $bin --mode serve --url $Url } finally { Pop-Location }
