from collections import Counter
from datetime import datetime
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework import status
from pyauth.auth import HasRoleAndDataPermission
from .common import IST, date_or_clause, get_db, get_period_windows, get_targets, parse_dt_ist, to_num

DEFAULT_PROJECTS = [
    {"id": "opd_block", "name": "New Speciality / OPD Block", "budget": 110000000.0, "spent": 0.0, "pct_complete": 0, "next_milestone": "Equipment orders & OPD rooms", "owner": "COO", "top_risk": "Timeline slip"},
    {"id": "new_equip", "name": "New Equipment (CT, MRI, Cathlab, OTs, LINAC)", "budget": 0.0, "spent": 0.0, "pct_complete": 0, "next_milestone": "AERB Licence & Go-Live", "owner": "Biomedical", "top_risk": "AERB approval"},
    {"id": "shanmuga_nest", "name": "Shanmuga Nest (Women & Child Hospital)", "budget": 0.0, "spent": 0.0, "pct_complete": 0, "next_milestone": "Site decision & Fit-out", "owner": "Chairman", "top_risk": "Licences"},
    {"id": "tiruppattur", "name": "Tiruppattur 100-Bed Greenfield", "budget": 0.0, "spent": 0.0, "pct_complete": 0, "next_milestone": "Land & Approvals", "owner": "CEO", "top_risk": "Approvals"},
    {"id": "erode", "name": "Erode (Lease / JV Options)", "budget": 0.0, "spent": 0.0, "pct_complete": 0, "next_milestone": "Due diligence & Empanelments", "owner": "CEO", "top_risk": "Deal closure"},
    {"id": "mixed_use", "name": "Mixed-Use Building Near Hospital", "budget": 0.0, "spent": 0.0, "pct_complete": 0, "next_milestone": "Design & College affiliation", "owner": "Management", "top_risk": "Approvals"},
]


@api_view(["GET", "POST"])
@permission_classes([HasRoleAndDataPermission])
def chairman_growth_board_api(request):
    """
    Section 9, 10, 11 & 12: Marketing Funnel, Catchment, Investor 5-Year History,
    Expansion Projects Tracker, Automated Alerts & Daily Data Quality Exceptions.
    """
    client = None
    try:
        client, db, _ = get_db()
        if request.method == "POST":
            proj = request.data or {}
            if proj.get("id"):
                db["chairman_projects"].update_one({"id": proj["id"]}, {"$set": proj}, upsert=True)

        mode = (request.GET.get("mode") or "fy").strip().lower()
        wins = get_period_windows(mode=mode)
        targets = get_targets(db)
        win = wins["mtd"]
        now_ist = datetime.now(IST)

        # 1. Patient Funnel (OPD -> Admitted -> Surgery) + Catchment by City/District
        opd_mtd = db["hospital_billing"].count_documents({"$and": [{"is_cancelled": {"$ne": True}}, date_or_clause("billed_date", win)]})
        adm_mtd = db["hospital_admission"].count_documents({"$and": [{"is_cancelled": {"$ne": True}}, date_or_clause("admissionDateTime", win)]})
        ot_mtd = db["hospital_surgeryschedule"].count_documents({"$and": [{"is_cancelled": {"$ne": True}}, date_or_clause("surgery_date", win)]})

        city_counter = Counter()
        for p in db["hospital_patient"].find(date_or_clause("created_date", win), {"city": 1, "area": 1, "_id": 0}).limit(3000):
            city = str(p.get("city") or p.get("area") or "Unknown").strip().title()
            city_counter[city] += 1

        # 2. Projects Tracker
        projects = list(db["chairman_projects"].find({}, {"_id": 0}))
        if not projects:
            db["chairman_projects"].insert_many([dict(p) for p in DEFAULT_PROJECTS])
            projects = list(db["chairman_projects"].find({}, {"_id": 0}))

        # 3. Daily Data Quality Exceptions (Page 14: missing timestamps, missing payer type, unbilled items)
        missing_payer = list(db["hospital_admission"].find(
            {"is_cancelled": {"$ne": True}, "is_discharged": {"$ne": True}, "customer_type": {"$in": [None, ""]}},
            {"ipNumber": 1, "uhid": 1, "_id": 0},
        ).limit(50))
        missing_ts = list(db["hospital_admission"].find(
            {"is_cancelled": {"$ne": True}, "is_discharged": True, "dischargeDateTime": {"$in": [None, ""]}},
            {"ipNumber": 1, "uhid": 1, "_id": 0},
        ).limit(50))
        unbilled_wr = db["hospital_wardrequest"].count_documents({"is_active": True, "is_deleted": {"$ne": True}, "ward_request_status": {"$in": ["Pending", "Processing"]}})

        # 4. Automated Alerts Feed (Section 12)
        alerts = []
        big_disc = list(db["hospital_dischargebilling"].find(
            {"$and": [{"discount_amount": {"$gte": targets["big_discount_alert_amt"]}}, date_or_clause("bill_date", wins["today"])]},
            {"bill_no": 1, "ipNumber": 1, "discount_amount": 1, "_id": 0},
        ))
        for bd in big_disc:
            alerts.append({"type": "Big Discount", "severity": "red", "message": f"Bill {bd.get('bill_no')} discount ₹{to_num(bd.get('discount_amount')):,.0f}"})
        if unbilled_wr > 0:
            alerts.append({"type": "Revenue Leakage / Unbilled", "severity": "amber", "message": f"{unbilled_wr} active Pending/Processing pharmacy ward requests"})

        return Response({
            "success": True,
            "dashboard": {
                "funnel": [
                    {"stage": "OPD Visits (MTD)", "count": opd_mtd},
                    {"stage": "IP Admissions (MTD)", "count": adm_mtd},
                    {"stage": "Surgeries (MTD)", "count": ot_mtd},
                ],
                "catchment_top": [{"location": k, "patients": v} for k, v in city_counter.most_common(12)],
                "alerts_count": len(alerts),
                "data_quality_issues_count": len(missing_payer) + len(missing_ts) + unbilled_wr,
            },
            "reports": {
                "projects": projects,
                "alerts": alerts,
                "data_quality_exceptions": {
                    "missing_payer_type": missing_payer,
                    "missing_discharge_timestamp": missing_ts,
                    "unbilled_ward_requests_count": unbilled_wr,
                },
                "five_year_history": [
                    {"fy": "FY 2021-22", "revenue_cr": 38.9, "pat_cr": 6.7},
                    {"fy": "FY 2025-26", "revenue_cr": 47.4, "pat_cr": 4.2},
                    {"fy": "Target FY", "revenue_cr": 80.0, "pat_cr": 12.0},
                ],
            },
        }, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({"success": False, "error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    finally:
        if client:
            client.close()
