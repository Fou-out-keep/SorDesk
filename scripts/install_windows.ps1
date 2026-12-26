# SorDesk AI v4.1.0 — One-Line Windows 10/11 Installer (PowerShell, 100% Native Rust Hub)
# Usage:
#   irm https://raw.githubusercontent.com/Fou-out-keep/SorDesk/main/scripts/install_windows.ps1 | iex
param(
    [string]$Version = "v4.1.0",
    [string]$RepoUrl = "https://github.com/Fou-out-keep/SorDesk"
)

$ErrorActionPreference = "Stop"
Write-Host "============================================================"
Write-Host "  SorDesk AI $Version — Windows x64 Rust 原生一键安装"
Write-Host "============================================================"

$SetupName = "sordesk-ai-$Version-windows-x64-setup.exe"
$SetupUrl = "$RepoUrl/releases/download/$Version/$SetupName"
$TmpExe = Join-Path $env:TEMP $SetupName

Write-Host "[1/2] 正在下载 Windows 集成安装包: $SetupUrl ..."
try {
    Invoke-WebRequest -Uri $SetupUrl -OutFile $TmpExe
    Write-Host "[2/2] 正在启动安装向导 ..."
    Start-Process -FilePath $TmpExe -Wait
    Remove-Item -Force $TmpExe -ErrorAction SilentlyContinue
    Write-Host "✅ 安装完成！请打开桌面的 SorDesk AI，在左侧「SorDesk AI」填入大模型接口即可。"
} catch {
    Write-Warning "尚未在 Release 找到 $SetupName，切换为 Rust 原生独立引擎部署模式 ..."
    $HubDir = Join-Path $env:LOCALAPPDATA "SorDeskAI\hub"
    New-Item -ItemType Directory -Force -Path $HubDir | Out-Null
    $HubExe = Join-Path $HubDir "sordesk-hub.exe"
    $HubUrl = "$RepoUrl/releases/download/$Version/sordesk-hub-$Version-windows-x64.exe"
    Invoke-WebRequest -Uri $HubUrl -OutFile $HubExe
    Start-Process -FilePath $HubExe -WorkingDirectory $HubDir -WindowStyle Hidden
    Write-Host "✅ Rust 原生引擎 (sordesk-hub.exe) 已在 127.0.0.1:8770 启动完成！"
}
