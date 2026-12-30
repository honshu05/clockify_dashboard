"""
Defensive Security & Abuse Regression Suite for the Local Tally Import Utility.

Run with:
    python3 -m unittest tests/test_tally_security.py -v

Maps each verification directly to OWASP Top 10 (2021), OWASP ASVS v4.0, CWE, and NIST SP 800-53.
"""

from __future__ import annotations

import codecs
import http.client
import io
import json
import os
import shutil
import socketserver
import sys
import tempfile
import threading
import unittest
import uuid
import zipfile
from xml.etree import ElementTree as ET

import openpyxl

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

import server  # noqa: E402
import tally_import_service as tis  # noqa: E402


class TestTallySecuritySuite(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._orig_cwd = os.getcwd()
        os.chdir(REPO_DIR)
        cls._bak_dir = tempfile.mkdtemp(prefix="tally_sec_bak_")
        if os.path.exists(tis.DATA_DIR):
            shutil.copytree(tis.DATA_DIR, os.path.join(cls._bak_dir, "data"))
        socketserver.TCPServer.allow_reuse_address = True
        cls._httpd = socketserver.TCPServer(("127.0.0.1", 0), server.DashboardHandler)
        cls.port = cls._httpd.server_address[1]
        threading.Thread(target=cls._httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._httpd.shutdown()
        cls._httpd.server_close()
        if os.path.exists(tis.DATA_DIR):
            shutil.rmtree(tis.DATA_DIR)
        bak_data = os.path.join(cls._bak_dir, "data")
        if os.path.exists(bak_data):
            shutil.copytree(bak_data, tis.DATA_DIR)
        shutil.rmtree(cls._bak_dir, ignore_errors=True)
        os.chdir(cls._orig_cwd)

    def _raw_request(self, method: str, path: str, body: bytes = b"", headers: dict[str, str] | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, hdrs, data
        finally:
            conn.close()

    def _multipart_post(self, path: str, fields=None, files=None, extra_headers=None):
        boundary = f"----SecTest{uuid.uuid4().hex}"
        buf = io.BytesIO()
        for k, v in (fields or []):
            buf.write(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8"))
        for key, fn, data in (files or []):
            buf.write(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"; filename="{fn}"\r\n'
                f"Content-Type: application/octet-stream\r\n\r\n".encode("utf-8")
            )
            buf.write(data)
            buf.write(b"\r\n")
        buf.write(f"--{boundary}--\r\n".encode())
        raw = buf.getvalue()
        hdrs = {"Content-Type": f"multipart/form-data; boundary={boundary}", "Content-Length": str(len(raw))}
        if extra_headers:
            hdrs.update(extra_headers)
        return self._raw_request("POST", path, body=raw, headers=hdrs)

    def test_01_anti_clickjacking_and_security_headers(self) -> None:
        """OWASP A05 / ASVS V14.4.7 / CWE-1021, CWE-116: page cannot be framed or MIME-sniffed."""
        st, hdrs, _ = self._raw_request("GET", "/tally_import.html")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("x-frame-options"), "DENY")
        self.assertIn("frame-ancestors 'none'", hdrs.get("content-security-policy", ""))
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertEqual(hdrs.get("referrer-policy"), "no-referrer")
        self.assertNotIn("access-control-allow-origin", hdrs)

    def test_02_csrf_cross_origin_and_dns_rebinding_blocked(self) -> None:
        """OWASP A01 / ASVS V4.2.2 / CWE-352, CWE-350, CWE-942."""
        # Cross-origin POST with evil Origin
        st, _, _ = self._multipart_post(
            "/api/tally/import-ledger",
            fields=[("kind", "clockify")],
            files=[("file", "x.txt", b"Poisoned")],
            extra_headers={"Origin": "https://evil.example.com"},
        )
        self.assertEqual(st, 403)

        # Cross-site Sec-Fetch-Site header
        st, _, _ = self._multipart_post(
            "/api/tally/import-ledger",
            fields=[("kind", "clockify")],
            files=[("file", "x.txt", b"Poisoned")],
            extra_headers={"Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(st, 403)

        # DNS rebinding spoofed Host header
        st, _, _ = self._raw_request("GET", "/api/tally/ledgers?kind=clockify", headers={"Host": "evil.example.com:8000"})
        self.assertEqual(st, 403)

    def test_03_sensitive_file_exposure_and_traversal_blocked(self) -> None:
        """OWASP A01 / ASVS V12.3.1 / CWE-22, CWE-538."""
        for secret_path in (
            "/.env",
            "/.git/config",
            "/server.py",
            "/tally_import_service.py",
            "/tally_import_data/clockify_ledgers.json",
            "/Clockify%20export/collated_timesheet_data.csv",
            "/../../etc/passwd",
            "/%2e%2e/%2e%2e/etc/passwd",
            "/package.json",
        ):
            st, _, _ = self._raw_request("GET", secret_path)
            self.assertIn(st, (400, 403, 404), f"Exposed path: {secret_path} returned {st}")

    def test_04_xxe_and_billion_laughs_xml_blocked(self) -> None:
        """OWASP A05 / ASVS V5.5.2 / CWE-611, CWE-776."""
        xxe = (
            '<?xml version="1.0"?>'
            '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            '<ENVELOPE><LEDGER NAME="&xxe;"/></ENVELOPE>'
        ).encode("utf-8")
        st, _, body = self._multipart_post("/api/tally/inspect-ledger", files=[("file", "xxe.xml", xxe)])
        self.assertEqual(st, 400)
        self.assertNotIn(b"root:", body)

        billion_laughs = (
            '<?xml version="1.0"?>'
            '<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;">]>'
            '<ENVELOPE><LEDGER NAME="&lol2;"/></ENVELOPE>'
        ).encode("utf-8")
        st, _, _ = self._multipart_post("/api/tally/inspect-ledger", files=[("file", "bomb.xml", billion_laughs)])
        self.assertEqual(st, 400)

    def test_05_fake_extension_spoofing_and_binary_rejection(self) -> None:
        """OWASP A04 / ASVS V12.2.1 / CWE-434."""
        # MZ / ELF binary disguised as .txt and .csv
        fake_bin = b"\x7fELF\x02\x01\x01\x00\x00\x00\x00\x00" + b"malicious"
        for fn in ("notes.txt", "ledgers.csv"):
            st, _, _ = self._multipart_post("/api/tally/inspect-ledger", files=[("file", fn, fake_bin)])
            self.assertEqual(st, 400, f"Binary disguised as {fn} was accepted!")

        # HTML/JS script renamed to .xlsx
        fake_xlsx = b"<script>alert('xss')</script>"
        st, _, _ = self._multipart_post("/api/tally/inspect-ledger", files=[("file", "fake.xlsx", fake_xlsx)])
        self.assertEqual(st, 400)

    def test_06_xlsx_zip_bomb_blocked(self) -> None:
        """OWASP A04 / ASVS V12.1.1 / CWE-409."""
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            # 5 MB of zeros compresses > 1000x ratio -> triggers zip-bomb ratio guard instantly
            zf.writestr("xl/sheet1.xml", b"0" * (5 * 1024 * 1024))
        st, _, body = self._multipart_post("/api/tally/check-excel", files=[("excel_file", "bomb.xlsx", buf.getvalue())])
        self.assertEqual(st, 400, body)
        self.assertIn(b"zip bomb", body.lower())

    def test_07_oversized_and_malformed_content_length_blocked(self) -> None:
        """OWASP A04 / ASVS V13.1 / CWE-400."""
        # Malformed length header (send directly over raw socket/conn without client auto-overwriting)
        st, _, _ = self._raw_request("POST", "/api/tally/inspect-ledger", body=b"", headers={"Content-Length": "-5"})
        self.assertEqual(st, 400)

        # Oversized claimed Content-Length (16 MB > 15 MB cap) rejected BEFORE reading body!
        st, _, _ = self._raw_request("POST", "/api/tally/inspect-ledger", body=b"", headers={"Content-Length": str(16 * 1024 * 1024)})
        self.assertEqual(st, 413)

    def test_08_formula_injection_and_xml_tag_injection_neutralized(self) -> None:
        """OWASP CSV Injection / CWE-1236 & CWE-91 (XML injection) & CWE-79 (XSS payload)."""
        payload_formula = "=cmd|' /C calc'!A0"
        payload_xml_break = '</NARRATION><VOUCHER VCHTYPE="Payment"><DATE>20260930</DATE><NARRATION>HACKED</NARRATION></VOUCHER><NARRATION>'
        payload_xss = "<img src=x onerror=alert(1)>"

        # Import text ledger containing XSS & XML-break strings safely
        st, _, b = self._multipart_post(
            "/api/tally/import-ledger",
            fields=[("kind", "clockify")],
            files=[("file", "t.txt", f"{payload_xss}\nAlex Rivera\n".encode("utf-8"))],
        )
        self.assertEqual(st, 200, b)

        # Check Excel detects formula-like strings & XML export escapes tag breakout safely
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Clockify_Entries"
        ws.append(["Date", "Description", "Debit", "Credit", "Ledger From (Debit)", "Ledger To (Credit)", "Voucher Type"])
        ws.append(["30-09-2026", payload_formula, 100.0, 100.0, payload_xss, "Alex Rivera", "Journal"])
        ws.append(["30-09-2026", payload_xml_break, 200.0, 200.0, payload_xss, "Alex Rivera", "Journal"])
        xb = io.BytesIO()
        wb.save(xb)

        st_c, _, bc = self._multipart_post("/api/tally/check-excel", files=[("excel_file", "evil.xlsx", xb.getvalue())])
        self.assertEqual(st_c, 200, bc)
        chk = json.loads(bc)
        self.assertTrue(len(chk["formula_warnings"]) >= 1, chk)

        st_x, _, bx = self._multipart_post(
            "/api/tally/export-xml",
            fields=[("allow_issues", "true")],
            files=[("excel_file", "evil.xlsx", xb.getvalue())],
        )
        self.assertEqual(st_x, 200, bx)
        root = ET.fromstring(bx[2:].decode("utf-16le"))
        # XML tag breakout MUST NOT create an injected Payment voucher!
        vtypes = [v.attrib.get("VCHTYPE") for v in root.findall(".//VOUCHER")]
        self.assertEqual(vtypes, ["Journal"])

    def test_09_generated_excel_stores_formula_as_literal_text(self) -> None:
        """OWASP CSV/Excel Injection / CWE-1236: Stage 1 cells must be type 's', never executable formula."""
        csv_body = (
            "Project,User,Time (h),Time (decimal),Amount (₹)\n"
            '"=cmd|\' /C calc\'!A0",Admin,1:00,1.00,100.00\n'
        ).encode("utf-8")
        st, _, _ = self._multipart_post("/api/tally/generate-excel", files=[("files", "Clockify_Time_Report_Summary_01_09_2026-30_09_2026.csv", csv_body)])
        self.assertEqual(st, 200)
        wb = openpyxl.load_workbook(tis.LATEST_REVIEW_XLSX, data_only=False)
        ws = wb["Clockify_Entries"]
        desc_cell = ws.cell(2, 2)
        self.assertEqual(desc_cell.data_type, "s")
        self.assertEqual(desc_cell.number_format, "@")

    def test_10_header_injection_and_filename_sanitization(self) -> None:
        """CWE-113 (HTTP Response Splitting) & CWE-22."""
        st, hdrs, _ = self._raw_request("GET", "/api/tally/download-review?filename=../../x.xlsx%0d%0aSet-Cookie:evil=1")
        if st == 200:
            self.assertNotIn("set-cookie", hdrs)
            cd = hdrs.get("content-disposition", "")
            self.assertNotIn("..", cd)
            self.assertNotIn("\r", cd)
            self.assertNotIn("\n", cd)

    def test_11_source_file_path_sanitized_in_store(self) -> None:
        """CWE-22 / CWE-200: uploaded path prefixes stripped before persisting metadata."""
        st, _, b = self._multipart_post(
            "/api/tally/import-ledger",
            fields=[("kind", "clockify")],
            files=[("file", "../../secret/dir/my_ledgers.txt", b"Alex Rivera\n")],
        )
        self.assertEqual(st, 200, b)
        self.assertEqual(json.loads(b)["source_file"], "my_ledgers.txt")

    def test_12_html_ui_has_no_unescaped_data_sinks(self) -> None:
        """OWASP A03 / CWE-79 static check on tally_import.html."""
        with open(os.path.join(REPO_DIR, "tally_import.html"), encoding="utf-8") as f:
            html = f.read()
        self.assertIn("replace(/'/g, '&#39;')", html)
        self.assertNotIn("data.format.toUpperCase()", html)
        self.assertIn("escapeHtml(m.ym)", html)


if __name__ == "__main__":
    unittest.main()
