import logging
from django.http import JsonResponse
from pymongo import MongoClient

logger = logging.getLogger(__name__)
import os
import re
import json
import pytz
from datetime import datetime, date, timedelta
import traceback
from django.utils.dateparse import parse_datetime
from decimal import Decimal, InvalidOperation

from bson import ObjectId
from rest_framework.response import Response
from rest_framework.decorators import api_view, permission_classes
from rest_framework import status
from django.views.decorators.csrf import csrf_exempt
from django.conf import settings
from django.db import DatabaseError
from django.utils import timezone
from django.db.models import Max, Q

# Auth/permissions
import os
from pymongo import MongoClient
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from pyauth.auth import HasRoleAndDataPermission, HasRolePermission
from ..models import Patient, SalesReturn, PharmacyItem
from .dbcollection import get_employee_name_by_id


@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def get_salesreturn_details(request):
    try:
        data = request.data
        hospital_code = data.get("auth-hospital-code")
        branch_code   = data.get("auth-branch-code")
        outlet_code   = data.get("auth-outlet-code")

        if isinstance(hospital_code, (list, tuple)):
            hospital_code = hospital_code[0] if hospital_code else None
        if isinstance(branch_code, (list, tuple)):
            branch_code = branch_code[0] if branch_code else None

        from_date = request.GET.get("from_date")
        to_date   = request.GET.get("to_date")

        qs = SalesReturn.objects.all()
        if hospital_code:
            qs = qs.filter(hospital_code=hospital_code)
        if branch_code:
            qs = qs.filter(branch_code=branch_code)
        if outlet_code:
            if isinstance(outlet_code, (list, tuple)):
                cleaned_outlets = [str(o).strip() for o in outlet_code if o]
                if len(cleaned_outlets) == 1:
                    qs = qs.filter(outlet_code=cleaned_outlets[0])
                elif cleaned_outlets:
                    qs = qs.filter(outlet_code__in=cleaned_outlets)
            else:
                qs = qs.filter(outlet_code=str(outlet_code).strip())

        # ✅ FIX 1: Proper datetime filtering (NO __date)
        if from_date and to_date:
            try:
                from_date = datetime.strptime(from_date, "%Y-%m-%d")
                to_date   = datetime.strptime(to_date, "%Y-%m-%d") + timedelta(days=1)

                qs = qs.filter(
                    return_bill_date__gte=from_date,
                    return_bill_date__lt=to_date,
                )
            except Exception as e:
                return Response({
                    "status": "error",
                    "message": f"Invalid date format: {str(e)}"
                }, status=400)

        records = list(qs.order_by("-return_bill_date"))

        # ✅ DEBUG (remove in production if needed)
        print("SalesReturn records found:", len(records))

        if not records:
            return Response({
                "status": "success",
                "data": [],
                "message": "No records found"
            })

        # ✅ Collect IDs
        uhids = {r.uhid for r in records if r.uhid}
        bill_nos = {r.bill_no for r in records if r.bill_no}
        created_by_ids = {r.created_by for r in records if r.created_by} | {r.pharmacist_id for r in records if r.pharmacist_id}

        bill_payment_map = {}
        if bill_nos:
            try:
                from .dbcollection import pharmacy_billing_collection
                for b_doc in pharmacy_billing_collection.find(
                    {"bill_no": {"$in": list(bill_nos)}},
                    {"bill_no": 1, "payment_mode": 1, "_id": 0}
                ):
                    if b_doc.get("bill_no") and b_doc.get("payment_mode"):
                        bill_payment_map[b_doc["bill_no"]] = b_doc["payment_mode"]
            except Exception:
                pass

        # ✅ Patient Lookup
        patient_map = {}
        patients = Patient.objects.filter(uhid__in=uhids)

        for p in patients:
            sal = (p.salutation or "").strip()
            fn  = (p.firstName or "").strip()
            ln  = (p.lastName or "").strip()
            if fn and ln:
                if (
                    fn.lower() == ln.lower()
                    or fn.lower().endswith(ln.lower())
                    or fn.lower().replace(" ", "") == ln.lower().replace(" ", "")
                ):
                    ln = ""
                elif ln.lower().startswith(fn.lower()):
                    fn = ""
            full_name = f"{sal} {fn} {ln}".strip()
            words = full_name.split()
            if len(words) >= 2 and len(words) % 2 == 0:
                half = len(words) // 2
                if [w.lower() for w in words[:half]] == [w.lower() for w in words[half:]]:
                    words = words[:half]
            clean_words = []
            for idx, w in enumerate(words):
                if idx > 0 and len(w) > 1 and w.lower() == words[idx - 1].lower():
                    continue
                clean_words.append(w)
            patient_map[p.uhid] = " ".join(clean_words).strip()

        # ✅ User Lookup using get_employee_name_by_id from dbcollection.py
        user_map = {}
        for emp_id in created_by_ids:
            if not emp_id:
                continue
            emp_str = str(emp_id).strip()
            # If it's an employee ID, resolve to employeeName via profile_collection
            name = get_employee_name_by_id(emp_str)
            # If name is found in profile, use it; otherwise keep as-is ("appadiyae")
            if name and name != "Unknown":
                user_map[str(emp_id)] = name
                user_map[emp_str] = name
            else:
                user_map[str(emp_id)] = emp_str
                user_map[emp_str] = emp_str

        # ✅ Collect all item_ids across records for batch item_name lookup
        all_item_ids = set()
        for r in records:
            mp = r.medicine_particulars
            if isinstance(mp, str):
                try:
                    mp = json.loads(mp)
                except Exception:
                    mp = []
            if isinstance(mp, list):
                for it in mp:
                    if isinstance(it, dict) and it.get("item_id"):
                        try:
                            all_item_ids.add(int(it["item_id"]))
                        except (ValueError, TypeError):
                            pass

        item_name_map = {}
        if all_item_ids:
            try:
                for pi in PharmacyItem.objects.filter(item_id__in=all_item_ids):
                    item_name_map[pi.item_id] = pi.item_name
            except Exception:
                pass

        # ✅ Final Response Build
        data = []
        for r in records:
            raw_user = r.created_by or r.pharmacist_id or ""
            raw_user_str = str(raw_user).strip() if raw_user else ""
            user_display = user_map.get(raw_user_str, raw_user_str) if raw_user_str else ""

            # Parse and enrich medicine particulars
            mp = r.medicine_particulars
            if isinstance(mp, str):
                try:
                    mp = json.loads(mp)
                except Exception:
                    mp = []
            parsed_items = []
            if isinstance(mp, list):
                for it in mp:
                    if isinstance(it, dict):
                        iid = it.get("item_id")
                        try:
                            iid_int = int(iid)
                        except (ValueError, TypeError):
                            iid_int = iid
                        it_name = it.get("item_name") or item_name_map.get(iid_int) or f"Item #{iid}"
                        ret_qty = float(it.get("return_qty", 0) or 0)
                        ret_amt = float(it.get("return_amount", 0) or 0)
                        ret_cost = it.get("return_cost")
                        if ret_cost is None:
                            ret_cost = round((ret_amt / ret_qty), 2) if ret_qty > 0 else 0.0
                        else:
                            try:
                                ret_cost = round(float(ret_cost), 2)
                            except Exception:
                                ret_cost = 0.0
                        billed_qty = it.get("billed_qty")
                        if billed_qty is None:
                            billed_qty = ret_qty

                        parsed_items.append({
                            "item_id": iid,
                            "item_name": it_name,
                            "batch_number": it.get("batch_number", "—"),
                            "billed_qty": billed_qty,
                            "return_qty": ret_qty,
                            "re_qty": ret_qty,
                            "return_cost": ret_cost,
                            "re_cost": ret_cost,
                            "expiry_date": it.get("expiry_date", "—"),
                            "return_amount": round(ret_amt, 2),
                            "amount": round(ret_amt, 2),
                        })

            # Format Date & Time in IST: "18/11/2026 08:30:00 AM"
            formatted_dt = "—"
            if r.return_bill_date:
                try:
                    ist = pytz.timezone("Asia/Kolkata")
                    dt_val = r.return_bill_date
                    if timezone.is_aware(dt_val):
                        dt_ist = dt_val.astimezone(ist)
                    else:
                        dt_ist = ist.localize(dt_val)
                    formatted_dt = dt_ist.strftime("%d/%m/%Y %I:%M:%S %p")
                except Exception:
                    formatted_dt = str(r.return_bill_date)[:19]

            pay_mode = bill_payment_map.get(r.bill_no) or r.PaymentType or ""
            pay_mode_lower = str(pay_mode).strip().lower()
            if pay_mode_lower == "credit":
                display_mode = "Credit"
            elif pay_mode_lower == "cash":
                display_mode = "Cash Return"
            else:
                display_mode = pay_mode or "Cash Return"

            data.append({
                "return_bill_no":   r.return_bill_no,
                "return_bill_date": r.return_bill_date,
                "formatted_datetime": formatted_dt,
                "bill_no":          r.bill_no,
                "uhid":             r.uhid,
                "return_amount":    r.return_amount,
                "status":           r.status,
                "bill_type":        r.bill_type,
                "payment_mode":     pay_mode,
                "mode":             display_mode,
                "patient_name":     patient_map.get(r.uhid, ""),
                "pharmacist_name":  user_display,
                "created_by":       user_display,
                "user":             user_display,
                "items":            parsed_items,
                "medicine_particulars": parsed_items,
            })


        return Response({
            "status": "success",
            "count": len(data),
            "data": data
        })

    except Exception as e:
        print("SalesReturn API Error:", str(e))
        return Response({
            "status": "error",
            "message": str(e)
        }, status=500)


from rest_framework.decorators import api_view
from rest_framework.response import Response
from rest_framework import status
from ..models import Patient

def _get_patient_dict(patient):
    # ── Admission (safe for Djongo) ──────────────────────────────────────
    try:
        from ..models import Admission
        admissions = Admission.objects.filter(
            uhid=patient.uhid
        ).order_by('-admissionDateTime')

        active_admission = None
        for adm in admissions:
            if adm.is_admitted:
                active_admission = adm
                break
    except Exception:
        active_admission = None

    ip_number = active_admission.ipNumber if active_admission else (getattr(patient, "ip_number", "") or "")

    # ── Age calculation ──────────────────────────────────────────────────
    age_data = {"years": 0, "months": 0, "days": 0}
    dob_raw = patient.dob
    dob = None

    if dob_raw:
        if isinstance(dob_raw, datetime):
            dob = dob_raw.date()
        elif isinstance(dob_raw, date):
            dob = dob_raw
        elif isinstance(dob_raw, str) and dob_raw.strip():
            clean_dob = dob_raw.strip().split("T")[0]
            for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
                try:
                    dob = datetime.strptime(clean_dob, fmt).date()
                    break
                except ValueError:
                    pass

    if dob:
        today_date = date.today()
        years  = today_date.year  - dob.year
        months = today_date.month - dob.month
        days   = today_date.day   - dob.day

        if days < 0:
            months -= 1
            days += 30
        if months < 0:
            years  -= 1
            months += 12

        age_data = {"years": max(0, years), "months": max(0, months), "days": max(0, days)}
    elif getattr(patient, "age", None):
        try:
            age_val = int(patient.age)
            age_data = {"years": age_val, "months": 0, "days": 0}
        except (ValueError, TypeError):
            pass

    sal = (patient.salutation or "").strip()
    fn  = (patient.firstName or "").strip()
    ln  = (patient.lastName or "").strip()
    if fn and ln:
        if (
            fn.lower() == ln.lower()
            or fn.lower().endswith(ln.lower())
            or fn.lower().replace(" ", "") == ln.lower().replace(" ", "")
        ):
            ln = ""
        elif ln.lower().startswith(fn.lower()):
            fn = ""
    full_name = f"{sal} {fn} {ln}".strip()
    words = full_name.split()
    if len(words) >= 2 and len(words) % 2 == 0:
        half = len(words) // 2
        if [w.lower() for w in words[:half]] == [w.lower() for w in words[half:]]:
            words = words[:half]
    clean_words = []
    for idx, w in enumerate(words):
        if idx > 0 and len(w) > 1 and w.lower() == words[idx - 1].lower():
            continue
        clean_words.append(w)
    name = " ".join(clean_words).strip()

    mobile = getattr(patient, "mobilePhone", "") or getattr(patient, "mobile", "") or ""

    return {
        "uhid":       patient.uhid,
        "ip_number":  ip_number,
        "name":       name,
        "gender":     patient.gender or "",
        "age":        age_data,
        "mobile":     mobile,
    }


@api_view(["GET"])
def salesreturn_get_patientdetails(request):
    try:
        uhid = request.GET.get("uhid", "").strip()

        if not uhid:
            return Response({
                "status": "error",
                "message": "UHID is required"
            }, status=status.HTTP_400_BAD_REQUEST)

        # ── Smart UHID Matching (Identical to Pharmacy Billing patient_details) ──
        clean_uhid = str(uhid).strip()
        uhid_cond = (
            Q(uhid__iexact=clean_uhid) |
            Q(uhid__iendswith=clean_uhid) |
            Q(uhid__iendswith=f'/{clean_uhid}')
        )

        if '/' in clean_uhid:
            parts = clean_uhid.split('/', 1)
            prefix, num_part = parts[0].strip(), parts[1].strip()
            if num_part.isdigit():
                padded_num = num_part.zfill(6)
                if prefix:
                    uhid_cond |= Q(uhid__iexact=f'{prefix}/{padded_num}')
                else:
                    uhid_cond |= Q(uhid__iendswith=f'/{padded_num}')
            else:
                if prefix:
                    uhid_cond |= Q(uhid__icontains=clean_uhid)
        elif clean_uhid.isdigit():
            padded_num = clean_uhid.zfill(6)
            uhid_cond |= Q(uhid__iendswith=f'/{padded_num}')
            uhid_cond |= Q(uhid__iendswith=padded_num)
        else:
            uhid_cond |= Q(uhid__icontains=clean_uhid)

        matching_patients = list(Patient.objects.filter(uhid_cond).order_by('-id')[:25])
        if not matching_patients:
            matching_patients = list(Patient.objects.filter(
                Q(uhid__icontains=clean_uhid)
            ).order_by('-id')[:25])

        # If clean_uhid didn't match UHID directly, check if it's an IP number in Admission
        if not matching_patients:
            try:
                from ..models import Admission
                adms = list(Admission.objects.filter(
                    Q(ipNumber__iexact=clean_uhid) |
                    Q(ipNumber__icontains=clean_uhid) |
                    Q(ipNumber__iendswith=clean_uhid)
                ).order_by('-admissionDateTime')[:25])
                if adms:
                    adm_uhids = list(dict.fromkeys([a.uhid for a in adms if a.uhid]))
                    if adm_uhids:
                        matching_patients = list(Patient.objects.filter(uhid__in=adm_uhids).order_by('-id')[:25])
            except Exception:
                pass

        # If still not found, check MongoDB hospital_pharmacybilling and hospital_patient
        if not matching_patients:
            try:
                client, db = _get_db()
                m_uhids = []
                # Check pharmacy bills for matching inpatient_number or uhid
                bill_matches = list(db["hospital_pharmacybilling"].find({
                    "$or": [
                        {"inpatient_number": {"$regex": re.escape(clean_uhid), "$options": "i"}},
                        {"uhid": {"$regex": re.escape(clean_uhid), "$options": "i"}},
                        {"patientname": {"$regex": re.escape(clean_uhid), "$options": "i"}}
                    ]
                }, {"uhid": 1}).sort("created_date", -1).limit(25))
                for bm in bill_matches:
                    u = bm.get("uhid")
                    if u and u not in m_uhids:
                        m_uhids.append(u)

                # Check hospital_patient
                pat_matches = list(db["hospital_patient"].find({
                    "$or": [
                        {"uhid": {"$regex": re.escape(clean_uhid), "$options": "i"}},
                        {"patientname": {"$regex": re.escape(clean_uhid), "$options": "i"}},
                        {"firstName": {"$regex": re.escape(clean_uhid), "$options": "i"}},
                    ]
                }, {"uhid": 1}).limit(25))
                for pm in pat_matches:
                    u = pm.get("uhid")
                    if u and u not in m_uhids:
                        m_uhids.append(u)

                if m_uhids:
                    matching_patients = list(Patient.objects.filter(uhid__in=m_uhids).order_by('-id')[:25])
                client.close()
            except Exception:
                pass

        if not matching_patients:
            return Response({
                "status": "error",
                "message": "Patient not found"
            }, status=status.HTTP_404_NOT_FOUND)

        # Prioritize patient with pharmacy bills in the last 90 days
        client, db = _get_db()
        bill_col = db["hospital_pharmacybilling"]
        cutoff_date = datetime.utcnow() - timedelta(days=30)
        patient_bills_map = {}
        uhid_list = [p.uhid for p in matching_patients if p.uhid]
        if uhid_list:
            found_bills = bill_col.find(
                {
                    "uhid": {"$in": uhid_list},
                    "billing_status": {"$in": ["Paid", "paid", "Billed", "billed", "Completed", "completed"]},
                    "bill_date": {"$gte": cutoff_date}
                },
                {"uhid": 1}
            )
            for fb in found_bills:
                u = fb.get("uhid")
                patient_bills_map[u] = patient_bills_map.get(u, 0) + 1
        client.close()

        matching_patients.sort(key=lambda p: (patient_bills_map.get(p.uhid, 0), str(p.id or 0)), reverse=True)

        formatted_patients = [_get_patient_dict(p) for p in matching_patients]

        return Response({
            "status": "success",
            "data": formatted_patients[0],
            "patients": formatted_patients,
        }, status=status.HTTP_200_OK)
 
    except Exception as e:
        return Response({
            "status": "error",
            "message": str(e) or "Unknown error",
            "error_type": type(e).__name__,
            "trace": traceback.format_exc()
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
 

class _DummyClient:
    def close(self):
        pass

def _get_db():
    from .dbcollection import hms_db
    return _DummyClient(), hms_db
 
 
def _convert_decimal(val):
    return float(val.to_decimal()) if isinstance(val, Decimal128) else val






def _allowed_billing_statuses_for_outlet(outlet_code):
    """Return allowed billing_status values for sales return based on outlet_code."""
    if isinstance(outlet_code, (list, tuple)):
        statuses = []
        for o in outlet_code:
            if o:
                statuses.extend(_allowed_billing_statuses_for_outlet(o))
        return list(dict.fromkeys(statuses)) or ["Paid", "paid", "Billed", "billed", "Completed", "completed"]

    oc = str(outlet_code or "").strip().upper()
    if oc == "OLET001":
        return ["Billed", "billed"]
    if oc == "OLET002":
        return ["Paid", "paid", "Billed", "billed"]
    return ["Paid", "paid", "Billed", "billed", "Completed", "completed"]


@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def salesreturn_get_uhid_bills(request):
    try:
        data = request.data
        hospital_code = data.get("auth-hospital-code")
        branch_code   = data.get("auth-branch-code")
        outlet_code   = data.get("auth-outlet-code")

        if isinstance(hospital_code, (list, tuple)):
            hospital_code = hospital_code[0] if hospital_code else None
        if isinstance(branch_code, (list, tuple)):
            branch_code = branch_code[0] if branch_code else None

        uhid_input = (request.GET.get("uhid") or request.GET.get("bill_no") or "").strip()
 
        if not uhid_input:
            return Response({
                "status": "error",
                "message": "UHID is required"
            }, status=status.HTTP_400_BAD_REQUEST)
 
        client, db = _get_db()
        bill_col = db["hospital_pharmacybilling"]
 
        cutoff_date = datetime.utcnow() - timedelta(days=30)

        # Build patterns matching Pharmacy billing UHID search logic
        clean_uhid = str(uhid_input).strip()
        patterns = [clean_uhid]

        if '/' in clean_uhid:
            parts = clean_uhid.split('/', 1)
            prefix, num_part = parts[0].strip(), parts[1].strip()
            if num_part.isdigit():
                padded = num_part.zfill(6)
                if prefix:
                    patterns.append(f"{prefix}/{padded}")
                else:
                    patterns.append(f"/{padded}")
                    patterns.append(padded)
        elif clean_uhid.isdigit():
            padded = clean_uhid.zfill(6)
            patterns.append(padded)
            patterns.append(f"/{padded}")

        # Also find canonical UHIDs from Patient model
        try:
            uhid_cond = (
                Q(uhid__iexact=clean_uhid) |
                Q(uhid__iendswith=clean_uhid) |
                Q(uhid__iendswith=f'/{clean_uhid}')
            )
            if '/' in clean_uhid:
                parts = clean_uhid.split('/', 1)
                prefix, num_part = parts[0].strip(), parts[1].strip()
                if num_part.isdigit():
                    padded_num = num_part.zfill(6)
                    if prefix:
                        uhid_cond |= Q(uhid__iexact=f'{prefix}/{padded_num}')
                    else:
                        uhid_cond |= Q(uhid__iendswith=f'/{padded_num}')
            elif clean_uhid.isdigit():
                padded_num = clean_uhid.zfill(6)
                uhid_cond |= Q(uhid__iendswith=f'/{padded_num}')

            canonical_uhids = list(Patient.objects.filter(uhid_cond).values_list("uhid", flat=True)[:10])
            for cu in canonical_uhids:
                if cu:
                    patterns.append(cu)
        except Exception:
            pass

        import re
        or_clauses = []
        for pat in set(patterns):
            if not pat:
                continue
            esc = re.escape(pat)
            if pat.startswith("/"):
                or_clauses.append({"uhid": {"$regex": f"{esc}$", "$options": "i"}})
            elif "/" in pat:
                or_clauses.append({"uhid": {"$regex": f"^{esc}$", "$options": "i"}})
                or_clauses.append({"uhid": {"$regex": esc, "$options": "i"}})
            else:
                or_clauses.append({"uhid": {"$regex": f"/{esc}$", "$options": "i"}})
                or_clauses.append({"uhid": {"$regex": f"{esc}$", "$options": "i"}})
                or_clauses.append({"uhid": {"$regex": esc, "$options": "i"}})

            or_clauses.append({"inpatient_number": {"$regex": esc, "$options": "i"}})
            or_clauses.append({"bill_no": {"$regex": esc, "$options": "i"}})

        allowed_statuses = _allowed_billing_statuses_for_outlet(outlet_code)
        query = {
            "$or": or_clauses,
            "billing_status":  {"$in": allowed_statuses},
            "bill_date":       {"$gte": cutoff_date},
        }
        if hospital_code:
            query["hospital_code"] = hospital_code
        if branch_code:
            query["branch_code"] = branch_code
        if outlet_code:
            if isinstance(outlet_code, (list, tuple)):
                cleaned_outlets = [str(o).strip() for o in outlet_code if o]
                if len(cleaned_outlets) == 1:
                    query["outlet_code"] = cleaned_outlets[0]
                elif cleaned_outlets:
                    query["outlet_code"] = {"$in": cleaned_outlets}
            else:
                query["outlet_code"] = str(outlet_code).strip()
 
        bills_cursor = bill_col.find(
            query,
            {
                "_id": 0,
                "bill_no": 1,
                "bill_date": 1,
                "uhid": 1,
                "net_amount": 1,
                "total_amount": 1,
                "billing_mode": 1,
                "payment_mode": 1,
                "payment_details": 1,
                "inpatient_number": 1,
                "outlet_code": 1,
            }
        ).sort("bill_date", -1)  # newest first
 
        bills = []
        for b in bills_cursor:
            # Normalise bill_date to ISO string for JSON serialisation
            bd = b.get("bill_date")
            if isinstance(bd, datetime):
                bd = bd.isoformat()
 
            pm_raw = b.get("payment_mode") or (b.get("payment_details", {}).get("method") if isinstance(b.get("payment_details"), dict) else "") or ""
            bills.append({
                "bill_no":           b.get("bill_no"),
                "bill_date":         bd,
                "uhid":              b.get("uhid"),
                "net_amount":        _convert_decimal(b.get("net_amount", 0)),
                "total_amount":      _convert_decimal(b.get("total_amount", 0)),
                "billing_mode":      b.get("billing_mode", ""),
                "payment_mode":      pm_raw,
                "inpatient_number":  b.get("inpatient_number", ""),
                "outlet_code":       b.get("outlet_code", ""),
            })
 
        client.close()
 
        if len(bills) == 0:
            return Response({
                "status":  "success",
                "message": "No bills found within the last 30 days in this outlet.",
                "data":    [],
            }, status=status.HTTP_200_OK)

        return Response({
            "status":  "success",
            "message": f"{len(bills)} bill(s) found within the last 30 days.",
            "data":    bills,
        }, status=status.HTTP_200_OK)
 
    except Exception as e:
        return Response({
            "status":     "error",
            "message":    f"Internal server error: {str(e)}",
            "error_type": type(e).__name__,
            "trace":      traceback.format_exc(),
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
 



from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework import status
from pymongo import MongoClient
from bson.decimal128 import Decimal128
from datetime import datetime, timedelta
import os

from .dbcollection import (
    hms_db as db,
    pharmacy_billing_collection as bill_collection,
    pharmacy_stock_collection as stock_collection,
    pharmacy_item_collection as item_collection,
)


@api_view(["POST"])
@permission_classes([HasRoleAndDataPermission])
def get_salesreturn_billdetails(request):
    try:
        data = request.data

        # =========================
        # ✅ INPUT VALIDATION
        # =========================
        bill_no = data.get("bill_no")

        if not bill_no:
            return Response({
                "status": "error",
                "message": "Bill number is required to fetch details."
            }, status=status.HTTP_400_BAD_REQUEST)

        # =========================
        # ✅ AUTH CODES
        # =========================
    
        hospital_code = data.get("auth-hospital-code")
        branch_code   = data.get("auth-branch-code")
        outlet_code   = data.get("auth-outlet-code")

        # =========================
        # ✅ FETCH BILL
        # =========================
        allowed_statuses = _allowed_billing_statuses_for_outlet(outlet_code)
        bill_query = {
            "bill_no": str(bill_no).strip(),
            "billing_status": {"$in": allowed_statuses}
        }
        if hospital_code:
            bill_query["hospital_code"] = hospital_code
        if branch_code:
            bill_query["branch_code"] = branch_code

        if outlet_code:
            if isinstance(outlet_code, (list, tuple)):
                cleaned_outlets = [str(o).strip() for o in outlet_code if o]
                outlet_filter = cleaned_outlets[0] if len(cleaned_outlets) == 1 else ({"$in": cleaned_outlets} if cleaned_outlets else None)
            else:
                outlet_filter = str(outlet_code).strip()
            bill = bill_collection.find_one({**bill_query, "outlet_code": outlet_filter}) if outlet_filter else bill_collection.find_one(bill_query)
            if not bill:
                other_outlet_bill = bill_collection.find_one(bill_query, {"_id": 1, "outlet_code": 1})
                if other_outlet_bill:
                    return Response({
                        "status": "error",
                        "message": f"Bill {bill_no} is not available in this outlet."
                    }, status=status.HTTP_404_NOT_FOUND)
        else:
            bill = bill_collection.find_one(bill_query)

        # ❌ BILL NOT FOUND
        if not bill:
            return Response({
                "status": "error",
                "message": f"No active bill found for Bill No: {bill_no}."
            }, status=status.HTTP_404_NOT_FOUND)

        # =========================
        # ✅ BILL DATE VALIDATION (30 DAYS)
        # Must be within 30 days from TODAY going backwards
        # =========================
        bill_date = bill.get("bill_date")

        if not bill_date:
            return Response({
                "status": "error",
                "message": "Bill date is missing. Unable to process sales return."
            }, status=status.HTTP_400_BAD_REQUEST)

        # Convert string → datetime if needed
        if isinstance(bill_date, str):
            bill_date = datetime.fromisoformat(bill_date)

        # Normalize to date-only (strip time) for fair day comparison
        current_date  = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        bill_date_day = bill_date.replace(hour=0, minute=0, second=0, microsecond=0)
        allowed_from  = current_date - timedelta(days=30)

        if bill_date_day < allowed_from:
            return Response({
                "status": "error",
                "message": (
                    f"Sales return is not allowed. Bill dated "
                    f"{bill_date_day.strftime('%d-%m-%Y')} is older than 30 days. "
                    f"Returns are accepted only within 30 days from the bill date."
                )
            }, status=status.HTTP_400_BAD_REQUEST)

        # =========================
        # ✅ CHECK SALES RETURN STATUS
        # For each item, sum all return_qty entries in edit_history where
        # action == "sales_return", then compare against the billed old_qty.
        #
        # Rules:
        #   • total_returned_qty >= billed_qty  → item is FULLY returned  (exclude)
        #   • 0 < total_returned_qty < billed_qty → item is PARTIALLY returned
        #                                           (include with remaining_qty)
        #   • total_returned_qty == 0            → item never returned (include as-is)
        # =========================
        medicine_particulars = bill.get("medicine_particulars", [])

        def convert_decimal(val):
            return float(val.to_decimal()) if isinstance(val, Decimal128) else val

        # Build a per-item return summary
        # key → (item_id, batch_number)  value → dict with billed_qty & total_returned_qty
        item_return_map = {}

        for item in medicine_particulars:
            key = (str(item.get("item_id")), str(item.get("batch_number", "")))
            raw_qty = item.get("quantity") if item.get("quantity") is not None else item.get("qty", 0)
            try:
                billed_qty = float(raw_qty or 0)
            except (ValueError, TypeError):
                billed_qty = 0.0

            # Sum all return_qty values across every sales_return history entry
            total_returned = sum(
                float(h.get("return_qty") or h.get("return_quantity") or 0)
                for h in item.get("edit_history", [])
                if h.get("action") in ("sales_return", "ward_return")
            )

            item_return_map[key] = {
                "billed_qty":      billed_qty,
                "total_returned":  total_returned,
                # remaining qty that can still be returned
                "remaining_qty":   max(0.0, billed_qty - total_returned),
                "fully_returned":  total_returned >= billed_qty and billed_qty > 0,
            }

        total_items         = len(medicine_particulars)
        fully_returned_keys = {k for k, v in item_return_map.items() if v["fully_returned"]}
        partial_keys        = {
            k for k, v in item_return_map.items()
            if not v["fully_returned"] and v["total_returned"] > 0
        }

        # ❌ ALL items fully returned → block the entire bill
        if total_items > 0 and len(fully_returned_keys) == total_items:
            return Response({
                "status": "error",
                "message": (
                    f"Sales return for Bill No: {bill_no} has already been fully processed. "
                    f"All items in this bill have been returned."
                )
            }, status=status.HTTP_400_BAD_REQUEST)

        # =========================
        # ✅ PROCESS ITEMS
        # • Skip fully-returned items entirely
        # • For partially-returned items → show remaining_qty and adjusted calculated_price
        # • For untouched items → show original qty and price
        # =========================
        items_data          = []
        partial_return_count = len(fully_returned_keys)   # how many lines were excluded

        def _item_post_discount_total(it):
            try:
                c_val = float(it.get("calculated_price") or 0)
                t_val = float(it.get("total") or 0)
                d_val = float(it.get("discount_amount") or 0)
            except (ValueError, TypeError):
                return 0.0
            if t_val > 0:
                if d_val > 0 and c_val > 0 and abs(t_val - c_val) < 0.01:
                    return max(0.0, c_val - d_val)
                return t_val
            return max(0.0, c_val - d_val)

        sum_item_totals = sum(
            _item_post_discount_total(it)
            for it in medicine_particulars
            if not it.get("is_deleted")
        )
        try:
            bill_net_amt = float(convert_decimal(bill.get("net_amount") or 0) or 0)
        except (ValueError, TypeError):
            bill_net_amt = 0.0
        net_scale = (
            (bill_net_amt / sum_item_totals)
            if (bill_net_amt > 0 and sum_item_totals > 0 and (sum_item_totals - bill_net_amt) > 0.5)
            else 1.0
        )

        for item in medicine_particulars:
            item_id = item.get("item_id")
            batch   = item.get("batch_number")
            key     = (str(item_id), str(batch or ""))
            summary = item_return_map.get(key, {})

            # ❌ Skip fully-returned items — don't show them at all
            if summary.get("fully_returned"):
                continue

            # Remaining qty to return (original qty if never returned)
            raw_qty = item.get("quantity") if item.get("quantity") is not None else item.get("qty", 0)
            try:
                parsed_qty = float(raw_qty or 0)
            except (ValueError, TypeError):
                parsed_qty = 0.0

            remaining_qty    = summary.get("remaining_qty", parsed_qty)
            billed_qty       = summary.get("billed_qty",    parsed_qty)
            total_returned   = summary.get("total_returned", 0.0)

            # Pro-rate net discounted item total to the remaining qty
            original_calc_price = _item_post_discount_total(item) * net_scale

            per_unit_price      = (original_calc_price / billed_qty) if billed_qty > 0 else 0.0
            remaining_calc_price = round(per_unit_price * remaining_qty, 2)

            # 🔹 ITEM MASTER
            item_master = item_collection.find_one({
                "item_id": item_id,
                "hospital_code": hospital_code,
                "branch_code": branch_code
            })
            item_name = (item_master.get("item_name") if item_master else None) or item.get("item_name") or "Unknown Item"

            # 🔹 STOCK DETAILS
            stock = stock_collection.find_one({
                "item_id": item_id,
                "batch_number": batch,
                "hospital_code": hospital_code,
                "branch_code": branch_code,
                "outlet_code": outlet_code
            })

            try:
                item_price = float(item.get("price") or 0)
            except (ValueError, TypeError):
                item_price = 0.0

            # 🔹 DISCOUNT DETAILS FROM BILLED ITEM
            disc_type = item.get("discount_type") or "percent"
            try:
                disc_val = float(item.get("discount_value") or item.get("discount_percent") or item.get("discount") or 0)
            except (ValueError, TypeError):
                disc_val = 0.0
            try:
                disc_amt = float(item.get("discount_amount") or 0)
            except (ValueError, TypeError):
                disc_amt = 0.0

            # Pro-rate discount amount to remaining returnable quantity
            remaining_disc_amt = round((disc_amt / billed_qty) * remaining_qty, 2) if billed_qty > 0 else 0.0

            item_mrp = convert_decimal(stock.get("mrp")) if (stock and stock.get("mrp") is not None) else item.get("mrp", 0)
            item_exp = (stock.get("expiry_date") if stock else None) or item.get("expiry_date")
            item_cgst = convert_decimal(stock.get("CGST_Percentage")) if (stock and stock.get("CGST_Percentage") is not None) else item.get("CGST_Percentage", 0)
            item_sgst = convert_decimal(stock.get("SGST_Percentage")) if (stock and stock.get("SGST_Percentage") is not None) else item.get("SGST_Percentage", 0)

            items_data.append({
                "item_id":            item_id,
                "item_name":          item_name,
                "batch_number":       batch,
                # billed_qty = original qty on the bill
                # qty        = remaining qty available for return
                "billed_qty":         billed_qty,
                "already_returned":   total_returned,           # how many already returned
                "qty":                remaining_qty,            # returnable qty
                "price":              item_price,
                "total":              remaining_calc_price,     # pro-rated post-discount total
                "calculated_price":   remaining_calc_price,     # pro-rated to remaining qty
                "discount_type":      disc_type,
                "discount_value":     disc_val,
                "discount_percent":   disc_val,
                "discount_amount":    remaining_disc_amt,
                "original_discount_amount": disc_amt,
                "mrp":                item_mrp,
                "expiry_date":        item_exp,
                "available_stock":    stock.get("total_stock", 0) if stock else 0,
                "blocked_qty":        stock.get("blocked_quantity", 0) if stock else 0,
                "cgst":               item_cgst,
                "sgst":               item_sgst,
                "is_partial_return":  total_returned > 0,       # flag for frontend badge
            })

        # =========================
        # ✅ SUCCESS RESPONSE
        # =========================
        has_exclusions = len(fully_returned_keys) > 0
        has_partials   = len(partial_keys) > 0

        if has_exclusions and has_partials:
            resp_message = (
                f"{len(fully_returned_keys)} item(s) fully returned (excluded). "
                f"{len(partial_keys)} item(s) partially returned — showing remaining qty."
            )
        elif has_exclusions:
            resp_message = (
                f"{len(fully_returned_keys)} item(s) have already been fully returned and are excluded."
            )
        elif has_partials:
            resp_message = (
                f"{len(partial_keys)} item(s) partially returned — showing remaining returnable qty."
            )
        else:
            resp_message = "Bill details fetched successfully."

        return Response({
            "status": "success",
            "message": resp_message,
            "data": {
                "bill_no":            bill.get("bill_no"),
                "bill_type":          bill.get("bill_type"),
                "uhid":               bill.get("uhid"),
                "bill_date":          bill_date,
                "doctor_id":          bill.get("doctor_id"),
                "total_amount":       bill.get("total_amount"),
                "net_amount":         bill.get("net_amount"),
                "billing_mode":       bill.get("billing_mode"),
                "payment_mode":       bill.get("payment_mode") or (bill.get("payment_details", {}).get("method") if isinstance(bill.get("payment_details"), dict) else "") or "",
                # True when at least one item was excluded or partially returned
                "partially_returned": has_exclusions or has_partials,
                "items":              items_data
            }
        }, status=status.HTTP_200_OK)

    except Exception as e:
        return Response({
            "status": "error",
            "message": f"Internal server error: {str(e)}"
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    




from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework import status
from django.utils import timezone
from datetime import datetime
from pymongo import MongoClient
import os
import re
import json

from ..models import SalesReturn
from ..serializers import SalesReturnSerializer


@api_view(["POST"])
@permission_classes([HasRoleAndDataPermission])
def OP_salesreturn_billdetails(request):
    try:
        data = request.data
 
        # =========================
        # ✅ INPUT
        # =========================
        bill_no              = data.get("bill_no")
        uhid                 = data.get("uhid")
        bill_type            = data.get("bill_type")
        medicine_particulars = data.get("medicine_particulars", [])
        return_amount        = data.get("return_amount", "0.00")
        payment_mode_raw     = data.get("payment_mode") or data.get("payment_type") or ""
        pm_norm              = str(payment_mode_raw).strip().lower()
        final_payment_mode   = "Credit" if pm_norm == "credit" else ("Cash" if pm_norm == "cash" else str(payment_mode_raw).strip())
        payment_type         = final_payment_mode
 
        # 🔹 Convert string → list (handles FormData / multipart)
        if isinstance(medicine_particulars, str):
            try:
                medicine_particulars = json.loads(medicine_particulars)
            except Exception:
                return Response({
                    "status":  "error",
                    "message": "medicine_particulars must be a valid JSON array"
                }, status=status.HTTP_400_BAD_REQUEST)
 
        if not isinstance(medicine_particulars, list):
            return Response({
                "status":  "error",
                "message": "medicine_particulars must be an array"
            }, status=status.HTTP_400_BAD_REQUEST)
 
        if not bill_no or not medicine_particulars:
            return Response({
                "status":  "error",
                "message": "bill_no and medicine_particulars are required"
            }, status=status.HTTP_400_BAD_REQUEST)

        # ✅ Look up original bill document from MongoDB
        orig_b = None
        if bill_no:
            try:
                from .dbcollection import pharmacy_billing_collection as temp_col
                orig_b = temp_col.find_one({"bill_no": bill_no})
            except Exception:
                orig_b = None

        # =========================
        # ✅ AUTH CODES
        # =========================
        employee_id   = data.get("auth-user-id")
        hospital_code = data.get("auth-hospital-code")
        branch_code   = data.get("auth-branch-code")
        outlet_code   = data.get("auth-outlet-code")

        if orig_b:
            if not hospital_code:
                hospital_code = orig_b.get("hospital_code")
            if not branch_code:
                branch_code = orig_b.get("branch_code")
            if not outlet_code:
                outlet_code = orig_b.get("outlet_code")
            if not employee_id:
                employee_id = orig_b.get("lastmodified_by") or orig_b.get("billed_id")
            if not bill_type:
                bill_type = orig_b.get("bill_type")
        # =========================
        # ✅ VALIDATE & CLEAN ITEMS
        # =========================
        from .dbcollection import hms_db
        pharmacy_item_col = hms_db["hospital_pharmacyitem"]
        cleaned_particulars = []
        for item in medicine_particulars:
            if not isinstance(item, dict):
                return Response({
                    "status":  "error",
                    "message": "Each medicine_particular must be an object"
                }, status=status.HTTP_400_BAD_REQUEST)
 
            try:
                billed_qty = float(item.get("billed_qty", 0))
                return_qty = float(item.get("return_qty", 0))
            except Exception:
                return Response({
                    "status":  "error",
                    "message": f"Invalid quantity format for item {item.get('item_id')}"
                }, status=status.HTTP_400_BAD_REQUEST)
 
            if return_qty <= 0:
                return Response({
                    "status":  "error",
                    "message": f"Return quantity must be greater than 0 for item {item.get('item_id')}"
                }, status=status.HTTP_400_BAD_REQUEST)
 
            if return_qty > billed_qty:
                return Response({
                    "status":  "error",
                    "message": f"Return quantity exceeds billed quantity for item {item.get('item_id')}"
                }, status=status.HTTP_400_BAD_REQUEST)
 
            # Ensure medicine name is always resolved from master if missing or generic
            curr_name = str(item.get("item_name") or "").strip()
            item_id_val = item.get("item_id")
            if not curr_name or curr_name.lower().startswith("item"):
                try:
                    iid_int = int(item_id_val)
                    pi_doc = pharmacy_item_col.find_one({"item_id": {"$in": [iid_int, str(item_id_val)]}}, {"item_name": 1})
                    if pi_doc and pi_doc.get("item_name"):
                        item["item_name"] = pi_doc["item_name"]
                except Exception:
                    pass

            cleaned_particulars.append(item)

        # Strip item_name before persisting to DB (resolved from hospital_pharmacyitem on read)
        particulars_to_store = [
            {k: v for k, v in it.items() if k != "item_name"}
            for it in cleaned_particulars
        ]
 
        # =========================
        # ✅ GENERATE RETURN BILL NO (OUTLET-WISE)
        # Format: {FY}{outlet_2digits}{6-digit auto-increment}
        # e.g. OLET002 -> 262702000001, OLET001 -> 262701000001
        # =========================
        resolved_outlet = outlet_code

        from ..counter_service import get_next_sales_return_bill_no
        return_bill_no = get_next_sales_return_bill_no(outlet_code=resolved_outlet)
 
        # =========================
        # ✅ MONGO — UPDATE STOCK + PUSH NEW edit_history ENTRY
        # A same bill_no can be returned multiple times (partial returns).
        # Each return gets its own unique return_bill_no and a NEW edit_history
        # object pushed into the item's edit_history array — never overwrites.
        # =========================
        from .dbcollection import pharmacy_stock_collection as stock_col, pharmacy_billing_collection as bill_col
 
        for item in cleaned_particulars:
            item_id        = int(item.get("item_id"))
            batch_number   = str(item.get("batch_number", "")).strip()
            return_qty     = float(item.get("return_qty", 0))
            billed_qty     = float(item.get("billed_qty", 0))
            return_qty_val = int(return_qty) if return_qty.is_integer() else return_qty

            # ─── 1. STOCK: update sales_return_quantity strictly by item_id, hospital_code, branch_code, outlet_code, batch_number ───
            h_clean = str(hospital_code or "").strip()
            b_clean = str(branch_code or "").strip()
            o_clean = str(outlet_code or "").strip()

            existing_stock = None
            if h_clean and b_clean and o_clean:
                stock_filter = {
                    "item_id":       {"$in": [item_id, str(item_id)]},
                    "batch_number":  batch_number,
                    "hospital_code": h_clean,
                    "branch_code":   b_clean,
                    "outlet_code":   o_clean,
                }
                existing_stock = stock_col.find_one(stock_filter)

                if not existing_stock and batch_number:
                    existing_stock = stock_col.find_one({
                        "item_id":       {"$in": [item_id, str(item_id)]},
                        "batch_number":  {"$regex": f"^{re.escape(batch_number)}$", "$options": "i"},
                        "hospital_code": h_clean,
                        "branch_code":   b_clean,
                        "outlet_code":   o_clean,
                    })

            if existing_stock:
                # Ensure sales_return_quantity is not null/None in Mongo document before $inc
                if existing_stock.get("sales_return_quantity") is None:
                    stock_col.update_one(
                        {"_id": existing_stock["_id"]},
                        {"$set": {"sales_return_quantity": 0}}
                    )

                stock_col.update_one(
                    {"_id": existing_stock["_id"]},
                    {
                        "$inc": {
                            "sales_return_quantity": return_qty_val
                        },
                        "$set": {
                            "sales_return_by": str(employee_id or ""),
                            "sales_return_datetime": datetime.utcnow(),
                            "lastmodified_date": datetime.utcnow(),
                            "lastmodified_by":   employee_id
                        }
                    }
                )

                # Sync Django ORM PharmacyStock model
                try:
                    from ..models import PharmacyStock
                    from django.db.models import F, Q
                    s_id = existing_stock.get("stock_id") or existing_stock.get("id")
                    if s_id:
                        PharmacyStock.objects.filter(
                            Q(stock_id=s_id) | Q(id=s_id),
                            hospital_code=h_clean,
                            branch_code=b_clean,
                            outlet_code=o_clean,
                        ).update(sales_return_quantity=F("sales_return_quantity") + return_qty_val)
                    else:
                        PharmacyStock.objects.filter(
                            item_id=item_id,
                            batch_number=batch_number,
                            hospital_code=h_clean,
                            branch_code=b_clean,
                            outlet_code=o_clean,
                        ).update(sales_return_quantity=F("sales_return_quantity") + return_qty_val)
                except Exception:
                    pass
            else:
                logger.warning(
                    f"[OP_salesreturn_billdetails] Stock row not found for item_id={item_id}, "
                    f"batch={batch_number}, {h_clean}/{b_clean}/{o_clean}; skipping stock increment."
                )
 
            # ─── 2. BILL: push a NEW edit_history entry ───────────────────────
            # We do NOT guard against the same bill_no being returned again —
            # that is intentional (each partial return pushes a fresh entry with
            # a new return_bill_no). What we guard is the exact same
            # return_bill_no being pushed twice (duplicate submission).
            duplicate_check = bill_col.find_one(
                {
                    "bill_no": bill_no,
                    "medicine_particulars": {
                        "$elemMatch": {
                            "item_id":                     {"$in": [item_id, str(item_id)]},
                            "batch_number":                {"$in": [batch_number, str(item.get("batch_number", "")).strip()]},
                            "edit_history.return_bill_no": return_bill_no   # this exact return
                        }
                    }
                }
            )
 
            if duplicate_check:
                return Response({
                    "status":  "error",
                    "message": (
                        f"Return bill {return_bill_no} already recorded for item {item_id} "
                        f"batch {batch_number}. Duplicate submission blocked."
                    )
                }, status=status.HTTP_400_BAD_REQUEST)
 
            # ─── Compute old_qty = original_qty − total already returned ─────
            # Fetch the current bill document to read the item's existing
            # edit_history, sum all previous return_qty entries, and derive
            # the correct old_qty for THIS new history entry.
            current_bill = bill_col.find_one(
                {
                    "bill_no": bill_no,
                },
                # Only project the matching medicine_particular to keep it lean
                {"medicine_particulars": 1, "_id": 0}
            )
 
            # Find the matching item in the returned document
            original_qty         = billed_qty   # fallback: use what frontend sent
            total_prev_returned  = 0.0
 
            if current_bill:
                for mp in current_bill.get("medicine_particulars", []):
                    if (str(mp.get("item_id", -1)) == str(item_id) and
                            str(mp.get("batch_number", "")).strip() == str(batch_number).strip()):
                        # Original qty is stored as `quantity` or `qty` on the billing document
                        raw_mp_qty = mp.get("quantity") if mp.get("quantity") is not None else mp.get("qty", billed_qty)
                        try:
                            original_qty = float(raw_mp_qty)
                        except (ValueError, TypeError):
                            original_qty = float(billed_qty or 0)
                        # Sum every previous sales_return entry
                        total_prev_returned = sum(
                            float(h.get("return_qty") or h.get("return_quantity") or 0)
                            for h in mp.get("edit_history", [])
                            if h.get("action") in ("sales_return", "ward_return")
                        )
                        break
 
            # old_qty for this entry = qty remaining just BEFORE this return
            computed_old_qty = original_qty - total_prev_returned
 
            history_entry = {
                "action":         "sales_return",
                "old_qty":        computed_old_qty,   # ✅ remaining qty before this return
                "return_qty":     return_qty,
                "return_bill_no": return_bill_no,
                "return_date":    datetime.utcnow().isoformat(),
                "edited_by":      employee_id
            }
 
            bill_result = bill_col.update_one(
                {
                    "bill_no": bill_no,
                },
                {
                    "$push": {
                        "medicine_particulars.$[elem].edit_history": history_entry
                    },
                    "$set": {
                        "lastmodified_by":   employee_id,
                        "lastmodified_date": datetime.utcnow()
                    }
                },
                array_filters=[
                    {
                        "elem.item_id":      {"$in": [item_id, str(item_id)]},
                        "elem.batch_number": {"$in": [batch_number, str(item.get("batch_number", "")).strip()]}
                    }
                ]
            )
 
            if bill_result.matched_count == 0:
                return Response({
                    "status":  "error",
                    "message": f"Item {item_id} batch {batch_number} not found in bill {bill_no}"
                }, status=status.HTTP_400_BAD_REQUEST)
 
        # =========================
        # ✅ SAVE TO DJANGO (SalesReturn model)
        # medicine_particulars must be serialised to JSON string if the model
        # field is TextField / CharField. If it is a JSONField, pass the list
        # directly. We serialise to string here to be safe for both.
        # =========================
        mp_to_store = (
            json.dumps(particulars_to_store)         # TextField / CharField
            if not hasattr(SalesReturn.medicine_particulars, 'field') or
               SalesReturn._meta.get_field("medicine_particulars").get_internal_type()
               not in ("JSONField",)
            else particulars_to_store                # JSONField — pass list directly
        )
 
        initial_sr_status = "Completed" if final_payment_mode.lower() == "credit" else "Pending"

        sales_return = SalesReturn.objects.create(
            return_bill_no       = return_bill_no,
            bill_no              = bill_no,
            uhid                 = uhid,
            bill_type            = bill_type,
            return_amount        = return_amount,
            medicine_particulars = mp_to_store,      # ← always safe type now
            hospital_code        = hospital_code,
            branch_code          = branch_code,
            outlet_code          = outlet_code,
            pharmacist_id        = employee_id,
            PaymentType          = final_payment_mode,
            created_by           = employee_id,
            status               = initial_sr_status
        )

        # Ensure MongoDB stores medicine_particulars as a native array (not JSON string)
        try:
            db["hospital_salesreturn"].update_one(
                {"return_bill_no": return_bill_no},
                {"$set": {"medicine_particulars": particulars_to_store}},
            )
        except Exception:
            pass
 
        serializer = SalesReturnSerializer(sales_return)

        # Build print_data for immediate sales return slip print view
        ist = pytz.timezone("Asia/Kolkata")
        now_ist = datetime.now(ist)
        formatted_dt = now_ist.strftime("%d/%m/%Y %I:%M:%S %p")

        patient_name = ""
        try:
            p = Patient.objects.filter(uhid=uhid).first()
            if p:
                p_dict = _get_patient_dict(p)
                patient_name = p_dict.get("name", "")
        except Exception:
            pass
        if not patient_name and orig_b:
            patient_name = orig_b.get("patient_name", "")

        if not patient_name:
            try:
                b_doc = bill_col.find_one({"bill_no": bill_no}, {"patient_name": 1, "patientname": 1})
                if b_doc:
                    patient_name = b_doc.get("patient_name") or b_doc.get("patientname") or ""
            except Exception:
                pass

        # Sync document into MongoDB hospital_salesreturn collection for Cash Counter
        from .dbcollection import hms_db
        bill_type_int = int(bill_type) if str(bill_type).isdigit() else 42
        resolved_bill_type_name = ""
        try:
            bt_doc = hms_db["hospital_billtype"].find_one({"bill_type": bill_type_int}, {"bill_type_name": 1})
            if not bt_doc:
                bt_doc = hms_db["hospital_billtype"].find_one({"bill_type": str(bill_type_int)}, {"bill_type_name": 1})
            if bt_doc:
                resolved_bill_type_name = bt_doc.get("bill_type_name") or ""
        except Exception:
            pass
        if not resolved_bill_type_name:
            resolved_bill_type_name = "PHARMACY OP BILL" if bill_type_int == 42 else "Sales Return"

        try:
            b_info = bill_col.find_one({"bill_no": bill_no}, {"patient_name": 1, "patientname": 1, "inpatient_number": 1}) or {}
            uhid_clean = str(uhid or "").strip()
            ret_patient_name = (
                data.get("patient_name")
                or patient_name
                or b_info.get("patient_name")
                or b_info.get("patientname")
                or ""
            )

            salesreturn_doc = {
                "return_bill_no": return_bill_no,
                "bill_no": bill_no,
                "uhid": uhid_clean or None,
                "inpatient_number": b_info.get("inpatient_number") or "",
                "outlet_code": outlet_code,
                "hospital_code": hospital_code,
                "branch_code": branch_code,
                "total_amount": float(return_amount or 0),
                "return_amount": float(return_amount or 0),
                "refund_amount": float(return_amount or 0),
                "bill_type": bill_type_int,
            "bill_type_name": resolved_bill_type_name,
            "payment_mode": final_payment_mode,
                "status": initial_sr_status,
                "medicine_particulars": particulars_to_store,
                "created_by": employee_id,
                "created_date": datetime.utcnow(),
                "return_bill_date": datetime.utcnow(),
                "return_date": datetime.utcnow(),
                "bill_type": bill_type_int,
            }
            unset_fields = {
                "lastmodified_by": "",
                "lastmodified_date": "",
                "PaymentType": "",
                "bill_type_name": "",
                "doctor_id": "",
                "doctor_name": "",
                "document_status": "",
                "sales_return_number": "",
                "return_no": "",
                "returned_items": "",
                "tax_amount": "",
            }
            # Only store patient_name when uhid is absent; otherwise resolve from Patient table on read
            if not uhid_clean and ret_patient_name:
                salesreturn_doc["patient_name"] = ret_patient_name
            else:
                unset_fields["patient_name"] = ""

            salesreturn_col = hms_db["hospital_salesreturn"]
            salesreturn_col.update_one(
                {"return_bill_no": return_bill_no},
                {"$set": salesreturn_doc, "$unset": unset_fields},
                upsert=True
            )
        except Exception as err:
            logger.error(f"Error syncing to hospital_salesreturn: {err}")

        user_name = get_employee_name_by_id(str(employee_id).strip()) if employee_id else ""
        if not user_name or user_name == "Unknown":
            user_name = str(employee_id).strip()

        print_items = []
        for it in cleaned_particulars:
            ret_qty = float(it.get("return_qty", 0) or 0)
            ret_amt = float(it.get("return_amount", 0) or 0)
            ret_cost = it.get("return_cost")
            if ret_cost is None:
                ret_cost = round((ret_amt / ret_qty), 2) if ret_qty > 0 else 0.0
            else:
                try:
                    ret_cost = round(float(ret_cost), 2)
                except Exception:
                    ret_cost = 0.0
            print_items.append({
                "item_id": it.get("item_id"),
                "item_name": it.get("item_name") or f"Item #{it.get('item_id')}",
                "batch_number": it.get("batch_number", "—"),
                "billed_qty": it.get("billed_qty", ret_qty),
                "return_qty": ret_qty,
                "re_qty": ret_qty,
                "return_cost": ret_cost,
                "re_cost": ret_cost,
                "expiry_date": it.get("expiry_date", "—"),
                "return_amount": round(ret_amt, 2),
                "amount": round(ret_amt, 2),
            })

        print_data = {
            "hospital_name": "SHANMUGA HOSPITAL LIMITED",
            "hospital_address": "51/24.Saradha College Road, Salem - 636007,",
            "hospital_phone": "04272706666",
            "return_bill_no": return_bill_no,
            "bill_no": bill_no,
            "uhid": uhid,
            "op_number": uhid,
            "patient_name": patient_name,
            "return_bill_date": now_ist.isoformat(),
            "formatted_datetime": formatted_dt,
            "pharmacist_name": user_name,
            "created_by": user_name,
            "bill_type": bill_type_int,
            "bill_type_name": resolved_bill_type_name,
            "payment_type": payment_type,
            "mode": "Cash Return" if payment_type == "Cash" else "IP Credit",
            "total_amount": float(return_amount or 0),
            "refund_amount": f"{float(return_amount or 0):.2f}",
            "items": print_items,
        }

        return Response({
            "status":  "success",
            "message": f"Sales return {return_bill_no} processed successfully.",
            "data":    serializer.data,
            "print_data": print_data,
        }, status=status.HTTP_201_CREATED)
 
    except Exception as e:
        return Response({
            "status":     "error",
            "message":    f"Internal server error: {str(e)}",
            "error_type": type(e).__name__
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    






MONGO_URI = os.getenv("GLOBAL_DB_HOST")

client = MongoClient(MONGO_URI)

# HMS DATABASE
mongo_db = client["HMS"]

# GLOBAL DATABASE
global_db = client["Global"]



# ---------------------------------------------------
# COMMON SERIALIZER
# ---------------------------------------------------

def convert_decimal(value):

    if isinstance(value, Decimal128):
        return float(value.to_decimal())

    if isinstance(value, ObjectId):
        return str(value)

    if isinstance(value, datetime):
        return value.isoformat()

    if isinstance(value, list):
        return [convert_decimal(v) for v in value]

    if isinstance(value, dict):
        return {k: convert_decimal(v) for k, v in value.items()}

    return value


# ---------------------------------------------------
# GET RETURN BILLS
# ---------------------------------------------------

# ---------------------------------------------------
# GET RETURN BILLS
# ---------------------------------------------------

@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def get_return_bills(request):

    print("Before_get_return_bills")

    try:

        # ---------------------------------------------------
        # REQUEST DATA
        # ---------------------------------------------------

        data = request.data

        hospital_code = data.get("auth-hospital-code")
        branch_code   = data.get("auth-branch-code")
        outlet_code   = data.get("auth-outlet-code")
        employee_id   = data.get("auth-user-id")

        print("---- get_return_bills request.data ----")
        print("hospital_code:", repr(hospital_code))
        print("branch_code  :", repr(branch_code))
        print("outlet_code  :", repr(outlet_code))
        print("employee_id  :", repr(employee_id))
        print("all keys     :", list(data.keys()))

        # ---------------------------------------------------
        # CURRENT DATE (Asia/Kolkata timezone to match queries)
        # ---------------------------------------------------

        ist = pytz.timezone("Asia/Kolkata")
        current_date = datetime.now(ist).date()

        # ---------------------------------------------------
        # VALIDATION
        # ---------------------------------------------------

        if not employee_id:

            return Response(
                {
                    "status": "error",
                    "message": "auth-user-id is required"
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # ---------------------------------------------------
        # COLLECTIONS
        # ---------------------------------------------------

        salesreturn_collection = mongo_db["hospital_salesreturn"]

        refund_collection = mongo_db["hospital_refund"]

        investrefund_collection = mongo_db["hospital_investrefund"]

        ipadvance_refund_collection = mongo_db["hospital_ipadvance_refund"]

        patient_collection = mongo_db["hospital_patient"]

        cashcounter_collection = mongo_db["hospital_cashcounter"]

        profile_collection = global_db["backend_diagnostics_profile"]

        # ---------------------------------------------------
        # GET EMPLOYEE PROFILE
        # ---------------------------------------------------

        profile_data = profile_collection.find_one(
            {
                "employeeId": str(employee_id)
            }
        )

        if not profile_data:

            return Response(
                {
                    "status": "error",
                    "message": "Employee profile not found"
                },
                status=status.HTTP_404_NOT_FOUND
            )

        # ---------------------------------------------------
        # CHECK HMS OUTLETS
        # ---------------------------------------------------

        hms_outlets = [
            str(o).strip()
            for o in (profile_data.get("hms_outlets") or [])
        ]

        # outlet may arrive as a list or with stray whitespace
        if isinstance(outlet_code, (list, tuple)):
            outlet_code = outlet_code[0] if outlet_code else None

        outlet_code = str(outlet_code).strip() if outlet_code else None

        if outlet_code not in hms_outlets:

            return Response(
                {
                    "status": "error",
                    "message": "Outlet not mapped for employee",
                    "received_outlet": repr(outlet_code),
                    "employee_outlets": hms_outlets
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # ---------------------------------------------------
        # GET CASHCOUNTER
        # ---------------------------------------------------

        emp_cashcounter = profile_data.get("cashcounter")

        if not emp_cashcounter:

            return Response(
                {
                    "status": "error",
                    "message": "Cashcounter not mapped for employee"
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # ---------------------------------------------------
        # GET CASHCOUNTER DATA
        # ---------------------------------------------------

        cashcounter_data = cashcounter_collection.find_one(
            {
                "counter_id": emp_cashcounter,
                "hospital_code": hospital_code,
                "branch_code": branch_code,
                "outlet": outlet_code,
                "is_active": True
            }
        )

        if not cashcounter_data:

            return Response(
                {
                    "status": "error",
                    "message": "Matching cashcounter not found"
                },
                status=status.HTTP_404_NOT_FOUND
            )

        counter_id = cashcounter_data.get("counter_id")

        counter_name = cashcounter_data.get("counter_name")

        allowed_bill_types = cashcounter_data.get(
            "bill_type",
            []
        )

        # ---------------------------------------------------
        # BILL TYPE MAP
        # ---------------------------------------------------

        bill_type_map = {}

        allowed_bill_type_ids = []

        if isinstance(allowed_bill_types, list):

            for item in allowed_bill_types:

                if isinstance(item, dict):

                    bill_type = item.get("bill_type")

                    bill_name = item.get("bill_name")

                    bill_type_map[bill_type] = bill_name

                    allowed_bill_type_ids.append(bill_type)

        # ---------------------------------------------------
        # COMMON DOCUMENT PROCESSOR
        # ---------------------------------------------------

        def process_documents(documents, collection_name):

            processed = []

            for doc in documents:

                doc = convert_decimal(doc)

                # ---------------------------------------------------
                # BILL TYPE FILTER
                # ---------------------------------------------------

                bill_type = doc.get("bill_type")

                try:
                    bill_type = int(bill_type)
                except:
                    pass

                if (
                    allowed_bill_type_ids
                    and bill_type not in allowed_bill_type_ids
                ):
                    continue

                # ---------------------------------------------------
                # SALES RETURN PAYMENT TYPE FILTER (Cash only in Cash Counter)
                # ---------------------------------------------------
                if collection_name == "hospital_salesreturn":
                    pay_t = str(doc.get("payment_mode") or doc.get("payment_type") or doc.get("PaymentType") or "").strip().lower()
                    if pay_t != "cash":
                        continue

                # ---------------------------------------------------
                # INVESTIGATION REFUND APPROVAL FILTER
                # ---------------------------------------------------
                if collection_name == "hospital_investrefund":
                    if doc.get("is_approved") not in [True, "true", "True"]:
                        continue

                # ---------------------------------------------------
                # GET UHID
                # ---------------------------------------------------

                uhid = (
                    doc.get("uhid")
                    or doc.get("UHID")
                )

                # ---------------------------------------------------
                # GET PATIENT NAME
                # ---------------------------------------------------

                patient_name = ""

                if uhid:

                    patient_data = patient_collection.find_one(
                        {
                            "uhid": uhid,
                            "hospital_code": hospital_code,
                            "branch_code": branch_code
                        }
                    )

                    if patient_data:

                        salutation = patient_data.get(
                            "salutation",
                            ""
                        )

                        first_name = patient_data.get(
                            "firstName",
                            ""
                        )

                        last_name = patient_data.get(
                            "lastName",
                            ""
                        )

                        patient_name = (
                            f"{salutation} "
                            f"{first_name} "
                            f"{last_name}"
                        ).strip()

                # ---------------------------------------------------
                # BILL TYPE NAME
                # ---------------------------------------------------

                bill_type_name = bill_type_map.get(
                    bill_type,
                    str(bill_type) if bill_type else None
                )

                # ---------------------------------------------------
                # ADD EXTRA FIELDS
                # ---------------------------------------------------

                doc["collection_name"] = collection_name
                doc["patient_name"] = patient_name or doc.get("patient_name") or doc.get("patientname") or ""
                doc["counter_id"] = counter_id
                doc["counter_name"] = counter_name
                doc["bill_type_name"] = bill_type_name

                doc["hospital_code"] = (
                    doc.get("hospital_code")
                    or hospital_code
                )

                doc["branch_code"] = (
                    doc.get("branch_code")
                    or branch_code
                )

                doc["outlet_code"] = (
                    doc.get("outlet_code")
                    or outlet_code
                )

                if isinstance(doc.get("medicine_particulars"), str):
                    try:
                        doc["medicine_particulars"] = json.loads(doc["medicine_particulars"])
                    except Exception:
                        doc["medicine_particulars"] = []

                if isinstance(doc.get("medicine_particulars"), list) and doc["medicine_particulars"]:
                    from .dbcollection import pharmacy_item_collection as _pi_col
                    for m_it in doc["medicine_particulars"]:
                        if isinstance(m_it, dict) and not m_it.get("item_name") and m_it.get("item_id") is not None:
                            iid = m_it.get("item_id")
                            try:
                                iid_int = int(iid)
                                id_c = {"$in": [iid_int, str(iid)]}
                            except (ValueError, TypeError):
                                id_c = str(iid)
                            pi = _pi_col.find_one(
                                {"item_id": id_c, "hospital_code": doc["hospital_code"], "branch_code": doc["branch_code"]},
                                {"item_name": 1}
                            )
                            if pi and pi.get("item_name"):
                                m_it["item_name"] = pi["item_name"]

                processed.append(doc)

            return processed

        # ---------------------------------------------------
        # FETCH SALES RETURN
        # ALL PENDING + CURRENT DATE PAID
        # ---------------------------------------------------

        salesreturn_docs = list(
            salesreturn_collection.find(
                {
                    "hospital_code": hospital_code,
                    "branch_code": branch_code,
                    "outlet_code": outlet_code,
                    "$or": [
                        {"status": "Pending"},
                        {
                            "status": "Paid",
                            "$expr": {
                                "$eq": [
                                    {
                                        "$dateToString": {
                                            "format": "%Y-%m-%d",
                                            "date": {"$ifNull": ["$paid_date", "$return_bill_date"]},
                                            "timezone": "Asia/Kolkata"
                                        }
                                    },
                                    current_date.strftime("%Y-%m-%d")
                                ]
                            }
                        }
                    ]
                }
            )
        )

        # ---------------------------------------------------
        # FETCH REFUND
        # ALL PENDING + CURRENT DATE PAID
        # ---------------------------------------------------

        refund_docs = list(
            refund_collection.find(
                {
                    "hospital_code": hospital_code,
                    "branch_code": branch_code,
                    "outlet_code": outlet_code,
                    "$or": [
                        {"status": "Pending"},
                        {
                            "status": "Paid",
                            "$expr": {
                                "$eq": [
                                    {
                                        "$dateToString": {
                                            "format": "%Y-%m-%d",
                                            "date": {"$ifNull": ["$paid_date", "$refund_date"]},
                                            "timezone": "Asia/Kolkata"
                                        }
                                    },
                                    current_date.strftime("%Y-%m-%d")
                                ]
                            }
                        }
                    ]
                }
            )
        )

        # ---------------------------------------------------
        # FETCH IP ADVANCE REFUND
        # ALL PENDING + CURRENT DATE PAID
        # ---------------------------------------------------

        ipadvance_docs = list(
            ipadvance_refund_collection.find(
                {
                    "hospital_code": hospital_code,
                    "branch_code": branch_code,
                    "outlet_code": outlet_code,
                    "$or": [
                        {"status": "Pending"},
                        {
                            "status": "Paid",
                            "$expr": {
                                "$eq": [
                                    {
                                        "$dateToString": {
                                            "format": "%Y-%m-%d",
                                            "date": {"$ifNull": ["$paid_date", "$refund_date"]},
                                            "timezone": "Asia/Kolkata"
                                        }
                                    },
                                    current_date.strftime("%Y-%m-%d")
                                ]
                            }
                        }
                    ]
                }
            )
        )

        # ---------------------------------------------------
        # FETCH INVEST REFUND
        # ALL PENDING + CURRENT DATE PAID
        # ---------------------------------------------------

        investrefund_docs = list(
            investrefund_collection.find(
                {
                    "hospital_code": hospital_code,
                    "branch_code": branch_code,
                    "outlet_code": outlet_code,
                    "is_approved": {"$in": [True, "true", "True"]},
                    "$or": [
                        {"paymentStatus": "Pending"},
                        {
                            "paymentStatus": "Paid",
                            "$expr": {
                                "$eq": [
                                    {
                                        "$dateToString": {
                                            "format": "%Y-%m-%d",
                                            "date": {"$ifNull": ["$paid_date", "$refundBillDate"]},
                                            "timezone": "Asia/Kolkata"
                                        }
                                    },
                                    current_date.strftime("%Y-%m-%d")
                                ]
                            }
                        }
                    ]
                }
            )
        )

        # ---------------------------------------------------
        # PROCESS DOCUMENTS
        # ---------------------------------------------------

        response_data = []

        response_data.extend(
            process_documents(
                salesreturn_docs,
                "hospital_salesreturn"
            )
        )

        response_data.extend(
            process_documents(
                refund_docs,
                "hospital_refund"
            )
        )

        response_data.extend(
            process_documents(
                ipadvance_docs,
                "hospital_ipadvance_refund"
            )
        )

        response_data.extend(
            process_documents(
                investrefund_docs,
                "hospital_investrefund"
            )
        )

        # ---------------------------------------------------
        # SORT BY DATE DESC
        # ---------------------------------------------------

        def get_sort_date(item):

            return (
                item.get("return_bill_date")
                or item.get("refund_date")
                or item.get("created_date")
                or item.get("refundBillDate")
                or ""
            )

        response_data = sorted(
            response_data,
            key=get_sort_date,
            reverse=True
        )

        # ---------------------------------------------------
        # FINAL RESPONSE
        # ---------------------------------------------------

        return Response(
            {
                "status": "success",

                "count": len(response_data),

                "cashcounter_details": {
                    "counter_id": counter_id,
                    "counter_name": counter_name,
                    "hospital_code": hospital_code,
                    "branch_code": branch_code,
                    "outlet_code": outlet_code,
                    "bill_types": allowed_bill_types
                },

                "data": response_data
            },
            status=status.HTTP_200_OK
        )

    except Exception as e:

        return Response(
            {
                "status": "error",
                "message": str(e)
            },
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )


@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def get_salesreturn_print_details(request):
    """
    Returns complete sales return slip print data matching the hospital's
    SALES RETURN SLIP format for a specific return_bill_no.
    """
    try:
        return_bill_no = request.GET.get("return_bill_no", "").strip()
        if not return_bill_no:
            return Response({
                "status": "error",
                "message": "return_bill_no parameter is required"
            }, status=status.HTTP_400_BAD_REQUEST)

        sr = SalesReturn.objects.filter(return_bill_no=return_bill_no).first()
        if not sr:
            return Response({
                "status": "error",
                "message": f"Sales return record with Return No: {return_bill_no} not found."
            }, status=status.HTTP_404_NOT_FOUND)

        # 1. Patient details lookup
        patient_name = ""
        ip_number = ""
        try:
            p = Patient.objects.filter(uhid=sr.uhid).first()
            if p:
                p_dict = _get_patient_dict(p)
                patient_name = p_dict.get("name", "")
                ip_number = p_dict.get("ip_number", "")
        except Exception:
            pass

        if not patient_name:
            try:
                client_temp = MongoClient(os.getenv("GLOBAL_DB_HOST"))
                pb_doc = client_temp["HMS"]["hospital_pharmacybilling"].find_one({"bill_no": sr.bill_no})
                if pb_doc:
                    patient_name = pb_doc.get("patientname") or pb_doc.get("patient_name") or ""
                    if not ip_number:
                        ip_number = pb_doc.get("inpatient_number") or ""
                if not patient_name and sr.uhid:
                    pat_doc = client_temp["HMS"]["hospital_patient"].find_one({"uhid": sr.uhid})
                    if pat_doc:
                        patient_name = pat_doc.get("firstName") or pat_doc.get("patient_name") or pat_doc.get("name") or ""
                if not patient_name:
                    sr_doc = client_temp["HMS"]["hospital_salesreturn"].find_one({"return_bill_no": return_bill_no}, {"patient_name": 1})
                    if sr_doc and sr_doc.get("patient_name"):
                        patient_name = sr_doc["patient_name"]
                client_temp.close()
            except Exception:
                pass

        # 2. Pharmacist / User lookup
        raw_user = sr.created_by or sr.pharmacist_id or ""
        user_name = get_employee_name_by_id(str(raw_user).strip()) if raw_user else ""
        if not user_name or user_name == "Unknown":
            user_name = str(raw_user).strip()

        # 3. Format Date & Time in IST: "18/11/2026 08:30:00 AM"
        formatted_datetime = "—"
        dt = sr.return_bill_date
        if dt:
            try:
                ist = pytz.timezone("Asia/Kolkata")
                if timezone.is_aware(dt):
                    dt_ist = dt.astimezone(ist)
                else:
                    dt_ist = ist.localize(dt)
                formatted_datetime = dt_ist.strftime("%d/%m/%Y %I:%M:%S %p")
            except Exception:
                formatted_datetime = dt.strftime("%d/%m/%Y %I:%M:%S %p")

        # 4. Medicine particulars parsing & enrichment
        mp = sr.medicine_particulars
        if isinstance(mp, str):
            try:
                mp = json.loads(mp)
            except Exception:
                mp = []
        if not isinstance(mp, list):
            mp = []

        item_ids = [it.get("item_id") for it in mp if isinstance(it, dict) and it.get("item_id")]
        item_name_map = {}
        if item_ids:
            try:
                for pi in PharmacyItem.objects.filter(item_id__in=item_ids):
                    item_name_map[pi.item_id] = pi.item_name
            except Exception:
                pass

        # Stock lookup for missing expiry & PharmacyItem lookup by hospital/branch/outlet
        client = MongoClient(os.getenv("GLOBAL_DB_HOST"))
        db = client["HMS"]
        stock_col = db["hospital_pharmacystock"]

        sr_hosp = getattr(sr, "hospital_code", None)
        sr_branch = getattr(sr, "branch_code", None)
        sr_outlet = getattr(sr, "outlet_code", None)

        bill_type_int = int(sr.bill_type) if getattr(sr, "bill_type", None) and str(sr.bill_type).isdigit() else 42
        bill_type_name = ""
        try:
            bt_doc = db["hospital_billtype"].find_one({"bill_type": bill_type_int}, {"bill_type_name": 1})
            if not bt_doc:
                bt_doc = db["hospital_billtype"].find_one({"bill_type": str(bill_type_int)}, {"bill_type_name": 1})
            if bt_doc:
                bill_type_name = bt_doc.get("bill_type_name") or ""
        except Exception:
            pass
        if not bill_type_name:
            bill_type_name = "PHARMACY OP BILL" if bill_type_int == 42 else "Sales Return"

        items = []
        for it in mp:
            if not isinstance(it, dict):
                continue
            iid = it.get("item_id")
            try:
                iid_int = int(iid)
            except (ValueError, TypeError):
                iid_int = iid

            clean_name = ""
            try:
                pi_q = {"item_id": {"$in": [iid_int, str(iid)]}}
                if sr_hosp:
                    pi_q["hospital_code"] = sr_hosp
                if sr_branch:
                    pi_q["branch_code"] = sr_branch
                pi_doc = None
                if sr_outlet:
                    pi_doc = db["hospital_pharmacyitem"].find_one({**pi_q, "outlet_code": sr_outlet}, {"item_name": 1})
                if not pi_doc:
                    pi_doc = db["hospital_pharmacyitem"].find_one(pi_q, {"item_name": 1})
                if pi_doc and pi_doc.get("item_name"):
                    clean_name = str(pi_doc["item_name"]).strip()
            except Exception:
                pass
            if not clean_name:
                clean_name = str(item_name_map.get(iid_int) or item_name_map.get(str(iid)) or it.get("item_name") or "").strip()
            name = clean_name or f"Item #{iid}"
            batch = it.get("batch_number", "—")
            ret_qty = float(it.get("return_qty", 0) or 0)
            ret_amt = float(it.get("return_amount", 0) or 0)

            # Expiry lookup from stock if not present
            exp_val = it.get("expiry_date")
            if not exp_val or exp_val == "—":
                stock = stock_col.find_one({"item_id": iid_int, "batch_number": batch})
                if stock:
                    exp_val = stock.get("expiry_date") or "—"

            # Clean expiry to YYYY/MM if format like YYYY-MM-DD
            if exp_val and exp_val != "—":
                try:
                    exp_clean = str(exp_val).strip().split("T")[0]
                    if "-" in exp_clean:
                        parts = exp_clean.split("-")
                        if len(parts) >= 2:
                            exp_val = f"{parts[0]}/{parts[1]}"
                except Exception:
                    pass

            ret_cost = it.get("return_cost")
            if ret_cost is None:
                ret_cost = round((ret_amt / ret_qty), 2) if ret_qty > 0 else 0.0
            else:
                try:
                    ret_cost = round(float(ret_cost), 2)
                except Exception:
                    ret_cost = 0.0

            billed_qty = it.get("billed_qty")
            if billed_qty is None:
                billed_qty = ret_qty

            items.append({
                "item_id": iid,
                "item_name": name,
                "batch_number": batch,
                "billed_qty": billed_qty,
                "return_qty": ret_qty,
                "re_qty": ret_qty,
                "return_cost": ret_cost,
                "re_cost": ret_cost,
                "expiry_date": exp_val or "—",
                "return_amount": round(ret_amt, 2),
                "amount": round(ret_amt, 2),
            })

        client.close()

        total_amount = float(sr.return_amount or 0)

        data = {
            "hospital_name": "SHANMUGA HOSPITAL LIMITED",
            "hospital_address": "51/24.Saradha College Road, Salem - 636007,",
            "hospital_phone": "04272706666",
            "return_bill_no": sr.return_bill_no,
            "bill_no": sr.bill_no,
            "uhid": sr.uhid,
            "op_number": sr.uhid,
            "ip_number": ip_number,
            "patient_name": patient_name,
            "return_bill_date": sr.return_bill_date.isoformat() if sr.return_bill_date else "",
            "formatted_datetime": formatted_datetime,
            "pharmacist_name": user_name,
            "created_by": user_name,
            "bill_type": bill_type_int,
            "bill_type_name": bill_type_name,
            "payment_type": sr.PaymentType,
            "mode": "Cash Return" if sr.PaymentType == "Cash" else "IP Credit",
            "total_amount": total_amount,
            "refund_amount": f"{total_amount:.2f}",
            "items": items,
        }

        return Response({
            "status": "success",
            "data": data
        })

    except Exception as e:
        traceback.print_exc()
        return Response({
            "status": "error",
            "message": str(e)
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
