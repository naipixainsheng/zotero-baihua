# -*- coding: utf-8 -*-
"""WorkBuddy 本机桥接的生命周期与账号状态查询。

这里不读取、不保存 WorkBuddy 的 token：实际读取/续期由 DSH 插件
(dsh-connect-workbuddy) 自己完成，Node 桥接脚本只调用它的公开接口。
每次启动会生成一个随机令牌放在子进程环境变量里，聊天接口必须携带它。
"""
from __future__ import annotations

import atexit
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

CONFIG_DIR = Path(os.environ.get("APPDATA") or Path.home()) / "ZoteroBaihua"
LOG_FILE = CONFIG_DIR / "wb_bridge.log"
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_LOCK = threading.RLock()
_PROC: subprocess.Popen | None = None
_PORT = 0
_TOKEN = ""
_LAST_ERROR = ""
_STATE: dict[str, Any] = {"at": 0.0, "value": None}
_STATE_TTL = 4.0
_FAIL_TTL = 2.5


def _resource(name: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / name


def _plugin_candidates() -> list[Path]:
    out: list[Path] = []
    override = os.environ.get("ZB_WB_PLUGIN", "").strip()
    if override:
        out.append(Path(override))
    home = Path.home()
    base = home / ".dsh" / "profiles"
    out.append(base / "web" / "node_modules" / "dsh-connect-workbuddy" / "lib" / "index.js")
    try:
        for prof in sorted(base.iterdir()):
            if prof.is_dir():
                out.append(prof / "node_modules" / "dsh-connect-workbuddy" / "lib" / "index.js")
    except Exception:
        pass
    return out


def find_plugin() -> Path | None:
    for cand in _plugin_candidates():
        try:
            if cand.is_file():
                return cand
        except Exception:
            continue
    return None


def _node_candidates() -> list[str]:
    out: list[str] = []
    for name in ("node", "node.exe"):
        found = shutil.which(name)
        if found:
            out.append(found)
    env_node = os.environ.get("NODE_EXE", "").strip()
    if env_node:
        out.append(env_node)
    home = Path.home()
    local = Path(os.environ.get("LOCALAPPDATA") or (home / "AppData" / "Local"))
    program_files = Path(os.environ.get("ProgramFiles") or r"C:\Program Files")
    out.extend([
        str(Path(sys.executable).resolve().parent / "node.exe"),
        str(local / "Programs" / "nodejs" / "node.exe"),
        str(program_files / "nodejs" / "node.exe"),
        str(home / "scoop" / "shims" / "node.exe"),
    ])
    return out


def find_node() -> str | None:
    for cand in _node_candidates():
        try:
            if cand and Path(cand).is_file():
                return str(cand)
        except Exception:
            continue
    return None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _get_json(url: str, timeout: float = 2.0) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with _OPENER.open(req, timeout=timeout) as resp:
        raw = resp.read(2 * 1024 * 1024).decode("utf-8", "replace")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("bad json")
    return data


def _log_tail(limit: int = 500) -> str:
    try:
        text = LOG_FILE.read_text(encoding="utf-8", errors="replace")[-limit:].strip()
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        return lines[-1][:300] if lines else ""
    except Exception:
        return ""


def _kill_proc(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except Exception:
                proc.kill()
                try:
                    proc.wait(timeout=1)
                except Exception:
                    pass
    except Exception:
        pass


def _terminate_locked() -> None:
    global _PROC, _PORT, _TOKEN
    _kill_proc(_PROC)
    _PROC = None
    _PORT = 0
    _TOKEN = ""


def _start_locked() -> bool:
    """启动 Node 桥接；已有健康进程则直接复用。调用方需持有 _LOCK。"""
    global _PROC, _PORT, _TOKEN, _LAST_ERROR
    if _PROC is not None and _PROC.poll() is None:
        return True
    _LAST_ERROR = ""
    node = find_node()
    if not node:
        _LAST_ERROR = "没有找到 Node.js，无法读取 WorkBuddy 登录态；请安装 Node.js 后再点「重新检测账号」。"
        return False
    plugin = find_plugin()
    if not plugin:
        _LAST_ERROR = "没有找到 DSH 的 WorkBuddy 插件（dsh-connect-workbuddy）；请先在 DSH 里登录 WorkBuddy。"
        return False
    script = _resource("wb_bridge.mjs")
    if not script.is_file():
        _LAST_ERROR = "工具箱缺少 wb_bridge.mjs，无法启动 WorkBuddy 桥接。"
        return False

    port = _free_port()
    token = secrets.token_urlsafe(32)
    env = os.environ.copy()
    env["ZB_BRIDGE_TOKEN"] = token
    args = [
        node, str(script),
        "--port", str(port),
        "--plugin", str(plugin),
        "--parent-pid", str(os.getpid()),
    ]
    flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "ab") as log_f:
            proc = subprocess.Popen(
                args,
                cwd=str(plugin.parent),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=log_f,
                creationflags=flags,
            )
    except Exception as exc:
        _LAST_ERROR = f"WorkBuddy 桥接启动失败：{exc}"
        return False

    deadline = time.time() + 12.0
    healthy = False
    while time.time() < deadline:
        if proc.poll() is not None:
            break
        try:
            data = _get_json(f"http://127.0.0.1:{port}/health", timeout=0.8)
            if data.get("ok"):
                healthy = True
                break
        except Exception:
            pass
        time.sleep(0.2)

    if not healthy:
        _kill_proc(proc)
        tail = _log_tail()
        _LAST_ERROR = "WorkBuddy 桥接启动失败" + (f"：{tail}" if tail else "（请检查 Node.js 和 DSH WorkBuddy 插件）")
        return False

    _PROC = proc
    _PORT = port
    _TOKEN = token
    return True


def _health_locked() -> dict[str, Any]:
    if _PROC is None or _PROC.poll() is not None:
        raise RuntimeError(_LAST_ERROR or "WorkBuddy 桥接未启动")
    data = _get_json(f"http://127.0.0.1:{_PORT}/health", timeout=2.0)
    if not data.get("ok"):
        raise RuntimeError("WorkBuddy 桥接返回异常")
    return data


def _state_locked(refresh: bool) -> dict[str, Any]:
    global _STATE, _LAST_ERROR
    now = time.time()
    cached = _STATE.get("value")
    if not refresh and isinstance(cached, dict):
        ttl = _STATE_TTL if cached.get("ok") else _FAIL_TTL
        if now - float(_STATE.get("at") or 0) < ttl:
            return dict(cached)

    if _PROC is None or _PROC.poll() is not None:
        _terminate_locked()
        started = _start_locked()
    else:
        started = True

    if started:
        try:
            health = _health_locked()
            regions = health.get("regions") if isinstance(health.get("regions"), dict) else {}
            cn = regions.get("cn") if isinstance(regions.get("cn"), dict) else {}
            gl = regions.get("global") if isinstance(regions.get("global"), dict) else {}
            value = {
                "ok": True,
                "port": _PORT,
                "cn_signed_in": bool(cn.get("signedIn")),
                "global_signed_in": bool(gl.get("signedIn")),
                "message": "",
            }
        except Exception as exc:
            value = {"ok": False, "port": 0, "cn_signed_in": False, "global_signed_in": False,
                     "message": f"WorkBuddy 桥接暂时没有响应：{exc}"}
            _terminate_locked()
    else:
        value = {"ok": False, "port": 0, "cn_signed_in": False, "global_signed_in": False,
                 "message": _LAST_ERROR or "WorkBuddy 桥接尚未就绪"}

    _STATE = {"at": time.time(), "value": value}
    return dict(value)


def ensure_started() -> bool:
    """在服务启动时预热桥接（失败不阻塞界面，状态页会给提示）。"""
    with _LOCK:
        return _start_locked()


def state(refresh: bool = False) -> dict[str, Any]:
    with _LOCK:
        return _state_locked(refresh)


def stop() -> None:
    with _LOCK:
        _terminate_locked()
        _STATE["value"] = None
        _STATE["at"] = 0.0


def _region_for_provider(pid: str) -> str | None:
    if pid == "workbuddy":
        return "cn"
    if pid == "workbuddy-global":
        return "global"
    return None


def info_for_provider(pid: str, refresh: bool = False) -> dict[str, Any]:
    """给 resolve_provider 用：内部含本机桥接令牌，绝不能直接返回给前端。"""
    region = _region_for_provider(pid)
    if region is None:
        return {"configured": False, "base_url": "", "api_key": "", "message": ""}
    st = state(refresh=refresh)
    label = "WorkBuddy 国内版" if region == "cn" else "WorkBuddy 国际版"
    if not st.get("ok"):
        return {"configured": False, "base_url": "", "api_key": "",
                "message": st.get("message") or "WorkBuddy 桥接尚未就绪"}
    signed_in = bool(st.get("cn_signed_in") if region == "cn" else st.get("global_signed_in"))
    if not signed_in:
        return {"configured": False, "base_url": "", "api_key": "",
                "message": f"{label}在 DSH 里还没有登录；请先在 DSH 里登录该账号，再回来点「重新检测账号」。"}
    route = "wb" if region == "cn" else "wbg"
    return {
        "configured": True,
        "base_url": f"http://127.0.0.1:{st['port']}/{route}/v1",
        "api_key": _TOKEN,
        "message": f"已检测到 DSH 的 {label}登录态，会自动续期。",
    }


atexit.register(stop)
