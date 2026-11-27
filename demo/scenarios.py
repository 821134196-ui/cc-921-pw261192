"""场景定义与容量估算模型。

这里集中放两类东西：
1. 四个可切换场景（互动/批量混合比例不同，或连接数被收紧）；
2. 两个先验容量公式——naive（错误假设）与 analytic（考虑混合比例，
   但仍忽略排队等待），供页面和真实扫描结果对照。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace


# ---- 全局 SLO：判定"真实可用容量"的口径 -----------------------------------
# p95 取 500ms：批量请求单跳就要 ~220ms，250ms 只适合纯互动场景，
# 因此把 250ms 作为图上的"互动参考线"，500ms 作为混合负载的正式 SLO。
SLO_P95_MS = 500.0
SLO_INTERACTIVE_P95_MS = 250.0   # 仅用于图表参考线
SLO_ERROR_RATE = 0.01       # 错误率（503/504/超时）不得超过 1%

# 扫描默认预算（逐级加压的"预算档位"）
DEFAULT_RATES = list(range(10, 151, 10))    # 10,20,...,150 rps
DEFAULT_DURATION = 4.0                     # 每档持续秒数
DEFAULT_WARMUP = 1.0


@dataclass(frozen=True)
class Scenario:
    key: str
    title: str
    desc: str
    p_interactive: float          # 互动请求占比，其余为批量请求
    backend_workers: int = 4      # 后端并发处理槽（worker 信号量）
    backend_connections: int = 8  # 后端并发连接槽（connection 信号量 / 网关连接池大小）
    gateway_queue: int = 128      # 网关等待队列容量，满了直接 503
    gateway_dispatchers: int = 64
    interactive_ms: float = 20.0  # 互动请求后端服务时间
    batch_ms: float = 220.0       # 批量请求后端服务时间（约为互动的 11 倍）
    jitter: float = 0.20          # 服务时间 ±20% 均匀抖动，避免完全确定性


SCENARIOS: dict[str, Scenario] = {
    s.key: s
    for s in [
        Scenario(
            key="interactive_heavy",
            title="互动为主 (90/10)",
            desc="绝大多数是 20ms 的互动请求，批量请求只占 10%，worker 是主要瓶颈。",
            p_interactive=0.90,
        ),
        Scenario(
            key="mixed",
            title="混合负载 (60/40)",
            desc="批量请求升到 40%，平均服务时间明显变长，错误假设开始偏差。",
            p_interactive=0.60,
        ),
        Scenario(
            key="batch_heavy",
            title="批量为主 (30/70)",
            desc="70% 是 220ms 的批量请求，连接被长时间占用，队列与连接池一起承压。",
            p_interactive=0.30,
        ),
        Scenario(
            key="connection_starved",
            title="连接受限 (50/50, C=4)",
            desc="后端连接槽从 8 收紧到 4、worker 反而有 6 个，瓶颈转移到连接层——只看 worker 的公式完全失效。",
            p_interactive=0.50,
            backend_workers=6,
            backend_connections=4,
        ),
    ]
}


def get_scenario(key: str) -> Scenario:
    if key not in SCENARIOS:
        raise KeyError(f"未知场景 {key!r}，可选：{sorted(SCENARIOS)}")
    return SCENARIOS[key]


def mean_service_ms(s: Scenario) -> float:
    """按混合比例加权的平均后端服务时间（毫秒）。"""
    return (
        s.p_interactive * s.interactive_ms
        + (1.0 - s.p_interactive) * s.batch_ms
    )


# ---- 先验容量公式 ----------------------------------------------------------

def naive_capacity(s: Scenario) -> dict:
    """错误假设下的容量估算。

    假设清单（每一条都刻意简化）：
      1. 所有请求都是互动请求，服务时间 = interactive_ms；
      2. 只有 worker 数限制容量，连接池永远够用；
      3. 队列零等待，到达立刻被处理。
    于是 capacity = W / s_interactive。批量占比越高，这个数越离谱。
    """
    cap = s.backend_workers / (s.interactive_ms / 1000.0)
    return {
        "rps": round(cap, 1),
        "formula": f"{s.backend_workers} / {s.interactive_ms:.0f}ms",
        "assumptions": "全部按互动请求估算；只数 worker；忽略连接池与排队",
    }


def analytic_capacity(s: Scenario) -> dict:
    """改进但仍有偏的解析估算：考虑混合比例与连接数，但仍假设零排队。

    平均服务时间 s_mean = p_i*s_i + p_b*s_b
      worker 边界   = W / s_mean
      连接边界      = C / s_mean   （连接占用时长近似等于服务时间）
    取两者较小值。它比 naive 接近现实，但高负载下连接还要花时间排队等
    worker，真实占用 > s_mean，所以实测拐点仍会低于这个值。
    """
    s_mean = mean_service_ms(s) / 1000.0
    worker_bound = s.backend_workers / s_mean
    conn_bound = s.backend_connections / s_mean
    cap = min(worker_bound, conn_bound)
    bottleneck = "worker" if worker_bound <= conn_bound else "connection"
    return {
        "rps": round(cap, 1),
        "formula": f"min({s.backend_workers}, {s.backend_connections}) / {s_mean * 1000:.1f}ms",
        "worker_bound_rps": round(worker_bound, 1),
        "connection_bound_rps": round(conn_bound, 1),
        "bottleneck": bottleneck,
        "mean_service_ms": round(s_mean * 1000.0, 1),
        "assumptions": "按真实混合比例加权；同时考虑 worker 与连接；仍假设零排队",
    }


def capacity_estimate(estimate_rps: float, measured_rps: float | None) -> dict | None:
    """估算值相对实测拐点的偏差百分比。"""
    if not measured_rps:
        return None
    if measured_rps <= 0:
        return {"error_pct": None, "overestimate_factor": None}
    return {
        "error_pct": round((estimate_rps - measured_rps) / measured_rps * 100.0, 1),
        "overestimate_factor": round(estimate_rps / measured_rps, 2),
    }


def with_overrides(s: Scenario, **kw) -> Scenario:
    """供测试/临时调参使用。"""
    return replace(s, **kw)
