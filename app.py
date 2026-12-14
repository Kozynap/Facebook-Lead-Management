import io
import os
import re
from datetime import datetime

from flask import Flask, jsonify, render_template, request, send_file, session
from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

import audit
import auth
import db
import importer
import sheets_sync
from security_headers import register_security_headers

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
AUTH_SETTINGS = auth.AuthSettings.for_directory(BASE_DIR)
SHEETS_SYNCER = sheets_sync.SheetsSyncer(lambda: sheets_sync.load_settings(sheets_sync.settings_path(BASE_DIR)))

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES
register_security_headers(app)
auth.register_auth(app, AUTH_SETTINGS)
db.init_db()


def _display(iso_str):
    if not iso_str:
        return None
    try:
        dt = datetime.fromisoformat(iso_str)
        return dt.strftime("%d %b %Y, %I:%M %p")
    except ValueError:
        return iso_str


def _asset_version(*rel_parts):
    """File mtime used as a cache-busting query param, so a browser can
    never serve a stale static/js or static/css file against newer HTML."""
    path = os.path.join(BASE_DIR, "static", *rel_parts)
    try:
        return str(int(os.path.getmtime(path)))
    except OSError:
        return "0"


@app.context_processor
def inject_asset_versions():
    return {
        "css_version": _asset_version("css", "style.css"),
        "js_version": _asset_version("js", "app.js"),
    }


@app.after_request
def send_queued_log_rows_after_response(response):
    if not request.path.startswith("/static/"):
        response.call_on_close(SHEETS_SYNCER.flush_if_due)
    return response


def _actor():
    return audit.Actor(user=session.get(auth.SESSION_USER_KEY, "anonymous"), ip=auth.client_ip())


@app.errorhandler(413)
def upload_too_large(_error):
    limit_mb = MAX_UPLOAD_BYTES // (1024 * 1024)
    return jsonify({"error": f"Upload is too large (limit {limit_mb} MB)."}), 413


def _json_body():
    body = request.get_json(force=True, silent=True)
    return body if isinstance(body, dict) else {}


def _secret_rejection(noun, is_configured, matches):
    """Response to send when a code or password is missing or wrong, else None."""
    if not is_configured:
        return jsonify({"error": f"{noun.capitalize()} is not configured on the server."}), 503
    if not matches:
        return jsonify({"error": f"Incorrect {noun}."}), 403
    return None


def _download_code_rejection(body):
    return _secret_rejection(
        "download code",
        auth.download_code_is_configured(AUTH_SETTINGS),
        auth.download_code_matches(AUTH_SETTINGS, body.get("code")),
    )


def _upload_password_rejection():
    return _secret_rejection(
        "upload password",
        auth.upload_code_is_configured(AUTH_SETTINGS),
        auth.upload_code_matches(AUTH_SETTINGS, request.form.get("code")),
    )


def _status_matches(stored_status, filter_value):
    """A lead's status column can hold multiple comma-separated tags -
    matches if filter_value is any one of them."""
    return filter_value in [s.strip() for s in (stored_status or "").split(",")]


def _format_sales_value(v):
    if v is None:
        return ""
    if float(v).is_integer():
        return int(v)
    return v


@app.route("/")
def index():
    return render_template(
        "index.html",
        status_options=db.STATUS_OPTIONS,
        hv_pipeline_statuses=db.HV_PIPELINE_STATUSES,
        sales_persons=db.SALES_PERSONS,
    )


@app.route("/api/meta")
def api_meta():
    return jsonify({
        "last_created": _display(db.get_last_created()),
        "last_updated": _display(db.get_meta("last_upload_at")),
        "months": db.get_distinct_months(),
        "areas": db.get_area_counts(),
        "unassigned_campaign_count": db.get_unassigned_campaign_count(),
        "status_options": db.STATUS_OPTIONS,
        "hv_pipeline_statuses": db.HV_PIPELINE_STATUSES,
    })


@app.route("/api/leads")
def api_leads():
    return jsonify(db.get_all_leads())


@app.route("/api/campaign-map")
def api_campaign_map_get():
    return jsonify(db.get_campaigns_with_area())


@app.route("/api/campaign-map", methods=["POST"])
def api_campaign_map_set():
    body = _json_body()
    campaign = body.get("campaign")
    area = body.get("area") or None

    if not campaign:
        return jsonify({"error": "campaign is required"}), 400
    if area is not None and area not in db.AREAS:
        return jsonify({"error": "Invalid area."}), 400

    previous_area = db.set_campaign_area(campaign, area)
    audit.record_campaign_area_change(_actor(), campaign, previous_area, area)
    return jsonify({"campaign": campaign, "area": area})


def _build_client_tracking_workbook(filtered):
    """Shared xlsx builder for both export routes below - one filters
    leads by area/month/campaign/status, the other by an explicit id
    list, but the resulting sheet looks the same either way."""
    headers = [
        "Date", "Phone", "Full Name", "Called by", "Status", "Attempts Made",
        "Home Visit Date", "Sales Value (Rs)", "Model Name", "Remarks",
        "Street Address", "Email", "Customer ID",
    ]
    wb = Workbook()
    ws = wb.active
    ws.title = "Client Tracking"
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    ws.freeze_panes = "A2"

    def row_values(l):
        return [
            l["created_date"], l["phone"], l["full_name"], l["sales_person"],
            l["status"], f"Attempt {l['attempts']}",
            l["home_visit_date"], _format_sales_value(l["sales_value"]), l["model_name"],
            l["remarks"],
            l["street_address"], l["email"], l["id"],
        ]

    for l in filtered:
        ws.append(row_values(l))

    widths = [len(h) for h in headers]
    for l in filtered:
        for i, val in enumerate(row_values(l)):
            widths[i] = max(widths[i], len(str(val or "")))
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = min(w + 2, 45)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


@app.route("/api/export/tracking", methods=["POST"])
def export_tracking():
    body = _json_body()

    rejection = _download_code_rejection(body)
    if rejection:
        return rejection

    area = body.get("area", "")
    month = body.get("month", "all")
    date_from = body.get("date_from", "")
    date_to = body.get("date_to", "")
    campaign = body.get("campaign", "")
    statuses = body.get("status") or []

    leads = db.get_all_leads()
    filtered = [
        l for l in leads
        if (not area or l["area"] == area)
        and (month == "all" or l["created_month"] == month)
        and (not date_from or l["created_date"] >= date_from)
        and (not date_to or l["created_date"] <= date_to)
        and (not campaign or l["campaign_name"] == campaign)
        and (not statuses or any(_status_matches(l["status"], s) for s in statuses))
    ]

    buf = _build_client_tracking_workbook(filtered)

    name_bits = [
        area or "all-areas",
        campaign or "all-campaigns",
        month if month != "all" else "all-months",
        "+".join(statuses) if statuses else "all-statuses",
    ]
    filename = "client-tracking_" + "_".join(b.strip().replace(" ", "-") for b in name_bits) + ".xlsx"

    return send_file(
        buf,
        as_attachment=True,
        download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.route("/api/export/leads", methods=["POST"])
def export_leads():
    """Export an explicit set of leads by id - used by the Per-Ad
    Summary drill-down modal, where the client already knows exactly
    which leads a clicked count represents."""
    body = _json_body()

    rejection = _download_code_rejection(body)
    if rejection:
        return rejection

    ids = set(body.get("ids") or [])
    leads = db.get_all_leads()
    filtered = [l for l in leads if l["id"] in ids]

    buf = _build_client_tracking_workbook(filtered)

    label = re.sub(r"[^A-Za-z0-9]+", "-", body.get("label", "")).strip("-") or "leads"
    filename = f"client-tracking_{label}.xlsx"

    return send_file(
        buf,
        as_attachment=True,
        download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.route("/api/upload", methods=["POST"])
def api_upload():
    rejection = _upload_password_rejection()
    if rejection:
        return rejection

    files = request.files.getlist("files")
    if not files:
        return jsonify({"error": "No files were uploaded."}), 400

    os.makedirs(UPLOAD_DIR, exist_ok=True)
    imported_at = datetime.now().astimezone().isoformat()

    total = {"inserted": 0, "updated": 0, "skipped_rows": 0, "files_processed": 0, "errors": []}
    processed_any = False
    new_leads = []
    summaries = []

    for f in files:
        if not f.filename:
            continue
        if not f.filename.lower().endswith(".zip"):
            total["errors"].append(f"{f.filename}: not a .zip file, skipped")
            continue

        data = f.read()

        safe_name = f"{imported_at.replace(':', '-')}__{os.path.basename(f.filename)}"
        with open(os.path.join(UPLOAD_DIR, safe_name), "wb") as out:
            out.write(data)

        stats = importer.process_zip(
            data, f.filename, imported_at,
            on_inserted=lambda record, source: new_leads.append((record, source)),
        )
        for key in ("inserted", "updated", "skipped_rows", "files_processed"):
            total[key] += stats[key]
        total["errors"].extend(stats["errors"])
        summaries.append(audit.UploadSummary(f.filename, stats["inserted"], stats["updated"], stats["skipped_rows"]))
        processed_any = True

    if processed_any:
        db.set_meta("last_upload_at", imported_at)
        audit.record_upload(_actor(), summaries, new_leads)

    return jsonify(total)


@app.route("/api/leads/<path:lead_id>", methods=["PATCH"])
def api_update_lead(lead_id):
    body = _json_body()
    status = body.get("status")
    remarks = body.get("remarks")
    home_visit_date = body.get("home_visit_date")
    sales_person = body.get("sales_person")
    model_name = body.get("model_name")
    increment_attempts = bool(body.get("increment_attempts"))
    decrement_attempts = bool(body.get("decrement_attempts"))

    if status is not None:
        parts = [p.strip() for p in status.split(",") if p.strip()]
        if not parts or any(p not in db.STATUS_OPTIONS for p in parts):
            return jsonify({"error": "Invalid status value."}), 400
        status = db.normalize_status(status)
    if home_visit_date and not DATE_RE.match(home_visit_date):
        return jsonify({"error": "home_visit_date must be YYYY-MM-DD."}), 400
    if sales_person and sales_person not in db.SALES_PERSONS:
        return jsonify({"error": "Invalid value for Called by."}), 400

    sales_value = db.UNSET
    if "sales_value" in body:
        raw = body.get("sales_value")
        sv = ("" if raw is None else str(raw)).strip().replace(",", "")
        if sv == "":
            sales_value = None
        else:
            try:
                sales_value = float(sv)
            except ValueError:
                return jsonify({"error": "Sales value must be a number."}), 400
            if sales_value < 0:
                return jsonify({"error": "Sales value must be a non-negative number."}), 400

    update = db.apply_lead_update(
        lead_id, status=status, remarks=remarks,
        home_visit_date=home_visit_date, sales_person=sales_person,
        increment_attempts=increment_attempts, decrement_attempts=decrement_attempts,
        sales_value=sales_value, model_name=model_name,
    )
    if update is None:
        return jsonify({"error": "Lead not found."}), 404
    audit.record_lead_changes(_actor(), update)
    return jsonify(update.lead)


if __name__ == "__main__":
    app.config["SESSION_COOKIE_SECURE"] = False
    app.run(debug=True, port=5000)
