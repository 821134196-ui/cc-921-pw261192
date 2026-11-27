"""Web 控制台：静态页面 + 扫描作业管理 + 结果存储 API。"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from .analysis import summarize_sweep
from .demo_stack import DemoStack
from .loadgen import run_sweep, save_trace, RUNS_DIR
from .scenarios import SCENARIOS, get_scenario, DEFAULT_RATES, DEFAULT_DURATION, DEFAULT_WARMUP

WEB_DIR = Path(__file__).resolve().parent / "web"

_MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
}


class JobManager:
    """同一时刻只允许一个扫描作业。"""

    def __init__(self, stack: DemoStack):
        self.stack = stack
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None
        self.state = "idle"
        self.progress = {"done": 0, "total": 0, "rate": None}
        self.current_scenario = stack.scenario.key
        self.message = ""
        self.started_at = None
        self.finished_at = None
        self.results: dict[str, dict] = {}   # scenario -> 最近一次 summary
        self.trace_paths: dict[str, str] = {}

    def start_sweep(self, params: dict) -> tuple[bool, str]:
        with self.lock:
            if self.state == "running":
                return False, "已有扫描在运行"
            scenario_key = params.get("scenario") or self.current_scenario
            try:
                scenario = get_scenario(scenario_key)
            except KeyError as exc:
                return False, str(exc)
            rates = params.get("rates") or DEFAULT_RATES
            duration = float(params.get("duration", DEFAULT_DURATION))
            warmup = float(params.get("warmup", DEFAULT_WARMUP))
            seed = int(params.get("seed", 1))
            save = bool(params.get("save_trace", True))

            # 先切场景（同步完成后再开扫描线程，避免并发改栈）
            if scenario_key != self.current_scenario:
                self.stack.reconfigure(scenario)
                self.current_scenario = scenario_key

            self.state = "running"
            self.message = ""
            self.progress = {"done": 0, "total": len(rates), "rate": None}
            self.started_at = time.time()
            self.finished_at = None
            self.thread = threading.Thread(
                target=self._run,
                args=(scenario, rates, duration, warmup, seed, save),
                name="sweep-job", daemon=True,
            )
            self.thread.start()
            return True, "扫描已启动"

    def _run(self, scenario, rates, duration, warmup, seed, save):
        try:
            result = run_sweep(
                self.stack.host, self.stack.gateway_port, scenario,
                rates=rates, duration=duration, warmup=warmup, seed=seed,
                progress_cb=self._on_progress,
            )
            result["_scenario_obj"] = scenario
            summary = summarize_sweep(result)
            if save:
                ts = time.strftime("%Y%m%d-%H%M%S")
                trace_path = RUNS_DIR / f"{scenario.key}-{ts}.jsonl"
                save_trace(result["all_records"], trace_path)
                self.trace_paths[scenario.key] = str(trace_path)
                (RUNS_DIR / f"{scenario.key}-{ts}.summary.json").write_text(
                    json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
                )
            with self.lock:
                self.results[scenario.key] = summary
                self.state = "done"
                self.finished_at = time.time()
        except Exception as exc:  # pragma: no cover - 防御性
            with self.lock:
                self.state = "error"
                self.message = repr(exc)
                self.finished_at = time.time()

    def _on_progress(self, done, total, rate):
        with self.lock:
            self.progress = {"done": done, "total": total, "rate": rate}

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "state": self.state,
                "progress": dict(self.progress),
                "scenario": self.current_scenario,
                "message": self.message,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "elapsed_ms": round(
                    ((self.finished_at or time.time()) - (self.started_at or time.time())) * 1000
                ) if self.started_at else 0,
            }


def create_control_server(stack: DemoStack, host: str = "127.0.0.1", port: int = 8090):
    jobs = JobManager(stack)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        # ---- 工具 ---------------------------------------------------------
        def _send(self, status, payload, content_type="application/json; charset=utf-8"):
            if isinstance(payload, (dict, list)):
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            else:
                data = payload if isinstance(payload, bytes) else str(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length", 0))
            if not length:
                return {}
            raw = self.rfile.read(length)
            try:
                return json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                return {}

        # ---- GET ----------------------------------------------------------
        def do_GET(self):
            path = urlparse(self.path).path
            if path == "/api/scenarios":
                self._send(200, [
                    {
                        "key": s.key, "title": s.title, "desc": s.desc,
                        "p_interactive": s.p_interactive,
                        "backend_workers": s.backend_workers,
                        "backend_connections": s.backend_connections,
                        "gateway_queue": s.gateway_queue,
                        "interactive_ms": s.interactive_ms,
                        "batch_ms": s.batch_ms,
                    }
                    for s in SCENARIOS.values()
                ])
            elif path == "/api/config":
                s = get_scenario(jobs.current_scenario)
                self._send(200, {"current": s.key, "scenario": _scenario_payload(s)})
            elif path == "/api/job":
                self._send(200, jobs.snapshot())
            elif path == "/api/results":
                self._send(200, {
                    key: _public_summary(summary)
                    for key, summary in jobs.results.items()
                })
            elif path.startswith("/api/results/"):
                key = path.rsplit("/", 1)[-1]
                summary = jobs.results.get(key)
                if summary is None:
                    self._send(404, {"error": f"场景 {key} 还没有扫描结果"})
                else:
                    self._send(200, _public_summary(summary))
            elif path == "/api/stats":
                self._send(200, {
                    "gateway": stack.gateway._stats() if stack.gateway else None,
                    "backend_inflight": stack.backend.inflight if stack.backend else None,
                })
            elif path == "/" or path == "/index.html":
                self._serve_static("index.html")
            else:
                self._serve_static(path.lstrip("/"))

        def _serve_static(self, rel: str):
            # 防目录穿越
            target = (WEB_DIR / rel).resolve()
            if WEB_DIR not in target.parents or not target.is_file():
                self._send(404, {"error": "not found"})
                return
            self._send(200, target.read_bytes(),
                       _MIME.get(target.suffix, "application/octet-stream"))

        # ---- POST ---------------------------------------------------------
        def do_POST(self):
            path = urlparse(self.path).path
            body = self._read_json()
            if path == "/api/config":
                key = body.get("scenario")
                try:
                    scenario = get_scenario(key)
                except KeyError as exc:
                    self._send(400, {"error": str(exc)})
                    return
                info = stack.reconfigure(scenario)
                jobs.current_scenario = key
                self._send(200, {"ok": True, "current": key, "reconfigure": info,
                                 "scenario": _scenario_payload(scenario)})
            elif path == "/api/sweep":
                ok, msg = jobs.start_sweep(body)
                self._send(202 if ok else 409, {"ok": ok, "message": msg,
                                                 "job": jobs.snapshot()})
            else:
                self._send(404, {"error": "not found"})

    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.daemon_threads = True
    return httpd


def _scenario_payload(s) -> dict:
    from .scenarios import mean_service_ms, naive_capacity, analytic_capacity
    return {
        "key": s.key, "title": s.title, "desc": s.desc,
        "p_interactive": s.p_interactive,
        "backend_workers": s.backend_workers,
        "backend_connections": s.backend_connections,
        "gateway_queue": s.gateway_queue,
        "interactive_ms": s.interactive_ms,
        "batch_ms": s.batch_ms,
        "mean_service_ms": round(mean_service_ms(s), 1),
        "naive": naive_capacity(s),
        "analytic": analytic_capacity(s),
    }


def _public_summary(summary: dict) -> dict:
    """summary 已全是 JSON 友好类型，直接返回（保留完整 levels 供画图）。"""
    return summary
