import os
import re
import datetime
import gridfs
from bson.objectid import ObjectId
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.utils import timezone
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework import status
from pymongo import MongoClient

from pyauth.auth import HasRoleAndDataPermission
from ..models import MRD, Admission, Patient, Summary


def _get_db():
    client = MongoClient(os.getenv("GLOBAL_DB_HOST"))
    return client["HMS"]


IST_TZ = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _to_ist_datetime(val):
    """
    Parse a datetime or ISO datetime string and convert it to IST (+05:30).
    Naive datetimes and naive ISO strings are treated as UTC (MongoDB ISODate).
    Returns None for empty values or pure date-only values (YYYY-MM-DD).
    """
    if not val:
        return None
    if isinstance(val, datetime.datetime):
        dt = val
    elif isinstance(val, datetime.date):
        return None
    elif isinstance(val, str):
        s = val.strip()
        if not s or _DATE_ONLY_RE.match(s):
            return None
        try:
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            dt = datetime.datetime.fromisoformat(s)
        except Exception:
            return None
    else:
        return None

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(IST_TZ)


def _format_datetime(dt):
    if not dt:
        return ""
    ist_dt = _to_ist_datetime(dt)
    if ist_dt is not None:
        return ist_dt.isoformat()
    if isinstance(dt, datetime.date):
        return dt.isoformat()
    if isinstance(dt, str):
        return dt.strip()
    return str(dt)


def _format_date(d):
    if not d:
        return ""
    ist_dt = _to_ist_datetime(d)
    if ist_dt is not None:
        return ist_dt.date().isoformat()
    if isinstance(d, datetime.date):
        return d.isoformat()
    if isinstance(d, str):
        return d.strip().split("T")[0]
    return str(d)


def _format_summary_dod(dod_val, dod_time_val=None):
    """
    Format Summary.dod (and optional Summary.dodTime) into an ISO date or IST datetime string.
    Returns (combined_str, date_only_str).
    """
    date_str = _format_date(dod_val)
    if not date_str:
        return "", ""

    time_str = ""
    if dod_time_val:
        if isinstance(dod_time_val, datetime.datetime):
            time_str = dod_time_val.strftime("%H:%M:%S")
        elif isinstance(dod_time_val, datetime.time):
            time_str = dod_time_val.strftime("%H:%M:%S")
        elif isinstance(dod_time_val, str):
            raw_t = dod_time_val.strip()
            if "T" in raw_t:
                raw_t = raw_t.split("T", 1)[1]
            raw_t = raw_t.rstrip("Z").split("+")[0].split(".")[0].strip()
            m = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$", raw_t)
            if m:
                hh = int(m.group(1))
                mm = int(m.group(2))
                ss = int(m.group(3) or 0)
                if 0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59:
                    time_str = f"{hh:02d}:{mm:02d}:{ss:02d}"

    if time_str:
        return f"{date_str}T{time_str}+05:30", date_str
    return date_str, date_str


def _resolve_doctor_map(db, doc_ids=None):
    """
    Build a comprehensive mapping of doctor_id / employeeId -> doctor name
    from Global['backend_diagnostics_profile'] and HMS['hospital_doctormaster'].
    """
    doc_map = {}
    clean_ids = list(set(str(d).strip() for d in (doc_ids or []) if d and str(d).strip()))

    # 1. Look up in Global['backend_diagnostics_profile'] by employeeId
    try:
        mongo_host = os.getenv("GLOBAL_DB_HOST")
        global_db_name = "Global"
        client = MongoClient(mongo_host)
        global_db = client[global_db_name]

        profile_query = {}
        if clean_ids:
            profile_query = {"employeeId": {"$in": clean_ids}}

        cursor = global_db["backend_diagnostics_profile"].find(
            profile_query,
            {"employeeId": 1, "employeeName": 1, "firstName": 1, "lastName": 1, "name": 1, "_id": 0}
        )
        for doc in cursor:
            e_id = str(doc.get("employeeId") or "").strip()
            name = (
                doc.get("employeeName")
                or doc.get("name")
                or f"{doc.get('firstName', '')} {doc.get('lastName', '')}"
            ).strip()
            if e_id and name:
                doc_map[e_id] = name
    except Exception as e:
        print(f"[MRD] Profile lookup error: {e}")

    # 2. Look up in HMS['hospital_doctormaster']
    try:
        doc_query = {}
        if clean_ids:
            doc_query = {"$or": [{"doctor_id": {"$in": clean_ids}}, {"employeeId": {"$in": clean_ids}}]}

        doctors = list(db["hospital_doctormaster"].find(doc_query, {"doctor_id": 1, "employeeId": 1, "doctorName": 1, "firstName": 1, "lastName": 1}))
        for d in doctors:
            d_id = str(d.get("doctor_id") or d.get("employeeId") or "").strip()
            name = (d.get("doctorName") or f"{d.get('firstName', '')} {d.get('lastName', '')}").strip()
            if d_id and name:
                if d_id not in doc_map or not doc_map[d_id]:
                    doc_map[d_id] = name
    except Exception as e:
        print(f"[MRD] Doctormaster lookup error: {e}")

    return doc_map


def _build_room_resolver(all_rooms):
    """
    Build a fast lookup resolver from hospital_room documents to resolve
    room_number -> {room_number, room_category, block, nursing_station}.
    """
    def _clean_key(s):
        return re.sub(r'[^A-Z0-9]', '', str(s or '').upper())

    def _extract_num(s):
        nums = re.findall(r'\d+', str(s or ''))
        return int(nums[-1]) if nums else None

    exact_map = {}
    clean_map = {}
    num_map = {}
    scoped_exact_map = {}

    for r in all_rooms:
        r_num = str(r.get("room_number") or "").strip()
        if not r_num:
            continue
        h_code = str(r.get("hospital_code") or "").strip()
        b_code = str(r.get("branch_code") or "").strip()
        if h_code or b_code:
            scoped_exact_map[(h_code, b_code, r_num)] = r
            scoped_exact_map[(h_code, b_code, r_num.upper())] = r

        # Prefer active room entries if duplicate room_number exists
        is_act = r.get("is_active", True) is not False
        if r_num not in exact_map or is_act:
            exact_map[r_num] = r
            exact_map[r_num.upper()] = r

        ck = _clean_key(r_num)
        if ck and (ck not in clean_map or is_act):
            clean_map[ck] = r

        ps = re.sub(r'^(TS|SR|RM|ROOM|BED|W|WD|SUT|MICU|SICU|NICU|3S|QS|KS|PS)[\s\-_]*', '', r_num, flags=re.IGNORECASE).strip()
        if ps:
            ck_ps = _clean_key(ps)
            if ck_ps and ck_ps not in clean_map:
                clean_map[ck_ps] = r

        n = _extract_num(r_num)
        if n is not None and (n not in num_map or is_act):
            num_map[n] = r

    def resolve_room(adm_room, hospital_code="", branch_code=""):
        if not adm_room:
            return None
        s = str(adm_room).strip()
        s_clean = re.sub(r'(?i)^room\s*', '', s).strip()
        candidate = re.split(r'\||/|\bbed\b', s_clean, flags=re.I)[0].strip() or s_clean

        h_c = str(hospital_code or "").strip()
        b_c = str(branch_code or "").strip()
        if h_c or b_c:
            for key in (s, s.upper(), candidate, candidate.upper()):
                if (h_c, b_c, key) in scoped_exact_map:
                    return scoped_exact_map[(h_c, b_c, key)]

        for key in (s, s.upper(), candidate, candidate.upper()):
            if key in exact_map:
                return exact_map[key]

        ck = _clean_key(candidate)
        if ck in clean_map:
            return clean_map[ck]

        ps = re.sub(r'^(TS|SR|RM|ROOM|BED|W|WD|SUT|MICU|SICU|NICU|3S|QS|KS|PS)[\s\-_]*', '', candidate, flags=re.IGNORECASE).strip()
        if ps:
            ck_ps = _clean_key(ps)
            if ck_ps in clean_map:
                return clean_map[ck_ps]

        n = _extract_num(candidate)
        if n is not None and n in num_map:
            return num_map[n]
        return None

    return resolve_room


@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def mrd_discharged_files(request):
    """
    List all discharged patient files where is_discharged=True strictly from hospital_admission.
    Combines with the MRD tracking model (Pending, Received, Scanned) and Nurse/Doctor error fields.
    """
    try:
        db = _get_db()
        status_filter          = request.GET.get("status", "All").strip()
        from_date_str          = request.GET.get("from_date", "").strip()
        to_date_str            = request.GET.get("to_date", "").strip()
        search_query           = request.GET.get("q", "").strip().lower()
        customer_type_filter   = (request.GET.get("customer_type") or request.GET.get("patient_type") or "All").strip()
        company_name_filter    = request.GET.get("company_name", "All").strip()
        ward_filter            = request.GET.get("ward", "All").strip()
        nursing_station_filter = request.GET.get("nursing_station", "All").strip()

        # 1. Date range filter for MongoDB (IST +05:30 boundaries converted to UTC)
        date_conditions = []
        if from_date_str or to_date_str:
            try:
                from_d = datetime.datetime.strptime(from_date_str[:10], "%Y-%m-%d").date() if from_date_str else None
                to_d = datetime.datetime.strptime(to_date_str[:10], "%Y-%m-%d").date() if to_date_str else None

                # Widen lower bound by 1 day on discharge_date string so UTC-dated strings
                # whose IST timestamp falls into [from_d, to_d] are fetched; exact IST filter runs below.
                str_cond = {}
                if from_d:
                    str_cond["$gte"] = (from_d - datetime.timedelta(days=1)).isoformat()
                if to_d:
                    str_cond["$lte"] = to_d.isoformat()
                if str_cond:
                    date_conditions.append({"discharge_date": str_cond})

                dt_cond = {}
                if from_d:
                    dt_cond["$gte"] = datetime.datetime.combine(from_d, datetime.time.min) - datetime.timedelta(hours=5, minutes=30)
                if to_d:
                    dt_cond["$lt"] = datetime.datetime.combine(to_d + datetime.timedelta(days=1), datetime.time.min) - datetime.timedelta(hours=5, minutes=30)

                if dt_cond:
                    date_conditions.append({"dischargeDateTime": dt_cond})
                    date_conditions.append({"lastmodified_date": dt_cond})

                # Also match admissions whose Summary.dod falls within [from_d, to_d]
                summary_table = Summary._meta.db_table or "hospital_summary"
                sum_or = []
                sum_dt_cond = {}
                if from_d:
                    sum_dt_cond["$gte"] = datetime.datetime.combine(from_d - datetime.timedelta(days=1), datetime.time.min)
                if to_d:
                    sum_dt_cond["$lt"] = datetime.datetime.combine(to_d + datetime.timedelta(days=2), datetime.time.min)
                if sum_dt_cond:
                    sum_or.append({"dod": sum_dt_cond})

                sum_str_cond = {}
                if from_d:
                    sum_str_cond["$gte"] = (from_d - datetime.timedelta(days=1)).isoformat()
                if to_d:
                    sum_str_cond["$lte"] = (to_d + datetime.timedelta(days=1)).isoformat() + "~"
                if sum_str_cond:
                    sum_or.append({"dod": sum_str_cond})

                if sum_or:
                    sum_ips = [
                        str(s.get("ipNo")).strip()
                        for s in db[summary_table].find(
                            {"is_active": {"$ne": False}, "$or": sum_or},
                            {"ipNo": 1, "_id": 0},
                        )
                        if s.get("ipNo")
                    ]
                    if sum_ips:
                        date_conditions.append({"ipNumber": {"$in": sum_ips}})
            except Exception as e:
                print(f"[MRD] Date parse error: {e}")

        adm_query = {
            "is_discharged": True,
            "is_cancelled": {"$ne": True}
        }
        if date_conditions:
            adm_query["$or"] = date_conditions

        # Projection to load only necessary fields (drastically reduces payload and memory)
        adm_projection = {
            "_id": 1,
            "ipNumber": 1,
            "uhid": 1,
            "patient_name": 1,
            "age": 1,
            "gender": 1,
            "consultingDoctor": 1,
            "admittingDoctor": 1,
            "primary_doctor": 1,
            "doctor": 1,
            "admissionDateTime": 1,
            "discharge_date": 1,
            "dischargeDateTime": 1,
            "lastmodified_date": 1,
            "created_date": 1,
            "created_by": 1,
            "lastmodified_by": 1,
            "room_details": 1,
            "roomShitingDetails": 1,
            "room_category": 1,
            "ward_status": 1,
            "hospital_code": 1,
            "branch_code": 1,
            "company_code": 1,
            "insurance_id": 1,
            "insuranceProviderCode": 1,
            "customer_type": 1,
            "customerType": 1,
            "insurance_company": 1,
            "insuranceCompanyName": 1,
            "company_name": 1,
            "companyName": 1,
        }

        adm_cursor = db["hospital_admission"].find(adm_query, adm_projection).sort("_id", -1)
        if not (from_date_str or to_date_str or search_query):
            # Safe limit if All Time is queried with no dates or search
            adm_cursor = adm_cursor.limit(1000)
        admissions = list(adm_cursor)

        # 2. Fetch MRD records (targeted by matching IP numbers when filtered)
        ip_list = [str(a.get("ipNumber") or "").strip() for a in admissions if a.get("ipNumber")]
        mrd_query = {"is_active": {"$ne": False}}
        if ip_list and (from_date_str or to_date_str):
            mrd_query["ip_no"] = {"$in": ip_list}
        mrd_records = list(db["hospital_mrd"].find(mrd_query))
        mrd_map = {str(m.get("ip_no", "")).strip(): m for m in mrd_records if m.get("ip_no")}

        # 2b. Batch fetch Summary records (DOD & DOD Time) from Summary model collection
        summary_table = Summary._meta.db_table or "hospital_summary"
        summary_map = {}
        if ip_list:
            summary_docs = list(db[summary_table].find(
                {"ipNo": {"$in": ip_list}, "is_active": {"$ne": False}},
                {"ipNo": 1, "dod": 1, "dodTime": 1, "_id": 0},
            ))
            for sm in summary_docs:
                s_ip = str(sm.get("ipNo") or "").strip()
                if not s_ip:
                    continue
                if s_ip not in summary_map or (sm.get("dod") and not summary_map[s_ip].get("dod")):
                    summary_map[s_ip] = sm

        # 3. Doctor lookup map based on employeeId
        doc_ids = set()
        for a in admissions:
            d = a.get("consultingDoctor") or a.get("admittingDoctor") or a.get("primary_doctor") or a.get("doctor")
            if d:
                doc_ids.add(str(d).strip())

        doc_map = _resolve_doctor_map(db, doc_ids)

        # 3b. Batch resolve insurance / company names from hospital_insuranceprovider
        raw_company_codes = set()
        for a in admissions:
            c_code = str(a.get("company_code") or a.get("insurance_id") or a.get("insuranceProviderCode") or "").strip()
            if c_code:
                raw_company_codes.add(c_code)

        ins_map = {}
        if raw_company_codes:
            ins_docs = list(db["hospital_insuranceprovider"].find(
                {"$or": [
                    {"company_code": {"$in": list(raw_company_codes)}},
                    {"company_name": {"$in": list(raw_company_codes)}},
                ]},
                {"company_code": 1, "company_name": 1, "_id": 0}
            ))
            for idoc in ins_docs:
                c_code = str(idoc.get("company_code") or "").strip()
                c_name = str(idoc.get("company_name") or "").strip()
                if c_code:
                    ins_map[c_code] = c_name or c_code
                    ins_map[c_code.upper()] = c_name or c_code
                if c_name:
                    ins_map[c_name] = c_name

        # 3c. Batch fetch hospital_room to resolve nursing_station and room_category (ward)
        all_rooms = list(db["hospital_room"].find(
            {},
            {"_id": 0, "room_number": 1, "room_category": 1, "block": 1, "nursing_station": 1, "hospital_code": 1, "branch_code": 1, "is_active": 1}
        ))
        resolve_room = _build_room_resolver(all_rooms)

        # 4. Collect unique UHIDs for patient details lookup with projection
        all_uhids = list({str(a.get("uhid")).strip() for a in admissions if a.get("uhid")})
        patient_map = {}
        if all_uhids:
            patient_docs = list(db["hospital_patient"].find(
                {"uhid": {"$in": all_uhids}},
                {"uhid": 1, "firstName": 1, "lastName": 1, "age": 1, "gender": 1, "mobilePhone": 1, "mobile_number": 1, "_id": 0}
            ))
            for p in patient_docs:
                u = str(p.get("uhid", "")).strip()
                p_name = f"{p.get('firstName', '')} {p.get('lastName', '')}".strip()
                patient_map[u] = {
                    "patient_name": p_name,
                    "age": p.get("age"),
                    "gender": p.get("gender"),
                    "mobile": p.get("mobilePhone") or p.get("mobile_number") or "",
                }

        # 5. Build records list from hospital_admission
        all_records = []
        counts = {
            "total": 0,
            "pending": 0,
            "received": 0,
            "scanned": 0,
            "has_error": 0,
            "resolved_error": 0,
        }


        for adm in admissions:
            ip_no = str(adm.get("ipNumber") or "").strip()
            if not ip_no:
                continue

            uhid = str(adm.get("uhid") or "").strip()
            p_info = patient_map.get(uhid, {})

            # Doctor resolution: get employee name from profile by employeeId
            doc_id = str(adm.get("consultingDoctor") or adm.get("admittingDoctor") or adm.get("primary_doctor") or adm.get("doctor") or "").strip()
            doc_name = doc_map.get(doc_id) or doc_id or "N/A"


            # Room / Ward / Nursing Station resolution
            room_details = adm.get("room_details") or []
            room_shiftings = adm.get("roomShitingDetails") or []
            room_no = ""
            adm_room_cat = str(adm.get("room_category") or "").strip()
            adm_ward_name = ""

            if isinstance(room_shiftings, list) and len(room_shiftings) > 0:
                active_s = next((s for s in reversed(room_shiftings) if isinstance(s, dict) and s.get("is_roomActive")), None)
                if not active_s and isinstance(room_shiftings[-1], dict):
                    active_s = room_shiftings[-1]
                if active_s:
                    room_no = str(active_s.get("newRoomNo") or active_s.get("roomNo") or "").strip()
                    adm_room_cat = str(
                        active_s.get("newRoomCategory")
                        or active_s.get("roomCategory")
                        or active_s.get("room_category")
                        or adm_room_cat
                    ).strip()
                    adm_ward_name = str(active_s.get("wardName") or "").strip()

            if not room_no and isinstance(room_details, list) and len(room_details) > 0:
                active_r = next((r for r in reversed(room_details) if isinstance(r, dict) and r.get("is_roomActive")), None)
                if not active_r and isinstance(room_details[-1], dict):
                    active_r = room_details[-1]
                if active_r:
                    room_no = str(active_r.get("roomNo") or "").strip()
                    if not adm_room_cat:
                        adm_room_cat = str(active_r.get("room_category") or active_r.get("roomCategory") or "").strip()
                    if not adm_ward_name:
                        adm_ward_name = str(active_r.get("wardName") or "").strip()

            room_doc = resolve_room(
                room_no,
                hospital_code=adm.get("hospital_code") or "",
                branch_code=adm.get("branch_code") or "",
            )
            nursing_station = str(room_doc.get("nursing_station") or "").strip() if room_doc else ""
            room_category = str((room_doc.get("room_category") if room_doc else "") or adm_room_cat).strip()
            block_name = str(room_doc.get("block") or "").strip() if room_doc else ""
            ward_name = adm_ward_name or room_category

            # Resolve Date of Discharge (DOD) from Summary model first, fallback to Admission discharge datetime
            sm_doc = summary_map.get(ip_no) or {}
            summary_dod_formatted, summary_dod_date = _format_summary_dod(
                sm_doc.get("dod"),
                sm_doc.get("dodTime"),
            )
            adm_discharge_dt = adm.get("dischargeDateTime") or adm.get("discharge_date") or adm.get("lastmodified_date") or adm.get("admissionDateTime")
            final_discharge_date = summary_dod_formatted or _format_datetime(adm_discharge_dt)

            # Patient Type & Company Name (strictly from admission + insurance provider lookup)
            customer_type = str(adm.get("customer_type") or adm.get("customerType") or "General").strip() or "General"
            is_general = customer_type.upper() == "GENERAL"
            company_code = "" if is_general else str(adm.get("company_code") or adm.get("insurance_id") or adm.get("insuranceProviderCode") or "").strip()
            raw_company_name = "" if is_general else str(
                adm.get("insurance_company")
                or adm.get("insuranceCompanyName")
                or adm.get("company_name")
                or adm.get("companyName")
                or ""
            ).strip()
            company_name = ""
            if not is_general and (company_code or raw_company_name):
                company_name = (
                    raw_company_name
                    or ins_map.get(company_code)
                    or ins_map.get(company_code.upper())
                    or company_code
                )

            item = {
                "ip_no": ip_no,
                "uhid": uhid,
                "patient_name": p_info.get("patient_name") or adm.get("patient_name") or "N/A",
                "age": p_info.get("age") or adm.get("age") or "",
                "gender": p_info.get("gender") or adm.get("gender") or "",
                "mobile": p_info.get("mobile") or "",
                "doctor_id": doc_id,
                "doctor_name": doc_name,
                "admission_date": _format_datetime(adm.get("admissionDateTime") or adm.get("created_date")),
                "discharge_date": final_discharge_date,
                "dod": summary_dod_date,
                "admitted_by": adm.get("created_by") or "",
                "discharged_by": adm.get("lastmodified_by") or "",
                "room_no": room_no,
                "ward_name": ward_name,
                "room_category": room_category,
                "nursing_station": nursing_station,
                "block": block_name,
                "ward_status": adm.get("ward_status") or "",
                "bill_no": "",
                "company_code": company_code,
                "company_name": company_name,
                "customer_type": customer_type,
            }

            # 6. Attach MRD Tracking & Error Information
            mrd = mrd_map.get(ip_no)

            if mrd:
                mrd_status = mrd.get("status") or "Pending"
                item["mrd_id"]             = mrd.get("mrd_id") or ""
                item["status"]             = mrd_status
                item["received_date"]      = _format_datetime(mrd.get("received_date"))
                item["received_by"]        = mrd.get("received_by") or ""
                item["scanned_date"]       = _format_datetime(mrd.get("scanned_date"))
                item["scanned_by"]         = mrd.get("scanned_by") or ""
                item["mrd_created_date"]   = _format_datetime(mrd.get("created_date"))

                # Error tracking fields
                item["is_error"]            = bool(mrd.get("is_error", False))
                item["nurse_error"]         = mrd.get("nurse_error") or ""
                item["doctor_error"]        = mrd.get("doctor_error") or ""
                item["is_error_resolved"]   = bool(mrd.get("is_error_resolved", False))
                item["error_reported_by"]   = mrd.get("error_reported_by") or ""
                item["error_reported_date"] = _format_datetime(mrd.get("error_reported_date"))
                item["error_resolved_by"]   = mrd.get("error_resolved_by") or ""
                item["error_resolved_date"] = _format_datetime(mrd.get("error_resolved_date"))

                # Scanned PDF file fields
                item["pdf_file_id"]         = mrd.get("pdf_file_id") or ""
                item["pdf_filename"]        = mrd.get("pdf_filename") or ""
                item["pdf_uploaded_by"]     = mrd.get("pdf_uploaded_by") or ""
                item["pdf_uploaded_date"]   = _format_datetime(mrd.get("pdf_uploaded_date"))
                item["pdf_deleted_by"]      = mrd.get("pdf_deleted_by") or ""
                item["pdf_deleted_date"]    = _format_datetime(mrd.get("pdf_deleted_date"))
            else:
                item["mrd_id"]             = ""
                item["status"]             = "Pending"
                item["received_date"]      = ""
                item["received_by"]        = ""
                item["scanned_date"]       = ""
                item["scanned_by"]         = ""
                item["mrd_created_date"]   = ""

                item["is_error"]            = False
                item["nurse_error"]         = ""
                item["doctor_error"]        = ""
                item["is_error_resolved"]   = False
                item["error_reported_by"]   = ""
                item["error_reported_date"] = ""
                item["error_resolved_by"]   = ""
                item["error_resolved_date"] = ""

                item["pdf_file_id"]         = ""
                item["pdf_filename"]        = ""
                item["pdf_uploaded_by"]     = ""
                item["pdf_uploaded_date"]   = ""
                item["pdf_deleted_by"]      = ""
                item["pdf_deleted_date"]    = ""


            all_records.append(item)

        # 7. Apply IST Date Range & Search Filters first, build filter options, then apply dropdown filters & compute stats
        date_search_records = []
        for r in all_records:
            # Date Range Filter on IST discharge_date (YYYY-MM-DD)
            d_str = str(r.get("discharge_date") or "")[:10]
            if from_date_str or to_date_str:
                if not d_str:
                    continue
                if from_date_str and d_str < from_date_str[:10]:
                    continue
                if to_date_str and d_str > to_date_str[:10]:
                    continue

            # Global Search Filter
            if search_query:
                haystack = (
                    f"{r['ip_no']} {r['uhid']} {r['patient_name']} {r['doctor_name']} "
                    f"{r['mrd_id']} {r['nurse_error']} {r['doctor_error']} "
                    f"{r.get('customer_type', '')} {r.get('company_name', '')} "
                    f"{r.get('ward_name', '')} {r.get('nursing_station', '')} {r.get('room_no', '')}"
                ).lower()
                if search_query not in haystack:
                    continue

            date_search_records.append(r)

        def _dedup_sorted(values):
            seen = {}
            for v in values:
                s = str(v or "").strip()
                if not s:
                    continue
                key = s.lower()
                if key not in seen:
                    seen[key] = s
            return sorted(seen.values(), key=lambda x: x.lower())

        patient_type_opts = _dedup_sorted([r.get("customer_type") for r in date_search_records])
        company_name_opts = _dedup_sorted([r.get("company_name") for r in date_search_records])
        ward_opts = _dedup_sorted(
            [r.get("ward_name") for r in date_search_records]
            + [rm.get("room_category") for rm in all_rooms if rm.get("is_active", True) is not False]
        )
        nursing_station_opts = _dedup_sorted(
            [r.get("nursing_station") for r in date_search_records]
            + [rm.get("nursing_station") for rm in all_rooms if rm.get("is_active", True) is not False]
        )

        ct_low = customer_type_filter.lower()
        comp_low = company_name_filter.lower()
        ward_low = ward_filter.lower()
        ns_low = nursing_station_filter.lower()

        filtered_records = []
        for r in date_search_records:
            # Patient Type Filter
            if ct_low and ct_low != "all":
                if str(r.get("customer_type") or "").strip().lower() != ct_low:
                    continue

            # Company Name Filter
            if comp_low and comp_low != "all":
                r_comp = str(r.get("company_name") or "").strip().lower()
                r_code = str(r.get("company_code") or "").strip().lower()
                if r_comp != comp_low and r_code != comp_low:
                    continue

            # Ward Filter
            if ward_low and ward_low != "all":
                r_ward = str(r.get("ward_name") or "").strip().lower()
                r_cat = str(r.get("room_category") or "").strip().lower()
                if r_ward != ward_low and r_cat != ward_low:
                    continue

            # Nursing Station Filter
            if ns_low and ns_low != "all":
                if str(r.get("nursing_station") or "").strip().lower() != ns_low:
                    continue

            # Compute counts on records matching date, search, and attribute filters
            counts["total"] += 1
            if r["status"] == "Received":
                counts["received"] += 1
            elif r["status"] == "Scanned":
                counts["scanned"] += 1
            else:
                counts["pending"] += 1

            if r["is_error"] and not r["is_error_resolved"]:
                counts["has_error"] += 1
            if r["is_error"] and r["is_error_resolved"]:
                counts["resolved_error"] += 1

            # Status Filter
            if status_filter and status_filter.lower() != "all":
                if status_filter.lower() in ["error", "unresolved"]:
                    if not r["is_error"] or r["is_error_resolved"]:
                        continue
                elif status_filter.lower() in ["resolved", "resolved_error"]:
                    if not r["is_error"] or not r["is_error_resolved"]:
                        continue
                elif r["status"].lower() != status_filter.lower():
                    continue

            filtered_records.append(r)

        # Sort descending by discharge date or IP No
        filtered_records.sort(
            key=lambda x: (x.get("discharge_date") or "", x.get("admission_date") or "", x.get("ip_no") or ""),
            reverse=True,
        )

        return Response({
            "success": True,
            "stats": counts,
            "filter_options": {
                "patient_types": patient_type_opts,
                "company_names": company_name_opts,
                "wards": ward_opts,
                "nursing_stations": nursing_station_opts,
            },
            "data": filtered_records,
        }, status=status.HTTP_200_OK)

    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({
            "success": False,
            "error": f"Failed to fetch discharged files: {str(e)}"
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["POST", "PATCH"])
@permission_classes([HasRoleAndDataPermission])
def mrd_update_status(request):
    """
    Update or initialize the MRD status of an IP discharge file, or report/resolve errors.
    Statuses:
      - 'Received': Marks file as received in MRD.
      - 'Scanned': Marks file as scanned. Guard: File cannot be scanned if there is an unresolved error!
      - 'Pending': Reverts status to pending.
    Error Fields supported:
      - is_error: Boolean
      - nurse_error: String
      - doctor_error: String
      - is_error_resolved: Boolean
    """
    try:
        data = request.data
        ip_no = str(data.get("ip_no") or "").strip()
        target_status = data.get("status")
        remarks = data.get("remarks")

        if not ip_no:
            return Response({"success": False, "error": "ip_no is required"}, status=status.HTTP_400_BAD_REQUEST)

        # Extract logged in user identifier
        user_id = (
            request.data.get("auth-user-id")
            or request.headers.get("auth-user-id")
            or (request.user.username if request.user and request.user.is_authenticated else None)
            or "system"
        )
        user_name = request.data.get("user_name") or user_id
        now = timezone.now()

        # Find or create MRD record
        mrd_obj = MRD.objects.filter(ip_no=ip_no).first()

        if not mrd_obj:
            uhid = data.get("uhid")
            if not uhid:
                adm = Admission.objects.filter(ipNumber=ip_no).first()
                if adm:
                    uhid = adm.uhid

            mrd_obj = MRD(
                ip_no=ip_no,
                uhid=uhid or "",
                status=target_status if target_status else "Pending",
                created_by=user_name,
                created_date=now,
                lastmodified_by=user_name,
                lastmodified_date=now,
            )

        current_status = mrd_obj.status or "Pending"

        # Handle Error Updates if provided in request
        if "is_error" in data:
            is_err = bool(data.get("is_error"))
            mrd_obj.is_error = is_err

            if is_err:
                if "nurse_error" in data:
                    mrd_obj.nurse_error = str(data.get("nurse_error") or "").strip()
                if "doctor_error" in data:
                    mrd_obj.doctor_error = str(data.get("doctor_error") or "").strip()

                mrd_obj.error_reported_by = mrd_obj.error_reported_by or user_name
                mrd_obj.error_reported_date = mrd_obj.error_reported_date or now

                if "is_error_resolved" in data:
                    is_res = bool(data.get("is_error_resolved"))
                    mrd_obj.is_error_resolved = is_res
                    if is_res:
                        mrd_obj.error_resolved_by = user_name
                        mrd_obj.error_resolved_date = now
                    else:
                        mrd_obj.error_resolved_by = None
                        mrd_obj.error_resolved_date = None
            else:
                mrd_obj.nurse_error = ""
                mrd_obj.doctor_error = ""
                mrd_obj.is_error_resolved = False
                mrd_obj.error_reported_by = None
                mrd_obj.error_reported_date = None
                mrd_obj.error_resolved_by = None
                mrd_obj.error_resolved_date = None

        # Handle Status Transitions if status is passed
        if target_status:
            target_status = str(target_status).strip()
            valid_statuses = ["Pending", "Received", "Scanned"]
            if target_status not in valid_statuses:
                return Response(
                    {"success": False, "error": f"Invalid status. Must be one of: {', '.join(valid_statuses)}"},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # Validation rule 1: 'Scanned' requires file to be 'Received' or already 'Scanned'
            if target_status == "Scanned" and current_status not in ["Received", "Scanned"]:
                return Response({
                    "success": False,
                    "error": "Cannot mark as Scanned: File must be marked as 'Received' first."
                }, status=status.HTTP_400_BAD_REQUEST)

            # Validation rule 2: 'Scanned' CANNOT be marked if there is an unresolved error!
            if target_status == "Scanned" and mrd_obj.is_error and not mrd_obj.is_error_resolved:
                return Response({
                    "success": False,
                    "error": "Cannot mark as Scanned: File has unresolved Nurse/Doctor error(s). Please click 'Resolved' first."
                }, status=status.HTTP_400_BAD_REQUEST)

            mrd_obj.status = target_status

            if target_status == "Received":
                mrd_obj.received_by = user_name
                mrd_obj.received_date = now
            elif target_status == "Scanned":
                mrd_obj.received_by = mrd_obj.received_by or user_name
                mrd_obj.received_date = mrd_obj.received_date or now
                mrd_obj.scanned_by = user_name
                mrd_obj.scanned_date = now
            elif target_status == "Pending":
                mrd_obj.received_by = None
                mrd_obj.received_date = None
                mrd_obj.scanned_by = None
                mrd_obj.scanned_date = None

        mrd_obj.lastmodified_by = user_name
        mrd_obj.lastmodified_date = now
        mrd_obj.save()

        return Response({
            "success": True,
            "message": f"MRD details updated successfully!",
            "data": {
                "mrd_id": mrd_obj.mrd_id,
                "ip_no": mrd_obj.ip_no,
                "uhid": mrd_obj.uhid,
                "status": mrd_obj.status,
                "received_by": mrd_obj.received_by,
                "received_date": _format_datetime(mrd_obj.received_date),
                "scanned_by": mrd_obj.scanned_by,
                "scanned_date": _format_datetime(mrd_obj.scanned_date),
                "is_error": mrd_obj.is_error,
                "nurse_error": mrd_obj.nurse_error or "",
                "doctor_error": mrd_obj.doctor_error or "",
                "is_error_resolved": mrd_obj.is_error_resolved,
                "error_reported_by": mrd_obj.error_reported_by or "",
                "error_reported_date": _format_datetime(mrd_obj.error_reported_date),
                "error_resolved_by": mrd_obj.error_resolved_by or "",
                "error_resolved_date": _format_datetime(mrd_obj.error_resolved_date),
                "pdf_file_id": mrd_obj.pdf_file_id or "",
                "pdf_filename": mrd_obj.pdf_filename or "",
                "pdf_uploaded_by": mrd_obj.pdf_uploaded_by or "",
                "pdf_uploaded_date": _format_datetime(mrd_obj.pdf_uploaded_date),
                "lastmodified_date": _format_datetime(mrd_obj.lastmodified_date),
            }
        }, status=status.HTTP_200_OK)


    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({
            "success": False,
            "error": f"Failed to update MRD status: {str(e)}"
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["POST"])
@csrf_exempt
@permission_classes([HasRoleAndDataPermission])
def mrd_upload_pdf(request):
    """
    Upload scanned PDF document for an MRD file (stored via GridFS in HMS database).
    Expects multipart/form-data:
      - 'file': PDF file
      - 'ip_no': IP number
      - (optional) 'uhid': UHID
    """
    client = None
    try:
        if not request.FILES.get("file"):
            return Response({"success": False, "error": "No PDF file provided."}, status=status.HTTP_400_BAD_REQUEST)
        
        file_obj = request.FILES["file"]
        ip_no = str(request.POST.get("ip_no") or request.data.get("ip_no") or "").strip()
        
        if not ip_no:
            return Response({"success": False, "error": "IP Number (ip_no) is required."}, status=status.HTTP_400_BAD_REQUEST)

        # Validate file type
        filename = file_obj.name or "document.pdf"
        if not (filename.lower().endswith(".pdf") or file_obj.content_type == "application/pdf"):
            return Response({"success": False, "error": "Only PDF files are allowed."}, status=status.HTTP_400_BAD_REQUEST)

        # Size check (max 30MB)
        if file_obj.size > 30 * 1024 * 1024:
            return Response({"success": False, "error": "File size exceeds 30 MB limit."}, status=status.HTTP_400_BAD_REQUEST)

        # Connect to MongoDB GridFS
        client = MongoClient(os.getenv("GLOBAL_DB_HOST"))
        hms_db = client[os.getenv("HMS_DB_NAME", "HMS")]
        fs = gridfs.GridFS(hms_db)

        # Sanitize filename
        safe_name = re.sub(r'[^a-zA-Z0-9_\.\-]', '_', filename)
        
        user_id = (
            request.data.get("auth-user-id")
            or "system"
        )
        now = timezone.now()

        # Find or create MRD record
        mrd_obj = MRD.objects.filter(ip_no=ip_no).first()
        if not mrd_obj:
            uhid = request.POST.get("uhid") or request.data.get("uhid") or ""
            if not uhid:
                adm = Admission.objects.filter(ipNumber=ip_no).first()
                if adm:
                    uhid = adm.uhid
            mrd_obj = MRD(
                ip_no=ip_no,
                uhid=uhid or "",
                status="Pending",
                created_by=user_id,
                created_date=now,
                lastmodified_by=user_id,
                lastmodified_date=now,
            )

        # If previous file exists, delete old GridFS file
        if mrd_obj.pdf_file_id:
            try:
                fs.delete(ObjectId(mrd_obj.pdf_file_id))
            except Exception:
                pass

        # Save new file to GridFS
        file_id = fs.put(file_obj, filename=safe_name, content_type="application/pdf", ip_no=ip_no)

        mrd_obj.pdf_file_id = str(file_id)
        mrd_obj.pdf_filename = safe_name
        mrd_obj.pdf_uploaded_by = user_id
        mrd_obj.pdf_uploaded_date = now
        mrd_obj.pdf_deleted_by = None
        mrd_obj.pdf_deleted_date = None
        mrd_obj.lastmodified_by = user_id
        mrd_obj.lastmodified_date = now
        mrd_obj.save()

        return Response({
            "success": True,
            "message": "PDF document uploaded successfully!",
            "data": {
                "ip_no": ip_no,
                "pdf_file_id": str(file_id),
                "pdf_filename": safe_name,
                "pdf_uploaded_by": user_id,
                "pdf_uploaded_date": _format_datetime(now),
            }
        }, status=status.HTTP_200_OK)

    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"success": False, "error": f"Failed to upload PDF: {str(e)}"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    finally:
        if client:
            client.close()


@api_view(["GET"])
@csrf_exempt
def mrd_get_pdf(request, file_id):
    """
    Serves MRD PDF file for viewing/previewing or downloading from GridFS.
    Pass ?download=1 to force attachment download instead of inline preview.
    """
    client = None
    try:
        client = MongoClient(os.getenv("GLOBAL_DB_HOST"))
        hms_db = client[os.getenv("HMS_DB_NAME", "HMS")]
        fs = gridfs.GridFS(hms_db)

        file_obj = None
        try:
            file_obj = fs.get(ObjectId(file_id))
        except Exception:
            # Fallback search by filename or string id
            file_obj = fs.find_one({"filename": file_id})

        if not file_obj:
            return JsonResponse({"error": "File not found"}, status=404)

        download_mode = request.GET.get("download", "").lower() in ["1", "true", "yes"]
        filename = getattr(file_obj, "filename", "mrd_document.pdf") or "mrd_document.pdf"
        response = HttpResponse(file_obj.read(), content_type="application/pdf")
        if download_mode:
            response["Content-Disposition"] = f'attachment; filename="{filename}"'
        else:
            response["Content-Disposition"] = f'inline; filename="{filename}"'

        # Allow embedding and cross-origin fetch
        response["Access-Control-Allow-Origin"] = "*"
        response["Access-Control-Allow-Methods"] = "GET, OPTIONS"
        response["Access-Control-Allow-Headers"] = "*"
        return response

    except Exception as e:
        return JsonResponse({"error": f"Error retrieving file: {str(e)}"}, status=404)
    finally:
        if client:
            client.close()


@api_view(["POST", "DELETE"])
@csrf_exempt
@permission_classes([HasRoleAndDataPermission])
def mrd_delete_pdf(request):
    """
    Remove an uploaded PDF from an MRD record and delete from GridFS.
    """
    client = None
    try:
        ip_no = str(request.data.get("ip_no") or request.GET.get("ip_no") or "").strip()
        if not ip_no:
            return Response({"success": False, "error": "ip_no is required"}, status=status.HTTP_400_BAD_REQUEST)

        mrd_obj = MRD.objects.filter(ip_no=ip_no).first()
        if not mrd_obj:
            return Response({"success": False, "error": "MRD record not found"}, status=status.HTTP_404_NOT_FOUND)

        if mrd_obj.pdf_file_id:
            try:
                client = MongoClient(os.getenv("GLOBAL_DB_HOST"))
                hms_db = client[os.getenv("HMS_DB_NAME", "HMS")]
                fs = gridfs.GridFS(hms_db)
                fs.delete(ObjectId(mrd_obj.pdf_file_id))
            except Exception as ex:
                print(f"[MRD] Error deleting GridFS file: {ex}")

        user_id = (
            request.data.get("auth-user-id")
            or "system"
        )
        now = timezone.now()

        mrd_obj.pdf_file_id = None
        mrd_obj.pdf_filename = None
        mrd_obj.pdf_uploaded_by = None
        mrd_obj.pdf_uploaded_date = None
        mrd_obj.pdf_deleted_by = user_id
        mrd_obj.pdf_deleted_date = now
        mrd_obj.lastmodified_by = user_id
        mrd_obj.lastmodified_date = now
        mrd_obj.save()

        return Response({
            "success": True,
            "message": "PDF deleted successfully!",
            "data": {
                "ip_no": ip_no,
                "pdf_file_id": "",
                "pdf_filename": "",
                "pdf_deleted_by": user_id,
                "pdf_deleted_date": _format_datetime(now),
            }
        }, status=status.HTTP_200_OK)

    except Exception as e:
        return Response({"success": False, "error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    finally:
        if client:
            client.close()


@api_view(["GET"])
def mrd_stats(request):
    """
    Get quick statistics for MRD tracking strictly from hospital_admission.
    """
    try:
        db = _get_db()
        discharged_adms = db["hospital_admission"].count_documents({"is_discharged": True, "is_cancelled": {"$ne": True}})
        received_count = db["hospital_mrd"].count_documents({"status": "Received", "is_active": {"$ne": False}})
        scanned_count  = db["hospital_mrd"].count_documents({"status": "Scanned", "is_active": {"$ne": False}})
        error_count    = db["hospital_mrd"].count_documents({"is_error": True, "is_error_resolved": False, "is_active": {"$ne": False}})
        resolved_count = db["hospital_mrd"].count_documents({"is_error": True, "is_error_resolved": True, "is_active": {"$ne": False}})
        pending_count  = max(0, discharged_adms - (received_count + scanned_count))

        return Response({
            "success": True,
            "stats": {
                "total": discharged_adms,
                "pending": pending_count,
                "received": received_count,
                "scanned": scanned_count,
                "has_error": error_count,
                "resolved_error": resolved_count,
            }
        }, status=status.HTTP_200_OK)

    except Exception as e:
        return Response({
            "success": False,
            "error": str(e)
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
