from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework import status
from pymongo import MongoClient
from django.views.decorators.http import require_http_methods
from django.http import JsonResponse
from pyauth.auth import HasRoleAndDataPermission
from datetime import datetime
from bson import ObjectId
import os
import re
import json
import logging

logger = logging.getLogger(__name__)


def get_hms_db():
    client = MongoClient(os.getenv('GLOBAL_DB_HOST'))
    return client, client['HMS']


# ── Helper: serialize ObjectId ────────────────────────────────────────────────
def serialize_doc(doc):
    if doc and '_id' in doc:
        doc['_id'] = str(doc['_id'])
    return doc
def _build_item_name_map(db, bill_type_nos):
    """
    Returns { (billTypeNo, item_id): itemName } for all relevant bill types.
    """
    if not bill_type_nos:
        return {}

    collection = db['hospital_investigationprice']
    name_map = {}

    for doc in collection.find(
        {"billTypeNo": {"$in": list(bill_type_nos)}},
        {"billTypeNo": 1, "Items": 1, "_id": 0}
    ):
        bill_type_no = doc.get("billTypeNo", "")
        for item in doc.get("Items", []):
            if not isinstance(item, dict):
                continue
            raw_id = item.get("extraKeys", {}).get("item_id") or item.get("item_id")
            try:
                iid = int(raw_id) if raw_id not in (None, '') else None
            except (ValueError, TypeError):
                iid = None

            if iid is not None:
                name_map[(bill_type_no, iid)] = item.get("itemName", "")

    return name_map

# ════════════════════════════════════════════════════════════════════════════
#  GET  /packages/               → list all active packages
#  POST /packages/create/        → create a new package
# ════════════════════════════════════════════════════════════════════════════
@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def get_packages(request):
    client = None
    try:
        client, db = get_hms_db()
        collection = db['hospital_package']

        query = {"is_active": True}

        outlet = request.query_params.get('outlet', '').strip()
        search = request.query_params.get('search', '').strip()

        def _matching_outlet_codes(term):
            pat = re.escape(term)
            return [
                o["outlet_code"]
                for o in db["hospital_outlets"].find(
                    {
                        "$or": [
                            {"outlet_name": {"$regex": pat, "$options": "i"}},
                            {"outlet_code": {"$regex": pat, "$options": "i"}},
                        ]
                    },
                    {"outlet_code": 1, "_id": 0},
                )
                if o.get("outlet_code")
            ]

        and_conditions = []
        if outlet:
            outlet_pat = re.escape(outlet)
            matched_codes = _matching_outlet_codes(outlet)
            outlet_or = [
                {'outlet_code': {'$regex': outlet_pat, '$options': 'i'}},
                {'outlet': {'$regex': outlet_pat, '$options': 'i'}},
            ]
            if matched_codes:
                outlet_or.append({'outlet_code': {'$in': matched_codes}})
            and_conditions.append({'$or': outlet_or})

        if search:
            search_pat = re.escape(search)
            matched_codes = _matching_outlet_codes(search)
            search_or = [
                {'packageName': {'$regex': search_pat, '$options': 'i'}},
                {'outlet_code': {'$regex': search_pat, '$options': 'i'}},
                {'outlet': {'$regex': search_pat, '$options': 'i'}},
            ]
            if matched_codes:
                search_or.append({'outlet_code': {'$in': matched_codes}})
            and_conditions.append({'$or': search_or})

        if len(and_conditions) == 1:
            query.update(and_conditions[0])
        elif len(and_conditions) > 1:
            query['$and'] = and_conditions

        packages = [serialize_doc(p) for p in collection.find(query, {
            "_id": 1, "packageNo": 1, "packageName": 1,
            "outlet_code": 1, "totalPrice": 1, "is_active": 1,
            "items": 1, "created_date": 1, "lastmodified_date": 1
        })]

        # ── Resolve outlet_name ──────────────────────────────────────────
        outlet_codes = {p.get("outlet_code") for p in packages if p.get("outlet_code")}
        outlet_map = {}
        if outlet_codes:
            outlet_map = {
                o["outlet_code"]: o.get("outlet_name", "")
                for o in db["hospital_outlets"].find(
                    {"outlet_code": {"$in": list(outlet_codes)}},
                    {"outlet_code": 1, "outlet_name": 1, "_id": 0}
                )
            }

        # ── Collect billTypeNos that have item_id ────────────────────────
        bill_type_nos = set()
        for pkg in packages:
            for item in pkg.get("items", []):
                if "item_id" in item and item.get("billTypeNo"):
                    bill_type_nos.add(item["billTypeNo"])

        item_name_map = _build_item_name_map(db, bill_type_nos)

        # ── Inject outlet_name + resolved itemName ───────────────────────
        # ── Inject outlet_name + resolved itemName ───────────────────────
        for pkg in packages:
            pkg["outlet_name"] = outlet_map.get(pkg.get("outlet_code"), "")
            for item in pkg.get("items", []):
                item_id = item.get("item_id")
                if item_id is not None:                                        # ← guard against null value
                    try:
                        key = (item.get("billTypeNo", ""), int(item_id))
                        item["itemName"] = item_name_map.get(key, item.get("itemName", ""))
                    except (ValueError, TypeError):
                        pass                                                   # skip if item_id is invalid

        return Response(packages, status=status.HTTP_200_OK)

    except Exception as e:
        logger.exception("get_packages failed")
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    finally:
        if client:
            client.close()



@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
def create_package(request):
    """
    Create a new package.
    Payload mirrors the JSON schema:
        packageName, items, department, department_code, totalPrice, is_active
    Auto-generates packageNo (max existing + 1).
    """
    client = None
    try:
        client, db = get_hms_db()
        collection = db['hospital_package']
        branch_code = request.data.get('auth-branch-code', 'system')
        hospital_code = request.data.get('auth-hospital-code', 'system')

        data = request.data.copy() if hasattr(request.data, 'copy') else dict(request.data)
        created_by = data.pop('auth-user-id', 'system')

        # Strip all auth-* keys
        data = {k: v for k, v in data.items() if not k.startswith('auth-')}

        # Validate required fields
        errors = {}
        if not data.get('packageName', '').strip():
            errors['packageName'] = 'Package name is required.'
        if not data.get('items') or not isinstance(data.get('items'), list) or len(data['items']) == 0:
            errors['items'] = 'At least one item is required.'
        if errors:
            return Response(errors, status=status.HTTP_400_BAD_REQUEST)

        # Auto-increment packageNo
        last = collection.find_one({}, sort=[("packageNo", -1)])
        next_no = (last['packageNo'] + 1) if last and last.get('packageNo') else 1

        # Sanitize items
        sanitized_items = _sanitize_items(data.get('items', []))

        doc = {
            "packageNo":       next_no,
            "packageName":     data.get('packageName', '').strip(),
            "items":           sanitized_items,
            "outlet_code": data.get('outlet_code', '').strip(),
            "totalPrice":      str(data.get('totalPrice', '0.00')),
            "is_active":       bool(data.get('is_active', True)),
            "created_by":      created_by,
            "created_date":    datetime.utcnow(),
            "hospital_code": hospital_code,
            "branch_code": branch_code,
        }

        result = collection.insert_one(doc)

        return Response(
            {"message": "Package created successfully", "packageNo": next_no, "_id": str(result.inserted_id)},
            status=status.HTTP_201_CREATED
        )

    except Exception as e:
        logger.exception("create_package failed")
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    finally:
        if client:
            client.close()


# ════════════════════════════════════════════════════════════════════════════
#  GET    /packages/<packageNo>/   → retrieve single package
#  PATCH  /packages/<packageNo>/   → update package
#  PATCH  /packages/<packageNo>/delete/  → soft delete
# ════════════════════════════════════════════════════════════════════════════

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def get_package(request, package_no):
    client = None
    try:
        client, db = get_hms_db()
        doc = db['hospital_package'].find_one(
            {"packageNo": int(package_no), "is_active": True}
        )
        if not doc:
            return Response({"error": "Package not found"}, status=status.HTTP_404_NOT_FOUND)

        doc = serialize_doc(doc)

        # ── Resolve outlet_name ──────────────────────────────────────────
        outlet_code = doc.get("outlet_code")
        if outlet_code:
            outlet_doc = db["hospital_outlets"].find_one(
                {"outlet_code": outlet_code},
                {"outlet_name": 1, "_id": 0}
            )
            doc["outlet_name"] = outlet_doc.get("outlet_name", "") if outlet_doc else ""
        else:
            doc["outlet_name"] = ""

        # ── Collect billTypeNos that have item_id ────────────────────────
        bill_type_nos = {
            item["billTypeNo"]
            for item in doc.get("items", [])
            if "item_id" in item and item.get("billTypeNo")
        }

        item_name_map = _build_item_name_map(db, bill_type_nos)

        # ── Resolve itemName for investigation items ──────────────────────
        for item in doc.get("items", []):
            item_id = item.get("item_id")
            if item_id is not None:                                            # ← guard against null value
                try:
                    key = (item.get("billTypeNo", ""), int(item_id))
                    item["itemName"] = item_name_map.get(key, item.get("itemName", ""))
                except (ValueError, TypeError):
                    pass

        return Response(doc, status=status.HTTP_200_OK)

    except Exception as e:
        logger.exception("get_package failed")
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    finally:
        if client:
            client.close()

@api_view(['PATCH'])
@permission_classes([HasRoleAndDataPermission])
def update_package(request, package_no):
    """
    Update an existing package by packageNo.
    Partial update — only provided fields are changed.
    """
    client = None
    try:
        client, db = get_hms_db()
        collection = db['hospital_package']

        data = request.data.copy() if hasattr(request.data, 'copy') else dict(request.data)
        modified_by = data.pop('auth-user-id', 'system')

        # Strip immutable / auth keys
        exclude = {'_id', 'packageNo', 'created_by', 'created_date','outlet',
                   *[k for k in data.keys() if k.startswith('auth-')]}
        data = {k: v for k, v in data.items() if k not in exclude}

        # Validate items if provided
        if 'items' in data:
            if not isinstance(data['items'], list) or len(data['items']) == 0:
                return Response({"items": "At least one item is required."}, status=status.HTTP_400_BAD_REQUEST)
            data['items'] = _sanitize_items(data['items'])

        if 'totalPrice' in data:
            data['totalPrice'] = str(data['totalPrice'])

        if 'packageName' in data and not str(data['packageName']).strip():
            return Response({"packageName": "Package name cannot be blank."}, status=status.HTTP_400_BAD_REQUEST)

        data['lastmodified_by']   = modified_by
        data['lastmodified_date'] = datetime.utcnow()

        result = collection.update_one(
            {"packageNo": int(package_no), "is_active": True},
            {"$set": data}
        )

        if result.matched_count == 0:
            return Response({"error": "Package not found or already deleted"}, status=status.HTTP_404_NOT_FOUND)

        return Response({"message": "Package updated successfully"}, status=status.HTTP_200_OK)

    except Exception as e:
        logger.exception("update_package failed")
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    finally:
        if client:
            client.close()


@api_view(['PATCH'])
@permission_classes([HasRoleAndDataPermission])
def delete_package(request, package_no):
    """Soft-delete a package (sets is_active=False)."""
    client = None
    try:
        client, db = get_hms_db()
        collection = db['hospital_package']

        deleted_by = request.data.get('auth-user-id', 'system')

        result = collection.update_one(
            {"packageNo": int(package_no), "is_active": True},
            {"$set": {
                "is_active":    False,
                "deleted_by":   deleted_by,
                "deleted_date": datetime.utcnow(),
            }}
        )

        if result.matched_count == 0:
            return Response({"error": "Package not found or already deleted"}, status=status.HTTP_404_NOT_FOUND)

        return Response({"message": "Package deleted successfully"}, status=status.HTTP_200_OK)

    except Exception as e:
        logger.exception("delete_package failed")
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    finally:
        if client:
            client.close()


# ════════════════════════════════════════════════════════════════════════════
#  Helper
# ════════════════════════════════════════════════════════════════════════════

def _sanitize_items(raw_items):
    clean = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue

        raw_test_id = item.get('test_id')
        try:
            test_id = int(raw_test_id) if raw_test_id not in (None, '', 'null') else None
        except (ValueError, TypeError):
            test_id = None

        raw_item_id = item.get('item_id')
        try:
            item_id = int(raw_item_id) if raw_item_id not in (None, '', 'null') else None
        except (ValueError, TypeError):
            item_id = None

        row = {
            "itemName":   str(item.get('itemName', '')).strip(),
            "price":      str(item.get('price', '0')),
            "quantity":   int(item.get('quantity', 1)),
            "billTypeNo": str(item.get('billTypeNo', '')).strip(),
        }

        # Only store test_id / item_id if they have a real value
        if test_id is not None:
            row["test_id"] = test_id
        if item_id is not None:
            row["item_id"] = item_id

        clean.append(row)
    return clean

@api_view(['GET'])
def get_bill_types(request):
    """
    Return all active bill types from hospital_investigationprice.
    GET /investigation-prices/
    """
    client = None
    try:
        client, db = get_hms_db()
        collection = db['hospital_investigationprice']

        bill_types = []
        for doc in collection.find({"is_active": True}, {
            "_id": 0,
            "BillType": 1,
            "billTypeNo": 1,
            "Items": 1,
        }):
            bill_types.append({
                "billTypeNo": doc.get("billTypeNo", ""),
                "BillType":   doc.get("BillType", ""),
                "Items": [
                    {
                        "itemName":  item.get("itemName", ""),
                        # test_id may be stored as a key like "9", "39" etc.
                        # We'll pass all numeric keys as potential prices/test ids
                        "extraKeys": {k: v for k, v in item.items() if k != "itemName"},
                    }
                    for item in doc.get("Items", [])
                    if isinstance(item, dict)
                ],
            })

        return Response({"billTypes": bill_types}, status=status.HTTP_200_OK)

    except Exception as e:
        logger.exception("get_bill_types failed")
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    finally:
        if client:
            client.close()

@api_view(['GET'])
def get_lab_items(request):
    
    client = None
    try:
        client = MongoClient(os.getenv('GLOBAL_DB_HOST'))
        db = client['Diagnostics']
        collection = db['core_testdetails']

        items = []
        for test in collection.find(
            {"is_active": True},
            {"test_id": 1, "test_name": 1, "SH_Rate": 1, "_id": 0}
        ):
            price = test.get('SH_Rate')
            if price is None or str(price).strip().lower() in ('none', ''):
                price = "0"
            items.append({
                "itemName": test.get('test_name', ''),
                "price":    str(price),
                "test_id":  test.get('test_id', ''),
            })

        return Response({"items": items}, status=status.HTTP_200_OK)

    except Exception as e:
        logger.exception("get_lab_items failed")
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    finally:
        if client:
            client.close()

@api_view(['GET'])
def get_outlets(request):
   
    client = None
    try:
        client = MongoClient(os.getenv('GLOBAL_DB_HOST'))
        db = client['HMS']
        collection = db['hospital_outlets']

        outlets = []
        for doc in collection.find(
            {"is_active": True},
            {"_id": 0, "outlet_code": 1, "outlet_name": 1}
        ):
            outlets.append({
                "outlet_code": doc.get("outlet_code", ""),
                "outlet_name": doc.get("outlet_name", ""),
            })

        return Response({"outlets": outlets}, status=status.HTTP_200_OK)

    except Exception as e:
        logger.exception("get_outlets failed")
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    finally:
        if client:
            client.close()