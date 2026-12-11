"""Smoke test: 3 books -> NotebookLM URL ingestion -> wait READY -> delete notebook."""
import asyncio
import logging

from doc2notebook.docs import Docs
from notebooklm import NotebookLMClient

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

BOOKS = ["architecture", "monitoring", "etcd"]


async def main():
    async with Docs(workers=3) as d:
        _, base, books = await d.inventory("openshift", "5.0")
        sel = [b for b in books if b.slug in BOOKS]
        assert len(sel) == 3, f"expected 3, got {len(sel)}"
        await d.resolve_pdfs(sel)
        for b in sel:
            print("pdf:", b.pdf_url)
        urls = [b.pdf_url for b in sel]

    async with NotebookLMClient.from_storage() as client:
        limits = await client.settings.get_account_limits()
        print(f"account: tier={limits.tier} source_limit={limits.source_limit} notebook_limit={limits.notebook_limit}")
        nb = await client.notebooks.create("TEST doc2notebook (delete me)")
        # title can be lazy on create — verify and enforce
        got = await client.notebooks.get(nb.id)
        if not (got.title or "").startswith("TEST doc2notebook"):
            got = await client.notebooks.rename(nb.id, "TEST doc2notebook (delete me)")
        print("notebook:", nb.id, "title:", repr(got.title))
        queued = await client.sources.add_urls_async(nb.id, urls)
        print("queued:", [(s.status, (getattr(s, "url", "") or "")[-40:]) for s in queued])
        # poll until all sources are terminal
        from notebooklm.types import SourceStatus
        for i in range(24):  # up to ~6 min
            await asyncio.sleep(15)
            srcs = await client.sources.list(nb.id)
            states = {s.status for s in srcs}
            ready = sum(1 for s in srcs if s.status is SourceStatus.READY)
            bad = [s for s in srcs if str(s.status) not in ("SourceStatus.READY", "SourceStatus.PROCESSING", "SourceStatus.PREPARING")]
            print(f"poll {i+1}: {len(srcs)} sources, {ready} ready, states={states}")
            if len(srcs) >= 3 and (ready == 3 or bad):
                break
        for s in await client.sources.list(nb.id):
            print("final:", s.status, getattr(s, "title", "?"), getattr(s, "url", ""))
        await client.notebooks.delete(nb.id)
        print("test notebook deleted")


asyncio.run(main())