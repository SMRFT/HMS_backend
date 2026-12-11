from collections import defaultdict
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework import status
from pyauth.auth import HasRoleAndDataPermission
from .common import date_or_clause, get_db, get_period_windows, get_targets, to_num


@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def chairman_specialty_api(request):
    """
    Section 4: Specialty Service Lines & Equipment
    (Cardiac Sciences, Robotic Surgery Da Vinci, OT, ICU, Laboratory, Radiology, Equipment ROI).
    """
    client = None
    try:
        client, db, _ = get_db()
        mode = (request.GET.get("mode") or "fy").strip().lower()
        wins = get_period_windows(mode=mode)
        targets = get_targets(db)
        win = wins["mtd"]

        # 1. OT & Robotic Surgery
        ot_docs = list(db["hospital_surgeryschedule"].find(date_or_clause("surgery_date", win), {"_id": 0, "surgery_name": 1, "surgeon": 1, "specialty": 1, "is_cancelled": 1, "cancel_reason": 1, "is_robotic": 1, "surgery_date": 1}))
        ot_done = [x for x in ot_docs if not x.get("is_cancelled")]
        ot_cancelled = [x for x in ot_docs if x.get("is_cancelled")]
        robotic_cases = [x for x in ot_done if x.get("is_robotic") or "ROBOT" in str(x.get("surgery_name") or "").upper() or "DAVINCI" in str(x.get("surgery_name") or "").upper()]

        # 2. Cathlab
        cath_docs = list(db["hospital_cathlabintent"].find(date_or_clause("created_date", win), {"_id": 0, "procedure_name": 1, "patient_name": 1, "ipNumber": 1, "created_date": 1}))

        # 3. Laboratory & Radiology Volumes / Revenue
        lab_count = 0
        lab_rev = 0.0
        rad_count = 0
        rad_rev = 0.0
        modality_split = defaultdict(lambda: {"count": 0, "revenue": 0.0})
        for inv in db["hospital_investbilling"].find(
            {"$and": [{"is_active": {"$ne": False}}, {"is_cancelled": {"$ne": True}}, date_or_clause("investBillDate", win)]},
            {"ward_request_type": 1, "billTypeNo": 1, "finalPrice": 1, "total": 1, "_id": 0},
        ):
            amt = to_num(inv.get("finalPrice") if inv.get("finalPrice") is not None else inv.get("total"))
            wrt = str(inv.get("ward_request_type") or "").upper()
            bno = str(inv.get("billTypeNo") or "").upper()
            if wrt == "RADIOLOGY" or any(x in bno for x in ("XRAY", "CT", "MRI", "USG", "SCAN", "PET")):
                rad_count += 1
                rad_rev += amt
                mod = "CT" if "CT" in bno else ("MRI" if "MRI" in bno else ("USG" if "USG" in bno else ("X-Ray" if "XRAY" in bno else "Other Scan")))
                modality_split[mod]["count"] += 1
                modality_split[mod]["revenue"] += amt
            else:
                lab_count += 1
                lab_rev += amt

        # 4. Equipment ROI master (if configured in chairman_equipment_master)
        equip_rows = list(db["chairman_equipment_master"].find({}, {"_id": 0}))
        if not equip_rows:
            equip_rows = [
                {"name": "Da Vinci Robotic System", "capex": targets["robot_investment"], "monthly_revenue": 0.0, "running_cost": 0.0, "downtime_hrs": 0.0},
                {"name": "Cathlab", "capex": 45000000.0, "monthly_revenue": 0.0, "running_cost": 0.0, "downtime_hrs": 0.0},
                {"name": "CT Scanner", "capex": 25000000.0, "monthly_revenue": round(modality_split["CT"]["revenue"], 2), "running_cost": 0.0, "downtime_hrs": 0.0},
                {"name": "MRI Scanner", "capex": 55000000.0, "monthly_revenue": round(modality_split["MRI"]["revenue"], 2), "running_cost": 0.0, "downtime_hrs": 0.0},
            ]

        return Response({
            "success": True,
            "dashboard": {
                "ot_done_mtd": len(ot_done),
                "ot_cancelled_mtd": len(ot_cancelled),
                "robotic_cases_mtd": len(robotic_cases),
                "robotic_investment": targets["robot_investment"],
                "cathlab_cases_mtd": len(cath_docs),
                "lab_bills_mtd": lab_count,
                "lab_revenue_mtd": round(lab_rev, 2),
                "radiology_bills_mtd": rad_count,
                "radiology_revenue_mtd": round(rad_rev, 2),
                "radiology_modalities": [{"modality": k, "count": v["count"], "revenue": round(v["revenue"], 2)} for k, v in modality_split.items()],
            },
            "reports": {
                "ot_cancellations": ot_cancelled[:50],
                "cathlab_cases": cath_docs[:50],
                "equipment_roi": equip_rows,
            },
        }, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({"success": False, "error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    finally:
        if client:
            client.close()
