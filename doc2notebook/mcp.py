"""MCP server: expose doc2notebook as tools for OpenCode / Codex / Claude.

Run:  doc2notebook-mcp            (stdio)
Config example (~/.config/opencode/mcp.json or equivalent):
  { "mcpServers": { "doc2notebook": { "command": "/home/dscrimie/doc2notebook/.venv/bin/doc2notebook-mcp" } } }

Requires a prior `doc2notebook login` (one-time Google sign-in).
"""
from __future__ import annotations

import asyncio
import re
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from .docs import Docs, resolve_product

mcp = FastMCP(
    "doc2notebook",
    instructions=(
        "Build and query Gemini Notebook (NotebookLM) notebooks from Red Hat "
        "documentation. Workflow: doc_inventory -> doc_notebook -> doc_ask. "
        "Product examples: openshift_container_platform, red_hat_enterprise_linux. "
        "Version examples: 4.17, 4.18, 9.4."
    ),
)


@mcp.tool()
async def doc_inventory(product: str, version: str) -> str:
    """List all documentation books (slugs + titles) for a Red Hat product and version.

    product: product slug (e.g. 'openshift_container_platform', alias 'openshift')
    version: z-stream version (e.g. '4.17')
    Returns a numbered list of 'slug — title' lines to feed into doc_notebook/doc_download.
    """
    async with Docs() as d:
        _, base, books = await d.inventory(product, version)
    lines = [f"{i}. {b.slug} — {b.title}" for i, b in enumerate(books, 1)]
    return f"{base}\n" + "\n".join(lines)


@mcp.tool()
async def doc_download(
    product: str,
    version: str,
    books: str = "",
    out_dir: str = "",
    proxy: str = "",
) -> str:
    """Download whole-book PDFs from docs.redhat.com.

    books: comma-separated slugs (empty = ALL books).
    out_dir: target directory (default ~/doc2notebook/downloads).
    proxy: egress proxy (docs.redhat.com blocks datacenter IPs; e.g. 'http://host:port').
    Returns summary + file paths.
    """
    from .cli import _download_selected, _inventory

    out = Path(out_dir).expanduser() if out_dir else Path.home() / "doc2notebook" / "downloads"
    _, _, all_books = await _inventory(product, version, proxy)
    if not books:
        sel = all_books
    else:
        wanted = {s.strip() for s in books.split(",") if s.strip()}
        sel = [b for b in all_books if b.slug in wanted]
    if not sel:
        return "no books selected"
    out = out / resolve_product(product) / version
    paths, failed = await _download_selected(sel, out, workers=5, proxy=proxy)
    body = "\n".join(str(p) for p in paths)
    fail = f"\nfailed: {', '.join(failed)}" if failed else ""
    return f"downloaded {len(paths)} PDFs to {out}\n{body}{fail}"


@mcp.tool()
async def doc_notebook(
    product: str,
    version: str,
    books: str = "",
    name: str = "",
    mode: str = "urls",
    per: int = 0,
    proxy: str = "",
) -> str:
    """Create Gemini Notebook (NotebookLM) notebook(s) from Red Hat docs.

    product: product slug (e.g. 'openshift_container_platform')
    version: e.g. '4.17'
    books: comma-separated slugs (empty = ALL books)
    name: notebook name (default: product + version); multiple notebooks get (i/N) suffixes
    mode: 'urls' (NotebookLM fetches PDF URLs; default) or 'files' (download + upload PDFs)
    per: max sources per notebook (0 = account limit)
    proxy: egress proxy for docs.redhat.com (needed for 'files' mode from datacenter IPs)
    Returns notebook URLs. Note: requires one-time `doc2notebook login`.
    """
    from .cli import _inventory
    from .docs import Book
    from .notebook import build_notebooks

    _, _, all_books = await _inventory(product, version, proxy)
    if not books:
        sel = all_books
    else:
        wanted = {s.strip() for s in books.split(",") if s.strip()}
        sel = [b for b in all_books if b.slug in wanted]
    if not sel:
        return "no books selected"
    name = name or f"{resolve_product(product).replace('_', ' ').title()} {version}"

    files: dict[str, Path] = {}
    if mode == "files":
        from .cli import _download_selected

        out = Path.home() / "doc2notebook" / "downloads" / resolve_product(product) / version
        paths, failed = await _download_selected(sel, out, workers=5, proxy=proxy)
        files = {b.slug: out / b.pdf_filename for b in sel if b.pdf_filename and (out / b.pdf_filename).exists()}
        sel = [b for b in sel if b.slug in files]
    else:
        async with Docs(proxy=proxy or None) as d:
            await d.resolve_pdfs(sel)
        sel = [b for b in sel if b.pdf_url]
    if not sel:
        return "no usable books (no PDFs found)"

    report = await build_notebooks(sel, name, files=files or None, mode=mode, per=per or None)
    lines = [f"- {r.name}: {len(r.added)} sources -> {r.url}" for r in report.results]
    failed = [s for r in report.results for s in r.failed]
    if failed:
        lines.append(f"failed sources: {', '.join(failed)}")
    return "\n".join(lines)


@mcp.tool()
async def doc_ask(notebook_ref: str, question: str) -> str:
    """Ask a grounded question to an existing notebook (id or full notebook URL)."""
    m = re.search(r"notebook/([A-Za-z0-9\-_]+)", notebook_ref)
    nb_id = m.group(1) if m else notebook_ref

    from notebooklm import NotebookLMClient

    async with NotebookLMClient.from_storage() as client:
        res = await client.chat.ask(nb_id, question)
        return res.answer


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()