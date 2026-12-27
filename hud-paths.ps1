# Loaded by build.ps1 and install.ps1. The developer's path overrides stay local.
$sourceRoot = $PSScriptRoot
$buildRoot = Join-Path $sourceRoot 'out\build'
$installRoot = Join-Path $env:LOCALAPPDATA 'CodexStatusOverlay'
$artifactRoot = Join-Path $env:LOCALAPPDATA 'CodexStatusOverlayData'
$localPaths = Join-Path $sourceRoot 'paths.local.json'
if (Test-Path -LiteralPath $localPaths -PathType Leaf) {
    $paths = Get-Content -Raw -Encoding UTF8 -LiteralPath $localPaths | ConvertFrom-Json
    $buildRoot = $paths.Build
    $installRoot = $paths.Install
    $artifactRoot = $paths.Artifacts
}
$allRoots=@($sourceRoot,$buildRoot,$installRoot,$artifactRoot)
foreach ($root in $allRoots) {
    if (!$root -or ![IO.Path]::IsPathRooted($root) -or [IO.Path]::GetFullPath($root) -ne $root -or [IO.Path]::GetPathRoot($root) -eq $root) { throw 'Invalid HUD path' }
}
if (@($allRoots | Sort-Object -Unique).Count -ne 4 -or $artifactRoot.StartsWith($installRoot+'\',[StringComparison]::OrdinalIgnoreCase)) {throw 'HUD paths must be separate'}
$notices = @('LICENSE','LICENSE-codex-token-overlay','NOTICE.txt','THIRD-PARTY-NOTICES.md') | ForEach-Object {'third-party\codex-statusbar\'+$_}
$runtimeFiles = @('telemetry.py','history_telemetry.py','quota_estimator.py','hud_billing.py','update-rates.ps1','quota-calibration.json','README_RU.txt','uninstall.ps1') + $notices
$required = @('CodexStatusOverlay.exe','CodexStatusLauncher.exe') + $runtimeFiles

function Get-CodexHudPython {
    foreach ($name in @('python.exe','py.exe','python3.exe')) {
        $command = Get-Command $name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if (!$command) { continue }
        $arguments = @('-B','-c','import sys,sqlite3;print(sys.executable.encode().hex()) if sys.version_info>=(3,10) else sys.exit(1)')
        if ($name -eq 'py.exe') { $arguments = @('-3') + $arguments }
        if ($command.Source -like '*\Microsoft\WindowsApps\python*.exe' -and !(Test-Path -LiteralPath (Join-Path $env:LOCALAPPDATA 'Python'))) { continue }
        $probe = & $command.Source @arguments
        if ($LASTEXITCODE -eq 0 -and $probe -match '^[0-9a-f]+$') {
            $bytes = for ($i=0; $i -lt $probe.Length; $i+=2) { [Convert]::ToByte($probe.Substring($i,2),16) }
            $path = [Text.Encoding]::UTF8.GetString([byte[]]$bytes)
            if (Test-Path -LiteralPath $path -PathType Leaf) { return $path }
        }
    }
    throw 'Install Python 3.10+ for Windows with sqlite3 and add python.exe or py.exe to PATH.'
}
