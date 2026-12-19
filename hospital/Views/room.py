from rest_framework.response import Response
from django.http import JsonResponse
from rest_framework import status
from pymongo import MongoClient
import os
import re
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from pyauth.auth import HasRoleAndDataPermission
from django.views.decorators.csrf import csrf_exempt
import json
from uuid import uuid4
from django.utils import timezone as tz, timezone
from datetime import datetime, timedelta
import traceback

from .admission import _now_ist, _now_ist_iso, _normalize_ist_timestamps, _to_ist_dt, _to_ist_iso

from ..models import Block, RoomCategory, Room, Admission, Patient, RoomBooking, RoomKitItems, RoomServiceDescription, NursingStation
from ..serializers import (
    BlockSerializer,
    RoomCategorySerializer,
    RoomSerializer,
    RoomKitItemsSerializer,
    RoomServiceDescriptionSerializer,
    NursingStationSerializer
)

# ─────────────────────────────────────────────────────────────────────────────
# _safe_list + _save_admission
#
# _save_admission is the ONE function that should be called instead of
# adm.save() anywhere the Admission model is touched in this file.
# It always:
#   1. Assigns all 3 array fields as Python lists before save.
#   2. Calls adm.save().
#   3. Forces native BSON arrays in MongoDB via a direct update_one.
#
# This prevents Djongo from stringifying JSONFields on PATCH/PUT requests
# where only some fields were modified.
# ─────────────────────────────────────────────────────────────────────────────

def _safe_list(value):
    """Always return a Python list from a JSONField value (list, string, or None)."""
    if isinstance(value, list):
        return value
    if value is None:
        return []
    if isinstance(value, str):
        value = value.strip()
        if not value or value in ("null", "None", "[]", "{}"):
            return []
        try:
            import json as _j
            parsed = _j.loads(value)
            return parsed if isinstance(parsed, list) else [parsed] if isinstance(parsed, dict) else []
        except Exception:
            return []
    return []


def _save_admission(adm, room_details, shifting_details, advance_payments):
    """
    Assign all 3 JSON array fields, call adm.save(), then force native
    BSON arrays in MongoDB. Always pass the in-memory lists you built —
    never re-read from ORM after save.
    """
    import json
    def make_serializable(data):
        return json.loads(json.dumps(data, default=str))

    rd = make_serializable(room_details     if isinstance(room_details,     list) else _safe_list(room_details))
    sd = make_serializable(shifting_details if isinstance(shifting_details, list) else _safe_list(shifting_details))
    ap = make_serializable(advance_payments if isinstance(advance_payments, list) else _safe_list(advance_payments))

    adm.room_details       = rd
    adm.roomShitingDetails = sd
    adm.advance_payments   = ap
    adm.save()

    try:
        client, hms_db = _get_hms_db()
        res = hms_db["hospital_admission"].update_one(
            {"ipNumber": str(adm.ipNumber), "is_admitted": True},
            {"$set": {
                "room_details":       rd,
                "roomShitingDetails": sd,
                "advance_payments":   ap,
            }}
        )
        if res.matched_count == 0:
            hms_db["hospital_admission"].update_one(
                {"ipNumber": str(adm.ipNumber)},
                {"$set": {
                    "room_details":       rd,
                    "roomShitingDetails": sd,
                    "advance_payments":   ap,
                }}
            )
    except Exception as ex:
        print(f"[_save_admission] Mongo sync failed for {adm.ipNumber}: {ex}")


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

def _save_room(room, services=None, beds=None, room_kits=None):
    """
    Save Room model instance and force native BSON arrays in MongoDB for
    services, beds, and room_kits.
    """
    import json
    def make_serializable(data):
        return json.loads(json.dumps(data, default=str))

    svc = make_serializable(services if isinstance(services, list) else _safe_list(getattr(room, "services", [])))
    bd  = make_serializable(beds     if isinstance(beds,     list) else _safe_list(getattr(room, "beds", [])))
    rk  = make_serializable(room_kits if isinstance(room_kits, list) else _safe_list(getattr(room, "room_kits", [])))

    room.services  = svc
    room.beds      = bd
    room.room_kits = rk
    room.save()

    try:
        MONGO_URI = os.getenv("GLOBAL_DB_HOST")
        if MONGO_URI:
            client = MongoClient(MONGO_URI)
            db_name = os.getenv("HMS_DB_NAME", "HMS")
            client[db_name]["hospital_room"].update_one(
                {"room_number": str(room.room_number)},
                {"$set": {
                    "services":  svc,
                    "beds":      bd,
                    "room_kits": rk,
                }}
            )
    except Exception as ex:
        print(f"[_save_room] Mongo sync failed for {room.room_number}: {ex}")


_mongo_client = None

def _get_hms_db():
    global _mongo_client
    if _mongo_client is None:
        _mongo_client = MongoClient(os.getenv('GLOBAL_DB_HOST'), maxPoolSize=50, connectTimeoutMS=5000)
    hms_db = _mongo_client[os.getenv("HMS_DB_NAME", "HMS")]
    return _mongo_client, hms_db


_room_indexes_created = False


def _ensure_room_indexes(hms_db):
    global _room_indexes_created
    if _room_indexes_created:
        return
    def _safe_idx(coll, keys, **kwargs):
        try:
            hms_db[coll].create_index(keys, background=True, **kwargs)
        except Exception:
            pass

    # Hospital Admission indexes
    _safe_idx("hospital_admission", [("hospital_code", 1), ("branch_code", 1), ("is_admitted", 1), ("is_discharged", 1)])
    _safe_idx("hospital_admission", [("uhid", 1)])
    _safe_idx("hospital_admission", [("ipNumber", 1)])
    _safe_idx("hospital_admission", [("hospital_code", 1), ("branch_code", 1), ("ipNumber", 1)])
    _safe_idx("hospital_admission", [("hospital_code", 1), ("branch_code", 1), ("uhid", 1)])
    _safe_idx("hospital_admission", [("room_details.roomNo", 1), ("room_details.bedNo", 1)])
    _safe_idx("hospital_admission", [("roomShitingDetails.newRoomNo", 1), ("roomShitingDetails.newBedNo", 1)])
    _safe_idx("hospital_admission", [("roomShitingDetails.shiftingDateTime", -1)])
    _safe_idx("hospital_admission", [("lastmodified_date", -1)])
    _safe_idx("hospital_admission", [("admissionDateTime", -1)])

    # Patient indexes
    _safe_idx("hospital_patient", [("hospital_code", 1), ("uhid", 1)])
    _safe_idx("hospital_patient", [("uhid", 1)])

    # Room indexes
    _safe_idx("hospital_room", [("hospital_code", 1), ("branch_code", 1), ("is_active", 1)])
    _safe_idx("hospital_room", [("hospital_code", 1), ("branch_code", 1), ("room_number", 1)])
    _safe_idx("hospital_room", [("room_number", 1)])
    _safe_idx("hospital_room", [("floor", 1), ("room_number", 1)])

    # RoomBooking indexes
    _safe_idx("hospital_roombooking", [("hospital_code", 1), ("branch_code", 1), ("is_booked", 1), ("room_shifted", 1)])
    _safe_idx("hospital_roombooking", [("ip_number", 1)])
    _safe_idx("hospital_roombooking", [("hospital_code", 1), ("branch_code", 1), ("ip_number", 1)])
    _safe_idx("hospital_roombooking", [("room_number", 1), ("bed_number", 1)])

    # Master tables indexes
    _safe_idx("hospital_block", [("hospital_code", 1), ("branch_code", 1), ("is_active", 1)])
    _safe_idx("hospital_roomcategory", [("hospital_code", 1), ("branch_code", 1), ("is_active", 1)])
    _safe_idx("hospital_nursingstation", [("hospital_code", 1), ("branch_code", 1), ("is_active", 1)])
    _safe_idx("hospital_roomservicedescription", [("hospital_code", 1), ("branch_code", 1), ("is_active", 1)])
    _safe_idx("hospital_roomkititems", [("hospital_code", 1), ("branch_code", 1), ("is_active", 1)])

    _room_indexes_created = True


# --------------------------------------------------
# BLOCK
# --------------------------------------------------
@api_view(["GET", "POST", "PUT", "DELETE"])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def block_view(request, pk=None):

    employee_id = (
        request.data.get('auth-user-id') or
        request.headers.get('auth-user-id') or
        "system"
    )

    hospital_code = (
        request.data.get("auth-hospital-code") or
        request.headers.get("auth-hospital-code") or
        "system"
    )

    branch_code = (
        request.data.get("auth-branch-code") or
        request.headers.get("Branch-Code") or
        "system"
    )

    # ── GET ─────────────────────────────────────────────
    if request.method == "GET":

        if pk:
            try:
                block = Block.objects.get(
                    block_id=pk,
                    hospital_code=hospital_code,
                    branch_code=branch_code
                )
                if not block.is_active:
                    return Response({"error": "Block not found"}, status=404)
            except Block.DoesNotExist:
                return Response({"error": "Block not found"}, status=404)

            serializer = BlockSerializer(block)
            return Response(serializer.data)

        # list
        all_blocks = Block.objects.filter(
            hospital_code=hospital_code,
            branch_code=branch_code
        ).order_by("block_id")

        blocks = [b for b in all_blocks if b.is_active]

        serializer = BlockSerializer(blocks, many=True)
        return Response(serializer.data)


    # ── POST ─────────────────────────────────────────────
    if request.method == "POST":

        data = request.data.copy()
        data["hospital_code"] = hospital_code
        data["branch_code"] = branch_code

        serializer = BlockSerializer(data=data)
        if serializer.is_valid():
            serializer.save(
                created_by=employee_id,
                created_date=timezone.now(),
                is_active=True
            )
            return Response(serializer.data, status=201)

        return Response(serializer.errors, status=400)


    # ── PUT ─────────────────────────────────────────────
    if request.method == "PUT":

        if not pk:
            return Response({"error": "Block ID required"}, status=400)

        try:
            block = Block.objects.get(
                block_id=pk,
                hospital_code=hospital_code,
                branch_code=branch_code
            )

            if not block.is_active:
                return Response({"error": "Block not found"}, status=404)

        except Block.DoesNotExist:
            return Response({"error": "Block not found"}, status=404)

        serializer = BlockSerializer(block, data=request.data, partial=True)

        if serializer.is_valid():
            serializer.save(
                lastmodified_by=employee_id,
                lastmodified_date=timezone.now()
            )
            return Response(serializer.data)

        return Response(serializer.errors, status=400)


    # ── DELETE (SOFT DELETE) ─────────────────────────────
    if request.method == "DELETE":

        if not pk:
            return Response({"error": "Block ID required"}, status=400)

        try:
            block = Block.objects.get(
                block_id=pk,
                hospital_code=hospital_code,
                branch_code=branch_code
            )

            if not block.is_active:
                return Response({"error": "Block not found"}, status=404)

        except Block.DoesNotExist:
            return Response({"error": "Block not found"}, status=404)

        block.is_active = False
        block.lastmodified_by = employee_id
        block.lastmodified_date = timezone.now()
        block.save()

        return Response({"message": "Deleted successfully"}, status=200)
        

# --------------------------------------------------
# ROOM CATEGORY
# --------------------------------------------------
@api_view(["GET", "POST", "PUT", "DELETE"])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def room_category_view(request, pk=None):

    employee_id = (
        request.data.get('auth-user-id') or
        request.headers.get('auth-user-id') or
        "system"
    )

    hospital_code = (
        request.data.get("auth-hospital-code") or
        request.headers.get("auth-hospital-code") or
        "system"
    )

    branch_code = (
        request.data.get("auth-branch-code") or
        request.headers.get("Branch-Code") or
        "system"
    )

    # ── GET ─────────────────────────────────────────
    if request.method == "GET":

        if pk:
            try:
                category = RoomCategory.objects.get(
                    room_category_id=pk,
                    hospital_code=hospital_code,
                    branch_code=branch_code
                )
                if not category.is_active:
                    return Response({"error": "Room category not found"}, status=404)
            except RoomCategory.DoesNotExist:
                return Response({"error": "Room category not found"}, status=404)

            serializer = RoomCategorySerializer(category)
            return Response(serializer.data)

        # list
        all_categories = RoomCategory.objects.filter(
            hospital_code=hospital_code,
            branch_code=branch_code
        ).order_by("room_category_id")

        categories = [c for c in all_categories if c.is_active]

        serializer = RoomCategorySerializer(categories, many=True)
        return Response(serializer.data)


    # ── POST ────────────────────────────────────────
    if request.method == "POST":

        data = request.data.copy()
        data["hospital_code"] = hospital_code
        data["branch_code"] = branch_code

        serializer = RoomCategorySerializer(data=data)

        if serializer.is_valid():
            serializer.save(
                created_by=employee_id,
                created_date=timezone.now(),
                lastmodified_by=employee_id,
                lastmodified_date=timezone.now(),
                is_active=True
            )
            return Response(serializer.data, status=201)

        return Response(serializer.errors, status=400)


    # ── PUT ─────────────────────────────────────────
    if request.method == "PUT":

        if not pk:
            return Response({"error": "Room Category ID required"}, status=400)

        try:
            category = RoomCategory.objects.get(
                room_category_id=pk,
                hospital_code=hospital_code,
                branch_code=branch_code
            )
            if not category.is_active:
                return Response({"error": "Room category not found"}, status=404)
        except RoomCategory.DoesNotExist:
            return Response({"error": "Room category not found"}, status=404)

        serializer = RoomCategorySerializer(
            category,
            data=request.data,
            partial=True
        )

        if serializer.is_valid():
            serializer.save(
                lastmodified_by=employee_id,
                lastmodified_date=timezone.now()
            )
            return Response(serializer.data)

        return Response(serializer.errors, status=400)


    # ── DELETE (SOFT DELETE) ─────────────────────────
    if request.method == "DELETE":

        if not pk:
            return Response({"error": "Room Category ID required"}, status=400)

        try:
            category = RoomCategory.objects.get(
                room_category_id=pk,
                hospital_code=hospital_code,
                branch_code=branch_code
            )
            if not category.is_active:
                return Response({"error": "Room category not found"}, status=404)
        except RoomCategory.DoesNotExist:
            return Response({"error": "Room category not found"}, status=404)

        category.is_active = False
        category.lastmodified_by = employee_id
        category.lastmodified_date = timezone.now()
        category.save()

        return Response({"message": "Deleted successfully"}, status=200)


# --------------------------------------------------
# NURSING STATION
# --------------------------------------------------
@api_view(["GET", "POST", "PUT", "DELETE"])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def nursingstation_view(request, pk=None):

    employee_id = (
        request.data.get('auth-user-id') or
        request.headers.get('auth-user-id') or
        "system"
    )

    hospital_code = (
        request.data.get("auth-hospital-code") or
        request.headers.get("auth-hospital-code") or
        "system"
    )

    branch_code = (
        request.data.get("auth-branch-code") or
        request.headers.get("Branch-Code") or
        "system"
    )

    # ── GET ─────────────────────────────────────────────
    if request.method == "GET":

        if pk:
            try:
                nursingstation = NursingStation.objects.get(
                    ward_id=pk,
                    hospital_code=hospital_code,
                    branch_code=branch_code
                )
                if not nursingstation.is_active:
                    return Response({"error": "NursingStation not found"}, status=404)
            except NursingStation.DoesNotExist:
                return Response({"error": "NursingStation not found"}, status=404)

            serializer = NursingStationSerializer(nursingstation)
            return Response(serializer.data)

        # List
        all_wards = NursingStation.objects.filter(
            hospital_code=hospital_code,
            branch_code=branch_code
        ).order_by("ward_id")

        wards = [w for w in all_wards if w.is_active]

        serializer = NursingStationSerializer(wards, many=True)
        return Response(serializer.data)


    # ── POST ─────────────────────────────────────────────
    if request.method == "POST":

        data = request.data.copy()
        data["hospital_code"] = hospital_code
        data["branch_code"] = branch_code

        serializer = NursingStationSerializer(data=data)
        if serializer.is_valid():
            serializer.save(
                created_by=employee_id,
                created_date=timezone.now(),
                is_active=True
            )
            return Response(serializer.data, status=201)

        return Response(serializer.errors, status=400)


    # ── PUT ─────────────────────────────────────────────
    if request.method == "PUT":

        if not pk:
            return Response({"error": "NursingStation ID required"}, status=400)

        try:
            nursingstation = NursingStation.objects.get(
                ward_id=pk,
                hospital_code=hospital_code,
                branch_code=branch_code
            )
            if not nursingstation.is_active:
                return Response({"error": "NursingStation not found"}, status=404)
        except NursingStation.DoesNotExist:
            return Response({"error": "NursingStation not found"}, status=404)

        serializer = NursingStationSerializer(
            nursingstation,
            data=request.data,
            partial=True
        )

        if serializer.is_valid():
            serializer.save(
                lastmodified_by=employee_id,
                lastmodified_date=timezone.now()
            )
            return Response(serializer.data)

        return Response(serializer.errors, status=400)


    # ── DELETE ─────────────────────────────────────────────
    if request.method == "DELETE":

        if not pk:
            return Response({"error": "NursingStation ID required"}, status=400)

        try:
            nursingstation = NursingStation.objects.get(
                ward_id=pk,
                hospital_code=hospital_code,
                branch_code=branch_code
            )
            if not nursingstation.is_active:
                return Response({"error": "NursingStation not found"}, status=404)
        except NursingStation.DoesNotExist:
            return Response({"error": "NursingStation not found"}, status=404)

        nursingstation.is_active = False
        nursingstation.lastmodified_by = employee_id
        nursingstation.lastmodified_date = timezone.now()
        nursingstation.save()

        return Response({"message": "Deleted successfully"}, status=200)
    

# --------------------------------------------------
# ROOM SERVICE DESCRIPTION
# --------------------------------------------------
@api_view(["GET", "POST", "PUT", "DELETE"])
@permission_classes([AllowAny])
@csrf_exempt
def room_service_description_view(request, pk=None):

    employee_id = (
        request.data.get('auth-user-id') or
        request.headers.get('auth-user-id') or
        "system"
    )

    hospital_code = (
        request.data.get("auth-hospital-code") or
        request.headers.get("auth-hospital-code") or
        request.query_params.get("hospital_code") or
        "system"
    )

    branch_code = (
        request.data.get("auth-branch-code") or
        request.headers.get("Branch-Code") or
        request.query_params.get("branch_code") or
        "system"
    )


    # ── GET ─────────────────────────────────────────
    if request.method == "GET":
        client, db = _get_hms_db()
        col = db["hospital_roomservicedescription"]

        if pk:
            q_get = {"is_active": {"$ne": False}}
            if str(pk).isdigit():
                q_get["description_id"] = int(pk)
            else:
                q_get["$or"] = [{"description_id": pk}, {"_id": str(pk)}]
            if hospital_code and hospital_code != "system":
                q_get["hospital_code"] = hospital_code
            if branch_code and branch_code != "system":
                q_get["branch_code"] = branch_code
            doc = col.find_one(q_get)
            if not doc:
                return Response({"error": "RoomServiceDescription not found"}, status=404)
            doc["_id"] = str(doc["_id"])
            doc["description"] = doc.get("description_name")
            return Response(doc)

        # list
        q_filter = {"is_active": {"$ne": False}}
        if hospital_code and hospital_code != "system":
            q_filter["hospital_code"] = hospital_code
        if branch_code and branch_code != "system":
            q_filter["branch_code"] = branch_code

        search = (request.query_params.get("search") or request.GET.get("search") or "").strip()
        if search:
            q_filter["description_name"] = re.compile(re.escape(search), re.IGNORECASE)

        cursor = col.find(q_filter).sort("description_id", 1)
        items = []
        for d in cursor:
            d["_id"] = str(d["_id"])
            d["description"] = d.get("description_name")
            items.append(d)

        return Response(items)


    # ── POST ─────────────────────────────────────────
    if request.method == "POST":

        data = request.data.copy()
        data["hospital_code"] = hospital_code
        data["branch_code"] = branch_code

        serializer = RoomServiceDescriptionSerializer(data=data)

        if serializer.is_valid():
            serializer.save(
                created_by=employee_id,
                created_date=timezone.now(),
                lastmodified_by=employee_id,
                lastmodified_date=timezone.now(),
                is_active=True
            )
            return Response(serializer.data, status=201)

        return Response(serializer.errors, status=400)


    # ── PUT ─────────────────────────────────────────
    if request.method == "PUT":

        if not pk:
            return Response({"error": "RoomServiceDescription ID required"}, status=400)

        try:
            roomservicedescription = RoomServiceDescription.objects.get(
                description_id=pk,
                hospital_code=hospital_code,
                branch_code=branch_code
            )
            if not roomservicedescription.is_active:
                return Response({"error": "RoomServiceDescription not found"}, status=404)
        except RoomServiceDescription.DoesNotExist:
            return Response({"error": "RoomServiceDescription not found"}, status=404)


        serializer = RoomServiceDescriptionSerializer(
            roomservicedescription,
            data=request.data,
            partial=True
        )

        if serializer.is_valid():
            serializer.save(
                lastmodified_by=employee_id,
                lastmodified_date=timezone.now()
            )
            return Response(serializer.data)

        return Response(serializer.errors, status=400)


    # ── DELETE (SOFT DELETE) ─────────────────────────
    if request.method == "DELETE":

        if not pk:
            return Response({"error": "RoomServiceDescription ID required"}, status=400)

        try:
            roomservicedescription = RoomServiceDescription.objects.get(
                description_id=pk,
                hospital_code=hospital_code,
                branch_code=branch_code
            )
            if not roomservicedescription.is_active:
                return Response({"error": "RoomServiceDescription not found"}, status=404)
        except RoomServiceDescription.DoesNotExist:
            return Response({"error": "RoomServiceDescription not found"}, status=404)


        roomservicedescription.is_active = False
        roomservicedescription.lastmodified_by = employee_id
        roomservicedescription.lastmodified_date = timezone.now()
        roomservicedescription.save()

        return Response({"message": "Deleted successfully"}, status=200)
    

# --------------------------------------------------
# ROOM KIT ITEMS
# --------------------------------------------------
@api_view(["GET", "POST", "PUT", "DELETE"])
@permission_classes([AllowAny])
@csrf_exempt
def room_kititems_view(request, pk=None):

    employee_id = (
        request.data.get('auth-user-id') or
        request.headers.get('auth-user-id') or
        "system"
    )

    hospital_code = (
        request.data.get("auth-hospital-code") or
        request.headers.get("auth-hospital-code") or
        request.query_params.get("hospital_code") or
        "system"
    )

    branch_code = (
        request.data.get("auth-branch-code") or
        request.headers.get("Branch-Code") or
        request.query_params.get("branch_code") or
        "system"
    )


    # ── GET ─────────────────────────────────────────
    if request.method == "GET":
        client, db = _get_hms_db()
        col = db["hospital_roomkititems"]

        if pk:
            q_get = {"is_active": {"$ne": False}}
            if str(pk).isdigit():
                q_get["kit_id"] = int(pk)
            else:
                q_get["$or"] = [{"kit_id": pk}, {"_id": str(pk)}]
            if hospital_code and hospital_code != "system":
                q_get["hospital_code"] = hospital_code
            if branch_code and branch_code != "system":
                q_get["branch_code"] = branch_code
            doc = col.find_one(q_get)
            if not doc:
                return Response({"error": "RoomKitItems not found"}, status=404)
            doc["_id"] = str(doc["_id"])
            return Response(doc)

        # list
        q_filter = {"is_active": {"$ne": False}}
        if hospital_code and hospital_code != "system":
            q_filter["hospital_code"] = hospital_code
        if branch_code and branch_code != "system":
            q_filter["branch_code"] = branch_code

        search = (request.query_params.get("search") or request.GET.get("search") or "").strip()
        if search:
            q_filter["kit_name"] = re.compile(re.escape(search), re.IGNORECASE)

        cursor = col.find(q_filter).sort("kit_id", 1)
        items = []
        for d in cursor:
            d["_id"] = str(d["_id"])
            items.append(d)

        return Response(items)


    # ── POST ─────────────────────────────────────────
    if request.method == "POST":

        data = request.data.copy()
        data["hospital_code"] = hospital_code
        data["branch_code"] = branch_code

        serializer = RoomKitItemsSerializer(data=data)

        if serializer.is_valid():
            serializer.save(
                created_by=employee_id,
                created_date=timezone.now(),
                lastmodified_by=employee_id,
                lastmodified_date=timezone.now(),
                is_active=True
            )
            return Response(serializer.data, status=201)

        return Response(serializer.errors, status=400)


    # ── PUT ─────────────────────────────────────────
    if request.method == "PUT":

        if not pk:
            return Response({"error": "RoomKitItems ID required"}, status=400)

        try:
            roomkititems = RoomKitItems.objects.get(
                kit_id=pk,
                hospital_code=hospital_code,
                branch_code=branch_code
            )
            if not roomkititems.is_active:
                return Response({"error": "RoomKitItems not found"}, status=404)
        except RoomKitItems.DoesNotExist:
            return Response({"error": "RoomKitItems not found"}, status=404)


        serializer = RoomKitItemsSerializer(
            roomkititems,
            data=request.data,
            partial=True
        )

        if serializer.is_valid():
            serializer.save(
                lastmodified_by=employee_id,
                lastmodified_date=timezone.now()
            )
            return Response(serializer.data)

        return Response(serializer.errors, status=400)


    # ── DELETE (SOFT DELETE) ─────────────────────────
    if request.method == "DELETE":

        if not pk:
            return Response({"error": "RoomKitItems ID required"}, status=400)

        try:
            roomkititems = RoomKitItems.objects.get(
                kit_id=pk,
                hospital_code=hospital_code,
                branch_code=branch_code
            )
            if not roomkititems.is_active:
                return Response({"error": "RoomKitItems not found"}, status=404)
        except RoomKitItems.DoesNotExist:
            return Response({"error": "RoomKitItems not found"}, status=404)


        roomkititems.is_active = False
        roomkititems.lastmodified_by = employee_id
        roomkititems.lastmodified_date = timezone.now()
        roomkititems.save()

        return Response({"message": "Deleted successfully"}, status=200)


# --------------------------------------------------
# ROOM (with Nested Beds, Services, Kits)
# --------------------------------------------------
def _get_auth(request):
    """Extract auth headers from either request.data or request.headers."""
    def pick(key):
        return (
            request.data.get(key)
            or request.headers.get(key)
            or "system"
        )
    return pick("auth-user-id"), pick("auth-hospital-code"), pick("auth-branch-code")
 
 
# ─────────────────────────────────────────────────────────────────────────────
@api_view(["GET", "POST", "PUT", "DELETE"])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def room_view(request, pk=None):
 
    employee_id, hospital_code, branch_code = _get_auth(request)
 
    # ── GET ──────────────────────────────────────────────────────────────────
    if request.method == "GET":
 
        if pk:
            try:
                room = Room.objects.get(
                    pk=pk,
                    hospital_code=hospital_code,
                    branch_code=branch_code
                )
                if not room.is_active:
                    return Response({"error": "Room not found"}, status=404)
                return Response(RoomSerializer(room).data)
            except Room.DoesNotExist:
                return Response({"error": "Room not found"}, status=404)
 
        all_rooms = Room.objects.filter(
            hospital_code=hospital_code,
            branch_code=branch_code
        ).order_by("room_number")
        rooms = [r for r in all_rooms if r.is_active]
        return Response(RoomSerializer(rooms, many=True).data)
 
    # ── POST ─────────────────────────────────────────────────────────────────
    elif request.method == "POST":
 
        data = request.data.copy()
        data["hospital_code"] = hospital_code
        data["branch_code"]   = branch_code
 
        # Pop nested lists before main serializer validation
        services  = data.pop("services",  [])
        beds      = data.pop("beds",      [])
        room_kits = data.pop("room_kits", [])
 
        room_number = data.get("room_number")
 
        # Duplicate check
        existing = Room.objects.filter(
            room_number=room_number,
            hospital_code=hospital_code,
            branch_code=branch_code
        )
        if any(r.is_active for r in existing):
            return Response(
                {"error": "Room with this room number already exists"},
                status=400,
            )
 
        serializer = RoomSerializer(data=data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=400)
 
        room = serializer.save(
            created_by=employee_id,
            created_date=timezone.now(),
            lastmodified_by=employee_id,
            lastmodified_date=timezone.now(),
            is_active=True,
        )
 
        # Persist nested JSON (already validated by serializer validators
        # if passed through data; here we store directly after popping above)
        _save_room(room, services=services, beds=_derive_bed_statuses(beds), room_kits=room_kits)
 
        return Response(RoomSerializer(room).data, status=201)
 
    # ── PUT ──────────────────────────────────────────────────────────────────
    elif request.method == "PUT":
 
        try:
            room = Room.objects.get(
                pk=pk,
                hospital_code=hospital_code,
                branch_code=branch_code
            )
            if not room.is_active:
                return Response({"error": "Room not found"}, status=404)
        except Room.DoesNotExist:
            return Response({"error": "Room not found"}, status=404)
 
        data = request.data.copy()
 
        services  = data.pop("services",  None)
        beds      = data.pop("beds",      None)
        room_kits = data.pop("room_kits", None)
 
        new_room_number = data.get("room_number")
 
        # Duplicate check when room number is being changed
        if new_room_number and new_room_number != room.room_number:
            existing = Room.objects.filter(
                room_number=new_room_number,
                hospital_code=hospital_code,
                branch_code=branch_code
            )
            if any(r.is_active and str(r.pk) != str(pk) for r in existing):
                return Response(
                    {"error": "Room with this room number already exists"},
                    status=400,
                )
 
        serializer = RoomSerializer(room, data=data, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=400)
 
        room = serializer.save(
            lastmodified_by=employee_id,
            lastmodified_date=timezone.now(),
        )
 
        # Only update nested lists if explicitly sent in the request
        final_beds = _derive_bed_statuses(beds) if beds is not None else None
        _save_room(room, services=services, beds=final_beds, room_kits=room_kits)
        return Response(RoomSerializer(room).data)
 
    # ── DELETE ───────────────────────────────────────────────────────────────
    elif request.method == "DELETE":
 
        try:
            room = Room.objects.get(
                pk=pk,
                hospital_code=hospital_code,
                branch_code=branch_code,
            )
            if not room.is_active:
                return Response({"error": "Room not found"}, status=404)
 
            room.is_active         = False
            room.lastmodified_by   = employee_id
            room.lastmodified_date = timezone.now()
            room.save()
            return Response({"message": "Deleted successfully"})
 
        except Room.DoesNotExist:
            return Response({"error": "Room not found"}, status=404)
 
 
# ─── Utility ─────────────────────────────────────────────────────────────────
 
def _derive_bed_statuses(beds):
    """
    Ensures every bed dict has bed_status derived from its `blocked` flag.
    Called before persisting to the JSONField.
    """
    if not isinstance(beds, list):
        return []
    for bed in beds:
        blocked = bool(bed.get("blocked", False))
        bed["blocked"]    = blocked
        bed["bed_status"] = "Blocked" if blocked else "Available"
    return beds
        

import json
from django.db.models.fields.json import JSONField

# --------------------------------------------------
# PATCH JSONFIELD FROM_DB_VALUE FOR DJONGO
# --------------------------------------------------
def safe_json_from_db_value(self, value, expression, connection):
    if value is None:
        return None

    # If Mongo already returned list/dict, return directly
    if isinstance(value, (list, dict)):
        return value

    try:
        return json.loads(value)
    except Exception:
        return value


JSONField.from_db_value = safe_json_from_db_value
def parse_json_field(value):
    """Safely parse a JSON-like field that might be a list, dict, or string."""
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return [value]
    if value is None:
        return []
    if isinstance(value, (bytes, bytearray)):
        try:
            value = value.decode("utf-8")
        except Exception:
            return []
    if isinstance(value, str):
        value = value.strip()
        if not value or value in ("null", "None", "[]", "{}"):
            return []
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return parsed
            if isinstance(parsed, dict):
                return [parsed]
        except Exception:
            return []
    return []
 
 
def generate_shifting_id(existing_shiftings):
    """
    Generate sequential shifting_id formatted as SH1, SH2, SH3...
    matching the migrated database standard across 55,000+ records.
    Scans existing shifting records for this admission and returns max + 1.
    """
    max_id = 0
    for shift in existing_shiftings:
        if not isinstance(shift, dict):
            continue
        sid_raw = str(shift.get("shifting_id", "")).strip()
        nums = re.findall(r'\d+', sid_raw)
        if nums:
            try:
                sid = int(nums[-1])
                if sid > max_id:
                    max_id = sid
            except (ValueError, TypeError):
                pass
    return f"SH{max_id + 1}"
 
 
# ─────────────────────────────────────────────────────────────────────────────
# ROOM ENQUIRY  (fixed status logic)
#
# Status rules:
#   is_roomActive=True,  is_roomCleaned=False  →  Occupied
#   is_roomActive=False, is_roomCleaned=False  →  Not Cleaned   ← was broken
#   is_roomActive=False, is_roomCleaned=True   →  Available
#   bed.blocked=True                           →  Maintenance
#   RoomBooking.is_booked=True (no admission)  →  Reserved
# ─────────────────────────────────────────────────────────────────────────────

@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def room_enquiry_view(request):

    try:
        result    = []
        floor_map = {}

        hospital_code = (
            request.data.get("auth-hospital-code") or
            request.headers.get("auth-hospital-code") or
            "system"
        )

        branch_code = (
            request.data.get("auth-branch-code") or
            request.headers.get("Branch-Code") or
            "system"
        )

        client, hms_db = _get_hms_db()
        _ensure_room_indexes(hms_db)

        # ═══════════════════════════════════════════════
        # STEP 1 — DOCTOR MAP
        # ═══════════════════════════════════════════════
        doctor_map = {}
        try:
            global_db = client['Global']
            diag_prof = global_db['backend_diagnostics_profile']
            for d in diag_prof.find({}, {"employeeId": 1, "employeeName": 1, "_id": 0}):
                emp_id = str(d.get("employeeId") or "").strip()
                emp_name = str(d.get("employeeName") or "").strip()
                if emp_id and emp_name:
                    doctor_map[emp_id] = emp_name
        except Exception as e:
            print("doctor_map error:", e)

        # ═══════════════════════════════════════════════
        # STEP 2 — ACTIVE & UNCLEANED ADMISSIONS (INDEXED QUERY)
        # ═══════════════════════════════════════════════
        recent_dt = datetime.now() - timedelta(days=7)
        adm_query = {
            "$or": [
                {"is_admitted": True, "is_discharged": False, "is_cancelled": {"$ne": True}},
                {"is_discharged": True, "lastmodified_date": {"$gte": recent_dt}, "room_details.is_roomCleaned": False},
                {"is_discharged": True, "lastmodified_date": {"$gte": recent_dt}, "roomShitingDetails.is_roomCleaned": False}
            ]
        }
        if hospital_code and hospital_code != "system":
            adm_query["hospital_code"] = hospital_code
        if branch_code and branch_code != "system":
            adm_query["branch_code"] = branch_code

        active_admissions = list(hms_db["hospital_admission"].find(
            adm_query,
            {
                "uhid": 1, "ipNumber": 1, "admittingDoctor": 1, "admissionDateTime": 1,
                "is_high_risk": 1, "high_risk_reason": 1, "high_risk_date": 1,
                "room_details": 1, "roomShitingDetails": 1, "is_admitted": 1, "is_discharged": 1
            }
        ))

        # ═══════════════════════════════════════════════
        # STEP 3 — PATIENTS MAP (ONLY FOR ACTIVE ADMISSIONS)
        # ═══════════════════════════════════════════════
        uhids = list(filter(None, {str(a.get("uhid") or "").strip() for a in active_admissions}))
        patient_map = {}
        if uhids:
            pat_query = {"uhid": {"$in": uhids}}
            if hospital_code and hospital_code != "system":
                pat_query["hospital_code"] = hospital_code

            pat_cursor = hms_db["hospital_patient"].find(
                pat_query,
                {
                    "uhid": 1, "firstName": 1, "lastName": 1, "age": 1,
                    "gender": 1, "mobilePhone": 1
                }
            )
            for patient in pat_cursor:
                k = str(patient.get("uhid") or "").strip()
                if not k:
                    continue
                pname = f"{patient.get('firstName') or ''} {patient.get('lastName') or ''}".strip()
                patient_map[k] = {
                    "uhid":        k,
                    "patientname": pname,
                    "name":        pname,
                    "firstName":   str(patient.get("firstName") or ""),
                    "lastName":    str(patient.get("lastName") or ""),
                    "age":         str(patient.get("age") or ""),
                    "gender":      str(patient.get("gender") or ""),
                    "mobilePhone": str(patient.get("mobilePhone") or ""),
                }

        # ═══════════════════════════════════════════════
        # STEP 3B — ROOMS & RESOLVER (INDEXED QUERY)
        # ═══════════════════════════════════════════════
        room_query = {"is_active": True}
        if hospital_code and hospital_code != "system":
            room_query["hospital_code"] = hospital_code
        if branch_code and branch_code != "system":
            room_query["branch_code"] = branch_code

        rooms_list = list(hms_db["hospital_room"].find(room_query).sort([("floor", 1), ("room_number", 1)]))
        if not rooms_list and branch_code and branch_code != "system":
            fallback_query = {"is_active": True}
            if hospital_code and hospital_code != "system":
                fallback_query["hospital_code"] = hospital_code
            rooms_list = list(hms_db["hospital_room"].find(fallback_query).sort([("floor", 1), ("room_number", 1)]))

        room_resolver = _build_room_resolver(rooms_list)

        # ═══════════════════════════════════════════════
        # STEP 4 — BUILD ADMISSION MAP FOR ROOMS/BEDS
        # ═══════════════════════════════════════════════
        admission_map = {}
        for admission in active_admissions:
            uhid = str(admission.get("uhid") or "").strip()
            ip_number = str(admission.get("ipNumber") or "").strip()
            p_dict = patient_map.get(uhid)
            patient_info = dict(p_dict) if isinstance(p_dict, dict) else {
                "uhid":        uhid,
                "patientname": "",
                "name":        "",
                "firstName":   "",
                "lastName":    "",
                "age":         "",
                "gender":      "",
                "mobilePhone": "",
            }

            # Resolve Doctor Name
            doc_id = str(admission.get("admittingDoctor") or "").strip()
            doc_name = doctor_map.get(doc_id) or doc_id
            if doc_name and not doc_name.startswith("Dr.") and doc_id in doctor_map:
                doc_name = f"Dr. {doc_name}"
            elif doc_name and not doc_name.startswith("Dr.") and not doc_name.isdigit():
                doc_name = f"Dr. {doc_name}"

            patient_info["admittingDoctor"]   = doc_name
            patient_info["admittingDoctorId"] = doc_id
            patient_info["admissionDateTime"] = _to_ist_iso(admission.get("admissionDateTime")) or ""
            patient_info["is_high_risk"]      = bool(admission.get("is_high_risk", False))
            patient_info["high_risk_reason"]  = str(admission.get("high_risk_reason") or "")
            patient_info["high_risk_date"]    = _to_ist_iso(admission.get("high_risk_date")) or ""

            is_discharged_adm = bool(admission.get("is_discharged", False))
            is_cancelled_adm  = bool(admission.get("is_cancelled", False))
            is_admitted_adm   = bool(admission.get("is_admitted", False))
            is_active_adm     = is_admitted_adm and not is_discharged_adm and not is_cancelled_adm
            patient_info["is_discharged"] = is_discharged_adm

            details = _safe_list(admission.get("room_details"))
            shifts  = _safe_list(admission.get("roomShitingDetails"))
            shifts  = [s for s in shifts if isinstance(s, dict)]
            details = [d for d in details if isinstance(d, dict)]

            active_shifts = [s for s in shifts if bool(s.get("is_roomActive", False))] if is_active_adm else []
            active_shift  = None
            if active_shifts:
                try:
                    active_shift = max(active_shifts, key=lambda s: int(str(s.get("shifting_id", "0")).replace("SH", "")))
                except Exception:
                    active_shift = active_shifts[-1]

            _STATUS_RANK = {"Available": 0, "Not Cleaned": 1, "Occupied": 2}
            # ── Process roomShiftingDetails entries ───────────────────
            for shift in shifts:
                raw_room = str(shift.get("newRoomNo", "") or shift.get("roomNo", "")).strip()
                bed_no   = str(shift.get("newBedNo", "") or shift.get("bedNo", "")).strip()
                if not raw_room or not bed_no:
                    continue

                canonical_room = room_resolver(raw_room)
                is_room_active = is_active_adm and bool(shift.get("is_roomActive", False))
                is_cleaned     = bool(shift.get("is_roomCleaned", False)) or _is_auto_cleaned_room(canonical_room or raw_room)
                shift_id_val   = str(shift.get("shifting_id") or "")

                if active_shift and shift == active_shift:
                    status       = "Occupied"
                    patient_data = patient_info
                elif is_cleaned:
                    status       = "Available"
                    patient_data = {}
                else:
                    status       = "Not Cleaned"
                    patient_data = patient_info

                keys_to_set = [
                    (canonical_room, bed_no),
                    (_clean_room_str(canonical_room), bed_no.upper()),
                    (_clean_room_str(raw_room), bed_no.upper()),
                ]
                for k in keys_to_set:
                    existing = admission_map.get(k)
                    if existing is None or _STATUS_RANK.get(status, 0) > _STATUS_RANK.get(existing.get("status"), 0):
                        admission_map[k] = {
                            "status":        status,
                            "patient":       patient_data,
                            "ip_number":     ip_number,
                            "shifting_id":   shift_id_val,
                            "is_discharged": is_discharged_adm,
                            "is_roomCleaned": is_cleaned,
                        }

            # ── Process room_details entries ─────────────────────────
            for entry in details:
                raw_room = str(entry.get("roomNo", "")).strip()
                bed_no   = str(entry.get("bedNo", "")).strip()
                if not raw_room or not bed_no:
                    continue

                canonical_room = room_resolver(raw_room)
                is_room_active = is_active_adm and bool(entry.get("is_roomActive", False))
                is_cleaned     = bool(entry.get("is_roomCleaned", False)) or _is_auto_cleaned_room(canonical_room or raw_room)
                entry_id_val   = str(entry.get("room_entry_id") or "")

                if is_room_active:
                    status       = "Occupied"
                    patient_data = patient_info
                elif is_cleaned:
                    status       = "Available"
                    patient_data = {}
                else:
                    status       = "Not Cleaned"
                    patient_data = patient_info

                keys_to_set = [
                    (canonical_room, bed_no),
                    (_clean_room_str(canonical_room), bed_no.upper()),
                    (_clean_room_str(raw_room), bed_no.upper()),
                ]
                for k in keys_to_set:
                    existing = admission_map.get(k)
                    if existing is None or _STATUS_RANK.get(status, 0) > _STATUS_RANK.get(existing.get("status"), 0):
                        admission_map[k] = {
                            "status":        status,
                            "patient":       patient_data,
                            "ip_number":     ip_number,
                            "shifting_id":   entry_id_val,
                            "is_discharged": is_discharged_adm,
                            "is_roomCleaned": is_cleaned,
                        }

        # ═══════════════════════════════════════════════
        # STEP 5 — BOOKING MAP (INDEXED QUERY)
        # ═══════════════════════════════════════════════
        booking_map = {}
        booking_query = {"is_booked": True, "room_shifted": {"$ne": True}}
        if hospital_code and hospital_code != "system":
            booking_query["hospital_code"] = hospital_code
        if branch_code and branch_code != "system":
            booking_query["branch_code"] = branch_code

        for booking in hms_db["hospital_roombooking"].find(booking_query):
            raw_room   = str(booking.get("room_number") or "").strip()
            bed_number = str(booking.get("bed_number") or "").strip()
            if raw_room and bed_number:
                canonical_room = room_resolver(raw_room)
                b_info = {
                    "ip_number": str(booking.get("ip_number") or ""),
                    "uhid":      str(booking.get("uhid") or ""),
                }
                booking_map[(canonical_room, bed_number)] = b_info
                booking_map[(_clean_room_str(canonical_room), bed_number.upper())] = b_info
                booking_map[(_clean_room_str(raw_room), bed_number.upper())] = b_info

        # ═══════════════════════════════════════════════
        # STEP 5.5 — DISCHARGE CLEANING CHECKLISTS
        # ═══════════════════════════════════════════════
        checklist_by_ip_room = {}
        checklist_by_room_bed = {}
        checklist_by_room = {}
        try:
            for cl in hms_db["hospital_room_cleaning_checklist"].find(
                {"is_active": {"$ne": False}}
            ).sort("created_date", -1).limit(1000):
                s_cl = dict(cl)
                if "_id" in s_cl:
                    s_cl["_id"] = str(s_cl["_id"])
                for dt_k in ("created_date", "lastmodified_date"):
                    if hasattr(s_cl.get(dt_k), "isoformat"):
                        s_cl[dt_k] = s_cl[dt_k].isoformat()
                ip_k = str(s_cl.get("ip_number") or "").strip()
                rm_c = _clean_room_str(s_cl.get("room_no") or "")
                bd_k = str(s_cl.get("bed_no") or "").strip().upper()
                if ip_k and rm_c and (ip_k, rm_c) not in checklist_by_ip_room:
                    checklist_by_ip_room[(ip_k, rm_c)] = s_cl
                if rm_c and bd_k and (rm_c, bd_k) not in checklist_by_room_bed:
                    checklist_by_room_bed[(rm_c, bd_k)] = s_cl
                if rm_c and rm_c not in checklist_by_room:
                    checklist_by_room[rm_c] = s_cl
        except Exception:
            pass

        # ═══════════════════════════════════════════════
        # STEP 6 — ROOMS & BEDS (POPULATE FLOORS)
        # ═══════════════════════════════════════════════

        for room_doc in rooms_list:
            floor = room_doc.get("floor", 0) or 0
            if floor not in floor_map:
                floor_map[floor] = []

            beds      = _safe_list(room_doc.get("beds"))
            beds_data = []

            for bed in beds:
                if not isinstance(bed, dict):
                    continue
                bed_number = str(bed.get("bed_number", "")).strip()
                r_num_str  = str(room_doc.get("room_number", "")).strip()
                key        = (r_num_str, bed_number)
                alt_key    = (_clean_room_str(r_num_str), bed_number.upper())

                # 1. Maintenance / blocked (room-level or bed-level)
                room_is_blocked = str(room_doc.get("room_status", "")).strip().lower() == "blocked"
                if room_is_blocked or bool(bed.get("blocked", False)) or str(bed.get("bed_status", "")).lower() == "blocked":
                    beds_data.append({
                        "bed_number": bed_number,
                        "status":     "Maintenance",
                        "patient":    {},
                        "booking":    None,
                        "ip_number":  "",
                    })
                    continue

                # 2. Admission-driven status (Occupied / Not Cleaned / Available)
                info = admission_map.get(key) or admission_map.get(alt_key)
                rm_clean_key = _clean_room_str(r_num_str)
                bed_cl = (
                    checklist_by_ip_room.get((info["ip_number"], rm_clean_key))
                    if info and info.get("ip_number")
                    else None
                ) or checklist_by_room_bed.get((rm_clean_key, bed_number.upper())) or checklist_by_room.get(rm_clean_key)

                if info:
                    beds_data.append({
                        "bed_number":         bed_number,
                        "status":             info["status"],
                        "patient":            info["patient"],
                        "booking":            None,
                        "ip_number":          info["ip_number"],
                        "shifting_id":        info.get("shifting_id", ""),
                        "is_discharged":      info.get("is_discharged", False),
                        "is_roomCleaned":     info["is_roomCleaned"],
                        "cleaning_checklist": bed_cl,
                    })
                    continue

                # 3. Reserved via RoomBooking
                b_info = booking_map.get(key) or booking_map.get(alt_key)
                if b_info:
                    beds_data.append({
                        "bed_number":         bed_number,
                        "status":             "Reserved",
                        "patient":            {},
                        "booking":            b_info,
                        "ip_number":          "",
                        "cleaning_checklist": bed_cl,
                    })
                    continue

                # 4. Truly available
                beds_data.append({
                    "bed_number":         bed_number,
                    "status":             "Available",
                    "patient":            {},
                    "booking":            None,
                    "ip_number":          "",
                    "cleaning_checklist": bed_cl,
                })

            floor_map[floor].append({
                "room_number":     room_doc.get("room_number", ""),
                "room_type":       room_doc.get("room_category") or room_doc.get("room_type") or "",
                "room_category":   room_doc.get("room_category") or room_doc.get("room_type") or "",
                "block":           room_doc.get("block", "") or "",
                "nursing_station": room_doc.get("nursing_station", "") or "",
                "floor":           floor,
                "beds":            beds_data,
            })

        # ═══════════════════════════════════════════════
        # STEP 7 — SORT FLOORS
        # ═══════════════════════════════════════════════
        for floor in sorted(floor_map.keys()):
            result.append({
                "floor": floor,
                "rooms": floor_map[floor],
            })

        return Response(result, status=200)

    except Exception as exc:
        traceback.print_exc()
        return Response(
            {"error": f"Room enquiry failed: {str(exc)}"},
            status=500,
        )


@api_view(["POST"])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def book_room_view(request):

    try:
        employee_id = (
            request.data.get('auth-user-id') or
            request.headers.get('auth-user-id') or
            "system"
        )

        hospital_code = (
            request.data.get("auth-hospital-code") or
            request.headers.get("auth-hospital-code") or
            "system"
        )

        branch_code = (
            request.data.get("auth-branch-code") or
            request.headers.get("Branch-Code") or
            "system"
        )

        ip_number   = str(request.data.get("ip_number",   "")).strip()
        room_number = str(request.data.get("room_number", "")).strip()
        bed_number  = str(request.data.get("bed_number",  "")).strip()

        if not ip_number:
            return Response(
                {"success": False, "error": "ip_number is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not room_number or not bed_number:
            return Response(
                {"success": False, "error": "room_number and bed_number are required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # ── Find Admission (indexed direct lookup) ─────────────────────────
        admission = Admission.objects.filter(
            hospital_code=hospital_code,
            branch_code=branch_code,
            ipNumber=ip_number
        ).first()

        if not admission:
            admission = Admission.objects.filter(ipNumber=ip_number).first()

        if not admission:
            return Response(
                {
                    "success": False,
                    "error":   f"No admission found for IP Number: {ip_number}",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        # ── Duplicate check (indexed direct lookup) ────────────────────────
        existing_booking = RoomBooking.objects.filter(
            hospital_code=hospital_code,
            branch_code=branch_code,
            room_number=room_number,
            bed_number=bed_number,
            is_booked=True,
            room_shifted=False
        ).first()

        if not existing_booking:
            existing_booking = RoomBooking.objects.filter(
                room_number=room_number,
                bed_number=bed_number,
                is_booked=True,
                room_shifted=False
            ).first()

        if existing_booking:
            return Response(
                {
                    "success": False,
                    "error":   (
                        f"Room {room_number} / Bed {bed_number} "
                        f"is already reserved (IP: {existing_booking.ip_number})"
                    ),
                },
                status=status.HTTP_409_CONFLICT,
            )

        # ── Create Booking ────────────────────────────────────────────────
        booking = RoomBooking(
            ip_number=ip_number,
            room_number=room_number,
            bed_number=bed_number,

            hospital_code=hospital_code,
            branch_code=branch_code,

            is_booked=True,
            room_shifted=False,

            created_by=employee_id,
            created_date=timezone.now(),
            lastmodified_by=employee_id,
            lastmodified_date=timezone.now(),
            booked_date=timezone.now(),
        )

        booking.save()

        return Response(
            {
                "success": True,
                "message": f"Room {room_number} / Bed {bed_number} reserved successfully",
                "data": {
                    "ip_number":    booking.ip_number,
                    "room_number":  booking.room_number,
                    "bed_number":   booking.bed_number,
                    "is_booked":    booking.is_booked,
                    "room_shifted": booking.room_shifted,
                    "booked_date":  booking.booked_date,
                },
            },
            status=status.HTTP_201_CREATED,
        )

    except Exception as exc:
        traceback.print_exc()
        return Response(
            {"success": False, "error": f"Booking failed: {str(exc)}"},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


# ─────────────────────────────────────────────────────────────────────────────
# UPDATE is_roomCleaned  (PUT)
# ─────────────────────────────────────────────────────────────────────────────

@api_view(["PUT"])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def update_room_cleaned_view(request):
    try:
        room_no     = str(request.data.get("room_no",        "")).strip()
        bed_no      = str(request.data.get("bed_no",         "")).strip()
        is_cleaned  = bool(request.data.get("is_roomCleaned", False))
        ip_number   = str(request.data.get("ip_number",      "")).strip()
        shifting_id = str(request.data.get("shifting_id",    "")).strip()

        if not room_no or not bed_no:
            return Response(
                {"success": False, "error": "room_no and bed_no are required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        admission = None

        # Direct indexed lookup by ip_number
        if ip_number:
            admission = Admission.objects.filter(ipNumber=ip_number).first()

        # Fallback: fast indexed Mongo lookup by room/bed
        if not admission:
            client, hms_db = _get_hms_db()
            doc = hms_db["hospital_admission"].find_one({
                "$or": [
                    {"room_details.roomNo": room_no, "room_details.bedNo": bed_no},
                    {"roomShitingDetails.roomNo": room_no, "roomShitingDetails.bedNo": bed_no},
                    {"roomShitingDetails.newRoomNo": room_no, "roomShitingDetails.newBedNo": bed_no}
                ],
                "is_discharged": False
            }, {"ipNumber": 1})
            if not doc:
                # If already discharged recently, still allow cleaning room
                doc = hms_db["hospital_admission"].find_one({
                    "$or": [
                        {"room_details.roomNo": room_no, "room_details.bedNo": bed_no},
                        {"roomShitingDetails.roomNo": room_no, "roomShitingDetails.bedNo": bed_no},
                        {"roomShitingDetails.newRoomNo": room_no, "roomShitingDetails.newBedNo": bed_no}
                    ]
                }, {"ipNumber": 1}, sort=[("lastmodified_date", -1)])

            if doc and doc.get("ipNumber"):
                admission = Admission.objects.filter(ipNumber=str(doc["ipNumber"])).first()

        if not admission:
            return Response(
                {"success": False, "error": "Admission not found for this room/bed"},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Read ALL 3 arrays into memory before modifying anything
        rd = _safe_list(admission.room_details)
        sd = _safe_list(admission.roomShitingDetails)
        ap = _safe_list(admission.advance_payments)

        updated = False

        # ── Update shifting entries (support all key variants and case-insensitivity) ──
        new_sd = []
        for shift in sd:
            if not isinstance(shift, dict):
                continue
            obj = dict(shift)
            rn  = str(obj.get("newRoomNo") or obj.get("roomNo") or obj.get("room_no") or obj.get("room") or obj.get("roomNumber") or "").strip()
            bn  = str(obj.get("newBedNo") or obj.get("bedNo") or obj.get("bed_no") or obj.get("bed") or obj.get("bedNumber") or "").strip()
            if rn.lower() == room_no.lower() and bn.lower() == bed_no.lower():
                obj["is_roomCleaned"] = is_cleaned
                updated = True
            new_sd.append(obj)
        sd = new_sd

        # ── Update room_details entries (support all key variants and case-insensitivity) ──
        new_rd = []
        for entry in rd:
            if not isinstance(entry, dict):
                continue
            obj = dict(entry)
            rn  = str(obj.get("roomNo") or obj.get("newRoomNo") or obj.get("room_no") or obj.get("room") or obj.get("roomNumber") or "").strip()
            bn  = str(obj.get("bedNo") or obj.get("newBedNo") or obj.get("bed_no") or obj.get("bed") or obj.get("bedNumber") or "").strip()
            if rn.lower() == room_no.lower() and bn.lower() == bed_no.lower():
                obj["is_roomCleaned"] = is_cleaned
                updated = True
            new_rd.append(obj)
        rd = new_rd

        if not updated:
            return Response(
                {"success": False, "error": "Room/bed entry not found in admission"},
                status=status.HTTP_404_NOT_FOUND,
            )

        admission.lastmodified_date = timezone.now()
        # _save_admission assigns all 3 arrays, calls save(), then syncs Mongo
        _save_admission(admission, rd, sd, ap)

        return Response({"success": True, "message": "Room cleaned status updated"})

    except Exception as exc:
        traceback.print_exc()
        return Response(
            {"error": f"Update failed: {str(exc)}"},
            status=500,
        )


# ─────────────────────────────────────────────────────────────────────────────
# GET ACTIVE ADMISSION
# ─────────────────────────────────────────────────────────────────────────────

@api_view(["GET"])
@csrf_exempt
def get_active_admission(request):
    """
    Returns the active admission for a given UHID or IP Number.
    Also checks the RoomBooking collection for a pre-reserved room
    (is_booked=True, room_shifted=False) and includes it in the response
    so the frontend can auto-fill the new-room fields.
    """
    try:
        uhid      = request.GET.get("uhid",      "").strip()
        ip_number = request.GET.get("ip_number", "").strip()

        if not uhid and not ip_number:
            return Response(
                {"success": False, "message": "Provide UHID or IP Number"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        client, hms_db = _get_hms_db()

        # ── Find active admission directly in MongoDB ────────────────
        # Strictly match ipNumber when ip_number is given, and uhid when uhid is given
        # (never cross-match UHID against ipNumber, as one patient's UHID can equal another's IP).
        match_conditions = []
        if ip_number:
            match_conditions.append({"ipNumber": ip_number})
        elif uhid:
            match_conditions.append({"uhid": uhid})

        query = {
            "is_admitted": True,
            "is_discharged": {"$ne": True},
            "is_cancelled": {"$ne": True},
        }
        if len(match_conditions) == 1:
            query.update(match_conditions[0])
        elif len(match_conditions) > 1:
            query["$or"] = match_conditions

        admission = hms_db["hospital_admission"].find_one(
            query,
            sort=[("admissionDateTime", -1), ("_id", -1)]
        )

        if not admission:
            fallback_query = {
                "is_admitted": True,
                "is_discharged": {"$ne": True},
            }
            if len(match_conditions) == 1:
                fallback_query.update(match_conditions[0])
            elif len(match_conditions) > 1:
                fallback_query["$or"] = match_conditions

            admission = hms_db["hospital_admission"].find_one(
                fallback_query,
                sort=[("admissionDateTime", -1), ("_id", -1)]
            )

        if not admission:
            # Check if any admission existed but is not active
            existing_or = []
            if ip_number:
                existing_or.append({"ipNumber": ip_number})
            elif uhid:
                existing_or.append({"uhid": uhid})
            existing_adm = hms_db["hospital_admission"].find_one(
                {"$or": existing_or} if len(existing_or) > 1 else existing_or[0],
                sort=[("admissionDateTime", -1), ("_id", -1)]
            ) if existing_or else None
            
            if existing_adm:
                is_disch = existing_adm.get("is_discharged") is True
                is_canc = existing_adm.get("is_cancelled") is True
                is_adm = existing_adm.get("is_admitted") is True
                status_desc = "discharged" if is_disch else "cancelled" if is_canc else "inactive (is_admitted: false)"
                ip_msg = existing_adm.get("ipNumber") or ip_number or uhid or "this patient"
                return Response(
                    {
                        "success": False,
                        "error": f"Admission {ip_msg} is {status_desc}. Active admission (is_admitted: true) is required.",
                        "message": f"Admission {ip_msg} is {status_desc}."
                    },
                    status=status.HTTP_404_NOT_FOUND,
                )

            return Response(
                {"success": False, "error": "No active admission found", "message": "No active admission found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        # ── Patient (indexed lookup) ──────────────────────────────────────
        patient_data = {}
        patient_doc = None
        adm_uhid = str(admission.get("uhid") or "").strip()
        if adm_uhid:
            patient_doc = hms_db["hospital_patient"].find_one({"uhid": adm_uhid})
            if patient_doc:
                sal = str(patient_doc.get("salutation") or "").strip()
                fname = str(patient_doc.get("firstName") or "").strip()
                mname = str(patient_doc.get("middleName") or "").strip()
                lname = str(patient_doc.get("lastName") or "").strip()
                full_name = " ".join(x for x in [sal, fname, mname, lname] if x).strip() or f"{fname} {lname}".strip()
                perm_addr = str(patient_doc.get("permanent_address") or patient_doc.get("address") or "").strip()
                if not perm_addr:
                    perm_addr = ", ".join(x for x in [patient_doc.get("area"), patient_doc.get("city"), patient_doc.get("state"), patient_doc.get("zipcode")] if x)
                patient_data = {
                    "uhid":              str(patient_doc.get("uhid") or ""),
                    "patientname":       full_name,
                    "salutation":        sal,
                    "firstName":         fname,
                    "lastName":          lname,
                    "age":               str(patient_doc.get("age") or ""),
                    "age_type":          str(patient_doc.get("age_type") or "Y"),
                    "gender":            str(patient_doc.get("gender") or ""),
                    "mobilePhone":       str(patient_doc.get("mobilePhone") or patient_doc.get("phone") or ""),
                    "email":             str(patient_doc.get("email") or ""),
                    "permanent_address": perm_addr,
                    "city":              str(patient_doc.get("city") or ""),
                    "state":             str(patient_doc.get("state") or ""),
                    "area":              str(patient_doc.get("area") or ""),
                    "zipcode":           str(patient_doc.get("zipcode") or ""),
                    "customerType":      str(patient_doc.get("customer_type") or patient_doc.get("customerType") or ""),
                }

        # ── Active room (prioritize active room shifting over initial room_details) ─
        shiftings   = _safe_list(admission.get("roomShitingDetails"))
        has_shifted = any(isinstance(s, dict) for s in shiftings)
        shift_count = len([s for s in shiftings if isinstance(s, dict)])
        room_details = _safe_list(admission.get("room_details"))
        active_room  = {}
        for s in reversed(shiftings):
            if isinstance(s, dict) and s.get("is_roomActive"):
                active_room = {
                    "roomNo": str(s.get("newRoomNo") or s.get("roomNo") or ""),
                    "bedNo":  str(s.get("newBedNo") or s.get("bedNo") or ""),
                }
                break
        if not active_room:
            for r in reversed(room_details):
                if isinstance(r, dict) and r.get("is_roomActive"):
                    active_room = r
                    break
        if not active_room and room_details:
            last = room_details[-1]
            active_room = last if isinstance(last, dict) else {}

        # ── Check RoomBooking for a pre-reserved room ─────────────────────
        reserved_room = None
        reserved_bed  = None
        has_reservation = False
        adm_ip = str(admission.get("ipNumber") or "").strip()
        if adm_ip:
            booking = hms_db["hospital_roombooking"].find_one({
                "ip_number": adm_ip,
                "is_booked": True,
                "room_shifted": {"$ne": True}
            })
            if booking:
                has_reservation = True
                reserved_room   = str(booking.get("room_number") or "")
                reserved_bed    = str(booking.get("bed_number") or "")

        # ── Admission date + time formatting & stay duration ──────────────
        admission_date = admission_time = ""
        formatted_datetime = ""
        total_days = 1

        dt = admission.get("admissionDateTime")
        if dt:
            dt_ist = _to_ist_dt(dt)
            if dt_ist is not None:
                admission_date = dt_ist.strftime("%Y-%m-%d")
                admission_time = dt_ist.strftime("%H:%M:%S")
                formatted_datetime = dt_ist.strftime("%d-%m-%Y %I:%M %p")
                total_days = max(1, (_now_ist().date() - dt_ist.date()).days)
            else:
                dt_str = str(dt)
                admission_date = dt_str[:10]
                admission_time = dt_str[11:19]
                formatted_datetime = f"{admission_date} {admission_time}".strip()

        # ── Doctor Name Mapping ──────────────────────────────────────────
        doctor_id = str(admission.get("admittingDoctor") or "").strip()
        doctor_name = ""

        if doctor_id:
            try:
                global_db = client['Global']
                doc = global_db['backend_diagnostics_profile'].find_one(
                    {"employeeId": doctor_id},
                    {"employeeName": 1, "_id": 0}
                )
                if doc:
                    doctor_name = doc.get("employeeName", "")
            except Exception:
                pass

        # ── Billing / Insurance Company ──────────────────────────────────
        customer_type = str(
            admission.get("customerType")
            or admission.get("customer_type")
            or (patient_doc.get("customer_type") if patient_doc else "")
            or "General"
        ).strip()
        ins_id = str(admission.get("insurance_id") or (patient_doc.get("insurance_id") if patient_doc else "") or "").strip()
        company_name = str(
            admission.get("companyName")
            or admission.get("company_name")
            or admission.get("company")
            or (patient_doc.get("company_name") if patient_doc else "")
            or ""
        ).strip()
        if not company_name and ins_id:
            ins_doc = hms_db["hospital_insuranceprovider"].find_one({"insurance_id": ins_id}, {"company_name": 1})
            if ins_doc:
                company_name = str(ins_doc.get("company_name") or "").strip()

        # ── Financial Assessment (Total Advance, Final Bill, Outstanding) ─────
        total_advance = 0.0
        adv_list = _safe_list(admission.get("advance_payments"))
        advances_summary = []
        for adv in adv_list:
            if isinstance(adv, dict) and adv.get("is_advanceActive") and str(adv.get("status", "")).lower() not in ("cancelled", "edited"):
                try:
                    amt = float(adv.get("advance_amount") or 0.0)
                except (ValueError, TypeError):
                    amt = 0.0
                refunds = adv.get("refund_details", [])
                ref_amt = 0.0
                if isinstance(refunds, list):
                    for r in refunds:
                        if isinstance(r, dict):
                            try:
                                ref_amt += float(r.get("refunded_amount") or 0.0)
                            except (ValueError, TypeError):
                                pass
                net_adv = max(0.0, amt - ref_amt)
                total_advance += net_adv
                advances_summary.append({
                    "advance_id": adv.get("advance_id", ""),
                    "bill_no": str(adv.get("bill_no") or adv.get("bill_number") or "").replace("/", ""),
                    "date": str(adv.get("date") or "")[:10],
                    "advance_amount": amt,
                    "refunded_amount": ref_amt,
                    "net_amount": net_adv,
                    "status": adv.get("status", "Paid"),
                    "payment_mode": adv.get("payment_details", {}).get("method") if isinstance(adv.get("payment_details"), dict) else adv.get("payment_mode", "Cash"),
                })
        total_advance = round(total_advance, 2)

        # Final bill resolution
        final_bill_amount = 0.0
        bill_source = "None"
        bill_doc = hms_db["hospital_dischargebilling"].find_one(
            {"ip_number": adm_ip, "is_cancelled": {"$ne": True}},
            sort=[("bill_date", -1), ("_id", -1)]
        )
        if bill_doc:
            try:
                final_bill_amount = float(bill_doc.get("net_amount") or bill_doc.get("total_amount") or 0.0)
            except (ValueError, TypeError):
                final_bill_amount = 0.0
            bill_source = bill_doc.get("status") or "Discharge Bill"
        else:
            # Check running charges: room rent + pharmacy + investigations
            rent = 0.0
            cur_r_no = active_room.get("roomNo")
            if cur_r_no:
                r_obj = hms_db["hospital_room"].find_one({"room_number": cur_r_no})
                if r_obj:
                    try:
                        rent = float(r_obj.get("rent") or r_obj.get("room_rate") or 0.0)
                    except (ValueError, TypeError):
                        rent = 0.0
            est_room_charge = round(rent * max(1, total_days), 2)
            pharm_docs = list(hms_db["hospital_pharmacybilling"].find(
                {"$or": [{"ip_number": adm_ip}, {"admission_id": adm_ip}], "is_deleted": {"$ne": True}},
                {"netAmount": 1, "net_amount": 1, "totalAmount": 1, "total_amount": 1}
            ))
            pharm_total = 0.0
            for p in pharm_docs:
                try:
                    pharm_total += float(p.get("netAmount") or p.get("net_amount") or p.get("totalAmount") or p.get("total_amount") or 0.0)
                except (ValueError, TypeError):
                    pass

            inv_docs = list(hms_db["hospital_investbilling"].find(
                {"$or": [{"ip_number": adm_ip}, {"admission_id": adm_ip}], "is_cancelled": {"$ne": True}},
                {"net_amount": 1, "netAmount": 1, "total_amount": 1}
            ))
            inv_total = 0.0
            for i in inv_docs:
                try:
                    inv_total += float(i.get("net_amount") or i.get("netAmount") or i.get("total_amount") or 0.0)
                except (ValueError, TypeError):
                    pass

            final_bill_amount = round(est_room_charge + pharm_total + inv_total, 2)
            bill_source = "Running Charges" if final_bill_amount > 0 else "None"

        outstanding_balance = round(final_bill_amount - total_advance, 2)

        return Response({
            "success": True,
            "data": {
                "uhid":             str(admission.get("uhid") or ""),
                "ipNumber":         str(admission.get("ipNumber") or ""),
                "ipserial_number":  str(admission.get("ipserial_number") or ""),
                "admittingDoctor":      doctor_id,
                "admittingDoctorName":  doctor_name,
                "department":           str(admission.get("department") or ""),
                "admissionDate":        admission_date,
                "admissionTime":        admission_time,
                "admissionDateTime":    formatted_datetime,
                "total_days":           total_days,
                "consultingDoctor": str(admission.get("consultingDoctor") or ""),
                "packageName":      str(admission.get("packageName") or ""),
                "customerType":     customer_type,
                "customer_type":    customer_type,
                "company":          company_name,
                "companyName":      company_name,
                "ward_status":      str(admission.get("ward_status") or ""),
                "roomNo":           active_room.get("roomNo", ""),
                "bedNo":            active_room.get("bedNo", ""),
                "room_details":     _normalize_ist_timestamps(room_details),
                "has_shifted":      has_shifted,
                "shift_count":      shift_count,
                # ── Financial summary ──────────────────────────────────────
                "total_advance":        total_advance,
                "advance_count":        len(advances_summary),
                "advances_breakdown":   advances_summary,
                "final_bill_amount":    final_bill_amount,
                "outstanding_balance":  outstanding_balance,
                "bill_source":          bill_source,
                # ── Reservation fields ─────────────────────────────────────
                "has_reservation":  has_reservation,
                "reservedRoomNo":   reserved_room or "",
                "reservedBedNo":    reserved_bed  or "",
                # ── Status flags ───────────────────────────────────────────
                "is_admitted":        admission.get("is_admitted"),
                "is_discharged":      admission.get("is_discharged"),
                "patient": patient_data,
            },
        }, status=status.HTTP_200_OK)

    except Exception as e:
        traceback.print_exc()
        return Response(
            {"success": False, "error": str(e)},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


# ─────────────────────────────────────────────────────────────────────────────
# ROOM SHIFTING — GET / POST
# ─────────────────────────────────────────────────────────────────────────────

@api_view(["GET", "POST"])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def room_shifting_view(request):

    user_id = (request.data.get('auth-user-id') or request.headers.get('auth-user-id') or "system")

    # ════════════════════════════════════════════════════════════════════════
    # GET — list shifting history (Fast Indexed Direct Query + Batching)
    # ════════════════════════════════════════════════════════════════════════
    if request.method == "GET":
        try:
            from_date_raw = str(request.GET.get("from_date", "")).strip()
            to_date_raw   = str(request.GET.get("to_date",   "")).strip()
            uhid          = str(request.GET.get("uhid",      "")).strip()
            ip_number     = str(request.GET.get("ip_number", "")).strip()

            from_date_obj = None
            to_date_obj   = None
            for fmt in ('%Y-%m-%d', '%d-%m-%Y', '%d/%m/%Y', '%Y/%m/%d'):
                if from_date_raw and not from_date_obj:
                    try: from_date_obj = datetime.strptime(from_date_raw[:10], fmt).date()
                    except ValueError: pass
                if to_date_raw and not to_date_obj:
                    try: to_date_obj = datetime.strptime(to_date_raw[:10], fmt).date()
                    except ValueError: pass

            client, hms_db = _get_hms_db()
            _ensure_room_indexes(hms_db)

            hospital_code = (
                request.data.get("auth-hospital-code") or
                request.headers.get("auth-hospital-code") or
                "system"
            )
            branch_code = (
                request.data.get("auth-branch-code") or
                request.headers.get("Branch-Code") or
                "system"
            )

            adm_query = {"roomShitingDetails.0": {"$exists": True}}
            if hospital_code and hospital_code != "system":
                adm_query["hospital_code"] = hospital_code
            if branch_code and branch_code != "system":
                adm_query["branch_code"] = branch_code
            if uhid:
                adm_query["uhid"] = {"$regex": f"^{re.escape(uhid)}", "$options": "i"} if len(uhid) < 6 else uhid
            if ip_number:
                adm_query["ipNumber"] = {"$regex": f"^{re.escape(ip_number)}", "$options": "i"} if len(ip_number) < 6 else ip_number

            # Fetch matching admissions with projection of only required fields
            admissions_cursor = hms_db["hospital_admission"].find(
                adm_query,
                {
                    "uhid": 1,
                    "ipNumber": 1,
                    "ipserial_number": 1,
                    "room_details": 1,
                    "roomShitingDetails": 1,
                    "lastmodified_date": 1,
                }
            ).sort([("lastmodified_date", -1)]).limit(5000)

            admissions_list = list(admissions_cursor)

            results = []
            for admission in admissions_list:
                adm_uhid = str(admission.get("uhid") or "").strip()
                adm_ip   = str(admission.get("ipNumber") or "").strip()

                # Current active room (for old room display)
                room_details = _safe_list(admission.get("room_details"))
                old_room_no = old_bed_no = ""
                for r in reversed(room_details):
                    if isinstance(r, dict) and r.get("is_roomActive"):
                        old_room_no = str(r.get("roomNo", ""))
                        old_bed_no  = str(r.get("bedNo",  ""))
                        break
                if not old_room_no and room_details:
                    last = room_details[-1]
                    if isinstance(last, dict):
                        old_room_no = str(last.get("roomNo", ""))
                        old_bed_no  = str(last.get("bedNo",  ""))

                shiftings = _safe_list(admission.get("roomShitingDetails"))

                for shift in shiftings:
                    if not isinstance(shift, dict):
                        continue

                    raw_dt = shift.get("shiftingDateTime") or shift.get("startDateTime") or ""
                    if isinstance(raw_dt, dict) and "$date" in raw_dt:
                        raw_dt = raw_dt["$date"]
                    raw_dt_ist = _to_ist_dt(raw_dt)
                    if (from_date_obj or to_date_obj):
                        if raw_dt_ist is not None:
                            shift_cal = raw_dt_ist.date()
                            if from_date_obj and shift_cal < from_date_obj:
                                continue
                            if to_date_obj and shift_cal > to_date_obj:
                                continue
                        elif hasattr(raw_dt, "date"):
                            shift_cal = raw_dt.date()
                            if from_date_obj and shift_cal < from_date_obj:
                                continue
                            if to_date_obj and shift_cal > to_date_obj:
                                continue
                        else:
                            continue

                    results.append({
                        "uhid":             adm_uhid,
                        "ipNumber":         adm_ip,
                        "ipserial_number":  str(admission.get("ipserial_number") or ""),
                        "patient_name":     "",
                        "shifting_id":      str(shift.get("shifting_id",      "")),
                        "oldRoomNo":        str(shift.get("oldRoomNo") or old_room_no),
                        "oldBedNo":         str(shift.get("oldBedNo") or old_bed_no),
                        "newRoomNo":        str(shift.get("newRoomNo",        "")),
                        "newBedNo":         str(shift.get("newBedNo",         "")),
                        "shiftingDateTime": _to_ist_iso(shift.get("shiftingDateTime")) or "",
                        "startDateTime":    _to_ist_iso(shift.get("startDateTime")) or "",
                        "endDateTime":      _to_ist_iso(shift.get("endDateTime")) or "",
                        "shifted_by":       str(shift.get("shifted_by",       "")),
                        "is_roomActive":    bool(shift.get("is_roomActive",   False)),
                        "is_roomCleaned":   bool(shift.get("is_roomCleaned",  False)),
                        "edited_from":      str(shift.get("edited_from",      "") or ""),
                    })

            # ── Batch fetch Patient names ONLY for matched results in a single indexed query ──
            matched_uhids = list(filter(None, {str(r.get("uhid") or "").strip() for r in results}))
            if matched_uhids:
                pat_cursor = hms_db["hospital_patient"].find(
                    {"uhid": {"$in": matched_uhids}},
                    {"uhid": 1, "firstName": 1, "lastName": 1, "_id": 0}
                )
                patient_name_map = {}
                for p in pat_cursor:
                    uk = str(p.get("uhid") or "").strip()
                    if uk:
                        patient_name_map[uk] = f"{p.get('firstName') or ''} {p.get('lastName') or ''}".strip()
                for r in results:
                    r["patient_name"] = patient_name_map.get(r.get("uhid", ""), "")

            # Sort by shiftingDateTime descending
            results.sort(key=lambda x: x.get("shiftingDateTime", ""), reverse=True)
            return Response(results, status=status.HTTP_200_OK)

        except Exception as exc:
            traceback.print_exc()
            return Response(
                {"error": f"Failed to fetch shifting history: {str(exc)}"},
                status=500,
            )

    # ════════════════════════════════════════════════════════════════════════
    # POST — create a new shift (Indexed Direct Filter)
    # ════════════════════════════════════════════════════════════════════════
    elif request.method == "POST":
        try:
            ip_number = str(request.data.get("ip_number") or request.data.get("ipNumber") or "").strip()
            uhid      = str(request.data.get("uhid") or "").strip()
            new_room  = str(request.data.get("newRoomNo", "")).strip()
            new_bed   = str(request.data.get("newBedNo",  "")).strip()

            if not ip_number and not uhid:
                return Response(
                    {"success": False, "error": "ip_number or uhid is required"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if not new_room or not new_bed:
                return Response(
                    {"success": False, "error": "newRoomNo and newBedNo are required"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # Direct active-admission lookup (Mongo first so UHID never picks a prior discharged stay)
            client, hms_db = _get_hms_db()
            admission = None
            active_doc = None
            if ip_number:
                active_doc = hms_db["hospital_admission"].find_one({
                    "ipNumber": ip_number,
                    "is_admitted": True,
                    "is_discharged": {"$ne": True},
                    "is_cancelled": {"$ne": True},
                }, {"ipNumber": 1})
            if not active_doc and uhid:
                active_doc = hms_db["hospital_admission"].find_one({
                    "uhid": uhid,
                    "is_admitted": True,
                    "is_discharged": {"$ne": True},
                    "is_cancelled": {"$ne": True},
                }, {"ipNumber": 1}, sort=[("admissionDateTime", -1), ("_id", -1)])
            if not active_doc and not ip_number and uhid:
                active_doc = hms_db["hospital_admission"].find_one({
                    "uhid": uhid,
                    "is_admitted": True,
                    "is_discharged": {"$ne": True},
                    "is_cancelled": {"$ne": True},
                }, {"ipNumber": 1}, sort=[("admissionDateTime", -1), ("_id", -1)])

            if active_doc and active_doc.get("ipNumber"):
                admission = Admission.objects.filter(ipNumber=str(active_doc["ipNumber"])).first()

            if not admission:
                # Check if an inactive/discharged admission exists (strictly ipNumber vs uhid, never cross-match)
                if ip_number:
                    existing_query = {"ipNumber": ip_number}
                elif uhid:
                    existing_query = {"uhid": uhid}
                else:
                    existing_query = None
                existing_adm = hms_db["hospital_admission"].find_one(
                    existing_query,
                    {"ipNumber": 1, "is_discharged": 1, "is_cancelled": 1, "is_admitted": 1},
                    sort=[("admissionDateTime", -1), ("_id", -1)]
                ) if existing_query else None
                if existing_adm:
                    status_desc = (
                        "discharged" if existing_adm.get("is_discharged") is True
                        else "cancelled" if existing_adm.get("is_cancelled") is True
                        else "not currently admitted"
                    )
                    return Response(
                        {"success": False, "error": f"Patient admission {existing_adm.get('ipNumber') or ip_number or uhid} is not currently active ({status_desc})."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                return Response(
                    {"success": False, "error": "No active admission found for this IP Number / UHID"},
                    status=status.HTTP_404_NOT_FOUND,
                )

            if getattr(admission, 'is_discharged', False) or not getattr(admission, 'is_admitted', False) or getattr(admission, 'is_cancelled', False):
                return Response(
                    {"success": False, "error": f"Patient admission {admission.ipNumber} is not currently active (discharged or not admitted)."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # ── Validate target room & bed availability ───────────────────────
            hospital_code = getattr(admission, "hospital_code", None) or request.headers.get("auth-hospital-code")
            room_filter = {"is_active": True}
            if hospital_code and hospital_code != "system":
                room_filter["hospital_code"] = hospital_code
            all_rooms = list(hms_db["hospital_room"].find(room_filter))
            room_resolver = _build_room_resolver(all_rooms)
            target_can_room = room_resolver(new_room)
            target_clean_room = _clean_room_str(target_can_room)
            target_bed_upper = new_bed.upper()

            for r_doc in all_rooms:
                if _clean_room_str(str(r_doc.get("room_number") or "")) == target_clean_room:
                    if str(r_doc.get("room_status") or "").strip().lower() == "blocked":
                        return Response(
                            {"success": False, "error": f"Room {new_room} is under maintenance / blocked."},
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                    for b_doc in _safe_list(r_doc.get("beds")):
                        if isinstance(b_doc, dict) and str(b_doc.get("bed_number") or "").strip().upper() == target_bed_upper:
                            if bool(b_doc.get("blocked", False)) or str(b_doc.get("bed_status") or "").strip().lower() == "blocked":
                                return Response(
                                    {"success": False, "error": f"Room {new_room} / Bed {new_bed} is under maintenance / blocked."},
                                    status=status.HTTP_400_BAD_REQUEST,
                                )

            # Check if target bed is occupied or uncleaned by any active/recent admission
            recent_dt = datetime.now() - timedelta(days=7)
            occ_query = {
                "$or": [
                    {"is_admitted": True, "is_discharged": False, "is_cancelled": {"$ne": True}},
                    {"is_discharged": True, "lastmodified_date": {"$gte": recent_dt}, "room_details.is_roomCleaned": False},
                    {"is_discharged": True, "lastmodified_date": {"$gte": recent_dt}, "roomShitingDetails.is_roomCleaned": False},
                ]
            }
            if hospital_code and hospital_code != "system":
                occ_query["hospital_code"] = hospital_code
            for other_adm in hms_db["hospital_admission"].find(
                occ_query, {"ipNumber": 1, "is_admitted": 1, "is_discharged": 1, "is_cancelled": 1, "room_details": 1, "roomShitingDetails": 1}
            ):
                other_ip = str(other_adm.get("ipNumber") or "").strip()
                other_active = bool(other_adm.get("is_admitted")) and not bool(other_adm.get("is_discharged")) and not bool(other_adm.get("is_cancelled"))
                for s in _safe_list(other_adm.get("roomShitingDetails")):
                    if not isinstance(s, dict):
                        continue
                    sr = _clean_room_str(room_resolver(str(s.get("newRoomNo") or s.get("roomNo") or "").strip()))
                    sb = str(s.get("newBedNo") or s.get("bedNo") or "").strip().upper()
                    if sr == target_clean_room and sb == target_bed_upper:
                        if other_active and s.get("is_roomActive"):
                            if other_ip != str(admission.ipNumber).strip():
                                return Response(
                                    {"success": False, "error": f"Room {new_room} / Bed {new_bed} is currently occupied by IP {other_ip}."},
                                    status=status.HTTP_409_CONFLICT,
                                )
                        elif not s.get("is_roomCleaned", False) and not _is_auto_cleaned_room(new_room):
                            return Response(
                                {"success": False, "error": f"Room {new_room} / Bed {new_bed} is not cleaned yet. Please mark it clean in Room Enquiry first."},
                                status=status.HTTP_400_BAD_REQUEST,
                            )
                for d in _safe_list(other_adm.get("room_details")):
                    if not isinstance(d, dict):
                        continue
                    dr = _clean_room_str(room_resolver(str(d.get("roomNo") or "").strip()))
                    db = str(d.get("bedNo") or "").strip().upper()
                    if dr == target_clean_room and db == target_bed_upper:
                        if other_active and d.get("is_roomActive"):
                            if other_ip != str(admission.ipNumber).strip():
                                return Response(
                                    {"success": False, "error": f"Room {new_room} / Bed {new_bed} is currently occupied by IP {other_ip}."},
                                    status=status.HTTP_409_CONFLICT,
                                )
                        elif not d.get("is_roomCleaned", False) and not _is_auto_cleaned_room(new_room):
                            return Response(
                                {"success": False, "error": f"Room {new_room} / Bed {new_bed} is not cleaned yet. Please mark it clean in Room Enquiry first."},
                                status=status.HTTP_400_BAD_REQUEST,
                            )

            # Check if target bed is reserved for a different IP
            for bk in hms_db["hospital_roombooking"].find({"is_booked": True, "room_shifted": {"$ne": True}}):
                br = _clean_room_str(room_resolver(str(bk.get("room_number") or "").strip()))
                bb = str(bk.get("bed_number") or "").strip().upper()
                bip = str(bk.get("ip_number") or "").strip()
                if br == target_clean_room and bb == target_bed_upper and bip and bip != str(admission.ipNumber).strip():
                    return Response(
                        {"success": False, "error": f"Room {new_room} / Bed {new_bed} is reserved for IP {bip}."},
                        status=status.HTTP_409_CONFLICT,
                    )

            # ── Multiple Shifting Support: resolve current active room ────────
            existing_shiftings = _safe_list(admission.roomShitingDetails)
            room_details       = _safe_list(admission.room_details)

            old_room_no = old_bed_no = ""
            # Prioritize active room from previous shiftings
            for s in reversed(existing_shiftings):
                if isinstance(s, dict) and s.get("is_roomActive"):
                    old_room_no = str(s.get("newRoomNo", ""))
                    old_bed_no  = str(s.get("newBedNo", ""))
                    break

            if not old_room_no:
                for r in reversed(room_details):
                    if isinstance(r, dict) and r.get("is_roomActive"):
                        old_room_no = str(r.get("roomNo", ""))
                        old_bed_no  = str(r.get("bedNo", ""))
                        break

            if not old_room_no and room_details:
                last = room_details[-1]
                if isinstance(last, dict):
                    old_room_no = str(last.get("roomNo", ""))
                    old_bed_no  = str(last.get("bedNo", ""))

            # Prevent shifting to the identical room and bed
            if old_room_no and old_room_no == new_room and old_bed_no == new_bed:
                return Response(
                    {
                        "success": False,
                        "error": f"Patient is already in Room {new_room} / Bed {new_bed}.",
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            now_iso = _now_ist_iso()

            # ── Deactivate previous active room in room_details & append new active room ──
            updated_room_details = []
            max_entry_id = 0
            for room in room_details:
                if not isinstance(room, dict):
                    continue
                obj = dict(room)
                try:
                    eid = int(obj.get("room_entry_id") or 0)
                    if eid > max_entry_id:
                        max_entry_id = eid
                except (ValueError, TypeError):
                    pass
                if obj.get("is_roomActive"):
                    obj["is_roomActive"] = False
                    obj["endDateTime"]   = now_iso
                    if _is_auto_cleaned_room(obj.get("roomNo") or obj.get("roomNumber")):
                        obj["is_roomCleaned"] = True
                updated_room_details.append(obj)

            updated_room_details.append({
                "room_entry_id":  max_entry_id + 1,
                "roomNo":         new_room,
                "bedNo":          new_bed,
                "is_roomActive":  True,
                "is_roomCleaned": False,
                "startDateTime":  now_iso,
                "endDateTime":    None,
            })
            admission.room_details = updated_room_details

            # ── Deactivate previous active shift in roomShitingDetails & append new shift ──
            cleaned_shiftings = []
            for shift in existing_shiftings:
                if not isinstance(shift, dict):
                    continue
                obj = dict(shift)
                if obj.get("is_roomActive"):
                    obj["is_roomActive"] = False
                    obj["endDateTime"]   = now_iso
                    if _is_auto_cleaned_room(obj.get("newRoomNo") or obj.get("roomNo")):
                        obj["is_roomCleaned"] = True
                cleaned_shiftings.append(obj)

            new_shifting_id = generate_shifting_id(existing_shiftings)
            cleaned_shiftings.append({
                "shifting_id":      new_shifting_id,
                "bill_number":      new_shifting_id,
                "bill_no":          new_shifting_id,
                "oldRoomNo":        old_room_no,
                "oldBedNo":         old_bed_no,
                "newRoomNo":        new_room,
                "newBedNo":         new_bed,
                "shiftingDateTime": now_iso,
                "startDateTime":    now_iso,
                "endDateTime":      None,
                "shifted_by":       str(user_id),
                "is_roomActive":    True,
                "is_roomCleaned":   False,
            })

            admission.roomShitingDetails = cleaned_shiftings
            admission.lastmodified_by    = str(user_id)
            admission.lastmodified_date  = _now_ist()

            ap = _safe_list(admission.advance_payments)
            _save_admission(admission, updated_room_details, cleaned_shiftings, ap)

            # ── Mark RoomBooking as shifted (indexed direct update) ───────────
            try:
                RoomBooking.objects.filter(
                    ip_number=str(admission.ipNumber).strip(),
                    is_booked=True,
                    room_shifted=False
                ).update(
                    room_shifted=True,
                    is_booked=False
                )
            except Exception:
                traceback.print_exc()

            return Response(
                {
                    "success": True,
                    "message": "Room shifted successfully",
                    "data": {
                        "uhid":               admission.uhid,
                        "ipNumber":           admission.ipNumber,
                        "room_details":       admission.room_details,
                        "roomShitingDetails": admission.roomShitingDetails,
                    },
                },
                status=status.HTTP_200_OK,
            )

        except Exception as exc:
            traceback.print_exc()
            return Response(
                {"success": False, "error": f"Failed to shift room: {str(exc)}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


# ─────────────────────────────────────────────────────────────────────────────
# PUT /room-shifting/<ip_number>/update/
# ─────────────────────────────────────────────────────────────────────────────

@api_view(["PUT"])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def room_shifting_detail_view(request, ip_number):

    user_id     = request.headers.get("auth-user-id", "system")
    shifting_id = str(request.data.get("shifting_id", "")).strip()
    new_room    = str(request.data.get("newRoomNo",   "")).strip()
    new_bed     = str(request.data.get("newBedNo",    "")).strip()

    if not shifting_id:
        return Response(
            {"success": False, "error": "shifting_id is required"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if not new_room or not new_bed:
        return Response(
            {"success": False, "error": "newRoomNo and newBedNo are required"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Direct indexed lookup
    admission = Admission.objects.filter(ipNumber=str(ip_number).strip()).first()

    if not admission:
        return Response(
            {"success": False, "error": "Admission not found"},
            status=status.HTTP_404_NOT_FOUND,
        )

    shifting_details = _safe_list(admission.roomShitingDetails)
    room_details     = _safe_list(admission.room_details)
    advance_payments = _safe_list(admission.advance_payments)

    # Check the target shift exists
    shift_found = any(
        isinstance(s, dict) and str(s.get("shifting_id", "")) == shifting_id
        for s in shifting_details
    )
    if not shift_found:
        return Response(
            {"success": False, "error": "Shifting record not found"},
            status=status.HTTP_404_NOT_FOUND,
        )

    now_iso = _now_ist_iso()

    # ── Mark the old shift as inactive and stamp endDateTime ─────────────
    updated_shiftings = []
    old_room_no = old_bed_no = ""
    for shift in shifting_details:
        if not isinstance(shift, dict):
            continue
        obj = dict(shift)
        if str(obj.get("shifting_id", "")) == shifting_id:
            obj["is_roomActive"]      = False
            obj["endDateTime"]        = now_iso
            if _is_auto_cleaned_room(obj.get("newRoomNo") or obj.get("roomNo")):
                obj["is_roomCleaned"] = True
            obj["lastmodified_by"]    = str(user_id)
            obj["lastmodified_date"]  = now_iso
            old_room_no = str(obj.get("newRoomNo", ""))
            old_bed_no  = str(obj.get("newBedNo",  ""))
        updated_shiftings.append(obj)

    # ── New shifting entry ────────────────────────────────────────────────
    new_shifting_id = generate_shifting_id(updated_shiftings)
    updated_shiftings.append({
        "shifting_id":      new_shifting_id,
        "bill_number":      new_shifting_id,
        "bill_no":          new_shifting_id,
        "oldRoomNo":        old_room_no,
        "oldBedNo":         old_bed_no,
        "newRoomNo":        new_room,
        "newBedNo":         new_bed,
        "shiftingDateTime": now_iso,
        "startDateTime":    now_iso,
        "endDateTime":      None,
        "shifted_by":       str(user_id),
        "is_roomActive":    True,
        "is_roomCleaned":   False,
        "edited_from":      shifting_id,
    })

    # ── Deactivate current active room in room_details & stamp endDateTime ─
    updated_rooms = []
    for room in room_details:
        if not isinstance(room, dict):
            continue
        obj = dict(room)
        if obj.get("is_roomActive"):
            obj["is_roomActive"] = False
            obj["endDateTime"]   = now_iso
            if _is_auto_cleaned_room(obj.get("roomNo") or obj.get("roomNumber")):
                obj["is_roomCleaned"] = True
        updated_rooms.append(obj)

    admission.roomShitingDetails = updated_shiftings
    admission.room_details       = updated_rooms
    admission.lastmodified_by    = str(user_id)
    admission.lastmodified_date  = _now_ist()
    _save_admission(admission, updated_rooms, updated_shiftings, advance_payments)

    return Response(
        {
            "success": True,
            "message": "Room shifting updated — new record created",
            "data": {
                "ipNumber":           admission.ipNumber,
                "room_details":       admission.room_details,
                "roomShitingDetails": admission.roomShitingDetails,
            },
        },
        status=status.HTTP_200_OK,
    )


# ─────────────────────────────────────────────────────────────────────────────
# PATIENT ROOM DISCHARGE CLEANING CHECKLIST
# GET  /room-cleaning-checklist/       -> list admitted/discharged patients + saved checklist
# POST /room-cleaning-checklist/       -> create checklist in hospital_room_cleaning_checklist
# PUT  /room-cleaning-checklist/<pk>/  -> update existing checklist in-place
# DELETE /room-cleaning-checklist/<pk>/ -> soft delete checklist
# ─────────────────────────────────────────────────────────────────────────────
@api_view(["GET", "POST", "PUT", "PATCH", "DELETE"])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def room_cleaning_checklist_view(request, pk=None):
    employee_id, hospital_code, branch_code = _get_auth(request)
    outlet_code = (
        request.data.get("auth-outlet-code")
        or request.headers.get("auth-outlet-code")
        or "OLET003"
    )
    client = None
    try:
        client, hms_db = _get_hms_db()
        col = hms_db["hospital_room_cleaning_checklist"]

        def _serialize_checklist(doc):
            if not doc:
                return None
            out = dict(doc)
            if "_id" in out:
                out["_id"] = str(out["_id"])
            for dt_k in ("created_date", "lastmodified_date"):
                if hasattr(out.get(dt_k), "isoformat"):
                    out[dt_k] = out[dt_k].isoformat()
            return out

        if request.method == "GET":
            if pk:
                doc = col.find_one({"checklist_id": str(pk), "is_active": {"$ne": False}})
                if not doc:
                    return Response({"success": False, "error": "Checklist not found"}, status=status.HTTP_404_NOT_FOUND)
                return Response({"success": True, "data": _serialize_checklist(doc)}, status=status.HTTP_200_OK)

            status_filter = str(request.GET.get("status_filter") or "admitted").strip().lower()
            search_q = str(request.GET.get("search") or "").strip()
            page = max(1, int(request.GET.get("page") or 1))
            page_size = min(200, max(1, int(request.GET.get("page_size") or 25)))

            # Build room metadata map (room_number -> floor, block, room_category)
            room_meta = {}
            for r in hms_db["hospital_room"].find({}, {"room_number": 1, "floor": 1, "nursing_station": 1, "block": 1, "room_category": 1, "_id": 0}):
                rn = str(r.get("room_number") or "").strip()
                if rn:
                    meta_val = {
                        "floor": str(r.get("floor") or r.get("nursing_station") or "").strip(),
                        "block": str(r.get("block") or "").strip(),
                        "room_category": str(r.get("room_category") or "").strip(),
                    }
                    room_meta[rn.upper()] = meta_val
                    room_meta[_clean_room_str(rn)] = meta_val

            gp_ip_list = list({
                str(g.get("ip_number") or "").strip()
                for g in hms_db["hospital_gatepass"].find({"is_active": {"$ne": False}}, {"ip_number": 1, "_id": 0})
                if g.get("ip_number")
            })

            adm_q = {
                "is_cancelled": {"$ne": True},
                "$or": [
                    {"ipNumber": {"$in": gp_ip_list}},
                    {"gate_pass_issued": True},
                    {"ward_status": {"$regex": "^gate pass issued$", "$options": "i"}},
                ],
            }

            # Fetch admissions sorted newest first
            adm_docs = list(
                hms_db["hospital_admission"]
                .find(adm_q, {
                    "_id": 0,
                    "uhid": 1,
                    "ipNumber": 1,
                    "ip_number": 1,
                    "admissionDateTime": 1,
                    "dischargeDateTime": 1,
                    "is_admitted": 1,
                    "is_discharged": 1,
                    "ward_status": 1,
                    "room_details": 1,
                    "roomShitingDetails": 1,
                    "room_category": 1,
                    "customer_type": 1,
                })
                .sort("_id", -1)
                .limit(1000)
            )

            uhids = list({str(a.get("uhid") or "").strip() for a in adm_docs if a.get("uhid")})
            patient_map = {}
            if uhids:
                for p in hms_db["hospital_patient"].find(
                    {"uhid": {"$in": uhids}},
                    {
                        "uhid": 1,
                        "patient_name": 1,
                        "salutation": 1,
                        "firstName": 1,
                        "middleName": 1,
                        "lastName": 1,
                        "mobile": 1,
                        "mobilePhone": 1,
                        "age": 1,
                        "gender": 1,
                        "_id": 0,
                    },
                ):
                    u = str(p.get("uhid") or "").strip()
                    if u:
                        patient_map[u] = p
                        patient_map[u.upper()] = p

            ip_list = list({str(a.get("ipNumber") or a.get("ip_number") or "").strip() for a in adm_docs if (a.get("ipNumber") or a.get("ip_number"))})
            checklist_by_ip_room = {}
            checklist_by_ip = {}
            if ip_list:
                for cl in col.find(
                    {"ip_number": {"$in": ip_list}, "is_active": {"$ne": False}}
                ).sort("created_date", -1):
                    s_cl = _serialize_checklist(cl)
                    ip_k = str(cl.get("ip_number") or "").strip()
                    rm_k = str(cl.get("room_no") or "").strip().upper()
                    if ip_k and rm_k and (ip_k, rm_k) not in checklist_by_ip_room:
                        checklist_by_ip_room[(ip_k, rm_k)] = s_cl
                    if ip_k and ip_k not in checklist_by_ip:
                        checklist_by_ip[ip_k] = s_cl

            rows = []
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

                r_details = _safe_list(adm.get("room_details"))
                active_rm = next((r for r in reversed(r_details) if isinstance(r, dict) and r.get("is_roomActive")), None)
                if not active_rm and r_details:
                    last_rm = r_details[-1]
                    active_rm = last_rm if isinstance(last_rm, dict) else None

                room_no = str((active_rm or {}).get("roomNo") or (active_rm or {}).get("roomNumber") or "").strip()
                bed_no = str((active_rm or {}).get("bedNo") or (active_rm or {}).get("bedNumber") or "").strip()
                rm_info = room_meta.get(room_no.upper()) or room_meta.get(_clean_room_str(room_no)) or {}
                floor = rm_info.get("floor") or ""
                block = rm_info.get("block") or ""
                room_cat = str((active_rm or {}).get("room_category") or adm.get("room_category") or rm_info.get("room_category") or "").strip()

                if search_q:
                    sq = search_q.lower()
                    if not (
                        sq in uhid.lower()
                        or sq in ip_no.lower()
                        or sq in pat_name.lower()
                        or sq in room_no.lower()
                        or sq in floor.lower()
                    ):
                        continue

                cl_doc = checklist_by_ip_room.get((ip_no, room_no.upper())) or checklist_by_ip.get(ip_no)
                if status_filter == "pending" and cl_doc:
                    continue
                if status_filter == "completed" and not cl_doc:
                    continue
                adm_dt = adm.get("admissionDateTime")
                dis_dt = adm.get("dischargeDateTime")
                rows.append({
                    "uhid": uhid,
                    "ip_number": ip_no,
                    "patient_name": pat_name,
                    "mobile": pat.get("mobile") or pat.get("mobilePhone") or "",
                    "age": pat.get("age") or "",
                    "gender": pat.get("gender") or "",
                    "room_no": room_no,
                    "bed_no": bed_no,
                    "floor": floor,
                    "block": block,
                    "room_category": room_cat,
                    "is_admitted": bool(adm.get("is_admitted")),
                    "is_discharged": bool(adm.get("is_discharged")),
                    "ward_status": adm.get("ward_status") or "",
                    "admission_date": adm_dt.isoformat() if hasattr(adm_dt, "isoformat") else (str(adm_dt) if adm_dt else ""),
                    "discharge_date": dis_dt.isoformat() if hasattr(dis_dt, "isoformat") else (str(dis_dt) if dis_dt else ""),
                    "checklist": cl_doc,
                })

            total = len(rows)
            total_pages = max(1, (total + page_size - 1) // page_size)
            start = (page - 1) * page_size
            paged = rows[start:start + page_size]

            return Response({
                "success": True,
                "data": paged,
                "count": total,
                "total_pages": total_pages,
                "current_page": page,
            }, status=status.HTTP_200_OK)

        if request.method == "POST":
            data = request.data if isinstance(request.data, dict) else {}
            ip_no = str(data.get("ip_number") or "").strip()
            room_no = str(data.get("room_no") or "").strip()
            if not ip_no and not room_no:
                return Response({"success": False, "error": "IP Number or Room No is required"}, status=status.HTTP_400_BAD_REQUEST)

            now_dt = _now_ist()
            checklist_id = f"RCC-{uuid4().hex[:10].upper()}"
            doc = {
                "checklist_id": checklist_id,
                "hospital_code": hospital_code,
                "branch_code": branch_code,
                "outlet_code": outlet_code,
                "uhid": str(data.get("uhid") or "").strip(),
                "ip_number": ip_no,
                "patient_name": str(data.get("patient_name") or "").strip(),
                "room_no": room_no,
                "bed_no": str(data.get("bed_no") or "").strip(),
                "floor": str(data.get("floor") or "").strip(),
                "block": str(data.get("block") or "").strip(),
                "room_category": str(data.get("room_category") or "").strip(),
                "inspection_details": data.get("inspection_details") or {},
                "missing_damaged_details": str(data.get("missing_damaged_details") or "").strip(),
                "time_details": data.get("time_details") or {},
                "verification": data.get("verification") or {},
                "final_room_status": str(data.get("final_room_status") or "Ready for Next Patient").strip(),
                "remarks": str(data.get("remarks") or "").strip(),
                "created_by": str(employee_id),
                "created_date": now_dt,
                "lastmodified_by": str(employee_id),
                "lastmodified_date": now_dt,
                "is_active": True,
            }
            col.insert_one(doc)
            return Response({"success": True, "data": _serialize_checklist(doc)}, status=status.HTTP_201_CREATED)

        if request.method in ("PUT", "PATCH"):
            target_id = str(pk or (request.data or {}).get("checklist_id") or "").strip()
            if not target_id:
                return Response({"success": False, "error": "checklist_id is required"}, status=status.HTTP_400_BAD_REQUEST)
            data = request.data if isinstance(request.data, dict) else {}
            now_dt = _now_ist()
            update_fields = {
                "room_no": str(data.get("room_no") or "").strip(),
                "bed_no": str(data.get("bed_no") or "").strip(),
                "floor": str(data.get("floor") or "").strip(),
                "block": str(data.get("block") or "").strip(),
                "room_category": str(data.get("room_category") or "").strip(),
                "inspection_details": data.get("inspection_details") or {},
                "missing_damaged_details": str(data.get("missing_damaged_details") or "").strip(),
                "time_details": data.get("time_details") or {},
                "verification": data.get("verification") or {},
                "final_room_status": str(data.get("final_room_status") or "Ready for Next Patient").strip(),
                "remarks": str(data.get("remarks") or "").strip(),
                "lastmodified_by": str(employee_id),
                "lastmodified_date": now_dt,
            }
            res = col.update_one(
                {"checklist_id": target_id, "is_active": {"$ne": False}},
                {"$set": update_fields},
            )
            if res.matched_count == 0:
                return Response({"success": False, "error": "Checklist not found"}, status=status.HTTP_404_NOT_FOUND)
            updated = col.find_one({"checklist_id": target_id})
            return Response({"success": True, "data": _serialize_checklist(updated)}, status=status.HTTP_200_OK)

        if request.method == "DELETE":
            target_id = str(pk or "").strip()
            if not target_id:
                return Response({"success": False, "error": "checklist_id is required"}, status=status.HTTP_400_BAD_REQUEST)
            col.update_one(
                {"checklist_id": target_id},
                {"$set": {"is_active": False, "lastmodified_by": str(employee_id), "lastmodified_date": _now_ist()}},
            )
            return Response({"success": True, "message": "Checklist deleted"}, status=status.HTTP_200_OK)

    except Exception as e:
        traceback.print_exc()
        return Response({"success": False, "error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    finally:
        if client:
            client.close()
