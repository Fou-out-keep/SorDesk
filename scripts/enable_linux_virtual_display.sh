#!/usr/bin/env bash
# SorDesk AI — Linux Headless (No Physical Monitor) Virtual Display Assistant
#
# Supports TWO modes + full headless boot diagnostics:
#   1) --drm-force [PORT] [MODE]  (RECOMMENDED for AMD/Intel GPUs)
#      Forces an unused HDMI/DP connector ON at kernel boot via `video=<PORT>:<MODE>D`
#      (full GPU hardware acceleration, ¥0 software EDID dummy plug, survives headless reboot).
#   2) --vkms [--persist]         (Immediate, zero reboot)
#      Loads Linux kernel `vkms` virtual KMS display right now (and optionally persists across reboots).
#   3) --status                   Diagnose DRM connectors, vkms, GRUB video= args, and GDM headless readiness.
#   4) --revert                   Remove SorDesk vkms & GRUB video= virtual display settings.
#
# Examples:
#   bash scripts/enable_linux_virtual_display.sh --status
#   sudo bash scripts/enable_linux_virtual_display.sh --drm-force
#   sudo bash scripts/enable_linux_virtual_display.sh --drm-force HDMI-A-1 1920x1080@60
#   sudo bash scripts/enable_linux_virtual_display.sh --vkms --persist
set -euo pipefail

MODE="vkms"
PERSIST=0
FORCE_PORT=""
FORCE_RES="1920x1080@60"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --status)
      MODE="status"
      shift
      ;;
    --vkms)
      MODE="vkms"
      shift
      ;;
    --persist)
      PERSIST=1
      shift
      ;;
    --drm-force)
      MODE="drm-force"
      shift
      if [[ $# -gt 0 && "${1:-}" != --* ]]; then
        FORCE_PORT="$1"
        shift
      fi
      if [[ $# -gt 0 && "${1:-}" != --* ]]; then
        FORCE_RES="$1"
        shift
      fi
      ;;
    --revert)
      MODE="revert"
      shift
      ;;
    -h|--help)
      sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "未知参数: $1 (使用 --help 查看用法)" >&2
      exit 1
      ;;
  esac
done

list_drm_connectors() {
  for f in /sys/class/drm/card*-*/status; do
    [[ -e "$f" ]] || continue
    local name st
    name="$(basename "$(dirname "$f")")"
    st="$(cat "$f" 2>/dev/null || true)"
    printf "  • %-22s : %s\n" "$name" "$st"
  done
}

detect_unused_port() {
  # Prefer unused HDMI-* first, then DP-* (skip Writeback / Virtual)
  local f name port st
  for prefix in HDMI-A HDMI DP; do
    for f in /sys/class/drm/card*-${prefix}-*/status; do
      [[ -e "$f" ]] || continue
      st="$(cat "$f" 2>/dev/null || true)"
      if [[ "$st" == "disconnected" ]]; then
        name="$(basename "$(dirname "$f")")"
        port="${name#card*-}"
        echo "$port"
        return 0
      fi
    done
  done
  return 1
}

check_gdm_headless_readiness() {
  echo ""
  echo "=== 无显示器重启登录界面 (GDM / Wayland) 诊断 ==="
  local sess_type="${XDG_SESSION_TYPE:-unknown}"
  echo "  当前会话类型: ${sess_type}"
  if [[ -f /etc/gdm3/custom.conf ]]; then
    local wayland_line autologin_line
    wayland_line="$(grep -E '^[[:space:]]*WaylandEnable=' /etc/gdm3/custom.conf 2>/dev/null || true)"
    autologin_line="$(grep -E '^[[:space:]]*AutomaticLoginEnable=' /etc/gdm3/custom.conf 2>/dev/null || true)"
    echo "  /etc/gdm3/custom.conf:"
    echo "    WaylandEnable        : ${wayland_line:-默认启用 Wayland}"
    echo "    AutomaticLoginEnable : ${autologin_line:-未开启}"
    if [[ -z "$wayland_line" || "$wayland_line" != *"false"* ]]; then
      if [[ -z "$autologin_line" || "$autologin_line" != *"true"* ]]; then
        echo ""
        echo "  ⚠️ 注意（Wayland 无头重启必看）："
        echo "     GNOME Wayland 在未进入桌面前的 GDM 登录界面无法启动 PipeWire 录屏。"
        echo "     如果你需要【拔掉显示器重启电脑后直接手机远程连接】，请二选一："
        echo "       方案 1（推荐，保留 Wayland）：编辑 /etc/gdm3/custom.conf 在 [daemon] 下开启自动登录："
        echo "         AutomaticLoginEnable=true"
        echo "         AutomaticLogin=${SUDO_USER:-$USER}"
        echo "       方案 2（支持远程直接看登录界面）：在 [daemon] 下切到 X11："
        echo "         WaylandEnable=false"
      else
        echo "  ✅ 已开启 GDM 自动登录，配合虚拟显示器可实现无显示器重启直连！"
      fi
    else
      echo "  ✅ 已切换为 X11 会话，配合虚拟显示器可直接远程访问登录界面与桌面！"
    fi
  fi
}

if [[ "$MODE" == "status" ]]; then
  echo "============================================================"
  echo "  SorDesk AI — Linux 无头虚拟显示器状态诊断"
  echo "============================================================"
  echo "内核版本: $(uname -r)"
  if [[ -d /sys/module/vkms ]]; then
    echo "VKMS 内核模块: ✅ 已加载"
  else
    echo "VKMS 内核模块: ❌ 未加载"
  fi
  echo "GRUB 当前启动参数:"
  grep -E '^GRUB_CMDLINE_LINUX' /etc/default/grub 2>/dev/null || true
  echo ""
  echo "DRM 显示输出接口列表:"
  list_drm_connectors
  check_gdm_headless_readiness
  exit 0
fi

if [[ "$MODE" == "revert" ]]; then
  echo "正在清理 SorDesk AI 虚拟显示器配置 (需要 sudo 权限) ..."
  sudo rm -f /etc/modules-load.d/sordesk-vkms.conf
  if [[ -f /etc/default/grub ]]; then
    sudo cp /etc/default/grub "/etc/default/grub.sordesk.bak.$(date +%Y%m%d%H%M%S)"
    sudo sed -i -E 's/[[:space:]]*video=[A-Za-z0-9_-]+:[0-9]+x[0-9]+(@[0-9]+)?D//g' /etc/default/grub
    sudo update-grub
  fi
  echo "✅ 已恢复默认配置，重启后生效。"
  exit 0
fi

if [[ "$MODE" == "drm-force" ]]; then
  echo "============================================================"
  echo "  SorDesk AI — 硬件 GPU 加速无头虚拟显示器 (DRM video=...D)"
  echo "============================================================"
  if [[ -z "$FORCE_PORT" ]]; then
    FORCE_PORT="$(detect_unused_port || true)"
  fi
  if [[ -z "$FORCE_PORT" ]]; then
    echo "❌ 未自动检测到空闲的 disconnected HDMI/DP 接口，请手动指定接口名，例如："
    echo "   sudo bash $0 --drm-force HDMI-A-1 1920x1080@60"
    echo "当前接口列表："
    list_drm_connectors
    exit 1
  fi

  VIDEO_ARG="video=${FORCE_PORT}:${FORCE_RES}D"
  echo "目标接口: ${FORCE_PORT}  ->  内核参数: ${VIDEO_ARG}"
  if [[ ! -f /etc/default/grub ]]; then
    echo "❌ 未找到 /etc/default/grub（非 GRUB 引导系统），请手动把 ${VIDEO_ARG} 加入内核启动参数。"
    exit 1
  fi

  if grep -q "${VIDEO_ARG}" /etc/default/grub; then
    echo "✅ /etc/default/grub 已包含 ${VIDEO_ARG}，无需重复写入。"
  else
    BAK="/etc/default/grub.sordesk.bak.$(date +%Y%m%d%H%M%S)"
    echo "[1/2] 备份 /etc/default/grub -> ${BAK} 并写入 ${VIDEO_ARG} ..."
    sudo cp /etc/default/grub "$BAK"
    sudo python3 - "$VIDEO_ARG" <<'PY'
import re, sys
arg = sys.argv[1]
path = "/etc/default/grub"
txt = open(path, "r", encoding="utf-8").read()
# Replace any previous forced-D video arg on the same port or append cleanly
port = arg.split("=")[1].split(":")[0]
def repl(m):
    val = m.group(1)
    val = re.sub(rf"\s*video={re.escape(port)}:[^\s\"]+", "", val).strip()
    new_val = (val + " " + arg).strip()
    return f'GRUB_CMDLINE_LINUX_DEFAULT="{new_val}"'
new_txt, n = re.subn(r'^GRUB_CMDLINE_LINUX_DEFAULT="([^"]*)"', repl, txt, count=1, flags=re.M)
if n == 0:
    new_txt = txt.rstrip() + f'\nGRUB_CMDLINE_LINUX_DEFAULT="{arg}"\n'
open(path, "w", encoding="utf-8").write(new_txt)
PY
    echo "[2/2] 更新 GRUB 引导配置 (update-grub) ..."
    sudo update-grub
    echo "✅ 已写入 GPU 硬件加速虚拟显示器参数：${VIDEO_ARG}"
    echo "   重启后即使不插物理显示器，GPU 也会常驻一块 ${FORCE_RES} 硬件虚拟屏！"
  fi
  check_gdm_headless_readiness
  exit 0
fi

# Default: --vkms (zero reboot)
echo "============================================================"
echo "  SorDesk AI — Linux 虚拟显示器 (VKMS 即时热启用)"
echo "============================================================"

if [[ -d /sys/module/vkms ]]; then
  echo "✅ vkms 虚拟显示内核模块已加载。"
else
  if ! modinfo vkms >/dev/null 2>&1; then
    echo "❌ 当前内核 ($(uname -r)) 未包含 vkms 模块，请改用硬件接口强制模式：sudo bash $0 --drm-force"
    exit 1
  fi
  echo "[1/2] 正在加载内核 vkms 虚拟显示器模块 (需要 sudo 权限) ..."
  sudo modprobe vkms
  echo "✅ vkms 加载成功！"
fi

if [[ "$PERSIST" -eq 1 ]]; then
  echo "[2/2] 写入开机自启配置 /etc/modules-load.d/sordesk-vkms.conf ..."
  echo "vkms" | sudo tee /etc/modules-load.d/sordesk-vkms.conf >/dev/null
  echo "✅ 已配置开机自动加载 vkms 虚拟显示器。"
fi

echo ""
echo "当前 DRM 显示输出状态："
list_drm_connectors
check_gdm_headless_readiness
echo ""
echo "提示：如需最佳硬件编码性能（不走软件合成），推荐改用："
echo "      sudo bash scripts/enable_linux_virtual_display.sh --drm-force"
