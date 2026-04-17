#!/usr/bin/env python3
from __future__ import annotations

import argparse
import itertools
import json
import math
import os
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib import error, request

import yaml

ROOT = Path(__file__).resolve().parent
DOMAINS_YAML = ROOT / "data_hunter" / "domains.yaml"

# 按用户要求：按 domains.yaml 的具体类型执行，不做大方向合并
DOMAIN_ORDER = (
    "agri-embodied",
    "agri-harvesting",
    "spatial-intelligence",
    "hospital-embodied",
    "police-embodied",
    "hospital-or-pollutant-transfer",
)


def log(msg: str) -> None:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now}] {msg}", flush=True)


def http_json(method: str, url: str, payload: dict | None = None, timeout: int = 120) -> dict:
    data = None
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = request.Request(url=url, data=data, method=method, headers=headers)
    try:
        with request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return json.loads(body) if body.strip() else {}
    except error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {e.code} {url}: {detail}") from e
    except Exception as e:
        raise RuntimeError(f"Request failed {method} {url}: {e}") from e


def _clean_terms(raw: list) -> list[str]:
    return [str(x).strip() for x in raw if str(x).strip()]


def build_themes_by_domain(
    *, max_combos_per_domain: int
) -> tuple[dict[str, dict[str, object]], list[str]]:
    """按具体 domain 生成检索词，domain 间全局去重，避免 overlap。"""
    if not DOMAINS_YAML.is_file():
        raise RuntimeError(f"missing domains config: {DOMAINS_YAML}")
    with open(DOMAINS_YAML, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    domains = list(data.get("domains") or [])
    by_slug = {str(d.get("slug") or ""): d for d in domains}

    result: dict[str, dict[str, object]] = {}
    global_seen: set[str] = set()

    for slug in DOMAIN_ORDER:
        d = by_slug.get(slug)
        if not d:
            result[slug] = {"name": slug, "themes": [], "count": 0}
            continue
        if d.get("match_all"):
            result[slug] = {"name": str(d.get("name") or slug), "themes": [], "count": 0}
            continue

        name = str(d.get("name") or slug)
        themes: list[str] = []
        c = 0
        groups = d.get("keyword_groups")
        if isinstance(groups, list) and groups:
            cleaned_groups = [_clean_terms(g or []) for g in groups]
            cleaned_groups = [g for g in cleaned_groups if g]
            for combo in itertools.product(*cleaned_groups):
                q = " ".join(combo).strip()
                if not q or q in global_seen:
                    continue
                global_seen.add(q)
                themes.append(q)
                c += 1
                if c >= max_combos_per_domain:
                    break
        else:
            kws = _clean_terms(d.get("keywords") or [])
            for q in kws:
                if q in global_seen:
                    continue
                global_seen.add(q)
                themes.append(q)
                c += 1
                if c >= max_combos_per_domain:
                    break
        result[slug] = {"name": name, "themes": themes, "count": len(themes)}
    return result, [s for s in DOMAIN_ORDER if s in result]


def run_batches(
    *,
    base_url: str,
    themes: list[str],
    label: str,
    scope: str,
    pages: int,
    delay: float,
    batch_size: int,
    inner_chunk_size: int,
    max_units: int | None,
    dry_run_only: bool,
    skip_crawl: bool,
    tail_log: bool,
) -> int:
    tail_proc: subprocess.Popen | None = None
    if tail_log:
        log_path = ROOT / "logs" / "service.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if not log_path.exists():
            log_path.touch()
        log(f"开启服务日志并行输出: tail -f {log_path}")
        tail_proc = subprocess.Popen(
            ["tail", "-f", str(log_path)],
            stdout=sys.stdout,
            stderr=sys.stderr,
            preexec_fn=os.setsid,
        )

    try:
        base_url = base_url.rstrip("/")
        health = http_json("GET", f"{base_url}/api/health")
        log(f"服务健康检查通过: ok={health.get('ok')}")

        if not skip_crawl:
            log("先触发一轮全站采集 /api/admin/crawl ...")
            crawl_out = http_json("POST", f"{base_url}/api/admin/crawl", {})
            log(f"全站采集触发完成: {json.dumps(crawl_out, ensure_ascii=False)}")
        try:
            status = http_json("GET", f"{base_url}/api/admin/crawler-status")
            enabled_sites = [s.get("id") for s in list(status.get("sites") or []) if bool(s.get("enabled"))]
            log(f"本轮全站采集站点: {enabled_sites}")
            log(
                "本轮关键词检索: 中央 bxsearch（search.ccgp.gov.cn），地区通过 kw 前缀「省名 + 检索词」限定；"
                "省级分网直连需在 data_hunter/sites.yaml 逐省配置适配器。"
            )
            log("本轮关键词检索虚拟站点: ['ccgp-bxsearch']")
        except Exception as e:
            log(f"读取站点状态失败（不影响执行）: {e}")

        total = len(themes)
        batches = math.ceil(total / batch_size) if total else 0
        log(f"[类型 {label}] 主题数={total}，批次数={batches}，每批={batch_size}，scope={scope}")
        if not themes:
            log(f"[类型 {label}] 无检索词，跳过")
            return 0

        total_added = 0
        total_errors = 0

        for i in range(batches):
            chunk = themes[i * batch_size : (i + 1) * batch_size]
            payload = {
                "themes": chunk,
                "scope": scope,
                "max_units": max_units,
                "max_pages_per_query": pages,
                "delay_seconds": delay,
                "dry_run": True,
            }
            log(f"[{label} {i+1}/{batches}] dry-run 预演开始，chunk={len(chunk)}")
            dry = http_json("POST", f"{base_url}/api/admin/province-theme-matrix-run", payload, timeout=300)
            meta = dry.get("meta") or {}
            log(
                f"[{label} {i+1}/{batches}] dry-run 完成: query_count={meta.get('query_count')} region_count={meta.get('region_count')}"
            )
            if dry_run_only:
                continue

            # 用户要求：每次只检索一个词，避免同一子任务并行/合并多个词
            effective_inner_chunk_size = 1
            log(f"[{label} {i+1}/{batches}] 正式执行开始（逐词串行，子任务大小={effective_inner_chunk_size}）")
            added = 0
            err_count = 0
            inner_chunks = math.ceil(len(chunk) / effective_inner_chunk_size)
            for k in range(inner_chunks):
                sub = chunk[
                    k * effective_inner_chunk_size : (k + 1) * effective_inner_chunk_size
                ]
                sub_payload = {
                    "themes": sub,
                    "scope": scope,
                    "max_units": max_units,
                    "max_pages_per_query": pages,
                    "delay_seconds": delay,
                    "dry_run": False,
                }
                preview = " | ".join(sub[:3]) + (" | ..." if len(sub) > 3 else "")
                log(f"[{label} {i+1}/{batches}] [子任务 {k+1}/{inner_chunks}] 正在爬词: {preview}")
                out = http_json(
                    "POST",
                    f"{base_url}/api/admin/province-theme-matrix-run",
                    sub_payload,
                    timeout=1800,
                )
                ingest = out.get("ingest") or {}
                sub_added = int(ingest.get("added") or 0)
                sub_err = len(list(ingest.get("errors") or []))
                site_id = str(ingest.get("site_id") or "ccgp-bxsearch")
                per_query_added = dict(ingest.get("per_query") or {})
                per_query_parsed = dict(ingest.get("per_query_parsed") or {})
                per_query_err = dict(ingest.get("per_query_error_count") or {})
                added += sub_added
                err_count += sub_err
                for qx in sub:
                    parsed_cnt = int(per_query_parsed.get(qx) or 0)
                    new_cnt = int(per_query_added.get(qx) or 0)
                    existed_cnt = max(0, parsed_cnt - new_cnt)
                    q_err_cnt = int(per_query_err.get(qx) or 0)
                    log(
                        f"[{label} {i+1}/{batches}] [子任务 {k+1}/{inner_chunks}] 网站={site_id} 词='{qx}' "
                        f"检索结果={parsed_cnt} 已入库={existed_cnt} 新入库={new_cnt} 错误页={q_err_cnt}"
                    )
                log(f"[{label} {i+1}/{batches}] [子任务 {k+1}/{inner_chunks}] 完成: added={sub_added}, errors={sub_err}")
            total_added += added
            total_errors += err_count
            progress = ((i + 1) / batches) * 100
            log(f"[{label} {i+1}/{batches}] 执行完成: added={added}, errors={err_count}, 总进度={progress:.1f}%")
            if i + 1 < batches:
                time.sleep(1)

        log(f"[类型 {label}] 全部批次完成: total_added={total_added}, total_error_items={total_errors}")
        return 0
    finally:
        if tail_proc and tail_proc.poll() is None:
            log("停止并行 service.log 输出")
            try:
                os.killpg(os.getpgid(tail_proc.pid), signal.SIGTERM)
            except Exception:
                tail_proc.terminate()


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="按 domains.yaml 的具体类型执行全国关键词矩阵抓取")
    p.add_argument("--base-url", default="http://127.0.0.1:8765")
    p.add_argument("--scope", default="mainland31", choices=["mainland31", "all34"])
    p.add_argument("--pages", type=int, default=1)
    p.add_argument("--delay", type=float, default=8.0)
    p.add_argument("--batch-size", type=int, default=80)
    p.add_argument("--inner-chunk-size", type=int, default=5, help="批次内分片大小；越小日志越细")
    p.add_argument("--max-units", type=int, default=None)
    p.add_argument("--dry-run-only", action="store_true")
    p.add_argument("--skip-crawl", action="store_true")
    p.add_argument("--tail-log", action="store_true", help="并行输出 logs/service.log 实时日志")
    p.add_argument("--max-combos-per-domain", type=int, default=5000)
    p.add_argument(
        "--domain",
        default="all",
        choices=["all", *DOMAIN_ORDER],
        help="只跑某一个具体类型；all 按 YAML 既定顺序依次执行六类",
    )
    return p.parse_args()


def main() -> int:
    args = parse_args()
    by_domain, order = build_themes_by_domain(max_combos_per_domain=max(1, args.max_combos_per_domain))
    total_all = sum(int((by_domain.get(s) or {}).get("count") or 0) for s in order)
    log(f"已按 domains.yaml 具体类型生成检索词，合计 {total_all} 条（类型间去重、无跨类型拼接）")
    for slug in order:
        row = by_domain.get(slug) or {}
        log(f"  类型 {slug} / {row.get('name', slug)}: {row.get('count', 0)} 条")

    targets = order if args.domain == "all" else [args.domain]
    for i, slug in enumerate(targets):
        row = by_domain.get(slug) or {}
        label = f"{slug}/{row.get('name', slug)}"
        rc = run_batches(
            base_url=args.base_url,
            themes=list(row.get("themes") or []),
            label=label,
            scope=args.scope,
            pages=max(1, args.pages),
            delay=max(0.0, args.delay),
            batch_size=max(1, args.batch_size),
            inner_chunk_size=max(1, args.inner_chunk_size),
            max_units=args.max_units,
            dry_run_only=args.dry_run_only,
            skip_crawl=(args.skip_crawl or i > 0),
            tail_log=(args.tail_log and i == 0),
        )
        if rc != 0:
            return rc
    return 0


if __name__ == "__main__":
    sys.exit(main())
