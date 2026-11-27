"""把后端 + 网关组成一个可切换场景的双层栈。"""
from __future__ import annotations

import time

from .backend import BackendServer
from .gateway import GatewayServer


class DemoStack:
    def __init__(self, scenario, host: str = "127.0.0.1",
                 gateway_port: int = 0, backend_port: int = 0, seed: int = 7):
        self.scenario = scenario
        self.host = host
        self.gateway_port = gateway_port
        self.backend_port = backend_port
        self.seed = seed
        self.backend: BackendServer | None = None
        self.gateway: GatewayServer | None = None

    def start(self) -> int:
        self.backend = BackendServer(
            self.scenario, self.host, self.backend_port, seed=self.seed
        )
        self.backend_port = self.backend.start()
        self.gateway = GatewayServer(
            self.scenario, self.host, self.backend_port,
            self.host, self.gateway_port,
        )
        self.gateway_port = self.gateway.start()
        self._wait_healthy()
        return self.gateway_port

    def reconfigure(self, scenario) -> dict:
        """切换场景：后端限制变化时重建后端，网关侧热更新队列/连接池。"""
        backend_changed = (
            scenario.backend_workers != self.scenario.backend_workers
            or scenario.backend_connections != self.scenario.backend_connections
            or scenario.interactive_ms != self.scenario.interactive_ms
            or scenario.batch_ms != self.scenario.batch_ms
        )
        old_be_port = self.backend_port
        if backend_changed:
            new_be = BackendServer(scenario, self.host, 0, seed=self.seed + 1)
            new_port = new_be.start()
            self.backend_port = new_port
            old_be = self.backend
            self.backend = new_be
            self.gateway.backend_port = new_port
            self.gateway.pool = type(self.gateway.pool)(
                scenario.backend_connections, self.host, new_port
            )
            time.sleep(0.15)  # 让旧后端在途请求收尾
            old_be.stop()
        self.gateway.reconfigure(scenario)
        self.scenario = scenario
        self._wait_healthy()
        return {
            "backend_changed": backend_changed,
            "backend_port": self.backend_port,
            "previous_backend_port": old_be_port,
        }

    def stop(self):
        if self.gateway:
            self.gateway.stop()
            self.gateway = None
        if self.backend:
            self.backend.stop()
            self.backend = None

    def _wait_healthy(self, timeout: float = 3.0):
        import http.client
        import json

        deadline = time.perf_counter() + timeout
        last_err = None
        while time.perf_counter() < deadline:
            try:
                conn = http.client.HTTPConnection(self.host, self.gateway_port, timeout=1)
                conn.request("GET", "/health")
                resp = conn.getresponse()
                if resp.status == 200:
                    resp.read()
                    return
            except Exception as exc:
                last_err = exc
            time.sleep(0.05)
        raise RuntimeError(f"双层栈健康检查失败: {last_err!r}")
