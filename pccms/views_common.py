"""Routes shared by both roles: language, claim detail, tracking JSON, file download. Clinic isolation enforced here."""

import io
import secrets
import unicodedata
import zipfile
from pathlib import Path

from flask import Blueprint, abort, current_app, g, jsonify, redirect, render_template, request, send_file, session

from .core import ALLOWED_EXT, STATUSES, audit, fdatetime, get_db, login_required, now, q, safe_next

bp = Blueprint("common", __name__)
STAFF_OR_CLINIC = ("claims_officer", "clinic_admin")  # the System Admin manages accounts only and never sees claims


@bp.route("/lang/<code>")
def set_lang(code):
    if code in ("en", "km"):
        session["lang"] = code
    return redirect(safe_next(request.args.get("next")) or "/")


def clean_filename(name, ext):
    """Display name for a download. Keeps Unicode (Khmer!) letters, drops paths and control characters.
    (werkzeug's secure_filename strips every non-ASCII character: 'ឯកសារ.pdf' became just 'pdf'.)"""
    name = unicodedata.normalize("NFC", (name or "").replace("\\", "/").rsplit("/", 1)[-1])
    name = "".join(ch for ch in name if ch.isprintable() and ch not in '<>:"|?*').strip(" .")
    if not name.lower().endswith("." + ext):
        name = (name or "file") + "." + ext
    return name[:120]


def _is_ooxml(data):
    """A real .docx/.xlsx is a zip that contains [Content_Types].xml (a bare 'PK' header is not enough)."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            return "[Content_Types].xml" in z.namelist()
    except zipfile.BadZipFile:
        return False


def get_claim_or_404(claim_id):
    """Fetch a claim the current user may see (officer: any; clinic: own clinic only)."""
    c = q(
        """SELECT c.*, cl.clinic_name, cl.clinic_code FROM claims c JOIN clinics cl ON cl.id=c.clinic_id WHERE c.id=?""",
        (claim_id,),
        one=True,
    )
    if (
        g.user["role"] == "system_admin"
        or c is None
        or (g.user["role"] == "clinic_admin" and c["clinic_id"] != g.user["clinic_id"])
    ):
        abort(404)
    return c


def render_claim_detail(c):
    """Claim detail page. The officer also gets the action that fits the current status (Received / Payment Done / Reject)."""
    claim_id = c["id"]
    files = q("SELECT * FROM claim_files WHERE claim_id=? ORDER BY id", (claim_id,))
    track = q(
        """SELECT ct.*, u.username, b.batch_no FROM claim_trackings ct LEFT JOIN users u ON u.id=ct.action_by_user_id
                 LEFT JOIN transmittal_batches b ON b.id=ct.transmittal_batch_id WHERE ct.claim_id=? ORDER BY ct.action_date, ct.id""",
        (claim_id,),
    )
    requests = q(
        "SELECT r.*, u.username FROM doc_requests r LEFT JOIN users u ON u.id=r.requested_by WHERE r.claim_id=? ORDER BY r.id DESC",
        (claim_id,),
    )
    open_request = next((r for r in requests if r["fulfilled_at"] is None), None)
    return render_template(
        "claim_detail.html", c=c, files=files, track=track, requests=requests, open_request=open_request
    )


@bp.route("/claims/<id:claim_id>")
@login_required(STAFF_OR_CLINIC)
def claim_detail(claim_id):
    return render_claim_detail(get_claim_or_404(claim_id))


@bp.route("/claims/<id:claim_id>/tracking")
@login_required(STAFF_OR_CLINIC)
def tracking_json(claim_id):
    c = get_claim_or_404(claim_id)
    rows = q(
        "SELECT status, action_date, note FROM claim_trackings WHERE claim_id=? ORDER BY action_date, id", (claim_id,)
    )
    created = next((r["action_date"] for r in rows if r["note"] == "created"), c["created_at"])
    edited = [r["action_date"] for r in rows if r["note"] == "edited"]
    when = {
        st: next(
            (
                fdatetime(r["action_date"])
                for r in reversed(rows)
                if r["status"] == st
                and r["note"] not in ("edited",)
                and not (r["note"] or "").startswith(("Deduction", "Documents", "Clinic"))
            ),
            None,
        )
        for st in STATUSES
    }
    return jsonify(
        status=c["status"],
        claim_no=c["claim_no"],
        patient=c["patient_name"],
        created=fdatetime(created),
        last_edited=fdatetime(edited[-1]) if edited else fdatetime(created),
        when=when,
        reject_reason=c["reject_reason"],
        pay_ref=c["pay_ref"],
    )


@bp.route("/files/<id:file_id>")
@login_required(STAFF_OR_CLINIC)
def download_file(file_id):
    f = q("SELECT * FROM claim_files WHERE id=?", (file_id,), one=True)
    if f is None:
        abort(404)
    get_claim_or_404(f["claim_id"])
    path = Path(current_app.config["UPLOAD_DIR"]) / f["stored_name"]
    if not path.is_file():
        abort(404)
    audit("file.download", "claim", f["claim_id"], f["original_name"])
    get_db().commit()
    return send_file(path, as_attachment=True, download_name=f["original_name"])


@bp.route("/claims/<id:claim_id>/files.zip")
@login_required(STAFF_OR_CLINIC)
def download_zip(claim_id):
    c = get_claim_or_404(claim_id)
    files = q("SELECT * FROM claim_files WHERE claim_id=?", (claim_id,))
    if not files:
        abort(404)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for i, f in enumerate(files, 1):
            p = Path(current_app.config["UPLOAD_DIR"]) / f["stored_name"]
            if p.is_file():
                z.write(p, "%02d_%s" % (i, f["original_name"].replace("/", "_")))
    buf.seek(0)
    audit("file.zip", "claim", claim_id)
    get_db().commit()
    return send_file(buf, as_attachment=True, download_name="%s_files.zip" % c["claim_no"], mimetype="application/zip")


def save_uploads(claim_id, user_id, files, written=None):
    """Store uploaded files with random names. Returns the list of rejected original names."""
    rejected = []
    have = q("SELECT COUNT(*) n FROM claim_files WHERE claim_id=?", (claim_id,), one=True)["n"]
    cap = current_app.config["MAX_FILES_PER_CLAIM"]
    for f in files:
        if not f or not f.filename:
            continue
        name = f.filename
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        data = f.read()
        head = data[:8]
        ok_magic = {
            "pdf": head.startswith(b"%PDF"),
            "png": head.startswith(b"\x89PNG\r\n\x1a\n"),
            "jpg": head[:3] == b"\xff\xd8\xff",
            "jpeg": head[:3] == b"\xff\xd8\xff",
            "webp": head[:4] == b"RIFF" and head[8:12] == b"WEBP",
            "docx": head[:2] == b"PK" and _is_ooxml(data),
            "xlsx": head[:2] == b"PK" and _is_ooxml(data),
        }.get(ext, False)
        if (
            ext not in ALLOWED_EXT
            or not ok_magic
            or not data
            or len(data) > current_app.config["MAX_FILE_BYTES"]
            or have >= cap
        ):
            rejected.append(name)
            continue
        stored = secrets.token_hex(16) + "." + ext
        path = Path(current_app.config["UPLOAD_DIR"], stored)
        path.write_bytes(data)
        if written is not None:
            written.append(path)  # lets the caller delete the files again if the database write fails
        get_db().execute(
            "INSERT INTO claim_files(claim_id,original_name,stored_name,size_bytes,uploaded_by,uploaded_at) VALUES (?,?,?,?,?,?)",
            (claim_id, clean_filename(name, ext), stored, len(data), user_id, now()),
        )
        have += 1
    return rejected


def render_slip(b, back_url):
    """Printable transmittal slip, used by the clinic (own batches) and read-only by the Claims Officer."""
    items = q(
        """SELECT c.*, bc.amount_cents AS slip_cents FROM batch_claims bc JOIN claims c ON c.id=bc.claim_id
                 WHERE bc.batch_id=? ORDER BY c.patient_name""",
        (b["id"],),
    )
    clinic = q("SELECT * FROM clinics WHERE id=?", (b["clinic_id"],), one=True)
    return render_template("clinic/slip.html", b=b, items=items, clinic=clinic, back_url=back_url)
