from decimal import Decimal, InvalidOperation
import os
import re
import mimetypes
import gridfs
from bson.objectid import ObjectId
try:
    from bson.decimal128 import Decimal128
except ImportError:
    Decimal128 = None
from pymongo import MongoClient
from rest_framework.response import Response
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from django.http import JsonResponse, FileResponse, HttpResponse
from django.core.serializers.json import DjangoJSONEncoder
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt
from django.db.models import Q
from pyauth.auth import HasRoleAndDataPermission
from ..models import Admission, Room, Patient, InsuranceProvider, RoomBooking, IpAdvance_Refund
from ..serializers import AdmissionSerializer
from .discharge import _resolve_employee_name
from .mongo_utils import resolve_canonical_patient
import traceback
import json
import ast
import time
import pytz
from datetime import datetime, date, time as dt_time, timezone as dt_timezone

IST_TZ = pytz.timezone(getattr(settings, 'TIME_ZONE', 'Asia/Kolkata') or 'Asia/Kolkata')
_ISO_DT_RE = re.compile(r'^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?$')

# ── Doctor Profile Cache (TTL 5 mins) for Ultra-fast Doctor Name Resolution ──
_doc_profile_cache = {"data": None, "timestamp": 0}

def _get_doctor_profile_map():
    now = time.time()
    if _doc_profile_cache["data"] is not None and (now - _doc_profile_cache["timestamp"] < 300):
        return _doc_profile_cache["data"]
    try:
        host = os.getenv("GLOBAL_DB_HOST", "mongodb://localhost:27017")
        client = MongoClient(host, serverSelectionTimeoutMS=4000, connectTimeoutMS=4000, socketTimeoutMS=6000)
        gdb = client["Global"]
        profiles = gdb["backend_diagnostics_profile"].find({}, {"employeeId": 1, "employeeName": 1, "_id": 0})
        doc_map = {}
        for p in profiles:
            eid = str(p.get("employeeId") or "").strip()
            ename = str(p.get("employeeName") or "").strip()
            if eid and ename:
                doc_map[eid] = ename
        client.close()
        _doc_profile_cache["data"] = doc_map
        _doc_profile_cache["timestamp"] = now
        return doc_map
    except Exception as ex:
        print(f"[_get_doctor_profile_map] Error: {ex}")
        if _doc_profile_cache["data"] is not None:
            return _doc_profile_cache["data"]
        return {}


def _resolve_doctor_name(val, doc_map=None):
    """
    Resolve doctor name from employee ID using profile mapping.
    For old data where doctor name was already saved as text, preserves the existing name.
    """
    if not val:
        return ""
    v_str = str(val).strip()
    if not v_str:
        return ""
    if doc_map is None:
        doc_map = _get_doctor_profile_map()
    # 1. Match exact ID in doctor profile map
    if v_str in doc_map:
        return doc_map[v_str]
    # 2. Match without 'DR.' prefix if stored like 'DR.60064'
    cleaned_id = re.sub(r'^(dr[.\s]*)+', '', v_str, flags=re.IGNORECASE).strip()
    if cleaned_id in doc_map:
        return doc_map[cleaned_id]
    if cleaned_id.upper() in doc_map:
        return doc_map[cleaned_id.upper()]

    # 3. Direct lookup in Global database if not found in cached doc_map
    is_id = cleaned_id.isdigit() or (bool(re.match(r'^[A-Za-z]{1,4}\d+$', cleaned_id)) and len(cleaned_id) <= 8)
    if is_id:
        try:
            client, _ = _get_hms_db()
            g_db = client["Global"]
            prof = g_db["backend_diagnostics_profile"].find_one({
                "$or": [
                    {"employeeId": cleaned_id},
                    {"employeeId": cleaned_id.upper()},
                    {"employeeId": {"$regex": f"^{re.escape(cleaned_id)}$", "$options": "i"}},
                    {"employeeId": int(cleaned_id) if cleaned_id.isdigit() else -1}
                ]
            })
            if prof and prof.get("employeeName"):
                ename = str(prof.get("employeeName")).strip()
                if doc_map is not None:
                    doc_map[v_str] = ename
                    doc_map[cleaned_id] = ename
                return ename
        except Exception:
            pass

    # 4. For old data, doctor name is already stored directly as text (e.g. 'DR.SANGEETHA M.D')
    return v_str


def _now_ist():
    """Return current timezone-aware datetime in IST (Asia/Kolkata)."""
    return timezone.localtime(timezone.now(), IST_TZ)


def _now_ist_iso():
    """Return current IST timestamp as an ISO-8601 string with +05:30 offset."""
    return _now_ist().isoformat()


def _to_ist_dt(val):
    """
    Convert a datetime or ISO datetime string (including naive UTC datetimes
    from PyMongo ISODate or naive UTC strings) into an IST-aware datetime.
    """
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        dt = val
    elif isinstance(val, str):
        s = val.strip()
        if not s or not _ISO_DT_RE.match(s):
            return None
        s_norm = s.replace(' ', 'T', 1)
        try:
            dt = datetime.fromisoformat(s_norm.replace('Z', '+00:00'))
        except Exception:
            dt = parse_datetime(s_norm)
            if dt is None:
                return None
    else:
        return None

    if timezone.is_naive(dt):
        dt = dt.replace(tzinfo=dt_timezone.utc)
    return dt.astimezone(IST_TZ)


def _to_ist_iso(val):
    """
    Convert a datetime, date, or ISO datetime string into an IST ISO-8601
    string (+05:30). Plain date values stay 'YYYY-MM-DD'.
    """
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        dt_ist = _to_ist_dt(val)
        return dt_ist.isoformat() if dt_ist else val.isoformat()
    if isinstance(val, date):
        return val.isoformat()
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        dt_ist = _to_ist_dt(s)
        if dt_ist is not None:
            return dt_ist.isoformat()
        return s
    return str(val)


def _normalize_ist_timestamps(obj):
    """Recursively convert datetime values and ISO datetime strings in nested dicts/lists to IST."""
    if obj is None:
        return None
    if isinstance(obj, datetime):
        return _to_ist_iso(obj)
    if isinstance(obj, date):
        return obj.isoformat()
    if isinstance(obj, str):
        return _to_ist_iso(obj) if _ISO_DT_RE.match(obj.strip()) else obj
    if isinstance(obj, dict):
        return {str(k): _normalize_ist_timestamps(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_normalize_ist_timestamps(v) for v in obj]
    if hasattr(obj, '__class__') and obj.__class__.__name__ == 'ObjectId':
        return str(obj)
    if hasattr(obj, '__class__') and obj.__class__.__name__ in ('Decimal', 'Decimal128'):
        try:
            return float(obj.to_decimal()) if hasattr(obj, 'to_decimal') else float(obj)
        except Exception:
            return float(str(obj))
    return obj


def make_json_serializable(obj):
    if obj is None:
        return None
    if isinstance(obj, datetime):
        return _to_ist_iso(obj)
    if isinstance(obj, date):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {str(k): make_json_serializable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [make_json_serializable(v) for v in obj]
    if hasattr(obj, '__class__') and obj.__class__.__name__ == 'ObjectId':
        return str(obj)
    if hasattr(obj, '__class__') and obj.__class__.__name__ in ('Decimal', 'Decimal128'):
        try:
            return float(obj.to_decimal()) if hasattr(obj, 'to_decimal') else float(obj)
        except Exception:
            return float(str(obj))
    return obj


class MongoDjangoJSONEncoder(DjangoJSONEncoder):
    """DjangoJSONEncoder extended with BSON ObjectId and Decimal128 handling."""
    def default(self, obj):
        if hasattr(obj, '__class__') and obj.__class__.__name__ == 'Decimal128':
            try:
                return float(obj.to_decimal()) if hasattr(obj, 'to_decimal') else float(obj)
            except Exception:
                return float(str(obj))
        if hasattr(obj, '__class__') and obj.__class__.__name__ == 'ObjectId':
            return str(obj)
        if hasattr(obj, '__class__') and obj.__class__.__name__ == 'Decimal':
            return float(obj)
        return super().default(obj)


# ─────────────────────────────────────────────────────────────────────────────
# Database connection helper
# ─────────────────────────────────────────────────────────────────────────────
def _get_hms_db():
    client = MongoClient(os.getenv('GLOBAL_DB_HOST'))
    hms_db = client[os.getenv("HMS_DB_NAME", "HMS")]
    return client, hms_db


_admission_indexes_ensured = False

def ensure_admission_indexes():
    """Ensures high-performance indexes across admission, advances, refunds, and room shifting collections."""
    global _admission_indexes_ensured
    if _admission_indexes_ensured:
        return
    client = None
    try:
        client, db = _get_hms_db()
        def _idx(coll, keys):
            try:
                db[coll].create_index(keys, background=True)
            except Exception:
                pass

        # ── hospital_admission ──
        _idx("hospital_admission", [("hospital_code", 1), ("branch_code", 1), ("is_admitted", 1), ("is_discharged", 1), ("admissionDateTime", 1)])
        _idx("hospital_admission", [("hospital_code", 1), ("branch_code", 1), ("is_admitted", 1), ("is_discharged", 1), ("admissionDateTime", -1)])
        _idx("hospital_admission", [("is_admitted", 1), ("is_discharged", 1), ("is_cancelled", 1), ("admissionDateTime", -1)])
        _idx("hospital_admission", [("is_admitted", 1), ("is_discharged", 1), ("is_cancelled", 1), ("admissionDateTime", 1)])
        _idx("hospital_admission", [("uhid", 1), ("is_admitted", 1), ("is_cancelled", 1), ("admissionDateTime", -1)])
        _idx("hospital_admission", [("ipNumber", 1), ("is_cancelled", 1)])
        _idx("hospital_admission", [("outlet_code", 1), ("is_admitted", 1), ("admissionDateTime", -1)])
        _idx("hospital_admission", [("admittingDoctor", 1), ("admissionDateTime", -1)])
        _idx("hospital_admission", [("customer_type", 1), ("admissionDateTime", -1)])
        _idx("hospital_admission", [("customerType", 1), ("admissionDateTime", -1)])

        # IP Advance embedded lookups
        _idx("hospital_admission", [("advance_payments.bill_no", 1)])
        _idx("hospital_admission", [("advance_payments.bill_number", 1)])
        _idx("hospital_admission", [("advance_payments.date", -1)])
        _idx("hospital_admission", [("advance_payments.bill_date", -1)])
        _idx("hospital_admission", [("advance_payments.created_date", -1)])
        _idx("hospital_admission", [("advance_payments.outlet_code", 1)])
        _idx("hospital_admission", [("advance_payments.is_advanceActive", 1)])
        _idx("hospital_admission", [("advance_payments.refund_details.refund_bill_no", 1)])
        _idx("hospital_admission", [("is_cancelled", 1), ("advance_payments.date", -1)])

        # Room shifting & bed occupancy lookups
        _idx("hospital_admission", [("roomShitingDetails.is_roomActive", 1), ("roomShitingDetails.newRoomNo", 1), ("roomShitingDetails.newBedNo", 1)])
        _idx("hospital_admission", [("roomShitingDetails.is_roomCleaned", 1), ("lastmodified_date", -1)])
        _idx("hospital_admission", [("room_details.is_roomCleaned", 1), ("lastmodified_date", -1)])
        _idx("hospital_admission", [("room_details.is_roomActive", 1), ("room_details.roomNo", 1), ("room_details.bedNo", 1)])
        _idx("hospital_admission", [("roomShitingDetails.shiftingDateTime", -1)])

        # ── hospital_ipadvance_refund ──
        _idx("hospital_ipadvance_refund", [("refund_date", -1)])
        _idx("hospital_ipadvance_refund", [("ip_number", 1), ("refund_date", -1)])
        _idx("hospital_ipadvance_refund", [("uhid", 1), ("refund_date", -1)])
        _idx("hospital_ipadvance_refund", [("refund_bill_no", 1)])
        _idx("hospital_ipadvance_refund", [("bill_no", 1)])
        _idx("hospital_ipadvance_refund", [("advance_bill_no", 1)])
        _idx("hospital_ipadvance_refund", [("hospital_code", 1), ("branch_code", 1), ("refund_date", -1)])
        _idx("hospital_ipadvance_refund", [("status", 1), ("refund_date", -1)])
        _idx("hospital_ipadvance_refund", [("created_date", -1)])

        # ── hospital_patient ──
        _idx("hospital_patient", [("uhid", 1)])
        _idx("hospital_patient", [("mobile", 1)])
        _idx("hospital_patient", [("phone_number", 1)])
        _idx("hospital_patient", [("patient_name", 1)])

        _admission_indexes_ensured = True
    except Exception:
        pass
    finally:
        if client:
            client.close()


# ─────────────────────────────────────────────────────────────────────────────
# GridFS MLC Document Helpers & Endpoint
# ─────────────────────────────────────────────────────────────────────────────
def _upload_to_gridfs(file_obj):
    """Uploads a file object to MongoDB GridFS in 'HMS' database and returns str(file_id)"""
    client, hms_db = _get_hms_db()
    try:
        fs = gridfs.GridFS(hms_db)
        safe_name = re.sub(r'[^a-zA-Z0-9_\.\-]', '_', getattr(file_obj, 'name', 'mlc_doc'))
        content_type = getattr(file_obj, 'content_type', None) or mimetypes.guess_type(safe_name)[0] or 'application/octet-stream'
        file_id = fs.put(file_obj, filename=safe_name, content_type=content_type)
        return str(file_id)
    finally:
        if client:
            client.close()


@api_view(['GET'])
@permission_classes([AllowAny])
def get_mlc_doc(request, filename):
    """Serves MLC Document directly from MongoDB GridFS, with local fallback for legacy records"""
    client, hms_db = _get_hms_db()
    try:
        raw_id = str(filename or "").replace("mlc_docs/", "").replace("mlc_docs\\", "").strip()
        fs = gridfs.GridFS(hms_db)

        grid_file = None
        # 1. Try GridFS ObjectId lookup
        try:
            if ObjectId.is_valid(raw_id):
                grid_file = fs.get(ObjectId(raw_id))
        except Exception:
            grid_file = None

        # 2. Try GridFS filename lookup
        if not grid_file:
            grid_file = fs.find_one({"filename": raw_id})

        if grid_file:
            c_type = getattr(grid_file, 'content_type', None) or mimetypes.guess_type(grid_file.filename)[0] or 'application/octet-stream'
            response = HttpResponse(grid_file.read(), content_type=c_type)
            response["Content-Disposition"] = f'inline; filename="{grid_file.filename}"'
            return response

        # 3. Fallback to local file if it was previously saved on disk
        file_path = os.path.join(settings.BASE_DIR, "mlc_docs", raw_id)
        if not os.path.exists(file_path):
            file_path = os.path.join(settings.BASE_DIR, filename)
        if os.path.exists(file_path) and os.path.isfile(file_path):
            mime_type, _ = mimetypes.guess_type(file_path)
            mime_type = mime_type or 'application/octet-stream'
            response = FileResponse(open(file_path, 'rb'), content_type=mime_type)
            response["Content-Disposition"] = f'inline; filename="{os.path.basename(file_path)}"'
            return response

        return JsonResponse({"error": "File not found"}, status=404)
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)
    finally:
        if client:
            client.close()


# ─────────────────────────────────────────────────────────────────────────────
# Safe JSON field parser
# ─────────────────────────────────────────────────────────────────────────────
def parse_json_field(value):
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return []
        try:
            return json.loads(value)
        except Exception:
            try:
                return ast.literal_eval(value)
            except Exception:
                return []
    return value if isinstance(value, list) else []


def _safe_list(value):
    result = parse_json_field(value)
    clean = result if isinstance(result, list) else []
    return make_json_serializable(clean)


def _normalize_age_type(val):
    if not val:
        return "Y"
    v = str(val).strip().upper()
    if v.startswith("Y"):
        return "Y"
    elif v.startswith("M"):
        return "M"
    elif v.startswith("D"):
        return "D"
    return "Y"


# ─────────────────────────────────────────────────────────────────────────────
# Age from DOB helper
# Returns (age_number, age_type) e.g. (25, "Y") or (6, "M") or (15, "D")
# ─────────────────────────────────────────────────────────────────────────────
def _calc_age_and_type_from_dob(dob_value):
    """
    Accepts a date, datetime, or ISO string.
    Calculates age and unit: Y for years, M for months, D for days.
    Returns: (age_number, age_type) e.g. (25, "Y"), (6, "M"), (15, "D")
    """
    if not dob_value:
        return None, ""
    try:
        if isinstance(dob_value, datetime):
            dob = dob_value.date()
        elif isinstance(dob_value, date):
            dob = dob_value
        elif isinstance(dob_value, str):
            dob_value = dob_value.strip()
            if not dob_value:
                return None, ""
            if "T" in dob_value:
                dob = parse_datetime(dob_value)
                if dob:
                    dob = dob.date()
                else:
                    return None, ""
            else:
                for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
                    try:
                        dob = datetime.strptime(dob_value, fmt).date()
                        break
                    except ValueError:
                        continue
                else:
                    return None, ""
        else:
            return None, ""

        today = date.today()
        years  = today.year  - dob.year
        months = today.month - dob.month
        days   = today.day   - dob.day

        if days < 0:
            months -= 1
            days += 30  # approximate
        if months < 0:
            years  -= 1
            months += 12

        if years >= 1:
            return years, "Y"
        elif months >= 1:
            return months, "M"
        else:
            return max(0, days), "D"
    except Exception:
        return None, ""


def _calc_age_from_dob(dob_value):
    """
    Accepts a date, datetime, or ISO string.
    Returns a formatted age string like "25 Years" or "6 Months" or "15 Days".
    """
    num, unit = _calc_age_and_type_from_dob(dob_value)
    if num is not None and unit:
        return f"{num} {unit}"
    return None


# ─────────────────────────────────────────────────────────────────────────────
# _sync_to_mongo
# ─────────────────────────────────────────────────────────────────────────────
def _sync_to_mongo(ip, room_details=None, shifting_details=None, advance_payments=None, extra_fields=None):
    client, hms_db = _get_hms_db()
    try:
        update_doc = {}
        if room_details is not None:
            rd = room_details if isinstance(room_details, list) else _safe_list(room_details)
            if isinstance(rd, str):
                rd = _safe_list(rd)
            update_doc["room_details"] = make_json_serializable(rd) if isinstance(rd, list) else []

        if shifting_details is not None:
            sd = shifting_details if isinstance(shifting_details, list) else _safe_list(shifting_details)
            if isinstance(sd, str):
                sd = _safe_list(sd)
            update_doc["roomShitingDetails"] = make_json_serializable(sd) if isinstance(sd, list) else []

        if advance_payments is not None:
            ap = advance_payments if isinstance(advance_payments, list) else _safe_list(advance_payments)
            if isinstance(ap, str):
                ap = _safe_list(ap)
            update_doc["advance_payments"] = make_json_serializable(ap) if isinstance(ap, list) else []

        if extra_fields and isinstance(extra_fields, dict):
            update_doc.update(extra_fields)

        # Unset legacy single-edit fields from MongoDB document
        unset_doc = {}
        for legacy_f in ["is_edited", "edited_by", "edited_Reason"]:
            if legacy_f in update_doc:
                del update_doc[legacy_f]
            unset_doc[legacy_f] = ""

        mongo_update = {"$set": update_doc}
        if unset_doc:
            mongo_update["$unset"] = unset_doc

        hms_db["hospital_admission"].update_one(
            {"ipNumber": str(ip)},
            mongo_update
        )
    except Exception as ex:
        print(f"[_sync_to_mongo] Failed for {ip}: {ex}")
    finally:
        if client:
            client.close()


def _sync_advance_to_mongo(ip, payments_list, employee_id=None, admission_id=None):
    client, hms_db = _get_hms_db()
    try:
        clean_ap = payments_list if isinstance(payments_list, list) else _safe_list(payments_list)
        if isinstance(clean_ap, str):
            clean_ap = _safe_list(clean_ap)
        clean_ap = make_json_serializable(clean_ap)
        if not isinstance(clean_ap, list):
            clean_ap = []

        up_doc = {"advance_payments": clean_ap}
        if employee_id:
            up_doc["lastmodified_by"] = employee_id
            up_doc["lastmodified_date"] = timezone.now()

        res = None
        if admission_id:
            try:
                from bson import ObjectId
                if ObjectId.is_valid(str(admission_id)):
                    res = hms_db["hospital_admission"].update_one(
                        {"_id": ObjectId(str(admission_id))},
                        {"$set": up_doc}
                    )
            except Exception:
                pass

        if not res or res.matched_count == 0:
            res = hms_db["hospital_admission"].update_one(
                {"ipNumber": str(ip), "is_admitted": True},
                {"$set": up_doc}
            )

        if not res or res.matched_count == 0:
            hms_db["hospital_admission"].update_one(
                {"ipNumber": str(ip)},
                {"$set": up_doc}
            )
    except Exception as ex:
        print(f"[_sync_advance_to_mongo] Failed for {ip}: {ex}")
    finally:
        if client:
            client.close()


def _save_admission(adm, room_details, shifting_details, advance_payments, extra_fields=None):
    rd  = room_details       if isinstance(room_details,       list) else _safe_list(room_details)
    sd  = shifting_details   if isinstance(shifting_details,   list) else _safe_list(shifting_details)
    ap  = advance_payments   if isinstance(advance_payments,   list) else _safe_list(advance_payments)
    eh  = _safe_list(getattr(adm, "edit_history", []))
    wsh = _safe_list(getattr(adm, "ward_status_history", []))

    if isinstance(rd, str): rd = _safe_list(rd)
    if isinstance(sd, str): sd = _safe_list(sd)
    if isinstance(ap, str): ap = _safe_list(ap)
    if isinstance(eh, str): eh = _safe_list(eh)
    if isinstance(wsh, str): wsh = _safe_list(wsh)

    rd  = make_json_serializable(rd)  if isinstance(rd, list)  else []
    sd  = make_json_serializable(sd)  if isinstance(sd, list)  else []
    ap  = make_json_serializable(ap)  if isinstance(ap, list)  else []
    eh  = make_json_serializable(eh)  if isinstance(eh, list)  else []
    wsh = make_json_serializable(wsh) if isinstance(wsh, list) else []

    adm.room_details        = rd
    adm.roomShitingDetails  = sd
    adm.advance_payments    = ap
    adm.edit_history        = eh
    adm.ward_status_history = wsh

    adm.save()
    sync_extra = {
        "customer_type":      getattr(adm, "customer_type", "General") or "General",
        "company_code":       getattr(adm, "company_code", "") or "",
        "insurance_company":  getattr(adm, "insurance_company", "") or "",
        "age":                getattr(adm, "age", None),
        "age_type":           getattr(adm, "age_type", "") or "Y",
        "mlc_type":           getattr(adm, "mlc_type", "") or "",
        "mlc_doc":            getattr(adm, "mlc_doc", "") or "",
        "mlc_remarks":        getattr(adm, "mlc_remarks", "") or "",
        "attender_name":         getattr(adm, "attender_name", "") or "",
        "attender_relationship": getattr(adm, "attender_relationship", "") or "",
        "attender_phone":        getattr(adm, "attender_phone", "") or "",
        "is_high_risk":       bool(getattr(adm, "is_high_risk", False)),
        "high_risk_reason":   getattr(adm, "high_risk_reason", None),
        "high_risk_date":     getattr(adm, "high_risk_date", None).isoformat() if hasattr(getattr(adm, "high_risk_date", None), "isoformat") else (str(getattr(adm, "high_risk_date", "")) if getattr(adm, "high_risk_date", None) else None),
        "edit_history":       eh,
        "is_cancelled":       getattr(adm, "is_cancelled", False),
        "cancelled_by":       getattr(adm, "cancelled_by", None),
        "cancelled_Reason":   getattr(adm, "cancelled_Reason", None),
        "is_day_care":          bool(getattr(adm, "is_day_care", False)),
        "ward_status":          getattr(adm, "ward_status", None),
        "ward_status_history":  wsh,
    }
    if extra_fields and isinstance(extra_fields, dict):
        sync_extra.update(extra_fields)
    _sync_to_mongo(adm.ipNumber, rd, sd, ap, sync_extra)


def _normalize_guardian_type(g_type, pt_dict=None, adm_dict=None):
    t = str(g_type or "").strip().lower()
    if t in ("w/o", "wife of", "wife"):
        return "W/o"
    if t in ("s/o", "son of", "son"):
        return "S/o"
    if t in ("d/o", "daughter of", "daughter"):
        return "D/o"
    if t in ("f/o", "father of", "father"):
        return "F/o"
    if t in ("h/o", "husband of", "husband", "spouse"):
        return "H/o"
    if t in ("m/o", "mother of", "mother"):
        return "M/o"
    if t in ("c/o", "care of"):
        return "C/o"

    pt = pt_dict or {}
    adm = adm_dict or {}
    gen = str(pt.get("gender") or adm.get("gender") or "").strip().lower()
    sal = str(pt.get("salutation") or adm.get("salutation") or "").strip().lower()
    mar = str(pt.get("marital_status") or "").strip().lower()
    pat_name = str(pt.get("firstName") or adm.get("patient_name") or "").strip().lower()
    try:
        age_val = float(pt.get("age") or adm.get("age") or 0)
    except (ValueError, TypeError):
        age_val = 0

    if gen.startswith("f"):
        if "mrs" in sal or pat_name.startswith("mrs.") or "married" in mar or age_val >= 21:
            return "W/o"
        if "ms" in sal or "miss" in sal or (0 < age_val < 21):
            return "D/o"
        return "W/o"
    elif gen.startswith("m"):
        return "S/o"
    else:
        if "mrs" in sal or pat_name.startswith("mrs."):
            return "W/o"
        if "mr" in sal or pat_name.startswith("mr."):
            return "S/o"
        return "W/o"


# ─────────────────────────────────────────────────────────────────────────────
# High-Performance Batch Patient & Insurance Enrichment
# ─────────────────────────────────────────────────────────────────────────────
def _enrich_admissions_batch(adm_list, hospital_code=None):
    """Enriches a list of admission dicts with Patient and Insurance details in batch"""
    if not adm_list:
        return adm_list
    
    uhids = list(filter(None, {str(d.get("uhid") or "").strip() for d in adm_list}))
    patient_map = {}
    if uhids:
        client, hms_db = _get_hms_db()
        try:
            pt_query = {"uhid": {"$in": uhids}}
            if hospital_code and hospital_code != "system":
                pt_query["hospital_code"] = hospital_code
            
            pt_cursor = hms_db["hospital_patient"].find(pt_query)
            for pt in pt_cursor:
                u_key = str(pt.get("uhid") or "").strip()
                if u_key:
                    patient_map[u_key] = pt

            # Extract company codes for insurance provider lookup strictly from admission records
            company_codes = set()
            for d in adm_list:
                c_t = str(d.get("customer_type") or d.get("customerType") or "").strip().upper()
                if c_t == "INSURANCE":
                    c = str(d.get("company_code") or "").strip()
                    if c:
                        company_codes.add(c)

            ins_map = {}
            if company_codes:
                ins_cursor = hms_db["hospital_insuranceprovider"].find({"company_code": {"$in": list(company_codes)}})
                for ins in ins_cursor:
                    c_code = str(ins.get("company_code") or "").strip()
                    if c_code:
                        ins_map[c_code] = ins.get("company_name", "") or c_code
        except Exception as ex:
            print(f"[_enrich_admissions_batch] Error during batch lookup: {ex}")
        finally:
            if client:
                client.close()

    doc_map = _get_doctor_profile_map()

    for adm_data in adm_list:
        # ── 1. Doctor Name Resolution (Match ID from profile, or keep existing name for old data) ──
        raw_admitting = str(adm_data.get("admittingDoctor") or "").strip()
        admitting_name = str(adm_data.get("admittingDoctorName") or "").strip()
        is_adm_id = admitting_name.isdigit() or bool(re.match(r'^[A-Za-z]{1,4}\d+$', re.sub(r'^(dr[.\s]*)+', '', admitting_name, flags=re.IGNORECASE).strip()))
        if is_adm_id or not admitting_name:
            resolved_admitting = _resolve_doctor_name(admitting_name or raw_admitting, doc_map)
        else:
            resolved_admitting = admitting_name

        raw_consulting = str(adm_data.get("consultingDoctor") or "").strip()
        consulting_name = str(adm_data.get("consultingDoctorName") or "").strip()
        is_con_id = consulting_name.isdigit() or bool(re.match(r'^[A-Za-z]{1,4}\d+$', re.sub(r'^(dr[.\s]*)+', '', consulting_name, flags=re.IGNORECASE).strip()))
        if is_con_id or not consulting_name:
            resolved_consulting = _resolve_doctor_name(consulting_name or raw_consulting, doc_map)
        else:
            resolved_consulting = consulting_name

        adm_data["admittingDoctor"]     = resolved_admitting
        adm_data["admittingDoctorName"] = resolved_admitting
        adm_data["admittingDoctorId"]   = raw_admitting

        adm_data["consultingDoctor"]     = resolved_consulting
        adm_data["consultingDoctorName"] = resolved_consulting
        adm_data["consultingDoctorId"]   = raw_consulting

        uhid = str(adm_data.get("uhid") or "").strip()
        pt = patient_map.get(uhid)
        if not pt:
            continue
        
        # Customer type and insurance MUST strictly originate from the admission collection, NEVER from registration (patient_map)
        c_type = str(adm_data.get("customer_type") or adm_data.get("customerType") or "GENERAL").strip().upper()
        if not c_type:
            c_type = "GENERAL"
        adm_data["customerType"]  = c_type
        adm_data["customer_type"] = c_type

        if c_type == "INSURANCE":
            company_code = str(adm_data.get("company_code") or "").strip()
            ins_name = str(adm_data.get("insurance_company") or adm_data.get("insuranceCompanyName") or "").strip()
            if not ins_name and company_code:
                ins_name = ins_map.get(company_code, company_code)
            adm_data["insuranceCompanyName"] = ins_name
            adm_data["insurance_company"]    = ins_name
            adm_data["company_code"]         = company_code
        else:
            adm_data["insuranceCompanyName"] = ""
            adm_data["insurance_company"]    = ""
            adm_data["company_code"]         = ""

        dob = pt.get("dob") or pt.get("dateOfBirth")
        calc_num, calc_unit = _calc_age_and_type_from_dob(dob)

        adm_data["salutation"]           = pt.get("salutation") or ""
        adm_data["firstName"]            = pt.get("firstName") or ""
        adm_data["middleName"]           = pt.get("middleName") or ""
        adm_data["lastName"]             = pt.get("lastName") or ""
        adm_data["dob"]                  = str(dob or "")
        # Preserve the age stored at the time of admission; fallback to calc_num / pt.age only if missing
        if adm_data.get("age") is None or adm_data.get("age") == "":
            if calc_num is not None:
                adm_data["age"]          = calc_num
                adm_data["age_type"]     = _normalize_age_type(calc_unit or "Y")
            else:
                adm_data["age"]          = pt.get("age")
                adm_data["age_type"]     = _normalize_age_type(pt.get("age_type") or "Y")
        else:
            adm_data["age_type"]         = _normalize_age_type(adm_data.get("age_type") or "Y")
        adm_data["gender"]               = pt.get("gender") or ""
        adm_data["mobilePhone"]          = pt.get("mobilePhone") or ""
        adm_data["permanent_address"]    = pt.get("permanent_address") or pt.get("permanentAddress") or ""
        adm_data["area"]                 = pt.get("area") or ""
        adm_data["zipcode"]              = pt.get("zipcode") or ""
        adm_data["city"]                 = pt.get("city") or ""
        adm_data["state"]                = pt.get("state") or ""
        adm_data["spouseName"]           = pt.get("spouseName") or pt.get("spouse_name") or ""
        adm_data["fatherName"]           = pt.get("fatherName") or pt.get("father_name") or ""
        adm_data["guardian_name"]        = pt.get("guardian_name") or pt.get("guardianName") or ""
        raw_gt                           = pt.get("guardian_type") or pt.get("guardianType") or ""
        adm_data["guardian_type"]        = _normalize_guardian_type(raw_gt, pt_dict=pt, adm_dict=adm_data)
        adm_data["salutation"]           = pt.get("salutation") or adm_data.get("salutation") or ""
        adm_data["marital_status"]       = pt.get("marital_status") or ""
        adm_data["relationship"]         = pt.get("relationship") or adm_data.get("attender_relationship") or ""
        adm_data["aadhaar"]              = pt.get("aadhaar") or pt.get("aadhaar_number") or pt.get("aadhar") or pt.get("national_id") or ""

    return adm_list


def _enrich_with_patient(adm_data, hospital_code):
    """Single admission enrichment helper"""
    _enrich_admissions_batch([adm_data], hospital_code)
    return adm_data


def _get_current_room(adm):
    details = _safe_list(adm.room_details if hasattr(adm, 'room_details') else adm.get("room_details", []))
    for r in reversed(details):
        if isinstance(r, dict) and r.get("is_roomActive"):
            return r
    return details[0] if details else {}


# ─────────────────────────────────────────────────────────────────────────────
# Next IP Generator & Helper
# ─────────────────────────────────────────────────────────────────────────────
def _compute_next_ip_number(hms_db=None, is_daycare=False):
    """
    Computes the next sequential IP number (e.g. S026/000001 or SD26/000001 for daycare/chemo/dialysis)
    for the current financial year using the centralized atomic MongoDB counter service.
    """
    from ..counter_service import get_next_admission_ip
    return get_next_admission_ip(db_instance=hms_db, is_daycare=is_daycare)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def get_next_ip_number(request):
    try:
        from ..counter_service import peek_next_admission_ip
        client, hms_db = _get_hms_db()
        try:
            room_val = request.GET.get("roomNo") or request.GET.get("room_no") or request.GET.get("room") or ""
            is_daycare = _is_auto_cleaned_room(room_val)
            # Read-only preview: do NOT increment the counter when opening the form
            next_ip = peek_next_admission_ip(db_instance=hms_db, is_daycare=is_daycare)
        finally:
            if client:
                client.close()

        return JsonResponse({
            "success": True,
            "next_ipNumber": next_ip,
            "ipNumber": next_ip,
        })
    except Exception as e:
        traceback.print_exc()
        return JsonResponse({"success": False, "error": str(e)}, status=500)



# ─────────────────────────────────────────────────────────────────────────────
# ROOM NUMBER NORMALIZATION HELPERS
# ─────────────────────────────────────────────────────────────────────────────
def _is_auto_cleaned_room(room_no):
    rn = re.sub(r'[\s\-_]+', '', str(room_no or '')).upper()
    return rn == "DLS" or any(k in rn for k in ("CHEMO", "DAYCARE", "DIALYSIS", "DYLS"))


def _clean_room_str(s):
    return re.sub(r'[\s\-_]+', '', str(s or '')).upper()

def _extract_digits_str(s):
    m = re.search(r'(\d{2,4})', str(s or ''))
    return m.group(1) if m else re.sub(r'\D+', '', str(s or ''))

def _build_room_resolver(rooms_list):
    exact_map = {}
    clean_map = {}
    digit_map = {}
    aliases = {
        "DAYCAR": "DAYCARE",
        "DAYCARE": "DAYCARE",
        "DLS": "DIALYSIS",
        "DIALYSIS": "DIALYSIS",
        "DYLS132": "DYLS-132",
        "CHEMO": "CHEMO",
        "MICU": "MICU",
        "NICU": "NICU",
        "SICU": "SICU",
        "POW": "POW",
    }
    for r in rooms_list:
        rn = str(r.get("room_number") or "").strip()
        if not rn:
            continue
        exact_map[rn] = rn
        ck = _clean_room_str(rn)
        clean_map[ck] = rn
        
        # Prefix stripped (e.g. 'TS-507' -> '507', 'SR-509' -> '509')
        ps = re.sub(r'^(TS|SR|RM|ROOM|BED|W|WD|SUT|MICU|SICU|NICU|3S|QS|KS|PS)[\s\-_]*', '', rn, flags=re.IGNORECASE).strip()
        if ps:
            clean_map[_clean_room_str(ps)] = rn
            
        d = _extract_digits_str(rn)
        if d and d not in digit_map:
            digit_map[d] = rn

    def resolver(val):
        if not val:
            return ""
        s = str(val).strip()
        if s in exact_map:
            return exact_map[s]
        ck = _clean_room_str(s)
        if ck in clean_map:
            return clean_map[ck]
        if ck in aliases and aliases[ck] in clean_map:
            return clean_map[aliases[ck]]
        d = _extract_digits_str(s)
        if d and d in digit_map:
            return digit_map[d]
        return s

    return resolver


# ─────────────────────────────────────────────────────────────────────────────
# GET /admission-room-search/
# ─────────────────────────────────────────────────────────────────────────────
@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def search_rooms(request):
    ensure_admission_indexes()
    try:
        hospital_code = (request.data.get("auth-hospital-code") or request.headers.get("auth-hospital-code") or "system")
        result        = []
        
        client, hms_db = _get_hms_db()
        try:
            # Query ONLY active / occupied / recently discharged uncleaned admissions
            recent_dt = timezone.now() - timezone.timedelta(days=7)
            adm_query = {
                "$or": [
                    {"is_admitted": True, "is_discharged": False, "is_cancelled": {"$ne": True}},
                    {"is_discharged": True, "lastmodified_date": {"$gte": recent_dt}, "room_details.is_roomCleaned": False},
                    {"is_discharged": True, "lastmodified_date": {"$gte": recent_dt}, "roomShitingDetails.is_roomCleaned": False}
                ]
            }
            if hospital_code and hospital_code != "system":
                adm_query["hospital_code"] = hospital_code

            active_admissions = list(hms_db["hospital_admission"].find(adm_query))
            
            # Extract UHIDs
            uhids = list(filter(None, {str(a.get("uhid") or "").strip() for a in active_admissions}))
            patient_map = {}
            if uhids:
                pt_cursor = hms_db["hospital_patient"].find({"uhid": {"$in": uhids}})
                for patient in pt_cursor:
                    key = str(patient.get("uhid") or "").strip()
                    if not key:
                        continue
                    dob = patient.get("dob") or patient.get("dateOfBirth")
                    calc_num, calc_unit = _calc_age_and_type_from_dob(dob)
                    pname = " ".join(filter(None, [
                        str(patient.get("salutation") or "").strip(),
                        str(patient.get("firstName") or "").strip(),
                        str(patient.get("middleName") or "").strip(),
                        str(patient.get("lastName") or "").strip()
                    ])).strip()
                    if not pname:
                        pname = f"{patient.get('firstName') or ''} {patient.get('lastName') or ''}".strip()

                    patient_map[key] = {
                        "uhid":                 key,
                        "patientname":          pname,
                        "name":                 pname,
                        "salutation":           str(patient.get("salutation") or ""),
                        "firstName":            str(patient.get("firstName") or ""),
                        "middleName":           str(patient.get("middleName") or ""),
                        "lastName":             str(patient.get("lastName") or ""),
                        "dob":                  str(dob or ""),
                        "age":                  calc_num if calc_num is not None else patient.get("age"),
                        "age_type":             calc_unit or str(patient.get("age_type") or "Years"),
                        "gender":               str(patient.get("gender") or ""),
                        "mobilePhone":          str(patient.get("mobilePhone") or ""),
                        "permanent_address":    str(patient.get("permanent_address") or ""),
                        "area":                 str(patient.get("area") or ""),
                        "zipcode":              str(patient.get("zipcode") or ""),
                        "city":                 str(patient.get("city") or ""),
                        "state":                str(patient.get("state") or ""),
                        "customerType":         str(patient.get("customer_type") or patient.get("customerType") or "General"),
                        "insuranceCompanyName": "",
                        "company_code":         str(patient.get("company_code") or ""),
                    }

            # Resolve Doctor map
            doctor_map = {}
            try:
                doc_query = {}
                if hospital_code and hospital_code != "system":
                    doc_query["hospital_code"] = hospital_code
                for d in hms_db["hospital_employee"].find(doc_query, {"employeeId": 1, "employeeName": 1}):
                    emp_id = str(d.get("employeeId") or "").strip()
                    emp_name = str(d.get("employeeName") or "").strip()
                    if emp_id and emp_name:
                        doctor_map[emp_id] = emp_name
            except Exception:
                pass

            # Fetch rooms
            room_query = {}
            if hospital_code and hospital_code != "system":
                room_query["hospital_code"] = hospital_code
            all_rooms = list(hms_db["hospital_room"].find(room_query))
            room_resolver = _build_room_resolver(all_rooms)

            # Fetch active bookings
            booking_map = {}
            try:
                booking_query = {"is_booked": True, "room_shifted": {"$ne": True}}
                if hospital_code and hospital_code != "system":
                    booking_query["hospital_code"] = hospital_code
                for booking in hms_db["hospital_roombooking"].find(booking_query):
                    raw_rno = str(booking.get("room_number") or "").strip()
                    bno     = str(booking.get("bed_number") or "").strip()
                    if raw_rno and bno:
                        can_rno = room_resolver(raw_rno)
                        b_dt    = booking.get("booked_date") or booking.get("booking_date")
                        b_val   = {
                            "ip_number": str(booking.get("ip_number") or booking.get("ipNumber") or ""),
                            "booking_date": _to_ist_iso(b_dt) or "",
                        }
                        booking_map[(can_rno, bno)] = b_val
                        booking_map[(_clean_room_str(can_rno), bno.upper())] = b_val
                        booking_map[(_clean_room_str(raw_rno), bno.upper())] = b_val
            except Exception:
                pass
        finally:
            if client:
                client.close()

        admission_map = {}
        for admission in active_admissions:
            details = _safe_list(admission.get("room_details", []))
            shifts  = _safe_list(admission.get("roomShitingDetails", []))
            is_discharged = bool(admission.get("is_discharged", False))
            is_cancelled  = bool(admission.get("is_cancelled", False))
            is_admitted   = bool(admission.get("is_admitted", False))
            is_active_adm = is_admitted and not is_cancelled and not is_discharged

            has_unclean_room = any(not bool(x.get("is_roomCleaned", False)) for x in (details + shifts))
            if not has_unclean_room and (is_discharged or not is_active_adm):
                continue

            uhid         = str(admission.get("uhid") or "").strip()
            ip_number    = str(admission.get("ipNumber") or "")
            doc_id       = str(admission.get("admittingDoctor") or "").strip()
            doc_name     = doctor_map.get(doc_id) or str(admission.get("admittingDoctorName") or doc_id)
            if doc_name and not doc_name.startswith("Dr.") and (doc_id in doctor_map or not doc_name.isdigit()):
                doc_name = f"Dr. {doc_name}"

            adm_dt       = admission.get("admissionDateTime")
            adm_dt_str   = _to_ist_iso(adm_dt) or ""

            patient_info = dict(patient_map.get(uhid, {"uhid": uhid}))
            if not patient_info.get("patientname"):
                fb_name = str(admission.get("patientName") or admission.get("patient_name") or "")
                patient_info["patientname"] = fb_name
                patient_info["name"] = fb_name
            patient_info["admittingDoctor"]   = doc_name
            patient_info["admittingDoctorId"] = doc_id
            patient_info["admissionDateTime"] = adm_dt_str
            patient_info["ip_number"]         = ip_number
            patient_info["is_high_risk"]      = bool(admission.get("is_high_risk", False))
            patient_info["high_risk_reason"]  = str(admission.get("high_risk_reason") or "")
            hr_dt = admission.get("high_risk_date")
            patient_info["high_risk_date"]    = _to_ist_iso(hr_dt) or ""

            active_shifts = [s for s in shifts if bool(s.get("is_roomActive", False))] if is_active_adm else []
            active_shift  = None
            if active_shifts:
                try:
                    active_shift = max(active_shifts, key=lambda s: int(str(s.get("shifting_id", "0")).replace("SH", "")))
                except Exception:
                    active_shift = active_shifts[-1]
            _STATUS_RANK = {"Available": 0, "Not Cleaned": 1, "Occupied": 2}
            for shift in shifts:
                raw_room = str(shift.get("newRoomNo", "") or shift.get("roomNo", "")).strip()
                bed_no   = str(shift.get("newBedNo",  "") or shift.get("bedNo", "")).strip()
                if not raw_room or not bed_no:
                    continue
                canonical_room = room_resolver(raw_room)
                s_active  = is_active_adm and bool(shift.get("is_roomActive",  False))
                s_cleaned = bool(shift.get("is_roomCleaned", False)) or _is_auto_cleaned_room(canonical_room or raw_room)
                if active_shift and shift == active_shift:
                    status = "Occupied"; patient_data = patient_info
                elif s_cleaned:
                    status = "Available"; patient_data = {}
                else:
                    status = "Not Cleaned"; patient_data = patient_info
                keys_to_set = [
                    (canonical_room, bed_no),
                    (_clean_room_str(canonical_room), bed_no.upper()),
                    (_clean_room_str(raw_room), bed_no.upper()),
                ]
                for k in keys_to_set:
                    existing = admission_map.get(k)
                    if existing is None or _STATUS_RANK.get(status, 0) > _STATUS_RANK.get(existing.get("status"), 0):
                        admission_map[k] = {"status": status, "patient": patient_data, "ip_number": ip_number, "is_roomActive": s_active, "is_roomCleaned": s_cleaned, "source": "roomShitingDetails"}
            for entry in details:
                raw_room = str(entry.get("roomNo", "")).strip()
                bed_no   = str(entry.get("bedNo",  "")).strip()
                if not raw_room or not bed_no:
                    continue
                canonical_room = room_resolver(raw_room)
                e_active  = is_active_adm and bool(entry.get("is_roomActive",  False))
                e_cleaned = bool(entry.get("is_roomCleaned", False)) or _is_auto_cleaned_room(canonical_room or raw_room)
                if e_active:
                    status = "Occupied"; patient_data = patient_info
                elif e_cleaned:
                    status = "Available"; patient_data = {}
                else:
                    status = "Not Cleaned"; patient_data = patient_info
                keys_to_set = [
                    (canonical_room, bed_no),
                    (_clean_room_str(canonical_room), bed_no.upper()),
                    (_clean_room_str(raw_room), bed_no.upper()),
                ]
                for k in keys_to_set:
                    existing = admission_map.get(k)
                    if existing is None or _STATUS_RANK.get(status, 0) > _STATUS_RANK.get(existing.get("status"), 0):
                        admission_map[k] = {"status": status, "patient": patient_data, "ip_number": ip_number, "is_roomActive": e_active, "is_roomCleaned": e_cleaned, "source": "room_details"}

        req_block           = str(request.GET.get("block", "") or "").strip()
        req_category        = str(request.GET.get("room_category", "") or request.GET.get("category", "") or "").strip()
        req_nursing_station = str(request.GET.get("nursing_station", "") or "").strip()
        req_floor           = str(request.GET.get("floor", "") or "").strip()
        req_room_no         = str(request.GET.get("room_number", "") or "").strip()

        for room in all_rooms:
            room_no         = str(room.get("room_number") or "").strip()
            room_is_blocked = str(room.get("room_status") or "").strip().lower() == "blocked"
            if not room_no:
                continue

            r_block           = str(room.get("block") or "").strip()
            r_category        = str(room.get("room_category") or room.get("room_type") or "").strip()
            r_nursing_station = str(room.get("nursing_station") or "").strip()
            r_floor           = str(room.get("floor") or "").strip()

            if req_block and req_block.lower() != "all" and req_block.lower() != r_block.lower():
                continue
            if req_category and req_category.lower() != "all" and req_category.lower() != r_category.lower():
                continue
            if req_nursing_station and req_nursing_station.lower() != "all" and req_nursing_station.lower() != r_nursing_station.lower():
                continue
            if req_floor and req_floor.lower() != "all" and req_floor != r_floor:
                continue
            if req_room_no and req_room_no.lower() not in room_no.lower():
                continue

            beds_data = []
            for bed in _safe_list(room.get("beds", [])):
                if not isinstance(bed, dict): continue
                bed_number = str(bed.get("bed_number", "")).strip()
                if not bed_number: continue
                key     = (room_no, bed_number)
                alt_key = (_clean_room_str(room_no), bed_number.upper())
                bed_is_blocked = str(bed.get("bed_status", "")).strip().lower() == "blocked"
                if room_is_blocked or bed_is_blocked:
                    beds_data.append({"bed_number": bed_number, "status": "Maintenance", "patient": {}, "ip_number": "", "booking": None, "is_roomActive": False, "is_roomCleaned": True})
                    continue
                info = admission_map.get(key) or admission_map.get(alt_key)
                if info:
                    beds_data.append({"bed_number": bed_number, "status": info.get("status", "Available"), "patient": info.get("patient", {}), "ip_number": info.get("ip_number", ""), "booking": None, "is_roomActive": info.get("is_roomActive", False), "is_roomCleaned": info.get("is_roomCleaned", False)})
                    continue
                booking_info = booking_map.get(key) or booking_map.get(alt_key)
                if booking_info:
                    beds_data.append({"bed_number": bed_number, "status": "Reserved", "patient": {}, "ip_number": booking_info.get("ip_number", ""), "booking": booking_info, "is_roomActive": False, "is_roomCleaned": True})
                    continue
                beds_data.append({"bed_number": bed_number, "status": "Available", "patient": {}, "ip_number": "", "booking": None, "is_roomActive": False, "is_roomCleaned": True})
            result.append({
                "room_number": room_no,
                "room_type": r_category,
                "room_category": r_category,
                "block": r_block,
                "nursing_station": r_nursing_station,
                "floor": room.get("floor", ""),
                "capacity": room.get("capacity", 1),
                "beds": beds_data
            })

        return Response(result, status=200)
    except Exception as exc:
        traceback.print_exc()
        return Response({"success": False, "error": f"Room availability failed: {str(exc)}"}, status=500)


# ─────────────────────────────────────────────────────────────────────────────
# GET  /op-patient/<uhid>/  — patient detail by UHID (with age-from-dob)
# ─────────────────────────────────────────────────────────────────────────────
@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def op_patient_detail_by_uhid(request, uhid):
    try:
        branch_code   = request.data.get('auth-branch-code')
        hospital_code = request.data.get('auth-hospital-code')
        query = {"uhid": str(uhid)}
        if hospital_code and hospital_code != "system":
            query["hospital_code"] = hospital_code
        if branch_code and branch_code != "system":
            query["branch_code"] = branch_code

        client, hms_db = _get_hms_db()
        try:
            patient, canonical_uhid = resolve_canonical_patient(hms_db, uhid)
            if not patient:
                return Response({"error": "Patient not found"}, status=404)

            dob = patient.get("dob") or patient.get("dateOfBirth")
            calc_age, calc_age_type = _calc_age_and_type_from_dob(dob)

            company_code = (patient.get('company_code') or patient.get('insuranceProviderCode') or "").strip()
            company_name = (patient.get('insuranceCompanyName') or patient.get('company_name') or "").strip() or None
            if company_code and not company_name:
                insurance = hms_db["hospital_insuranceprovider"].find_one({"company_code": company_code})
                if insurance:
                    company_name = insurance.get("company_name")

            raw_cust = patient.get('customer_type') or patient.get('customerType') or "GENERAL"
            cust_type = str(raw_cust).strip().upper()
            raw_ins = patient.get('insurance_type') or patient.get('insuranceType') or cust_type
            insur_type = str(raw_ins).strip().upper()

            data = {
                "id": str(patient.get("_id") or patient.get("pk") or patient.get("id") or ""),
                "uhid": canonical_uhid or patient.get("uhid"),
                "salutation": patient.get("salutation") or "",
                "firstName": patient.get("firstName") or "",
                "middleName": patient.get("middleName") or "",
                "lastName": patient.get("lastName") or "",
                "gender": patient.get("gender") or "",
                "dob": str(dob or ""),
                "age": calc_age if calc_age is not None else patient.get("age"),
                "age_type": _normalize_age_type(calc_age_type or patient.get("age_type") or "Y"),
                "mobilePhone": patient.get("mobilePhone") or "",
                "home_phone": patient.get("home_phone") or "",
                "email": patient.get("email") or "",
                "permanent_address": patient.get("permanent_address") or "",
                "area": patient.get("area") or "",
                "zipcode": patient.get("zipcode") or "",
                "city": patient.get("city") or "",
                "state": patient.get("state") or "",
                "blood_group": patient.get("blood_group") or "",
                "customer_type": cust_type,
                "customerType": cust_type,
                "insurance_type": insur_type,
                "insuranceType": insur_type,
                "company_code": company_code,
                "company_name": company_name,
                "insuranceCompanyName": company_name,
                "doctorName": patient.get("doctorName") or "",
                "referredBy": patient.get("referredBy") or "",
                "spouseName": patient.get("spouseName") or patient.get("spouse_name") or "",
                "fatherName": patient.get("fatherName") or patient.get("father_name") or "",
                "relationship": patient.get("relationship") or "",
                "aadhaar": patient.get("aadhaar") or patient.get("aadhaar_number") or patient.get("aadhar") or patient.get("national_id") or "",
                "emergency_contact": patient.get("emergency_contact") or "",
                "mlc_type": patient.get("mlc_type") or "",
                "mlc_doc": patient.get("mlc_doc") or "",
                "mlc_remarks": patient.get("mlc_remarks") or "",
            }
            return Response(data)
        finally:
            if client:
                client.close()
    except Exception as e:
        return Response({"error": str(e)}, status=500)


# ─────────────────────────────────────────────────────────────────────────────
# GET / POST  /admissions/
# ─────────────────────────────────────────────────────────────────────────────
@api_view(['GET', 'POST'])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def admission_view(request):
    ensure_admission_indexes()
    employee_id   = (request.data.get('auth-user-id')       or request.headers.get('auth-user-id')       or "system")
    hospital_code = (request.data.get("auth-hospital-code") or request.headers.get("auth-hospital-code") or "system")
    branch_code   = (request.data.get("auth-branch-code")   or request.headers.get("Branch-Code")        or "system")
    outlet_code   = request.data.get('auth-outlet-code')

    # ── GET ───────────────────────────────────────────────────────────────────
    if request.method == 'GET':
        try:
            from_date_str = request.GET.get('from_date',        '').strip()
            to_date_str   = request.GET.get('to_date',          '').strip()
            status_filter = request.GET.get('status',           '').strip()
            doctor_filter = request.GET.get('admitting_doctor', '').strip()
            doctor_name   = request.GET.get('doctor_name',      '').strip()
            ip_filter     = request.GET.get('ip_number',        '').strip()
            uhid_filter   = request.GET.get('uhid',             '').strip()

            query = {}
            if hospital_code and hospital_code != "system":
                query["hospital_code"] = hospital_code

            # For general listing, scope by branch (if branch_code != "system");
            # Admissions are common across all outlets, so do NOT scope by outlet_code on GET.
            if not ip_filter and not uhid_filter:
                if branch_code and branch_code != "system":
                    query["branch_code"] = branch_code

            if ip_filter:
                if "/" in ip_filter:
                    # Index-accelerated match
                    query["ipNumber"] = {"$in": [ip_filter, ip_filter.upper(), ip_filter.lower()]}
                else:
                    query["ipNumber"] = {"$regex": re.escape(ip_filter), "$options": "i"}

            if uhid_filter:
                # Index-accelerated match
                query["uhid"] = {"$in": [uhid_filter, uhid_filter.upper(), uhid_filter.lower()]}

            st_lower = status_filter.lower()
            if st_lower == 'admitted':
                query["is_admitted"] = True
                query["is_discharged"] = False
                query["is_cancelled"] = {"$ne": True}
            elif st_lower == 'discharged':
                query["is_discharged"] = True
            elif st_lower == 'cancelled':
                query["is_cancelled"] = True

            and_conditions = []

            # Doctor filter tokens (match employee ID or doctor name across admittingDoctor and consultingDoctor)
            doc_tokens = []
            if doctor_filter and doctor_filter.lower() != "all":
                doc_tokens.append(doctor_filter)
            if doctor_name and doctor_name.lower() != "all":
                doc_tokens.append(doctor_name)
                cleaned = re.sub(r'^(dr\.?|mr\.?|mrs\.?|ms\.?)\s+', '', doctor_name, flags=re.I).strip()
                if cleaned:
                    doc_tokens.append(cleaned)
                    for part in cleaned.split():
                        part = part.strip(".,() ")
                        if len(part) >= 3:
                            doc_tokens.append(part)

            expanded_doc_tokens = set()
            if doc_tokens:
                doc_profile_map = _get_doctor_profile_map()
                expanded_doc_tokens = set(doc_tokens)
                for tok in list(doc_tokens):
                    tok_s = str(tok).strip()
                    if tok_s in doc_profile_map:
                        expanded_doc_tokens.add(doc_profile_map[tok_s])
                    for eid, ename in doc_profile_map.items():
                        if tok_s.lower() in ename.lower() or ename.lower() in tok_s.lower():
                            expanded_doc_tokens.add(eid)
                            expanded_doc_tokens.add(ename)

                doc_clauses = []
                for tok in expanded_doc_tokens:
                    doc_clauses.append({"admittingDoctor": {"$regex": re.escape(tok), "$options": "i"}})
                    doc_clauses.append({"consultingDoctor": {"$regex": re.escape(tok), "$options": "i"}})
                    doc_clauses.append({"admittingDoctorName": {"$regex": re.escape(tok), "$options": "i"}})
                and_conditions.append({"$or": doc_clauses})

            customer_type_filter = request.GET.get('customer_type', '').strip()
            if customer_type_filter and customer_type_filter.lower() != "all":
                if customer_type_filter.lower() == "insurance":
                    and_conditions.append({
                        "$or": [
                            {"customer_type": {"$regex": "^insurance", "$options": "i"}},
                            {"customerType": {"$regex": "^insurance", "$options": "i"}},
                            {"company_code": {"$exists": True, "$ne": ""}},
                            {"insurance_company": {"$exists": True, "$ne": ""}},
                            {"insuranceCompanyName": {"$exists": True, "$ne": ""}},
                        ]
                    })
                else:
                    and_conditions.append({
                        "$or": [
                            {"customer_type": {"$regex": f"^{re.escape(customer_type_filter)}$", "$options": "i"}},
                            {"customerType": {"$regex": f"^{re.escape(customer_type_filter)}$", "$options": "i"}},
                        ]
                    })

            # Date Range Filter
            from_date = to_date = None
            if from_date_str:
                for fmt in ('%Y-%m-%d', '%d-%m-%Y', '%d/%m/%Y', '%Y/%m/%d'):
                    try:
                        from_date = datetime.strptime(from_date_str.strip(), fmt).date()
                        break
                    except ValueError:
                        pass
            if to_date_str:
                for fmt in ('%Y-%m-%d', '%d-%m-%Y', '%d/%m/%Y', '%Y/%m/%d'):
                    try:
                        to_date = datetime.strptime(to_date_str.strip(), fmt).date()
                        break
                    except ValueError:
                        pass

            if from_date or to_date:
                date_or = []
                gte_aware = IST_TZ.localize(datetime.combine(from_date, dt_time.min)).astimezone(dt_timezone.utc) if from_date else None
                lte_aware = IST_TZ.localize(datetime.combine(to_date, dt_time.max)).astimezone(dt_timezone.utc) if to_date else None

                # 1. Aware UTC
                c_aware = {}
                if gte_aware: c_aware["$gte"] = gte_aware
                if lte_aware: c_aware["$lte"] = lte_aware
                if c_aware:
                    date_or.append({"admissionDateTime": c_aware})
                    date_or.append({"created_date": c_aware})

                # 2. Naive UTC
                c_naive = {}
                if gte_aware: c_naive["$gte"] = gte_aware.replace(tzinfo=None)
                if lte_aware: c_naive["$lte"] = lte_aware.replace(tzinfo=None)
                if c_naive:
                    date_or.append({"admissionDateTime": c_naive})
                    date_or.append({"created_date": c_naive})

                if date_or:
                    and_conditions.append({"$or": date_or})

            if and_conditions:
                if len(and_conditions) == 1:
                    query.update(and_conditions[0])
                else:
                    query["$and"] = and_conditions

            client, hms_db = _get_hms_db()
            try:
                cursor = hms_db["hospital_admission"].find(query).sort("admissionDateTime", 1)
                adm_docs = list(cursor)
            finally:
                if client:
                    client.close()

            result = []
            for adm in adm_docs:
                adm_dt_iso = _to_ist_iso(adm.get("admissionDateTime"))
                hr_dt_iso  = _to_ist_iso(adm.get("high_risk_date"))
                c_dt_iso   = _to_ist_iso(adm.get("created_date"))
                m_dt_iso   = _to_ist_iso(adm.get("lastmodified_date"))

                d = {
                    "id": str(adm.get("_id") or adm.get("pk") or adm.get("id") or ""),
                    "ipNumber":          adm.get("ipNumber"),
                    "uhid":              adm.get("uhid"),
                    "admissionDateTime": adm_dt_iso,
                    "admittingDoctor":   adm.get("admittingDoctor") or "",
                    "consultingDoctor":  adm.get("consultingDoctor") or "",
                    "packageNo":         adm.get("packageName") or "",
                    "reasonForAdmission":adm.get("reasonForAdmission") or "",
                    "customer_type":     adm.get("customer_type") or "General",
                    "customerType":      adm.get("customer_type") or "General",
                    "company_code":      adm.get("company_code") or "",
                    "insurance_company": adm.get("insurance_company") or "",
                    "insuranceCompanyName": adm.get("insurance_company") or "",
                    "age":               adm.get("age"),
                    "age_type":          adm.get("age_type") or "",
                    "mlc_type":          adm.get("mlc_type") or "",
                    "mlc_doc":           adm.get("mlc_doc") or "",
                    "mlc_remarks":       adm.get("mlc_remarks") or "",
                    "attender_name":         adm.get("attender_name") or "",
                    "attender_relationship": adm.get("attender_relationship") or "",
                    "attender_phone":        adm.get("attender_phone") or "",
                    "guardian_name":         adm.get("guardian_name") or "",
                    "guardian_type":         adm.get("guardian_type") or "",
                    "spouseName":            adm.get("spouseName") or adm.get("spouse_name") or "",
                    "fatherName":            adm.get("fatherName") or adm.get("father_name") or "",
                    "is_high_risk":          bool(adm.get("is_high_risk", False)),
                    "high_risk_reason":      adm.get("high_risk_reason") or "",
                    "high_risk_date":        hr_dt_iso,
                    "room_details":      _normalize_ist_timestamps(_safe_list(adm.get("room_details"))),
                    "roomShitingDetails":_normalize_ist_timestamps(_safe_list(adm.get("roomShitingDetails"))),
                    "room_category":     adm.get("room_category") or (adm.get("room_details") and isinstance(adm.get("room_details"), list) and len(adm.get("room_details")) > 0 and adm.get("room_details")[0].get("room_category")) or "",
                    "advance_payments":  _normalize_ist_timestamps(_safe_list(adm.get("advance_payments"))),
                    # ── Cancellation status & Edit history ───────────────────
                    "is_cancelled":      bool(adm.get("is_cancelled", False)),
                    "cancelled_by":      adm.get("cancelled_by"),
                    "cancelled_Reason":  adm.get("cancelled_Reason"),
                    "edit_history":      _normalize_ist_timestamps(_safe_list(adm.get("edit_history"))),
                    "ward_status":       adm.get("ward_status"),
                    # ──────────────────────────────────────────────────────────
                    "is_admitted":       bool(adm.get("is_admitted")),
                    "is_discharged":     bool(adm.get("is_discharged")),
                    "ipserial_number":   adm.get("ipserial_number"),
                    "hospital_code":     adm.get("hospital_code"),
                    "branch_code":       adm.get("branch_code"),
                    "outlet_code":       adm.get("outlet_code"),
                    "created_by":        adm.get("created_by"),
                    "created_date":      c_dt_iso,
                    "lastmodified_by":   adm.get("lastmodified_by"),
                    "lastmodified_date": m_dt_iso,
                }
                result.append(d)

            _enrich_admissions_batch(result, hospital_code)

            # In-memory post-enrichment filtering (guarantees accurate match even when customer_type was enriched from patient)
            filtered_result = []
            for d in result:
                # 1. Status check
                if st_lower == 'admitted':
                    if not (d.get("is_admitted") and not d.get("is_discharged") and not d.get("is_cancelled")):
                        continue
                elif st_lower == 'discharged':
                    if not d.get("is_discharged"):
                        continue
                elif st_lower == 'cancelled':
                    if not d.get("is_cancelled"):
                        continue

                # 2. Doctor check
                if doc_tokens:
                    doc_match = False
                    fields_to_check = [
                        str(d.get("admittingDoctor") or "").lower(),
                        str(d.get("admittingDoctorName") or "").lower(),
                        str(d.get("admittingDoctorId") or "").lower(),
                        str(d.get("consultingDoctor") or "").lower(),
                        str(d.get("consultingDoctorName") or "").lower(),
                        str(d.get("consultingDoctorId") or "").lower(),
                    ]
                    tokens_to_test = expanded_doc_tokens if expanded_doc_tokens else doc_tokens
                    for tok in tokens_to_test:
                        tok_low = str(tok).lower().strip()
                        if tok_low and any(tok_low in f for f in fields_to_check):
                            doc_match = True
                            break
                    if not doc_match:
                        continue

                # 3. Customer type check (strictly based on admission)
                if customer_type_filter and customer_type_filter.lower() != "all":
                    ct_low = str(d.get("customer_type") or d.get("customerType") or "").strip().lower()
                    if customer_type_filter.lower() == "insurance":
                        if "insurance" not in ct_low and not bool(d.get("company_code")) and not bool(d.get("insurance_company")):
                            continue
                    else:
                        if ct_low != customer_type_filter.lower():
                            continue

                # 4. Strict IST Date Range check
                if from_date or to_date:
                    d_dt_val = d.get("admissionDateTime") or d.get("created_date")
                    d_ist = _to_ist_dt(d_dt_val)
                    if d_ist:
                        d_cal_date = d_ist.date()
                        if from_date and d_cal_date < from_date:
                            continue
                        if to_date and d_cal_date > to_date:
                            continue
                    else:
                        continue

                filtered_result.append(d)

            return JsonResponse({"success": True, "data": filtered_result, "count": len(filtered_result)})
        except Exception as e:
            traceback.print_exc()
            return JsonResponse({"error": str(e)}, status=500)

    # ── POST ──────────────────────────────────────────────────────────────────
    elif request.method == 'POST':
        try:
            data = {k: request.data.get(k) for k in request.data}
            uhid_raw = str(data.get('uhid', '')).strip()
            if not uhid_raw:
                return JsonResponse({"error": "UHID is required", "success": False}, status=400)

            client, hms_db = _get_hms_db()
            try:
                # ── 1. Strictly validate patient against Patient Master & resolve canonical UHID ──
                patient_obj, canonical_uhid = resolve_canonical_patient(hms_db, uhid_raw)
                if not patient_obj or not canonical_uhid:
                    return JsonResponse({
                        "error": f"Invalid UHID '{uhid_raw}'. Patient not found in Patient Master. Please register the patient before admitting.",
                        "success": False
                    }, status=400)

                clean_uhid = canonical_uhid
                uhid = canonical_uhid
                data['uhid'] = canonical_uhid

                # ── 2. Fast check for existing active admission with canonical index ──
                # A patient identified by UHID cannot be physically admitted more than once across the hospital!
                # Do NOT restrict by outlet_code or branch_code so multi-outlet active admissions are caught.
                active_adm_q = {
                    "uhid": {"$in": [clean_uhid, clean_uhid.upper(), clean_uhid.lower()]},
                    "is_cancelled": {"$ne": True},
                    "$or": [
                        {"is_admitted": True, "is_discharged": {"$ne": True}},
                        {"is_discharged": False}
                    ]
                }
                if hospital_code and hospital_code != "system":
                    active_adm_q["hospital_code"] = hospital_code

                existing_adm = hms_db["hospital_admission"].find_one(active_adm_q) if hms_db is not None else None
                if not existing_adm and hms_db is not None:
                    # Case-insensitive regex check in PyMongo (avoids Djongo SQL2Mongo compound Q bugs)
                    existing_adm = hms_db["hospital_admission"].find_one({
                        "uhid": {"$regex": f"^{re.escape(clean_uhid)}$", "$options": "i"},
                        "is_cancelled": {"$ne": True},
                        "$or": [
                            {"is_admitted": True, "is_discharged": {"$ne": True}},
                            {"is_discharged": False}
                        ]
                    })

                if existing_adm:
                    adm_dt_iso = _to_ist_iso(existing_adm.get("admissionDateTime"))
                    cur_room = _get_current_room(existing_adm)
                    ip_no = str(existing_adm.get("ipNumber") or "").strip()
                    r_no = cur_room.get("roomNo") or ""
                    b_no = cur_room.get("bedNo") or ""
                    loc_details = []
                    if r_no: loc_details.append(f"Room {r_no}")
                    if b_no: loc_details.append(f"Bed {b_no}")
                    loc_str = f" ({', '.join(loc_details)})" if loc_details else ""

                    return JsonResponse({
                        "error": f"Patient with UHID {clean_uhid} is currently admitted under IP Number {ip_no}{loc_str}. Patient cannot be admitted again until discharged.",
                        "already_admitted": True,
                        "ipNumber": ip_no,
                        "admissionDateTime": adm_dt_iso,
                        "roomNo": r_no,
                        "bedNo":  b_no,
                    }, status=400)
            finally:
                if client:
                    client.close()

            admission_dt = _to_ist_dt(str(data.get('admissionDateTime') or '')) or _now_ist()
            now_iso   = _now_ist_iso()
            r_no_val  = str(data.get("roomNo") or "").strip()
            r_cat_val = str(data.get("room_category") or data.get("roomCategory") or "").strip()
            if not r_cat_val and r_no_val:
                try:
                    r_obj = Room.objects.filter(room_number__iexact=r_no_val).first()
                    if r_obj and r_obj.room_category:
                        r_cat_val = str(r_obj.room_category).strip()
                except Exception:
                    pass

            room_details = [{
                "room_entry_id": 1,
                "roomNo": r_no_val,
                "bedNo":  str(data.get("bedNo")  or ""),
                "room_category": r_cat_val,
                "is_roomActive":  True,
                "is_roomCleaned": False,
                "startDateTime":  now_iso,
                "endDateTime":    None,
            }]

            # Extract customer type and insurance
            customer_type = str(data.get("customer_type") or data.get("customerType") or "GENERAL").strip().upper() or "GENERAL"
            company_code = str(data.get("company_code") or data.get("insuranceProviderCode") or "").strip()
            insurance_company = str(data.get("insurance_company") or data.get("insuranceCompanyName") or "").strip()
            if customer_type == "INSURANCE":
                if not company_code and not insurance_company:
                    return JsonResponse({"error": "Insurance Company is required for Insurance customer type"}, status=400)
                if company_code and not insurance_company:
                    try:
                        prov = InsuranceProvider.objects.get(company_code=company_code)
                        insurance_company = prov.company_name
                    except Exception:
                        insurance_company = company_code
            else:
                company_code = ""
                insurance_company = ""

            # Extract age & age_type (from request or calculated from Patient DOB)
            age_val = data.get("age")
            age_type_val = str(data.get("age_type") or data.get("ageType") or "").strip()
            if age_val is not None and str(age_val).isdigit():
                final_age = int(age_val)
                final_age_type = _normalize_age_type(age_type_val)
            elif patient_obj:
                p_dob = patient_obj.get("dob") or patient_obj.get("dateOfBirth")
                calc_n, calc_u = _calc_age_and_type_from_dob(p_dob)
                final_age = calc_n if calc_n is not None else patient_obj.get("age")
                final_age_type = _normalize_age_type(calc_u or patient_obj.get("age_type") or "Y")
            else:
                final_age = None
                final_age_type = _normalize_age_type(age_type_val)

            # High Risk Alert handling
            is_high_risk_raw = data.get("is_high_risk")
            is_high_risk = is_high_risk_raw in [True, "true", "True", "1", 1]
            high_risk_reason = str(data.get("high_risk_reason") or "").strip() or None if is_high_risk else None
            high_risk_date_val = data.get("high_risk_date")
            high_risk_date = None
            if is_high_risk and high_risk_date_val:
                try:
                    if isinstance(high_risk_date_val, (datetime, date)):
                        high_risk_date = high_risk_date_val.date() if isinstance(high_risk_date_val, datetime) else high_risk_date_val
                    else:
                        high_risk_date = datetime.strptime(str(high_risk_date_val).strip()[:10], '%Y-%m-%d').date()
                except Exception:
                    high_risk_date = _now_ist().date()
            elif is_high_risk:
                high_risk_date = _now_ist().date()

            # MLC handling (GridFS file upload + remarks)
            mlc_type = str(data.get("mlc_type") or "").strip() or None
            mlc_remarks = str(data.get("mlc_remarks") or "").strip() or None
            mlc_doc_name = None
            if request.FILES.get("mlc_doc"):
                mlc_file = request.FILES["mlc_doc"]
                try:
                    mlc_doc_name = _upload_to_gridfs(mlc_file)
                except Exception as ex:
                    print(f"GridFS upload failed: {ex}")
                    mlc_doc_name = mlc_file.name
            elif data.get("mlc_doc") and isinstance(data.get("mlc_doc"), str):
                mlc_doc_name = data.get("mlc_doc")

            # Attender details
            attender_name = str(data.get("attender_name") or data.get("attenderName") or "").strip() or None
            attender_relationship = str(data.get("attender_relationship") or data.get("attenderRelationship") or data.get("relationship") or "").strip() or None
            attender_phone = str(data.get("attender_phone") or data.get("attenderPhone") or "").strip() or None

            # Room type check for Daycare / Chemo / Dialysis / DYLS-132 series
            room_no_str = str(data.get("roomNo") or "").strip().upper()
            is_daycare_series = _is_auto_cleaned_room(room_no_str)

            # Assign sequential IP number only right before creating the admission record
            _ip_client, _ip_db = _get_hms_db()
            try:
                ip_number = _compute_next_ip_number(hms_db=_ip_db, is_daycare=is_daycare_series)
            finally:
                if _ip_client:
                    _ip_client.close()

            # Daycare Insurance check:
            # If Customer Type is Insurance, and room selected is DAYCARE/CHEMO/DIALYSIS, store is_day_care : true and ward_status as "Sent for billing"
            is_insurance_cust = customer_type.strip().lower() == "insurance"
            is_day_care_flag = str(data.get("is_day_care") or "").strip().lower() in ["true", "1"]
            is_day_care = (is_insurance_cust and is_daycare_series) or is_day_care_flag
            initial_ward_status = "Sent for billing" if is_day_care else (data.get("ward_status") or None)
            initial_ward_status_history = [{
                "previous_status": None,
                "status": initial_ward_status,
                "updated_by": str(employee_id),
                "updated_at": _now_ist_iso(),
                "source": "admission_create",
            }] if initial_ward_status else []

            adm = Admission.objects.create(
                uhid=uhid, ipNumber=ip_number, admissionDateTime=admission_dt,
                hospital_code=hospital_code, branch_code=branch_code, outlet_code=outlet_code,
                admittingDoctor=str(data.get('admittingDoctor') or ""),
                consultingDoctor=data.get('consultingDoctor'),
                packageName=str(data.get('packageNo') or "") if data.get('packageNo') else "",
                customer_type=customer_type, company_code=company_code, insurance_company=insurance_company,
                age=final_age, age_type=final_age_type,
                mlc_type=mlc_type, mlc_doc=mlc_doc_name, mlc_remarks=mlc_remarks,
                attender_name=attender_name, attender_relationship=attender_relationship, attender_phone=attender_phone,
                is_high_risk=is_high_risk, high_risk_reason=high_risk_reason, high_risk_date=high_risk_date,
                room_details=room_details, roomShitingDetails=[], advance_payments=[],
                reasonForAdmission=data.get('reasonForAdmission'),
                is_cancelled=False, cancelled_by=None, cancelled_Reason=None,
                edit_history=[],
                is_day_care=is_day_care,
                ward_status=initial_ward_status,
                ward_status_history=initial_ward_status_history,
                is_discharged=False, is_admitted=True,
                created_by=employee_id, created_date=_now_ist(),
                lastmodified_by=employee_id, lastmodified_date=_now_ist(),
            )
            _sync_to_mongo(ip_number, room_details, [], [], {
                "room_category": r_cat_val,
                "customer_type": customer_type,
                "company_code": company_code,
                "insurance_company": insurance_company,
                "age": final_age,
                "age_type": final_age_type,
                "mlc_type": mlc_type,
                "mlc_doc": mlc_doc_name,
                "mlc_remarks": mlc_remarks,
                "attender_name": attender_name,
                "attender_relationship": attender_relationship,
                "attender_phone": attender_phone,
                "is_high_risk": is_high_risk,
                "high_risk_reason": high_risk_reason,
                "high_risk_date": high_risk_date.isoformat() if high_risk_date else None,
                "edit_history": [],
                "is_cancelled": False,
                "cancelled_by": None,
                "cancelled_Reason": None,
                "is_day_care": is_day_care,
                "ward_status": initial_ward_status,
                "ward_status_history": initial_ward_status_history,
                "is_discharged": False,
                "is_admitted": True,
            })
            resolved_adm_doc = _resolve_doctor_name(adm.admittingDoctor)
            resolved_con_doc = _resolve_doctor_name(adm.consultingDoctor)
            d = {
                "id": str(adm.pk), "ipNumber": adm.ipNumber, "uhid": adm.uhid,
                "admissionDateTime": _to_ist_iso(adm.admissionDateTime),
                "admittingDoctor": resolved_adm_doc,
                "admittingDoctorName": resolved_adm_doc,
                "admittingDoctorId": str(adm.admittingDoctor or ""),
                "consultingDoctor": resolved_con_doc,
                "consultingDoctorName": resolved_con_doc,
                "consultingDoctorId": str(adm.consultingDoctor or ""),
                "packageNo": adm.packageName or "", "reasonForAdmission": adm.reasonForAdmission or "",
                "customer_type": customer_type, "customerType": customer_type,
                "company_code": company_code,
                "insurance_company": insurance_company, "insuranceCompanyName": insurance_company,
                "age": final_age, "age_type": final_age_type,
                "mlc_type": mlc_type or "", "mlc_doc": mlc_doc_name or "", "mlc_remarks": mlc_remarks or "",
                "attender_name": attender_name or "", "attender_relationship": attender_relationship or "", "attender_phone": attender_phone or "",
                "is_high_risk": is_high_risk, "high_risk_reason": high_risk_reason or "", "high_risk_date": high_risk_date.isoformat() if high_risk_date else None,
                "room_details": room_details, "roomShitingDetails": [], "advance_payments": [],
                "is_cancelled": False, "cancelled_by": None, "cancelled_Reason": None,
                "edit_history": [],
                "is_day_care": is_day_care,
                "ward_status": initial_ward_status,
                "is_admitted": True, "is_discharged": False,
                "ipserial_number": adm.ipserial_number,
            }
            _enrich_with_patient(d, hospital_code)
            return JsonResponse({"success": True, "message": "Admission created successfully", "data": d}, status=201)
        except Exception as e:
            traceback.print_exc()
            return JsonResponse({"success": False, "error": str(e)}, status=500)


# ─────────────────────────────────────────────────────────────────────────────
# GET / PUT / DELETE  /admissions/<ipNumber>/
# ─────────────────────────────────────────────────────────────────────────────
@api_view(['GET', 'PUT', 'DELETE'])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def admission_detail(request, ipNumber):
    try:
        employee_id   = (request.data.get('auth-user-id')       or request.headers.get('auth-user-id')       or "system")
        hospital_code = (request.data.get("auth-hospital-code") or request.headers.get("auth-hospital-code") or "system")
        branch_code   = (request.data.get("auth-branch-code")   or request.headers.get("Branch-Code")        or "system")
        outlet_code   = request.data.get('auth-outlet-code')

        # Strictly match by ipNumber only (never fall back to uhid, since one patient's UHID can equal another patient's IP number)
        adm = Admission.objects.filter(
            ipNumber=str(ipNumber),
            hospital_code=hospital_code, branch_code=branch_code, outlet_code=outlet_code,
        ).first()
        if not adm:
            # Fallback without hospital/branch/outlet — strictly by ipNumber only
            adm = Admission.objects.filter(ipNumber=str(ipNumber)).first()

        if not adm:
            return JsonResponse({'success': False, 'error': 'Admission not found'}, status=404)
        if not adm.is_admitted:
            return JsonResponse({'success': False, 'error': 'Admission inactive'}, status=404)

        def _patient_block(uhid):
            try:
                uhid = str(uhid).strip()
                if not uhid: return {}
                client, hms_db = _get_hms_db()
                pt = None
                adm_cust = str(getattr(adm, 'customer_type', '') or '').strip() or "General"
                is_ins = adm_cust.upper() == "INSURANCE"
                ins_name = (getattr(adm, 'insurance_company', '') or '') if is_ins else ""
                company_code = str(getattr(adm, 'company_code', '') or '').strip() if is_ins else ""
                try:
                    pt = hms_db["hospital_patient"].find_one({"uhid": uhid})
                    if is_ins and not ins_name and company_code:
                        ins = hms_db["hospital_insuranceprovider"].find_one({"company_code": company_code})
                        if ins:
                            ins_name = ins.get("company_name", company_code)
                finally:
                    if client:
                        client.close()

                if not pt: return {}
                dob = pt.get("dob") or pt.get("dateOfBirth")
                calc_num, calc_unit = _calc_age_and_type_from_dob(dob)
                return {
                    'salutation':    pt.get('salutation') or "",
                    'firstName':     pt.get('firstName') or "",
                    'middleName':    pt.get("middleName") or "",
                    'lastName':      pt.get('lastName') or "",
                    'dob':           str(dob or ""),
                    'age':           calc_num if calc_num is not None else (getattr(adm, "age", None) or pt.get('age')),
                    'age_type':      _normalize_age_type(calc_unit if calc_num is not None else (getattr(adm, "age_type", "") or pt.get("age_type") or "Y")),
                    'gender':        pt.get('gender') or "",
                    'mobilePhone':   pt.get('mobilePhone') or "",
                    'permanent_address': pt.get("permanent_address") or "",
                    'area':    pt.get("area") or "",
                    'zipcode': pt.get("zipcode") or "",
                    'city':    pt.get("city") or "",
                    'state':   pt.get("state") or "",
                    'customerType': adm_cust,
                    'customer_type': adm_cust,
                    'insuranceCompanyName': ins_name if is_ins else "",
                    'insurance_company': ins_name if is_ins else "",
                    'company_code': company_code if is_ins else "",
                }
            except Exception:
                return {}

        def _build_result(adm, rd, sd, ap):
            current_room = {}
            for r in reversed(rd):
                if isinstance(r, dict) and r.get("is_roomActive"):
                    current_room = r; break
            if not current_room and rd:
                current_room = rd[0] if isinstance(rd[0], dict) else {}
            return {
                'id':                str(adm.pk),
                'ipNumber':          adm.ipNumber,
                'uhid':              adm.uhid,
                'admissionDateTime': _to_ist_iso(adm.admissionDateTime),
                'admittingDoctor':   adm.admittingDoctor  or "",
                'consultingDoctor':  adm.consultingDoctor or "",
                'packageNo':         adm.packageName      or "",
                'roomNo':  current_room.get('roomNo', ''),
                'bedNo':   current_room.get('bedNo',  ''),
                'reasonForAdmission': adm.reasonForAdmission or "",
                'customer_type':     getattr(adm, "customer_type", "General") or "General",
                'customerType':      getattr(adm, "customer_type", "General") or "General",
                'company_code':      getattr(adm, "company_code", "") or "",
                'insurance_company': getattr(adm, "insurance_company", "") or "",
                'insuranceCompanyName': getattr(adm, "insurance_company", "") or "",
                'age':               getattr(adm, "age", None),
                'age_type':          getattr(adm, "age_type", "") or "",
                'mlc_type':          adm.mlc_type    or "",
                'mlc_doc':           adm.mlc_doc     or "",
                'mlc_remarks':       adm.mlc_remarks or "",
                'attender_name':         getattr(adm, 'attender_name', '') or "",
                'attender_relationship': getattr(adm, 'attender_relationship', '') or "",
                'attender_phone':        getattr(adm, 'attender_phone', '') or "",
                'is_high_risk':          bool(getattr(adm, 'is_high_risk', False)),
                'high_risk_reason':      getattr(adm, 'high_risk_reason', '') or "",
                'high_risk_date':        _to_ist_iso(getattr(adm, "high_risk_date", None)),
                'advance_payments':  _normalize_ist_timestamps(ap),
                # ── Cancellation status & Edit history ───────────────────────
                'is_cancelled':     bool(getattr(adm, "is_cancelled",    False)),
                'cancelled_by':     getattr(adm, "cancelled_by",         None),
                'cancelled_Reason': getattr(adm, "cancelled_Reason",     None),
                'edit_history':     _normalize_ist_timestamps(_safe_list(getattr(adm, "edit_history", []))),
                'is_day_care':      bool(getattr(adm, "is_day_care",     False)),
                'ward_status':      getattr(adm, "ward_status",          ""),
                # ────────────────────────────────────────────────────────────
                'is_admitted':       bool(adm.is_admitted),
                'is_discharged':     bool(adm.is_discharged),
                'ipserial_number':   adm.ipserial_number,
                'room_details':      _normalize_ist_timestamps(rd),
                'roomShitingDetails':_normalize_ist_timestamps(sd),
                **_patient_block(str(adm.uhid or "")),
            }

        # ── GET ───────────────────────────────────────────────────────────────
        if request.method == 'GET':
            rd = _safe_list(adm.room_details)
            sd = _safe_list(adm.roomShitingDetails)
            ap = _safe_list(adm.advance_payments)
            return JsonResponse({"success": True, "data": _build_result(adm, rd, sd, ap)})

        # ── PUT ───────────────────────────────────────────────────────────────
        elif request.method == 'PUT':
            data = request.data
            def get_val(v): return v[0] if isinstance(v, list) else v

            action = str(get_val(data.get('action', '')) or '').strip()

            rd = _safe_list(adm.room_details)
            sd = _safe_list(adm.roomShitingDetails)
            ap = _safe_list(adm.advance_payments)

            def _close_rooms_on_cancel(rd_list, sd_list, ts_iso):
                for room in rd_list:
                    if isinstance(room, dict) and room.get("is_roomActive"):
                        room["is_roomActive"] = False
                        room["is_roomCleaned"] = True
                        if not room.get("endDateTime"):
                            room["endDateTime"] = ts_iso
                for room in sd_list:
                    if isinstance(room, dict) and room.get("is_roomActive"):
                        room["is_roomActive"] = False
                        room["is_roomCleaned"] = True
                        if not room.get("endDateTime"):
                            room["endDateTime"] = ts_iso

            # ── action=cancel ─────────────────────────────────────────────────
            if action == 'cancel':
                cancel_reason = str(get_val(data.get('cancelled_Reason', '')) or '').strip()
                if not cancel_reason:
                    return JsonResponse({'success': False, 'error': 'cancelled_Reason is required to cancel an admission.'}, status=400)
                now_iso = _now_ist_iso()
                _close_rooms_on_cancel(rd, sd, now_iso)
                adm.is_cancelled       = True
                adm.cancelled_by       = employee_id
                adm.cancelled_Reason   = cancel_reason
                adm.is_admitted        = False
                adm.lastmodified_by    = employee_id
                adm.lastmodified_date  = _now_ist()
                _save_admission(adm, rd, sd, ap)
                try:
                    from .DietOrder import close_patient_diet_plan
                    close_patient_diet_plan(ip_number=adm.ipNumber, uhid=adm.uhid, user_id=employee_id, reason="Admission cancelled")
                except Exception:
                    pass
                return JsonResponse({"success": True, "message": "Admission cancelled successfully"})

            # ── action=edit  (regular PUT with edit tracking) ─────────────────
            else:
                edit_reason = str(get_val(data.get('edited_Reason', '')) or '').strip()
                if not edit_reason:
                    return JsonResponse({'success': False, 'error': 'edited_Reason is required to edit an admission.'}, status=400)

                extra_sync = {}
                if 'admissionDateTime' in data and not getattr(adm, "is_discharged", False):
                    adm_dt_raw = str(get_val(data.get('admissionDateTime')) or '').strip()
                    parsed_adm_dt = _to_ist_dt(adm_dt_raw)
                    if parsed_adm_dt:
                        adm.admissionDateTime = parsed_adm_dt
                        extra_sync["admissionDateTime"] = parsed_adm_dt
                        new_start_iso = parsed_adm_dt.isoformat()
                        if rd and isinstance(rd[0], dict):
                            rd[0]["startDateTime"] = new_start_iso

                for f in ['admittingDoctor', 'consultingDoctor', 'reasonForAdmission', 'mlc_type', 'mlc_remarks', 'attender_name', 'attender_relationship', 'attender_phone']:
                    if f in data:
                        val = get_val(data.get(f))
                        setattr(adm, f, str(val) if val else "")
                if 'attenderName' in data and not getattr(adm, 'attender_name', None):
                    adm.attender_name = str(get_val(data.get('attenderName')) or '')
                if 'attenderRelationship' in data and not getattr(adm, 'attender_relationship', None):
                    adm.attender_relationship = str(get_val(data.get('attenderRelationship')) or '')
                if 'attenderPhone' in data and not getattr(adm, 'attender_phone', None):
                    adm.attender_phone = str(get_val(data.get('attenderPhone')) or '')

                # Handle High Risk Alert edit
                if 'is_high_risk' in data:
                    ihr_val = get_val(data.get('is_high_risk'))
                    adm.is_high_risk = ihr_val in [True, "true", "True", "1", 1]
                    if adm.is_high_risk:
                        adm.high_risk_reason = str(get_val(data.get('high_risk_reason')) or '').strip() or None
                        hr_dt_val = get_val(data.get('high_risk_date'))
                        if hr_dt_val:
                            try:
                                if isinstance(hr_dt_val, (datetime, date)):
                                    adm.high_risk_date = hr_dt_val.date() if isinstance(hr_dt_val, datetime) else hr_dt_val
                                else:
                                    adm.high_risk_date = datetime.strptime(str(hr_dt_val).strip()[:10], '%Y-%m-%d').date()
                            except Exception:
                                adm.high_risk_date = timezone.now().date()
                        else:
                            adm.high_risk_date = timezone.now().date()
                    else:
                        adm.high_risk_reason = None
                        adm.high_risk_date = None
                elif 'high_risk_reason' in data and adm.is_high_risk:
                    adm.high_risk_reason = str(get_val(data.get('high_risk_reason')) or '').strip() or None

                if 'packageNo' in data:
                    val = get_val(data.get('packageNo'))
                    adm.packageName = str(val) if val else ""

                if 'customer_type' in data or 'customerType' in data:
                    c_type = str(get_val(data.get('customer_type')) or get_val(data.get('customerType')) or 'GENERAL').strip().upper()
                    adm.customer_type = c_type
                    if c_type != 'INSURANCE':
                        adm.company_code = ""
                        adm.insurance_company = ""
                if str(getattr(adm, "customer_type", "") or "").strip().upper() == "INSURANCE":
                    if 'company_code' in data or 'insuranceProviderCode' in data:
                        c_code = str(get_val(data.get('company_code')) or get_val(data.get('insuranceProviderCode')) or '').strip()
                        adm.company_code = c_code
                    if 'insurance_company' in data or 'insuranceCompanyName' in data:
                        i_comp = str(get_val(data.get('insurance_company')) or get_val(data.get('insuranceCompanyName')) or '').strip()
                        adm.insurance_company = i_comp
                    elif getattr(adm, "company_code", ""):
                        try:
                            prov = InsuranceProvider.objects.get(company_code=adm.company_code)
                            adm.insurance_company = prov.company_name
                        except Exception:
                            pass

                    if not getattr(adm, "company_code", "") and not getattr(adm, "insurance_company", ""):
                        return JsonResponse({"error": "Insurance Company is required for Insurance customer type"}, status=400)
                else:
                    adm.company_code = ""
                    adm.insurance_company = ""

                if 'age' in data:
                    age_v = get_val(data.get('age'))
                    if age_v is not None and str(age_v).isdigit():
                        adm.age = int(age_v)
                if 'age_type' in data or 'ageType' in data:
                    at_v = str(get_val(data.get('age_type')) or get_val(data.get('ageType')) or '')
                    if at_v:
                        adm.age_type = _normalize_age_type(at_v)

                # Handle MLC Document GridFS upload on edit if provided
                if request.FILES.get("mlc_doc"):
                    mlc_file = request.FILES["mlc_doc"]
                    try:
                        adm.mlc_doc = _upload_to_gridfs(mlc_file)
                    except Exception as ex:
                        print(f"GridFS upload on edit failed: {ex}")
                        adm.mlc_doc = mlc_file.name

                new_room_no = str(get_val(data.get("roomNo")) or "").strip()
                new_bed_no  = str(get_val(data.get("bedNo"))  or "").strip()

                # If the patient is already discharged, room details cannot be changed
                if not getattr(adm, "is_discharged", False) and (new_room_no or new_bed_no):
                    # If the patient has already been shifted, their current room is governed by roomShitingDetails.
                    # rd (room_details) must strictly contain only the initial admitted room.
                    if sd:
                        # Patient has room shiftings; preserve the initial admitted room without modifications
                        pass
                    else:
                        # Patient has no shiftings: update the initial admitted room in place if changed
                        if rd and isinstance(rd[0], dict):
                            curr_r = str(rd[0].get("roomNo", "")).strip()
                            curr_b = str(rd[0].get("bedNo", "")).strip()
                            if (new_room_no and new_room_no != curr_r) or (new_bed_no and new_bed_no != curr_b):
                                if new_room_no: rd[0]["roomNo"] = new_room_no
                                if new_bed_no:  rd[0]["bedNo"]  = new_bed_no
                                adm.roomNo = rd[0]["roomNo"]
                                adm.bedNo  = rd[0]["bedNo"]
                        elif new_room_no or new_bed_no:
                            start_iso_val = (
                                adm.admissionDateTime.isoformat()
                                if hasattr(getattr(adm, "admissionDateTime", None), "isoformat")
                                else _now_ist_iso()
                            )
                            now_iso = _now_ist_iso()
                            rd = [{
                                "room_entry_id": 1,
                                "roomNo": new_room_no,
                                "bedNo":  new_bed_no,
                                "is_roomActive":  True,
                                "is_roomCleaned": False,
                                "startDateTime":  start_iso_val,
                                "endDateTime":    None,
                                "created_by": employee_id,
                                "created_date": now_iso,
                                "lastmodified_by": employee_id,
                                "lastmodified_date": now_iso,
                            }]
                            adm.roomNo = new_room_no
                            adm.bedNo  = new_bed_no

                # Daycare Insurance check on edit
                curr_room_str = str(new_room_no or (rd[0].get("roomNo") if rd and isinstance(rd[0], dict) else "")).strip().upper()
                is_ins_cust = str(getattr(adm, "customer_type", "") or "").strip().lower() == "insurance"
                is_dc_room = _is_auto_cleaned_room(curr_room_str)
                is_dc_flag = str(data.get("is_day_care") or "").strip().lower() in ["true", "1"]
                if (is_ins_cust and is_dc_room) or is_dc_flag:
                    adm.is_day_care = True
                    if not getattr(adm, "ward_status", None) or getattr(adm, "ward_status", None) in ["", "Admitted"]:
                        prev_ws = getattr(adm, "ward_status", None) or "Admitted"
                        adm.ward_status = "Sent for billing"
                        ws_hist = _safe_list(getattr(adm, "ward_status_history", []))
                        ws_hist.append({
                            "previous_status": prev_ws,
                            "status": "Sent for billing",
                            "updated_by": str(employee_id),
                            "updated_at": _now_ist_iso(),
                            "source": "admission_edit",
                        })
                        adm.ward_status_history = ws_hist
                elif 'is_day_care' in data:
                    adm.is_day_care = get_val(data.get('is_day_care')) in [True, "true", "True", "1", 1]

                # Append to edit_history array (single source of truth)
                edit_history = _safe_list(getattr(adm, "edit_history", []))
                edit_entry = {
                    "edited_by": str(employee_id),
                    "edited_date": _now_ist_iso(),
                    "edited_reason": edit_reason,
                }
                edit_history.append(edit_entry)
                adm.edit_history       = edit_history
                adm.lastmodified_by    = employee_id
                adm.lastmodified_date  = _now_ist()
                _save_admission(adm, rd, sd, ap, extra_fields=extra_sync or None)
                return JsonResponse({"success": True, "message": "Updated successfully", "data": _build_result(adm, rd, sd, ap)})

        # ── DELETE  (legacy — kept for backward compat, uses cancel logic) ────
        elif request.method == 'DELETE':
            now_iso = _now_ist_iso()
            rd = _safe_list(adm.room_details)
            sd = _safe_list(adm.roomShitingDetails)
            ap = _safe_list(adm.advance_payments)
            for room in rd:
                if isinstance(room, dict) and room.get("is_roomActive"):
                    room["is_roomActive"] = False
                    room["is_roomCleaned"] = True
                    if not room.get("endDateTime"): room["endDateTime"] = now_iso
            for room in sd:
                if isinstance(room, dict) and room.get("is_roomActive"):
                    room["is_roomActive"] = False
                    room["is_roomCleaned"] = True
                    if not room.get("endDateTime"): room["endDateTime"] = now_iso
            adm.is_cancelled      = True
            adm.cancelled_by      = employee_id
            adm.cancelled_Reason  = "Cancelled via DELETE"
            adm.is_admitted       = False
            adm.lastmodified_by   = employee_id
            adm.lastmodified_date = _now_ist()
            _save_admission(adm, rd, sd, ap)
            return JsonResponse({"success": True, "message": "Admission cancelled successfully"})

    except Exception as e:
        traceback.print_exc()
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


# ── Advance Helpers ───────────────────────────────────────────────────────────

def _financial_year_prefix(dt=None):
    dt = _to_ist_dt(dt) or _now_ist()
    year, month = dt.year, dt.month
    fy = (
        f"{year % 100:02d}{(year + 1) % 100:02d}"
        if month >= 4
        else f"{(year - 1) % 100:02d}{year % 100:02d}"
    )
    return f"{fy}/"


def _max_sequence_for_prefix(bill_numbers, prefix):
    max_seq = 0
    for bn in bill_numbers:
        if isinstance(bn, str) and bn.startswith(prefix):
            try:
                max_seq = max(max_seq, int(bn.split('/')[-1]))
            except (ValueError, IndexError):
                continue
    return max_seq


def _generate_advance_bill_no(hospital_code=None, branch_code=None, outlet_code=None):
    """
    Continuous, FY-scoped bill number across admissions for IP Advances (e.g. 2627028226)
    using the centralized atomic MongoDB counter service.
    """
    from ..counter_service import get_next_advance_bill_no
    val = get_next_advance_bill_no()
    return str(val).replace("/", "") if val else val


def _generate_refund_bill_no(hospital_code=None, branch_code=None, outlet_code=None):
    """Separate, independent FY-scoped sequence for refund bill numbers using atomic counter (e.g. 2627000003)."""
    from ..counter_service import get_next_advance_refund_bill_no
    val = get_next_advance_refund_bill_no()
    return str(val).replace("/", "") if val else val


def _update_advance_payments(ip_number, hospital_code, branch_code, outlet_code,
                              advance_payments, employee_id, admission_id=None):
    clean_ap = advance_payments if isinstance(advance_payments, list) else _safe_list(advance_payments)
    if isinstance(clean_ap, str):
        clean_ap = _safe_list(clean_ap)
    clean_ap = make_json_serializable(clean_ap)
    if not isinstance(clean_ap, list):
        clean_ap = []

    try:
        updated = 0
        if admission_id:
            updated = Admission.objects.filter(pk=admission_id).update(
                advance_payments=clean_ap,
                lastmodified_by=employee_id,
                lastmodified_date=timezone.now(),
            )
        if not updated:
            updated = Admission.objects.filter(
                ipNumber=str(ip_number), is_admitted=True,
                hospital_code=hospital_code, branch_code=branch_code, outlet_code=outlet_code,
            ).update(
                advance_payments=clean_ap,
                lastmodified_by=employee_id,
                lastmodified_date=timezone.now(),
            )
        if not updated:
            updated = Admission.objects.filter(
                ipNumber=str(ip_number), hospital_code=hospital_code,
                branch_code=branch_code, outlet_code=outlet_code,
            ).update(
                advance_payments=clean_ap,
                lastmodified_by=employee_id,
                lastmodified_date=timezone.now(),
            )
    except Exception as e:
        print(f"[_update_advance_payments] Djongo update warning: {e}, syncing via mongo")
        updated = 1

    _sync_advance_to_mongo(ip_number, clean_ap, employee_id, admission_id=admission_id)
    return updated


def _bill_type_fields(payload):
    raw_bt = payload.get('bill_type')
    raw_btn = payload.get('billTypeNo') or payload.get('bill_type_no')
    bill_type = str(raw_bt).strip() if raw_bt not in (None, '') else "1"
    bill_type_no = str(raw_btn).strip() if raw_btn not in (None, '') else "AD01"
    return bill_type, bill_type_no


# ── Advance View ─────────────────────────────────────────────────────────────

@api_view(['GET', 'POST', 'PUT'])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def admission_advance(request, ipNumber=None):
    ensure_admission_indexes()
    try:
        employee_id   = request.data.get('auth-user-id')       or request.headers.get('auth-user-id')       or "system"
        hospital_code = request.data.get("auth-hospital-code") or request.headers.get("auth-hospital-code") or "system"
        branch_code   = request.data.get("auth-branch-code")   or request.headers.get("Branch-Code")        or "system"
        outlet_code   = (
            request.data.get('auth-outlet-code')
            or request.headers.get('Outlet-Code')
            or request.headers.get('outlet-code')
            or request.GET.get('outlet_code')
            or ""
        ).strip()
        now_iso = _now_ist_iso()

        # ── GET ───────────────────────────────────────────────────────────────
        if request.method == 'GET':
            ip_number = (ipNumber or request.GET.get("ip_number", "") or request.GET.get("ipNumber", "")).strip()
            uhid      = request.GET.get("uhid",      "").strip()
            from_date = request.GET.get("from_date", "").strip()
            to_date   = request.GET.get("to_date",   "").strip()

            if not ip_number and not uhid and not (from_date and to_date):
                return JsonResponse({'success': False, 'error': 'Provide ip_number/uhid or date range'}, status=400)

            and_clauses = [
                {"is_cancelled": {"$ne": True}}
            ]
            if hospital_code and hospital_code != "system":
                and_clauses.append({"hospital_code": hospital_code})
            if branch_code and branch_code != "system":
                and_clauses.append({"branch_code": branch_code})
            # IP advances are displayed commonly across all outlets; do not filter by outlet_code on GET

            if ip_number:
                and_clauses.append({"ipNumber": ip_number})
            if uhid:
                and_clauses.append({"uhid": uhid})
                if not ip_number and not (from_date and to_date):
                    and_clauses.append({"is_admitted": True, "is_discharged": {"$ne": True}})

            from_dt = None
            to_dt = None
            if from_date and to_date:
                try:
                    for fmt in ('%Y-%m-%d', '%d-%m-%Y', '%d/%m/%Y', '%Y/%m/%d'):
                        if not from_dt:
                            try: from_dt = datetime.strptime(from_date.strip(), fmt).date()
                            except ValueError: pass
                        if not to_dt:
                            try: to_dt = datetime.strptime(to_date.strip(), fmt).date()
                            except ValueError: pass
                    if from_dt and to_dt:
                        from_dt_utc = IST_TZ.localize(datetime.combine(from_dt, dt_time.min)).astimezone(dt_timezone.utc)
                        to_dt_utc   = IST_TZ.localize(datetime.combine(to_dt,   dt_time.max)).astimezone(dt_timezone.utc)
                        from_naive  = from_dt_utc.replace(tzinfo=None)
                        to_naive    = to_dt_utc.replace(tzinfo=None)
                        from_iso_str = from_dt.strftime('%Y-%m-%d')
                        to_iso_str   = to_dt.strftime('%Y-%m-%d')
                        and_clauses.append({
                            "$or": [
                                {"advance_payments.date": {"$gte": from_iso_str, "$lte": to_iso_str + "\uffff"}},
                                {"advance_payments.created_date": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
                                {"advance_payments.created_date": {"$gte": from_naive, "$lte": to_naive}},
                                {"advance_payments.bill_date": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
                                {"advance_payments.bill_date": {"$gte": from_naive, "$lte": to_naive}},
                            ]
                        })
                except Exception as e:
                    return JsonResponse({'success': False, 'error': f'Invalid date format: {str(e)}'}, status=400)
            else:
                and_clauses.append({"advance_payments.0": {"$exists": True}})

            q = {"$and": and_clauses} if len(and_clauses) > 1 else and_clauses[0]

            client, hms_db = _get_hms_db()
            try:
                admissions = list(hms_db["hospital_admission"].find(
                    q,
                    {"ipNumber": 1, "uhid": 1, "outlet_code": 1, "advance_payments": 1, "room_details": 1, "roomShitingDetails": 1, "roomNo": 1}
                ))
                if not admissions:
                    return JsonResponse({'success': True, 'data': [], 'count': 0})

                uhids = list({str(a.get("uhid")).strip() for a in admissions if a.get("uhid")})
                patient_map = {}
                if uhids:
                    pt_cursor = hms_db["hospital_patient"].find(
                        {"uhid": {"$in": uhids}},
                        {"uhid": 1, "salutation": 1, "firstName": 1, "lastName": 1}
                    )
                    for p in pt_cursor:
                        key = str(p.get("uhid") or "").strip().upper()
                        patient_map[key] = " ".join(filter(None, [p.get("salutation"), p.get("firstName"), p.get("lastName")])).strip()
            finally:
                if client:
                    client.close()

            advance_payments = []
            for adm in admissions:
                payments = _safe_list(adm.get("advance_payments"))
                patient_key = str(adm.get("uhid") or "").strip().upper()
                cur_room = _get_current_room(adm)
                room_str = cur_room.get("roomNo") or adm.get("roomNo") or ""
                for p in payments:
                    if not isinstance(p, dict):
                        continue
                    if p.get('status') == 'Edited':
                        continue
                    payment_mode = ""
                    if isinstance(p.get("payment_details"), dict):
                        payment_mode = p["payment_details"].get("method", "")
                    paid_date = _to_ist_iso(p.get("paid_datetime")) or ""
                    p_outlet = str(p.get("outlet_code") or adm.get("outlet_code") or "").strip()
                    p["ip_number"]    = adm.get("ipNumber")
                    p["uhid"]         = adm.get("uhid")
                    p["room"]         = room_str
                    p["patient_name"] = patient_map.get(patient_key, "")
                    p["payment_mode"] = payment_mode
                    p["paid_date"]    = paid_date
                    p["outlet_code"]  = p_outlet
                    creator_id        = p.get("created_by") or ""
                    p["created_by_name"] = _resolve_employee_name(creator_id)
                    if p.get("bill_no"):
                        p["bill_no"] = str(p["bill_no"]).replace("/", "")
                    if p.get("bill_number"):
                        p["bill_number"] = str(p["bill_number"]).replace("/", "")
                    if not isinstance(p.get("refund_details"), list):
                        p["refund_details"] = []
                    else:
                        for rd in p["refund_details"]:
                            if isinstance(rd, dict):
                                if rd.get("refund_bill_no"):
                                    rd["refund_bill_no"] = str(rd["refund_bill_no"]).replace("/", "")
                                rd_creator = rd.get("refunded_by") or rd.get("created_by") or ""
                                rd["refunded_by_name"] = _resolve_employee_name(rd_creator)
                                rd["created_by_name"]  = rd["refunded_by_name"]
                    advance_payments.append(_normalize_ist_timestamps(p))

            if from_dt and to_dt:
                try:
                    filtered = []
                    for p in advance_payments:
                        date_value = p.get('created_date') or p.get('bill_date') or p.get('date')
                        if not date_value:
                            continue
                        try:
                            ist_dt = _to_ist_dt(date_value)
                            if ist_dt is not None:
                                p_date = ist_dt.date()
                            elif isinstance(date_value, (datetime, date)):
                                p_date = date_value.date() if isinstance(date_value, datetime) else date_value
                            elif isinstance(date_value, str):
                                s_val = date_value.strip()
                                p_date = None
                                for fmt in ('%Y-%m-%d', '%d-%m-%Y', '%d/%m/%Y'):
                                    try:
                                        p_date = datetime.strptime(s_val[:10], fmt).date()
                                        break
                                    except ValueError:
                                        pass
                                if not p_date:
                                    continue
                            else:
                                continue
                            if from_dt <= p_date <= to_dt:
                                filtered.append(p)
                        except Exception:
                            continue
                    advance_payments = filtered
                except Exception as e:
                    return JsonResponse({'success': False, 'error': f'Invalid date format: {str(e)}'}, status=400)

            return JsonResponse({'success': True, 'data': make_json_serializable(advance_payments)}, encoder=MongoDjangoJSONEncoder)

        # ── Find admission for POST / PUT ─────────────────────────────────────
        target_ip = str(ipNumber or request.data.get('ipNumber') or request.data.get('ip_number') or '').strip()
        target_uhid = str(request.data.get('uhid') or '').strip()

        adm = None
        if target_ip:
            adm = Admission.objects.filter(
                ipNumber=target_ip, hospital_code=hospital_code,
                branch_code=branch_code, outlet_code=outlet_code,
            ).first()
            if not adm:
                adm = Admission.objects.filter(ipNumber=target_ip).first()

        # Only search active admission by UHID when no IP number was provided
        elif target_uhid:
            adm = Admission.objects.filter(
                uhid=target_uhid,
                is_admitted=True,
                is_discharged=False,
                is_cancelled=False,
                hospital_code=hospital_code,
                branch_code=branch_code,
                outlet_code=outlet_code,
            ).first()
            if not adm:
                adm = Admission.objects.filter(
                    uhid=target_uhid,
                    is_admitted=True,
                    is_discharged=False,
                    is_cancelled=False,
                ).first()

        if not adm:
            return JsonResponse({'success': False, 'error': f'Admission not found for {target_ip or target_uhid}'}, status=404)

        # Ensure ipNumber is the actual admission ipNumber
        ipNumber = adm.ipNumber

        # Validate active admission status for POST (adding advance)
        if request.method == 'POST':
            if not getattr(adm, 'is_admitted', False) or getattr(adm, 'is_discharged', False) or getattr(adm, 'is_cancelled', False):
                return JsonResponse({
                    'success': False,
                    'error': f'Cannot add IP advance: Patient admission {adm.ipNumber} is not active (is_admitted: true required).'
                }, status=400)

        if getattr(adm, 'is_cancelled', False):
            return JsonResponse({'success': False, 'error': f'Admission {adm.ipNumber} has been cancelled.'}, status=400)

        ap = _safe_list(adm.advance_payments)

        # ── POST — create new advance ─────────────────────────────────────────
        if request.method == 'POST':
            amount = request.data.get('advance_amount')
            if amount is None or str(amount).strip() == '':
                return JsonResponse({'success': False, 'error': 'advance_amount is required'}, status=400)

            try:
                adv_amt = float(amount)
            except (ValueError, TypeError):
                return JsonResponse({'success': False, 'error': 'Invalid numeric value for advance_amount'}, status=400)

            if adv_amt <= 0:
                return JsonResponse({'success': False, 'error': 'advance_amount must be greater than 0'}, status=400)

            ip_adv_raw = request.data.get('ip_advance')
            bill_adv_raw = request.data.get('billing_advance')
            has_ip = ip_adv_raw is not None and str(ip_adv_raw).strip() != ''
            has_bill = bill_adv_raw is not None and str(bill_adv_raw).strip() != ''

            if has_ip or has_bill:
                try:
                    ip_adv = float(ip_adv_raw) if has_ip else 0.0
                    bill_adv = float(bill_adv_raw) if has_bill else 0.0
                except (ValueError, TypeError):
                    return JsonResponse({'success': False, 'error': 'Invalid numeric values for advance split amounts'}, status=400)

                if has_ip and not has_bill:
                    bill_adv = max(0.0, round(adv_amt - ip_adv, 2))
                elif has_bill and not has_ip:
                    ip_adv = max(0.0, round(adv_amt - bill_adv, 2))
                elif abs((ip_adv + bill_adv) - adv_amt) > 0.01:
                    return JsonResponse({'success': False, 'error': f'Sum of IP Advance (₹{ip_adv:.2f}) and Billing Advance (₹{bill_adv:.2f}) must equal Advance Amount (₹{adv_amt:.2f})'}, status=400)
            else:
                ip_adv = adv_amt
                bill_adv = 0.0

            bill_type, bill_type_no = _bill_type_fields(request.data)

            adv_bill_no = _generate_advance_bill_no(hospital_code, branch_code, outlet_code)
            creator_name = _resolve_employee_name(employee_id)
            cur_r = _get_current_room(adm.__dict__ if hasattr(adm, '__dict__') else adm)
            room_str = cur_r.get("roomNo") or getattr(adm, "roomNo", "") or ""
            new_entry = {
                "advance_id":       f"ADV{len(ap) + 1}",
                "bill_no":          adv_bill_no,
                "bill_number":      adv_bill_no,
                "bill_type":        bill_type,
                "billTypeNo":       bill_type_no,
                "outlet_code":      outlet_code or getattr(adm, "outlet_code", "") or "",
                "date":             request.data.get('date', now_iso[:10]),
                "bill_date":        now_iso,
                "advance_amount":   adv_amt,
                "ip_advance":       ip_adv,
                "billing_advance":  bill_adv,
                "is_advanceActive": True,
                "status":           "Pending",
                "created_by":       employee_id,
                "created_by_name":  creator_name,
                "created_date":     now_iso,
                "is_refund":        False,
                "refund_details":   [],
                "patient_name":     getattr(adm, "patient_name", "") or "",
                "uhid":             str(adm.uhid),
                "ip_number":        str(adm.ipNumber),
                "room":             room_str,
            }
            ap.append(new_entry)
            _update_advance_payments(ipNumber, hospital_code, branch_code, outlet_code, ap, employee_id, admission_id=adm.pk)
            return JsonResponse({'success': True, 'data': make_json_serializable(new_entry)}, status=201, encoder=MongoDjangoJSONEncoder)

        # ── PUT ───────────────────────────────────────────────────────────────
        elif request.method == 'PUT':
            action     = str(request.data.get('action', '') or '').strip()
            advance_id = str(request.data.get('advance_id', '') or '').strip()

            if not advance_id:
                return JsonResponse({'success': False, 'error': 'advance_id is required'}, status=400)

            entry = next((a for a in ap if a.get('advance_id') == advance_id), None)
            if not entry:
                return JsonResponse({'success': False, 'error': f'Advance entry "{advance_id}" not found'}, status=404)

            # ── cancel ──────────────────────────────────────────────────────
            if action == 'cancel':
                if not entry.get('is_advanceActive'):
                    return JsonResponse({'success': False, 'error': 'Advance is already inactive'}, status=400)
                if entry.get('status') == 'Cancelled':
                    return JsonResponse({'success': False, 'error': 'Advance is already cancelled'}, status=400)
                entry['is_advanceActive'] = False
                entry['status']           = 'Cancelled'
                entry['cancelled_by']     = employee_id
                entry['cancelled_date']   = now_iso
                _update_advance_payments(ipNumber, hospital_code, branch_code, outlet_code, ap, employee_id, admission_id=adm.pk)
                return JsonResponse({'success': True, 'data': make_json_serializable(entry)}, encoder=MongoDjangoJSONEncoder)

            # ── refund — full amount only, single refund record, status -> Refunded ──
            elif action == 'refund':
                current_status = entry.get('status')
                if current_status != 'Paid':
                    return JsonResponse(
                        {'success': False, 'error': f"Refund is only allowed for Paid advances. Current status: '{current_status}'"},
                        status=400,
                    )
                if entry.get('is_refund'):
                    return JsonResponse({'success': False, 'error': 'This advance has already been refunded'}, status=400)

                advance_total = float(entry.get('advance_amount', 0))
                raw_refund = request.data.get('refund_amount', advance_total)
                try:
                    refund_amount = float(raw_refund)
                except (TypeError, ValueError):
                    return JsonResponse({'success': False, 'error': 'refund_amount must be a valid number'}, status=400)

                if abs(refund_amount - advance_total) > 0.001:
                    return JsonResponse(
                        {'success': False, 'error': f"Partial refunds are not allowed. Refund amount must equal the full advance amount of ₹{advance_total:.2f}"},
                        status=400,
                    )

                refund_bill_type, refund_bill_type_no = _bill_type_fields(request.data)
                if request.data.get('bill_type') in (None, ''):
                    refund_bill_type = str(entry.get('bill_type') or "1")
                if not (request.data.get('billTypeNo') or request.data.get('bill_type_no')):
                    refund_bill_type_no = str(entry.get('billTypeNo') or "AD01")

                refund_bill_no = _generate_refund_bill_no(hospital_code, branch_code, outlet_code)
                if refund_bill_no:
                    refund_bill_no = str(refund_bill_no).replace('/', '')

                # 1) Persist refund record in its table
                orig_adv_bno = str(entry.get('bill_no') or entry.get('bill_number') or '').replace('/', '')
                refund_row = IpAdvance_Refund.objects.create(
                    refund_bill_no=refund_bill_no,
                    refund_date=timezone.now(),
                    refund_amount=refund_amount,
                    bill_no=orig_adv_bno,
                    ip_number=str(ipNumber),
                    uhid=str(adm.uhid),
                    advance_amount=advance_total,
                    remarks=request.data.get('remarks', ''),
                    bill_type=str(refund_bill_type),
                    billTypeNo=refund_bill_type_no,
                    status="Pending",
                    hospital_code=hospital_code,
                    branch_code=branch_code,
                    outlet_code=outlet_code,
                    created_by=employee_id,
                    created_date=timezone.now(),
                    lastmodified_by=employee_id,
                    lastmodified_date=timezone.now(),
                )

                # 2) Lightweight copy on advance entry
                creator_name = _resolve_employee_name(employee_id)
                cur_r = _get_current_room(adm.__dict__ if hasattr(adm, '__dict__') else adm)
                room_str = cur_r.get("roomNo") or getattr(adm, "roomNo", "") or ""
                refund_record = {
                    "refund_id":        str(refund_row.pk),
                    "refund_bill_no":   refund_bill_no,
                    "refunded_amount":  f"{refund_amount:.2f}",
                    "refunded_date":    now_iso,
                    "refunded_by":      employee_id,
                    "refunded_by_name": creator_name,
                    "created_by":       employee_id,
                    "created_by_name":  creator_name,
                    "payment_mode":     request.data.get('payment_mode', 'Cash'),
                    "remarks":          request.data.get('remarks', ''),
                    "bill_type":        refund_bill_type,
                    "billTypeNo":       refund_bill_type_no,
                }
                entry['refund_details']     = [refund_record]
                entry['is_refund']          = True
                entry['status']             = 'Refunded'
                entry['is_advanceActive']   = False
                entry['fully_refunded_date'] = now_iso

                _update_advance_payments(ipNumber, hospital_code, branch_code, outlet_code, ap, employee_id, admission_id=adm.pk)

                return JsonResponse({
                    'success': True,
                    'data': make_json_serializable({
                        'advance_entry':    entry,
                        'refund_record':    refund_record,
                        'refund_bill_no':   refund_bill_no,
                        'created_by':       employee_id,
                        'created_by_name':  creator_name,
                        'refunded_by':      employee_id,
                        'refunded_by_name': creator_name,
                        'patient_name':     getattr(adm, "patient_name", "") or "",
                        'uhid':             str(adm.uhid),
                        'ip_number':        str(adm.ipNumber),
                        'room':             room_str,
                    }),
                }, encoder=MongoDjangoJSONEncoder)

            # ── edit (only while Pending) ──────────────────────────────────
            else:
                amount = request.data.get('advance_amount')
                if not amount:
                    return JsonResponse({'success': False, 'error': 'advance_amount is required'}, status=400)
                if entry.get('status') != 'Pending':
                    return JsonResponse({'success': False, 'error': f"Cannot edit — status is '{entry.get('status')}'"}, status=400)

                bill_type, bill_type_no = _bill_type_fields(request.data)
                if request.data.get('bill_type') in (None, ''):
                    bill_type = str(entry.get('bill_type') or "1")
                if not (request.data.get('billTypeNo') or request.data.get('bill_type_no')):
                    bill_type_no = str(entry.get('billTypeNo') or "AD01")

                original_bill_no = entry.get('bill_no')
                entry['is_advanceActive'] = False
                entry['status']           = 'Edited'
                entry['edited_by']        = employee_id
                entry['edited_date']      = now_iso

                new_entry = {
                    "advance_id":       f"ADV{len(ap) + 1}",
                    "bill_no":          original_bill_no,
                    "bill_number":      original_bill_no,
                    "bill_type":        bill_type,
                    "billTypeNo":       bill_type_no,
                    "date":             request.data.get('date', now_iso[:10]),
                    "bill_date":        now_iso,
                    "advance_amount":   float(amount),
                    "ip_advance":       float(request.data.get('ip_advance',      0)),
                    "billing_advance":  float(request.data.get('billing_advance', 0)),
                    "is_advanceActive": True,
                    "status":           "Pending",
                    "created_by":       employee_id,
                    "created_date":     now_iso,
                    "edited_from":      advance_id,
                    "is_refund":        False,
                    "refund_details":   [],
                }
                ap.append(new_entry)
                _update_advance_payments(ipNumber, hospital_code, branch_code, outlet_code, ap, employee_id, admission_id=adm.pk)
                return JsonResponse({
                    'success': True,
                    'data': make_json_serializable({'original': entry, 'new_entry': new_entry}),
                }, encoder=MongoDjangoJSONEncoder)

    except Exception as e:
        traceback.print_exc()
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


@api_view(['GET'])
@permission_classes([AllowAny])
def ip_advance_refunds_list(request):
    """
    Returns list of IP Advance refunds with patient name, room, and full refund details.
    """
    ensure_admission_indexes()
    try:
        hospital_code = request.data.get("auth-hospital-code") or request.headers.get("auth-hospital-code") or request.GET.get("hospital_code") or "system"
        branch_code   = request.data.get("auth-branch-code")   or request.headers.get("Branch-Code")        or request.GET.get("branch_code") or "system"
        outlet_code   = (
            request.data.get("auth-outlet-code")
            or request.headers.get("Outlet-Code")
            or request.headers.get("outlet-code")
            or request.GET.get("outlet_code")
            or ""
        ).strip()
        from_date     = request.GET.get("from_date", "").strip()
        to_date       = request.GET.get("to_date",   "").strip()

        client, hms_db = _get_hms_db()
        q = {}
        if hospital_code and hospital_code != "system": q["hospital_code"] = hospital_code
        if branch_code and branch_code != "system":     q["branch_code"]   = branch_code
        # IP refunds are displayed commonly across all outlets; do not filter by outlet_code on GET

        from_dt = None
        to_dt = None
        if from_date and to_date:
            try:
                for fmt in ('%Y-%m-%d', '%d-%m-%Y', '%d/%m/%Y', '%Y/%m/%d'):
                    if not from_dt:
                        try: from_dt = datetime.strptime(from_date.strip(), fmt).date()
                        except ValueError: pass
                    if not to_dt:
                        try: to_dt = datetime.strptime(to_date.strip(), fmt).date()
                        except ValueError: pass
                if from_dt and to_dt:
                    from_dt_utc = IST_TZ.localize(datetime.combine(from_dt, dt_time.min)).astimezone(dt_timezone.utc)
                    to_dt_utc   = IST_TZ.localize(datetime.combine(to_dt,   dt_time.max)).astimezone(dt_timezone.utc)
                    from_naive  = from_dt_utc.replace(tzinfo=None)
                    to_naive    = to_dt_utc.replace(tzinfo=None)
                    q["$or"] = [
                        {"refund_date": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
                        {"refund_date": {"$gte": from_naive, "$lte": to_naive}},
                        {"created_date": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
                        {"created_date": {"$gte": from_naive, "$lte": to_naive}},
                    ]
            except Exception:
                pass

        refund_docs = list(hms_db["hospital_ipadvance_refund"].find(q).sort("refund_date", -1))

        uhids = list(set([str(r.get("uhid")).strip() for r in refund_docs if r.get("uhid")]))
        patient_map = {}
        if uhids:
            for p in hms_db["hospital_patient"].find({"uhid": {"$in": uhids}}, {"uhid": 1, "salutation": 1, "firstName": 1, "lastName": 1, "patientname": 1, "name": 1}):
                u = str(p.get("uhid") or "").strip().upper()
                name = " ".join(filter(None, [p.get("salutation"), p.get("firstName"), p.get("lastName")])).strip()
                if not name:
                    name = p.get("patientname") or p.get("name") or ""
                if name:
                    patient_map[u] = name

            missing = [u for u in uhids if u.upper() not in patient_map]
            if missing:
                for p in hms_db["hospital_patientregistration"].find({"uhid": {"$in": missing}}, {"uhid": 1, "patientname": 1, "name": 1}):
                    u = str(p.get("uhid") or "").strip().upper()
                    name = p.get("patientname") or p.get("name") or ""
                    if name:
                        patient_map[u] = name

        adm_map = {}
        ip_numbers = list(set([str(r.get("ip_number")) for r in refund_docs if r.get("ip_number")]))
        if ip_numbers:
            for a in hms_db["hospital_admission"].find({"ipNumber": {"$in": ip_numbers}}, {"ipNumber": 1, "roomNo": 1, "room_details": 1, "patient_name": 1, "patientName": 1}):
                ip = str(a.get("ipNumber") or "").strip()
                cur_r = _get_current_room(a)
                adm_map[ip] = {
                    "room": cur_r.get("roomNo") or a.get("roomNo") or "",
                    "patient_name": a.get("patient_name") or a.get("patientName") or ""
                }

        res_list = []
        for r in refund_docs:
            if from_dt and to_dt:
                r_dt_val = r.get("refund_date") or r.get("created_date")
                r_ist = _to_ist_dt(r_dt_val)
                if r_ist:
                    if not (from_dt <= r_ist.date() <= to_dt):
                        continue
                elif isinstance(r_dt_val, (datetime, date)):
                    r_date = r_dt_val.date() if isinstance(r_dt_val, datetime) else r_dt_val
                    if not (from_dt <= r_date <= to_dt):
                        continue
                else:
                    continue
            r_dict = _normalize_ist_timestamps(r)
            u = str(r_dict.get("uhid") or "").strip().upper()
            ip = str(r_dict.get("ip_number") or "").strip()
            adm_info = adm_map.get(ip, {})
            r_dict["patient_name"] = patient_map.get(u) or adm_info.get("patient_name") or ""
            r_dict["room"]         = adm_info.get("room") or ""
            if r_dict.get("refund_bill_no"):
                r_dict["refund_bill_no"] = str(r_dict["refund_bill_no"]).replace("/", "")
            if r_dict.get("bill_no"):
                r_dict["bill_no"] = str(r_dict["bill_no"]).replace("/", "")
            ref_creator = r_dict.get("created_by") or r_dict.get("refunded_by") or ""
            r_dict["created_by_name"]  = _resolve_employee_name(ref_creator)
            r_dict["refunded_by_name"] = r_dict["created_by_name"]
            res_list.append(r_dict)

        if client:
            client.close()

        return JsonResponse({'success': True, 'data': make_json_serializable(res_list)}, encoder=MongoDjangoJSONEncoder)
    except Exception as e:
        traceback.print_exc()
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


# ─────────────────────────────────────────────────────────────────────────────
# GET  /today-registered-patients/ or /admission-requests/
# ─────────────────────────────────────────────────────────────────────────────
def _clean_doc_name(doc_name):
    if not doc_name:
        return ""
    name = str(doc_name).strip()
    clean = re.sub(r'^(dr\.?\s*)+', '', name, flags=re.IGNORECASE).strip()
    if not clean:
        return name
    if clean.upper().startswith("R."):
        return "DR." + clean[2:]
    return f"DR. {clean}"


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def today_registered_patients(request):
    """
    Returns registered patients / admission requests.
    Supports filtering by date (defaults to today), search (UHID/name/doctor/mobile),
    and doctor.
    """
    try:
        hospital_code = request.data.get("auth-hospital-code") or request.headers.get("auth-hospital-code") or "system"
        branch_code   = request.data.get("auth-branch-code")   or request.headers.get("Branch-Code")        or "system"

        date_str = (request.GET.get('date') or '').strip()
        search_query = (request.GET.get('search') or '').strip()
        doctor_query = (request.GET.get('doctor') or '').strip()
        limit_val = int(request.GET.get('limit') or 200)

        # Default date to today's IST date if not specified
        if not date_str or date_str.lower() == 'today':
            date_str = _now_ist().date().strftime("%Y-%m-%d")

        client, hms_db = _get_hms_db()
        try:
            # Build emp_map for resolving employeeId -> employeeName from Global db
            emp_map = {}
            try:
                global_db = client['Global']
                for doc in global_db['backend_diagnostics_profile'].find({}, {"employeeId": 1, "employeeName": 1}):
                    e_id = str(doc.get("employeeId") or "").strip()
                    e_name = doc.get("employeeName")
                    if e_id and e_name:
                        emp_map[e_id] = e_name
            except Exception as e:
                pass

            patient_map = {}

            # 1. Fetch patients registered on target date from hospital_patient
            p_filter = {}
            if date_str != 'all':
                target_dt = None
                for fmt in ('%Y-%m-%d', '%d-%m-%Y', '%d/%m/%Y', '%Y/%m/%d'):
                    try:
                        target_dt = datetime.strptime(date_str, fmt).date()
                        break
                    except ValueError:
                        pass
                if target_dt:
                    start_dt = IST_TZ.localize(datetime.combine(target_dt, dt_time.min)).astimezone(dt_timezone.utc)
                    end_dt   = IST_TZ.localize(datetime.combine(target_dt, dt_time.max)).astimezone(dt_timezone.utc)
                    t_str_iso = target_dt.strftime("%Y-%m-%d")
                    p_filter["$or"] = [
                        {"registration_date": t_str_iso},
                        {"registration_date": date_str},
                        {"created_date": {"$gte": start_dt, "$lte": end_dt}},
                        {"created_date": {"$gte": start_dt.replace(tzinfo=None), "$lte": end_dt.replace(tzinfo=None)}}
                    ]
                else:
                    p_filter["registration_date"] = date_str

            if hospital_code and hospital_code != "system":
                p_filter["hospital_code"] = hospital_code
            if branch_code and branch_code != "system":
                p_filter["branch_code"] = branch_code

            patients_cursor = hms_db["hospital_patient"].find(p_filter).sort([("created_date", -1)]).limit(limit_val)
            for p in patients_cursor:
                u = str(p.get("uhid") or "").strip()
                if not u:
                    continue
                first_name = (p.get("firstName") or "").strip()
                last_name = (p.get("lastName") or "").strip()
                sal = (p.get("salutation") or "").strip()
                full_name = " ".join([x for x in [sal, first_name, last_name] if x]).strip() or first_name or u

                raw_doc = p.get("doctorName") or p.get("doctor") or ""
                doc_resolved = _clean_doc_name(emp_map.get(str(raw_doc).strip(), raw_doc))

                c_dt = p.get("created_date")
                reg_time = ""
                c_dt_ist = _to_ist_dt(c_dt)
                if c_dt_ist is not None:
                    reg_time = c_dt_ist.strftime("%I:%M %p")

                patient_map[u] = {
                    "uhid": u,
                    "patientName": full_name,
                    "salutation": sal,
                    "firstName": first_name,
                    "lastName": last_name,
                    "doctor": doc_resolved,
                    "doctorId": p.get("doctor_id") or p.get("doctorId") or "",
                    "age": p.get("age") or "",
                    "age_type": p.get("age_type") or "Y",
                    "gender": p.get("gender") or "",
                    "mobile": p.get("mobilePhone") or p.get("phone") or "",
                    "registrationDate": p.get("registration_date") or date_str,
                    "registrationTime": reg_time,
                    "customerType": p.get("customer_type") or p.get("customerType") or "General",
                    "company_name": p.get("company_name") or p.get("companyName") or "",
                    "is_admitted": False,
                    "ipNumber": "",
                }

            # 2. Also check hospital_billing for outpatient visits on date_str
            if date_str != 'all':
                try:
                    target_dt = datetime.strptime(date_str, "%Y-%m-%d").date()
                    start_dt = IST_TZ.localize(datetime.combine(target_dt, dt_time.min)).astimezone(dt_timezone.utc)
                    end_dt = IST_TZ.localize(datetime.combine(target_dt, dt_time.max)).astimezone(dt_timezone.utc)
                    bills_cursor = hms_db["hospital_billing"].find({
                        "billed_date": {"$gte": start_dt, "$lte": end_dt}
                    }).sort([("billed_date", -1)]).limit(limit_val)

                    bill_pids = []
                    bill_records = []
                    for b in bills_cursor:
                        pid = b.get("patient_id")
                        if pid is not None:
                            bill_pids.append(pid)
                            bill_records.append(b)

                    if bill_pids:
                        bill_patients = {
                            p.get("id"): p
                            for p in hms_db["hospital_patient"].find({"id": {"$in": bill_pids}})
                        }
                        for b in bill_records:
                            p = bill_patients.get(b.get("patient_id"))
                            if not p:
                                continue
                            u = str(p.get("uhid") or "").strip()
                            if not u:
                                continue

                            first_name = (p.get("firstName") or "").strip()
                            last_name = (p.get("lastName") or "").strip()
                            sal = (p.get("salutation") or "").strip()
                            full_name = " ".join([x for x in [sal, first_name, last_name] if x]).strip() or first_name or u

                            raw_doc = b.get("doctor_id") or p.get("doctorName") or ""
                            doc_resolved = _clean_doc_name(emp_map.get(str(raw_doc).strip(), raw_doc))

                            b_dt = b.get("billed_date")
                            reg_time = ""
                            b_dt_ist = _to_ist_dt(b_dt)
                            if b_dt_ist is not None:
                                reg_time = b_dt_ist.strftime("%I:%M %p")

                            if u in patient_map:
                                if doc_resolved:
                                    patient_map[u]["doctor"] = doc_resolved
                                    patient_map[u]["doctorId"] = str(b.get("doctor_id") or "")
                                if reg_time:
                                    patient_map[u]["registrationTime"] = reg_time
                            else:
                                patient_map[u] = {
                                    "uhid": u,
                                    "patientName": full_name,
                                    "salutation": sal,
                                    "firstName": first_name,
                                    "lastName": last_name,
                                    "doctor": doc_resolved,
                                    "doctorId": str(b.get("doctor_id") or ""),
                                    "age": p.get("age") or "",
                                    "age_type": p.get("age_type") or "Y",
                                    "gender": p.get("gender") or "",
                                    "mobile": p.get("mobilePhone") or p.get("phone") or "",
                                    "registrationDate": date_str,
                                    "registrationTime": reg_time,
                                    "customerType": p.get("customer_type") or p.get("customerType") or "General",
                                    "company_name": p.get("company_name") or p.get("companyName") or "",
                                    "is_admitted": False,
                                    "ipNumber": "",
                                }
                except Exception as ex:
                    pass

            # 3. If a search query is provided and we have few/no results, search directly in hospital_patient
            if search_query and len(patient_map) < 10:
                s_rgx = {"$regex": re.escape(search_query), "$options": "i"}
                sq_filter = {
                    "$or": [
                        {"uhid": s_rgx},
                        {"firstName": s_rgx},
                        {"lastName": s_rgx},
                        {"mobilePhone": s_rgx},
                        {"doctorName": s_rgx},
                    ]
                }
                extra_patients = hms_db["hospital_patient"].find(sq_filter).sort([("created_date", -1)]).limit(50)
                for p in extra_patients:
                    u = str(p.get("uhid") or "").strip()
                    if not u or u in patient_map:
                        continue
                    first_name = (p.get("firstName") or "").strip()
                    last_name = (p.get("lastName") or "").strip()
                    sal = (p.get("salutation") or "").strip()
                    full_name = " ".join([x for x in [sal, first_name, last_name] if x]).strip() or first_name or u
                    raw_doc = p.get("doctorName") or p.get("doctor") or ""
                    doc_resolved = _clean_doc_name(emp_map.get(str(raw_doc).strip(), raw_doc))

                    patient_map[u] = {
                        "uhid": u,
                        "patientName": full_name,
                        "salutation": sal,
                        "firstName": first_name,
                        "lastName": last_name,
                        "doctor": doc_resolved,
                        "doctorId": p.get("doctor_id") or p.get("doctorId") or "",
                        "age": p.get("age") or "",
                        "age_type": p.get("age_type") or "Y",
                        "gender": p.get("gender") or "",
                        "mobile": p.get("mobilePhone") or p.get("phone") or "",
                        "registrationDate": p.get("registration_date") or "",
                        "registrationTime": "",
                        "customerType": p.get("customer_type") or p.get("customerType") or "General",
                        "company_name": p.get("company_name") or p.get("companyName") or "",
                        "is_admitted": False,
                        "ipNumber": "",
                    }

            # 4. Check active admission status for all gathered UHIDs
            uhids_list = list(patient_map.keys())
            if uhids_list:
                adm_cursor = hms_db["hospital_admission"].find({
                    "uhid": {"$in": uhids_list},
                    "is_cancelled": {"$ne": True},
                    "$or": [
                        {"is_admitted": True, "is_discharged": {"$ne": True}},
                        {"is_discharged": False}
                    ]
                })
                for adm in adm_cursor:
                    adm_u = str(adm.get("uhid") or "").strip()
                    for k in patient_map:
                        if k.lower() == adm_u.lower():
                            patient_map[k]["is_admitted"] = True
                            patient_map[k]["ipNumber"] = adm.get("ipNumber") or ""

            results = list(patient_map.values())

            # Filter by search_query in-memory if needed
            if search_query:
                sq_lower = search_query.lower()
                results = [
                    r for r in results
                    if sq_lower in r["uhid"].lower()
                    or sq_lower in r["patientName"].lower()
                    or sq_lower in r["doctor"].lower()
                    or sq_lower in r["mobile"].lower()
                ]

            # Filter by doctor if specified
            if doctor_query and doctor_query != "ALL":
                doc_lower = doctor_query.lower()
                results = [
                    r for r in results
                    if doc_lower in r["doctor"].lower() or (r["doctorId"] and doc_lower == str(r["doctorId"]).lower())
                ]

            return Response({
                "success": True,
                "date": date_str,
                "total": len(results),
                "data": results,
            }, status=200)

        finally:
            if client:
                client.close()

    except Exception as e:
        traceback.print_exc()
        return Response({"success": False, "error": str(e)}, status=500)


def _resolve_current_room(admission):
    """Return (roomNo, bedNo) prioritizing active room shiftings over initial room_details."""
    shiftings = _safe_list(admission.get("roomShitingDetails"))
    for s in reversed(shiftings):
        if isinstance(s, dict) and s.get("is_roomActive"):
            return str(s.get("newRoomNo") or s.get("roomNo") or ""), str(s.get("newBedNo") or s.get("bedNo") or "")

    room_details = _safe_list(admission.get("room_details"))
    for r in reversed(room_details):
        if isinstance(r, dict) and r.get("is_roomActive"):
            return str(r.get("roomNo") or ""), str(r.get("bedNo") or "")
    if room_details and isinstance(room_details[-1], dict):
        return str(room_details[-1].get("roomNo") or ""), str(room_details[-1].get("bedNo") or "")
    return "", ""


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def admitted_patients(request):
    """
    Returns currently admitted patients (is_admitted: True, is_discharged != True,
    is_cancelled != True) for quick access in IP Advance & Room Shifting.
    Supports optional `date` ("all" default, "today", or "YYYY-MM-DD"),
    `search` (UHID / IP Number / Patient Name / Doctor / Room / Mobile),
    and `limit` (default 500).
    """
    ensure_admission_indexes()
    try:
        hospital_code = request.data.get("auth-hospital-code") or request.headers.get("auth-hospital-code") or "system"
        branch_code   = request.data.get("auth-branch-code")   or request.headers.get("Branch-Code")        or "system"

        date_str = (request.GET.get("date") or "all").strip()
        search_query = (request.GET.get("search") or "").strip()
        try:
            limit_val = min(max(int(request.GET.get("limit") or 500), 1), 1000)
        except (TypeError, ValueError):
            limit_val = 500

        target_date_obj = None
        if date_str and date_str.lower() != "all":
            if date_str.lower() == "today":
                target_date_obj = _now_ist().date()
            else:
                for fmt in ('%Y-%m-%d', '%d-%m-%Y', '%d/%m/%Y', '%Y/%m/%d'):
                    try:
                        target_date_obj = datetime.strptime(date_str, fmt).date()
                        break
                    except ValueError:
                        pass

        client, hms_db = _get_hms_db()
        try:
            adm_filter = {
                "is_admitted": True,
                "is_discharged": {"$ne": True},
                "is_cancelled": {"$ne": True},
            }
            if target_date_obj:
                start_utc = IST_TZ.localize(datetime.combine(target_date_obj, dt_time.min)).astimezone(dt_timezone.utc)
                end_utc   = IST_TZ.localize(datetime.combine(target_date_obj, dt_time.max)).astimezone(dt_timezone.utc)
                adm_filter["$or"] = [
                    {"admissionDateTime": {"$gte": start_utc, "$lte": end_utc}},
                    {"admissionDateTime": {"$gte": start_utc.replace(tzinfo=None), "$lte": end_utc.replace(tzinfo=None)}},
                ]
            if hospital_code and hospital_code != "system":
                adm_filter["hospital_code"] = hospital_code
            if branch_code and branch_code != "system":
                adm_filter["branch_code"] = branch_code

            admissions = list(
                hms_db["hospital_admission"]
                .find(adm_filter)
                .sort([("admissionDateTime", -1), ("_id", -1)])
                .limit(limit_val)
            )

            uhids = list({str(a.get("uhid") or "").strip() for a in admissions if a.get("uhid")})
            patient_map = {}
            if uhids:
                for p in hms_db["hospital_patient"].find({"uhid": {"$in": uhids}}):
                    u = str(p.get("uhid") or "").strip()
                    if u:
                        patient_map[u] = p

            emp_map = {}
            try:
                global_db = client["Global"]
                for doc in global_db["backend_diagnostics_profile"].find({}, {"employeeId": 1, "employeeName": 1}):
                    e_id = str(doc.get("employeeId") or "").strip()
                    e_name = doc.get("employeeName")
                    if e_id and e_name:
                        emp_map[e_id] = e_name
            except Exception:
                pass

            ins_map = {}
            ins_ids = list({str(a.get("insurance_id") or "").strip() for a in admissions if a.get("insurance_id")})
            if ins_ids:
                for ins in hms_db["hospital_insuranceprovider"].find({"insurance_id": {"$in": ins_ids}}, {"insurance_id": 1, "company_name": 1}):
                    iid = str(ins.get("insurance_id") or "").strip()
                    cname = str(ins.get("company_name") or "").strip()
                    if iid and cname:
                        ins_map[iid] = cname

            today_ist_date = _now_ist().date()
            results = []
            for a in admissions:
                u = str(a.get("uhid") or "").strip()
                ip_no = str(a.get("ipNumber") or "").strip()
                if not u and not ip_no:
                    continue

                p = patient_map.get(u, {})
                sal = str(p.get("salutation") or a.get("salutation") or "").strip()
                fname = str(p.get("firstName") or a.get("firstName") or "").strip()
                mname = str(p.get("middleName") or a.get("middleName") or "").strip()
                lname = str(p.get("lastName") or a.get("lastName") or "").strip()
                full_name = " ".join(x for x in [sal, fname, mname, lname] if x).strip() or str(a.get("patientName") or u)

                raw_doc = str(a.get("admittingDoctor") or "").strip()
                doc_resolved = _clean_doc_name(emp_map.get(raw_doc, raw_doc))

                room_no, bed_no = _resolve_current_room(a)

                adm_dt_ist = _to_ist_dt(a.get("admissionDateTime"))
                adm_date_iso = adm_dt_ist.strftime("%Y-%m-%d") if adm_dt_ist else ""
                adm_date_disp = adm_dt_ist.strftime("%d-%m-%Y") if adm_dt_ist else ""
                adm_time_disp = adm_dt_ist.strftime("%I:%M %p") if adm_dt_ist else ""
                adm_dt_disp = adm_dt_ist.strftime("%d-%m-%Y %I:%M %p") if adm_dt_ist else ""

                if target_date_obj:
                    if not adm_dt_ist or adm_dt_ist.date() != target_date_obj:
                        continue

                total_days = max(1, (today_ist_date - adm_dt_ist.date()).days) if adm_dt_ist else 1

                # Customer type and insurance MUST strictly originate from the admission collection
                cust_type = str(a.get("customerType") or a.get("customer_type") or "General").strip()
                is_ins = cust_type.upper() == "INSURANCE"
                adm_code = str(a.get("company_code") or a.get("insurance_id") or "").strip()
                company = str(
                    a.get("insurance_company") or a.get("insuranceCompanyName") or a.get("companyName") or a.get("company_name") or (ins_map.get(adm_code, "") if adm_code else "")
                ).strip() if is_ins else ""

                addr = str(
                    p.get("permanent_address") or p.get("address") or a.get("permanent_address") or ""
                ).strip()
                if not addr:
                    addr = ", ".join(x for x in [p.get("area"), p.get("city"), p.get("state"), p.get("zipcode")] if x)

                mobile = str(p.get("mobilePhone") or p.get("phone") or a.get("mobilePhone") or "").strip()

                row = {
                    "uhid": u,
                    "ipNumber": ip_no,
                    "ipserial_number": str(a.get("ipserial_number") or ""),
                    "patientName": full_name,
                    "age": p.get("age") or a.get("age") or "",
                    "age_type": p.get("age_type") or a.get("age_type") or "Y",
                    "gender": p.get("gender") or a.get("gender") or "",
                    "mobile": mobile,
                    "address": addr,
                    "doctor": doc_resolved,
                    "admittingDoctor": doc_resolved,
                    "admittingDoctorName": doc_resolved,
                    "admittingDoctorId": raw_doc,
                    "department": str(a.get("department") or ""),
                    "roomNo": room_no,
                    "bedNo": bed_no,
                    "wardStatus": str(a.get("ward_status") or ""),
                    "customerType": cust_type,
                    "company": company,
                    "admissionDate": adm_date_iso,
                    "admissionDateDisplay": adm_date_disp,
                    "admissionTime": adm_time_disp,
                    "admissionDateTime": adm_dt_disp,
                    "total_days": total_days,
                    "is_admitted": True,
                }
                results.append(row)

            if search_query:
                sq = search_query.lower()
                results = [
                    r for r in results
                    if sq in r["uhid"].lower()
                    or sq in r["ipNumber"].lower()
                    or sq in r["patientName"].lower()
                    or sq in r["doctor"].lower()
                    or sq in r["mobile"].lower()
                    or sq in r["roomNo"].lower()
                ]

            return Response({
                "success": True,
                "date": target_date_obj.strftime("%Y-%m-%d") if target_date_obj else "all",
                "total": len(results),
                "data": results,
            }, status=200)
        finally:
            if client:
                client.close()
    except Exception as e:
        traceback.print_exc()
        return Response({"success": False, "error": str(e)}, status=500)
