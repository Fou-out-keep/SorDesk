# SorDesk AI — One-Line Windows 10/11 Installer (PowerShell)
# Usage:
#   irm https://raw.githubusercontent.com/Fou-out-keep/SorDesk/main/scripts/install_windows.ps1 | iex
param(
    [string]$Version = "v2.7.2",
    [string]$RepoUrl = "https://github.com/Fou-out-keep/SorDesk"
)

$ErrorActionPreference = "Stop"
Write-Host "============================================================"
Write-Host "  SorDesk AI $Version — Windows x64 一键安装"
Write-Host "============================================================"

$SetupName = "sordesk-ai-$Version-windows-x64-setup.exe"
$SetupUrl = "$RepoUrl/releases/download/$Version/$SetupName"
$TmpExe = Join-Path $env:TEMP $SetupName

Write-Host "[1/2] 正在下载 Windows 安装包: $SetupUrl ..."
try {
    Invoke-WebRequest -Uri $SetupUrl -OutFile $TmpExe
    Write-Host "[2/2] 正在启动安装向导 ..."
    Start-Process -FilePath $TmpExe -Wait
    Remove-Item -Force $TmpExe -ErrorAction SilentlyContinue
    Write-Host "✅ 安装完成！请打开桌面的 SorDesk AI，在左侧「SorDesk AI」填入大模型接口即可。"
} catch {
    Write-Warning "尚未在 Release 找到 $SetupName，切换为源码一键部署模式 ..."
    $InstallDir = Join-Path $env:LOCALAPPDATA "SorDeskAI\src"
    if (-not (Test-Path $InstallDir)) {
        git clone --depth 1 "$RepoUrl.git" $InstallDir
    }
    Set-Location $InstallDir
    powershell -ExecutionPolicy Bypass -File "scripts\build_windows_bundle.ps1" -OutDir "..\runtime" -DownloadModels
    Start-Process -FilePath "..\runtime\hub\python\pythonw.exe" -ArgumentList "-m app.run_dual" -WorkingDirectory "..\runtime\hub"
    Write-Host "✅ Windows AI 引擎已在 127.0.0.1:8770 启动完成！"
}
