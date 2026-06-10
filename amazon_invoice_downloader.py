#!/usr/bin/env python3
"""Download Amazon order invoices as PDFs using a real browser profile.

The script does not bypass Amazon login, MFA, or bot checks. Run it headful the
first time, sign in normally, and it will reuse that browser profile later.
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable
from urllib.parse import parse_qs, urljoin, urlparse

if TYPE_CHECKING:
    from playwright.sync_api import BrowserContext, Page
else:
    BrowserContext = Any
    Page = Any


LOG_FILE: Path | None = None


class InvoiceDownloadError(RuntimeError):
    pass


TimeoutErrorType: type[Exception] = TimeoutError


INVOICE_TEXT = re.compile(r"\binvoice\b", re.IGNORECASE)
INVOICE_MENU_HREF = re.compile(r"/invoice/popover", re.IGNORECASE)
DOCUMENT_HREF = re.compile(r"(print\.html|documents/download|generated_invoices|invoice\.pdf|/invoice/)", re.IGNORECASE)
DOCUMENT_TEXT = re.compile(r"(printable order summary|invoice(?:\s+\d+)?|warranty\s*/?\s*pslip|warranty|pslip)", re.IGNORECASE)
NON_DOCUMENT_TEXT = re.compile(r"(gift receipt|share gift|return|review|buy again)", re.IGNORECASE)
ORDER_ID = re.compile(r"\b(?:[A-Z0-9]{3}-\d{7}-\d{7}|\d{17})\b")
ORDER_DATE = re.compile(
    r"(?:order\s+placed|ordered\s+on)\s+([A-Za-z]+\s+\d{1,2},\s+\d{4}|\d{1,2}\s+[A-Za-z]+\s+\d{4})",
    re.IGNORECASE,
)


MARKETPLACES = {
    "amazon.com": "https://www.amazon.com",
    "amazon.in": "https://www.amazon.in",
    "amazon.co.uk": "https://www.amazon.co.uk",
    "amazon.ca": "https://www.amazon.ca",
    "amazon.de": "https://www.amazon.de",
}


@dataclass(frozen=True)
class InvoiceLink:
    url: str
    label: str
    order_id: str | None
    order_date: str | None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Log in to Amazon, find order invoice links, and save them as PDFs."
    )
    parser.add_argument(
        "--marketplace",
        default="amazon.com",
        help="Amazon marketplace domain, for example amazon.com or amazon.in.",
    )
    parser.add_argument(
        "--months",
        type=int,
        default=3,
        help="Order history filter window. Amazon commonly supports 1, 3, 6, 12.",
    )
    parser.add_argument(
        "--profile-dir",
        default=".amazon-profile",
        help="Persistent browser profile directory used to keep your login session.",
    )
    parser.add_argument(
        "--output-dir",
        default="invoices",
        help="Directory where invoice PDFs will be written.",
    )
    parser.add_argument(
        "--headful",
        action="store_true",
        help="Run with a visible browser. Use this for first login or MFA.",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=100,
        help="Maximum order history pages to scan.",
    )
    parser.add_argument(
        "--slow-mo",
        type=int,
        default=100,
        help="Milliseconds to slow each browser action; useful for Amazon pages.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List invoice links without saving PDFs.",
    )
    parser.add_argument(
        "--start-url",
        help="Optional explicit Amazon order history URL to start from.",
    )
    parser.add_argument(
        "--log-dir",
        default="logs",
        help="Directory where timestamped run logs will be written.",
    )
    return parser.parse_args()


def setup_logging(log_dir: str) -> Path:
    global LOG_FILE

    directory = Path(log_dir).expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    LOG_FILE = directory / f"amazon-invoice-downloader-{timestamp}.log"
    LOG_FILE.write_text("", encoding="utf-8")
    return LOG_FILE


def log(message: str = "") -> None:
    print(message, flush=True)
    if LOG_FILE is None:
        return
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with LOG_FILE.open("a", encoding="utf-8") as file:
        file.write(f"[{timestamp}] {message}\n")


def base_url(marketplace: str) -> str:
    if marketplace.startswith("http://") or marketplace.startswith("https://"):
        return marketplace.rstrip("/")
    return MARKETPLACES.get(marketplace, f"https://www.{marketplace}").rstrip("/")


def order_history_url(base: str, months: int) -> str:
    return f"{base}/gp/css/order-history?orderFilter=months-{months}"


def normalize_label(value: str) -> str:
    return re.sub(r"[^a-z0-9._-]+", "-", value.lower()).strip("-")


def order_id_from_url(url: str) -> str | None:
    query = parse_qs(urlparse(url).query)
    for key in ("orderId", "orderID", "order-id"):
        value = query.get(key)
        if value:
            return value[0]
    match = ORDER_ID.search(url)
    return match.group(0) if match else None


def format_order_date(value: str) -> str | None:
    value = " ".join(value.replace(",", " ").split())
    for fmt in ("%d %B %Y", "%d %b %Y", "%B %d %Y", "%b %d %Y"):
        try:
            parsed = datetime.strptime(value, fmt)
            return f"{parsed.day}-{parsed.strftime('%B')}-{parsed.year}"
        except ValueError:
            continue
    return None


def order_date_from_text(text: str) -> str | None:
    match = ORDER_DATE.search(" ".join(text.split()))
    if not match:
        return None
    return format_order_date(match.group(1))


def nearest_order_text(anchor: Any) -> str:
    xpaths = [
        "xpath=ancestor::*[contains(@class, 'order-card')][1]",
        "xpath=ancestor::*[contains(@class, 'order')][1]",
        "xpath=ancestor::*[contains(@class, 'a-box-group')][1]",
        "xpath=ancestor::*[contains(@class, 'a-box')][1]",
    ]
    for xpath in xpaths:
        try:
            text = anchor.locator(xpath).inner_text(timeout=1_000)
            if text:
                return text
        except Exception:
            continue
    try:
        return anchor.locator("xpath=ancestor::body").inner_text(timeout=1_000)
    except Exception:
        return ""


def is_login_page(page: Page) -> bool:
    url = page.url.lower()
    if "signin" in url or "ap/signin" in url:
        return True
    email = page.locator("input[type='email'], input[name='email']").first
    password = page.locator("input[type='password']").first
    return email.count() > 0 or password.count() > 0


def wait_until_quiet(page: Page, timeout: int = 20_000) -> None:
    try:
        page.wait_for_load_state("networkidle", timeout=timeout)
    except TimeoutErrorType:
        pass


def ensure_logged_in(page: Page, start_url: str, headful: bool) -> None:
    page.goto(start_url, wait_until="domcontentloaded")
    wait_until_quiet(page)
    if not is_login_page(page):
        return

    if not headful:
        raise RuntimeError(
            "Amazon needs a login. Re-run with --headful, sign in normally, then run again."
        )

    log(
        "\nAmazon sign-in is open in the browser.\n"
        "Complete login/MFA manually, wait until your Orders page is visible, then press Enter here."
    )
    input()
    wait_until_quiet(page)
    if is_login_page(page):
        raise RuntimeError("Still on the sign-in page. Complete login and run again.")


def is_document_link(label: str, href: str) -> bool:
    if not href:
        return False
    if INVOICE_MENU_HREF.search(href):
        return False
    if NON_DOCUMENT_TEXT.search(label) or NON_DOCUMENT_TEXT.search(href):
        return False
    return bool(DOCUMENT_TEXT.search(label) or DOCUMENT_HREF.search(href))


def extract_menu_document_links(
    menu_page: Page,
    base: str,
    order_id: str | None,
    order_date: str | None,
) -> list[InvoiceLink]:
    anchors = menu_page.locator("a[href]")
    links: list[InvoiceLink] = []
    seen: set[str] = set()

    for index in range(anchors.count()):
        anchor = anchors.nth(index)
        try:
            href = anchor.get_attribute("href") or ""
            label = " ".join((anchor.inner_text(timeout=1_000) or "").split())
        except Exception:
            continue

        if not is_document_link(label, href):
            continue

        url = urljoin(base, href)
        if url in seen:
            continue
        seen.add(url)

        links.append(
            InvoiceLink(
                url=url,
                label=label or "invoice",
                order_id=order_id or order_id_from_url(url),
                order_date=order_date,
            )
        )

    return links


def extract_links_from_invoice_menu_url(
    page: Page,
    menu_url: str,
    base: str,
    order_id: str | None,
    order_date: str | None,
) -> list[InvoiceLink]:
    menu_page = page.context.new_page()
    try:
        menu_page.goto(menu_url, wait_until="domcontentloaded")
        wait_until_quiet(menu_page, timeout=5_000)
        return extract_menu_document_links(menu_page, base, order_id, order_date)
    finally:
        menu_page.close()


def extract_invoice_links(page: Page, base: str) -> list[InvoiceLink]:
    anchors = page.locator("a[href]")
    links: list[InvoiceLink] = []
    seen: set[str] = set()
    count = anchors.count()

    for index in range(count):
        anchor = anchors.nth(index)
        try:
            href = anchor.get_attribute("href") or ""
            label = " ".join((anchor.inner_text(timeout=1_000) or "").split())
        except Exception:
            continue

        if not href:
            continue
        if not (INVOICE_MENU_HREF.search(href) or is_document_link(label, href)):
            continue

        url = urljoin(base, href)
        order_text = nearest_order_text(anchor)
        order_id = order_id_from_url(url)
        if not order_id:
            order_match = ORDER_ID.search(order_text)
            order_id = order_match.group(0) if order_match else None
        order_date = order_date_from_text(order_text)

        if INVOICE_MENU_HREF.search(href):
            log(f"  opening invoice menu for {order_id or 'unknown order'}...")
            for menu_link in extract_links_from_invoice_menu_url(
                page=page,
                menu_url=url,
                base=base,
                order_id=order_id,
                order_date=order_date,
            ):
                key = f"{menu_link.order_id}:{menu_link.label}:{menu_link.url}"
                if key not in seen:
                    links.append(menu_link)
                    seen.add(key)
                    log(f"    menu item: {menu_link.label}")
            continue

        direct_link = InvoiceLink(
            url=url,
            label=label or "invoice",
            order_id=order_id,
            order_date=order_date,
        )
        key = f"{direct_link.order_id}:{direct_link.label}:{direct_link.url}"
        if key not in seen:
            links.append(direct_link)
            seen.add(key)

    return links


def click_next_orders_page(page: Page) -> bool:
    current_url = page.url
    next_link = page.locator("ul.a-pagination li.a-last a, li.a-last a").first
    if next_link.count() == 0:
        return False
    try:
        if not next_link.is_visible() or not next_link.is_enabled():
            return False
        next_link.click()
        page.wait_for_load_state("domcontentloaded")
        wait_until_quiet(page)
        if page.url == current_url:
            log("Pagination did not advance; stopping order scan.")
            return False
        return True
    except TimeoutErrorType:
        return True
    except Exception:
        return False


def collect_invoice_links(page: Page, base: str, max_pages: int) -> list[InvoiceLink]:
    results: list[InvoiceLink] = []
    seen: set[str] = set()
    visited_order_pages: set[str] = set()

    for page_number in range(1, max_pages + 1):
        if page.url in visited_order_pages:
            log(f"Already scanned this order page; stopping order scan: {page.url}")
            break
        visited_order_pages.add(page.url)

        log(f"Scanning order history page {page_number}: {page.url}")
        for link in extract_invoice_links(page, base):
            if link.url not in seen:
                results.append(link)
                seen.add(link.url)
                log(f"  found: {link.label} -> {link.url}")

        if not click_next_orders_page(page):
            break

    return results


def safe_filename(link: InvoiceLink) -> str:
    order_date = normalize_label(link.order_date or "unknown-date")
    order_id = normalize_label(link.order_id or order_id_from_url(link.url) or "unknown-order")
    label = normalize_label(link.label or "invoice")
    return f"{order_date}-{order_id}-{label}.pdf"


def looks_like_pdf(url: str, content_type: str) -> bool:
    path = urlparse(url).path.lower()
    return "application/pdf" in content_type.lower() or path.endswith(".pdf")


def save_direct_pdf(context: BrowserContext, link: InvoiceLink, output_path: Path) -> bool:
    response = context.request.get(link.url, timeout=30_000)
    content_type = response.headers.get("content-type", "")
    body = response.body()
    if response.ok and (looks_like_pdf(link.url, content_type) or body.startswith(b"%PDF")):
        output_path.write_bytes(body)
        return True
    return False


def save_printed_pdf(context: BrowserContext, link: InvoiceLink, output_path: Path) -> None:
    page = context.new_page()
    try:
        page.goto(link.url, wait_until="domcontentloaded")
        wait_until_quiet(page)
        page.emulate_media(media="print")
        page.pdf(
            path=str(output_path),
            format="A4",
            print_background=True,
            margin={"top": "0.4in", "right": "0.4in", "bottom": "0.4in", "left": "0.4in"},
        )
    finally:
        page.close()


def save_invoice_pdf(context: BrowserContext, link: InvoiceLink, output_path: Path) -> None:
    if not save_direct_pdf(context, link, output_path):
        save_printed_pdf(context, link, output_path)


def download_invoices(context: BrowserContext, links: Iterable[InvoiceLink], output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    links = list(links)
    total = len(links)
    for index, link in enumerate(links, start=1):
        output_path = output_dir / safe_filename(link)
        if output_path.exists():
            log(f"Skipping {index}/{total}: {output_path}")
            continue
        log(f"Saving {index}/{total}: {output_path}")
        save_invoice_pdf(context, link, output_path)
        time.sleep(0.5)


def main() -> int:
    global TimeoutErrorType

    args = parse_args()
    log_file = setup_logging(args.log_dir)
    log(f"Writing run log to: {log_file}")
    base = base_url(args.marketplace)
    start_url = args.start_url or order_history_url(base, args.months)
    profile_dir = Path(args.profile_dir).expanduser().resolve()
    output_dir = Path(args.output_dir).expanduser().resolve()

    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise InvoiceDownloadError(
            "Playwright is not installed. Run: pip install -r requirements.txt && playwright install chromium"
        ) from exc

    TimeoutErrorType = PlaywrightTimeoutError

    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            str(profile_dir),
            headless=not args.headful,
            accept_downloads=True,
            slow_mo=args.slow_mo,
        )
        page = context.pages[0] if context.pages else context.new_page()
        try:
            ensure_logged_in(page, start_url, args.headful)
            links = collect_invoice_links(page, base, args.max_pages)
            log(f"\nFound {len(links)} invoice link(s).")
            if args.dry_run:
                return 0
            if args.headful:
                context.close()
                context = playwright.chromium.launch_persistent_context(
                    str(profile_dir),
                    headless=True,
                    accept_downloads=True,
                    slow_mo=args.slow_mo,
                )
            download_invoices(context, links, output_dir)
            log(f"\nDone. PDFs are in: {output_dir}")
            return 0
        finally:
            context.close()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        log("\nCancelled.")
        raise SystemExit(130)
    except Exception as exc:
        log(f"\nError: {exc}")
        raise SystemExit(1)
