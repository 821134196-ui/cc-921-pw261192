"""扫描结果分析：分位数、错误率、延迟分解与拐点检测。

两个拐点口径：
  SLO 拐点（主口径）—— 满足 p95 <= 250ms 且错误率 <= 1% 的最高到达率，
                       这就是"真实测量容量"；
  几何拐点（辅助）—— 对 p95-到达率曲线做弦距离（Kneedle 思想）检测，
                     数学上延迟开始加速恶化的位置，通常早于 SLO 拐点。
"""
from __future__ import annotations

from collections import Counter

from .scenarios import (
    SLO_P95_MS,
    SLO_ERROR_RATE,
    naive_capacity,
    analytic_capacity,
)

def percentile(values: list[float], pct: float) -> float:
    """最近秩百分位（nearest-rank），输入会被排序但不修改原列表。"""
    if not values:
        return 0.0
    data = sorted(values)
    rank = max(1, min(len(data), int(round(pct / 100.0 * len(data)))))
    return data[rank - 1]


def _is_error(rec) -> bool:
    return rec.status == 0 or rec.status >= 400


def summarize_level(level: dict, duration: float) -> dict:
    records = [r for r in level["records"] if r.phase == "measure"]
    scheduled = len(records) + level["sched_drops"]
    errors = sum(1 for r in records if _is_error(r))
    total_errors = errors + level["sched_drops"]
    latencies = [r.total_ms for r in records]
    ok = [r for r in records if not _is_error(r)]

    def mean(field, rows=records):
        return round(sum(getattr(r, field) for r in rows) / len(rows), 2) if rows else 0.0

    def by_kind(kind):
        rows = [r for r in records if r.kind == kind]
        if not rows:
            return None
        return {
            "count": len(rows),
            "mean_ms": round(sum(r.total_ms for r in rows) / len(rows), 1),
            "p95_ms": round(percentile([r.total_ms for r in rows], 95), 1),
        }

    reasons = Counter(r.reason or ("client_error" if r.status == 0 else "")
                      for r in records if _is_error(r))
    return {
        "rate": level["rate"],
        "scheduled": scheduled,
        "completed": len(records),
        "sched_drops": level["sched_drops"],
        "errors": total_errors,
        "error_rate": round(total_errors / scheduled, 4) if scheduled else 0.0,
        "offered_rps": round(scheduled / duration, 1) if duration else 0.0,
        "success_rps": round(len(ok) / duration, 1) if duration else 0.0,
        "mean_ms": round(sum(latencies) / len(latencies), 2) if latencies else 0.0,
        "p50_ms": round(percentile(latencies, 50), 1),
        "p95_ms": round(percentile(latencies, 95), 1),
        "p99_ms": round(percentile(latencies, 99), 1),
        "breakdown": {
            "queue_ms": mean("queue_ms"),
            "pool_ms": mean("pool_ms"),
            "be_conn_ms": mean("be_conn_ms"),
            "be_wait_ms": mean("be_wait_ms"),
            "be_service_ms": mean("be_service_ms"),
        },
        "reject_reasons": dict(reasons),
        "interactive": by_kind("interactive"),
        "batch": by_kind("batch"),
        "slo_ok": (total_errors / scheduled <= SLO_ERROR_RATE if scheduled else True)
                  and (percentile(latencies, 95) <= SLO_P95_MS if latencies else True),
    }


def detect_slo_knee(summaries: list[dict]) -> dict:
    """满足 SLO 的最高到达率 = 实测容量；返回首个越限档位与原因。"""
    last_ok_rate = 0
    first_violation = None
    for s in summaries:
        if s["slo_ok"]:
            last_ok_rate = s["rate"]
        elif first_violation is None:
            reasons = []
            if s["error_rate"] > SLO_ERROR_RATE:
                reasons.append(f"错误率 {s['error_rate'] * 100:.1f}% > {SLO_ERROR_RATE * 100:.0f}%")
            if s["p95_ms"] > SLO_P95_MS:
                reasons.append(f"p95 {s['p95_ms']:.0f}ms > {SLO_P95_MS:.0f}ms")
            first_violation = {"rate": s["rate"], "reasons": reasons}
    return {
        "knee_rate_rps": last_ok_rate,
        "stable_throughput_rps": next(
            (s["success_rps"] for s in reversed(summaries) if s["rate"] == last_ok_rate), 0.0
        ),
        "first_violation": first_violation,
        "slo": {"p95_ms": SLO_P95_MS, "error_rate": SLO_ERROR_RATE},
    }

def detect_geometric_knee(summaries: list[dict]) -> dict:
    """Kneedle 风格：对 p95-到达率曲线归一化后，取 y-x 差最大的点。"""
    if len(summaries) < 3:
        return {"knee_rate_rps": summaries[0]["rate"] if summaries else 0, "scores": []}
    xs = [s["rate"] for s in summaries]
    ys = [s["p95_ms"] for s in summaries]
    x_lo, x_hi = min(xs), max(xs)
    y_lo, y_hi = min(ys), max(ys)

    def norm(v, lo, hi):
        return (v - lo) / (hi - lo) if hi > lo else 0.0

    scores = []
    best_i, best_d = 0, float("-inf")
    for i, s in enumerate(summaries):
        xn = norm(xs[i], x_lo, x_hi)
        yn = norm(ys[i], y_lo, y_hi)
        d = yn - xn  # 凸增长曲线上，拐点处差值最大
        scores.append({"rate": s["rate"], "score": round(d, 4)})
        if d > best_d:
            best_d, best_i = d, i
    return {
        "knee_rate_rps": xs[best_i],
        "p95_at_knee_ms": ys[best_i],
        "scores": scores,
    }


def summarize_sweep(result: dict) -> dict:
    duration = result["duration"]
    summaries = [summarize_level(lvl, duration) for lvl in result["levels"]]
    slo_knee = detect_slo_knee(summaries)
    geom_knee = detect_geometric_knee(summaries)
    scenario = result["_scenario_obj"] if "_scenario_obj" in result else None

    from .scenarios import get_scenario
    if scenario is None:
        scenario = get_scenario(result["scenario"])

    measured = slo_knee["knee_rate_rps"]
    naive = naive_capacity(scenario)
    analytic = analytic_capacity(scenario)
    return {
        "scenario": result["scenario"],
        "scenario_params": {
            "p_interactive": scenario.p_interactive,
            "backend_workers": scenario.backend_workers,
            "backend_connections": scenario.backend_connections,
            "gateway_queue": scenario.gateway_queue,
            "interactive_ms": scenario.interactive_ms,
            "batch_ms": scenario.batch_ms,
        },
        "duration": duration,
        "warmup": result["warmup"],
        "seed": result["seed"],
        "levels": summaries,
        "knee_slo": slo_knee,
        "knee_geometric": geom_knee,
        "capacity": {
            "measured_rps": measured,
            "naive": naive,
            "analytic": analytic,
            "naive_vs_measured": _cmp(naive["rps"], measured),
            "analytic_vs_measured": _cmp(analytic["rps"], measured),
        },
    }


def _cmp(estimate: float, measured: float) -> dict:
    if measured <= 0:
        return {"error_pct": None, "overestimate_factor": None}
    return {
        "error_pct": round((estimate - measured) / measured * 100.0, 1),
        "overestimate_factor": round(estimate / measured, 2),
    }
