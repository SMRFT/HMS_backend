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


def _resolve_patient_type(doc=None, fallback_doc=None, extra_doc=None, company_map=None):
    """Return 'Cash' or 'Credit (Company Name)' / 'Credit'."""
    docs = [d for d in (doc, fallback_doc, extra_doc) if isinstance(d, dict)]
    cust_type = ""
    comp_name = ""
    comp_code = ""
    is_ins = False
    for d in docs:
        if not cust_type:
            ct = str(d.get("customer_type") or d.get("patient_type") or "").strip()
            if ct:
                cust_type = ct
        if not comp_name:
            cn = str(
                d.get("insurance_company")
                or d.get("company_name")
                or d.get("scheme")
                or d.get("credit_type")
                or ""
            ).strip()
            if cn:
                comp_name = cn
        if not comp_code:
            cc = str(d.get("company_code") or "").strip()
            if cc:
                comp_code = cc
        if d.get("is_insurance_bill"):
            is_ins = True

    if not comp_name and comp_code and company_map:
        comp_name = company_map.get(comp_code, "")

    ct_up = cust_type.upper()
    if comp_name or is_ins or ct_up in ("INSURANCE", "CREDIT", "CORPORATE", "TPA"):
        return f"Credit ({comp_name})" if comp_name else "Credit"
    if cust_type and ct_up not in ("CASH", "NONE", "NULL", "-"):
        return f"Cash ({cust_type})"
    return "Cash"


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
        g_db = client['Global']
        dept_map = {}
        try:
            for dp in g_db['backend_diagnostics_Departments'].find({}, {"department_code": 1, "department_name": 1, "_id": 0}):
                if dp.get("department_code") and dp.get("department_name"):
                    dept_map[str(dp["department_code"]).strip()] = str(dp["department_name"]).strip()
        except Exception:
            pass

        diagnostics_collection = g_db['backend_diagnostics_profile']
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
            {"employeeId": 1, "employeeName": 1, "department": 1, "_id": 0}
        ))
        name_map = {}
        dept_by_doc = {}
        for d in doctors:
            eid = str(d.get('employeeId') or '').strip()
            ename = str(d.get('employeeName') or '').strip()
            dcode = str(d.get('department') or '').strip()
            dname = dept_map.get(dcode, dcode)
            if eid:
                name_map[eid] = ename
                if dname:
                    dept_by_doc[eid] = dname
            if ename and dname:
                dept_by_doc[ename.lower()] = dname
        return name_map, dept_by_doc
    except Exception:
        return {}, {}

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
        doctor_map, doctor_dept_map = get_doctor_mapping()
        company_map = {}
        try:
            for comp in db['hospital_company'].find({}, {"company_code": 1, "company_name": 1, "_id": 0}):
                if comp.get("company_code") and comp.get("company_name"):
                    company_map[str(comp["company_code"]).strip()] = str(comp["company_name"]).strip()
        except Exception:
            pass
        room_cat_map = {}
        try:
            for rm in db['hospital_room'].find({}, {"room_number": 1, "room_category": 1, "nursing_station": 1, "_id": 0}):
                rnum = str(rm.get("room_number") or "").strip().upper()
                rcat = str(rm.get("room_category") or rm.get("nursing_station") or "").strip()
                if rnum and rcat:
                    room_cat_map[rnum] = rcat
        except Exception:
            pass

        def resolve_doc_name(val):
            if not val: return val
            return doctor_map.get(str(val).strip(), str(val).strip())

        def resolve_doc_dept(val, resolved_name=None):
            for cand in (val, resolved_name):
                if not cand:
                    continue
                s = str(cand).strip()
                if s in doctor_dept_map:
                    return doctor_dept_map[s]
                if s.lower() in doctor_dept_map:
                    return doctor_dept_map[s.lower()]
            return "-"

        def resolve_room_info(adm_doc):
            if not isinstance(adm_doc, dict):
                return "-", "-", "-"
            active_room = None
            active_bed = None
            active_cat = None
            for rm in adm_doc.get('roomShitingDetails', []) or []:
                if rm.get('is_roomActive'):
                    active_room = rm.get('newRoomNo') or rm.get('roomNo')
                    active_bed = rm.get('newBedNo') or rm.get('bedNo')
                    active_cat = rm.get('newRoomCategory') or rm.get('room_category')
            if not active_room:
                for rm in adm_doc.get('room_details', []) or []:
                    if rm.get('is_roomActive'):
                        active_room = rm.get('roomNo')
                        active_bed = rm.get('bedNo')
                        active_cat = rm.get('room_category')
            if not active_room and adm_doc.get('room_details'):
                first_rm = adm_doc['room_details'][0]
                active_room = first_rm.get('roomNo')
                active_bed = first_rm.get('bedNo')
                active_cat = first_rm.get('room_category')
            if not active_cat:
                active_cat = adm_doc.get('room_category') or adm_doc.get('roomCategory')
            if not active_cat and active_room:
                active_cat = room_cat_map.get(str(active_room).strip().upper())
            return (active_room or '-'), (active_bed or '-'), (active_cat or '-')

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
                    "doctorName": doc_name_resolved or 'N/A',
                    "patient_type": _resolve_patient_type(b, pt, company_map=company_map)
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
                        "doctorName": doc_name_resolved or 'N/A',
                        "patient_type": _resolve_patient_type(p, company_map=company_map)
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
            patients_info = {
                p['uhid']: p
                for p in db['hospital_patient'].find({"uhid": {"$in": uhids}})
            }
            
            for a in admissions:
                pt_doc = patients_info.get(a.get('uhid'), {})
                pt_name = f"{pt_doc.get('firstName', '')} {pt_doc.get('lastName', '')}".strip() or pt_doc.get('name', '')
                a['patient_name'] = pt_name or a.get('patientName') or 'Unknown'
                a['patient_type'] = _resolve_patient_type(a, pt_doc, company_map=company_map)
                raw_adm_doc = a.get('admittingDoctor')
                resolved_adm_doc = resolve_doc_name(raw_adm_doc)
                a['admittingDoctor'] = resolved_adm_doc
                a['consultingDoctor'] = resolve_doc_name(a.get('consultingDoctor'))
                a['doctor_department'] = resolve_doc_dept(raw_adm_doc, resolved_adm_doc)
                rm_no, bed_no, rm_cat = resolve_room_info(a)
                a['roomNo'] = rm_no
                a['bedNo'] = bed_no
                a['room_category'] = rm_cat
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
                        "mobilePhone": pt.get("mobilePhone") or pt.get("mobile_phone") or pt.get("mobile"),
                        "customer_type": pt.get("customer_type"),
                        "company_name": pt.get("company_name"),
                        "insurance_company": pt.get("insurance_company"),
                        "company_code": pt.get("company_code"),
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
                rm_no, bed_no, rm_cat = resolve_room_info(adm)
                if rm_cat == '-' and b.get('room_category'):
                    rm_cat = b.get('room_category')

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
                    "doctor_department": resolve_doc_dept(doc_val, doc_name_resolved),
                    "room_category": rm_cat,
                    "bill_no": b.get("bill_no"),
                    "net_amount": _safe_num(b.get("net_amount") or b.get("total_amount") or 0),
                    "patient_type": _resolve_patient_type(adm, pt, b, company_map=company_map)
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

        elif report_type == 'investigation_patient_register':
            dept_type = request.GET.get('dept_type', 'all').upper()
            patient_cat = request.GET.get('patient_category', 'all').lower()
            inv_query = {
                "hospital_code": {"$in": [hospital_code, None, "system"]},
                "branch_code": branch_code,
                "is_active": {"$ne": False},
                "$or": [
                    {"investBillDate": {"$gte": start_date, "$lte": end_date}},
                    {"investBillDate": {"$gte": start_date.isoformat(), "$lte": end_date.isoformat()}},
                    {"created_date": {"$gte": start_date, "$lte": end_date}},
                ],
            }

            def _classify_inv_dept(bt):
                s = str(bt or '').upper()
                if 'LAB' in s:
                    return 'LAB'
                if any(k in s for k in ('CT', 'MRI', 'USG', 'XRAY', 'PET', 'RAD', 'RDT', 'MAM', 'BMD')):
                    return 'RADIOLOGY'
                return 'OTHER'

            inv_bills = list(db['hospital_investbilling'].find(inv_query).sort("investBillDate", 1))
            billtype_name_map = {}
            billtype_id_map = {}
            try:
                for bt_doc in db['hospital_billtype'].find({}, {"billTypeNo": 1, "bill_type": 1, "bill_name": 1, "is_active": 1, "_id": 0}):
                    btn = str(bt_doc.get("billTypeNo") or "").strip().upper()
                    bt_id = str(bt_doc.get("bill_type")).strip() if bt_doc.get("bill_type") is not None else ""
                    bname = str(bt_doc.get("bill_name") or "").strip()
                    if bname:
                        if bt_id and (bt_id not in billtype_id_map or bt_doc.get("is_active")):
                            billtype_id_map[bt_id] = bname
                        if btn and (btn not in billtype_name_map or bt_doc.get("is_active")):
                            billtype_name_map[btn] = bname
            except Exception:
                pass
            inv_uhids = list({b.get('uhid') for b in inv_bills if b.get('uhid')})
            inv_pt_map = {}
            if inv_uhids:
                for p in db['hospital_patient'].find({"uhid": {"$in": inv_uhids}}):
                    inv_pt_map[p.get('uhid')] = p

            for b in inv_bills:
                ip_num = str(b.get('ipNumber') or b.get('ip_number') or '').strip()
                is_ip = bool(ip_num and ip_num not in ('-', 'null', 'undefined', 'N/A'))
                if patient_cat == 'ip' and not is_ip:
                    continue
                if patient_cat == 'op' and is_ip:
                    continue

                uhid = str(b.get('uhid') or '').strip()
                pt = inv_pt_map.get(uhid, {})
                p_name = (
                    f"{b.get('firstName', '')} {b.get('lastName', '')}".strip()
                    or f"{pt.get('salutation', '')} {pt.get('firstName', '')} {pt.get('lastName', '')}".strip()
                    or pt.get('name')
                    or 'N/A'
                )
                age = b.get('age') or pt.get('age') or '-'
                gender = str(b.get('gender') or pt.get('gender') or '-').upper()
                addr1 = str(
                    pt.get('permanent_address')
                    or pt.get('address')
                    or b.get('address')
                    or '-'
                ).strip() or '-'
                loc = str(
                    pt.get('city')
                    or pt.get('area')
                    or pt.get('district')
                    or '-'
                ).strip() or '-'
                phone = str(
                    pt.get('mobilePhone')
                    or pt.get('mobile_phone')
                    or b.get('phone')
                    or b.get('mobile')
                    or '-'
                ).strip() or '-'
                bdt = b.get('investBillDate') or b.get('created_date')
                num_val = uhid or ip_num or str(b.get('investBillNo') or '-')

                items = b.get('item') if isinstance(b.get('item'), list) else []
                if items:
                    for it in items:
                        if not isinstance(it, dict):
                            continue
                        bt_code = it.get('billTypeNo') or b.get('billTypeNo')
                        if dept_type != 'ALL' and _classify_inv_dept(bt_code) != dept_type:
                            continue
                        bt_key = str(bt_code or '').strip().upper()
                        bt_id_val = str(it.get('bill_type') if it.get('bill_type') is not None else (b.get('bill_type') if b.get('bill_type') is not None else '')).strip()
                        bt_name = (
                            str(it.get('bill_type_name') or b.get('bill_type_name') or '').strip()
                            or billtype_id_map.get(bt_id_val)
                            or billtype_name_map.get(bt_key)
                            or str(bt_code or '-').strip()
                        )
                        pm_raw = str(b.get('payment_mode') or b.get('paymentMethod') or '').strip()
                        is_cred = pm_raw.lower() in ('credit', 'insurance', 'corporate', 'tpa') or is_ip
                        results.append({
                            "number": num_val,
                            "uhid": uhid or '-',
                            "ip_number": ip_num or '-',
                            "bill_no": b.get('investBillNo') or '-',
                            "patient_name": p_name,
                            "age": age,
                            "gender": gender,
                            "patient_address1": addr1,
                            "location": loc,
                            "patient_phone": phone,
                            "item_name": it.get('itemName') or bt_code or '-',
                            "bill_type": bt_name,
                            "bill_type_no": str(bt_code or '-').strip(),
                            "payment_mode": pm_raw or ("Credit" if is_ip else "Cash"),
                            "credit_amount": 1.0 if is_cred else 0.0,
                            "bill_date": bdt,
                            "patient_category": "IP" if is_ip else "OP",
                        })
                else:
                    bt_code = b.get('billTypeNo')
                    if dept_type != 'ALL' and _classify_inv_dept(bt_code) != dept_type:
                        continue
                    bt_key = str(bt_code or '').strip().upper()
                    bt_id_val = str(b.get('bill_type') if b.get('bill_type') is not None else '').strip()
                    bt_name = (
                        str(b.get('bill_type_name') or '').strip()
                        or billtype_id_map.get(bt_id_val)
                        or billtype_name_map.get(bt_key)
                        or str(bt_code or '-').strip()
                    )
                    pm_raw = str(b.get('payment_mode') or b.get('paymentMethod') or '').strip()
                    is_cred = pm_raw.lower() in ('credit', 'insurance', 'corporate', 'tpa') or is_ip
                    results.append({
                        "number": num_val,
                        "uhid": uhid or '-',
                        "ip_number": ip_num or '-',
                        "bill_no": b.get('investBillNo') or '-',
                        "patient_name": p_name,
                        "age": age,
                        "gender": gender,
                        "patient_address1": addr1,
                        "location": loc,
                        "patient_phone": phone,
                        "item_name": bt_code or '-',
                        "bill_type": bt_name,
                        "bill_type_no": str(bt_code or '-').strip(),
                        "payment_mode": pm_raw or ("Credit" if is_ip else "Cash"),
                        "credit_amount": 1.0 if is_cred else 0.0,
                        "bill_date": bdt,
                        "patient_category": "IP" if is_ip else "OP",
                    })

        elif report_type == 'daily_investigation_count':
            dept_type = request.GET.get('dept_type', 'all').upper()
            inv_query = {
                "hospital_code": {"$in": [hospital_code, None, "system"]},
                "branch_code": branch_code,
                "is_active": {"$ne": False},
                "$or": [
                    {"investBillDate": {"$gte": start_date, "$lte": end_date}},
                    {"investBillDate": {"$gte": start_date.isoformat(), "$lte": end_date.isoformat()}},
                    {"created_date": {"$gte": start_date, "$lte": end_date}},
                ],
            }

            def _classify_dept(bt):
                s = str(bt or '').upper()
                if 'LAB' in s:
                    return 'LAB'
                if any(k in s for k in ('CT', 'MRI', 'USG', 'XRAY', 'PET', 'RAD', 'RDT', 'MAM', 'BMD')):
                    return 'RADIOLOGY'
                return 'OTHER'

            daily = {}
            for b in db['hospital_investbilling'].find(inv_query):
                bdt = b.get('investBillDate') or b.get('created_date')
                if isinstance(bdt, datetime):
                    dkey = bdt.strftime('%Y-%m-%d')
                elif isinstance(bdt, str) and len(bdt) >= 10:
                    dkey = bdt[:10]
                else:
                    continue

                items = b.get('item') if isinstance(b.get('item'), list) else []
                lab_c = rad_c = oth_c = 0
                matched_amt = 0.0
                if items:
                    for it in items:
                        if not isinstance(it, dict):
                            continue
                        dcat = _classify_dept(it.get('billTypeNo') or b.get('billTypeNo'))
                        if dept_type != 'ALL' and dcat != dept_type:
                            continue
                        qty = int(_safe_num(it.get('quantity') or 1)) or 1
                        if dcat == 'LAB':
                            lab_c += qty
                        elif dcat == 'RADIOLOGY':
                            rad_c += qty
                        else:
                            oth_c += qty
                        matched_amt += _safe_num(it.get('price')) * qty
                else:
                    dcat = _classify_dept(b.get('billTypeNo'))
                    if dept_type != 'ALL' and dcat != dept_type:
                        continue
                    if dcat == 'LAB':
                        lab_c = 1
                    elif dcat == 'RADIOLOGY':
                        rad_c = 1
                    else:
                        oth_c = 1
                    matched_amt = _safe_num(b.get('finalPrice') or b.get('total'))

                t_cnt = lab_c + rad_c + oth_c
                if t_cnt == 0:
                    continue

                bill_tot = _safe_num(b.get('finalPrice') or b.get('total')) if dept_type == 'ALL' else matched_amt
                is_cash = str(b.get('paymentMethod') or '').strip().lower() == 'cash'

                if dkey not in daily:
                    daily[dkey] = {
                        "date": dkey,
                        "bill_count": 0,
                        "test_count": 0,
                        "lab_count": 0,
                        "radiology_count": 0,
                        "other_count": 0,
                        "cash_amount": 0.0,
                        "credit_amount": 0.0,
                        "total_amount": 0.0,
                    }
                row = daily[dkey]
                row["bill_count"] += 1
                row["test_count"] += t_cnt
                row["lab_count"] += lab_c
                row["radiology_count"] += rad_c
                row["other_count"] += oth_c
                if is_cash:
                    row["cash_amount"] += bill_tot
                else:
                    row["credit_amount"] += bill_tot
                row["total_amount"] += bill_tot

            results = sorted(daily.values(), key=lambda x: x["date"], reverse=True)
            for r in results:
                r["cash_amount"] = round(r["cash_amount"], 2)
                r["credit_amount"] = round(r["credit_amount"], 2)
                r["total_amount"] = round(r["total_amount"], 2)

        elif report_type == 'cash_and_credit_records':
            stream_filter = request.GET.get('stream', 'all').lower()
            pm_filter = request.GET.get('payment_mode', 'all').lower()
            outlet_filter = request.GET.get('outlet_code', 'all').strip()

            billtype_map = {}
            billtype_id_map = {}
            for bt in db["hospital_billtype"].find({}, {"billTypeNo": 1, "bill_name": 1, "bill_type": 1}):
                bt_no = bt.get("billTypeNo")
                bt_name = bt.get("bill_name")
                bt_id = bt.get("bill_type")
                if bt_no and bt_name:
                    billtype_map[str(bt_no).strip()] = str(bt_name).strip()
                if bt_id is not None and bt_name:
                    billtype_id_map[str(bt_id).strip()] = str(bt_name).strip()

            def _resolve_bt(doc, fallback):
                bt_no = doc.get("billTypeNo")
                if not bt_no and isinstance(doc.get("item"), list) and doc["item"]:
                    bt_no = doc["item"][0].get("billTypeNo")
                if bt_no and str(bt_no).strip() in billtype_map:
                    return billtype_map[str(bt_no).strip()]
                bt_id = doc.get("bill_type")
                if bt_id is not None and str(bt_id).strip() in billtype_id_map:
                    return billtype_id_map[str(bt_id).strip()]
                return fallback

            def _classify_head_sub(doc, mode_val, is_credit_override=False):
                pd = doc.get("payment_details") or {}
                m = str((pd.get("method") if isinstance(pd, dict) else None) or mode_val or "Cash").strip() or "Cash"
                ml = m.lower()
                scheme = str(
                    doc.get("insurance_company")
                    or doc.get("company_name")
                    or doc.get("scheme")
                    or doc.get("credit_type")
                    or ""
                ).strip()
                if ml == "cash" and not is_credit_override and not scheme:
                    return "Cash Bills", "Cash Bills", "Cash"
                sub = scheme
                if not sub:
                    if any(k in ml for k in ("card", "visa", "rupay", "master")):
                        sub = m.upper() if "card" in ml else "CARD"
                    elif any(k in ml for k in ("upi", "gpay", "phonepe")):
                        sub = m.upper()
                    elif ml not in ("credit", "insurance", "scheme", ""):
                        sub = m.upper()
                    else:
                        bno = str(doc.get("bill_no") or "")
                        if "-" in bno:
                            prefix = bno.split("-", 1)[0].strip()
                            if prefix and not prefix.isdigit():
                                sub = prefix.upper()
                        if not sub:
                            sub = "CREDIT"
                return "Credit Bills", sub, m

            def _split_pm(mode_val, amt):
                m = str(mode_val or 'Cash').strip() or 'Cash'
                is_cash = m.lower() == 'cash'
                return m, (round(amt, 2) if is_cash else 0.0), (0.0 if is_cash else round(amt, 2))

            base_q = {
                "hospital_code": {"$in": [hospital_code, None, "system"]},
                "branch_code": branch_code,
            }
            if outlet_filter and outlet_filter.lower() != 'all':
                base_q["outlet_code"] = outlet_filter

            if stream_filter in ('all', 'op_reg'):
                q_op = dict(base_q)
                q_op["$or"] = [
                    {"billed_date": {"$gte": start_date, "$lte": end_date}},
                    {"billed_date": {"$gte": start_date.isoformat(), "$lte": end_date.isoformat()}},
                    {"created_date": {"$gte": start_date, "$lte": end_date}},
                ]
                for b in db['hospital_billing'].find(q_op):
                    amt = _safe_num(b.get('total_fees'))
                    head, sub_head, raw_pm = _classify_head_sub(b, b.get('payment_method'))
                    pm, cash_a, cred_a = _split_pm(raw_pm, amt)
                    results.append({
                        "date": b.get('billed_date') or b.get('created_date'),
                        "bill_no": b.get('bill_number') or '-',
                        "stream": "OP Registration",
                        "bill_type": _resolve_bt(b, "REGISTRATION"),
                        "head": head,
                        "sub_head": sub_head,
                        "uhid": b.get('uhid') or '-',
                        "ip_no": b.get('ip_number') or b.get('ipNumber') or '-',
                        "patient_name": b.get('patient_name') or '',
                        "payment_mode": pm,
                        "cash_amount": cash_a,
                        "credit_amount": cred_a,
                        "total_amount": round(amt, 2),
                        "cashier": b.get('created_by') or '-',
                    })

            if stream_filter in ('all', 'investigation'):
                q_inv = dict(base_q)
                q_inv["is_active"] = {"$ne": False}
                q_inv["$or"] = [
                    {"investBillDate": {"$gte": start_date, "$lte": end_date}},
                    {"investBillDate": {"$gte": start_date.isoformat(), "$lte": end_date.isoformat()}},
                    {"created_date": {"$gte": start_date, "$lte": end_date}},
                ]
                for b in db['hospital_investbilling'].find(q_inv):
                    amt = _safe_num(b.get('finalPrice') or b.get('total'))
                    is_cred = str(b.get('customer_type') or '').upper() == 'INSURANCE'
                    head, sub_head, raw_pm = _classify_head_sub(b, b.get('paymentMethod') or b.get('payment_method'), is_credit_override=is_cred)
                    pm, cash_a, cred_a = _split_pm(raw_pm, amt)
                    pname = f"{b.get('firstName', '')} {b.get('lastName', '')}".strip()
                    results.append({
                        "date": b.get('investBillDate') or b.get('created_date'),
                        "bill_no": b.get('investBillNo') or '-',
                        "stream": "Investigation",
                        "bill_type": _resolve_bt(b, "Investigation"),
                        "head": head,
                        "sub_head": sub_head,
                        "uhid": b.get('uhid') or '-',
                        "ip_no": b.get('ipNumber') or b.get('ip_number') or '-',
                        "patient_name": pname,
                        "payment_mode": pm,
                        "cash_amount": cash_a,
                        "credit_amount": cred_a,
                        "total_amount": round(amt, 2),
                        "cashier": b.get('created_by') or '-',
                    })

            if stream_filter in ('all', 'op_pharmacy'):
                q_ph = dict(base_q)
                if not outlet_filter or outlet_filter.lower() == 'all':
                    q_ph["outlet_code"] = "OLET002"
                q_ph["is_deleted"] = {"$ne": True}
                q_ph["bill_no"] = {"$nin": [None, ""]}
                q_ph["$or"] = [
                    {"bill_date": {"$gte": start_date, "$lte": end_date}},
                    {"created_date": {"$gte": start_date, "$lte": end_date}},
                ]
                for b in db['hospital_pharmacybilling'].find(q_ph):
                    amt = _safe_num(b.get('net_amount') or b.get('total_amount'))
                    is_cred = str(b.get('customer_type') or '').upper() == 'INSURANCE'
                    head, sub_head, raw_pm = _classify_head_sub(b, b.get('payment_mode'), is_credit_override=is_cred)
                    pm, cash_a, cred_a = _split_pm(raw_pm, amt)
                    results.append({
                        "date": b.get('bill_date') or b.get('created_date'),
                        "bill_no": b.get('bill_no') or '-',
                        "stream": "OP Pharmacy",
                        "bill_type": _resolve_bt(b, "PHARMACY"),
                        "head": head,
                        "sub_head": sub_head,
                        "uhid": b.get('uhid') or '-',
                        "ip_no": b.get('inpatient_number') or b.get('ip_no') or '-',
                        "patient_name": b.get('patient_name') or b.get('patientname') or '',
                        "payment_mode": pm,
                        "cash_amount": cash_a,
                        "credit_amount": cred_a,
                        "total_amount": round(amt, 2),
                        "cashier": b.get('cashier_id') or b.get('created_by') or '-',
                    })

            if stream_filter in ('all', 'discharge'):
                q_dis = dict(base_q)
                q_dis["is_cancelled"] = {"$ne": True}
                q_dis["$or"] = [
                    {"bill_date": {"$gte": start_date, "$lte": end_date}},
                    {"created_date": {"$gte": start_date, "$lte": end_date}},
                ]
                for b in db['hospital_dischargebilling'].find(q_dis):
                    amt = _safe_num(b.get('net_amount') or b.get('total_amount'))
                    is_cred = bool(b.get('is_insurance_bill') or str(b.get('customer_type') or '').upper() == 'INSURANCE')
                    head, sub_head, raw_pm = _classify_head_sub(b, b.get('payment_method') or b.get('payment_mode'), is_credit_override=is_cred)
                    pm, cash_a, cred_a = _split_pm(raw_pm, amt)
                    results.append({
                        "date": b.get('bill_date') or b.get('created_date'),
                        "bill_no": b.get('bill_no') or '-',
                        "stream": "Discharge Billing",
                        "bill_type": _resolve_bt(b, "DISCHARGE"),
                        "head": head,
                        "sub_head": sub_head,
                        "uhid": b.get('uhid') or '-',
                        "ip_no": b.get('ip_number') or b.get('ipNumber') or '-',
                        "patient_name": b.get('patient_name') or '',
                        "payment_mode": pm,
                        "cash_amount": cash_a,
                        "credit_amount": cred_a,
                        "total_amount": round(amt, 2),
                        "cashier": b.get('created_by') or '-',
                    })

            if pm_filter == 'cash':
                results = [r for r in results if r["cash_amount"] > 0]
            elif pm_filter == 'credit':
                results = [r for r in results if r["credit_amount"] > 0]

            missing_uhids = list({r["uhid"] for r in results if not r["patient_name"] and r["uhid"] not in ('', '-')})
            if missing_uhids:
                pmap = {
                    p['uhid']: f"{p.get('salutation', '')} {p.get('firstName', '')} {p.get('lastName', '')}".strip() or p.get('name') or ''
                    for p in db['hospital_patient'].find({"uhid": {"$in": missing_uhids}}, {"uhid": 1, "salutation": 1, "firstName": 1, "lastName": 1, "name": 1})
                }
                for r in results:
                    if not r["patient_name"]:
                        r["patient_name"] = pmap.get(r["uhid"], "N/A")

            results.sort(key=lambda x: str(x.get("date") or ""), reverse=True)

        elif report_type == 'op_pharmacy_bills':
            pm_filter = request.GET.get('payment_mode', 'all').lower()
            outlet_filter = request.GET.get('outlet_code', 'all').strip()
            ph_query = {
                "hospital_code": {"$in": [hospital_code, None, "system"]},
                "branch_code": branch_code,
                "outlet_code": outlet_filter if (outlet_filter and outlet_filter.lower() != 'all') else "OLET002",
                "is_deleted": {"$ne": True},
                "bill_no": {"$nin": [None, ""]},
                "$or": [
                    {"bill_date": {"$gte": start_date, "$lte": end_date}},
                    {"created_date": {"$gte": start_date, "$lte": end_date}},
                ],
            }
            bills = list(db['hospital_pharmacybilling'].find(ph_query).sort("bill_date", -1))
            uhids = list({b.get('uhid') for b in bills if b.get('uhid')})
            pmap = {}
            if uhids:
                pmap = {
                    p['uhid']: f"{p.get('salutation', '')} {p.get('firstName', '')} {p.get('lastName', '')}".strip() or p.get('name') or ''
                    for p in db['hospital_patient'].find({"uhid": {"$in": uhids}}, {"uhid": 1, "salutation": 1, "firstName": 1, "lastName": 1, "name": 1})
                }

            for b in bills:
                net_amt = _safe_num(b.get('net_amount') or b.get('total_amount'))
                pd = b.get('payment_details') or {}
                pm = str((pd.get('method') if isinstance(pd, dict) else None) or b.get('payment_mode') or 'Cash').strip() or 'Cash'
                pm_lower = pm.lower()
                scheme = str(
                    b.get('insurance_company')
                    or b.get('company_name')
                    or b.get('scheme')
                    or b.get('credit_type')
                    or ''
                ).strip()
                is_cred = str(b.get('customer_type') or '').upper() == 'INSURANCE'
                is_cash = (pm_lower == 'cash') and not is_cred and not scheme
                cash_a = round(net_amt, 2) if is_cash else 0.0
                cred_a = 0.0 if is_cash else round(net_amt, 2)

                if pm_filter == 'cash' and cash_a <= 0:
                    continue
                if pm_filter == 'credit' and cred_a <= 0:
                    continue

                head = "Cash Bills" if is_cash else "Credit Bills"
                if is_cash:
                    sub_head = "Cash Bills"
                elif scheme:
                    sub_head = scheme
                elif any(k in pm_lower for k in ("card", "visa", "rupay", "master")):
                    sub_head = pm.upper() if "card" in pm_lower else "CARD"
                elif any(k in pm_lower for k in ("upi", "gpay", "phonepe")):
                    sub_head = pm.upper()
                elif pm_lower not in ("credit", "insurance", "scheme", ""):
                    sub_head = pm.upper()
                else:
                    sub_head = "CREDIT"

                gross_amt = _safe_num(b.get('total_amount'))
                disc_amt = _safe_num(b.get('discount_amount')) or (_safe_num(b.get('overall_discount_amount')) + _safe_num(b.get('total_item_discount')))
                items = b.get('medicine_particulars') if isinstance(b.get('medicine_particulars'), list) else []
                tax_amt = sum(_safe_num(it.get('CGST_Amt')) + _safe_num(it.get('SGST_Amt')) for it in items if isinstance(it, dict))

                uhid = b.get('uhid') or '-'
                pname = b.get('patient_name') or b.get('patientname') or pmap.get(uhid, '') or 'N/A'
                doc_name = resolve_doc_name(b.get('doctor_name') or b.get('doctor_id') or '-')

                results.append({
                    "bill_no": b.get('bill_no') or '-',
                    "bill_date": b.get('bill_date') or b.get('created_date'),
                    "uhid": uhid,
                    "ip_no": b.get('inpatient_number') or b.get('ip_no') or '-',
                    "patient_name": pname,
                    "doctor_name": doc_name,
                    "bill_type": b.get('bill_type') or "OP Pharmacy",
                    "head": head,
                    "sub_head": sub_head,
                    "payment_mode": pm,
                    "cash_amount": cash_a,
                    "credit_amount": cred_a,
                    "gross_amount": round(gross_amt, 2),
                    "discount_amount": round(disc_amt, 2),
                    "tax_amount": round(tax_amt, 2),
                    "net_amount": round(net_amt, 2),
                    "billing_status": b.get('billing_status') or 'Paid',
                    "cashier": b.get('cashier_id') or b.get('created_by') or '-',
                })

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

            q_inv_sum = {
                "hospital_code": {"$in": [hospital_code, None, "system"]},
                "branch_code": branch_code,
                "is_active": {"$ne": False},
                "$or": [
                    {"investBillDate": {"$gte": start_date, "$lte": end_date}},
                    {"created_date": {"$gte": start_date, "$lte": end_date}},
                ],
            }
            total_investigations = db['hospital_investbilling'].count_documents(q_inv_sum)

            q_ph_sum = {
                "hospital_code": {"$in": [hospital_code, None, "system"]},
                "branch_code": branch_code,
                "outlet_code": "OLET002",
                "is_deleted": {"$ne": True},
                "bill_no": {"$nin": [None, ""]},
                "$or": [
                    {"bill_date": {"$gte": start_date, "$lte": end_date}},
                    {"created_date": {"$gte": start_date, "$lte": end_date}},
                ],
            }
            total_op_pharmacy_bills = db['hospital_pharmacybilling'].count_documents(q_ph_sum)

            cash_op = sum(
                _safe_num(b.get("total_fees"))
                for b in db['hospital_billing'].find(dict(bill_q, payment_method="Cash"), {"total_fees": 1})
            )
            cash_inv = sum(
                _safe_num(b.get("finalPrice") or b.get("total"))
                for b in db['hospital_investbilling'].find(dict(q_inv_sum, paymentMethod="Cash"), {"finalPrice": 1, "total": 1})
            )
            cash_ph = sum(
                _safe_num(b.get("net_amount") or b.get("total_amount"))
                for b in db['hospital_pharmacybilling'].find(dict(q_ph_sum, payment_mode="Cash"), {"net_amount": 1, "total_amount": 1})
            )
            total_cash_collection = round(cash_op + cash_inv + cash_ph, 2)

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
                "total_cash_collection": total_cash_collection,
            }
            return Response(serialize_doc(summary_data), status=200)

        return Response(serialize_doc(results), status=200)

    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"error": str(e)}, status=500)
