# Private local build caches. Does not change user dotnet/NuGet configuration.
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$tools = Join-Path $root '.tools'
$cli = (Get-Command dotnet -ErrorAction SilentlyContinue)
$dotnet = if (Test-Path (Join-Path $tools 'dotnet\dotnet.exe')) { Join-Path $tools 'dotnet\dotnet.exe' } elseif ($cli) { $cli.Source } else { throw 'Install .NET 10 SDK and rerun this script.' }
$env:DOTNET_ROOT = Split-Path -Parent $dotnet
$env:DOTNET_MULTILEVEL_LOOKUP = '0'
$env:DOTNET_CLI_TELEMETRY_OPTOUT = '1'
$env:DOTNET_NOLOGO = '1'
$env:DOTNET_CLI_HOME = $tools
$env:NUGET_PACKAGES = Join-Path $tools 'nuget'
$env:APPDATA = Join-Path $tools 'config'
New-Item -ItemType Directory -Force (Join-Path $tools 'config\NuGet') | Out-Null
$config = Join-Path $tools 'NuGet.Config'
@'
<?xml version="1.0" encoding="utf-8"?>
<configuration><packageSources><clear /><add key="nuget.org" value="https://api.nuget.org/v3/index.json" /></packageSources></configuration>
'@ | Set-Content -Encoding UTF8 $config
& $dotnet build (Join-Path $root 'kards-sim-main\KardsSim\KardsSim.csproj') -c Release --configfile $config -p:SkipGenerated=false -p:RestoreIgnoreFailedSources=true -v:m
if ($LASTEXITCODE -ne 0) { throw 'Simulator build failed. Check .NET 10 SDK, UAssetAPI 1.1.0 download and the original README.' }
Get-ChildItem (Join-Path $root 'kards-sim-main\KardsSim\bin\Release') -Recurse -Filter KardsSim.exe | Select-Object FullName,Length
