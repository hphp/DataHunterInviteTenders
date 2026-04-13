"""抓取招标详情页正文，供结构化抽取使用。"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from data_hunter.config import HTTP_TIMEOUT, USER_AGENT

if TYPE_CHECKING:
    from data_hunter.database import TenderRecord

logger = logging.getLogger(__name__)

MAX_CHARS = 16000


def _kv_lines_from_html_tables(soup: BeautifulSoup) -> str:
    """从政采等页面表格行抽取「公告概要」类键值对，便于后续规则识别预算/地点等。"""
    lines: list[str] = []
    keys_hint = (
        "预算",
        "金额",
        "限价",
        "投资",
        "概算",
        "行政区域",
        "采购人",
        "开标",
        "获取招标",
        "项目编号",
        "采购方式",
        "最高限价",
        "品目",
        "公告时间",
        "合同履行",
    )
    for tr in soup.find_all("tr"):
        cells = tr.find_all(["td", "th"])
        if len(cells) < 2:
            continue
        k = cells[0].get_text(" ", strip=True)
        v = cells[1].get_text(" ", strip=True)
        if not k or not v or len(k) > 80:
            continue
        if any(h in k for h in keys_hint):
            lines.append(f"{k}：{v}")
    return "\n".join(lines[:35])


def html_to_plaintext(html: str) -> str:
    soup = BeautifulSoup(html, "lxml")
    prefix = _kv_lines_from_html_tables(soup)
    for tag in soup(["script", "style", "noscript", "iframe", "svg"]):
        tag.decompose()
    main = (
        soup.select_one("div.vF_detail_content_container")
        or soup.select_one("div.vF_detail_main")
        or soup.select_one("div.content")
        or soup.select_one("article")
        or soup.select_one("#content")
        or soup.body
    )
    if main is None:
        main = soup
    text = main.get_text("\n", strip=True)
    text = re.sub(r"\n{3,}", "\n\n", text)
    if prefix:
        text = prefix + "\n\n" + text
    return text[:MAX_CHARS]


async def ensure_tender_detail(t: "TenderRecord") -> None:
    """若库中无详情正文则抓取详情页写入 tender.detail_text。"""
    if t.detail_text or not t.url:
        return
    dt = await fetch_detail_text(t.url)
    if dt:
        t.detail_text = dt


async def fetch_detail_text(url: str) -> str | None:
    if not url or not urlparse(url).scheme.startswith("http"):
        return None
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
    }
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=headers, follow_redirects=True) as client:
            r = await client.get(url)
            r.raise_for_status()
            if "text/html" not in (r.headers.get("content-type") or ""):
                return None
            return html_to_plaintext(r.text) or None
    except Exception as e:
        logger.debug("detail fetch %s: %s", url[:80], e)
        return None
