"""
招标字段抽取用的 LLM 调用：与 OpenClaw 项目习惯对齐，支持
- Minimax（~/.openclaw/.../auth-profiles.json 或 MINIMAX_API_KEY）
- OpenAI 兼容（OPENAI_API_KEY）
- openclaw CLI（子进程，较慢）

环境变量：EXTRACT_LLM_BACKEND=auto|minimax|openai|openclaw（默认 auto）
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

from data_hunter.config import (
    EXTRACT_LLM_BACKEND,
    EXTRACT_MINIMAX_MODEL,
    EXTRACT_MODEL,
    EXTRACT_OPENCLAW_TIMEOUT,
    HTTP_TIMEOUT,
    MINIMAX_API_KEY,
    MINIMAX_API_URL,
    OPENAI_API_KEY,
    OPENAI_BASE_URL,
    OPENCLAW_AGENT,
    OPENCLAW_AUTH_PROFILES,
)

logger = logging.getLogger(__name__)

_minimax_lock = asyncio.Lock()
_minimax_last_ts = 0.0


def read_minimax_key() -> str:
    if MINIMAX_API_KEY:
        return MINIMAX_API_KEY
    try:
        if not OPENCLAW_AUTH_PROFILES.is_file():
            return ""
        with open(OPENCLAW_AUTH_PROFILES, encoding="utf-8") as f:
            auth_data = json.load(f)
        profiles = auth_data.get("profiles") or {}
        for name in ("minimax-portal:default", "minimax:global", "minimax:cn"):
            if name in profiles:
                p = profiles[name]
                k = p.get("access") or p.get("key")
                if k:
                    return str(k).strip()
    except Exception as e:
        logger.debug("read minimax key: %s", e)
    return ""


def resolved_extract_backend() -> str:
    b = (EXTRACT_LLM_BACKEND or "auto").strip().lower()
    if b not in ("auto", "minimax", "openai", "openclaw"):
        b = "auto"
    if b == "minimax":
        return "minimax" if read_minimax_key() else ""
    if b == "openai":
        return "openai" if OPENAI_API_KEY else ""
    if b == "openclaw":
        return "openclaw" if shutil.which("openclaw") else ""
    # auto：优先 Minimax（与 auth 文件一体），其次 OpenAI，再次 CLI
    if read_minimax_key():
        return "minimax"
    if OPENAI_API_KEY:
        return "openai"
    if shutil.which("openclaw"):
        return "openclaw"
    return ""


def llm_extract_available() -> bool:
    return bool(resolved_extract_backend())


def strip_json_fence(text: str) -> str:
    t = text.strip()
    if "```json" in t:
        start = t.find("```json") + 7
        end = t.find("```", start)
        if end > start:
            return t[start:end].strip()
    if "```" in t:
        start = t.find("```") + 3
        end = t.rfind("```")
        if end > start:
            return t[start:end].strip()
    return t


def _text_from_minimax_payload(result: dict[str, Any]) -> str:
    if "content" in result and isinstance(result["content"], list):
        for item in result["content"]:
            if isinstance(item, dict) and item.get("type") == "text":
                return str(item.get("text") or "")
        if result["content"]:
            return str(result["content"][0].get("text", ""))
    if "choices" in result and result["choices"]:
        ch = result["choices"][0]
        if isinstance(ch, dict) and "message" in ch:
            return str(ch["message"].get("content") or "")
    if "message" in result:
        m = result["message"]
        if isinstance(m, dict):
            return str(m.get("content") or "")
    return ""


def extract_text_from_openclaw_file(raw: str) -> str:
    """解析 openclaw --json 写入文件的 JSON，取出模型文本（与 multi_agent_orchestrator 路径一致）。"""
    raw = raw.strip()
    if not raw:
        return ""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    if isinstance(data, dict) and "result" in data:
        result = data["result"]
        if isinstance(result, dict) and "payloads" in result:
            payloads = result["payloads"]
            if isinstance(payloads, list) and payloads:
                text = payloads[0].get("text")
                if isinstance(text, str):
                    return text
                if text is not None:
                    return json.dumps(text, ensure_ascii=False)
    if isinstance(data, dict):
        if "content" in data and isinstance(data["content"], list):
            for item in data["content"]:
                if isinstance(item, dict) and "text" in item:
                    return str(item["text"])
        if "choices" in data and data["choices"]:
            ch = data["choices"][0]
            if isinstance(ch, dict) and "message" in ch:
                return str(ch["message"].get("content") or "")
    return raw


async def _openai_json_string(system: str, user: str, temperature: float) -> str:
    from openai import AsyncOpenAI

    client = AsyncOpenAI(api_key=OPENAI_API_KEY, base_url=OPENAI_BASE_URL)
    resp = await client.chat.completions.create(
        model=EXTRACT_MODEL,
        temperature=temperature,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    )
    return (resp.choices[0].message.content or "").strip()


async def _minimax_json_string(system: str, user: str, temperature: float) -> str:
    key = read_minimax_key()
    if not key:
        raise RuntimeError("Minimax API key missing")

    messages: list[dict[str, str]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": user})

    global _minimax_last_ts
    async with _minimax_lock:
        gap = 2.0 - (time.time() - _minimax_last_ts)
        if gap > 0:
            await asyncio.sleep(gap)
        try:
            async with httpx.AsyncClient(timeout=max(HTTP_TIMEOUT, 60.0)) as client:
                r = await client.post(
                    MINIMAX_API_URL,
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {key}",
                        "x-api-key": key,
                    },
                    json={
                        "model": EXTRACT_MINIMAX_MODEL,
                        "messages": messages,
                        "max_tokens": 4096,
                        "temperature": temperature,
                    },
                )
        finally:
            _minimax_last_ts = time.time()

    if r.status_code != 200:
        logger.warning("Minimax HTTP %s: %s", r.status_code, r.text[:300])
        raise RuntimeError(f"Minimax HTTP {r.status_code}")

    result = r.json()
    text = _text_from_minimax_payload(result)
    return strip_json_fence(text) if text else ""


async def _openclaw_json_string(system: str, user: str) -> str:
    exe = shutil.which("openclaw")
    if not exe:
        raise RuntimeError("openclaw CLI not found")
    full_prompt = f"System: {system}\n\nUser: {user}" if system else user
    fd, path = tempfile.mkstemp(suffix=".json", text=True)
    os.close(fd)
    try:
        with open(path, "w", encoding="utf-8") as out_f:
            proc = await asyncio.create_subprocess_exec(
                exe,
                "agent",
                "--agent",
                OPENCLAW_AGENT,
                "--message",
                full_prompt,
                "--json",
                stdout=out_f,
                stderr=asyncio.subprocess.PIPE,
            )
        await asyncio.wait_for(proc.wait(), timeout=EXTRACT_OPENCLAW_TIMEOUT)
        if proc.returncode != 0:
            err = (await proc.stderr.read()).decode("utf-8", errors="replace")[:800]
            raise RuntimeError(f"openclaw exit {proc.returncode}: {err}")
        with open(path, encoding="utf-8") as f:
            raw = f.read()
        inner = extract_text_from_openclaw_file(raw)
        return strip_json_fence(inner) if inner else ""
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


async def extract_llm_json_string(system: str, user: str, *, temperature: float = 0.2) -> str:
    backend = resolved_extract_backend()
    if not backend:
        raise RuntimeError("no LLM backend configured")
    if backend == "openai":
        return await _openai_json_string(system, user, temperature)
    if backend == "minimax":
        return await _minimax_json_string(system, user, temperature)
    if backend == "openclaw":
        return await _openclaw_json_string(system, user)
    raise RuntimeError(f"unknown backend {backend}")
