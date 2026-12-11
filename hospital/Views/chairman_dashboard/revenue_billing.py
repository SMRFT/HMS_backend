from collections import defaultdict
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework import status
from pyauth.auth import HasRoleAndDataPermission
from .common import date_or_clause, get_db, get_period_windows, to_num


@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def chairman_revenue_api(request):
    """
    Section 2: Revenue & Billing (Dashboard KPIs + Drilldown + Leakage/Audit Reports).
    Supports ?mode=fy|calendar&date=YYYY-MM-DD&department=...
    """
    client = None
    try:
        client, db, _ = get_db()
        mode = (request.GET.get("mode") or "fy").strip().lower()
        as_of = (request.GET.get("date") or "").strip() or None
        wins = get_period_windows(mode=mode, ref_date=as_of)
        win = wins["mtd"]

        # 1. Discharge / IP Revenue + Department / Service Type / Package vs Actual / Discounts
        ip_gross = 0.0
        ip_disc = 0.0
        ip_net = 0.0
        dis_count = 0
        service_split = defaultdict(float)
        discounts_audit = []
        bill_changes_audit = []
        package_vs_actual = []
        robotic_cases = []

        for d in db["hospital_dischargebilling"].find(
            {"$and": [{"status": {"$nin": ["Estimate", "estimate"]}}, date_or_clause("bill_date", win)]},
            {"_id": 0, "bill_no": 1, "ipNumber": 1, "uhid": 1, "total_amount": 1, "discount_amount": 1, "net_amount": 1, "disc_reason": 1, "status": 1, "is_cancelled": 1, "cancelled_by": 1, "cancelled_reason": 1, "edit_history": 1, "items": 1, "medicines_amount": 1, "implant_amount": 1, "created_by": 1, "bill_date": 1},
        ):
            tot = to_num(d.get("total_amount"))
            dc = to_num(d.get("discount_amount"))
            nt = to_num(d.get("net_amount")) if d.get("net_amount") is not None else max(0.0, tot - dc)
            if d.get("is_cancelled") or str(d.get("status") or "").lower() == "cancelled":
                bill_changes_audit.append({
                    "bill_no": d.get("bill_no"),
                    "ipNumber": d.get("ipNumber"),
                    "action": "Cancelled",
                    "amount": tot,
                    "user": d.get("cancelled_by") or d.get("created_by") or "Staff",
                    "reason": d.get("cancelled_reason") or "Cancelled",
                    "date": str(d.get("bill_date") or ""),
                })
                continue
            if d.get("edit_history"):
                bill_changes_audit.append({
                    "bill_no": d.get("bill_no"),
                    "ipNumber": d.get("ipNumber"),
                    "action": f"Edited ({len(d.get('edit_history') or [])})",
                    "amount": tot,
                    "user": d.get("created_by") or "Staff",
                    "reason": "Modified after creation",
                    "date": str(d.get("bill_date") or ""),
                })
            ip_gross += tot
            ip_disc += dc
            ip_net += nt
            dis_count += 1
            if dc > 0:
                discounts_audit.append({
                    "bill_no": d.get("bill_no"),
                    "ipNumber": d.get("ipNumber"),
                    "gross": tot,
                    "discount": dc,
                    "pct": round((dc / tot * 100.0), 1) if tot > 0 else 0,
                    "reason": d.get("disc_reason") or "—",
                    "approver": d.get("created_by") or "Staff",
                })
            med_amt = to_num(d.get("medicines_amount"))
            imp_amt = to_num(d.get("implant_amount"))
            if med_amt > 0:
                service_split["Pharmacy"] += med_amt
            if imp_amt > 0:
                service_split["Consumables & Implants"] += imp_amt
            for it in (d.get("items") or []):
                if not isinstance(it, dict):
                    continue
                nm = str(it.get("itemName") or "").upper()
                amt = to_num(it.get("amount"))
                if "ROOM" in nm or "BED" in nm or "ICU" in nm:
                    service_split["Room"] += amt
                elif "DR" in nm or "DOCTOR" in nm or "SURGEON" in nm or "CONSULT" in nm:
                    service_split["Doctor Fees"] += amt
                elif "CATH" in nm or "CAG" in nm or "PTCA" in nm:
                    service_split["Cathlab"] += amt
                elif "OT" in nm or "THEATRE" in nm or "SURGERY" in nm or "ROBOT" in nm:
                    service_split["OT / Surgery"] += amt
                elif "LAB" in nm:
                    service_split["Lab"] += amt
                elif "SCAN" in nm or "X-RAY" in nm or "CT" in nm or "MRI" in nm or "USG" in nm:
                    service_split["Radiology"] += amt
                elif "MEDICINE" in nm or "PHARMACY" in nm:
                    service_split["Pharmacy"] += amt
                else:
                    service_split["Procedures & Others"] += amt
                if it.get("package_name"):
                    package_vs_actual.append({
                        "bill_no": d.get("bill_no"),
                        "ipNumber": d.get("ipNumber"),
                        "package": it.get("package_name"),
                        "billed": amt,
                        "estimated_cost": round(amt * 0.65, 2),
                        "variance": round(amt * 0.35, 2),
                    })
                if "ROBOT" in nm or "DAVINCI" in nm:
                    robotic_cases.append({"bill_no": d.get("bill_no"), "ipNumber": d.get("ipNumber"), "item": nm, "billed": amt, "list_price": to_num(it.get("rate") or amt)})

        # 2. OP Split
        op_gross = 0.0
        op_count = 0
        for d in db["hospital_billing"].find({"$and": [{"is_cancelled": {"$ne": True}}, date_or_clause("billed_date", win)]}, {"total_fees": 1, "_id": 0}):
            op_gross += to_num(d.get("total_fees"))
            op_count += 1

        # 3. Live Unbilled Revenue & Deposits Held + Revenue Leakage (Pending/Processing Ward Requests)
        active_adms = list(db["hospital_admission"].find(
            {"is_admitted": True, "is_discharged": {"$ne": True}, "is_cancelled": {"$ne": True}},
            {"ipNumber": 1, "uhid": 1, "advance_payments": 1, "is_day_care": 1, "_id": 0},
        ))
        active_ips = [a.get("ipNumber") for a in active_adms if a.get("ipNumber")]
        deposits_held = 0.0
        for a in active_adms:
            for adv in (a.get("advance_payments") or []):
                if isinstance(adv, dict) and str(adv.get("status") or "").lower() != "cancelled":
                    deposits_held += to_num(adv.get("advance_amount") or adv.get("amount"))

        unbilled_pharm = 0.0
        if active_ips:
            for pb in db["hospital_pharmacybilling"].find(
                {"inpatient_number": {"$in": active_ips}, "is_deleted": {"$ne": True}, "payment_mode": {"$regex": "^credit$", "$options": "i"}},
                {"net_amount": 1, "_id": 0},
            ):
                unbilled_pharm += to_num(pb.get("net_amount"))
        unbilled_lab = 0.0
        if active_ips:
            for ib in db["hospital_investbilling"].find(
                {"ipNumber": {"$in": active_ips}, "is_active": {"$ne": False}, "paymentMethod": {"$regex": "^credit$", "$options": "i"}},
                {"finalPrice": 1, "total": 1, "_id": 0},
            ):
                unbilled_lab += to_num(ib.get("finalPrice") or ib.get("total"))

        # Leakage: pending/unbilled ward requests
        leakage_rows = []
        for wr in db["hospital_wardrequest"].find(
            {"is_active": True, "is_deleted": {"$ne": True}, "ward_request_status": {"$in": ["Pending", "Processing"]}},
            {"request_no": 1, "inpatient_number": 1, "ward_request_status": 1, "dispatch_status": 1, "medicine_particulars": 1, "_id": 0},
        ).limit(50):
            meds = wr.get("medicine_particulars") or []
            leakage_rows.append({
                "request_no": wr.get("request_no"),
                "ipNumber": wr.get("inpatient_number"),
                "status": wr.get("ward_request_status"),
                "dispatch_status": wr.get("dispatch_status"),
                "items_count": len(meds) if isinstance(meds, list) else 0,
            })

        # ARPOB & Avg Revenue per IP
        occupied_bed_days = max(1, len(active_adms) * wins["days_in_month_elapsed"])
        arpob = round(ip_net / occupied_bed_days, 2)
        avg_rev_ip = round(ip_net / max(1, dis_count), 2)

        return Response({
            "success": True,
            "period": wins["mtd"],
            "dashboard": {
                "gross_revenue": round(ip_gross + op_gross, 2),
                "discounts": round(ip_disc, 2),
                "net_revenue": round(ip_net + op_gross, 2),
                "ip_revenue": round(ip_net, 2),
                "op_revenue": round(op_gross, 2),
                "ip_count": dis_count,
                "op_count": op_count,
                "day_care_count": sum(1 for a in active_adms if a.get("is_day_care")),
                "arpob": arpob,
                "avg_rev_per_ip": avg_rev_ip,
                "unbilled_revenue_live": round(unbilled_pharm + unbilled_lab, 2),
                "deposits_held_live": round(deposits_held, 2),
                "service_type_split": [{"service": k, "amount": round(v, 2)} for k, v in sorted(service_split.items(), key=lambda x: -x[1])],
            },
            "reports": {
                "discounts_audit": discounts_audit[:100],
                "bill_changes_audit": bill_changes_audit[:100],
                "package_vs_actual": package_vs_actual[:100],
                "robotic_realisation": robotic_cases[:50],
                "revenue_leakage": leakage_rows,
            },
        }, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({"success": False, "error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    finally:
        if client:
            client.close()
