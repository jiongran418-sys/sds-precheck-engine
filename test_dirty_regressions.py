"""真实脏数据暴露的解析与裁决边界回归，不依赖外部模型。"""
import json
import unittest

from raw_text_verifier import (
    BOILING_LABEL_RE, FLASH_LABEL_RE, cross_verify_extraction,
    extract_component_concentrations, extract_phone_candidates,
    extract_sec9_bound_property, parse_sections_from_raw_text,
    verify_quote_in_text,
)
from test_engine import CATALOG, FIXED_TODAY, make_clean_ethanol_payload, make_valid_16_section_text, make_valid_semantic_json
from decision import validate_semantic_audit
from rules import run_audit


class TestDirtyDataRegressions(unittest.TestCase):
    def audit(self, payload=None, **sections):
        return run_audit(json.dumps(payload or make_clean_ethanol_payload()), make_valid_16_section_text(**sections), CATALOG, today=FIXED_TODAY)

    def test_starred_and_joined_page_headings(self):
        text = make_valid_16_section_text().replace("第1部分", "* 第1部分").replace("第2部分", "* 第2部分").replace("第11部分", "4第11部分")
        self.assertEqual(parse_sections_from_raw_text(text)["missing_sections"], [])
        text = make_valid_16_section_text().replace("第10部分 稳定性和反应性", "Page 6 / 1010. 稳定性和反应性")
        self.assertEqual(parse_sections_from_raw_text(text)["missing_sections"], [])

    def test_missing_chapter_cannot_be_proved_by_partial_detection(self):
        text = make_valid_16_section_text().replace("第9部分 理化特性", "无法识别的标题")
        audit = run_audit(json.dumps(make_clean_ethanol_payload()), text, CATALOG, today=FIXED_TODAY)
        self.assertNotEqual(audit["section_verification"]["confidence"], "HIGH")
        self.assertFalse(any("缺失" in item and "章节" in item for item in audit["hard_errors"]))

    def test_phone_annotations_adjacency_and_north_america(self):
        for raw in ("(+86) 0532-83889090 (24h)", "021-57072055(24h)"):
            result = extract_phone_candidates(raw)
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0]["kind"], "CN_LANDLINE")
        self.assertEqual([p["digits"] for p in extract_phone_candidates("028-85606560 0532-83889090")], ["02885606560", "053283889090"])
        self.assertEqual(extract_phone_candidates("1-703-741-5970")[0]["kind"], "OVERSEAS")

    def test_catalog_miss_and_alias_are_not_confirmed_identity_conflict(self):
        for name, cas in (("石油精", "64742-48-9"), ("氯仿 (13C, 99%)", "31717-44-9")):
            payload = make_clean_ethanol_payload()
            payload["components"] = [{"name": name, "cas_no": cas, "concentration_raw": "100%", "concentration_min": 100, "concentration_max": 100}]
            audit = self.audit(payload, sec3=f"{name} {cas} 100%")
            self.assertFalse(any("CAS" in item and "冲突" in item for item in audit["hard_errors"]), audit)

    def test_no_signal_word_does_not_borrow_next_label(self):
        payload = make_clean_ethanol_payload()
        payload["ghs_classification"] = {"is_hazardous_claimed": False, "signal_word": None, "h_codes": [], "p_codes": [], "raw_quotes": ["无警示词"]}
        audit = self.audit(payload, sec2="无危险性分类\n无警示词\n危险性说明\n无危险性说明")
        self.assertFalse(any("第2节" in item for item in audit["extraction_anomalies"]))

    def test_temperature_boundaries_and_pressure(self):
        fp = extract_sec9_bound_property("闪点 35°C 分解温度 无资料", FLASH_LABEL_RE)
        self.assertEqual(fp["state"], "VALUE")
        self.assertEqual(fp["celsius_vals"], [35])
        bp = extract_sec9_bound_property("沸点 >140°C 在0.003 hPa", BOILING_LABEL_RE)
        self.assertEqual(bp["celsius_vals"], [140])
        self.assertEqual(bp["ineq_op"], ">")
        self.assertEqual(bp["pressure_raw"], ["0.003 hPa"])

    def test_temperature_before_label_and_unparsed_are_distinct_from_na(self):
        bp = extract_sec9_bound_property("熔点 / 凝固点 约32°F (0°C) 未知\n100 °C\n沸点/沸点范围\n闪火点 含水基材料,无可燃成分 未知", BOILING_LABEL_RE)
        self.assertEqual(bp["state"], "VALUE")
        self.assertEqual(bp["celsius_vals"], [100])
        self.assertEqual(extract_sec9_bound_property("沸点\n闪点 无资料", BOILING_LABEL_RE)["state"], "UNPARSED")
        self.assertEqual(extract_sec9_bound_property("沸点 无资料", BOILING_LABEL_RE)["state"], "NA")

    def test_multiline_component_concentrations(self):
        components = [{"name": "二烷基二硫代磷酸锌", "cas_no": "68649-42-3"}, {"name": "石墨", "cas_no": "7782-42-5"}]
        lines = ["浓度范围 (% w/w)", "二烷基二硫代磷酸锌 68649-42-3 Skin Irrit.2; H315 0 - 1.99", "Eye Irrit.2A; H319", "石墨 7782-42-5 10~20 无"]
        first = extract_component_concentrations(lines, components, 0)
        self.assertEqual([(v["lo"], v["hi"]) for v in first], [(0, 1.99)])
        self.assertEqual([(v["lo"], v["hi"]) for v in extract_component_concentrations(lines, components, 1)], [(10, 20)])
        lines = ["含量 W %", "石墨 7782-42-5 <10 无"]
        self.assertEqual(extract_component_concentrations(lines, components, 1)[0]["hi"], 10)

    def test_specific_limits_and_combined_concentration_bounds(self):
        components = [{"name": "过氧化氢[含量>8%]", "cas_no": "7722-84-1"}]
        lines = ["浓度 %", "过氧化氢[含量>8%] 7722-84-1", "Ox. Liq. 2 H272", "20-40%", "具体浓度限制 C ≥ 70%"]
        self.assertEqual([(v["lo"], v["hi"]) for v in extract_component_concentrations(lines, components, 0)], [(20, 40)])
        components = [{"name": "氢氧化钠", "cas_no": "1310-73-2"}]
        self.assertEqual([(v["lo"], v["hi"]) for v in extract_component_concentrations(["氢氧化钠 1310-73-2 >=48% - <=52%"], components, 0)], [(48, 52)])

    def test_alternative_cas_is_not_counted_as_separate_missing_components(self):
        text = make_valid_16_section_text(sec3="包含以下 CAS 编号中的一个或多个:64742-53-6、64742-54-7\n乙醇 64-17-5 99.8%")
        check = cross_verify_extraction(make_clean_ethanol_payload(), text, parse_sections_from_raw_text(text))
        self.assertFalse(any("漏提-第3节组分" in item for item in check["extraction_anomalies"]))
        self.assertTrue(any("备选CAS" in item for item in check["unverified_items"]))

    def test_unicode_cas_and_separate_quotes(self):
        payload = make_clean_ethanol_payload()
        payload["ghs_classification"]["raw_quotes"] = ["易燃液体类别2", "警示词：危险"]
        payload["ghs_classification"].pop("raw_quote")
        audit = self.audit(payload, sec3="乙醇 CAS: 64‐17‐5 含量: 99.8%")
        self.assertEqual(audit["extraction_anomalies"], [])
        payload["ghs_classification"]["raw_quotes"] = ["易燃液体类别2，这里是虚构的原文"]
        self.assertTrue(self.audit(payload)["extraction_anomalies"])

    def test_unknown_cup_method_cannot_hard_reject_classification(self):
        payload = make_clean_ethanol_payload()
        payload["ghs_classification"]["flammable_liquid_category_claimed"] = 3
        payload["ghs_classification"]["h_codes"] = ["H226"]
        payload["ghs_classification"]["raw_quote"] = "易燃液体类别3 H226 警示词：警告"
        payload["physical_properties"].update(flash_point_c=64, flash_point_method=None, flash_point_raw="64°C")
        audit = self.audit(payload, sec2="易燃液体类别3 H226 警示词：警告", sec9="外观 无色液体\n闪点 64°C\n沸点 78.3°C")
        self.assertFalse(any("跨节逻辑矛盾" in item for item in audit["hard_errors"]))
        self.assertTrue(any("方法未注明" in item for item in audit["warnings"]))

    def test_index_number_is_not_a_cas_and_missing_scope_is_unverified(self):
        payload = make_clean_ethanol_payload()
        audit = self.audit(payload, sec3="乙醇 64-17-5 99.8% Index:649-466-00-2")
        self.assertFalse(any("466-00-2" in item for item in audit["extraction_anomalies"]))
        payload["ghs_classification"]["raw_quotes"] = ["原文中的分类"]
        text = make_valid_16_section_text().replace("第2部分 危险性概述", "无法定位的第二节")
        audit = run_audit(json.dumps(payload), text, CATALOG, today=FIXED_TODAY)
        self.assertFalse(any("第2节引文" in item for item in audit["extraction_anomalies"]))
        self.assertTrue(any("第2节未能可靠定位" in item for item in audit["unverified_checks"]))

    def test_repeated_section_heading_keeps_all_continuation_rows(self):
        text = make_valid_16_section_text(sec3="乙醇 64-17-5 99.8%\n--- 第2页 ---\n第3部分 成分/组成信息\n甲醇 67-56-1 0.2%")
        body = parse_sections_from_raw_text(text)["section_bodies"][3]
        self.assertIn("64-17-5", body)
        self.assertIn("67-56-1", body)
        self.assertNotIn(3, parse_sections_from_raw_text(text)["duplicate_sections"])
        self.assertIn(3, parse_sections_from_raw_text(text + "\n第3部分 成分/组成信息\n甲醇 67-56-1 0.2%是后置重复章")["duplicate_sections"])
        components = [{"name": "甲醇", "cas_no": "67-56-1"}]
        evidence = extract_component_concentrations(["组分名称 % 标识符", "甲醇 ≥10 - <20 CAS:67-56-1"], components, 0)
        self.assertEqual([(item["lo"], item["hi"]) for item in evidence], [(10, 20)])

    def test_property_letter_prefix_and_two_columns(self):
        self.assertEqual(extract_sec9_bound_property("g) 闪点 -17 °C", FLASH_LABEL_RE)["celsius_vals"], [-17])
        self.assertEqual(extract_sec9_bound_property("熔点 79.2°C      沸点/沸点范围:196.8°C", BOILING_LABEL_RE)["celsius_vals"], [196.8])
        self.assertEqual(extract_sec9_bound_property("热分解 稳定至沸点.", BOILING_LABEL_RE)["state"], "ABSENT")

    def test_low_pressure_boiling_lower_bound_is_not_exact_boiling(self):
        payload = make_clean_ethanol_payload()
        payload["physical_properties"].update(flash_point_c=316, flash_point_raw="316°C 闭杯", boiling_point_c=140, boiling_point_raw=">140°C 在0.003 hPa")
        audit = self.audit(payload, sec9="外观 无色液体\n闭杯闪点 316°C\n沸点 >140°C 在0.003 hPa")
        self.assertFalse(any("闪点下界" in item for item in audit["warnings"]))

    def test_semantic_quote_length_ignores_pdf_alignment_spacing(self):
        audit = self.audit()
        semantic = make_valid_semantic_json()
        quote = "使用干粉、二氧化碳或抗溶性泡沫灭火。"
        spaced = quote.replace("、", "、" + " " * 700)
        audit["semantic_source"]["5"] = spaced
        semantic["checks"]["fire_vs_incompatible"]["evidence"][0]["quote"] = spaced
        result = validate_semantic_audit(semantic, audit)
        self.assertEqual(result["status"], "VALID", result)
        self.assertLess(len(result["cross_section_checks"]["fire_vs_incompatible"]["evidence"][0]["quote"]), 100)
        semantic["checks"]["fire_vs_incompatible"]["evidence"][0]["quote"] = "编造" * 301
        self.assertNotEqual(validate_semantic_audit(semantic, audit)["status"], "VALID")

    def test_quote_match_allows_pdf_punctuation_normalization(self):
        source = "和碱及金属混合时产生反应. 应避免的条件无相关详细资料. 不相容的物质: 无相关详细资料."
        model_quote = "和碱及金属混合时产生反应。\n应避免的条件无相关详细资料。\n不相容的物质: 无相关详细资料。"
        self.assertTrue(verify_quote_in_text(model_quote, source))

    def test_quote_match_skips_cross_page_header_block(self):
        source = (
            "运输工具应配备灭火材料。\n--- 第 13 页 ---\n"
            "BEZPEČNOSTNÍ LISTY（MSDS）\n化学品安全技术说明书（MSDS）\n"
            "Bambu Lab 固体胶\nČ: ABC Datum: 2023 Strana 13 z 18\n"
            "合使用。防止阳光直射。"
        )
        quote = "运输工具应配备灭火材料。\n--- 第 13 页 ---\n合使用。防止阳光直射。"
        self.assertTrue(verify_quote_in_text(quote, source))
        self.assertFalse(verify_quote_in_text("运输工具应配备灭火材料。禁止与水混合。", source))

    def test_section_parser_keeps_page_ranges_for_audit_traceability(self):
        text = make_valid_16_section_text(sec14="运输信息第一页\n--- 第 3 页 ---\n运输信息第二页")
        parsed = parse_sections_from_raw_text(text)
        pages = [fragment["page"] for fragment in parsed["section_fragments"][14] if fragment["page"] is not None]
        self.assertEqual(pages, [3])


if __name__ == "__main__":
    unittest.main(verbosity=2)
