"""从 spot_check.yaml 加载用于验收采集结果的详情页 URL。"""

from __future__ import annotations

import yaml

from data_hunter.config import SPOT_CHECK_YAML


def load_spot_checks() -> list[dict]:
    if not SPOT_CHECK_YAML.is_file():
        return []
    with open(SPOT_CHECK_YAML, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    raw = data.get("urls") or []
    out: list[dict] = []
    for item in raw:
        if isinstance(item, str):
            out.append({"url": item.strip(), "note": None})
        elif isinstance(item, dict) and item.get("url"):
            out.append({"url": str(item["url"]).strip(), "note": item.get("note")})
    return out


def url_match_variants(url: str) -> list[str]:
    u = url.strip()
    if not u:
        return []
    s = {u}
    if u.endswith("/"):
        s.add(u.rstrip("/"))
    else:
        s.add(u + "/")
    return list(s)
