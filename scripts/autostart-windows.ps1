<#
Start EdgeHop automatically when you sign in to Windows (no console window).

    .\scripts\autostart-windows.ps1            install and start now
    .\scripts\autostart-windows.ps1 -Remove    uninstall

Run EdgeHop once by hand first, with --host and --key, so its settings are saved.
#>
param([switch]$Remove)
$ErrorActionPreference = 'Stop'

$link = Join-Path ([Environment]::GetFolderPath('Startup')) 'EdgeHop.lnk'
if ($Remove) {
    if (Test-Path $link) { Remove-Item $link }
    Write-Host 'EdgeHop will no longer start at sign-in.'
    return
}

$script = Join-Path (Split-Path $PSScriptRoot -Parent) 'edgehop_windows.py'
if (-not (Test-Path $script)) { throw "Cannot find $script" }

$pythonw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $pythonw) { throw 'pythonw.exe was not found on PATH. Install Python 3 first.' }

# The Microsoft Store build of Python runs in a sandbox that cannot see files
# other programs put under AppData, and then exits without any message.
if ($pythonw -like '*\WindowsApps\*' -and $script -like "$env:LOCALAPPDATA\*") {
    throw 'Move the EdgeHop folder out of AppData: the Microsoft Store Python cannot read it there.'
}

$shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($link)
$shortcut.TargetPath = $pythonw
$shortcut.Arguments = '"' + $script + '"'
$shortcut.WorkingDirectory = Split-Path $script -Parent
$shortcut.Description = 'EdgeHop: share this mouse and keyboard with a Mac'
$shortcut.Save()

Start-Process $link
Write-Host "EdgeHop now starts at sign-in. Its log is edgehop.log next to the script."
