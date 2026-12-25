# SorDesk AI v2.7 — Windows Host Bundle Builder (Embedded Python + Hub + CPU Models)
# Usage on Windows 10/11 (PowerShell):
#   powershell -ExecutionPolicy Bypass -File scripts\build_windows_bundle.ps1 -OutDir build\win_bundle
param(
    [string]$OutDir = "build\win_bundle",
    [string]$PythonVersion = "3.12.8",
    [switch]$DownloadModels = $false
)

$ErrorActionPreference = "Stop"
$RepoRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
$TargetDir = Join-Path $RepoRoot $OutDir
$HubDir = Join-Path $TargetDir "hub"
$PyDir = Join-Path $HubDir "python"

Write-Host "[1/5] Preparing clean output directory: $HubDir"
if (Test-Path $TargetDir) { Remove-Item -Recurse -Force $TargetDir }
New-Item -ItemType Directory -Force -Path $PyDir | Out-Null

# 1. Download official embeddable Python 3.12 x64 (zero system Python needed for end users!)
$PyZip = Join-Path $env:TEMP "python-$PythonVersion-embed-amd64.zip"
if (-not (Test-Path $PyZip)) {
    $PyUrl = "https://www.python.org/ftp/python/$PythonVersion/python-$PythonVersion-embed-amd64.zip"
    Write-Host "[2/5] Downloading embeddable Python $PythonVersion from $PyUrl ..."
    Invoke-WebRequest -Uri $PyUrl -OutFile $PyZip
}
Expand-Archive -Path $PyZip -DestinationPath $PyDir -Force

# Enable site-packages & parent hub directory in python312._pth
$PthFile = Get-ChildItem -Path $PyDir -Filter "python*._pth" | Select-Object -First 1
if ($PthFile) {
    $Lines = Get-Content $PthFile.FullName | ForEach-Object {
        if ($_ -match "^#\s*import site") { "import site" } else { $_ }
    }
    $Lines += ".."
    Set-Content -Path $PthFile.FullName -Value $Lines -Encoding ASCII
}

# Bootstrap pip inside embeddable Python
$GetPip = Join-Path $env:TEMP "get-pip.py"
if (-not (Test-Path $GetPip)) {
    Invoke-WebRequest -Uri "https://bootstrap.pypa.io/get-pip.py" -OutFile $GetPip
}
$PyExe = Join-Path $PyDir "python.exe"
& $PyExe $GetPip --no-warn-script-location

Write-Host "[3/5] Installing Python + Windows DXGI/UIA dependencies ..."
& $PyExe -m pip install --upgrade pip --no-warn-script-location
& $PyExe -m pip install -r (Join-Path $RepoRoot "requirements-windows.txt") --no-warn-script-location

Write-Host "[4/5] Copying SorDesk AI engine files ..."
Copy-Item -Recurse -Force (Join-Path $RepoRoot "app") (Join-Path $HubDir "app")
Copy-Item -Force (Join-Path $RepoRoot "config.example.env") (Join-Path $HubDir "config.example.env")
Copy-Item -Force (Join-Path $RepoRoot "requirements.txt") (Join-Path $HubDir "requirements.txt")
Copy-Item -Force (Join-Path $RepoRoot "requirements-windows.txt") (Join-Path $HubDir "requirements-windows.txt")
if (Test-Path (Join-Path $RepoRoot "assets\sordesk-ai.ico")) {
    Copy-Item -Force (Join-Path $RepoRoot "assets\sordesk-ai.ico") (Join-Path $HubDir "sordesk-ai.ico")
}
New-Item -ItemType Directory -Force -Path (Join-Path $HubDir "data"), (Join-Path $HubDir "logs") | Out-Null

# Copy optional pre-downloaded CPU base models if present or requested
$LocalModels = Join-Path $RepoRoot "data\models"
if (Test-Path $LocalModels) {
    Write-Host "[5/5] Copying local CPU base models ..."
    Copy-Item -Recurse -Force $LocalModels (Join-Path $HubDir "data\models")
} elseif ($DownloadModels) {
    Write-Host "[5/5] Downloading 250 MB CPU base models (VAD + Smart Turn + PP-OCRv6 + SenseVoice) ..."
    & $PyExe -c @"
import pathlib, tarfile, urllib.request
root = pathlib.Path(r'$HubDir') / 'data' / 'models'
files = [
    ('https://hf-mirror.com/pipecat-ai/smart-turn-v3/resolve/main/smart-turn-v3.2-cpu.onnx', root / 'smart-turn-v3/smart-turn-v3.2-cpu.onnx'),
    ('https://github.com/snakers4/silero-vad/raw/master/src/silero_vad/data/silero_vad.onnx', root / 'silero-vad/silero_vad.onnx'),
    ('https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.10.0/onnx/PP-OCRv6/det/PP-OCRv6_det_small.onnx', root / 'ppocr-v6/PP-OCRv6_det_small.onnx'),
    ('https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.10.0/onnx/PP-OCRv6/rec/PP-OCRv6_rec_small.onnx', root / 'ppocr-v6/PP-OCRv6_rec_small.onnx'),
]
for url, dst in files:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not dst.exists():
        print('Downloading', dst.name)
        urllib.request.urlretrieve(url, dst)
sv_dir = root / 'sensevoice' / 'sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17'
if not (sv_dir / 'model.int8.onnx').exists():
    sv_dir.parent.mkdir(parents=True, exist_ok=True)
    tbz = sv_dir.parent / 'sensevoice.tar.bz2'
    urllib.request.urlretrieve('https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17.tar.bz2', tbz)
    with tarfile.open(tbz, 'r:bz2') as tf:
        tf.extractall(sv_dir.parent)
    tbz.unlink()
"@
}

# Create clean silent launcher VBS/BAT for Windows Startup & RustDesk AI auto-launch
Set-Content -Path (Join-Path $HubDir "start_hub.bat") -Encoding ASCII -Value @"
@echo off
cd /d "%~dp0"
if not exist config.env copy /Y config.example.env config.env >nul
start "" /B "%~dp0python\pythonw.exe" -m app.run_dual
"@

Write-Host "Windows hub bundle ready at: $TargetDir"
