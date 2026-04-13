from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass
class CrawlItem:
    title: str
    url: str
    published_at: datetime | None
    raw_snippet: str | None
