import json
import pytz
from django.views.decorators.csrf import csrf_exempt
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from django.utils import timezone
from django.db.models import Q

from hospital.models import PatientDietOrder, DietMaster, DietExtraMaster
from pyauth.auth import HasRoleAndDataPermission

import os
from pymongo import MongoClient
from bson import ObjectId
from bson.decimal128 import Decimal128

IST = pytz.timezone("Asia/Kolkata")
MONGO_URI = os.getenv("GLOBAL_DB_HOST")

def to_float(value):
    if value is None:
        return 0.0
    if isinstance(value, Decimal128):
        return float(value.to_decimal())
    try:
        return float(value)
    except (ValueError, TypeError):
        return 0.0


# ─── Save / Place a new Diet Order ────────────────────────────────────────────
@csrf_exempt
@api_view(["POST"])
@permission_classes([HasRoleAndDataPermission])
def save_diet_order(request):
    try:
        data = request.data

        uhid             = data.get("uhid", "")
        ip_number        = data.get("inpatient_number") or data.get("ipNumber", "")
        patient_name     = data.get("patient_name", "")
        ward_name        = data.get("ward_name", "")
        raw_r = str(data.get("room_no") or data.get("roomNo") or "").strip()
        if raw_r in ["", "-", "None", "null"]:
            raw_r = str(data.get("ward_name") or data.get("wardName") or "").strip()
        if raw_r in ["-", "None", "null"]:
            raw_r = ""
        room_no          = raw_r
        food_items       = data.get("food_items", "")
        diet_type        = data.get("diet_type", "")
        special_diet_note = data.get("special_diet_note", "")
        meal_time        = data.get("meal_time", "Lunch")
        extra_items      = data.get("extra_items", [])          # list of {item, qty}
        attender_count   = int(data.get("attender_count", 0))
        special_instructions = data.get("special_instructions", "")

        diet_price        = to_float(data.get("diet_price", 0))
        extra_items_price = to_float(data.get("extra_items_price", 0))
        total_price       = to_float(data.get("total_price", 0))

        ordered_by       = data.get("auth-user-id", "")
        branch_code      = data.get("auth-branch-code", "")
        hospital_code    = data.get("auth-hospital-code", "")

        if not uhid or not diet_type:
            return Response({"success": False, "error": "uhid and diet_type are required."}, status=400)

        diet_id = data.get("diet_id")
        
        # Use MongoClient for updates to handle MongoDB string IDs
        with MongoClient(MONGO_URI) as client:
            db = client["HMS"]
            col = db["hospital_patientdietorder"]
            
            if diet_id:
                try:
                    oid = ObjectId(diet_id)
                    existing = col.find_one({"_id": oid})
                    if not existing:
                        return Response({"success": False, "error": "Order not found"}, status=404)
                    
                    if existing.get("status") != "Ordered":
                        return Response({"success": False, "error": f"Cannot edit order with status {existing.get('status')}"}, status=400)
                    
                    # Update existing record
                    col.update_one(
                        {"_id": oid},
                        {"$set": {
                            "uhid": uhid,
                            "inpatient_number": ip_number,
                            "patient_name": patient_name,
                            "ward_name": ward_name,
                            "room_no": room_no,
                            "food_items": food_items,
                            "diet_type": diet_type,
                            "special_diet_note": special_diet_note,
                            "meal_time": meal_time,
                            "extra_items": extra_items,
                            "attender_count": attender_count,
                            "special_instructions": special_instructions,
                            "diet_price": Decimal128(str(diet_price)),
                            "extra_items_price": Decimal128(str(extra_items_price)),
                            "total_price": Decimal128(str(total_price)),
                            "ordered_by": ordered_by,
                            "branch_code": branch_code,
                            "hospital_code": hospital_code,
                            "lastmodified_by": ordered_by,
                            "lastmodified_date": timezone.now()
                        }}
                    )
                    return Response({"success": True, "message": "Order updated successfully"})
                except Exception as e:
                    return Response({"success": False, "error": f"Update Error: {str(e)}"}, status=500)
            else:
                # Create new record via ORM (safe for new records)
                order = PatientDietOrder()
                order.uhid                 = uhid
                order.inpatient_number     = ip_number
                order.patient_name         = patient_name
                order.ward_name            = ward_name
                order.room_no              = room_no
                order.food_items           = food_items
                order.diet_type            = diet_type
                order.special_diet_note    = special_diet_note
                order.meal_time            = meal_time
                order.extra_items          = extra_items
                order.attender_count       = attender_count
                order.special_instructions = special_instructions
                order.diet_price           = diet_price
                order.extra_items_price    = extra_items_price
                order.total_price          = total_price
                order.status               = "Ordered"
                order.order_date           = timezone.now()
                order.ordered_by           = ordered_by
                order.branch_code          = branch_code
                order.hospital_code        = hospital_code
                order.save()
                return Response({"success": True, "message": "Order placed successfully"})

    except Exception as e:
        import traceback
        return Response({"success": False, "error": str(e), "trace": traceback.format_exc()}, status=500)


# ─── Get Diet Orders for a patient ────────────────────────────────────────────
@csrf_exempt
@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def get_diet_orders(request):
    try:
        uhid       = request.GET.get("uhid", "")
        ip_number  = request.GET.get("ipNumber", "")

        if not uhid:
            return Response({"success": False, "error": "uhid is required."}, status=400)

        query = {"uhid": uhid}
        if ip_number:
            query["inpatient_number"] = ip_number

        with MongoClient(MONGO_URI) as client:
            db = client["HMS"]
            # Auto-sync standing diet plans for today
            today_ymd = timezone.now().astimezone(IST).strftime("%Y-%m-%d")
            try:
                sync_daily_diet_orders_for_date(today_ymd, db=db)
            except Exception as sync_err:
                print("Auto-sync diet warning:", sync_err)

            col = db["hospital_patientdietorder"]
            cursor = col.find(query).sort("order_date", -1)
            
            orders = []
            for o in cursor:
                # Date Formatting
                order_date = o.get("order_date")
                if order_date:
                    if order_date.tzinfo is None:
                        # Naive datetime from MongoDB, assume UTC
                        order_date = pytz.utc.localize(order_date)
                    
                    order_date_ist = order_date.astimezone(IST)
                    date_str = order_date_ist.strftime("%d-%m-%Y")
                    time_str = order_date_ist.strftime("%I:%M %p")
                else:
                    date_str = time_str = ""

                orders.append({
                    "diet_id":             str(o.get("_id")),
                    "uhid":                o.get("uhid"),
                    "inpatient_number":    o.get("inpatient_number"),
                    "patient_name":        o.get("patient_name"),
                    "ward_name":           o.get("ward_name"),
                    "room_no":             o.get("room_no"),
                    "diet_type":           o.get("diet_type"),
                    "food_items":          o.get("food_items"),
                    "special_diet_note":   o.get("special_diet_note"),
                    "meal_time":           o.get("meal_time"),
                    "extra_items":         json.loads(o.get("extra_items") or "[]") if isinstance(o.get("extra_items"), str) else o.get("extra_items", []),
                    "attender_count":      o.get("attender_count", 0),
                    "diet_price":          to_float(o.get("diet_price", 0)),
                    "extra_items_price":   to_float(o.get("extra_items_price", 0)),
                    "total_price":         to_float(o.get("total_price", 0)),
                    "special_instructions": o.get("special_instructions"),
                    "status":              o.get("status"),
                    "ordered_by":          o.get("ordered_by"),
                    "order_date":          date_str,
                    "order_time":          time_str,
                })

        return Response({"success": True, "data": orders})

    except Exception as e:
        import traceback
        return Response({"success": False, "error": str(e), "trace": traceback.format_exc()}, status=500)


# ─── Update Diet Order Status ──────────────────────────────────────────────────
@csrf_exempt
@api_view(["POST", "PATCH"])
@permission_classes([HasRoleAndDataPermission])
def update_diet_status(request):
    try:
        data     = request.data
        diet_id  = data.get("diet_id")
        status   = data.get("status", "")
        modified_by = data.get("auth-user-id", "")

        if not diet_id:
            return Response({"success": False, "error": "diet_id is required."}, status=400)

        valid_statuses = ["Ordered", "Received", "Delivered", "Cancelled"]
        if status not in valid_statuses:
            return Response({"success": False, "error": f"Invalid status. Choose from {valid_statuses}"}, status=400)

        with MongoClient(MONGO_URI) as client:
            db = client["HMS"]
            col = db["hospital_patientdietorder"]
            
            # Try to update by _id (which is diet_id)
            try:
                oid = ObjectId(diet_id)
            except:
                return Response({"success": False, "error": "Invalid ID format."}, status=400)

            res = col.update_one(
                {"_id": oid},
                {"$set": {
                    "status": status,
                    "lastmodified_by": modified_by,
                    "lastmodified_date": timezone.now()
                }}
            )

            if res.matched_count == 0:
                return Response({"success": False, "error": "Diet order not found."}, status=404)

        return Response({"success": True, "diet_id": diet_id, "status": status})

    except Exception as e:
        import traceback
        return Response({"success": False, "error": str(e), "trace": traceback.format_exc()}, status=500)


# ─── Diet Master Views ────────────────────────────────────────────────────────
@csrf_exempt
@api_view(["GET"])
# @permission_classes([IsAuthenticated])
def get_diet_master(request):
    try:
        active_only = request.GET.get("active_only", "true").lower() == "true"
        
        query = {}
        if active_only:
            query["is_active"] = True

        with MongoClient(MONGO_URI) as client:
            db = client["HMS"]
            col = db["hospital_dietmaster"]
            cursor = col.find(query).sort("diet_name", 1)
            
            data = []
            for doc in cursor:
                data.append({
                    "diet_id":         str(doc.get('_id')),
                    "item_id":         doc.get('item_id', ""),
                    "diet_name":       doc.get('diet_name', ""),
                    "schedule_type":   doc.get('schedule_type', "weekly"),
                    "weekly_menu":     doc.get('weekly_menu', {}),
                    "liquid_schedule": doc.get('liquid_schedule', []),
                    "morning_items":   doc.get('morning_items', ""),
                    "afternoon_items": doc.get('afternoon_items', ""),
                    "evening_items":   doc.get('evening_items', ""),
                    "dinner_items":    doc.get('dinner_items', ""),
                    "price":           to_float(doc.get('price', 0)),
                    "is_active":       doc.get('is_active', True),
                })

        return Response({"success": True, "data": data})

    except Exception as e:
        import traceback
        return Response({"success": False, "error": str(e), "trace": traceback.format_exc()}, status=500)


# ─── Add Extra Food to Existing Order ─────────────────────────────────────────
@csrf_exempt
@api_view(["POST"])
@permission_classes([HasRoleAndDataPermission])
def add_extra_to_order(request):
    try:
        data = request.data
        diet_id = data.get("diet_id")
        extra_item = data.get("extra_item") # {item_name, qty, price}
        
        if not diet_id or not extra_item:
            return Response({"success": False, "error": "diet_id and extra_item are required."}, status=400)
            
        with MongoClient(MONGO_URI) as client:
            db = client["HMS"]
            col = db["hospital_patientdietorder"]
            
            try:
                oid = ObjectId(diet_id)
            except:
                return Response({"success": False, "error": "Invalid ID format."}, status=400)

            order = col.find_one({"_id": oid})
            if not order:
                return Response({"success": False, "error": "Order not found."}, status=404)
            
            current_extras = json.loads(order.get("extra_items") or "[]") if isinstance(order.get("extra_items"), str) else order.get("extra_items", [])
            current_extras.append(extra_item)
            
            extra_price = to_float(extra_item.get("price", 0)) * int(extra_item.get("qty", 1))
            new_extra_total = to_float(order.get("extra_items_price", 0)) + extra_price
            new_grand_total = to_float(order.get("total_price", 0)) + extra_price
            
            col.update_one(
                {"_id": oid},
                {"$set": {
                    "extra_items": current_extras,
                    "extra_items_price": new_extra_total,
                    "total_price": new_grand_total
                }}
            )
            
        return Response({"success": True})
    except Exception as e:
        import traceback
        return Response({"success": False, "error": str(e), "trace": traceback.format_exc()}, status=500)

@csrf_exempt
@api_view(["POST"])
@permission_classes([HasRoleAndDataPermission])
def update_diet_order_extras(request):
    try:
        data = request.data
        diet_id = data.get("diet_id")
        extra_items = data.get("extra_items") # List of {item_name, qty, price}
        
        if not diet_id or extra_items is None:
            return Response({"success": False, "error": "diet_id and extra_items are required."}, status=400)
            
        with MongoClient(MONGO_URI) as client:
            db = client["HMS"]
            col = db["hospital_patientdietorder"]
            
            try:
                oid = ObjectId(diet_id)
            except:
                return Response({"success": False, "error": "Invalid ID format."}, status=400)

            order = col.find_one({"_id": oid})
            if not order:
                return Response({"success": False, "error": "Order not found."}, status=404)
            
            # Recalculate totals
            extra_items_price = sum(to_float(item.get("price", 0)) * int(item.get("qty", 1)) for item in extra_items)
            diet_price = to_float(order.get("diet_price", 0))
            total_price = diet_price + extra_items_price
            
            col.update_one(
                {"_id": oid},
                {"$set": {
                    "extra_items": extra_items,
                    "extra_items_price": extra_items_price,
                    "total_price": total_price
                }}
            )
            
        return Response({"success": True})
    except Exception as e:
        import traceback
        return Response({"success": False, "error": str(e), "trace": traceback.format_exc()}, status=500)

@csrf_exempt
@api_view(["POST"])
@permission_classes([HasRoleAndDataPermission])
def save_diet_master(request):
    try:
        data       = request.data
        diet_id    = data.get("diet_id")
        diet_name  = data.get("diet_name")
        morning_items   = data.get("morning_items")
        afternoon_items = data.get("afternoon_items")
        evening_items   = data.get("evening_items")
        dinner_items    = data.get("dinner_items")
        price           = to_float(data.get("price", 0))
        is_active       = data.get("is_active", True)
        user_id         = data.get("auth-user-id")
        custom_item_id  = data.get("item_id", "")

        if not diet_name:
            return Response({"success": False, "error": "diet_name is required."}, status=400)

        from django.conf import settings
        import pymongo
        from bson import ObjectId
        import uuid
        
        client = pymongo.MongoClient(settings.DATABASES['default']['CLIENT']['host'])
        db = client[settings.DATABASES['default']['NAME']]
        col = db['hospital_dietmaster']

        update_data = {
            "diet_name": diet_name,
            "morning_items": morning_items,
            "afternoon_items": afternoon_items,
            "evening_items": evening_items,
            "dinner_items": dinner_items,
            "price": price,
            "is_active": is_active,
            "hospital_code": "SH001"
        }
        if "schedule_type" in data:
            update_data["schedule_type"] = data.get("schedule_type") or "weekly"
        if "weekly_menu" in data and isinstance(data.get("weekly_menu"), dict):
            update_data["weekly_menu"] = data.get("weekly_menu")
        if "liquid_schedule" in data and isinstance(data.get("liquid_schedule"), list):
            update_data["liquid_schedule"] = data.get("liquid_schedule")
        
        if custom_item_id:
            update_data["item_id"] = custom_item_id
        
        if diet_id:
            update_data["lastmodified_by"] = user_id
            col.update_one({"_id": ObjectId(diet_id)}, {"$set": update_data})
            save_id = diet_id
        else:
            update_data["created_by"] = user_id
            if custom_item_id:
                update_data["item_id"] = custom_item_id
            else:
                last_item = col.find_one({"item_id": {"$regex": "^D-"}}, sort=[("_id", pymongo.DESCENDING)])
                new_id = "D-01"
                if last_item and last_item.get("item_id"):
                    try:
                        last_num = int(last_item["item_id"].replace("D-", ""))
                        new_id = f"D-{last_num + 1:02d}"
                    except:
                        pass
                update_data["item_id"] = new_id
                
            res = col.insert_one(update_data)
            save_id = str(res.inserted_id)
        
        client.close()

        return Response({"success": True, "diet_id": save_id})
    except Exception as e:
        import traceback
        print(traceback.format_exc())
        return Response({"success": False, "error": f"Save Error: {str(e)}"}, status=500)


# ─── Comprehensive Diet Order Report ──────────────────────────────────────────
@csrf_exempt
@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def get_all_diet_orders(request):
    try:
        from_date = request.GET.get("from_date")
        to_date   = request.GET.get("to_date")
        status    = request.GET.get("status")

        query = {}
        if from_date and to_date:
            from datetime import datetime, timedelta
            start_ist = IST.localize(datetime.strptime(from_date, "%Y-%m-%d"))
            end_ist   = IST.localize(datetime.strptime(to_date, "%Y-%m-%d") + timedelta(days=1))
            start_utc = start_ist.astimezone(pytz.UTC)
            end_utc   = end_ist.astimezone(pytz.UTC)
            query["order_date"] = {"$gte": start_utc, "$lt": end_utc}

        if status:
            query["status"] = status
        
        meal_time = request.GET.get("meal_time")
        if meal_time:
            query["meal_time"] = meal_time

        diet_type = request.GET.get("diet_type")
        if diet_type:
            query["diet_type"] = diet_type

        with MongoClient(MONGO_URI) as client:
            db = client["HMS"]
            # Auto-sync standing diet plans for today when viewing today's orders
            today_ymd = timezone.now().astimezone(IST).strftime("%Y-%m-%d")
            if (not from_date and not to_date) or (
                (not from_date or from_date <= today_ymd) and (not to_date or to_date >= today_ymd)
            ):
                try:
                    sync_daily_diet_orders_for_date(today_ymd, db=db)
                except Exception as sync_err:
                    print("Auto-sync diet warning:", sync_err)

            col = db["hospital_patientdietorder"]
            cursor = col.find(query).sort("order_date", -1)

            orders = []
            for o in cursor:
                # Date Formatting
                order_date = o.get("order_date")
                if order_date:
                    if order_date.tzinfo is None:
                        # Naive datetime from MongoDB, assume UTC
                        order_date = pytz.utc.localize(order_date)
                    
                    order_date_ist = order_date.astimezone(IST)
                    date_str = order_date_ist.strftime("%d-%m-%Y")
                    time_str = order_date_ist.strftime("%I:%M %p")
                else:
                    date_str = time_str = ""

                orders.append({
                    "diet_id":             str(o.get("_id")),
                    "uhid":                o.get("uhid"),
                    "inpatient_number":    o.get("inpatient_number"),
                    "patient_name":        o.get("patient_name"),
                    "ward_name":           o.get("ward_name"),
                    "room_no":             o.get("room_no"),
                    "diet_type":           o.get("diet_type"),
                    "food_items":          o.get("food_items"),
                    "special_diet_note":   o.get("special_diet_note"),
                    "meal_time":           o.get("meal_time"),
                    "extra_items":         json.loads(o.get("extra_items") or "[]") if isinstance(o.get("extra_items"), str) else o.get("extra_items", []),
                    "attender_count":      o.get("attender_count", 0),
                    "diet_price":          to_float(o.get("diet_price", 0)),
                    "extra_items_price":   to_float(o.get("extra_items_price", 0)),
                    "total_price":         to_float(o.get("total_price", 0)),
                    "special_instructions": o.get("special_instructions"),
                    "status":              o.get("status"),
                    "ordered_by":          o.get("ordered_by"),
                    "order_date":          date_str,
                    "order_time":          time_str,
                })

        return Response({"success": True, "data": orders})

    except Exception as e:
        import traceback
        return Response({"success": False, "error": str(e), "trace": traceback.format_exc()}, status=500)

# ─── Diet Extra Master Views ──────────────────────────────────────────────────
@csrf_exempt
@api_view(["GET"])
def get_diet_extra_master(request):
    try:
        active_only = request.GET.get("active_only", "true").lower() == "true"
        room_type = request.GET.get("room_type", "").strip().upper()
        
        query = {}
        if active_only:
            query["is_active"] = True
        if room_type in ["VIP", "NORMAL"]:
            query["room_type"] = room_type

        with MongoClient(MONGO_URI) as client:
            db = client["HMS"]
            col = db["hospital_dietextramaster"]
            cursor = col.find(query).sort("item_name", 1)
            
            data = []
            for doc in cursor:
                data.append({
                    "extra_id":     str(doc.get('_id')),
                    "id":           doc.get('id'),
                    "item_id":      doc.get('item_id', ""),
                    "item_name":    doc.get('item_name', ""),
                    "clean_name":   doc.get('clean_name', doc.get('item_name', "")),
                    "room_type":    doc.get('room_type', "NORMAL"),
                    "category":     doc.get('category', ""),
                    "meal_sessions": doc.get('meal_sessions') or ["Breakfast", "Lunch", "Snacks", "Dinner"],
                    "serving_size": doc.get('serving_size', ""),
                    "calories":     doc.get('calories', 0),
                    "price":        to_float(doc.get('price', 0)),
                    "is_active":    doc.get('is_active', True),
                })

        return Response({"success": True, "data": data})
    except Exception as e:
        return Response({"success": False, "error": str(e)}, status=500)

@csrf_exempt
@api_view(["POST"])
@permission_classes([HasRoleAndDataPermission])
def save_diet_extra_master(request):
    try:
        data       = request.data
        extra_id   = data.get("extra_id")
        item_name  = data.get("item_name")
        price      = to_float(data.get("price", 0))
        is_active  = data.get("is_active", True)
        user_id    = data.get("auth-user-id")
        custom_item_id  = data.get("item_id", "")
        room_type  = str(data.get("room_type", "NORMAL")).strip().upper()
        category   = data.get("category", "")
        raw_sessions = data.get("meal_sessions")
        valid_sessions = ["Breakfast", "Lunch", "Snacks", "Dinner"]
        if isinstance(raw_sessions, list) and len(raw_sessions) > 0:
            meal_sessions = [s for s in valid_sessions if s in raw_sessions] or valid_sessions
        else:
            meal_sessions = valid_sessions
        serving_size = data.get("serving_size", "")
        calories   = int(data.get("calories", 0))
        clean_name = data.get("clean_name", item_name)

        if not item_name:
            return Response({"success": False, "error": "item_name is required."}, status=400)

        from django.conf import settings
        import pymongo
        from bson import ObjectId
        import uuid

        client = pymongo.MongoClient(settings.DATABASES['default']['CLIENT']['host'])
        db = client[settings.DATABASES['default']['NAME']]
        col = db['hospital_dietextramaster']
        
        update_data = {
            "item_name": item_name,
            "clean_name": clean_name,
            "room_type": room_type if room_type in ["VIP", "NORMAL"] else "NORMAL",
            "category": category,
            "meal_sessions": meal_sessions,
            "serving_size": serving_size,
            "calories": calories,
            "price": price,
            "is_active": is_active,
            "hospital_code": "SH001",
            "branch_code": "SHB001"
        }
        if custom_item_id:
            update_data["item_id"] = custom_item_id

        if extra_id:
            col.update_one({"_id": ObjectId(extra_id)}, {"$set": update_data})
            save_id = extra_id
        else:
            update_data["created_by"] = user_id
            if custom_item_id:
                update_data["item_id"] = custom_item_id
            else:
                prefix = "EX-VIP" if room_type == "VIP" else "EX-NORM"
                last_item = col.find_one({"item_id": {"$regex": f"^{prefix}-"}}, sort=[("_id", pymongo.DESCENDING)])
                new_id = f"{prefix}-01"
                if last_item and last_item.get("item_id"):
                    try:
                        last_num = int(last_item["item_id"].replace(f"{prefix}-", ""))
                        new_id = f"{prefix}-{last_num + 1:02d}"
                    except:
                        pass
                update_data["item_id"] = new_id
                
            res = col.insert_one(update_data)
            save_id = str(res.inserted_id)

        client.close()
        return Response({"success": True, "extra_id": save_id})
    except Exception as e:
        return Response({"success": False, "error": str(e)}, status=500)


# ═══════════════════════════════════════════════════════════════════════════════
# STANDING AUTO-RECURRING DIET PLAN & KITCHEN / CANTEEN WORKFLOW
# ═══════════════════════════════════════════════════════════════════════════════

WEEKLY_SESSION_ORDER = ["Morning", "Breakfast", "Mid morning", "Lunch", "Evening", "Dinner"]


def _build_session_entries(master_doc, weekday_name):
    """Return list of (session_name, food_items_str, structured_items_list) for a diet master on a weekday."""
    if not master_doc:
        return []
    sched_type = master_doc.get("schedule_type", "weekly")
    if sched_type == "liquid_hourly":
        lsched = master_doc.get("liquid_schedule") or []
        entries = []
        for slot in lsched:
            t = str(slot.get("time") or "").strip()
            lbl = str(slot.get("label") or "").strip()
            if t and lbl:
                entries.append((t, lbl, [slot]))
        return entries

    wmenu = master_doc.get("weekly_menu") or {}
    day_map = wmenu.get(weekday_name) or {}
    if day_map:
        entries = []
        for sess in WEEKLY_SESSION_ORDER:
            items = day_map.get(sess) or []
            if items:
                lbl = ", ".join(x.get("label") or x.get("item", "") for x in items if isinstance(x, dict))
                if lbl:
                    entries.append((sess, lbl, items))
        if entries:
            return entries

    # Fallback to legacy 4-session flat strings
    fallback = [
        ("Breakfast", master_doc.get("morning_items", "")),
        ("Lunch", master_doc.get("afternoon_items", "")),
        ("Evening", master_doc.get("evening_items", "")),
        ("Dinner", master_doc.get("dinner_items", "")),
    ]
    return [
        (s, txt, [{"item": p.strip(), "qty": "", "label": p.strip()} for p in txt.split(",") if p.strip()])
        for s, txt in fallback if str(txt or "").strip()
    ]


def close_patient_diet_plan(ip_number=None, uhid=None, user_id="SYSTEM", reason="Discharged"):
    """Close active standing diet plan(s) when patient is discharged or admission cancelled."""
    if not ip_number and not uhid:
        return 0
    q = {"is_active": True}
    if ip_number:
        q["inpatient_number"] = ip_number
    elif uhid:
        q["uhid"] = uhid
    with MongoClient(MONGO_URI) as client:
        db = client["HMS"]
        res = db["hospital_patient_diet_plan"].update_many(
            q,
            {"$set": {
                "is_active": False,
                "ended_at": timezone.now(),
                "ended_by": user_id or "SYSTEM",
                "end_reason": reason,
            }},
        )
        return res.modified_count


def _session_schedule_hm(sess_name):
    """Map meal session name or liquid time slot (e.g. '2.00pm') to (hour_24, minute) in IST."""
    import re
    s = str(sess_name or "").strip().lower()
    fixed_map = {
        "morning": (6, 0),
        "breakfast": (7, 0),
        "mid morning": (10, 0),
        "mid-morning": (10, 0),
        "lunch": (12, 0),
        "evening": (16, 0),
        "snacks": (16, 0),
        "dinner": (19, 0),
    }
    if s in fixed_map:
        return fixed_map[s]
    m = re.match(r'^(\d{1,2})(?:[.:](\d{2}))?\s*(am|pm)$', s)
    if m:
        hr = int(m.group(1))
        mn = int(m.group(2) or 0)
        ampm = m.group(3)
        if ampm == "pm" and hr < 12:
            hr += 12
        elif ampm == "am" and hr == 12:
            hr = 0
        return (hr, mn)
    return (8, 0)


def sync_daily_diet_orders_for_date(target_date_str=None, db=None):
    """Idempotently generate session orders for target_date_str for all active standing diet plans."""
    from datetime import datetime, timedelta
    now_ist = timezone.now().astimezone(IST)
    if target_date_str:
        target_dt_ist = IST.localize(datetime.strptime(target_date_str, "%Y-%m-%d"))
    else:
        target_dt_ist = now_ist.replace(hour=0, minute=0, second=0, microsecond=0)
        target_date_str = target_dt_ist.strftime("%Y-%m-%d")

    is_today = (target_date_str == now_ist.strftime("%Y-%m-%d"))
    weekday_name = target_dt_ist.strftime("%A")  # Sunday..Saturday
    day_start_utc = target_dt_ist.astimezone(pytz.UTC)
    day_end_utc = (target_dt_ist + timedelta(days=1)).astimezone(pytz.UTC)

    own_client = None
    if db is None:
        own_client = MongoClient(MONGO_URI)
        db = own_client["HMS"]

    try:
        plans_col = db["hospital_patient_diet_plan"]
        orders_col = db["hospital_patientdietorder"]
        master_col = db["hospital_dietmaster"]
        adm_col = db["hospital_admission"]

        active_plans = list(plans_col.find({"is_active": True}))
        if not active_plans:
            return {"created": 0, "closed_discharged": 0, "date": target_date_str, "weekday": weekday_name}

        # Cache diet masters by upper name
        masters_by_name = {
            str(m.get("diet_name") or "").strip().upper(): m
            for m in master_col.find({"is_active": True})
        }

        # Verify active admissions in batch
        ip_list = [p.get("inpatient_number") for p in active_plans if p.get("inpatient_number")]
        adm_by_ip = {
            a.get("ipNumber"): a
            for a in adm_col.find(
                {"ipNumber": {"$in": ip_list}},
                {"ipNumber": 1, "is_admitted": 1, "is_discharged": 1, "is_cancelled": 1, "room_details": 1, "ward_name": 1}
            )
        }

        created_count = 0
        closed_count = 0

        for plan in active_plans:
            ip_no = plan.get("inpatient_number")
            adm = adm_by_ip.get(ip_no)
            if not adm or not adm.get("is_admitted") or adm.get("is_discharged") or adm.get("is_cancelled"):
                plans_col.update_one(
                    {"_id": plan["_id"]},
                    {"$set": {
                        "is_active": False,
                        "ended_at": timezone.now(),
                        "ended_by": "SYSTEM",
                        "end_reason": "Auto-closed (patient discharged/cancelled)",
                    }},
                )
                closed_count += 1
                continue

            # Resolve latest active room/ward from admission
            ward_name = plan.get("ward_name", "")
            room_no = plan.get("room_no", "")
            rd = adm.get("room_details") or []
            active_room = next((r for r in reversed(rd) if isinstance(r, dict) and r.get("is_roomActive")), None)
            if active_room:
                room_no = str(active_room.get("roomNo") or room_no)
                if active_room.get("bedNo"):
                    ward_name = str(active_room.get("roomNo") or ward_name)

            diet_key = str(plan.get("diet_type") or "").strip().upper()
            master_doc = masters_by_name.get(diet_key)
            sessions = _build_session_entries(master_doc, weekday_name)
            if not sessions:
                continue

            existing_sessions = {
                doc.get("meal_time")
                for doc in orders_col.find(
                    {
                        "inpatient_number": ip_no,
                        "order_date": {"$gte": day_start_utc, "$lt": day_end_utc},
                    },
                    {"meal_time": 1},
                )
            }

            now_utc = timezone.now()
            diet_price = to_float(master_doc.get("price", 0)) if master_doc else 0.0

            for sess_name, food_str, menu_items in sessions:
                if sess_name in existing_sessions:
                    continue
                sched_hr, sched_min = _session_schedule_hm(sess_name)
                if is_today and (now_ist.hour, now_ist.minute) < (sched_hr, sched_min):
                    continue
                sess_order_ts_utc = target_dt_ist.replace(
                    hour=sched_hr, minute=sched_min, second=0, microsecond=0
                ).astimezone(pytz.UTC)
                orders_col.insert_one({
                    "uhid": plan.get("uhid", ""),
                    "inpatient_number": ip_no,
                    "patient_name": plan.get("patient_name", ""),
                    "ward_name": ward_name,
                    "room_no": room_no,
                    "diet_type": plan.get("diet_type", ""),
                    "schedule_type": master_doc.get("schedule_type", "weekly") if master_doc else "weekly",
                    "food_items": food_str,
                    "menu_items": menu_items,
                    "special_diet_note": plan.get("special_diet_note", ""),
                    "meal_time": sess_name,
                    "extra_items": [],
                    "attender_count": int(plan.get("attender_count", 0) or 0),
                    "diet_price": Decimal128(str(diet_price)),
                    "extra_items_price": Decimal128("0"),
                    "total_price": Decimal128(str(diet_price)),
                    "special_instructions": plan.get("special_instructions", ""),
                    "status": "Ordered",
                    "is_auto_generated": True,
                    "plan_id": str(plan["_id"]),
                    "ordered_by": plan.get("started_by", "SYSTEM"),
                    "order_date": sess_order_ts_utc,
                    "branch_code": plan.get("branch_code", "SHB001"),
                    "hospital_code": plan.get("hospital_code", "SH001"),
                    "created_by": "SYSTEM_DIET_AUTO",
                    "created_date": now_utc,
                    "lastmodified_by": "SYSTEM_DIET_AUTO",
                    "lastmodified_date": now_utc,
                })
                created_count += 1

        return {"created": created_count, "closed_discharged": closed_count, "date": target_date_str, "weekday": weekday_name}
    finally:
        if own_client:
            own_client.close()


@csrf_exempt
@api_view(["POST"])
@permission_classes([HasRoleAndDataPermission])
def assign_patient_diet_plan(request):
    """Assign or change a patient's standing auto-recurring diet plan for their IP admission."""
    try:
        from datetime import timedelta
        data = request.data
        uhid = str(data.get("uhid") or "").strip()
        ip_number = str(data.get("inpatient_number") or data.get("ipNumber") or "").strip()
        patient_name = str(data.get("patient_name") or "").strip()
        ward_name = str(data.get("ward_name") or "").strip()
        room_no = str(data.get("room_no") or data.get("roomNo") or "").strip()
        diet_type = str(data.get("diet_type") or "").strip()
        special_diet_note = str(data.get("special_diet_note") or "").strip()
        special_instructions = str(data.get("special_instructions") or "").strip()
        attender_count = int(data.get("attender_count", 0) or 0)
        change_reason = str(data.get("change_reason") or "Initial diet assignment").strip()

        user_id = data.get("auth-user-id", "SYSTEM")
        branch_code = data.get("auth-branch-code", "SHB001")
        hospital_code = data.get("auth-hospital-code", "SH001")

        if not ip_number or not diet_type:
            return Response({"success": False, "error": "inpatient_number and diet_type are required."}, status=400)

        now_utc = timezone.now()
        now_ist = now_utc.astimezone(IST)
        today_ymd = now_ist.strftime("%Y-%m-%d")
        weekday_name = now_ist.strftime("%A")

        with MongoClient(MONGO_URI) as client:
            db = client["HMS"]
            plans_col = db["hospital_patient_diet_plan"]
            orders_col = db["hospital_patientdietorder"]
            master_col = db["hospital_dietmaster"]

            master_doc = master_col.find_one({"diet_name": {"$regex": f"^{diet_type}$", "$options": "i"}, "is_active": True})
            canonical_diet_name = master_doc.get("diet_name") if master_doc else diet_type
            sched_type = master_doc.get("schedule_type", "weekly") if master_doc else "weekly"

            # Close any existing active plan for this IP admission
            plans_col.update_many(
                {"inpatient_number": ip_number, "is_active": True},
                {"$set": {
                    "is_active": False,
                    "ended_at": now_utc,
                    "ended_by": user_id,
                    "end_reason": change_reason,
                }},
            )

            new_plan = {
                "uhid": uhid,
                "inpatient_number": ip_number,
                "patient_name": patient_name,
                "ward_name": ward_name,
                "room_no": room_no,
                "diet_type": canonical_diet_name,
                "schedule_type": sched_type,
                "special_diet_note": special_diet_note,
                "special_instructions": special_instructions,
                "attender_count": attender_count,
                "is_active": True,
                "started_at": now_utc,
                "started_by": user_id,
                "ended_at": None,
                "ended_by": None,
                "end_reason": None,
                "change_reason": change_reason,
                "branch_code": branch_code,
                "hospital_code": hospital_code,
            }
            ins = plans_col.insert_one(new_plan)

            # Remove today's still-"Ordered" auto-generated meals so they regenerate with the new diet
            day_start_utc = now_ist.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(pytz.UTC)
            day_end_utc = (now_ist.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).astimezone(pytz.UTC)
            orders_col.delete_many({
                "inpatient_number": ip_number,
                "order_date": {"$gte": day_start_utc, "$lt": day_end_utc},
                "status": "Ordered",
                "is_auto_generated": True,
            })

            sync_res = sync_daily_diet_orders_for_date(today_ymd, db=db)

        return Response({
            "success": True,
            "message": f"Standing diet '{canonical_diet_name}' assigned successfully.",
            "plan_id": str(ins.inserted_id),
            "diet_type": canonical_diet_name,
            "schedule_type": sched_type,
            "weekday": weekday_name,
            "sync": sync_res,
        })
    except Exception as e:
        import traceback
        return Response({"success": False, "error": str(e), "trace": traceback.format_exc()}, status=500)


@csrf_exempt
@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def get_patient_diet_plan(request):
    """Get active standing diet plan, today's menu preview, and change history for an IP admission."""
    try:
        ip_number = str(request.GET.get("ipNumber") or request.GET.get("inpatient_number") or "").strip()
        uhid = str(request.GET.get("uhid") or "").strip()
        if not ip_number and not uhid:
            return Response({"success": False, "error": "ipNumber or uhid is required."}, status=400)

        q = {"inpatient_number": ip_number} if ip_number else {"uhid": uhid}
        now_ist = timezone.now().astimezone(IST)
        weekday_name = now_ist.strftime("%A")

        with MongoClient(MONGO_URI) as client:
            db = client["HMS"]
            plans = list(db["hospital_patient_diet_plan"].find(q).sort("started_at", -1))
            active_plan = next((p for p in plans if p.get("is_active")), None)

            today_schedule = []
            if active_plan:
                master_doc = db["hospital_dietmaster"].find_one(
                    {"diet_name": {"$regex": f"^{active_plan.get('diet_type')}$", "$options": "i"}}
                )
                for sess_name, food_str, menu_items in _build_session_entries(master_doc, weekday_name):
                    today_schedule.append({
                        "session": sess_name,
                        "food_items": food_str,
                        "items": menu_items,
                    })

            def fmt_plan(p):
                if not p:
                    return None
                sa = p.get("started_at")
                ea = p.get("ended_at")
                if sa and sa.tzinfo is None:
                    sa = pytz.utc.localize(sa)
                if ea and ea.tzinfo is None:
                    ea = pytz.utc.localize(ea)
                return {
                    "plan_id": str(p.get("_id")),
                    "uhid": p.get("uhid"),
                    "inpatient_number": p.get("inpatient_number"),
                    "patient_name": p.get("patient_name"),
                    "ward_name": p.get("ward_name"),
                    "room_no": p.get("room_no"),
                    "diet_type": p.get("diet_type"),
                    "schedule_type": p.get("schedule_type", "weekly"),
                    "special_diet_note": p.get("special_diet_note", ""),
                    "special_instructions": p.get("special_instructions", ""),
                    "attender_count": p.get("attender_count", 0),
                    "is_active": bool(p.get("is_active")),
                    "started_at": sa.astimezone(IST).strftime("%d-%m-%Y %I:%M %p") if sa else "",
                    "started_by": p.get("started_by", ""),
                    "ended_at": ea.astimezone(IST).strftime("%d-%m-%Y %I:%M %p") if ea else "",
                    "ended_by": p.get("ended_by", ""),
                    "change_reason": p.get("change_reason", ""),
                    "end_reason": p.get("end_reason", ""),
                }

        return Response({
            "success": True,
            "weekday": weekday_name,
            "active_plan": fmt_plan(active_plan),
            "today_schedule": today_schedule,
            "history": [fmt_plan(p) for p in plans],
        })
    except Exception as e:
        import traceback
        return Response({"success": False, "error": str(e), "trace": traceback.format_exc()}, status=500)


@csrf_exempt
@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def get_active_diet_plans(request):
    """List all currently active standing diet plans across admitted patients."""
    try:
        with MongoClient(MONGO_URI) as client:
            db = client["HMS"]
            # Sync today so discharged admissions are auto-closed before listing
            today_ymd = timezone.now().astimezone(IST).strftime("%Y-%m-%d")
            sync_daily_diet_orders_for_date(today_ymd, db=db)

            plans = list(db["hospital_patient_diet_plan"].find({"is_active": True}).sort("started_at", -1))
            data = []
            for p in plans:
                sa = p.get("started_at")
                if sa and sa.tzinfo is None:
                    sa = pytz.utc.localize(sa)
                data.append({
                    "plan_id": str(p.get("_id")),
                    "uhid": p.get("uhid"),
                    "inpatient_number": p.get("inpatient_number"),
                    "patient_name": p.get("patient_name"),
                    "ward_name": p.get("ward_name"),
                    "room_no": p.get("room_no"),
                    "diet_type": p.get("diet_type"),
                    "schedule_type": p.get("schedule_type", "weekly"),
                    "special_diet_note": p.get("special_diet_note", ""),
                    "special_instructions": p.get("special_instructions", ""),
                    "attender_count": p.get("attender_count", 0),
                    "started_at": sa.astimezone(IST).strftime("%d-%m-%Y %I:%M %p") if sa else "",
                    "started_by": p.get("started_by", ""),
                })
        return Response({"success": True, "data": data})
    except Exception as e:
        return Response({"success": False, "error": str(e)}, status=500)


@csrf_exempt
@api_view(["POST"])
@permission_classes([HasRoleAndDataPermission])
def sync_daily_diet_orders(request):
    """Manually trigger auto-generation of daily diet orders for a given YYYY-MM-DD date (defaults to today)."""
    try:
        target_date = request.data.get("date")
        res = sync_daily_diet_orders_for_date(target_date)
        return Response({"success": True, **res})
    except Exception as e:
        return Response({"success": False, "error": str(e)}, status=500)


@csrf_exempt
@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def get_diet_preparation_summary(request):
    """Kitchen Diet Preparation summary: aggregates item-wise counts for a date & optional session/ward."""
    try:
        from datetime import datetime, timedelta
        from collections import defaultdict
        target_date = request.GET.get("date") or timezone.now().astimezone(IST).strftime("%Y-%m-%d")
        session_filter = str(request.GET.get("session") or "").strip()

        start_ist = IST.localize(datetime.strptime(target_date, "%Y-%m-%d"))
        end_ist = start_ist + timedelta(days=1)
        start_utc = start_ist.astimezone(pytz.UTC)
        end_utc = end_ist.astimezone(pytz.UTC)

        with MongoClient(MONGO_URI) as client:
            db = client["HMS"]
            today_ymd = timezone.now().astimezone(IST).strftime("%Y-%m-%d")
            if target_date == today_ymd:
                sync_daily_diet_orders_for_date(target_date, db=db)

            q = {
                "order_date": {"$gte": start_utc, "$lt": end_utc},
                "status": {"$ne": "Cancelled"},
            }
            if session_filter and session_filter != "ALL":
                q["meal_time"] = session_filter

            orders = list(db["hospital_patientdietorder"].find(q))

            item_totals = defaultdict(lambda: {"item": "", "qty": "", "label": "", "patient_count": 0, "sessions": set(), "diet_types": set()})
            diet_type_counts = defaultdict(int)

            for o in orders:
                dt = o.get("diet_type", "Unknown")
                sess = o.get("meal_time", "")
                diet_type_counts[dt] += 1

                menu_items = o.get("menu_items")
                if not menu_items:
                    raw_str = str(o.get("food_items") or "")
                    menu_items = [{"item": p.strip(), "qty": "", "label": p.strip()} for p in raw_str.split(",") if p.strip()]

                for mi in menu_items:
                    if not isinstance(mi, dict):
                        continue
                    lbl = str(mi.get("label") or mi.get("item") or "").strip()
                    if not lbl:
                        continue
                    key = f"{sess}||{lbl.upper()}"
                    entry = item_totals[key]
                    entry["item"] = mi.get("item") or lbl
                    entry["qty"] = mi.get("qty") or ""
                    entry["label"] = lbl
                    entry["session"] = sess
                    entry["patient_count"] += 1
                    entry["diet_types"].add(dt)

            summary_rows = []
            for entry in item_totals.values():
                summary_rows.append({
                    "session": entry.get("session", ""),
                    "item": entry["item"],
                    "qty": entry["qty"],
                    "label": entry["label"],
                    "patient_count": entry["patient_count"],
                    "diet_types": sorted(entry["diet_types"]),
                })
            summary_rows.sort(key=lambda r: (r["session"], -r["patient_count"], r["label"]))

        return Response({
            "success": True,
            "date": target_date,
            "weekday": start_ist.strftime("%A"),
            "total_orders": len(orders),
            "diet_type_counts": dict(diet_type_counts),
            "items": summary_rows,
        })
    except Exception as e:
        import traceback
        return Response({"success": False, "error": str(e), "trace": traceback.format_exc()}, status=500)


@csrf_exempt
@api_view(["POST"])
@permission_classes([HasRoleAndDataPermission])
def bulk_update_diet_status(request):
    """Bulk update Canteen Issue / Delivery status for multiple diet_ids."""
    try:
        diet_ids = request.data.get("diet_ids") or []
        new_status = str(request.data.get("status") or "").strip()
        modified_by = request.data.get("auth-user-id", "SYSTEM")

        valid_statuses = ["Ordered", "Received", "Delivered", "Cancelled"]
        if new_status not in valid_statuses:
            return Response({"success": False, "error": f"Invalid status. Choose from {valid_statuses}"}, status=400)

        oids = []
        for did in diet_ids:
            try:
                oids.append(ObjectId(did))
            except Exception:
                pass
        if not oids:
            return Response({"success": False, "error": "No valid diet_ids provided."}, status=400)

        with MongoClient(MONGO_URI) as client:
            db = client["HMS"]
            res = db["hospital_patientdietorder"].update_many(
                {"_id": {"$in": oids}},
                {"$set": {
                    "status": new_status,
                    "lastmodified_by": modified_by,
                    "lastmodified_date": timezone.now(),
                }},
            )
        return Response({"success": True, "modified_count": res.modified_count, "status": new_status})
    except Exception as e:
        return Response({"success": False, "error": str(e)}, status=500)


@csrf_exempt
@api_view(["POST"])
@permission_classes([HasRoleAndDataPermission])
def cancel_patient_diet_plan(request):
    """Stop/cancel a patient's active standing diet plan and cancel today's pending auto-generated orders."""
    try:
        from datetime import timedelta
        data = request.data
        ip_number = str(data.get("inpatient_number") or data.get("ipNumber") or "").strip()
        uhid = str(data.get("uhid") or "").strip()
        cancel_reason = str(data.get("cancel_reason") or "Stopped by Nursing Station").strip()
        modified_by = str(data.get("cancelled_by") or data.get("auth-user-id") or "SYSTEM").strip()

        if not ip_number and not uhid:
            return Response({"success": False, "error": "inpatient_number or uhid is required."}, status=400)

        now_utc = timezone.now()
        now_ist = now_utc.astimezone(IST)
        today_start_ist = now_ist.replace(hour=0, minute=0, second=0, microsecond=0)
        day_start_utc = today_start_ist.astimezone(pytz.UTC)
        day_end_utc = (today_start_ist + timedelta(days=1)).astimezone(pytz.UTC)

        plan_query = {"is_active": True}
        order_query = {
            "is_auto_generated": True,
            "status": "Ordered",
            "order_date": {"$gte": day_start_utc, "$lt": day_end_utc},
        }
        if ip_number:
            plan_query["inpatient_number"] = ip_number
            order_query["inpatient_number"] = ip_number
        else:
            plan_query["uhid"] = uhid
            order_query["uhid"] = uhid

        with MongoClient(MONGO_URI) as client:
            db = client["HMS"]
            closed_res = db["hospital_patient_diet_plan"].update_many(
                plan_query,
                {"$set": {
                    "is_active": False,
                    "ended_at": now_utc,
                    "end_reason": cancel_reason,
                    "lastmodified_by": modified_by,
                    "lastmodified_date": now_utc,
                }},
            )
            cancel_res = db["hospital_patientdietorder"].update_many(
                order_query,
                {"$set": {
                    "status": "Cancelled",
                    "cancel_reason": cancel_reason,
                    "lastmodified_by": modified_by,
                    "lastmodified_date": now_utc,
                }},
            )

        return Response({
            "success": True,
            "closed_plans": closed_res.modified_count,
            "cancelled_orders": cancel_res.modified_count,
        })
    except Exception as e:
        return Response({"success": False, "error": str(e)}, status=500)
