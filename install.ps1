[CmdletBinding()]
param([switch]$StageOnly)
$ErrorActionPreference='Stop'
. (Join-Path $PSScriptRoot 'hud-paths.ps1')
$pythonExe=Get-CodexHudPython
$manifestFile=Join-Path $buildRoot 'build-manifest.json'
if (!(Test-Path -LiteralPath $manifestFile -PathType Leaf)) { throw 'Run build.ps1 first' }
$manifest=Get-Content -LiteralPath $manifestFile -Raw -Encoding UTF8 | ConvertFrom-Json
if ($manifest.Source -ne $sourceRoot -or $manifest.Build -ne $buildRoot -or $manifest.Files.Count -ne $required.Count) { throw 'Rebuild from this folder' }
foreach ($file in $required) {
    $expected=@($manifest.Files | Where-Object { $_.File -eq $file })
    if ($expected.Count -ne 1 -or (Get-FileHash -LiteralPath (Join-Path $buildRoot $file)).Hash -ne $expected[0].SHA256) {throw "Build manifest mismatch $file"}
}
# Test all Python modules before stopping an existing monitor.
Push-Location -LiteralPath $buildRoot
try {
    & $pythonExe -B -c 'import telemetry,history_telemetry,quota_estimator,hud_billing'
    if ($LASTEXITCODE -ne 0) {throw 'Python module check failed'}
} finally { Pop-Location }

$launcherExe=Join-Path $installRoot 'CodexStatusLauncher.exe'
$startupLink=Join-Path ([Environment]::GetFolderPath('Startup')) 'Codex Status Overlay.lnk'
$hasRuntime=Test-Path -LiteralPath (Join-Path $installRoot 'CodexStatusOverlay.exe') -PathType Leaf
if ($StageOnly -and (Test-Path -LiteralPath $installRoot)) {throw 'Staging requires an unused target'}
$previousConfig=Join-Path $installRoot 'quota-calibration.json'
$keepUserConfig=Test-Path -LiteralPath $previousConfig -PathType Leaf
if ($keepUserConfig) {
    $configHash=(Get-FileHash -LiteralPath $previousConfig).Hash
    # Migrate only the byte-identical old distribution. Preserve custom profiles.
    $keepUserConfig=$configHash -ne 'BD0AD1E00DA455FBD3024DB347FB3E47187BFDB1A0E02210124A1D81B75CB163'
}
New-Item -ItemType Directory -Path $installRoot,$artifactRoot -Force | Out-Null
$rollbackRoot=Join-Path $artifactRoot ('InstallRollback\' + [DateTime]::Now.ToString('yyyyMMdd-HHmmss-fff'))
New-Item -ItemType Directory -Path $rollbackRoot | Out-Null
$runtimeBackup=Join-Path $rollbackRoot 'previous-runtime-w'
$priorLink=Join-Path $rollbackRoot 'Codex Status Overlay.lnk'
$priorStartup=[ordered]@{Exists=$false;TargetPath='';Arguments='';WorkingDirectory=''}
if (!$StageOnly) {
    $shellLink=New-Object -ComObject WScript.Shell
    if (Test-Path -LiteralPath $startupLink) {
        $prior=$shellLink.CreateShortcut($startupLink)
        if ($prior.TargetPath -ne $launcherExe -and $prior.TargetPath -ne (Join-Path $installRoot 'CodexStatusOverlayLauncher.exe')) {throw 'A different installation owns this startup shortcut'}
        $priorStartup.Exists=$true
        $priorStartup.TargetPath=$prior.TargetPath
        $priorStartup.Arguments=$prior.Arguments
        $priorStartup.WorkingDirectory=$prior.WorkingDirectory
        Copy-Item -LiteralPath $startupLink -Destination $priorLink
    }
}
$priorStartup | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $rollbackRoot 'startup-before.json') -Encoding UTF8
# Only runtime files are needed for rollback. Never copy conversation caches or diagnostic logs.
if ($hasRuntime) {
    foreach ($file in ($required+@('RESTORE.txt','quota-calibration.defaults.json','python-path.txt','build-manifest.json'))) {
        $path=Join-Path $installRoot $file
        if (!(Test-Path -LiteralPath $path -PathType Leaf)) {continue}
        $dest=Join-Path $runtimeBackup $file
        New-Item -ItemType Directory -Path (Split-Path -Parent $dest) -Force | Out-Null
        Copy-Item -LiteralPath $path -Destination $dest
        if ((Get-FileHash -LiteralPath $path).Hash -ne (Get-FileHash -LiteralPath $dest).Hash) {throw "Backup mismatch $file"}
    }
}
$restoreText="HUD location $installRoot. Previous runtime, when upgrading, is in $runtimeBackup. Run uninstall.ps1 in the installed directory, restore the previous files, restore the saved shortcut if present from $priorLink to $startupLink, then start the launcher."
[IO.File]::WriteAllText((Join-Path $rollbackRoot 'RESTORE.txt'),$restoreText)
$restart=$false
$shortcutChanged=$false
try {
    if (!$StageOnly) {
        foreach ($name in @('CodexStatusLauncher','CodexStatusOverlayLauncher','CodexStatusOverlay')) {
            foreach ($running in @(Get-Process -Name $name -ErrorAction SilentlyContinue)) {
                if ($running.Path -eq (Join-Path $installRoot ($name+'.exe'))) {
                    $restart=$true
                    Stop-Process -Id $running.Id
                    if (!$running.WaitForExit(5000)) {throw 'HUD process did not stop'}
                }
            }
        }
    }
    $verified=foreach ($file in $required) {
        $target=Join-Path $installRoot $file
        $incoming=Join-Path $buildRoot $file
        $expected=($manifest.Files | Where-Object { $_.File -eq $file }).SHA256
        New-Item -ItemType Directory -Path (Split-Path -Parent $target) -Force | Out-Null
        if ($file -eq 'quota-calibration.json' -and $keepUserConfig) {
            Copy-Item -LiteralPath $incoming -Destination (Join-Path $installRoot 'quota-calibration.defaults.json') -Force
            $expected=$configHash
        } else {
            Copy-Item -LiteralPath $incoming -Destination $target -Force
        }
        $actual=(Get-FileHash -LiteralPath $target).Hash
        if ($expected -ne $actual) {throw "Installed hash mismatch $file"}
        [pscustomobject]@{File=$file;SHA256=$actual}
    }
    $manifest.Files=@($verified)
    $manifest | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $installRoot 'build-manifest.json') -Encoding UTF8
    [IO.File]::WriteAllText((Join-Path $installRoot 'python-path.txt'),$pythonExe)
    [IO.File]::WriteAllText((Join-Path $installRoot 'RESTORE.txt'),$restoreText)
    if (!$StageOnly) {
        $shortcut=$shellLink.CreateShortcut($startupLink)
        $shortcut.TargetPath=$launcherExe
        $shortcut.Arguments=''
        $shortcut.WorkingDirectory=$installRoot
        $shortcut.Description='Codex timer and token status'
        $shortcutChanged=$true
        $shortcut.Save()
        if ($shellLink.CreateShortcut($startupLink).TargetPath -ne $launcherExe) {throw 'Startup shortcut verification failed'}
        Start-Process -FilePath $launcherExe -WorkingDirectory $installRoot -WindowStyle Hidden
    }
} catch {
    if ($hasRuntime) {
        foreach ($item in (Get-ChildItem -LiteralPath $runtimeBackup -Recurse -File)) {
            $target=Join-Path $installRoot $item.FullName.Substring($runtimeBackup.Length+1)
            Copy-Item -LiteralPath $item.FullName -Destination $target -Force
        }
    }
    if ($shortcutChanged -and $priorStartup.Exists) {Copy-Item -LiteralPath $priorLink -Destination $startupLink -Force}
    if ($shortcutChanged -and !$priorStartup.Exists -and (Test-Path -LiteralPath $startupLink) -and $shellLink.CreateShortcut($startupLink).TargetPath -eq $launcherExe) {Remove-Item -LiteralPath $startupLink}
    if ($restart -and $hasRuntime) {Start-Process -FilePath $launcherExe -WorkingDirectory $installRoot -WindowStyle Hidden}
    throw
}
if ($StageOnly) {$startupLink=$null}
$receipt=[pscustomobject]@{InstalledUtc=[DateTime]::UtcNow.ToString('o');Source=$PSScriptRoot;Build=$buildRoot;Install=$installRoot;Rollback=$rollbackRoot;Startup=$startupLink;UserCalibrationPreserved=$keepUserConfig;Verified=@($verified);StageOnly=[bool]$StageOnly}
$receipt | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $artifactRoot 'latest-install.json') -Encoding UTF8
$receipt | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $rollbackRoot 'install-receipt.json') -Encoding UTF8
[pscustomobject]@{Install=$installRoot;Build=$buildRoot;Artifacts=$artifactRoot;Autostart=$startupLink;Rollback=$rollbackRoot;Python=$pythonExe;UserCalibrationPreserved=$keepUserConfig;StageOnly=[bool]$StageOnly}
