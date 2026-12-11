"""MCP server: expose doc2notebook as tools for OpenCode / Codex / Claude.

Run:  doc2notebook-mcp            (stdio)
Config example (~/.config/opencode/opencode.json):
  { "mcp": { "doc2notebook": {
      "command": "/home/dscrimie/Documents/Projects/doc2notebook/.venv/bin/doc2notebook-mcp"
  } } }

Requires a prior `doc2notebook login` (one-time Google sign-in).
"""
from __future__ import annotations

import re
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from .docs import Docs, resolve_product

mcp = FastMCP(
    "doc2notebook",
    instructions=(
        "Build and query Gemini Notebook (NotebookLM) notebooks from ANY Red Hat "
        "product on docs.redhat.com. Workflow: doc_products -> doc_versions -> "
        "doc_inventory -> doc_notebook -> doc_ask. Products are auto-detected as "
        "legacy (whole-book PDFs, e.g. OpenShift, RHEL 9, ODF, EAP) or new-portal "
        "(SSR HTML pages, e.g. RHEL 10). Version examples: 4.17, 9.6, 10."
    ),
)


@mcp.tool()
async def doc_products() -> str:
    """List every product documented on docs.redhat.com (slug, name, latest version).

    Use the returned product slug (e.g. 'red_hat_enterprise_linux',
    'openshift_container_platform', 'red_hat_openshift_data_foundation') with
    doc_versions / doc_inventory / doc_notebook.
    """
    async with Docs() as d:
        infos = await d.list_products()
    lines = [f"- {p.slug} — {p.name} (latest {p.latest_version})" for p in infos]
    return f"{len(infos)} products\n" + "\n".join(lines)


@mcp.tool()
async def doc_versions(product: str) -> str:
    """List the versions shown on a product's docs.redhat.com landing page.

    product: product slug (e.g. 'red_hat_enterprise_linux', alias 'rhel').
    """
    async with Docs() as d:
        name, versions = await d.list_versions(product)
    if versions:
        return f"{name}: {', '.join(versions)}"
    return (
        f"{name}: no version picker on the landing page. "
        "Get the latest version from doc_products, then try doc_inventory with an explicit version."
    )


@mcp.tool()
async def doc_inventory(product: str, version: str) -> str:
    """List all documentation books (slugs + titles) for a Red Hat product and version.

    product: product slug (e.g. 'openshift_container_platform', alias 'ocp').
    version: version as on docs.redhat.com (e.g. '4.17', '9.6', '10').
    Returns a numbered list of 'slug — title' lines to feed into doc_notebook/doc_download.
    """
    async with Docs() as d:
        _, base, books = await d.inventory(product, version)
    lines = [
        f"{i}. {b.slug} — {b.title} [{'html' if b.kind == 'portal' else 'pdf'}]"
        for i, b in enumerate(books, 1)
    ]
    return f"{base}\n" + "\n".join(lines)


@mcp.tool()
async def doc_download(
    product: str,
    version: str,
    books: str = "",
    out_dir: str = "",
    proxy: str = "",
) -> str:
    """Download documentation books from docs.redhat.com.

    Legacy books download as whole-book PDFs; new-portal books (e.g. RHEL 10)
    download as markdown (their whole-section PDFs are on a private S3).
    books: comma-separated slugs (empty = ALL books).
    out_dir: target directory (default ~/.cache/doc2notebook/downloads).
    proxy: egress proxy (docs.redhat.com blocks datacenter IPs; e.g. 'http://host:port').
    Returns summary + file paths.
    """
    from .cli import _download_selected, _inventory

    out = Path(out_dir).expanduser() if out_dir else Path.home() / ".cache" / "doc2notebook" / "downloads"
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
    return f"downloaded {len(paths)} files to {out}\n{body}{fail}"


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

    product: product slug (e.g. 'openshift_container_platform', 'rhel', 'odf')
    version: e.g. '4.17', '9.6', '10'
    books: comma-separated slugs (empty = ALL books)
    name: notebook name (default: product + version); multiple notebooks get (i/N) suffixes
    mode: 'urls' (NotebookLM fetches the docs — PDF URLs for legacy books, HTML
          pages for new-portal books; default) or 'files' (download PDFs/markdown
          locally and upload them; needs egress, possibly --proxy)
    per: max sources per notebook (0 = account limit)
    proxy: egress proxy for docs.redhat.com (needed for 'files' mode from datacenter IPs)
    Returns notebook URLs. Note: requires one-time `doc2notebook login`.
    """
    from .cli import _download_selected, _inventory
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
        out = Path.home() / ".cache" / "doc2notebook" / "downloads" / resolve_product(product) / version
        _, failed = await _download_selected(sel, out, workers=5, proxy=proxy)
        files = {}
        for b in sel:
            p = out / (b.pdf_filename or f"{b.slug}.md")
            if p.exists():
                files[b.slug] = p
        sel = [b for b in sel if b.slug in files]
    else:
        async with Docs(proxy=proxy or None) as d:
            await d.resolve_pdfs(sel)
        sel = [b for b in sel if (b.pdf_url if b.kind == "legacy" else b.html_url)]
    if not sel:
        return "no usable books (no ingestable sources found)"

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