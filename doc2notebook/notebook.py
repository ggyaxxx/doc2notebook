"""Glue: push Red Hat doc books into Gemini Notebook (NotebookLM) via notebooklm-py.

Authentication: run `notebooklm login` once (Playwright window, Google sign-in).
This module reuses that stored session via NotebookLMClient.from_storage().
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from .docs import Book

log = logging.getLogger("doc2notebook.notebook")

NOTEBOOK_URL = "https://notebooklm.google.com/notebook/{id}"


@dataclass
class NotebookResult:
    name: str
    notebook_id: str
    url: str
    added: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failed


@dataclass
class BuildReport:
    results: list[NotebookResult]
    source_limit: int | None = None
    tier: int | None = None

    @property
    def urls(self) -> list[str]:
        return [r.url for r in self.results]


def _client():
    from notebooklm import NotebookLMClient  # lazy: keeps --help fast

    return NotebookLMClient.from_storage()


async def _add_books_files(client, nb_id: str, books: list[Book], files: dict[str, object]) -> tuple[list[str], list[str]]:
    """Upload local PDFs as file sources (most reliable)."""
    added: list[str] = []
    failed: list[str] = []
    for b in books:
        path = files.get(b.slug)
        if path is None:
            failed.append(b.slug)
            continue
        try:
            await client.sources.add_file(nb_id, path, wait=True, wait_timeout=600.0, title=b.title)
            added.append(b.slug)
        except Exception as e:  # noqa: BLE001
            log.warning("add_file failed for %s: %s", b.slug, e)
            failed.append(b.slug)
    return added, failed


async def _add_books_urls(client, nb_id: str, books: list[Book]) -> tuple[list[str], list[str]]:
    """Add ingest URLs (PDF for legacy books, SSR HTML page for portal books)
    as URL sources. Uses the single non-blocking
    AddSourcesAsync call (server fetches the docs in the background).

    NOTE: the ack stubs may carry empty urls, so reconciliation is count-based;
    a short-lived mismatch is expected while rows materialize.
    Returns (queued, failed).
    """
    urls = [b.ingest_url for b in books if b.ingest_url]
    missing = [b.slug for b in books if not b.ingest_url]
    if not urls:
        return [], [b.slug for b in books]
    url_to_slug = {b.pdf_url: b.slug for b in books if b.pdf_url}
    try:
        queued = await client.sources.add_urls_async(nb_id, urls)
    except Exception as e:  # noqa: BLE001
        log.warning("add_urls_async failed (%s); falling back to per-URL add_url", e)
        added, failed = [], list(missing)
        for u in urls:
            try:
                await client.sources.add_url(nb_id, u, wait=False)
                added.append(url_to_slug[u])
            except Exception as e2:  # noqa: BLE001
                log.warning("add_url failed for %s: %s", u, e2)
                failed.append(url_to_slug[u])
        return added, failed
    if len(queued) >= len(urls):
        return [url_to_slug[u] for u in urls], list(missing)
    # partial ack -> reconcile best-effort against the notebook source list
    try:
        await asyncio.sleep(5)
        rows = await client.sources.list(nb_id)
        listed = {getattr(s, "url", None) for s in rows}
        added = [url_to_slug[u] for u in urls if u in listed]
        failed = [url_to_slug[u] for u in urls if u not in listed]
        return added, failed + missing
    except Exception:  # noqa: BLE001
        return [url_to_slug[u] for u in urls], list(missing)


async def build_notebooks(
    books: list[Book],
    name_prefix: str,
    files: dict[str, object] | None = None,
    mode: str = "files",
    per: int | None = None,
    safety_margin: int = 2,
) -> BuildReport:
    """Create one or more notebooks covering `books`, respecting the source cap."""
    if mode == "files" and files is None:
        raise ValueError("mode='files' requires the files map {slug: Path}")

    async with _client() as client:
        limits = await client.settings.get_account_limits()
        cap = limits.source_limit if per is None else min(per, limits.source_limit)
        cap = max(1, cap - safety_margin)
        chunks = [books[i : i + cap] for i in range(0, len(books), cap)]

        results: list[NotebookResult] = []
        for idx, chunk in enumerate(chunks, 1):
            name = name_prefix if len(chunks) == 1 else f"{name_prefix} ({idx}/{len(chunks)})"
            nb = await client.notebooks.create(name)
            log.info("created notebook %r (%s)", name, nb.id)
            if mode == "files":
                added, failed = await _add_books_files(client, nb.id, chunk, files or {})
            else:
                added, failed = await _add_books_urls(client, nb.id, chunk)
            results.append(
                NotebookResult(
                    name=name,
                    notebook_id=nb.id,
                    url=NOTEBOOK_URL.format(id=nb.id),
                    added=added,
                    failed=failed,
                )
            )
        return BuildReport(results=results, source_limit=limits.source_limit, tier=limits.tier)


def run(coro):
    """Run an async build from sync contexts (CLI/MCP)."""
    return asyncio.run(coro)