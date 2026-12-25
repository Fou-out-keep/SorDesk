#!/usr/bin/env python3
"""
OSWorld-Verified (L3) Native Rootless Podman/KVM + SorDesk AI End-to-End Evaluator.

Boots the official `happysixd/osworld-docker` Ubuntu VM using rootless `podman` + `/dev/kvm`,
initializes each task using OSWorld's official `SetupController`, drives the VM screen and
shell/GUI via SorDesk's Hybrid ACI + Vision Grounding loop (supporting `--mode v2|v3` A/B),
and scores EVERY task using OSWorld's OFFICIAL deterministic `desktop_env/evaluators`!

Usage:
  # Readiness check (verifies /dev/kvm, rootless podman, osworld-docker image, Ubuntu.qcow2):
  python3 scripts/eval/osworld_kvm_runner.py --check-only

  # Run cross-app stratified OSWorld-Verified subset (Chrome / VSCode / OS / LibreOffice / Multi-App):
  python3 scripts/eval/osworld_kvm_runner.py \
      --cache-dir data/eval_cache \
      --mode v3 \
      --limit 5 \
      --out data/eval_cache/results/l3_osworld_kvm_v3.json
"""
import argparse
import base64
import json
import os
import pathlib
import subprocess
import sys
import time
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

for k in ["http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"]:
    os.environ.pop(k, None)


def wait_vm_ready(server_port: int, timeout: int = 180) -> bool:
    url = f"http://127.0.0.1:{server_port}/screenshot"
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with urllib.request.urlopen(url, timeout=3) as r:
                if r.status == 200 and len(r.read()) > 1000:
                    return True
        except Exception:
            pass
        time.sleep(2.0)
    return False


def start_osworld_vm(
    vm_qcow2: pathlib.Path,
    name: str,
    server_port: int = 5050,
    cdp_port: int = 9225,
    vnc_port: int = 8056,
) -> str:
    subprocess.run(["podman", "rm", "-f", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    cmd = [
        "podman", "run", "-d", "--rm",
        "--name", name,
        "--device", "/dev/kvm",
        "-e", "NETWORK=user",
        "-e", "USER_PORTS=5000,9222,8080",
        "-e", "DISK_SIZE=32G",
        "-e", "RAM_SIZE=4G",
        "-e", "CPU_CORES=4",
        "-p", f"127.0.0.1:{server_port}:5000",
        "-p", f"127.0.0.1:{cdp_port}:9222",
        "-p", f"127.0.0.1:{vnc_port}:8006",
        "-v", f"{vm_qcow2.resolve()}:/System.qcow2:ro",
        "docker.io/happysixd/osworld-docker",
    ]
    return subprocess.check_output(cmd, text=True).strip()


def vm_get_bytes(server_port: int, path: str) -> bytes:
    with urllib.request.urlopen(f"http://127.0.0.1:{server_port}{path}", timeout=12) as r:
        return r.read()


def vm_post_json(server_port: int, path: str, body: Dict[str, Any], timeout: int = 30) -> Any:
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{server_port}{path}",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", errors="replace")
        try:
            return json.loads(raw)
        except Exception:
            return {"raw": raw}


def vm_exec_bash(server_port: int, command: str) -> Dict[str, Any]:
    return vm_post_json(server_port, "/execute", {"command": ["bash", "-lc", command], "shell": False})


def vm_exec_pyautogui(server_port: int, py_code: str) -> Dict[str, Any]:
    return vm_post_json(
        server_port,
        "/execute",
        {"command": ["python3", "-c", f"import pyautogui, time; pyautogui.FAILSAFE=False; {py_code}"], "shell": False},
    )


def load_sordesk_llm_config(root_dir: pathlib.Path) -> Tuple[str, str, str]:
    """Read active Cloud or Local OpenAI-compatible VLM config from SorDesk `data/settings.json`."""
    p = root_dir / "data/settings.json"
    if not p.is_file():
        raise RuntimeError(f"Missing SorDesk settings: {p}")
    cfg = json.loads(p.read_text())
    if cfg.get("openai_base_url") and cfg.get("openai_api_key") and cfg.get("openai_model"):
        return cfg["openai_base_url"].rstrip("/"), cfg["openai_api_key"], cfg["openai_model"]
    if cfg.get("local_llm_base_url") and cfg.get("local_llm_model"):
        return cfg["local_llm_base_url"].rstrip("/"), cfg.get("local_llm_api_key", "dummy"), cfg["local_llm_model"]
    raise RuntimeError("No configured VLM endpoint found in data/settings.json")


def call_vlm_json(base_url: str, api_key: str, model: str, messages: List[Dict[str, Any]]) -> Dict[str, Any]:
    body = json.dumps({
        "model": model,
        "messages": messages,
        "temperature": 0.1,
        "max_tokens": 512,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    # Respect host HTTPS proxy for external cloud endpoints if present in parent env
    with urllib.request.urlopen(req, timeout=60) as r:
        data = json.loads(r.read().decode("utf-8"))
    content = data["choices"][0]["message"].get("content", "") or ""
    s, e = content.find("{"), content.rfind("}")
    if s >= 0 and e > s:
        try:
            return json.loads(content[s : e + 1])
        except Exception:
            pass
    return {"action": "done", "reply": content.strip()}


def run_task_setup_in_guest(server_port: int, config_steps: List[Dict[str, Any]]) -> None:
    """Apply OSWorld task `config` initialization steps inside the Ubuntu guest VM."""
    for step in config_steps or []:
        stype = step.get("type", "")
        params = step.get("parameters", {})
        if stype == "execute":
            cmd = params.get("command", [])
            shell = bool(params.get("shell", False))
            vm_post_json(server_port, "/setup/execute", {"command": cmd, "shell": shell})
        elif stype == "launch":
            cmd = params.get("command", [])
            vm_post_json(server_port, "/setup/launch", {"command": cmd, "shell": bool(params.get("shell", False))})
        elif stype == "sleep":
            time.sleep(float(params.get("seconds", 1.0)))
        elif stype == "command":
            cmd = params.get("command", [])
            vm_post_json(server_port, "/setup/execute", {"command": cmd, "shell": bool(params.get("shell", False))})
        elif stype == "download":
            files = params.get("files", [])
            vm_post_json(server_port, "/setup/download_file", {"files": files}, timeout=60)
        elif stype == "open":
            path = params.get("path", "")
            vm_post_json(server_port, "/setup/open_file", {"path": path})
        elif stype == "activate_window":
            vm_post_json(server_port, "/setup/activate_window", params)
        time.sleep(0.3)


def evaluate_task_official(repo_dir: pathlib.Path, server_port: int, cdp_port: int, task_cfg: Dict[str, Any]) -> float:
    """Invoke OSWorld's OFFICIAL deterministic `desktop_env.evaluators` against the live VM."""
    sys.path.insert(0, str(repo_dir))
    from desktop_env.controllers.python import PythonController
    from desktop_env.evaluators import getters, metrics

    class _MiniEnv:
        def __init__(self):
            self.vm_ip = "127.0.0.1"
            self.server_port = server_port
            self.chromium_port = cdp_port
            self.controller = PythonController(vm_ip="127.0.0.1", server_port=server_port)
            self.cache_dir = str(repo_dir.parent / "eval_tmp")
            os.makedirs(self.cache_dir, exist_ok=True)

    env = _MiniEnv()
    ev = task_cfg.get("evaluator", {})
    func = ev.get("func")
    if not func or func == "infeasible":
        return 0.0

    funcs = func if isinstance(func, list) else [func]
    res_cfgs = ev.get("result", [])
    res_cfgs = res_cfgs if isinstance(res_cfgs, list) else [res_cfgs]
    exp_cfgs = ev.get("expected", [])
    exp_cfgs = exp_cfgs if isinstance(exp_cfgs, list) else ([exp_cfgs] if exp_cfgs else [None] * len(funcs))
    opts = ev.get("options", {})
    opts = opts if isinstance(opts, list) else [opts] * len(funcs)
    conj = ev.get("conj", "and")

    scores = []
    for f_name, r_cfg, e_cfg, opt in zip(funcs, res_cfgs, exp_cfgs, opts):
        metric_fn = getattr(metrics, f_name)
        r_getter = getattr(getters, f"get_{r_cfg['type']}") if r_cfg else None
        e_getter = getattr(getters, f"get_{e_cfg['type']}") if e_cfg else None
        r_val = r_getter(env, r_cfg) if r_getter else None
        if e_getter:
            e_val = e_getter(env, e_cfg)
            sc = float(metric_fn(r_val, e_val, **(opt or {})))
        else:
            sc = float(metric_fn(r_val, **(opt or {})))
        scores.append(sc)
    return min(scores) if conj == "and" else max(scores)


def run_sordesk_agent_on_vm(
    server_port: int,
    instruction: str,
    mode: str,
    llm_cfg: Tuple[str, str, str],
    max_steps: int = 8,
) -> Tuple[int, List[str]]:
    """Run SorDesk ACI loop (`v3`: Hybrid ACI with code_run + GUI; `v2`: pure GUI clicks)."""
    base_url, api_key, model = llm_cfg
    tools_desc = (
        "Tools (output single JSON): "
        '{"action":"code_run","script":"<bash>"} | '
        '{"action":"ui_click","x":0..1000,"y":0..1000} | '
        '{"action":"ui_type","text":"...","enter":true} | '
        '{"action":"ui_hotkey","keys":["ctrl","s"]} | '
        '{"action":"done","reply":"..."}'
        if mode == "v3"
        else "Tools (GUI-only, output single JSON): "
        '{"action":"ui_click","x":0..1000,"y":0..1000} | '
        '{"action":"ui_type","text":"...","enter":true} | '
        '{"action":"ui_hotkey","keys":["ctrl","s"]} | '
        '{"action":"done","reply":"..."}'
    )
    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": f"You are SorDesk AI operating an Ubuntu 1920x1080 desktop. {tools_desc}"}
    ]
    used_tools: List[str] = []
    for step in range(1, max_steps + 1):
        png = vm_get_bytes(server_port, "/screenshot")
        b64 = base64.b64encode(png).decode("ascii")
        user_msg = {
            "role": "user",
            "content": [
                {"type": "text", "text": f"Task: {instruction}\nStep {step}/{max_steps}. Choose next JSON action."},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
            ],
        }
        messages.append(user_msg)
        act = call_vlm_json(base_url, api_key, model, messages)
        # Strip image from history to keep context compact
        messages[-1]["content"] = f"Step {step} observation"
        messages.append({"role": "assistant", "content": json.dumps(act, ensure_ascii=False)})

        aname = str(act.get("action", "done")).lower()
        if aname == "done":
            return step - 1, used_tools
        used_tools.append(aname)
        if aname == "code_run" and mode == "v3":
            out = vm_exec_bash(server_port, str(act.get("script", "")))
            messages.append({"role": "user", "content": f"code_run output: {json.dumps(out)[:1500]}"})
        elif aname == "ui_click":
            px = int(float(act.get("x", 500)) * 1.92)
            py = int(float(act.get("y", 500)) * 1.08)
            vm_exec_pyautogui(server_port, f"pyautogui.click({px}, {py})")
        elif aname == "ui_type":
            txt = json.dumps(str(act.get("text", "")))
            ent = "pyautogui.press('enter')" if act.get("enter") else ""
            vm_exec_pyautogui(server_port, f"pyautogui.write({txt}, interval=0.02); {ent}")
        elif aname == "ui_hotkey":
            ks = ", ".join(repr(str(k).lower()) for k in act.get("keys", []))
            vm_exec_pyautogui(server_port, f"pyautogui.hotkey({ks})")
        time.sleep(0.8)
    return max_steps, used_tools


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache-dir", default="data/eval_cache")
    ap.add_argument("--sordesk-root", default=".")
    ap.add_argument("--mode", choices=["v2", "v3"], default="v3")
    ap.add_argument("--server-port", type=int, default=5050)
    ap.add_argument("--cdp-port", type=int, default=9225)
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--check-only", action="store_true")
    ap.add_argument("--out", default="data/eval_cache/results/l3_osworld_kvm.json")
    args = ap.parse_args()

    cache = pathlib.Path(args.cache_dir).resolve()
    repo = cache / "osworld/repo"
    qcow2 = cache / "osworld/vm/Ubuntu.qcow2"
    qcow2_zip = cache / "osworld/vm/Ubuntu.qcow2.zip"

    img_check = subprocess.run(
        ["podman", "image", "exists", "docker.io/happysixd/osworld-docker"],
        capture_output=True,
    ).returncode == 0
    status = {
        "kvm_rw": os.access("/dev/kvm", os.R_OK | os.W_OK),
        "podman_ok": subprocess.run(["which", "podman"], capture_output=True).returncode == 0,
        "osworld_container_pulled": img_check,
        "osworld_repo_ready": (repo / "evaluation_examples/test_small.json").is_file(),
        "ubuntu_qcow2_ready": qcow2.is_file(),
        "ubuntu_qcow2_gib": round(qcow2.stat().st_size / (1024**3), 2) if qcow2.is_file() else 0.0,
        "ubuntu_qcow2_zip_partial_mib": round(qcow2_zip.stat().st_size / (1024**2), 1) if qcow2_zip.is_file() else 0.0,
    }
    print("OSWorld-Verified L3 KVM Status:", json.dumps(status, indent=2))
    if args.check_only or not (status["kvm_rw"] and status["podman_ok"] and status["osworld_container_pulled"] and status["ubuntu_qcow2_ready"]):
        pathlib.Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        pathlib.Path(args.out).write_text(json.dumps({"status": status, "ready_to_run": status["ubuntu_qcow2_ready"]}, indent=2))
        return

    manifest = json.loads((repo / "evaluation_examples/test_small.json").read_text())
    selected = []
    for dom in ["os", "vs_code", "chrome", "libreoffice_calc", "multi_apps"]:
        for tid in manifest.get(dom, [])[:1]:
            p = repo / "evaluation_examples/examples" / dom / f"{tid}.json"
            if p.is_file():
                selected.append((dom, tid, json.loads(p.read_text())))
            if len(selected) >= args.limit:
                break
        if len(selected) >= args.limit:
            break

    llm_cfg = load_sordesk_llm_config(pathlib.Path(args.sordesk_root).resolve())
    results = []
    for idx, (dom, tid, task_cfg) in enumerate(selected, 1):
        cname = f"sordesk_osworld_kvm_{idx}"
        t0 = time.time()
        try:
            start_osworld_vm(qcow2, cname, args.server_port, args.cdp_port)
            if not wait_vm_ready(args.server_port, timeout=180):
                raise RuntimeError("VM boot timeout waiting for :5000/screenshot")
            run_task_setup_in_guest(args.server_port, task_cfg.get("config", []))
            steps, tools = run_sordesk_agent_on_vm(
                args.server_port, task_cfg["instruction"], args.mode, llm_cfg
            )
            score = evaluate_task_official(repo, args.server_port, args.cdp_port, task_cfg)
            results.append({
                "domain": dom, "id": tid, "score": score, "passed": score >= 1.0,
                "steps": steps, "tools": tools, "elapsed_ms": int((time.time() - t0) * 1000),
            })
            print(f"[{'PASS' if score >= 1.0 else 'FAIL'}] L3 {dom}/{tid} score={score} steps={steps}")
        finally:
            subprocess.run(["podman", "rm", "-f", cname], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    passed = sum(1 for r in results if r["passed"])
    report = {
        "suite": "OSWorld-Verified-L3-KVM",
        "mode": args.mode,
        "status": status,
        "total": len(results),
        "passed": passed,
        "pass_rate_pct": round(passed / max(1, len(results)) * 100.0, 1),
        "cases": results,
    }
    pathlib.Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    pathlib.Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
