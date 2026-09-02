import os
import sys
import json
import http.server
import socketserver
import traceback

PORT = 8000

class DashboardHandler(http.server.SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        super().end_headers()

    def do_POST(self):
        if self.path == "/api/sync":
            self.handle_sync()
        else:
            self.send_error(404, "Not Found")
            
    def do_GET(self):
        # Allow GET requests to /api/sync as fallback/easy trigger
        if self.path == "/api/sync":
            self.handle_sync()
        else:
            super().do_GET()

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
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            
            response = {"status": "success", "message": "Clockify sync finished successfully!"}
            self.wfile.write(json.dumps(response).encode("utf-8"))
            
        except Exception as e:
            print("Sync failed with error:")
            traceback.print_exc()
            
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            
            response = {"status": "error", "message": str(e)}
            self.wfile.write(json.dumps(response).encode("utf-8"))

def run():
    # Make sure we run in the directory of the server script
    os.chdir(os.path.dirname(os.path.abspath(__file__)))
    
    # Configure socket reuse to prevent port busy errors on restart
    socketserver.TCPServer.allow_reuse_address = True
    
    port = PORT
    while True:
        try:
            with socketserver.TCPServer(("", port), DashboardHandler) as httpd:
                print(f"\n=======================================================")
                print(f"  Terranix Clockify Dashboard Server Running")
                print(f"  PM Dashboard:  http://localhost:{port}/pm_project_dashboard.html")
                print(f"  Analytics:     http://localhost:{port}/dashboard.html")
                print(f"=======================================================")
                try:
                    httpd.serve_forever()
                except KeyboardInterrupt:
                    print("\nShutting down server.")
                    sys.exit(0)
                break
        except OSError as e:
            if e.errno == 48:  # Address already in use
                print(f"Port {port} is in use, trying {port + 1}...")
                port += 1
            else:
                raise

if __name__ == "__main__":
    run()
