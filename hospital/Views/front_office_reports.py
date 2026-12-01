from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework import status
from pymongo import MongoClient
import os
import json
from datetime import datetime, timedelta
from pyauth.auth import HasRoleAndDataPermission
from bson import Decimal128, ObjectId

_mongo_client = None

def get_mongo_client():
    global _mongo_client
    if _mongo_client is None:
        _mongo_client = MongoClient(os.getenv('GLOBAL_DB_HOST'))
    return _mongo_client

def serialize_doc(doc):
    if isinstance(doc, dict):
        return {k: serialize_doc(v) for k, v in doc.items()}
    elif isinstance(doc, list):
        return [serialize_doc(i) for i in doc]
    elif isinstance(doc, Decimal128):
        try:
            return float(doc.to_decimal())
        except Exception:
            return float(str(doc))
    elif isinstance(doc, ObjectId):
        return str(doc)
    elif isinstance(doc, datetime):
        return doc.isoformat()
    return doc

def _safe_num(val):
    if val is None:
        return 0.0
    if isinstance(val, Decimal128):
        try:
            return float(val.to_decimal())
        except Exception:
            return float(str(val))
    try:
        return float(val)
    except Exception:
        return 0.0


def _to_ist_dt(val):
    """Parse datetime or ISO/date string to naive IST datetime."""
    if not val:
        return None
    if isinstance(val, datetime):
        if val.tzinfo is not None:
            return (val.replace(tzinfo=None) + timedelta(hours=5, minutes=30)) if val.utcoffset().total_seconds() == 0 else val.replace(tzinfo=None)
        return val
    s = str(val).strip()
    if not s:
        return None
    for fmt in (
        "%Y-%m-%dT%H:%M:%S.%fZ",
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
        "%d-%m-%Y",
        "%d/%m/%Y",
    ):
        try:
            dt = datetime.strptime(s[:len(fmt) + (3 if ".%f" in fmt else 0)], fmt)
            if s.endswith("Z"):
                dt = dt + timedelta(hours=5, minutes=30)
            return dt
        except Exception:
            pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = (dt.astimezone().replace(tzinfo=None))
        return dt
    except Exception:
        return None


def _extract_payment_split(doc, total_amt):
    """
    Classify a bill's payment into (payment_mode_label, cash_amount, credit_amount).
    'Credit' includes Card, UPI, Cheque, NEFT, Insurance, Corporate Credit, etc.
    """
    raw_pd = doc.get("payment_details") or doc.get("paymentDetails")
    if isinstance(raw_pd, str):
        try:
            raw_pd = json.loads(raw_pd)
        except Exception:
            raw_pd = None

    mode_str = str(
        doc.get("payment_mode")
        or doc.get("paymentMode")
        or (raw_pd.get("method") if isinstance(raw_pd, dict) else "")
        or (raw_pd.get("paymentMode") if isinstance(raw_pd, dict) else "")
        or ""
    ).strip()

    # Check if customer is Insurance / Credit
    cust_type = str(doc.get("customer_type") or doc.get("customerType") or "").strip().lower()
    if cust_type in ("insurance", "credit", "corporate", "tpa") and not mode_str:
        return "Credit / Insurance", 0.0, round(total_amt, 2)

    # Check multiple payment breakdown if dict/list
    if isinstance(raw_pd, dict):
        cash_val = _safe_num(raw_pd.get("cash") or raw_pd.get("Cash"))
        non_cash_val = sum(
            _safe_num(raw_pd.get(k))
            for k in ("card", "Card", "upi", "UPI", "cheque", "Cheque", "neft", "NEFT", "online", "Online", "credit", "Credit")
        )
        if cash_val > 0 or non_cash_val > 0:
            label = "Multiple" if (cash_val > 0 and non_cash_val > 0) else ("Cash" if cash_val > 0 else (mode_str or "Credit/Card/UPI"))
            return label, round(cash_val, 2), round(non_cash_val, 2)

    ml = mode_str.lower()
    if not ml or ml == "cash":
        return (mode_str or "Cash"), round(total_amt, 2), 0.0
    return mode_str, 0.0, round(total_amt, 2)


def _date_range_or(field_names, start_date, end_date, start_str, end_str):
    clauses = []
    for f in field_names:
        clauses.append({f: {"$gte": start_date, "$lte": end_date}})
        clauses.append({f: {"$gte": start_date.isoformat(), "$lte": end_date.isoformat()}})
        clauses.append({f: {"$gte": start_str, "$lte": end_str + " 23:59:59"}})
    return {"$or": clauses}

def get_doctor_mapping():
    try:
        client = get_mongo_client()
        diagnostics_collection = client['Global']['backend_diagnostics_profile']
        doctor_query = {
            "$or": [
                {"designation": "DESIG094"},
                {"primaryRole": "SD-R-DOC"},
                {"additionalRoles": "SD-R-DOC"},
                {"employeeName": {"$regex": r"^\s*Dr", "$options": "i"}}
            ]
        }
        doctors = list(diagnostics_collection.find(
            doctor_query,
            {"employeeId": 1, "employeeName": 1, "_id": 0}
        ))
        return {str(d['employeeId']): d['employeeName'] for d in doctors if d.get('employeeId')}
    except Exception:
        return {}

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def front_office_report_view(request):
    """
    Get various front office reports based on report_type.
    """
    try:
        report_type = request.GET.get('report_type')
        start_date_str = request.GET.get('start_date')
        end_date_str = request.GET.get('end_date')
        doctor_name = request.GET.get('doctor_name', 'all')
        
        auth_data = getattr(request, 'data', {}) if request.method != 'GET' else {}
        hospital_code = (
            auth_data.get('auth-hospital-code') or 
            request.headers.get('Hospital-Code') or 
            request.GET.get('hospital_code') or 
            'SH001'
        )
        branch_code = (
            auth_data.get('auth-branch-code') or 
            request.headers.get('Branch-Code') or 
            request.GET.get('branch_code') or 
            'SHB001'
        )

        if not start_date_str or not end_date_str:
            return Response({"error": "start_date and end_date are required"}, status=400)
        
        try:
            start_date = datetime.strptime(start_date_str, '%Y-%m-%d')
            end_date = datetime.strptime(end_date_str, '%Y-%m-%d').replace(hour=23, minute=59, second=59)
        except ValueError:
            return Response({"error": "Invalid date format. Use YYYY-MM-DD"}, status=400)

        client = get_mongo_client()
        db = client['HMS']
        doctor_map = get_doctor_mapping()
        def resolve_doc_name(val):
            if not val: return val
            return doctor_map.get(str(val).strip(), str(val).strip())

        results = []

        if report_type == 'op_patients':
            visit_type_filter = request.GET.get('visit_type', 'all').lower()  # 'all', 'new', 'renew'

            # 1. Fetch OP Bills in range
            bill_query = {
                "hospital_code": {"$in": [hospital_code, None, "system"]},
                "branch_code": branch_code,
                "$or": [
                    {"billed_date": {"$gte": start_date, "$lte": end_date}},
                    {"billed_date": {"$gte": start_date.isoformat(), "$lte": end_date.isoformat()}},
                    {"created_date": {"$gte": start_date, "$lte": end_date}}
                ]
            }
            bills = list(db['hospital_billing'].find(bill_query).sort("billed_date", -1))
            b_uhids = [b.get('uhid') for b in bills if b.get('uhid')]

            # 2. Fetch new registrations in range
            pt_query = {
                "hospital_code": {"$in": [hospital_code, None, "system"]},
                "branch_code": branch_code,
                "$or": [
                    {"created_date": {"$gte": start_date, "$lte": end_date}},
                    {"created_date": {"$gte": start_date.isoformat(), "$lte": end_date.isoformat()}},
                    {"registration_date": {"$gte": start_date_str, "$lte": end_date_str}}
                ]
            }
            new_patients_list = list(db['hospital_patient'].find(pt_query))
            new_uhid_set = set([p.get('uhid') for p in new_patients_list if p.get('uhid')])

            all_uhids = list(set(b_uhids + list(new_uhid_set)))
            patients_map = {p['uhid']: p for p in db['hospital_patient'].find({"uhid": {"$in": all_uhids}})}

            seen_bills = set()
            for b in bills:
                u = b.get('uhid')
                pt = patients_map.get(u, {})
                bd = b.get('billed_date') or b.get('created_date')
                cd = pt.get('created_date') or pt.get('registration_date')

                is_new = False
                if u in new_uhid_set:
                    is_new = True
                elif cd and bd:
                    if isinstance(cd, datetime) and isinstance(bd, datetime):
                        is_new = (cd.date() == bd.date())
                    elif isinstance(cd, str) and isinstance(bd, datetime):
                        is_new = cd.startswith(bd.strftime("%Y-%m-%d"))
                    elif _safe_num(b.get('registration_fee')) > 0:
                        is_new = True
                elif _safe_num(b.get('registration_fee')) > 0:
                    is_new = True

                reg_type = "NEW" if is_new else "RENEW"

                if visit_type_filter == 'new' and not is_new:
                    continue
                if visit_type_filter == 'renew' and is_new:
                    continue

                doc_val = b.get('doctor_id') or pt.get('doctorName')
                doc_name_resolved = resolve_doc_name(doc_val)

                if doctor_name and doctor_name.lower() != 'all':
                    if (doc_name_resolved or "").strip().lower() != doctor_name.strip().lower():
                        continue

                p_name = f"{pt.get('salutation', '')} {pt.get('firstName', '')} {pt.get('lastName', '')}".strip() or pt.get('name') or "N/A"
                results.append({
                    "uhid": u,
                    "bill_number": b.get('bill_number') or '-',
                    "patient_name": p_name,
                    "age": pt.get('age') or '-',
                    "gender": pt.get('gender') or '-',
                    "mobilePhone": pt.get('mobilePhone') or '-',
                    "created_date": bd,
                    "reg_type": reg_type,
                    "is_new": is_new,
                    "registration_fee": _safe_num(b.get('registration_fee')),
                    "consulting_fee": _safe_num(b.get('consulting_fee')),
                    "total_fees": _safe_num(b.get('total_fees')),
                    "referredBy": pt.get('referredBy') or 'Direct',
                    "doctorName": doc_name_resolved or 'N/A'
                })
                if u: seen_bills.add(u)

            # Append new patients who haven't billed yet
            if visit_type_filter != 'renew':
                for p in new_patients_list:
                    u = p.get('uhid')
                    if u and u in seen_bills:
                        continue
                    doc_val = p.get('doctorName')
                    doc_name_resolved = resolve_doc_name(doc_val)
                    if doctor_name and doctor_name.lower() != 'all':
                        if (doc_name_resolved or "").strip().lower() != doctor_name.strip().lower():
                            continue
                    p_name = f"{p.get('salutation', '')} {p.get('firstName', '')} {p.get('lastName', '')}".strip() or p.get('name') or "N/A"
                    results.append({
                        "uhid": u,
                        "bill_number": "-",
                        "patient_name": p_name,
                        "age": p.get('age') or '-',
                        "gender": p.get('gender') or '-',
                        "mobilePhone": p.get('mobilePhone') or '-',
                        "created_date": p.get('created_date') or p.get('registration_date'),
                        "reg_type": "NEW",
                        "is_new": True,
                        "registration_fee": 0.0,
                        "consulting_fee": 0.0,
                        "total_fees": 0.0,
                        "referredBy": p.get('referredBy') or 'Direct',
                        "doctorName": doc_name_resolved or 'N/A'
                    })

        elif report_type == 'referred_patients':
            visit_type_filter = request.GET.get('visit_type', 'all').lower()
            query = {
                "hospital_code": {"$in": [hospital_code, None, "system"]},
                "branch_code": branch_code,
                "$or": [
                    {"created_date": {"$gte": start_date, "$lte": end_date}},
                    {"created_date": {"$gte": start_date.isoformat(), "$lte": end_date.isoformat()}},
                    {"registration_date": {"$gte": start_date_str, "$lte": end_date_str}}
                ],
                "referredBy": {"$nin": [None, "", "null", "undefined", "-"]}
            }
            patients = list(db['hospital_patient'].find(query).sort("created_date", -1))
            for p in patients:
                resolved_doc = resolve_doc_name(p.get('doctorName'))
                p['doctorName'] = resolved_doc
                p['reg_type'] = "NEW"
                p['is_new'] = True
                if doctor_name and doctor_name.lower() != 'all':
                    if (resolved_doc or "").strip().lower() != doctor_name.strip().lower():
                        continue
                results.append(p)

        elif report_type == 'admission_register' or report_type == 'doctor_wise_admission':
            query = {
                "hospital_code": {"$in": [hospital_code, None, "system"]},
                "branch_code": branch_code,
                "$or": [
                    {"admissionDateTime": {"$gte": start_date, "$lte": end_date}},
                    {"admissionDateTime": {"$gte": start_date.isoformat(), "$lte": end_date.isoformat()}}
                ]
            }
            if doctor_name and doctor_name.lower() != 'all':
                doc_id = next((k for k, v in doctor_map.items() if v.lower() == doctor_name.lower()), None)
                if doc_id:
                    query["$or"] = [{"admittingDoctor": doctor_name}, {"admittingDoctor": doc_id}]
                else:
                    query["admittingDoctor"] = doctor_name
                
            admissions = list(db['hospital_admission'].find(query).sort("admissionDateTime", -1))
            
            uhids = [a.get('uhid') for a in admissions if a.get('uhid')]
            patients = {p['uhid']: f"{p.get('firstName', '')} {p.get('lastName', '')}".strip() or p.get('name', '')
                        for p in db['hospital_patient'].find({"uhid": {"$in": uhids}})}
            
            for a in admissions:
                a['patient_name'] = patients.get(a.get('uhid')) or a.get('patientName') or 'Unknown'
                a['admittingDoctor'] = resolve_doc_name(a.get('admittingDoctor'))
                a['consultingDoctor'] = resolve_doc_name(a.get('consultingDoctor'))
                # Extract current active room if present
                active_room = None
                active_bed = None
                for rm in a.get('roomShitingDetails', []) or []:
                    if rm.get('is_roomActive'):
                        active_room = rm.get('newRoomNo')
                        active_bed = rm.get('newBedNo')
                if not active_room:
                    for rm in a.get('room_details', []) or []:
                        if rm.get('is_roomActive'):
                            active_room = rm.get('roomNo')
                            active_bed = rm.get('bedNo')
                if not active_room and a.get('room_details'):
                    first_rm = a['room_details'][0]
                    active_room = first_rm.get('roomNo')
                    active_bed = first_rm.get('bedNo')
                a['roomNo'] = active_room or '-'
                a['bedNo'] = active_bed or '-'
                results.append(a)

        elif report_type == 'discharge_register':
            # Query hospital_dischargebilling for accurate, comprehensive discharge registry
            billing_query = {
                "hospital_code": {"$in": [hospital_code, None, "system"]},
                "branch_code": branch_code,
                "$or": [
                    {"bill_date": {"$gte": start_date, "$lte": end_date}},
                    {"bill_date": {"$gte": start_date.isoformat(), "$lte": end_date.isoformat()}},
                    {"created_date": {"$gte": start_date, "$lte": end_date}}
                ],
                "is_cancelled": {"$ne": True}
            }
            discharge_bills = list(db['hospital_dischargebilling'].find(billing_query).sort("bill_date", -1))
            
            ip_numbers = [b.get('ip_number') or b.get('ipNumber') for b in discharge_bills if (b.get('ip_number') or b.get('ipNumber'))]
            uhids = [b.get('uhid') for b in discharge_bills if b.get('uhid')]
            
            admissions_map = {}
            if ip_numbers:
                for adm in db['hospital_admission'].find({"$or": [{"ipNumber": {"$in": ip_numbers}}, {"ip_number": {"$in": ip_numbers}}]}):
                    ip_k = adm.get("ipNumber") or adm.get("ip_number")
                    if ip_k:
                        admissions_map[ip_k] = adm
                        
            patients_map = {}
            if uhids:
                for pt in db['hospital_patient'].find({"uhid": {"$in": uhids}}):
                    p_name = f"{pt.get('salutation', '')} {pt.get('firstName', '')} {pt.get('lastName', '')}".strip() or pt.get("name", "")
                    patients_map[pt.get("uhid")] = {
                        "name": p_name,
                        "age": pt.get("age"),
                        "gender": pt.get("gender"),
                        "mobilePhone": pt.get("mobilePhone") or pt.get("mobile_phone") or pt.get("mobile")
                    }
            
            seen_ips = set()
            for b in discharge_bills:
                ip_num = b.get('ip_number') or b.get('ipNumber') or 'N/A'
                if ip_num != 'N/A' and ip_num in seen_ips:
                    continue
                if ip_num != 'N/A':
                    seen_ips.add(ip_num)
                    
                u_id = b.get('uhid')
                adm = admissions_map.get(ip_num, {})
                pt = patients_map.get(u_id, {})
                
                item_doc = (b.get('items', [{}])[0].get('doctor') if b.get('items') else None)
                doc_val = b.get('doctor') or adm.get('admittingDoctor') or adm.get('consultingDoctor') or item_doc or 'Hospital Service'
                doc_name_resolved = resolve_doc_name(doc_val)
                
                if doctor_name and doctor_name.lower() != 'all':
                    if (doc_name_resolved or "").strip().lower() != doctor_name.strip().lower():
                        continue

                mob = pt.get("mobilePhone") or adm.get("mobileNumber") or adm.get("mobile") or adm.get("contactNumber") or b.get("mobile") or '-'
                        
                results.append({
                    "ipNo": ip_num,
                    "uhid": u_id,
                    "patient_name": pt.get("name") or adm.get("patientName") or "Patient",
                    "age": pt.get("age") or adm.get("age") or '-',
                    "gender": pt.get("gender") or adm.get("gender") or '-',
                    "mobile": mob,
                    "admission_date": adm.get("admissionDateTime") or b.get("doa"),
                    "dod": b.get("bill_date") or b.get("created_date"),
                    "admitting_doctor": doc_name_resolved,
                    "bill_no": b.get("bill_no"),
                    "net_amount": _safe_num(b.get("net_amount") or b.get("total_amount") or 0)
                })

        elif report_type == 'new_born_babies':
            query = {
                "hospital_code": {"$in": [hospital_code, None, "system"]},
                "branch_code": branch_code,
                "$or": [
                    {"created_date": {"$gte": start_date, "$lte": end_date}},
                    {"created_date": {"$gte": start_date.isoformat(), "$lte": end_date.isoformat()}},
                    {"registration_date": {"$gte": start_date_str, "$lte": end_date_str}}
                ],
                "mothers_uhid_no": {"$nin": [None, "", "null", "undefined", "-"]}
            }
            babies = list(db['hospital_patient'].find(query).sort("created_date", -1))
            for b in babies:
                b['pediatrician_responsible'] = resolve_doc_name(b.get('pediatrician_responsible'))
                results.append(b)

        elif report_type == 'doctor_wise_ip_collection':
            query = {
                "hospital_code": {"$in": [hospital_code, None, "system"]},
                "branch_code": branch_code,
                "$or": [
                    {"bill_date": {"$gte": start_date, "$lte": end_date}},
                    {"bill_date": {"$gte": start_date.isoformat(), "$lte": end_date.isoformat()}},
                    {"created_date": {"$gte": start_date, "$lte": end_date}}
                ],
                "is_cancelled": {"$ne": True}
            }
            billings = list(db['hospital_dischargebilling'].find(query))
            
            # Preload admissions map for fallback doctor resolution
            ip_numbers = [b.get('ip_number') or b.get('ipNumber') for b in billings if (b.get('ip_number') or b.get('ipNumber'))]
            admissions_map = {}
            if ip_numbers:
                for adm in db['hospital_admission'].find({"$or": [{"ipNumber": {"$in": ip_numbers}}, {"ip_number": {"$in": ip_numbers}}]}):
                    ip_k = adm.get("ipNumber") or adm.get("ip_number")
                    if ip_k:
                        admissions_map[ip_k] = adm

            doctor_stats = {}
            for bill in billings:
                ip_num = bill.get('ip_number') or bill.get('ipNumber')
                adm = admissions_map.get(ip_num, {})
                adm_doc = adm.get('admittingDoctor') or adm.get('consultingDoctor')

                items = bill.get('items', [])
                if items:
                    for item in items:
                        doc_val = item.get('doctor') or bill.get('doctor') or bill.get('admitting_doctor') or adm_doc
                        if not doc_val: 
                            doc_val = "Hospital Service"
                        
                        doc_name_resolved = resolve_doc_name(doc_val)
                        
                        if doctor_name and doctor_name.lower() != 'all' and doc_name_resolved.lower() != doctor_name.lower():
                            continue
                            
                        if doc_name_resolved not in doctor_stats:
                            doctor_stats[doc_name_resolved] = {
                                "doctor_name": doc_name_resolved,
                                "total_collection": 0.0,
                                "bill_count": 0,
                                "patients": set()
                            }
                        
                        doctor_stats[doc_name_resolved]["total_collection"] += _safe_num(item.get('amount', 0) or item.get('rate', 0))
                        doctor_stats[doc_name_resolved]["bill_count"] += 1
                        if bill.get('uhid'):
                            doctor_stats[doc_name_resolved]["patients"].add(bill.get('uhid'))
                else:
                    doc_val = bill.get('doctor') or bill.get('admitting_doctor') or adm_doc or "Hospital Service"
                    doc_name_resolved = resolve_doc_name(doc_val)
                    if doctor_name and doctor_name.lower() != 'all' and doc_name_resolved.lower() != doctor_name.lower():
                        continue
                    if doc_name_resolved not in doctor_stats:
                        doctor_stats[doc_name_resolved] = {
                            "doctor_name": doc_name_resolved,
                            "total_collection": 0.0,
                            "bill_count": 0,
                            "patients": set()
                        }
                    doctor_stats[doc_name_resolved]["total_collection"] += _safe_num(bill.get('net_amount', 0) or bill.get('total_amount', 0))
                    doctor_stats[doc_name_resolved]["bill_count"] += 1
                    if bill.get('uhid'):
                        doctor_stats[doc_name_resolved]["patients"].add(bill.get('uhid'))
            
            for doc in doctor_stats:
                doctor_stats[doc]["patient_count"] = len(doctor_stats[doc]["patients"])
                del doctor_stats[doc]["patients"]
                results.append(doctor_stats[doc])
                
            results.sort(key=lambda x: x.get("total_collection", 0), reverse=True)

        elif report_type == 'daily_investigation_count':
            dept_filter = str(request.GET.get('dept_type', 'all') or 'all').strip().upper()
            inv_query = {
                "hospital_code": {"$in": [hospital_code, None, "system"]},
                "branch_code": {"$in": [branch_code, None, "system"]},
                "is_cancelled": {"$ne": True},
                "is_active": {"$ne": False},
                **_date_range_or(["investBillDate", "created_date"], start_date, end_date, start_date_str, end_date_str),
            }
            inv_docs = list(db['hospital_investbilling'].find(inv_query))

            daily_map = {}
            for doc in inv_docs:
                dt_obj = _to_ist_dt(doc.get("investBillDate") or doc.get("created_date"))
                if not dt_obj or dt_obj < start_date or dt_obj > end_date:
                    continue
                day_key = dt_obj.strftime("%Y-%m-%d")

                w_type = str(doc.get("ward_request_type") or doc.get("bill_type") or doc.get("billType") or "").strip().upper()
                raw_items = doc.get("item", [])
                if isinstance(raw_items, str):
                    try:
                        raw_items = json.loads(raw_items)
                    except Exception:
                        raw_items = []
                if not isinstance(raw_items, list):
                    raw_items = []

                active_items = [it for it in raw_items if isinstance(it, dict) and not it.get("cancelled")]
                item_count = len(active_items) if active_items else 1

                is_lab = "LAB" in w_type
                is_rad = any(k in w_type for k in ("RAD", "SCAN", "XRAY", "X-RAY", "CT", "MRI", "USG"))
                if dept_filter != "ALL":
                    if dept_filter == "LAB" and not is_lab:
                        continue
                    if dept_filter == "RADIOLOGY" and not is_rad:
                        continue
                    if dept_filter == "OTHER" and (is_lab or is_rad):
                        continue

                amt = _safe_num(doc.get("finalPrice") if doc.get("finalPrice") is not None else (doc.get("net_amount") or doc.get("total") or 0))
                _, cash_amt, credit_amt = _extract_payment_split(doc, amt)

                if day_key not in daily_map:
                    daily_map[day_key] = {
                        "date": day_key,
                        "bill_count": 0,
                        "test_count": 0,
                        "lab_count": 0,
                        "radiology_count": 0,
                        "other_count": 0,
                        "cash_amount": 0.0,
                        "credit_amount": 0.0,
                        "total_amount": 0.0,
                    }
                row = daily_map[day_key]
                row["bill_count"] += 1
                row["test_count"] += item_count
                if is_lab:
                    row["lab_count"] += item_count
                elif is_rad:
                    row["radiology_count"] += item_count
                else:
                    row["other_count"] += item_count
                row["cash_amount"] = round(row["cash_amount"] + cash_amt, 2)
                row["credit_amount"] = round(row["credit_amount"] + credit_amt, 2)
                row["total_amount"] = round(row["total_amount"] + amt, 2)

            results = sorted(daily_map.values(), key=lambda x: x["date"], reverse=True)

        elif report_type == 'cash_and_credit_records':
            stream_filter = str(request.GET.get('stream', 'all') or 'all').strip().lower()
            mode_filter = str(request.GET.get('payment_mode', 'all') or 'all').strip().lower()

            records = []
            uhids = set()

            # 1. OP Registration (hospital_billing)
            if stream_filter in ('all', 'op_reg'):
                op_q = {
                    "hospital_code": {"$in": [hospital_code, None, "system"]},
                    "branch_code": {"$in": [branch_code, None, "system"]},
                    "is_cancelled": {"$ne": True},
                    **_date_range_or(["billed_date", "created_date"], start_date, end_date, start_date_str, end_date_str),
                }
                for b in db['hospital_billing'].find(op_q):
                    amt = _safe_num(b.get("total_fees") or b.get("net_amount") or (
                        _safe_num(b.get("registration_fee")) + _safe_num(b.get("consulting_fee"))
                    ))
                    mode_lbl, cash_amt, credit_amt = _extract_payment_split(b, amt)
                    dt_obj = _to_ist_dt(b.get("billed_date") or b.get("created_date"))
                    u = str(b.get("uhid") or "").strip()
                    if u: uhids.add(u)
                    records.append({
                        "date": dt_obj.strftime("%Y-%m-%d %H:%M") if dt_obj else "",
                        "bill_no": b.get("bill_number") or b.get("bill_no") or "-",
                        "stream": "OP Registration",
                        "uhid": u,
                        "patient_name": b.get("patient_name") or "",
                        "payment_mode": mode_lbl,
                        "cash_amount": cash_amt,
                        "credit_amount": credit_amt,
                        "total_amount": round(amt, 2),
                        "cashier": str(b.get("created_by") or b.get("billed_by") or "-"),
                    })

            # 2. Investigation Billing (hospital_investbilling)
            if stream_filter in ('all', 'investigation'):
                inv_q = {
                    "hospital_code": {"$in": [hospital_code, None, "system"]},
                    "branch_code": {"$in": [branch_code, None, "system"]},
                    "is_cancelled": {"$ne": True},
                    "is_active": {"$ne": False},
                    **_date_range_or(["investBillDate", "created_date"], start_date, end_date, start_date_str, end_date_str),
                }
                for b in db['hospital_investbilling'].find(inv_q):
                    amt = _safe_num(b.get("finalPrice") if b.get("finalPrice") is not None else (b.get("net_amount") or b.get("total") or 0))
                    mode_lbl, cash_amt, credit_amt = _extract_payment_split(b, amt)
                    dt_obj = _to_ist_dt(b.get("investBillDate") or b.get("created_date"))
                    u = str(b.get("uhid") or "").strip()
                    if u: uhids.add(u)
                    records.append({
                        "date": dt_obj.strftime("%Y-%m-%d %H:%M") if dt_obj else "",
                        "bill_no": b.get("investBillNo") or "-",
                        "stream": "Investigation",
                        "uhid": u,
                        "patient_name": b.get("patientName") or b.get("patient_name") or "",
                        "payment_mode": mode_lbl,
                        "cash_amount": cash_amt,
                        "credit_amount": credit_amt,
                        "total_amount": round(amt, 2),
                        "cashier": str(b.get("created_by") or "-"),
                    })

            # 3. OP Pharmacy (hospital_pharmacybilling)
            if stream_filter in ('all', 'op_pharmacy'):
                ph_q = {
                    "is_deleted": {"$ne": True},
                    "$and": [
                        _date_range_or(["bill_date", "created_date"], start_date, end_date, start_date_str, end_date_str),
                        {"$or": [
                            {"outlet_code": "OLET002"},
                            {"outlet_code": {"$exists": False}},
                            {"outlet_code": None},
                            {"inpatient_number": {"$in": [None, "", "OP"]}},
                        ]},
                    ],
                }
                for b in db['hospital_pharmacybilling'].find(ph_q):
                    amt = _safe_num(b.get("netAmount") or b.get("net_amount") or b.get("totalAmount") or b.get("total_amount") or 0)
                    mode_lbl, cash_amt, credit_amt = _extract_payment_split(b, amt)
                    dt_obj = _to_ist_dt(b.get("bill_date") or b.get("created_date"))
                    u = str(b.get("uhid") or "").strip()
                    if u: uhids.add(u)
                    records.append({
                        "date": dt_obj.strftime("%Y-%m-%d %H:%M") if dt_obj else "",
                        "bill_no": b.get("Bill_no") or b.get("bill_no") or b.get("billNumber") or "-",
                        "stream": "OP Pharmacy",
                        "uhid": u,
                        "patient_name": b.get("patient_name") or b.get("patientName") or "",
                        "payment_mode": mode_lbl,
                        "cash_amount": cash_amt,
                        "credit_amount": credit_amt,
                        "total_amount": round(amt, 2),
                        "cashier": str(b.get("created_by") or b.get("billed_by") or "-"),
                    })

            # 4. Discharge Billing (hospital_dischargebilling)
            if stream_filter in ('all', 'discharge'):
                dis_q = {
                    "hospital_code": {"$in": [hospital_code, None, "system"]},
                    "branch_code": {"$in": [branch_code, None, "system"]},
                    "is_cancelled": {"$ne": True},
                    **_date_range_or(["bill_date", "created_date"], start_date, end_date, start_date_str, end_date_str),
                }
                for b in db['hospital_dischargebilling'].find(dis_q):
                    amt = _safe_num(b.get("net_amount") or b.get("total_amount") or 0)
                    mode_lbl, cash_amt, credit_amt = _extract_payment_split(b, amt)
                    dt_obj = _to_ist_dt(b.get("bill_date") or b.get("created_date"))
                    u = str(b.get("uhid") or "").strip()
                    if u: uhids.add(u)
                    records.append({
                        "date": dt_obj.strftime("%Y-%m-%d %H:%M") if dt_obj else "",
                        "bill_no": b.get("bill_no") or b.get("billNumber") or "-",
                        "stream": "Discharge",
                        "uhid": u,
                        "patient_name": b.get("patient_name") or "",
                        "payment_mode": mode_lbl,
                        "cash_amount": cash_amt,
                        "credit_amount": credit_amt,
                        "total_amount": round(amt, 2),
                        "cashier": str(b.get("created_by") or "-"),
                    })

            # Batch-resolve missing patient names
            if uhids:
                pt_map = {}
                for p in db['hospital_patient'].find({"uhid": {"$in": list(uhids)}}, {"uhid": 1, "firstName": 1, "lastName": 1}):
                    pt_map[str(p.get("uhid") or "").strip()] = f"{p.get('firstName') or ''} {p.get('lastName') or ''}".strip()
                for r in records:
                    if not r["patient_name"] and r["uhid"]:
                        r["patient_name"] = pt_map.get(r["uhid"], "N/A")

            # Filter by payment_mode ('all', 'cash', 'credit')
            if mode_filter == 'cash':
                records = [r for r in records if r["cash_amount"] > 0]
            elif mode_filter == 'credit':
                records = [r for r in records if r["credit_amount"] > 0]

            records.sort(key=lambda x: x.get("date", ""), reverse=True)
            results = records

        elif report_type == 'op_pharmacy_bills':
            mode_filter = str(request.GET.get('payment_mode', 'all') or 'all').strip().lower()
            ph_q = {
                "is_deleted": {"$ne": True},
                "$and": [
                    _date_range_or(["bill_date", "created_date"], start_date, end_date, start_date_str, end_date_str),
                    {"$or": [
                        {"outlet_code": "OLET002"},
                        {"outlet_code": {"$exists": False}},
                        {"outlet_code": None},
                        {"inpatient_number": {"$in": [None, "", "OP"]}},
                    ]},
                ],
            }
            raw_ph = list(db['hospital_pharmacybilling'].find(ph_q))
            uhids = list({str(b.get("uhid") or "").strip() for b in raw_ph if b.get("uhid")})
            pt_map = {}
            if uhids:
                for p in db['hospital_patient'].find({"uhid": {"$in": uhids}}, {"uhid": 1, "firstName": 1, "lastName": 1, "mobilePhone": 1}):
                    uk = str(p.get("uhid") or "").strip()
                    pt_map[uk] = {
                        "name": f"{p.get('firstName') or ''} {p.get('lastName') or ''}".strip(),
                        "mobile": str(p.get("mobilePhone") or ""),
                    }

            for b in raw_ph:
                dt_obj = _to_ist_dt(b.get("bill_date") or b.get("created_date"))
                u = str(b.get("uhid") or "").strip()
                pt = pt_map.get(u, {})
                net_amt = _safe_num(b.get("netAmount") or b.get("net_amount") or b.get("totalAmount") or b.get("total_amount") or 0)
                gross_amt = _safe_num(b.get("totalAmount") or b.get("total_amount") or net_amt)
                disc_amt = _safe_num(b.get("discountAmount") or b.get("discount_amount") or b.get("overall_discount") or 0)
                tax_amt = _safe_num(b.get("totalTax") or b.get("tax_amount") or b.get("gst_amount") or 0)
                mode_lbl, cash_amt, credit_amt = _extract_payment_split(b, net_amt)

                if mode_filter == 'cash' and cash_amt <= 0:
                    continue
                if mode_filter == 'credit' and credit_amt <= 0:
                    continue

                results.append({
                    "bill_no": b.get("Bill_no") or b.get("bill_no") or b.get("billNumber") or "-",
                    "bill_date": dt_obj.strftime("%Y-%m-%d %H:%M") if dt_obj else "",
                    "uhid": u or "-",
                    "patient_name": b.get("patient_name") or b.get("patientName") or pt.get("name") or "Walk-in / N/A",
                    "mobile": pt.get("mobile") or str(b.get("mobilePhone") or "-"),
                    "doctor_name": resolve_doc_name(b.get("doctor_id") or b.get("doctorName") or b.get("doctor") or "-"),
                    "payment_mode": mode_lbl,
                    "cash_amount": cash_amt,
                    "credit_amount": credit_amt,
                    "gross_amount": round(gross_amt, 2),
                    "discount_amount": round(disc_amt, 2),
                    "tax_amount": round(tax_amt, 2),
                    "net_amount": round(net_amt, 2),
                    "billing_status": b.get("billing_status") or b.get("status") or "Paid",
                    "cashier": str(b.get("created_by") or b.get("billed_by") or "-"),
                })

            results.sort(key=lambda x: x.get("bill_date", ""), reverse=True)

        elif report_type == 'summary':
            # Fast summary KPIs for Front Office Dashboard
            bill_q = {
                "hospital_code": {"$in": [hospital_code, None, "system"]},
                "branch_code": branch_code,
                "$or": [
                    {"billed_date": {"$gte": start_date, "$lte": end_date}},
                    {"created_date": {"$gte": start_date, "$lte": end_date}}
                ]
            }
            total_bills = db['hospital_billing'].count_documents(bill_q)

            q_pt = {
                "hospital_code": {"$in": [hospital_code, None, "system"]},
                "branch_code": branch_code,
                "$or": [
                    {"created_date": {"$gte": start_date, "$lte": end_date}},
                    {"created_date": {"$gte": start_date.isoformat(), "$lte": end_date.isoformat()}},
                    {"registration_date": {"$gte": start_date_str, "$lte": end_date_str}}
                ]
            }
            total_new_pt = db['hospital_patient'].count_documents(q_pt)
            total_renew_pt = max(0, total_bills - total_new_pt)
            total_op_all = total_new_pt + total_renew_pt

            q_ref = dict(q_pt)
            q_ref["referredBy"] = {"$nin": [None, "", "null", "undefined", "-"]}
            total_ref = db['hospital_patient'].count_documents(q_ref)

            q_nb = dict(q_pt)
            q_nb["mothers_uhid_no"] = {"$nin": [None, "", "null", "undefined", "-"]}
            total_nb = db['hospital_patient'].count_documents(q_nb)

            q_adm = {
                "hospital_code": {"$in": [hospital_code, None, "system"]},
                "branch_code": branch_code,
                "$or": [
                    {"admissionDateTime": {"$gte": start_date, "$lte": end_date}},
                    {"admissionDateTime": {"$gte": start_date.isoformat(), "$lte": end_date.isoformat()}}
                ]
            }
            total_adm = db['hospital_admission'].count_documents(q_adm)

            q_dis = {
                "hospital_code": {"$in": [hospital_code, None, "system"]},
                "branch_code": branch_code,
                "$or": [
                    {"bill_date": {"$gte": start_date, "$lte": end_date}},
                    {"created_date": {"$gte": start_date, "$lte": end_date}}
                ],
                "is_cancelled": {"$ne": True}
            }
            total_dis = db['hospital_dischargebilling'].count_documents(q_dis)

            dis_bills = list(db['hospital_dischargebilling'].find(q_dis, {"net_amount": 1, "total_amount": 1}))
            total_ip_rev = sum([_safe_num(b.get("net_amount") or b.get("total_amount") or 0) for b in dis_bills])

            # Investigation count
            q_inv = {
                "hospital_code": {"$in": [hospital_code, None, "system"]},
                "branch_code": {"$in": [branch_code, None, "system"]},
                "is_cancelled": {"$ne": True},
                "is_active": {"$ne": False},
                **_date_range_or(["investBillDate", "created_date"], start_date, end_date, start_date_str, end_date_str),
            }
            inv_docs = list(db['hospital_investbilling'].find(q_inv, {"finalPrice": 1, "net_amount": 1, "total": 1, "payment_mode": 1, "payment_details": 1, "customer_type": 1}))
            total_investigations = len(inv_docs)

            # OP Pharmacy bills count & revenue
            q_ph = {
                "is_deleted": {"$ne": True},
                "$and": [
                    _date_range_or(["bill_date", "created_date"], start_date, end_date, start_date_str, end_date_str),
                    {"$or": [
                        {"outlet_code": "OLET002"},
                        {"outlet_code": {"$exists": False}},
                        {"outlet_code": None},
                        {"inpatient_number": {"$in": [None, "", "OP"]}},
                    ]},
                ],
            }
            ph_docs = list(db['hospital_pharmacybilling'].find(q_ph, {"netAmount": 1, "net_amount": 1, "totalAmount": 1, "total_amount": 1, "payment_mode": 1, "payment_details": 1, "customer_type": 1}))
            total_op_pharmacy_bills = len(ph_docs)

            total_cash_collection = 0.0
            total_credit_collection = 0.0
            for d in inv_docs:
                a = _safe_num(d.get("finalPrice") if d.get("finalPrice") is not None else (d.get("net_amount") or d.get("total") or 0))
                _, c_amt, cr_amt = _extract_payment_split(d, a)
                total_cash_collection += c_amt
                total_credit_collection += cr_amt
            for d in ph_docs:
                a = _safe_num(d.get("netAmount") or d.get("net_amount") or d.get("totalAmount") or d.get("total_amount") or 0)
                _, c_amt, cr_amt = _extract_payment_split(d, a)
                total_cash_collection += c_amt
                total_credit_collection += cr_amt

            summary_data = {
                "total_op": total_op_all,
                "total_new_op": total_new_pt,
                "total_renew_op": total_renew_pt,
                "total_referred": total_ref,
                "total_newborns": total_nb,
                "total_admissions": total_adm,
                "total_discharges": total_dis,
                "total_ip_collection": round(total_ip_rev, 2),
                "total_investigations": total_investigations,
                "total_op_pharmacy_bills": total_op_pharmacy_bills,
                "total_cash_collection": round(total_cash_collection, 2),
                "total_credit_collection": round(total_credit_collection, 2),
            }
            return Response(serialize_doc(summary_data), status=200)

        return Response(serialize_doc(results), status=200)

    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"error": str(e)}, status=500)
