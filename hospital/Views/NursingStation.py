from rest_framework.decorators import api_view

from rest_framework.response import Response

from rest_framework import status

import os

import re

from datetime import datetime, date, timedelta

from ..models import Admission, PharmacyBilling, PharmacyItem, PharmacyStock, WardReturnDetails, HospitalWardRequest

from ..serializers import AdmissionSerializer, WardReturnDetailsSerializer

from django.conf import settings

from django.db import DatabaseError

from django.http import JsonResponse

from pymongo import MongoClient

from datetime import datetime

from django.utils import timezone

# Auth/permissions

from pyauth.auth import HasRoleAndDataPermission, HasRolePermission

from rest_framework.decorators import api_view, permission_classes

import traceback

import pytz

from rest_framework.decorators import api_view

from rest_framework.response import Response

from datetime import datetime, date, timedelta

import pytz

import traceback

from pymongo import MongoClient, ReturnDocument

import os

MONGO_URI = os.getenv("GLOBAL_DB_HOST")

client = MongoClient(MONGO_URI)

mongo_db = client["HMS"]

global_db = client["Global"]

profile_collection = global_db["backend_diagnostics_profile"]

diagnostics_db = client["Diagnostics"]

room_collection = mongo_db["hospital_room"]

from .dbcollection import get_patient_name_by_uhid, get_patient_details_by_uhid, get_employee_name_by_id, get_doctor_name_by_id
from ..counter_service import get_next_est_bill_no, get_next_medicine_ward_request_no, get_next_ward_request_id
from ..ward_request_guard import (
    acquire_ward_request_guard,
    canonical_item_signature,
    complete_ward_request_guard,
    fail_ward_request_guard,
)


def _get_user_assigned_stations(request):
    """Return lowercase set of allowed nursing_station names for the user, or None if unrestricted."""
    try:
        emp_id = None
        if hasattr(request, "headers"):
            emp_id = request.headers.get("auth-user-id") or request.headers.get("Auth-User-Id")
        if not emp_id and hasattr(request, "data") and isinstance(request.data, dict):
            emp_id = request.data.get("auth-user-id")
        if not emp_id and hasattr(request, "GET"):
            emp_id = request.GET.get("employeeId") or request.GET.get("auth-user-id")
        if not emp_id or str(emp_id).strip().lower() == "system":
            return None

        emp_str = str(emp_id).strip()
        q_ids = [emp_str]
        if emp_str.isdigit():
            q_ids.append(int(emp_str))
        prof = profile_collection.find_one(
            {"employeeId": {"$in": q_ids}},
            {"assigned_nursing_stations": 1, "primaryRole": 1, "isDoctor": 1}
        )
        if not prof:
            return None

        raw_stations = prof.get("assigned_nursing_stations")
        if not isinstance(raw_stations, list) or len(raw_stations) == 0:
            return None

        cleaned = [str(s).strip() for s in raw_stations if str(s).strip()]
        if not cleaned or any(s.upper() == "ALL" for s in cleaned):
            return None

        return {s.lower() for s in cleaned}
    except Exception as e:
        print("Floor permission lookup warning:", e)
        return None


def _resolve_patient_current_station(adm_doc, fallback_room=""):
    """Resolve (room_no, nursing_station) from an admission's active room."""
    room_no = ""
    if adm_doc and isinstance(adm_doc, dict):
        for field in ["room_details", "roomShiftingDetails", "roomShitingDetails"]:
            entries = adm_doc.get(field)
            if isinstance(entries, list) and entries:
                active_entry = next((s for s in entries if isinstance(s, dict) and s.get("is_roomActive")), None)
                if not active_entry:
                    active_entry = entries[-1] if isinstance(entries[-1], dict) else None
                if active_entry:
                    found = active_entry.get("newRoomNo") or active_entry.get("roomNo") or active_entry.get("roomNumber") or active_entry.get("room_number")
                    if found:
                        room_no = str(found).strip()
                        break
        if not room_no:
            room_no = str(adm_doc.get("roomNo") or adm_doc.get("room_no") or adm_doc.get("ward_name") or adm_doc.get("wardName") or "").strip()

    if not room_no or room_no in ["-", "None", "null"]:
        room_no = str(fallback_room or "").strip()

    station = ""
    if room_no:
        lookup_room = "DIALYSIS" if room_no.upper() == "DLS" else room_no
        r_doc = room_collection.find_one({"room_number": lookup_room}, {"nursing_station": 1})
        if not r_doc:
            import re as _re
            r_doc = room_collection.find_one({"room_number": {"$regex": f"^{_re.escape(lookup_room)}$", "$options": "i"}}, {"nursing_station": 1})
        if r_doc:
            station = str(r_doc.get("nursing_station") or "").strip()

    return room_no, station


def _validate_staff_floor_for_investigation(request, adm_doc, fallback_room=""):
    """Block Lab/Radiology investigation requests if staff is restricted to another floor."""
    allowed_stations = _get_user_assigned_stations(request)
    if allowed_stations is None:
        return None
    if not adm_doc:
        return Response({
            "success": False,
            "floor_mismatch": True,
            "error": "Investigation request restricted: Active admission record not found for floor verification."
        }, status=403)
    room_no, patient_station = _resolve_patient_current_station(adm_doc, fallback_room)
    if not patient_station or patient_station.strip().lower() not in allowed_stations:
        return Response({
            "success": False,
            "floor_mismatch": True,
            "patient_room": room_no,
            "patient_station": patient_station,
            "error": f"Investigation request restricted: Patient is currently admitted in Room {room_no or 'N/A'} ({patient_station or 'Unassigned Floor'}). Only {patient_station or 'the respective'} floor staff can raise this request. Please update Room Shifting if the patient has moved."
        }, status=403)
    return None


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

# --- Helper: Timezone conversion to IST (Asia/Kolkata) ---
def format_dt_to_ist(dt_raw):
    if not dt_raw:
        return ""
    if isinstance(dt_raw, str):
        try:
            s = dt_raw.strip().replace("Z", "+00:00")
            dt_raw = datetime.fromisoformat(s)
        except Exception:
            return dt_raw
    if isinstance(dt_raw, datetime):
        if not dt_raw.tzinfo:
            dt_raw = pytz.UTC.localize(dt_raw)
        ist_tz = pytz.timezone("Asia/Kolkata")
        return dt_raw.astimezone(ist_tz).strftime("%d/%m/%Y, %I:%M %p")
    return str(dt_raw)

# --- Helper: Cache Microbiology Test IDs from Diagnostics core_testdetails ---
_microbio_test_ids_cache = None
_microbio_cache_time = 0

def get_microbiology_test_ids():
    global _microbio_test_ids_cache, _microbio_cache_time
    import time
    now = time.time()
    if _microbio_test_ids_cache is not None and (now - _microbio_cache_time) < 1800:
        return _microbio_test_ids_cache
    try:
        coll = diagnostics_db["core_testdetails"]
        docs = coll.find({"department": re.compile(r"^\s*microbiology\s*$", re.IGNORECASE)}, {"test_id": 1})
        ids = set()
        for d in docs:
            tid = d.get("test_id")
            if tid is not None:
                ids.add(str(tid).strip())
                try:
                    ids.add(str(int(tid)))
                except Exception:
                    pass
        _microbio_test_ids_cache = ids
        _microbio_cache_time = now
        return ids
    except Exception as e:
        print(f"Error fetching microbiology test IDs: {e}")
        return _microbio_test_ids_cache or set()

def is_microbiology_test(item_test_id):
    if not item_test_id:
        return False
    micro_ids = get_microbiology_test_ids()
    raw_str = str(item_test_id).strip()
    if raw_str in micro_ids:
        return True
    try:
        int_str = str(int(raw_str))
        if int_str in micro_ids:
            return True
    except Exception:
        pass
    return False

@api_view(["GET"])

# @permission_classes([HasRoleAndDataPermission])

def get_admission_list(request):

    try:
        import re

        from_date = request.GET.get("from_date")
        to_date = request.GET.get("to_date")
        status_param = (request.GET.get("status") or "admitted").strip().lower()
        search_query = (request.GET.get("search") or "").strip()
        uhid_param = (request.GET.get("uhid") or "").strip()
        ip_param = (request.GET.get("ipNumber") or request.GET.get("ip_number") or "").strip()

        if status_param == "discharged":
            query = {"is_discharged": True, "is_cancelled": {"$ne": True}}
            sort_fields = [("dischargeDateTime", -1), ("admissionDateTime", -1)]
            default_limit = 150
        elif status_param == "all":
            query = {"is_cancelled": {"$ne": True}}
            sort_fields = [("admissionDateTime", -1)]
            default_limit = 200
        else:
            # Default: Active Admitted patients
            query = {"is_admitted": True, "is_cancelled": {"$ne": True}, "is_discharged": {"$ne": True}}
            sort_fields = [("admissionDateTime", -1)]
            default_limit = 0

        if from_date and to_date:
            ist = pytz.timezone("Asia/Kolkata")
            start_ist = ist.localize(datetime.strptime(from_date, "%Y-%m-%d"))
            end_ist = ist.localize(datetime.strptime(to_date, "%Y-%m-%d") + timedelta(days=1))
            start_utc = start_ist.astimezone(pytz.UTC)
            end_utc = end_ist.astimezone(pytz.UTC)

            if status_param == "discharged":
                query["$or"] = [
                    {"dischargeDateTime": {"$gte": start_utc, "$lt": end_utc}},
                    {"admissionDateTime": {"$gte": start_utc, "$lt": end_utc}}
                ]
            else:
                query["admissionDateTime"] = {"$gte": start_utc, "$lt": end_utc}
            default_limit = 0

        if uhid_param:
            query["uhid"] = {"$regex": re.escape(uhid_param), "$options": "i"}
        if ip_param:
            query["ipNumber"] = {"$regex": re.escape(ip_param), "$options": "i"}
        if search_query:
            sq_regex = {"$regex": re.escape(search_query), "$options": "i"}
            or_clauses = [
                {"uhid": sq_regex},
                {"ipNumber": sq_regex},
                {"patient_name": sq_regex},
                {"patient_details.firstName": sq_regex},
                {"patient_details.lastName": sq_regex},
                {"roomNo": sq_regex},
                {"doctorName": sq_regex}
            ]
            if "$or" in query:
                query["$and"] = [{"$or": query.pop("$or")}, {"$or": or_clauses}]
            else:
                query["$or"] = or_clauses
            default_limit = 100

        cursor = mongo_db["hospital_admission"].find(query).sort(sort_fields)
        if default_limit > 0:
            cursor = cursor.limit(default_limit)
        raw_admissions = list(cursor)

        

        # Serialize BSON properly

        data = serialize_doc(raw_admissions)

        

        uhid_set = set()

        doc_query_ids = set()

        room_no_set = set()

        # Phase 1: Pre-process items and extract active room shifting

        for item in data:

            if "_id" in item:

                item["id"] = item["_id"]

            uhid_val = item.get("uhid")
            p_det = item.get("patient_details") or {}
            has_pdet_name = bool((p_det.get("firstName") or p_det.get("first_name") or p_det.get("patient_name") or p_det.get("name") or "").strip())
            if uhid_val and not has_pdet_name:
                uhid_set.add(uhid_val)

            for doctor_field in ["admittingDoctor", "consultingDoctor"]:

                d_id = item.get(doctor_field)

                if d_id:

                    s_id = str(d_id).strip()

                    doc_query_ids.add(s_id)

                    if s_id.isdigit():

                        try:

                            doc_query_ids.add(int(s_id))

                        except ValueError:

                            pass

            room_no = item.get("roomNo")

            for field in ["roomShiftingDetails", "roomShitingDetails", "room_details"]:

                shifting = item.get(field, [])

                if shifting and isinstance(shifting, list):

                    active_shift = next((s for s in shifting if s.get("is_roomActive")), None)
                    if not active_shift and shifting:
                        # Fallback to latest room entry if no shift is flagged active
                        active_shift = shifting[-1]

                    if active_shift:

                        item["roomNo"] = active_shift.get("newRoomNo", active_shift.get("roomNo", ""))

                        item["bedNo"] = active_shift.get("newBedNo", active_shift.get("bedNo", ""))

                        room_no = item["roomNo"]

                        break

            if room_no:

                room_no_set.add(str(room_no).strip())

        # Phase 2: Batch fetch patient details (from hospital_patient, falling back to hospital_billing & hospital_investbilling)

        patient_map = {}

        if uhid_set:

            pts = list(mongo_db.hospital_patient.find({"uhid": {"$in": list(uhid_set)}}))

            for p in pts:

                patient_map[p.get("uhid")] = serialize_doc(p)

            # Find UHIDs still missing a name
            missing_uhids = [
                u for u in uhid_set
                if not (patient_map.get(u, {}).get("firstName") or patient_map.get(u, {}).get("first_name") or patient_map.get(u, {}).get("name") or patient_map.get(u, {}).get("patient_name"))
            ]

            if missing_uhids:
                # Fallback 1: hospital_billing
                billing_pts = list(mongo_db.hospital_billing.find(
                    {"uhid": {"$in": missing_uhids}},
                    {"uhid": 1, "patient_name": 1, "salutation": 1, "gender": 1, "mobile_phone": 1, "age": 1, "created_date": 1}
                ).sort("created_date", -1))
                for b in billing_pts:
                    u = b.get("uhid")
                    p_name = (b.get("patient_name") or "").strip()
                    if u and u not in patient_map and p_name:
                        patient_map[u] = {
                            "firstName": p_name,
                            "lastName": "",
                            "salutation": b.get("salutation", ""),
                            "gender": b.get("gender", ""),
                            "age": b.get("age", ""),
                            "mobilePhone": b.get("mobile_phone", ""),
                        }

                # Fallback 2: hospital_investbilling
                still_missing = [u for u in missing_uhids if u not in patient_map]
                if still_missing:
                    inv_pts = list(mongo_db.hospital_investbilling.find(
                        {"uhid": {"$in": still_missing}},
                        {"uhid": 1, "firstName": 1, "lastName": 1, "patient_name": 1, "salutation": 1, "age": 1, "gender": 1, "created_date": 1}
                    ).sort("created_date", -1))
                    for inv in inv_pts:
                        u = inv.get("uhid")
                        inv_name = (inv.get("firstName") or inv.get("patient_name") or "").strip()
                        if u and u not in patient_map and inv_name:
                            patient_map[u] = {
                                "firstName": inv_name,
                                "lastName": (inv.get("lastName") or "").strip(),
                                "salutation": inv.get("salutation", ""),
                                "gender": inv.get("gender", ""),
                                "age": inv.get("age", ""),
                            }

        # Phase 3: Batch fetch doctor names

        doc_name_map = {}

        if doc_query_ids:

            docs = list(profile_collection.find(

                {"$or": [{"employeeId": {"$in": list(doc_query_ids)}}, {"employeeName": {"$in": list(doc_query_ids)}}]},

                {"employeeName": 1, "employeeId": 1, "_id": 0}

            ))

            for d in docs:

                emp_name = d.get("employeeName")

                emp_id = d.get("employeeId")

                if emp_name:

                    if emp_id is not None:

                        doc_name_map[str(emp_id).strip()] = emp_name

                    doc_name_map[emp_name.strip()] = emp_name

        # Phase 4: Batch fetch room details & build flexible resolver
        import re

        all_rooms = list(room_collection.find(
            {},
            {"_id": 0, "room_number": 1, "room_category": 1, "block": 1, "nursing_station": 1}
        ))

        def _clean_key(s):
            return re.sub(r'[^A-Z0-9]', '', str(s or '').upper())

        def _extract_num(s):
            nums = re.findall(r'\d+', str(s or ''))
            return int(nums[-1]) if nums else None

        exact_room_map = {}
        clean_room_map = {}
        num_room_map = {}

        for r in all_rooms:
            r_num = str(r.get("room_number") or "").strip()
            exact_room_map[r_num] = r
            clean_room_map[_clean_key(r_num)] = r
            ps = re.sub(r'^(TS|SR|RM|ROOM|BED|W|WD|SUT|MICU|SICU|NICU|3S|QS|KS|PS)[\s\-_]*', '', r_num, flags=re.IGNORECASE).strip()
            if ps:
                clean_room_map[_clean_key(ps)] = r
            n = _extract_num(r_num)
            if n is not None and n not in num_room_map:
                num_room_map[n] = r

        room_aliases = {
            "DAYCAR": clean_room_map.get("DAYCARE"),
            "DLS": clean_room_map.get("DIALYSIS") or clean_room_map.get("DYLS132"),
            "CHEMO": clean_room_map.get("CHEMO"),
            "MICU": clean_room_map.get("MICU"),
            "NICU": clean_room_map.get("NICU"),
            "SICU": clean_room_map.get("SICU"),
            "POW": clean_room_map.get("POW"),
        }

        def resolve_room(adm_room):
            if not adm_room:
                return None
            s = str(adm_room).strip()
            if s in exact_room_map:
                return exact_room_map[s]
            ck = _clean_key(s)
            if ck in clean_room_map:
                return clean_room_map[ck]
            if ck in room_aliases and room_aliases[ck]:
                return room_aliases[ck]
            # Normalized prefix stripped match (e.g. 'TS-507' vs '507', 'SR-509' vs '509')
            # Prevents loose numeric collision where any room ending in '1' matches the first room
            prefix_stripped = re.sub(r'^(TS|SR|RM|ROOM|BED|W|WD|SUT|MICU|SICU|NICU|3S|QS|KS|PS)[\s\-_]*', '', s, flags=re.IGNORECASE).strip()
            if prefix_stripped:
                ps_ck = _clean_key(prefix_stripped)
                if ps_ck in clean_room_map:
                    return clean_room_map[ps_ck]
            # Check numeric digits fallback for old migrated data (e.g. '507' -> 'TS-507', '520' -> '3S-520')
            n = _extract_num(s)
            if n is not None and n in num_room_map:
                return num_room_map[n]
            return None

        # Phase 5: Fetch master mappings for block, category, ward IDs

        block_map = {b.get("block_name"): str(b.get("block_id")) for b in mongo_db.hospital_block.find({}, {"block_name": 1, "block_id": 1}) if b.get("block_name")}

        cat_map = {c.get("category_name"): str(c.get("room_category_id")) for c in mongo_db.hospital_roomcategory.find({}, {"category_name": 1, "room_category_id": 1}) if c.get("category_name")}

        ward_map = {w.get("ward_name"): str(w.get("ward_id") or w.get("_id")) for w in mongo_db.hospital_nursingstation.find({}, {"ward_name": 1, "ward_id": 1}) if w.get("ward_name")}

        # Phase 6: Populate item fields without nested queries

        for item in data:

            p_details = item.get("patient_details") or {}
            uhid_val = item.get("uhid")
            has_pdet_name = bool((p_details.get("firstName") or p_details.get("first_name") or p_details.get("patient_name") or p_details.get("name") or "").strip())
            if uhid_val and not has_pdet_name:
                mapped_p = patient_map.get(uhid_val, {})
                if mapped_p:
                    p_details = mapped_p
                    item["patient_details"] = p_details

            # Resolve full patient name with proper salutation and fallbacks
            resolved_name = ""
            if p_details:
                sal = (p_details.get("salutation") or "").strip()
                fname = (p_details.get("firstName") or p_details.get("first_name") or p_details.get("patient_name") or p_details.get("name") or "").strip()
                lname = (p_details.get("lastName") or p_details.get("last_name") or "").strip()
                resolved_name = f"{sal} {fname} {lname}".strip() or fname

            if not resolved_name:
                resolved_name = (item.get("patient_name") or item.get("patientName") or "").strip()

            if not resolved_name and (uhid_val or item.get("ipNumber")):
                resolved_name = f"Patient ({uhid_val or item.get('ipNumber')})"

            item["patient_name"] = resolved_name

            for doctor_field in ["admittingDoctor", "consultingDoctor"]:

                doctor_id = item.get(doctor_field)

                if doctor_id:

                    s_id = str(doctor_id).strip()

                    if s_id in doc_name_map:

                        item[doctor_field] = doc_name_map[s_id]

            room_no = str(item.get("roomNo") or "").strip()
            r = resolve_room(room_no)
            if r:
                r_cat = r.get("room_category") or item.get("room_category")
                b_name = r.get("block") or item.get("block")
                s_name = r.get("nursing_station") or item.get("nursing_station")
                item["canonical_room_no"] = r.get("room_number")
                item["room_category"] = r_cat
                item["block"] = b_name
                item["nursing_station"] = s_name

                if b_name and b_name in block_map:
                    item["block_id"] = block_map[b_name]

                if r_cat and r_cat in cat_map:
                    item["room_category_id"] = cat_map[r_cat]

                if s_name and s_name in ward_map:
                    item["nursing_station_id"] = ward_map[s_name]
            else:
                item["room_category"] = item.get("room_category")
                item["block"] = item.get("block")
                item["nursing_station"] = item.get("nursing_station")

            # Format admissionDateTime into IST (Indian Standard Time)
            raw_adm_dt = item.get("admissionDateTime")
            if raw_adm_dt:
                adm_dt_obj = None
                if isinstance(raw_adm_dt, str):
                    try:
                        clean_str = raw_adm_dt.replace("Z", "+00:00")
                        adm_dt_obj = datetime.fromisoformat(clean_str)
                    except Exception:
                        pass
                elif isinstance(raw_adm_dt, datetime):
                    adm_dt_obj = raw_adm_dt

                if adm_dt_obj:
                    try:
                        if not adm_dt_obj.tzinfo:
                            adm_dt_obj = pytz.UTC.localize(adm_dt_obj)
                        kolkata_tz = pytz.timezone("Asia/Kolkata")
                        ist_dt = adm_dt_obj.astimezone(kolkata_tz)
                        item["admissionDateTime"] = ist_dt.isoformat()
                        item["admissionDate"] = ist_dt.strftime("%d/%m/%Y")
                        item["admissionTime"] = ist_dt.strftime("%I:%M %p")
                    except Exception:
                        pass

                raw_dis_dt = item.get("dischargeDateTime") or item.get("discharge_date")
                dis_dt_obj = None
                if isinstance(raw_dis_dt, str):
                    try:
                        clean_dis_str = raw_dis_dt.replace("Z", "+00:00")
                        dis_dt_obj = datetime.fromisoformat(clean_dis_str)
                    except Exception:
                        pass
                elif isinstance(raw_dis_dt, datetime):
                    dis_dt_obj = raw_dis_dt

                if dis_dt_obj:
                    try:
                        if not dis_dt_obj.tzinfo:
                            dis_dt_obj = pytz.UTC.localize(dis_dt_obj)
                        kolkata_tz = pytz.timezone("Asia/Kolkata")
                        ist_dis_dt = dis_dt_obj.astimezone(kolkata_tz)
                        item["dischargeDateTime"] = ist_dis_dt.isoformat()
                        item["dischargeDate"] = ist_dis_dt.strftime("%d/%m/%Y")
                        item["dischargeTime"] = ist_dis_dt.strftime("%I:%M %p")
                    except Exception:
                        pass

            # Explicitly ensure customer details are structured for ward requests and billing
            c_type = (item.get("customer_type") or (p_details.get("customer_type") if p_details else "") or "").strip()
            if not c_type:
                c_type = "GENERAL"
            item["customer_type"] = c_type
            item["insurance_company"] = (item.get("insurance_company") or (p_details.get("insurance_company") if p_details else "") or "").strip()
            item["company_code"] = str(item.get("company_code") or (p_details.get("company_code") if p_details else "") or "").strip()

        # Phase 7: Batch compute pending request flags for admitted patients
        active_ips = [it.get("ipNumber") for it in data if it.get("ipNumber") and not it.get("is_discharged")]
        if active_ips:
            try:
                pending_inv = list(mongo_db["hospital_investbilling"].find(
                    {
                        "ipNumber": {"$in": active_ips},
                        "is_ward_request": True,
                        "status": {"$nin": ["Cancelled", "Completed", "Result Entered", "Outsourced", "Printed", "Dispatched", "Rejected", "cancelled", "completed", "outsourced", "printed", "dispatched", "rejected"]},
                        "is_active": True
                    },
                    {"ipNumber": 1, "ward_request_type": 1, "item": 1, "status": 1, "_id": 0}
                ))
                pending_pharm = list(mongo_db["hospital_pharmacybilling"].find(
                    {
                        "$or": [{"inpatient_number": {"$in": active_ips}}, {"ipNumber": {"$in": active_ips}}],
                        "is_ward_request": True,
                        "is_deleted": {"$ne": True},
                        "billing_status": {"$in": ["Pending", "Draft", "Processing"]}
                    },
                    {"inpatient_number": 1, "ipNumber": 1, "_id": 0}
                ))
                pending_diet = list(mongo_db["hospital_patientdietorder"].find(
                    {
                        "$or": [{"inpatient_number": {"$in": active_ips}}, {"ipNumber": {"$in": active_ips}}],
                        "status": {"$in": ["Ordered", "Received"]}
                    },
                    {"inpatient_number": 1, "ipNumber": 1, "_id": 0}
                ))
                pending_laundry = list(mongo_db["hospital_laundrywardrequest"].find(
                    {
                        "$or": [{"inpatient_number": {"$in": active_ips}}, {"ipNumber": {"$in": active_ips}}],
                        "status": "Pending"
                    },
                    {"inpatient_number": 1, "ipNumber": 1, "_id": 0}
                ))
                pending_implants = list(mongo_db["hospital_implant_request"].find(
                    {
                        "$or": [{"inpatient_number": {"$in": active_ips}}, {"ipNumber": {"$in": active_ips}}],
                        "is_active": True
                    },
                    {"inpatient_number": 1, "ipNumber": 1, "_id": 0}
                ))
                pending_map = {}
                for p_doc in pending_inv:
                    p_ip = p_doc.get("ipNumber")
                    w_type = p_doc.get("ward_request_type", "LAB")
                    doc_st = str(p_doc.get("status") or "").strip().lower()
                    raw_items = p_doc.get("item", [])
                    if isinstance(raw_items, list) and raw_items:
                        has_pending = any(
                            isinstance(it, dict)
                            and str(it.get("status") or doc_st).strip().lower() not in ["cancelled", "completed", "result entered", "outsourced", "printed", "dispatched", "rejected"]
                            and not it.get("cancelled")
                            and not (w_type != "RADIOLOGY" and is_microbiology_test(it.get("test_id") or it.get("testId") or it.get("item_id")))
                            for it in raw_items
                        )
                        if not has_pending:
                            continue
                    k = "radiology" if w_type == "RADIOLOGY" else "lab"
                    pending_map.setdefault(p_ip, {}).setdefault(k, 0)
                    pending_map[p_ip][k] += 1
                for p_doc in pending_pharm:
                    p_ip = p_doc.get("inpatient_number") or p_doc.get("ipNumber")
                    pending_map.setdefault(p_ip, {}).setdefault("pharmacy", 0)
                    pending_map[p_ip]["pharmacy"] += 1
                for p_doc in pending_diet:
                    p_ip = p_doc.get("inpatient_number") or p_doc.get("ipNumber")
                    pending_map.setdefault(p_ip, {}).setdefault("diet", 0)
                    pending_map[p_ip]["diet"] += 1
                for p_doc in pending_laundry:
                    p_ip = p_doc.get("inpatient_number") or p_doc.get("ipNumber")
                    pending_map.setdefault(p_ip, {}).setdefault("laundry", 0)
                    pending_map[p_ip]["laundry"] += 1
                for p_doc in pending_implants:
                    p_ip = p_doc.get("inpatient_number") or p_doc.get("ipNumber")
                    pending_map.setdefault(p_ip, {}).setdefault("implant", 0)
                    pending_map[p_ip]["implant"] += 1
                for item in data:
                    p_ip = item.get("ipNumber")
                    c_dict = pending_map.get(p_ip, {})
                    item["pending_counts"] = c_dict
                    item["pending_total"] = sum(c_dict.values())
            except Exception as e_pend:
                print(f"Error computing pending counts: {e_pend}")

        return Response({

            "success": True,

            "count": len(data),

            "data": data

        })

    except Exception as e:

        print("ERROR OCCURRED:", e)

        print(traceback.format_exc())

        return Response({

            "success": False,

            "error": str(e)

        }, status=500)

    

    

from rest_framework.decorators import api_view

from rest_framework.response import Response

from rest_framework import status

from pymongo import MongoClient

import os

# MongoDB Configuration

MONGO_URI = os.getenv("GLOBAL_DB_HOST")

DB_NAME = "HMS"

COLLECTION_NAME = "hospital_nursingstation"

client = MongoClient(MONGO_URI)

mongo_db = client[DB_NAME]

collection = mongo_db[COLLECTION_NAME]

@api_view(["GET"])

# @permission_classes([HasRoleAndDataPermission])

def get_wards_list(request):

    try:

        # ✅ Fetch only active wards

        wards_cursor = collection.find(

            {"is_active": True},      # filter

            {"_id": 1, "ward_name": 1, "ward_id": 1}  # projection (include _id, ward_id, ward_name)

        ).sort("ward_id", 1)

        wards = []

        for d in wards_cursor:

            w_id = d.get("ward_id")
            w_name = d.get("ward_name", "")
            wards.append({

                "id": str(d["_id"]),

                "ward_id": w_id,

                "ward_name": w_name,

                "nursing_station_id": str(w_id) if w_id is not None else str(d["_id"]),

                "nursing_station_name": w_name

            })

        return Response({

            "success": True,

            "data": wards

        }, status=status.HTTP_200_OK)

    except Exception as e:

        return Response({

            "success": False,

            "error": str(e)

        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

@api_view(["GET"])

def get_location_mapping(request):

    """

    Returns a complete mapping of all rooms to their blocks, categories, and nursing stations.

    Includes room_status and bed_status / is_blocked for room & bed status rendering.

    """

    try:

        rooms = list(mongo_db["hospital_room"].find(

            {"is_active": True},

            {"room_number": 1, "room_category": 1, "block": 1, "nursing_station": 1, "beds": 1, "capacity": 1, "room_status": 1, "status": 1, "is_blocked": 1}

        ))

        

        # Pre-fetch ID mappings to avoid repeated lookups

        blocks_map = {b.get("block_name"): str(b.get("block_id")) for b in mongo_db["hospital_block"].find({}, {"block_name": 1, "block_id": 1}) if b.get("block_name")}

        cats_map = {c.get("category_name"): str(c.get("room_category_id")) for c in mongo_db["hospital_roomcategory"].find({}, {"category_name": 1, "room_category_id": 1}) if c.get("category_name")}

        wards_map = {w.get("ward_name"): str(w.get("ward_id") or w.get("_id")) for w in mongo_db["hospital_nursingstation"].find({}, {"ward_name": 1, "ward_id": 1}) if w.get("ward_name")}

        enriched = []

        for r in rooms:

            b_name = r.get("block")

            c_name = r.get("room_category")

            s_name = r.get("nursing_station")

            r_status = r.get("room_status") or r.get("status") or ""

            r_blocked = bool(r.get("is_blocked") or str(r_status).strip().lower() == "blocked")

            beds_list = r.get("beds", [])

            processed_beds = []

            if isinstance(beds_list, list):

                for bed in beds_list:

                    if isinstance(bed, dict):

                        b_status = bed.get("bed_status") or bed.get("status") or ""

                        b_blocked = bool(bed.get("is_blocked") or str(b_status).strip().lower() == "blocked" or r_blocked)

                        processed_beds.append({

                            "bed_no": bed.get("bed_number") or bed.get("bed_no") or bed.get("bedNumber"),

                            "bed_number": bed.get("bed_number") or bed.get("bed_no") or bed.get("bedNumber"),

                            "bed_status": b_status,

                            "status": b_status,

                            "is_blocked": b_blocked

                        })

                    else:

                        processed_beds.append({

                            "bed_no": str(bed),

                            "bed_number": str(bed),

                            "is_blocked": r_blocked

                        })

            enriched.append({

                "room_no": r.get("room_number"),

                "room_number": r.get("room_number"),

                "block": b_name,

                "block_id": blocks_map.get(b_name),

                "category": c_name,

                "room_category": c_name,

                "room_category_id": cats_map.get(c_name),

                "nursing_station": s_name,

                "nursing_station_id": wards_map.get(s_name),

                "beds": processed_beds if processed_beds else beds_list,

                "capacity": r.get("capacity", 0),

                "room_status": r_status,

                "status": r_status,

                "is_blocked": r_blocked

            })

            

        return Response({"success": True, "data": enriched})

    except Exception as e:

        print("ERROR IN GET_LOCATION_MAPPING:", e)

        return Response({"success": False, "error": str(e)}, status=500)

MONGO_URI = os.getenv("GLOBAL_DB_HOST")

client = MongoClient(MONGO_URI)

mongo_db = client["HMS"]

@api_view(["GET"])

# @permission_classes([HasRoleAndDataPermission])

def get_LabBillType_list(request):

    try:

        collection = mongo_db["hospital_billtype"]

        # Fetch all active bill types intended for ward requests

        billtypes_cursor = collection.find(

            {

                "ward_request": True,

                "is_active": True

            },

            {

                "_id": 0

            }

        )

        

        billtypes = list(billtypes_cursor)

        if not billtypes:

            return Response({

                "success": False,

                "message": "No Lab Bill Types found for ward requests"

            })

        return Response({

            "success": True,

            "data": billtypes

        })

    except Exception as e:

        return Response({

            "success": False,

            "error": str(e)

        })

from rest_framework.response import Response

from rest_framework.decorators import api_view

from ..models import Admission

from ..serializers import AdmissionSerializer

@api_view(["GET"])

@permission_classes([HasRoleAndDataPermission])

def uhidadmissionstatus(request):

    uhid = request.GET.get("uhid")

    admission = mongo_db["hospital_admission"].find_one({"uhid": uhid})

    if not admission:

        return Response({

            "success": True,

            "admitted": False,

            "data": []

        })

    admitted = False

    # ✅ Updated condition including is_admitted

    if (

        admission.get("is_admitted") is True and

        admission.get("is_cancelled") is not True and

        admission.get("is_discharged") is not True

    ):

        admitted = True

    formatted_data = serialize_doc(admission)

    if "_id" in formatted_data:

        formatted_data["id"] = formatted_data["_id"]

    return Response({

        "success": True,

        "admitted": admitted,

        "data": formatted_data

    })

def serialize_doc(doc):

    """Recursively convert MongoDB types to JSON-serializable types."""

    from bson import Decimal128, ObjectId

    import json

    if isinstance(doc, dict):

        return {k: serialize_doc(v) for k, v in doc.items()}

    elif isinstance(doc, list):

        return [serialize_doc(i) for i in doc]

    elif isinstance(doc, Decimal128):

        return float(doc.to_decimal())

    elif isinstance(doc, ObjectId):

        return str(doc)

    elif isinstance(doc, datetime):

        if doc.tzinfo is None:
            return doc.isoformat() + "Z"

        return doc.isoformat()

    return doc


def compute_investbill_rollup_status(items):
    """
    Computes parent investbill status based on individual item statuses:
    - If all items are 'Cancelled': 'Cancelled'
    - Active items = [it for it in items if it.get("status") != "Cancelled"]
    - If active items exist:
        - If all active items in ['Completed', 'Result Entered']: 'Result Entered'
        - If any active item is 'Completed' or 'Result Entered' and some are 'Result Pending': 'Partially Completed'
        - If all active items are 'Result Pending': 'Result Pending'
    - If no items at all: 'Result Pending'
    """
    if not items:
        return "Result Pending"
    statuses = [it.get("status") or "Result Pending" for it in items if isinstance(it, dict)]
    if not statuses:
        return "Result Pending"
    if all(s == "Cancelled" for s in statuses):
        return "Cancelled"
    active_statuses = [s for s in statuses if s != "Cancelled"]
    if not active_statuses:
        return "Cancelled"
    if all(s in ["Completed", "Result Entered"] for s in active_statuses):
        return "Result Entered"
    if any(s in ["Completed", "Result Entered"] for s in active_statuses):
        return "Partially Completed"
    return "Result Pending"


@api_view(["GET"])

@permission_classes([HasRoleAndDataPermission])

def get_lab_ward_requests(request):

    try:

        import pytz
        ist = pytz.timezone("Asia/Kolkata")

        uhid = request.GET.get("uhid")

        ip_number = request.GET.get("ipNumber")

        query = {
            "is_ward_request": True,
            "ward_request_type": "LAB"
        }

        if uhid:
            query["uhid"] = uhid

        if ip_number:
            query["ipNumber"] = ip_number

        # Fetch records from hospital_investbilling
        inv_coll = mongo_db["hospital_investbilling"]
        inv_query = dict(query)
        inv_query["is_active"] = True
        inv_requests = list(inv_coll.find(inv_query).sort("created_date", -1))

        # Track all estimate numbers that have already been converted to an investigation bill
        converted_est_numbers = set()
        for inv in inv_requests:
            est_num = inv.get("fromEstBillNo") or inv.get("EstBillNo")
            if est_num:
                converted_est_numbers.add(str(est_num).strip())

        # Primary source for pending requests: hospital_estimatebilling
        est_coll = mongo_db["hospital_estimatebilling"]
        est_requests = list(est_coll.find(query).sort("created_date", -1))

        requests_data = []
        # Add investigation billing records first
        for r in inv_requests:
            requests_data.append(r)

        # Add estimate records ONLY if they have not been converted to an investigation bill
        for r in est_requests:
            est_no = str(r.get("EstBillNo") or "").strip()
            conv_bill = str(r.get("converted_to_invest_bill") or "").strip()
            if est_no and est_no in converted_est_numbers:
                continue
            if conv_bill and any(str(inv.get("investBillNo", "")).strip() == conv_bill for inv in inv_requests):
                continue
            requests_data.append(r)

        def get_req_dt(d):
            dt = d.get("EstBillDate") or d.get("created_date") or d.get("investBillDate")
            if dt and hasattr(dt, "tzinfo") and dt.tzinfo:
                dt = dt.replace(tzinfo=None)
            return dt or datetime.min

        requests_data.sort(key=get_req_dt, reverse=True)

        # Enrich and format for the frontend component

        # Build doctor mapping (employeeId -> employeeName)
        doc_map = {}
        try:
            from pymongo import MongoClient
            import os
            g_client = MongoClient(os.getenv("GLOBAL_DB_HOST", "mongodb://localhost:27017"))
            for d in g_client["Global"]["backend_diagnostics_profile"].find({}, {"employeeId": 1, "employeeName": 1}):
                if d.get("employeeId") and d.get("employeeName"):
                    doc_map[str(d["employeeId"]).strip()] = str(d["employeeName"]).strip()
        except Exception:
            pass

        formatted_data = []

        for doc in requests_data:

            import json

            # Parse 'item' field back to list

            item_data = doc.get("item", "[]")

            if isinstance(item_data, str):

                try:

                    items = json.loads(item_data)

                except json.JSONDecodeError:

                    items = []

            else:

                items = item_data

            

            # Map tests for the frontend structure

            tests = []

            for itm in items:
                it_st = itm.get("status") or doc.get("status") or "Result Pending"
                if it_st == "Cancelled":
                    continue

                tests.append({
                    "test_id": itm.get("test_id", ""),
                    "name": itm.get("itemName", ""),
                    "billTypeNo": itm.get("billTypeNo", ""),
                    "nabh_code": itm.get("nabh_code", ""),
                    "price": itm.get("price", 0),
                    "quantity": itm.get("quantity", 1),
                    "collectionTime": itm.get("collectionTime", ""),
                    "status": it_st
                })
            
            created_dt = doc.get("EstBillDate") or doc.get("created_date") or doc.get("investBillDate")
            req_date = ""
            req_time = ""
            if created_dt and hasattr(created_dt, "strftime"):
                try:
                    if hasattr(created_dt, "tzinfo") and created_dt.tzinfo is not None:
                        ist_dt = created_dt.astimezone(ist)
                    else:
                        ist_dt = pytz.utc.localize(created_dt).astimezone(ist)
                    req_date = ist_dt.strftime("%d/%m/%Y")
                    req_time = ist_dt.strftime("%I:%M %p")
                except Exception:
                    req_date = created_dt.strftime("%d/%m/%Y")
                    req_time = created_dt.strftime("%I:%M %p")

            # Determine bill number and source:
            # - If document has investBillNo, it's an Investigation Bill
            # - If document has EstBillNo and no investBillNo, it's an Estimate Bill
            invest_bill_no = doc.get("investBillNo")
            est_bill_no = doc.get("EstBillNo") or doc.get("fromEstBillNo")

            if invest_bill_no:
                bill_no = str(invest_bill_no)
                bill_source = "Invest Billing"
            elif est_bill_no:
                bill_no = str(est_bill_no)
                bill_source = "Estimate"
            else:
                bill_no = ""
                bill_source = ""

            doc_status = doc.get("status") or "Result Pending"
            if doc.get("converted_to_invest_bill") or doc.get("billing_status") == "Billed":
                doc_status = "Billed"

            formatted_doc = {
                "id": str(doc.get("_id")),
                "status": doc_status,
                "cancelReason": doc.get("cancel_reason", ""),
                "reqDate": req_date,
                "reqTime": req_time,
                "userName": doc.get("created_by", ""),
                "billNo": bill_no,
                "billSource": bill_source,
                "investBillNo": str(invest_bill_no or ""),
                "estBillNo": str(est_bill_no or ""),
                "billType": (items[0].get("billTypeNo") if items and isinstance(items[0], dict) else "") or doc.get("billTypeName", "") or doc.get("billTypeNo", "") or str(doc.get("bill_type", "")),
                "billTypeNo": doc.get("billTypeNo", ""),
                

                "wardName": doc.get("wardName", ""),
                "roomNo": doc.get("roomNo") or doc.get("wardName", ""),

                "doctorName": doc_map.get(str(doc.get("doctor") or "").strip(), doc.get("doctorName") or doc.get("doctor", "")),
                "doctor": str(doc.get("doctor") or "").strip(),

                "tests": tests

            }

            formatted_data.append(formatted_doc)

        return Response({

            "success": True,

            "data": serialize_doc(formatted_data)

        })

    except Exception as e:

        print(traceback.format_exc())

        return Response({

            "success": False,

            "error": str(e)

        }, status=500)

@api_view(["POST"])

@permission_classes([HasRoleAndDataPermission])

def save_lab_ward_request(request):
    lock_key = None
    try:
        import json
        data = request.data

        current_user = data.get("auth-user-id", "system")
        branch_code = data.get("auth-branch-code", "system")
        outlet_code = (
            request.data.get("auth-outlet-code") or
            request.headers.get("Outlet-Code") or "system"
        )
        hospital_code = data.get("auth-hospital-code", "system")

        uhid = str(data.get("uhid") or "").strip()
        ip_number = str(data.get("ipNumber") or data.get("ip_number") or "").strip()
        client_request_id = data.get("client_request_id") or ""
        force_duplicate = bool(data.get("force_duplicate", False))

        # Lookup Admission & Patient
        adm_doc = None
        if ip_number:
            adm_doc = mongo_db["hospital_admission"].find_one({"ipNumber": ip_number, "is_admitted": True, "is_cancelled": {"$ne": True}})
            if not adm_doc:
                adm_doc = mongo_db["hospital_admission"].find_one({"ipNumber": ip_number})
        if not adm_doc and uhid:
            adm_doc = mongo_db["hospital_admission"].find_one({"uhid": uhid, "is_admitted": True, "is_cancelled": {"$ne": True}})
            if not adm_doc:
                adm_doc = mongo_db["hospital_admission"].find_one({"uhid": uhid})

        pt_doc = None
        if uhid:
            pt_doc = mongo_db["hospital_patient"].find_one({"uhid": uhid})

        # Resolve Doctor ID (employeeId) using shared connection
        doctor_id = _resolve_doctor_employee_id(data.get("doctor") or "")

        # Resolve Room No
        raw_r = str(data.get("roomNo") or data.get("room_no") or "").strip()
        if raw_r in ["", "-", "None", "null"]:
            raw_r = str(data.get("wardName") or data.get("ward_name") or "").strip()
        if raw_r in ["-", "None", "null"]:
            raw_r = ""
        room_no = raw_r

        if not room_no and adm_doc:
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
            if not room_no:
                room_no = str(adm_doc.get("roomNo") or adm_doc.get("room_no") or adm_doc.get("ward_name") or adm_doc.get("wardName") or "").strip()
        if room_no in ["-", "None", "null"]:
            room_no = ""

        # Enforce floor-level restriction for Lab Investigation Requests
        floor_err = _validate_staff_floor_for_investigation(request, adm_doc, room_no)
        if floor_err is not None:
            return floor_err

        # Resolve Age & Age Type
        age = str(data.get("age") or "").strip()
        age_type = str(data.get("age_type") or "Y").strip()
        if not age:
            if pt_doc and pt_doc.get("age"):
                age = str(pt_doc.get("age"))
                age_type = str(pt_doc.get("age_type") or "Y")
            elif adm_doc and adm_doc.get("age"):
                age = str(adm_doc.get("age"))
                age_type = str(adm_doc.get("age_type") or "Y")

        # Resolve bill_type (int) and billTypeNo (str)
        raw_bt = data.get("bill_type")
        bill_type_no = str(data.get("billTypeNo") or "LAB01").strip()
        try:
            bill_type_val = int(raw_bt) if raw_bt is not None else 16
        except (ValueError, TypeError):
            bill_type_val = raw_bt or 16

        # Robust Item Fetching
        raw_tests = data.get("item") or data.get("selectedTests") or data.get("items") or []
        if isinstance(raw_tests, str):
            try:
                raw_tests = json.loads(raw_tests)
            except Exception:
                raw_tests = []
        if not isinstance(raw_tests, list):
            raw_tests = []

        # Idempotency & Duplicate Prevention Guard (before allocating EstBillNo)
        item_signature = canonical_item_signature(raw_tests)
        proceed, early_resp, lock_key = acquire_ward_request_guard(
            mongo_db,
            req_type="LAB",
            client_request_id=client_request_id,
            uhid=uhid,
            ip_number=ip_number,
            bill_type_no=bill_type_no,
            signature=item_signature,
            force_duplicate=force_duplicate,
            auto_suppress_seconds=60,
            check_same_day_warning=True,
            collection_specs=[{
                "collection": "hospital_estimatebilling",
                "items_field": "item",
                "date_field": "created_date",
                "bill_fields": ("EstBillNo",),
                "extra_query": {"is_ward_request": True, "ward_request_type": "LAB"},
                "build_suppressed_payload": lambda cand, bill_val, bill_id: {
                    "success": True,
                    "message": f"Lab Ward Request already recorded (Est #{bill_val})",
                    "data": {
                        "id": bill_id,
                        "EstBillNo": bill_val,
                        "investBillNo": bill_val,
                    },
                },
            }],
        )
        if not proceed:
            return early_resp

        # Auto-enrich NABH code (filtered only to requested test_ids instead of full scan)
        nabh_map = {}
        req_test_ids = []
        for t in raw_tests:
            if isinstance(t, dict) and t.get("test_id") not in (None, ""):
                s_id = str(t.get("test_id")).strip()
                if s_id:
                    req_test_ids.append(s_id)
                    if s_id.isdigit():
                        req_test_ids.append(int(s_id))
        if req_test_ids:
            nabh_records = mongo_db["hospital_lab_nabh_rate"].find(
                {"test_id": {"$in": req_test_ids}},
                {"_id": 0, "test_id": 1, "nabh_code": 1},
            )
            for r in nabh_records:
                t_fld = r.get("test_id")
                if t_fld is not None:
                    t_list = t_fld if isinstance(t_fld, list) else [t_fld]
                    for tid in t_list:
                        if tid is not None and str(tid).strip():
                            nabh_map[str(tid).strip()] = str(r.get("nabh_code", "")).strip()

        enriched_tests = []
        total_price = 0
        for t in raw_tests:
            if not isinstance(t, dict):
                continue
            item_btn = str(t.get("billTypeNo") or bill_type_no or "LAB01").strip()
            t_id_raw = str(t.get("test_id") or "").strip()
            item_nabh = str(t.get("nabh_code") or "").strip()
            if not item_nabh and t_id_raw in nabh_map:
                item_nabh = nabh_map[t_id_raw]

            p_val = float(t.get("price", 0) or 0)
            total_price += p_val

            t_id_final = int(t_id_raw) if t_id_raw.isdigit() else (t.get("test_id") or "")
            enriched_tests.append({
                "itemName": str(t.get("itemName") or t.get("name") or "").strip(),
                "price": str(t.get("price", "0")),
                "quantity": int(t.get("quantity") or 1),
                "billTypeNo": item_btn,
                "nabh_code": item_nabh,
                "test_id": t_id_final,
                "status": "Result Pending"
            })

        total_float = float(total_price)
        total_int = int(total_float) if total_float.is_integer() else round(total_float, 2)

        # Resolve patient demographics for hospital_estimatebilling
        salutation = ""
        first_name = ""
        last_name = ""
        gender = ""
        if pt_doc:
            salutation = pt_doc.get("salutation") or ""
            first_name = pt_doc.get("firstName") or pt_doc.get("patient_name") or ""
            last_name = pt_doc.get("lastName") or ""
            gender = pt_doc.get("gender") or ""
        elif adm_doc:
            salutation = adm_doc.get("salutation") or ""
            first_name = adm_doc.get("firstName") or adm_doc.get("patient_name") or ""
            last_name = adm_doc.get("lastName") or ""
            gender = adm_doc.get("gender") or ""

        # Atomic sequential EstBillNo via MongoDB counters (race-condition free)
        est_bill_no = get_next_est_bill_no(db_instance=mongo_db)

        ist = pytz.timezone("Asia/Kolkata")
        now_ist = datetime.now(ist)

        request_doc = {
            "EstBillNo": est_bill_no,
            "EstBillDate": now_ist,
            "uhid": uhid,
            "ipNumber": ip_number,
            "salutation": salutation,
            "firstName": first_name,
            "lastName": last_name,
            "gender": gender,
            "age": age,
            "age_type": age_type,
            "roomNo": room_no,
            "bill_type": str(bill_type_val),
            "billTypeNo": bill_type_no,
            "doctor": doctor_id,
            "referredBy": doctor_id,
            "item": enriched_tests,
            "total": total_int,
            "discountPercent": 0,
            "discount": 0,
            "discountRemarks": "",
            "finalPrice": total_int,
            "paymentMethod": "Credit",
            "paymentStatus": "Pending",
            "is_emergency": bool(data.get("is_emergency", False)),
            "is_active": True,
            "is_ward_request": True,
            "ward_request_type": "LAB",
            "status": "Result Pending",
            "created_by": str(current_user),
            "branch_code": str(branch_code),
            "outlet_code": str(outlet_code),
            "hospital_code": str(hospital_code),
            "created_date": now_ist,
            "lastmodified_by": None,
            "lastmodified_date": now_ist,
        }

        collection = mongo_db["hospital_estimatebilling"]
        result = collection.insert_one(request_doc)

        response_payload = {
            "success": True,
            "message": "Lab Ward Request saved successfully to Estimate Billing",
            "data": {
                "id": str(result.inserted_id),
                "EstBillNo": est_bill_no,
                "investBillNo": est_bill_no
            }
        }
        complete_ward_request_guard(mongo_db, lock_key, response_payload)
        return Response(response_payload)
    except Exception as e:
        fail_ward_request_guard(mongo_db, lock_key)
        print("Error saving lab ward request:", e)
        print(traceback.format_exc())
        return Response({"success": False, "error": str(e)}, status=500)

@api_view(["POST"])

@permission_classes([HasRoleAndDataPermission])

def cancel_lab_ward_request(request):

    try:

        data = request.data

        request_id = data.get("id")

        if not request_id:

            return Response({"success": False, "error": "Request ID is required"}, status=400)

        cancel_reason = str(data.get("cancel_reason") or data.get("reason") or "").strip()

        if not cancel_reason:

            return Response({"success": False, "error": "Cancellation reason is required"}, status=400)

        from bson import ObjectId

        collection = mongo_db["hospital_estimatebilling"]
        doc = collection.find_one({"_id": ObjectId(request_id), "is_ward_request": True})
        if not doc:
            collection = mongo_db["hospital_investbilling"]
            doc = collection.find_one({"_id": ObjectId(request_id), "is_ward_request": True})

        if not doc:
            return Response({"success": False, "error": "Request not found or already cancelled"}, status=404)

        cancelled_by = str(getattr(request.user, "username", None) or getattr(request.user, "user_id", None) or data.get("user") or "system")

        result = collection.update_one(

            {"_id": doc["_id"]},

            {"$set": {
                "is_active": False,
                "status": "Cancelled",
                "cancel_reason": cancel_reason,
                "cancelled_by": cancelled_by,
                "cancelled_date": datetime.now()
            }}

        )

        if result.modified_count > 0:

            return Response({"success": True, "message": "Request cancelled successfully"})

        else:

            return Response({"success": False, "error": "Request not found or already cancelled"}, status=404)

            

    except Exception as e:

        print(traceback.format_exc())

        return Response({"success": False, "error": str(e)}, status=500)

@api_view(["POST"])
@permission_classes([HasRoleAndDataPermission])
def cancel_individual_ward_request_item(request):
    try:
        from bson import ObjectId
        import json
        data = request.data
        bill_id = data.get("id") or data.get("bill_id")
        test_id = data.get("test_id")
        test_name = (data.get("test_name") or data.get("name") or data.get("itemName") or "").strip()
        cancel_reason = str(data.get("cancel_reason") or data.get("reason") or "").strip()

        if not bill_id:
            return Response({"success": False, "error": "Bill ID (id) is required"}, status=400)
        if not cancel_reason:
            return Response({"success": False, "error": "Cancellation reason is required"}, status=400)
        if test_id is None and not test_name:
            return Response({"success": False, "error": "test_id or test_name is required"}, status=400)

        collection = mongo_db["hospital_estimatebilling"]
        doc = collection.find_one({"_id": ObjectId(bill_id)})
        if not doc:
            collection = mongo_db["hospital_investbilling"]
            doc = collection.find_one({"_id": ObjectId(bill_id)})
        if not doc:
            return Response({"success": False, "error": "Billing request not found"}, status=404)
        if doc.get("status") == "Cancelled" or doc.get("is_active") is False:
            return Response({"success": False, "error": "Cannot update status on a cancelled ward request"}, status=400)

        raw_items = doc.get("item", [])
        if isinstance(raw_items, str):
            try:
                items = json.loads(raw_items)
            except Exception:
                items = []
        elif isinstance(raw_items, list):
            items = list(raw_items)
        else:
            items = []

        matched_idx = -1
        t_id_str = str(test_id).strip() if test_id is not None else ""
        for idx, itm in enumerate(items):
            if not isinstance(itm, dict):
                continue
            curr_id = str(itm.get("test_id") or itm.get("item_id") or "").strip()
            curr_name = str(itm.get("itemName") or itm.get("name") or "").strip()
            if t_id_str and curr_id == t_id_str:
                matched_idx = idx
                break
            if test_name and curr_name.lower() == test_name.lower():
                matched_idx = idx
                break

        if matched_idx == -1:
            return Response({"success": False, "error": "Test item not found in this request"}, status=404)

        target_item = items[matched_idx]
        if target_item.get("status") == "Cancelled" or target_item.get("cancelled"):
            return Response({"success": False, "error": "This test is already cancelled"}, status=400)

        current_user = str(getattr(request.user, "username", None) or getattr(request.user, "user_id", None) or data.get("user") or data.get("auth-user-id") or "system")
        now_dt = datetime.now()

        # Update item
        target_item["status"] = "Cancelled"
        target_item["cancelled"] = True
        target_item["cancel_reason"] = cancel_reason
        target_item["cancelled_by"] = current_user
        target_item["cancelled_date"] = now_dt
        target_item["status_updated_at"] = now_dt
        target_item["status_updated_by"] = current_user
        items[matched_idx] = target_item

        # Recalculate bill total (excluding cancelled items)
        new_total = sum(float(it.get("price", 0) or 0) * int(it.get("quantity", 1) or 1) for it in items if it.get("status") != "Cancelled")
        new_total_val = int(new_total) if float(new_total).is_integer() else round(float(new_total), 2)

        # Rollup parent bill status
        new_bill_status = compute_investbill_rollup_status(items)
        is_active_val = False if new_bill_status == "Cancelled" else doc.get("is_active", True)

        collection.update_one(
            {"_id": doc["_id"]},
            {"$set": {
                "item": items,
                "total": new_total_val,
                "finalPrice": new_total_val,
                "total_amount": new_total_val,
                "status": new_bill_status,
                "is_active": is_active_val,
                "lastmodified_by": current_user,
                "lastmodified_date": now_dt
            }}
        )

        return Response({
            "success": True,
            "message": f"Test '{target_item.get('itemName') or test_name}' cancelled successfully",
            "bill_status": new_bill_status,
            "total": new_total_val,
            "item": target_item
        })
    except Exception as e:
        print(f"Error in cancel_individual_ward_request_item: {e}\n{traceback.format_exc()}")
        return Response({"success": False, "error": str(e)}, status=500)


@api_view(["POST"])
@permission_classes([HasRoleAndDataPermission])
def update_ward_request_item_status(request):
    try:
        from bson import ObjectId
        import json
        data = request.data
        bill_id = data.get("id") or data.get("bill_id")
        test_id = data.get("test_id")
        test_name = (data.get("test_name") or data.get("name") or data.get("itemName") or "").strip()
        new_status = str(data.get("status") or "").strip()

        if not bill_id:
            return Response({"success": False, "error": "Bill ID (id) is required"}, status=400)
        if not new_status:
            return Response({"success": False, "error": "Status is required"}, status=400)

        collection = mongo_db["hospital_estimatebilling"]
        doc = collection.find_one({"_id": ObjectId(bill_id)})
        if not doc:
            collection = mongo_db["hospital_investbilling"]
            doc = collection.find_one({"_id": ObjectId(bill_id)})
        if not doc:
            return Response({"success": False, "error": "Billing request not found"}, status=404)
        if doc.get("status") == "Cancelled" or doc.get("is_active") is False:
            return Response({"success": False, "error": "Cannot update status on a cancelled ward request"}, status=400)

        raw_items = doc.get("item", [])
        if isinstance(raw_items, str):
            try:
                items = json.loads(raw_items)
            except Exception:
                items = []
        elif isinstance(raw_items, list):
            items = list(raw_items)
        else:
            items = []

        matched_idx = -1
        t_id_str = str(test_id).strip() if test_id is not None else ""
        for idx, itm in enumerate(items):
            if not isinstance(itm, dict):
                continue
            curr_id = str(itm.get("test_id") or itm.get("item_id") or "").strip()
            curr_name = str(itm.get("itemName") or itm.get("name") or "").strip()
            if t_id_str and curr_id == t_id_str:
                matched_idx = idx
                break
            if test_name and curr_name.lower() == test_name.lower():
                matched_idx = idx
                break

        if matched_idx == -1:
            return Response({"success": False, "error": "Test item not found in this request"}, status=404)

        current_user = str(getattr(request.user, "username", None) or getattr(request.user, "user_id", None) or data.get("user") or data.get("auth-user-id") or "system")
        now_dt = datetime.now()

        target_item = items[matched_idx]
        target_item["status"] = new_status
        for k in ["cancelled", "cancel_reason", "cancelled_by", "cancelled_date", "status_updated_at", "status_updated_by"]:
            target_item.pop(k, None)

        items[matched_idx] = target_item

        new_total = sum(float(it.get("price", 0) or 0) * int(it.get("quantity", 1) or 1) for it in items if it.get("status") != "Cancelled")
        new_total_val = int(new_total) if float(new_total).is_integer() else round(float(new_total), 2)
        new_bill_status = compute_investbill_rollup_status(items)
        is_active_val = False if new_bill_status == "Cancelled" else doc.get("is_active", True)

        collection.update_one(
            {"_id": doc["_id"]},
            {"$set": {
                "item": items,
                "total": new_total_val,
                "finalPrice": new_total_val,
                "total_amount": new_total_val,
                "status": new_bill_status,
                "is_active": is_active_val,
                "lastmodified_by": current_user,
                "lastmodified_date": now_dt
            }}
        )

        return Response({
            "success": True,
            "message": f"Test status updated to '{new_status}'",
            "bill_status": new_bill_status,
            "item": target_item
        })
    except Exception as e:
        print(f"Error in update_ward_request_item_status: {e}\n{traceback.format_exc()}")
        return Response({"success": False, "error": str(e)}, status=500)


@api_view(["POST"])
@permission_classes([HasRoleAndDataPermission])
def remove_individual_test_from_lab_ward_request(request):
    """
    Physically removes an individual test from a Lab Ward Request bill BEFORE status is changed.
    Only allowed when status is 'Result Pending' or 'Pending'.
    """
    try:
        import json
        from decimal import Decimal
        from bson import ObjectId, Decimal128

        data = request.data
        request_id = data.get("id") or data.get("bill_id")
        test_id = data.get("test_id")
        test_name = (data.get("test_name") or data.get("name") or data.get("itemName") or "").strip()

        if not request_id:
            return Response({"success": False, "error": "Request ID is required"}, status=400)
        if test_id is None and not test_name:
            return Response({"success": False, "error": "test_id or test_name is required"}, status=400)

        collection = mongo_db["hospital_estimatebilling"]
        doc = collection.find_one({"_id": ObjectId(request_id), "is_ward_request": True})
        if not doc:
            collection = mongo_db["hospital_investbilling"]
            doc = collection.find_one({"_id": ObjectId(request_id), "is_ward_request": True})
        if not doc:
            return Response({"success": False, "error": "Request not found"}, status=404)

        # Parse items
        item_data = doc.get("item", "[]")
        items = json.loads(item_data) if isinstance(item_data, str) else list(item_data or [])

        # Step: Guard status & remove item
        new_items = []
        found = False
        for itm in items:
            is_match = False
            if test_id and str(itm.get("test_id")) == str(test_id):
                is_match = True
            elif not test_id and test_name and (itm.get("itemName") == test_name or itm.get("test_name") == test_name):
                is_match = True

            if is_match and not found:
                item_status = itm.get("status") or doc.get("status") or "Result Pending"
                if item_status not in ["Result Pending", "Pending", ""]:
                    return Response({
                        "success": False,
                        "error": f"Cannot remove test. Status has already been updated to '{item_status}'."
                    }, status=400)
                found = True
                continue  # Physically remove this test

            new_items.append(itm)

        if not found:
            return Response({"success": False, "error": "Test item not found in this request"}, status=404)

        # Recalculate bill total
        new_total = sum(float(t.get("price", 0)) for t in new_items)
        dec_total = Decimal128(Decimal(str(new_total)))
        update_fields = {
            "item": new_items,
            "total": dec_total,
            "finalPrice": dec_total,
            "total_amount": new_total,
            "last_modified_date": timezone.now()
        }

        if len(new_items) == 0:
            update_fields["is_active"] = False
            update_fields["status"] = "Cancelled"

        collection.update_one({"_id": ObjectId(request_id)}, {"$set": update_fields})
        return Response({"success": True, "message": "Test removed successfully", "remaining_count": len(new_items)})
    except Exception as e:
        return Response({"success": False, "error": str(e)}, status=500)

@api_view(["GET"])

@permission_classes([HasRoleAndDataPermission])

def get_medicine_ward_requests(request):

    try:

        uhid = request.query_params.get("uhid")

        ip_number = request.query_params.get("ipNumber")

        outlet_code = request.query_params.get("outlet_code")

        if not uhid:

            return Response({"success": False, "error": "UHID is required"}, status=400)

        # Build query for hospital_wardrequest (primary) and legacy hospital_pharmacybilling
        wr_query = {
            "uhid": uhid,
            "is_deleted": {"$ne": True},
        }
        if ip_number and str(ip_number).strip() not in ["-", "null", "undefined", ""]:
            clean_ip = str(ip_number).strip()
            wr_query["$or"] = [
                {"inpatient_number": clean_ip},
                {"ipNumber": clean_ip},
                {"admission_mrn": clean_ip},
            ]
        else:
            wr_query["is_ward_request"] = True

        if outlet_code:
            wr_query["outlet_code"] = outlet_code

        wr_cursor = mongo_db["hospital_wardrequest"].find(wr_query).sort("ward_request_date", -1)
        requests_data = [serialize_doc(d) for d in wr_cursor]

        # Legacy fallback for older ward requests still in hospital_pharmacybilling
        legacy_query = dict(wr_query)
        legacy_query["source_ward_request_id"] = {"$exists": False}
        legacy_query["migrated_to_wardrequest"] = {"$ne": True}
        legacy_query["is_ward_request"] = True
        legacy_cursor = mongo_db["hospital_pharmacybilling"].find(legacy_query).sort("bill_date", -1)
        seen_req_nos = {str(d.get("request_no") or "").strip() for d in requests_data if d.get("request_no")}
        for leg in legacy_cursor:
            leg_s = serialize_doc(leg)
            leg_req = str(leg_s.get("request_no") or "").strip()
            if leg_req and leg_req in seen_req_nos:
                continue
            requests_data.append(leg_s)

        # --- Batch-load item names ---

        all_item_ids = set()

        all_bill_types = set()
        all_linked_bill_nos = set()
        all_wr_ids = set()

        for doc in requests_data:
            if doc.get("ward_request_id") is not None:
                all_wr_ids.add(doc.get("ward_request_id"))

            bt_val = doc.get("bill_type")

            if bt_val is not None:

                try:

                    all_bill_types.add(int(bt_val))

                except (ValueError, TypeError):

                    all_bill_types.add(str(bt_val))

            items_to_scan = doc.get("medicine_particulars") or doc.get("items") or []

            for itm in items_to_scan:

                if isinstance(itm, dict):
                    iid = itm.get("item_id") or itm.get("item_code")
                    if iid:
                        try:
                            all_item_ids.add(int(iid))
                        except (ValueError, TypeError):
                            pass
                    for pb_no in (itm.get("pharmacy_bills") or []):
                        if pb_no:
                            all_linked_bill_nos.add(str(pb_no).strip())

        bill_item_detail_map = {}
        wr_item_detail_map = {}
        if all_linked_bill_nos or all_wr_ids:
            or_conds = []
            if all_linked_bill_nos:
                or_conds.append({"bill_no": {"$in": list(all_linked_bill_nos)}})
            if all_wr_ids:
                or_conds.append({"ward_request_id": {"$in": list(all_wr_ids)}})
                or_conds.append({"source_ward_request_id": {"$in": list(all_wr_ids)}})
            for pb in mongo_db["hospital_pharmacybilling"].find(
                {"$or": or_conds, "is_deleted": {"$ne": True}},
                {"bill_no": 1, "ward_request_id": 1, "source_ward_request_id": 1, "medicine_particulars": 1, "_id": 0},
            ):
                pb_no = str(pb.get("bill_no") or "").strip()
                pb_wr_id = pb.get("ward_request_id") or pb.get("source_ward_request_id")
                for pm in (pb.get("medicine_particulars") or []):
                    if not isinstance(pm, dict) or pm.get("is_deleted") or pm.get("deleted_is"):
                        continue
                    pm_iid = str(pm.get("item_id") or "").strip()
                    if not pm_iid:
                        continue
                    detail_entry = {
                        "bill_no": pb_no,
                        "batch_number": str(pm.get("batch_number") or "").strip(),
                        "expiry_date": pm.get("expiry_date") or "",
                        "billed_qty": float(pm.get("billed_qty") or pm.get("dispatched_qty") or pm.get("qty") or 0),
                        "mrp": float(pm.get("mrp") or pm.get("price") or 0),
                        "price": float(pm.get("price") or pm.get("mrp") or 0),
                    }
                    if pb_no:
                        bill_item_detail_map.setdefault((pb_no, pm_iid), []).append(detail_entry)
                    if pb_wr_id is not None:
                        wr_item_detail_map.setdefault((str(pb_wr_id), pm_iid), []).append(detail_entry)

        item_name_map = {}

        if all_item_ids:

            for itm in mongo_db["hospital_pharmacyitem"].find(

                {"item_id": {"$in": list(all_item_ids)}},

                {"item_id": 1, "item_name": 1, "_id": 0}

            ):

                item_name_map[itm.get("item_id")] = itm.get("item_name", "")

        bill_name_map = {}

        if all_bill_types:

            for bt in mongo_db["hospital_billtype"].find(

                {"bill_type": {"$in": list(all_bill_types)}},

                {"bill_type": 1, "bill_name": 1, "_id": 0}

            ):

                bill_name_map[bt.get("bill_type")] = bt.get("bill_name", "")

                bill_name_map[str(bt.get("bill_type"))] = bt.get("bill_name", "")

        # Build doctor mapping (employeeId -> employeeName)
        doc_map = {}
        try:
            from pymongo import MongoClient
            import os
            g_client = MongoClient(os.getenv("GLOBAL_DB_HOST", "mongodb://localhost:27017"))
            for d in g_client["Global"]["backend_diagnostics_profile"].find({}, {"employeeId": 1, "employeeName": 1}):
                if d.get("employeeId") and d.get("employeeName"):
                    doc_map[str(d["employeeId"]).strip()] = str(d["employeeName"]).strip()
        except Exception:
            pass

        formatted_data = []

        for doc in requests_data:

            import json

            # Priority 1: Strict Cancellation Check
            is_doc_cancelled = (
                doc.get("is_cancelled") is True
                or str(doc.get("ward_request_status") or "").strip().lower() == "cancelled"
                or str(doc.get("status") or "").strip().lower() == "cancelled"
                or str(doc.get("billing_status") or "").strip().lower() == "cancelled"
            )
            if is_doc_cancelled:
                raw_st = "Cancelled"
            elif (
                doc.get("paymentStatus") == "Paid"
                or doc.get("is_dispatched") is True
                or str(doc.get("ward_request_status") or "").strip().lower() in ["completed", "paid", "billed"]
                or str(doc.get("billing_status") or "").strip().lower() in ["completed", "paid", "billed"]
                or str(doc.get("status") or "").strip().lower() in ["completed", "paid", "billed"]
            ):
                raw_st = "Billed"
            elif str(doc.get("ward_request_status") or doc.get("billing_status") or doc.get("status") or "").strip():
                raw_st = str(doc.get("ward_request_status") or doc.get("billing_status") or doc.get("status")).strip()
            else:
                raw_st = "Pending"

            items = doc.get("medicine_particulars")
            if not items:
                items = doc.get("items", [])

            if isinstance(items, str):

                try:

                    items = json.loads(items)

                except Exception:

                    items = []

            medicines = []

            for itm in (items or []):

                if isinstance(itm, str):

                    try:

                        itm = json.loads(itm)

                    except Exception:

                        continue

                if not isinstance(itm, dict):

                    continue

                try:

                    item_id_int = int(itm.get("item_id") or itm.get("item_code") or 0)

                except (ValueError, TypeError):

                    item_id_int = 0

                resolved_name = (
                    item_name_map.get(item_id_int)
                    or itm.get("item_name")
                    or itm.get("itemName")
                    or itm.get("medicine_name")
                    or itm.get("name")
                    or (f"Item {item_id_int}" if item_id_int else "")
                )
                orig_qty = float(itm.get("requested_qty") if itm.get("requested_qty") is not None else (itm.get("quantity") or itm.get("qty") or 0))
                is_billed_or_paid = (raw_st == "Billed" or doc.get("paymentStatus") == "Paid")
                sub_qty = float(itm.get("substituted_qty") or 0)
                del_qty = float(itm.get("deleted_qty") or 0)
                trans_qty = float(itm.get("transferred_qty") or 0)
                raw_disp_val = itm.get("dispatched_qty")
                prelim_disp = float(raw_disp_val) if raw_disp_val is not None else (max(0.0, orig_qty - sub_qty - trans_qty - del_qty) if is_billed_or_paid else 0.0)
                item_disp_status = itm.get("dispatch_status") or (
                    "deleted" if (orig_qty > 0 and orig_qty - del_qty <= 0)
                    else (
                        "transferred" if (orig_qty > 0 and orig_qty - trans_qty <= 0 and prelim_disp <= 0 and sub_qty <= 0 and del_qty <= 0)
                        else (
                            "substituted" if (orig_qty > 0 and orig_qty - sub_qty <= 0 and prelim_disp <= 0 and del_qty <= 0 and trans_qty <= 0)
                            else (
                                "dispatched" if (orig_qty > 0 and (orig_qty - del_qty) <= (prelim_disp + sub_qty + trans_qty))
                                else ("partial" if (prelim_disp + sub_qty + trans_qty) > 0 else "pending")
                            )
                        )
                    )
                )
                status_lc = str(item_disp_status or "").strip().lower()
                if status_lc in ("substituted", "transferred", "deleted", "cancelled"):
                    disp_qty = 0.0
                else:
                    disp_qty = prelim_disp

                iid_str_key = str(itm.get("item_id") or itm.get("item_code") or "").strip()
                item_bills_list = [str(b).strip() for b in (itm.get("pharmacy_bills") or []) if b]
                billed_batches = []
                for b_no in item_bills_list:
                    billed_batches.extend(bill_item_detail_map.get((b_no, iid_str_key), []))
                if not billed_batches and doc.get("ward_request_id") is not None:
                    billed_batches = list(wr_item_detail_map.get((str(doc.get("ward_request_id")), iid_str_key), []))

                resolved_batch = str(itm.get("batch_number") or "").strip()
                if not resolved_batch and billed_batches:
                    unique_batches = []
                    for bb in billed_batches:
                        bn = bb.get("batch_number")
                        if bn and bn not in unique_batches:
                            unique_batches.append(bn)
                    resolved_batch = ", ".join(unique_batches)

                resolved_expiry = itm.get("expiry_date") or (billed_batches[0].get("expiry_date") if billed_batches else "")
                resolved_price = itm.get("price") or itm.get("rate") or itm.get("amount") or itm.get("mrp") or (billed_batches[0].get("price") if billed_batches else 0)
                resolved_mrp = itm.get("mrp") or (billed_batches[0].get("mrp") if billed_batches else resolved_price)

                already_returned = 0.0
                for pr in (doc.get("pending_returns") or []):
                    if isinstance(pr, dict) and str(pr.get("status") or "").strip() in ("Pending", "Approved"):
                        for pri in (pr.get("items") or []):
                            if isinstance(pri, dict) and str(pri.get("item_id") or "").strip() == iid_str_key:
                                already_returned += float(pri.get("return_qty") or pri.get("returned_qty") or 0)
                if status_lc in ("substituted", "transferred", "deleted", "cancelled", "pending"):
                    returnable_qty = 0.0
                else:
                    returnable_qty = max(0.0, round(disp_qty - already_returned, 3))

                medicines.append({
                    "item_id": itm.get("item_id") or itm.get("item_code", ""),
                    "substitute_for": itm.get("substitute_for"),
                    "item_name": resolved_name,
                    "name": resolved_name,
                    "batch_number": resolved_batch,
                    "expiry_date": resolved_expiry,
                    "mrp": resolved_mrp,
                    "billed_batches": billed_batches,
                    "returned_qty": round(already_returned, 3),
                    "returnable_qty": returnable_qty,
                    "quantity": orig_qty,
                    "qty": orig_qty,
                    "requested_qty": orig_qty,
                    "dispatched_qty": disp_qty,
                    "substituted_qty": sub_qty,
                    "deleted_qty": del_qty,
                    "deleted_remarks": itm.get("deleted_remarks"),
                    "deleted_by": itm.get("deleted_by"),
                    "deleted_date": itm.get("deleted_date"),
                    "transferred_to": itm.get("transferred_to"),
                    "transferred_qty": trans_qty,
                    "pending_qty": max(0.0, orig_qty - del_qty - disp_qty - sub_qty - trans_qty),
                    "dispatch_status": item_disp_status,
                    "pharmacy_bills": itm.get("pharmacy_bills") or [],
                    "dosage": itm.get("dosage", ""),

                    "noOfDays": itm.get("noOfDays", ""),

                    "dose": itm.get("dose", ""),

                    "doseunit": itm.get("doseunit", ""),

                    "doseUnit": itm.get("doseUnit", itm.get("doseunit", "")),

                    "route": itm.get("route", ""),

                    "remark": itm.get("remark", ""),

                    "price": resolved_price,

                    "instruction": itm.get("instruction", ""),

                    "is_deleted": itm.get("is_deleted", False),

                    "edit_history": itm.get("edit_history", []),

                    "status": itm.get("status") or raw_st,

                })

            _raw_dt = doc.get("ward_request_date") or doc.get("bill_date") or doc.get("created_date")

            _req_date = ""

            _req_time = ""

            if _raw_dt:

                _dt_obj = None

                if isinstance(_raw_dt, str):

                    try:

                        _dt_obj = datetime.fromisoformat(_raw_dt.replace("Z", "+00:00"))

                    except Exception:

                        _req_date = _raw_dt[:10] if len(_raw_dt) >= 10 else _raw_dt

                elif hasattr(_raw_dt, "astimezone") or isinstance(_raw_dt, datetime):

                    _dt_obj = _raw_dt

                if _dt_obj:

                    try:

                        if not _dt_obj.tzinfo:

                            _dt_obj = pytz.UTC.localize(_dt_obj)

                        kolkata_tz = pytz.timezone("Asia/Kolkata")

                        _dt_ist = _dt_obj.astimezone(kolkata_tz)

                        _req_date = _dt_ist.strftime("%d-%m-%Y")

                        _req_time = _dt_ist.strftime("%I:%M %p")

                    except Exception:

                        _req_date = str(_raw_dt)[:10]

            raw_doc_id = doc.get("doctor_id") or doc.get("doctor") or ""

            resolved_doctor_name = get_doctor_name_by_id(raw_doc_id) or str(raw_doc_id)

            raw_bt = doc.get("bill_type")

            resolved_bill_name = bill_name_map.get(raw_bt) or bill_name_map.get(str(raw_bt)) or doc.get("bill_type_no") or ""

            # Resolve Request No & Final Bill No:
            # - If converted to bill: display the final bill number (e.g. 262701000013 or 2627/036542)
            # - If pending: display the request number (e.g. MRIP001)
            last_disp_no = (doc.get("dispatch_history") and doc.get("dispatch_history")[-1].get("bill_no"))
            if last_disp_no and str(last_disp_no).startswith("MR"):
                last_disp_no = None

            final_bill_no = (
                doc.get("billed_bill_no")
                or doc.get("converted_bill_no")
                or last_disp_no
                or (doc.get("bill_no") if raw_st == "Billed" and not str(doc.get("bill_no", "")).startswith("MR") else None)
                or doc.get("bill_number")
            )
            raw_req_no = doc.get("request_no") or (doc.get("bill_no") if str(doc.get("bill_no", "")).startswith("MR") else None)
            if not raw_req_no and not final_bill_no:
                raw_req_no = f"MRIP{str(doc.get('Bill_id') or str(doc.get('_id'))[-4:]).zfill(3)}"

            active_display_no = final_bill_no if (raw_st == "Billed" and final_bill_no) else (raw_req_no or final_bill_no or "")

            item_bills = []
            for m_it in medicines:
                for b_no in (m_it.get("pharmacy_bills") or []):
                    if b_no and b_no not in item_bills:
                        item_bills.append(b_no)

            formatted_data.append({
                "id": str(doc.get("_id")),
                "ward_request_id": doc.get("ward_request_id"),
                "Bill_id": doc.get("Bill_id") or doc.get("ward_request_id"),
                "bill_no": active_display_no,
                "request_no": raw_req_no or "",
                "billed_bill_no": final_bill_no or "",
                "pharmacy_bills": item_bills,
                "is_converted": bool(final_bill_no and raw_st == "Billed"),
                "reqId": active_display_no or str(doc.get("ward_request_id") or doc.get("Bill_id") or doc.get("_id")),
                "uhid": doc.get("uhid", ""),
                "ipNumber": doc.get("inpatient_number", ""),
                "billType": doc.get("bill_type", ""),
                "billTypeNo": doc.get("bill_type_no", ""),
                "billName": resolved_bill_name,
                "roomNo": doc.get("room_no") or "",
                "wardName": doc.get("room_no") or "",
                "reqDate": _req_date,
                "reqTime": _req_time,
                "status": raw_st,
                "ward_request_status": doc.get("ward_request_status") or raw_st,
                "dispatch_status": doc.get("dispatch_status") or ("dispatched" if raw_st == "Billed" else "pending"),
                "is_dispatched": bool(doc.get("is_dispatched")),
                "linked_Hospital_wardRequest_ids": doc.get("linked_Hospital_wardRequest_ids") or [],
                "doctor": resolved_doctor_name,
                "doctorId": str(raw_doc_id),
                "doctorName": resolved_doctor_name,
                "outlet_code": doc.get("outlet_code", ""),
                "isDischarge": doc.get("billing_mode") == "DISCHARGE MEDICINE",
                "medicines": medicines,
                "total_amount": doc.get("total_amount", 0),
                "pending_returns": doc.get("pending_returns", []),
            })

        return Response({"success": True, "data": formatted_data})

    except Exception as e:

        import traceback

        print(traceback.format_exc())

        return Response({"success": False, "error": str(e)}, status=500)

@api_view(["PATCH"])

@permission_classes([HasRoleAndDataPermission])

def update_medicine_ward_request(request):

    """

    Patch individual medicines inside an existing ward request.

    Supports:

      - Soft-deleting a medicine (is_deleted: true)

      - Changing qty / dosage with an audit trail in edit_history

    """

    import traceback

    try:

        data = request.data

        bill_id = data.get("_id") or data.get("record_id") or data.get("ward_request_id") or data.get("Bill_id") or data.get("id") or data.get("reqId")

        updated_medicines = data.get("medicine_particulars", [])

        changed_by = (
            request.headers.get("User-Id")
            or data.get("auth-user-id")
            or "system"
        )

        if not bill_id:

            return Response({"success": False, "error": "ward_request_id or Bill_id is required"}, status=400)

        from bson import ObjectId
        wr_queries = []
        if str(bill_id).isdigit():
            wr_queries.append({"ward_request_id": int(bill_id)})
            wr_queries.append({"Bill_id": int(bill_id)})
            wr_queries.append({"Bill_id": str(bill_id)})
        if ObjectId.is_valid(str(bill_id)):
            wr_queries.append({"_id": ObjectId(bill_id)})
        wr_queries.append({"request_no": str(bill_id)})
        wr_queries.append({"bill_no": str(bill_id)})
        wr_query = {"$or": wr_queries} if len(wr_queries) > 1 else wr_queries[0]

        wr_doc = mongo_db["hospital_wardrequest"].find_one(wr_query)
        bill = None
        is_new_wr = wr_doc is not None

        if is_new_wr:
            wr_status = str(wr_doc.get("ward_request_status") or "Pending").strip()
            if wr_status in ["Processing", "Billed", "Cancelled"]:
                return Response(
                    {"success": False, "error": f"Cannot edit a {wr_status} request"},
                    status=400,
                )
            existing = list(wr_doc.get("medicine_particulars") or [])
        else:
            try:
                if str(bill_id).isdigit():
                    bill = PharmacyBilling.objects.filter(Bill_id=int(bill_id)).first()
                if not bill:
                    bill = PharmacyBilling.objects.filter(Bill_id=str(bill_id)).first()
            except Exception:
                bill = None

            if not bill:
                doc = mongo_db["hospital_pharmacybilling"].find_one(wr_query)
                if doc and doc.get("Bill_id") is not None:
                    try:
                        bill = PharmacyBilling.objects.filter(Bill_id=doc.get("Bill_id")).first()
                    except Exception:
                        pass

            if not bill:
                return Response({"success": False, "error": "Ward request not found"}, status=404)

            if bill.billing_status in ["Processing", "Billed", "Cancelled"]:
                return Response(
                    {"success": False, "error": f"Cannot edit a {bill.billing_status} request"},
                    status=400,
                )
            existing = list(bill.medicine_particulars or [])

        # Build a lookup map keyed by (item_id, batch_number)

        existing_map = {}

        for idx, itm in enumerate(existing):

            if not isinstance(itm, dict):

                continue

            key = (str(itm.get("item_id", "")), str(itm.get("batch_number", "")))

            existing_map[key] = (idx, itm)

        changed_at = timezone.now().isoformat()

        for incoming in updated_medicines:

            if not isinstance(incoming, dict):

                continue

            key = (str(incoming.get("item_id", "")), str(incoming.get("batch_number", "")))

            if key not in existing_map:

                continue

            idx, current = existing_map[key]

            audit_entry = {}

            # --- Handle soft delete ---

            if incoming.get("is_deleted") and not current.get("is_deleted"):

                current["is_deleted"] = True

                audit_entry = {

                    "changed_by": changed_by,

                    "changed_at": changed_at,

                    "action": "deleted",

                }

            else:

                # --- Handle qty change ---

                old_qty = current.get("requested_qty", current.get("quantity", current.get("qty", 0)))

                new_qty = incoming.get("requested_qty", incoming.get("quantity", incoming.get("qty", old_qty)))

                # --- Handle dosage change ---

                old_dosage = current.get("dosage", "")

                new_dosage = incoming.get("dosage", old_dosage)

                qty_changed = str(old_qty) != str(new_qty)

                dosage_changed = old_dosage != new_dosage

                if qty_changed or dosage_changed:

                    audit_entry = {

                        "changed_by": changed_by,

                        "changed_at": changed_at,

                        "action": "edited",

                    }

                    if qty_changed:

                        audit_entry["old_qty"] = old_qty

                        audit_entry["new_qty"] = new_qty

                        if is_new_wr:
                            current["requested_qty"] = float(new_qty)
                        else:
                            current["qty"] = new_qty

                    if dosage_changed:

                        audit_entry["old_dosage"] = old_dosage

                        audit_entry["new_dosage"] = new_dosage

                        current["dosage"] = new_dosage

                if "dispatched_qty" in incoming:
                    current["dispatched_qty"] = incoming.get("dispatched_qty")
                elif "dispatched_qty" not in current:
                    current["dispatched_qty"] = None

            current.pop("quantity", None)
            current.pop("pending_qty", None)
            current.pop("deleted_is", None)
            current.pop("is_save_later", None)

            if audit_entry:

                eh = current.get("edit_history", [])

                if not isinstance(eh, list):

                    eh = []

                eh.append(audit_entry)

                current["edit_history"] = eh

            existing[idx] = current

        if is_new_wr:
            active_remaining = [
                itm for itm in existing
                if isinstance(itm, dict) and not itm.get("is_deleted") and not itm.get("deleted_is")
            ]
            wr_set_payload = {
                "medicine_particulars": existing,
                "lastmodified_by": changed_by,
                "lastmodified_date": timezone.now(),
            }
            if len(active_remaining) == 0:
                wr_set_payload["ward_request_status"] = "Cancelled"
                wr_set_payload["is_active"] = False
            mongo_db["hospital_wardrequest"].update_one(
                {"_id": wr_doc["_id"]},
                {
                    "$set": wr_set_payload,
                    "$push": {
                        "history": {
                            "action": "cancelled" if len(active_remaining) == 0 else "edited",
                            "changed_by": changed_by,
                            "changed_at": timezone.now(),
                        }
                    },
                },
            )
        else:
            bill.medicine_particulars = existing

            # Recalculate totals from non-deleted items
            new_total = sum(
                float(itm.get("quantity", itm.get("qty", 0))) * float(itm.get("price", 0))
                for itm in existing
                if isinstance(itm, dict) and not itm.get("is_deleted")
            )

            bill.total_amount = round(new_total, 2)
            bill.net_amount = round(new_total, 2)
            bill.lastmodified_by = changed_by
            bill.save()

        return Response({"success": True, "message": "Ward request updated successfully"})

    except Exception as e:

        print(traceback.format_exc())

        return Response({"success": False, "error": str(e)}, status=500)

@api_view(["POST"])

@permission_classes([HasRoleAndDataPermission])

def save_medicine_ward_request(request):
    lock_key = None
    try:

        data = request.data

        print(data)

        current_user = data.get('auth-user-id')

        branch_code = data.get('auth-branch-code')

        hospital_code = data.get('auth-hospital-code')

        outlet_code = data.get('outlet_code')

        

        medicine_particulars = data.get("medicine_particulars", [])

        total_amount = round(float(data.get("total_amount") or 0), 2)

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

        adm_doc = mongo_db["hospital_admission"].find_one({
            "$or": [{"uhid": data.get("uhid")}, {"ipNumber": data.get("ipNumber")}],
            "is_admitted": True,
            "is_cancelled": {"$ne": True},
            "is_discharged": {"$ne": True}
        })

        if not room_no:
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

        floor_err = _validate_staff_floor_for_investigation(request, adm_doc, room_no)
        if floor_err:
            return floor_err

        patient_name = data.get("patient_name", "").strip()

        if not patient_name:

            # Fallback to Admission via PyMongo

            admission = mongo_db["hospital_admission"].find_one({"uhid": data.get("uhid"), "is_admitted": True, "is_cancelled": {"$ne": True}, "is_discharged": {"$ne": True}})

            if admission and "patient_details" in admission:

                fname = admission["patient_details"].get("firstName", "")

                lname = admission["patient_details"].get("lastName", "")

                patient_name = f"{fname} {lname}".strip()

        # Strip item names from particulars before saving as per user request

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

        # Determine whether this is an Inpatient or Outpatient request
        raw_ip = str(data.get("ipNumber") or data.get("inpatient_number") or "").strip()
        is_ip = bool(raw_ip and raw_ip not in ["-", "null", "undefined", "None", ""])
        bt_val = data.get("bill_type")
        bt_name = str(data.get("billTypeName") or "").upper()
        if bt_val == 18 or "IP" in bt_name:
            is_ip = True
        elif bt_val == 42 or "OP" in bt_name:
            is_ip = False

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

        req_no = get_next_medicine_ward_request_no(is_ip=is_ip, prefix="WR-")

        # Create Ward Request in hospital_wardrequest
        wr = HospitalWardRequest(
            branch_code=branch_code,
            outlet_code=outlet_code,
            hospital_code=hospital_code,
            is_active=True,
            request_no=req_no,
            ward_request_date=timezone.now() if 'timezone' in globals() else datetime.now(),
            uhid=data.get("uhid"),
            inpatient_number=data.get("ipNumber") or data.get("inpatient_number"),
            patientname=data.get("patientname") or None,
            age=data.get("age") if data.get("age") not in ("", None) else None,
            doctor_id=doctor_id,
            room_no=room_no,
            billing_mode="DISCHARGE MEDICINE" if data.get("is_discharge") else "WARD REQUEST",
            bill_type=data.get("bill_type"),
            is_ward_request=True,
            Package_id=str(data.get("Package_id") or data.get("package_id") or ""),
            medicine_particulars=cleaned_particulars,
            ward_request_status="Pending",
            is_dispatched=False,
            dispatch_status="pending",
            is_received=False,
            pending_returns=[],
            linked_Hospital_wardRequest_ids=[],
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
                "linked_Hospital_wardRequest_ids": [],
                "history": [],
            }},
        )

        response_payload = {
            "success": True,
            "message": "Medicine ward request saved successfully",
            "id": wr.ward_request_id,
            "ward_request_id": wr.ward_request_id,
            "request_no": req_no,
            "bill_no": None,
        }
        complete_ward_request_guard(mongo_db, lock_key, response_payload)
        return Response(response_payload)

        

    except Exception as e:
        fail_ward_request_guard(mongo_db, lock_key)
        import traceback

        print(traceback.format_exc())

        return Response({"success": False, "error": str(e)}, status=500)

@api_view(["GET", "POST"])

# @permission_classes([HasRoleAndDataPermission])

def dosage_master_view(request):

    dosage_col = mongo_db["hospital_dosage"]

    try:

        if request.method == "GET":

            dosages = list(dosage_col.find({}, {"_id": 0}))

            return Response({"success": True, "data": dosages})

            

        elif request.method == "POST":

            data = request.data

            dosage_name = data.get("dosage_name")

            if not dosage_name:

                return Response({"success": False, "message": "Dosage name is required"}, status=400)

            

            # Simple check/upsert

            dosage_col.update_one(

                {"dosage_name": dosage_name},

                {"$set": {"dosage_name": dosage_name, "created_at": datetime.now()}},

                upsert=True

            )

            return Response({"success": True, "message": "Dosage saved successfully"})

    except Exception as e:

        return Response({"success": False, "error": str(e)}, status=500)

@api_view(["POST"])

# @permission_classes([HasRoleAndDataPermission])

def cancel_medicine_ward_request(request):

    try:

        from bson import ObjectId

        data = request.data

        request_id = data.get("_id") or data.get("record_id") or data.get("id") or data.get("ward_request_id") or data.get("Bill_id") or data.get("reqId")

        if not request_id:

            return Response({"success": False, "error": "Request ID is required"}, status=400)

        cancel_reason = str(data.get("cancel_reason") or data.get("reason") or "").strip()

        if not cancel_reason:

            return Response({"success": False, "error": "Cancellation reason is required"}, status=400)

        cancelled_by = str(getattr(request.user, "username", None) or getattr(request.user, "user_id", None) or data.get("user") or "system")

        queries = []

        if str(request_id).isdigit():

            queries.append({"ward_request_id": int(request_id)})
            queries.append({"Bill_id": int(request_id)})
            queries.append({"Bill_id": str(request_id)})

        if ObjectId.is_valid(str(request_id)):

            queries.append({"_id": ObjectId(request_id)})

        queries.append({"request_no": str(request_id)})
        queries.append({"bill_no": str(request_id)})
        queries.append({"_id": str(request_id)})

        query = {"$or": queries} if len(queries) > 1 else queries[0]

        wr_update_payload = {
            "ward_request_status": "Cancelled",
            "is_active": False,
            "cancel_reason": cancel_reason,
            "lastmodified_by": cancelled_by,
            "lastmodified_date": datetime.now()
        }

        result = mongo_db["hospital_wardrequest"].update_one(
            query,
            {
                "$set": wr_update_payload,
                "$push": {
                    "history": {
                        "action": "cancelled",
                        "reason": cancel_reason,
                        "changed_by": cancelled_by,
                        "changed_at": datetime.now(),
                    }
                },
            }
        )

        # Fallback to legacy collections if not found in hospital_wardrequest
        if result.matched_count == 0:
            legacy_payload = {
                "billing_status": "Cancelled",
                "is_deleted": True,
                "cancel_reason": cancel_reason,
                "cancelled_by": cancelled_by,
                "cancelled_date": datetime.now(),
                "lastmodified_date": datetime.now()
            }
            result = mongo_db["hospital_pharmacybilling"].update_one(query, {"$set": legacy_payload})
            if result.matched_count == 0:
                result = mongo_db["hospital_oppharmacybill"].update_one(query, {"$set": legacy_payload})

        if result.matched_count > 0:

            return Response({"success": True, "message": "Medicine ward request cancelled successfully"})

        else:

            return Response({"success": False, "error": "Request not found"}, status=404)

            

    except Exception as e:

        print(traceback.format_exc())

        return Response({"success": False, "error": str(e)}, status=500)

@api_view(["POST"])

# @permission_classes([HasRoleAndDataPermission])

def remove_individual_medicine_from_ward_request(request):

    try:

        from bson import ObjectId

        data = request.data

        request_id = data.get("_id") or data.get("record_id") or data.get("ward_request_id") or data.get("id") or data.get("Bill_id") or data.get("reqId")

        item_id = data.get("item_id")

        item_name = data.get("item_name")

        batch_number = data.get("batch_number")

        

        if not request_id:

            return Response({"success": False, "error": "Request ID is required"}, status=400)

            

        queries = []

        if str(request_id).isdigit():

            queries.append({"ward_request_id": int(request_id)})
            queries.append({"Bill_id": int(request_id)})
            queries.append({"Bill_id": str(request_id)})

        if ObjectId.is_valid(str(request_id)):

            queries.append({"_id": ObjectId(request_id)})

        queries.append({"request_no": str(request_id)})
        queries.append({"bill_no": str(request_id)})
        queries.append({"_id": str(request_id)})

        query = {"$or": queries} if len(queries) > 1 else queries[0]

        collection = mongo_db["hospital_wardrequest"]
        doc = collection.find_one(query)
        is_wr_coll = doc is not None

        if not doc:
            collection = mongo_db["hospital_pharmacybilling"]
            doc = collection.find_one(query)

        if not doc:
            collection = mongo_db["hospital_oppharmacybill"]
            doc = collection.find_one(query)

            

        if not doc:

            return Response({"success": False, "error": "Request not found"}, status=404)

            

        items = doc.get("medicine_particulars", [])

        if isinstance(items, str):

            import json

            try:

                items = json.loads(items)

            except Exception:

                items = []

        new_items = []

        found = False

        for itm in items:

            if not isinstance(itm, dict):

                continue

            match_id = item_id and str(itm.get("item_id", "")) == str(item_id)

            match_batch = not batch_number or str(itm.get("batch_number", "")) == str(batch_number)

            if match_id and match_batch and not found:

                found = True

                continue

            if not item_id and itm.get("itemName", itm.get("item_name", "")) == item_name and not found:

                found = True

                continue

            new_items.append(itm)

            

        if found:

            if is_wr_coll:
                update_data = {
                    "medicine_particulars": new_items,
                    "lastmodified_date": datetime.now()
                }
                if len([t for t in new_items if not t.get("is_deleted")]) == 0:
                    update_data["ward_request_status"] = "Cancelled"
                    update_data["is_active"] = False
            else:
                new_total = round(sum(
                    float(t.get("price", t.get("Price", t.get("mrp", 0)))) * float(t.get("quantity", t.get("qty", 1)))
                    for t in new_items if not t.get("is_deleted")
                ), 2)

                update_data = {
                    "medicine_particulars": new_items,
                    "total_amount": new_total,
                    "net_amount": new_total,
                    "lastmodified_date": datetime.now()
                }

                if len([t for t in new_items if not t.get("is_deleted")]) == 0:
                    update_data["billing_status"] = "Cancelled"
                    update_data["is_deleted"] = True

            collection.update_one({"_id": doc["_id"]}, {"$set": update_data})

            

            return Response({

                "success": True, 

                "message": "Medicine removed successfully",

                "remaining_medicines": len(new_items)

            })

        else:

            return Response({"success": False, "error": "Medicine not found in request"}, status=404)

            

    except Exception as e:

        print(traceback.format_exc())

        return Response({"success": False, "error": str(e)}, status=500)


def _parse_ward_particulars(raw_particulars):
    if isinstance(raw_particulars, str):
        import json
        try:
            raw_particulars = json.loads(raw_particulars)
        except Exception:
            raw_particulars = []
    return list(raw_particulars or [])


def _find_ward_request_doc(ward_request_id):
    from bson import ObjectId

    queries = []
    if str(ward_request_id).isdigit():
        queries.append({"ward_request_id": int(ward_request_id)})
        queries.append({"ward_request_id": str(ward_request_id)})
    if ObjectId.is_valid(str(ward_request_id)):
        queries.append({"_id": ObjectId(str(ward_request_id))})
    queries.append({"request_no": str(ward_request_id).strip()})

    query = {"$or": queries} if len(queries) > 1 else queries[0]
    collection = mongo_db["hospital_wardrequest"]
    return collection, collection.find_one(query)


def _recompute_item_and_request_status(particulars, current_wr_status="Processing"):
    """
    Validates and recomputes per-item `dispatch_status` and request-level rollup:
      - requested_qty - deleted_qty < dispatched_qty + substituted_qty -> raises ValueError
      - requested_qty - deleted_qty == 0 -> 'deleted'
      - requested_qty - substituted_qty == 0 (del=0, disp=0) -> 'substituted'
      - requested_qty - deleted_qty == dispatched_qty + substituted_qty -> 'dispatched'
      - dispatched_qty + substituted_qty == 0 -> 'pending'
      - requested_qty - deleted_qty > dispatched_qty + substituted_qty -> 'partial'
    Returns (new_wr_status, new_is_dispatched, new_dispatch_status, new_is_active).
    """
    statuses = []
    for itm in particulars:
        if not isinstance(itm, dict):
            continue
        if itm.get("is_deleted") or itm.get("deleted_is"):
            statuses.append("deleted")
            continue

        req_qty = float(
            itm.get("requested_qty")
            if itm.get("requested_qty") is not None
            else (itm.get("qty") or itm.get("quantity") or 0)
        )
        del_qty = float(itm.get("deleted_qty") or 0)
        disp_qty = float(itm.get("dispatched_qty") or 0)
        sub_qty = float(itm.get("substituted_qty") or 0)
        trans_qty = float(itm.get("transferred_qty") or 0)

        effective_req = round(req_qty - del_qty, 3)
        disp_plus_sub = round(disp_qty + sub_qty, 3)

        if effective_req < 0 or effective_req < disp_plus_sub:
            raise ValueError(
                f"Item {itm.get('item_id')}: requested_qty ({req_qty}) - deleted_qty ({del_qty}) "
                f"cannot be less than dispatched_qty ({disp_qty}) + substituted_qty ({sub_qty})."
            )
        if effective_req < trans_qty:
            raise ValueError(
                f"Item {itm.get('item_id')}: requested_qty ({req_qty}) - deleted_qty ({del_qty}) "
                f"cannot be less than transferred_qty ({trans_qty})."
            )

        if effective_req == 0:
            itm["dispatch_status"] = "deleted"
        elif round(req_qty - trans_qty, 3) == 0 and del_qty == 0 and disp_qty == 0 and sub_qty == 0:
            itm["dispatch_status"] = "transferred"
        elif round(req_qty - sub_qty, 3) == 0 and del_qty == 0 and disp_qty == 0 and trans_qty == 0:
            itm["dispatch_status"] = "substituted"
        elif effective_req == disp_plus_sub:
            itm["dispatch_status"] = "dispatched"
        elif disp_plus_sub == 0 and trans_qty == 0:
            itm["dispatch_status"] = "pending"
        else:
            itm["dispatch_status"] = "partial"

        statuses.append(itm["dispatch_status"])

    if not statuses:
        return "Cancelled", False, "deleted", False

    all_deleted = all(s == "deleted" for s in statuses)
    if all_deleted:
        return "Cancelled", False, "deleted", False

    non_deleted = [s for s in statuses if s != "deleted"]
    all_resolved = all(s in ("dispatched", "substituted", "transferred") for s in non_deleted)
    all_pending = all(s == "pending" for s in non_deleted)

    if all_resolved:
        rollup_disp = "transferred" if all(s == "transferred" for s in non_deleted) else "dispatched"
        return "Billed", True, rollup_disp, True
    if all_pending:
        kept_status = "Pending" if str(current_wr_status).strip().lower() == "pending" else "Processing"
        return kept_status, False, "pending", True
    return "Processing", False, "partial", True


def apply_ward_request_dispatch_update(
    ward_request_id,
    *,
    bill_no="",
    items=None,
    ward_request_status="",
    changed_by="system",
    is_transfer_dispatch=False,
    transfer_id=None,
):
    """
    Reusable Python helper for updating hospital_wardrequest.
    Supports normal billing dispatch AND medicine substitution (`substitute_for`).
    Can be called directly from other backend views (e.g. pharmacy.py)
    or via the HTTP endpoint `update_ward_request_dispatch`.

    Returns (payload_dict, http_status_code).
    """
    if not ward_request_id:
        return {"success": False, "error": "ward_request_id or request_no is required"}, 400

    collection, wr_doc = _find_ward_request_doc(ward_request_id)

    if not wr_doc:
        return {"success": False, "error": "Ward request not found in hospital_wardrequest"}, 404

    current_status = str(wr_doc.get("ward_request_status") or "Pending").strip()
    if (
        current_status.lower() == "cancelled"
        or wr_doc.get("is_active") is False
    ):
        return {"success": False, "error": "Cannot update a cancelled ward request"}, 400

    now_dt = timezone.now()
    clean_bill_no = str(bill_no or "").strip()
    incoming_items = items or []
    requested_status = str(ward_request_status or "").strip()

    # Case 1: Convert to Billing (Pending -> Processing) without billed/substitute items
    if not incoming_items and not clean_bill_no:
        new_status = requested_status or "Processing"
        if current_status.lower() == "pending" or new_status.lower() == "processing":
            target_status = "Billed" if current_status.lower() == "billed" else "Processing"
            collection.update_one(
                {"_id": wr_doc["_id"]},
                {
                    "$set": {
                        "ward_request_status": target_status,
                        "lastmodified_by": changed_by,
                        "lastmodified_date": now_dt,
                    },
                    "$push": {
                        "history": {
                            "action": "convert_to_billing",
                            "ward_request_status": target_status,
                            "changed_by": changed_by,
                            "changed_at": now_dt,
                        }
                    },
                },
            )
        updated_doc = serialize_doc(collection.find_one({"_id": wr_doc["_id"]}))
        return {
            "success": True,
            "message": f"Ward request status updated to {updated_doc.get('ward_request_status')}",
            "data": updated_doc,
        }, 200

    # Case 2: Pharmacy Bill / Substitute saved
    particulars = _parse_ward_particulars(wr_doc.get("medicine_particulars"))
    billed_qty_map = {}
    substitute_entries = []

    for inc in incoming_items:
        if not isinstance(inc, dict):
            continue
        iid = inc.get("item_id")
        if iid in (None, ""):
            continue

        sub_for = inc.get("substitute_for")
        try:
            billed_val = float(
                inc.get("billed_qty")
                if inc.get("billed_qty") is not None
                else (
                    inc.get("dispatched_qty")
                    if inc.get("dispatched_qty") is not None
                    else 0.0
                )
            )
        except (ValueError, TypeError):
            billed_val = 0.0

        if sub_for not in (None, ""):
            try:
                sub_req_qty = float(
                    inc.get("requested_qty")
                    if inc.get("requested_qty") is not None
                    else (inc.get("qty") if inc.get("qty") is not None else billed_val)
                )
            except (ValueError, TypeError):
                sub_req_qty = billed_val
            if sub_req_qty > 0:
                substitute_entries.append({
                    "item_id": iid,
                    "substitute_for": sub_for,
                    "requested_qty": sub_req_qty,
                    "billed_qty": billed_val,
                })
        else:
            if billed_val <= 0 and inc.get("qty") is not None:
                try:
                    billed_val = float(inc.get("qty") or 0)
                except (ValueError, TypeError):
                    billed_val = 0.0
            if billed_val > 0:
                key = str(iid).strip()
                billed_qty_map[key] = billed_qty_map.get(key, 0.0) + billed_val

    orig_billed_qty_map = dict(billed_qty_map)

    # 2a. Apply normal billed_qty to existing items (distribute across lines capped by each line's remaining qty)
    for itm in particulars:
        if not isinstance(itm, dict) or itm.get("is_deleted") or itm.get("deleted_is"):
            continue
        iid_key = str(itm.get("item_id") or "").strip()
        avail_to_apply = billed_qty_map.get(iid_key, 0.0)
        bills_list = list(itm.get("pharmacy_bills") or [])
        if avail_to_apply > 0 and not (clean_bill_no and clean_bill_no in bills_list):
            line_req = float(
                itm.get("requested_qty")
                if itm.get("requested_qty") is not None
                else (itm.get("qty") or itm.get("quantity") or 0)
            )
            line_del = float(itm.get("deleted_qty") or 0)
            line_sub = float(itm.get("substituted_qty") or 0)
            prev_disp = float(itm.get("dispatched_qty") or 0)
            line_remaining = max(0.0, round(line_req - line_del - line_sub - prev_disp, 3))
            take = min(avail_to_apply, line_remaining)
            if take > 0:
                itm["dispatched_qty"] = round(prev_disp + take, 3)
                billed_qty_map[iid_key] = round(avail_to_apply - take, 3)
                if clean_bill_no and clean_bill_no not in bills_list:
                    bills_list.append(clean_bill_no)
                itm["pharmacy_bills"] = bills_list
            elif "pharmacy_bills" not in itm or itm.get("pharmacy_bills") is None:
                itm["pharmacy_bills"] = []
        elif "pharmacy_bills" not in itm or itm.get("pharmacy_bills") is None:
            itm["pharmacy_bills"] = []

    # 2b. Apply substitutions: increment original's substituted_qty & add/update SD1
    for sub in substitute_entries:
        orig_key = str(sub["substitute_for"]).strip()
        orig_item = next(
            (
                p for p in particulars
                if isinstance(p, dict)
                and str(p.get("item_id") or "").strip() == orig_key
                and not p.get("is_deleted")
            ),
            None,
        )
        if not orig_item:
            return {
                "success": False,
                "error": f"Original item {sub['substitute_for']} not found for substitute {sub['item_id']}",
            }, 400

        sub_key = str(sub["item_id"]).strip()
        existing_sub = next(
            (
                p for p in particulars
                if isinstance(p, dict)
                and str(p.get("item_id") or "").strip() == sub_key
                and str(p.get("substitute_for") or "").strip() == orig_key
                and not p.get("is_deleted")
            ),
            None,
        )
        if existing_sub:
            if sub["billed_qty"] > 0:
                existing_sub["dispatched_qty"] = round(
                    float(existing_sub.get("dispatched_qty") or 0) + sub["billed_qty"], 3
                )
                bills_list = list(existing_sub.get("pharmacy_bills") or [])
                if clean_bill_no and clean_bill_no not in bills_list:
                    bills_list.append(clean_bill_no)
                existing_sub["pharmacy_bills"] = bills_list
            # Prevent duplicate substitute mapping when clicked again with billed_qty <= 0
        else:
            prev_sub = float(orig_item.get("substituted_qty") or 0)
            orig_item["substituted_qty"] = round(prev_sub + sub["requested_qty"], 3)
            new_sub_item = {
                "item_id": sub["item_id"],
                "substitute_for": sub["substitute_for"],
                "requested_qty": round(sub["requested_qty"], 3),
                "dispatch_status": "pending",
                "dispatched_qty": round(sub["billed_qty"], 3) if sub["billed_qty"] > 0 else None,
                "substituted_qty": 0.0,
                "pharmacy_bills": [clean_bill_no] if (sub["billed_qty"] > 0 and clean_bill_no) else [],
                "deleted_qty": 0.0,
                "deleted_remarks": None,
                "deleted_by": None,
                "deleted_date": None,
                "transferred_to": None,
                "transferred_qty": 0.0,
                "dosage": orig_item.get("dosage", ""),
                "noOfDays": orig_item.get("noOfDays", ""),
                "remark": orig_item.get("remark", ""),
                "dose": orig_item.get("dose", ""),
                "doseUnit": orig_item.get("doseUnit", ""),
                "route": orig_item.get("route", ""),
            }
            particulars.append(new_sub_item)

    try:
        new_wr_status, new_is_dispatched, new_dispatch_status, new_is_active = (
            _recompute_item_and_request_status(particulars, current_wr_status="Processing")
        )
    except ValueError as ve:
        return {"success": False, "error": str(ve)}, 400

    collection.update_one(
        {"_id": wr_doc["_id"]},
        {
            "$set": {
                "medicine_particulars": particulars,
                "ward_request_status": new_wr_status,
                "is_dispatched": new_is_dispatched,
                "dispatch_status": new_dispatch_status,
                "is_active": new_is_active,
                "lastmodified_by": changed_by,
                "lastmodified_date": now_dt,
            },
            "$push": {
                "history": {
                    "action": "bill_dispatched" if not substitute_entries else "substituted_and_dispatched",
                    "bill_no": clean_bill_no,
                    "ward_request_status": new_wr_status,
                    "dispatch_status": new_dispatch_status,
                    "items": [
                        {"item_id": k, "dispatched_qty": v}
                        for k, v in orig_billed_qty_map.items()
                    ],
                    "substitutes": [
                        {
                            "item_id": s["item_id"],
                            "substitute_for": s["substitute_for"],
                            "requested_qty": s["requested_qty"],
                            "dispatched_qty": s["billed_qty"],
                        }
                        for s in substitute_entries
                    ],
                    "changed_by": changed_by,
                    "changed_at": now_dt,
                }
            },
        },
    )

    if is_transfer_dispatch or transfer_id:
        transfer_col = collection.database["hospital_wardrequest_transfer"]
        t_query = {"transfer_id": str(transfer_id)} if transfer_id else {
            "ward_request_id": wr_doc.get("ward_request_id"),
            "status": {"$in": ["Pending", "Processing"]},
        }
        t_doc = transfer_col.find_one(t_query)
        if t_doc:
            t_items = list(t_doc.get("items") or [])
            for ti in t_items:
                tk = str(ti.get("item_id") or "").strip()
                add_t_qty = orig_billed_qty_map.get(tk, 0.0)
                if add_t_qty > 0:
                    prev_t_disp = float(ti.get("dispatched_qty") or 0)
                    ti["dispatched_qty"] = round(prev_t_disp + add_t_qty, 3)
                    t_bills = list(ti.get("pharmacy_bills") or [])
                    if clean_bill_no and clean_bill_no not in t_bills:
                        t_bills.append(clean_bill_no)
                    ti["pharmacy_bills"] = t_bills
            all_done = all(
                float(ti.get("dispatched_qty") or 0) >= float(ti.get("transferred_qty") or 0)
                for ti in t_items
            ) if t_items else True
            any_done = any(float(ti.get("dispatched_qty") or 0) > 0 for ti in t_items)
            new_t_status = "Completed" if all_done else ("Processing" if any_done else "Pending")
            transfer_col.update_one(
                {"_id": t_doc["_id"]},
                {
                    "$set": {
                        "items": t_items,
                        "status": new_t_status,
                        "lastmodified_by": changed_by,
                        "lastmodified_date": now_dt,
                    }
                },
            )

    updated_doc = serialize_doc(collection.find_one({"_id": wr_doc["_id"]}))
    return {
        "success": True,
        "message": f"Ward request updated ({new_wr_status} / {new_dispatch_status})",
        "data": updated_doc,
    }, 200


@api_view(["POST", "PATCH"])
@permission_classes([HasRoleAndDataPermission])
def update_ward_request_dispatch(request):
    """
    HTTP Update API for hospital_wardrequest (`update_ward_request_dispatch/`).
    Delegates to `apply_ward_request_dispatch_update`.
    """
    try:
        data = request.data if isinstance(getattr(request, "data", None), dict) else {}
        req_id = (
            data.get("ward_request_id")
            or data.get("id")
            or data.get("_id")
            or data.get("record_id")
            or data.get("request_no")
        )
        changed_by = str(
            data.get("auth-user-id")
            or getattr(request.user, "username", None)
            or "system"
        )
        payload, status_code = apply_ward_request_dispatch_update(
            req_id,
            bill_no=data.get("bill_no") or data.get("billNo") or "",
            items=data.get("items") or data.get("medicine_particulars") or [],
            ward_request_status=data.get("ward_request_status") or data.get("status") or "",
            changed_by=changed_by,
        )
        return Response(payload, status=status_code)

    except Exception as e:
        print(traceback.format_exc())
        return Response({"success": False, "error": str(e)}, status=500)


def apply_ward_request_item_delete(
    ward_request_id,
    *,
    items=None,
    deleted_remarks="",
    deleted_by="system",
    transfer_id=None,
):
    """
    Reusable Python helper for partial or full item deletion in `hospital_wardrequest`.
    Updates `deleted_qty`, `deleted_remarks`, `deleted_by`, `deleted_date`,
    recomputes `dispatch_status` and request-level rollup, and appends to `history`.

    Returns (payload_dict, http_status_code).
    """
    if not ward_request_id:
        return {"success": False, "error": "ward_request_id or request_no is required"}, 400

    incoming_items = items or []
    if not incoming_items:
        return {"success": False, "error": "items list is required"}, 400

    collection, wr_doc = _find_ward_request_doc(ward_request_id)
    if not wr_doc:
        return {"success": False, "error": "Ward request not found in hospital_wardrequest"}, 404

    current_status = str(wr_doc.get("ward_request_status") or "Pending").strip()
    if current_status.lower() == "cancelled" or wr_doc.get("is_active") is False:
        return {"success": False, "error": "Cannot delete items on a cancelled ward request"}, 400

    now_dt = timezone.now()

    # Enforce 48-hour delete lock from ward request creation/request time
    req_dt = wr_doc.get("ward_request_date") or wr_doc.get("created_date")
    if isinstance(req_dt, datetime):
        if req_dt.tzinfo is None:
            req_dt = req_dt.replace(tzinfo=timezone.utc)
        elapsed_hours = (now_dt - req_dt).total_seconds() / 3600.0
        if elapsed_hours < 48.0:
            rem_hours = round(max(0.1, 48.0 - elapsed_hours), 1)
            return {
                "success": False,
                "locked": True,
                "remaining_hours": rem_hours,
                "error": f"Delete is locked for 48 hours from request time ({rem_hours}h remaining). Please use Substitute instead.",
            }, 400

    particulars = _parse_ward_particulars(wr_doc.get("medicine_particulars"))
    deleted_audit = []

    transfer_col = collection.database["hospital_wardrequest_transfer"] if transfer_id else None
    transfer_doc = transfer_col.find_one({"transfer_id": str(transfer_id).strip()}) if transfer_col is not None else None
    if transfer_id and not transfer_doc:
        return {"success": False, "error": f"Transfer {transfer_id} not found"}, 404
    transfer_items = list(transfer_doc.get("items") or []) if transfer_doc else []

    for inc in incoming_items:
        if not isinstance(inc, dict):
            continue
        iid = inc.get("item_id")
        if iid in (None, ""):
            continue
        iid_key = str(iid).strip()
        sub_for = inc.get("substitute_for")
        item_remarks = str(inc.get("deleted_remarks") or deleted_remarks or "").strip()
        if not item_remarks:
            return {"success": False, "error": "Reason for delete (deleted_remarks) is required"}, 400

        target_item = next(
            (
                p for p in particulars
                if isinstance(p, dict)
                and str(p.get("item_id") or "").strip() == iid_key
                and (sub_for in (None, "") or str(p.get("substitute_for") or "").strip() == str(sub_for).strip())
            ),
            None,
        )
        if not target_item:
            return {"success": False, "error": f"Item {iid} not found in ward request"}, 404

        req_qty = float(
            target_item.get("requested_qty")
            if target_item.get("requested_qty") is not None
            else (target_item.get("qty") or target_item.get("quantity") or 0)
        )
        prev_del = float(target_item.get("deleted_qty") or 0)
        disp_qty = float(target_item.get("dispatched_qty") or 0)
        sub_qty = float(target_item.get("substituted_qty") or 0)
        trans_qty = float(target_item.get("transferred_qty") or 0)
        if transfer_doc:
            tr_match = next(
                (
                    ti for ti in transfer_items
                    if isinstance(ti, dict)
                    and str(ti.get("item_id") or "").strip() == iid_key
                    and (sub_for in (None, "") or str(ti.get("substitute_for") or "").strip() == str(sub_for).strip())
                ),
                None,
            )
            if not tr_match:
                return {"success": False, "error": f"Item {iid} not found in transfer {transfer_id}"}, 404
            tr_req = float(tr_match.get("transferred_qty") or tr_match.get("requested_qty") or tr_match.get("qty") or 0)
            tr_prev_del = float(tr_match.get("deleted_qty") or 0)
            tr_disp = float(tr_match.get("dispatched_qty") or 0)
            tr_sub = float(tr_match.get("substituted_qty") or 0)
            remaining_pending = max(0.0, round(tr_req - tr_prev_del - tr_disp - tr_sub, 3))
        else:
            remaining_pending = max(0.0, round(req_qty - prev_del - disp_qty - sub_qty - trans_qty, 3))

        if inc.get("deleted_qty") is not None:
            try:
                add_del = float(inc.get("deleted_qty"))
            except (ValueError, TypeError):
                return {"success": False, "error": f"Invalid deleted_qty for item {iid}"}, 400
        else:
            add_del = remaining_pending

        if add_del <= 0:
            return {"success": False, "error": f"No pending quantity left to delete for item {iid}"}, 400

        if transfer_doc:
            if add_del > remaining_pending + 1e-6:
                return {"success": False, "error": f"Delete qty ({add_del}) exceeds transferred pending qty ({remaining_pending})"}, 400
            target_item["transferred_qty"] = max(0.0, round(trans_qty - add_del, 3))
            tr_match["deleted_qty"] = round(tr_prev_del + add_del, 3)
            tr_match["deleted_remarks"] = item_remarks
            tr_match["deleted_by"] = deleted_by
            tr_match["deleted_date"] = now_dt
            if tr_match["deleted_qty"] + tr_disp + tr_sub >= tr_req:
                tr_match["dispatch_status"] = "deleted"

        target_item["deleted_qty"] = round(prev_del + add_del, 3)
        target_item["deleted_remarks"] = item_remarks
        target_item["deleted_by"] = deleted_by
        target_item["deleted_date"] = now_dt
        deleted_audit.append({
            "item_id": iid,
            "deleted_qty": add_del,
            "deleted_remarks": target_item["deleted_remarks"],
        })

    try:
        new_wr_status, new_is_dispatched, new_dispatch_status, new_is_active = (
            _recompute_item_and_request_status(particulars, current_wr_status=current_status)
        )
    except ValueError as ve:
        return {"success": False, "error": str(ve)}, 400

    collection.update_one(
        {"_id": wr_doc["_id"]},
        {
            "$set": {
                "medicine_particulars": particulars,
                "ward_request_status": new_wr_status,
                "is_dispatched": new_is_dispatched,
                "dispatch_status": new_dispatch_status,
                "is_active": new_is_active,
                "lastmodified_by": deleted_by,
                "lastmodified_date": now_dt,
            },
            "$push": {
                "history": {
                    "action": "item_deleted",
                    "ward_request_status": new_wr_status,
                    "dispatch_status": new_dispatch_status,
                    "items": deleted_audit,
                    "changed_by": deleted_by,
                    "changed_at": now_dt,
                }
            },
        },
    )

    if transfer_doc:
        any_tr_pending = any(
            round(
                float(ti.get("transferred_qty") or ti.get("requested_qty") or ti.get("qty") or 0)
                - float(ti.get("deleted_qty") or 0)
                - float(ti.get("dispatched_qty") or 0)
                - float(ti.get("substituted_qty") or 0),
                3,
            ) > 0
            for ti in transfer_items
            if isinstance(ti, dict)
        )
        transfer_col.update_one(
            {"_id": transfer_doc["_id"]},
            {
                "$set": {
                    "items": transfer_items,
                    "status": "Pending" if any_tr_pending else "Completed",
                    "lastmodified_by": deleted_by,
                    "lastmodified_date": now_dt,
                }
            },
        )

    updated_doc = serialize_doc(collection.find_one({"_id": wr_doc["_id"]}))
    return {
        "success": True,
        "message": f"Ward request items deleted ({new_wr_status} / {new_dispatch_status})",
        "data": updated_doc,
    }, 200


@api_view(["POST", "PATCH"])
@permission_classes([HasRoleAndDataPermission])
def delete_ward_request_item(request):
    """
    HTTP Delete API for hospital_wardrequest items (`delete_ward_request_item/`).
    Delegates to `apply_ward_request_item_delete`.
    """
    try:
        data = request.data if isinstance(getattr(request, "data", None), dict) else {}
        req_id = (
            data.get("ward_request_id")
            or data.get("id")
            or data.get("_id")
            or data.get("record_id")
            or data.get("request_no")
        )
        deleted_by = str(
            data.get("deleted_by")
            or data.get("auth-user-id")
            or getattr(request.user, "username", None)
            or "system"
        )
        items = data.get("items") or (
            [{"item_id": data.get("item_id"), "deleted_qty": data.get("deleted_qty"), "deleted_remarks": data.get("deleted_remarks")}]
            if data.get("item_id") is not None else []
        )
        payload, status_code = apply_ward_request_item_delete(
            req_id,
            items=items,
            deleted_remarks=data.get("deleted_remarks") or data.get("reason") or "",
            deleted_by=deleted_by,
            transfer_id=data.get("transfer_id"),
        )
        return Response(payload, status=status_code)

    except Exception as e:
        print(traceback.format_exc())
        return Response({"success": False, "error": str(e)}, status=500)


def apply_ward_request_transfer(
    ward_request_id,
    *,
    transferred_to=None,
    items=None,
    transferred_by="system",
):
    """
    Transfers pending consumable item quantities from the source `hospital_wardrequest`
    to `transferred_to` outlet using a link record in `hospital_wardrequest_transfer`:
      1) Auto-resolves `transferred_to` if omitted (OLET001 <-> OLET002 or other active outlet).
      2) Validates that transferred items are consumables and within remaining pending qty.
      3) Updates source item `transferred_to` and `transferred_qty` on `hospital_wardrequest`.
      4) Inserts a link document in `hospital_wardrequest_transfer` (no duplicate ward request).
      5) Recomputes source status and records `"outlet_transferred"` in `history`.
    Returns (payload_dict, http_status_code).
    """
    if not ward_request_id:
        return {"success": False, "error": "ward_request_id or request_no is required"}, 400

    incoming_items = items or []
    if not incoming_items:
        return {"success": False, "error": "items list is required"}, 400

    collection, wr_doc = _find_ward_request_doc(ward_request_id)
    if not wr_doc:
        return {"success": False, "error": "Ward request not found in hospital_wardrequest"}, 404

    current_status = str(wr_doc.get("ward_request_status") or "Pending").strip()
    if current_status.lower() == "cancelled" or wr_doc.get("is_active") is False:
        return {"success": False, "error": "Cannot transfer items on a cancelled ward request"}, 400

    source_outlet = str(wr_doc.get("outlet_code") or "").strip()
    target_outlet = str(transferred_to or "").strip()
    if not target_outlet:
        if source_outlet.upper() == "OLET001":
            target_outlet = "OLET002"
        elif source_outlet.upper() == "OLET002":
            target_outlet = "OLET001"
        else:
            other_outlet = collection.database["hospital_outlet"].find_one(
                {"outlet_code": {"$ne": source_outlet}, "is_active": True},
                {"outlet_code": 1},
            )
            if other_outlet and other_outlet.get("outlet_code"):
                target_outlet = str(other_outlet["outlet_code"]).strip()

    if not target_outlet:
        return {"success": False, "error": "transferred_to outlet_code could not be resolved"}, 400

    if source_outlet and target_outlet.upper() == source_outlet.upper():
        return {"success": False, "error": "transferred_to must be different from current outlet_code"}, 400

    now_dt = timezone.now()
    particulars = _parse_ward_particulars(wr_doc.get("medicine_particulars"))

    # Lookup item master to verify consumable status
    item_ids_for_lookup = []
    for inc in incoming_items:
        if isinstance(inc, dict) and inc.get("item_id") not in (None, ""):
            raw_id = inc.get("item_id")
            item_ids_for_lookup.append(raw_id)
            try:
                item_ids_for_lookup.append(int(raw_id))
            except (ValueError, TypeError):
                pass
    item_master_map = {}
    if item_ids_for_lookup:
        for im in collection.database["hospital_pharmacyitem"].find(
            {"item_id": {"$in": item_ids_for_lookup}},
            {"item_id": 1, "item_name": 1, "is_consumable_items": 1},
        ):
            item_master_map[str(im.get("item_id"))] = im

    transfer_items = []
    transfer_audit = []

    for inc in incoming_items:
        if not isinstance(inc, dict):
            continue
        iid = inc.get("item_id")
        if iid in (None, ""):
            continue
        iid_key = str(iid).strip()
        sub_for = inc.get("substitute_for")

        target_item = next(
            (
                p for p in particulars
                if isinstance(p, dict)
                and str(p.get("item_id") or "").strip() == iid_key
                and (sub_for in (None, "") or str(p.get("substitute_for") or "").strip() == str(sub_for).strip())
            ),
            None,
        )
        if not target_item:
            return {"success": False, "error": f"Item {iid} not found in ward request"}, 404

        im_doc = item_master_map.get(iid_key, {})
        is_consumable = bool(
            im_doc.get("is_consumable_items")
            or target_item.get("is_consumable_items")
            or target_item.get("is_consumable")
        )
        if not is_consumable:
            item_label = im_doc.get("item_name") or target_item.get("item_name") or iid
            return {
                "success": False,
                "error": f"Only consumable items can be transferred between outlets ({item_label} is not a consumable)",
            }, 400

        req_qty = float(
            target_item.get("requested_qty")
            if target_item.get("requested_qty") is not None
            else (target_item.get("qty") or target_item.get("quantity") or 0)
        )
        del_qty = float(target_item.get("deleted_qty") or 0)
        disp_qty = float(target_item.get("dispatched_qty") or 0)
        sub_qty = float(target_item.get("substituted_qty") or 0)
        prev_trans = float(target_item.get("transferred_qty") or 0)
        remaining_pending = max(0.0, round(req_qty - del_qty - disp_qty - sub_qty - prev_trans, 3))

        if inc.get("transferred_qty") is not None:
            try:
                add_trans = float(inc.get("transferred_qty"))
            except (ValueError, TypeError):
                return {"success": False, "error": f"Invalid transferred_qty for item {iid}"}, 400
        else:
            add_trans = remaining_pending

        if add_trans <= 0:
            return {"success": False, "error": f"No pending quantity left to transfer for item {iid}"}, 400
        if add_trans > remaining_pending:
            return {
                "success": False,
                "error": f"Item {iid}: transferred_qty ({add_trans}) exceeds remaining pending ({remaining_pending})",
            }, 400

        target_item["transferred_to"] = target_outlet
        target_item["transferred_qty"] = round(prev_trans + add_trans, 3)

        transfer_items.append({
            "item_id": target_item.get("item_id"),
            "transferred_qty": round(add_trans, 3),
            "dispatched_qty": 0.0,
            "pharmacy_bills": [],
        })
        transfer_audit.append({
            "item_id": iid,
            "transferred_qty": add_trans,
            "transferred_to": target_outlet,
        })

    if not transfer_items:
        return {"success": False, "error": "No valid consumable items to transfer"}, 400

    try:
        new_wr_status, new_is_dispatched, new_dispatch_status, new_is_active = (
            _recompute_item_and_request_status(particulars, current_wr_status=current_status)
        )
    except ValueError as ve:
        return {"success": False, "error": str(ve)}, 400

    target_bill_type = wr_doc.get("bill_type")
    try:
        bt_col = collection.database["hospital_billtype"]
        bt_q = {
            "outlet_code": target_outlet,
            "hospital_code": wr_doc.get("hospital_code"),
            "branch_code": wr_doc.get("branch_code"),
            "is_active": True,
        }
        bt_doc = bt_col.find_one({**bt_q, "ward_request": True}, {"bill_type": 1}) or bt_col.find_one(bt_q, {"bill_type": 1})
        if bt_doc and bt_doc.get("bill_type") is not None:
            target_bill_type = bt_doc.get("bill_type")
    except Exception:
        pass

    transfer_id = f"TRF-{wr_doc.get('ward_request_id')}-{int(now_dt.timestamp() * 1000)}"
    transfer_col = collection.database["hospital_wardrequest_transfer"]
    transfer_doc = {
        "transfer_id": transfer_id,
        "ward_request_id": wr_doc.get("ward_request_id"),
        "request_no": wr_doc.get("request_no"),
        "source_outlet": source_outlet,
        "transferred_to": target_outlet,
        "bill_type": target_bill_type,
        "branch_code": wr_doc.get("branch_code"),
        "hospital_code": wr_doc.get("hospital_code"),
        "uhid": wr_doc.get("uhid"),
        "inpatient_number": wr_doc.get("inpatient_number"),
        "patientname": wr_doc.get("patientname"),
        "status": "Pending",
        "items": transfer_items,
        "transferred_by": transferred_by,
        "transferred_date": now_dt,
        "lastmodified_by": transferred_by,
        "lastmodified_date": now_dt,
    }
    transfer_col.insert_one(transfer_doc)

    collection.update_one(
        {"_id": wr_doc["_id"]},
        {
            "$set": {
                "medicine_particulars": particulars,
                "ward_request_status": new_wr_status,
                "is_dispatched": new_is_dispatched,
                "dispatch_status": new_dispatch_status,
                "is_active": new_is_active,
                "lastmodified_by": transferred_by,
                "lastmodified_date": now_dt,
            },
            "$push": {
                "history": {
                    "action": "outlet_transferred",
                    "transferred_to": target_outlet,
                    "transfer_id": transfer_id,
                    "items": transfer_audit,
                    "changed_by": transferred_by,
                    "changed_at": now_dt,
                }
            },
        },
    )

    updated_doc = serialize_doc(collection.find_one({"_id": wr_doc["_id"]}))
    saved_transfer = serialize_doc(transfer_col.find_one({"transfer_id": transfer_id}))
    return {
        "success": True,
        "message": f"Transferred to {target_outlet} (Transfer ID: {transfer_id})",
        "data": updated_doc,
        "transfer": saved_transfer,
        "transferred_to": target_outlet,
    }, 200


@api_view(["POST", "PATCH"])
@permission_classes([HasRoleAndDataPermission])
def transfer_ward_request_items(request):
    """
    HTTP Outlet Transfer API for hospital_wardrequest (`transfer_ward_request_items/`).
    Delegates to `apply_ward_request_transfer`.
    """
    try:
        data = request.data if isinstance(getattr(request, "data", None), dict) else {}
        req_id = (
            data.get("ward_request_id")
            or data.get("id")
            or data.get("_id")
            or data.get("record_id")
            or data.get("request_no")
        )
        transferred_by = str(
            data.get("transferred_by")
            or data.get("auth-user-id")
            or getattr(request.user, "username", None)
            or "system"
        )
        items = data.get("items") or (
            [{"item_id": data.get("item_id"), "transferred_qty": data.get("transferred_qty")}]
            if data.get("item_id") is not None else []
        )
        payload, status_code = apply_ward_request_transfer(
            req_id,
            transferred_to=data.get("transferred_to") or data.get("target_outlet") or "",
            items=items,
            transferred_by=transferred_by,
        )
        return Response(payload, status=status_code)

    except Exception as e:
        print(traceback.format_exc())
        return Response({"success": False, "error": str(e)}, status=500)


@api_view(["GET"])
# @permission_classes([HasRoleAndDataPermission])
def get_radiology_ward_requests(request):
    try:
        params = getattr(request, "query_params", None) if hasattr(request, "query_params") else getattr(request, "GET", {})
        uhid = params.get("uhid")
        ip_number = params.get("ipNumber") or params.get("ip_number")

        if not uhid and not ip_number:
            return Response({"success": False, "error": "UHID or ipNumber is required"}, status=400)

        query = {
            "is_ward_request": True,
            "ward_request_type": "RADIOLOGY"
        }

        if uhid:
            query["uhid"] = uhid

        if ip_number:
            query["ipNumber"] = ip_number

        # 1. Fetch from hospital_investbilling
        inv_coll = mongo_db["hospital_investbilling"]
        inv_query = dict(query)
        inv_query["is_active"] = True
        inv_requests = list(inv_coll.find(inv_query).sort("created_date", -1))

        # Track all estimate numbers that have already been converted to an investigation bill
        converted_est_numbers = set()
        for inv in inv_requests:
            est_num = inv.get("fromEstBillNo") or inv.get("EstBillNo")
            if est_num:
                converted_est_numbers.add(str(est_num).strip())

        # 2. Fetch from hospital_estimatebilling (for Pay Patients)
        est_coll = mongo_db["hospital_estimatebilling"]
        est_query = dict(query)
        est_query["is_active"] = True
        est_requests = list(est_coll.find(est_query).sort("created_date", -1))

        requests_data = []
        for r in inv_requests:
            requests_data.append(r)

        for r in est_requests:
            est_no = str(r.get("EstBillNo") or "").strip()
            conv_bill = str(r.get("converted_to_invest_bill") or "").strip()
            if est_no and est_no in converted_est_numbers:
                continue
            if conv_bill and any(str(inv.get("investBillNo", "")).strip() == conv_bill for inv in inv_requests):
                continue
            requests_data.append(r)

        import pytz
        ist = pytz.timezone("Asia/Kolkata")

        def get_req_dt(d):
            dt = d.get("EstBillDate") or d.get("created_date") or d.get("investBillDate")
            if dt and hasattr(dt, "tzinfo") and dt.tzinfo:
                dt = dt.replace(tzinfo=None)
            return dt or datetime.min

        requests_data.sort(key=get_req_dt, reverse=True)

        # Build doctor mapping (employeeId -> employeeName)
        doc_map = {}
        try:
            from pymongo import MongoClient
            import os
            g_client = MongoClient(os.getenv("GLOBAL_DB_HOST", "mongodb://localhost:27017"))
            for d in g_client["Global"]["backend_diagnostics_profile"].find({}, {"employeeId": 1, "employeeName": 1}):
                if d.get("employeeId") and d.get("employeeName"):
                    doc_map[str(d["employeeId"]).strip()] = str(d["employeeName"]).strip()
        except Exception:
            pass

        formatted_data = []

        for doc in requests_data:
            import json

            # Parse 'item' field back to list
            item_data = doc.get("item", "[]")
            if isinstance(item_data, str):
                try:
                    items = json.loads(item_data)
                except json.JSONDecodeError:
                    items = []
            else:
                items = item_data or []

            tests = []
            for itm in items:
                it_st = itm.get("status") or doc.get("status") or "Result Pending"
                if it_st == "Cancelled":
                    continue

                tests.append({
                    "test_id": itm.get("test_id", ""),
                    "name": itm.get("itemName", ""),
                    "billTypeNo": itm.get("billTypeNo", ""),
                    "nabh_code": itm.get("nabh_code", ""),
                    "price": itm.get("price", 0),
                    "quantity": itm.get("quantity", 1),
                    "status": it_st
                })

            created_dt = doc.get("EstBillDate") or doc.get("created_date") or doc.get("investBillDate")
            req_date = ""
            req_time = ""
            if created_dt and hasattr(created_dt, "strftime"):
                try:
                    if hasattr(created_dt, "tzinfo") and created_dt.tzinfo is not None:
                        ist_dt = created_dt.astimezone(ist)
                    else:
                        ist_dt = pytz.utc.localize(created_dt).astimezone(ist)
                    req_date = ist_dt.strftime("%d/%m/%Y")
                    req_time = ist_dt.strftime("%I:%M %p")
                except Exception:
                    req_date = created_dt.strftime("%d/%m/%Y")
                    req_time = created_dt.strftime("%I:%M %p")

            # Determine bill number and source:
            invest_bill_no = doc.get("investBillNo")
            est_bill_no = doc.get("EstBillNo") or doc.get("fromEstBillNo")

            if invest_bill_no:
                bill_no = str(invest_bill_no)
                bill_source = "Invest Billing"
            elif est_bill_no:
                bill_no = str(est_bill_no)
                bill_source = "Estimate"
            else:
                bill_no = ""
                bill_source = ""

            doc_status = doc.get("status") or "Result Pending"
            if doc.get("converted_to_invest_bill") or doc.get("billing_status") == "Billed":
                doc_status = "Billed"

            formatted_doc = {
                "id": str(doc.get("_id")),
                "status": doc_status,
                "cancelReason": doc.get("cancel_reason", ""),
                "reqDate": req_date,
                "reqTime": req_time,
                "userName": doc.get("created_by", ""),
                "billNo": bill_no,
                "billSource": bill_source,
                "investBillNo": str(invest_bill_no or ""),
                "estBillNo": str(est_bill_no or ""),
                "billType": (items[0].get("billTypeNo") if items and isinstance(items[0], dict) else "") or doc.get("billTypeName", "") or doc.get("billTypeNo", "") or str(doc.get("bill_type", "")),
                "billTypeNo": doc.get("billTypeNo", ""),
                "wardName": doc.get("wardName", ""),
                "roomNo": doc.get("roomNo") or doc.get("wardName", ""),
                "doctorName": doc_map.get(str(doc.get("doctor") or "").strip(), doc.get("doctorName") or doc.get("doctor", "")),
                "doctor": str(doc.get("doctor") or "").strip(),
                "tests": tests,
                "total_amount": doc.get("total_amount", doc.get("total", 0))
            }

            formatted_data.append(formatted_doc)

        return Response({
            "success": True,
            "data": serialize_doc(formatted_data)
        })

    except Exception as e:
        print(traceback.format_exc())
        return Response({"success": False, "error": str(e)}, status=500)

@api_view(["POST"])
@permission_classes([HasRoleAndDataPermission])
def save_radiology_ward_request(request):
    lock_key = None
    try:
        import json
        from pymongo import ReturnDocument
        data = request.data

        current_user = data.get("auth-user-id", "system")
        branch_code = data.get("auth-branch-code", "system")
        outlet_code = (
            request.data.get("auth-outlet-code") or
            request.headers.get("Outlet-Code") or "system"
        )
        hospital_code = data.get("auth-hospital-code", "system")

        uhid = str(data.get("uhid") or "").strip()
        ip_number = str(data.get("ipNumber") or data.get("ip_number") or "").strip()
        client_request_id = data.get("client_request_id") or ""
        force_duplicate = bool(data.get("force_duplicate", False))

        # Lookup Admission & Patient
        adm_doc = None
        if ip_number:
            adm_doc = mongo_db["hospital_admission"].find_one({"ipNumber": ip_number, "is_admitted": True, "is_cancelled": {"$ne": True}})
            if not adm_doc:
                adm_doc = mongo_db["hospital_admission"].find_one({"ipNumber": ip_number})
        if not adm_doc and uhid:
            adm_doc = mongo_db["hospital_admission"].find_one({"uhid": uhid, "is_admitted": True, "is_cancelled": {"$ne": True}})
            if not adm_doc:
                adm_doc = mongo_db["hospital_admission"].find_one({"uhid": uhid})

        pt_doc = None
        if uhid:
            pt_doc = mongo_db["hospital_patient"].find_one({"uhid": uhid})

        # Resolve Doctor ID (employeeId) using shared connection
        doctor_id = _resolve_doctor_employee_id(data.get("doctor") or "")

        # Resolve Room No
        raw_r = str(data.get("roomNo") or data.get("room_no") or "").strip()
        if raw_r in ["", "-", "None", "null"]:
            raw_r = str(data.get("wardName") or data.get("ward_name") or "").strip()
        if raw_r in ["-", "None", "null"]:
            raw_r = ""
        room_no = raw_r

        if not room_no and adm_doc:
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
            if not room_no:
                room_no = str(adm_doc.get("roomNo") or adm_doc.get("room_no") or adm_doc.get("ward_name") or adm_doc.get("wardName") or "").strip()
        if room_no in ["-", "None", "null"]:
            room_no = ""

        # Enforce floor-level restriction for Radiology Investigation Requests
        floor_err = _validate_staff_floor_for_investigation(request, adm_doc, room_no)
        if floor_err is not None:
            return floor_err

        # Resolve Age & Age Type
        age = str(data.get("age") or "").strip()
        age_type = str(data.get("age_type") or "Y").strip()
        if not age:
            if pt_doc and pt_doc.get("age"):
                age = str(pt_doc.get("age"))
                age_type = str(pt_doc.get("age_type") or "Y")
            elif adm_doc and adm_doc.get("age"):
                age = str(adm_doc.get("age"))
                age_type = str(adm_doc.get("age_type") or "Y")

        # Resolve bill_type (int) and billTypeNo (str)
        raw_bt = data.get("bill_type")
        bill_type_no = str(data.get("billTypeNo") or "CT01").strip()
        try:
            bill_type_val = int(raw_bt) if raw_bt is not None else 85
        except (ValueError, TypeError):
            bill_type_val = raw_bt or 85

        # Robust Item Fetching
        raw_tests = data.get("item") or data.get("selectedTests") or data.get("items") or []
        if isinstance(raw_tests, str):
            try:
                raw_tests = json.loads(raw_tests)
            except Exception:
                raw_tests = []
        if not isinstance(raw_tests, list):
            raw_tests = []

        # Idempotency & Duplicate Prevention Guard (before allocating bill numbers)
        item_signature = canonical_item_signature(raw_tests)
        proceed, early_resp, lock_key = acquire_ward_request_guard(
            mongo_db,
            req_type="RADIOLOGY",
            client_request_id=client_request_id,
            uhid=uhid,
            ip_number=ip_number,
            bill_type_no=bill_type_no,
            signature=item_signature,
            force_duplicate=force_duplicate,
            auto_suppress_seconds=60,
            check_same_day_warning=True,
            collection_specs=[
                {
                    "collection": "hospital_estimatebilling",
                    "items_field": "item",
                    "date_field": "created_date",
                    "bill_fields": ("EstBillNo",),
                    "extra_query": {"is_ward_request": True, "ward_request_type": "RADIOLOGY"},
                    "build_suppressed_payload": lambda cand, bill_val, bill_id: {
                        "success": True,
                        "message": f"Radiology Ward Request already recorded (Est #{bill_val})",
                        "data": {
                            "id": bill_id,
                            "EstBillNo": bill_val,
                            "investBillNo": bill_val,
                            "billSource": "Estimate",
                        },
                    },
                },
                {
                    "collection": "hospital_investbilling",
                    "items_field": "item",
                    "date_field": "created_date",
                    "bill_fields": ("investBillNo",),
                    "extra_query": {"is_ward_request": True, "ward_request_type": "RADIOLOGY"},
                    "build_suppressed_payload": lambda cand, bill_val, bill_id: {
                        "success": True,
                        "message": f"Radiology Ward Request already recorded (Bill #{bill_val})",
                        "data": {
                            "id": bill_id,
                            "investBillNo": bill_val,
                            "billSource": "Invest Billing",
                        },
                    },
                },
            ],
        )
        if not proceed:
            return early_resp

        enriched_tests = []
        total_price = 0
        for t in raw_tests:
            if not isinstance(t, dict):
                continue
            item_btn = str(t.get("billTypeNo") or bill_type_no or "CT01").strip()
            t_id_raw = str(t.get("test_id") or t.get("item_id") or "").strip()
            item_nabh = str(t.get("nabh_code") or "").strip()

            p_val = float(t.get("price", 0) or 0)
            total_price += p_val

            t_id_final = int(t_id_raw) if t_id_raw.isdigit() else (t.get("test_id") or t.get("item_id") or "")
            enriched_tests.append({
                "itemName": str(t.get("itemName") or t.get("name") or "").strip(),
                "price": str(t.get("price", "0")),
                "quantity": int(t.get("quantity") or 1),
                "billTypeNo": item_btn,
                "nabh_code": item_nabh,
                "test_id": t_id_final,
                "status": "Result Pending"
            })

        total_float = float(total_price)
        total_int = int(total_float) if total_float.is_integer() else round(total_float, 2)

        # Check customer type: Insurance vs Pay Patient
        customer_type_val = str(
            data.get("customer_type") or
            (adm_doc and adm_doc.get("customer_type")) or
            (pt_doc and pt_doc.get("customer_type")) or
            ""
        ).strip().upper()
        is_insurance = (customer_type_val == "INSURANCE")

        ist = pytz.timezone("Asia/Kolkata")
        now_ist = datetime.now(ist)

        if not is_insurance:
            # PAY PATIENT -> Save to hospital_estimatebilling with atomic sequential EstBillNo
            est_bill_no = get_next_est_bill_no(db_instance=mongo_db)

            salutation = ""
            first_name = ""
            last_name = ""
            gender = ""
            if pt_doc:
                salutation = pt_doc.get("salutation") or ""
                first_name = pt_doc.get("firstName") or pt_doc.get("patient_name") or ""
                last_name = pt_doc.get("lastName") or ""
                gender = pt_doc.get("gender") or ""
            elif adm_doc:
                salutation = adm_doc.get("salutation") or ""
                first_name = adm_doc.get("firstName") or adm_doc.get("patient_name") or ""
                last_name = adm_doc.get("lastName") or ""
                gender = adm_doc.get("gender") or ""

            request_doc = {
                "EstBillNo": est_bill_no,
                "EstBillDate": now_ist,
                "uhid": uhid,
                "ipNumber": ip_number,
                "salutation": salutation,
                "firstName": first_name,
                "lastName": last_name,
                "gender": gender,
                "age": age,
                "age_type": age_type,
                "roomNo": room_no,
                "bill_type": str(bill_type_val),
                "billTypeNo": bill_type_no,
                "doctor": doctor_id,
                "referredBy": doctor_id,
                "item": enriched_tests,
                "total": total_int,
                "discountPercent": 0,
                "discount": 0,
                "discountRemarks": "",
                "finalPrice": total_int,
                "paymentMethod": "Credit",
                "paymentStatus": "Pending",
                "is_emergency": bool(data.get("is_emergency", False)),
                "is_active": True,
                "is_ward_request": True,
                "ward_request_type": "RADIOLOGY",
                "status": "Result Pending",
                "customer_type": customer_type_val or "GENERAL",
                "created_by": str(current_user),
                "branch_code": str(branch_code),
                "outlet_code": str(outlet_code),
                "hospital_code": str(hospital_code),
                "created_date": now_ist,
                "lastmodified_by": None,
                "lastmodified_date": now_ist,
            }

            collection = mongo_db["hospital_estimatebilling"]
            result = collection.insert_one(request_doc)

            response_payload = {
                "success": True,
                "message": "Radiology Ward Request saved successfully to Estimate Billing",
                "data": {
                    "id": str(result.inserted_id),
                    "EstBillNo": est_bill_no,
                    "investBillNo": est_bill_no,
                    "billSource": "Estimate"
                }
            }
            complete_ward_request_guard(mongo_db, lock_key, response_payload)
            return Response(response_payload)
        else:
            # INSURANCE PATIENT -> Save to hospital_investbilling
            today = datetime.now()
            if today.month < 4:
                financial_year = f"{(today.year - 1) % 100:02d}{today.year % 100:02d}"
            else:
                financial_year = f"{today.year % 100:02d}{(today.year + 1) % 100:02d}"

            prefix_key = f"{financial_year}{bill_type_val}"
            counters_collection = mongo_db["counters"]
            counter = counters_collection.find_one_and_update(
                {"_id": prefix_key},
                {"$inc": {"seq": 1}},
                upsert=True,
                return_document=ReturnDocument.AFTER
            )
            next_number = counter["seq"]
            invest_bill_no = f"{financial_year}{bill_type_val}{next_number:06d}"

            request_doc = {
                "uhid": uhid,
                "ipNumber": ip_number,
                "doctor": doctor_id,
                "bill_type": bill_type_val,
                "billTypeNo": bill_type_no,
                "referredBy": doctor_id,
                "discountPercent": 0,
                "discount": 0,
                "discountRemarks": "",
                "total": total_int,
                "finalPrice": total_int,
                "paymentMethod": "Credit",
                "paymentStatus": "Pending",
                "item": enriched_tests,
                "is_emergency": bool(data.get("is_emergency", False)),
                "roomNo": room_no,
                "age": age,
                "age_type": age_type,
                "investBillDate": now_ist,
                "investBillNo": invest_bill_no,
                "created_by": str(current_user),
                "branch_code": str(branch_code),
                "outlet_code": str(outlet_code),
                "hospital_code": str(hospital_code),
                "created_date": now_ist,
                "lastmodified_by": None,
                "lastmodified_date": now_ist,
                "is_active": True,
                "is_ward_request": True,
                "ward_request_type": "RADIOLOGY",
                "status": "Result Pending",
                "customer_type": "INSURANCE"
            }

            collection = mongo_db["hospital_investbilling"]
            result = collection.insert_one(request_doc)

            response_payload = {
                "success": True,
                "message": "Radiology Ward Request saved successfully",
                "data": {
                    "id": str(result.inserted_id),
                    "investBillNo": invest_bill_no,
                    "billSource": "Invest Billing"
                }
            }
            complete_ward_request_guard(mongo_db, lock_key, response_payload)
            return Response(response_payload)

    except Exception as e:
        fail_ward_request_guard(mongo_db, lock_key)
        print("Error saving radiology ward request:", e)
        print(traceback.format_exc())
        return Response({"success": False, "error": str(e)}, status=500)

@api_view(["POST"])
# @permission_classes([HasRoleAndDataPermission])
def cancel_radiology_ward_request(request):
    try:
        data = request.data
        request_id = data.get("id")

        if not request_id:
            return Response({"success": False, "error": "Request ID is required"}, status=400)

        cancel_reason = str(data.get("cancel_reason") or data.get("reason") or "").strip()
        if not cancel_reason:
            return Response({"success": False, "error": "Cancellation reason is required"}, status=400)

        from bson import ObjectId

        cancelled_by = str(getattr(request.user, "username", None) or getattr(request.user, "user_id", None) or data.get("user") or "system")

        # Check hospital_investbilling first
        collection = mongo_db["hospital_investbilling"]
        result = collection.update_one(
            {"_id": ObjectId(request_id), "is_ward_request": True, "ward_request_type": "RADIOLOGY"},
            {"$set": {
                "is_active": False,
                "status": "Cancelled",
                "cancel_reason": cancel_reason,
                "cancelled_by": cancelled_by,
                "cancelled_date": datetime.now()
            }}
        )

        # If not modified in hospital_investbilling, check hospital_estimatebilling
        if result.modified_count == 0:
            est_collection = mongo_db["hospital_estimatebilling"]
            result = est_collection.update_one(
                {"_id": ObjectId(request_id), "is_ward_request": True, "ward_request_type": "RADIOLOGY"},
                {"$set": {
                    "is_active": False,
                    "status": "Cancelled",
                    "cancel_reason": cancel_reason,
                    "cancelled_by": cancelled_by,
                    "cancelled_date": datetime.now()
                }}
            )

        if result.modified_count > 0:
            return Response({"success": True, "message": "Request cancelled successfully"})
        else:
            return Response({"success": False, "error": "Request not found"}, status=404)

    except Exception as e:
        print(traceback.format_exc())
        return Response({"success": False, "error": str(e)}, status=500)

@api_view(["POST"])
# @permission_classes([HasRoleAndDataPermission])
def remove_individual_test_from_radiology_ward_request(request):
    try:
        import json
        from decimal import Decimal
        from bson import ObjectId, Decimal128

        data = request.data
        request_id = data.get("id") or data.get("bill_id")
        test_id = data.get("test_id")
        test_name = (data.get("test_name") or data.get("name") or data.get("itemName") or "").strip()

        if not request_id:
            return Response({"success": False, "error": "Request ID is required"}, status=400)
        if test_id is None and not test_name:
            return Response({"success": False, "error": "test_id or test_name is required"}, status=400)

        # Step 1: Get document from investbilling or estimatebilling
        collection = mongo_db["hospital_investbilling"]
        doc = collection.find_one({"_id": ObjectId(request_id), "is_ward_request": True, "ward_request_type": "RADIOLOGY"})
        if not doc:
            collection = mongo_db["hospital_estimatebilling"]
            doc = collection.find_one({"_id": ObjectId(request_id), "is_ward_request": True, "ward_request_type": "RADIOLOGY"})

        if not doc:
            return Response({"success": False, "error": "Request not found"}, status=404)

        # Parse items
        item_data = doc.get("item", "[]")
        items = json.loads(item_data) if isinstance(item_data, str) else list(item_data or [])

        # Step 2: Guard status & Remove test
        new_items = []
        found = False

        for itm in items:
            is_match = False
            if test_id and str(itm.get("test_id")) == str(test_id):
                is_match = True
            elif not test_id and test_name and (itm.get("itemName") == test_name or itm.get("test_name") == test_name):
                is_match = True

            if is_match and not found:
                item_status = itm.get("status") or doc.get("status") or "Result Pending"
                if item_status not in ["Result Pending", "Pending", ""]:
                    return Response({
                        "success": False,
                        "error": f"Cannot remove test. Status has already been updated to '{item_status}'."
                    }, status=400)
                found = True
                continue  # Physically remove this test

            new_items.append(itm)

        if found:
            # Step 3: Recalculate total amount with Decimal128
            new_total = sum(float(t.get("price", 0)) for t in new_items)
            dec_total = Decimal128(Decimal(str(new_total)))

            update_fields = {
                "item": new_items,
                "total": dec_total,
                "finalPrice": dec_total,
                "total_amount": new_total,
                "last_modified_date": timezone.now()
            }

            if not new_items:
                update_fields["status"] = "Cancelled"
                update_fields["is_active"] = False

            collection.update_one({"_id": ObjectId(request_id)}, {"$set": update_fields})

            return Response({"success": True, "message": "Test removed successfully", "remaining_tests": len(new_items)})
        else:
            return Response({"success": False, "error": "Test not found in request"}, status=404)

    except Exception as e:
        print(traceback.format_exc())
        return Response({"success": False, "error": str(e)}, status=500)


def _format_rs_amount(val):
    """Safely converts BSON Decimal128 / numeric / string totals to formatted 'Rs. X,XXX.XX'."""
    if val is None or val == "":
        return ""
    try:
        if hasattr(val, "to_decimal"):
            num = float(val.to_decimal())
        else:
            num = float(str(val).strip())
        return f"Rs. {num:,.2f}"
    except (ValueError, TypeError):
        return str(val)


def get_patient_billing_clearance_data(ip_number, uhid=None):
    """
    Evaluates inpatient clearance across 6 streams:
    1. Lab: hospital_investbilling (is_ward_request=True, ward_request_type='LAB', is_active=True, status in ['Result Pending', 'Pending'])
    2. Radiology: hospital_investbilling (is_ward_request=True, ward_request_type='RADIOLOGY', is_active=True, status in ['Result Pending', 'Pending'])
    3. Pharmacy: hospital_wardrequest (is_active=True, is_deleted!=True, ward_request_status in ['Pending', 'Processing'] or unapproved pending_returns; plus legacy hospital_pharmacybilling fallback)
    4. Implants: hospital_implant_request (is_active=True and no paid bill in hospital_velavansalesbill)
    5. Diet: hospital_patientdietorder (status in ['Ordered', 'Received'])
    6. Laundry: hospital_laundrywardrequest (status in ['Pending'])
    """
    import json
    ip_clean = str(ip_number or "").strip()
    uhid_clean = str(uhid or "").strip()

    ip_filter_clauses = []
    if ip_clean:
        ip_filter_clauses.extend([
            {"ipNumber": ip_clean},
            {"inpatient_number": ip_clean},
            {"ip_number": ip_clean},
        ])
    if not ip_filter_clauses and uhid_clean:
        ip_filter_clauses.append({"uhid": uhid_clean})

    if not ip_filter_clauses:
        return {
            "is_clear_for_billing": False,
            "pending_total": 0,
            "error": "No IP number or UHID provided",
            "streams": {}
        }

    match_ip = {"$or": ip_filter_clauses} if len(ip_filter_clauses) > 1 else ip_filter_clauses[0]

    # --- 1. Lab ---
    lab_query = {
        "$and": [
            match_ip,
            {
                "is_ward_request": True,
                "ward_request_type": "LAB",
                "is_active": True,
                "status": {"$nin": ["Cancelled", "Completed", "Result Entered", "Outsourced", "Printed", "Dispatched", "Rejected", "cancelled", "completed", "outsourced", "printed", "dispatched", "rejected"]}
            }
        ]
    }
    lab_docs = list(mongo_db["hospital_investbilling"].find(
        lab_query,
        {"investBillNo": 1, "item": 1, "status": 1, "total": 1, "finalPrice": 1, "created_date": 1, "investBillDate": 1}
    ))
    lab_bills = []
    lab_pending_items = []
    for d in lab_docs:
        bill_no = d.get("investBillNo") or "Lab Request"
        dt_raw = d.get("investBillDate") or d.get("created_date")
        dt_str = format_dt_to_ist(dt_raw)
        tot = d.get("finalPrice") if d.get("finalPrice") is not None else d.get("total")
        tot_str = _format_rs_amount(tot)
        status_str = d.get("status") or "Result Pending"

        raw_items = d.get("item", [])
        if isinstance(raw_items, str):
            try:
                raw_items = json.loads(raw_items)
            except Exception:
                raw_items = []
        item_details = []
        for it in (raw_items if isinstance(raw_items, list) else []):
            if isinstance(it, dict) and it.get("itemName"):
                it_st = str(it.get("status") or status_str or "").strip().lower()
                if it_st in ["cancelled", "completed", "result entered", "outsourced", "printed", "dispatched", "rejected"] or it.get("cancelled"):
                    continue
                # Skip Microbiology tests from blocking clearance
                t_id = it.get("test_id") or it.get("testId") or it.get("item_id")
                if is_microbiology_test(t_id):
                    continue
                p = it.get("price")
                p_str = f" (Rs. {p})" if p else ""
                item_details.append(f"{it.get('itemName')}{p_str} [{it.get('status') or status_str}]")

        if item_details:
            lab_bills.append({
                "bill_no": bill_no,
                "date": dt_str,
                "status": status_str,
                "total": tot_str,
                "items": item_details
            })
            items_summary = f"{bill_no}: {', '.join(item_details)}"
            lab_pending_items.append(items_summary)

    # --- 2. Radiology ---
    rad_query = {
        "$and": [
            match_ip,
            {
                "is_ward_request": True,
                "ward_request_type": "RADIOLOGY",
                "is_active": True,
                "status": {"$nin": ["Cancelled", "Completed", "Result Entered", "Dispatched", "Printed", "Outsourced", "cancelled", "completed", "dispatched", "printed", "outsourced"]}
            }
        ]
    }
    rad_docs = list(mongo_db["hospital_investbilling"].find(
        rad_query,
        {"investBillNo": 1, "item": 1, "status": 1, "total": 1, "finalPrice": 1, "created_date": 1, "investBillDate": 1}
    ))
    rad_bills = []
    rad_pending_items = []
    for d in rad_docs:
        bill_no = d.get("investBillNo") or "Radiology Request"
        dt_raw = d.get("investBillDate") or d.get("created_date")
        dt_str = format_dt_to_ist(dt_raw)
        tot = d.get("finalPrice") if d.get("finalPrice") is not None else d.get("total")
        tot_str = _format_rs_amount(tot)
        status_str = d.get("status") or "Result Pending"

        raw_items = d.get("item", [])
        if isinstance(raw_items, str):
            try:
                raw_items = json.loads(raw_items)
            except Exception:
                raw_items = []
        item_details = []
        for it in (raw_items if isinstance(raw_items, list) else []):
            if isinstance(it, dict) and it.get("itemName"):
                it_st = str(it.get("status") or status_str or "").strip().lower()
                if it_st in ["cancelled", "completed", "result entered", "dispatched", "printed", "outsourced"] or it.get("cancelled"):
                    continue
                p = it.get("price")
                p_str = f" (Rs. {p})" if p else ""
                item_details.append(f"{it.get('itemName')}{p_str} [{it.get('status') or status_str}]")

        if item_details:
            rad_bills.append({
                "bill_no": bill_no,
                "date": dt_str,
                "status": status_str,
                "total": tot_str,
                "items": item_details
            })
            items_summary = f"{bill_no}: {', '.join(item_details)}"
            rad_pending_items.append(items_summary)

    # --- 3. Pharmacy (New hospital_wardrequest + legacy fallback) ---
    wr_pending_query = {
        "$and": [
            match_ip,
            {
                "is_active": True,
                "is_deleted": {"$ne": True},
                "ward_request_status": {"$in": ["Pending", "Processing", "pending", "processing"]},
            }
        ]
    }
    wr_pending_docs = list(mongo_db["hospital_wardrequest"].find(
        wr_pending_query,
        {
            "ward_request_id": 1,
            "request_no": 1,
            "ward_request_status": 1,
            "dispatch_status": 1,
            "ward_request_date": 1,
            "created_date": 1,
            "medicine_particulars": 1,
        }
    ))

    wr_return_query = {
        "$and": [
            match_ip,
            {
                "is_active": True,
                "is_deleted": {"$ne": True},
                "pending_returns": {"$exists": True, "$not": {"$size": 0}},
            }
        ]
    }
    wr_return_docs = list(mongo_db["hospital_wardrequest"].find(
        wr_return_query,
        {"ward_request_id": 1, "request_no": 1, "ward_request_date": 1, "created_date": 1, "pending_returns": 1}
    ))

    # Legacy fallback (in case any unmigrated rows remain in hospital_pharmacybilling)
    pharm_pending_query = {
        "$and": [
            match_ip,
            {
                "is_ward_request": True,
                "is_deleted": {"$ne": True},
                "billing_status": {"$in": ["Pending", "Draft", "Processing"]}
            }
        ]
    }
    pharm_pending_docs = list(mongo_db["hospital_pharmacybilling"].find(
        pharm_pending_query,
        {"Bill_id": 1, "bill_no": 1, "billing_status": 1, "net_amount": 1, "total_amount": 1, "bill_date": 1, "created_date": 1, "ward_request_date": 1, "medicine_particulars": 1}
    ))
    pharm_return_query = {
        "$and": [
            match_ip,
            {
                "is_ward_request": True,
                "is_deleted": {"$ne": True},
                "pending_returns": {"$exists": True, "$not": {"$size": 0}}
            }
        ]
    }
    pharm_return_docs = list(mongo_db["hospital_pharmacybilling"].find(
        pharm_return_query,
        {"Bill_id": 1, "bill_no": 1, "bill_date": 1, "created_date": 1, "ward_request_date": 1, "pending_returns": 1}
    ))

    pharm_item_ids = set()
    for d in wr_pending_docs + pharm_pending_docs:
        raw_meds = _parse_ward_particulars(d.get("medicine_particulars"))
        for m in raw_meds:
            if isinstance(m, dict) and m.get("item_id"):
                try:
                    pharm_item_ids.add(int(m.get("item_id")))
                except (ValueError, TypeError):
                    pharm_item_ids.add(m.get("item_id"))

    for d in wr_return_docs + pharm_return_docs:
        for r in (d.get("pending_returns") or []):
            if isinstance(r, dict):
                ret_items = r.get("items") if isinstance(r.get("items"), list) else [r]
                for it in ret_items:
                    if isinstance(it, dict) and it.get("item_id"):
                        try:
                            pharm_item_ids.add(int(it.get("item_id")))
                        except (ValueError, TypeError):
                            pharm_item_ids.add(it.get("item_id"))

    pharm_map = {}
    if pharm_item_ids:
        try:
            for r in mongo_db["hospital_pharmacyitem"].find({"item_id": {"$in": list(pharm_item_ids)}}, {"item_id": 1, "item_name": 1}):
                pharm_map[r.get("item_id")] = r.get("item_name")
                pharm_map[str(r.get("item_id"))] = r.get("item_name")
        except Exception:
            pass

    def _to_float_safe(val, default=0.0):
        try:
            return float(val) if val is not None and val != "" else default
        except (ValueError, TypeError):
            return default

    def _fmt_qty(val):
        f = _to_float_safe(val)
        return int(f) if f.is_integer() else round(f, 2)

    pharm_bills = []
    pharm_pending_items = []
    seen_req_labels = set()

    for d in wr_pending_docs:
        req_no = d.get("request_no") or f"WR-{d.get('ward_request_id') or ''}".strip("-")
        b_label = f"Req #{req_no}" if req_no and not str(req_no).startswith("Req") else (str(req_no) or "Ward Req")
        seen_req_labels.add(str(req_no).strip().upper())
        dt_raw = d.get("ward_request_date") or d.get("created_date")
        dt_str = format_dt_to_ist(dt_raw)
        wr_st = str(d.get("ward_request_status") or "Pending").strip()
        disp_st = str(d.get("dispatch_status") or "").strip().lower()
        st_str = f"{wr_st} (Partial)" if (disp_st == "partial" and wr_st.lower() == "processing") else wr_st

        item_details = []
        raw_meds = _parse_ward_particulars(d.get("medicine_particulars"))
        for m in raw_meds:
            if not isinstance(m, dict):
                continue
            item_st = str(m.get("dispatch_status") or m.get("item_status") or "").strip().lower()
            if item_st in ("dispatched", "substituted", "cancelled", "billed"):
                continue
            m_name = m.get("item_name") or pharm_map.get(m.get("item_id")) or pharm_map.get(str(m.get("item_id"))) or f"Medicine #{m.get('item_id')}"
            req_qty = _to_float_safe(m.get("requested_qty") if m.get("requested_qty") is not None else (m.get("qty") or m.get("quantity") or 1))
            disp_qty = _to_float_safe(m.get("dispatched_qty") or 0)
            if item_st == "transferred":
                st_tag = f"Transferred -> {m.get('transferred_to')}" if m.get("transferred_to") else "Transferred"
            elif item_st == "partial" or disp_qty > 0:
                st_tag = "Partial"
            else:
                st_tag = "Pending"
            qty_txt = f"Req: {_fmt_qty(req_qty)}, Disp: {_fmt_qty(disp_qty)}" if disp_qty > 0 else f"Qty: {_fmt_qty(req_qty)}"
            item_details.append(f"{m_name} ({qty_txt}) [{st_tag}]")

        if not item_details and raw_meds:
            # Fallback if request is still Processing/Pending even though items look handled
            item_details.append(f"{len(raw_meds)} item(s) [{st_str}]")

        pharm_bills.append({
            "bill_no": b_label,
            "date": dt_str,
            "status": st_str,
            "total": None,
            "items": item_details
        })
        pharm_pending_items.append(f"{b_label} ({st_str}): {', '.join(item_details[:3])}" if item_details else f"{b_label} (Status: {st_str})")

    for d in pharm_pending_docs:
        b_num = d.get("bill_no") or d.get("Bill_id") or "Req"
        if str(b_num).strip().upper() in seen_req_labels:
            continue
        b_label = f"Bill #{b_num}" if not str(b_num).startswith("Bill") else str(b_num)
        dt_raw = d.get("bill_date") or d.get("created_date") or d.get("ward_request_date")
        dt_str = format_dt_to_ist(dt_raw)
        tot = d.get("net_amount") if d.get("net_amount") is not None else d.get("total_amount")
        tot_str = _format_rs_amount(tot)
        st_str = d.get("billing_status") or "Pending"

        item_details = []
        for m in d.get("medicine_particulars", []):
            if isinstance(m, dict):
                m_name = m.get("item_name") or pharm_map.get(m.get("item_id")) or pharm_map.get(str(m.get("item_id"))) or f"Medicine #{m.get('item_id')}"
                qty = m.get("qty") or m.get("quantity") or 1
                item_details.append(f"{m_name} (Qty: {qty})")

        pharm_bills.append({
            "bill_no": b_label,
            "date": dt_str,
            "status": st_str,
            "total": tot_str,
            "items": item_details
        })
        pharm_pending_items.append(f"{b_label} ({st_str}): {', '.join(item_details[:3])}" if item_details else f"{b_label} (Status: {st_str})")

    # Check unapproved returns in pharmacy (new hospital_wardrequest + legacy fallback)
    pharm_returns_pending_count = 0
    seen_return_labels = set()
    for d in wr_return_docs + pharm_return_docs:
        rets = d.get("pending_returns", [])
        unapproved = []
        for r in rets:
            if not isinstance(r, dict):
                continue
            st = str(r.get("status") or "").strip().lower()
            # Only consider returns that are truly Pending (NOT Approved, Completed, or Rejected)
            if st == "pending" or (not st and not r.get("is_approved") and not r.get("is_rejected") and not r.get("return_bill_no")):
                unapproved.append(r)

        if unapproved:
            is_wr = "ward_request_id" in d or "request_no" in d
            b_num = (d.get("request_no") or f"WR-{d.get('ward_request_id')}") if is_wr else (d.get("bill_no") or d.get("Bill_id") or "Req")
            if str(b_num).strip().upper() in seen_return_labels:
                continue
            seen_return_labels.add(str(b_num).strip().upper())
            if is_wr:
                b_label = f"Req #{b_num}" if not str(b_num).startswith("Req") else str(b_num)
            else:
                b_label = f"Bill #{b_num}" if not str(b_num).startswith("Bill") else str(b_num)
            return_details = []
            for r in unapproved:
                ret_items = r.get("items") if isinstance(r.get("items"), list) else [r]
                for it in ret_items:
                    if not isinstance(it, dict):
                        continue
                    it_id = it.get("item_id")
                    it_name = it.get("item_name") or it.get("name") or pharm_map.get(it_id) or pharm_map.get(str(it_id)) or (f"Medicine #{it_id}" if it_id else "Medicine")
                    it_qty = it.get("return_qty") or it.get("returned_qty") or it.get("qty") or 1
                    it_batch = f" ({it.get('batch_number')})" if it.get("batch_number") else ""
                    it_reason = f" - Reason: {it.get('reason')}" if it.get("reason") else ""
                    return_details.append(f"{it_name}{it_batch} (Return Qty: {it_qty}){it_reason} [Return Pending]")

            if return_details:
                pharm_returns_pending_count += len(return_details)
                ret_dt_raw = d.get("ward_request_date") or d.get("bill_date") or d.get("created_date")
                pharm_bills.append({
                    "bill_no": f"{b_label} - Return Request",
                    "date": format_dt_to_ist(ret_dt_raw),
                    "status": "Return Pending Approval",
                    "items": return_details
                })
                pharm_pending_items.append(f"{b_label}: {len(return_details)} Medicine return item(s) pending approval")

    # --- 4. Implants ---
    implant_query = {
        "$and": [
            match_ip,
            {"is_active": True}
        ]
    }
    implant_docs = list(mongo_db["hospital_implant_request"].find(
        implant_query,
        {"ImplantRequest_id": 1, "items": 1, "status": 1, "created_date": 1, "date": 1}
    ))
    implant_item_ids = set()
    for d in implant_docs:
        for it in d.get("items", []):
            if isinstance(it, dict) and it.get("item_id"):
                implant_item_ids.add(it.get("item_id"))
    implant_map = {}
    if implant_item_ids:
        try:
            for it_rec in mongo_db["hospital_velavan_items"].find({"item_id": {"$in": list(implant_item_ids)}}, {"item_id": 1, "itemName": 1}):
                implant_map[it_rec.get("item_id")] = it_rec.get("itemName")
        except Exception:
            pass

    implant_bills = []
    implant_pending_items = []
    has_implant_requests = len(implant_docs) > 0
    if has_implant_requests:
        sales_bill = mongo_db["hospital_velavansalesbill"].find_one({
            "ip_number": ip_clean,
            "payment_status": "PAID"
        })
        if not sales_bill:
            for imp in implant_docs:
                req_id = imp.get("ImplantRequest_id") or "Req"
                b_label = f"Implant Request #{req_id}"
                st_str = "Unbilled / Payment Pending"
                item_details = []
                for it in imp.get("items", []):
                    if isinstance(it, dict):
                        it_name = it.get("itemName") or implant_map.get(it.get("item_id")) or it.get("hsn") or f"Implant #{it.get('item_id')}"
                        qty = it.get("quantity") or it.get("qty") or 1
                        item_details.append(f"{it_name} (Qty: {qty})")

                imp_dt_raw = imp.get("created_date") or imp.get("date")
                implant_bills.append({
                    "bill_no": b_label,
                    "date": format_dt_to_ist(imp_dt_raw),
                    "status": st_str,
                    "items": item_details
                })
                implant_pending_items.append(f"{b_label} - {st_str}")

    # --- 5. Diet ---
    diet_query = {
        "$and": [
            match_ip,
            {"status": {"$in": ["Ordered", "Received"]}}
        ]
    }
    diet_docs = list(mongo_db["hospital_patientdietorder"].find(
        diet_query,
        {"diet_type": 1, "meal_time": 1, "status": 1, "order_date": 1}
    ))
    diet_bills = []
    diet_pending_items = []
    for d in diet_docs:
        m_time = d.get("meal_time") or "Meal"
        d_type = d.get("diet_type") or "Regular Diet"
        st = d.get("status") or "Ordered"
        dt_raw = d.get("order_date")
        dt_str = format_dt_to_ist(dt_raw)

        diet_bills.append({
            "bill_no": f"Diet: {m_time}",
            "date": dt_str,
            "status": st,
            "items": [f"{m_time} ({d_type}) - Status: {st}"]
        })
        diet_pending_items.append(f"{m_time} ({d_type}) - Status: {st}")

    # --- 6. Laundry ---
    laundry_query = {
        "$and": [
            match_ip,
            {"status": "Pending"}
        ]
    }
    laundry_docs = list(mongo_db["hospital_laundrywardrequest"].find(
        laundry_query,
        {"id": 1, "request_type": 1, "status": 1, "created_date": 1, "items": 1}
    ))
    laundry_bills = []
    laundry_pending_items = []
    for d in laundry_docs:
        lid = d.get("id") or "Req"
        rtype = d.get("request_type") or "Normal"
        st = d.get("status") or "Pending"
        dt_raw = d.get("created_date")
        dt_str = format_dt_to_ist(dt_raw)

        raw_items = d.get("items", [])
        item_details = []
        if isinstance(raw_items, list):
            for it in raw_items:
                if isinstance(it, dict):
                    i_name = it.get("item") or it.get("name") or "Linen"
                    qty = it.get("qty") or 1
                    item_details.append(f"{i_name} (Qty: {qty})")

        laundry_bills.append({
            "bill_no": f"Laundry Request #{lid} ({rtype})",
            "date": dt_str,
            "status": st,
            "items": item_details if item_details else [f"Laundry #{lid} ({rtype}) - Status: {st}"]
        })
        laundry_pending_items.append(f"Laundry #{lid} ({rtype}) - Status: {st}")

    lab_count = len(lab_bills)
    rad_count = len(rad_bills)
    pharm_count = len(pharm_bills)
    implant_count = len(implant_bills)
    diet_count = len(diet_bills)
    laundry_count = len(laundry_bills)

    # Diet and Radiology are excluded from billing clearance verification per requirement
    pending_total = lab_count + pharm_count + implant_count + laundry_count
    is_clear = (pending_total == 0)

    return {
        "is_clear_for_billing": is_clear,
        "pending_total": pending_total,
        "streams": {
            "lab": {
                "name": "Lab Investigations",
                "icon": "bi-droplet",
                "is_cleared": lab_count == 0,
                "pending_count": lab_count,
                "bills": lab_bills,
                "items": lab_pending_items,
            },
            "radiology": {
                "name": "Radiology (Exempt)",
                "icon": "bi-camera",
                "is_cleared": True,
                "pending_count": 0,
                "order_count": rad_count,
                "bills": rad_bills,
                "items": rad_pending_items,
            },
            "pharmacy": {
                "name": "Pharmacy / Medicines",
                "icon": "bi-capsule",
                "is_cleared": pharm_count == 0,
                "pending_count": pharm_count,
                "pending_bills_count": len(wr_pending_docs) + len(pharm_pending_docs),
                "pending_returns_count": pharm_returns_pending_count,
                "bills": pharm_bills,
                "items": pharm_pending_items,
            },
            "implants": {
                "name": "Implants",
                "icon": "bi-shield-check",
                "is_cleared": implant_count == 0,
                "has_requests": has_implant_requests,
                "pending_count": implant_count,
                "bills": implant_bills,
                "items": implant_pending_items,
            },
            "diet": {
                "name": "Diet Orders (Exempt)",
                "icon": "bi-egg-fried",
                "is_cleared": True,
                "pending_count": 0,
                "order_count": diet_count,
                "bills": diet_bills,
                "items": diet_pending_items,
            },
            "laundry": {
                "name": "Laundry Requests",
                "icon": "bi-basket",
                "is_cleared": laundry_count == 0,
                "pending_count": laundry_count,
                "bills": laundry_bills,
                "items": laundry_pending_items,
            },
        }
    }


@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def check_patient_billing_clearance(request):
    try:
        params = getattr(request, "query_params", None) if hasattr(request, "query_params") else getattr(request, "GET", {})
        ip_number = params.get("ipNumber") or params.get("ip_number", "")
        uhid = params.get("uhid", "")
        if not ip_number and not uhid:
            return Response({"success": False, "error": "ipNumber or uhid is required"}, status=400)

        clearance = get_patient_billing_clearance_data(ip_number, uhid)
        return Response({"success": True, **clearance})
    except Exception as e:
        print(f"Error checking patient billing clearance: {e}\n{traceback.format_exc()}")
        return Response({"success": False, "error": str(e)}, status=500)


@api_view(["POST"])
def update_admission_status(request):
    try:
        ip_number = request.data.get("ip_number") or request.data.get("ipNumber")
        ward_status = request.data.get("status")

        if not ip_number or not ward_status:
            return Response({"error": "ip_number and status are required"}, status=400)

        ip_number = str(ip_number).strip()
        ward_status = str(ward_status).strip()

        # Server-side guard: verify clearance if attempting to mark "Sent for billing"
        if ward_status == "Sent for billing":
            clearance = get_patient_billing_clearance_data(ip_number)
            if not clearance.get("is_clear_for_billing", False):
                pending_streams = []
                for s_key, s_val in clearance.get("streams", {}).items():
                    if not s_val.get("is_cleared", True):
                        pending_streams.append(f"{s_val.get('name', s_key.title())} ({s_val.get('pending_count', 1)} pending)")
                pending_msg = ", ".join(pending_streams) if pending_streams else "Pending items exist"
                return Response({
                    "success": False,
                    "error": f"Cannot send for billing. Patient has uncleared requests: {pending_msg}.",
                    "clearance": clearance
                }, status=400)

        existing_doc = mongo_db["hospital_admission"].find_one(
            {"ipNumber": ip_number},
            {"ward_status": 1, "ward_status_history": 1}
        )
        if not existing_doc:
            return Response({"error": "Admission record not found"}, status=404)

        ist = pytz.timezone("Asia/Kolkata")
        now_ist = datetime.now(ist)
        now_ist_iso = now_ist.isoformat()
        updated_by = (
            request.data.get("auth-user-id")
            or request.headers.get("auth-user-id")
            or getattr(request.user, "username", None)
            or getattr(request.user, "user_id", None)
            or "system"
        )

        prev_status = existing_doc.get("ward_status") or "Admitted"
        existing_history = existing_doc.get("ward_status_history")
        if not isinstance(existing_history, list):
            existing_history = []

        should_log = (str(prev_status).strip() != ward_status) or (len(existing_history) == 0)
        history_entry = {
            "previous_status": prev_status,
            "status": ward_status,
            "updated_by": str(updated_by),
            "updated_at": now_ist_iso,
            "source": "ward_status_update",
        }
        updated_history = existing_history + ([history_entry] if should_log else [])

        # Update in Relational Model
        try:
            Admission.objects.filter(ipNumber=ip_number).update(
                ward_status=ward_status,
                lastmodified_by=str(updated_by),
                lastmodified_date=now_ist,
            )
        except Exception as e:
            print(f"Error updating Admission model: {e}")

        update_fields = {
            "ward_status": ward_status,
            "lastmodified_by": str(updated_by),
            "lastmodified_date": now_ist,
        }
        if ward_status == "Sent for billing":
            update_fields["billing_status"] = "Pending"
            update_fields["is_billed"] = False

        if should_log or not isinstance(existing_doc.get("ward_status_history"), list):
            update_fields["ward_status_history"] = updated_history

        update_op = {"$set": update_fields}

        mongo_db["hospital_admission"].update_one({"ipNumber": ip_number}, update_op)

        return Response({
            "success": True,
            "message": "Status updated successfully",
            "ward_status": ward_status,
            "ward_status_history": updated_history,
        })

    except Exception as e:
        print(f"Error updating admission status: {e}")
        return Response({"error": str(e)}, status=500)

@api_view(["POST"])

# @permission_classes([HasRoleAndDataPermission])

def return_medicine_ward_request(request):

    import traceback

    try:

        data = request.data

        bill_id = data.get("ward_request_id") or data.get("Bill_id")

        returned_medicines = data.get("medicine_particulars", [])

        changed_by = (
            data.get("requested_by")
            or data.get("auth-user-id")
            or request.headers.get("auth-user-id")
           
        )

        if not bill_id:
            return Response({"success": False, "error": "ward_request_id or Bill_id is required"}, status=400)

        wr_col, wr_doc = _find_ward_request_doc(bill_id)
        is_wr_doc = wr_doc is not None
        bill = None

        if is_wr_doc:
            if not changed_by or str(changed_by).strip().lower() in ["unknown", "none", "", "null"]:
                changed_by = wr_doc.get("created_by") or "system"
            existing = _parse_ward_particulars(wr_doc.get("medicine_particulars"))
        else:
            try:
                bill = PharmacyBilling.objects.get(Bill_id=bill_id)
            except PharmacyBilling.DoesNotExist:
                return Response({"success": False, "error": "Ward request not found"}, status=404)
            if not changed_by or str(changed_by).strip().lower() in ["unknown", "none", "", "null"]:
                changed_by = getattr(bill, "created_by", None) or "system"
            existing = list(bill.medicine_particulars or [])

        # Build lookup maps: exact (item_id, batch_number) and fallback item_id
        existing_map = {}
        existing_by_id = {}
        for idx, itm in enumerate(existing):
            if not isinstance(itm, dict):
                continue
            iid_str = str(itm.get("item_id", "")).strip()
            batch_str = str(itm.get("batch_number", "")).strip()
            existing_map[(iid_str, batch_str)] = (idx, itm)
            if iid_str and iid_str not in existing_by_id:
                existing_by_id[iid_str] = (idx, itm)

        changed_at = timezone.now().isoformat()

        pending_returns = (
            (wr_doc.get("pending_returns") if is_wr_doc else getattr(bill, "pending_returns", None))
            or []
        )
        if not isinstance(pending_returns, list):
            pending_returns = []

        import uuid
        return_request_id = str(uuid.uuid4())
        new_pending_items = []

        for incoming in returned_medicines:
            if not isinstance(incoming, dict):
                continue
            iid_str = str(incoming.get("item_id", "")).strip()
            batch_str = str(incoming.get("batch_number", "")).strip()
            match = existing_map.get((iid_str, batch_str)) or (existing_by_id.get(iid_str) if is_wr_doc else None)
            if not match:
                continue

            idx, current = match
            return_qty = float(incoming.get("returned_qty", incoming.get("return_qty", 0)) or 0)
            if return_qty <= 0:
                continue

            if is_wr_doc:
                cur_status_lc = str(current.get("dispatch_status") or "").strip().lower()
                if cur_status_lc in ("substituted", "transferred", "deleted", "cancelled", "pending"):
                    return Response(
                        {"success": False, "error": f"Cannot return item {iid_str} with status '{cur_status_lc}'"},
                        status=400,
                    )
                disp_qty = float(current.get("dispatched_qty") or 0)
                if disp_qty <= 0 or return_qty > disp_qty:
                    return Response(
                        {"success": False, "error": f"Return qty ({return_qty}) cannot exceed dispatched qty ({disp_qty}) for item {iid_str}"},
                        status=400,
                    )

            new_pending_items.append({
                "item_id": incoming.get("item_id", ""),
                "item_name": incoming.get("item_name", current.get("item_name", "")),
                "batch_number": incoming.get("batch_number", ""),
                "return_qty": return_qty,
                "reason": incoming.get("reason", "Ward Return"),
                **({"pharmacy_bills": current.get("pharmacy_bills") or []} if is_wr_doc else {}),
            })

        if not new_pending_items:
            return Response({"success": False, "error": "No valid items to return"}, status=400)

        new_return_entry = {
            "return_request_id": return_request_id,
            "requested_by": changed_by,
            "requested_at": changed_at,
            "items": new_pending_items,
            "status": "Pending",
        }
        pending_returns.append(new_return_entry)

        if is_wr_doc:
            wr_col.update_one(
                {"_id": wr_doc["_id"]},
                {
                    "$set": {"pending_returns": pending_returns},
                    "$push": {
                        "history": {
                            "action": "return_requested",
                            "return_request_id": return_request_id,
                            "items": new_pending_items,
                            "changed_by": changed_by,
                            "changed_at": timezone.now(),
                        }
                    },
                },
            )
        else:
            mongo_db["hospital_pharmacybilling"].update_one(
                {"Bill_id": bill.Bill_id},
                {"$set": {"pending_returns": pending_returns}},
            )

        return Response({
            "success": True,
            "message": "Return request sent to Pharmacy for approval",
            "return_request_id": return_request_id,
        })

    except Exception as e:

        print(traceback.format_exc())

        return Response({"success": False, "error": str(e)}, status=500)

@api_view(["GET"])

# @permission_classes([HasRoleAndDataPermission])

def get_pending_ward_returns(request):

    try:

        # Match only documents that have pending_returns array where status is "Pending"
        pipeline = [
            {"$match": {
                "pending_returns": {"$exists": True, "$not": {"$size": 0}}
            }},
            {"$unwind": "$pending_returns"},
            {"$match": {
                "pending_returns.status": "Pending"
            }},
            {"$sort": {"pending_returns.requested_at": -1}}
        ]

        wr_results = list(mongo_db["hospital_wardrequest"].aggregate(pipeline))
        pb_results = list(mongo_db["hospital_pharmacybilling"].aggregate(pipeline))
        results = wr_results + pb_results

        

        formatted_data = []

        for doc in results:

            pr = doc.get("pending_returns", {})

            uhid_val = doc.get("uhid") or pr.get("uhid") or ""

            ip_val = doc.get("inpatient_number", doc.get("ip_number", pr.get("ip_number", "")))

            

            # Resolve patient name using dbcollection helper

            patient_name = pr.get("patient_name") or doc.get("patient_name") or ""

            if not patient_name:

                patient_name = get_patient_name_by_uhid(uhid_val, ip_val)

                if not patient_name:

                    admission = mongo_db["hospital_admission"].find_one({"uhid": uhid_val})

                    if admission and "patient_details" in admission:

                        fname = admission["patient_details"].get("firstName", "")

                        lname = admission["patient_details"].get("lastName", "")

                        patient_name = f"{fname} {lname}".strip()

            # Map existing medicine particulars to enrich items

            existing_meds = doc.get("medicine_particulars", [])

            existing_meds_map = {}
            existing_meds_by_id = {}
            pb_candidates = []

            for m in existing_meds:

                if isinstance(m, dict):

                    iid_k = str(m.get("item_id", "")).strip()
                    b_k = str(m.get("batch_number", "")).strip()
                    existing_meds_map[(iid_k, b_k)] = m
                    if iid_k and iid_k not in existing_meds_by_id:
                        existing_meds_by_id[iid_k] = m
                    for pb_no in (m.get("pharmacy_bills") or []):
                        if pb_no:
                            pb_candidates.append(str(pb_no).strip())

            for itm in (pr.get("items") or []):
                if isinstance(itm, dict):
                    for pb_no in (itm.get("pharmacy_bills") or []):
                        if pb_no:
                            pb_candidates.append(str(pb_no).strip())

            # Look up linked hospital_pharmacybilling record(s) for accurate price, expiry_date & original_bill_amount
            linked_pb = None
            pb_meds_map = {}
            pb_meds_by_id = {}
            pb_or = []
            if pb_candidates:
                pb_or.append({"bill_no": {"$in": list(set(pb_candidates))}})
            wr_id_val = doc.get("ward_request_id")
            if wr_id_val is not None:
                wr_id_variants = [wr_id_val]
                if str(wr_id_val).strip().isdigit():
                    wr_id_variants.append(int(str(wr_id_val).strip()))
                    wr_id_variants.append(str(wr_id_val).strip())
                pb_or.append({"ward_request_id": {"$in": list(set(wr_id_variants))}})
            if doc.get("request_no"):
                pb_or.append({"request_no": str(doc.get("request_no")).strip()})
            if pb_or:
                pb_q = {"is_deleted": {"$ne": True}, "$or": pb_or}
                if doc.get("hospital_code"):
                    pb_q["hospital_code"] = doc.get("hospital_code")
                if doc.get("branch_code"):
                    pb_q["branch_code"] = doc.get("branch_code")
                pb_docs = list(mongo_db["hospital_pharmacybilling"].find(pb_q).sort("Bill_id", -1))
                if not pb_docs:
                    pb_docs = list(mongo_db["hospital_pharmacybilling"].find({"is_deleted": {"$ne": True}, "$or": pb_or}).sort("Bill_id", -1))
                if pb_docs:
                    ret_iids = {str(itm.get("item_id", "")).strip() for itm in (pr.get("items") or []) if itm.get("item_id") is not None}
                    for pbd in pb_docs:
                        if pbd.get("bill_no"):
                            pbd_iids = {str(pm.get("item_id", "")).strip() for pm in (pbd.get("medicine_particulars") or []) if isinstance(pm, dict)}
                            if ret_iids & pbd_iids:
                                linked_pb = pbd
                                break
                    if not linked_pb:
                        linked_pb = next((pbd for pbd in pb_docs if pbd.get("bill_no")), pb_docs[0])
                    for pbd in pb_docs:
                        for pm in (pbd.get("medicine_particulars") or []):
                            if isinstance(pm, dict):
                                pm_iid = str(pm.get("item_id", "")).strip()
                                pm_bn = str(pm.get("batch_number", "")).strip().upper()
                                if (pm_iid, pm_bn) not in pb_meds_map:
                                    pb_meds_map[(pm_iid, pm_bn)] = pm
                                if pm_iid and pm_iid not in pb_meds_by_id:
                                    pb_meds_by_id[pm_iid] = pm

            enriched_items = []

            total_return_amount = 0.0

            for itm in pr.get("items", []):

                i_id = str(itm.get("item_id", "")).strip()

                b_no = str(itm.get("batch_number", "")).strip()

                matched_pb = pb_meds_map.get((i_id, b_no.upper())) or pb_meds_by_id.get(i_id) or {}
                matched_med = existing_meds_map.get((i_id, b_no)) or existing_meds_by_id.get(i_id) or {}

                pb_qty = float(matched_pb.get("qty") or matched_pb.get("dispatched_qty") or 0.0)
                pb_total = float(matched_pb.get("total") or 0.0)
                pb_unit_rate = round(pb_total / pb_qty, 2) if (pb_qty > 0 and pb_total > 0) else 0.0

                price = float(
                    pb_unit_rate
                    or matched_pb.get("mrp")
                    or matched_pb.get("price")
                    or matched_med.get("price")
                    or matched_med.get("mrp")
                    or itm.get("price")
                    or itm.get("mrp")
                    or 0.0
                )

                mrp = float(matched_pb.get("mrp") or matched_med.get("mrp") or itm.get("mrp") or price)

                expiry_date = matched_pb.get("expiry_date") or matched_med.get("expiry_date") or itm.get("expiry_date") or ""

                # Fallback to hospital_pharmacystock if price or expiry_date is still missing
                if (price <= 0 or not expiry_date) and i_id:
                    stk_q = {"item_id": int(i_id) if i_id.isdigit() else i_id}
                    if b_no:
                        stk_q["batch_number"] = b_no
                    if doc.get("hospital_code"):
                        stk_q["hospital_code"] = doc.get("hospital_code")
                    if doc.get("branch_code"):
                        stk_q["branch_code"] = doc.get("branch_code")
                    stk_doc = mongo_db["hospital_pharmacystock"].find_one(stk_q, sort=[("created_date", -1)])
                    if stk_doc:
                        if price <= 0:
                            stk_mrp = stk_doc.get("mrp")
                            if hasattr(stk_mrp, "to_decimal"):
                                stk_mrp = float(stk_mrp.to_decimal())
                            price = float(stk_mrp or 0.0)
                            mrp = price
                        if not expiry_date and stk_doc.get("expiry_date"):
                            exp_v = stk_doc.get("expiry_date")
                            expiry_date = exp_v.isoformat() if hasattr(exp_v, "isoformat") else str(exp_v)

                qty = float(itm.get("return_qty") or itm.get("qty") or 0.0)

                tax = float(
                    matched_pb.get("tax")
                    or (float(matched_pb.get("CGST_Percentage", 0) or 0) + float(matched_pb.get("SGST_Percentage", 0) or 0))
                    or matched_med.get("tax")
                    or (float(matched_med.get("CGST_Percentage", 0) or 0) + float(matched_med.get("SGST_Percentage", 0) or 0))
                )

                item_name = itm.get("item_name") or matched_pb.get("item_name") or matched_med.get("item_name") or f"Item #{i_id}"

                item_total = round(qty * price, 2)

                total_return_amount += item_total

                enriched_items.append({

                    "item_id": itm.get("item_id"),

                    "item_name": item_name,

                    "batch_number": b_no,

                    "return_qty": qty,

                    "qty": qty,

                    "price": price,

                    "mrp": mrp,

                    "tax": tax,

                    "expiry_date": expiry_date or "—",

                    "amount": item_total,

                    "return_amount": item_total,

                    "reason": itm.get("reason", "")

                })

            orig_bill_amt = float(
                (linked_pb.get("net_amount") or linked_pb.get("total_amount")) if linked_pb else 0.0
                or doc.get("net_amount")
                or doc.get("total_amount")
                or 0.0
            )

            formatted_data.append({
                "ward_request_id": doc.get("ward_request_id"),
                "Bill_id": doc.get("Bill_id") or doc.get("ward_request_id"),
                "request_no": doc.get("request_no", ""),
                "bill_no": (linked_pb.get("bill_no") if linked_pb else None) or doc.get("bill_no") or doc.get("request_no") or "",
                "bill_date": (linked_pb.get("bill_date") or linked_pb.get("created_date")) if linked_pb else (doc.get("bill_date") or doc.get("ward_request_date")),
                "uhid": uhid_val,

                "ip_number": ip_val,

                "patient_name": patient_name,

                "doctor_id": doc.get("doctor_id", ""),

                "doctor_name": get_doctor_name_by_id(doc.get("doctor_id")),

                "ward_name": doc.get("room_no", ""),

                "room_no": doc.get("room_no", ""),

                "outlet_code": doc.get("outlet_code", ""),

                "return_request_id": pr.get("return_request_id"),

                "requested_by": (get_employee_name_by_id(pr.get("requested_by")) if (get_employee_name_by_id(pr.get("requested_by")) and get_employee_name_by_id(pr.get("requested_by")) != "Unknown") else pr.get("requested_by")) or "Ward Staff",

                "requested_by_id": pr.get("requested_by"),

                "requested_by_name": (get_employee_name_by_id(pr.get("requested_by")) if (get_employee_name_by_id(pr.get("requested_by")) and get_employee_name_by_id(pr.get("requested_by")) != "Unknown") else pr.get("requested_by")) or "Ward Staff",

                "requested_at": pr.get("requested_at"),

                "items": enriched_items,

                "return_amount": round(total_return_amount, 2),

                "original_bill_amount": round(orig_bill_amt, 2)

            })

            

        return Response({"success": True, "data": formatted_data})

        

    except Exception as e:

        import traceback

        print(traceback.format_exc())

        return Response({"success": False, "error": str(e)}, status=500)

@api_view(["POST"])

@permission_classes([HasRoleAndDataPermission])

def approve_ward_return(request):

    import traceback
    from bson import Decimal128
    from decimal import Decimal

    def _to_float(val, default=0.0):
        if val is None or val == "":
            return default
        if isinstance(val, Decimal128):
            return float(val.to_decimal())
        if isinstance(val, Decimal):
            return float(val)
        try:
            return float(val)
        except (TypeError, ValueError):
            return default

    try:

        data = request.data

        bill_id = data.get("ward_request_id") or data.get("Bill_id")

        return_request_id = data.get("return_request_id")

        action = data.get("action", "Approve") # "Approve" or "Reject"

        changed_by = (
           
             data.get("auth-user-id")
           
        )

        if not bill_id or not return_request_id:

            return Response({"success": False, "error": "Bill_id (or ward_request_id) and return_request_id are required"}, status=400)

        wr_col, wr_doc = _find_ward_request_doc(bill_id)
        is_wr_doc = wr_doc is not None
        bill_query = None
        bill_doc = None
        bill = None

        if is_wr_doc:
            bill_doc = wr_doc
        else:
            bill_query = {"Bill_id": {"$in": [bill_id, int(bill_id) if str(bill_id).isdigit() else bill_id]}}
            bill_doc = mongo_db["hospital_pharmacybilling"].find_one(bill_query)
            try:
                bill = PharmacyBilling.objects.get(Bill_id=int(bill_id) if str(bill_id).isdigit() else bill_id)
            except Exception:
                try:
                    bill = PharmacyBilling.objects.get(Bill_id=bill_id)
                except Exception:
                    pass

        if not bill and not bill_doc:
            return Response({"success": False, "error": "Ward request not found"}, status=404)

        pending_returns = (bill_doc.get("pending_returns") if bill_doc else None) or getattr(bill, "pending_returns", None) or []

        target_pr = None
        target_idx = -1

        for idx, pr in enumerate(pending_returns):
            if pr.get("return_request_id") == return_request_id and pr.get("status") == "Pending":
                target_pr = pr
                target_idx = idx
                break

        if not target_pr:
            return Response({"success": False, "error": "Pending return request not found or already processed"}, status=404)

        if action == "Reject":
            pending_returns[target_idx]["status"] = "Rejected"
            pending_returns[target_idx]["processed_by"] = changed_by
            pending_returns[target_idx]["processed_at"] = timezone.now().isoformat()

            if is_wr_doc:
                wr_col.update_one(
                    {"_id": wr_doc["_id"]},
                    {
                        "$set": {"pending_returns": pending_returns, "lastmodified_by": changed_by, "lastmodified_date": timezone.now()},
                        "$push": {
                            "history": {
                                "action": "return_rejected",
                                "return_request_id": return_request_id,
                                "changed_by": changed_by,
                                "changed_at": timezone.now(),
                            }
                        },
                    },
                )
            else:
                mongo_db["hospital_pharmacybilling"].update_one(
                    bill_query,
                    {"$set": {"pending_returns": pending_returns}}
                )
                try:
                    PharmacyBilling.objects.filter(Bill_id__in=[bill_id, int(bill_id) if str(bill_id).isdigit() else bill_id]).update(pending_returns=pending_returns)
                except Exception:
                    pass

            return Response({"success": True, "message": "Return request rejected"})

        # --- Approval Logic ---
        existing = list((bill_doc.get("medicine_particulars") if bill_doc else None) or getattr(bill, "medicine_particulars", None) or [])
        existing_map = {}
        existing_by_id = {}
        for idx, itm in enumerate(existing):
            if not isinstance(itm, dict):
                continue
            iid_s = str(itm.get("item_id", "")).strip()
            b_s = str(itm.get("batch_number", "")).strip()
            existing_map[(iid_s, b_s)] = (idx, itm)
            if iid_s and iid_s not in existing_by_id:
                existing_by_id[iid_s] = (idx, itm)

        # Generate Return Bill Number (format: 2627/000001)

        now_dt = timezone.now()

        current_year = now_dt.year % 100

        next_year = (now_dt.year + 1) % 100

        financial_year = f"{current_year:02d}{next_year:02d}"

        max_no = 0

        try:

            last_records = WardReturnDetails.objects.filter(
                ward_return_bill_no__startswith=financial_year
            ).values_list("ward_return_bill_no", flat=True)

            for b in last_records:
                try:
                    b_str = str(b or "").strip()
                    if "/" in b_str:
                        lp = b_str.split("/")[-1]
                    elif b_str.startswith(financial_year):
                        lp = b_str[len(financial_year):]
                    else:
                        lp = b_str
                    if lp.isdigit():
                        max_no = max(max_no, int(lp))
                except Exception:
                    pass
        except Exception:
            pass

        new_no = max_no + 1
        ward_return_bill_no = f"{financial_year}{new_no:06d}"

        processed_at = now_dt.isoformat()

        outlet_code = (
            (bill_doc.get("outlet_code") if bill_doc else None)
            or getattr(bill, "outlet_code", None)
            or data.get("outlet_code")
            or data.get("auth-outlet_code")
            or request.headers.get("auth-outlet_code")
        )

        hospital_code = (bill_doc.get("hospital_code") if bill_doc else None) or getattr(bill, "hospital_code", None)

        branch_code = (bill_doc.get("branch_code") if bill_doc else None) or getattr(bill, "branch_code", None)

        original_bill_total = _to_float((bill_doc.get("net_amount") if bill_doc else None) or (bill_doc.get("total_amount") if bill_doc else None) or getattr(bill, "net_amount", 0.0) or getattr(bill, "total_amount", 0.0) or 0.0)

        ward_return_particulars = []

        total_return_amount = 0.0

        for incoming in target_pr.get("items", []):

            item_id_val = incoming.get("item_id")

            batch_val = str(incoming.get("batch_number", "")).strip()

            return_qty = _to_float(incoming.get("return_qty", 0))

            if return_qty <= 0:

                continue

            return_qty_val = int(return_qty) if float(return_qty).is_integer() else return_qty

            # 1. Update medicine_particulars in bill

            key = (str(item_id_val).strip(), batch_val)

            billed_qty = 0.0

            item_price = 0.0

            item_mrp = 0.0

            item_name = incoming.get("item_name") or ""

            expiry_date = incoming.get("expiry_date") or ""

            cgst_pct = 2.5

            sgst_pct = 2.5

            matched_entry = existing_map.get(key) or (existing_by_id.get(str(item_id_val).strip()) if is_wr_doc else None)
            if matched_entry:
                idx, current = matched_entry
                if not item_name:
                    item_name = current.get("item_name") or ""
                item_price = _to_float(current.get("price") or current.get("mrp") or 0.0)
                item_mrp = _to_float(current.get("mrp") or item_price)
                expiry_date = current.get("expiry_date") or expiry_date
                cgst_pct = _to_float(current.get("CGST_Percentage"), 2.5)
                if is_wr_doc and (not batch_val or item_price == 0.0) and current.get("pharmacy_bills"):
                    linked_bill = mongo_db["hospital_pharmacybilling"].find_one(
                        {"bill_no": {"$in": list(current.get("pharmacy_bills") or [])}}
                    )
                    if linked_bill:
                        for lm in (linked_bill.get("medicine_particulars") or []):
                            if isinstance(lm, dict) and str(lm.get("item_id", "")).strip() == str(item_id_val).strip():
                                if not batch_val:
                                    batch_val = str(lm.get("batch_number") or "").strip()
                                if item_price == 0.0:
                                    item_price = _to_float(lm.get("price") or lm.get("mrp") or 0.0)
                                    item_mrp = _to_float(lm.get("mrp") or item_price)
                                if not expiry_date:
                                    expiry_date = lm.get("expiry_date") or ""
                                cgst_pct = _to_float(lm.get("CGST_Percentage"), cgst_pct)
                                break

                sgst_pct = _to_float(current.get("SGST_Percentage"), 2.5)

                old_qty = _to_float(current.get("quantity", current.get("qty", 0)))

                history_returns = [

                    _to_float(h.get("return_qty", 0))

                    for h in current.get("edit_history", [])

                    if h.get("action") in ("returned", "sales_return")

                ]

                billed_qty = old_qty + sum(history_returns) if history_returns else old_qty

                new_qty = max(0.0, old_qty - return_qty)

                audit_entry = {

                    "changed_by": changed_by,

                    "changed_at": processed_at,

                    "action": "returned",

                    "return_qty": return_qty,

                    "old_qty": old_qty,

                    "new_qty": new_qty,

                    "reason": incoming.get("reason", "Ward Return"),

                    "return_bill_no": ward_return_bill_no

                }

                eh = current.get("edit_history", [])

                if not isinstance(eh, list):

                    eh = []

                eh.append(audit_entry)

                current["edit_history"] = eh

                current["quantity"] = new_qty

                current["qty"] = new_qty

                existing[idx] = current

            # 2. Add sales_return_quantity in hospital_pharmacystock based on item_id, outlet_code, batch_number

            item_outlet = incoming.get("outlet_code") or outlet_code

            iid_candidates = [item_id_val]

            try:

                iid_candidates.append(int(item_id_val))

            except (ValueError, TypeError):

                pass

            try:

                iid_candidates.append(str(item_id_val).strip())

            except (ValueError, TypeError):

                pass

            iid_candidates = list(set(iid_candidates))

            batch_candidates = [batch_val]

            if batch_val:

                batch_candidates = list(set([batch_val, batch_val.strip(), batch_val.upper(), batch_val.lower()]))

            if item_outlet and branch_code and hospital_code:
                stock_filter = {
                    "item_id":       {"$in": iid_candidates},
                    "batch_number":  {"$in": batch_candidates},
                    "outlet_code":   str(item_outlet).strip(),
                    "branch_code":   str(branch_code).strip(),
                    "hospital_code": str(hospital_code).strip(),
                }
                stock_doc = mongo_db["hospital_pharmacystock"].find_one(stock_filter)

                if not stock_doc and batch_val:
                    stock_doc = mongo_db["hospital_pharmacystock"].find_one({
                        "item_id":       {"$in": iid_candidates},
                        "batch_number":  {"$regex": f"^{re.escape(batch_val)}$", "$options": "i"},
                        "outlet_code":   str(item_outlet).strip(),
                        "branch_code":   str(branch_code).strip(),
                        "hospital_code": str(hospital_code).strip(),
                    })
            else:
                stock_doc = None

            if stock_doc:

                if not item_price:

                    item_price = _to_float(stock_doc.get("Selling_Price") or stock_doc.get("mrp") or 0.0)

                if not item_mrp:

                    item_mrp = _to_float(stock_doc.get("mrp") or item_price)

                if not item_name:

                    item_name = stock_doc.get("item_name") or ""

                current_blocked = _to_float(stock_doc.get("blocked_quantity", 0) or 0)

                # Ensure sales_return_quantity is not null/None in Mongo document before $inc
                if stock_doc.get("sales_return_quantity") is None:

                    mongo_db["hospital_pharmacystock"].update_one(

                        {"_id": stock_doc["_id"]},

                        {"$set": {"sales_return_quantity": 0}}

                    )

                mongo_db["hospital_pharmacystock"].update_one(

                    {"_id": stock_doc["_id"]},

                    {

                        "$inc": {"sales_return_quantity": return_qty},

                        "$set": {

                            "sales_return_by": str(changed_by or ""),

                            "sales_return_datetime": now_dt,

                            "lastmodified_date": timezone.now(),

                            "lastmodified_by": str(changed_by)

                        }

                    }

                )

                # Also sync Django PharmacyStock model
                try:

                    from django.db.models import F, Q

                    stock_id_to_sync = stock_doc.get("stock_id") or stock_doc.get("id")

                    if stock_id_to_sync:

                        PharmacyStock.objects.filter(

                            Q(stock_id=stock_id_to_sync) | Q(id=stock_id_to_sync)

                        ).update(sales_return_quantity=F("sales_return_quantity") + return_qty)

                    else:

                        p_filter = PharmacyStock.objects.filter(
                            item_id__in=iid_candidates,
                            batch_number__in=batch_candidates,
                            hospital_code=str(hospital_code).strip(),
                            branch_code=str(branch_code).strip(),
                            outlet_code=str(item_outlet).strip(),
                        )

                        p_filter.update(sales_return_quantity=F("sales_return_quantity") + return_qty)

                except Exception as sync_err:

                    print(f"[approve_ward_return] PharmacyStock sync error: {sync_err}")

            else:

                print(f"[approve_ward_return] Warning: Stock not found for item_id={item_id_val}, outlet_code={item_outlet}, batch={batch_val}")

            item_return_amount = round(return_qty * item_price, 2)

            total_return_amount += item_return_amount

            cgst_amt = round(item_return_amount * cgst_pct / 100.0, 2)

            sgst_amt = round(item_return_amount * sgst_pct / 100.0, 2)

            try:

                clean_item_id = int(item_id_val)

            except Exception:

                clean_item_id = item_id_val

            ward_return_particulars.append({

                "item_id": clean_item_id,

                "batch_number": batch_val,

                "expiry_date": expiry_date,

                "billed_qty": float(billed_qty),

                "return_qty": float(return_qty),

                "price": float(item_price),

                "mrp": float(item_mrp),

                "CGST_Percentage": float(cgst_pct),

                "SGST_Percentage": float(sgst_pct),

                "CGST_Amt": float(cgst_amt),

                "SGST_Amt": float(sgst_amt),

                "return_amount": float(item_return_amount),

                "reason": incoming.get("reason", "Ward Return"),

            })

        # 3. Update status from "Pending" to "Approved" in the pending_returns array

        pending_returns[target_idx]["status"] = "Approved"

        pending_returns[target_idx]["processed_by"] = changed_by

        pending_returns[target_idx]["processed_at"] = processed_at

        pending_returns[target_idx]["return_bill_no"] = ward_return_bill_no

        total_return_amount = round(total_return_amount, 2)

        remaining_bill_amount = round(max(0.0, original_bill_total - total_return_amount), 2)

        # In pharmacy billing, we just give the approve (record approval status in pending_returns)

        # Original bill amounts and items are not reduced

        if is_wr_doc:
            wr_col.update_one(
                {"_id": wr_doc["_id"]},
                {
                    "$set": {"pending_returns": pending_returns, "lastmodified_by": changed_by, "lastmodified_date": now_dt},
                    "$push": {
                        "history": {
                            "action": "return_approved",
                            "return_request_id": return_request_id,
                            "return_bill_no": ward_return_bill_no,
                            "items": ward_return_particulars,
                            "changed_by": changed_by,
                            "changed_at": now_dt,
                        }
                    },
                },
            )
        else:
            mongo_db["hospital_pharmacybilling"].update_one(
                bill_query,
                {"$set": {"pending_returns": pending_returns, "lastmodified_by": changed_by}}
            )
            try:
                PharmacyBilling.objects.filter(Bill_id__in=[bill_id, int(bill_id) if str(bill_id).isdigit() else bill_id]).update(pending_returns=pending_returns)
            except Exception:
                pass

        # 4. Save using WardReturnDetails Model
        linked_pb = None
        if is_wr_doc:
            pb_candidates = []
            for m_in in target_pr.get("items", []):
                m_entry = existing_map.get((str(m_in.get("item_id", "")).strip(), str(m_in.get("batch_number", "")).strip())) or existing_by_id.get(str(m_in.get("item_id", "")).strip())
                if m_entry and m_entry[1].get("pharmacy_bills"):
                    pb_candidates.extend([str(x).strip() for x in m_entry[1].get("pharmacy_bills") if x])
            pb_or = []
            if pb_candidates:
                pb_or.append({"bill_no": {"$in": pb_candidates}})
            if bill_doc.get("ward_request_id") is not None:
                pb_or.append({"ward_request_id": bill_doc.get("ward_request_id")})
            if bill_doc.get("request_no"):
                pb_or.append({"request_no": bill_doc.get("request_no")})
            if pb_or:
                linked_pb = mongo_db["hospital_pharmacybilling"].find_one(
                    {"hospital_code": hospital_code, "branch_code": branch_code, "is_deleted": {"$ne": True}, "$or": pb_or},
                    sort=[("Bill_id", -1)],
                )
            if linked_pb:
                pb_orig = _to_float(linked_pb.get("net_amount") or linked_pb.get("total_amount") or 0.0)
                if pb_orig > 0:
                    original_bill_total = pb_orig
                    remaining_bill_amount = round(max(0.0, original_bill_total - total_return_amount), 2)

        bill_no = (
            (linked_pb.get("bill_no") if linked_pb else None)
            or (bill_doc.get("bill_no") if bill_doc else None)
            or (bill_doc.get("request_no") if bill_doc else None)
            or getattr(bill, "bill_no", None)
        )

        uhid = (bill_doc.get("uhid") if bill_doc else None) or getattr(bill, "uhid", None)

        inpatient_number = (bill_doc.get("inpatient_number") if bill_doc else None) or getattr(bill, "inpatient_number", "") or ""

        room_no = (bill_doc.get("room_no") if bill_doc else None) or getattr(bill, "room_no", "") or ""

        doctor_id = (bill_doc.get("doctor_id") if bill_doc else None) or getattr(bill, "doctor_id", "") or ""

        doctor_name = get_doctor_name_by_id(doctor_id)

        patient_name = get_patient_name_by_uhid(uhid, inpatient_number)

        employee_id = data.get("auth-user-id")
        auth_emp_id = (
            employee_id
            or request.headers.get("User-Id")
            or data.get("employee_id")
            or data.get("changed_by")
            or request.headers.get("auth-user-id")
            or getattr(request.user, "username", "")
            or changed_by
            or ""
        )

        pharmacist_id = data.get("pharmacist_id") or auth_emp_id

        pharmacist_name = get_employee_name_by_id(pharmacist_id) or str(pharmacist_id)

        # Insert edit_history into linked hospital_pharmacybilling items (matching sales_return structure)
        try:
            pb_col = mongo_db["hospital_pharmacybilling"]
            wr_id_val = bill_doc.get("ward_request_id") if bill_doc else None
            edited_by_val = str(auth_emp_id or changed_by or "")
            return_dt_iso = now_dt.isoformat()

            for wr_item in ward_return_particulars:
                ret_iid = str(wr_item.get("item_id") or "").strip()
                ret_batch = str(wr_item.get("batch_number") or "").strip()
                rem_to_record = float(wr_item.get("return_qty") or 0)
                if not ret_iid or rem_to_record <= 0:
                    continue

                item_bill_nos = []
                if is_wr_doc:
                    m_entry = existing_map.get((ret_iid, ret_batch)) or existing_by_id.get(ret_iid)
                    if m_entry and m_entry[1].get("pharmacy_bills"):
                        item_bill_nos = [str(x).strip() for x in m_entry[1].get("pharmacy_bills") if x]

                pb_search_q = {"hospital_code": hospital_code, "branch_code": branch_code, "is_deleted": {"$ne": True}}
                if item_bill_nos:
                    pb_search_q["bill_no"] = {"$in": item_bill_nos}
                elif wr_id_val is not None:
                    pb_search_q["ward_request_id"] = wr_id_val
                elif bill_no:
                    pb_search_q["bill_no"] = str(bill_no).strip()
                else:
                    continue

                pb_docs = list(pb_col.find(pb_search_q).sort("Bill_id", 1))
                for pb_d in pb_docs:
                    if rem_to_record <= 0:
                        break
                    pb_meds = pb_d.get("medicine_particulars") or []
                    # Prefer exact (item_id, batch_number) match first, then item_id fallback
                    candidate_indices = [
                        idx_m for idx_m, mp in enumerate(pb_meds)
                        if isinstance(mp, dict)
                        and str(mp.get("item_id") or "").strip() == ret_iid
                        and (not ret_batch or str(mp.get("batch_number") or "").strip() == ret_batch)
                    ]
                    if not candidate_indices:
                        candidate_indices = [
                            idx_m for idx_m, mp in enumerate(pb_meds)
                            if isinstance(mp, dict) and str(mp.get("item_id") or "").strip() == ret_iid
                        ]

                    for idx_m in candidate_indices:
                        if rem_to_record <= 0:
                            break
                        mp = pb_meds[idx_m]
                        orig_q = _to_float(mp.get("qty") if mp.get("qty") is not None else (mp.get("quantity") if mp.get("quantity") is not None else mp.get("dispatched_qty")), 0.0)
                        prev_ret = sum(
                            _to_float(h.get("return_qty") or h.get("return_quantity"), 0.0)
                            for h in (mp.get("edit_history") or [])
                            if isinstance(h, dict) and h.get("action") in ("sales_return", "ward_return")
                        )
                        avail_on_line = max(0.0, round(orig_q - prev_ret, 4))
                        if avail_on_line <= 0:
                            continue
                        take_q = min(rem_to_record, avail_on_line)
                        history_entry = {
                            "action": "ward_return",
                            "old_qty": float(avail_on_line),
                            "return_qty": float(take_q),
                            "return_bill_no": ward_return_bill_no,
                            "return_date": return_dt_iso,
                            "edited_by": edited_by_val,
                        }
                        pb_col.update_one(
                            {"_id": pb_d["_id"]},
                            {
                                "$push": {f"medicine_particulars.{idx_m}.edit_history": history_entry},
                                "$set": {"lastmodified_by": edited_by_val, "lastmodified_date": now_dt},
                            },
                        )
                        rem_to_record = round(rem_to_record - take_q, 4)
        except Exception as eh_err:
            print(f"[approve_ward_return] edit_history sync error: {eh_err}")

        # Store using Django Model (WardReturnDetails) & Serializer

        ward_return_obj = WardReturnDetails.objects.create(

            ward_return_bill_no=ward_return_bill_no,

            ward_return_bill_date=now_dt,

            created_date=now_dt,

            created_by=str(auth_emp_id) if auth_emp_id else "",

            pharmacist_id=str(pharmacist_id) if pharmacist_id else "",

            branch_code=str(branch_code) if branch_code else "",

            hospital_code=str(hospital_code) if hospital_code else "",

            outlet_code=str(outlet_code) if outlet_code else "",

            bill_no=str(bill_no) if bill_no else "",

            Bill_id=int(bill.Bill_id) if bill and hasattr(bill, "Bill_id") and str(bill.Bill_id).isdigit() else (int(bill_id) if str(bill_id).isdigit() else None),

            uhid=str(uhid) if uhid else "",

            inpatient_number=str(inpatient_number),

            room_no=str(room_no),

            doctor_id=str(doctor_id),

            original_bill_amount=str(original_bill_total),

            return_amount=str(total_return_amount),

            remaining_bill_amount=str(remaining_bill_amount),

            status="Approved",

            medicine_particulars=ward_return_particulars,

        )

        serializer = WardReturnDetailsSerializer(ward_return_obj)
        wr_details_data = dict(serializer.data)
        wr_details_data["patient_name"] = patient_name
        wr_details_data["doctor_name"] = doctor_name
        wr_details_data["pharmacist_name"] = pharmacist_name
        item_ids_for_resp = []
        for mp in (wr_details_data.get("medicine_particulars") or []):
            if isinstance(mp, dict) and mp.get("item_id") is not None:
                item_ids_for_resp.append(mp.get("item_id"))
                if str(mp.get("item_id")).isdigit():
                    item_ids_for_resp.append(int(str(mp.get("item_id"))))
        resp_item_name_map = {}
        if item_ids_for_resp:
            for pi in mongo_db["hospital_pharmacyitem"].find(
                {"item_id": {"$in": list(set(item_ids_for_resp))}},
                {"item_id": 1, "item_name": 1, "_id": 0},
            ):
                resp_item_name_map[str(pi.get("item_id")).strip()] = pi.get("item_name") or ""
        enriched_resp_meds = []
        for mp in (wr_details_data.get("medicine_particulars") or []):
            if isinstance(mp, dict):
                mp_copy = dict(mp)
                iid_str = str(mp_copy.get("item_id") or "").strip()
                mp_copy["item_name"] = resp_item_name_map.get(iid_str) or mp_copy.get("item_name") or ""
                enriched_resp_meds.append(mp_copy)
        wr_details_data["medicine_particulars"] = enriched_resp_meds
        orig_bill_dt = (
            (linked_pb.get("bill_date") or linked_pb.get("created_date")) if linked_pb else None
        ) or (
            (bill_doc.get("bill_date") or bill_doc.get("created_date")) if bill_doc else None
        ) or (
            getattr(bill, "bill_date", None) or getattr(bill, "created_date", None)
        )
        if isinstance(orig_bill_dt, datetime) and orig_bill_dt.tzinfo is None:
            orig_bill_dt = orig_bill_dt.replace(tzinfo=timezone.utc).isoformat()
        elif isinstance(orig_bill_dt, datetime):
            orig_bill_dt = orig_bill_dt.isoformat()
        wr_details_data["bill_date"] = orig_bill_dt

        return Response({

            "success": True,

            "message": "Return request approved successfully",

            "return_bill_no": ward_return_bill_no,

            "ward_return_bill_no": ward_return_bill_no,

            "auth-user-id": str(auth_emp_id) if auth_emp_id else "",

            "employee_id": str(auth_emp_id) if auth_emp_id else "",

            "ward_return_details": wr_details_data

        })

    except Exception as e:

        print(traceback.format_exc())

        return Response({"success": False, "error": str(e)}, status=500)

@api_view(["GET"])

def get_ward_return_details(request):

    try:

        from_date = request.GET.get("from_date")

        to_date = request.GET.get("to_date")

        bill_no = request.GET.get("bill_no")

        uhid = request.GET.get("uhid")

        ward_return_bill_no = request.GET.get("ward_return_bill_no")

        # Query using Django Model (WardReturnDetails)

        qs = WardReturnDetails.objects.all().order_by("-ward_return_bill_date")

        if ward_return_bill_no:

            qs = qs.filter(ward_return_bill_no=ward_return_bill_no)

        if bill_no:

            qs = qs.filter(bill_no=bill_no)

        if uhid:

            qs = qs.filter(uhid=uhid)

        if from_date and to_date:

            try:

                start_dt = timezone.make_aware(datetime.strptime(from_date, "%Y-%m-%d")) if timezone.is_naive(datetime.strptime(from_date, "%Y-%m-%d")) else datetime.strptime(from_date, "%Y-%m-%d")

                end_dt = timezone.make_aware(datetime.strptime(to_date, "%Y-%m-%d") + timedelta(days=1)) if timezone.is_naive(datetime.strptime(to_date, "%Y-%m-%d")) else datetime.strptime(to_date, "%Y-%m-%d") + timedelta(days=1)

                qs = qs.filter(ward_return_bill_date__gte=start_dt, ward_return_bill_date__lt=end_dt)

            except Exception:

                pass

        elif from_date:

            try:

                start_dt = timezone.make_aware(datetime.strptime(from_date, "%Y-%m-%d")) if timezone.is_naive(datetime.strptime(from_date, "%Y-%m-%d")) else datetime.strptime(from_date, "%Y-%m-%d")

                qs = qs.filter(ward_return_bill_date__gte=start_dt)

            except Exception:

                pass

        elif to_date:

            try:

                end_dt = timezone.make_aware(datetime.strptime(to_date, "%Y-%m-%d") + timedelta(days=1)) if timezone.is_naive(datetime.strptime(to_date, "%Y-%m-%d")) else datetime.strptime(to_date, "%Y-%m-%d") + timedelta(days=1)

                qs = qs.filter(ward_return_bill_date__lt=end_dt)

            except Exception:

                pass

        # Serialize using WardReturnDetailsSerializer

        serialized_records = WardReturnDetailsSerializer(qs, many=True).data

        all_item_ids = []
        for r in serialized_records:
            rmeds = r.get("medicine_particulars") or []
            if isinstance(rmeds, str):
                try:
                    import json
                    rmeds = json.loads(rmeds)
                except Exception:
                    rmeds = []
            for m in rmeds:
                if isinstance(m, dict) and m.get("item_id") is not None:
                    all_item_ids.append(m.get("item_id"))
                    if str(m.get("item_id")).isdigit():
                        all_item_ids.append(int(str(m.get("item_id"))))

        pharmacy_item_name_map = {}
        if all_item_ids:
            for pi in mongo_db["hospital_pharmacyitem"].find(
                {"item_id": {"$in": list(set(all_item_ids))}},
                {"item_id": 1, "item_name": 1, "_id": 0},
            ):
                pharmacy_item_name_map[str(pi.get("item_id")).strip()] = pi.get("item_name") or ""

        data = []

        seen_return_nos = set()

        for r in serialized_records:

            ret_no = r.get("ward_return_bill_no")

            if ret_no:

                if ret_no in seen_return_nos:

                    continue

                seen_return_nos.add(ret_no)

            uhid_val = r.get("uhid", "")

            ip_val = r.get("inpatient_number", "")

            pat_name = get_patient_name_by_uhid(uhid_val, ip_val) or r.get("patient_name") or ""

            doc_name = get_doctor_name_by_id(r.get("doctor_id")) or r.get("doctor_name") or ""

            pharm_name = get_employee_name_by_id(r.get("pharmacist_id") or r.get("created_by")) or r.get("pharmacist_name") or ""

            meds = r.get("medicine_particulars") or []

            if isinstance(meds, str):

                try:

                    import json

                    meds = json.loads(meds)

                except Exception:

                    meds = []

            enriched_meds = []
            for m in meds:
                if isinstance(m, dict):
                    m_copy = dict(m)
                    iid_str = str(m_copy.get("item_id") or "").strip()
                    m_copy["item_name"] = pharmacy_item_name_map.get(iid_str) or m_copy.get("item_name") or ""
                    enriched_meds.append(m_copy)
            meds = enriched_meds

            calc_return_amt = sum(float(m.get("return_amount") or (float(m.get("return_qty", 0)) * float(m.get("price", 0)))) for m in meds if isinstance(m, dict))

            saved_return_amt = float(r.get("return_amount") or 0.0)

            return_amt = saved_return_amt if saved_return_amt > 0 else round(calc_return_amt, 2)

            orig_bill_no = r.get("bill_no")

            orig_bill = None

            orig_pb_doc = None

            if orig_bill_no:

                orig_bill = PharmacyBilling.objects.filter(bill_no=orig_bill_no).first()

            if not orig_bill or not getattr(orig_bill, "bill_date", None):
                pb_or_q = []
                if orig_bill_no:
                    pb_or_q.append({"bill_no": orig_bill_no})
                    pb_or_q.append({"request_no": orig_bill_no})
                if r.get("Bill_id") is not None:
                    pb_or_q.append({"ward_request_id": r.get("Bill_id")})
                if pb_or_q:
                    orig_pb_doc = mongo_db["hospital_pharmacybilling"].find_one(
                        {"is_deleted": {"$ne": True}, "$or": pb_or_q},
                        sort=[("Bill_id", -1)],
                    )
                    if orig_pb_doc and orig_pb_doc.get("bill_no"):
                        orig_bill_no = orig_pb_doc.get("bill_no")

            orig_bill_date = (
                (getattr(orig_bill, "bill_date", None) if orig_bill else None)
                or (orig_pb_doc.get("bill_date") if orig_pb_doc else None)
                or (orig_pb_doc.get("created_date") if orig_pb_doc else None)
                or (getattr(orig_bill, "created_date", None) if orig_bill else None)
            )
            if isinstance(orig_bill_date, datetime) and orig_bill_date.tzinfo is None:
                orig_bill_date = orig_bill_date.replace(tzinfo=timezone.utc).isoformat()
            elif isinstance(orig_bill_date, datetime):
                orig_bill_date = orig_bill_date.isoformat()

            orig_amt = float(
                r.get("original_bill_amount")
                or (orig_bill.net_amount if orig_bill else 0.0)
                or (orig_bill.total_amount if orig_bill else 0.0)
                or (orig_pb_doc.get("net_amount") if orig_pb_doc else 0.0)
                or (orig_pb_doc.get("total_amount") if orig_pb_doc else 0.0)
                or 0.0
            )

            if orig_amt <= 0 and orig_pb_doc:
                orig_amt = float(orig_pb_doc.get("net_amount") or orig_pb_doc.get("total_amount") or 0.0)

            if orig_bill and orig_amt <= return_amt and float(orig_bill.net_amount or 0) > 0:

                orig_amt = float(orig_bill.net_amount or 0) + return_amt

            bal_amt = max(0.0, orig_amt - return_amt)

            data.append({

                "ward_return_bill_no": r.get("ward_return_bill_no"),

                "ward_return_bill_date": r.get("ward_return_bill_date"),

                "bill_no": orig_bill_no,

                "Bill_id": (orig_pb_doc.get("Bill_id") if orig_pb_doc else None) or r.get("Bill_id") or (orig_bill.Bill_id if orig_bill else None),

                "uhid": uhid_val,

                "inpatient_number": ip_val or (orig_bill.inpatient_number if orig_bill else "") or (orig_pb_doc.get("inpatient_number") if orig_pb_doc else ""),

                "patient_name": pat_name,

                "room_no": r.get("room_no") or (orig_bill.room_no if orig_bill else "") or (orig_pb_doc.get("room_no") if orig_pb_doc else ""),

                "doctor_name": doc_name or (orig_bill.doctor_id if orig_bill else ""),

                "pharmacist_name": pharm_name,

                "created_by": pharm_name,

                "original_bill_amount": round(orig_amt, 2),

                "return_amount": round(return_amt, 2),

                "balance_amount": round(bal_amt, 2),

                "net_amount": round(bal_amt, 2),

                "status": r.get("status", "Approved"),

                "medicine_particulars": meds,

                "bill_date": orig_bill_date,

            })

        return Response({"success": True, "data": data, "count": len(data)})

    except Exception as e:

        import traceback

        print(traceback.format_exc())

        return Response({"success": False, "error": str(e)}, status=500)

from ..models import CrashCartItem, CrashCartDailyCheck

@api_view(["GET"])

@permission_classes([HasRoleAndDataPermission])

def get_crash_cart_items(request):

    nursing_station = request.GET.get("nursing_station")

    try:

        if nursing_station:

            items = CrashCartItem.objects.filter(nursing_station=nursing_station).order_by('box_category', 'id')

        else:

            items = CrashCartItem.objects.all().order_by('box_category', 'id')

            

        data = [

            {

                "id": item.id,

                "box_category": item.box_category,

                "drug_name": item.drug_name,

                "required_stock": item.required_stock,

            }

            for item in items

        ]

        return Response({"success": True, "data": data})

    except Exception as e:

        return Response({"success": False, "error": str(e)}, status=500)

@api_view(["GET", "POST"])

@permission_classes([HasRoleAndDataPermission])

def save_crash_cart_daily_check(request):

    try:

        if request.method == "GET":

            date_str = request.GET.get("date")

            nursing_station = request.GET.get("nursing_station")

            if not date_str or not nursing_station:

                return Response({"success": False, "error": "Date and Nursing Station are required."}, status=400)

            date_obj = datetime.strptime(date_str, "%Y-%m-%d").date()

            items = CrashCartItem.objects.filter(nursing_station=nursing_station).order_by('box_category', 'id')

            if not items.exists():

                items = CrashCartItem.objects.all().order_by('box_category', 'id')

            checks = CrashCartDailyCheck.objects.filter(

                date=date_obj,

                nursing_station=nursing_station

            )

            checks_dict = {check.item_id: check for check in checks}

            data = []

            for item in items:

                check = checks_dict.get(item.id)

                avail_qty = getattr(check, 'available_qty', None) if check else None

                data.append({

                    "id": item.id,

                    "box_category": item.box_category,

                    "drug_name": item.drug_name,

                    "required_stock": item.required_stock,

                    "available_qty": avail_qty if avail_qty is not None else item.required_stock,

                    "expiry_date": check.expiry_date if check else "",

                    "is_checked": check.is_checked if check else False,

                    "checked_by": check.checked_by if check else "",

                })

            return Response({"success": True, "data": data})

        elif request.method == "POST":

            data = request.data

            date_str = data.get("date")

            nursing_station = data.get("nursing_station")

            checks = data.get("checks", [])

            checked_by = data.get("auth-employee-name", "Nurse")

            if not date_str or not nursing_station:

                return Response({"success": False, "error": "Date and Nursing Station are required."}, status=400)

            date_obj = datetime.strptime(date_str, "%Y-%m-%d").date()

            for check in checks:

                item_id = check.get("item_id")

                expiry_date = check.get("expiry_date", "")

                is_checked = check.get("is_checked", False)

                available_qty = check.get("available_qty")

                item = CrashCartItem.objects.filter(id=item_id).first()

                if not item:

                    continue

                defaults = {

                    "expiry_date": expiry_date,

                    "is_checked": is_checked,

                    "checked_by": checked_by,

                }

                if available_qty is not None:

                    try:

                        defaults["available_qty"] = int(available_qty)

                    except (ValueError, TypeError):

                        defaults["available_qty"] = item.required_stock

                else:

                    defaults["available_qty"] = item.required_stock

                obj, created = CrashCartDailyCheck.objects.update_or_create(

                    date=date_obj,

                    nursing_station=nursing_station,

                    item=item,

                    defaults=defaults

                )

            return Response({"success": True, "message": "Daily check saved successfully."})

    except Exception as e:

        import traceback

        print(traceback.format_exc())

        return Response({"success": False, "error": str(e)}, status=500)

@api_view(["GET"])

@permission_classes([HasRoleAndDataPermission])

def get_crash_cart_monthly_report(request):

    try:

        month = int(request.GET.get("month"))

        year = int(request.GET.get("year"))

        nursing_station = request.GET.get("nursing_station")

        if not month or not year or not nursing_station:

            return Response({"success": False, "error": "Month, Year, and Nursing Station are required."}, status=400)

        # Get all items

        items = CrashCartItem.objects.filter(nursing_station=nursing_station).order_by('box_category', 'id')

        if not items.exists():

            items = CrashCartItem.objects.all().order_by('box_category', 'id')

        

        # Get all checks for the given month and year

        import calendar

        _, last_day = calendar.monthrange(year, month)

        start_date = datetime(year, month, 1).date()

        end_date = datetime(year, month, last_day).date()

        checks = CrashCartDailyCheck.objects.filter(

            nursing_station=nursing_station,

            date__gte=start_date,

            date__lte=end_date,

        )

        # Create a dictionary mapping (item_id, day) -> check

        checks_map = {}

        for check in checks:

            checks_map[(check.item_id, check.date.day)] = {

                "is_checked": check.is_checked,

                "expiry_date": check.expiry_date,

                "available_qty": getattr(check, 'available_qty', None),

                "checked_by": check.checked_by

            }

        report_data = []

        for item in items:

            item_row = {

                "id": item.id,

                "box_category": item.box_category,

                "drug_name": item.drug_name,

                "required_stock": item.required_stock,

                "days": {}

            }

            

            # Populate days

            latest_expiry = ""

            for day in range(1, last_day + 1):

                check = checks_map.get((item.id, day))

                if check:

                    item_row["days"][day] = {

                        "is_checked": check["is_checked"],

                        "available_qty": check["available_qty"] if check["available_qty"] is not None else item.required_stock,

                        "checked_by": check["checked_by"]

                    }

                    if check["expiry_date"]:

                        latest_expiry = check["expiry_date"]

                else:

                    item_row["days"][day] = None

            item_row["expiry_date"] = latest_expiry

            report_data.append(item_row)

        return Response({"success": True, "data": report_data})

    except Exception as e:

        import traceback

        print(traceback.format_exc())

        return Response({"success": False, "error": str(e)}, status=500)

@api_view(["GET"])

@permission_classes([HasRoleAndDataPermission])

def get_ward_bill_types(request):

    """

    Dedicated endpoint for Ward Management (Nursing Station) bill types.

    Decoupled from cashier outlet filtering; returns only bill types configured

    for Ward Management modules (ward_medicine, ward_lab, ward_radiology).

    Accepts optional ?module=medicine | lab | radiology

    """

    client = None

    try:

        mongo_uri = os.getenv("GLOBAL_DB_HOST")

        client = MongoClient(mongo_uri)

        db = client["HMS"]

        collection = db["hospital_billtype"]

        module = (request.GET.get("module") or "").strip().lower()
        customer_type = (request.GET.get("customer_type") or "").strip().lower()

        query = {"is_active": True}

        if customer_type == "general" and module != "lab":
            query["IP_billType"] = {"$nin": [True, "true", 1]}

        if module in ["medicine", "pharma", "pharmacy"]:

            query["ward_medicine"] = True

        elif module == "lab":

            query["ward_lab"] = True

        elif module in ["radiology", "rad", "scan"]:

            query["ward_radiology"] = True

        else:

            query["$or"] = [

                {"ward_medicine": True},

                {"ward_lab": True},

                {"ward_radiology": True},

                {"ward_request": True}

            ]

        # Hospital / Branch scoping if provided

        branch_code = request.data.get("auth-branch-code")

        hospital_code = request.data.get("auth-hospital-code")

        if hospital_code and hospital_code != "system":

            query["hospital_code"] = hospital_code

        if branch_code and branch_code != "system":

            query["branch_code"] = branch_code

        bill_types = list(collection.find(

            query,

            {

                "_id": 0,

                "bill_type": 1,

                "bill_name": 1,

                "billTypeNo": 1,

                "outlet_code": 1,

                "is_allowDiscount": 1,

                "ward_medicine": 1,

                "ward_lab": 1,

                "ward_radiology": 1,

                "ward_request": 1,

                "IP_billType": 1,

            }

        ).sort("bill_name", 1))

        return Response({

            "success": True,

            "billTypes": bill_types,

            "count": len(bill_types)

        }, status=200)

    except Exception as e:

        import traceback

        print(traceback.format_exc())

        return Response({"success": False, "error": str(e)}, status=500)

    finally:

        if client:

            client.close()

@api_view(["GET", "POST"])
@permission_classes([HasRoleAndDataPermission])
def get_nursing_station_pharmacy_stock(request):
    """
    Dedicated endpoint for Nursing Station / Ward Management to fetch and search pharmacy medicine stock.
    Decoupled from cashier/nurse outlet data restrictions so wards (e.g. MAIN BLOCK OLET003)
    can freely view, search, and request medicine stock from pharmacy stock outlets (e.g. IP PHARMACY OLET001).

    Query parameters / body payload:
    - search / q: Search string (item_name, generic, brand, or item_id)
    - outlet_code: Target pharmacy stock outlet (default: 'OLET001'). If a non-stock ward outlet
                   (such as OLET003 or OLET004) is passed, automatically resolves to 'OLET001'.
                   Can also pass 'ALL' to search across all active pharmacy stock outlets.
    - include_zero_stock: If true, include items with 0 available stock (default: false).
    - limit: Max records to return (default: 80 for search, 100 for empty search).
    """
    client = None
    try:
        data = request.data if isinstance(getattr(request, "data", None), dict) else {}

        # Scoping
        hospital_code = (
            request.GET.get("hospital_code")
            or request.headers.get("Hospital-Code")
            or data.get("auth-hospital-code")
            or "SH001"
        )
        branch_code = (
            request.GET.get("branch_code")
            or request.headers.get("Branch-Code")
            or data.get("auth-branch-code")
            or "SHB001"
        )

        # Target pharmacy outlet resolution (bill_type -> hospital_billtype.outlet_code takes precedence)
        raw_bill_type = (
            request.GET.get("bill_type")
            or data.get("bill_type")
            or ""
        )
        raw_outlet = (
            request.GET.get("outlet_code")
            or request.GET.get("outlet")
            or data.get("outlet_code")
            or ""
        ).strip()

        search_query = (
            request.GET.get("search")
            or request.GET.get("q")
            or data.get("search")
            or ""
        ).strip()

        include_zero = str(
            request.GET.get("include_zero_stock")
            or data.get("include_zero_stock")
            or "false"
        ).lower() in ("true", "1", "yes")

        limit_val = int(request.GET.get("limit") or data.get("limit") or (80 if search_query else 100))

        mongo_uri = os.getenv("GLOBAL_DB_HOST")
        client = MongoClient(mongo_uri)
        db = client["HMS"]

        resolved_bill_outlet = ""
        if str(raw_bill_type).strip() != "":
            bt_candidates = [str(raw_bill_type).strip()]
            try:
                bt_candidates.append(int(str(raw_bill_type).strip()))
            except (ValueError, TypeError):
                pass
            bt_doc = db["hospital_billtype"].find_one(
                {"bill_type": {"$in": bt_candidates}, "is_active": True},
                {"outlet_code": 1, "_id": 0}
            )
            if bt_doc and bt_doc.get("outlet_code"):
                resolved_bill_outlet = str(bt_doc.get("outlet_code")).strip()

        effective_outlet = resolved_bill_outlet or raw_outlet
        if not effective_outlet:
            target_outlet = "OLET001"
        elif effective_outlet.upper() == "ALL":
            target_outlet = None  # Match all active stock outlets
        else:
            target_outlet = effective_outlet

        outlet_name = "ALL OUTLETS"
        if target_outlet:
            outlet_doc = db["hospital_outlets"].find_one(
                {"outlet_code": target_outlet},
                {"outlet_name": 1, "_id": 0}
            )
            outlet_name = (outlet_doc or {}).get("outlet_name") or target_outlet

        def to_num(val, default=0.0):
            if val is None:
                return default
            if hasattr(val, "to_decimal"):
                return float(val.to_decimal())
            try:
                return float(val)
            except Exception:
                return default

        def format_date(dt):
            if not dt:
                return "-"
            if isinstance(dt, (datetime, date)):
                return dt.strftime("%Y-%m-%d")
            s = str(dt).strip()
            if "T" in s:
                return s.split("T")[0]
            return s[:10]

        matching_item_ids = None
        item_priority_map = {}

        if search_query:
            pre_stock_scope = {}
            if hospital_code and hospital_code != "system":
                pre_stock_scope["hospital_code"] = hospital_code
            if branch_code and branch_code != "system":
                pre_stock_scope["branch_code"] = branch_code
            if target_outlet:
                pre_stock_scope["outlet_code"] = target_outlet
            else:
                pre_stock_scope["outlet_code"] = {"$in": ["OLET001", "OLET002"]}
            if not include_zero:
                pre_stock_scope["total_stock"] = {"$gt": 0}

            outlet_item_ids = db["hospital_pharmacystock"].distinct("item_id", pre_stock_scope)
            if not outlet_item_ids:
                return Response({
                    "success": True,
                    "count": 0,
                    "target_outlet": target_outlet or "ALL",
                    "outlet_name": outlet_name,
                    "data": []
                }, status=200)

            item_match_base = {
                "is_active": True,
                "is_blocked": False,
                "item_id": {"$in": outlet_item_ids}
            }
            if target_outlet == "OLET001":
                item_match_base["IP_available"] = True
            elif target_outlet == "OLET002":
                item_match_base["OP_available"] = True
            if hospital_code and hospital_code != "system":
                item_match_base["hospital_code"] = hospital_code
            if branch_code and branch_code != "system":
                item_match_base["branch_code"] = branch_code

            def make_tok_reg(token):
                t = re.escape(token)
                if len(token) <= 3 and token.isalpha():
                    # e.g. 'ns' -> 'n[\.\s\-]?s', 'rl' -> 'r[\.\s\-]?l'
                    return r"[\.\s\-]?" .join(list(token))
                return t

            # Split query into keywords/tokens by spaces, commas, dashes, slashes
            words = [w for w in re.split(r'[\s,\-_/]+', search_query.strip()) if w]
            token_conds = []
            for w in words:
                tok_reg = make_tok_reg(w)
                cond = [
                    {"item_name": {"$regex": tok_reg, "$options": "i"}},
                    {"brand_name": {"$regex": tok_reg, "$options": "i"}},
                    {"chemical_composition": {"$regex": tok_reg, "$options": "i"}}
                ]
                if w.isdigit():
                    cond.append({"item_id": int(w)})
                token_conds.append({"$or": cond})

            match_query = {**item_match_base}
            if token_conds:
                match_query["$and"] = token_conds

            # Fetch matching items from catalog
            matched_items = list(db["hospital_pharmacyitem"].find(
                match_query,
                {
                    "item_id": 1,
                    "item_name": 1,
                    "brand_name": 1,
                    "chemical_composition": 1,
                    "category": 1,
                    "IP_shelf_no": 1,
                    "IP_rack_no": 1,
                    "OP_shelf_no": 1,
                    "OP_rack_no": 1,
                    "G_shelf_no": 1,
                    "G_rack_no": 1,
                    "reorder_level": 1,
                    "high_risk": 1,
                    "_id": 0
                }
            ).limit(400))

            if not matched_items:
                return Response({
                    "success": True,
                    "count": 0,
                    "target_outlet": target_outlet or "ALL",
                    "outlet_name": outlet_name,
                    "data": []
                }, status=200)

            # Prioritize matches
            escaped_full = re.escape(search_query)
            clean_search_compact = re.sub(r'[^a-zA-Z0-9]', '', search_query.lower())

            found_ordered_ids = []
            for it in matched_items:
                iid = it.get("item_id")
                if iid is None:
                    continue
                name = str(it.get("item_name") or "").lower()
                clean_name_compact = re.sub(r'[^a-zA-Z0-9]', '', name)

                # Priority scoring:
                # 0: exact name starts with search or compact exact prefix
                # 1: whole query phrase substring in name
                # 2: all words appear in name
                # 3: brand name or composition match
                if name.startswith(search_query.lower()) or (clean_search_compact and clean_name_compact.startswith(clean_search_compact)):
                    prio = 0
                elif re.search(escaped_full, name, re.IGNORECASE):
                    prio = 1
                elif all(re.search(make_tok_reg(w), name, re.IGNORECASE) for w in words):
                    prio = 2
                else:
                    prio = 3

                item_priority_map[iid] = prio
                found_ordered_ids.append(iid)

            matching_item_ids = found_ordered_ids

        # Build Stock match stage
        stock_match = {}
        if hospital_code and hospital_code != "system":
            stock_match["hospital_code"] = hospital_code
        if branch_code and branch_code != "system":
            stock_match["branch_code"] = branch_code

        if target_outlet:
            stock_match["outlet_code"] = target_outlet
        else:
            stock_match["outlet_code"] = {"$in": ["OLET001", "OLET002"]}

        if matching_item_ids is not None:
            stock_match["item_id"] = {"$in": matching_item_ids}

        if not include_zero:
            stock_match["total_stock"] = {"$gt": 0}

        stock_limit = max(limit_val * 4, 300) if search_query else limit_val
        raw_stocks = list(db["hospital_pharmacystock"].find(stock_match).sort([("total_stock", -1), ("expiry_date", 1)]).limit(stock_limit))

        # If search was empty, fetch item details for these stocks
        if not search_query:
            stock_item_ids = list({s.get("item_id") for s in raw_stocks if s.get("item_id") is not None})
            item_match_base = {
                "is_active": True,
                "is_blocked": False,
                "item_id": {"$in": stock_item_ids}
            }
            if target_outlet == "OLET001":
                item_match_base["IP_available"] = True
            elif target_outlet == "OLET002":
                item_match_base["OP_available"] = True
            if hospital_code and hospital_code != "system":
                item_match_base["hospital_code"] = hospital_code
            if branch_code and branch_code != "system":
                item_match_base["branch_code"] = branch_code

            matched_items = list(db["hospital_pharmacyitem"].find(
                item_match_base,
                {
                    "item_id": 1,
                    "item_name": 1,
                    "brand_name": 1,
                    "category": 1,
                    "IP_shelf_no": 1,
                    "IP_rack_no": 1,
                    "OP_shelf_no": 1,
                    "OP_rack_no": 1,
                    "G_shelf_no": 1,
                    "G_rack_no": 1,
                    "reorder_level": 1,
                    "high_risk": 1,
                    "_id": 0
                }
            ))

        item_map = {it.get("item_id"): it for it in matched_items if it.get("item_id") is not None}

        results = []
        for r in raw_stocks:
            iid = r.get("item_id")
            if iid not in item_map:
                continue

            item_info = item_map[iid]
            outlet = r.get("outlet_code", "OLET001")

            total_st = to_num(r.get("total_stock"))
            sold_q = to_num(r.get("sold_quantity"))
            trans_q = to_num(r.get("transferred_out_quantity"))
            grn_q = to_num(r.get("grn_return_quantity"))
            block_q = to_num(r.get("blocked_quantity"))
            sales_ret = to_num(r.get("sales_return_quantity"))
            avail_stock = total_st - (sold_q + trans_q + grn_q + block_q) + sales_ret

            if not include_zero and avail_stock <= 0:
                continue

            shelf = item_info.get("IP_shelf_no", "") if outlet == "OLET001" else item_info.get("OP_shelf_no", item_info.get("G_shelf_no", ""))
            rack = item_info.get("IP_rack_no", "") if outlet == "OLET001" else item_info.get("OP_rack_no", item_info.get("G_rack_no", ""))

            mrp_val = to_num(r.get("mrp") or r.get("Selling_Price"))
            selling_price_val = to_num(r.get("Selling_Price") or r.get("mrp"))
            reorder_val = to_num(item_info.get("reorder_level"))

            results.append({
                "id": f"{iid}_{r.get('batch_number')}",
                "stock_id": r.get("stock_id") or r.get("id"),
                "item_id": iid,
                "item_name": item_info.get("item_name") or f"Item {iid}",
                "name": item_info.get("item_name") or f"Item {iid}",
                "batch_number": r.get("batch_number") or "",
                "expiry_date": format_date(r.get("expiry_date")),
                "mrp": mrp_val,
                "Selling_Price": selling_price_val,
                "price": selling_price_val or mrp_val,
                "total_stock": total_st,
                "available_stock": avail_stock,
                "outlet_code": outlet,
                "shelf_no": shelf,
                "rack_no": rack,
                "category": item_info.get("category"),
                "reorder_level": reorder_val,
                "is_low_stock": avail_stock <= reorder_val,
                "high_risk": bool(item_info.get("high_risk", False))
            })

        if search_query:
            results.sort(key=lambda x: (
                item_priority_map.get(x.get("item_id"), 99),
                0 if (x.get("available_stock") or 0) > 0 else 1,
                str(x.get("item_name", "")).lower(),
                x.get("expiry_date", "")
            ))
            results = results[:limit_val]

        return Response({
            "success": True,
            "count": len(results),
            "target_outlet": target_outlet or "ALL",
            "outlet_name": outlet_name,
            "data": results
        }, status=200)

    except Exception as e:
        import traceback
        print(traceback.format_exc())
        return Response({"success": False, "error": str(e)}, status=500)
    finally:
        if client:
            client.close()

