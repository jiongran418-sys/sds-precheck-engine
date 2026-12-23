"""
中国化学品 SDS 合规权威法规与国家标准结构化注册表（唯一维护入口）。
同时驱动：
1. /audit 规则引擎的确定性法规映射（regulation_refs）；
2. /finalize 与 /guard-report 的最终报告法规引用白名单校验（build_citation_allowlist）。

严格区分法律位阶（法律 / 行政法规 / 部门规章 / 行政规范性文件 / 强制性国家标准 /
推荐性国家标准 / 行政机关公开答复 / 企业内部审核策略），绝不将自编摘要冒充官方法规原文。
"""
import re
import unicodedata

VERIFIED_DATE = "2026-12-23"

REGULATIONS: dict[str, dict] = {
    "LAW_CHEM_SAFETY_2026": {
        "id": "LAW_CHEM_SAFETY_2026",
        "code": "《中华人民共和国危险化学品安全法》",
        "legal_level": "法律",
        "status": "现行有效",
        "effective_date": "2026-05-01",
        "repeal_date": None,
        "scope": "中国境内危险化学品生产、储存、使用、经营、运输及进口等全链条安全管理",
        "source_ref": "第十四届全国人大常委会第十九次会议 2025-12-27 通过；第31条（中文SDS与标签、新危害及时修订）、第51条（使用告知）、第57条（经营销售提供SDS）",
        "verified_date": VERIFIED_DATE,
        "summary": "现行最高位阶上位法。要求生产/进口企业提供符合国家标准的中文SDS和安全标签，发现新危险特性时立即公告并及时修订。",
        "allowed_std_codes": [],
        "allowed_book_titles": ["中华人民共和国危险化学品安全法", "危险化学品安全法"],
    },
    "REG_OLD_591_REPEALED": {
        "id": "REG_OLD_591_REPEALED",
        "code": "《危险化学品安全管理条例》（国务院令第591号/第645号修订）",
        "legal_level": "行政法规（已废止）",
        "status": "已废止",
        "effective_date": "2011-12-01",
        "repeal_date": "2026-10-29",
        "scope": "原危险化学品安全管理行政法规",
        "source_ref": "2026-05-01 起由《中华人民共和国危险化学品安全法》替代上位法地位；2026-10-29 国务院令第851号正式宣布废止",
        "verified_date": VERIFIED_DATE,
        "summary": "已正式废止。若 SDS 第15节仍将其作为现行依据引用（非历史说明语境），应提醒更新。",
        "allowed_std_codes": [],
        "allowed_book_titles": ["危险化学品安全管理条例", "国务院关于修改和废止部分行政法规的决定"],
    },
    "RULE_REGISTRATION_53": {
        "id": "RULE_REGISTRATION_53",
        "code": "《危险化学品登记管理办法》（原国家安全监管总局令第53号）",
        "legal_level": "部门规章",
        "status": "现行有效",
        "effective_date": "2012-08-01",
        "repeal_date": None,
        "scope": "中国境内危险化学品生产企业、进口企业登记与24小时应急咨询服务",
        "source_ref": "原国家安全监管总局令第53号第22条（专职24小时国内固定应急咨询电话）、第15条（变更15个工作日内登记）",
        "verified_date": VERIFIED_DATE,
        "summary": "规定危化品生产及进口企业应落实24小时国内化学事故应急咨询电话；号码格式通过不等于已验证值守能力与代理授权。",
        "allowed_std_codes": [],
        "allowed_book_titles": ["危险化学品登记管理办法"],
    },
    "CATALOG_2015_AND_ADJ": {
        "id": "CATALOG_2015_AND_ADJ",
        "code": "《危险化学品目录（2015版）》及2022年第8号、2026年第3号调整公告",
        "legal_level": "行政规范性文件（十部门联合公告）",
        "status": "现行有效",
        "effective_date": "2015-05-01（最新增补2026-04-16施行）",
        "repeal_date": None,
        "scope": "中国危险化学品列名管控范围（含条件限定规格、剧毒标注、第1674项柴油调整、第2828项及2026年新增5种化学品）",
        "source_ref": "2015年第5号公告 + 2022年第8号公告（2023-01-01施行）+ 2026年第3号公告（2026-04-16施行，mem.gov.cn/gk/zfxxgkpt/fdzdgknr/202604/t20260429_602103.shtml）",
        "verified_date": VERIFIED_DATE,
        "summary": "核对具体列名、方括号条件、单条目独立剧毒标注、柴油全量纳入以及2026年第3号公告新增5种化学品。",
        "allowed_std_codes": [],
        "allowed_book_titles": [
            "危险化学品目录（2015版）", "危险化学品目录(2015版)", "危险化学品目录",
            "危化品目录（2015版）", "危化品目录(2015版)", "危化品目录", "目录",
            "危险化学品分类信息表",
        ],
    },
    "GUIDE_CATALOG_2015_80": {
        "id": "GUIDE_CATALOG_2015_80",
        "code": "《危险化学品目录（2015版）实施指南（试行）》（安监总厅管三〔2015〕80号）",
        "legal_level": "行政规范性文件",
        "status": "现行有效",
        "effective_date": "2015-08-19",
        "repeal_date": None,
        "scope": "混合物70%原则（第5条及例外）、<70%及未确定特性鉴定分类与登记（第6条）、第2828项判定（第7条）",
        "source_ref": "安监总厅管三〔2015〕80号第5、6、7条；配套《化学品物理危险性鉴定与分类管理办法》（原国家安全监管总局令第60号）",
        "verified_date": VERIFIED_DATE,
        "summary": "70%原则须同时满足主要成分均在目录且之和≥70%，经鉴定不属危化品确定原则的除外；<70%或特性未确定的须按60号令鉴定分类。",
        "allowed_std_codes": [],
        "allowed_book_titles": [
            "危险化学品目录（2015版）实施指南（试行）", "危险化学品目录(2015版)实施指南(试行)",
            "危险化学品目录实施指南", "目录实施指南", "实施指南",
            "化学品物理危险性鉴定与分类管理办法",
        ],
    },
    "MEM_REPLY_2828_2022": {
        "id": "MEM_REPLY_2828_2022",
        "code": "应急管理部危化监管二司关于第2828项范围的公开答复（2022-04-07）",
        "legal_level": "行政机关公开答复",
        "status": "参考适用",
        "effective_date": "2022-04-07",
        "repeal_date": None,
        "scope": "闭杯闪点≤60℃混合物落入第2828项的适用范围解释",
        "source_ref": "https://www.mem.gov.cn/hd/gzly/lyhf/202204/t20220415_411802.shtml",
        "verified_date": VERIFIED_DATE,
        "summary": "混合物闭杯闪点≤60℃（35℃<闪点≤60℃且L.2持续燃烧性试验阴性者除外）即属第2828项，不限于字面含油漆/涂料名称的制品。",
        "allowed_std_codes": [],
        "allowed_book_titles": ["试验和标准手册"],
    },
    "GBT_16483_2008": {
        "id": "GBT_16483_2008",
        "code": "GB/T 16483-2008《化学品安全技术说明书 内容和项目顺序》",
        "legal_level": "推荐性国家标准",
        "status": "现行有效",
        "effective_date": "2009-02-01",
        "repeal_date": None,
        "scope": "SDS 16个标准部分的名称、顺序和必备内容（替代 GB 16483-2000）",
        "source_ref": "全国危险化学品管理标准化技术委员会；现行版未规定5年固定修订周期",
        "verified_date": VERIFIED_DATE,
        "summary": "规定 SDS 应按固定顺序包含16个部分并填写实质内容。",
        "allowed_std_codes": ["GB/T 16483-2008", "GB/T 16483"],
        "allowed_book_titles": ["化学品安全技术说明书 内容和项目顺序", "化学品安全技术说明书内容和项目顺序"],
    },
    "GBT_17519_2013": {
        "id": "GBT_17519_2013",
        "code": "GB/T 17519-2013《化学品安全技术说明书 编写指南》",
        "legal_level": "推荐性国家标准",
        "status": "现行有效",
        "effective_date": "2014-01-31",
        "repeal_date": None,
        "scope": "SDS 16个部分逐项编写细则（替代 GB/T 17519.2-2003）",
        "source_ref": "全国危险化学品管理标准化技术委员会",
        "verified_date": VERIFIED_DATE,
        "summary": "指导 SDS 逐项填写规范，确无数据时应标明“无资料/不适用”而非留空。",
        "allowed_std_codes": ["GB/T 17519-2013", "GB/T 17519"],
        "allowed_book_titles": ["化学品安全技术说明书 编写指南", "化学品安全技术说明书编写指南", "编写指南"],
    },
    "GB_30000_1_2024": {
        "id": "GB_30000_1_2024",
        "code": "GB 30000.1-2024《化学品分类和标签规范 第1部分：通则》",
        "legal_level": "强制性国家标准",
        "status": "现行有效",
        "effective_date": "2025-08-01",
        "repeal_date": None,
        "scope": "中国 GHS 化学品分类与标签通则（替代 GB 13690-2009 / 92）",
        "source_ref": "市场监管总局/国标委发布；另注 GB 30000.30-2025（退敏爆炸物）已于 2026-07-01 实施",
        "verified_date": VERIFIED_DATE,
        "summary": "现行强制性分类与标签通则，全面替代已于 2025-08-01 废止的 GB 13690-2009。",
        "allowed_std_codes": ["GB 30000.1-2024", "GB 30000.30-2025", "GB 30000"],
        "allowed_book_titles": ["化学品分类和标签规范 第1部分：通则", "化学品分类和标签规范", "化学品分类和标签规范 第1部分:通则"],
    },
    "GB_30000_7_2013": {
        "id": "GB_30000_7_2013",
        "code": "GB 30000.7-2013《化学品分类和标签规范 第7部分：易燃液体》",
        "legal_level": "强制性国家标准",
        "status": "现行有效",
        "effective_date": "2014-11-01",
        "repeal_date": None,
        "scope": "液体化学品的 GHS 易燃液体分类（仅适用于液体，按闭杯闪点及初沸点判定）",
        "source_ref": "GB 30000.7-2013；L.2 持续燃烧豁免严格限定 35℃ < 闪点 ≤ 60℃（不含 35℃）",
        "verified_date": VERIFIED_DATE,
        "summary": "仅适用于液体闭杯闪点与初沸点判定；开杯闪点不可直接套用；L.2豁免严格为 35℃ < 闪点 ≤ 60℃。",
        "allowed_std_codes": ["GB 30000.7-2013", "GB 30000.7", "GB 30000.3-2013", "GB 30000.3"],
        "allowed_book_titles": ["化学品分类和标签规范 第7部分：易燃液体", "化学品分类和标签规范 第7部分:易燃液体", "试验和标准手册"],
    },
    "GB_15258_2009": {
        "id": "GB_15258_2009",
        "code": "GB 15258-2009《化学品安全标签编写规定》",
        "legal_level": "强制性国家标准",
        "status": "现行有效（新版修订报批中）",
        "effective_date": "2010-05-01",
        "repeal_date": None,
        "scope": "化学品安全标签要素及与 SDS 第2节的一致性要求",
        "source_ref": "现行版本为 GB 15258-2009；新版报批稿于 2026-09 公示征求意见，尚未正式替代",
        "verified_date": VERIFIED_DATE,
        "summary": "规定安全标签要素，SDS 第2节应与安全标签一致。",
        "allowed_std_codes": ["GB 15258-2009", "GB 15258"],
        "allowed_book_titles": ["化学品安全标签编写规定"],
    },
    "GBZ_2_1_2019": {
        "id": "GBZ_2_1_2019",
        "code": "GBZ 2.1-2019《工作场所有害因素职业接触限值 第1部分：化学有害因素》及第1、2号修改单",
        "legal_level": "强制性国家职业卫生标准",
        "status": "现行有效",
        "effective_date": "2020-04-01（第1号2022-11-08；第2号2025-05-01）",
        "repeal_date": None,
        "scope": "SDS 第8节职业接触限值（替代 GBZ 2.1-2007、TJ 36-79）",
        "source_ref": "国家卫健委（国卫通〔2022〕14号、国卫通〔2024〕9号）",
        "verified_date": VERIFIED_DATE,
        "summary": "强制性国家职业卫生标准，已替代 GBZ 2.1-2007 与早期 TJ 36-79。",
        "allowed_std_codes": ["GBZ 2.1-2019", "GBZ 2.1"],
        "allowed_book_titles": ["工作场所有害因素职业接触限值 第1部分：化学有害因素", "工作场所有害因素职业接触限值 第1部分:化学有害因素"],
    },
    "GB_12268_6944_2025": {
        "id": "GB_12268_6944_2025",
        "code": "GB 12268-2025《危险货物品名表》与 GB 6944-2025《危险货物分类和品名编号》",
        "legal_level": "强制性国家标准",
        "status": "现行有效",
        "effective_date": "2025-10-01",
        "repeal_date": None,
        "scope": "SDS 第14节危险货物运输分类、UN编号、包装类别核对（替代 2012/2005 版）",
        "source_ref": "2025-03-28 发布，2025-10-01 实施；与 GHS、危化品目录分属三套独立体系",
        "verified_date": VERIFIED_DATE,
        "summary": "现行危险货物运输基础国标，已替代 GB 12268-2012/2005 与 GB 6944-2012。",
        "allowed_std_codes": ["GB 12268-2025", "GB 12268", "GB 6944-2025", "GB 6944"],
        "allowed_book_titles": ["危险货物品名表", "危险货物分类和品名编号"],
    },
    "INTERNAL_POLICY_DATA_QUALITY": {
        "id": "INTERNAL_POLICY_DATA_QUALITY",
        "code": "企业内部 SDS 进厂初审数据质量与风控策略",
        "legal_level": "企业内部审核策略（非普遍法定义务）",
        "status": "内部策略",
        "effective_date": "2026-12-23",
        "repeal_date": None,
        "scope": "超5年定期复审提醒、配方浓度合理性、物理数值合理性、资料不足禁止放行",
        "source_ref": "本系统内部风控策略，报告中须与法定强制要求严格区分",
        "verified_date": VERIFIED_DATE,
        "summary": "企业内部审核与数据质量规则，不可包装为普遍法律义务。",
        "allowed_std_codes": [],
        "allowed_book_titles": [],
    },
}


def normalize_std_code(code: str) -> str:
    """规范化标准号用于白名单精确比对（如 'GB/T  16483—2008' -> 'GB/T 16483-2008'）。"""
    s = unicodedata.normalize("NFKC", code or "").upper().strip()
    s = re.sub(r"[—–－‐‑]+", "-", s)
    s = re.sub(r"\s*/\s*", "/", s)
    s = re.sub(r"\s*-\s*", "-", s)
    s = re.sub(r"\s+", " ", s)
    # 统一前缀与数字之间单一空格，例如 GB16483-2008 -> GB 16483-2008
    s = re.sub(r"^(GB/T|GBZ|GB|HG/T|HG|JT/T|JT|TJ|AQ/T|AQ)\s*(\d)", r"\1 \2", s)
    return s


def normalize_book_title(title: str) -> str:
    s = unicodedata.normalize("NFKC", title or "").strip()
    s = re.sub(r"[《》\s]+", "", s)
    s = s.replace("（", "(").replace("）", ")").replace("：", ":")
    return s


def get_regulation_refs(reg_ids: list[str], compact: bool = True) -> list[dict]:
    """按去重保序返回命中的权威法规/策略结构化依据。compact=True 保持 /audit 载荷精简兼容旧流。"""
    seen = set()
    out = []
    for rid in reg_ids:
        if rid in REGULATIONS and rid not in seen:
            seen.add(rid)
            r = REGULATIONS[rid]
            if compact:
                out.append({
                    "id": r["id"],
                    "code": r["code"],
                    "legal_level": r["legal_level"],
                    "status": r["status"],
                    "effective_date": r["effective_date"],
                    "summary": r["summary"],
                })
            else:
                out.append(dict(r))
    return out


def build_citation_allowlist(audit_obj: dict | None) -> dict:
    """
    构建本案最终报告允许出现的标准号与法规书名白名单：
    1. 注册表中所有现行权威标准号与官方书名（精确到已核验版本号，绝不含虚构年份）；
    2. 允许 audit 明确返回的、且能映射到注册表条目的法规引用；
    3. 允许的通用报告自称（如《SDS 合规初审意见书》）。
    未登记的引用不会因为出现在审核文本或警告中而临时进入白名单。
    """
    allowed_codes: set[str] = set()
    allowed_titles: set[str] = set()

    for r in REGULATIONS.values():
        if r["status"] != "已废止":
            for c in r.get("allowed_std_codes") or []:
                allowed_codes.add(normalize_std_code(c))
            for t in r.get("allowed_book_titles") or []:
                allowed_titles.add(normalize_book_title(t))

    # 通用非法规书名（报告标题本身或联合国通用文献名）
    for benign in ("SDS合规初审意见书", "化学品安全技术说明书", "联合国试验和标准手册"):
        allowed_titles.add(normalize_book_title(benign))

    # 只按注册表 ID 扩展已知引用。禁止从 warnings 或其他自由文本中提取引用，
    # 否则模型或外部调用方可以把虚构书名、标准号自行加入白名单。
    if isinstance(audit_obj, dict):
        for ref in audit_obj.get("regulation_refs") or []:
            if isinstance(ref, dict) and ref.get("id") in REGULATIONS:
                reg = REGULATIONS[ref["id"]]
                for c in reg.get("allowed_std_codes") or []:
                    allowed_codes.add(normalize_std_code(c))
                for t in reg.get("allowed_book_titles") or []:
                    allowed_titles.add(normalize_book_title(t))

    return {
        "allowed_std_codes": allowed_codes,
        "allowed_book_titles": allowed_titles,
    }
