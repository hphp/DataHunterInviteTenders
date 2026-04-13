from __future__ import annotations

import json
import logging
import re
from typing import TYPE_CHECKING, Any

from data_hunter.domain_config import tender_match_blob
from data_hunter.extract.llm_client import extract_llm_json_string, llm_extract_available, strip_json_fence

if TYPE_CHECKING:
    from data_hunter.database import TenderRecord

logger = logging.getLogger(__name__)

FIELD_KEYS = [
    "标的",
    "预算金额",
    "项目目标",
    "场景",
    "难点",
    "资质要求",
    "关键时间点",
    "所需资料",
]

# extracted 键 → TenderRecord 列（同步落库）
STRUCTURED_FIELD_TO_COLUMN: dict[str, str] = {
    "标的": "st_subject",
    "预算金额": "st_budget",
    "项目目标": "st_goal",
    "场景": "st_scene",
    "难点": "st_difficulty",
    "资质要求": "st_qualification",
    "关键时间点": "st_timeline",
    "所需资料": "st_materials",
}

# 资质条款常极长；入库与展示仅用简要概括（字数上限，非全文）
QUALIFICATION_BRIEF_MAX_CHARS = 360

_QUAL_SECTION_LABELS = (
    "申请人的资格要求",
    "申请人资格要求",
    "供应商资格要求",
    "资格要求",
    "供应商资格",
    "投标人资格",
    "申请人的资格",
    "特定资格要求",
    "特定资格",
    "政府采购法",
    "资格条件",
)
_QUAL_SECTION_END_MARKERS = (
    "\n获取招标文件",
    "\n三、获取",
    "\n三、",
    "\n四、提交",
    "\n四、",
    "\n五、",
    "\n六、",
    "\n#### 三",
    "\n## 三",
    "\n**三、",
)


def _brief_qualification_text(s: str, max_chars: int = QUALIFICATION_BRIEF_MAX_CHARS) -> str:
    """将资质相关长文压成简短可读的概括（不二次调用模型）。"""
    if not s or (isinstance(s, str) and not s.strip()) or s == "—":
        return "—"
    t = re.sub(r"\s+", " ", s.strip())
    if len(t) <= max_chars:
        return t
    cut = t[: max_chars]
    for sep in ("。", "；", ";", ". "):
        i = cut.rfind(sep)
        if i >= max_chars // 3:
            return cut[: i + 1].strip() + "…"
    return cut.rstrip() + "…"


def _extract_qualification_block(text: str, block_max: int = 2800) -> str:
    """从正文中截取「资格/申请人」章节主体，供再概括为 brief。"""
    if not text:
        return ""
    for lab in _QUAL_SECTION_LABELS:
        idx = text.find(lab)
        if idx == -1:
            continue
        start = idx + len(lab)
        rest = text[start:].lstrip()
        if rest.startswith("：") or rest.startswith(":"):
            rest = rest[1:].lstrip()
        end = min(len(rest), block_max)
        for marker in _QUAL_SECTION_END_MARKERS:
            p = rest.find(marker)
            if p != -1 and p < end:
                end = p
        block = rest[:end].strip()
        if len(block) > 20:
            return block
    return ""


def _norm_money_num(s: str) -> str:
    return re.sub(r"\s+", "", s.replace("，", "").replace(",", "").replace("．", "."))


def _extract_budget_comprehensive(text: str) -> str:
    """多阶段解析预算/限价/控制价（万元、元、￥），覆盖警采/政采常见版式。"""
    if not text or not text.strip():
        return "—"

    def norm_num(s: str) -> str:
        return _norm_money_num(s)

    def try_match(pat: str, default_unit: str) -> str | None:
        m = re.search(pat, text, re.DOTALL)
        if not m:
            return None
        num = norm_num(m.group(1))
        if not num or not re.search(r"\d", num):
            return None
        u = ""
        if len(m.groups()) >= 2 and m.group(2):
            u = str(m.group(2)).strip()
        if not u:
            u = default_unit
        return f"{num} {u}"

    for pat, du in (
        (r"预算(?:金额|价|控制价|总额)?[：:\s]*￥?\s*([\d,，.\s]+)\s*(万元|万|元)?", "万元"),
        (r"合同包预算金额[：:\s]*([\d,，.\s]+)\s*(万元|万|元)?", "万元"),
        (r"采购预算[：:\s]*([\d,，.\s]+)\s*(万元|万|元)?", "万元"),
        (r"项目预算[：:\s]*([\d,，.\s]+)\s*(万元|万|元)?", "万元"),
        (r"最高(?:投标)?限价[：:\s]*￥?\s*([\d,，.\s]+)\s*(万元|万|元)?", "万元"),
        (r"最高限价[（(]?[^）)]*[）)]?[：:\s]*￥?\s*([\d,，.\s]+)\s*(万元|万|元)?", "万元"),
        (r"控制价[（(]?元[）)]?[：:\s]*([\d,，.\s]+)", "元"),
        (r"拦标价[：:\s]*([\d,，.\s]+)\s*(万元|万|元)?", "万元"),
        (r"品目预算(?:\(元\))?[：:\s]*([\d,，.\s]+)", "元"),
        (r"估算(?:金额|投资)?[：:\s]*([\d,，.\s]+)\s*(万元|万|元)?", "万元"),
        (r"概算[：:\s]*([\d,，.\s]+)\s*(万元|万|元)?", "万元"),
        (r"[￥¥]\s*([\d,，.\s]+)\s*(万元|万|元)?", "元"),
        (r"([\d,，.\s]+)\s*万元人民币", "万元"),
        (r"([\d,，.\s]+)\s*万元(?!\s*平方米)", "万元"),
    ):
        got = try_match(pat, du)
        if got:
            return got

    m = re.search(r"￥\s*([\d,，.]+)", text)
    if m:
        return f"{norm_num(m.group(1))} 元"

    for line in text.splitlines():
        s = line.strip()
        if len(s) > 220:
            continue
        if not re.search(r"预算|限价|控制价|拦标|投标价|采购金额|合同价|总金额|成交金额|投资额", s):
            continue
        m = re.search(r"￥?\s*([\d,，.\s]+)\s*(万元|万|元)", s)
        if m:
            return f"{norm_num(m.group(1))} {m.group(2).strip()}"

    wan_vals: list[tuple[float, str]] = []
    for m in re.finditer(r"([\d,，]+(?:\.\d+)?)\s*万元", text):
        try:
            v = float(norm_num(m.group(1)))
        except ValueError:
            continue
        if 0.0001 <= v <= 1e9:
            wan_vals.append((v, norm_num(m.group(1))))
    if wan_vals:
        _v, raw = max(wan_vals, key=lambda x: x[0])
        return f"{raw} 万元"

    yuan_vals: list[tuple[float, str]] = []
    for m in re.finditer(r"([\d,，]+(?:\.\d+)?)\s*元(?!\s*[/每])", text):
        raw = norm_num(m.group(1))
        try:
            v = float(raw)
        except ValueError:
            continue
        if 1000.0 <= v <= 1e14:
            yuan_vals.append((v, raw))
    if yuan_vals:
        _v, raw = max(yuan_vals, key=lambda x: x[0])
        return f"{raw} 元"

    return "—"


def _extract_budget_line(text: str) -> str:
    return _extract_budget_comprehensive(text)


def _snippet_after_keyword(text: str, keywords: tuple[str, ...], max_len: int = 600) -> str:
    """政采正文常见「关键词：段落」；取首段直至空行或下一章节标题。"""
    if not text:
        return ""
    for kw in keywords:
        i = text.find(kw)
        if i == -1:
            continue
        start = i + len(kw)
        if start < len(text) and text[start] in "：:":
            start += 1
        chunk = text[start:].lstrip()
        for stop in ("\n\n", "\n一、", "\n二、", "\n三、", "\n####", "\n## "):
            p = chunk.find(stop)
            if p != -1 and p > 40:
                chunk = chunk[:p]
                break
        chunk = re.sub(r"\s+", " ", chunk).strip()
        if len(chunk) > 20:
            return chunk[:max_len]
    return ""


def _extract_scene_combined(text: str) -> str:
    one = _segment_after_labels(
        text,
        ("实施地点", "交货地点", "服务地点", "建设地点", "项目地点", "交付地点", "履约地点", "适用范围"),
        max_len=400,
    )
    if one != "—":
        return one
    block = _snippet_after_keyword(
        text,
        ("行政区域", "采购人地址", "采购人信息", "采购人名称", "开标地点"),
        max_len=500,
    )
    if block:
        return block
    m = re.search(r"行政区域[：:\s]*([^\n]+)", text)
    if m and len(m.group(1).strip()) > 5:
        return m.group(1).strip()[:500]
    return "—"


def _extract_hardship_combined(text: str) -> str:
    one = _segment_after_labels(
        text,
        (
            "技术要求",
            "技术规格",
            "实质性要求",
            "核心产品",
            "关键技术指标",
            "技术参数",
            "服务要求",
            "商务要求",
        ),
        max_len=500,
    )
    if one != "—":
        return one
    block = _snippet_after_keyword(
        text,
        ("采购需求", "项目概况", "服务标准", "质量标准", "验收标准"),
        max_len=600,
    )
    if block:
        return block
    return "—"


def _segment_after_labels(text: str, labels: tuple[str, ...], max_len: int = 400) -> str:
    for lab in labels:
        m = re.search(rf"{re.escape(lab)}[：:\s]*([^\n]+)", text)
        if m:
            s = m.group(1).strip()
            if len(s) > 15:
                return s[:max_len]
    return "—"


def _fallback_extract(title: str, summary: str | None, raw: str | None, detail: str | None) -> dict[str, str]:
    text = "\n\n".join(x for x in [title, summary or "", raw or "", detail or ""] if x)
    dates = re.findall(r"\d{4}[-年/]\d{1,2}[-月/]\d{1,2}(?:\s+\d{1,2}:\d{2})?", text)
    time_str = "；".join(dates[:8]) if dates else "—"
    budget = _extract_budget_line(text)

    goal = _segment_after_labels(
        text,
        ("采购需求", "项目概况", "项目内容", "建设内容", "服务范围", "采购范围", "合同履行期限", "简要规格描述"),
    )
    if goal == "—":
        g2 = _snippet_after_keyword(text, ("项目概况", "一、项目基本情况", "一、招标内容"), max_len=700)
        goal = g2 if g2 else (summary or raw or detail or "—")[:500]

    scene = _extract_scene_combined(text)
    hard = _extract_hardship_combined(text)

    qual_block = _extract_qualification_block(text)
    if qual_block:
        qual = _brief_qualification_text(qual_block)
    else:
        qual = _segment_after_labels(
            text,
            (
                "资格要求",
                "供应商资格",
                "投标人资格",
                "申请人的资格",
                "特定资格",
                "政府采购法",
                "资格条件",
            ),
            max_len=800,
        )
        qual = _brief_qualification_text(qual if qual != "—" else "")

    materials = _segment_after_labels(
        text,
        ("获取招标文件", "领取招标文件", "获取采购文件", "报名", "须提交", "应提交", "响应文件"),
        max_len=400,
    )

    return {
        "标的": title[:200] if title else "—",
        "预算金额": budget,
        "项目目标": goal,
        "场景": scene,
        "难点": hard if hard != "—" else "—",
        "资质要求": qual,
        "关键时间点": time_str,
        "所需资料": materials if materials != "—" else "—",
    }


def ensure_all_field_keys(ex: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for k in FIELD_KEYS:
        v = ex.get(k)
        s = str(v).strip() if v is not None else ""
        out[k] = s if s else "—"
    return out


def merge_extracted_fill_gaps(primary: dict[str, str], secondary: dict[str, str]) -> dict[str, str]:
    """LLM 输出为空时，用规则/爬虫分析结果补齐（尤其预算金额、场景、难点）。"""
    out = dict(primary)
    for k in FIELD_KEYS:
        pv = str(out.get(k, "—")).strip()
        if pv in ("", "—"):
            sv = str(secondary.get(k, "—")).strip()
            if sv and sv != "—":
                out[k] = sv
    return out


def sync_structured_columns_to_tender(t: "TenderRecord", ex: dict[str, str] | None) -> None:
    """将结构化字段写入 tenders 表对应列，与 extracted JSON 一致。"""
    if ex is None:
        return
    fixed = ensure_all_field_keys(ex)
    for field, col in STRUCTURED_FIELD_TO_COLUMN.items():
        setattr(t, col, fixed.get(field, "—"))


def refine_tender_budget_if_missing(t: "TenderRecord") -> bool:
    """详情已拉取但预算仍为空时，用全文规则再算并写回 extracted + st_budget。"""
    blob = tender_match_blob(t.title, t.summary, t.raw_snippet, t.detail_text, 20000)
    b = _extract_budget_comprehensive(blob)
    if b == "—":
        return False
    ex = ensure_all_field_keys(t.extracted or {})
    if str(ex.get("预算金额", "—")).strip() not in ("", "—"):
        return False
    ex["预算金额"] = b
    t.extracted = ex
    sync_structured_columns_to_tender(t, ex)
    return True


async def extract_tender_fields(
    title: str,
    summary: str | None,
    raw: str | None,
    *,
    detail_text: str | None = None,
) -> dict[str, str]:
    body = detail_text
    rule = _fallback_extract(title, summary, raw, body)

    if not llm_extract_available():
        return ensure_all_field_keys(rule)

    try:
        system_msg = (
            "你是招标信息结构化助手。只输出 JSON 对象，键必须为："
            + "、".join(FIELD_KEYS)
            + "。值用简洁中文，可分点；其中「资质要求」必须是短摘要（约三百字内），勿输出长文。"
        )
        user_content = (
            f"标题：{title}\n\n列表摘要：\n{summary or raw or '无'}\n\n"
            f"正文摘录（若有）：\n{(body or '')[:12000]}\n\n"
            "请依据政府采购/工程招标文书填写。"
            "「预算金额」「场景」「难点」为必填项：若正文中有任何金额、地点/区域、技术或服务要求，必须提取出来，勿轻易填「—」。"
            "预算金额请提取数字与单位；场景写采购/实施/交付/行政区域等地点与环境；难点写技术难点、服务难点或商务关键约束；"
            "项目目标写采购目的与交付物；"
            f"资质要求：仅写简要概括（约 300 字以内、可分条），概括证书/业绩/中小企业等政策资格等要点，禁止大段复制原文；"
            "关键时间点写开标/截止/公示等；所需资料写投标需递交的材料。"
            "信息缺失则填「—」。"
            "务必只输出合法 JSON，不要其它说明文字。"
        )
        raw_json = await extract_llm_json_string(system_msg, user_content, temperature=0.2)
        raw_json = strip_json_fence(raw_json) or "{}"
        data = json.loads(raw_json)
        out: dict[str, str] = {}
        for k in FIELD_KEYS:
            v = data.get(k)
            out[k] = str(v).strip() if v is not None else "—"
        out = merge_extracted_fill_gaps(out, rule)
        out["资质要求"] = _brief_qualification_text(out.get("资质要求") or "")
        full_text = "\n\n".join(x for x in [title, summary or "", raw or "", body or ""] if x)
        if str(out.get("预算金额", "—")).strip() in ("", "—"):
            fb = _extract_budget_comprehensive(full_text)
            if fb != "—":
                out["预算金额"] = fb
        return ensure_all_field_keys(out)
    except Exception as e:
        logger.warning("llm extract failed: %s", e)
        return ensure_all_field_keys(rule)


def extracted_incomplete(ex: dict[str, Any] | None) -> bool:
    if not ex:
        return True
    if any(k not in ex for k in FIELD_KEYS):
        return True
    # 历史数据可能存了全文资质，触发重抽以写入简要概括
    q = ex.get("资质要求")
    if isinstance(q, str) and len(q.strip()) > QUALIFICATION_BRIEF_MAX_CHARS + 80:
        return True
    return False


def row_to_table_row(
    tender_id: int,
    title: str,
    url: str,
    extracted: dict[str, Any] | None,
    *,
    tender: "TenderRecord | None" = None,
) -> dict[str, Any]:
    ex = ensure_all_field_keys(extracted or {})
    if tender is not None:
        if ex.get("预算金额", "—") == "—":
            blob = tender_match_blob(
                tender.title, tender.summary, tender.raw_snippet, tender.detail_text, 20000
            )
            b = _extract_budget_comprehensive(blob)
            if b != "—":
                ex["预算金额"] = b
        for field, col in STRUCTURED_FIELD_TO_COLUMN.items():
            if ex.get(field, "—") == "—":
                cv = getattr(tender, col, None)
                if cv and str(cv).strip() not in ("", "—"):
                    ex[field] = str(cv).strip()
    # 预算金额紧跟链接后展示，便于扫价
    row: dict[str, Any] = {
        "id": tender_id,
        "标题": title,
        "链接": url,
        "预算金额": ex.get("预算金额", "—"),
    }
    for k in FIELD_KEYS:
        if k == "预算金额":
            continue
        row[k] = ex.get(k, "—")
    return row


def budget_amount_sort_key(row: dict[str, Any]) -> float:
    """用于按预算降序：解析「预算金额」列，统一为万元数值；无有效数字则视为负无穷（排最后）。"""
    s = str(row.get("预算金额") or "").strip()
    if not s or s == "—":
        return float("-inf")
    s = _norm_money_num(s)
    num_m = re.search(r"([\d.]+)", s)
    if not num_m:
        return float("-inf")
    try:
        val = float(num_m.group(1))
    except ValueError:
        return float("-inf")
    if "元" in s and "万" not in s:
        return val / 10000.0
    return val


def sort_rows_by_budget_desc(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows, key=budget_amount_sort_key, reverse=True)
