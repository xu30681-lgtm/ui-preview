#!/usr/bin/env python3
"""dell 侧中继：Hermes/Muse 放入工具调用，扩展后台轮询取走并回结果。仅 Tailscale 私网 + token。"""
import json, os, threading, time, uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
TOKEN = os.environ.get("RELAY_TOKEN", "")
queue, results, lock = [], {}, threading.Lock()
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _ok(self, obj):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def _auth(self): return TOKEN and self.headers.get("X-Token") == TOKEN
    def do_GET(self):
        if not self._auth(): return self.send_error(401)
        if self.path == "/next":
            deadline = time.time() + 25
            while time.time() < deadline:
                with lock:
                    if queue: return self._ok(queue.pop(0))
                time.sleep(0.5)
            self._ok({})
        elif self.path.startswith("/result/"):
            cid = self.path.split("/", 2)[2]
            with lock: self._ok(results.pop(cid, {}))
        else: self.send_error(404)
    def do_POST(self):
        if not self._auth(): return self.send_error(401)
        data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if self.path == "/call":
            cid = uuid.uuid4().hex[:12]
            with lock: queue.append({"id": cid, "tool": data.get("tool"), "args": data.get("args", {})})
            self._ok({"id": cid})
        elif self.path == "/result":
            with lock: results[data.get("id")] = data.get("result")
            self._ok({"ok": True})
        else: self.send_error(404)
if __name__ == "__main__":
    HTTPServer(("0.0.0.0", 18765), H).serve_forever()
