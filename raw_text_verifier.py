"""
独立于大模型抽取结果的 SDS 原始文本（raw_text）解析与【双向交叉核验】模块。
核心职责：
1. 独立识别 1~16 节存在性、先后顺序、重复章节与实质正文（空壳判断）；
2. 建立严格的双向原文核验机制（raw_text ⇄ sds_json）：
   - 第1节：产品名、供应商、应急电话（模型漏提 / 幻觉篡改 / 错抓普通办公电话）；
   - 第2节：H 码漏提与跨节串台、中文危险声明漏提、非空第2节被模型抽空、`raw_quote` 核验；
   - 第3节：CAS 漏提（如漏提甲醇组分）、幻觉 CAS、组分浓度与原文局部窗口一致性；
   - 第9节：严格绑定“字段名称 + 数值 + 单位 + 闭/开杯方法”的双向闪点与沸点验证（杜绝用蒸气压 20℃ 冒充闪点、杜绝华氏度未换算、杜绝漏提闪点）；
   - 第14节：UN 编号漏提与幻觉；
   - 日期：修订日期漏提与原文存在性核验。
3. 显式输出 `field_anomalies` 布尔标记，供 `rules.py` 严格区分：
   「原文真实缺失（供应商问题）」vs「模型抽取失败/漏提/错提（非供应商违规）」vs「系统异常」。
"""
import re
import unicodedata
from collections import Counter

from catalog_matcher import parse_concentration_interval

SECTION_KEYWORDS: dict[int, tuple[str, ...]] = {
    1: ("化学品", "化學品", "企业标识", "企业标示", "产品标识", "标识", "标示", "標識", "標示", "制造商", "供应商", "廠商", "物品与厂商", "物品與廠商", "identification"),
    2: ("危险性", "危险标识", "危害", "危險", "辨識", "辨识", "hazard"),
    3: ("成分", "组成", "组分", "組成", "組分", "composition", "ingredients"),
    4: ("急救", "first aid", "first-aid"),
    5: ("消防", "灭火", "滅火", "fire-fighting", "fire fighting"),
    6: ("泄漏", "泄露", "洩漏", "意外释放", "意外排放", "accidental release"),
    7: ("操作", "处置", "储存", "贮存", "存储", "储藏", "搬运", "處理", "處置", "儲存", "儲藏", "handling", "storage"),
    8: ("接触控制", "个体防护", "个人防护", "人身保护", "暴露控制", "暴露", "防护", "防護", "接觸", "exposure", "protection"),
    9: ("理化", "物理", "化学性质", "化學性質", "physical", "chemical properties"),
    10: ("稳定", "反应", "穩定", "反應", "stability", "reactivity"),
    11: ("毒理", "毒性", "toxicolog"),
    12: ("生态", "生態", "ecolog"),
    13: ("废弃", "廢棄", "处置", "處置", "disposal"),
    14: ("运输", "運輸", "运送", "運送", "transport"),
    15: ("法规", "法規", "监管", "規章", "规章", "管理信息", "法律", "regulatory"),
    16: ("其他", "其它", "other information"),
}

SHELL_SUBHEADINGS = {
    "一般处理", "吸入", "皮肤接触", "眼睛接触", "吞咽", "食入", "灭火剂", "合适的灭火剂", "不合适的灭火剂",
    "特殊危害", "特别危险性", "纯物质或混合物引起的特殊危害", "对消防队员的建议", "对消防人员的建议",
    "个人预防措施", "个人预防措施防护设备和应急程序", "环境预防措施", "清理方法", "收集和清理的方法及材料",
    "搬运", "储存", "安全处置的注意事项", "安全储存条件", "安全储存条件包含所有不相容物", "特殊用途",
    "预防", "响应", "处置", "颜色", "气味", "气味阈值", "气味阀值",
    "ph", "ph值", "熔点", "沸点", "熔点/凝固点", "初沸点和沸程", "闪点", "闭杯", "闭杯测试",
    "蒸发率", "蒸发率乙醚=1", "易燃性", "易燃性固体气体", "蒸汽压", "蒸汽压pa", "蒸汽密度", "比重",
    "溶解度", "水中溶解度", "辛醇/水分配系数logkow", "引燃温度自燃温度", "分解温度", "粘度",
    "反应性", "化学稳定性", "可能的危害反应", "应避免的情况", "应避免的材料", "危害的分解产物",
    "废物处置方法", "联合国运输号", "联合国运输适合的船运名", "运输危害类别", "包装类别",
    "环境危害", "操作特别注意事项", "散装运输", "其他信息", "无其他信息", "纯物质或混合物的分类", "标签要素",
    "其他危害", "急救措施", "消防措施", "泄漏应急处理", "操作处置与储存", "废弃处置", "运输信息",
    "最重要的症状及影响", "最重要的症状及影响包括急性与慢性的", "应急医疗救护指导", "应急医疗救护指导和必要的特殊治疗措施",
    "眼部防护", "身体防护", "呼吸系统防护", "热危害", "暴露控制",
    "道路及铁路运输", "国际海运危险货物规则", "国际民航组织", "国际航空运输协会", "等级/div", "次要类别", "ems",
    "级别", "对环境有害", "海洋污染", "dnel/pnec", "dnel/pnec值", "其他", "其它",
}

HISTORICAL_CONTEXT_RE = re.compile(
    r"(?:替代|代替|取代|废止|作废|修订自|原为|前身为|不再适用|旧版|历史版本|supersedes|replaces|replaced by|obsolete)",
    re.I,
)

HYPHEN = r"[\-—–－‐‑\s]*"
DEPRECATED_STANDARDS_RULES: list[dict] = [
    {"pattern": rf"(?<![A-Za-z0-9])GB\s*/?\s*T?\s*16483{HYPHEN}2000(?![0-9])", "label": "GB/T 16483-2000 / GB 16483-2000", "reason": "已废止，现行推荐性国家标准为 GB/T 16483-2008", "reg_ids": ["GBT_16483_2008"]},
    {"pattern": rf"(?<![A-Za-z0-9])GB\s*13690{HYPHEN}(?:2009|1992|92)(?![0-9])", "label": "GB 13690-2009 / GB 13690-92", "reason": "已于 2025-08-01 废止，现行强制性替代标准为 GB 30000.1-2024", "reg_ids": ["GB_30000_1_2024"]},
    {"pattern": rf"(?<![A-Za-z0-9])GB\s*/?\s*T?\s*17519(?:\.2)?{HYPHEN}2003(?![0-9])", "label": "GB/T 17519.2-2003", "reason": "已废止，现行推荐性国家标准为 GB/T 17519-2013", "reg_ids": ["GBT_17519_2013"]},
    {"pattern": rf"(?<![A-Za-z0-9])GBZ\s*2(?:\.1)?{HYPHEN}(?:2007|2002)(?![0-9])", "label": "GBZ 2.1-2007 / GBZ 2-2002", "reason": "已废止，现行强制性国家职业卫生标准为 GBZ 2.1-2019（含第1、2号修改单）", "reg_ids": ["GBZ_2_1_2019"]},
    {"pattern": rf"(?:(?<![A-Za-z0-9])GB\s*12268{HYPHEN}(?:2012|2005|1990|90)(?![0-9])|危险货物品名表\s*[\-—–－(（]?\s*(?:2012|2005))", "label": "GB 12268-2012 / 2005《危险货物品名表》", "reason": "已于 2025-10-01 废止，现行强制性替代标准为 GB 12268-2025", "reg_ids": ["GB_12268_6944_2025"]},
    {"pattern": rf"(?<![A-Za-z0-9])GB\s*6944{HYPHEN}(?:2012|2005|1986|86)(?![0-9])", "label": "GB 6944-2012 / 2005《危险货物分类和品名编号》", "reason": "已于 2025-10-01 废止，现行强制性替代标准为 GB 6944-2025", "reg_ids": ["GB_12268_6944_2025"]},
    {"pattern": rf"(?<![A-Za-z0-9])TJ\s*36{HYPHEN}(?:1979|79)(?![0-9])", "label": "TJ 36-79", "reason": "早已废止的历史卫生标准，现行职业接触限值标准为 GBZ 2.1-2019", "reg_ids": ["GBZ_2_1_2019"]},
    {"pattern": r"危险化学品名录\s*[（(]?\s*2002", "label": "《危险化学品名录（2002版）》", "reason": "已废止，现行版本为《危险化学品目录（2015版）》及2022/2026调整公告", "reg_ids": ["CATALOG_2015_AND_ADJ"]},
    {"pattern": r"危险化学品安全管理条例", "label": "《危险化学品安全管理条例》", "reason": "上位法已于 2026-05-01 升级为《中华人民共和国危险化学品安全法》，且原《条例》已于 2026-10-29 由国务院令第851号正式废止", "reg_ids": ["LAW_CHEM_SAFETY_2026", "REG_OLD_591_REPEALED"]},
]

_CN_NUM_MAP = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8,
    "九": 9, "十": 10, "十一": 11, "十二": 12, "十三": 13, "十四": 14, "十五": 15, "十六": 16,
}
SECTION_HEADER_PATTERNS = [
    re.compile(r"^\s*(?:第\s*(1[0-6]|[1-9])\s*(?:部分|节|章)|(?:章节|SECTION)\s*[:：]?\s*(1[0-6]|[1-9])(?:\s*[.、:：]|\s*))\s*(.*)$", re.I),
    re.compile(r"^\s*第?\s*(十六|十五|十四|十三|十二|十一|十|九|八|七|六|五|四|三|二|一)\s*(?:部分|节|章|[、.:：]|\s*)\s*([^\d].*)$"),
    re.compile(r"^\s*(1[0-6]|[1-9])\s*(?:[.、:：])\s*([^\d].*)$"),
    re.compile(r"^\s*(1[0-6]|[1-9])\s+([\u4e00-\u9fffA-Za-z].*)$"),
]
BARE_NUM_HEADER_RE = re.compile(
    r"^\s*(?:第\s*(1[0-6]|[1-9])\s*(?:部分|节|章)|第\s*(十六|十五|十四|十三|十二|十一|十|九|八|七|六|五|四|三|二|一)\s*(?:部分|节|章)|(1[0-6]|[1-9])\s*[.、:：]?)\s*$"
)
UNNUMBERED_CHAPTER_RE = re.compile(r"^\s*(?:章节|部分|SECTION)\s*[:：]\s*(.+)$", re.I)

RAW_CAS_RE = re.compile(r"(?<![\d-])(0*\d{2,7})-(\d{2})-(\d)(?![\d-])")
H_CODE_RE = re.compile(r"(?<![A-Za-z0-9])H[234]\d{2}(?![0-9])", re.I)
UN_NUM_RE = re.compile(r"(?<![A-Za-z0-9])UN\s*[-#:]?\s*(\d{4})(?![0-9])", re.I)
FAKE_PHONE_PATTERNS = ("12345678", "00000000", "11111111", "88888888", "99999999", "66666666")
# 先匹配完整号段，避免把空格分隔的两个号码拼接，或把北美号码当作大陆手机号。
PHONE_DIGIT_RE = re.compile(
    r"(?<![\d+])(?:"
    r"1[ -]\(?[2-9]\d{2}\)?[ -]\d{3}[ -]\d{4}|"
    r"(?:\+|00)(?!86)\d(?:[ ()-]*\d){6,14}|"
    r"(?:\(?\+?86\)?[ -]*|0086[ -]*)?(?:"
    r"0?(?:10|2\d)(?:[ -]*\d){8}|0?[3-9]\d{2}(?:[ -]*\d){7,8}|"
    r"1[3-9]\d{9}|[48]00(?:[ -]*\d){7})|"
    r"\d(?:[ ()-]*\d){6,14})(?!\d)"
)

# 第2节常见中文危险性说明短语（即使原文未打印 H 码，也可检测模型是否漏提危害定性）
SEC2_HAZARD_PHRASES = (
    "极度易燃", "高度易燃", "易燃液体", "易燃气体", "易燃固体", "自燃液体", "遇水放出易燃气体",
    "皮肤腐蚀", "严重皮肤灼伤", "皮肤刺激", "严重眼损伤", "严重眼刺激", "眼刺激", "致敏",
    "急性毒性", "吞咽致命", "吞咽有毒", "吞咽有害", "吸入致命", "吸入有毒", "吸入有害",
    "皮肤接触致命", "皮肤接触有害", "可能致癌", "致癌性", "生殖毒性", "特异性靶器官", "特定靶器官",
    "剧毒", "强氧化", "氧化性液体", "氧化性固体", "金属腐蚀", "加压气体", "爆炸物", "水生环境",
)
SEC2_NON_HAZARD_RE = re.compile(r"(?:不属于危险化学品|非危险化学品|无相关\s*GHS\s*分类|无危险性分类|非危险物质|not\s+classified\s+as\s+hazardous)", re.I)

# 第9节字段边界正则（用于绑定“字段名 + 数值 + 单位”）
FLASH_LABEL_RE = re.compile(r"(?:(?:闭杯|开杯|闭口|开口|closed\s*cup|open\s*cup)\s*)?(?:闪点|闪火点|着火点|flash\s*point)", re.I)
BOILING_LABEL_RE = re.compile(r"(?:初沸点|沸点(?:\s*/\s*沸点范围)?|沸程|初馏点|boiling\s*point|initial\s*boiling)", re.I)
OTHER_SEC9_LABEL_RE = re.compile(
    r"(?:外观|性状|颜色|气味|\bpH\b|熔点|凝固点|蒸汽压|蒸气压|蒸汽密度|蒸气密度|密度|相对密度|比重|溶解度|水溶性|粘度|黏度|自燃温度|引燃温度|分解温度|爆炸极限|易燃性|分配系数|蒸发率|decomposition|density|viscosity|vapou?r\s*pressure)",
    re.I,
)
NA_VALUE_RE = re.compile(r"(?:无资料|无数据|不适用|无相关|不可燃|不燃|n/?a|not\s+applicable|not\s+available|none|^\s*[-—–－]+\s*$)", re.I)


def normalize_raw_text(raw_text: str) -> str:
    text = unicodedata.normalize("NFKC", raw_text or "").translate(str.maketrans("—–－‐‑−", "------"))
    return re.sub(r"\b(\d{2,7})\s*-\s*(\d{2})\s*-\s*(\d)\b", r"\1-\2-\3", text)


PAGE_MARKER_RE = re.compile(r"^\s*---\s*第\s*(\d+)\s*页\s*---\s*$")
INLINE_PAGE_MARKER_RE = re.compile(r"---\s*第\s*\d+\s*页\s*---")
PRINTED_PAGE_RE = re.compile(r"(?:Strana\s+\d+\s+z\s+\d+|Page\s+\d+\s*(?:/|of)\s*\d+|页\s*\d+\s*/\s*\d+)", re.I)


def split_raw_pages(raw_text: str) -> list[dict]:
    """保留提取器页码与每页原文。没有可靠标记时页码为空。"""
    pages = []
    page, lines = None, []
    for line in raw_text.splitlines():
        marker = PAGE_MARKER_RE.fullmatch(line)
        if marker:
            if lines and (page is not None or any(s.strip() for s in lines)):
                pages.append({"page": page, "text": "\n".join(lines)})
            page, lines = int(marker.group(1)), []
        else:
            lines.append(line)
    if lines:
        pages.append({"page": page, "text": "\n".join(lines)})
    return pages


def repeated_page_headers(pages: list[dict]) -> dict[int, str]:
    """仅识别重复三页以上、以印刷页码行结束的短 SDS 页眉。"""
    def key(line):
        return re.sub(r"\s+", "", PRINTED_PAGE_RE.sub("<PAGE>", normalize_raw_text(line))).casefold()

    prefixes = {}
    counts = Counter()
    for item in pages:
        if item["page"] is None:
            continue
        prefix = []
        for line in item["text"].splitlines():
            if line.strip():
                prefix.append(line)
            if len(prefix) > 8:
                break
            if PRINTED_PAGE_RE.search(line):
                if len(prefix) >= 3 and any(re.search(r"SDS|MSDS|安全技术说明书", s, re.I) for s in prefix):
                    prefixes[item["page"]] = prefix
                    counts.update(set(key(s) for s in prefix))
                break
    return {page: "\n".join(prefix) for page, prefix in prefixes.items()
            if all(counts[key(line)] >= 3 for line in prefix)}


def extract_phone_candidates(phone_raw: str) -> list[dict]:
    text = normalize_raw_text(phone_raw)
    text = re.sub(r"\(?\s*24\s*(?:hours?|hrs?|h|小时)(?:\s*/\s*(?:day|天))?\s*\)?", " ", text, flags=re.I)
    candidates = []
    for segment in re.split(r"[\r\n;；/|,，]+", text):
        overseas = bool(re.search(r"USA|Canada|Germany|Singapore|Japan|美国|境外|海外|香港|台湾", segment, re.I))
        for match in PHONE_DIGIT_RE.finditer(segment):
            raw = match.group().strip()
            digits = re.sub(r"\D", "", raw)
            compact = re.sub(r"[ ()-]", "", raw)
            local = re.sub(r"^(?:\+86|0086)", "", compact)
            has_86 = local != compact
            if not has_86 and digits.startswith("86") and len(digits) in (12, 13, 14):
                local, has_86 = digits[2:], True
            kind = "UNKNOWN"
            if any(pattern in digits for pattern in FAKE_PHONE_PATTERNS) and "053283889090" not in digits:
                kind = "PLACEHOLDER"
            elif re.match(r"(?:\+(?!86)|00(?!86)|1[ -]\(?[2-9]\d{2}[) -])", raw):
                kind = "OVERSEAS"
            elif digits.startswith(("886", "852", "853")) or re.fullmatch(r"1?(?:888|877|866|855|844|833)\d{7}|1800\d{7}", digits):
                kind = "OVERSEAS"
            elif re.fullmatch(r"1[3-9]\d{9}", local):
                kind = "CN_MOBILE"
            elif re.fullmatch(r"400\d{7}", local):
                kind = "CN_400"
            elif re.fullmatch(r"800[89]\d{6}", local) and (has_86 or not overseas):
                kind = "CN_800"
            elif re.fullmatch(r"0(?:10|2\d)\d{8}|0[3-9]\d{2}\d{7,8}", local):
                kind = "CN_LANDLINE"
            elif has_86 and re.fullmatch(r"(?:10|2\d)\d{8}|[3-9]\d{2}\d{7,8}", local):
                local, kind = "0" + local, "CN_LANDLINE"
            elif overseas or local.startswith("800"):
                kind = "OVERSEAS"
            candidates.append({"raw": raw, "digits": local if kind.startswith("CN_") else digits, "kind": kind})
    return candidates


def _normalize_cas_token(seg1: str, seg2: str, seg3: str) -> str | None:
    s1 = seg1.lstrip("0") or "0"
    if not (2 <= len(s1) <= 7):
        return None
    digits = f"{s1}{seg2}{seg3}"
    body, check = digits[:-1], int(digits[-1])
    total = sum(int(d) * idx for idx, d in enumerate(reversed(body), start=1))
    if (total % 10) != check:
        return None
    return f"{s1}-{seg2}-{seg3}"


def _matches_section_title(sec_num: int, title_tail: str) -> bool:
    low = (title_tail or "").strip().lower()
    if not low or len(low) > 95:
        return False
    if any(p in low for p in ("。", "；", ";")):
        return False
    compact_cn = re.sub(r"\s+", "", low)
    if len(compact_cn) > 75:
        return False
    return any((kw in low or kw in compact_cn) for kw in SECTION_KEYWORDS[sec_num])


def parse_sections_from_raw_text(raw_text: str) -> dict:
    """独立从 raw_text 识别 1~16 节标题位置、顺序、重复及各节实质正文。"""
    norm_text = normalize_raw_text(raw_text)
    if len(norm_text.strip()) < 80:
        return {
            "available": False,
            "char_count": len(norm_text.strip()),
            "detected_order": [],
            "sections_present": [],
            "missing_sections": list(range(1, 17)),
            "duplicate_sections": [],
            "out_of_order": False,
            "order_anomalies": [],
            "empty_sections": [],
            "section_bodies": {},
            "confidence": "NONE",
        }

    pages = split_raw_pages(raw_text)
    headers = repeated_page_headers(pages)
    lines = norm_text.splitlines()
    hits: list[tuple[int, int, str]] = []

    expanded_lines = []
    expanded_pages = []
    page = None
    for ln in lines:
        marker = PAGE_MARKER_RE.fullmatch(ln)
        if marker:
            page = int(marker.group(1))
        ln = re.sub(r"^\s*[*•·]+\s*(?=(?:第?\s*\d|SECTION))", "", ln, flags=re.I)
        # 页脚和下一页标题之间经常没有换行。只移除明确的页码前缀。
        ln = re.sub(r"^\s*Page\s*\d+\s*/\s*\d+?\s*(?=(?:1[0-6]|[1-9])\.\s*[\u4e00-\u9fff])", "", ln, flags=re.I)
        ln = re.sub(r"^\s*\d+\s*(?=第\s*(?:1[0-6]|[1-9])\s*(?:部分|节))", "", ln)
        # Dify 的 PDF 提取器可能直接拼接相邻页，形成“正文。第9部分 理化特性”。
        # 只恢复句末之后、行尾带有对应标准标题的明确章节边界，避免拆开“参见第9部分”等正文引用。
        joined = re.search(
            r"(?<=[。；;.!?！？])第\s*(1[0-6]|[1-9]|十六|十五|十四|十三|十二|十一|十|九|八|七|六|五|四|三|二|一)\s*(?:部分|节|章)\s*(.+)$",
            ln,
        )
        if joined:
            token = joined.group(1)
            number = int(token) if token.isdigit() else _CN_NUM_MAP[token]
            if _matches_section_title(number, joined.group(2)):
                ln = ln[:joined.start()] + "\n" + ln[joined.start():]
        for logical_line in ln.splitlines():
            parts = re.split(
                r"(?<=[^\d\.\-])(?=(?:1[0-6]|[1-9])\s*[.、]\s*(?:化学品|危险性|危害|成分|组成|急救|消防|泄漏|泄露|操作|接触控制|暴露控制|理化|稳定|毒理|生态|废弃|运输|法规|其他|其它))",
                logical_line,
            )
            expanded_lines.extend(parts)
            expanded_pages.extend([page] * len(parts))

    merged_lines = []
    merged_pages = []
    i_ln = 0
    while i_ln < len(expanded_lines):
        cur = expanded_lines[i_ln].strip()
        m_bare = BARE_NUM_HEADER_RE.match(cur) if cur else None
        if m_bare and i_ln + 1 < len(expanded_lines):
            nxt = expanded_lines[i_ln + 1].strip()
            tok = next((g for g in m_bare.groups() if g is not None), None)
            cand_num = _CN_NUM_MAP.get(tok) if tok in _CN_NUM_MAP else (int(tok) if tok and tok.isdigit() else None)
            if cand_num is not None and nxt and _matches_section_title(cand_num, nxt):
                merged_lines.append(f"{cur} {nxt}")
                merged_pages.append(expanded_pages[i_ln])
                i_ln += 2
                continue
        merged_lines.append(expanded_lines[i_ln])
        merged_pages.append(expanded_pages[i_ln])
        i_ln += 1
    expanded_lines = merged_lines
    expanded_pages = merged_pages

    for idx, ln in enumerate(expanded_lines):
        s = ln.strip()
        if not s or len(s) > 95:
            continue
        if re.match(r"^\d+\.\d+", s):
            continue
        if len(s) > 25 and s.endswith(("。", ".", "；", ";")):
            continue
        sec_num = None
        for pat in SECTION_HEADER_PATTERNS:
            m = pat.match(s)
            if not m:
                continue
            groups = [g for g in m.groups() if g is not None]
            if len(groups) < 2:
                continue
            num_tok, tail_tok = groups[0], groups[-1]
            if num_tok in _CN_NUM_MAP:
                cand_num = _CN_NUM_MAP[num_tok]
            elif num_tok.isdigit():
                cand_num = int(num_tok)
            else:
                continue
            if _matches_section_title(cand_num, tail_tok):
                sec_num = cand_num
                break
        if sec_num is None:
            m_un = UNNUMBERED_CHAPTER_RE.match(s)
            if m_un:
                tail_un = m_un.group(1).strip()
                matched_secs = [sn for sn in range(1, 17) if _matches_section_title(sn, tail_un)]
                if len(matched_secs) == 1:
                    sec_num = matched_secs[0]
        if sec_num is not None:
            hits.append((idx, sec_num, s))

    if len(hits) >= 24:
        first_16 = hits[:16]
        if first_16[-1][0] - first_16[0][0] <= 22 and len(hits) - 16 >= 10:
            hits = hits[16:]

    dedup_hits = []
    for h in hits:
        if dedup_hits and dedup_hits[-1][1] == h[1]:
            between = "".join(expanded_lines[dedup_hits[-1][0] + 1 : h[0]]).strip()
            if not between or (h[0] - dedup_hits[-1][0]) <= 2:
                continue
        dedup_hits.append(h)
    hits = dedup_hits

    detected_order = [h[1] for h in hits]
    seen_counts: dict[int, int] = {}
    for index, sn in enumerate(detected_order):
        if index == 0 or sn != detected_order[index - 1]:
            seen_counts[sn] = seen_counts.get(sn, 0) + 1
    duplicate_sections = sorted(sn for sn, cnt in seen_counts.items() if cnt > 1)

    first_pos: dict[int, int] = {}
    for pos, sn in enumerate(detected_order):
        if sn not in first_pos:
            first_pos[sn] = pos
    unique_in_order = [sn for sn, _ in sorted(first_pos.items(), key=lambda x: x[1])]
    order_anomalies = []
    for i in range(1, len(unique_in_order)):
        if unique_in_order[i] < unique_in_order[i - 1]:
            order_anomalies.append(f"第{unique_in_order[i - 1]}节出现在第{unique_in_order[i]}节之前")
    out_of_order = bool(order_anomalies)

    section_bodies: dict[int, str] = {}
    section_fragments: dict[int, list] = {}
    empty_sections: list[int] = []
    for i, (line_idx, sec_num, _) in enumerate(hits):
        end_idx = hits[i + 1][0] if i + 1 < len(hits) else len(expanded_lines)
        body_text = "\n".join(expanded_lines[line_idx + 1 : end_idx]).strip()
        section_bodies[sec_num] = "\n".join(part for part in (section_bodies.get(sec_num, ""), body_text) if part)
        # 保留每个连续章节片段的页来源。不同章节之间即使页码相同也不拼接。
        group = section_fragments.setdefault(sec_num, [])
        segment = group[-1]["segment"] if i and hits[i - 1][1] == sec_num and group else i
        for idx in range(line_idx + 1, end_idx):
            if PAGE_MARKER_RE.fullmatch(expanded_lines[idx]):
                continue
            current_page = expanded_pages[idx]
            if not group or group[-1]["page"] != current_page or group[-1]["segment"] != segment:
                group.append({"page": current_page, "segment": segment, "text": ""})
            group[-1]["text"] += expanded_lines[idx] + "\n"

    for sec_num, body in sorted(section_bodies.items()):
        if _is_shell_section(sec_num, body):
            empty_sections.append(sec_num)

    sections_present = sorted(section_bodies.keys())
    missing_sections = sorted(set(range(1, 17)) - set(sections_present))

    layout_ambiguous = len(empty_sections) >= 2
    confidence = "HIGH" if len(sections_present) == 16 and not layout_ambiguous else ("MEDIUM" if len(sections_present) >= 4 else "LOW")

    return {
        "available": True,
        "char_count": len(norm_text.strip()),
        "detected_order": detected_order,
        "sections_present": sections_present,
        "missing_sections": missing_sections,
        "duplicate_sections": duplicate_sections,
        "out_of_order": out_of_order,
        "order_anomalies": order_anomalies,
        "empty_sections": sorted(empty_sections),
        "section_bodies": section_bodies,
        "pages": pages,
        "page_headers": headers,
        "section_fragments": section_fragments,
        "confidence": confidence,
        "layout_ambiguous": layout_ambiguous,
    }


def _is_shell_section(sec_num: int, body: str) -> bool:
    if not body or not body.strip():
        return True
    norm_shells = {re.sub(r"[\s:：,，。；;()（）\-—°℃]", "", h).lower() for h in SHELL_SUBHEADINGS}
    meaningful_lines = []
    for ln in body.splitlines():
        s = ln.strip()
        if not s:
            continue
        s_no_num = re.sub(r"^\d{1,2}\.\d{1,2}\.?\s*", "", s).strip()
        if not s_no_num:
            continue
        if re.fullmatch(r"(?:页|page)\s*\d+\s*/\s*\d+", s_no_num, re.I):
            continue
        low = re.sub(r"[\s:：,，。；;()（）\-—°℃]", "", s_no_num).lower()
        if low in norm_shells:
            continue
        if re.fullmatch(r"[\u4e00-\u9fffA-Za-z/()（）\s]{1,18}[:：]", s_no_num):
            continue
        if sec_num == 2 and "产品标签如下所示" in s_no_num and len(s_no_num) < 40:
            continue
        if sec_num == 14 and all(
            tok in SHELL_SUBHEADINGS or tok in {"规则", "国际海运危险", "货物规则", "道路及铁路运", "输", "国际民航组织/", "国际航空运输", "协会"}
            for tok in re.split(r"\s+", s_no_num)
        ):
            continue
        meaningful_lines.append(s_no_num)

    if not meaningful_lines:
        return True
    if sec_num == 14 and all(any(k in ln for k in ("无其他信息", "不适用", "散装运输")) for ln in meaningful_lines):
        return True
    return False



def verify_quote_in_text(quote: str | None, target_text: str) -> bool | None:
    """在限定章节内匹配连续引文，受控忽略排版空白、页眉页码和标点变体。"""
    if not quote or not target_text:
        return None
    def compact(value: str) -> str:
        text = normalize_raw_text(value)
        # PDF 分页标记和跨页重复页眉属于版面噪声，不属于证据正文。
        lines = text.splitlines()
        cleaned = []
        index = 0
        while index < len(lines):
            line = lines[index]
            if PAGE_MARKER_RE.fullmatch(line):
                # 只有后面确实出现印刷页码时才吞掉整段重复页眉。模型引文
                # 可能只保留“分页标记 + 正文”，这种情况应保留正文。
                end = min(len(lines), index + 12)
                printed = next((j for j in range(index + 1, end) if PRINTED_PAGE_RE.search(lines[j])), None)
                if printed is not None:
                    index = printed + 1
                    continue
                index += 1
                continue
            cleaned.append(line)
            index += 1
        text = "\n".join(cleaned)
        text = INLINE_PAGE_MARKER_RE.sub("", text)
        text = re.sub(r"\s+", "", text).casefold()
        # 只统一常见排版标点，保留数字、单位、章节和文字内容。
        return text.translate(str.maketrans({"。": ".", "；": ";", "：": ":", "，": ","}))
    quote_text = compact(quote)
    return quote_text in compact(target_text) if len(quote_text) >= 3 else None


def scan_deprecated_standards(raw_text: str, cited_standards: list[str] | None, sec15_body: str | None = None) -> dict:
    norm_raw = normalize_raw_text(raw_text)
    unwrapped = re.sub(r"[\r\n]+", "", norm_raw)
    cited_joined = normalize_raw_text(" ".join(str(x) for x in (cited_standards or []) if x))

    active_hits = []
    historical_mentions = []

    for rule in DEPRECATED_STANDARDS_RULES:
        pat = re.compile(rule["pattern"], re.I)
        matches_raw = list(pat.finditer(norm_raw))
        matches_unwrapped = list(pat.finditer(unwrapped)) if not matches_raw else []
        in_cited = bool(pat.search(cited_joined))
        if not matches_raw and not matches_unwrapped and not in_cited:
            continue

        all_historical = False
        if matches_raw or matches_unwrapped:
            src = norm_raw if matches_raw else unwrapped
            ms = matches_raw if matches_raw else matches_unwrapped
            hist_flags = [
                bool(HISTORICAL_CONTEXT_RE.search(src[max(0, m.start() - 35) : min(len(src), m.end() + 35)]))
                for m in ms
            ]
            if hist_flags and all(hist_flags):
                all_historical = True

        if all_historical:
            historical_mentions.append({
                "label": rule["label"],
                "note": f"文本中提及 {rule['label']}，但上下文属于历史替代/废止说明，未判定为引用旧标准违规",
            })
        else:
            active_hits.append({"label": rule["label"], "reason": rule["reason"], "reg_ids": rule["reg_ids"]})

    return {"active_hits": active_hits, "historical_mentions": historical_mentions}


# ==============================================================================
# 第9节字段绑定解析器（严格绑定：字段名 + 数值 + 单位 + 闭/开杯方法）
# ==============================================================================
def extract_sec9_bound_property(sec9_body: str, label_re: re.Pattern) -> dict:
    """
    在原文第9节中严格定位特定理化属性字段（如“闪点”或“沸点/初沸点”），
    仅解析绑定在该字段标签之后（同行或紧邻下一行值栏）的数值、单位和闭/开杯方法，
    绝不跨行误抓蒸气压(20℃)或密度(25℃)等其他理化栏目的数字。
    """
    if not sec9_body:
        return {"found": False, "state": "ABSENT"}

    lines = [ln.strip() for ln in normalize_raw_text(sec9_body).splitlines() if ln.strip()]
    first_na_result = None
    for idx, ln in enumerate(lines):
        m = label_re.search(ln)
        if not m:
            continue
        prefix = ln[:m.start()]
        if prefix.strip() and not re.fullmatch(r"\s*(?:[\d.]+|[a-zA-Z][).、])\s*", prefix) and not re.search(r"[ \t]{2,}$", prefix):
            continue
        label_prefix = ln[: m.end() + 12]
        tail = ln[m.end() :]
        other_label = BOILING_LABEL_RE if label_re is FLASH_LABEL_RE else FLASH_LABEL_RE
        boundaries = [hit.start() for pattern in (other_label, OTHER_SEC9_LABEL_RE) if (hit := pattern.search(tail))]
        other_m = min(boundaries) if boundaries else None
        if other_m is not None:
            tail = tail[:other_m]

        val_tail = re.sub(r"^\s*[（(]?\s*(?:°\s*[CF]|℃|K|闭杯|开杯|闭口|开口|闭杯测试|开杯测试|C\.C\.|O\.C\.)\s*[）)]?\s*[:：]?\s*", "", tail, flags=re.I).strip()
        val_tail = re.sub(r"^\s*[:：]\s*", "", val_tail).strip()

        combined_val = val_tail
        # 坐标排序有时将独立数值行放在字段标签前面。只接受完整温度行。
        temperature_line = r"[<>≥≤=~约大于小于\s]*[+-]?\d+(?:\.\d+)?\s*(?:°\s*[CF]|℃|℉|度)"
        if not combined_val and idx and re.fullmatch(temperature_line, lines[idx - 1], re.I):
            combined_val = lines[idx - 1]
        if (not combined_val or combined_val in (":", "：")) and idx + 1 < len(lines):
            nxt = lines[idx + 1]
            if not any(pattern.search(nxt) for pattern in (OTHER_SEC9_LABEL_RE, FLASH_LABEL_RE, BOILING_LABEL_RE)):
                combined_val = nxt

        span_full = f"{m.group()} {combined_val}"
        low_span = span_full.lower()
        if any(k in low_span for k in ("开杯", "开口", "open cup", "coc", "o.c.", "(oc)")):
            cup_method = "OPEN_CUP"
        elif any(k in low_span for k in ("闭杯", "闭口", "closed cup", "p-m", "abel", "tag", "c.c.", "(cc)")):
            cup_method = "CLOSED_CUP"
        else:
            cup_method = "UNKNOWN"

        if not combined_val or NA_VALUE_RE.search(combined_val):
            if first_na_result is None:
                first_na_result = {"found": True, "state": "NA" if NA_VALUE_RE.search(combined_val) else "UNPARSED", "raw": combined_val, "cup_method": cup_method}
            continue

        pressure_re = r"\d+(?:[ \t]+\d{3})*(?:\.\d+)?\s*(?:mm\s*hg|kpa|hpa|pa|atm|bar)\b"
        pressures = re.findall(pressure_re, combined_val, re.I)
        cleaned_val = re.sub(pressure_re, " ", combined_val, flags=re.I)
        # 将范围连字符（如 12-15℃）先转成 ~，避免 -15 被误解析为负十五！
        cleaned_val = re.sub(r"(\d)\s*[-—–－]\s*(\d)", r"\1 ~ \2", cleaned_val)

        unit = "UNKNOWN"
        has_f = bool(re.search(r"°\s*f(?![A-Za-z])|℉|华氏", cleaned_val, re.I))
        has_c = bool(re.search(r"°\s*c(?![A-Za-z])|℃|摄氏", cleaned_val, re.I))
        has_k = bool(re.search(r"(?<=\d)\s*k(?![A-Za-z])|开尔文", cleaned_val, re.I))
        if has_c and has_f:
            unit = "C_AND_F"
        elif has_c:
            unit = "C"
        elif has_f:
            unit = "F"
        elif has_k:
            unit = "K"
        else:
            if re.search(r"°\s*c|℃|摄氏", label_prefix, re.I):
                unit = "C"
            elif re.search(r"°\s*f|℉|华氏", label_prefix, re.I):
                unit = "F"
            elif re.search(r"\(\s*K\s*\)|（\s*K\s*）", label_prefix):
                unit = "K"

        nums = [float(x) for x in re.findall(r"(?<!\d)[+-]?\d+(?:\.\d+)?", cleaned_val)]
        if not nums:
            if first_na_result is None:
                first_na_result = {"found": True, "state": "UNPARSED", "raw": combined_val, "cup_method": cup_method}
            continue

        ineq_m = re.search(r"(>=|≥|<=|≤|>|＜|<|＞|大于|高于|超过|不低于|小于|低于|不超过)", combined_val)
        ineq_op = ineq_m.group(1) if ineq_m else None

        celsius_vals = []
        if unit == "C_AND_F":
            c_nums = [float(x) for x in re.findall(r"((?<!\d)[+-]?\d+(?:\.\d+)?)\s*(?:°\s*c|℃)", cleaned_val, re.I)]
            celsius_vals = c_nums or nums[:1]
        elif unit == "F":
            celsius_vals = [round((v - 32.0) * 5.0 / 9.0, 2) for v in nums]
        elif unit == "K":
            celsius_vals = [round(v - 273.15, 2) for v in nums]
        else:
            celsius_vals = nums

        return {
            "found": True,
            "state": "VALUE",
            "raw": combined_val,
            "raw_nums": nums,
            "unit": unit,
            "ineq_op": ineq_op,
            "celsius_vals": celsius_vals,
            "cup_method": cup_method,
            "pressure_raw": pressures,
        }

    return first_na_result or {"found": False, "state": "ABSENT"}


# ==============================================================================
# 第1节应急电话与身份字段独立扫描
# ==============================================================================
def extract_sec1_phone_evidence(sec1_body: str) -> dict:
    """独立从原文第1节识别“应急电话行”号码与第1节全部号码。"""
    if not sec1_body:
        return {"has_sec1": False, "emergency_digits": [], "all_phone_digits": [], "emergency_lines": [], "has_product_hint": False, "has_supplier_hint": False}

    lines = [ln.strip() for ln in normalize_raw_text(sec1_body).splitlines() if ln.strip()]
    em_re = re.compile(r"(?:应急|紧急|突发|事故|24\s*h|24小时|咨询电话|咨询热线|emergency|chemtrec|carechem)", re.I)
    em_digits: list[str] = []
    em_lines: list[str] = []
    all_digits: list[str] = []

    for idx, ln in enumerate(lines):
        # 扫描全部号码
        for candidate in extract_phone_candidates(ln):
            d = candidate["digits"]
            if len(d) >= 7 and d not in all_digits:
                all_digits.append(d)

        if em_re.search(ln):
            window = ln
            # 若该行没有 7 位以上号码，向后看 1 行（表格折行常见）
            if not extract_phone_candidates(ln) and idx + 1 < len(lines):
                window = ln + " " + lines[idx + 1]
            found_in_win = []
            for candidate in extract_phone_candidates(window):
                d = candidate["digits"]
                if len(d) >= 7:
                    found_in_win.append(d)
                    if d not in em_digits:
                        em_digits.append(d)
            if found_in_win:
                em_lines.append(window[:120])

    has_product_hint = bool(re.search(r"(?:产品名称|化学品中文|化学品名称|商品名|product\s*name)\s*[:：]?\s*\S+", sec1_body, re.I))
    has_supplier_hint = bool(re.search(r"(?:供应商|制造商|生产商|企业名称|公司名称|supplier|manufacturer)\s*[:：]?\s*\S+", sec1_body, re.I))

    return {
        "has_sec1": True,
        "emergency_digits": em_digits,
        "all_phone_digits": all_digits,
        "emergency_lines": em_lines,
        "has_product_hint": has_product_hint,
        "has_supplier_hint": has_supplier_hint,
    }


def _phone_digits_match(d1: str, d2: str) -> bool:
    """只允许大陆国家码及长途前缀差异，不按相同尾号认定为同一电话。"""
    if not d1 or not d2:
        return False
    def canonical(digits):
        if digits.startswith("0086"):
            digits = digits[4:]
        elif digits.startswith("86") and len(digits) in (12, 13, 14):
            digits = digits[2:]
        return digits.lstrip("0")
    return canonical(d1) == canonical(d2)


def _component_line_anchors(line: str, components: list) -> list[tuple[int, int]]:
    """Return each extracted component's first name/CAS position on one source line."""
    anchors = []
    for comp_idx, comp in enumerate(components):
        if not isinstance(comp, dict):
            continue

        positions = []
        name = normalize_raw_text(str(comp.get("name") or "")).strip()
        if len(name) >= 2:
            name_pos = line.find(name)
            if name_pos < 0:
                prefix = re.split(r"[\[(]", name)[0].strip()
                name_pos = line.find(prefix) if len(prefix) >= 4 else -1
            if name_pos >= 0:
                positions.append(name_pos)

        cas_match = RAW_CAS_RE.search(str(comp.get("cas_no") or ""))
        if cas_match:
            norm_cas = _normalize_cas_token(*cas_match.groups())
            if norm_cas:
                raw_cas_match = re.search(rf"(?<!\d)0*{re.escape(norm_cas)}(?!\d)", line)
                if raw_cas_match:
                    positions.append(raw_cas_match.start())

        if positions:
            anchors.append((min(positions), comp_idx))
    return sorted(anchors)


def extract_component_concentrations(lines: list[str], components: list, component_index: int) -> list[dict]:
    """按组分边界读取完整表格记录，排除名称阈值、分类代码与具体浓度限值。"""
    anchors = [(row, column, index) for row, line in enumerate(lines) for column, index in _component_line_anchors(line, components)]
    blocks = []
    for offset, (row, column, index) in enumerate(anchors):
        if index != component_index:
            continue
        following = next(((r, c) for r, c, other in anchors[offset + 1:] if other != index), (len(lines), 0))
        end_row, end_column = following
        start_column = column if any(r == row and c < column and other != index for r, c, other in anchors[:offset]) else 0
        if end_row == row:
            blocks.append(lines[row][start_column:end_column])
        else:
            blocks.extend([lines[row][start_column:]] + lines[row + 1:end_row] + ([lines[end_row][:end_column]] if end_row < len(lines) else []))
    name = normalize_raw_text(str(components[component_index].get("name") or ""))
    number = r"[+-]?\d+(?:\.\d+)?"
    bound = rf"(?:[<>]=?|[≥≤])?\s*{number}"
    expression = rf"{bound}(?:\s*%?\s*(?:-|~|至|到)\s*{bound})?\s*%"
    bare_range = rf"{bound}\s*(?:-|~|至|到)\s*{bound}"
    percent_header = any(re.search(r"(?:浓度|含量|组分名称|成分名称).*%|%.*(?:w/w|质量)", line, re.I) for line in lines)
    evidence = []
    for block in blocks:
        if re.match(r"\s*(?:注\s*[:：]|备注\s*[:：]|缩写字)", block):
            break
        line = block.replace(name, " ") if name else block
        if re.search(r"具体浓度限制|浓度限值|C\s*[<>≥≤]|[<>≥≤]\s*C\b", line, re.I):
            continue
        line = re.sub(r"\b(?:EC|Index)\s*:\s*[\d-]+", " ", line, flags=re.I)
        line = RAW_CAS_RE.sub(" ", line)
        line = re.sub(r"\b\d{3}-\d{3}-\d\b|(?<!\w)[HP]\d{3}\b", " ", line)
        line = re.sub(r"(?:类别|Cat\.?|Liq\.?|Tox\.?|Irrit\.?|Corr\.?|Sens\.?|Chronic|Acute|Repr\.?|SE|RE)\s*\d+[A-Z]?", " ", line, flags=re.I)
        tokens = re.findall(expression, line)
        if not tokens and (percent_header or (len(components) == 1 and re.search(r"[<>≥≤]\s*\d", line))):
            tokens = re.findall(bare_range, line) or re.findall(rf"[<>]=?\s*{number}|[≥≤]\s*{number}", line)
        if not tokens:
            match = re.fullmatch(rf"\s*(?:(?:含量|浓度|浓度范围)\s*[:：]?)?\s*({number})(?:\s+[^\d%<>≥≤]*)?\s*", line)
            tokens = [match.group(1)] if match and percent_header else []
        # 同一行的“>=48% - <=52%”是一个区间。
        if len(tokens) == 2 and re.match(r"\s*(?:>=?|≥)", tokens[0]) and re.match(r"\s*(?:<=?|≤)", tokens[1]):
            tokens = [tokens[0].rstrip("% ") + "~" + tokens[1]]
        for token in tokens:
            interval = parse_concentration_interval(token if "%" in token else token + "%", None, None)
            if interval.get("lo") is not None and not any(item["raw"] == token.strip() for item in evidence):
                evidence.append({"raw": token.strip(), "lo": interval["lo"], "hi": interval["hi"]})
    return evidence


# ==============================================================================
# 主入口：双向原文交叉核验（raw_text ⇄ sds_json）
# ==============================================================================
def cross_verify_extraction(data: dict, raw_text: str, section_info: dict) -> dict:
    """
    执行严格的双向原文交叉核验，返回：
    - executed: 是否实际完成了双向核验（raw_text 可用）
    - extraction_anomalies: 模型漏提/错提/跨节抄录/幻觉列表（明确归因为模型抽取问题，绝不直接判供应商违规！）
    - unverified_items: 因原文章节解析置信度不足等无法自动确认的事项
    - field_anomalies: 按字段标记的布尔字典，供 rules.py 决定是否屏蔽被污染的抽取字段
    - raw_evidence: 独立从原文提取的关键锚点，便于审计留痕
    """
    field_anomalies = {
        "product_name": False,
        "supplier_name": False,
        "emergency_phone": False,
        "ghs": False,
        "components": False,
        "ungrounded_cas_indices": [],
        "ungrounded_conc_indices": [],
        "flash_point": False,
        "boiling_point": False,
        "transport": False,
        "revision_date": False,
    }

    norm_raw = normalize_raw_text(raw_text)
    if not section_info.get("available"):
        return {
            "executed": False,
            "verified": False,
            "extraction_anomalies": [],
            "discrepancies": [],  # 兼容旧键名
            "unverified_items": ["未提供足够长度的 SDS 原始文本（raw_text），无法执行双向原文交叉核验"],
            "field_anomalies": field_anomalies,
            "raw_evidence": {},
        }

    bodies = section_info.get("section_bodies", {})
    anomalies: list[str] = []
    unverified_items: list[str] = []
    raw_evidence: dict = {}
    if section_info.get("layout_ambiguous"):
        bodies = {}
        unverified_items.append("章节标题与正文的读取顺序不可靠，已暂停依赖章节归属的裁决，须核对 PDF 版面")
    if "本页文字层不完整" in norm_raw:
        unverified_items.append("PDF 存在文字层不完整的页面，OCR保持暂停，须人工复核这些页面")
    for section, fields in {1: ("emergency_phone",), 2: ("ghs",), 9: ("flash_point", "boiling_point"), 14: ("transport",)}.items():
        if not bodies.get(section):
            field_anomalies.update(dict.fromkeys(fields, True))
    if not bodies.get(3):
        field_anomalies["ungrounded_cas_indices"] = list(range(len(data.get("components") or [])))
        field_anomalies["ungrounded_conc_indices"] = list(range(len(data.get("components") or [])))

    # ------------------------------------------------------------------
    # 1. 第1节双向核验：产品名、供应商、应急电话
    # ------------------------------------------------------------------
    sec1_body = bodies.get(1, "")
    sec1_ev = extract_sec1_phone_evidence(sec1_body)
    raw_evidence["sec1"] = sec1_ev

    prod_val = (data.get("product_name_cn") or "").strip()
    sup_val = (data.get("supplier_name") or "").strip()
    if not prod_val and sec1_ev["has_product_hint"]:
        field_anomalies["product_name"] = True
        anomalies.append("【模型漏提-产品名称】原文第1节包含产品名称信息，但大模型未提取（属抽取遗漏，非原文缺失）")
    if not sup_val and sec1_ev["has_supplier_hint"]:
        field_anomalies["supplier_name"] = True
        anomalies.append("【模型漏提-供应商】原文第1节包含供应商/制造商信息，但大模型未提取（属抽取遗漏，非原文缺失）")

    phone_raw = (data.get("emergency_phone_raw") or "").strip()
    llm_phone_digits = [candidate["digits"] for candidate in extract_phone_candidates(phone_raw)]
    if not llm_phone_digits:
        # 反向检查（raw -> LLM）：若原文第1节应急电话栏实际有号码，属模型漏提而非供应商缺失！
        if sec1_ev["emergency_digits"]:
            field_anomalies["emergency_phone"] = True
            anomalies.append(
                f"【模型漏提-应急电话】原文第1节应急电话栏存在号码（{', '.join(sec1_ev['emergency_digits'][:3])}），但大模型未抽取，属抽取失败而非供应商未填写"
            )
    else:
        # 正向检查（LLM -> raw）：抽取的每个号码必须在原文第1节（或全文）中真实存在
        raw_pool = sec1_ev["all_phone_digits"] if sec1_ev["has_sec1"] else [candidate["digits"] for candidate in extract_phone_candidates(norm_raw)]
        unmatched_llm_phones = [d for d in llm_phone_digits if not any(_phone_digits_match(d, rd) for rd in raw_pool)]
        if unmatched_llm_phones:
            field_anomalies["emergency_phone"] = True
            anomalies.append(
                f"【模型错提/幻觉-应急电话】大模型抽取的应急电话数字（{', '.join(unmatched_llm_phones)}）在原文第1节中不存在，疑似幻觉或数字错读"
            )
        elif sec1_ev["emergency_digits"]:
            # 若原文第1节明确标有应急电话，检查模型是否错抓了其他电话（如传真/办公座机）而丢掉了真正的应急电话
            any_em_matched = any(
                _phone_digits_match(ld, ed) for ld in llm_phone_digits for ed in sec1_ev["emergency_digits"]
            )
            if not any_em_matched:
                field_anomalies["emergency_phone"] = True
                anomalies.append(
                    f"【模型错提-应急电话】原文第1节应急电话栏为（{', '.join(sec1_ev['emergency_digits'][:2])}），但大模型抽取的是其他号码（{phone_raw}），疑似错抓普通电话或传真"
                )

    # ------------------------------------------------------------------
    # 2. 第2节双向核验：H 码漏提/跨节串台、危险声明漏提、非空被抽空、raw_quote 核实
    # ------------------------------------------------------------------
    ghs = data.get("ghs_classification") if isinstance(data.get("ghs_classification"), dict) else {}
    sec2_body = bodies.get(2, "")
    sec2_is_empty = 2 in (section_info.get("empty_sections") or [])
    llm_h_codes = set()
    for h in ghs.get("h_codes") or []:
        if isinstance(h, str):
            for tok in H_CODE_RE.findall(h.upper()):
                llm_h_codes.add(tok.upper())

    if sec2_body and not sec2_is_empty:
        raw_sec2_h = {tok.upper() for tok in H_CODE_RE.findall(sec2_body.upper())}
        raw_evidence["sec2_h_codes"] = sorted(raw_sec2_h)

        # 2A. 正向：模型抽出的 H 码不在第2节原文（防第3/16节串台）
        extra_h = sorted(llm_h_codes - raw_sec2_h)
        if extra_h:
            field_anomalies["ghs"] = True
            sec3_16 = (bodies.get(3, "") + "\n" + bodies.get(16, "")).upper()
            leaked = [h for h in extra_h if h in sec3_16]
            if leaked:
                anomalies.append(f"【跨节串台-第2节H码】大模型抽取的 H 码 {leaked} 未出现在第2节原文中，反而出现在第3/16节，疑似跨节抄录")
            else:
                anomalies.append(f"【模型错提-第2节H码】大模型抽取的 H 码 {extra_h} 在第2节原文中不存在")

        # 2B. 反向：原文第2节存在的 H 码被模型漏提！
        missed_h = sorted(raw_sec2_h - llm_h_codes)
        if missed_h:
            field_anomalies["ghs"] = True
            anomalies.append(f"【模型漏提-危险说明H码】原文第2节明确包含 H 码 {missed_h}，但大模型未提取")

        # 2C. 反向：原文第2节有实质危险性描述，却被模型抽成“非危”或完全抽空！
        has_raw_hazard_phrase = any(p in sec2_body for p in SEC2_HAZARD_PHRASES) and not SEC2_NON_HAZARD_RE.search(sec2_body)
        has_raw_signal = bool(re.search(r"(?<![无不未])(?:警示词|信号词|signal[ \t]+word)[ \t]*[:：]?[ \t]*(?:危险(?!性)|警告|danger\b|warning\b)", sec2_body, re.I))
        llm_is_haz = ghs.get("is_hazardous_claimed")
        llm_quote = (ghs.get("raw_quote") or "").strip() or " ".join(ghs.get("raw_quotes") or [])
        llm_ghs_empty = (llm_is_haz is None) and (not llm_h_codes) and (not llm_quote)

        if llm_ghs_empty:
            field_anomalies["ghs"] = True
            anomalies.append("【模型漏提-第2节GHS】原文第2节并非空壳且存在实质内容，但大模型未提取任何 GHS 分类信息（属抽取遗漏，非供应商第2节缺失）")
        elif (raw_sec2_h or has_raw_hazard_phrase or has_raw_signal) and llm_is_haz is not True:
            field_anomalies["ghs"] = True
            anomalies.append("【模型漏提/误判-第2节危险性】原文第2节明确包含危险性分类或警示词，但大模型将其抽为非危或留空")

    # 2D. raw_quote 真实性核验
    for quote in ghs.get("raw_quotes") or []:
        if sec2_body and verify_quote_in_text(quote, sec2_body) is not True:
            field_anomalies["ghs"] = True
            anomalies.append("【第2节引文未核实】一个原文片段未在第2节逐字匹配，须核查抽取结果与章节定位")
    if not sec2_body and ghs.get("raw_quotes"):
        unverified_items.append("第2节未能可靠定位，已暂停引文归属核验，须人工确认")
    legacy_quote = ghs.get("raw_quote")
    if legacy_quote and verify_quote_in_text(legacy_quote, sec2_body) is not True:
        unverified_items.append("【旧格式引文待核验】第2节摘录无法整段匹配，可能含片段拼接，未据此认定模型幻觉或供应商违规")

    # ------------------------------------------------------------------
    # 3. 第3节双向核验：CAS 漏提（如漏提甲醇）、幻觉 CAS、组分浓度核对、空列表漏提
    # ------------------------------------------------------------------
    components = data.get("components") if isinstance(data.get("components"), list) else []
    sec3_body = bodies.get(3, "")
    sec3_is_empty = 3 in (section_info.get("empty_sections") or [])
    raw_sec3_cas: set[str] = set()
    alternative_cas: set[str] = set()
    alternative_block = False
    for line in sec3_body.splitlines():
        if re.search(r"(?:以下.*CAS.*(?:一个或多个|一种或多种)|alternative\s+CAS)", line, re.I):
            alternative_block = True
        elif alternative_block and not RAW_CAS_RE.search(line):
            alternative_block = False
        if alternative_block:
            alternative_cas.update(nc for match in RAW_CAS_RE.finditer(line) if (nc := _normalize_cas_token(*match.groups())))
    if alternative_cas:
        unverified_items.append("第3节列有基础油备选CAS身份，须人工确认实际采用的身份，未作为独立漏提组分计数")
    raw_evidence["sec3_alternative_cas"] = sorted(alternative_cas)
    if sec3_body and not sec3_is_empty:
        for m in RAW_CAS_RE.finditer(sec3_body):
            nc = _normalize_cas_token(*m.groups())
            if nc:
                raw_sec3_cas.add(nc)
    raw_evidence["sec3_cas"] = sorted(raw_sec3_cas)

    llm_cas_set: set[str] = set()
    sec3_lines = [ln.strip() for ln in sec3_body.splitlines() if ln.strip()] if sec3_body else []

    for comp_idx, comp in enumerate(components):
        if not isinstance(comp, dict):
            continue
        c_name = str(comp.get("name") or "").strip()
        cas_raw = str(comp.get("cas_no") or "").strip()
        m_c = RAW_CAS_RE.search(cas_raw)
        norm_c = _normalize_cas_token(*m_c.groups()) if m_c else None
        if norm_c:
            llm_cas_set.add(norm_c)
            cas_pat = re.compile(rf"(?<!\d)0*{re.escape(norm_c)}(?!\d)")
            if not cas_pat.search(norm_raw):
                field_anomalies["components"] = True
                field_anomalies["ungrounded_cas_indices"].append(comp_idx)
                anomalies.append(f"【模型幻觉-CAS】大模型抽取的 CAS 号「{norm_c}」（{c_name}）在原文中不存在（属模型错读，非供应商违规）")
            elif sec3_body and not cas_pat.search(sec3_body):
                field_anomalies["components"] = True
                field_anomalies["ungrounded_cas_indices"].append(comp_idx)
                anomalies.append(f"【跨节串台-CAS】CAS 号「{norm_c}」未出现在第3节原文中（出现在其他章节）")
        elif m_c:
            # 即使校验位失败（如 64-17-9），也要核对它究竟是原文印错了（供应商问题）还是模型抄错了（模型问题）！
            raw_cas_str = f"{m_c.group(1).lstrip('0') or '0'}-{m_c.group(2)}-{m_c.group(3)}"
            cas_pat_any = re.compile(rf"(?<!\d)0*{re.escape(raw_cas_str)}(?!\d)")
            if not cas_pat_any.search(norm_raw):
                field_anomalies["components"] = True
                field_anomalies["ungrounded_cas_indices"].append(comp_idx)
                anomalies.append(f"【模型错读-CAS】大模型抽取的非法 CAS「{cas_raw}」（{c_name}）在原文中并不存在，属模型抄错数字而非供应商印错")

        c_min, c_max = comp.get("concentration_min"), comp.get("concentration_max")
        evidence = extract_component_concentrations(sec3_lines, components, comp_idx)
        raw_evidence.setdefault("component_concentrations", {})[comp_idx] = evidence
        numeric_bounds = [value for value in (c_min, c_max) if isinstance(value, (int, float)) and not isinstance(value, bool)]
        if numeric_bounds and not evidence:
            field_anomalies["ungrounded_conc_indices"].append(comp_idx)
            unverified_items.append(f"【浓度证据待核验】无法从第3节可靠绑定组分「{c_name or norm_c}」的浓度，暂停按该浓度作硬裁决")
        elif numeric_bounds:
            matching = any(all(abs(value - candidate[bound]) <= 0.15 for value, bound in ((c_min, "lo"), (c_max, "hi")) if isinstance(value, (int, float)) and not isinstance(value, bool)) for candidate in evidence)
            if not matching:
                field_anomalies["components"] = True
                field_anomalies["ungrounded_conc_indices"].append(comp_idx)
                anomalies.append(f"【模型错提-组分浓度】组分「{c_name or norm_c}」抽取区间 {c_min}–{c_max}% 与原文绑定浓度 {[item['raw'] for item in evidence]} 不符")
        elif evidence and not comp.get("concentration_raw"):
            field_anomalies["components"] = True
            field_anomalies["ungrounded_conc_indices"].append(comp_idx)
            anomalies.append(f"【模型漏提-组分浓度】第3节组分「{c_name or norm_c}」有浓度证据，但模型未提取")

    # 反向：原文第3节存在合法 CAS 号但大模型漏提（例如漏提甲醇 67-56-1！）
    missed_cas = sorted(raw_sec3_cas - llm_cas_set - alternative_cas)
    if missed_cas:
        field_anomalies["components"] = True
        anomalies.append(
            f"【模型漏提-第3节组分】原文第3节存在合法 CAS 号 {missed_cas}，但大模型未将其提取进 components 列表（属抽取漏提）"
        )
    elif not components and sec3_body and not sec3_is_empty:
        # 即使第3节无 CAS，只要含百分比或明显成分表内容却被模型抽成空数组，也属漏提！
        if re.search(r"\d+(?:\.\d+)?\s*%", sec3_body) and not re.search(r"(?:无资料|不适用|无危险组分)", sec3_body):
            field_anomalies["components"] = True
            anomalies.append("【模型漏提-第3节成分列表】原文第3节包含成分浓度信息，但大模型返回空 components 列表（属抽取遗漏）")

    # ------------------------------------------------------------------
    # 4. 第9节双向核验（严格字段名 + 数值 + 单位 + 闭/开杯方法绑定！）
    # ------------------------------------------------------------------
    phys = data.get("physical_properties") if isinstance(data.get("physical_properties"), dict) else {}
    sec9_body = bodies.get(9, "")
    if sec9_body:
        raw_fp = extract_sec9_bound_property(sec9_body, FLASH_LABEL_RE)
        raw_bp = extract_sec9_bound_property(sec9_body, BOILING_LABEL_RE)
        raw_evidence["sec9_flash_point"] = raw_fp
        raw_evidence["sec9_boiling_point"] = raw_bp
        for field, evidence in (("flash_point", raw_fp), ("boiling_point", raw_bp)):
            if evidence["state"] in {"ABSENT", "UNPARSED"} and phys.get(field + "_c") is not None:
                field_anomalies[field] = True
                unverified_items.append(f"【理化证据待核验】未能可靠绑定{field}原文，暂停据此作硬裁决")

        llm_fp = phys.get("flash_point_c")
        llm_fp_method_str = normalize_raw_text((phys.get("flash_point_method") or "") + " " + (phys.get("flash_point_raw") or "")).lower()
        llm_cup = "OPEN_CUP" if any(k in llm_fp_method_str for k in ("开杯", "开口", "open cup", "coc")) else (
            "CLOSED_CUP" if any(k in llm_fp_method_str for k in ("闭杯", "闭口", "closed cup")) else "UNKNOWN"
        )

        if raw_fp["state"] == "VALUE":
            if llm_fp is None:
                field_anomalies["flash_point"] = True
                anomalies.append(
                    f"【模型漏提-闪点】原文第9节闪点栏明确写有数值（{raw_fp['raw']}），但大模型未提取 flash_point_c"
                )
            elif isinstance(llm_fp, (int, float)) and not isinstance(llm_fp, bool):
                # 严格比对换算后的摄氏度数值（容差 0.6℃ 覆盖华氏度四舍五入）
                if not any(abs(float(llm_fp) - cv) <= 0.6 for cv in raw_fp["celsius_vals"]):
                    field_anomalies["flash_point"] = True
                    unit_hint = f"（原文单位：{raw_fp['unit']}，换算摄氏度：{raw_fp['celsius_vals']}℃）" if raw_fp["unit"] in ("F", "K") else f"（原文闪点栏：{raw_fp['raw']}）"
                    anomalies.append(
                        f"【模型错提-闪点数值/单位】大模型抽取 flash_point_c={llm_fp}℃，与原文第9节闪点栏绑定数值不符{unit_hint}，疑似跨字段错抓（如误抓蒸气压/沸点温度）或未换算单位"
                    )
                if raw_fp["cup_method"] != "UNKNOWN" and llm_cup != "UNKNOWN" and raw_fp["cup_method"] != llm_cup:
                    field_anomalies["flash_point"] = True
                    anomalies.append(
                        f"【模型错提-闪点杯法】原文第9节闪点栏为 {raw_fp['cup_method']}，但大模型抽取为 {llm_cup}"
                    )
                if raw_fp.get("ineq_op") and not re.search(r"(>=|≥|<=|≤|>|<|大于|高于|超过|不低于|小于|低于|不超过)", str(phys.get("flash_point_raw") or "")):
                    field_anomalies["flash_point"] = True
                    anomalies.append(
                        f"【模型漏提-闪点不等号】原文第9节闪点为不等式表述（{raw_fp['raw']}），但大模型抽取时丢失了不等号（仅填 {phys.get('flash_point_raw') or llm_fp}），存在临界值误判风险"
                    )
        elif raw_fp["state"] == "NA" and isinstance(llm_fp, (int, float)) and not isinstance(llm_fp, bool):
            field_anomalies["flash_point"] = True
            anomalies.append(
                f"【模型错提-闪点】原文第9节闪点栏为「{raw_fp.get('raw') or '无资料/不适用'}」，但大模型抽取了数值 {llm_fp}℃（疑似误抓其他字段数字）"
            )

        llm_bp = phys.get("boiling_point_c")
        if raw_bp["state"] == "VALUE":
            if llm_bp is None:
                field_anomalies["boiling_point"] = True
                anomalies.append(f"【模型漏提-沸点】原文第9节沸点/初沸点栏写有数值（{raw_bp['raw']}），但大模型未提取 boiling_point_c")
            elif isinstance(llm_bp, (int, float)) and not isinstance(llm_bp, bool):
                if not any(abs(float(llm_bp) - cv) <= 0.6 for cv in raw_bp["celsius_vals"]):
                    field_anomalies["boiling_point"] = True
                    anomalies.append(
                        f"【模型错提-沸点数值/单位】大模型抽取 boiling_point_c={llm_bp}℃，与原文第9节沸点栏（{raw_bp['raw']}，换算：{raw_bp['celsius_vals']}℃）不符"
                    )
                if raw_bp.get("ineq_op") and not re.search(r"[<>≥≤]|大于|小于|高于|低于|不超过|不低于", str(phys.get("boiling_point_raw") or "")):
                    field_anomalies["boiling_point"] = True
                    anomalies.append("【模型漏提-沸点不等号】原文沸点为不等式，抽取未保留边界，暂停数值比较")
                if raw_bp.get("pressure_raw") and not all(verify_quote_in_text(pressure, phys.get("boiling_point_raw") or "") is True for pressure in raw_bp["pressure_raw"]):
                    field_anomalies["boiling_point"] = True
                    anomalies.append("【模型漏提-沸点压力】抽取未完整保留原文沸点测试压力，暂停常压比较")
        elif raw_bp["state"] == "NA" and isinstance(llm_bp, (int, float)) and not isinstance(llm_bp, bool):
            field_anomalies["boiling_point"] = True
            anomalies.append(f"【模型错提-沸点】原文第9节沸点栏为无资料/不适用，但大模型抽取了 {llm_bp}℃")

    # ------------------------------------------------------------------
    # 5. 第14节 UN 号双向核验
    # ------------------------------------------------------------------
    trans = data.get("transport_info") if isinstance(data.get("transport_info"), dict) else {}
    un_raw = str(trans.get("un_number") or "").strip().upper()
    m_un_llm = re.search(r"(\d{4})", un_raw)
    sec14_body = bodies.get(14, "")
    raw_sec14_uns = set(UN_NUM_RE.findall(sec14_body)) if sec14_body else set()
    raw_evidence["sec14_un_numbers"] = sorted(raw_sec14_uns)

    if m_un_llm:
        un_digits = m_un_llm.group(1)
        if un_digits not in norm_raw:
            field_anomalies["transport"] = True
            anomalies.append(f"【模型幻觉-UN编号】大模型抽取的 UN 编号「{un_raw}」在原文中不存在")
        elif sec14_body and un_digits not in sec14_body:
            field_anomalies["transport"] = True
            anomalies.append(f"【跨节串台-UN编号】UN 编号「{un_raw}」未出现在第14节原文中")
    elif raw_sec14_uns:
        field_anomalies["transport"] = True
        anomalies.append(f"【模型漏提-UN编号】原文第14节包含 UN 编号 {sorted(raw_sec14_uns)}，但大模型未提取")

    # ------------------------------------------------------------------
    # 6. 修订日期反向漏提核验 + 章节结构比对
    # ------------------------------------------------------------------
    rev_raw = (data.get("revision_date") or "").strip()
    if not rev_raw and re.search(r"(?:修订日期|审核日期|更新日期|revision\s*date)\s*[:：]?\s*(?:19|20)\d{2}[-/.年]\d{1,2}", norm_raw, re.I):
        field_anomalies["revision_date"] = True
        anomalies.append("【模型漏提-修订日期】原文存在明确修订/审核日期，但大模型未提取（属抽取遗漏）")

    if section_info.get("confidence") == "HIGH":
        llm_empty = {int(x) for x in (data.get("empty_sections") or []) if str(x).isdigit()} if isinstance(data.get("empty_sections"), list) else set()
        raw_empty = set(section_info.get("empty_sections") or [])
        if llm_empty != raw_empty and (llm_empty or raw_empty):
            unverified_items.append(
                f"空壳章节比对：独立原文解析为 {sorted(raw_empty)}，大模型抽取为 {sorted(llm_empty)}（系统以独立原文解析为准）"
            )
    else:
        unverified_items.append(
            f"独立原文解析仅识别到 {len(section_info.get('sections_present', []))} 个标准章节标题（置信度 {section_info.get('confidence')}），章节结构需人工复核"
        )

    return {
        "executed": True,
        "verified": True,
        "extraction_anomalies": anomalies,
        "discrepancies": anomalies,
        "unverified_items": unverified_items,
        "field_anomalies": field_anomalies,
        "raw_evidence": raw_evidence,
    }
