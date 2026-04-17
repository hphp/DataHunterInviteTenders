from pathlib import Path
from typing import Any

import yaml

from data_hunter.config import DOMAINS_YAML


def load_domains() -> list[dict[str, Any]]:
    if not DOMAINS_YAML.is_file():
        return []
    with open(DOMAINS_YAML, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return list(data.get("domains") or [])


def match_domain(text: str, keywords: list[str]) -> bool:
    if not text or not keywords:
        return False
    t = text.lower()
    for kw in keywords:
        if kw and kw.lower() in t:
            return True
    return False


def match_domain_entry(text: str, domain: dict[str, Any]) -> bool:
    """若 match_all 为真则不过滤；若配置了 keyword_groups，则每组至少命中一词（AND）；否则沿用 keywords 的 OR 逻辑。"""
    if domain.get("match_all"):
        return True
    groups = domain.get("keyword_groups")
    if groups:
        t = text.lower()
        for grp in groups:
            if not grp:
                return False
            if not any(kw and str(kw).lower() in t for kw in grp):
                return False
        return True
    return match_domain(text, list(domain.get("keywords") or []))


def match_any_hints(text: str, hints: list[str] | None) -> bool:
    """标题/摘要中出现任一提示词（用于「正文里才有医院」时的详情预拉取）。"""
    if not text or not hints:
        return False
    t = text.lower()
    return any(h and str(h).lower() in t for h in hints)


def hybrid_detail_tier(domain: dict[str, Any], tender: Any) -> int:
    """hybrid 扫描排序用：0=标题/摘要已命中第一组（最值得拉详情），1=hints 命中，2=其余。"""
    if not bool(domain.get("match_fetch_detail_if_group1")):
        return 0
    blob = tender_match_blob(tender.title, tender.summary, tender.raw_snippet)
    hints = list(domain.get("detail_fetch_if_hints") or [])
    if match_first_keyword_group(blob, domain):
        return 0
    if hints and match_any_hints(blob, hints):
        return 1
    return 2


def match_first_keyword_group(text: str, domain: dict[str, Any]) -> bool:
    """仅判断 keyword_groups 的第一组是否命中（用于先标题、再拉正文补充匹配）。"""
    groups = domain.get("keyword_groups")
    if not groups or not isinstance(groups, list) or not groups[0]:
        return False
    t = text.lower()
    grp = groups[0]
    return any(kw and str(kw).lower() in t for kw in grp)


def tender_match_blob(
    title: str,
    summary: str | None,
    raw_snippet: str | None,
    detail_text: str | None = None,
    detail_max: int = 0,
) -> str:
    parts = [title or "", summary or "", raw_snippet or ""]
    if detail_max > 0 and detail_text:
        parts.append(detail_text[:detail_max])
    return " ".join(parts)
