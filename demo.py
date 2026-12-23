"""离线演示原文核验，使用合成 SDS，不读取用户 PDF，不做正式合规裁决。"""
from raw_text_verifier import cross_verify_extraction, parse_sections_from_raw_text
from test_engine import make_clean_ethanol_payload, make_valid_16_section_text


def main():
    raw = make_valid_16_section_text()
    sections = parse_sections_from_raw_text(raw)
    print("合成 SDS / 第 14 节原文：", sections["section_bodies"][14])
    for number in ("UN1170", "UN2038"):
        extracted = make_clean_ethanol_payload()
        extracted["transport_info"]["un_number"] = number
        result = cross_verify_extraction(extracted, raw, sections)
        issues = result["extraction_anomalies"]
        print(f"模拟抽取 {number} →", "；".join(issues) if issues else "未发现抽取异常")
    print("以上只核对原文，未执行目录审核或正式裁决。")


if __name__ == "__main__":
    main()
