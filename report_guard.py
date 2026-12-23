"""根据裁决生成固定报告，过滤未登记的法规引用。

旧版 /guard-report 仍检查外部报告的引用和措辞，失败时回退到固定报告。
"""
import re

from regulation_registry import build_citation_allowlist, normalize_book_title, normalize_std_code

STD_CODE_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:GB(?:/T)?|GBZ|HG(?:/T)?|JT(?:/T)?|TJ|AQ(?:/T)?)\s*\d+(?:\.\d+)?(?:\s*[-—–－]\s*\d{2,4})?(?![A-Za-z0-9])",
    re.I,
)
BOOK_TITLE_RE = re.compile(r"《([^《》]{2,45})》")

# 检测报告正文与终审状态发生明显措辞矛盾
PROSE_PASS_RE = re.compile(r"(?:初审通过|符合全部合规要求|未发现任何违规|建议直接放行|准予入库)")
PROSE_PASS_NEG_RE = re.compile(r"(?:不得|禁止|未|不能|不可|无法|阻断|不予)(?:直接)?(?:初审通过|放行|准予入库)")
PROSE_HIGH_RE = re.compile(r"(?:高危退回|高危必改|高危拦截|致命冲突|致命安全冲突|明确不合格|退回供应商重编)")
PROSE_HIGH_NEG_RE = re.compile(r"(?:无高危|未发现(?:新的)?致命|不存在致命|非供应商|高危\s*[:：]?\s*0\s*条|高危必改项[\s\S]{0,12}无)")


def validate_text_citations(text: str, audit_obj: dict | None) -> dict:
    """
    校验文本中出现的所有中国国标/行标编号与《法规/标准书名》是否全部在权威白名单内。
    返回：{valid, checked_std_codes, checked_book_titles, invalid_std_codes, invalid_book_titles, errors}
    """
    allow = build_citation_allowlist(audit_obj)
    allowed_codes = allow["allowed_std_codes"]
    allowed_titles = allow["allowed_book_titles"]

    found_codes = []
    invalid_codes = []
    for m in STD_CODE_RE.finditer(text or ""):
        raw = m.group(0).strip()
        norm = normalize_std_code(raw)
        if norm not in found_codes:
            found_codes.append(norm)
        if norm not in allowed_codes and raw not in invalid_codes:
            invalid_codes.append(raw)

    found_titles = []
    invalid_titles = []
    for m in BOOK_TITLE_RE.finditer(text or ""):
        raw = m.group(1).strip()
        norm = normalize_book_title(raw)
        if norm not in found_titles:
            found_titles.append(norm)
        if norm not in allowed_titles and f"《{raw}》" not in invalid_titles:
            invalid_titles.append(f"《{raw}》")

    errors = []
    if invalid_codes:
        errors.append(f"检测到未登记或疑似虚构的标准编号：{', '.join(invalid_codes)}")
    if invalid_titles:
        errors.append(f"检测到未登记或疑似虚构的法规/文件书名：{', '.join(invalid_titles)}")

    return {
        "valid": not errors,
        "checked_std_codes": found_codes,
        "checked_book_titles": found_titles,
        "invalid_std_codes": invalid_codes,
        "invalid_book_titles": invalid_titles,
        "errors": errors,
    }


def sanitize_unregistered_citations(text: str, audit_obj: dict | None) -> str:
    """Hide unregistered citations in deterministic report evidence while retaining the finding."""
    allow = build_citation_allowlist(audit_obj)
    allowed_codes = allow["allowed_std_codes"]
    allowed_titles = allow["allowed_book_titles"]
    safe_text = str(text or "")

    def replace_code(match: re.Match) -> str:
        raw = match.group(0)
        return raw if normalize_std_code(raw) in allowed_codes else "【未登记标准号已隐藏】"

    def replace_title(match: re.Match) -> str:
        raw = match.group(1).strip()
        return match.group(0) if normalize_book_title(raw) in allowed_titles else "【未登记文件名已隐藏】"

    safe_text = STD_CODE_RE.sub(replace_code, safe_text)
    return BOOK_TITLE_RE.sub(replace_title, safe_text)


def check_report_status_consistency(report_text: str, final_status: str) -> list[str]:
    """检查大模型撰写的报告正文措辞是否与已锁定的终审状态自相矛盾。"""
    issues = []
    txt = report_text or ""
    if final_status in ("REJECT_NONCOMPLIANT", "SYSTEM_ERROR", "EXTRACTION_FAILED", "INSUFFICIENT_DATA"):
        for m in PROSE_PASS_RE.finditer(txt):
            ctx = txt[max(0, m.start() - 12) : min(len(txt), m.end() + 12)]
            if not PROSE_PASS_NEG_RE.search(ctx):
                issues.append(f"报告正文出现「{m.group(0)}」措辞，与终审状态 {final_status} 矛盾")
                break
    if final_status == "PRECHECK_PASSED":
        for m in PROSE_HIGH_RE.finditer(txt):
            ctx = txt[max(0, m.start() - 18) : min(len(txt), m.end() + 18)]
            if not PROSE_HIGH_NEG_RE.search(ctx):
                issues.append(f"终审状态为 PRECHECK_PASSED，但报告正文出现「{m.group(0)}」高危退回措辞，存在前后矛盾")
                break
    return issues


def render_deterministic_report(
    final_status: str,
    status_cn: str,
    action_hint: str,
    product: str | None,
    supplier: str | None,
    det_hard: list[str],
    sem_hard: list[str],
    extraction_anomalies: list[str],
    det_warn: list[str],
    sem_warn: list[str],
    insufficient_reasons: list[str],
    unverified_checks: list[str],
    downstream_errors: list[str],
    catalog_hits: list[str],
    regulation_refs: list[dict],
    human_boundaries: list[str],
    quarantine_notice: str | None = None,
) -> str:
    """
    基于唯一终审裁决与权威注册表确定性生成中文 Markdown 报告。
    仅引用经过验证的 regulation_refs，确保绝不含虚构法规，且完整保留上游全部已确认发现。
    """
    lines = [
        "# SDS 初审报告",
        "",
        f"**初审结果为{status_cn}**",
        f"- 产品名称为 {product or '未识别'}",
        f"- 供应商为 {supplier or '未识别'}",
        "",
        action_hint,
    ]

    if quarantine_notice:
        lines.extend(["", f"> {quarantine_notice} 给出以下系统报告供复核。"])

    if downstream_errors:
        lines.extend(["", "## 流程异常"])
        for e in downstream_errors:
            lines.append(f"- {e}")

    if extraction_anomalies:
        lines.extend(["", "## 抽取异常，需复核原文或重跑"])
        for x in extraction_anomalies:
            lines.append(f"- {x}")

    if det_hard or sem_hard:
        lines.extend(["", "## 规则确认的问题"])
        for x in det_hard:
            lines.append(f"- [规则核实] {x}")
        for x in sem_hard:
            lines.append(f"- [语义线索，待人工核实] {x}")

    if insufficient_reasons:
        lines.extend(["", "## 资料不足，需补充核查"])
        for x in insufficient_reasons:
            lines.append(f"- {x}")

    if det_warn or sem_warn:
        lines.extend(["", "## 需要复核的提醒"])
        for x in det_warn:
            lines.append(f"- [规则提醒] {x}")
        for x in sem_warn:
            lines.append(f"- [语义提醒] {x}")

    if catalog_hits:
        lines.extend(["", "## 目录匹配记录"])
        for x in catalog_hits:
            lines.append(f"- {x}")

    if unverified_checks or human_boundaries:
        lines.extend(["", "## 人工复核与能力边界"])
        for x in unverified_checks:
            lines.append(f"- [未完成自动核验] {x}")
        for x in human_boundaries:
            lines.append(f"- [系统边界] {x}")

    if regulation_refs:
        lines.extend(["", "## 本次规则引用"])
        for ref in regulation_refs:
            lines.append(f"- **{ref.get('code')}**（{ref.get('legal_level')}，{ref.get('status')}，生效日期为{ref.get('effective_date')}）")

    if final_status == "REJECT_NONCOMPLIANT" and (det_hard or sem_hard):
        lines.extend(["", "## 供应商沟通草稿，仅供人工复核后发出"])
        lines.append(f"贵司「{product or '化学品'}」的 SDS 需要进一步修订。请核对以下项目，并提供更新后的中文版 SDS。")
        for idx, item in enumerate(det_hard + sem_hard, start=1):
            lines.append(f"{idx}. {item}")
    elif final_status in ("SYSTEM_ERROR", "EXTRACTION_FAILED"):
        lines.extend(["", "## 内部处置提醒"])
        lines.append("本次异常源于系统执行或大模型抽取偏差，**请勿将本结果直接作为供应商违规退回依据**，请技术或合规专员核对原文后重审。")

    lines.extend(["", "本报告用于自动化初审与分诊，最终合规判断及进厂准入由企业授权人员确认。"])
    return "\n".join(lines)


def guard_report_output(
    llm_report_markdown: str | None,
    final_status: str,
    audit_obj: dict | None,
    deterministic_fallback: str,
) -> dict:
    """
    Stage 5 输出守卫：校验外部 LLM 润色报告的空值、法规引用白名单及状态措辞一致性。
    凡校验失败（空报告、虚构/未登记法规、措辞与终审状态冲突），一律隔离 LLM 正文并安全回退为确定性报告，
    确保虚构法规和矛盾措辞绝不进入正式报告及飞书卡片！
    """
    raw_md = (llm_report_markdown or "").strip()
    if len(raw_md) < 30:
        return {
            "passed": False,
            "quarantined": True,
            "reason": "报告生成正文为空或过短，已自动回退为系统确定性安全报告",
            "citation_check": {"valid": False, "errors": ["报告正文为空"]},
            "consistency_errors": [],
            "safe_report_body": deterministic_fallback,
        }

    cit_res = validate_text_citations(raw_md, audit_obj)
    cons_errors = check_report_status_consistency(raw_md, final_status)
    all_errors = list(cit_res["errors"]) + cons_errors

    if all_errors:
        internal_reason = "；".join(all_errors)
        public_quarantine_notice = (
            "大模型生成的原稿未通过输出守卫校验（包含未登记/疑似虚构的法规标准引用或与终审状态矛盾的措辞），"
            "系统已隔离原稿，正式报告与飞书卡片已安全回退为仅含权威注册表条文的确定性报告（拦截明细见内部审计字段 report_guard）。"
        )
        return {
            "passed": False,
            "quarantined": True,
            "reason": public_quarantine_notice,
            "internal_detail": internal_reason,
            "citation_check": cit_res,
            "consistency_errors": cons_errors,
            "safe_report_body": deterministic_fallback,
        }

    return {
        "passed": True,
        "quarantined": False,
        "reason": None,
        "citation_check": cit_res,
        "consistency_errors": [],
        "safe_report_body": raw_md,
    }
