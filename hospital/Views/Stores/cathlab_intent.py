import json
from datetime import datetime, date
from django.utils import timezone
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework import status
from django.db import connection
from bson import Decimal128, ObjectId
from decimal import Decimal

from .models import cathlabIntent, ItemMaster
from .serializer import CathLabIntentSerializer
from ..dbcollection import hms_db, department_collection


def clean_mongo_value(val):
    """
    Recursively convert MongoDB types (Decimal128, Decimal, ObjectId, datetime)
    into standard JSON-serializable Python types.
    """
    if isinstance(val, (Decimal128, Decimal)):
        f = float(str(val))
        return int(f) if f.is_integer() else f
    if isinstance(val, ObjectId):
        return str(val)
    if isinstance(val, (datetime, date)):
        return val.isoformat()
    if isinstance(val, dict):
        return {k: clean_mongo_value(v) for k, v in val.items()}
    if isinstance(val, list):
        return [clean_mongo_value(v) for v in val]
    return val


def extract_auth_info_from_token(request):
    """
    Extracts employee_id, branch_code, outlet_code, hospital_code from
    the request's Authorization JWT token and request headers/data.
    """
    token_emp_id = None
    token_branch = None
    token_outlet = None
    token_hospital = None

    auth_header = request.headers.get("Authorization") or request.META.get("HTTP_AUTHORIZATION") or ""
    if auth_header:
        token_str = str(auth_header).replace("Bearer ", "").replace("bearer ", "").strip()
        if token_str:
            try:
                import jwt
                payload = jwt.decode(token_str, options={"verify_signature": False})
                token_emp_id = (
                    payload.get("aud")
                    or payload.get("employee_id")
                    or payload.get("employeeId")
                    or payload.get("sub")
                    or payload.get("user_id")
                    or payload.get("userId")
                )
                token_branch = payload.get("branch_code") or payload.get("branch")
                token_outlet = payload.get("outlet_code") or payload.get("outlet")
                token_hospital = payload.get("hospital_code") or payload.get("hospital")
            except Exception:
                pass

    emp_id = (
        token_emp_id
        or request.data.get("auth-user-id")
        or request.data.get("created_by")
        or request.data.get("employee_id")
        or request.headers.get("Auth-User-Id")
        or request.headers.get("Employee-Id")
        or "system"
    )

    branch_code = (
        request.headers.get("Branch-Code")
        or token_branch
        or request.data.get("auth-branch-code")
        or request.data.get("branch_code")
        or "SHB001"
    )

    outlet_code = (
        request.headers.get("Outlet-Code")
        or token_outlet
        or request.data.get("auth-outlet-code")
        or request.data.get("outlet_code")
        or "OLET003"
    )

    hospital_code = (
        request.headers.get("Hospital-Code")
        or token_hospital
        or request.data.get("auth-hospital-code")
        or request.data.get("hospital_code")
        or None
    )

    return str(emp_id).strip(), str(branch_code).strip(), str(outlet_code).strip(), hospital_code


def get_financial_year_string():
    now = datetime.now()
    if now.month >= 4:
        return f"{now.year % 100:02d}{(now.year + 1) % 100:02d}"
    else:
        return f"{(now.year - 1) % 100:02d}{now.year % 100:02d}"


def generate_cathlab_intent_id():
    """
    Generates unique custom ID SINT<FY><5-digit sequence>
    Checking across both hospital_cathlabintent and hospital_storesintent
    """
    fy_str = get_financial_year_string()
    base_prefix = f"SINT{fy_str}"
    max_seq = 0
    try:
        col1 = hms_db["hospital_cathlabintent"]
        col2 = hms_db["hospital_storesintent"]
        for col in [col1, col2]:
            docs = list(col.find(
                {"intent_id": {"$regex": f"^{base_prefix}"}},
                {"intent_id": 1}
            ).sort("intent_id", -1).limit(5))
            for doc in docs:
                val = str(doc.get("intent_id", ""))
                rem = val[len(base_prefix):]
                if rem.isdigit():
                    max_seq = max(max_seq, int(rem))
    except Exception:
        pass

    new_sequence = max_seq + 1
    new_id = f"{base_prefix}{str(new_sequence).zfill(5)}"
    try:
        col1 = hms_db["hospital_cathlabintent"]
        col2 = hms_db["hospital_storesintent"]
        while col1.find_one({"intent_id": new_id}) or col2.find_one({"intent_id": new_id}):
            new_sequence += 1
            new_id = f"{base_prefix}{str(new_sequence).zfill(5)}"
    except Exception:
        pass

    return new_id


@api_view(['GET', 'POST'])
@permission_classes([AllowAny])
def get_cathlab_items(request):
    """
    Fetches items from hospital_itemmaster where department in ['DEPT027', 'Cath lab']
    and is_active == True.
    """
    try:
        item_collection = hms_db["hospital_itemmaster"]
        query = {
            "is_active": True,
            "$or": [
                {"department": "DEPT027"},
                {"department": {"$regex": "^cath", "$options": "i"}},
                {"department_name": {"$regex": "^cath", "$options": "i"}}
            ]
        }
        items = list(item_collection.find(
            query,
            {
                "item_id": 1,
                "itemName": 1,
                "hsn": 1,
                "department": 1,
                "group": 1,
                "category": 1,
                "unit_price": 1,
                "total_quantity": 1,
                "opening_stock": 1,
                "approved_quantity": 1
            }
        ).sort("itemName", 1))

        formatted = []
        for it in items:
            try:
                tot = int(float(str(it.get("total_quantity") or 0)))
            except Exception:
                tot = 0
            try:
                op = int(float(str(it.get("opening_stock") or 0)))
            except Exception:
                op = 0
            try:
                appr = int(float(str(it.get("approved_quantity") or 0)))
            except Exception:
                appr = 0
            avail = max(0, tot + op - appr)

            formatted.append({
                "item_id": it.get("item_id"),
                "itemName": it.get("itemName") or "",
                "name": it.get("itemName") or "",
                "hsn": it.get("hsn") or "-",
                "department": it.get("department") or "DEPT027",
                "unit_price": it.get("unit_price") or 0,
                "total_quantity": tot + op,
                "approved_quantity": appr,
                "available_stock": avail,
                "stock": avail
            })

        return Response(clean_mongo_value({"status": "success", "count": len(formatted), "data": formatted}), status=status.HTTP_200_OK)
    except Exception as e:
        return Response({"status": "error", "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
@permission_classes([AllowAny])
def get_cathlab_item_batches(request, item_id):
    """
    Fetches available batches and MRP from hospital_storesgrn for the specified item_id.
    """
    try:
        grn_collection = hms_db["hospital_storesgrn"]
        grns = list(grn_collection.find(
            {
                "items.item_id": str(item_id).strip(),
                "is_cancelled": {"$ne": True}
            },
            {
                "grn_number": 1,
                "date": 1,
                "items": 1
            }
        ).sort("date", -1))

        batch_map = {}
        for grn in grns:
            for it in (grn.get("items") or []):
                if str(it.get("item_id", "")).strip() == str(item_id).strip():
                    b_val = str(it.get("batch") or "").strip()
                    if not b_val:
                        continue
                    mrp_val = it.get("mrp")
                    if mrp_val is None or mrp_val == "":
                        mrp_val = it.get("unitPrice") or 0
                    if b_val not in batch_map:
                        batch_map[b_val] = {
                            "batch": b_val,
                            "mrp": mrp_val,
                            "expiry": it.get("expiry") or "",
                            "grn_number": grn.get("grn_number") or "",
                            "quantity": it.get("quantity") or 0
                        }

        batches = list(batch_map.values())
        return Response(clean_mongo_value({"status": "success", "count": len(batches), "data": batches}), status=status.HTTP_200_OK)
    except Exception as e:
        return Response({"status": "error", "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
@permission_classes([AllowAny])
def create_cathlab_intent(request):
    """
    Creates a new Cath Lab Intent requisition in hospital_cathlabintent
    with exact schema:
    {
      _id: ObjectId(...),
      created_by: '60018',
      created_date: ISODate(...),
      lastmodified_by: null,
      lastmodified_date: null,
      branch_code: 'SHB001',
      outlet_code: 'OLET003',
      hospital_code: null,
      intent_id: 'SINT262707000',
      ipnumber: '',
      is_active: true,
      date: ISODate(...),
      items: [
        {
          item_id: 'ITM26270071903',
          name: 'CD MT BOX',
          hsn: '-',
          batch: '',
          mrp: '',
          quantity: 1,
          status: 'Pending',
          approved_quantity: 0
        }
      ],
      department: 'DEPT027',
      is_approved: false,
      is_billed: false
    }
    """
    try:
        employee_id, branch_code, outlet_code, hospital_code = extract_auth_info_from_token(request)

        raw_date = request.data.get("date")
        if raw_date:
            try:
                parsed_date = datetime.strptime(str(raw_date)[:10], "%Y-%m-%d")
            except Exception:
                parsed_date = timezone.now()
        else:
            parsed_date = timezone.now()

        ipnumber = str(request.data.get("ipnumber") or "").strip()
        patient_name = str(request.data.get("patient_name") or "").strip()
        uhid = str(request.data.get("uhid") or "").strip()
        department = request.data.get("department") or "DEPT027"

        # Auto-resolve uhid and patient_name from Admission & Patient if not provided
        if (not uhid or not patient_name) and ipnumber:
            try:
                from hospital.models import Admission, Patient
                adm = Admission.objects.filter(ipNumber=ipnumber).first()
                if adm:
                    if not uhid and adm.uhid:
                        uhid = str(adm.uhid).strip()
                    if not patient_name and adm.uhid:
                        pat = Patient.objects.filter(uhid=adm.uhid).first()
                        if pat:
                            patient_name = f"{pat.firstName or ''} {pat.lastName or ''}".strip()
            except Exception:
                pass

        raw_items = request.data.get("items") or []
        if isinstance(raw_items, str):
            try:
                raw_items = json.loads(raw_items)
            except Exception:
                raw_items = []

        if not raw_items:
            return Response({"error": "Items list cannot be empty"}, status=status.HTTP_400_BAD_REQUEST)

        # Validate stock availability for every requested item
        item_ids_req = [str(it.get("item_id", "")).strip() for it in raw_items if it.get("item_id")]
        stock_docs = {
            str(d.get("item_id", "")).strip(): d
            for d in hms_db["hospital_itemmaster"].find(
                {"item_id": {"$in": item_ids_req}, "is_active": True},
                {"item_id": 1, "itemName": 1, "total_quantity": 1, "opening_stock": 1, "approved_quantity": 1}
            )
        }

        clean_items = []
        for it in raw_items:
            iid = str(it.get("item_id", "")).strip()
            qty = int(it.get("quantity") or 1)
            sdoc = stock_docs.get(iid)
            if not sdoc:
                return Response(
                    {"error": f"Item '{it.get('name') or iid}' not found or inactive in Item Master."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            tot = int(float(str(sdoc.get("total_quantity") or 0)))
            op = int(float(str(sdoc.get("opening_stock") or 0)))
            appr = int(float(str(sdoc.get("approved_quantity") or 0)))
            avail = max(0, tot + op - appr)
            if avail <= 0 or qty > avail:
                return Response(
                    {"error": f"Insufficient stock for '{sdoc.get('itemName') or it.get('name') or iid}' (Available: {avail}, Requested: {qty})."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            clean_items.append({
                "item_id": iid,
                "name": str(it.get("name") or it.get("itemName") or ""),
                "hsn": str(it.get("hsn") or "-"),
                "batch": str(it.get("batch") or ""),
                "mrp": it.get("mrp") if it.get("mrp") is not None else "",
                "quantity": qty,
                "issued_quantity": qty,
                "returned_quantity": 0,
                "status": "Approved",
                "approved_quantity": qty
            })

        intent_id = generate_cathlab_intent_id()
        now_dt = timezone.now()

        is_approved_val = request.data.get("is_approved")
        if is_approved_val is None:
            is_approved_val = True
        else:
            is_approved_val = bool(is_approved_val)

        doc = {
            "created_by": str(employee_id),
            "created_date": now_dt,
            "lastmodified_by": None,
            "lastmodified_date": None,
            "branch_code": branch_code,
            "outlet_code": outlet_code,
            "hospital_code": hospital_code,
            "intent_id": intent_id,
            "ipnumber": ipnumber,
            "patient_name": patient_name,
            "uhid": uhid,
            "is_active": True,
            "date": parsed_date,
            "items": clean_items,
            "department": department,
            "is_approved": is_approved_val,
            "is_billed": False,
            "is_hod_approved": True,
            "hod_status": "Approved"
        }

        col = hms_db["hospital_cathlabintent"]
        result = col.insert_one(doc)

        # Immediately reserve/deduct stock by incrementing approved_quantity on hospital_itemmaster
        for ci in clean_items:
            iid = ci.get("item_id")
            q = int(ci.get("quantity") or 0)
            if iid and q > 0:
                hms_db["hospital_itemmaster"].update_one(
                    {"item_id": iid},
                    {"$inc": {"approved_quantity": q}}
                )
        doc["_id"] = str(result.inserted_id)
        doc["date"] = doc["date"].isoformat() if hasattr(doc["date"], "isoformat") else str(doc["date"])
        doc["created_date"] = doc["created_date"].isoformat() if hasattr(doc["created_date"], "isoformat") else str(doc["created_date"])

        return Response(clean_mongo_value({
            "message": "Cath Lab Intent requisition created successfully",
            "intent_id": intent_id,
            "data": doc
        }), status=status.HTTP_201_CREATED)

    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET', 'POST'])
@permission_classes([AllowAny])
def get_cathlab_intents(request):
    """
    List Cath Lab Intents with optional date and search filters.
    """
    try:
        from_date = request.data.get("from_date") or request.GET.get("from_date")
        to_date = request.data.get("to_date") or request.GET.get("to_date")
        ipnumber = request.data.get("ipnumber") or request.GET.get("ipnumber")
        search = request.data.get("search") or request.GET.get("search")

        query = {"is_active": True}

        if from_date or to_date:
            query["date"] = {}
            if from_date:
                query["date"]["$gte"] = datetime.strptime(str(from_date)[:10], "%Y-%m-%d")
            if to_date:
                query["date"]["$lte"] = datetime.strptime(str(to_date)[:10], "%Y-%m-%d") + timezone.timedelta(days=1)

        if ipnumber:
            query["ipnumber"] = {"$regex": re.escape(str(ipnumber).strip()), "$options": "i"}

        if search:
            search_str = str(search).strip()
            escaped_search = re.escape(search_str)
            # Find matching IPs from Patient/Admission if user searched by patient name or UHID
            matching_ips = set()
            try:
                from hospital.models import Admission, Patient
                from django.db.models import Q
                p_q = Q(firstName__icontains=search_str) | Q(lastName__icontains=search_str) | Q(uhid__icontains=search_str)
                matched_uhids = list(Patient.objects.filter(p_q).values_list("uhid", flat=True)[:500])
                if matched_uhids:
                    adm_ips = list(Admission.objects.filter(uhid__in=matched_uhids).values_list("ipNumber", flat=True)[:500])
                    matching_ips.update(adm_ips)
            except Exception:
                pass

            or_conds = [
                {"intent_id": {"$regex": escaped_search, "$options": "i"}},
                {"ipnumber": {"$regex": escaped_search, "$options": "i"}},
                {"uhid": {"$regex": escaped_search, "$options": "i"}},
                {"patient_name": {"$regex": escaped_search, "$options": "i"}},
                {"items.name": {"$regex": escaped_search, "$options": "i"}}
            ]
            if matching_ips:
                or_conds.append({"ipnumber": {"$in": list(matching_ips)}})

            query["$or"] = or_conds

        col = hms_db["hospital_cathlabintent"]
        docs = list(col.find(query).sort("created_date", -1))

        # Dynamic enrichment of patient_name and uhid for docs (especially legacy records)
        ip_set = {str(d.get("ipnumber", "")).strip() for d in docs if str(d.get("ipnumber", "")).strip()}
        ip_to_uhid = {}
        uhid_to_name = {}

        if ip_set:
            try:
                from hospital.models import Admission, Patient
                admissions = Admission.objects.filter(ipNumber__in=list(ip_set)).values("ipNumber", "uhid")
                uhid_set = set()
                for adm in admissions:
                    ip = adm.get("ipNumber")
                    u = adm.get("uhid")
                    if ip and u:
                        ip_to_uhid[ip] = u
                        uhid_set.add(u)

                for d in docs:
                    if d.get("uhid"):
                        uhid_set.add(str(d.get("uhid")).strip())

                if uhid_set:
                    patients = Patient.objects.filter(uhid__in=list(uhid_set)).values("uhid", "firstName", "lastName")
                    for p in patients:
                        full_name = f"{p.get('firstName') or ''} {p.get('lastName') or ''}".strip()
                        uhid_to_name[p.get("uhid")] = full_name
            except Exception:
                pass

        formatted = []
        for d in docs:
            d["_id"] = str(d["_id"])
            if isinstance(d.get("date"), (datetime, date)):
                d["date"] = d["date"].isoformat()
            if isinstance(d.get("created_date"), (datetime, date)):
                d["created_date"] = d["created_date"].isoformat()

            # Ensure patient_name and uhid are populated
            ip = str(d.get("ipnumber") or "").strip()
            resolved_uhid = d.get("uhid") or ip_to_uhid.get(ip, "")
            resolved_pname = d.get("patient_name") or uhid_to_name.get(resolved_uhid, "")

            d["uhid"] = resolved_uhid
            d["patient_name"] = resolved_pname

            formatted.append(d)

        if search:
            s_lower = str(search).strip().lower()
            formatted = [
                d for d in formatted
                if s_lower in str(d.get("intent_id", "")).lower()
                or s_lower in str(d.get("ipnumber", "")).lower()
                or s_lower in str(d.get("uhid", "")).lower()
                or s_lower in str(d.get("patient_name", "")).lower()
                or any(s_lower in str(it.get("name", "")).lower() for it in d.get("items", []))
            ]

        return Response(clean_mongo_value({"status": "success", "count": len(formatted), "data": formatted}), status=status.HTTP_200_OK)
    except Exception as e:
        return Response({"status": "error", "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['PUT', 'POST'])
@permission_classes([AllowAny])
def update_cathlab_intent(request, pk=None):
    """
    Update an existing Cath Lab Intent requisition.
    Only allowed before is_billed == True and is_approved == True.
    """
    try:
        intent_pk = pk or request.data.get("intent_id")
        if not intent_pk:
            return Response({"error": "Intent ID is required"}, status=status.HTTP_400_BAD_REQUEST)

        employee_id, branch_code, outlet_code, hospital_code = extract_auth_info_from_token(request)

        col = hms_db["hospital_cathlabintent"]
        or_conds = [{"intent_id": str(intent_pk).strip()}]
        if ObjectId.is_valid(str(intent_pk).strip()):
            or_conds.append({"_id": ObjectId(str(intent_pk).strip())})

        doc = col.find_one({"$or": or_conds, "is_active": True})
        if not doc:
            return Response({"error": "Cath Lab requisition not found or already deleted"}, status=status.HTTP_404_NOT_FOUND)

        # Restrict editing only if already billed
        if doc.get("is_billed") is True:
            return Response(
                {"error": "Cannot edit requisition: It has already been billed."},
                status=status.HTTP_400_BAD_REQUEST
            )

        raw_date = request.data.get("date")
        if raw_date:
            try:
                parsed_date = datetime.strptime(str(raw_date)[:10], "%Y-%m-%d")
            except Exception:
                parsed_date = doc.get("date")
        else:
            parsed_date = doc.get("date")

        ipnumber = str(request.data.get("ipnumber") or "").strip()
        patient_name = str(request.data.get("patient_name") or "").strip()
        uhid = str(request.data.get("uhid") or "").strip()
        department = request.data.get("department") or doc.get("department", "DEPT027")

        # If not provided, resolve from Admission/Patient or preserve existing
        if not patient_name or not uhid:
            if ipnumber:
                try:
                    from hospital.models import Admission, Patient
                    adm = Admission.objects.filter(ipNumber=ipnumber).first()
                    if adm:
                        if not uhid and adm.uhid:
                            uhid = str(adm.uhid).strip()
                        if not patient_name and adm.uhid:
                            pat = Patient.objects.filter(uhid=adm.uhid).first()
                            if pat:
                                patient_name = f"{pat.firstName or ''} {pat.lastName or ''}".strip()
                except Exception:
                    pass
            if not patient_name:
                patient_name = doc.get("patient_name", "")
            if not uhid:
                uhid = doc.get("uhid", "")

        raw_items = request.data.get("items") or []
        if isinstance(raw_items, str):
            try:
                raw_items = json.loads(raw_items)
            except Exception:
                raw_items = []

        if not raw_items:
            return Response({"error": "Items list cannot be empty"}, status=status.HTTP_400_BAD_REQUEST)

        item_ids_req = [str(it.get("item_id", "")).strip() for it in raw_items if it.get("item_id")]
        stock_docs = {
            str(d.get("item_id", "")).strip(): d
            for d in hms_db["hospital_itemmaster"].find(
                {"item_id": {"$in": item_ids_req}, "is_active": True},
                {"item_id": 1, "itemName": 1, "total_quantity": 1, "opening_stock": 1, "approved_quantity": 1}
            )
        }

        prev_qty_by_item = {}
        for prev_it in (doc.get("items") or []):
            if isinstance(prev_it, dict) and prev_it.get("item_id"):
                piid = str(prev_it["item_id"]).strip()
                prev_qty_by_item[piid] = prev_qty_by_item.get(piid, 0) + int(_to_num(prev_it.get("quantity")))

        clean_items = []
        new_qty_by_item = {}
        for it in raw_items:
            iid = str(it.get("item_id", "")).strip()
            qty = int(_to_num(it.get("quantity") or 1))
            if qty <= 0:
                return Response(
                    {"error": f"Quantity must be greater than zero for '{it.get('name') or iid}'."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            sdoc = stock_docs.get(iid)
            if not sdoc:
                return Response(
                    {"error": f"Item '{it.get('name') or iid}' not found or inactive in Item Master."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            tot = _to_num(sdoc.get("total_quantity")) + _to_num(sdoc.get("opening_stock"))
            appr = _to_num(sdoc.get("approved_quantity"))
            prev_reserved = prev_qty_by_item.get(iid, 0)
            avail = max(0, tot - appr + prev_reserved)
            if avail <= 0 or qty > avail:
                return Response(
                    {"error": f"Insufficient stock for '{sdoc.get('itemName') or it.get('name') or iid}' (Available: {avail}, Requested: {qty})."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            new_qty_by_item[iid] = new_qty_by_item.get(iid, 0) + qty
            clean_items.append({
                "item_id": iid,
                "name": str(it.get("name") or it.get("itemName") or ""),
                "hsn": str(it.get("hsn") or "-"),
                "batch": str(it.get("batch") or ""),
                "mrp": it.get("mrp") if it.get("mrp") is not None else "",
                "quantity": qty,
                "status": "Pending",
                "approved_quantity": 0
            })

        # Atomically adjust approved_quantity deltas in Item Master
        item_col = hms_db["hospital_itemmaster"]
        for iid in set(prev_qty_by_item.keys()) | set(new_qty_by_item.keys()):
            delta = new_qty_by_item.get(iid, 0) - prev_qty_by_item.get(iid, 0)
            if delta != 0:
                item_col.update_one({"item_id": iid}, {"$inc": {"approved_quantity": delta}})

        now_dt = timezone.now()
        update_fields = {
            "date": parsed_date,
            "ipnumber": ipnumber,
            "patient_name": patient_name,
            "uhid": uhid,
            "department": department,
            "items": clean_items,
            "lastmodified_by": str(employee_id),
            "lastmodified_date": now_dt
        }

        col.update_one({"_id": doc["_id"]}, {"$set": update_fields})

        try:
            cathlabIntent.objects.filter(intent_id=doc.get("intent_id")).update(
                date=parsed_date.date() if isinstance(parsed_date, datetime) else parsed_date,
                ipnumber=ipnumber,
                patient_name=patient_name,
                uhid=uhid,
                items=clean_items,
                lastmodified_by=str(employee_id),
                lastmodified_date=now_dt
            )
        except Exception:
            pass

        return Response(clean_mongo_value({
            "status": "success",
            "message": "Cath Lab Intent requisition updated successfully",
            "intent_id": doc.get("intent_id")
        }), status=status.HTTP_200_OK)

    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST', 'DELETE'])
@permission_classes([AllowAny])
def delete_cathlab_intent(request, pk=None):
    """
    Soft-delete a Cath Lab Intent requisition by setting is_active = False.
    Only allowed before is_billed == True and is_approved == True.
    """
    try:
        intent_pk = pk or request.data.get("intent_id")
        if not intent_pk:
            return Response({"error": "Intent ID is required"}, status=status.HTTP_400_BAD_REQUEST)

        employee_id, _, _, _ = extract_auth_info_from_token(request)

        col = hms_db["hospital_cathlabintent"]
        or_conds = [{"intent_id": str(intent_pk).strip()}]
        if ObjectId.is_valid(str(intent_pk).strip()):
            or_conds.append({"_id": ObjectId(str(intent_pk).strip())})

        doc = col.find_one({"$or": or_conds, "is_active": True})
        if not doc:
            return Response({"error": "Cath Lab requisition not found or already deleted"}, status=status.HTTP_404_NOT_FOUND)

        # Restrict deletion only if already billed
        if doc.get("is_billed") is True:
            return Response(
                {"error": "Cannot delete requisition: It has already been billed."},
                status=status.HTTP_400_BAD_REQUEST
            )

        now_dt = timezone.now()
        col.update_one(
            {"_id": doc["_id"]},
            {"$set": {
                "is_active": False,
                "lastmodified_by": str(employee_id),
                "lastmodified_date": now_dt
            }}
        )

        try:
            cathlabIntent.objects.filter(intent_id=doc.get("intent_id")).update(
                is_active=False,
                lastmodified_by=str(employee_id),
                lastmodified_date=now_dt
            )
        except Exception:
            pass

        # Restore approved_quantity on hospital_itemmaster for unreturned items
        for it in (doc.get("items") or []):
            if not isinstance(it, dict):
                continue
            iid = str(it.get("item_id") or "").strip()
            rem_qty = int(it.get("approved_quantity") if it.get("approved_quantity") is not None else (it.get("quantity") or 0))
            if iid and rem_qty > 0:
                hms_db["hospital_itemmaster"].update_one(
                    {"item_id": iid},
                    {"$inc": {"approved_quantity": -rem_qty}}
                )
                hms_db["hospital_itemmaster"].update_one(
                    {"item_id": iid, "approved_quantity": {"$lt": 0}},
                    {"$set": {"approved_quantity": 0}}
                )

        return Response(clean_mongo_value({
            "status": "success",
            "message": "Cath Lab Intent requisition deleted successfully",
            "intent_id": doc.get("intent_id")
        }), status=status.HTTP_200_OK)

    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
@permission_classes([AllowAny])
def return_cathlab_intent(request, pk=None):
    """
    Return items from an active, unbilled Cath Lab Intent requisition and decrement
    hospital_itemmaster.approved_quantity accordingly for accurate stock & billing calculation.
    """
    try:
        intent_pk = pk or request.data.get("intent_id")
        if not intent_pk:
            return Response({"error": "Intent ID is required"}, status=status.HTTP_400_BAD_REQUEST)

        employee_id, _, _, _ = extract_auth_info_from_token(request)
        col = hms_db["hospital_cathlabintent"]
        or_conds = [{"intent_id": str(intent_pk).strip()}]
        if ObjectId.is_valid(str(intent_pk).strip()):
            or_conds.append({"_id": ObjectId(str(intent_pk).strip())})

        doc = col.find_one({"$or": or_conds, "is_active": True})
        if not doc:
            return Response({"error": "Cath Lab requisition not found or inactive"}, status=status.HTTP_404_NOT_FOUND)

        if doc.get("is_billed") is True:
            return Response(
                {"error": "Cannot return items: Requisition has already been billed."},
                status=status.HTTP_400_BAD_REQUEST
            )

        req_items = request.data.get("items") or []
        if isinstance(req_items, str):
            try:
                req_items = json.loads(req_items)
            except Exception:
                req_items = []

        ret_map = {}
        for ri in req_items:
            if not isinstance(ri, dict):
                continue
            iid = str(ri.get("item_id") or "").strip()
            rqty = int(float(str(ri.get("return_qty") or ri.get("returned_quantity") or 0)))
            if iid and rqty > 0:
                ret_map[iid] = ret_map.get(iid, 0) + rqty

        if not ret_map:
            return Response({"error": "Please enter at least one valid return quantity (> 0)."}, status=status.HTTP_400_BAD_REQUEST)

        doc_items = doc.get("items") or []
        updated_items = []
        stock_restores = []

        for it in doc_items:
            if not isinstance(it, dict):
                continue
            iid = str(it.get("item_id") or "").strip()
            curr_qty = int(it.get("quantity") or 0)
            prev_ret = int(it.get("returned_quantity") or 0)
            issued_qty = int(it.get("issued_quantity") if it.get("issued_quantity") is not None else (curr_qty + prev_ret))

            rqty = ret_map.get(iid, 0)
            if rqty > 0:
                if rqty > curr_qty:
                    return Response(
                        {"error": f"Return qty ({rqty}) exceeds remaining qty ({curr_qty}) for '{it.get('name') or iid}'."},
                        status=status.HTTP_400_BAD_REQUEST
                    )
                new_curr = curr_qty - rqty
                new_ret = prev_ret + rqty
                it["issued_quantity"] = issued_qty
                it["returned_quantity"] = new_ret
                it["quantity"] = new_curr
                it["approved_quantity"] = new_curr
                it["status"] = "Returned" if new_curr <= 0 else "Approved"
                stock_restores.append((iid, rqty))
                ret_map[iid] = 0
            updated_items.append(it)

        if not stock_restores:
            return Response({"error": "No matching items found to return."}, status=status.HTTP_400_BAD_REQUEST)

        now_dt = timezone.now()
        remarks = str(request.data.get("remarks") or "").strip()
        return_history = list(doc.get("return_history") or [])
        return_history.append({
            "returned_by": str(employee_id),
            "returned_date": now_dt.isoformat(),
            "remarks": remarks,
            "items": [{"item_id": iid, "return_qty": rq} for iid, rq in stock_restores]
        })

        col.update_one(
            {"_id": doc["_id"]},
            {"$set": {
                "items": updated_items,
                "return_history": return_history,
                "lastmodified_by": str(employee_id),
                "lastmodified_date": now_dt
            }}
        )

        for iid, rq in stock_restores:
            hms_db["hospital_itemmaster"].update_one(
                {"item_id": iid},
                {"$inc": {"approved_quantity": -rq}}
            )
            hms_db["hospital_itemmaster"].update_one(
                {"item_id": iid, "approved_quantity": {"$lt": 0}},
                {"$set": {"approved_quantity": 0}}
            )

        return Response(clean_mongo_value({
            "status": "success",
            "message": "Cath Lab items returned successfully",
            "intent_id": doc.get("intent_id"),
            "items": updated_items
        }), status=status.HTTP_200_OK)

    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET', 'POST'])
@permission_classes([AllowAny])
def get_cathlab_stock_report(request):
    """
    Returns Cath Lab department items with their current stocks, batches,
    GRN dates for each batch, and MRP.
    """
    try:
        items_col = hms_db["hospital_itemmaster"]
        grn_col = hms_db["hospital_storesgrn"]

        # Fetch all active Cath Lab items
        items = list(items_col.find(
            {
                "is_active": True,
                "$or": [
                    {"department": "DEPT027"},
                    {"department": {"$regex": "^cath", "$options": "i"}},
                    {"department_name": {"$regex": "^cath", "$options": "i"}}
                ]
            },
            {
                "item_id": 1,
                "itemName": 1,
                "total_quantity": 1,
                "opening_stock": 1,
                "approved_quantity": 1,
                "unit_price": 1,
                "hsn": 1,
                "department": 1,
                "department_name": 1
            }
        ).sort("itemName", 1))

        # Optional filters (apply in_stock_only before querying GRNs to avoid scanning unneeded items)
        search = (request.data.get("search") or request.GET.get("search") or "").strip().lower()
        in_stock_only = request.data.get("in_stock_only") or request.GET.get("in_stock_only")
        if isinstance(in_stock_only, str):
            in_stock_only = in_stock_only.lower() in ["true", "1", "yes"]

        def _to_num(val):
            if val is None or val == "":
                return 0
            try:
                f = float(str(val))
                return int(f) if f.is_integer() else round(f, 2)
            except (ValueError, TypeError):
                return 0

        total_items_count = len(items)
        item_map = {}
        for it in items:
            iid = str(it.get("item_id", "")).strip()
            if not iid:
                continue
            tot_stock = _to_num(it.get("total_quantity")) + _to_num(it.get("opening_stock"))
            appr_stock = _to_num(it.get("approved_quantity"))
            if in_stock_only and max(0, tot_stock - appr_stock) <= 0:
                continue
            item_map[iid] = it

        all_item_ids = list(item_map.keys())
        MAX_BATCHES_PER_ITEM = 5
        item_batches = {}

        if all_item_ids:
            # Stream GRNs newest-first with minimal projection and stop per item at 5 unique batches
            grn_cursor = grn_col.find(
                {
                    "items.item_id": {"$in": all_item_ids},
                    "is_cancelled": {"$ne": True}
                },
                {
                    "_id": 0,
                    "grn_number": 1,
                    "date": 1,
                    "items.item_id": 1,
                    "items.batch": 1,
                    "items.mrp": 1,
                    "items.unitPrice": 1,
                    "items.purchaseRate": 1,
                    "items.purchaseCost": 1,
                    "items.quantity": 1,
                    "items.expiry": 1
                }
            ).sort("date", -1)

            completed_items = set()
            for g in grn_cursor:
                if len(completed_items) >= len(all_item_ids):
                    break

                grn_no = g.get("grn_number") or ""
                grn_date = g.get("date")
                formatted_date = (
                    grn_date.strftime("%Y-%m-%d")
                    if hasattr(grn_date, "strftime")
                    else str(grn_date)[:10] if grn_date else ""
                )

                for gi in (g.get("items") or []):
                    iid = str(gi.get("item_id", "")).strip()
                    if iid not in item_map or iid in completed_items:
                        continue
                    b_val = str(gi.get("batch") or "").strip()
                    if not b_val:
                        continue

                    batches_for_item = item_batches.setdefault(iid, [])
                    if any(b["batch"] == b_val for b in batches_for_item):
                        continue

                    mrp_val = gi.get("mrp")
                    if mrp_val is None or mrp_val == "":
                        mrp_val = gi.get("unitPrice") or 0
                    p_rate = gi.get("unitPrice") or gi.get("purchaseRate") or 0
                    p_cost = gi.get("purchaseCost") or 0
                    qty_val = gi.get("quantity") or 0

                    batches_for_item.append({
                        "batch": b_val,
                        "grn_number": grn_no,
                        "grn_date": formatted_date,
                        "mrp": _to_num(mrp_val),
                        "purchase_rate": _to_num(p_rate),
                        "purchase_cost": _to_num(p_cost),
                        "quantity": _to_num(qty_val),
                        "expiry": gi.get("expiry") or ""
                    })
                    if len(batches_for_item) >= MAX_BATCHES_PER_ITEM:
                        completed_items.add(iid)

        # Build clean item-wise report rows with up to last 5 batches
        report_data = []
        for iid, it in item_map.items():
            tot_stock = _to_num(it.get("total_quantity")) + _to_num(it.get("opening_stock"))
            appr_stock = _to_num(it.get("approved_quantity"))
            avail_stock = max(0, tot_stock - appr_stock)
            item_name = it.get("itemName") or ""
            hsn = it.get("hsn") or "-"
            unit_price = it.get("unit_price") or 0

            batches = item_batches.get(iid, [])[:MAX_BATCHES_PER_ITEM]
            latest_b = batches[0] if batches else None
            
            top_mrp = latest_b["mrp"] if (latest_b and latest_b.get("mrp")) else _to_num(unit_price)
            top_prate = latest_b["purchase_rate"] if (latest_b and latest_b.get("purchase_rate")) else 0
            top_batch = latest_b["batch"] if latest_b else "-"
            top_grn_no = latest_b["grn_number"] if latest_b else "-"
            top_grn_date = latest_b["grn_date"] if latest_b else "-"

            report_data.append({
                "item_id": iid,
                "item_name": item_name,
                "hsn": hsn,
                "stock": avail_stock,
                "total_stock": tot_stock,
                "approved_stock": appr_stock,
                "batch": top_batch,
                "grn_number": top_grn_no,
                "grn_date": top_grn_date,
                "mrp": top_mrp,
                "purchase_rate": top_prate,
                "expiry": latest_b.get("expiry") if latest_b else "-",
                "has_batch": bool(batches),
                "batches": batches,
                "batch_count": len(batches)
            })

        filtered = report_data

        if search:
            filtered = [
                r for r in filtered
                if search in r["item_name"].lower()
                or search in r["item_id"].lower()
                or search in str(r["batch"]).lower()
                or search in str(r["grn_number"]).lower()
            ]

        return Response(clean_mongo_value({
            "status": "success",
            "count": len(filtered),
            "total_items": total_items_count,
            "data": filtered
        }), status=status.HTTP_200_OK)

    except Exception as e:
        return Response({"status": "error", "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


