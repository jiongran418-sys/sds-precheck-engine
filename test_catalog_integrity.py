"""目录完整性回归。只用合成数据，不需要私有索引。"""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from catalog_matcher import load_and_verify_catalog
from decision import finalize_decision
from rules import run_audit


def small_index():
    return {
        "meta": {"schema_version": "2.0.0", "counts": {"total_entries": 1}},
        "entries": {"DEMO": {"entry_id": "DEMO", "name_raw": "示例"}},
        "by_cas": {},
        "by_name_exact": {"示例": ["DEMO"]},
        "by_name_base": {"示例": ["DEMO"]},
    }


class TestCatalogIntegrity(unittest.TestCase):
    def check_rejected(self, index, reason):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "index.json"
            path.write_text(json.dumps(index), encoding="utf-8")
            loaded, error = load_and_verify_catalog(path)
        self.assertIsNone(loaded)
        self.assertIn(reason, error)
        # 直接调用审核函数也不能绕过文件加载阶段的检查。
        for catalog in (loaded, index):
            audit = run_audit("{}", "", catalog)
            self.assertEqual(audit["error_code"], "CATALOG_UNAVAILABLE")
            self.assertFalse(audit["catalog_ready"])
            self.assertEqual(finalize_decision(audit, None)["final_status"], "SYSTEM_ERROR")

    def test_schema_version_mismatch(self):
        index = small_index()
        index["meta"]["schema_version"] = "1.0.0"
        self.check_rejected(index, "版本")

    def test_wrong_declared_count(self):
        index = small_index()
        index["meta"]["counts"]["total_entries"] = 2833
        self.check_rejected(index, "条数")

    def test_consistent_but_incomplete_index(self):
        self.check_rejected(small_index(), "基线")

    def test_matching_count_does_not_prove_content(self):
        index = small_index()
        for i in range(2832):
            index["entries"][str(i)] = {"entry_id": str(i), "name_raw": "示例"}
        index["meta"]["counts"]["total_entries"] = len(index["entries"])
        self.check_rejected(index, "基线")
