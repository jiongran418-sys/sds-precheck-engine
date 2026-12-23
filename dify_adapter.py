"""Dify 的结果读取节点。这里仅检查接口响应并传递引擎生成的报告。"""
import json


RESULTS = {
    "PRECHECK_PASSED": ("PASSED", "初审通过", "green"),
    "REJECT_NONCOMPLIANT": ("NONCOMPLIANT", "已确认不合规", "red"),
    "MANUAL_REVIEW_REQUIRED": ("MANUAL_REVIEW", "人工复核", "orange"),
    "INSUFFICIENT_DATA": ("MANUAL_REVIEW", "人工复核", "yellow"),
    "EXTRACTION_FAILED": ("MANUAL_REVIEW", "人工复核", "yellow"),
    "SYSTEM_ERROR": ("SYSTEM_ERROR", "系统异常", "purple"),
}


def main(finalize_body: str, finalize_http_status: int = 200) -> dict:
    """拒绝空响应、损坏响应和状态与卡片颜色不一致的响应。"""
    try:
        result = json.loads(finalize_body)
        if not isinstance(result, dict):
            raise ValueError("响应必须为对象")
        status = result["final_status"]
        category, category_cn, color = RESULTS[status]
        if result["result_category"] != category:
            raise ValueError("结果分类不一致")
        if finalize_http_status != 200 and status != "SYSTEM_ERROR":
            raise ValueError("终审接口 HTTP 状态异常")
        report = result["final_report"]
        if not isinstance(report, str) or not report.strip():
            raise ValueError("报告为空")
        payload = json.loads(result["feishu_payload_json"])
        if payload.get("msg_type") != "interactive":
            raise ValueError("飞书卡片类型异常")
        if payload["card"]["header"]["template"] != color:
            raise ValueError("卡片颜色与终审状态不一致")
        if not payload["card"].get("elements"):
            raise ValueError("飞书卡片正文为空")
    except (ValueError, TypeError, KeyError, AttributeError):
        status, category, category_cn = "SYSTEM_ERROR", "SYSTEM_ERROR", "系统异常"
        report = (
            "# SDS 初审暂未完成\n\n"
            "终审接口未返回有效且一致的结果，请检查引擎服务和 Dify 节点配置后重试。\n\n"
            "本次属于系统异常，不能据此判断供应商不合规，也不能自动放行。"
        )
        payload = {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "template": "purple",
                    "title": {"tag": "plain_text", "content": "SDS 初审系统异常"},
                },
                "elements": [{"tag": "markdown", "content": report}],
            },
        }
    return {
        "final_status": status,
        "result_category": category,
        "result_category_cn": category_cn,
        "audit_report": report,
        "feishu_payload": json.dumps(payload, ensure_ascii=False),
    }
