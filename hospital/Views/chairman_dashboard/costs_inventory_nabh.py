from datetime import datetime, timedelta
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework import status
from pyauth.auth import HasRoleAndDataPermission
from .common import IST, date_or_clause, get_db, get_period_windows, parse_dt_ist, to_num


@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def chairman_finance_ops_api(request):
    """
    Section 7 & 8: Costs/P&L, Pharmacy/Inventory, Biomedical, HR Manpower, and NABH Quality + Licences (90/30/7d).
    """
    client = None
    try:
        client, db, _ = get_db()
        mode = (request.GET.get("mode") or "fy").strip().lower()
        wins = get_period_windows(mode=mode)
        now_ist = datetime.now(IST)

        # 1. Pharmacy Stock Value, Expiring in 90d, Stock-outs
        stock_val = 0.0
        expiring_90 = []
        stock_outs = 0
        cutoff_90_str = (now_ist + timedelta(days=90)).strftime("%Y-%m-%d")
        for s in db["hospital_pharmacystock"].find({}, {"item_id": 1, "batch_number": 1, "expiry_date": 1, "outlet_code": 1, "total_stock": 1, "sold_quantity": 1, "transferred_out_quantity": 1, "grn_return_quantity": 1, "blocked_quantity": 1, "sales_return_quantity": 1, "mrp": 1, "_id": 0}):
            avail = to_num(s.get("total_stock")) - (to_num(s.get("sold_quantity")) + to_num(s.get("transferred_out_quantity")) + to_num(s.get("grn_return_quantity")) + to_num(s.get("blocked_quantity"))) + to_num(s.get("sales_return_quantity"))
            if avail <= 0:
                stock_outs += 1
                continue
            stock_val += avail * to_num(s.get("mrp"))
            exp_dt = str(s.get("expiry_date") or "")[:10]
            if exp_dt and exp_dt <= cutoff_90_str:
                expiring_90.append({"item_id": s.get("item_id"), "batch": s.get("batch_number"), "outlet": s.get("outlet_code"), "expiry": exp_dt, "qty": avail})

        # 2. Licences & Renewals (from existing hospital_licence_master)
        licences_alerts = []
        for lic in db["hospital_licence_master"].find({}, {"_id": 0}):
            exp_s = str(lic.get("expiry_date") or "")[:10]
            edt = parse_dt_ist(exp_s)
            days_left = (edt.date() - now_ist.date()).days if edt else None
            if days_left is not None and days_left <= 90:
                licences_alerts.append({
                    "licence": lic.get("licence_name") or lic.get("name") or "Licence",
                    "expiry_date": exp_s,
                    "days_left": days_left,
                    "severity": "red" if days_left <= 7 else ("amber" if days_left <= 30 else "green"),
                })

        # 3. Complaints & Feedback
        complaints = list(db["hospital_complaint"].find({}, {"_id": 0, "complaint_id": 1, "department": 1, "status": 1, "is_serious": 1, "created_date": 1}).sort("created_date", -1).limit(50))
        open_complaints = [c for c in complaints if str(c.get("status") or "").lower() not in ("closed", "resolved")]

        # 4. Monthly P&L / Payables / HR manual/ledger summary (if populated in chairman_monthly_pl)
        pl_doc = db["chairman_monthly_pl"].find_one({}, {"_id": 0}, sort=[("month", -1)]) or {
            "month": wins["as_of"][:7],
            "material_cost": 0.0,
            "manpower_cost": 0.0,
            "doctor_fees": 0.0,
            "utilities_maintenance": 0.0,
            "ebitda": 0.0,
            "pat": 0.0,
        }

        return Response({
            "success": True,
            "dashboard": {
                "pharmacy_stock_value": round(stock_val, 2),
                "pharmacy_expiring_90d_count": len(expiring_90),
                "pharmacy_stockouts_count": stock_outs,
                "licences_expiring_90d": len(licences_alerts),
                "open_complaints_count": len(open_complaints),
                "monthly_pl": pl_doc,
            },
            "reports": {
                "expiring_90d_items": sorted(expiring_90, key=lambda x: x["expiry"])[:100],
                "licences_alerts": sorted(licences_alerts, key=lambda x: x["days_left"]),
                "open_complaints": open_complaints,
            },
        }, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({"success": False, "error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    finally:
        if client:
            client.close()
