from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from data_hunter.catalog_loader import load_provincial_zfcg_catalog
from data_hunter.config import (
    CRAWL_INTERVAL_MINUTES,
    NIGHT_CRON_HOURS,
    NIGHT_CRON_MINUTE,
    NIGHT_JOB_ENABLED,
    ROOT,
    SCHEDULER_TZ,
    SEARCH_INGEST_INTERVAL_MINUTES,
)
from data_hunter.crawler.manager import CrawlManager
from data_hunter.database import SessionLocal, SiteRecord, TenderRecord, get_session, init_db
from data_hunter.domain_config import load_domains, match_domain_entry
from data_hunter.spot_check import load_spot_checks, url_match_variants
from data_hunter.extract.detail_fetch import ensure_tender_detail
from data_hunter.extract.structured import extract_tender_fields, extracted_incomplete, row_to_table_row, sort_rows_by_budget_desc

logger = logging.getLogger(__name__)

STATIC_DIR = ROOT / "static"
TEMPLATES_DIR = ROOT / "templates"


def _scheduler_timezone():
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(SCHEDULER_TZ)
    except Exception:
        return None


@asynccontextmanager
async def lifespan(app: FastAPI):
    logging.basicConfig(level=logging.INFO)
    await init_db()
    async for session in get_session():
        cm = CrawlManager(session)
        await cm.load_sites_from_yaml()
        break
    tz = _scheduler_timezone()
    sched = AsyncIOScheduler(timezone=tz) if tz else AsyncIOScheduler()

    async def job():
        async for session in get_session():
            cm = CrawlManager(session)
            await cm.crawl_all_enabled()
            break

    sched.add_job(job, "interval", minutes=max(5, CRAWL_INTERVAL_MINUTES), id="crawl")
    if SEARCH_INGEST_INTERVAL_MINUTES > 0:

        async def search_job():
            async for session in get_session():
                cm = CrawlManager(session)
                out = await cm.run_bxsearch_keyword_ingest(night_mode=False)
                logger.info("keyword bxsearch ingest: %s", out)
                break

        sched.add_job(search_job, "interval", minutes=max(30, SEARCH_INGEST_INTERVAL_MINUTES), id="bxsearch")
        asyncio.create_task(search_job())

    if NIGHT_JOB_ENABLED:

        async def night_batch():
            async for session in get_session():
                cm = CrawlManager(session)
                crawl_r = await cm.crawl_all_enabled()
                search_r = await cm.run_bxsearch_keyword_ingest(night_mode=True)
                logger.info("night batch crawl=%s search=%s", crawl_r, search_r)
                break

        hour_field = NIGHT_CRON_HOURS.replace(" ", "")
        sched.add_job(
            night_batch,
            CronTrigger(hour=hour_field, minute=NIGHT_CRON_MINUTE),
            id="night_batch",
        )

    sched.start()
    asyncio.create_task(job())
    app.state.scheduler = sched
    yield
    sched.shutdown(wait=False)


app = FastAPI(title="数据猎手", lifespan=lifespan)


async def db_session():
    async for s in get_session():
        yield s


class QueryBody(BaseModel):
    q: str = Field(..., min_length=1, description="检索关键词，一次 query 返回表格行")
    limit: int = Field(30, ge=1, le=200)


class SiteCreate(BaseModel):
    id: str = Field(..., min_length=1, max_length=64)
    name: str
    base_url: str
    adapter: str = "generic_list"
    list_url: str | None = None
    selectors: dict[str, Any] | None = None
    enabled: bool = True


@app.get("/api/health")
async def health():
    return {"ok": True, "time": datetime.now(timezone.utc).isoformat()}


@app.post("/api/query")
async def api_query(body: QueryBody, session: AsyncSession = Depends(db_session)):
    q = body.q.strip()
    like = f"%{q}%"
    stmt = (
        select(TenderRecord)
        .where(or_(TenderRecord.title.ilike(like), TenderRecord.summary.ilike(like), TenderRecord.raw_snippet.ilike(like)))
        .order_by(TenderRecord.created_at.desc())
        .limit(body.limit)
    )
    rows = (await session.execute(stmt)).scalars().all()
    table: list[dict[str, Any]] = []
    for t in rows:
        had_detail = bool(t.detail_text)
        await ensure_tender_detail(t)
        if t.detail_text and not had_detail:
            t.extracted = None
        if not t.extracted or extracted_incomplete(t.extracted):
            t.extracted = await extract_tender_fields(
                t.title, t.summary, t.raw_snippet, detail_text=t.detail_text
            )
            session.add(t)
        table.append(row_to_table_row(t.id, t.title, t.url, t.extracted))
    await session.commit()
    table = sort_rows_by_budget_desc(table)
    return {"query": q, "count": len(table), "columns": list(table[0].keys()) if table else [], "rows": table}


@app.get("/api/verify-collection")
async def api_verify_collection(
    url: str | None = Query(None, description="只检查该详情页 URL；不传则检查 spot_check.yaml 中全部"),
    session: AsyncSession = Depends(db_session),
):
    """对照库中 `tenders.url` 是否已收录，用于验收 bxsearch/列表采集。金样例见 spot_check.yaml。"""
    if url and url.strip():
        entries: list[dict] = [{"url": url.strip(), "note": None}]
    else:
        entries = load_spot_checks()
        if not entries:
            return {
                "ok": True,
                "message": "spot_check.yaml 无条目或文件不存在",
                "all_found": True,
                "checks": [],
            }
    checks: list[dict[str, Any]] = []
    all_found = True
    for e in entries:
        u = e["url"]
        variants = url_match_variants(u)
        stmt = select(TenderRecord).where(TenderRecord.url.in_(variants))
        row = (await session.execute(stmt)).scalar_one_or_none()
        found = row is not None
        if not found:
            all_found = False
        checks.append(
            {
                "url": u,
                "note": e.get("note"),
                "found": found,
                "id": row.id if row else None,
                "title": row.title if row else None,
                "has_detail_text": bool(row.detail_text) if row else False,
                "site_id": row.site_id if row else None,
            }
        )
    return {"ok": True, "all_found": all_found, "checks": checks}


@app.get("/api/catalog/provinces")
async def api_province_catalog():
    """省级行政区数量、各省（区、市）政府采购分网入口、国家级平台；数据见 provincial_zfcg_catalog.yaml。"""
    return load_provincial_zfcg_catalog()


@app.get("/api/domains")
async def api_domains():
    return {"domains": load_domains()}


@app.get("/api/domains/{slug}/tenders")
async def api_domain_tenders(
    slug: str,
    limit: int = Query(50, ge=1, le=200),
    session: AsyncSession = Depends(db_session),
):
    domains = load_domains()
    d = next((x for x in domains if x.get("slug") == slug), None)
    if not d:
        raise HTTPException(404, "unknown domain")
    if d.get("match_all"):
        pool = min(max(limit * 4, 80), 600)
        stmt = select(TenderRecord).order_by(TenderRecord.created_at.desc()).limit(pool)
        matched = list((await session.execute(stmt)).scalars().all())
    else:
        stmt = select(TenderRecord).order_by(TenderRecord.created_at.desc()).limit(2000)
        all_rows = (await session.execute(stmt)).scalars().all()
        matched = []
        for t in all_rows:
            blob = f"{t.title} {t.summary or ''} {t.raw_snippet or ''}"
            if match_domain_entry(blob, d):
                matched.append(t)
    out: list[dict[str, Any]] = []
    for t in matched:
        had_detail = bool(t.detail_text)
        await ensure_tender_detail(t)
        if t.detail_text and not had_detail:
            t.extracted = None
        if not t.extracted or extracted_incomplete(t.extracted):
            t.extracted = await extract_tender_fields(
                t.title, t.summary, t.raw_snippet, detail_text=t.detail_text
            )
            session.add(t)
        out.append(row_to_table_row(t.id, t.title, t.url, t.extracted))
    await session.commit()
    out = sort_rows_by_budget_desc(out)[:limit]
    return {"domain": d.get("name"), "slug": slug, "count": len(out), "rows": out}


@app.post("/api/admin/crawl")
async def admin_crawl(session: AsyncSession = Depends(db_session)):
    cm = CrawlManager(session)
    result = await cm.crawl_all_enabled()
    return {"result": result}


@app.post("/api/admin/search-ingest")
async def admin_search_ingest(session: AsyncSession = Depends(db_session)):
    """按 keyword_search.yaml 对政采网 bxsearch 关键词检索并入库（注意站点限速）。"""
    cm = CrawlManager(session)
    return await cm.run_bxsearch_keyword_ingest(night_mode=False)


@app.post("/api/admin/night-run")
async def admin_night_run(session: AsyncSession = Depends(db_session)):
    """手动执行与夜间定时相同的流程：全站采集 + 合并夜间关键词 bxsearch 入库。"""
    cm = CrawlManager(session)
    crawl_r = await cm.crawl_all_enabled()
    search_r = await cm.run_bxsearch_keyword_ingest(night_mode=True)
    return {"crawl": crawl_r, "search": search_r}


@app.post("/api/sites")
async def add_site(body: SiteCreate, session: AsyncSession = Depends(db_session)):
    if await session.get(SiteRecord, body.id):
        raise HTTPException(409, "site id exists")
    row = SiteRecord(
        id=body.id,
        name=body.name,
        base_url=body.base_url,
        adapter=body.adapter,
        enabled=body.enabled,
        list_url=body.list_url,
        selectors=body.selectors,
    )
    session.add(row)
    await session.commit()
    return {"ok": True, "id": body.id}


@app.get("/api/stream/domains/{slug}")
async def stream_domain(slug: str):
    domains = load_domains()
    d = next((x for x in domains if x.get("slug") == slug), None)
    if not d:
        raise HTTPException(404, "unknown domain")

    async def gen():
        seen: set[int] = set()
        while True:
            async with SessionLocal() as session:
                stmt = select(TenderRecord).order_by(TenderRecord.id.desc()).limit(80)
                rows = (await session.execute(stmt)).scalars().all()
                for t in reversed(rows):
                    blob = f"{t.title} {t.summary or ''} {t.raw_snippet or ''}"
                    if t.id not in seen and match_domain_entry(blob, d):
                        seen.add(t.id)
                        payload = {
                            "id": t.id,
                            "title": t.title,
                            "url": t.url,
                            "created_at": t.created_at.isoformat() if t.created_at else None,
                        }
                        yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
            await asyncio.sleep(8)

    return StreamingResponse(gen(), media_type="text/event-stream")


def _render_template(name: str, **ctx) -> str:
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=select_autoescape(["html", "xml"]),
    )
    return env.get_template(name).render(**ctx)


@app.get("/", response_class=HTMLResponse)
async def page_index():
    domains = load_domains()
    return _render_template("index.html", domains=domains)


@app.get("/domain/{slug}", response_class=HTMLResponse)
async def page_domain(slug: str):
    domains = load_domains()
    d = next((x for x in domains if x.get("slug") == slug), None)
    if not d:
        raise HTTPException(404)
    return _render_template("domain.html", domain=d, slug=slug)


if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
