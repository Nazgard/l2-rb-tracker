# Build single exe: run build_exe.ps1, result is distRBTracker.exe
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$py = ".\.venv\Scripts\python.exe"
& $py -m pip install -q pyinstaller
& $py -m PyInstaller --noconfirm --clean --onefile --windowed --name RBTracker `
    --add-data "bar_profile.json;." `
    --collect-all windows_capture `
    --collect-submodules winrt `
    --collect-all webview `
    rb_tracker.py
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }
Write-Host "Done: dist\RBTracker.exe"
