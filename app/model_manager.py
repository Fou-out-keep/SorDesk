from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from .config import LOGS_DIR, MODELS_DIR, ROOT_DIR, config

logger = logging.getLogger("recommend.models")

ENGINES_DIR = ROOT_DIR / "engines"


def find_llama_server_bin() -> Path | None:
    """
    Locate a modern Vulkan/HIP `llama-server` binary cleanly across any machine:
      1. Explicit `LLAMA_SERVER_BIN` env var override
      2. Self-contained `recommend/engines/llama-vulkan/llama-server` (supports Qwen3-ASR + MAI-UI!)
      3. Locally built `llama.cpp-omni` binaries
      4. `llama-server` on system PATH
    """
    candidates: list[Path] = []
    env_bin = os.environ.get("LLAMA_SERVER_BIN", "").strip()
    if env_bin:
        candidates.append(Path(env_bin).expanduser())
    candidates.extend(
        [
            ENGINES_DIR / "llama-vulkan" / "llama-server",
            ENGINES_DIR / "llama.cpp-omni" / "build-hip" / "bin" / "llama-server",
            ENGINES_DIR / "llama.cpp-omni" / "build-vulkan" / "bin" / "llama-server",
        ]
    )
    for p in candidates:
        if p.exists() and os.access(p, os.X_OK):
            return p
    which = shutil.which("llama-server")
    return Path(which) if which else None


def find_llama_omni_server_bin() -> Path | None:
    candidates = [
        ENGINES_DIR / "llama.cpp-omni" / "build-hip" / "bin" / "llama-omni-server",
        ENGINES_DIR / "llama.cpp-omni" / "build-vulkan" / "bin" / "llama-omni-server",
    ]
    for p in candidates:
        if p.exists() and os.access(p, os.X_OK):
            return p
    return None


def read_gtt_memory_gb() -> tuple[float, float, float]:
    """Read AMD unified GTT (total_gb, used_gb, free_gb) directly from sysfs (~0.2ms)."""
    try:
        for card in sorted(Path("/sys/class/drm").glob("card*/device")):
            tot_p = card / "mem_info_gtt_total"
            used_p = card / "mem_info_gtt_used"
            if tot_p.exists() and used_p.exists():
                tot = int(tot_p.read_text().strip()) / (1024**3)
                used = int(used_p.read_text().strip()) / (1024**3)
                if tot > 1.0:
                    return round(tot, 2), round(used, 2), round(max(0.0, tot - used), 2)
    except Exception:
        pass
    return 0.0, 0.0, 0.0


@dataclass
class ManagedModelSpec:
    name: str
    port: int
    health_path: str
    idle_timeout_sec: int
    build_cmd: Any  # Callable[[], tuple[list[str], Path | None, dict[str, str]]]
    startup_timeout_sec: float = 90.0
    gpu_heavy: bool = True
    estimated_gtt_gb: float = 8.0
    proc: subprocess.Popen | None = None
    last_used: float = 0.0
    state: str = "stopped"  # stopped | starting | ready | error
    last_error: str = ""
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class OnDemandModelManager:
    """
    On-demand lifecycle manager for v2.0 local engines (MAI-UI-8B, MiniCPM-o 4.5, etc.).
    Guarantees 0% idle GPU contention with kllmq Qwen4-35B by auto-unloading idle models
    and enforcing GTT headroom protection before starting heavy GPU models.
    """

    def __init__(self) -> None:
        self._http = httpx.AsyncClient(timeout=3.0, trust_env=False)
        self._reaper_task: asyncio.Task | None = None
        self._specs: dict[str, ManagedModelSpec] = {
            "qwen3_asr": ManagedModelSpec(
                name="qwen3_asr",
                port=config.asr_gpu_port,
                health_path="/health",
                idle_timeout_sec=1800,
                build_cmd=self._build_qwen3_asr_cmd,
                startup_timeout_sec=45.0,
                gpu_heavy=True,
                estimated_gtt_gb=2.8,
            ),
            "mai_ui": ManagedModelSpec(
                name="mai_ui",
                port=8007,
                health_path="/health",
                idle_timeout_sec=180,
                build_cmd=self._build_mai_ui_cmd,
                startup_timeout_sec=60.0,
                gpu_heavy=True,
                estimated_gtt_gb=7.5,
            ),
            "minicpm_omni": ManagedModelSpec(
                name="minicpm_omni",
                port=8005,
                health_path="/health",
                idle_timeout_sec=300,
                build_cmd=self._build_minicpm_omni_cmd,
                startup_timeout_sec=120.0,
                gpu_heavy=True,
                estimated_gtt_gb=11.5,
            ),
        }

    def _build_qwen3_asr_cmd(self) -> tuple[list[str], Path | None, dict[str, str]]:
        server_bin = find_llama_server_bin()
        if not server_bin:
            raise RuntimeError("未找到支持 Qwen3-ASR 的 llama-server 可执行文件")
        mdir = MODELS_DIR / "qwen3-asr-1.7b"
        model_path = mdir / "Qwen3-ASR-1.7B-Q8_0.gguf"
        mmproj_path = mdir / "mmproj-Qwen3-ASR-1.7B-Q8_0.gguf"
        if not model_path.exists() or not mmproj_path.exists():
            raise RuntimeError(f"Qwen3-ASR-1.7B 权重不完整，请检查 {mdir}")
        cmd = [
            str(server_bin),
            "-m", str(model_path),
            "--mmproj", str(mmproj_path),
            "--alias", "Qwen3-ASR-1.7B",
            "--host", "127.0.0.1",
            "--port", str(config.asr_gpu_port),
            "-c", "4096",
            "-np", "1",
            "-ngl", "99",
            "-fa", "on",
            "-t", "8",
        ]
        env = os.environ.copy()
        env["LD_LIBRARY_PATH"] = f"{server_bin.parent}:{env.get('LD_LIBRARY_PATH', '')}"
        return cmd, server_bin.parent, env

    def _build_mai_ui_cmd(self) -> tuple[list[str], Path | None, dict[str, str]]:
        server_bin = find_llama_server_bin()
        if not server_bin:
            raise RuntimeError("未找到 llama-server 可执行文件")
        mdir = MODELS_DIR / "mai-ui-8b"
        model_path = mdir / "MAI-UI-8B.Q4_K_M.gguf"
        mmproj_path = mdir / "MAI-UI-8B.mmproj-Q8_0.gguf"
        if not mmproj_path.exists():
            mmproj_path = mdir / "MAI-UI-8B.mmproj-f16.gguf"
        if not model_path.exists() or not mmproj_path.exists():
            raise RuntimeError(f"MAI-UI-8B 权重不完整，请检查 {mdir}")
        cmd = [
            str(server_bin),
            "-m", str(model_path),
            "--mmproj", str(mmproj_path),
            "--alias", "MAI-UI-8B",
            "--host", "127.0.0.1",
            "--port", "8007",
            "-c", "6144",
            "--image-min-tokens", "1024",
            "--image-max-tokens", "2048",
            "-np", "1",
            "-ngl", "99",
            "-fa", "on",
            "-t", "8",
        ]
        env = os.environ.copy()
        env["LD_LIBRARY_PATH"] = f"{server_bin.parent}:{env.get('LD_LIBRARY_PATH', '')}"
        return cmd, server_bin.parent, env

    def _build_minicpm_omni_cmd(self) -> tuple[list[str], Path | None, dict[str, str]]:
        omni_bin = find_llama_omni_server_bin()
        if not omni_bin:
            raise RuntimeError("未找到编译好的 llama-omni-server 可执行文件")
        mdir = MODELS_DIR / "minicpm-o-4.5"
        model_path = mdir / "MiniCPM-o-4_5-Q4_K_M.gguf"
        if not model_path.exists():
            raise RuntimeError(f"MiniCPM-o 4.5 权重未就绪: {model_path}")
        omni_root = ENGINES_DIR / "llama.cpp-omni"
        cmd = [
            str(omni_bin),
            "-m", str(model_path),
            "--host", "127.0.0.1",
            "--port", "8005",
            "-ngl", "99",
            "-c", "8192",
            "-t", "8",
        ]
        env = os.environ.copy()
        env["LD_LIBRARY_PATH"] = f"{omni_bin.parent}:{env.get('LD_LIBRARY_PATH', '')}"
        return cmd, omni_root, env

    def start_reaper(self) -> None:
        if self._reaper_task is None or self._reaper_task.done():
            self._reaper_task = asyncio.create_task(self._reaper_loop())

    async def _reaper_loop(self) -> None:
        while True:
            await asyncio.sleep(20.0)
            now = time.time()
            for spec in self._specs.values():
                if spec.proc is not None and spec.proc.poll() is None:
                    if spec.last_used > 0 and (now - spec.last_used) > spec.idle_timeout_sec:
                        logger.info(
                            "Auto-unloading idle GPU model '%s' (idle %.0fs > %ds)",
                            spec.name,
                            now - spec.last_used,
                            spec.idle_timeout_sec,
                        )
                        await self.stop(spec.name)

    async def _is_healthy(self, spec: ManagedModelSpec) -> bool:
        try:
            r = await self._http.get(f"http://127.0.0.1:{spec.port}{spec.health_path}", timeout=1.2)
            return r.status_code == 200
        except Exception:
            return False

    def touch(self, name: str) -> None:
        spec = self._specs.get(name)
        if spec:
            spec.last_used = time.time()

    def get_pid(self, name: str) -> int | None:
        spec = self._specs.get(name)
        if spec and spec.proc is not None and spec.proc.poll() is None:
            return spec.proc.pid
        return None

    async def ensure_started(self, name: str) -> str:
        spec = self._specs[name]
        spec.last_used = time.time()
        if await self._is_healthy(spec):
            spec.state = "ready"
            return f"http://127.0.0.1:{spec.port}"

        async with spec.lock:
            spec.last_used = time.time()
            if await self._is_healthy(spec):
                spec.state = "ready"
                return f"http://127.0.0.1:{spec.port}"

            # Clean stale crashed process
            if spec.proc is not None and spec.proc.poll() is not None:
                spec.proc = None

            # GTT memory headroom guard: if starting a gpu_heavy model would approach GTT ceiling,
            # automatically evict other idle gpu_heavy models (never touches external kllmq!)
            if spec.gpu_heavy:
                tot_gb, used_gb, free_gb = read_gtt_memory_gb()
                needed_gb = spec.estimated_gtt_gb + 3.0
                if tot_gb > 0 and free_gb < needed_gb:
                    logger.warning(
                        "GTT headroom tight before starting '%s': free=%.1fGiB < needed=%.1fGiB (used=%.1f/%.1fGiB); checking evictable models",
                        spec.name,
                        free_gb,
                        needed_gb,
                        used_gb,
                        tot_gb,
                    )
                    for other_name, other in self._specs.items():
                        if other_name != spec.name and other.gpu_heavy and other.proc is not None and other.proc.poll() is None:
                            logger.info("Evicting GPU model '%s' to make room for '%s'", other_name, spec.name)
                            await self.stop(other_name)
                            await asyncio.sleep(0.6)
                            _, _, free_gb = read_gtt_memory_gb()
                            if free_gb >= needed_gb:
                                break

            spec.state = "starting"
            spec.last_error = ""
            try:
                cmd, cwd, env = spec.build_cmd()
            except Exception as exc:
                spec.state = "error"
                spec.last_error = str(exc)
                raise

            log_file = LOGS_DIR / f"model_{name}.log"
            lf = open(log_file, "ab")
            logger.info("Starting on-demand model '%s' on :%d -> %s", name, spec.port, " ".join(cmd[:6]))
            spec.proc = subprocess.Popen(
                cmd,
                cwd=str(cwd) if cwd else None,
                env=env,
                stdout=lf,
                stderr=lf,
                start_new_session=True,
            )
            lf.close()

            deadline = time.time() + spec.startup_timeout_sec
            while time.time() < deadline:
                if spec.proc.poll() is not None:
                    spec.state = "error"
                    tail = ""
                    try:
                        tail = log_file.read_text(encoding="utf-8", errors="ignore")[-400:]
                    except Exception:
                        pass
                    spec.last_error = f"进程提前退出 (code={spec.proc.returncode}): {tail}"
                    spec.proc = None
                    raise RuntimeError(spec.last_error)
                if await self._is_healthy(spec):
                    spec.state = "ready"
                    spec.last_used = time.time()
                    logger.info("Model '%s' ready on :%d", name, spec.port)
                    return f"http://127.0.0.1:{spec.port}"
                await asyncio.sleep(0.5)

            await self.stop(name)
            spec.state = "error"
            spec.last_error = f"启动超时 ({spec.startup_timeout_sec:.0f}s)"
            raise RuntimeError(spec.last_error)

    async def stop(self, name: str) -> None:
        spec = self._specs.get(name)
        if not spec:
            return
        proc = spec.proc
        spec.proc = None
        spec.state = "stopped"
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                for _ in range(15):
                    if proc.poll() is not None:
                        break
                    await asyncio.sleep(0.2)
                if proc.poll() is None:
                    proc.kill()
            except Exception as exc:
                logger.warning("Failed to stop model '%s': %s", name, exc)

    async def stop_all(self) -> None:
        if self._reaper_task and not self._reaper_task.done():
            self._reaper_task.cancel()
        for name in list(self._specs.keys()):
            await self.stop(name)

    async def status(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        now = time.time()
        for name, spec in self._specs.items():
            alive = spec.proc is not None and spec.proc.poll() is None
            healthy = await self._is_healthy(spec)
            if healthy:
                spec.state = "ready"
            elif not alive and spec.state == "ready":
                spec.state = "stopped"
            files_ready = False
            try:
                spec.build_cmd()
                files_ready = True
            except Exception:
                files_ready = False
            out[name] = {
                "state": spec.state,
                "ready": healthy,
                "files_ready": files_ready,
                "port": spec.port,
                "pid": spec.proc.pid if alive and spec.proc else None,
                "idle_sec": int(now - spec.last_used) if (healthy and spec.last_used > 0) else 0,
                "idle_timeout_sec": spec.idle_timeout_sec,
                "error": spec.last_error,
            }
        return out


model_manager = OnDemandModelManager()
