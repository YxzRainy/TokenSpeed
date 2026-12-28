"""Local-only application entry point."""

import argparse
import os

import uvicorn

from tokenspeed.app import create_app


def main():
    parser = argparse.ArgumentParser(description="TokenSpeed · 本地模型与 Agent 测速")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--demo", action="store_true", help="添加明确标注的本地模拟渠道")
    parser.add_argument("--data-dir", help="指定 SQLite 数据目录")
    args = parser.parse_args()
    if args.data_dir:
        os.environ["TOKENSPEED_DATA_DIR"] = args.data_dir
    if args.demo:
        os.environ["TOKENSPEED_DEMO_ORIGIN"] = f"http://127.0.0.1:{args.port}"
    print(f"TokenSpeed → http://127.0.0.1:{args.port}")
    print("按 Ctrl+C 停止服务。所有测量与历史只保存在本机。")
    # Access logs may contain arbitrary client URL/query data. Keep them off by default.
    uvicorn.run(
        create_app(local_port=args.port),
        host="127.0.0.1",
        port=args.port,
        access_log=False,
        timeout_graceful_shutdown=3,
    )
