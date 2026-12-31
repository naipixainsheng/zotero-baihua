# -*- coding: utf-8 -*-
"""Zotero 白话翻译工具箱 — local desktop helper.

A small Flask service + Edge app window.  Translation is performed by the
existing Zotero/pdf2zh pipeline in F:\\2026_10PDFtranslate\\大白话批注\\work, so
we do not duplicate the engine.  The app only adds configuration, the DSH
style model picker, job control and logs.
"""
from __future__ import annotations

import argparse
import copy
import datetime as _dt
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, request, send_from_directory

import secret_store
import wb_bridge

# ---------------------------------------------------------------------------
# Paths and defaults
# ---------------------------------------------------------------------------
SOURCE_DIR = Path(__file__).resolve().parent
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", SOURCE_DIR))
WEB_DIR = BUNDLE_DIR / "web"
if not WEB_DIR.exists():  # direct run from the repository
    WEB_DIR = SOURCE_DIR / "web"

CONFIG_DIR = Path(os.environ.get("APPDATA") or Path.home()) / "ZoteroBaihua"
CONFIG_FILE = CONFIG_DIR / "config.json"
DSH_CREDENTIALS = Path.home() / ".dsh" / ".credentials.yaml"
DSH_PROFILE = Path.home() / ".dsh" / "profiles" / "web" / "cordis.patch.yml"

DEFAULT_WORK = Path(r"F:\2026_10PDFtranslate\大白话批注\work")
DEFAULT_TRANSLATE_PYTHON = Path(r"F:\2026_10PDFtranslate\PDF\PDF_Translator\env\python.exe")
DEFAULT_OUTPUT = Path(r"F:\2026_10PDFtranslate\大白话批注\输出")
ZOTERO_BASE = "http://127.0.0.1:23119/api/users/0"
ZOTERO_DATA = Path(os.environ.get("ZOTERO_DATA_DIR") or (Path.home() / "Zotero"))
PAID_HOSTS = ("api.deepseek.com", "api.ginka.asia")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

PROVIDERS: dict[str, dict[str, Any]] = {
    "deepseek-official": {
        "name": "DeepSeek 官方",
        "short": "DS官方",
        "default_base": "https://api.deepseek.com",
        "dsh_key": "DEEPSEEK_API_KEY",
        "note": "官方 API，按量计费",
        "order": 0,
    },
    "amd-tokenfactory": {
        "name": "AMD Token Factory",
        "short": "AMD",
        "default_base": "https://developer.amd.com.cn/radeon/api/v1",
        "dsh_key": "AMD_TF_API_KEY",
        "note": "OpenAI 兼容接口",
        "order": 1,
    },
    "nbu": {
        "name": "NBU 校内网关",
        "short": "NBU",
        "default_base": "http://127.0.0.1:18790/v1",
        "dsh_key": "NBU_API_KEY",
        "note": "本地 18790 端口，需先启动 NBU 通道",
        "order": 2,
    },
    "workbuddy": {
        "name": "WorkBuddy 国内版",
        "short": "WB",
        "default_base": "",
        "dsh_key": None,
        "note": "自动读取 DSH 里的 WorkBuddy 登录态并续期，无需填写接口和密钥",
        "auto_bridge": True,
        "order": 3,
    },
    "workbuddy-global": {
        "name": "WorkBuddy 国际版",
        "short": "WB-global",
        "default_base": "",
        "dsh_key": None,
        "note": "自动读取 DSH 里的 WorkBuddy 登录态并续期，无需填写接口和密钥",
        "auto_bridge": True,
        "order": 4,
    },
}


def _now() -> str:
    return _dt.datetime.now().strftime("%H:%M:%S")


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _default_config() -> dict[str, Any]:
    return {
        "provider": "deepseek-official",
        "model_id": "deepseek-flash",
        "mode": "deep",
        "effort": "low",
        "output_dir": str(DEFAULT_OUTPUT),
        "pages": "",
        "auto_qa": True,
        "auto_deepnote": True,
        "providers": {
            pid: {
                "base_url": "",
                "use_dsh_key": bool(p["dsh_key"]),
            }
            for pid, p in PROVIDERS.items()
        },
    }


def load_config() -> dict[str, Any]:
    cfg = _default_config()
    migrated = False
    try:
        raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for k in ("provider", "model_id", "mode", "effort", "output_dir", "pages",
                      "auto_qa", "auto_deepnote"):
                if k in raw:
                    cfg[k] = raw[k]
            if isinstance(raw.get("providers"), dict):
                for pid, p in cfg["providers"].items():
                    saved = raw["providers"].get(pid) or {}
                    if isinstance(saved, dict):
                        if isinstance(saved.get("base_url"), str):
                            p["base_url"] = saved["base_url"]
                        legacy_key = saved.get("api_key")
                        if isinstance(legacy_key, str) and legacy_key.strip():
                            # One-time migration of old plaintext keys into DPAPI.
                            try:
                                secret_store.set_secret(pid, legacy_key.strip())
                                migrated = True
                            except Exception:
                                migrated = True  # still rewrite without the key field
                        if isinstance(saved.get("use_dsh_key"), bool):
                            p["use_dsh_key"] = saved["use_dsh_key"]
    except Exception:
        pass
    if migrated:
        save_config(cfg)
    return cfg


def save_config(cfg: dict[str, Any]) -> None:
    clean = json.loads(json.dumps(cfg, ensure_ascii=False))
    for saved in (clean.get("providers") or {}).values():
        if isinstance(saved, dict):
            saved.pop("api_key", None)
    _atomic_write(CONFIG_FILE, json.dumps(clean, ensure_ascii=False, indent=2))


_DSH_REFS_CACHE: dict[str, Any] | None = None
_DSH_REFS_MTIME = 0.0


def dsh_refs() -> dict[str, str]:
    """Read only the API-key refs from DSH's credential file; never log values."""
    global _DSH_REFS_CACHE, _DSH_REFS_MTIME
    try:
        mtime = DSH_CREDENTIALS.stat().st_mtime
    except OSError:
        return {}
    if _DSH_REFS_CACHE is not None and mtime == _DSH_REFS_MTIME:
        return _DSH_REFS_CACHE
    try:
        import yaml

        data = yaml.safe_load(DSH_CREDENTIALS.read_text(encoding="utf-8")) or {}
        refs = data.get("refs") if isinstance(data, dict) else {}
        out: dict[str, str] = {}
        if isinstance(refs, dict):
            for k, v in refs.items():
                if isinstance(v, str):
                    out[str(k)] = v
                elif isinstance(v, dict):
                    for field in ("value", "secret", "key"):
                        if isinstance(v.get(field), str):
                            out[str(k)] = v[field]
                            break
        _DSH_REFS_CACHE = out
        _DSH_REFS_MTIME = mtime
        return out
    except Exception:
        return {}


def resolve_provider(cfg: dict[str, Any], pid: str) -> dict[str, Any]:
    meta = PROVIDERS.get(pid)
    if not meta:
        return {"id": pid, "base_url": "", "api_key": "", "key_source": "none", "configured": False}
    if meta.get("auto_bridge"):
        info = wb_bridge.info_for_provider(pid)
        return {
            "id": pid,
            "base_url": info["base_url"],
            "api_key": info["api_key"],
            "key_source": "workbuddy-bridge" if info["configured"] else "none",
            "configured": bool(info["configured"]),
            "auto_bridge": True,
            "bridge_message": info["message"],
        }
    saved = (cfg.get("providers") or {}).get(pid) or {}
    base_url = (saved.get("base_url") or meta["default_base"] or "").strip().rstrip("/")
    api_key = ""
    source = "none"
    try:
        stored_key = secret_store.get_secret(pid)
    except Exception:
        stored_key = ""
    if stored_key:
        api_key = stored_key
        source = "saved"
    elif saved.get("use_dsh_key", bool(meta["dsh_key"])) and meta.get("dsh_key"):
        api_key = dsh_refs().get(meta["dsh_key"], "")
        if api_key:
            source = "dsh"
    configured = bool(base_url and api_key)
    return {
        "id": pid,
        "base_url": base_url,
        "api_key": api_key,
        "key_source": source,
        "configured": configured,
    }


def provider_ready(cfg: dict[str, Any]) -> dict[str, bool]:
    return {pid: bool(resolve_provider(cfg, pid)["configured"]) for pid in PROVIDERS}


def provider_public(cfg: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    refs = dsh_refs()
    for pid, meta in PROVIDERS.items():
        resolved = resolve_provider(cfg, pid)
        saved = (cfg.get("providers") or {}).get(pid) or {}
        key = resolved["api_key"]
        auto = bool(meta.get("auto_bridge"))
        # 桥接令牌是本机临时密钥，不能像普通 API Key 一样露末四位。
        hint = "" if auto else (("…" + key[-4:]) if len(key) >= 4 else "")
        dsh_available = bool(meta.get("dsh_key") and refs.get(meta["dsh_key"]))
        out[pid] = {
            "id": pid,
            "name": meta["name"],
            "short": meta["short"],
            "note": meta["note"],
            "default_base_url": meta["default_base"],
            "base_url": resolved["base_url"],
            "configured": resolved["configured"],
            "key_source": resolved["key_source"],
            "has_key": bool(key) and not auto,
            "key_hint": hint,
            "use_dsh_key": False if auto else bool(saved.get("use_dsh_key", bool(meta["dsh_key"]))),
            "dsh_key_available": dsh_available,
            "can_use_dsh_key": False if auto else bool(meta.get("dsh_key")),
            "needs_paid_confirm": any(h in resolved["base_url"].lower() for h in PAID_HOSTS),
            "auto_bridge": auto,
            "bridge_message": resolved.get("bridge_message") or "",
            "order": meta["order"],
        }
    return out


def engine_public() -> dict[str, Any]:
    work = DEFAULT_WORK
    py = DEFAULT_TRANSLATE_PYTHON
    return {
        "work_dir": str(work),
        "run_translate": (work / "run_translate.py").exists(),
        "translate_python": str(py),
        "translate_python_exists": py.exists(),
        "pipeline_python": _pipeline_python(),
        "engine_ready": (work / "run_translate.py").exists() and py.exists(),
    }


def _pipeline_python() -> str:
    """Python used for the local QA / deepnote steps (pdf2zh_next uses its own env)."""
    for name in ("python", "python3"):
        found = shutil.which(name)
        if found:
            return found
    local = os.environ.get("LOCALAPPDATA")
    if local:
        base = Path(local) / "Programs" / "Python"
        if base.exists():
            for cand in sorted(base.glob("Python*/python.exe"), reverse=True):
                if cand.exists():
                    return str(cand)
    if not getattr(sys, "frozen", False):
        return sys.executable
    return "python"


def _model_ready(cfg: dict[str, Any]) -> dict[str, bool]:
    return provider_ready(cfg)


def bootstrap_payload() -> dict[str, Any]:
    cfg = load_config()
    ready = provider_ready(cfg)
    import catalog

    sections = catalog.build_catalog(ready)
    if catalog.find_model(sections, cfg["provider"], cfg["model_id"]) is None:
        cfg["provider"], cfg["model_id"] = "deepseek-official", "deepseek-flash"
    model = catalog.find_model(sections, cfg["provider"], cfg["model_id"])
    return {
        "config": {
            "provider": cfg["provider"],
            "model_id": cfg["model_id"],
            "mode": cfg["mode"] if cfg["mode"] in ("fast", "deep") else "deep",
            "effort": cfg.get("effort") or "",
            "output_dir": cfg.get("output_dir") or str(DEFAULT_OUTPUT),
            "pages": cfg.get("pages") or "",
            "auto_qa": bool(cfg.get("auto_qa", True)),
            "auto_deepnote": bool(cfg.get("auto_deepnote", True)),
        },
        "model": model,
        "catalog": sections,
        "providers": provider_public(cfg),
        "engine": engine_public(),
    }


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------
class Job:
    def __init__(self, job_id: str, src: str, mode: str, out_dir: str):
        self.id = job_id
        self.lock = threading.RLock()
        self.logs: list[str] = []
        self.proc: subprocess.Popen | None = None
        self.cancelled = False
        self.data: dict[str, Any] = {
            "id": job_id,
            "status": "running",
            "stage": "starting",
            "message": "正在准备翻译…",
            "progress": 3,
            "src": src,
            "mode": mode,
            "out_dir": out_dir,
            "started_at": time.time(),
            "finished_at": None,
            "result": None,
            "warnings": [],
        }

    def log(self, line: str) -> None:
        clean = ANSI_RE.sub("", str(line)).replace("\r", " ").strip()
        if not clean:
            return
        with self.lock:
            self.logs.append(f"[{_now()}] {clean}")
            if len(self.logs) > 5000:
                del self.logs[:500]

    def set(self, **kwargs: Any) -> None:
        with self.lock:
            self.data.update(kwargs)

    def snapshot(self, offset: int = 0) -> dict[str, Any]:
        with self.lock:
            data = dict(self.data)
            data["logs"] = self.logs[offset:]
            data["log_total"] = len(self.logs)
            data["elapsed"] = round((data.get("finished_at") or time.time()) - data["started_at"], 1)
        return data


JOBS: dict[str, Job] = {}
JOBS_LOCK = threading.Lock()
LAST_JOB: str | None = None
QUEUE: list[dict[str, Any]] = []
QUEUE_LOCK = threading.RLock()
ACTIVE_JOB: str | None = None
QUEUE_PAUSED = False
QUEUE_PAUSE_REASON: str | None = None
OUTPUT_ROOT_CACHE: Path | None = None


def _new_job_id() -> str:
    # A short random suffix keeps rapid submissions (and queue entries) unique.
    return _dt.datetime.now().strftime("%Y%m%d-%H%M%S-") + f"{int(time.time() * 1000) % 1000:03d}-{uuid.uuid4().hex[:4]}"


def _safe_stem(name: str) -> str:
    stem = re.sub(r"[^\w\u4e00-\u9fff.-]+", "_", name, flags=re.UNICODE).strip("._")
    return (stem or "paper")[:60]


def _free_job_dir(root: Path, stem: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    base = f"{_safe_stem(stem)}_{_dt.datetime.now().strftime('%Y%m%d_%H%M%S')}"
    for i in range(100):
        cand = root / (base if i == 0 else f"{base}_{i}")
        try:
            cand.mkdir()
            return cand
        except FileExistsError:
            continue
    raise RuntimeError("无法创建输出目录")


def _stream_process(job: Job, cmd: list[str], cwd: Path | None = None,
                    env: dict[str, str] | None = None) -> int:
    flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
    popen_kwargs: dict[str, Any] = dict(
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=env,
        creationflags=flags,
    )
    try:
        proc = subprocess.Popen(cmd, **popen_kwargs)
    except Exception as exc:
        job.log(f"启动进程失败：{type(exc).__name__}: {exc}")
        return 127
    with job.lock:
        if job.cancelled:
            try:
                proc.terminate()
            except Exception:
                pass
        job.proc = proc
    assert proc.stdout is not None
    try:
        for raw in proc.stdout:
            job.log(raw)
    finally:
        try:
            code = proc.wait()
        except Exception:
            code = 1
    with job.lock:
        job.proc = None
    return int(code or 0)


def _find_pdf(job_dir: Path) -> Path | None:
    files = [p for p in job_dir.glob("*.pdf") if p.is_file()]
    if not files:
        return None
    # Prefer the bilingual output with only Chinese text (mono).
    def score(p: Path) -> tuple[int, float]:
        name = p.name.lower()
        return (2 if "mono" in name else 1 if "zh" in name else 0, p.stat().st_mtime)
    return max(files, key=score)


def _zotero_get(path: str) -> Any:
    """Local Zotero API (read); bypass any system proxy for localhost."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(
        ZOTERO_BASE + path,
        headers={"Accept": "application/json", "Zotero-API-Version": "3"},
    )
    with opener.open(req, timeout=6) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _run_job(job: Job, cfg: dict[str, Any], src: Path, mode: str,
             provider_id: str, model: dict[str, Any], effort: str,
             out_root: Path, pages: str, auto_qa: bool, auto_deepnote: bool,
             agree_paid: bool, zotero_key: str = "", zotero_creator: str = "") -> None:
    global LAST_JOB
    work = DEFAULT_WORK
    translate_py = DEFAULT_TRANSLATE_PYTHON
    job_dir = Path(job.data["out_dir"])
    resolved = resolve_provider(cfg, provider_id)
    job.log(f"模型：{model.get('name')}（{provider_id}/{model.get('api_model')}）")
    job.log(f"档位：{'深度版' if mode == 'deep' else '简约版'}；输出目录：{job_dir}")
    job.log(f"翻译引擎：{work / 'run_translate.py'}")
    job.set(stage="translating", progress=8, message="正在翻译，请稍候…")

    pay_flags = {}
    if any(h in resolved["base_url"].lower() for h in PAID_HOSTS):
        if not agree_paid:
            job.set(status="error", stage="error", progress=100, finished_at=time.time(),
                    message="该通道按量计费，需要先确认后才可开始。")
            job.log("已取消：计费通道未确认扣费。")
            return
        pay_flags["i_agree_to_pay"] = True

    payload: dict[str, Any] = {
        "src": str(src),
        "out_dir": str(job_dir),
        "mode": mode,
        "model": model.get("api_model"),
        "lang_in": "en",
        "lang_out": "zh-CN",
        "no_dual": True,
        "no_mono": False,
        "qps": 8,
        "workers": 4,
        "base_url": resolved["base_url"],
        "api_key": resolved["api_key"],
        **pay_flags,
    }
    if pages.strip():
        payload["pages"] = pages.strip()
    if mode == "deep":
        # Override the pipeline default only when the user explicitly chose
        # an effort supported by this model.  "auto" leaves it to the model.
        if effort and effort != "auto":
            payload["reasoning"] = effort
        else:
            payload["reasoning"] = ""
    else:
        # 简约版 stays cheap: no chain-of-thought request.
        payload["reasoning"] = ""

    job_json = job_dir / "job.json"
    _atomic_write(job_json, json.dumps({k: v for k, v in payload.items() if k != "api_key"},
                                       ensure_ascii=False, indent=2))
    env = os.environ.copy()
    env.update({"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1",
                "PYTHONPATH": str(work)})
    # Keep the API key out of the visible job record.  run_translate.py needs a
    # complete JSON input (including base_url + api_key), so use a short-lived
    # hidden input file and delete it as soon as the child exits.
    run_input = job_dir / ".run-input.json"
    _atomic_write(run_input, json.dumps(payload, ensure_ascii=False, indent=2))
    try:
        code = _stream_process(job, [str(translate_py), str(work / "run_translate.py"), str(run_input)],
                               cwd=work, env=env)
    finally:
        try:
            run_input.unlink(missing_ok=True)
        except OSError:
            pass
    if job.cancelled:
        job.set(status="cancelled", stage="cancelled", progress=100, finished_at=time.time(),
                message="已停止翻译。")
        job.log("任务已停止。")
        return
    if code != 0:
        job.set(status="error", stage="error", progress=100, finished_at=time.time(),
                message=f"翻译失败（退出码 {code}），请查看日志末尾。")
        job.log(f"翻译进程异常退出，退出码 {code}")
        return

    mono = _find_pdf(job_dir)
    if not mono:
        job.set(status="error", stage="error", progress=100, finished_at=time.time(),
                message="翻译进程结束，但没有找到中文 PDF。")
        job.log("没有在输出目录中找到 PDF 产物。")
        return
    job.log(f"翻译完成：{mono.name}")
    job.set(progress=58, message="中文 PDF 已生成，正在做收尾…")

    result_files: list[dict[str, str]] = [{"kind": "pdf", "label": "中文译文", "path": str(mono)}]
    warnings: list[str] = []

    # The pdf2zh text layer can leave U+0001/U+0003 control characters where
    # spaces belong.  Repair them in place (cheap, local) before QA, deepnote
    # and annotation so the delivered PDF and reports describe the same file.
    fixed = job_dir / f"{mono.stem}.fixed.pdf"
    job.set(stage="fixtext", progress=62, message="正在修复译文文本层…")
    job.log("— 修复译文文本层（控制符还原）—")
    fix_code = _stream_process(
        job,
        [_pipeline_python(), str(work / "pipeline.py"), "fixtext", str(mono), str(fixed)],
        cwd=work, env=env,
    )
    if fix_code == 0 and fixed.exists():
        try:
            # Keep the original pdf2zh output next to the repaired file.
            raw = job_dir / f"{mono.stem}.raw.pdf"
            if not raw.exists():
                mono.replace(raw)
            mono = fixed
            result_files[0]["path"] = str(mono)
            job.log(f"文本层已修复：{mono.name}")
        except OSError as exc:
            warnings.append("译文文本层修复结果未能作为交付文件，已保留原始译文。")
            job.log(f"文本层修复文件处理失败：{exc}")
    else:
        warnings.append("译文文本层修复未完成，已保留原始译文。")
        job.log(f"文本层修复退出码 {fix_code}，已继续。")

    if mode == "deep" and auto_qa:
        qa_json = job_dir / "qa.json"
        job.set(stage="qa", progress=66, message="正在做翻译质检…")
        job.log("— 开始翻译质检 —")
        env2 = env.copy()
        env2["PYTHONPATH"] = str(work)
        qa_cmd = [_pipeline_python(), str(work / "pipeline.py"), "qa", str(mono),
                  "--en", str(src), "--json", str(qa_json)]
        if pages.strip():
            # Only QA the pages that were actually translated; the mono PDF still
            # contains every original page because pdf2zh preserves the document.
            qa_cmd += ["--pages", pages.strip()]
        qa_code = _stream_process(
            job,
            qa_cmd,
            cwd=work, env=env2,
        )
        if qa_json.exists():
            result_files.append({"kind": "qa", "label": "质检报告", "path": str(qa_json)})
        if qa_code == 0:
            job.log("翻译质检通过。")
        elif qa_code == 1:
            warnings.append("翻译质检发现需要人工查看的项目，已保留报告。")
            job.log("质检完成，但有需要人工查看的项目（不阻塞交付）。")
        else:
            warnings.append("翻译质检未能完成，已跳过。")
            job.log(f"质检进程退出码 {qa_code}，已跳过。")

    if mode == "deep" and auto_deepnote:
        deep_md = job_dir / "deepnote.md"
        job.set(stage="deepnote", progress=80, message="正在生成深度精读资料…")
        job.log("— 开始生成深度精读资料（结构 / 公式 / 表格 / 术语 / 锚点）—")
        env3 = env.copy()
        env3["PYTHONPATH"] = str(work)
        deep_code = _stream_process(
            job,
            [_pipeline_python(), str(work / "pipeline.py"), "deep", str(mono),
             "--en", str(src), "--out", str(deep_md)],
            cwd=work, env=env3,
        )
        if deep_md.exists():
            result_files.append({"kind": "deepnote", "label": "精读资料", "path": str(deep_md)})
        if deep_code == 0:
            job.log("深度精读资料已生成。")
        else:
            warnings.append("深度精读资料生成未完全成功，译文仍可使用。")
            job.log(f"深度精读生成退出码 {deep_code}（不影响译文打开）。")

    # ---- Plain-Chinese annotations (both modes) ---------------------------
    # The selected model writes the right-column notes (and, in deep mode, the
    # digest pages).  The existing build/verify tools do the PDF work.  If the
    # model fails, keep the translated PDF instead of creating an empty shell.
    primary_pdf = mono
    suffix = "（深度版）" if mode == "deep" else ""
    final_pdf = job_dir / f"{src.stem}_白话精读{suffix}.pdf"
    spec_path = job_dir / f"{src.stem}.spec.json"
    job.set(stage="annotate", progress=90, message="正在用所选模型生成白话批注…")
    job.log("— 用所选模型生成白话批注" + ("与白话详解页" if mode == "deep" else "") + " —")
    ann_env = env.copy()
    ann_env["PYTHONPATH"] = str(work)
    # Secret goes only through the child process environment, never argv/files.
    ann_env["ZB_API_KEY"] = resolved["api_key"]
    ann_script = BUNDLE_DIR / "annotate.py"
    if not ann_script.exists():
        ann_script = SOURCE_DIR / "annotate.py"
    ann_code = _stream_process(
        job,
        [_pipeline_python(), str(ann_script), "--mono", str(mono), "--pages", pages.strip(),
         "--out-spec", str(spec_path), "--out-pdf", str(final_pdf),
         "--model", str(model.get("api_model") or ""), "--base-url", resolved["base_url"],
         "--mode", mode],
        cwd=work, env=ann_env,
    )
    if ann_code == 0 and spec_path.exists():
        if mode == "deep":
            try:
                spec_info = json.loads(spec_path.read_text(encoding="utf-8"))
                sel = spec_info.get("only_pages") or []
                if len(sel) <= 1:
                    want_digests = len(sel)
                else:
                    idxs = {0, len(sel) - 1, len(sel) // 3, (2 * len(sel)) // 3}
                    want_digests = len(idxs)
                got_digests = len(spec_info.get("digests") or [])
                if got_digests < want_digests:
                    warnings.append(
                        f"白话详解页只生成了 {got_digests}/{want_digests} 张，其余页已保留右栏批注。"
                    )
            except Exception:
                pass
        job.set(stage="build", progress=94, message="正在排版白话批注 PDF…")
        job.log("— 排版白话批注（加宽正文 + 右栏 + 详解页）—")
        build_code = _stream_process(
            job,
            [_pipeline_python(), str(work / "pipeline.py"), "build", str(spec_path)],
            cwd=work, env=ann_env,
        )
        if build_code == 0 and final_pdf.exists():
            primary_pdf = final_pdf
            result_files[0]["label"] = "中文译文（未加批注）"
            result_files.insert(0, {"kind": "pdf", "label": "白话精读 PDF", "path": str(final_pdf)})
            result_files.append({"kind": "spec", "label": "批注规格", "path": str(spec_path)})
            job.log(f"白话精读 PDF 已生成：{final_pdf.name}")
            job.set(stage="verify", progress=97, message="正在校验白话批注 PDF…")
            job.log("— 校验批注 PDF —")
            verify_code = _stream_process(
                job,
                [_pipeline_python(), str(work / "pipeline.py"), "verify", str(spec_path)],
                cwd=work, env=ann_env,
            )
            if verify_code == 0:
                job.log("白话批注 PDF 校验通过。")
            else:
                warnings.append("白话批注 PDF 校验发现需要人工查看的项目，已保留文件和日志。")
                job.log(f"校验退出码 {verify_code}，已保留成品。")
        else:
            warnings.append("白话批注排版未完成，已保留普通译文 PDF。")
            job.log(f"批注排版退出码 {build_code}，已保留普通译文。")
    else:
        warnings.append("白话批注生成未完成（可能是所选模型不支持或接口临时不可用），已保留普通译文 PDF。")
        job.log(f"批注生成退出码 {ann_code}，已保留普通译文。")

    # ---- Zotero auto-attach ------------------------------------------------
    zotero_result: dict[str, Any] | None = None
    if zotero_key:
        if primary_pdf == mono:
            warnings.append("白话批注 PDF 没有生成，未挂回 Zotero（普通译文仍已保存）。")
            job.log("没有可挂回的白话批注 PDF，跳过 Zotero 挂回。")
        else:
            label = "（深度版）" if mode == "deep" else ""
            creator = (zotero_creator or "").strip()[:24] or "中文"
            attach_title = f"{creator}详解版{label}"
            job.set(stage="attach", progress=99, message="正在挂回 Zotero…")
            job.log(f"— 挂回 Zotero 父条目 {zotero_key}：{attach_title} —")
            job.log("如弹出 Zotero 授权提示，请在 Zotero 里点「始终允许」，只需一次。")
            att_env = env.copy()
            att_env["PYTHONPATH"] = str(work)
            existing_key = ""
            try:
                children = _zotero_get(f"/items/{zotero_key}/children")
                for child in children:
                    d = child.get("data") or {}
                    if d.get("itemType") == "attachment" and str(d.get("title") or "").strip() == attach_title:
                        existing_key = str(child.get("key") or "")
                        break
            except Exception as exc:
                warnings.append("挂回 Zotero 失败：请先打开 Zotero 并确认本地接口可用。")
                job.log(f"读取 Zotero 条目失败：{type(exc).__name__}: {exc}")
            if not any("挂回 Zotero 失败" in w for w in warnings):
                cmd = [_pipeline_python(), str(work / "pipeline.py"), "attach",
                       zotero_key, str(primary_pdf), attach_title]
                if existing_key:
                    cmd.append(existing_key)
                att_code = _stream_process(job, cmd, cwd=work, env=att_env)
                if att_code == 1 and existing_key:
                    job.log("发现同名旧附件，自动删除旧附件并重挂…")
                    att_code = _stream_process(
                        job,
                        [_pipeline_python(), str(work / "pipeline.py"), "attach",
                         zotero_key, str(primary_pdf), attach_title, existing_key, "--reset"],
                        cwd=work, env=att_env,
                    )
                if att_code == 0:
                    zotero_result = {"attached": True, "parent": zotero_key, "title": attach_title}
                    job.log(f"已挂回 Zotero：{attach_title}")
                elif att_code == 1:
                    warnings.append("挂回 Zotero 遇到同名附件冲突，文件已保存，请在 Zotero 里手动处理旧附件。")
                    job.log("挂回退出码 1（附件冲突），已保留本地成品。")
                else:
                    warnings.append("挂回 Zotero 未成功，本地白话精读 PDF 仍可使用。")
                    job.log(f"挂回退出码 {att_code}，已保留本地成品。")

    elapsed = round(time.time() - job.data["started_at"], 1)
    msg = f"翻译完成，用时 {elapsed} 秒"
    if warnings:
        msg += "（有提醒，见日志）"
    job.set(
        status="done", stage="done", progress=100, finished_at=time.time(), message=msg,
        result={"pdf": str(primary_pdf), "files": result_files, "out_dir": str(job_dir),
                "zotero": zotero_result},
        warnings=warnings,
    )
    job.log(f"✔ {msg}")
    job.log(f"输出：{job_dir}")


# ---------------------------------------------------------------------------
# In-memory translation queue
# ---------------------------------------------------------------------------
def _mode_text(mode: str) -> str:
    return "深度版" if mode == "deep" else "简约版"


def _queue_item_public(item: dict[str, Any], position: int) -> dict[str, Any]:
    return {
        "queue_id": item["queue_id"],
        "job_id": item["job_id"],
        "position": position,
        "state": "waiting",
        "filename": item["src_name"],
        "src": item["src"],
        "mode": item["mode"],
        "mode_label": item["mode_label"],
        "provider": item["provider"],
        "provider_name": item["provider_name"],
        "model_id": item["model_id"],
        "model_name": item["model_name"],
        "effort": item["effort"],
        "pages": item["pages"],
        "pages_label": item["pages_label"],
        "auto_qa": item["auto_qa"],
        "auto_deepnote": item["auto_deepnote"],
        "out_dir": item["out_dir"],
        "submitted_at": item["submitted_at"],
    }


def _job_public(job: Job) -> dict[str, Any]:
    data = job.snapshot(0)
    status = str(data.get("status") or "")
    elapsed = data.get("elapsed")
    if elapsed is None and data.get("started_at"):
        elapsed = round((data.get("finished_at") or time.time()) - data["started_at"], 1)
    src = str(data.get("src") or "")
    return {
        "job_id": data.get("id"),
        "id": data.get("id"),
        "state": status,
        "status": status,
        "filename": data.get("filename") or Path(src).name,
        "src": src,
        "mode": data.get("mode"),
        "mode_label": data.get("mode_label") or _mode_text(str(data.get("mode") or "")),
        "provider": data.get("provider") or "",
        "provider_name": data.get("provider_name") or "",
        "model_id": data.get("model_id") or "",
        "model_name": data.get("model_name") or "",
        "effort": data.get("effort") or "",
        "pages": data.get("pages") or "",
        "pages_label": data.get("pages_label") or (data.get("pages") or "全部"),
        "auto_qa": bool(data.get("auto_qa", True)),
        "auto_deepnote": bool(data.get("auto_deepnote", True)),
        "out_dir": data.get("out_dir") or "",
        "stage": data.get("stage") or "",
        "progress": data.get("progress") or 0,
        "message": data.get("message") or "",
        "warnings": data.get("warnings") or [],
        "started_at": data.get("started_at"),
        "finished_at": data.get("finished_at"),
        "elapsed": elapsed,
    }


def _queue_snapshot() -> dict[str, Any]:
    with QUEUE_LOCK:
        active = None
        if ACTIVE_JOB:
            active_job = JOBS.get(ACTIVE_JOB)
            if active_job is not None:
                active = _job_public(active_job)
        waiting = [_queue_item_public(item, i + 1) for i, item in enumerate(QUEUE)]
        recent: list[dict[str, Any]] = []
        for job in list(JOBS.values()):
            if job.data.get("status") in ("done", "error", "cancelled"):
                recent.append(_job_public(job))
        recent.sort(key=lambda row: row.get("finished_at") or 0, reverse=True)
        return {
            "ok": True,
            "paused": QUEUE_PAUSED,
            "pause_reason": QUEUE_PAUSE_REASON,
            "active": active,
            "waiting": waiting,
            "waiting_count": len(waiting),
            "recent": recent[:15],
        }


def _on_job_finished(job: Job) -> None:
    """Release the queue slot and decide whether the next task may start."""
    global ACTIVE_JOB, QUEUE_PAUSED, QUEUE_PAUSE_REASON
    with QUEUE_LOCK:
        if ACTIVE_JOB != job.data.get("id"):
            return
        ACTIVE_JOB = None
        status = job.data.get("status")
        if status == "running":
            job.set(status="error", stage="error", progress=100, finished_at=time.time(),
                    message="任务意外结束，请查看日志。")
            status = "error"
        if status == "cancelled":
            QUEUE_PAUSED = True
            QUEUE_PAUSE_REASON = "已手动停止当前任务，队列已暂停。点「继续队列」从下一项开始。"
        elif status != "done":
            QUEUE_PAUSED = True
            reason = str(job.data.get("message") or "未知错误")
            QUEUE_PAUSE_REASON = f"上一项任务失败：{reason} 点「继续队列」跳过它，从下一项开始。"
        _dispatch_queue_locked()


def _run_queue_job(job: Job, item: dict[str, Any]) -> None:
    try:
        _run_job(
            job, item["_cfg"], Path(item["src"]), item["mode"], item["provider"],
            item["_model"], item["effort"], Path(item["_out_root"]), item["pages"],
            item["auto_qa"], item["auto_deepnote"], item["_agree_paid"],
            item["_zotero_key"], item["_zotero_creator"],
        )
    except Exception as exc:
        message = f"任务发生内部错误：{type(exc).__name__}: {exc}"
        job.log(message)
        job.set(status="error", stage="error", progress=100, finished_at=time.time(), message=message)
    finally:
        _on_job_finished(job)


def _dispatch_queue_locked() -> str | None:
    """Start the first waiting item. Caller must hold QUEUE_LOCK."""
    global ACTIVE_JOB, LAST_JOB
    if ACTIVE_JOB is not None or QUEUE_PAUSED or not QUEUE:
        return None
    item = QUEUE.pop(0)
    job_id = item["queue_id"]
    job = Job(job_id, item["src"], item["mode"], item["out_dir"])
    job.set(
        filename=item["src_name"], mode_label=item["mode_label"], provider=item["provider"],
        provider_name=item["provider_name"], model_id=item["model_id"],
        model_name=item["model_name"], effort=item["effort"], pages=item["pages"],
        pages_label=item["pages_label"], auto_qa=item["auto_qa"],
        auto_deepnote=item["auto_deepnote"], submitted_at=item["submitted_at"],
    )
    with JOBS_LOCK:
        JOBS[job_id] = job
        LAST_JOB = job_id
    ACTIVE_JOB = job_id
    thread = threading.Thread(
        target=_run_queue_job, args=(job, item), daemon=True, name=f"zotero-job-{job_id}",
    )
    thread.start()
    return job_id


def _start_job(payload: dict[str, Any]) -> tuple[dict[str, Any], int]:
    global LAST_JOB
    cfg = load_config()
    import catalog

    src = Path(str(payload.get("path") or "").strip().strip('"'))
    if not src.exists() or not src.is_file():
        return {"error": "找不到 PDF 文件，请重新选择。", "code": "file_not_found"}, 400
    if src.suffix.lower() != ".pdf":
        return {"error": "请选择 PDF 文件。", "code": "not_pdf"}, 400

    mode = payload.get("mode") if payload.get("mode") in ("deep", "fast") else cfg.get("mode", "deep")
    provider_id = str(payload.get("provider") or cfg.get("provider") or "")
    model_id = str(payload.get("model_id") or cfg.get("model_id") or "")
    ready = provider_ready(cfg)
    sections = catalog.build_catalog(ready)
    model = catalog.find_model(sections, provider_id, model_id)
    if not model:
        return {"error": "所选模型不在当前模型目录中，请重新选择。", "code": "model_not_found"}, 400
    if not model.get("ready"):
        resolved_now = resolve_provider(cfg, provider_id)
        detail = resolved_now.get("bridge_message") if resolved_now.get("auto_bridge") else ""
        return {
            "error": detail or f"“{PROVIDERS.get(provider_id, {}).get('name', provider_id)}”通道还没配置接口或密钥，请点右上角「设置」。",
            "code": "provider_not_configured",
            "provider": provider_id,
        }, 400

    resolved = resolve_provider(cfg, provider_id)
    agree = bool(payload.get("agree_paid"))
    if any(h in resolved["base_url"].lower() for h in PAID_HOSTS) and not agree:
        return {
            "error": "该通道按量计费，需要确认后才可开始。",
            "code": "paid_required",
            "provider": PROVIDERS[provider_id]["name"],
            "base_url": resolved["base_url"],
        }, 409

    output_dir = Path(str(payload.get("output_dir") or cfg.get("output_dir") or DEFAULT_OUTPUT))
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {"error": f"无法创建输出文件夹：{exc}", "code": "output_dir_error"}, 400
    pages = str(payload.get("pages") or "").strip()
    if len(pages) > 60:
        return {"error": "页码范围太长了。", "code": "bad_pages"}, 400
    effort = str(payload.get("effort") or cfg.get("effort") or "")
    auto_qa = bool(payload.get("auto_qa", cfg.get("auto_qa", True)))
    auto_deepnote = bool(payload.get("auto_deepnote", cfg.get("auto_deepnote", True)))
    zot = payload.get("zotero") if isinstance(payload.get("zotero"), dict) else {}
    zotero_key = str(zot.get("key") or "").strip().upper()
    if zotero_key and not re.fullmatch(r"[A-Z0-9]{8}", zotero_key):
        return {"error": "Zotero 条目编号格式不正确。", "code": "bad_zotero_key"}, 400
    zotero_creator = str(zot.get("creator") or "").strip()[:24]

    # Persist the visible choices so the next opening restores them.
    cfg.update({"provider": provider_id, "model_id": model_id, "mode": mode,
                "effort": effort, "output_dir": str(output_dir), "pages": pages,
                "auto_qa": auto_qa, "auto_deepnote": auto_deepnote})
    save_config(cfg)

    job_id = _new_job_id()
    try:
        job_dir = _free_job_dir(output_dir, src.stem)
    except Exception as exc:
        return {"error": str(exc), "code": "out_dir_error"}, 400

    # Everything that affects the run is captured now.  Later edits in the
    # settings dialog must not change a task that is already in the queue.
    item: dict[str, Any] = {
        "queue_id": job_id,
        "job_id": job_id,
        "src": str(src),
        "src_name": src.name,
        "mode": mode,
        "mode_label": _mode_text(mode),
        "provider": provider_id,
        "provider_name": PROVIDERS.get(provider_id, {}).get("name", provider_id),
        "model_id": model_id,
        "model_name": model.get("name") or model_id,
        "effort": effort,
        "pages": pages,
        "pages_label": pages or "全部",
        "auto_qa": auto_qa,
        "auto_deepnote": auto_deepnote,
        "out_dir": str(job_dir),
        "submitted_at": time.time(),
        "_cfg": copy.deepcopy(cfg),
        "_model": dict(model),
        "_out_root": str(output_dir),
        "_agree_paid": agree,
        "_zotero_key": zotero_key,
        "_zotero_creator": zotero_creator,
    }
    with QUEUE_LOCK:
        QUEUE.append(item)
        started_id = _dispatch_queue_locked()
        if started_id == job_id:
            state, position, queued = "running", 0, False
        else:
            state, queued = "waiting", True
            position = next((i + 1 for i, row in enumerate(QUEUE)
                             if row["queue_id"] == job_id), len(QUEUE) + 1)
        paused, pause_reason = QUEUE_PAUSED, QUEUE_PAUSE_REASON

    response: dict[str, Any] = {
        "job_id": job_id, "out_dir": str(job_dir), "queued": queued,
        "state": state, "position": position, "queue_position": position,
    }
    if queued:
        if paused:
            response["message"] = "队列已暂停，任务已加入排队。"
        elif position > 1:
            response["message"] = f"已加入排队，前面还有 {position - 1} 个等待任务。"
        else:
            response["message"] = "已加入排队。"
    if paused and pause_reason:
        response["pause_reason"] = pause_reason
    return response, 200


# ---------------------------------------------------------------------------
# Flask app
# ---------------------------------------------------------------------------
app = Flask(__name__, static_folder=None)
app.json.ensure_ascii = False


@app.after_request
def _no_cache(resp):
    if request.path.startswith("/assets/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/")
def index():
    return send_from_directory(WEB_DIR, "index.html")


@app.get("/assets/<path:name>")
def assets(name: str):
    return send_from_directory(WEB_DIR, name)


@app.get("/api/health")
def api_health():
    return jsonify({"ok": True, "app": "zotero-baihua-toolbox"})


@app.get("/api/bootstrap")
def api_bootstrap():
    return jsonify(bootstrap_payload())


@app.post("/api/workbuddy/refresh")
def api_workbuddy_refresh():
    """重新检测 DSH 里 WorkBuddy 国内/国际版的登录态。"""
    wb_bridge.state(refresh=True)
    return jsonify({"ok": True, **bootstrap_payload()})


def _zotero_item_summary(item: dict[str, Any]) -> dict[str, str]:
    data = item.get("data") or {}
    creators = data.get("creators") or []
    creator = ""
    if creators and isinstance(creators[0], dict):
        creator = str(creators[0].get("lastName") or creators[0].get("name") or "").strip()
    m = re.search(r"(?:19|20)\d{2}", str(data.get("date") or ""))
    return {
        "key": str(item.get("key") or ""),
        "title": str(data.get("title") or "（无标题）").strip(),
        "creator": creator,
        "year": m.group(0) if m else "",
        "itemType": str(data.get("itemType") or ""),
    }


@app.get("/api/zotero/items")
def api_zotero_items():
    """List top-level Zotero items for the in-app picker."""
    items: list[dict[str, str]] = []
    try:
        for start in range(0, 500, 100):
            batch = _zotero_get(f"/items/top?limit=100&start={start}&sort=date&direction=desc")
            if not isinstance(batch, list) or not batch:
                break
            for it in batch:
                if not isinstance(it, dict):
                    continue
                d = it.get("data") or {}
                if d.get("itemType") in ("attachment", "note", "annotation"):
                    continue
                if d.get("title"):
                    items.append(_zotero_item_summary(it))
            if len(batch) < 100:
                break
    except Exception as exc:
        return jsonify({
            "ok": False,
            "items": [],
            "error": "没有连上 Zotero。请先打开 Zotero 桌面版；本工具通过它的本地接口读取文献。",
            "detail": f"{type(exc).__name__}: {exc}",
        })
    return jsonify({"ok": True, "items": items, "data_dir": str(ZOTERO_DATA)})


@app.get("/api/zotero/item/<key>")
def api_zotero_item(key: str):
    """Return PDF attachments of one Zotero item with local storage paths."""
    key = key.strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{8}", key):
        return jsonify({"ok": False, "error": "条目编号格式不正确。"}), 400
    try:
        children = _zotero_get(f"/items/{key}/children")
    except Exception as exc:
        return jsonify({
            "ok": False,
            "error": "读取 Zotero 条目失败，请确认 Zotero 正在运行。",
            "detail": f"{type(exc).__name__}: {exc}",
        })
    attachments = []
    for child in children if isinstance(children, list) else []:
        d = child.get("data") or {}
        if d.get("itemType") != "attachment":
            continue
        filename = str(d.get("filename") or "")
        is_pdf = str(d.get("contentType") or "").lower() == "application/pdf" or filename.lower().endswith(".pdf")
        if not is_pdf or not filename:
            continue
        # Stored (imported) attachments live under <data>/storage/<key>/<file>,
        # not directly under <data>/<key>/.
        path = ZOTERO_DATA / "storage" / str(child.get("key") or "") / filename
        if not path.exists():
            path = ZOTERO_DATA / str(child.get("key") or "") / filename
        attachments.append({
            "key": str(child.get("key") or ""),
            "title": str(d.get("title") or filename),
            "filename": filename,
            "path": str(path) if path.exists() else "",
            "exists": path.exists(),
        })
    return jsonify({"ok": True, "key": key, "attachments": attachments})


@app.post("/api/prefs")
def api_prefs():
    data = request.get_json(silent=True) or {}
    cfg = load_config()
    import catalog

    sections = catalog.build_catalog(provider_ready(cfg))
    provider = data.get("provider", cfg.get("provider"))
    model_id = data.get("model_id", cfg.get("model_id"))
    model = catalog.find_model(sections, str(provider), str(model_id))
    if model:
        cfg["provider"] = model["provider"]
        cfg["model_id"] = model["model_id"]
    if data.get("mode") in ("deep", "fast"):
        cfg["mode"] = data["mode"]
    if isinstance(data.get("effort"), str):
        cfg["effort"] = data["effort"]
    if isinstance(data.get("output_dir"), str) and data["output_dir"].strip():
        cfg["output_dir"] = data["output_dir"].strip()
    if isinstance(data.get("pages"), str):
        cfg["pages"] = data["pages"].strip()[:60]
    if isinstance(data.get("auto_qa"), bool):
        cfg["auto_qa"] = data["auto_qa"]
    if isinstance(data.get("auto_deepnote"), bool):
        cfg["auto_deepnote"] = data["auto_deepnote"]
    save_config(cfg)
    return jsonify({"ok": True, "config": {k: cfg[k] for k in (
        "provider", "model_id", "mode", "effort", "output_dir", "pages",
        "auto_qa", "auto_deepnote")}})


@app.post("/api/providers")
def api_providers():
    data = request.get_json(silent=True) or {}
    cfg = load_config()
    updates = data.get("providers") if isinstance(data.get("providers"), dict) else {}
    for pid, meta in PROVIDERS.items():
        upd = updates.get(pid)
        if not isinstance(upd, dict):
            continue
        saved = cfg["providers"].setdefault(pid, {"base_url": "", "use_dsh_key": bool(meta["dsh_key"])})
        if isinstance(upd.get("base_url"), str):
            base = upd["base_url"].strip()
            if base and not re.match(r"^https?://", base, re.I):
                return jsonify({"error": f"{meta['name']} 的接口地址必须以 http:// 或 https:// 开头。"}), 400
            saved["base_url"] = base
        if isinstance(upd.get("api_key"), str) and upd["api_key"].strip():
            try:
                secret_store.set_secret(pid, upd["api_key"].strip())
            except Exception:
                return jsonify({"error": "无法用 Windows 凭据保护保存密钥；本次没有改动。"}), 500
        if upd.get("clear_key") is True:
            try:
                secret_store.clear_secret(pid)
            except Exception:
                return jsonify({"error": "无法清除 Windows 凭据保护中的密钥。"}), 500
        saved.pop("api_key", None)
        if isinstance(upd.get("use_dsh_key"), bool):
            saved["use_dsh_key"] = upd["use_dsh_key"]
    save_config(cfg)
    # 保存设置后顺便刷新一次 WorkBuddy 状态，这样刚在 DSH 里登录过能立刻显示。
    try:
        wb_bridge.state(refresh=True)
    except Exception:
        pass
    return jsonify({"ok": True, **bootstrap_payload()})


@app.post("/api/start")
def api_start():
    data = request.get_json(silent=True) or {}
    res, code = _start_job(data)
    return jsonify(res), code


@app.get("/api/job/<job_id>")
def api_job(job_id: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job:
        return jsonify({"error": "任务不存在或已过期。"}), 404
    try:
        offset = max(0, int(request.args.get("offset", "0")))
    except ValueError:
        offset = 0
    return jsonify(job.snapshot(offset))


@app.post("/api/job/<job_id>/cancel")
def api_cancel(job_id: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if not job:
        return jsonify({"error": "任务不存在。"}), 404
    with job.lock:
        job.cancelled = True
        proc = job.proc
    if proc and proc.poll() is None:
        job.log("正在停止翻译进程…")
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=0x08000000, timeout=15)
            else:
                proc.terminate()
        except Exception as exc:
            job.log(f"停止进程时出现异常：{exc}")
            try:
                proc.kill()
            except Exception:
                pass
    return jsonify({"ok": True})


@app.get("/api/queue")
def api_queue():
    return jsonify(_queue_snapshot())


@app.post("/api/queue/pause")
def api_queue_pause():
    global QUEUE_PAUSED, QUEUE_PAUSE_REASON
    with QUEUE_LOCK:
        if not QUEUE_PAUSED:
            QUEUE_PAUSED = True
            QUEUE_PAUSE_REASON = "队列已暂停：当前任务会继续跑完，但下一项不会自动开始。"
        payload = _queue_snapshot()
    return jsonify(payload)


@app.post("/api/queue/resume")
def api_queue_resume():
    global QUEUE_PAUSED, QUEUE_PAUSE_REASON
    with QUEUE_LOCK:
        QUEUE_PAUSED = False
        QUEUE_PAUSE_REASON = None
        _dispatch_queue_locked()
        payload = _queue_snapshot()
    return jsonify(payload)


@app.post("/api/queue/<queue_id>/move")
def api_queue_move(queue_id: str):
    data = request.get_json(silent=True) or {}
    direction = str(data.get("direction") or "").lower()
    if direction not in ("up", "down"):
        return jsonify({"error": "只能上移或下移排队任务。"}), 400
    with QUEUE_LOCK:
        index = next((i for i, row in enumerate(QUEUE) if row["queue_id"] == queue_id), None)
        if index is None:
            if ACTIVE_JOB == queue_id:
                return jsonify({"error": "正在执行的任务不能调整顺序。"}), 409
            return jsonify({"error": "排队任务不存在或已经开始执行。"}), 404
        target = index - 1 if direction == "up" else index + 1
        if target < 0:
            return jsonify({"error": "已经排在最前面了。"}), 400
        if target >= len(QUEUE):
            return jsonify({"error": "已经排在最后面了。"}), 400
        QUEUE[index], QUEUE[target] = QUEUE[target], QUEUE[index]
        payload = _queue_snapshot()
    return jsonify(payload)


@app.post("/api/queue/<queue_id>/remove")
def api_queue_remove(queue_id: str):
    with QUEUE_LOCK:
        index = next((i for i, row in enumerate(QUEUE) if row["queue_id"] == queue_id), None)
        if index is None:
            if ACTIVE_JOB == queue_id:
                return jsonify({"error": "正在执行的任务不能移除；如果要中止，请先停止当前任务。"}), 409
            return jsonify({"error": "排队任务不存在或已经开始执行。"}), 404
        QUEUE.pop(index)
        payload = _queue_snapshot()
    return jsonify(payload)


def _output_allowed(path: Path, job: Job | None = None) -> bool:
    try:
        rp = path.resolve()
    except Exception:
        return False
    roots = {Path(load_config().get("output_dir") or DEFAULT_OUTPUT).resolve()}
    if job and job.data.get("out_dir"):
        roots.add(Path(job.data["out_dir"]).resolve())
    for root in roots:
        try:
            rp.relative_to(root)
            return True
        except ValueError:
            pass
    return False


@app.post("/api/open")
def api_open():
    data = request.get_json(silent=True) or {}
    raw = str(data.get("path") or "").strip()
    if not raw:
        return jsonify({"error": "没有指定路径。"}), 400
    p = Path(raw)
    with JOBS_LOCK:
        jobs = list(JOBS.values())
    allowed = _output_allowed(p, None) or any(_output_allowed(p, job) for job in jobs)
    if not allowed:
        return jsonify({"error": "只能打开本工具输出目录里的文件。"}), 403
    if not p.exists():
        return jsonify({"error": "文件不存在，可能已被移动。"}), 404
    try:
        os.startfile(str(p))  # type: ignore[attr-defined]
    except Exception as exc:
        return jsonify({"error": f"无法打开：{exc}"}), 400
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Native file pickers
# ---------------------------------------------------------------------------
def _pick_with_tk(kind: str, initial: str = "") -> str:
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    root.update()
    try:
        if kind == "pdf":
            return filedialog.askopenfilename(
                parent=root, title="选择要翻译的论文 PDF",
                filetypes=[("PDF 文件", "*.pdf"), ("所有文件", "*.*")],
            ) or ""
        return filedialog.askdirectory(parent=root, title="选择输出文件夹") or ""
    finally:
        try:
            root.destroy()
        except Exception:
            pass


def _pick_with_powershell(kind: str) -> str:
    if kind == "pdf":
        script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$d=New-Object System.Windows.Forms.OpenFileDialog; "
            "$d.Title='选择要翻译的论文 PDF'; $d.Filter='PDF 文件 (*.pdf)|*.pdf|所有文件 (*.*)|*.*'; "
            "if($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK){[Console]::OutputEncoding=[Text.Encoding]::UTF8; Write-Output $d.FileName}"
        )
    else:
        script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$d=New-Object System.Windows.Forms.FolderBrowserDialog; "
            "$d.Description='选择输出文件夹'; "
            "if($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK){[Console]::OutputEncoding=[Text.Encoding]::UTF8; Write-Output $d.SelectedPath}"
        )
    try:
        out = subprocess.run(
            ["powershell.exe", "-NoProfile", "-STA", "-Command", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
        )
        return out.stdout.strip()
    except Exception:
        return ""


@app.post("/api/pick")
def api_pick():
    data = request.get_json(silent=True) or {}
    kind = "pdf" if data.get("kind") == "pdf" else "folder"
    path = ""
    err = ""
    try:
        path = _pick_with_tk(kind)
    except Exception as exc:
        err = str(exc)
        try:
            path = _pick_with_powershell(kind)
        except Exception as exc2:
            err += f"; {exc2}"
    return jsonify({"ok": True, "path": path, "fallback_used": bool(err)})


# ---------------------------------------------------------------------------
# Desktop launcher
# ---------------------------------------------------------------------------
def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _find_edge() -> str | None:
    candidates = [
        shutil.which("msedge"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe"),
    ]
    for c in candidates:
        if c and Path(c).exists():
            return str(c)
    return None


def _work_area() -> tuple[int, int]:
    """Available desktop size (excluding the taskbar) so the window footer stays visible."""
    try:
        import ctypes
        from ctypes import wintypes

        rect = wintypes.RECT()
        if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
            return rect.right - rect.left, rect.bottom - rect.top
    except Exception:
        pass
    return 1280, 900


def _launch_edge_app(url: str, width: int = 940, height: int = 1040) -> tuple[subprocess.Popen | None, Path | None]:
    edge = _find_edge()
    if not edge:
        return None, None
    work_w, work_h = _work_area()
    width = min(width, max(760, work_w - 40))
    height = min(height, max(760, work_h - 16))
    x = max(10, min(120, work_w - width - 10))
    y = max(10, min(32, work_h - height - 10))
    # 每次启动使用独立的 Edge 配置目录：若复用固定目录，电脑上还有同目录的
    # Edge 进程时，新启动的 msedge.exe 会把窗口交给旧进程后立刻退出，
    # edge.wait() 随即结束并关闭本地服务，页面就会报“127.0.0.1 拒绝连接”。
    profile = CONFIG_DIR / "edge-profiles" / f"run-{os.getpid()}-{int(time.time() * 1000)}"
    profile.mkdir(parents=True, exist_ok=True)
    args = [
        edge,
        f"--app={url}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-mode",
        "--disable-features=msEdgeSidebarV2",
        f"--user-data-dir={profile}",
        f"--window-size={width},{height}",
        f"--window-position={x},{y}",
        "--disable-background-networking",
    ]
    flags = 0x08000000 if os.name == "nt" else 0
    return subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=flags), profile


def serve(port: int, open_window: bool) -> None:
    url = f"http://127.0.0.1:{port}/"
    # 预热 WorkBuddy 桥接：失败也不阻塞界面，设置页会显示具体原因。
    try:
        wb_bridge.ensure_started()
    except Exception:
        pass
    if not open_window:
        print(f"Zotero 白话翻译工具箱: {url}", flush=True)
        app.run(host="127.0.0.1", port=port, debug=False, use_reloader=False, threaded=True)
        return

    from werkzeug.serving import make_server

    server = make_server("127.0.0.1", port, app, threaded=True)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    print(f"Zotero 白话翻译工具箱: {url}", flush=True)
    edge, edge_profile = _launch_edge_app(url)
    try:
        if edge is not None:
            edge.wait()
        else:
            webbrowser.open(url)
            while True:
                time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            wb_bridge.stop()
        except Exception:
            pass
        if edge_profile:
            # Edge 退出后配置目录才可删除；删不掉时交给系统清理，不影响下次启动。
            for _ in range(8):
                try:
                    shutil.rmtree(edge_profile)
                    break
                except FileNotFoundError:
                    break
                except Exception:
                    time.sleep(0.5)


def main() -> None:
    ap = argparse.ArgumentParser(description="Zotero 白话翻译工具箱")
    ap.add_argument("--serve", action="store_true", help="服务器模式（供调试/测试）")
    ap.add_argument("--port", type=int, default=0, help="监听端口（默认随机）")
    args = ap.parse_args()
    port = args.port or _free_port()
    serve(port, open_window=not args.serve)


if __name__ == "__main__":
    main()
