"""北京协和医院 www.pumch.cn 医院公告列表（notice.html）。"""

from __future__ import annotations

import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from data_hunter.crawler.items import CrawlItem
from data_hunter.crawler.platforms.dates import parse_datetime_flexible


_ZB_KW = re.compile(
    r"(招标|采购|谈判|比价|磋商|询价|中标|成交|废标|更正|延期|公示|遴选|调研|市场调查)",
    re.I,
)


def parse_pumch_notice_list(html: str, list_url: str, site_base: str) -> list[CrawlItem]:
    soup = BeautifulSoup(html, "lxml")
    out: list[CrawlItem] = []
    ul = soup.select_one("#datalist ul.list") or soup.select_one("ul.list")
    if not ul:
        return out
    for li in ul.select("li"):
        a = li.find("a", href=True)
        if not a:
            continue
        href = a.get("href", "").strip()
        if not href:
            continue
        full = urljoin(site_base, href)
        raw = a.get_text(" ", strip=True)
        date_el = a.find("span", class_="date")
        date_s = date_el.get_text(strip=True) if date_el else ""
        pub = parse_datetime_flexible(date_s)
        title = raw
        if date_el:
            title = title.replace(date_el.get_text(strip=True), "", 1).strip()
        num_el = a.find("span", class_="num")
        if num_el:
            title = title.replace(num_el.get_text(strip=True), "", 1).strip()
        title = re.sub(r"^\d+\.\s*", "", title).strip()
        if not title:
            continue
        if not _ZB_KW.search(title):
            continue
        out.append(
            CrawlItem(
                title=title[:500],
                url=full,
                published_at=pub,
                raw_snippet=raw[:800],
            )
        )
    return out
