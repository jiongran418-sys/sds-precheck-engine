"""规则、原文核验、语义契约、统一裁决及通知故障的回归测试。

真实 PDF 排版和读取边界另见 test_dirty_regressions.py 与 test_pdf_text.py。
"""
import json
import re
import unittest
from datetime import date
from urllib.parse import urlencode

from catalog_matcher import DEFAULT_INDEX_PATH, load_and_verify_catalog, normalize_name_key
from decision import apply_stage5_report_guard, finalize_decision, verify_feishu_delivery
from dify_adapter import main as read_dify_result
from raw_text_verifier import parse_sections_from_raw_text
from report_guard import guard_report_output, validate_text_citations
from rules import run_audit
from server import parse_request_fields, sanitize_error_message

CATALOG, CATALOG_ERROR = load_and_verify_catalog(DEFAULT_INDEX_PATH)
FIXED_TODAY = date(2026, 12, 23)


def make_valid_16_section_text(
    sec1="产品名称：无水乙醇\n供应商：上海某化学试剂有限公司\n24小时应急电话：021-57072055",
    sec2="易燃液体类别2，H225 高度易燃液体和蒸气；警示词：危险",
    sec3="乙醇 CAS: 64-17-5 含量: 99.8%",
    sec9="外观与性状：无色透明液体\n闭杯闪点：12℃\n初沸点：78.3℃\n蒸气压：5.9 kPa (20℃)",
    sec14="UN1170 易燃液体 类别3 包装类别II",
    sec15="遵守《中华人民共和国危险化学品安全法》与 GB 30000.1-2024",
    sec16="修订日期：2026-06-01",
    swap_2_3=False,
    duplicate_sec=None,
) -> str:
    sections = [
        (1, "化学品及企业标识", sec1),
        (2, "危险性概述", sec2),
        (3, "成分/组成信息", sec3),
        (4, "急救措施", "吸入：转移至空气新鲜处。皮肤接触：用大量水冲洗。"),
        (5, "消防措施", "使用干粉、二氧化碳或抗溶性泡沫灭火。"),
        (6, "泄漏应急处理", "切断火源，使用惰性吸附材料收集泄漏物。"),
        (7, "操作处置与储存", "密闭操作，全面通风，储存于阴凉干燥库房。"),
        (8, "接触控制和个体防护", "依据 GBZ 2.1-2019 执行，佩戴防护眼镜与手套。"),
        (9, "理化特性", sec9),
        (10, "稳定性和反应性", "常温常压下稳定，禁配强氧化剂。"),
        (11, "毒理学信息", "经口半数致死量 LD50 7060 mg/kg（大鼠）。"),
        (12, "生态学信息", "避免直接排入地表水体。"),
        (13, "废弃处置", "交由有资质的危险废物处置单位焚烧处理。"),
        (14, "运输信息", sec14),
        (15, "法规信息", sec15),
        (16, "其他信息", sec16),
    ]
    if swap_2_3:
        sections[1], sections[2] = sections[2], sections[1]
    if duplicate_sec is not None:
        for s in sections:
            if s[0] == duplicate_sec:
                sections.append(s)
                break
    return "\n\n".join(f"第{num}部分 {title}\n{body}" for num, title, body in sections)


def make_clean_ethanol_payload() -> dict:
    return {
        "product_name_cn": "无水乙醇",
        "supplier_name": "上海某化学试剂有限公司",
        "emergency_phone_raw": "021-57072055",
        "revision_date": "2026-06-01",
        "cited_standards": ["GB/T 16483-2008", "GB 30000.1-2024", "GBZ 2.1-2019"],
        "sections_present": list(range(1, 17)),
        "empty_sections": [],
        "is_mixture": False,
        "components": [
            {"name": "乙醇", "cas_no": "64-17-5", "concentration_raw": "99.8%", "concentration_min": 99.8, "concentration_max": 99.8}
        ],
        "ghs_classification": {
            "is_hazardous_claimed": True,
            "flammable_liquid_category_claimed": 2,
            "signal_word": "危险",
            "h_codes": ["H225"],
            "p_codes": ["P210"],
            "raw_quote": "易燃液体类别2，H225 高度易燃液体和蒸气；警示词：危险",
        },
        "physical_properties": {
            "physical_state": "液体",
            "appearance_raw": "无色透明液体",
            "flash_point_c": 12.0,
            "flash_point_method": "闭杯",
            "flash_point_raw": "12℃（闭杯）",
            "boiling_point_c": 78.3,
            "boiling_point_raw": "初沸点 78.3℃",
            "ph_raw": "不适用",
        },
        "transport_info": {"un_number": "UN1170", "hazard_class": "3", "packing_group": "II"},
    }


def make_valid_semantic_json(report_markdown: str | None = None, **overrides) -> dict:
    bodies = parse_sections_from_raw_text(make_valid_16_section_text())["section_bodies"]
    obj = {"checks": {
        "label_consistency": {"status": "NORMAL", "evidence": [{"section": 2, "quote": bodies[2]}]},
        "state_vs_spill": {"status": "NORMAL", "evidence": [{"section": n, "quote": bodies[n]} for n in (6, 9)]},
        "fire_vs_incompatible": {"status": "NORMAL", "evidence": [{"section": n, "quote": bodies[n]} for n in (5, 10)]},
        "ghs_vs_transport": {"status": "NORMAL", "evidence": [{"section": n, "quote": bodies[n]} for n in (2, 14)]},
        "translation_and_quality": {"status": "NOT_APPLICABLE", "evidence": []},
    }}
    if report_markdown is not None:
        obj["report_markdown"] = report_markdown
    obj.update(overrides)
    return obj


def simulate_legacy_feishu_pack(audit_body_str: str) -> dict:
    """模拟旧版 Dify 飞书节点的分级逻辑，不发送通知。"""
    audit = json.loads(audit_body_str or "{}")
    level = str(audit.get("risk_level") or "HIGH").strip().upper()
    style_map = {
        "HIGH": ("red", "🔴【高危退回】SDS 合规初审预警"),
        "MEDIUM": ("orange", "🟡【人工复核】SDS 合规初审提醒"),
        "LOW": ("green", "🟢【初审通过】SDS 合规归档通知"),
    }
    color, title = style_map.get(level, ("red", "🔴【高危退回】SDS 合规初审预警"))
    at_all = level == "HIGH"
    return {"color": color, "title": title, "at_all": at_all, "level": level}


class TestSDSAuditArchitecture(unittest.TestCase):
    # =========================================================================
    # 原 14 大类回归测试（保留并对齐双向原文一致性）
    # =========================================================================
    def test_01_normal_pass_pure_and_clean_mixture(self):
        raw = make_valid_16_section_text()
        res = run_audit(json.dumps(make_clean_ethanol_payload(), ensure_ascii=False), raw, CATALOG, today=FIXED_TODAY)
        self.assertEqual(res["audit_status"], "PRECHECK_PASSED", res)
        self.assertEqual(res["risk_level"], "LOW")
        self.assertTrue(any("2568" in h for h in res["catalog_hits"]))

        # 完整披露的 100% 非列名合法 CAS 混合物 -> 保留正常通过能力（不无差别转人工）
        mix_raw = make_valid_16_section_text(
            sec1="产品名称：生理盐水对照液\n供应商：上海标准试剂厂\n24小时应急电话：021-57072055",
            sec2="根据 GB 30000.1-2024 不属于危险化学品",
            sec3="水 CAS: 7732-18-5 95%\n氯化钠 CAS: 7647-14-5 5%",
            sec9="外观与性状：无色透明液体\n闭杯闪点：不适用\n沸点：101℃",
            sec14="非危险货物",
        )
        mix_payload = {
            "product_name_cn": "生理盐水对照液",
            "supplier_name": "上海标准试剂厂",
            "emergency_phone_raw": "021-57072055",
            "revision_date": "2026-08-01",
            "cited_standards": ["GB/T 16483-2008", "GB 30000.1-2024"],
            "sections_present": list(range(1, 17)),
            "empty_sections": [],
            "is_mixture": True,
            "components": [
                {"name": "水", "cas_no": "7732-18-5", "concentration_raw": "95%", "concentration_min": 95.0, "concentration_max": 95.0},
                {"name": "氯化钠", "cas_no": "7647-14-5", "concentration_raw": "5%", "concentration_min": 5.0, "concentration_max": 5.0},
            ],
            "ghs_classification": {"is_hazardous_claimed": False, "h_codes": [], "raw_quote": "根据 GB 30000.1-2024 不属于危险化学品"},
            "physical_properties": {"physical_state": "液体", "flash_point_c": None, "boiling_point_c": 101.0},
            "transport_info": {"un_number": None},
        }
        res_mix = run_audit(json.dumps(mix_payload, ensure_ascii=False), mix_raw, CATALOG, today=FIXED_TODAY)
        self.assertEqual(res_mix["audit_status"], "PRECHECK_PASSED", res_mix)
        self.assertEqual(res_mix["database_coverage_summary"]["NOT_IN_CATALOG_VERIFIED_CAS"], 2)

        # 端到端通过终审（解耦无 report_markdown 模式 -> 直接安全绿灯）
        fin = finalize_decision(res, make_valid_semantic_json())
        self.assertEqual(fin["final_status"], "PRECHECK_PASSED", fin)
        self.assertEqual(fin["result_category"], "PASSED")
        self.assertEqual(fin["feishu_payload"]["card"]["header"]["template"], "green")

    def test_02_clear_noncompliant_and_2026_chemical(self):
        raw = make_valid_16_section_text(
            sec2="根据 GB 30000 不属于危险化学品",
            sec3="3-氯丙炔 CAS: 624-65-7 99%",
            sec9="外观与性状：液体\n闭杯闪点：18℃\n初沸点：58℃",
        )
        payload = make_clean_ethanol_payload()
        payload["product_name_cn"] = "3-氯丙炔"
        payload["components"] = [{"name": "3-氯丙炔", "cas_no": "624-65-7", "concentration_raw": "99%", "concentration_min": 99.0, "concentration_max": 99.0}]
        payload["ghs_classification"] = {"is_hazardous_claimed": False, "flammable_liquid_category_claimed": None, "h_codes": [], "raw_quote": "不属于危险化学品"}
        payload["physical_properties"]["flash_point_c"] = 18.0
        payload["physical_properties"]["flash_point_raw"] = "18℃（闭杯）"
        payload["physical_properties"]["boiling_point_c"] = 58.0
        res = run_audit(json.dumps(payload, ensure_ascii=False), raw, CATALOG, today=FIXED_TODAY)
        self.assertEqual(res["audit_status"], "REJECT_NONCOMPLIANT")
        self.assertTrue(any("2026年第3号公告" in h and "3-氯丙炔" in h for h in res["catalog_hits"]))
        self.assertTrue(any("目录与分类严重矛盾" in e for e in res["hard_errors"]))

    def test_03_insufficient_data_never_passes_as_low(self):
        empty_payload = {
            "product_name_cn": "",
            "supplier_name": None,
            "emergency_phone_raw": "021-57072055",
            "revision_date": "2026-06-01",
            "sections_present": list(range(1, 17)),
            "empty_sections": [],
            "is_mixture": True,
            "components": [],
            "ghs_classification": {"is_hazardous_claimed": None, "h_codes": [], "raw_quote": "无资料"},
        }
        res = run_audit(json.dumps(empty_payload, ensure_ascii=False), "", CATALOG, today=FIXED_TODAY)
        self.assertEqual(res["audit_status"], "INSUFFICIENT_DATA")
        self.assertNotEqual(res["risk_level"], "LOW")

    def test_04_malformed_structured_outputs(self):
        for bad_root in ("null", "[]", '"hello"', "123", "{bad json"):
            r = run_audit(bad_root, "", CATALOG, today=FIXED_TODAY)
            self.assertEqual(r["audit_status"], "SYSTEM_ERROR")
            self.assertEqual(r["risk_level"], "MEDIUM")  # 旧流安全兼容：橙卡不误发红牌！

        bad_types_payload = {
            "product_name_cn": "测试液",
            "supplier_name": "测试厂",
            "emergency_phone_raw": "021-57072055",
            "revision_date": "2026-05-01",
            "components": "硫酸 98%",
            "ghs_classification": ["H314"],
            "physical_properties": {"flash_point_c": "约二十度"},
            "sections_present": "1-16",
        }
        r2 = run_audit(json.dumps(bad_types_payload, ensure_ascii=False), make_valid_16_section_text(), CATALOG, today=FIXED_TODAY)
        self.assertEqual(r2["audit_status"], "EXTRACTION_FAILED")
        self.assertEqual(r2["hard_errors"], [])  # 类型异常属模型抽取失败，不归责供应商

    def test_05_llm_cross_section_leak_and_empty_shell(self):
        raw_qha_like = make_valid_16_section_text(
            sec2="2.1.纯物质或混合物的分类\n2.2.标签要素\n用第11和12章列出的毒性数据，产品标签如下所示。\n预防\n响应\n储存\n处置",
            sec3="乙醇 CAS: 0000064-17-5 含量: 20%",
            sec16="H225 高度易燃液体和蒸气。\n修订日期：2026-01-01",
        )
        llm_hallucinated = make_clean_ethanol_payload()
        llm_hallucinated["empty_sections"] = []
        llm_hallucinated["ghs_classification"] = {"is_hazardous_claimed": True, "h_codes": ["H225"], "raw_quote": "原文不存在的幻觉摘录"}
        llm_hallucinated["components"] = [
            {"name": "乙醇", "cas_no": "64-17-5", "concentration_raw": "20%", "concentration_min": 20.0, "concentration_max": 20.0},
            {"name": "甲醇", "cas_no": "67-56-1", "concentration_raw": "10%", "concentration_min": 10.0, "concentration_max": 10.0},
        ]
        res = run_audit(json.dumps(llm_hallucinated, ensure_ascii=False), raw_qha_like, CATALOG, today=FIXED_TODAY)
        self.assertEqual(res["audit_status"], "REJECT_NONCOMPLIANT")  # 原文第2节真为空壳 -> 确认供应商高危
        self.assertIn(2, res["section_verification"]["empty_sections"])
        self.assertTrue(any("67-56-1" in x for x in res["extraction_anomalies"]))  # 同时记录模型幻觉 CAS

    def test_06_cas_and_name_consistency(self):
        raw = make_valid_16_section_text(sec3="乙醇 CAS: 64-67-5 99.8%")
        payload = make_clean_ethanol_payload()
        payload["components"] = [{"name": "乙醇", "cas_no": "64-67-5", "concentration_raw": "99.8%", "concentration_min": 99.8, "concentration_max": 99.8}]
        res = run_audit(json.dumps(payload, ensure_ascii=False), raw, CATALOG, today=FIXED_TODAY)
        self.assertEqual(res["audit_status"], "REJECT_NONCOMPLIANT")
        self.assertTrue(any("CAS与名称身份严重冲突" in e for e in res["hard_errors"]))

        # 无 CAS 的硫酸通过品名匹配第 1302 项
        raw_s = make_valid_16_section_text(sec2="皮肤腐蚀类别1A，H314", sec3="硫酸 含量 98%", sec9="外观与性状：液体\n闪点：不适用", sec14="UN1830 第8类 包装组II")
        p_s = make_clean_ethanol_payload()
        p_s["product_name_cn"] = "浓硫酸"
        p_s["components"] = [{"name": "硫酸", "cas_no": "", "concentration_raw": "98%", "concentration_min": 98.0, "concentration_max": 98.0}]
        p_s["ghs_classification"] = {"is_hazardous_claimed": True, "h_codes": ["H314"], "raw_quote": "皮肤腐蚀类别1A，H314"}
        p_s["physical_properties"] = {"physical_state": "液体", "flash_point_c": None}
        p_s["transport_info"] = {"un_number": "UN1830"}
        res_s = run_audit(json.dumps(p_s, ensure_ascii=False), raw_s, CATALOG, today=FIXED_TODAY)
        self.assertTrue(any("1302" in h and "硫酸" in h for h in res_s["catalog_hits"]))

        # 前导零 CAS (0000064-17-5) 正常通过
        p_lz = make_clean_ethanol_payload()
        p_lz["components"][0]["cas_no"] = "0000064-17-5"
        res_lz = run_audit(json.dumps(p_lz, ensure_ascii=False), make_valid_16_section_text(sec3="乙醇 0000064-17-5 99.8%"), CATALOG, today=FIXED_TODAY)
        self.assertEqual(res_lz["audit_status"], "PRECHECK_PASSED", res_lz)

    def test_07_concentration_thresholds_and_formula_legality(self):
        def _audit_h2o2(conc_raw, c_min, c_max):
            raw = make_valid_16_section_text(
                sec2="眼刺激类别2A，H319",
                sec3=f"过氧化氢；双氧水 CAS: 7722-84-1 浓度 {conc_raw}",
                sec9="外观与性状：无色透明液体\n闪点：不适用",
                sec14="非危险货物",
            )
            p = make_clean_ethanol_payload()
            p["product_name_cn"] = "过氧化氢消毒液"
            p["is_mixture"] = True
            p["components"] = [{"name": "过氧化氢；双氧水", "cas_no": "7722-84-1", "concentration_raw": conc_raw, "concentration_min": c_min, "concentration_max": c_max}]
            p["ghs_classification"] = {"is_hazardous_claimed": True, "h_codes": ["H319"], "raw_quote": "眼刺激类别2A，H319"}
            p["physical_properties"] = {"physical_state": "液体", "flash_point_c": None}
            p["transport_info"] = {"un_number": None}
            return run_audit(json.dumps(p, ensure_ascii=False), raw, CATALOG, today=FIXED_TODAY)

        self.assertEqual(_audit_h2o2("3%", 3.0, 3.0)["component_details"][0]["catalog_match_status"], "NOT_MET")
        self.assertEqual(_audit_h2o2("8%", 8.0, 8.0)["component_details"][0]["catalog_match_status"], "NOT_MET")
        self.assertEqual(_audit_h2o2("9%", 9.0, 9.0)["component_details"][0]["catalog_match_status"], "MET")
        self.assertEqual(_audit_h2o2("5%~10%", 5.0, 10.0)["component_details"][0]["catalog_match_status"], "CROSSES_THRESHOLD")
        self.assertEqual(_audit_h2o2("", None, None)["component_details"][0]["catalog_match_status"], "MISSING_CONCENTRATION")
        self.assertEqual(_audit_h2o2("50 mg/L", None, None)["component_details"][0]["catalog_match_status"], "UNCLEAR_UNIT_OR_BASIS")

        p_bad = make_clean_ethanol_payload()
        p_bad["is_mixture"] = True
        p_bad["components"] = [
            {"name": "乙醇", "cas_no": "64-17-5", "concentration_raw": "90-10%", "concentration_min": 90.0, "concentration_max": 10.0},
            {"name": "水", "cas_no": "7732-18-5", "concentration_raw": "120%", "concentration_min": 120.0, "concentration_max": 120.0},
        ]
        r_bf = run_audit(json.dumps(p_bad, ensure_ascii=False), make_valid_16_section_text(sec3="乙醇 64-17-5 90-10%\n水 7732-18-5 120%"), CATALOG, today=FIXED_TODAY)
        self.assertEqual(r_bf["audit_status"], "REJECT_NONCOMPLIANT")
        self.assertTrue(any("上下限倒置" in e for e in r_bf["hard_errors"]))
        self.assertTrue(any("单组分浓度超过 100%" in e for e in r_bf["hard_errors"]))

    def test_08_mixture_cbi_74_90_8_and_item2828_diesel(self):
        # 8A. 保密组分
        p_cbi = make_clean_ethanol_payload()
        p_cbi["product_name_cn"] = "特种清洗剂"
        p_cbi["is_mixture"] = True
        p_cbi["components"] = [{"name": "商业秘密添加剂", "cas_no": "Trade Secret", "concentration_raw": "100%", "concentration_min": 100.0, "concentration_max": 100.0}]
        p_cbi["ghs_classification"] = {"is_hazardous_claimed": False, "h_codes": [], "raw_quote": "非危"}
        p_cbi["physical_properties"] = {"physical_state": "液体", "flash_point_c": None}
        p_cbi["transport_info"] = {}
        r_cbi = run_audit(json.dumps(p_cbi, ensure_ascii=False), make_valid_16_section_text(sec2="非危", sec3="商业秘密添加剂 100%", sec9="液体\n闪点：不适用", sec14="非危货"), CATALOG, today=FIXED_TODAY)
        self.assertEqual(r_cbi["audit_status"], "MANUAL_REVIEW_REQUIRED")

        # 8B. 74-90-8 氢氰酸 10% 不传播剧毒
        p_hcn = make_clean_ethanol_payload()
        p_hcn["product_name_cn"] = "稀氢氰酸溶液"
        p_hcn["is_mixture"] = True
        p_hcn["components"] = [
            {"name": "氢氰酸", "cas_no": "74-90-8", "concentration_raw": "10%", "concentration_min": 10.0, "concentration_max": 10.0},
            {"name": "水", "cas_no": "7732-18-5", "concentration_raw": "90%", "concentration_min": 90.0, "concentration_max": 90.0},
        ]
        p_hcn["physical_properties"] = {"physical_state": "液体", "flash_point_c": None}
        p_hcn["ghs_classification"] = {"is_hazardous_claimed": True, "h_codes": ["H300"], "raw_quote": "急性毒性"}
        p_hcn["transport_info"] = {"un_number": "UN1613"}
        r_hcn = run_audit(json.dumps(p_hcn, ensure_ascii=False), make_valid_16_section_text(sec2="急性毒性 H300", sec3="氢氰酸 74-90-8 10%\n水 7732-18-5 90%", sec9="液体\n闪点：不适用", sec14="UN1613"), CATALOG, today=FIXED_TODAY)
        self.assertTrue(any("1664" in h and "【剧毒】" not in h for h in r_hcn["catalog_hits"]))
        self.assertFalse(any("剧毒化学品重点预警" in w for w in r_hcn["warnings"]))

        # 8C. 去离子水 + 柴油涂料供应商不误报
        p_w = make_clean_ethanol_payload()
        p_w["product_name_cn"] = "去离子水"
        p_w["supplier_name"] = "某柴油涂料综合实业有限公司"
        p_w["is_mixture"] = False
        p_w["components"] = [{"name": "水", "cas_no": "7732-18-5", "concentration_raw": "100%", "concentration_min": 100.0, "concentration_max": 100.0}]
        p_w["ghs_classification"] = {"is_hazardous_claimed": False, "h_codes": [], "raw_quote": "非危险化学品"}
        p_w["physical_properties"] = {"physical_state": "液体", "flash_point_c": None, "boiling_point_c": 100.0}
        p_w["transport_info"] = {}
        r_w = run_audit(json.dumps(p_w, ensure_ascii=False), make_valid_16_section_text(sec2="非危险化学品", sec3="水 7732-18-5 100%", sec9="液体\n闪点：不适用\n沸点：100℃", sec14="非危货"), CATALOG, today=FIXED_TODAY)
        self.assertEqual(r_w["audit_status"], "PRECHECK_PASSED", r_w)

        # 8D. 30℃ 胶粘剂命中 2828
        p_a = make_clean_ethanol_payload()
        p_a["product_name_cn"] = "特种电子胶粘剂"
        p_a["is_mixture"] = True
        p_a["components"] = [{"name": "合成聚合物", "cas_no": "9003-01-4", "concentration_raw": "100%", "concentration_min": 100.0, "concentration_max": 100.0}]
        p_a["ghs_classification"] = {"is_hazardous_claimed": True, "flammable_liquid_category_claimed": 3, "h_codes": ["H226"], "raw_quote": "易燃液体类别3 H226"}
        p_a["physical_properties"] = {"physical_state": "液体", "flash_point_c": 30.0, "flash_point_method": "闭杯", "flash_point_raw": "30℃（闭杯）"}
        p_a["transport_info"] = {"un_number": "UN1133"}
        r_a = run_audit(json.dumps(p_a, ensure_ascii=False), make_valid_16_section_text(sec2="易燃液体类别3 H226", sec3="合成聚合物 9003-01-4 100%", sec9="液体\n闭杯闪点：30℃", sec14="UN1133"), CATALOG, today=FIXED_TODAY)
        self.assertTrue(any("2828" in h for h in r_a["catalog_hits"]))

    def test_09_sections_order_historical_refs_and_dates(self):
        r_sw = run_audit(json.dumps(make_clean_ethanol_payload(), ensure_ascii=False), make_valid_16_section_text(swap_2_3=True), CATALOG, today=FIXED_TODAY)
        self.assertEqual(r_sw["audit_status"], "REJECT_NONCOMPLIANT")
        self.assertTrue(any("章节顺序颠倒" in e for e in r_sw["hard_errors"]))

        raw_hist = make_valid_16_section_text(sec15="本文件执行 GB 30000.1-2024（本标准替代 GB 13690-2009），遵守《中华人民共和国危险化学品安全法》（原《危险化学品安全管理条例》已废止）。")
        r_hist = run_audit(json.dumps(make_clean_ethanol_payload(), ensure_ascii=False), raw_hist, CATALOG, today=FIXED_TODAY)
        self.assertEqual(r_hist["audit_status"], "PRECHECK_PASSED", r_hist)

        p_inv = make_clean_ethanol_payload()
        p_inv["revision_date"] = "2025-02-30"
        self.assertTrue(any("日期非法" in e for e in run_audit(json.dumps(p_inv, ensure_ascii=False), make_valid_16_section_text(), CATALOG, today=FIXED_TODAY)["hard_errors"]))
        p_fut = make_clean_ethanol_payload()
        p_fut["revision_date"] = "2028-01-01"
        self.assertTrue(any("未来日期异常" in e for e in run_audit(json.dumps(p_fut, ensure_ascii=False), make_valid_16_section_text(), CATALOG, today=FIXED_TODAY)["hard_errors"]))

    def test_10_emergency_phone_overhaul(self):
        def _run_phone(phone_str):
            p = make_clean_ethanol_payload()
            p["emergency_phone_raw"] = phone_str
            raw = make_valid_16_section_text(sec1=f"产品名称：无水乙醇\n供应商：上海某化学试剂有限公司\n24小时应急电话：{phone_str}")
            return run_audit(json.dumps(p, ensure_ascii=False), raw, CATALOG, today=FIXED_TODAY)

        self.assertEqual(_run_phone("800-424-9300")["audit_status"], "REJECT_NONCOMPLIANT")
        r_mob = _run_phone("+86 13916854321")
        self.assertEqual(r_mob["audit_status"], "MANUAL_REVIEW_REQUIRED")
        self.assertTrue(any("仅提供手机号" in w for w in r_mob["warnings"]))
        self.assertEqual(_run_phone("+86 13812345678")["audit_status"], "REJECT_NONCOMPLIANT")
        self.assertEqual(_run_phone("021-57072055 / 400-821-0268")["audit_status"], "PRECHECK_PASSED")
        self.assertEqual(_run_phone("测试: +86-12-3456-7890 ; 中国24h: 021-57072055")["audit_status"], "MANUAL_REVIEW_REQUIRED")
        self.assertEqual(_run_phone("+86 21 5861-1199")["audit_status"], "PRECHECK_PASSED")

    def test_11_physical_properties_and_flammable_consistency(self):
        # >23℃ 不当成精确 23℃
        p_gt23 = make_clean_ethanol_payload()
        p_gt23["components"] = [{"name": "某高沸溶剂", "cas_no": "111-76-2", "concentration_raw": "100%", "concentration_min": 100.0, "concentration_max": 100.0}]
        p_gt23["ghs_classification"] = {"is_hazardous_claimed": True, "flammable_liquid_category_claimed": 4, "h_codes": ["H227"], "raw_quote": "易燃液体类别4 H227"}
        p_gt23["physical_properties"] = {"physical_state": "液体", "flash_point_c": 23.0, "flash_point_method": "闭杯", "flash_point_raw": ">23℃（闭杯）", "boiling_point_c": 171.0}
        p_gt23["transport_info"] = {}
        r_gt23 = run_audit(json.dumps(p_gt23, ensure_ascii=False), make_valid_16_section_text(sec2="易燃液体类别4 H227", sec3="某高沸溶剂 111-76-2 100%", sec9="液体\n闭杯闪点：>23℃\n沸点：171℃", sec14="非危货"), CATALOG, today=FIXED_TODAY)
        self.assertEqual(r_gt23["hard_errors"], [])

        # 开杯不直用
        p_oc = make_clean_ethanol_payload()
        p_oc["physical_properties"]["flash_point_method"] = "开杯"
        p_oc["physical_properties"]["flash_point_raw"] = "12℃（开杯）"
        r_oc = run_audit(json.dumps(p_oc, ensure_ascii=False), make_valid_16_section_text(sec9="液体\n开杯闪点：12℃\n初沸点：78.3℃"), CATALOG, today=FIXED_TODAY)
        self.assertTrue(any("开杯闪点" in w for w in r_oc["warnings"]))

        # 固体氯化钠 1413℃ 闪点合理性异常
        p_nacl = make_clean_ethanol_payload()
        p_nacl["product_name_cn"] = "氯化钠"
        p_nacl["components"] = [{"name": "氯化钠", "cas_no": "7647-14-5", "concentration_raw": "100%", "concentration_min": 100.0, "concentration_max": 100.0}]
        p_nacl["ghs_classification"] = {"is_hazardous_claimed": False, "flammable_liquid_category_claimed": None, "h_codes": [], "raw_quote": "非危化品"}
        p_nacl["physical_properties"] = {"physical_state": "固体", "appearance_raw": "无色晶体或白色粉末", "flash_point_c": 1413.0, "flash_point_raw": "1413℃", "boiling_point_c": 100.0}
        p_nacl["transport_info"] = {}
        r_nacl = run_audit(json.dumps(p_nacl, ensure_ascii=False), make_valid_16_section_text(sec2="非危化品", sec3="氯化钠 7647-14-5 100%", sec9="无色晶体\n闪点：1413℃\n沸点：100℃", sec14="非危货"), CATALOG, today=FIXED_TODAY)
        self.assertTrue(any("合理性异常" in w for w in r_nacl["warnings"]))

        # 35℃ vs 36℃ L.2 严格边界
        p_35 = make_clean_ethanol_payload()
        p_35["components"] = [{"name": "某非列名液体", "cas_no": "7732-18-5", "concentration_raw": "100%", "concentration_min": 100.0, "concentration_max": 100.0}]
        p_35["ghs_classification"] = {"is_hazardous_claimed": False, "flammable_liquid_category_claimed": None, "h_codes": [], "raw_quote": "非危"}
        p_35["physical_properties"] = {"physical_state": "液体", "flash_point_c": 35.0, "flash_point_method": "闭杯", "flash_point_raw": "35℃（闭杯）", "boiling_point_c": 145.0}
        p_35["transport_info"] = {}
        r_35 = run_audit(json.dumps(p_35, ensure_ascii=False), make_valid_16_section_text(sec2="非危", sec3="某非列名液体 7732-18-5 100%", sec9="液体\n闭杯闪点：35℃\n沸点：145℃", sec14="非危货"), CATALOG, today=FIXED_TODAY)
        self.assertEqual(r_35["audit_status"], "REJECT_NONCOMPLIANT")

        p_36 = json.loads(json.dumps(p_35))
        p_36["physical_properties"]["flash_point_c"] = 36.0
        p_36["physical_properties"]["flash_point_raw"] = "36℃（闭杯）"
        r_36 = run_audit(json.dumps(p_36, ensure_ascii=False), make_valid_16_section_text(sec2="非危", sec3="某非列名液体 7732-18-5 100%", sec9="液体\n闭杯闪点：36℃\n沸点：145℃", sec14="非危货"), CATALOG, today=FIXED_TODAY)
        self.assertEqual(r_36["hard_errors"], [])
        self.assertTrue(any("L.2" in w for w in r_36["warnings"]))

    def test_12_final_report_and_feishu_consistency(self):
        low_audit = run_audit(json.dumps(make_clean_ethanol_payload(), ensure_ascii=False), make_valid_16_section_text(), CATALOG, today=FIXED_TODAY)
        self.assertEqual(low_audit["audit_status"], "PRECHECK_PASSED")

        # 模型新增的严重冲突属于待核实线索，禁止直接宣称供应商已违规。
        llm_fatal = make_valid_semantic_json()
        llm_fatal["checks"]["fire_vs_incompatible"]["status"] = "CONFLICT"
        fin = finalize_decision(low_audit, llm_fatal)
        self.assertEqual(fin["final_status"], "MANUAL_REVIEW_REQUIRED")
        self.assertEqual(fin["feishu_payload"]["card"]["header"]["template"], "orange")
        self.assertTrue(any("语义高风险线索，待人工核实" in x for x in fin["unverified_checks"]))
        self.assertEqual(fin["merged_hard_errors"], [])
        self.assertNotIn("[语义核实]", fin["final_report"])
        self.assertNotIn("<at", fin["feishu_payload_json"])

        # 报告由 Python 模板生成，模型附带空白 report_markdown 不影响裁决。
        fin_empty = finalize_decision(low_audit, make_valid_semantic_json(report_markdown=""))
        self.assertEqual(fin_empty["final_status"], "PRECHECK_PASSED")
        self.assertEqual(fin_empty["report_source"], "DETERMINISTIC_DIRECT")

    def test_13_system_failure_never_blames_supplier_and_sanitization(self):
        bad_audit = run_audit("{invalid json", "", CATALOG, today=FIXED_TODAY)
        fin_err = finalize_decision(bad_audit, "")
        self.assertEqual(fin_err["final_status"], "SYSTEM_ERROR")
        self.assertEqual(fin_err["feishu_payload"]["card"]["header"]["template"], "purple")
        self.assertNotIn("<at id=all>", fin_err["feishu_payload_json"])
        self.assertIn("非供应商", fin_err["feishu_payload_json"])

        # 仅用于脱敏测试的虚构占位值，保留与脱敏正则相匹配的格式。
        dirty_err = "Bearer sk-1234567890abcdef123456 https://open.feishu.cn/open-apis/bot/v2/hook/abc-secret-123"
        clean_err = sanitize_error_message(dirty_err)
        self.assertNotIn("sk-1234567890abcdef", clean_err)
        self.assertNotIn("abc-secret-123", clean_err)

        dirty_raw = '第一行 "引号"\n第二行 \'单引号\' & a=1%'
        parsed = parse_request_fields("application/x-www-form-urlencoded; charset=utf-8", urlencode({"sds_json": "{}", "raw_text": dirty_raw}).encode("utf-8"))
        self.assertEqual(parsed["raw_text"], dirty_raw)

    def test_14_catalog_integrity_and_2026_additions(self):
        self.assertIsNone(CATALOG_ERROR)
        self.assertEqual(CATALOG["meta"]["counts"]["total_entries"], 2833)
        for cas in ("624-65-7", "61717-82-6", "82551-63-1", "1516-70-7", "5437-38-7"):
            self.assertEqual(len(CATALOG["by_cas"].get(cas, [])), 1)
        self.assertEqual(set(CATALOG["by_name_base"].get(normalize_name_key("电池液"), [])), {"2015-0214", "2015-0215"})
        self.assertFalse(CATALOG["entries"]["2015-1664"]["is_highly_toxic"])
        self.assertTrue(CATALOG["entries"]["2015-1693"]["is_highly_toxic"])

    # =========================================================================
    # 终审节点严格校验语义 JSON 完整性、字段类型与内部一致性
    # =========================================================================
    def test_15_semantic_contract_rejects_malformed_status_and_evidence(self):
        audit = run_audit(json.dumps(make_clean_ethanol_payload()), make_valid_16_section_text(), CATALOG, today=FIXED_TODAY)
        malformed = [{}, [], {"checks": []}]
        for key, value in (("status", "正常"), ("status", []), ("evidence", "原文")):
            payload = make_valid_semantic_json()
            payload["checks"]["fire_vs_incompatible"][key] = value
            malformed.append(payload)
        for payload in malformed:
            with self.subTest(payload=payload):
                self.assertEqual(finalize_decision(audit, payload)["final_status"], "SYSTEM_ERROR")
        for section, quote in ((11, "经口半数致死量"), (5, "不存在的用水灭火建议"), (True, "使用干粉")):
            payload = make_valid_semantic_json()
            payload["checks"]["fire_vs_incompatible"]["evidence"][0] = {"section": section, "quote": quote}
            result = finalize_decision(audit, payload)
            self.assertEqual(result["final_status"], "MANUAL_REVIEW_REQUIRED")
            self.assertEqual(result["merged_hard_errors"], [])
            self.assertNotIn(quote, result["final_report"])
        payload = make_valid_semantic_json()
        payload["checks"]["fire_vs_incompatible"] = {"status": "UNVERIFIED", "evidence": []}
        self.assertEqual(finalize_decision(audit, payload)["result_category"], "MANUAL_REVIEW")

    # =========================================================================
    # 双向原文核验（漏提甲醇/H码、错提浓度/闪点/单位/电话）
    # =========================================================================
    def test_16_defect2_bidirectional_raw_text_verification(self):
        # 16A. 模型漏提第3节原文中的甲醇（67-56-1） -> 必须拦截为 EXTRACTION_FAILED！
        raw_meoh = make_valid_16_section_text(sec3="乙醇 CAS: 64-17-5 80%\n甲醇 CAS: 67-56-1 20%")
        p_miss_meoh = make_clean_ethanol_payload()
        p_miss_meoh["is_mixture"] = True
        p_miss_meoh["components"] = [{"name": "乙醇", "cas_no": "64-17-5", "concentration_raw": "80%", "concentration_min": 80.0, "concentration_max": 80.0}]
        r1 = run_audit(json.dumps(p_miss_meoh, ensure_ascii=False), raw_meoh, CATALOG, today=FIXED_TODAY)
        self.assertEqual(r1["audit_status"], "EXTRACTION_FAILED", r1)
        self.assertTrue(any("67-56-1" in a and "漏提" in a for a in r1["extraction_anomalies"]))

        # 16B. 模型漏提第2节危险说明 H 码（原文含 H225 + H301，模型只抽了 H225） -> 拦截为 EXTRACTION_FAILED！
        raw_h = make_valid_16_section_text(sec2="易燃液体类别2，H225 高度易燃液体和蒸气；急性毒性类别3，H301 吞咽会中毒；警示词：危险")
        r2 = run_audit(json.dumps(make_clean_ethanol_payload(), ensure_ascii=False), raw_h, CATALOG, today=FIXED_TODAY)
        self.assertEqual(r2["audit_status"], "EXTRACTION_FAILED", r2)
        self.assertTrue(any("H301" in a and "漏提" in a for a in r2["extraction_anomalies"]))

        # 16C. 模型错提组分浓度（原文 99.8%，模型错抽为 50%） -> 拦截为 EXTRACTION_FAILED！
        p_bad_conc = make_clean_ethanol_payload()
        p_bad_conc["components"][0]["concentration_raw"] = "50%"
        p_bad_conc["components"][0]["concentration_min"] = 50.0
        p_bad_conc["components"][0]["concentration_max"] = 50.0
        r3 = run_audit(json.dumps(p_bad_conc, ensure_ascii=False), make_valid_16_section_text(), CATALOG, today=FIXED_TODAY)
        self.assertEqual(r3["audit_status"], "EXTRACTION_FAILED", r3)
        self.assertTrue(any("组分浓度" in a for a in r3["extraction_anomalies"]))

        # 16D. 模型跨字段错抓蒸气压温度 20℃ 当成闪点（原文闪点是 12℃，但蒸气压行有 20℃） -> 字段名+数值绑定拦截！
        p_bad_fp = make_clean_ethanol_payload()
        p_bad_fp["physical_properties"]["flash_point_c"] = 20.0
        p_bad_fp["physical_properties"]["flash_point_raw"] = "20℃（闭杯）"
        r4 = run_audit(json.dumps(p_bad_fp, ensure_ascii=False), make_valid_16_section_text(), CATALOG, today=FIXED_TODAY)
        self.assertEqual(r4["audit_status"], "EXTRACTION_FAILED", r4)
        self.assertTrue(any("闪点数值/单位" in a for a in r4["extraction_anomalies"]))

        # 16E. 单位绑定校验：原文闪点 60°F (15.6℃)，模型未换算直接填 flash_point_c=60 -> 拦截为 EXTRACTION_FAILED！
        raw_f = make_valid_16_section_text(sec9="外观与性状：无色液体\n闭杯闪点：60°F\n初沸点：78.3℃")
        p_f_err = make_clean_ethanol_payload()
        p_f_err["physical_properties"]["flash_point_c"] = 60.0
        p_f_err["physical_properties"]["flash_point_raw"] = "60°F"
        r5 = run_audit(json.dumps(p_f_err, ensure_ascii=False), raw_f, CATALOG, today=FIXED_TODAY)
        self.assertEqual(r5["audit_status"], "EXTRACTION_FAILED", r5)
        self.assertTrue(any("闪点数值/单位" in a for a in r5["extraction_anomalies"]))

        # 16F. 模型幻觉伪造中国应急电话（原文第1节是新加坡 +65 6261 5033，模型抽成 021-57072055） -> 绝不可绿灯通过！
        raw_sg = make_valid_16_section_text(sec1="产品名称：无水乙醇\n供应商：新加坡某公司\n24小时应急电话：+65 6261 5033")
        r6 = run_audit(json.dumps(make_clean_ethanol_payload(), ensure_ascii=False), raw_sg, CATALOG, today=FIXED_TODAY)
        self.assertEqual(r6["audit_status"], "EXTRACTION_FAILED", r6)
        self.assertTrue(any("应急电话" in a for a in r6["extraction_anomalies"]))

        # 16G. 模型漏提闪点（原文闪点栏写了 12℃，模型返回 null） -> 拦截为 EXTRACTION_FAILED！
        p_miss_fp = make_clean_ethanol_payload()
        p_miss_fp["physical_properties"]["flash_point_c"] = None
        p_miss_fp["physical_properties"]["flash_point_raw"] = None
        r7 = run_audit(json.dumps(p_miss_fp, ensure_ascii=False), make_valid_16_section_text(), CATALOG, today=FIXED_TODAY)
        self.assertEqual(r7["audit_status"], "EXTRACTION_FAILED", r7)
        self.assertTrue(any("漏提-闪点" in a for a in r7["extraction_anomalies"]))

    # =========================================================================
    # 严格区分原文真实缺失 vs 模型漏提/错提 vs 系统异常（绝不冤枉供应商）
    # =========================================================================
    def test_17_defect3_three_way_attribution_no_supplier_blame_on_omission(self):
        # 17A. 原文第1节有合法中国应急电话，但模型漏提为空 -> EXTRACTION_FAILED，hard_errors 必须为空！
        p_omit_phone = make_clean_ethanol_payload()
        p_omit_phone["emergency_phone_raw"] = None
        r1 = run_audit(json.dumps(p_omit_phone, ensure_ascii=False), make_valid_16_section_text(), CATALOG, today=FIXED_TODAY)
        self.assertEqual(r1["audit_status"], "EXTRACTION_FAILED", r1)
        self.assertEqual(r1["hard_errors"], [], f"模型漏提应急电话不应归责供应商: {r1['hard_errors']}")

        # 17B. 原文第1节真实缺少应急电话 + 模型返回空 -> REJECT_NONCOMPLIANT（确认供应商违规）
        raw_no_phone = make_valid_16_section_text(sec1="产品名称：无水乙醇\n供应商：上海某化学试剂有限公司\n应急电话：无")
        r2 = run_audit(json.dumps(p_omit_phone, ensure_ascii=False), raw_no_phone, CATALOG, today=FIXED_TODAY)
        self.assertEqual(r2["audit_status"], "REJECT_NONCOMPLIANT", r2)
        self.assertTrue(any("应急电话缺失" in e for e in r2["hard_errors"]))

        # 17C. 原文第2节非空，但模型抽成空 GHS -> EXTRACTION_FAILED，hard_errors 必须为空！
        p_omit_ghs = make_clean_ethanol_payload()
        p_omit_ghs["ghs_classification"] = {"is_hazardous_claimed": None, "h_codes": [], "raw_quote": None}
        r3 = run_audit(json.dumps(p_omit_ghs, ensure_ascii=False), make_valid_16_section_text(), CATALOG, today=FIXED_TODAY)
        self.assertEqual(r3["audit_status"], "EXTRACTION_FAILED", r3)
        self.assertEqual(r3["hard_errors"], [], f"模型漏提第2节不应归责供应商: {r3['hard_errors']}")

        # 17D. 原文闪点 12℃，模型错抽为 80℃ -> EXTRACTION_FAILED，不得用错抽的 80℃ 冤枉供应商“闪点分类矛盾”！
        p_wrong_fp80 = make_clean_ethanol_payload()
        p_wrong_fp80["physical_properties"]["flash_point_c"] = 80.0
        p_wrong_fp80["physical_properties"]["flash_point_raw"] = "80℃（闭杯）"
        r4 = run_audit(json.dumps(p_wrong_fp80, ensure_ascii=False), make_valid_16_section_text(), CATALOG, today=FIXED_TODAY)
        self.assertEqual(r4["audit_status"], "EXTRACTION_FAILED", r4)
        self.assertEqual(r4["hard_errors"], [], f"模型错抽闪点不应归责供应商: {r4['hard_errors']}")

        # 17E. 系统异常（JSON 解析失败）但原文可解析 -> SYSTEM_ERROR 且抢救保留原文缺陷
        raw_broken_sec = make_valid_16_section_text(swap_2_3=True)
        r5 = run_audit("{broken", raw_broken_sec, CATALOG, today=FIXED_TODAY)
        self.assertEqual(r5["audit_status"], "SYSTEM_ERROR")
        self.assertTrue(r5["partial_upstream_findings"]["preserved_hard_errors"])

    # =========================================================================
    # 最终输出法规引用守卫（虚构法规绝不可进入正式报告与飞书卡片）
    # =========================================================================
    def test_18_defect4_regulation_citation_guardrail(self):
        low_audit = run_audit(json.dumps(make_clean_ethanol_payload(), ensure_ascii=False), make_valid_16_section_text(), CATALOG, today=FIXED_TODAY)

        # 18A. 旧语义节点附带的报告正文会被忽略，Python 仍按审核字段确定结果并生成报告。
        hallucinated_report = (
            "# SDS 合规初审意见书\n\n"
            "经依据 GB 99999-2026 及《虚构化学品管理法》核查，本品符合要求，初审通过。"
        )
        fin = finalize_decision(low_audit, make_valid_semantic_json(report_markdown=hallucinated_report))
        self.assertEqual(fin["final_status"], "PRECHECK_PASSED", fin)
        self.assertIsNone(fin["report_guard"])
        self.assertEqual(fin["report_source"], "DETERMINISTIC_DIRECT")
        self.assertNotIn("GB 99999-2026", fin["final_report"])
        self.assertNotIn("虚构化学品管理法", fin["final_report"])
        self.assertNotIn("GB 99999-2026", fin["feishu_payload_json"])
        self.assertNotIn("虚构化学品管理法", fin["feishu_payload_json"])
        fake_report_citations = validate_text_citations(hallucinated_report, low_audit)
        self.assertIn("GB 99999-2026", fake_report_citations["invalid_std_codes"])

        # 18B. 语义高危字段夹带虚构版本号 GB/T 16483-2025 -> 同样拦截隔离！
        sem_fake_cit = make_valid_semantic_json()
        sem_fake_cit["checks"]["fire_vs_incompatible"]["evidence"][0]["quote"] = "依据 GB/T 16483-2025 存在表述问题"
        fin2 = finalize_decision(low_audit, sem_fake_cit)
        self.assertEqual(fin2["final_status"], "MANUAL_REVIEW_REQUIRED")
        self.assertNotIn("GB/T 16483-2025", fin2["final_report"])
        self.assertNotIn("GB/T 16483-2025", fin2["feishu_payload_json"])

        # 18C. 即使附带合法的 LLM 报告，正式输出也统一使用 Python 确定性模板。
        valid_report = (
            "# SDS 合规初审意见书\n\n"
            "经对照 GB/T 16483-2008、GB 30000.1-2024、GB 30000.7-2013 与《中华人民共和国危险化学品安全法》核查，"
            "16 项齐全且闪点与分类一致，未发现明显违规。"
        )
        fin3 = finalize_decision(low_audit, make_valid_semantic_json(report_markdown=valid_report))
        self.assertEqual(fin3["final_status"], "PRECHECK_PASSED", fin3)
        self.assertEqual(fin3["report_source"], "DETERMINISTIC_DIRECT")
        self.assertNotIn("16 项齐全", fin3["final_report"])

        # 18D. 独立 Stage 5 /guard-report：报告与终审状态措辞矛盾 + 中文紧邻无空格虚构法规（如“依据GB 99999-2026”）均拦截，且同步降级飞书卡片！
        g_res = guard_report_output("本品初审通过，准予入库。", "REJECT_NONCOMPLIANT", low_audit, "确定性退回报告")
        self.assertTrue(g_res["quarantined"])
        self.assertEqual(g_res["safe_report_body"], "确定性退回报告")

        cit_nospace = validate_text_citations("依据GB 99999-2026及GB/T 16483-2025规定判定合规。", low_audit)
        self.assertFalse(cit_nospace["valid"], cit_nospace)
        self.assertIn("GB 99999-2026", cit_nospace["invalid_std_codes"])
        self.assertIn("GB/T 16483-2025", cit_nospace["invalid_std_codes"])

        # 18E. 自由文本中的虚构法规不能通过 audit warnings 临时进入白名单。
        poisoned_audit = dict(low_audit)
        poisoned_audit["warnings"] = list(low_audit.get("warnings") or []) + ["请依据《测试占位文件XYZ》与 GB 99999-2026 复核"]
        fake_from_warning = validate_text_citations("依据《测试占位文件XYZ》和 GB 99999-2026 核查。", poisoned_audit)
        self.assertFalse(fake_from_warning["valid"], fake_from_warning)
        self.assertIn("《测试占位文件XYZ》", fake_from_warning["invalid_book_titles"])
        self.assertIn("GB 99999-2026", fake_from_warning["invalid_std_codes"])

        poisoned_report = make_valid_semantic_json(
            report_markdown="# SDS 合规初审意见书\\n\\n依据《测试占位文件XYZ》与 GB 99999-2026 核查，本品符合要求。"
        )
        poisoned_final = finalize_decision(poisoned_audit, poisoned_report)
        self.assertEqual(poisoned_final["report_source"], "DETERMINISTIC_DIRECT")
        self.assertNotIn("测试占位文件XYZ", poisoned_final["final_report"])
        self.assertNotIn("GB 99999-2026", poisoned_final["feishu_payload_json"])
        self.assertIn("未登记文件名已隐藏", poisoned_final["final_report"])

        # 解耦 Stage 5 完整同步测试：Stage 4 绿灯 -> Stage 5 LLM 虚构无空格法规 -> 同步降级为非绿飞书卡片且不含虚构法规
        fin_stage4 = finalize_decision(low_audit, make_valid_semantic_json())
        self.assertEqual(fin_stage4["final_status"], "PRECHECK_PASSED")
        s5_bad = apply_stage5_report_guard(fin_stage4, "经对照依据GB 99999-2026与《虚构化学品合规总则》核查，全部达标。", low_audit)
        self.assertTrue(s5_bad["quarantined"])
        self.assertEqual(s5_bad["final_status"], "MANUAL_REVIEW_REQUIRED")
        self.assertNotEqual(s5_bad["feishu_payload"]["card"]["header"]["template"], "green")
        self.assertNotIn("GB 99999-2026", s5_bad["feishu_payload_json"])
        self.assertNotIn("虚构化学品合规总则", s5_bad["feishu_payload_json"])

        # Stage 5 润色节点超时 -> 绿灯降级 SYSTEM_ERROR 紫卡；若原 Stage 4 为红牌退回则仍保留 REJECT_NONCOMPLIANT 红卡
        s5_timeout = apply_stage5_report_guard(fin_stage4, "", low_audit, upstream_report_error="ReadTimeout 30s")
        self.assertEqual(s5_timeout["final_status"], "SYSTEM_ERROR")
        self.assertEqual(s5_timeout["feishu_payload"]["card"]["header"]["template"], "purple")

    # =========================================================================
    # 旧流兼容、反盲信上游、下游故障保留上游、未知≠安全、飞书交付校验
    # =========================================================================
    def test_19_defect5_compat_antitrust_degradation_coverage_and_delivery(self):
        # 19A. 旧版 Dify『打包飞书卡片』兼容性验证：非供应商高危均不得落入默认 RED + @所有人！
        a_sys = run_audit("{bad json", "", CATALOG, today=FIXED_TODAY)
        a_ext = run_audit(json.dumps({**make_clean_ethanol_payload(), "emergency_phone_raw": None}, ensure_ascii=False), make_valid_16_section_text(), CATALOG, today=FIXED_TODAY)
        a_ins = run_audit(json.dumps({"product_name_cn": "", "supplier_name": "", "emergency_phone_raw": "021-57072055", "components": [], "ghs_classification": {"raw_quote": "无资料"}}, ensure_ascii=False), "", CATALOG, today=FIXED_TODAY)
        a_rej = run_audit(json.dumps({**make_clean_ethanol_payload(), "emergency_phone_raw": "+65 6261 5033"}, ensure_ascii=False), make_valid_16_section_text(sec1="产品名称：无水乙醇\n供应商：新企\n应急电话：+65 6261 5033"), CATALOG, today=FIXED_TODAY)
        a_ok = run_audit(json.dumps(make_clean_ethanol_payload(), ensure_ascii=False), make_valid_16_section_text(), CATALOG, today=FIXED_TODAY)

        for label, a_obj, exp_color, exp_at in [
            ("SYSTEM_ERROR", a_sys, "orange", False),
            ("EXTRACTION_FAILED", a_ext, "orange", False),
            ("INSUFFICIENT_DATA", a_ins, "orange", False),
            ("REJECT_NONCOMPLIANT", a_rej, "red", True),
            ("PRECHECK_PASSED", a_ok, "green", False),
        ]:
            card = simulate_legacy_feishu_pack(json.dumps(a_obj, ensure_ascii=False))
            self.assertEqual(card["color"], exp_color, f"{label} 旧画布颜色不兼容: {card}")
            self.assertEqual(card["at_all"], exp_at, f"{label} 旧画布 @所有人 误触发: {card}")

        # 19B. 反盲信上游（支柱 #3）：上游只伪造一个 audit_status=PRECHECK_PASSED 但缺少审核证据 -> 必须拦截！
        forged_low = {"product": "测试品", "supplier": "测试厂", "audit_status": "PRECHECK_PASSED", "risk_level": "LOW", "hard_errors": [], "warnings": []}
        fin_forged = finalize_decision(forged_low, make_valid_semantic_json())
        self.assertEqual(fin_forged["final_status"], "INSUFFICIENT_DATA", fin_forged)
        self.assertNotEqual(fin_forged["feishu_payload"]["card"]["header"]["template"], "green")

        # 19C. 下游语义节点超时/故障时，必须保留上游已确认的供应商高危发现（支柱 #5）！
        fin_deg_high = finalize_decision(a_rej, None, upstream_semantic_error="LLM request timed out after 60s")
        self.assertEqual(fin_deg_high["final_status"], "REJECT_NONCOMPLIANT", fin_deg_high)
        self.assertTrue(fin_deg_high["degraded_mode"])
        self.assertTrue(fin_deg_high["merged_hard_errors"])
        self.assertTrue(any("timed out" in e for e in fin_deg_high["downstream_errors"]))
        self.assertIn("应急电话不合规", fin_deg_high["final_report"])

        # 上游为通过，但下游语义超时 -> SYSTEM_ERROR，绝不绿灯放行！
        fin_deg_ok = finalize_decision(a_ok, None, upstream_semantic_error="LLM timeout")
        self.assertEqual(fin_deg_ok["final_status"], "SYSTEM_ERROR", fin_deg_ok)

        # 19D. 数据库覆盖不足区分（支柱 #6）：分别验证 CBI 保密组分与无 CAS 未知组分均不可自动通过！
        p_cbi = make_clean_ethanol_payload()
        p_cbi["product_name_cn"] = "特种未收录制剂"
        p_cbi["is_mixture"] = False
        p_cbi["components"] = [{"name": "某专有未知助剂X", "cas_no": "", "concentration_raw": "100%", "concentration_min": 100.0, "concentration_max": 100.0}]
        p_cbi["ghs_classification"] = {"is_hazardous_claimed": False, "h_codes": [], "raw_quote": "非危"}
        p_cbi["physical_properties"] = {"physical_state": "液体", "flash_point_c": None}
        p_cbi["transport_info"] = {}
        r_cbi = run_audit(json.dumps(p_cbi, ensure_ascii=False), make_valid_16_section_text(sec2="非危", sec3="某专有未知助剂X 100%", sec9="液体\n闪点：不适用", sec14="非危货"), CATALOG, today=FIXED_TODAY)
        self.assertEqual(r_cbi["audit_status"], "MANUAL_REVIEW_REQUIRED", r_cbi)
        self.assertEqual(r_cbi["component_details"][0]["coverage_status"], "UNMATCHED_CBI_UNDISCLOSED")

        p_unk = make_clean_ethanol_payload()
        p_unk["product_name_cn"] = "未知合成助剂制剂"
        p_unk["is_mixture"] = False
        p_unk["components"] = [{"name": "某未知合成助剂X", "cas_no": "", "concentration_raw": "100%", "concentration_min": 100.0, "concentration_max": 100.0}]
        p_unk["ghs_classification"] = {"is_hazardous_claimed": False, "h_codes": [], "raw_quote": "非危"}
        p_unk["physical_properties"] = {"physical_state": "液体", "flash_point_c": None}
        p_unk["transport_info"] = {}
        r_unk = run_audit(json.dumps(p_unk, ensure_ascii=False), make_valid_16_section_text(sec2="非危", sec3="某未知合成助剂X 100%", sec9="液体\n闪点：不适用", sec14="非危货"), CATALOG, today=FIXED_TODAY)
        self.assertEqual(r_unk["audit_status"], "MANUAL_REVIEW_REQUIRED", r_unk)
        self.assertEqual(r_unk["component_details"][0]["coverage_status"], "UNMATCHED_NO_CAS_UNVERIFIED")

        # 19E. 飞书发送结果校验（拦截 HTTP 200 但业务码非 0 静默失败）
        d_ok = verify_feishu_delivery(200, '{"code":0,"msg":"success"}', final_status="REJECT_NONCOMPLIANT")
        self.assertEqual(d_ok["delivery_status"], "DELIVERED")
        d_kw = verify_feishu_delivery(200, '{"code":19024,"msg":"Key Words Not Found"}', final_status="REJECT_NONCOMPLIANT")
        self.assertEqual(d_kw["delivery_status"], "DELIVERY_FAILED")
        self.assertFalse(d_kw["retryable"])
        self.assertEqual(d_kw["preserved_final_status"], "REJECT_NONCOMPLIANT")
        d_500 = verify_feishu_delivery(502, "Bad Gateway", final_status="MANUAL_REVIEW_REQUIRED")
        self.assertEqual(d_500["delivery_status"], "DELIVERY_FAILED")
        self.assertTrue(d_500["retryable"])

    # =========================================================================
    # 架构级主动拓展边界（自审主动排查出的同类隐蔽盲区）
    # =========================================================================
    def test_20_proactive_edge_cases_cas_attribution_conc_swap_range_and_ineq(self):
        # 20A. 模型抄错 CAS（原文是正确的 64-17-5，模型抄成 64-67-5 或 64-17-9）-> EXTRACTION_FAILED，严禁记入供应商 hard_errors！
        p_misread_cas = make_clean_ethanol_payload()
        p_misread_cas["components"][0]["cas_no"] = "64-67-5"
        r_mis1 = run_audit(json.dumps(p_misread_cas, ensure_ascii=False), make_valid_16_section_text(), CATALOG, today=FIXED_TODAY)
        self.assertEqual(r_mis1["audit_status"], "EXTRACTION_FAILED", r_mis1)
        self.assertEqual(r_mis1["hard_errors"], [], f"模型抄错CAS不应归责供应商: {r_mis1['hard_errors']}")

        p_misread_badsum = make_clean_ethanol_payload()
        p_misread_badsum["components"][0]["cas_no"] = "64-17-9"
        r_mis2 = run_audit(json.dumps(p_misread_badsum, ensure_ascii=False), make_valid_16_section_text(), CATALOG, today=FIXED_TODAY)
        self.assertEqual(r_mis2["audit_status"], "EXTRACTION_FAILED", r_mis2)
        self.assertEqual(r_mis2["hard_errors"], [], f"模型抄错校验位不应归责供应商: {r_mis2['hard_errors']}")

        # 20B. 相邻组分浓度串行调换（原文：乙醇 90%、甲醇 10%，模型把乙醇错抽成 10%）-> 必须拦截！
        raw_two = make_valid_16_section_text(sec3="乙醇 CAS: 64-17-5 90%\n甲醇 CAS: 67-56-1 10%")
        p_swap = make_clean_ethanol_payload()
        p_swap["is_mixture"] = True
        p_swap["components"] = [
            {"name": "乙醇", "cas_no": "64-17-5", "concentration_raw": "10%", "concentration_min": 10.0, "concentration_max": 10.0},
            {"name": "甲醇", "cas_no": "67-56-1", "concentration_raw": "10%", "concentration_min": 10.0, "concentration_max": 10.0},
        ]
        r_swap = run_audit(json.dumps(p_swap, ensure_ascii=False), raw_two, CATALOG, today=FIXED_TODAY)
        self.assertEqual(r_swap["audit_status"], "EXTRACTION_FAILED", r_swap)
        self.assertTrue(any("组分浓度" in x for x in r_swap["extraction_anomalies"]), r_swap)

        # 同一行的多个组分也必须独立绑定浓度，不能把本行另一组分的正确数值借来放行。
        raw_same_line = make_valid_16_section_text(sec3="水 CAS: 7732-18-5 95% 氯化钠 CAS: 7647-14-5 5%")
        p_same_line = make_clean_ethanol_payload()
        p_same_line["is_mixture"] = True
        p_same_line["components"] = [
            {"name": "水", "cas_no": "7732-18-5", "concentration_raw": "5%", "concentration_min": 5.0, "concentration_max": 5.0},
            {"name": "氯化钠", "cas_no": "7647-14-5", "concentration_raw": "95%", "concentration_min": 95.0, "concentration_max": 95.0},
        ]
        r_same_line = run_audit(json.dumps(p_same_line, ensure_ascii=False), raw_same_line, CATALOG, today=FIXED_TODAY)
        self.assertEqual(r_same_line["audit_status"], "EXTRACTION_FAILED", r_same_line)
        self.assertTrue(any("组分浓度" in x for x in r_same_line["extraction_anomalies"]), r_same_line)

        # 20C. 闪点无空格范围 12-15℃ 不误判为 -15℃，且原文 >23℃ 被模型丢掉不等号时必须捕获！
        raw_range = make_valid_16_section_text(sec9="外观：无色液体\n闭杯闪点：12-15℃\n初沸点：78.3℃")
        p_range = make_clean_ethanol_payload()
        p_range["physical_properties"]["flash_point_c"] = 12.0
        p_range["physical_properties"]["flash_point_raw"] = "12-15℃"
        r_range = run_audit(json.dumps(p_range, ensure_ascii=False), raw_range, CATALOG, today=FIXED_TODAY)
        self.assertEqual(r_range["audit_status"], "PRECHECK_PASSED", r_range)

        raw_ineq = make_valid_16_section_text(sec2="易燃液体类别3 H226", sec9="外观：无色液体\n闭杯闪点：>23℃\n初沸点：110℃")
        p_ineq = make_clean_ethanol_payload()
        p_ineq["ghs_classification"] = {"is_hazardous_claimed": True, "flammable_liquid_category_claimed": 3, "h_codes": ["H226"], "raw_quote": "易燃液体类别3 H226"}
        p_ineq["physical_properties"] = {"physical_state": "液体", "flash_point_c": 23.0, "flash_point_method": "闭杯", "flash_point_raw": "23℃", "boiling_point_c": 110.0, "boiling_point_raw": "初沸点：110℃"}
        r_ineq = run_audit(json.dumps(p_ineq, ensure_ascii=False), raw_ineq, CATALOG, today=FIXED_TODAY)
        self.assertEqual(r_ineq["audit_status"], "EXTRACTION_FAILED", r_ineq)
        self.assertTrue(any("不等号" in x for x in r_ineq["extraction_anomalies"]), r_ineq)

        # 20D. 原文第1节明确区分普通办公电话与海外应急电话，模型错抓办公电话冒充应急电话 -> EXTRACTION_FAILED！
        raw_office = make_valid_16_section_text(sec1="产品名称：无水乙醇\n供应商：跨国化工\n办公电话：021-88881111\n24小时应急咨询电话：+65 6261 5033")
        p_office = make_clean_ethanol_payload()
        p_office["supplier_name"] = "跨国化工"
        p_office["emergency_phone_raw"] = "021-88881111"
        r_office = run_audit(json.dumps(p_office, ensure_ascii=False), raw_office, CATALOG, today=FIXED_TODAY)
        self.assertEqual(r_office["audit_status"], "EXTRACTION_FAILED", r_office)
        self.assertTrue(any("错抓普通电话" in x for x in r_office["extraction_anomalies"]), r_office)

        # 20E. 模型漏提 UN 编号 & 中文紧邻 H 码（如“危害H225易燃”“编号UN1170”）-> 均准确捕获！
        raw_tight = make_valid_16_section_text(sec2="危害H225易燃液体类别2", sec14="编号UN1170 3类 PG II")
        p_miss_un = make_clean_ethanol_payload()
        p_miss_un["ghs_classification"]["raw_quote"] = "危害H225易燃液体类别2"
        p_miss_un["transport_info"]["un_number"] = None
        r_miss_un = run_audit(json.dumps(p_miss_un, ensure_ascii=False), raw_tight, CATALOG, today=FIXED_TODAY)
        self.assertEqual(r_miss_un["audit_status"], "EXTRACTION_FAILED", r_miss_un)
        self.assertTrue(any("UN编号" in x for x in r_miss_un["extraction_anomalies"]), r_miss_un)

    def test_21_four_user_facing_result_categories(self):
        low_audit = run_audit(json.dumps(make_clean_ethanol_payload(), ensure_ascii=False), make_valid_16_section_text(), CATALOG, today=FIXED_TODAY)
        semantic = make_valid_semantic_json()
        self.assertEqual(finalize_decision(low_audit, semantic)["result_category"], "PASSED")

        noncompliant = dict(low_audit)
        noncompliant["audit_status"] = "REJECT_NONCOMPLIANT"
        noncompliant["hard_errors"] = ["示例规则确认问题"]
        self.assertEqual(finalize_decision(noncompliant, semantic)["result_category"], "NONCOMPLIANT")

        manual_review = dict(low_audit)
        manual_review["warnings"] = ["需要人工复核"]
        self.assertEqual(finalize_decision(manual_review, semantic)["result_category"], "MANUAL_REVIEW")

        insufficient = dict(low_audit)
        insufficient["audit_status"] = "INSUFFICIENT_DATA"
        insufficient["insufficient_data_reasons"] = ["关键字段缺失"]
        self.assertEqual(finalize_decision(insufficient, semantic)["result_category"], "MANUAL_REVIEW")

        extraction_failed = dict(low_audit)
        extraction_failed["extraction_anomalies"] = ["模型抽取待复核"]
        self.assertEqual(finalize_decision(extraction_failed, semantic)["result_category"], "MANUAL_REVIEW")

        self.assertEqual(finalize_decision(None, None)["result_category"], "SYSTEM_ERROR")

    def test_22_dify_result_adapter_and_safe_fallback(self):
        audit = run_audit(json.dumps(make_clean_ethanol_payload(), ensure_ascii=False), make_valid_16_section_text(), CATALOG, today=FIXED_TODAY)
        final = finalize_decision(audit, make_valid_semantic_json())
        adapted = read_dify_result(json.dumps(final, ensure_ascii=False), 200)
        self.assertEqual(adapted["result_category"], "PASSED")
        self.assertEqual(adapted["audit_report"], final["final_report"])
        self.assertEqual(json.loads(adapted["feishu_payload"]), final["feishu_payload"])

        for bad in ("", "null", "[]", "{broken", "{}"):
            with self.subTest(bad=bad):
                failed = read_dify_result(bad, 0)
                self.assertEqual(failed["result_category"], "SYSTEM_ERROR")
                self.assertEqual(json.loads(failed["feishu_payload"])["card"]["header"]["template"], "purple")
                self.assertNotIn("<at", failed["feishu_payload"])

        for key, value in (("final_report", ""), ("result_category", "NONCOMPLIANT")):
            broken = dict(final, **{key: value})
            self.assertEqual(read_dify_result(json.dumps(broken), 200)["result_category"], "SYSTEM_ERROR")
        self.assertEqual(read_dify_result(json.dumps(final), 503)["result_category"], "SYSTEM_ERROR")
        wrong_card = dict(final, feishu_payload_json=json.dumps({"msg_type": "interactive", "card": {"header": {"template": "red"}, "elements": [{}]}}))
        self.assertEqual(read_dify_result(json.dumps(wrong_card), 200)["result_category"], "SYSTEM_ERROR")

        # A complete error envelope remains readable even if the engine returned HTTP 500.
        error_final = finalize_decision(None, None)
        self.assertEqual(read_dify_result(json.dumps(error_final), 500)["final_status"], "SYSTEM_ERROR")

    def test_23_delivery_rejects_malformed_success_codes(self):
        for raw in ('[]', 'null', '"ok"', '{"code": false}', '{"code": 0.0}', '{"code": "0"}', '{}'):
            with self.subTest(raw=raw):
                result = verify_feishu_delivery(200, raw, "PRECHECK_PASSED")
                self.assertEqual(result["delivery_status"], "DELIVERY_FAILED")
                self.assertEqual(result["preserved_final_status"], "PRECHECK_PASSED")
        for raw in ('{"code": 0}', '{"StatusCode": 0}'):
            self.assertEqual(verify_feishu_delivery(200, raw)["delivery_status"], "DELIVERED")

    def test_24_pdf_page_boundary_does_not_create_missing_section(self):
        raw = make_valid_16_section_text().replace("手套。\n\n第9部分", "手套。第9部分")
        section_info = parse_sections_from_raw_text(raw)
        self.assertEqual(section_info["missing_sections"], [])
        self.assertIn("闭杯闪点", section_info["section_bodies"][9])
        audit = run_audit(json.dumps(make_clean_ethanol_payload(), ensure_ascii=False), raw, CATALOG, today=FIXED_TODAY)
        self.assertEqual(audit["audit_status"], "PRECHECK_PASSED", audit)

        # A reference to a missing chapter must not be manufactured into a chapter.
        missing = re.sub(r"第9部分 理化特性\n.*?(?=第10部分)", "", make_valid_16_section_text(), flags=re.S)
        missing = missing.replace("第8部分 接触控制和个体防护", "第8部分 接触控制和个体防护\n相关信息参见第9部分 理化特性")
        self.assertIn(9, parse_sections_from_raw_text(missing)["missing_sections"])

    def test_25_semantic_status_does_not_depend_on_prose_keywords(self):
        audit = run_audit(json.dumps(make_clean_ethanol_payload()), make_valid_16_section_text(), CATALOG, today=FIXED_TODAY)
        for status, category in (("NORMAL", "PASSED"), ("WARNING", "MANUAL_REVIEW"), ("CONFLICT", "MANUAL_REVIEW")):
            payload = make_valid_semantic_json()
            payload["checks"]["fire_vs_incompatible"]["status"] = status
            result = finalize_decision(audit, payload)
            self.assertEqual(result["result_category"], category)
            self.assertEqual(result["merged_hard_errors"], [])


    def test_six_sections_only(self):
        a = run_audit(json.dumps(make_clean_ethanol_payload()), make_valid_16_section_text(), CATALOG, today=FIXED_TODAY)
        self.assertEqual(set(a["semantic_source"]), {"2", "5", "6", "9", "10", "14"})
        self.assertEqual(set(a["semantic_source_pages"]), set(a["semantic_source"]))

    def test_label_and_spill_leads_only_request_review(self):
        a = run_audit(json.dumps(make_clean_ethanol_payload()), make_valid_16_section_text(), CATALOG, today=FIXED_TODAY)
        for key in ("label_consistency", "state_vs_spill"):
            for level in ("CONFLICT", "WARNING", "UNVERIFIED"):
                sem = make_valid_semantic_json()
                sem["checks"][key]["status"] = level
                result = finalize_decision(a, sem)
                self.assertEqual(result["semantic_validation"]["status"], "VALID")
                self.assertEqual(result["final_status"], "MANUAL_REVIEW_REQUIRED")
                self.assertFalse(result["merged_hard_errors"])

    def test_spill_requires_both_sections_and_label_requires_section_two(self):
        a = run_audit(json.dumps(make_clean_ethanol_payload()), make_valid_16_section_text(), CATALOG, today=FIXED_TODAY)
        for key, section in (("state_vs_spill", 6), ("state_vs_spill", 9), ("label_consistency", 9)):
            sem = make_valid_semantic_json()
            sem["checks"][key]["evidence"] = [{"section": section, "quote": a["semantic_source"][str(section)]}]
            result = finalize_decision(a, sem)
            self.assertEqual(result["semantic_validation"]["status"], "CONSISTENCY_ERROR")
            self.assertEqual(result["final_status"], "MANUAL_REVIEW_REQUIRED")

    def test_three_old_checks_cannot_pass(self):
        a = run_audit(json.dumps(make_clean_ethanol_payload()), make_valid_16_section_text(), CATALOG, today=FIXED_TODAY)
        sem = make_valid_semantic_json()
        for key in ("label_consistency", "state_vs_spill"):
            del sem["checks"][key]
        self.assertEqual(finalize_decision(a, sem)["final_status"], "SYSTEM_ERROR")

if __name__ == "__main__":
    unittest.main(verbosity=2)
