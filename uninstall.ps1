$ErrorActionPreference = 'Stop'
$ownRoot=[IO.Path]::GetFullPath($PSScriptRoot).TrimEnd('\')
$marker=Join-Path $ownRoot 'build-manifest.json'
if (!(Test-Path -LiteralPath $marker -PathType Leaf) -or !(Test-Path -LiteralPath (Join-Path $ownRoot 'RESTORE.txt') -PathType Leaf)) { throw 'Run uninstall.ps1 from the installed HUD directory.' }
$ownExecutables=foreach ($name in @('CodexStatusOverlay.exe','CodexStatusLauncher.exe','CodexStatusOverlayLauncher.exe')) { Join-Path $ownRoot $name }
foreach ($name in @('CodexStatusLauncher','CodexStatusOverlayLauncher','CodexStatusOverlay')) {
    foreach ($running in @(Get-Process -Name $name -ErrorAction SilentlyContinue)) {
        if ($ownExecutables -contains $running.Path) { Stop-Process -Id $running.Id }
    }
}
$startupLink=Join-Path ([Environment]::GetFolderPath('Startup')) 'Codex Status Overlay.lnk'
$removed=$false
if (Test-Path -LiteralPath $startupLink) {
    $shellLink=New-Object -ComObject WScript.Shell
    $target=$shellLink.CreateShortcut($startupLink).TargetPath
    $ownLaunchers=@((Join-Path $ownRoot 'CodexStatusLauncher.exe'),(Join-Path $ownRoot 'CodexStatusOverlayLauncher.exe'))
    if ($ownLaunchers -contains $target) { Remove-Item -LiteralPath $startupLink; $removed=$true }
}
[pscustomobject]@{StoppedOnly=$ownRoot;AutostartRemoved=$removed;FilesAndUserDataKept=$true}
