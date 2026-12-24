"""统一裁决、固定报告和通知送达校验。

通过前核对规则层证据，校验模型的限定状态与逐字引文。
模型疑点转人工，下游失败保留规则已确认的问题。
通知结果单独返回，旧版外部报告检查接口保留。
"""
import json
import re

from raw_text_verifier import verify_quote_in_text
from rules import blocking_warning_items

from report_guard import (
    guard_report_output,
    render_deterministic_report,
    sanitize_unregistered_citations,
)

STATUS_CONFIG = {
    "SYSTEM_ERROR": {
        "risk_level": "SYSTEM_ERROR",
        "legacy_risk_level": "MEDIUM",
        "cn": "系统执行异常（非供应商责任）",
        "feishu_template": "purple",
        "feishu_title": "⚙️【系统异常】SDS 审核流程执行失败（非供应商退回）",
        "mention_all": False,
        "action_hint": "本次为系统解析、接口超时或模型结构契约异常，请技术/运营排查，切勿向供应商发送退回通知。",
    },
    "EXTRACTION_FAILED": {
        "risk_level": "EXTRACTION_ERROR",
        "legacy_risk_level": "MEDIUM",
        "cn": "模型抽取异常/漏提（非供应商违规）",
        "feishu_template": "yellow",
        "feishu_title": "⚠️【抽取异常】SDS 大模型抽取与原文不符（非供应商违规）",
        "mention_all": False,
        "action_hint": "双向原文核验发现模型漏提、错提或单位未换算，属模型抽取问题而非供应商违规，请复核原文或重跑抽取。",
    },
    "REJECT_NONCOMPLIANT": {
        "risk_level": "HIGH",
        "legacy_risk_level": "HIGH",
        "cn": "明确不合格（退回供应商整改）",
        "feishu_template": "red",
        "feishu_title": "🔴【高危退回】SDS 合规初审拦截预警",
        "mention_all": True,
        "action_hint": "存在经核实的高危合规缺陷或致命安全逻辑冲突，请采购/EHS 负责人拦截并退回供应商整改。",
    },
    "INSUFFICIENT_DATA": {
        "risk_level": "INDETERMINATE",
        "legacy_risk_level": "MEDIUM",
        "cn": "原文资料不足（无法判断，禁止放行）",
        "feishu_template": "yellow",
        "feishu_title": "🟠【资料不足】SDS 关键信息缺失，无法完成自动判定",
        "mention_all": False,
        "action_hint": "缺少必要基础字段、有效原文核验依据或存在未知阻断项，系统已阻断自动放行，请人工核查或补充完整文件。",
    },
    "MANUAL_REVIEW_REQUIRED": {
        "risk_level": "MEDIUM",
        "legacy_risk_level": "MEDIUM",
        "cn": "存在风险/待核验（转人工复核）",
        "feishu_template": "orange",
        "feishu_title": "🟡【需人工复核】SDS 初审发现风险、条件阈值或待确认事项",
        "mention_all": False,
        "action_hint": "未触发明确高危阻断，但存在中危提醒、条件阈值、语义一致性疑点或未核验边界，请合规专员人工复核。",
    },
    "PRECHECK_PASSED": {
        "risk_level": "LOW",
        "legacy_risk_level": "LOW",
        "cn": "必要检查已完成（初审通过）",
        "feishu_template": "green",
        "feishu_title": "🟢【初审通过】SDS 自动化预检未发现明显违规",
        "mention_all": False,
        "action_hint": "所有必要自动化规则与语义复核已完成且未发现异常；应急电话 24h 值守、代理授权及商业毒理评估仍以线下人工边界为准。",
    },
}

# Four user-facing outcomes keep workflow branching simple. Detailed final_status
# values remain in the payload for existing Dify nodes and audit logs.
FINAL_RESULT_GROUPS = {
    "PRECHECK_PASSED": ("PASSED", "初审通过"),
    "REJECT_NONCOMPLIANT": ("NONCOMPLIANT", "已确认不合规"),
    "MANUAL_REVIEW_REQUIRED": ("MANUAL_REVIEW", "人工复核"),
    "INSUFFICIENT_DATA": ("MANUAL_REVIEW", "人工复核"),
    "EXTRACTION_FAILED": ("MANUAL_REVIEW", "人工复核"),
    "SYSTEM_ERROR": ("SYSTEM_ERROR", "系统异常"),
}



SEMANTIC_CHECKS = {
    "fire_vs_incompatible": ("消防与禁配物", {5, 10}),
    "ghs_vs_transport": ("GHS与运输信息", {2, 14}),
    "translation_and_quality": ("限定章节的翻译一致性", {2, 5, 10, 14}),
    "label_consistency": ("分类与标签", {2}),
    "state_vs_spill": ("物态与泄漏处置", {6, 9}),
}
SEMANTIC_STATUSES = {"NORMAL", "CONFLICT", "WARNING", "UNVERIFIED", "NOT_APPLICABLE"}

BLOCKING_COVERAGE_STATUSES = {
    "UNMATCHED_NO_CAS_UNVERIFIED",
    "UNMATCHED_CBI_UNDISCLOSED",
    "UNMATCHED_INVALID_CAS",
    "UNMATCHED_EXTRACTION_ANOMALY",
    "LISTED_CONDITION_UNRESOLVED",
    "LISTED_MULTI_ENTRY_AMBIGUOUS",
}


def _strip_code_fences(text: str) -> str:
    return re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip(), flags=re.I)


def validate_audit_evidence_completeness(audit_obj: dict) -> list[str]:
    """
    反盲信上游校验（支柱 #3）：
    即使上游声称 audit_status=PRECHECK_PASSED / risk_level=LOW，也必须独立验证所有必要审核证据
    确实完整存在且无隐藏异常；否则禁止放行！
    """
    missing: list[str] = []
    if not isinstance(audit_obj, dict):
        return ["上游 /audit 返回不是 JSON 对象"]

    if not str(audit_obj.get("product") or "").strip():
        missing.append("缺少产品名称（product）")
    if not str(audit_obj.get("supplier") or "").strip():
        missing.append("缺少供应商名称（supplier）")
    if audit_obj.get("catalog_ready") is not True:
        missing.append("缺少目录就绪证明（catalog_ready != true）")

    sec = audit_obj.get("section_verification")
    if not isinstance(sec, dict) or sec.get("available") is not True or sec.get("confidence") != "HIGH":
        missing.append("缺少高置信度独立原文 16 节核验结果（section_verification）")
    else:
        if sec.get("missing_sections") or sec.get("empty_sections") or sec.get("out_of_order"):
            missing.append("section_verification 存在缺失、空壳或倒序章节，与通过状态矛盾")

    bi = audit_obj.get("bidirectional_verification")
    if not isinstance(bi, dict) or bi.get("executed") is not True:
        missing.append("未完成双向原文交叉核验（bidirectional_verification.executed != true）")
    elif (bi.get("anomaly_count") or 0) > 0:
        missing.append("bidirectional_verification 存在未清零的抽取异常")

    phone = audit_obj.get("phone_verification")
    if not isinstance(phone, dict) or phone.get("status") != "CN_FORMAT_DETECTED":
        missing.append("未提供有效中国大陆应急电话格式核验记录（phone_verification）")

    comps = audit_obj.get("component_details")
    if not isinstance(comps, list) or len(comps) == 0:
        missing.append("缺少逐组分核查记录（component_details 为空）")
    else:
        for c in comps:
            if isinstance(c, dict) and c.get("coverage_status") in BLOCKING_COVERAGE_STATUSES:
                missing.append(f"组分「{c.get('name')}」目录覆盖状态为 {c.get('coverage_status')}，不可自动通过")

    completed = audit_obj.get("completed_checks")
    if not isinstance(completed, list) or len(completed) < 4:
        missing.append("缺少完整 completed_checks 执行记录")

    return missing


def validate_semantic_audit(llm_output_raw: str | dict | None, audit_obj: dict | None) -> dict:
    """模型只提供每项状态及逐字引文，Python负责作用域、证据校验和报告措辞。"""
    result = {
        "status": "VALID", "schema_errors": [], "consistency_errors": [], "citation_errors": [],
        "semantic_hard_errors": [], "semantic_warnings": [], "semantic_unverified": [],
        "cross_section_checks": {},
    }
    if llm_output_raw is None or llm_output_raw == "":
        result.update(status="MISSING", schema_errors=["语义复核节点返回为空"])
        return result
    try:
        obj = llm_output_raw if isinstance(llm_output_raw, dict) else json.loads(_strip_code_fences(str(llm_output_raw)))
    except (ValueError, TypeError):
        result.update(status="PARSE_ERROR", schema_errors=["语义复核输出不是合法JSON"])
        return result
    if not isinstance(obj, dict) or not isinstance(obj.get("checks"), dict):
        result.update(status="SCHEMA_ERROR", schema_errors=["语义复核必须提供checks对象"])
        return result
    if set(obj) - {"checks", "report_markdown"} or set(obj["checks"]) != set(SEMANTIC_CHECKS):
        result["schema_errors"].append("checks必须且只能包含五项限定检查")
    sources = (audit_obj or {}).get("semantic_source") or {}
    for key, (label, allowed_sections) in SEMANTIC_CHECKS.items():
        check = obj["checks"].get(key)
        if not isinstance(check, dict) or set(check) != {"status", "evidence"}:
            result["schema_errors"].append(f"{key}必须且只能包含status及evidence")
            continue
        status, evidence = check["status"], check["evidence"]
        if not isinstance(status, str) or status not in SEMANTIC_STATUSES or not isinstance(evidence, list) or len(evidence) > 6:
            result["schema_errors"].append(f"{key}状态或证据数组类型非法")
            continue
        if status == "NOT_APPLICABLE" and key != "translation_and_quality":
            result["consistency_errors"].append(f"{label}必须完成对照或明确标为无法核查")
            continue
        valid_evidence = []
        for item in evidence:
            if not isinstance(item, dict) or set(item) != {"section", "quote"}:
                result["schema_errors"].append(f"{key}证据必须包含section整数与quote原文")
                continue
            section, quote = item["section"], item["quote"]
            if isinstance(quote, str):
                quote = " ".join(quote.split())
            if type(section) is not int or section not in allowed_sections or not isinstance(quote, str) or not 3 <= len(quote.strip()) <= 600:
                result["consistency_errors"].append(f"{label}存在越界章节或无效引文，已隔离")
            elif verify_quote_in_text(quote, sources.get(str(section), "")) is not True:
                result["consistency_errors"].append(f"{label}第{section}节引文未能逐字核实，已隔离")
            else:
                valid_evidence.append({"section": section, "quote": quote.strip()})
        seen = {item["section"] for item in valid_evidence}
        if status in {"NORMAL", "WARNING", "CONFLICT"}:
            complete = bool(seen) if key == "translation_and_quality" else seen == allowed_sections
            if not complete or len(valid_evidence) != len(evidence):
                result["consistency_errors"].append(f"{label}缺少对应章节的完整原文证据，不能采纳该状态")
                continue
        result["cross_section_checks"][key] = {"status": status, "evidence": valid_evidence}
        excerpts = " / ".join(f"第{item['section']}节‘{item['quote']}’" for item in valid_evidence)
        if status == "CONFLICT":
            result["semantic_hard_errors"].append(f"{label}存在模型提示的直接冲突，待人工核实。{excerpts}")
        elif status == "WARNING":
            result["semantic_warnings"].append(f"{label}存在模型提示的疑点，待人工核实。{excerpts}")
        elif status == "UNVERIFIED":
            result["semantic_unverified"].append(f"{label}未能完成语义核查，须人工复核。{excerpts}")
    for status, key in (("SCHEMA_ERROR", "schema_errors"), ("CONSISTENCY_ERROR", "consistency_errors"), ("CITATION_ERROR", "citation_errors")):
        if result[key]:
            result["status"] = status
            break
    return result


def _markdown_to_feishu(md: str) -> str:
    text = re.sub(r"^#{1,6}\s+(.+)$", r"**\1**", md or "", flags=re.M).strip()
    if len(text) > 3600:
        text = text[:3600] + "\n\n...（报告较长，飞书卡片已截断，完整内容请查看工作流输出）"
    return text


def finalize_decision(
    audit_body: str | dict | None,
    llm_semantic_output: str | dict | None = None,
    upstream_error: str | None = None,
    upstream_semantic_error: str | None = None,
) -> dict:
    """
    唯一权威终审裁决入口（Stage 4）。
    Stage 3 只提供结构化语义发现。状态和报告均由 Python 根据审核结果生成。
    旧版 Stage 5 /guard-report 仍保留，供仍在使用该节点的旧工作流兼容。
    """
    # 1. 解析并校验 Stage 2（/audit）结果
    if upstream_error and str(upstream_error).strip():
        return _build_final_envelope(
            final_status="SYSTEM_ERROR",
            product=None,
            supplier=None,
            det_hard=[],
            sem_hard=[],
            extraction_anomalies=[],
            det_warn=[],
            sem_warn=[],
            insufficient_reasons=[],
            unverified_checks=[],
            downstream_errors=[f"上游节点报错（非供应商责任）：{upstream_error}"],
            catalog_hits=[],
            regulation_refs=[],
            human_boundaries=["请排查上游节点故障，切勿向供应商发送退回通知"],
            audit_obj=None,
            sem_validation=None,
            report_guard_result=None,
            degraded_mode=True,
        )

    if isinstance(audit_body, dict):
        audit_obj = audit_body
    else:
        raw_audit = _strip_code_fences(str(audit_body or ""))
        if not raw_audit:
            return _build_final_envelope(
                final_status="SYSTEM_ERROR",
                product=None,
                supplier=None,
                det_hard=[],
                sem_hard=[],
                extraction_anomalies=[],
                det_warn=[],
                sem_warn=[],
                insufficient_reasons=[],
                unverified_checks=[],
                downstream_errors=["未收到规则引擎 /audit 输出"],
                catalog_hits=[],
                regulation_refs=[],
                human_boundaries=["规则引擎未返回结果，请检查本地 sds-engine 服务"],
                audit_obj=None,
                sem_validation=None,
                report_guard_result=None,
                degraded_mode=True,
            )
        try:
            audit_obj = json.loads(raw_audit)
        except Exception as e:
            return _build_final_envelope(
                final_status="SYSTEM_ERROR",
                product=None,
                supplier=None,
                det_hard=[],
                sem_hard=[],
                extraction_anomalies=[],
                det_warn=[],
                sem_warn=[],
                insufficient_reasons=[],
                unverified_checks=[],
                downstream_errors=[f"规则引擎 /audit 输出 JSON 解析失败：{e}"],
                catalog_hits=[],
                regulation_refs=[],
                human_boundaries=["规则引擎返回非 JSON 数据，请检查网关或容器日志"],
                audit_obj=None,
                sem_validation=None,
                report_guard_result=None,
                degraded_mode=True,
            )

    if not isinstance(audit_obj, dict):
        return _build_final_envelope(
            final_status="SYSTEM_ERROR",
            product=None,
            supplier=None,
            det_hard=[],
            sem_hard=[],
            extraction_anomalies=[],
            det_warn=[],
            sem_warn=[],
            insufficient_reasons=[],
            unverified_checks=[],
            downstream_errors=[f"规则引擎 /audit 顶层结构非法：{type(audit_obj).__name__}"],
            catalog_hits=[],
            regulation_refs=[],
            human_boundaries=[],
            audit_obj=None,
            sem_validation=None,
            report_guard_result=None,
            degraded_mode=True,
        )

    # 提取上游已确认的所有审核发现（无论后续是否降级，绝不丢失！）
    audit_status = str(audit_obj.get("audit_status") or "SYSTEM_ERROR")
    product = audit_obj.get("product")
    supplier = audit_obj.get("supplier")
    det_hard = list(audit_obj.get("hard_errors") or [])
    ext_anom = list(audit_obj.get("extraction_anomalies") or [])
    det_warn = list(audit_obj.get("warnings") or [])
    det_blocking_warn = list(audit_obj.get("blocking_warnings") or blocking_warning_items(det_warn))
    det_insuf = list(audit_obj.get("insufficient_data_reasons") or [])
    det_unver = list(audit_obj.get("unverified_checks") or [])
    catalog_hits = list(audit_obj.get("catalog_hits") or [])
    reg_refs = list(audit_obj.get("regulation_refs") or [])
    human_bounds = list(audit_obj.get("human_verification_boundaries") or [])

    # 若 /audit 本身处于 SYSTEM_ERROR，也保留其从 raw_text 抢救出的 partial_upstream_findings！
    if audit_status == "SYSTEM_ERROR" or audit_obj.get("is_system_error"):
        partial = audit_obj.get("partial_upstream_findings") or {}
        p_hard = list(partial.get("preserved_hard_errors") or [])
        p_warn = list(partial.get("preserved_warnings") or [])
        return _build_final_envelope(
            final_status="SYSTEM_ERROR",
            product=product,
            supplier=supplier,
            det_hard=p_hard,
            sem_hard=[],
            extraction_anomalies=ext_anom,
            det_warn=p_warn,
            sem_warn=[],
            insufficient_reasons=det_insuf,
            unverified_checks=det_unver,
            downstream_errors=[audit_obj.get("summary") or "上游规则引擎报告系统执行异常"],
            catalog_hits=catalog_hits,
            regulation_refs=reg_refs,
            human_boundaries=human_bounds or ["系统执行失败，请排查后重试，严禁归责供应商"],
            audit_obj=audit_obj,
            sem_validation=None,
            report_guard_result=None,
            degraded_mode=True,
        )

    # 2. 严格校验 Stage 3（语义审核）输出或捕获其超时/报错
    downstream_errors: list[str] = []
    degraded_mode = False

    if upstream_semantic_error and str(upstream_semantic_error).strip():
        degraded_mode = True
        downstream_errors.append(f"语义审核节点执行异常/超时（非供应商责任，已保留上游确定性规则发现）：{upstream_semantic_error}")
        sem_val = validate_semantic_audit(None, audit_obj)
        sem_val.update(status="UPSTREAM_ERROR", schema_errors=[], semantic_unverified=["语义复核节点超时或失败，跨章节语义核查未完成"])
    else:
        sem_val = validate_semantic_audit(llm_semantic_output, audit_obj)

    sem_hard = list(sem_val["semantic_hard_errors"])
    sem_warn = list(sem_val["semantic_warnings"])
    sem_unver = list(sem_val["semantic_unverified"])
    sem_status = sem_val["status"]

    if sem_status in ("MISSING", "PARSE_ERROR", "SCHEMA_ERROR"):
        degraded_mode = True
        downstream_errors.extend(sem_val["schema_errors"])
    if sem_val["consistency_errors"]:
        degraded_mode = True
        downstream_errors.extend(sem_val["consistency_errors"])
    if sem_val["citation_errors"]:
        degraded_mode = True
        downstream_errors.append("语义复核结果包含未登记或疑似虚构的法规引用，已由输出守卫拦截并转人工核对（明细见 semantic_validation.citation_errors）")

    verified_sem_hard = sem_hard

    # 3. 反盲信上游证据完整性核查（如果上游声称通过，但缺少必要审核证据 -> 禁止放行！）
    evidence_gaps: list[str] = []
    if audit_status == "PRECHECK_PASSED":
        evidence_gaps = validate_audit_evidence_completeness(audit_obj)
        if evidence_gaps:
            det_insuf.extend(f"【上游证据不完整】{g}" for g in evidence_gaps)

    # 模型提出的冲突尚无独立核实，保留为优先人工核查线索，不能直接归责供应商。
    semantic_high_risk_leads = [f"【语义高风险线索，待人工核实】{item}" for item in verified_sem_hard]
    verified_sem_hard = []

    # 4. 唯一终审状态裁决（严格优先级，下游失败继续保留上游已确认违规或抽取异常）
    all_unverified = det_unver + sem_unver + semantic_high_risk_leads
    if det_hard:
        # 即使下游语义节点失败，规则已确认的供应商高危发现仍保留。
        final_status = "REJECT_NONCOMPLIANT"
    elif ext_anom:
        final_status = "EXTRACTION_FAILED"
    elif sem_status in ("UPSTREAM_ERROR", "MISSING", "PARSE_ERROR", "SCHEMA_ERROR"):
        # 上游无已确认供应商违规，但下游语义节点超时/缺字段/类型损坏 -> SYSTEM_ERROR（绝不绿灯，绝不归责供应商）
        final_status = "SYSTEM_ERROR"
    elif det_insuf:
        final_status = "INSUFFICIENT_DATA"
    elif (
        det_blocking_warn
        or sem_warn
        or all_unverified
        or sem_val["consistency_errors"]
        or sem_val["citation_errors"]
        or audit_status != "PRECHECK_PASSED"
    ):
        final_status = "MANUAL_REVIEW_REQUIRED"
    else:
        final_status = "PRECHECK_PASSED"

    # Fixed-template reports also include source-derived findings. Hide unregistered
    # standards and document titles there so raw input cannot bypass the report guard.
    def safe_evidence_text(value):
        return sanitize_unregistered_citations(str(value or ""), audit_obj)

    product = safe_evidence_text(product) if product else product
    supplier = safe_evidence_text(supplier) if supplier else supplier
    det_hard = [safe_evidence_text(x) for x in det_hard]
    ext_anom = [safe_evidence_text(x) for x in ext_anom]
    det_warn = [safe_evidence_text(x) for x in det_warn]
    verified_sem_hard = [safe_evidence_text(x) for x in verified_sem_hard]
    sem_warn = [safe_evidence_text(x) for x in sem_warn]
    det_insuf = [safe_evidence_text(x) for x in det_insuf]
    all_unverified = [safe_evidence_text(x) for x in all_unverified]
    downstream_errors = [safe_evidence_text(x) for x in downstream_errors]
    catalog_hits = [safe_evidence_text(x) for x in catalog_hits]
    human_bounds = [safe_evidence_text(x) for x in human_bounds]

    # 5. 报告直接由确定性模板生成，模型只负责提出语义发现。
    return _build_final_envelope(
        final_status=final_status,
        product=product,
        supplier=supplier,
        det_hard=det_hard,
        sem_hard=verified_sem_hard,
        extraction_anomalies=ext_anom,
        det_warn=det_warn,
        sem_warn=sem_warn,
        insufficient_reasons=det_insuf,
        unverified_checks=all_unverified,
        downstream_errors=downstream_errors,
        catalog_hits=catalog_hits,
        regulation_refs=reg_refs,
        human_boundaries=human_bounds,
        audit_obj=audit_obj,
        sem_validation=sem_val,
        report_guard_result=None,
        degraded_mode=degraded_mode,
    )


def _build_final_envelope(
    final_status: str,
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
    audit_obj: dict | None,
    sem_validation: dict | None,
    report_guard_result: dict | None,
    degraded_mode: bool,
) -> dict:
    cfg = STATUS_CONFIG[final_status]
    result_category, result_category_cn = FINAL_RESULT_GROUPS[final_status]
    final_risk = cfg["risk_level"]
    total_hard = len(det_hard) + len(sem_hard)
    total_warn = len(det_warn) + len(sem_warn)

    degraded_tag = " | [已降级保留上游发现]" if degraded_mode else ""
    final_summary = (
        f"{result_category_cn} | 产品为{product or '未识别'} | 规则确认问题{len(det_hard)}条 | "
        f"抽取异常{len(extraction_anomalies)}条 | 提醒{total_warn}条 | "
        f"资料不足{len(insufficient_reasons)}条 | 待核查{len(unverified_checks)}条 | "
        f"流程异常{len(downstream_errors)}条 | 目录匹配{len(catalog_hits)}条{degraded_tag}"
    )

    quarantine_notice = report_guard_result["reason"] if (report_guard_result and report_guard_result.get("quarantined")) else None
    det_report = render_deterministic_report(
        final_status=final_status,
        status_cn=cfg["cn"],
        action_hint=cfg["action_hint"],
        product=product,
        supplier=supplier,
        det_hard=det_hard,
        sem_hard=sem_hard,
        extraction_anomalies=extraction_anomalies,
        det_warn=det_warn,
        sem_warn=sem_warn,
        insufficient_reasons=insufficient_reasons,
        unverified_checks=unverified_checks,
        downstream_errors=downstream_errors,
        catalog_hits=catalog_hits,
        regulation_refs=regulation_refs,
        human_boundaries=human_boundaries,
        quarantine_notice=quarantine_notice,
    )

    # 若外部 LLM 报告通过了全部守卫（非空 + 法规全合法 + 措辞不矛盾），则采用该报告正文；否则强制使用安全确定性报告！
    if report_guard_result and report_guard_result.get("passed"):
        chosen_body = report_guard_result["safe_report_body"]
        report_source = "LLM_GUARDED"
    else:
        chosen_body = det_report
        report_source = "DETERMINISTIC_FALLBACK" if report_guard_result else "DETERMINISTIC_DIRECT"

    final_report = chosen_body

    feishu_elements = [
        {"tag": "markdown", "content": f"**SDS 初审速览**\n{final_summary}"},
        {"tag": "hr"},
    ]
    if downstream_errors:
        ds_lines = "\n".join(f"- {x}" for x in downstream_errors[:5])
        feishu_elements.append({"tag": "markdown", "content": f"**流程/输出守卫告警（非供应商违规）**：\n{ds_lines}"})
        feishu_elements.append({"tag": "hr"})
    if extraction_anomalies:
        ex_lines = "\n".join(f"- {x}" for x in extraction_anomalies[:5])
        feishu_elements.append({"tag": "markdown", "content": f"**模型抽取异常（非供应商违规）**：\n{ex_lines}"})
        feishu_elements.append({"tag": "hr"})
    feishu_elements.append({"tag": "markdown", "content": _markdown_to_feishu(chosen_body)})
    if cfg["mention_all"]:
        feishu_elements.append({"tag": "hr"})
        feishu_elements.append({"tag": "markdown", "content": "<at id=all></at> 请采购/EHS 负责人及时拦截并退回供应商整改！"})
    elif final_status in ("SYSTEM_ERROR", "EXTRACTION_FAILED"):
        feishu_elements.append({"tag": "hr"})
        feishu_elements.append({"tag": "markdown", "content": f"**内部处置说明**：{cfg['action_hint']}"})

    feishu_card = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": cfg["feishu_title"]},
                "template": cfg["feishu_template"],
            },
            "elements": feishu_elements,
        },
    }

    return {
        "schema_version": "2.3.0",
        "final_status": final_status,
        "final_status_cn": cfg["cn"],
        "result_category": result_category,
        "result_category_cn": result_category_cn,
        "final_risk_level": final_risk,
        "legacy_risk_level": cfg["legacy_risk_level"],
        "degraded_mode": degraded_mode,
        "report_source": report_source,
        "product": product,
        "supplier": supplier,
        "final_summary": final_summary,
        "counts": {
            "deterministic_hard_errors": len(det_hard),
            "semantic_hard_errors": len(sem_hard),
            "total_hard_errors": total_hard,
            "extraction_anomalies": len(extraction_anomalies),
            "deterministic_warnings": len(det_warn),
            "semantic_warnings": len(sem_warn),
            "total_warnings": total_warn,
            "insufficient_data_reasons": len(insufficient_reasons),
            "unverified_checks": len(unverified_checks),
            "downstream_errors": len(downstream_errors),
            "catalog_hits": len(catalog_hits),
        },
        "merged_hard_errors": det_hard + sem_hard,
        "extraction_anomalies": extraction_anomalies,
        "merged_warnings": det_warn + sem_warn,
        "insufficient_data_reasons": insufficient_reasons,
        "unverified_checks": unverified_checks,
        "downstream_errors": downstream_errors,
        "catalog_hits": catalog_hits,
        "regulation_refs": regulation_refs,
        "semantic_validation": sem_validation,
        "report_guard": report_guard_result,
        "deterministic_report": det_report,
        "final_report": final_report,
        "feishu_payload": feishu_card,
        "feishu_payload_json": json.dumps(feishu_card, ensure_ascii=False),
        "rule_audit_status": audit_obj.get("audit_status") if audit_obj else "SYSTEM_ERROR",
    }


def apply_stage5_report_guard(
    finalize_obj: dict | None,
    llm_report_markdown: str | None,
    audit_obj: dict | None = None,
    upstream_report_error: str | None = None,
) -> dict:
    """
    独立 Stage 5 输出守卫（供解耦工作流中“可选 LLM 报告润色节点 -> POST /guard-report -> Stage 6 飞书推送”使用）：
    - 校验外部 LLM 润色正文是否为空、是否含虚构法规、是否与已锁定终审状态措辞矛盾；
    - 无论通过还是隔离回退，均同步重建一致的 final_status、final_report、feishu_payload 与 feishu_payload_json，
      确保 Stage 5 降级时绝不出现“状态已降级但飞书卡片仍为旧绿卡”的脱节！
    """
    base = finalize_obj if isinstance(finalize_obj, dict) else {}
    orig_status = str(base.get("final_status") or "MANUAL_REVIEW_REQUIRED")
    if orig_status not in STATUS_CONFIG:
        orig_status = "SYSTEM_ERROR"

    product = base.get("product") or (audit_obj.get("product") if isinstance(audit_obj, dict) else None)
    supplier = base.get("supplier") or (audit_obj.get("supplier") if isinstance(audit_obj, dict) else None)
    det_hard = list(base.get("merged_hard_errors") or [])
    ext_anom = list(base.get("extraction_anomalies") or [])
    det_warn = list(base.get("merged_warnings") or [])
    insuf = list(base.get("insufficient_data_reasons") or [])
    unver = list(base.get("unverified_checks") or [])
    ds_errs = list(base.get("downstream_errors") or [])
    cat_hits = list(base.get("catalog_hits") or [])
    reg_refs = list(base.get("regulation_refs") or (audit_obj.get("regulation_refs") if isinstance(audit_obj, dict) else []))
    human_bounds = list((audit_obj.get("human_verification_boundaries") if isinstance(audit_obj, dict) else []) or [])
    fallback_md = str(base.get("deterministic_report") or "")

    final_status = orig_status
    degraded = bool(base.get("degraded_mode"))

    if upstream_report_error and str(upstream_report_error).strip():
        degraded = True
        reason = f"报告润色节点超时/异常（已保留全部上游终审发现并回退确定性报告）：{upstream_report_error}"
        ds_errs.append(reason)
        guard_res = {
            "passed": False,
            "quarantined": True,
            "reason": reason,
            "citation_check": {"valid": False, "errors": [reason]},
            "consistency_errors": [],
            "safe_report_body": fallback_md,
        }
        if final_status == "PRECHECK_PASSED":
            final_status = "SYSTEM_ERROR"
    else:
        guard_res = guard_report_output(llm_report_markdown, final_status, audit_obj, fallback_md)
        if guard_res["quarantined"]:
            degraded = True
            ds_errs.append(guard_res["reason"])
            if final_status == "PRECHECK_PASSED":
                final_status = "SYSTEM_ERROR" if not (llm_report_markdown or "").strip() else "MANUAL_REVIEW_REQUIRED"

    # 若原 deterministic_report 为空，使用 _build_final_envelope 重新渲染并打包完全同步的飞书卡片
    envelope = _build_final_envelope(
        final_status=final_status,
        product=product,
        supplier=supplier,
        det_hard=det_hard,
        sem_hard=[],
        extraction_anomalies=ext_anom,
        det_warn=det_warn,
        sem_warn=[],
        insufficient_reasons=insuf,
        unverified_checks=unver,
        downstream_errors=ds_errs,
        catalog_hits=cat_hits,
        regulation_refs=reg_refs,
        human_boundaries=human_bounds,
        audit_obj=audit_obj,
        sem_validation=base.get("semantic_validation"),
        report_guard_result=guard_res,
        degraded_mode=degraded,
    )
    return {
        "passed": guard_res["passed"],
        "quarantined": guard_res["quarantined"],
        "reason": guard_res["reason"],
        "citation_check": guard_res["citation_check"],
        "consistency_errors": guard_res["consistency_errors"],
        "final_status": envelope["final_status"],
        "final_risk_level": envelope["final_risk_level"],
        "report_source": envelope["report_source"],
        "degraded_mode": envelope["degraded_mode"],
        "final_report": envelope["final_report"],
        "feishu_payload": envelope["feishu_payload"],
        "feishu_payload_json": envelope["feishu_payload_json"],
    }


def verify_feishu_delivery(
    http_status: int | str | None,
    response_body: str | dict | None,
    final_status: str | None = None,
) -> dict:
    """
    Stage 6 飞书推送结果校验：
    飞书自定义机器人常返回 HTTP 200 但业务码非 0（如 {"code": 19024, "msg": "Key Words Not Found"}）。
    推送失败仅标记 DELIVERY_FAILED 与可重试建议，绝不覆盖或丢失已经产出的 final_status 与审核结论。
    """
    try:
        code_http = int(http_status) if http_status is not None and str(http_status).strip() != "" else None
    except ValueError:
        code_http = None

    if code_http is None:
        return {
            "delivery_status": "DELIVERY_FAILED",
            "retryable": True,
            "http_status": None,
            "feishu_code": None,
            "reason": "未收到飞书 HTTP 状态码（可能请求超时或网络断开）",
            "preserved_final_status": final_status,
        }

    if code_http != 200:
        return {
            "delivery_status": "DELIVERY_FAILED",
            "retryable": code_http >= 500 or code_http == 429,
            "http_status": code_http,
            "feishu_code": None,
            "reason": f"飞书接口返回非 200 HTTP 状态码（HTTP {code_http}）",
            "preserved_final_status": final_status,
        }

    if isinstance(response_body, dict):
        body_obj = response_body
    elif isinstance(response_body, str) and response_body.strip():
        try:
            body_obj = json.loads(response_body)
        except Exception as e:
            return {
                "delivery_status": "DELIVERY_FAILED",
                "retryable": True,
                "http_status": code_http,
                "feishu_code": None,
                "reason": f"飞书返回体不是合法 JSON：{e}",
                "preserved_final_status": final_status,
            }
    else:
        return {
            "delivery_status": "DELIVERY_FAILED",
            "retryable": True,
            "http_status": code_http,
            "feishu_code": None,
            "reason": "飞书返回空响应体",
            "preserved_final_status": final_status,
        }

    if not isinstance(body_obj, dict):
        return {
            "delivery_status": "DELIVERY_FAILED",
            "retryable": True,
            "http_status": code_http,
            "feishu_code": None,
            "reason": "飞书返回体必须为 JSON 对象，尚不能确认通知已送达",
            "preserved_final_status": final_status,
        }

    # 飞书新版返回 code=0，旧版/兼容返回 StatusCode=0。
    # bool 与浮点数虽然可能等于 0，也不能作为成功业务码。
    biz_code = body_obj.get("code") if "code" in body_obj else body_obj.get("StatusCode")
    biz_msg = body_obj.get("msg") or body_obj.get("StatusMessage") or ""

    if type(biz_code) is int and biz_code == 0:
        return {
            "delivery_status": "DELIVERED",
            "retryable": False,
            "http_status": code_http,
            "feishu_code": 0,
            "reason": "飞书卡片已确认送达（HTTP 200 & code=0）",
            "preserved_final_status": final_status,
        }

    # 如 19024 关键词不匹配、19021 签名错误属于配置错误不可盲目重试；限流/服务端错误可重试
    retryable = biz_code in (None, 9499, 11232, 99991400)
    return {
        "delivery_status": "DELIVERY_FAILED",
        "retryable": retryable,
        "http_status": code_http,
        "feishu_code": biz_code,
        "reason": f"飞书返回业务失败（HTTP 200 但 code={biz_code}, msg={biz_msg}），已保留审核结论不受影响",
        "preserved_final_status": final_status,
    }
