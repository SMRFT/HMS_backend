from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework import status
from pyauth.auth import HasRoleAndDataPermission
from pymongo import MongoClient
from bson import Decimal128, ObjectId
from datetime import datetime, timedelta, time
from collections import defaultdict
import os
import re

def clean_num(val):
    if val is None or val == "":
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, Decimal128):
        return float(val.to_decimal())
    try:
        return float(str(val).replace(',', '').strip())
    except Exception:
        return 0.0

def parse_date(date_str, is_end=False):
    if not date_str:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            dt = datetime.strptime(date_str[:10], fmt)
            if is_end:
                return dt.replace(hour=23, minute=59, second=59, microsecond=999999)
            return dt.replace(hour=0, minute=0, second=0, microsecond=0)
        except Exception:
            continue
    return None

_SHARED_CLIENT = None
import threading as _threading
_SHARED_CLIENT_LOCK = _threading.Lock()

def get_db():
    global _SHARED_CLIENT
    if _SHARED_CLIENT is None:
        with _SHARED_CLIENT_LOCK:
            if _SHARED_CLIENT is None:
                mongo_uri = os.getenv('GLOBAL_DB_HOST')
                if not mongo_uri:
                    env_path = os.path.join(os.path.dirname(__file__), '../../../.env')
                    if os.path.exists(env_path):
                        with open(env_path) as f:
                            for line in f:
                                if line.startswith('GLOBAL_DB_HOST'):
                                    mongo_uri = line.split('=', 1)[1].strip()
                _SHARED_CLIENT = MongoClient(
                    mongo_uri,
                    maxPoolSize=50,
                    minPoolSize=5,
                    connectTimeoutMS=10000,
                    socketTimeoutMS=30000,
                    serverSelectionTimeoutMS=10000,
                    retryWrites=True
                )
    return _SHARED_CLIENT, _SHARED_CLIENT['HMS'], _SHARED_CLIENT['Global']


# ─────────────────────────────────────────────────────────────────────────────
# DOCTOR PROFILE RESOLUTION HELPER (Global['backend_diagnostics_profile'])
# ─────────────────────────────────────────────────────────────────────────────
_DOCTOR_CACHE = {}
_DOCTOR_CACHE_EXPIRY = None

def get_doctor_profile_map(global_db):
    """
    Builds / retrieves cached mapping from employeeId -> employeeName 
    from global_db['backend_diagnostics_profile'].
    """
    global _DOCTOR_CACHE, _DOCTOR_CACHE_EXPIRY
    now = datetime.now()
    if _DOCTOR_CACHE and _DOCTOR_CACHE_EXPIRY and now < _DOCTOR_CACHE_EXPIRY:
        return _DOCTOR_CACHE

    try:
        profile_col = global_db['backend_diagnostics_profile']
        profiles = list(profile_col.find(
            {},
            {'employeeId': 1, 'employeeName': 1, 'firstName': 1, 'lastName': 1, 'name': 1, 'doctorName': 1, '_id': 0}
        ))
        mapping = {}
        for p in profiles:
            emp_id = str(p.get('employeeId') or '').strip()
            name = (
                p.get('employeeName') or 
                p.get('doctorName') or
                p.get('name') or 
                f"{p.get('firstName', '')} {p.get('lastName', '')}".strip() or 
                ''
            ).strip()
            if emp_id and name:
                mapping[emp_id] = name
                mapping[emp_id.lower()] = name
                if emp_id.isdigit():
                    mapping[str(int(emp_id))] = name
        if mapping:
            _DOCTOR_CACHE = mapping
            _DOCTOR_CACHE_EXPIRY = now + timedelta(minutes=15)
        return mapping
    except Exception as e:
        print(f"Error building doctor profile map: {e}")
        if _DOCTOR_CACHE:
            return _DOCTOR_CACHE
        return {}

def resolve_doctor_display_name(doc_raw, global_db, fallback_name=''):
    """
    Resolves doctor identifier or raw doctor value into the full display name
    from global_db['backend_diagnostics_profile'].
    Matches employeeId directly, or parses digit-based IDs, or falls back gracefully.
    """
    if not doc_raw:
        return (fallback_name or '').strip()
    doc_str = str(doc_raw).strip()
    if not doc_str or doc_str in ('-', 'None', 'null', 'undefined'):
        return (fallback_name or '').strip()

    doc_map = get_doctor_profile_map(global_db)

    # 1. Direct match on string or case-insensitive
    if doc_str in doc_map:
        return doc_map[doc_str]
    if doc_str.lower() in doc_map:
        return doc_map[doc_str.lower()]

    # 2. Check if doc_str is digits or contains employee ID
    digits_match = re.search(r'\b\d{4,6}\b', doc_str)
    if digits_match:
        d_val = digits_match.group(0)
        if d_val in doc_map:
            return doc_map[d_val]

    # 3. Direct DB lookup if not in cache
    if doc_str.isdigit():
        try:
            profile = global_db['backend_diagnostics_profile'].find_one({
                "$or": [
                    {"employeeId": doc_str},
                    {"employeeId": int(doc_str)}
                ]
            })
            if profile:
                resolved = (
                    profile.get('employeeName') or 
                    profile.get('doctorName') or
                    profile.get('name') or 
                    f"{profile.get('firstName', '')} {profile.get('lastName', '')}".strip() or 
                    doc_str
                ).strip()
                if resolved and resolved != doc_str:
                    return resolved
        except Exception:
            pass
        # If it was pure digits and still not resolved, check fallback_name
        if fallback_name and not str(fallback_name).strip().isdigit():
            return str(fallback_name).strip()

    # 4. If doc_str is already a name string (contains non-digits), return as is
    if not doc_str.isdigit():
        return doc_str

    if fallback_name and not str(fallback_name).strip().isdigit():
        return str(fallback_name).strip()

    return doc_str


# ─────────────────────────────────────────────────────────────────────────────
# 1. PATIENT WISE PHARMACY IP BILL DETAILED API
# ─────────────────────────────────────────────────────────────────────────────
@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def patient_wise_pharmacy_ip_bill_api(request):
    """
    Returns itemized IP pharmacy bills for a patient matching PATIENT WISE PHARMACY IP BILL DETAILED.pdf.
    Filters: uhid, ip_number, from_date, to_date, bill_number.
    NO fallback data: if no records exist in DB, returns empty lists with 'No record found'.
    """
    client, hms_db, global_db = get_db()
    try:
        search_uhid = (request.GET.get('uhid') or '').strip()
        search_ip = (request.GET.get('ip_number') or request.GET.get('ip_no') or '').strip()
        search_bill = (request.GET.get('bill_number') or request.GET.get('bill_no') or '').strip()
        from_date_str = request.GET.get('from_date') or request.GET.get('start_date')
        to_date_str = request.GET.get('to_date') or request.GET.get('end_date')

        dt_start = parse_date(from_date_str)
        dt_end = parse_date(to_date_str, is_end=True)

        # Primary search identifier
        search_term = search_ip or search_uhid
        if not search_term and search_bill:
            # Try to resolve patient from bill
            b_sample = hms_db['hospital_pharmacybilling'].find_one({
                "$or": [{"bill_no": search_bill}, {"bill_no": re.compile(f"^{re.escape(search_bill)}$", re.IGNORECASE)}]
            })
            if b_sample:
                search_term = b_sample.get('uhid') or b_sample.get('inpatient_number')

        if not search_term:
            return Response({
                "success": True,
                "message": "No record found",
                "report_title": "PATIENT WISE PHARMACY IP BILL DETAILED",
                "patient_info": None,
                "bills": [],
                "data": [],
                "items": [],
                "summary": {}
            }, status=status.HTTP_200_OK)

        # 1. Resolve Admission & Patient Info
        adm_doc = None

        # Disambiguate if search_ip and search_uhid are the same or if search_ip is a UHID
        if search_ip:
            adm_doc = hms_db['hospital_admission'].find_one(
                {"$or": [
                    {"ipNumber": search_ip},
                    {"ipNumber": re.compile(f"^{re.escape(search_ip)}$", re.IGNORECASE)}
                ]}
            )
            if not adm_doc:
                # search_ip might actually be a UHID
                uhid_cand = hms_db['hospital_admission'].find_one(
                    {"$or": [
                        {"uhid": search_ip},
                        {"uhid": re.compile(f"^{re.escape(search_ip)}$", re.IGNORECASE)}
                    ]},
                    sort=[("admissionDateTime", -1)]
                )
                if uhid_cand:
                    adm_doc = uhid_cand
                    if not search_uhid:
                        search_uhid = search_ip
                    search_ip = adm_doc.get('ipNumber') or ''

        if not search_ip and search_uhid:
            adm_doc = hms_db['hospital_admission'].find_one(
                {"$or": [
                    {"uhid": search_uhid},
                    {"uhid": re.compile(f"^{re.escape(search_uhid)}$", re.IGNORECASE)}
                ]},
                sort=[("admissionDateTime", -1)]
            )
            if adm_doc and adm_doc.get('ipNumber'):
                search_ip = adm_doc.get('ipNumber')

        if search_ip:
            target_ip = search_ip
            target_uhid = (adm_doc.get('uhid') if adm_doc else search_uhid) or search_uhid
            all_ips = {search_ip}
            if adm_doc and adm_doc.get('ipNumber'):
                all_ips.add(adm_doc['ipNumber'])
            all_uhids = {target_uhid} if target_uhid else set()
        else:
            # Try finding admission by IP number or UHID
            adm_doc = hms_db['hospital_admission'].find_one(
                {"$or": [
                    {"ipNumber": search_term},
                    {"ipNumber": re.compile(f"^{re.escape(search_term)}$", re.IGNORECASE)},
                    {"uhid": search_term},
                    {"uhid": re.compile(f"^{re.escape(search_term)}$", re.IGNORECASE)}
                ]},
                sort=[("admissionDateTime", -1)]
            )
            target_ip = (adm_doc.get('ipNumber') if adm_doc else search_ip) or search_term
            target_uhid = (adm_doc.get('uhid') if adm_doc else search_uhid) or search_term

            # Gather all related admission numbers and UHIDs for this patient
            all_adms = list(hms_db['hospital_admission'].find({"$or": [
                {"uhid": target_uhid},
                {"uhid": target_ip},
                {"ipNumber": target_ip},
                {"ipNumber": target_uhid}
            ]}))
            all_ips = {a.get('ipNumber') for a in all_adms if a.get('ipNumber')}
            all_ips.add(target_ip)
            all_ips.discard('')
            all_ips.discard(None)
            all_uhids = {a.get('uhid') for a in all_adms if a.get('uhid')}
            all_uhids.add(target_uhid)
            all_uhids.discard('')
            all_uhids.discard(None)

            for pb_cand in hms_db['hospital_pharmacybilling'].find({"$or": [
                {"uhid": {"$in": list(all_uhids)}},
                {"inpatient_number": {"$in": list(all_ips)}}
            ]}, {"inpatient_number": 1, "uhid": 1}).limit(50):
                if pb_cand.get('inpatient_number'):
                    all_ips.add(pb_cand.get('inpatient_number'))
                if pb_cand.get('uhid'):
                    all_uhids.add(pb_cand.get('uhid'))

        adm_day_start = None
        adm_dt = adm_doc.get('admissionDateTime') if adm_doc else None
        if isinstance(adm_dt, datetime):
            adm_day_start = datetime.combine(adm_dt.date(), time.min)
        elif adm_dt:
            parsed_d = parse_date(str(adm_dt)[:10])
            if parsed_d:
                adm_day_start = datetime.combine(parsed_d.date(), time.min)

        # Fetch patient master strictly by target_uhid (never match target_ip against uhid when target_uhid is known)
        patient_doc = None
        if target_uhid:
            patient_doc = hms_db['hospital_patient'].find_one({
                "$or": [
                    {"uhid": target_uhid},
                    {"uhid": re.compile(f"^{re.escape(target_uhid)}$", re.IGNORECASE)}
                ]
            })
        elif target_ip:
            patient_doc = hms_db['hospital_patient'].find_one({
                "$or": [
                    {"uhid": target_ip},
                    {"uhid": re.compile(f"^{re.escape(target_ip)}$", re.IGNORECASE)}
                ]
            })

        patient_name = f"{patient_doc.get('firstName', '')} {patient_doc.get('lastName', '')}".strip() if patient_doc else (adm_doc.get('patientName', '') if adm_doc else '')
        age_val = (patient_doc.get('age') if patient_doc else None) or (adm_doc.get('age') if adm_doc else '')
        gender_val = (patient_doc.get('gender') if patient_doc else 'FEMALE') or 'FEMALE'
        
        fallback_doc = (
            (patient_doc.get('doctorName') if patient_doc else '') or 
            (patient_doc.get('doctor') if patient_doc else '') or
            (patient_doc.get('consultingDoctor') if patient_doc else '') or
            ''
        )
        doc_raw = (
            (adm_doc.get('doctorName') if adm_doc else '') or
            (adm_doc.get('admittingDoctor') if adm_doc else '') or 
            (adm_doc.get('consultingDoctor') if adm_doc else '') or 
            (adm_doc.get('doctor') if adm_doc else '') or
            fallback_doc
        )
        doc_name = resolve_doctor_display_name(doc_raw, global_db, fallback_name=fallback_doc)
        if doc_name and doc_name.isdigit():
            if fallback_doc and not str(fallback_doc).strip().isdigit():
                doc_name = str(fallback_doc).strip()
        comp_name = (adm_doc.get('insurance_company') if adm_doc else '') or (patient_doc.get('company_name') if patient_doc else '') or ''

        # Resolve Room Number from room_details
        room_no = ''
        if adm_doc:
            room_details = adm_doc.get('room_details') or []
            active_r = next((r.get('roomNo') for r in reversed(room_details) if r.get('is_roomActive')), None)
            if not active_r and room_details:
                active_r = room_details[-1].get('roomNo')
            room_no = active_r or adm_doc.get('roomNumber', '') or ''

        def _fmt_ist_date(val):
            if not val:
                return ''
            if isinstance(val, datetime):
                return (val + timedelta(hours=5, minutes=30)).strftime("%d/%m/%Y")
            return str(val).strip()[:10]

        adm_dt = adm_doc.get('admissionDateTime') if adm_doc else None
        admitted_date_str = _fmt_ist_date(adm_dt)

        dis_dt = adm_doc.get('dischargeDateTime') if adm_doc else None
        if not dis_dt and target_ip:
            dis_doc = hms_db['hospital_dischargebilling'].find_one(
                {"$or": [{"ip_number": target_ip}, {"ipNumber": target_ip}], "is_cancelled": {"$ne": True}},
                {"dischargeDateTime": 1, "discharge_date": 1, "_id": 0}
            )
            if dis_doc:
                dis_dt = dis_doc.get('dischargeDateTime') or dis_doc.get('discharge_date')
        discharge_date_str = _fmt_ist_date(dis_dt)

        patient_info = {
            "uhid": target_uhid,
            "op_number": target_uhid,
            "ip_number": target_ip,
            "patient_name": patient_name,
            "age_gender": f"{age_val}/{str(gender_val).upper()}",
            "admitted_date": admitted_date_str,
            "discharge_date": discharge_date_str,
            "room_no": room_no,
            "doctor_name": doc_name,
            "doctor": doc_name,
            "company": comp_name,
            "company_name": comp_name,
            "insurance_company": comp_name
        }

        # Resolve admission date boundary to prevent cross-admission or past historical contamination
        adm_day_start = None
        if isinstance(adm_dt, datetime):
            adm_day_start = datetime.combine(adm_dt.date(), time.min)
        elif adm_dt:
            parsed_d = parse_date(str(adm_dt)[:10])
            if parsed_d:
                adm_day_start = datetime.combine(parsed_d.date(), time.min)

        # 2. Find linked Ward Requests for this patient and admission
        wr_query_or = []
        if search_ip:
            wr_query_or.append({"inpatient_number": {"$in": list(all_ips)}})
        else:
            for ip in all_ips:
                wr_query_or.append({"inpatient_number": ip})
                wr_query_or.append({"uhid": ip})
            for u in all_uhids:
                wr_query_or.append({"uhid": u})
                wr_query_or.append({"inpatient_number": u})

        wr_docs = list(hms_db['hospital_pharmacybilling'].find({
            "$or": wr_query_or,
            "is_ward_request": True,
            "is_active": {"$ne": False},
            "is_deleted": {"$ne": True},
            "is_delete": {"$ne": True}
        }))

        wr_dispatch_map = {}
        dispatch_dates = {}
        for wr in wr_docs:
            for dh in (wr.get('dispatch_history') or []):
                bno = dh.get('bill_no')
                if bno:
                    item_ids = {it.get('item_id') for it in (dh.get('items') or []) if it.get('item_id')}
                    if bno in wr_dispatch_map:
                        wr_dispatch_map[bno].update(item_ids)
                    else:
                        wr_dispatch_map[bno] = item_ids
                    ts = dh.get('timestamp')
                    if ts and bno not in dispatch_dates:
                        try:
                            dispatch_dates[bno] = datetime.fromisoformat(ts[:19])
                        except Exception:
                            pass

        # 3. Query Dispatched / Direct IP pharmacy bills
        bill_query_or = []
        if search_ip:
            bill_query_or.append({"inpatient_number": {"$in": list(all_ips)}})
            if wr_dispatch_map:
                bill_query_or.append({"bill_no": {"$in": list(wr_dispatch_map.keys())}})
        else:
            for ip in all_ips:
                bill_query_or.append({"inpatient_number": ip})
                bill_query_or.append({"uhid": ip})
            for u in all_uhids:
                bill_query_or.append({"uhid": u})
                bill_query_or.append({"inpatient_number": u})
            if wr_dispatch_map:
                bill_query_or.append({"bill_no": {"$in": list(wr_dispatch_map.keys())}})

        raw_bills = list(hms_db['hospital_pharmacybilling'].find({
            "$and": [
                {"$or": bill_query_or},
                {"bill_no": {"$nin": [None, ""]}},
                {"billing_status": {"$nin": ["Cancelled", "deleted"]}},
                {"is_active": {"$ne": False}},
                {"is_deleted": {"$ne": True}},
                {"is_delete": {"$ne": True}},
                {"payment_mode": {"$nin": ["Cash", "cash", "CASH"]}},
                {
                    "$or": [
                        {"is_ward_request": {"$ne": True}},
                        {"dispatch_history": {"$in": [None, []]}},
                        {"billing_status": {"$in": ["Billed", "Completed", "Paid"]}}
                    ]
                }
            ]
        }))

        # Prioritize patient-matching documents when bill numbers are shared/duplicated
        def doc_priority(doc):
            u = str(doc.get('uhid') or '').strip()
            ip = str(doc.get('inpatient_number') or '').strip()
            p = str(doc.get('patient_name') or doc.get('patientname') or '').strip()
            score = 0
            if u in all_uhids or u in all_ips: score += 10
            if ip in all_ips or ip in all_uhids: score += 10
            if p and patient_name and patient_name.lower() in p.lower(): score += 5
            return score

        raw_bills.sort(key=doc_priority, reverse=True)

        # Filter to IP, Credit, Insurance, and linked ward request bills
        ip_bills = []
        seen_bill_nos = set()
        for b in raw_bills:
            b_no = b.get('bill_no')
            if not b_no or b_no in seen_bill_nos:
                continue

            # Determine bill date respecting ward request dispatch timestamp
            b_dt_check = dispatch_dates.get(b_no)
            if not b_dt_check:
                raw_d = b.get('created_date') or b.get('bill_date')
                if isinstance(raw_d, datetime):
                    b_dt_check = raw_d
                elif raw_d:
                    try:
                        b_dt_check = datetime.fromisoformat(str(raw_d).replace('Z', '+00:00'))
                    except Exception:
                        b_dt_check = parse_date(str(raw_d)[:10])

            b_ip = str(b.get('inpatient_number') or '').strip()
            # Ensure bill date is not prior to admission date unless explicitly tagged with target_ip
            if adm_day_start and b_dt_check and (b_ip != target_ip):
                if hasattr(b_dt_check, 'date') and b_dt_check.date() < adm_day_start.date():
                    continue

            b_mode = str(b.get('billing_mode') or '').upper()
            b_pmode = str(b.get('payment_mode') or '').upper()
            b_type = b.get('bill_type')
            is_ins = b.get('is_insurance') or str(b.get('customer_type') or '').upper() == 'INSURANCE'
            
            # Explicitly exclude if payment_mode is Cash
            p_mode_raw = str(b.get('payment_mode') or b.get('payment_method') or (b.get('payment_details', {}).get('method') if isinstance(b.get('payment_details'), dict) else '') or '').strip().lower()
            if p_mode_raw == 'cash':
                continue

            is_qual = (
                (b_ip and (b_ip == target_ip or b_ip in all_ips)) or
                b_no in wr_dispatch_map or 
                'IP' in b_mode or 
                'CREDIT' in b_mode or 
                'CREDIT' in b_pmode or 
                b_type == 18 or 
                is_ins
            )
            if is_qual:
                seen_bill_nos.add(b_no)
                ip_bills.append(b)

        if not ip_bills:
            return Response({
                "success": True,
                "message": "No record found",
                "report_title": "PATIENT WISE PHARMACY IP BILL DETAILED",
                "patient_info": patient_info,
                "bills": [],
                "data": [],
                "items": [],
                "summary": {}
            }, status=status.HTTP_200_OK)

        # Fallback room_no if missing in admission doc
        if not patient_info.get('room_no'):
            for b in ip_bills:
                if b.get('room_no'):
                    patient_info['room_no'] = b.get('room_no')
                    break

        # Pre-cache all item master details and stock details (expiry, GST, prices) for all items in ip_bills
        all_item_ids = set()
        for b in ip_bills:
            for itm in (b.get('medicine_particulars') or b.get('items') or []):
                iid = itm.get('item_id')
                if iid is not None:
                    try:
                        all_item_ids.add(int(iid))
                    except (ValueError, TypeError):
                        pass

        item_master_map = {}
        if all_item_ids:
            for doc in hms_db['hospital_pharmacyitem'].find(
                {'item_id': {'$in': list(all_item_ids) + [str(x) for x in all_item_ids]}},
                {'item_id': 1, 'item_name': 1, 'hsn': 1, 'brand_name': 1}
            ):
                try:
                    item_master_map[int(doc['item_id'])] = doc
                except Exception:
                    pass
                item_master_map[str(doc.get('item_id'))] = doc

        stock_map = {}
        stock_item_fallback = {}
        if all_item_ids:
            for s in hms_db['hospital_pharmacystock'].find(
                {'item_id': {'$in': list(all_item_ids) + [str(x) for x in all_item_ids]}},
                {'item_id': 1, 'batch_number': 1, 'expiry_date': 1, 'CGST_Percentage': 1, 'SGST_Percentage': 1, 'mrp': 1, 'Selling_Price': 1}
            ):
                try:
                    iid_key = int(s.get('item_id'))
                except (ValueError, TypeError):
                    iid_key = s.get('item_id')
                b_key = str(s.get('batch_number') or '').strip()
                k = (iid_key, b_key)
                if k not in stock_map or s.get('expiry_date'):
                    stock_map[k] = s
                if iid_key not in stock_item_fallback or s.get('expiry_date'):
                    stock_item_fallback[iid_key] = s

        def build_bills(apply_dates=True):
            b_out = []
            f_items = []
            tax_grand = 0.0
            cgst_grand = 0.0
            sgst_grand = 0.0
            net_grand = 0.0

            for b in ip_bills:
                b_no = b.get('bill_no') or f"PH_{b.get('Bill_id')}"
                if search_bill and search_bill.lower() not in b_no.lower():
                    continue

                b_ip = str(b.get('inpatient_number') or '').strip()
                raw_date = b.get('bill_date') or b.get('created_date')
                b_dt = dispatch_dates.get(b_no)
                if not b_dt:
                    if isinstance(raw_date, datetime):
                        b_dt = raw_date
                    elif isinstance(raw_date, str):
                        try:
                            b_dt = datetime.fromisoformat(raw_date.replace('Z', '+00:00'))
                        except Exception:
                            b_dt = parse_date(raw_date[:10])

                # Apply date filters
                if adm_day_start and b_dt and (b_ip != target_ip):
                    b_check_date = b_dt.date() if hasattr(b_dt, 'date') else (parse_date(str(b_dt)[:10]).date() if parse_date(str(b_dt)[:10]) else None)
                    adm_check_date = adm_day_start.date() if hasattr(adm_day_start, 'date') else (parse_date(str(adm_day_start)[:10]).date() if parse_date(str(adm_day_start)[:10]) else None)
                    if b_check_date and adm_check_date and b_check_date < adm_check_date:
                        continue

                if apply_dates and dt_start and b_dt:
                    b_date_only = b_dt.date() if hasattr(b_dt, 'date') else (parse_date(str(b_dt)[:10]).date() if parse_date(str(b_dt)[:10]) else None)
                    s_date_only = dt_start.date() if hasattr(dt_start, 'date') else (parse_date(str(dt_start)[:10]).date() if parse_date(str(dt_start)[:10]) else None)
                    e_date_only = dt_end.date() if hasattr(dt_end, 'date') else (parse_date(str(dt_end)[:10]).date() if parse_date(str(dt_end)[:10]) else None)
                    if b_date_only and s_date_only and e_date_only:
                        if not (s_date_only <= b_date_only <= e_date_only):
                            continue

                b_date_str = b_dt.strftime("%d/%m/%Y") if b_dt else ""

                # Check if this bill originated from a ward request with specific dispatched items
                allowed_ids = wr_dispatch_map.get(b_no)

                raw_items = b.get('medicine_particulars') or b.get('items') or []
                items_list = []
                tax_slab_map = {}
                b_taxable_tot = 0.0
                b_cgst_tot = 0.0
                b_sgst_tot = 0.0
                b_net_tot = 0.0

                for itm in raw_items:
                    it_id = itm.get('item_id')
                    if allowed_ids and it_id not in allowed_ids:
                        continue

                    # If dispatched_qty is explicitly specified and <= 0, item was NOT dispatched in this bill!
                    if itm.get('dispatched_qty') is not None:
                        qty = clean_num(itm.get('dispatched_qty'))
                    else:
                        qty = clean_num(itm.get('qty') or itm.get('quantity') or 0)

                    if qty <= 0:
                        continue

                    # If an item was not billed (no batch and no total/price and not dispatched), skip it
                    if not itm.get('batch_number') and not itm.get('batch') and itm.get('total') is None and itm.get('calculated_price') is None and itm.get('price') is None and itm.get('mrp') is None:
                        continue

                    try:
                        it_id_int = int(it_id) if it_id is not None else None
                    except (ValueError, TypeError):
                        it_id_int = None

                    im_doc = item_master_map.get(it_id_int) or item_master_map.get(str(it_id), {})
                    batch = str(itm.get('batch_number') or itm.get('batch') or '').strip()
                    stk_doc = stock_map.get((it_id_int, batch))
                    stk_fallback = stock_item_fallback.get(it_id_int, {})

                    part_name = itm.get('item_name') or itm.get('name') or im_doc.get('item_name') or "MEDICINE"

                    raw_price = itm.get('mrp') or itm.get('price')
                    if raw_price is not None and str(raw_price).strip() != "":
                        price = clean_num(raw_price)
                    elif stk_doc and stk_doc.get('mrp') is not None:
                        price = clean_num(stk_doc.get('mrp'))
                    elif stk_fallback.get('mrp') is not None:
                        price = clean_num(stk_fallback.get('mrp'))
                    elif stk_doc and stk_doc.get('Selling_Price') is not None:
                        price = clean_num(stk_doc.get('Selling_Price'))
                    elif stk_fallback.get('Selling_Price') is not None:
                        price = clean_num(stk_fallback.get('Selling_Price'))
                    else:
                        price = 0.0

                    calc_price = round(price * qty, 2)

                    # Expiry resolution from item, or stock batch, or fallback
                    exp_raw = itm.get('expiry_date') or itm.get('expiry') or (stk_doc.get('expiry_date') if stk_doc else None) or stk_fallback.get('expiry_date')
                    exp_str = "-"
                    if isinstance(exp_raw, datetime):
                        exp_str = exp_raw.strftime("%m/%Y")
                    elif exp_raw:
                        exp_str = str(exp_raw)[:10]

                    hsn = str(itm.get('hsn_code') or itm.get('hsn') or im_doc.get('hsn') or "300490").strip() or "300490"

                    # Check if item has explicitly stored taxable_value and total
                    stored_taxable = itm.get('taxable_value') or itm.get('product_value')
                    stored_cgst = itm.get('CGST_Amt')
                    stored_sgst = itm.get('SGST_Amt')
                    stored_total = itm.get('total') or itm.get('total_amount')

                    # Pharmacy medicines standard: 2.5% CGST + 2.5% SGST = 5% GST (or exact batch stock / itm)
                    cgst_pct = clean_num(itm.get('cgst_pct') or itm.get('CGST_Percentage') or (stk_doc.get('CGST_Percentage') if stk_doc else None) or 2.5)
                    sgst_pct = clean_num(itm.get('sgst_pct') or itm.get('SGST_Percentage') or (stk_doc.get('SGST_Percentage') if stk_doc else None) or 2.5)
                    tot_tax_pct = (cgst_pct + sgst_pct) / 100.0

                    if stored_taxable is not None and stored_total is not None:
                        taxable = round(clean_num(stored_taxable), 2)
                        cgst = round(clean_num(stored_cgst) if stored_cgst is not None else (taxable * (cgst_pct / 100.0)), 2)
                        sgst = round(clean_num(stored_sgst) if stored_sgst is not None else (taxable * (sgst_pct / 100.0)), 2)
                        item_amt = round(clean_num(stored_total), 2)
                    else:
                        # In Hospital Pharmacy MRP billing, calc_price is the tax-inclusive retail price
                        # Back out the taxable base without double taxation
                        if tot_tax_pct > 0:
                            approx_taxable = round(calc_price / (1.0 + tot_tax_pct), 2)
                            cgst = round(approx_taxable * (cgst_pct / 100.0), 2)
                            sgst = round(approx_taxable * (sgst_pct / 100.0), 2)
                            gst = round(cgst + sgst, 2)
                            taxable = round(calc_price - gst, 2)
                            item_amt = calc_price
                        else:
                            taxable = calc_price
                            cgst = 0.0
                            sgst = 0.0
                            item_amt = calc_price

                    b_taxable_tot += taxable
                    b_cgst_tot += cgst
                    b_sgst_tot += sgst
                    b_net_tot += item_amt

                    slab_key = f"{int(cgst_pct + sgst_pct)}%"
                    if slab_key not in tax_slab_map:
                        tax_slab_map[slab_key] = {"tax_slab": slab_key, "taxable_value": 0.0, "cgst": 0.0, "sgst": 0.0, "total_tax": 0.0}

                    tax_slab_map[slab_key]["taxable_value"] += taxable
                    tax_slab_map[slab_key]["cgst"] += cgst
                    tax_slab_map[slab_key]["sgst"] += sgst
                    tax_slab_map[slab_key]["total_tax"] += (cgst + sgst)

                    row_item = {
                        "sl_no": len(items_list) + 1,
                        "bill_date": b_date_str,
                        "bill_no": b_no,
                        "uhid": target_uhid,
                        "ip_number": target_ip,
                        "qty": int(qty),
                        "particulars": part_name,
                        "batch": batch,
                        "expiry": exp_str,
                        "rate": round(price, 2) if price > 0 else (round(item_amt , 2) if qty > 0 else 0.0),
                        "price": round(price, 2) if price > 0 else (round(item_amt , 2) if qty > 0 else 0.0),
                        "amount": item_amt,
                        "hsn": hsn,
                        "cgst_pct": cgst_pct,
                        "cgst": cgst,
                        "cgst_amt": cgst,
                        "sgst_pct": sgst_pct,
                        "sgst": sgst,
                        "sgst_amt": sgst,
                        "taxable_amt": taxable
                    }
                    items_list.append(row_item)
                    f_items.append(row_item)

                if not items_list:
                    continue

                b_taxable_tot = round(b_taxable_tot, 2)
                b_cgst_tot = round(b_cgst_tot, 2)
                b_sgst_tot = round(b_sgst_tot, 2)
                b_gst_tot = round(b_cgst_tot + b_sgst_tot, 2)
                b_net_tot = round(b_net_tot, 2)

                # Calculate actual discount
                items_disc = round(sum(clean_num(itm.get('discount_amount') or itm.get('discount') or 0) for itm in (b.get('medicine_particulars') or b.get('items') or [])), 2)
                overall_disc = clean_num(b.get('overall_discount_amount') or (b.get('overall_discount_value') if str(b.get('overall_discount_type')).lower() == 'amount' else 0))
                stored_net = clean_num(b.get('net_amount'))

                # If stored_net matches the gross item total within rounding (e.g. 306.0 vs 305.70),
                # it proves NO discount was applied to this bill regardless of any stale/dirty discount fields
                if stored_net > 0 and abs(stored_net - b_net_tot) <= 2.0:
                    b_disc = 0.0
                    bill_final_net = stored_net
                elif items_disc > 0 or overall_disc > 0:
                    b_disc = min(b_net_tot, round(items_disc + overall_disc, 2))
                    expected_net = round(b_net_tot - b_disc, 2)
                    bill_final_net = stored_net if (stored_net > 0 and abs(stored_net - expected_net) <= 2.0) else expected_net
                elif clean_num(b.get('discount_amount')) > 0 and stored_net > 0 and stored_net < (b_net_tot - 0.5):
                    b_disc = round(b_net_tot - stored_net, 2)
                    bill_final_net = stored_net
                else:
                    b_disc = 0.0
                    # If allowed_ids filtered a parent ward-request doc, stored_net may be the un-split request total
                    if allowed_ids and stored_net > (b_net_tot + 5.0):
                        bill_final_net = b_net_tot
                    else:
                        bill_final_net = stored_net if stored_net > 0 else b_net_tot

                tax_grand += b_taxable_tot
                cgst_grand += b_cgst_tot
                sgst_grand += b_sgst_tot
                net_grand += bill_final_net

                b_out.append({
                    "bill_no": b_no,
                    "bill_date": b_date_str,
                    "uhid": target_uhid,
                    "ip_number": target_ip,
                    "payment_mode": b.get('payment_mode') or "Credit",
                    "billing_mode": b.get('billing_mode') or "IP CREDIT",
                    "items": items_list,
                    "tax_summary": list(tax_slab_map.values()),
                    "taxable_amt": b_taxable_tot,
                    "cgst_amt": b_cgst_tot,
                    "sgst_amt": b_sgst_tot,
                    "total_gst": b_gst_tot,
                    "discount_amount": b_disc,
                    "net_amount": bill_final_net,
                    "bill_total": b_net_tot,
                    "bill_net": bill_final_net,
                    "sort_key": b_dt.replace(tzinfo=None) if (b_dt and hasattr(b_dt, 'tzinfo') and b_dt.tzinfo) else (b_dt or datetime.min)
                })

            b_out.sort(key=lambda x: (x["sort_key"], x["bill_no"]))
            for bo in b_out:
                if "sort_key" in bo:
                    del bo["sort_key"]

            return b_out, f_items, round(tax_grand, 2), round(cgst_grand, 2), round(sgst_grand, 2), round(net_grand, 2)

        bills_output, all_flattened_items, tot_taxable_grand, tot_cgst_grand, tot_sgst_grand, tot_net_grand = build_bills(apply_dates=True)

        return Response({
            "success": True,
            "message": "Success",
            "report_title": "PATIENT WISE PHARMACY IP BILL DETAILED",
            "patient_info": patient_info,
            "bills": bills_output,
            "data": all_flattened_items,
            "items": all_flattened_items,
            "grand_total": tot_net_grand,
            "summary": {
                "taxable_amount": tot_taxable_grand,
                "cgst_amount": tot_cgst_grand,
                "sgst_amount": tot_sgst_grand,
                "total_gst": round(tot_cgst_grand + tot_sgst_grand, 2),
                "gross_amount": tot_net_grand,
                "net_amount": tot_net_grand
            }
        }, status=status.HTTP_200_OK)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"success": False, "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


        return Response({"success": False, "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)




# ─────────────────────────────────────────────────────────────────────────────
# 2. LAB ABSTRACT REPORT DETAILED API
# ─────────────────────────────────────────────────────────────────────────────
@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def lab_abstract_api(request):
    """
    Returns Lab Abstract Report Detailed voucher matching Lab Abstract Report Detailed.pdf.
    Filters: ip_number, uhid, from_date, to_date.
    NO fallback data: returns empty list if no records exist in DB.
    """
    client, hms_db, global_db = get_db()
    try:
        ip_number = request.GET.get('ip_number', '').strip()
        uhid = request.GET.get('uhid', '').strip()
        from_date_str = request.GET.get('from_date') or request.GET.get('start_date')
        to_date_str = request.GET.get('to_date') or request.GET.get('end_date')

        search_term = ip_number or uhid
        if not search_term:
            return Response({
                "success": True,
                "message": "No record found",
                "report_title": "Lab Abstract Report Detailed",
                "patient_info": None,
                "patient": None,
                "data": [],
                "items": [],
                "total_amount": 0.0,
                "summary": {}
            }, status=status.HTTP_200_OK)

        # 1. Resolve Admission & Patient Info (prioritize ipNumber over uhid to avoid cross-patient collisions)
        adm = None
        ip_lookup = ip_number or search_term
        if ip_lookup:
            adm = hms_db['hospital_admission'].find_one(
                {"$or": [
                    {"ipNumber": ip_lookup},
                    {"ipNumber": re.compile(f"^{re.escape(ip_lookup)}$", re.IGNORECASE)}
                ]},
                sort=[("admissionDateTime", -1)]
            )
        if not adm:
            uhid_lookup = uhid or search_term
            if uhid_lookup:
                adm = hms_db['hospital_admission'].find_one(
                    {"$or": [
                        {"uhid": uhid_lookup},
                        {"uhid": re.compile(f"^{re.escape(uhid_lookup)}$", re.IGNORECASE)}
                    ]},
                    sort=[("admissionDateTime", -1)]
                )

        target_ip = (adm.get('ipNumber') if adm else '') or ip_number or ''
        target_uhid = (adm.get('uhid') if adm else '') or uhid or (search_term if not adm else '')

        pat = None
        if target_uhid:
            pat = hms_db['hospital_patient'].find_one({
                "$or": [
                    {"uhid": target_uhid},
                    {"uhid": re.compile(f"^{re.escape(target_uhid)}$", re.IGNORECASE)}
                ]
            })
        elif target_ip:
            pat = hms_db['hospital_patient'].find_one({
                "$or": [
                    {"uhid": target_ip},
                    {"uhid": re.compile(f"^{re.escape(target_ip)}$", re.IGNORECASE)}
                ]
            })

        pname = f"{pat.get('firstName', '')} {pat.get('lastName', '')}".strip() if pat else (adm.get('patientName', '') if adm else '')
        fallback_doc = (pat.get('doctorName') if pat else '') or ''
        doc_raw = (adm.get('admittingDoctor') if adm else '') or (adm.get('consultingDoctor') if adm else '') or fallback_doc
        doc_name = resolve_doctor_display_name(doc_raw, global_db, fallback_name=fallback_doc)
        comp_name = (adm.get('insurance_company') if adm else '') or (pat.get('company_name') if pat else '') or ''

        raw_age = (pat.get('age') if pat else None) if (pat and pat.get('age') is not None) else (adm.get('age') if adm else None)
        age_str = ""
        if raw_age is not None and str(raw_age).strip() != "":
            try:
                f_age = float(raw_age)
                age_str = str(int(f_age)) if f_age.is_integer() else str(f_age)
            except Exception:
                age_str = str(raw_age).strip()
        gender_str = str((pat.get('gender') or pat.get('sex') if pat else '') or (adm.get('gender') or adm.get('sex') if adm else '') or '').strip()
        if age_str and gender_str:
            age_gender = f"{age_str} / {gender_str}"
        else:
            age_gender = age_str or gender_str or ""

        def _fmt_ist_date(val):
            if not val:
                return ""
            if isinstance(val, datetime):
                return (val + timedelta(hours=5, minutes=30)).strftime("%d/%m/%Y")
            return str(val).strip()[:10]

        adm_dt = adm.get('admissionDateTime') if adm else None
        dis_dt = adm.get('dischargeDateTime') if adm else None
        if not dis_dt and target_ip:
            dis_doc = hms_db['hospital_dischargebilling'].find_one(
                {"$or": [{"ip_number": target_ip}, {"ipNumber": target_ip}], "is_cancelled": {"$ne": True}},
                {"dischargeDateTime": 1, "discharge_date": 1, "_id": 0}
            )
            if dis_doc:
                dis_dt = dis_doc.get('dischargeDateTime') or dis_doc.get('discharge_date')

        admitted_date_str = _fmt_ist_date(adm_dt)
        discharge_date_str = _fmt_ist_date(dis_dt)

        patient_info = {
            "patient_name": pname,
            "ip_number": target_ip,
            "op_number": target_uhid,
            "uhid": target_uhid,
            "age": age_str,
            "gender": gender_str,
            "age_gender": age_gender,
            "admitted_date": admitted_date_str,
            "admission_date": admitted_date_str,
            "discharge_date": discharge_date_str,
            "doctor_name": doc_name,
            "doctor": doc_name,
            "company": comp_name,
            "company_name": comp_name,
            "insurance_company": comp_name
        }

        # 2. Query Bills for this IP Admission
        dt_start = parse_date(from_date_str)
        dt_end = parse_date(to_date_str, is_end=True)

        bills = []
        if target_ip:
            ip_q = {"$or": [{"ipNumber": target_ip}, {"ip_number": target_ip}]}
            if dt_start and dt_end:
                ip_q_dated = dict(ip_q)
                ip_q_dated["investBillDate"] = {"$gte": dt_start, "$lte": dt_end}
                bills = list(hms_db['hospital_investbilling'].find(ip_q_dated))

            # Fallback to all admission bills if date filter yields 0
            if not bills:
                bills = list(hms_db['hospital_investbilling'].find(ip_q))

        if not bills and target_uhid:
            uhid_q = {"uhid": target_uhid}
            if dt_start and dt_end:
                uhid_q["investBillDate"] = {"$gte": dt_start, "$lte": dt_end}
            elif adm and adm.get('admissionDateTime'):
                uhid_q["investBillDate"] = {"$gte": adm.get('admissionDateTime')}
            bills = list(hms_db['hospital_investbilling'].find(uhid_q))

        # Sort bills chronologically then by bill number
        bills.sort(key=lambda b: (str(b.get('investBillDate', ''))[:10], str(b.get('investBillNo', ''))))

        # Fetch NABH rate mapping from hospital_lab_nabh_rate (same logic as discharge billing)
        lab_map_tid = {}
        lab_map_code = {}
        lab_map_name = {}
        try:
            for n_doc in hms_db['hospital_lab_nabh_rate'].find(
                {}, {"_id": 0, "test_id": 1, "nabh_code": 1, "nabh_rate": 1, "non_nabh_rate": 1, "test_name": 1, "name": 1}
            ):
                tid = n_doc.get("test_id")
                if isinstance(tid, list):
                    for t in tid:
                        if t is not None and str(t).strip():
                            lab_map_tid[str(t).strip()] = n_doc
                elif tid is not None and str(tid).strip():
                    lab_map_tid[str(tid).strip()] = n_doc

                c = str(n_doc.get("nabh_code") or "").strip().upper()
                if c and c not in lab_map_code:
                    lab_map_code[c] = n_doc

                tname = str(n_doc.get("test_name") or n_doc.get("name") or "").strip()
                if tname:
                    norm_t = re.sub(r"[^a-zA-Z0-9]", "", tname.lower())
                    if norm_t and norm_t not in lab_map_name:
                        lab_map_name[norm_t] = n_doc
        except Exception as e:
            print(f"Error querying hospital_lab_nabh_rate in lab_abstract_api: {e}")

        records = []
        sno = 1
        tot_amt = 0.0

        for b in bills:
            if b.get('is_cancelled') is True or b.get('is_deleted') is True:
                continue
            b_no = b.get('investBillNo') or b.get('bill_no') or b.get('billTypeNo') or f"INV262700{sno}"
            b_date = b.get('investBillDate') or b.get('bill_date')
            b_date_str = b_date.strftime("%d/%m/%Y") if isinstance(b_date, datetime) else str(b_date)[:10]

            raw_items = b.get('item') or b.get('items') or []
            if isinstance(raw_items, str):
                try:
                    raw_items = json.loads(raw_items)
                except Exception:
                    raw_items = []

            for it in raw_items:
                if not isinstance(it, dict) or it.get('is_deleted') is True:
                    continue
                item_status = str(it.get('status') or '').strip().lower()
                if item_status in ('cancelled', 'rejected'):
                    continue
                btype = str(it.get('billTypeNo') or b.get('billTypeNo') or '').strip().upper()
                # Filter: All Lab bill types (LAB01, LAB02, LAB03, RLAB01, CLL01)
                if not (btype.startswith('LAB') or btype in ('RLAB01', 'CLL01')):
                    continue

                item_name = (it.get('itemName') or it.get('item_name') or "DIAGNOSTIC TEST").strip()
                if item_name.endswith(' REPORT'):
                    item_name = item_name[:-7].strip()
                billing_item_name = item_name

                cost = clean_num(it.get('price') or it.get('rate') or 0.0)
                qty = clean_num(it.get('quantity') or it.get('qty') or 1) or 1
                raw_total = clean_num(it.get('total') or 0.0)
                if cost <= 0 and raw_total > 0:
                    cost = round(raw_total / qty, 2)

                # Resolve NABH code & name strictly from item.nabh_code -> hospital_lab_nabh_rate.nabh_code;
                # if item has no nabh_code or it is not in hospital_lab_nabh_rate, fallback to "-".
                raw_nabh_code = str(it.get('nabh_code') or '').strip()
                matched_rec = lab_map_code.get(raw_nabh_code.upper()) if raw_nabh_code else None

                if matched_rec and matched_rec.get("nabh_code"):
                    nabh_code = str(matched_rec.get("nabh_code")).strip()
                    lab_name = matched_rec.get("test_name") or matched_rec.get("name")
                    if lab_name: 
                        item_name = str(lab_name).strip()
                else:
                    nabh_code = "-"

                amt = round(raw_total if (raw_total > 0 and cost <= 0) else (cost * qty), 2)

                records.append({
                    "slno": sno,
                    "bill_date": b_date_str,
                    "bill_number": b_no,
                    "itemname": item_name,
                    "billing_itemname": billing_item_name,
                    "nabh_code": nabh_code,
                    "qty": int(qty) if qty == int(qty) else round(qty, 2),
                    "item_cost": cost,
                    "bill_amount": amt,
                    "billTypeNo": btype
                })
                tot_amt += amt
                sno += 1

        tot_amt = round(tot_amt, 2)

        return Response({
            "success": True,
            "message": "Success" if records else "No record found",
            "report_title": "Lab Abstract Report Detailed",
            "patient_info": patient_info,
            "patient": patient_info,
            "data": records,
            "items": records,
            "total_amount": tot_amt,
            "summary": {
                "total_tests": len(records),
                "total_amount": tot_amt
            }
        }, status=status.HTTP_200_OK)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"success": False, "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


        return Response({"success": False, "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

# Alias for backwards compatibility with urls.py
lab_abstract_report_api = lab_abstract_api




# ─────────────────────────────────────────────────────────────────────────────
# 3. CURRENT OCCUPANCY LIST (COMPANYWISE) API
# ─────────────────────────────────────────────────────────────────────────────
@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def occupancy_company_wise_api(request):
    """
    Returns Current occupancy list (companywise) matching Current occupancy list (companywise).pdf.
    Filters: company_name, outlet_name.
    Optimized for sub-second execution with batch Mongo queries and projections.
    """
    client, hms_db, global_db = get_db()
    try:
        company_filter = request.GET.get('company_name', 'ALL').strip()
        outlet_filter = request.GET.get('outlet_name', 'ALL').strip()

        # Discharged IP check from hospital_dischargebilling
        dis_docs = list(hms_db['hospital_dischargebilling'].find({'is_cancelled': False}, {'ip_number': 1, 'ipNumber': 1, 'inpatient_number': 1}))
        discharged_ips = set()
        for d in dis_docs:
            for k in ['ip_number', 'ipNumber', 'inpatient_number']:
                val = str(d.get(k) or '').strip()
                if val:
                    discharged_ips.add(val)

        # Query active admitted inpatients from MongoDB
        query = {"is_discharged": False}
        fields = {
            "ipNumber": 1, "uhid": 1, "patientName": 1, "company_name": 1,
            "insurance_company": 1, "company_code": 1, "companyCode": 1,
            "admissionDateTime": 1, "created_date": 1, "is_discharged": 1,
            "is_admitted": 1, "is_cancelled": 1, "ward_status": 1,
            "roomNumber": 1, "bedNumber": 1, "room_details": 1, "outlet_code": 1
        }
        live_admissions = list(hms_db['hospital_admission'].find(query, fields))

        # Insurance providers mapping
        ins_docs = list(hms_db['hospital_insuranceprovider'].find({}, {"company_code": 1, "company_name": 1}))
        ins_code_map = {str(p.get("company_code")): p.get("company_name") for p in ins_docs if p.get("company_code")}

        # Batch fetch patient demographics to avoid N+1 queries
        uhids = list(set([a.get('uhid') for a in live_admissions if a.get('uhid')]))
        pat_map = {}
        if uhids:
            pat_cursor = hms_db['hospital_patient'].find(
                {"uhid": {"$in": uhids}},
                {"uhid": 1, "firstName": 1, "lastName": 1, "age": 1, "gender": 1,
                 "fatherName": 1, "husbandName": 1, "permanent_address": 1, "guardian_name": 1}
            )
            for p in pat_cursor:
                pat_map[p.get('uhid')] = p

        def is_company_match(filter_val, cname, comp_code='', ins_val=''):
            if not filter_val or filter_val.strip().upper() in ('ALL', 'ALL COMPANIES', ''):
                return True
            f = filter_val.strip().upper()
            c = cname.strip().upper()
            if f == c:
                return True
            if f in ['PRIVATE / CASH', 'PRIVATE/CASH', 'PRIVATE', 'CASH']:
                return c in ['PRIVATE / CASH', 'PRIVATE/CASH', 'PRIVATE', 'CASH']
            if 'CGHS' in f:
                if 'CGHS' not in c: return False
                if 'CREDIT' in f: return 'CREDIT' in c
                if 'CASH' in f: return 'CASH' in c
                return True
            if ('M.A.' in f or 'MEDI ASSIST' in f) and ('GOVT' in f and 'GOVT' in c):
                return True
            if ('M.A.' in f or 'MEDI ASSIST' in f) and ('PENSIONER' in f and 'PENSIONER' in c):
                return True
            if 'STAR HEALTH' in f and 'STAR HEALTH' in c:
                return True
            if 'RAILWAY' in f and 'RAILWAY' in c:
                return True
            if comp_code and f == comp_code.upper():
                return True
            if ins_val and f == ins_val.upper():
                return True
            return f in c or c in f

        raw_occupancy = []
        all_active_companies = set()

        for adm in live_admissions:
            ip_val = str(adm.get('ipNumber') or '').strip()
            if not ip_val or ip_val in discharged_ips:
                continue
            if adm.get('is_discharged') in (True, 'True', 'true', 1, '1'):
                continue
            if adm.get('is_admitted') in (False, 'False', 'false', 0, '0'):
                continue
            if adm.get('is_cancelled') in (True, 'True', 'true', 1, '1'):
                continue
            w_status = str(adm.get('ward_status') or '').strip().lower()
            if any(k in w_status for k in ['discharg', 'billed', 'clearance', 'settled', 'completed']):
                continue

            # Outlet filter
            if outlet_filter and outlet_filter.upper() != 'ALL':
                outl_u = outlet_filter.upper()
                adm_outl = str(adm.get('outlet_code') or '').upper()
                if outl_u in ['MAIN', 'OLET003'] and 'OLET003' not in adm_outl and 'MAIN' not in adm_outl:
                    continue
                elif outl_u in ['ANNEX', 'OLET004'] and 'OLET004' not in adm_outl and 'ANNEX' not in adm_outl:
                    continue
                elif outl_u not in ['MAIN', 'OLET003', 'ANNEX', 'OLET004'] and outl_u not in adm_outl:
                    continue

            ins_val = str(adm.get('insurance_company') or '').strip()
            comp_name = str(adm.get('company_name') or '').strip()
            comp_code = str(adm.get('company_code') or adm.get('companyCode') or '').strip()

            cname = None
            if comp_name and not comp_name.isdigit() and comp_name not in ins_code_map:
                cname = comp_name
            elif ins_val and not ins_val.isdigit() and ins_val not in ins_code_map:
                cname = ins_val
            elif ins_val and ins_code_map.get(ins_val):
                cname = ins_code_map[ins_val]
            elif comp_code and ins_code_map.get(comp_code):
                cname = ins_code_map[comp_code]
            elif comp_name:
                cname = comp_name
            elif ins_val:
                cname = ins_val
            else:
                cname = 'PRIVATE / CASH'

            cname = str(cname).strip() or 'PRIVATE / CASH'
            if cname == 'N': cname = 'PRIVATE / CASH'

            all_active_companies.add(cname)

            if not is_company_match(company_filter, cname, comp_code, ins_val):
                continue

            uhid = adm.get('uhid')
            pat = pat_map.get(uhid)

            pname = f"{pat.get('firstName', '')} {pat.get('lastName', '')}".strip() if pat else (adm.get('patientName') or '')
            age_gender = f"{pat.get('age', '')} Yrs / {pat.get('gender', '')}".strip(' /') if pat else ""
            rel_name = pat.get('fatherName') or pat.get('husbandName') or pat.get('guardian_name') if pat else ''
            rel = f"S/o / W/o / C/o {rel_name}".strip() if rel_name else ""
            addr = pat.get('permanent_address', '') if pat else ""

            adm_dt = adm.get('admissionDateTime') or adm.get('created_date')
            adm_dt_str = adm_dt.strftime("%d/%m/%Y") if isinstance(adm_dt, datetime) else str(adm_dt or '')[:10]

            # Room details
            active_room = None
            r_details = adm.get('room_details') or []
            if isinstance(r_details, list):
                for r in r_details:
                    if isinstance(r, dict) and r.get('is_roomActive'):
                        active_room = r
                        break
                if not active_room and r_details and isinstance(r_details[-1], dict):
                    active_room = r_details[-1]

            room_no = (active_room.get('roomNo') if active_room else None) or adm.get('roomNumber') or 'General'
            bed_no = (active_room.get('bedNo') if active_room else None) or adm.get('bedNumber') or ''
            room_display = f"{room_no} / {bed_no}" if bed_no else str(room_no)

            r_str = str(room_no).upper()
            if 'MICU' in r_str: floor = "MICU"
            elif 'SICU' in r_str: floor = "SICU"
            elif 'ICU' in r_str: floor = "ICU"
            elif 'DAY' in r_str: floor = "DAY CARE"
            elif r_str.startswith('1') or 'S-1' in r_str or 'SR-1' in r_str or '1ST' in r_str: floor = "1ST FLOOR"
            elif r_str.startswith('2') or 'S-2' in r_str or 'SR-2' in r_str or '2ND' in r_str: floor = "2ND FLOOR"
            elif r_str.startswith('3') or 'S-3' in r_str or 'SR-3' in r_str or '3RD' in r_str: floor = "3RD FLOOR"
            elif r_str.startswith('4') or 'S-4' in r_str or 'SR-4' in r_str or '4TH' in r_str: floor = "4TH FLOOR"
            elif r_str.startswith('5') or 'S-5' in r_str or 'SR-5' in r_str or '5TH' in r_str: floor = "5TH FLOOR"
            else: floor = "GENERAL WARD"

            fallback_doc = (pat.get('doctorName') if pat else '') or ''
            doc_raw = adm.get('admittingDoctor') or adm.get('consultingDoctor') or fallback_doc
            doc_name = resolve_doctor_display_name(doc_raw, global_db, fallback_name=fallback_doc)

            raw_occupancy.append({
                "company_name": cname,
                "floor": floor,
                "ip_number": ip_val,
                "op_number": uhid or '',
                "patient_name": pname,
                "age_gender": age_gender,
                "relative_info": rel,
                "relation": rel,
                "address": addr,
                "admitting_date": adm_dt_str,
                "room_number": room_display,
                "doctor_name": doc_name,
                "doctor": doc_name
            })

        # Build Hierarchical structure: Company -> Floor -> items
        grouped = {}
        for r in raw_occupancy:
            comp = r['company_name']
            fl = r['floor']
            if comp not in grouped:
                grouped[comp] = {}
            if fl not in grouped[comp]:
                grouped[comp][fl] = []
            grouped[comp][fl].append(r)

        companies_list = list(hms_db['hospital_insuranceprovider'].find({}, {"company_name": 1, "_id": 0}))
        company_names = sorted(list(set([c.get('company_name') for c in companies_list if c.get('company_name')] + list(grouped.keys()))))

        return Response({
            "success": True,
            "message": "Success" if raw_occupancy else "No record found",
            "report_title": "Current occupancy list (companywise)",
            "columns": ["OPNUMBER", "PATIENT NAME", "AGE/GENDER", "RELATION", "ADDRESS", "ADMITTING DATE", "ROOM/BED NUMBER"],
            "data": raw_occupancy,
            "grouped_data": grouped,
            "companies": company_names,
            "total_occupied_beds": len(raw_occupancy),
            "total_beds_occupied": len(raw_occupancy)
        }, status=status.HTTP_200_OK)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"success": False, "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


        return Response({"success": False, "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)




# ─────────────────────────────────────────────────────────────────────────────
# 4. INSURANCE BILLS STATUS API
# ─────────────────────────────────────────────────────────────────────────────
@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def insurance_bills_status_api(request):
    """
    Returns Insurance Bills Status Report matching Insurance Bills Status.pdf.
    Filters: from_date, to_date, company_name.
    Joins hospital_patient, hospital_admission, hospital_insurancemembervisit,
    hospital_insurancemember, and hospital_insuranceclaim for complete patient & company details.
    """
    client, hms_db, global_db = get_db()
    try:
        from_date_str = request.GET.get('from_date') or request.GET.get('start_date')
        to_date_str = request.GET.get('to_date') or request.GET.get('end_date')
        company_filter = (request.GET.get('company_name') or 'ALL').strip()

        dt_start = parse_date(from_date_str)
        dt_end = parse_date(to_date_str, is_end=True)

        est_cond = {
            "$or": [
                {"status": {"$ne": "Estimate"}},
                {"status": "Estimate", "insurance_bill_number": {"$exists": True, "$nin": [None, "", "-", "None", "null", "N", "Y"]}},
            ]
        }
        if dt_start and dt_end:
            dt_start_utc = dt_start - timedelta(hours=5, minutes=30)
            dt_end_utc = dt_end - timedelta(hours=5, minutes=30)
            query = {
                "$and": [
                    est_cond,
                    {
                        "$or": [
                            {"bill_date": {"$gte": dt_start_utc, "$lte": dt_end_utc}},
                            {"created_date": {"$gte": dt_start_utc, "$lte": dt_end_utc}},
                        ]
                    },
                ]
            }
        else:
            query = est_cond

        proj_dbill = {
            "uhid": 1, "ip_number": 1, "ipNumber": 1, "bill_no": 1, "bill_id": 1, "bill_date": 1, "created_date": 1,
            "patient_name": 1, "company_name": 1, "insurance_company": 1, "total_amount": 1, "net_amount": 1,
            "advance_amount": 1, "paid_amount": 1, "settled_amount": 1, "disallowed_amount": 1, "due_amount": 1,
            "tds": 1, "tds_amount": 1, "paid_by_patient": 1, "despatch_date": 1, "settlement_date": 1,
            "settlement_duration": 1, "id_card_number": 1, "service_number": 1, "claim_number": 1,
            "place": 1, "insurance_bill_number": 1, "sh_bill_no": 1, "sh_bill_number": 1, "bill_number": 1,
            "is_insurance_bill": 1, "customer_type": 1, "payment_method": 1, "admissionDateTime": 1, "admission_date": 1,
            "dischargeDateTime": 1, "discharge_date": 1, "status": 1, "old_billno": 1, "is_cancelled": 1, "_id": 0
        }
        bills = list(hms_db['hospital_dischargebilling'].find(query, proj_dbill).sort([("bill_date", -1), ("_id", -1)]))

        uhids = list({str(b.get('uhid') or '').strip() for b in bills if b.get('uhid')})
        ip_nos = list({str(b.get('ip_number') or b.get('ipNumber') or '').strip() for b in bills if (b.get('ip_number') or b.get('ipNumber'))})
        bill_nos = list({str(b.get('bill_no') or b.get('bill_id') or '').strip() for b in bills if (b.get('bill_no') or b.get('bill_id'))})

        pat_map = {}
        if uhids:
            for p in hms_db['hospital_patient'].find({"uhid": {"$in": uhids}}, {"uhid": 1, "firstName": 1, "lastName": 1, "salutation": 1, "company_name": 1, "company_code": 1, "city": 1, "district": 1, "permanent_address": 1, "_id": 0}):
                u = str(p.get('uhid') or '').strip()
                if u:
                    pat_map[u] = p

        adm_by_ip, adm_by_uhid = {}, {}
        if ip_nos or uhids:
            adm_q = {"$or": []}
            if ip_nos:
                adm_q["$or"].extend([{"ipNumber": {"$in": ip_nos}}, {"ip_number": {"$in": ip_nos}}])
            if uhids:
                adm_q["$or"].append({"uhid": {"$in": uhids}})
            for a in hms_db['hospital_admission'].find(adm_q, {"ipNumber": 1, "ip_number": 1, "uhid": 1, "insurance_company": 1, "company_name": 1, "company_code": 1, "patientName": 1, "admissionDateTime": 1, "dischargeDateTime": 1, "_id": 0}):
                ipk = str(a.get('ipNumber') or a.get('ip_number') or '').strip()
                uk = str(a.get('uhid') or '').strip()
                if ipk:
                    adm_by_ip[ipk] = a
                if uk and uk not in adm_by_uhid:
                    adm_by_uhid[uk] = a

        visit_by_bno, visit_by_uhid = {}, {}
        if bill_nos or uhids:
            vq = {"$or": []}
            if bill_nos:
                vq["$or"].append({"bill_number": {"$in": bill_nos}})
            if uhids:
                vq["$or"].append({"uhid": {"$in": uhids}})
            for v in hms_db['hospital_insurancemembervisit'].find(vq, {"bill_number": 1, "uhid": 1, "sh_company_code": 1, "company_name": 1, "sh_bill_no": 1, "insurance_bill_no": 1, "claim_reference": 1, "card_no": 1, "service_no": 1, "place": 1, "_id": 0}).sort([("visit_date", -1), ("created_date", -1)]):
                vb = str(v.get('bill_number') or '').strip()
                vu = str(v.get('uhid') or '').strip()
                if vb and vb not in visit_by_bno:
                    visit_by_bno[vb] = v
                if vu and vu not in visit_by_uhid:
                    visit_by_uhid[vu] = v

        mem_by_uhid = {}
        if uhids:
            for m in hms_db['hospital_insurancemember'].find({"uhid": {"$in": uhids}}, {"uhid": 1, "insurance_type": 1, "scheme_category": 1, "card_no": 1, "service_number": 1, "referral_number": 1, "_id": 0}):
                mu = str(m.get('uhid') or '').strip()
                if mu and mu not in mem_by_uhid:
                    mem_by_uhid[mu] = m

        claim_by_ip, claim_by_uhid = {}, {}
        if ip_nos or uhids:
            cq = {"is_active": {"$ne": False}, "$or": []}
            if ip_nos:
                cq["$or"].append({"ip_number": {"$in": ip_nos}})
            if uhids:
                cq["$or"].append({"uhid": {"$in": uhids}})
            for c in hms_db['hospital_insuranceclaim'].find(cq, {"ip_number": 1, "uhid": 1, "insurance_company": 1, "approved_amount": 1, "disallowed_amount": 1, "policy_no": 1, "claim_id": 1, "claim_date": 1, "approved_date": 1, "despatch_date": 1, "settlement_date": 1, "_id": 0}).sort([("claim_date", -1)]):
                cip = str(c.get('ip_number') or '').strip()
                cu = str(c.get('uhid') or '').strip()
                if cip and cip not in claim_by_ip:
                    claim_by_ip[cip] = c
                if cu and cu not in claim_by_uhid:
                    claim_by_uhid[cu] = c

        grouped = {}
        tot_bill = tot_settled = tot_tds = tot_paid = tot_disallowed = tot_due = 0.0

        def _valid_str(*vals):
            for v in vals:
                s = str(v or '').strip()
                if s and s.lower() not in ('none', 'null', 'undefined', 'n', 'y', '-', 'general', 'self', 'general ip'):
                    return s
            return ''

        for b in bills:
            uhid = str(b.get('uhid') or '').strip()
            ip_no = str(b.get('ip_number') or b.get('ipNumber') or '').strip()
            raw_bill_no = _valid_str(b.get('bill_no'), b.get('bill_number'), b.get('bill_id'), b.get('old_billno'))
            pat = pat_map.get(uhid, {})
            # Match admission, visit, and claim strictly by IP / bill number so old UHID records never bleed into unrelated bills
            adm = adm_by_ip.get(ip_no) if ip_no else (adm_by_uhid.get(uhid) or {})
            adm = adm or {}
            ins_visit = visit_by_bno.get(raw_bill_no) or {}
            sh_bill_no = _valid_str(
                b.get('insurance_bill_number'),
                b.get('sh_bill_number'),
                b.get('sh_bill_no'),
                ins_visit.get('insurance_bill_no'),
                ins_visit.get('sh_bill_no'),
                ins_visit.get('bill_number'),
                raw_bill_no,
            )
            bill_id = sh_bill_no or raw_bill_no
            if not bill_id and str(b.get('status') or '').strip().lower() == 'estimate':
                continue
            ins_visit = visit_by_bno.get(raw_bill_no) or visit_by_bno.get(bill_id) or ins_visit
            ins_mem = mem_by_uhid.get(uhid) or {}
            ins_claim = (claim_by_ip.get(ip_no) if ip_no else claim_by_uhid.get(uhid)) or {}

            # Exclude explicit cash/general bills even if patient master has an old insurance company
            is_explicit_cash = (
                b.get('is_insurance_bill') is False
                and not _valid_str(b.get('insurance_bill_number'), b.get('sh_bill_number'), b.get('sh_bill_no'), b.get('company_name'), b.get('insurance_company'))
                and str(b.get('customer_type') or '').strip().upper() in ('GENERAL', 'GENERAL IP', 'CASH', 'SELF', 'PRIVATE', '')
                and str(b.get('payment_method') or '').strip().lower() not in ('credit', 'insurance')
                and not ins_claim
                and not ins_visit
                and not _valid_str(adm.get('insurance_company'), adm.get('company_name'), adm.get('company_code'))
            )
            if is_explicit_cash:
                continue

            raw_comp = _valid_str(
                b.get('company_name'),
                b.get('insurance_company'),
                ins_claim.get('insurance_company'),
                adm.get('insurance_company'),
                adm.get('company_name'),
                adm.get('company_code'),
                ins_visit.get('sh_company_code'),
                ins_visit.get('company_name'),
            )
            if not raw_comp and b.get('is_insurance_bill') is not False:
                raw_comp = _valid_str(
                    ins_mem.get('insurance_type'),
                    ins_mem.get('scheme_category'),
                    pat.get('company_name'),
                    pat.get('company_code'),
                )
            # Align company when bill_id has an explicit prefix that is more specific (e.g. RAILWAYCTSE- with company RAILWAY)
            if bill_id and '-' in str(bill_id):
                bpfx = str(bill_id).split('-', 1)[0].strip().upper()
                if bpfx == 'RAILWAYCTSE' and (not raw_comp or raw_comp.strip().upper() == 'RAILWAY'):
                    raw_comp = 'RAILWAY CTSE'

            comp = resolve_insurance_company_name(hms_db, raw_comp) if raw_comp else ''
            if not comp or comp.lower() in ('none', 'null', 'n', 'y', '-'):
                comp = raw_comp if (raw_comp and raw_comp.lower() not in ('y', 'n')) else ''

            is_ins = bool(
                b.get('is_insurance_bill')
                or str(b.get('customer_type') or '').upper() == 'INSURANCE'
                or str(b.get('payment_method') or '').strip().lower() == 'credit'
                or ins_claim
                or ins_visit
                or comp
            )
            if not is_ins:
                continue

            comp = (comp or 'INSURANCE / CREDIT').strip().upper()

            if company_filter and company_filter.upper() != 'ALL':
                cf_up = company_filter.strip().upper()
                resolved_cf = (resolve_insurance_company_name(hms_db, company_filter) or '').strip().upper()
                if comp != cf_up and (not resolved_cf or comp != resolved_cf):
                    continue

            if comp not in grouped:
                grouped[comp] = []

            b_date = b.get('bill_date') or b.get('created_date')
            if isinstance(b_date, datetime):
                b_date_ist = b_date + timedelta(hours=5, minutes=30)
                b_date_str = b_date_ist.strftime("%d/%m/%Y")
            else:
                b_date_str = str(b_date or '')[:10]

            pname = (
                f"{pat.get('firstName', '')} {pat.get('lastName', '')}".strip()
                or str(b.get('patient_name') or '').strip()
                or str(adm.get('patientName') or '').strip()
                or str(ins_visit.get('patient_name') or '').strip()
                or 'GENERAL PATIENT'
            ).upper()

            place_val = _valid_str(
                b.get('place'),
                pat.get('city'),
                pat.get('area'),
                pat.get('district'),
                ins_mem.get('member_address_3'),
            ) or 'SALEM'

            card_no = _valid_str(
                b.get('card_number'),
                b.get('id_card_number'),
                ins_mem.get('member_number'),
                ins_visit.get('member_number'),
            ) or '-'

            service_no = _valid_str(
                b.get('service_no'),
                ins_visit.get('service_number'),
            ) or '-'

            claim_ref = _valid_str(
                b.get('claim_reference'),
                b.get('claim_number'),
                ins_claim.get('claim_id'),
                ins_visit.get('referral_number'),
            ) or '-'

            is_cancelled = bool(b.get('is_cancelled')) or str(b.get('status') or '').strip().lower() == 'cancelled'
            is_estimate = (not is_cancelled) and (str(b.get('status') or '').strip().lower() == 'estimate')
            status_val = 'CANCELLED' if is_cancelled else ('ESTIMATE / UNBILLED' if is_estimate else (_valid_str(ins_claim.get('claim_status'), b.get('status')) or 'BILLED').upper())

            b_amt = clean_num(b.get('total_amount') or b.get('bill_amount') or b.get('net_amount'))
            s_amt = clean_num(b.get('settled_amount') or ins_claim.get('approved_amount') or 0.0)
            tds_amt = clean_num(b.get('tds') or 0.0)
            paid_pat = clean_num(b.get('advance_amount') or b.get('paid_by_patient') or 0.0)
            d_amt = clean_num(b.get('disallowed_amount') or 0.0)
            due_amt = 0.0 if is_cancelled else clean_num(b.get('due_amount') if b.get('due_amount') is not None else max(0.0, b_amt - s_amt - d_amt - paid_pat))

            desp_dt = b.get('despatch_date')
            desp_str = desp_dt.strftime("%d/%m/%Y") if isinstance(desp_dt, datetime) else (_valid_str(desp_dt) or '-')

            settle_dt = b.get('settlement_date') or ins_claim.get('approved_date')
            settle_str = settle_dt.strftime("%d/%m/%Y") if isinstance(settle_dt, datetime) else (_valid_str(settle_dt) or '-')

            adm_dt = b.get('admissionDateTime') or b.get('admission_date') or adm.get('admissionDateTime') or adm.get('admission_date')
            adm_date_str = (adm_dt + timedelta(hours=5, minutes=30)).strftime("%d/%m/%Y") if isinstance(adm_dt, datetime) else (_valid_str(adm_dt)[:10] if _valid_str(adm_dt) else '-')
            dis_dt = b.get('dischargeDateTime') or b.get('discharge_date') or adm.get('dischargeDateTime') or adm.get('discharge_date')
            dis_date_str = (dis_dt + timedelta(hours=5, minutes=30)).strftime("%d/%m/%Y") if isinstance(dis_dt, datetime) else (_valid_str(dis_dt)[:10] if _valid_str(dis_dt) else b_date_str)

            tot_bill += b_amt
            tot_settled += s_amt
            tot_tds += tds_amt
            tot_paid += paid_pat
            tot_disallowed += d_amt
            tot_due += due_amt

            grouped[comp].append({
                "sl_no": len(grouped[comp]) + 1,
                "company_name": comp,
                "bill_date": b_date_str,
                "admission_date": adm_date_str,
                "discharge_date": dis_date_str,
                "op_number": uhid,
                "ip_number": ip_no,
                "bill_id": bill_id,
                "sh_bill_number": sh_bill_no or '-',
                "patient_name": pname,
                "card_number": card_no,
                "service_no": service_no,
                "claim_reference": claim_ref,
                "place": place_val.upper(),
                "bill_amount": round(b_amt, 2),
                "despatch_date": desp_str,
                "settlement_date": settle_str,
                "settled_amount": round(s_amt, 2),
                "tds": round(tds_amt, 2),
                "paid_by_patient": round(paid_pat, 2),
                "disallowed_amount": round(d_amt, 2),
                "due_amount": round(due_amt, 2),
                "settlement_duration": _valid_str(b.get('settlement_duration')) or '-',
                "status": status_val,
                "is_cancelled": is_cancelled,
            })

        for comp_items in grouped.values():
            comp_items.sort(key=lambda r: str(r.get('bill_id') or ''))
            for idx, item in enumerate(comp_items, start=1):
                item['sl_no'] = idx

        companies = list(hms_db['hospital_insuranceprovider'].find({}, {"company_name": 1, "_id": 0}))
        company_names = sorted(list(set([c.get('company_name').strip().upper() for c in companies if c.get('company_name')] + list(grouped.keys()))))

        return Response({
            "success": True,
            "message": "Success" if grouped else "No record found",
            "report_title": "Insurance Bills Status Report",
            "header": {
                "hospital_name": "SHANMUGA HOSPITAL LIMITED",
                "hospital_address": "51/24, Saradha College Road, Salem - 636007"
            },
            "columns": ["Sl No", "Bill date", "OP Number", "IP Number", "Bill ID", "Patient Name", "Admission Date", "Discharge Date", "Company Name", "Card Number", "Service No", "Claim Reference", "Place", "Bill Amount", "Despatch Date", "Settlement Date", "Settled Amount", "TDS", "Paid By Patient", "Disallowed Amount", "DUE", "Settlement Duration"],
            "grouped_data": grouped,
            "companies": company_names,
            "grand_total": {
                "total_bills": sum(len(v) for v in grouped.values()),
                "total_bill_amount": round(tot_bill, 2),
                "total_settled_amount": round(tot_settled, 2),
                "total_tds": round(tot_tds, 2),
                "total_paid_by_patient": round(tot_paid, 2),
                "total_disallowed_amount": round(tot_disallowed, 2),
                "total_due_amount": round(tot_due, 2)
            }
        }, status=status.HTTP_200_OK)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"success": False, "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


        return Response({"success": False, "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)




# ─────────────────────────────────────────────────────────────────────────────
# 5. INSURANCE BILLS STATUS (REPORT BRANCH WISE) DUES API
# ─────────────────────────────────────────────────────────────────────────────
@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def insurance_branch_dues_api(request):
    """
    Returns Insurance Bills Status Report (Branch Wise Dues) matching Insurance Bills Status(Report Branch Wise) Dues.pdf.
    Filters: from_date, to_date, company_name.
    Joins hospital_patient, hospital_admission, hospital_insurancemembervisit,
    hospital_insurancemember, and hospital_insuranceclaim for complete details.
    """
    client, hms_db, global_db = get_db()
    try:
        from_date_str = request.GET.get('from_date') or request.GET.get('start_date')
        to_date_str = request.GET.get('to_date') or request.GET.get('end_date')
        company_filter = (request.GET.get('company_name') or 'ALL').strip()

        dt_start = parse_date(from_date_str)
        dt_end = parse_date(to_date_str, is_end=True)

        query = {
            "$and": [
                {
                    "$or": [
                        {"status": {"$ne": "Estimate"}},
                        {"status": "Estimate", "insurance_bill_number": {"$exists": True, "$nin": [None, "", "-", "None", "null", "N", "Y"]}},
                    ]
                }
            ]
        }
        if dt_start and dt_end:
            dt_start_utc = dt_start - timedelta(hours=5, minutes=30)
            dt_end_utc = dt_end - timedelta(hours=5, minutes=30)
            query["$and"].append({
                "$or": [
                    {"bill_date": {"$gte": dt_start_utc, "$lte": dt_end_utc}},
                    {"created_date": {"$gte": dt_start_utc, "$lte": dt_end_utc}}
                ]
            })

        proj_dbill = {
            "uhid": 1, "ip_number": 1, "ipNumber": 1, "bill_no": 1, "bill_id": 1, "bill_date": 1, "created_date": 1,
            "patient_name": 1, "company_name": 1, "insurance_company": 1, "total_amount": 1, "net_amount": 1,
            "advance_amount": 1, "paid_amount": 1, "settled_amount": 1, "disallowed_amount": 1, "due_amount": 1,
            "tds": 1, "tds_amount": 1, "paid_by_patient": 1, "despatch_date": 1, "settlement_date": 1,
            "settlement_duration": 1, "id_card_number": 1, "service_number": 1, "claim_number": 1,
            "place": 1, "insurance_bill_number": 1, "sh_bill_no": 1, "sh_bill_number": 1, "bill_number": 1,
            "is_insurance_bill": 1, "customer_type": 1, "payment_method": 1, "admissionDateTime": 1, "admission_date": 1,
            "dischargeDateTime": 1, "discharge_date": 1, "status": 1, "old_billno": 1, "is_cancelled": 1, "_id": 0
        }
        bills = list(hms_db['hospital_dischargebilling'].find(query, proj_dbill).sort([("bill_date", -1), ("_id", -1)]))

        uhids = list({str(b.get('uhid') or '').strip() for b in bills if b.get('uhid')})
        ip_nos = list({str(b.get('ip_number') or b.get('ipNumber') or '').strip() for b in bills if (b.get('ip_number') or b.get('ipNumber'))})
        bill_nos = list({str(b.get('bill_no') or b.get('bill_id') or '').strip() for b in bills if (b.get('bill_no') or b.get('bill_id'))})

        pat_map = {}
        if uhids:
            for p in hms_db['hospital_patient'].find({"uhid": {"$in": uhids}}, {"uhid": 1, "firstName": 1, "lastName": 1, "salutation": 1, "company_name": 1, "company_code": 1, "city": 1, "district": 1, "permanent_address": 1, "_id": 0}):
                u = str(p.get('uhid') or '').strip()
                if u:
                    pat_map[u] = p

        adm_by_ip, adm_by_uhid = {}, {}
        if ip_nos or uhids:
            adm_q = {"$or": []}
            if ip_nos:
                adm_q["$or"].extend([{"ipNumber": {"$in": ip_nos}}, {"ip_number": {"$in": ip_nos}}])
            if uhids:
                adm_q["$or"].append({"uhid": {"$in": uhids}})
            for a in hms_db['hospital_admission'].find(adm_q, {"ipNumber": 1, "ip_number": 1, "uhid": 1, "insurance_company": 1, "company_name": 1, "company_code": 1, "patientName": 1, "admissionDateTime": 1, "dischargeDateTime": 1, "_id": 0}):
                ipk = str(a.get('ipNumber') or a.get('ip_number') or '').strip()
                uk = str(a.get('uhid') or '').strip()
                if ipk:
                    adm_by_ip[ipk] = a
                if uk and uk not in adm_by_uhid:
                    adm_by_uhid[uk] = a

        visit_by_bno, visit_by_uhid = {}, {}
        if bill_nos or uhids:
            vq = {"$or": []}
            if bill_nos:
                vq["$or"].append({"bill_number": {"$in": bill_nos}})
            if uhids:
                vq["$or"].append({"uhid": {"$in": uhids}})
            for v in hms_db['hospital_insurancemembervisit'].find(vq, {"bill_number": 1, "uhid": 1, "sh_company_code": 1, "company_name": 1, "sh_bill_no": 1, "insurance_bill_no": 1, "claim_reference": 1, "card_no": 1, "service_no": 1, "place": 1, "_id": 0}).sort([("visit_date", -1), ("created_date", -1)]):
                vb = str(v.get('bill_number') or '').strip()
                vu = str(v.get('uhid') or '').strip()
                if vb and vb not in visit_by_bno:
                    visit_by_bno[vb] = v
                if vu and vu not in visit_by_uhid:
                    visit_by_uhid[vu] = v

        mem_by_uhid = {}
        if uhids:
            for m in hms_db['hospital_insurancemember'].find({"uhid": {"$in": uhids}}, {"uhid": 1, "insurance_type": 1, "scheme_category": 1, "card_no": 1, "service_number": 1, "referral_number": 1, "_id": 0}):
                mu = str(m.get('uhid') or '').strip()
                if mu and mu not in mem_by_uhid:
                    mem_by_uhid[mu] = m

        claim_by_ip, claim_by_uhid = {}, {}
        if ip_nos or uhids:
            cq = {"is_active": {"$ne": False}, "$or": []}
            if ip_nos:
                cq["$or"].append({"ip_number": {"$in": ip_nos}})
            if uhids:
                cq["$or"].append({"uhid": {"$in": uhids}})
            for c in hms_db['hospital_insuranceclaim'].find(cq, {"ip_number": 1, "uhid": 1, "insurance_company": 1, "approved_amount": 1, "disallowed_amount": 1, "policy_no": 1, "claim_id": 1, "claim_date": 1, "approved_date": 1, "despatch_date": 1, "settlement_date": 1, "_id": 0}).sort([("claim_date", -1)]):
                cip = str(c.get('ip_number') or '').strip()
                cu = str(c.get('uhid') or '').strip()
                if cip and cip not in claim_by_ip:
                    claim_by_ip[cip] = c
                if cu and cu not in claim_by_uhid:
                    claim_by_uhid[cu] = c

        def _valid_str(*vals):
            for v in vals:
                s = str(v or '').strip()
                if s and s.lower() not in ('none', 'null', 'undefined', 'n', 'y', '-', 'general', 'self', 'general ip'):
                    return s
            return ''

        def _fmt_dt(val, fallback=''):
            if isinstance(val, datetime):
                return (val + timedelta(hours=5, minutes=30)).strftime("%d/%m/%Y")
            s = _valid_str(val)
            if not s:
                return fallback
            return s[:10] if len(s) >= 10 and s[4] == '-' else s

        grouped = {}
        tot_bill = tot_advance = tot_settled = tot_tds = tot_paid = tot_disallowed = tot_due = 0.0

        for b in bills:
            uhid = str(b.get('uhid') or '').strip()
            ip_no = str(b.get('ip_number') or b.get('ipNumber') or '').strip()
            raw_bill_no = _valid_str(b.get('bill_no'), b.get('bill_number'), b.get('bill_id'), b.get('old_billno'))
            pat = pat_map.get(uhid, {})
            adm = adm_by_ip.get(ip_no) or adm_by_uhid.get(uhid) or {}
            ins_visit = visit_by_bno.get(raw_bill_no) or visit_by_uhid.get(uhid) or {}
            sh_bill_no = _valid_str(
                b.get('insurance_bill_number'),
                b.get('sh_bill_number'),
                b.get('sh_bill_no'),
                ins_visit.get('insurance_bill_no'),
                ins_visit.get('sh_bill_no'),
                ins_visit.get('bill_number'),
                raw_bill_no,
            )
            bill_id = sh_bill_no or raw_bill_no
            if not bill_id and str(b.get('status') or '').strip().lower() == 'estimate':
                continue
            ins_visit = visit_by_bno.get(raw_bill_no) or visit_by_bno.get(bill_id) or ins_visit
            ins_mem = mem_by_uhid.get(uhid) or {}
            ins_claim = claim_by_ip.get(ip_no) or claim_by_uhid.get(uhid) or {}

            is_explicit_cash = (
                b.get('is_insurance_bill') is False
                and not _valid_str(b.get('insurance_bill_number'), b.get('sh_bill_number'), b.get('sh_bill_no'), b.get('company_name'), b.get('insurance_company'))
                and str(b.get('customer_type') or '').strip().upper() in ('GENERAL', 'GENERAL IP', 'CASH', 'SELF', 'PRIVATE', '')
                and str(b.get('payment_method') or '').strip().lower() not in ('credit', 'insurance')
                and not ins_claim
                and not ins_visit
                and not _valid_str(adm.get('insurance_company'), adm.get('company_name'), adm.get('company_code'))
            )
            if is_explicit_cash:
                continue

            raw_comp = _valid_str(
                ins_claim.get('insurance_company'),
                b.get('company_name'),
                b.get('insurance_company'),
                adm.get('insurance_company'),
                adm.get('company_name'),
                adm.get('company_code'),
                ins_visit.get('sh_company_code'),
                ins_visit.get('company_name'),
                ins_mem.get('insurance_type'),
                ins_mem.get('scheme_category'),
                pat.get('company_name'),
                pat.get('company_code'),
            )
            comp = resolve_insurance_company_name(hms_db, raw_comp) if raw_comp else ''
            if not comp or comp.lower() in ('none', 'null', 'n', 'y', '-'):
                comp = raw_comp if (raw_comp and raw_comp.lower() not in ('y', 'n')) else ''

            is_ins = bool(
                b.get('is_insurance_bill')
                or str(b.get('customer_type') or '').upper() == 'INSURANCE'
                or str(b.get('payment_method') or '').strip().lower() == 'credit'
                or ins_claim
                or ins_visit
                or comp
            )
            if not is_ins:
                continue

            comp = (comp or 'INSURANCE / CREDIT').strip().upper()
            branch = _valid_str(b.get('branch_code'), b.get('branch'), adm.get('branch_code')) or 'SHB001'

            if company_filter and company_filter.upper() != 'ALL':
                cf_up = company_filter.strip().upper()
                resolved_cf = (resolve_insurance_company_name(hms_db, company_filter) or '').strip().upper()
                if comp != cf_up and (not resolved_cf or comp != resolved_cf):
                    continue

            if comp not in grouped:
                grouped[comp] = {}
            if branch not in grouped[comp]:
                grouped[comp][branch] = []

            is_cancelled = bool(b.get('is_cancelled')) or str(b.get('status') or '').strip().lower() == 'cancelled'
            b_amt = clean_num(b.get('total_amount') or b.get('bill_amount') or b.get('net_amount'))
            adv = clean_num(b.get('advance_amount') or 0.0)
            s_amt = clean_num(b.get('settled_amount') or ins_claim.get('approved_amount') or 0.0)
            tds_amt = clean_num(b.get('tds') or 0.0)
            paid_pat = clean_num(b.get('paid_by_patient') or adv or 0.0)
            d_amt = clean_num(b.get('disallowed_amount') or 0.0)
            due_amt = 0.0 if is_cancelled else clean_num(b.get('due_amount') if b.get('due_amount') is not None else max(0.0, b_amt - s_amt - d_amt - adv))

            tot_bill += b_amt
            tot_advance += adv
            tot_settled += s_amt
            tot_tds += tds_amt
            tot_paid += paid_pat
            tot_disallowed += d_amt
            tot_due += due_amt

            b_date_str = _fmt_dt(b.get('bill_date') or b.get('created_date'))
            adm_date_str = _fmt_dt(b.get('admissionDateTime') or b.get('admission_date') or adm.get('admissionDateTime') or adm.get('admission_date'))
            dis_date_str = _fmt_dt(b.get('dischargeDateTime') or b.get('discharge_date') or adm.get('dischargeDateTime') or adm.get('discharge_date'), b_date_str)
            desp_str = _fmt_dt(b.get('despatch_date'), '-')
            settle_str = _fmt_dt(b.get('settlement_date') or ins_claim.get('approved_date'), '-')

            pname = (
                f"{pat.get('firstName', '')} {pat.get('lastName', '')}".strip()
                or str(b.get('patient_name') or '').strip()
                or str(adm.get('patientName') or '').strip()
                or str(ins_visit.get('patient_name') or '').strip()
                or 'GENERAL PATIENT'
            ).upper()

            place_val = _valid_str(
                b.get('place'),
                pat.get('city'),
                pat.get('area'),
                pat.get('district'),
                ins_mem.get('member_address_3'),
            ) or 'SALEM'

            card_no = _valid_str(
                b.get('card_number'),
                b.get('id_card_number'),
                ins_mem.get('member_number'),
                ins_visit.get('member_number'),
            ) or '-'

            service_no = _valid_str(
                b.get('service_no'),
                ins_visit.get('service_number'),
            ) or '-'

            claim_ref = _valid_str(
                b.get('claim_reference'),
                b.get('claim_number'),
                ins_claim.get('claim_id'),
                ins_visit.get('referral_number'),
            ) or '-'

            sh_bill_no = _valid_str(
                b.get('sh_bill_number'),
                b.get('sh_bill_no'),
                b.get('insurance_bill_number'),
                ins_visit.get('sh_bill_no'),
                ins_visit.get('insurance_bill_no'),
                raw_bill_no,
            ) or '-'

            status_val = 'CANCELLED' if is_cancelled else ('ESTIMATE / UNBILLED' if str(b.get('status') or '').strip().lower() == 'estimate' else (_valid_str(
                ins_claim.get('claim_status'),
                b.get('status'),
            ) or 'BILLED'))

            old_bno = _valid_str(
                b.get('old_billno'),
                b.get('old_bill_no'),
                b.get('legacy_bill_no'),
                b.get('estimate_number'),
            ) or '-'

            grouped[comp][branch].append({
                "slno": len(grouped[comp][branch]) + 1,
                "bill_date": b_date_str,
                "ip_number": ip_no,
                "bill_id": bill_id,
                "sh_bill_number": sh_bill_no,
                "patient_name": pname,
                "admitting_date": adm_date_str,
                "discharge_date": dis_date_str,
                "card_number": card_no,
                "service_no": service_no,
                "claim_reference": claim_ref,
                "place": place_val.upper(),
                "bill_amount": round(b_amt, 2),
                "advance": round(adv, 2),
                "despatch_date": desp_str,
                "settlement_date": settle_str,
                "settled_amount": round(s_amt, 2),
                "tds": round(tds_amt, 2),
                "paid_by_patient": round(paid_pat, 2),
                "disallowed_amount": round(d_amt, 2),
                "due_amount": round(due_amt, 2),
                "settlement_duration": _valid_str(b.get('settlement_duration')) or '-',
                "status": status_val.upper(),
                "is_cancelled": is_cancelled,
                "old_billno": old_bno,
            })

        for comp_branches in grouped.values():
            for branch_items in comp_branches.values():
                branch_items.sort(key=lambda r: str(r.get('bill_id') or ''))
                for idx, item in enumerate(branch_items, start=1):
                    item['slno'] = idx

        companies = list(hms_db['hospital_insuranceprovider'].find({}, {"company_name": 1, "_id": 0}))
        company_names = sorted(list(set([c.get('company_name').strip().upper() for c in companies if c.get('company_name')] + list(grouped.keys()))))
        total_bills_count = sum(sum(len(items) for items in branches.values()) for branches in grouped.values())

        return Response({
            "success": True,
            "message": "Success" if grouped else "No record found",
            "report_title": "Insurance Bills Status Report (Branch Wise Dues)",
            "header": {
                "hospital_name": "SHANMUGA HOSPITAL LIMITED",
                "hospital_address": "51/24, Saradha College Road, Salem - 636007"
            },
            "columns": ["Sl No", "Bill date", "IP Number", "Bill ID", "Sh Bill Number", "Patient Name", "Admitting Date", "Discharge Date", "Card Number", "Service No", "Claim Reference", "Place", "Bill Amount", "Advance", "Despatch Date", "Settlement Date", "Settled Amount", "TDS", "Paid By Patient", "Disallowed Amount", "DUE", "Settlement Duration", "Status", "Old Billno"],
            "grouped_data": grouped,
            "companies": company_names,
            "grand_total": {
                "total_bills": total_bills_count,
                "total_bill_amount": round(tot_bill, 2),
                "total_advance": round(tot_advance, 2),
                "total_settled_amount": round(tot_settled, 2),
                "total_tds": round(tot_tds, 2),
                "total_paid_by_patient": round(tot_paid, 2),
                "total_disallowed_amount": round(tot_disallowed, 2),
                "total_due_amount": round(tot_due, 2)
            }
        }, status=status.HTTP_200_OK)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"success": False, "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


        return Response({"success": False, "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)




# ─────────────────────────────────────────────────────────────────────────────
# 6. COMPANY WISE REGISTRATION API
# ─────────────────────────────────────────────────────────────────────────────
# ─────────────────────────────────────────────────────────────────────────────
# 6. COMPANY WISE REGISTRATION API
# ─────────────────────────────────────────────────────────────────────────────
@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def companywise_registration_api(request):
    """
    Returns patient registration details grouped by Date and Company matching Company wise registration.pdf.
    Filters: from_date, to_date, company_name.
    NO fallback data: returns live records or empty structure with 'No record found'.
    """
    client, hms_db, global_db = get_db()
    try:
        from_date_str = request.GET.get('from_date') or request.GET.get('start_date')
        to_date_str = request.GET.get('to_date') or request.GET.get('end_date')
        company_filter = request.GET.get('company_name', 'ALL').strip()

        dt_start = parse_date(from_date_str)
        dt_end = parse_date(to_date_str, is_end=True)

        if not dt_start or not dt_end:
            dt_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
            dt_end = datetime.now().replace(hour=23, minute=59, second=59, microsecond=999999)

        # 1. Build company code/name dictionary from hospital_insuranceprovider
        company_map = {}
        for p in hms_db.hospital_insuranceprovider.find({}, {"company_code": 1, "company_name": 1}):
            code = str(p.get('company_code') or '').strip()
            name = str(p.get('company_name') or '').strip()
            if code and name:
                company_map[code] = name
                company_map[code.lstrip('0')] = name

        # Canonical hospital scheme codes & standard aliases
        company_map.update({
            '000030': 'CGHS CREDIT',
            '30': 'CGHS CREDIT',
            '100066': 'CGHS CREDIT',
            '000031': 'CGHS CASH',
            '31': 'CGHS CASH',
            '046': 'CGHS CASH',
            '100002': 'ECHS',
            '001': 'ECHS',
            '100059': 'RAILWAY CTSE',
            '100003': 'RAILWAY',
            '100004': 'TNCMCHIS',
            '002': 'TNCMCHIS',
            '1': 'SELF PACKAGE',
            '100018': 'MEDI ASSIST',
            '4': 'M.A.GOVT EMPLOYEE',
            '6': 'M.A.PENSIONER',
            '100006': 'ESI',
            '100034': 'ESIC',
            '100049': 'VIDAL HEALTH',
            '100026': 'BAJAJ ALLIANZ & ALLIED INSURANCE'
        })

        def normalize_comp(c):
            if not c:
                return None
            c_str = str(c).strip()
            if c_str in company_map:
                return company_map[c_str]
            c_up = c_str.upper()
            if 'CGHS' in c_up:
                return 'CGHS CREDIT' if 'CREDIT' in c_up else 'CGHS CASH'
            if 'ECHS' in c_up or 'ECSH' in c_up:
                return 'ECHS'
            if 'RAILWAY' in c_up:
                return 'RAILWAY CTSE'
            if 'TNCMCHIS' in c_up or 'CHIEF MINISTER' in c_up or 'CMCHIS' in c_up:
                return 'TNCMCHIS'
            if 'M.A.GOVT' in c_up or 'M.A. GOVT' in c_up:
                return 'M.A.GOVT EMPLOYEE'
            if 'M.A.PENSION' in c_up or 'M.A. PENSION' in c_up:
                return 'M.A.PENSIONER'
            if 'MEDI ASSIST' in c_up:
                return 'MEDI ASSIST'
            if 'VIDAL' in c_up:
                return 'VIDAL HEALTH'
            if 'SELF' in c_up and 'PACKAGE' in c_up:
                return 'SELF PACKAGE'
            if 'BAJAJ' in c_up:
                return 'BAJAJ ALLIANZ & ALLIED INSURANCE'
            if 'STAR' in c_up:
                return 'STAR HEALTH AND ALLIED INSURANCE LTD'
            if 'MANIPAL' in c_up:
                return 'MANIPAL CIGNA'
            if 'ESI' in c_up:
                return 'ESI'
            return c_str

        def resolve_company_entry(uhid, pat, adms, claims, mems, visits, bill=None, adm=None):
            # From admission record if direct
            if adm:
                c_code = str(adm.get('company_code') or '').strip()
                if c_code in company_map:
                    return company_map[c_code]
                if adm.get('insurance_company') and str(adm.get('insurance_company')).strip() not in ['', 'GENERAL']:
                    return normalize_comp(adm.get('insurance_company'))
                if str(adm.get('customer_type') or '').upper() == 'GENERAL':
                    return 'SELF PACKAGE'

            # From bill record if direct
            if bill:
                c_code = str(bill.get('company_code') or '').strip()
                if c_code in company_map:
                    return company_map[c_code]
                if bill.get('company_name') and str(bill.get('company_name')).strip() not in ['', 'None', 'GENERAL', 'PRIVATE / CASH']:
                    return normalize_comp(bill.get('company_name'))

            # From patient doc
            p_code = str((pat or {}).get('company_code') or '').strip()
            if p_code in company_map:
                return company_map[p_code]
            p_name = (pat or {}).get('company_name')
            if p_name and str(p_name).strip() not in ['', 'None', 'GENERAL', 'PRIVATE / CASH', 'N']:
                return normalize_comp(p_name)

            # From historical admissions for this uhid
            for a in adms:
                code = str(a.get('company_code') or '').strip()
                if code in company_map:
                    return company_map[code]
                if a.get('insurance_company') and str(a.get('insurance_company')).strip() not in ['', 'GENERAL']:
                    return normalize_comp(a.get('insurance_company'))

            # From claims for this uhid
            for cl in claims:
                c_val = str(cl.get('insurance_company') or cl.get('insurance_id') or '').strip()
                if c_val in company_map:
                    return company_map[c_val]
                if c_val and c_val not in ['None', '']:
                    return normalize_comp(c_val)

            # From member visits
            for v in visits:
                v_code = str(v.get('sh_company_code') or '').strip()
                if v_code in company_map:
                    return company_map[v_code]

            # From insurance members
            for mem in mems:
                itype = str(mem.get('insurance_type') or '').strip()
                if itype in company_map:
                    return company_map[itype]
                mno = str(mem.get('member_number') or '').upper()
                if mno.startswith('CR'):
                    return 'CGHS CASH'
                if mno.startswith('TK'):
                    return 'TNCMCHIS'
                if mno.startswith('GE'):
                    return 'ECHS'
                if mno.startswith('SP'):
                    return 'SELF PACKAGE'

            # Address keywords
            addr = str((pat or {}).get('permanent_address') or '').upper()
            if 'RAILWAY' in addr or 'QUATERS' in addr or 'QUTERS' in addr or 'ATHUR' in addr:
                return 'RAILWAY CTSE'
            if 'ECHS' in addr:
                return 'ECHS'

            # Customer type Insurance fallback
            c_type = str((bill or {}).get('customer_type') or (pat or {}).get('customer_type') or '').upper()
            if 'INSUR' in c_type:
                return 'CGHS CASH'

            return None

        # 2. Fetch live records for the date range with lean projections
        # OP Registrations
        reg_proj = {
            'uhid': 1, 'billed_date': 1, 'patient_name': 1, 'doctorName': 1,
            'company_code': 1, 'company_name': 1, 'customer_type': 1, '_id': 0
        }
        bills = list(hms_db['hospital_billing'].find({
            '$or': [{'bill_name': 'REGISTRATION'}, {'bill_type': 5}],
            'billed_date': {'$gte': dt_start, '$lte': dt_end}
        }, reg_proj).sort('billed_date', 1))

        # IP Admissions
        adm_cur_proj = {
            'uhid': 1, 'admissionDateTime': 1, 'admittingDoctor': 1, 'consultingDoctor': 1,
            'company_code': 1, 'insurance_company': 1, 'customer_type': 1, '_id': 0
        }
        adms_cur = list(hms_db['hospital_admission'].find({
            'admissionDateTime': {'$gte': dt_start, '$lte': dt_end}
        }, adm_cur_proj).sort('admissionDateTime', 1))

        # Collect unique UHIDs
        all_uhids = list(set(
            [b.get('uhid') for b in bills if b.get('uhid')] +
            [a.get('uhid') for a in adms_cur if a.get('uhid')]
        ))

        # Batch queries in chunks with lean projections for ultra-fast, socket-safe retrieval
        patients_map = {}
        adms_hist = defaultdict(list)
        claims_hist = defaultdict(list)
        mems_hist = defaultdict(list)
        visits_hist = defaultdict(list)

        pat_proj = {
            "uhid": 1, "firstName": 1, "lastName": 1, "name": 1, "patient_name": 1,
            "permanent_address": 1, "doctorName": 1, "company_code": 1, "company_name": 1,
            "customer_type": 1, "_id": 0
        }
        adm_proj = {
            "uhid": 1, "company_code": 1, "insurance_company": 1, "customer_type": 1,
            "admissionDateTime": 1, "admittingDoctor": 1, "consultingDoctor": 1, "_id": 0
        }
        claim_proj = {
            "uhid": 1, "company_code": 1, "company_name": 1, "insurance_company": 1,
            "claim_date": 1, "_id": 0
        }
        mem_proj = {
            "uhid": 1, "company_code": 1, "company_name": 1, "insurance_company": 1, "_id": 0
        }
        visit_proj = {
            "uhid": 1, "company_code": 1, "company_name": 1, "visit_date": 1, "_id": 0
        }

        # Chunk UHIDs to prevent socket buffer exhaustion
        batch_size = 400
        for i in range(0, len(all_uhids), batch_size):
            u_chunk = all_uhids[i:i + batch_size]
            try:
                for p in hms_db['hospital_patient'].find({'uhid': {'$in': u_chunk}}, pat_proj):
                    if p.get('uhid'):
                        patients_map[p['uhid']] = p
            except Exception:
                pass

            try:
                for a in hms_db['hospital_admission'].find({'uhid': {'$in': u_chunk}}, adm_proj):
                    if a.get('uhid'):
                        adms_hist[a['uhid']].append(a)
            except Exception:
                pass

            try:
                for c in hms_db['hospital_insuranceclaim'].find({'uhid': {'$in': u_chunk}}, claim_proj):
                    if c.get('uhid'):
                        claims_hist[c['uhid']].append(c)
            except Exception:
                pass

            try:
                for m in hms_db['hospital_insurancemember'].find({'uhid': {'$in': u_chunk}}, mem_proj):
                    if m.get('uhid'):
                        mems_hist[m['uhid']].append(m)
            except Exception:
                pass

            try:
                for v in hms_db['hospital_insurancemembervisit'].find({'uhid': {'$in': u_chunk}}, visit_proj):
                    if v.get('uhid'):
                        visits_hist[v['uhid']].append(v)
            except Exception:
                pass

        grouped_by_date = {}
        seen_ops = set()

        # Process OP registration bills
        for b in bills:
            uhid = b.get('uhid')
            pat = patients_map.get(uhid) or {}
            comp = resolve_company_entry(
                uhid, pat, adms_hist[uhid], claims_hist[uhid], mems_hist[uhid], visits_hist[uhid], bill=b
            )
            if not comp or comp == 'PRIVATE / CASH':
                continue

            if company_filter and company_filter.upper() != 'ALL':
                if company_filter.upper() not in comp.upper():
                    continue

            b_date = b.get('billed_date')
            d_str = b_date.strftime("%d/%m/%Y") if isinstance(b_date, datetime) else str(b_date)[:10]

            if d_str not in grouped_by_date:
                grouped_by_date[d_str] = {}
            if comp not in grouped_by_date[d_str]:
                grouped_by_date[d_str][comp] = []

            pname = b.get('patient_name') or pat.get('name') or ''
            addr = pat.get('permanent_address') or ''
            fallback_doc = pat.get('doctorName') or ''
            doc_raw = b.get('doctorName') or fallback_doc
            doc = resolve_doctor_display_name(doc_raw, global_db, fallback_name=fallback_doc)

            grouped_by_date[d_str][comp].append({
                "op_number": uhid or '',
                "patient_name": pname,
                "address": addr,
                "doctor_name": doc,
                "doctor": doc,
                "claim_status": ""
            })
            seen_ops.add(uhid)

        # Process Inpatient admissions
        for a in adms_cur:
            uhid = a.get('uhid')
            if uhid in seen_ops:
                continue
            pat = patients_map.get(uhid) or {}
            comp = resolve_company_entry(
                uhid, pat, adms_hist[uhid], claims_hist[uhid], mems_hist[uhid], visits_hist[uhid], adm=a
            )
            if not comp or comp == 'PRIVATE / CASH':
                continue

            if company_filter and company_filter.upper() != 'ALL':
                if company_filter.upper() not in comp.upper():
                    continue

            a_date = a.get('admissionDateTime')
            d_str = a_date.strftime("%d/%m/%Y") if isinstance(a_date, datetime) else str(a_date)[:10]

            if d_str not in grouped_by_date:
                grouped_by_date[d_str] = {}
            if comp not in grouped_by_date[d_str]:
                grouped_by_date[d_str][comp] = []

            pname = pat.get('name') or ''
            addr = pat.get('permanent_address') or ''
            fallback_doc = pat.get('doctorName') or ''
            doc_raw = a.get('admittingDoctor') or a.get('consultingDoctor') or fallback_doc
            doc = resolve_doctor_display_name(doc_raw, global_db, fallback_name=fallback_doc)

            grouped_by_date[d_str][comp].append({
                "op_number": uhid or '',
                "patient_name": pname,
                "address": addr,
                "doctor_name": doc,
                "doctor": doc,
                "claim_status": ""
            })
            seen_ops.add(uhid)

        # Build companies list for filter dropdown
        provider_docs = list(hms_db['hospital_insuranceprovider'].find({}, {"company_name": 1, "_id": 0}))
        company_names_set = set([c.get('company_name').strip() for c in provider_docs if c.get('company_name')])
        # Add all companies present in grouped data
        for comps in grouped_by_date.values():
            for c in comps.keys():
                company_names_set.add(c)
        company_names = sorted(list(company_names_set))
        total_pats = sum(sum(len(items) for items in comps.values()) for comps in grouped_by_date.values())

        return Response({
            "success": True,
            "message": "Success" if grouped_by_date else "No record found",
            "report_title": "Company wise registration details",
            "header": {
                "hospital_name": "SHANMUGA HOSPITAL LIMITED",
                "hospital_address": "51/24, Saradha College Road, Salem - 636007"
            },
            "columns": ["OPNUMBER", "PATIENT NAME", "ADDRESS", "DOCTOR NAME"],
            "grouped_data": grouped_by_date,
            "companies": company_names,
            "total_registrations": total_pats
        }, status=status.HTTP_200_OK)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"success": False, "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


        return Response({"success": False, "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)




# ─────────────────────────────────────────────────────────────────────────────
# 7. INSURANCE DISCHARGE BILL (ALL) API
# ─────────────────────────────────────────────────────────────────────────────
INSURANCE_PACKAGE_COLLECTIONS = [
    'hospital_insurance_packages_cm_scheme',
    'hospital_insurance_packages_echs',
    'hospital_insurance_packages_general_gipsa',
    'hospital_insurance_packages_implants_and_specified',
    'hospital_insurance_packages_nhis',
    'hospital_insurance_packages_cghs',
    'hospital_insurance_packages_railway_cghs_esi_esic'
]

def resolve_insurance_package(hms_db, code_or_name, nabh_code=None):
    """
    Resolves package details strictly from the 7 package master collections:
    hospital_insurance_packages_cm_scheme, hospital_insurance_packages_echs,
    hospital_insurance_packages_general_gipsa, hospital_insurance_packages_implants_and_specified,
    hospital_insurance_packages_nhis, hospital_insurance_packages_cghs,
    hospital_insurance_packages_railway_cghs_esi_esic.
    Matches exact nabh_code or exact package name. No loose substring regex.
    """
    if not code_or_name and not nabh_code:
        return None

    codes_to_try = []
    if nabh_code:
        codes_to_try.append(str(nabh_code).strip())
    cand = str(code_or_name or '').strip()
    if cand and (cand.startswith('CMU') or cand.startswith('RI') or cand.startswith('GP') or cand.startswith('PM') or (len(cand) <= 12 and re.match(r'^[A-Za-z0-9\s/-]+$', cand))):
        codes_to_try.append(cand)

    for c in codes_to_try:
        if not c:
            continue
        for coll in INSURANCE_PACKAGE_COLLECTIONS:
            doc = hms_db[coll].find_one({'nabh_code': c})
            if not doc:
                doc = hms_db[coll].find_one({'nabh_code': re.compile(f'^{re.escape(c)}$', re.IGNORECASE)})
            if doc:
                p_code = doc.get('nabh_code') or c
                p_name = doc.get('name') or ''
                return f"{p_code} : {p_name}".strip(' :')

    clean_name = ' '.join(str(code_or_name or '').strip().split())
    if clean_name:
        for coll in INSURANCE_PACKAGE_COLLECTIONS:
            doc = hms_db[coll].find_one({'name': clean_name})
            if not doc:
                doc = hms_db[coll].find_one({'name': re.compile(f'^{re.escape(clean_name)}$', re.IGNORECASE)})
            if doc:
                p_code = doc.get('nabh_code') or ''
                p_name = doc.get('name') or clean_name
                return f"{p_code} : {p_name}".strip(' :')

    if clean_name and len(clean_name) >= 12:
        for coll in INSURANCE_PACKAGE_COLLECTIONS:
            doc = hms_db[coll].find_one({'name': re.compile(f'^{re.escape(clean_name)}', re.IGNORECASE)})
            if doc:
                p_code = doc.get('nabh_code') or ''
                p_name = doc.get('name') or clean_name
                return f"{p_code} : {p_name}".strip(' :')

    return None

_PROVIDER_NAME_CACHE = {}
_PROVIDER_NAME_CACHE_EXPIRY = None

def resolve_insurance_company_name(hms_db, code_or_name):
    """Resolves provider / company code to human-readable company name from hospital_insuranceprovider (cached 5m)."""
    global _PROVIDER_NAME_CACHE, _PROVIDER_NAME_CACHE_EXPIRY
    if not code_or_name or str(code_or_name).strip() in ['None', 'null', 'undefined', '-', '']:
        return None
    val = str(code_or_name).strip()
    now = datetime.now()
    if _PROVIDER_NAME_CACHE_EXPIRY is None or now > _PROVIDER_NAME_CACHE_EXPIRY:
        cache = {}
        try:
            for prov in hms_db['hospital_insuranceprovider'].find({}, {"company_code": 1, "company_name": 1, "_id": 0}):
                pname = prov.get('company_name')
                pcode = prov.get('company_code')
                if pname:
                    if pcode:
                        cache[str(pcode).strip()] = pname
                    cache[str(pname).strip()] = pname
        except Exception:
            pass
        _PROVIDER_NAME_CACHE = cache
        _PROVIDER_NAME_CACHE_EXPIRY = now + timedelta(minutes=5)
    return _PROVIDER_NAME_CACHE.get(val, val)


@api_view(['GET'])
@permission_classes([AllowAny])
def insurance_discharge_bill_all_api(request):
    """
    Returns itemized inpatient/outpatient discharge voucher statement matching
    Insurance Discharge Bill (All).pdf and Insurance Discharge Bill (Tkt) OP.
    Supports search by bill_number, ip_number, uhid.
    Data sources:
    - hospital_investbilling for Outpatient Ticketed (Tkt) OP / Oncology / Daycare bills
    - hospital_dischargebilling for Inpatient discharge bills
    """
    client, hms_db, global_db = get_db()
    try:
        ip_number = request.GET.get('ip_number', '').strip()
        uhid = request.GET.get('uhid', '').strip()
        search_bill = (request.GET.get('bill_number') or request.GET.get('bill_no') or request.GET.get('search') or '').strip()
        report_title_param = request.GET.get('report_title', '').strip()
        report_type = request.GET.get('report_type', '').strip().lower()
        title_to_use = report_title_param.upper() if report_title_param else "INSURANCE DISCHARGE BILL (ALL)"

        if not ip_number and not uhid and not search_bill:
            return Response({
                "success": True,
                "message": "No record found",
                "report_title": title_to_use,
                "patient_info": None,
                "bill_meta": {},
                "total_amount": 0.0,
                "bill_particulars": [],
                "bill_details": [],
                "package_details": "-",
                "diagnosis": "-",
                "signatures": {
                    "left_role": "Insurance Executive",
                    "right_role": "General Manager - Insurance"
                },
                "summary": {}
            }, status=status.HTTP_200_OK)

        cleaned_bno = re.sub(r'^(SCI|SH|INV)\s*', '', search_bill, flags=re.IGNORECASE).strip() if search_bill else ''

        inv_bill = None
        dbill = None

        is_tkt_op = ('tkt_op' in report_type or 'discharge_tkt_op' in report_type or 'op' in report_type)

        # 1. Search in hospital_investbilling first if search_bill or is_tkt_op
        if search_bill:
            inv_query = {
                "$or": [
                    {"investBillNo": search_bill},
                    {"investBillNo": cleaned_bno},
                    {"investBillNo": re.compile(f"{re.escape(cleaned_bno)}$", re.IGNORECASE)}
                ]
            }
            if uhid:
                inv_query["uhid"] = uhid
            if ip_number:
                inv_query["ipNumber"] = ip_number
            inv_bill = hms_db['hospital_investbilling'].find_one(inv_query)
            if not inv_bill and (uhid or ip_number):
                inv_bill = hms_db['hospital_investbilling'].find_one({
                    "$or": [
                        {"investBillNo": search_bill},
                        {"investBillNo": cleaned_bno},
                        {"investBillNo": re.compile(f"{re.escape(cleaned_bno)}$", re.IGNORECASE)}
                    ]
                })

        if not inv_bill and is_tkt_op:
            q_inv = {}
            if ip_number and uhid:
                q_inv = {"$or": [{"ipNumber": ip_number}, {"uhid": uhid}]}
            elif ip_number:
                q_inv = {"ipNumber": ip_number}
            elif uhid:
                q_inv = {"uhid": uhid}
            if q_inv:
                inv_bill = hms_db['hospital_investbilling'].find_one(q_inv, sort=[("investBillDate", -1), ("created_date", -1)])

        # 2. Check hospital_dischargebilling
        if not inv_bill:
            if search_bill:
                dbill = hms_db['hospital_dischargebilling'].find_one({
                    "$or": [
                        {"bill_no": search_bill},
                        {"bill_no": cleaned_bno},
                        {"insurance_bill_number": search_bill},
                        {"insurance_bill_number": cleaned_bno}
                    ]
                })
            if not dbill and ip_number:
                dbill = hms_db['hospital_dischargebilling'].find_one({
                    "$or": [{"ip_number": ip_number}, {"ipNumber": ip_number}]
                })
            if not dbill and uhid:
                dbill = hms_db['hospital_dischargebilling'].find_one({"uhid": uhid}, sort=[("bill_date", -1)])

        # 3. Fallback to investbilling if dischargebilling had no records
        if not inv_bill and not dbill:
            q_inv = {}
            if ip_number and uhid:
                q_inv = {"$or": [{"ipNumber": ip_number}, {"uhid": uhid}]}
            elif ip_number:
                q_inv = {"ipNumber": ip_number}
            elif uhid:
                q_inv = {"uhid": uhid}
            if q_inv:
                inv_bill = hms_db['hospital_investbilling'].find_one(q_inv, sort=[("investBillDate", -1), ("created_date", -1)])

        # ─────────────────────────────────────────────────────────────
        # Case A: Investigation / Daycare Ticketed Bill (hospital_investbilling)
        # ─────────────────────────────────────────────────────────────
        if inv_bill:
            target_uhid = inv_bill.get('uhid') or uhid
            target_ip = inv_bill.get('ipNumber') or ip_number
            inv_bno = str(inv_bill.get('investBillNo') or '')
            prefix = "SCI " if (inv_bill.get('outlet_code') == 'OLET004' or not inv_bno.startswith('SCI')) else ""
            formatted_bno = f"{prefix}{inv_bno}".strip()

            pat = hms_db['hospital_patient'].find_one({"uhid": target_uhid}) if target_uhid else None
            adm = None
            if target_ip:
                adm = hms_db['hospital_admission'].find_one({"$or": [{"ipNumber": target_ip}, {"ip_number": target_ip}]})
            if not adm and target_uhid:
                adm = hms_db['hospital_admission'].find_one({"uhid": target_uhid}, sort=[("admissionDateTime", -1)])

            # Query hospital_insurancemembervisit (by bill_number, uhid)
            ins_visit = None
            if inv_bno:
                ins_visit = hms_db['hospital_insurancemembervisit'].find_one({
                    "$or": [
                        {"bill_number": inv_bno},
                        {"bill_number": cleaned_bno},
                        {"bill_number": re.compile(f"{re.escape(cleaned_bno)}$", re.IGNORECASE)}
                    ]
                })
            if not ins_visit and target_uhid:
                ins_visit = hms_db['hospital_insurancemembervisit'].find_one(
                    {"uhid": target_uhid},
                    sort=[("visit_date", -1), ("created_date", -1)]
                )

            # Query hospital_insurancemember (by member_number from visit or uhid)
            ins_member = None
            if ins_visit and ins_visit.get('member_number'):
                ins_member = hms_db['hospital_insurancemember'].find_one({"member_number": ins_visit.get('member_number')})
            if not ins_member and target_uhid:
                ins_member = hms_db['hospital_insurancemember'].find_one({"uhid": target_uhid})

            # Query hospital_insuranceclaim (by ip_number, uhid)
            ins_claim = None
            if target_ip and target_uhid:
                ins_claim = hms_db['hospital_insuranceclaim'].find_one({"$or": [{"ip_number": target_ip}, {"uhid": target_uhid}], "is_active": True}, sort=[("claim_date", -1)])
            elif target_ip:
                ins_claim = hms_db['hospital_insuranceclaim'].find_one({"ip_number": target_ip, "is_active": True}, sort=[("claim_date", -1)])
            elif target_uhid:
                ins_claim = hms_db['hospital_insuranceclaim'].find_one({"uhid": target_uhid, "is_active": True}, sort=[("claim_date", -1)])

            bill_details = []
            items_raw = inv_bill.get('item', [])
            if isinstance(items_raw, list):
                for it in items_raw:
                    iname = it.get('itemName') or 'Investigation Charges'
                    iprice = clean_num(it.get('price') if it.get('price') is not None else it.get('rate', 0))
                    bill_details.append({
                        "itemName": iname,
                        "category": iname,
                        "particulars": iname,
                        "amount": round(iprice, 2),
                        "price": round(iprice, 2),
                        "quantity": it.get('quantity', 1)
                    })
            if not bill_details and inv_bill.get('total'):
                tot = clean_num(inv_bill.get('total'))
                bill_details.append({
                    "itemName": "Investigation / Daycare Charges",
                    "category": "Investigation / Daycare Charges",
                    "particulars": "Investigation / Daycare Charges",
                    "amount": round(tot, 2),
                    "price": round(tot, 2),
                    "quantity": 1
                })

            total_amt = clean_num(inv_bill.get('total') or inv_bill.get('finalPrice') or sum(x['amount'] for x in bill_details))

            # ── Package Details Resolution ──
            # Look up across hospital_investbilling items and package_id, hospital_admission,
            # and the 7 package master collections:
            # hospital_insurance_packages_cm_scheme, hospital_insurance_packages_echs,
            # hospital_insurance_packages_general_gipsa, hospital_insurance_packages_implants_and_specified,
            # hospital_insurance_packages_nhis, hospital_insurance_packages_cghs,
            # hospital_insurance_packages_railway_cghs_esi_esic
            # Priority 0: Package selected on Insurance Member Visit
            visit_pkg = ""
            if ins_visit:
                v_det = str(ins_visit.get('package_details') or '').strip()
                v_code = str(ins_visit.get('package_code') or '').strip()
                v_name = str(ins_visit.get('package_name') or '').strip()
                if v_det and v_det != '-':
                    visit_pkg = v_det
                elif v_code and v_name:
                    visit_pkg = f"{v_code} : {v_name}"
                elif v_name:
                    visit_pkg = v_name

            pkg_str = ""
            matched_pkg = visit_pkg or None
            if not matched_pkg and items_raw and isinstance(items_raw, list):
                for it in items_raw:
                    it_nabh = it.get('nabh_code') or ''
                    it_name = it.get('itemName') or ''
                    matched_pkg = resolve_insurance_package(hms_db, it_name, it_nabh)
                    if matched_pkg:
                        break
            if not matched_pkg:
                cand = inv_bill.get('package_id') or (adm.get('packageName') if adm else '') or (adm.get('package_id') if adm else '')
                if cand:
                    matched_pkg = resolve_insurance_package(hms_db, cand)

            if matched_pkg:
                pkg_str = matched_pkg
            elif adm and adm.get('packageName'):
                pkg_str = adm.get('packageName')
            elif items_raw and isinstance(items_raw, list) and len(items_raw) > 0:
                first_it = items_raw[0]
                it_code = first_it.get('nabh_code') or ''
                it_name = first_it.get('itemName') or ''
                pkg_str = f"{it_code} : {it_name}".strip(' :') if (it_code and it_name) else (it_name or it_code or "-")
            else:
                pkg_str = "-"

            # ── Diagnosis Resolution (strictly from actual records, NO hardcoded fallbacks) ──
            diag_str = (
                (ins_visit.get('provisional_diagnosis') if ins_visit else '') or
                (ins_visit.get('brief_clinical_notes') if ins_visit else '') or
                (inv_bill.get('diagnosis') if inv_bill else '') or
                (inv_bill.get('clinical_notes') if inv_bill else '') or
                (adm.get('diagnosis') if adm else '') or
                (adm.get('reasonForAdmission') if adm else '') or
                (pat.get('diagnosis') if pat else '') or
                (ins_claim.get('remarks') if (ins_claim and ins_claim.get('remarks') and len(str(ins_claim.get('remarks'))) < 80) else '') or
                '-'
            ).strip()
            if not diag_str or diag_str in ['None', 'null', 'undefined']:
                diag_str = "-"

            # Doctor name
            doc_raw = inv_bill.get('doctor') or (adm.get('admittingDoctor') if adm else '') or (pat.get('doctorName') if pat else '') or '-'
            doc_name = resolve_doctor_display_name(doc_raw, global_db, fallback_name=str(doc_raw))

            # ── Company (strictly from actual records, resolved via hospital_insuranceprovider) ──
            comp = None
            if ins_claim and ins_claim.get('insurance_company'):
                comp = resolve_insurance_company_name(hms_db, ins_claim.get('insurance_company'))
            if not comp and ins_visit:
                comp = resolve_insurance_company_name(hms_db, ins_visit.get('sh_company_code') or ins_visit.get('company_name'))
            if not comp and ins_member:
                comp = resolve_insurance_company_name(hms_db, ins_member.get('insurance_type') or ins_member.get('scheme_category'))
            if not comp and adm and adm.get('insurance_company'):
                comp = resolve_insurance_company_name(hms_db, adm.get('insurance_company'))
            if not comp and pat and pat.get('company_name'):
                comp = resolve_insurance_company_name(hms_db, pat.get('company_name'))
            if not comp and inv_bill:
                comp = resolve_insurance_company_name(hms_db, inv_bill.get('company_name') or inv_bill.get('insurance_company'))
            if not comp or comp in ['None', 'null', 'undefined']:
                comp = "-"

            # ── Ref ID / Pre-auth (strictly from actual records) ──
            ref_id = None
            if ins_visit:
                ref_id = str(ins_visit.get('referral_number') or ins_visit.get('member_visit_reference') or '').strip()
            if not ref_id and ins_member:
                ref_id = str(ins_member.get('referral_number') or ins_member.get('card_no') or ins_member.get('smart_card') or ins_member.get('echs_card') or ins_member.get('policy_number') or '').strip()
            if not ref_id and ins_claim:
                ref_id = str(ins_claim.get('policy_no') or ins_claim.get('pre_auth_id') or ins_claim.get('approval_number') or '').strip()
            if not ref_id and adm:
                ref_id = str(adm.get('ref_id') or adm.get('pre_auth_id') or adm.get('approval_number') or '').strip()
            if not ref_id and inv_bill:
                ref_id = str(inv_bill.get('ref_id') or inv_bill.get('referral_number') or '').strip()
            if not ref_id or ref_id in ['None', 'null', 'undefined']:
                ref_id = "-"

            # ── Claim Intimation (strictly from actual records) ──
            claim_int = None
            if ins_claim:
                claim_int = str(ins_claim.get('claim_id') or ins_claim.get('claim_number') or '').strip()
            if not claim_int and ins_visit:
                claim_int = str(ins_visit.get('opd_registration_number') or ins_visit.get('referral_number') or ins_visit.get('member_visit_reference') or '').strip()
            if not claim_int and adm:
                claim_int = str(adm.get('claim_intimation_no') or adm.get('claim_number') or '').strip()
            if not claim_int and inv_bill:
                claim_int = str(inv_bill.get('claim_intimation_no') or inv_bill.get('claim_number') or '').strip()
            if not claim_int or claim_int in ['None', 'null', 'undefined']:
                claim_int = "-"

            b_date = inv_bill.get('investBillDate') or inv_bill.get('created_date')
            b_date_str = b_date.strftime("%d/%m/%Y") if hasattr(b_date, 'strftime') else (str(b_date)[:10] if b_date else '-')

            t_start = None
            if ins_visit and ins_visit.get('date_of_referral'):
                r_dt = ins_visit.get('date_of_referral')
                t_start = r_dt.strftime("%d/%m/%Y") if hasattr(r_dt, 'strftime') else str(r_dt)[:10]
            elif ins_visit and ins_visit.get('visit_date'):
                v_dt = ins_visit.get('visit_date')
                t_start = v_dt.strftime("%d/%m/%Y") if hasattr(v_dt, 'strftime') else str(v_dt)[:10]
            elif adm and adm.get('admissionDateTime'):
                adm_dt = adm.get('admissionDateTime')
                t_start = adm_dt.strftime("%d/%m/%Y") if hasattr(adm_dt, 'strftime') else str(adm_dt)[:10]
            else:
                t_start = b_date_str

            t_end = None
            if ins_visit and ins_visit.get('valid_upto'):
                u_dt = ins_visit.get('valid_upto')
                t_end = u_dt.strftime("%d/%m/%Y") if hasattr(u_dt, 'strftime') else str(u_dt)[:10]
            else:
                t_end = b_date_str

            fname = inv_bill.get('firstName') or (pat.get('firstName') if pat else '') or (adm.get('patientName') if adm else '')
            age = inv_bill.get('age') or (pat.get('age') if pat else '') or (adm.get('age') if adm else '')
            age_type = inv_bill.get('age_type') or 'Years'
            name_display = f"{fname} {age} {age_type}".strip()

            addr = ""
            if ins_member:
                m_parts = [
                    str(ins_member.get('member_address_1') or '').strip(),
                    str(ins_member.get('member_address_2') or '').strip(),
                    str(ins_member.get('member_address_3') or '').strip()
                ]
                addr = ", ".join([p for p in m_parts if p])
            if not addr and pat:
                addr = str(pat.get('permanent_address') or pat.get('present_address') or '').strip()
            if not addr and inv_bill:
                addr = str(inv_bill.get('address') or '').strip()
            if not addr or addr in ['None', 'null', 'undefined']:
                addr = "-"

            patient_info = {
                "hospital_name": "Shanmuga Hospital Ltd.,",
                "hospital_address": "24, Saradha College Road, SALEM - 636 007",
                "phone": "0427-2706666 / 87540 33833",
                "cin": "L85110TZ2020PLC033974",
                "ip_number": target_ip or "-",
                "op_number": target_uhid or "-",
                "uhid": target_uhid or "-",
                "patient_name": name_display,
                "name": name_display,
                "age": age,
                "gender": inv_bill.get('gender') or (pat.get('gender') if pat else ''),
                "address": addr,
                "doctor_name": doc_name,
                "doctor": doc_name,
                "claim_intimation_no": claim_int,
                "claim_intimation": claim_int,
                "bill_no": formatted_bno,
                "bill_number": formatted_bno,
                "bill_date": b_date_str,
                "treatment_start": t_start,
                "treatment_end": t_end,
                "doa": t_start,
                "dod": t_end,
                "company_name": comp,
                "company": comp,
                "ref_id": ref_id,
                "approval": ref_id,
                "package_details": pkg_str,
                "diagnosis": diag_str
            }

            bill_meta = {
                "bill_number": formatted_bno,
                "bill_no": formatted_bno,
                "bill_date": b_date_str,
                "treatment_start": t_start,
                "treatment_end": t_end,
                "doa": t_start,
                "dod": t_end,
                "company": comp,
                "company_name": comp,
                "ref_id": ref_id,
                "claim_intimation": claim_int,
                "package_details": pkg_str,
                "diagnosis": diag_str
            }

            return Response({
                "success": True,
                "message": "Success",
                "report_title": "DISCHARGE BILL",
                "patient_info": patient_info,
                "bill_meta": bill_meta,
                "package_details": pkg_str,
                "diagnosis": diag_str,
                "total_amount": round(total_amt, 2),
                "bill_particulars": bill_details,
                "bill_details": bill_details,
                "signatures": {
                    "left_role": "Insurance Executive",
                    "right_role": "General Manager - Insurance"
                },
                "summary": {
                    "gross_bill_amount": round(total_amt, 2),
                    "advance_copay_paid": 0.0,
                    "net_insurance_claim": round(total_amt, 2)
                }
            }, status=status.HTTP_200_OK)

        # ─────────────────────────────────────────────────────────────
        # Case B: Inpatient Discharge Bill (hospital_dischargebilling)
        # ─────────────────────────────────────────────────────────────
        target_ip = dbill.get('ip_number') or dbill.get('ipNumber') if dbill else ip_number
        target_uhid = dbill.get('uhid') if dbill else uhid

        pat = hms_db['hospital_patient'].find_one({"uhid": target_uhid}) if target_uhid else None
        adm = None
        if target_ip:
            adm = hms_db['hospital_admission'].find_one({"$or": [{"ipNumber": target_ip}, {"ip_number": target_ip}]})
        if not adm and target_uhid:
            adm = hms_db['hospital_admission'].find_one({"uhid": target_uhid}, sort=[("admissionDateTime", -1)])

        # Query hospital_insurancemembervisit, hospital_insurancemember, hospital_insuranceclaim for Case B
        ins_visit = None
        bno_cand = search_bill or (str(dbill.get('bill_no') or '').strip() if dbill else '')
        if bno_cand:
            ins_visit = hms_db['hospital_insurancemembervisit'].find_one(
                {"bill_number": bno_cand, "is_active": {"$ne": False}},
                sort=[("visit_date", -1), ("created_date", -1)]
            )
        if not ins_visit and target_uhid:
            ins_visit = hms_db['hospital_insurancemembervisit'].find_one(
                {"uhid": target_uhid, "is_active": {"$ne": False}},
                sort=[("visit_date", -1), ("created_date", -1)]
            )
        ins_member = None
        if ins_visit and ins_visit.get('member_number'):
            ins_member = hms_db['hospital_insurancemember'].find_one({"member_number": ins_visit.get('member_number')})
        if not ins_member and target_uhid:
            ins_member = hms_db['hospital_insurancemember'].find_one({"uhid": target_uhid})

        ins_claim = None
        if target_ip and target_uhid:
            ins_claim = hms_db['hospital_insuranceclaim'].find_one({"$or": [{"ip_number": target_ip}, {"uhid": target_uhid}], "is_active": True}, sort=[("claim_date", -1)])
        elif target_ip:
            ins_claim = hms_db['hospital_insuranceclaim'].find_one({"ip_number": target_ip, "is_active": True}, sort=[("claim_date", -1)])
        elif target_uhid:
            ins_claim = hms_db['hospital_insuranceclaim'].find_one({"uhid": target_uhid, "is_active": True}, sort=[("claim_date", -1)])

        if not dbill and not adm and not pat:
            return Response({
                "success": True,
                "message": "No record found",
                "report_title": title_to_use,
                "patient_info": None,
                "bill_meta": {},
                "total_amount": 0.0,
                "bill_particulars": [],
                "bill_details": [],
                "package_details": "-",
                "diagnosis": "-",
                "signatures": {
                    "left_role": "Insurance Executive",
                    "right_role": "General Manager - Insurance"
                },
                "summary": {}
            }, status=status.HTTP_200_OK)

        pname = f"{pat.get('firstName', '')} {pat.get('lastName', '')}".strip() if pat else (dbill.get('patient_name') if dbill else (adm.get('patientName') if adm else ''))
        age = (pat.get('age') if pat else None) or (adm.get('age') if adm else '') or ''
        gender = (pat.get('gender') if pat else '') or ''
        age_gender = f"{age} Yrs / {gender}".strip(' /')
        
        addr = ""
        if ins_member:
            m_parts = [
                str(ins_member.get('member_address_1') or '').strip(),
                str(ins_member.get('member_address_2') or '').strip(),
                str(ins_member.get('member_address_3') or '').strip()
            ]
            addr = ", ".join([p for p in m_parts if p])
        if not addr and pat:
            addr = str(pat.get('permanent_address') or pat.get('present_address') or '').strip()
        if not addr or addr in ['None', 'null', 'undefined']:
            addr = "-"

        fallback_doc = (pat.get('doctorName') if pat else '') or (adm.get('doctorName') if adm else '') or ''
        doc_raw = (adm.get('admittingDoctor') if adm else '') or (adm.get('consultingDoctor') if adm else '') or fallback_doc
        doc_name = resolve_doctor_display_name(doc_raw, global_db, fallback_name=fallback_doc)

        comp_name = None
        if ins_claim and ins_claim.get('insurance_company'):
            comp_name = resolve_insurance_company_name(hms_db, ins_claim.get('insurance_company'))
        if not comp_name and ins_visit:
            comp_name = resolve_insurance_company_name(hms_db, ins_visit.get('sh_company_code') or ins_visit.get('company_name'))
        if not comp_name and ins_member:
            comp_name = resolve_insurance_company_name(hms_db, ins_member.get('insurance_type') or ins_member.get('scheme_category'))
        if not comp_name and adm and adm.get('insurance_company'):
            comp_name = resolve_insurance_company_name(hms_db, adm.get('insurance_company'))
        if not comp_name and pat and pat.get('company_name'):
            comp_name = resolve_insurance_company_name(hms_db, pat.get('company_name'))
        if not comp_name and dbill:
            c = dbill.get('company_name', '')
            if c and c != 'N':
                comp_name = resolve_insurance_company_name(hms_db, c)
        if not comp_name or comp_name in ['None', 'null', 'undefined']:
            comp_name = '-'

        room_cat = adm.get('roomNumber') if adm else ''
        if not room_cat and adm and adm.get('room_details'):
            r_list = adm.get('room_details')
            if isinstance(r_list, list) and len(r_list) > 0 and isinstance(r_list[0], dict):
                room_cat = r_list[0].get('roomNo') or ''
        if not room_cat and dbill:
            room_cat = dbill.get('room_number') or ''
        if not room_cat:
            room_cat = '-'

        b_date = dbill.get('bill_date') or dbill.get('created_date') if dbill else None
        b_date_str = b_date.strftime("%d/%m/%Y") if hasattr(b_date, 'strftime') else (str(b_date or '')[:10] or '-')

        adm_dt = adm.get('admissionDateTime') or adm.get('created_date') if adm else None
        adm_dt_str = adm_dt.strftime("%d/%m/%Y") if hasattr(adm_dt, 'strftime') else (str(adm_dt or '')[:10] or '-')

        dis_dt = adm.get('dischargeDateTime') if adm else None
        if not dis_dt and dbill:
            dis_dt = dbill.get('bill_date') or dbill.get('created_date')
        dis_dt_str = dis_dt.strftime("%d/%m/%Y") if hasattr(dis_dt, 'strftime') else (str(dis_dt or '')[:10] or b_date_str)

        days_count = 1
        try:
            if isinstance(adm_dt, datetime) and isinstance(dis_dt, datetime):
                delta = (dis_dt.date() - adm_dt.date()).days
                days_count = max(1, delta)
        except Exception:
            days_count = 1

        claim_no = (
            (dbill.get('claim_number') if dbill else None) or
            (dbill.get('claim_intimation_no') if dbill else None) or
            (ins_claim.get('claim_id') if ins_claim else None) or
            (ins_visit.get('opd_registration_number') if ins_visit else None) or
            (adm.get('claim_number') if adm else None) or
            (adm.get('claim_intimation_no') if adm else None) or
            '-'
        )

        approval_no = (
            (adm.get('approval_number') if adm else None) or
            (dbill.get('approval_number') if dbill else None) or
            (dbill.get('preauth_number') if dbill else None) or
            (ins_visit.get('referral_number') if ins_visit else None) or
            (ins_member.get('referral_number') if ins_member else None) or
            (ins_claim.get('policy_no') if ins_claim else None) or
            (adm.get('ref_id') if adm else None) or
            (adm.get('pre_auth_id') if adm else None) or
            '-'
        )
        b_no = str(dbill.get('bill_no', '')) if dbill else '-'
        ins_bno = str(dbill.get('insurance_bill_number') or '').strip() if dbill else ''

        bill_particulars = []
        if dbill:
            particulars_raw = dbill.get('bill_particulars') or dbill.get('items') or []
            if particulars_raw:
                for idx, p in enumerate(particulars_raw):
                    item_amt = clean_num(p.get('amount') if p.get('amount') is not None else (clean_num(p.get('rate')) * clean_num(p.get('quantity', 1))))
                    iname = p.get('particulars') or p.get('itemName') or p.get('category') or f"Service {idx+1}"
                    bill_particulars.append({
                        "slno": idx + 1,
                        "category": iname,
                        "particulars": iname,
                        "itemName": iname,
                        "units": str(p.get('units') or p.get('quantity') or "1"),
                        "amount": round(item_amt, 2),
                        "price": round(item_amt, 2)
                    })
            else:
                sno = 1
                if dbill.get('procedure_amount'):
                    bill_particulars.append({"slno": sno, "itemName": "Procedure / Treatment Charges", "category": "Procedure / Treatment Charges", "particulars": "Procedure / Treatment Charges", "units": "1", "amount": round(clean_num(dbill['procedure_amount']), 2), "price": round(clean_num(dbill['procedure_amount']), 2)})
                    sno += 1
                if dbill.get('room_rent') or dbill.get('room_charges'):
                    bill_particulars.append({"slno": sno, "itemName": "Room Rent & Nursing Charges", "category": "Room Rent & Nursing Charges", "particulars": "Room Rent & Nursing Charges", "units": "Days", "amount": round(clean_num(dbill.get('room_rent') or dbill.get('room_charges')), 2), "price": round(clean_num(dbill.get('room_rent') or dbill.get('room_charges')), 2)})
                    sno += 1
                if dbill.get('medicines_amount'):
                    bill_particulars.append({"slno": sno, "itemName": "Medicine Charges (Pharmacy)", "category": "Medicine Charges (Pharmacy)", "particulars": "Medicine Charges (Pharmacy)", "units": "Items", "amount": round(clean_num(dbill['medicines_amount']), 2), "price": round(clean_num(dbill['medicines_amount']), 2)})
                    sno += 1
                if dbill.get('investigation_amount') or dbill.get('lab_amount'):
                    bill_particulars.append({"slno": sno, "itemName": "Investigation & Lab Charges", "category": "Investigation & Lab Charges", "particulars": "Investigation & Lab Charges", "units": "Profiles", "amount": round(clean_num(dbill.get('investigation_amount') or dbill.get('lab_amount')), 2), "price": round(clean_num(dbill.get('investigation_amount') or dbill.get('lab_amount')), 2)})
                    sno += 1
                if dbill.get('total_amount') and not bill_particulars:
                    bill_particulars.append({"slno": sno, "itemName": "Hospital Inpatient Charges", "category": "Hospital Inpatient Charges", "particulars": "Hospital Inpatient Charges", "units": "1", "amount": round(clean_num(dbill['total_amount']), 2), "price": round(clean_num(dbill['total_amount']), 2)})

        gross_tot = round(sum(p['amount'] for p in bill_particulars), 2) if bill_particulars else clean_num(dbill.get('total_amount') if dbill else 0.0)
        adv_paid = clean_num(dbill.get('advance_amount') if dbill else 0.0)

        # ── Package details resolution (from Insurance Member Visit first, then package master collections) ──
        pkg_str = "-"
        if ins_visit:
            v_det = str(ins_visit.get('package_details') or '').strip()
            v_code = str(ins_visit.get('package_code') or '').strip()
            v_name = str(ins_visit.get('package_name') or '').strip()
            if v_det and v_det != '-':
                pkg_str = v_det
            elif v_code and v_name:
                pkg_str = f"{v_code} : {v_name}"
            elif v_name:
                pkg_str = v_name
        if pkg_str == "-":
            cand_pkg = (adm.get('packageName') if adm else '') or (adm.get('package_id') if adm else '') or ''
            if cand_pkg:
                matched = resolve_insurance_package(hms_db, cand_pkg)
                pkg_str = matched if matched else cand_pkg

        # ── Diagnosis resolution (strictly from real sources) ──
        diag_str = (
            (adm.get('diagnosis') if adm else '') or
            (ins_visit.get('provisional_diagnosis') if ins_visit else '') or
            (ins_visit.get('brief_clinical_notes') if ins_visit else '') or
            (pat.get('diagnosis') if pat else '') or
            (adm.get('reasonForAdmission') if adm else '') or
            '-'
        ).strip()
        if not diag_str or diag_str in ['None', 'null', 'undefined']:
            diag_str = "-"

        patient_info = {
            "hospital_name": "Shanmuga Hospital Ltd.,",
            "hospital_address": "24, Saradha College Road, SALEM - 636 007",
            "phone": "0427-2706666 / 87540 33833",
            "cin": "L85110TZ2020PLC033974",
            "ip_number": target_ip or "-",
            "op_number": target_uhid or "-",
            "uhid": target_uhid or "-",
            "patient_name": pname,
            "name": f"{pname} {age} Years".strip(),
            "age": age,
            "gender": gender,
            "age_gender": age_gender,
            "address": addr,
            "doctor_name": doc_name,
            "doctor": doc_name,
            "claim_intimation_no": claim_no,
            "claim_intimation": claim_no,
            "bill_no": b_no,
            "bill_number": b_no,
            "insurance_bill_number": ins_bno,
            "bill_date": b_date_str,
            "doa": adm_dt_str,
            "dod": dis_dt_str,
            "treatment_start": adm_dt_str,
            "treatment_end": dis_dt_str,
            "admitted_date": adm_dt_str,
            "discharge_date": dis_dt_str,
            "room_category": room_cat,
            "room": room_cat,
            "company_name": comp_name,
            "insurance_company": comp_name,
            "company": comp_name,
            "days": days_count,
            "total_days": days_count,
            "approval": approval_no,
            "ref_id": approval_no,
            "package_details": pkg_str,
            "diagnosis": diag_str,
            "preauth_amount": clean_num(dbill.get('preauth_amount', 0.0) if dbill else 0.0)
        }

        bill_meta = {
            "bill_number": b_no,
            "bill_no": b_no,
            "insurance_bill_number": ins_bno,
            "bill_date": b_date_str,
            "doa": adm_dt_str,
            "dod": dis_dt_str,
            "treatment_start": adm_dt_str,
            "treatment_end": dis_dt_str,
            "room": room_cat,
            "room_category": room_cat,
            "days": days_count,
            "total_days": days_count,
            "company": comp_name,
            "company_name": comp_name,
            "approval": approval_no,
            "ref_id": approval_no,
            "claim_intimation": claim_no,
            "package_details": pkg_str,
            "diagnosis": diag_str
        }

        return Response({
            "success": True,
            "message": "Success" if (bill_particulars or gross_tot > 0) else "No record found",
            "report_title": title_to_use,
            "patient_info": patient_info,
            "bill_meta": bill_meta,
            "package_details": pkg_str,
            "diagnosis": diag_str,
            "total_amount": round(gross_tot, 2),
            "bill_particulars": bill_particulars,
            "bill_details": bill_particulars,
            "signatures": {
                "left_role": "Insurance Executive",
                "right_role": "General Manager - Insurance"
            },
            "summary": {
                "gross_bill_amount": round(gross_tot, 2),
                "advance_copay_paid": round(adv_paid, 2),
                "net_insurance_claim": round(gross_tot - adv_paid, 2)
            }
        }, status=status.HTTP_200_OK)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"success": False, "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


        return Response({"success": False, "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)




# ─────────────────────────────────────────────────────────────────────────────
# 8. PRESCRIPTION DETAILS API
# ─────────────────────────────────────────────────────────────────────────────
@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def prescription_details_api(request):
    """
    Returns Doctor prescription medication slip matching Prescription Details.pdf.
    Filters: uhid, from_date, to_date.
    NO fallback data: returns empty list if no prescriptions exist in DB.
    """
    client, hms_db, global_db = get_db()
    try:
        uhid = request.GET.get('uhid', '').strip()
        from_date_str = request.GET.get('from_date') or request.GET.get('start_date')
        to_date_str = request.GET.get('to_date') or request.GET.get('end_date')

        if not uhid:
            return Response({
                "success": True,
                "message": "No record found",
                "report_title": "PRESCRIPTION DETAILS",
                "patient_info": None,
                "prescriptions": [],
                "summary": {}
            }, status=status.HTTP_200_OK)

        pat = hms_db['hospital_patient'].find_one({
            "$or": [{"uhid": uhid}, {"uhid": re.compile(f"^{re.escape(uhid)}$", re.IGNORECASE)}]
        })
        if not pat:
            return Response({
                "success": True,
                "message": "No record found",
                "report_title": "PRESCRIPTION DETAILS",
                "patient_info": None,
                "prescriptions": [],
                "summary": {}
            }, status=status.HTTP_200_OK)

        target_uhid = pat.get('uhid', uhid)
        pname = f"{pat.get('firstName', '')} {pat.get('lastName', '')}".strip() or pat.get('patientName', '')
        adm = hms_db['hospital_admission'].find_one({"uhid": target_uhid}) or {}
        ip_no = adm.get('ipNumber', '')
        room_no = adm.get('roomNumber', '')

        fallback_doc = pat.get('doctorName', '') or ''
        doc_raw = fallback_doc or adm.get('admittingDoctor') or adm.get('consultingDoctor') or ''
        doc_name = resolve_doctor_display_name(doc_raw, global_db, fallback_name=fallback_doc)

        # Fetch prescribed drugs from pharmacy billing or emr for this patient
        pharm_bills = list(hms_db['hospital_pharmacybilling'].find({"uhid": target_uhid}))
        prescriptions = []

        if pharm_bills:
            # Pre-cache item master details
            p_item_ids = set()
            for b in pharm_bills:
                for it in (b.get('medicine_particulars') or b.get('items') or []):
                    iid = it.get('item_id')
                    if iid is not None:
                        try: p_item_ids.add(int(iid))
                        except (ValueError, TypeError): pass

            p_item_map = {}
            if p_item_ids:
                for doc in hms_db['hospital_pharmacyitem'].find(
                    {'item_id': {'$in': list(p_item_ids)}},
                    {'item_id': 1, 'item_name': 1}
                ):
                    p_item_map[doc['item_id']] = doc.get('item_name')

            for b in pharm_bills:
                b_date = b.get('bill_date') or b.get('created_date')
                b_date_str = b_date.strftime("%d/%m/%Y") if isinstance(b_date, datetime) else str(b_date)[:10]

                items = []
                for idx, it in enumerate(b.get('medicine_particulars') or b.get('items') or []):
                    try: iid_int = int(it.get('item_id')) if it.get('item_id') is not None else None
                    except (ValueError, TypeError): iid_int = None
                    master_name = p_item_map.get(iid_int) if iid_int else None

                    items.append({
                        "sl_no": idx + 1,
                        "item_name": it.get('item_name') or it.get('name') or master_name or f"MEDICINE {idx+1}",
                        "qty": int(clean_num(it.get('qty') or it.get('quantity') or 1))
                    })

                if items:
                    prescriptions.append({
                        "prescription_date": b_date_str,
                        "doctor_name": b.get('doctor_name') or doc_name,
                        "department": b.get('department', 'GENERAL MEDICINE'),
                        "items": items
                    })

        patient_info = {
            "patient_name": pname,
            "uhid": target_uhid,
            "op_number": target_uhid,
            "ip_number": ip_no,
            "room_no": room_no,
            "doctor_name": doc_name
        }

        return Response({
            "success": True,
            "message": "Success" if prescriptions else "No record found",
            "report_title": "PRESCRIPTION DETAILS",
            "patient_info": patient_info,
            "prescriptions": prescriptions,
            "summary": {
                "total_prescriptions": len(prescriptions),
                "total_items": sum(len(p['items']) for p in prescriptions)
            }
        }, status=status.HTTP_200_OK)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"success": False, "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


        return Response({"success": False, "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# ─────────────────────────────────────────────────────────────────────────────
# 9. MEDICINE ABSTRACT REPORT API
# ─────────────────────────────────────────────────────────────────────────────
@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def medicine_abstract_api(request):
    """
    Returns summarized IP medicine bills for a patient matching Medicine Abstract Report.pdf.
    Filters: ip_number, uhid, from_date, to_date.
    Columns: Slno, Bill Date, Bill Number, Credit Status, Taxable Amt, Cgst, Sgst, Gst, Bill Amount
    """
    client, hms_db, global_db = get_db()
    try:
        search_ip = (request.GET.get('ip_number') or request.GET.get('ip_no') or '').strip()
        search_uhid = (request.GET.get('uhid') or '').strip()
        from_date_str = request.GET.get('from_date') or request.GET.get('start_date')
        to_date_str = request.GET.get('to_date') or request.GET.get('end_date')

        search_term = search_ip or search_uhid
        if not search_term:
            return Response({
                "success": True,
                "message": "No record found",
                "hospital_name": "SHANMUGA HOSPITAL LIMITED",
                "hospital_address": "51/24, Saradha College Road, Salem - 636007",
                "hospital_phone": "04272706666",
                "report_title": "Medicine Abstract Report",
                "patient_info": None,
                "bills": [],
                "summary": {}
            }, status=status.HTTP_200_OK)

        dt_start = parse_date(from_date_str)
        dt_end = parse_date(to_date_str, is_end=True)

        # 1. Resolve Admission & Patient Info
        adm_doc = None

        # Disambiguate if search_ip is actually a UHID
        if search_ip:
            adm_doc = hms_db['hospital_admission'].find_one(
                {"$or": [
                    {"ipNumber": search_ip},
                    {"ipNumber": re.compile(f"^{re.escape(search_ip)}$", re.IGNORECASE)}
                ]}
            )
            if not adm_doc:
                uhid_cand = hms_db['hospital_admission'].find_one(
                    {"$or": [
                        {"uhid": search_ip},
                        {"uhid": re.compile(f"^{re.escape(search_ip)}$", re.IGNORECASE)}
                    ]},
                    sort=[("admissionDateTime", -1)]
                )
                if uhid_cand:
                    adm_doc = uhid_cand
                    if not search_uhid:
                        search_uhid = search_ip
                    search_ip = adm_doc.get('ipNumber') or ''

        if not search_ip and search_uhid:
            adm_doc = hms_db['hospital_admission'].find_one(
                {"$or": [
                    {"uhid": search_uhid},
                    {"uhid": re.compile(f"^{re.escape(search_uhid)}$", re.IGNORECASE)}
                ]},
                sort=[("admissionDateTime", -1)]
            )
            if adm_doc and adm_doc.get('ipNumber'):
                search_ip = adm_doc.get('ipNumber')

        if search_ip:
            target_ip = search_ip
            target_uhid = (adm_doc.get('uhid') if adm_doc else search_uhid) or search_uhid
            all_ips = {search_ip}
            if adm_doc and adm_doc.get('ipNumber'):
                all_ips.add(adm_doc['ipNumber'])
            all_uhids = {target_uhid} if target_uhid else set()
        else:
            adm_doc = hms_db['hospital_admission'].find_one(
                {"$or": [
                    {"ipNumber": search_term},
                    {"ipNumber": re.compile(f"^{re.escape(search_term)}$", re.IGNORECASE)},
                    {"uhid": search_term},
                    {"uhid": re.compile(f"^{re.escape(search_term)}$", re.IGNORECASE)}
                ]},
                sort=[("admissionDateTime", -1)]
            )
            target_ip = (adm_doc.get('ipNumber') if adm_doc else search_ip) or search_term
            target_uhid = (adm_doc.get('uhid') if adm_doc else search_uhid) or search_term

            all_adms = list(hms_db['hospital_admission'].find({"$or": [
                {"uhid": target_uhid},
                {"uhid": target_ip},
                {"ipNumber": target_ip},
                {"ipNumber": target_uhid}
            ]}))
            all_ips = {a.get('ipNumber') for a in all_adms if a.get('ipNumber')}
            all_ips.add(target_ip)
            all_ips.discard('')
            all_ips.discard(None)
            all_uhids = {a.get('uhid') for a in all_adms if a.get('uhid')}
            all_uhids.add(target_uhid)
            all_uhids.discard('')
            all_uhids.discard(None)

            for pb_cand in hms_db['hospital_pharmacybilling'].find({"$or": [
                {"uhid": {"$in": list(all_uhids)}},
                {"inpatient_number": {"$in": list(all_ips)}}
            ]}, {"inpatient_number": 1, "uhid": 1}).limit(50):
                if pb_cand.get('inpatient_number'):
                    all_ips.add(pb_cand.get('inpatient_number'))
                if pb_cand.get('uhid'):
                    all_uhids.add(pb_cand.get('uhid'))

        adm_day_start = None
        adm_dt = adm_doc.get('admissionDateTime') if adm_doc else None
        if isinstance(adm_dt, datetime):
            adm_day_start = datetime.combine(adm_dt.date(), time.min)
        elif adm_dt:
            parsed_d = parse_date(str(adm_dt)[:10])
            if parsed_d:
                adm_day_start = datetime.combine(parsed_d.date(), time.min)

        patient_doc = hms_db['hospital_patient'].find_one({"uhid": target_uhid})
        if not patient_doc:
            patient_doc = hms_db['hospital_patient'].find_one({"uhid": target_ip})

        patient_name = f"{patient_doc.get('firstName', '')} {patient_doc.get('lastName', '')}".strip() if patient_doc else (adm_doc.get('patientName', '') if adm_doc else '')

        # 2. Ward requests dispatches for this patient across admissions
        wr_or = []
        if search_ip:
            wr_or.append({"inpatient_number": {"$in": list(all_ips)}})
        else:
            for u in all_uhids:
                wr_or.append({"uhid": u})
                wr_or.append({"inpatient_number": u})
            for ip in all_ips:
                wr_or.append({"uhid": ip})
                wr_or.append({"inpatient_number": ip})

        wr_docs = list(hms_db['hospital_pharmacybilling'].find({
            "$or": wr_or,
            "is_ward_request": True,
            "is_active": {"$ne": False},
            "is_deleted": {"$ne": True},
            "is_delete": {"$ne": True}
        }))

        wr_dispatch_map = {}
        dispatch_dates = {}
        for wr in wr_docs:
            for dh in (wr.get('dispatch_history') or []):
                bno = dh.get('bill_no')
                if bno:
                    item_ids = {it.get('item_id') for it in (dh.get('items') or []) if it.get('item_id')}
                    if bno in wr_dispatch_map:
                        wr_dispatch_map[bno].update(item_ids)
                    else:
                        wr_dispatch_map[bno] = item_ids
                    ts = dh.get('timestamp')
                    if ts and bno not in dispatch_dates:
                        try:
                            dispatch_dates[bno] = datetime.fromisoformat(ts[:19])
                        except Exception:
                            pass

        # 3. Query all candidate bills
        bill_query_or = []
        if search_ip:
            bill_query_or.append({"inpatient_number": {"$in": list(all_ips)}})
            if wr_dispatch_map:
                bill_query_or.append({"bill_no": {"$in": list(wr_dispatch_map.keys())}})
        else:
            for u in all_uhids:
                bill_query_or.append({"uhid": u})
                bill_query_or.append({"inpatient_number": u})
            for ip in all_ips:
                bill_query_or.append({"uhid": ip})
                bill_query_or.append({"inpatient_number": ip})
            if wr_dispatch_map:
                bill_query_or.append({"bill_no": {"$in": list(wr_dispatch_map.keys())}})
            if patient_name:
                bill_query_or.append({"patient_name": patient_name})
                bill_query_or.append({"patientname": patient_name})

        raw_bills = list(hms_db['hospital_pharmacybilling'].find({
            "$and": [
                {"$or": bill_query_or},
                {"bill_no": {"$nin": [None, ""]}},
                {"billing_status": {"$nin": ["Cancelled", "deleted"]}},
                {"is_active": {"$ne": False}},
                {"is_deleted": {"$ne": True}},
                {"is_delete": {"$ne": True}},
                {"payment_mode": {"$nin": ["Cash", "cash", "CASH"]}},
                {
                    "$or": [
                        {"is_ward_request": {"$ne": True}},
                        {"dispatch_history": {"$in": [None, []]}},
                        {"billing_status": {"$in": ["Billed", "Completed", "Paid"]}}
                    ]
                }
            ]
        }).sort("created_date", 1))

        # Prefer standalone / child bill docs (no dispatch_history) over parent ward-request docs when bill_no is shared
        def abs_doc_priority(doc):
            u = str(doc.get('uhid') or '').strip()
            ip = str(doc.get('inpatient_number') or '').strip()
            p = str(doc.get('patient_name') or doc.get('patientname') or '').strip()
            dh = doc.get('dispatch_history') or []
            score = 0
            if len(dh) == 0:
                score += 100
            if u in all_uhids or u in all_ips:
                score += 10
            if ip in all_ips or ip in all_uhids:
                score += 10
            if p and patient_name and patient_name.lower() in p.lower():
                score += 5
            return score

        raw_bills.sort(key=abs_doc_priority, reverse=True)

        # Pre-cache stock details for items that might be missing explicit prices
        abs_item_ids = set()
        for b in raw_bills:
            for itm in (b.get('medicine_particulars') or b.get('items') or []):
                iid = itm.get('item_id')
                if iid is not None:
                    try:
                        abs_item_ids.add(int(iid))
                    except (ValueError, TypeError):
                        pass

        abs_stock_map = {}
        abs_stock_fallback = {}
        if abs_item_ids:
            for s in hms_db['hospital_pharmacystock'].find(
                {'item_id': {'$in': list(abs_item_ids) + [str(x) for x in abs_item_ids]}},
                {'item_id': 1, 'batch_number': 1, 'CGST_Percentage': 1, 'SGST_Percentage': 1, 'mrp': 1, 'Selling_Price': 1}
            ):
                try:
                    iid_key = int(s.get('item_id'))
                except (ValueError, TypeError):
                    iid_key = s.get('item_id')
                b_key = str(s.get('batch_number') or '').strip()
                abs_stock_map[(iid_key, b_key)] = s
                abs_stock_fallback[iid_key] = s

        # Helper to process bills with date filter
        def collect_bills(apply_dates=True):
            seen_bids = set()
            out_bills = []
            for b in raw_bills:
                b_no = b.get('bill_no')
                if not b_no or b_no in seen_bids:
                    continue

                b_mode = str(b.get('billing_mode') or '').upper()
                b_type = b.get('bill_type')
                b_pmode = str(b.get('payment_mode') or '').upper()
                b_ip = str(b.get('inpatient_number') or '').strip()
                is_ins = b.get('is_insurance') or str(b.get('customer_type') or '').upper() == 'INSURANCE'

                # Explicitly exclude if payment_mode is Cash
                p_mode_raw = str(b.get('payment_mode') or b.get('payment_method') or (b.get('payment_details', {}).get('method') if isinstance(b.get('payment_details'), dict) else '') or '').strip().lower()
                if p_mode_raw == 'cash':
                    continue

                # Must be IP credit, linked to patient's admission / ward requests, or tagged with inpatient_number
                is_ip_bill = (
                    (b_ip and (b_ip == target_ip or b_ip in all_ips)) or
                    b_no in wr_dispatch_map or
                    'IP' in b_mode or
                    'CREDIT' in b_mode or
                    'CREDIT' in b_pmode or
                    b_type == 18 or
                    is_ins or
                    (patient_name and str(b.get('patient_name') or '').strip().lower() == patient_name.lower())
                )
                if not is_ip_bill:
                    continue

                b_ip = str(b.get('inpatient_number') or '').strip()
                # Determine bill date
                b_dt = dispatch_dates.get(b_no)
                if not b_dt:
                    raw_date = b.get('bill_date') or b.get('created_date')
                    if isinstance(raw_date, datetime):
                        b_dt = raw_date
                    elif isinstance(raw_date, str):
                        try:
                            b_dt = datetime.fromisoformat(raw_date.replace('Z', '+00:00'))
                        except Exception:
                            b_dt = parse_date(raw_date[:10])

                if adm_day_start and b_dt and (b_ip != target_ip):
                    b_check_date = b_dt.date() if hasattr(b_dt, 'date') else (parse_date(str(b_dt)[:10]).date() if parse_date(str(b_dt)[:10]) else None)
                    adm_check_date = adm_day_start.date() if hasattr(adm_day_start, 'date') else (parse_date(str(adm_day_start)[:10]).date() if parse_date(str(adm_day_start)[:10]) else None)
                    if b_check_date and adm_check_date and b_check_date < adm_check_date:
                        continue

                if apply_dates and dt_start and b_dt:
                    b_date_only = b_dt.date() if hasattr(b_dt, 'date') else (parse_date(str(b_dt)[:10]).date() if parse_date(str(b_dt)[:10]) else None)
                    s_date_only = dt_start.date() if hasattr(dt_start, 'date') else (parse_date(str(dt_start)[:10]).date() if parse_date(str(dt_start)[:10]) else None)
                    e_date_only = dt_end.date() if hasattr(dt_end, 'date') else (parse_date(str(dt_end)[:10]).date() if parse_date(str(dt_end)[:10]) else None)
                    if b_date_only and s_date_only and e_date_only:
                        if not (s_date_only <= b_date_only <= e_date_only):
                            continue

                b_date_str = b_dt.strftime("%d/%m/%Y") if b_dt else ""

                allowed_ids = wr_dispatch_map.get(b_no)
                items = b.get('medicine_particulars') or b.get('items') or []

                b_taxable_tot = 0.0
                b_cgst_tot = 0.0
                b_sgst_tot = 0.0
                b_net_tot = 0.0

                for itm in items:
                    it_id = itm.get('item_id')
                    if allowed_ids and it_id not in allowed_ids:
                        continue

                    # If dispatched_qty is explicitly specified and <= 0, item was NOT dispatched in this bill!
                    if itm.get('dispatched_qty') is not None:
                        qty = clean_num(itm.get('dispatched_qty'))
                    else:
                        qty = clean_num(itm.get('qty') or itm.get('quantity') or 0)

                    if qty <= 0:
                        continue

                    # If an item was not billed (no batch and no total/price and not dispatched), skip it
                    if not itm.get('batch_number') and not itm.get('batch') and itm.get('total') is None and itm.get('calculated_price') is None and itm.get('price') is None and itm.get('mrp') is None:
                        continue

                    try:
                        it_id_int = int(it_id) if it_id is not None else None
                    except (ValueError, TypeError):
                        it_id_int = None
                    batch = str(itm.get('batch_number') or itm.get('batch') or '').strip()
                    stk_doc = abs_stock_map.get((it_id_int, batch))
                    stk_fallback = abs_stock_fallback.get(it_id_int, {})

                    raw_price = itm.get('mrp') or itm.get('price')
                    if raw_price is not None and str(raw_price).strip() != "":
                        price = clean_num(raw_price)
                    elif stk_doc and stk_doc.get('mrp') is not None:
                        price = clean_num(stk_doc.get('mrp'))
                    elif stk_fallback.get('mrp') is not None:
                        price = clean_num(stk_fallback.get('mrp'))
                    elif stk_doc and stk_doc.get('Selling_Price') is not None:
                        price = clean_num(stk_doc.get('Selling_Price'))
                    elif stk_fallback.get('Selling_Price') is not None:
                        price = clean_num(stk_fallback.get('Selling_Price'))
                    else:
                        price = 0.0

                    calc_price = round(price * qty, 2)

                    stored_taxable = itm.get('taxable_value') or itm.get('product_value')
                    stored_cgst = itm.get('CGST_Amt')
                    stored_sgst = itm.get('SGST_Amt')
                    stored_total = itm.get('total') or itm.get('total_amount')

                    # Pharmacy medicines standard: 2.5% CGST + 2.5% SGST = 5% GST (or exact batch stock / itm)
                    cgst_pct = clean_num(itm.get('cgst_pct') or itm.get('CGST_Percentage') or (stk_doc.get('CGST_Percentage') if stk_doc else None) or 2.5)
                    sgst_pct = clean_num(itm.get('sgst_pct') or itm.get('SGST_Percentage') or (stk_doc.get('SGST_Percentage') if stk_doc else None) or 2.5)
                    tot_tax_pct = (cgst_pct + sgst_pct) / 100.0

                    if stored_taxable is not None and stored_total is not None:
                        taxable = round(clean_num(stored_taxable), 2)
                        cgst = round(clean_num(stored_cgst) if stored_cgst is not None else (taxable * (cgst_pct / 100.0)), 2)
                        sgst = round(clean_num(stored_sgst) if stored_sgst is not None else (taxable * (sgst_pct / 100.0)), 2)
                        item_amt = round(clean_num(stored_total), 2)
                    else:
                        # In Hospital Pharmacy MRP billing, calc_price is the tax-inclusive retail price
                        # Back out the taxable base without double taxation
                        if tot_tax_pct > 0:
                            approx_taxable = round(calc_price / (1.0 + tot_tax_pct), 2)
                            cgst = round(approx_taxable * (cgst_pct / 100.0), 2)
                            sgst = round(approx_taxable * (sgst_pct / 100.0), 2)
                            gst = round(cgst + sgst, 2)
                            taxable = round(calc_price - gst, 2)
                            item_amt = calc_price
                        else:
                            taxable = calc_price
                            cgst = 0.0
                            sgst = 0.0
                            item_amt = calc_price

                    b_taxable_tot += taxable
                    b_cgst_tot += cgst
                    b_sgst_tot += sgst
                    b_net_tot += item_amt

                if b_net_tot <= 0:
                    continue

                seen_bids.add(b_no)

                b_taxable_tot = round(b_taxable_tot, 2)
                b_cgst_tot = round(b_cgst_tot, 2)
                b_sgst_tot = round(b_sgst_tot, 2)
                b_gst_tot = round(b_cgst_tot + b_sgst_tot, 2)
                b_net_tot = round(b_net_tot, 2)

                # Calculate actual discount
                items_disc = round(sum(clean_num(itm.get('discount_amount') or itm.get('discount') or 0) for itm in (b.get('medicine_particulars') or b.get('items') or [])), 2)
                overall_disc = clean_num(b.get('overall_discount_amount') or (b.get('overall_discount_value') if str(b.get('overall_discount_type')).lower() == 'amount' else 0))
                stored_net = clean_num(b.get('net_amount'))

                # If stored_net matches the gross item total within rounding (e.g. 306.0 vs 305.70),
                # it proves NO discount was applied to this bill regardless of any stale/dirty discount fields
                if stored_net > 0 and abs(stored_net - b_net_tot) <= 2.0:
                    b_disc = 0.0
                    bill_final_net = stored_net
                elif items_disc > 0 or overall_disc > 0:
                    b_disc = min(b_net_tot, round(items_disc + overall_disc, 2))
                    expected_net = round(b_net_tot - b_disc, 2)
                    bill_final_net = stored_net if (stored_net > 0 and abs(stored_net - expected_net) <= 2.0) else expected_net
                elif clean_num(b.get('discount_amount')) > 0 and stored_net > 0 and stored_net < (b_net_tot - 0.5):
                    b_disc = round(b_net_tot - stored_net, 2)
                    bill_final_net = stored_net
                else:
                    b_disc = 0.0
                    # If allowed_ids filtered a parent ward-request doc, stored_net may be the un-split request total
                    if allowed_ids and stored_net > (b_net_tot + 5.0):
                        bill_final_net = b_net_tot
                    else:
                        bill_final_net = stored_net if stored_net > 0 else b_net_tot

                naive_dt = b_dt.replace(tzinfo=None) if (b_dt and hasattr(b_dt, 'tzinfo') and b_dt.tzinfo is not None) else (b_dt or datetime.min)
                out_bills.append({
                    "bill_date": b_date_str,
                    "bill_number": b_no,
                    "uhid": target_uhid,
                    "ip_number": target_ip,
                    "credit_status": "IP CREDITS",
                    "taxable_amt": b_taxable_tot,
                    "cgst": b_cgst_tot,
                    "sgst": b_sgst_tot,
                    "gst": b_gst_tot,
                    "discount_amount": b_disc,
                    "bill_amount": bill_final_net,
                    "net_amount": bill_final_net,
                    "sort_key": naive_dt
                })

            out_bills.sort(key=lambda x: (x["sort_key"], x["bill_number"]))
            for idx, ob in enumerate(out_bills, 1):
                ob["sl_no"] = idx
                del ob["sort_key"]
            return out_bills

        bills = collect_bills(apply_dates=True)

        total_taxable = round(sum(b['taxable_amt'] for b in bills), 2)
        total_cgst = round(sum(b['cgst'] for b in bills), 2)
        total_sgst = round(sum(b['sgst'] for b in bills), 2)
        total_gst = round(sum(b['gst'] for b in bills), 2)
        total_discount = round(sum(b.get('discount_amount', 0) for b in bills), 2)
        total_bill_amount = round(sum(b['bill_amount'] for b in bills), 2)

        fallback_doc = (
            (patient_doc.get('doctorName') if patient_doc else '') or 
            (patient_doc.get('doctor') if patient_doc else '') or
            (patient_doc.get('consultingDoctor') if patient_doc else '') or
            ''
        )
        doc_raw = (
            (adm_doc.get('doctorName') if adm_doc else '') or
            (adm_doc.get('admittingDoctor') if adm_doc else '') or 
            (adm_doc.get('consultingDoctor') if adm_doc else '') or 
            (adm_doc.get('doctor') if adm_doc else '') or
            fallback_doc
        )
        doc_name = resolve_doctor_display_name(doc_raw, global_db, fallback_name=fallback_doc)
        if doc_name and doc_name.isdigit():
            if fallback_doc and not str(fallback_doc).strip().isdigit():
                doc_name = str(fallback_doc).strip()
        comp_name = (adm_doc.get('insurance_company') if adm_doc else '') or (patient_doc.get('company_name') if patient_doc else '') or ''

        age_val = (patient_doc.get('age') if patient_doc else None) or (adm_doc.get('age') if adm_doc else '') or ''
        gender_val = (patient_doc.get('gender') if patient_doc else None) or (adm_doc.get('gender') if adm_doc else '') or ''
        age_gender_str = "/".join([p for p in [str(age_val).strip(), str(gender_val).strip().upper()] if p])

        def _fmt_ist_date(val):
            if not val:
                return ''
            if isinstance(val, datetime):
                return (val + timedelta(hours=5, minutes=30)).strftime("%d/%m/%Y")
            return str(val).strip()[:10]

        adm_dt = adm_doc.get('admissionDateTime') if adm_doc else None
        admitted_date_str = _fmt_ist_date(adm_dt)

        dis_dt = adm_doc.get('dischargeDateTime') if adm_doc else None
        if not dis_dt and target_ip:
            dis_doc = hms_db['hospital_dischargebilling'].find_one(
                {"$or": [{"ip_number": target_ip}, {"ipNumber": target_ip}], "is_cancelled": {"$ne": True}},
                {"dischargeDateTime": 1, "discharge_date": 1, "_id": 0}
            )
            if dis_doc:
                dis_dt = dis_doc.get('dischargeDateTime') or dis_doc.get('discharge_date')
        discharge_date_str = _fmt_ist_date(dis_dt)

        return Response({
            "success": True,
            "message": "Success" if bills else "No record found",
            "hospital_name": "SHANMUGA HOSPITAL LIMITED",
            "hospital_address": "51/24, Saradha College Road, Salem - 636007",
            "hospital_phone": "04272706666",
            "report_title": "Medicine Abstract Report",
            "patient_info": {
                "patient_name": patient_name,
                "ip_number": target_ip,
                "uhid": target_uhid,
                "op_number": target_uhid,
                "age_gender": age_gender_str,
                "admitted_date": admitted_date_str,
                "discharge_date": discharge_date_str,
                "doctor_name": doc_name,
                "doctor": doc_name,
                "company": comp_name,
                "company_name": comp_name,
                "insurance_company": comp_name
            },
            "bills": bills,
            "summary": {
                "total_taxable": total_taxable,
                "total_cgst": total_cgst,
                "total_sgst": total_sgst,
                "total_gst": total_gst,
                "total_discount": total_discount,
                "total_bill_amount": total_bill_amount
            }
        }, status=status.HTTP_200_OK)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"success": False, "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


        return Response({"success": False, "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# ─────────────────────────────────────────────────────────────────────────────
# 10. GET IP NUMBERS BY UHID API
# ─────────────────────────────────────────────────────────────────────────────
@api_view(['GET'])
@permission_classes([AllowAny])
def get_ip_numbers_by_uhid_api(request):
    """
    Given a UHID (or IP number/search term), returns matching IP admissions 
    so users can pick the exact admission for reports.
    """
    uhid = (request.GET.get('uhid') or request.GET.get('term') or '').strip()
    if not uhid or len(uhid) < 2:
        return Response({"success": True, "admissions": []}, status=status.HTTP_200_OK)

    client, hms_db, global_db = get_db()
    try:
        # Search admissions matching uhid or ipNumber
        query = {
            "$or": [
                {"uhid": uhid},
                {"uhid": re.compile(f"^{re.escape(uhid)}", re.IGNORECASE)},
                {"ipNumber": uhid},
                {"ipNumber": re.compile(f"^{re.escape(uhid)}", re.IGNORECASE)}
            ]
        }
        adms = list(hms_db['hospital_admission'].find(query).sort("admissionDateTime", -1).limit(30))
        
        # If no admission found, check if uhid belongs to hospital_patient and get their admissions
        if not adms:
            pat = hms_db['hospital_patient'].find_one({
                "$or": [
                    {"uhid": uhid},
                    {"uhid": re.compile(f"^{re.escape(uhid)}", re.IGNORECASE)}
                ]
            })
            if pat and pat.get('uhid'):
                p_uhid = pat['uhid']
                adms = list(hms_db['hospital_admission'].find({"uhid": p_uhid}).sort("admissionDateTime", -1).limit(30))

        seen_ips = set()
        pat_name_cache = {}
        out = []
        for a in adms:
            ip = a.get('ipNumber')
            if not ip or ip in seen_ips:
                continue
            seen_ips.add(ip)

            p_uhid = a.get('uhid') or uhid
            p_name = a.get('patientName') or a.get('patient_name') or ''
            if not p_name and p_uhid:
                if p_uhid not in pat_name_cache:
                    pat_doc = hms_db['hospital_patient'].find_one({"uhid": p_uhid}, {"firstName": 1, "lastName": 1, "name": 1})
                    if pat_doc:
                        pat_name_cache[p_uhid] = f"{pat_doc.get('firstName', '')} {pat_doc.get('lastName', '')}".strip() or pat_doc.get('name', '')
                    else:
                        pat_name_cache[p_uhid] = ''
                p_name = pat_name_cache[p_uhid]
            
            adm_dt = a.get('admissionDateTime')
            adm_dt_str = adm_dt.strftime('%d/%m/%Y %I:%M %p') if isinstance(adm_dt, datetime) else str(adm_dt or '')
            dis_dt = a.get('dischargeDateTime')
            dis_dt_str = dis_dt.strftime('%d/%m/%Y %I:%M %p') if isinstance(dis_dt, datetime) else str(dis_dt or '')
            
            out.append({
                "ip_number": ip,
                "uhid": p_uhid,
                "patient_name": p_name,
                "admission_date": adm_dt_str,
                "discharge_date": dis_dt_str,
                "doctor_name": a.get('doctorName') or a.get('admittingDoctor') or a.get('consultingDoctor') or '',
                "room_no": a.get('roomNo') or a.get('bedNo') or ''
            })
        
        return Response({"success": True, "admissions": out}, status=status.HTTP_200_OK)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"success": False, "message": str(e), "admissions": []}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# ─────────────────────────────────────────────────────────────────────────────
# 11. OLD PHARMACY IP REPORTS (hospital_oldpharmacybillingip: Sep–Nov 2026)
# ─────────────────────────────────────────────────────────────────────────────
def _parse_old_bill_dt_ist(raw_date):
    """Parse UTC ISO string or datetime from hospital_oldpharmacybillingip into naive IST datetime."""
    if not raw_date:
        return None
    if isinstance(raw_date, datetime):
        dt = raw_date
    else:
        s = str(raw_date).strip()
        try:
            dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
        except Exception:
            dt = parse_date(s[:10])
            if not dt:
                return None
    if dt.tzinfo is not None:
        dt = (dt + timedelta(hours=5, minutes=30)).replace(tzinfo=None)
    elif isinstance(raw_date, str) and raw_date.strip().endswith('Z'):
        dt = dt + timedelta(hours=5, minutes=30)
    return dt


def _resolve_old_patient_context(hms_db, global_db, search_ip='', search_uhid='', search_bill=''):
    """Resolve admission, patient_info, all_ips, all_uhids, and patient_name for old pharmacy IP reports."""
    search_term = search_ip or search_uhid
    if not search_term and search_bill:
        b_sample = hms_db['hospital_oldpharmacybillingip'].find_one({
            "$or": [
                {"bill_no": search_bill},
                {"bill_no": re.compile(f"^{re.escape(search_bill)}$", re.IGNORECASE)}
            ]
        })
        if b_sample:
            search_uhid = b_sample.get('uhid') or ''
            search_ip = b_sample.get('inpatient_number') or ''
            search_term = search_ip or search_uhid

    if not search_term:
        return None

    adm_doc = None
    if search_ip:
        adm_doc = hms_db['hospital_admission'].find_one({
            "$or": [
                {"ipNumber": search_ip},
                {"ipNumber": re.compile(f"^{re.escape(search_ip)}$", re.IGNORECASE)}
            ]
        })
        if not adm_doc:
            uhid_cand = hms_db['hospital_admission'].find_one(
                {"$or": [
                    {"uhid": search_ip},
                    {"uhid": re.compile(f"^{re.escape(search_ip)}$", re.IGNORECASE)}
                ]},
                sort=[("admissionDateTime", -1)]
            )
            if uhid_cand:
                adm_doc = uhid_cand
                if not search_uhid:
                    search_uhid = search_ip
                search_ip = adm_doc.get('ipNumber') or ''

    if not search_ip and search_uhid:
        adm_doc = hms_db['hospital_admission'].find_one(
            {"$or": [
                {"uhid": search_uhid},
                {"uhid": re.compile(f"^{re.escape(search_uhid)}$", re.IGNORECASE)}
            ]},
            sort=[("admissionDateTime", -1)]
        )
        if adm_doc and adm_doc.get('ipNumber'):
            search_ip = adm_doc.get('ipNumber')

    if search_ip:
        target_ip = search_ip
        target_uhid = (adm_doc.get('uhid') if adm_doc else search_uhid) or search_uhid
        all_ips = {search_ip}
        if adm_doc and adm_doc.get('ipNumber'):
            all_ips.add(adm_doc['ipNumber'])
        all_uhids = {target_uhid} if target_uhid else set()
    else:
        adm_doc = hms_db['hospital_admission'].find_one(
            {"$or": [
                {"ipNumber": search_term},
                {"ipNumber": re.compile(f"^{re.escape(search_term)}$", re.IGNORECASE)},
                {"uhid": search_term},
                {"uhid": re.compile(f"^{re.escape(search_term)}$", re.IGNORECASE)}
            ]},
            sort=[("admissionDateTime", -1)]
        )
        target_ip = (adm_doc.get('ipNumber') if adm_doc else search_ip) or search_term
        target_uhid = (adm_doc.get('uhid') if adm_doc else search_uhid) or search_term
        all_adms = list(hms_db['hospital_admission'].find({"$or": [
            {"uhid": target_uhid}, {"uhid": target_ip},
            {"ipNumber": target_ip}, {"ipNumber": target_uhid}
        ]}))
        all_ips = {a.get('ipNumber') for a in all_adms if a.get('ipNumber')}
        all_ips.add(target_ip)
        all_ips.discard('')
        all_ips.discard(None)
        all_uhids = {a.get('uhid') for a in all_adms if a.get('uhid')}
        all_uhids.add(target_uhid)
        all_uhids.discard('')
        all_uhids.discard(None)

        for pb_cand in hms_db['hospital_oldpharmacybillingip'].find({"$or": [
            {"uhid": {"$in": list(all_uhids)}},
            {"inpatient_number": {"$in": list(all_ips)}}
        ]}, {"inpatient_number": 1, "uhid": 1}).limit(50):
            if pb_cand.get('inpatient_number'):
                all_ips.add(pb_cand.get('inpatient_number'))
            if pb_cand.get('uhid'):
                all_uhids.add(pb_cand.get('uhid'))

    patient_doc = None
    if target_uhid:
        patient_doc = hms_db['hospital_patient'].find_one({
            "$or": [
                {"uhid": target_uhid},
                {"uhid": re.compile(f"^{re.escape(target_uhid)}$", re.IGNORECASE)}
            ]
        })
    elif target_ip:
        patient_doc = hms_db['hospital_patient'].find_one({
            "$or": [
                {"uhid": target_ip},
                {"uhid": re.compile(f"^{re.escape(target_ip)}$", re.IGNORECASE)}
            ]
        }) if (target_uhid or target_ip) else None

    patient_name = f"{patient_doc.get('firstName', '')} {patient_doc.get('lastName', '')}".strip() if patient_doc else (adm_doc.get('patientName', '') if adm_doc else '')
    age_val = (patient_doc.get('age') if patient_doc else None) or (adm_doc.get('age') if adm_doc else '')
    gender_val = (patient_doc.get('gender') if patient_doc else 'FEMALE') or 'FEMALE'

    fallback_doc = (
        (patient_doc.get('doctorName') if patient_doc else '') or
        (patient_doc.get('doctor') if patient_doc else '') or
        (patient_doc.get('consultingDoctor') if patient_doc else '') or ''
    )
    doc_raw = (
        (adm_doc.get('doctorName') if adm_doc else '') or
        (adm_doc.get('admittingDoctor') if adm_doc else '') or
        (adm_doc.get('consultingDoctor') if adm_doc else '') or
        (adm_doc.get('doctor') if adm_doc else '') or
        fallback_doc
    )
    doc_name = resolve_doctor_display_name(doc_raw, global_db, fallback_name=fallback_doc)
    if doc_name and doc_name.isdigit() and fallback_doc and not str(fallback_doc).strip().isdigit():
        doc_name = str(fallback_doc).strip()
    comp_name = (adm_doc.get('insurance_company') if adm_doc else '') or (patient_doc.get('company_name') if patient_doc else '') or ''

    room_no = ''
    if adm_doc:
        room_details = adm_doc.get('room_details') or []
        active_r = next((r.get('roomNo') for r in reversed(room_details) if r.get('is_roomActive')), None)
        if not active_r and room_details:
            active_r = room_details[-1].get('roomNo')
        room_no = active_r or adm_doc.get('roomNumber', '') or ''

    adm_dt = adm_doc.get('admissionDateTime') if adm_doc else None
    admitted_date_str = adm_dt.strftime("%d/%m/%Y") if isinstance(adm_dt, datetime) else (str(adm_dt)[:10] if adm_dt else '')
    dis_dt = adm_doc.get('dischargeDateTime') if adm_doc else None
    discharge_date_str = dis_dt.strftime("%d/%m/%Y") if isinstance(dis_dt, datetime) else (str(dis_dt)[:10] if dis_dt else '')

    adm_day_start = None
    if isinstance(adm_dt, datetime):
        adm_day_start = datetime.combine(adm_dt.date(), time.min)
    elif adm_dt:
        parsed_d = parse_date(str(adm_dt)[:10])
        if parsed_d:
            adm_day_start = datetime.combine(parsed_d.date(), time.min)

    return {
        "target_ip": target_ip,
        "target_uhid": target_uhid,
        "all_ips": all_ips,
        "all_uhids": all_uhids,
        "search_ip": search_ip,
        "adm_day_start": adm_day_start,
        "patient_name": patient_name,
        "patient_info": {
            "uhid": target_uhid,
            "op_number": target_uhid,
            "ip_number": target_ip,
            "patient_name": patient_name,
            "age_gender": f"{age_val}/{str(gender_val).upper()}",
            "admitted_date": admitted_date_str,
            "discharge_date": discharge_date_str,
            "room_no": room_no,
            "doctor_name": doc_name,
            "doctor": doc_name,
            "company": comp_name,
            "company_name": comp_name,
            "insurance_company": comp_name,
        }
    }


def _fetch_old_bills_and_lookups(hms_db, ctx):
    """Fetch matching bills from hospital_oldpharmacybillingip and pre-cache item master & stock metadata."""
    bill_query_or = []
    if ctx["search_ip"]:
        bill_query_or.append({"inpatient_number": {"$in": list(ctx["all_ips"])}})
    else:
        for ip in ctx["all_ips"]:
            bill_query_or.append({"inpatient_number": ip})
            bill_query_or.append({"uhid": ip})
        for u in ctx["all_uhids"]:
            bill_query_or.append({"uhid": u})
            bill_query_or.append({"inpatient_number": u})

    raw_bills = list(hms_db['hospital_oldpharmacybillingip'].find({
        "$and": [
            {"$or": bill_query_or},
            {"bill_no": {"$nin": [None, ""]}},
            {"billing_status": {"$nin": ["Cancelled", "deleted"]}},
            {"payment_mode": {"$nin": ["Cash", "cash", "CASH"]}},
            {"is_active": {"$ne": False}},
            {"is_deleted": {"$ne": True}},
            {"is_delete": {"$ne": True}},
        ]
    }))

    all_item_ids = set()
    for b in raw_bills:
        for itm in (b.get('medicine_particulars') or b.get('items') or []):
            iid = itm.get('item_id')
            if iid is not None:
                try:
                    all_item_ids.add(int(iid))
                except (ValueError, TypeError):
                    pass

    item_master_map = {}
    stock_map = {}
    stock_item_fallback = {}
    if all_item_ids:
        id_variants = list(all_item_ids) + [str(x) for x in all_item_ids]
        for doc in hms_db['hospital_pharmacyitem'].find(
            {'item_id': {'$in': id_variants}},
            {'item_id': 1, 'item_name': 1, 'hsn': 1, 'brand_name': 1}
        ):
            try:
                item_master_map[int(doc['item_id'])] = doc
            except Exception:
                pass
            item_master_map[str(doc.get('item_id'))] = doc

        for s in hms_db['hospital_pharmacystock'].find(
            {'item_id': {'$in': id_variants}},
            {'item_id': 1, 'batch_number': 1, 'expiry_date': 1, 'CGST_Percentage': 1, 'SGST_Percentage': 1, 'mrp': 1, 'Selling_Price': 1}
        ):
            try:
                iid_key = int(s.get('item_id'))
            except (ValueError, TypeError):
                iid_key = s.get('item_id')
            b_key = str(s.get('batch_number') or '').strip()
            k = (iid_key, b_key)
            if k not in stock_map or s.get('expiry_date'):
                stock_map[k] = s
            if iid_key not in stock_item_fallback or s.get('expiry_date'):
                stock_item_fallback[iid_key] = s

    return raw_bills, item_master_map, stock_map, stock_item_fallback


def _compute_old_bill_items_and_taxes(b, b_no, b_date_str, item_master_map, stock_map, stock_item_fallback, target_uhid, target_ip):
    """
    In hospital_oldpharmacybillingip, item price & calculated_price are PRE-TAX (taxable base),
    while net_amount / total_amount on the bill header are GST-inclusive (except 0% GST bills).
    """
    raw_items = b.get('medicine_particulars') or b.get('items') or []
    stored_net = clean_num(b.get('net_amount'))

    pre_sum_taxable = sum(
        clean_num(itm.get('calculated_price') or (clean_num(itm.get('price')) * clean_num(itm.get('qty') or itm.get('quantity') or 0)))
        for itm in raw_items
        if clean_num(itm.get('qty') or itm.get('quantity') or 0) > 0
    )
    is_zero_gst_bill = stored_net > 0 and abs(pre_sum_taxable - stored_net) <= 0.50

    items_list = []
    tax_slab_map = {}
    b_taxable_tot = 0.0
    b_cgst_tot = 0.0
    b_sgst_tot = 0.0
    b_net_tot = 0.0

    for itm in raw_items:
        qty = clean_num(itm.get('qty') or itm.get('quantity') or 0)
        if qty <= 0:
            continue

        it_id = itm.get('item_id')
        try:
            it_id_int = int(it_id) if it_id is not None else None
        except (ValueError, TypeError):
            it_id_int = None

        im_doc = item_master_map.get(it_id_int) or item_master_map.get(str(it_id), {})
        batch = str(itm.get('batch_number') or itm.get('batch') or '').strip()
        stk_doc = stock_map.get((it_id_int, batch))
        stk_fallback = stock_item_fallback.get(it_id_int, {})

        part_name = itm.get('item_name') or itm.get('name') or im_doc.get('item_name') or "MEDICINE"
        base_unit_price = clean_num(itm.get('price'))
        taxable = round(clean_num(itm.get('calculated_price') if itm.get('calculated_price') is not None else (base_unit_price * qty)), 2)

        exp_raw = (stk_doc.get('expiry_date') if stk_doc else None) or stk_fallback.get('expiry_date')
        exp_str = "-"
        if isinstance(exp_raw, datetime):
            exp_str = exp_raw.strftime("%m/%Y")
        elif exp_raw:
            exp_str = str(exp_raw)[:10]

        hsn = str(itm.get('hsn_code') or itm.get('hsn') or im_doc.get('hsn') or "300490").strip() or "300490"

        if is_zero_gst_bill:
            cgst_pct = 0.0
            sgst_pct = 0.0
        else:
            cgst_pct = clean_num((stk_doc.get('CGST_Percentage') if stk_doc else None) if (stk_doc and stk_doc.get('CGST_Percentage') is not None) else (stk_fallback.get('CGST_Percentage') if stk_fallback.get('CGST_Percentage') is not None else 2.5))
            sgst_pct = clean_num((stk_doc.get('SGST_Percentage') if stk_doc else None) if (stk_doc and stk_doc.get('SGST_Percentage') is not None) else (stk_fallback.get('SGST_Percentage') if stk_fallback.get('SGST_Percentage') is not None else 2.5))

        cgst = round(taxable * (cgst_pct / 100.0), 2)
        sgst = round(taxable * (sgst_pct / 100.0), 2)
        item_amt = round(taxable + cgst + sgst, 2)
        unit_mrp = round(item_amt / qty, 2) if qty > 0 else 0.0

        b_taxable_tot += taxable
        b_cgst_tot += cgst
        b_sgst_tot += sgst
        b_net_tot += item_amt

        slab_key = f"{int(cgst_pct + sgst_pct)}%"
        if slab_key not in tax_slab_map:
            tax_slab_map[slab_key] = {"tax_slab": slab_key, "taxable_value": 0.0, "cgst": 0.0, "sgst": 0.0, "total_tax": 0.0}
        tax_slab_map[slab_key]["taxable_value"] += taxable
        tax_slab_map[slab_key]["cgst"] += cgst
        tax_slab_map[slab_key]["sgst"] += sgst
        tax_slab_map[slab_key]["total_tax"] += (cgst + sgst)

        items_list.append({
            "sl_no": len(items_list) + 1,
            "bill_date": b_date_str,
            "bill_no": b_no,
            "uhid": target_uhid,
            "ip_number": target_ip,
            "qty": int(qty) if float(qty).is_integer() else qty,
            "particulars": part_name,
            "batch": batch,
            "expiry": exp_str,
            "rate": unit_mrp,
            "price": unit_mrp,
            "amount": item_amt,
            "hsn": hsn,
            "cgst_pct": cgst_pct,
            "cgst": cgst,
            "cgst_amt": cgst,
            "sgst_pct": sgst_pct,
            "sgst": sgst,
            "sgst_amt": sgst,
            "taxable_amt": taxable
        })

    b_taxable_tot = round(b_taxable_tot, 2)
    b_cgst_tot = round(b_cgst_tot, 2)
    b_sgst_tot = round(b_sgst_tot, 2)
    b_gst_tot = round(b_cgst_tot + b_sgst_tot, 2)
    b_net_tot = round(b_net_tot, 2)

    overall_disc = clean_num(b.get('overall_discount_amount') or 0)
    bill_final_net = stored_net if stored_net > 0 else b_net_tot
    return items_list, tax_slab_map, b_taxable_tot, b_cgst_tot, b_sgst_tot, b_gst_tot, overall_disc, bill_final_net, b_net_tot


@api_view(['GET'])
# @permission_classes([HasRoleAndDataPermission])
def patient_wise_pharmacy_ip_bill_old_api(request):
    """
    Cloned PATIENT WISE PHARMACY IP BILL DETAILED API backed by hospital_oldpharmacybillingip
    (historical bills from 2026-09-13 to 2026-11-14).
    """
    client, hms_db, global_db = get_db()
    try:
        search_uhid = (request.GET.get('uhid') or '').strip()
        search_ip = (request.GET.get('ip_number') or request.GET.get('ip_no') or '').strip()
        search_bill = (request.GET.get('bill_number') or request.GET.get('bill_no') or '').strip()
        dt_start = parse_date(request.GET.get('from_date') or request.GET.get('start_date'))
        dt_end = parse_date(request.GET.get('to_date') or request.GET.get('end_date'), is_end=True)

        ctx = _resolve_old_patient_context(hms_db, global_db, search_ip, search_uhid, search_bill)
        if not ctx:
            return Response({
                "success": True,
                "message": "No record found",
                "report_title": "PATIENT WISE PHARMACY IP BILL DETAILED",
                "patient_info": None,
                "bills": [],
                "data": [],
                "items": [],
                "summary": {}
            }, status=status.HTTP_200_OK)

        raw_bills, item_master_map, stock_map, stock_item_fallback = _fetch_old_bills_and_lookups(hms_db, ctx)
        if not raw_bills:
            return Response({
                "success": True,
                "message": "No record found",
                "report_title": "PATIENT WISE PHARMACY IP BILL DETAILED",
                "patient_info": ctx["patient_info"],
                "bills": [],
                "data": [],
                "items": [],
                "summary": {}
            }, status=status.HTTP_200_OK)

        b_out = []
        f_items = []
        seen_bill_nos = set()
        tax_grand = cgst_grand = sgst_grand = net_grand = 0.0

        for b in raw_bills:
            b_no = b.get('bill_no') or f"PH_{b.get('Bill_id')}"
            if b_no in seen_bill_nos:
                continue
            if search_bill and search_bill.lower() not in b_no.lower():
                continue

            b_dt = _parse_old_bill_dt_ist(b.get('bill_date') or b.get('created_date'))
            b_ip = str(b.get('inpatient_number') or '').strip()
            if ctx["adm_day_start"] and b_dt and b_ip != ctx["target_ip"]:
                if b_dt.date() < ctx["adm_day_start"].date():
                    continue
            if dt_start and dt_end and b_dt:
                if not (dt_start.date() <= b_dt.date() <= dt_end.date()):
                    continue

            b_date_str = b_dt.strftime("%d/%m/%Y") if b_dt else ""
            items_list, tax_slab_map, b_tax, b_cgst, b_sgst, b_gst, b_disc, bill_final_net, b_net_tot = _compute_old_bill_items_and_taxes(
                b, b_no, b_date_str, item_master_map, stock_map, stock_item_fallback, ctx["target_uhid"], ctx["target_ip"]
            )
            if not items_list:
                continue

            seen_bill_nos.add(b_no)
            tax_grand += b_tax
            cgst_grand += b_cgst
            sgst_grand += b_sgst
            net_grand += bill_final_net
            f_items.extend(items_list)

            b_out.append({
                "bill_no": b_no,
                "bill_date": b_date_str,
                "uhid": ctx["target_uhid"] or b.get('uhid', ''),
                "ip_number": ctx["target_ip"] or b_ip,
                "payment_mode": b.get('payment_mode') or "Credit",
                "billing_mode": b.get('billing_mode') or "IP CREDIT",
                "items": items_list,
                "tax_summary": list(tax_slab_map.values()),
                "taxable_amt": b_tax,
                "cgst_amt": b_cgst,
                "sgst_amt": b_sgst,
                "total_gst": b_gst,
                "discount_amount": b_disc,
                "net_amount": bill_final_net,
                "bill_total": b_net_tot,
                "bill_net": bill_final_net,
                "sort_key": b_dt or datetime.min,
            })

        b_out.sort(key=lambda x: (x["sort_key"], x["bill_no"]))
        for bo in b_out:
            bo.pop("sort_key", None)

        return Response({
            "success": True,
            "message": "Success" if b_out else "No record found",
            "report_title": "PATIENT WISE PHARMACY IP BILL DETAILED",
            "patient_info": ctx["patient_info"],
            "bills": b_out,
            "data": f_items,
            "items": f_items,
            "grand_total": round(net_grand, 2),
            "summary": {
                "taxable_amount": round(tax_grand, 2),
                "cgst_amount": round(cgst_grand, 2),
                "sgst_amount": round(sgst_grand, 2),
                "total_gst": round(cgst_grand + sgst_grand, 2),
                "gross_amount": round(net_grand, 2),
                "net_amount": round(net_grand, 2),
            }
        }, status=status.HTTP_200_OK)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"success": False, "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


        return Response({"success": False, "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
# @permission_classes([HasRoleAndDataPermission])
def medicine_abstract_old_api(request):
    """
    Cloned Medicine Abstract Report API backed by hospital_oldpharmacybillingip
    (historical bills from 2026-09-13 to 2026-11-14).
    """
    client, hms_db, global_db = get_db()
    try:
        search_ip = (request.GET.get('ip_number') or request.GET.get('ip_no') or '').strip()
        search_uhid = (request.GET.get('uhid') or '').strip()
        dt_start = parse_date(request.GET.get('from_date') or request.GET.get('start_date'))
        dt_end = parse_date(request.GET.get('to_date') or request.GET.get('end_date'), is_end=True)

        ctx = _resolve_old_patient_context(hms_db, global_db, search_ip, search_uhid)
        if not ctx:
            return Response({
                "success": True,
                "message": "No record found",
                "hospital_name": "SHANMUGA HOSPITAL LIMITED",
                "hospital_address": "51/24, Saradha College Road, Salem - 636007",
                "hospital_phone": "04272706666",
                "report_title": "Medicine Abstract Report",
                "patient_info": None,
                "bills": [],
                "summary": {}
            }, status=status.HTTP_200_OK)

        raw_bills, item_master_map, stock_map, stock_item_fallback = _fetch_old_bills_and_lookups(hms_db, ctx)

        out_bills = []
        seen_bids = set()
        for b in raw_bills:
            b_no = b.get('bill_no')
            if not b_no or b_no in seen_bids:
                continue

            b_dt = _parse_old_bill_dt_ist(b.get('bill_date') or b.get('created_date'))
            b_ip = str(b.get('inpatient_number') or '').strip()
            if ctx["adm_day_start"] and b_dt and b_ip != ctx["target_ip"]:
                if b_dt.date() < ctx["adm_day_start"].date():
                    continue
            if dt_start and dt_end and b_dt:
                if not (dt_start.date() <= b_dt.date() <= dt_end.date()):
                    continue

            b_date_str = b_dt.strftime("%d/%m/%Y") if b_dt else ""
            items_list, _, b_tax, b_cgst, b_sgst, b_gst, b_disc, bill_final_net, _ = _compute_old_bill_items_and_taxes(
                b, b_no, b_date_str, item_master_map, stock_map, stock_item_fallback, ctx["target_uhid"], ctx["target_ip"]
            )
            if not items_list and bill_final_net <= 0:
                continue

            seen_bids.add(b_no)
            out_bills.append({
                "bill_date": b_date_str,
                "bill_number": b_no,
                "uhid": ctx["target_uhid"] or b.get('uhid', ''),
                "ip_number": ctx["target_ip"] or b_ip,
                "credit_status": "IP CREDITS",
                "taxable_amt": b_tax,
                "cgst": b_cgst,
                "sgst": b_sgst,
                "gst": b_gst,
                "discount_amount": b_disc,
                "bill_amount": bill_final_net,
                "net_amount": bill_final_net,
                "sort_key": b_dt or datetime.min,
            })

        out_bills.sort(key=lambda x: (x["sort_key"], x["bill_number"]))
        for idx, ob in enumerate(out_bills, 1):
            ob["sl_no"] = idx
            ob.pop("sort_key", None)

        return Response({
            "success": True,
            "message": "Success" if out_bills else "No record found",
            "hospital_name": "SHANMUGA HOSPITAL LIMITED",
            "hospital_address": "51/24, Saradha College Road, Salem - 636007",
            "hospital_phone": "04272706666",
            "report_title": "Medicine Abstract Report",
            "patient_info": ctx["patient_info"],
            "bills": out_bills,
            "summary": {
                "total_taxable": round(sum(b['taxable_amt'] for b in out_bills), 2),
                "total_cgst": round(sum(b['cgst'] for b in out_bills), 2),
                "total_sgst": round(sum(b['sgst'] for b in out_bills), 2),
                "total_gst": round(sum(b['gst'] for b in out_bills), 2),
                "total_discount": round(sum(b.get('discount_amount', 0) for b in out_bills), 2),
                "total_bill_amount": round(sum(b['bill_amount'] for b in out_bills), 2),
            }
        }, status=status.HTTP_200_OK)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"success": False, "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


        return Response({"success": False, "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# ─────────────────────────────────────────────────────────────────────────────
# 10. INSURANCE DISCHARGE PATIENT BILLS SUMMARY API
# ─────────────────────────────────────────────────────────────────────────────
@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def insurance_discharge_bills_summary_api(request):
    """
    Insurance Discharge Patient Bills Summary (modeled after Master Accounts Discharge Patient Bills Summary)
    with Admission Date, Discharge Date, Company/TPA, Gross Bill, Advance Adjusted, Discharge Refund,
    Cash, Card/Credit, Net Paid, and Payment Mode.
    """
    client, hms_db, global_db = get_db()
    try:
        from_date_str = request.GET.get('from_date') or request.GET.get('start_date')
        to_date_str = request.GET.get('to_date') or request.GET.get('end_date')
        company_filter = (request.GET.get('company_name') or request.GET.get('company') or 'ALL').strip()
        mode_filter = (request.GET.get('payment_mode') or request.GET.get('mode') or 'ALL').strip().lower()

        dt_start = parse_date(from_date_str)
        dt_end = parse_date(to_date_str, is_end=True)

        and_conds = [
            {"is_cancelled": {"$ne": True}},
            {"status": {"$ne": "Cancelled"}},
            {
                "$or": [
                    {"status": {"$ne": "Estimate"}},
                    {"status": "Estimate", "insurance_bill_number": {"$exists": True, "$nin": [None, "", "-", "None", "null", "N", "Y"]}},
                ]
            },
        ]
        if dt_start and dt_end:
            dt_start_utc = dt_start - timedelta(hours=5, minutes=30)
            dt_end_utc = dt_end - timedelta(hours=5, minutes=30)
            and_conds.append({
                "$or": [
                    {"bill_date": {"$gte": dt_start_utc, "$lte": dt_end_utc}},
                    {"created_date": {"$gte": dt_start_utc, "$lte": dt_end_utc}},
                ]
            })

        proj_dbill = {
            "uhid": 1, "ip_number": 1, "ipNumber": 1, "bill_no": 1, "bill_id": 1, "bill_number": 1,
            "old_billno": 1, "bill_date": 1, "created_date": 1, "patient_name": 1, "company_name": 1,
            "insurance_company": 1, "total_amount": 1, "bill_amount": 1, "net_amount": 1,
            "advance_amount": 1, "settled_amount": 1, "paid_by_patient": 1, "refund_amount": 1,
            "discharge_refund": 1, "insurance_bill_number": 1, "sh_bill_no": 1, "sh_bill_number": 1,
            "is_insurance_bill": 1, "customer_type": 1, "payment_method": 1, "payment_mode": 1, "payment_details": 1,
            "admissionDateTime": 1, "admission_date": 1, "dischargeDateTime": 1, "discharge_date": 1,
            "status": 1, "is_cancelled": 1, "is_refund": 1, "is_discharge_refund": 1, "_id": 0
        }
        bills = list(hms_db['hospital_dischargebilling'].find({"$and": and_conds}, proj_dbill).sort([("bill_date", 1), ("created_date", 1), ("_id", 1)]))

        uhids = list({str(b.get('uhid') or '').strip() for b in bills if b.get('uhid')})
        ip_nos = list({str(b.get('ip_number') or b.get('ipNumber') or '').strip() for b in bills if (b.get('ip_number') or b.get('ipNumber'))})

        pat_map = {}
        if uhids:
            for p in hms_db['hospital_patient'].find({"uhid": {"$in": uhids}}, {"uhid": 1, "firstName": 1, "lastName": 1, "company_name": 1, "company_code": 1, "_id": 0}):
                u = str(p.get('uhid') or '').strip()
                if u:
                    pat_map[u] = p

        adm_by_ip, adm_by_uhid = {}, {}
        if ip_nos or uhids:
            adm_q = {"$or": []}
            if ip_nos:
                adm_q["$or"].extend([{"ipNumber": {"$in": ip_nos}}, {"ip_number": {"$in": ip_nos}}])
            if uhids:
                adm_q["$or"].append({"uhid": {"$in": uhids}})
            for a in hms_db['hospital_admission'].find(adm_q, {"ipNumber": 1, "ip_number": 1, "uhid": 1, "insurance_company": 1, "company_name": 1, "company_code": 1, "patientName": 1, "admissionDateTime": 1, "dischargeDateTime": 1, "_id": 0}):
                ipk = str(a.get('ipNumber') or a.get('ip_number') or '').strip()
                uk = str(a.get('uhid') or '').strip()
                if ipk:
                    adm_by_ip[ipk] = a
                if uk and uk not in adm_by_uhid:
                    adm_by_uhid[uk] = a

        claim_by_ip = {}
        if ip_nos:
            for c in hms_db['hospital_insuranceclaim'].find({"is_active": {"$ne": False}, "ip_number": {"$in": ip_nos}}, {"ip_number": 1, "insurance_company": 1, "approved_amount": 1, "_id": 0}).sort([("claim_date", -1)]):
                cip = str(c.get('ip_number') or '').strip()
                if cip and cip not in claim_by_ip:
                    claim_by_ip[cip] = c

        def _valid_str(*vals):
            for v in vals:
                s = str(v or '').strip()
                if s and s.lower() not in ('none', 'null', 'undefined', 'n', 'y', '-', 'general', 'self', 'general ip'):
                    return s
            return ''

        def _fmt_dt(dt_val, fallback=''):
            if isinstance(dt_val, datetime):
                return (dt_val + timedelta(hours=5, minutes=30)).strftime("%d/%m/%Y")
            s = _valid_str(dt_val)
            return s[:10] if s else fallback

        all_rows = []
        companies_set = set()
        for b in bills:
            uhid = str(b.get('uhid') or '').strip()
            ip_no = str(b.get('ip_number') or b.get('ipNumber') or '').strip()
            raw_bill_no = _valid_str(b.get('bill_no'), b.get('bill_number'), b.get('bill_id'), b.get('old_billno'))
            bill_id = _valid_str(b.get('insurance_bill_number'), b.get('sh_bill_number'), b.get('sh_bill_no'), raw_bill_no)
            if not bill_id and str(b.get('status') or '').strip().lower() == 'estimate':
                continue

            pat = pat_map.get(uhid, {})
            adm = (adm_by_ip.get(ip_no) if ip_no else adm_by_uhid.get(uhid)) or {}
            ins_claim = claim_by_ip.get(ip_no) or {}

            is_explicit_cash = (
                b.get('is_insurance_bill') is False
                and not _valid_str(b.get('insurance_bill_number'), b.get('sh_bill_number'), b.get('sh_bill_no'), b.get('company_name'), b.get('insurance_company'))
                and str(b.get('customer_type') or '').strip().upper() in ('GENERAL', 'GENERAL IP', 'CASH', 'SELF', 'PRIVATE', '')
                and str(b.get('payment_method') or '').strip().lower() not in ('credit', 'insurance')
                and not ins_claim
                and not _valid_str(adm.get('insurance_company'), adm.get('company_name'), adm.get('company_code'))
            )
            if is_explicit_cash:
                continue

            raw_comp = _valid_str(
                b.get('company_name'),
                b.get('insurance_company'),
                ins_claim.get('insurance_company'),
                adm.get('insurance_company'),
                adm.get('company_name'),
                adm.get('company_code'),
            )
            if not raw_comp and b.get('is_insurance_bill') is not False:
                raw_comp = _valid_str(pat.get('company_name'), pat.get('company_code'))
            if bill_id and '-' in str(bill_id):
                bpfx = str(bill_id).split('-', 1)[0].strip().upper()
                if bpfx == 'RAILWAYCTSE' and (not raw_comp or raw_comp.strip().upper() == 'RAILWAY'):
                    raw_comp = 'RAILWAY CTSE'

            comp = resolve_insurance_company_name(hms_db, raw_comp) if raw_comp else ''
            if not comp or comp.lower() in ('none', 'null', 'n', 'y', '-'):
                comp = raw_comp if (raw_comp and raw_comp.lower() not in ('y', 'n')) else ''

            is_ins = bool(
                b.get('is_insurance_bill')
                or str(b.get('customer_type') or '').upper() == 'INSURANCE'
                or str(b.get('payment_method') or '').strip().lower() == 'credit'
                or ins_claim
                or comp
            )
            if not is_ins:
                continue

            comp = (comp or 'INSURANCE / CREDIT').strip().upper()
            companies_set.add(comp)

            if company_filter and company_filter.upper() != 'ALL':
                cf_up = company_filter.strip().upper()
                resolved_cf = (resolve_insurance_company_name(hms_db, company_filter) or '').strip().upper()
                if comp != cf_up and (not resolved_cf or comp != resolved_cf):
                    continue

            b_date = b.get('bill_date') or b.get('created_date')
            b_date_str = _fmt_dt(b_date)
            adm_date_str = _fmt_dt(b.get('admissionDateTime') or b.get('admission_date') or adm.get('admissionDateTime') or adm.get('admission_date'), '-')
            dis_date_str = _fmt_dt(b.get('dischargeDateTime') or b.get('discharge_date') or adm.get('dischargeDateTime') or adm.get('discharge_date'), b_date_str or '-')

            pname = (
                f"{pat.get('firstName', '')} {pat.get('lastName', '')}".strip()
                or str(b.get('patient_name') or '').strip()
                or str(adm.get('patientName') or '').strip()
                or 'GENERAL PATIENT'
            ).upper()

            pm_raw = str(b.get('payment_mode') or b.get('payment_method') or 'Credit').strip()
            pm_low = pm_raw.lower()

            gross_amt = clean_num(b.get('total_amount') or b.get('bill_amount') or b.get('net_amount'))
            adv_adj = clean_num(b.get('advance_amount') or 0.0)
            ref_amt = abs(clean_num(b.get('discharge_refund') or b.get('refund_amount') or 0.0))
            is_ref = bool(b.get('is_refund') or b.get('is_discharge_refund') or ref_amt > 0 or 'refund' in pm_low)
            net_payable = clean_num(b.get('net_amount') if b.get('net_amount') is not None else max(0.0, gross_amt - adv_adj))

            if is_ref:
                if ref_amt == 0.0:
                    ref_amt = abs(net_payable or gross_amt)
                gross_amt = 0.0
                adv_adj = 0.0
                cash_amt = -ref_amt
                card_amt = 0.0
                credit_amt = 0.0
                net_paid = -ref_amt
            else:
                p_det = b.get('payment_details') if isinstance(b.get('payment_details'), dict) else {}
                breakdown = p_det.get('breakdown') if isinstance(p_det.get('breakdown'), list) else None
                if breakdown:
                    cash_amt = 0.0
                    card_amt = 0.0
                    credit_amt = 0.0
                    for bd in breakdown:
                        if not isinstance(bd, dict):
                            continue
                        bm_m = str(bd.get('method') or '').strip().lower()
                        bm_a = clean_num(bd.get('Paid_amount') or bd.get('paid_amount') or bd.get('amount') or 0.0)
                        if 'cash' in bm_m:
                            cash_amt += bm_a
                        elif any(k in bm_m for k in ('card', 'upi', 'pos', 'bank', 'online', 'cheque')):
                            card_amt += bm_a
                        else:
                            credit_amt += bm_a
                    net_paid = cash_amt + card_amt + credit_amt
                elif any(k in pm_low for k in ('card', 'upi', 'pos', 'bank', 'online', 'cheque')) and 'credit' not in pm_low:
                    cash_amt = 0.0
                    card_amt = net_payable if str(b.get('status') or '').strip().lower() == 'paid' else clean_num(p_det.get('Paid_amount') or net_payable)
                    credit_amt = 0.0
                    net_paid = card_amt
                elif 'cash' in pm_low and 'multi' not in pm_low:
                    cash_amt = net_payable if str(b.get('status') or '').strip().lower() == 'paid' else clean_num(b.get('paid_by_patient') or 0.0)
                    card_amt = 0.0
                    credit_amt = max(0.0, net_payable - cash_amt)
                    net_paid = cash_amt + credit_amt
                else:
                    cash_amt = clean_num(b.get('paid_by_patient') or 0.0)
                    card_amt = 0.0
                    credit_amt = clean_num(b.get('settled_amount') or ins_claim.get('approved_amount') or max(0.0, net_payable - cash_amt))
                    net_paid = cash_amt + credit_amt

            if mode_filter and mode_filter not in ('all', 'all payment modes'):
                if mode_filter in ('refund', 'discharge refund') and not is_ref:
                    continue
                elif mode_filter == 'cash' and pm_low != 'cash':
                    continue
                elif mode_filter in ('card', 'credit card') and not any(k in pm_low for k in ('card', 'bank', 'pos', 'upi')):
                    continue
                elif mode_filter == 'credit' and 'credit' not in pm_low:
                    continue
                elif 'multi' in mode_filter and 'multi' not in pm_low:
                    continue
                elif mode_filter == 'cheque' and 'cheque' not in pm_low:
                    continue
                elif mode_filter not in ('refund', 'discharge refund', 'cash', 'card', 'credit card', 'credit', 'cheque') and 'multi' not in mode_filter and mode_filter not in pm_low:
                    continue

            all_rows.append({
                "bill_no": bill_id,
                "bill_id": bill_id,
                "date": b_date_str,
                "bill_date": b_date_str,
                "admission_date": adm_date_str,
                "discharge_date": dis_date_str,
                "ip_number": ip_no,
                "mr_no": uhid,
                "uhid": uhid,
                "patient_name": pname,
                "company_name": comp,
                "bill_amount": round(gross_amt, 2),
                "gross_amount": round(gross_amt, 2),
                "advance_adjusted": round(adv_adj, 2),
                "discharge_refund": round(ref_amt, 2),
                "cash": round(cash_amt, 2),
                "card": round(card_amt, 2),
                "credit": round(credit_amt, 2),
                "net_settlement": round(net_paid, 2),
                "payment_mode": pm_raw,
                "status": str(b.get('status') or 'Billed').upper(),
                "is_refund": is_ref,
            })

        tot_gross = round(sum(r['bill_amount'] for r in all_rows), 2)
        tot_adv = round(sum(r['advance_adjusted'] for r in all_rows), 2)
        tot_ref = round(sum(r['discharge_refund'] for r in all_rows), 2)
        tot_cash = round(sum(r['cash'] for r in all_rows), 2)
        tot_card = round(sum(r['card'] for r in all_rows), 2)
        tot_credit = round(sum(r['credit'] for r in all_rows), 2)
        tot_net = round(sum(r['net_settlement'] for r in all_rows), 2)

        return Response({
            "success": True,
            "report_title": "Insurance Discharge Patient Bills Summary",
            "count": len(all_rows),
            "companies": sorted(list(companies_set)),
            "summary": {
                "total_gross_bill": tot_gross,
                "total_advance_adjusted": tot_adv,
                "total_discharge_refund": tot_ref,
                "total_cash": tot_cash,
                "total_card": tot_card,
                "total_credit": tot_credit,
                "total_net_settlement": tot_net,
            },
            "data": all_rows,
        }, status=status.HTTP_200_OK)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"success": False, "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)






