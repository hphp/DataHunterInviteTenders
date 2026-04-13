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


def html_to_plaintext(html: str) -> str:
    soup = BeautifulSoup(html, "lxml")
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
