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

# 抽取用 LLM：auto 时优先 Minimax（OpenClaw auth 文件）→ OpenAI → openclaw CLI
EXTRACT_LLM_BACKEND = os.environ.get("EXTRACT_LLM_BACKEND", "auto").strip().lower()
MINIMAX_API_KEY = os.environ.get("MINIMAX_API_KEY", "").strip()
EXTRACT_MINIMAX_MODEL = os.environ.get("EXTRACT_MINIMAX_MODEL", "MiniMax-M2.5")
MINIMAX_API_URL = os.environ.get("MINIMAX_API_URL", "https://api.minimax.io/anthropic/v1/messages")
OPENCLAW_AUTH_PROFILES = Path(
    os.environ.get(
        "OPENCLAW_AUTH_PROFILES",
        str(Path.home() / ".openclaw/agents/main/agent/auth-profiles.json"),
    )
)
OPENCLAW_AGENT = os.environ.get("OPENCLAW_AGENT", "main")
EXTRACT_OPENCLAW_TIMEOUT = float(os.environ.get("EXTRACT_OPENCLAW_TIMEOUT", "120"))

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

# 领域匹配：扫描最近 N 条；单次 API 最多深度处理（详情+抽取）条数，避免超时导致页面无表
DOMAIN_MATCH_SCAN_LIMIT = int(os.environ.get("DOMAIN_MATCH_SCAN_LIMIT", "20000"))
DOMAIN_TENDER_ENRICH_CAP = int(os.environ.get("DOMAIN_TENDER_ENRICH_CAP", "200"))
# 单次领域表格请求内最多拉取详情页次数；过大易超时，过小易漏命中；可配合 hybrid 排序优先试高价值行
DOMAIN_DETAIL_HYBRID_CAP = int(os.environ.get("DOMAIN_DETAIL_HYBRID_CAP", "160"))
