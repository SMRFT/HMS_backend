import json
import ast
import os
import re
from datetime import datetime, date, timezone as dt_timezone, timedelta
import pytz
from pymongo import MongoClient
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework import status
from pyauth.auth import HasRoleAndDataPermission
from .mongo_utils import resolve_canonical_patient

IST_TZ = pytz.timezone("Asia/Kolkata")


def _to_float(val):
    if val is None or val == "":
        return 0.0
    if hasattr(val, "to_decimal"):
        try:
            return float(val.to_decimal())
        except Exception:
            pass
    try:
        return float(str(val).replace(",", "").replace("₹", "").strip())
    except Exception:
        return 0.0


def _parse_json_field(val):
    if val is None:
        return []
    if isinstance(val, (list, dict)):
        return val
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return []
        try:
            parsed = json.loads(s)
            if isinstance(parsed, str):
                parsed = json.loads(parsed)
            return parsed
        except Exception:
            try:
                return ast.literal_eval(s)
            except Exception:
                return []
    return []


def _to_ist_dt(val):
    if not val:
        return None
    if isinstance(val, datetime):
        dt = val
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=dt_timezone.utc)
        return dt.astimezone(IST_TZ)
    if isinstance(val, date):
        return IST_TZ.localize(datetime.combine(val, datetime.min.time()))
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            s_norm = s.replace(" ", "T", 1) if "T" not in s and len(s) > 10 and s[10] == " " else s
            dt = datetime.fromisoformat(s_norm.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=dt_timezone.utc)
            return dt.astimezone(IST_TZ)
        except Exception:
            pass
        for fmt in (
            "%Y-%m-%d %H:%M:%S.%f",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d",
            "%d/%m/%Y %I:%M %p",
            "%d/%m/%Y %H:%M:%S",
            "%d/%m/%Y",
            "%d-%m-%Y %I:%M %p",
            "%d-%m-%Y",
        ):
            try:
                dt = datetime.strptime(s, fmt)
                return IST_TZ.localize(dt)
            except Exception:
                continue
    return None


def _fmt_ist_parts(val):
    dt = _to_ist_dt(val)
    if dt:
        return (
            dt.strftime("%d/%m/%Y %I:%M %p"),
            dt.isoformat(),
            dt.strftime("%d/%m/%Y"),
            dt.strftime("%I:%M %p"),
            dt.strftime("%Y-%m-%d"),
        )
    return (str(val) if val else ""), "", (str(val)[:10] if val else "Undated"), "", ""


def _fmt_ist_dt(val):
    disp, iso, _, _, _ = _fmt_ist_parts(val)
    return disp, iso


def _build_ip_variants(ip_raw):
    clean = str(ip_raw or "").strip()
    if not clean:
        return []
    variants = []

    def _add(v):
        if v and v not in variants:
            variants.append(v)

    _add(clean)
    _add(clean.upper())
    if "/" in clean:
        _add(clean.replace("/", ""))
        parts = clean.split("/", 1)
        prefix, num_part = parts[0].strip(), parts[1].strip()
        if num_part.isdigit():
            n_int = int(num_part)
            for width in (5, 6):
                padded = str(n_int).zfill(width)
                _add(f"{prefix}/{padded}")
                _add(f"{prefix}{padded}")
    else:
        m_ip = re.match(r"^([A-Za-z]+\d{2})(\d+)$", clean)
        if m_ip:
            _add(f"{m_ip.group(1)}/{m_ip.group(2)}")
        else:
            m_alpha = re.match(r"^([A-Za-z]+)(\d+)$", clean)
            if m_alpha:
                _add(f"{m_alpha.group(1)}/{m_alpha.group(2)}")
    return variants


def _split_payment_amounts(net_amt, payment_mode, payment_details=None, is_credit=False):
    amt = max(0.0, _to_float(net_amt))
    pd = payment_details if isinstance(payment_details, dict) else {}
    breakdown = pd.get("breakdown")
    cash = 0.0
    card_upi = 0.0
    credit = 0.0

    if isinstance(breakdown, list) and len(breakdown) > 0:
        for b in breakdown:
            if not isinstance(b, dict):
                continue
            b_amt = _to_float(b.get("Paid_amount") or b.get("amount") or b.get("paid_amount"))
            m = str(b.get("method") or b.get("payment_mode") or "").strip().lower()
            if any(k in m for k in ("credit", "insurance", "tpa", "scheme", "cghs", "echs", "esic")):
                credit += b_amt
            elif any(k in m for k in ("card", "bank", "upi", "online", "pos", "cheque", "neft", "gpay", "phonepe", "paytm", "visa", "rupay")):
                card_upi += b_amt
            else:
                cash += b_amt
        tot = cash + card_upi + credit
        if tot > 0 and abs(tot - amt) > 0.01:
            ratio = amt / tot
            cash = round(cash * ratio, 2)
            card_upi = round(card_upi * ratio, 2)
            credit = round(max(0.0, amt - cash - card_upi), 2)
        elif tot == 0:
            if is_credit:
                credit = amt
            else:
                cash = amt
    else:
        m = str(pd.get("method") or payment_mode or "").strip().lower()
        if is_credit or any(k in m for k in ("credit", "insurance", "tpa", "scheme", "cghs", "echs", "esic")):
            credit = amt
        elif any(k in m for k in ("card", "bank", "upi", "online", "pos", "cheque", "neft", "gpay", "phonepe", "paytm")):
            card_upi = amt
        else:
            cash = amt

    return round(cash, 2), round(card_upi, 2), round(credit, 2)


def _format_payment_label(payment_mode, payment_details=None, fallback="Cash"):
    pd = payment_details if isinstance(payment_details, dict) else {}
    method = str(pd.get("method") or payment_mode or fallback).strip()
    if not method:
        method = fallback
    breakdown = pd.get("breakdown")
    if method.lower() in ("multiple payment", "multiple") and isinstance(breakdown, list) and breakdown:
        parts = []
        for b in breakdown:
            if isinstance(b, dict):
                bm = str(b.get("method") or "").strip()
                ba = _to_float(b.get("Paid_amount") or b.get("amount") or b.get("paid_amount"))
                if bm:
                    parts.append(f"{bm}: ₹{ba:,.2f}")
        if parts:
            return f"Multiple ({', '.join(parts)})"
    return method


@api_view(["GET", "POST"])
@permission_classes([HasRoleAndDataPermission])
def consolidated_bill_analysis_view(request):
    """
    Consolidated IP / OP Bill Analysis API.
    - IP mode (`ip_number`): returns patient admission profile and Cash + Credit bills across
      Advance, Pharmacy Billing, Investigation Billing, and Discharge Billing.
    - OP mode (`search_type="op"` or `uhid` / `op_number`): returns patient profile and
      Cash-only OP bills across OP Consultation, Pharmacy Billing, and Investigation Billing
      (optionally filtered by `from_date` and `to_date` in YYYY-MM-DD IST).
    """
    client = None
    try:
        data = request.data if request.method == "POST" and isinstance(getattr(request, "data", None), dict) else {}
        raw_search_type = (
            request.GET.get("search_type")
            or request.GET.get("searchType")
            or data.get("search_type")
            or data.get("searchType")
            or ""
        ).strip().lower()

        ip_input = (
            request.GET.get("ip_number")
            or request.GET.get("ipNumber")
            or request.GET.get("ip")
            or data.get("ip_number")
            or data.get("ipNumber")
            or data.get("ip")
            or ""
        ).strip()

        op_input = (
            request.GET.get("uhid")
            or request.GET.get("op_number")
            or request.GET.get("opNumber")
            or data.get("uhid")
            or data.get("op_number")
            or data.get("opNumber")
            or ""
        ).strip()

        if raw_search_type in ("op", "uhid"):
            search_mode = "op"
        elif raw_search_type == "ip":
            search_mode = "ip"
        elif op_input and not ip_input:
            search_mode = "op"
        else:
            search_mode = "ip"

        from_date = (
            request.GET.get("from_date")
            or request.GET.get("fromDate")
            or data.get("from_date")
            or data.get("fromDate")
            or ""
        ).strip()
        to_date = (
            request.GET.get("to_date")
            or request.GET.get("toDate")
            or data.get("to_date")
            or data.get("toDate")
            or ""
        ).strip()

        if from_date and not re.match(r"^\d{4}-\d{2}-\d{2}$", from_date):
            return Response(
                {"success": False, "error": "Invalid from_date format. Use YYYY-MM-DD."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if to_date and not re.match(r"^\d{4}-\d{2}-\d{2}$", to_date):
            return Response(
                {"success": False, "error": "Invalid to_date format. Use YYYY-MM-DD."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if from_date and to_date and from_date > to_date:
            return Response(
                {"success": False, "error": "From Date cannot be later than To Date."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        cash_only_param = str(
            request.GET.get("cash_only")
            or request.GET.get("cashOnly")
            or data.get("cash_only")
            or data.get("cashOnly")
            or ""
        ).strip().lower()
        cash_only = (search_mode == "op") or (cash_only_param in ("1", "true", "yes"))

        if search_mode == "op" and not op_input:
            return Response(
                {"success": False, "error": "Please enter an OP / UHID Number."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if search_mode == "ip" and not ip_input:
            return Response(
                {"success": False, "error": "Please enter an IP Number."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        hospital_code = (
            data.get("auth-hospital-code")
            or request.headers.get("auth-hospital-code")
            or ""
        ).strip()
        branch_code = (
            data.get("auth-branch-code")
            or request.headers.get("Branch-Code")
            or ""
        ).strip()

        client = MongoClient(os.getenv("GLOBAL_DB_HOST"), serverSelectionTimeoutMS=5000)
        db = client[os.getenv("HMS_DB_NAME", "HMS")]
        global_db = client["Global"]

        scope_filter = {}
        if hospital_code and hospital_code.lower() != "system":
            scope_filter["hospital_code"] = hospital_code
        if branch_code and branch_code.lower() != "system":
            scope_filter["branch_code"] = branch_code

        def _field_variants_match(fields, variant_list):
            ors = []
            for v in variant_list:
                rx = {"$regex": f"^{re.escape(v)}$", "$options": "i"}
                for f in fields:
                    ors.append({f: rx})
            return {"$or": ors} if len(ors) > 1 else ors[0]

        admission_doc = None
        patient_doc = None
        canonical_ip = ""
        canonical_uhid = ""
        ip_variants = []
        op_billing_docs = []
        pharm_docs = []
        invest_docs = []
        disch_docs = []

        if search_mode == "ip":
            # ── 1. Resolve Admission by IP Number ──────────────────────────────
            input_variants = _build_ip_variants(ip_input)
            adm_or = []
            for v in input_variants:
                rx = {"$regex": f"^{re.escape(v)}$", "$options": "i"}
                adm_or.extend([
                    {"ipNumber": rx},
                    {"ip_number": rx},
                    {"mr_number": rx},
                    {"legacy_ip": rx},
                ])
            if ip_input.isdigit():
                n_int = int(ip_input)
                for width in (5, 6):
                    padded = str(n_int).zfill(width)
                    adm_or.append({"ipNumber": {"$regex": f"/{re.escape(padded)}$", "$options": "i"}})

            if scope_filter:
                admission_doc = db["hospital_admission"].find_one(
                    {**scope_filter, "$or": adm_or, "is_cancelled": {"$ne": True}},
                    sort=[("admissionDateTime", -1)],
                )
                if not admission_doc:
                    admission_doc = db["hospital_admission"].find_one(
                        {**scope_filter, "$or": adm_or},
                        sort=[("admissionDateTime", -1)],
                    )
            if not admission_doc:
                admission_doc = db["hospital_admission"].find_one(
                    {"$or": adm_or, "is_cancelled": {"$ne": True}},
                    sort=[("admissionDateTime", -1)],
                )
            if not admission_doc:
                admission_doc = db["hospital_admission"].find_one(
                    {"$or": adm_or},
                    sort=[("admissionDateTime", -1)],
                )

            canonical_ip = str(admission_doc.get("ipNumber") or "").strip() if admission_doc else ip_input
            ip_variants = _build_ip_variants(canonical_ip)
            for v in input_variants:
                if v not in ip_variants:
                    ip_variants.append(v)

            def _ip_match(fields):
                return _field_variants_match(fields, ip_variants)

            # ── 2. Fetch Pharmacy, Investigation & Discharge Bills ────────────────
            pharm_match = _ip_match(["inpatient_number", "ipNumber", "ip_number", "ip_no"])
            pharm_query = {
                "$and": [
                    pharm_match,
                    {"billing_mode": {"$nin": ["ESTIMATE", "Estimate", "estimate"]}},
                    {"billing_status": {"$nin": ["Estimate", "Estimated", "estimate", "estimated"]}},
                    {"bill_no": {"$exists": True, "$ne": None, "$nin": ["", "—", "None", "null"]}},
                ]
            }
            pharm_docs = list(db["hospital_pharmacybilling"].find(pharm_query).sort([("bill_date", -1), ("created_date", -1)]))

            invest_match = _ip_match(["ipNumber", "inpatient_number", "ip_number", "ip_no"])
            invest_docs = list(db["hospital_investbilling"].find(invest_match).sort([("investBillDate", -1), ("created_date", -1)]))

            disch_match = _ip_match(["ip_number", "ipNumber", "inpatient_number", "ip_no"])
            disch_query = {
                "$and": [
                    disch_match,
                    {"status": {"$nin": ["Estimate", "estimate", "ESTIMATE"]}},
                    {
                        "$or": [
                            {"bill_no": {"$exists": True, "$ne": None, "$nin": ["", "—", "None", "null"]}},
                            {"bill_number": {"$exists": True, "$ne": None, "$nin": ["", "—", "None", "null"]}},
                            {"insurance_bill_number": {"$exists": True, "$ne": None, "$nin": ["", "—", "None", "null"]}},
                        ]
                    },
                ]
            }
            disch_docs = list(db["hospital_dischargebilling"].find(disch_query).sort([("bill_date", -1), ("created_date", -1)]))

            if not admission_doc and not pharm_docs and not invest_docs and not disch_docs:
                return Response(
                    {"success": False, "error": f"No admission or bills found for IP Number '{ip_input}'."},
                    status=status.HTTP_404_NOT_FOUND,
                )

            # ── 3. Resolve Patient Info & Masters ──────────────────────────────────
            uhid = str((admission_doc or {}).get("uhid") or "").strip()
            if not uhid:
                for d in pharm_docs + invest_docs + disch_docs:
                    if d.get("uhid"):
                        uhid = str(d.get("uhid")).strip()
                        break

            if uhid:
                patient_doc, resolved_u = resolve_canonical_patient(db, uhid)
                if resolved_u:
                    uhid = resolved_u
            canonical_uhid = uhid
        else:
            # ── 1B. Resolve Patient by OP / UHID Number ────────────────────────
            input_variants = _build_ip_variants(op_input)
            pt_or = [{"uhid": {"$regex": f"^{re.escape(v)}$", "$options": "i"}} for v in input_variants]
            if op_input.isdigit():
                n_int = int(op_input)
                for width in (5, 6):
                    padded = str(n_int).zfill(width)
                    pt_or.append({"uhid": {"$regex": f"/{re.escape(padded)}$", "$options": "i"}})

            if scope_filter:
                patient_doc = db["hospital_patient"].find_one({**scope_filter, "$or": pt_or})
            if not patient_doc:
                patient_doc = db["hospital_patient"].find_one({"$or": pt_or})

            canonical_uhid = str((patient_doc or {}).get("uhid") or "").strip() or op_input
            if canonical_uhid:
                resolved_doc, resolved_u = resolve_canonical_patient(db, canonical_uhid)
                if resolved_doc:
                    patient_doc = resolved_doc
                if resolved_u:
                    canonical_uhid = resolved_u
            uhid = canonical_uhid

            uhid_variants = _build_ip_variants(canonical_uhid)
            for v in input_variants:
                if v not in uhid_variants:
                    uhid_variants.append(v)

            uhid_match = _field_variants_match(["uhid"], uhid_variants)
            empty_ip_vals = [None, "", "—", "None", "null"]
            no_ip_clause = {
                "$and": [
                    {"$or": [{"inpatient_number": {"$in": empty_ip_vals}}, {"inpatient_number": {"$exists": False}}]},
                    {"$or": [{"ipNumber": {"$in": empty_ip_vals}}, {"ipNumber": {"$exists": False}}]},
                    {"$or": [{"ip_number": {"$in": empty_ip_vals}}, {"ip_number": {"$exists": False}}]},
                    {"$or": [{"ip_no": {"$in": empty_ip_vals}}, {"ip_no": {"$exists": False}}]},
                ]
            }

            # ── 2B. Fetch OP Consultation, OP Pharmacy & OP Investigation Bills ────
            op_billing_docs = list(db["hospital_billing"].find(uhid_match).sort([("billed_date", -1), ("created_date", -1)]))

            op_pharm_query = {
                "$and": [
                    uhid_match,
                    no_ip_clause,
                    {"billing_mode": {"$nin": ["ESTIMATE", "Estimate", "estimate", "WARD REQUEST", "OT REQUEST", "DISCHARGE MEDICINE", "IP CREDIT"]}},
                    {"billing_status": {"$nin": ["Estimate", "Estimated", "estimate", "estimated"]}},
                    {"bill_no": {"$exists": True, "$ne": None, "$nin": ["", "—", "None", "null"]}},
                ]
            }
            pharm_docs = list(db["hospital_pharmacybilling"].find(op_pharm_query).sort([("bill_date", -1), ("created_date", -1)]))

            op_invest_query = {"$and": [uhid_match, no_ip_clause]}
            invest_docs = list(db["hospital_investbilling"].find(op_invest_query).sort([("investBillDate", -1), ("created_date", -1)]))

            if not patient_doc and not op_billing_docs and not pharm_docs and not invest_docs:
                return Response(
                    {"success": False, "error": f"No patient or OP bills found for UHID / OP Number '{op_input}'."},
                    status=status.HTTP_404_NOT_FOUND,
                )

            if not patient_doc:
                for d in op_billing_docs + pharm_docs + invest_docs:
                    if d.get("uhid"):
                        uhid = str(d.get("uhid")).strip()
                        canonical_uhid = uhid
                        break

        # Doctor / Employee Profile Map
        emp_ids = set()
        if admission_doc:
            for k in ("admittingDoctor", "consultingDoctor"):
                if admission_doc.get(k):
                    emp_ids.add(str(admission_doc[k]).strip())
            for ap in _parse_json_field(admission_doc.get("advance_payments")):
                if isinstance(ap, dict):
                    for k in ("created_by", "cashier_id", "cancelled_by"):
                        if ap.get(k):
                            emp_ids.add(str(ap[k]).strip())
        for d in op_billing_docs:
            for k in ("doctor_id", "doctorId", "doctor", "created_by", "lastmodified_by"):
                if d.get(k) and str(d[k]).strip().upper() != "SELF":
                    emp_ids.add(str(d[k]).strip())
        for d in pharm_docs:
            for k in ("doctor_id", "doctor", "doctor_name", "doctorName", "created_by", "pharmacist_id", "cashier_id"):
                if d.get(k) and str(d[k]).strip().upper() != "SELF":
                    emp_ids.add(str(d[k]).strip())
        for d in invest_docs:
            for k in ("doctor", "doctor_id", "referredBy", "referred_by", "doctorName", "created_by", "approved_by", "CashierID"):
                if d.get(k) and str(d[k]).strip().upper() != "SELF":
                    emp_ids.add(str(d[k]).strip())
        for d in disch_docs:
            for k in ("doctor", "doctor_id", "admitting_doctor", "created_by", "cancelled_by"):
                if d.get(k) and str(d[k]).strip().upper() != "SELF":
                    emp_ids.add(str(d[k]).strip())

        emp_map = {}
        if emp_ids:
            query_emp = list(emp_ids)
            for eid in list(emp_ids):
                cleaned = re.sub(r"^(dr[.\s]*)+", "", eid, flags=re.IGNORECASE).strip()
                if cleaned:
                    query_emp.append(cleaned)
                    if cleaned.isdigit():
                        query_emp.append(int(cleaned))
            for prof in global_db["backend_diagnostics_profile"].find(
                {"employeeId": {"$in": query_emp}},
                {"employeeId": 1, "employeeName": 1, "_id": 0},
            ):
                eid = str(prof.get("employeeId") or "").strip()
                ename = str(prof.get("employeeName") or "").strip()
                if eid and ename:
                    emp_map[eid] = ename
                    emp_map[eid.upper()] = ename

        def _resolve_emp(val):
            if not val:
                return ""
            s = str(val).strip()
            if s.upper() == "SELF":
                return "SELF"
            if s in emp_map:
                return emp_map[s]
            cleaned = re.sub(r"^(dr[.\s]*)+", "", s, flags=re.IGNORECASE).strip()
            return emp_map.get(cleaned) or emp_map.get(cleaned.upper()) or s

        # Bill Type Map
        bt_id_map = {}
        bt_no_map = {}
        for bt in db["hospital_billtype"].find({}, {"bill_type": 1, "billTypeNo": 1, "bill_name": 1}):
            bname = str(bt.get("bill_name") or "").strip()
            if not bname:
                continue
            if bt.get("bill_type") is not None:
                bt_id_map[str(bt["bill_type"]).strip()] = bname
            if bt.get("billTypeNo"):
                bt_no_map[str(bt["billTypeNo"]).strip().upper()] = bname

        # Insurance Company Name
        cust_type = str((admission_doc or {}).get("customer_type") or (patient_doc or {}).get("customer_type") or "GENERAL").strip()
        company_code = str((admission_doc or {}).get("company_code") or (admission_doc or {}).get("insurance_company") or "").strip()
        company_name = ""
        if company_code:
            ins_doc = db["hospital_insuranceprovider"].find_one({
                "$or": [{"company_code": company_code}, {"company_name": company_code}]
            })
            company_name = str((ins_doc or {}).get("company_name") or company_code).strip()

        # Room & Bed
        room_no = ""
        bed_no = ""
        if admission_doc:
            shifts = _parse_json_field(admission_doc.get("roomShitingDetails"))
            if isinstance(shifts, list):
                active_shifts = [s for s in shifts if isinstance(s, dict) and s.get("is_roomActive") in (True, "True", "true", 1)]
                if active_shifts:
                    room_no = str(active_shifts[-1].get("newRoomNo") or "")
                    bed_no = str(active_shifts[-1].get("newBedNo") or "")
            if not room_no:
                rooms = _parse_json_field(admission_doc.get("room_details"))
                if isinstance(rooms, list) and rooms:
                    active_rooms = [r for r in rooms if isinstance(r, dict) and r.get("is_roomActive") in (True, "True", "true", 1)]
                    target_r = active_rooms[-1] if active_rooms else rooms[-1]
                    if isinstance(target_r, dict):
                        room_no = str(target_r.get("roomNo") or target_r.get("roomNumber") or "")
                        bed_no = str(target_r.get("bedNo") or target_r.get("bedNumber") or "")

        p_name = ""
        if patient_doc:
            p_name = " ".join(
                filter(None, [patient_doc.get("salutation"), patient_doc.get("firstName"), patient_doc.get("lastName")])
            ).strip()
        if not p_name:
            for d in op_billing_docs + pharm_docs + invest_docs:
                nm = str(d.get("patient_name") or d.get("patientname") or f"{d.get('firstName', '')} {d.get('lastName', '')}").strip()
                if nm:
                    p_name = nm
                    break

        adm_date_disp, _ = _fmt_ist_dt((admission_doc or {}).get("admissionDateTime") or (admission_doc or {}).get("created_date"))
        disch_date_disp, _ = _fmt_ist_dt((admission_doc or {}).get("dischargeDateTime") or (admission_doc or {}).get("discharge_date"))

        # Check discharge bill if discharge date missing
        disch_bill_doc = next(
            (d for d in disch_docs if not d.get("is_cancelled") and str(d.get("status") or "").lower() != "cancelled"),
            None,
        )
        if not disch_date_disp and disch_bill_doc:
            disch_date_disp, _ = _fmt_ist_dt(disch_bill_doc.get("discharge_date") or disch_bill_doc.get("bill_date"))

        primary_doc_id = (admission_doc or {}).get("admittingDoctor") or (admission_doc or {}).get("consultingDoctor") or ""
        if not primary_doc_id and op_billing_docs:
            primary_doc_id = op_billing_docs[0].get("doctor_id") or op_billing_docs[0].get("doctorId") or op_billing_docs[0].get("doctor") or ""

        patient_info = {
            "search_mode": search_mode,
            "ip_number": canonical_ip or "—",
            "uhid": uhid or "—",
            "patient_name": p_name or "—",
            "age": (admission_doc or {}).get("age") or (patient_doc or {}).get("age") or "",
            "age_type": (admission_doc or {}).get("age_type") or (patient_doc or {}).get("age_type") or "Y",
            "gender": (patient_doc or {}).get("gender") or "",
            "mobile": (patient_doc or {}).get("mobilePhone") or "",
            "room_no": room_no or "—",
            "bed_no": bed_no or "—",
            "doctor": _resolve_emp(primary_doc_id) or (op_billing_docs[0].get("doctorName") if op_billing_docs else "") or "",
            "customer_type": cust_type,
            "insurance_company": company_name,
            "admission_date": adm_date_disp or "—",
            "discharge_date": disch_date_disp or "—",
            "is_admitted": bool((admission_doc or {}).get("is_admitted", False)),
            "is_discharged": bool((admission_doc or {}).get("is_discharged", False)),
            "is_cancelled": bool((admission_doc or {}).get("is_cancelled", False)),
            "ward_status": str((admission_doc or {}).get("ward_status") or "").strip(),
            "discharge_bill_no": str((disch_bill_doc or {}).get("bill_no") or (disch_bill_doc or {}).get("bill_number") or "").strip(),
        }

        # ── 4. Process Advance Payments (IP Mode Only) ─────────────────────────
        adv_payments_raw = _parse_json_field((admission_doc or {}).get("advance_payments")) if search_mode == "ip" else []
        if not isinstance(adv_payments_raw, list):
            adv_payments_raw = []

        # Cross-check hospital_ipadvance_refund & hospital_cashcountercollection
        ip_adv_refund_docs = (
            list(db["hospital_ipadvance_refund"].find(_ip_match(["ip_number", "ipNumber"])))
            if search_mode == "ip"
            else []
        )
        refund_by_orig_bill = {}
        for rf in ip_adv_refund_docs:
            orig_b = str(rf.get("bill_no") or rf.get("advance_bill_no") or "").strip().replace("/", "")
            if orig_b:
                refund_by_orig_bill.setdefault(orig_b, []).append(rf)

        adv_bill_nos = []
        for ap in adv_payments_raw:
            if isinstance(ap, dict):
                bn = str(ap.get("bill_no") or ap.get("bill_number") or "").strip()
                if bn:
                    adv_bill_nos.extend([bn, bn.replace("/", "")])
        cc_adv_map = {}
        if adv_bill_nos:
            for cc in db["hospital_cashcountercollection"].find({
                "$or": [{"bill_no": {"$in": adv_bill_nos}}, {"bill_number": {"$in": adv_bill_nos}}],
                "billing_category": {"$regex": "advance", "$options": "i"},
            }):
                k = str(cc.get("bill_no") or cc.get("bill_number") or "").strip().replace("/", "")
                if k:
                    cc_adv_map[k] = cc

        advance_bills = []
        for idx, ap in enumerate(adv_payments_raw):
            if not isinstance(ap, dict):
                continue
            raw_stat = str(ap.get("status") or "").strip()
            if raw_stat.lower() == "edited":
                continue

            adv_bno = str(ap.get("bill_no") or ap.get("bill_number") or ap.get("advance_id") or f"ADV-{idx + 1}").strip()
            adv_bno_clean = adv_bno.replace("/", "")
            cc_doc = cc_adv_map.get(adv_bno_clean) or {}

            amt = _to_float(ap.get("advance_amount") or ap.get("amount") or ap.get("ip_advance"))
            ip_adv_part = _to_float(ap.get("ip_advance"))
            bill_adv_part = _to_float(ap.get("billing_advance"))
            if ip_adv_part == 0.0 and bill_adv_part == 0.0:
                ip_adv_part = amt

            pd = ap.get("payment_details") if isinstance(ap.get("payment_details"), dict) else (
                cc_doc.get("payment_details") if isinstance(cc_doc.get("payment_details"), dict) else {}
            )
            pm_raw = str(pd.get("method") or ap.get("payment_mode") or cc_doc.get("payment_mode") or "").strip()

            is_refunded = bool(ap.get("is_refund")) or raw_stat.lower() == "refunded"
            is_cancelled = (
                (raw_stat.lower() in ("cancelled", "deleted"))
                or bool(ap.get("is_cancelled") is True)
                or (ap.get("is_advanceActive") is False and not is_refunded)
            )
            is_pending = (raw_stat.lower() == "pending") and not is_cancelled and not is_refunded

            if is_cancelled:
                derived_status = "Cancelled"
            elif is_refunded:
                derived_status = "Refunded"
            elif is_pending:
                derived_status = "Pending"
            else:
                derived_status = "Paid"

            if not pm_raw:
                pm_raw = "Pending" if is_pending else "Cash"

            is_credit = any(k in pm_raw.lower() for k in ("credit", "insurance", "tpa", "scheme"))
            bill_category = "Credit" if is_credit else "Cash"

            # Refunds for this advance
            ref_list = []
            seen_ref_nos = set()
            ref_amt = 0.0
            for rd in (ap.get("refund_details") if isinstance(ap.get("refund_details"), list) else []):
                if not isinstance(rd, dict):
                    continue
                rbno = str(rd.get("refund_bill_no") or "").strip().replace("/", "")
                ra = _to_float(rd.get("refunded_amount") or rd.get("refund_amount"))
                rdate, _ = _fmt_ist_dt(rd.get("refunded_date") or rd.get("created_date"))
                if rbno:
                    seen_ref_nos.add(rbno)
                ref_amt += ra
                ref_list.append({
                    "refund_bill_no": rbno or "—",
                    "refund_date": rdate or "—",
                    "refund_amount": round(ra, 2),
                    "payment_mode": rd.get("payment_mode") or "Cash",
                    "remarks": rd.get("remarks") or "",
                    "refunded_by": rd.get("refunded_by_name") or _resolve_emp(rd.get("refunded_by") or ""),
                })

            for rf in refund_by_orig_bill.get(adv_bno_clean, []):
                rbno = str(rf.get("refund_bill_no") or "").strip().replace("/", "")
                if rbno and rbno in seen_ref_nos:
                    continue
                ra = _to_float(rf.get("refund_amount") or rf.get("advance_amount"))
                rdate, _ = _fmt_ist_dt(rf.get("refund_date") or rf.get("created_date"))
                if rbno:
                    seen_ref_nos.add(rbno)
                ref_amt += ra
                ref_list.append({
                    "refund_bill_no": rbno or "—",
                    "refund_date": rdate or "—",
                    "refund_amount": round(ra, 2),
                    "payment_mode": "Cash",
                    "remarks": rf.get("remarks") or "",
                    "refunded_by": _resolve_emp(rf.get("created_by") or ""),
                })

            if is_refunded and ref_amt == 0.0:
                ref_amt = amt

            effective_amt = 0.0 if is_cancelled else max(0.0, round(amt - ref_amt, 2))
            cash_v, card_v, credit_v = _split_payment_amounts(
                effective_amt if derived_status == "Paid" else 0.0,
                pm_raw,
                pd,
                is_credit=is_credit,
            )

            dt_disp, dt_sort, dt_dstr, dt_tstr, dt_dkey = _fmt_ist_parts(
                ap.get("paid_datetime") or ap.get("paid_date") or ap.get("bill_date") or ap.get("created_date") or ap.get("date")
            )
            bt_id = str(ap.get("bill_type") or "").strip()
            bt_no = str(ap.get("billTypeNo") or "").strip().upper()
            bt_name = bt_id_map.get(bt_id) or bt_no_map.get(bt_no) or "IP Advance"

            advance_bills.append({
                "id": f"ADV_{ap.get('advance_id') or idx}_{adv_bno}",
                "module": "Advance",
                "bill_no": adv_bno,
                "advance_id": ap.get("advance_id") or "",
                "date_time": dt_disp or "—",
                "bill_date_str": dt_dstr or "Undated",
                "bill_time_str": dt_tstr or "",
                "bill_date_key": dt_dkey or "0000-00-00",
                "_sort": dt_sort or "",
                "bill_type": bt_name,
                "billing_mode": "ADVANCE",
                "bill_category": bill_category,
                "payment_mode": _format_payment_label(pm_raw, pd, fallback=pm_raw),
                "bill_status": derived_status,
                "is_cancelled": is_cancelled,
                "gross_amount": round(amt, 2),
                "discount_amount": 0.0,
                "net_amount": round(amt, 2),
                "return_refund_amount": round(ref_amt, 2),
                "effective_amount": round(effective_amt, 2),
                "cash_amount": cash_v,
                "card_upi_amount": card_v,
                "credit_amount": credit_v,
                "outlet_code": str(ap.get("outlet_code") or (admission_doc or {}).get("outlet_code") or "—"),
                "shift_no": str(ap.get("shiftno") or cc_doc.get("shift_no") or "—"),
                "created_by": ap.get("created_by_name") or _resolve_emp(ap.get("created_by") or ""),
                "doctor": _resolve_emp(ap.get("doctor") or ap.get("doctor_id") or "") or patient_info.get("doctor") or "",
                "remarks": str(ap.get("remarks") or "").strip(),
                "items": [
                    {"name": "IP Advance Deposit", "qty": 1, "rate": round(ip_adv_part, 2), "discount": 0.0, "amount": round(ip_adv_part, 2), "status": derived_status},
                    *(
                        [{"name": "Billing Advance Deposit", "qty": 1, "rate": round(bill_adv_part, 2), "discount": 0.0, "amount": round(bill_adv_part, 2), "status": derived_status}]
                        if bill_adv_part > 0
                        else []
                    ),
                ],
                "refunds_returns": ref_list,
                "payment_details": pd,
            })

        # ── 4B. Process OP Consultation / Registration Bills (OP Mode) ──────────
        op_consultation_bills = []
        if op_billing_docs:
            op_bill_nos = []
            for ob in op_billing_docs:
                bn = str(ob.get("bill_number") or ob.get("bill_no") or "").strip()
                if bn:
                    op_bill_nos.extend([bn, bn.replace("/", "")])
            op_refund_map = {}
            if op_bill_nos:
                for rf in db["hospital_refund"].find({"bill_no": {"$in": op_bill_nos}}):
                    if str(rf.get("status") or "").strip().lower() in ("cancelled", "rejected"):
                        continue
                    orig_b = str(rf.get("bill_no") or "").strip().replace("/", "")
                    if orig_b:
                        op_refund_map.setdefault(orig_b, []).append(rf)

            for idx, ob in enumerate(op_billing_docs):
                raw_bno = str(ob.get("bill_number") or ob.get("bill_no") or f"OPB-{idx + 1}").strip()
                clean_bno = raw_bno.replace("/", "")
                pd = ob.get("payment_details") if isinstance(ob.get("payment_details"), dict) else {}
                pm_raw = str(ob.get("payment_method") or ob.get("paymentMethod") or ob.get("payment_mode") or "Cash").strip()
                pd_method = str(pd.get("method") or "").strip().lower()
                is_credit = (
                    any(k in pm_raw.lower() for k in ("credit", "insurance", "tpa", "scheme", "cghs", "echs", "esic"))
                    or any(k in pd_method for k in ("credit", "insurance", "tpa", "scheme", "cghs", "echs", "esic"))
                )
                bill_category = "Credit" if is_credit else "Cash"

                raw_hist = ob.get("edit_history") if isinstance(ob.get("edit_history"), list) else []
                has_cancel_hist = any(isinstance(h, dict) and h.get("is_cancelled") for h in raw_hist)
                p_stat_raw = str(ob.get("payment_status") or ob.get("paymentStatus") or "Paid").strip()
                p_stat_l = p_stat_raw.lower()
                is_cancelled = (ob.get("is_active") is False) or (p_stat_l in ("cancelled", "deleted")) or has_cancel_hist

                reg_fee = _to_float(ob.get("registration_fee"))
                tot_fees = _to_float(ob.get("total_fees") or ob.get("totalAmount") or ob.get("total_amount"))
                cons_fee = _to_float(ob.get("consulting_fee"))
                if cons_fee == 0.0 and tot_fees > reg_fee:
                    cons_fee = max(0.0, round(tot_fees - reg_fee, 2))
                if tot_fees == 0.0:
                    tot_fees = round(reg_fee + cons_fee, 2)

                raw_did = ob.get("doctor_id") or ob.get("doctorId") or ob.get("doctor") or ""
                doc_name = _resolve_emp(raw_did) or str(ob.get("doctorName") or "").strip()

                op_refs = op_refund_map.get(clean_bno, [])
                ref_list = []
                total_ref = 0.0
                for rf in op_refs:
                    ra = abs(_to_float(rf.get("refund_amount") or rf.get("amount")))
                    rdate, _ = _fmt_ist_dt(rf.get("refund_date") or rf.get("created_date"))
                    total_ref += ra
                    ref_list.append({
                        "refund_bill_no": str(rf.get("refund_bill_no") or "—").strip(),
                        "type": "OP Bill Refund",
                        "refund_date": rdate or "—",
                        "refund_amount": round(ra, 2),
                        "payment_mode": "Cash",
                        "status": str(rf.get("status") or "Approved"),
                        "remarks": str(rf.get("remarks") or "").strip(),
                    })

                if is_cancelled:
                    derived_status = "Cancelled"
                    effective_amt = 0.0
                elif total_ref >= tot_fees - 0.01 and tot_fees > 0:
                    derived_status = "Refunded"
                    effective_amt = 0.0
                elif total_ref > 0:
                    derived_status = "Partially Refunded"
                    effective_amt = max(0.0, round(tot_fees - total_ref, 2))
                elif p_stat_l in ("paid", "settled", "completed", "billing"):
                    derived_status = "Paid"
                    effective_amt = tot_fees
                elif is_credit:
                    derived_status = "Credit Pending"
                    effective_amt = tot_fees
                elif p_stat_l in ("pending", "cash pending", "unpaid"):
                    derived_status = "Cash Pending"
                    effective_amt = tot_fees
                else:
                    derived_status = "Paid"
                    effective_amt = tot_fees

                items_clean = []
                if reg_fee > 0:
                    items_clean.append({
                        "name": "Registration Fee",
                        "qty": 1,
                        "rate": round(reg_fee, 2),
                        "discount": 0.0,
                        "amount": round(reg_fee, 2),
                        "status": "Cancelled" if is_cancelled else derived_status,
                    })
                if cons_fee > 0:
                    cons_label = f"Consultation Fee (Dr. {doc_name})" if doc_name else "Consultation Fee"
                    items_clean.append({
                        "name": cons_label,
                        "qty": 1,
                        "rate": round(cons_fee, 2),
                        "discount": 0.0,
                        "amount": round(cons_fee, 2),
                        "status": "Cancelled" if is_cancelled else derived_status,
                    })
                if not items_clean:
                    items_clean.append({
                        "name": "OP Consultation / Registration",
                        "qty": 1,
                        "rate": round(tot_fees, 2),
                        "discount": 0.0,
                        "amount": round(tot_fees, 2),
                        "status": "Cancelled" if is_cancelled else derived_status,
                    })

                cash_v, card_v, credit_v = _split_payment_amounts(
                    effective_amt if not is_cancelled else 0.0,
                    pm_raw,
                    pd,
                    is_credit=is_credit,
                )
                dt_disp, dt_sort, dt_dstr, dt_tstr, dt_dkey = _fmt_ist_parts(
                    ob.get("billed_date") or ob.get("paid_date") or ob.get("created_date")
                )
                bt_id = str(ob.get("bill_type") or "").strip()
                bt_name = bt_id_map.get(bt_id) or "OP Consultation"

                op_consultation_bills.append({
                    "id": f"OPC_{ob.get('_id') or idx}_{clean_bno}",
                    "module": "OP Consultation",
                    "bill_no": clean_bno,
                    "date_time": dt_disp or "—",
                    "bill_date_str": dt_dstr or "Undated",
                    "bill_time_str": dt_tstr or "",
                    "bill_date_key": dt_dkey or "0000-00-00",
                    "_sort": dt_sort or "",
                    "bill_type": bt_name,
                    "billing_mode": "OP CONSULTATION",
                    "bill_category": bill_category,
                    "payment_mode": _format_payment_label(pm_raw, pd, fallback=pm_raw or "Cash"),
                    "bill_status": derived_status,
                    "is_cancelled": is_cancelled,
                    "gross_amount": round(tot_fees, 2),
                    "discount_amount": 0.0,
                    "net_amount": round(tot_fees, 2),
                    "return_refund_amount": round(total_ref, 2),
                    "effective_amount": round(effective_amt, 2),
                    "cash_amount": cash_v,
                    "card_upi_amount": card_v,
                    "credit_amount": credit_v,
                    "outlet_code": str(ob.get("outlet_code") or "—"),
                    "shift_no": str(ob.get("shiftno") or "—"),
                    "created_by": _resolve_emp(ob.get("created_by") or ""),
                    "doctor": doc_name,
                    "remarks": "",
                    "items": items_clean,
                    "refunds_returns": ref_list,
                    "payment_details": pd,
                })

        # ── 5. Process Pharmacy Billing (Cash + Credit) ────────────────────────
        pharm_bill_nos = [str(b.get("bill_no")).strip() for b in pharm_docs if b.get("bill_no")]
        sales_returns_map = {}
        ward_returns_map = {}

        if pharm_bill_nos:
            for sr in db["hospital_salesreturn"].find({"bill_no": {"$in": pharm_bill_nos}}):
                bno = str(sr.get("bill_no") or "").strip()
                if bno:
                    sales_returns_map.setdefault(bno, []).append(sr)
            for wr in db["hospital_wardreturndetails"].find({"bill_no": {"$in": pharm_bill_nos}}):
                bno = str(wr.get("bill_no") or "").strip()
                if bno:
                    ward_returns_map.setdefault(bno, []).append(wr)

        # Pharmacy item name fallback map
        item_ids = set()
        for b in pharm_docs:
            for m in _parse_json_field(b.get("medicine_particulars")):
                if isinstance(m, dict) and m.get("item_id") is not None:
                    item_ids.add(m["item_id"])
                    try:
                        item_ids.add(int(m["item_id"]))
                    except Exception:
                        pass
        pharm_item_map = {}
        if item_ids:
            for pi in db["hospital_pharmacyitem"].find({"item_id": {"$in": list(item_ids)}}, {"item_id": 1, "item_name": 1}):
                iid = pi.get("item_id")
                iname = pi.get("item_name")
                if iid is not None and iname:
                    pharm_item_map[str(iid)] = iname

        pharmacy_bills = []
        for idx, pb in enumerate(pharm_docs):
            bno = str(pb.get("bill_no") or "").strip()
            b_status_raw = str(pb.get("billing_status") or "Billed").strip()
            b_status_l = b_status_raw.lower()
            is_cancelled = bool(
                pb.get("is_deleted") is True
                or pb.get("is_cancelled") is True
                or pb.get("is_active") is False
                or b_status_l in ("cancelled", "deleted")
            )

            p_mode_raw = str(pb.get("payment_mode") or "").strip()
            b_mode_raw = str(pb.get("billing_mode") or "DIRECT").strip()
            pd = pb.get("payment_details") if isinstance(pb.get("payment_details"), dict) else {}
            pd_method = str(pd.get("method") or "").strip().lower()

            is_credit = (
                any(k in p_mode_raw.lower() for k in ("credit", "insurance", "tpa", "scheme", "cghs", "echs", "esic"))
                or any(k in pd_method for k in ("credit", "insurance", "tpa", "scheme", "cghs", "echs", "esic"))
                or b_mode_raw.upper() in ("WARD REQUEST", "IP CREDIT", "CREDIT", "OT REQUEST", "DISCHARGE MEDICINE")
            )
            bill_category = "Credit" if is_credit else "Cash"

            # Clean active items
            raw_meds = _parse_json_field(pb.get("medicine_particulars"))
            items_clean = []
            price_map = {}
            for m in (raw_meds if isinstance(raw_meds, list) else []):
                if not isinstance(m, dict):
                    continue
                iid = str(m.get("item_id") or "")
                unit_mrp = _to_float(m.get("mrp") or 0)
                unit_price = unit_mrp if unit_mrp > 0 else _to_float(m.get("price") or m.get("rate") or 0)
                if iid:
                    price_map[iid] = unit_price
                    batch = str(m.get("batch_number") or "").strip()
                    if batch:
                        price_map[f"{iid}_{batch}"] = unit_price

                if not is_cancelled:
                    if m.get("is_deleted") is True or m.get("deleted_is") is True or m.get("is_active") is False:
                        continue
                    if m.get("is_out_of_stock") is True or m.get("save_later") is True or m.get("is_save_later") is True:
                        continue
                    b_qty_chk = m.get("billed_qty")
                    d_qty_chk = m.get("dispatched_qty")
                    if b_qty_chk is not None and _to_float(b_qty_chk) <= 0:
                        continue
                    if b_qty_chk is None and d_qty_chk is not None and _to_float(d_qty_chk) <= 0:
                        continue
                else:
                    b_qty_chk = m.get("billed_qty")
                    d_qty_chk = m.get("dispatched_qty")

                qty_v = _to_float(m.get("qty") or m.get("quantity") or b_qty_chk or d_qty_chk or 0)
                calc_v = _to_float(m.get("calculated_price") or 0)
                if calc_v == 0.0 and unit_price > 0 and qty_v > 0:
                    calc_v = round(unit_price * qty_v, 2)
                item_disc = _to_float(m.get("discount_amount") or 0)
                item_tot = _to_float(m.get("total") or 0) or max(0.0, round(calc_v - item_disc, 2))
                iname = str(m.get("item_name") or m.get("medicine_name") or m.get("name") or pharm_item_map.get(iid) or "Medicine").strip()

                items_clean.append({
                    "name": iname,
                    "batch_number": m.get("batch_number") or "—",
                    "qty": qty_v,
                    "rate": round(unit_price, 2),
                    "discount": round(item_disc, 2),
                    "amount": round(item_tot, 2),
                    "status": "Cancelled" if is_cancelled else b_status_raw,
                })

            items_sum = sum(it["amount"] for it in items_clean)
            gross = _to_float(pb.get("total_amount"))
            if gross == 0.0 and items_sum > 0:
                gross = round(items_sum, 2)
            discount = (
                _to_float(pb.get("overall_discount_amount"))
                or _to_float(pb.get("discount_amount"))
                or _to_float(pb.get("total_item_discount"))
            )
            net = _to_float(pb.get("net_amount"))
            if net == 0.0 and items_sum > 0:
                net = max(0.0, round(gross - discount, 2))

            # Sales Returns & Ward Returns (deduplicated)
            returns_list = []
            seen_ret_nos = set()
            total_ret = 0.0

            for sr in sales_returns_map.get(bno, []):
                rbno = str(sr.get("return_bill_no") or "").strip()
                if rbno:
                    seen_ret_nos.add(rbno)
                ra = abs(_to_float(sr.get("return_amount")))
                rdate, _ = _fmt_ist_dt(sr.get("return_bill_date") or sr.get("created_date"))
                total_ret += ra
                returns_list.append({
                    "refund_bill_no": rbno or "—",
                    "type": "Sales Return",
                    "refund_date": rdate or "—",
                    "refund_amount": round(ra, 2),
                    "payment_mode": sr.get("PaymentType") or "Cash",
                    "status": sr.get("status") or "Approved",
                    "remarks": "",
                })

            for wr in ward_returns_map.get(bno, []):
                if str(wr.get("status") or "").strip().lower() == "rejected":
                    continue
                wbno = str(wr.get("ward_return_bill_no") or "").strip()
                if wbno and wbno in seen_ret_nos:
                    continue
                if wbno:
                    seen_ret_nos.add(wbno)
                ra = abs(_to_float(wr.get("return_amount")))
                if ra == 0.0:
                    for it in _parse_json_field(wr.get("medicine_particulars")):
                        if isinstance(it, dict):
                            ra += _to_float(it.get("return_amount") or it.get("amount") or (_to_float(it.get("return_qty")) * _to_float(it.get("price") or it.get("mrp"))))
                rdate, _ = _fmt_ist_dt(wr.get("ward_return_bill_date") or wr.get("created_date"))
                total_ret += ra
                returns_list.append({
                    "refund_bill_no": wbno or "—",
                    "type": "Ward / IP Return",
                    "refund_date": rdate or "—",
                    "refund_amount": round(ra, 2),
                    "payment_mode": "Credit Adjustment" if is_credit else "Cash",
                    "status": wr.get("status") or "Approved",
                    "remarks": "",
                })

            for pr in _parse_json_field(pb.get("pending_returns")):
                if not isinstance(pr, dict):
                    continue
                if str(pr.get("status") or "").strip().lower() == "rejected":
                    continue
                rbno = str(pr.get("return_bill_no") or "").strip()
                if rbno and rbno in seen_ret_nos:
                    continue
                if rbno:
                    seen_ret_nos.add(rbno)
                pr_amt = 0.0
                for it in (pr.get("items") or []):
                    if isinstance(it, dict):
                        rq = _to_float(it.get("return_qty") or it.get("quantity") or 0)
                        iid_k = str(it.get("item_id") or "")
                        batch_k = str(it.get("batch_number") or "").strip()
                        up = _to_float(it.get("price") or it.get("rate") or it.get("mrp") or 0)
                        if up == 0.0:
                            up = price_map.get(f"{iid_k}_{batch_k}", price_map.get(iid_k, 0.0))
                        pr_amt += _to_float(it.get("return_amount") or it.get("amount") or (rq * up))
                if pr_amt > 0:
                    total_ret += pr_amt
                    rdate, _ = _fmt_ist_dt(pr.get("requested_date") or pr.get("created_date"))
                    returns_list.append({
                        "refund_bill_no": rbno or "Pending Return",
                        "type": "IP Return",
                        "refund_date": rdate or "—",
                        "refund_amount": round(pr_amt, 2),
                        "payment_mode": "Credit Adjustment" if is_credit else "Cash",
                        "status": pr.get("status") or "Pending",
                        "remarks": "",
                    })

            if is_cancelled:
                derived_status = "Cancelled"
                effective_amt = 0.0
            elif b_status_l in ("paid", "settled", "completed"):
                derived_status = "Paid"
                effective_amt = max(0.0, round(net - total_ret, 2))
            elif is_credit:
                derived_status = "Credit Pending"
                effective_amt = max(0.0, round(net - total_ret, 2))
            elif b_status_l == "pending":
                derived_status = "Cash Pending"
                effective_amt = max(0.0, round(net - total_ret, 2))
            else:
                derived_status = "Paid"
                effective_amt = max(0.0, round(net - total_ret, 2))

            cash_v, card_v, credit_v = _split_payment_amounts(
                effective_amt if not is_cancelled else 0.0,
                p_mode_raw or b_mode_raw,
                pd,
                is_credit=is_credit,
            )

            dt_disp, dt_sort, dt_dstr, dt_tstr, dt_dkey = _fmt_ist_parts(pb.get("bill_date") or pb.get("created_date"))
            bt_id = str(pb.get("bill_type") or "").strip()
            bt_name = bt_id_map.get(bt_id) or (f"Pharmacy ({b_mode_raw})" if b_mode_raw else "Pharmacy Bill")

            pharmacy_bills.append({
                "id": f"PHARM_{pb.get('_id') or idx}_{bno}",
                "module": "Pharmacy Billing",
                "bill_no": bno,
                "date_time": dt_disp or "—",
                "bill_date_str": dt_dstr or "Undated",
                "bill_time_str": dt_tstr or "",
                "bill_date_key": dt_dkey or "0000-00-00",
                "_sort": dt_sort or "",
                "bill_type": bt_name,
                "billing_mode": b_mode_raw,
                "bill_category": bill_category,
                "payment_mode": _format_payment_label(p_mode_raw or ("Credit" if is_credit else "Cash"), pd, fallback=("Credit" if is_credit else "Cash")),
                "bill_status": derived_status,
                "is_cancelled": is_cancelled,
                "gross_amount": round(gross, 2),
                "discount_amount": round(discount, 2),
                "net_amount": round(net, 2),
                "return_refund_amount": round(total_ret, 2),
                "effective_amount": round(effective_amt, 2),
                "cash_amount": cash_v,
                "card_upi_amount": card_v,
                "credit_amount": credit_v,
                "outlet_code": str(pb.get("outlet_code") or "—"),
                "shift_no": str(pb.get("shiftno") or "—"),
                "created_by": _resolve_emp(pb.get("created_by") or pb.get("pharmacist_id") or ""),
                "doctor": _resolve_emp(
                    pb.get("doctor_id") or pb.get("doctor") or pb.get("doctor_name") or pb.get("doctorName") or ""
                ) or patient_info.get("doctor") or "",
                "remarks": str(pb.get("delete_reason") or pb.get("edit_reason") or "").strip(),
                "items": items_clean,
                "refunds_returns": returns_list,
                "payment_details": pd,
            })

        # ── 6. Process Investigation Billing (Cash + Credit) ───────────────────
        invest_bill_nos = [str(inv.get("investBillNo") or "").strip() for inv in invest_docs if inv.get("investBillNo")]
        invest_refunds_map = {}
        if invest_bill_nos:
            for ir in db["hospital_investrefund"].find({"investBillNo": {"$in": invest_bill_nos}, "is_active": True}):
                bno = str(ir.get("investBillNo") or "").strip()
                if bno:
                    invest_refunds_map.setdefault(bno, []).append(ir)

        investigation_bills = []
        for idx, inv in enumerate(invest_docs):
            bno = str(inv.get("investBillNo") or inv.get("bill_no") or "").strip()
            if not bno:
                continue

            p_stat_chk = str(inv.get("paymentStatus") or inv.get("payment_status") or "").strip().lower()
            is_deleted = (
                (inv.get("is_active") is False)
                or bool(inv.get("is_cancelled") is True)
                or (bool(inv.get("is_delete_requested")) and bool(inv.get("is_approved")))
                or (p_stat_chk in ("cancelled", "deleted"))
            )
            is_del_pending = bool(inv.get("is_delete_requested")) and not is_deleted and not bool(inv.get("is_approved"))

            pm_raw = str(inv.get("paymentMethod") or inv.get("payment_mode") or "Cash").strip()
            pd = inv.get("payment_details") if isinstance(inv.get("payment_details"), dict) else {}
            pd_method = str(pd.get("method") or "").strip().lower()
            is_credit = (
                any(k in pm_raw.lower() for k in ("credit", "insurance", "tpa", "scheme", "cghs", "echs", "esic"))
                or any(k in pd_method for k in ("credit", "insurance", "tpa", "scheme", "cghs", "echs", "esic"))
            )
            bill_category = "Credit" if is_credit else "Cash"

            raw_items = _parse_json_field(inv.get("item"))
            if not isinstance(raw_items, list):
                raw_items = []

            # Refunds for this investigation bill
            refund_docs = invest_refunds_map.get(bno, [])
            refunded_tids = set()
            refund_list = []
            approved_refund_amt = 0.0
            pending_refund_amt = 0.0

            for rdoc in refund_docs:
                r_items = _parse_json_field(rdoc.get("item"))
                if not isinstance(r_items, list):
                    r_items = []
                r_amt = 0.0
                for rit in r_items:
                    if not isinstance(rit, dict):
                        continue
                    tid = rit.get("item_id") or rit.get("test_id")
                    if tid is not None:
                        refunded_tids.add(str(tid).strip())
                    qty_r = _to_float(rit.get("quantity") or 1)
                    price_r = _to_float(rit.get("price") or rit.get("rate") or 0)
                    disc_r = _to_float(rit.get("discount") or 0)
                    r_amt += max(0.0, _to_float(rit.get("finalPrice") or rit.get("amount") or (price_r * qty_r - disc_r)))
                if r_amt == 0.0:
                    r_amt = _to_float(rdoc.get("refundAmount") or rdoc.get("total") or 0)
                is_r_app = bool(rdoc.get("is_approved", False))
                if is_r_app:
                    approved_refund_amt += r_amt
                else:
                    pending_refund_amt += r_amt
                rdate, _ = _fmt_ist_dt(rdoc.get("refundBillDate") or rdoc.get("created_date"))
                refund_list.append({
                    "refund_bill_no": rdoc.get("refundBillNo") or "—",
                    "type": "Investigation Refund",
                    "refund_date": rdate or "—",
                    "refund_amount": round(r_amt, 2),
                    "payment_mode": "Credit Adjustment" if is_credit else "Cash",
                    "status": "Approved" if is_r_app else "Pending Approval",
                    "remarks": str(rdoc.get("refundRemarks") or "").strip(),
                })

            items_clean = []
            items_sum = 0.0
            for it in raw_items:
                if not isinstance(it, dict):
                    continue
                if str(it.get("status") or "").strip().lower() == "cancelled":
                    continue
                tid = str(it.get("item_id") or it.get("test_id") or "").strip()
                qty_v = _to_float(it.get("quantity") or 1)
                price_v = _to_float(it.get("price") or it.get("rate") or 0)
                disc_v = _to_float(it.get("discount") or 0)
                amt_v = max(0.0, round(price_v * qty_v - disc_v, 2))
                items_sum += amt_v
                is_it_ref = bool(tid and tid in refunded_tids)
                items_clean.append({
                    "name": str(it.get("itemName") or it.get("name") or "Investigation").strip(),
                    "billTypeNo": str(it.get("billTypeNo") or inv.get("billTypeNo") or "").strip(),
                    "qty": qty_v,
                    "rate": round(price_v, 2),
                    "discount": round(disc_v, 2),
                    "amount": round(amt_v, 2),
                    "status": "Refunded" if is_it_ref else ("Cancelled" if is_deleted else str(it.get("status") or inv.get("paymentStatus") or "")),
                })

            gross = _to_float(inv.get("total"))
            if gross == 0.0 and items_sum > 0:
                gross = round(items_sum, 2)
            discount = _to_float(inv.get("discount"))
            net = _to_float(inv.get("finalPrice"))
            if net == 0.0 and gross > 0:
                net = max(0.0, round(gross - discount, 2))

            total_ref_amt = approved_refund_amt
            p_stat_raw = str(inv.get("paymentStatus") or inv.get("payment_status") or "Pending").strip()
            p_stat_l = p_stat_raw.lower()

            if is_deleted:
                derived_status = "Cancelled"
                effective_amt = 0.0
            elif is_del_pending:
                derived_status = "Delete Initiated"
                effective_amt = max(0.0, round(net - total_ref_amt, 2))
            elif refund_list:
                if pending_refund_amt > 0:
                    derived_status = "Refund Initiated"
                elif total_ref_amt >= net - 0.01 and net > 0:
                    derived_status = "Refunded"
                else:
                    derived_status = "Partially Refunded"
                effective_amt = max(0.0, round(net - total_ref_amt, 2))
            elif p_stat_l in ("paid", "settled", "completed"):
                derived_status = "Paid"
                effective_amt = net
            elif is_credit:
                derived_status = "Credit Pending"
                effective_amt = net
            else:
                derived_status = "Cash Pending" if p_stat_l == "pending" else p_stat_raw
                effective_amt = net

            cash_v, card_v, credit_v = _split_payment_amounts(
                effective_amt if not is_deleted else 0.0,
                pm_raw,
                pd,
                is_credit=is_credit,
            )

            dt_disp, dt_sort, dt_dstr, dt_tstr, dt_dkey = _fmt_ist_parts(inv.get("investBillDate") or inv.get("created_date"))
            bt_id = str(inv.get("bill_type") or "").strip()
            bt_no = str(inv.get("billTypeNo") or "").strip().upper()
            if not bt_no and raw_items and isinstance(raw_items[0], dict):
                bt_no = str(raw_items[0].get("billTypeNo") or "").strip().upper()
            bt_name = bt_id_map.get(bt_id) or bt_no_map.get(bt_no) or "Investigation"

            investigation_bills.append({
                "id": f"INV_{inv.get('_id') or idx}_{bno}",
                "module": "Investigation Billing",
                "bill_no": bno,
                "date_time": dt_disp or "—",
                "bill_date_str": dt_dstr or "Undated",
                "bill_time_str": dt_tstr or "",
                "bill_date_key": dt_dkey or "0000-00-00",
                "_sort": dt_sort or "",
                "bill_type": bt_name,
                "billing_mode": str(inv.get("ward_request_type") or ("WARD" if inv.get("is_ward_request") else "DIRECT")),
                "bill_category": bill_category,
                "payment_mode": _format_payment_label(pm_raw, pd, fallback=pm_raw or "Cash"),
                "bill_status": derived_status,
                "is_cancelled": is_deleted,
                "gross_amount": round(gross, 2),
                "discount_amount": round(discount, 2),
                "net_amount": round(net, 2),
                "return_refund_amount": round(total_ref_amt, 2),
                "effective_amount": round(effective_amt, 2),
                "cash_amount": cash_v,
                "card_upi_amount": card_v,
                "credit_amount": credit_v,
                "outlet_code": str(inv.get("outlet_code") or "—"),
                "shift_no": str(inv.get("shiftno") or "—"),
                "created_by": _resolve_emp(inv.get("created_by") or ""),
                "doctor": _resolve_emp(
                    inv.get("doctor") or inv.get("doctor_id") or inv.get("referredBy") or inv.get("referred_by") or inv.get("doctorName") or ""
                ) or patient_info.get("doctor") or "",
                "remarks": str(inv.get("deleteRemarks") or inv.get("editRemarks") or "").strip(),
                "items": items_clean,
                "refunds_returns": refund_list,
                "payment_details": pd,
            })

        # ── 7. Process Discharge Billing (Cash + Credit) ───────────────────────
        discharge_bills = []
        for idx, dis in enumerate(disch_docs):
            bno = str(dis.get("bill_no") or dis.get("bill_number") or dis.get("insurance_bill_number") or "").replace("/", "").strip()
            if not bno:
                continue

            st_raw = str(dis.get("status") or "Billed").strip()
            st_l = st_raw.lower()
            is_cancelled = bool(dis.get("is_cancelled") is True or dis.get("is_active") is False or st_l in ("cancelled", "deleted"))

            pm_raw = str(dis.get("payment_method") or dis.get("payment_mode") or "Cash").strip()
            pd = dis.get("payment_details") if isinstance(dis.get("payment_details"), dict) else {}
            is_credit = bool(
                dis.get("is_insurance_bill")
                or any(k in pm_raw.lower() for k in ("credit", "insurance", "tpa", "scheme"))
            )
            bill_category = "Credit" if is_credit else "Cash"

            raw_items = _parse_json_field(dis.get("items"))
            if not isinstance(raw_items, list):
                raw_items = []

            items_clean = []
            items_sum = 0.0
            for it in raw_items:
                if not isinstance(it, dict):
                    continue
                qty_v = _to_float(it.get("quantity") or it.get("qty") or 1)
                rate_v = _to_float(it.get("rate") or it.get("price") or 0)
                disc_v = _to_float(it.get("discount") or 0)
                amt_v = _to_float(it.get("amount"))
                if amt_v == 0.0 and rate_v > 0 and qty_v > 0:
                    amt_v = max(0.0, round(rate_v * qty_v - disc_v, 2))
                items_sum += amt_v
                items_clean.append({
                    "name": str(it.get("itemName") or it.get("name") or it.get("category") or "Service").strip(),
                    "qty": qty_v,
                    "rate": round(rate_v, 2),
                    "discount": round(disc_v, 2),
                    "amount": round(amt_v, 2),
                    "status": "Cancelled" if is_cancelled else st_raw,
                })

            pkg_amt = _to_float(dis.get("package_amount"))
            imp_amt = _to_float(dis.get("implant_amount"))
            if (
                pkg_amt <= 0
                and imp_amt > 0
                and not any("IMPLANT" in str(it.get("name") or "").upper() for it in items_clean)
            ):
                items_clean.append({
                    "name": "IMPLANT CHARGES",
                    "qty": 1.0,
                    "rate": round(imp_amt, 2),
                    "discount": 0.0,
                    "amount": round(imp_amt, 2),
                    "status": "Cancelled" if is_cancelled else st_raw,
                })
                items_sum += imp_amt

            gross = _to_float(dis.get("total_amount"))
            if gross == 0.0 and items_sum > 0:
                gross = round(items_sum, 2)
            discount = _to_float(dis.get("discount_amount"))
            adv_adj = _to_float(dis.get("advance_amount"))
            sales_ret_adj = _to_float(dis.get("sales_return"))
            net = _to_float(dis.get("net_amount"))
            if net == 0.0 and gross > 0 and not is_cancelled:
                net = max(0.0, round(gross - discount - adv_adj - sales_ret_adj, 2))

            if is_cancelled:
                derived_status = "Cancelled"
                effective_amt = 0.0
            elif st_l in ("paid", "settled", "completed"):
                derived_status = "Paid"
                effective_amt = net
            elif is_credit or st_l == "pending":
                derived_status = "Credit Pending" if is_credit else "Cash Pending"
                effective_amt = net
            else:
                derived_status = "Paid"
                effective_amt = net

            cash_v, card_v, credit_v = _split_payment_amounts(
                effective_amt if not is_cancelled else 0.0,
                pm_raw,
                pd,
                is_credit=is_credit,
            )

            dt_disp, dt_sort, dt_dstr, dt_tstr, dt_dkey = _fmt_ist_parts(
                dis.get("bill_date") or dis.get("discharge_date") or dis.get("created_date")
            )
            bt_id = str(dis.get("bill_type") or "").strip()
            bt_no = str(dis.get("billTypeNo") or "").strip().upper()
            comp_str = str(dis.get("company_name") or company_name or "").strip()
            bt_name = bt_id_map.get(bt_id) or bt_no_map.get(bt_no) or "Discharge Bill"
            if is_credit and comp_str and comp_str.lower() not in bt_name.lower():
                bt_name = f"{bt_name} ({comp_str})"

            discharge_bills.append({
                "id": f"DISCH_{dis.get('_id') or dis.get('discharge_id') or idx}_{bno}",
                "module": "Discharge Billing",
                "bill_no": bno,
                "date_time": dt_disp or "—",
                "bill_date_str": dt_dstr or "Undated",
                "bill_time_str": dt_tstr or "",
                "bill_date_key": dt_dkey or "0000-00-00",
                "_sort": dt_sort or "",
                "bill_type": bt_name,
                "billing_mode": "INSURANCE" if dis.get("is_insurance_bill") else "DISCHARGE",
                "bill_category": bill_category,
                "payment_mode": _format_payment_label(pm_raw, pd, fallback=pm_raw or "Cash"),
                "bill_status": derived_status,
                "is_cancelled": is_cancelled,
                "gross_amount": round(gross, 2),
                "discount_amount": round(discount, 2),
                "advance_adjusted": round(adv_adj, 2),
                "net_amount": round(net, 2),
                "return_refund_amount": round(sales_ret_adj, 2),
                "effective_amount": round(effective_amt, 2),
                "cash_amount": cash_v,
                "card_upi_amount": card_v,
                "credit_amount": credit_v,
                "outlet_code": str(dis.get("outlet_code") or "—"),
                "shift_no": str(dis.get("shiftno") or "—"),
                "created_by": _resolve_emp(dis.get("created_by") or ""),
                "doctor": _resolve_emp(
                    dis.get("doctor") or dis.get("doctor_id") or dis.get("admitting_doctor") or ""
                ) or patient_info.get("doctor") or "",
                "remarks": str(dis.get("cancelled_reason") or dis.get("remarks") or "").strip(),
                "items": items_clean,
                "refunds_returns": [],
                "payment_details": pd,
            })

        # ── 8. Apply OP Cash-Only & Date Range Filters and Combine ─────────────
        def _keep_bill(row):
            if row.get("is_cancelled"):
                return False
            if cash_only:
                if row.get("bill_category") != "Cash":
                    return False
                if (
                    _to_float(row.get("credit_amount")) > 0.01
                    and _to_float(row.get("cash_amount")) <= 0.01
                    and _to_float(row.get("card_upi_amount")) <= 0.01
                ):
                    return False
            dkey = str(row.get("bill_date_key") or "").strip()
            if from_date:
                if not dkey or dkey == "0000-00-00" or dkey < from_date:
                    return False
            if to_date:
                if not dkey or dkey == "0000-00-00" or dkey > to_date:
                    return False
            return True

        advance_bills = [r for r in advance_bills if _keep_bill(r)]
        op_consultation_bills = [r for r in op_consultation_bills if _keep_bill(r)]
        pharmacy_bills = [r for r in pharmacy_bills if _keep_bill(r)]
        investigation_bills = [r for r in investigation_bills if _keep_bill(r)]
        discharge_bills = [r for r in discharge_bills if _keep_bill(r)]

        all_bills = advance_bills + op_consultation_bills + pharmacy_bills + investigation_bills + discharge_bills
        all_bills.sort(key=lambda x: (x.get("_sort") or "", x.get("bill_no") or ""), reverse=True)
        for row in all_bills:
            row.pop("_sort", None)

        return Response(
            {
                "success": True,
                "search_mode": search_mode,
                "ip_number": canonical_ip,
                "uhid": canonical_uhid,
                "from_date": from_date,
                "to_date": to_date,
                "cash_only": cash_only,
                "patient": patient_info,
                "advances": advance_bills,
                "op_consultation_bills": op_consultation_bills,
                "pharmacy_bills": pharmacy_bills,
                "investigation_bills": investigation_bills,
                "discharge_bills": discharge_bills,
                "bills": all_bills,
            },
            status=status.HTTP_200_OK,
        )

    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response(
            {"success": False, "error": f"Failed to fetch consolidated bill analysis: {str(e)}"},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )
    finally:
        if client:
            try:
                client.close()
            except Exception:
                pass
