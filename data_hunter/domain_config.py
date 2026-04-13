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
