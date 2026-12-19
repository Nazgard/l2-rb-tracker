# Build single exe: run .\build_exe.ps1, result is dist\RBTracker.exe
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$py = ".\.venv\Scripts\python.exe"
if (-not (Test-Path $py)) { throw "venv not found: create it and run pip install -r requirements.txt" }
& $py -m pip install -q pyinstaller -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw "pip install pyinstaller failed" }
& $py -m PyInstaller --noconfirm --clean --onefile --windowed --name RBTracker `
    --add-data "bar_profile.json;." `
    --add-data "tessdata;tessdata" `
    --add-binary ".venv\Lib\site-packages\tesserocr.libs\*.dll;tesserocr.libs" `
    --collect-all windows_capture `
    --collect-submodules winrt `
    --collect-all webview `
    rb_tracker.py
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }
Write-Host "Done: dist\RBTracker.exe"
