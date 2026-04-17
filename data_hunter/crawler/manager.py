from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urljoin

import httpx
import yaml
from bs4 import BeautifulSoup
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from data_hunter.config import CRAWL_DELAY_SECONDS, HTTP_TIMEOUT, KEYWORD_SEARCH_YAML, SITES_YAML, USER_AGENT
from data_hunter.crawler.items import CrawlItem
from data_hunter.crawler.platforms.ccgp import parse_ccgp_list
from data_hunter.crawler.platforms.fractal import parse_fractal_tender_list
from data_hunter.crawler.platforms.ccgp_bxsearch import (
    build_bxsearch_url,
    is_ccgp_rate_limited_html,
    parse_ccgp_bxsearch_results,
)
from data_hunter.crawler.platforms.pumch import parse_pumch_notice_list
from data_hunter.database import SiteRecord, TenderRecord

logger = logging.getLogger(__name__)


class CrawlManager:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def load_sites_from_yaml(self) -> None:
        if not SITES_YAML.is_file():
            return
        with open(SITES_YAML, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        for s in data.get("sites") or []:
            sid = s.get("id")
            if not sid:
                continue
            row = await self.session.get(SiteRecord, sid)
            if row is None:
                row = SiteRecord(
                    id=sid,
                    name=s.get("name") or sid,
                    base_url=s.get("base_url") or "",
                    adapter=s.get("adapter") or "generic_list",
                    enabled=bool(s.get("enabled", True)),
                    list_url=s.get("list_url"),
                    selectors=s.get("selectors"),
                )
                self.session.add(row)
            else:
                row.name = s.get("name") or row.name
                row.base_url = s.get("base_url") or row.base_url
                row.adapter = s.get("adapter") or row.adapter
                row.enabled = bool(s.get("enabled", row.enabled))
                row.list_url = s.get("list_url")
                row.selectors = s.get("selectors")
        await self.session.commit()

    async def crawl_site(self, site_id: str) -> int:
        site = await self.session.get(SiteRecord, site_id)
        if not site or not site.enabled:
            return 0
        adapter = site.adapter or "generic_list"
        if adapter in ("noop", "ccgp_bxsearch"):
            items = []
        elif adapter == "mock_demo":
            items = await self._mock_demo(site)
        elif adapter == "generic_list":
            items = await self._generic_list(site)
        elif adapter == "ccgp_list":
            items = await self._http_then(site, lambda html: parse_ccgp_list(html, site.list_url or site.base_url))
        elif adapter == "fractal_tender":
            items = await self._http_then(
                site, lambda html: parse_fractal_tender_list(html, site.list_url or "", site.base_url)
            )
        elif adapter == "pumch_notice":
            items = await self._http_then(
                site, lambda html: parse_pumch_notice_list(html, site.list_url or "", site.base_url)
            )
        else:
            logger.warning("unknown adapter %s for %s", adapter, site_id)
            items = []

        added = 0
        for it in items:
            exists = await self.session.scalar(select(TenderRecord.id).where(TenderRecord.url == it.url))
            if exists is not None:
                continue
            self.session.add(
                TenderRecord(
                    site_id=site.id,
                    title=it.title,
                    url=it.url,
                    raw_snippet=it.raw_snippet,
                    published_at=it.published_at,
                )
            )
            added += 1
        site.last_fetch_at = datetime.now(timezone.utc)
        await self.session.commit()
        return added

    async def crawl_all_enabled(self) -> dict[str, int]:
        result: dict[str, int] = {}
        rows = (await self.session.execute(select(SiteRecord).where(SiteRecord.enabled.is_(True)))).scalars().all()
        for i, site in enumerate(rows):
            try:
                result[site.id] = await self.crawl_site(site.id)
            except Exception as e:
                logger.exception("crawl %s failed: %s", site.id, e)
                result[site.id] = -1
            if i + 1 < len(rows) and CRAWL_DELAY_SECONDS > 0:
                await asyncio.sleep(CRAWL_DELAY_SECONDS)
        return result

    async def run_bxsearch_keyword_ingest(
        self,
        *,
        night_mode: bool = False,
        override_queries: list[str] | None = None,
        override_max_pages: int | None = None,
        override_delay_seconds: float | None = None,
    ) -> dict[str, Any]:
        """读取 keyword_search.yaml，对政采网 bxsearch 按关键词分页检索并入库。
        night_mode=True 时合并 bxsearch.queries 与 night.extra_queries，并采用 night 中较大的分页/间隔。"""
        if not KEYWORD_SEARCH_YAML.is_file():
            return {"ok": False, "error": "missing keyword_search.yaml"}
        with open(KEYWORD_SEARCH_YAML, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        bx = cfg.get("bxsearch") or {}
        if not bx.get("enabled", True):
            return {"ok": True, "skipped": True, "reason": "bxsearch disabled"}
        vid = bx.get("virtual_site_id", "ccgp-bxsearch")
        site = await self.session.get(SiteRecord, vid)
        if site is None:
            self.session.add(
                SiteRecord(
                    id=vid,
                    name="中国政府采购网·关键词检索",
                    base_url="https://www.ccgp.gov.cn",
                    adapter="noop",
                    enabled=False,
                )
            )
            await self.session.commit()

        max_pages = int(bx.get("max_pages_per_query") or 1)
        delay = float(bx.get("delay_seconds") or 10)
        queries: list[str] = list(bx.get("queries") or [])

        night_cfg = cfg.get("night") or {}
        if night_mode and night_cfg.get("enabled", True):
            extra = list(night_cfg.get("extra_queries") or [])
            seen: set[str] = set()
            merged: list[str] = []
            for q in queries + extra:
                if q and q not in seen:
                    seen.add(q)
                    merged.append(q)
            queries = merged
            max_pages = max(max_pages, int(night_cfg.get("max_pages_per_query") or max_pages))
            delay = max(delay, float(night_cfg.get("delay_seconds") or delay))
        if override_queries is not None:
            seen_q: set[str] = set()
            cleaned: list[str] = []
            for q in override_queries:
                q2 = (q or "").strip()
                if q2 and q2 not in seen_q:
                    seen_q.add(q2)
                    cleaned.append(q2)
            queries = cleaned
        if override_max_pages is not None:
            max_pages = max(1, int(override_max_pages))
        if override_delay_seconds is not None:
            delay = max(0.0, float(override_delay_seconds))
        added_total = 0
        per_query: dict[str, int] = {}
        per_query_parsed: dict[str, int] = {}
        per_query_error_count: dict[str, int] = {}
        url_cfg = bx.get("url") or {}
        searchtype = int(url_cfg.get("searchtype", 2))
        time_type = int(url_cfg.get("time_type", 2))
        days_back = int(url_cfg.get("days_back", 7))
        max_retries = int(bx.get("max_retries") or 4)
        retry_base = float(bx.get("retry_backoff_base_seconds") or 25)
        bx_timeout = float(bx.get("request_timeout_seconds") or HTTP_TIMEOUT)

        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Referer": "https://search.ccgp.gov.cn/bxsearch",
        }
        errors: list[str] = []

        async def fetch_bxsearch_page(client: httpx.AsyncClient, q: str, page: int) -> tuple[str | None, str | None]:
            """返回 (html, err)；5xx/频繁访问时退避重试。"""
            list_url = build_bxsearch_url(
                q,
                page,
                searchtype=searchtype,
                time_type=time_type,
                days_back=days_back,
            )
            last_err = None
            for attempt in range(max_retries):
                try:
                    r = await client.get(list_url)
                    text = r.text or ""
                    if r.status_code == 429 or r.status_code >= 500:
                        last_err = f"HTTP {r.status_code}"
                        await asyncio.sleep(retry_base * (attempt + 1))
                        continue
                    if r.status_code >= 400:
                        last_err = f"HTTP {r.status_code}"
                        break
                    if is_ccgp_rate_limited_html(text):
                        last_err = "rate_limited"
                        await asyncio.sleep(retry_base * (attempt + 2))
                        continue
                    return text, None
                except Exception as e:
                    last_err = str(e)
                    logger.warning("bxsearch request %s p%s attempt %s: %s", q[:20], page, attempt + 1, e)
                    await asyncio.sleep(retry_base * (attempt + 1))
            return None, last_err or "failed"

        async with httpx.AsyncClient(timeout=bx_timeout, headers=headers, follow_redirects=True) as client:
            for q in queries:
                n = 0
                parsed_total = 0
                q_err_count = 0
                logger.info(
                    "bxsearch ingest start: site=%s query=%s pages=%s delay=%.1fs",
                    vid,
                    q,
                    max_pages,
                    delay,
                )
                for page in range(1, max_pages + 1):
                    logger.info("bxsearch ingest fetching: site=%s query=%s page=%s", vid, q, page)
                    html, err = await fetch_bxsearch_page(client, q, page)
                    if err:
                        errors.append(f"{q[:24]}… p{page}: {err}")
                        q_err_count += 1
                        logger.warning(
                            "bxsearch ingest failed: site=%s query=%s page=%s err=%s",
                            vid,
                            q,
                            page,
                            err,
                        )
                    items: list[CrawlItem] = []
                    if html:
                        try:
                            items = parse_ccgp_bxsearch_results(html, "https://search.ccgp.gov.cn/bxsearch")
                        except Exception as e:
                            logger.warning("bxsearch parse %s p%s: %s", q, page, e)
                            errors.append(f"{q[:24]}… p{page}: parse {e}")
                            q_err_count += 1
                    parsed_total += len(items)
                    for it in items:
                        exists = await self.session.scalar(select(TenderRecord.id).where(TenderRecord.url == it.url))
                        if exists is not None:
                            continue
                        self.session.add(
                            TenderRecord(
                                site_id=vid,
                                title=it.title,
                                url=it.url,
                                raw_snippet=it.raw_snippet,
                                published_at=it.published_at,
                            )
                        )
                        n += 1
                        added_total += 1
                    await self.session.commit()
                    logger.info(
                        "bxsearch ingest page done: site=%s query=%s page=%s parsed=%s added=%s total_added=%s",
                        vid,
                        q,
                        page,
                        len(items),
                        n,
                        added_total,
                    )
                    if delay > 0:
                        await asyncio.sleep(delay)
                per_query[q] = n
                per_query_parsed[q] = parsed_total
                per_query_error_count[q] = q_err_count
                logger.info("bxsearch ingest query done: site=%s query=%s added=%s", vid, q, n)
        out: dict[str, Any] = {
            "ok": True,
            "added": added_total,
            "site_id": vid,
            "per_query": per_query,
            "per_query_parsed": per_query_parsed,
            "per_query_error_count": per_query_error_count,
            "errors": errors[:30],
            "url_profile": {"searchtype": searchtype, "time_type": time_type, "days_back": days_back},
        }
        if night_mode:
            out["night_mode"] = True
            out["query_count"] = len(queries)
        return out

    async def _http_then(self, site: SiteRecord, parse: Any) -> list[CrawlItem]:
        list_url = site.list_url
        if not list_url:
            return []
        headers = {"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=headers, follow_redirects=True) as client:
            r = await client.get(list_url)
            r.raise_for_status()
            html = r.text
        try:
            return parse(html)
        except Exception as e:
            logger.exception("parse failed for %s: %s", site.id, e)
            return []

    async def _mock_demo(self, site: SiteRecord) -> list[CrawlItem]:
        await asyncio.sleep(0)
        now = datetime.now(timezone.utc)
        return [
            CrawlItem(
                title="某省智慧农业机器人示范应用采购项目",
                url=f"{site.base_url.rstrip('/')}/tender/demo-agri-001",
                published_at=now,
                raw_snippet="采购农业作业机器人、具身智能调度平台，含田间场景适配与运维。",
            ),
            CrawlItem(
                title="城市级实景三维与空间智能分析平台建设",
                url=f"{site.base_url.rstrip('/')}/tender/demo-spatial-001",
                published_at=now,
                raw_snippet="建设 GIS 与数字孪生底座，支持空间智能检索与可视化。",
            ),
        ]

    async def _generic_list(self, site: SiteRecord) -> list[CrawlItem]:
        list_url = site.list_url
        sel = site.selectors or {}
        if not list_url or not sel:
            return []

        headers = {"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"}
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, headers=headers, follow_redirects=True) as client:
            r = await client.get(list_url)
            r.raise_for_status()
            html = r.text
        soup = BeautifulSoup(html, "lxml")
        container_sel = sel.get("list_container")
        item_sel = sel.get("item")
        title_sel = sel.get("title")
        link_sel = sel.get("link")
        date_sel = sel.get("date")
        if not all([item_sel, link_sel]):
            return []

        root = soup.select_one(container_sel) if container_sel else soup
        if root is None:
            return []
        items: list[CrawlItem] = []
        for el in root.select(item_sel):
            link_node = el.select_one(link_sel)
            if not link_node or not link_node.get("href"):
                continue
            href = link_node["href"].strip()
            full = urljoin(site.base_url, href)
            title_el = el.select_one(title_sel) if title_sel else link_node
            title = (title_el.get_text(strip=True) if title_el else "") or full
            date_text = None
            if date_sel:
                d = el.select_one(date_sel)
                if d:
                    date_text = d.get("datetime") or d.get_text(strip=True)
            pub = _parse_date_guess(date_text)
            snippet = el.get_text(" ", strip=True)[:800]
            items.append(CrawlItem(title=title, url=full, published_at=pub, raw_snippet=snippet))
        return items


def _parse_date_guess(s: str | None) -> datetime | None:
    if not s:
        return None
    s = s.strip()[:32]
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(s[:10], fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None
