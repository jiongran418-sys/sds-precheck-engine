"""
化学品 SDS 合规确定性规则校验 + 统一终审决策 + 输出守卫 + 交付校验微服务（OCR 保持暂停原状）
接口清单：
- GET  /health          : 服务与目录加载完整性健康检查（目录未就绪返回 503）
- POST /audit           : Stage 2 确定性审核与双向原文核验（完全兼容旧版 Dify 画布）
- POST /finalize        : Stage 4 唯一权威终审裁决与飞书卡片打包（含异常兜底完整响应信封）
- POST /guard-report    : Stage 5 可选 LLM 报告润色输出守卫（拦截空报告/虚构法规/措辞矛盾并安全回退）
- POST /verify-delivery : Stage 6 飞书 Webhook 发送结果校验（拦截 HTTP 200 + code!=0 静默失败）
- POST /extract-text    : 按页面坐标顺序读取 PDF 文字层，不调用 OCR
- POST /ocr             : 扫描件识别暂停，始终返回 503
"""
import base64
import json
import os
import re
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from email.parser import BytesParser
from email.policy import default as email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

from catalog_matcher import DEFAULT_INDEX_PATH, load_and_verify_catalog
from decision import apply_stage5_report_guard, finalize_decision, verify_feishu_delivery
from rules import run_audit as _run_audit_core

try:
    import pymupdf as fitz
except ImportError:
    try:
        import fitz
    except ImportError:
        fitz = None

CATALOG, CATALOG_ERROR = load_and_verify_catalog(DEFAULT_INDEX_PATH)
MAX_REQUEST_BYTES = int(os.environ.get("MAX_REQUEST_BYTES", str(25 * 1024 * 1024)))
ENGINE_VERSION = "2.3.2-beta"


def sanitize_error_message(msg: str) -> str:
    s = str(msg or "")
    s = re.sub(r"sk-[A-Za-z0-9_\-]{12,}", "sk-***REDACTED***", s)
    s = re.sub(r"(Bearer\s+)[A-Za-z0-9._\-]{12,}", r"\1***REDACTED***", s, flags=re.I)
    s = re.sub(r"(open\.feishu\.cn/open-apis/bot/v2/hook/)[A-Za-z0-9\-]+", r"\1***REDACTED***", s, flags=re.I)
    return s[:600]


def run_audit(sds_json: str, raw_text: str, upstream_error: str | None = None) -> dict:
    return _run_audit_core(
        sds_json, raw_text,
        catalog=CATALOG, catalog_error=CATALOG_ERROR, upstream_error=upstream_error,
    )


def extract_pdf_text(pdf_bytes: bytes) -> str:
    """读取全部页面的文字层，保留换页边界，禁止静默截断或调用视觉模型。"""
    if fitz is None:
        raise RuntimeError("PDF 文字提取组件未就绪")
    if not pdf_bytes.startswith(b"%PDF-"):
        raise ValueError("需要有效 PDF 文件")
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        if doc.is_encrypted or not 0 < len(doc) <= 100:
            raise ValueError("PDF 已加密、无页面或超过 100 页，须人工处理")
        pages = []
        readable_chars = 0
        for index, page in enumerate(doc, 1):
            text = page.get_text(sort=True).strip()
            readable_chars += len(re.sub(r"\s", "", text))
            if len(text) < 20 and page.get_images():
                text += "\n[本页文字层不完整，OCR已暂停，须人工复核]"
            pages.append(f"\n--- 第 {index} 页 ---\n{text}\n")
    merged = "\n".join(pages)
    if readable_chars < 100 or len(merged) > 500_000:
        raise ValueError("PDF 可读文字不足或超过处理范围，须人工处理")
    return merged


# ==============================================================================
# 保留历史 OCR 实现，HTTP 路由和文字层提取均不调用
# ==============================================================================
OCR_ENDPOINT = os.environ.get("DASHSCOPE_OCR_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions")
OCR_DEFAULT_MODEL = os.environ.get("DASHSCOPE_OCR_MODEL", "qwen-vl-ocr")
OCR_PROMPT = (
    "请完整、准确地提取这一页化学品安全技术说明书(SDS/MSDS)中的所有文字、数字、CAS号、章节序号和表格内容。"
    "保持原有的章节顺序和表格行列对应关系，忽略红章、蓝章和扫描水印遮挡干扰，严禁编造看不清的内容，直接输出纯文本结果，不要加任何开场白或总结。"
)


def render_pdf_pages_to_jpeg(pdf_bytes: bytes, max_pages: int = 25, dpi: int = 150, max_side: int = 1600) -> list[tuple[int, bytes]]:
    if fitz is None:
        raise RuntimeError("PyMuPDF (pymupdf) 未安装，请重新构建 sds-engine 镜像")
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    total = min(len(doc), max_pages)
    pages = []
    try:
        for i in range(total):
            page = doc[i]
            rect = page.rect
            scale = dpi / 72.0
            longest = max(rect.width, rect.height) * scale
            if longest > max_side and longest > 0:
                scale *= max_side / longest
            pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
            pages.append((i + 1, pix.tobytes("jpeg", jpg_quality=85)))
    finally:
        doc.close()
    return pages


def call_qwen_vl_ocr_page(page_num: int, jpeg_bytes: bytes, api_key: str, model: str = OCR_DEFAULT_MODEL) -> tuple[int, str]:
    b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    payload = {
        "model": model,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}, "min_pixels": 32 * 32 * 3, "max_pixels": 32 * 32 * 4096},
                {"type": "text", "text": OCR_PROMPT},
            ],
        }],
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        OCR_ENDPOINT, data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        method="POST",
    )
    last_err = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                content = data["choices"][0]["message"]["content"]
                if isinstance(content, list):
                    content = "\n".join(part.get("text", "") for part in content if isinstance(part, dict))
                return page_num, str(content or "").strip()
        except urllib.error.HTTPError as e:
            err_body = sanitize_error_message(e.read().decode("utf-8", errors="ignore")[:300])
            if e.code in (401, 403):
                raise RuntimeError(f"百炼 OCR 鉴权或额度受限 (HTTP {e.code})：{err_body}")
            last_err = RuntimeError(f"第{page_num}页 OCR 失败 (HTTP {e.code})：{err_body}")
        except Exception as e:
            last_err = RuntimeError(f"第{page_num}页 OCR 请求异常：{sanitize_error_message(str(e))}")
        if attempt == 0:
            time.sleep(1.0)
    raise last_err


def run_pdf_ocr(pdf_bytes: bytes, api_key: str, model: str = OCR_DEFAULT_MODEL, max_pages: int = 25) -> tuple[str, dict]:
    t0 = time.time()
    pages = render_pdf_pages_to_jpeg(pdf_bytes, max_pages=max_pages)
    if not pages:
        raise RuntimeError("PDF 页数为 0，无法识别")
    results = {}
    with ThreadPoolExecutor(max_workers=min(4, len(pages))) as pool:
        futures = [pool.submit(call_qwen_vl_ocr_page, pno, img, api_key, model) for pno, img in pages]
        for fut in as_completed(futures):
            pno, text = fut.result()
            results[pno] = text
    merged = "\n\n".join(f"--- 第 {pno} 页（视觉OCR识别）---\n{results[pno]}" for pno in sorted(results))
    meta = {"pages_ocr": len(pages), "total_chars": len(merged), "elapsed_sec": round(time.time() - t0, 2), "model": model}
    return merged, meta


# ==============================================================================
# 通用请求体解析
# ==============================================================================
def parse_multipart_parts(content_type: str, raw_body: bytes) -> dict:
    header_bytes = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8")
    msg = BytesParser(policy=email_policy).parsebytes(header_bytes + raw_body)
    parts = {}
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if name:
            parts[name] = {"filename": part.get_filename(), "bytes": part.get_payload(decode=True) or b""}
    return parts


def parse_request_fields(content_type: str, raw_body: bytes) -> dict:
    ct = (content_type or "").lower()
    if "application/json" in ct:
        obj = json.loads(raw_body.decode("utf-8"))
        if not isinstance(obj, dict):
            raise ValueError(f"请求 JSON 顶层必须是对象(dict)，实际收到 {type(obj).__name__}")
        return {k: (v or "" if (isinstance(v, str) or v is None) else json.dumps(v, ensure_ascii=False)) for k, v in obj.items()}
    if "application/x-www-form-urlencoded" in ct:
        parsed = parse_qs(raw_body.decode("utf-8"), keep_blank_values=True)
        return {k: (vals[0] if vals else "") for k, vals in parsed.items()}
    if "multipart/form-data" in ct:
        parts = parse_multipart_parts(content_type, raw_body)
        return {k: (p.get("bytes") or b"").decode("utf-8", errors="replace") for k, p in parts.items()}
    obj = json.loads(raw_body.decode("utf-8"))
    if not isinstance(obj, dict):
        raise ValueError(f"请求体顶层必须是对象(dict)，实际收到 {type(obj).__name__}")
    return {k: (v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)) for k, v in obj.items()}


class AuditHandler(BaseHTTPRequestHandler):
    def _send_json(self, code: int, payload: dict):
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_text(self, code: int, text: str, extra_headers: dict | None = None):
        data = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, str(v))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.rstrip("/") in ("", "/health"):
            if CATALOG is None:
                self._send_json(503, {
                    "status": "degraded",
                    "engine_version": ENGINE_VERSION,
                    "catalog_ready": False,
                    "catalog_error": sanitize_error_message(CATALOG_ERROR or "unknown"),
                    "ocr_ready": False,
                    "pdf_text_ready": fitz is not None,
                    "ocr_status": "paused",
                })
                return
            self._send_json(200, {
                "status": "ok",
                "engine_version": ENGINE_VERSION,
                "endpoints": ["/health", "/extract-text", "/audit", "/finalize", "/guard-report", "/verify-delivery"],
                "catalog_ready": True,
                "catalog_counts": (CATALOG.get("meta") or {}).get("counts", {}),
                "catalog_verified_date": (CATALOG.get("meta") or {}).get("verified_date"),
                "ocr_ready": False,
                "pdf_text_ready": fitz is not None,
                "ocr_status": "paused",
            })
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?")[0].rstrip("/")
        if path == "/ocr":
            self._send_json(503, {"error": "OCR 已暂停，请使用文字型 PDF 或转人工处理", "ocr_status": "paused"})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "invalid Content-Length"})
            return
        if length < 0 or length > MAX_REQUEST_BYTES:
            self._send_json(413, {"error": f"payload too large (max {MAX_REQUEST_BYTES} bytes)"})
            return

        raw_body = self.rfile.read(length)
        content_type = self.headers.get("Content-Type", "")

        if path == "/extract-text":
            try:
                parts = parse_multipart_parts(content_type, raw_body) if "multipart/form-data" in content_type.lower() else {}
                pdf_bytes = parts.get("file", {}).get("bytes", raw_body)
                self._send_text(200, extract_pdf_text(pdf_bytes))
            except (ValueError, RuntimeError) as error:
                self._send_json(422, {"error": sanitize_error_message(str(error)), "ocr_status": "paused"})
            except Exception:
                self._send_json(422, {"error": "PDF 文字层无法可靠读取，须人工处理", "ocr_status": "paused"})
            return

        if path == "/audit":
            try:
                fields = parse_request_fields(content_type, raw_body)
            except Exception as e:
                self._send_json(400, {"error_code": "BAD_REQUEST", "error": sanitize_error_message(str(e))})
                return
            try:
                result = run_audit(
                    fields.get("sds_json", ""),
                    fields.get("raw_text", ""),
                    upstream_error=fields.get("upstream_error") or None,
                )
                self._send_json(200, result)
            except Exception as e:
                safe = sanitize_error_message(str(e))
                print(f"[sds-engine] /audit INTERNAL ERR: {safe}", flush=True)
                self._send_json(500, {
                    "audit_status": "SYSTEM_ERROR",
                    "risk_level": "MEDIUM",
                    "v2_risk_level": "SYSTEM_ERROR",
                    "is_system_error": True,
                    "error_code": "INTERNAL_AUDIT_EXCEPTION",
                    "summary": f"状态:SYSTEM_ERROR(系统执行异常，非供应商责任) | 内部异常：{safe}",
                })
            return

        if path == "/finalize":
            try:
                fields = parse_request_fields(content_type, raw_body)
            except Exception as e:
                # 即使请求解析失败也返回完整 SYSTEM_ERROR 兜底信封（含飞书紫卡），防下游工作流因缺键崩坏
                fallback = finalize_decision(None, None, upstream_error=f"终审接口请求体解析失败：{sanitize_error_message(str(e))}")
                self._send_json(400, fallback)
                return
            try:
                result = finalize_decision(
                    audit_body=fields.get("audit_body", ""),
                    llm_semantic_output=fields.get("llm_semantic_output", ""),
                    upstream_error=fields.get("upstream_error") or None,
                    upstream_semantic_error=fields.get("upstream_semantic_error") or None,
                )
                self._send_json(200, result)
            except Exception as e:
                safe = sanitize_error_message(str(e))
                print(f"[sds-engine] /finalize INTERNAL ERR: {safe}", flush=True)
                fallback = finalize_decision(None, None, upstream_error=f"终审决策内部异常：{safe}")
                self._send_json(500, fallback)
            return

        if path == "/guard-report":
            try:
                fields = parse_request_fields(content_type, raw_body)
                audit_raw = fields.get("audit_body", "")
                audit_obj = json.loads(audit_raw) if isinstance(audit_raw, str) and audit_raw.strip() else None
                final_raw = fields.get("finalize_body", "")
                final_obj = json.loads(final_raw) if isinstance(final_raw, str) and final_raw.strip() else {}
                if not final_obj:
                    final_obj = {
                        "final_status": fields.get("final_status") or "MANUAL_REVIEW_REQUIRED",
                        "deterministic_report": fields.get("deterministic_report") or "",
                    }
                res = apply_stage5_report_guard(
                    finalize_obj=final_obj,
                    llm_report_markdown=fields.get("llm_report_markdown", ""),
                    audit_obj=audit_obj,
                    upstream_report_error=fields.get("upstream_report_error") or None,
                )
                self._send_json(200, res)
            except Exception as e:
                fallback = finalize_decision(None, None, upstream_error=f"输出守卫请求异常：{sanitize_error_message(str(e))}")
                self._send_json(400, {
                    "passed": False,
                    "quarantined": True,
                    "reason": f"输出守卫请求异常：{sanitize_error_message(str(e))}",
                    "final_status": fallback["final_status"],
                    "feishu_payload": fallback["feishu_payload"],
                    "feishu_payload_json": fallback["feishu_payload_json"],
                })
            return

        if path == "/verify-delivery":
            try:
                fields = parse_request_fields(content_type, raw_body)
                res = verify_feishu_delivery(
                    http_status=fields.get("http_status"),
                    response_body=fields.get("response_body"),
                    final_status=fields.get("final_status") or None,
                )
                self._send_json(200, res)
            except Exception as e:
                self._send_json(400, {
                    "delivery_status": "DELIVERY_FAILED",
                    "retryable": True,
                    "reason": f"交付校验请求异常：{sanitize_error_message(str(e))}",
                })
            return

        self._send_json(404, {"error": "use POST /extract-text, /audit, /finalize, /guard-report, or /verify-delivery"})

    def log_message(self, fmt, *args):
        print(f"[sds-engine] {self.address_string()} - {fmt % args}", flush=True)


if __name__ == "__main__":
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "18000"))
    if CATALOG is None:
        print(f"[sds-engine] WARNING: Catalog failed to load: {CATALOG_ERROR}", flush=True)
    else:
        print(f"[sds-engine] Loaded catalog V2: {CATALOG['meta']['counts']} | Engine v{ENGINE_VERSION} | OCR paused", flush=True)
    print(f"[sds-engine] Listening on http://{host}:{port}", flush=True)
    ThreadingHTTPServer((host, port), AuditHandler).serve_forever()
