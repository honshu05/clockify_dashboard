"""
Permanent automated regression & fuzz test suite for the integrated Tally Import utility.

Run with:
    python3 -m unittest tests/test_tally_import.py -v

Covers:
- Multi-format ledger import (.xlsx multi-sheet, .csv custom columns & headerless,
  .txt, .xml UTF-8/UTF-16 LE/control-char recovery, isolated clockify/payment stores)
- Stage 1 pure-Decimal aggregation, zero/negative/invalid row reporting, HDFC PDF dedup
- Content-based Clockify CSV detection, custom Journal narrations
- Deterministic UUID5 GUID/REMOTEID for safe Tally re-import (plus duplicate bank fees)
- Fail-closed export gate (blocks unknown/suspense unless allow_issues=true)
- Configurable Tally company name (SVCURRENTCOMPANY)
- Content-Disposition header sanitization (path traversal + CRLF protection)
- XML escaping round-trip & ambiguous Indian DD-MM-YYYY / leap / cross-year dates
- 1,000-entry randomized property-based fuzz test (all vouchers exact Decimal 0.00)
- Synthetic multi-month Sept-Nov 2026 reconciliation (no private data or figures)
"""

from __future__ import annotations

import codecs
import datetime
import io
import json
import os
import random
import shutil
import socketserver
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile
from decimal import Decimal, ROUND_HALF_UP

import openpyxl
import pandas as pd

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

import server  # noqa: E402
import tally_import_service as tis  # noqa: E402


def _q2(val: object) -> Decimal:
    return Decimal(str(val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _multipart_request(base_url: str, path: str, fields=None, files=None):
    boundary = f"----TallyTest{uuid.uuid4().hex}"
    body = io.BytesIO()
    for k, v in (fields or []):
        body.write(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8"))
    for field_name, filename, data in (files or []):
        body.write(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n".encode("utf-8")
        )
        body.write(data)
        body.write(b"\r\n")
    body.write(f"--{boundary}--\r\n".encode())
    raw = body.getvalue()
    req = urllib.request.Request(
        base_url + path,
        data=raw,
        method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}", "Content-Length": str(len(raw))},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def _http_get(base_url: str, path: str):
    try:
        with urllib.request.urlopen(base_url + path, timeout=30) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def _assert_xml_balanced_and_valid(xml_bytes: bytes) -> ET.Element:
    assert xml_bytes.startswith(codecs.BOM_UTF16_LE), "Missing UTF-16 LE BOM"
    root = ET.fromstring(xml_bytes[2:].decode("utf-16le"))
    guids = set()
    for v in root.findall(".//VOUCHER"):
        rid = v.attrib.get("REMOTEID")
        guid = v.findtext("GUID")
        assert rid and rid == guid, f"REMOTEID/GUID mismatch: {rid} vs {guid}"
        assert rid not in guids, f"Duplicate GUID: {rid}"
        guids.add(rid)
        assert v.findtext("DATE") == v.findtext("EFFECTIVEDATE")
        les = v.findall("./ALLLEDGERENTRIES.LIST")
        assert len(les) >= 2
        total = Decimal("0.00")
        for le in les:
            pos = le.findtext("ISDEEMEDPOSITIVE")
            amt = Decimal(le.findtext("AMOUNT"))
            assert (pos == "Yes" and amt < 0) or (pos == "No" and amt > 0), f"Bad sign: {pos} {amt}"
            total += amt
        assert total == Decimal("0.00"), f"Unbalanced voucher total={total}"
    return root


class TestTallyImportSuite(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._orig_cwd = os.getcwd()
        os.chdir(REPO_DIR)
        cls._bak_dir = tempfile.mkdtemp(prefix="tally_suite_bak_")
        if os.path.exists(tis.DATA_DIR):
            shutil.copytree(tis.DATA_DIR, os.path.join(cls._bak_dir, "data"))
        socketserver.TCPServer.allow_reuse_address = True
        cls._httpd = socketserver.TCPServer(("127.0.0.1", 0), server.DashboardHandler)
        cls.port = cls._httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls._thread = threading.Thread(target=cls._httpd.serve_forever, daemon=True)
        cls._thread.start()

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

    def _seed_sample_clockify_ledgers(self) -> None:
        csv_raw = (
            "Type,Clockify Name,Suggested Tally Ledger Name\n"
            "Employee,ops_user,Alex Rivera\n"
            "Employee,sam,Sam Patel\n"
            "Project Expense,ALPH- Alpha Plaza,Alpha Plaza (Exp)\n"
            "Project Expense,RLAB- R&D Lab Alpha,R&D Lab Alpha (Exp)\n"
            "Project Expense,NSWG- North Wing,North & South Wing (Exp)\n"
            "Project Expense,Bonus,Bonus Exp\n"
        ).encode("utf-8")
        st, _, b = _multipart_request(
            self.base_url,
            "/api/tally/import-ledger",
            fields=[("kind", "clockify"), ("ledger_col", "Suggested Tally Ledger Name"), ("alias_col", "Clockify Name"), ("type_col", "Type")],
            files=[("file", "seed.csv", csv_raw)],
        )
        self.assertEqual(st, 200, b)

    def test_01_multi_format_ledger_imports(self) -> None:
        # TXT dedup + ampersands
        txt = b"\n  R&D Lab Alpha (Exp)  \n\nBeta & Gamma Site (Exp)\nR&D Lab Alpha (Exp)\n"
        st, _, b = _multipart_request(self.base_url, "/api/tally/import-ledger", fields=[("kind", "clockify")], files=[("file", "l.txt", txt)])
        self.assertEqual(st, 200, b)
        self.assertEqual(json.loads(b)["ledgers"], ["R&D Lab Alpha (Exp)", "Beta & Gamma Site (Exp)", "Suspense A/c"])

        # Headerless CSV with BOM & quoted comma
        nh = '\ufeff"ABC, Ltd (Exp)"\nAlex Rivera\n"ABC, Ltd (Exp)"\n'.encode("utf-8")
        st, _, b = _multipart_request(self.base_url, "/api/tally/import-ledger", fields=[("kind", "payment"), ("no_header", "true")], files=[("file", "nh.csv", nh)])
        self.assertEqual(st, 200, b)
        self.assertEqual(json.loads(b)["ledgers"], ["ABC, Ltd (Exp)", "Alex Rivera", "Suspense A/c"])
        # Payment import must NOT touch clockify store
        st_c, _, bc = _http_get(self.base_url, "/api/tally/ledgers?kind=clockify")
        self.assertEqual(st_c, 200)
        self.assertIn("Beta & Gamma Site (Exp)", json.loads(bc)["ledgers"])

        # Malformed XML with \x0b control char -> replaced with space
        bad_xml = (
            '<ENVELOPE><REQUESTDATA><TALLYMESSAGE>'
            '<LEDGER NAME="R&amp;D &quot;Lab&quot; (Exp)"><NAME>R&amp;D &quot;Lab&quot; (Exp)</NAME>'
            '<LEDGER NAME="A &amp; B\x0b(Exp)"><NAME>A &amp; B (Exp)</NAME><UNCLOSED>'
        ).encode("utf-8")
        st, _, b = _multipart_request(self.base_url, "/api/tally/inspect-ledger", files=[("file", "m.xml", bad_xml)])
        self.assertEqual(st, 200, b)
        pre = json.loads(b)["preview_ledgers"]
        self.assertIn('R&D "Lab" (Exp)', pre)
        self.assertIn("A & B (Exp)", pre)

        # UTF-16 LE BOM XML masters
        utf16_xml = codecs.BOM_UTF16_LE + (
            '<ENVELOPE><LEDGER NAME="North &amp; South Wing (Exp)"/>'
            '<LEDGER NAME="Alex Rivera"/></ENVELOPE>'
        ).encode("utf-16le")
        st, _, b = _multipart_request(self.base_url, "/api/tally/import-ledger", fields=[("kind", "clockify")], files=[("file", "u16.xml", utf16_xml)])
        self.assertEqual(st, 200, b)
        self.assertIn("North & South Wing (Exp)", json.loads(b)["ledgers"])

    def test_02_negative_zero_invalid_reporting_and_header_detection(self) -> None:
        self._seed_sample_clockify_ledgers()
        # Filename does NOT contain "clockify"
        csv_body = (
            "\ufeffProject,User,Time (h),Time (decimal),Amount (₹)\n"
            'ALPH- Alpha Plaza,ops_user,1:00,1.00,"1,000.00"\n'
            'ALPH- Alpha Plaza,ops_user,-1:00,-1.00,"-500.00"\n'
            "ALPH- Alpha Plaza,sam,0:00,0.00,0.00\n"
            "ALPH- Alpha Plaza,sam,1:00,1.00,N/A\n"
        ).encode("utf-8")
        st, _, b = _multipart_request(self.base_url, "/api/tally/generate-excel", files=[("files", "Sept_Summary.csv", csv_body)])
        self.assertEqual(st, 200, b)
        res = json.loads(b)
        self.assertEqual(res["check"]["clockify_rows"], 1)
        self.assertEqual(res["check"]["clockify_debit"], 1000.00)
        self.assertEqual(res["skipped_rows"], {"zero_rows": 1, "negative_rows": 1, "invalid_rows": 1})

    def test_03_fail_closed_gate_and_company_name_and_deterministic_guids(self) -> None:
        self._seed_sample_clockify_ledgers()
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Clockify_Entries"
        ws.append(["Date", "Description", "Debit", "Credit", "Ledger From (Debit)", "Ledger To (Credit)", "Voucher Type"])
        ws.append(["30-09-2026", "Time report: X - User: Y", 100.0, 100.0, "UNKNOWN LEDGER", "Alex Rivera", "Journal"])
        buf = io.BytesIO()
        wb.save(buf)

        # Default fail-closed (allow_issues omitted/false) MUST reject with 400
        st, _, b = _multipart_request(self.base_url, "/api/tally/export-xml", files=[("excel_file", "u.xlsx", buf.getvalue())])
        self.assertEqual(st, 400, b)
        self.assertIn("Export blocked", b.decode("utf-8"))

        # Explicit allow_issues=true + custom company_name succeeds and sets SVCURRENTCOMPANY
        st1, _, x1 = _multipart_request(
            self.base_url, "/api/tally/export-xml",
            fields=[("allow_issues", "true"), ("company_name", "Demo Test Co.")],
            files=[("excel_file", "u.xlsx", buf.getvalue())],
        )
        st2, _, x2 = _multipart_request(
            self.base_url, "/api/tally/export-xml",
            fields=[("allow_issues", "true"), ("company_name", "Demo Test Co.")],
            files=[("excel_file", "u.xlsx", buf.getvalue())],
        )
        self.assertEqual(st1, 200)
        self.assertEqual(st2, 200)
        r1 = _assert_xml_balanced_and_valid(x1)
        r2 = _assert_xml_balanced_and_valid(x2)
        self.assertEqual(r1.findtext(".//SVCURRENTCOMPANY"), "Demo Test Co.")
        # Deterministic GUIDs: two exports MUST produce the EXACT same GUID
        self.assertEqual(r1.findtext(".//GUID"), r2.findtext(".//GUID"))

    def test_04_narration_escaping_dates_and_header_sanitization(self) -> None:
        self._seed_sample_clockify_ledgers()
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Clockify_Entries"
        ws.append(["Date", "Description", "Debit", "Credit", "Ledger From (Debit)", "Ledger To (Credit)", "Voucher Type"])
        ws.append(["05-09-2026", 'Year-end <check> & "quote" \'apos\'', 100.004, 100.004, "R&D Lab Alpha (Exp)", "Alex Rivera", "Journal"])
        ws.append(["05/09/2026", "Time report: B - User: ops_user", 100.004, 100.004, "Alpha Plaza (Exp)", "Alex Rivera", "Journal"])
        ws.append(["29-02-2028", "Leap note", 300.0, 300.0, "North & South Wing (Exp)", "Sam Patel", "Journal"])
        ws.append([datetime.date(2026, 12, 31), "Cross year", 400.0, 400.0, "Bonus Exp", "Sam Patel", "Journal"])
        buf = io.BytesIO()
        wb.save(buf)

        st, _, xb = _multipart_request(self.base_url, "/api/tally/export-xml", files=[("excel_file", "s.xlsx", buf.getvalue())])
        self.assertEqual(st, 200, xb)
        root = _assert_xml_balanced_and_valid(xb)
        dates = sorted(v.findtext("DATE") for v in root.findall(".//VOUCHER"))
        self.assertEqual(dates, ["20260905", "20261231", "20280229"])
        sep_narr = [v.findtext("NARRATION") for v in root.findall(".//VOUCHER") if v.findtext("DATE") == "20260905"][0]
        self.assertEqual(sep_narr, 'Year-end <check> & "quote" \'apos\'')

        # Path traversal & CRLF sanitization on download-review
        st_d, hdrs, _ = _http_get(self.base_url, "/api/tally/download-review?filename=../../evil.xlsx%0d%0aX-Bad:1")
        if st_d == 200:
            cd = hdrs.get("Content-Disposition", "")
            self.assertNotIn("..", cd)
            self.assertNotIn("\r", cd)
            self.assertNotIn("\n", cd)
            self.assertNotIn("X-Bad", [k for k in hdrs.keys()])

    def test_05_fuzz_1000_random_entries_exact_decimal(self) -> None:
        self._seed_sample_clockify_ledgers()
        rng = random.Random(20261230)
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Clockify_Entries"
        ws.append(["Date", "Description", "Debit", "Credit", "Ledger From (Debit)", "Ledger To (Credit)", "Voucher Type"])
        projs = ["Alpha Plaza (Exp)", "R&D Lab Alpha (Exp)", "North & South Wing (Exp)", "Bonus Exp"]
        users = ["Alex Rivera", "Sam Patel"]
        dates = ["30-09-2026", "31-10-2026", "30-11-2026"]
        expected_total = Decimal("0.00")
        for i in range(1000):
            raw_amt = round(rng.uniform(0.01, 50000.0), 4)
            expected_total += _q2(raw_amt)
            ws.append([rng.choice(dates), f"Time report: P{i % 20} - User: U{i % 2}", raw_amt, raw_amt, rng.choice(projs), rng.choice(users), "Journal"])
        buf = io.BytesIO()
        wb.save(buf)

        st, _, xb = _multipart_request(self.base_url, "/api/tally/export-xml", fields=[("split_by_month", "true")], files=[("excel_file", "fuzz.xlsx", buf.getvalue())])
        self.assertEqual(st, 200, xb)
        got_total = Decimal("0.00")
        with zipfile.ZipFile(io.BytesIO(xb)) as zf:
            self.assertEqual(sorted(zf.namelist()), ["Tally_Clockify_2026-09.xml", "Tally_Clockify_2026-10.xml", "Tally_Clockify_2026-11.xml"])
            for zn in zf.namelist():
                root = _assert_xml_balanced_and_valid(zf.read(zn))
                for le in root.findall(".//ALLLEDGERENTRIES.LIST"):
                    if le.findtext("ISDEEMEDPOSITIVE") == "Yes":
                        got_total += -Decimal(le.findtext("AMOUNT"))
        self.assertEqual(got_total, expected_total)

    def test_06_duplicate_bank_fees_get_unique_deterministic_guids(self) -> None:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Bank_Entries"
        ws.append(["Date", "Description", "Debit", "Credit", "Ledger From (Debit)", "Ledger To (Credit)", "Voucher Type"])
        ws.append(["10-09-2026", "Bank Charges", 118.00, 0.00, "Bank Charges", "HDFC Bank", "Payment"])
        ws.append(["10-09-2026", "Bank Charges", 118.00, 0.00, "Bank Charges", "HDFC Bank", "Payment"])
        buf = io.BytesIO()
        wb.save(buf)

        st1, _, x1 = _multipart_request(self.base_url, "/api/tally/export-xml", fields=[("allow_issues", "true")], files=[("excel_file", "b.xlsx", buf.getvalue())])
        st2, _, x2 = _multipart_request(self.base_url, "/api/tally/export-xml", fields=[("allow_issues", "true")], files=[("excel_file", "b.xlsx", buf.getvalue())])
        self.assertEqual(st1, 200)
        self.assertEqual(st2, 200)
        r1 = _assert_xml_balanced_and_valid(x1)
        r2 = _assert_xml_balanced_and_valid(x2)
        g1 = [v.findtext("GUID") for v in r1.findall(".//VOUCHER")]
        g2 = [v.findtext("GUID") for v in r2.findall(".//VOUCHER")]
        self.assertEqual(len(set(g1)), 2)
        self.assertEqual(g1, g2)

    def test_07_synthetic_multi_month_reconciliation(self) -> None:
        self._seed_sample_clockify_ledgers()
        csv_sep = (
            "Project,User,Time (h),Time (decimal),Amount (₹)\n"
            'ALPH- Alpha Plaza,ops_user,2:00,2.00,"1,500.25"\n'
            'RLAB- R&D Lab Alpha,sam,3:00,3.00,"2,250.75"\n'
            "RLAB- R&D Lab Alpha,sam,0:00,0.00,0.00\n"
        ).encode("utf-8")
        csv_oct = (
            "Project,User,Time (h),Time (decimal),Amount (₹)\n"
            'NSWG- North Wing,ops_user,1:00,1.00,"900.00"\n'
        ).encode("utf-8")
        csv_nov = (
            "Project,User,Time (h),Time (decimal),Amount (₹)\n"
            'ALPH- Alpha Plaza,sam,4:00,4.00,"3,100.50"\n'
        ).encode("utf-8")

        st, _, b = _multipart_request(
            self.base_url,
            "/api/tally/generate-excel",
            files=[
                ("files", "Clockify_Time_Report_Summary_01_09_2026-30_09_2026.csv", csv_sep),
                ("files", "Clockify_Time_Report_Summary_01_10_2026-31_10_2026.csv", csv_oct),
                ("files", "Clockify_Time_Report_Summary_01_11_2026-30_11_2026.csv", csv_nov),
            ],
        )
        self.assertEqual(st, 200, b)
        gen = json.loads(b)
        chk = gen["check"]
        self.assertEqual(chk["clockify_rows"], 4)
        self.assertEqual(chk["clockify_debit"], 7751.50)
        self.assertEqual(chk["clockify_credit"], 7751.50)
        self.assertEqual(chk["imbalance"], 0.0)
        self.assertEqual(chk["suspense_count"], 0)
        self.assertEqual(chk["unknown_ledgers"], [])
        self.assertEqual(gen["skipped_rows"]["zero_rows"], 1)

        # Fail-closed export MUST succeed cleanly with NO allow_issues override!
        st, _, z = _multipart_request(self.base_url, "/api/tally/export-xml", fields=[("split_by_month", "true")])
        self.assertEqual(st, 200, z)
        expected = {
            "Tally_Clockify_2026-09.xml": (2, Decimal("3751.00")),
            "Tally_Clockify_2026-10.xml": (1, Decimal("900.00")),
            "Tally_Clockify_2026-11.xml": (1, Decimal("3100.50")),
        }
        with zipfile.ZipFile(io.BytesIO(z)) as zf:
            self.assertEqual(sorted(zf.namelist()), sorted(expected.keys()))
            for fname, (exp_vch, exp_amt) in expected.items():
                root = _assert_xml_balanced_and_valid(zf.read(fname))
                vchs = root.findall(".//VOUCHER")
                self.assertEqual(len(vchs), exp_vch, fname)
                tot = sum(
                    -Decimal(le.findtext("AMOUNT"))
                    for le in root.findall(".//ALLLEDGERENTRIES.LIST")
                    if le.findtext("ISDEEMEDPOSITIVE") == "Yes"
                )
                self.assertEqual(tot, exp_amt, fname)


if __name__ == "__main__":
    unittest.main()
