"""Finance / Account area: settle the claims the Medical Claims Officer brought to Accounts (cheque or e-payment), then the officer
brings them back from finance. Finance sees amounts and the clinic's bank details only, never the medical details of a claim."""

import csv
import io

from flask import Blueprint, Response, g, redirect, render_template, request, url_for

from .core import (
    PAY_METHODS,
    audit,
    csv_safe,
    flash_t,
    get_db,
    like,
    login_required,
    order_by,
    page_arg,
    paginate,
    q,
    to_id,
    today,
    valid_date,
)
from .services import METHOD_EN, Blocked, finance_settle

bp = Blueprint("finance", __name__, url_prefix="/finance")
SORT = {
    "claim_no": "c.claim_no",
    "clinic": "cl.clinic_name COLLATE NOCASE",
    "amount": "COALESCE(c.payable_cents, c.amount_cents)",
    "date": "c.pay_date",
    "id": "c.id",
}


@bp.before_request
@login_required("finance")
def _guard():
    pass


def _list(view):
    a = request.args
    s = a.get("s", "").strip()[:100]
    status = "BringToAcc" if view == "todo" else None
    where, args = (
        ["c.status=?"] if status else ["c.status IN ('Settle','BringFromFinance','Paid')"],
        [status] if status else [],
    )
    if s:
        where.append(
            "(c.claim_no LIKE ? ESCAPE '\\' OR cl.clinic_name LIKE ? ESCAPE '\\' OR c.pay_ref LIKE ? ESCAPE '\\')"
        )
        args += [like(s)] * 3
    if to_id(a.get("clinic")):
        where.append("c.clinic_id=?")
        args.append(to_id(a["clinic"]))
    if view == "done" and a.get("method") in PAY_METHODS:
        where.append("c.pay_method=?")
        args.append(a["method"])
    if view == "done" and valid_date(a.get("from", "")):
        where.append("c.pay_date>=?")
        args.append(a["from"])
    if view == "done" and valid_date(a.get("to", "")):
        where.append("c.pay_date<=?")
        args.append(a["to"])
    return " AND ".join(where), args, s


@bp.route("/")
def index():
    view = "done" if request.args.get("view") == "done" else "todo"
    w, a, s = _list(view)
    order, sort, dir_ = order_by(SORT, "id" if view == "todo" else "date", "asc" if view == "todo" else "desc")
    tot = q(
        f"SELECT COUNT(*) n, COALESCE(SUM(COALESCE(c.payable_cents, c.amount_cents)),0) s FROM claims c JOIN clinics cl ON cl.id=c.clinic_id WHERE {w}",
        a,
        one=True,
    )
    pg = paginate(tot["n"], page_arg(), 30)
    rows = q(
        f"""SELECT c.id, c.claim_no, c.clinic_id, c.status, c.amount_cents, c.payable_cents, c.deduct_reason, c.pay_date, c.pay_method, c.pay_ref, c.pay_amount_cents,
                 cl.clinic_code, cl.clinic_name, cl.bank_name, cl.bank_account_name, cl.bank_account_number
                 FROM claims c JOIN clinics cl ON cl.id=c.clinic_id WHERE {w} ORDER BY {order} LIMIT ? OFFSET ?""",
        (*a, pg["per_page"], pg["offset"]),
    )
    clinics = q("SELECT id, clinic_name FROM clinics ORDER BY clinic_name")
    return render_template(
        "finance/index.html",
        rows=rows,
        pg=pg,
        view=view,
        sort=sort,
        dir=dir_,
        total_cents=tot["s"],
        clinics=clinics,
        args=request.args,
        methods=PAY_METHODS,
        s=s,
    )


@bp.route("/settle", methods=["POST"])
def settle():
    f = request.form
    ids = [to_id(i) for i in f.getlist("claim_id")]
    nxt = url_for("finance.index")
    day, method, ref = f.get("settle_date", "").strip(), f.get("method", ""), f.get("pay_ref", "").strip()[:60]
    if not ids or None in ids:
        flash_t("nothing_selected", "err")
    elif not valid_date(day) or day > today() or method not in PAY_METHODS or not ref:
        flash_t("settle_err", "err")
    else:
        try:
            n = finance_settle(g.user, ids, day, method, ref)
        except Blocked as e:
            flash_t(e.key, "err")
            return redirect(nxt)
        flash_t("settled" if n else "review_conflict", "ok" if n else "err")
    return redirect(nxt)


@bp.route("/export.csv")
def export_csv():
    w, a, _ = _list("done")
    rows = q(
        f"""SELECT c.claim_no, cl.clinic_code, cl.clinic_name, cl.bank_name, cl.bank_account_number, c.status, c.pay_date, c.pay_method, c.pay_ref,
                 COALESCE(c.pay_amount_cents, c.payable_cents, c.amount_cents) paid FROM claims c JOIN clinics cl ON cl.id=c.clinic_id WHERE {w} ORDER BY c.pay_date, c.id""",
        a,
    )
    buf = io.StringIO()
    wr = csv.writer(buf)
    wr.writerow(
        [
            "Notice No",
            "Clinic ID",
            "Clinic",
            "Bank",
            "Account no",
            "Status",
            "Settle date",
            "Method",
            "Reference",
            "Amount USD",
        ]
    )
    for r in rows:
        wr.writerow(
            [
                csv_safe(v)
                for v in (
                    r["claim_no"],
                    r["clinic_code"],
                    r["clinic_name"],
                    r["bank_name"],
                    r["bank_account_number"],
                    r["status"],
                    r["pay_date"] or "",
                    METHOD_EN.get(r["pay_method"], ""),
                    r["pay_ref"] or "",
                    "%.2f" % (r["paid"] / 100),
                )
            ]
        )
    audit("finance.export", detail=request.query_string.decode()[:200])
    get_db().commit()
    return Response(
        "\ufeff" + buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=pccms_finance.csv"},
    )
