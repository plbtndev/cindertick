"""Run the real app wired to FakeBroker.

    python -m tests.e2e.serve_demo [--port 8765] [--data-dir ./data-demo]

Password is `demo` (override with APP_PASSWORD). No Alpaca keys needed, no orders sent.
"""

from __future__ import annotations

import argparse
import os
import tempfile


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--data-dir", default=None)
    args = ap.parse_args()

    os.environ["DATA_DIR"] = args.data_dir or tempfile.mkdtemp(prefix="cindertick-demo-")
    os.environ.setdefault("APP_PASSWORD", "demo")
    os.environ["ALPACA_API_KEY"] = "demo"
    os.environ["ALPACA_SECRET_KEY"] = "demo"
    os.environ["ALPACA_PAPER"] = "true"

    import uvicorn

    import app.main as m
    from tests.e2e.fake_broker import FakeBroker

    broker = FakeBroker()
    m.engine._factory = lambda cfg: broker
    m.store.log("trade", "BUY NVDA x42 @ ~$181.20 (TP $188.45, SL $177.58) — SMA10 crossed above SMA30", symbol="NVDA")
    m.store.log("trade", "SELL MSFT x12 — SMA10 crossed below SMA30 (P/L $142.80)", symbol="MSFT")
    m.store.log("risk", "Daily loss limit hit (-3.02%). No new entries until tomorrow.", level="warn")
    m.engine.cycle(manual=True)  # populate the signals list

    uvicorn.run(m.app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
