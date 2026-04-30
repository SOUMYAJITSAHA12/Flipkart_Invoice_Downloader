"""
Flipkart Invoice Bulk Downloader - Flask Web App
"""

import json
import os
import re
import threading
import uuid
from datetime import datetime

import requests as http_requests
from flask import Flask, Response, jsonify, render_template, request, send_file

import downloader
import amazon_downloader

app = Flask(__name__)

_jobs: dict[str, dict] = {}
_job_events: dict[str, list[dict]] = {}
_lock = threading.Lock()

MAX_CONCURRENT_DOWNLOADS = int(os.environ.get("MAX_CONCURRENT", "4"))
_download_semaphore = threading.Semaphore(MAX_CONCURRENT_DOWNLOADS)

# ──────────────────────────────────────────────
#  Pages
# ──────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")


# ──────────────────────────────────────────────
#  Login API
# ──────────────────────────────────────────────

@app.route("/api/login", methods=["POST"])
def api_login():
    """Open a real browser window for the user to log in to Flipkart manually."""
    data = request.get_json(silent=True) or {}
    phone = data.get("phone", "").strip()
    group = data.get("group", "").strip()

    if not phone or len(phone) < 10:
        return jsonify({"success": False, "error": "Enter a valid phone number."}), 400

    result_holder = {}
    done_event = threading.Event()

    def run():
        result_holder.update(downloader.open_login_browser(phone))
        done_event.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    done_event.wait(timeout=330)

    if not done_event.is_set():
        return jsonify({"success": False, "error": "Login timed out."}), 408

    if result_holder.get("success") and group:
        downloader.set_account_group(phone, group)

    status = 200 if result_holder.get("success") else 400
    return jsonify(result_holder), status


@app.route("/api/accounts/<phone>/group", methods=["PUT"])
def api_set_group(phone):
    """Update the group label for an existing account."""
    data = request.get_json(silent=True) or {}
    group = data.get("group", "").strip()
    if not downloader.account_exists(phone):
        return jsonify({"success": False, "error": "Account not found."}), 404
    downloader.set_account_group(phone, group)
    return jsonify({"success": True})


# ──────────────────────────────────────────────
#  Accounts API
# ──────────────────────────────────────────────

@app.route("/api/accounts", methods=["GET"])
def api_accounts():
    accounts = downloader.list_accounts()
    return jsonify({"accounts": accounts})


@app.route("/api/accounts/<phone>", methods=["DELETE"])
def api_remove_account(phone):
    removed = downloader.remove_account(phone)
    if removed:
        return jsonify({"success": True, "message": f"Account {phone} removed."})
    return jsonify({"success": False, "error": "Account not found."}), 404


# ──────────────────────────────────────────────
#  Session Import / Export
# ──────────────────────────────────────────────

@app.route("/api/export-session/<phone>")
def api_export_session(phone):
    """Download a session JSON file for backup or transfer to another server."""
    safe = re.sub(r"[^\d]", "", phone)
    path = os.path.join(downloader.SESSIONS_DIR, f"{safe}.json")
    if not os.path.exists(path):
        return jsonify({"error": "Session not found."}), 404
    return send_file(path, mimetype="application/json", as_attachment=True,
                     download_name=f"flipkart-session-{safe}.json")


@app.route("/api/export-all-sessions")
def api_export_all_sessions():
    """Download all session files + groups as a single ZIP."""
    import zipfile, tempfile
    accounts = downloader.list_accounts()
    if not accounts:
        return jsonify({"error": "No accounts to export."}), 404

    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
    tmp.close()
    with zipfile.ZipFile(tmp.name, "w", zipfile.ZIP_DEFLATED) as zf:
        for acc in accounts:
            sf = acc["session_file"]
            if os.path.exists(sf):
                zf.write(sf, arcname=os.path.basename(sf))
        groups_file = os.path.join(downloader.SESSIONS_DIR, "groups.json")
        if os.path.exists(groups_file):
            zf.write(groups_file, arcname="groups.json")

    return send_file(tmp.name, mimetype="application/zip", as_attachment=True,
                     download_name="flipkart-sessions-export.zip")


@app.route("/api/import-session", methods=["POST"])
def api_import_session():
    """Import a session JSON file (single account)."""
    phone = request.form.get("phone", "").strip()
    group = request.form.get("group", "").strip()
    file = request.files.get("file")

    if not phone or len(phone) < 10:
        return jsonify({"success": False, "error": "Enter a valid phone number."}), 400
    if not file:
        return jsonify({"success": False, "error": "No file uploaded."}), 400

    safe = re.sub(r"[^\d]", "", phone)
    try:
        content = file.read()
        json.loads(content)
    except (json.JSONDecodeError, Exception):
        return jsonify({"success": False, "error": "Invalid JSON file."}), 400

    os.makedirs(downloader.SESSIONS_DIR, exist_ok=True)
    dest = os.path.join(downloader.SESSIONS_DIR, f"{safe}.json")
    with open(dest, "wb") as f:
        f.write(content)

    if group:
        downloader.set_account_group(phone, group)

    return jsonify({"success": True, "message": f"Session imported for {phone}."})


@app.route("/api/import-sessions-zip", methods=["POST"])
def api_import_sessions_zip():
    """Import a ZIP file containing multiple session JSONs + groups.json."""
    import zipfile, tempfile
    file = request.files.get("file")
    if not file:
        return jsonify({"success": False, "error": "No file uploaded."}), 400

    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
    file.save(tmp.name)
    tmp.close()

    if not zipfile.is_zipfile(tmp.name):
        os.remove(tmp.name)
        return jsonify({"success": False, "error": "Invalid ZIP file."}), 400

    os.makedirs(downloader.SESSIONS_DIR, exist_ok=True)
    imported = 0
    try:
        with zipfile.ZipFile(tmp.name, "r") as zf:
            for name in zf.namelist():
                if not name.endswith(".json"):
                    continue
                data = zf.read(name)
                dest = os.path.join(downloader.SESSIONS_DIR, os.path.basename(name))
                with open(dest, "wb") as f:
                    f.write(data)
                imported += 1
    except Exception as e:
        return jsonify({"success": False, "error": f"Import failed: {str(e)}"}), 500
    finally:
        os.remove(tmp.name)

    return jsonify({"success": True, "message": f"Imported {imported} file(s)."})


# ──────────────────────────────────────────────
#  Sync to Cloud
# ──────────────────────────────────────────────

@app.route("/api/sync-to-cloud", methods=["POST"])
def api_sync_to_cloud():
    """Package all sessions and push them to a remote server."""
    import zipfile, tempfile

    data = request.get_json(silent=True) or {}
    cloud_url = data.get("cloud_url", "").strip().rstrip("/")
    if not cloud_url:
        return jsonify({"success": False, "error": "Cloud URL is required."}), 400

    accounts = downloader.list_accounts()
    if not accounts:
        return jsonify({"success": False, "error": "No accounts to sync."}), 400

    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
    tmp.close()
    try:
        with zipfile.ZipFile(tmp.name, "w", zipfile.ZIP_DEFLATED) as zf:
            for acc in accounts:
                sf = acc["session_file"]
                if os.path.exists(sf):
                    zf.write(sf, arcname=os.path.basename(sf))
            groups_file = os.path.join(downloader.SESSIONS_DIR, "groups.json")
            if os.path.exists(groups_file):
                zf.write(groups_file, arcname="groups.json")

        target = f"{cloud_url}/api/import-sessions-zip"
        with open(tmp.name, "rb") as f:
            resp = http_requests.post(target, files={"file": ("sessions.zip", f, "application/zip")}, timeout=30)

        if resp.status_code == 200:
            result = resp.json()
            if result.get("success"):
                return jsonify({"success": True, "message": f"Synced {len(accounts)} account(s) to cloud."})
            return jsonify({"success": False, "error": result.get("error", "Cloud server rejected the upload.")}), 400
        return jsonify({"success": False, "error": f"Cloud server returned {resp.status_code}."}), 502

    except http_requests.exceptions.ConnectionError:
        return jsonify({"success": False, "error": "Cannot connect to cloud server. Check the URL."}), 502
    except http_requests.exceptions.Timeout:
        return jsonify({"success": False, "error": "Cloud server timed out."}), 504
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500
    finally:
        try:
            os.remove(tmp.name)
        except OSError:
            pass


# ──────────────────────────────────────────────
#  Amazon Login API
# ──────────────────────────────────────────────

@app.route("/api/amazon/login", methods=["POST"])
def api_amazon_login():
    """Open a real browser window for the user to log in to Amazon manually."""
    data = request.get_json(silent=True) or {}
    email = data.get("email", "").strip()
    group = data.get("group", "").strip()

    if not email or "@" not in email:
        return jsonify({"success": False, "error": "Enter a valid email address."}), 400

    result_holder = {}
    done_event = threading.Event()

    def run():
        result_holder.update(amazon_downloader.open_login_browser(email))
        done_event.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    done_event.wait(timeout=330)

    if not done_event.is_set():
        return jsonify({"success": False, "error": "Login timed out."}), 408

    if result_holder.get("success") and group:
        amazon_downloader.set_account_group(email, group)

    status = 200 if result_holder.get("success") else 400
    return jsonify(result_holder), status


@app.route("/api/amazon/accounts", methods=["GET"])
def api_amazon_accounts():
    accounts = amazon_downloader.list_accounts()
    return jsonify({"accounts": accounts})


@app.route("/api/amazon/accounts/<path:email>", methods=["DELETE"])
def api_amazon_remove_account(email):
    removed = amazon_downloader.remove_account(email)
    if removed:
        return jsonify({"success": True, "message": f"Amazon account {email} removed."})
    return jsonify({"success": False, "error": "Account not found."}), 404


@app.route("/api/amazon/accounts/<path:email>/group", methods=["PUT"])
def api_amazon_set_group(email):
    data = request.get_json(silent=True) or {}
    group = data.get("group", "").strip()
    if not amazon_downloader.account_exists(email):
        return jsonify({"success": False, "error": "Account not found."}), 404
    amazon_downloader.set_account_group(email, group)
    return jsonify({"success": True})


# ──────────────────────────────────────────────
#  Amazon Download API
# ──────────────────────────────────────────────

@app.route("/api/amazon/download", methods=["POST"])
def api_amazon_download():
    """Start a background Amazon invoice download job."""
    data = request.get_json(silent=True) or {}
    email = data.get("email", "").strip()
    from_str = data.get("from_date", "").strip()
    to_str = data.get("to_date", "").strip()

    if not email or not from_str or not to_str:
        return jsonify({"success": False, "error": "Email, from_date, and to_date are required."}), 400

    if not amazon_downloader.account_exists(email):
        return jsonify({"success": False, "error": "Account not found. Please log in first."}), 400

    try:
        from_date = datetime.strptime(from_str, "%Y-%m-%d")
        to_date = datetime.strptime(to_str, "%Y-%m-%d")
    except ValueError:
        return jsonify({"success": False, "error": "Dates must be in YYYY-MM-DD format."}), 400

    if from_date > to_date:
        return jsonify({"success": False, "error": "from_date must be before to_date."}), 400

    job_id = uuid.uuid4().hex[:12]

    with _lock:
        _jobs[job_id] = {"status": "running", "email": email}
        _job_events[job_id] = []

    def run():
        import traceback
        def on_progress(data):
            print(f"[AMZ-JOB {job_id}] {data.get('stage', '?')}: {data.get('message', '')}", flush=True)
            with _lock:
                _job_events.setdefault(job_id, []).append(data)

        on_progress({"stage": "queued", "message": "Waiting for available slot..."})
        _download_semaphore.acquire()
        try:
            on_progress({"stage": "starting", "message": "Launching browser..."})
            result = amazon_downloader.download_all_invoices(email, from_date, to_date, job_id, on_progress)
            print(f"[AMZ-JOB {job_id}] RESULT: {result}", flush=True)
        except Exception as e:
            print(f"[AMZ-JOB {job_id}] CRASHED: {e}", flush=True)
            traceback.print_exc()
            result = {"success": False, "error": str(e)}
        finally:
            _download_semaphore.release()

        with _lock:
            _jobs[job_id] = {**_jobs.get(job_id, {}), **result, "status": "done"}
            _job_events.setdefault(job_id, []).append({
                "stage": "complete",
                "result": result,
            })

    thread = threading.Thread(target=run, daemon=True)
    thread.start()

    return jsonify({"success": True, "job_id": job_id})


# ──────────────────────────────────────────────
#  Download API (Flipkart)
# ──────────────────────────────────────────────

@app.route("/api/download", methods=["POST"])
def api_download():
    """Start a background invoice download job."""
    data = request.get_json(silent=True) or {}
    phone = data.get("phone", "").strip()
    from_str = data.get("from_date", "").strip()
    to_str = data.get("to_date", "").strip()

    if not phone or not from_str or not to_str:
        return jsonify({"success": False, "error": "Phone, from_date, and to_date are required."}), 400

    if not downloader.account_exists(phone):
        return jsonify({"success": False, "error": "Account not found. Please log in first."}), 400

    try:
        from_date = datetime.strptime(from_str, "%Y-%m-%d")
        to_date = datetime.strptime(to_str, "%Y-%m-%d")
    except ValueError:
        return jsonify({"success": False, "error": "Dates must be in YYYY-MM-DD format."}), 400

    if from_date > to_date:
        return jsonify({"success": False, "error": "from_date must be before to_date."}), 400

    job_id = uuid.uuid4().hex[:12]

    with _lock:
        _jobs[job_id] = {"status": "running", "phone": phone}
        _job_events[job_id] = []

    def run():
        import traceback
        def on_progress(data):
            print(f"[JOB {job_id}] {data.get('stage', '?')}: {data.get('message', '')}", flush=True)
            with _lock:
                _job_events.setdefault(job_id, []).append(data)

        on_progress({"stage": "queued", "message": "Waiting for available slot..."})
        _download_semaphore.acquire()
        try:
            on_progress({"stage": "starting", "message": "Launching browser..."})
            result = downloader.download_all_invoices(phone, from_date, to_date, job_id, on_progress)
            print(f"[JOB {job_id}] RESULT: {result}", flush=True)
        except Exception as e:
            print(f"[JOB {job_id}] CRASHED: {e}", flush=True)
            traceback.print_exc()
            result = {"success": False, "error": str(e)}
        finally:
            _download_semaphore.release()

        with _lock:
            _jobs[job_id] = {**_jobs.get(job_id, {}), **result, "status": "done"}
            _job_events.setdefault(job_id, []).append({
                "stage": "complete",
                "result": result,
            })

    thread = threading.Thread(target=run, daemon=True)
    thread.start()

    return jsonify({"success": True, "job_id": job_id})


@app.route("/api/job-status/<job_id>")
def api_job_status(job_id):
    """REST endpoint to poll job status (fallback for SSE failures)."""
    with _lock:
        job = _jobs.get(job_id)
        events = list(_job_events.get(job_id, []))

    if not job:
        return jsonify({"error": "Job not found."}), 404

    last_event = events[-1] if events else {}
    return jsonify({
        "status": job.get("status", "unknown"),
        "last_event": last_event,
        "job": job,
    })


@app.route("/api/progress/<job_id>")
def api_progress(job_id):
    """Server-Sent Events stream for download progress."""
    import time as _time

    def generate():
        last_idx = 0
        stale_count = 0
        while True:
            with _lock:
                events = _job_events.get(job_id, [])
                new_events = events[last_idx:]
                last_idx = len(events)
                job = _jobs.get(job_id)

            if new_events:
                stale_count = 0
            else:
                stale_count += 1

            for ev in new_events:
                yield f"data: {json.dumps(ev)}\n\n"
                if ev.get("stage") == "complete":
                    return

            if not job or job.get("status") == "done":
                if job:
                    yield f"data: {json.dumps({'stage': 'complete', 'result': job})}\n\n"
                return

            # Send keepalive comment every 10 iterations (~10s) to prevent timeout
            if stale_count > 0 and stale_count % 10 == 0:
                yield ": keepalive\n\n"

            _time.sleep(1)

    return Response(generate(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.route("/api/download-file/<job_id>")
def api_download_file(job_id):
    """Serve the generated ZIP file."""
    with _lock:
        job = _jobs.get(job_id)

    if not job:
        return jsonify({"error": "Job not found."}), 404

    zip_path = job.get("zip_path")
    if not zip_path or not os.path.exists(zip_path):
        return jsonify({"error": "ZIP file not available."}), 404

    download_name = job.get("zip_name", f"flipkart-invoices-{job_id}.zip")
    return send_file(
        zip_path,
        mimetype="application/zip",
        as_attachment=True,
        download_name=download_name,
    )


# ──────────────────────────────────────────────
#  Entry point
# ──────────────────────────────────────────────

if __name__ == "__main__":
    os.makedirs(downloader.SESSIONS_DIR, exist_ok=True)
    os.makedirs(downloader.DOWNLOADS_DIR, exist_ok=True)
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
