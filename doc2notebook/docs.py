"""Discovery + download of Red Hat documentation (docs.redhat.com).

docs.redhat.com sits behind Akamai and rejects non-browser clients, so all
fetches go through a real Chromium (Playwright). If that fails, the landing
page falls back to the r.jina.ai reader proxy.

URL scheme (empirically verified):
  landing : https://docs.redhat.com/en/documentation/{product}/{version}/
  book    : https://docs.redhat.com/en/documentation/{product}/{version}/html/{slug}
  book pdf: https://docs.redhat.com/en/documentation/{product}/{version}/pdf/{slug}/{Product}-{version}-{Title}-en-US.pdf
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from playwright.async_api import BrowserContext, async_playwright

log = logging.getLogger("doc2notebook.docs")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36"
)

PRODUCT_ALIASES = {
    "openshift": "openshift_container_platform",
    "ocp": "openshift_container_platform",
    "rhel": "red_hat_enterprise_linux",
    "ros": "red_hat_openshift_data_foundation",
}


@dataclass
class Book:
    slug: str
    title: str
    html_url: str
    pdf_url: str | None = None
    pdf_resolved: bool = False
    base: str = ""        # https://docs.redhat.com/en/documentation/{product}/{version}
    version: str = ""
    product_name: str = ""

    @property
    def pdf_filename(self) -> str | None:
        if self.pdf_url:
            return self.pdf_url.rsplit("/", 1)[-1]
        return None

    @property
    def label(self) -> str:
        return f"{self.title} [{self.slug}]"


def resolve_product(product: str) -> str:
    return PRODUCT_ALIASES.get(product.lower(), product)


def landing_url(product: str, version: str) -> str:
    return f"https://docs.redhat.com/en/documentation/{product}/{version}/"


class Docs:
    """Async client for docs.redhat.com backed by a real Chromium."""

    def __init__(
        self,
        headless: bool = True,
        workers: int = 5,
        use_jina_fallback: bool = True,
        proxy: str | None = None,
    ):
        """proxy: e.g. 'http://user:pass@host:port' for the Chromium context
        (docs.redhat.com blocks datacenter IPs; use an egress proxy when needed)."""
        self.headless = headless
        self.workers = max(1, workers)
        self.use_jina_fallback = use_jina_fallback
        self.proxy = proxy
        self.product_name: str | None = None
        self._base: str | None = None
        self._version: str | None = None
        self._pw = None
        self._browser = None
        self._ctx: BrowserContext | None = None
        self._httpx: httpx.AsyncClient | None = None

    async def __aenter__(self) -> "Docs":
        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(headless=self.headless)
        kwargs = {"user_agent": UA, "accept_downloads": True}
        if self.proxy:
            kwargs["proxy"] = {"server": self.proxy}
        self._ctx = await self._browser.new_context(**kwargs)
        self._httpx = httpx.AsyncClient(timeout=90, follow_redirects=True)
        self.product_name: str | None = None
        self._base: str | None = None
        self._version: str | None = None
        return self

    async def __aexit__(self, *exc) -> None:
        if self._httpx:
            await self._httpx.aclose()
        if self._browser:
            await self._browser.close()
        if self._pw:
            await self._pw.stop()

    # ------------------------------------------------------------------ fetch

    async def fetch_html(self, url: str) -> str:
        """Fetch a page: Playwright first, r.jina.ai fallback."""
        last_err: Exception | None = None
        if self._ctx is not None:
            try:
                r = await self._ctx.request.get(url, timeout=60_000)
                ctype = r.headers.get("content-type", "")
                if r.status == 200 and ("text/html" in ctype or r.text()[:15].lstrip().startswith("<")):
                    return await r.text()
                last_err = RuntimeError(f"playwright fetch {url} -> HTTP {r.status} ({ctype})")
            except Exception as e:  # noqa: BLE001
                last_err = e
        if self.use_jina_fallback and self._httpx is not None:
            try:
                j = await self._httpx.get(f"https://r.jina.ai/{url}")
                if j.status_code == 200 and j.text.strip():
                    log.warning("playwright failed (%s); used jina proxy for %s", last_err, url)
                    return j.text
                last_err = last_err or RuntimeError(f"jina fetch {url} -> HTTP {j.status_code}")
            except Exception as e:  # noqa: BLE001
                last_err = last_err or e
        raise RuntimeError(f"could not fetch {url}: {last_err}")

    async def fetch_pdf(self, url: str) -> bytes:
        assert self._ctx is not None
        r = await self._ctx.request.get(url, timeout=180_000)
        body = await r.body()
        if r.status != 200 or not body.startswith(b"%PDF"):
            ctype = r.headers.get("content-type", "?")
            raise RuntimeError(f"PDF fetch failed: HTTP {r.status} ({ctype}), {len(body)} bytes from {url}")
        return body

    # --------------------------------------------------------------- inventory

    async def inventory(self, product: str, version: str) -> tuple[str, str, list[Book]]:
        """Return (product, base_url, books)."""
        product = resolve_product(product)
        base = f"https://docs.redhat.com/en/documentation/{product}/{version}"
        self._base = base
        self._version = version
        html = await self.fetch_html(f"{base}/")
        # landing title: "OpenShift Container Platform | 4.17"
        t = _page_title(html)
        if t:
            self.product_name = [p.strip() for p in t.split("|")][0] or None
        slugs = sorted(
            set(
                re.findall(
                    rf"/en/documentation/{re.escape(product)}/{re.escape(version)}/html/([a-z0-9_\-]+)",
                    html,
                )
            )
        )
        if not slugs:
            raise RuntimeError(
                f"no books found for {product}/{version} — check the product slug or version "
                f"(landing: {landing_url(product, version)})"
            )
        titles = _extract_titles(html, slugs)
        books = [
            Book(
                slug=s,
                title=titles.get(s, _prettify(s)),
                html_url=f"{base}/html/{s}",
                base=base,
                version=version,
                product_name=self.product_name or "",
            )
            for s in slugs
        ]
        return product, base, books

    async def resolve_pdf(self, book: Book) -> str | None:
        """Resolve the whole-book PDF URL for a book.

        The docs server serves the correct PDF from /pdf/{slug}/ regardless of the
        filename (verified empirically), so the URL is built from the slug and then
        verified (via the jina reader when direct fetch is blocked). If a real browser
        can reach the site, the canonical link on the book page is preferred.
        """
        if book.pdf_resolved:
            return book.pdf_url
        book.pdf_resolved = True

        # 1) canonical link on the book page (only when direct fetch works —
        #   on blocked machines this would burn a jina call for nothing)
        if self._ctx is not None:
            try:
                r = await self._ctx.request.get(book.html_url, timeout=30_000)
                if r.status == 200:
                    html = await r.text()
                    links = re.findall(r'href="([^"]+?/pdf/[^"]+?\.pdf)"', html)
                    if not links:
                        links = re.findall(r'\]\(([^)]+?/pdf/[^)]+?\.pdf)\)', html)
                    if links:
                        pick = links[0]
                        book.pdf_url = pick if pick.startswith("http") else "https://docs.redhat.com" + pick
                        return book.pdf_url
            except Exception as e:  # noqa: BLE001
                log.debug("book page fetch failed for %s: %s", book.slug, e)

        # 2) construct from slug (filename is ignored by the server) + verify
        base = book.base or self._base
        version = book.version or self._version
        if not base or not version:
            return None
        product = (book.product_name or self.product_name or book.slug.split("_")[0]).replace(" ", "_")
        fname = f"{product}-{version}-{book.slug}-en-US.pdf"
        candidate = f"{base}/pdf/{book.slug}/{fname}"
        if await self._url_exists(candidate):
            book.pdf_url = candidate
        else:
            log.warning("no PDF for %s (tried %s)", book.slug, candidate)
        return book.pdf_url

    async def _url_exists(self, url: str) -> bool:
        """Cheap existence check: via jina reader when the site blocks us."""
        if self._ctx is not None:
            try:
                r = await self._ctx.request.get(url, timeout=30_000)
                if r.status == 200:
                    head = (await r.body())[:5]
                    return head.startswith(b"%PDF") or "pdf" in (r.headers.get("content-type") or "")
                if r.status == 404:
                    return False
            except Exception:  # noqa: BLE001
                pass
        if self.use_jina_fallback and self._httpx is not None:
            import asyncio as _aio

            for attempt in range(3):
                try:
                    j = await self._httpx.get(f"https://r.jina.ai/{url}", timeout=90)
                    if j.status_code == 429:  # rate limited -> retry, then assume ok
                        await _aio.sleep(10 * (attempt + 1))
                        continue
                    if j.status_code == 404:
                        return False
                    text = j.text
                    if "Page not found" in text[:400]:
                        return False
                    return j.status_code == 200 and ("Pages" in text[:400] or len(text) > 500)
                except Exception as e:  # noqa: BLE001
                    log.warning("url check failed for %s: %s", url, e)
                    return True  # cannot verify -> assume ok
        return True  # cannot verify -> assume ok

    async def resolve_pdfs(self, books: list[Book]) -> int:
        """Resolve PDF URLs concurrently. Returns count of books with a PDF."""
        sem = asyncio.Semaphore(self.workers)

        async def one(b: Book) -> None:
            async with sem:
                await self.resolve_pdf(b)

        await asyncio.gather(*(one(b) for b in books))
        return sum(1 for b in books if b.pdf_url)

    # --------------------------------------------------------------- download

    async def download(self, book: Book, out_dir: Path) -> Path | None:
        """Download one book's PDF (no-op + None if not found)."""
        url = await self.resolve_pdf(book)
        if not url:
            return None
        body = await self.fetch_pdf(url)
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / (book.pdf_filename or f"{book.slug}.pdf")
        if path.exists() and path.stat().st_size == len(body):
            return path  # already there
        path.write_bytes(body)
        return path

    async def download_many(
        self, books: list[Book], out_dir: Path, progress_cb=None
    ) -> tuple[list[Path], list[str]]:
        """Download concurrently. Returns (paths, failed_slugs)."""
        sem = asyncio.Semaphore(self.workers)
        paths: list[Path] = []
        failed: list[str] = []
        done = 0
        total = len(books)

        async def one(b: Book) -> None:
            nonlocal done
            async with sem:
                try:
                    p = await self.download(b, out_dir)
                except Exception as e:  # noqa: BLE001
                    log.warning("download failed for %s: %s", b.slug, e)
                    p = None
            done += 1
            if p:
                paths.append(p)
            else:
                failed.append(b.slug)
            if progress_cb:
                progress_cb(done, total, b.label, p)

        await asyncio.gather(*(one(b) for b in books))
        return paths, failed


# ----------------------------------------------------------------- helpers


def _prettify(slug: str) -> str:
    return slug.replace("_", " ").strip().title()


def _page_title(text: str) -> str:
    """Extract a page title from jina markdown ('Title: ...') or raw HTML."""
    m = re.search(r"^Title:\s*(.+)$", text, re.M)
    if m:
        return m.group(1).strip()
    m = re.search(r"<title[^>]*>(.*?)</title>", text, re.S | re.I)
    if m:
        return m.group(1).strip()
    return ""


def _extract_titles(html: str, slugs: list[str]) -> dict[str, str]:
    """Try to pull human titles from the landing page markup (best effort)."""
    titles: dict[str, str] = {}
    for slug in slugs:
        # anchor text right after a link to the book
        m = re.search(
            rf'href="[^"]*?/html/{re.escape(slug)}/?"[^>]*>\s*([^<>]{{3,90}}?)\s*<',
            html,
        )
        if m:
            t = m.group(1).strip()
            if t and not t.lower().startswith("http"):
                titles[slug] = t
    return titles