from collections import defaultdict
from datetime import datetime, timedelta
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework import status
from pyauth.auth import HasRoleAndDataPermission
from .common import IST, date_or_clause, get_db, get_period_windows, to_num


@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def chairman_doctors_api(request):
    """
    Section 6: Doctor Performance & Referrals (OPD volume, OPD-to-IP %, Admissions, Revenue, Dormant Referrers 60d, Catchment).
    """
    client = None
    try:
        client, db, global_db = get_db()
        mode = (request.GET.get("mode") or "fy").strip().lower()
        doctor_filter = (request.GET.get("doctor_id") or "").strip()
        wins = get_period_windows(mode=mode)
        win = wins["mtd"]

        doc_map = {}
        for d in global_db["backend_diagnostics_profile"].find({}, {"employeeId": 1, "employeeName": 1, "firstName": 1, "lastName": 1, "department": 1, "_id": 0}):
            eid = str(d.get("employeeId") or "").strip()
            if eid:
                doc_map[eid] = {
                    "name": d.get("employeeName") or f"{d.get('firstName', '')} {d.get('lastName', '')}".strip() or eid,
                    "department": d.get("department") or "General",
                }

        perf = defaultdict(lambda: {"opd_visits": 0, "opd_revenue": 0.0, "admissions": 0, "ip_revenue": 0.0, "surgeries": 0})
        for b in db["hospital_billing"].find({"$and": [{"is_cancelled": {"$ne": True}}, date_or_clause("billed_date", win)]}, {"doctor_id": 1, "total_fees": 1, "_id": 0}):
            did = str(b.get("doctor_id") or "").strip() or "UNASSIGNED"
            if doctor_filter and did != doctor_filter:
                continue
            perf[did]["opd_visits"] += 1
            perf[did]["opd_revenue"] += to_num(b.get("total_fees"))

        for a in db["hospital_admission"].find({"$and": [{"is_cancelled": {"$ne": True}}, date_or_clause("admissionDateTime", win)]}, {"admittingDoctor": 1, "_id": 0}):
            did = str(a.get("admittingDoctor") or "").strip() or "UNASSIGNED"
            if doctor_filter and did != doctor_filter:
                continue
            perf[did]["admissions"] += 1

        # Referrals & Dormant (no patients in last 60 days)
        cutoff_60 = datetime.now(IST) - timedelta(days=60)
        ref_recent = set()
        ref_counts = defaultdict(int)
        for p in db["hospital_patient"].find({"referredBy": {"$nin": [None, ""]}}, {"referredBy": 1, "created_date": 1, "_id": 0}).limit(5000):
            rb = str(p.get("referredBy") or "").strip()
            ref_counts[rb] += 1
            cd = p.get("created_date")
            if isinstance(cd, datetime) and cd.replace(tzinfo=None) >= cutoff_60.replace(tzinfo=None):
                ref_recent.add(rb)

        dormant_refs = []
        for r in db["hospital_referencedoctor"].find({}, {"doctor_name": 1, "name": 1, "phone": 1, "area": 1, "_id": 0}).limit(200):
            rname = str(r.get("doctor_name") or r.get("name") or "").strip()
            if rname and rname not in ref_recent:
                dormant_refs.append({"referrer": rname, "area": r.get("area") or "—", "total_historical": ref_counts.get(rname, 0)})

        scorecard = []
        for did, vals in sorted(perf.items(), key=lambda x: -(x[1]["opd_revenue"] + x[1]["admissions"] * 10000)):
            info = doc_map.get(did, {"name": did, "department": "—"})
            conv = round((vals["admissions"] / vals["opd_visits"] * 100.0), 1) if vals["opd_visits"] > 0 else 0.0
            scorecard.append({
                "doctor_id": did,
                "doctor_name": info["name"],
                "department": info["department"],
                "opd_visits": vals["opd_visits"],
                "admissions": vals["admissions"],
                "opd_to_ip_pct": conv,
                "opd_revenue": round(vals["opd_revenue"], 2),
            })

        return Response({
            "success": True,
            "dashboard": {
                "active_consultants": len(scorecard),
                "total_opd_mtd": sum(x["opd_visits"] for x in scorecard),
                "total_admissions_mtd": sum(x["admissions"] for x in scorecard),
                "dormant_referrers_count": len(dormant_refs),
            },
            "reports": {
                "consultant_scorecard": scorecard[:100],
                "dormant_referrers": dormant_refs[:100],
            },
        }, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({"success": False, "error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    finally:
        if client:
            client.close()
