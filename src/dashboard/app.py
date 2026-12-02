#!/usr/bin/env python3
"""Mini-CDN live dashboard: the web layer (FastAPI).

    sudo python3 -m src.dashboard.app            # then open http://127.0.0.1:8026
    sudo python3 -m src.dashboard.app --dns-events results/demo/<time>/dns-events.jsonl

Read-only: every route is a GET that returns state collected from the
lab's own logs (see collector.py). Nothing here changes the lab.
Needs sudo to read the Docker log volumes and the fabric namespace.
Install once: sudo dnf install python3-fastapi python3-uvicorn
"""

import argparse
import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from enum import Enum
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse

from .collector import ROOT, LabState, Poller

HERE = Path(__file__).resolve().parent
PLOTS = ROOT / "results" / "analysis" / "plots"
HOST = "127.0.0.1"  # never exposed beyond this laptop
STREAM_INTERVAL = 0.5  # seconds between snapshots on /api/stream


class Plot(str, Enum):
    """The only images /plots/ serves (made by scripts/analyze.py)."""
    hit_ratio = "hit_ratio"
    latency = "latency"
    occupancy = "occupancy"
    failover = "failover"


def create_app(state, poller=None):
    """Build the app around a LabState. The poller (if any) runs while the app runs."""

    @asynccontextmanager
    async def lifespan(app):
        if poller:
            poller.start()
        yield
        if poller:
            poller.stop()

    app = FastAPI(title="Mini-CDN 26 dashboard", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/")
    def page():
        return FileResponse(HERE / "index.html")

    @app.get("/api/state")
    def api_state():
        return state.snapshot()

    @app.get("/api/stream")
    async def api_stream(request: Request):
        async def snapshots():
            while not await request.is_disconnected():
                yield f"data: {json.dumps(state.snapshot())}\n\n"
                await asyncio.sleep(STREAM_INTERVAL)
        return StreamingResponse(snapshots(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store"})

    @app.get("/plots/{name}.png")
    def plot(name: Plot):
        path = PLOTS / f"{name.value}.png"
        if not path.is_file():
            raise HTTPException(404, "Plot not generated yet: run python3 scripts/analyze.py")
        return FileResponse(path)

    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8026)
    parser.add_argument("--dns-events", type=Path,
                        help="DNS event log to follow (default: the newest one under results/)")
    parser.add_argument("--from-end", action="store_true",
                        help="Count only requests from now on (default: since the lab was built)")
    args = parser.parse_args()

    if os.geteuid() != 0:
        print("warning: not root, so edge/origin logs, cache sizes and link state are hidden. "
              "Run with sudo.", file=sys.stderr)

    import uvicorn  # only needed to serve, not to import create_app in tests

    state = LabState()
    poller = Poller(state, dns_events=args.dns_events, from_start=not args.from_end)
    print(f"Dashboard: http://{HOST}:{args.port}  (Ctrl+C to stop)", file=sys.stderr)
    uvicorn.run(create_app(state, poller), host=HOST, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
