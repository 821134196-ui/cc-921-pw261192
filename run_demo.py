#!/usr/bin/env python3
"""一键启动双层样例服务 + Web 控制台。

用法：
  python run_demo.py                      # 默认 mixed 场景，控制台 http://127.0.0.1:8090
  python run_demo.py --scenario batch_heavy --port 8090
  python -m demo.loadgen sweep --scenario batch_heavy   # 纯命令行扫描（自动拉栈）
"""
from __future__ import annotations

import argparse
import signal
import sys

# 重定向到文件时仍保持行缓冲，启动端口立即可见
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)

from demo.control import create_control_server
from demo.demo_stack import DemoStack
from demo.scenarios import get_scenario, SCENARIOS


def main(argv=None):
    parser = argparse.ArgumentParser(description="双层服务容量实验台")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090, help="Web 控制台端口")
    parser.add_argument("--scenario", default="mixed", choices=sorted(SCENARIOS))
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args(argv)

    scenario = get_scenario(args.scenario)
    stack = DemoStack(scenario, host=args.host, seed=args.seed)
    gw_port = stack.start()
    print(f"[后端]   连接槽={scenario.backend_connections} worker={scenario.backend_workers} "
          f"端口={stack.backend_port}")
    print(f"[网关]   队列={scenario.gateway_queue} 连接池={scenario.backend_connections} "
          f"端口={gw_port}")
    print(f"[场景]   {scenario.title}（互动 {scenario.p_interactive:.0%} / "
          f"批量 {1 - scenario.p_interactive:.0%}）")

    httpd = create_control_server(stack, host=args.host, port=args.port)
    print(f"[控制台] http://{args.host}:{args.port}")
    print("按 Ctrl+C 退出。")

    stop = {"flag": False}

    def _shutdown(signum, frame):
        stop["flag"] = True
        httpd.shutdown()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)
    try:
        httpd.serve_forever()
    finally:
        print("\n正在关闭服务...")
        httpd.server_close()
        stack.stop()
        print("已退出。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
