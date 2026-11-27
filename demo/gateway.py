"""网关层（顶层）：有界等待队列 + 分发线程池 + 后端连接池。

请求路径：
  客户端 → 网关 HTTP 线程 → 放入有界队列（满则立刻 503）
         → 分发线程取出（排队超时则 504）→ 从连接池取连接（池满等待）
         → 调用后端 /serve → 逐层计时头透传回来。

连接池容量刻意等于后端连接信号量：池等待时间就是"连接瓶颈"的可观测信号。
"""
from __future__ import annotations

import http.client
import json
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs


class QueueFull(Exception):
    """等待队列已满，直接拒绝（503）。"""


class BufferClosed(Exception):
    pass


class BoundedBuffer:
    """支持动态调容量的有界缓冲区（等待队列）。"""

    def __init__(self, capacity: int):
        self._cv = threading.Condition()
        self._items: deque = deque()
        self._capacity = capacity
        self._closed = False

    def put_nowait(self, item):
        with self._cv:
            if self._closed:
                raise BufferClosed()
            if len(self._items) >= self._capacity:
                raise QueueFull()
            self._items.append(item)
            self._cv.notify()

    def get(self, timeout: float | None = None):
        with self._cv:
            deadline = None if timeout is None else time.perf_counter() + timeout
            while not self._items:
                if self._closed:
                    raise BufferClosed()
                remaining = None if deadline is None else deadline - time.perf_counter()
                if remaining is not None and remaining <= 0:
                    raise TimeoutError()
                self._cv.wait(remaining)
            return self._items.popleft()

    def resize(self, capacity: int):
        with self._cv:
            self._capacity = capacity
            self._cv.notify_all()  # 唤醒等待者重新判定

    def qsize(self) -> int:
        with self._cv:
            return len(self._items)

    def capacity(self) -> int:
        with self._cv:
            return self._capacity

    def close(self):
        with self._cv:
            self._closed = True
            self._cv.notify_all()


class Job:
    """一次网关请求的"期票"：HTTP 线程等待，分发线程兑现。"""

    __slots__ = ("kind", "enqueued", "started", "event", "result", "cancelled")

    def __init__(self, kind: str):
        self.kind = kind
        self.enqueued = time.perf_counter()
        self.started: float | None = None
        self.event = threading.Event()
        self.result: dict | None = None
        self.cancelled = False

    def set_result(self, result: dict):
        self.result = result
        self.event.set()

    def age(self) -> float:
        return time.perf_counter() - self.enqueued


class ConnectionPool:
    """到后端的 keep-alive 连接池，容量 = 后端连接信号量。"""

    def __init__(self, size: int, host: str, port: int):
        self.size = size
        self.host = host
        self.port = port
        self._cv = threading.Condition()
        self._idle: deque[http.client.HTTPConnection] = deque()
        self._active = 0
        self._closed = False

    def acquire(self, timeout: float) -> http.client.HTTPConnection:
        with self._cv:
            deadline = time.perf_counter() + timeout
            while self._active >= self.size and not self._closed:
                remaining = deadline - time.perf_counter()
                if remaining <= 0:
                    raise TimeoutError("连接池等待超时")
                self._cv.wait(remaining)
            if self._closed:
                raise BufferClosed()
            self._active += 1
            if self._idle:
                return self._idle.popleft()
        return http.client.HTTPConnection(self.host, self.port, timeout=3.0)

    def release(self, conn: http.client.HTTPConnection, broken: bool = False):
        with self._cv:
            self._active -= 1
            if broken or self._closed:
                try:
                    conn.close()
                except Exception:
                    pass
            else:
                self._idle.append(conn)
            self._cv.notify()

    def stats(self) -> dict:
        with self._cv:
            return {
                "size": self.size,
                "active": self._active,
                "idle": len(self._idle),
            }

    def close(self):
        with self._cv:
            self._closed = True
            conns = list(self._idle)
            self._idle.clear()
            self._cv.notify_all()
        for c in conns:
            try:
                c.close()
            except Exception:
                pass


class GatewayServer:
    def __init__(
        self,
        scenario,
        backend_host: str,
        backend_port: int,
        host: str = "127.0.0.1",
        port: int = 0,
        queue_timeout: float = 1.2,
        handler_timeout: float = 5.0,
    ):
        self.scenario = scenario
        self.backend_host = backend_host
        self.backend_port = backend_port
        self.host = host
        self.port = port
        self.queue_timeout = queue_timeout
        self.handler_timeout = handler_timeout
        self._lock = threading.RLock()
        self.buffer = BoundedBuffer(scenario.gateway_queue)
        self.pool = ConnectionPool(
            scenario.backend_connections, backend_host, backend_port
        )
        self._dispatchers: list[threading.Thread] = []
        self._inflight = 0
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # ---- 生命周期 ---------------------------------------------------------
    def start(self) -> int:
        gw = self
        for i in range(max(64, self.scenario.gateway_dispatchers)):
            t = threading.Thread(
                target=self._dispatcher_loop, name=f"gw-dispatch-{i}", daemon=True
            )
            t.start()
            self._dispatchers.append(t)

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                parsed = urlparse(self.path)
                if parsed.path == "/health":
                    self._send_json(200, {"ok": True})
                    return
                if parsed.path == "/stats":
                    self._send_json(200, gw._stats())
                    return
                if parsed.path != "/serve":
                    self._send_json(404, {"error": "not found"})
                    return
                kind = parse_qs(parsed.query).get("type", ["interactive"])[0]
                if kind not in ("interactive", "batch"):
                    self._send_json(400, {"error": "type 必须是 interactive 或 batch"})
                    return
                gw._inflight_inc()
                try:
                    result = gw._admit(kind)
                finally:
                    gw._inflight_dec()
                self._send_json(
                    result["status"],
                    result["body"],
                    extra_headers=result.get("headers"),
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
                    # 客户端因自身超时已断开，响应无人接收，静默关闭连接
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
            target=self._httpd.serve_forever, name="gateway-http", daemon=True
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
        self.buffer.close()
        self.pool.close()

    def reconfigure(self, scenario):
        """切换场景：换队列容量与连接池，在途请求继续走完。"""
        with self._lock:
            old_pool = self.pool
            self.scenario = scenario
            self.buffer.resize(scenario.gateway_queue)
            self.pool = ConnectionPool(
                scenario.backend_connections, self.backend_host, self.backend_port
            )
            old_pool.close()

    # ---- 计数 -------------------------------------------------------------
    def _inflight_inc(self):
        with self._lock:
            self._inflight += 1

    def _inflight_dec(self):
        with self._lock:
            self._inflight -= 1

    def _stats(self) -> dict:
        with self._lock:
            return {
                "queue_depth": self.buffer.qsize(),
                "queue_capacity": self.buffer.capacity(),
                "pool": self.pool.stats(),
                "inflight": self._inflight,
            }

    # ---- 入口：入队 + 等待结果 -------------------------------------------
    def _admit(self, kind: str) -> dict:
        job = Job(kind)
        try:
            self.buffer.put_nowait(job)
        except QueueFull:
            return {
                "status": 503,
                "body": {"error": "gateway queue full", "reason": "queue_full"},
                "headers": {"X-GW-Queue": "0.000"},
            }
        if not job.event.wait(self.handler_timeout):
            job.cancelled = True
            return {
                "status": 504,
                "body": {"error": "gateway handler timeout", "reason": "handler_timeout"},
            }
        return job.result

    # ---- 分发线程主循环 ----------------------------------------------------
    def _dispatcher_loop(self):
        while True:
            try:
                job = self.buffer.get(timeout=0.5)
            except BufferClosed:
                return
            except TimeoutError:
                continue
            if job.cancelled:
                continue
            # 排队超时判定：在队列里等太久的请求直接 504
            if job.age() > self.queue_timeout:
                job.set_result(
                    {
                        "status": 504,
                        "body": {
                            "error": "queued too long",
                            "reason": "queue_timeout",
                            "waited_ms": round(job.age() * 1000, 1),
                        },
                        "headers": {"X-GW-Queue": f"{job.age() * 1000:.3f}"},
                    }
                )
                continue
            job.started = time.perf_counter()
            queue_ms = (job.started - job.enqueued) * 1000.0
            pool = self.pool  # reconfigure 可能换池，每次循环重新取
            t_pool = time.perf_counter()
            try:
                conn = pool.acquire(timeout=self.handler_timeout)
            except TimeoutError:
                job.set_result(
                    {
                        "status": 504,
                        "body": {
                            "error": "backend connection pool exhausted",
                            "reason": "pool_timeout",
                        },
                        "headers": {"X-GW-Queue": f"{queue_ms:.3f}"},
                    }
                )
                continue
            except BufferClosed:
                job.set_result(
                    {
                        "status": 503,
                        "body": {"error": "gateway reconfiguring", "reason": "reconfig"},
                    }
                )
                continue
            pool_ms = (time.perf_counter() - t_pool) * 1000.0
            result = self._call_backend(conn, pool, job.kind, queue_ms, pool_ms)
            if not job.cancelled:
                job.set_result(result)

    def _call_backend(self, conn, pool, kind, queue_ms, pool_ms) -> dict:
        broken = False
        try:
            try:
                conn.request("GET", f"/serve?type={kind}")
                resp = conn.getresponse()
                body = resp.read()
            except Exception:
                # 连接可能已被后端关闭，换一条新连接重试一次
                broken = True
                pool.release(conn, broken=True)
                conn = http.client.HTTPConnection(
                    self.backend_host, self.backend_port, timeout=3.0
                )
                conn.request("GET", f"/serve?type={kind}")
                resp = conn.getresponse()
                body = resp.read()
            be_headers = {
                "X-GW-Queue": f"{queue_ms:.3f}",
                "X-GW-Pool": f"{pool_ms:.3f}",
                "X-BE-Conns": resp.getheader("X-BE-Conns", "0"),
                "X-BE-Wait": resp.getheader("X-BE-Wait", "0"),
                "X-BE-Service": resp.getheader("X-BE-Service", "0"),
                "X-Backend-Status": str(resp.status),
            }
            try:
                payload = json.loads(body.decode("utf-8"))
            except json.JSONDecodeError:
                payload = {"raw": body[:200].decode("utf-8", "replace")}
            return {"status": resp.status, "body": payload, "headers": be_headers}
        except Exception as exc:
            return {
                "status": 502,
                "body": {"error": f"upstream error: {exc!r}", "reason": "upstream_error"},
                "headers": {
                    "X-GW-Queue": f"{queue_ms:.3f}",
                    "X-GW-Pool": f"{pool_ms:.3f}",
                },
            }
        finally:
            try:
                pool.release(conn, broken=broken)
            except Exception:
                pass
