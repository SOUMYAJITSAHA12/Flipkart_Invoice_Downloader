"""
Core Playwright engine for Amazon India invoice downloading.

Handles:
- Headed browser login (user logs in manually)
- Order scraping with pagination and date/year filtering
- Invoice PDF download from individual order detail pages
- ZIP packaging
"""

import json as _json
import os
import re
import shutil
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Callable

def _log_debug(msg):
    """Debug logging (writes to amz_debug.log when present)."""
    try:
        log_path = os.path.join(os.path.dirname(__file__), "amz_debug.log")
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
    except Exception:
        pass

from playwright.sync_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    TimeoutError as PlaywrightTimeout,
    sync_playwright,
)

AMAZON_ORDERS_URL = "https://www.amazon.in/your-orders/orders"
AMAZON_LOGIN_URL = (
    "https://www.amazon.in/ap/signin"
    "?openid.return_to=https%3A%2F%2Fwww.amazon.in%2Fyour-orders%2Forders"
    "&openid.identity=http%3A%2F%2Fspecs.openid.net%2Fauth%2F2.0%2Fidentifier_select"
    "&openid.assoc_handle=inflex"
    "&openid.mode=checkid_setup"
    "&openid.claimed_id=http%3A%2F%2Fspecs.openid.net%2Fauth%2F2.0%2Fidentifier_select"
    "&openid.ns=http%3A%2F%2Fspecs.openid.net%2Fauth%2F2.0"
)
SESSIONS_DIR = os.path.join(os.path.dirname(__file__), "sessions")
DOWNLOADS_DIR = os.path.join(os.path.dirname(__file__), "downloads")

MONTH_MAP = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4,
    "may": 5, "jun": 6, "jul": 7, "aug": 8,
    "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


# ──────────────────────────────────────────────
#  Session / account helpers
# ──────────────────────────────────────────────

def _safe_email_key(email: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._@-]", "", email).lower()


def _session_path(email: str) -> str:
    os.makedirs(SESSIONS_DIR, exist_ok=True)
    return os.path.join(SESSIONS_DIR, f"amz_{_safe_email_key(email)}.json")


_GROUPS_FILE = os.path.join(os.path.dirname(__file__), "sessions", "groups.json")


def _load_groups() -> dict:
    try:
        with open(_GROUPS_FILE, "r") as f:
            return _json.load(f)
    except (FileNotFoundError, _json.JSONDecodeError):
        return {}


def _save_groups(groups: dict):
    os.makedirs(os.path.dirname(_GROUPS_FILE), exist_ok=True)
    with open(_GROUPS_FILE, "w") as f:
        _json.dump(groups, f, indent=2)


def set_account_group(email: str, group: str):
    groups = _load_groups()
    key = f"amz_{_safe_email_key(email)}"
    groups[key] = group
    _save_groups(groups)


def list_accounts() -> list[dict]:
    os.makedirs(SESSIONS_DIR, exist_ok=True)
    groups = _load_groups()
    accounts = []
    for f in os.listdir(SESSIONS_DIR):
        if f.startswith("amz_") and f.endswith(".json"):
            key = f.replace(".json", "")
            email = key[4:]  # strip "amz_"
            accounts.append({
                "email": email,
                "group": groups.get(key, ""),
                "session_file": os.path.join(SESSIONS_DIR, f),
            })
    return accounts


def remove_account(email: str) -> bool:
    path = _session_path(email)
    if os.path.exists(path):
        os.remove(path)
        groups = _load_groups()
        key = f"amz_{_safe_email_key(email)}"
        groups.pop(key, None)
        _save_groups(groups)
        return True
    return False


def account_exists(email: str) -> bool:
    return os.path.exists(_session_path(email))


# ──────────────────────────────────────────────
#  Date parsing
# ──────────────────────────────────────────────

def _parse_amazon_date(text: str) -> datetime | None:
    """Parse Amazon India date formats: '15 May 2025', 'May 15, 2025',
    '15-May-2025', '2025-05-15', 'Delivered 15 May', etc."""
    patterns = [
        (r"(\d{1,2})\s+(\w{3,})\s+(\d{4})", "dmy"),
        (r"(\w{3,})\s+(\d{1,2}),?\s+(\d{4})", "mdy"),
        (r"(\d{1,2})-(\w{3,})-(\d{4})", "dmy"),
        (r"(\d{4})-(\d{2})-(\d{2})", "ymd"),
    ]
    for pattern, fmt in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if not match:
            continue
        try:
            g = match.groups()
            if fmt == "dmy":
                m = MONTH_MAP.get(g[1].lower()[:3])
                return datetime(int(g[2]), m, int(g[0])) if m else None
            elif fmt == "mdy":
                m = MONTH_MAP.get(g[0].lower()[:3])
                return datetime(int(g[2]), m, int(g[1])) if m else None
            else:
                return datetime(int(g[0]), int(g[1]), int(g[2]))
        except (ValueError, TypeError):
            continue
    return None


# ──────────────────────────────────────────────
#  Login flow (headed browser - user logs in manually)
# ──────────────────────────────────────────────

def open_login_browser(email: str) -> dict:
    """
    Open a visible Chrome window, navigate to Amazon orders page (which
    redirects to sign-in if not logged in). The user logs in manually.
    After login, Amazon redirects back to orders. Playwright detects this
    and saves the session.
    """
    pw = None
    browser = None
    context = None
    try:
        pw = sync_playwright().start()
        browser = pw.chromium.launch(headless=False)
        context = browser.new_context()
        page = context.new_page()

        # Navigate to the orders page -- Amazon auto-redirects to sign-in
        # if not logged in, and after login redirects back to orders.
        page.goto(AMAZON_ORDERS_URL, wait_until="domcontentloaded", timeout=30000)
        time.sleep(3)

        # If already logged in (no redirect), check if cookies exist
        if "/ap/" not in page.url and "/ax/" not in page.url:
            test_state = context.storage_state()
            if test_state.get("cookies"):
                print("[AMZ-LOGIN] Already logged in, saving session.", flush=True)
            else:
                # Browser is logged in via system profile but context has no cookies.
                # Force re-login by navigating to logout first.
                print("[AMZ-LOGIN] No context cookies. Forcing login flow...", flush=True)
                page.goto(
                    "https://www.amazon.in/gp/flex/sign-out.html?path=%2Fyour-orders%2Forders&action=sign-out",
                    wait_until="domcontentloaded", timeout=15000,
                )
                time.sleep(3)
                page.goto(AMAZON_ORDERS_URL, wait_until="domcontentloaded", timeout=15000)
                time.sleep(3)
        if "/ap/" in page.url or "/ax/" in page.url:
            # Wait for user to complete login -- URL will reach the orders page
            print(f"[AMZ-LOGIN] On login page: {page.url}", flush=True)
            try:
                page.wait_for_url(
                    re.compile(r"amazon\.in/your-orders|amazon\.in/\?"),
                    timeout=300_000,
                )
            except PlaywrightTimeout:
                return {"success": False, "error": "Login timed out (5 minutes). Try again."}

        time.sleep(4)

        # Validate: make sure we can access orders
        if "/ap/" in page.url or "/ax/" in page.url:
            page.goto(AMAZON_ORDERS_URL, wait_until="domcontentloaded", timeout=15000)
            time.sleep(3)
        if "/ap/" in page.url:
            return {"success": False, "error": "Login did not complete. Please try again."}

        session_file = _session_path(email)

        # Verify cookies were captured
        state = context.storage_state()
        if not state.get("cookies"):
            # Cookies not captured -- navigate to amazon.in to trigger cookie setting
            page.goto("https://www.amazon.in/", wait_until="domcontentloaded", timeout=15000)
            time.sleep(3)
            page.goto(AMAZON_ORDERS_URL, wait_until="domcontentloaded", timeout=15000)
            time.sleep(3)
            state = context.storage_state()

        if not state.get("cookies"):
            return {"success": False, "error": "Login appeared to succeed but no session cookies were captured. Please try again."}

        context.storage_state(path=session_file)
        print(f"[AMZ-LOGIN] Session saved with {len(state['cookies'])} cookies", flush=True)

        return {"success": True, "message": "Amazon login successful! Account added."}

    except Exception as e:
        return {"success": False, "error": f"Login failed: {str(e)}"}
    finally:
        try:
            context and context.close()
        except Exception:
            pass
        try:
            browser and browser.close()
        except Exception:
            pass
        try:
            pw and pw.stop()
        except Exception:
            pass


# ──────────────────────────────────────────────
#  Order scraping & invoice download
# ──────────────────────────────────────────────

def download_all_invoices(
    email: str,
    from_date: datetime,
    to_date: datetime,
    job_id: str,
    progress_callback: Callable[[dict], None] | None = None,
) -> dict:
    """
    Main entry point: scrape Amazon orders, navigate to each order's
    detail page, download invoice PDFs, package as ZIP.
    """
    session_file = _session_path(email)
    if not os.path.exists(session_file):
        return {"success": False, "error": "Account session not found. Please log in first."}

    os.makedirs(DOWNLOADS_DIR, exist_ok=True)
    job_dir = os.path.join(DOWNLOADS_DIR, job_id)
    os.makedirs(job_dir, exist_ok=True)

    def emit(data: dict):
        if progress_callback:
            progress_callback(data)

    emit({"stage": "starting", "message": "Launching browser..."})

    pw = None
    browser = None
    context = None
    try:
        print("[AMZ-DL] Starting Playwright...", flush=True)
        pw = sync_playwright().start()
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(storage_state=session_file, accept_downloads=True)
        page = context.new_page()

        # Auth refresh: Amazon's invoice endpoint requires "recent" auth.
        # Navigating to the signin page with valid cookies auto-redirects
        # back and refreshes the auth context for invoice access.
        emit({"stage": "navigating", "message": "Refreshing authentication..."})
        print("[AMZ-DL] Refreshing auth via signin redirect...", flush=True)
        page.goto(AMAZON_LOGIN_URL, wait_until="domcontentloaded", timeout=30000)
        time.sleep(3)

        if "/ap/" in page.url:
            print("[AMZ-DL] Session expired (stuck on signin)!", flush=True)
            os.remove(session_file)
            return {"success": False, "error": "Session expired. Please log in again."}

        emit({"stage": "navigating", "message": "Opening Amazon orders page..."})
        print("[AMZ-DL] Navigating to orders page...", flush=True)
        page.goto(AMAZON_ORDERS_URL, wait_until="domcontentloaded", timeout=30000)
        time.sleep(3)
        print(f"[AMZ-DL] Current URL: {page.url}", flush=True)

        if "/ap/signin" in page.url:
            print("[AMZ-DL] Session expired!", flush=True)
            os.remove(session_file)
            return {"success": False, "error": "Session expired. Please log in again."}

        # Phase 1: Collect delivered orders
        emit({"stage": "scanning", "message": "Scanning orders..."})
        orders = _collect_orders(page, from_date, to_date, emit)

        if not orders:
            return {
                "success": True, "zip_path": None, "count": 0,
                "message": "No delivered orders found in this date range.",
            }

        emit({
            "stage": "downloading",
            "message": f"Found {len(orders)} order(s). Downloading invoices...",
            "total": len(orders), "downloaded": 0,
        })

        # Phase 2: Download invoice for each order
        success_count = 0
        for idx, order in enumerate(orders, 1):
            emit({
                "stage": "downloading",
                "message": f"[{idx}/{len(orders)}] {order['product_name'][:40]}",
                "total": len(orders), "downloaded": idx - 1,
            })

            ok = _download_invoice(page, order, job_dir, emit)
            if ok:
                success_count += 1
            time.sleep(1)

        # Debug: list files in job dir before packaging
        try:
            files_in_dir = os.listdir(job_dir)
            _log_debug(f"[DL] Files in job_dir before zip: {files_in_dir} (success_count={success_count})")
        except Exception:
            pass

        if success_count == 0:
            return {
                "success": True, "zip_path": None, "count": 0,
                "message": f"Found {len(orders)} order(s) but none had actual GST invoices available.",
            }

        # Phase 3: Package into ZIP
        emit({"stage": "packaging", "message": "Creating ZIP file..."})
        from_str = from_date.strftime("%Y%m%d")
        to_str = to_date.strftime("%Y%m%d")
        safe_email = _safe_email_key(email)[:20]
        zip_name = f"amazon-{safe_email}-{from_str}-to-{to_str}-{job_id}.zip"
        zip_path = os.path.join(DOWNLOADS_DIR, zip_name)
        _create_zip(job_dir, zip_path)

        emit({
            "stage": "done",
            "message": f"Done! {success_count} invoice(s) ready.",
            "total": len(orders), "downloaded": success_count,
        })

        return {"success": True, "zip_path": zip_path, "count": success_count, "zip_name": zip_name}

    except Exception as e:
        return {"success": False, "error": f"Download failed: {str(e)}"}
    finally:
        try:
            context and context.close()
        except Exception:
            pass
        try:
            browser and browser.close()
        except Exception:
            pass
        try:
            pw and pw.stop()
        except Exception:
            pass


def _collect_orders(
    page: Page, from_date: datetime, to_date: datetime, emit: Callable,
) -> list[dict]:
    """
    Scrape the Amazon orders page: select the appropriate year(s) from
    the time filter, paginate through all pages, then filter by date range.
    """
    target_years = sorted(set([from_date.year, to_date.year]))
    all_orders = []
    seen_ids = set()

    for year in target_years:
        emit({"stage": "scanning", "message": f"Loading {year} orders..."})

        _select_year_filter(page, year, emit)

        page_num = 0
        while True:
            page_num += 1
            emit({"stage": "scanning", "message": f"Scanning {year} orders (page {page_num})..."})
            time.sleep(2)

            page_orders = page.evaluate("""() => {
                const results = [];
                const cards = document.querySelectorAll('.a-box-group');
                for (const card of cards) {
                    const text = card.innerText || '';
                    if (!text.includes('Order #') && !text.includes('Order placed')) continue;

                    const links = card.querySelectorAll('a[href]');
                    let detailHref = '';
                    const orderIdMatch = text.match(/(\\d{3}-\\d{7}-\\d{7})/);
                    const orderId = orderIdMatch ? orderIdMatch[1] : '';

                    for (const link of links) {
                        const href = link.getAttribute('href') || '';
                        const linkText = link.textContent || '';
                        if (href.includes('order-details') || linkText.includes('View order details')) {
                            detailHref = href;
                        }
                    }

                    // Construct detail URL from order ID when not found in links
                    if (!detailHref && orderId) {
                        detailHref = '/gp/your-account/order-details?orderID=' + orderId;
                    }

                    const hasInvoice = text.toLowerCase().includes('invoice');

                    if (text.length > 30) {
                        results.push({
                            text: text.substring(0, 800),
                            detailHref,
                            orderId,
                            hasInvoice,
                        });
                    }
                }
                return results;
            }""")

            print(f"[AMZ-DEBUG] Year {year}, page {page_num}: {len(page_orders)} order cards", flush=True)

            for item in page_orders:
                text = item["text"]
                detail_href = item["detailHref"]
                order_id = item.get("orderId", "")
                has_invoice = item.get("hasInvoice", False)

                order_date = _parse_amazon_date(text)
                if not order_date:
                    first_line = text.split("\n")[0].strip()[:80] if text else "(empty)"
                    print(f"[AMZ-DEBUG] No date parsed from: {first_line!r}", flush=True)
                    continue

                if order_date < from_date or order_date > to_date:
                    continue

                if order_id and order_id in seen_ids:
                    continue
                if order_id:
                    seen_ids.add(order_id)

                product_name = _extract_product_name(text, order_id)

                detail_url = detail_href
                if detail_url and not detail_url.startswith("http"):
                    detail_url = "https://www.amazon.in" + detail_url

                all_orders.append({
                    "order_id": order_id,
                    "product_name": product_name,
                    "delivery_date": order_date,
                    "detail_url": detail_url,
                    "has_invoice": has_invoice,
                })

            # Check for "Next" pagination button
            has_next = _click_next_page(page)
            if not has_next:
                break

        print(f"[AMZ-DEBUG] Year {year}: matched {len(all_orders)} orders so far", flush=True)

    print(f"[AMZ-DEBUG] Total matched orders: {len(all_orders)}", flush=True)
    return all_orders


def _select_year_filter(page: Page, year: int, emit: Callable):
    """Select a year from Amazon's order time-period dropdown."""
    year_str = str(year)
    try:
        # Primary: Amazon uses #timeFilterDropdown with year values like "2026"
        page.select_option("#timeFilterDropdown", value=year_str)
        time.sleep(4)
        print(f"[AMZ-DEBUG] Selected year {year_str} via #timeFilterDropdown", flush=True)
        return
    except Exception:
        pass

    try:
        # Fallback: broader selector search
        select = page.query_selector('select[name*="time"], select[id*="time"]')
        if select:
            options = select.query_selector_all("option")
            for opt in options:
                val = opt.get_attribute("value") or ""
                label = opt.inner_text()
                if year_str in val or year_str in label:
                    select.select_option(value=val)
                    time.sleep(4)
                    print(f"[AMZ-DEBUG] Selected year {year_str} via <select> (value={val})", flush=True)
                    return
    except Exception as e:
        print(f"[AMZ-DEBUG] Year filter selection failed: {e}", flush=True)


def _click_next_page(page: Page) -> bool:
    """Click the 'Next' pagination button. Returns True if clicked."""
    try:
        # Amazon pagination: look for "Next" link/button
        next_btn = page.query_selector('li.a-last a, a.a-last, [class*="pagination"] a:has-text("Next")')
        if next_btn and next_btn.is_visible():
            next_btn.click()
            time.sleep(3)
            return True

        # Fallback: try get_by_text
        next_link = page.get_by_role("link", name="Next").first
        if next_link.is_visible(timeout=2000):
            next_link.click()
            time.sleep(3)
            return True
    except (PlaywrightTimeout, Exception):
        pass
    return False


def _extract_product_name(text: str, order_id: str) -> str:
    """Extract a meaningful product name from an order card's text."""
    for line in text.split("\n"):
        line = line.strip()
        if (
            len(line) > 8
            and not re.search(
                r"delivered|ordered|shipped|arriving|placed|cancel|return|refund|buy again|view order|invoice|order\s*#",
                line, re.I,
            )
            and not re.search(r"^₹|^Rs\.|^\d+$|^Qty:|^Color:|^Size:|^\d{3}-\d{7}", line)
            and "your order" not in line.lower()
            and "view or edit" not in line.lower()
            and "track package" not in line.lower()
        ):
            return line[:80]
    return order_id or "Unknown"


def _download_invoice(page: Page, order: dict, dest_dir: str, emit: Callable = None) -> bool:
    """
    Download the actual GST Tax Invoice for an Amazon order.

    Only downloads the real seller invoice PDF (from /documents/download/
    or S3 links) — NOT the "Printable Order Summary". Orders without
    an actual invoice are skipped.
    """
    order_id = order["order_id"]
    delivery_date = order["delivery_date"]
    product_name = order["product_name"]

    date_str = delivery_date.strftime("%Y-%m-%d")
    safe_name = re.sub(r'[\\/*?:"<>|]', "", product_name)[:50].strip()
    base_name = f"{date_str}_{order_id}" if order_id else f"{date_str}_{safe_name}"

    def dbg(msg):
        _log_debug(f"[INV] {order_id}: {msg}")
        if emit:
            emit({"stage": "debug", "message": f"[{order_id}] {msg}"})

    detail_url = order.get("detail_url", "")
    if not detail_url and order_id:
        detail_url = f"https://www.amazon.in/gp/your-account/order-details?orderID={order_id}"
    if not detail_url:
        return False

    # Navigate to order detail page
    try:
        page.goto(detail_url, wait_until="domcontentloaded", timeout=20000)
        time.sleep(3)
    except PlaywrightTimeout:
        dbg("Timeout navigating to detail page")
        return False

    # Click the "Invoice" popover trigger on the detail page
    invoice_hrefs = []
    try:
        triggers = page.query_selector_all('.a-popover-trigger')
        found_invoice_trigger = False
        for trigger in triggers:
            text = (trigger.inner_text() or "").strip().lower()
            if "invoice" in text:
                found_invoice_trigger = True
                trigger.click()
                time.sleep(2)

                popover_links = page.evaluate("""() => {
                    const results = [];
                    const popovers = document.querySelectorAll('.a-popover');
                    for (const p of popovers) {
                        const lis = p.querySelectorAll('li');
                        for (let i = 0; i < lis.length; i++) {
                            const a = lis[i].querySelector('a');
                            if (a) {
                                results.push({
                                    text: lis[i].innerText.trim(),
                                    href: a.getAttribute('href') || '',
                                });
                            }
                        }
                    }
                    return results;
                }""")

                for link in popover_links:
                    lt = link["text"].lower()
                    href = link["href"]
                    is_actual_invoice = (
                        (lt == "invoice" or "/documents/download/" in href
                         or "generated_invoices" in href)
                        and "request" not in lt
                        and "printable" not in lt
                        and "credit" not in lt
                        and "summary" not in lt
                    )
                    if is_actual_invoice and href:
                        invoice_hrefs.append(href)

                break

        if not found_invoice_trigger:
            dbg("No invoice trigger found on detail page")
        else:
            dbg(f"Found {len(invoice_hrefs)} actual invoice link(s)")
    except Exception as e:
        dbg(f"Popover exception: {e}")

    if not invoice_hrefs:
        dbg("No actual invoice available — skipping")
        return False

    # Download each invoice PDF (some orders have multiple invoices)
    downloaded_any = False
    for idx, href in enumerate(invoice_hrefs):
        suffix = f"_{idx + 1}" if len(invoice_hrefs) > 1 else ""
        full_href = href if href.startswith("http") else "https://www.amazon.in" + href
        file_base = f"{base_name}{suffix}"

        # Method 1: click the link element to trigger download
        try:
            link_el = page.query_selector(f'a[href="{href}"]')
            if link_el:
                with page.expect_download(timeout=15000) as dl_info:
                    link_el.click()
                download = dl_info.value
                filepath = os.path.join(dest_dir, f"{file_base}.tmp")
                download.save_as(filepath)
                _save_as_pdf(filepath, dest_dir, file_base)
                dbg(f"Downloaded invoice via click")
                downloaded_any = True
                continue
        except Exception:
            pass

        # Method 2: JS-based navigation
        try:
            with page.expect_download(timeout=15000) as dl_info:
                page.evaluate(f'window.location.href = "{full_href}"')
            download = dl_info.value
            filepath = os.path.join(dest_dir, f"{file_base}.tmp")
            download.save_as(filepath)
            _save_as_pdf(filepath, dest_dir, file_base)
            dbg(f"Downloaded invoice via JS navigation")
            downloaded_any = True
        except Exception as e:
            dbg(f"Invoice download failed: {e}")

        # Re-navigate to order detail for next invoice in the list
        if idx < len(invoice_hrefs) - 1:
            try:
                page.goto(detail_url, wait_until="domcontentloaded", timeout=20000)
                time.sleep(2)
            except Exception:
                pass

    if downloaded_any:
        print(f"[AMZ-INV] Downloaded invoice(s) for {order_id}", flush=True)
    return downloaded_any


def _save_as_pdf(filepath: str, dest_dir: str, base_name: str):
    """
    Inspect the downloaded file. If it's a ZIP, extract PDFs.
    If it's already a PDF, rename it.
    """
    try:
        with open(filepath, "rb") as f:
            magic = f.read(5)
    except OSError:
        return

    if magic[:4] == b"PK\x03\x04" and zipfile.is_zipfile(filepath):
        try:
            with zipfile.ZipFile(filepath, "r") as zf:
                members = [m for m in zf.namelist() if not m.endswith("/")]
                for idx, member in enumerate(members):
                    data = zf.read(member)
                    ext = ".pdf" if data[:5] == b"%PDF-" else os.path.splitext(member)[1] or ".pdf"
                    suffix = f"_{idx + 1}" if len(members) > 1 else ""
                    out_path = os.path.join(dest_dir, f"{base_name}{suffix}{ext}")
                    with open(out_path, "wb") as dst:
                        dst.write(data)
            os.remove(filepath)
        except (zipfile.BadZipFile, OSError):
            os.rename(filepath, os.path.join(dest_dir, f"{base_name}.pdf"))
    else:
        os.rename(filepath, os.path.join(dest_dir, f"{base_name}.pdf"))


def _create_zip(source_dir: str, zip_path: str):
    """Create a ZIP file from all files in source_dir."""
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in os.listdir(source_dir):
            full = os.path.join(source_dir, f)
            if os.path.isfile(full):
                zf.write(full, arcname=f)
    shutil.rmtree(source_dir, ignore_errors=True)
