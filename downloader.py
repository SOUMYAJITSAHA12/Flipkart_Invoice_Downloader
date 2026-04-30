"""
Core Playwright engine for Flipkart invoice downloading.

Handles:
- Headed browser login (user logs in manually)
- Order scraping with pagination and date/status filtering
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

from playwright.sync_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    TimeoutError as PlaywrightTimeout,
    sync_playwright,
)

FLIPKART_ORDERS_URL = "https://www.flipkart.com/account/orders"
FLIPKART_LOGIN_URL = "https://www.flipkart.com/account/login"
SESSIONS_DIR = os.path.join(os.path.dirname(__file__), "sessions")
DOWNLOADS_DIR = os.path.join(os.path.dirname(__file__), "downloads")

MONTH_MAP = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4,
    "may": 5, "jun": 6, "jul": 7, "aug": 8,
    "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def _session_path(phone: str) -> str:
    os.makedirs(SESSIONS_DIR, exist_ok=True)
    safe = re.sub(r"[^\d]", "", phone)
    return os.path.join(SESSIONS_DIR, f"{safe}.json")


# ──────────────────────────────────────────────
#  Date parsing
# ──────────────────────────────────────────────

def parse_flipkart_date(text: str) -> datetime | None:
    """Parse dates like 'Delivered on Apr 25, 2025', '25 Apr 2025', etc."""
    patterns = [
        (r"(\w{3})\s+(\d{1,2}),?\s+(\d{4})", "mdy"),
        (r"(\d{1,2})\s+(\w{3})\s+(\d{4})", "dmy"),
        (r"(\d{1,2})-(\w{3})-(\d{4})", "dmy"),
        (r"(\d{4})-(\d{2})-(\d{2})", "ymd"),
    ]
    for pattern, fmt in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if not match:
            continue
        try:
            g = match.groups()
            if fmt == "mdy":
                m = MONTH_MAP.get(g[0].lower()[:3])
                return datetime(int(g[2]), m, int(g[1])) if m else None
            elif fmt == "dmy":
                m = MONTH_MAP.get(g[1].lower()[:3])
                return datetime(int(g[2]), m, int(g[0])) if m else None
            else:
                return datetime(int(g[0]), int(g[1]), int(g[2]))
        except (ValueError, TypeError):
            continue
    return None


def _parse_delivery_date_from_text(text: str) -> datetime | None:
    """Extract delivery date from text like 'Delivered on Apr 24', 'Delivered Apr 25, 2025', etc."""
    for pat in [
        r"Delivered\s+(?:on\s+)?(\w{3})\s+(\d{1,2})(?:,?\s+(\d{4}))?",
        r"Delivered[\s,·•|\-]+(\w{3})\s+(\d{1,2})(?:,?\s+(\d{4}))?",
    ]:
        match = re.search(pat, text, re.IGNORECASE)
        if match:
            month = MONTH_MAP.get(match.group(1).lower()[:3])
            day = int(match.group(2))
            if month:
                if match.group(3):
                    year = int(match.group(3))
                else:
                    year = datetime.now().year
                    try:
                        if datetime(year, month, day) > datetime.now():
                            year -= 1
                    except ValueError:
                        pass
                try:
                    return datetime(year, month, day)
                except ValueError:
                    pass

    return parse_flipkart_date(text)


# ──────────────────────────────────────────────
#  Login flow (headed browser - user logs in manually)
# ──────────────────────────────────────────────

def open_login_browser(phone: str) -> dict:
    """
    Open a visible Chrome window on Flipkart's login page.
    The user logs in manually. Playwright waits (event-driven) for the
    URL to leave /account/login, then saves the session.
    """
    pw = None
    browser = None
    context = None
    try:
        pw = sync_playwright().start()
        browser = pw.chromium.launch(headless=False)
        context = browser.new_context()
        page = context.new_page()

        page.goto(FLIPKART_LOGIN_URL, wait_until="domcontentloaded", timeout=30000)
        time.sleep(2)

        # Use Playwright's event-driven wait instead of polling.
        # This blocks until the URL no longer contains /account/login
        # (i.e., Flipkart redirects after successful OTP verification).
        try:
            page.wait_for_url(
                re.compile(r"^(?!.*\/account\/login)"),
                timeout=300_000,
            )
        except PlaywrightTimeout:
            return {"success": False, "error": "Login timed out (5 minutes). Try again."}

        # Give the page a moment to settle after redirect
        time.sleep(4)

        # Validate: navigate to orders page to confirm session works
        page.goto(FLIPKART_ORDERS_URL, wait_until="domcontentloaded", timeout=15000)
        time.sleep(2)
        if "/account/login" in page.url:
            return {"success": False, "error": "Login did not complete. Please try again."}

        # Save session
        session_file = _session_path(phone)
        context.storage_state(path=session_file)

        return {"success": True, "message": "Login successful! Account added."}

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
#  Account management (with group labels)
# ──────────────────────────────────────────────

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


def set_account_group(phone: str, group: str):
    groups = _load_groups()
    safe = re.sub(r"[^\d]", "", phone)
    groups[safe] = group
    _save_groups(groups)


def list_accounts() -> list[dict]:
    os.makedirs(SESSIONS_DIR, exist_ok=True)
    groups = _load_groups()
    accounts = []
    for f in os.listdir(SESSIONS_DIR):
        if f.endswith(".json") and f != "groups.json" and not f.startswith("amz_"):
            phone = f.replace(".json", "")
            accounts.append({
                "phone": phone,
                "group": groups.get(phone, ""),
                "session_file": os.path.join(SESSIONS_DIR, f),
            })
    return accounts


def remove_account(phone: str) -> bool:
    path = _session_path(phone)
    if os.path.exists(path):
        os.remove(path)
        groups = _load_groups()
        safe = re.sub(r"[^\d]", "", phone)
        groups.pop(safe, None)
        _save_groups(groups)
        return True
    return False


def account_exists(phone: str) -> bool:
    return os.path.exists(_session_path(phone))


# ──────────────────────────────────────────────
#  Order scraping & invoice download
# ──────────────────────────────────────────────

def download_all_invoices(
    phone: str,
    from_date: datetime,
    to_date: datetime,
    job_id: str,
    progress_callback: Callable[[dict], None] | None = None,
) -> dict:
    """
    Main entry point: scrape orders, navigate to each order's detail page,
    download invoice PDFs, package as ZIP.
    """
    session_file = _session_path(phone)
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
        print("[DL] Starting Playwright...", flush=True)
        pw = sync_playwright().start()
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(storage_state=session_file)
        page = context.new_page()

        # Navigate to orders
        emit({"stage": "navigating", "message": "Opening Flipkart orders page..."})
        print("[DL] Navigating to orders page...", flush=True)
        page.goto(FLIPKART_ORDERS_URL, wait_until="domcontentloaded", timeout=30000)
        time.sleep(3)
        print(f"[DL] Current URL: {page.url}", flush=True)

        # Check session validity
        if "/account/login" in page.url:
            print("[DL] Session expired! Redirected to login.", flush=True)
            os.remove(session_file)
            return {"success": False, "error": "Session expired. Please log in again."}

        # Phase 1: Collect delivered order URLs from the orders list
        emit({"stage": "scanning", "message": "Scanning orders..."})
        orders = _collect_delivered_orders(page, from_date, to_date, emit)

        if not orders:
            return {
                "success": True, "zip_path": None, "count": 0,
                "message": "No delivered orders found in this date range.",
            }

        emit({
            "stage": "downloading",
            "message": f"Found {len(orders)} delivered order(s). Downloading invoices...",
            "total": len(orders), "downloaded": 0,
        })

        # Phase 2: Visit each order's detail page and download the invoice
        success_count = 0
        for idx, order in enumerate(orders, 1):
            emit({
                "stage": "downloading",
                "message": f"[{idx}/{len(orders)}] {order['product_name'][:40]}",
                "total": len(orders), "downloaded": idx - 1,
            })

            ok = _download_invoice_from_detail_page(page, order, job_dir)
            if ok:
                success_count += 1
            time.sleep(1)

        if success_count == 0:
            return {
                "success": True, "zip_path": None, "count": 0,
                "message": "Found orders but no invoices were available for download.",
            }

        # Phase 3: Package into ZIP
        emit({"stage": "packaging", "message": "Creating ZIP file..."})
        from_str = from_date.strftime("%Y%m%d")
        to_str = to_date.strftime("%Y%m%d")
        zip_name = f"flipkart-{phone}-{from_str}-to-{to_str}-{job_id}.zip"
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


def _collect_delivered_orders(
    page: Page, from_date: datetime, to_date: datetime, emit: Callable,
) -> list[dict]:
    """
    Scrape the orders list page: apply the Delivered filter, scroll until
    orders older than from_date are visible, then filter by date range.
    """
    LINK_SEL_JS = 'a[href*="order_details"], a[href*="order_id"], a[href*="orderId"], a[href*="orderItemId"]'
    LINK_SEL_ESC = LINK_SEL_JS.replace('"', '\\"')

    # Click the "Delivered" filter
    delivered_filter_clicked = False
    emit({"stage": "scanning", "message": "Applying 'Delivered' filter..."})
    try:
        delivered_filter = page.get_by_text("Delivered", exact=True).first
        if delivered_filter.is_visible(timeout=5000):
            delivered_filter.click()
            time.sleep(3)
            delivered_filter_clicked = True
    except (PlaywrightTimeout, Exception):
        pass

    # Scroll to load orders — keep going until we reach orders older than
    # from_date or run out of content (no_change_streak stops the loop).
    MAX_SCROLLS = 100
    prev_count = 0
    no_change_streak = 0
    reached_target = False

    for scroll_num in range(1, MAX_SCROLLS + 1):
        curr_count = page.evaluate(
            f"document.querySelectorAll('{LINK_SEL_ESC}').length"
        )
        if curr_count == prev_count:
            no_change_streak += 1
            if no_change_streak >= 3:
                break
        else:
            no_change_streak = 0
            if scroll_num % 5 == 0 or curr_count < 30:
                emit({"stage": "scanning", "message": f"Loading orders... ({curr_count} found, scroll {scroll_num})"})

        prev_count = curr_count
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        time.sleep(2)

        # Every 10 scrolls, peek at the oldest visible order date;
        # stop early if we've scrolled past the target range.
        if scroll_num % 10 == 0 and curr_count > 0:
            try:
                tail_text = page.evaluate(f"""() => {{
                    const links = document.querySelectorAll('{LINK_SEL_JS}');
                    if (links.length === 0) return '';
                    return links[links.length - 1].innerText.substring(0, 300);
                }}""")
                oldest = _parse_delivery_date_from_text(tail_text) if tail_text else None
                if oldest and oldest < from_date:
                    reached_target = True
                    emit({"stage": "scanning", "message": f"Loaded orders back to {oldest.strftime('%b %Y')}."})
                    break
            except Exception:
                pass

    emit({"stage": "scanning", "message": "Parsing order details..."})
    order_data = page.evaluate("""() => {
        const results = [];
        const links = document.querySelectorAll(
            'a[href*="order_details"], a[href*="order_id"], a[href*="orderId"], a[href*="orderItemId"]'
        );
        for (const link of links) {
            const text = link.innerText || '';
            const href = link.getAttribute('href') || '';
            if (href && text.length > 10) {
                results.push({ text, href });
            }
        }
        return results;
    }""")

    seen_ids = set()
    all_orders = []
    all_parsed_dates = []
    skipped_no_delivered = 0
    skipped_no_date = 0
    skipped_out_of_range = 0

    for item in order_data:
        text = item["text"]
        href = item["href"]

        if not delivered_filter_clicked and "delivered" not in text.lower():
            skipped_no_delivered += 1
            continue

        if "share_token" in href:
            continue

        delivery_date = _parse_delivery_date_from_text(text)
        if not delivery_date:
            skipped_no_date += 1
            first_line = text.split("\n")[0].strip()[:80] if text else "(empty)"
            print(f"[DEBUG] No date parsed from: {first_line!r}", flush=True)
            continue

        all_parsed_dates.append(delivery_date)

        if delivery_date < from_date or delivery_date > to_date:
            skipped_out_of_range += 1
            continue

        order_id = ""
        for oid_pat in [r"order_id=(OD\w+)", r"orderId=(OD\w+)", r"(OD\d{10,})"]:
            oid_match = re.search(oid_pat, href)
            if oid_match:
                order_id = oid_match.group(1)
                break

        if order_id and order_id in seen_ids:
            continue
        if order_id:
            seen_ids.add(order_id)

        product_name = ""
        for line in text.split("\n"):
            line = line.strip()
            if (
                len(line) > 5
                and not re.search(
                    r"delivered|ordered|shared|arriving|placed|cancel|return|refund|rate|review|replacement",
                    line, re.I,
                )
                and not re.search(r"^₹|^Rs\.|^\d+$|^Color:|^Size:", line)
                and "your item" not in line.lower()
                and "your order" not in line.lower()
            ):
                product_name = line[:80]
                break

        if not product_name:
            product_name = order_id or "Unknown"

        detail_url = href
        if not detail_url.startswith("http"):
            detail_url = "https://www.flipkart.com" + detail_url

        all_orders.append({
            "order_id": order_id,
            "product_name": product_name,
            "delivery_date": delivery_date,
            "detail_url": detail_url,
        })

    if all_parsed_dates:
        min_d = min(all_parsed_dates).strftime("%Y-%m-%d")
        max_d = max(all_parsed_dates).strftime("%Y-%m-%d")
    else:
        min_d = max_d = "N/A"
    print(f"[DEBUG] links={len(order_data)}, filter_clicked={delivered_filter_clicked}, reached_target={reached_target}", flush=True)
    print(f"[DEBUG] Skipped: no_delivered={skipped_no_delivered}, no_date={skipped_no_date}, out_of_range={skipped_out_of_range}", flush=True)
    print(f"[DEBUG] Dates: {len(all_parsed_dates)} parsed, range={min_d}..{max_d}", flush=True)
    print(f"[DEBUG] Final matched orders: {len(all_orders)}", flush=True)

    return all_orders


def _download_invoice_from_detail_page(page: Page, order: dict, dest_dir: str) -> bool:
    """
    Navigate to the order detail page, find the "Download Invoice" button,
    and download the invoice file.

    Flipkart's "Download Invoice" is a <div> with a JS click handler.
    Clicking it triggers a browser download -- typically a ZIP containing
    one or more invoice PDFs for that order.
    """
    order_id = order["order_id"]
    product_name = order["product_name"]
    delivery_date = order["delivery_date"]

    date_str = delivery_date.strftime("%Y-%m-%d")
    safe_name = re.sub(r'[\\/*?:"<>|]', "", product_name)[:50].strip()
    base_name = f"{date_str}_{order_id}" if order_id else f"{date_str}_{safe_name}"

    try:
        page.goto(order["detail_url"], wait_until="domcontentloaded", timeout=20000)
        time.sleep(3)
    except PlaywrightTimeout:
        return False

    invoice_btn = page.get_by_text("Download Invoice", exact=True).first
    try:
        if not invoice_btn.is_visible(timeout=5000):
            return False
    except PlaywrightTimeout:
        return False

    # Click and intercept the download event
    try:
        with page.expect_download(timeout=15000) as dl_info:
            invoice_btn.click()
        download = dl_info.value
        filepath = os.path.join(dest_dir, f"{base_name}.tmp")
        download.save_as(filepath)
        _save_as_pdf(filepath, dest_dir, base_name)
        return True
    except PlaywrightTimeout:
        pass

    # Fallback: check if a new tab opened with the invoice
    try:
        all_pages = page.context.pages
        if len(all_pages) > 1:
            new_page = all_pages[-1]
            time.sleep(2)
            url = new_page.url
            if url and url != "about:blank":
                response = page.context.request.get(url)
                if response.ok:
                    filepath = os.path.join(dest_dir, f"{base_name}.tmp")
                    Path(filepath).write_bytes(response.body())
                    _save_as_pdf(filepath, dest_dir, base_name)
                    new_page.close()
                    return True
            new_page.close()
    except Exception:
        pass

    return False



def _save_as_pdf(filepath: str, dest_dir: str, base_name: str):
    """
    Inspect the downloaded file's actual content. If it's a ZIP, extract
    PDFs from it. If it's already a PDF, rename it. Handles nested ZIPs too.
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
