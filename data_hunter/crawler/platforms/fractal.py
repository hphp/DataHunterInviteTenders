"""分形 CMS 常见医院「通知-招标」列表（如华西医院 public/notice/tender.html）。"""

from __future__ import annotations

from urllib.parse import urljoin

from bs4 import BeautifulSoup

from data_hunter.crawler.items import CrawlItem
from data_hunter.crawler.platforms.dates import parse_datetime_flexible


def parse_fractal_tender_list(html: str, list_url: str, site_base: str) -> list[CrawlItem]:
    soup = BeautifulSoup(html, "lxml")
    out: list[CrawlItem] = []
    for item in soup.select("div.list div.item"):
        a = item.select_one('a.clear[href]')
        if not a:
            continue
        href = a.get("href", "").strip()
        if not href:
            continue
        full = urljoin(site_base, href)
        t_el = item.select_one("span.s1")
        d_el = item.select_one("span.s2")
        title = (t_el.get_text(strip=True) if t_el else "") or a.get_text(" ", strip=True)
        if not title:
            continue
        date_s = d_el.get_text(strip=True) if d_el else ""
        pub = parse_datetime_flexible(date_s.replace(".", "-") if date_s.count(".") == 2 else date_s)
        snippet = item.get_text(" ", strip=True)[:800]
        out.append(CrawlItem(title=title[:500], url=full, published_at=pub, raw_snippet=snippet))
    return out
