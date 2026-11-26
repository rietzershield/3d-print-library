# Creates desktop shortcuts (with the 3D Print Library icon) for the app and for web access.
$ErrorActionPreference = "Stop"
$here    = Split-Path -Parent $MyInvocation.MyCommand.Path
$icon    = Join-Path $here "app_icon.ico"
$desktop = [Environment]::GetFolderPath("Desktop")

function Find-Python([string]$exe) {
    $cmd = Get-Command $exe -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    if (Get-Command py -ErrorAction SilentlyContinue) {
        $real = & py -3 -c "import sys; print(sys.executable)" 2>$null
        if ($real) {
            $candidate = Join-Path (Split-Path -Parent $real) $exe
            if (Test-Path $candidate) { return $candidate }
        }
    }
    return $null
}

$python  = Find-Python "python.exe"
$pythonw = Find-Python "pythonw.exe"
if (-not $python)  { Write-Host "Python was not found. Install it from python.org (tick 'Add to PATH') and run this again."; exit 1 }
if (-not $pythonw) { $pythonw = $python }
if (-not (Test-Path $icon)) { Write-Host "app_icon.ico not found next to this script."; exit 1 }

$ws = New-Object -ComObject WScript.Shell
function New-Shortcut([string]$name, [string]$exe, [string]$script) {
    $lnk = $ws.CreateShortcut((Join-Path $desktop ($name + ".lnk")))
    $lnk.TargetPath       = $exe
    $lnk.Arguments        = '"' + (Join-Path $here $script) + '"'
    $lnk.WorkingDirectory = $here
    $lnk.IconLocation     = $icon + ",0"
    $lnk.Description      = $name
    $lnk.Save()
    Write-Host ("Created on your desktop: " + $name)
}

New-Shortcut "3D Print Library"               $pythonw "design_browser.py"
New-Shortcut "3D Print Library (web access)"  $python  "design_server.py"
Write-Host ""
Write-Host "Done. To pin the app to the taskbar: start it, right-click its taskbar icon, choose 'Pin to taskbar'."
