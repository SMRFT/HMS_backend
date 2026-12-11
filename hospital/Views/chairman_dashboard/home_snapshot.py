from datetime import datetime, timedelta
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework import status
from pyauth.auth import HasRoleAndDataPermission
from .common import (
    IST,
    date_or_clause,
    eval_status,
    get_db,
    get_period_windows,
    get_targets,
    parse_dt_ist,
    to_num,
)


def _sum_revenue_window(db, win):
    """Computes Gross Revenue, Discounts, Net Revenue, and Collections for a period window."""
    gross = 0.0
    disc = 0.0
    collected = 0.0

    # 1. OP Billing (hospital_billing)
    for d in db["hospital_billing"].find(
        {"$and": [{"is_cancelled": {"$ne": True}}, date_or_clause("billed_date", win)]},
        {"total_fees": 1, "discount_amount": 1, "net_amount": 1, "payment_status": 1, "payment_method": 1, "_id": 0},
    ):
        tf = to_num(d.get("total_fees"))
        dc = to_num(d.get("discount_amount"))
        nt = to_num(d.get("net_amount")) if d.get("net_amount") is not None else max(0.0, tf - dc)
        gross += tf
        disc += dc
        if str(d.get("payment_status") or "").lower() in ("paid", "completed", "settled"):
            collected += nt

    # 2. Discharge Billing (hospital_dischargebilling)
    for d in db["hospital_dischargebilling"].find(
        {
            "$and": [
                {"is_cancelled": {"$ne": True}},
                {"status": {"$nin": ["Estimate", "estimate", "Cancelled", "cancelled"]}},
                date_or_clause("bill_date", win),
            ]
        },
        {"total_amount": 1, "discount_amount": 1, "net_amount": 1, "advance_amount": 1, "status": 1, "_id": 0},
    ):
        tot = to_num(d.get("total_amount"))
        dc = to_num(d.get("discount_amount"))
        nt = to_num(d.get("net_amount")) if d.get("net_amount") is not None else max(0.0, tot - dc)
        gross += tot
        disc += dc
        if str(d.get("status") or "").lower() in ("paid", "settled", "completed"):
            collected += nt + to_num(d.get("advance_amount"))

    # 3. Investigations (OP/non-cancelled)
    for d in db["hospital_investbilling"].find(
        {
            "$and": [
                {"is_active": {"$ne": False}},
                {"is_cancelled": {"$ne": True}},
                {"status": {"$nin": ["Cancelled", "cancelled"]}},
                date_or_clause("investBillDate", win),
            ]
        },
        {"total": 1, "discount": 1, "finalPrice": 1, "paymentMethod": 1, "paymentStatus": 1, "_id": 0},
    ):
        if str(d.get("paymentMethod") or "").lower() == "credit":
            continue  # IP credit investigations are consolidated in dischargebilling
        tot = to_num(d.get("total"))
        dc = to_num(d.get("discount"))
        fp = to_num(d.get("finalPrice")) if d.get("finalPrice") is not None else max(0.0, tot - dc)
        gross += tot or fp
        disc += dc
        if str(d.get("paymentStatus") or "").lower() in ("paid", "completed"):
            collected += fp

    # 4. Pharmacy Cash/UPI/Card (non-credit OP/IP direct sales; IP credit is in dischargebilling)
    for d in db["hospital_pharmacybilling"].find(
        {
            "$and": [
                {"is_deleted": {"$ne": True}},
                {"is_cancelled": {"$ne": True}},
                {"billing_status": {"$nin": ["Cancelled", "cancelled", "Estimate", "estimate", "Deleted", "deleted"]}},
                date_or_clause("bill_date", win),
            ]
        },
        {"total_amount": 1, "overall_discount_amount": 1, "net_amount": 1, "payment_mode": 1, "billing_status": 1, "_id": 0},
    ):
        if str(d.get("payment_mode") or "").lower() == "credit":
            continue
        tot = to_num(d.get("total_amount"))
        dc = to_num(d.get("overall_discount_amount"))
        nt = to_num(d.get("net_amount")) if d.get("net_amount") is not None else max(0.0, tot - dc)
        gross += tot or nt
        disc += dc
        if str(d.get("billing_status") or "").lower() in ("paid", "completed", "billed"):
            collected += nt

    net = max(0.0, gross - disc)
    return {
        "gross": round(gross, 2),
        "discount": round(disc, 2),
        "net": round(net, 2),
        "collected": round(collected, 2),
    }


@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def chairman_home_snapshot_api(request):
    """
    Chairman's 12-Tile Daily Snapshot + Annual Target Bar (Today / MTD / YTD / LY).
    Designed to load in < 3 seconds using targeted MongoDB projections.
    """
    client = None
    try:
        client, db, _ = get_db()
        mode = (request.GET.get("mode") or "fy").strip().lower()
        as_of = (request.GET.get("date") or "").strip() or None
        unit = (request.GET.get("unit") or "ALL").strip()

        wins = get_period_windows(mode=mode, ref_date=as_of)
        targets = get_targets(db)

        rev_today = _sum_revenue_window(db, wins["today"])
        rev_mtd = _sum_revenue_window(db, wins["mtd"])
        rev_ytd = _sum_revenue_window(db, wins["ytd"])
        rev_ly_mtd = _sum_revenue_window(db, wins["ly_mtd"])
        rev_ly_ytd = _sum_revenue_window(db, wins["ly_ytd"])

        # Pro-rata MTD target check
        pro_rata_mtd_target = (targets["monthly_revenue_target"] / 30.0) * wins["days_in_month_elapsed"]
        coll_pct_mtd = round((rev_mtd["collected"] / rev_mtd["gross"] * 100.0), 1) if rev_mtd["gross"] > 0 else 0.0

        # 3. Bed Census (live)
        total_beds = int(targets["total_beds"])
        icu_total = int(targets["icu_beds"])
        active_adms = list(
            db["hospital_admission"].find(
                {"is_admitted": True, "is_discharged": {"$ne": True}, "is_cancelled": {"$ne": True}},
                {"ipNumber": 1, "room_details": 1, "ward_status": 1, "ward_status_history": 1, "admissionDateTime": 1, "_id": 0},
            )
        )
        occupied_beds = len(active_adms)
        icu_occupied = 0
        stuck_discharges = []
        now_ist = datetime.now(IST)
        for a in active_adms:
            rd = a.get("room_details") or []
            active_r = next((r for r in rd if isinstance(r, dict) and r.get("is_roomActive") is True), None) or (rd[-1] if rd else {})
            r_name = str(active_r.get("roomNo") or active_r.get("room_category") or "").upper()
            if any(x in r_name for x in ("ICU", "MICU", "SICU", "NICU", "CCU")):
                icu_occupied += 1
            if str(a.get("ward_status") or "").strip().lower() == "sent for billing":
                hist = a.get("ward_status_history") or []
                sb_dt = None
                for h in reversed(hist):
                    if isinstance(h, dict) and str(h.get("status") or "").strip().lower() == "sent for billing":
                        sb_dt = parse_dt_ist(h.get("updated_at"))
                        break
                hrs = round((now_ist - sb_dt).total_seconds() / 3600.0, 1) if sb_dt else 0.0
                if hrs >= float(targets["stuck_discharge_warn_hrs"]):
                    stuck_discharges.append({"ipNumber": a.get("ipNumber"), "hours": hrs})

        occ_pct = round((occupied_beds / max(1, total_beds)) * 100.0, 1)

        # 4. Admissions & Discharges (today / MTD)
        adm_today = db["hospital_admission"].count_documents({"$and": [{"is_cancelled": {"$ne": True}}, date_or_clause("admissionDateTime", wins["today"])]})
        adm_mtd = db["hospital_admission"].count_documents({"$and": [{"is_cancelled": {"$ne": True}}, date_or_clause("admissionDateTime", wins["mtd"])]})
        dis_today = db["hospital_admission"].count_documents({"$and": [{"is_discharged": True, "is_cancelled": {"$ne": True}}, date_or_clause("dischargeDateTime", wins["today"])]})
        daycare_today = db["hospital_admission"].count_documents({"$and": [{"is_day_care": True, "is_cancelled": {"$ne": True}}, date_or_clause("admissionDateTime", wins["today"])]})

        # 5. OPD Footfall
        opd_today = db["hospital_billing"].count_documents({"$and": [{"is_cancelled": {"$ne": True}}, date_or_clause("billed_date", wins["today"])]})
        opd_mtd = db["hospital_billing"].count_documents({"$and": [{"is_cancelled": {"$ne": True}}, date_or_clause("billed_date", wins["mtd"])]})

        # 6. Surgeries (OT)
        ot_today = db["hospital_surgeryschedule"].count_documents({"$and": [{"is_cancelled": {"$ne": True}}, date_or_clause("surgery_date", wins["today"])]})
        ot_mtd = db["hospital_surgeryschedule"].count_documents({"$and": [{"is_cancelled": {"$ne": True}}, date_or_clause("surgery_date", wins["mtd"])]})
        ot_cancelled_today = db["hospital_surgeryschedule"].count_documents({"$and": [{"is_cancelled": True}, date_or_clause("surgery_date", wins["today"])]})

        # 7. Cathlab
        cath_today = db["hospital_cathlabintent"].count_documents(date_or_clause("created_date", wins["today"]))
        cath_mtd = db["hospital_cathlabintent"].count_documents(date_or_clause("created_date", wins["mtd"]))

        # 8. Emergency
        er_today = db["hospital_admission"].count_documents({"$and": [{"is_cancelled": {"$ne": True}, "room_details.roomNo": {"$regex": "ER|CASUALTY|EMERG", "$options": "i"}}, date_or_clause("admissionDateTime", wins["today"])]})

        # 9. Insurance Outstanding
        ins_total = 0.0
        ins_90_plus = 0.0
        for cl in db["hospital_insuranceclaim"].find({}, {"claim_amount": 1, "approved_amount": 1, "received_amount": 1, "claim_date": 1, "created_date": 1, "status": 1, "_id": 0}):
            if str(cl.get("status") or "").lower() in ("settled", "paid", "closed"):
                continue
            bal = max(0.0, to_num(cl.get("claim_amount")) - to_num(cl.get("received_amount")))
            ins_total += bal
            cdt = parse_dt_ist(cl.get("claim_date") or cl.get("created_date"))
            if cdt and (now_ist - cdt).days > 90:
                ins_90_plus += bal

        # 12. Critical Events (Complaints / Licences expiring)
        open_complaints = db["hospital_complaint"].count_documents({"status": {"$nin": ["Closed", "closed", "Resolved"]}})
        exp_cutoff = (now_ist + timedelta(days=90)).strftime("%Y-%m-%d")
        expiring_licences = db["hospital_licence_master"].count_documents({"expiry_date": {"$lte": exp_cutoff}})

        # Monthly run-rate (YTD / months elapsed)
        months_elapsed = max(1.0, wins["ytd_days_elapsed"] / 30.4)
        monthly_run_rate = round(rev_ytd["net"] / months_elapsed, 2)
        est_pat_ytd = round(rev_ytd["net"] * 0.12, 2)  # Proxy until P&L ledger entries are added

        tiles = [
            {
                "id": "revenue",
                "title": "Revenue",
                "module": "revenue",
                "today": rev_today["gross"],
                "mtd": rev_mtd["gross"],
                "ytd": rev_ytd["gross"],
                "ly_mtd": rev_ly_mtd["gross"],
                "target": pro_rata_mtd_target,
                "status": eval_status(rev_mtd["gross"], pro_rata_mtd_target, True, 0.90),
                "subtitle": f"Net MTD: ₹{rev_mtd['net']:,.0f}",
                "is_currency": True,
            },
            {
                "id": "collections",
                "title": "Collections",
                "module": "revenue",
                "today": rev_today["collected"],
                "mtd": rev_mtd["collected"],
                "ytd": rev_ytd["collected"],
                "ly_mtd": rev_ly_mtd["collected"],
                "target": rev_mtd["gross"] * (targets["collection_ratio_target_pct"] / 100.0),
                "status": eval_status(coll_pct_mtd, targets["collection_ratio_target_pct"], True, 0.90),
                "subtitle": f"{coll_pct_mtd}% of MTD Billing",
                "is_currency": True,
            },
            {
                "id": "bed_census",
                "title": "Bed Census",
                "module": "beds",
                "today": occupied_beds,
                "mtd": occ_pct,
                "ytd": icu_occupied,
                "ly_mtd": total_beds,
                "target": targets["min_occupancy_pct"],
                "status": "red" if (occ_pct < targets["min_occupancy_pct"] or icu_occupied >= icu_total) else "green",
                "subtitle": f"{occupied_beds}/{total_beds} Beds ({occ_pct}%) · ICU {icu_occupied}/{icu_total}",
                "is_currency": False,
            },
            {
                "id": "admissions_discharges",
                "title": "Admissions & Discharges",
                "module": "beds",
                "today": adm_today,
                "mtd": adm_mtd,
                "ytd": dis_today,
                "ly_mtd": daycare_today,
                "target": targets["daily_admissions_target"],
                "status": eval_status(adm_today, targets["daily_admissions_target"], True, 0.80),
                "subtitle": f"Discharged: {dis_today} · Day-care: {daycare_today}",
                "is_currency": False,
            },
            {
                "id": "opd_footfall",
                "title": "OPD Footfall",
                "module": "doctors",
                "today": opd_today,
                "mtd": opd_mtd,
                "ytd": opd_mtd,
                "ly_mtd": 0,
                "target": targets["daily_opd_target"],
                "status": eval_status(opd_today, targets["daily_opd_target"], True, 0.80),
                "subtitle": f"MTD Visits: {opd_mtd}",
                "is_currency": False,
            },
            {
                "id": "surgeries",
                "title": "Surgeries (OT)",
                "module": "specialty",
                "today": ot_today,
                "mtd": ot_mtd,
                "ytd": ot_cancelled_today,
                "ly_mtd": 0,
                "target": targets["daily_surgeries_target"],
                "status": "red" if ot_cancelled_today > 2 else eval_status(ot_today, targets["daily_surgeries_target"], True, 0.75),
                "subtitle": f"MTD: {ot_mtd} · Cancelled Today: {ot_cancelled_today}",
                "is_currency": False,
            },
            {
                "id": "cathlab",
                "title": "Cathlab",
                "module": "specialty",
                "today": cath_today,
                "mtd": cath_mtd,
                "ytd": cath_mtd,
                "ly_mtd": 0,
                "target": targets["daily_cathlab_target"],
                "status": "red" if (now_ist.weekday() < 6 and cath_today == 0) else eval_status(cath_today, targets["daily_cathlab_target"], True, 0.75),
                "subtitle": f"MTD Cases: {cath_mtd}",
                "is_currency": False,
            },
            {
                "id": "emergency",
                "title": "Emergency (ER)",
                "module": "beds",
                "today": er_today,
                "mtd": er_today,
                "ytd": 0,
                "ly_mtd": 0,
                "target": 1,
                "status": "green" if er_today >= 0 else "amber",
                "subtitle": f"ER Admitted Today: {er_today}",
                "is_currency": False,
            },
            {
                "id": "insurance_outstanding",
                "title": "Insurance Outstanding",
                "module": "insurance",
                "today": round(ins_total, 2),
                "mtd": round(ins_90_plus, 2),
                "ytd": round(ins_total, 2),
                "ly_mtd": 0,
                "target": 0,
                "status": "red" if ins_90_plus > 0 else "green",
                "subtitle": f"90+ Days: ₹{ins_90_plus:,.0f}",
                "is_currency": True,
            },
            {
                "id": "stuck_discharges",
                "title": "Stuck Discharges (>3h)",
                "module": "beds",
                "today": len(stuck_discharges),
                "mtd": sum(1 for x in stuck_discharges if x["hours"] >= float(targets["stuck_discharge_red_hrs"])),
                "ytd": 0,
                "ly_mtd": 0,
                "target": 0,
                "status": "red" if any(x["hours"] >= float(targets["stuck_discharge_red_hrs"]) for x in stuck_discharges) else ("amber" if stuck_discharges else "green"),
                "subtitle": f">4 hrs Critical: {sum(1 for x in stuck_discharges if x['hours'] >= float(targets['stuck_discharge_red_hrs']))}",
                "is_currency": False,
            },
            {
                "id": "time_to_treatment",
                "title": "Time to Treatment",
                "module": "beds",
                "today": 0,
                "mtd": 0,
                "ytd": 0,
                "ly_mtd": 0,
                "target": targets["time_to_treatment_max_mins"],
                "status": "amber",
                "subtitle": f"Target <= {int(targets['time_to_treatment_max_mins'])} mins (Flow timestamps)",
                "is_currency": False,
            },
            {
                "id": "critical_events",
                "title": "Critical & Compliance",
                "module": "finance_ops",
                "today": open_complaints + expiring_licences,
                "mtd": open_complaints,
                "ytd": expiring_licences,
                "ly_mtd": 0,
                "target": 0,
                "status": "red" if open_complaints > 0 or expiring_licences > 0 else "green",
                "subtitle": f"Open Complaints: {open_complaints} · Licences <=90d: {expiring_licences}",
                "is_currency": False,
            },
        ]

        return Response({
            "success": True,
            "unit": unit,
            "mode": wins["mode"],
            "as_of": wins["as_of"],
            "annual_target_bar": {
                "ytd_revenue": rev_ytd["net"],
                "annual_revenue_target": targets["annual_revenue_target"],
                "ytd_pat": est_pat_ytd,
                "annual_pat_target": targets["annual_pat_target"],
                "monthly_run_rate": monthly_run_rate,
                "monthly_revenue_target": targets["monthly_revenue_target"],
            },
            "tiles": tiles,
            "stuck_discharges_list": stuck_discharges[:20],
        }, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({"success": False, "error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    finally:
        if client:
            client.close()
