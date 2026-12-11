"""Discovery + download of Red Hat documentation (docs.redhat.com), any product.

docs.redhat.com sits behind Akamai and rejects non-browser clients from
datacenter IPs, so fetches go through a real Chromium (Playwright) when
possible, and fall back to the r.jina.ai reader proxy (markdown or raw HTML).

Two portal generations coexist, both handled transparently:

  legacy books (OCP, RHEL <= 9, ODF, EAP, ...)
      landing : https://docs.redhat.com/en/documentation/{product}/{version}/
      book    : .../{product}/{version}/html/{slug}
      book pdf: .../{product}/{version}/pdf/{slug}/{filename}
                (the server serves the whole-book PDF from /pdf/{slug}/
                regardless of the filename — verified empirically)

  portal books (new task-oriented docs, e.g. RHEL 10)
      book    : .../{product}/{version}/{section}-{slug}   (SSR HTML page)
      The whole-section PDFs live on a private S3 (403 for plain URL
      fetches, so NotebookLM cannot ingest them). Instead we ingest the
      SSR book pages directly (urls mode) or their markdown (files mode).

The product index lives at https://docs.redhat.com/en/documentation/
(redirects to /en/products) and lists every product with its latest
version — used by `doc2notebook products`.
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from pathlib import Path

import httpx
from playwright.async_api import BrowserContext, async_playwright

log = logging.getLogger("doc2notebook.docs")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36"
)

DIRECTORY_URL = "https://docs.redhat.com/en/documentation/"

PRODUCT_ALIASES = {
    "openshift": "openshift_container_platform",
    "ocp": "openshift_container_platform",
    "rhel": "red_hat_enterprise_linux",
    "odf": "red_hat_openshift_data_foundation",
    "ros": "red_hat_openshift_data_foundation",
    "eap": "red_hat_jboss_enterprise_application_platform",
    "amq": "red_hat_amq",
    "satellite": "red_hat_satellite",
}


@dataclass
class ProductInfo:
    slug: str
    name: str
    latest_version: str = ""


@dataclass
class Book:
    slug: str
    title: str
    html_url: str
    pdf_url: str | None = None
    base: str = ""        # https://docs.redhat.com/en/documentation/{product}/{version}
    version: str = ""
    product_name: str = ""
    kind: str = "legacy"  # "legacy" (whole-book PDFs) | "portal" (SSR HTML pages)
    pdf_resolved: bool = False

    @property
    def ingest_url(self) -> str:
        """What to hand to NotebookLM in urls mode: PDF if available, else the HTML page."""
        return self.pdf_url or self.html_url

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


def product_landing_url(product: str) -> str:
    return f"https://docs.redhat.com/en/documentation/{product}/"


class Docs:
    """Async client for docs.redhat.com backed by a real Chromium + jina fallback."""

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
        """Fetch a page as Jina markdown (reliable from anywhere; used for the
        product directory and the version picker)."""
        last_err: Exception | None = None
        if self.use_jina_fallback and self._httpx is not None:
            try:
                j = await self._httpx.get(f"https://r.jina.ai/{url}", timeout=120)
                if j.status_code == 200 and j.text.strip():
                    return j.text
                last_err = RuntimeError(f"jina fetch {url} -> HTTP {j.status_code}")
            except Exception as e:  # noqa: BLE001
                last_err = e
        if self._ctx is not None:
            try:
                r = await self._ctx.request.get(url, timeout=60_000)
                if r.status == 200:
                    return await r.text()
                last_err = last_err or RuntimeError(f"playwright fetch {url} -> HTTP {r.status}")
            except Exception as e:  # noqa: BLE001
                last_err = last_err or e
        raise RuntimeError(f"could not fetch {url}: {last_err}")

    async def fetch_html_raw(self, url: str) -> str:
        """Fetch a page as raw HTML: real Chromium first, jina raw-HTML fallback."""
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
                j = await self._httpx.get(
                    f"https://r.jina.ai/{url}",
                    headers={"X-Return-Format": "html"},
                    timeout=120,
                )
                if j.status_code == 200 and j.text.strip():
                    log.warning("playwright failed (%s); used jina raw HTML for %s", last_err, url)
                    return j.text
                last_err = last_err or RuntimeError(f"jina fetch {url} -> HTTP {j.status_code}")
            except Exception as e:  # noqa: BLE001
                last_err = last_err or e
        raise RuntimeError(f"could not fetch {url}: {last_err}")

    async def fetch_markdown(self, url: str) -> str:
        """Fetch a page as markdown via jina (for 'files mode' on portal books)."""
        assert self._httpx is not None
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                j = await self._httpx.get(f"https://r.jina.ai/{url}", timeout=120)
                if j.status_code == 429:  # rate limited -> back off
                    await asyncio.sleep(10 * (attempt + 1))
                    continue
                if j.status_code == 200 and j.text.strip():
                    if "Page not found" in j.text[:300]:
                        last_err = RuntimeError(f"jina fetch {url} -> 404 content")
                        break
                    return j.text
                last_err = RuntimeError(f"jina fetch {url} -> HTTP {j.status_code}")
                break
            except Exception as e:  # noqa: BLE001
                last_err = e
                await asyncio.sleep(5 * (attempt + 1))
        raise RuntimeError(f"could not fetch markdown for {url}: {last_err}")

    async def fetch_pdf(self, url: str) -> bytes:
        assert self._ctx is not None
        r = await self._ctx.request.get(url, timeout=180_000)
        body = await r.body()
        if r.status != 200 or not body.startswith(b"%PDF"):
            ctype = r.headers.get("content-type", "?")
            raise RuntimeError(f"PDF fetch failed: HTTP {r.status} ({ctype}), {len(body)} bytes from {url}")
        return body

    # ---------------------------------------------------------------- products

    async def list_products(self) -> list[ProductInfo]:
        """All products on docs.redhat.com, with name and latest version
        (from the product directory page)."""
        md = await self.fetch_html(DIRECTORY_URL)
        pat = re.compile(
            r"\[([^\]]{2,120}?)\]\(https://docs\.redhat\.com/en/documentation/([a-z0-9_.\-]+)/([^)/]+)\)"
        )
        out: list[ProductInfo] = []
        seen: set[str] = set()
        for name, slug, ver in pat.findall(md):
            if slug in seen:
                continue
            seen.add(slug)
            out.append(ProductInfo(slug=slug, name=name.strip(), latest_version=ver))
        out.sort(key=lambda p: p.name.lower())
        return out

    async def list_versions(self, product: str) -> tuple[str, list[str]]:
        """(product_name, versions) from the product landing's version picker.

        The new portal lists major versions as plain text after 'Version';
        legacy landings have no picker, in which case versions may come back
        empty (use the latest version from `list_products`)."""
        product = resolve_product(product)
        md = await self.fetch_html(product_landing_url(product))
        title = _page_title(md)
        name = [p.strip() for p in title.split("|")][0] if title else product
        versions: list[str] = []
        lines = md.splitlines()
        for i, line in enumerate(lines):
            if line.strip() == "Version":
                for nxt in lines[i + 1 : i + 25]:
                    t = nxt.strip()
                    if re.fullmatch(r"\d[\w.\-]*", t) and t.lower() != "version":
                        versions.append(t)
                    elif versions or t:
                        break
                break
        return name, versions

    # --------------------------------------------------------------- inventory

    async def inventory(self, product: str, version: str) -> tuple[str, str, list[Book]]:
        """Return (product, base_url, books) for either portal generation."""
        product = resolve_product(product)
        base = f"https://docs.redhat.com/en/documentation/{product}/{version}"
        self._base = base
        self._version = version
        raw = await self.fetch_html_raw(f"{base}/")
        # landing title: "OpenShift Container Platform | 4.17"
        t = _page_title(raw)
        if t:
            self.product_name = [p.strip() for p in t.split("|")][0] or None

        legacy_slugs = sorted(
            set(
                re.findall(
                    rf"/en/documentation/{re.escape(product)}/{re.escape(version)}/html/([a-z0-9_\-]+)",
                    raw,
                )
            )
        )
        # drop non-book links that look like version fragments (e.g. /html/9)
        legacy_slugs = [
            s for s in legacy_slugs
            if s != version and not re.fullmatch(r"\d[\d.]*", s)
        ]
        if legacy_slugs:
            titles = _extract_titles(raw, legacy_slugs)
            books = [
                Book(
                    slug=s,
                    title=titles.get(s) or _prettify(s),
                    html_url=f"{base}/html/{s}",
                    base=base,
                    version=version,
                    product_name=self.product_name or "",
                )
                for s in legacy_slugs
            ]
        else:
            books = _extract_portal_books(raw, base, product, version, self.product_name or "")
        if not books:
            raise RuntimeError(
                f"no books found for {product}/{version} — check the product slug or version "
                f"(landing: {landing_url(product, version)})"
            )
        return product, base, books

    # --------------------------------------------------------------- pdf resolve

    async def resolve_pdf(self, book: Book) -> str | None:
        """Resolve the whole-book PDF URL (legacy books only).

        The docs server serves the correct PDF from /pdf/{slug}/ regardless of the
        filename (verified empirically), so the URL is built from the slug and then
        verified (via the jina reader when direct fetch is blocked). If a real browser
        can reach the site, the canonical link on the book page is preferred.
        Portal books have no plain-URL PDF (private S3) -> None.
        """
        if book.kind != "legacy":
            return None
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
        """Download one book: whole-book PDF (legacy) or markdown of the SSR
        page (portal / books without a PDF). Returns None if nothing found."""
        if book.pdf_url:
            body = await self.fetch_pdf(book.pdf_url)
            out_dir.mkdir(parents=True, exist_ok=True)
            path = out_dir / (book.pdf_filename or f"{book.slug}.pdf")
            if path.exists() and path.stat().st_size == len(body):
                return path  # already there
            path.write_bytes(body)
            return path
        # no plain-URL PDF (portal books, or legacy book without a PDF):
        # fetch the page as markdown and store it as a .md document
        md = await self.fetch_markdown(book.html_url)
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"{book.slug}.md"
        if not path.exists():
            path.write_text(md, encoding="utf-8")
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
    # portal slugs carry a section prefix: install-install_rhel_on_local_systems
    s = slug.split("-", 1)[1] if "-" in slug else slug
    return s.replace("_", " ").strip().title()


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


def _extract_portal_books(
    html: str, base: str, product: str, version: str, product_name: str
) -> list[Book]:
    """Extract the top-level (book-level) entries of the new portal's TOC.

    Structure (Nuxt SSR): each TOC section is a <ul class="topic-toc-panel-list">;
    its DIRECT <li> children are the books of that section, deeper items are
    chapters. A book's link is the first anchor in its li, before any nested <ul>.
    """
    out: list[Book] = []
    seen: set[str] = set()
    link_pat = re.compile(
        rf'href="(/en/documentation/{re.escape(product)}/{re.escape(version)}/[^"]+)"[^>]*>([^<]{{2,150}}?)</a>'
    )
    for pm in re.finditer(r'<ul class="topic-toc-panel-list"', html):
        seg = html[pm.end() :]
        # bound the segment to this <ul> (depth-matching)
        depth, end = 1, None
        for um in re.finditer(r"<ul\b|</ul>", seg):
            depth += 1 if um.group(0).startswith("<ul") else -1
            if depth == 0:
                end = um.end()
                break
        seg = seg[: end or 400_000]
        # walk direct <li> children only
        li_depth = 0
        for lm in re.finditer(r"<li\b[^>]*>|</li>", seg):
            tok = lm.group(0)
            if tok.startswith("<li"):
                if li_depth == 0:
                    start = lm.end()
                li_depth += 1
            else:
                li_depth -= 1
                if li_depth == 0:
                    chunk = seg[start : lm.start()]
                    head = chunk.split("<ul", 1)[0]  # before nested chapters
                    a = link_pat.search(head)
                    if a:
                        href, title = a.group(1), a.group(2).strip()
                        slug = href.rsplit("/", 1)[-1]
                        if slug not in seen:
                            seen.add(slug)
                            out.append(
                                Book(
                                    slug=slug,
                                    title=title or _prettify(slug),
                                    html_url="https://docs.redhat.com" + href,
                                    base=base,
                                    version=version,
                                    product_name=product_name,
                                    kind="portal",
                                )
                            )
    return out