from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
import time
from typing import Any

from .config import ROOT_DIR

logger = logging.getLogger("recommend.tunnel")

CLOUDFLARED_BIN = ROOT_DIR / "tools" / "cloudflared" / "cloudflared"
LHR_URL_RE = re.compile(r"https://[a-z0-9.-]+\.lhr\.life")
CF_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


class QuickTunnelManager:
    """
    Provides instant zero-VPN-conflict public HTTPS access to localhost:8770 so
    mobile/Windows can connect over 5G AND while a mobile proxy/VPN is active.
    Uses SSH reverse HTTPS tunnel (localhost.run) as primary, with cloudflared fallback.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._url: str = ""
        self._provider: str = ""
        self._state: str = "stopped"  # stopped | starting | active | error
        self._error: str = ""
        self._started_at: float = 0.0

    def available(self) -> bool:
        return bool(shutil.which("ssh") or (CLOUDFLARED_BIN.exists() and os.access(CLOUDFLARED_BIN, os.X_OK)))

    def status(self) -> dict[str, Any]:
        with self._lock:
            alive = self._proc is not None and self._proc.poll() is None
            if not alive and self._state in ("starting", "active"):
                self._state = "stopped"
                self._url = ""
            return {
                "available": self.available(),
                "provider": self._provider if alive else "",
                "state": self._state,
                "active": alive and bool(self._url),
                "url": self._url if alive else "",
                "error": self._error,
            }

    def _spawn_and_wait(
        self,
        cmd: list[str],
        url_re: re.Pattern[str],
        provider: str,
        timeout: float,
    ) -> bool:
        env = os.environ.copy()
        for k in ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
            env.pop(k, None)

        ready_evt = threading.Event()
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=env,
            )
        except Exception as exc:
            with self._lock:
                self._error = f"启动 {provider} 失败: {exc}"
            return False

        with self._lock:
            self._proc = proc
            self._provider = provider
            self._started_at = time.time()

        def _reader() -> None:
            assert proc.stdout is not None
            try:
                for line in proc.stdout:
                    line = line.strip()
                    if not line:
                        continue
                    m = url_re.search(line)
                    if m:
                        with self._lock:
                            if self._proc is proc:
                                self._url = m.group(0)
                                self._state = "active"
                                self._error = ""
                        logger.info("HTTPS tunnel active (%s): %s", provider, m.group(0))
                        ready_evt.set()
            except Exception:
                pass
            finally:
                with self._lock:
                    if self._proc is proc:
                        if not self._url:
                            self._state = "error"
                            self._error = self._error or f"{provider} 隧道连接失败"
                        else:
                            self._state = "stopped"
                            self._url = ""
                ready_evt.set()

        threading.Thread(target=_reader, name=f"tunnel-{provider}", daemon=True).start()
        ready_evt.wait(timeout=timeout)
        with self._lock:
            ok = bool(self._proc is proc and proc.poll() is None and self._url)
        if not ok:
            self.stop()
        return ok

    def start(self, local_port: int = 8770, timeout: float = 12.0) -> dict[str, Any]:
        if not self.available():
            with self._lock:
                self._state = "error"
                self._error = "未找到 ssh 或 cloudflared"
            return self.status()

        with self._lock:
            if self._proc is not None and self._proc.poll() is None and self._url:
                return self.status()
            self.stop()
            self._state = "starting"
            self._error = ""
            self._url = ""

        # 1) Primary: localhost.run SSH reverse HTTPS tunnel (zero 429, instant TLS)
        if shutil.which("ssh"):
            ssh_cmd = [
                "ssh",
                "-T",
                "-o",
                "BatchMode=yes",
                "-o",
                "StrictHostKeyChecking=no",
                "-o",
                "UserKnownHostsFile=/dev/null",
                "-o",
                "ConnectTimeout=8",
                "-o",
                "ServerAliveInterval=20",
                "-o",
                "ServerAliveCountMax=3",
                "-R",
                f"80:127.0.0.1:{local_port}",
                "nokey@localhost.run",
            ]
            if self._spawn_and_wait(ssh_cmd, LHR_URL_RE, "localhost.run", timeout=timeout):
                return self.status()

        # 2) Fallback: cloudflared Quick Tunnel
        if CLOUDFLARED_BIN.exists() and os.access(CLOUDFLARED_BIN, os.X_OK):
            cf_cmd = [
                str(CLOUDFLARED_BIN),
                "tunnel",
                "--no-autoupdate",
                "--protocol",
                "http2",
                "--url",
                f"http://127.0.0.1:{local_port}",
            ]
            if self._spawn_and_wait(cf_cmd, CF_URL_RE, "cloudflared", timeout=timeout):
                return self.status()

        with self._lock:
            self._state = "error"
            self._error = "外网隧道建立失败，请检查网络连接（同热点/Wi-Fi 可继续用局域网地址）"
        return self.status()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            proc = self._proc
            self._proc = None
            self._url = ""
            self._provider = ""
            self._state = "stopped"
            self._error = ""
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        return self.status()


tunnel_mgr = QuickTunnelManager()
