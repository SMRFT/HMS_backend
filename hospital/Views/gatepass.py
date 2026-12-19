import re
import traceback

from django.views.decorators.csrf import csrf_exempt
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from pyauth.auth import HasRoleAndDataPermission
from .discharge import get_hms_db, _safe_isoformat, _to_float, _now_ist, parse_json_field


# ─────────────────────────────────────────────────────────────────────────────
# GATE PASS
# GET  /gate-pass/ -> list Sent for billing / Discharged admissions + gate pass status
# POST /gate-pass/ -> issue gate pass and store in hospital_gatepass collection
# ─────────────────────────────────────────────────────────────────────────────
@api_view(["GET", "POST"])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def gate_pass_view(request):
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

    def _ser_gp(doc):
        if not doc:
            return None
        out = dict(doc)
        if "_id" in out:
            out["_id"] = str(out["_id"])
        for dt_k in ("issued_date", "created_date", "lastmodified_date"):
            if hasattr(out.get(dt_k), "isoformat"):
                out[dt_k] = _safe_isoformat(out[dt_k])
        return out

    try:
        if request.method == "GET":
            status_filter = str(request.GET.get("status_filter") or "pending").strip().lower()
            customer_type_filter = str(request.GET.get("customer_type") or "ALL").strip().upper()
            search_q = str(request.GET.get("search") or "").strip().lower()
            page = max(1, int(request.GET.get("page") or 1))
            page_size = min(200, max(1, int(request.GET.get("page_size") or 25)))

            adm_docs = list(
                db["hospital_admission"]
                .find(
                    {
                        "is_cancelled": {"$ne": True},
                        "ward_status": {"$regex": "^(sent for billing|gate pass issued)$", "$options": "i"},
                    },
                    {
                        "_id": 0,
                        "uhid": 1,
                        "ipNumber": 1,
                        "ip_number": 1,
                        "ward_status": 1,
                        "is_discharged": 1,
                        "is_admitted": 1,
                        "admissionDateTime": 1,
                        "dischargeDateTime": 1,
                        "room_details": 1,
                        "customer_type": 1,
                        "insurance_company": 1,
                    },
                )
                .sort("_id", -1)
            )

            uhids = list({str(a.get("uhid") or "").strip() for a in adm_docs if a.get("uhid")})
            patient_map = {}
            if uhids:
                for p in db["hospital_patient"].find(
                    {"uhid": {"$in": uhids}},
                    {"uhid": 1, "salutation": 1, "firstName": 1, "middleName": 1, "lastName": 1, "patient_name": 1, "mobilePhone": 1, "mobile": 1, "age": 1, "gender": 1, "_id": 0},
                ):
                    u = str(p.get("uhid") or "").strip()
                    if u:
                        patient_map[u] = p
                        patient_map[u.upper()] = p

            room_meta = {}
            for r in db["hospital_room"].find({}, {"room_number": 1, "floor": 1, "nursing_station": 1, "_id": 0}):
                rn = str(r.get("room_number") or "").strip()
                if rn:
                    fl = str(r.get("floor") or r.get("nursing_station") or "").strip()
                    room_meta[rn.upper()] = fl
                    room_meta[re.sub(r"[\s\-_]+", "", rn).upper()] = fl

            ip_list = list({str(a.get("ipNumber") or a.get("ip_number") or "").strip() for a in adm_docs if (a.get("ipNumber") or a.get("ip_number"))})
            bill_map = {}
            gp_map = {}
            if ip_list:
                for b in db["hospital_dischargebilling"].find(
                    {"ip_number": {"$in": ip_list}, "is_cancelled": {"$ne": True}, "is_active": {"$ne": False}},
                    {"ip_number": 1, "bill_no": 1, "insurance_bill_number": 1, "status": 1, "customer_type": 1, "net_amount": 1, "_id": 0},
                ).sort("discharge_id", -1):
                    ip_k = str(b.get("ip_number") or "").strip()
                    if ip_k and ip_k not in bill_map:
                        bill_map[ip_k] = b

                for gp in db["hospital_gatepass"].find(
                    {"ip_number": {"$in": ip_list}, "is_active": {"$ne": False}}
                ).sort("created_date", -1):
                    ip_k = str(gp.get("ip_number") or "").strip()
                    if ip_k and ip_k not in gp_map:
                        gp_map[ip_k] = _ser_gp(gp)

                missing_emp_ids = list({
                    str(g.get("issued_by") or "").strip()
                    for g in gp_map.values()
                    if g and (not g.get("issued_by_name") or str(g.get("issued_by_name")).strip() == str(g.get("issued_by") or "").strip()) and g.get("issued_by")
                })
                if missing_emp_ids:
                    emp_map = {}
                    try:
                        g_db = client["Global"]
                        for emp in g_db["backend_diagnostics_profile"].find(
                            {"employeeId": {"$in": missing_emp_ids}},
                            {"employeeId": 1, "employeeName": 1, "firstName": 1, "lastName": 1, "_id": 0},
                        ):
                            eid = str(emp.get("employeeId") or "").strip()
                            ename = (emp.get("employeeName") or f"{emp.get('firstName', '')} {emp.get('lastName', '')}".strip()).strip()
                            if eid and ename:
                                emp_map[eid] = ename
                    except Exception:
                        pass
                    for g in gp_map.values():
                        eid = str((g or {}).get("issued_by") or "").strip()
                        if g and eid in emp_map:
                            g["issued_by_name"] = emp_map[eid]

            rows = []
            pending_count = 0
            issued_count = 0
            for adm in adm_docs:
                uhid = str(adm.get("uhid") or "").strip()
                ip_no = str(adm.get("ipNumber") or adm.get("ip_number") or "").strip()
                pat = patient_map.get(uhid) or patient_map.get(uhid.upper()) or {}
                pat_name = str(pat.get("patient_name") or "").strip()
                if not pat_name:
                    pat_name = " ".join(
                        part for part in [
                            str(pat.get("salutation") or "").strip(),
                            str(pat.get("firstName") or "").strip(),
                            str(pat.get("middleName") or "").strip(),
                            str(pat.get("lastName") or "").strip(),
                        ]
                        if part
                    ).strip()

                r_details = parse_json_field(adm.get("room_details") or [])
                active_rm = next((r for r in reversed(r_details) if isinstance(r, dict) and r.get("is_roomActive")), None)
                if not active_rm and r_details and isinstance(r_details[-1], dict):
                    active_rm = r_details[-1]
                room_no = str((active_rm or {}).get("roomNo") or (active_rm or {}).get("roomNumber") or "").strip()
                bed_no = str((active_rm or {}).get("bedNo") or (active_rm or {}).get("bedNumber") or "").strip()
                floor = room_meta.get(room_no.upper()) or room_meta.get(re.sub(r"[\s\-_]+", "", room_no).upper()) or ""

                bill_info = bill_map.get(ip_no)
                if not bill_info:
                    continue
                bill_no = str(bill_info.get("insurance_bill_number") or bill_info.get("bill_no") or "").strip()
                bill_status = str(bill_info.get("status") or "").strip()
                if not bill_no or not bill_status:
                    continue

                cust_type = str(adm.get("customer_type") or bill_info.get("customer_type") or "GENERAL").strip().upper()
                b_status_lower = bill_status.lower()
                is_insurance = "INSURANCE" in cust_type
                if is_insurance:
                    if b_status_lower not in ("billed", "paid"):
                        continue
                else:
                    if b_status_lower != "paid":
                        continue

                if customer_type_filter and customer_type_filter != "ALL":
                    if cust_type != customer_type_filter:
                        continue

                gp_doc = gp_map.get(ip_no)

                if search_q:
                    hay = " ".join([
                        uhid, ip_no, pat_name, room_no, bill_no,
                        str((gp_doc or {}).get("gate_pass_no") or ""),
                    ]).lower()
                    if search_q not in hay:
                        continue

                if gp_doc:
                    issued_count += 1
                else:
                    pending_count += 1

                if status_filter == "pending" and gp_doc:
                    continue
                if status_filter == "issued" and not gp_doc:
                    continue

                rows.append({
                    "uhid": uhid,
                    "ip_number": ip_no,
                    "patient_name": pat_name,
                    "mobile": pat.get("mobilePhone") or pat.get("mobile") or "",
                    "age": pat.get("age") or "",
                    "gender": pat.get("gender") or "",
                    "room_no": room_no,
                    "bed_no": bed_no,
                    "floor": floor,
                    "ward_status": adm.get("ward_status") or "",
                    "customer_type": cust_type,
                    "insurance_company": adm.get("insurance_company") or "",
                    "admission_date": _safe_isoformat(adm.get("admissionDateTime")),
                    "discharge_date": _safe_isoformat(adm.get("dischargeDateTime")),
                    "bill_no": bill_no,
                    "bill_status": bill_status,
                    "net_amount": _to_float(bill_info.get("net_amount")),
                    "gate_pass": gp_doc,
                })

            total = len(rows)
            total_pages = max(1, (total + page_size - 1) // page_size)
            start = (page - 1) * page_size
            paged = rows[start:start + page_size]

            return Response({
                "success": True,
                "data": paged,
                "count": total,
                "counts": {
                    "pending": pending_count,
                    "issued": issued_count,
                    "all": pending_count + issued_count,
                },
                "total_pages": total_pages,
                "current_page": page,
            }, status=status.HTTP_200_OK)

        if request.method == "POST":
            data = request.data if isinstance(request.data, dict) else {}
            ip_no = str(data.get("ip_number") or "").strip()
            if not ip_no:
                return Response({"success": False, "error": "ip_number is required"}, status=status.HTTP_400_BAD_REQUEST)

            existing_gp = db["hospital_gatepass"].find_one({"ip_number": ip_no, "is_active": {"$ne": False}})
            if existing_gp:
                return Response(
                    {"success": False, "error": f"Gate pass {existing_gp.get('gate_pass_no')} already issued for {ip_no}"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            now_dt = _now_ist()
            fy = f"{(now_dt.year - 1) % 100:02d}{now_dt.year % 100:02d}" if now_dt.month < 4 else f"{now_dt.year % 100:02d}{(now_dt.year + 1) % 100:02d}"
            ctr = db["counters"].find_one_and_update(
                {"_id": f"gate_pass_{fy}"},
                {"$inc": {"seq": 1}},
                upsert=True,
                return_document=True,
            )
            seq_num = int((ctr or {}).get("seq") or 1)
            gate_pass_no = f"GP/{fy}/{seq_num:06d}"

            issued_by_name = str(data.get("issued_by_name") or "").strip()
            if (not issued_by_name or issued_by_name == str(user_id).strip()) and user_id and str(user_id) != "system":
                try:
                    g_db = client["Global"]
                    emp_doc = g_db["backend_diagnostics_profile"].find_one(
                        {"employeeId": str(user_id).strip()},
                        {"employeeName": 1, "firstName": 1, "lastName": 1, "_id": 0},
                    )
                    if emp_doc:
                        resolved_name = (emp_doc.get("employeeName") or f"{emp_doc.get('firstName', '')} {emp_doc.get('lastName', '')}".strip()).strip()
                        if resolved_name:
                            issued_by_name = resolved_name
                except Exception:
                    pass

            doc = {
                "gate_pass_no": gate_pass_no,
                "hospital_code": hospital_code,
                "branch_code": branch_code,
                "uhid": str(data.get("uhid") or "").strip(),
                "ip_number": ip_no,
                "patient_name": str(data.get("patient_name") or "").strip(),
                "room_no": str(data.get("room_no") or "").strip(),
                "bed_no": str(data.get("bed_no") or "").strip(),
                "floor": str(data.get("floor") or "").strip(),
                "bill_no": str(data.get("bill_no") or "").strip(),
                "bill_status": str(data.get("bill_status") or "").strip(),
                "attender_name": str(data.get("attender_name") or "").strip(),
                "remarks": str(data.get("remarks") or "").strip(),
                "status": "Issued",
                "issued_by": str(user_id),
                "issued_by_name": issued_by_name or str(user_id),
                "issued_date": now_dt,
                "created_by": str(user_id),
                "created_date": now_dt,
                "is_active": True,
            }
            db["hospital_gatepass"].insert_one(doc)

            adm_doc = db["hospital_admission"].find_one(
                {"ipNumber": ip_no},
                {"ward_status": 1, "ward_status_history": 1},
            ) or {}
            prev_ws = adm_doc.get("ward_status")
            raw_hist = adm_doc.get("ward_status_history")
            updated_hist = list(raw_hist) if isinstance(raw_hist, list) else []
            updated_hist.append({
                "previous_status": prev_ws,
                "status": "Gate Pass issued",
                "updated_by": str(user_id),
                "updated_at": now_dt.isoformat(),
                "source": "gate_pass_issue",
            })

            db["hospital_admission"].update_one(
                {"ipNumber": ip_no},
                {"$set": {
                    "gate_pass_issued": True,
                    "gate_pass_no": gate_pass_no,
                    "gate_pass_date": now_dt,
                    "ward_status": "Gate Pass issued",
                    "ward_status_history": updated_hist,
                    "lastmodified_by": str(user_id),
                    "lastmodified_date": now_dt,
                }},
            )
            return Response({"success": True, "data": _ser_gp(doc)}, status=status.HTTP_201_CREATED)

    except Exception as e:
        traceback.print_exc()
        return Response({"success": False, "error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
