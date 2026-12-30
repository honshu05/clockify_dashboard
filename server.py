import os
import sys
import json
import re
import socket
import webbrowser
import http.server
import socketserver
import traceback
import urllib.parse
from email.parser import BytesParser
from email.policy import default as email_default_policy

import tally_import_service as tis

DEFAULT_PORT = 8000
MAX_REQUEST_BYTES = 15 * 1024 * 1024  # 15 MB hard upload cap (OWASP A04 / CWE-400)
ALLOWED_STATIC_EXTS = frozenset({
    ".html", ".js", ".css", ".svg", ".png", ".jpg", ".jpeg", ".webp", ".ico", ".woff2", ".woff",
})
BLOCKED_STATIC_PREFIXES = (
    "/.", "/tally_import_data", "/clockify export", "/export", "/plans", "/docs", "/scripts", "/tests", "/specs", "/zarchive", "/node_modules", "/.git",
)
ALLOWED_HOSTS = frozenset({"localhost", "127.0.0.1", "[::1]"})


def _host_without_port(host_hdr: str) -> str:
    h = (host_hdr or "").strip().lower()
    if h.startswith("["):
        return h.split("]")[0] + "]"
    return h.split(":")[0]


def _is_same_origin(origin: str) -> bool:
    if not origin:
        return True
    parsed = urllib.parse.urlparse(origin)
    return parsed.scheme in ("http", "https") and (parsed.hostname or "").lower() in ("localhost", "127.0.0.1", "::1")


def parse_multipart(content_type: str, body: bytes):
    """Stdlib multipart/form-data parser (Python 3.13+/3.14 safe)."""
    header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8")
    msg = BytesParser(policy=email_default_policy).parsebytes(header + body)
    fields = {}
    files = []
    if msg.is_multipart():
        for part in msg.iter_parts():
            disp = part.get_content_disposition()
            name = part.get_param("name", header="content-disposition")
            filename = part.get_filename()
            payload = part.get_payload(decode=True) or b""
            if filename:
                files.append((name, filename, payload))
            elif name:
                val = payload.decode("utf-8", errors="replace")
                fields.setdefault(name, []).append(val)
    return fields, files


def _first(fields: dict, key: str, default: str = "") -> str:
    vals = fields.get(key)
    return vals[0] if vals else default

class DashboardHandler(http.server.SimpleHTTPRequestHandler):
    def end_headers(self):
        # Security headers: anti-clickjacking (CWE-1021), MIME-sniff (CWE-116), referrer, permissions
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        is_tally_page = getattr(self, "path", "").startswith("/tally_import")
        script_src = "'self' 'unsafe-inline'" if is_tally_page else "'self' 'unsafe-inline' https://cdn.jsdelivr.net https://cdn.tailwindcss.com"
        self.send_header(
            "Content-Security-Policy",
            f"default-src 'self'; script-src {script_src}; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; "
            "connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
        )
        super().end_headers()

    def _check_request_origin_and_host(self, *, is_mutation: bool = False) -> bool:
        """Guard against DNS rebinding (CWE-350) and cross-site request forgery (CWE-352)."""
        host = _host_without_port(self.headers.get("Host", ""))
        if host and host not in ALLOWED_HOSTS:
            self._send_json(403, {"error": "Forbidden Host header."})
            return False
        if is_mutation:
            sec_fetch = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_fetch and sec_fetch not in ("same-origin", "same-site", "none"):
                self._send_json(403, {"error": "Cross-site request blocked."})
                return False
            origin = (self.headers.get("Origin") or "").strip()
            if origin and not _is_same_origin(origin):
                self._send_json(403, {"error": "Cross-origin request blocked."})
                return False
        return True

    def _send_json(self, status: int, payload: dict):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file_bytes(self, data: bytes, filename: str, mimetype: str):
        # Strictly strip paths, CR/LF, quotes, and unsafe characters from header filename
        safe_name = os.path.basename(str(filename).replace("\\", "/"))
        safe_name = re.sub(r"[^A-Za-z0-9._ -]", "_", safe_name).strip(" ._") or "download.bin"
        self.send_response(200)
        self.send_header("Content-Type", mimetype)
        self.send_header("Content-Disposition", f'attachment; filename="{safe_name}"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_request_body(self) -> bytes:
        raw_len = (self.headers.get("Content-Length") or "0").strip()
        try:
            length = int(raw_len)
        except ValueError:
            raise ValueError("Invalid Content-Length header.")
        if length < 0:
            raise ValueError("Negative Content-Length header.")
        if length > MAX_REQUEST_BYTES:
            raise OverflowError(f"Request exceeds the {MAX_REQUEST_BYTES // (1024 * 1024)} MB limit.")
        return self.rfile.read(length) if length > 0 else b""

    def _is_safe_static_path(self, url_path: str) -> bool:
        """Allowlist safe UI assets and block dotfiles, secrets, source code, and data folders."""
        decoded = urllib.parse.unquote(url_path)
        if "\x00" in decoded or "\\" in decoded or ".." in decoded.split("/"):
            return False
        low = decoded.lower()
        if any(low.startswith(p) for p in BLOCKED_STATIC_PREFIXES):
            return False
        parts = [p for p in low.split("/") if p]
        if any(p.startswith(".") for p in parts):
            return False
        if decoded in ("/", ""):
            return True
        ext = os.path.splitext(low)[1]
        if ext not in ALLOWED_STATIC_EXTS:
            return False
        base = os.path.realpath(os.getcwd())
        target = os.path.realpath(os.path.join(base, decoded.lstrip("/")))
        return target == base or target.startswith(base + os.sep)

    def do_POST(self):
        if not self._check_request_origin_and_host(is_mutation=True):
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/api/sync":
            self.handle_sync()
        elif path.startswith("/api/tally/"):
            self.handle_tally_post(path)
        else:
            self.send_error(404, "Not Found")

    def do_GET(self):
        if not self._check_request_origin_and_host(is_mutation=False):
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        if path == "/api/sync":
            self.handle_sync()
        elif path == "/api/tally/ledgers":
            kind = (qs.get("kind") or ["clockify"])[0]
            try:
                self._send_json(200, tis.get_ledger_summary(kind))
            except ValueError as e:
                self._send_json(400, {"error": str(e)})
            except Exception as e:
                traceback.print_exc()
                self._send_json(500, {"error": str(e)})
        elif path == "/api/tally/months":
            try:
                self._send_json(200, {"months": tis.list_available_months()})
            except Exception as e:
                traceback.print_exc()
                self._send_json(500, {"error": str(e)})
        elif path == "/api/tally/download-review":
            if os.path.exists(tis.LATEST_REVIEW_XLSX):
                with open(tis.LATEST_REVIEW_XLSX, "rb") as f:
                    data = f.read()
                fname = (qs.get("filename") or ["Tally_Clockify_Import.xlsx"])[0]
                self._send_file_bytes(
                    data,
                    fname,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            else:
                self._send_json(404, {"error": "No review Excel generated yet."})
        else:
            if not self._is_safe_static_path(path):
                self._send_json(403, {"error": "Access denied."})
                return
            super().do_GET()

    def handle_tally_post(self, path: str):
        try:
            ctype = self.headers.get("Content-Type", "")
            body = self._read_request_body()
            fields, files = parse_multipart(ctype, body) if "multipart/form-data" in ctype else ({}, [])

            if path == "/api/tally/inspect-ledger":
                if not files:
                    return self._send_json(400, {"error": "No ledger file uploaded."})
                _, fname, raw = files[0]
                sheet = _first(fields, "sheet_name") or None
                return self._send_json(200, tis.inspect_ledger_file(raw, fname, sheet))

            if path == "/api/tally/import-ledger":
                if not files:
                    return self._send_json(400, {"error": "No ledger file uploaded."})
                _, fname, raw = files[0]
                res = tis.import_ledger_file(
                    raw,
                    fname,
                    kind=_first(fields, "kind", "clockify"),
                    sheet_name=_first(fields, "sheet_name") or None,
                    ledger_col=_first(fields, "ledger_col") or None,
                    alias_col=_first(fields, "alias_col") or None,
                    type_col=_first(fields, "type_col") or None,
                    no_header=_first(fields, "no_header", "false").lower() == "true",
                )
                return self._send_json(200, res)

            if path == "/api/tally/generate-excel":
                months = [m.strip() for m in fields.get("months", []) if m.strip()]
                if len(months) == 1 and "," in months[0]:
                    months = [m.strip() for m in months[0].split(",") if m.strip()]
                uploads = [(fn, data) for _, fn, data in files if fn]
                res = tis.build_review_excel(selected_months=months or None, uploaded_files=uploads or None)
                return self._send_json(200, res)

            if path == "/api/tally/check-excel":
                if files:
                    _, fname, raw = files[0]
                elif os.path.exists(tis.LATEST_REVIEW_XLSX):
                    fname = "latest_review.xlsx"
                    with open(tis.LATEST_REVIEW_XLSX, "rb") as f:
                        raw = f.read()
                else:
                    return self._send_json(400, {"error": "Upload an Excel file or generate a Stage 1 review Excel first."})
                return self._send_json(200, tis.check_excel_bytes(raw, fname))

            if path == "/api/tally/export-xml":
                if files:
                    _, _, raw = files[0]
                elif os.path.exists(tis.LATEST_REVIEW_XLSX):
                    with open(tis.LATEST_REVIEW_XLSX, "rb") as f:
                        raw = f.read()
                else:
                    return self._send_json(400, {"error": "Upload an Excel file or generate a Stage 1 review Excel first."})
                split_month = _first(fields, "split_by_month", "false").lower() == "true"
                company_name = _first(fields, "company_name", "").strip()
                allow_issues = _first(fields, "allow_issues", "false").lower() == "true"
                out_bytes, out_name, out_mime = tis.export_xml_from_excel(
                    raw,
                    split_by_month=split_month,
                    company_name=company_name,
                    allow_issues=allow_issues,
                )
                return self._send_file_bytes(out_bytes, out_name, out_mime)

            return self._send_json(404, {"error": f"Unknown endpoint: {path}"})
        except OverflowError as e:
            return self._send_json(413, {"error": str(e)})
        except Exception as e:
            traceback.print_exc()
            return self._send_json(400, {"error": str(e)})

    def handle_sync(self):
        try:
            print("\n--- Triggering Live Sync via Dashboard ---")
            import importlib
            import fetch_live_data
            importlib.reload(fetch_live_data)
            
            # Run the main sync routine
            fetch_live_data.main()
            
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            
            response = {"status": "success", "message": "Clockify sync finished successfully!"}
            self.wfile.write(json.dumps(response).encode("utf-8"))
            
        except Exception as e:
            print("Sync failed with error:")
            traceback.print_exc()
            
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            
            response = {"status": "error", "message": str(e)}
            self.wfile.write(json.dumps(response).encode("utf-8"))

def is_port_in_use(port: int) -> bool:
    """Check if a port is in use or connectable on 127.0.0.1."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        # Check if another service is actively listening on this port
        if s.connect_ex(("127.0.0.1", port)) == 0:
            return True
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port))
            return False
        except OSError:
            return True

def find_available_port(start_port: int = DEFAULT_PORT, max_attempts: int = 50) -> int:
    """Find the first available port starting from start_port."""
    for port in range(start_port, start_port + max_attempts):
        if not is_port_in_use(port):
            return port
    raise RuntimeError(f"No available port found between {start_port} and {start_port + max_attempts}")

def run():
    # Make sure we run in the directory of the server script
    os.chdir(os.path.dirname(os.path.abspath(__file__)))
    
    socketserver.TCPServer.allow_reuse_address = True
    
    port = find_available_port(DEFAULT_PORT)
    if port != DEFAULT_PORT:
        print(f"Notice: Port {DEFAULT_PORT} is in use by another application. Using port {port} instead.")

    pm_url = f"http://localhost:{port}/pm_project_dashboard.html"
    analytics_url = f"http://localhost:{port}/dashboard.html"
    user_intel_url = f"http://localhost:{port}/user_intelligence.html"
    tally_url = f"http://localhost:{port}/tally_import.html"

    class _DashboardServer(http.server.ThreadingHTTPServer):
        allow_reuse_address = True
        request_queue_size = 128

    with _DashboardServer(("127.0.0.1", port), DashboardHandler) as httpd:
        print(f"\n=======================================================")
        print(f"  Terranix Clockify Dashboard Server Running (Port {port})")
        print(f"  Analytics:         {analytics_url}")
        print(f"  PM Dashboard:      {pm_url}")
        print(f"  User Intelligence: {user_intel_url}")
        print(f"  Tally Import:      {tally_url}")
        print(f"=======================================================")
        
        # Automatically open all 3 dashboards in the default browser at the active port.
        try:
            webbrowser.open(analytics_url)
            webbrowser.open(pm_url)
            webbrowser.open(user_intel_url)
        except Exception:
            pass

        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nShutting down server.")
            sys.exit(0)

if __name__ == "__main__":
    run()
