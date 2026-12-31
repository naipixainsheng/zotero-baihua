# -*- coding: utf-8 -*-
"""Generate a plain-Chinese reading spec (right-column notes + optional
plain-language digest pages) from a translated PDF using the model selected by
the user, then hand the spec to the existing pipeline's build/verify scripts.

Runs inside the pipeline Python environment (PyMuPDF available).  The API key
is read from the ZB_API_KEY environment variable and is never written to disk.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import fitz


def _log(msg: str) -> None:
    print(msg, flush=True)


def _parse_pages(text: str, total: int) -> list[int]:
    text = (text or "").replace("–", "-").replace("—", "-").strip()
    if not text:
        return list(range(1, total + 1))
    out: set[int] = set()
    for part in re.split(r"[,，\s]+", text):
        if not part:
            continue
        m = re.match(r"^(\d+)(?:-(\d+))?$", part)
        if not m:
            raise ValueError(f"无法识别页码范围“{part}”（示例：1-3,5）")
        a = int(m.group(1))
        b = int(m.group(2) or a)
        if a < 1 or b > total or b < a:
            raise ValueError(f"页码范围 {part} 超出 PDF 的 1-{total} 页")
        out.update(range(a, b + 1))
    return sorted(out)


def _chat(base_url: str, api_key: str, model: str, messages: list[dict[str, str]],
          max_tokens: int = 2600, temperature: float = 0.35) -> str:
    url = base_url.rstrip("/")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions"
    body = json.dumps({
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
    }).encode("utf-8")
    last = ""
    # Capacity limits (HTTP 429) are common on shared gateways.  Give them a
    # few longer waits instead of dropping the digest page on the first burst.
    max_attempts = 6
    for attempt in range(max_attempts):
        wait_s = 2 * (attempt + 1)
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + api_key,
        })
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            msg = (data.get("choices") or [{}])[0].get("message") or {}
            content = msg.get("content") or msg.get("reasoning_content") or ""
            if isinstance(content, list):
                content = "".join(str(x.get("text", "")) for x in content if isinstance(x, dict))
            if content.strip():
                return str(content)
            last = "模型返回了空内容"
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            last = f"HTTP {exc.code} {detail}"
            if exc.code in (400, 401, 403, 404):
                break
            if exc.code == 429:
                retry_after = ""
                try:
                    retry_after = str(exc.headers.get("Retry-After") or "").strip()
                except Exception:
                    pass
                wait_s = 10 * (attempt + 1)
                if retry_after.isdigit():
                    wait_s = max(wait_s, min(30, int(retry_after) + 2))
        except Exception as exc:
            last = str(exc)
        if attempt < max_attempts - 1:
            time.sleep(wait_s)
    raise RuntimeError(f"调用模型失败：{last}")


def _json_from_text(text: str) -> Any:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
    text = re.sub(r"\s*```$", "", text)
    dec = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            obj, _ = dec.raw_decode(text[i:])
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue
    raise ValueError("模型没有返回可解析的 JSON")


def _anchor_ok(page: fitz.Page, q: str, lines: list[str]) -> bool:
    q = q.strip()
    if not (6 <= len(q) <= 20) or "\n" in q or "\r" in q or '"' in q:
        return False
    if not any(q in ln for ln in lines):
        return False
    try:
        rects = page.search_for(q)
    except Exception:
        return False
    if len(rects) != 1:
        return False
    r = rects[0]
    # A q copied from one visual line must not cover several tall rows.
    return r.height <= 46 and r.width > 2


def _clean_marks(parsed: dict[str, Any], page: fitz.Page, lines: list[str]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    raw = parsed.get("marks")
    if not isinstance(raw, list):
        return out
    for m in raw:
        if not isinstance(m, dict):
            continue
        q = str(m.get("q") or "").strip()
        n = str(m.get("n") or "").strip()
        if not q or not n or q in seen or not _anchor_ok(page, q, lines):
            continue
        k = str(m.get("k") or "key").strip()
        if k not in ("key", "term", "warn"):
            k = "key"
        seen.add(q)
        out.append({"k": k, "q": q, "n": n[:420]})
        if len(out) >= 8:
            break
    return out


def _clean_col(parsed: dict[str, Any]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    raw = parsed.get("col")
    if not isinstance(raw, list):
        return out
    for it in raw:
        if not isinstance(it, dict):
            continue
        t = str(it.get("t") or "").strip()
        d = str(it.get("d") or "").strip()
        if not t or not d:
            continue
        k = str(it.get("k") or "key").strip()
        if k not in ("key", "term", "warn"):
            k = "key"
        out.append({"k": k, "t": t[:40], "d": d[:700]})
        if len(out) >= 5:
            break
    return out


def _clean_digest(obj: dict[str, Any], after: int) -> dict[str, Any] | None:
    title = str(obj.get("title") or "").strip()
    sub = str(obj.get("sub") or "").strip()
    raw_blocks = obj.get("blocks")
    if not title or not isinstance(raw_blocks, list):
        return None
    blocks: list[dict[str, str]] = []
    for b in raw_blocks:
        if not isinstance(b, dict):
            continue
        p = str(b.get("p") or "").strip()
        if not p:
            continue
        h = str(b.get("h") or "").strip()
        cls = str(b.get("cls") or "").strip()
        if cls not in ("lead", "crit", "box", "rel", "f", "warn"):
            cls = "box"
        item = {"cls": cls, "p": p[:5000]}
        if h:
            item["h"] = h[:80]
        blocks.append(item)
        if len(blocks) >= 6:
            break
    if not blocks:
        return None
    return {"after": after, "title": title[:80], "sub": sub[:120], "blocks": blocks}


NOTE_SYSTEM = (
    "你是严谨又爱说人话的论文精读编辑。你只输出 JSON，不输出 Markdown 或解释。"
    "批注面向第一次读这篇论文的中国学生：先讲这句在说什么，再讲它为什么重要、坑在哪里。"
)


def _note_messages(page_no: int, lines: list[str]) -> list[dict[str, str]]:
    numbered = "\n".join(f"[L{i:02d}] {ln.strip()}" for i, ln in enumerate(lines, 1) if ln.strip())
    user = (
        f"下面是论文中文译文第 {page_no} 页的正文（每行前是行号，不要引用行号）。\n"
        f"请输出一个 JSON 对象：\n"
        '{"marks":[{"k":"key|term|warn","q":"从某一行逐字复制的片段","n":"1-3句大白话批注"}],'
        '"col":[{"k":"key|term|warn","t":"短标题","d":"大白话说明"}]}\n'
        "硬要求：\n"
        "1) marks 写 6-8 条。q 必须逐字复制自下面某一行（不要改标点、不要加省略号），长度 6-20 个字符，"
        "只能落在一行内；n 用大白话解释这句话在讲什么、为什么关键、有什么容易误解的地方，不要复述原文。\n"
        "2) col 写 3-5 条这一页的阅读卡片：t 是短标题，d 用 2-4 句白话总结这一页的一个要点/背景/易错点。\n"
        "3) 如果页面是参考文献、纯公式或纯图，marks 可以少写，但 col 仍要写这一页对读者有什么用。\n"
        "4) 不要编造原文没有的数字、结论；不确定就明说“从这一页看不出来”。\n"
        "5) 只输出 JSON。\n\n页面正文：\n" + numbered
    )
    return [{"role": "system", "content": NOTE_SYSTEM}, {"role": "user", "content": user}]


def _digest_messages(page_no: int, lines: list[str], paper_hint: str) -> list[dict[str, str]]:
    text = "\n".join(ln.strip() for ln in lines if ln.strip())
    user = (
        f"你在为论文中文白话精读本写一页「大白话详解页」。论文线索：{paper_hint or '（未提供标题）'}\n"
        f"请只根据下面第 {page_no} 页的中文译文，写一张读者看完就能记住的详解页。\n"
        "只输出 JSON："
        '{"title":"这页详解的标题","sub":"一句副标题","blocks":[{"cls":"lead|crit|box","h":"小标题","p":"白话正文"}]}\n'
        "要求：\n"
        "1) blocks 写 2-4 块：第一块 cls=lead，用 2-4 句大白话说清这页最核心的一件事；"
        "其余块可以是关键理由/易错点/和前后文的联系。\n"
        "2) p 是纯白话，可以带少量 <b> 强调，不要用 Markdown；不要编造原文没有的数字或结论。\n"
        "3) 如果这页信息很少（如参考文献），就老实告诉读者这页可以略读以及为什么。\n"
        "4) 只输出 JSON。\n\n页面正文：\n" + text
    )
    return [{"role": "system", "content": NOTE_SYSTEM}, {"role": "user", "content": user}]


def _digest_pages(selected: list[int]) -> set[int]:
    if len(selected) <= 1:
        return set(selected)
    idxs = {0, len(selected) - 1, len(selected) // 3, (2 * len(selected)) // 3}
    return {selected[i] for i in idxs}


def main() -> int:
    ap = argparse.ArgumentParser(description="为中文译文生成白话批注规格")
    ap.add_argument("--mono", required=True, help="中文译文 PDF")
    ap.add_argument("--pages", default="", help="只处理这些页，如 1-3,5；空=全部")
    ap.add_argument("--out-spec", required=True)
    ap.add_argument("--out-pdf", required=True)
    ap.add_argument("--model", required=True, help="接口模型 id")
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--mode", choices=("fast", "deep"), default="fast")
    ap.add_argument("--max-pages", type=int, default=0, help="0=不限制；用于试跑")
    a = ap.parse_args()

    api_key = os.environ.get("ZB_API_KEY", "")
    if not api_key:
        _log("没有拿到所选通道的密钥，无法调用模型写批注。")
        return 2
    try:
        doc = fitz.open(a.mono)
    except Exception as exc:
        _log(f"打不开中文译文：{exc}")
        return 2
    selected = _parse_pages(a.pages, doc.page_count)
    if a.max_pages and len(selected) > a.max_pages:
        _log(f"只处理前 {a.max_pages} 页（共选 {len(selected)} 页）。")
        selected = selected[:a.max_pages]

    # A short hint from the first page helps the digest writer stay on-topic.
    paper_hint = ""
    try:
        first_lines = [x.strip() for x in doc[selected[0] - 1].get_text("text").splitlines() if x.strip()]
        paper_hint = " / ".join(first_lines[:4])[:200]
    except Exception:
        pass

    spec: dict[str, Any] = {
        "src": str(Path(a.mono).resolve()),
        "out": str(Path(a.out_pdf).resolve()),
        "col_w": 200,
        "only_pages": selected,
        "pages": [],
        "digests": [],
    }
    want_digest = _digest_pages(selected) if a.mode == "deep" else set()
    ok_pages = 0
    failed_pages: list[int] = []
    for idx, pno in enumerate(selected, 1):
        page = doc[pno - 1]
        raw_lines = page.get_text("text").splitlines()
        lines = [x.strip() for x in raw_lines if x.strip()]
        entry: dict[str, Any] = {"src": pno, "legend": bool(selected.index(pno) == 0), "marks": [], "col": []}
        if len("".join(lines)) < 20:
            entry["col"] = [{"k": "term", "t": "这一页怎么读", "d": "这一页几乎没有可提取的文字（可能是整页图或扫描页），批注无法锚定；请直接看原图。"}]
            spec["pages"].append(entry)
            _log(f"批注 {idx}/{len(selected)}｜第{pno}页：文字太少，跳过锚注。")
            continue
        parsed: dict[str, Any] = {}
        try:
            txt = _chat(a.base_url, api_key, a.model, _note_messages(pno, lines))
            parsed = _json_from_text(txt)
        except Exception as exc:
            failed_pages.append(pno)
            _log(f"批注 {idx}/{len(selected)}｜第{pno}页：生成失败（{exc}）。")
        marks = _clean_marks(parsed, page, lines) if parsed else []
        col = _clean_col(parsed) if parsed else []
        entry["marks"] = marks
        entry["col"] = col
        if marks or col:
            ok_pages += 1
        else:
            failed_pages.append(pno)
        spec["pages"].append(entry)
        _log(f"批注 {idx}/{len(selected)}｜第{pno}页：{len(marks)} 条原文锚注、{len(col)} 条右栏卡片。")

        if pno in want_digest:
            digest = None
            try:
                txt = _chat(a.base_url, api_key, a.model, _digest_messages(pno, lines, paper_hint),
                            max_tokens=1800)
                digest = _clean_digest(_json_from_text(txt), pno)
            except Exception as exc:
                _log(f"详解页｜第{pno}页后：生成失败（{exc}）。")
            if digest:
                spec["digests"].append(digest)
                _log(f"详解页｜第{pno}页后：{len(digest['blocks'])} 块白话详解。")
            else:
                _log(f"详解页｜第{pno}页后：没有得到有效内容，已跳过。")

    if ok_pages == 0:
        _log("所有已选页都没能生成批注（模型/网关可能不可用）；不生成空壳 PDF，保留普通译文。")
        return 2
    if failed_pages:
        _log("以下页没有生成批注：" + ", ".join(map(str, sorted(set(failed_pages)))))
    out_spec = Path(a.out_spec)
    out_spec.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_spec.with_suffix(".tmp")
    tmp.write_text(json.dumps(spec, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, out_spec)
    _log(f"批注规格已写入：{out_spec.name}（成功页 {ok_pages}/{len(selected)}，详解页 {len(spec['digests'])} 张）")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ValueError as exc:
        _log(str(exc))
        sys.exit(2)
