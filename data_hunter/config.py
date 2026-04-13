import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
DB_PATH = DATA_DIR / "hunter.db"
SITES_YAML = Path(__file__).resolve().parent / "sites.yaml"
DOMAINS_YAML = Path(__file__).resolve().parent / "domains.yaml"
PROVINCIAL_ZFCG_CATALOG = Path(__file__).resolve().parent / "provincial_zfcg_catalog.yaml"
KEYWORD_SEARCH_YAML = Path(__file__).resolve().parent / "keyword_search.yaml"
SPOT_CHECK_YAML = Path(__file__).resolve().parent / "spot_check.yaml"

DATA_DIR.mkdir(parents=True, exist_ok=True)

OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
OPENAI_BASE_URL = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
EXTRACT_MODEL = os.environ.get("EXTRACT_MODEL", "gpt-4o-mini")

CRAWL_INTERVAL_MINUTES = int(os.environ.get("CRAWL_INTERVAL_MINUTES", "60"))
CRAWL_DELAY_SECONDS = float(os.environ.get("CRAWL_DELAY_SECONDS", "1.5"))
SEARCH_INGEST_INTERVAL_MINUTES = int(os.environ.get("SEARCH_INGEST_INTERVAL_MINUTES", "360"))
HTTP_TIMEOUT = float(os.environ.get("HTTP_TIMEOUT", "45"))

# 夜间批量：全站采集 + bxsearch（合并 night.extra_queries，偏重农业具身/医疗/公安）
NIGHT_JOB_ENABLED = os.environ.get("NIGHT_JOB_ENABLED", "true").lower() in ("1", "true", "yes", "on")
# 逗号分隔多时刻，如 "2,4" 表示每天凌晨 2 点与 4 点（服务器时区见 SCHEDULER_TZ）
NIGHT_CRON_HOURS = os.environ.get("NIGHT_CRON_HOURS", "2").strip()
NIGHT_CRON_MINUTE = int(os.environ.get("NIGHT_CRON_MINUTE", "30"))
SCHEDULER_TZ = os.environ.get("SCHEDULER_TZ", "Asia/Shanghai")

USER_AGENT = os.environ.get(
    "HTTP_USER_AGENT",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
)
