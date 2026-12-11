"""doc2notebook CLI — Red Hat docs -> Gemini Notebook (NotebookLM) automation."""
from __future__ import annotations

import asyncio
import logging
import re
import subprocess
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from . import __version__
from .docs import Book, Docs, ProductInfo, resolve_product

app = typer.Typer(
    help="Build Gemini Notebook notebooks from Red Hat documentation (any product).",
    no_args_is_help=True,
    add_completion=False,
)
console = Console()
log = logging.getLogger("doc2notebook")

DEFAULT_OUT = Path.home() / ".cache" / "doc2notebook" / "downloads"


@app.command()
def products():
    """List every product documented on docs.redhat.com (slug, name, latest version)."""
    async def _p() -> list[ProductInfo]:
        async with Docs() as d:
            return await d.list_products()

    infos = asyncio.run(_p())
    table = Table(title=f"{len(infos)} products — https://docs.redhat.com", show_lines=False)
    table.add_column("slug", style="cyan")
    table.add_column("name")
    table.add_column("latest", justify="right")
    for p in infos:
        table.add_row(p.slug, p.name, p.latest_version)
    console.print(table)
    console.print("[dim]then: doc2notebook versions <slug>  ·  doc2notebook inventory <slug> <version>[/dim]")


def _select(books: list[Book], books_arg: str, all_flag: bool) -> list[Book]:
    if books_arg:
        wanted = [s.strip() for s in books_arg.split(",") if s.strip()]
        known = {b.slug for b in books}
        sel = [b for b in books if b.slug in wanted]
        unknown = [s for s in wanted if s not in known]
        if unknown:
            console.print(f"[yellow]unknown slugs skipped: {', '.join(unknown)}[/yellow]")
        if not sel:
            console.print("[red]no matching books (see `doc2notebook inventory`)[/red]")
            raise typer.Exit(1)
        return sel
    if all_flag:
        return books
    console.print("[red]select books with --books slug1,slug2 or --all[/red]")
    raise typer.Exit(1)


def _default_name(product: str, version: str) -> str:
    return f"{resolve_product(product).replace('_', ' ').title()} {version}"


async def _resolve_only(books: list[Book], workers: int, proxy: str = "") -> list[Book]:
    """Resolve PDF URLs and keep only books with an ingestable URL
    (legacy: a whole-book PDF; portal: the SSR HTML page)."""
    async with Docs(workers=workers, proxy=proxy or None) as d:
        await d.resolve_pdfs(books)
    return [b for b in books if (b.pdf_url if b.kind == "legacy" else b.html_url)]


async def _inventory(product: str, version: str, proxy: str = "") -> tuple[str, str, list[Book]]:
    async with Docs(proxy=proxy or None) as d:
        return await d.inventory(product, version)


async def _download_selected(
    books: list[Book], out: Path, workers: int, proxy: str = ""
) -> tuple[list[Path], list[str]]:
    """Download books: whole-book PDFs (legacy) or markdown of the SSR page
    (portal books / legacy books without a PDF)."""
    async with Docs(workers=workers, proxy=proxy or None) as d:
        if any(b.kind == "legacy" for b in books):
            await d.resolve_pdfs(books)
        as_md = [b.slug for b in books if not b.pdf_url]
        if as_md:
            shown = ", ".join(as_md[:8]) + ("…" if len(as_md) > 8 else "")
            console.print(f"[yellow]no plain-URL PDF for {len(as_md)} book(s) — downloading as markdown: {shown}[/yellow]")
        done = 0

        def cb(i: int, total: int, label: str, path: Path | None) -> None:
            nonlocal done
            done = i
            mark = "[green]✓[/green]" if path else "[red]✗[/red]"
            console.print(f"  {mark} ({i}/{total}) {label}")

        return await d.download_many(books, out, progress_cb=cb)


@app.command()
def versions(product: str):
    """List the versions of a product shown on its docs.redhat.com landing page."""
    async def _v() -> tuple[str, list[str]]:
        async with Docs() as d:
            return await d.list_versions(product)

    name, vs = asyncio.run(_v())
    if vs:
        console.print(f"[bold]{name}[/bold] — versions: [cyan]{', '.join(vs)}[/cyan]")
    else:
        console.print(f"[bold]{name}[/bold] — no version picker on the landing page.")
        console.print("[dim]check the latest version with `doc2notebook products`, then probe versions directly, e.g.:[/dim]")
        console.print(f"[dim]  doc2notebook inventory {resolve_product(product)} <version>[/dim]")


@app.command()
def inventory(product: str, version: str):
    """List all documentation books for a product + version."""
    _, base, books = asyncio.run(_inventory(product, version))
    table = Table(title=f"Books — {base}", show_lines=False)
    table.add_column("#", justify="right")
    table.add_column("slug", style="cyan")
    table.add_column("title")
    table.add_column("type", justify="center")
    for i, b in enumerate(books, 1):
        table.add_row(str(i), b.slug, b.title, "html" if b.kind == "portal" else "pdf")
    console.print(table)
    console.print(f"[dim]{len(books)} books — select with: doc2notebook notebook {product} {version} --books slug1,slug2 or --all[/dim]")


@app.command()
def download(
    product: str,
    version: str,
    out: Path = typer.Option(Path("."), help="output directory"),
    books: str = typer.Option("", "--books", help="comma-separated slugs (see inventory)"),
    all_books: bool = typer.Option(False, "--all", help="download every book"),
    workers: int = typer.Option(5, help="parallel downloads"),
    proxy: str = typer.Option("", help="egress proxy for docs.redhat.com, e.g. http://host:port"),
):
    """Download documentation books to a directory (PDFs for legacy docs,
    markdown for portal books)."""
    _, _, all_books_ = asyncio.run(_inventory(product, version, proxy))
    sel = _select(all_books_, books, all_books)
    out = out / resolve_product(product) / version
    console.print(f"downloading [bold]{len(sel)}[/bold] books to [cyan]{out}[/cyan] ...")
    paths, failed = asyncio.run(_download_selected(sel, out, workers, proxy))
    console.print(f"[green]done: {len(paths)} files[/green]")
    if failed:
        console.print(f"[yellow]failed: {', '.join(failed)}[/yellow]")


@app.command()
def notebook(
    product: str,
    version: str,
    books: str = typer.Option("", "--books", help="comma-separated slugs (see inventory)"),
    all_books: bool = typer.Option(False, "--all", help="use every book"),
    name: str = typer.Option("", help="notebook name (default: product + version)"),
    mode: str = typer.Option("urls", help="urls=NotebookLM fetches PDF URLs (default, no local download) | files=download PDFs locally and upload (needs unblocked egress or --proxy)"),
    per: int = typer.Option(0, help="max sources per notebook (default: account limit)"),
    out: Path = typer.Option(DEFAULT_OUT, help="where PDFs are downloaded in files mode"),
    workers: int = typer.Option(5, help="parallel downloads (files mode)"),
    proxy: str = typer.Option("", help="egress proxy for docs.redhat.com, e.g. http://host:port"),
):
    """Create notebook(s) from the selected docs: inventory -> download -> upload."""
    _, _, all_books_ = asyncio.run(_inventory(product, version, proxy))
    sel = _select(all_books_, books, all_books)
    name = name or _default_name(product, version)
    files: dict[str, Path] = {}
    if mode == "files":
        out = out / resolve_product(product) / version
        console.print(f"downloading [bold]{len(sel)}[/bold] books to [cyan]{out}[/cyan] ...")
        _, failed = asyncio.run(_download_selected(sel, out, workers, proxy))
        files = {}
        for b in sel:
            p = out / (b.pdf_filename or f"{b.slug}.md")
            if p.exists():
                files[b.slug] = p
        if failed:
            console.print(f"[yellow]skipping (not downloaded): {', '.join(failed)}[/yellow]")
            sel = [b for b in sel if b.slug in files]
        if not files:
            console.print("[red]nothing downloaded — aborting[/red]")
            raise typer.Exit(1)
    else:
        sel = asyncio.run(_resolve_only(sel, workers, proxy))
        if not sel:
            console.print("[red]no ingestable sources found — aborting[/red]")
            raise typer.Exit(1)

    from .notebook import build_notebooks

    console.print(f"building notebook(s) [bold]{name}[/bold] ({mode} mode) ...")
    report = asyncio.run(build_notebooks(sel, name, files=files, mode=mode, per=per or None))
    table = Table(title="Notebooks created")
    table.add_column("name")
    table.add_column("sources", justify="right")
    table.add_column("url", style="blue", overflow="fold")
    for r in report.results:
        table.add_row(r.name, f"{len(r.added)}/{len(r.added) + len(r.failed)}", r.url)
    console.print(table)
    if report.source_limit:
        console.print(f"[dim]account source limit: {report.source_limit} (tier {report.tier})[/dim]")
    all_failed = [s for r in report.results for s in r.failed]
    if all_failed:
        console.print(f"[yellow]sources failed: {', '.join(all_failed)}[/yellow]")
        console.print("[dim]hint: very large books may exceed the per-source limit; split with --per or exclude them[/dim]")


@app.command()
def status(notebook_ref: str):
    """Show source processing status of a notebook (id or full URL)."""
    m = re.search(r"notebook/([A-Za-z0-9\-_]+)", notebook_ref)
    nb_id = m.group(1) if m else notebook_ref
    from collections import Counter

    async def _s() -> None:
        from notebooklm import NotebookLMClient

        async with NotebookLMClient.from_storage() as client:
            nbs = {nb.id: nb for nb in await client.notebooks.list()}
            nb = nbs.get(nb_id)
            title = nb.title if nb else nb_id
            srcs = await client.sources.list(nb_id)
            c = Counter(str(s.status).replace("SourceStatus.", "") for s in srcs)
            console.print(f"[bold]{title}[/bold] ({nb_id}) — {len(srcs)} sources: {dict(c)}")
            bad = [s for s in srcs if "ERROR" in str(s.status)]
            for s in bad[:20]:
                console.print(
                    f"  [red]ERROR[/red] {(getattr(s, 'title', '') or '?')[:70]} "
                    f"[dim]{(getattr(s, 'url', '') or '')[-50:]}[/dim]"
                )
            if len(bad) > 20:
                console.print(f"  ... and {len(bad) - 20} more errors")

    asyncio.run(_s())


@app.command()
def ask(notebook_ref: str, question: str):
    """Ask a question to an existing notebook (id or full URL)."""
    m = re.search(r"notebook/([A-Za-z0-9\-_]+)", notebook_ref)
    nb_id = m.group(1) if m else notebook_ref

    async def _q() -> str:
        from notebooklm import NotebookLMClient

        async with NotebookLMClient.from_storage() as client:
            res = await client.chat.ask(nb_id, question)
            return res.answer

    answer = asyncio.run(_q())
    console.print(answer)


@app.command()
def login():
    """Open the one-time Google sign-in for NotebookLM (Playwright window)."""
    bin_ = Path(sys.executable).parent / "notebooklm"
    if not bin_.exists():
        console.print(f"[red]notebooklm CLI not found at {bin_}[/red]")
        raise typer.Exit(1)
    console.print("a Chromium window will open — sign in with your Google account ...")
    raise typer.Exit(subprocess.run([str(bin_), "login"]).returncode)


if __name__ == "__main__":
    app()