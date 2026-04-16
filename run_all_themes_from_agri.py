#!/usr/bin/env python3
from __future__ import annotations

import argparse
import itertools
import json
import math
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib import error, request

import yaml

ROOT = Path(__file__).resolve().parent
DOMAINS_YAML = ROOT / "data_hunter" / "domains.yaml"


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


def build_themes_from_domains(*, max_combos_per_domain: int) -> tuple[list[str], dict[str, int]]:
    if not DOMAINS_YAML.is_file():
        raise RuntimeError(f"missing domains config: {DOMAINS_YAML}")
    with open(DOMAINS_YAML, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    domains = list(data.get("domains") or [])

    out: list[str] = []
    seen: set[str] = set()
    per_domain_count: dict[str, int] = {}

    # 农业优先：slug 以 agri- 开头的领域先处理
    domains = sorted(domains, key=lambda d: (0 if str(d.get("slug", "")).startswith("agri-") else 1))

    for d in domains:
        slug = str(d.get("slug") or "unknown")
        if d.get("match_all"):
            per_domain_count[slug] = 0
            continue

        c = 0
        groups = d.get("keyword_groups")
        if isinstance(groups, list) and groups:
            cleaned_groups = [_clean_terms(g or []) for g in groups]
            cleaned_groups = [g for g in cleaned_groups if g]
            if cleaned_groups:
                for combo in itertools.product(*cleaned_groups):
                    q = " ".join(combo).strip()
                    if q and q not in seen:
                        seen.add(q)
                        out.append(q)
                        c += 1
                    if c >= max_combos_per_domain:
                        break
        else:
            kws = _clean_terms(d.get("keywords") or [])
            for q in kws:
                if q not in seen:
                    seen.add(q)
                    out.append(q)
                    c += 1
                if c >= max_combos_per_domain:
                    break
        per_domain_count[slug] = c
    return out, per_domain_count


def run_batches(
    *,
    base_url: str,
    themes: list[str],
    scope: str,
    pages: int,
    delay: float,
    batch_size: int,
    inner_chunk_size: int,
    max_units: int | None,
    dry_run_only: bool,
    skip_crawl: bool,
) -> int:
    base_url = base_url.rstrip("/")
    health = http_json("GET", f"{base_url}/api/health")
    log(f"服务健康检查通过: ok={health.get('ok')}")

    if not skip_crawl:
        log("先触发一轮全站采集 /api/admin/crawl ...")
        crawl_out = http_json("POST", f"{base_url}/api/admin/crawl", {})
        log(f"全站采集触发完成: {json.dumps(crawl_out, ensure_ascii=False)}")
    try:
        status = http_json("GET", f"{base_url}/api/admin/crawler-status")
        enabled_sites = [
            s.get("id")
            for s in list(status.get("sites") or [])
            if bool(s.get("enabled"))
        ]
        # 关键词检索实际写入站点是 ccgp-bxsearch（虚拟站点），这里同时打印全站采集站点清单
        log(f"本轮全站采集站点: {enabled_sites}")
        log("本轮关键词检索站点: ['ccgp-bxsearch']")
    except Exception as e:
        log(f"读取站点状态失败（不影响执行）: {e}")

    total = len(themes)
    batches = math.ceil(total / batch_size)
    log(f"主题总数={total}，批次数={batches}，每批={batch_size}，scope={scope}")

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
        log(f"[{i+1}/{batches}] dry-run 预演开始，chunk={len(chunk)}")
        dry = http_json("POST", f"{base_url}/api/admin/province-theme-matrix-run", payload, timeout=300)
        meta = dry.get("meta") or {}
        log(
            f"[{i+1}/{batches}] dry-run 完成: query_count={meta.get('query_count')} region_count={meta.get('region_count')}"
        )
        if dry_run_only:
            continue

        log(f"[{i+1}/{batches}] 正式执行开始（批内分片={inner_chunk_size}）")
        added = 0
        err_count = 0
        inner_chunks = math.ceil(len(chunk) / inner_chunk_size)
        for k in range(inner_chunks):
            sub = chunk[k * inner_chunk_size : (k + 1) * inner_chunk_size]
            sub_payload = {
                "themes": sub,
                "scope": scope,
                "max_units": max_units,
                "max_pages_per_query": pages,
                "delay_seconds": delay,
                "dry_run": False,
            }
            preview = " | ".join(sub[:3])
            if len(sub) > 3:
                preview += " | ..."
            log(
                f"[{i+1}/{batches}] [子任务 {k+1}/{inner_chunks}] 正在爬词: {preview}"
            )
            out = http_json(
                "POST",
                f"{base_url}/api/admin/province-theme-matrix-run",
                sub_payload,
                timeout=1800,
            )
            ingest = out.get("ingest") or {}
            sub_added = int(ingest.get("added") or 0)
            sub_err = len(list(ingest.get("errors") or []))
            added += sub_added
            err_count += sub_err
            log(
                f"[{i+1}/{batches}] [子任务 {k+1}/{inner_chunks}] 完成: added={sub_added}, errors={sub_err}"
            )
        total_added += added
        total_errors += err_count
        progress = ((i + 1) / batches) * 100
        log(
            f"[{i+1}/{batches}] 执行完成: added={added}, errors={err_count}, 总进度={progress:.1f}%"
        )
        if i + 1 < batches:
            time.sleep(1)

    log(f"全部批次完成: total_added={total_added}, total_error_items={total_errors}")
    return 0


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="从农业开始，按组间AND/组内OR规则执行全国主题组合抓取（带进度日志）"
    )
    p.add_argument("--base-url", default="http://127.0.0.1:8765")
    p.add_argument("--scope", default="mainland31", choices=["mainland31", "all34"])
    p.add_argument("--pages", type=int, default=1)
    p.add_argument("--delay", type=float, default=8.0)
    p.add_argument("--batch-size", type=int, default=80)
    p.add_argument("--inner-chunk-size", type=int, default=5, help="批次内分片大小；越小日志越细")
    p.add_argument("--max-units", type=int, default=None)
    p.add_argument("--dry-run-only", action="store_true")
    p.add_argument("--skip-crawl", action="store_true")
    p.add_argument("--max-combos-per-domain", type=int, default=5000)
    return p.parse_args()


def main() -> int:
    args = parse_args()
    themes, per_domain = build_themes_from_domains(
        max_combos_per_domain=max(1, args.max_combos_per_domain)
    )
    log(f"已按 domains.yaml 生成主题关键词 {len(themes)} 条（农业类型优先）")
    log(f"各类型生成量: {json.dumps(per_domain, ensure_ascii=False)}")
    return run_batches(
        base_url=args.base_url,
        themes=themes,
        scope=args.scope,
        pages=max(1, args.pages),
        delay=max(0.0, args.delay),
        batch_size=max(1, args.batch_size),
        inner_chunk_size=max(1, args.inner_chunk_size),
        max_units=args.max_units,
        dry_run_only=args.dry_run_only,
        skip_crawl=args.skip_crawl,
    )


if __name__ == "__main__":
    sys.exit(main())
