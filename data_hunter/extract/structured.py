from __future__ import annotations

import json
import logging
import re
from typing import Any

from data_hunter.config import EXTRACT_MODEL, OPENAI_API_KEY, OPENAI_BASE_URL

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


def _extract_budget_line(text: str) -> str:
    if not text:
        return "—"

    def norm_num(s: str) -> str:
        return re.sub(r"\s+", "", s.replace("，", "").replace(",", ""))

    m = re.search(r"预算(?:金额|价|控制价)?[：:\s]*([\d,，.\s]+)\s*(万元|万|元)", text)
    if m:
        return f"{norm_num(m.group(1))} {m.group(2)}"
    m = re.search(r"最高限价[：:\s]*([\d,，.\s]+)\s*(万元|万|元)?", text)
    if m:
        u = m.group(2) or "万元"
        return f"{norm_num(m.group(1))} {u}"
    m = re.search(r"([\d,，.]+)\s*万元人民币", text)
    if m:
        return f"{norm_num(m.group(1))} 万元"
    m = re.search(r"￥\s*([\d,，.]+)", text)
    if m:
        return f"{norm_num(m.group(1))} 元"
    m = re.search(r"([\d,，.]+)\s*万元", text)
    if m:
        return f"{norm_num(m.group(1))} 万元"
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
        goal = (summary or raw or detail or "—")[:500]

    scene = _segment_after_labels(text, ("实施地点", "交货地点", "服务地点", "建设地点", "项目地点", "适用范围"))
    hard = _segment_after_labels(text, ("技术要求", "技术规格", "实质性要求", "核心产品", "关键技术指标"))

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
        max_len=500,
    )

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


async def extract_tender_fields(
    title: str,
    summary: str | None,
    raw: str | None,
    *,
    detail_text: str | None = None,
) -> dict[str, str]:
    body = detail_text

    if not OPENAI_API_KEY:
        return _fallback_extract(title, summary, raw, body)

    blob = "\n\n".join(x for x in [title, summary or "", raw or "", body or ""] if x)
    try:
        from openai import AsyncOpenAI

        client = AsyncOpenAI(api_key=OPENAI_API_KEY, base_url=OPENAI_BASE_URL)
        user_content = (
            f"标题：{title}\n\n列表摘要：\n{summary or raw or '无'}\n\n"
            f"正文摘录（若有）：\n{(body or '')[:12000]}\n\n"
            "请依据政府采购/工程招标文书填写。预算金额请提取数字与单位；"
            "项目目标写采购目的与交付物；场景写地点/环境；难点写技术或服务难点；"
            "资质要求写对供应商的证书与业绩要求；关键时间点写开标/截止/公示等；所需资料写投标需递交的材料。"
            "信息缺失则填「—」。"
        )
        resp = await client.chat.completions.create(
            model=EXTRACT_MODEL,
            temperature=0.2,
            response_format={"type": "json_object"},
            messages=[
                {
                    "role": "system",
                    "content": (
                        "你是招标信息结构化助手。只输出 JSON 对象，键必须为："
                        + "、".join(FIELD_KEYS)
                        + "。值用简洁中文，可分点。"
                    ),
                },
                {"role": "user", "content": user_content},
            ],
        )
        raw_json = resp.choices[0].message.content or "{}"
        data = json.loads(raw_json)
        out: dict[str, str] = {}
        for k in FIELD_KEYS:
            v = data.get(k)
            out[k] = str(v).strip() if v is not None else "—"
        return out
    except Exception as e:
        logger.warning("llm extract failed: %s", e)
        return _fallback_extract(title, summary, raw, body)


def extracted_incomplete(ex: dict[str, Any] | None) -> bool:
    if not ex:
        return True
    return any(k not in ex for k in FIELD_KEYS)


def row_to_table_row(tender_id: int, title: str, url: str, extracted: dict[str, Any] | None) -> dict[str, Any]:
    ex = extracted or {}
    row: dict[str, Any] = {"id": tender_id, "标题": title, "链接": url}
    for k in FIELD_KEYS:
        row[k] = ex.get(k, "—")
    return row


def budget_amount_sort_key(row: dict[str, Any]) -> float:
    """用于按预算降序：解析「预算金额」列，统一为万元数值；无有效数字则视为负无穷（排最后）。"""
    s = str(row.get("预算金额") or "").strip()
    if not s or s == "—":
        return float("-inf")
    num_m = re.search(r"([\d.]+)", s.replace("，", "").replace(",", ""))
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
