$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'hud-paths.ps1')
$pythonExe = Get-CodexHudPython
New-Item -ItemType Directory -Path $buildRoot -Force | Out-Null
$frameworkPath = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319'
$cscPath = Join-Path $frameworkPath 'csc.exe'
$references = @('System.dll','System.Core.dll','System.Drawing.dll','System.Windows.Forms.dll','System.Web.Extensions.dll',(Join-Path $frameworkPath 'WPF\WindowsBase.dll'),(Join-Path $frameworkPath 'WPF\UIAutomationClient.dll'),(Join-Path $frameworkPath 'WPF\UIAutomationTypes.dll'))
$compileArgs = @('/nologo','/target:winexe','/platform:x64','/optimize+','/utf8output',('/out:' + (Join-Path $buildRoot 'CodexStatusOverlay.exe')))
foreach ($referencePath in $references) { $compileArgs += '/reference:' + $referencePath }
foreach ($sourceFile in @('Overlay.cs','Locator.cs','HistoricalAnchor.cs','HistoricalHud.cs','PassiveScrollInput.cs','HistoricalHarness.cs','HostWindowEvents.cs','MotionHarness.cs','HostVisibility.cs')) { $compileArgs += (Join-Path $sourceRoot $sourceFile) }
& $cscPath @compileArgs
if ($LASTEXITCODE -ne 0) { throw 'Overlay compilation failed' }
& $cscPath /nologo /target:winexe /platform:x64 /optimize+ /reference:System.Management.dll ('/out:' + (Join-Path $buildRoot 'CodexStatusLauncher.exe')) (Join-Path $sourceRoot 'Launcher.cs') (Join-Path $sourceRoot 'HostVisibility.cs')
if ($LASTEXITCODE -ne 0) { throw 'Launcher compilation failed' }
foreach ($file in $runtimeFiles) {
    $dest=Join-Path $buildRoot $file
    New-Item -ItemType Directory -Path (Split-Path -Parent $dest) -Force | Out-Null
    Copy-Item -LiteralPath (Join-Path $sourceRoot $file) -Destination $dest -Force
}
[IO.File]::WriteAllText((Join-Path $buildRoot 'python-path.txt'),$pythonExe)
$buildHashes = foreach ($file in $required) {
    $path = Join-Path $buildRoot $file
    [pscustomobject]@{File=$file;SHA256=(Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash}
}
[pscustomobject]@{Source=$sourceRoot;Build=$buildRoot;Artifacts=$artifactRoot;BuiltUtc=[DateTime]::UtcNow.ToString('o');Files=@($buildHashes)} | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $buildRoot 'build-manifest.json') -Encoding UTF8
[pscustomobject]@{Build=$buildRoot;Artifacts=$artifactRoot;Overlay=(Join-Path $buildRoot 'CodexStatusOverlay.exe')}
