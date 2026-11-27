"""端到端测试：真实启动双层栈，发真实 HTTP 请求验证限流、拒绝与拐点。"""
import http.client
import json
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

from demo.analysis import summarize_sweep, percentile
from demo.demo_stack import DemoStack
from demo.loadgen import run_sweep
from demo.scenarios import get_scenario, with_overrides, naive_capacity, analytic_capacity


def get_json(host, port, path):
    conn = http.client.HTTPConnection(host, port, timeout=5)
    conn.request("GET", path)
    resp = conn.getresponse()
    body = json.loads(resp.read().decode())
    return resp.status, body, {k: resp.getheader(k) for k in (
        "X-GW-Queue", "X-GW-Pool", "X-BE-Conns", "X-BE-Wait", "X-BE-Service")}


class TestTwoTierStack(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scenario = get_scenario("interactive_heavy")
        cls.stack = DemoStack(cls.scenario)
        cls.gw_port = cls.stack.start()
        cls.host = "127.0.0.1"

    @classmethod
    def tearDownClass(cls):
        cls.stack.stop()

    def test_health_and_timing_headers(self):
        status, body, hdr = get_json(self.host, self.gw_port, "/serve?type=interactive")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        for h in ("X-GW-Queue", "X-GW-Pool", "X-BE-Conns", "X-BE-Wait", "X-BE-Service"):
            self.assertIsNotNone(hdr[h], f"缺少计时头 {h}")
            self.assertGreaterEqual(float(hdr[h]), 0.0)

    def test_backend_worker_limit_serializes_batch(self):
        """4 个 worker、每个 batch ~220ms：8 个并发 batch 至少要两轮，耗时 > 0.4s。"""
        t0 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(
                lambda _: get_json(self.host, self.gw_port, "/serve?type=batch"),
                range(8)))
        elapsed = time.perf_counter() - t0
        self.assertTrue(all(r[0] == 200 for r in results))
        self.assertGreater(elapsed, 0.4, f"worker 限制未生效，8 并发 batch 仅耗时 {elapsed:.2f}s")

    def test_reconfigure_switches_limits(self):
        s2 = with_overrides(self.scenario, backend_workers=2, backend_connections=3)
        info = self.stack.reconfigure(s2)
        self.assertTrue(info["backend_changed"])
        status, _, _ = get_json(self.host, self.gw_port, "/health")
        self.assertEqual(status, 200)
        stats_status, stats, _ = get_json(self.host, self.gw_port, "/stats")
        self.assertEqual(stats_status, 200)
        self.assertEqual(stats["pool"]["size"], 3)
        # 恢复原场景，避免影响后续用例顺序
        self.stack.reconfigure(self.scenario)
        _, stats, _ = get_json(self.host, self.gw_port, "/stats")
        self.assertEqual(stats["pool"]["size"], self.scenario.backend_connections)


class TestQueueOverflow(unittest.TestCase):
    """紧队列 + 长批量请求：突发脉冲必须在入口处被 503 拒绝。"""

    @classmethod
    def setUpClass(cls):
        cls.scenario = with_overrides(get_scenario("batch_heavy"), gateway_queue=8)
        cls.stack = DemoStack(cls.scenario)
        cls.gw_port = cls.stack.start()
        cls.host = "127.0.0.1"

    @classmethod
    def tearDownClass(cls):
        cls.stack.stop()

    def test_queue_overflow_returns_503(self):
        def fire(_):
            try:
                status, body, _ = get_json(self.host, self.gw_port, "/serve?type=batch")
                return status, body
            except Exception as exc:
                return 0, {"error": repr(exc)}

        with ThreadPoolExecutor(max_workers=120) as pool:
            results = list(pool.map(fire, range(120)))
        statuses = [r[0] for r in results]
        self.assertIn(503, statuses, "队列打满时应返回 503")
        reasons = [r[1].get("reason") for r in results if r[0] == 503]
        self.assertIn("queue_full", reasons)
        self.assertIn(200, statuses)  # 队列有界但不是全拒


class TestSweepKnee(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scenario = with_overrides(get_scenario("batch_heavy"), gateway_queue=32)
        cls.stack = DemoStack(cls.scenario)
        cls.gw_port = cls.stack.start()

    @classmethod
    def tearDownClass(cls):
        cls.stack.stop()

    def test_sweep_finds_knee_and_naive_overestimates(self):
        result = run_sweep(
            "127.0.0.1", self.gw_port, self.scenario,
            rates=[20, 60, 100, 140, 180], duration=2.0, warmup=0.5, seed=3,
        )
        result["_scenario_obj"] = self.scenario
        summary = summarize_sweep(result)
        levels = summary["levels"]

        # 高负载档必须观察到恶化：错误率上升或 p95 显著增大
        low, high = levels[0], levels[-1]
        self.assertTrue(
            high["error_rate"] > low["error_rate"] or high["p95_ms"] > low["p95_ms"] * 1.5,
            "逐级加压未观察到延迟/错误恶化",
        )
        knee = summary["knee_slo"]["knee_rate_rps"]
        self.assertGreater(knee, 0, "最低档位都未满足 SLO，超时链配置有问题")
        self.assertLess(knee, levels[-1]["rate"], "最高档位仍满足 SLO，扫描范围不够")

        # 错误假设（naive）在批量为主场景应明显高估容量
        naive = naive_capacity(self.scenario)["rps"]
        self.assertGreater(naive / knee, 1.3,
                           f"naive={naive} 对实测拐点 {knee} 的高估不足")

        # 解析估算介于 naive 与实测之间（仍偏乐观，因为忽略排队）
        analytic = analytic_capacity(self.scenario)["rps"]
        self.assertLess(analytic, naive)
        self.assertGreaterEqual(analytic, knee * 0.8)

        for rec in result["all_records"][:50]:
            self.assertGreaterEqual(rec.total_ms, 0)


class TestCapacityFormulas(unittest.TestCase):
    def test_naive_ignores_mix(self):
        a = get_scenario("interactive_heavy")
        b = get_scenario("batch_heavy")
        # naive 只看 worker 与互动服务时间，两场景结果相同——这正是错误所在
        self.assertEqual(naive_capacity(a)["rps"], naive_capacity(b)["rps"])

    def test_analytic_respects_mix_and_connections(self):
        starved = get_scenario("connection_starved")
        cap = analytic_capacity(starved)
        self.assertEqual(cap["bottleneck"], "connection")
        self.assertLess(cap["connection_bound_rps"], cap["worker_bound_rps"])
        mixed = get_scenario("mixed")
        cap_mixed = analytic_capacity(mixed)
        self.assertEqual(cap_mixed["bottleneck"], "worker")

    def test_percentile(self):
        self.assertEqual(percentile([1, 2, 3, 4], 100), 4)
        self.assertEqual(percentile([10], 95), 10)
        self.assertEqual(percentile([], 95), 0.0)


if __name__ == "__main__":
    unittest.main()
