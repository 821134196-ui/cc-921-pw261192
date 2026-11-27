"""后端层（下游）：带连接与处理双重并发限制的 HTTP 服务。

两个信号量模拟真实下游的两层约束：
  conn_sem —— 后端只接受最多 C 个并发连接（连接池/线程槽）；
  work_sem —— 真正同时执行业务逻辑的 worker 只有 W 个。
连接拿到但 worker 不够时，请求会占着连接等待——这正是连接型瓶颈的来源。
"""
from __future__ import annotations

import json
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs


class BackendServer:
    def __init__(self, scenario, host: str = "127.0.0.1", port: int = 0, seed: int = 7):
        self.scenario = scenario
        self.host = host
        self.port = port
        self._rng = random.Random(seed)
        self._rng_lock = threading.Lock()
        self.conn_sem = threading.BoundedSemaphore(scenario.backend_connections)
        self.work_sem = threading.BoundedSemaphore(scenario.backend_workers)
        self.inflight = 0
        self._inflight_lock = threading.Lock()
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # ---- 生命周期 ---------------------------------------------------------
    def start(self) -> int:
        backend = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # 静默默认访问日志
                pass

            def do_GET(self):
                parsed = urlparse(self.path)
                if parsed.path == "/health":
                    self._send_json(200, {"ok": True})
                    return
                if parsed.path != "/serve":
                    self._send_json(404, {"error": "not found"})
                    return
                qs = parse_qs(parsed.query)
                kind = (qs.get("type", ["interactive"])[0])
                if kind not in ("interactive", "batch"):
                    self._send_json(400, {"error": "type 必须是 interactive 或 batch"})
                    return
                try:
                    result = backend._handle(kind)
                except Exception as exc:  # pragma: no cover - 防御性
                    self._send_json(500, {"error": f"backend crash: {exc!r}"})
                    return
                self._send_json(
                    200,
                    result["body"],
                    extra_headers=result["headers"],
                )

            def _send_json(self, status, payload, extra_headers=None):
                data = json.dumps(payload).encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(data)))
                    for k, v in (extra_headers or {}).items():
                        self.send_header(k, v)
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    # 客户端已超时断开，丢弃响应即可（压测中的正常现象）
                    self.close_connection = True

        self._httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        self._httpd.daemon_threads = True

        def _handle_error(request, client_address):
            import sys
            exc = sys.exc_info()[1]
            if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
                return  # 压测客户端超时断连，属预期流量，不打堆栈
            ThreadingHTTPServer.handle_error(self._httpd, request, client_address)

        self._httpd.handle_error = _handle_error
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, name="backend-http", daemon=True
        )
        self._thread.start()
        return self.port

    def stop(self):
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            if self._thread is not None:
                self._thread.join(timeout=2.0)
            self._httpd = None

    # ---- 请求处理 ---------------------------------------------------------
    def _service_time(self, kind: str) -> float:
        base = self.scenario.interactive_ms if kind == "interactive" else self.scenario.batch_ms
        with self._rng_lock:
            factor = 1.0 + self._rng.uniform(-self.scenario.jitter, self.scenario.jitter)
        return base * factor / 1000.0

    def _handle(self, kind: str) -> dict:
        t0 = time.perf_counter()
        # 第一层：获取连接槽（连接数限制）
        self.conn_sem.acquire()
        t_conn = time.perf_counter()
        try:
            with self._inflight_lock:
                self.inflight += 1
            # 第二层：获取 worker 槽（处理能力限制），期间连接一直被占着
            self.work_sem.acquire()
            t_work = time.perf_counter()
            try:
                st = self._service_time(kind)
                time.sleep(st)
            finally:
                self.work_sem.release()
            t_done = time.perf_counter()
            with self._inflight_lock:
                inflight = self.inflight
        finally:
            with self._inflight_lock:
                self.inflight -= 1
            self.conn_sem.release()
        return {
            "body": {
                "ok": True,
                "kind": kind,
                "inflight_after": inflight,
            },
            "headers": {
                # 所有计时头单位毫秒，便于跨层拼接延迟分解
                "X-BE-Conns": f"{(t_conn - t0) * 1000:.3f}",
                "X-BE-Wait": f"{(t_work - t_conn) * 1000:.3f}",
                "X-BE-Service": f"{(t_done - t_work) * 1000:.3f}",
            },
        }
