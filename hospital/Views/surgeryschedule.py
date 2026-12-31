from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from ..models import SurgerySchedule, OTMaster, AnesMaster, CommunicationLog
from ..serializers import SurgeryScheduleSerializer, SurgeryScheduleWriteSerializer
from pyauth.auth import HasRoleAndDataPermission
from django.utils import timezone
from django.db import connections
import traceback, json, re, requests, logging, hashlib
from datetime import datetime, date as date_type, timedelta
import os

from pymongo import MongoClient
import pytz
from ..models import PharmacyBilling, HospitalWardRequest
from ..models import ImplantRequest, VelavanItems 
from bson.decimal128 import Decimal128
from django.http import JsonResponse
from ..models import Admission, Patient, InsuranceProvider
from .dbcollection import resolve_created_by_name, get_employee_name_by_id
from pymongo import MongoClient, ReturnDocument
from ..ward_request_guard import (
    acquire_ward_request_guard,
    canonical_item_signature,
    complete_ward_request_guard,
    fail_ward_request_guard,
)

logger = logging.getLogger(__name__)

client   = MongoClient(os.getenv("GLOBAL_DB_HOST"))
hms_db   = client[os.getenv("HMS_DB_NAME", "HMS")]
profile_collection = client["Global"]["backend_diagnostics_profile"]


# ─── ID Generator ─────────────────────────────────────────────────────────────
def generate_reference_no():
    today = datetime.today()
    if today.month < 4:
        financial_year = f"{(today.year - 1) % 100:02d}{today.year % 100:02d}"
    else:
        financial_year = f"{today.year % 100:02d}{(today.year + 1) % 100:02d}"

    prefix = f"SUR{financial_year}/"

    try:
        records = SurgerySchedule.objects.all().values("reference_no")
        max_num = 0
        for r in records:
            ref = r.get("reference_no", "") or ""
            if ref.startswith(prefix):
                try:
                    seq = int(ref[len(prefix):])
                    if seq > max_num:
                        max_num = seq
                except (ValueError, TypeError):
                    pass
        return f"{prefix}{str(max_num + 1).zfill(5)}"
    except Exception:
        return f"{prefix}00001"


# ─── BULK LOOKUP HELPERS ──────────────────────────────────────────────────────

def _bulk_get_patient_info(ip_numbers: set) -> dict:
    if not ip_numbers:
        return {}
    try:
        global_client = MongoClient(os.getenv("GLOBAL_DB_HOST"))
        hms_db = global_client[os.getenv("HMS_DB_NAME", "HMS")]
        adm_col = hms_db["hospital_admission"]
        pt_col = hms_db["hospital_patient"]
        ins_col = hms_db["hospital_insuranceprovider"]

        clean_ips = [str(ip).strip() for ip in ip_numbers if ip]
        admissions = list(adm_col.find(
            {"ipNumber": {"$in": clean_ips}},
            {
                "ipNumber": 1, "uhid": 1, "age": 1, "age_type": 1,
                "is_admitted": 1, "is_discharged": 1,
                "is_high_risk": 1, "high_risk_reason": 1, "high_risk_date": 1,
                "customer_type": 1, "customerType": 1,
                "company_code": 1, "insurance_company": 1, "insuranceCompanyName": 1,
            }
        ))
        if not admissions:
            global_client.close()
            return {}

        ip_to_admission = {a["ipNumber"]: a for a in admissions}
        uhids = [a["uhid"] for a in admissions if a.get("uhid")]

        patients = list(pt_col.find(
            {"uhid": {"$in": uhids}},
            {"uhid": 1, "salutation": 1, "firstName": 1, "lastName": 1, "gender": 1, "customer_type": 1, "company_code": 1}
        ))
        uhid_to_patient = {p["uhid"]: p for p in patients if p.get("uhid")}

        # Resolve company codes strictly from admission when admission has customer_type;
        # only fall back to patient registration if admission has no customer_type.
        company_codes = set()
        for a in admissions:
            adm_ct = (a.get("customer_type") or a.get("customerType") or "").strip()
            if adm_ct:
                cc = (a.get("company_code") or "").strip()
            else:
                pt = uhid_to_patient.get(a.get("uhid"), {})
                cc = (a.get("company_code") or pt.get("company_code") or "").strip()
            if cc:
                company_codes.add(cc)

        code_to_name = {}
        if company_codes:
            insurers = list(ins_col.find(
                {"company_code": {"$in": list(company_codes)}},
                {"company_code": 1, "company_name": 1}
            ))
            code_to_name = {i["company_code"]: i["company_name"] for i in insurers if i.get("company_code")}

        global_client.close()

        result = {}
        for ip_num, adm in ip_to_admission.items():
            uhid       = adm.get("uhid")
            pt         = uhid_to_patient.get(uhid, {})
            salutation = (pt.get("salutation") or "").strip()
            first      = (pt.get("firstName")  or "").strip()
            last       = (pt.get("lastName")   or "").strip()
            full_name  = " ".join(filter(None, [salutation, first, last])) or None

            adm_ct = (adm.get("customer_type") or adm.get("customerType") or "").strip()
            if adm_ct:
                cust_type = adm_ct
                cc = (adm.get("company_code") or "").strip()
                ins_name = (adm.get("insurance_company") or adm.get("insuranceCompanyName") or "").strip()
            else:
                cust_type = (pt.get("customer_type") or "").strip() or None
                cc = (adm.get("company_code") or pt.get("company_code") or "").strip()
                ins_name = (adm.get("insurance_company") or adm.get("insuranceCompanyName") or "").strip()

            company_name = (code_to_name.get(cc) if cc else None) or (ins_name or None)

            result[ip_num] = {
                "uhid":          uhid,
                "patient_name":  full_name,
                "age":           adm.get("age"),
                "age_type":      adm.get("age_type"),
                "is_admitted":   adm.get("is_admitted"),
                "is_discharged": adm.get("is_discharged"),
                "gender":        pt.get("gender"),
                "customer_type": cust_type,
                "company_code":  cc or None,
                "company_name":  company_name,
                "is_high_risk":  bool(adm.get("is_high_risk", False)),
                "high_risk_reason": adm.get("high_risk_reason") or "",
                "high_risk_date": adm.get("high_risk_date").isoformat() if hasattr(adm.get("high_risk_date"), "isoformat") else (str(adm.get("high_risk_date")) if adm.get("high_risk_date") else None),
            }

        return result

    except Exception as e:
        print(f"[ERROR] _bulk_get_patient_info: {e}\n{traceback.format_exc()}")
        return {}


def _bulk_get_patient_info_by_uhid(uhids: set) -> dict:
    """Resolve patient demographics for OP schedules stored with UHID and no IP number."""
    if not uhids:
        return {}
    try:
        global_client = MongoClient(os.getenv("GLOBAL_DB_HOST"))
        hms_conn = global_client[os.getenv("HMS_DB_NAME", "HMS")]
        pt_col = hms_conn["hospital_patient"]
        ins_col = hms_conn["hospital_insuranceprovider"]

        clean_uhids = [str(u).strip() for u in uhids if u]
        if not clean_uhids:
            global_client.close()
            return {}

        patients = list(pt_col.find(
            {"uhid": {"$in": clean_uhids}},
            {
                "uhid": 1, "salutation": 1, "firstName": 1, "lastName": 1,
                "gender": 1, "age": 1, "age_type": 1,
                "customer_type": 1, "company_code": 1,
            }
        ))

        company_codes = {
            str(p.get("company_code") or "").strip()
            for p in patients
            if p.get("company_code")
        }
        code_to_name = {}
        if company_codes:
            for ins in ins_col.find(
                {"company_code": {"$in": list(company_codes)}},
                {"company_code": 1, "company_name": 1}
            ):
                if ins.get("company_code"):
                    code_to_name[ins["company_code"]] = ins.get("company_name")

        global_client.close()

        result = {}
        for pt in patients:
            u = pt.get("uhid")
            if not u:
                continue
            salutation = (pt.get("salutation") or "").strip()
            first = (pt.get("firstName") or "").strip()
            last = (pt.get("lastName") or "").strip()
            full_name = " ".join(filter(None, [salutation, first, last])) or None
            cc = (pt.get("company_code") or "").strip()
            result[u] = {
                "uhid":          u,
                "patient_name":  full_name,
                "age":           pt.get("age"),
                "age_type":      pt.get("age_type"),
                "is_admitted":   False,
                "is_discharged": False,
                "gender":        pt.get("gender"),
                "customer_type": (pt.get("customer_type") or "").strip() or None,
                "company_code":  cc or None,
                "company_name":  code_to_name.get(cc) if cc else None,
                "is_high_risk":  False,
                "high_risk_reason": "",
                "high_risk_date": None,
            }
        return result
    except Exception as e:
        print(f"[ERROR] _bulk_get_patient_info_by_uhid: {e}\n{traceback.format_exc()}")
        return {}
    

def _bulk_get_employee_names(emp_ids: set) -> dict:
    """
    Single pymongo query to global DB.
    Returns { emp_id_str: employeeName }

    NOTE: Uses pymongo directly because the global DB is MongoDB,
          NOT a SQL database — django connections["global"] won't work here.
    """
    if not emp_ids:
        return {}

    clean_ids = [str(e) for e in emp_ids if e]
    if not clean_ids:
        return {}

    try:      

        client     = MongoClient(os.getenv("GLOBAL_DB_HOST"))
        global_db  = client[os.getenv("GLOBAL_DB_NAME", "Global")]
        collection = global_db["backend_diagnostics_profile"]

        cursor = collection.find(
            {"employeeId": {"$in": clean_ids}},
            {"employeeId": 1, "employeeName": 1, "_id": 0}
        )

        result = {doc["employeeId"]: doc["employeeName"] for doc in cursor}

        # Debug: warn about any IDs that returned nothing
        missing = set(clean_ids) - set(result.keys())
        if missing:
            print(f"[DEBUG] Employee IDs not found in global DB: {missing}")

        return result

    except Exception as e:
        print(f"[ERROR] _bulk_get_employee_names failed: {e}\n{traceback.format_exc()}")
        return {}


def _bulk_get_ot_names(ot_ids: set) -> dict:
    if not ot_ids:
        return {}
    try:
        ots = OTMaster.objects.filter(ot_id__in=ot_ids).values("ot_id", "ot_name")
        return {o["ot_id"]: o["ot_name"] for o in ots}
    except Exception as e:
        print(f"[ERROR] _bulk_get_ot_names failed: {e}")
        return {}


def _bulk_get_anes_names(anes_ids: set) -> dict:
    if not anes_ids:
        return {}
    try:
        anes = AnesMaster.objects.filter(
            anesthesia_id__in=anes_ids
        ).values("anesthesia_id", "anesthesia_name")
        return {a["anesthesia_id"]: a["anesthesia_name"] for a in anes}
    except Exception as e:
        print(f"[ERROR] _bulk_get_anes_names failed: {e}")
        return {}


def _bulk_get_request_statuses(ip_numbers: set) -> dict:
    """
    Batch-fetch initiated Medicine, Lab, and Implant request summaries keyed by ip_number.
    Returns {
        ip_number: {
            "medicine": {"count": int, "status": str} | None,
            "lab": {"count": int, "status": str} | None,
            "implant": {"count": int, "status": str} | None,
        }
    }
    """
    clean_ips = [str(ip).strip() for ip in (ip_numbers or set()) if str(ip or "").strip()]
    if not clean_ips:
        return {}

    result = {}
    try:
        # 1. Medicine Requests (OT REQUEST / CATH REQUEST)
        wr_docs = list(hms_db["hospital_wardrequest"].find(
            {
                "inpatient_number": {"$in": clean_ips},
                "is_ward_request": True,
                "is_active": {"$ne": False},
                "ward_request_status": {"$ne": "Cancelled"},
                "dispatch_status": {"$ne": "deleted"},
                "billing_mode": {"$in": ["OT REQUEST", "CATH REQUEST"]},
            },
            {
                "inpatient_number": 1, "request_no": 1,
                "ward_request_status": 1, "dispatch_status": 1,
                "is_dispatched": 1, "_id": 0,
            },
        ))
        req_nos = [str(d.get("request_no") or "").strip() for d in wr_docs if d.get("request_no")]
        billed_req_nos = set()
        if req_nos:
            for pb in hms_db["hospital_pharmacybilling"].find(
                {
                    "request_no": {"$in": req_nos},
                    "is_cancelled": {"$ne": True},
                    "is_deleted": {"$ne": True},
                },
                {"request_no": 1, "billing_status": 1, "bill_no": 1, "_id": 0},
            ):
                r_no = str(pb.get("request_no") or "").strip()
                pb_st = str(pb.get("billing_status") or "").strip().lower()
                if r_no and (pb_st in ("billed", "completed", "paid", "partially billed", "partial") or pb.get("bill_no")):
                    billed_req_nos.add(r_no)

        med_by_ip = {}
        for d in wr_docs:
            ip_k = str(d.get("inpatient_number") or "").strip()
            if not ip_k:
                continue
            r_no = str(d.get("request_no") or "").strip()
            w_st = str(d.get("ward_request_status") or "Pending").strip()
            d_st = str(d.get("dispatch_status") or "").strip().lower()
            if d.get("is_dispatched") or d_st in ("dispatched", "completed"):
                eff_st = "Dispatched"
            elif d_st == "partial":
                eff_st = "Partially Dispatched"
            elif w_st.lower() in ("billed", "completed"):
                eff_st = w_st
            elif r_no and r_no in billed_req_nos:
                eff_st = "Partially Billed"
            else:
                eff_st = w_st or "Pending"
            med_by_ip.setdefault(ip_k, []).append(eff_st)

        for ip_k, sts in med_by_ip.items():
            sts_lower = [s.lower() for s in sts]
            if all(s in ("dispatched", "billed", "completed") for s in sts_lower):
                summary = "Dispatched" if "dispatched" in sts_lower else "Billed"
            elif any(s in ("partially dispatched", "partially billed", "partial", "dispatched", "billed", "completed") for s in sts_lower):
                summary = "Partial" if any(s == "pending" for s in sts_lower) else sts[0]
            else:
                summary = "Pending"
            result.setdefault(ip_k, {})["medicine"] = {"count": len(sts), "status": summary}

        # 2. Lab Requests (hospital_investbilling LAB* + unconverted hospital_estimatebilling LAB)
        RESOLVED_LAB = {
            "cancelled", "completed", "result entered",
            "outsourced", "printed", "dispatched", "rejected",
        }
        inv_docs = list(hms_db["hospital_investbilling"].find(
            {
                "ipNumber": {"$in": clean_ips},
                "is_active": {"$ne": False},
                "is_delete_requested": {"$ne": True},
                "billTypeNo": {"$regex": "^LAB", "$options": "i"},
            },
            {"ipNumber": 1, "fromEstBillNo": 1, "EstBillNo": 1, "status": 1, "item": 1, "_id": 0},
        ))
        converted_est = {
            str(d.get("fromEstBillNo") or d.get("EstBillNo") or "").strip()
            for d in inv_docs
            if d.get("fromEstBillNo") or d.get("EstBillNo")
        }
        est_docs = list(hms_db["hospital_estimatebilling"].find(
            {
                "ipNumber": {"$in": clean_ips},
                "is_active": True,
                "is_ward_request": True,
                "ward_request_type": "LAB",
                "converted_to_invest_bill": {"$in": [None, ""]},
            },
            {"ipNumber": 1, "EstBillNo": 1, "status": 1, "item": 1, "_id": 0},
        ))

        lab_by_ip = {}
        for d in inv_docs + est_docs:
            est_no = str(d.get("EstBillNo") or "").strip()
            if "fromEstBillNo" not in d and est_no and est_no in converted_est:
                continue
            ip_k = str(d.get("ipNumber") or "").strip()
            if not ip_k:
                continue
            doc_st = str(d.get("status") or "Result Pending").strip()
            if doc_st.lower() == "cancelled":
                continue
            raw_items = d.get("item") or []
            if isinstance(raw_items, str):
                try:
                    raw_items = json.loads(raw_items)
                except Exception:
                    raw_items = []
            active_items = [
                it for it in (raw_items if isinstance(raw_items, list) else [])
                if isinstance(it, dict) and not it.get("cancelled") and str(it.get("status") or "").strip().lower() != "cancelled"
            ]
            if isinstance(raw_items, list) and raw_items and not active_items:
                continue
            if active_items:
                it_sts = [str(it.get("status") or doc_st or "Result Pending").strip().lower() for it in active_items]
                if all(st in RESOLVED_LAB for st in it_sts):
                    eff_st = "Completed"
                elif any(st in RESOLVED_LAB for st in it_sts):
                    eff_st = "Partial"
                else:
                    eff_st = "Result Pending"
            else:
                eff_st = "Completed" if doc_st.lower() in RESOLVED_LAB else (doc_st or "Result Pending")
            lab_by_ip.setdefault(ip_k, []).append(eff_st)

        for ip_k, sts in lab_by_ip.items():
            sts_l = [s.lower() for s in sts]
            if all(s == "completed" for s in sts_l):
                summary = "Completed"
            elif any(s in ("completed", "partial") for s in sts_l):
                summary = "Partial"
            else:
                summary = "Result Pending"
            result.setdefault(ip_k, {})["lab"] = {"count": len(sts), "status": summary}

        # 3. Implant Requests
        imp_docs = list(hms_db["hospital_implant_request"].find(
            {"inpatient_number": {"$in": clean_ips}, "is_active": True},
            {"inpatient_number": 1, "status": 1, "items": 1, "_id": 0},
        ))
        invoiced_map = _get_invoiced_item_ids_by_ip(set(clean_ips))
        imp_by_ip = {}
        for d in imp_docs:
            ip_k = str(d.get("inpatient_number") or "").strip()
            raw_st = str(d.get("status") or "Pending").strip()
            if not ip_k or raw_st.lower() == "cancelled":
                continue
            raw_items = d.get("items") or []
            if isinstance(raw_items, str):
                try:
                    raw_items = json.loads(raw_items)
                except Exception:
                    raw_items = []
            req_iids = set()
            for it in (raw_items if isinstance(raw_items, list) else []):
                if isinstance(it, dict) and it.get("item_id") not in (None, ""):
                    try:
                        req_iids.add(int(it.get("item_id")))
                    except (ValueError, TypeError):
                        pass
            disp_st = _resolve_display_status(raw_st, ip_k, req_iids, invoiced_map)
            imp_by_ip.setdefault(ip_k, []).append(disp_st)

        for ip_k, sts in imp_by_ip.items():
            sts_l = [s.lower() for s in sts]
            if all(s in ("completed", "billed") for s in sts_l):
                summary = "Completed"
            elif all(s in ("invoice generated", "completed", "billed") for s in sts_l):
                summary = "Invoice Generated"
            elif any(s != "pending" for s in sts_l):
                summary = "Partial"
            else:
                summary = "Pending"
            result.setdefault(ip_k, {})["implant"] = {"count": len(sts), "status": summary}

        return result
    except Exception as e:
        print(f"[ERROR] _bulk_get_request_statuses failed: {e}")
        return {}


# ─── BULK ENRICH ─────────────────────────────────────────────────────────────
def _enrich_bulk(records: list) -> list:
    if not records:
        return records

    # ── Collect all IDs ───────────────────────────────────────────────────────
    ip_numbers = {r["ip_number"]     for r in records if r.get("ip_number")}
    ot_ids     = {r["ot_id"]         for r in records if r.get("ot_id")}
    anes_ids   = {r["anesthesia_id"] for r in records if r.get("anesthesia_id")}

    emp_ids: set = set()
    for r in records:
        for field in ("surgeon_id", "anaesthetist_id"):
            if r.get(field):
                emp_ids.add(str(r[field]))
        for json_field in ("additional_anaesthetists", "additional_doctors"):
            raw = r.get(json_field) or "{}"
            try:
                mapping = json.loads(raw) if isinstance(raw, str) else raw
                emp_ids.update(str(v) for v in mapping.values() if v)
            except Exception:
                pass
        raw_assigned = r.get("assigned_staff") or []
        try:
            arr = json.loads(raw_assigned) if isinstance(raw_assigned, str) else raw_assigned
            if isinstance(arr, list):
                for item in arr:
                    if isinstance(item, dict):
                        eid = item.get("employee_id") or item.get("id")
                        if eid:
                            emp_ids.add(str(eid))
        except Exception:
            pass


    # ── Batch fetch ───────────────────────────────────────────────────────────
    uhid_only = {
        str(r.get("uhid")).strip()
        for r in records
        if r.get("uhid") and not str(r.get("ip_number") or "").strip()
    }
    patient_map = _bulk_get_patient_info(ip_numbers)
    uhid_patient_map = _bulk_get_patient_info_by_uhid(uhid_only)
    req_status_map = _bulk_get_request_statuses(ip_numbers)
    ot_map      = _bulk_get_ot_names(ot_ids)
    anes_map    = _bulk_get_anes_names(anes_ids)
    emp_map     = _bulk_get_employee_names(emp_ids)

    # ── Stitch back ───────────────────────────────────────────────────────────
    def resolve_staff_map(json_str) -> list:
        if not json_str or json_str == "{}":
            return []
        try:
            mapping = json.loads(json_str) if isinstance(json_str, str) else json_str
            return [emp_map.get(str(v)) for v in mapping.values() if v]
        except Exception:
            return []

    enriched = []
    for r in records:
        ip_val = str(r.get("ip_number") or "").strip()
        uhid_val = str(r.get("uhid") or "").strip()
        pt = patient_map.get(ip_val, {}) if ip_val else uhid_patient_map.get(uhid_val, {})
        resolved_ipop = r.get("ipop_type") or ("IP" if ip_val else "OP")
        r.update({
            "uhid":          pt.get("uhid") or uhid_val or "",
            "ipop_type":     resolved_ipop,
            "patient_name":  pt.get("patient_name"),
            "age":           pt.get("age"),
            "age_type":      pt.get("age_type"),
            "is_admitted":   pt.get("is_admitted"),
            "is_discharged": pt.get("is_discharged"),
            "gender":        pt.get("gender"),
            "customer_type": pt.get("customer_type"),
            "company_code":  pt.get("company_code"),
            "company_name":  pt.get("company_name"),
            "is_high_risk":  pt.get("is_high_risk", False),
            "high_risk_reason": pt.get("high_risk_reason", ""),
            "high_risk_date": pt.get("high_risk_date"),

            "ot_name":         ot_map.get(r.get("ot_id")),
            "anesthesia_name": anes_map.get(r.get("anesthesia_id")),

            "surgeon_name":      emp_map.get(str(r.get("surgeon_id", ""))),
            "anaesthetist_name": emp_map.get(str(r.get("anaesthetist_id", ""))),

            "additional_anaesthetists_names": resolve_staff_map(
                r.get("additional_anaesthetists", "{}")
            ),
            "additional_doctors_names": resolve_staff_map(
                r.get("additional_doctors", "{}")
            ),
            "request_status": req_status_map.get(ip_val, {}),
        })

        if not r.get("surgery_category"):
            bt_u = str(r.get("billTypeNo") or "").strip().upper()
            if bt_u == "CAT01" or "CATH" in bt_u:
                r["surgery_category"] = "Cath Lab"
            elif bt_u == "SUR01" or "SUR" in bt_u:
                r["surgery_category"] = "Surgery"

        raw_assigned = r.get("assigned_staff") or []
        try:
            parsed_assigned = json.loads(raw_assigned) if isinstance(raw_assigned, str) else raw_assigned
        except Exception:
            parsed_assigned = []

        enriched_staff = []
        if isinstance(parsed_assigned, list):
            for item in parsed_assigned:
                if isinstance(item, dict):
                    eid = str(item.get("employee_id") or item.get("id") or "")
                    enriched_staff.append({
                        "title": item.get("title", ""),
                        "employee_id": eid,
                        "name": emp_map.get(eid) or item.get("name") or eid,
                    })
        r["assigned_staff_details"] = enriched_staff

        enriched.append(r)


    return enriched


def _enrich(record: dict) -> dict:
    return _enrich_bulk([record])[0]


@api_view(["POST"])
@permission_classes([HasRoleAndDataPermission])
def create_surgery_schedule(request):
    try:
        user_id       = request.data.get("auth-user-id",       "system")
        branch_code   = request.data.get("auth-branch-code",   "system")
        hospital_code = request.data.get("auth-hospital-code", "system")

        payload = dict(request.data)
        if not payload.get("uhid") and payload.get("uhid_no"):
            payload["uhid"] = payload.get("uhid_no")

        serializer = SurgeryScheduleWriteSerializer(data=payload)
        if not serializer.is_valid():
            first_error = next(iter(serializer.errors.values()))[0]
            return Response(
                {"success": False, "message": str(first_error), "errors": serializer.errors},
                status=400,
            )

        schedule = serializer.save(
            reference_no  = generate_reference_no(),
            status        = "Scheduled",
            is_active     = True,
            is_postponed  = False,
            branch_code   = branch_code,
            hospital_code = hospital_code,
            created_by    = user_id,
        )

        raw      = SurgeryScheduleSerializer(schedule).data
        enriched = _enrich(dict(raw))

        return Response(
            {"success": True, "message": "Surgery schedule created successfully", "data": enriched},
            status=201,
        )

    except Exception as e:
        return Response(
            {"success": False, "error": str(e), "traceback": traceback.format_exc()},
            status=500,
        )


@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def list_surgery_schedules(request):
    try:
        # ✅ Get auth codes
        branch_code   = request.data.get("auth-branch-code",   "system")
        hospital_code = request.data.get("auth-hospital-code", "system")

        from_date_str = request.GET.get("from_date", "")
        to_date_str   = request.GET.get("to_date", "")

        def parse_date(s):
            if not s:
                return None
            try:
                return datetime.strptime(s, "%Y-%m-%d").date()
            except (ValueError, TypeError):
                return None

        def coerce_date(val):
            if val is None:
                return None
            if isinstance(val, date_type):
                return val
            if hasattr(val, "date"):
                return val.date()
            return parse_date(str(val))

        from_date = parse_date(from_date_str)
        to_date   = parse_date(to_date_str)

        # ✅ Apply DB-level filter FIRST (IMPORTANT for performance)
        queryset = SurgerySchedule.objects.all()

        if hospital_code:
            queryset = queryset.filter(hospital_code=hospital_code)

        if branch_code:
            queryset = queryset.filter(branch_code=branch_code)

        all_records = list(queryset.values())

        # ── Date filter (your existing logic) ─────────────────
        if from_date or to_date:
            def in_range(d):
                if d is None:
                    return False
                if from_date and d < from_date:
                    return False
                if to_date and d > to_date:
                    return False
                return True

            filtered = []
            for r in all_records:
                scheduled_date = coerce_date(r.get("scheduled_date"))
                postponed_date = coerce_date(r.get("postponed_date"))
                rescheduled_date = coerce_date(r.get("rescheduled_date"))

                # Effective scheduled date for filtering:
                eff_date = rescheduled_date or postponed_date or scheduled_date

                if in_range(eff_date):
                    filtered.append(r)
        else:
            filtered = all_records

        # ✅ Bulk enrich (unchanged)
        enriched = _enrich_bulk(filtered)

        return Response({"success": True, "data": enriched})

    except Exception as e:
        return Response(
            {"success": False, "error": str(e), "traceback": traceback.format_exc()},
        )

@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def get_surgery_schedule(request):
    try:
        reference_no = request.GET.get("reference_no", "").strip()
        if not reference_no:
            return Response({"success": False, "message": "reference_no is required"}, status=400)

        try:
            schedule = SurgerySchedule.objects.get(reference_no=reference_no)
        except SurgerySchedule.DoesNotExist:
            return Response({"success": False, "message": "Record not found"}, status=404)

        if not schedule.is_active:
            return Response({"success": False, "message": "Record not found"}, status=404)

        raw      = SurgeryScheduleSerializer(schedule).data
        enriched = _enrich(dict(raw))

        return Response({"success": True, "data": enriched})

    except Exception as e:
        return Response(
            {"success": False, "error": str(e), "traceback": traceback.format_exc()},
            status=500,
        )

@api_view(["PUT"])
@permission_classes([HasRoleAndDataPermission])
def update_surgery_schedule(request):
    try:
        reference_no = request.data.get("reference_no", "").strip()
        if not reference_no:
            return Response({"success": False, "message": "reference_no is required"}, status=400)

        user_id  = request.data.get("auth-user-id", "system")
        try:
            schedule = SurgerySchedule.objects.get(reference_no=reference_no)
        except SurgerySchedule.DoesNotExist:
            return Response({"success": False, "message": "Record not found"}, status=404)

        if not schedule.is_active:
            return Response({"success": False, "message": "Record not found"}, status=404)

        _seed_legacy_whatsapp_signatures_if_missing(schedule)

        payload = dict(request.data)
        if not payload.get("uhid") and payload.get("uhid_no"):
            payload["uhid"] = payload.get("uhid_no")

        serializer = SurgeryScheduleWriteSerializer(schedule, data=payload, partial=True)
        if not serializer.is_valid():
            first_error = next(iter(serializer.errors.values()))[0]
            return Response(
                {"success": False, "message": str(first_error), "errors": serializer.errors},
                status=400,
            )

        schedule = serializer.save(
            lastmodified_by   = user_id,
            lastmodified_date = timezone.now(),
        )

        raw      = SurgeryScheduleSerializer(schedule).data
        enriched = _enrich(dict(raw))

        return Response(
            {"success": True, "message": "Surgery schedule updated successfully", "data": enriched}
        )

    except Exception as e:
        return Response(
            {"success": False, "error": str(e), "traceback": traceback.format_exc()},
            status=500,
        )


@api_view(["DELETE"])
@permission_classes([HasRoleAndDataPermission])
def cancel_surgery_schedule(request):
    try:
        reference_no = request.data.get("reference_no", "").strip()
        if not reference_no:
            return Response({"success": False, "message": "reference_no is required"}, status=400)

        user_id  = request.data.get("auth-user-id", "system")
        try:
            schedule = SurgerySchedule.objects.get(reference_no=reference_no)
        except SurgerySchedule.DoesNotExist:
            return Response({"success": False, "message": "Record not found"}, status=404)

        if not schedule.is_active:
            return Response({"success": False, "message": "Record not found"}, status=404)

        schedule.status            = "Cancelled"
        schedule.is_active         = False
        schedule.lastmodified_by   = user_id
        schedule.lastmodified_date = timezone.now()
        schedule.save()

        return Response({"success": True, "message": "Surgery schedule cancelled successfully"})

    except Exception as e:
        return Response(
            {"success": False, "error": str(e), "traceback": traceback.format_exc()},
            status=500,
        )


def _normalize_sched_date(val) -> str:
    if val is None or val == "":
        return ""
    if isinstance(val, (datetime, date_type)):
        return val.strftime("%Y-%m-%d")
    s = str(val).strip()
    if "T" in s:
        s = s.split("T", 1)[0]
    if len(s) >= 10 and s[4:5] == "-" and s[7:8] == "-":
        return s[:10]
    return s


def _find_duplicate_surgery_schedule(
    ip_number: str,
    uhid: str,
    eff_date,
    surgery_name: str,
    exclude_ref: str = None,
    statuses=("Confirmed", "Completed"),
):
    """Return matching active schedule doc for same patient + effective date + surgery_name, if any."""
    norm_ip = str(ip_number or "").strip()
    norm_uhid = str(uhid or "").strip()
    norm_date = _normalize_sched_date(eff_date)
    norm_surgery = re.sub(r"\s+", " ", str(surgery_name or "").strip()).lower()

    if not norm_date or not norm_surgery:
        return None

    if norm_ip:
        patient_filter = {"ip_number": norm_ip}
    elif norm_uhid:
        patient_filter = {"uhid": norm_uhid}
    else:
        return None

    query = {**patient_filter, "is_active": {"$ne": False}}
    projection = {
        "reference_no": 1,
        "ip_number": 1,
        "uhid": 1,
        "scheduled_date": 1,
        "postponed_date": 1,
        "rescheduled_date": 1,
        "surgery_name": 1,
        "status": 1,
    }
    allowed_statuses = set(statuses) if statuses else None

    for doc in hms_db["hospital_surgeryschedule"].find(query, projection):
        doc_ref = str(doc.get("reference_no") or "").strip()
        if exclude_ref and doc_ref == str(exclude_ref).strip():
            continue
        doc_status = str(doc.get("status") or "").strip()
        if doc_status == "Cancelled":
            continue
        if allowed_statuses is not None and doc_status not in allowed_statuses:
            continue
        doc_surgery = re.sub(r"\s+", " ", str(doc.get("surgery_name") or "").strip()).lower()
        if doc_surgery != norm_surgery:
            continue
        doc_date = _normalize_sched_date(
            doc.get("rescheduled_date") or doc.get("postponed_date") or doc.get("scheduled_date")
        )
        if doc_date == norm_date:
            return doc
    return None


@api_view(["PATCH"])
@permission_classes([HasRoleAndDataPermission])
def update_schedule_status(request):
    try:
        reference_no = request.data.get("reference_no", "").strip()
        if not reference_no:
            return Response({"success": False, "message": "reference_no is required"}, status=400)

        user_id  = request.data.get("auth-user-id", "system")
        try:
            schedule = SurgerySchedule.objects.get(reference_no=reference_no)
        except SurgerySchedule.DoesNotExist:
            return Response({"success": False, "message": "Record not found"}, status=404)

        if not schedule.is_active:
            return Response({"success": False, "message": "Record not found"}, status=404)

        _seed_legacy_whatsapp_signatures_if_missing(schedule)

        new_status = request.data.get("status", "").strip()
        allowed    = ["Scheduled", "Confirmed", "Completed", "Postponed", "Rescheduled", "Cancelled"]

        if new_status not in allowed:
            return Response(
                {"success": False, "message": f"Status must be one of: {', '.join(allowed)}"},
                status=400,
            )

        schedule.status = new_status

        if new_status == "Postponed":
            schedule.is_postponed = True
            if request.data.get("postponed_date"):
                schedule.postponed_date = request.data["postponed_date"]
            if request.data.get("post_startTime"):
                schedule.post_startTime = request.data["post_startTime"]
            if request.data.get("post_endTime"):
                schedule.post_endTime = request.data["post_endTime"]

            p_remarks = request.data.get("postponed_remarks") or request.data.get("remarks")
            if p_remarks:
                schedule.postponed_remarks = str(p_remarks or "").strip()

        if new_status == "Rescheduled":
            schedule.is_rescheduled = True
            r_date = request.data.get("rescheduled_date") or request.data.get("postponed_date")
            r_start = request.data.get("rescheduled_startTime") or request.data.get("post_startTime")
            r_end = request.data.get("rescheduled_endTime") or request.data.get("post_endTime")

            if r_date:
                schedule.rescheduled_date = r_date
            if r_start:
                schedule.rescheduled_startTime = r_start
            if r_end:
                schedule.rescheduled_endTime = r_end

            r_remarks = request.data.get("rescheduled_remarks") or request.data.get("remarks")
            if r_remarks:
                schedule.rescheduled_remarks = str(r_remarks or "").strip()
                schedule.remarks = str(r_remarks or "").strip()

        if new_status == "Cancelled":
            schedule.is_active = False

        if "is_active" in request.data:
            schedule.is_active = bool(request.data["is_active"])

        if "assigned_staff" in request.data:
            raw_staff = request.data["assigned_staff"]
            if isinstance(raw_staff, str):
                try:
                    raw_staff = json.loads(raw_staff)
                except Exception:
                    raw_staff = []
            if not isinstance(raw_staff, list):
                raw_staff = []

            staff_val = []
            for item in raw_staff:
                if isinstance(item, dict):
                    eid = str(item.get("employee_id") or item.get("id") or "").strip()
                    title = str(item.get("title") or "").strip()
                    if eid and title:
                        staff_val.append({"title": title, "employee_id": eid})

        if new_status == "Confirmed":
            eff_date = (
                getattr(schedule, "rescheduled_date", None)
                or getattr(schedule, "postponed_date", None)
                or getattr(schedule, "scheduled_date", None)
            )
            dup_doc = _find_duplicate_surgery_schedule(
                ip_number=getattr(schedule, "ip_number", ""),
                uhid=getattr(schedule, "uhid", ""),
                eff_date=eff_date,
                surgery_name=getattr(schedule, "surgery_name", ""),
                exclude_ref=schedule.reference_no,
                statuses=("Confirmed", "Completed"),
            )
            if dup_doc:
                dup_ref = dup_doc.get("reference_no") or ""
                dup_date = _normalize_sched_date(eff_date)
                return Response(
                    {
                        "success": False,
                        "message": (
                            f"Duplicate schedule: Patient already has a {dup_doc.get('status') or 'Confirmed'} "
                            f"schedule ({dup_ref}) for '{schedule.surgery_name}' on {dup_date}."
                        ),
                    },
                    status=400,
                )

            eff_staff = staff_val if "assigned_staff" in request.data else (schedule.assigned_staff or [])
            titles = {s.get("title") for s in eff_staff if isinstance(s, dict)}
            is_cath_cat = (
                str(getattr(schedule, "billTypeNo", "") or "").strip().upper() == "CAT01"
                or "CATH" in str(getattr(schedule, "surgery_category", "") or "").strip().upper()
            )
            is_minor_surgery_only = (
                not is_cath_cat
                and str(getattr(schedule, "surgery_type", "") or "").strip().lower() == "minor"
            )
            missing = []
            if not is_minor_surgery_only:
                if "Scrub Nurse" not in titles:
                    missing.append("Scrub Nurse")
                if "Anesthesia Technician" not in titles:
                    missing.append("Anesthesia Technician")
            if "Floor Nurse" not in titles:
                missing.append("Floor Nurse")

            if missing:
                return Response(
                    {"success": False, "message": f"Please assign at least one OT staff member in each category before confirming. Missing: {', '.join(missing)}."},
                    status=400,
                )

        schedule.lastmodified_by   = user_id
        schedule.lastmodified_date = timezone.now()
        schedule.save()

        if "assigned_staff" in request.data:
            try:
                hms_db["hospital_surgeryschedule"].update_one(
                    {"reference_no": reference_no},
                    {"$set": {"assigned_staff": staff_val}},
                )
            except Exception as pe:
                print(f"[ERROR] PyMongo assigned_staff update failed: {pe}")

        if new_status == "Confirmed":
            try:
                send_ot_schedule_whatsapp_to_doctors(schedule)
            except Exception as wa_err:
                print(f"[WhatsApp OT] Failed to send doctor notifications: {wa_err}")

        raw      = SurgeryScheduleSerializer(schedule).data

        enriched = _enrich(dict(raw))

        return Response(
            {"success": True, "message": f"Status updated to '{new_status}'", "data": enriched}
        )

    except Exception as e:
        return Response(
            {"success": False, "error": str(e), "traceback": traceback.format_exc()},
            status=500,
        )


def _extract_all_doctor_ids(schedule) -> set:
    """Extract all unique doctor IDs from surgeon_id, anaesthetist_id, additional_anaesthetists, and additional_doctors."""
    doc_ids = set()
    if schedule.surgeon_id:
        doc_ids.add(str(schedule.surgeon_id).strip())
    if schedule.anaesthetist_id:
        doc_ids.add(str(schedule.anaesthetist_id).strip())

    # additional_anaesthetists (JSON string or dict)
    raw_add_anes = getattr(schedule, "additional_anaesthetists", None) or "{}"
    try:
        data = json.loads(raw_add_anes) if isinstance(raw_add_anes, str) else raw_add_anes
        if isinstance(data, dict):
            for v in data.values():
                if v:
                    doc_ids.add(str(v).strip())
        elif isinstance(data, list):
            for v in data:
                if v:
                    doc_ids.add(str(v).strip())
    except Exception:
        pass

    # additional_doctors (JSON string or dict)
    raw_add_docs = getattr(schedule, "additional_doctors", None) or "{}"
    try:
        data = json.loads(raw_add_docs) if isinstance(raw_add_docs, str) else raw_add_docs
        if isinstance(data, dict):
            for v in data.values():
                if v:
                    doc_ids.add(str(v).strip())
        elif isinstance(data, list):
            for v in data:
                if v:
                    doc_ids.add(str(v).strip())
    except Exception:
        pass

    return {did for did in doc_ids if did}


def _build_ot_whatsapp_notifications(schedule):
    """Build deterministic template metadata and per-doctor payload hashes for a schedule."""
    doc_ids = sorted(_extract_all_doctor_ids(schedule))
    if not doc_ids:
        return None, None, []

    profiles = list(profile_collection.find({"employeeId": {"$in": doc_ids}}))
    profile_map = {str(p.get("employeeId")): p for p in profiles if p.get("employeeId")}

    patient_name = ""
    if schedule.ip_number:
        try:
            pt_info = _bulk_get_patient_info({schedule.ip_number})
            patient_name = pt_info.get(schedule.ip_number, {}).get("patient_name") or ""
        except Exception:
            pass
    if not patient_name:
        patient_name = schedule.ip_number or getattr(schedule, "uhid", None) or "—"

    surgery_name = str(schedule.surgery_name or "—").strip() or "—"

    def _format_time_ampm(time_val):
        if not time_val:
            return "--:--"
        if isinstance(time_val, datetime):
            return time_val.strftime("%I:%M %p")
        s = str(time_val).strip()
        m = re.search(r'(?:^|[T\s])(\d{2}:\d{2})', s)
        t_str = m.group(1) if m else s[:5]
        try:
            dt = datetime.strptime(t_str, "%H:%M")
            return dt.strftime("%I:%M %p")
        except Exception:
            return t_str

    def _fmt_dt(d_val, s_val, e_val):
        d_str = _normalize_sched_date(d_val)
        s_str = _format_time_ampm(s_val)
        e_str = _format_time_ampm(e_val)
        if d_str:
            return f"{d_str} ({s_str} - {e_str})"
        return "N/A"

    if schedule.status == "Rescheduled" or schedule.is_rescheduled:
        template_name = (os.getenv("BOTIFY_OT_RESCHEDULE_TEMPLATE_NAME") or "sh_ot_reschedule").strip()
        if schedule.postponed_date:
            prev_dt_str = _fmt_dt(schedule.postponed_date, schedule.post_startTime, schedule.post_endTime)
        else:
            prev_dt_str = _fmt_dt(schedule.scheduled_date, schedule.startTime, schedule.endTime)
        revised_dt_str = _fmt_dt(schedule.rescheduled_date, schedule.rescheduled_startTime, schedule.rescheduled_endTime)
        reason_str = str(schedule.rescheduled_remarks or schedule.remarks or "N/A").strip()
        template_type = "reschedule"
    elif schedule.status == "Postponed" or schedule.is_postponed:
        template_name = (os.getenv("BOTIFY_OT_POST_SCHEDULE_TEMPLATE_NAME") or "sh_ot_post_schedule").strip()
        prev_dt_str = _fmt_dt(schedule.scheduled_date, schedule.startTime, schedule.endTime)
        revised_dt_str = _fmt_dt(schedule.postponed_date, schedule.post_startTime, schedule.post_endTime)
        reason_str = str(schedule.postponed_remarks or schedule.remarks or "N/A").strip()
        template_type = "postponed"
    else:
        template_name = (os.getenv("BOTIFY_OT_SCHEDULE_TEMPLATE_NAME") or "sh_ot_schedule").strip()
        date_str = _normalize_sched_date(schedule.scheduled_date)
        date_time_str = _fmt_dt(schedule.scheduled_date, schedule.startTime, schedule.endTime)
        template_type = "initial"

    items = []
    for doc_id in doc_ids:
        doc_profile = profile_map.get(doc_id)
        if not doc_profile:
            items.append((doc_id, str(doc_id), "N/A", [], None, f"Doctor profile not found for ID: {doc_id} in Global profile collection"))
            continue

        phone = doc_profile.get("mobileNumber") or doc_profile.get("phoneNumber") or doc_profile.get("guardianNumber")
        doc_name = doc_profile.get("employeeName") or str(doc_id)
        if not phone:
            items.append((doc_id, doc_name, "N/A", [], None, f"Mobile number missing in Global profile for Dr. {doc_name} ({doc_id})"))
            continue

        clean_phone = re.sub(r'\D', '', str(phone))
        if len(clean_phone) == 10:
            clean_phone = f"91{clean_phone}"

        if template_type in ["reschedule", "postponed"]:
            template_data = [
                str(doc_name),
                str(patient_name),
                str(surgery_name),
                str(prev_dt_str),
                str(reason_str),
                str(revised_dt_str),
            ]
        else:
            template_data = [
                str(doc_name),
                str(date_str),
                str(patient_name),
                str(surgery_name),
                str(date_time_str),
            ]

        sig_src = json.dumps(
            {
                "doc_id": str(doc_id),
                "phone": str(clean_phone),
                "template_name": str(template_name),
                "template_type": str(template_type),
                "template_data": [str(x) for x in template_data],
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        payload_hash = hashlib.sha256(sig_src.encode("utf-8")).hexdigest()
        items.append((doc_id, doc_name, clean_phone, template_data, payload_hash, None))

    return template_name, template_type, items


def _seed_legacy_whatsapp_signatures_if_missing(schedule) -> dict:
    """For legacy Confirmed schedules lacking stored hashes, infer them from matching communication logs."""
    try:
        ref_no = str(getattr(schedule, "reference_no", "") or "").strip()
        if not ref_no:
            return {}
        sched_doc = hms_db["hospital_surgeryschedule"].find_one(
            {"reference_no": ref_no},
            {"whatsapp_sent_signatures": 1, "lastmodified_date": 1},
        )
        existing = dict((sched_doc or {}).get("whatsapp_sent_signatures") or {})
        if existing or str(getattr(schedule, "status", "") or "").strip() != "Confirmed":
            return existing

        prev_lmd = (sched_doc or {}).get("lastmodified_date") or getattr(schedule, "lastmodified_date", None)
        if not isinstance(prev_lmd, datetime):
            return existing
        prev_lmd_naive = prev_lmd.replace(tzinfo=None)

        template_name, _, items = _build_ot_whatsapp_notifications(schedule)
        if not template_name:
            return existing

        seeded = {}
        win_start = prev_lmd_naive - timedelta(seconds=60)
        win_end = prev_lmd_naive + timedelta(seconds=300)
        for doc_id, _, clean_phone, _, payload_hash, err in items:
            if err or not payload_hash:
                continue
            matched_log = hms_db["hospital_communicationlog"].find_one(
                {
                    "patient_id": str(doc_id),
                    "template_name": template_name,
                    "recipient": str(clean_phone),
                    "status": "Success",
                    "created_date": {"$gte": win_start, "$lte": win_end},
                },
                {"_id": 1},
            )
            if matched_log:
                seeded[str(doc_id)] = payload_hash

        if seeded:
            hms_db["hospital_surgeryschedule"].update_one(
                {"reference_no": ref_no},
                {"$set": {"whatsapp_sent_signatures": seeded}},
            )
        return seeded
    except Exception:
        return {}


def send_ot_schedule_whatsapp_to_doctors(schedule):
    """
    Sends WhatsApp notifications to all assigned doctors/anaesthetists using appropriate Botify templates,
    skipping any recipient whose exact template payload was already sent (prevents duplicate messages when
    a schedule is reverted/re-confirmed or unchanged).
    """
    try:
        template_name, template_type, items = _build_ot_whatsapp_notifications(schedule)
        if not items:
            print(f"[WhatsApp OT] No doctor IDs found in schedule {schedule.reference_no}")
            return {"success": False, "error": "No doctor IDs specified"}

        ref_no = str(getattr(schedule, "reference_no", "") or "").strip()
        sched_doc = hms_db["hospital_surgeryschedule"].find_one(
            {"reference_no": ref_no},
            {"whatsapp_sent_signatures": 1},
        )
        existing_sigs = dict((sched_doc or {}).get("whatsapp_sent_signatures") or {})

        botify_apikey = (os.getenv("BOTIFY_API_KEY") or "").strip()
        if botify_apikey.startswith("Bearer "):
            auth_header = botify_apikey
        else:
            auth_header = f"Bearer {botify_apikey}"

        botify_url = "https://login.botify.in/api/whatsapp/external"
        headers = {
            "Authorization": auth_header,
            "Content-Type": "application/json"
        }

        sender_number = os.getenv("WHATSAPP_SENDER_NUMBER", "WhatsApp API")

        def _log_to_db(doc_id, doc_name, phone_val, status_val, details_val, payload_hash=None):
            try:
                last_doc = hms_db["hospital_communicationlog"].find_one({"id": {"$exists": True, "$type": "number"}}, sort=[("id", -1)])
                next_id = (int(last_doc["id"]) + 1) if (last_doc and isinstance(last_doc.get("id"), (int, float))) else 1

                log_doc = {
                    "id": next_id,
                    "patient_id": str(doc_id or ""),
                    "patient_name": str(doc_name or ""),
                    "type": "WhatsApp",
                    "sender": sender_number,
                    "recipient": str(phone_val or ""),
                    "status": status_val,
                    "details": details_val,
                    "template_name": template_name,
                    "reference_no": ref_no,
                    "created_by": "system",
                    "created_date": timezone.now(),
                    "branch_code": getattr(schedule, "branch_code", None) or "SHB001",
                    "hospital_code": getattr(schedule, "hospital_code", None) or "SH001"
                }
                if payload_hash:
                    log_doc["payload_hash"] = payload_hash
                hms_db["hospital_communicationlog"].insert_one(log_doc)
            except Exception as log_ex:
                print(f"[WhatsApp OT] Direct PyMongo logging failed: {log_ex}")

        results = []
        for doc_id, doc_name, clean_phone, template_data, payload_hash, err in items:
            if err:
                print(f"[WhatsApp OT] {err}")
                _log_to_db(doc_id, doc_name, clean_phone, "Failed", err)
                continue

            # Deduplicate: skip if exact notification content was already sent successfully
            already_on_schedule = existing_sigs.get(str(doc_id)) == payload_hash
            already_in_log = already_on_schedule or (
                hms_db["hospital_communicationlog"].find_one(
                    {
                        "patient_id": str(doc_id),
                        "template_name": template_name,
                        "status": "Success",
                        "payload_hash": payload_hash,
                    },
                    {"_id": 1},
                )
                is not None
            )
            if already_in_log:
                print(
                    f"[WhatsApp OT ({template_type})] Skipping duplicate notification for "
                    f"Dr. {doc_name} ({clean_phone}) on {ref_no} (unchanged details)"
                )
                results.append({
                    "doctor_id": doc_id,
                    "doctor_name": doc_name,
                    "success": True,
                    "skipped": True,
                    "reason": "Duplicate notification skipped (no changes)",
                })
                continue

            components = [
                {
                    "type": "body",
                    "parameters": [{"type": "text", "text": str(p)} for p in template_data]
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
                print(f"[WhatsApp OT ({template_type})] Botify response for Dr. {doc_name} ({clean_phone}): {r.status_code} {r.text}")

                is_success = r.status_code in [200, 201]
                details_text = f"OT Schedule ({template_type}) notification sent to Dr. {doc_name} ({clean_phone}). Response: {r.text}"
                _log_to_db(doc_id, doc_name, clean_phone, "Success" if is_success else "Failed", details_text, payload_hash=payload_hash if is_success else None)

                if is_success and ref_no:
                    hms_db["hospital_surgeryschedule"].update_one(
                        {"reference_no": ref_no},
                        {"$set": {f"whatsapp_sent_signatures.{doc_id}": payload_hash}},
                    )

                results.append({"doctor_id": doc_id, "doctor_name": doc_name, "success": is_success, "response": r.text})

            except Exception as req_ex:
                err_msg = f"OT Schedule ({template_type}) WhatsApp request error for Dr. {doc_name} ({clean_phone}): {str(req_ex)}"
                print(f"[WhatsApp OT] {err_msg}")
                _log_to_db(doc_id, doc_name, clean_phone, "Failed", err_msg)
                results.append({"doctor_id": doc_id, "doctor_name": doc_name, "success": False, "error": str(req_ex)})

        return {"success": True, "results": results}

    except Exception as e:
        print(f"[WhatsApp OT] Error sending doctor messages: {e}")
        return {"success": False, "error": str(e)}


# Alias for backward compatibility
def send_ot_reschedule_whatsapp_to_doctors(schedule):
    return send_ot_schedule_whatsapp_to_doctors(schedule)





@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def ot_staffs(request):
    """Get list of ACTIVE OT staff (DEPT021 / DEPT027) from backend_diagnostics_profile,
    filtered by is_active=True in backend_diagnostics_user"""
    try:
        global_db = client[os.getenv('GLOBAL_DB_NAME', 'Global')]
        diagnostics_collection = global_db['backend_diagnostics_profile']
        user_collection = global_db['backend_diagnostics_user']

        OT_DEPARTMENTS = ["DEPT021", "DEPT027"]

        # 1. Active employee IDs from the user collection
        active_ids = [
            str(u["employeeId"]).strip()
            for u in user_collection.find(
                {"is_active": True},
                {"employeeId": 1, "_id": 0},
            )
            if u.get("employeeId") is not None
        ]

        if not active_ids:
            return Response([], status=200)

        # 2. OT staff from the profile collection, restricted to active IDs
        staffs = list(diagnostics_collection.find(
            {
                "$and": [
                    {"$or": [
                        {"department": {"$in": OT_DEPARTMENTS}},
                        {"departmentCode": {"$in": OT_DEPARTMENTS}},
                    ]},
                    {"employeeId": {"$in": active_ids}},
                ]
            },
            {"employeeId": 1, "employeeName": 1, "_id": 0}
        ))

        return Response(staffs, status=200)
    except Exception as e:
        return Response({"error": str(e)}, status=500)

        
@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def list_diagnosis(request):
    """
    Fetch all active diagnosis records from hospital_diagnosis collection (HMS DB).
    Returns: { success: true, data: [{ diagnostics_id, diagnostics_name }] }
    """
    try:
        cursor = hms_db["hospital_diagnosis"].find(
            {"is_active": True},
            {"diagnostics_id": 1, "diagnostics_name": 1, "_id": 0},
        ).sort("diagnostics_name", 1)

        data = [
            {
                "diagnostics_id":   doc.get("diagnostics_id"),
                "diagnostics_name": doc.get("diagnostics_name", ""),
            }
            for doc in cursor
        ]

        return Response({"success": True, "data": data})

    except Exception as e:
        return Response(
            {"success": False, "error": str(e), "traceback": traceback.format_exc()},
            status=500,
        )


@api_view(["POST"])
@permission_classes([HasRoleAndDataPermission])
def create_diagnosis(request):
    """Create a new diagnosis record in hospital_diagnosis (or reactivate an inactive match)."""
    try:
        raw_name = (
            request.data.get("diagnostics_name")
            or request.data.get("diagnosis_name")
            or request.data.get("name")
            or ""
        )
        name = str(raw_name).strip()
        if not name:
            return Response(
                {"success": False, "message": "Diagnosis name is required"},
                status=400,
            )

        col = hms_db["hospital_diagnosis"]
        name_regex = re.compile(f"^{re.escape(name)}$", re.IGNORECASE)
        existing = col.find_one({"diagnostics_name": name_regex})

        if existing:
            if existing.get("is_active", True):
                return Response(
                    {"success": False, "message": "Diagnosis with this name already exists"},
                    status=400,
                )
            col.update_one(
                {"_id": existing["_id"]},
                {"$set": {"diagnostics_name": name, "is_active": True}},
            )
            return Response(
                {
                    "success": True,
                    "message": "Diagnosis added successfully",
                    "data": {
                        "diagnostics_id": existing.get("diagnostics_id"),
                        "diagnostics_name": name,
                        "is_active": True,
                    },
                },
                status=201,
            )

        max_id = 0
        for doc in col.find({}, {"diagnostics_id": 1, "_id": 0}):
            try:
                val = int(doc.get("diagnostics_id") or 0)
                if val > max_id:
                    max_id = val
            except (TypeError, ValueError):
                pass

        next_id = max_id + 1
        new_doc = {
            "diagnostics_id": int(next_id),
            "diagnostics_name": name,
            "is_active": True,
        }
        col.insert_one(new_doc)

        return Response(
            {
                "success": True,
                "message": "Diagnosis added successfully",
                "data": {
                    "diagnostics_id": int(next_id),
                    "diagnostics_name": name,
                    "is_active": True,
                },
            },
            status=201,
        )

    except Exception as e:
        return Response(
            {"success": False, "error": str(e), "traceback": traceback.format_exc()},
            status=500,
        )


@api_view(["PUT", "PATCH"])
@permission_classes([HasRoleAndDataPermission])
def update_diagnosis(request, diagnostics_id):
    """Update an active diagnosis name in hospital_diagnosis."""
    try:
        try:
            diag_id = int(diagnostics_id)
        except (TypeError, ValueError):
            return Response({"success": False, "message": "Invalid diagnostics_id"}, status=400)

        raw_name = (
            request.data.get("diagnostics_name")
            or request.data.get("diagnosis_name")
            or request.data.get("name")
            or ""
        )
        name = str(raw_name).strip()
        if not name:
            return Response(
                {"success": False, "message": "Diagnosis name is required"},
                status=400,
            )

        col = hms_db["hospital_diagnosis"]
        existing = col.find_one({"diagnostics_id": diag_id, "is_active": True})
        if not existing:
            return Response({"success": False, "message": "Diagnosis not found"}, status=404)

        dup = col.find_one({
            "diagnostics_name": re.compile(f"^{re.escape(name)}$", re.IGNORECASE),
            "diagnostics_id": {"$ne": diag_id},
            "is_active": True,
        })
        if dup:
            return Response(
                {"success": False, "message": "Diagnosis with this name already exists"},
                status=400,
            )

        col.update_one(
            {"diagnostics_id": diag_id},
            {"$set": {"diagnostics_name": name}},
        )

        return Response(
            {
                "success": True,
                "message": "Diagnosis updated successfully",
                "data": {
                    "diagnostics_id": diag_id,
                    "diagnostics_name": name,
                    "is_active": True,
                },
            }
        )

    except Exception as e:
        return Response(
            {"success": False, "error": str(e), "traceback": traceback.format_exc()},
            status=500,
        )


@api_view(["DELETE"])
@permission_classes([HasRoleAndDataPermission])
def delete_diagnosis(request, diagnostics_id):
    """Soft-delete a diagnosis record (set is_active=False) in hospital_diagnosis."""
    try:
        try:
            diag_id = int(diagnostics_id)
        except (TypeError, ValueError):
            return Response({"success": False, "message": "Invalid diagnostics_id"}, status=400)

        col = hms_db["hospital_diagnosis"]
        existing = col.find_one({"diagnostics_id": diag_id, "is_active": True})
        if not existing:
            return Response({"success": False, "message": "Diagnosis not found"}, status=404)

        col.update_one(
            {"diagnostics_id": diag_id},
            {"$set": {"is_active": False}},
        )

        return Response({"success": True, "message": "Diagnosis deleted successfully"})

    except Exception as e:
        return Response(
            {"success": False, "error": str(e), "traceback": traceback.format_exc()},
            status=500,
        )
   
  

def convert_decimals(obj):
    if isinstance(obj, list):
        return [convert_decimals(i) for i in obj]
    elif isinstance(obj, dict):
        return {k: convert_decimals(v) for k, v in obj.items()}
    elif isinstance(obj, Decimal128):
        return float(obj.to_decimal())
    return obj

@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def get_pharmacy_items(request):
    """
    Search hospital_pharmacyitem by item_name prefix.
    Returns only is_active=True, is_blocked=False items.
    No stock/batch/MRP lookup needed here.
    """
    try:
        search        = request.GET.get("search", "").strip()
        branch_code   = request.data.get("auth-branch-code",   "system")
        hospital_code = request.data.get("auth-hospital-code", "system")

        if len(search) < 2:
            return JsonResponse({"success": True, "data": []})

        client   = MongoClient(os.getenv("GLOBAL_DB_HOST"))
        mongo_db = client["HMS"]

        pipeline = [
            {
                "$match": {
                    "branch_code":   branch_code,
                    "hospital_code": hospital_code,
                    "is_active":     True,
                    "is_blocked":    False,
                    "item_name": {
                        "$regex":   f"^{search}",   # prefix-anchored = uses index
                        "$options": "i"
                    }
                }
            },
            {
                "$project": {
                    "_id":       0,
                    "item_id":   1,
                    "item_name": 1,
                }
            },
            { "$limit": 30 }
        ]

        data = list(mongo_db["hospital_pharmacyitem"].aggregate(pipeline))

        return JsonResponse({"success": True, "data": data})

    except Exception as e:
        print("Error in get_pharmacy_items:", str(e))
        return JsonResponse({"success": False, "message": str(e)}, status=500)


# ─── NEW: Medicine Packages ────────────────────────────────────────────────────
@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def get_medicine_packages(request):
    """
    Fetch active medicine packages from hospital_medicine_package collection (HMS DB),
    scoped to outlet/branch/hospital, for use in the OT Medicine Request "Select
    from Package" flow.

    Query params:
        outlet_code   (optional, defaults to OLET001)
        search        (optional, filters by medPackage_name, case-insensitive)

    Returns:
        { success: true, data: [ { medPackage_id, medPackage_name, items: [...], is_active }, ... ] }
    """
    try:
        outlet_code = request.GET.get("outlet_code", "OLET001")
        search = request.GET.get("search", "").strip()
        branch_code = request.data.get("auth-branch-code", "system")
        hospital_code = request.data.get("auth-hospital-code", "system")

        mongo_client = MongoClient(os.getenv("GLOBAL_DB_HOST"))
        mongo_db = mongo_client[os.getenv("HMS_DB_NAME", "HMS")]

        query = {
            "outlet_code": outlet_code,
            "branch_code": branch_code,
            "hospital_code": hospital_code,
            "is_active": True,
        }

        if search:
            query["medPackage_name"] = {"$regex": search, "$options": "i"}

        cursor = (
            mongo_db["hospital_medicine_package"]
            .find(
                query,
                {
                    "_id": 0,
                    "medPackage_id": 1,
                    "medPackage_name": 1,
                    "items": 1,
                    "is_active": 1,
                    "outlet_code": 1,
                },
            )
            .sort("medPackage_name", 1)
        )

        data = list(cursor)
        data = convert_decimals(data)

        mongo_client.close()

        return Response({"success": True, "data": data}, status=200)

    except Exception as e:
        return Response(
            {
                "success": False,
                "error": str(e),
                "traceback": traceback.format_exc(),
            },
            status=500,
        )

def generate_ot_request_no():
    """
    Atomic, concurrency-safe counter in HMS.counters.
    Document: { _id: "OT_MEDICINE_REQUEST", seq: <int> }
    Returns "OT1", "OT2", ...
    """
    counter = hms_db["counters"].find_one_and_update(
        {"_id": "OT_MEDICINE_REQUEST"},
        {"$inc": {"seq": 1}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return f"OT{counter['seq']}"


def generate_cath_request_no():
    """
    Atomic, concurrency-safe counter in HMS.counters.
    Document: { _id: "CATH_MEDICINE_REQUEST", seq: <int> }
    Returns "CATH01", "CATH02", ...
    """
    counter = hms_db["counters"].find_one_and_update(
        {"_id": "CATH_MEDICINE_REQUEST"},
        {"$inc": {"seq": 1}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return f"CATH{int(counter['seq']):02d}"

def _resolve_doctor_employee_id(raw_doctor):
    """Resolves a doctor name or employeeId using the module-level profile_collection."""
    doctor_id = str(raw_doctor or "").strip()
    if not doctor_id or doctor_id.isdigit():
        return doctor_id
    try:
        doc_profile = profile_collection.find_one(
            {"$or": [{"employeeName": doctor_id}, {"employeeId": doctor_id}]},
            {"employeeId": 1},
        )
        if doc_profile and doc_profile.get("employeeId"):
            return str(doc_profile.get("employeeId")).strip()
    except Exception as e:
        print("Doctor lookup error:", e)
    return doctor_id


@api_view(["POST"])
@permission_classes([HasRoleAndDataPermission])
def save_ot_medicine_ward_request(request):
    lock_key = None
    mongo_db = hms_db
    try:
        data = request.data
        print(data)

        current_user = data.get("auth-user-id", "system")
        branch_code = data.get("auth-branch-code", "system")
        hospital_code = data.get("auth-hospital-code", "system")
        raw_outlet = str(data.get("outlet_code") or "").strip()
        outlet_code = raw_outlet if raw_outlet and raw_outlet.lower() != "system" else "OLET001"

        medicine_particulars = data.get("medicine_particulars", [])

        client_request_id = data.get("client_request_id") or ""
        force_duplicate = bool(data.get("force_duplicate", False))

        # --- Doctor & Patient Settings ---
        doctor_id = _resolve_doctor_employee_id(
            data.get("doctor_id") or data.get("doctorId") or data.get("doctor") or ""
        )

        # Resolve Room No
        raw_r = str(data.get("roomNo") or data.get("room_no") or "").strip()
        if raw_r in ["", "-", "None", "null"]:
            raw_r = str(data.get("wardName") or data.get("ward_name") or "").strip()
        if raw_r in ["-", "None", "null"]:
            raw_r = ""
        room_no = raw_r

        if not room_no:
            adm_doc = mongo_db["hospital_admission"].find_one({
                "$or": [{"uhid": data.get("uhid")}, {"ipNumber": data.get("ipNumber")}],
                "is_admitted": True,
                "is_cancelled": {"$ne": True},
                "is_discharged": {"$ne": True}
            })
            if adm_doc:
                for field in ["roomShiftingDetails", "roomShitingDetails", "room_details"]:
                    shifting = adm_doc.get(field, [])
                    if shifting and isinstance(shifting, list):
                        active_shift = next((s for s in shifting if s.get("is_roomActive")), None)
                        if not active_shift and shifting:
                            active_shift = shifting[-1]
                        if active_shift and isinstance(active_shift, dict):
                            found_room = active_shift.get("newRoomNo") or active_shift.get("roomNo") or active_shift.get("roomNumber") or active_shift.get("room_number")
                            if found_room:
                                room_no = str(found_room).strip()
                                break

        # Strip item names from particulars before saving
        cleaned_particulars = []
        for item in (medicine_particulars or []):
            orig_q = float(item.get("requested_qty", item.get("qty", item.get("quantity", 0))) or 0)
            cleaned_item = {
                "item_id": item.get("item_id"),
                "requested_qty": orig_q,
                "dispatch_status": "pending",
                "dispatched_qty": None,
                "substituted_qty": 0.0,
                "pharmacy_bills": [],
                "deleted_qty": 0.0,
                "deleted_remarks": None,
                "deleted_by": None,
                "deleted_date": None,
                "transferred_to": None,
                "transferred_qty": 0.0,
                "dosage": item.get("dosage", ""),
                "noOfDays": item.get("noOfDays", ""),
                "remark": item.get("remark", ""),
                "dose": item.get("dose", ""),
                "doseUnit": item.get("doseUnit") or item.get("doseunit") or "",
                "route": item.get("route", "")
            }
            cleaned_particulars.append(cleaned_item)

        raw_ip = str(data.get("ipNumber") or data.get("inpatient_number") or "").strip()

        # --- Idempotency & Duplicate Prevention Guard (atomic client_request_id + 15s window) ---
        med_signature = canonical_item_signature(
            cleaned_particulars, id_keys=("item_id",), name_key="", qty_keys=("requested_qty", "qty", "quantity")
        )
        proceed, early_resp, lock_key = acquire_ward_request_guard(
            mongo_db,
            req_type="MEDICINE",
            client_request_id=client_request_id,
            uhid=str(data.get("uhid") or "").strip(),
            ip_number=raw_ip,
            signature=med_signature,
            force_duplicate=force_duplicate,
            auto_suppress_seconds=15,
            check_same_day_warning=False,
            collection_specs=[{
                "collection": "hospital_wardrequest",
                "items_field": "medicine_particulars",
                "date_field": "ward_request_date",
                "ip_field": "inpatient_number",
                "pk_field": "ward_request_id",
                "bill_fields": ("request_no",),
                "id_keys": ("item_id",),
                "qty_keys": ("requested_qty", "qty", "quantity"),
                "extra_query": {"is_ward_request": True, "ward_request_status": "Pending"},
                "build_suppressed_payload": lambda cand, bill_val, bill_id: {
                    "success": True,
                    "message": "Medicine ward request already received",
                    "id": cand.get("ward_request_id"),
                    "ward_request_id": cand.get("ward_request_id"),
                    "request_no": cand.get("request_no"),
                    "bill_no": None,
                },
            }],
        )
        if not proceed:
            return early_resp

        raw_surgery_type = str(
            data.get("billTypeNo")
            or data.get("surgeryCategory")
            or data.get("surgery_category")
            or ""
        ).strip()
        if not raw_surgery_type and data.get("surgeryRef"):
            sched_doc = mongo_db["hospital_surgeryschedule"].find_one(
                {"reference_no": str(data.get("surgeryRef")).strip()},
                {"billTypeNo": 1, "surgery_category": 1, "_id": 0},
            )
            if sched_doc:
                raw_surgery_type = str(
                    sched_doc.get("billTypeNo") or sched_doc.get("surgery_category") or ""
                ).strip()

        raw_bm_input = str(data.get("billing_mode") or "").strip().upper()
        is_cath_lab = (
            raw_surgery_type.upper() == "CAT01"
            or "CATH" in raw_surgery_type.upper()
            or "CATH" in raw_bm_input
        )
        req_no = generate_cath_request_no() if is_cath_lab else generate_ot_request_no()
        default_billing_mode = "CATH REQUEST" if is_cath_lab else "OT REQUEST"

        # Create Ward Request in hospital_wardrequest
        wr = HospitalWardRequest(
            branch_code=branch_code,
            outlet_code=outlet_code,
            hospital_code=hospital_code,
            is_active=True,
            request_no=req_no,
            ward_request_date=timezone.now() if "timezone" in globals() else datetime.now(),
            uhid=data.get("uhid"),
            inpatient_number=data.get("ipNumber") or data.get("inpatient_number"),
            patientname=None,
            age=data.get("age") if data.get("age") not in ("", None) else None,
            doctor_id=doctor_id,
            room_no=room_no,
            billing_mode=data.get("billing_mode") or ("DISCHARGE MEDICINE" if data.get("is_discharge") else default_billing_mode),
            bill_type=data.get("bill_type") or 18,
            is_ward_request=True,
            Package_id=str(data.get("Package_id") or data.get("package_id") or ""),
            medicine_particulars=cleaned_particulars,
            ward_request_status="Pending",
            is_dispatched=False,
            dispatch_status="pending",
            is_received=False,
            pending_returns=[],
            history=[],
            created_by=current_user,
        )
        wr.save()

        # Ensure native BSON list storage in MongoDB (Djongo JSONField may serialize lists as JSON strings)
        mongo_db["hospital_wardrequest"].update_one(
            {"ward_request_id": wr.ward_request_id},
            {"$set": {
                "medicine_particulars": cleaned_particulars,
                "pending_returns": [],
                "history": [],
            }},
        )

        response_payload = {
            "success": True,
            "message": "OT medicine ward request saved successfully",
            "id": wr.ward_request_id,
            "ward_request_id": wr.ward_request_id,
            "bill_id": wr.ward_request_id,
            "request_no": req_no,
            "bill_no": None,
        }
        complete_ward_request_guard(mongo_db, lock_key, response_payload)
        return Response(response_payload)

    except Exception as e:
        fail_ward_request_guard(mongo_db, lock_key)
        print(traceback.format_exc())
        return Response({"success": False, "error": str(e)}, status=500)


def _append_ward_request_history(existing_doc, entry):
    """Safely append an audit entry to a ward request's history list."""
    raw_hist = existing_doc.get("history")
    if isinstance(raw_hist, str):
        try:
            raw_hist = json.loads(raw_hist)
        except Exception:
            raw_hist = []
    hist = list(raw_hist) if isinstance(raw_hist, list) else []
    hist.append(entry)
    return hist


def _find_ot_ward_request(db, record_id):
    """Locate an OT medicine ward request in hospital_wardrequest first, then legacy hospital_pharmacybilling."""
    wr_col = db["hospital_wardrequest"]
    doc = wr_col.find_one({"ward_request_id": record_id, "is_ward_request": True})
    if doc:
        return wr_col, "ward_request_id", doc, True

    pb_col = db["hospital_pharmacybilling"]
    doc = pb_col.find_one({"Bill_id": record_id, "is_ward_request": True})
    if doc:
        return pb_col, "Bill_id", doc, False

    return None, None, None, False
    


@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def get_ot_medicine_ward_requests(request):
    try:
        uhid = request.query_params.get("uhid")
        ip_number = request.query_params.get("ipNumber")
        from_date_str = request.query_params.get("from_date") or request.query_params.get("fromDate")
        to_date_str = request.query_params.get("to_date") or request.query_params.get("toDate")
        pending_only = (request.query_params.get("pending_only") == "true" or
                        request.query_params.get("pendingOnly") == "true")
        billing_mode_param = (
            request.query_params.get("billing_mode")
            or request.query_params.get("billingMode")
            or ""
        ).strip().upper()
        surgery_type_param = (
            request.query_params.get("surgery_type")
            or request.query_params.get("billTypeNo")
            or ""
        ).strip().upper()

        allowed_modes = []
        if billing_mode_param:
            for part in billing_mode_param.split(","):
                p_clean = part.strip().upper()
                if p_clean in ("OT REQUEST", "CATH REQUEST") and p_clean not in allowed_modes:
                    allowed_modes.append(p_clean)
        elif surgery_type_param in ("CAT01", "CATH", "CATH LAB"):
            allowed_modes = ["CATH REQUEST"]
        elif surgery_type_param in ("SUR01", "SURGERY"):
            allowed_modes = ["OT REQUEST"]

        if not allowed_modes:
            allowed_modes = ["OT REQUEST", "CATH REQUEST"]

        mode_patterns = [
            re.compile(r"^\s*" + re.escape(m).replace(r"\ ", r"\s+") + r"\s*$", re.IGNORECASE)
            for m in allowed_modes
        ]
        bm_filter = {"billing_mode": {"$in": mode_patterns}}

        wr_query = {
            "is_ward_request": True,
            "$and": [
                {
                    "$or": [
                        {"is_active": {"$ne": False}, "ward_request_status": {"$ne": "Cancelled"}},
                        {"dispatch_status": "deleted"},
                    ]
                },
                bm_filter,
            ],
        }
        pb_query = {
            "is_ward_request": True,
            "billing_mode": {"$in": mode_patterns},
            "is_cancelled": {"$ne": True},
            "is_deleted": {"$ne": True},
        }

        if uhid:
            wr_query["uhid"] = uhid
            pb_query["uhid"] = uhid

        if ip_number:
            wr_query["inpatient_number"] = ip_number
            pb_query["inpatient_number"] = ip_number

        if from_date_str or to_date_str:
            date_cond = {}
            if from_date_str:
                try:
                    f_dt = datetime.strptime(str(from_date_str).strip()[:10], "%Y-%m-%d")
                    date_cond["$gte"] = f_dt
                except Exception:
                    pass
            if to_date_str:
                try:
                    t_dt = datetime.strptime(str(to_date_str).strip()[:10], "%Y-%m-%d").replace(hour=23, minute=59, second=59)
                    date_cond["$lte"] = t_dt
                except Exception:
                    pass
            if date_cond:
                date_or = [
                    {"ward_request_date": date_cond},
                    {"created_date": date_cond}
                ]
                wr_query["$and"].append({"$or": date_or})
                pb_query["$or"] = date_or

        # ✅ Two DB connections
        hms_client = MongoClient(os.getenv("GLOBAL_DB_HOST"))
        hms_db = hms_client[os.getenv("HMS_DB_NAME", "HMS")]

        global_client = MongoClient(os.getenv("GLOBAL_DB_HOST"))
        global_db = global_client[os.getenv("GLOBAL_DB_NAME", "Global")]

        wr_docs = list(hms_db["hospital_wardrequest"].find(wr_query).sort("ward_request_date", -1))
        pb_docs = list(hms_db["hospital_pharmacybilling"].find(pb_query).sort("ward_request_date", -1))

        def _sort_key(d):
            dt = d.get("ward_request_date") or d.get("created_date")
            if not dt or not isinstance(dt, datetime):
                return datetime.min
            if dt.tzinfo is not None:
                return dt.astimezone(pytz.utc).replace(tzinfo=None)
            return dt

        requests_data = sorted(wr_docs + pb_docs, key=_sort_key, reverse=True)

        # ✅ -------------------------------
        # STEP 1: Collect all item_ids (including substitute_for), outlet codes, and ward_request_ids
        # ✅ -------------------------------
        all_item_ids = set()
        all_outlet_codes = set()
        all_wr_ids = set()

        for doc in requests_data:
            wr_id = doc.get("ward_request_id")
            if wr_id is not None:
                all_wr_ids.add(wr_id)
                all_wr_ids.add(str(wr_id))

            items = doc.get("medicine_particulars", [])

            if isinstance(items, str):
                try:
                    items = json.loads(items)
                except Exception:
                    items = []

            for itm in items:
                if isinstance(itm, str):
                    try:
                        itm = json.loads(itm)
                    except Exception:
                        continue

                if isinstance(itm, dict):
                    for key_name in ("item_id", "substitute_for"):
                        iid = itm.get(key_name)
                        if iid not in (None, ""):
                            all_item_ids.add(iid)
                            try:
                                all_item_ids.add(int(iid))
                            except (TypeError, ValueError):
                                pass
                    t_to = str(itm.get("transferred_to") or "").strip()
                    if t_to:
                        all_outlet_codes.add(t_to)

        # Fetch transfer link documents for these ward requests
        transfer_by_wr_item = {}
        if all_wr_ids:
            for tr in hms_db["hospital_wardrequest_transfer"].find(
                {"ward_request_id": {"$in": list(all_wr_ids)}},
                {"_id": 0},
            ):
                tr_wr = str(tr.get("ward_request_id") or "")
                t_to = str(tr.get("transferred_to") or "").strip()
                t_src = str(tr.get("source_outlet") or "").strip()
                if t_to:
                    all_outlet_codes.add(t_to)
                if t_src:
                    all_outlet_codes.add(t_src)
                for ti in (tr.get("items") or []):
                    if not isinstance(ti, dict):
                        continue
                    tk = str(ti.get("item_id") or "").strip()
                    if tr_wr and tk:
                        transfer_by_wr_item[(tr_wr, tk)] = {
                            "transfer_id": tr.get("transfer_id") or "",
                            "source_outlet": t_src,
                            "transferred_to": t_to,
                            "transfer_status": tr.get("status") or "Pending",
                            "transferred_qty": float(ti.get("transferred_qty") or 0),
                            "transfer_dispatched_qty": float(ti.get("dispatched_qty") or 0),
                            "transfer_bills": ti.get("pharmacy_bills") or [],
                            "transferred_date": tr.get("transferred_date"),
                        }

        outlet_map = {}
        if all_outlet_codes:
            for o in hms_db["hospital_outlets"].find(
                {"outlet_code": {"$in": list(all_outlet_codes)}},
                {"outlet_code": 1, "outlet_name": 1, "_id": 0},
            ):
                oc = str(o.get("outlet_code") or "").strip()
                if oc:
                    outlet_map[oc] = o.get("outlet_name") or oc

        # ✅ -------------------------------
        # STEP 2: Fetch item names in one query
        # ✅ -------------------------------
        item_map = {}

        if all_item_ids:
            item_collection = hms_db["hospital_pharmacyitem"]

            item_docs = item_collection.find(
                {"item_id": {"$in": list(all_item_ids)}},
                {"item_id": 1, "item_name": 1, "_id": 0}
            )

            for item in item_docs:
                iname = item.get("item_name", "")
                iid = item.get("item_id")
                item_map[iid] = iname
                if iid is not None:
                    item_map[str(iid)] = iname

        # ✅ -------------------------------
        # STEP 3: Fetch bill type names
        # ✅ -------------------------------
        bill_types = {
            doc.get("bill_type")
            for doc in requests_data
            if doc.get("bill_type") is not None
        }

        billtype_map = {}

        if bill_types:
            billtype_collection = hms_db["hospital_billtype"]

            billtype_map = {
                bt.get("bill_type"): bt.get("bill_name", "")
                for bt in billtype_collection.find(
                    {"bill_type": {"$in": list(bill_types)}},
                    {"bill_type": 1, "bill_name": 1, "_id": 0}
                )
            }

        # ✅ -------------------------------
        # STEP 4: Fetch doctor names from Global DB
        # ✅ -------------------------------
        all_doctor_ids = {
            str(doc.get("doctor_id"))
            for doc in requests_data
            if doc.get("doctor_id")
        }

        doctor_map = {}

        if all_doctor_ids:
            diagnostics_collection = global_db["backend_diagnostics_profile"]

            doctor_docs = diagnostics_collection.find(
                {"employeeId": {"$in": list(all_doctor_ids)}},
                {"employeeId": 1, "employeeName": 1, "_id": 0}
            )

            doctor_map = {
                doc["employeeId"]: doc.get("employeeName", "")
                for doc in doctor_docs
            }

        # ✅ -------------------------------
        # STEP 4b: Fetch package names for any Package_id referenced
        # ✅ -------------------------------
        all_package_ids = {
            doc.get("Package_id")
            for doc in requests_data
            if doc.get("Package_id")
        }

        package_map = {}

        if all_package_ids:
            package_collection = hms_db["hospital_medicine_package"]

            # Package_id stored on PharmacyBilling is a CharField, while
            # medPackage_id in the package collection is numeric — try both
            # so the lookup matches whichever form was stored.
            normalized_ids = list(all_package_ids)
            numeric_ids = []
            for pid in normalized_ids:
                try:
                    numeric_ids.append(int(pid))
                except (TypeError, ValueError):
                    pass

            package_docs = package_collection.find(
                {"medPackage_id": {"$in": numeric_ids or normalized_ids}},
                {"medPackage_id": 1, "medPackage_name": 1, "_id": 0}
            )

            for pkg in package_docs:
                package_map[str(pkg.get("medPackage_id"))] = pkg.get("medPackage_name", "")
                package_map[pkg.get("medPackage_id")] = pkg.get("medPackage_name", "")

        # ✅ -------------------------------
        # STEP 4c: Fetch patient names for any uhid referenced
        # ✅ -------------------------------
        all_uhids = {
            doc.get("uhid")
            for doc in requests_data
            if doc.get("uhid")
        }
        patient_map = {}
        if all_uhids:
            for p in hms_db["hospital_patient"].find(
                {"uhid": {"$in": list(all_uhids)}},
                {"uhid": 1, "firstName": 1, "lastName": 1, "_id": 0}
            ):
                pname = f"{p.get('firstName', '')} {p.get('lastName', '')}".strip()
                patient_map[p.get("uhid")] = pname

        all_ip_numbers = {
            str(doc.get("inpatient_number")).strip()
            for doc in requests_data
            if doc.get("inpatient_number")
        }
        ip_patient_map = _bulk_get_patient_info(all_ip_numbers) if all_ip_numbers else {}

        all_req_nos = {
            str(doc.get("request_no") or "").strip()
            for doc in requests_data
            if doc.get("request_no")
        }
        billed_req_nos = set()
        if all_req_nos:
            for pb in hms_db["hospital_pharmacybilling"].find(
                {
                    "request_no": {"$in": list(all_req_nos)},
                    "is_cancelled": {"$ne": True},
                    "is_deleted": {"$ne": True},
                },
                {"request_no": 1, "billing_status": 1, "bill_no": 1, "_id": 0},
            ):
                r_no = str(pb.get("request_no") or "").strip()
                pb_st = str(pb.get("billing_status") or "").strip().lower()
                if r_no and (pb_st in ("billed", "completed", "paid", "partially billed", "partial") or pb.get("bill_no")):
                    billed_req_nos.add(r_no)

        # ✅ -------------------------------
        # STEP 5: Format response
        # ✅ -------------------------------
        formatted_data = []
        ist = pytz.timezone("Asia/Kolkata")

        for doc in requests_data:
            items = doc.get("medicine_particulars", [])

            if isinstance(items, str):
                try:
                    items = json.loads(items)
                except:
                    items = []

            # Parse items once and index substitutes by original item_id
            parsed_items = []
            sub_by_orig = {}
            for raw_itm in items:
                itm = raw_itm
                if isinstance(itm, str):
                    try:
                        itm = json.loads(itm)
                    except Exception:
                        continue
                if not isinstance(itm, dict):
                    continue
                parsed_items.append(itm)
                sub_for = itm.get("substitute_for")
                if sub_for not in (None, ""):
                    iid = itm.get("item_id")
                    sub_name = (
                        item_map.get(iid)
                        or item_map.get(str(iid))
                        or itm.get("itemName")
                        or itm.get("item_name")
                        or (f"Item {iid}" if iid else "")
                    )
                    try:
                        s_q = float(itm.get("requested_qty", itm.get("qty", itm.get("quantity", 0))) or 0)
                    except (ValueError, TypeError):
                        s_q = 0.0
                    try:
                        s_d = float(itm.get("dispatched_qty", 0) or 0)
                    except (ValueError, TypeError):
                        s_d = 0.0
                    sub_by_orig.setdefault(str(sub_for).strip(), []).append({
                        "item_id": iid,
                        "name": sub_name,
                        "qty": s_q,
                        "dispatched_qty": s_d,
                        "dispatch_status": str(itm.get("dispatch_status") or "pending").strip().lower(),
                        "pharmacy_bills": itm.get("pharmacy_bills") or [],
                    })

            medicines = []
            has_pending_items = False
            has_deleted_items = False
            wr_id_str = str(doc.get("ward_request_id") or "")
            doc_disp_status = str(doc.get("dispatch_status") or "").strip().lower()

            for itm in parsed_items:
                item_id = itm.get("item_id")
                try:
                    q_val = float(itm.get("requested_qty", itm.get("qty", itm.get("quantity", 0))) or 0)
                except (ValueError, TypeError):
                    q_val = 0.0
                try:
                    d_val = float(itm.get("dispatched_qty", 0) or 0)
                except (ValueError, TypeError):
                    d_val = 0.0
                try:
                    sub_val = float(itm.get("substituted_qty", 0) or 0)
                except (ValueError, TypeError):
                    sub_val = 0.0
                try:
                    trans_val = float(itm.get("transferred_qty", 0) or 0)
                except (ValueError, TypeError):
                    trans_val = 0.0
                try:
                    del_val = float(itm.get("deleted_qty", 0) or 0)
                except (ValueError, TypeError):
                    del_val = 0.0

                is_deleted = bool(itm.get("is_deleted") or itm.get("deleted_is"))
                raw_ds = str(itm.get("dispatch_status") or "").strip().lower()

                if is_deleted or raw_ds == "deleted" or doc_disp_status == "deleted" or (q_val > 0 and q_val - del_val <= 0):
                    item_disp_status = "deleted"
                elif raw_ds == "transferred" or (q_val > 0 and q_val - trans_val <= 0 and d_val <= 0 and sub_val <= 0 and del_val <= 0):
                    item_disp_status = "transferred"
                elif raw_ds == "substituted" or (q_val > 0 and q_val - sub_val <= 0 and d_val <= 0 and del_val <= 0 and trans_val <= 0):
                    item_disp_status = "substituted"
                elif raw_ds == "dispatched" or (q_val > 0 and (q_val - del_val) <= (d_val + sub_val + trans_val)):
                    item_disp_status = "dispatched"
                elif (d_val + sub_val + trans_val) > 0 or raw_ds == "partial":
                    item_disp_status = "partial"
                else:
                    item_disp_status = "pending"

                if item_disp_status == "deleted" or del_val > 0:
                    has_deleted_items = True

                if is_deleted or item_disp_status in ("deleted", "cancelled", "substituted", "transferred", "dispatched"):
                    p_qty = 0.0
                else:
                    p_qty = max(0.0, round(q_val - del_val - d_val - sub_val - trans_val, 3))

                if p_qty > 0:
                    has_pending_items = True

                rate_val = itm.get("price") or itm.get("rate") or itm.get("mrp") or 0.0
                amt_val = itm.get("total") or itm.get("amount") or itm.get("calculated_price") or (q_val * float(rate_val or 0))

                resolved_name = (
                    item_map.get(item_id)
                    or item_map.get(str(item_id))
                    or itm.get("itemName")
                    or itm.get("item_name")
                    or ""
                )

                sub_for = itm.get("substitute_for")
                sub_for_name = ""
                if sub_for not in (None, ""):
                    sub_for_name = item_map.get(sub_for) or item_map.get(str(sub_for)) or str(sub_for)

                tr_info = transfer_by_wr_item.get((wr_id_str, str(item_id or "").strip()), {})
                t_to_code = str(itm.get("transferred_to") or tr_info.get("transferred_to") or "").strip()
                t_to_name = outlet_map.get(t_to_code, t_to_code) if t_to_code else ""
                tr_dt = tr_info.get("transferred_date")
                tr_dt_str = ""
                if isinstance(tr_dt, datetime):
                    if tr_dt.tzinfo is None:
                        tr_dt = pytz.utc.localize(tr_dt)
                    tr_dt_str = tr_dt.astimezone(ist).strftime("%d-%m-%Y %I:%M %p")

                medicines.append({
                    "item_id": item_id,
                    "name": resolved_name,
                    "qty": q_val,
                    "dispatched_qty": d_val,
                    "substituted_qty": sub_val,
                    "substitute_for": sub_for,
                    "substitute_for_name": sub_for_name,
                    "substituted_items": sub_by_orig.get(str(item_id or "").strip(), []) if sub_for in (None, "") else [],
                    "transferred_qty": trans_val,
                    "transferred_to": t_to_code or None,
                    "transferred_to_name": t_to_name,
                    "transfer_id": tr_info.get("transfer_id") or "",
                    "transfer_status": tr_info.get("transfer_status") or "",
                    "transfer_dispatched_qty": tr_info.get("transfer_dispatched_qty", 0.0),
                    "transfer_bills": tr_info.get("transfer_bills") or [],
                    "transferred_date": tr_dt_str,
                    "deleted_qty": del_val,
                    "deleted_remarks": itm.get("deleted_remarks") or "",
                    "is_deleted": is_deleted,
                    "dispatch_status": item_disp_status,
                    "pharmacy_bills": itm.get("pharmacy_bills") or [],
                    "pending_qty": p_qty,
                    "price": rate_val,
                    "rate": rate_val,
                    "amount": amt_val,
                    "total": amt_val,
                    "doctor": itm.get("doctor", ""),
                    "dosage": itm.get("dosage", ""),
                    "noOfDays": itm.get("noOfDays", ""),
                    "dose": itm.get("dose", ""),
                    "doseUnit": itm.get("doseUnit", ""),
                    "route": itm.get("route", ""),
                    "instruction": itm.get("instruction", ""),
                    "remark": itm.get("remark", "")
                })

            # If pending_only filter is active, skip dispatched/billed/completed requests;
            # keep requests that have pending items OR deleted items/status (so deleted displays with status Deleted).
            b_status = str(doc.get("ward_request_status") or doc.get("billing_status") or "").strip()
            is_doc_dispatched = bool(doc.get("is_dispatched"))
            req_no_str = str(doc.get("request_no") or "").strip()

            if (
                doc_disp_status != "deleted"
                and not is_doc_dispatched
                and b_status.lower() not in ("billed", "completed", "cancelled")
                and req_no_str
                and req_no_str in billed_req_nos
            ):
                b_status = "Partially Billed"

            if pending_only:
                if (
                    is_doc_dispatched
                    or b_status.lower() in ("billed", "completed")
                    or doc_disp_status in ("dispatched", "completed", "transferred")
                    or (b_status.lower() == "cancelled" and doc_disp_status != "deleted" and not has_deleted_items)
                    or (not has_pending_items and not has_deleted_items and doc_disp_status != "deleted")
                ):
                    continue

            bill_type = doc.get("bill_type")
            bill_name = billtype_map.get(bill_type, "")

            # ✅ Doctor name lookup
            doctor_id = str(doc.get("doctor_id", ""))
            doctor_name = doctor_map.get(doctor_id, doc.get("doctor", ""))

            # ✅ Date conversion
            ward_request_date = doc.get("ward_request_date")
            req_date = ""
            req_time = ""

            if ward_request_date:
                if ward_request_date.tzinfo is None:
                    ward_request_date = pytz.utc.localize(ward_request_date)

                ward_request_date = ward_request_date.astimezone(ist)

                req_date = ward_request_date.strftime("%d-%m-%Y")
                req_time = ward_request_date.strftime("%I:%M %p")

            p_name = doc.get("patient_name") or doc.get("patientname") or patient_map.get(doc.get("uhid"), "") or "N/A"
            record_pk = doc.get("ward_request_id") if doc.get("ward_request_id") is not None else doc.get("Bill_id", "")
            ip_num = str(doc.get("inpatient_number") or "").strip()
            ip_pt = ip_patient_map.get(ip_num, {})

            b_mode_val = doc.get("billing_mode", "")
            is_cath_doc = "CATH" in str(b_mode_val or "").upper()
            is_rec = bool(doc.get("is_received", False))
            rec_by_id = str(doc.get("received_by") or (doc.get("lastmodified_by") if is_rec else "") or "").strip()
            rec_by_name = resolve_created_by_name(rec_by_id) if (is_rec and rec_by_id) else ""
            formatted_doc = {
                "id": str(doc.get("_id")),
                "bill_id": record_pk,
                "ward_request_id": record_pk,
                "uhid": doc.get("uhid", ""),
                "ipNumber": ip_num,
                "patientName": p_name,
                "age": ip_pt.get("age") or "",
                "gender": ip_pt.get("gender") or "",
                "customerType": ip_pt.get("customer_type") or "",
                "companyName": ip_pt.get("company_name") or "",
                "company_code": ip_pt.get("company_code") or "",
                "billType": bill_type,
                "billName": bill_name,
                "reqDate": req_date,
                "reqTime": req_time,
                "userName": resolve_created_by_name(doc.get("created_by", "")) or doc.get("created_by", ""),
                "created_by": doc.get("created_by", ""),
                "created_by_name": resolve_created_by_name(doc.get("created_by", "")),
                "requestNo": doc.get("request_no"),
                "doctorName": doctor_name,          # ✅ Resolved from Global DB
                "doctor_id": doctor_id,
                "wardName": doc.get("room_no", ""),
                "billingStatus": b_status,
                "dispatch_status": doc.get("dispatch_status", ""),
                "is_dispatched": doc.get("is_dispatched", False),   # ← ADD
                "is_received":   is_rec,   # ← ADD
                "received_by":   rec_by_id if is_rec else "",
                "received_by_name": rec_by_name,
                "billingMode": b_mode_val,
                "billTypeNo": "CAT01" if is_cath_doc else "SUR01",
                "surgeryCategory": "Cath Lab" if is_cath_doc else "Surgery",
                "medicines": medicines,
                "total_amount": doc.get("total_amount", 0),
                "net_amount": doc.get("net_amount", 0),
                "Package_id": doc.get("Package_id", ""),
                "packageName": package_map.get(doc.get("Package_id", "")) or "",
            }

            formatted_data.append(formatted_doc)

        hms_client.close()
        global_client.close()

        return Response(
            {
                "success": True,
                "count": len(formatted_data),
                "data": formatted_data
            },
            status=200
        )

    except Exception as e:
        return Response(
            {
                "success": False,
                "error": str(e),
                "traceback": traceback.format_exc()
            },
            status=500
        )


@api_view(["PUT"])
@permission_classes([HasRoleAndDataPermission])
def update_ot_medicine_ward_request(request):
    """
    Update OT medicine ward request using Bill_id (NOT ObjectId)
    Only allowed when billing_status == "Pending"

    Supports updating Package_id whenever the key is present in the payload —
    this covers both setting a package (newly selected) and clearing one
    (frontend sends "" when the user removes an item from a package-derived
    list or clicks "Clear Package").
    """
    try:
        client = MongoClient(os.getenv("GLOBAL_DB_HOST"))
        hms_db = client[os.getenv("HMS_DB_NAME", "HMS")]

        data = request.data
        current_user = data.get("auth-user-id", "system")

        # ✅ GET ward_request_id / bill_id instead of record_id
        bill_id = data.get("ward_request_id") if data.get("ward_request_id") is not None else data.get("bill_id")

        if bill_id is None:
            return Response(
                {"success": False, "message": "Bill_id is required"},
                status=400
            )

        try:
            bill_id = int(bill_id)
        except:
            return Response(
                {"success": False, "message": "Bill_id must be a number"},
                status=400
            )

        collection, pk_field, existing, is_ward_req_coll = _find_ot_ward_request(hms_db, bill_id)

        if not existing:
            return Response(
                {"success": False, "message": "Record not found"},
                status=404
            )

        # ✅ Check status
        current_status = existing.get("ward_request_status") or existing.get("billing_status") or "Pending"
        if current_status != "Pending":
            return Response(
                {
                    "success": False,
                    "message": f"Cannot edit a record with status '{current_status}'"
                },
                status=400
            )

        medicine_particulars = data.get("medicine_particulars", [])
        total_amount = round(float(data.get("total_amount", 0)), 2)

        # ✅ Clean medicines — itemName/item_name/name stripped, same reasoning
        # as in save_ot_medicine_ward_request: item_id is the source of truth,
        # display name is resolved on read.
        STRIP_FIELDS = {
            "edit_history", "billType", "billTypeNo", "billTypeName",
            "total_stock", "price", "expiry_date",
            "itemName", "item_name", "name",
        }

        cleaned_medicines = []
        for med in medicine_particulars:
            cleaned = {k: v for k, v in med.items() if k not in STRIP_FIELDS}
            cleaned.setdefault("remark", "")
            if is_ward_req_coll:
                orig_q = float(med.get("requested_qty", med.get("qty", med.get("quantity", 0))) or 0)
                cleaned["requested_qty"] = orig_q
                cleaned.pop("qty", None)
                cleaned.pop("quantity", None)
                cleaned.pop("pending_qty", None)
                cleaned.setdefault("dispatch_status", "pending")
                cleaned.setdefault("dispatched_qty", None)
                cleaned.setdefault("pharmacy_bills", [])
            cleaned_medicines.append(cleaned)

        now = timezone.now()
        history_entry = {
            "action": "edit",
            "edited_by": current_user,
            "edited_date": now,
        }
        if data.get("edit_reason") or data.get("reason"):
            history_entry["edit_reason"] = str(data.get("edit_reason") or data.get("reason")).strip()

        update_fields = {
            "medicine_particulars": cleaned_medicines,
            "lastmodified_by": current_user,
            "lastmodified_date": now,
            "history": _append_ward_request_history(existing, history_entry),
        }
        if not is_ward_req_coll:
            update_fields["total_amount"] = total_amount
            update_fields["net_amount"] = total_amount

        # ✅ Update doctor if present
        if data.get("doctor_id"):
            update_fields["doctor_id"] = _resolve_doctor_employee_id(data["doctor_id"])

        # ✅ Update Package_id whenever the key is present in the payload
        # (covers both setting and clearing it — frontend always sends the key,
        # using "" to mean "no package").
        if "Package_id" in data:
            update_fields["Package_id"] = data.get("Package_id") or ""

        collection.update_one(
            {pk_field: bill_id},
            {"$set": update_fields}
        )

        client.close()

        return Response({
            "success": True,
            "message": "OT medicine ward request updated successfully",
        })

    except Exception as e:
        return Response(
            {
                "success": False,
                "error": str(e),
                "traceback": traceback.format_exc()
            },
            status=500
        )

@api_view(["PUT"])
@permission_classes([HasRoleAndDataPermission])
def delete_ot_medicine_ward_request(request):
    """
    Soft-delete: sets is_ward_request = False
    Only allowed when billing_status == "Pending"
    """
    try:
        client = MongoClient(os.getenv("GLOBAL_DB_HOST"))
        hms_db = client[os.getenv("HMS_DB_NAME", "HMS")]

        data = request.data
        current_user = data.get("auth-user-id", "system")

        bill_id = data.get("ward_request_id") if data.get("ward_request_id") is not None else data.get("bill_id")
        if bill_id is None:
            return Response({"success": False, "message": "bill_id is required"}, status=400)

        try:
            bill_id = int(bill_id)
        except:
            return Response({"success": False, "message": "bill_id must be a number"}, status=400)

        collection, pk_field, existing, is_ward_req_coll = _find_ot_ward_request(hms_db, bill_id)

        if not existing:
            return Response({"success": False, "message": "Record not found"}, status=404)

        current_status = existing.get("ward_request_status") or existing.get("billing_status") or "Pending"
        if current_status != "Pending":
            return Response(
                {"success": False, "message": f"Cannot delete a record with status '{current_status}'"},
                status=400
            )

        now = timezone.now()
        history_entry = {
            "action": "delete",
            "deleted_by": current_user,
            "deleted_date": now,
        }
        if data.get("delete_reason") or data.get("reason"):
            history_entry["delete_reason"] = str(data.get("delete_reason") or data.get("reason")).strip()

        delete_update = {
            "is_ward_request": False,
            "lastmodified_by": current_user,
            "lastmodified_date": now,
            "history": _append_ward_request_history(existing, history_entry),
        }
        if is_ward_req_coll:
            delete_update["is_active"] = False

        collection.update_one(
            {pk_field: bill_id},
            {"$set": delete_update}
        )

        client.close()
        return Response({"success": True, "message": "Ward request deleted successfully"})

    except Exception as e:
        return Response({"success": False, "error": str(e), "traceback": traceback.format_exc()}, status=500)
    
@api_view(["PUT"])
@permission_classes([HasRoleAndDataPermission])
def mark_ot_medicine_received(request):
    """
    Sets is_received = True on a ward request that is Dispatched, Partially Billed,
    Billed, or Completed (including when a pharmacy bill exists for its request_no).
    """
    try:
        client  = MongoClient(os.getenv("GLOBAL_DB_HOST"))
        hms_db  = client[os.getenv("HMS_DB_NAME", "HMS")]
        data    = request.data
        current_user = data.get("auth-user-id", "system")

        bill_id = data.get("ward_request_id") if data.get("ward_request_id") is not None else data.get("bill_id")
        if bill_id is None:
            return Response({"success": False, "message": "bill_id is required"}, status=400)
        try:
            bill_id = int(bill_id)
        except Exception:
            return Response({"success": False, "message": "bill_id must be a number"}, status=400)

        collection, pk_field, existing, _ = _find_ot_ward_request(hms_db, bill_id)

        if not existing:
            return Response({"success": False, "message": "Record not found"}, status=404)

        existing_status = str(
            existing.get("ward_request_status") or existing.get("billing_status") or ""
        ).strip().lower()
        req_no_str = str(existing.get("request_no") or "").strip()
        has_bill_by_req_no = bool(
            req_no_str
            and hms_db["hospital_pharmacybilling"].find_one(
                {
                    "request_no": req_no_str,
                    "is_cancelled": {"$ne": True},
                    "is_deleted": {"$ne": True},
                },
                {"_id": 1},
            )
        )

        if (
            not existing.get("is_dispatched", False)
            and existing_status not in ("partially billed", "billed", "completed")
            and not has_bill_by_req_no
        ):
            client.close()
            return Response(
                {"success": False, "message": "Cannot mark as received: not yet billed or dispatched"},
                status=400,
            )

        collection.update_one(
            {pk_field: bill_id},
            {"$set": {
                "is_received":       True,
                "received_by":       current_user,
                "received_date":     timezone.now(),
                "lastmodified_by":   current_user,
                "lastmodified_date": timezone.now(),
            }}
        )

        client.close()
        return Response({"success": True, "message": "Marked as received successfully"})

    except Exception as e:
        return Response(
            {"success": False, "error": str(e), "traceback": traceback.format_exc()},
            status=500,
        )
    
@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def get_implant_items(request):  
    try: 
        search        = request.GET.get("search", "").strip()
        branch_code   = request.data.get("auth-branch-code",   "system")
        hospital_code = request.data.get("auth-hospital-code", "system")
 
        if len(search) < 2:
            return Response({"success": True, "data": []})
 
        qs = VelavanItems.objects.filter(
            category__iexact="IMPLANT",
            is_active=True,
            branch_code=branch_code,
            hospital_code=hospital_code,
            itemName__icontains=search,
        ).values("item_id","itemName", "hsn", "category")[:40]
 
        data = [
            {
                "item_id":  item["item_id"],
                "itemName": item["itemName"],
                "hsn":      item["hsn"] or "",
                "category": item["category"],
            }
            for item in qs
        ]
 
        return Response({"success": True, "data": data})
 
    except Exception as e:
        return Response(
            {"success": False, "error": str(e), "traceback": traceback.format_exc()},
            status=500,
        )
 
# ─── 2. Save new implant request ──────────────────────────────────────────────
@api_view(["POST"])
@permission_classes([HasRoleAndDataPermission])
def save_implant_request(request):
    lock_key = None
    try:

        data          = request.data
        current_user  = data.get("auth-user-id",       "system")
        branch_code   = data.get("auth-branch-code",   "system")
        hospital_code = data.get("auth-hospital-code", "system")

        items = data.get("items", [])
        if not items:
            return Response(
                {"success": False, "message": "At least one item is required"},
                status=400,
            )

        # ── itemName is intentionally NOT persisted here ──
        # It's resolved live from VelavanItems via item_id on every read
        # (see get_implant_requests), so the stored document never carries
        # a stale/duplicate copy of the name.
        ALLOWED_ITEM_FIELDS = {"item_id", "hsn", "quantity"}
        cleaned_items = [
            {k: v for k, v in item.items() if k in ALLOWED_ITEM_FIELDS}
            for item in items
        ]
        for ci in cleaned_items:
            # item_id must be stored as a native int to match VelavanItems.item_id,
            # never as a string. Missing/invalid values become None rather than "".
            item_id = ci.get("item_id")
            try:
                ci["item_id"] = int(item_id) if item_id not in (None, "") else None
            except (ValueError, TypeError):
                ci["item_id"] = None
            ci.setdefault("hsn", "")
            try:
                ci["quantity"] = int(ci.get("quantity", 1))
            except (ValueError, TypeError):
                ci["quantity"] = 1

        # Idempotency & Duplicate Prevention Guard (atomic client_request_id + 60s window)
        uhid_val = str(data.get("uhid", "") or "").strip()
        ip_val = str(data.get("ipNumber", "") or "").strip()
        implant_sig = canonical_item_signature(
            cleaned_items, id_keys=("item_id",), name_key="", qty_keys=("quantity", "qty")
        )
        proceed, early_resp, lock_key = acquire_ward_request_guard(
            hms_db,
            req_type="IMPLANT",
            client_request_id=data.get("client_request_id") or "",
            uhid=uhid_val,
            ip_number=ip_val,
            signature=implant_sig,
            force_duplicate=bool(data.get("force_duplicate", False)),
            auto_suppress_seconds=60,
            check_same_day_warning=False,
            collection_specs=[{
                "collection": "hospital_implant_request",
                "items_field": "items",
                "date_field": "created_date",
                "ip_field": "inpatient_number",
                "pk_field": "ImplantRequest_id",
                "bill_fields": ("ImplantRequest_id",),
                "id_keys": ("item_id",),
                "qty_keys": ("quantity", "qty"),
                "build_suppressed_payload": lambda cand, bill_val, bill_id: {
                    "success": True,
                    "message": "Implant request already recorded",
                    "request_id": cand.get("ImplantRequest_id"),
                },
            }],
        )
        if not proceed:
            return early_resp

        # Resolve Doctor Employee ID using shared connection
        surgeon_id = str(data.get("surgeon_id") or data.get("surgeonId") or "").strip()
        if surgeon_id and not surgeon_id.isdigit():
            try:
                doc_profile = profile_collection.find_one({
                    "$or": [{"employeeName": surgeon_id}, {"employeeId": surgeon_id}]
                }, {"employeeId": 1})
                if doc_profile and doc_profile.get("employeeId"):
                    surgeon_id = str(doc_profile.get("employeeId")).strip()
            except Exception as e:
                print("Doctor lookup error in save_implant_request:", e)

        implant_req = ImplantRequest.objects.create(
            branch_code      = branch_code,
            hospital_code    = hospital_code,
            outlet_code      = data.get("outlet_code", ""),
            created_by       = current_user,
            created_date     = timezone.now(),
            uhid             = uhid_val,
            inpatient_number = ip_val,
            surgeon_id       = surgeon_id,
            surgery_ref      = data.get("surgeryRef", ""),
            items            = [],  # set below via raw pymongo write
            status           = "Pending",
            is_active        = True,
        )

        # Overwrite `items` with a raw pymongo write so it's stored as a
        # native array, bypassing djongo's JSONField stringification.
        hms_db["hospital_implant_request"].update_one(
            {"ImplantRequest_id": implant_req.ImplantRequest_id},
            {"$set": {"items": cleaned_items}},
        )

        response_payload = {
            "success":    True,
            "message":    "Implant request saved successfully",
            "request_id": implant_req.ImplantRequest_id,
        }
        complete_ward_request_guard(hms_db, lock_key, response_payload)
        return Response(response_payload, status=201)

    except Exception as e:
        fail_ward_request_guard(hms_db, lock_key)
        return Response(
            {"success": False, "error": str(e), "traceback": traceback.format_exc()},
            status=500,
        )

# ─── 3. List implant requests for a patient ───────────────────────────────────
@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def get_implant_requests(request):
    try:
        uhid      = request.query_params.get("uhid", "").strip()
        ip_number = request.query_params.get("ipNumber", "").strip()

        if not uhid:
            return Response(
                {"success": False, "error": "UHID is required"},
                status=400,
            )

        def _normalize_items(raw):
            """
            `items` should be a native list (post-fix records use a raw
            pymongo write to guarantee this). Older records saved before
            this fix may still have `items` stored as a JSON-encoded
            string by djongo's JSONField — handle both so old and new
            documents read back correctly.
            """
            if isinstance(raw, list):
                return raw
            if isinstance(raw, str):
                try:
                    parsed = json.loads(raw)
                    return parsed if isinstance(parsed, list) else []
                except (ValueError, TypeError):
                    return []
            return []

        # No .filter(...) at all — djongo 1.3.6 cannot safely translate even
        # a single BooleanField filter. Fetch everything and filter in Python.
        qs = ImplantRequest.objects.all()

        records = [
            rec for rec in qs
            if rec.is_active
            and rec.uhid == uhid
            and (not ip_number or rec.inpatient_number == ip_number)
        ]
        records.sort(
            key=lambda r: r.created_date or timezone.now(),
            reverse=True,
        )

        # ── Pre-parse items for every matched record, and collect every
        # item_id referenced so item names can be resolved in a single
        # batched query instead of a lookup per item. ──
        parsed_items_by_id = {}
        all_item_ids = set()
        for rec in records:
            parsed = _normalize_items(rec.items)
            parsed_items_by_id[rec.ImplantRequest_id] = parsed
            for item in parsed:
                iid = item.get("item_id")
                if iid not in (None, ""):
                    try:
                        all_item_ids.add(int(iid))
                    except (ValueError, TypeError):
                        pass

        item_name_map = {}
        if all_item_ids:
            try:
                for row in VelavanItems.objects.filter(
                    item_id__in=list(all_item_ids)
                ).values("item_id", "itemName", "hsn"):
                    item_name_map[row["item_id"]] = row
            except Exception as item_lookup_err:
                logger.warning(f"Could not fetch implant item names: {item_lookup_err}")

        ist = pytz.timezone("Asia/Kolkata")

        formatted = []
        for rec in records:
            created = rec.created_date
            if created and created.tzinfo is None:
                created = pytz.utc.localize(created)
            if created:
                created = created.astimezone(ist)

            # ── Resolve display name (and hsn as a fallback) from item_id ──
            # Items are no longer written with a stored itemName, so it's
            # looked up live from the master item collection. Legacy
            # records saved before this change may still carry an
            # itemName — keep it as a fallback so old requests don't
            # suddenly show blank names.
            items = parsed_items_by_id.get(rec.ImplantRequest_id, [])
            for item in items:
                try:
                    iid = int(item.get("item_id")) if item.get("item_id") not in (None, "") else None
                except (ValueError, TypeError):
                    iid = None
                master = item_name_map.get(iid) if iid is not None else None
                if master:
                    item["itemName"] = master.get("itemName", "") or item.get("itemName", "")
                    if not item.get("hsn"):
                        item["hsn"] = master.get("hsn", "")
                # else: leave whatever legacy itemName (if any) is already on the item

            formatted.append(
                {
                    "request_id":  rec.ImplantRequest_id,
                    "uhid":        rec.uhid,
                    "ipNumber":    rec.inpatient_number,
                    "surgeryRef":  rec.surgery_ref or "",
                    "surgeon_id":  rec.surgeon_id or "",
                    "items":       items,
                    "status":      rec.status,
                    "reqDate":     created.strftime("%d-%m-%Y") if created else "",
                    "reqTime":     created.strftime("%I:%M %p") if created else "",
                    "created_by":  rec.created_by or "",
                    "created_by_name": resolve_created_by_name(rec.created_by or ""),
                    "branch_code": rec.branch_code or "",
                }
            )

        return Response({"success": True, "count": len(formatted), "data": formatted})

    except Exception as e:
        return Response(
            {"success": False, "error": str(e), "traceback": traceback.format_exc()},
            status=500,
        )

# ─── 3.a List ward implant requests for a patient ─────────────────────────────
@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def get_ward_implant_requests(request):
    """
    Fetch all active implant requests for a given UHID / IP number for Ward.
    Also fetches item names from VelavanItems and checking payment status in VelavanSalesBill by IP number.
    """
    try:
        from ..models import ImplantRequest, VelavanItems
        from django.conf import settings
        from pymongo import MongoClient
        import json
        from django.utils import timezone
        import pytz
        import traceback

        uhid      = request.query_params.get("uhid", "").strip()
        ip_number = request.query_params.get("ipNumber", "").strip()

        if not uhid:
            return Response(
                {"success": False, "error": "UHID is required"},
                status=400,
            )

        db_settings = settings.DATABASES['default']
        client = MongoClient(db_settings['CLIENT']['host'])
        db = client[db_settings['NAME']]

        # Check Payment Status from Velavan Sales Bill based on IP number
        payment_status = "Unpaid"
        if ip_number:
            try:
                sales_bill = db['hospital_velavansalesbill'].find_one({"ip_number": ip_number, "payment_status": "PAID"})
                if sales_bill:
                    payment_status = "Paid"
            except Exception as e:
                pass

        def _normalize_items(raw):
            if isinstance(raw, list):
                return raw
            if isinstance(raw, str):
                try:
                    parsed = json.loads(raw)
                    return parsed if isinstance(parsed, list) else []
                except (ValueError, TypeError):
                    return []
            return []

        qs = ImplantRequest.objects.all()

        records = [
            rec for rec in qs
            if rec.is_active
            and rec.uhid == uhid
            and (not ip_number or rec.inpatient_number == ip_number)
        ]
        records.sort(
            key=lambda r: r.created_date or timezone.now(),
            reverse=True,
        )

        ist = pytz.timezone("Asia/Kolkata")

        formatted = []
        for rec in records:
            created = rec.created_date
            if created and created.tzinfo is None:
                created = pytz.utc.localize(created)
            if created:
                created = created.astimezone(ist)

            items = _normalize_items(rec.items)
            
            # Fetch item names from VelavanItems based on item_id
            for item in items:
                item_id = item.get("item_id")
                if item_id:
                    try:
                        v_item = None
                        if 'db' in locals():
                            v_item = db['hospital_velavan_items'].find_one({"item_id": int(item_id)})
                        if v_item and v_item.get('itemName'):
                            item['itemName'] = v_item['itemName']
                    except Exception:
                        pass

            formatted.append(
                {
                    "request_id":  rec.ImplantRequest_id,
                    "uhid":        rec.uhid,
                    "ipNumber":    rec.inpatient_number,
                    "surgeryRef":  rec.surgery_ref or "",
                    "surgeon_id":  rec.surgeon_id or "",
                    "items":       items,
                    "status":      rec.status,
                    "paid_status": payment_status,
                    "reqDate":     created.strftime("%d-%m-%Y") if created else "",
                    "reqTime":     created.strftime("%I:%M %p") if created else "",
                    "created_by":  rec.created_by or "",
                    "created_by_name": resolve_created_by_name(rec.created_by or ""),
                    "branch_code": rec.branch_code or "",
                }
            )

        return Response({"success": True, "count": len(formatted), "data": formatted})

    except Exception as e:
        return Response(
            {"success": False, "error": str(e), "traceback": traceback.format_exc()},
            status=500,
        )


# ─── 4. Update implant request (Pending only) ─────────────────────────────────
@api_view(["PUT"])
@permission_classes([HasRoleAndDataPermission])
def update_implant_request(request):
    try:

        data         = request.data
        current_user = data.get("auth-user-id", "system")
        request_id   = data.get("request_id")

        if not request_id:
            return Response(
                {"success": False, "message": "request_id is required"},
                status=400,
            )

        try:
            request_id = int(request_id)
        except (ValueError, TypeError):
            return Response(
                {"success": False, "message": "request_id must be a number"},
                status=400,
            )

        # Single-field filter to stay djongo-safe; check is_active in Python.
        implant_req = ImplantRequest.objects.filter(
            ImplantRequest_id=request_id
        ).first()

        if not implant_req or not implant_req.is_active:
            return Response(
                {"success": False, "message": "Record not found"},
                status=404,
            )

        if implant_req.status != "Pending":
            return Response(
                {
                    "success": False,
                    "message": f"Cannot edit a request with status '{implant_req.status}'",
                },
                status=400,
            )

        items = data.get("items", [])
        if not items:
            return Response(
                {"success": False, "message": "At least one item is required"},
                status=400,
            )

        # ── itemName intentionally not persisted — same reasoning as
        # save_implant_request. Resolved live from VelavanItems on read. ──
        ALLOWED_ITEM_FIELDS = {"item_id", "hsn", "quantity"}
        cleaned_items = [
            {k: v for k, v in item.items() if k in ALLOWED_ITEM_FIELDS}
            for item in items
        ]
        for ci in cleaned_items:
            # item_id must be stored as a native int to match VelavanItems.item_id,
            # never as a string. Missing/invalid values become None rather than "".
            item_id = ci.get("item_id")
            try:
                ci["item_id"] = int(item_id) if item_id not in (None, "") else None
            except (ValueError, TypeError):
                ci["item_id"] = None
            ci.setdefault("hsn", "")
            try:
                ci["quantity"] = int(ci.get("quantity", 1))
            except (ValueError, TypeError):
                ci["quantity"] = 1

        implant_req.lastmodified_by   = current_user
        implant_req.lastmodified_date = timezone.now()
        implant_req.save()

        # Write `items` via raw pymongo so it's stored as a native array,
        # bypassing djongo's JSONField stringification (same reasoning as
        # save_implant_request above).
        hms_db["hospital_implant_request"].update_one(
            {"ImplantRequest_id": request_id},
            {"$set": {"items": cleaned_items}},
        )

        return Response(
            {"success": True, "message": "Implant request updated successfully"}
        )

    except Exception as e:
        return Response(
            {"success": False, "error": str(e), "traceback": traceback.format_exc()},
            status=500,
        )


@api_view(["PATCH"])
@permission_classes([HasRoleAndDataPermission])
def delete_implant_request(request):
    try:
        data         = request.data
        current_user = data.get("auth-user-id", "system")
        request_id   = data.get("request_id")
 
        if not request_id:
            return Response(
                {"success": False, "message": "request_id is required"},
                status=400,
            )
 
        try:
            request_id = int(request_id)
        except (ValueError, TypeError):
            return Response(
                {"success": False, "message": "request_id must be a number"},
                status=400,
            )
 
        # Single-field filter to stay djongo-safe; check is_active in Python.
        implant_req = ImplantRequest.objects.filter(
            ImplantRequest_id=request_id
        ).first()
 
        if not implant_req or not implant_req.is_active:
            return Response(
                {"success": False, "message": "Record not found"},
                status=404,
            )
 
        if implant_req.status != "Pending":
            return Response(
                {
                    "success": False,
                    "message": f"Cannot delete a request with status '{implant_req.status}'",
                },
                status=400,
            )
 
        hms_db["hospital_implant_request"].update_one(
            {"ImplantRequest_id": request_id},
            {
                "$set": {
                    "is_active":         False,
                    "lastmodified_by":   current_user,
                    "lastmodified_date": timezone.now(),
                }
            },
        )
 
        return Response(
            {"success": True, "message": "Implant request deleted successfully"}
        )
 
    except Exception as e:
        return Response(
            {"success": False, "error": str(e), "traceback": traceback.format_exc()},
            status=500,
        )
    

def _get_invoiced_item_ids_by_ip(ip_numbers: set) -> dict:
    """
    For the given set of IP numbers, returns:
        { ip_number: {item_id, item_id, ...} }
    built from every APPROVED Velavan purchase invoice matching that
    ip_number. Used to detect whether an implant request's items have
    already been purchased/invoiced, so its display status can be
    upgraded from "Pending" to "Invoice Generated".
    """
    if not ip_numbers:
        return {}
    try:
        coll = hms_db["hospital_velavansalesbill"]
        cursor = coll.find(
            {
                "ip_number": {"$in": list(ip_numbers)},
                "payment_status": "PAID",
            },
            {"ip_number": 1, "items.item_id": 1, "_id": 0},
        )
        result = {}
        for doc in cursor:
            ip = doc.get("ip_number")
            if not ip:
                continue
            item_ids = set()
            for it in doc.get("items", []) or []:
                iid = it.get("item_id")
                if iid not in (None, ""):
                    try:
                        item_ids.add(int(iid))
                    except (ValueError, TypeError):
                        pass
            if item_ids:
                result.setdefault(ip, set()).update(item_ids)
        return result
    except Exception as e:
        print(f"[ERROR] _get_invoiced_item_ids_by_ip: {e}\n{traceback.format_exc()}")
        return {}


def _resolve_display_status(stored_status, ip_number, request_item_ids, invoiced_map):
    """
    Only "Pending" requests get re-evaluated: if any of the request's
    item_ids appear in an approved invoice for the same ip_number, the
    display status becomes "Invoice Generated". Any other stored status
    (Billed, Completed, Cancelled, etc.) is returned as-is, untouched.
    """
    if stored_status != "Pending":
        return stored_status

    invoiced_ids = invoiced_map.get(ip_number, set())
    if request_item_ids & invoiced_ids:
        return "Invoice Generated"

    return stored_status


def _resolve_surgery_category_meta(bill_type_no="", surgery_category="", ot_name=""):
    """Normalize surgery category metadata into (billTypeNo, surgeryCategory)."""
    bt = str(bill_type_no or "").strip().upper()
    cat = str(surgery_category or "").strip()
    ot_u = str(ot_name or "").strip().upper()
    if bt == "CAT01" or "CATH" in cat.upper() or "CATH" in ot_u:
        return "CAT01", "Cath Lab"
    if bt == "SUR01" or cat.lower() == "surgery":
        return "SUR01", "Surgery"
    return "SUR01", "Surgery"


def _build_implant_requests_list(
    branch_code,
    hospital_code,
    from_date_str="",
    to_date_str="",
    status_filter="",
    pending_only=False,
    surgery_type_filter="",
):
    """Shared builder for implant request reports and OT pending implant lists."""
    def parse_date(s):
        if not s:
            return None
        try:
            return datetime.strptime(str(s).strip()[:10], "%Y-%m-%d").date()
        except (ValueError, TypeError):
            return None

    from_date = parse_date(from_date_str)
    to_date = parse_date(to_date_str)

    def _normalize_items(raw):
        if isinstance(raw, list):
            return raw
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
                return parsed if isinstance(parsed, list) else []
            except (ValueError, TypeError):
                return []
        return []

    # No .filter(...) beyond is_active in Python — djongo 1.3.6 cannot
    # safely translate compound filters. Fetch broadly, filter in Python.
    qs = ImplantRequest.objects.all()

    records = [rec for rec in qs if rec.is_active]

    if branch_code:
        records = [r for r in records if r.branch_code == branch_code]
    if hospital_code:
        records = [r for r in records if r.hospital_code == hospital_code]
    if pending_only:
        records = [r for r in records if str(r.status or "").strip().lower() == "pending"]
    elif status_filter:
        records = [r for r in records if (r.status or "") == status_filter]

    ist = pytz.timezone("Asia/Kolkata")

    def in_range(dt):
        if dt is None:
            return from_date is None and to_date is None
        if isinstance(dt, datetime):
            dt_ist = (pytz.utc.localize(dt) if dt.tzinfo is None else dt).astimezone(ist)
            d = dt_ist.date()
        else:
            d = dt.date() if hasattr(dt, "date") else dt
        if from_date and d < from_date:
            return False
        if to_date and d > to_date:
            return False
        return True

    if from_date or to_date:
        records = [r for r in records if in_range(r.created_date)]

    records.sort(key=lambda r: r.created_date or timezone.now(), reverse=True)

    # ── Bulk lookups ────────────────────────────────────────────────
    ip_numbers = {r.inpatient_number for r in records if r.inpatient_number}
    surgeon_ids = {str(r.surgeon_id) for r in records if r.surgeon_id}
    surgery_refs = {str(r.surgery_ref).strip() for r in records if r.surgery_ref}

    patient_map = _bulk_get_patient_info(ip_numbers)
    emp_map = _bulk_get_employee_names(surgeon_ids)
    invoiced_map = _get_invoiced_item_ids_by_ip(ip_numbers)

    # Lookup surgery schedule metadata by surgery_ref, fallback by ip_number
    sched_by_ref = {}
    sched_by_ip = {}
    ot_ids_needed = set()
    if surgery_refs or ip_numbers:
        sched_or = []
        if surgery_refs:
            sched_or.append({"reference_no": {"$in": list(surgery_refs)}})
        if ip_numbers:
            sched_or.append({"ip_number": {"$in": list(ip_numbers)}})
        for sd in hms_db["hospital_surgeryschedule"].find(
            {"$or": sched_or, "is_active": {"$ne": False}},
            {"reference_no": 1, "ip_number": 1, "billTypeNo": 1, "surgery_category": 1, "ot_id": 1, "_id": 0},
        ):
            ref_k = str(sd.get("reference_no") or "").strip()
            ip_k = str(sd.get("ip_number") or "").strip()
            if ref_k:
                sched_by_ref[ref_k] = sd
            if ip_k and ip_k not in sched_by_ip:
                sched_by_ip[ip_k] = sd
            if sd.get("ot_id"):
                ot_ids_needed.add(sd.get("ot_id"))

    ot_name_map = _bulk_get_ot_names(ot_ids_needed) if ot_ids_needed else {}

    # ── Item name resolution ────────────────────────────────────────
    parsed_items_by_id = {}
    all_item_ids = set()
    for rec in records:
        parsed = _normalize_items(rec.items)
        parsed_items_by_id[rec.ImplantRequest_id] = parsed
        for item in parsed:
            iid = item.get("item_id")
            if iid not in (None, ""):
                try:
                    all_item_ids.add(int(iid))
                except (ValueError, TypeError):
                    pass

    item_name_map = {}
    if all_item_ids:
        try:
            for row in VelavanItems.objects.filter(
                item_id__in=list(all_item_ids)
            ).values("item_id", "itemName", "hsn"):
                item_name_map[row["item_id"]] = row
        except Exception:
            pass

    ist = pytz.timezone("Asia/Kolkata")
    formatted = []
    st_filter_u = str(surgery_type_filter or "").strip().upper()

    for rec in records:
        created = rec.created_date
        if created and created.tzinfo is None:
            created = pytz.utc.localize(created)
        if created:
            created = created.astimezone(ist)

        items = parsed_items_by_id.get(rec.ImplantRequest_id, [])
        request_item_ids = set()
        for item in items:
            try:
                iid = int(item.get("item_id")) if item.get("item_id") not in (None, "") else None
            except (ValueError, TypeError):
                iid = None
            if iid is not None:
                request_item_ids.add(iid)
            master = item_name_map.get(iid) if iid is not None else None
            if master:
                item["itemName"] = master.get("itemName", "") or item.get("itemName", "")
                if not item.get("hsn"):
                    item["hsn"] = master.get("hsn", "")

        pt = patient_map.get(rec.inpatient_number, {})

        display_status = _resolve_display_status(
            rec.status, rec.inpatient_number, request_item_ids, invoiced_map
        )

        ref_str = str(rec.surgery_ref or "").strip()
        sd = sched_by_ref.get(ref_str) or sched_by_ip.get(str(rec.inpatient_number or "").strip()) or {}
        ot_nm = ot_name_map.get(sd.get("ot_id"), "") if sd else ""
        resolved_btn, resolved_cat = _resolve_surgery_category_meta(
            sd.get("billTypeNo"), sd.get("surgery_category"), ot_nm
        )

        if st_filter_u in ("CAT01", "CATH", "CATH LAB") and resolved_btn != "CAT01":
            continue
        if st_filter_u in ("SUR01", "SURGERY") and resolved_btn != "SUR01":
            continue

        formatted.append({
            "request_id":    rec.ImplantRequest_id,
            "uhid":          rec.uhid or pt.get("uhid") or "",
            "ipNumber":      rec.inpatient_number,
            "patientName":   pt.get("patient_name") or "",
            "gender":        pt.get("gender") or "",
            "age":           pt.get("age") or "",
            "customerType":  pt.get("customer_type") or "",
            "companyName":   pt.get("company_name") or "",
            "company_code":  pt.get("company_code") or "",
            "surgeonId":     rec.surgeon_id or "",
            "surgeonName":   emp_map.get(str(rec.surgeon_id), rec.surgeon_id or ""),
            "surgeryRef":    ref_str,
            "otName":        ot_nm,
            "billTypeNo":    resolved_btn,
            "surgeryCategory": resolved_cat,
            "items":         items,
            "status":        display_status,
            "raw_status":    rec.status,
            "reqDate":       created.strftime("%d-%m-%Y") if created else "",
            "reqTime":       created.strftime("%I:%M %p") if created else "",
            "createdDateSort": created.isoformat() if created else "",
            "created_by":    rec.created_by or "",
            "created_by_name": resolve_created_by_name(rec.created_by or ""),
            "branch_code":   rec.branch_code or "",
        })

    return formatted


@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def list_implant_requests_report(request):
    try:
        branch_code   = request.data.get("auth-branch-code",   "system")
        hospital_code = request.data.get("auth-hospital-code", "system")

        from_date_str = request.GET.get("from_date", "")
        to_date_str   = request.GET.get("to_date", "")
        status_filter = request.GET.get("status", "").strip()
        surgery_type  = (request.GET.get("surgery_type") or request.GET.get("billTypeNo") or "").strip()

        formatted = _build_implant_requests_list(
            branch_code=branch_code,
            hospital_code=hospital_code,
            from_date_str=from_date_str,
            to_date_str=to_date_str,
            status_filter=status_filter,
            pending_only=False,
            surgery_type_filter=surgery_type,
        )

        return Response({"success": True, "count": len(formatted), "data": formatted})

    except Exception as e:
        return Response(
            {"success": False, "error": str(e), "traceback": traceback.format_exc()},
            status=500,
        )


@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def get_ot_implant_pending_requests(request):
    """Fetch active Pending OT / Cath Lab implant requests for SurgerySchedule."""
    try:
        branch_code   = request.data.get("auth-branch-code",   "")
        hospital_code = request.data.get("auth-hospital-code", "")

        from_date_str = request.GET.get("from_date") or request.GET.get("fromDate") or ""
        to_date_str   = request.GET.get("to_date") or request.GET.get("toDate") or ""
        surgery_type  = (request.GET.get("surgery_type") or request.GET.get("billTypeNo") or "").strip()

        formatted = _build_implant_requests_list(
            branch_code=branch_code,
            hospital_code=hospital_code,
            from_date_str=from_date_str,
            to_date_str=to_date_str,
            pending_only=True,
            surgery_type_filter=surgery_type,
        )

        return Response({"success": True, "count": len(formatted), "data": formatted})

    except Exception as e:
        return Response(
            {"success": False, "error": str(e), "traceback": traceback.format_exc()},
            status=500,
        )


@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def get_ot_lab_pending_requests(request):
    """
    Fetch pending OT / Cath Lab investigation requests from hospital_investbilling
    and unconverted hospital_estimatebilling where tests are still Result Pending.
    """
    try:
        branch_code   = request.data.get("auth-branch-code",   "")
        hospital_code = request.data.get("auth-hospital-code", "")
        from_date_str = (request.GET.get("from_date") or request.GET.get("fromDate") or "").strip()
        to_date_str   = (request.GET.get("to_date") or request.GET.get("toDate") or "").strip()
        surgery_type  = (request.GET.get("surgery_type") or request.GET.get("billTypeNo") or "").strip().upper()
        uhid_filter   = (request.GET.get("uhid") or "").strip()
        ip_filter     = (request.GET.get("ipNumber") or "").strip()

        ist = pytz.timezone("Asia/Kolkata")
        date_cond = {}
        if from_date_str:
            try:
                f_dt = datetime.strptime(from_date_str[:10], "%Y-%m-%d")
                date_cond["$gte"] = ist.localize(f_dt).astimezone(pytz.utc)
            except Exception:
                pass
        if to_date_str:
            try:
                t_dt = datetime.strptime(to_date_str[:10], "%Y-%m-%d").replace(hour=23, minute=59, second=59, microsecond=999999)
                date_cond["$lte"] = ist.localize(t_dt).astimezone(pytz.utc)
            except Exception:
                pass

        # Fetch OT Master names to recognize OT / Cath Lab roomNo values reliably
        ot_master_names = set()
        ot_id_to_name = {}
        for ot in hms_db["hospital_otmaster"].find({}, {"ot_id": 1, "ot_name": 1, "_id": 0}):
            oid = ot.get("ot_id")
            oname = str(ot.get("ot_name") or "").strip()
            if oid is not None and oname:
                ot_id_to_name[oid] = oname
            if oname:
                ot_master_names.add(oname.upper())

        def _is_ot_room(room_val):
            r_u = str(room_val or "").strip().upper()
            if not r_u:
                return False
            if r_u in ot_master_names:
                return True
            if "CATH" in r_u:
                return True
            return bool(re.search(r"\bOT\b|^OT[\s\-0-9]", r_u))

        RESOLVED_STATUSES = {
            "cancelled", "completed", "result entered",
            "outsourced", "printed", "dispatched", "rejected",
        }

        def _base_scope_query():
            q = {"is_active": {"$nin": [False, 0, "false", "False"]}}
            if hospital_code:
                q["hospital_code"] = hospital_code
            if branch_code:
                q["branch_code"] = branch_code
            if uhid_filter:
                q["uhid"] = uhid_filter
            if ip_filter:
                q["ipNumber"] = ip_filter
            return q

        ot_room_regex = re.compile(r"CATH|\bOT\b|^OT[\s\-0-9]", re.IGNORECASE)
        ot_exact_patterns = [
            re.compile(r"^\s*" + re.escape(nm) + r"\s*$", re.IGNORECASE)
            for nm in ot_master_names
            if nm
        ]
        ot_match_or = [
            {"surgeryRef": {"$exists": True, "$nin": ["", None]}},
            {"is_ot_request": True},
            {"roomNo": ot_room_regex},
            {"wardName": ot_room_regex},
        ]
        if ot_exact_patterns:
            ot_match_or.append({"roomNo": {"$in": ot_exact_patterns}})
            ot_match_or.append({"wardName": {"$in": ot_exact_patterns}})

        inv_and = [{"$or": ot_match_or}]
        if date_cond:
            inv_and.append({"$or": [{"investBillDate": date_cond}, {"created_date": date_cond}]})

        inv_q = _base_scope_query()
        inv_q["is_delete_requested"] = {"$ne": True}
        inv_q["$and"] = inv_and

        est_and = [{"$or": ot_match_or}]
        if date_cond:
            est_and.append({"$or": [{"EstBillDate": date_cond}, {"created_date": date_cond}]})

        est_q = _base_scope_query()
        est_q["is_ward_request"] = True
        est_q["ward_request_type"] = "LAB"
        est_q["converted_to_invest_bill"] = {"$in": [None, ""]}
        est_q["$and"] = est_and

        inv_docs = list(hms_db["hospital_investbilling"].find(inv_q).sort("investBillDate", -1))
        est_docs = list(hms_db["hospital_estimatebilling"].find(est_q).sort("EstBillDate", -1))

        converted_est_nos = {
            str(d.get("fromEstBillNo") or d.get("EstBillNo") or "").strip()
            for d in inv_docs
            if d.get("fromEstBillNo") or d.get("EstBillNo")
        }

        candidate_docs = []
        for d in inv_docs:
            d["_source_type"] = "Invest Billing"
            candidate_docs.append(d)
        for d in est_docs:
            est_no = str(d.get("EstBillNo") or "").strip()
            if est_no and est_no in converted_est_nos:
                continue
            d["_source_type"] = "Estimate"
            candidate_docs.append(d)

        # Keep only OT / Cath Lab + LAB records
        ot_docs = []
        for d in candidate_docs:
            doc_btn = str(d.get("billTypeNo") or "").strip().upper()
            room_val = d.get("roomNo") or d.get("wardName") or ""
            is_ot_doc = bool(
                d.get("surgeryRef")
                or d.get("is_ot_request")
                or _is_ot_room(room_val)
            )
            if not is_ot_doc:
                continue

            raw_items = d.get("item", [])
            if isinstance(raw_items, str):
                try:
                    raw_items = json.loads(raw_items)
                except Exception:
                    raw_items = []
            if not isinstance(raw_items, list):
                raw_items = []

            has_lab_item = any(
                isinstance(it, dict)
                and (
                    str(it.get("billTypeNo") or doc_btn).strip().upper().startswith("LAB")
                    or (d.get("ward_request_type") == "LAB" and str(it.get("billTypeNo") or "").strip().upper() != "SYG01")
                )
                for it in raw_items
            )
            if not doc_btn.startswith("LAB") and not has_lab_item:
                continue

            d["_parsed_items"] = raw_items
            ot_docs.append(d)

        # Batch refund exclusion for invest bills
        invest_bill_nos = list({d.get("investBillNo") for d in ot_docs if d.get("investBillNo")})
        refunded_test_ids = {}
        if invest_bill_nos:
            for rdoc in hms_db["hospital_investrefund"].find(
                {"investBillNo": {"$in": invest_bill_nos}, "is_active": True},
                {"investBillNo": 1, "item": 1, "_id": 0},
            ):
                b_no = rdoc.get("investBillNo")
                r_items = rdoc.get("item", [])
                if isinstance(r_items, str):
                    try:
                        r_items = json.loads(r_items)
                    except Exception:
                        r_items = []
                for it in (r_items if isinstance(r_items, list) else []):
                    if not isinstance(it, dict):
                        continue
                    tid = it.get("item_id") or it.get("test_id")
                    if tid is not None:
                        refunded_test_ids.setdefault(b_no, set()).add(str(tid).strip())

        # Batch patient, schedule, billtype & doctor lookups
        ip_numbers = {str(d.get("ipNumber") or "").strip() for d in ot_docs if d.get("ipNumber")}
        uhids = {str(d.get("uhid") or "").strip() for d in ot_docs if d.get("uhid")}
        surgery_refs = {str(d.get("surgeryRef") or "").strip() for d in ot_docs if d.get("surgeryRef")}
        doctor_ids = {str(d.get("doctor") or "").strip() for d in ot_docs if d.get("doctor") and str(d.get("doctor")).upper() != "SELF"}
        bill_type_ids = set()
        for d in ot_docs:
            bt = d.get("bill_type")
            if bt not in (None, ""):
                try:
                    bill_type_ids.add(int(bt))
                except (ValueError, TypeError):
                    pass

        ip_patient_map = _bulk_get_patient_info(ip_numbers) if ip_numbers else {}
        patient_name_map = {}
        if uhids:
            for p in hms_db["hospital_patient"].find(
                {"uhid": {"$in": list(uhids)}},
                {"uhid": 1, "salutation": 1, "firstName": 1, "lastName": 1, "gender": 1, "_id": 0},
            ):
                patient_name_map[p["uhid"]] = p

        sched_by_ref = {}
        sched_by_ip = {}
        if surgery_refs or ip_numbers:
            sched_or = []
            if surgery_refs:
                sched_or.append({"reference_no": {"$in": list(surgery_refs)}})
            if ip_numbers:
                sched_or.append({"ip_number": {"$in": list(ip_numbers)}})
            for sd in hms_db["hospital_surgeryschedule"].find(
                {"$or": sched_or, "is_active": {"$ne": False}},
                {"reference_no": 1, "ip_number": 1, "billTypeNo": 1, "surgery_category": 1, "ot_id": 1, "_id": 0},
            ):
                ref_k = str(sd.get("reference_no") or "").strip()
                ip_k = str(sd.get("ip_number") or "").strip()
                if ref_k:
                    sched_by_ref[ref_k] = sd
                if ip_k:
                    sched_by_ip.setdefault(ip_k, []).append(sd)

        emp_map = _bulk_get_employee_names(doctor_ids) if doctor_ids else {}
        bill_type_map = {}
        if bill_type_ids:
            for bt in hms_db["hospital_billtype"].find(
                {"bill_type": {"$in": list(bill_type_ids)}},
                {"bill_type": 1, "bill_name": 1, "billTypeNo": 1, "_id": 0},
            ):
                bill_type_map[int(bt["bill_type"])] = bt

        formatted = []
        for d in ot_docs:
            doc_status = str(d.get("status") or "Result Pending").strip()
            if doc_status.lower() in RESOLVED_STATUSES:
                continue

            bill_no = d.get("investBillNo") or d.get("EstBillNo") or ""
            refunded_set = refunded_test_ids.get(d.get("investBillNo"), set())
            pending_tests = []
            for it in d.get("_parsed_items", []):
                if not isinstance(it, dict):
                    continue
                if it.get("cancelled"):
                    continue
                tid = it.get("item_id") or it.get("test_id")
                if tid is not None and str(tid).strip() in refunded_set:
                    continue
                it_btn = str(it.get("billTypeNo") or d.get("billTypeNo") or "").strip().upper()
                if it_btn == "SYG01":
                    continue
                it_st = str(it.get("status") or doc_status or "Result Pending").strip()
                if it_st.lower() in RESOLVED_STATUSES:
                    continue
                pending_tests.append({
                    "test_id": it.get("test_id") or it.get("item_id") or "",
                    "itemName": it.get("itemName") or it.get("testName") or it.get("name") or "Test",
                    "billTypeNo": it_btn or "LAB01",
                    "quantity": int(it.get("quantity") or 1),
                    "price": float(it.get("price") or 0),
                    "status": it_st or "Result Pending",
                })

            if not pending_tests:
                continue

            ip_num = str(d.get("ipNumber") or "").strip()
            uhid_val = str(d.get("uhid") or "").strip()
            room_val = str(d.get("roomNo") or d.get("wardName") or "").strip()
            ref_val = str(d.get("surgeryRef") or "").strip()

            # Match surgery schedule for Surgery/Cath Lab classification
            matched_sched = sched_by_ref.get(ref_val)
            if not matched_sched and ip_num and ip_num in sched_by_ip:
                candidates = sched_by_ip[ip_num]
                if room_val:
                    r_u = room_val.upper()
                    matched_sched = next(
                        (
                            c for c in candidates
                            if str(ot_id_to_name.get(c.get("ot_id"), "")).strip().upper() == r_u
                        ),
                        None,
                    )
                if not matched_sched and len(candidates) == 1:
                    matched_sched = candidates[0]

            s_btn, s_cat = _resolve_surgery_category_meta(
                d.get("surgeryBillTypeNo") or (matched_sched.get("billTypeNo") if matched_sched else ""),
                d.get("surgeryCategory") or (matched_sched.get("surgery_category") if matched_sched else ""),
                room_val,
            )

            if surgery_type in ("CAT01", "CATH", "CATH LAB") and s_btn != "CAT01":
                continue
            if surgery_type in ("SUR01", "SURGERY") and s_btn != "SUR01":
                continue

            pt_ip = ip_patient_map.get(ip_num, {})
            pt_reg = patient_name_map.get(uhid_val, {})
            p_name = (
                pt_ip.get("patient_name")
                or f"{d.get('salutation') or pt_reg.get('salutation') or ''} {d.get('firstName') or pt_reg.get('firstName') or ''} {d.get('lastName') or pt_reg.get('lastName') or ''}".strip()
                or "—"
            )

            dt_raw = d.get("investBillDate") or d.get("EstBillDate") or d.get("created_date")
            req_date, req_time, dt_sort = "", "", ""
            if isinstance(dt_raw, datetime):
                dt_ist = (pytz.utc.localize(dt_raw) if dt_raw.tzinfo is None else dt_raw).astimezone(ist)
                req_date = dt_ist.strftime("%d-%m-%Y")
                req_time = dt_ist.strftime("%I:%M %p")
                dt_sort = dt_ist.isoformat()

            doc_id_str = str(d.get("doctor") or "").strip()
            doc_name = "SELF" if doc_id_str.upper() == "SELF" else emp_map.get(doc_id_str, d.get("doctorName") or doc_id_str)

            try:
                bt_info = bill_type_map.get(int(d.get("bill_type") or 0), {})
            except (ValueError, TypeError):
                bt_info = {}

            formatted.append({
                "id": str(d.get("_id")),
                "billNo": str(bill_no),
                "sourceType": d.get("_source_type", "Invest Billing"),
                "uhid": uhid_val,
                "ipNumber": ip_num,
                "patientName": p_name,
                "age": str(pt_ip.get("age") or d.get("age") or ""),
                "age_type": str(pt_ip.get("age_type") or d.get("age_type") or ""),
                "gender": str(pt_ip.get("gender") or d.get("gender") or pt_reg.get("gender") or ""),
                "customerType": pt_ip.get("customer_type") or "",
                "companyName": pt_ip.get("company_name") or "",
                "company_code": pt_ip.get("company_code") or "",
                "doctor": doc_id_str,
                "doctorName": doc_name,
                "wardName": room_val or (ot_id_to_name.get(matched_sched.get("ot_id"), "") if matched_sched else ""),
                "billTypeNo": bt_info.get("billTypeNo") or d.get("billTypeNo") or "LAB01",
                "billName": bt_info.get("bill_name") or d.get("billType") or "LAB",
                "surgeryRef": ref_val or (matched_sched.get("reference_no") if matched_sched else ""),
                "surgeryBillTypeNo": s_btn,
                "surgeryCategory": s_cat,
                "is_emergency": bool(d.get("is_emergency", False)),
                "status": doc_status,
                "paymentMethod": d.get("paymentMethod") or "Credit",
                "paymentStatus": d.get("paymentStatus") or "Pending",
                "tests": pending_tests,
                "reqDate": req_date,
                "reqTime": req_time,
                "createdDateSort": dt_sort,
            })

        formatted.sort(key=lambda x: x.get("createdDateSort") or "", reverse=True)
        return Response({"success": True, "count": len(formatted), "data": formatted})

    except Exception as e:
        return Response(
            {"success": False, "error": str(e), "traceback": traceback.format_exc()},
            status=500,
        )

@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def get_pending_implant_requests_count(request):
    try:
        branch_code   = request.data.get("auth-branch-code",   "system")
        hospital_code = request.data.get("auth-hospital-code", "system")

        def _normalize_items(raw):
            if isinstance(raw, list):
                return raw
            if isinstance(raw, str):
                try:
                    parsed = json.loads(raw)
                    return parsed if isinstance(parsed, list) else []
                except (ValueError, TypeError):
                    return []
            return []

        # Only pull Pending, active records — cheap filter, single field
        # each, djongo-safe.
        qs = ImplantRequest.objects.filter(status="Pending")

        records = [
            r for r in qs
            if r.is_active
            and (not branch_code or r.branch_code == branch_code)
            and (not hospital_code or r.hospital_code == hospital_code)
        ]

        if not records:
            return Response({"success": True, "count": 0})

        ip_numbers = {r.inpatient_number for r in records if r.inpatient_number}
        invoiced_map = _get_invoiced_item_ids_by_ip(ip_numbers)

        count = 0
        for rec in records:
            items = _normalize_items(rec.items)
            request_item_ids = set()
            for item in items:
                iid = item.get("item_id")
                if iid not in (None, ""):
                    try:
                        request_item_ids.add(int(iid))
                    except (ValueError, TypeError):
                        pass

            display_status = _resolve_display_status(
                rec.status, rec.inpatient_number, request_item_ids, invoiced_map
            )

            # Still counts toward the notification only if it's genuinely
            # still Pending after re-evaluation.
            if display_status == "Pending":
                count += 1

        return Response({"success": True, "count": count})

    except Exception as e:
        return Response(
            {"success": False, "error": str(e), "traceback": traceback.format_exc()},
            status=500,
        )