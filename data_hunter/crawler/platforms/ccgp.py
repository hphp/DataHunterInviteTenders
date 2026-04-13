"""中国政府采购网 www.ccgp.gov.cn 列表页解析（ul.ulst / ul.c_list_bid）。"""

from __future__ import annotations

from urllib.parse import urljoin

from bs4 import BeautifulSoup

from data_hunter.crawler.items import CrawlItem
from data_hunter.crawler.platforms.dates import extract_ccgp_datetime


def parse_ccgp_list(html: str, list_url: str) -> list[CrawlItem]:
    soup = BeautifulSoup(html, "lxml")
    seen: set[str] = set()
    out: list[CrawlItem] = []
    for sel in ("ul.ulst > li", "ul.c_list_bid > li"):
        for li in soup.select(sel):
            a = li.find("a", href=True)
            if not a:
                continue
            href = a.get("href", "").strip()
            if not href or href.startswith(("javascript:", "#")):
                continue
            full = urljoin(list_url, href)
            if full in seen:
                continue
            seen.add(full)
            title = (a.get("title") or "").strip() or a.get_text(strip=True)
            if not title or len(title) < 4:
                continue
            text = li.get_text(" ", strip=True)
            pub = extract_ccgp_datetime(text)
            out.append(
                CrawlItem(
                    title=title[:500],
                    url=full,
                    published_at=pub,
                    raw_snippet=text[:800],
                )
            )
    return out
