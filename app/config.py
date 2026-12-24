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

        # Default to loopback 127.0.0.1 for security (RustDesk host forwards encrypted __RDAI__ locally;
        # avoids exposing :8770 to public IPv6/LAN scanners). Override HOST=0.0.0.0 only if intentionally needed.
        self.host: str = get("HOST", "127.0.0.1")
        self.port: int = int(get("PORT", "8770"))

        # 1. Primary Vision-Language Brain (OpenAI-compatible URL + Key + Model)
        # Universal default points to standard Ollama local endpoint; overridden by config.env or data/settings.json
        self.local_llm_base_url: str = get("LOCAL_LLM_BASE_URL", "http://127.0.0.1:11434/v1").rstrip("/")
        self.local_llm_api_key: str = get("LOCAL_LLM_API_KEY", "")
        self.local_llm_model: str = get("LOCAL_LLM_MODEL", "qwen2.5vl:7b")

        # 2. Optional High-Precision ASR API
        #    - URL & Model both blank -> built-in pure CPU SenseVoice-Small (0.23B)
        #    - URL blank & Model filled -> automatically reuses Primary Brain URL + API Key!
        self.asr_base_url: str = get("ASR_BASE_URL", "").rstrip("/")
        self.asr_api_key: str = get("ASR_API_KEY", "")
        self.asr_model: str = get("ASR_MODEL", "")
        self.asr_protocol: str = get("ASR_PROTOCOL", "auto")  # auto | openai_audio | chat_audio
        self.asr_language: str = get("ASR_LANGUAGE", "zh")

        # 3. Optional GUI Icon Grounding API
        #    - URL & Model both blank -> Primary VLM Brain direct coordinates
        #    - URL blank & Model filled -> automatically reuses Primary Brain URL + API Key!
        self.gui_base_url: str = get("GUI_BASE_URL", "").rstrip("/")
        self.gui_api_key: str = get("GUI_API_KEY", "")
        self.gui_model: str = get("GUI_MODEL", "")

        # Built-in PP-OCRv6 Small/Tiny (pure CPU, parallel Rec + incremental box cache, 0 external dependency)
        self.ocr_mode: str = get("OCR_MODE", "builtin")  # builtin | auto | external
        self.ocr_profile: str = get("OCR_PROFILE", "small")  # small (29.7MB, 100% acc) | tiny (6MB, ~169ms)
        self.local_ocr_url: str = get("LOCAL_OCR_URL", "").rstrip("/")

        # Secondary Cloud Brain (OpenAI official or relay endpoint)
        self.openai_base_url: str = get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        self.openai_api_key: str = get("OPENAI_API_KEY", "")
        self.openai_model: str = get("OPENAI_MODEL", "gpt-4o")

        # Cloud Gemini
        self.gemini_api_key: str = get("GEMINI_API_KEY", "")
        self.gemini_model: str = get("GEMINI_MODEL", "gemini-2.5-flash")
        self.default_brain_mode: str = get("DEFAULT_BRAIN_MODE", "local")

        self.chrome_cdp_url: str = get("CHROME_CDP_URL", "http://127.0.0.1:9222").rstrip("/")
        self.workspace_roots: str = get("WORKSPACE_ROOTS", "")

        # Hands-free voice controls (precision direct mode, visual/text feedback only)
        self.omni_front_mode: str = get("OMNI_FRONT_MODE", "precision")
        self.short_thinking_enabled: bool = get("SHORT_THINKING_ENABLED", "true").lower() in ("1", "true", "yes")
        self.cloud_realtime_enabled: bool = get("CLOUD_REALTIME_ENABLED", "false").lower() in ("1", "true", "yes")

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

    def resolved_asr_endpoint(self) -> tuple[str, str, str, bool]:
        """
        Resolve effective external ASR endpoint (base_url, api_key, model, reused_primary):
          - Explicit `asr_base_url` -> use it (inheriting primary key when same gateway and `asr_api_key` blank).
          - Blank `asr_base_url` + non-empty `asr_model` -> reuse Primary Brain URL & API Key automatically!
          - Both blank -> ('', '', '', False) meaning built-in pure CPU SenseVoice-Small.
        """
        raw_url = (self.asr_base_url or "").strip().rstrip("/")
        raw_key = (self.asr_api_key or "").strip()
        raw_model = (self.asr_model or "").strip()
        primary_url = (self.local_llm_base_url or "").strip().rstrip("/")
        primary_key = (self.local_llm_api_key or "").strip()

        if raw_url:
            eff_key = raw_key or (primary_key if raw_url == primary_url else "")
            return raw_url, eff_key, raw_model or "whisper-1", False
        if raw_model and primary_url:
            return primary_url, raw_key or primary_key, raw_model, True
        return "", "", "", False

    def resolved_gui_endpoint(self) -> tuple[str, str, str, bool]:
        """
        Resolve effective external GUI Grounding endpoint (base_url, api_key, model, reused_primary):
          - Explicit `gui_base_url` -> use it (inheriting primary key when same gateway and `gui_api_key` blank).
          - Blank `gui_base_url` + non-empty `gui_model` -> reuse Primary Brain URL & API Key automatically!
          - Both blank -> ('', '', '', False) meaning Primary VLM Brain direct vision coordinates.
        """
        raw_url = (self.gui_base_url or "").strip().rstrip("/")
        raw_key = (self.gui_api_key or "").strip()
        raw_model = (self.gui_model or "").strip()
        primary_url = (self.local_llm_base_url or "").strip().rstrip("/")
        primary_key = (self.local_llm_api_key or "").strip()

        if raw_url:
            eff_key = raw_key or (primary_key if raw_url == primary_url else "")
            return raw_url, eff_key, raw_model or "MAI-UI-8B", False
        if raw_model and primary_url:
            return primary_url, raw_key or primary_key, raw_model, True
        return "", "", "", False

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
            "ocr_mode",
            "ocr_profile",
            "local_ocr_url",
            "asr_base_url",
            "asr_api_key",
            "asr_model",
            "asr_protocol",
            "gui_base_url",
            "gui_api_key",
            "gui_model",
            "openai_base_url",
            "openai_api_key",
            "openai_model",
            "gemini_api_key",
            "gemini_model",
            "default_brain_mode",
            "chrome_cdp_url",
            "asr_language",
            "workspace_roots",
            "omni_front_mode",
        ):
            if field in data and data[field] is not None:
                setattr(self, field, data[field])

    def update_runtime_overrides(self, patch: dict[str, Any]) -> None:
        allowed = {
            "local_llm_base_url",
            "local_llm_api_key",
            "local_llm_model",
            "ocr_mode",
            "ocr_profile",
            "local_ocr_url",
            "asr_base_url",
            "asr_api_key",
            "asr_model",
            "asr_protocol",
            "gui_base_url",
            "gui_api_key",
            "gui_model",
            "openai_base_url",
            "openai_api_key",
            "openai_model",
            "gemini_api_key",
            "gemini_model",
            "default_brain_mode",
            "chrome_cdp_url",
            "asr_language",
            "workspace_roots",
            "omni_front_mode",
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
            if isinstance(v, str):
                v = v.strip()
                if k in ("local_llm_base_url", "local_ocr_url", "asr_base_url", "gui_base_url", "openai_base_url", "chrome_cdp_url"):
                    v = v.rstrip("/")
            setattr(self, k, v)
            existing[k] = v

        # Strip legacy keys no longer used
        for dead_k in ("asr_gpu_enabled", "mai_ui_enabled", "tts_enabled", "stream_fps", "stream_quality"):
            existing.pop(dead_k, None)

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
            "local_llm_configured": bool(self.local_llm_api_key),
            "local_llm_model": self.local_llm_model,
            "ocr_mode": self.ocr_mode,
            "ocr_profile": self.ocr_profile,
            "local_ocr_url": self.local_ocr_url,
            "asr_base_url": self.asr_base_url,
            "asr_configured": bool(self.asr_api_key),
            "asr_model": self.asr_model,
            "asr_protocol": self.asr_protocol,
            "gui_base_url": self.gui_base_url,
            "gui_configured": bool(self.gui_api_key),
            "gui_model": self.gui_model,
            "openai_base_url": self.openai_base_url,
            "openai_configured": bool(self.openai_api_key),
            "openai_model": self.openai_model,
            "gemini_configured": bool(self.gemini_api_key),
            "gemini_model": self.gemini_model,
            "default_brain_mode": self.default_brain_mode,
            "chrome_cdp_url": self.chrome_cdp_url,
            "asr_language": self.asr_language,
            "workspace_roots": self.workspace_roots,
            "omni_front_mode": self.omni_front_mode,
        }


config = AppConfig()
