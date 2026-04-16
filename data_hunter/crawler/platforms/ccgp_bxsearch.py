"""中国政府采购网 search.ccgp.gov.cn/bxsearch 关键词检索（易触发限速/5xx，需重试与保守间隔）。"""

from __future__ import annotations

import re
from datetime import date, timedelta
from urllib.parse import urlencode, urljoin, urlparse

from bs4 import BeautifulSoup

from data_hunter.crawler.items import CrawlItem


def is_ccgp_rate_limited_html(html: str) -> bool:
    return bool(
        html
        and (
            "频繁访问" in html
            or "您的访问过于频繁" in html
            or ("事件ID" in html and "中国政府采购网" in html and "返回网站首页" in html)
        )
    )


def build_bxsearch_url(
    kw: str,
    page_index: int,
    *,
    searchtype: int = 2,
    time_type: int = 2,
    days_back: int = 7,
) -> str:
    """与官网 bxsearch 对齐：searchtype=2（搜全文）；timeType 与 keyword_search.yaml 一致（如 4=自定义区间）；
    start_time/end_time 为 YYYY:MM:DD，由 days_back 从今天向前推算。"""
    end = date.today()
    start = end - timedelta(days=max(1, days_back))

    def fmt(d: date) -> str:
        return f"{d.year}:{d.month:02d}:{d.day:02d}"

    params = {
        "searchtype": str(searchtype),
        "page_index": str(page_index),
        "bidSort": "0",
        "buyerName": "",
        "projectId": "",
        "pinMu": "0",
        "bidType": "0",
        "dbselect": "bidx",
        "kw": kw,
        "start_time": fmt(start),
        "end_time": fmt(end),
        "timeType": str(time_type),
        "displayZone": "",
        "zoneId": "",
        "pppStatus": "0",
        "agentName": "",
    }
    return "https://search.ccgp.gov.cn/bxsearch?" + urlencode(params)


def parse_ccgp_bxsearch_results(html: str, page_url: str) -> list[CrawlItem]:
    if not html or is_ccgp_rate_limited_html(html):
        return []
    soup = BeautifulSoup(html, "lxml")
    seen: set[str] = set()
    out: list[CrawlItem] = []

    for a in soup.select("a[href]"):
        href = (a.get("href") or "").strip()
        if not href or ".htm" not in href:
            continue
        if "ccgp.gov.cn" not in href and not href.startswith("/"):
            continue
        full = urljoin(page_url, href)
        if "ccgp.gov.cn" not in full or full in seen:
            continue
        seen.add(full)
        title = (a.get("title") or "").strip() or a.get_text(" ", strip=True)
        title = re.sub(r"\s+", " ", title)
        if len(title) < 6:
            continue
        snippet = ""
        parent = a.find_parent("li") or a.find_parent("div")
        if parent:
            snippet = parent.get_text(" ", strip=True)[:600]
        out.append(
            CrawlItem(
                title=title[:500],
                url=full,
                published_at=None,
                raw_snippet=snippet,
            )
        )
    return out[:80]
