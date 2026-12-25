from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import time
import urllib.parse
from pathlib import Path
from typing import Any

from .config import DATA_DIR, config

logger = logging.getLogger("recommend.workspace")

_IGNORE_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "target",
    "build",
    "dist",
    "out",
    "bin",
    "obj",
    "cache",
    ".cache",
    "toolchains",
    "models",
    "logs",
    "tmp",
    "temp",
    "vendor",
    "site-packages",
    ".idea",
    ".vscode",
    ".next",
    ".nuxt",
}

# Generic internal sub-folders that exist inside almost every repo — keep searchable by path,
# but avoid wasting precious ASR hotword slots on them unless recently opened in an IDE.
_GENERIC_SUBDIRS = {
    "app",
    "apps",
    "src",
    "lib",
    "libs",
    "include",
    "docs",
    "doc",
    "assets",
    "images",
    "img",
    "static",
    "public",
    "scripts",
    "script",
    "tests",
    "test",
    "examples",
    "example",
    "services",
    "migrations",
    "utils",
    "common",
    "shared",
    "config",
    "configs",
    "data",
    "core",
    "tools",
    "packages",
    "plugins",
    "modules",
    "components",
    "widgets",
    "pages",
    "views",
    "android",
    "ios",
    "linux",
    "macos",
    "windows",
    "web",
    "code",
    "repo",
    "work",
}

_PROJECT_MARKERS = (
    ".git",
    "CMakeLists.txt",
    "Cargo.toml",
    "pyproject.toml",
    "package.json",
    "go.mod",
    "Makefile",
    "setup.py",
    "pubspec.yaml",
    "README.md",
)

_COMMON_ROOT_NAMES = (
    "WorkSpace",
    "workspace",
    "Projects",
    "projects",
    "Code",
    "code",
    "dev",
    "Dev",
    "src",
    "repos",
    "Repos",
    "Desktop",
    "Documents",
)

_COMMON_TECH_TERMS = (
    "VSCode",
    "Chrome",
    "Firefox",
    "GitHub",
    "Gitee",
    "Python",
    "Docker",
    "Terminal",
    "Obsidian",
    "RustDesk",
    "Antigravity",
    "Cursor",
    "微信",
    "文件传输助手",
)


def _normalize_key(name: str) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", (name or "").lower())


def _is_meaningful_dirname(name: str) -> bool:
    if not name or name.startswith(".") or name in _IGNORE_DIRS:
        return False
    if len(name) < 2 or len(name) > 48:
        return False
    return True


def _has_project_marker(path: Path) -> bool:
    for marker in _PROJECT_MARKERS:
        try:
            if (path / marker).exists():
                return True
        except Exception:
            continue
    return False


def _bigram_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if len(a) < 2 or len(b) < 2:
        return 1.0 if a == b else 0.0
    sa = {a[i : i + 2] for i in range(len(a) - 1)}
    sb = {b[i : i + 2] for i in range(len(b) - 1)}
    if not sa or not sb:
        return 0.0
    return (2.0 * len(sa & sb)) / float(len(sa) + len(sb))


def _uri_to_existing_dir(raw_uri: str) -> Path | None:
    if not raw_uri:
        return None
    if raw_uri.startswith("file://"):
        local_path = urllib.parse.unquote(urllib.parse.urlparse(raw_uri).path)
        if os.name == "nt" and len(local_path) >= 3 and local_path[0] == "/" and local_path[2] == ":":
            local_path = local_path[1:]
    elif raw_uri.startswith("/") or (os.name == "nt" and len(raw_uri) >= 3 and raw_uri[1] == ":"):
        local_path = raw_uri
    else:
        return None
    try:
        p = Path(local_path)
        if p.is_dir():
            return p.resolve()
    except Exception:
        pass
    return None


def _discover_workspace_roots() -> list[Path]:
    """Discover workspace roots dynamically from WORKSPACE_ROOTS config or current user's $HOME."""
    roots: list[Path] = []
    seen: set[str] = set()

    raw_cfg = (getattr(config, "workspace_roots", "") or os.environ.get("WORKSPACE_ROOTS", "")).strip()
    if raw_cfg:
        sep_pat = r"[,;]+" if os.name == "nt" else r"[,:;]+"
        for item in re.split(sep_pat, raw_cfg):
            p = Path(item.strip()).expanduser()
            try:
                if p.is_dir():
                    rp = str(p.resolve())
                    if rp not in seen:
                        seen.add(rp)
                        roots.append(p.resolve())
            except Exception:
                continue

    home = Path.home()
    for name in _COMMON_ROOT_NAMES:
        cand = home / name
        try:
            if cand.is_dir():
                rp = str(cand.resolve())
                if rp not in seen:
                    seen.add(rp)
                    roots.append(cand.resolve())
        except Exception:
            continue
    return roots


def _read_ide_recent_folders(max_items: int = 40) -> list[tuple[str, str]]:
    """
    Cross-machine auto-discovery of recently opened project folders from VSCode / Antigravity / Cursor / VSCodium.
    Reads both `globalStorage/storage.json` (VSCode 1.80+ active/backup/profile workspaces)
    and read-only SQLite `state.vscdb` (`history.recentlyOpenedPathsList`) without ever locking running IDEs.
    """
    home = Path.home()
    if os.name == "nt":
        appdata = Path(os.environ.get("APPDATA") or (home / "AppData" / "Roaming"))
        ide_dirs = [
            appdata / "Antigravity" / "User" / "globalStorage",
            appdata / "Code" / "User" / "globalStorage",
            appdata / "Cursor" / "User" / "globalStorage",
            appdata / "VSCodium" / "User" / "globalStorage",
        ]
    else:
        ide_dirs = [
            home / ".config" / "Antigravity" / "User" / "globalStorage",
            home / ".config" / "Code" / "User" / "globalStorage",
            home / ".config" / "Cursor" / "User" / "globalStorage",
            home / ".config" / "VSCodium" / "User" / "globalStorage",
        ]
    found: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add_uri(raw_uri: str) -> None:
        if len(found) >= max_items:
            return
        p = _uri_to_existing_dir(raw_uri)
        if not p:
            return
        rp = str(p)
        if rp not in seen and _is_meaningful_dirname(p.name):
            seen.add(rp)
            found.append((p.name, rp))

    for gdir in ide_dirs:
        if not gdir.is_dir():
            continue

        # 1) storage.json (most up-to-date on modern VSCode / Antigravity / Cursor)
        st_json = gdir / "storage.json"
        if st_json.is_file():
            try:
                data = json.loads(st_json.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(data, dict):
                    # Active & open windows first
                    ws = data.get("windowsState") or {}
                    if isinstance(ws, dict):
                        last_w = ws.get("lastActiveWindow") or {}
                        if isinstance(last_w, dict):
                            _add_uri(str(last_w.get("folder") or ""))
                        for w in ws.get("openedWindows") or []:
                            if isinstance(w, dict):
                                _add_uri(str(w.get("folder") or ""))
                    # Backup workspaces (recently active sessions)
                    bw = data.get("backupWorkspaces") or {}
                    if isinstance(bw, dict):
                        for item in bw.get("folders") or []:
                            if isinstance(item, dict):
                                _add_uri(str(item.get("folderUri") or ""))
                    # Profile workspace associations (historical opened projects)
                    pa = data.get("profileAssociations") or {}
                    if isinstance(pa, dict):
                        wmap = pa.get("workspaces") or {}
                        if isinstance(wmap, dict):
                            for uri_k in wmap.keys():
                                _add_uri(str(uri_k))
            except Exception:
                pass

        # 2) state.vscdb read-only fallback
        db_path = gdir / "state.vscdb"
        if db_path.is_file() and len(found) < max_items:
            try:
                uri = f"file:{urllib.parse.quote(str(db_path))}?mode=ro&immutable=1"
                conn = sqlite3.connect(uri, uri=True, timeout=0.5)
                try:
                    row = conn.execute(
                        "SELECT value FROM ItemTable WHERE key = 'history.recentlyOpenedPathsList' LIMIT 1"
                    ).fetchone()
                finally:
                    conn.close()
                if row and row[0]:
                    obj = json.loads(row[0])
                    entries = obj.get("entries", []) if isinstance(obj, dict) else []
                    for ent in entries:
                        if not isinstance(ent, dict):
                            continue
                        _add_uri(str(ent.get("folderUri") or ent.get("workspace", {}).get("configPath") or ""))
            except Exception:
                pass

    return found


def _scan_workspace_folders(
    roots: list[Path],
    max_depth: int = 3,
    max_dirs: int = 500,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """
    Breadth-first scan of 1..max_depth workspace subdirectories across any user's $HOME.
    Returns (project_folders, all_scanned_folders) where project_folders contain real project markers
    (.git / CMakeLists.txt / Cargo.toml / pyproject.toml / package.json / README.md / etc.).
    """
    project_folders: list[tuple[str, str]] = []
    other_folders: list[tuple[str, str]] = []
    seen: set[str] = set()
    queue: list[tuple[Path, int]] = [(r, 0) for r in roots[:6]]

    total = 0
    while queue and total < max_dirs:
        cur, depth = queue.pop(0)
        if depth >= max_depth:
            continue
        try:
            entries = sorted(cur.iterdir(), key=lambda p: p.name.lower())
        except Exception:
            continue
        for child in entries:
            if total >= max_dirs:
                break
            try:
                if not child.is_dir() or child.is_symlink():
                    continue
            except Exception:
                continue
            if not _is_meaningful_dirname(child.name):
                continue
            rp = str(child.resolve())
            if rp in seen:
                continue
            seen.add(rp)
            total += 1
            is_proj = _has_project_marker(child)
            if is_proj:
                project_folders.append((child.name, rp))
            else:
                other_folders.append((child.name, rp))

            # Descend deeper into workspace grouping folders (don't recurse deep inside a leaf repo's src/docs)
            low_parent = cur.name.lower()
            if (
                depth + 1 < max_depth
                and low_parent not in ("desktop", "documents", "downloads")
                and not (is_proj and depth >= 2)
            ):
                queue.append((child, depth + 1))

    return project_folders, project_folders + other_folders


def _scan_installed_apps(max_apps: int = 40) -> list[str]:
    """Auto-discover installed desktop application names (Linux XDG .desktop + Windows Start Menu .lnk)."""
    names: list[str] = []
    seen: set[str] = set()
    if os.name == "nt":
        start_dirs = [
            Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
            Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        ]
        for sd in start_dirs:
            if not sd.is_dir():
                continue
            try:
                for lnk in sd.rglob("*.lnk"):
                    nm = lnk.stem.strip()
                    low = nm.lower()
                    if any(skip in low for skip in ("uninstall", "卸载", "help", "帮助", "readme")):
                        continue
                    if 2 <= len(nm) <= 24 and low not in seen:
                        seen.add(low)
                        names.append(nm)
                        if len(names) >= max_apps:
                            return names
            except Exception:
                continue
        return names

    dirs = [
        Path.home() / ".local" / "share" / "applications",
        Path("/usr/share/applications"),
        Path("/usr/local/share/applications"),
        Path("/var/lib/snapd/desktop/applications"),
    ]
    names: list[str] = []
    seen: set[str] = set()
    for d in dirs:
        if not d.is_dir():
            continue
        try:
            for f in d.glob("*.desktop"):
                if len(names) >= max_apps:
                    return names
                try:
                    txt = f.read_text(encoding="utf-8", errors="ignore")[:2048]
                except Exception:
                    continue
                if "NoDisplay=true" in txt or "Hidden=true" in txt:
                    continue
                m_zh = re.search(r"^Name\[zh_CN\]\s*=\s*(.+)$", txt, flags=re.MULTILINE)
                m_en = re.search(r"^Name\s*=\s*(.+)$", txt, flags=re.MULTILINE)
                for m in (m_zh, m_en):
                    if not m:
                        continue
                    nm = m.group(1).strip()
                    if 2 <= len(nm) <= 24 and nm.lower() not in seen:
                        seen.add(nm.lower())
                        names.append(nm)
                        if len(names) >= max_apps:
                            return names
        except Exception:
            continue
    return names


def _load_custom_hotwords() -> list[str]:
    p = DATA_DIR / "custom_hotwords.txt"
    if not p.is_file():
        return []
    out: list[str] = []
    try:
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            for tok in re.split(r"[,，;；]+", line):
                tok = tok.strip()
                if 2 <= len(tok) <= 32:
                    out.append(tok)
    except Exception:
        pass
    return out


class UniversalWorkspaceIndex:
    """
    Zero-hardcode, cross-machine discovery of:
      - User's default workspace root
      - IDE recent project folders (Antigravity / VSCode / Cursor / VSCodium via storage.json + state.vscdb)
      - Workspace project directories (1..3 levels, prioritizing project-marker roots)
      - Installed desktop applications
      - Optional user custom hotwords (`data/custom_hotwords.txt`)
    Cached with 120s TTL so runtime lookup takes < 0.2ms.
    """

    def __init__(self, ttl_sec: float = 120.0) -> None:
        self._ttl = ttl_sec
        self._last_refresh = 0.0
        self._roots: list[Path] = []
        self._recent_folders: list[tuple[str, str]] = []
        self._project_folders: list[tuple[str, str]] = []
        self._scanned_folders: list[tuple[str, str]] = []
        self._all_folders: list[tuple[str, str]] = []
        self._apps: list[str] = []
        self._custom: list[str] = []

    def refresh(self, force: bool = False) -> None:
        now = time.time()
        if not force and self._last_refresh > 0 and (now - self._last_refresh) < self._ttl:
            return
        roots = _discover_workspace_roots()
        recent = _read_ide_recent_folders(max_items=40)
        proj_folders, scanned = _scan_workspace_folders(roots, max_depth=3, max_dirs=500)
        apps = _scan_installed_apps(max_apps=35)
        custom = _load_custom_hotwords()

        merged: list[tuple[str, str]] = []
        seen_paths: set[str] = set()
        for pair in recent + scanned:
            if pair[1] not in seen_paths:
                seen_paths.add(pair[1])
                merged.append(pair)

        self._roots = roots
        self._recent_folders = recent
        self._project_folders = proj_folders
        self._scanned_folders = scanned
        self._all_folders = merged
        self._apps = apps
        self._custom = custom
        self._last_refresh = now
        logger.info(
            "Workspace index refreshed: %d roots, %d recent IDE folders, %d project roots, %d total folders, %d apps",
            len(roots),
            len(recent),
            len(proj_folders),
            len(merged),
            len(apps),
        )

    def default_workspace_dir(self) -> str:
        self.refresh()
        if self._roots:
            return str(self._roots[0])
        return str(Path.home())

    def resolve_folder_path(self, query: str) -> str | None:
        """
        Fuzzy-resolve a spoken or shorthand folder name (e.g. 'llamcpp', 'llama cpp', 'recommend')
        to an exact existing local directory path on the current user's machine.
        """
        raw = (query or "").strip()
        if not raw:
            return None
        # 0) If already an existing path on disk, return it directly
        try:
            p = Path(raw).expanduser()
            if p.is_dir():
                return str(p.resolve())
        except Exception:
            pass

        self.refresh()
        # Strip trailing path slashes or parent segments if user/LLM passed a guessed path like '/.../llamcpp'
        leaf = raw.rstrip("/\\").split("/")[-1]
        q = _normalize_key(leaf)
        if not q:
            return None

        # 1) Exact normalized folder-name match (recent IDE projects & project roots appear first)
        for name, path in self._all_folders:
            if _normalize_key(name) == q:
                return path

        # 2) Substring match (e.g. 'llamacpp' <-> 'llamacpp-src' or 'llamcpp')
        best_sub: tuple[int, str] | None = None
        for idx, (name, path) in enumerate(self._all_folders):
            nk = _normalize_key(name)
            if not nk:
                continue
            if q in nk or (len(nk) >= 3 and nk in q):
                # Prefer tighter length match and recent IDE folders
                bonus = 100 if idx < len(self._recent_folders) else 0
                score = bonus + 50 - abs(len(nk) - len(q))
                if best_sub is None or score > best_sub[0]:
                    best_sub = (score, path)
        if best_sub is not None:
            return best_sub[1]

        # 3) Bigram fuzzy match for slight ASR phonetic slips (e.g. 'llama cpp' / 'namucpp' -> 'llamcpp')
        if len(q) >= 4:
            best_fuzzy: tuple[float, str] | None = None
            for idx, (name, path) in enumerate(self._all_folders):
                nk = _normalize_key(name)
                if len(nk) < 3:
                    continue
                sim = _bigram_similarity(q, nk)
                if idx < len(self._recent_folders):
                    sim += 0.06
                if sim >= 0.72 and (best_fuzzy is None or sim > best_fuzzy[0]):
                    best_fuzzy = (sim, path)
            if best_fuzzy is not None:
                return best_fuzzy[1]

        return None

    def get_folder_names(self, limit: int = 30) -> list[str]:
        self.refresh()
        out: list[str] = []
        seen: set[str] = set()
        for name, _ in self._recent_folders + self._project_folders + self._scanned_folders:
            low = name.lower()
            if low in _GENERIC_SUBDIRS and not any(r[0].lower() == low for r in self._recent_folders):
                continue
            if low not in seen:
                seen.add(low)
                out.append(name)
                if len(out) >= limit:
                    break
        return out

    def build_asr_hotwords_list(
        self,
        screen_keywords: str = "",
        recent_context: str = "",
        max_terms: int = 32,
    ) -> list[str]:
        """Collect highest-value domain terms (custom + IDE recent + project roots + tech/apps + context + screen OCR)."""
        self.refresh()
        terms: list[str] = []
        seen: set[str] = set()

        def _add(t: str, allow_generic: bool = False) -> None:
            t = (t or "").strip()
            if not (2 <= len(t) <= 28):
                return
            key = t.lower()
            if not allow_generic and key in _GENERIC_SUBDIRS:
                return
            if key not in seen and len(terms) < max_terms:
                seen.add(key)
                terms.append(t)

        for t in self._custom:
            _add(t, allow_generic=True)
        # Highest priority: recently opened IDE projects (exact folder names the user actually works in!)
        for name, _ in self._recent_folders[:14]:
            _add(name, allow_generic=False)
        # Next: detected project roots inside workspace
        for name, _ in self._project_folders[:12]:
            _add(name, allow_generic=False)
        for t in _COMMON_TECH_TERMS:
            _add(t, allow_generic=True)
        # Extract English/mixed identifiers from recent conversation context
        if recent_context:
            for tok in re.findall(r"[A-Za-z][A-Za-z0-9._-]{1,24}", recent_context):
                _add(tok, allow_generic=False)
        # Top screen OCR tokens
        if screen_keywords:
            for tok in screen_keywords.split()[:10]:
                _add(tok, allow_generic=False)
        for app in self._apps[:8]:
            _add(app, allow_generic=False)
        return terms

    def build_asr_context_prompt(
        self,
        screen_keywords: str = "",
        recent_context: str = "",
    ) -> str:
        """
        Build a concise natural-language system context prompt for Qwen3-ASR-1.7B Audio-LLM.
        Gives the 1.7B decoder real awareness of installed apps, IDE recent project folder names,
        live screen keywords, and recent conversation so mixed Chinese/English terms transcribe cleanly.
        """
        terms = self.build_asr_hotwords_list(screen_keywords=screen_keywords, recent_context=recent_context, max_terms=30)
        parts = [f"用户电脑常用软件与项目文件夹名：{', '.join(terms)}。"]
        if recent_context:
            tail_lines = [ln.strip()[:90] for ln in recent_context.strip().splitlines()[-3:] if ln.strip()]
            if tail_lines:
                parts.append("近期对话上下文：" + " | ".join(tail_lines))
        return "\n".join(parts)

    def build_llm_workspace_hint(self, instruction: str = "", max_entries: int = 16) -> str:
        """
        Build a compact `folder -> real_path` directory reference for Qwen4-35B.
        Prioritizes folders matching words in `instruction`, recently opened IDE projects, and project roots.
        """
        self.refresh()
        if not self._all_folders:
            return ""
        inst_norm = _normalize_key(instruction)
        inst_tokens = [t for t in re.findall(r"[a-z0-9]{2,}|[\u4e00-\u9fff]{2,}", (instruction or "").lower())]
        recent_set = {p for _, p in self._recent_folders}
        proj_set = {p for _, p in self._project_folders}

        scored: list[tuple[float, str, str]] = []
        for name, path in self._all_folders:
            nk = _normalize_key(name)
            score = 0.0
            if nk and nk in inst_norm:
                score += 120.0
            for tok in inst_tokens:
                if tok in nk or (len(nk) >= 3 and nk in tok):
                    score += 50.0
                elif len(tok) >= 3 and len(nk) >= 3:
                    sim = _bigram_similarity(tok, nk)
                    if sim >= 0.55:
                        score += sim * 45.0
            if path in recent_set:
                score += 22.0
            if path in proj_set:
                score += 8.0
            if name.lower() in _GENERIC_SUBDIRS and score < 40.0:
                score -= 10.0
            scored.append((score, name, path))

        scored.sort(key=lambda x: (-x[0], len(x[2])))
        top = scored[:max_entries]
        lines = [f"  - {name}: {path}" for _, name, path in top]
        return "本机自动发现的项目/文件夹路径映射（打开目录请优先直接使用以下真实路径）：\n" + "\n".join(lines)

    def status(self) -> dict[str, Any]:
        self.refresh()
        return {
            "default_root": self.default_workspace_dir(),
            "roots": [str(r) for r in self._roots],
            "recent_ide_folders": len(self._recent_folders),
            "project_roots": len(self._project_folders),
            "total_indexed_folders": len(self._all_folders),
            "installed_apps_detected": len(self._apps),
            "sample_folders": self.get_folder_names(limit=12),
        }


workspace_index = UniversalWorkspaceIndex()
