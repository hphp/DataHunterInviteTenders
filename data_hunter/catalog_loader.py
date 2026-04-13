from __future__ import annotations

from typing import Any

import yaml

from data_hunter.config import PROVINCIAL_ZFCG_CATALOG


def load_provincial_zfcg_catalog() -> dict[str, Any]:
    if not PROVINCIAL_ZFCG_CATALOG.is_file():
        return {}
    with open(PROVINCIAL_ZFCG_CATALOG, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}
