import os
import json
import datetime
import time
import re
import traceback
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from django.utils import timezone
from django.core.mail import EmailMultiAlternatives
from django.conf import settings
from pyauth.auth import HasRoleAndDataPermission
from pymongo import MongoClient
from ..models import Patient, InsuranceProvider, DoctorFeeCuts, CommunicationLog
from ..serializers import DoctorFeeCutsSerializer

def to_float(val):
    if val is None:
        return 0.0
    if isinstance(val, dict):
        if '$numberDecimal' in val:
            val = val['$numberDecimal']
        elif 'amount' in val:
            val = val['amount']
    try:
        return float(str(val))
    except (ValueError, TypeError):
        return 0.0

def normalize_datetime(raw_val):
    """
    Safely converts any datetime, date, Mongo dict, or ISO string to a naive datetime.datetime.
    Prevents TypeError with date.replace(tzinfo=None) or date vs datetime comparisons.
    """
    if raw_val is None:
        return None
    dt = None
    if isinstance(raw_val, datetime.datetime):
        dt = raw_val
    elif isinstance(raw_val, datetime.date):
        dt = datetime.datetime.combine(raw_val, datetime.time.min)
    elif isinstance(raw_val, dict) and '$date' in raw_val:
        try:
            dt = datetime.datetime.fromisoformat(str(raw_val['$date']).replace("Z", "+00:00"))
        except Exception:
            pass
    elif isinstance(raw_val, str) and raw_val.strip():
        s = raw_val.strip()
        try:
            dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:
            for fmt in ("%Y-%m-%d", "%d-%m-%Y %I:%M %p", "%d-%m-%Y"):
                try:
                    dt = datetime.datetime.strptime(s[:20] if fmt == "%d-%m-%Y %I:%M %p" else s[:10], fmt)
                    break
                except Exception:
                    pass

    if dt is not None and timezone.is_aware(dt):
        dt = timezone.make_naive(dt)
    return dt

_mongo_client = None

def get_mongo_client():
    global _mongo_client
    if _mongo_client is None:
        mongo_host = os.getenv('GLOBAL_DB_HOST') or 'mongodb://localhost:27017/'
        _mongo_client = MongoClient(mongo_host, maxPoolSize=50, connect=True)
    return _mongo_client

def get_db():
    return get_mongo_client()['HMS']

_providers_cache = None
_providers_cache_time = 0

def _get_providers_map(db):
    global _providers_cache, _providers_cache_time
    now = time.time()
    if _providers_cache is not None and (now - _providers_cache_time < 300):
        return _providers_cache
    providers = {}
    try:
        for p in db['hospital_insuranceprovider'].find({}, {"_id": 0, "company_code": 1, "company_name": 1}):
            if p.get('company_code'):
                providers[p['company_code']] = p.get('company_name', '')
    except Exception:
        pass
    if not providers:
        try:
            providers = {p.company_code: p.company_name for p in InsuranceProvider.objects.all() if p.company_code}
        except Exception:
            pass
    _providers_cache = providers
    _providers_cache_time = now
    return providers

def _get_global_db_names() -> list:
    env_name = (os.getenv('GLOBAL_DB_NAME') or '').strip()
    names = []
    if env_name:
        names.append(env_name)
    if 'Global' not in names:
        names.append('Global')
    return names


def _bulk_get_employee_names(emp_ids: set) -> dict:
    """
    Single pymongo query to global DB to fetch employee names by employeeId.
    """
    if not emp_ids:
        return {}
    clean_ids = [str(e).strip() for e in emp_ids if e and str(e).strip()]
    if not clean_ids:
        return {}
    res = {}
    try:
        client = get_mongo_client()
        for db_name in _get_global_db_names():
            cursor = client[db_name]['backend_diagnostics_profile'].find(
                {"employeeId": {"$in": clean_ids}},
                {"employeeId": 1, "employeeName": 1, "_id": 0}
            )
            for doc in cursor:
                eid = str(doc.get("employeeId") or "").strip()
                if eid and eid not in res:
                    res[eid] = doc.get("employeeName", "")
            if len(res) >= len(clean_ids):
                break
        return res
    except Exception as e:
        print(f"[ERROR] _bulk_get_employee_names failed: {e}")
        return res


def _bulk_get_employee_profiles(emp_ids: set) -> dict:
    """
    Fetch employee names and email addresses from global DB by employeeId.
    Returns dict: { employeeId: { "name": employeeName, "email": email } }
    """
    if not emp_ids:
        return {}
    clean_ids = [str(e).strip() for e in emp_ids if e and str(e).strip()]
    if not clean_ids:
        return {}
    res = {}
    try:
        client = get_mongo_client()
        for db_name in _get_global_db_names():
            cursor = client[db_name]['backend_diagnostics_profile'].find(
                {"employeeId": {"$in": clean_ids}},
                {"employeeId": 1, "employeeName": 1, "email": 1, "officialEmail": 1, "personalEmail": 1, "_id": 0}
            )
            for doc in cursor:
                e_id = str(doc.get("employeeId") or "").strip()
                if e_id and e_id not in res:
                    name = doc.get("employeeName", "")
                    email = doc.get("email") or doc.get("officialEmail") or doc.get("personalEmail") or ""
                    res[e_id] = {"name": name, "email": email}
            if len(res) >= len(clean_ids):
                break
        return res
    except Exception as e:
        print(f"[ERROR] _bulk_get_employee_profiles failed: {e}")
        return res


def _parse_schedule_doctor_ids(raw_val) -> list:
    """
    Parse doctor IDs from surgery schedule fields such as additional_doctors
    or additional_anaesthetists (JSON string, dict, list, or plain string ID).
    """
    if not raw_val:
        return []
    parsed = raw_val
    if isinstance(raw_val, str):
        s = raw_val.strip()
        if not s or s in ("{}", "[]", "null", "None"):
            return []
        try:
            parsed = json.loads(s)
        except Exception:
            return [s]

    ids = []
    if isinstance(parsed, dict):
        for v in parsed.values():
            if isinstance(v, dict):
                vid = str(v.get("employee_id") or v.get("doctor_id") or v.get("id") or "").strip()
            else:
                vid = str(v or "").strip()
            if vid:
                ids.append(vid)
    elif isinstance(parsed, list):
        for v in parsed:
            if isinstance(v, dict):
                vid = str(v.get("employee_id") or v.get("doctor_id") or v.get("id") or "").strip()
            else:
                vid = str(v or "").strip()
            if vid:
                ids.append(vid)
    elif parsed:
        vid = str(parsed).strip()
        if vid and vid not in ("{}", "[]", "null", "None"):
            ids.append(vid)
    return ids


def _extract_doctors_from_surgery_schedules(schedules: list) -> list:
    """
    Extract unique (doctor_id, role) entries from surgery schedule docs.
    Includes surgeon_id, additional_doctors, anaesthetist_id, and additional_anaesthetists.
    """
    doctors = []
    seen = set()

    def _add(doc_id, role):
        cid = str(doc_id or "").strip()
        if not cid or cid in ("{}", "[]", "null", "None"):
            return
        key = (cid, role)
        if key not in seen:
            seen.add(key)
            doctors.append({"id": cid, "role": role, "fee": 0.0})

    for s in (schedules or []):
        if not isinstance(s, dict):
            continue
        _add(s.get("surgeon_id"), "Surgeon")
        for doc_id in _parse_schedule_doctor_ids(s.get("additional_doctors")):
            _add(doc_id, "Additional Doctor")
        _add(s.get("anaesthetist_id"), "Anaesthetist")
        for anes_id in _parse_schedule_doctor_ids(s.get("additional_anaesthetists")):
            _add(anes_id, "Additional Anaesthetist")

    return doctors


_emp_lookup_cache = None
_emp_lookup_cache_time = 0


_DEGREE_TOKENS = {
    'MS', 'MD', 'MBBS', 'DNB', 'MCH', 'DM', 'FAIGES', 'FIAGES', 'FRCS', 'MRCS',
    'FACS', 'FMAS', 'DGO', 'DLO', 'DO', 'DA', 'DDVL', 'DCH', 'DMRD', 'MDS', 'BDS',
    'BHMS', 'BAMS', 'PHD', 'FICS', 'MNAMS', 'FCPS', 'MCPS', 'PGD', 'MHA', 'MRCPS',
    'DPM', 'DTCD', 'DVD', 'MRCP', 'FRCP', 'DORTHO', 'ORTHO', 'FICO', 'FVRS', 'DMRE',
    'DR', 'PROF', 'CONSULTANT'
}


def _normalize_doc_name_variants(name: str) -> tuple:
    upper = str(name or "").strip().upper()
    stripped = re.sub(r'^(dr[.\s]*)+', '', upper, flags=re.IGNORECASE).strip()
    compact = re.sub(r'[^A-Z0-9]+', '', stripped)
    base_part = stripped.split(',')[0].strip()
    base_compact = re.sub(r'[^A-Z0-9]+', '', base_part)

    # Remove dots/commas so M.S / M.D become MS / MD, then strip medical degree tokens
    no_punct = re.sub(r'[.,]+', ' ', stripped)
    no_punct = re.sub(r'\bM\s+S\b', 'MS', no_punct)
    no_punct = re.sub(r'\bM\s+D\b', 'MD', no_punct)
    no_punct = re.sub(r'\bM\s+CH\b', 'MCH', no_punct)
    no_punct = re.sub(r'\bD\s+M\b', 'DM', no_punct)
    raw_words = re.findall(r'[A-Z0-9]+', no_punct)
    name_words = [w for w in raw_words if w not in _DEGREE_TOKENS]
    if not name_words:
        name_words = raw_words

    tokens_key = "".join(sorted(name_words))
    # Core words (>1 char) to match even if an initial is omitted or added, only if unambiguous
    long_words = [w for w in name_words if len(w) > 1]
    core_key = "".join(sorted(long_words)) if long_words else ""
    return upper, stripped, compact, base_compact, tokens_key, core_key


def _get_employee_name_to_id_map() -> dict:
    """
    Build normalized employeeName -> employeeId lookup (cached 5 min) so any doctor
    name (with or without Dr., punctuation, spacing, or degree suffix) resolves to employeeId.
    """
    global _emp_lookup_cache, _emp_lookup_cache_time
    now = time.time()
    if _emp_lookup_cache is not None and (now - _emp_lookup_cache_time < 300):
        return _emp_lookup_cache

    known_ids = set()
    exact_map = {}
    compact_map = {}
    base_map = {}
    tokens_map = {}
    core_map = {}

    def _set_unambiguous(target_map, key, eid):
        if not key:
            return
        if key not in target_map:
            target_map[key] = eid
        elif target_map[key] != eid:
            target_map[key] = None

    try:
        client = get_mongo_client()
        for db_name in _get_global_db_names():
            cursor = client[db_name]['backend_diagnostics_profile'].find(
                {},
                {"employeeId": 1, "employeeName": 1, "_id": 0}
            )
            for doc in cursor:
                eid = str(doc.get("employeeId") or "").strip()
                ename = str(doc.get("employeeName") or "").strip()
                if not eid:
                    continue
                known_ids.add(eid)
                if not ename:
                    continue
                upper, stripped, compact, base_compact, tokens_key, core_key = _normalize_doc_name_variants(ename)
                exact_map.setdefault(upper, eid)
                if stripped:
                    exact_map.setdefault(stripped, eid)
                _set_unambiguous(compact_map, compact, eid)
                _set_unambiguous(base_map, base_compact, eid)
                _set_unambiguous(tokens_map, tokens_key, eid)
                _set_unambiguous(core_map, core_key, eid)
    except Exception as e:
        print(f"[ERROR] _get_employee_name_to_id_map failed: {e}")

    lookup = {
        "__structured__": True,
        "known_ids": known_ids,
        "exact": exact_map,
        "compact": compact_map,
        "base": base_map,
        "tokens": tokens_map,
        "core": core_map,
    }
    if known_ids:
        _emp_lookup_cache = lookup
        _emp_lookup_cache_time = now
    return lookup


def _resolve_doctor_id(raw_val, name_to_id_map=None) -> str:
    """
    Resolve a doctor identifier (employeeId or name string) to its canonical employeeId.
    """
    val = str(raw_val or "").strip()
    if not val or not name_to_id_map:
        return val

    if isinstance(name_to_id_map, dict) and name_to_id_map.get("__structured__"):
        if val in name_to_id_map["known_ids"]:
            return val
        upper, stripped, compact, base_compact, tokens_key, core_key = _normalize_doc_name_variants(val)
        resolved = (
            name_to_id_map["exact"].get(upper)
            or name_to_id_map["exact"].get(stripped)
            or name_to_id_map["compact"].get(compact)
            or name_to_id_map["base"].get(base_compact)
            or name_to_id_map["tokens"].get(tokens_key)
            or name_to_id_map["core"].get(core_key)
        )
        return resolved or val

    # Plain dict fallback (e.g. direct test dicts)
    upper, stripped, compact, base_compact, tokens_key, _ = _normalize_doc_name_variants(val)
    return (
        name_to_id_map.get(val)
        or name_to_id_map.get(upper)
        or name_to_id_map.get(stripped)
        or name_to_id_map.get(compact)
        or name_to_id_map.get(base_compact)
        or name_to_id_map.get(tokens_key)
        or val
    )


_SUR01_BILL_QUERY_OR = [
    {"billTypeNo": {"$regex": r"^SUR01$", "$options": "i"}},
    {"BillTypeNo": {"$regex": r"^SUR01$", "$options": "i"}},
    {"bill_type_no": {"$regex": r"^SUR01$", "$options": "i"}},
    {"items.billTypeNo": {"$regex": r"^SUR01$", "$options": "i"}},
    {"items.BillTypeNo": {"$regex": r"^SUR01$", "$options": "i"}},
    {"items.bill_type_no": {"$regex": r"^SUR01$", "$options": "i"}},
    {"items.bill_type": {"$in": [57, "57"]}},
]


def _is_sur01_item(item, bill=None):
    """Return True if a billing item (or its parent bill when item lacks billTypeNo) is SUR01."""
    if isinstance(item, dict):
        for key in ('billTypeNo', 'BillTypeNo', 'bill_type_no'):
            val = item.get(key)
            if val is not None and str(val).strip():
                return str(val).strip().upper() == 'SUR01'
        bt = item.get('bill_type')
        if bt is not None and str(bt).strip() in ('57', 'SUR01', 'sur01'):
            return True
    if isinstance(bill, dict):
        for key in ('billTypeNo', 'BillTypeNo', 'bill_type_no'):
            val = bill.get(key)
            if val is not None and str(val).strip():
                return str(val).strip().upper() == 'SUR01'
    return False


def _extract_sur01_surgery_names(bill):
    """Collect deduplicated item/surgery names for SUR01 billing items."""
    names = []
    if not bill or not isinstance(bill.get('items'), list):
        return names
    for item in bill['items']:
        if not isinstance(item, dict) or not _is_sur01_item(item, bill):
            continue
        iname = (
            item.get('surgery_name')
            or item.get('itemName')
            or item.get('item_name')
            or item.get('name')
            or ""
        )
        iname = str(iname).strip()
        if iname and iname not in names:
            names.append(iname)
    return names


def _extract_raw_doctors_from_billing(bill, name_to_id_map=None, only_sur01=False):
    """
    Extract raw doctors list from billing document items.
    Handles nested item['doctors'] entries as well as item-level doctor_id/doctor + doctor_fee.
    """
    raw_doctors = []
    if not bill or not isinstance(bill.get('items'), list):
        return raw_doctors

    for item in bill['items']:
        if not isinstance(item, dict):
            continue
        if only_sur01 and not _is_sur01_item(item, bill):
            continue
        item_has_nested_fee = False
        item_role_by_id = {}

        docs_list = item.get('doctors', [])
        if isinstance(docs_list, list):
            for doc in docs_list:
                if not isinstance(doc, dict):
                    continue
                fee = to_float(doc.get('doctor_fee') or doc.get('fee') or doc.get('amount') or 0.0)
                if fee > 0:
                    item_has_nested_fee = True
                if doc.get('surgeon_id'):
                    did = _resolve_doctor_id(doc['surgeon_id'], name_to_id_map)
                    item_role_by_id[did] = "Surgeon"
                    raw_doctors.append({"id": did, "role": "Surgeon", "fee": fee})
                if doc.get('anaesthetist_id'):
                    did = _resolve_doctor_id(doc['anaesthetist_id'], name_to_id_map)
                    item_role_by_id[did] = "Anaesthetist"
                    raw_doctors.append({"id": did, "role": "Anaesthetist", "fee": fee})
                if doc.get('additional_anaesthetists'):
                    for raw_did in _parse_schedule_doctor_ids(doc.get('additional_anaesthetists')):
                        did = _resolve_doctor_id(raw_did, name_to_id_map)
                        item_role_by_id[did] = "Additional Anaesthetist"
                        raw_doctors.append({"id": did, "role": "Additional Anaesthetist", "fee": fee})
                if doc.get('additional_doctors'):
                    for raw_did in _parse_schedule_doctor_ids(doc.get('additional_doctors')):
                        did = _resolve_doctor_id(raw_did, name_to_id_map)
                        item_role_by_id[did] = "Additional Doctor"
                        raw_doctors.append({"id": did, "role": "Additional Doctor", "fee": fee})
                if doc.get('doctor_id'):
                    did = _resolve_doctor_id(doc['doctor_id'], name_to_id_map)
                    item_role_by_id[did] = "Doctor"
                    raw_doctors.append({"id": did, "role": "Doctor", "fee": fee})
                elif doc.get('doctor'):
                    did = _resolve_doctor_id(doc['doctor'], name_to_id_map)
                    item_role_by_id[did] = "Doctor"
                    raw_doctors.append({"id": did, "role": "Doctor", "fee": fee})
                if doc.get('employee_id'):
                    did = _resolve_doctor_id(doc['employee_id'], name_to_id_map)
                    item_role_by_id[did] = "Doctor"
                    raw_doctors.append({"id": did, "role": "Doctor", "fee": fee})

        # Fallback: item-level doctor_id / doctor + doctor_fee (entered directly on DischargeBilling row)
        item_fee = to_float(item.get('doctor_fee') or 0.0)
        item_doc_raw = str(item.get('doctor_id') or item.get('doctor') or item.get('employee_id') or "").strip()
        if not item_has_nested_fee and item_fee > 0 and item_doc_raw:
            resolved_id = _resolve_doctor_id(item_doc_raw, name_to_id_map)
            role = item_role_by_id.get(resolved_id)
            if not role:
                surg_id = _resolve_doctor_id(item.get('surgeon_id'), name_to_id_map) if item.get('surgeon_id') else ""
                role = "Surgeon" if (surg_id and resolved_id == surg_id) else "Doctor"
            raw_doctors.append({
                "id": resolved_id,
                "name": item_doc_raw,
                "role": role,
                "fee": item_fee
            })

    return raw_doctors


def _extract_sur01_doctors_from_billing(bill, name_to_id_map=None):
    """Extract deduplicated SUR01 doctors with positive doctor_fee from a discharge bill."""
    raw = _extract_raw_doctors_from_billing(bill, name_to_id_map=name_to_id_map, only_sur01=True)
    agg = {}
    for d in raw:
        did = (d.get('id') or '').strip()
        fee = to_float(d.get('fee') or 0.0)
        if not did or fee <= 0:
            continue
        if did not in agg:
            agg[did] = {"id": did, "role": d.get('role') or "Doctor", "fee": fee, "name": d.get('name') or ""}
        else:
            agg[did]["fee"] += fee
            if not agg[did]["name"] and d.get("name"):
                agg[did]["name"] = d["name"]
    return list(agg.values())


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def get_patient_admission_details(request):
    """
    Fetch patient and admission details by UHID or IP Number.
    """
    uhid = request.GET.get('uhid')
    ip_number = request.GET.get('ip_number')
    
    try:
        db = get_db()
        admission = None
        if uhid:
            admission = db['hospital_admission'].find_one({"uhid": uhid})
        elif ip_number:
            admission = db['hospital_admission'].find_one({"ipNumber": ip_number})

        if not admission:
            return Response({"success": False, "error": f"Admission not found for {uhid or ip_number}"}, status=404)

        if '_id' in admission:
            admission['_id'] = str(admission['_id'])

        return Response({"success": True, "data": admission})

    except Exception as e:
        traceback.print_exc()
        return Response({"success": False, "error": str(e)}, status=500)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def get_admitted_doctor_fee_patients(request):
    """
    Fetch surgery schedule patients (across all billTypeNo values) with discharge billing
    (if doctor fee is applied) or surgery schedule doctors (otherwise).
    High-performance indexed lookup with batch queries and zero N+1 roundtrips.
    """
    hospital_code = request.headers.get("auth-hospital-code") or "system"
    company_filter = request.GET.get('company')
    customer_type_filter = (request.GET.get('customer_type') or request.GET.get('customerType') or 'ALL').strip()
    status_filter = (request.GET.get('status') or 'ALL').strip()
    search_query = (request.GET.get('search') or '').strip().lower()
    from_date_str = request.GET.get('from_date') or request.GET.get('fromDate')
    to_date_str = request.GET.get('to_date') or request.GET.get('toDate')

    from_dt = None
    to_dt = None
    if from_date_str:
        try:
            from_dt = datetime.datetime.strptime(from_date_str[:10], "%Y-%m-%d")
        except Exception:
            pass
    if to_date_str:
        try:
            to_dt = datetime.datetime.strptime(to_date_str[:10], "%Y-%m-%d").replace(hour=23, minute=59, second=59)
        except Exception:
            pass

    def _in_date_range(dt):
        if dt is None:
            return False
        if from_dt and dt < from_dt:
            return False
        if to_dt and dt > to_dt:
            return False
        return True

    try:
        db = get_db()
        providers = _get_providers_map(db)

        # 1. Date condition
        date_cond = {}
        if from_dt:
            date_cond["$gte"] = from_dt
        if to_dt:
            date_cond["$lte"] = to_dt

        str_date_cond = {}
        if from_date_str:
            str_date_cond["$gte"] = from_date_str[:10]
        if to_date_str:
            str_date_cond["$lte"] = to_date_str[:10]

        surg_base_filter = {
            "is_active": {"$ne": False},
            "status": "Confirmed",
        }
        surg_fields = {
            "ip_number": 1, "surgery_name": 1, "diagnosis": 1,
            "surgeon_id": 1, "anaesthetist_id": 1,
            "additional_anaesthetists": 1, "additional_doctors": 1,
            "scheduled_date": 1, "rescheduled_date": 1, "postponed_date": 1,
            "created_date": 1, "billTypeNo": 1, "status": 1, "reference_no": 1,
        }

        bill_fields = {
            "ip_number": 1, "ipNumber": 1, "uhid": 1, "patient_name": 1, "customer_type": 1,
            "company_code": 1, "insurance_company": 1, "total_amount": 1, "package_amount": 1,
            "discount_amount": 1, "total_disc": 1, "sales_return": 1, "net_amount": 1,
            "medicines_amount": 1, "implant_amount": 1, "bill_date": 1, "created_date": 1,
            "discharge_date": 1, "dischargeDateTime": 1, "admissionDateTime": 1, "admission_date": 1,
            "items": 1, "discharge_id": 1, "status": 1, "is_discharged": 1,
            "billTypeNo": 1, "BillTypeNo": 1, "bill_type_no": 1
        }

        candidate_ips = set()
        bills_by_ip = {}
        pre_claim_by_ip = {}

        # 2. Initially gather surgery schedule IPs based on Date of Discharge (DOD) when date range given
        if date_cond:
            dod_bill_or = [
                {"discharge_date": date_cond},
                {"dischargeDateTime": date_cond},
                {
                    "discharge_date": {"$in": [None, ""]},
                    "dischargeDateTime": {"$in": [None, ""]},
                    "bill_date": date_cond,
                },
                {
                    "discharge_date": {"$exists": False},
                    "dischargeDateTime": {"$exists": False},
                    "bill_date": date_cond,
                },
                {
                    "discharge_date": None,
                    "dischargeDateTime": None,
                    "bill_date": None,
                    "created_date": date_cond,
                },
                {
                    "discharge_date": {"$exists": False},
                    "dischargeDateTime": {"$exists": False},
                    "bill_date": {"$exists": False},
                    "created_date": date_cond,
                },
            ]
            if str_date_cond:
                dod_bill_or.append({"discharge_date": str_date_cond})
                dod_bill_or.append({"dischargeDateTime": str_date_cond})
                dod_bill_or.append({
                    "discharge_date": {"$exists": False},
                    "dischargeDateTime": {"$exists": False},
                    "bill_date": str_date_cond,
                })

            bill_date_ips = set()
            for b in db['hospital_dischargebilling'].find(
                {
                    "is_active": {"$ne": False},
                    "is_cancelled": {"$ne": True},
                    "status": {"$ne": "Estimate"},
                    "$or": dod_bill_or,
                },
                bill_fields
            ).sort([("discharge_id", -1), ("_id", -1)]).limit(1500):
                ip = (b.get('ip_number') or b.get('ipNumber') or '').strip()
                if ip:
                    bill_date_ips.add(ip)
                    if ip not in bills_by_ip:
                        bills_by_ip[ip] = b

            adm_dod_or = [
                {"dischargeDateTime": date_cond},
                {"discharge_date": date_cond},
            ]
            if str_date_cond:
                adm_dod_or.append({"discharge_date": str_date_cond})
                adm_dod_or.append({"dischargeDateTime": str_date_cond})
            adm_dod_only_ips = set()
            for a in db['hospital_admission'].find(
                {"is_cancelled": {"$ne": True}, "is_discharged": True, "$or": adm_dod_or},
                {"ipNumber": 1}
            ).limit(1500):
                ip = (a.get('ipNumber') or '').strip()
                if ip:
                    bill_date_ips.add(ip)
                    if ip not in bills_by_ip:
                        adm_dod_only_ips.add(ip)

            if adm_dod_only_ips:
                for b in db['hospital_dischargebilling'].find(
                    {
                        "is_active": {"$ne": False},
                        "is_cancelled": {"$ne": True},
                        "status": {"$ne": "Estimate"},
                        "$and": [
                            {"$or": [{"ip_number": {"$in": list(adm_dod_only_ips)}}, {"ipNumber": {"$in": list(adm_dod_only_ips)}}]},
                            {"$or": _SUR01_BILL_QUERY_OR},
                        ],
                    },
                    bill_fields
                ).sort([("discharge_id", -1), ("_id", -1)]):
                    ip = (b.get('ip_number') or b.get('ipNumber') or '').strip()
                    if ip and ip not in bills_by_ip:
                        bills_by_ip[ip] = b

            if bill_date_ips:
                for s in db['hospital_surgeryschedule'].find(
                    {**surg_base_filter, "ip_number": {"$in": list(bill_date_ips)}},
                    {"ip_number": 1}
                ):
                    ip = (s.get('ip_number') or '').strip()
                    if ip:
                        candidate_ips.add(ip)

                for c in db['hospital_doctorfeecuts'].find(
                    {"is_active": {"$ne": False}, "ip_number": {"$in": list(bill_date_ips)}}
                ).sort("_id", -1):
                    ip = (c.get('ip_number') or '').strip()
                    if ip:
                        candidate_ips.add(ip)
                        if ip not in pre_claim_by_ip:
                            pre_claim_by_ip[ip] = c

            # Also include unscheduled discharged bills that contain SUR01 items with doctor + doctor_fee
            for ip, b in bills_by_ip.items():
                if ip not in candidate_ips and _extract_sur01_doctors_from_billing(b):
                    candidate_ips.add(ip)
        elif search_query:
            regex_pat = re.escape(search_query)
            search_ips = set()

            for s in db['hospital_surgeryschedule'].find(
                {
                    **surg_base_filter,
                    "$or": [
                        {"ip_number": {"$regex": regex_pat, "$options": "i"}},
                        {"surgery_name": {"$regex": regex_pat, "$options": "i"}},
                        {"reference_no": {"$regex": regex_pat, "$options": "i"}},
                    ]
                },
                {"ip_number": 1}
            ).limit(500):
                ip = (s.get('ip_number') or '').strip()
                if ip:
                    search_ips.add(ip)

            matched_uhids = set()
            for p in db['hospital_patient'].find(
                {
                    "$or": [
                        {"firstName": {"$regex": regex_pat, "$options": "i"}},
                        {"lastName": {"$regex": regex_pat, "$options": "i"}},
                        {"uhid": {"$regex": regex_pat, "$options": "i"}},
                    ]
                },
                {"uhid": 1}
            ).limit(500):
                u = (p.get('uhid') or '').strip()
                if u:
                    matched_uhids.add(u)

            adm_or = [
                {"ipNumber": {"$regex": regex_pat, "$options": "i"}},
                {"uhid": {"$regex": regex_pat, "$options": "i"}},
                {"patient_name": {"$regex": regex_pat, "$options": "i"}},
                {"patientName": {"$regex": regex_pat, "$options": "i"}},
            ]
            if matched_uhids:
                adm_or.append({"uhid": {"$in": list(matched_uhids)}})

            for a in db['hospital_admission'].find(
                {"is_cancelled": {"$ne": True}, "$or": adm_or},
                {"ipNumber": 1}
            ).limit(500):
                ip = (a.get('ipNumber') or '').strip()
                if ip:
                    search_ips.add(ip)

            bill_or = [
                {"ip_number": {"$regex": regex_pat, "$options": "i"}},
                {"ipNumber": {"$regex": regex_pat, "$options": "i"}},
                {"uhid": {"$regex": regex_pat, "$options": "i"}},
                {"patient_name": {"$regex": regex_pat, "$options": "i"}},
                {"items.itemName": {"$regex": regex_pat, "$options": "i"}},
            ]
            if matched_uhids:
                bill_or.append({"uhid": {"$in": list(matched_uhids)}})

            for b in db['hospital_dischargebilling'].find(
                {
                    "is_active": {"$ne": False},
                    "is_cancelled": {"$ne": True},
                    "status": {"$ne": "Estimate"},
                    "$or": bill_or
                },
                bill_fields
            ).sort([("discharge_id", -1), ("_id", -1)]).limit(500):
                ip = (b.get('ip_number') or b.get('ipNumber') or '').strip()
                if ip:
                    search_ips.add(ip)
                    if ip not in bills_by_ip:
                        bills_by_ip[ip] = b

            if search_ips:
                for s in db['hospital_surgeryschedule'].find(
                    {**surg_base_filter, "ip_number": {"$in": list(search_ips)}},
                    {"ip_number": 1}
                ):
                    ip = (s.get('ip_number') or '').strip()
                    if ip:
                        candidate_ips.add(ip)

                missing_search_bill_ips = [ip for ip in search_ips if ip not in candidate_ips and ip not in bills_by_ip]
                if missing_search_bill_ips:
                    for b in db['hospital_dischargebilling'].find(
                        {
                            "is_active": {"$ne": False},
                            "is_cancelled": {"$ne": True},
                            "status": {"$ne": "Estimate"},
                            "$and": [
                                {"$or": [{"ip_number": {"$in": missing_search_bill_ips}}, {"ipNumber": {"$in": missing_search_bill_ips}}]},
                                {"$or": _SUR01_BILL_QUERY_OR},
                            ],
                        },
                        bill_fields
                    ).sort([("discharge_id", -1), ("_id", -1)]):
                        ip = (b.get('ip_number') or b.get('ipNumber') or '').strip()
                        if ip and ip not in bills_by_ip:
                            bills_by_ip[ip] = b

            claim_or = [
                {"ip_number": {"$regex": regex_pat, "$options": "i"}},
                {"uhid": {"$regex": regex_pat, "$options": "i"}},
            ]
            if search_ips:
                claim_or.append({"ip_number": {"$in": list(search_ips)}})
            for c in db['hospital_doctorfeecuts'].find(
                {"is_active": {"$ne": False}, "$or": claim_or}
            ).sort("_id", -1):
                ip = (c.get('ip_number') or '').strip()
                if ip:
                    candidate_ips.add(ip)
                    if ip not in pre_claim_by_ip:
                        pre_claim_by_ip[ip] = c

            for ip, b in bills_by_ip.items():
                if ip not in candidate_ips and _extract_sur01_doctors_from_billing(b):
                    candidate_ips.add(ip)
        else:
            for s in db['hospital_surgeryschedule'].find(
                surg_base_filter,
                {"ip_number": 1}
            ).sort([("scheduled_date", -1), ("_id", -1)]).limit(500):
                ip = (s.get('ip_number') or '').strip()
                if ip:
                    candidate_ips.add(ip)

            for c in db['hospital_doctorfeecuts'].find(
                {"is_active": {"$ne": False}}
            ).sort("_id", -1).limit(500):
                ip = (c.get('ip_number') or '').strip()
                if ip:
                    candidate_ips.add(ip)
                    if ip not in pre_claim_by_ip:
                        pre_claim_by_ip[ip] = c

            for b in db['hospital_dischargebilling'].find(
                {
                    "is_active": {"$ne": False},
                    "is_cancelled": {"$ne": True},
                    "status": {"$ne": "Estimate"},
                    "is_discharged": True,
                    "$or": _SUR01_BILL_QUERY_OR,
                },
                bill_fields
            ).sort([("discharge_id", -1), ("_id", -1)]).limit(500):
                ip = (b.get('ip_number') or b.get('ipNumber') or '').strip()
                if ip:
                    if ip not in bills_by_ip:
                        bills_by_ip[ip] = b
                    if _extract_sur01_doctors_from_billing(b):
                        candidate_ips.add(ip)

        candidate_ips = list(candidate_ips)
        if not candidate_ips:
            return Response({"success": True, "data": []})

        # 3. Batch fetch all surgery schedules for candidate IPs
        surgery_schedules = list(db['hospital_surgeryschedule'].find(
            {**surg_base_filter, "ip_number": {"$in": candidate_ips}},
            surg_fields
        ).sort([("scheduled_date", -1), ("_id", -1)]))

        schedules_by_ip = {}
        surg_by_ip = {}
        surg_diag_by_ip = {}
        for s in surgery_schedules:
            sip = (s.get('ip_number') or '').strip()
            if not sip:
                continue
            schedules_by_ip.setdefault(sip, []).append(s)
            sname = (s.get('surgery_name') or '').strip()
            sdiag = (s.get('diagnosis') or '').strip()
            if sname and sname not in surg_by_ip.get(sip, []):
                surg_by_ip.setdefault(sip, []).append(sname)
            if sdiag and sdiag not in surg_diag_by_ip.get(sip, []):
                surg_diag_by_ip.setdefault(sip, []).append(sdiag)

        # Also fetch non-cancelled schedule metadata for existing claims whose schedule isn't Confirmed
        claimed_missing_sched_ips = [ip for ip in pre_claim_by_ip if ip not in schedules_by_ip]
        if claimed_missing_sched_ips:
            for s in db['hospital_surgeryschedule'].find(
                {"ip_number": {"$in": claimed_missing_sched_ips}, "is_active": {"$ne": False}, "status": {"$ne": "Cancelled"}},
                surg_fields
            ).sort([("scheduled_date", -1), ("_id", -1)]):
                sip = (s.get('ip_number') or '').strip()
                if not sip:
                    continue
                schedules_by_ip.setdefault(sip, []).append(s)
                sname = (s.get('surgery_name') or '').strip()
                sdiag = (s.get('diagnosis') or '').strip()
                if sname and sname not in surg_by_ip.get(sip, []):
                    surg_by_ip.setdefault(sip, []).append(sname)
                if sdiag and sdiag not in surg_diag_by_ip.get(sip, []):
                    surg_diag_by_ip.setdefault(sip, []).append(sdiag)

        # Keep IPs with Confirmed schedule, existing claim in DoctorFeeCuts, or SUR01 billing items
        candidate_ips = [
            ip for ip in candidate_ips
            if ip in schedules_by_ip or ip in pre_claim_by_ip or bool(_extract_sur01_doctors_from_billing(bills_by_ip.get(ip)))
        ]
        if not candidate_ips:
            return Response({"success": True, "data": []})

        # 4. Batch fetch discharge bills for candidate IPs
        missing_bill_ips = [ip for ip in candidate_ips if ip not in bills_by_ip]
        if missing_bill_ips:
            for b in db['hospital_dischargebilling'].find(
                {
                    "$or": [{"ip_number": {"$in": missing_bill_ips}}, {"ipNumber": {"$in": missing_bill_ips}}],
                    "is_active": {"$ne": False},
                    "is_cancelled": {"$ne": True},
                    "status": {"$ne": "Estimate"}
                },
                bill_fields
            ).sort([("discharge_id", -1), ("_id", -1)]):
                ip = (b.get('ip_number') or b.get('ipNumber') or '').strip()
                if ip and ip not in bills_by_ip:
                    bills_by_ip[ip] = b

        # 5. Batch fetch admissions for all candidate IPs in ONE query
        admissions = list(db['hospital_admission'].find(
            {"ipNumber": {"$in": candidate_ips}, "is_cancelled": {"$ne": True}},
            {
                "ipNumber": 1, "uhid": 1, "patient_name": 1, "patientName": 1, "customer_type": 1,
                "company_code": 1, "insurance_company": 1, "admissionDateTime": 1, "admission_date": 1,
                "dischargeDateTime": 1, "discharge_date": 1,
                "created_at": 1, "admittingDoctor": 1, "is_discharged": 1
            }
        ))
        adm_by_ip = {a.get('ipNumber'): a for a in admissions if a.get('ipNumber')}

        # 6. Batch fetch claims for all candidate IPs in ONE query
        claims = list(db['hospital_doctorfeecuts'].find(
            {"ip_number": {"$in": candidate_ips}, "is_active": {"$ne": False}}
        ).sort("_id", -1))
        claim_by_ip = {}
        for c in claims:
            ip = (c.get('ip_number') or '').strip()
            if ip and ip not in claim_by_ip:
                claim_by_ip[ip] = c

        # 7. Collect UHIDs and batch fetch patients in ONE query
        all_uhids = set()
        for ip in candidate_ips:
            adm = adm_by_ip.get(ip)
            bill = bills_by_ip.get(ip)
            uhid = (adm.get('uhid') if adm else None) or (bill.get('uhid') if bill else None)
            if uhid:
                all_uhids.add(uhid)

        patient_by_uhid = {}
        if all_uhids:
            patients = list(db['hospital_patient'].find(
                {"uhid": {"$in": list(all_uhids)}},
                {"uhid": 1, "firstName": 1, "lastName": 1, "customer_type": 1, "company_code": 1, "insurance_company": 1}
            ))
            patient_by_uhid = {p.get('uhid'): p for p in patients if p.get('uhid')}

        # 7.2 Batch fetch discharge summary diagnosis and disease for all candidate IPs
        def _extract_summary_diagnosis(fields_data):
            if not fields_data:
                return ""
            parsed = fields_data
            if isinstance(parsed, str):
                try:
                    parsed = json.loads(parsed)
                except Exception:
                    return ""
            def _clean_diag_lines(raw_val):
                lines = [ln.strip(' ,') for ln in re.split(r'\r?\n+', str(raw_val or '')) if ln.strip(' ,')]
                return "\n".join(dict.fromkeys(lines))

            diag_keys = ('DISCHARGE DIAGNOSIS', 'DIAGNOSIS', 'ADMISSION DIAGNOSIS')
            matches = {}
            if isinstance(parsed, list):
                for entry in parsed:
                    if not isinstance(entry, dict):
                        continue
                    k = str(entry.get('key') or '').strip().upper()
                    v = _clean_diag_lines(entry.get('value'))
                    if k in diag_keys and v and k not in matches:
                        matches[k] = v
            elif isinstance(parsed, dict):
                for raw_k, raw_v in parsed.items():
                    k = str(raw_k or '').strip().upper()
                    v = _clean_diag_lines(raw_v)
                    if k in diag_keys and v and k not in matches:
                        matches[k] = v
            for dk in diag_keys:
                if matches.get(dk):
                    return matches[dk]
            return ""

        summaries = list(db['hospital_summary'].find(
            {"ipNo": {"$in": candidate_ips}, "is_active": {"$ne": False}},
            {"ipNo": 1, "disease": 1, "fieldsData": 1}
        ).sort([("created_date", -1), ("_id", -1)]))
        summary_diag_by_ip = {}
        summary_disease_by_ip = {}
        for sm in summaries:
            sip = (sm.get('ipNo') or '').strip()
            if not sip:
                continue
            disease = (sm.get('disease') or '').strip()
            if disease and sip not in summary_disease_by_ip:
                summary_disease_by_ip[sip] = disease
            fd_diag = _extract_summary_diagnosis(sm.get('fieldsData'))
            if fd_diag and sip not in summary_diag_by_ip:
                summary_diag_by_ip[sip] = fd_diag

        name_to_id_map = _get_employee_name_to_id_map()

        # 8. Process items & collect doctor IDs
        parsed_items = []
        all_doctor_ids = set()
        status_counts = {"pending": 0, "requested": 0, "approved": 0}

        for ip in candidate_ips:
            bill = bills_by_ip.get(ip)
            adm = adm_by_ip.get(ip, {})

            # Fetch amount details only if discharge billing exists and is_discharged is True; otherwise exclude
            if not bill:
                continue
            bill_is_discharged = bill.get('is_discharged')
            if bill_is_discharged is not None:
                is_discharged = (bill_is_discharged is True)
            else:
                is_discharged = (adm.get('is_discharged') is True)
            if not is_discharged:
                continue

            ip_schedules = schedules_by_ip.get(ip, [])
            primary_sched = ip_schedules[0] if ip_schedules else {}
            uhid = adm.get('uhid') or bill.get('uhid') or ''
            patient = patient_by_uhid.get(uhid)

            customer_type = adm.get('customer_type', '') or bill.get('customer_type', '') or (patient.get('customer_type', '') if patient else '') or 'General'
            company_code = adm.get('company_code', '') or bill.get('company_code', '') or (patient.get('company_code', '') if patient else '') or ''
            company_name = providers.get(company_code, '') or adm.get('insurance_company', '') or bill.get('insurance_company', '') or (patient.get('insurance_company', '') if patient else '') or ''

            # Filter customer type
            if customer_type_filter and customer_type_filter.upper() != 'ALL':
                if customer_type.lower() != customer_type_filter.lower():
                    continue

            # Filter company
            if company_filter and company_filter != 'ALL':
                if company_name.lower() != company_filter.lower() and company_code.lower() != company_filter.lower():
                    continue

            # Patient name
            patient_name = ""
            if patient:
                patient_name = f"{patient.get('firstName', '')} {patient.get('lastName', '')}".strip()
            if not patient_name:
                patient_name = adm.get('patient_name') or adm.get('patientName') or bill.get('patient_name') or 'N/A'

            # Filter search query
            if search_query:
                q = re.sub(r'\s+', ' ', search_query).strip()
                norm_name = re.sub(r'\s+', ' ', patient_name).strip().lower()
                surg_names_list = list(surg_by_ip.get(ip, []))
                if not surg_names_list and not ip_schedules:
                    surg_names_list = _extract_sur01_surgery_names(bill)
                surg_names_str = " ".join(surg_names_list).lower()
                match = (
                    q in (ip or '').lower() or
                    q in (uhid or '').lower() or
                    q in norm_name or
                    q in customer_type.lower() or
                    q in company_name.lower() or
                    q in surg_names_str
                )
                if not match:
                    continue

            claim = claim_by_ip.get(ip)

            surg_date_raw = (
                primary_sched.get('rescheduled_date')
                or primary_sched.get('postponed_date')
                or primary_sched.get('scheduled_date')
                or primary_sched.get('created_date')
            )
            bill_date_raw = bill.get('bill_date') or bill.get('created_date') if bill else None
            doa_raw = (
                adm.get('admissionDateTime')
                or (bill.get('admissionDateTime') if bill else None)
                or adm.get('admission_date')
                or (bill.get('admission_date') if bill else None)
            )
            doa_dt = normalize_datetime(doa_raw)
            dod_raw = (
                (bill.get('discharge_date') if bill else None)
                or (bill.get('dischargeDateTime') if bill else None)
                or adm.get('dischargeDateTime')
                or adm.get('discharge_date')
                or bill_date_raw
            )
            dod_dt = normalize_datetime(dod_raw)
            doa_val = doa_dt or doa_raw
            dod_val = dod_dt or dod_raw
            record_dt = dod_dt

            if from_dt or to_dt:
                if not _in_date_range(dod_dt):
                    continue

            status = claim.get('status', 'Pending') if claim else 'Pending'
            if claim is not None and claim.get('is_approved') is True:
                status = 'Approved'
            status_lower = str(status or 'Pending').strip().lower()
            if status_lower == 'approved':
                status = 'Approved'
                status_counts['approved'] += 1
            elif status_lower == 'requested':
                status = 'Requested'
                status_counts['requested'] += 1
            else:
                status = 'Pending'
                status_counts['pending'] += 1

            if status_filter and status_filter.upper() != 'ALL':
                if status_lower != status_filter.lower():
                    continue

            raw_package_amount = bill.get('package_amount')
            package_amount = to_float(raw_package_amount) if raw_package_amount is not None and str(raw_package_amount).strip() != "" else 0.0
            has_package_amount = package_amount > 0
            total_amount = package_amount if has_package_amount else to_float(bill.get('total_amount'))
            discount_amount = to_float(bill.get('discount_amount') or bill.get('total_disc'))
            sales_return = 0.0 if has_package_amount else to_float(bill.get('sales_return'))
            net_amount = total_amount - discount_amount - sales_return
            medicines_amount = to_float(bill.get('medicines_amount'))
            implant_amount = to_float(bill.get('implant_amount'))

            if ip_schedules:
                bill_raw_doctors = _extract_raw_doctors_from_billing(bill, name_to_id_map=name_to_id_map)
                schedule_doctors = _extract_doctors_from_surgery_schedules(ip_schedules)
                for sd in schedule_doctors:
                    sd['id'] = _resolve_doctor_id(sd['id'], name_to_id_map)

                schedule_doc_ids = {sd['id'] for sd in schedule_doctors if sd.get('id')}
                billed_fee_by_doc_id = {}
                for d in bill_raw_doctors:
                    did = d['id']
                    if did in schedule_doc_ids and d['fee'] > 0:
                        billed_fee_by_doc_id[did] = billed_fee_by_doc_id.get(did, 0.0) + d['fee']

                billed_doctors_applied = []
                seen_billed_ids = set()
                for sd in schedule_doctors:
                    did = sd['id']
                    if did in seen_billed_ids:
                        continue
                    seen_billed_ids.add(did)
                    bfee = billed_fee_by_doc_id.get(did, 0.0)
                    if bfee > 0:
                        billed_doctors_applied.append({
                            "id": did,
                            "role": sd['role'],
                            "fee": bfee
                        })

                active_doctors = [
                    {
                        "id": sd['id'],
                        "role": sd['role'],
                        "fee": billed_fee_by_doc_id.get(sd['id'], 0.0)
                    }
                    for sd in schedule_doctors
                ]
            else:
                sur01_docs = _extract_sur01_doctors_from_billing(bill, name_to_id_map=name_to_id_map)
                if not sur01_docs and claim and isinstance(claim.get('doctor_breakdown'), list):
                    bill_raw_docs = _extract_raw_doctors_from_billing(bill, name_to_id_map=name_to_id_map)
                    billed_fee_by_doc_id = {}
                    for d in bill_raw_docs:
                        if d.get('id') and d.get('fee', 0) > 0:
                            billed_fee_by_doc_id[d['id']] = billed_fee_by_doc_id.get(d['id'], 0.0) + d['fee']
                    seen_cids = set()
                    sur01_docs = []
                    for bd in claim.get('doctor_breakdown', []):
                        did = _resolve_doctor_id(bd.get('doctor_id', ''), name_to_id_map)
                        if not did or did in seen_cids:
                            continue
                        seen_cids.add(did)
                        sur01_docs.append({
                            "id": did,
                            "role": str(bd.get('role') or "Doctor").strip() or "Doctor",
                            "fee": billed_fee_by_doc_id.get(did, 0.0),
                        })
                billed_doctors_applied = [
                    {
                        "id": d['id'],
                        "role": d['role'],
                        "fee": d['fee'],
                        **({"name": d['name']} if d.get('name') else {}),
                    }
                    for d in sur01_docs if d.get('fee', 0) > 0
                ]
                active_doctors = [
                    {
                        "id": d['id'],
                        "role": d['role'],
                        "fee": d['fee'],
                        **({"name": d['name']} if d.get('name') else {}),
                    }
                    for d in sur01_docs
                ]

            for d in active_doctors:
                all_doctor_ids.add(d['id'])
            if claim:
                for emp_field in ('created_by', 'approved_by'):
                    eid = str(claim.get(emp_field) or '').strip()
                    if eid:
                        all_doctor_ids.add(eid)

            parsed_items.append({
                "ip_number": ip,
                "uhid": uhid,
                "adm": adm,
                "bill": bill,
                "claim": claim,
                "patient_name": patient_name,
                "customer_type": customer_type,
                "company_code": company_code,
                "company_name": company_name,
                "total_amount": total_amount,
                "package_amount": package_amount,
                "discount_amount": discount_amount,
                "sales_return": sales_return,
                "net_amount": net_amount,
                "medicines_amount": medicines_amount,
                "implant_amount": implant_amount,
                "bill_date": bill_date_raw,
                "doa": doa_val,
                "dod": dod_val,
                "scheduled_date": surg_date_raw,
                "billed_doctors": billed_doctors_applied,
                "active_doctors": active_doctors,
                "record_dt": record_dt,
                "status": status
            })

        # 9. Bulk resolve doctor employee names
        emp_name_map = _bulk_get_employee_names(all_doctor_ids)

        # 9.1 Batch fetch Insurance Advance, Approved Amount & Refund from Insurance DB for Insurance patients
        ins_ips = []
        ins_uhids = []
        for it in parsed_items:
            if 'INSURANCE' in str(it.get('customer_type') or '').upper():
                if it.get('ip_number'):
                    ins_ips.append(it['ip_number'])
                if it.get('uhid'):
                    ins_uhids.append(it['uhid'])

        ins_by_ip = {}
        ins_by_uhid = {}
        other_by_ip = {}
        other_by_uhid = {}

        if ins_ips or ins_uhids:
            try:
                ins_db = get_mongo_client()['Insurance']

                ins_or = []
                if ins_ips:
                    ins_or.append({"ipNumber": {"$in": ins_ips}})
                if ins_uhids:
                    ins_or.append({"patient_uhid": {"$in": ins_uhids}})
                if ins_or:
                    for doc in ins_db['insurance_insurance'].find(
                        {"$or": ins_or},
                        {
                            "patient_uhid": 1, "ipNumber": 1,
                            "approvalAmount": 1, "advanceAmount": 1, "advance_amount": 1,
                            "refund": 1, "date": 1
                        }
                    ):
                        dip = str(doc.get('ipNumber') or '').strip()
                        duhid = str(doc.get('patient_uhid') or '').strip()
                        if dip:
                            ins_by_ip.setdefault(dip, []).append(doc)
                        elif duhid:
                            ins_by_uhid.setdefault(duhid, []).append(doc)

                other_or = []
                if ins_ips:
                    other_or.append({"patient_ip_number": {"$in": ins_ips}})
                    other_or.append({"ipNumber": {"$in": ins_ips}})
                if ins_uhids:
                    other_or.append({"patient_uhid": {"$in": ins_uhids}})
                if other_or:
                    for doc in ins_db['insurance_otherrecord'].find(
                        {"$or": other_or},
                        {
                            "patient_uhid": 1, "patient_ip_number": 1, "ipNumber": 1,
                            "amount_to_be_paid": 1, "adjusted_amount": 1,
                            "refund": 1, "has_refund": 1, "payment_details": 1,
                            "date": 1
                        }
                    ):
                        dip = str(doc.get('patient_ip_number') or doc.get('ipNumber') or '').strip()
                        duhid = str(doc.get('patient_uhid') or '').strip()
                        if dip:
                            other_by_ip.setdefault(dip, []).append(doc)
                        elif duhid:
                            other_by_uhid.setdefault(duhid, []).append(doc)
            except Exception as ins_err:
                print(f"[ERROR] Insurance DB lookup failed: {ins_err}")

        # 10. Build final results
        results = []
        for item in parsed_items:
            ip_number = item['ip_number']
            uhid = item['uhid']
            adm = item['adm']
            claim = item['claim']
            status = item['status']

            created_by = str(claim.get('created_by') or '').strip() or None if claim else None
            requested_by_name = (emp_name_map.get(created_by, '') if created_by else '') or created_by or ""
            approved_by = str(claim.get('approved_by') or '').strip() or None if claim else None
            approved_by_name = (emp_name_map.get(approved_by, '') if approved_by else '') or approved_by or ""
            approved_date_raw = claim.get('approved_date') if claim else None
            if isinstance(approved_date_raw, (datetime.datetime, datetime.date)):
                approved_date = approved_date_raw.isoformat()
            elif approved_date_raw:
                approved_date = str(approved_date_raw)
            else:
                approved_date = None

            stored_bd = claim.get('doctor_breakdown', []) if claim else []
            stored_map = {}
            stored_by_doc_id = {}
            if isinstance(stored_bd, list):
                for s in stored_bd:
                    did = _resolve_doctor_id(s.get('doctor_id', ''), name_to_id_map)
                    srole = str(s.get('role', '')).strip()
                    stored_map[(did, srole)] = s
                    if did and did not in stored_by_doc_id:
                        stored_by_doc_id[did] = s

            doctor_breakdown = []
            calculated_doctor_fee = 0.0
            sum_requested = 0.0
            sum_approved = 0.0

            for d in item['active_doctors']:
                doc_id = d['id']
                role = d['role']
                bill_fee = d['fee']
                doc_name = emp_name_map.get(doc_id) or d.get('name') or f"Doctor #{doc_id}"

                stored_item = (
                    stored_map.get((doc_id, role))
                    or stored_map.get((doc_id, ''))
                    or stored_by_doc_id.get(doc_id)
                )
                if stored_item and stored_item.get('requested_amount') is not None and stored_item.get('requested_amount') != "":
                    req_fee = to_float(stored_item.get('requested_amount'))
                else:
                    req_fee = ""

                if stored_item and stored_item.get('approved_amount') is not None and stored_item.get('approved_amount') != "":
                    app_fee = to_float(stored_item.get('approved_amount'))
                else:
                    app_fee = ""

                calculated_doctor_fee += bill_fee
                if req_fee != "":
                    sum_requested += to_float(req_fee)
                if app_fee != "":
                    sum_approved += to_float(app_fee)

                doctor_breakdown.append({
                    "doctor_id": doc_id,
                    "doctor_name": doc_name,
                    "role": role,
                    "doctor_fee": bill_fee,
                    "requested_amount": req_fee,
                    "approved_amount": app_fee
                })

            discharge_doctor_fees = []
            for d in item['billed_doctors']:
                doc_id = d['id']
                fee_val = d['fee']
                doc_name = emp_name_map.get(doc_id) or d.get('name') or f"Doctor #{doc_id}"
                discharge_doctor_fees.append({
                    "doctor_id": doc_id,
                    "doctor_name": doc_name,
                    "role": d['role'],
                    "doctor_fee": fee_val
                })

            # Resolve Surgery Name from Surgery Schedule; fallback to SUR01 billing items if not scheduled
            surg_list = list(surg_by_ip.get(ip_number, []))
            if not surg_list and ip_number not in schedules_by_ip:
                surg_list = _extract_sur01_surgery_names(item.get('bill'))
            surgery_name = " / ".join(dict.fromkeys(surg_list)) if surg_list else ""

            diag_lines = []
            if ip_number in summary_diag_by_ip:
                for ln in summary_diag_by_ip[ip_number].split("\n"):
                    ln = ln.strip()
                    if ln and ln not in diag_lines:
                        diag_lines.append(ln)
            for sd in surg_diag_by_ip.get(ip_number, []):
                for ln in re.split(r'\r?\n+', str(sd or '')):
                    ln = ln.strip()
                    if ln and ln not in diag_lines:
                        diag_lines.append(ln)
            adm_reason = adm.get('reasonForAdmission') or adm.get('diagnosis')
            if not diag_lines and adm_reason:
                for ln in re.split(r'\r?\n+', str(adm_reason)):
                    ln = ln.strip()
                    if ln and ln not in diag_lines:
                        diag_lines.append(ln)
            diagnosis = "\n".join(diag_lines) if diag_lines else ""
            disease = summary_disease_by_ip.get(ip_number, "")

            ins_advance = 0.0
            ins_approved_amt = 0.0
            ins_refund = 0.0
            if 'INSURANCE' in str(item.get('customer_type') or '').upper():
                adm_dt = normalize_datetime(adm.get('admissionDateTime') or adm.get('created_at'))
                bill_dt_item = normalize_datetime(item.get('bill_date'))

                def _within_stay(doc_date_raw):
                    if not adm_dt:
                        return True
                    ddt = normalize_datetime(doc_date_raw)
                    if not ddt:
                        return True
                    doc_day = ddt.date()
                    if doc_day < (adm_dt.date() - datetime.timedelta(days=1)):
                        return False
                    if bill_dt_item and doc_day > (bill_dt_item.date() + datetime.timedelta(days=1)):
                        return False
                    return True

                matched_ins_docs = ins_by_ip.get(ip_number) or [
                    d for d in ins_by_uhid.get(uhid, []) if _within_stay(d.get('date'))
                ]
                for d in matched_ins_docs:
                    ins_approved_amt += to_float(d.get('approvalAmount'))
                    ins_advance += to_float(d.get('advanceAmount') or d.get('advance_amount'))
                    ins_refund += to_float(d.get('refund'))

                matched_other_docs = other_by_ip.get(ip_number) or [
                    d for d in other_by_uhid.get(uhid, []) if _within_stay(d.get('date'))
                ]
                for d in matched_other_docs:
                    p_details = d.get('payment_details')
                    if isinstance(p_details, list) and len(p_details) > 0:
                        adv_val = sum(to_float(pd.get('amount')) for pd in p_details if isinstance(pd, dict))
                    else:
                        adv_val = to_float(d.get('amount_to_be_paid'))
                    ins_advance += adv_val
                    ins_refund += to_float(d.get('refund'))

            results.append({
                "ipNumber": ip_number,
                "uhid": uhid,
                "patient_name": item['patient_name'],
                "surgery_name": surgery_name,
                "diagnosis": diagnosis,
                "disease": disease,
                "admission_date": item.get('doa') or adm.get('admissionDateTime'),
                "doa": item.get('doa') or adm.get('admissionDateTime'),
                "dod": item.get('dod'),
                "discharge_date": item.get('dod'),
                "bill_date": item.get('bill_date'),
                "scheduled_date": item.get('scheduled_date'),
                "admitting_doctor": adm.get('admittingDoctor', ''),
                "customer_type": item['customer_type'],
                "company_code": item['company_code'],
                "company_name": item['company_name'],
                "total_amount": item['total_amount'],
                "package_amount": item['package_amount'],
                "discount_amount": item['discount_amount'],
                "sales_return": item['sales_return'],
                "net_amount": item['net_amount'],
                "medicines_amount": item['medicines_amount'],
                "implant_amount": item['implant_amount'],
                "insurance_advance": round(ins_advance, 2),
                "insurance_approved_amount": round(ins_approved_amt, 2),
                "insurance_refund": round(ins_refund, 2),
                "discharge_doctor_fees": discharge_doctor_fees,
                "doctor_breakdown": doctor_breakdown,
                "calculated_doctor_fee": calculated_doctor_fee,
                "doctor_fee_requested": sum_requested,
                "doctor_fee_approved": sum_approved,
                "status": status,
                "created_by": created_by,
                "requested_by": created_by,
                "requested_by_name": requested_by_name,
                "approved_by": approved_by,
                "approved_by_name": approved_by_name,
                "approved_date": approved_date,
            })

        def _get_sort_key(r):
            d = r.get('dod') or r.get('discharge_date') or r.get('bill_date')
            return normalize_datetime(d) or datetime.datetime.min

        results.sort(key=_get_sort_key, reverse=True)
        return Response({"success": True, "data": results, "counts": status_counts})

    except Exception as e:
        traceback.print_exc()
        return Response({"success": False, "error": str(e)}, status=500)


@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
def save_doctor_fee_claim(request):
    
    data = request.data
    hospital_code = data.get("auth-hospital-code") or "system"
    branch_code = data.get("auth-branch-code") or "system"
    employee_id = data.get("auth-user-id") or "system"

    data = request.data
    ip_number = data.get('ipNumber') or data.get('ip_number')
    if not ip_number:
        return Response({"success": False, "error": "ipNumber is required"}, status=400)

    try:
        db = get_db()

        # Retrieve DischargeBilling date directly from hospital_dischargebilling, or fallback to SurgerySchedule date
        billing_doc = db['hospital_dischargebilling'].find_one(
            {"$or": [{"ip_number": ip_number}, {"ipNumber": ip_number}], "is_active": {"$ne": False}, "is_cancelled": {"$ne": True}},
            sort=[("discharge_id", -1), ("_id", -1)]
        )

        bill_date_raw = billing_doc.get('bill_date') or billing_doc.get('created_date') if billing_doc else None
        if not bill_date_raw:
            sched_doc = db['hospital_surgeryschedule'].find_one(
                {"ip_number": ip_number, "is_active": {"$ne": False}, "status": "Confirmed"},
                sort=[("scheduled_date", -1), ("_id", -1)]
            )
            if sched_doc:
                bill_date_raw = (
                    sched_doc.get('rescheduled_date')
                    or sched_doc.get('postponed_date')
                    or sched_doc.get('scheduled_date')
                    or sched_doc.get('created_date')
                )
        bill_date = normalize_datetime(bill_date_raw) or timezone.now()

        doctor_breakdown_in = data.get('doctor_breakdown') or []
        cleaned_breakdown = []
        sum_req = 0.0
        sum_app = 0.0

        if isinstance(doctor_breakdown_in, list) and len(doctor_breakdown_in) > 0:
            name_to_id_map = _get_employee_name_to_id_map()
            for d in doctor_breakdown_in:
                req_v = to_float(d.get('requested_amount', d.get('doctor_fee', 0.0)))
                app_v = to_float(d.get('approved_amount', 0.0))
                sum_req += req_v
                sum_app += app_v
                raw_doc_id = str(d.get('doctor_id', '') or '').strip()
                raw_doc_name = str(d.get('doctor_name', '') or '').strip()
                resolved_doc_id = _resolve_doctor_id(raw_doc_id, name_to_id_map)
                known_ids = name_to_id_map.get("known_ids", set()) if isinstance(name_to_id_map, dict) else set()
                if resolved_doc_id not in known_ids and raw_doc_name:
                    candidate_from_name = _resolve_doctor_id(raw_doc_name, name_to_id_map)
                    if candidate_from_name in known_ids:
                        resolved_doc_id = candidate_from_name
                # Store ONLY doctor_id, role, requested_amount, approved_amount
                cleaned_breakdown.append({
                    "doctor_id": resolved_doc_id,
                    "role": str(d.get('role', '')),
                    "requested_amount": req_v,
                    "approved_amount": app_v
                })
            req_amt = sum_req
            app_amt = sum_app
        else:
            req_amt = to_float(data.get('doctor_fee_requested', 0.0))
            app_amt = to_float(data.get('doctor_fee_approved', 0.0))

        action = data.get('action', '')
        status_in = data.get('status')

        if action == 'save_requested' or status_in == 'Requested':
            new_status = 'Requested'
        elif action == 'approve' or status_in == 'Approved':
            new_status = 'Approved'
        else:
            new_status = status_in or 'Pending'

        if new_status == 'Approved':
            invalid_approved = False
            if isinstance(doctor_breakdown_in, list) and len(doctor_breakdown_in) > 0:
                for d in doctor_breakdown_in:
                    app_val = to_float(d.get('approved_amount'))
                    if app_val < 0:
                        invalid_approved = True
                        break
            else:
                app_val = to_float(data.get('doctor_fee_approved'))
                if app_val < 0:
                    invalid_approved = True

            if invalid_approved:
                return Response({
                    "success": False,
                    "error": "Approved amount must be 0 or greater for each doctor before approving."
                }, status=400)

        update_data = {
            "ip_number": ip_number,
            "uhid": data.get('uhid', ''),
            "doctor_breakdown": cleaned_breakdown,
            "status": new_status,
            "date": bill_date,
            "hospital_code": hospital_code,
            "branch_code": branch_code,
            "lastmodified_by": employee_id,
            "lastmodified_date": timezone.now(),
            "is_active": True
        }
        if new_status == 'Approved':
            update_data['approved_by'] = employee_id
            update_data['approved_date'] = timezone.now()

        set_on_insert = {
            "created_by": employee_id,
            "created_date": timezone.now()
        }

        db['hospital_doctorfeecuts'].update_one(
            {"ip_number": ip_number},
            {"$set": update_data, "$setOnInsert": set_on_insert},
            upsert=True
        )

        try:
            claim = DoctorFeeCuts.objects.filter(ip_number=ip_number, is_active=True).first()
            if not claim:
                claim = DoctorFeeCuts(
                    ip_number=ip_number,
                    uhid=data.get('uhid', ''),
                    hospital_code=hospital_code,
                    branch_code=branch_code,
                    created_by=employee_id,
                    created_date=timezone.now()
                )
            claim.date = bill_date
            claim.hospital_code = hospital_code
            claim.branch_code = branch_code
            claim.status = new_status
            if new_status == 'Approved':
                claim.approved_by = employee_id
                claim.approved_date = timezone.now()
            claim.lastmodified_by = employee_id
            claim.lastmodified_date = timezone.now()
            claim.save()
        except Exception as e:
            print(f"[NOTE] ORM Sync: {e}")

        return Response({
            "success": True, 
            "message": f"Doctor fee cut {'approved' if new_status == 'Approved' else 'saved'} successfully",
            "data": {
                "ipNumber": ip_number,
                "date": bill_date.isoformat() if isinstance(bill_date, (datetime.datetime, datetime.date)) else str(bill_date),
                "doctor_fee_requested": req_amt,
                "doctor_fee_approved": app_amt,
                "status": new_status,
                "approved_by": employee_id if new_status == 'Approved' else None,
                "doctor_breakdown": cleaned_breakdown
            }
        })
    except Exception as e:
        traceback.print_exc()
        return Response({"success": False, "error": str(e)}, status=500)



@api_view(['GET', 'POST', 'PATCH', 'DELETE'])
@permission_classes([HasRoleAndDataPermission])
def doctor_fee_cuts_view(request, claim_id=None):
    """
    CRUD view for DoctorFeeCuts claims.
    """
    hospital_code = request.headers.get("auth-hospital-code") or "system"
    branch_code = request.headers.get("Branch-Code") or "system"
    employee_id = request.headers.get("auth-user-id") or "system"

    if request.method == 'GET':
        try:
            if claim_id:
                claim = DoctorFeeCuts.objects.filter(claim_id=claim_id, hospital_code=hospital_code).first()
                if not claim:
                    return Response({"success": False, "error": "Record not found"}, status=404)
                serializer = DoctorFeeCutsSerializer(claim)
                return Response({"success": True, "data": serializer.data})
            
            from_date = request.GET.get('from_date')
            to_date = request.GET.get('to_date')
            company = request.GET.get('company')
            show_deleted = request.GET.get('show_deleted') == 'true'

            query = DoctorFeeCuts.objects.filter(hospital_code=hospital_code)
            
            if not show_deleted:
                query = query.filter(is_active=True)
            
            if from_date:
                query = query.filter(claim_date__gte=from_date)
            if to_date:
                query = query.filter(claim_date__lte=to_date)
            if company and company != 'ALL':
                query = query.filter(insurance_company=company)

            claims = query.order_by('-claim_date')
            serializer = DoctorFeeCutsSerializer(claims, many=True)
            return Response({"success": True, "data": serializer.data})

        except Exception as e:
            traceback.print_exc()
            return Response({"success": False, "error": str(e)}, status=500)

    elif request.method == 'POST':
        try:
            data = request.data.copy()
            data['hospital_code'] = hospital_code
            data['branch_code'] = branch_code
            data['created_by'] = employee_id
            
            serializer = DoctorFeeCutsSerializer(data=data)
            if serializer.is_valid():
                serializer.save()
                return Response({"success": True, "message": "Record created successfully", "data": serializer.data}, status=201)
            return Response({"success": False, "error": serializer.errors}, status=400)
        except Exception as e:
            traceback.print_exc()
            return Response({"success": False, "error": str(e)}, status=500)

    elif request.method == 'PATCH':
        try:
            if not claim_id:
                return Response({"success": False, "error": "Claim ID required"}, status=400)
            
            claim = DoctorFeeCuts.objects.filter(claim_id=claim_id, hospital_code=hospital_code).first()
            if not claim:
                return Response({"success": False, "error": "Record not found"}, status=404)
            
            data = request.data.copy()
            data['lastmodified_by'] = employee_id
            
            serializer = DoctorFeeCutsSerializer(claim, data=data, partial=True)
            if serializer.is_valid():
                serializer.save()
                return Response({"success": True, "message": "Record updated successfully", "data": serializer.data})
            return Response({"success": False, "error": serializer.errors}, status=400)
        except Exception as e:
            traceback.print_exc()
            return Response({"success": False, "error": str(e)}, status=500)

    elif request.method == 'DELETE':
        try:
            if not claim_id:
                return Response({"success": False, "error": "Claim ID required"}, status=400)
            
            claim = DoctorFeeCuts.objects.filter(claim_id=claim_id, hospital_code=hospital_code).first()
            if not claim:
                return Response({"success": False, "error": "Record not found"}, status=404)
            
            claim.is_active = False
            claim.lastmodified_by = employee_id
            claim.save()
            
            return Response({"success": True, "message": "Record deleted successfully"})
        except Exception as e:
            traceback.print_exc()
            return Response({"success": False, "error": str(e)}, status=500)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def get_doctor_fee_cuts_report(request):
    """
    Doctor Fee Cuts Report API endpoint.
    Filters by:
    - from_date (YYYY-MM-DD)
    - to_date (YYYY-MM-DD)
    - doctor_id (optional, default 'ALL')
    - status (optional, default 'ALL')

    Returns:
    - available_doctors: list of { doctor_id, doctor_name }
    - doctorwise_reports: list of doctor objects grouped doctorwise with patient records & total amounts.
    - grand_totals: summary of total_billed, total_requested, total_approved, total_patients.
    """
    from_date_str = request.GET.get('from_date')
    to_date_str = request.GET.get('to_date')
    doctor_id_filter = request.GET.get('doctor_id', 'ALL').strip()
    status_filter = (request.GET.get('status') or 'ALL').strip()

    try:
        db = get_db()
        
        # 1. Parse date boundaries
        from_dt = None
        to_dt = None
        if from_date_str:
            try:
                from_dt = datetime.datetime.strptime(from_date_str[:10], "%Y-%m-%d")
            except Exception:
                pass
        if to_date_str:
            try:
                to_dt = datetime.datetime.strptime(to_date_str[:10], "%Y-%m-%d").replace(hour=23, minute=59, second=59)
            except Exception:
                pass

        date_cond = {}
        if from_dt:
            date_cond["$gte"] = from_dt
        if to_dt:
            date_cond["$lte"] = to_dt

        # 2. Get ONLY Approved doctor fee cut records from hospital_doctorfeecuts
        fee_cut_query = {"is_active": {"$ne": False}, "status": "Approved"}
        if status_filter and status_filter.upper() not in ('ALL', 'APPROVED'):
            return Response({
                "success": True,
                "data": {
                    "available_doctors": [],
                    "doctorwise_reports": [],
                    "grand_totals": {
                        "total_billed": 0.0,
                        "total_requested": 0.0,
                        "total_approved": 0.0,
                        "total_patients": 0,
                        "total_doctors": 0
                    }
                }
            })
        if date_cond:
            fee_cut_query["$or"] = [
                {"date": date_cond},
                {"date": {"$exists": False}, "approved_date": date_cond},
                {"date": None, "approved_date": date_cond},
            ]

        fee_cuts = list(db['hospital_doctorfeecuts'].find(fee_cut_query))
        fee_cuts_by_ip = {}
        for f in fee_cuts:
            ip = (f.get('ip_number') or '').strip()
            if ip and ip not in fee_cuts_by_ip:
                fee_cuts_by_ip[ip] = f

        all_ip_numbers = set(fee_cuts_by_ip.keys())

        # 3. Load discharge billing records for ONLY approved fee cut IPs
        billing_by_ip = {}
        if all_ip_numbers:
            for b in db['hospital_dischargebilling'].find(
                {
                    "$or": [{"ip_number": {"$in": list(all_ip_numbers)}}, {"ipNumber": {"$in": list(all_ip_numbers)}}],
                    "is_active": {"$ne": False},
                    "is_cancelled": {"$ne": True},
                    "status": {"$ne": "Estimate"}
                }
            ).sort([("discharge_id", -1), ("_id", -1)]):
                ip = (b.get('ip_number') or b.get('ipNumber') or '').strip()
                if ip and ip not in billing_by_ip:
                    billing_by_ip[ip] = b

        # 4. Get admissions & surgery schedules for ONLY these IP numbers in batch queries
        admissions = list(db['hospital_admission'].find({"ipNumber": {"$in": list(all_ip_numbers)}, "is_cancelled": {"$ne": True}})) if all_ip_numbers else []
        adm_by_ip = {a.get('ipNumber'): a for a in admissions if a.get('ipNumber')}

        report_scheds_by_ip = {}
        if all_ip_numbers:
            for s in db['hospital_surgeryschedule'].find(
                {"ip_number": {"$in": list(all_ip_numbers)}, "is_active": {"$ne": False}, "status": "Confirmed"},
                {"ip_number": 1, "surgeon_id": 1, "anaesthetist_id": 1, "additional_anaesthetists": 1, "additional_doctors": 1}
            ):
                sip = (s.get('ip_number') or '').strip()
                if sip:
                    report_scheds_by_ip.setdefault(sip, []).append(s)

        # 5. Collect all doctor IDs for employee name bulk resolution
        name_to_id_map = _get_employee_name_to_id_map()
        emp_ids = set()
        for b in billing_by_ip.values():
            for d in _extract_raw_doctors_from_billing(b, name_to_id_map=name_to_id_map):
                if d.get('id'):
                    emp_ids.add(str(d['id']).strip())

        for f in fee_cuts:
            app_by_id = str(f.get('approved_by') or '').strip()
            if app_by_id:
                emp_ids.add(app_by_id)
            for bd in f.get('doctor_breakdown', []):
                if bd.get('doctor_id'):
                    emp_ids.add(_resolve_doctor_id(bd.get('doctor_id'), name_to_id_map))

        emp_profile_map = _bulk_get_employee_profiles(emp_ids)

        # 6. Group by Doctor ID
        doctors_data = {}  # doctor_id -> { doctor_id, doctor_name, email, patients: [], total_billed, total_requested, total_approved }
        available_doctors_map = {}

        for ip in all_ip_numbers:
            claim = fee_cuts_by_ip.get(ip)
            if not claim or str(claim.get('status') or '').strip().lower() != 'approved':
                continue
            adm = adm_by_ip.get(ip, {})
            bill = billing_by_ip.get(ip, {})

            status = claim.get('status', 'Approved')

            # Date check (DischargeBilling date)
            record_date_raw = claim.get('date') if claim else None
            if not record_date_raw:
                record_date_raw = bill.get('bill_date') or bill.get('created_date') or claim.get('approved_date') or adm.get('admissionDateTime')

            record_dt = normalize_datetime(record_date_raw)

            if from_dt and record_dt and record_dt < from_dt:
                continue
            if to_dt and record_dt and record_dt > to_dt:
                continue

            record_date_formatted = record_dt.strftime("%Y-%m-%d") if record_dt else str(record_date_raw or '')[:10]

            uhid = adm.get('uhid') or bill.get('uhid') or 'N/A'

            patient_name = (
                adm.get('patientName') or
                adm.get('patient_name') or
                bill.get('patient_name') or
                ""
            )
            if not patient_name and uhid and uhid != 'N/A':
                p_obj = db['hospital_patient'].find_one({"uhid": uhid}, {"firstName": 1, "lastName": 1})
                if p_obj:
                    patient_name = f"{p_obj.get('firstName', '')} {p_obj.get('lastName', '')}".strip()

            if not patient_name:
                patient_name = "N/A"

            customer_type = adm.get('customerType') or adm.get('customer_type') or bill.get('customer_type') or 'General'
            company_name = bill.get('company_name') or bill.get('insurance_company') or adm.get('insurance_company') or adm.get('company_name') or ''

            raw_doctors = [d for d in _extract_raw_doctors_from_billing(bill, name_to_id_map=name_to_id_map) if d['fee'] > 0]
            ip_scheds = report_scheds_by_ip.get(ip, [])
            if ip_scheds:
                sched_docs = _extract_doctors_from_surgery_schedules(ip_scheds)
                for sd in sched_docs:
                    sd['id'] = _resolve_doctor_id(sd['id'], name_to_id_map)
                sched_doc_ids = {sd['id'] for sd in sched_docs if sd.get('id')}
                sched_role_by_id = {sd['id']: sd['role'] for sd in sched_docs if sd.get('id')}
                agg_fee = {}
                for d in raw_doctors:
                    if d['id'] in sched_doc_ids:
                        agg_fee[d['id']] = agg_fee.get(d['id'], 0.0) + d['fee']
                raw_doctors = [
                    {"id": did, "role": sched_role_by_id.get(did, "Doctor"), "fee": fee}
                    for did, fee in agg_fee.items()
                ]
            else:
                sur01_docs = _extract_sur01_doctors_from_billing(bill, name_to_id_map=name_to_id_map)
                if sur01_docs:
                    raw_doctors = sur01_docs
            stored_bd = claim.get('doctor_breakdown', []) if claim else []

            stored_map = {}
            stored_by_doc_id = {}
            if isinstance(stored_bd, list):
                for s in stored_bd:
                    d_id = _resolve_doctor_id(s.get('doctor_id', ''), name_to_id_map)
                    r_role = str(s.get('role', '')).strip()
                    if d_id:
                        stored_map[(d_id, r_role)] = s
                        if d_id not in stored_by_doc_id:
                            stored_by_doc_id[d_id] = s

            processed_roles = set()
            processed_ids = set()
            doctors_to_process = []

            for d in raw_doctors:
                doc_id = d['id']
                role = d['role']
                bill_fee = d['fee']
                processed_roles.add((doc_id, role))
                processed_ids.add(doc_id)
                stored_item = stored_map.get((doc_id, role)) or stored_map.get((doc_id, '')) or stored_by_doc_id.get(doc_id)
                req_fee = to_float(stored_item.get('requested_amount')) if (stored_item and stored_item.get('requested_amount') is not None) else 0.0
                app_fee = to_float(stored_item.get('approved_amount')) if (stored_item and stored_item.get('approved_amount') is not None) else 0.0
                doctors_to_process.append({
                    "doctor_id": doc_id,
                    "role": role,
                    "bill_fee": bill_fee,
                    "req_fee": req_fee,
                    "app_fee": app_fee
                })

            if isinstance(stored_bd, list):
                for s in stored_bd:
                    d_id = _resolve_doctor_id(s.get('doctor_id', ''), name_to_id_map)
                    r_role = str(s.get('role', '')).strip()
                    if d_id and (d_id, r_role) not in processed_roles and d_id not in processed_ids:
                        req_fee = to_float(s.get('requested_amount'))
                        app_fee = to_float(s.get('approved_amount'))
                        doctors_to_process.append({
                            "doctor_id": d_id,
                            "role": r_role or "Doctor",
                            "bill_fee": 0.0,
                            "req_fee": req_fee,
                            "app_fee": app_fee
                        })

            approved_by_id = str(claim.get('approved_by') or '').strip() if claim else ''
            approved_by_name = (emp_profile_map.get(approved_by_id, {}).get('name') or '').strip() if approved_by_id else ''

            for d in doctors_to_process:
                doc_id = d['doctor_id']
                role = d['role']
                bill_fee = d['bill_fee']
                req_fee = d['req_fee']
                app_fee = d['app_fee']

                prof = emp_profile_map.get(doc_id, {})
                doc_name = prof.get('name') or f"Doctor #{doc_id}"
                doc_email = prof.get('email', '').strip()

                available_doctors_map[doc_id] = {
                    "doctor_id": doc_id,
                    "doctor_name": doc_name,
                    "email": doc_email
                }

                if doctor_id_filter != 'ALL' and doctor_id_filter != doc_id:
                    continue

                if doc_id not in doctors_data:
                    doctors_data[doc_id] = {
                        "doctor_id": doc_id,
                        "doctor_name": doc_name,
                        "email": doc_email,
                        "total_billed": 0.0,
                        "total_requested": 0.0,
                        "total_approved": 0.0,
                        "patient_count": 0,
                        "patients": []
                    }

                doctors_data[doc_id]["total_billed"] += bill_fee
                doctors_data[doc_id]["total_requested"] += req_fee
                doctors_data[doc_id]["total_approved"] += app_fee
                doctors_data[doc_id]["patients"].append({
                    "date": record_date_formatted,
                    "ip_number": ip,
                    "uhid": uhid,
                    "patient_name": patient_name,
                    "customer_type": customer_type,
                    "company_name": company_name,
                    "role": role,
                    "billed_fee": bill_fee,
                    "requested_amount": req_fee,
                    "approved_amount": app_fee,
                    "status": status,
                    "email": doc_email,
                    "approved_by": approved_by_id or '-',
                    "approved_by_name": approved_by_name or approved_by_id or ""
                })

        # Calculate distinct patient count per doctor and grand total of distinct patients
        all_unique_patients = set()
        for doc_item in doctors_data.values():
            unique_doc_ips = set(p['ip_number'] for p in doc_item['patients'] if p.get('ip_number'))
            doc_item['patient_count'] = len(unique_doc_ips)
            for p in doc_item['patients']:
                if p.get('ip_number'):
                    all_unique_patients.add(p['ip_number'])

        available_doctors = list(available_doctors_map.values())
        available_doctors.sort(key=lambda x: x['doctor_name'])

        doctorwise_list = list(doctors_data.values())
        doctorwise_list.sort(key=lambda x: x['doctor_name'])

        grand_totals = {
            "total_billed": sum(d['total_billed'] for d in doctorwise_list),
            "total_requested": sum(d['total_requested'] for d in doctorwise_list),
            "total_approved": sum(d['total_approved'] for d in doctorwise_list),
            "total_patients": len(all_unique_patients),
            "total_doctors": len(doctorwise_list)
        }

        return Response({
            "success": True,
            "data": {
                "available_doctors": available_doctors,
                "doctorwise_reports": doctorwise_list,
                "grand_totals": grand_totals
            }
        })

    except Exception as e:
        traceback.print_exc()
        return Response({"success": False, "error": str(e)}, status=500)


@api_view(['POST', 'GET'])
@permission_classes([HasRoleAndDataPermission])
def send_monthly_doctor_fee_cut_emails(request):
    """
    Sends HTML Doctor Fee Cut statement emails to individual doctors or custom recipient email.
    Supports:
    - Custom recipient email (custom_email) typed from UI.
    - Specific doctor filtering (doctor_id).
    - Custom date range (from_date, to_date).
    - Manual UI sending with force=True (bypasses duplicate checking).
    """
    try:
        data = request.data if request.method == 'POST' else (request.query_params or request.GET)

        custom_email = (data.get('custom_email') or request.GET.get('custom_email') or '').strip()
        doctor_id_filter = (data.get('doctor_id') or request.GET.get('doctor_id') or 'ALL').strip()
        status_filter = (data.get('status') or request.GET.get('status') or 'Approved').strip()
        force_send = data.get('force') in [True, 'true', '1', 1]

        from_date_str = data.get('from_date') or request.GET.get('from_date')
        to_date_str = data.get('to_date') or request.GET.get('to_date')

        today = timezone.now().date()

        if from_date_str and to_date_str:
            try:
                first_date = datetime.datetime.strptime(str(from_date_str)[:10], "%Y-%m-%d").date()
                last_date = datetime.datetime.strptime(str(to_date_str)[:10], "%Y-%m-%d").date()
                month_name = f"{first_date.strftime('%b %d, %Y')} to {last_date.strftime('%b %d, %Y')}"
            except Exception:
                first_date_current_month = today.replace(day=1)
                last_date = first_date_current_month - datetime.timedelta(days=1)
                first_date = last_date.replace(day=1)
                month_name = last_date.strftime("%B %Y")
        else:
            req_month = data.get('month') or request.GET.get('month')
            req_year = data.get('year') or request.GET.get('year')

            if req_month and req_year:
                m = int(req_month)
                y = int(req_year)
                first_date = datetime.date(y, m, 1)
                if m == 12:
                    next_first = datetime.date(y + 1, 1, 1)
                else:
                    next_first = datetime.date(y, m + 1, 1)
                last_date = next_first - datetime.timedelta(days=1)
            else:
                first_date_current_month = today.replace(day=1)
                last_date = first_date_current_month - datetime.timedelta(days=1)
                first_date = last_date.replace(day=1)

            month_name = last_date.strftime("%B %Y")

        from_dt = datetime.datetime.combine(first_date, datetime.time.min)
        to_dt = datetime.datetime.combine(last_date, datetime.time.max)

        db = get_db()

        fee_cut_query = {"is_active": {"$ne": False}}
        if status_filter and status_filter.upper() != 'ALL':
            fee_cut_query["status"] = status_filter

        fee_cuts = list(db['hospital_doctorfeecuts'].find(fee_cut_query))

        filtered_fee_cuts = []
        emp_ids = set()

        for f in fee_cuts:
            rec_date_raw = f.get('date') or f.get('approved_date') or f.get('created_date')
            rec_dt = normalize_datetime(rec_date_raw)

            if rec_dt and (from_dt <= rec_dt <= to_dt):
                filtered_fee_cuts.append((f, rec_dt))
                for bd in f.get('doctor_breakdown', []):
                    if bd.get('doctor_id'):
                        emp_ids.add(str(bd.get('doctor_id')).strip())

        if not filtered_fee_cuts:
            return Response({
                "success": True,
                "message": f"No fee cut records found for selected criteria ({month_name})",
                "month_name": month_name,
                "sent_count": 0,
                "sent_details": [],
                "failed_details": []
            })

        emp_profiles = _bulk_get_employee_profiles(emp_ids)

        doctor_statements = {}

        billing_docs = list(db['hospital_dischargebilling'].find({"is_cancelled": {"$ne": True}}))
        billing_by_ip = {b.get('ip_number'): b for b in billing_docs if b.get('ip_number')}

        admissions = list(db['hospital_admission'].find({"is_cancelled": {"$ne": True}}))
        adm_by_ip = {a.get('ipNumber'): a for a in admissions if a.get('ipNumber')}

        for claim, rec_dt in filtered_fee_cuts:
            ip = claim.get('ip_number')
            uhid = claim.get('uhid', 'N/A')
            date_str = rec_dt.strftime("%Y-%m-%d")

            bill = billing_by_ip.get(ip, {})
            adm = adm_by_ip.get(ip, {})

            patient_name = adm.get('patientName') or adm.get('patient_name') or bill.get('patient_name') or ""
            if not patient_name and uhid and uhid != 'N/A':
                p_obj = db['hospital_patient'].find_one({"uhid": uhid})
                if p_obj:
                    patient_name = f"{p_obj.get('firstName', '')} {p_obj.get('lastName', '')}".strip()
            if not patient_name:
                patient_name = "N/A"

            for bd in claim.get('doctor_breakdown', []):
                doc_id = str(bd.get('doctor_id', '')).strip()
                if not doc_id:
                    continue

                if doctor_id_filter != 'ALL' and doctor_id_filter != doc_id:
                    continue

                profile = emp_profiles.get(doc_id, {})
                doc_name = profile.get('name') or f"Doctor #{doc_id}"
                doc_email = custom_email or profile.get('email', '').strip()

                req_amt = to_float(bd.get('requested_amount', 0.0))
                app_amt = to_float(bd.get('approved_amount', 0.0))
                role = str(bd.get('role', 'Doctor'))

                if doc_id not in doctor_statements:
                    doctor_statements[doc_id] = {
                        "doctor_id": doc_id,
                        "doctor_name": doc_name,
                        "email": doc_email,
                        "rows": [],
                        "total_requested": 0.0,
                        "total_approved": 0.0
                    }

                doctor_statements[doc_id]["rows"].append({
                    "date": date_str,
                    "patient_name": patient_name,
                    "uhid": uhid,
                    "ip_number": ip,
                    "role": role,
                    "requested_amount": req_amt,
                    "approved_amount": app_amt
                })
                doctor_statements[doc_id]["total_requested"] += req_amt
                doctor_statements[doc_id]["total_approved"] += app_amt

        sent_details = []
        failed_details = []
        skipped_details = []

        acc_email = getattr(settings, 'HMS_ACC_EMAIL', None) or os.getenv('HMS_ACC_EMAIL', 'najmasmrft@gmail.com')
        acc_password = getattr(settings, 'HMS_ACC_EMAIL_PASSWORD', None) or os.getenv('HMS_ACC_EMAIL_PASSWORD', 'zpid kdqk tekw ixjk')

        from django.core.mail import get_connection
        email_connection = get_connection(
            backend=getattr(settings, 'EMAIL_BACKEND', 'django.core.mail.backends.smtp.EmailBackend'),
            host=getattr(settings, 'EMAIL_HOST', os.getenv('EMAIL_HOST', 'smtp.gmail.com')),
            port=int(getattr(settings, 'EMAIL_PORT', os.getenv('EMAIL_PORT', 587))),
            username=acc_email,
            password=acc_password,
            use_tls=getattr(settings, 'EMAIL_USE_TLS', True),
        )
        from_email = acc_email

        for doc_id, stmt in doctor_statements.items():
            doc_name = stmt["doctor_name"]
            to_email = custom_email or stmt["email"]
            rows = stmt["rows"]
            tot_req = stmt["total_requested"]
            tot_app = stmt["total_approved"]

            if not to_email:
                failed_details.append({
                    "doctor_id": doc_id,
                    "doctor_name": doc_name,
                    "reason": "No recipient email address provided or found in profile"
                })
                continue

            # Duplicate Check: Check if statement for this month was already logged in CommunicationLog
            if not force_send:
                already_sent = CommunicationLog.objects.filter(
                    template_name="doctor_fee_cut_monthly_statement",
                    patient_id=str(doc_id),
                    status="Success",
                    details__icontains=month_name
                ).exists()

                if already_sent:
                    skipped_details.append({
                        "doctor_id": doc_id,
                        "doctor_name": doc_name,
                        "email": to_email,
                        "reason": f"Statement email for {month_name} already sent to Dr. {doc_name}"
                    })
                    continue

            subject = f"Doctor Fee Cut Statement - {month_name} ({doc_name})"

            table_rows_html = ""
            for idx, r in enumerate(rows, 1):
                table_rows_html += f"""
                <tr>
                    <td style="padding: 8px; border: 1px solid #cbd5e1; text-align: center;">{idx}</td>
                    <td style="padding: 8px; border: 1px solid #cbd5e1;">{r['date']}</td>
                    <td style="padding: 8px; border: 1px solid #cbd5e1;">
                        <strong>{r['patient_name']}</strong><br>
                        <span style="color: #64748b; font-size: 11px;">IP: {r['ip_number']} | UHID: {r['uhid']}</span>
                    </td>
                    <td style="padding: 8px; border: 1px solid #cbd5e1;">{r['role']}</td>
                    <td style="padding: 8px; border: 1px solid #cbd5e1; text-align: right;">₹ {r['requested_amount']:,.2f}</td>
                    <td style="padding: 8px; border: 1px solid #cbd5e1; text-align: right; font-weight: bold; color: #0284c7;">₹ {r['approved_amount']:,.2f}</td>
                </tr>
                """

            html_content = f"""
            <!DOCTYPE html>
            <html>
            <head>
                <meta charset="utf-8">
                <style>
                    body {{ font-family: 'Segoe UI', Arial, sans-serif; color: #334155; line-height: 1.6; background-color: #f8fafc; margin: 0; padding: 20px; }}
                    .card {{ max-width: 700px; margin: 0 auto; background: #ffffff; border-radius: 8px; box-shadow: 0 4px 6px rgba(0,0,0,0.05); overflow: hidden; border: 1px solid #e2e8f0; }}
                    .header {{ background: linear-gradient(135deg, #0284c7 0%, #0369a1 100%); color: #ffffff; padding: 20px 25px; text-align: center; }}
                    .header h2 {{ margin: 0; font-size: 20px; font-weight: 600; }}
                    .header p {{ margin: 5px 0 0 0; opacity: 0.9; font-size: 13px; }}
                    .body {{ padding: 25px; }}
                    table {{ width: 100%; border-collapse: collapse; margin-top: 15px; font-size: 13px; }}
                    th {{ background-color: #f1f5f9; color: #1e293b; text-align: left; padding: 10px; border: 1px solid #cbd5e1; font-weight: 600; }}
                    .total-row {{ background-color: #f8fafc; font-weight: bold; font-size: 14px; }}
                    .footer {{ background-color: #f1f5f9; padding: 15px 25px; text-align: center; font-size: 12px; color: #64748b; border-top: 1px solid #e2e8f0; }}
                </style>
            </head>
            <body>
                <div class="card">
                    <div class="header">
                        <h2>Shanmuga Hospital - Doctor Fee Cut Statement</h2>
                        <p>Approved Statement for <strong>{month_name}</strong></p>
                    </div>
                    <div class="body">
                        <p>Dear Dr. <strong>{doc_name}</strong>,</p>
                        <p>Please find below your approved Doctor Fee Cut summary for the month of <strong>{month_name}</strong>:</p>
                        
                        <table>
                            <thead>
                                <tr>
                                    <th style="width: 40px; text-align: center;">S.No</th>
                                    <th>Date</th>
                                    <th>Patient Details</th>
                                    <th>Role</th>
                                    <th style="text-align: right;">Requested Amount</th>
                                    <th style="text-align: right;">Approved Amount</th>
                                </tr>
                            </thead>
                            <tbody>
                                {table_rows_html}
                                <tr class="total-row">
                                    <td colspan="4" style="padding: 10px; border: 1px solid #cbd5e1; text-align: right;"><strong>Subtotal (Total Approved Income):</strong></td>
                                    <td style="padding: 10px; border: 1px solid #cbd5e1; text-align: right;">₹ {tot_req:,.2f}</td>
                                    <td style="padding: 10px; border: 1px solid #cbd5e1; text-align: right; color: #0284c7;"><strong>₹ {tot_app:,.2f}</strong></td>
                                </tr>
                            </tbody>
                        </table>

                        <p style="margin-top: 25px; font-size: 13px; color: #475569;">
                            If you have any questions or require further clarification regarding this statement, please contact the Shanmuga Hospital Accounts / Administration department.
                        </p>
                        <p style="font-size: 13px; color: #334155;">
                            Best regards,<br>
                            <strong>Shanmuga Hospital Administration</strong>
                        </p>
                    </div>
                    <div class="footer">
                        <p>This is an automated monthly statement. Please do not reply directly to this email.</p>
                    </div>
                </div>
            </body>
            </html>
            """

            hospital_code = request.headers.get("auth-hospital-code") or request.headers.get("hospital-code") or "SH001"
            branch_code = request.headers.get("Branch-Code") or request.headers.get("branch-code") or "SHB001"
            employee_id = request.headers.get("auth-user-id") or request.headers.get("user-id") or "system"

            try:
                msg = EmailMultiAlternatives(subject, f"Dear Dr. {doc_name},\nYour approved doctor fee cut total for {month_name} is Rs. {tot_app:.2f}.", from_email, [to_email], connection=email_connection)
                msg.attach_alternative(html_content, "text/html")
                msg.send(fail_silently=False)

                sent_details.append({
                    "doctor_id": doc_id,
                    "doctor_name": doc_name,
                    "email": to_email,
                    "total_approved": tot_app,
                    "patient_count": len(rows),
                    "status": "Sent"
                })

                # Store in CommunicationLog
                try:
                    CommunicationLog.objects.create(
                        patient_id=str(doc_id),
                        patient_name=f"Dr. {doc_name}",
                        type="Email",
                        sender=from_email,
                        recipient=to_email,
                        status="Success",
                        details=f"Doctor Fee Cut Statement for {month_name}. Total Approved: ₹{tot_app:,.2f}, Patients: {len(rows)}",
                        template_name="doctor_fee_cut_monthly_statement",
                        created_by=str(employee_id),
                        hospital_code=hospital_code,
                        branch_code=branch_code
                    )
                except Exception as log_err:
                    print(f"[NOTE] CommunicationLog creation error: {log_err}")

            except Exception as mail_err:
                print(f"[ERROR] Email send failed for {to_email}: {mail_err}")
                failed_details.append({
                    "doctor_id": doc_id,
                    "doctor_name": doc_name,
                    "email": to_email,
                    "error": str(mail_err)
                })

                # Store failure in CommunicationLog
                try:
                    CommunicationLog.objects.create(
                        patient_id=str(doc_id),
                        patient_name=f"Dr. {doc_name}",
                        type="Email",
                        sender=from_email,
                        recipient=to_email,
                        status="Failed",
                        details=f"Failed to send email: {str(mail_err)}",
                        template_name="doctor_fee_cut_monthly_statement",
                        created_by=str(employee_id),
                        hospital_code=hospital_code,
                        branch_code=branch_code
                    )
                except Exception as log_err:
                    print(f"[NOTE] CommunicationLog creation error: {log_err}")

        return Response({
            "success": True,
            "message": f"Sent {len(sent_details)} monthly doctor fee cut email(s) for {month_name}",
            "month_name": month_name,
            "sent_count": len(sent_details),
            "failed_count": len(failed_details),
            "sent_details": sent_details,
            "failed_details": failed_details
        })

    except Exception as e:
        traceback.print_exc()
        return Response({"success": False, "error": str(e)}, status=500)