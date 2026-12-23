from __future__ import annotations

import json
import os
import secrets
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
MODELS_DIR = DATA_DIR / "models"
LOGS_DIR = ROOT_DIR / "logs"
CONFIG_ENV_PATH = ROOT_DIR / "config.env"
SETTINGS_JSON_PATH = DATA_DIR / "settings.json"
TOKEN_FILE_PATH = DATA_DIR / "auth_token.txt"
RESTORE_TOKEN_PATH = DATA_DIR / "portal_restore_token.txt"


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        values[k] = v
    return values


class AppConfig:
    def __init__(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        MODELS_DIR.mkdir(parents=True, exist_ok=True)
        LOGS_DIR.mkdir(parents=True, exist_ok=True)

        env_file = _parse_env_file(CONFIG_ENV_PATH)

        def get(key: str, default: str = "") -> str:
            return os.environ.get(key, env_file.get(key, default))

        self.host: str = get("HOST", "0.0.0.0")
        self.port: int = int(get("PORT", "8770"))

        self.local_llm_base_url: str = get("LOCAL_LLM_BASE_URL", "http://127.0.0.1:8731/v1").rstrip("/")
        self.local_llm_api_key: str = get("LOCAL_LLM_API_KEY", "")
        self.local_llm_model: str = get("LOCAL_LLM_MODEL", "kllmq-qwen4-35b-a3b")
        self.local_ocr_url: str = get("LOCAL_OCR_URL", "http://127.0.0.1:8002").rstrip("/")

        # OpenAI official or relay endpoint
        self.openai_base_url: str = get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        self.openai_api_key: str = get("OPENAI_API_KEY", "")
        self.openai_model: str = get("OPENAI_MODEL", "gpt-4o")

        # Cloud Gemini
        self.gemini_api_key: str = get("GEMINI_API_KEY", "")
        self.gemini_model: str = get("GEMINI_MODEL", "gemini-2.5-flash")
        self.default_brain_mode: str = get("DEFAULT_BRAIN_MODE", "local")

        self.chrome_cdp_url: str = get("CHROME_CDP_URL", "http://127.0.0.1:9222").rstrip("/")
        self.freefall_bin: str = get(
            "FREEFALL_BIN",
            str(ROOT_DIR / "tools" / "freefall" / "Freefall-linux-x86_64.AppImage"),
        )

        self.asr_engine: str = get("ASR_ENGINE", "qwen3-asr-1.7b")
        self.asr_language: str = get("ASR_LANGUAGE", "zh")
        self.asr_gpu_enabled: bool = get("ASR_GPU_ENABLED", "true").lower() in ("1", "true", "yes")
        self.asr_gpu_port: int = int(get("ASR_GPU_PORT", "8006"))
        self.workspace_roots: str = get("WORKSPACE_ROOTS", "")

        # Recommend v2.1 hands-free precision & dual-brain controls (100% local by default, TTS off)
        self.omni_front_mode: str = get("OMNI_FRONT_MODE", "precision")  # precision | duplex | modular | cloud_realtime
        self.short_thinking_enabled: bool = get("SHORT_THINKING_ENABLED", "true").lower() in ("1", "true", "yes")
        self.mai_ui_enabled: bool = get("MAI_UI_ENABLED", "true").lower() in ("1", "true", "yes")
        self.tts_enabled: bool = get("TTS_ENABLED", "false").lower() in ("1", "true", "yes")
        self.cloud_realtime_enabled: bool = get("CLOUD_REALTIME_ENABLED", "false").lower() in ("1", "true", "yes")

        self.stream_fps: int = max(2, min(30, int(get("STREAM_FPS", "15"))))
        self.stream_quality: int = max(30, min(95, int(get("STREAM_QUALITY", "70"))))

        token = get("ACCESS_TOKEN", "").strip()
        if not token:
            if TOKEN_FILE_PATH.exists():
                token = TOKEN_FILE_PATH.read_text(encoding="utf-8").strip()
            if not token:
                token = secrets.token_urlsafe(12)
                TOKEN_FILE_PATH.write_text(token + "\n", encoding="utf-8")
                os.chmod(TOKEN_FILE_PATH, 0o600)
        self.access_token: str = token

        self._load_runtime_overrides()

    def _load_runtime_overrides(self) -> None:
        if not SETTINGS_JSON_PATH.exists():
            return
        try:
            data = json.loads(SETTINGS_JSON_PATH.read_text(encoding="utf-8"))
        except Exception:
            return
        for field in (
            "local_llm_base_url",
            "local_llm_api_key",
            "local_llm_model",
            "openai_base_url",
            "openai_api_key",
            "openai_model",
            "gemini_api_key",
            "gemini_model",
            "default_brain_mode",
            "chrome_cdp_url",
            "asr_language",
            "asr_gpu_enabled",
            "workspace_roots",
            "omni_front_mode",
            "tts_enabled",
            "stream_fps",
            "stream_quality",
        ):
            if field in data and data[field] is not None:
                val = data[field]
                if field in ("stream_fps", "stream_quality"):
                    val = int(val)
                elif field in ("asr_gpu_enabled", "tts_enabled"):
                    val = bool(val) if isinstance(val, bool) else str(val).lower() in ("1", "true", "yes")
                setattr(self, field, val)

    def update_runtime_overrides(self, patch: dict[str, Any]) -> None:
        allowed = {
            "local_llm_base_url",
            "local_llm_api_key",
            "local_llm_model",
            "openai_base_url",
            "openai_api_key",
            "openai_model",
            "gemini_api_key",
            "gemini_model",
            "default_brain_mode",
            "chrome_cdp_url",
            "asr_language",
            "asr_gpu_enabled",
            "workspace_roots",
            "omni_front_mode",
            "tts_enabled",
            "stream_fps",
            "stream_quality",
        }
        existing: dict[str, Any] = {}
        if SETTINGS_JSON_PATH.exists():
            try:
                existing = json.loads(SETTINGS_JSON_PATH.read_text(encoding="utf-8"))
            except Exception:
                existing = {}

        for k, v in patch.items():
            if k not in allowed or v is None:
                continue
            if k == "stream_fps":
                v = max(2, min(30, int(v)))
            elif k == "stream_quality":
                v = max(30, min(95, int(v)))
            elif isinstance(v, str):
                v = v.strip()
                if k in ("local_llm_base_url", "openai_base_url", "chrome_cdp_url"):
                    v = v.rstrip("/")
            setattr(self, k, v)
            existing[k] = v

        SETTINGS_JSON_PATH.write_text(
            json.dumps(existing, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.chmod(SETTINGS_JSON_PATH, 0o600)

    def public_dict(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "port": self.port,
            "local_llm_base_url": self.local_llm_base_url,
            "local_llm_model": self.local_llm_model,
            "local_ocr_url": self.local_ocr_url,
            "openai_base_url": self.openai_base_url,
            "openai_configured": bool(self.openai_api_key),
            "openai_model": self.openai_model,
            "gemini_configured": bool(self.gemini_api_key),
            "gemini_model": self.gemini_model,
            "default_brain_mode": self.default_brain_mode,
            "chrome_cdp_url": self.chrome_cdp_url,
            "freefall_available": Path(self.freefall_bin).exists(),
            "asr_engine": self.asr_engine,
            "asr_language": self.asr_language,
            "asr_gpu_enabled": self.asr_gpu_enabled,
            "workspace_roots": self.workspace_roots,
            "omni_front_mode": self.omni_front_mode,
            "tts_enabled": self.tts_enabled,
            "stream_fps": self.stream_fps,
            "stream_quality": self.stream_quality,
        }


config = AppConfig()
