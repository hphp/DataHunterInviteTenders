import re
from datetime import datetime, timezone


def parse_datetime_flexible(s: str | None) -> datetime | None:
    if not s:
        return None
    s = re.sub(r"[年月/]", "-", s.strip())
    s = s.replace("日", "").replace(".", "-")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        for n in (19, 16, 10):
            if len(s) >= n:
                try:
                    return datetime.strptime(s[:n], fmt).replace(tzinfo=timezone.utc)
                except ValueError:
                    continue
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", s[:10])
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return datetime(y, mo, d, tzinfo=timezone.utc)
        except ValueError:
            pass
    return None


def extract_ccgp_datetime(text: str) -> datetime | None:
    m = re.search(r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?)", text)
    if m:
        return parse_datetime_flexible(m.group(1))
    m2 = re.search(r"(\d{4}-\d{2}-\d{2})", text)
    if m2:
        return parse_datetime_flexible(m2.group(1))
    return None
