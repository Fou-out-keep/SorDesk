# SorDesk AI — Windows 10/11 Virtual Display (IDD) Helper
# Enables headless virtual monitor & hardware privacy screen on Windows without an HDMI dummy plug.
# Usage (Run as Administrator in PowerShell):
#   powershell -ExecutionPolicy Bypass -File scripts\setup_windows_virtual_display.ps1
param(
    [switch]$CheckOnly = $false
)

$ErrorActionPreference = "Stop"
Write-Host "============================================================"
Write-Host "  SorDesk AI — Windows 虚拟显示器 (IDD) 检测与配置"
Write-Host "============================================================"

$Drivers = (pnputil /enum-drivers 2>$null) -join "`n"
$HasIdd = ($Drivers -match "rustdeskidd|amyuni|iddsampledriver|parsec")

if ($HasIdd) {
    Write-Host "✅ 检测到已安装虚拟显示器驱动 (IDD)，可直接在远程桌面工具栏启用虚拟显示器与隐私模式。" -ForegroundColor Green
    exit 0
}

Write-Host "ℹ️ 未检测到已安装的虚拟显示器驱动。" -ForegroundColor Yellow
if ($CheckOnly) {
    exit 1
}

$Candidates = @(
    (Join-Path $env:ProgramFiles "SorDesk AI\rustdesk.exe"),
    (Join-Path $env:ProgramFiles "Recommend AI\rustdesk.exe"),
    (Join-Path $env:ProgramFiles "RustDesk\rustdesk.exe")
)
$ClientExe = $Candidates | Where-Object { Test-Path $_ } | Select-Object -First 1

if ($ClientExe) {
    Write-Host "检测到桌面客户端: $ClientExe"
    Write-Host "操作步骤："
    Write-Host "  1. 打开 SorDesk AI 桌面端 -> 设置 -> 显示 -> 勾选「启用虚拟显示器 (Amyuni/IDD)」"
    Write-Host "  2. 远程连接后，在顶部工具栏显示器图标即可一键新建 1080P/2K 虚拟屏或开启隐私模式。"
} else {
    Write-Host "请先运行 SorDesk AI Windows 安装包，安装后在「设置 -> 显示」一键启用内置虚拟显示器驱动。"
}
