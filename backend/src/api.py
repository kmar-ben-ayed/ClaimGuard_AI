"""Run the ClaimGuard FastAPI application with Uvicorn."""
import argparse
import sys
from pathlib import Path

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from api_app.main import app
    from api_app.realtime import server_options

    uvicorn.run(app, host=args.host, port=args.port, **server_options())


if __name__ == "__main__":
    main()
