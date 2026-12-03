"""Record the chips' stream lines from the local blinky-server while a test job runs.

The validation job streams in debug mode, but its raw capture keeps only detections and a few
signals. A review that needs the music state per frame (the phase, rhythm strength, the trust
Q) taps the server's per-device websocket instead: one JSON line per audio or transient message,
with the host's receive time.

Runs on the server's venv Python (it has ``websockets``); stops on SIGTERM or SIGINT.

    stream_tap.py OUT.jsonl DEVICE_ID [DEVICE_ID ...]

Prints ``{"ready": true}`` once every socket is open. The server drops a subscriber whose queue
(100 messages) fills, so the loop only writes; a dropped socket ends the tap with an error line
rather than leaving a silent gap.
"""

from __future__ import annotations

import asyncio
import json
import signal
import sys
import time

import websockets

URL = "ws://127.0.0.1:8420/ws/{}"
KEEP = {"audio", "transient"}


async def tap(device: str, out, opened: asyncio.Event, counts: dict[str, int]) -> None:
    async with websockets.connect(URL.format(device), max_queue=None) as ws:
        counts[device] = 0
        if len(counts) == counts["_want"]:
            opened.set()
        async for raw in ws:
            msg = json.loads(raw)
            if msg.get("type") in KEEP:
                out.write(
                    json.dumps(
                        {"dev": device, "rx": time.time(), "type": msg["type"], "data": msg["data"]}
                    )
                )
                out.write("\n")
                counts[device] += 1
    raise ConnectionError(f"the server closed the stream of {device}")


async def main(path: str, devices: list[str]) -> int:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    opened = asyncio.Event()
    counts: dict[str, int] = {"_want": len(devices) + 1}
    with open(path, "w", buffering=1) as out:
        tasks = [asyncio.create_task(tap(d, out, opened, counts)) for d in devices]
        await asyncio.wait_for(opened.wait(), 10)
        print(json.dumps({"ready": True}), flush=True)
        stopper = asyncio.create_task(stop.wait())
        done, _ = await asyncio.wait([stopper, *tasks], return_when=asyncio.FIRST_COMPLETED)
        for t in tasks:
            t.cancel()
        failed = [t for t in done if t is not stopper and t.exception()]
    counts.pop("_want")
    print(
        json.dumps({"lines": counts, "error": str(failed[0].exception()) if failed else None}),
        flush=True,
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1], sys.argv[2:])))
