import os
import re
import datetime as _dt_module
from datetime import date as _date, datetime as _datetime, time as _time
import json as _json
from decimal import Decimal, InvalidOperation

import django.db.models.fields.json as _json_fields

# Safe JSONField converter for Djongo / PyMongo — prevents "TypeError: must be str, bytes or bytearray, not list"
def _safe_from_db_value(self, value, expression, connection):
    if value is None:
        return value
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        try:
            return _json.loads(value, cls=self.decoder)
        except Exception:
            return value
    return value

_json_fields.JSONField.from_db_value = _safe_from_db_value

from pymongo import MongoClient

try:
    from bson import Decimal128, ObjectId
    _HAS_DECIMAL128 = True
except ImportError:
    _HAS_DECIMAL128 = False

from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework import status
from django.http import JsonResponse
import traceback
import requests
import re
import logging
from datetime import timedelta

logger = logging.getLogger(__name__)

from pyauth.auth import HasRoleAndDataPermission
from ..models import Patient, Admission, DischargeBilling, PatientNextVisitLog, Billing


def _normalize_guardian_type(g_type, pt_dict=None):
    t = str(g_type or "").strip().lower()
    if t in ("w/o", "wife of", "wife"): return "W/o"
    if t in ("s/o", "son of", "son"): return "S/o"
    if t in ("d/o", "daughter of", "daughter"): return "D/o"
    if t in ("f/o", "father of", "father"): return "F/o"
    if t in ("h/o", "husband of", "husband", "spouse"): return "H/o"
    if t in ("m/o", "mother of", "mother"): return "M/o"
    if t in ("c/o", "care of"): return "C/o"
    pt = pt_dict or {}
    gen = str(pt.get("gender") or "").strip().lower()
    sal = str(pt.get("salutation") or "").strip().lower()
    mar = str(pt.get("marital_status") or "").strip().lower()
    pat_name = str(pt.get("firstName") or "").strip().lower()
    try: age_val = float(pt.get("age") or 0)
    except (ValueError, TypeError): age_val = 0
    if gen.startswith("f"):
        if "mrs" in sal or pat_name.startswith("mrs.") or "married" in mar or age_val >= 21: return "W/o"
        if "ms" in sal or "miss" in sal or (0 < age_val < 21): return "D/o"
        return "W/o"
    elif gen.startswith("m"):
        return "S/o"
    else:
        if "mrs" in sal or pat_name.startswith("mrs."): return "W/o"
        if "mr" in sal or pat_name.startswith("mr."): return "S/o"
        return "W/o"


# ─────────────────────────────────────────────────────────────────────────────
# Safe float conversion
# Handles: Decimal128 (bson), Decimal, smart-quoted str, plain str, None
# ─────────────────────────────────────────────────────────────────────────────

def _to_float(v):
    """
    Robustly convert any value from Djongo/MongoDB to a plain Python float.

    Problem sources:
      • Decimal128          — bson type; must go through .to_decimal() first
      • Decimal             — Python decimal.Decimal from Djongo layer
      • smart-quoted strings— e.g. '"190.00"' stored in older documents
      • None / ""           — treated as 0.0
    """
    if v is None:
        return 0.0

    if _HAS_DECIMAL128 and isinstance(v, Decimal128):
        try:
            return float(v.to_decimal())
        except Exception:
            return 0.0

    if isinstance(v, Decimal):
        try:
            return float(v)
        except Exception:
            return 0.0

    if isinstance(v, str):
        cleaned = (
            v.replace("\u201c", "")
             .replace("\u201d", "")
             .replace("\u2018", "")
             .replace("\u2019", "")
             .replace('"',      "")
             .replace("'",      "")
             .strip()
        )
        if not cleaned:
            return 0.0
        try:
            return float(cleaned)
        except (ValueError, TypeError):
            return 0.0

    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def parse_json_field(value):
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return [value]
    if isinstance(value, str):
        try:
            parsed = _json.loads(value)
            if isinstance(parsed, list):
                return parsed
            if isinstance(parsed, dict):
                return [parsed]
            return []
        except Exception:
            return []
    return []


def _parse_dt(val):
    if not val:
        return None
    if isinstance(val, dict) and "$date" in val:
        val = val["$date"]
    if isinstance(val, _datetime):
        return val
    if isinstance(val, _date):
        return _datetime.combine(val, _datetime.min.time())
    if isinstance(val, str):
        try:
            return _datetime.fromisoformat(val.replace("Z", "+00:00"))
        except Exception:
            pass
        try:
            return _datetime.strptime(val[:19], "%Y-%m-%d %H:%M:%S")
        except Exception:
            pass
        try:
            return _datetime.strptime(val[:10], "%Y-%m-%d")
        except Exception:
            pass
    return None


try:
    from zoneinfo import ZoneInfo as _ZoneInfo
    _IST_TZ = _ZoneInfo("Asia/Kolkata")
except Exception:
    _IST_TZ = _dt_module.timezone(timedelta(hours=5, minutes=30))


def _now_ist():
    return timezone.now().astimezone(_IST_TZ)


def _to_ist_dt(val):
    dt = _parse_dt(val)
    if not dt:
        return None
    if dt.tzinfo is None:
        if isinstance(val, str) and not re.search(r'(Z|[+-]\d{2}:?\d{2})$', val.strip(), re.IGNORECASE):
            return dt.replace(tzinfo=_IST_TZ)
        dt = dt.replace(tzinfo=_dt_module.timezone.utc)
    return dt.astimezone(_IST_TZ)


def _extract_sent_for_billing_dt(adm_doc):
    """Return the IST datetime of the latest 'Sent for billing' entry in ward_status_history."""
    if not isinstance(adm_doc, dict):
        return None
    hist = parse_json_field(adm_doc.get("ward_status_history"))
    if not isinstance(hist, list):
        return None
    for entry in reversed(hist):
        if isinstance(entry, dict) and str(entry.get("status") or "").strip().lower() == "sent for billing":
            dt = _to_ist_dt(entry.get("updated_at"))
            if dt:
                return dt
    return None


def _parse_discharge_dt(val):
    if not val:
        return None
    parsed = _parse_dt(val)
    if not parsed and isinstance(val, str):
        s = val.strip()
        for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
            try:
                parsed = _datetime.strptime(s[:10], fmt)
                break
            except Exception:
                pass
    if parsed:
        if parsed.tzinfo is None:
            now_ist = _to_ist_dt(timezone.now()) or timezone.now()
            now_time = now_ist.time() if hasattr(now_ist, "time") else _datetime.min.time()
            if parsed.hour == 0 and parsed.minute == 0:
                parsed = _datetime.combine(parsed.date(), now_time)
            parsed = parsed.replace(tzinfo=_IST_TZ)
        return parsed
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Raw PyMongo — InvestBilling ONLY
# ─────────────────────────────────────────────────────────────────────────────

# ─────────────────────────────────────────────────────────────────────────────
# High Performance MongoDB Pool & Indexing
# ─────────────────────────────────────────────────────────────────────────────
from .mongo_utils import get_hms_db, resolve_canonical_patient

_discharge_indexes_ensured = False

def ensure_discharge_indexes():
    global _discharge_indexes_ensured
    if _discharge_indexes_ensured:
        return
    try:
        _, db = get_hms_db()
        def _idx(coll, keys):
            try:
                db[coll].create_index(keys, background=True)
            except Exception:
                pass

        _idx("hospital_dischargebilling", [("status", 1), ("bill_date", -1)])
        _idx("hospital_dischargebilling", [("status", 1), ("discharge_id", -1)])
        _idx("hospital_dischargebilling", [("status", 1), ("bill_date", -1), ("discharge_id", -1)])
        _idx("hospital_dischargebilling", [("bill_date", -1), ("discharge_id", -1)])
        _idx("hospital_dischargebilling", [("bill_date", -1)])
        _idx("hospital_dischargebilling", [("discharge_id", 1)])
        _idx("hospital_dischargebilling", [("ip_number", 1), ("status", 1)])
        _idx("hospital_dischargebilling", [("ip_number", 1), ("is_cancelled", 1)])
        _idx("hospital_dischargebilling", [("uhid", 1)])
        _idx("hospital_dischargebilling", [("bill_no", 1)])
        _idx("hospital_dischargebilling", [("estimate_number", 1)])
        _idx("hospital_dischargebilling", [("created_date", -1)])
        _idx("hospital_dischargebilling", [("status", 1), ("created_date", -1)])
        _idx("hospital_dischargebilling", [("is_insurance_bill", 1), ("bill_date", -1)])
        _idx("hospital_dischargebilling", [("customer_type", 1), ("bill_date", -1)])
        _idx("hospital_dischargebilling", [("is_cancelled", 1), ("status", 1), ("bill_date", -1)])
        _idx("hospital_dischargebilling", [("hospital_code", 1), ("branch_code", 1), ("status", 1), ("bill_date", -1)])

        _idx("hospital_admission", [("ipNumber", 1)])
        _idx("hospital_admission", [("ipNumber", 1), ("is_cancelled", 1)])
        _idx("hospital_admission", [("is_admitted", 1), ("ward_status", 1), ("is_discharged", 1)])
        _idx("hospital_admission", [("uhid", 1), ("is_admitted", 1)])
        _idx("hospital_admission", [("uhid", 1), ("is_admitted", 1), ("is_cancelled", 1), ("admissionDateTime", -1)])
        _idx("hospital_patient", [("uhid", 1)])
        _idx("hospital_patient", [("firstName", 1)])
        _idx("hospital_patient", [("lastName", 1)])
        _idx("hospital_patient", [("mobilePhone", 1)])
        _idx("hospital_patient", [("mobile", 1)])
        _idx("hospital_patient", [("phone_number", 1)])
        _idx("hospital_patient", [("patient_name", 1)])
        _idx("hospital_investbilling", [("ipNumber", 1), ("paymentMethod", 1), ("paymentStatus", 1)])
        _idx("hospital_pharmacybilling", [("inpatient_number", 1), ("is_deleted", 1)])
        _idx("hospital_pharmacybilling", [("ipNumber", 1)])
        _idx("hospital_salesreturn", [("inpatient_number", 1)])
        _idx("hospital_surgeryschedule", [("ip_number", 1), ("status", 1)])
        _idx("hospital_patientdietorder", [("inpatient_number", 1), ("status", 1)])
        _idx("hospital_laundrywardrequest", [("ipNumber", 1), ("status", 1)])
        _idx("hospital_room", [("room_number", 1)])
        _discharge_indexes_ensured = True
    except Exception:
        pass


def _invest_col():
    _, db = get_hms_db()
    return db["hospital_investbilling"]


# ─────────────────────────────────────────────────────────────────────────────
# High-Speed Number generators (Native PyMongo index-sorted queries)
# ─────────────────────────────────────────────────────────────────────────────

def _financial_year():
    today = _date.today()
    y = today.year
    if today.month >= 4:
        return f"{str(y)[2:]}{str(y + 1)[2:]}"
    return f"{str(y - 1)[2:]}{str(y)[2:]}"


def generate_estimate_number():
    """Continuous sequential estimate number via atomic counter service (e.g. EST/2627/000001)."""
    from ..counter_service import get_next_discharge_estimate_no
    return get_next_discharge_estimate_no()


def generate_bill_number():
    """Continuous sequential bill number via atomic counter service, continuing seamlessly without slash (e.g. 2627005691)."""
    from ..counter_service import get_next_discharge_bill_no
    val = get_next_discharge_bill_no()
    return str(val).replace("/", "") if val else val


def _clean_insurance_prefix(name_or_code):
    if not name_or_code:
        return "INS"
    s = str(name_or_code).strip()
    s_upper = s.upper()
    if "CGHS" in s_upper and "RAILWAY" not in s_upper:
        return "CGHS"
    if "RAILWAY" in s_upper or "CTSE" in s_upper:
        return "RAILWAYCTSE"
    if "ECHS" in s_upper:
        return "ECHS"
    if "CM" in s_upper and "SCHEME" in s_upper:
        return "CMSCHEME"
    if "NHIS" in s_upper:
        return "NHIS"
    if "GIPSA" in s_upper:
        return "GENERALGIPSA"
    if "IMPLANT" in s_upper:
        return "IMPLANTS"
    clean = re.sub(r'[^A-Za-z0-9]', '', s).upper()
    return clean or "INS"


def generate_insurance_bill_number(insurance_name_or_code):
    """
    Generate separate sequential bill number for each insurance scheme/company.
    e.g. CGHS-2627000001, RAILWAYCTSE-2627000001.
    """
    clean_prefix = _clean_insurance_prefix(insurance_name_or_code)
    fy = _financial_year()
    prefix = f"{clean_prefix}-{fy}"
    seq = 1
    try:
        _, db = get_hms_db()
        regex_pattern = f"^{re.escape(prefix)}"
        cursor = db["hospital_dischargebilling"].find(
            {"$or": [
                {"insurance_bill_number": {"$regex": regex_pattern}},
                {"bill_no": {"$regex": regex_pattern}}
            ]},
            {"insurance_bill_number": 1, "bill_no": 1}
        )
        max_seq = 0
        for doc in cursor:
            for field_key in ("insurance_bill_number", "bill_no"):
                val = str(doc.get(field_key) or "")
                if "/" in val:
                    parts = val.split("/")
                    try:
                        num = int(parts[-1])
                        if num > max_seq:
                            max_seq = num
                    except ValueError:
                        pass
                elif val.startswith(prefix):
                    try:
                        num = int(val[len(prefix):])
                        if num > max_seq:
                            max_seq = num
                    except ValueError:
                        pass
        seq = max_seq + 1
    except Exception as e:
        print(f"Error generating insurance bill number: {e}")
        seq = 1
    return f"{prefix}{str(seq).zfill(6)}".replace("/", "")



# ─────────────────────────────────────────────────────────────────────────────
# Internal helpers
# ─────────────────────────────────────────────────────────────────────────────

def _resolve_pk(discharge_id):
    """
    Return DischargeBilling or None, looked up by discharge_id.
    Uses indexed integer PK or fast Mongo lookup fallback.
    """
    if discharge_id is None:
        return None
    try:
        d_id = int(discharge_id)
        return DischargeBilling.objects.get(discharge_id=d_id)
    except (ValueError, TypeError, DischargeBilling.DoesNotExist):
        pass
    except Exception:
        pass

    try:
        _, db = get_hms_db()
        doc = db["hospital_dischargebilling"].find_one({
            "$or": [
                {"discharge_id": int(discharge_id) if str(discharge_id).isdigit() else discharge_id},
                {"discharge_id": str(discharge_id)},
                {"id": int(discharge_id) if str(discharge_id).isdigit() else discharge_id},
                {"id": str(discharge_id)},
            ]
        }, projection={"discharge_id": 1})
        if doc and "discharge_id" in doc:
            return DischargeBilling.objects.get(discharge_id=int(doc["discharge_id"]))
    except Exception:
        pass
    return None


def _sanitize_item(it):
    if not isinstance(it, dict):
        return it

    raw_doctors = it.get("doctors")
    clean_doctors = []
    if isinstance(raw_doctors, list):
        for d in raw_doctors:
            if isinstance(d, dict):
                clean_doc = {}
                for k in ["surgeon_id", "anaesthetist_id", "doctor_id", "doctor_fee"]:
                    if k in d and d[k] is not None:
                        clean_doc[k] = str(d[k])
                if clean_doc:
                    clean_doctors.append(clean_doc)

    return {
        "itemName":         str(it.get("itemName") or ""),
        "code":             str(it.get("code") or it.get("test_id") or ""),
        "nabh_code":        str(it.get("nabh_code") or it.get("nabhCode") or "").strip(),
        "nabh_rate":        _to_float(it.get("nabh_rate", 0)) if it.get("nabh_rate") is not None else None,
        "non_nabh_rate":    _to_float(it.get("non_nabh_rate", 0)) if it.get("non_nabh_rate") is not None else None,
        "quantity":         it.get("quantity", 1),
        "rate":             it.get("rate") if it.get("rate") is not None else it.get("price", 0),
        "discount":         _to_float(it.get("discount", 0)),
        "amount":           _to_float(it.get("amount", 0)),
        "doctor":           str(it.get("doctor") or ""),
        "doctor_fee":       str(it.get("doctor_fee") or ""),
        "bill_type":        it.get("bill_type") if (it.get("bill_type") is not None and str(it.get("bill_type")).strip() != "") else 2,
        "billTypeNo":       str(it.get("billTypeNo") or "DIS01"),
        "item_description": str(it.get("item_description") or "") if str(it.get("item_description") or "").strip() not in ["DIS01", str(it.get("billTypeNo") or "").strip()] else "",
        "package_name":     str(it.get("package_name") or ""),
        "rate_category":    str(it.get("rate_category") or it.get("_rateCategory") or "").strip(),
        "doctors":          clean_doctors,
    }


def _parse_items(raw):
    parsed = []
    if isinstance(raw, list):
        parsed = raw
    elif isinstance(raw, str):
        try:
            res = _json.loads(raw)
            if isinstance(res, list):
                parsed = res
        except Exception:
            parsed = []

    return [_sanitize_item(i) for i in parsed if isinstance(i, dict)]


def _sync_mongo_items_array(obj_or_id, raw_items=None):
    """
    Ensure the 'items' field and audit fields in hospital_dischargebilling collection in MongoDB
    are saved correctly as native BSON elements.
    """
    if not obj_or_id:
        return
    try:
        _, db = get_hms_db()

        if isinstance(obj_or_id, DischargeBilling):
            obj = obj_or_id
            discharge_id = obj.discharge_id
            items = _resolve_items_doctor_names(_parse_items(obj.items))
            update_dict = {"items": items}
            if getattr(obj, "uhid", None): update_dict["uhid"] = str(obj.uhid).strip()
            if getattr(obj, "ip_number", None):
                update_dict["ip_number"] = str(obj.ip_number).strip()
                update_dict["ipNumber"] = str(obj.ip_number).strip()
            if getattr(obj, "created_by", None): update_dict["created_by"] = str(obj.created_by)
            if getattr(obj, "created_date", None): update_dict["created_date"] = obj.created_date
            if getattr(obj, "bill_date", None):
                bd_val = obj.bill_date
                if isinstance(bd_val, _date) and not isinstance(bd_val, _datetime):
                    bd_val = _datetime(bd_val.year, bd_val.month, bd_val.day, tzinfo=_dt_module.timezone.utc)
                update_dict["bill_date"] = bd_val
            if getattr(obj, "discharge_date", None):
                dd_val = obj.discharge_date
                if isinstance(dd_val, _date) and not isinstance(dd_val, _datetime):
                    dd_val = _datetime(dd_val.year, dd_val.month, dd_val.day, tzinfo=_dt_module.timezone.utc)
                update_dict["discharge_date"] = dd_val
                update_dict["dischargeDateTime"] = dd_val
            if getattr(obj, "lastmodified_by", None): update_dict["lastmodified_by"] = str(obj.lastmodified_by)
            if getattr(obj, "lastmodified_date", None): update_dict["lastmodified_date"] = obj.lastmodified_date
            if getattr(obj, "branch_code", None): update_dict["branch_code"] = str(obj.branch_code)
            if getattr(obj, "outlet_code", None): update_dict["outlet_code"] = str(obj.outlet_code)
            if getattr(obj, "hospital_code", None): update_dict["hospital_code"] = str(obj.hospital_code)
            if getattr(obj, "is_cancelled", None) is not None: update_dict["is_cancelled"] = bool(obj.is_cancelled)
            if getattr(obj, "cancelled_by", None): update_dict["cancelled_by"] = str(obj.cancelled_by)
            if getattr(obj, "cancelled_date", None): update_dict["cancelled_date"] = obj.cancelled_date
            if getattr(obj, "cancelled_reason", None): update_dict["cancelled_reason"] = str(obj.cancelled_reason)
            if getattr(obj, "edit_history", None) is not None: update_dict["edit_history"] = obj.edit_history
            
            # Resolve Customer Type and Admission details strictly from Admission
            adm_rec = None
            obj_ip = str(getattr(obj, "ip_number", "") or "").strip()
            if obj_ip:
                try:
                    adm_rec = db["hospital_admission"].find_one({
                        "$or": [
                            {"ipNumber": obj_ip},
                            {"ip_number": obj_ip},
                            {"mr_number": obj_ip},
                            {"legacy_ip": obj_ip},
                        ]
                    })
                except Exception:
                    adm_rec = None
            elif getattr(obj, "uhid", None):
                try:
                    adm_rec = db["hospital_admission"].find_one(
                        {"uhid": str(obj.uhid).strip(), "is_cancelled": {"$ne": True}},
                        sort=[("admissionDateTime", -1)]
                    )
                except Exception:
                    adm_rec = None

            if adm_rec:
                eff_cust = str(adm_rec.get("customer_type") or adm_rec.get("customerType") or adm_rec.get("patient_type") or "").strip() or "GENERAL"
                # Store admission info directly on bill to freeze historical details
                adm_dt_val = adm_rec.get("admissionDateTime")
                if adm_dt_val:
                    update_dict["admissionDateTime"] = adm_dt_val
                    adm_ist_d = _to_ist_dt(adm_dt_val)
                    update_dict["admission_date"] = adm_ist_d.strftime("%d-%m-%Y %I:%M %p") if adm_ist_d else str(adm_dt_val)
                # If discharge_date is missing on bill, resolve from admission dischargeDateTime or room details
                if not update_dict.get("discharge_date"):
                    adm_dd = adm_rec.get("dischargeDateTime") or adm_rec.get("discharge_date")
                    if not adm_dd:
                        rd = parse_json_field(adm_rec.get("room_details", []))
                        if isinstance(rd, list):
                            for r in reversed(rd):
                                if isinstance(r, dict) and r.get("endDateTime"):
                                    adm_dd = r.get("endDateTime")
                                    break
                    if adm_dd:
                        dd_p = _parse_dt(adm_dd) if isinstance(adm_dd, str) else adm_dd
                        if dd_p:
                            update_dict["discharge_date"] = dd_p
                            update_dict["dischargeDateTime"] = dd_p
            else:
                eff_cust = str(getattr(obj, "customer_type", None) or "GENERAL").strip()

            is_ins = "INSURANCE" in eff_cust.upper()
            update_dict["customer_type"] = eff_cust
            update_dict["is_insurance_bill"] = is_ins
            update_dict["claim_number"] = str(getattr(obj, "claim_number", "") or "") if is_ins else ""
            update_dict["id_card_number"] = str(getattr(obj, "id_card_number", "") or "") if is_ins else ""
            update_dict["insurance_bill_number"] = str(getattr(obj, "insurance_bill_number", "") or "") if is_ins else ""
            update_dict["company_name"] = str(getattr(obj, "company_name", "") or "") if is_ins else ""
            if getattr(obj, "implant_amount", None) is not None: update_dict["implant_amount"] = _to_float(obj.implant_amount)
            if getattr(obj, "package_amount", None) is not None: update_dict["package_amount"] = _to_float(obj.package_amount)
            if getattr(obj, "lab_amount", None) is not None: update_dict["lab_amount"] = _to_float(obj.lab_amount)
            if getattr(obj, "payment_method", None) is not None: update_dict["payment_method"] = str(obj.payment_method)
            update_dict["billTypeNo"] = str(getattr(obj, "billTypeNo", None) or "DIS01")
            update_dict["bill_type"] = int(getattr(obj, "bill_type")) if getattr(obj, "bill_type", None) is not None else 2
            if getattr(obj, "pharmacy_medicines", None) is not None:
                update_dict["pharmacy_medicines"] = obj.pharmacy_medicines
            if getattr(obj, "lab_investigations", None) is not None:
                update_dict["lab_investigations"] = obj.lab_investigations

            if getattr(obj, "bill_no", None) is not None:
                update_dict["bill_no"] = str(obj.bill_no).replace("/", "") if obj.bill_no else None
            if getattr(obj, "estimate_number", None) is not None:
                update_dict["estimate_number"] = str(obj.estimate_number) if obj.estimate_number else None
            db["hospital_dischargebilling"].update_one(
                {"discharge_id": int(discharge_id)},
                {"$set": update_dict}
            )
        else:
            discharge_id = obj_or_id
            items = _resolve_items_doctor_names(_parse_items(raw_items))
            if isinstance(items, list):
                db["hospital_dischargebilling"].update_one(
                    {"discharge_id": int(discharge_id)},
                    {"$set": {"items": items}}
                )
    except Exception as e:
        print(f"Error syncing items array to MongoDB: {e}")


def _safe_isoformat(dt):
    if dt is None:
        return None
    try:
        ist = _to_ist_dt(dt)
        if ist is not None:
            return ist.isoformat()
        return dt.isoformat()
    except Exception:
        return None


# DecimalField names — used by _normalise_decimals before every .save()
_DECIMAL_FIELDS = [
    "total_amount", "advance_amount", "sales_return", "medicines_amount", "implant_amount",
    "package_amount", "lab_amount",
    "taxable_amount", "non_tax_amount",
    "gst_amount", "room_tax",
    "discount_percent", "discount_amount", "net_amount",
]


def _normalise_decimals(obj):
    for field in _DECIMAL_FIELDS:
        if hasattr(obj, field):
            setattr(obj, field, _to_float(getattr(obj, field, None)))


_employee_name_cache = {}
_employee_designation_cache = {}
_manager_cache = {}
_dept_cache = {}

def _resolve_department_name(dept_code):
    if not dept_code:
        return ""
    code_str = str(dept_code).strip()
    if not code_str:
        return ""
    if code_str in _dept_cache:
        return _dept_cache[code_str]
    try:
        client, db = get_hms_db()
        g_db = client["Global"]
        dept = g_db["backend_diagnostics_Departments"].find_one({
            "$or": [
                {"department_code": code_str},
                {"department_code": {"$regex": f"^{re.escape(code_str)}$", "$options": "i"}}
            ]
        })
        if dept:
            d_name = (dept.get("department_name") or dept.get("description") or "").strip()
            if d_name:
                _dept_cache[code_str] = d_name
                return d_name
        dept_h = db["hospital_department"].find_one({
            "$or": [
                {"department_id": code_str},
                {"department_name": {"$regex": f"^{re.escape(code_str)}$", "$options": "i"}}
            ]
        })
        if dept_h:
            d_name = (dept_h.get("department_name") or "").strip()
            if d_name:
                _dept_cache[code_str] = d_name
                return d_name
    except Exception:
        pass
    return code_str

_doctor_dept_cache = {}
_insurance_manager_cache = None

def _resolve_doctor_and_department(doc_id):
    if not doc_id:
        return "", ""
    doc_str = str(doc_id).strip()
    if doc_str in _doctor_dept_cache:
        return _doctor_dept_cache[doc_str]
    try:
        client, _ = get_hms_db()
        g_db = client["Global"]
        profile = g_db["backend_diagnostics_profile"].find_one({"employeeId": doc_str})
        if profile:
            doc_name = (profile.get("employeeName") or f"{profile.get('firstName', '')} {profile.get('lastName', '')}".strip() or "").strip()
            dept_code = profile.get("department") or ""
            dept_name = _resolve_department_name(dept_code) if dept_code else ""
            if not dept_name or dept_name.upper().startswith("DEPT"):
                dept_name = "General"
            _doctor_dept_cache[doc_str] = (doc_name, dept_name)
            return doc_name, dept_name
    except Exception:
        pass
    res = (_resolve_employee_name(doc_id), "General")
    _doctor_dept_cache[doc_str] = res
    return res

def _resolve_employee_name(emp_id):
    if not emp_id:
        return ""
    emp_str = str(emp_id).strip()
    if not emp_str:
        return ""
    clean_emp = re.sub(r'^(dr[.\s]*)+', '', emp_str, flags=re.IGNORECASE).strip()
    lookup_keys = [emp_str]
    if clean_emp and clean_emp != emp_str:
        lookup_keys.append(clean_emp)
    for k in lookup_keys:
        if k in _employee_name_cache:
            return _employee_name_cache[k]

    try:
        from django.contrib.auth.models import User
        u = User.objects.filter(username=emp_str).first()
        if not u and emp_str.isdigit():
            u = User.objects.filter(id=int(emp_str)).first()
        if u:
            full = u.get_full_name().strip()
            if full:
                _employee_name_cache[emp_str] = full
                return full
            elif u.username:
                _employee_name_cache[emp_str] = u.username
                return u.username
    except Exception:
        pass

    try:
        client, _ = get_hms_db()
        db = client["Global"]
        or_conds = []
        for k in lookup_keys:
            or_conds.append({"employeeId": k})
            if k.isdigit():
                or_conds.append({"employeeId": int(k)})
            or_conds.append({"userName": k})
            or_conds.append({"username": k})
            or_conds.append({"userId": k})
            or_conds.append({"user_id": k})
            or_conds.append({"employee_id": k})
        profile = db["backend_diagnostics_profile"].find_one(
            {"$or": or_conds} if len(or_conds) > 1 else or_conds[0],
            {"employeeName": 1, "firstName": 1, "lastName": 1, "userName": 1}
        )
        if profile:
            name = profile.get("employeeName") or f"{profile.get('firstName', '')} {profile.get('lastName', '')}".strip()
            if name:
                for k in lookup_keys:
                    _employee_name_cache[k] = name
                return name
    except Exception:
        pass
    _employee_name_cache[emp_str] = emp_str
    return emp_str


def _resolve_employee_designation(emp_id):
    """
    Match created_by id with profile, get the designation field (e.g. DESIG003),
    match with backend_diagnostics_Designation collection on Designation_code,
    and format designation for discharge bill (e.g. INSURANCE ASSISTANT MANAGER).
    """
    if not emp_id:
        return ""
    emp_str = str(emp_id).strip()
    if not emp_str:
        return ""
    if emp_str in _employee_designation_cache:
        return _employee_designation_cache[emp_str]
    try:
        client, _ = get_hms_db()
        db = client["Global"]
        or_conds = [
            {"employeeId": emp_str},
            {"userName": emp_str},
            {"username": emp_str},
            {"userId": emp_str},
            {"user_id": emp_str},
            {"employee_id": emp_str}
        ]
        if emp_str.isdigit():
            or_conds.append({"employeeId": int(emp_str)})

        profile = db["backend_diagnostics_profile"].find_one(
            {"$or": or_conds},
            {"designation": 1, "department": 1}
        )
        if profile:
            desig_code = profile.get("designation")
            if desig_code:
                desig_doc = db["backend_diagnostics_Designation"].find_one(
                    {"Designation_code": str(desig_code).strip()}
                )
                if not desig_doc:
                    desig_doc = db["backend_diagnostics_Designation"].find_one(
                        {"Designation_code": {"$regex": f"^{re.escape(str(desig_code).strip())}$", "$options": "i"}}
                    )
                if desig_doc:
                    desig_name = (desig_doc.get("designation") or desig_doc.get("decription") or "").strip()
                    if desig_name:
                        upper_desig = desig_name.upper()
                        if "INSURANCE" not in upper_desig:
                            final_desig = f"INSURANCE {upper_desig}"
                        else:
                            final_desig = upper_desig
                        _employee_designation_cache[emp_str] = final_desig
                        return final_desig
    except Exception as e:
        logger.error(f"Error resolving employee designation for {emp_id}: {e}")

    _employee_designation_cache[emp_str] = "INSURANCE EXECUTIVE"
    return "INSURANCE EXECUTIVE"


def _resolve_insurance_manager():
    """
    department: 'DEPT017', designation: 'DESIG027' in profile.
    Get and display name in the right side of the page with GENERAL INSURANCE MANAGER.
    """
    global _insurance_manager_cache
    if _insurance_manager_cache is not None:
        return _insurance_manager_cache
    try:
        client, _ = get_hms_db()
        db = client["Global"]
        profile = db["backend_diagnostics_profile"].find_one({
            "$or": [
                {"department": "DEPT017", "designation": "DESIG027"},
                {"department": {"$regex": "^DEPT017$", "$options": "i"}, "designation": {"$regex": "^DESIG027$", "$options": "i"}},
                {"department": {"$regex": "insurance", "$options": "i"}, "designation": {"$regex": "^DESIG027$", "$options": "i"}},
                {"department": {"$in": ["DEPT017", "Insurance"]}, "employeeId": "50012"},
                {"department": {"$in": ["DEPT017", "Insurance"]}, "employeeName": {"$regex": "Kausalya", "$options": "i"}}
            ]
        })
        if not profile:
            profile = db["backend_diagnostics_profile"].find_one({
                "$or": [
                    {"employeeId": "50012"},
                    {"employeeName": {"$regex": "Kausalya", "$options": "i"}},
                    {"department": {"$in": ["DEPT017", "Insurance"]}}
                ]
            })
        if profile:
            name = (profile.get("employeeName") or f"{profile.get('firstName', '')} {profile.get('lastName', '')}".strip() or "").strip()
            if name:
                _insurance_manager_cache = {
                    "name": name.upper(),
                    "designation": "GENERAL INSURANCE MANAGER"
                }
                return _insurance_manager_cache
    except Exception as e:
        logger.error(f"Error resolving insurance manager: {e}")

    _insurance_manager_cache = {
        "name": "",
        "designation": "GENERAL INSURANCE MANAGER"
    }
    return _insurance_manager_cache


def _batch_resolve_employees(emp_ids):
    if not emp_ids:
        return
    cleaned_set = set()
    for e in emp_ids:
        if not e: continue
        s_val = str(e).strip()
        if not s_val: continue
        cleaned_set.add(s_val)
        c = re.sub(r'^(dr[.\s]*)+', '', s_val, flags=re.IGNORECASE).strip()
        if c: cleaned_set.add(c)
        if c.isdigit(): cleaned_set.add(int(c))
    missing = [e for e in cleaned_set if str(e) not in _employee_name_cache]
    if not missing:
        return
    try:
        client, _ = get_hms_db()
        db_global = client["Global"]
        profiles = list(db_global["backend_diagnostics_profile"].find(
            {"employeeId": {"$in": missing}},
            {"employeeId": 1, "employeeName": 1, "firstName": 1, "lastName": 1}
        ))
        for p in profiles:
            eid = str(p.get("employeeId", "")).strip()
            name = p.get("employeeName") or f"{p.get('firstName', '')} {p.get('lastName', '')}".strip()
            if eid and name:
                _employee_name_cache[eid] = name
                _employee_name_cache[f"DR.{eid}"] = name
                _employee_name_cache[f"DR. {eid}"] = name
        for m in missing:
            if str(m) not in _employee_name_cache:
                _employee_name_cache[str(m)] = str(m)
    except Exception:
        for m in missing:
            if str(m) not in _employee_name_cache:
                _employee_name_cache[str(m)] = str(m)


def _resolve_items_doctor_names(items):
    """Ensure doctor ids (e.g. '50978', 'DR.50978') on items are resolved to actual doctor names"""
    if not isinstance(items, list):
        return items
    doc_ids_to_fetch = set()
    for it in items:
        if not isinstance(it, dict):
            continue
        d_val = str(it.get("doctor") or it.get("doctor_name") or "").strip()
        if d_val:
            clean_id = re.sub(r'^(dr[.\s]*)+', '', d_val, flags=re.IGNORECASE).strip()
            if clean_id.isdigit() or (clean_id.startswith("5") and len(clean_id) == 5):
                doc_ids_to_fetch.add(clean_id)
        s_val = str(it.get("surgeon_id") or "").strip()
        if s_val and (s_val.isdigit() or (s_val.startswith("5") and len(s_val) == 5)):
            doc_ids_to_fetch.add(s_val)

    if doc_ids_to_fetch:
        _batch_resolve_employees(list(doc_ids_to_fetch))

    for it in items:
        if not isinstance(it, dict):
            continue
        d_val = str(it.get("doctor") or it.get("doctor_name") or "").strip()
        if d_val:
            clean_id = re.sub(r'^(dr[.\s]*)+', '', d_val, flags=re.IGNORECASE).strip()
            resolved = _resolve_employee_name(clean_id)
            if resolved and resolved != clean_id:
                it["doctor"] = resolved
                it["doctor_name"] = resolved
        elif it.get("surgeon_id"):
            s_val = str(it.get("surgeon_id")).strip()
            resolved = _resolve_employee_name(s_val)
            if resolved and resolved != s_val:
                it["doctor"] = resolved
                it["doctor_name"] = resolved
    return items




_insurance_member_cache = {}


def _resolve_insurance_member_details(uhid=None, patient_name=None, member_number=None, card_no=None):
    """
    Lookup Claim number (referral_number) and ID card number (card_no)
    from hospital_insurancemember (and hospital_insurancemembervisit).
    card_no is id card no, and referral_number is Claim number.
    """
    cache_key = (str(uhid).strip() if uhid else "") or (str(card_no).strip() if card_no else "") or (str(member_number).strip() if member_number else "") or (str(patient_name).strip() if patient_name else "")
    if cache_key and cache_key in _insurance_member_cache:
        return _insurance_member_cache[cache_key]

    claim_number = ""
    id_card_number = ""
    member_doc = None

    try:
        client, db = get_hms_db()
        mem_col = db["hospital_insurancemember"]
        visit_col = db["hospital_insurancemembervisit"]

        # 1. By member_number if provided
        if member_number:
            m = mem_col.find_one({"member_number": str(member_number).strip()})
            if not m:
                m = mem_col.find_one({"member_number": {"$regex": f"^{re.escape(str(member_number).strip())}$", "$options": "i"}})
            if m:
                member_doc = m
                id_card_number = str(m.get("card_no") or m.get("echs_card") or "").strip()
                claim_number = str(m.get("referral_number") or "").strip()

        # 2. By card_no if provided
        if not id_card_number and card_no:
            c_str = str(card_no).strip()
            m = mem_col.find_one({"$or": [{"card_no": c_str}, {"echs_card": c_str}]})
            if not m:
                rgx = re.compile(f"^{re.escape(c_str)}$", re.IGNORECASE)
                m = mem_col.find_one({"$or": [{"card_no": rgx}, {"echs_card": rgx}]})
            if m:
                member_doc = m
                id_card_number = str(m.get("card_no") or m.get("echs_card") or "").strip()
                claim_number = str(m.get("referral_number") or "").strip()

        # 3. By UHID directly in hospital_insurancemember (try exact index lookup first!)
        if (not id_card_number or not claim_number) and uhid:
            u_clean = str(uhid).strip()
            if u_clean:
                m = mem_col.find_one({"uhid": u_clean})
                if not m:
                    rgx = re.compile(f"^{re.escape(u_clean)}$", re.IGNORECASE)
                    m = mem_col.find_one({"uhid": rgx})
                if m:
                    member_doc = member_doc or m
                    if not id_card_number:
                        id_card_number = str(m.get("card_no") or m.get("echs_card") or "").strip()
                    if not claim_number:
                        claim_number = str(m.get("referral_number") or "").strip()

        # 4. By UHID via hospital_insurancemembervisit
        if (not id_card_number or not claim_number) and uhid:
            u_clean = str(uhid).strip()
            if u_clean:
                v = visit_col.find_one({"uhid": u_clean}, sort=[("visit_date", -1), ("created_date", -1)])
                if not v:
                    rgx = re.compile(f"^{re.escape(u_clean)}$", re.IGNORECASE)
                    v = visit_col.find_one({"uhid": rgx}, sort=[("visit_date", -1), ("created_date", -1)])
                if v:
                    if not claim_number and v.get("referral_number"):
                        claim_number = str(v.get("referral_number")).strip()
                    m_num = v.get("member_number")
                    if m_num and not id_card_number:
                        m = mem_col.find_one({"member_number": m_num})
                        if m:
                            member_doc = member_doc or m
                            id_card_number = str(m.get("card_no") or m.get("echs_card") or "").strip()
                            if not claim_number and m.get("referral_number"):
                                claim_number = str(m.get("referral_number")).strip()

        # 5. By Patient Name via visit and member
        if (not id_card_number or not claim_number) and patient_name:
            p_clean = str(patient_name).strip()
            if p_clean and p_clean != "—":
                rgx = re.compile(f"^{re.escape(p_clean)}$", re.IGNORECASE)
                v = visit_col.find_one({"patient_name": rgx}, sort=[("visit_date", -1), ("created_date", -1)])
                if v:
                    if not claim_number and v.get("referral_number"):
                        claim_number = str(v.get("referral_number")).strip()
                    m_num = v.get("member_number")
                    if m_num and not id_card_number:
                        m = mem_col.find_one({"member_number": m_num})
                        if m:
                            member_doc = member_doc or m
                            id_card_number = str(m.get("card_no") or m.get("echs_card") or "").strip()
                            if not claim_number and m.get("referral_number"):
                                claim_number = str(m.get("referral_number")).strip()
                if not id_card_number:
                    m = mem_col.find_one({"$or": [{"member_name": rgx}, {"member_first_name": rgx}]})
                    if m:
                        member_doc = member_doc or m
                        id_card_number = str(m.get("card_no") or m.get("echs_card") or "").strip()
                        if not claim_number and m.get("referral_number"):
                            claim_number = str(m.get("referral_number")).strip()

    except Exception as e:
        print(f"Error resolving insurance member details: {e}")

    res = {
        "claim_number": claim_number,
        "id_card_number": id_card_number,
        "card_no": id_card_number,
        "referral_number": claim_number,
        "member_number": member_doc.get("member_number", "") if member_doc else "",
        "company_name": member_doc.get("company_name", "") if member_doc else "",
    }
    if cache_key:
        _insurance_member_cache[cache_key] = res
    if uhid:
        _insurance_member_cache[str(uhid).strip()] = res
    return res


def _extract_adm_room_and_date(adm):
    if not adm:
        return "", ""
    adm_dt = adm.get("admissionDateTime")
    adm_ist = _to_ist_dt(adm_dt)
    if adm_ist:
        adm_str = adm_ist.strftime("%d-%m-%Y %I:%M %p")
    elif isinstance(adm_dt, _date):
        adm_str = adm_dt.strftime("%d-%m-%Y")
    elif isinstance(adm_dt, str) and adm_dt:
        adm_str = adm_dt
    else:
        adm_str = ""

    current_room = ""
    rd = parse_json_field(adm.get("room_details", []))
    if isinstance(rd, list) and rd:
        last_room = rd[-1]
        if isinstance(last_room, dict):
            current_room = str(last_room.get("roomNo") or last_room.get("roomNumber") or last_room.get("room_number") or "")
    sd = parse_json_field(adm.get("roomShitingDetails", []))
    if isinstance(sd, list) and sd:
        active_shifts = [s for s in sd if isinstance(s, dict) and s.get("is_roomActive")]
        target_shift = active_shifts[-1] if active_shifts else (sd[-1] if isinstance(sd[-1], dict) else None)
        if target_shift and target_shift.get("newRoomNo"):
            current_room = str(target_shift.get("newRoomNo"))
    return adm_str, current_room


def _format_raw_bill_doc(doc, patient_map=None, adm_map=None, ins_map=None, emp_map=None, dept_map=None, desig_map=None, mgr_info=None, ins_member_map=None):
    """
    Ultra-fast in-memory serializer for DischargeBilling raw MongoDB document.
    Uses pre-fetched lookup maps for zero additional database queries.
    """
    discharge_id = doc.get("discharge_id") or doc.get("id")
    uhid = str(doc.get("uhid") or "").strip()
    ip_number = str(doc.get("ip_number") or "").strip()

    # Pre-resolve admission if ip_number exists
    adm = (adm_map.get(ip_number) if adm_map else None) if ip_number else None
    if not adm and ip_number:
        try:
            _, db = get_hms_db()
            adm = db["hospital_admission"].find_one({
                "$or": [
                    {"ipNumber": ip_number},
                    {"ip_number": ip_number},
                    {"mr_number": ip_number},
                    {"legacy_ip": ip_number},
                ]
            })
        except Exception:
            adm = None

    adm_str, current_room = _extract_adm_room_and_date(adm)
    # If bill document itself has stored frozen admission_date, respect it
    doc_adm_date = doc.get("admission_date") or doc.get("admissionDateTime")
    if doc_adm_date:
        if isinstance(doc_adm_date, _datetime):
            adm_ist = _to_ist_dt(doc_adm_date)
            adm_str = adm_ist.strftime("%d-%m-%Y %I:%M %p") if adm_ist else doc_adm_date.strftime("%d-%m-%Y %I:%M %p")
        elif isinstance(doc_adm_date, str) and doc_adm_date.strip():
            adm_str = doc_adm_date.strip()

    # Customer type and insurance MUST strictly originate from the admission collection (adm), NEVER from registration
    adm_cust_raw = (adm.get("customer_type") or adm.get("customerType") or adm.get("patient_type") or "").strip() if adm else ""
    if adm_cust_raw:
        bill_cust_type = adm_cust_raw
        bill_is_ins = "INSURANCE" in adm_cust_raw.upper()
    else:
        bill_cust_type = str(doc.get("customer_type") or "GENERAL").strip()
        bill_is_ins = "INSURANCE" in bill_cust_type.upper()

    raw_comp = (adm.get("insurance_company") or adm.get("insuranceCompanyName") or adm.get("company_code") or "") if (adm and bill_is_ins) else ""
    company_name_p = ""
    if raw_comp and bill_is_ins:
        if ins_map is not None:
            company_name_p = ins_map.get(str(raw_comp), str(raw_comp))
        else:
            try:
                _, db_conn = get_hms_db()
                ins_doc = db_conn["hospital_insuranceprovider"].find_one({
                    "$or": [{"company_code": str(raw_comp)}, {"company_name": str(raw_comp)}]
                })
                company_name_p = ins_doc.get("company_name") if ins_doc else str(raw_comp)
            except Exception:
                company_name_p = str(raw_comp)

    # Insurance company strictly from admission collection first, then bill doc
    adm_company = str(adm.get("insurance_company") or adm.get("insuranceCompanyName") or company_name_p or (adm.get("company_code") if bill_is_ins else "") or "").strip() if adm else ""
    eff_company = (adm_company or doc.get("company_name") or "") if bill_is_ins else ""
    eff_claim = (adm.get("claim_number") or adm.get("referral_number") or doc.get("claim_number") or "") if bill_is_ins else ""
    eff_id_card = (adm.get("id_card_number") or adm.get("card_no") or doc.get("id_card_number") or "") if bill_is_ins else ""

    # Discharge date resolution
    disch_dt = (
        doc.get("discharge_date") or
        doc.get("dischargeDateTime") or
        (adm.get("dischargeDateTime") or adm.get("discharge_date") if adm else None)
    )
    if not disch_dt and adm:
        rd = parse_json_field(adm.get("room_details", []))
        if isinstance(rd, list):
            for r in reversed(rd):
                if isinstance(r, dict) and r.get("endDateTime"):
                    disch_dt = r.get("endDateTime")
                    break
    if not disch_dt:
        disch_dt = doc.get("bill_date")
    disch_str = ""
    if isinstance(disch_dt, _datetime):
        ist_d = _to_ist_dt(disch_dt)
        disch_str = ist_d.strftime("%d-%m-%Y") if ist_d else disch_dt.strftime("%d-%m-%Y")
    elif isinstance(disch_dt, _date):
        disch_str = disch_dt.strftime("%d-%m-%Y")
    elif isinstance(disch_dt, str) and disch_dt:
        parsed_s = _parse_dt(disch_dt)
        disch_str = parsed_s.strftime("%d-%m-%Y") if parsed_s else disch_dt[:10]

    patient_details = {}
    if uhid:
        p = patient_map.get(uhid) if patient_map is not None else None
        if not p and patient_map is None:
            try:
                _, db = get_hms_db()
                p = db["hospital_patient"].find_one({"uhid": uhid})
            except Exception:
                p = None

        if p:
            addr_parts = [p.get("permanent_address"), p.get("area"), p.get("city"), p.get("state"), p.get("zipcode")]
            full_address = ", ".join([str(x).strip() for x in addr_parts if x and str(x).strip()])

            doc_id = str(adm.get("admittingDoctor") or "") if adm else ""
            if emp_map is not None:
                doc_name = emp_map.get(doc_id) or emp_map.get(re.sub(r'^(dr[.\s]*)+', '', doc_id, flags=re.IGNORECASE).strip()) or doc_id
                dept_name = dept_map.get(doc_id, "") if dept_map else ""
            else:
                doc_name, dept_name = _resolve_doctor_and_department(doc_id)
                if not doc_name:
                    doc_name = _resolve_employee_name(doc_id) if doc_id else ""
                if not dept_name and adm:
                    dept_name = _resolve_department_name(adm.get("department") or adm.get("admittingDepartment") or "")

            if dept_name and (dept_name.upper().startswith("DEPT") or not any(c.isspace() for c in dept_name)):
                resolved_dn = _resolve_department_name(dept_name)
                if resolved_dn:
                    dept_name = resolved_dn
            if not dept_name or dept_name.upper().startswith("DEPT"):
                dept_name = "General"

            guardian_val = p.get("guardian_name") or p.get("spouse_name") or p.get("father_name") or p.get("emergency_contact") or ""
            guardian_type_val = _normalize_guardian_type(p.get("guardian_type"), pt_dict=p)

            if bill_is_ins and (not eff_claim or not eff_id_card):
                if ins_member_map is not None:
                    ins_member = ins_member_map.get(uhid, {})
                    if not eff_claim and ins_member.get("claim_number"):
                        eff_claim = ins_member["claim_number"]
                    if not eff_id_card and ins_member.get("id_card_number"):
                        eff_id_card = ins_member["id_card_number"]
                else:
                    p_name = f"{p.get('firstName', '')} {p.get('lastName', '')}".strip() if p else ""
                    ins_member = _resolve_insurance_member_details(uhid=uhid, patient_name=p_name)
                    if not eff_claim and ins_member.get("claim_number"):
                        eff_claim = ins_member["claim_number"]
                    if not eff_id_card and ins_member.get("id_card_number"):
                        eff_id_card = ins_member["id_card_number"]

            patient_details = {
                "patient_name":   f"{p.get('firstName', '')} {p.get('lastName', '')}".strip(),
                "age":            p.get("age", ""),
                "gender":         p.get("gender", ""),
                "mobile":         p.get("mobilePhone", ""),
                "mobilePhone":    p.get("mobilePhone", ""),
                "phone":          p.get("mobilePhone", ""),
                "address":        full_address,
                "guardian":       f"{guardian_type_val} {guardian_val}".strip() if guardian_val and not str(guardian_val).startswith(("W/o", "S/o", "D/o", "C/o")) else guardian_val,
                "guardian_type":  guardian_type_val,
                "guardian_name":  guardian_val,
                "spouse_name":    p.get("spouse_name", ""),
                "father_name":    p.get("father_name", ""),
                "doctor":         doc_name or p.get("doctorName") or doc_id,
                "doctor_id":      doc_id,
                "department":     dept_name,
                "uhid":           uhid,
                "ip_number":      ip_number,
                "ipNumber":       ip_number,
                "admission_date": adm_str,
                "admissionDateTime": (adm.get("admissionDateTime").isoformat() if adm and hasattr(adm.get("admissionDateTime"), "isoformat") else str(adm.get("admissionDateTime") or "")) if adm else "",
                "doa":            adm_str,
                "discharge_date": disch_str,
                "dischargeDateTime": (disch_dt.isoformat() if hasattr(disch_dt, "isoformat") else str(disch_dt or "")) if disch_dt else "",
                "dod":            disch_str,
                "room_no":        current_room,
                "roomNo":         current_room,
                "company":        eff_company if bill_is_ins else "",
                "company_code":   str(adm.get("company_code") or raw_comp) if (adm and bill_is_ins) else "",
                "customer_type":  bill_cust_type,
                "claim_number":   eff_claim,
                "id_card_number": eff_id_card,
                "card_no":        eff_id_card,
                "referral_number": eff_claim,
            }

    created_by_val = doc.get("created_by")
    if emp_map is not None:
        created_by_name = emp_map.get(str(created_by_val), str(created_by_val or ""))
    else:
        created_by_name = _resolve_employee_name(created_by_val) if created_by_val else ""

    if desig_map is not None:
        created_by_designation = desig_map.get(str(created_by_val), "")
    else:
        created_by_designation = _resolve_employee_designation(created_by_val) if created_by_val else ""

    if mgr_info:
        manager_name = mgr_info.get("name", "")
        manager_designation = mgr_info.get("designation", "GENERAL INSURANCE MANAGER")
    else:
        mgr = _resolve_insurance_manager()
        manager_name = mgr.get("name", "")
        manager_designation = mgr.get("designation", "GENERAL INSURANCE MANAGER")

    bd = doc.get("bill_date")
    if isinstance(bd, _datetime):
        bd_ist = _to_ist_dt(bd)
        bd_str = bd_ist.isoformat() if bd_ist is not None else bd.isoformat()
    elif isinstance(bd, _date):
        bd_str = bd.isoformat()
    else:
        bd_str = str(bd) if bd else None

    raw_items = _parse_items(doc.get("items"))
    if emp_map is not None:
        formatted_items = []
        for it in (raw_items or []):
            if isinstance(it, dict):
                it_copy = dict(it)
                d_val = str(it.get("doctor") or it.get("doctor_name") or "").strip()
                if d_val:
                    cid = re.sub(r'^(dr[.\s]*)+', '', d_val, flags=re.IGNORECASE).strip()
                    if cid in emp_map:
                        it_copy["doctor"] = emp_map[cid]
                        it_copy["doctor_name"] = emp_map[cid]
                elif it.get("surgeon_id"):
                    s_val = str(it.get("surgeon_id")).strip()
                    if s_val in emp_map:
                        it_copy["doctor"] = emp_map[s_val]
                        it_copy["doctor_name"] = emp_map[s_val]
                formatted_items.append(it_copy)
            else:
                formatted_items.append(it)
    else:
        formatted_items = _resolve_items_doctor_names(raw_items)

    return {
        "id":                discharge_id,
        "discharge_id":      discharge_id,
        "status":            doc.get("status"),
        "estimate_number":   doc.get("estimate_number"),
        "bill_no":           (str(doc.get("bill_no")).replace("/", "") if doc.get("bill_no") else None),
        "uhid":              doc.get("uhid"),
        "ip_number":         doc.get("ip_number"),
        "billTypeNo":        str(doc.get("billTypeNo") or "DIS01"),
        "bill_type":         doc.get("bill_type") if doc.get("bill_type") is not None else 2,
        "bill_date":         bd_str,
        "items":             formatted_items,
        "total_amount":      _to_float(doc.get("total_amount")),
        "advance_amount":    _to_float(doc.get("advance_amount")),
        "sales_return":      _to_float(doc.get("sales_return")),
        "medicines_amount":  _to_float(doc.get("medicines_amount")),
        "pharmacy_medicines": doc.get("pharmacy_medicines") or [],
        "lab_investigations": doc.get("lab_investigations") or [],
        "implant_amount":    _to_float(doc.get("implant_amount")),
        "package_amount":    _to_float(doc.get("package_amount")),
        "lab_amount":        _to_float(doc.get("lab_amount")),
        "taxable_amount":    _to_float(doc.get("taxable_amount")),
        "non_tax_amount":    _to_float(doc.get("non_tax_amount")),
        "gst_amount":        _to_float(doc.get("gst_amount")),
        "room_tax":          _to_float(doc.get("room_tax", 0)),
        "discount_percent":  _to_float(doc.get("discount_percent")),
        "discount_amount":   _to_float(doc.get("discount_amount")),
        "disc_reason":       doc.get("disc_reason") or "",
        "net_amount":        _to_float(doc.get("net_amount")),
        "remarks":           doc.get("remarks") or "",
        "next_visit_date":   _safe_isoformat(doc.get("next_visit_date")),
        "is_insurance_bill":     bill_is_ins,
        "claim_number":          eff_claim if bill_is_ins else "",
        "id_card_number":        eff_id_card if bill_is_ins else "",
        "insurance_bill_number": (str(doc.get("insurance_bill_number")).replace("/", "") if doc.get("insurance_bill_number") else "") if bill_is_ins else "",
        "company_name":          eff_company if bill_is_ins else "",
        "customer_type":         bill_cust_type,
        "payment_method":        doc.get("payment_method") or "Cash",
        "created_by":             created_by_val,
        "created_by_name":        created_by_name,
        "created_by_designation": created_by_designation,
        "manager_name":           manager_name,
        "manager_designation":    manager_designation,
        "created_date":      _safe_isoformat(doc.get("created_date")),
        "lastmodified_by":   doc.get("lastmodified_by"),
        "lastmodified_date": _safe_isoformat(doc.get("lastmodified_date")),
        "branch_code":       doc.get("branch_code"),
        "outlet_code":       doc.get("outlet_code"),
        "hospital_code":     doc.get("hospital_code"),
        "shiftno":           doc.get("shiftno", "") or "",
        "admission_date":    adm_str,
        "admissionDateTime": (adm.get("admissionDateTime").isoformat() if adm and hasattr(adm.get("admissionDateTime"), "isoformat") else str(adm.get("admissionDateTime") or "")) if adm else "",
        "discharge_date":    disch_str,
        "dischargeDateTime": (disch_dt.isoformat() if hasattr(disch_dt, "isoformat") else str(disch_dt or "")) if disch_dt else "",
        "room_no":           current_room,
        "ipNumber":          ip_number,
        "patient_name":      patient_details.get("patient_name") or "",
        "doctor":            doc.get("doctor") or patient_details.get("doctor") or "",
        "department":        patient_details.get("department") or "",
        "patient_details":   patient_details,
    }


def _obj_to_dict(obj):
    """Serialise a DischargeBilling instance to a JSON-safe dict."""
    if isinstance(obj, dict):
        return _format_raw_bill_doc(obj)

    discharge_id = getattr(obj, "discharge_id", None)
    uhid = str(getattr(obj, "uhid", "") or "").strip()
    ip_number = str(getattr(obj, "ip_number", "") or "").strip()

    try:
        _, db = get_hms_db()
        p = db["hospital_patient"].find_one({"uhid": uhid}) if uhid else None
        adm = db["hospital_admission"].find_one({
            "$or": [
                {"ipNumber": ip_number},
                {"ip_number": ip_number},
                {"mr_number": ip_number},
                {"legacy_ip": ip_number},
            ]
        }) if ip_number else None
    except Exception:
        p = None
        adm = None

    patient_map = {uhid: p} if p else {}
    adm_map = {ip_number: adm} if adm else {}

    doc = {
        "id": discharge_id,
        "discharge_id": discharge_id,
        "status": getattr(obj, "status", None),
        "estimate_number": getattr(obj, "estimate_number", None),
        "bill_no": getattr(obj, "bill_no", None),
        "uhid": getattr(obj, "uhid", None),
        "ip_number": getattr(obj, "ip_number", None),
        "bill_date": getattr(obj, "bill_date", None),
        "items": getattr(obj, "items", None),
        "total_amount": getattr(obj, "total_amount", None),
        "advance_amount": getattr(obj, "advance_amount", None),
        "sales_return": getattr(obj, "sales_return", None),
        "medicines_amount": getattr(obj, "medicines_amount", None),
        "pharmacy_medicines": getattr(obj, "pharmacy_medicines", None) or [],
        "lab_investigations": getattr(obj, "lab_investigations", None) or [],
        "implant_amount": getattr(obj, "implant_amount", 0),
        "package_amount": getattr(obj, "package_amount", 0),
        "lab_amount": getattr(obj, "lab_amount", 0),
        "taxable_amount": getattr(obj, "taxable_amount", None),
        "non_tax_amount": getattr(obj, "non_tax_amount", None),
        "gst_amount": getattr(obj, "gst_amount", None),
        "room_tax": getattr(obj, "room_tax", 0),
        "discount_percent": getattr(obj, "discount_percent", None),
        "discount_amount": getattr(obj, "discount_amount", None),
        "disc_reason": getattr(obj, "disc_reason", ""),
        "net_amount": getattr(obj, "net_amount", None),
        "remarks": getattr(obj, "remarks", ""),
        "next_visit_date": getattr(obj, "next_visit_date", None),
        "is_insurance_bill": getattr(obj, "is_insurance_bill", False),
        "claim_number": getattr(obj, "claim_number", ""),
        "id_card_number": getattr(obj, "id_card_number", ""),
        "insurance_bill_number": getattr(obj, "insurance_bill_number", ""),
        "company_name": getattr(obj, "company_name", ""),
        "customer_type": getattr(obj, "customer_type", ""),
        "payment_method": getattr(obj, "payment_method", "Cash"),
        "billTypeNo": getattr(obj, "billTypeNo", "DIS01"),
        "bill_type": getattr(obj, "bill_type", 2),
        "created_by": getattr(obj, "created_by", None),
        "created_date": getattr(obj, "created_date", None),
        "lastmodified_by": getattr(obj, "lastmodified_by", None),
        "lastmodified_date": getattr(obj, "lastmodified_date", None),
        "branch_code": getattr(obj, "branch_code", None),
        "outlet_code": getattr(obj, "outlet_code", None),
        "hospital_code": getattr(obj, "hospital_code", None),
        "shiftno": getattr(obj, "shiftno", ""),
        "discharge_date": getattr(obj, "discharge_date", None),
        "dischargeDateTime": getattr(obj, "dischargeDateTime", None),
    }
    return _format_raw_bill_doc(doc, patient_map=patient_map, adm_map=adm_map)


def _apply_fields(obj, data, existing=None, request=None):
    """
    Write financial + identity + audit fields from request data onto obj.
    Falls back to existing values for any missing key.
    _to_float() handles all types: Decimal128, Decimal, smart-quoted str, None.
    """
    old_snapshot = {}
    if existing:
        old_snapshot = {
            "total_amount":    _to_float(getattr(existing, "total_amount", 0)),
            "advance_amount":  _to_float(getattr(existing, "advance_amount", 0)),
            "discount_amount": _to_float(getattr(existing, "discount_amount", 0)),
            "net_amount":      _to_float(getattr(existing, "net_amount", 0)),
            "remarks":         str(getattr(existing, "remarks", "") or ""),
            "items":           _parse_items(getattr(existing, "items", []) or []),
        }

    def flt(key):
        val = data.get(key)
        if val is None and existing:
            val = getattr(existing, key, None)
        return _to_float(val)

    def s(key, default=""):
        val = data.get(key)
        if val is None and existing:
            val = getattr(existing, key, default)
        return str(val) if val is not None else default

    raw_items = data.get("items")
    if raw_items is None and existing:
        raw_items = existing.items
    items = _resolve_items_doctor_names(_parse_items(raw_items))

    obj.uhid             = data.get("_canonical_uhid") or s("uhid")
    obj.ip_number        = s("ip_number")
    obj.items            = items

    raw_pm = data.get("pharmacy_medicines")
    if raw_pm is not None:
        obj.pharmacy_medicines = raw_pm
    elif existing and getattr(existing, "pharmacy_medicines", None):
        obj.pharmacy_medicines = existing.pharmacy_medicines

    raw_li = data.get("lab_investigations")
    if raw_li is not None:
        obj.lab_investigations = raw_li
    elif existing and getattr(existing, "lab_investigations", None):
        obj.lab_investigations = existing.lab_investigations

    items_sum = sum(_to_float(it.get("amount", 0)) for it in items)
    meds_val  = flt("medicines_amount")
    imp_val   = flt("implant_amount") if data.get("implant_amount") is not None else flt("implants")
    tax_val   = flt("taxable_amount") + flt("gst_amount") + flt("room_tax")

    # If MEDICINE CHARGES is an item in the items list, avoid double counting
    has_med_item = any(
        isinstance(it, dict) and (
            str(it.get("itemName") or it.get("name") or "").strip().upper() == "MEDICINE CHARGES" or
            it.get("billTypeNo") == "PHARM01" or it.get("bill_type") == 13
        )
        for it in items
    )
    if meds_val == 0 and has_med_item:
        for it in items:
            if isinstance(it, dict) and (
                str(it.get("itemName") or it.get("name") or "").strip().upper() == "MEDICINE CHARGES" or
                it.get("billTypeNo") == "PHARM01" or it.get("bill_type") == 13
            ):
                meds_val = _to_float(it.get("amount", 0))
                break

    effective_meds = 0.0 if has_med_item else meds_val
    gross_calculated = round(items_sum + effective_meds + imp_val + tax_val, 2)

    passed_total = flt("total_amount")
    if gross_calculated > passed_total and (meds_val > 0 or imp_val > 0):
        obj.total_amount = gross_calculated
    else:
        obj.total_amount = passed_total if passed_total > 0 else gross_calculated

    obj.advance_amount   = flt("advance_amount")
    obj.sales_return     = flt("sales_return")
    obj.medicines_amount = meds_val
    obj.implant_amount   = imp_val
    obj.package_amount   = flt("package_amount")
    obj.lab_amount       = flt("lab_amount")
    obj.taxable_amount   = flt("taxable_amount")
    obj.non_tax_amount   = flt("non_tax_amount") or obj.total_amount
    obj.gst_amount       = flt("gst_amount")
    obj.room_tax         = flt("room_tax")
    obj.discount_percent = flt("discount_percent")
    obj.discount_amount  = flt("discount_amount")
    obj.disc_reason      = s("disc_reason")

    expected_net = round(obj.total_amount - obj.discount_amount - obj.advance_amount - obj.sales_return, 2)
    passed_net   = flt("net_amount")
    obj.net_amount = passed_net if abs(passed_net - expected_net) < 0.01 else expected_net
    obj.remarks          = s("remarks")
    obj.shiftno          = s("shiftno")
    obj.payment_method   = s("payment_method", "Cash")

    raw_btn = data.get("billTypeNo")
    if raw_btn is not None and str(raw_btn).strip() != "":
        obj.billTypeNo = str(raw_btn).strip()
    elif not existing or not getattr(existing, "billTypeNo", None):
        obj.billTypeNo = "DIS01"

    raw_bt = data.get("bill_type")
    if raw_bt is not None and str(raw_bt).strip() != "":
        try:
            obj.bill_type = int(raw_bt)
        except (ValueError, TypeError):
            obj.bill_type = 2
    elif not existing or getattr(existing, "bill_type", None) is None:
        obj.bill_type = 2

    # ── Customer Type & Insurance Fields (Strictly from Admission) ───────────
    client, db = get_hms_db()
    ip_num_val = str(getattr(obj, "ip_number", None) or s("ip_number") or "").strip()
    uhid_val = str(getattr(obj, "uhid", None) or s("uhid") or "").strip()

    adm_doc = None
    if ip_num_val:
        try:
            adm_doc = db["hospital_admission"].find_one({"ipNumber": ip_num_val})
        except Exception:
            adm_doc = None
    if not adm_doc and uhid_val:
        try:
            adm_doc = db["hospital_admission"].find_one(
                {"uhid": uhid_val, "is_cancelled": {"$ne": True}},
                sort=[("admissionDateTime", -1)]
            )
        except Exception:
            adm_doc = None

    if adm_doc:
        eff_cust_type = str(adm_doc.get("customer_type") or adm_doc.get("customerType") or adm_doc.get("patient_type") or "").strip() or "GENERAL"
    else:
        eff_cust_type = str(data.get("customer_type") or (data.get("patient_details") or {}).get("customer_type") or getattr(existing, "customer_type", None) or "GENERAL").strip()

    is_insurance = "INSURANCE" in eff_cust_type.upper()
    obj.customer_type = eff_cust_type
    obj.is_insurance_bill = is_insurance

    if is_insurance:
        # Resolve company
        raw_comp = (adm_doc.get("insurance_company") or adm_doc.get("company_code") or "") if adm_doc else ""
        if not raw_comp:
            raw_comp = data.get("company_name") or (data.get("patient_details") or {}).get("company") or (data.get("patient_details") or {}).get("company_code") or ""
        company_name = ""
        if raw_comp:
            try:
                ins_doc = db["hospital_insuranceprovider"].find_one({
                    "$or": [{"company_code": str(raw_comp)}, {"company_name": str(raw_comp)}]
                })
                company_name = ins_doc.get("company_name") if ins_doc else str(raw_comp)
            except Exception:
                company_name = str(raw_comp)
        obj.company_name = company_name or str(raw_comp)

        claim_no = s("claim_number") or (data.get("patient_details") or {}).get("claim_number") or ""
        id_card = s("id_card_number") or (data.get("patient_details") or {}).get("id_card_number") or ""
        if not claim_no or not id_card:
            pd_info = data.get("patient_details") or {}
            pname_val = pd_info.get("patient_name", "") if isinstance(pd_info, dict) else ""
            auto_ins = _resolve_insurance_member_details(uhid=uhid_val, patient_name=pname_val)
            if not claim_no and auto_ins.get("claim_number"):
                claim_no = auto_ins["claim_number"]
            if not id_card and auto_ins.get("id_card_number"):
                id_card = auto_ins["id_card_number"]
        obj.claim_number = claim_no
        obj.id_card_number = id_card

        target_status = str(
            data.get("status")
            or getattr(obj, "status", None)
            or (getattr(existing, "status", None) if existing else "")
            or "Estimate"
        ).strip()
        if target_status == "Estimate":
            obj.insurance_bill_number = ""
        else:
            ins_bill_no = s("insurance_bill_number")
            if not ins_bill_no and existing and getattr(existing, "insurance_bill_number", None):
                ins_bill_no = existing.insurance_bill_number
            if ins_bill_no:
                obj.insurance_bill_number = ins_bill_no
    else:
        # Non-insurance patient (GENERAL, GENERAL IP, BAJAJ EMI, SELF PACKAGE, etc.)
        obj.claim_number = ""
        obj.id_card_number = ""
        obj.insurance_bill_number = ""
        obj.company_name = ""

    # Handle optional next_visit_date
    nv_date = data.get("next_visit_date")
    if nv_date:
        parsed_nv = _parse_dt(nv_date)
        obj.next_visit_date = parsed_nv.date() if parsed_nv else None
    elif "next_visit_date" in data and not nv_date:
        obj.next_visit_date = None
    elif existing and getattr(existing, "next_visit_date", None):
        obj.next_visit_date = existing.next_visit_date

    # Handle user-selected discharge_date / date_of_discharge
    raw_dd = data.get("discharge_date") or data.get("date_of_discharge") or data.get("dischargeDateTime")
    if raw_dd:
        parsed_dd = _parse_discharge_dt(raw_dd)
        if parsed_dd:
            obj.discharge_date = parsed_dd
    elif existing and getattr(existing, "discharge_date", None):
        obj.discharge_date = existing.discharge_date

    # Handle bill_date (default: today's date if creating, or data.get("bill_date"))
    raw_bd = data.get("bill_date")
    if raw_bd:
        parsed_bd = _parse_discharge_dt(raw_bd)
        if parsed_bd:
            obj.bill_date = parsed_bd
    elif existing and getattr(existing, "bill_date", None):
        obj.bill_date = existing.bill_date
    elif not getattr(obj, "bill_date", None):
        obj.bill_date = timezone.now()

    # ── Audit & Organization Fields ──────────────────────────────────────────
    user_id = None
    if request:
        user_id = getattr(request, "user_id", None)
        if not user_id and isinstance(getattr(request, "data", None), dict):
            user_id = request.data.get("auth-user-id") or request.data.get("user_id") or request.data.get("created_by")
    if not user_id:
        user_id = data.get("created_by") or data.get("lastmodified_by") or data.get("user_id") or data.get("auth-user-id")

    user_id = str(user_id).strip() if user_id else None

    branch_code = data.get("branch_code") or data.get("auth-branch-code")
    if not branch_code and request:
        branch_code = getattr(request, "data", {}).get("auth-branch-code") if isinstance(getattr(request, "data", None), dict) else None
        if not branch_code and hasattr(request, "headers"):
            branch_code = request.headers.get("X-Branch-Code") or request.headers.get("branch-code")

    outlet_code = request.data.get('auth-outlet-code') if (request and hasattr(request, "data")) else data.get('auth-outlet-code')

    hospital_code = data.get("hospital_code") or data.get("auth-hospital-code")
    if not hospital_code and request:
        hospital_code = getattr(request, "data", {}).get("auth-hospital-code") if isinstance(getattr(request, "data", None), dict) else None
        if not hospital_code and hasattr(request, "headers"):
            hospital_code = request.headers.get("X-Hospital-Code") or request.headers.get("hospital-code")

    if existing:
        if not branch_code: branch_code = getattr(existing, "branch_code", None)
        if not outlet_code: outlet_code = getattr(existing, "outlet_code", None)
        if not hospital_code: hospital_code = getattr(existing, "hospital_code", None)

    if not getattr(obj, "created_by", None):
        if user_id:
            obj.created_by = user_id
        elif existing and getattr(existing, "created_by", None):
            obj.created_by = existing.created_by

    if not getattr(obj, "created_date", None):
        obj.created_date = timezone.now()

    if user_id:
        obj.lastmodified_by = user_id
    elif existing and getattr(existing, "lastmodified_by", None):
        obj.lastmodified_by = existing.lastmodified_by
    obj.lastmodified_date = timezone.now()

    if branch_code:
        obj.branch_code = str(branch_code).strip()
    if outlet_code:
        obj.outlet_code = str(outlet_code).strip()
    if hospital_code:
        obj.hospital_code = str(hospital_code).strip()

    # ── Edit History Tracking (Only for Billed records) ──────────────────────
    if existing and old_snapshot and getattr(existing, "status", None) == "Billed":
        changes = []
        user_id_str = user_id or getattr(existing, "lastmodified_by", None) or "System"
        edit_reason_str = str(data.get("edit_reason") or data.get("reason") or "").strip()

        track_fields = [
            ("total_amount", "Total Amount"),
            ("advance_amount", "Advance Amount"),
            ("discount_amount", "Discount Amount"),
            ("net_amount", "Net Amount"),
            ("remarks", "Remarks"),
        ]
        for f_key, f_label in track_fields:
            old_val = old_snapshot.get(f_key)
            new_val = getattr(obj, f_key, None)
            if old_val is not None and new_val is not None and str(old_val) != str(new_val):
                changes.append({
                    "edited_by": str(user_id_str),
                    "edited_date": timezone.now().isoformat(),
                    "edit_reason": edit_reason_str,
                    "field_name": f_label,
                    "before_value": str(old_val),
                    "after_value": str(new_val),
                })

        old_items = old_snapshot.get("items", []) or []
        new_items = getattr(obj, "items", []) or []
        if _json.dumps(old_items, sort_keys=True) != _json.dumps(new_items, sort_keys=True):
            changes.append({
                "edited_by": str(user_id_str),
                "edited_date": timezone.now().isoformat(),
                "edit_reason": edit_reason_str,
                "field_name": "Items List",
                "before_value": f"{len(old_items)} item(s)",
                "after_value": f"{len(new_items)} item(s)",
            })

        if not changes and edit_reason_str:
            changes.append({
                "edited_by": str(user_id_str),
                "edited_date": timezone.now().isoformat(),
                "edit_reason": edit_reason_str,
                "field_name": "Bill Update",
                "before_value": "Updated",
                "after_value": "Updated",
            })

        if changes:
            curr_history = getattr(existing, "edit_history", []) or []
            if not isinstance(curr_history, list):
                curr_history = []
def _to_native_list(val):
    if val is None:
        return []
    if isinstance(val, list):
        parsed = val
    elif isinstance(val, dict):
        parsed = [val]
    elif isinstance(val, str):
        s_val = val.strip()
        if not s_val or s_val in ("null", "None", "[]", "{}"):
            return []
        try:
            res = _json.loads(s_val)
            parsed = res if isinstance(res, list) else [res] if isinstance(res, dict) else []
        except Exception:
            return []
    else:
        parsed = []
    return _json.loads(_json.dumps(parsed, default=str))


def _finalize_discharge(ip_number, user_id=None, uhid=None, discharge_date=None):
    """
    Called upon final discharge billing generation (status='Billed') or conversion from Estimate.
    1. Updates Admission:
       - is_discharged = True, is_admitted = False, status = "Discharged", ward_status = "Discharged"
       - sets dischargeDateTime and discharge_date to user-selected discharge date (or now).
       - In room_details and roomShitingDetails:
         makes is_roomActive = False, is_roomCleaned = True, sets endDateTime to discharge date.
       - updates lastmodified_by, lastmodified_date.
    2. Updates Pharmacy Billing:
       - For outlet_code: "OLET001", matching ip_number/uhid, payment_mode: "Credit", billing_status: "Billed", is_ward_request: True
       - Updates billing_status to "Completed", lastmodified_by, lastmodified_date.
    3. Updates Invest Billing:
       - For matching ipNumber/uhid, paymentMethod: "Credit", paymentStatus: "Pending"
       - Updates paymentStatus to "Billed", lastmodified_by, lastmodified_date.
    """
    if not ip_number and not uhid:
        return

    now_dt = timezone.now()
    now_iso = now_dt.isoformat()
    disch_target_dt = _parse_discharge_dt(discharge_date) if discharge_date else None
    if not disch_target_dt:
        disch_target_dt = now_dt
    disch_iso = disch_target_dt.isoformat()
    disch_ymd = disch_target_dt.strftime("%Y-%m-%d")

    user_str = str(user_id).strip() if user_id else "System"

    try:
        client, db = get_hms_db()

        # ── 1. Update Admission & Room Process (strictly by ip_number when provided) ──
        adm = None
        if ip_number:
            adm = Admission.objects.filter(ipNumber=ip_number).first()
        elif uhid:
            adm = Admission.objects.filter(uhid=uhid, is_admitted=True).first()

        if adm:
            adm.is_discharged = True
            adm.is_admitted = False
            adm.dischargeDateTime = disch_target_dt
            if hasattr(adm, "discharge_date"):
                adm.discharge_date = disch_ymd
            if hasattr(adm, "ward_status"):
                adm.ward_status = "Discharged"
            adm.lastmodified_by = user_str
            adm.lastmodified_date = now_dt
            try:
                from .DietOrder import close_patient_diet_plan
                close_patient_diet_plan(ip_number=adm.ipNumber, uhid=adm.uhid, user_id=user_str, reason="Patient discharged")
            except Exception:
                pass

            def _to_native_list(val):
                if val is None:
                    return []
                if isinstance(val, list):
                    parsed = val
                elif isinstance(val, dict):
                    parsed = [val]
                elif isinstance(val, str):
                    s_val = val.strip()
                    if not s_val or s_val in ("null", "None", "[]", "{}"):
                        return []
                    try:
                        res = _json.loads(s_val)
                        parsed = res if isinstance(res, list) else [res] if isinstance(res, dict) else []
                    except Exception:
                        return []
                else:
                    parsed = []
                return _json.loads(_json.dumps(parsed, default=str))

            def _is_auto_cleaned_room(room_no):
                rn = re.sub(r'[\s\-_]+', '', str(room_no or '')).upper()
                return rn == "DLS" or any(k in rn for k in ("CHEMO", "DAYCARE", "DIALYSIS", "DYLS"))

            # Update room_details (strictly as native array)
            room_details = parse_json_field(adm.room_details)
            updated_room_details = []
            for r in (room_details if isinstance(room_details, list) else []):
                if isinstance(r, dict):
                    r_copy = dict(r)
                    if r_copy.get("is_roomActive"):
                        r_copy["is_roomActive"] = False
                        r_copy["is_roomCleaned"] = _is_auto_cleaned_room(
                            r_copy.get("roomNo") or r_copy.get("roomNumber") or r_copy.get("room_number")
                        )
                        r_copy["endDateTime"] = disch_iso
                    # Ensure no extra non-standard date variables exist
                    r_copy.pop("end_time", None)
                    r_copy.pop("endTime", None)
                    updated_room_details.append(r_copy)
                elif r:
                    updated_room_details.append(r)

            # Update roomShitingDetails (strictly as native array)
            shifts = parse_json_field(adm.roomShitingDetails)
            updated_shifts = []
            for s in (shifts if isinstance(shifts, list) else []):
                if isinstance(s, dict):
                    s_copy = dict(s)
                    if s_copy.get("is_roomActive"):
                        s_copy["is_roomActive"] = False
                        s_copy["is_roomCleaned"] = _is_auto_cleaned_room(
                            s_copy.get("newRoomNo") or s_copy.get("roomNo") or s_copy.get("room_number")
                        )
                        s_copy["endDateTime"] = disch_iso
                    # Ensure no extra non-standard date variables exist
                    s_copy.pop("end_time", None)
                    s_copy.pop("endTime", None)
                    updated_shifts.append(s_copy)
                elif s:
                    updated_shifts.append(s)

            # Read advance_payments (strictly as native array)
            adv_payments = parse_json_field(getattr(adm, "advance_payments", []))

            rd_array = _to_native_list(updated_room_details)
            sd_array = _to_native_list(updated_shifts)
            ap_array = _to_native_list(adv_payments)

            # Update ward_status_history status -> "Discharged" without modifying updated_at
            ws_hist_raw = parse_json_field(getattr(adm, "ward_status_history", []))
            ws_hist_updated = []
            for entry in (ws_hist_raw if isinstance(ws_hist_raw, list) else []):
                if isinstance(entry, dict):
                    e_copy = dict(entry)
                    e_copy["status"] = "Discharged"
                    ws_hist_updated.append(e_copy)
                elif entry is not None:
                    ws_hist_updated.append(entry)
            ws_hist_array = _to_native_list(ws_hist_updated)
            if hasattr(adm, "ward_status_history"):
                adm.ward_status_history = ws_hist_array

            adm.room_details       = rd_array
            adm.roomShitingDetails = sd_array
            adm.advance_payments   = ap_array

            adm.save()

            # Sync to MongoDB hospital_admission ensuring all 3 remain native BSON arrays
            ip_str = str(adm.ipNumber)
            db["hospital_admission"].update_one(
                {"$or": [{"ipNumber": ip_str}, {"ip_number": ip_str}, {"mr_number": ip_str}, {"legacy_ip": ip_str}]},
                {"$set": {
                    "is_discharged":       True,
                    "is_admitted":         False,
                    "ward_status":         "Discharged",
                    "ward_status_history": ws_hist_array,
                    "dischargeDateTime":   disch_target_dt,
                    "discharge_date":      disch_ymd,
                    "room_details":       rd_array,
                    "roomShitingDetails": sd_array,
                    "advance_payments":   ap_array,
                    "lastmodified_by":    user_str,
                    "lastmodified_date":  now_dt,
                }}
            )

        # ── 2. Update Pharmacy Billing ───────────────────────────────────────
        # Criteria: strictly bound to IP number so other admissions of the same patient are never affected
        pharm_ip_filter = []
        if ip_number:
            pharm_ip_filter.extend([
                {"inpatient_number": str(ip_number)},
                {"ipNumber": str(ip_number)},
                {"ip_number": str(ip_number)},
                {"ip_no": str(ip_number)},
            ])
        elif uhid:
            pharm_ip_filter.append({"uhid": str(uhid)})

        pharm_match = {
            "$and": [
                {"$or": pharm_ip_filter},
                {"is_deleted": {"$ne": True}},
                {
                    "$or": [
                        {"billing_status": "Pending"},
                        {"billing_status": "Billed"},
                        {"billing_status": {"$regex": "^pending$", "$options": "i"}},
                        {"billing_status": {"$regex": "^billed$", "$options": "i"}},
                    ]
                },
                {
                    "$or": [
                        {"payment_mode": {"$regex": "^credit$", "$options": "i"}},
                        {"paymentMethod": {"$regex": "^credit$", "$options": "i"}},
                        {"payment_details.payment_mode": {"$regex": "^credit$", "$options": "i"}},
                        {"is_ward_request": True},
                    ]
                }
            ]
        }

        # Update in HMS DB hospital_pharmacybilling
        db["hospital_pharmacybilling"].update_many(
            pharm_match,
            {"$set": {
                "billing_status": "Completed",
                "lastmodified_by": user_str,
                "lastmodified_date": now_dt,
            }}
        )

        # Also update in secondary pharmacy DB if present
        try:
            pharm_host = os.getenv("PHARMACY_DB_HOST")
            if not pharm_host or pharm_host == os.getenv("GLOBAL_DB_HOST"):
                pharm_db = client[os.getenv("PHARMACY_DB_NAME", "pharmacy")]
            else:
                pharm_client = MongoClient(pharm_host)
                pharm_db = pharm_client[os.getenv("PHARMACY_DB_NAME", "pharmacy")]
            pharm_db["pharmacy_billing"].update_many(
                pharm_match,
                {"$set": {
                    "billing_status": "Completed",
                    "lastmodified_by": user_str,
                    "lastmodified_date": now_dt,
                }}
            )
        except Exception:
            pass

        # ── 3. Update Invest Billing ─────────────────────────────────────────
        # Criteria: strictly bound to IP number so other admissions of the same patient are never affected
        invest_ip_filter = []
        if ip_number:
            invest_ip_filter.extend([
                {"ipNumber": str(ip_number)},
                {"inpatient_number": str(ip_number)},
                {"ip_number": str(ip_number)},
            ])
        elif uhid:
            invest_ip_filter.append({"uhid": str(uhid)})

        invest_match = {
            "$and": [
                {"$or": invest_ip_filter},
                {"is_active": {"$ne": False}},
                {
                    "$or": [
                        {"paymentStatus": {"$in": ["Pending", "Billed", "pending", "billed"]}},
                        {"payment_status": {"$in": ["Pending", "Billed", "pending", "billed"]}},
                        {"paymentStatus": {"$regex": "^(pending|billed)$", "$options": "i"}},
                        {"payment_status": {"$regex": "^(pending|billed)$", "$options": "i"}},
                    ]
                }
            ]
        }
        db["hospital_investbilling"].update_many(
            invest_match,
            {"$set": {
                "paymentStatus": "Completed",
                "payment_status": "Completed",
                "lastmodified_by": user_str,
                "lastmodified_date": now_dt,
            }}
        )

        # ── 4. Update Implant Request ─────────────────────────────────────────
        # Criteria: strictly bound to IP number so other admissions of the same patient are never affected
        implant_ip_filter = []
        if ip_number:
            implant_ip_filter.extend([
                {"inpatient_number": str(ip_number)},
                {"ipNumber": str(ip_number)},
                {"ip_number": str(ip_number)},
            ])
        elif uhid:
            implant_ip_filter.append({"uhid": str(uhid)})

        implant_match = {
            "$and": [
                {"$or": implant_ip_filter},
                {"is_active": {"$ne": False}},
                {
                    "$or": [
                        {"status": "Pending"},
                        {"status": {"$regex": "^pending$", "$options": "i"}},
                    ]
                }
            ]
        }
        db["hospital_implant_request"].update_many(
            implant_match,
            {"$set": {
                "status": "Completed",
                "lastmodified_by": user_str,
                "lastmodified_date": now_dt,
            }}
        )

        # ── 5. Update Consultation Billing (hospital_billing) ─────────────────
        # Criteria: uhid, payment_status: "Pending"
        # Update: payment_status -> "Completed"
        if not uhid and ip_number:
            try:
                temp_adm = db["hospital_admission"].find_one({"ipNumber": str(ip_number)})
                if temp_adm and temp_adm.get("uhid"):
                    uhid = temp_adm.get("uhid")
            except Exception:
                pass

        if uhid:
            uhid_str = str(uhid).strip()
            db["hospital_billing"].update_many(
                {
                    "uhid": uhid_str,
                    "payment_status": {"$in": ["Pending", "pending", "PENDING"]},
                },
                {"$set": {
                    "payment_status": "Completed",
                    "lastmodified_by": user_str,
                    "lastmodified_date": now_dt,
                }}
            )
            try:
                Billing.objects.filter(
                    patient__uhid=uhid_str,
                    payment_status__iexact="pending"
                ).update(
                    payment_status="Completed",
                    lastmodified_by=user_str,
                    lastmodified_date=now_dt
                )
            except Exception:
                pass

        # Also update by bill_number if discharge items reference specific consultation bill numbers
        if ip_number:
            try:
                disch_doc = db["hospital_dischargebilling"].find_one({
                    "ip_number": str(ip_number),
                    "status": "Billed",
                    "is_cancelled": {"$ne": True}
                }, sort=[("bill_date", -1)])
                if disch_doc:
                    for itm in disch_doc.get("items") or []:
                        if isinstance(itm, dict):
                            if itm.get("source") == "hospital_billing" or itm.get("itemName") == "Consultation OPD":
                                b_no = itm.get("invest_bill_no")
                                if b_no:
                                    db["hospital_billing"].update_one(
                                        {"bill_number": str(b_no), "payment_status": {"$in": ["Pending", "pending", "PENDING"]}},
                                        {"$set": {
                                            "payment_status": "Completed",
                                            "lastmodified_by": user_str,
                                            "lastmodified_date": now_dt,
                                        }}
                                    )
            except Exception:
                pass

        # ── 6. Update Cathlab Intent (hospital_cathlabintent) ──
        # Criteria: matching ONLY IP Number, is_approved: True, is_active: True, is_billed: False / != True
        # Update: hospital_cathlabintent.is_billed -> True (do NOT modify hospital_itemmaster.approved_quantity)
        cathlab_ip_filter = []
        if ip_number:
            raw_ip = str(ip_number).strip()
            clean_ip = raw_ip.replace("/", "")
            cathlab_ip_filter.extend([
                {"ipnumber": raw_ip},
                {"ipnumber": clean_ip},
                {"ipnumber": {"$regex": f"^{re.escape(clean_ip)}$", "$options": "i"}},
                {"ip_number": raw_ip},
                {"ip_number": clean_ip},
                {"ipNumber": raw_ip},
                {"ipNumber": clean_ip},
            ])

        if cathlab_ip_filter:
            cathlab_match = {
                "$and": [
                    {"$or": cathlab_ip_filter},
                    {"is_approved": True},
                    {"is_active": True},
                    {"is_billed": {"$ne": True}},
                ]
            }
            try:
                # 1. Fetch matching unbilled cathlab intent records
                matching_intents = list(db["hospital_cathlabintent"].find(cathlab_match))

                # Also include any intent referenced by bill_object_id in the discharge bill items
                try:
                    disch_doc = db["hospital_dischargebilling"].find_one({
                        "ip_number": str(ip_number),
                        "status": "Billed",
                        "is_cancelled": {"$ne": True}
                    }, sort=[("bill_date", -1)])
                    if disch_doc:
                        for itm in disch_doc.get("items") or []:
                            if isinstance(itm, dict) and itm.get("source") == "hospital_cathlabintent":
                                obj_id_str = itm.get("bill_object_id")
                                if obj_id_str:
                                    try:
                                        extra_doc = db["hospital_cathlabintent"].find_one({
                                            "_id": ObjectId(obj_id_str),
                                            "is_approved": True,
                                            "is_active": True,
                                            "is_billed": {"$ne": True}
                                        })
                                        if extra_doc and not any(str(d.get("_id")) == str(extra_doc.get("_id")) for d in matching_intents):
                                            matching_intents.append(extra_doc)
                                    except Exception:
                                        pass
                except Exception:
                    pass

                # 2. Atomically mark each intent as billed (do not update hospital_itemmaster.approved_quantity)
                for intent_doc in matching_intents:
                    if "_id" not in intent_doc:
                        continue
                    db["hospital_cathlabintent"].update_one(
                        {"_id": intent_doc["_id"], "is_billed": {"$ne": True}},
                        {"$set": {
                            "is_billed": True,
                            "lastmodified_by": user_str,
                            "lastmodified_date": now_dt,
                        }}
                    )
            except Exception as e:
                logger.error(f"Error in updating cathlab intent for IP {ip_number}: {e}")

    except Exception as e:
        import traceback
        print(f"Error in _finalize_discharge for IP {ip_number}: {e}")
        traceback.print_exc()


def _mark_admission_discharged(ip_number, user_id=None, uhid=None, discharge_date=None):
    _finalize_discharge(ip_number, user_id=user_id, uhid=uhid, discharge_date=discharge_date)


def _revert_finalize_discharge(ip_number, user_id=None, uhid=None, billing=None):
    """
    Called upon discharge billing cancellation.
    Reverts all changes made during _finalize_discharge:

    1. Admission (hospital_admission & Admission model):
       - is_admitted = True, is_Admitted = True
       - is_discharged = False, is_Discharged = False
       - status = "Admitted", ward_status = "Sent for billing"
       - dischargeDateTime = None, discharge_date = None
       - In room_details array:
         For the last element: is_roomActive = True, is_roomCleaned = False, endDateTime = None
       - In roomShitingDetails array:
         For the last element: is_roomActive = True, is_roomCleaned = False, endDateTime = None

    2. Pharmacy Billing (hospital_pharmacybilling & pharmacy_billing):
       - billing_status: "Completed" -> "Billed"

    3. Invest Billing (hospital_investbilling):
       - paymentStatus: "Completed" -> "Pending"
       - payment_status: "Completed" -> "Pending"

    4. Cathlab Intent (hospital_cathlabintent):
       - is_billed: True -> False (does NOT modify hospital_itemmaster.approved_quantity)

    5. Implant Request (hospital_implant_request):
       - status: "Completed" -> "Pending"

    6. Consultation Billing (hospital_billing & Billing model):
       - payment_status: "Completed" -> "Pending"
    """
    if not ip_number and not uhid and not billing:
        return

    if billing:
        if not ip_number:
            ip_number = getattr(billing, "ip_number", None) or getattr(billing, "inpatient_number", None)
        if not uhid:
            uhid = getattr(billing, "uhid", None)

    now_dt = timezone.now()
    user_str = str(user_id).strip() if user_id else "System"

    try:
        client, db = get_hms_db()

        # Build IP number variants (both with and without slashes)
        ip_variants = []
        if ip_number:
            raw_ip = str(ip_number).strip()
            clean_ip = raw_ip.replace("/", "")
            ip_variants.extend([raw_ip, clean_ip])

        # ── 1. Revert Admission & Room Details (strictly by ipNumber when provided) ──
        adm = None
        for iv in ip_variants:
            adm = Admission.objects.filter(ipNumber=iv).first()
            if adm:
                break
        if not adm and not ip_variants and uhid:
            adm = Admission.objects.filter(uhid=str(uhid).strip()).order_by("-admission_id").first()

        adm_doc = None
        for iv in ip_variants:
            adm_doc = db["hospital_admission"].find_one({
                "$or": [{"ipNumber": iv}, {"ip_number": iv}, {"mr_number": iv}, {"legacy_ip": iv}]
            })
            if adm_doc:
                break
        if not adm_doc and not ip_variants and uhid:
            adm_doc = db["hospital_admission"].find_one(
                {"uhid": str(uhid).strip()},
                sort=[("created_date", -1)]
            )

        # Read room_details
        room_details = []
        if adm and adm.room_details:
            room_details = parse_json_field(adm.room_details)
        if (not room_details or not isinstance(room_details, list)) and adm_doc:
            room_details = adm_doc.get("room_details") or []
        if isinstance(room_details, str):
            room_details = parse_json_field(room_details)

        # Read roomShitingDetails first so we know whether the latest active room is a shift
        shifts = []
        if adm and adm.roomShitingDetails:
            shifts = parse_json_field(adm.roomShitingDetails)
        if (not shifts or not isinstance(shifts, list)) and adm_doc:
            shifts = adm_doc.get("roomShitingDetails") or []
        if isinstance(shifts, str):
            shifts = parse_json_field(shifts)

        raw_shifts_list = [s for s in (shifts if isinstance(shifts, list) else []) if s]
        has_shifts = any(isinstance(s, dict) for s in raw_shifts_list)

        updated_room_details = []
        raw_rd_list = [r for r in (room_details if isinstance(room_details, list) else []) if r]
        for idx, r in enumerate(raw_rd_list):
            if isinstance(r, dict):
                r_copy = dict(r)
                if not has_shifts and idx == len(raw_rd_list) - 1:
                    r_copy["is_roomActive"] = True
                    r_copy["is_roomCleaned"] = False
                    r_copy["endDateTime"] = None
                else:
                    r_copy["is_roomActive"] = False
                r_copy.pop("end_time", None)
                r_copy.pop("endTime", None)
                updated_room_details.append(r_copy)
            elif r:
                updated_room_details.append(r)

        updated_shifts = []
        for idx, s in enumerate(raw_shifts_list):
            if isinstance(s, dict):
                s_copy = dict(s)
                if idx == len(raw_shifts_list) - 1:
                    s_copy["is_roomActive"] = True
                    s_copy["is_roomCleaned"] = False
                    s_copy["endDateTime"] = None
                else:
                    s_copy["is_roomActive"] = False
                s_copy.pop("end_time", None)
                s_copy.pop("endTime", None)
                updated_shifts.append(s_copy)
            elif s:
                updated_shifts.append(s)

        rd_array = _to_native_list(updated_room_details)
        sd_array = _to_native_list(updated_shifts)

        revert_history_entry = {
            "previous_status": getattr(adm, "ward_status", None) or "Discharged",
            "status": "Sent for billing",
            "updated_by": user_str,
            "updated_at": now_dt.isoformat() if hasattr(now_dt, "isoformat") else str(now_dt),
            "source": "discharge_revert",
        }
        if adm:
            adm.is_discharged = False
            adm.is_admitted = True
            adm.dischargeDateTime = None
            if hasattr(adm, "discharge_date"):
                adm.discharge_date = None
            adm.ward_status = "Sent for billing"
            ws_hist = parse_json_field(getattr(adm, "ward_status_history", []))
            if not isinstance(ws_hist, list):
                ws_hist = []
            ws_hist.append(revert_history_entry)
            adm.ward_status_history = ws_hist
            adm.status = "Admitted"
            adm.room_details = rd_array
            adm.roomShitingDetails = sd_array
            adm.lastmodified_by = user_str
            adm.lastmodified_date = now_dt
            try:
                from .DietOrder import close_patient_diet_plan
                close_patient_diet_plan(ip_number=adm.ipNumber, uhid=adm.uhid, user_id=user_str, reason="Patient discharged")
            except Exception:
                pass
            try:
                adm.save()
            except Exception as e:
                logger.error(f"Error saving SQL Admission on revert: {e}")

        # Update in MongoDB hospital_admission (strictly by IP number when available)
        adm_query = []
        for iv in ip_variants:
            adm_query.extend([{"ipNumber": iv}, {"ip_number": iv}, {"mr_number": iv}, {"legacy_ip": iv}])
        if not adm_query and uhid:
            adm_query.append({"uhid": str(uhid).strip()})

        if adm_query:
            db["hospital_admission"].update_many(
                {"$or": adm_query},
                {
                    "$set": {
                        "is_discharged": False,
                        "is_Discharged": False,
                        "is_admitted": True,
                        "is_Admitted": True,
                        "ward_status": "Sent for billing",
                        "status": "Admitted",
                        "dischargeDateTime": None,
                        "discharge_date": None,
                        "room_details": rd_array,
                        "roomShitingDetails": sd_array,
                        "lastmodified_by": user_str,
                        "lastmodified_date": now_dt,
                    },
                    "$push": {
                        "ward_status_history": revert_history_entry,
                    },
                }
            )

        # ── 2. Revert Pharmacy Billing (hospital_pharmacybilling) ───────────
        pharm_ip_filter = []
        for iv in ip_variants:
            pharm_ip_filter.extend([
                {"inpatient_number": iv},
                {"ipNumber": iv},
                {"ip_number": iv},
                {"ip_no": iv},
            ])
        if uhid:
            pharm_ip_filter.append({"uhid": str(uhid).strip()})

        if pharm_ip_filter:
            pharm_match = {
                "$and": [
                    {"$or": pharm_ip_filter},
                    {"billing_status": {"$in": ["Completed", "completed", "COMPLETED"]}},
                ]
            }
            db["hospital_pharmacybilling"].update_many(
                pharm_match,
                {"$set": {
                    "billing_status": "Billed",
                    "lastmodified_by": user_str,
                    "lastmodified_date": now_dt,
                }}
            )
            try:
                pharm_host = os.getenv("PHARMACY_DB_HOST")
                if not pharm_host or pharm_host == os.getenv("GLOBAL_DB_HOST"):
                    pharm_db = client[os.getenv("PHARMACY_DB_NAME", "pharmacy")]
                else:
                    pharm_client = MongoClient(pharm_host)
                    pharm_db = pharm_client[os.getenv("PHARMACY_DB_NAME", "pharmacy")]
                pharm_db["pharmacy_billing"].update_many(
                    pharm_match,
                    {"$set": {
                        "billing_status": "Billed",
                        "lastmodified_by": user_str,
                        "lastmodified_date": now_dt,
                    }}
                )
            except Exception:
                pass

        # ── 3. Revert Invest Billing (hospital_investbilling) ────────────────
        invest_ip_filter = []
        for iv in ip_variants:
            invest_ip_filter.extend([
                {"ipNumber": iv},
                {"inpatient_number": iv},
                {"ip_number": iv},
            ])
        if uhid:
            invest_ip_filter.append({"uhid": str(uhid).strip()})

        if invest_ip_filter:
            invest_match = {
                "$and": [
                    {"$or": invest_ip_filter},
                    {
                        "$or": [
                            {"paymentStatus": {"$in": ["Completed", "completed", "COMPLETED"]}},
                            {"payment_status": {"$in": ["Completed", "completed", "COMPLETED"]}},
                        ]
                    }
                ]
            }
            db["hospital_investbilling"].update_many(
                invest_match,
                {"$set": {
                    "paymentStatus": "Pending",
                    "payment_status": "Pending",
                    "lastmodified_by": user_str,
                    "lastmodified_date": now_dt,
                }}
            )

        # ── 4. Revert Cathlab Intent & Item Master ───────────────────────────
        cathlab_ip_filter = []
        for iv in ip_variants:
            cathlab_ip_filter.extend([
                {"ipnumber": iv},
                {"ipnumber": {"$regex": f"^{re.escape(iv)}$", "$options": "i"}},
                {"ip_number": iv},
                {"ipNumber": iv},
            ])

        matching_intents = []
        if cathlab_ip_filter:
            try:
                matching_intents = list(db["hospital_cathlabintent"].find({
                    "$and": [
                        {"$or": cathlab_ip_filter},
                        {"is_billed": True},
                    ]
                }))
            except Exception:
                pass

        # Also collect from billing.items if specific cathlab items were referenced
        if billing:
            for itm in getattr(billing, "items", []) or []:
                if isinstance(itm, dict) and itm.get("source") == "hospital_cathlabintent":
                    obj_id_str = itm.get("bill_object_id")
                    if obj_id_str:
                        try:
                            extra_doc = db["hospital_cathlabintent"].find_one({"_id": ObjectId(obj_id_str)})
                            if extra_doc and not any(str(d.get("_id")) == str(extra_doc.get("_id")) for d in matching_intents):
                                matching_intents.append(extra_doc)
                        except Exception:
                            pass

        # Mark matched cathlab intents is_billed -> False (do not modify hospital_itemmaster.approved_quantity)
        matched_intent_ids = [d["_id"] for d in matching_intents if "_id" in d]
        if matched_intent_ids:
            db["hospital_cathlabintent"].update_many(
                {"_id": {"$in": matched_intent_ids}},
                {"$set": {
                    "is_billed": False,
                    "lastmodified_by": user_str,
                    "lastmodified_date": now_dt,
                }}
            )
        elif cathlab_ip_filter:
            db["hospital_cathlabintent"].update_many(
                {
                    "$and": [
                        {"$or": cathlab_ip_filter},
                        {"is_billed": True},
                    ]
                },
                {"$set": {
                    "is_billed": False,
                    "lastmodified_by": user_str,
                    "lastmodified_date": now_dt,
                }}
            )

        # ── 5. Revert Implant Request (hospital_implant_request) ─────────────
        implant_ip_filter = []
        for iv in ip_variants:
            implant_ip_filter.extend([
                {"inpatient_number": iv},
                {"ipNumber": iv},
                {"ip_number": iv},
            ])
        if uhid:
            implant_ip_filter.append({"uhid": str(uhid).strip()})

        if implant_ip_filter:
            db["hospital_implant_request"].update_many(
                {
                    "$and": [
                        {"$or": implant_ip_filter},
                        {"status": {"$in": ["Completed", "completed", "COMPLETED"]}},
                    ]
                },
                {"$set": {
                    "status": "Pending",
                    "lastmodified_by": user_str,
                    "lastmodified_date": now_dt,
                }}
            )

        # ── 6. Revert Consultation Billing (hospital_billing & Billing model) ─
        if billing:
            for itm in getattr(billing, "items", []) or []:
                if isinstance(itm, dict):
                    if itm.get("source") == "hospital_billing" or itm.get("itemName") == "Consultation OPD":
                        b_no = itm.get("invest_bill_no")
                        if b_no:
                            db["hospital_billing"].update_one(
                                {"bill_number": str(b_no), "payment_status": {"$in": ["Completed", "completed", "COMPLETED"]}},
                                {"$set": {
                                    "payment_status": "Pending",
                                    "lastmodified_by": user_str,
                                    "lastmodified_date": now_dt,
                                }}
                            )
                            try:
                                Billing.objects.filter(
                                    bill_number=str(b_no),
                                    payment_status__iexact="completed"
                                ).update(
                                    payment_status="Pending",
                                    lastmodified_by=user_str,
                                    lastmodified_date=now_dt
                                )
                            except Exception:
                                pass

        # Also sync hospital_dischargebilling status: "Cancelled", is_cancelled: True in MongoDB
        if billing:
            d_id = getattr(billing, "discharge_id", None) or getattr(billing, "id", None)
            if d_id:
                try:
                    db["hospital_dischargebilling"].update_one(
                        {"$or": [{"discharge_id": int(d_id) if str(d_id).isdigit() else d_id}, {"discharge_id": str(d_id)}, {"_id": d_id}]},
                        {"$set": {
                            "status": "Cancelled",
                            "is_cancelled": True,
                            "cancelled_by": user_str,
                            "cancelled_date": now_dt,
                            "cancelled_reason": getattr(billing, "cancelled_reason", "") or "",
                            "lastmodified_by": user_str,
                            "lastmodified_date": now_dt,
                        }}
                    )
                except Exception:
                    pass

    except Exception as e:
        logger.error(f"Error in _revert_finalize_discharge for IP {ip_number}: {e}", exc_info=True)


def _revert_admission_discharge(ip_number):
    _revert_finalize_discharge(ip_number)


def _build_pharmacy_medicines(pharm_docs, db):
    """
    Extract itemized medicines from pharmacy billing documents, resolving medicine
    names and unit prices from hospital_pharmacyitem collection.
    """
    missing_ids = set()
    for doc in pharm_docs:
        for med in (doc.get("medicine_particulars") or []):
            if isinstance(med, dict):
                iid = med.get("item_id")
                if iid:
                    try:
                        missing_ids.add(int(iid))
                    except Exception:
                        pass
                    missing_ids.add(str(iid).strip())

    name_cache = {}
    price_cache = {}
    if missing_ids:
        try:
            int_ids = [x for x in missing_ids if isinstance(x, int)]
            str_ids = [str(x) for x in missing_ids]
            or_clauses = []
            if int_ids:
                or_clauses.append({"item_id": {"$in": int_ids}})
            if str_ids:
                or_clauses.append({"item_id": {"$in": str_ids}})
            query = {"$or": or_clauses} if len(or_clauses) > 1 else (or_clauses[0] if or_clauses else {})
            if query:
                for pi in db["hospital_pharmacyitem"].find(
                    query,
                    {"item_id": 1, "item_name": 1, "name": 1, "brand_name": 1, "medicine_name": 1, "unit_price": 1, "packing_price": 1, "mrp": 1}
                ):
                    sid = str(pi.get("item_id"))
                    rname = str(pi.get("item_name") or pi.get("name") or pi.get("brand_name") or pi.get("medicine_name") or "").strip()
                    if rname:
                        name_cache[sid] = rname
                        try:
                            name_cache[int(sid)] = rname
                        except Exception:
                            pass
                    p_val = _to_float(pi.get("unit_price") or pi.get("mrp") or pi.get("packing_price") or 0)
                    price_cache[sid] = p_val
                    try:
                        price_cache[int(sid)] = p_val
                    except Exception:
                        pass
        except Exception as e:
            print(f"Error querying hospital_pharmacyitem: {e}")

        # Secondary fallback if any still missing
        still_missing = [mid for mid in missing_ids if str(mid) not in name_cache and mid not in name_cache]
        if still_missing:
            try:
                int_sm = [x for x in still_missing if isinstance(x, int)]
                str_sm = [str(x) for x in still_missing]
                sm_clauses = []
                if int_sm: sm_clauses.append({"medicine_particulars.item_id": {"$in": int_sm}})
                if str_sm: sm_clauses.append({"medicine_particulars.item_id": {"$in": str_sm}})
                sm_q = {"$or": sm_clauses} if len(sm_clauses) > 1 else (sm_clauses[0] if sm_clauses else {})
                if sm_q:
                    for pb in db["hospital_pharmacybilling"].find(
                        {"$and": [sm_q, {"medicine_particulars.item_name": {"$exists": True, "$ne": ""}}]},
                        {"medicine_particulars": 1}
                    ).limit(50):
                        for m in (pb.get("medicine_particulars") or []):
                            mid = m.get("item_id")
                            m_name = m.get("item_name") or m.get("name") or m.get("itemName")
                            if m_name:
                                smid = str(mid)
                                if smid not in name_cache:
                                    name_cache[smid] = str(m_name).strip()
                                if smid not in price_cache and m.get("price"):
                                    price_cache[smid] = _to_float(m.get("price"))
            except Exception:
                pass

    pharmacy_medicines = []
    total_pharm_amt = 0.0
    for doc in pharm_docs:
        tot_amt = _to_float(
            doc.get("netAmount") or doc.get("net_amount") or doc.get("totalAmount") or doc.get("total_amount") or 0
        )
        disp_hist = doc.get("dispatch_history") or []
        last_disp_bno = disp_hist[-1].get("bill_no") if (isinstance(disp_hist, list) and disp_hist and isinstance(disp_hist[-1], dict)) else ""
        bill_no = str(doc.get("bill_no") or last_disp_bno or doc.get("Bill_id") or "")
        meds = doc.get("medicine_particulars", [])
        calc_tot = 0.0
        doc_med_items = []
        if isinstance(meds, list):
            for med in meds:
                if isinstance(med, dict):
                    qty = float(med.get("qty") or med.get("quantity") or 1)
                    iid = str(med.get("item_id") or "")
                    iid_int = int(iid) if iid.isdigit() else None
                    rate = _to_float(
                        med.get("price") or med.get("rate") or med.get("mrp") or
                        price_cache.get(iid) or (price_cache.get(iid_int) if iid_int is not None else None) or 0
                    )
                    d_val = _to_float(med.get("discount") or 0)
                    amt = _to_float(med.get("amount") or med.get("calculated_price"))
                    if amt == 0:
                        if rate > 0:
                            amt = max(0.0, rate * qty - d_val)
                        elif len(meds) == 1 and tot_amt > 0:
                            amt = tot_amt
                            rate = round(tot_amt / max(qty, 1), 2)
                    calc_tot += amt
                    resolved_name = (
                        med.get("item_name") or
                        med.get("name") or
                        med.get("itemName") or
                        name_cache.get(iid) or
                        (name_cache.get(iid_int) if iid_int is not None else None) or
                        f"Medicine {iid}"
                    )
                    iname = str(resolved_name).strip()
                    batch = str(med.get("batch_number") or "").strip()
                    doc_med_items.append({
                        "item_id": iid,
                        "itemName": iname,
                        "name": iname,
                        "item_name": iname,
                        "batch_number": batch,
                        "quantity": qty,
                        "rate": rate,
                        "price": rate,
                        "discount": d_val,
                        "amount": amt,
                        "bill_no": bill_no,
                        "category": "MEDICINE / PHARMACY CHARGES",
                        "source": "pharmacy",
                        "item_description": f"Batch: {batch}" if batch else "",
                    })
        if tot_amt == 0:
            tot_amt = calc_tot
        elif doc_med_items and abs(tot_amt - calc_tot) > 0.001:
            diff = round(tot_amt - calc_tot, 2)
            last_item = doc_med_items[-1]
            last_item["amount"] = round(last_item["amount"] + diff, 2)
            if last_item.get("quantity", 1) == 1:
                last_item["rate"] = last_item["amount"]
                last_item["price"] = last_item["amount"]

        pharmacy_medicines.extend(doc_med_items)
        total_pharm_amt += tot_amt

    total_pharm_amt = round(total_pharm_amt, 2)
    return pharmacy_medicines, total_pharm_amt


# ─────────────────────────────────────────────────────────────────────────────
# Search Discharge Patient
# GET /search-discharge-patient/?uhid=… OR ?ipNumber=…
# ─────────────────────────────────────────────────────────────────────────────

# ─────────────────────────────────────────────────────────────────────────────
# Search Discharge Patient
# GET /search-discharge-patient/?uhid=… OR ?ipNumber=…
# ─────────────────────────────────────────────────────────────────────────────

@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def search_discharge_patient(request):
    ensure_discharge_indexes()
    client, db = get_hms_db()

    uhid      = request.GET.get("uhid",     "").strip()
    ip_number = (request.GET.get("ipNumber", "") or request.GET.get("ip_number", "")).strip()

    if not uhid and not ip_number:
        return Response(
            {"error": "Provide uhid or ipNumber"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    for_print = request.GET.get("for_print") in ["true", "1", "True"]
    allow_discharged = request.GET.get("allow_discharged") in ["true", "1", "True"] or for_print
    patient_doc   = None
    admission_doc = None

    try:
        # Strictly prioritize ip_number lookup: admission episode is uniquely identified by IP number,
        # ensuring that re-admitted patients under the same UHID resolve their specific admission date & room.
        if ip_number:
            admission_doc = db["hospital_admission"].find_one({"ipNumber": ip_number})
            if not admission_doc:
                admission_doc = db["hospital_admission"].find_one({
                    "$or": [
                        {"ip_number": ip_number},
                        {"mr_number": ip_number},
                        {"legacy_ip": ip_number},
                    ]
                })
            if not allow_discharged and (not admission_doc or not admission_doc.get("is_admitted") or admission_doc.get("is_cancelled")):
                return Response({"error": "Not Admitted"}, status=status.HTTP_404_NOT_FOUND)
            elif allow_discharged and (not admission_doc or admission_doc.get("is_cancelled")):
                return Response({"error": "Admission record not found"}, status=status.HTTP_404_NOT_FOUND)

            p_uhid = admission_doc.get("uhid") if admission_doc else uhid
            patient_doc, canonical_uhid = resolve_canonical_patient(db, p_uhid)
            if not patient_doc and uhid:
                patient_doc, canonical_uhid = resolve_canonical_patient(db, uhid)
            if not patient_doc or not canonical_uhid:
                return Response({"error": "Patient not found in Patient Master"}, status=status.HTTP_404_NOT_FOUND)
            if admission_doc and admission_doc.get("uhid") != canonical_uhid:
                try:
                    db["hospital_admission"].update_one(
                        {"_id": admission_doc["_id"]},
                        {"$set": {"uhid": canonical_uhid}}
                    )
                    admission_doc["uhid"] = canonical_uhid
                except Exception:
                    pass

        elif uhid:
            patient_doc, canonical_uhid = resolve_canonical_patient(db, uhid)
            if not patient_doc or not canonical_uhid:
                return Response({"error": "Patient not found in Patient Master"}, status=status.HTTP_404_NOT_FOUND)

            uhid = canonical_uhid

            if not allow_discharged:
                # Always pick the current active, non-discharged admission first
                admission_doc = db["hospital_admission"].find_one(
                    {
                        "uhid": uhid,
                        "is_admitted": True,
                        "is_discharged": {"$ne": True},
                        "is_cancelled": {"$ne": True},
                        "ward_status": {"$nin": ["Discharged", "Already Discharged", "discharged", "already discharged"]},
                        "status": {"$nin": ["Discharged", "discharged"]},
                    },
                    sort=[("admissionDateTime", -1), ("_id", -1)]
                )
                if not admission_doc:
                    admission_doc = db["hospital_admission"].find_one(
                        {"uhid": uhid, "is_admitted": True, "is_cancelled": {"$ne": True}},
                        sort=[("admissionDateTime", -1), ("_id", -1)]
                    )
            else:
                admission_doc = db["hospital_admission"].find_one(
                    {"uhid": uhid, "is_cancelled": {"$ne": True}},
                    sort=[("admissionDateTime", -1), ("_id", -1)]
                )
                if not admission_doc:
                    admission_doc = db["hospital_admission"].find_one(
                        {"uhid": uhid},
                        sort=[("admissionDateTime", -1), ("_id", -1)]
                    )

            if not allow_discharged and (not admission_doc or not admission_doc.get("is_admitted") or admission_doc.get("is_cancelled")):
                return Response({"error": "Not Admitted"}, status=status.HTTP_404_NOT_FOUND)
            elif allow_discharged and (not admission_doc or admission_doc.get("is_cancelled")):
                return Response({"error": "Admission record not found"}, status=status.HTTP_404_NOT_FOUND)

    except Exception as e:
        return Response(
            {"error": f"Lookup failed: {str(e)}"},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    ward_status = str(admission_doc.get("ward_status") or "").strip()
    if not allow_discharged:
        # Verify patient discharge state: if already discharged, disallow billing again
        adm_status = str(admission_doc.get("status") or "").strip()
        is_discharged = bool(admission_doc.get("is_discharged", False))

        if ward_status.lower() in ["discharged", "already discharged"] or adm_status.lower() == "discharged" or is_discharged is True:
            return Response(
                {"error": "Already Discharged", "message": "Patient is already discharged"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Check if an active Billed DischargeBilling record exists for this IP number (indexed fast query)
        ip_num_str = str(admission_doc.get("ipNumber") or "").strip()
        existing_billed = db["hospital_dischargebilling"].find_one({
            "ip_number": ip_num_str,
            "status": "Billed",
            "is_cancelled": {"$ne": True}
        })
        if existing_billed:
            return Response(
                {"error": "Already Discharged", "message": "Discharge bill already generated for this admission"},
                status=status.HTTP_400_BAD_REQUEST,
            )

    adm_dt = admission_doc.get("admissionDateTime")
    adm_ist = _to_ist_dt(adm_dt)
    if adm_ist:
        adm_str = adm_ist.strftime("%d-%m-%Y %I:%M %p")
    elif isinstance(adm_dt, _date):
        adm_str = adm_dt.strftime("%d-%m-%Y")
    elif isinstance(adm_dt, str) and adm_dt:
        adm_str = adm_dt
    else:
        adm_str = ""

    # Resolve latest room / bed and room category
    room_details = parse_json_field(admission_doc.get("room_details", []))
    current_room = ""
    current_bed = ""
    current_room_cat = "GENERAL WARD"
    if room_details and isinstance(room_details, list):
        last_room = room_details[-1]
        if isinstance(last_room, dict):
            current_room = str(last_room.get("roomNo") or last_room.get("roomNumber") or last_room.get("room_number") or "")
            current_bed  = str(last_room.get("bedNo") or last_room.get("bedNumber") or last_room.get("bed_number") or "")

    shiftings_details = parse_json_field(admission_doc.get("roomShitingDetails", []))
    if shiftings_details and isinstance(shiftings_details, list):
        active_shifts = [s for s in shiftings_details if isinstance(s, dict) and s.get("is_roomActive")]
        if active_shifts:
            last_shift = active_shifts[-1]
            current_room = str(last_shift.get("newRoomNo") or current_room)
            current_bed  = str(last_shift.get("newBedNo") or current_bed)

    total_days = 0
    if adm_ist:
        today = _datetime.now(_IST_TZ).date()
        total_days = max(1, (today - adm_ist.date()).days + 1)
    elif adm_dt:
        try:
            today = _datetime.now(_IST_TZ).date()
            adm_date = adm_dt if isinstance(adm_dt, _date) else _parse_dt(adm_dt).date()
            total_days = max(1, (today - adm_date).days + 1)
        except Exception:
            total_days = 1
    else:
        total_days = 1

    # Advance Payments calculation (only Paid advances count toward advance_amount; Pending advances block billing)
    total_advance = 0.0
    pending_advance_amount = 0.0
    pending_advance_bills = []
    adv_payments = parse_json_field(admission_doc.get("advance_payments", []))
    for adv in adv_payments:
        if not isinstance(adv, dict) or not adv.get("is_advanceActive"):
            continue
        adv_status = str(adv.get("status", "")).strip().lower()
        amt = _to_float(adv.get("advance_amount", 0))
        refunds = adv.get("refund_details", [])
        ref_amt = 0.0
        if isinstance(refunds, list):
            for r in refunds:
                if isinstance(r, dict):
                    ref_amt += _to_float(r.get("refunded_amount", 0))
        net_adv = max(0.0, amt - ref_amt)
        if adv_status == "paid":
            total_advance += net_adv
        elif adv_status == "pending":
            pending_advance_amount += net_adv
            b_ref = str(adv.get("bill_no") or adv.get("bill_number") or adv.get("advance_id") or "").strip()
            if b_ref:
                pending_advance_bills.append(b_ref)

    addr_parts = [patient_doc.get("permanent_address", ""), patient_doc.get("area", ""), patient_doc.get("city", ""), patient_doc.get("state", ""), patient_doc.get("zipcode", "")]
    full_address = ", ".join([str(x).strip() for x in addr_parts if x and str(x).strip()])

    doc_id = str(admission_doc.get("admittingDoctor") or "")
    doc_name, dept_name = _resolve_doctor_and_department(doc_id)
    if not doc_name:
        doc_name = _resolve_employee_name(doc_id) if doc_id else ""
    if not dept_name:
        dept_name = _resolve_department_name(admission_doc.get("department") or admission_doc.get("admittingDepartment") or "")
    if dept_name and (dept_name.upper().startswith("DEPT") or not any(c.isspace() for c in dept_name)):
        resolved_dn = _resolve_department_name(dept_name)
        if resolved_dn:
            dept_name = resolved_dn
    if not dept_name or dept_name.upper().startswith("DEPT"):
        dept_name = "General"

    disch_dt = admission_doc.get("dischargeDateTime") or admission_doc.get("discharge_date")
    disch_str = ""
    if isinstance(disch_dt, _datetime):
        ist_disch = _to_ist_dt(disch_dt)
        disch_str = ist_disch.strftime("%d-%m-%Y") if ist_disch else disch_dt.strftime("%d-%m-%Y")
    elif isinstance(disch_dt, _date):
        disch_str = disch_dt.strftime("%d-%m-%Y")
    elif isinstance(disch_dt, str) and disch_dt:
        parsed_dd = _parse_dt(disch_dt)
        disch_str = parsed_dd.strftime("%d-%m-%Y") if parsed_dd else disch_dt[:10]

    # If discharge date is missing on admission, check room endDateTime or discharge billing
    if not disch_str:
        if room_details and isinstance(room_details, list):
            for r in reversed(room_details):
                if isinstance(r, dict) and r.get("endDateTime"):
                    e_val = r.get("endDateTime")
                    e_p = _parse_dt(e_val) if isinstance(e_val, str) else e_val
                    if e_p:
                        e_ist = _to_ist_dt(e_p)
                        disch_str = e_ist.strftime("%d-%m-%Y") if e_ist else e_p.strftime("%d-%m-%Y")
                        break
        search_ip = str(admission_doc.get("ipNumber") or admission_doc.get("ip_number") or ip_number or "").strip()
        if not disch_str and search_ip:
            try:
                b_match = db["hospital_dischargebilling"].find_one({
                    "$or": [{"ip_number": search_ip}, {"ipNumber": search_ip}, {"mr_number": search_ip}, {"legacy_ip": search_ip}],
                    "is_cancelled": {"$ne": True}
                })
                if b_match:
                    b_dt = b_match.get("discharge_date") or b_match.get("dischargeDateTime") or b_match.get("bill_date")
                    if b_dt:
                        b_p = _parse_dt(b_dt) if isinstance(b_dt, str) else b_dt
                        if b_p:
                            b_ist = _to_ist_dt(b_p)
                            disch_str = b_ist.strftime("%d-%m-%Y") if b_ist else b_p.strftime("%d-%m-%Y")
            except Exception:
                pass

    guardian_val = patient_doc.get("guardian_name") or patient_doc.get("spouse_name") or patient_doc.get("father_name") or patient_doc.get("emergency_contact") or ""
    guardian_type_val = _normalize_guardian_type(patient_doc.get("guardian_type"), pt_dict=patient_doc)

    # Strictly determine Billing Type from admission alone - NEVER fall back to patient_doc or member master
    adm_cust_raw = (admission_doc.get("customer_type") or admission_doc.get("customerType") or admission_doc.get("patient_type") or "").strip()
    cust_type = adm_cust_raw if adm_cust_raw else "GENERAL"
    is_insurance = "INSURANCE" in cust_type.upper()

    # Resolve full insurance company name strictly from admission if insurance patient
    raw_company = ""
    company_name = ""
    if is_insurance:
        raw_company = admission_doc.get("insurance_company") or admission_doc.get("company_code") or ""
        if raw_company:
            try:
                ins_doc = db["hospital_insuranceprovider"].find_one({
                    "$or": [
                        {"company_code": str(raw_company)},
                        {"company_name": str(raw_company)},
                    ]
                })
                if ins_doc and ins_doc.get("company_name"):
                    company_name = ins_doc.get("company_name")
                else:
                    company_name = str(raw_company)
            except Exception:
                company_name = str(raw_company)

    patient_info = {
        "uhid":                 patient_doc.get("uhid"),
        "patient_name":         f"{patient_doc.get('firstName', '')} {patient_doc.get('lastName', '')}".strip(),
        "age":                  patient_doc.get("age"),
        "gender":               patient_doc.get("gender"),
        "mobile":               patient_doc.get("mobilePhone"),
        "ip_number":            admission_doc.get("ipNumber"),
        "ipNumber":             admission_doc.get("ipNumber"),
        "admission_date":       adm_str,
        "discharge_date":       disch_str,
        "patient_type":         cust_type,
        "customer_type":        cust_type,
        "insurance_company":    company_name if is_insurance else "",
        "company":              company_name if is_insurance else "",
        "company_code":         raw_company if is_insurance else "",
        "room_no":              current_room,
        "bed_no":               current_bed,
        "room_category":        current_room_cat,
        "total_days":           total_days,
        "advance_amount":       total_advance,
        "has_pending_advance":  len(pending_advance_bills) > 0 or pending_advance_amount > 0,
        "pending_advance_amount": round(pending_advance_amount, 2),
        "pending_advance_bills": pending_advance_bills,
        "doctor":               doc_name or patient_doc.get("doctorName") or doc_id,
        "doctor_id":            doc_id,
        "department":           dept_name,
        "address":              full_address,
        "guardian":             f"{guardian_type_val} {guardian_val}".strip() if guardian_val and not str(guardian_val).startswith(("W/o", "S/o", "D/o", "C/o")) else guardian_val,
        "guardian_type":        guardian_type_val,
        "guardian_name":        guardian_val,
        "spouse_name":          patient_doc.get("spouse_name") or "",
        "father_name":          patient_doc.get("father_name") or "",
        "ward_status":          ward_status,
        "sent_for_billing_at":  (lambda dt: dt.strftime("%d/%m/%Y %I:%M %p") if dt else "")(_extract_sent_for_billing_dt(admission_doc)),
        "is_ready_for_billing": ward_status == "Sent for billing",
        "is_insurance":         is_insurance,
    }

    # Resolve Claim No (referral_number) and ID Card No (card_no) only if insurance patient
    if is_insurance:
        ins_info = _resolve_insurance_member_details(
            uhid=patient_doc.get("uhid") or uhid,
            patient_name=f"{patient_doc.get('firstName', '')} {patient_doc.get('lastName', '')}".strip()
        )
        patient_info["claim_number"]    = ins_info.get("claim_number") or ""
        patient_info["id_card_number"]  = ins_info.get("id_card_number") or ""
        patient_info["card_no"]         = ins_info.get("card_no") or ""
        patient_info["referral_number"] = ins_info.get("referral_number") or ""
        patient_info["member_number"]   = ins_info.get("member_number") or ""
    else:
        patient_info["claim_number"]    = ""
        patient_info["id_card_number"]  = ""
        patient_info["card_no"]         = ""
        patient_info["referral_number"] = ""
        patient_info["member_number"]   = ""

    effective_ip   = str((admission_doc.get("ipNumber") if admission_doc else "") or ip_number or "").strip()
    effective_uhid = str((patient_doc.get("uhid") if patient_doc else "") or uhid or "").strip()

    if for_print:
        # Fast path for print preview / modal: only fetch pharmacy medicines!
        # Skip heavy calculation of room kit charges, lab NABH scan, all investigation bills,
        # laundry, surgery schedules, implant stock lookups, cathlab intents, opd bills.
        total_pharm_amt = 0.0
        pharmacy_medicines = []
        pharm_ip_filter = []
        if effective_ip:
            clean_ip = str(effective_ip).strip()
            ip_variants = [clean_ip]
            if "/" in clean_ip:
                ip_variants.append(clean_ip.replace("/", ""))
            else:
                m_ip = re.match(r"^([A-Za-z]+\d{2})(\d+)$", clean_ip)
                if m_ip:
                    ip_variants.append(f"{m_ip.group(1)}/{m_ip.group(2)}")
            for v in ip_variants:
                pharm_ip_filter.extend([
                    {"inpatient_number": v},
                    {"ipNumber": v},
                    {"ip_number": v},
                    {"ip_no": v},
                    {"inpatient_number": {"$regex": f"^{re.escape(v)}$", "$options": "i"}},
                    {"ipNumber": {"$regex": f"^{re.escape(v)}$", "$options": "i"}},
                    {"ip_number": {"$regex": f"^{re.escape(v)}$", "$options": "i"}},
                    {"ip_no": {"$regex": f"^{re.escape(v)}$", "$options": "i"}},
                ])
        elif effective_uhid:
            clean_uhid = str(effective_uhid).strip()
            pharm_ip_filter.append({"uhid": clean_uhid})

        if pharm_ip_filter:
            pharm_q = {
                "$and": [
                    {"$or": pharm_ip_filter},
                    {"is_deleted": {"$ne": True}},
                    {
                        "$or": [
                            {"billing_status": {"$in": ["Billed", "billed", "Completed", "completed"]}},
                            {"billing_status": {"$regex": "^(billed|completed)$", "$options": "i"}},
                        ]
                    },
                    {
                        "$or": [
                            {"payment_mode": {"$in": ["Credit", "credit"]}},
                            {"payment_mode": {"$regex": "^credit$", "$options": "i"}},
                        ]
                    }
                ]
            }
            try:
                pharm_docs = list(db["hospital_pharmacybilling"].find(pharm_q, {
                    "netAmount": 1, "net_amount": 1, "totalAmount": 1, "total_amount": 1,
                    "medicine_particulars": 1, "pending_returns": 1, "bill_no": 1, "Bill_id": 1, "dispatch_history": 1
                }))
                pharmacy_medicines, total_pharm_amt = _build_pharmacy_medicines(pharm_docs, db)
            except Exception as e:
                print(f"Error fetching pharmacy medicines for print: {e}")

        patient_info["medicines_amount"] = total_pharm_amt
        patient_info["pharmacy_medicines"] = pharmacy_medicines

        return Response({
            "success": True,
            "data": {
                "patient": patient_info,
                "invest_items": [],
                "pharmacy_medicines": pharmacy_medicines,
                "lab_investigations": [],
            }
        })

    invest_items = []

    try:
        # ── 0. Room Charges (Services & Room Kits) ───────────────────────────
        try:
            raw_movements = []
            now_dt = _datetime.now(_IST_TZ)
            adm_start_dt = _to_ist_dt(adm_dt) or now_dt

            for r in room_details:
                if isinstance(r, dict):
                    r_no = str(r.get("roomNo") or r.get("roomNumber") or r.get("room_number") or "").strip()
                    b_no = str(r.get("bedNo") or r.get("bedNumber") or r.get("bed_number") or "").strip()
                    s_dt = _to_ist_dt(r.get("startDateTime")) or adm_start_dt
                    e_dt = _to_ist_dt(r.get("endDateTime"))
                    if r_no:
                        raw_movements.append({
                            "room_no": r_no,
                            "bed_no": b_no,
                            "start_dt": s_dt,
                            "end_dt": e_dt,
                        })

            for s in shiftings_details:
                if isinstance(s, dict):
                    r_no = str(s.get("newRoomNo") or "").strip()
                    b_no = str(s.get("newBedNo") or "").strip()
                    s_dt = _to_ist_dt(s.get("shiftingDateTime") or s.get("startDateTime")) or adm_start_dt
                    e_dt = _to_ist_dt(s.get("endDateTime"))
                    if r_no:
                        raw_movements.append({
                            "room_no": r_no,
                            "bed_no": b_no,
                            "start_dt": s_dt,
                            "end_dt": e_dt,
                        })

            raw_movements.sort(key=lambda x: x["start_dt"] or adm_start_dt)

            room_stays = []
            for mov in raw_movements:
                if room_stays and room_stays[-1]["room_no"] == mov["room_no"]:
                    room_stays[-1]["end_dt"] = mov["end_dt"]
                    room_stays[-1]["bed_no"] = mov["bed_no"]
                else:
                    room_stays.append(dict(mov))

            accumulated_days = 0

            if not room_stays and current_room:
                room_stays.append({
                    "room_no": current_room,
                    "bed_no": current_bed,
                    "start_dt": adm_start_dt,
                    "end_dt": now_dt,
                })

            # Batch pre-fetch all room documents with normalized fallback!
            room_numbers_set = list({s["room_no"] for s in room_stays if s.get("room_no")})
            all_active_rooms = list(db["hospital_room"].find({"is_active": True}))
            room_doc_map = {}
            room_doc_clean_map = {}
            room_doc_digit_map = {}
            for rd in all_active_rooms:
                rn_str = str(rd.get("room_number") or "").strip()
                if not rn_str:
                    continue
                room_doc_map[rn_str] = rd
                ck = re.sub(r'[\s\-_]+', '', rn_str).upper()
                room_doc_clean_map[ck] = rd
                ps = re.sub(r'^(TS|SR|RM|ROOM|BED|W|WD|SUT|MICU|SICU|NICU|3S|QS|KS|PS)[\s\-_]*', '', rn_str, flags=re.IGNORECASE).strip()
                if ps:
                    room_doc_clean_map[re.sub(r'[\s\-_]+', '', ps).upper()] = rd
                m_d = re.search(r'(\d{2,4})', ck)
                d_str = m_d.group(1) if m_d else re.sub(r'\D+', '', ck)
                if d_str and d_str not in room_doc_digit_map:
                    room_doc_digit_map[d_str] = rd

            disch_fallback_dt = _to_ist_dt(admission_doc.get("dischargeDateTime")) or _extract_sent_for_billing_dt(admission_doc) or now_dt
            grouped_room_services = {}

            for idx, stay in enumerate(room_stays):
                r_no = stay["room_no"]
                s_dt = stay["start_dt"] or adm_start_dt
                if idx == 0 and adm_start_dt and (not s_dt or s_dt.date() > adm_start_dt.date()):
                    s_dt = adm_start_dt
                e_dt = stay["end_dt"] or disch_fallback_dt
                is_last_stay = (idx == len(room_stays) - 1)

                days_diff = max(0, (e_dt.date() - s_dt.date()).days)
                if is_last_stay:
                    stay_days = max(1, days_diff + 1)
                else:
                    stay_days = days_diff

                accumulated_days += stay_days

                if stay_days <= 0:
                    continue

                r_clean = re.sub(r'[\s\-_]+', '', str(r_no or '')).upper()
                m_rd = re.search(r'(\d{2,4})', r_clean)
                r_digit = m_rd.group(1) if m_rd else re.sub(r'\D+', '', r_clean)
                room_doc = room_doc_map.get(str(r_no).strip()) or room_doc_clean_map.get(r_clean) or (room_doc_digit_map.get(r_digit) if r_digit else None)

                if room_doc:
                    room_cat = room_doc.get("room_category", "")
                    if room_cat:
                        patient_info["room_category"] = room_cat

                    # A. Room Services (accumulated across stays and displayed as single combined amount per service)
                    services = room_doc.get("services", [])
                    if isinstance(services, str):
                        try:
                            services = _json.loads(services)
                        except Exception:
                            services = []

                    for srv in (services if isinstance(services, list) else []):
                        if isinstance(srv, dict):
                            srv_desc = str(srv.get("description") or srv.get("service_name") or "Room Rent").strip()
                            srv_rate = _to_float(srv.get("amount") or srv.get("price") or 0)
                            srv_amt  = round(srv_rate * stay_days, 2)
                            srv_key  = re.sub(r'\s+', ' ', srv_desc.upper()).strip()
                            if srv_key not in grouped_room_services:
                                grouped_room_services[srv_key] = {
                                    "itemName": srv_desc,
                                    "stays": [],
                                    "total_amt": 0.0,
                                    "total_days": 0,
                                    "first_rate": srv_rate,
                                    "bill_object_id": str(room_doc.get("_id", "")),
                                }
                            grp = grouped_room_services[srv_key]
                            grp["stays"].append((r_no, stay_days, srv_rate, srv_amt))
                            grp["total_amt"] = round(grp["total_amt"] + srv_amt, 2)
                            grp["total_days"] += stay_days

                    # B. Room Kits
                    kits = room_doc.get("room_kits", [])
                    if isinstance(kits, str):
                        try:
                            kits = _json.loads(kits)
                        except Exception:
                            kits = []

                    for kit in (kits if isinstance(kits, list) else []):
                        if isinstance(kit, dict):
                            kit_name = str(kit.get("kit_item") or kit.get("name") or "Room Kit").strip()
                            kit_rate = _to_float(kit.get("amount") or kit.get("price") or 0)
                            invest_items.append({
                                "invest_bill_no": f"KIT-{r_no}",
                                "bill_object_id": str(room_doc.get("_id", "")),
                                "itemName":       kit_name,
                                "price":          kit_rate,
                                "rate":           str(kit_rate),
                                "quantity":       1,
                                "discount":       0,
                                "amount":         kit_rate,
                                "billTypeNo":     "DIS01",
                                "bill_type":      2,
                                "test_id":        None,
                                "doctor":         "",
                                "payment_status": "Pending",
                                "package_name":   "",
                                "source":         "hospital_room_kits",
                            })

            if accumulated_days > 0:
                patient_info["total_days"] = accumulated_days

            for grp in grouped_room_services.values():
                stays_list = grp["stays"]
                tot_amt = grp["total_amt"]
                if len(stays_list) == 1:
                    r_label, s_days, s_rate, _ = stays_list[0]
                    inv_no = f"ROOM-{r_label}"
                    qty_out = s_days
                    rate_out = s_rate
                    desc_out = str(r_label)
                else:
                    inv_no = "ROOM-" + "+".join(s[0] for s in stays_list)
                    qty_out = 1
                    rate_out = tot_amt
                    desc_out = " + ".join(str(s[0]) for s in stays_list)
                invest_items.append({
                    "invest_bill_no":   inv_no,
                    "bill_object_id":   grp["bill_object_id"],
                    "itemName":         grp["itemName"],
                    "price":            rate_out,
                    "rate":             str(rate_out),
                    "quantity":         qty_out,
                    "discount":         0,
                    "amount":           tot_amt,
                    "billTypeNo":       "DIS01",
                    "bill_type":        2,
                    "test_id":          None,
                    "doctor":           "",
                    "payment_status":   "Pending",
                    "package_name":     "",
                    "item_description": desc_out,
                    "source":           "hospital_room_services",
                })

        except Exception as e:
            import traceback
            print(f"Error fetching room charges: {e}")
            traceback.print_exc()

        def get_query(ip_fields, extra_filters=None):
            conditions = []
            if effective_ip:
                for f in ip_fields:
                    conditions.append({f: effective_ip})
            elif effective_uhid:
                conditions.append({"uhid": effective_uhid})
            
            if not conditions:
                return None

            match_clause = {"$or": conditions} if len(conditions) > 1 else conditions[0]
            if extra_filters:
                return {"$and": [match_clause, extra_filters]}
            return match_clause

        # ── 1. hospital_investbilling ─────────────────────────────────────────
        # Strictly only active bills (is_active: True), paymentMethod: "Credit", paymentStatus: "Pending", with IP number
        # If is_active is false, don't get that data
        # For customer type INSURANCE alone: match nabh_code in insurance packages collections
        # (and hospital_lab_nabh_rate for lab alone) and display that name.
        # If not insurance: do NOT replace with insurance package names.
        inv_q = None
        if effective_ip:
            inv_q = {
                "$and": [
                    {"$or": [
                        {"ipNumber": effective_ip},
                        {"inpatient_number": effective_ip},
                        {"ip_number": effective_ip}
                    ]},
                    {"is_active": {"$in": [True, "true", "True"]}},
                    {"paymentMethod": {"$regex": "^credit$", "$options": "i"}},
                    {"paymentStatus": {"$regex": "^pending$", "$options": "i"}}
                ]
            }

        lab_investigations = []
        total_lab_amt = 0.0
        if inv_q:
            bills = list(db["hospital_investbilling"].find(inv_q))

            lab_test_ids = set()
            lab_codes = set()
            pkg_codes = set()

            parsed_bills = []
            for bill in bills:
                raw_items = bill.get("item", [])
                if isinstance(raw_items, str):
                    try:
                        raw_items = _json.loads(raw_items)
                    except Exception:
                        raw_items = []
                if not isinstance(raw_items, list):
                    raw_items = []

                b_btn = str(bill.get("billTypeNo", "") or "").strip().upper()
                b_bt = str(bill.get("bill_type", "")).strip()
                b_wtype = str(bill.get("ward_request_type", "") or "").strip().upper()

                parsed_items = []
                for it in raw_items:
                    it_btn = str(it.get("billTypeNo", "") or b_btn or "").strip().upper()
                    nc = str(it.get("nabh_code") or it.get("nabhCode") or bill.get("nabh_code") or bill.get("nabhCode") or "").strip()
                    tid = it.get("test_id") or it.get("item_id")

                    is_lab = (
                        it_btn.startswith("LAB") or
                        b_btn.startswith("LAB") or
                        b_bt in ("6", "16", "33", "61") or
                        b_wtype == "LAB" or
                        nc.upper().startswith("LB")
                    )
                    if is_insurance:
                        if is_lab:
                            if tid is not None and str(tid).strip():
                                t_str = str(tid).strip()
                                lab_test_ids.add(t_str)
                                if t_str.isdigit():
                                    lab_test_ids.add(int(t_str))
                            if nc:
                                lab_codes.add(nc.upper())
                        else:
                            if nc:
                                pkg_codes.add(nc.upper())

                    parsed_items.append((it, it_btn, nc, tid, is_lab))
                parsed_bills.append((bill, parsed_items))

            # 1. Fetch matching records from hospital_lab_nabh_rate (for lab alone)
            lab_map_tid = {}
            lab_map_code = {}
            lab_map_name = {}
            if is_insurance:
                try:
                    for doc in db["hospital_lab_nabh_rate"].find():
                        tid = doc.get("test_id")
                        if isinstance(tid, list):
                            for t in tid:
                                if t is not None and str(t).strip():
                                    lab_map_tid[str(t).strip()] = doc
                        elif tid is not None and str(tid).strip():
                            lab_map_tid[str(tid).strip()] = doc

                        c = str(doc.get("nabh_code") or "").strip().upper()
                        if c and c not in lab_map_code:
                            lab_map_code[c] = doc

                        tname = str(doc.get("test_name") or doc.get("name") or "").strip()
                        if tname:
                            norm_t = re.sub(r"[^a-zA-Z0-9]", "", tname.lower())
                            if norm_t not in lab_map_name:
                                lab_map_name[norm_t] = doc
                except Exception as e:
                    print(f"Error querying hospital_lab_nabh_rate: {e}")

            # 2. Fetch matching records from insurance packages collections (for non-lab / other investigations)
            pkg_map_code = {}
            pkg_map_name = {}
            if is_insurance:
                raw_ins_comp = str(
                    patient_info.get("insurance_company") or
                    patient_info.get("company") or
                    patient_info.get("company_code") or
                    admission_doc.get("insurance_company") or
                    admission_doc.get("company_code") or ""
                ).lower()

                preferred_pkg_colls = []
                if "railway" in raw_ins_comp or "esi" in raw_ins_comp:
                    preferred_pkg_colls.append("hospital_insurance_packages_railway_cghs_esi_esic")
                elif "echs" in raw_ins_comp:
                    preferred_pkg_colls.append("hospital_insurance_packages_echs")
                elif "cghs" in raw_ins_comp:
                    preferred_pkg_colls.append("hospital_insurance_packages_cghs")
                    preferred_pkg_colls.append("hospital_insurance_packages_railway_cghs_esi_esic")
                elif "cm" in raw_ins_comp or "chief minister" in raw_ins_comp or "tnhsp" in raw_ins_comp:
                    preferred_pkg_colls.append("hospital_insurance_packages_cm_scheme")
                elif "nhis" in raw_ins_comp:
                    preferred_pkg_colls.append("hospital_insurance_packages_nhis")
                elif "gipsa" in raw_ins_comp:
                    preferred_pkg_colls.append("hospital_insurance_packages_general_gipsa")

                all_pkg_colls = [
                    "hospital_insurance_packages_railway_cghs_esi_esic",
                    "hospital_insurance_packages_cghs",
                    "hospital_insurance_packages_echs",
                    "hospital_insurance_packages_cm_scheme",
                    "hospital_insurance_packages_nhis",
                    "hospital_insurance_packages_general_gipsa",
                    "hospital_insurance_packages_implants_and_specified",
                ]
                for c in all_pkg_colls:
                    if c not in preferred_pkg_colls:
                        preferred_pkg_colls.append(c)

                try:
                    for coll_name in preferred_pkg_colls:
                        for doc in db[coll_name].find():
                            c_code = str(doc.get("nabh_code") or "").strip().upper()
                            if c_code and c_code not in pkg_map_code:
                                pkg_map_code[c_code] = doc
                            pname = str(doc.get("name") or doc.get("itemName") or "").strip()
                            if pname:
                                norm_p = re.sub(r"[^a-zA-Z0-9]", "", pname.lower())
                                if norm_p not in pkg_map_name:
                                    pkg_map_name[norm_p] = doc
                except Exception as e:
                    print(f"Error querying insurance package collections: {e}")

            grouped_invest_map = {}
            grouped_lab_map = {}

            for bill, parsed_items in parsed_bills:
                bill_no = bill.get("investBillNo", "")
                doc_raw = str(bill.get("doctor") or "").strip()
                doctor  = _resolve_employee_name(doc_raw) if doc_raw else ""

                for it, item_btn, nabh_code, test_id, is_lab in parsed_items:
                    orig_name = str(it.get("itemName", "")).strip()
                    item_name = orig_name
                    price     = _to_float(it.get("price", 0) or it.get("rate", 0))
                    matched_rec = None
                    norm_orig = re.sub(r"[^a-zA-Z0-9]", "", orig_name.lower())

                    if is_insurance and nabh_code:
                        if is_lab:
                            if nabh_code.upper() in lab_map_code:
                                matched_rec = lab_map_code[nabh_code.upper()]

                            if matched_rec:
                                lab_name = matched_rec.get("test_name") or matched_rec.get("name")
                                if lab_name:
                                    item_name = str(lab_name).strip()
                                if matched_rec.get("nabh_code"):
                                    nabh_code = str(matched_rec.get("nabh_code")).strip()
                                if matched_rec.get("nabh_rate") is not None:
                                    price = _to_float(matched_rec.get("nabh_rate"))
                        else:
                            if nabh_code.upper() in pkg_map_code:
                                matched_rec = pkg_map_code[nabh_code.upper()]

                            if matched_rec:
                                pkg_item_name = matched_rec.get("name") or matched_rec.get("itemName") or matched_rec.get("package_name")
                                if pkg_item_name:
                                    item_name = str(pkg_item_name).strip()
                                if matched_rec.get("nabh_code"):
                                    nabh_code = str(matched_rec.get("nabh_code")).strip()
                                if matched_rec.get("nabh_rate") is not None:
                                    price = _to_float(matched_rec.get("nabh_rate"))

                    qty   = int(it.get("quantity", 1) or 1)
                    disc  = _to_float(it.get("discount", 0))

                    resolved_pkg_name = ""
                    if is_insurance:
                        if matched_rec and not is_lab:
                            resolved_pkg_name = str(matched_rec.get("name") or matched_rec.get("itemName") or item_name).strip()
                        elif matched_rec and is_lab:
                            resolved_pkg_name = str(matched_rec.get("test_name") or item_name).strip()
                        else:
                            resolved_pkg_name = str(it.get("packageName", "") or bill.get("packageName", "")).strip()
                    else:
                        resolved_pkg_name = str(it.get("packageName", "") or bill.get("packageName", "")).strip()

                    # Group duplicate investigation items by itemName and price
                    # Consolidate lab items into LAB CHARGES only for non-insurance patients;
                    # for INSURANCE patients, keep each lab investigation line item separate.
                    target_map = grouped_lab_map if (is_lab and not is_insurance) else grouped_invest_map
                    g_key = (item_name.upper(), round(price, 2))
                    if item_name and g_key in target_map:
                        existing = target_map[g_key]
                        existing["quantity"] += qty
                        existing["discount"] += disc
                        existing["amount"] = max(0.0, round(existing["price"] * existing["quantity"] - existing["discount"], 2))
                        if bill_no and bill_no not in str(existing.get("invest_bill_no", "")):
                            existing["invest_bill_no"] = f"{existing['invest_bill_no']}, {bill_no}".strip(", ")
                        if not existing.get("doctor") and doctor:
                            existing["doctor"] = doctor
                    else:
                        amt = max(0.0, round(price * qty - disc, 2))
                        new_inv = {
                            "invest_bill_no": bill_no,
                            "bill_object_id": str(bill.get("_id")),
                            "itemName":       item_name,
                            "name":           item_name,
                            "price":          price,
                            "rate":           str(price),
                            "quantity":       qty,
                            "discount":       disc,
                            "amount":         amt,
                            "billTypeNo":     item_btn,
                            "bill_type":      bill.get("bill_type", 16),
                            "test_id":        test_id,
                            "code":           nabh_code or (str(test_id) if test_id else ""),
                            "nabh_code":      nabh_code,
                            "nabh_rate":      _to_float(matched_rec.get("nabh_rate")) if matched_rec and matched_rec.get("nabh_rate") is not None else None,
                            "non_nabh_rate":  _to_float(matched_rec.get("non_nabh_rate")) if matched_rec and matched_rec.get("non_nabh_rate") is not None else None,
                            "doctor":         doctor,
                            "payment_status": bill.get("paymentStatus", ""),
                            "package_name":   resolved_pkg_name,
                            "source":         "hospital_investbilling",
                            "is_lab":         is_lab,
                        }
                        if item_name:
                            target_map[g_key] = new_inv

            invest_items.extend(list(grouped_invest_map.values()))
            lab_investigations = list(grouped_lab_map.values())
            total_lab_amt = round(sum(_to_float(x.get("amount", 0)) for x in lab_investigations), 2)
            if total_lab_amt > 0:
                lab_bill_nos = []
                for li in lab_investigations:
                    for bn in str(li.get("invest_bill_no") or "").split(","):
                        bn_s = bn.strip()
                        if bn_s and bn_s not in lab_bill_nos:
                            lab_bill_nos.append(bn_s)
                invest_items.append({
                    "invest_bill_no": ", ".join(lab_bill_nos) or "LAB01",
                    "bill_object_id": "",
                    "itemName":       "LAB CHARGES",
                    "name":           "LAB CHARGES",
                    "code":           "LAB01",
                    "price":          total_lab_amt,
                    "rate":           str(total_lab_amt),
                    "quantity":       1,
                    "discount":       0,
                    "amount":         total_lab_amt,
                    "billTypeNo":     "LAB01",
                    "bill_type":      16,
                    "test_id":        None,
                    "doctor":         "",
                    "payment_status": "Pending",
                    "package_name":   "",
                    "source":         "hospital_investbilling",
                    "category":       "INVESTIGATIONS / LABORATORY CHARGES",
                })

        patient_info["lab_amount"] = total_lab_amt
        patient_info["lab_investigations"] = lab_investigations

        # ── 2. hospital_patientdietorder (EXCLUDED) ───────────────────────────
        # Note: Diet food collection is excluded from discharge billing because
        # diet charges are already included in room charges.

        # ── 3. hospital_laundrywardrequest ────────────────────────────────────
        laundry_q = get_query(
            ["ipNumber", "inpatient_number", "ip_number"],
            {"status": "Completed"}
        )
        if laundry_q:
            for doc in db["hospital_laundrywardrequest"].find(laundry_q):
                tot_amt = _to_float(doc.get("total_amount"))
                invest_items.append({
                    "invest_bill_no": str(doc.get("id") or doc.get("_id")),
                    "bill_object_id": str(doc.get("_id")),
                    "itemName":       "Laundary",
                    "price":          tot_amt,
                    "rate":           str(tot_amt),
                    "quantity":       1,
                    "discount":       0,
                    "amount":         tot_amt,
                    "billTypeNo":     "DIS01",
                    "bill_type":      2,
                    "test_id":        None,
                    "doctor":         _resolve_employee_name(str(doc.get("requested_by") or "").strip()) if doc.get("requested_by") else "",
                    "payment_status": doc.get("status", ""),
                    "package_name":   "",
                    "source":         "hospital_laundrywardrequest",
                })

        # ── 4. hospital_pharmacybilling ────────────────────────────────────────
        # For discharge billing, medicines are taken strictly based on IP number.
        # Include all credit/ward/IP pharmacy bills for this IP admission episode.
        pharm_q = None
        if effective_ip:
            clean_ip = str(effective_ip).strip()
            ip_variants = [clean_ip]
            if "/" in clean_ip:
                ip_variants.append(clean_ip.replace("/", ""))
            else:
                m_ip = re.match(r"^([A-Za-z]+\d{2})(\d+)$", clean_ip)
                if m_ip:
                    ip_variants.append(f"{m_ip.group(1)}/{m_ip.group(2)}")

            pharm_or_ip = []
            for v in ip_variants:
                pharm_or_ip.extend([
                    {"inpatient_number": v},
                    {"ipNumber": v},
                    {"ip_number": v},
                    {"ip_no": v},
                    {"inpatient_number": {"$regex": f"^{re.escape(v)}$", "$options": "i"}},
                    {"ipNumber": {"$regex": f"^{re.escape(v)}$", "$options": "i"}},
                    {"ip_number": {"$regex": f"^{re.escape(v)}$", "$options": "i"}},
                    {"ip_no": {"$regex": f"^{re.escape(v)}$", "$options": "i"}},
                ])

            pharm_q = {
                "$and": [
                    {"$or": pharm_or_ip},
                    {"is_deleted": {"$ne": True}},
                    {
                        "$or": [
                            {"billing_status": {"$in": ["Billed", "billed", "Completed", "completed"]}},
                            {"billing_status": {"$regex": "^(billed|completed)$", "$options": "i"}},
                        ]
                    },
                    {
                        "$or": [
                            {"payment_mode": {"$in": ["Credit", "credit"]}},
                            {"payment_mode": {"$regex": "^credit$", "$options": "i"}},
                        ]
                    }
                ]
            }
        total_pharm_amt = 0.0
        pharm_docs = []
        pharmacy_medicines = []
        if pharm_q:
            pharm_docs = list(db["hospital_pharmacybilling"].find(pharm_q, {
                "netAmount": 1, "net_amount": 1, "totalAmount": 1, "total_amount": 1,
                "medicine_particulars": 1, "pending_returns": 1, "bill_no": 1, "Bill_id": 1, "dispatch_history": 1
            }))
            pharmacy_medicines, total_pharm_amt = _build_pharmacy_medicines(pharm_docs, db)

        patient_info["medicines_amount"] = total_pharm_amt
        patient_info["pharmacy_medicines"] = pharmacy_medicines

        # Add single summary MEDICINE CHARGES item to table list if pharmacy charges exist
        if total_pharm_amt > 0:
            invest_items.append({
                "invest_bill_no": "PHARM01",
                "bill_object_id": "",
                "itemName":       "MEDICINE CHARGES",
                "code":           "04009",
                "price":          total_pharm_amt,
                "rate":           str(total_pharm_amt),
                "quantity":       1,
                "discount":       0,
                "amount":         total_pharm_amt,
                "billTypeNo":     "PHARM01",
                "bill_type":      13,
                "test_id":        None,
                "doctor":         patient_info.get("doctor") or "",
                "payment_status": "Billed",
                "package_name":   "",
                "source":         "hospital_pharmacybilling",
                "category":       "MEDICINE / PHARMACY CHARGES",
            })

        # ── 5. Sales Returns & Ward Returns ──────────────────────────────────
        total_sales_return = 0.0
        seen_return_bills = set()

        # 5a. hospital_wardreturndetails (Approved ward returns)
        wr_q = get_query(
            ["inpatient_number", "ipNumber", "ip_number"],
            {"status": {"$ne": "Rejected"}}
        )
        if wr_q:
            for wr_doc in db["hospital_wardreturndetails"].find(wr_q):
                w_no = str(wr_doc.get("ward_return_bill_no") or "").strip()
                if w_no:
                    seen_return_bills.add(w_no)
                r_amt = _to_float(wr_doc.get("return_amount") or 0)
                if r_amt == 0:
                    for it in wr_doc.get("medicine_particulars") or []:
                        if isinstance(it, dict):
                            r_amt += _to_float(
                                it.get("return_amount") or it.get("amount") or
                                (_to_float(it.get("return_qty") or 0) * _to_float(it.get("price") or it.get("mrp") or 0))
                            )
                total_sales_return += r_amt

        # 5b. hospital_pharmacybilling pending_returns
        if pharm_docs:
            for doc in pharm_docs:
                meds = doc.get("medicine_particulars") or []
                price_map = {}
                for m in meds:
                    if isinstance(m, dict):
                        iid = str(m.get("item_id"))
                        p = _to_float(m.get("price") or m.get("rate") or m.get("mrp") or 0)
                        price_map[iid] = p
                        batch = str(m.get("batch_number") or "").strip()
                        if batch:
                            price_map[f"{iid}_{batch}"] = p

                pending_returns = doc.get("pending_returns") or []
                for pr in pending_returns:
                    if not isinstance(pr, dict):
                        continue
                    if str(pr.get("status") or "").strip().lower() == "rejected":
                        continue
                    ret_bill_no = str(pr.get("return_bill_no") or "").strip()
                    if ret_bill_no and ret_bill_no in seen_return_bills:
                        continue
                    
                    pr_amt = 0.0
                    for it in pr.get("items") or []:
                        if isinstance(it, dict):
                            qty = _to_float(it.get("return_qty") or it.get("quantity") or 0)
                            iid = str(it.get("item_id"))
                            batch = str(it.get("batch_number") or "").strip()
                            unit_p = _to_float(it.get("price") or it.get("rate") or it.get("mrp") or 0)
                            if unit_p == 0:
                                unit_p = price_map.get(f"{iid}_{batch}", price_map.get(iid, 0.0))
                            item_amt = _to_float(it.get("return_amount") or it.get("amount") or (qty * unit_p))
                            pr_amt += item_amt
                    
                    total_sales_return += pr_amt
                    if ret_bill_no:
                        seen_return_bills.add(ret_bill_no)

        # 5c. hospital_salesreturn (Direct sales returns)
        sr_q = get_query(
            ["inpatient_number", "ipNumber", "ip_number"],
            {"is_deleted": {"$ne": True}}
        )
        if sr_q:
            for doc in db["hospital_salesreturn"].find(sr_q, {
                "return_amount": 1, "refund_amount": 1, "net_amount": 1, "total_amount": 1
            }):
                sr_amt = _to_float(
                    doc.get("return_amount") or doc.get("refund_amount") or doc.get("net_amount") or doc.get("total_amount") or 0
                )
                total_sales_return += sr_amt

        patient_info["sales_return"] = round(total_sales_return, 2)

        # ── 6. hospital_surgeryschedule ────────────────────────────────────────
        def _parse_extra_doc_ids(raw_val):
            parsed = raw_val
            if isinstance(parsed, str) and parsed.strip():
                try:
                    parsed = _json.loads(parsed)
                except Exception:
                    parsed = None
            out = []
            if isinstance(parsed, dict):
                for v in parsed.values():
                    v_str = str(v or "").strip()
                    if v_str:
                        out.append(v_str)
            elif isinstance(parsed, list):
                for v in parsed:
                    v_str = str(v or "").strip()
                    if v_str:
                        out.append(v_str)
            return out

        surgery_q = get_query(
            ["ip_number", "ipNumber", "inpatient_number"],
            {"status": {"$in": ["Confirmed", "Scheduled"]}, "is_active": {"$ne": False}}
        )
        if surgery_q:
            # Build lookup map of surgery prices from hospital_investigationprice (bill_type "2")
            surg_price_map = {}
            try:
                for inv_doc in db["hospital_investigationprice"].find(
                    {"billTypeNo": {"$regex": "^SUR", "$options": "i"}},
                    {"billTypeNo": 1, "BillType": 1, "Items": 1, "_id": 0}
                ):
                    b_no = str(inv_doc.get("billTypeNo") or "").strip().upper()
                    for it in (inv_doc.get("Items") or []):
                        it_n = str(it.get("itemName") or "").strip().upper()
                        if not it_n:
                            continue
                        p_val = 0.0
                        # Check "2" first (Discharge Bill Type), then any numeric bill-type key (e.g. "57" for SUR01)
                        candidate_keys = ["2"] + [str(k) for k in it.keys() if str(k).isdigit() and str(k) != "2"]
                        for ck in candidate_keys:
                            if ck not in it:
                                continue
                            raw_v = it.get(ck)
                            cand_p = _to_float(raw_v.get("price")) if isinstance(raw_v, dict) else _to_float(raw_v)
                            if cand_p > 0:
                                p_val = cand_p
                                break
                        if b_no:
                            surg_price_map[(b_no, it_n)] = p_val
                        if it_n not in surg_price_map:
                            surg_price_map[("", it_n)] = p_val
            except Exception as _sp_err:
                logger.warning("Failed loading surgery prices from hospital_investigationprice: %s", _sp_err)

            for doc in db["hospital_surgeryschedule"].find(surgery_q):
                surg_name = doc.get("surgery_name") or "Surgery"
                surg_btn = str(doc.get("billTypeNo") or "SUR01").strip().upper()
                surg_key_name = str(surg_name).strip().upper()
                explicit_price = _to_float(doc.get("rate") or doc.get("amount") or doc.get("total_amount") or doc.get("price") or 0)
                if explicit_price > 0:
                    price = explicit_price
                else:
                    price = surg_price_map.get((surg_btn, surg_key_name))
                    if price is None:
                        price = surg_price_map.get(("", surg_key_name), 0.0)
                qty       = int(doc.get("quantity", 1) or 1)
                disc      = _to_float(doc.get("discount", 0))
                amt       = _to_float(doc.get("amount")) or max(0.0, price * qty - disc)
                ref_no    = doc.get("reference_no", "")
                obj_id_s  = str(doc.get("_id"))

                doctors_list = []
                seen_ids = set()
                surgery_doc_rows = []
                seen_doc_roles = set()

                def _add_surg_doc(role_item_name, role_desc, emp_id_raw, list_key, emit_row=True):
                    eid = str(emp_id_raw or "").strip()
                    if not eid:
                        return
                    if eid not in seen_ids:
                        doctors_list.append({list_key: eid, "doctor_fee": ""})
                        seen_ids.add(eid)
                    if not emit_row:
                        return
                    rk = (role_item_name, eid)
                    if rk not in seen_doc_roles:
                        seen_doc_roles.add(rk)
                        d_name = _resolve_employee_name(eid) or eid
                        surgery_doc_rows.append((role_item_name, role_desc, d_name))

                _add_surg_doc("SURGEON FEES", "Surgeon", doc.get("surgeon_id"), "surgeon_id", emit_row=False)
                _add_surg_doc("ANAESTHETIST FEES", "Anaesthetist", doc.get("anaesthetist_id"), "anaesthetist_id")
                for eid in _parse_extra_doc_ids(doc.get("additional_anaesthetists")):
                    _add_surg_doc("ADDITIONAL ANAESTHETIST FEES", "Additional Anaesthetist", eid, "anaesthetist_id")
                for eid in _parse_extra_doc_ids(doc.get("additional_doctors")):
                    _add_surg_doc("ADDITIONAL DOCTOR FEES", "Additional Doctor", eid, "doctor_id")

                invest_items.append({
                    "invest_bill_no":           ref_no,
                    "bill_object_id":           obj_id_s,
                    "itemName":                 surg_name,
                    "price":                    price,
                    "rate":                     str(price),
                    "quantity":                 qty,
                    "discount":                 disc,
                    "amount":                   amt,
                    "billTypeNo":               "DIS01",
                    "bill_type":                2,
                    "surgeon_id":               doc.get("surgeon_id", ""),
                    "anaesthetist_id":          doc.get("anaesthetist_id", ""),
                    "anesthesia_id":            doc.get("anesthesia_id", ""),
                    "additional_anaesthetists": doc.get("additional_anaesthetists"),
                    "additional_doctors":       doc.get("additional_doctors"),
                    "doctors":                  doctors_list,
                    "test_id":                  None,
                    "doctor":                   _resolve_employee_name(str(doc.get("surgeon_id") or "").strip()) if doc.get("surgeon_id") else "",
                    "payment_status":           doc.get("status", ""),
                    "package_name":             doc.get("surgery_type", ""),
                    "source":                   "hospital_surgeryschedule",
                })

                # Add individual doctor rows one by one so user can type doctor fees
                for role_item_name, role_desc, d_name in surgery_doc_rows:
                    invest_items.append({
                        "invest_bill_no":   ref_no,
                        "bill_object_id":   obj_id_s,
                        "itemName":         role_item_name,
                        "price":            0.0,
                        "rate":             "0",
                        "quantity":         1,
                        "discount":         0.0,
                        "amount":           0.0,
                        "billTypeNo":       "DIS01",
                        "bill_type":        2,
                        "test_id":          None,
                        "doctor":           d_name,
                        "doctor_fee":       "",
                        "item_description": f"{surg_name} ({role_desc})",
                        "payment_status":   doc.get("status", ""),
                        "package_name":     doc.get("surgery_type", ""),
                        "source":           "hospital_surgeryschedule_doctor",
                    })

        # ── 7. hospital_implant_request + hospital_velavansalesbill ──────────
        implant_q = get_query(
            ["inpatient_number", "ipNumber", "ip_number"],
            {"status": "Pending", "is_active": {"$ne": False}}
        )
        velavan_bill_q = get_query(
            ["ip_number", "ipNumber", "inpatient_number"],
            {"is_cancelled": {"$ne": True}, "is_active": {"$ne": False}}
        )
        velavan_mrp_by_item = {}
        if velavan_bill_q:
            for vb_doc in db["hospital_velavansalesbill"].find(velavan_bill_q):
                raw_vb_items = vb_doc.get("items", [])
                if isinstance(raw_vb_items, str):
                    try:
                        raw_vb_items = _json.loads(raw_vb_items)
                    except Exception:
                        raw_vb_items = []
                for vb_item in (raw_vb_items if isinstance(raw_vb_items, list) else []):
                    if not isinstance(vb_item, dict):
                        continue
                    vb_iid = vb_item.get("item_id")
                    if vb_iid is None:
                        continue
                    vb_mrp = _to_float(vb_item.get("mrp") or 0)
                    if vb_mrp > 0:
                        velavan_mrp_by_item[str(vb_iid).strip()] = vb_mrp

        total_implant_amt = 0.0
        if implant_q:
            for imp_doc in db["hospital_implant_request"].find(implant_q):
                raw_imp_items = imp_doc.get("items", [])
                if isinstance(raw_imp_items, str):
                    try:
                        raw_imp_items = _json.loads(raw_imp_items)
                    except Exception:
                        raw_imp_items = []
                for imp_item in (raw_imp_items if isinstance(raw_imp_items, list) else []):
                    if not isinstance(imp_item, dict):
                        continue
                    item_id_val = imp_item.get("item_id")
                    qty = _to_float(imp_item.get("quantity") or imp_item.get("qty") or 1)
                    if qty <= 0:
                        qty = 1

                    rate = 0.0
                    if item_id_val is not None:
                        iid_key = str(item_id_val).strip()
                        if iid_key in velavan_mrp_by_item:
                            rate = velavan_mrp_by_item[iid_key]
                        else:
                            v_stock = None
                            try:
                                v_stock = db["hospital_velavan_stock"].find_one(
                                    {"item_id": int(item_id_val)},
                                    sort=[("created_date", -1)]
                                )
                            except Exception:
                                pass
                            if not v_stock:
                                v_stock = db["hospital_velavan_stock"].find_one({"item_id": iid_key})
                            if v_stock:
                                rate = _to_float(v_stock.get("mrp") or v_stock.get("unitSellingCost") or v_stock.get("sellingCost") or 0)

                    total_implant_amt += (rate * qty)

        patient_info["implant_amount"] = round(total_implant_amt, 2)

        # ── 7b. hospital_cathlabintent (Approved Cathlab Intent Items) ─────────
        # Criteria: matching ONLY ipnumber, is_approved: True, is_active: True, is_billed != True
        cathlab_ip_filter = []
        if effective_ip:
            raw_ip = str(effective_ip).strip()
            clean_ip = raw_ip.replace("/", "")
            cathlab_ip_filter.extend([
                {"ipnumber": raw_ip},
                {"ipnumber": clean_ip},
                {"ipnumber": {"$regex": f"^{re.escape(clean_ip)}$", "$options": "i"}},
                {"ip_number": raw_ip},
                {"ip_number": clean_ip},
                {"ipNumber": raw_ip},
                {"ipNumber": clean_ip},
            ])

        if cathlab_ip_filter:
            cathlab_q = {
                "$and": [
                    {"$or": cathlab_ip_filter},
                    {"is_approved": True},
                    {"is_active": True},
                    {"is_billed": {"$ne": True}},
                ]
            }
            try:
                for cath_doc in db["hospital_cathlabintent"].find(cathlab_q):
                    intent_id = str(cath_doc.get("intent_id") or "CATHLAB")
                    raw_cath_items = cath_doc.get("items", [])
                    if isinstance(raw_cath_items, str):
                        try:
                            raw_cath_items = _json.loads(raw_cath_items)
                        except Exception:
                            raw_cath_items = []

                    for c_item in (raw_cath_items if isinstance(raw_cath_items, list) else []):
                        if not isinstance(c_item, dict):
                            continue
                        c_status = str(c_item.get("status") or "").strip().lower()
                        if c_status and c_status not in ("approved", "completed", "pending"):
                            continue

                        item_name = str(c_item.get("name") or c_item.get("itemName") or "Cathlab Item").strip()
                        qty = _to_float(c_item.get("approved_quantity") or c_item.get("quantity") or 1)
                        if qty <= 0:
                            qty = 1
                        price = _to_float(c_item.get("mrp") or c_item.get("rate") or c_item.get("price") or 0)
                        amt = round(price * qty, 2)

                        invest_items.append({
                            "invest_bill_no": intent_id,
                            "bill_object_id": str(cath_doc.get("_id")),
                            "itemName":       item_name,
                            "price":          price,
                            "rate":           str(price),
                            "quantity":       qty,
                            "discount":       0,
                            "amount":         amt,
                            "billTypeNo":     "DIS01",
                            "bill_type":      2,
                            "test_id":        c_item.get("item_id"),
                            "batch":          c_item.get("batch") or "",
                            "doctor":         "",
                            "payment_status": "Pending",
                            "package_name":   "",
                            "source":         "hospital_cathlabintent",
                        })
            except Exception as e:
                print(f"Error fetching cathlab intent items: {e}")

        # ── 8. hospital_billing (Consultation OPD) ───────────────────────────
        if effective_uhid:
            try:
                c_conditions = [{"uhid": str(effective_uhid)}]
                p_id = patient_doc.get("id") or patient_doc.get("patient_id") if patient_doc else None
                if p_id:
                    try:
                        c_conditions.append({"patient_id": int(p_id)})
                    except Exception:
                        pass
                c_query = {
                    "$or": c_conditions,
                    "payment_status": {"$in": ["Pending", "pending", "PENDING"]},
                }
                for c_doc in db["hospital_billing"].find(c_query):
                    c_amt = _to_float(c_doc.get("total_fees") or c_doc.get("consulting_fee") or 0)
                    doc_id_val = str(c_doc.get("doctor_id") or "").strip()
                    c_doctor_name = ""
                    if doc_id_val and doc_id_val.lower() not in ("none", "null", ""):
                        c_doctor_name, _ = _resolve_doctor_and_department(doc_id_val)
                        if not c_doctor_name:
                            c_doctor_name = _resolve_employee_name(doc_id_val)

                    invest_items.append({
                        "invest_bill_no": str(c_doc.get("bill_number") or c_doc.get("id") or c_doc.get("_id")),
                        "bill_object_id": str(c_doc.get("_id")),
                        "itemName":       "Consultation OPD",
                        "price":          c_amt,
                        "rate":           str(c_amt),
                        "quantity":       1,
                        "discount":       0,
                        "amount":         c_amt,
                        "billTypeNo":     str(c_doc.get("billTypeNo") or "REG01"),
                        "bill_type":      c_doc.get("bill_type", 5) if c_doc.get("bill_type") is not None else 5,
                        "test_id":        None,
                        "doctor":         c_doctor_name or (doc_id_val if doc_id_val and doc_id_val.lower() not in ("none", "null") else ""),
                        "payment_status": c_doc.get("payment_status", "Pending"),
                        "package_name":   "",
                        "source":         "hospital_billing",
                    })
            except Exception as e:
                print(f"Error fetching consultation opd items from hospital_billing: {e}")

    except Exception as e:
        import traceback
        print(f"Error fetching discharge billing items: {e}")
        traceback.print_exc()

    return Response({
        "success": True,
        "data": {
            "patient": patient_info,
            "invest_items": invest_items,
            "pharmacy_medicines": pharmacy_medicines,
            "lab_investigations": lab_investigations,
        }
    })


@api_view(["GET"])
@permission_classes([AllowAny])
def get_discharge_bill_medicines(request):
    """
    Fetch patient medicines bought from pharmacy for Discharge Bill printing.
    Accepts bill_no, bill_number, ipNumber, or uhid.
    """
    client = None
    try:
        client, db = get_hms_db()
        bill_no = (request.GET.get("bill_no") or request.GET.get("bill_number") or "").strip()
        ip_number = (request.GET.get("ipNumber") or request.GET.get("ip_number") or "").strip()
        uhid = (request.GET.get("uhid") or "").strip()

        # 1. If bill_no is given, check if hospital_dischargebilling already has cached pharmacy_medicines
        b_doc = None
        if bill_no:
            b_q = {"$or": [{"bill_no": bill_no}, {"bill_number": bill_no}]}
            if ip_number:
                b_q["ip_number"] = ip_number
            elif uhid:
                b_q["uhid"] = uhid
            b_doc = db["hospital_dischargebilling"].find_one(b_q, sort=[("created_date", -1), ("discharge_id", -1)])
            if not b_doc:
                b_doc = db["hospital_dischargebilling"].find_one(
                    {"$or": [{"bill_no": bill_no}, {"bill_number": bill_no}]},
                    sort=[("created_date", -1), ("discharge_id", -1)]
                )

        if b_doc:
            if not ip_number:
                ip_number = str(b_doc.get("ip_number") or b_doc.get("ipNumber") or "")
            if not uhid:
                uhid = str(b_doc.get("uhid") or "")

            med_amt = _to_float(b_doc.get("medicines_amount") or 0)
            items = b_doc.get("items") or []
            has_med_item = any(
                isinstance(it, dict) and (
                    str(it.get("itemName") or it.get("name") or "").upper().startswith("MEDICINE") or
                    str(it.get("itemName") or it.get("name") or "").upper().startswith("PHARMACY") or
                    it.get("billTypeNo") == "PHARM01" or it.get("bill_type") == 13
                )
                for it in items
            )
            # If the discharge bill explicitly has 0 medicine charges and no medicine line items, do not pull random OP pharmacy bills!
            if med_amt == 0 and not has_med_item:
                if client: client.close()
                return JsonResponse({"success": True, "pharmacy_medicines": [], "medicines_amount": 0.0})

        # 2. Query hospital_pharmacybilling
        # Inpatient discharge bills MUST match pharmacy bills for this IP admission.
        or_clauses = []
        if ip_number:
            clean_ip = str(ip_number).strip()
            ip_variants = [clean_ip]
            if "/" in clean_ip:
                ip_variants.append(clean_ip.replace("/", ""))
            else:
                m_ip = re.match(r"^([A-Za-z]+\d{2})(\d+)$", clean_ip)
                if m_ip:
                    ip_variants.append(f"{m_ip.group(1)}/{m_ip.group(2)}")
            for v in ip_variants:
                or_clauses.extend([
                    {"inpatient_number": v},
                    {"ipNumber": v},
                    {"ip_number": v},
                    {"ip_no": v},
                    {"inpatient_number": {"$regex": f"^{re.escape(v)}$", "$options": "i"}},
                    {"ipNumber": {"$regex": f"^{re.escape(v)}$", "$options": "i"}},
                    {"ip_number": {"$regex": f"^{re.escape(v)}$", "$options": "i"}},
                    {"ip_no": {"$regex": f"^{re.escape(v)}$", "$options": "i"}},
                ])
        elif uhid:
            clean_uhid = str(uhid).strip()
            or_clauses.append({"uhid": clean_uhid})

        pharmacy_medicines = []
        total_pharm_amt = 0.0

        if or_clauses:
            pharm_q = {
                "$and": [
                    {"$or": or_clauses},
                    {"is_deleted": {"$ne": True}},
                    {
                        "$or": [
                            {"billing_status": {"$in": ["Billed", "billed", "Completed", "completed"]}},
                            {"billing_status": {"$regex": "^(billed|completed)$", "$options": "i"}},
                        ]
                    },
                    {
                        "$or": [
                            {"payment_mode": {"$in": ["Credit", "credit"]}},
                            {"payment_mode": {"$regex": "^credit$", "$options": "i"}},
                        ]
                    }
                ]
            }
            pharm_docs = list(db["hospital_pharmacybilling"].find(pharm_q, {
                "netAmount": 1, "net_amount": 1, "totalAmount": 1, "total_amount": 1,
                "medicine_particulars": 1, "pending_returns": 1, "bill_no": 1, "Bill_id": 1, "dispatch_history": 1
            }))

            if pharm_docs:
                pharmacy_medicines, total_pharm_amt = _build_pharmacy_medicines(pharm_docs, db)

        # Fallback to cached meds on discharge bill if live query found nothing
        if not pharmacy_medicines and b_doc:
            meds = b_doc.get("pharmacy_medicines")
            if isinstance(meds, list) and len(meds) > 0:
                pharmacy_medicines = meds
                total_pharm_amt = _to_float(b_doc.get("medicines_amount") or sum(float(m.get("amount") or 0) for m in meds))

        # Sync cache on discharge bill if found and live pharmacy bills were retrieved
        if b_doc and pharmacy_medicines:
            try:
                update_fields = {
                    "pharmacy_medicines": pharmacy_medicines,
                    "medicines_amount": total_pharm_amt,
                }
                # Update MEDICINE CHARGES in items array
                curr_items = b_doc.get("items") or []
                item_changed = False
                for it in curr_items:
                    if isinstance(it, dict) and (
                        str(it.get("itemName") or it.get("name") or "").upper().strip() == "MEDICINE CHARGES" or
                        it.get("billTypeNo") == "PHARM01" or it.get("bill_type") == 13
                    ):
                        if abs(float(it.get("amount") or 0) - total_pharm_amt) > 0.001:
                            it["amount"] = total_pharm_amt
                            it["rate"] = total_pharm_amt
                            it["price"] = total_pharm_amt
                            item_changed = True
                if item_changed:
                    update_fields["items"] = curr_items
                    new_tot = sum(float(x.get("amount") or 0) for x in curr_items)
                    disc = float(b_doc.get("discount_amount") or 0)
                    adv = float(b_doc.get("advance_amount") or 0)
                    ret = float(b_doc.get("sales_return") or 0)
                    update_fields["total_amount"] = new_tot
                    update_fields["net_amount"] = round(new_tot - disc - adv - ret, 2)

                db["hospital_dischargebilling"].update_one(
                    {"_id": b_doc["_id"]},
                    {"$set": update_fields}
                )
            except Exception as e:
                print(f"Error syncing discharge bill pharmacy medicines: {e}")

        if client: client.close()
        return JsonResponse({
            "success": True,
            "pharmacy_medicines": pharmacy_medicines,
            "medicines_amount": total_pharm_amt,
            "total_pharm_amt": total_pharm_amt,
            "total_amount": total_pharm_amt,
        })
    except Exception as e:
        traceback.print_exc()
        if client: client.close()
        return JsonResponse({"success": False, "error": str(e), "pharmacy_medicines": []}, status=500)


def get_discharge_investigation_items(request):
    """
    Fetch investigation items for Discharge Billing.
    If customer_type is Insurance and lab bill type is selected,
    compare test_id and nabh_code with hospital_lab_nabh_rate to get test_name and nabh_code.
    """
    bill_type_no = request.GET.get("billTypeNo", "")
    bill_type = request.GET.get("billType")
    item_name = request.GET.get("itemName", "")
    customer_type = str(request.GET.get("customer_type", "")).strip()

    if bill_type is None or bill_type == 'undefined' or bill_type == 'null':
        return JsonResponse({
            "error": "billType parameter is required",
            "received": bill_type
        }, status=400)

    try:
        bill_type = int(bill_type)
    except (ValueError, TypeError):
        return JsonResponse({
            "error": "billType must be a valid integer",
            "billType": bill_type
        }, status=400)

    btn_upper = str(bill_type_no).upper().strip()
    is_insurance = customer_type.lower() == "insurance"

    # Special case: billTypeNo = "LAB01" or "LAB02" or "LAB03" (or any LAB category)
    if btn_upper in ["LAB01", "LAB02", "LAB03"] or btn_upper.startswith("LAB"):
        client = MongoClient(os.getenv('GLOBAL_DB_HOST'))

        # 1. Fetch active lab tests from Diagnostics database -> core_testdetails
        diag_db = client['Diagnostics']
        test_collection = diag_db['core_testdetails']

        query = {"is_active": True}
        if item_name:
            query["test_name"] = {"$regex": item_name, "$options": "i"}

        tests = list(test_collection.find(
            query,
            {
                "test_id": 1,
                "test_name": 1,
                "SH_Rate": 1,
                "Credit_Rate": 1,
                "_id": 0
            }
        ))

        # 2. Fetch NABH codes & rates from HMS database -> hospital_lab_nabh_rate
        hms_db = client['HMS']
        nabh_collection = hms_db['hospital_lab_nabh_rate']
        nabh_records = list(nabh_collection.find(
            {},
            {"_id": 0, "test_id": 1, "nabh_code": 1, "nabh_rate": 1, "non_nabh_rate": 1, "test_name": 1, "sl_no": 1}
        ))

        client.close()

        # Build lookup dictionary by test_id and nabh_code
        nabh_map = {}
        nabh_code_map = {}
        for n_rec in nabh_records:
            tid = n_rec.get('test_id')
            if tid is not None and str(tid).strip() != '':
                tid_str = str(tid).strip()
                nabh_map[tid_str] = n_rec
                try:
                    nabh_map[str(int(tid_str))] = n_rec
                except Exception:
                    pass
            n_code = n_rec.get('nabh_code')
            if n_code and str(n_code).strip():
                nabh_code_map[str(n_code).strip().upper()] = n_rec

        formatted_items = []
        for test in tests:
            t_id = test.get('test_id', '')
            t_id_str = str(t_id).strip() if t_id is not None else ''

            # Find matching NABH record by test_id
            nabh_info = nabh_map.get(t_id_str)
            if not nabh_info:
                try:
                    nabh_info = nabh_map.get(str(int(t_id_str)))
                except Exception:
                    nabh_info = None

            if btn_upper == "LAB01":
                # LAB01: price from SH_Rate
                nabh_code = str(nabh_info.get('nabh_code', '')).strip() if nabh_info else ""
                price = test.get('SH_Rate', '0')

            elif btn_upper == "LAB02":
                # LAB02: NABH rate & NABH code
                if not nabh_info:
                    continue
                nabh_code = str(nabh_info.get('nabh_code', '')).strip()
                nabh_rate = nabh_info.get('nabh_rate')
                if nabh_rate is not None and str(nabh_rate).strip() != "" and str(nabh_rate).strip().lower() != "none":
                    price = str(nabh_rate).strip()
                else:
                    price = "0"

            elif btn_upper == "LAB03":
                # LAB03: Non-NABH rate & NABH code
                if not nabh_info:
                    continue
                nabh_code = str(nabh_info.get('nabh_code', '')).strip()
                non_nabh_rate = nabh_info.get('non_nabh_rate')
                if non_nabh_rate is not None and str(non_nabh_rate).strip() != "" and str(non_nabh_rate).strip().lower() != "none":
                    price = str(non_nabh_rate).strip()
                else:
                    price = "0"

            else:
                nabh_code = str(nabh_info.get('nabh_code', '')).strip() if nabh_info else ""
                price = test.get('SH_Rate', '0')

            # CRUCIAL: If customer type is Insurance, compare test_id & nabh_code with hospital_lab_nabh_rate
            # and get test_name from hospital_lab_nabh_rate to display in discharge billing
            if is_insurance and nabh_info and nabh_info.get('test_name'):
                display_name = nabh_info.get('test_name')
                if not nabh_code and nabh_info.get('nabh_code'):
                    nabh_code = str(nabh_info.get('nabh_code')).strip()
            else:
                display_name = test.get('test_name', '')

            if price is None or str(price).strip().lower() == 'none' or str(price).strip() == '':
                price = "0"

            formatted_items.append({
                "itemName": display_name,
                "price": str(price),
                "test_id": t_id,
                "nabh_code": nabh_code,
                "nabh_rate": _to_float(nabh_info.get("nabh_rate")) if nabh_info and nabh_info.get("nabh_rate") is not None else None,
                "non_nabh_rate": _to_float(nabh_info.get("non_nabh_rate")) if nabh_info and nabh_info.get("non_nabh_rate") is not None else None,
            })

        # If customer is insurance, also append any NABH tests from hospital_lab_nabh_rate not in core_testdetails
        if is_insurance:
            seen_codes = {it.get("nabh_code") for it in formatted_items if it.get("nabh_code")}
            seen_names = {it.get("itemName", "").strip().lower() for it in formatted_items if it.get("itemName")}
            for n_rec in nabh_records:
                n_code = str(n_rec.get("nabh_code", "")).strip()
                t_name = str(n_rec.get("test_name", "")).strip()
                if not t_name:
                    continue
                if (n_code and n_code in seen_codes) or (t_name.lower() in seen_names):
                    continue
                if btn_upper == "LAB03":
                    r = n_rec.get("non_nabh_rate")
                else:
                    r = n_rec.get("nabh_rate") or n_rec.get("non_nabh_rate") or "0"
                formatted_items.append({
                    "itemName": t_name,
                    "price": str(r) if r is not None else "0",
                    "test_id": n_rec.get("test_id") or 0,
                    "nabh_code": n_code,
                    "nabh_rate": _to_float(n_rec.get("nabh_rate")) if n_rec.get("nabh_rate") is not None else None,
                    "non_nabh_rate": _to_float(n_rec.get("non_nabh_rate")) if n_rec.get("non_nabh_rate") is not None else None,
                })

        return JsonResponse({"items": formatted_items}, safe=True)

    # Regular case: Fetch from hospital_investigationprice
    client = MongoClient(os.getenv('GLOBAL_DB_HOST'))
    db = client['HMS']
    collection = db['hospital_investigationprice']
    investigation_data = collection.find_one(
        {"billTypeNo": bill_type_no},
        {"_id": 0, "Items": 1, "BillType": 1}
    )
    client.close()

    if investigation_data and "Items" in investigation_data:
        items = investigation_data["Items"]
        is_surgery_type = btn_upper.startswith("SUR")
        formatted_items = []
        for item in items:
            it_name = item.get("itemName", "")
            item_id = item.get("item_id", "")
            val = item.get(str(bill_type))
            price = "0"
            nabh_code = ""

            if is_surgery_type:
                if isinstance(val, dict):
                    price = str(val.get("price", "0")).strip()
                    nabh_code = str(val.get("nabh_code", "")).strip()
                elif val is not None:
                    price = str(val).strip()
                if it_name:
                    formatted_items.append({
                        "itemName": it_name,
                        "item_id": item_id,
                        "price": price if (price and price.lower() != "none") else "0",
                        "nabh_code": nabh_code
                    })
            else:
                if val is None:
                    continue
                if isinstance(val, dict):
                    price = str(val.get("price", "")).strip()
                    nabh_code = str(val.get("nabh_code", "")).strip()
                else:
                    price = str(val).strip()
                    nabh_code = ""
                if price and price != "0" and price.lower() != "none" and it_name:
                    formatted_items.append({
                        "itemName": it_name,
                        "item_id": item_id,
                        "price": price,
                        "nabh_code": nabh_code
                    })

        # If insurance, match nabh_code in insurance packages collections and display the package name
        if is_insurance:
            codes_to_resolve = list({it["nabh_code"].strip().upper() for it in formatted_items if it.get("nabh_code")})
            if codes_to_resolve:
                client = MongoClient(os.getenv('GLOBAL_DB_HOST'))
                db = client['HMS']
                pkg_names = {}
                pkg_colls = [
                    "hospital_insurance_packages_echs",
                    "hospital_insurance_packages_cghs",
                    "hospital_insurance_packages_railway_cghs_esi_esic",
                    "hospital_insurance_packages_cm_scheme",
                    "hospital_insurance_packages_nhis",
                    "hospital_insurance_packages_general_gipsa",
                    "hospital_insurance_packages_implants_and_specified",
                ]
                for c in pkg_colls:
                    rem = [code for code in codes_to_resolve if code not in pkg_names]
                    if not rem:
                        break
                    for p_doc in db[c].find({"nabh_code": {"$in": rem}}):
                        c_code = str(p_doc.get("nabh_code") or "").strip().upper()
                        if c_code and c_code not in pkg_names:
                            pkg_names[c_code] = p_doc.get("name") or p_doc.get("itemName")
                client.close()
                for it in formatted_items:
                    nc = str(it.get("nabh_code") or "").strip().upper()
                    if nc in pkg_names and pkg_names[nc]:
                        it["itemName"] = pkg_names[nc]

        return JsonResponse({"items": formatted_items}, safe=True)

    return JsonResponse({"items": []}, safe=True)


# ─────────────────────────────────────────────────────────────────────────────
# LIST + CREATE
# GET  /discharge-billing/
# POST /discharge-billing/   → Flow 1 (Billed) or Flow 2 (Estimate)
# ─────────────────────────────────────────────────────────────────────────────

@api_view(["GET", "POST"])
@permission_classes([HasRoleAndDataPermission])
def discharge_billing_list_create(request):
    ensure_discharge_indexes()
    client, db = get_hms_db()

    # ── GET ───────────────────────────────────────────────────────────────────
    if request.method == "GET":
        action = request.GET.get("action")
        if action == "investigation_items" or request.GET.get("get_investigation_items"):
            return get_discharge_investigation_items(request)

        status_f = request.GET.get("status")
        uhid_f   = request.GET.get("uhid")
        ip_f     = request.GET.get("ip_number")
        from_f   = request.GET.get("from_date")
        to_f     = request.GET.get("to_date")
        search_f = request.GET.get("search") or request.GET.get("q")
        customer_type_f = request.GET.get("customer_type")
        insurance_type_f = request.GET.get("insurance_type") or request.GET.get("company_name")

        and_conditions = []

        include_cancelled = str(request.GET.get("include_cancelled") or "").strip().lower() in ("1", "true", "yes")

        if status_f and str(status_f).lower() != "all":
            sf = str(status_f).strip().lower()
            if sf == "billed":
                if include_cancelled:
                    and_conditions.append({
                        "$or": [
                            {"status": {"$in": ["Billed", "billed", "Paid", "paid"]}},
                            {"is_billed": True},
                            {
                                "$and": [
                                    {"$or": [{"is_cancelled": True}, {"status": {"$in": ["Cancelled", "cancelled"]}}]},
                                    {"bill_no": {"$nin": [None, ""]}},
                                ]
                            },
                        ],
                    })
                else:
                    and_conditions.append({
                        "is_cancelled": {"$ne": True},
                        "$or": [
                            {"status": {"$in": ["Billed", "billed", "Paid", "paid"]}},
                            {"is_billed": True},
                        ],
                    })
            elif sf == "estimate":
                and_conditions.append({"status": "Estimate", "is_cancelled": {"$ne": True}})
            elif sf == "cancelled":
                and_conditions.append({"is_cancelled": True})
            else:
                and_conditions.append({"status": status_f})
        else:
            and_conditions.append({"is_cancelled": {"$ne": True}})

        if uhid_f:
            and_conditions.append({"uhid": str(uhid_f).strip()})
        if ip_f:
            and_conditions.append({"ip_number": str(ip_f).strip()})

        if customer_type_f and str(customer_type_f).upper() != "ALL":
            ct = str(customer_type_f).strip().upper()
            if ct == "INSURANCE":
                and_conditions.append({"is_insurance_bill": True})
            elif ct == "GENERAL":
                and_conditions.append({"is_insurance_bill": {"$ne": True}})
            else:
                and_conditions.append({"$or": [
                    {"customer_type": {"$regex": re.escape(ct), "$options": "i"}},
                    {"company_name": {"$regex": re.escape(ct), "$options": "i"}}
                ]})

        if insurance_type_f and str(insurance_type_f).upper() != "ALL":
            if insurance_type_f == "NON_INSURANCE":
                and_conditions.append({"is_insurance_bill": {"$ne": True}})
            else:
                and_conditions.append({"company_name": {"$regex": re.escape(str(insurance_type_f).strip()), "$options": "i"}})

        date_conds = []
        from_date_obj = None
        to_date_obj   = None
        if from_f or to_f:
            f_str = str(from_f).strip() if from_f else ""
            t_str = str(to_f).strip() if to_f else ""
            for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
                if f_str and not from_date_obj:
                    try: from_date_obj = _datetime.strptime(f_str[:10], fmt).date()
                    except ValueError: pass
                if t_str and not to_date_obj:
                    try: to_date_obj = _datetime.strptime(t_str[:10], fmt).date()
                    except ValueError: pass

            from_dt_ist = _datetime.combine(from_date_obj, _time.min).replace(tzinfo=_IST_TZ) if from_date_obj else None
            to_dt_ist   = _datetime.combine(to_date_obj,   _time.max).replace(tzinfo=_IST_TZ) if to_date_obj else None

            # Aware UTC
            c_aware = {}
            if from_dt_ist: c_aware["$gte"] = from_dt_ist.astimezone(_dt_module.timezone.utc)
            if to_dt_ist:   c_aware["$lte"] = to_dt_ist.astimezone(_dt_module.timezone.utc)
            if c_aware:
                date_conds.append({"bill_date": c_aware})
                date_conds.append({"created_date": c_aware})

            # Naive UTC
            c_naive = {}
            if from_dt_ist: c_naive["$gte"] = from_dt_ist.astimezone(_dt_module.timezone.utc).replace(tzinfo=None)
            if to_dt_ist:   c_naive["$lte"] = to_dt_ist.astimezone(_dt_module.timezone.utc).replace(tzinfo=None)
            if c_naive:
                date_conds.append({"bill_date": c_naive})
                date_conds.append({"created_date": c_naive})

        search_or = []
        if search_f:
            s = str(search_f).strip()
            s_rgx = {"$regex": re.escape(s), "$options": "i"}

            # Search in hospital_patient by name, uhid, mobile
            p_conds = [
                {"firstName": s_rgx},
                {"lastName": s_rgx},
                {"uhid": s_rgx},
                {"mobilePhone": s_rgx},
                {"phone": s_rgx},
            ]
            parts = s.split()
            if len(parts) > 1:
                p_conds.append({
                    "firstName": {"$regex": re.escape(parts[0]), "$options": "i"},
                    "lastName": {"$regex": re.escape(parts[-1]), "$options": "i"}
                })
                p_conds.append({
                    "firstName": {"$regex": re.escape(parts[-1]), "$options": "i"},
                    "lastName": {"$regex": re.escape(parts[0]), "$options": "i"}
                })
            p_matches = list(db["hospital_patient"].find({"$or": p_conds}, {"uhid": 1}).sort("_id", -1).limit(500))
            matched_uhids = [str(p["uhid"]).strip() for p in p_matches if p.get("uhid")]

            # Search in hospital_admission by patient name, UHID, IP, mobile
            a_conds = [
                {"patientName": s_rgx},
                {"firstName": s_rgx},
                {"lastName": s_rgx},
                {"uhid": s_rgx},
                {"ipNumber": s_rgx},
                {"mobilePhone": s_rgx},
            ]
            if len(parts) > 1:
                a_conds.append({
                    "firstName": {"$regex": re.escape(parts[0]), "$options": "i"},
                    "lastName": {"$regex": re.escape(parts[-1]), "$options": "i"}
                })
            a_matches = list(db["hospital_admission"].find({"$or": a_conds}, {"uhid": 1, "ipNumber": 1}).sort("_id", -1).limit(500))
            for a in a_matches:
                if a.get("uhid"):
                    matched_uhids.append(str(a["uhid"]).strip())
            matched_ips = [str(a["ipNumber"]).strip() for a in a_matches if a.get("ipNumber")]

            matched_uhids = list(set(matched_uhids))
            matched_ips = list(set(matched_ips))

            # Direct fields in hospital_dischargebilling
            search_or = [
                {"bill_no": s_rgx},
                {"estimate_number": s_rgx},
                {"insurance_bill_number": s_rgx},
                {"uhid": s_rgx},
                {"ip_number": s_rgx},
            ]
            if s.isdigit() and 1990 <= int(s) <= 2100:
                yr = int(s)
                search_or.append({
                    "bill_date": {
                        "$gte": _datetime(yr, 1, 1, 0, 0, 0),
                        "$lte": _datetime(yr, 12, 31, 23, 59, 59)
                    }
                })
            if matched_uhids:
                search_or.append({"uhid": {"$in": matched_uhids}})
            if matched_ips:
                search_or.append({"ip_number": {"$in": matched_ips}})

        # Build query with date conditions
        and_with_date = list(and_conditions)
        if date_conds:
            and_with_date.append(date_conds[0] if len(date_conds) == 1 else {"$or": date_conds})
        if search_or:
            and_with_date.append({"$or": search_or})

        q = {"$and": and_with_date} if len(and_with_date) > 1 else (and_with_date[0] if and_with_date else {})

        # Limit to 300 if no date range and no search is specified for instant response
        limit_val = 0
        if not (from_f or to_f or search_f or uhid_f or ip_f):
            limit_val = 300

        cursor = db["hospital_dischargebilling"].find(q)
        if limit_val > 0:
            cursor = cursor.limit(limit_val)
        raw_bills = list(cursor)

        if from_date_obj or to_date_obj:
            filtered_bills = []
            for b in raw_bills:
                b_dt = b.get("bill_date") or b.get("discharge_date") or b.get("created_date")
                b_ist = _to_ist_dt(b_dt)
                if b_ist:
                    b_cal = b_ist.date()
                    if from_date_obj and b_cal < from_date_obj:
                        continue
                    if to_date_obj and b_cal > to_date_obj:
                        continue
                    filtered_bills.append(b)
                elif not from_date_obj and not to_date_obj:
                    filtered_bills.append(b)
            raw_bills = filtered_bills

        raw_bills.sort(key=lambda b: b.get("discharge_id") or 0, reverse=True)

        if not raw_bills:
            return Response({
                "success": True,
                "data": []
            })

        # Ultra-fast Batch prefetch: Patients, Admissions, Insurance Members, Insurance Providers, and Employees!
        uhids = list({str(b.get("uhid")).strip() for b in raw_bills if b.get("uhid")})
        ip_numbers = list({str(b.get("ip_number")).strip() for b in raw_bills if b.get("ip_number")})

        patient_docs = list(db["hospital_patient"].find({"uhid": {"$in": uhids}})) if uhids else []
        patient_map = {str(p.get("uhid")).strip(): p for p in patient_docs if p.get("uhid")}

        adm_docs = list(db["hospital_admission"].find({"ipNumber": {"$in": ip_numbers}})) if ip_numbers else []
        adm_map = {}
        for a in adm_docs:
            for k in ("ipNumber", "ip_number", "mr_number", "legacy_ip"):
                val = str(a.get(k) or "").strip()
                if val:
                    adm_map[val] = a
        missing_ips = [ip for ip in ip_numbers if ip not in adm_map]
        if missing_ips:
            for a in db["hospital_admission"].find({
                "$or": [
                    {"ip_number": {"$in": missing_ips}},
                    {"mr_number": {"$in": missing_ips}},
                    {"legacy_ip": {"$in": missing_ips}},
                ]
            }):
                for k in ("ipNumber", "ip_number", "mr_number", "legacy_ip"):
                    val = str(a.get(k) or "").strip()
                    if val:
                        adm_map[val] = a

        # Single batch fetch for ALL insurance member details (Claim and ID card numbers)
        ins_members = list(db["hospital_insurancemember"].find(
            {"uhid": {"$in": uhids}},
            {"uhid": 1, "card_no": 1, "echs_card": 1, "referral_number": 1, "company_name": 1, "member_number": 1}
        )) if uhids else []
        ins_member_map = {}
        for m in ins_members:
            u = str(m.get("uhid") or "").strip()
            if u and u not in ins_member_map:
                ins_member_map[u] = {
                    "claim_number": str(m.get("referral_number") or "").strip(),
                    "id_card_number": str(m.get("card_no") or m.get("echs_card") or "").strip(),
                    "company_name": str(m.get("company_name") or "").strip(),
                    "member_number": str(m.get("member_number") or "").strip(),
                }

        emp_ids = set()
        raw_comps = set()
        for b in raw_bills:
            if b.get("created_by"):
                emp_ids.add(str(b.get("created_by")).strip())
            if b.get("company_name"):
                raw_comps.add(str(b.get("company_name")).strip())
            for it in (b.get("items") or []):
                if isinstance(it, dict):
                    d = str(it.get("doctor") or it.get("doctor_name") or "").strip()
                    if d:
                        c = re.sub(r'^(dr[.\s]*)+', '', d, flags=re.IGNORECASE).strip()
                        if c.isdigit() or (c.startswith("5") and len(c) == 5):
                            emp_ids.add(c)
                    s_val = str(it.get("surgeon_id") or "").strip()
                    if s_val and (s_val.isdigit() or (s_val.startswith("5") and len(s_val) == 5)):
                        emp_ids.add(s_val)

        for a in adm_docs:
            if a.get("admittingDoctor"):
                doc_raw = str(a.get("admittingDoctor")).strip()
                emp_ids.add(doc_raw)
                c_doc = re.sub(r'^(dr[.\s]*)+', '', doc_raw, flags=re.IGNORECASE).strip()
                if c_doc:
                    emp_ids.add(c_doc)
            c = a.get("company_code") or a.get("insurance_company")
            if c:
                raw_comps.add(str(c).strip())

        # Single batch fetch for ALL insurance providers
        ins_map = {}
        if raw_comps:
            ins_docs = list(db["hospital_insuranceprovider"].find({
                "$or": [{"company_code": {"$in": list(raw_comps)}}, {"company_name": {"$in": list(raw_comps)}}]
            }))
            for idoc in ins_docs:
                c_code = str(idoc.get("company_code") or "").strip()
                c_name = str(idoc.get("company_name") or "").strip()
                if c_code: ins_map[c_code] = c_name or c_code
                if c_name: ins_map[c_name] = c_name

        # Single batch fetch for ALL employee profiles
        emp_map = {}
        desig_map = {}
        dept_map = {}
        if emp_ids:
            int_ids = [int(x) for x in emp_ids if str(x).isdigit()]
            all_emp_query = list(emp_ids) + int_ids
            g_db = client["Global"]
            profiles = list(g_db["backend_diagnostics_profile"].find(
                {"employeeId": {"$in": all_emp_query}},
                {"employeeId": 1, "employeeName": 1, "firstName": 1, "lastName": 1, "designation": 1, "department": 1}
            ))
            g_dept_docs = list(g_db["backend_diagnostics_Departments"].find({}, {"department_code": 1, "department_name": 1, "description": 1}))
            g_dept_map = {}
            for gd in g_dept_docs:
                c = str(gd.get("department_code") or "").strip()
                n = (gd.get("department_name") or gd.get("description") or "").strip()
                if c and n:
                    g_dept_map[c] = n
                    g_dept_map[c.upper()] = n

            for p in profiles:
                eid = str(p.get("employeeId") or "").strip()
                ename = (p.get("employeeName") or f"{p.get('firstName', '')} {p.get('lastName', '')}").strip()
                edesig = (p.get("designation") or "").strip()
                edept_code = (p.get("department") or "").strip()
                edept = g_dept_map.get(edept_code) or g_dept_map.get(edept_code.upper()) or _resolve_department_name(edept_code) or edept_code
                if eid:
                    emp_map[eid] = ename
                    emp_map[f"DR.{eid}"] = ename
                    emp_map[f"DR. {eid}"] = ename
                    desig_map[eid] = edesig
                    dept_map[eid] = edept

        mgr_info = _resolve_insurance_manager()

        results = [_format_raw_bill_doc(b, patient_map, adm_map, ins_map, emp_map, dept_map, desig_map, mgr_info, ins_member_map) for b in raw_bills]

        return Response({
            "success": True,
            "data": results
        })

    # ── POST ──────────────────────────────────────────────────────────────────
    # Flow 1: status="Billed"    → bill_no generated, estimate_number=None
    # Flow 2: status="Estimate"  → estimate_number generated, bill_no=None
    if request.method == "POST":
        data           = dict(request.data)
        billing_status = data.get("status", "Estimate")

        if billing_status not in ("Estimate", "Billed"):
            return Response(
                {"error": "status must be 'Estimate' or 'Billed'"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if (_to_float(data.get("discount_percent")) > 0 or _to_float(data.get("discount_amount")) > 0) and not str(data.get("disc_reason") or "").strip():
            return Response(
                {"error": "Discount reason is mandatory when discount is applied."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        req_uhid = str(data.get("uhid") or "").strip()
        req_ip   = str(data.get("ip_number") or data.get("ipNumber") or "").strip()

        if billing_status == "Estimate" and req_ip:
            existing_billed = db["hospital_dischargebilling"].find_one(
                {
                    "ip_number": req_ip,
                    "status": {"$in": ["Billed", "Paid", "Partial"]},
                    "is_active": {"$ne": False},
                    "is_cancelled": {"$ne": True},
                },
                {"_id": 1, "bill_no": 1},
            )
            if existing_billed:
                return Response(
                    {"error": "This IP number is already billed; cannot save as Estimate."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # Strictly validate patient exists in Patient Master & resolve canonical UHID
        patient_doc, canonical_uhid = resolve_canonical_patient(db, req_uhid)
        if not patient_doc and req_ip:
            adm_doc = db["hospital_admission"].find_one({"$or": [{"ipNumber": req_ip}, {"ip_number": req_ip}]})
            if adm_doc and adm_doc.get("uhid"):
                patient_doc, canonical_uhid = resolve_canonical_patient(db, adm_doc.get("uhid"))

        if not patient_doc or not canonical_uhid:
            return Response(
                {"error": f"Invalid UHID '{req_uhid}'. Patient not found in Patient Master. Cannot proceed with discharge bill without a registered patient."},
                status=status.HTTP_400_BAD_REQUEST
            )

        data["uhid"] = canonical_uhid
        data["_canonical_uhid"] = canonical_uhid

        if billing_status == "Billed":
            ip_num = data.get("ip_number") or data.get("ipNumber")
            if ip_num:
                pending_err = _check_pending_advance(db, str(ip_num).strip())
                if pending_err:
                    return Response(
                        {"error": "Pending Advance", "message": pending_err},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                existing_billed = db["hospital_dischargebilling"].find_one({
                    "ip_number": str(ip_num).strip(),
                    "status": {"$in": ["Billed", "Paid", "Partial"]},
                    "is_active": {"$ne": False},
                    "is_cancelled": {"$ne": True}
                })
                if existing_billed:
                    return Response(
                        {"error": "Already Discharged", "message": "Discharge bill already exists for this admission"},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

        existing_estimate = None
        if req_ip:
            est_doc = db["hospital_dischargebilling"].find_one(
                {
                    "ip_number": str(req_ip).strip(),
                    "status": "Estimate",
                    "is_active": {"$ne": False},
                    "is_cancelled": {"$ne": True},
                },
                {"discharge_id": 1},
            )
            if est_doc and est_doc.get("discharge_id") is not None:
                existing_estimate = _resolve_pk(est_doc["discharge_id"])

        obj = existing_estimate if existing_estimate is not None else DischargeBilling()
        _apply_fields(obj, data, existing=existing_estimate, request=request)
        obj.status    = billing_status

        is_ins_post = bool(getattr(obj, "customer_type", None) == "INSURANCE" or getattr(obj, "is_insurance_bill", False))
        if billing_status == "Billed" and not is_ins_post:
            now_dt = timezone.now()
            obj.discharge_date = now_dt
            obj.bill_date = now_dt
        else:
            raw_dd = data.get("discharge_date") or data.get("date_of_discharge") or data.get("dischargeDateTime")
            parsed_dd = _parse_discharge_dt(raw_dd) if raw_dd else None
            if parsed_dd:
                obj.discharge_date = parsed_dd
            elif not getattr(obj, "discharge_date", None):
                obj.discharge_date = timezone.now()

            raw_bd = data.get("bill_date")
            parsed_bd = _parse_discharge_dt(raw_bd) if raw_bd else None
            if parsed_bd:
                obj.bill_date = parsed_bd
            elif not getattr(obj, "bill_date", None):
                obj.bill_date = timezone.now()

        _assign_bill_numbers(obj, billing_status)

        try:
            obj.save()
            _sync_mongo_items_array(obj)
            if billing_status == "Billed":
                _mark_admission_discharged(
                    obj.ip_number,
                    user_id=obj.created_by or obj.lastmodified_by,
                    uhid=obj.uhid,
                    discharge_date=getattr(obj, "discharge_date", None) or obj.bill_date
                )
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        return Response({
            "success": True,
            "data": _obj_to_dict(obj)
        }, status=status.HTTP_200_OK if existing_estimate is not None else status.HTTP_201_CREATED)


def _assign_bill_numbers(obj, target_status):
    """Assign estimate/bill/insurance numbers without creating bill numbers on Estimates."""
    if target_status == "Estimate":
        if not getattr(obj, "estimate_number", None):
            obj.estimate_number = generate_estimate_number()
        obj.bill_no = None
        obj.insurance_bill_number = ""
        return

    if target_status in ("Billed", "Paid", "Partial"):
        is_ins = bool(getattr(obj, "customer_type", None) == "INSURANCE" or getattr(obj, "is_insurance_bill", False))
        if is_ins:
            if not str(getattr(obj, "insurance_bill_number", None) or "").strip():
                ins_name = getattr(obj, "company_name", None) or "INS"
                obj.insurance_bill_number = generate_insurance_bill_number(ins_name)
            obj.bill_no = obj.insurance_bill_number
        else:
            if not str(getattr(obj, "bill_no", None) or "").strip():
                obj.bill_no = generate_bill_number()
            obj.insurance_bill_number = ""


# ─────────────────────────────────────────────────────────────────────────────
# RETRIEVE / UPDATE / DELETE
# GET    /discharge-billing/<discharge_id>/
# PATCH  /discharge-billing/<discharge_id>/  → Flow 3: edit estimate in-place
# PUT    /discharge-billing/<discharge_id>/  → same as PATCH
# DELETE /discharge-billing/<discharge_id>/  → soft delete
# ─────────────────────────────────────────────────────────────────────────────

@api_view(["GET", "PUT", "PATCH", "DELETE"])
@permission_classes([HasRoleAndDataPermission])
def discharge_billing_detail(request, pk):
    """
    URL parameter is named <pk> in urls.py for consistency,
    but it maps directly to discharge_id (IntegerField PK).
    """
    billing = _resolve_pk(pk)
    if billing is None:
        return Response({"error": "Not found"}, status=status.HTTP_404_NOT_FOUND)

    # ── GET ───────────────────────────────────────────────────────────────────
    if request.method == "GET":
        return Response({
            "success": True,
            "data": _obj_to_dict(billing)
        })

    # ── PUT / PATCH  (Edit in-place & track edit history) ───────────────────
    if request.method in ["PUT", "PATCH"]:
        curr_status = billing.status
        req_status = str(request.data.get("status") or "").strip()
        if str(curr_status or "").strip().lower() == "paid":
            return Response(
                {"error": "Paid bills cannot be edited."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if curr_status in ("Billed", "Paid", "Partial") and req_status == "Estimate":
            return Response(
                {"error": "Cannot save as Estimate once already Billed."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if (_to_float(request.data.get("discount_percent")) > 0 or _to_float(request.data.get("discount_amount")) > 0) and not str(request.data.get("disc_reason") or "").strip():
            return Response(
                {"error": "Discount reason is mandatory when discount is applied."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        _apply_fields(billing, request.data, existing=billing, request=request)
        if curr_status in ("Paid", "Partial") and req_status in ("", "Billed"):
            billing.status = curr_status
        elif req_status:
            billing.status = req_status
        else:
            billing.status = curr_status

        is_ins_patch = bool(getattr(billing, "customer_type", None) == "INSURANCE" or getattr(billing, "is_insurance_bill", False))
        if curr_status not in ("Billed", "Paid", "Partial") and billing.status == "Billed" and not is_ins_patch:
            now_dt = timezone.now()
            billing.discharge_date = now_dt
            billing.bill_date = now_dt
        else:
            raw_dd = request.data.get("discharge_date") or request.data.get("date_of_discharge") or request.data.get("dischargeDateTime")
            if raw_dd:
                parsed_dd = _parse_discharge_dt(raw_dd)
                if parsed_dd:
                    billing.discharge_date = parsed_dd

            raw_bd = request.data.get("bill_date")
            if raw_bd:
                parsed_bd = _parse_discharge_dt(raw_bd)
                if parsed_bd:
                    billing.bill_date = parsed_bd

        if billing.status in ("Estimate", "Billed", "Paid", "Partial"):
            _assign_bill_numbers(billing, billing.status)

        _normalise_decimals(billing)

        try:
            billing.save()
            _sync_mongo_items_array(billing)
            if billing.status in ("Billed", "Paid", "Partial"):
                _mark_admission_discharged(
                    billing.ip_number,
                    user_id=billing.lastmodified_by,
                    uhid=billing.uhid,
                    discharge_date=getattr(billing, "discharge_date", None) or billing.bill_date
                )
            elif billing.status == "Cancelled":
                _revert_finalize_discharge(
                    ip_number=billing.ip_number,
                    user_id=billing.lastmodified_by,
                    uhid=billing.uhid,
                    billing=billing
                )
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        return Response({
            "success": True,
            "data": _obj_to_dict(billing)
        })

    # ── DELETE (soft) ─────────────────────────────────────────────────────────
    if request.method == "DELETE":
        was_billed = billing.status == "Billed"
        billing.is_active = False
        billing.save(update_fields=["is_active"])
        if was_billed:
            _revert_finalize_discharge(
                ip_number=billing.ip_number,
                user_id=getattr(request, "user_id", None) or "System",
                uhid=billing.uhid,
                billing=billing
            )
        return Response({"message": "Record deleted"})


# ─────────────────────────────────────────────────────────────────────────────
# CONVERT ESTIMATE → BILL  (Flow 4, in-place)
# POST /discharge-billing/<discharge_id>/convert-to-bill/
#
# Frontend workflow:
#   1. PATCH /<discharge_id>/                   — save latest items + financials
#   2. POST  /<discharge_id>/convert-to-bill/   — flip status, generate bill_no
#
# estimate_number is preserved on the same document for audit.
# No new document is created.
# ─────────────────────────────────────────────────────────────────────────────

def _check_pending_advance(db, ip_num):
    """Return error message if admission has any active Pending advance payment."""
    if not ip_num:
        return None
    adm_doc = db["hospital_admission"].find_one(
        {"$or": [{"ipNumber": ip_num}, {"ip_number": ip_num}], "is_cancelled": {"$ne": True}},
        {"advance_payments": 1},
    )
    if not adm_doc:
        return None
    advs = parse_json_field(adm_doc.get("advance_payments", []))
    pending_refs = []
    for adv in (advs if isinstance(advs, list) else []):
        if isinstance(adv, dict) and adv.get("is_advanceActive") and str(adv.get("status", "")).strip().lower() == "pending":
            ref = str(adv.get("bill_no") or adv.get("bill_number") or adv.get("advance_id") or "").strip()
            pending_refs.append(ref or "Pending")
    if pending_refs:
        return f"Cannot make discharge billing while Advance payment ({', '.join(pending_refs)}) is Pending."
    return None


@api_view(["POST"])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def convert_estimate_to_bill(request, pk):
    estimate = _resolve_pk(pk)
    if estimate is None:
        return Response({"error": "Not found"}, status=status.HTTP_404_NOT_FOUND)

    if estimate.status != "Estimate":
        return Response(
            {"error": "Only an Estimate can be converted to a Bill"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    existing_billed = [
        b for b in DischargeBilling.objects.all()
        if b.ip_number == estimate.ip_number and b.status in ("Billed", "Paid", "Partial") and getattr(b, "discharge_id", None) != estimate.discharge_id and not getattr(b, "is_cancelled", False)
    ]
    if existing_billed:
        return Response(
            {"error": "Already Discharged", "message": "Discharge bill already exists for this admission"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    _, db = get_hms_db()
    pending_err = _check_pending_advance(db, str(estimate.ip_number or "").strip())
    if pending_err:
        return Response(
            {"error": "Pending Advance", "message": pending_err},
            status=status.HTTP_400_BAD_REQUEST,
        )
    p_doc, c_uhid = resolve_canonical_patient(db, estimate.uhid)
    if not p_doc or not c_uhid:
        return Response(
            {"error": f"Invalid UHID '{estimate.uhid}'. Patient not found in Patient Master. Cannot convert estimate to bill."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    estimate.uhid = c_uhid

    _normalise_decimals(estimate)

    user_id = getattr(request, "user_id", None) or request.data.get("auth-user-id") or request.data.get("user_id") or request.data.get("created_by")
    if user_id:
        estimate.lastmodified_by = str(user_id).strip()
    estimate.lastmodified_date = timezone.now()

    estimate.status    = "Billed"

    if request.data.get("payment_method"):
        estimate.payment_method = str(request.data.get("payment_method")).strip()

    _assign_bill_numbers(estimate, "Billed")

    now_dt = timezone.now()
    is_ins_conv = bool(getattr(estimate, "customer_type", None) == "INSURANCE" or getattr(estimate, "is_insurance_bill", False))
    if not is_ins_conv:
        estimate.discharge_date = now_dt
        estimate.bill_date = now_dt
    else:
        raw_dd = request.data.get("discharge_date") or request.data.get("date_of_discharge") or request.data.get("dischargeDateTime")
        parsed_dd = _parse_discharge_dt(raw_dd) if raw_dd else None
        estimate.discharge_date = parsed_dd if parsed_dd else now_dt

        raw_bd = request.data.get("bill_date")
        parsed_bd = _parse_discharge_dt(raw_bd) if raw_bd else None
        estimate.bill_date = parsed_bd if parsed_bd else now_dt

    estimate.shiftno   = request.data.get("shiftno")

    try:
        estimate.save()
        _sync_mongo_items_array(estimate)
        _mark_admission_discharged(
            estimate.ip_number,
            user_id=estimate.lastmodified_by,
            uhid=estimate.uhid,
            discharge_date=getattr(estimate, "discharge_date", None) or estimate.bill_date
        )
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    return Response(_obj_to_dict(estimate), status=status.HTTP_200_OK)


@api_view(["POST"])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def cancel_discharge_billing(request, pk):
    billing = _resolve_pk(pk)
    if billing is None:
        return Response({"error": "Not found"}, status=status.HTTP_404_NOT_FOUND)

    reason = request.data.get("cancelled_reason", "").strip()
    if not reason:
        return Response({"error": "Cancelled reason is required"}, status=status.HTTP_400_BAD_REQUEST)

    user_id = getattr(request, "user_id", None) or request.data.get("auth-user-id") or request.data.get("user_id") or request.data.get("cancelled_by") or "System"

    billing.is_cancelled      = True
    billing.status            = "Cancelled"
    billing.cancelled_by      = str(user_id).strip()
    billing.cancelled_date    = timezone.now()
    billing.cancelled_reason  = reason
    billing.lastmodified_by   = str(user_id).strip()
    billing.lastmodified_date = timezone.now()

    _normalise_decimals(billing)

    try:
        billing.save()
        _sync_mongo_items_array(billing)
        # Revert all discharge processes across admission, pharmacy, invest, cathlab, implant, itemmaster
        _revert_finalize_discharge(
            ip_number=billing.ip_number,
            user_id=user_id,
            uhid=billing.uhid,
            billing=billing
        )
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    return Response({
        "success": True,
        "message": "Bill cancelled successfully",
        "data": _obj_to_dict(billing)
    }, status=status.HTTP_200_OK)


@api_view(["POST"])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def convert_bill_to_insurance(request, pk):
    billing = _resolve_pk(pk)
    if billing is None:
        return Response({"error": "Not found"}, status=status.HTTP_404_NOT_FOUND)

    claim_number = str(request.data.get("claim_number") or "").strip()
    id_card_number = str(request.data.get("id_card_number") or "").strip()
    insurance_bill_number = str(request.data.get("insurance_bill_number") or "").strip()
    company_name = str(request.data.get("company_name") or "").strip()

    if not claim_number or not id_card_number:
        pd = billing.patient_details or {} if hasattr(billing, "patient_details") else {}
        uhid_val = billing.uhid or (pd.get("uhid") if isinstance(pd, dict) else "")
        pname_val = (pd.get("patient_name") if isinstance(pd, dict) else "") or ""
        auto_ins = _resolve_insurance_member_details(uhid=uhid_val, patient_name=pname_val)
        if not claim_number and auto_ins.get("claim_number"):
            claim_number = auto_ins["claim_number"]
        if not id_card_number and auto_ins.get("id_card_number"):
            id_card_number = auto_ins["id_card_number"]

    if company_name:
        billing.company_name = company_name

    if not insurance_bill_number:
        insurance_bill_number = str(getattr(billing, "insurance_bill_number", None) or "").strip()
    if not insurance_bill_number:
        ins_name = company_name or getattr(billing, "company_name", None) or (billing.patient_details or {}).get("company") or (billing.patient_details or {}).get("company_code") or "INS"
        insurance_bill_number = generate_insurance_bill_number(ins_name)

    billing.is_insurance_bill = True
    billing.customer_type = "INSURANCE"
    billing.claim_number = claim_number
    billing.id_card_number = id_card_number
    billing.insurance_bill_number = insurance_bill_number
    if billing.status == "Billed" and str(getattr(billing, "payment_method", "") or "credit").strip().lower() == "credit":
        billing.bill_no = insurance_bill_number

    user_id = getattr(request, "user_id", None) or request.data.get("auth-user-id") or request.data.get("user_id") or request.data.get("created_by")
    if user_id:
        billing.lastmodified_by = str(user_id).strip()
    billing.lastmodified_date = timezone.now()

    _normalise_decimals(billing)
    try:
        billing.save()
        _sync_mongo_items_array(billing)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    return Response({
        "success": True,
        "message": "Bill converted to insurance successfully",
        "data": _obj_to_dict(billing)
    }, status=status.HTTP_200_OK)




from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework import status
from django.db.models import Q
from pymongo import MongoClient
import os

from ..models import Patient, Billing
from ..serializers import PatientSerializer
from pyauth.auth import HasRoleAndDataPermission


def _get_param_from_core_test(core_test, device_id, test_code=None, param_index=None):
    """
    Match a parameter definition from core_testdetails.
    Supports both dict (device_id-keyed) and list formats.
    """
    if not core_test:
        return None
    core_parameters = core_test.get('parameters', {})
    params_list = []
    if isinstance(core_parameters, dict):
        if device_id and device_id != 'N/A' and device_id in core_parameters:
            params_list = core_parameters[device_id]
        elif core_parameters:
            params_list = list(core_parameters.values())[0]
    elif isinstance(core_parameters, list):
        params_list = core_parameters
    if not isinstance(params_list, list):
        return None
    if param_index is not None and 0 <= param_index < len(params_list):
        return params_list[param_index]
    if test_code:
        for p in params_list:
            if isinstance(p, dict) and p.get('test_code') == test_code:
                return p
    return None


def fetch_patient_diagnostic_lab_results(uhid, ip_number=None, client=None, ip_only=False):
    """
    Retrieve diagnostic test results for a patient from Diagnostics.core_testvalue & core_mbtestvalue
    joining with core_hmsbarcode and core_testdetails (same as Discharge Summary).
    When ip_only=True, restricts results strictly to the specified ip_number.
    """
    if ip_only and not ip_number:
        return {'testdetails': [], 'auto_blood_investigations': {}}
    if not uhid and not ip_number:
        return {'testdetails': [], 'auto_blood_investigations': {}}

    local_client = None
    if client is None:
        local_client = MongoClient(os.getenv('GLOBAL_DB_HOST'))
        client = local_client

    try:
        diag_db = client['Diagnostics']
        hms_db = client['HMS']
        core_hmsbarcode = diag_db['core_hmsbarcode']
        core_testvalue = diag_db['core_testvalue']
        core_mbtestvalue = diag_db['core_mbtestvalue']
        core_testdetails = diag_db['core_testdetails']

        barcode_docs = []
        seen_barcodes = set()

        # Query candidates for UHID & IP Number
        if not ip_only:
            candidates = []
            if uhid:
                u_clean = str(uhid).strip()
                if u_clean:
                    candidates.append(u_clean)
                    if '/' in u_clean:
                        suffix = u_clean.split('/')[-1]
                        if suffix and suffix != u_clean:
                            candidates.append(suffix)

            for cand in candidates:
                for b in core_hmsbarcode.find({'patient_id': cand}).sort('created_date', -1):
                    bc = b.get('barcode')
                    if bc and bc not in seen_barcodes:
                        seen_barcodes.add(bc)
                        barcode_docs.append(b)

        if ip_number:
            ip_clean = str(ip_number).strip()
            if ip_clean:
                for b in core_hmsbarcode.find({'ipnumber': ip_clean}).sort('created_date', -1):
                    bc = b.get('barcode')
                    if bc and bc not in seen_barcodes:
                        seen_barcodes.add(bc)
                        barcode_docs.append(b)

        # Also check hospital_investbilling for any linked investigation bills
        try:
            invest_q = []
            if not ip_only and uhid:
                invest_q.append({'uhid': str(uhid).strip()})
            if ip_number:
                invest_q.append({'ipNumber': str(ip_number).strip()})
            if invest_q:
                invest_bills = list(hms_db['hospital_investbilling'].find(
                    {'$or': invest_q},
                    {'investBillNo': 1, 'billNumber': 1, '_id': 0}
                ))
                b_nos = [b.get('investBillNo') or b.get('billNumber') for b in invest_bills if b.get('investBillNo') or b.get('billNumber')]
                for b_no in b_nos:
                    for b in core_hmsbarcode.find({'billnumber': b_no}).sort('created_date', -1):
                        bc = b.get('barcode')
                        if bc and bc not in seen_barcodes:
                            seen_barcodes.add(bc)
                            barcode_docs.append(b)
        except Exception:
            pass

        results = []
        auto_blood = {}
        hb_val = ''
        wbc_val = ''
        plt_val = ''
        urea_val = ''
        creat_val = ''

        for b_doc in barcode_docs:
            bc = b_doc.get('barcode')
            if not bc:
                continue
            bc_created = b_doc.get('created_date') or b_doc.get('date')
            formatted_date = ''
            if hasattr(bc_created, 'strftime'):
                formatted_date = bc_created.strftime('%d/%m/%Y %I:%M %p')
            elif bc_created:
                formatted_date = str(bc_created)

            # 1. Standard tests (core_testvalue)
            for tv in core_testvalue.find({'barcode': bc}):
                raw = tv.get('testdetails', '[]')
                details = json.loads(raw) if isinstance(raw, str) else (raw or [])
                if not isinstance(details, list):
                    continue

                for test in details:
                    test_id = test.get('test_id')
                    device_id = test.get('device_id', 'N/A')
                    parameters = test.get('parameters', [])
                    approve_by = test.get('approve_by', '')
                    approve_time = test.get('approve_time') or formatted_date
                    verified_by = test.get('verified_by', '')
                    dispatch_time = test.get('dispatch_time', '')
                    comment = test.get('comment', '')
                    remarks = test.get('remarks', '')
                    is_approved = bool(test.get('approve') is True)

                    core_test = core_testdetails.find_one({'test_id': test_id}) if test_id else None
                    testname = (core_test.get('test_name') if core_test else None) or test.get('testname') or 'Diagnostic Test'
                    department = (core_test.get('department') if core_test else None) or test.get('department') or 'Diagnostics'
                    specimen_type = (core_test.get('specimen_type') if core_test else None) or test.get('specimen_type') or ''
                    nabl = bool(core_test.get('NABL', False)) if core_test else False

                    parsed_params = []
                    if parameters and len(parameters) > 0 and core_test:
                        for p_idx, p_val in enumerate(parameters):
                            t_code = p_val.get('test_code')
                            val = p_val.get('value', '')
                            p_def = _get_param_from_core_test(core_test, device_id, test_code=t_code, param_index=p_idx)
                            if p_def:
                                p_name = p_def.get('test_name') or p_val.get('name') or t_code or ''
                                p_unit = p_def.get('unit', '') or ''
                                p_ref = p_def.get('reference_range', '') or ''
                                p_method = p_def.get('method', '') or ''
                                p_com = p_val.get('comment', '') or ''
                            else:
                                p_name = p_val.get('name') or t_code or 'Parameter'
                                p_unit = p_val.get('unit', '') or ''
                                p_ref = p_val.get('reference_range', '') or ''
                                p_method = p_val.get('method', '') or ''
                                p_com = p_val.get('comment', '') or ''

                            val_str = str(val) if val is not None else ''
                            parsed_params.append({
                                'name': p_name,
                                'test_code': t_code or '',
                                'value': val_str,
                                'unit': p_unit,
                                'reference_range': p_ref,
                                'method': p_method,
                                'comment': p_com
                            })

                            # Check for blood investigation matching
                            p_lower = p_name.lower()
                            t_code_lower = str(t_code or '').lower()
                            if not hb_val and ('haemoglobin' in p_lower or 'hemoglobin' in p_lower or t_code_lower == 'hgb' or p_lower == 'hb'):
                                hb_val = f'{val_str} {p_unit}'.strip()
                            if not wbc_val and ('wbc' in p_lower or 'total wbc' in p_lower):
                                wbc_val = f'{val_str} {p_unit}'.strip()
                            if not plt_val and ('platelet' in p_lower or 'plt' in t_code_lower):
                                plt_val = f'{val_str} {p_unit}'.strip()
                            if not urea_val and ('urea' in p_lower or 'bun' in p_lower):
                                urea_val = f'{val_str} {p_unit}'.strip()
                            if not creat_val and ('creatinine' in p_lower or 'creat' in p_lower):
                                creat_val = f'{val_str} {p_unit}'.strip()

                    elif parameters and len(parameters) > 0:
                        for p_val in parameters:
                            val_str = str(p_val.get('value', '')) if p_val.get('value') is not None else ''
                            p_name = p_val.get('name') or p_val.get('test_code') or 'Parameter'
                            p_unit = p_val.get('unit', '') or ''
                            parsed_params.append({
                                'name': p_name,
                                'test_code': p_val.get('test_code', '') or '',
                                'value': val_str,
                                'unit': p_unit,
                                'reference_range': p_val.get('reference_range', '') or '',
                                'method': p_val.get('method', '') or '',
                                'comment': p_val.get('comment', '') or ''
                            })
                            p_lower = p_name.lower()
                            if not hb_val and ('haemoglobin' in p_lower or 'hemoglobin' in p_lower or p_lower == 'hb'):
                                hb_val = f'{val_str} {p_unit}'.strip()
                            if not urea_val and 'urea' in p_lower:
                                urea_val = f'{val_str} {p_unit}'.strip()
                            if not creat_val and 'creatinine' in p_lower:
                                creat_val = f'{val_str} {p_unit}'.strip()

                    elif test.get('value') is not None and str(test.get('value')).strip() != '':
                        val_str = str(test.get('value')).strip()
                        t_code = test.get('test_code')
                        p_def = _get_param_from_core_test(core_test, device_id, test_code=t_code, param_index=0) if core_test else None
                        param_name = (p_def.get('test_name') if p_def else None) or testname
                        unit = (p_def.get('unit') if p_def else None) or (core_test.get('unit') if core_test else '') or ''
                        ref_range = (p_def.get('reference_range') if p_def else None) or (core_test.get('reference_range') if core_test else '') or ''
                        method = (p_def.get('method') if p_def else None) or (core_test.get('method') if core_test else '') or ''
                        parsed_params.append({
                            'name': param_name,
                            'test_code': t_code or '',
                            'value': val_str,
                            'unit': unit,
                            'reference_range': ref_range,
                            'method': method,
                            'comment': test.get('comment', '') or ''
                        })
                        t_lower = testname.lower()
                        if 'hiv' in t_lower and 'HIV' not in auto_blood:
                            auto_blood['HIV'] = val_str
                        if ('hbsag' in t_lower or 'hepatitis b' in t_lower) and 'HBsAg' not in auto_blood:
                            auto_blood['HBsAg'] = val_str
                        if ('hcv' in t_lower or 'anti hcv' in t_lower) and 'ANTI HCV' not in auto_blood:
                            auto_blood['ANTI HCV'] = val_str

                    # Check test name level viral markers
                    t_lower = testname.lower()
                    if 'hiv' in t_lower and 'HIV' not in auto_blood:
                        p_res = parsed_params[0]['value'] if parsed_params else 'Non-Reactive'
                        auto_blood['HIV'] = p_res
                    if ('hbsag' in t_lower or 'hepatitis b' in t_lower) and 'HBsAg' not in auto_blood:
                        p_res = parsed_params[0]['value'] if parsed_params else 'Non-Reactive'
                        auto_blood['HBsAg'] = p_res
                    if ('hcv' in t_lower or 'anti hcv' in t_lower) and 'ANTI HCV' not in auto_blood:
                        p_res = parsed_params[0]['value'] if parsed_params else 'Non-Reactive'
                        auto_blood['ANTI HCV'] = p_res

                    results.append({
                        'barcode': bc,
                        'test_id': test_id,
                        'testname': testname,
                        'department': department,
                        'specimen_type': specimen_type,
                        'date': formatted_date,
                        'test_date': str(approve_time or formatted_date),
                        'approve_time': str(approve_time or ''),
                        'approve_by': approve_by,
                        'verified_by': verified_by,
                        'is_approved': is_approved,
                        'NABL': nabl,
                        'comment': comment,
                        'remarks': remarks,
                        'parameters': parsed_params,
                        'is_microbiology': False
                    })

            # 2. Microbiology tests (core_mbtestvalue)
            for mb in core_mbtestvalue.find({'barcode': bc}):
                raw = mb.get('testdetails', '[]')
                details = json.loads(raw) if isinstance(raw, str) else (raw or [])
                if not isinstance(details, list):
                    continue
                for test in details:
                    test_id = test.get('test_id')
                    core_test = core_testdetails.find_one({'test_id': test_id}) if test_id else None
                    testname = (core_test.get('test_name') if core_test else None) or test.get('testname') or 'Microbiology Test'
                    department = (core_test.get('department') if core_test else None) or 'Microbiology'
                    results.append({
                        'barcode': bc,
                        'test_id': test_id,
                        'testname': testname,
                        'department': department,
                        'specimen_type': test.get('specimen_type', 'Specimen'),
                        'date': formatted_date,
                        'test_date': str(test.get('approve_time') or formatted_date),
                        'approve_time': str(test.get('approve_time') or ''),
                        'approve_by': test.get('approve_by', ''),
                        'verified_by': test.get('verified_by', ''),
                        'is_approved': bool(test.get('approve') is True),
                        'comment': test.get('comment', ''),
                        'remarks': test.get('remarks', ''),
                        'parameters': test.get('parameters', []),
                        'is_microbiology': True
                    })

        # Set compound blood values
        if hb_val:
            auto_blood['HB'] = hb_val
        if urea_val and creat_val:
            auto_blood['UREA/CREATININE'] = f'Urea: {urea_val}, Creatinine: {creat_val}'
        elif urea_val:
            auto_blood['UREA/CREATININE'] = f'Urea: {urea_val}'
        elif creat_val:
            auto_blood['UREA/CREATININE'] = f'Creatinine: {creat_val}'

        if hb_val or wbc_val or plt_val:
            cbc_parts = []
            if hb_val: cbc_parts.append(f'Hb: {hb_val}')
            if wbc_val: cbc_parts.append(f'TC: {wbc_val}')
            if plt_val: cbc_parts.append(f'PLT: {plt_val}')
            auto_blood['CBC'] = ', '.join(cbc_parts)

        # Sort with most recent tests first
        results.sort(key=lambda x: str(x.get('test_date') or x.get('date') or ''), reverse=True)

        return {'testdetails': results, 'auto_blood_investigations': auto_blood}

    except Exception as e:
        print(f"Error fetching diagnostic lab results: {e}")
        return {'testdetails': [], 'auto_blood_investigations': {}}

    finally:
        if local_client:
            local_client.close()


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def dialysis_patient_details(request):

    uhid      = request.GET.get('uhid')
    ip_number = request.GET.get('ip_number')
    mobile    = request.GET.get('mobile')
    name      = request.GET.get('name')

    # =========================================================
    # STEP 1 : FILTER PATIENT
    # =========================================================
    patients = Patient.objects.none()

    if uhid:
        clean_uhid = str(uhid).strip()
        if clean_uhid:
            uhid_cond = (
                Q(uhid__iexact=clean_uhid) |
                Q(uhid__iendswith=clean_uhid) |
                Q(uhid__iendswith=f'/{clean_uhid}') |
                Q(uhid__icontains=clean_uhid)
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
                if len(clean_uhid) == 10:
                    uhid_cond |= (Q(mobilePhone__icontains=clean_uhid) | Q(mobilePhone__iendswith=clean_uhid))

            patients = Patient.objects.filter(uhid_cond)

    elif ip_number:
        clean_ip = str(ip_number).strip()
        if clean_ip:
            patients = Patient.objects.filter(ip_number=clean_ip)

    elif mobile:
        mobile_str = str(mobile).strip()
        digits_only = re.sub(r'\D', '', mobile_str)
        ten_digit = digits_only
        if len(digits_only) == 12 and digits_only.startswith('91'):
            ten_digit = digits_only[2:]
        elif len(digits_only) == 11 and digits_only.startswith('0'):
            ten_digit = digits_only[1:]
        elif len(digits_only) > 10:
            ten_digit = digits_only[-10:]

        mobile_q = Q(mobilePhone__icontains=mobile_str) | Q(mobilePhone=mobile_str)
        if ten_digit:
            mobile_q |= (
                Q(mobilePhone__icontains=ten_digit) |
                Q(mobilePhone=ten_digit) |
                Q(mobilePhone=f"+91{ten_digit}") |
                Q(mobilePhone=f"+91 {ten_digit}") |
                Q(mobilePhone=f"0{ten_digit}")
            )
        patients = Patient.objects.filter(mobile_q)

    elif name:
        name_str = str(name).strip()
        if name_str:
            clean_digits = re.sub(r'\D', '', name_str)
            name_q = Q(firstName__icontains=name_str) | Q(lastName__icontains=name_str)
            if clean_digits:
                name_q |= Q(mobilePhone__icontains=clean_digits)
            patients = Patient.objects.filter(name_q)

    else:
        patients = Patient.objects.all()

    # Apply name filter if supplied alongside uhid/ip/mobile
    if name and uhid:
        name_str = str(name).strip()
        if name_str:
            clean_digits = re.sub(r'\D', '', name_str)
            name_q = Q(firstName__icontains=name_str) | Q(lastName__icontains=name_str)
            if clean_digits:
                name_q |= Q(mobilePhone__icontains=clean_digits)
            patients = patients.filter(name_q)

    patients = patients.order_by('-id')[:50]

    # =========================================================
    # STEP 2 : MONGODB CONNECTION
    # =========================================================
    client = MongoClient(os.getenv("GLOBAL_DB_HOST"))

    global_db = client["Global"]
    hms_db    = client["HMS"]

    employee_collection = global_db["backend_diagnostics_profile"]

    insurance_collection = hms_db["hospital_insuranceprovider"]

    # =========================================================
    # STEP 3 : SERIALIZE PATIENT DATA
    # =========================================================
    serializer = PatientSerializer(patients, many=True)

    patient_data = serializer.data

    # =========================================================
    # STEP 4 : ADD BILLING + COMPANY NAME
    # =========================================================
    for patient in patient_data:

        patient_id = int(patient["id"])

        # -----------------------------------------------------
        # COMPANY NAME
        # -----------------------------------------------------
        company_code = patient.get("company_code")

        company_data = insurance_collection.find_one({
            "company_code": company_code
        })

        patient["company_name"] = (
            company_data.get("company_name")
            if company_data else None
        )

        # -----------------------------------------------------
        # BILLING DETAILS
        # -----------------------------------------------------
        billings = Billing.objects.filter(patient_id=patient_id)

        billing_list = []

        for bill in billings:

            doctor_id = bill.doctor_id

            employee = employee_collection.find_one({
                "employeeId": doctor_id
            })

            doctor_name = (
                employee["employeeName"]
                if employee else None
            )

            billing_list.append({
                "bill_number": bill.bill_number,
                "doctor_id": doctor_id,
                "doctor_name": doctor_name,
                "total_fees": str(bill.total_fees),
                "payment_status": bill.payment_status,
                "billed_date": bill.billed_date,
            })

        patient["billing"] = billing_list

        p_uhid = patient.get("uhid")
        p_ip = patient.get("ip_number")

        # -----------------------------------------------------
        # ADMISSION STATUS (hospital_admission)
        # -----------------------------------------------------
        admission_collection = hms_db["hospital_admission"]
        is_admitted = False
        adm_ip = ""
        adm_insurance = ""
        try:
            if p_uhid:
                adm_doc = admission_collection.find_one({"uhid": p_uhid, "is_admitted": True})
                if not adm_doc:
                    adm_doc = admission_collection.find_one({"uhid": p_uhid}, sort=[("_id", -1)])
                if adm_doc:
                    is_admitted = bool(adm_doc.get("is_admitted", False))
                    adm_ip = adm_doc.get("ipNumber") or adm_doc.get("ip_number") or ""
                    adm_ins_raw = adm_doc.get("insurance_company") or adm_doc.get("company_name") or ""
                    adm_comp_code = adm_doc.get("company_code") or ""
                    if not adm_ins_raw and adm_comp_code:
                        comp_lookup = insurance_collection.find_one({"company_code": adm_comp_code})
                        if comp_lookup:
                            adm_ins_raw = comp_lookup.get("company_name") or adm_comp_code
                        else:
                            adm_ins_raw = adm_comp_code
                    if not adm_ins_raw and str(adm_doc.get("customer_type", "")).lower() == "insurance":
                        adm_ins_raw = "INSURANCE"
                    adm_insurance = adm_ins_raw or ""
        except Exception as e:
            print(f"Error checking admission status for {p_uhid}: {e}")

        patient["is_admitted"] = is_admitted
        patient["admission_status"] = "ADMITTED" if is_admitted else "NOT ADMITTED"
        if is_admitted and adm_ip:
            patient["ip_number"] = adm_ip
        elif adm_ip and not patient.get("ip_number"):
            patient["ip_number"] = adm_ip
        if adm_insurance:
            patient["insurance_company"] = adm_insurance
            patient["insurance"] = adm_insurance
            if not patient.get("company_name"):
                patient["company_name"] = adm_insurance
        else:
            patient["insurance_company"] = patient.get("company_name") or patient.get("insurance") or ""

        # -----------------------------------------------------
        # DIAGNOSTIC LAB REPORTS / INVESTIGATIONS (Diagnostics DB)
        # Filter strictly by currently admitted IP number (is_admitted: True)
        # -----------------------------------------------------
        include_lab = (len(patient_data) <= 2) or (request.GET.get('include_lab') == 'true')
        if include_lab and is_admitted and adm_ip:
            try:
                diag_res = fetch_patient_diagnostic_lab_results(p_uhid, adm_ip, client=client, ip_only=True)
                patient["lab_reports"] = diag_res.get("testdetails", [])
                patient["testdetails"] = diag_res.get("testdetails", [])
                patient["auto_blood_investigations"] = diag_res.get("auto_blood_investigations", {})
            except Exception as e:
                print(f"Error attaching lab results for patient {p_uhid}: {e}")
                patient["lab_reports"] = []
                patient["testdetails"] = []
                patient["auto_blood_investigations"] = {}
        else:
            patient["lab_reports"] = []
            patient["testdetails"] = []
            patient["auto_blood_investigations"] = {}

    client.close()

    # Check if this patient already has a dialysis discharge summary saved today
    today = timezone.localdate()
    saved_today = False
    if uhid:
        saved_today = DialysisDischargeSummary.objects.filter(
            uhid__iexact=str(uhid).strip(),
            date=today
        ).exists()

    # =========================================================
    # STEP 5 : RESPONSE
    # =========================================================
    return Response({
        "success": True,
        "already_saved_today": saved_today,
        "data": patient_data
    }, status=status.HTTP_200_OK)





from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework import status

import json

from ..serializers import DialysisDischargeSummarySerializer


@api_view(["POST", "PUT", "PATCH"])
@permission_classes([HasRoleAndDataPermission])
def create_dialysis_discharge_summary(request):

    try:

        data = request.data

        # ============================================
        # AUTH VALUES
        # ============================================

        hospital_code = data.get("auth-hospital-code")
        branch_code   = data.get("auth-branch-code")
        outlet_code   = data.get("auth-outlet-code")
        employee_id   = data.get("auth-user-id")

        # ============================================
        # REQUIRED FIELD VALIDATION
        # ============================================

        required_fields = [
            "name",
            "age",
            "gender",
            "uhid",
            "consultant",
            "date_of_first_dialysis",
            "date_of_last_dialysis",
        ]

        missing_fields = [
            field for field in required_fields
            if not data.get(field)
        ]

        if missing_fields:

            return Response(
                {
                    "success": False,
                    "status_code": 400,
                    "message": "Required fields are missing",
                    "missing_fields": missing_fields,
                    "data": None
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # ============================================
        # PAYLOAD
        # ============================================

        icd_val = data.get("icd") or data.get("id_no")
        raw_advice = data.get("advice_on_discharge")
        if isinstance(raw_advice, str):
            raw_s = raw_advice.strip()
            if raw_s.startswith("[") and raw_s.endswith("]"):
                try:
                    parsed_advice = json.loads(raw_s)
                except Exception:
                    parsed_advice = raw_advice
            else:
                parsed_advice = raw_advice
        elif isinstance(raw_advice, list):
            parsed_advice = raw_advice
        else:
            parsed_advice = str(raw_advice or "")

        raw_hd = data.get("hd_sessions") if data.get("hd_sessions") is not None else data.get("hdsessions")
        if isinstance(raw_hd, str):
            raw_s = raw_hd.strip()
            if raw_s.startswith("[") and raw_s.endswith("]"):
                try:
                    parsed_hd = json.loads(raw_s)
                except Exception:
                    parsed_hd = raw_hd
            else:
                parsed_hd = raw_hd
        elif isinstance(raw_hd, list):
            parsed_hd = raw_hd
        else:
            parsed_hd = str(raw_hd or "")

        raw_comp = data.get("complications_during_hd") if data.get("complications_during_hd") is not None else data.get("complications")
        if isinstance(raw_comp, str):
            raw_s = raw_comp.strip()
            if raw_s.startswith("[") and raw_s.endswith("]"):
                try:
                    parsed_comp = json.loads(raw_s)
                except Exception:
                    parsed_comp = raw_comp
            else:
                parsed_comp = raw_comp
        elif isinstance(raw_comp, list):
            parsed_comp = raw_comp
        else:
            parsed_comp = str(raw_comp or "")

        payload = {
            "name":       data.get("name"),
            "age":        data.get("age"),
            "gender":     data.get("gender"),

            "uhid":       data.get("uhid"),
            "ip_number":  data.get("ip_number") or data.get("ipNumber") or "",
            "consultant": data.get("consultant"),
            "icd":        icd_val,
            "id_no":      icd_val,
            "insurance":  data.get("insurance", ""),

            "address":   data.get("address"),
            "diagnosis": data.get("diagnosis"),
            "date":      data.get("date") or timezone.localdate().isoformat(),

            "date_of_first_dialysis": data.get("date_of_first_dialysis"),
            "date_of_last_dialysis":  data.get("date_of_last_dialysis"),

            "blood_investigations":
                json.loads(data.get("blood_investigations"))
                if isinstance(data.get("blood_investigations"), str) and str(data.get("blood_investigations")).strip().startswith("[")
                else data.get("blood_investigations", []),

            "hd_sessions":            parsed_hd,
            "complications_during_hd": parsed_comp,

            "condition_on_discharge": data.get("condition_on_discharge"),

            "advice_on_discharge": parsed_advice,

            "next_hd_session_on": data.get("next_hd_session_on"),
        }

        # ============================================
        # CHECK IF ALREADY SAVED FOR THIS DATE
        # ============================================
        today_date = timezone.localdate()
        target_date_str = payload.get("date")
        if target_date_str:
            try:
                target_date = _datetime.strptime(str(target_date_str)[:10], "%Y-%m-%d").date()
            except Exception:
                target_date = today_date
        else:
            target_date = today_date

        is_edit = request.method in ("PUT", "PATCH") or bool(data.get("is_edit"))
        record_id = data.get("record_id") or data.get("id")

        existing_today = None
        if is_edit and record_id:
            try:
                existing_today = DialysisDischargeSummary.objects.filter(id=int(record_id)).first()
            except Exception:
                existing_today = None
        if not existing_today:
            existing_today = DialysisDischargeSummary.objects.filter(
                uhid__iexact=str(payload["uhid"]).strip(),
                date=target_date
            ).first()

        if is_edit:
            if not existing_today:
                return Response(
                    {
                        "success": False,
                        "status_code": 404,
                        "message": f"Dialysis discharge summary not found for UHID {payload['uhid']} on {target_date}.",
                        "data": None
                    },
                    status=status.HTTP_404_NOT_FOUND
                )
            # Lab investigations cannot be edited in Edit mode — preserve existing blood_investigations
            edit_payload = {k: v for k, v in payload.items() if k != "blood_investigations"}
            serializer = DialysisDischargeSummarySerializer(existing_today, data=edit_payload, partial=True)
            if serializer.is_valid():
                serializer.save(
                    lastmodified_by=employee_id,
                    lastmodified_date=timezone.now(),
                )
                return Response(
                    {
                        "success": True,
                        "status_code": 200,
                        "message": f"Dialysis discharge summary for {existing_today.name} updated successfully.",
                        "data": serializer.data
                    },
                    status=status.HTTP_200_OK
                )
            first_field, first_msgs = next(iter(serializer.errors.items()))
            first_msg = first_msgs[0] if isinstance(first_msgs, list) else str(first_msgs)
            return Response(
                {
                    "success": False,
                    "status_code": 400,
                    "message": f"Validation failed — {first_field}: {first_msg}",
                    "errors": serializer.errors,
                    "data": None
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        if existing_today:
            return Response(
                {
                    "success": False,
                    "status_code": 400,
                    "message": f"Dialysis discharge summary for {payload['name']} (UHID: {payload['uhid']}) has already been saved for {target_date}. Duplicate summary cannot be created for the same date.",
                    "data": None
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # ============================================
        # SERIALIZER
        # ============================================

        serializer = DialysisDischargeSummarySerializer(data=payload)

        # ============================================
        # SUCCESS RESPONSE
        # ============================================

        if serializer.is_valid():

            serializer.save(
                hospital_code=hospital_code,
                branch_code=branch_code,
                outlet_code=outlet_code,
                created_by=employee_id,
                lastmodified_by=employee_id,
            )

            return Response(
                {
                    "success": True,
                    "status_code": 201,
                    "message": f"Dialysis discharge summary for {payload['name']} created successfully.",
                    "data": serializer.data
                },
                status=status.HTTP_201_CREATED
            )

        # ============================================
        # VALIDATION ERROR RESPONSE
        # ============================================

        # Flatten the first error into a readable sentence
        first_field, first_msgs = next(iter(serializer.errors.items()))
        first_msg = first_msgs[0] if isinstance(first_msgs, list) else str(first_msgs)

        return Response(
            {
                "success": False,
                "status_code": 400,
                "message": f"Validation failed — {first_field}: {first_msg}",
                "errors": serializer.errors,
                "data": None
            },
            status=status.HTTP_400_BAD_REQUEST
        )

    # ============================================
    # JSON ERROR
    # ============================================

    except json.JSONDecodeError as e:

        return Response(
            {
                "success": False,
                "status_code": 400,
                "message": "Invalid JSON format in request data.",
                "error": str(e),
                "data": None
            },
            status=status.HTTP_400_BAD_REQUEST
        )

    # ============================================
    # SERVER ERROR
    # ============================================

    except Exception as e:

        return Response(
            {
                "success": False,
                "status_code": 500,
                "message": "An unexpected error occurred. Please try again or contact support.",
                "error": str(e),
                "data": None
            },
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )


# ─────────────────────────────────────────────────────────────────────────────


from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework import status
from datetime import datetime
from ..models import DialysisDischargeSummary
from ..serializers import DialysisDischargeSummarySerializer


@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def Print_dialysis_dischargesummary(request):

    data        = request.data
    employee_id = data.get("auth-user-id")

    # ─── AUTH CODES ───────────────────────────────────────────
    hospital_code = data.get("auth-hospital-code")
    branch_code   = data.get("auth-branch-code")
    outlet_code   = data.get("auth-outlet-code")

    # ─── QUERY PARAMS ─────────────────────────────────────────
    from_date_str = request.query_params.get("from_date", "").strip()
    to_date_str   = request.query_params.get("to_date",   "").strip()

    # ─── VALIDATION ───────────────────────────────────────────
    if not from_date_str or not to_date_str:
        return Response(
            {"status": "error", "message": "Both 'from_date' and 'to_date' are required (YYYY-MM-DD)."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        from_date = datetime.strptime(from_date_str, "%Y-%m-%d").date()
        to_date   = datetime.strptime(to_date_str,   "%Y-%m-%d").date()
    except ValueError:
        return Response(
            {"status": "error", "message": "Invalid date format. Use YYYY-MM-DD."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if from_date > to_date:
        return Response(
            {"status": "error", "message": "'from_date' cannot be later than 'to_date'."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    
    print("AUTH:", hospital_code, branch_code, outlet_code)
    print("DATES:", from_date, to_date)
    print("ALL RECORDS:", DialysisDischargeSummary.objects.filter(
        hospital_code=hospital_code, branch_code=branch_code, outlet_code=outlet_code
    ).values("uhid", "date"))

    # ─── QUERYSET ─────────────────────────────────────────────
    try:
        queryset = DialysisDischargeSummary.objects.filter(
            hospital_code = hospital_code,
            branch_code   = branch_code,
            outlet_code   = outlet_code,
            date__gte     = from_date,
            date__lte     = to_date,
        ).order_by("-date")

    except Exception as e:
        return Response(
            {"status": "error", "message": f"Database error: {str(e)}"},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    # ─── EMPTY RESULT ─────────────────────────────────────────
    if not queryset.exists():
        return Response(
            {
                "status":  "success",
                "message": "No records found for the selected date range.",
                "count":   0,
                "data":    [],
            },
            status=status.HTTP_200_OK,
        )

    # ─── SERIALIZE & RETURN ───────────────────────────────────
    serializer = DialysisDischargeSummarySerializer(queryset, many=True)
    summary_data = serializer.data

    try:
        diag_client = MongoClient(os.getenv("GLOBAL_DB_HOST"))
        for rec in summary_data:
            rec_uhid = rec.get("uhid")
            if rec_uhid:
                rec_diag = fetch_patient_diagnostic_lab_results(rec_uhid, client=diag_client)
                rec["lab_reports"] = rec_diag.get("testdetails", [])
                rec["testdetails"] = rec_diag.get("testdetails", [])
        diag_client.close()
    except Exception as e:
        print(f"Error enriching dialysis summary print with lab results: {e}")

    return Response(
        {
            "status":  "success",
            "message": "Records fetched successfully.",
            "count":   queryset.count(),
            "data":    summary_data,
        },
        status=status.HTTP_200_OK,
    )


# ─────────────────────────────────────────────────────────────────────────────
# WHATSAPP DISCHARGE NEXT VISIT REMINDERS
# ─────────────────────────────────────────────────────────────────────────────

def get_discharge_visit_template_name():
    from pathlib import Path
    from dotenv import load_dotenv
    env_path = Path(__file__).resolve().parent.parent.parent / '.env'
    if env_path.exists():
        load_dotenv(env_path, override=True)
    return (os.getenv("BOTIFY_DISCHARGE_VISIT_TEMPLATE_NAME") or os.getenv("BOTIFY_VISIT_REMINDER_TEMPLATE_NAME") or "discharge_nextvisit_reminder").strip()


def send_whatsapp_discharge_visit_reminder(uhid, patient_name, phone, next_visit_date_val, doctor_name="", force=False, ip_number="", bill_no="", discharge_id=None):
    """
    Sends WhatsApp Next Visit Reminder using Botify API.
    Template: discharge_nextvisit_reminder
    Variables:
      {{1}} = Patient Name
      {{2}} = Next Visit Date (DD/MM/YYYY)
      {{3}} = Consulting Doctor
    Logs outcome only in dedicated PatientNextVisitLog model.
    """
    clean_phone = re.sub(r'\D', '', str(phone or ''))
    if len(clean_phone) == 10:
        clean_phone = f"91{clean_phone}"

    template_name = get_discharge_visit_template_name()
    botify_apikey = (os.getenv("BOTIFY_API_KEY") or "").strip()

    # Formatted visit date string (e.g. 30/08/2026)
    formatted_visit_date = ""
    iso_visit_date = ""
    d_obj = None
    if isinstance(next_visit_date_val, (_date, _datetime)):
        d_obj = next_visit_date_val if isinstance(next_visit_date_val, _date) else next_visit_date_val.date()
        formatted_visit_date = d_obj.strftime('%d/%m/%Y')
        iso_visit_date = d_obj.strftime('%Y-%m-%d')
    elif isinstance(next_visit_date_val, str) and next_visit_date_val.strip():
        s = next_visit_date_val.strip()[:10]
        try:
            d_obj = _datetime.strptime(s, '%Y-%m-%d').date()
            formatted_visit_date = d_obj.strftime('%d/%m/%Y')
            iso_visit_date = d_obj.strftime('%Y-%m-%d')
        except Exception:
            formatted_visit_date = s
            iso_visit_date = s

    if not clean_phone or len(clean_phone) < 10:
        err_msg = f"Invalid mobile phone number: '{phone}' for patient {patient_name} (UHID: {uhid})"
        logger.warning(err_msg)
        try:
            PatientNextVisitLog.objects.create(
                uhid=str(uhid or ''),
                ip_number=str(ip_number or ''),
                patient_name=str(patient_name or uhid or ''),
                type="WhatsApp",
                sender=os.getenv("WHATSAPP_SENDER_NUMBER", "WhatsApp API"),
                recipient=str(phone or ''),
                status="Failed",
                details=err_msg,
                template_name=template_name,
                created_by="system",
                branch_code="SHB001",
                hospital_code="SH001"
            )
        except Exception as log_ex:
            logger.error(f"Error logging failed PatientNextVisitLog: {str(log_ex)}")
        return {"success": False, "error": err_msg}

    # Duplicate check in PatientNextVisitLog: prevent sending multiple times for the same visit date
    if not force:
        try:
            already_sent = PatientNextVisitLog.objects.filter(
                uhid=str(uhid or ''),
                status="Success",
                details__icontains=str(formatted_visit_date)
            ).exists()

            if not already_sent and iso_visit_date:
                already_sent = PatientNextVisitLog.objects.filter(
                    uhid=str(uhid or ''),
                    status="Success",
                    details__icontains=str(iso_visit_date)
                ).exists()

            if already_sent:
                msg = f"Visit reminder already sent previously for patient {patient_name} ({uhid}) for visit on {formatted_visit_date}"
                logger.info(msg)
                return {"success": True, "skipped": True, "message": msg}
        except Exception as dup_ex:
            logger.warning(f"Duplicate check warning: {str(dup_ex)}")

    if botify_apikey.startswith("Bearer "):
        clean_api_key = botify_apikey[7:].strip()
        auth_header = botify_apikey
    else:
        clean_api_key = botify_apikey
        auth_header = f"Bearer {botify_apikey}"

    botify_url = "https://login.botify.in/api/whatsapp/external"
    headers = {
        "Authorization": auth_header,
        "Content-Type": "application/json"
    }

    p_name = str(patient_name or uhid or "Valued Patient").strip()
    doc_name = str(doctor_name or "Consulting Doctor").strip()

    # 3 parameters matching discharge_nextvisit_reminder: {{1}}=Name, {{2}}=Visit Date, {{3}}=Consulting Doctor
    template_data = [
        p_name,
        str(formatted_visit_date),
        doc_name
    ]

    components = [
        {
            "type": "body",
            "parameters": [
                {"type": "text", "text": str(p)} for p in template_data
            ]
        }
    ]

    body_payload = {
        "to": clean_phone,
        "type": "template",
        "templateName": template_name,
        "templateData": template_data,
        "components": components
    }

    try:
        r = requests.post(botify_url, json=body_payload, headers=headers, timeout=20)
        try:
            response_json = r.json()
            is_success = r.status_code in [200, 201] and (
                response_json.get("success") is True or
                response_json.get("status") in [True, "success", "200", 200] or
                response_json.get("result") == "success"
            )
        except ValueError:
            response_json = {}
            is_success = r.status_code in [200, 201]

        # Fallback if language is en_US
        if not is_success and "does not exist in en" in r.text:
            alt_lang_payload = {
                "to": clean_phone,
                "type": "template",
                "templateName": template_name,
                "templateData": template_data,
                "components": components,
                "language": {"code": "en_US"}
            }
            r_lang = requests.post(botify_url, json=alt_lang_payload, headers=headers, timeout=20)
            try:
                if r_lang.status_code in [200, 201] and (r_lang.json().get("success") is True or r_lang.json().get("status") in [True, "success", "200", 200]):
                    r = r_lang
                    response_json = r_lang.json()
                    is_success = True
            except Exception:
                pass

        # Fallback 1: 4-parameter template (legacy)
        if not is_success and "does not match the expected number of params" in r.text:
            alt4_template_data = [p_name, str(formatted_visit_date), doc_name, str(formatted_visit_date)]
            alt4_components = [{"type": "body", "parameters": [{"type": "text", "text": str(p)} for p in alt4_template_data]}]
            r_alt4 = requests.post(botify_url, json={
                "to": clean_phone,
                "type": "template",
                "templateName": template_name,
                "templateData": alt4_template_data,
                "components": alt4_components
            }, headers=headers, timeout=20)
            try:
                if r_alt4.status_code in [200, 201]:
                    r = r_alt4
                    response_json = r_alt4.json()
                    is_success = True
            except Exception:
                pass

        # Fallback 2: 2-parameter template
        if not is_success and "does not match the expected number of params" in r.text:
            alt2_template_data = [p_name, str(formatted_visit_date)]
            alt2_components = [{"type": "body", "parameters": [{"type": "text", "text": str(p)} for p in alt2_template_data]}]
            r_alt2 = requests.post(botify_url, json={
                "to": clean_phone,
                "type": "template",
                "templateName": template_name,
                "templateData": alt2_template_data,
                "components": alt2_components
            }, headers=headers, timeout=20)
            try:
                if r_alt2.status_code in [200, 201]:
                    r = r_alt2
                    response_json = r_alt2.json()
                    is_success = True
            except Exception:
                pass

        status_str = "Success" if is_success else "Failed"
        details_text = f"Discharge Next Visit Reminder for {formatted_visit_date} (Dr: {doc_name}). Botify Response: {r.text}"

        # Dedicated log entry for Discharge Next Visit
        PatientNextVisitLog.objects.create(
            uhid=str(uhid or ''),
            ip_number=str(ip_number or ''),
            patient_name=str(patient_name or uhid or ''),
            type="WhatsApp",
            sender=os.getenv("WHATSAPP_SENDER_NUMBER", "WhatsApp API"),
            recipient=clean_phone,
            status=status_str,
            details=details_text,
            template_name=template_name,
            created_by="system",
            branch_code="SHB001",
            hospital_code="SH001"
        )

        return {"success": is_success, "recipient": clean_phone, "response": response_json, "status_code": r.status_code}

    except Exception as e:
        err_text = f"Exception sending Discharge Visit Reminder WhatsApp to {clean_phone}: {str(e)}"
        logger.error(err_text)
        try:
            PatientNextVisitLog.objects.create(
                uhid=str(uhid or ''),
                ip_number=str(ip_number or ''),
                patient_name=str(patient_name or uhid or ''),
                type="WhatsApp",
                sender=os.getenv("WHATSAPP_SENDER_NUMBER", "WhatsApp API"),
                recipient=clean_phone,
                status="Failed",
                details=err_text,
                template_name=template_name,
                created_by="system",
                branch_code="SHB001",
                hospital_code="SH001"
            )
        except Exception:
            pass
        return {"success": False, "error": err_text}



def process_pending_discharge_visit_reminders(target_date=None, force=False):
    """
    Finds all DischargeBilling records where next_visit_date matches target_date (default: tomorrow, 1 day prior)
    and sends the WhatsApp next visit reminder.
    """
    if not target_date:
        tomorrow = timezone.now().date() + _dt_module.timedelta(days=1)
        target_date_str = tomorrow.strftime("%Y-%m-%d")
        target_date_obj = tomorrow
    else:
        if isinstance(target_date, str):
            target_date_str = target_date.strip()[:10]
            try:
                target_date_obj = _datetime.strptime(target_date_str, "%Y-%m-%d").date()
            except Exception:
                target_date_obj = None
        elif isinstance(target_date, (_date, _datetime)):
            target_date_obj = target_date if isinstance(target_date, _date) else target_date.date()
            target_date_str = target_date_obj.strftime("%Y-%m-%d")
        else:
            target_date_str = str(target_date)
            target_date_obj = None

    all_bills = list(DischargeBilling.objects.all())
    matching_bills = []

    for b in all_bills:
        if getattr(b, "is_cancelled", False):
            continue
        nvd = getattr(b, "next_visit_date", None)
        if not nvd:
            continue
        nvd_str = ""
        if isinstance(nvd, (_date, _datetime)):
            nvd_str = (nvd if isinstance(nvd, _date) else nvd.date()).strftime("%Y-%m-%d")
        elif isinstance(nvd, str):
            nvd_str = nvd.strip()[:10]

        if nvd_str == target_date_str:
            matching_bills.append(b)

    total_checked = len(matching_bills)
    reminders_sent = 0
    reminders_skipped = 0
    failed_sends = 0
    details_list = []

    for bill in matching_bills:
        uhid = bill.uhid or ""
        ip_num = bill.ip_number or ""
        doc_name = getattr(bill, "attending_doctor", "") or getattr(bill, "doctor_id", "") or ""
        bill_num = bill.bill_no or bill.estimate_number or ""

        # If doc_name is empty, check bill items
        if not doc_name:
            items_list = getattr(bill, "items", []) or []
            for itm in items_list:
                if isinstance(itm, dict) and itm.get("doctor"):
                    doc_name = itm.get("doctor")
                    break

        # If still empty, check Admission record
        if not doc_name and ip_num:
            try:
                adm = Admission.objects.filter(ipNumber=ip_num).first()
                if adm:
                    doc_name = adm.consultingDoctor or adm.admittingDoctor or ""
            except Exception:
                pass

        if doc_name:
            doc_name = str(doc_name).strip()
            if not doc_name.lower().startswith("dr.") and not doc_name.lower().startswith("dr "):
                doc_name = f"Dr. {doc_name}"
        else:
            doc_name = "Consulting Doctor"

        # Fetch mobilePhone directly from Patient model
        p_name = getattr(bill, "patient_name", "") or ""
        phone = ""

        if uhid:
            try:
                pat = Patient.objects.filter(uhid=uhid).first()
                if pat:
                    if not p_name:
                        p_name = f"{pat.firstName or ''} {pat.lastName or ''}".strip()
                    phone = getattr(pat, "mobilePhone", "") or getattr(pat, "home_phone", "") or ""
            except Exception as pat_ex:
                logger.warning(f"Error fetching Patient model for uhid {uhid}: {str(pat_ex)}")

        # Fallback to bill phone if still missing
        if not phone:
            phone = getattr(bill, "phone_number", "") or getattr(bill, "mobile_number", "") or ""

        res = send_whatsapp_discharge_visit_reminder(
            uhid=uhid,
            patient_name=p_name,
            phone=phone,
            next_visit_date_val=bill.next_visit_date,
            doctor_name=doc_name,
            force=force,
            ip_number=ip_num,
            bill_no=bill_num,
            discharge_id=bill.discharge_id
        )

        if res.get("skipped"):
            reminders_skipped += 1
        elif res.get("success"):
            reminders_sent += 1
        else:
            failed_sends += 1

        details_list.append({
            "discharge_id": bill.discharge_id,
            "bill_no": bill_num,
            "uhid": uhid,
            "patient_name": p_name,
            "phone": phone,
            "next_visit_date": target_date_str,
            "result": res
        })

    return {
        "success": True,
        "target_date": target_date_str,
        "total_patients_checked": total_checked,
        "reminders_sent": reminders_sent,
        "reminders_skipped": reminders_skipped,
        "failed_sends": failed_sends,
        "details": details_list
    }


@api_view(["POST", "GET"])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def send_discharge_visit_reminders_api(request):
    """
    API endpoint to trigger pending next visit reminder messages for a target date (default tomorrow).
    Body: { "date": "YYYY-MM-DD", "force": false }
    """
    target_date = request.data.get("date") or request.GET.get("date")
    force = bool(request.data.get("force") or request.GET.get("force") in [True, "true", "1"])

    results = process_pending_discharge_visit_reminders(target_date=target_date, force=force)
    return Response(results, status=status.HTTP_200_OK)


@api_view(["POST"])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def send_single_discharge_visit_reminder_api(request):
    """
    API endpoint to trigger a single next visit reminder WhatsApp message.
    Body: { "uhid": "...", "patient_name": "...", "phone": "...", "next_visit_date": "YYYY-MM-DD", "doctor_name": "...", "force": false }
    """
    data = request.data
    uhid = data.get("uhid") or ""
    ip_num = data.get("ip_number") or ""
    p_name = data.get("patient_name") or ""
    phone = data.get("phone") or data.get("mobile") or data.get("phone_number") or ""
    next_visit = data.get("next_visit_date") or data.get("date")
    doc_name = data.get("doctor_name") or data.get("attending_doctor") or ""
    bill_num = data.get("bill_no") or ""
    disc_id = data.get("discharge_id")
    force = bool(data.get("force", False))

    if not next_visit:
        return Response({"success": False, "error": "next_visit_date is required"}, status=status.HTTP_400_BAD_REQUEST)

    # Fetch directly from Patient model
    if uhid:
        try:
            pat = Patient.objects.filter(uhid=uhid).first()
            if pat:
                if not p_name:
                    p_name = f"{pat.firstName or ''} {pat.lastName or ''}".strip()
                if not phone:
                    phone = getattr(pat, "mobilePhone", "") or getattr(pat, "home_phone", "") or ""
        except Exception:
            pass

    res = send_whatsapp_discharge_visit_reminder(
        uhid=uhid,
        patient_name=p_name,
        phone=phone,
        next_visit_date_val=next_visit,
        doctor_name=doc_name,
        force=force,
        ip_number=ip_num,
        bill_no=bill_num,
        discharge_id=disc_id
    )

    return Response(res, status=status.HTTP_200_OK)


@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def patient_next_visit_logs_api(request):
    """
    Query log history from PatientNextVisitLog.
    Query params: uhid, from_date, to_date, status
    """
    uhid_f = request.GET.get("uhid")
    status_f = request.GET.get("status")
    from_date_str = request.GET.get("from_date")
    to_date_str = request.GET.get("to_date")

    logs = list(PatientNextVisitLog.objects.all().order_by("-created_date"))
    filtered = []

    for l in logs:
        if uhid_f and l.uhid != uhid_f:
            continue
        if status_f and l.status != status_f:
            continue
        if from_date_str:
            try:
                fd = _datetime.strptime(from_date_str[:10], "%Y-%m-%d").date()
                ld = l.created_date.date() if isinstance(l.created_date, _datetime) else l.created_date
                if ld < fd:
                    continue
            except Exception:
                pass
        if to_date_str:
            try:
                td = _datetime.strptime(to_date_str[:10], "%Y-%m-%d").date()
                ld = l.created_date.date() if isinstance(l.created_date, _datetime) else l.created_date
                if ld > td:
                    continue
            except Exception:
                pass
        filtered.append({
            "id": str(getattr(l, "id", "")),
            "uhid": l.uhid,
            "ip_number": l.ip_number,
            "patient_name": l.patient_name,
            "type": l.type,
            "recipient": l.recipient,
            "status": l.status,
            "details": l.details,
            "template_name": l.template_name,
            "created_date": l.created_date.isoformat() if hasattr(l.created_date, "isoformat") else str(l.created_date)
        })

    return Response({
        "success": True,
        "count": len(filtered),
        "data": filtered
    }, status=status.HTTP_200_OK)





@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def get_discharge_signatories(request):
    """
    Returns the resolved signatories for Discharge Billing:
    - Left side: Bill Prepared By (name + designation resolved from backend_diagnostics_Designation)
    - Right side: General Insurance Manager (profile with department: DEPT017 & designation: DESIG027)
    """
    created_by = (
        request.GET.get("created_by") or
        request.data.get("auth-user-id") or
        request.headers.get("auth-user-id") or
        request.headers.get("User-Id") or
        ""
    )
    prepared_by_name = _resolve_employee_name(created_by) if created_by else ""
    prepared_by_desig = _resolve_employee_designation(created_by) if created_by else ""
    mgr = _resolve_insurance_manager()

    return Response({
        "success": True,
        "data": {
            "prepared_by": {
                "id": str(created_by),
                "name": (prepared_by_name or "").upper(),
                "designation": prepared_by_desig.upper()
            },
            "manager": {
                "name": (mgr.get("name") or "").upper(),
                "designation": mgr.get("designation", "GENERAL INSURANCE MANAGER").upper()
            }
        }
    })


@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def get_discharge_requests(request):
    """
    List active admissions ready for discharge billing:
    is_admitted=True, ward_status='Sent for billing', not discharged/cancelled,
    and no active Billed record in hospital_dischargebilling.
    """
    ensure_discharge_indexes()
    client, db = get_hms_db()
    g_db = client["Global"]

    date_param = (request.GET.get("date") or "all").strip()
    search_param = (request.GET.get("search") or "").strip().lower()
    hospital_code = (request.GET.get("hospital_code") or "").strip()

    target_date_obj = None
    if date_param and date_param.lower() != "all":
        if date_param.lower() == "today":
            target_date_obj = _to_ist_dt(timezone.now()).date()
        else:
            for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"):
                try:
                    target_date_obj = _datetime.strptime(date_param[:10], fmt).date()
                    break
                except ValueError:
                    pass

    adm_query = {
        "is_admitted": True,
        "ward_status": "Sent for billing",
        "is_discharged": {"$ne": True},
        "is_cancelled": {"$ne": True},
    }
    if hospital_code:
        adm_query["hospital_code"] = hospital_code

    admissions = list(
        db["hospital_admission"].find(
            adm_query,
            {
                "uhid": 1,
                "ipNumber": 1,
                "admittingDoctor": 1,
                "consultingDoctor": 1,
                "admissionDateTime": 1,
                "lastmodified_date": 1,
                "created_date": 1,
                "customer_type": 1,
                "customerType": 1,
                "insurance_company": 1,
                "insuranceCompanyName": 1,
                "company_code": 1,
                "room_details": 1,
                "roomShitingDetails": 1,
                "ward_status": 1,
                "ward_status_history": 1,
                "age": 1,
                "age_type": 1,
            },
        )
    )

    if not admissions:
        return Response({"success": True, "count": 0, "data": []}, status=status.HTTP_200_OK)

    ip_list = [str(a.get("ipNumber") or "").strip() for a in admissions if a.get("ipNumber")]
    billed_ips = set()
    if ip_list:
        for b in db["hospital_dischargebilling"].find(
            {"ip_number": {"$in": ip_list}, "status": "Billed", "is_cancelled": {"$ne": True}},
            {"ip_number": 1},
        ):
            if b.get("ip_number"):
                billed_ips.add(str(b["ip_number"]).strip())

    uhid_list = list({str(a.get("uhid") or "").strip() for a in admissions if a.get("uhid")})
    patient_map = {}
    if uhid_list:
        for p in db["hospital_patient"].find(
            {"uhid": {"$in": uhid_list}},
            {
                "uhid": 1,
                "salutation": 1,
                "firstName": 1,
                "lastName": 1,
                "age": 1,
                "age_type": 1,
                "gender": 1,
                "mobile": 1,
            },
        ):
            patient_map[str(p.get("uhid") or "").strip()] = p

    doc_ids = list({
        str(a.get("admittingDoctor") or a.get("consultingDoctor") or "").strip()
        for a in admissions
        if (a.get("admittingDoctor") or a.get("consultingDoctor"))
    })
    doc_map = {}
    if doc_ids:
        for d in g_db["backend_diagnostics_profile"].find(
            {"employeeId": {"$in": doc_ids}},
            {"employeeId": 1, "employeeName": 1, "firstName": 1, "lastName": 1},
        ):
            eid = str(d.get("employeeId") or "").strip()
            name = (d.get("employeeName") or f"{d.get('firstName', '')} {d.get('lastName', '')}".strip()).strip()
            if eid:
                doc_map[eid] = name

    results = []
    for a in admissions:
        ip_num = str(a.get("ipNumber") or "").strip()
        if ip_num and ip_num in billed_ips:
            continue

        uhid = str(a.get("uhid") or "").strip()
        p = patient_map.get(uhid, {})
        salutation = str(p.get("salutation") or "").strip()
        full_name = f"{p.get('firstName', '')} {p.get('lastName', '')}".strip() or uhid
        display_name = f"{salutation} {full_name}".strip() if salutation else full_name

        age_val = a.get("age") if a.get("age") not in (None, "") else p.get("age", "")
        age_type = a.get("age_type") or p.get("age_type") or "Y"
        gender = p.get("gender") or ""

        doc_id = str(a.get("admittingDoctor") or a.get("consultingDoctor") or "").strip()
        doc_name = doc_map.get(doc_id) or (_resolve_employee_name(doc_id) if doc_id else "") or doc_id

        room_no = ""
        bed_no = ""
        room_details = parse_json_field(a.get("room_details", []))
        if isinstance(room_details, list) and room_details:
            active_rooms = [r for r in room_details if isinstance(r, dict) and r.get("is_roomActive")]
            chosen_room = active_rooms[-1] if active_rooms else (room_details[-1] if isinstance(room_details[-1], dict) else {})
            room_no = str(chosen_room.get("roomNo") or chosen_room.get("roomNumber") or chosen_room.get("room_number") or "")
            bed_no = str(chosen_room.get("bedNo") or chosen_room.get("bedNumber") or chosen_room.get("bed_number") or "")

        shift_details = parse_json_field(a.get("roomShitingDetails", []))
        if isinstance(shift_details, list) and shift_details:
            active_shifts = [s for s in shift_details if isinstance(s, dict) and s.get("is_roomActive")]
            if active_shifts:
                last_shift = active_shifts[-1]
                room_no = str(last_shift.get("newRoomNo") or room_no)
                bed_no = str(last_shift.get("newBedNo") or bed_no)

        sent_dt = _extract_sent_for_billing_dt(a)
        req_dt = (
            sent_dt
            or _to_ist_dt(a.get("lastmodified_date"))
            or _to_ist_dt(a.get("admissionDateTime"))
            or _to_ist_dt(a.get("created_date"))
        )
        adm_dt = _to_ist_dt(a.get("admissionDateTime"))
        req_date_str = req_dt.strftime("%Y-%m-%d") if req_dt else ""

        if target_date_obj:
            if not req_dt or req_dt.date() != target_date_obj:
                continue

        cust_t = a.get("customer_type") or a.get("customerType") or a.get("patient_type") or "General"
        is_ins_req = "INSURANCE" in str(cust_t).upper()
        comp_req = (a.get("insurance_company") or a.get("insuranceCompanyName") or a.get("company_code") or "") if is_ins_req else ""

        row = {
            "id": str(a.get("_id") or ip_num or uhid),
            "uhid": uhid,
            "ipNumber": ip_num,
            "patientName": display_name,
            "age": age_val,
            "age_type": age_type,
            "gender": gender,
            "mobile": p.get("mobile") or "",
            "doctorId": doc_id,
            "doctorName": doc_name,
            "roomNo": room_no,
            "bedNo": bed_no,
            "customerType": cust_t,
            "customer_type": cust_t,
            "insuranceCompany": comp_req,
            "company_code": str(a.get("company_code") or "") if is_ins_req else "",
            "wardStatus": a.get("ward_status") or "",
            "sentForBillingAt": sent_dt.strftime("%d/%m/%Y %I:%M %p") if sent_dt else "",
            "requestDate": req_date_str,
            "requestDateDisplay": req_dt.strftime("%d/%m/%Y") if req_dt else "",
            "requestTime": req_dt.strftime("%I:%M %p") if req_dt else "",
            "admissionDateDisplay": adm_dt.strftime("%d/%m/%Y %I:%M %p") if adm_dt else "",
            "_sort_ts": req_dt.timestamp() if req_dt else 0,
        }

        if search_param:
            haystack = " ".join([
                row["uhid"],
                row["ipNumber"],
                row["patientName"],
                row["doctorName"],
                row["roomNo"],
                row["customerType"],
                row["insuranceCompany"],
            ]).lower()
            if search_param not in haystack:
                continue

        results.append(row)

    results.sort(key=lambda r: r["_sort_ts"], reverse=True)
    for r in results:
        r.pop("_sort_ts", None)

    return Response({"success": True, "count": len(results), "data": results}, status=status.HTTP_200_OK)


# ─────────────────────────────────────────────────────────────────────────────
# DISCHARGE RECEIPT
# GET  /discharge-receipt/?discharge_id=... -> fetch existing receipt or next preview
# POST /discharge-receipt/ -> save receipt in hospital_dischargereceipt (seq 00001+)
# ─────────────────────────────────────────────────────────────────────────────
@api_view(["GET", "POST"])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def discharge_receipt_view(request):
    client, db = get_hms_db()
    user_id = (
        getattr(request, "user_id", None)
        or request.data.get("auth-user-id")
        or request.headers.get("auth-user-id")
        or "system"
    )
    hospital_code = (
        request.data.get("auth-hospital-code")
        or request.headers.get("auth-hospital-code")
        or "SH001"
    )
    branch_code = (
        request.data.get("auth-branch-code")
        or request.headers.get("Branch-Code")
        or "SHB001"
    )

    def _ser_rcpt(doc):
        if not doc:
            return None
        out = dict(doc)
        if "_id" in out:
            out["_id"] = str(out["_id"])
        for dt_k in ("receipt_date", "created_date", "lastmodified_date"):
            if hasattr(out.get(dt_k), "isoformat"):
                out[dt_k] = _safe_isoformat(out[dt_k])
        if "amount" in out:
            out["amount"] = _to_float(out["amount"])
        return out

    def _resolve_room_for_ip(ip_val):
        if not ip_val:
            return ""
        adm = db["hospital_admission"].find_one(
            {"ipNumber": ip_val},
            {"room_details": 1, "roomShitingDetails": 1, "_id": 0},
        )
        if not adm:
            return ""
        sd = parse_json_field(adm.get("roomShitingDetails") or [])
        rd = parse_json_field(adm.get("room_details") or [])
        active_s = next((s for s in reversed(sd) if isinstance(s, dict) and s.get("is_roomActive")), None)
        if active_s:
            rn = str(active_s.get("newRoomNo") or active_s.get("roomNo") or "").strip()
            bn = str(active_s.get("newBedNo") or active_s.get("bedNo") or "").strip()
            return f"{rn} ({bn})" if rn and bn else rn
        active_r = next((r for r in reversed(rd) if isinstance(r, dict) and r.get("is_roomActive")), None)
        if not active_r and sd and isinstance(sd[-1], dict):
            s = sd[-1]
            rn = str(s.get("newRoomNo") or s.get("roomNo") or "").strip()
            bn = str(s.get("newBedNo") or s.get("bedNo") or "").strip()
            return f"{rn} ({bn})" if rn and bn else rn
        if not active_r and rd and isinstance(rd[-1], dict):
            active_r = rd[-1]
        if active_r:
            rn = str(active_r.get("roomNo") or active_r.get("roomNumber") or "").strip()
            bn = str(active_r.get("bedNo") or active_r.get("bedNumber") or "").strip()
            return f"{rn} ({bn})" if rn and bn else rn
        return ""

    try:
        col = db["hospital_dischargereceipt"]

        if request.method == "GET":
            discharge_id = str(request.GET.get("discharge_id") or "").strip()
            ip_no = str(request.GET.get("ip_number") or "").strip()
            bill_no = str(request.GET.get("bill_no") or "").strip()

            q_or = []
            if discharge_id:
                q_or.append({"discharge_id": int(discharge_id) if discharge_id.isdigit() else discharge_id})
                q_or.append({"discharge_id": discharge_id})
            if bill_no:
                q_or.append({"bill_no": bill_no})
            if ip_no and not q_or:
                q_or.append({"ip_number": ip_no})

            existing = None
            if q_or:
                existing = col.find_one({"$or": q_or, "is_active": {"$ne": False}}, sort=[("created_date", -1)])

            ctr_doc = db["counters"].find_one({"_id": "discharge_receipt"})
            next_seq = int((ctr_doc or {}).get("seq") or 0) + 1
            next_receipt_no = f"{next_seq:05d}"

            room_no = _resolve_room_for_ip(ip_no)
            return Response({
                "success": True,
                "data": _ser_rcpt(existing),
                "next_receipt_no": next_receipt_no,
                "room_no": room_no,
            }, status=status.HTTP_200_OK)

        if request.method == "POST":
            data = request.data if isinstance(request.data, dict) else {}
            discharge_id_raw = str(data.get("discharge_id") or "").strip()
            ip_no = str(data.get("ip_number") or "").strip()
            bill_no = str(data.get("bill_no") or "").strip()

            try:
                amt = float(data.get("amount") or 0)
            except (ValueError, TypeError):
                amt = 0.0
            if amt <= 0:
                return Response({"success": False, "error": "Valid amount greater than 0 is required"}, status=status.HTTP_400_BAD_REQUEST)

            q_or = []
            if discharge_id_raw:
                q_or.append({"discharge_id": int(discharge_id_raw) if discharge_id_raw.isdigit() else discharge_id_raw})
                q_or.append({"discharge_id": discharge_id_raw})
            if bill_no:
                q_or.append({"bill_no": bill_no})
            if q_or:
                existing = col.find_one({"$or": q_or, "is_active": {"$ne": False}})
                if existing:
                    return Response({"success": True, "data": _ser_rcpt(existing)}, status=status.HTTP_200_OK)

            ctr = db["counters"].find_one_and_update(
                {"_id": "discharge_receipt"},
                {"$inc": {"seq": 1}},
                upsert=True,
                return_document=True,
            )
            seq_num = int((ctr or {}).get("seq") or 1)
            receipt_no = f"{seq_num:05d}"

            now_dt = _now_ist()
            created_by_name = str(data.get("created_by_name") or "").strip()
            if (not created_by_name or created_by_name == str(user_id).strip()) and user_id and str(user_id) != "system":
                try:
                    g_db = client["Global"]
                    emp = g_db["backend_diagnostics_profile"].find_one(
                        {"employeeId": str(user_id).strip()},
                        {"employeeName": 1, "firstName": 1, "lastName": 1, "_id": 0},
                    )
                    if emp:
                        created_by_name = (emp.get("employeeName") or f"{emp.get('firstName', '')} {emp.get('lastName', '')}".strip()).strip()
                except Exception:
                    pass

            room_no = str(data.get("room_no") or "").strip() or _resolve_room_for_ip(ip_no)
            doc = {
                "receipt_no": receipt_no,
                "hospital_code": hospital_code,
                "branch_code": branch_code,
                "discharge_id": int(discharge_id_raw) if discharge_id_raw.isdigit() else discharge_id_raw,
                "bill_no": bill_no,
                "uhid": str(data.get("uhid") or "").strip(),
                "ip_number": ip_no,
                "patient_name": str(data.get("patient_name") or "").strip(),
                "room_no": room_no,
                "receipt_date": now_dt,
                "amount": round(amt, 2),
                "amount_in_words": str(data.get("amount_in_words") or "").strip(),
                "remarks": str(data.get("remarks") or "").strip(),
                "created_by": str(user_id),
                "created_by_name": created_by_name or str(user_id),
                "created_date": now_dt,
                "is_active": True,
            }
            col.insert_one(doc)
            return Response({"success": True, "data": _ser_rcpt(doc)}, status=status.HTTP_201_CREATED)

    except Exception as e:
        traceback.print_exc()
        return Response({"success": False, "error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)