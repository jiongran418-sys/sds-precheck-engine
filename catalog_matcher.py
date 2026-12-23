"""
危化品目录加载、完整性验证、CAS 校验与身份一致性检查、多候选匹配、条件化浓度评估与数据库覆盖状态分级。
"""
import hashlib
import json
import os
import re
import unicodedata
from pathlib import Path

DEFAULT_INDEX_PATH = Path(os.environ.get("HAZARD_CATALOG_PATH", Path(__file__).with_name("cn_hazard_catalog_index.json")))

# 固定回归基线的内容指纹。更新目录须独立核对来源并重跑回归，不能从待加载文件读取预期值。
CATALOG_SCHEMA = "2.0.0"
CATALOG_SHA256 = "2667bf88f8eea936c13de22e99f4657076ca0f097fb02cc1088ee9a9e6ca4bcf"

CBI_PLACEHOLDER_PATTERNS = (
    "商业秘密", "商业保密", "保密", "机密", "未公开", "专有", "专利成分",
    "trade secret", "proprietary", "confidential", "cbi", "withheld", "undisclosed",
)
EMPTY_CAS_TOKENS = {
    "", "无", "无资料", "不适用", "无cas", "无cas号", "未分配", "未列出",
    "n/a", "na", "none", "null", "nil", "-", "—", "－", "--", "/", "not applicable", "not available",
}
NON_PERCENT_UNIT_RE = re.compile(r"\b(?:mg/l|mg/kg|g/l|g/ml|ug/l|μg/l|ppm|ppb|mol/l|mmol/l)\b|\b\d+(?:\.\d+)?\s*[mn]\b", re.I)
CN_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
STRIP_SUFFIXES = ("水溶液", "稀溶液", "浓溶液", "溶液", "稀释液", "混合液", "混合物", "液体", "气体", "固体", "粉末", "无水", "工业级", "试剂级", "分析纯")


def normalize_name_key(text: str) -> str:
    s = unicodedata.normalize("NFKC", text or "").strip().lower()
    s = re.sub(r"\s+", " ", s)
    return s


def strip_trailing_brackets(name: str) -> str:
    s = unicodedata.normalize("NFKC", name or "").strip()
    s = re.sub(r"[\[［【][^\]］】]+[\]］】]\s*$", "", s).strip()
    return s


def strip_parentheses(name: str) -> str:
    s = unicodedata.normalize("NFKC", name or "").strip()
    return re.sub(r"[（(][^）)]*[）)]", "", s).strip()


def catalog_snapshot_error(catalog: dict) -> str | None:
    """同时保护文件加载和直接传字典的审核入口。忽略本地路径与 JSON 排版。"""
    if not isinstance(catalog, dict) or not isinstance(catalog.get("meta"), dict):
        return "目录缺少元数据"
    meta = catalog["meta"]
    if meta.get("schema_version") != CATALOG_SCHEMA:
        return "目录结构版本与审核基线不符"
    entries = catalog.get("entries")
    counts = meta.get("counts")
    if not isinstance(entries, dict) or not entries or not isinstance(counts, dict):
        return "目录条目或统计缺失"
    if len(entries) != counts.get("total_entries"):
        return "目录实际条数与声明不一致"
    try:
        snapshot = {k: v for k, v in catalog.items() if k != "path"}
        data = json.dumps(snapshot, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        digest = hashlib.sha256(data.encode("utf-8")).hexdigest()
    except (TypeError, ValueError, RecursionError):
        return "目录格式无效"
    if digest != CATALOG_SHA256:
        return "目录内容与已核验的回归基线不符，已暂停审核"
    return None


def load_and_verify_catalog(path: Path = DEFAULT_INDEX_PATH) -> tuple[dict | None, str | None]:
    """加载 V2 目录索引并执行结构与反向索引完整性验证。"""
    try:
        if not path.exists():
            return None, f"目录索引文件不存在: {path}"
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None, "目录索引顶层结构不是 JSON 对象"
        meta = raw.get("meta")
        entries = raw.get("entries")
        by_cas = raw.get("by_cas")
        by_name_exact = raw.get("by_name_exact")
        by_name_base = raw.get("by_name_base")
        if not all(isinstance(x, dict) for x in (meta, entries, by_cas, by_name_exact, by_name_base)):
            return None, "目录索引缺少必需结构（需为 V2 结构化索引）"
        if len(entries) == 0:
            return None, "目录索引 entries 为空"
        for idx_name, idx_map in (("by_cas", by_cas), ("by_name_exact", by_name_exact), ("by_name_base", by_name_base)):
            for k, v in idx_map.items():
                if not isinstance(v, list):
                    return None, f"目录索引 {idx_name}[{k}] 不是列表类型，存在覆盖风险"
                for eid in v:
                    if eid not in entries:
                        return None, f"目录索引 {idx_name}[{k}] 引用了不存在的条目 {eid}"
        error = catalog_snapshot_error(raw)
        if error:
            return None, error
        return {
            "meta": meta,
            "footnotes": raw.get("footnotes", []),
            "entries": entries,
            "by_cas": by_cas,
            "by_name_exact": by_name_exact,
            "by_name_base": by_name_base,
            "path": str(path),
        }, None
    except Exception as e:
        return None, f"加载目录索引失败: {e}"


def is_cbi_text(text: str) -> bool:
    s = unicodedata.normalize("NFKC", text or "").strip().lower()
    if not s:
        return False
    return any(p in s for p in CBI_PLACEHOLDER_PATTERNS)


def normalize_and_validate_cas(cas_raw: str | None) -> dict:
    """解析与校验 CAS 号（格式 + 前导零归一化 + 模10校验位）。"""
    raw = unicodedata.normalize("NFKC", str(cas_raw or "")).strip()
    low = raw.lower()
    if low in EMPTY_CAS_TOKENS:
        return {"status": "MISSING", "raw": raw, "normalized": None, "leading_zeros_stripped": False}
    if is_cbi_text(raw):
        return {"status": "CBI", "raw": raw, "normalized": None, "leading_zeros_stripped": False}

    cleaned = re.sub(r"^(?:cas\s*(?:no\.?|号|号码)?\s*[:：]?\s*)", "", raw, flags=re.I).strip()
    cleaned = re.sub(r"[—–－‐‑]", "-", cleaned)
    cleaned = re.sub(r"\s*-\s*", "-", cleaned)

    m_full = re.fullmatch(r"(\d+)-(\d{2})-(\d)", cleaned)
    if not m_full:
        return {"status": "INVALID_FORMAT", "raw": raw, "normalized": None, "leading_zeros_stripped": False}

    seg1, seg2, seg3 = m_full.groups()
    leading_zeros_stripped = False
    seg1_norm = seg1.lstrip("0") or "0"
    if seg1_norm != seg1:
        leading_zeros_stripped = True
    if not (2 <= len(seg1_norm) <= 7):
        return {"status": "INVALID_FORMAT", "raw": raw, "normalized": None, "leading_zeros_stripped": leading_zeros_stripped}

    norm_cas = f"{seg1_norm}-{seg2}-{seg3}"
    digits = f"{seg1_norm}{seg2}{seg3}"
    body, check_digit = digits[:-1], int(digits[-1])
    total = sum(int(d) * idx for idx, d in enumerate(reversed(body), start=1))
    if (total % 10) != check_digit:
        return {
            "status": "INVALID_CHECKSUM",
            "raw": raw,
            "normalized": norm_cas,
            "leading_zeros_stripped": leading_zeros_stripped,
        }
    return {
        "status": "VALID",
        "raw": raw,
        "normalized": norm_cas,
        "leading_zeros_stripped": leading_zeros_stripped,
    }


def _name_variants(name: str) -> list[str]:
    s = unicodedata.normalize("NFKC", name or "").strip()
    if not s:
        return []
    parts = [p.strip() for p in re.split(r"[；;/、\n]+", s) if p.strip()]
    out = []
    for p in [s] + parts:
        for cand in (p, strip_trailing_brackets(p), strip_parentheses(strip_trailing_brackets(p))):
            c = normalize_name_key(cand)
            if c and c not in out:
                out.append(c)
            for suf in STRIP_SUFFIXES:
                if c.endswith(suf) and len(c) > len(suf) + 1:
                    trimmed = c[: -len(suf)].strip()
                    if trimmed and trimmed not in out:
                        out.append(trimmed)
                if c.startswith(suf) and len(c) > len(suf) + 1:
                    trimmed = c[len(suf) :].strip()
                    if trimmed and trimmed not in out:
                        out.append(trimmed)
    return out


def _entry_all_names(entry: dict) -> set[str]:
    names = set()
    for raw in [entry["name_raw"], entry["base_name"]] + list(entry.get("aliases") or []):
        names.update(_name_variants(raw))
    for sub in entry.get("sub_items") or []:
        for raw in [sub["name_raw"], sub["base_name"]] + list(sub.get("aliases") or []):
            names.update(_name_variants(raw))
    return names


def check_cas_name_consistency(comp_name: str, cas_entry_ids: list[str], catalog: dict) -> dict:
    """核查组分名称与 CAS 命中目录条目的身份一致性。"""
    raw_name = (comp_name or "").strip()
    if not raw_name or raw_name == "未知组分":
        return {"status": "MISSING_NAME", "detail": "组分缺少名称，无法与 CAS 交叉核对身份"}

    entries = catalog["entries"]
    comp_vars = _name_variants(raw_name)
    matched_entry_names = set()
    for eid in cas_entry_ids:
        matched_entry_names.update(_entry_all_names(entries[eid]))

    for cv in comp_vars:
        if cv in matched_entry_names:
            return {"status": "CONSISTENT", "detail": None}
        if len(cv) >= 2 and CN_CHAR_RE.search(cv):
            for en in matched_entry_names:
                if len(en) >= 2 and (cv in en or en in cv):
                    longer, shorter = (en, cv) if len(en) >= len(cv) else (cv, en)
                    rest = longer.replace(shorter, "", 1)
                    if rest in {"", "溶液", "水溶液", "无水", "异构体", "异构体混合物", "混合物", "高", "稀", "浓", "纯", "液体", "气体", "固体", "粉", "晶体"}:
                        return {"status": "CONSISTENT", "detail": None}

    if not CN_CHAR_RE.search(raw_name):
        return {
            "status": "UNVERIFIED_NON_CHINESE",
            "detail": f"组分名称「{raw_name}」为非中文表述，当前仅收录中文目录名称，无法自动验证其与 CAS 的身份一致性，需人工核对",
        }

    name_lookup_ids = set()
    by_exact = catalog["by_name_exact"]
    by_base = catalog["by_name_base"]
    for cv in comp_vars:
        name_lookup_ids.update(by_exact.get(cv, []))
        name_lookup_ids.update(by_base.get(cv, []))

    cas_id_set = set(cas_entry_ids)
    if name_lookup_ids and not (name_lookup_ids & cas_id_set):
        name_names = [f"{entries[eid]['display_seq']} {entries[eid]['name_raw']} (CAS:{','.join(entries[eid]['cas_list']) or '无'})" for eid in sorted(name_lookup_ids)[:2]]
        cas_names = [f"{entries[eid]['display_seq']} {entries[eid]['name_raw']}" for eid in cas_entry_ids[:2]]
        return {
            "status": "HARD_CONFLICT" if catalog["by_name_exact"].get(normalize_name_key(raw_name)) or catalog["by_name_base"].get(normalize_name_key(raw_name)) else "SUSPICIOUS_MISMATCH",
            "detail": (
                f"组分名称「{raw_name}」在目录中对应 {' / '.join(name_names)}，"
                f"但所填 CAS 实际指向 {' / '.join(cas_names)}，存在明确的 CAS 与物质名称张冠李戴冲突"
            ),
            "name_matched_entries": sorted(name_lookup_ids),
        }

    cas_names = [f"{entries[eid]['display_seq']} {entries[eid]['name_raw']}" for eid in cas_entry_ids[:2]]
    return {
        "status": "SUSPICIOUS_MISMATCH",
        "detail": f"组分名称「{raw_name}」与 CAS 对应的目录品名（{' / '.join(cas_names)}）及官方别名不一致，可能为未收录俗名/商品名或 CAS 填错，需人工核实",
    }


def parse_concentration_interval(conc_raw: str | None, c_min, c_max) -> dict:
    raw = unicodedata.normalize("NFKC", str(conc_raw or "")).strip()
    if raw and NON_PERCENT_UNIT_RE.search(raw) and "%" not in raw and "％" not in raw:
        return {
            "status": "UNCLEAR_UNIT_OR_BASIS",
            "raw": raw,
            "lo": None,
            "hi": None,
            "lo_inclusive": True,
            "hi_inclusive": True,
            "reason": f"浓度表述「{raw}」为非百分比单位或基准不明确（如 mg/L、ppm、mol/L），无法直接与目录百分比阈值比对",
        }

    lo = float(c_min) if isinstance(c_min, (int, float)) and not isinstance(c_min, bool) else None
    hi = float(c_max) if isinstance(c_max, (int, float)) and not isinstance(c_max, bool) else None
    lo_inc, hi_inc = True, True

    norm_raw = raw.replace("≤", "<=").replace("≥", ">=").replace("～", "~").replace("－", "-")
    if norm_raw:
        if re.search(r"<\s*(?!=)", norm_raw):
            hi_inc = False
        if re.search(r">\s*(?!=)", norm_raw):
            lo_inc = False

    if lo is None and hi is None:
        m_range = re.search(r"(>=|>|<=|<)?\s*(\d+(?:\.\d+)?)\s*%?\s*(?:~|-|至|到)\s*(>=|>|<=|<)?\s*(\d+(?:\.\d+)?)\s*%", norm_raw)
        if m_range:
            lo = float(m_range.group(2))
            hi = float(m_range.group(4))
            lo_inc = m_range.group(1) != ">"
            hi_inc = m_range.group(3) != "<"
        else:
            m_single = re.search(r"(>=|>|<=|<)?\s*(\d+(?:\.\d+)?)\s*%", norm_raw)
            if m_single:
                op = m_single.group(1) or "="
                val = float(m_single.group(2))
                if op in (">", ">="):
                    lo, hi = val, 100.0
                    lo_inc = op == ">="
                    hi_inc = True
                elif op in ("<", "<="):
                    lo, hi = 0.0, val
                    lo_inc = True
                    hi_inc = op == "<="
                else:
                    lo, hi = val, val
                    lo_inc, hi_inc = True, True

    if lo is None and hi is None:
        return {
            "status": "MISSING",
            "raw": raw,
            "lo": None,
            "hi": None,
            "lo_inclusive": True,
            "hi_inclusive": True,
            "reason": "未提供有效百分比浓度数据",
        }

    if lo is None and hi is not None:
        lo = 0.0
        lo_inc = True
    elif hi is None and lo is not None:
        if norm_raw and re.search(r"(?:>=|>|以上|不低于|不少于)", norm_raw):
            hi = 100.0
            hi_inc = True
        else:
            hi = lo
            hi_inc = lo_inc

    return {
        "status": "OK",
        "raw": raw,
        "lo": lo,
        "hi": hi,
        "lo_inclusive": lo_inc,
        "hi_inclusive": hi_inc,
        "reason": None,
    }


def evaluate_condition(
    cond_parsed: dict,
    conc_interval: dict,
    comp_name: str = "",
    product_name: str = "",
    is_mixture: bool | None = None,
) -> dict:
    kind = (cond_parsed or {}).get("kind", "none")
    raw_cond = (cond_parsed or {}).get("raw")

    if kind == "none":
        return {"status": "MET_UNCONDITIONAL", "detail": "无附加浓度/物态限定条件"}
    if kind == "state_or_property":
        ctx = normalize_name_key(f"{product_name} {comp_name}")
        cond_key = normalize_name_key(raw_cond or "")
        if cond_key == "无水":
            if "无水" in ctx or "anhydrous" in ctx or (
                is_mixture is False
                and conc_interval.get("status") == "OK"
                and (conc_interval.get("lo") or 0) >= 99.0
            ):
                return {"status": "MET", "detail": "产品/组分明确为无水或高纯单组分（≥99%），满足目录「无水」限定条件"}
        elif cond_key in ("酸性的", "酸性") and ("酸性" in ctx or "acid" in ctx):
            return {"status": "MET", "detail": "品名明确标注为酸性，满足目录限定条件"}
        elif cond_key in ("碱性的", "碱性") and ("碱性" in ctx or "alkali" in ctx):
            return {"status": "MET", "detail": "品名明确标注为碱性，满足目录限定条件"}
        return {
            "status": "REQUIRES_OTHER_CONDITIONS",
            "detail": f"目录限定条件为「{raw_cond}」，需结合物态、含水率、酸碱性或储存形态人工确认",
        }
    if kind == "flash_point":
        return {
            "status": "REQUIRES_OTHER_CONDITIONS",
            "detail": f"目录限定条件为「{raw_cond}」，需结合第9节实测闭杯闪点确认",
        }

    c_min = cond_parsed.get("min_val")
    c_min_inc = cond_parsed.get("min_inclusive", True)
    c_max = cond_parsed.get("max_val")
    c_max_inc = cond_parsed.get("max_inclusive", True)
    extras = cond_parsed.get("extra_conditions") or []

    if c_min is None and c_max is None:
        return {
            "status": "REQUIRES_OTHER_CONDITIONS",
            "detail": f"目录限定条件为「{raw_cond}」，涉及其他组分/有效成分条件，需人工核实",
        }

    if conc_interval["status"] == "UNCLEAR_UNIT_OR_BASIS":
        return {"status": "UNCLEAR_UNIT_OR_BASIS", "detail": conc_interval["reason"]}
    if conc_interval["status"] == "MISSING":
        return {
            "status": "MISSING_CONCENTRATION",
            "detail": f"目录限定条件为「{raw_cond}」，但组分缺少浓度数据，无法判定是否满足阈值",
        }

    lo = conc_interval["lo"]
    hi = conc_interval["hi"]
    lo_inc = conc_interval["lo_inclusive"]
    hi_inc = conc_interval["hi_inclusive"]
    if lo > hi:
        return {"status": "UNCLEAR_UNIT_OR_BASIS", "detail": f"组分浓度下限({lo}%)大于上限({hi}%)，区间非法，无法评估目录阈值"}

    low_all_in = True
    if c_min is not None:
        if lo > c_min:
            low_all_in = True
        elif lo == c_min:
            low_all_in = c_min_inc or (not lo_inc)
        else:
            low_all_in = False

    high_all_in = True
    if c_max is not None:
        if hi < c_max:
            high_all_in = True
        elif hi == c_max:
            high_all_in = c_max_inc or (not hi_inc)
        else:
            high_all_in = False

    disjoint_below = False
    if c_min is not None:
        if hi < c_min:
            disjoint_below = True
        elif hi == c_min:
            disjoint_below = (not c_min_inc) or (not hi_inc)

    disjoint_above = False
    if c_max is not None:
        if lo > c_max:
            disjoint_above = True
        elif lo == c_max:
            disjoint_above = (not c_max_inc) or (not lo_inc)

    if disjoint_below or disjoint_above:
        return {"status": "NOT_MET", "detail": f"组分浓度区间 [{lo}%, {hi}%] 不满足目录限定条件「{raw_cond}」"}

    if low_all_in and high_all_in:
        if kind == "concentration_only" and not extras:
            return {"status": "MET", "detail": f"组分浓度 [{lo}%, {hi}%] 满足目录限定条件「{raw_cond}」"}
        return {
            "status": "REQUIRES_OTHER_CONDITIONS",
            "detail": f"主浓度 [{lo}%, {hi}%] 符合区间，但仍须确认其余目录条件「{'；'.join(extras)}」",
        }

    return {
        "status": "CROSSES_THRESHOLD",
        "detail": f"组分浓度区间 [{lo}%, {hi}%] 跨越目录限定条件「{raw_cond}」临界阈值，需按实际精确含量人工确认",
    }


def _evaluate_entry_specs(entry: dict, conc_interval: dict, is_mixture: bool | None, comp_name: str, product_name: str = "") -> dict:
    main_eval = evaluate_condition(
        entry.get("condition_parsed"), conc_interval,
        comp_name=comp_name, product_name=product_name, is_mixture=is_mixture,
    )
    sub_items = entry.get("sub_items") or []
    if not sub_items:
        return {
            "entry_id": entry["entry_id"],
            "display_seq": entry["display_seq"],
            "name_raw": entry["name_raw"],
            "is_highly_toxic": entry["is_highly_toxic"],
            "condition_status": main_eval["status"],
            "condition_detail": main_eval["detail"],
            "matched_spec": entry["name_raw"],
            "seq_anomaly_note": entry.get("seq_anomaly_note"),
        }

    sub_evals = [
        (sub, evaluate_condition(sub.get("condition_parsed"), conc_interval, comp_name=comp_name, product_name=product_name, is_mixture=is_mixture))
        for sub in sub_items
    ]

    solution_subs_with_conc = [
        (sub, ev)
        for sub, ev in sub_evals
        if "溶液" in sub["name_raw"] and sub["condition_parsed"]["kind"] in ("concentration_only", "multi_condition")
    ]
    is_likely_solution = (
        bool(is_mixture)
        or "溶液" in (comp_name or "")
        or (conc_interval["status"] == "OK" and conc_interval["hi"] is not None and conc_interval["hi"] < 95.0)
    )
    if main_eval["status"] == "MET_UNCONDITIONAL" and solution_subs_with_conc and is_likely_solution:
        sub, ev = solution_subs_with_conc[0]
        return {
            "entry_id": entry["entry_id"],
            "display_seq": entry["display_seq"],
            "name_raw": entry["name_raw"],
            "is_highly_toxic": sub["is_highly_toxic"],
            "condition_status": ev["status"],
            "condition_detail": f"产品疑似溶液/混合物形态，对照子规格「{sub['name_raw']}」评估：{ev['detail']}（注：纯品「{entry['name_raw']}」本身列名于目录）",
            "matched_spec": sub["name_raw"],
            "seq_anomaly_note": entry.get("seq_anomaly_note"),
        }

    all_candidates = [(entry["name_raw"], entry["is_highly_toxic"], main_eval)] + [
        (sub["name_raw"], sub["is_highly_toxic"], ev) for sub, ev in sub_evals
    ]
    priority = {
        "MET_UNCONDITIONAL": 0,
        "MET": 1,
        "CROSSES_THRESHOLD": 2,
        "REQUIRES_OTHER_CONDITIONS": 3,
        "MISSING_CONCENTRATION": 4,
        "UNCLEAR_UNIT_OR_BASIS": 5,
        "NOT_MET": 6,
    }
    all_candidates.sort(key=lambda x: priority.get(x[2]["status"], 99))
    best_name, best_toxic, best_ev = all_candidates[0]

    return {
        "entry_id": entry["entry_id"],
        "display_seq": entry["display_seq"],
        "name_raw": entry["name_raw"],
        "is_highly_toxic": best_toxic,
        "condition_status": best_ev["status"],
        "condition_detail": best_ev["detail"],
        "matched_spec": best_name,
        "seq_anomaly_note": entry.get("seq_anomaly_note"),
    }


def match_component_to_catalog(
    comp_name: str,
    cas_info: dict,
    conc_interval: dict,
    is_mixture: bool | None,
    catalog: dict,
    product_name: str = "",
) -> dict:
    """
    综合 CAS 与品名/别名查找所有候选目录条目，明确输出 coverage_status：
    - LISTED_CONDITION_MET / LISTED_CONDITION_NOT_MET / LISTED_CONDITION_UNRESOLVED / LISTED_MULTI_ENTRY_AMBIGUOUS
    - NOT_IN_CATALOG_VERIFIED_CAS（合法CAS已查全部目录，未单独列名；不代表无毒无害，须结合GHS与理化审核）
    - UNMATCHED_NO_CAS_UNVERIFIED（缺CAS且中文名称未命中目录 -> 无法判断，绝不当作安全通过）
    - UNMATCHED_CBI_UNDISCLOSED（商业保密 -> 资料不足/无法判断，绝不当作安全通过）
    - UNMATCHED_INVALID_CAS（CAS非法，未能完成CAS目录排查）
    """
    entries = catalog["entries"]
    by_cas = catalog["by_cas"]
    by_exact = catalog["by_name_exact"]
    by_base = catalog["by_name_base"]

    matched_via = None
    candidate_ids: list[str] = []
    name_consistency = {"status": "NOT_APPLICABLE", "detail": None}

    if cas_info["status"] == "VALID":
        c_ids = by_cas.get(cas_info["normalized"], [])
        if c_ids:
            matched_via = "CAS"
            candidate_ids = list(c_ids)
            name_consistency = check_cas_name_consistency(comp_name, candidate_ids, catalog)
        else:
            comp_vars = _name_variants(comp_name)
            name_hits = []
            for cv in comp_vars:
                for eid in by_exact.get(cv, []) + by_base.get(cv, []):
                    if eid not in name_hits:
                        name_hits.append(eid)
            if name_hits and CN_CHAR_RE.search(comp_name or ""):
                known_cas = {c for eid in name_hits for c in entries[eid].get("cas_list", [])}
                if known_cas and cas_info["normalized"] not in known_cas:
                    name_consistency = {
                        "status": "SUSPICIOUS_MISMATCH",
                        "detail": (
                            f"CAS「{cas_info['normalized']}」未在当前目录命中，名称检索仅关联到候选 {entries[name_hits[0]]['name_raw']}"
                            f"（CAS: {','.join(sorted(known_cas))}）。名称简化、别名或目录覆盖不足均可能造成差异，须核实身份，不能据此认定CAS填错或确认目录命中"
                        ),
                    }
            elif not CN_CHAR_RE.search(comp_name or "") and (comp_name or "").strip():
                name_consistency = {
                    "status": "UNVERIFIED_NON_CHINESE",
                    "detail": f"组分「{comp_name} ({cas_info['normalized']})」未在当前目录 CAS 索引中命中，且为非中文名称，当前中文目录无法校验名称与 CAS 身份一致性",
                }

    if not candidate_ids and cas_info["status"] in ("MISSING", "CBI"):
        norm_full = normalize_name_key(comp_name)
        exact_ids = by_exact.get(norm_full, [])
        if exact_ids:
            matched_via = "NAME_EXACT"
            candidate_ids = list(exact_ids)
        else:
            for cv in _name_variants(comp_name):
                ids = by_exact.get(cv, []) or by_base.get(cv, [])
                if ids:
                    matched_via = "NAME_BASE_OR_ALIAS"
                    candidate_ids = list(ids)
                    break

    if not candidate_ids:
        if cas_info["status"] == "CBI" or is_cbi_text(comp_name):
            cov_status = "UNMATCHED_CBI_UNDISCLOSED"
        elif cas_info["status"] == "MISSING":
            cov_status = "UNMATCHED_NO_CAS_UNVERIFIED"
        elif cas_info["status"] in ("INVALID_FORMAT", "INVALID_CHECKSUM"):
            cov_status = "UNMATCHED_INVALID_CAS"
        else:
            cov_status = "NOT_IN_CATALOG_VERIFIED_CAS"

        return {
            "matched": False,
            "matched_via": None,
            "name_consistency": name_consistency,
            "candidates": [],
            "selected": [],
            "resolved_status": "NOT_LISTED",
            "coverage_status": cov_status,
            "is_highly_toxic": False,
            "ambiguous_multi_entry": False,
        }

    evals = [
        _evaluate_entry_specs(entries[eid], conc_interval, is_mixture, comp_name, product_name=product_name)
        for eid in candidate_ids
    ]

    selected_evals = evals
    ambiguous_multi = False
    if len(evals) > 1:
        comp_vars = set(_name_variants(comp_name))
        name_narrowed = []
        for ev in evals:
            e_obj = entries[ev["entry_id"]]
            e_names = {normalize_name_key(e_obj["name_raw"]), normalize_name_key(e_obj["base_name"])} | {
                normalize_name_key(a) for a in e_obj.get("aliases") or []
            }
            if comp_vars & e_names:
                name_narrowed.append(ev)

        if len(name_narrowed) == 1:
            selected_evals = name_narrowed
        else:
            met_only = [ev for ev in evals if ev["condition_status"] in ("MET", "MET_UNCONDITIONAL")]
            not_met_only = [ev for ev in evals if ev["condition_status"] == "NOT_MET"]
            if len(met_only) == 1 and len(not_met_only) == len(evals) - 1:
                selected_evals = met_only
            else:
                ambiguous_multi = True
                selected_evals = evals

    if ambiguous_multi:
        has_any_toxic_candidate = any(ev["is_highly_toxic"] for ev in selected_evals)
        return {
            "matched": True,
            "matched_via": matched_via,
            "name_consistency": name_consistency,
            "candidates": evals,
            "selected": selected_evals,
            "resolved_status": "AMBIGUOUS_MULTI_ENTRY",
            "coverage_status": "LISTED_MULTI_ENTRY_AMBIGUOUS",
            "is_highly_toxic": False,
            "has_toxic_candidate": has_any_toxic_candidate,
            "ambiguous_multi_entry": True,
        }

    chosen = selected_evals[0]
    other_toxic_sibling = any(ev["entry_id"] != chosen["entry_id"] and ev["is_highly_toxic"] for ev in evals)
    c_stat = chosen["condition_status"]
    if c_stat in ("MET", "MET_UNCONDITIONAL"):
        cov_status = "LISTED_CONDITION_MET"
    elif c_stat == "NOT_MET":
        cov_status = "LISTED_CONDITION_NOT_MET"
    else:
        cov_status = "LISTED_CONDITION_UNRESOLVED"

    return {
        "matched": True,
        "matched_via": matched_via,
        "name_consistency": name_consistency,
        "candidates": evals,
        "selected": [chosen],
        "resolved_status": c_stat,
        "coverage_status": cov_status,
        "is_highly_toxic": bool(chosen["is_highly_toxic"]) and c_stat in ("MET", "MET_UNCONDITIONAL"),
        "has_toxic_candidate": bool(chosen["is_highly_toxic"]) or other_toxic_sibling,
        "other_toxic_sibling": other_toxic_sibling,
        "ambiguous_multi_entry": False,
    }
