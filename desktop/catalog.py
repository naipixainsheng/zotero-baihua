# -*- coding: utf-8 -*-
"""Build the translation model catalogue from the live DSH profile.

The list mirrors the model selector used by DSH (dsh-model-groups): DS-Flash,
DS官方 and DS-pro, plus the remaining enabled models in 其他.  Vision-only
models are intentionally omitted from this tool.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import yaml

DS_CHANNELS = [
    ("workbuddy-global", "WB-global", "WorkBuddy 国际版"),
    ("workbuddy", "WB", "WorkBuddy 国内版"),
    ("nbu", "NBU", "NBU 校内网关"),
    ("amd-tokenfactory", "AMD", "AMD Token Factory"),
]
DS_CHANNEL_LABEL = {pid: label for pid, label, _ in DS_CHANNELS}
DS_CHANNEL_NAME = {pid: name for pid, _, name in DS_CHANNELS}
DS_CHANNEL_ORDER = {pid: i for i, (pid, _, _) in enumerate(DS_CHANNELS)}
SECTIONS = [
    ("dsflash", "DS-Flash"),
    ("official", "DS官方"),
    ("dspro", "DS-pro"),
    ("others", "其他"),
]
OFFICIAL_MODELS = [
    {
        "id": "deepseek-flash",
        "name": "DeepSeek-V4.1-Flash",
        "api_model": "deepseek-flash",
        "efforts": ["low", "high", "max"],
        "default_effort": "high",
        "context": 1048576,
        "description": "DeepSeek 官方 API · 多模态 · 低成本",
    },
    {
        "id": "deepseek-v4-pro",
        "name": "DeepSeek-V4-Pro",
        "api_model": "deepseek-v4-pro",
        "efforts": ["low", "high", "max"],
        "default_effort": "high",
        "context": 1048576,
        "description": "DeepSeek 官方 API · 更强的推理版",
    },
]
FALLBACK_WB = {
    "workbuddy": [
        ("deepseek-v4.1-flash", "DeepSeek-V4.1-Flash", ["low", "high", "max"], "high"),
        ("deepseek-v4-pro", "DeepSeek-V4-Pro", ["high", "xhigh"], "high"),
    ],
    "workbuddy-global": [
        ("max-model", "Max", ["low", "medium", "high", "xhigh", "max"], "high"),
        ("hy4std", "Hy4", ["high"], "high"),
        ("hy4.1-flash", "Hy4.1 flash", ["high"], "high"),
        ("deepseek-v4.1-flash", "DeepSeek-V4.1-Flash", ["low", "high", "max"], "high"),
        ("gpt-6.3-astra", "GPT-6.3-Astra", ["low", "medium", "high", "xhigh"], "high"),
        ("gpt-6.2-astra", "GPT-6.2-Astra", ["low", "medium", "high", "xhigh", "max"], "high"),
        ("gpt-6-astra", "GPT-6-Astra", ["low", "medium", "high", "xhigh", "max"], "high"),
        ("gpt-6.2-sol", "GPT-6.2-Sol", ["low", "medium", "high", "xhigh", "max"], "high"),
        ("gpt-6.1-sol", "GPT-6.1-Sol", ["low", "medium", "high", "xhigh", "max"], "high"),
        ("gpt-6-sol", "GPT-6-Sol", ["low", "medium", "high", "xhigh", "max"], "high"),
        ("gpt-6.1-terra", "GPT-6.1-Terra", ["low", "medium", "high", "xhigh", "max"], "high"),
        ("gpt-6-luna", "GPT-6-Luna", ["low", "medium", "high", "xhigh", "max"], "high"),
        ("gemini-4-carbon", "Gemini 4 Carbon", ["low", "medium", "high"], "medium"),
        ("gemini-4-neon", "Gemini 4 Neon", ["low", "medium", "high", "xhigh"], "high"),
        ("gemini-helium", "Gemini Helium", ["low", "medium", "high", "xhigh"], "high"),
        ("gemini-4-hydrogen", "Gemini-4-Hydrogen", ["low", "medium", "high", "xhigh"], "high"),
        ("gemini-4-argon", "Gemini-4-Argon", ["low", "medium", "high"], "medium"),
        ("kimi-k3.2-flash", "Kimi-K3.2-Flash", ["low", "medium", "high", "xhigh", "max"], "high"),
        ("minimax-m4", "MiniMax-M4", ["low", "medium", "high", "xhigh", "max"], "high"),
        ("grok-4.7", "Grok-4.7", ["low", "medium", "high", "xhigh"], "high"),
    ],
}
FALLBACK_AMD = [
    ("DeepSeek-V4.1-Flash", "DeepSeek V4.1 Flash (AMD)", ["max"]),
    ("DeepSeek-V4-Flash", "DeepSeek V4 Flash (AMD)", ["max"]),
]


def dsh_profile_path() -> Path:
    return Path(os.environ.get("DSH_PROFILE_PATCH", "")) if os.environ.get("DSH_PROFILE_PATCH") else (
        Path.home() / ".dsh" / "profiles" / "web" / "cordis.patch.yml"
    )


def load_patch(path: Path | None = None) -> list[Any]:
    path = path or dsh_profile_path()
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _section_of(provider_id: str, model_id: str, model_name: str) -> str:
    if provider_id in ("deepseek-official", "deepseek-account"):
        return "official"
    if provider_id in DS_CHANNEL_LABEL:
        text = f"{model_id} {model_name}"
        if re.search(r"deepseek", text, re.I):
            if re.search(r"pro", text, re.I):
                return "dspro"
            if re.search(r"flash", text, re.I):
                return "dsflash"
    return "others"


def _version(model_id: str, model_name: str) -> str:
    m = re.search(r"v?(\d+(?:\.\d+)?)", f"{model_id} {model_name}", re.I)
    return f"V{m.group(1)}" if m else ""


def _rank(model_id: str, model_name: str) -> int:
    return 0 if re.search(r"4\.1", f"{model_id} {model_name}") else 1


def _ds_label(provider_id: str, model: dict, peers: list[dict]) -> str:
    base = DS_CHANNEL_LABEL.get(provider_id, provider_id)
    if not peers or len(peers) <= 1:
        return base
    primary = min(peers, key=lambda m: _rank(m["model_id"], m.get("name", "")))
    if model.get("model_id") == primary.get("model_id"):
        return base
    version = _version(model.get("model_id", ""), model.get("name", ""))
    if not version:
        return f"{base} · {model.get('model_id')}"
    same = [
        p for p in peers
        if p is not primary and p is not model
        and _version(p.get("model_id", ""), p.get("name", "")) == version
    ]
    return f"{base} · {version} · {model.get('model_id')}" if same else f"{base} · {version}"


def _wb_models_from_patch(patch: list[Any]) -> dict[str, list[dict]]:
    result: dict[str, list[dict]] = {}
    for item in patch:
        if not isinstance(item, dict) or item.get("id") != "dsh-connect-workbuddy":
            continue
        regions = ((item.get("config") or {}).get("regions") or {})
        for region, provider_id in (("cn", "workbuddy"), ("global", "workbuddy-global")):
            reg = regions.get(region) or {}
            if not reg.get("enabled"):
                result[provider_id] = []
                continue
            catalog = {m.get("id"): m for m in (reg.get("lastCatalog") or []) if isinstance(m, dict)}
            ids = reg.get("enabledModelIds") or list(catalog)
            out = []
            for mid in ids:
                m = catalog.get(mid) or {}
                reasoning = m.get("reasoning") or {}
                out.append({
                    "id": str(mid),
                    "name": str(m.get("name") or mid),
                    "context": m.get("contextWindow"),
                    "efforts": list(reasoning.get("supportedEfforts") or []),
                    "default_effort": reasoning.get("defaultEffort") or "high",
                    "can_disable_thinking": reasoning.get("canDisableThinking"),
                    "description": str(m.get("descriptionZh") or m.get("descriptionEn") or ""),
                })
            result[provider_id] = out
    return result


def _amd_models_from_patch(patch: list[Any]) -> list[dict]:
    for item in patch:
        if not isinstance(item, dict) or item.get("id") not in (
            "llm-pi-ai-amd-tokenfactory", "amd-tokenfactory",
        ):
            continue
        cfg = item.get("config") or {}
        models = cfg.get("models")
        if not isinstance(models, list):
            continue
        out = []
        for m in models:
            if not isinstance(m, dict):
                continue
            efforts = []
            if isinstance(m.get("reasoningEfforts"), dict):
                efforts = list(m["reasoningEfforts"].keys())
            out.append({
                "id": str(m.get("id")),
                "name": str(m.get("name") or m.get("id")),
                "efforts": efforts or ["max"],
                "default_effort": "max",
                "context": m.get("contextWindow"),
                "description": "AMD Token Factory · OpenAI 兼容接口",
            })
        if out:
            return out
    return []


def build_catalog(provider_ready: dict[str, bool] | None = None) -> list[dict]:
    """Return section -> groups -> models, in the same order as DSH's selector."""
    ready = provider_ready or {}
    patch = load_patch()
    wb = _wb_models_from_patch(patch)
    if not wb.get("workbuddy-global"):
        wb["workbuddy-global"] = [
            {"id": i, "name": n, "efforts": e, "default_effort": d, "context": None, "description": ""}
            for i, n, e, d in FALLBACK_WB["workbuddy-global"]
        ]
    if not wb.get("workbuddy"):
        wb["workbuddy"] = [
            {"id": i, "name": n, "efforts": e, "default_effort": d, "context": None, "description": ""}
            for i, n, e, d in FALLBACK_WB["workbuddy"]
        ]
    amd = _amd_models_from_patch(patch)
    if not amd:
        amd = [
            {"id": i, "name": n, "efforts": e, "default_effort": "max", "context": None, "description": ""}
            for i, n, e in FALLBACK_AMD
        ]

    raw_groups: list[dict] = []
    for pid in ("workbuddy-global", "workbuddy", "nbu", "amd-tokenfactory"):
        if pid == "amd-tokenfactory":
            source = amd
        elif pid == "nbu":
            # NBU is served by a local OpenAI-compatible relay with the same
            # DeepSeek model ids as WorkBuddy CN.  Keep the two models visible
            # even while the relay is stopped, just like DSH does.
            source = [
                {"id": "deepseek-v4.1-flash", "name": "DeepSeek-V4.1-Flash",
                 "efforts": ["low", "high", "max"], "default_effort": "high", "context": None,
                 "description": "NBU 校内网关（本地 18790）"},
                {"id": "deepseek-v4-pro", "name": "DeepSeek-V4-Pro",
                 "efforts": ["high", "xhigh"], "default_effort": "high", "context": None,
                 "description": "NBU 校内网关（本地 18790）"},
            ]
        else:
            source = wb.get(pid, [])

        group_models = []
        for m in source:
            model_id = m["id"]
            model = {
                "id": model_id,
                "model_id": model_id,
                "api_model": model_id,
                "name": m.get("name") or model_id,
                "provider": pid,
                "provider_name": DS_CHANNEL_NAME.get(pid, pid),
                "efforts": m.get("efforts") or [],
                "default_effort": m.get("default_effort") or "high",
                "context": m.get("context"),
                "description": m.get("description") or "",
                "ready": bool(ready.get(pid)),
            }
            model["section"] = _section_of(pid, model_id, model["name"])
            group_models.append(model)
        raw_groups.append({
            "id": pid,
            "name": DS_CHANNEL_NAME.get(pid, pid),
            "label": DS_CHANNEL_LABEL.get(pid, pid),
            "models": group_models,
            "ready": bool(ready.get(pid)),
        })

    # Official API models.  DeepSeek's API names differ from the display name
    # for the flash model: the endpoint accepts `deepseek-flash`.
    official_models = []
    for base in OFFICIAL_MODELS:
        official_models.append({
            **base,
            "model_id": base["id"],
            "provider": "deepseek-official",
            "provider_name": "DeepSeek 官方",
            "section": "official",
            "ready": bool(ready.get("deepseek-official")),
        })
    raw_groups.append({
        "id": "deepseek-official",
        "name": "DeepSeek 官方",
        "label": "DS官方",
        "models": official_models,
        "ready": bool(ready.get("deepseek-official")),
    })

    # Compute displayed labels per group (DS-Flash / DS-pro only).
    buckets: dict[str, list[dict]] = {key: [] for key, _ in SECTIONS}
    for g in raw_groups:
        for m in g["models"]:
            section = m["section"]
            if section in ("dsflash", "dspro"):
                peers = [x for x in g["models"] if x["section"] == section]
                m["label"] = _ds_label(g["id"], m, peers)
            else:
                m["label"] = m.get("name") or m["id"]
            buckets[section].append(m)

    groups_by_section: dict[str, dict[str, dict]] = {key: {} for key, _ in SECTIONS}
    for section, _ in SECTIONS:
        for g in raw_groups:
            models = [m for m in g["models"] if m["section"] == section]
            if not models:
                continue
            if section in ("dsflash", "dspro"):
                models.sort(key=lambda m: (_rank(m["model_id"], m.get("name", "")), m["model_id"]))
            groups_by_section[section][g["id"]] = {
                **g,
                "models": models,
            }

    sections = []
    for section, title in SECTIONS:
        groups = list(groups_by_section[section].values())
        if section in ("dsflash", "dspro"):
            groups.sort(key=lambda g: DS_CHANNEL_ORDER.get(g["id"], 99))
        if not groups:
            continue
        sections.append({"key": section, "title": title, "groups": groups})
    return sections


def flatten(sections: list[dict]) -> list[dict]:
    out = []
    for section in sections:
        for g in section["groups"]:
            out.extend(g["models"])
    return out


def find_model(sections: list[dict], provider: str, model_id: str) -> dict | None:
    for m in flatten(sections):
        if m.get("provider") == provider and m.get("model_id") == model_id:
            return m
    return None
