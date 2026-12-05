# Builds AsusServiceOLED.exe (onefile, no console window) from overlay.py.
# Run this from the speaker-notes-prompter folder:
#   powershell -ExecutionPolicy Bypass -File build_exe.ps1

Set-Location -Path $PSScriptRoot

Write-Host "== Installing build dependencies (requests, websockets, pillow, vosk, pyaudiowpatch, pyinstaller) ==" -ForegroundColor Cyan
python -m pip install --upgrade pip
python -m pip install "requests>=2.28,<3" "websockets>=11,<17" "pillow>=10,<12" "vosk>=0.3.45" "pyaudiowpatch>=0.2.12" "aiortc>=1.14,<2" pyinstaller
if ($LASTEXITCODE -ne 0) {
    Write-Host "pip install failed - fix the error above and re-run." -ForegroundColor Red
    exit 1
}

Write-Host ""
Write-Host "== Building SpeakerNotes.exe (onefile, windowed) ==" -ForegroundColor Cyan
Stop-Process -Name SpeakerNotes -Force -ErrorAction SilentlyContinue
Start-Sleep -Milliseconds 500
# vosk + pyaudiowpatch are bundled for the phone UI's "Record Audio" button
# (system audio -> transcript).
#  - --collect-binaries vosk is required: libvosk.dll and its runtime DLLs are
#    loaded by path, so PyInstaller's import analysis does not find them.
#  - vosk imports tqdm, whose optional pandas / matplotlib hooks would drag
#    those (and numpy) into the exe if they happen to be installed here.
#    Nothing in the exe uses them, so they are excluded to keep it small.
# live_answer + ai_config = the phone-toggled AI answers (client audio -> Gemini /
# Groq). They only need requests + the same vosk/pyaudiowpatch as Record Audio,
# so the exe barely grows. The API key is NOT bundled: it is saved per Windows
# user in %APPDATA%\SpeakerNotes\settings.json from the overlay's settings popup.
# sounddevice (mic voice-sync) and the heavy copilot deps (RealtimeSTT,
# faster-whisper -> torch) stay out: they are optional, and the copilot module
# is not even present in this checkout.
python -m PyInstaller --onefile --windowed --name SpeakerNotes `
    --icon "app.ico" `
    --version-file "version.txt" `
    --add-data "app.ico;." `
    --collect-binaries vosk `
    --hidden-import pyaudiowpatch `
    --hidden-import recorder `
    --hidden-import live_answer `
    --hidden-import ai_config `
    --exclude-module matplotlib `
    --exclude-module pandas `
    --collect-all pylibsrtp `
    --exclude-module scipy `
    --exclude-module IPython `
    --exclude-module ipywidgets `
    --exclude-module sounddevice `
    --exclude-module copilot `
    --exclude-module RealtimeSTT `
    --exclude-module faster_whisper `
    --exclude-module keyboard `
    overlay.py

if ($LASTEXITCODE -ne 0) {
    Write-Host "PyInstaller build failed - see the error above." -ForegroundColor Red
    exit 1
}

if (Test-Path ".env") {
    Copy-Item ".env" "dist\.env" -Force
    Write-Host "Copied .env next to the exe (dist\.env) so Firebase auto-connect still works."
}
if (Test-Path "sample_notes.txt") {
    Copy-Item "sample_notes.txt" "dist\sample_notes.txt" -Force
}
if (Test-Path "app.ico") {
    Copy-Item "app.ico" "dist\app.ico" -Force
}
# Speech model for Record Audio: if one is already unpacked here, ship it next
# to the exe so recording works offline. Otherwise the exe downloads it (~40 MB)
# the first time Record is used.
Get-ChildItem -Directory -Filter "vosk-model*" | ForEach-Object {
    if (-not (Test-Path "dist\$($_.Name)")) {
        Copy-Item $_.FullName "dist\$($_.Name)" -Recurse
        Write-Host "Copied speech model $($_.Name) next to the exe."
    }
}

Write-Host ""
Write-Host "Done. Your exe is at: dist\SpeakerNotes.exe" -ForegroundColor Green
Write-Host "Double-click it, or run: dist\SpeakerNotes.exe sample_notes.txt"
