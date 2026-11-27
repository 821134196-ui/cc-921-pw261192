"""负载生成与回放：开环泊松到达 + 混合请求比例 + JSONL trace。

开环（open-loop）含义：到达节奏由泊松过程决定，与系统处理快慢无关——
处理不过来时请求照样到达，于是能真实压出 503/排队/超时，而不是客户端
"发一个等一个"地自我节流（闭环压测会人为掩盖瓶颈）。
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import queue
import random
import sys
import threading
import time
from dataclasses import dataclass, asdict
from pathlib import Path

from .scenarios import Scenario, DEFAULT_RATES, DEFAULT_DURATION, DEFAULT_WARMUP

RUNS_DIR = Path(__file__).resolve().parent.parent / "runs"
WORKER_COUNT = 400          # 客户端线程上限（不是到达率，到达率由泊松过程决定）
WORK_QUEUE_SIZE = 2000
CLIENT_TIMEOUT = 6.0        # 须长于网关 handler_timeout(5s)，让 504 由服务端权威产生


@dataclass
class RequestRecord:
    req_id: int
    kind: str
    phase: str                  # warmup | measure
    scheduled_at: float         # 调度时间（相对压测起点的秒数）
    sched_miss_ms: float        # 实际发出 - 计划发出（客户端发不出去=开环过载信号）
    status: int                 # HTTP 状态码，0 表示连接/超时异常
    error: str | None
    reason: str | None          # 网关返回的拒绝原因（queue_full/queue_timeout/...）
    total_ms: float
    queue_ms: float             # X-GW-Queue：网关等待队列
    pool_ms: float              # X-GW-Pool：连接池等待（连接瓶颈信号）
    be_conn_ms: float           # X-BE-Conns：后端连接槽获取
    be_wait_ms: float           # X-BE-Wait：后端 worker 等待
    be_service_ms: float        # X-BE-Service：后端实际服务

    def to_jsonl(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)

    @staticmethod
    def from_jsonl(line: str) -> "RequestRecord":
        return RequestRecord(**json.loads(line))


class LoadGenerator:
    """单档负载：按固定到达率生成 duration+warmup 秒的混合请求。"""

    def __init__(
        self,
        gateway_host: str,
        gateway_port: int,
        scenario: Scenario,
        rate_rps: float,
        duration: float = DEFAULT_DURATION,
        warmup: float = DEFAULT_WARMUP,
        seed: int = 1,
        cooldown: float = 0.4,
    ):
        self.gateway_host = gateway_host
        self.gateway_port = gateway_port
        self.scenario = scenario
        self.rate = rate_rps
        self.duration = duration
        self.warmup = warmup
        self.seed = seed
        self.cooldown = cooldown
        self.records: list[RequestRecord] = []
        self.sched_drops = 0
        self._lock = threading.Lock()
        self._work_q: queue.Queue = queue.Queue(maxsize=WORK_QUEUE_SIZE)
        self._stop = threading.Event()
        self._workers: list[threading.Thread] = []
        self._tls = threading.local()

    # ---- 对外入口 ---------------------------------------------------------
    def run(self) -> list[RequestRecord]:
        self._start_workers()
        try:
            self._schedule()
            self._work_q.join()  # 等所有已接受的请求处理完
        finally:
            self._stop.set()
            for _ in self._workers:
                self._work_q.put(None)
            for t in self._workers:
                t.join(timeout=2.0)
        self._drain()
        return self.records

    # ---- 工作线程 ---------------------------------------------------------
    def _start_workers(self):
        n = min(WORKER_COUNT, max(8, int(self.rate * 1.5)))
        for i in range(n):
            t = threading.Thread(target=self._worker_loop, name=f"loadgen-{i}", daemon=True)
            t.start()
            self._workers.append(t)

    def _conn(self) -> http.client.HTTPConnection:
        conn = getattr(self._tls, "conn", None)
        if conn is None:
            conn = http.client.HTTPConnection(
                self.gateway_host, self.gateway_port, timeout=CLIENT_TIMEOUT
            )
            self._tls.conn = conn
        return conn

    def _worker_loop(self):
        while not self._stop.is_set():
            item = self._work_q.get()
            try:
                if item is None:
                    return
                req_id, kind, scheduled_at, phase = item
                self._do_request(req_id, kind, scheduled_at, phase)
            finally:
                self._work_q.task_done()

    def _do_request(self, req_id, kind, scheduled_at, phase):
        sent = time.perf_counter()
        sched_miss = max(0.0, (sent - scheduled_at) * 1000.0)
        status, error, reason, hdr = 0, None, None, {}
        t0 = time.perf_counter()
        try:
            conn = self._conn()
            try:
                conn.request("GET", f"/serve?type={kind}")
                resp = conn.getresponse()
                resp.read()
                status = resp.status
                reason = resp.getheader("X-Reason")
                hdr = {
                    "X-GW-Queue": resp.getheader("X-GW-Queue"),
                    "X-GW-Pool": resp.getheader("X-GW-Pool"),
                    "X-BE-Conns": resp.getheader("X-BE-Conns"),
                    "X-BE-Wait": resp.getheader("X-BE-Wait"),
                    "X-BE-Service": resp.getheader("X-BE-Service"),
                }
            except Exception:
                # keep-alive 连接失效：丢弃重连一次
                try:
                    self._tls.conn.close()
                except Exception:
                    pass
                self._tls.conn = None
                conn = self._conn()
                conn.request("GET", f"/serve?type={kind}")
                resp = conn.getresponse()
                resp.read()
                status = resp.status
                hdr = {
                    "X-GW-Queue": resp.getheader("X-GW-Queue"),
                    "X-GW-Pool": resp.getheader("X-GW-Pool"),
                    "X-BE-Conns": resp.getheader("X-BE-Conns"),
                    "X-BE-Wait": resp.getheader("X-BE-Wait"),
                    "X-BE-Service": resp.getheader("X-BE-Service"),
                }
        except Exception as exc:
            error = repr(exc)
            try:
                self._tls.conn = None
            except Exception:
                pass
        total_ms = (time.perf_counter() - t0) * 1000.0

        def f(name):
            v = hdr.get(name)
            try:
                return float(v) if v is not None else 0.0
            except ValueError:
                return 0.0

        rec = RequestRecord(
            req_id=req_id,
            kind=kind,
            phase=phase,
            scheduled_at=round(scheduled_at - self._origin, 4),
            sched_miss_ms=round(sched_miss, 2),
            status=status,
            error=error,
            reason=reason,
            total_ms=round(total_ms, 2),
            queue_ms=round(f("X-GW-Queue"), 2),
            pool_ms=round(f("X-GW-Pool"), 2),
            be_conn_ms=round(f("X-BE-Conns"), 2),
            be_wait_ms=round(f("X-BE-Wait"), 2),
            be_service_ms=round(f("X-BE-Service"), 2),
        )
        with self._lock:
            self.records.append(rec)

    # ---- 开环调度 ---------------------------------------------------------
    def _schedule(self):
        rng = random.Random(self.seed)
        origin = time.perf_counter()
        self._origin = origin
        warmup_end = origin + self.warmup
        end = warmup_end + self.duration
        next_t = origin
        req_id = 0
        while True:
            next_t += rng.expovariate(self.rate)
            if next_t >= end:
                break
            delay = next_t - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            kind = "interactive" if rng.random() < self.scenario.p_interactive else "batch"
            phase = "warmup" if next_t < warmup_end else "measure"
            req_id += 1
            try:
                self._work_q.put_nowait((req_id, kind, next_t, phase))
            except queue.Full:
                # 客户端线程都被占住、新请求无法按时发出：开环系统的过载证据
                self.sched_drops += 1

    def _drain(self):
        """让后端把队列里残留的请求处理完，避免污染下一档。"""
        deadline = time.perf_counter() + 2.0
        while time.perf_counter() < deadline:
            try:
                conn = http.client.HTTPConnection(
                    self.gateway_host, self.gateway_port, timeout=1.0
                )
                conn.request("GET", "/stats")
                stats = json.loads(conn.getresponse().read().decode())
                if stats["queue_depth"] == 0 and stats["pool"]["active"] == 0:
                    return
            except Exception:
                return
            time.sleep(0.05)


# ---- 逐级预算扫描 ----------------------------------------------------------

def run_sweep(
    gateway_host: str,
    gateway_port: int,
    scenario: Scenario,
    rates: list[float] | None = None,
    duration: float = DEFAULT_DURATION,
    warmup: float = DEFAULT_WARMUP,
    seed: int = 1,
    progress_cb=None,
) -> dict:
    """对每个到达率档位跑一轮，返回原始记录与汇总（汇总在 analysis 里算）。"""
    rates = rates or DEFAULT_RATES
    levels = []
    all_records: list[RequestRecord] = []
    for idx, rate in enumerate(rates):
        gen = LoadGenerator(
            gateway_host, gateway_port, scenario, rate,
            duration=duration, warmup=warmup, seed=seed * 1000 + idx,
        )
        records = gen.run()
        levels.append({
            "rate": rate,
            "sched_drops": gen.sched_drops,
            "records": records,
        })
        all_records.extend(records)
        if progress_cb:
            progress_cb(idx + 1, len(rates), rate)
    return {
        "scenario": scenario.key,
        "rates": list(rates),
        "duration": duration,
        "warmup": warmup,
        "seed": seed,
        "levels": levels,
        "all_records": all_records,
    }


def save_trace(records: list[RequestRecord], path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for r in records:
            fh.write(r.to_jsonl() + "\n")
    return path


def replay_trace(
    trace_path: str | Path,
    gateway_host: str,
    gateway_port: int,
    rate_scale: float = 1.0,
) -> list[RequestRecord]:
    """按录制 trace 的相对时间戳回放；rate_scale>1 表示压缩时间、提高到达率。"""
    trace = [RequestRecord.from_jsonl(line) for line in Path(trace_path).read_text(
        encoding="utf-8").splitlines() if line.strip()]
    if not trace:
        return []
    work_q: queue.Queue = queue.Queue(maxsize=WORK_QUEUE_SIZE)
    out: list[RequestRecord] = []
    lock = threading.Lock()
    stop = threading.Event()
    tls = threading.local()

    def worker():
        while not stop.is_set():
            item = work_q.get()
            try:
                if item is None:
                    return
                req_id, kind, scheduled_at = item
                sent = time.perf_counter()
                miss = max(0.0, (sent - scheduled_at) * 1000.0)
                status, error, hdr = 0, None, {}
                t0 = time.perf_counter()
                try:
                    conn = getattr(tls, "conn", None) or http.client.HTTPConnection(
                        gateway_host, gateway_port, timeout=CLIENT_TIMEOUT)
                    tls.conn = conn
                    conn.request("GET", f"/serve?type={kind}")
                    resp = conn.getresponse()
                    resp.read()
                    status = resp.status
                    hdr = {k: resp.getheader(k) for k in (
                        "X-GW-Queue", "X-GW-Pool", "X-BE-Conns",
                        "X-BE-Wait", "X-BE-Service")}
                except Exception as exc:
                    error = repr(exc)
                total_ms = (time.perf_counter() - t0) * 1000.0

                def f(name):
                    try:
                        return float(hdr.get(name)) or 0.0
                    except (TypeError, ValueError):
                        return 0.0

                with lock:
                    out.append(RequestRecord(
                        req_id=req_id, kind=kind, phase="replay",
                        scheduled_at=round(sent, 4), sched_miss_ms=round(miss, 2),
                        status=status, error=error, reason=None,
                        total_ms=round(total_ms, 2),
                        queue_ms=round(f("X-GW-Queue"), 2),
                        pool_ms=round(f("X-GW-Pool"), 2),
                        be_conn_ms=round(f("X-BE-Conns"), 2),
                        be_wait_ms=round(f("X-BE-Wait"), 2),
                        be_service_ms=round(f("X-BE-Service"), 2),
                    ))
            finally:
                work_q.task_done()

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(64)]
    for t in threads:
        t.start()
    origin = time.perf_counter()
    base = trace[0].scheduled_at
    for r in trace:
        at = origin + (r.scheduled_at - base) / rate_scale
        delay = at - time.perf_counter()
        if delay > 0:
            time.sleep(delay)
        work_q.put((r.req_id, r.kind, at))
    work_q.join()
    stop.set()
    for _ in threads:
        work_q.put(None)
    return out


# ---- CLI -------------------------------------------------------------------

def _main(argv=None):
    parser = argparse.ArgumentParser(description="双层服务负载回放工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sweep = sub.add_parser("sweep", help="逐级预算扫描")
    p_sweep.add_argument("--scenario", default="mixed")
    p_sweep.add_argument("--gateway", default=None, help="host:port，缺省自动拉起本地栈")
    p_sweep.add_argument("--rates", default=None,
                         help="逗号分隔的到达率档位，如 10,20,40,80；缺省用场景默认网格")
    p_sweep.add_argument("--duration", type=float, default=DEFAULT_DURATION)
    p_sweep.add_argument("--warmup", type=float, default=DEFAULT_WARMUP)
    p_sweep.add_argument("--seed", type=int, default=1)
    p_sweep.add_argument("--save-trace", default=None)

    p_replay = sub.add_parser("replay", help="回放 trace 文件")
    p_replay.add_argument("trace")
    p_replay.add_argument("--gateway", required=True)
    p_replay.add_argument("--scale", type=float, default=1.0)

    args = parser.parse_args(argv)

    if args.cmd == "sweep":
        from .scenarios import get_scenario
        from .analysis import summarize_sweep
        scenario = get_scenario(args.scenario)
        rates = [float(x) for x in args.rates.split(",")] if args.rates else None
        if args.gateway:
            host, port = args.gateway.split(":")
            port = int(port)
            stack = None
        else:
            from .demo_stack import DemoStack
            stack = DemoStack(scenario)
            host, port = "127.0.0.1", stack.start()
        try:
            result = run_sweep(
                host, port, scenario,
                rates=rates,
                duration=args.duration, warmup=args.warmup, seed=args.seed,
                progress_cb=lambda i, n, r: print(
                    f"  [{i}/{n}] {r} rps 完成", file=sys.stderr),
            )
            summary = summarize_sweep(result)
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            if args.save_trace:
                save_trace(result["all_records"], args.save_trace)
        finally:
            if stack:
                stack.stop()

    elif args.cmd == "replay":
        host, port = args.gateway.split(":")
        recs = replay_trace(args.trace, host, int(port), args.scale)
        print(f"回放 {len(recs)} 个请求，平均延迟 "
              f"{sum(r.total_ms for r in recs) / max(1, len(recs)):.1f}ms")


if __name__ == "__main__":
    _main()
