import importlib
import sys

if __name__ == "__main__":
    try:
        import uvicorn

        importlib.import_module("data_hunter.api.app")
    except ImportError as e:
        print("依赖缺失，无法启动服务:", e, file=sys.stderr)
        print(
            "请先安装依赖（务必使用项目 venv）：",
            "python3 -m venv .venv && .venv/bin/pip install -r requirements.txt",
            file=sys.stderr,
            sep="\n  ",
        )
        print("启动: ./start.sh  或  .venv/bin/python -m data_hunter", file=sys.stderr)
        sys.exit(1)
    uvicorn.run("data_hunter.api.app:app", host="0.0.0.0", port=8765, reload=True)
