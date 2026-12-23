"""PDF 文字层读取回归，全部使用本地生成文件，不调用 OCR 或模型。"""
import base64
import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import patch

import server


@unittest.skipIf(server.fitz is None, "需要 PyMuPDF，请在引擎容器内运行")
class TestPdfText(unittest.TestCase):
    def make_pdf(self, count=2, text=True, image=False, encrypted=False):
        with server.fitz.open() as doc:
            for index in range(count):
                page = doc.new_page()
                if text:
                    page.insert_text((72, 72), f"PAGE_{index + 1:03d}\n" + "readable SDS text\n" * 10)
                if image:
                    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=")
                    page.insert_image(server.fitz.Rect(10, 10, 20, 20), stream=png)
            # 仅用于内存中合成加密 PDF 的测试口令。
            kwargs = {"encryption": server.fitz.PDF_ENCRYPT_AES_256, "owner_pw": "owner", "user_pw": "password"} if encrypted else {}
            return doc.tobytes(**kwargs)

    def test_all_pages_are_retained(self):
        text = server.extract_pdf_text(self.make_pdf(count=30))
        self.assertEqual(text.count("--- 第 "), 30)
        self.assertIn("PAGE_030", text)

    def test_page_markers_cannot_satisfy_readable_text_threshold(self):
        with self.assertRaisesRegex(ValueError, "文字不足"):
            server.extract_pdf_text(self.make_pdf(count=30, text=False))

    def test_encrypted_pdf_requires_manual_processing(self):
        with self.assertRaisesRegex(ValueError, "加密"):
            server.extract_pdf_text(self.make_pdf(encrypted=True))

    def test_page_limit_is_rejected_without_truncation(self):
        with self.assertRaisesRegex(ValueError, "100"):
            server.extract_pdf_text(self.make_pdf(count=101))

    def test_image_page_is_marked_without_ocr(self):
        with server.fitz.open(stream=self.make_pdf(count=1), filetype="pdf") as doc:
            with server.fitz.open(stream=self.make_pdf(count=1, text=False, image=True), filetype="pdf") as scan:
                doc.insert_pdf(scan)
            pdf = doc.tobytes()
        with patch.object(server, "run_pdf_ocr", side_effect=AssertionError("OCR must stay paused")):
            text = server.extract_pdf_text(pdf)
        self.assertIn("文字层不完整", text)
        self.assertIn("PAGE_001", text)

    def test_invalid_input_is_rejected(self):
        for value in (b"", b"not a PDF", b"%PDF-broken"):
            with self.assertRaises(Exception):
                server.extract_pdf_text(value)

    def test_http_raw_multipart_and_error_response(self):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.AuditHandler)
        worker = threading.Thread(target=httpd.serve_forever, daemon=True)
        worker.start()
        try:
            url = f"http://127.0.0.1:{httpd.server_port}/extract-text"
            pdf = self.make_pdf()
            body = b'--sds-test\r\nContent-Disposition: form-data; name="file"; filename="sample.pdf"\r\nContent-Type: application/pdf\r\n\r\n' + pdf + b"\r\n--sds-test--\r\n"
            for data, content_type in ((pdf, "application/pdf"), (body, "multipart/form-data; boundary=sds-test")):
                request = urllib.request.Request(url, data=data, headers={"Content-Type": content_type})
                with urllib.request.urlopen(request, timeout=10) as response:
                    self.assertEqual(response.status, 200)
                    self.assertIn("PAGE_002", response.read().decode("utf8"))
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(urllib.request.Request(url, data=b"bad"), timeout=10)
            self.assertEqual(error.exception.code, 422)
        finally:
            httpd.shutdown()
            httpd.server_close()
            worker.join(timeout=5)


class TestPausedOCR(unittest.TestCase):
    def test_ocr_returns_503_without_calling_model(self):
        with ThreadingHTTPServer(("127.0.0.1", 0), server.AuditHandler) as httpd:
            worker = threading.Thread(target=httpd.serve_forever, daemon=True)
            worker.start()
            try:
                url = f"http://127.0.0.1:{httpd.server_port}/ocr"
                request = urllib.request.Request(url, data=b"%PDF-test")
                with patch.object(server, "run_pdf_ocr") as ocr:
                    with self.assertRaises(urllib.error.HTTPError) as error:
                        urllib.request.urlopen(request, timeout=5)
                    with error.exception as response:
                        self.assertEqual(response.code, 503)
                        self.assertEqual(json.load(response)["ocr_status"], "paused")
                    ocr.assert_not_called()
            finally:
                httpd.shutdown()
                worker.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
