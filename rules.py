"""
化学品 SDS 合规确定性规则引擎与 6 态独立审核状态机。
核心架构保证：
1. 严格三元归因隔离：
   - hard_errors               : 仅限经原文核实（或原文与模型均缺失）的供应商文档真实违规；
   - extraction_anomalies      : 模型漏提/错提/单位未换算/跨节串台/幻觉，绝不归责供应商；
   - insufficient_data_reasons : 原文真实缺失必要信息，绝不默认通过；
   - SYSTEM_ERROR              : 目录未加载/上游报错/JSON解析或顶层结构失败，保留部分原文发现且绝不归责供应商。
2. 数据库覆盖状态显式分级：
   明确区分 命中满足 / 命中不满足 / 条件未决 / 已查合法CAS未列名 / 无CAS未核验 / 商业保密，
   禁止将未知状态自动解释为安全通过。
3. 兼容旧版 Dify 工作流：
   保留 V1 全部核心字段名，risk_level 保持在 HIGH/MEDIUM/LOW 三值集合内，防止旧版打包飞书卡片
   将 SYSTEM_ERROR / EXTRACTION_FAILED / INSUFFICIENT_DATA 误落入默认红牌退回分支；
   同时通过 audit_status 与 v2_risk_level 完整输出 6 态精确状态供 /finalize 使用。
"""
import json
import re
import unicodedata
from datetime import date

from catalog_matcher import (
    catalog_snapshot_error,
    is_cbi_text,
    match_component_to_catalog,
    normalize_and_validate_cas,
    parse_concentration_interval,
)
from raw_text_verifier import (
    FLASH_LABEL_RE,
    cross_verify_extraction,
    extract_sec9_bound_property,
    extract_phone_candidates as _extract_phone_candidates,
    normalize_raw_text,
    parse_sections_from_raw_text,
    scan_deprecated_standards,
)
from regulation_registry import get_regulation_refs

PLACEHOLDER_TEXTS = {
    "", "无", "无资料", "无数据", "未知", "不适用", "暂无", "空白", "未填", "未提供", "待补充",
    "n/a", "na", "none", "null", "nil", "unknown", "placeholder", "-", "—", "－", "--", "/", "tbd",
}

DIESEL_EXCLUDE_WORDS = (
    "柴油机油", "机油", "润滑油", "润滑脂", "添加剂", "尾气处理液", "车用尿素", "清洗剂",
    "engine oil", "motor oil", "lubricant", "grease", "additive", "exhaust fluid", "def",
)

SOLVENT_PRODUCT_KEYWORDS = (
    "油漆", "涂料", "清漆", "底漆", "面漆", "稀释剂", "稀料", "天那水", "合成树脂", "树脂",
    "胶粘剂", "胶黏剂", "粘合剂", "黏合剂", "胶水", "油墨", "光油", "固化剂", "清洗剂",
    "paint", "coating", "varnish", "lacquer", "primer", "thinner", "resin", "adhesive", "glue", "ink",
)

SOLID_STATE_KEYWORDS = ("固体", "粉末", "粉状", "晶体", "结晶", "颗粒", "块状", "片状", "膏状", "蜡状", "solid", "powder", "crystal", "crystalline", "granule")
LIQUID_STATE_KEYWORDS = ("液体", "液态", "粘稠液", "黏稠液", "溶液", "乳液", "悬浮液", "liquid", "solution", "emulsion")
GAS_STATE_KEYWORDS = ("气体", "气态", "压缩气体", "液化气体", "气溶胶", "gas", "aerosol")

STATUS_CN_MAP = {
    "REJECT_NONCOMPLIANT": "明确不合格（退回供应商整改）",
    "EXTRACTION_FAILED": "模型抽取异常/漏提（非供应商违规，需复核或重抽）",
    "INSUFFICIENT_DATA": "原文资料不足（无法判断，禁止默认放行）",
    "MANUAL_REVIEW_REQUIRED": "存在风险/待核验（转人工复核）",
    "PRECHECK_PASSED": "必要检查已完成（初审通过）",
    "SYSTEM_ERROR": "系统执行异常（非供应商责任）",
}

# These findings remain visible in reports but do not, by themselves, prove a
# supplier defect or an unresolved data dependency. Other findings still block
# automated passage.
ADVISORY_WARNING_MARKERS = (
    "【旧法规/旧标准】",
    "【版本时效提醒（企业内控建议）】",
    "【日期格式复核】",
    "【NRCC专线代理核查】",
    "【闪点测试方法未注明】",
    "【部分组分缺浓度（数据质量规则）】",
)


def blocking_warning_items(warnings: list[str] | None) -> list[str]:
    """Return findings that still prevent an automatic pass."""
    return [
        item for item in (warnings or [])
        if not any(str(item).startswith(marker) for marker in ADVISORY_WARNING_MARKERS)
    ]


def is_placeholder_text(val) -> bool:
    if val is None or isinstance(val, bool):
        return True
    s = unicodedata.normalize("NFKC", str(val)).strip().lower()
    return s in PLACEHOLDER_TEXTS


def safe_float(val) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        s = unicodedata.normalize("NFKC", val).strip()
        m = re.fullmatch(r"[+-]?\d+(?:\.\d+)?", s)
        if m:
            return float(m.group(0))
    return None


def safe_int_category(val) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float) and val.is_integer():
        return int(val)
    if isinstance(val, str):
        s = unicodedata.normalize("NFKC", val).strip()
        m = re.fullmatch(r"(?:类别|category|cat\.?)?\s*([1-4])\s*", s, re.I)
        if m:
            return int(m.group(1))
    return None


def validate_and_normalize_schema(data: dict) -> tuple[dict, list[str]]:
    """严格校验并清洗抽取 JSON 的顶层与嵌套字段类型。"""
    schema_errors: list[str] = []
    norm: dict = {}

    def _expect_str_or_none(key: str):
        v = data.get(key)
        if v is None:
            return None
        if isinstance(v, (str, int, float)) and not isinstance(v, bool):
            return str(v).strip()
        schema_errors.append(f"字段 {key} 类型异常：期望字符串或 null，实际为 {type(v).__name__}")
        return None

    def _expect_dict(key: str) -> dict:
        v = data.get(key)
        if v is None:
            return {}
        if isinstance(v, dict):
            return v
        schema_errors.append(f"字段 {key} 类型异常：期望对象(dict)，实际为 {type(v).__name__}")
        return {}

    def _expect_list(key: str) -> list:
        v = data.get(key)
        if v is None:
            return []
        if isinstance(v, list):
            return v
        schema_errors.append(f"字段 {key} 类型异常：期望数组(list)，实际为 {type(v).__name__}")
        return []

    norm["product_name_cn"] = _expect_str_or_none("product_name_cn")
    norm["supplier_name"] = _expect_str_or_none("supplier_name")
    norm["intended_use"] = _expect_str_or_none("intended_use")
    norm["emergency_phone_raw"] = _expect_str_or_none("emergency_phone_raw")
    norm["revision_date"] = _expect_str_or_none("revision_date")
    norm["issue_date"] = _expect_str_or_none("issue_date")
    norm["print_date"] = _expect_str_or_none("print_date")
    norm["regulation_info_raw"] = _expect_str_or_none("regulation_info_raw")

    is_mix = data.get("is_mixture")
    if is_mix is None or isinstance(is_mix, bool):
        norm["is_mixture"] = is_mix
    else:
        schema_errors.append(f"字段 is_mixture 类型异常：期望布尔值或 null，实际为 {type(is_mix).__name__}")
        norm["is_mixture"] = None

    raw_cited = _expect_list("cited_standards")
    norm["cited_standards"] = [str(x).strip() for x in raw_cited if isinstance(x, str) and x.strip()]

    for sec_key in ("sections_present", "empty_sections"):
        raw_secs = _expect_list(sec_key)
        parsed_secs = []
        for x in raw_secs:
            if isinstance(x, int) and not isinstance(x, bool) and 1 <= x <= 16:
                parsed_secs.append(x)
            elif isinstance(x, str) and x.strip().isdigit() and 1 <= int(x.strip()) <= 16:
                parsed_secs.append(int(x.strip()))
            else:
                schema_errors.append(f"字段 {sec_key} 包含非法章节号元素: {x!r}")
        norm[sec_key] = parsed_secs

    raw_comps = data.get("components")
    norm_comps = []
    if raw_comps is None:
        pass
    elif not isinstance(raw_comps, list):
        schema_errors.append(f"字段 components 类型异常：期望数组(list)，实际为 {type(raw_comps).__name__}")
    else:
        for idx, item in enumerate(raw_comps):
            if not isinstance(item, dict):
                schema_errors.append(f"components[{idx}] 类型异常：期望对象(dict)，实际为 {type(item).__name__}")
                continue
            if not any(item.get(k) is not None and str(item.get(k)).strip() != "" for k in ("name", "cas_no", "concentration_raw", "concentration_min", "concentration_max")):
                schema_errors.append(f"components[{idx}] 为空对象，缺少名称、CAS 与浓度信息")
                continue
            c_min_raw = item.get("concentration_min")
            c_max_raw = item.get("concentration_max")
            c_min = safe_float(c_min_raw)
            c_max = safe_float(c_max_raw)
            if c_min_raw is not None and c_min is None:
                schema_errors.append(f"components[{idx}].concentration_min 数值格式异常: {c_min_raw!r}")
            if c_max_raw is not None and c_max is None:
                schema_errors.append(f"components[{idx}].concentration_max 数值格式异常: {c_max_raw!r}")
            norm_comps.append({
                "name": str(item.get("name")).strip() if isinstance(item.get("name"), str) else "",
                "cas_no": str(item.get("cas_no")).strip() if isinstance(item.get("cas_no"), (str, int)) and not isinstance(item.get("cas_no"), bool) else "",
                "concentration_raw": str(item.get("concentration_raw")).strip() if item.get("concentration_raw") is not None else "",
                "concentration_min": c_min,
                "concentration_max": c_max,
            })
    norm["components"] = norm_comps

    ghs = _expect_dict("ghs_classification")
    is_haz = ghs.get("is_hazardous_claimed")
    if is_haz is not None and not isinstance(is_haz, bool):
        schema_errors.append(f"ghs_classification.is_hazardous_claimed 类型异常: {type(is_haz).__name__}")
        is_haz = None
    h_codes_raw = ghs.get("h_codes")
    if h_codes_raw is not None and not isinstance(h_codes_raw, list):
        schema_errors.append(f"ghs_classification.h_codes 类型异常: {type(h_codes_raw).__name__}")
        h_codes = []
    else:
        h_codes = [str(h).strip().upper() for h in (h_codes_raw or []) if isinstance(h, str) and h.strip()]
    p_codes_raw = ghs.get("p_codes")
    if p_codes_raw is not None and not isinstance(p_codes_raw, list):
        schema_errors.append(f"ghs_classification.p_codes 类型异常: {type(p_codes_raw).__name__}")
        p_codes = []
    else:
        p_codes = [str(p).strip().upper() for p in (p_codes_raw or []) if isinstance(p, str) and p.strip()]
    flam_cat_raw = ghs.get("flammable_liquid_category_claimed")
    flam_cat = safe_int_category(flam_cat_raw)
    if flam_cat_raw is not None and flam_cat is None:
        schema_errors.append(f"ghs_classification.flammable_liquid_category_claimed 格式异常: {flam_cat_raw!r}")
    norm["ghs_classification"] = {
        "is_hazardous_claimed": is_haz,
        "flammable_liquid_category_claimed": flam_cat,
        "signal_word": str(ghs.get("signal_word")).strip() if isinstance(ghs.get("signal_word"), str) else None,
        "h_codes": h_codes,
        "p_codes": p_codes,
        "raw_quote": str(ghs.get("raw_quote")).strip() if isinstance(ghs.get("raw_quote"), str) else None,
        "raw_quotes": [],
    }
    quotes = ghs.get("raw_quotes", [])
    if not isinstance(quotes, list) or any(not isinstance(quote, str) or len(quote.strip()) < 3 for quote in quotes):
        schema_errors.append("ghs_classification.raw_quotes 必须是逐字原文片段的字符串数组")
    else:
        norm["ghs_classification"]["raw_quotes"] = [quote.strip() for quote in quotes]

    phys = _expect_dict("physical_properties")
    fp_raw_num = phys.get("flash_point_c")
    bp_raw_num = phys.get("boiling_point_c")
    fp_val = safe_float(fp_raw_num)
    bp_val = safe_float(bp_raw_num)
    if fp_raw_num is not None and fp_val is None:
        schema_errors.append(f"physical_properties.flash_point_c 数值格式异常: {fp_raw_num!r}")
    if bp_raw_num is not None and bp_val is None:
        schema_errors.append(f"physical_properties.boiling_point_c 数值格式异常: {bp_raw_num!r}")
    norm["physical_properties"] = {
        "physical_state": str(phys.get("physical_state")).strip() if isinstance(phys.get("physical_state"), str) else None,
        "appearance_raw": str(phys.get("appearance_raw")).strip() if isinstance(phys.get("appearance_raw"), str) else None,
        "flash_point_c": fp_val,
        "flash_point_method": str(phys.get("flash_point_method")).strip() if isinstance(phys.get("flash_point_method"), str) else None,
        "flash_point_raw": str(phys.get("flash_point_raw")).strip() if isinstance(phys.get("flash_point_raw"), str) else None,
        "boiling_point_c": bp_val,
        "boiling_point_raw": str(phys.get("boiling_point_raw")).strip() if isinstance(phys.get("boiling_point_raw"), str) else None,
        "ph_raw": str(phys.get("ph_raw")).strip() if phys.get("ph_raw") is not None else None,
    }

    norm["fire_and_reactivity"] = _expect_dict("fire_and_reactivity")
    norm["transport_info"] = _expect_dict("transport_info")

    return norm, schema_errors


def parse_calendar_date(date_str: str | None) -> dict:
    raw = unicodedata.normalize("NFKC", str(date_str or "")).strip()
    if is_placeholder_text(raw):
        return {"status": "MISSING", "raw": raw, "date": None, "note": None}

    m = re.search(r"(19\d{2}|20\d{2})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?", raw)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return {"status": "VALID", "raw": raw, "date": date(y, mo, d), "note": None}
        except ValueError:
            return {"status": "INVALID_CALENDAR", "raw": raw, "date": None, "note": f"日期「{raw}」为不存在的日历日期"}

    m2 = re.search(r"\b(\d{1,2})\s*[-/.]\s*(\d{1,2})\s*[-/.]\s*(19\d{2}|20\d{2})\b", raw)
    if m2:
        a, b, y = int(m2.group(1)), int(m2.group(2)), int(m2.group(3))
        try:
            if a > 12:
                return {"status": "VALID", "raw": raw, "date": date(y, b, a), "note": None}
            if b > 12:
                return {"status": "VALID", "raw": raw, "date": date(y, a, b), "note": None}
            dt = date(y, b, a)
            return {"status": "VALID_AMBIGUOUS", "raw": raw, "date": dt, "note": f"日期「{raw}」日月格式存在歧义，暂按 {dt} 解析"}
        except ValueError:
            return {"status": "INVALID_CALENDAR", "raw": raw, "date": None, "note": f"日期「{raw}」为不存在的日历日期"}

    m3 = re.fullmatch(r"(\d{2})[-/.](\d{2})[-/.](\d{2})", raw)
    if m3:
        a, b, c = int(m3.group(1)), int(m3.group(2)), int(m3.group(3))
        y = 2000 + c if c <= 50 else 1900 + c
        try:
            dt = date(y, b, a)
            return {"status": "VALID_AMBIGUOUS", "raw": raw, "date": dt, "note": f"两位年份日期「{raw}」存在格式歧义，暂按 {dt} 解析"}
        except ValueError:
            return {"status": "INVALID_CALENDAR", "raw": raw, "date": None, "note": f"日期「{raw}」为不存在的日历日期"}

    m4 = re.search(r"(19\d{2}|20\d{2})\s*[-/.年]\s*(\d{1,2})\s*月?", raw)
    if m4:
        y, mo = int(m4.group(1)), int(m4.group(2))
        if not (1 <= mo <= 12):
            return {"status": "INVALID_CALENDAR", "raw": raw, "date": None, "note": f"月份非法：{raw}"}
        return {"status": "VALID_PARTIAL", "raw": raw, "date": date(y, mo, 1), "note": "仅精确到年月，按该月1日估算"}

    return {"status": "UNPARSEABLE", "raw": raw, "date": None, "note": f"无法解析日期格式「{raw}」"}


def check_sections_and_dates(
    data: dict,
    raw_text: str,
    section_info: dict,
    field_anomalies: dict,
    today: date,
    hard_errors: list,
    warnings: list,
    insufficient_reasons: list,
    unverified_checks: list,
    reg_ids: list,
    completed_checks: list,
):
    """[模块1] 16项完整性/顺序/重复/空壳（独立原文优先）+ 第2节实质内容（严禁将模型漏提归责供应商）+ 日期校验"""
    if section_info.get("available") and section_info.get("confidence") == "HIGH":
        completed_checks.append("独立原文16节结构/顺序/空壳核查")
        missing = section_info["missing_sections"]
        empty_secs = section_info["empty_sections"]
        dups = section_info["duplicate_sections"]
        if missing:
            hard_errors.append(f"【16项缺失】独立原文解析缺少第 {missing} 部分（依据 GB/T 16483-2008）")
            reg_ids.append("GBT_16483_2008")
        if empty_secs:
            hard_errors.append(f"【空壳章节】独立原文解析发现第 {empty_secs} 部分仅有标题无实质正文，疑似半成品 SDS（依据 GB/T 16483-2008 / GB/T 17519-2013）")
            reg_ids.extend(["GBT_16483_2008", "GBT_17519_2013"])
        if section_info.get("out_of_order"):
            hard_errors.append(f"【章节顺序颠倒】独立原文解析检测到章节顺序不符合 GB/T 16483-2008 固定顺序：{'；'.join(section_info['order_anomalies'])}")
            reg_ids.append("GBT_16483_2008")
        if dups:
            warnings.append(f"【章节重复】独立原文解析检测到第 {dups} 部分标题重复出现，请人工核对排版或合并异常")
            reg_ids.append("GBT_16483_2008")
    else:
        if not section_info.get("available"):
            insufficient_reasons.append("缺少足够长度的 SDS 原始文本（raw_text），无法独立核验 16 项章节完整性、顺序与双向原文溯源")
        else:
            unverified_checks.append(
                f"【章节定位待核验】原文匹配到 {len(section_info.get('sections_present', []))} 个标准章节，未定位 {section_info.get('missing_sections', [])}，疑似空壳 {section_info.get('empty_sections', [])}；须核对版面，不能据此认定供应商缺章"
            )

    # 第2节实质内容核查：严格区分“原文第2节真为空壳（供应商违规）” vs “原文非空但模型漏提（抽取失败）”！
    ghs = data.get("ghs_classification") or {}
    has_substantive_quote = bool(ghs.get("raw_quotes")) or not is_placeholder_text(ghs.get("raw_quote"))
    has_ghs_content = (ghs.get("is_hazardous_claimed") is not None) or bool(ghs.get("h_codes")) or has_substantive_quote
    sec2_is_empty_in_raw = section_info.get("confidence") == "HIGH" and (2 in section_info.get("empty_sections", []))
    sec2_present_and_nonempty = section_info.get("available") and (2 in section_info.get("sections_present", [])) and not sec2_is_empty_in_raw

    if sec2_is_empty_in_raw:
        hard_errors.append("【第2节缺失】原文第2节危险性概述与 GHS 标签要素无实质内容")
        reg_ids.extend(["GBT_16483_2008", "GB_30000_1_2024"])
    elif not has_ghs_content:
        if sec2_present_and_nonempty or field_anomalies.get("ghs"):
            # 原文第2节有内容但模型抽空了 -> 属模型漏提，绝不归责于供应商！
            pass
        elif not section_info.get("available"):
            insufficient_reasons.append("第2节 GHS 危险性概述缺失或仅含占位符，且缺少原文复核，无法判定危险分类")
        else:
            unverified_checks.append("第2节内容未能可靠定位，无法区分原文缺失与读取失败，须人工核查")
    elif ghs.get("is_hazardous_claimed") is None and not ghs.get("h_codes"):
        if not field_anomalies.get("ghs"):
            warnings.append("【第2节定性不明】未能明确提取产品是否属于危险化学品（is_hazardous_claimed 为空），请人工核对第2节分类")
            reg_ids.append("GB_30000_1_2024")
    else:
        completed_checks.append("第2节GHS实质内容核查")

    # 修订/编制/印刷日期校验（若属于模型漏提修订日期，已记入 extraction_anomalies，不再归咎供应商缺日期）
    rev_raw = data.get("revision_date")
    issue_raw = data.get("issue_date")
    print_raw = data.get("print_date")
    norm_raw = normalize_raw_text(raw_text)

    if field_anomalies.get("revision_date"):
        return

    only_print_date = False
    if rev_raw and not is_placeholder_text(rev_raw) and norm_raw:
        has_print_label = bool(re.search(r"(?:打印日期|印刷日期|print(?:ing)?\s*date)\s*[:：]?\s*" + re.escape(rev_raw[:8]), norm_raw, re.I))
        has_rev_label = bool(re.search(r"(?:修订日期|审核日期|更新日期|编制日期|发行日期|revision\s*date|issue\s*date)", norm_raw, re.I))
        if has_print_label and not has_rev_label:
            only_print_date = True

    if is_placeholder_text(rev_raw) and not is_placeholder_text(print_raw) and is_placeholder_text(issue_raw):
        warnings.append(f"【仅见印刷/打印日期】文档仅识别到打印/印刷日期（{print_raw}），缺失修订日期或编制日期（企业内部数据质量规则）")
        reg_ids.append("INTERNAL_POLICY_DATA_QUALITY")
    else:
        effective_date_str = rev_raw if not is_placeholder_text(rev_raw) else issue_raw
        date_source_label = "修订日期" if not is_placeholder_text(rev_raw) else "编制/发行日期"
        parsed = parse_calendar_date(effective_date_str)
        if parsed["status"] == "MISSING":
            warnings.append("【修订日期缺失】原文与抽取均未识别到有效修订/编制日期，请人工核查版本时效（企业内部数据质量规则）")
            reg_ids.append("INTERNAL_POLICY_DATA_QUALITY")
        elif parsed["status"] == "INVALID_CALENDAR":
            hard_errors.append(f"【日期非法】{date_source_label}「{parsed['raw']}」不是真实存在的日历日期")
            reg_ids.append("INTERNAL_POLICY_DATA_QUALITY")
        elif parsed["status"] == "UNPARSEABLE":
            warnings.append(f"【日期格式异常】{date_source_label}「{parsed['raw']}」无法解析，请人工核查版本时效")
            reg_ids.append("INTERNAL_POLICY_DATA_QUALITY")
        else:
            dt = parsed["date"]
            if dt > today:
                hard_errors.append(f"【未来日期异常】{date_source_label}为 {dt}，晚于当前日期 {today}")
                reg_ids.append("INTERNAL_POLICY_DATA_QUALITY")
            else:
                completed_checks.append("日期合法性与时效核查")
                if only_print_date:
                    warnings.append(f"【日期类型核查】提取到的日期「{rev_raw}」疑似打印/印刷日期而非修订或编制日期，请人工确认")
                    reg_ids.append("INTERNAL_POLICY_DATA_QUALITY")
                if parsed["status"] in ("VALID_AMBIGUOUS", "VALID_PARTIAL") and parsed["note"]:
                    warnings.append(f"【日期格式复核】{parsed['note']}")
                    reg_ids.append("INTERNAL_POLICY_DATA_QUALITY")
                elapsed_days = (today - dt).days
                elapsed_years = elapsed_days / 365.25
                if elapsed_days > 5 * 365:
                    warnings.append(
                        f"【版本时效提醒（企业内控建议）】{date_source_label}为 {dt}（距今约 {elapsed_years:.1f} 年，超过 5 年），建议要求供应商复核最新版；"
                        f"注：中国现行《危险化学品安全法》第31条及 GB/T 16483-2008 未规定普遍强制5年固定周期，法定义务为发现新危险特性或标准/配方变更时及时动态修订"
                    )
                    reg_ids.extend(["INTERNAL_POLICY_DATA_QUALITY", "LAW_CHEM_SAFETY_2026"])


def check_emergency_phone(
    phone_raw: str | None,
    phone_extraction_anomaly: bool,
    hard_errors: list,
    warnings: list,
    reg_ids: list,
    completed_checks: list,
    human_boundaries: list,
) -> dict:
    """[模块2] 中国大陆 24h 应急电话校验（若存在模型漏提或幻觉错提，绝不误判为供应商缺失或误放行！）"""
    if phone_extraction_anomaly:
        return {"status": "EXTRACTION_ANOMALY", "candidates": []}

    phone = unicodedata.normalize("NFKC", str(phone_raw or "")).strip()
    if is_placeholder_text(phone):
        hard_errors.append("【应急电话缺失】原文与抽取结果均未提供中国大陆 24 小时应急咨询电话（依据《危险化学品登记管理办法》第22条）")
        reg_ids.append("RULE_REGISTRATION_53")
        return {"status": "MISSING", "candidates": []}

    candidates = _extract_phone_candidates(phone)
    cn_landlines = [c for c in candidates if c["kind"] == "CN_LANDLINE"]
    cn_400s = [c for c in candidates if c["kind"] == "CN_400"]
    cn_800s = [c for c in candidates if c["kind"] == "CN_800"]
    cn_mobiles = [c for c in candidates if c["kind"] == "CN_MOBILE"]
    placeholders = [c for c in candidates if c["kind"] == "PLACEHOLDER"]
    overseas = [c for c in candidates if c["kind"] == "OVERSEAS"]

    valid_cn = cn_landlines + cn_400s + cn_800s + cn_mobiles
    if not valid_cn:
        reg_ids.append("RULE_REGISTRATION_53")
        if placeholders:
            hard_errors.append(f"【疑似假应急电话】仅检测到占位符/测试号码（{phone}），无有效中国大陆 24h 应急电话")
            return {"status": "FAKE_ONLY", "candidates": candidates}
        if overseas:
            hard_errors.append(f"【应急电话不合规】仅检测到海外/境外号码（{phone}），缺失中国大陆境内 24h 应急咨询电话")
            return {"status": "OVERSEAS_ONLY", "candidates": candidates}
        hard_errors.append(f"【应急电话格式异常】内容（{phone}）未识别到有效中国大陆号码格式")
        return {"status": "UNRECOGNIZED", "candidates": candidates}

    completed_checks.append("中国大陆应急电话格式与号段归属核查")
    human_boundaries.append(
        "应急电话格式与大陆号段校验通过，不等于已验证 24 小时专职值守能力、企业应急服务能力或代理授权真实性，须由合规/采购专员按需拨测或查验登记/代理证明"
    )

    if placeholders:
        warnings.append(f"【应急电话含占位符】同时存在疑似占位测试号（{', '.join(c['raw'] for c in placeholders)}）与大陆号码，请人工核实清理")
        reg_ids.append("RULE_REGISTRATION_53")

    if any("053283889090" in c["digits"] for c in cn_landlines):
        warnings.append("【NRCC专线代理核查】检测到国家化学事故应急响应专线 0532-83889090，请人工核验供应商已完成危化品登记或签署正规应急咨询代理协议")
        reg_ids.append("RULE_REGISTRATION_53")

    if cn_mobiles and not (cn_landlines or cn_400s):
        warnings.append(f"【仅提供手机号复核】检测到大陆手机号（{', '.join(c['raw'] for c in cn_mobiles)}）而无固定应急专线，依据《危险化学品登记管理办法》第22条建议核实是否具备 24 小时专职固定电话值守条件")
        reg_ids.append("RULE_REGISTRATION_53")
    elif cn_800s and not (cn_landlines or cn_400s):
        warnings.append(f"【仅提供800号码复核】检测到疑似中国大陆 800 号码（{', '.join(c['raw'] for c in cn_800s)}），国内 800 通常不支持手机直拨，请人工核实号段归属与 24h 可达性")
        reg_ids.append("RULE_REGISTRATION_53")

    return {"status": "CN_FORMAT_DETECTED", "candidates": candidates}


def detect_physical_state(phys: dict, sec9_body: str = "") -> str:
    combined = normalize_raw_text(" ".join(x for x in (phys.get("physical_state") or "", phys.get("appearance_raw") or "") if x))
    if not combined and sec9_body:
        state_lines = [ln for ln in sec9_body.splitlines() if re.search(r"(?:外观|性状|物理状态|物态|状态|appearance|physical\s*state)", ln, re.I)]
        combined = " ".join(state_lines)

    low = combined.lower()
    if not low:
        return "UNKNOWN"
    has_solid = any(k in low for k in SOLID_STATE_KEYWORDS)
    has_liquid = any(k in low for k in LIQUID_STATE_KEYWORDS)
    has_gas = any(k in low for k in GAS_STATE_KEYWORDS)
    if sum(bool(x) for x in (has_solid, has_liquid, has_gas)) != 1:
        return "UNKNOWN"
    return "SOLID" if has_solid else ("LIQUID" if has_liquid else "GAS")


def parse_flash_point_info(phys: dict) -> dict:
    fp_num = phys.get("flash_point_c")
    fp_raw = normalize_raw_text(phys.get("flash_point_raw") or "")
    method_raw = normalize_raw_text((phys.get("flash_point_method") or "") + " " + fp_raw).lower()

    if any(k in method_raw for k in ("开杯", "开口", "open cup", "coc", "cleveland", "o.c.", "(oc)")):
        method = "OPEN_CUP"
    elif any(k in method_raw for k in ("闭杯", "闭口", "closed cup", "p-m", "pensky", "abel", "tag", "setaflash", "c.c.", "(cc)")):
        method = "CLOSED_CUP"
    else:
        method = "UNKNOWN"

    norm_raw = fp_raw.replace("≤", "<=").replace("≥", ">=").replace("～", "~").replace("－", "-")
    m_range = re.search(r"([+-]?\d+(?:\.\d+)?)\s*(?:℃|°c)?\s*(?:~|-|至|到)\s*([+-]?\d+(?:\.\d+)?)\s*(?:℃|°c)?", norm_raw, re.I)
    m_ineq = re.search(r"(>=|>|<=|<|大于|高于|超过|不低于|小于|低于|不超过)\s*([+-]?\d+(?:\.\d+)?)", norm_raw)

    lo, hi = None, None
    lo_inc, hi_inc = True, True
    op_kind = "NONE"

    if m_ineq:
        op_tok, val = m_ineq.group(1), float(m_ineq.group(2))
        if op_tok in (">", "大于", "高于", "超过"):
            op_kind, lo, hi, lo_inc = "GT", val, float("inf"), False
        elif op_tok in (">=", "不低于"):
            op_kind, lo, hi, lo_inc = "GE", val, float("inf"), True
        elif op_tok in ("<", "小于", "低于"):
            op_kind, lo, hi, hi_inc = "LT", float("-inf"), val, False
        elif op_tok in ("<=", "不超过"):
            op_kind, lo, hi, hi_inc = "LE", float("-inf"), val, True
    elif m_range:
        a, b = float(m_range.group(1)), float(m_range.group(2))
        if a <= b:
            op_kind, lo, hi = "RANGE", a, b
        else:
            op_kind, lo, hi = "EXACT", fp_num, fp_num
    elif fp_num is not None:
        op_kind, lo, hi = "EXACT", float(fp_num), float(fp_num)
    else:
        m_plain = re.search(r"([+-]?\d+(?:\.\d+)?)\s*(?:℃|°c)", norm_raw, re.I)
        if m_plain:
            val = float(m_plain.group(1))
            op_kind, lo, hi = "EXACT", val, val

    fahrenheit_only = bool(re.search(r"°\s*f\b|华氏", norm_raw, re.I)) and not bool(re.search(r"°\s*c\b|℃|摄氏", norm_raw, re.I))
    return {
        "present": op_kind != "NONE",
        "op_kind": op_kind,
        "lo": lo,
        "hi": hi,
        "lo_inc": lo_inc,
        "hi_inc": hi_inc,
        "method": method,
        "raw": fp_raw or (f"{fp_num}℃" if fp_num is not None else None),
        "fahrenheit_only": fahrenheit_only,
    }


def _interval_overlaps(a_lo, a_hi, a_lo_inc, a_hi_inc, b_lo, b_hi, b_lo_inc, b_hi_inc) -> bool:
    if a_hi < b_lo or (a_hi == b_lo and not (a_hi_inc and b_lo_inc)):
        return False
    if b_hi < a_lo or (b_hi == a_lo and not (b_hi_inc and a_lo_inc)):
        return False
    return True


def allowed_flammable_categories(fp_info: dict, bp_val: float | None) -> set[int]:
    lo, hi, lo_inc, hi_inc = fp_info["lo"], fp_info["hi"], fp_info["lo_inc"], fp_info["hi_inc"]
    cats: set[int] = set()
    if _interval_overlaps(lo, hi, lo_inc, hi_inc, float("-inf"), 23.0, False, False):
        if bp_val is None:
            cats.update({1, 2})
        elif bp_val <= 35.0:
            cats.add(1)
        else:
            cats.add(2)
    if _interval_overlaps(lo, hi, lo_inc, hi_inc, 23.0, 60.0, True, True):
        cats.add(3)
    if _interval_overlaps(lo, hi, lo_inc, hi_inc, 60.0, 93.0, False, True):
        cats.add(4)
    if _interval_overlaps(lo, hi, lo_inc, hi_inc, 93.0, float("inf"), False, False):
        cats.add(0)
    return cats


def is_ambient_pressure(raw: str) -> bool:
    """未写压力时保留通常条件的比较，明确减压或加压的数据不套用常压分类。"""
    factors = {"pa": 1, "hpa": 100, "kpa": 1000, "bar": 100000, "atm": 101325, "mmhg": 133.322}
    pressures = re.findall(r"(\d+(?:[ \t]+\d{3})*(?:\.\d+)?)\s*(mm\s*hg|kpa|hpa|pa|atm|bar)\b", raw, re.I)
    return all(abs(float(re.sub(r"\s", "", value)) * factors[re.sub(r"\s", "", unit.lower())] - 101325) <= 6000 for value, unit in pressures)


def check_physical_and_flammable(
    data: dict,
    sec9_body: str,
    field_anomalies: dict,
    hard_errors: list,
    warnings: list,
    reg_ids: list,
    completed_checks: list,
) -> tuple[str, dict]:
    """[模块4] 理化数值合理性检查 + GB 30000.7-2013 易燃液体勾稽（被原文证伪的抽取闪点绝不误归责供应商！）"""
    phys = data.get("physical_properties") or {}
    ghs = data.get("ghs_classification") or {}

    phys_state = detect_physical_state(phys, sec9_body)
    fp_info = parse_flash_point_info(phys)
    bp_val = phys.get("boiling_point_c")
    bp_raw = normalize_raw_text(phys.get("boiling_point_raw") or "")
    bp_info = parse_flash_point_info({"flash_point_c": bp_val, "flash_point_raw": bp_raw})
    source_fp = extract_sec9_bound_property(sec9_body, FLASH_LABEL_RE)
    if source_fp.get("found"):
        fp_info["method"] = source_fp.get("cup_method", "UNKNOWN")

    # 若闪点抽取本身已被双向原文核验证伪（错抓或漏提），暂停用错误抽取数值去定性供应商冲突
    if field_anomalies.get("flash_point"):
        return phys_state, fp_info

    if fp_info["present"]:
        if (fp_info["lo"] != float("-inf") and fp_info["lo"] < -273.15) or (fp_info["hi"] != float("inf") and fp_info["hi"] < -273.15):
            hard_errors.append(f"【理化数值物理不可能】第9节闪点（{fp_info['raw']}）低于绝对零度（-273.15℃）")
            reg_ids.append("INTERNAL_POLICY_DATA_QUALITY")
            return phys_state, fp_info
        if fp_info["lo"] != float("-inf") and fp_info["lo"] > 500.0:
            warnings.append(f"【理化数值合理性异常】第9节闪点数值高达 {fp_info['raw']}（超过 500℃），超出常规液体闪点范围，疑似将熔点/沸点误填入闪点栏（企业内部数据质量规则）")
            reg_ids.append("INTERNAL_POLICY_DATA_QUALITY")
    if bp_val is not None and not field_anomalies.get("boiling_point") and bp_val < -273.15:
        hard_errors.append(f"【理化数值物理不可能】第9节沸点（{bp_val}℃）低于绝对零度（-273.15℃）")
        reg_ids.append("INTERNAL_POLICY_DATA_QUALITY")
    if fp_info["present"] and bp_info["present"] and not field_anomalies.get("boiling_point") and is_ambient_pressure(bp_raw) and is_ambient_pressure(fp_info["raw"] or "") and fp_info["lo"] > bp_info["hi"] + 1e-6:
        warnings.append(f"【理化数值合理性异常】第9节闪点下界（{fp_info['raw']}）高于沸点上界（{bp_raw or str(bp_val) + '℃'}），请人工核对测量条件及字段填写（企业内部数据质量规则）")
        reg_ids.append("INTERNAL_POLICY_DATA_QUALITY")

    if not fp_info["present"]:
        return phys_state, fp_info

    if phys_state == "SOLID":
        warnings.append(f"【物态与闪点核查】产品物态识别为固体，但第9节填写了闪点（{fp_info['raw']}）；GB 30000.7-2013 易燃液体分类不适用于固体，请人工核实是否误填")
        reg_ids.append("GB_30000_7_2013")
        return phys_state, fp_info
    if phys_state == "GAS":
        warnings.append("【物态与闪点核查】产品物态识别为气体，GB 30000.7-2013 易燃液体分类不适用于气体，请按 GB 30000.3 易燃气体标准人工核查")
        reg_ids.append("GB_30000_7_2013")
        return phys_state, fp_info

    if fp_info["fahrenheit_only"]:
        warnings.append(f"【闪点单位核查】第9节闪点原文（{fp_info['raw']}）疑似为华氏度，请人工核对摄氏度换算结果")
        reg_ids.append("GB_30000_7_2013")

    if fp_info["method"] == "OPEN_CUP":
        warnings.append(f"【闪点测试方法不适用】第9节提供的是开杯闪点（{fp_info['raw']}）；GB 30000.7-2013 与第2828项均以闭杯闪点为准，不可直接套用开杯数值，请人工复核或补测闭杯闪点")
        reg_ids.append("GB_30000_7_2013")
        return phys_state, fp_info

    if phys_state == "UNKNOWN":
        warnings.append("【物态未明确】未在第9节核实物态，暂停易燃液体分类硬裁决，请人工确认")
        reg_ids.append("GB_30000_7_2013")
    if fp_info["method"] == "UNKNOWN":
        warnings.append("【闪点测试方法未注明】第9节未核实闭杯/开杯方法，暂停基于闭杯前提的分类硬裁决，请人工核实")
        reg_ids.append("GB_30000_7_2013")
    if phys_state == "UNKNOWN" or fp_info["method"] == "UNKNOWN":
        return phys_state, fp_info
    if not is_ambient_pressure(fp_info["raw"] or ""):
        warnings.append("【闪点测试压力待核验】原文有非常压条件，暂停常压分类比较，须人工核对适用性")
        return phys_state, fp_info

    if bp_val is not None and not field_anomalies.get("boiling_point") and fp_info["lo"] < 23.0 and bp_raw:
        if not re.search(r"(?:初沸|沸程|ibp|initial\s*boiling)", bp_raw, re.I) and 25.0 <= bp_val <= 45.0:
            warnings.append(f"【初沸点区分核查】第9节沸点（{bp_raw}）接近 35℃ 临界值但未明确标注“初沸点”，GB 30000.7-2013 区分易燃液体类别 1/2 须以初沸点为准，请人工复核")
            reg_ids.append("GB_30000_7_2013")

    # 若第2节 GHS 已被证伪抽取异常，暂停基于污染 GHS 判供应商跨节矛盾
    if field_anomalies.get("ghs"):
        return phys_state, fp_info

    completed_checks.append("GB 30000.7 闭杯闪点与易燃液体分类跨节勾稽")
    comparable_bp = bp_val if bp_info["op_kind"] == "EXACT" and is_ambient_pressure(bp_raw) and not field_anomalies.get("boiling_point") else None
    allowed = allowed_flammable_categories(fp_info, comparable_bp)
    claimed_cat = ghs.get("flammable_liquid_category_claimed")
    is_haz = ghs.get("is_hazardous_claimed")
    h_codes = set(ghs.get("h_codes") or [])
    has_flam_h = bool(h_codes & {"H224", "H225", "H226", "H227"})

    if claimed_cat is not None and claimed_cat not in allowed:
        reg_ids.append("GB_30000_7_2013")
        if allowed == {0}:
            hard_errors.append(f"【跨节逻辑矛盾】第9节闪点（{fp_info['raw']}）超过 93℃（属非易燃液体），但第2节标称为易燃液体类别 {claimed_cat}（依据 GB 30000.7-2013）")
        else:
            hard_errors.append(f"【跨节逻辑矛盾】第9节闪点（{fp_info['raw']}）/ 沸点（{bp_val if bp_val is not None else '未提供'}℃）按 GB 30000.7-2013 允许的易燃液体类别为 {sorted(allowed)}，但第2节标称为类别 {claimed_cat}")
        return phys_state, fp_info

    definitely_le_35 = (fp_info["hi"] < 35.0) or (fp_info["hi"] == 35.0 and fp_info["hi_inc"])
    definitely_le_60 = (fp_info["hi"] < 60.0) or (fp_info["hi"] == 60.0 and fp_info["hi_inc"])
    strictly_above_35 = (fp_info["lo"] > 35.0) or (fp_info["lo"] == 35.0 and not fp_info["lo_inc"])

    if definitely_le_35 and claimed_cat is None and not (h_codes & {"H224", "H225", "H226"}):
        reg_ids.append("GB_30000_7_2013")
        if phys_state == "LIQUID" and fp_info["method"] == "CLOSED_CUP":
            if is_haz is False:
                hard_errors.append(f"【跨节逻辑严重矛盾】第9节闭杯闪点为 {fp_info['raw']}（≤35℃，不可适用 L.2 豁免，必属 GB 30000.7-2013 易燃液体类别 {sorted(allowed)}），但第2节宣称非危险化学品")
            else:
                hard_errors.append(f"【易燃液体分类遗漏】第9节闭杯闪点为 {fp_info['raw']}（≤35℃，不可适用 L.2 豁免），但第2节未声明易燃液体类别或 H224/H225/H226")
        else:
            warnings.append(f"【疑似易燃液体分类遗漏】第9节闪点为 {fp_info['raw']}（≤35℃）而第2节未标明易燃液体分类；因物态或闭杯方法未确认，请人工核实")
    elif definitely_le_60 and strictly_above_35 and claimed_cat is None and not (h_codes & {"H226"}):
        reg_ids.append("GB_30000_7_2013")
        warnings.append(f"【L.2 持续燃烧豁免核查】第9节闪点为 {fp_info['raw']}（35℃ < 闪点 ≤ 60℃）但第2节未标易燃液体类别 3；依据 GB 30000.7-2013 须人工核查是否附有 L.2 持续燃烧性试验否定结果证明")
    elif not definitely_le_35 and not strictly_above_35 and definitely_le_60 and claimed_cat is None and not (h_codes & {"H224", "H225", "H226"}):
        reg_ids.append("GB_30000_7_2013")
        warnings.append(f"【闪点跨 35℃ 边界核查】第9节闪点范围（{fp_info['raw']}）跨越 35℃ 界限且第2节未标易燃液体分类，请按实测闭杯闪点与 L.2 试验报告人工复核")
    elif is_haz is False and has_flam_h:
        reg_ids.append("GB_30000_1_2024")
        hard_errors.append("【第2节自相矛盾】第2节宣称非危险化学品，但同时列出了易燃液体 H 代码")

    return phys_state, fp_info


def check_components_catalog_and_mixture(
    data: dict,
    raw_text: str,
    phys_state: str,
    fp_info: dict,
    field_anomalies: dict,
    catalog: dict,
    hard_errors: list,
    warnings: list,
    insufficient_reasons: list,
    unverified_checks: list,
    catalog_hits: list,
    component_details: list,
    reg_ids: list,
    completed_checks: list,
    human_boundaries: list,
) -> tuple[dict, dict]:
    components = data.get("components") or []
    is_mixture = data.get("is_mixture")
    norm_raw = normalize_raw_text(raw_text)

    text_hints_mixture = bool(re.search(r"(?:混合物|配方|制剂|溶液|mixture|preparation|formulation)", norm_raw[:4000], re.I))
    mixture_triggered = (is_mixture is True) or (is_mixture is None) or (len(components) >= 2) or (text_hints_mixture and is_mixture is not False)
    mixture_status = (
        "CONFIRMED_MIXTURE" if (is_mixture is True or len(components) >= 2)
        else ("UNCERTAIN_PURE_OR_MIXTURE" if is_mixture is None else "PURE_SUBSTANCE")
    )

    coverage_counts = {
        "LISTED_CONDITION_MET": 0,
        "LISTED_CONDITION_NOT_MET": 0,
        "LISTED_CONDITION_UNRESOLVED": 0,
        "LISTED_MULTI_ENTRY_AMBIGUOUS": 0,
        "NOT_IN_CATALOG_VERIFIED_CAS": 0,
        "UNMATCHED_NO_CAS_UNVERIFIED": 0,
        "UNMATCHED_CBI_UNDISCLOSED": 0,
        "UNMATCHED_INVALID_CAS": 0,
    }

    mixture_uncompleted: list[str] = []
    cbi_components: list[str] = []
    missing_cas_components: list[str] = []
    unmatched_components: list[str] = []
    unresolved_cond_components: list[str] = []

    min_sum, max_sum = 0.0, 0.0
    listed_min_sum, listed_max_sum = 0.0, 0.0
    valid_pct_count = 0
    unknown_conc_count = 0
    unclear_unit_count = 0
    seen_hits = set()
    confirmed_listed_count = 0

    if not components:
        if field_anomalies.get("components"):
            # 原文第3节有成分/CAS，但大模型漏提为空 -> 归入模型抽取异常，绝不判为供应商缺成分！
            mixture_uncompleted.append("大模型未从第3节提取出成分（属抽取失败而非原文缺失）")
        else:
            unverified_checks.append("第3节未提取到任何成分信息，无法完成 CAS 校验与《危化品目录》逐组分排查")
            if is_mixture is False:
                insufficient_reasons.append("文档标称为纯物质但第3节成分列表为空，无法完成目录与身份核查")
            else:
                mixture_uncompleted.append("原文第3节成分列表为空，无法完成逐组分目录与 70% 原则核对")
                insufficient_reasons.append("第3节成分列表为空，缺少必要组分数据，不得默认初审通过")
    else:
        completed_checks.append("成分CAS格式/模10校验与目录多候选条件化排查")
        completed_checks.append("配方浓度合法性校验（企业内部数据质量规则）")

    ungrounded_cas_set = set(field_anomalies.get("ungrounded_cas_indices") or [])
    ungrounded_conc_set = set(field_anomalies.get("ungrounded_conc_indices") or [])

    for idx, comp in enumerate(components):
        comp_name = comp.get("name") or "未知组分"
        cas_raw = comp.get("cas_no") or ""
        conc_raw = comp.get("concentration_raw") or ""
        c_min = comp.get("concentration_min")
        c_max = comp.get("concentration_max")
        cas_is_ungrounded = idx in ungrounded_cas_set
        conc_is_ungrounded = idx in ungrounded_conc_set

        comp_is_cbi = is_cbi_text(comp_name) or is_cbi_text(cas_raw)
        if comp_is_cbi:
            cbi_components.append(comp_name)
            mixture_uncompleted.append(f"组分「{comp_name}」标注为商业保密/未公开成分，无法核对《危化品目录》归属")

        conc_interval = parse_concentration_interval(conc_raw, c_min, c_max)
        conc_illegal = False
        if not conc_is_ungrounded:
            if c_min is not None and c_min < 0:
                hard_errors.append(f"【配方数据非法（数据质量规则）】组分「{comp_name}」浓度下限为负值（{c_min}%）")
                reg_ids.append("INTERNAL_POLICY_DATA_QUALITY")
                conc_illegal = True
            if c_max is not None and c_max < 0:
                hard_errors.append(f"【配方数据非法（数据质量规则）】组分「{comp_name}」浓度上限为负值（{c_max}%）")
                reg_ids.append("INTERNAL_POLICY_DATA_QUALITY")
                conc_illegal = True
            if (c_min is not None and c_min > 100.0) or (c_max is not None and c_max > 100.0):
                hard_errors.append(f"【配方数据非法（数据质量规则）】组分「{comp_name}」单组分浓度超过 100%（min={c_min}, max={c_max}）")
                reg_ids.append("INTERNAL_POLICY_DATA_QUALITY")
                conc_illegal = True
            if c_min is not None and c_max is not None and c_min > c_max:
                hard_errors.append(f"【配方数据非法（数据质量规则）】组分「{comp_name}」最低浓度（{c_min}%）大于最高浓度（{c_max}%），区间上下限倒置")
                reg_ids.append("INTERNAL_POLICY_DATA_QUALITY")
                conc_illegal = True
        else:
            conc_illegal = True

        if conc_is_ungrounded:
            pass
        elif conc_interval["status"] == "UNCLEAR_UNIT_OR_BASIS":
            unclear_unit_count += 1
            warnings.append(f"【浓度单位核查（数据质量规则）】组分「{comp_name}」{conc_interval['reason']}")
            reg_ids.append("INTERNAL_POLICY_DATA_QUALITY")
        elif conc_interval["status"] == "MISSING":
            unknown_conc_count += 1
        elif not conc_illegal:
            valid_pct_count += 1
            min_sum += conc_interval["lo"]
            max_sum += conc_interval["hi"]

        cas_info = normalize_and_validate_cas(cas_raw)
        if cas_is_ungrounded:
            # 该 CAS 在原文中不存在，属大模型抄错/幻觉 -> 已记入 extraction_anomalies，严禁归责供应商！
            component_details.append({
                "index": idx,
                "name": comp_name,
                "cas_normalized": cas_info["normalized"],
                "cas_status": "EXTRACTION_UNGROUNDED",
                "coverage_status": "UNMATCHED_EXTRACTION_ANOMALY",
                "catalog_match_status": "SKIPPED_DUE_TO_EXTRACTION_ANOMALY",
                "name_consistency_status": "SKIPPED_DUE_TO_EXTRACTION_ANOMALY",
                "is_cbi": comp_is_cbi,
            })
            continue

        if cas_info["status"] == "INVALID_FORMAT":
            hard_errors.append(f"【CAS格式非法】组分「{comp_name}」CAS 号「{cas_raw}」不符合标准 CAS 编码格式")
            reg_ids.append("INTERNAL_POLICY_DATA_QUALITY")
        elif cas_info["status"] == "INVALID_CHECKSUM":
            hard_errors.append(f"【CAS校验位失败】组分「{comp_name}」CAS 号「{cas_raw}」未通过模10校验位验证，疑似错印或误读")
            reg_ids.append("INTERNAL_POLICY_DATA_QUALITY")
        elif cas_info["status"] == "MISSING" and not comp_is_cbi:
            missing_cas_components.append(comp_name)
            mixture_uncompleted.append(f"组分「{comp_name}」缺失 CAS 号，仅能按中文官方名称检索目录")

        match_res = match_component_to_catalog(
            comp_name, cas_info, conc_interval, is_mixture, catalog,
            product_name=data.get("product_name_cn") or "",
        )
        cov_status = match_res["coverage_status"]
        if cov_status in coverage_counts:
            coverage_counts[cov_status] += 1

        nc = match_res["name_consistency"]
        if nc["status"] == "HARD_CONFLICT":
            hard_errors.append(f"【CAS与名称身份严重冲突】{nc['detail']}")
            reg_ids.extend(["CATALOG_2015_AND_ADJ", "INTERNAL_POLICY_DATA_QUALITY"])
        elif nc["status"] == "SUSPICIOUS_MISMATCH":
            warnings.append(f"【CAS与名称差异复核】{nc['detail']}")
            reg_ids.append("CATALOG_2015_AND_ADJ")
        elif nc["status"] == "UNVERIFIED_NON_CHINESE":
            unverified_checks.append(nc["detail"])

        # 缺 CAS 且未命中中文目录 -> 属于“未收录/无法判断”，绝不可自动解释为安全通过！
        if cov_status == "UNMATCHED_NO_CAS_UNVERIFIED":
            unverified_checks.append(
                f"【无法判断-缺CAS且未命中目录】组分「{comp_name}」缺少 CAS 号且在中文目录中未命中（可能为未收录俗名/英文名或非目录物），系统禁止将其按安全通过处理，须人工核实"
            )
            reg_ids.append("CATALOG_2015_AND_ADJ")
        elif cov_status == "UNMATCHED_CBI_UNDISCLOSED":
            unverified_checks.append(
                f"【资料不足-保密组分】组分「{comp_name}」为商业保密未公开成分，无法核对目录归属，禁止默认放行"
            )
        elif cov_status == "NOT_IN_CATALOG_VERIFIED_CAS":
            human_boundaries.append(
                f"组分「{comp_name} ({cas_info['normalized']})」经核对未在当前 {len(catalog['entries'])} 条《危化品目录》中单独列名；注意“未单独列名”不代表无任何 GHS 毒理危害，系统未接入商业全量毒理库"
            )

        r_status = match_res["resolved_status"]
        selected = match_res.get("selected") or []
        cas_disp = cas_info["normalized"] or cas_raw or "无CAS"

        if not match_res["matched"]:
            if not comp_is_cbi:
                unmatched_components.append(comp_name)
        elif r_status in ("MET_UNCONDITIONAL", "MET"):
            ch = selected[0]
            confirmed_listed_count += 1
            if conc_interval["status"] == "OK" and not conc_illegal:
                listed_min_sum += conc_interval["lo"]
                listed_max_sum += conc_interval["hi"]
            toxic_tag = "【剧毒】" if ch["is_highly_toxic"] else ""
            hit_str = f"{comp_name} ({cas_disp}) → 命中《危化品目录》{ch['display_seq']} {ch['matched_spec']}{toxic_tag}（{ch['condition_detail']}）"
            if hit_str not in seen_hits:
                seen_hits.add(hit_str)
                catalog_hits.append(hit_str)
            reg_ids.append("CATALOG_2015_AND_ADJ")
            if ch["is_highly_toxic"]:
                warnings.append(f"【剧毒化学品重点预警】组分「{comp_name} ({cas_disp})」命中目录剧毒条目 {ch['display_seq']} {ch['name_raw']}，须走公安剧毒专项准入复核")
            elif match_res.get("other_toxic_sibling"):
                warnings.append(f"【多规格CAS复核】组分「{comp_name} ({cas_disp})」当前匹配非剧毒条目 {ch['display_seq']} {ch['name_raw']}，但同 CAS 另对应目录剧毒条目，请人工确认实际规格无误")
        elif r_status == "NOT_MET":
            pass
        elif r_status == "CROSSES_THRESHOLD":
            ch = selected[0]
            unresolved_cond_components.append(comp_name)
            mixture_uncompleted.append(f"组分「{comp_name}」浓度跨越目录条目 {ch['display_seq']} {ch['matched_spec']} 阈值")
            warnings.append(f"【目录浓度阈值跨界复核】组分「{comp_name} ({cas_disp})」对应 {ch['display_seq']} {ch['matched_spec']}：{ch['condition_detail']}")
            reg_ids.append("CATALOG_2015_AND_ADJ")
        elif r_status in ("MISSING_CONCENTRATION", "UNCLEAR_UNIT_OR_BASIS", "REQUIRES_OTHER_CONDITIONS"):
            ch = selected[0]
            unresolved_cond_components.append(comp_name)
            mixture_uncompleted.append(f"组分「{comp_name}」未能确认是否满足 {ch['display_seq']} {ch['matched_spec']} 的目录限定条件")
            warnings.append(f"【目录限定条件未确认】组分「{comp_name} ({cas_disp})」关联 {ch['display_seq']} {ch['matched_spec']}：{ch['condition_detail']}")
            reg_ids.append("CATALOG_2015_AND_ADJ")
        elif r_status == "AMBIGUOUS_MULTI_ENTRY":
            cand_desc = " / ".join(f"{ev['display_seq']} {ev['name_raw']}{'【剧毒】' if ev['is_highly_toxic'] else ''}" for ev in selected)
            unresolved_cond_components.append(comp_name)
            mixture_uncompleted.append(f"组分「{comp_name}」对应多个目录候选条目（{cand_desc}），需人工确认")
            toxic_hint = "（其中含剧毒候选条目，务必核实！）" if match_res.get("has_toxic_candidate") else ""
            warnings.append(f"【多候选目录条目人工确认】组分「{comp_name} ({cas_disp})」同时关联多个目录条目：{cand_desc}{toxic_hint}，请合规专员确认实际规格")
            reg_ids.append("CATALOG_2015_AND_ADJ")

        component_details.append({
            "index": idx,
            "name": comp_name,
            "cas_normalized": cas_info["normalized"],
            "cas_status": cas_info["status"],
            "coverage_status": cov_status,
            "catalog_match_status": r_status,
            "name_consistency_status": nc["status"],
            "is_cbi": comp_is_cbi,
        })

    # 配方总和检查（不因模型抽取异常误判）
    if valid_pct_count > 0 and not field_anomalies.get("components"):
        if min_sum > 100.5:
            hard_errors.append(f"【配方总浓度超限（数据质量规则）】已披露组分最低浓度之和已达 {min_sum:.1f}%（超过 100%）")
            reg_ids.append("INTERNAL_POLICY_DATA_QUALITY")
        elif unknown_conc_count == 0 and unclear_unit_count == 0 and len(components) >= 2 and max_sum < 95.0:
            warnings.append(f"【配方披露不完整（数据质量规则）】已披露组分最高浓度之和仅 {max_sum:.1f}%（< 95%），可能存在未披露组分，请人工核查")
            reg_ids.append("INTERNAL_POLICY_DATA_QUALITY")
            mixture_uncompleted.append(f"已披露组分最高浓度之和仅 {max_sum:.1f}%，存在未披露余量")
    if unknown_conc_count > 0 and components:
        warnings.append(f"【部分组分缺浓度（数据质量规则）】共有 {unknown_conc_count} 个组分未提供百分比浓度，无法完成完整配方总和校验与精确 70% 核算")
        reg_ids.append("INTERNAL_POLICY_DATA_QUALITY")
        mixture_uncompleted.append(f"有 {unknown_conc_count} 个组分缺少百分比浓度")

    ghs = data.get("ghs_classification") or {}
    if is_mixture is False and confirmed_listed_count > 0 and ghs.get("is_hazardous_claimed") is False and not field_anomalies.get("ghs"):
        hard_errors.append("【目录与分类严重矛盾】纯物质已明确命中《危化品目录》，但第2节宣称非危险化学品（依据《危化品目录》及 GB 30000.1-2024）")
        reg_ids.extend(["CATALOG_2015_AND_ADJ", "GB_30000_1_2024"])

    # 柴油规则（严禁使用 supplier_name）
    prod_text = normalize_raw_text(data.get("product_name_cn") or "").lower()
    comp_names_joined = " ".join(normalize_raw_text(c.get("name") or "") for c in components).lower()
    diesel_target = f"{prod_text} {comp_names_joined}"
    if ("柴油" in diesel_target or re.search(r"\bdiesel\b", diesel_target)) and not any(ex in prod_text for ex in DIESEL_EXCLUDE_WORDS):
        diesel_entry = catalog["entries"].get("2015-1674")
        diesel_label = f"{diesel_entry['display_seq']} {diesel_entry['name_raw']}（2022年第8号公告已取消闭杯闪点≤60℃限制，全部柴油纳入目录）" if diesel_entry else "第1674项 柴油"
        diesel_hit = f"产品/成分涉及柴油 → 命中《危化品目录》{diesel_label}"
        if diesel_hit not in seen_hits:
            seen_hits.add(diesel_hit)
            catalog_hits.append(diesel_hit)
            reg_ids.append("CATALOG_2015_AND_ADJ")

    # 第2828项类属条目规则（严禁使用 supplier_name）
    prod_and_use = normalize_raw_text(f"{data.get('product_name_cn') or ''} {data.get('intended_use') or ''}").lower()
    is_solvent_like_product = any(kw in prod_and_use for kw in SOLVENT_PRODUCT_KEYWORDS)
    is_non_pure = (is_mixture is not False) or (len(components) >= 2)

    if is_non_pure and phys_state not in ("SOLID", "GAS") and not field_anomalies.get("flash_point"):
        if fp_info["present"] and fp_info["method"] != "OPEN_CUP":
            definitely_le_60 = (fp_info["hi"] < 60.0) or (fp_info["hi"] == 60.0 and fp_info["hi_inc"])
            possibly_le_60 = (fp_info["lo"] < 60.0) or (fp_info["lo"] == 60.0 and fp_info["lo_inc"])
            strictly_gt_35 = (fp_info["lo"] > 35.0) or (fp_info["lo"] == 35.0 and not fp_info["lo_inc"])
            definitely_le_35 = (fp_info["hi"] < 35.0) or (fp_info["hi"] == 35.0 and fp_info["hi_inc"])

            if definitely_le_35:
                hit_2828 = f"混合物闭杯闪点 {fp_info['raw']} ≤ 35℃（≤60℃且不适用L.2豁免）→ 落入《危化品目录》2015版第2828项（依据《实施指南》第7条及危化监管二司 2022-04-07 公开答复）"
                if hit_2828 not in seen_hits:
                    seen_hits.add(hit_2828)
                    catalog_hits.append(hit_2828)
                reg_ids.extend(["CATALOG_2015_AND_ADJ", "GUIDE_CATALOG_2015_80", "MEM_REPLY_2828_2022"])
            elif definitely_le_60 and strictly_gt_35:
                hit_2828 = f"混合物闪点 {fp_info['raw']} 位于 35℃ < 闪点 ≤ 60℃ → 疑似落入《危化品目录》2015版第2828项（若具 L.2 持续燃烧试验阴性报告可豁免）"
                if hit_2828 not in seen_hits:
                    seen_hits.add(hit_2828)
                    catalog_hits.append(hit_2828)
                warnings.append("【第2828项 L.2 豁免核查】混合物闪点在 35℃~60℃ 区间，须确认是否具有 L.2 持续燃烧试验阴性报告以决定是否豁免第2828项")
                reg_ids.extend(["CATALOG_2015_AND_ADJ", "GUIDE_CATALOG_2015_80", "MEM_REPLY_2828_2022"])
            elif possibly_le_60:
                warnings.append(f"【第2828项边界核查】混合物闪点表述（{fp_info['raw']}）可能 ≤ 60℃，请按实测闭杯闪点与 L.2 试验核定是否落入第2828项")
                reg_ids.extend(["GUIDE_CATALOG_2015_80", "MEM_REPLY_2828_2022"])
        elif is_solvent_like_product:
            warnings.append("【第2828项闭杯闪点缺失】产品名称/用途提示疑似含易燃溶剂制品，但第9节缺失有效闭杯闪点数据，无法判定是否落入《危化品目录》第2828项")
            reg_ids.extend(["GUIDE_CATALOG_2015_80", "MEM_REPLY_2828_2022"])

    seventy_assessment = None
    if mixture_triggered:
        completed_checks.append("混合物专项初筛与70%原则条件核查")
        if is_mixture is None:
            mixture_uncompleted.append("未能明确产品为纯物质还是混合物（is_mixture 为空），需人工确认")
            warnings.append("【纯品/混合物属性未明】未能确认该产品为纯物质还是混合物，请人工核对第3节")
            reg_ids.append("GUIDE_CATALOG_2015_80")

        if cbi_components:
            warnings.append(f"【商业保密组分复核】第3节含商业保密/未公开成分（{', '.join(cbi_components)}），系统无法核对其是否属于危化品目录")
            reg_ids.append("GUIDE_CATALOG_2015_80")
        if missing_cas_components:
            warnings.append(f"【组分缺CAS复核】组分（{', '.join(missing_cas_components)}）缺失 CAS 号，仅凭名称检索可能存在俗名漏检，请人工核对")
            reg_ids.append("CATALOG_2015_AND_ADJ")

        if confirmed_listed_count > 0:
            all_disclosed_listed = (len(components) > 0) and (confirmed_listed_count == len(components)) and not cbi_components
            if unknown_conc_count > 0 or unclear_unit_count > 0:
                seventy_assessment = {
                    "status": "UNDETERMINED_CONCENTRATION",
                    "listed_min_sum": round(listed_min_sum, 2),
                    "listed_max_sum": round(listed_max_sum, 2),
                    "note": "含目录列名危化品组分，但存在缺浓度或非百分比单位组分，无法自动核算 70% 原则，需合规专员按《实施指南》第5/6条判定",
                }
                warnings.append(f"【混合物70%原则复核】{seventy_assessment['note']}")
            elif all_disclosed_listed and listed_min_sum >= 70.0:
                seventy_assessment = {
                    "status": "LIKELY_MEETS_70_RULE",
                    "listed_min_sum": round(listed_min_sum, 2),
                    "listed_max_sum": round(listed_max_sum, 2),
                    "note": f"已披露主要成分均在《目录》且含量之和下限达 {listed_min_sum:.1f}%（≥70%），依据《实施指南》第5条原则上视同目录内危化品管理（经鉴定不属危化品确定原则的除外）",
                }
                warnings.append(f"【混合物70%原则触发】{seventy_assessment['note']}")
            elif listed_max_sum >= 70.0:
                seventy_assessment = {
                    "status": "CROSSES_70_THRESHOLD",
                    "listed_min_sum": round(listed_min_sum, 2),
                    "listed_max_sum": round(listed_max_sum, 2),
                    "note": f"已命中《目录》组分浓度之和区间为 [{listed_min_sum:.1f}%, {listed_max_sum:.1f}%]，跨越 70% 门槛，需合规专员按《实施指南》第5/6条最终定性",
                }
                warnings.append(f"【混合物70%原则跨界复核】{seventy_assessment['note']}")
            else:
                seventy_assessment = {
                    "status": "BELOW_70_REQUIRES_IDENTIFICATION",
                    "listed_min_sum": round(listed_min_sum, 2),
                    "listed_max_sum": round(listed_max_sum, 2),
                    "note": f"已命中《目录》组分浓度之和区间为 [{listed_min_sum:.1f}%, {listed_max_sum:.1f}%]（<70% 或含非目录主要组分），依据《实施指南》第6条须核查第2828项闭杯闪点标准及《化学品物理危险性鉴定与分类管理办法》鉴定与登记义务",
                }
                warnings.append(f"【混合物第6条鉴定分类复核】{seventy_assessment['note']}")
            reg_ids.append("GUIDE_CATALOG_2015_80")
        elif components and not mixture_uncompleted and coverage_counts["UNMATCHED_NO_CAS_UNVERIFIED"] == 0:
            seventy_assessment = {
                "status": "NO_CATALOG_COMPONENTS_FOUND",
                "listed_min_sum": 0.0,
                "listed_max_sum": 0.0,
                "note": "所有披露组分均已完成合法 CAS 校验与目录排查，未命中列名危化品条目；如无其他风险项，初审不无差别强推人工",
            }
        elif components and unmatched_components and (unknown_conc_count > 0 or max_sum < 95.0):
            seventy_assessment = {
                "status": "INCOMPLETE_MIXTURE_DISCLOSURE",
                "listed_min_sum": 0.0,
                "listed_max_sum": 0.0,
                "note": "混合物未命中目录列名组分，但配方披露不完整，无法排除未披露组分或整体理化危害，需人工复核",
            }

    mixture_audit = {
        "triggered": mixture_triggered,
        "mixture_status": mixture_status,
        "completed_checks": list(completed_checks),
        "uncompleted_checks": mixture_uncompleted,
        "cbi_components": cbi_components,
        "missing_cas_components": missing_cas_components,
        "unresolved_condition_components": unresolved_cond_components,
        "seventy_percent_assessment": seventy_assessment,
    }
    return mixture_audit, coverage_counts


def _build_partial_raw_findings(raw_text: str) -> dict:
    """当上游抽取 JSON 失败或超时，只要 raw_text 可用，依然抢救并保留独立原文解析与旧标扫描发现（支柱 #5）。"""
    sec = parse_sections_from_raw_text(raw_text)
    dep = scan_deprecated_standards(raw_text, [])
    partial_hard = []
    partial_warn = []
    if sec.get("available") and sec.get("confidence") == "HIGH":
        if sec["missing_sections"]:
            partial_hard.append(f"【上游原文抢救-16项缺失】缺少第 {sec['missing_sections']} 部分")
        if sec["empty_sections"]:
            partial_hard.append(f"【上游原文抢救-空壳章节】第 {sec['empty_sections']} 部分仅有标题无实质正文")
        if sec["out_of_order"]:
            partial_hard.append(f"【上游原文抢救-章节倒序】{'；'.join(sec['order_anomalies'])}")
    for hit in dep["active_hits"]:
        partial_warn.append(f"【上游原文抢救-旧法规】检测到 {hit['label']}：{hit['reason']}")
    return {
        "raw_text_available": sec.get("available", False),
        "section_confidence": sec.get("confidence", "NONE"),
        "partial_hard_errors": partial_hard,
        "partial_warnings": partial_warn,
    }


def _to_legacy_risk_level(audit_status: str) -> str:
    """
    兼容旧版 Dify 画布『打包飞书卡片』节点（其仅认 HIGH/MEDIUM/LOW，其他值会错误默认落入 RED 高危退回！）：
    - REJECT_NONCOMPLIANT -> HIGH（红卡 + @所有人）
    - PRECHECK_PASSED     -> LOW（绿卡）
    - 其余 4 态（SYSTEM_ERROR / EXTRACTION_FAILED / INSUFFICIENT_DATA / MANUAL_REVIEW_REQUIRED）
      均安全映射为 MEDIUM（橙卡，不 @所有人，不在旧画布误发红牌退回供应商，且 summary 明确写明真实状态）。
    """
    if audit_status == "REJECT_NONCOMPLIANT":
        return "HIGH"
    if audit_status == "PRECHECK_PASSED":
        return "LOW"
    return "MEDIUM"


def _to_v2_risk_level(audit_status: str) -> str:
    return {
        "REJECT_NONCOMPLIANT": "HIGH",
        "MANUAL_REVIEW_REQUIRED": "MEDIUM",
        "INSUFFICIENT_DATA": "INDETERMINATE",
        "EXTRACTION_FAILED": "EXTRACTION_ERROR",
        "SYSTEM_ERROR": "SYSTEM_ERROR",
        "PRECHECK_PASSED": "LOW",
    }.get(audit_status, "SYSTEM_ERROR")


def run_audit(
    sds_json: str,
    raw_text: str,
    catalog: dict | None,
    catalog_error: str | None = None,
    upstream_error: str | None = None,
    today: date | None = None,
) -> dict:
    today = today or date.today()

    if catalog is not None:
        catalog_error = catalog_snapshot_error(catalog)
    if catalog is None or catalog_error:
        return _build_system_error_result(
            error_code="CATALOG_UNAVAILABLE",
            message=f"本地规则引擎目录索引未就绪：{catalog_error or '未加载'}",
            coverage="目录未加载",
            partial=_build_partial_raw_findings(raw_text),
        )

    counts = (catalog.get("meta") or {}).get("counts") or {}
    coverage = (
        f"已加载 {len(catalog['entries'])} 条目录记录"
        f"（含 {counts.get('total_sub_items', 0)} 条子规格、{counts.get('unique_cas', 0)} 个唯一CAS、"
        f"{counts.get('highly_toxic_entries', 0)} 条独立剧毒标注；含2015版+2022第8号+2026第3号公告）"
    )

    if upstream_error and str(upstream_error).strip():
        return _build_system_error_result(
            error_code="UPSTREAM_NODE_ERROR",
            message=f"上游文档提取或抽取节点报错（非供应商责任）：{upstream_error}",
            coverage=coverage,
            partial=_build_partial_raw_findings(raw_text),
        )

    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (sds_json or "").strip(), flags=re.I)
    if not cleaned:
        return _build_system_error_result(
            error_code="EMPTY_EXTRACTION_JSON",
            message="上游大模型未返回结构化抽取 JSON（系统/模型超时或空响应，非供应商责任）",
            coverage=coverage,
            partial=_build_partial_raw_findings(raw_text),
        )
    try:
        raw_obj = json.loads(cleaned)
    except Exception as e:
        return _build_system_error_result(
            error_code="JSON_PARSE_ERROR",
            message=f"结构化抽取 JSON 解析失败（模型输出格式损坏，非供应商责任）：{e}",
            coverage=coverage,
            partial=_build_partial_raw_findings(raw_text),
        )
    if not isinstance(raw_obj, dict):
        return _build_system_error_result(
            error_code="INVALID_ROOT_SCHEMA",
            message=f"结构化抽取顶层必须是 JSON 对象(dict)，实际收到 {type(raw_obj).__name__}",
            coverage=coverage,
            partial=_build_partial_raw_findings(raw_text),
        )

    data, schema_errors = validate_and_normalize_schema(raw_obj)

    hard_errors: list[str] = []
    warnings: list[str] = []
    insufficient_reasons: list[str] = []
    unverified_checks: list[str] = []
    extraction_anomalies: list[str] = []
    catalog_hits: list[str] = []
    component_details: list[dict] = []
    completed_checks: list[str] = []
    human_boundaries: list[str] = []
    reg_ids: list[str] = []

    if schema_errors:
        extraction_anomalies.extend(f"【抽取结构类型异常】{e}" for e in schema_errors)

    # 1. 独立解析 raw_text 并执行双向交叉核验（先执行核验，再做三元归因！）
    section_info = parse_sections_from_raw_text(raw_text)
    cross_verify = cross_verify_extraction(data, raw_text, section_info)
    field_anomalies = cross_verify["field_anomalies"]
    if cross_verify["extraction_anomalies"]:
        extraction_anomalies.extend(cross_verify["extraction_anomalies"])
    if cross_verify["unverified_items"]:
        unverified_checks.extend(cross_verify["unverified_items"])
    if cross_verify["executed"]:
        completed_checks.append("双向原文交叉核验(raw_text⇄sds_json)")

    # 2. 必填身份字段检查（严格区分“原文有但模型漏提” vs “原文真实缺失”）
    if is_placeholder_text(data.get("product_name_cn")) and not field_anomalies.get("product_name"):
        insufficient_reasons.append("原文与抽取均缺失产品名称（product_name_cn），无法确认审核对象身份")
    if is_placeholder_text(data.get("supplier_name")) and not field_anomalies.get("supplier_name"):
        insufficient_reasons.append("原文与抽取均缺失供应商名称（supplier_name），无法确认责任主体")

    # 3. 模块1：16节结构/顺序/空壳 + 第2节实质内容 + 日期合法性
    check_sections_and_dates(
        data, raw_text, section_info, field_anomalies, today,
        hard_errors, warnings, insufficient_reasons, unverified_checks, reg_ids, completed_checks,
    )

    # 4. 模块2：作废国标与已废止法规语境化扫描
    sec15_body = (section_info.get("section_bodies") or {}).get(15)
    dep_res = scan_deprecated_standards(raw_text, data.get("cited_standards"), sec15_body)
    if section_info.get("available") or data.get("cited_standards"):
        completed_checks.append("作废国标与废止法规语境化扫描")
    for hit in dep_res["active_hits"]:
        warnings.append(f"【旧法规/旧标准】检测到 {hit['label']}：{hit['reason']}")
        reg_ids.extend(hit["reg_ids"])

    # 5. 模块3：中国大陆 24h 应急电话（若电话被模型漏提或错提，不归责供应商）
    phone_res = check_emergency_phone(
        data.get("emergency_phone_raw"),
        bool(field_anomalies.get("emergency_phone")),
        hard_errors, warnings, reg_ids, completed_checks, human_boundaries,
    )

    # 6. 模块4：理化合理性 + GB 30000.7-2013 易燃液体勾稽
    sec9_body = (section_info.get("section_bodies") or {}).get(9, "")
    phys_state, fp_info = check_physical_and_flammable(
        data, sec9_body, field_anomalies, hard_errors, warnings, reg_ids, completed_checks,
    )

    # 7. 模块5：成分/CAS/名称一致性/条件化目录/数据库覆盖分级/第2828项/柴油/混合物审核
    mixture_audit, coverage_counts = check_components_catalog_and_mixture(
        data, raw_text, phys_state, fp_info, field_anomalies, catalog,
        hard_errors, warnings, insufficient_reasons, unverified_checks,
        catalog_hits, component_details, reg_ids, completed_checks, human_boundaries,
    )

    # 8. 6 态独立审核状态机裁决（绝不允许在缺核验/有抽取异常/有未知状态时默认放行！）
    mandatory_checks_ok = (
        section_info.get("available")
        and section_info.get("confidence") == "HIGH"
        and cross_verify["executed"]
        and not insufficient_reasons
        and not extraction_anomalies
        and not schema_errors
    )

    if hard_errors:
        audit_status = "REJECT_NONCOMPLIANT"
    elif extraction_anomalies or schema_errors:
        audit_status = "EXTRACTION_FAILED"
    elif insufficient_reasons:
        audit_status = "INSUFFICIENT_DATA"
    elif blocking_warning_items(warnings) or unverified_checks or not mandatory_checks_ok:
        audit_status = "MANUAL_REVIEW_REQUIRED"
    else:
        audit_status = "PRECHECK_PASSED"

    legacy_risk = _to_legacy_risk_level(audit_status)
    v2_risk = _to_v2_risk_level(audit_status)
    reg_refs = get_regulation_refs(reg_ids, compact=True)

    # 生成精简 rag_query（兼容旧版 Dify 知识检索节点，防 6KB 载荷塞爆查询框）
    query_tags = []
    for item in (hard_errors + warnings + catalog_hits)[:5]:
        m_tag = re.search(r"【([^】]+)】", item)
        if m_tag and m_tag.group(1) not in query_tags:
            query_tags.append(m_tag.group(1))
    rag_query = " ".join(query_tags)[:240] or "SDS 16项 应急电话 危化品目录 易燃液体"

    summary = (
        f"状态:{audit_status}({STATUS_CN_MAP[audit_status]}) | V2级别:{v2_risk} | "
        f"供应商高危:{len(hard_errors)}条 | 模型抽取异常:{len(extraction_anomalies)}条 | "
        f"提醒:{len(warnings)}条 | 资料不足:{len(insufficient_reasons)}条 | "
        f"未核验:{len(unverified_checks)}条 | 命中目录:{len(catalog_hits)}条"
    )

    return {
        "schema_version": "2.3.0",
        "semantic_source": {
            str(section): body for section, body in section_info.get("section_bodies", {}).items()
            if section in (2, 5, 6, 9, 10, 14) and body and not section_info.get("layout_ambiguous")
        },
        "semantic_source_pages": {
            str(section): sorted({fragment["page"] for fragment in fragments if fragment.get("page") is not None})
            for section, fragments in section_info.get("section_fragments", {}).items()
            if section in (2, 5, 6, 9, 10, 14)
        },
        "audit_date": today.isoformat(),
        "product": data.get("product_name_cn"),
        "supplier": data.get("supplier_name"),
        "audit_status": audit_status,
        "audit_status_cn": STATUS_CN_MAP[audit_status],
        "risk_level": legacy_risk,         # 严格兼容旧版 Dify 节点（仅 HIGH / MEDIUM / LOW）
        "v2_risk_level": v2_risk,          # 精确 6 态分级（供 /finalize 与新客户端读取）
        "is_system_error": False,
        "summary": summary,
        "rag_query": rag_query,
        "hard_errors": hard_errors,
        "extraction_anomalies": extraction_anomalies,
        "warnings": warnings,
        "blocking_warnings": blocking_warning_items(warnings),
        "insufficient_data_reasons": insufficient_reasons,
        "unverified_checks": unverified_checks,
        "schema_errors": schema_errors,
        "completed_checks": completed_checks,
        "human_verification_boundaries": list(dict.fromkeys(human_boundaries)),
        "catalog_ready": True,
        "catalog_hits": catalog_hits,
        "catalog_coverage": coverage,
        "database_coverage_summary": coverage_counts,
        "component_details": component_details,
        "mixture_audit": mixture_audit,
        "section_verification": {
            "available": section_info["available"],
            "confidence": section_info["confidence"],
            "sections_present": section_info["sections_present"],
            "missing_sections": section_info["missing_sections"],
            "duplicate_sections": section_info["duplicate_sections"],
            "out_of_order": section_info["out_of_order"],
            "order_anomalies": section_info["order_anomalies"],
            "empty_sections": section_info["empty_sections"],
            "layout_ambiguous": section_info.get("layout_ambiguous", False),
        },
        "bidirectional_verification": {
            "executed": cross_verify["executed"],
            "field_anomalies": field_anomalies,
            "anomaly_count": len(extraction_anomalies),
        },
        "historical_standard_mentions": dep_res["historical_mentions"],
        "phone_verification": {"status": phone_res["status"], "candidate_count": len(phone_res.get("candidates") or [])},
        "physical_state_detected": phys_state,
        "flash_point_parsed": fp_info,
        "regulation_refs": reg_refs,
    }


def _build_system_error_result(error_code: str, message: str, coverage: str, partial: dict | None = None) -> dict:
    partial = partial or {}
    p_hard = partial.get("partial_hard_errors") or []
    p_warn = partial.get("partial_warnings") or []
    return {
        "schema_version": "2.1.0",
        "product": None,
        "supplier": None,
        "audit_status": "SYSTEM_ERROR",
        "audit_status_cn": STATUS_CN_MAP["SYSTEM_ERROR"],
        "risk_level": "MEDIUM",          # 安全兼容旧版飞书节点（橙卡人工排查，不误发红牌退回供应商）
        "v2_risk_level": "SYSTEM_ERROR",
        "is_system_error": True,
        "error_code": error_code,
        "summary": f"状态:SYSTEM_ERROR(系统执行异常，非供应商责任) | 错误码:{error_code} | {message}",
        "rag_query": "SDS 系统异常 人工复核",
        "hard_errors": [],
        "extraction_anomalies": [],
        "warnings": [],
        "insufficient_data_reasons": [],
        "unverified_checks": [message],
        "schema_errors": [message],
        "completed_checks": [],
        "human_verification_boundaries": ["系统未能完成自动化审核，请排查流程/接口或直接转人工审查，切勿将系统故障归责于供应商"],
        "catalog_ready": coverage != "目录未加载",
        "catalog_hits": [],
        "catalog_coverage": coverage,
        "database_coverage_summary": {},
        "component_details": [],
        "mixture_audit": {"triggered": False, "mixture_status": "UNKNOWN", "completed_checks": [], "uncompleted_checks": [message]},
        "section_verification": {"available": partial.get("raw_text_available", False), "confidence": partial.get("section_confidence", "NONE")},
        "bidirectional_verification": {"executed": False, "field_anomalies": {}, "anomaly_count": 0},
        "partial_upstream_findings": {
            "preserved_hard_errors": p_hard,
            "preserved_warnings": p_warn,
        },
        "historical_standard_mentions": [],
        "phone_verification": {"status": "UNVERIFIED", "candidate_count": 0},
        "physical_state_detected": "UNKNOWN",
        "flash_point_parsed": {"present": False},
        "regulation_refs": [],
    }
