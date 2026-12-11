"""Watch notebook source processing until all terminal (or 45 min cap)."""
import asyncio
from collections import Counter

from notebooklm import NotebookLMClient

NB = "27af5ea5-6210-4fc5-8c74-1e277cce095d"
TERMINAL = {"READY", "ERROR"}


async def main():
    async with NotebookLMClient.from_storage() as client:
        nbs = await client.notebooks.list()
        title = next((nb.title for nb in nbs if nb.id == NB), NB)
        for i in range(45):
            srcs = await client.sources.list(NB)
            c = Counter(str(s.status).replace("SourceStatus.", "") for s in srcs)
            print(f"[{i*60//60:02d}min] total={len(srcs)} {dict(c)}", flush=True)
            if len(srcs) >= 117 and all(k in TERMINAL for k in c):
                break
            await asyncio.sleep(60)
        srcs = await client.sources.list(NB)
        c = Counter(str(s.status).replace("SourceStatus.", "") for s in srcs)
        print("=" * 50, flush=True)
        print(f"FINAL {title} ({NB})", flush=True)
        print(f"total={len(srcs)} {dict(c)}", flush=True)
        bad = [s for s in srcs if "ERROR" in str(s.status)]
        for s in bad:
            print(f"ERROR: {(getattr(s, 'title', '') or '?')[:80]}", flush=True)
        missing = 118 - len(srcs)
        if missing > 0:
            print(f"note: {missing} of 118 requested sources not listed", flush=True)


asyncio.run(main())