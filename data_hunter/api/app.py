from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from data_hunter.catalog_loader import load_provincial_zfcg_catalog
from data_hunter.config import (
    CRAWL_INTERVAL_MINUTES,
    DB_PATH,
    DOMAIN_DETAIL_HYBRID_CAP,
    DOMAIN_MATCH_SCAN_LIMIT,
    DOMAIN_TENDER_ENRICH_CAP,
    NIGHT_CRON_HOURS,
    NIGHT_CRON_MINUTE,
    NIGHT_JOB_ENABLED,
    ROOT,
    SCHEDULER_TZ,
    SEARCH_INGEST_INTERVAL_MINUTES,
)
from data_hunter.crawler.manager import CrawlManager
from data_hunter.database import SessionLocal, SiteRecord, TenderRecord, get_session, init_db
from data_hunter.domain_config import (
    hybrid_detail_tier,
    load_domains,
    match_any_hints,
    match_domain_entry,
    match_first_keyword_group,
    tender_match_blob,
)
from data_hunter.spot_check import load_spot_checks, url_match_variants
from data_hunter.extract.detail_fetch import ensure_tender_detail
from data_hunter.extract.structured import (
    extract_tender_fields,
    extracted_incomplete,
    refine_tender_budget_if_missing,
    row_to_table_row,
    sort_rows_by_budget_desc,
    sync_structured_columns_to_tender,
)

logger = logging.getLogger(__name__)

STATIC_DIR = ROOT / "static"
TEMPLATES_DIR = ROOT / "templates"


def _has_structured_content(t: TenderRecord) -> bool:
    if t.extracted:
        return True
    for name in (
        "st_subject",
        "st_budget",
        "st_goal",
        "st_scene",
        "st_difficulty",
        "st_qualification",
        "st_timeline",
        "st_materials",
    ):
        v = getattr(t, name, None)
        if v and str(v).strip() not in ("", "—"):
            return True
    return False


def _province_unit_names(scope: str = "mainland31") -> list[str]:
    catalog = load_provincial_zfcg_catalog() or {}
    units = list(catalog.get("units") or [])
    names: list[str] = []
    for u in units:
        name = str(u.get("name") or "").strip()
        if not name:
            continue
        if scope == "all34":
            names.append(name)
            continue
        if not u.get("procurement_portal"):
            continue
        names.append(name)
    return names


def _build_region_theme_queries(regions: list[str], themes: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for t in themes:
        t2 = (t or "").strip()
        if t2 and t2 not in seen:
            seen.add(t2)
            out.append(t2)
    for r in regions:
        r2 = (r or "").strip()
        if not r2:
            continue
        for t in themes:
            t2 = (t or "").strip()
            if not t2:
                continue
            q = f"{r2} {t2}"
            if q in seen:
                continue
            seen.add(q)
            out.append(q)
    return out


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
    fast: bool = Field(True, description="true 仅使用库内已有结构字段，不现场抓详情/抽取")


class SiteCreate(BaseModel):
    id: str = Field(..., min_length=1, max_length=64)
    name: str
    base_url: str
    adapter: str = "generic_list"
    list_url: str | None = None
    selectors: dict[str, Any] | None = None
    enabled: bool = True


class ProvinceThemeRunBody(BaseModel):
    themes: list[str] = Field(..., min_length=1, description="主题词列表，如 ['医院 手术室 污染物','具身智能 机器人 转运']")
    scope: str = Field("mainland31", description="mainland31=大陆省级单位；all34=含港澳台")
    max_units: int | None = Field(None, ge=1, le=34, description="仅跑前 N 个地区用于小流量验证")
    max_pages_per_query: int = Field(1, ge=1, le=5)
    delay_seconds: float = Field(8.0, ge=0, le=120)
    dry_run: bool = Field(True, description="true 仅生成组合不执行抓取")


@app.get("/api/health")
async def health():
    return {"ok": True, "time": datetime.now(timezone.utc).isoformat()}


@app.get("/api/admin/crawler-status")
async def admin_crawler_status(request: Request, session: AsyncSession = Depends(db_session)):
    """后台抓取概况：库内条数、各站点上次列表抓取时间、定时任务配置与下次触发（若调度器已启动）。"""
    total = await session.scalar(select(func.count()).select_from(TenderRecord)) or 0
    sites = (await session.execute(select(SiteRecord).order_by(SiteRecord.id))).scalars().all()
    sched = getattr(request.app.state, "scheduler", None)
    jobs: dict[str, Any] = {}
    if sched:
        for jid in ("crawl", "bxsearch", "night_batch"):
            job = sched.get_job(jid)
            if job:
                nxt = job.next_run_time
                jobs[jid] = {
                    "next_run_utc": nxt.isoformat() if nxt else None,
                    "next_run_local": nxt.strftime("%Y-%m-%d %H:%M:%S %Z") if nxt else None,
                }
    return {
        "ok": True,
        "db_path": str(DB_PATH),
        "tenders_total": int(total),
        "sites": [
            {
                "id": s.id,
                "name": s.name,
                "enabled": s.enabled,
                "adapter": s.adapter,
                "last_fetch_at": s.last_fetch_at.isoformat() if s.last_fetch_at else None,
            }
            for s in sites
        ],
        "schedule": {
            "crawl_interval_minutes": CRAWL_INTERVAL_MINUTES,
            "search_ingest_interval_minutes": SEARCH_INGEST_INTERVAL_MINUTES,
            "search_ingest_note": "为 0 时仅夜间或手动触发 bxsearch",
            "night_job_enabled": NIGHT_JOB_ENABLED,
            "night_cron_hours": NIGHT_CRON_HOURS,
            "night_cron_minute": NIGHT_CRON_MINUTE,
            "scheduler_tz": SCHEDULER_TZ,
        },
        "scheduler_jobs": jobs,
    }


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
    if body.fast:
        rows = sorted(
            rows,
            key=lambda t: (0 if _has_structured_content(t) else 1, -(t.id or 0)),
        )
    table: list[dict[str, Any]] = []
    for t in rows:
        if not body.fast:
            had_detail = bool(t.detail_text)
            await ensure_tender_detail(t)
            if t.detail_text and not had_detail:
                t.extracted = None
            if not t.extracted or extracted_incomplete(t.extracted):
                t.extracted = await extract_tender_fields(
                    t.title, t.summary, t.raw_snippet, detail_text=t.detail_text
                )
                session.add(t)
            sync_structured_columns_to_tender(t, t.extracted)
            if refine_tender_budget_if_missing(t):
                session.add(t)
        table.append(row_to_table_row(t.id, t.title, t.url, t.extracted, tender=t))
    if not body.fast:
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
    fast: bool = Query(True, description="true 仅使用库内已有结构字段，不现场抓详情/抽取"),
    session: AsyncSession = Depends(db_session),
):
    domains = load_domains()
    d = next((x for x in domains if x.get("slug") == slug), None)
    if not d:
        raise HTTPException(404, "unknown domain")
    matched_total_for_meta = 0
    if d.get("match_all"):
        pool = min(max(limit * 4, 80), 600)
        stmt = select(TenderRecord).order_by(TenderRecord.created_at.desc()).limit(pool)
        matched = list((await session.execute(stmt)).scalars().all())
        if fast:
            matched.sort(
                key=lambda t: (0 if _has_structured_content(t) else 1, -(t.id or 0)),
            )
    else:
        stmt = select(TenderRecord).order_by(TenderRecord.created_at.desc()).limit(DOMAIN_MATCH_SCAN_LIMIT)
        all_rows = list((await session.execute(stmt)).scalars().all())
        matched: list[TenderRecord] = []
        hybrid = bool(d.get("match_fetch_detail_if_group1"))
        remaining: list[TenderRecord] = []
        for t in all_rows:
            blob = tender_match_blob(t.title, t.summary, t.raw_snippet)
            if match_domain_entry(blob, d):
                matched.append(t)
            else:
                remaining.append(t)
        if hybrid and remaining and not fast:

            def _row_ts(r: TenderRecord) -> float:
                try:
                    if r.created_at:
                        return float(r.created_at.timestamp())
                except Exception:
                    pass
                return float(-(r.id or 0))

            remaining.sort(
                key=lambda r: (hybrid_detail_tier(d, r), -_row_ts(r), -(r.id or 0)),
            )
        if not fast:
            detail_attempts = 0
            for t in remaining:
                blob = tender_match_blob(t.title, t.summary, t.raw_snippet)
                if (
                    hybrid
                    and detail_attempts < DOMAIN_DETAIL_HYBRID_CAP
                    and match_first_keyword_group(blob, d)
                ):
                    detail_attempts += 1
                    await ensure_tender_detail(t)
                    blob2 = tender_match_blob(
                        t.title, t.summary, t.raw_snippet, t.detail_text, detail_max=12000
                    )
                    if match_domain_entry(blob2, d):
                        matched.append(t)
                    continue
                hints = d.get("detail_fetch_if_hints")
                if (
                    hybrid
                    and hints
                    and detail_attempts < DOMAIN_DETAIL_HYBRID_CAP
                    and match_any_hints(blob, hints)
                ):
                    detail_attempts += 1
                    await ensure_tender_detail(t)
                    blob2 = tender_match_blob(
                        t.title, t.summary, t.raw_snippet, t.detail_text, detail_max=12000
                    )
                    if match_domain_entry(blob2, d):
                        matched.append(t)
        matched_total_for_meta = len(matched)
        if fast:
            matched.sort(
                key=lambda t: (0 if _has_structured_content(t) else 1, -(t.id or 0)),
            )
        if len(matched) > DOMAIN_TENDER_ENRICH_CAP:
            matched = matched[:DOMAIN_TENDER_ENRICH_CAP]
    out: list[dict[str, Any]] = []
    for t in matched:
        try:
            if not fast:
                had_detail = bool(t.detail_text)
                await ensure_tender_detail(t)
                if t.detail_text and not had_detail:
                    t.extracted = None
                if not t.extracted or extracted_incomplete(t.extracted):
                    t.extracted = await extract_tender_fields(
                        t.title, t.summary, t.raw_snippet, detail_text=t.detail_text
                    )
                    session.add(t)
                sync_structured_columns_to_tender(t, t.extracted)
                if refine_tender_budget_if_missing(t):
                    session.add(t)
            out.append(row_to_table_row(t.id, t.title, t.url, t.extracted, tender=t))
        except Exception:
            logger.exception("domain tenders enrich failed id=%s slug=%s", t.id, slug)
            out.append(row_to_table_row(t.id, t.title or "", t.url or "", t.extracted, tender=t))
    if not fast:
        await session.commit()
    out = sort_rows_by_budget_desc(out)[:limit]
    meta: dict[str, Any] = {}
    if not d.get("match_all"):
        meta = {
            "scan_pool": DOMAIN_MATCH_SCAN_LIMIT,
            "matched_total": matched_total_for_meta,
            "processed_for_extract": len(matched),
            "fast": fast,
        }
        if not out:
            meta["note"] = (
                "若为 0 表示近期入库记录中无符合组间 AND 的条目；可先全站采集或关键词入库后再试。"
            )
    return {"domain": d.get("name"), "slug": slug, "count": len(out), "rows": out, "meta": meta}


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


@app.post("/api/admin/province-theme-matrix-run")
async def admin_province_theme_matrix_run(body: ProvinceThemeRunBody, session: AsyncSession = Depends(db_session)):
    """按「地区 × 主题词」组合触发 bxsearch 入库，可 dry-run 先验组合规模。"""
    if body.scope not in ("mainland31", "all34"):
        raise HTTPException(400, "scope must be mainland31 or all34")
    regions = _province_unit_names(body.scope)
    if body.max_units:
        regions = regions[: body.max_units]
    themes = [t.strip() for t in body.themes if t and t.strip()]
    if not themes:
        raise HTTPException(400, "themes is empty")
    queries = _build_region_theme_queries(regions, themes)
    preview = queries[: min(30, len(queries))]
    meta = {
        "scope": body.scope,
        "region_count": len(regions),
        "theme_count": len(themes),
        "query_count": len(queries),
        "preview_queries": preview,
    }
    if body.dry_run:
        return {"ok": True, "dry_run": True, "meta": meta}
    cm = CrawlManager(session)
    result = await cm.run_bxsearch_keyword_ingest(
        night_mode=False,
        override_queries=queries,
        override_max_pages=body.max_pages_per_query,
        override_delay_seconds=body.delay_seconds,
    )
    return {"ok": True, "dry_run": False, "meta": meta, "ingest": result}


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
        # SSE 只读匹配，不拉详情，避免长时间占满连接池；完整 hybrid 见 /api/domains/{slug}/tenders
        seen: set[int] = set()
        while True:
            async with SessionLocal() as session:
                stmt = select(TenderRecord).order_by(TenderRecord.id.desc()).limit(400)
                rows = list((await session.execute(stmt)).scalars().all())
                for t in rows:
                    blob = tender_match_blob(t.title, t.summary, t.raw_snippet)
                    ok = match_domain_entry(blob, d)
                    if t.id not in seen and ok:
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
