"""程序入口。

用法：
    python run.py
    python run.py --host 0.0.0.0 --port 8000
"""

import argparse
import asyncio


def main():
    parser = argparse.ArgumentParser(description="OKX Bot")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    import uvicorn
    config = uvicorn.Config(
        "app.main:app",
        host=args.host,
        port=args.port,
        log_level="info",
    )
    server = uvicorn.Server(config)
    asyncio.run(server.serve())


if __name__ == "__main__":
    main()
