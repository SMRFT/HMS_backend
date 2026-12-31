from django.shortcuts import render
from rest_framework.response import Response
from django.http import JsonResponse
from rest_framework import status
from pymongo import MongoClient
from django.utils.timezone import now
from rest_framework.parsers import MultiPartParser, FormParser
from bson import Decimal128, ObjectId
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from django.utils import timezone
import re
import logging
import json
import os
import ast
from collections import OrderedDict
from typing import Any
from rest_framework.decorators import api_view, permission_classes,parser_classes
from rest_framework.permissions import AllowAny
from django.views.decorators.csrf import csrf_exempt

# Auth/permissions
from pyauth.auth import HasRoleAndDataPermission

# Logger setup
logger = logging.getLogger(__name__)


from .mongo_utils import get_hms_db, paginate_queryset, paginate_mongo_query, clean_doc, clean_docs, ensure_inventory_indexes, apply_date_filter
from pymongo import ASCENDING, DESCENDING
from django.db.models import Q

#VENDOR VIEWS
from ..models import Vendor, GRN, PharmacyStock, StockTransfer, PharmacyBilling, SalesReturn, PurchaseReturn, PharmacyItem
from ..serializers import VendorSerializer

@api_view(["GET", "POST", "PUT", "DELETE"])
@permission_classes([HasRoleAndDataPermission])
def vendor_view(request, pk=None):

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
                vendor = Vendor.objects.get(
                    vendor_id=pk,
                    hospital_code=hospital_code,
                    branch_code=branch_code
                )

                if not vendor.is_active:
                    return Response({"error": "Vendor not found"}, status=404)

            except Vendor.DoesNotExist:
                return Response({"error": "Vendor not found"}, status=404)

            data = VendorSerializer(vendor).data
            if data.get("name"):
                data["name"] = str(data["name"]).upper()
            return Response(data)

        # list with high-performance MongoDB index pagination
        filter_q = {"is_active": True}
        if hospital_code and hospital_code != "system":
            filter_q["hospital_code"] = hospital_code
        if branch_code and branch_code != "system":
            filter_q["branch_code"] = branch_code

        search = str(request.GET.get("search", "") or request.GET.get("q", "")).strip()
        if search:
            regex_q = {"$regex": re.escape(search), "$options": "i"}
            filter_q["$or"] = [
                {"name": regex_q},
                {"vendor_type": regex_q},
                {"city": regex_q},
                {"state": regex_q},
                {"gstin": regex_q},
                {"phone": regex_q},
                {"contact_person": regex_q},
                {"vendor_id": regex_q},
            ]

        vendor_type = str(request.GET.get("vendor_type", "")).strip()
        if vendor_type:
            filter_q["vendor_type"] = vendor_type

        filter_q = apply_date_filter(filter_q, request, "created_date")

        def _enrich_vendors(docs):
            for d in docs:
                if d.get("name"):
                    d["name"] = str(d["name"]).upper()
                if d.get("vendor_name"):
                    d["vendor_name"] = str(d["vendor_name"]).upper()
            docs.sort(key=lambda x: str(x.get("name") or "").upper())
            return docs

        return Response(paginate_mongo_query(
            "hospital_vendor",
            filter_q,
            sort=[("name", ASCENDING)],
            enrich_fn=_enrich_vendors,
            request=request
        ))

    # ── POST ─────────────────────────────────────────────
    if request.method == "POST":

        data = request.data.copy()
        data["hospital_code"] = hospital_code
        data["branch_code"] = branch_code

        serializer = VendorSerializer(data=data)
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
            return Response({"error": "Vendor ID required"}, status=400)

        try:
            vendor = Vendor.objects.get(
                vendor_id=pk,
                hospital_code=hospital_code,
                branch_code=branch_code
            )

            if not vendor.is_active:
                return Response({"error": "Vendor not found"}, status=404)

        except Vendor.DoesNotExist:
            return Response({"error": "Vendor not found"}, status=404)

        serializer = VendorSerializer(vendor, data=request.data, partial=True)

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
            return Response({"error": "Vendor ID required"}, status=400)

        try:
            vendor = Vendor.objects.get(
                vendor_id=pk,
                hospital_code=hospital_code,
                branch_code=branch_code
            )

            if not vendor.is_active:
                return Response({"error": "Vendor not found"}, status=404)

        except Vendor.DoesNotExist:
            return Response({"error": "Vendor not found"}, status=404)

        vendor.is_active = False
        vendor.lastmodified_by = employee_id
        vendor.lastmodified_date = timezone.now()
        vendor.save()

        return Response({"message": "Deleted successfully"}, status=200)

    
# CHEMICAL COMPOSITION VIEWS
from ..models import ChemicalComposition
from ..serializers import ChemicalCompositionSerializer

@api_view(["GET", "POST", "PUT", "DELETE"])
@permission_classes([HasRoleAndDataPermission])
def chemical_composition_view(request, pk=None):

    employee_id = (
        request.data.get('auth-user-id') or
        request.headers.get('auth-user-id') or
        "system"
    )

    hospital_code = (
        request.data.get("auth-hospital-code") or
        request.headers.get("auth-hospital-code") or
        None
    )

    branch_code = (
        request.data.get("auth-branch-code") or
        request.headers.get("Branch-Code") or
        None
    )

    # ─────────────── GET ───────────────
    if request.method == "GET":
        try:
            if pk:
                comp = ChemicalComposition.objects.get(composition_id=pk)
                if not comp.is_active:
                    return Response({"error": "Composition not found"}, status=404)
                data = ChemicalCompositionSerializer(comp).data
                if data.get("composition_name"):
                    data["composition_name"] = str(data["composition_name"]).upper()
                return Response(data)

            filter_q = {"is_active": True}
            if hospital_code and hospital_code != "system":
                filter_q["hospital_code"] = hospital_code
            if branch_code and branch_code != "system":
                filter_q["branch_code"] = branch_code

            search = str(request.GET.get("search", "") or request.GET.get("q", "")).strip()
            if search:
                filter_q["composition_name"] = {"$regex": re.escape(search), "$options": "i"}

            filter_q = apply_date_filter(filter_q, request, "created_date")

            def _enrich_compositions(docs):
                for d in docs:
                    if d.get("composition_name"):
                        d["composition_name"] = str(d["composition_name"]).upper()
                docs.sort(key=lambda x: str(x.get("composition_name") or "").upper())
                return docs

            return Response(paginate_mongo_query(
                "hospital_chemicalcomposition",
                filter_q,
                sort=[("composition_name", ASCENDING)],
                enrich_fn=_enrich_compositions,
                request=request
            ))

        except Exception as e:
            return Response({"error": str(e)}, status=500)

    # ─────────────── POST ───────────────
    if request.method == "POST":
        data = request.data.copy()
        data["hospital_code"] = hospital_code
        data["branch_code"] = branch_code

        serializer = ChemicalCompositionSerializer(data=data)
        if serializer.is_valid():
            serializer.save(
                created_by=employee_id,
                created_date=timezone.now(),
                is_active=True
            )
            return Response(serializer.data, status=201)
        return Response(serializer.errors, status=400)

    # ─────────────── PUT ───────────────
    if request.method == "PUT":
        if not pk:
            return Response({"error": "Composition ID required"}, status=400)
        try:
            comp = ChemicalComposition.objects.get(composition_id=pk)
            if (
                not comp.is_active or
                getattr(comp, "hospital_code", None) != hospital_code or
                getattr(comp, "branch_code", None) != branch_code
            ):
                return Response({"error": "Composition not found"}, status=404)

            serializer = ChemicalCompositionSerializer(comp, data=request.data, partial=True)
            if serializer.is_valid():
                serializer.save(
                    lastmodified_by=employee_id,
                    lastmodified_date=timezone.now()
                )
                return Response(serializer.data)
            return Response(serializer.errors, status=400)
        except ChemicalComposition.DoesNotExist:
            return Response({"error": "Composition not found"}, status=404)

    # ─────────────── DELETE ───────────────
    if request.method == "DELETE":
        if not pk:
            return Response({"error": "Composition ID required"}, status=400)
        try:
            comp = ChemicalComposition.objects.get(composition_id=pk)
            if (
                not comp.is_active or
                getattr(comp, "hospital_code", None) != hospital_code or
                getattr(comp, "branch_code", None) != branch_code
            ):
                return Response({"error": "Composition not found"}, status=404)

            comp.is_active = False
            comp.lastmodified_by = employee_id
            comp.lastmodified_date = timezone.now()
            comp.save()
            return Response({"message": "Deleted successfully"}, status=200)
        except ChemicalComposition.DoesNotExist:
            return Response({"error": "Composition not found"}, status=404)


#PHARMACY CATEGORY VIEWS
from ..models import PharmacyCategory
from ..serializers import PharmacyCategorySerializer

@api_view(["GET", "POST", "PUT", "DELETE"])
@permission_classes([HasRoleAndDataPermission])
def pharmacycategory_view(request, pk=None):

    employee_id = (
        request.data.get('auth-user-id') or
        request.headers.get('auth-user-id') or
        "system"
    )

    hospital_code = (
        request.data.get("auth-hospital-code") or
        request.headers.get("auth-hospital-code") or
        None
    )

    branch_code = (
        request.data.get("auth-branch-code") or
        request.headers.get("Branch-Code") or
        None
    )

    # ───────────────── GET ─────────────────
    if request.method == "GET":
        try:
            if pk:
                category = PharmacyCategory.objects.get(category_id=pk)
                if not category.is_active:
                    return Response({"error": "Category not found"}, status=404)
                data = PharmacyCategorySerializer(category).data
                if data.get("category_name"):
                    data["category_name"] = str(data["category_name"]).upper()
                return Response(data)

            filter_q = {"is_active": True}
            if hospital_code and hospital_code != "system":
                filter_q["hospital_code"] = hospital_code
            if branch_code and branch_code != "system":
                filter_q["branch_code"] = branch_code

            search = str(request.GET.get("search", "") or request.GET.get("q", "")).strip()
            if search:
                filter_q["category_name"] = {"$regex": re.escape(search), "$options": "i"}

            filter_q = apply_date_filter(filter_q, request, "created_date")

            def _enrich_categories(docs):
                for d in docs:
                    if d.get("category_name"):
                        d["category_name"] = str(d["category_name"]).upper()
                docs.sort(key=lambda x: str(x.get("category_name") or "").upper())
                return docs

            return Response(paginate_mongo_query(
                "hospital_pharmacycategory",
                filter_q,
                sort=[("category_name", ASCENDING)],
                enrich_fn=_enrich_categories,
                request=request
            ))

        except Exception as e:
            return Response({"error": str(e)}, status=500)

    # ───────────────── POST ─────────────────
    if request.method == "POST":
        data = request.data.copy()
        data["hospital_code"] = hospital_code
        data["branch_code"] = branch_code

        serializer = PharmacyCategorySerializer(data=data)
        if serializer.is_valid():
            serializer.save(
                created_by=employee_id,
                created_date=timezone.now(),
                is_active=True
            )
            return Response(serializer.data, status=201)
        return Response(serializer.errors, status=400)

    # ───────────────── PUT ─────────────────
    if request.method == "PUT":
        if not pk:
            return Response({"error": "Category ID required"}, status=400)
        try:
            category = PharmacyCategory.objects.get(category_id=pk)
            if (
                not category.is_active or
                getattr(category, "hospital_code", None) != hospital_code or
                getattr(category, "branch_code", None) != branch_code
            ):
                return Response({"error": "Category not found"}, status=404)

            serializer = PharmacyCategorySerializer(category, data=request.data, partial=True)
            if serializer.is_valid():
                serializer.save(
                    lastmodified_by=employee_id,
                    lastmodified_date=timezone.now()
                )
                return Response(serializer.data)
            return Response(serializer.errors, status=400)
        except PharmacyCategory.DoesNotExist:
            return Response({"error": "Category not found"}, status=404)

    # ───────────────── DELETE ─────────────────
    if request.method == "DELETE":
        if not pk:
            return Response({"error": "Category ID required"}, status=400)
        try:
            category = PharmacyCategory.objects.get(category_id=pk)
            if (
                not category.is_active or
                getattr(category, "hospital_code", None) != hospital_code or
                getattr(category, "branch_code", None) != branch_code
            ):
                return Response({"error": "Category not found"}, status=404)

            category.is_active = False
            category.lastmodified_by = employee_id
            category.lastmodified_date = timezone.now()
            category.save()
            return Response({"message": "Deleted successfully"}, status=200)
        except PharmacyCategory.DoesNotExist:
            return Response({"error": "Category not found"}, status=404)


#PHARMACY ITEM VIEWS
from ..models import PharmacyItem
from ..serializers import PharmacyItemSerializer

@api_view(["GET", "POST", "PUT", "DELETE"])
@permission_classes([HasRoleAndDataPermission])
def pharmacy_item_view(request, pk=None):

    employee_id = (
        request.data.get('auth-user-id') or
        request.headers.get('auth-user-id') or
        "system"
    )

    hospital_code = (
        request.data.get("auth-hospital-code") or
        request.headers.get("auth-hospital-code") or
        None
    )

    branch_code = (
        request.data.get("auth-branch-code") or
        request.headers.get("Branch-Code") or
        None
    )

    # ─────────────── GET ───────────────
    if request.method == "GET":
        try:
            if pk:
                item = PharmacyItem.objects.get(item_id=pk)
                if not item.is_active:
                    return Response({"error": "Item not found"}, status=404)
                data = PharmacyItemSerializer(item).data
                if data.get("item_name"):
                    data["item_name"] = str(data["item_name"]).upper()
                if data.get("brand_name"):
                    data["brand_name"] = str(data["brand_name"]).upper()
                return Response(data)

            filter_q = {"is_active": True}
            if hospital_code and hospital_code != "system":
                filter_q["hospital_code"] = hospital_code
            if branch_code and branch_code != "system":
                filter_q["branch_code"] = branch_code

            search = str(request.GET.get("search", "") or request.GET.get("q", "")).strip()
            if search:
                clean_s = re.escape(search)
                contains_reg = {"$regex": clean_s, "$options": "i"}
                _, db = get_hms_db()

                # Look up matching categories in hospital_pharmacycategory by name
                matched_cats = list(db["hospital_pharmacycategory"].find(
                    {"category_name": contains_reg},
                    {"category_id": 1, "category_name": 1}
                ).limit(20))
                cat_ids_for_search = []
                for mc in matched_cats:
                    cid = mc.get("category_id")
                    if cid is not None:
                        cat_ids_for_search.append(str(cid).strip())
                        if str(cid).strip().isdigit():
                            cat_ids_for_search.append(int(str(cid).strip()))
                    if mc.get("category_name"):
                        cat_ids_for_search.append(mc.get("category_name"))

                or_clauses = [
                    {"item_name": contains_reg},
                    {"item_code": contains_reg},
                    {"brand_name": contains_reg},
                    {"hsn": contains_reg}
                ]
                if cat_ids_for_search:
                    or_clauses.append({"category": {"$in": list(set(cat_ids_for_search))}})

                filter_q["$or"] = or_clauses

            category_param = str(request.GET.get("category", "")).strip()
            if category_param:
                cat_match_values = [category_param]
                if category_param.isdigit():
                    cat_match_values.append(int(category_param))
                _, db = get_hms_db()
                matched_cats = list(db["hospital_pharmacycategory"].find({
                    "$or": [
                        {"category_id": int(category_param) if category_param.isdigit() else category_param},
                        {"category_id": category_param},
                        {"category_name": {"$regex": f"^{re.escape(category_param)}$", "$options": "i"}}
                    ]
                }))
                for mc in matched_cats:
                    cid = mc.get("category_id")
                    cname = mc.get("category_name")
                    if cid is not None:
                        cat_match_values.append(str(cid).strip())
                        if str(cid).strip().isdigit():
                            cat_match_values.append(int(str(cid).strip()))
                    if cname:
                        cat_match_values.append(cname)
                filter_q["category"] = {"$in": list(set(cat_match_values))}

            comp_param = str(request.GET.get("chemical_composition", "")).strip()
            if comp_param:
                comp_match_values = [comp_param]
                if comp_param.isdigit():
                    comp_match_values.append(int(comp_param))
                _, db = get_hms_db()
                matched_comps = list(db["hospital_chemicalcomposition"].find({
                    "$or": [
                        {"composition_id": int(comp_param) if comp_param.isdigit() else comp_param},
                        {"composition_id": comp_param},
                        {"composition_name": {"$regex": f"^{re.escape(comp_param)}$", "$options": "i"}}
                    ]
                }))
                for mcp in matched_comps:
                    cpid = mcp.get("composition_id")
                    cpname = mcp.get("composition_name")
                    if cpid is not None:
                        comp_match_values.append(str(cpid).strip())
                        if str(cpid).strip().isdigit():
                            comp_match_values.append(int(str(cpid).strip()))
                    if cpname:
                        comp_match_values.append(cpname)
                filter_q["chemical_composition"] = {"$in": list(set(comp_match_values))}

            def _enrich_pharmacy_items(docs):
                if not docs:
                    return docs
                client, db = get_hms_db()

                # Preload all 47 categories and 1587 compositions into memory maps for O(1) instant lookup
                try:
                    cat_docs = list(db["hospital_pharmacycategory"].find({}, {"category_id": 1, "category_name": 1}))
                except Exception:
                    cat_docs = []
                try:
                    comp_docs = list(db["hospital_chemicalcomposition"].find({}, {"composition_id": 1, "composition_name": 1}))
                except Exception:
                    comp_docs = []

                cat_map = {}
                for c in cat_docs:
                    cid = str(c.get("category_id", "")).strip()
                    cname = c.get("category_name", "")
                    if cid:
                        cat_map[cid] = cname
                    if cname:
                        cat_map[cname.lower()] = cname

                comp_map = {}
                for c in comp_docs:
                    cid = str(c.get("composition_id", "")).strip()
                    cname = c.get("composition_name", "")
                    if cid:
                        comp_map[cid] = cname
                    if cname:
                        comp_map[cname.lower()] = cname

                for it in docs:
                    if it.get("item_name"):
                        it["item_name"] = str(it["item_name"]).upper()
                    if it.get("item_last_name"):
                        it["item_last_name"] = str(it["item_last_name"]).upper()
                    if it.get("brand_name"):
                        it["brand_name"] = str(it["brand_name"]).upper()

                    c_val = str(it.get("category") or "").strip()
                    raw_cat = cat_map.get(c_val) or cat_map.get(c_val.lower()) or c_val
                    it["category_name"] = str(raw_cat).upper() if raw_cat else ""

                    comp_val = str(it.get("chemical_composition") or "").strip()
                    raw_comp = comp_map.get(comp_val) or comp_map.get(comp_val.lower()) or ("" if comp_val.isdigit() else comp_val)
                    comp_upper = str(raw_comp).strip().upper() if raw_comp else ""
                    it["chemical_composition_name"] = "" if comp_upper == "NONE" else comp_upper

                docs.sort(key=lambda x: str(x.get("item_name") or "").upper())
                return docs

            proj = {
                "_id": 0, "item_id": 1, "item_name": 1, "item_last_name": 1, "brand_name": 1,
                "item_code": 1, "hsn": 1, "category": 1, "chemical_composition": 1,
                "mrp": 1, "purchase_rate": 1, "selling_price": 1, "gst": 1, "unit": 1, "is_active": 1,
                "created_date": 1, "lastmodified_date": 1, "created_by": 1, "lastmodified_by": 1,
                "hospital_code": 1, "branch_code": 1
            }

            return Response(paginate_mongo_query(
                "hospital_pharmacyitem",
                filter_q,
                sort=[("item_name", ASCENDING)],
                enrich_fn=_enrich_pharmacy_items,
                projection=proj,
                request=request
            ))

        except Exception as e:
            return Response({"error": str(e)}, status=500)

    # ─────────────── POST ───────────────
    if request.method == "POST":
        payload = request.data.copy()
        payload["hospital_code"] = hospital_code
        payload["branch_code"] = branch_code

        serializer = PharmacyItemSerializer(data=payload)
        if serializer.is_valid():
            serializer.save(
                created_by=employee_id,
                created_date=timezone.now(),
                is_active=True
            )
            return Response(serializer.data, status=201)
        return Response(serializer.errors, status=400)

    # ─────────────── PUT ───────────────
    if request.method == "PUT":
        if not pk:
            return Response({"error": "Item ID required"}, status=400)
        try:
            item = PharmacyItem.objects.get(item_id=pk)
            if (
                not item.is_active or
                getattr(item, "hospital_code", None) != hospital_code or
                getattr(item, "branch_code", None) != branch_code
            ):
                return Response({"error": "Item not found"}, status=404)

            serializer = PharmacyItemSerializer(item, data=request.data, partial=True)
            if serializer.is_valid():
                serializer.save(
                    lastmodified_by=employee_id,
                    lastmodified_date=timezone.now()
                )
                return Response(serializer.data)
            return Response(serializer.errors, status=400)
        except PharmacyItem.DoesNotExist:
            return Response({"error": "Item not found"}, status=404)

    # ─────────────── DELETE ───────────────
    if request.method == "DELETE":
        if not pk:
            return Response({"error": "Item ID required"}, status=400)
        try:
            item = PharmacyItem.objects.get(item_id=pk)
            if (
                not item.is_active or
                getattr(item, "hospital_code", None) != hospital_code or
                getattr(item, "branch_code", None) != branch_code
            ):
                return Response({"error": "Item not found"}, status=404)

            item.is_active = False
            item.lastmodified_by = employee_id
            item.lastmodified_date = timezone.now()
            item.save()
            return Response({"message": "Deleted successfully"}, status=200)
        except PharmacyItem.DoesNotExist:
            return Response({"error": "Item not found"}, status=404)


# ─────────────────────────────────────────────────────────────────────────────
# GRN — number generation helpers ONLY
# ─────────────────────────────────────────────────────────────────────────────
from ..models import GRN
from ..serializers import GRNSerializer

# ─────────────────────────────────────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────────────────────────────────────

GRN_CATEGORY_PREFIX = {
    "OP PHARMACY":   "OP",
    "IP PHARMACY":   "IP",
    "DRUG PURCHASE": "DP"
}


def _get_request_data(request):
    return request.data if hasattr(request, "data") else request.POST


def _current_fin_year():
    today = datetime.today()
    from_yr = today.year if today.month >= 4 else today.year - 1
    return f"{str(from_yr)[-2:]}{str(from_yr + 1)[-2:]}"


def _next_draft_number():
    """DRAFT/<FINYEAR>/<SEQ5> using atomic counter service from MongoDB 'counters' collection."""
    from ..counter_service import get_next_grn_draft_number
    return get_next_grn_draft_number()


def _grn_number_from_draft(draft_number, purchase_category):
    try:
        parts = draft_number.split("/")
        fin_year = parts[1]
        seq = parts[2]
    except (IndexError, AttributeError):
        fin_year = _current_fin_year()
        seq = "00001"

    cat_prefix = GRN_CATEGORY_PREFIX.get(purchase_category, "GRN")
    return f"{cat_prefix}/{fin_year}/{seq}"


def _enrich_grn_items(data_list):
    if not data_list:
        return data_list

    emp_ids = set()
    vendor_ids = set()
    missing_item_ids = set()

    for r in data_list:
        for k in ("created_by", "entered_by", "verified_by", "lastmodified_by", "edited_by", "received_by"):
            val = r.get(k)
            if val and any(c.isdigit() for c in str(val)):
                emp_ids.add(str(val).strip())

        # Collect vendor_ids if vendor_name is missing or numeric
        v_name = r.get("vendor_name")
        if not v_name or str(v_name).strip().isdigit() or str(v_name).strip().startswith("Vendor #"):
            vid = r.get("vendor_id") or r.get("vendor")
            if vid is not None:
                vendor_ids.add(str(vid).strip())
                if str(vid).strip().isdigit():
                    vendor_ids.add(int(str(vid).strip()))

        # Parse items if stored as JSON string
        if isinstance(r.get("items"), str):
            try:
                r["items"] = json.loads(r["items"])
            except Exception:
                pass

        # Check for missing item names
        items = r.get("items")
        if isinstance(items, list):
            for it in items:
                if isinstance(it, dict):
                    nm = it.get("name") or it.get("item_name") or it.get("medicine_name") or it.get("product_name")
                    if not nm and it.get("item_id"):
                        missing_item_ids.add(str(it.get("item_id")).strip())
                        if str(it.get("item_id")).strip().isdigit():
                            missing_item_ids.add(int(str(it.get("item_id")).strip()))

    emp_name_map = {}
    vendor_name_map = {}
    item_name_map = {}

    try:
        client, hms_db = get_hms_db()
        global_db = client["Global"]

        # 1. Resolve employee names
        if emp_ids:
            id_query = []
            for eid in emp_ids:
                id_query.append({"employeeId": eid})
                if eid.isdigit():
                    num_val = int(eid)
                    id_query.append({"employeeId": num_val})
                    id_query.append({"employeeId": f"{num_val:04d}"})
                    id_query.append({"employeeId": f"{num_val:05d}"})
                    id_query.append({"employeeId": f"{num_val:06d}"})
                id_query.append({"userId": eid})

            profiles = list(global_db["backend_diagnostics_profile"].find(
                {"$or": id_query},
                {"employeeId": 1, "userId": 1, "employeeName": 1, "name": 1, "firstName": 1, "lastName": 1}
            ))
            for p in profiles:
                name = (
                    p.get("employeeName")
                    or p.get("name")
                    or f"{p.get('firstName', '')} {p.get('lastName', '')}".strip()
                )
                if name:
                    if p.get("employeeId") is not None:
                        emp_name_map[str(p.get("employeeId")).strip()] = name
                    if p.get("userId"):
                        emp_name_map[str(p.get("userId")).strip()] = name

        # 2. Resolve vendor names from hospital_vendor
        if vendor_ids:
            v_list = list(vendor_ids)
            v_cursor = hms_db["hospital_vendor"].find(
                {"$or": [
                    {"vendor_id": {"$in": v_list}},
                    {"id": {"$in": v_list}},
                ]},
                {"vendor_id": 1, "id": 1, "name": 1, "vendor_name": 1}
            )
            for v in v_cursor:
                v_name = v.get("name") or v.get("vendor_name")
                if v_name:
                    for k in ("vendor_id", "id"):
                        if v.get(k) is not None:
                            val_str = str(v.get(k)).strip()
                            vendor_name_map[val_str] = v_name
                            if val_str.isdigit():
                                vendor_name_map[int(val_str)] = v_name

            # Fallback to hospital_generalstorevendor
            missing_vids = [vid for vid in vendor_ids if vid not in vendor_name_map and str(vid) not in vendor_name_map]
            if missing_vids:
                gv_cursor = hms_db["hospital_generalstorevendor"].find(
                    {"$or": [
                        {"vendor_id": {"$in": missing_vids}},
                        {"id": {"$in": missing_vids}},
                    ]},
                    {"vendor_id": 1, "id": 1, "name": 1, "vendor_name": 1}
                )
                for gv in gv_cursor:
                    gv_name = gv.get("name") or gv.get("vendor_name")
                    if gv_name:
                        for k in ("vendor_id", "id"):
                            if gv.get(k) is not None:
                                val_str = str(gv.get(k)).strip()
                                vendor_name_map[val_str] = gv_name
                                if val_str.isdigit():
                                    vendor_name_map[int(val_str)] = gv_name

        # 3. Resolve item names from hospital_pharmacyitem
        if missing_item_ids:
            it_list = list(missing_item_ids)
            it_cursor = hms_db["hospital_pharmacyitem"].find(
                {"$or": [
                    {"item_id": {"$in": it_list}},
                    {"id": {"$in": it_list}},
                ]},
                {"item_id": 1, "id": 1, "item_name": 1, "name": 1, "medicine_name": 1}
            )
            for itm in it_cursor:
                nm = itm.get("item_name") or itm.get("name") or itm.get("medicine_name")
                if nm:
                    for k in ("item_id", "id"):
                        if itm.get(k) is not None:
                            val_str = str(itm.get(k)).strip()
                            item_name_map[val_str] = nm
                            if val_str.isdigit():
                                item_name_map[int(val_str)] = nm
    except Exception as e:
        logger.error(f"Error enriching GRN items / vendors / employees: {e}")

    def _get_emp_name(val):
        if not val:
            return ""
        s = str(val).strip()
        return emp_name_map.get(s, s)

    for r in data_list:
        if isinstance(r.get("items"), str):
            try:
                r["items"] = json.loads(r["items"])
            except Exception:
                pass

        # Vendor name enrichment: always match by vendor_id first
        vid = r.get("vendor_id") or r.get("vendor")
        if vid is not None:
            resolved_vendor = vendor_name_map.get(str(vid).strip()) or vendor_name_map.get(vid)
            if resolved_vendor:
                r["vendor_name"] = resolved_vendor

        # Item names enrichment
        items = r.get("items")
        if isinstance(items, list):
            for it in items:
                if isinstance(it, dict):
                    nm = (
                        it.get("name")
                        or it.get("item_name")
                        or it.get("medicine_name")
                        or it.get("product_name")
                    )
                    if not nm and it.get("item_id"):
                        nm = item_name_map.get(str(it.get("item_id")).strip()) or item_name_map.get(it.get("item_id"))
                    if nm:
                        it["name"] = nm
                        it["item_name"] = nm
                        it["medicine_name"] = nm

        c_by = r.get("entered_by") or r.get("created_by") or ""
        r["entered_by"] = _get_emp_name(c_by)
        r["entered_by_name"] = _get_emp_name(c_by)
        r["created_by_name"] = _get_emp_name(r.get("created_by"))

        v_by = r.get("verified_by") or (r.get("lastmodified_by") if r.get("status") in ("Verified", "Received") else "")
        r["verified_by"] = _get_emp_name(v_by) if v_by else ""
        r["verified_by_name"] = _get_emp_name(v_by) if v_by else ""

        r_by = r.get("received_by") or ""
        r["received_by"] = _get_emp_name(r_by) if r_by else ""
        r["received_by_name"] = _get_emp_name(r_by) if r_by else ""

        if r.get("lastmodified_by"):
            r["lastmodified_by_name"] = _get_emp_name(r.get("lastmodified_by"))

        if r.get("edited_by"):
            r["edited_by_name"] = _get_emp_name(r.get("edited_by"))

    return data_list


def _create_pharmacy_stock_for_grn(grn_obj, employee_id, hospital_code=None, branch_code=None, override_outlet_code=None):
    category = str(
        getattr(grn_obj, "purchase_category", "")
        or (grn_obj.get("purchase_category") if isinstance(grn_obj, dict) else "")
        or ""
    ).strip().upper()

    DEPT_CODE_MAP = {
        "OP PHARMACY":   "OLET002",
        "IP PHARMACY":   "OLET001",
        "DRUG PURCHASE": "OLET006",
    }
    outlet_code = override_outlet_code or DEPT_CODE_MAP.get(category)
    client, hms_db = get_hms_db()
    if not outlet_code:
        try:
            if hms_db is not None:
                out_doc = hms_db["hospital_outlets"].find_one({
                    "outlet_name": {"$regex": f"^{re.escape(category)}$", "$options": "i"},
                    "is_active": True
                })
                if out_doc and out_doc.get("outlet_code"):
                    outlet_code = out_doc.get("outlet_code")
        except Exception:
            pass
    if not outlet_code:
        outlet_code = "OLET006" if category == "DRUG PURCHASE" else "OLET002"

    assigned_grn_no = (
        getattr(grn_obj, "grn_number", "")
        or getattr(grn_obj, "draft_number", "")
        or (grn_obj.get("grn_number") if isinstance(grn_obj, dict) else "")
        or (grn_obj.get("draft_number") if isinstance(grn_obj, dict) else "")
    )

    items_raw = getattr(grn_obj, "items", None) if not isinstance(grn_obj, dict) else grn_obj.get("items")
    if isinstance(items_raw, str):
        try:
            items = json.loads(items_raw)
        except Exception:
            items = []
    elif isinstance(items_raw, list):
        items = items_raw
    else:
        items = []

    h_code = hospital_code or (getattr(grn_obj, "hospital_code", None) if not isinstance(grn_obj, dict) else grn_obj.get("hospital_code"))
    b_code = branch_code or (getattr(grn_obj, "branch_code", None) if not isinstance(grn_obj, dict) else grn_obj.get("branch_code"))

    VALID_HALF_GST = (
        Decimal("0.00"), Decimal("2.50"), Decimal("6.00"),
        Decimal("9.00"), Decimal("14.00"), Decimal("20.00"),
    )

    def _to_dec2(val):
        try:
            return Decimal(str(val or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        except Exception:
            return Decimal("0.00")

    _, hms_db = get_hms_db()
    now = timezone.now()
    created_count = 0
    for it in items:
        expiry_date = None
        expiry_raw  = it.get("expiry", "")

        if expiry_raw:
            parts = str(expiry_raw).split("/")
            if len(parts) == 2:
                try:
                    expiry_date = datetime.strptime(
                        f"01/{parts[0]}/{parts[1]}", "%d/%m/%Y"
                    ).date()
                except Exception:
                    expiry_date = None

        # Normalize CGST_Percentage == SGST_Percentage to a valid half-GST slab
        raw_c = _to_dec2(it.get("selling_cgst_percent") or it.get("cgst_percent") or 0)
        raw_s = _to_dec2(it.get("selling_sgst_percent") or it.get("sgst_percent") or 0)
        if raw_c == Decimal("0.00") and raw_s == Decimal("0.00"):
            raw_tot = _to_dec2(it.get("selling_tax_rate") or it.get("purchase_tax_rate") or 0)
            if raw_tot > Decimal("0.00"):
                raw_c = raw_s = (raw_tot / Decimal("2")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if raw_c == raw_s and raw_c in VALID_HALF_GST:
            half_pct = raw_c
        elif raw_s in VALID_HALF_GST and raw_c not in VALID_HALF_GST:
            half_pct = raw_s
        elif raw_c in VALID_HALF_GST and raw_s not in VALID_HALF_GST:
            half_pct = raw_c
        else:
            avg_pct = (raw_c + raw_s) / Decimal("2")
            half_pct = min(VALID_HALF_GST, key=lambda x: abs(x - avg_pct))

        mrp_dec = _to_dec2(it.get("unit_mrp") or it.get("mrp") or 0)
        gst_rate = half_pct * Decimal("2")
        if mrp_dec > Decimal("0.00") and gst_rate > Decimal("0.00"):
            sp_dec = (mrp_dec / (Decimal("1.00") + gst_rate / Decimal("100.00"))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            tax_amt_dec = (sp_dec * (half_pct / Decimal("100.00"))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        else:
            sp_dec = mrp_dec
            tax_amt_dec = Decimal("0.00")

        qty_val = float(it.get("quantity") or 0)
        free_val = float(it.get("free") or 0)
        free_pack_val = float(it.get("free_pack") or 0)
        packing_val = float(it.get("packing") or 1) if float(it.get("packing") or 1) > 0 else 1.0

        if it.get("total_stock") is not None and float(it.get("total_stock") or 0) > 0:
            total_stock_qty = int(round(float(it.get("total_stock"))))
        else:
            free_addition = free_val if free_val > 0 else (free_pack_val * packing_val)
            total_stock_qty = int(round(qty_val + free_addition))

        item_id_int = int(it.get("item_id") or 0)
        stk = PharmacyStock.objects.create(
            hospital_code            = h_code,
            branch_code              = b_code,
            outlet_code              = outlet_code,
            item_id                  = item_id_int,
            batch_number             = str(it.get("batch") or ""),
            expiry_date              = expiry_date,
            mrp                      = mrp_dec,
            grn_number               = assigned_grn_no,
            total_stock              = total_stock_qty,
            sold_quantity            = 0,
            transferred_out_quantity = 0,
            stock_type               = "grn",
            stock_ref_id             = 0,
            grn_return_quantity      = 0,
            blocked_quantity         = 0,
            sales_return_quantity    = 0,
            CGST_Percentage          = half_pct,
            SGST_Percentage          = half_pct,
            CGST_Amt                 = tax_amt_dec,
            SGST_Amt                 = tax_amt_dec,
            Selling_Price            = sp_dec,
            created_by               = employee_id,
            created_date             = now,
        )
        # Ensure exact BSON Int32 & Decimal128 types in MongoDB
        hms_db["hospital_pharmacystock"].update_one(
            {"stock_id": int(stk.stock_id)},
            {"$set": {
                "id": int(stk.stock_id),
                "stock_id": int(stk.stock_id),
                "item_id": item_id_int,
                "total_stock": total_stock_qty,
                "sold_quantity": 0,
                "transferred_out_quantity": 0,
                "stock_ref_id": 0,
                "grn_return_quantity": 0,
                "blocked_quantity": 0,
                "sales_return_quantity": 0,
                "mrp": Decimal128(mrp_dec),
                "Selling_Price": Decimal128(sp_dec),
                "CGST_Percentage": Decimal128(half_pct),
                "SGST_Percentage": Decimal128(half_pct),
                "CGST_Amt": Decimal128(tax_amt_dec),
                "SGST_Amt": Decimal128(tax_amt_dec),
            }},
        )
        created_count += 1

    return created_count, outlet_code


# ─────────────────────────────────────────────────────────────────────────────
# GRN VIEW — HIGH PERFORMANCE + PAGINATION + HOSPITAL/BRANCH FILTER
# ─────────────────────────────────────────────────────────────────────────────
from ..models import GRN, PharmacyStock
@api_view(["GET", "POST", "PUT"])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def grn_view(request, pk=None):
 
    data = _get_request_data(request)
 
    employee_id = (
        data.get("auth-user-id") or
        request.headers.get("auth-user-id") or
        "system"
    )
 
    hospital_code = (
        data.get("auth-hospital-code") or
        request.headers.get("auth-hospital-code") or
        None
    )
 
    branch_code = (
        data.get("auth-branch-code") or
        request.headers.get("Branch-Code") or
        None
    )
 
    # ───────────────── GET ─────────────────
    if request.method == "GET":
        try:
            if pk:
                grn = None
                try:
                    grn = GRN.objects.get(pk=pk)
                except Exception:
                    try:
                        grn = GRN.objects.get(draft_number=pk)
                    except GRN.DoesNotExist:
                        pass

                if not grn:
                    return Response({"error": "GRN not found"}, status=404)

                return Response(_enrich_grn_items([GRNSerializer(grn).data])[0])

            filter_q = {}
            if hospital_code and hospital_code != "system":
                filter_q["hospital_code"] = hospital_code
            if branch_code and branch_code != "system":
                filter_q["branch_code"] = branch_code

            search = str(request.GET.get("search", "") or request.GET.get("q", "")).strip()
            if search:
                reg = {"$regex": re.escape(search), "$options": "i"}
                search_or = [
                    {"draft_number": reg},
                    {"grn_number": reg},
                    {"invoice_no": reg},
                    {"vendor_name": reg},
                    {"purchase_category": reg},
                    {"status": reg},
                    {"items": reg},
                    {"items.name": reg},
                    {"items.item_name": reg},
                    {"items.batch": reg},
                    {"items.batch_number": reg},
                ]
                if search.isdigit():
                    search_or.append({"vendor_id": int(search)})
                    search_or.append({"vendor_id": search})
                    search_or.append({"items.item_id": int(search)})
                    search_or.append({"items.item_id": search})

                # Also search vendor name in hospital_vendor to match vendor_id
                try:
                    client, hms_db = get_hms_db()
                    matched_vendors = list(hms_db["hospital_vendor"].find(
                        {"name": reg},
                        {"vendor_id": 1}
                    ).limit(50))
                    matched_vids = []
                    for mv in matched_vendors:
                        mvid = mv.get("vendor_id")
                        if mvid is not None:
                            matched_vids.append(mvid)
                            if str(mvid).isdigit():
                                matched_vids.append(int(str(mvid)))
                                matched_vids.append(str(mvid))
                    if matched_vids:
                        search_or.append({"vendor_id": {"$in": matched_vids}})
                except Exception as ve:
                    logger.warning("Vendor search lookup error: %s", ve)

                filter_q.setdefault("$and", []).append({"$or": search_or})

            status_f = str(request.GET.get("status", "")).strip()
            if status_f and status_f.upper() != "ALL":
                status_lower = status_f.lower()
                if status_lower in ("pending", "draft"):
                    filter_q.setdefault("$and", []).append({
                        "$or": [
                            {"status": {"$regex": r"^draft$", "$options": "i"}},
                            {"status": {"$regex": r"^pending$", "$options": "i"}},
                            {"status": {"$in": [None, ""]}}
                        ]
                    })
                elif status_lower in ("verified", "approved"):
                    filter_q.setdefault("$and", []).append({
                        "$or": [
                            {"status": {"$regex": r"^verified$", "$options": "i"}},
                            {"status": {"$regex": r"^approved$", "$options": "i"}}
                        ]
                    })
                elif status_lower == "received":
                    filter_q.setdefault("$and", []).append({
                        "$or": [
                            {"status": {"$regex": r"^received$", "$options": "i"}}
                        ]
                    })
                else:
                    filter_q.setdefault("$and", []).append({
                        "$or": [
                            {"status": {"$regex": f"^{re.escape(status_f)}$", "$options": "i"}}
                        ]
                    })

            vendor_f = str(request.GET.get("vendor", "") or request.GET.get("vendor_id", "")).strip()
            if vendor_f and vendor_f.upper() != "ALL":
                vendor_or = [
                    {"vendor_name": {"$regex": f"^{re.escape(vendor_f)}$", "$options": "i"}}
                ]
                if vendor_f.isdigit():
                    vendor_or.extend([
                        {"vendor_id": int(vendor_f)},
                        {"vendor_id": str(vendor_f)}
                    ])
                else:
                    vendor_or.append({"vendor_id": vendor_f})
                filter_q.setdefault("$and", []).append({"$or": vendor_or})

            # Outlet / Purchase Category filtering
            # Note: Only filter by outlet if explicitly requested in query params (e.g. from GRNReceive)
            # General views (GRNAnalysis, GRNGeneration) do not pass outlet_code, displaying all GRNs
            outlet_req = str(request.GET.get("outlet_code", "")).strip()
            cat_f = str(request.GET.get("purchase_category", "") or request.GET.get("type", "")).strip()

            if not cat_f and outlet_req and outlet_req.upper() not in ("ALL", "OLET003", "MAIN BLOCK"):
                if outlet_req.upper() in ("OLET001", "IP", "IP PHARMACY"):
                    cat_f = "IP PHARMACY"
                elif outlet_req.upper() in ("OLET002", "OP", "OP PHARMACY"):
                    cat_f = "OP PHARMACY"
                elif outlet_req.upper() in ("OLET006", "DRUG", "DRUG PURCHASE"):
                    cat_f = "DRUG PURCHASE"
                else:
                    cat_f = outlet_req

            if cat_f and cat_f.upper() != "ALL":
                cat_upper = cat_f.upper()
                if "OPENING" in cat_upper:
                    cat_or = [
                        {"purchase_category": {"$regex": r"OPENING", "$options": "i"}},
                        {"grn_type": {"$regex": r"OPENING", "$options": "i"}},
                        {"grn_number": {"$regex": r"OPEN", "$options": "i"}},
                    ]
                elif "IP" in cat_upper or cat_upper == "OLET001":
                    cat_or = [
                        {"purchase_category": {"$regex": r"^IP\b|_IP$|IP PHARMACY", "$options": "i"}},
                        {"outlet_code": "OLET001"},
                        {"grn_number": {"$regex": r"^IP/", "$options": "i"}},
                    ]
                elif "OP" in cat_upper or cat_upper == "OLET002":
                    cat_or = [
                        {"purchase_category": {"$regex": r"^OP\b|^MEDICINE_PURCHASE$|OP PHARMACY", "$options": "i"}},
                        {"outlet_code": "OLET002"},
                        {"grn_number": {"$regex": r"^OP/", "$options": "i"}},
                    ]
                elif "DRUG" in cat_upper or cat_upper == "OLET006":
                    cat_or = [
                        {"purchase_category": {"$regex": r"DRUG", "$options": "i"}},
                        {"outlet_code": "OLET006"},
                        {"grn_number": {"$regex": r"^DP/", "$options": "i"}},
                    ]
                else:
                    cat_or = [
                        {"purchase_category": {"$regex": f"^{re.escape(cat_f)}$", "$options": "i"}},
                        {"outlet_code": cat_f},
                    ]
                filter_q.setdefault("$and", []).append({"$or": cat_or})

            # Date Range Filtering (matches either created_date or date)
            from_date = str(request.GET.get("from_date", "") or request.GET.get("fromDate", "") or "").strip()
            to_date = str(request.GET.get("to_date", "") or request.GET.get("toDate", "") or "").strip()
            single_date = str(request.GET.get("date", "")).strip()

            from_val = from_date or single_date
            to_val = to_date or single_date

            if from_val or to_val:
                dt_start = None
                dt_end = None
                try:
                    if from_val:
                        dt_start = datetime.strptime(from_val[:10], "%Y-%m-%d")
                except Exception:
                    pass
                try:
                    if to_val:
                        dt_end = datetime.strptime(to_val[:10], "%Y-%m-%d").replace(hour=23, minute=59, second=59, microsecond=999999)
                except Exception:
                    pass

                date_conds = []
                if dt_start and dt_end:
                    date_conds.append({"created_date": {"$gte": dt_start, "$lte": dt_end}})
                    date_conds.append({"date": {"$gte": dt_start, "$lte": dt_end}})
                elif dt_start:
                    date_conds.append({"created_date": {"$gte": dt_start}})
                    date_conds.append({"date": {"$gte": dt_start}})
                elif dt_end:
                    date_conds.append({"created_date": {"$lte": dt_end}})
                    date_conds.append({"date": {"$lte": dt_end}})

                if from_val and to_val:
                    date_conds.append({"created_date": {"$gte": from_val[:10], "$lte": to_val[:10] + " 23:59:59.999999"}})
                    date_conds.append({"date": {"$gte": from_val[:10], "$lte": to_val[:10] + " 23:59:59.999999"}})

                if date_conds:
                    filter_q.setdefault("$and", []).append({"$or": date_conds})

            return Response(paginate_mongo_query(
                "hospital_grn",
                filter_q,
                sort=[("created_date", DESCENDING), ("date", DESCENDING), ("_id", DESCENDING)],
                request=request,
                enrich_fn=_enrich_grn_items
            ))

        except Exception as e:
            logger.error("[grn_view GET] %s", e, exc_info=True)
            return Response({"error": str(e)}, status=500)
 
    # ───────────────── POST ─────────────────
    if request.method == "POST":
 
        payload = data.copy()
 
        if isinstance(payload.get("items"), (list, dict)):
            payload["items"] = json.dumps(payload["items"])
 
        if isinstance(payload.get("payment_status"), (list, dict)):
            payload["payment_status"] = json.dumps(payload["payment_status"])
 
        payload["hospital_code"] = hospital_code
        payload["branch_code"]   = branch_code
        payload["status"]        = "Draft"
        payload["grn_number"]    = ""
        payload["draft_number"]  = _next_draft_number()
 
        # Clear edit-audit fields on fresh creation
        payload["edited_by"]     = ""
        payload["edited_date"]   = None
        payload["edited_reason"] = ""

        # Check if invoice number is already generated for the same vendor
        inv_no = str(payload.get("invoice_no") or "").strip()
        force_save = bool(payload.get("force_save") or request.GET.get("force_save"))
        if inv_no and not force_save:
            client, hms_db = get_hms_db()
            dup_q = {
                "invoice_no": {"$regex": f"^{re.escape(inv_no)}$", "$options": "i"},
                "is_deleted": {"$ne": True},
                "is_active": {"$ne": False},
            }
            vid_filter = _build_vendor_id_filter(payload.get("vendor_id"))
            if vid_filter:
                dup_q["vendor_id"] = vid_filter
            dup = hms_db["hospital_grn"].find_one(
                dup_q,
                {"draft_number": 1, "grn_number": 1, "vendor_name": 1, "status": 1}
            )
            if dup:
                dup_no = dup.get("grn_number") or dup.get("draft_number") or ""
                v_name = dup.get("vendor_name") or ""
                return Response({
                    "success": False,
                    "already_exists": True,
                    "error": f"Already there is a GRN with the same invoice number '{inv_no}' for the same vendor ({dup_no}).",
                    "existing_grn": dup_no,
                    "vendor_name": v_name
                }, status=400)
 
        serializer = GRNSerializer(data=payload)
 
        if serializer.is_valid():
            saved = serializer.save(
                created_by=employee_id,
                created_date=timezone.now(),
                is_active=True,
            )
            v_name = None
            vid = payload.get("vendor_id")
            if vid is not None:
                try:
                    _, db = get_hms_db()
                    v_doc = db["hospital_vendor"].find_one(
                        {"vendor_id": {"$in": [vid, str(vid).strip()]}},
                        {"name": 1}
                    )
                    if v_doc and v_doc.get("name"):
                        v_name = v_doc.get("name")
                except Exception:
                    pass
            if not v_name:
                v_name = payload.get("vendor_name")
            if v_name:
                try:
                    _, db = get_hms_db()
                    db["hospital_grn"].update_one(
                        {"draft_number": saved.draft_number},
                        {"$set": {"vendor_name": v_name}}
                    )
                except Exception:
                    pass
            return Response({"success": True, "data": _enrich_grn_items([GRNSerializer(saved).data])[0]}, status=201)
 
        logger.error("GRN POST errors: %s", serializer.errors)
        return Response({"success": False, "error": serializer.errors}, status=400)
 
    # ───────────────── PUT ─────────────────
    if request.method == "PUT":
 
        incoming = data.copy()
 
        if isinstance(incoming.get("items"), (list, dict)):
            incoming["items"] = json.dumps(incoming["items"])
 
        if isinstance(incoming.get("payment_status"), (list, dict)):
            incoming["payment_status"] = json.dumps(incoming["payment_status"])
 
        draft_no_in_body = incoming.get("draft_number", "")
        grn = None
 
        # Resolve GRN object — try body draft_number first, then URL pk
        if draft_no_in_body:
            try:
                grn = GRN.objects.get(draft_number=draft_no_in_body)
            except GRN.DoesNotExist:
                pass
 
        if grn is None and pk:
            try:
                grn = GRN.objects.get(pk=pk)
            except GRN.DoesNotExist:
                pass
 
        if grn is None:
            return Response({"success": False, "error": "GRN not found"}, status=404)
 
        # Hospital / Branch security
        if (
            getattr(grn, "hospital_code", None) != hospital_code or
            getattr(grn, "branch_code", None) != branch_code
        ):
            return Response({"success": False, "error": "GRN not found"}, status=404)
 
        # Received guard — no edits once received
        if grn.status == "Received":
            return Response(
                {"success": False, "error": "Received GRN cannot be edited."},
                status=status.HTTP_403_FORBIDDEN,
            )

        incoming_status = incoming.get("status", grn.status)
        action = str(incoming.get("action", "")).strip().lower()
        going_verified = (grn.status == "Draft" and incoming_status == "Verified")
        going_received = (grn.status == "Verified" and (incoming_status == "Received" or action == "receive"))

        # Verified guard — no edits once verified unless receiving
        if grn.status == "Verified" and not going_received:
            return Response(
                {"success": False, "error": "Verified GRN cannot be edited."},
                status=status.HTTP_403_FORBIDDEN,
            )

        if going_verified:
            # ── Draft → Verified: assign GRN number, clear edit-audit fields ──
            category = incoming.get("purchase_category") or grn.purchase_category or ""
            incoming["grn_number"]   = _grn_number_from_draft(grn.draft_number, category)
            incoming["draft_number"] = grn.draft_number
            incoming["status"]       = "Verified"

            # Edit-audit fields should not be touched during verification
            incoming.pop("edited_by",     None)
            incoming.pop("edited_date",   None)
            incoming.pop("edited_reason", None)

        elif going_received:
            # ── Verified → Received ───────────────────────────────────────────
            incoming["draft_number"] = grn.draft_number
            incoming["status"]       = "Received"
            incoming.pop("edited_by",     None)
            incoming.pop("edited_date",   None)
            incoming.pop("edited_reason", None)

        else:
            # ── Draft → Draft (edit): require edited_reason ──────────────────
            edited_reason = str(incoming.get("edited_reason", "")).strip()
            if not edited_reason:
                return Response(
                    {
                        "success": False,
                        "error": "edited_reason is required when updating a Draft GRN",
                    },
                    status=400,
                )

            incoming["edited_reason"] = edited_reason
            incoming["edited_by"]     = employee_id
            incoming["edited_date"]   = timezone.now()

            incoming["grn_number"]   = ""
            incoming["draft_number"] = grn.draft_number
            incoming["status"]       = "Draft"

        # Immutable fields — never allow overwrite
        for field in ("created_by", "created_date", "hospital_code", "branch_code"):
            incoming.pop(field, None)

        incoming["lastmodified_by"]   = employee_id
        incoming["lastmodified_date"] = timezone.now()

        serializer = GRNSerializer(grn, data=incoming, partial=True)

        if not serializer.is_valid():
            logger.error("GRN PUT errors: %s", serializer.errors)
            return Response({"success": False, "error": serializer.errors}, status=400)

        saved = serializer.save()

        now_ts = timezone.now()
        client, hms_db = get_hms_db()

        # Ensure vendor_name is persisted on MongoDB document (authoritative from hospital_vendor by vendor_id)
        v_name = None
        vid = incoming.get("vendor_id") or getattr(saved, "vendor_id", None)
        if vid is not None and hms_db is not None:
            try:
                v_doc = hms_db["hospital_vendor"].find_one(
                    {"vendor_id": {"$in": [vid, str(vid).strip()]}},
                    {"name": 1}
                )
                if v_doc and v_doc.get("name"):
                    v_name = v_doc.get("name")
            except Exception:
                pass
        if not v_name:
            v_name = incoming.get("vendor_name")
        if v_name and hms_db is not None:
            try:
                hms_db["hospital_grn"].update_one(
                    {"draft_number": saved.draft_number},
                    {"$set": {"vendor_name": v_name}}
                )
            except Exception:
                pass

        if going_verified:
            # Stock is NOT added on verification. Only status and verified audit info updated.
            if hms_db is not None:
                try:
                    hms_db["hospital_grn"].update_one(
                        {"draft_number": saved.draft_number},
                        {"$set": {
                            "status": "Verified",
                            "grn_number": saved.grn_number,
                            "verified_by": employee_id,
                            "verified_date": now_ts,
                            "lastmodified_by": employee_id,
                            "lastmodified_date": now_ts,
                        }}
                    )
                except Exception as e:
                    logger.error("Failed to update MongoDB verified_by: %s", e)

        elif going_received:
            # Stock IS added on Receive
            try:
                created_count, target_outlet = _create_pharmacy_stock_for_grn(
                    saved,
                    employee_id,
                    hospital_code=hospital_code,
                    branch_code=branch_code,
                    override_outlet_code=incoming.get("outlet_code")
                )
                if target_outlet and getattr(saved, "outlet_code", None) != target_outlet:
                    saved.outlet_code = target_outlet
                    saved.save()
            except Exception as e:
                logger.exception("Failed to create pharmacy stock on receive: %s", e)
                return Response({"success": False, "error": f"Failed to add stock: {str(e)}"}, status=500)

            if hms_db is not None:
                try:
                    hms_db["hospital_grn"].update_one(
                        {"draft_number": saved.draft_number},
                        {"$set": {
                            "status": "Received",
                            "received_by": employee_id,
                            "received_date": now_ts,
                            "lastmodified_by": employee_id,
                            "lastmodified_date": now_ts,
                            "outlet_code": target_outlet or saved.outlet_code
                        }}
                    )
                except Exception as e:
                    logger.error("Failed to update MongoDB received_by: %s", e)

        return Response({"success": True, "data": _enrich_grn_items([GRNSerializer(saved).data])[0]})


def _build_vendor_id_filter(vendor_id):
    vid_str = str(vendor_id or "").strip()
    if not vid_str:
        return None
    candidates = [vid_str]
    try:
        candidates.append(int(vid_str))
    except (ValueError, TypeError):
        pass
    return {"$in": candidates}


@api_view(["GET"])
@permission_classes([AllowAny])
def check_grn_invoice(request):
    """
    Checks if a GRN with the given invoice_no (and optionally vendor_id) already exists in the database.
    Query params:
        invoice_no: str (required)
        vendor_id: str (optional, scopes duplicate check to the same vendor)
        draft_number: str (optional, to exclude current draft being edited)
    """
    invoice_no = str(request.GET.get("invoice_no", "")).strip()
    vendor_id = str(request.GET.get("vendor_id", "")).strip()
    exclude_draft = str(request.GET.get("draft_number", "")).strip()

    if not invoice_no:
        return Response({"success": True, "exists": False})

    client, hms_db = get_hms_db()
    query = {
        "invoice_no": {"$regex": f"^{re.escape(invoice_no)}$", "$options": "i"},
        "is_deleted": {"$ne": True},
        "is_active": {"$ne": False},
    }
    vid_filter = _build_vendor_id_filter(vendor_id)
    if vid_filter:
        query["vendor_id"] = vid_filter
    if exclude_draft:
        query["draft_number"] = {"$ne": exclude_draft}

    existing = hms_db["hospital_grn"].find_one(query, {
        "draft_number": 1,
        "grn_number": 1,
        "vendor_name": 1,
        "vendor_id": 1,
        "invoice_no": 1,
        "invoice_date": 1,
        "date": 1,
        "status": 1,
    })

    if existing:
        return Response({
            "success": True,
            "exists": True,
            "grn": {
                "draft_number": existing.get("draft_number") or "",
                "grn_number": existing.get("grn_number") or "",
                "vendor_name": existing.get("vendor_name") or "",
                "vendor_id": str(existing.get("vendor_id") or ""),
                "invoice_no": existing.get("invoice_no") or "",
                "status": existing.get("status") or "",
            }
        })

    return Response({"success": True, "exists": False})


@api_view(["POST"])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def grn_receive_view(request):
    """
    Dedicated endpoint to Receive a Verified GRN into outlet pharmacy stock.
    Payload:
        draft_number: str (or grn_number: str)
        outlet_code: str (optional)
    """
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

    draft_number = str(request.data.get("draft_number", "")).strip()
    grn_number = str(request.data.get("grn_number", "")).strip()
    outlet_code_override = str(request.data.get("outlet_code", "")).strip() or None

    if not draft_number and not grn_number:
        return Response({"success": False, "error": "draft_number or grn_number is required."}, status=400)

    grn = None
    if draft_number:
        try:
            grn = GRN.objects.get(draft_number=draft_number)
        except GRN.DoesNotExist:
            pass
    if grn is None and grn_number:
        try:
            grn = GRN.objects.get(grn_number=grn_number)
        except GRN.DoesNotExist:
            pass

    if grn is None:
        return Response({"success": False, "error": "GRN not found."}, status=404)

    # Hospital / Branch security check
    if (
        getattr(grn, "hospital_code", None) != hospital_code or
        getattr(grn, "branch_code", None) != branch_code
    ):
        return Response({"success": False, "error": "GRN not found in current hospital/branch context."}, status=404)

    if grn.status == "Received":
        return Response({
            "success": False,
            "error": f"GRN {grn.grn_number or grn.draft_number} has already been received into stock."
        }, status=400)

    if grn.status != "Verified":
        return Response({
            "success": False,
            "error": f"Cannot receive GRN with status '{grn.status}'. Only 'Verified' GRNs can be received into stock."
        }, status=400)

    now_ts = timezone.now()
    client, hms_db = get_hms_db()

    # Create pharmacy stock for destination outlet
    try:
        created_count, target_outlet = _create_pharmacy_stock_for_grn(
            grn,
            employee_id,
            hospital_code=hospital_code,
            branch_code=branch_code,
            override_outlet_code=outlet_code_override
        )
    except Exception as e:
        logger.exception("Failed to create stock for GRN %s: %s", grn.draft_number, e)
        return Response({"success": False, "error": f"Failed to create stock: {str(e)}"}, status=500)

    # Update GRN status in ORM
    grn.status = "Received"
    grn.lastmodified_by = employee_id
    grn.lastmodified_date = now_ts
    if target_outlet:
        grn.outlet_code = target_outlet
    grn.save()

    # Update GRN in Mongo
    if hms_db is not None:
        try:
            hms_db["hospital_grn"].update_one(
                {"draft_number": grn.draft_number},
                {"$set": {
                    "status": "Received",
                    "received_by": employee_id,
                    "received_date": now_ts,
                    "lastmodified_by": employee_id,
                    "lastmodified_date": now_ts,
                    "outlet_code": target_outlet or grn.outlet_code
                }}
            )
        except Exception as e:
            logger.error("Failed to update MongoDB GRN status to Received: %s", e)

    enriched = _enrich_grn_items([GRNSerializer(grn).data])
    return Response({
        "success": True,
        "message": f"Successfully received {created_count} items into outlet {target_outlet or grn.outlet_code}.",
        "data": enriched[0] if enriched else GRNSerializer(grn).data
    })
    

@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def pharmacy_stock_history(request):
    try:
        # ───────── Request Values ─────────
        item_id = str(request.GET.get("item_id", "")).strip()

        hospital_code = (
            request.GET.get("auth-hospital-code") or
            request.headers.get("auth-hospital-code") or
            None
        )

        branch_code = (
            request.GET.get("auth-branch-code") or
            request.headers.get("Branch-Code") or
            None
        )

        # ───────── Validation ─────────
        if not item_id:
            return Response({
                "success": False,
                "error": "item_id is required"
            }, status=400)

        # ───────── Indexed PyMongo fetch ─────────
        client, hms_db = get_hms_db()
        filter_q = {"item_id": int(item_id) if item_id.isdigit() else item_id}
        if hospital_code and hospital_code != "system":
            filter_q["hospital_code"] = hospital_code
        if branch_code and branch_code != "system":
            filter_q["branch_code"] = branch_code

        cursor = hms_db["hospital_pharmacystock"].find(filter_q).sort("created_date", DESCENDING).limit(100)
        stocks = list(cursor)

        # ───────── Build Response ─────────
        result = []
        for stock in stocks:
            result.append({
                "stock_id": stock.get("stock_id", ""),
                "item_id": stock.get("item_id", ""),
                "item_name": stock.get("item_name", ""),
                "batch": stock.get("batch_number", ""),
                "expiry": str(stock.get("expiry_date", "") or ""),
                "packing_price": str(stock.get("packing_price", 0)),
                "purchase_cost": str(stock.get("purchase_cost", 0)),
                "mrp": str(stock.get("mrp", 0)),
                "CGST_Amt": str(stock.get("CGST_Amt", 0)),
                "SGST_Amt": str(stock.get("SGST_Amt", 0)),
                "quantity": str(stock.get("total_stock", 0)),
                "vendor_id": stock.get("vendor_id", ""),
                "invoice_no": stock.get("invoice_no", ""),
                "grn_number": stock.get("grn_number", ""),
                "hospital_code": stock.get("hospital_code", ""),
                "branch_code": stock.get("branch_code", ""),
                "created_date": stock.get("created_date", None),
            })

        return Response({
            "success": True,
            "count": len(result),
            "data": result
        })

    except Exception as e:
        return Response({
            "success": False,
            "error": str(e)
        }, status=500)


@api_view(["GET"])
# @permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def medicine_tracking(request):
    try:
        item_id   = str(request.GET.get("item_id", "")).strip()
        item_name = str(request.GET.get("item_name", "")).strip().lower()
        requested_outlet = str(request.GET.get("outlet_code", "")).strip()

        hospital_code = (
            request.GET.get("auth-hospital-code")
            or request.headers.get("auth-hospital-code")
            or None
        )
        branch_code = (
            request.GET.get("auth-branch-code")
            or request.headers.get("Branch-Code")
            or None
        )

        if not item_id and not item_name:
            return Response({
                "success": False,
                "error": "item_id or item_name is required"
            }, status=400)

        _, db = get_hms_db()

        # Outlet map lookup
        outlet_map = {
            "OLET001": "IP Pharmacy",
            "OLET002": "OP Pharmacy",
            "OLET006": "Drug Purchase",
        }
        try:
            for o in db.hospital_outlet.find({}, {"outlet_code": 1, "outlet_name": 1, "_id": 0}):
                if o.get("outlet_code") and o.get("outlet_name"):
                    outlet_map[o["outlet_code"]] = o["outlet_name"]
        except Exception:
            pass

        item_doc = None
        if item_id:
            try:
                item_doc = db.hospital_pharmacyitem.find_one({"item_id": int(item_id)}, {"item_id": 1, "item_name": 1})
            except Exception:
                pass
            if not item_doc:
                item_doc = db.hospital_pharmacyitem.find_one({"item_id": item_id}, {"item_id": 1, "item_name": 1})

        if not item_doc and item_name:
            item_doc = db.hospital_pharmacyitem.find_one(
                {"item_name": {"$regex": f"^{re.escape(item_name)}$", "$options": "i"}},
                {"item_id": 1, "item_name": 1}
            )
            if not item_doc:
                item_doc = db.hospital_pharmacyitem.find_one(
                    {"item_name": {"$regex": re.escape(item_name), "$options": "i"}},
                    {"item_id": 1, "item_name": 1}
                )

        if item_doc:
            item_id = str(item_doc.get("item_id", ""))
            item_name = str(item_doc.get("item_name", "")).lower()
            item_name_display = item_doc.get("item_name", "")
        else:
            item_name_display = item_name

        if not item_id and not item_name:
            return Response({
                "success": False,
                "error": "Medicine not found"
            }, status=404)

        def _dt(v):
            if isinstance(v, datetime):
                return v.isoformat()
            return str(v) if v else None

        def _dec(v):
            try:
                return str(Decimal(str(v)))
            except Exception:
                return "0"

        def _item_matches(it):
            if not isinstance(it, dict):
                return False
            iid = str(it.get("item_id", "")).strip()
            iname = str(it.get("medicine_name") or it.get("item_name") or it.get("particulars") or it.get("product_name") or "").strip().lower()
            if item_id and iid:
                return iid == str(item_id)
            if item_name:
                return iname == item_name or (not item_id and item_name in iname)
            return False

        timeline = []

        # ── 1. Pharmacy Stock (Current Batches & Availability) ──────────────
        id_variants = []
        if item_id:
            if str(item_id).isdigit():
                id_variants.append(int(item_id))
            id_variants.append(str(item_id))

        stock_filter = {"item_id": {"$in": id_variants}} if id_variants else {}
        if hospital_code and hospital_code != "system":
            stock_filter["hospital_code"] = hospital_code
        if branch_code and branch_code != "system":
            stock_filter["branch_code"] = branch_code

        stock_docs = list(db.hospital_pharmacystock.find(stock_filter, {
            "stock_id": 1, "item_id": 1, "batch_number": 1, "expiry_date": 1,
            "total_stock": 1, "sold_quantity": 1, "transferred_out_quantity": 1,
            "grn_return_quantity": 1, "blocked_quantity": 1, "sales_return_quantity": 1,
            "outlet_code": 1, "grn_number": 1, "_id": 0
        }))

        # Collect GRN numbers from stock to allow index scan on GRN
        stock_grn_numbers = list({str(s.get("grn_number")).strip() for s in stock_docs if s.get("grn_number")})

        stock_op = Decimal("0")
        stock_ip = Decimal("0")
        stock_drug = Decimal("0")
        stock_total = Decimal("0")
        stock_batches = []

        for s in stock_docs:
            tot = Decimal(str(s.get("total_stock") or 0))
            sold = Decimal(str(s.get("sold_quantity") or 0))
            trans = Decimal(str(s.get("transferred_out_quantity") or 0))
            grn_ret = Decimal(str(s.get("grn_return_quantity") or 0))
            blk = Decimal(str(s.get("blocked_quantity") or 0))
            s_ret = Decimal(str(s.get("sales_return_quantity") or 0))
            avail = tot - sold - trans - grn_ret - blk + s_ret

            s_outlet = str(s.get("outlet_code") or "").strip()
            if s_outlet == "OLET002":
                stock_op += avail
            elif s_outlet == "OLET001":
                stock_ip += avail
            elif s_outlet == "OLET006":
                stock_drug += avail
            else:
                stock_drug += avail
            stock_total += avail

            exp = s.get("expiry_date")
            exp_str = exp.strftime("%d-%m-%Y") if hasattr(exp, "strftime") else str(exp)[:10] if exp else "-"
            stock_batches.append({
                "batch_number": s.get("batch_number") or "-",
                "expiry_date": exp_str,
                "outlet_code": s_outlet,
                "outlet_name": outlet_map.get(s_outlet, s_outlet or "Drug Purchase"),
                "available": str(avail),
                "total_stock": str(tot)
            })

        # ── 2. GRN movements (Procurement) ─────────────────────────────────
        grn_q = {
            "is_deleted": {"$ne": True},
            "is_active": {"$ne": False},
        }
        if hospital_code and hospital_code != "system":
            grn_q["hospital_code"] = hospital_code
        if branch_code and branch_code != "system":
            grn_q["branch_code"] = branch_code

        # If user explicitly wants single outlet alone (e.g. OLET001 / OLET002 / OLET006), filter if specified
        if requested_outlet in ("OLET001", "OLET002", "OLET006"):
            grn_q["outlet_code"] = requested_outlet

        grn_search_or = []
        if id_variants:
            grn_search_or.append({"items.item_id": {"$in": id_variants}})
        if stock_grn_numbers:
            grn_search_or.append({"grn_number": {"$in": stock_grn_numbers}})
        if not grn_search_or and item_name:
            grn_search_or.append({"items.item_name": {"$regex": f"^{re.escape(item_name.upper())}"}})

        if grn_search_or:
            grn_q["$or"] = grn_search_or

        grn_docs = list(db.hospital_grn.find(grn_q, {
            "date": 1, "created_date": 1, "grn_number": 1, "draft_number": 1,
            "invoice_no": 1, "invoice_date": 1, "vendor_id": 1, "vendor_name": 1,
            "outlet_code": 1, "purchase_category": 1, "status": 1, "items": 1
        }).sort("created_date", -1).limit(1000))

        for g in grn_docs:
            raw_items = g.get("items", [])
            if isinstance(raw_items, str):
                try:
                    raw_items = json.loads(raw_items)
                except Exception:
                    try:
                        raw_items = ast.literal_eval(raw_items)
                    except Exception:
                        raw_items = []
            if not isinstance(raw_items, list):
                continue

            for it in raw_items:
                if _item_matches(it):
                    batch_no = it.get("batch_number", "") or ""
                    qty = _dec(it.get("quantity", 0) or 0)
                    g_outlet = g.get("outlet_code", "") or "OLET003"
                    timeline.append({
                        "type": "PURCHASE",
                        "date": _dt(g.get("date") or g.get("created_date")),
                        "ref_no": g.get("grn_number", "") or g.get("draft_number", ""),
                        "bill_ref": g.get("invoice_no", ""),
                        "bill_date": _dt(g.get("invoice_date")),
                        "vendor_id": g.get("vendor_id", ""),
                        "vendor_name": it.get("vendor_name", "") or g.get("vendor_name", "") or "",
                        "outlet_code": g_outlet,
                        "outlet_name": outlet_map.get(g_outlet, "Main Store"),
                        "batch_no": batch_no,
                        "quantity": qty,
                        "status": g.get("status", ""),
                        "details": f"Procured via GRN — {g.get('purchase_category', '') or 'Purchase'}"
                    })

        # ── 3. Stock Transfer movements ────────────────────────────────────
        tf_q = {
            "is_deleted": {"$ne": True},
            "is_active": {"$ne": False},
        }
        if hospital_code and hospital_code != "system":
            tf_q["hospital_code"] = hospital_code
        if branch_code and branch_code != "system":
            tf_q["branch_code"] = branch_code

        if requested_outlet in ("OLET001", "OLET002", "OLET006"):
            tf_q["$or"] = [{"to_outlet": requested_outlet}, {"from_outlet": requested_outlet}, {"outlet_code": requested_outlet}]

        if id_variants:
            item_clause = {"items.item_id": {"$in": id_variants}}
        elif item_name:
            item_clause = {"items.item_name": {"$regex": f"^{re.escape(item_name.upper())}"}}
        else:
            item_clause = None

        if item_clause:
            if "$or" in tf_q:
                tf_q["$and"] = [{"$or": tf_q.pop("$or")}, item_clause]
            else:
                tf_q.update(item_clause)

        tf_docs = list(db.hospital_stocktransfer.find(tf_q, {
            "created_date": 1, "transfer_ref_number": 1, "outlet_code": 1,
            "from_outlet": 1, "to_outlet": 1, "is_verified": 1, "approved_by": 1,
            "approved_date": 1, "items": 1
        }).sort("created_date", -1).limit(1000))

        transferred_in = Decimal("0")
        transferred_out = Decimal("0")

        for t in tf_docs:
            to_out = t.get("to_outlet", "") or ""
            from_out = t.get("from_outlet", "") or t.get("outlet_code", "") or "Main Store"
            raw_items = t.get("items", [])
            if isinstance(raw_items, str):
                try:
                    raw_items = json.loads(raw_items)
                except Exception:
                    try:
                        raw_items = ast.literal_eval(raw_items)
                    except Exception:
                        raw_items = []
            if not isinstance(raw_items, list):
                continue

            for it in raw_items:
                if _item_matches(it):
                    batch_no = it.get("batch_number", "") or ""
                    qty = _dec(it.get("quantity", 0) or it.get("transfer_quantity", 0) or it.get("transferred_out_quantity", 0) or 0)
                    qty_dec = Decimal(str(qty))
                    
                    # Determine movement direction relative to requested outlet or general
                    if requested_outlet in ("OLET001", "OLET002", "OLET006"):
                        direction = "IN" if to_out == requested_outlet else "OUT"
                    else:
                        direction = "TRANSFER"

                    if direction == "IN":
                        transferred_in += qty_dec
                    elif direction == "OUT":
                        transferred_out += qty_dec
                    else:
                        transferred_in += qty_dec

                    from_name = outlet_map.get(from_out, from_out or "Main Store")
                    to_name = outlet_map.get(to_out, to_out or "Pharmacy")
                    movement_desc = f"Stock Transfer — From: {from_name} → To: {to_name}"

                    timeline.append({
                        "type": f"STOCK_TRANSFER_{direction}",
                        "date": _dt(t.get("created_date")),
                        "ref_no": t.get("transfer_ref_number", ""),
                        "from_outlet": from_out,
                        "from_outlet_name": from_name,
                        "to_outlet": to_out,
                        "to_outlet_name": to_name,
                        "outlet_code": to_out or from_out,
                        "outlet_name": to_name,
                        "batch_no": batch_no,
                        "quantity": qty,
                        "status": t.get("is_verified", ""),
                        "details": movement_desc,
                        "approved_by": t.get("approved_by", ""),
                        "approved_date": _dt(t.get("approved_date")),
                    })

        # ── 4. Pharmacy Billing (Sales in OP / IP) ─────────────────────────
        bill_q = {
            "is_deleted": {"$ne": True},
            "is_active": {"$ne": False},
            "is_cancelled": {"$ne": True},
        }
        if hospital_code and hospital_code != "system":
            bill_q["hospital_code"] = hospital_code
        if branch_code and branch_code != "system":
            bill_q["branch_code"] = branch_code
        if requested_outlet in ("OLET001", "OLET002", "OLET006"):
            bill_q["outlet_code"] = requested_outlet

        if id_variants:
            bill_q["medicine_particulars.item_id"] = {"$in": id_variants}
        elif item_name:
            bill_q["medicine_particulars.item_name"] = {"$regex": f"^{re.escape(item_name.upper())}"}

        bill_docs = list(db.hospital_pharmacybilling.find(bill_q, {
            "bill_date": 1, "created_date": 1, "bill_no": 1, "Bill_id": 1,
            "uhid": 1, "outlet_code": 1, "billing_status": 1, "medicine_particulars": 1
        }).sort("created_date", -1).limit(1000))

        sold_op = Decimal("0")
        sold_ip = Decimal("0")
        sold_total = Decimal("0")

        for b in bill_docs:
            meds = b.get("medicine_particulars", []) or []
            if isinstance(meds, str):
                try:
                    meds = json.loads(meds)
                except Exception:
                    try:
                        meds = ast.literal_eval(meds)
                    except Exception:
                        meds = []
            if not isinstance(meds, list):
                continue

            b_outlet = str(b.get("outlet_code") or "").strip()
            for m in meds:
                if _item_matches(m):
                    batch_no = m.get("batch_number", "") or ""
                    qty = _dec(m.get("quantity", 0) or 0)
                    qty_dec = Decimal(str(qty))

                    if b_outlet == "OLET002":
                        sold_op += qty_dec
                    elif b_outlet == "OLET001":
                        sold_ip += qty_dec
                    sold_total += qty_dec

                    out_label = outlet_map.get(b_outlet, "OP Pharmacy" if b_outlet == "OLET002" else ("IP Pharmacy" if b_outlet == "OLET001" else b_outlet or "Pharmacy"))

                    timeline.append({
                        "type": "SALE",
                        "date": _dt(b.get("bill_date") or b.get("created_date")),
                        "ref_no": b.get("bill_no", "") or str(b.get("Bill_id", "")),
                        "uhid": b.get("uhid", ""),
                        "patient_name": m.get("patient_name", "") or "",
                        "outlet_code": b_outlet,
                        "outlet_name": out_label,
                        "batch_no": batch_no,
                        "quantity": qty,
                        "status": b.get("billing_status", ""),
                        "details": f"Sold via Pharmacy Bill ({out_label}) — {b.get('billing_status', '')}"
                    })

        # ── 5. Sales Return movements ───────────────────────────────────────
        sr_q = {
            "is_deleted": {"$ne": True},
            "is_active": {"$ne": False},
        }
        if hospital_code and hospital_code != "system":
            sr_q["hospital_code"] = hospital_code
        if branch_code and branch_code != "system":
            sr_q["branch_code"] = branch_code
        if requested_outlet in ("OLET001", "OLET002", "OLET006"):
            sr_q["outlet_code"] = requested_outlet

        if id_variants:
            sr_q["medicine_particulars.item_id"] = {"$in": id_variants}
        elif item_name:
            sr_q["medicine_particulars.item_name"] = {"$regex": f"^{re.escape(item_name.upper())}"}

        sr_docs = list(db.hospital_salesreturn.find(sr_q, {
            "return_bill_date": 1, "created_date": 1, "return_bill_no": 1,
            "bill_no": 1, "uhid": 1, "outlet_code": 1, "medicine_particulars": 1
        }).sort("created_date", -1).limit(1000))

        returned_from_sale = Decimal("0")
        for sr in sr_docs:
            meds = sr.get("medicine_particulars", []) or []
            if isinstance(meds, str):
                try:
                    meds = json.loads(meds)
                except Exception:
                    try:
                        meds = ast.literal_eval(meds)
                    except Exception:
                        meds = []
            if not isinstance(meds, list):
                continue

            sr_out = str(sr.get("outlet_code") or "").strip()
            for m in meds:
                if _item_matches(m):
                    batch_no = m.get("batch_number", "") or ""
                    qty = _dec(m.get("quantity", 0) or 0)
                    returned_from_sale += Decimal(str(qty))
                    sr_out_name = outlet_map.get(sr_out, "OP Pharmacy" if sr_out == "OLET002" else ("IP Pharmacy" if sr_out == "OLET001" else sr_out or "Pharmacy"))
                    timeline.append({
                        "type": "SALES_RETURN",
                        "date": _dt(sr.get("return_bill_date") or sr.get("created_date")),
                        "ref_no": sr.get("return_bill_no", ""),
                        "bill_no": sr.get("bill_no", ""),
                        "uhid": sr.get("uhid", ""),
                        "outlet_code": sr_out,
                        "outlet_name": sr_out_name,
                        "batch_no": batch_no,
                        "quantity": qty,
                        "details": f"Sales Return — returned by patient/customer ({sr_out_name})"
                    })

        # ── 6. Purchase Return movements ───────────────────────────────────
        pr_q = {
            "is_deleted": {"$ne": True},
            "is_active": {"$ne": False},
        }
        if hospital_code and hospital_code != "system":
            pr_q["hospital_code"] = hospital_code
        if branch_code and branch_code != "system":
            pr_q["branch_code"] = branch_code
        if requested_outlet in ("OLET001", "OLET002", "OLET006"):
            pr_q["outlet_code"] = requested_outlet

        if id_variants:
            pr_q["items.item_id"] = {"$in": id_variants}
        elif item_name:
            pr_q["items.item_name"] = {"$regex": f"^{re.escape(item_name.upper())}"}

        pr_docs = list(db.hospital_purchasereturn.find(pr_q, {
            "purchase_return_bill_date": 1, "created_date": 1, "purchase_return_bill_no": 1,
            "grn_number": 1, "vendor_code": 1, "vendor_name": 1, "outlet_code": 1,
            "status": 1, "return_remark": 1, "items": 1
        }).sort("created_date", -1).limit(1000))

        returned_to_vendor = Decimal("0")
        for pr in pr_docs:
            raw_items = pr.get("items", [])
            if isinstance(raw_items, str):
                try:
                    raw_items = json.loads(raw_items)
                except Exception:
                    try:
                        raw_items = ast.literal_eval(raw_items)
                    except Exception:
                        raw_items = []
            if not isinstance(raw_items, list):
                continue

            for it in raw_items:
                if _item_matches(it):
                    batch_no = it.get("batch_number", "") or ""
                    qty = _dec(it.get("return_qty", 0) or 0)
                    returned_to_vendor += Decimal(str(qty))
                    pr_out = pr.get("outlet_code", "")
                    timeline.append({
                        "type": "PURCHASE_RETURN",
                        "date": _dt(pr.get("purchase_return_bill_date") or pr.get("created_date")),
                        "ref_no": pr.get("purchase_return_bill_no", ""),
                        "grn_number": pr.get("grn_number", ""),
                        "vendor_code": pr.get("vendor_code", ""),
                        "vendor_name": pr.get("vendor_name", ""),
                        "outlet_code": pr_out,
                        "outlet_name": outlet_map.get(pr_out, "Main Store"),
                        "batch_no": batch_no,
                        "quantity": qty,
                        "status": pr.get("status", ""),
                        "details": f"Purchase Return — {pr.get('return_remark', '') or 'Returned to vendor'}"
                    })
        # Deduplicate repeated movement entries and sort descending by date
        deduped_timeline = []
        seen_movements = set()
        for entry in timeline:
            m_key = (
                str(entry.get("type") or ""),
                str(entry.get("ref_no") or "").strip(),
                str(entry.get("batch_no") or "").strip(),
                str(entry.get("outlet_code") or "").strip(),
                str(entry.get("quantity") or "0"),
                str(entry.get("date") or "")[:16],
            )
            if m_key in seen_movements:
                continue
            seen_movements.add(m_key)
            deduped_timeline.append(entry)

        timeline = deduped_timeline

        def _sort_key(x):
            d = x.get("date") or ""
            return str(d)

        timeline.sort(key=_sort_key, reverse=True)

        purchased = sum(Decimal(t["quantity"]) for t in timeline if t["type"] == "PURCHASE")
        transferred_total = sum(Decimal(t["quantity"]) for t in timeline if "STOCK_TRANSFER" in t["type"])

        # Outlet-aware current stock & sold values
        if requested_outlet == "OLET001":
            effective_current_stock = stock_ip
            effective_sold = sold_ip
        elif requested_outlet == "OLET002":
            effective_current_stock = stock_op
            effective_sold = sold_op
        elif requested_outlet == "OLET006":
            effective_current_stock = stock_drug
            effective_sold = Decimal("0")
        else:
            effective_current_stock = stock_total
            effective_sold = sold_total

        return Response({
            "success": True,
            "item_id": item_id,
            "item_name": (item_name_display or "").upper(),
            "outlet_code": requested_outlet or "ALL",
            "outlet_name": outlet_map.get(requested_outlet, "All Outlets (IP, OP & Drug Purchase)"),
            "summary": {
                "purchased": str(purchased),
                "sold": str(effective_sold),
                "sold_op": str(sold_op),
                "sold_ip": str(sold_ip),
                "sold_total": str(sold_total),
                "sales_return": str(returned_from_sale),
                "purchase_return": str(returned_to_vendor),
                "stock_transfer_in": str(transferred_in),
                "stock_transfer_out": str(transferred_out),
                "stock_transfer": str(transferred_total),
                "current_stock": str(effective_current_stock),
                "current_stock_op": str(stock_op),
                "current_stock_ip": str(stock_ip),
                "current_stock_drug": str(stock_drug),
                "current_stock_main": str(stock_drug),
                "current_stock_total": str(stock_total),
            },
            "batches": stock_batches,
            "count": len(timeline),
            "data": timeline
        })

    except Exception as e:
        logger.error("[medicine_tracking] %s", e, exc_info=True)
        return Response({
            "success": False,
            "error": str(e)
        }, status=500)



@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def get_pharmacy_item_tracking(request):
    try:
        item_id = request.GET.get("item_id")
        if not item_id:
            return Response({"success": False, "error": "item_id is required"}, status=400)

        _, db = get_hms_db()

        # Support both int and str item_id
        item_filter = []
        if str(item_id).isdigit():
            item_filter.append({"item_id": int(item_id)})
        item_filter.append({"item_id": str(item_id)})

        stock_docs = list(db["hospital_pharmacystock"].find(
            {"$or": item_filter},
            {
                "batch_number": 1,
                "expiry_date": 1,
                "grn_number": 1,
                "total_stock": 1,
                "sold_quantity": 1,
                "transferred_out_quantity": 1,
                "grn_return_quantity": 1,
                "blocked_quantity": 1,
                "sales_return_quantity": 1,
                "_id": 0,
            }
        ))

        # Batch lookup GRN dates in one single query
        grn_numbers = list({s.get("grn_number") for s in stock_docs if s.get("grn_number")})
        grn_map = {}
        if grn_numbers:
            for g in db["hospital_grn"].find({"grn_number": {"$in": grn_numbers}}, {"grn_number": 1, "date": 1, "_id": 0}):
                g_date = g.get("date")
                if g_date:
                    grn_map[g.get("grn_number")] = g_date.strftime("%d-%m-%Y") if hasattr(g_date, "strftime") else str(g_date)[:10]

        batches = []
        total_stock = 0

        for s in stock_docs:
            tot = float(s.get("total_stock") or 0)
            sold = float(s.get("sold_quantity") or 0)
            trans_out = float(s.get("transferred_out_quantity") or 0)
            grn_ret = float(s.get("grn_return_quantity") or 0)
            blocked = float(s.get("blocked_quantity") or 0)
            sales_ret = float(s.get("sales_return_quantity") or 0)

            available_qty = tot - sold - trans_out - grn_ret - blocked + sales_ret
            total_stock += available_qty

            exp = s.get("expiry_date")
            expiry = "-"
            if exp:
                expiry = exp.strftime("%d-%m-%Y") if hasattr(exp, "strftime") else str(exp)[:10]

            grn_num = s.get("grn_number")

            batches.append({
                "batch_number": s.get("batch_number") or "-",
                "expiry_date": expiry,
                "grn_number": grn_num or "-",
                "procured_date": grn_map.get(grn_num, "-"),
                "current_stock": available_qty,
                "total_stock": tot,
            })

        return Response({
            "success": True,
            "total_stock": total_stock,
            "times_procured": len(stock_docs),
            "batches": batches,
        })
    except Exception as e:
        logger.error("[get_pharmacy_item_tracking] %s", e, exc_info=True)
        return Response({"success": False, "error": str(e)}, status=500)




@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def pharmacy_item_purchase_history(request):
    """
    Returns the comprehensive Purchase History for a pharmacy item across all GRNs,
    matching the modal with:
    Ref, P.Date, Supplier, Unit, Quantity, Batch, P.Rate, Mrp, Inv Date, Order Number, Type, Expiry, Packing
    Supports supplier filtering and pagination.
    """
    try:
        item_id = request.GET.get("item_id")
        if not item_id:
            return Response({"success": False, "error": "item_id is required"}, status=400)

        supplier_filter = request.GET.get("supplier", "").strip()
        page = max(1, int(request.GET.get("page", 1)))
        page_size = max(1, int(request.GET.get("page_size", 10)))

        _, db = get_hms_db()

        id_list = [item_id]
        if str(item_id).isdigit():
            id_list.append(int(item_id))
        id_list.append(str(item_id))
        id_str_set = {str(x) for x in id_list}

        # Resolve item_name so legacy GRNs (which may have an older/colliding item_id) match accurately
        def _norm_med_name(val):
            return re.sub(r"\s+", " ", re.sub(r"[^A-Z0-9]+", " ", str(val or "").upper())).strip()

        item_doc = db["hospital_pharmacyitem"].find_one({"item_id": {"$in": id_list}}, {"item_name": 1, "_id": 0})
        target_name = str((item_doc or {}).get("item_name") or "").strip().upper()
        target_name_norm = re.sub(r"\s+", " ", target_name)
        target_name_clean = _norm_med_name(target_name)
        target_words = {w for w in target_name_clean.split() if len(w) >= 3}

        # Query hospital_grn directly by item_id or normalized item name ("whatever in GRN, nothing else")
        # Note: hospital_grn.items is stored as a JSON string in legacy/migrated docs as well as arrays.
        id_regex = rf'"item_id"\s*:\s*"?{re.escape(str(item_id).strip())}"?(?:\s*[,}}])'
        or_clauses = [
            {"items.item_id": {"$in": id_list}},
            {"items": {"$regex": id_regex}},
        ]
        if target_name_norm:
            flex_words = r"\s+".join(re.escape(w) for w in target_name_norm.split())
            name_rgx = {"$regex": rf"^\s*{flex_words}\s*$", "$options": "i"}
            or_clauses.extend([
                {"items.name": name_rgx},
                {"items.item_name": name_rgx},
                {"items.medicine_name": name_rgx},
                {"items": {"$regex": flex_words, "$options": "i"}},
            ])
        query = {"$or": or_clauses}
        grns = list(db["hospital_grn"].find(
            query,
            {
                "grn_number": 1,
                "draft_number": 1,
                "date": 1,
                "created_date": 1,
                "vendor_id": 1,
                "vendor_name": 1,
                "invoice_no": 1,
                "invoice_date": 1,
                "po_number": 1,
                "purchase_category": 1,
                "grn_type": 1,
                "items": 1,
                "_id": 0,
            }
        ))

        # Collect vendor IDs for batch name lookup
        vendor_ids = list({g.get("vendor_id") for g in grns if g.get("vendor_id") is not None})
        v_query_ids = []
        for vid in vendor_ids:
            v_query_ids.append(vid)
            if str(vid).isdigit():
                v_query_ids.append(int(vid))
            v_query_ids.append(str(vid))

        vendor_map = {}
        if v_query_ids:
            for v in db["hospital_vendor"].find({"vendor_id": {"$in": v_query_ids}}, {"vendor_id": 1, "name": 1, "_id": 0}):
                vendor_map[str(v.get("vendor_id"))] = v.get("name") or ""
                if str(v.get("vendor_id")).isdigit():
                    vendor_map[int(v.get("vendor_id"))] = v.get("name") or ""

        all_records = []
        suppliers_set = {}

        def _safe_fmt(v, decimals=2, fallback="0.00"):
            if v is None or v == "":
                return fallback
            try:
                s = str(v).strip()
                f = float(s)
                return f"{f:.{decimals}f}"
            except (ValueError, TypeError):
                return str(v)

        for g in grns:
            vid = g.get("vendor_id")
            vname = vendor_map.get(vid) or vendor_map.get(str(vid)) or g.get("vendor_name") or str(vid or "—")

            p_date_raw = g.get("date") or g.get("created_date")
            p_date_str = "—"
            p_date_sort = ""
            grn_ymd = ""
            if p_date_raw:
                if hasattr(p_date_raw, "strftime"):
                    p_date_str = p_date_raw.strftime("%d/%m/%Y")
                    p_date_sort = p_date_raw.strftime("%Y%m%d%H%M%S")
                    grn_ymd = p_date_raw.strftime("%Y-%m-%d")
                else:
                    p_date_str = str(p_date_raw)[:10]
                    p_date_sort = str(p_date_raw)
                    grn_ymd = str(p_date_raw)[:10]
            is_new_software_grn = bool(grn_ymd and grn_ymd >= "2026-11-15")

            inv_date_raw = g.get("invoice_date")
            inv_date_str = "—"
            if inv_date_raw:
                if hasattr(inv_date_raw, "strftime"):
                    inv_date_str = inv_date_raw.strftime("%d/%m/%Y")
                else:
                    inv_date_str = str(inv_date_raw)[:10]

            raw_items = g.get("items", [])
            if isinstance(raw_items, str):
                try:
                    import json
                    raw_items = json.loads(raw_items)
                except Exception:
                    raw_items = []
            if not isinstance(raw_items, list):
                raw_items = []

            for itm in raw_items:
                if not isinstance(itm, dict):
                    continue
                cur_id = itm.get("item_id")
                itm_raw_name = itm.get("item_name") or itm.get("name") or itm.get("medicine_name") or ""
                itm_name_clean = _norm_med_name(itm_raw_name)
                name_matched = bool(target_name_clean and itm_name_clean == target_name_clean)
                # Old records up to 2026-11-14: match strictly by item_name only; from 2026-11-15 onwards: match by item_id (or name)
                id_matched = bool(is_new_software_grn and cur_id is not None and str(cur_id) in id_str_set)

                if id_matched or name_matched:
                    if vid and vname and vname != "—":
                        suppliers_set[str(vid)] = vname
                    batch_no = str(itm.get("batch") or itm.get("batch_number") or itm.get("batch_no") or "—").strip()
                    grn_no = str(g.get("grn_number") or g.get("draft_number") or g.get("invoice_no") or "—").strip()

                    exp = itm.get("expiry")
                    if not exp and (itm.get("expiry_year") or itm.get("expiry_month")):
                        exp = f"{itm.get('expiry_year', '')}/{itm.get('expiry_month', '')}"

                    # Packing & quantities (read directly from stored GRN fields)
                    packing_raw = itm.get("packing") or itm.get("pack_size") or "1"
                    unit_val = str(itm.get("unit") or itm.get("pack_unit") or "")
                    qty_val = str(itm.get("quantity") or itm.get("qty") or "0")
                    free_val = str(itm.get("free") if itm.get("free") is not None else (itm.get("free_qty") or "0"))

                    # Stored GRN price fields (no recalculation)
                    pack_price_raw = itm.get("packing_price") or itm.get("pack_price") or ""
                    unit_price_raw = itm.get("unit_price") or itm.get("rate") or pack_price_raw or "0"
                    unit_mrp_raw = itm.get("unit_mrp") or itm.get("mrp") or itm.get("MRP") or itm.get("retail_price") or itm.get("max_retail_price") or "0"
                    pack_mrp_raw = itm.get("pack_mrp") or itm.get("max_packing_mrp") or itm.get("packing_mrp") or ""
                    unit_cost_raw = itm.get("purchase_cost_display") or itm.get("unit_cost") or itm.get("purchase_cost") or unit_price_raw
                    tot_cost_raw = itm.get("purchase_cost") or itm.get("total_purchase_cost") or ""

                    cst_val = itm.get("cst_amt") or itm.get("cgst_amt") or itm.get("CGST_Amt") or "0.00"
                    tps_val = itm.get("tps_amt") or itm.get("sgst_amt") or itm.get("SGST_Amt") or "0.00"
                    selling_val = itm.get("selling_price") or itm.get("selling_rate") or itm.get("sellingratrcal") or ""
                    margin_val = itm.get("margin") or ""

                    p_rate_fmt = _safe_fmt(unit_price_raw)
                    packing_price_fmt = _safe_fmt(pack_price_raw, fallback="") if pack_price_raw else ""
                    mrp_fmt = _safe_fmt(unit_mrp_raw)
                    pack_mrp_fmt = _safe_fmt(pack_mrp_raw, fallback="") if pack_mrp_raw else ""
                    p_cost_fmt = _safe_fmt(unit_cost_raw)
                    tot_cost_fmt = _safe_fmt(tot_cost_raw, fallback="") if tot_cost_raw else ""
                    cst_fmt = _safe_fmt(cst_val)
                    tps_fmt = _safe_fmt(tps_val)
                    selling_fmt = _safe_fmt(selling_val, fallback="") if selling_val else ""
                    margin_fmt = _safe_fmt(margin_val, fallback="") if margin_val else ""

                    p_cst_val = str(itm.get("p_cst") or itm.get("purchase_cst") or itm.get("cgst_percent") or itm.get("CGST_Percentage") or "0")
                    p_tps_val = str(itm.get("p_tps") or itm.get("purchase_tps") or itm.get("sgst_percent") or itm.get("SGST_Percentage") or "0")
                    raw_tax_rate = itm.get("purchase_tax_rate")
                    if raw_tax_rate is not None and str(raw_tax_rate).strip() != "":
                        try:
                            tot_tax = float(raw_tax_rate)
                        except (ValueError, TypeError):
                            tot_tax = 0.0
                    else:
                        try:
                            cgst_f = float(p_cst_val)
                        except (ValueError, TypeError):
                            cgst_f = 0.0
                        try:
                            sgst_f = float(p_tps_val)
                        except (ValueError, TypeError):
                            sgst_f = 0.0
                        tot_tax = cgst_f + sgst_f
                    tax_disp = f"{int(tot_tax) if tot_tax.is_integer() else round(tot_tax, 2)}%" if tot_tax > 0 else "0%"

                    s_cgst_val = str(itm.get("selling_cgst_percent") or itm.get("s_cgst") or itm.get("selling_cst") or "0")
                    s_sgst_val = str(itm.get("selling_sgst_percent") or itm.get("s_sgst") or itm.get("selling_tps") or "0")
                    raw_selling_tax = itm.get("selling_tax_rate")
                    if raw_selling_tax is not None and str(raw_selling_tax).strip() != "":
                        try:
                            s_tot_tax = float(raw_selling_tax)
                        except (ValueError, TypeError):
                            s_tot_tax = 0.0
                    else:
                        try:
                            s_cgst_f = float(s_cgst_val)
                        except (ValueError, TypeError):
                            s_cgst_f = 0.0
                        try:
                            s_sgst_f = float(s_sgst_val)
                        except (ValueError, TypeError):
                            s_sgst_f = 0.0
                        s_tot_tax = s_cgst_f + s_sgst_f
                    selling_tax_disp = f"{int(s_tot_tax) if s_tot_tax.is_integer() else round(s_tot_tax, 2)}%" if s_tot_tax > 0 else ""

                    type_val = g.get("purchase_category") or g.get("grn_type") or "MEDICINE PURCHASE"
                    if not type_val or type_val.lower() == "grn":
                        if grn_no.upper().startswith("OP/"):
                            type_val = "OP PHARMACY"
                        elif grn_no.upper().startswith("IP/"):
                            type_val = "IP PHARMACY"

                    all_records.append({
                        "ref": grn_no,
                        "draft_no": g.get("draft_number") or "",
                        "invoice_no": str(g.get("invoice_no") or "").strip(),
                        "p_date": p_date_str,
                        "p_date_sort": p_date_sort,
                        "supplier_id": str(vid or ""),
                        "supplier": vname,
                        "unit": unit_val,
                        "quantity": qty_val,
                        "batch": batch_no,
                        "p_rate": p_rate_fmt,
                        "packing_price": packing_price_fmt,
                        "mrp": mrp_fmt,
                        "pack_mrp": pack_mrp_fmt,
                        "p_cost": p_cost_fmt,
                        "total_purchase_cost": tot_cost_fmt,
                        "inv_date": inv_date_str,
                        "order_number": g.get("po_number") or g.get("order_number") or "",
                        "type": type_val,
                        "expiry": exp or "—",
                        "packing": str(packing_raw),
                        "free": free_val,
                        "p_cst": p_cst_val,
                        "p_tps": p_tps_val,
                        "tax_percent": tax_disp,
                        "total_tax": tax_disp,
                        "selling_cgst": s_cgst_val,
                        "selling_sgst": s_sgst_val,
                        "selling_tax_percent": selling_tax_disp,
                        "cst": cst_fmt,
                        "tps": tps_fmt,
                        "sellingratrcal": selling_fmt,
                        "margin": margin_fmt,
                    })

        # Sort descending by purchase date
        all_records.sort(key=lambda r: r.get("p_date_sort") or "", reverse=True)

        # Filter by supplier if requested
        filtered = all_records
        if supplier_filter and str(supplier_filter).strip().upper() not in ["ALL", ""]:
            s_up = str(supplier_filter).strip().upper()
            filtered = [
                r for r in all_records
                if str(r.get("supplier_id")).strip() == str(supplier_filter).strip()
                or str(r.get("supplier")).strip().upper() == s_up
            ]

        total_records = len(filtered)
        import math
        total_pages = max(1, math.ceil(total_records / page_size))
        start = (page - 1) * page_size
        paged = filtered[start:start + page_size]

        unique_suppliers = sorted(
            [{"vendor_id": k, "name": v} for k, v in suppliers_set.items() if v and v != "—"],
            key=lambda x: x["name"]
        )

        return Response({
            "success": True,
            "total_records": total_records,
            "total_pages": total_pages,
            "current_page": page,
            "page_size": page_size,
            "suppliers": unique_suppliers,
            "records": paged,
        })

    except Exception as e:
        logger.error("[pharmacy_item_purchase_history] %s", e, exc_info=True)
        return Response({"success": False, "error": str(e)}, status=500)


@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def outlet_stock_list(request):
    """
    List current pharmacy stock & available batches by outlet (IP, OP, Drug Purchase)
    with medicine name, batch, HSN, available stock, MRP, taxable amount, CGST/SGST % and amounts.
    """
    try:
        outlet_param = str(request.GET.get("outlet_code") or "ALL").strip().upper()
        stock_filter = str(request.GET.get("stock_filter") or "available").strip().lower()
        search_q = str(request.GET.get("search") or "").strip()
        item_id_param = str(request.GET.get("item_id") or "").strip()
        page = max(1, int(request.GET.get("page", 1)))
        page_size = min(500, max(1, int(request.GET.get("page_size", 50))))

        _, db = get_hms_db()

        outlet_names = {
            "OLET001": "IP PHARMACY",
            "OLET002": "OP PHARMACY",
            "OLET006": "DRUG PURCHASE",
        }
        for o in db["hospital_outlets"].find(
            {"outlet_code": {"$in": ["OLET001", "OLET002", "OLET006"]}},
            {"outlet_code": 1, "outlet_name": 1, "_id": 0},
        ):
            oc = str(o.get("outlet_code") or "").strip().upper()
            if oc and o.get("outlet_name"):
                outlet_names[oc] = str(o["outlet_name"]).strip()

        stock_query = {}
        if outlet_param and outlet_param != "ALL":
            stock_query["outlet_code"] = outlet_param
        else:
            stock_query["outlet_code"] = {"$in": ["OLET001", "OLET002", "OLET006"]}

        if item_id_param:
            if item_id_param.isdigit():
                stock_query["item_id"] = {"$in": [int(item_id_param), item_id_param]}
            else:
                stock_query["item_id"] = item_id_param

        if search_q:
            rgx = {"$regex": re.escape(search_q), "$options": "i"}
            matched_items = list(db["hospital_pharmacyitem"].find(
                {"$or": [{"item_name": rgx}, {"hsn": rgx}]},
                {"item_id": 1, "_id": 0},
            ))
            matched_iids = []
            for m in matched_items:
                iid = m.get("item_id")
                if iid is not None:
                    matched_iids.append(iid)
                    matched_iids.append(str(iid))
            or_search = [
                {"batch_number": rgx},
                {"grn_number": rgx},
            ]
            if matched_iids:
                or_search.append({"item_id": {"$in": matched_iids}})
            if search_q.isdigit():
                or_search.append({"item_id": {"$in": [int(search_q), search_q]}})
            stock_query["$or"] = or_search

        projection = {
            "_id": 0,
            "stock_id": 1,
            "outlet_code": 1,
            "item_id": 1,
            "batch_number": 1,
            "expiry_date": 1,
            "grn_number": 1,
            "mrp": 1,
            "Selling_Price": 1,
            "selling_price": 1,
            "total_stock": 1,
            "sold_quantity": 1,
            "transferred_out_quantity": 1,
            "grn_return_quantity": 1,
            "blocked_quantity": 1,
            "sales_return_quantity": 1,
            "CGST_Percentage": 1,
            "SGST_Percentage": 1,
            "CGST_Amt": 1,
            "SGST_Amt": 1,
            "cgst_percent": 1,
            "sgst_percent": 1,
            "cgst_amt": 1,
            "sgst_amt": 1,
        }
        raw_stocks = list(db["hospital_pharmacystock"].find(stock_query, projection))

        # Prefetch item_name & hsn from hospital_pharmacyitem
        item_ids_all = []
        for s in raw_stocks:
            iid = s.get("item_id")
            if iid is not None:
                item_ids_all.append(iid)
                item_ids_all.append(str(iid))
        item_map = {}
        if item_ids_all:
            for p in db["hospital_pharmacyitem"].find(
                {"item_id": {"$in": list(set(item_ids_all))}},
                {"item_id": 1, "item_name": 1, "hsn": 1, "_id": 0},
            ):
                item_map[str(p.get("item_id"))] = p

        def _num(val, default=0.0):
            if val is None or val == "":
                return default
            try:
                return float(str(val))
            except (ValueError, TypeError):
                return default

        records = []
        total_avail_qty = 0.0
        total_taxable_val = 0.0
        total_mrp_val = 0.0

        for s in raw_stocks:
            tot = _num(s.get("total_stock"))
            sold = _num(s.get("sold_quantity"))
            trans = _num(s.get("transferred_out_quantity"))
            grn_ret = _num(s.get("grn_return_quantity"))
            blk = _num(s.get("blocked_quantity"))
            s_ret = _num(s.get("sales_return_quantity"))
            avail = round(tot - sold - trans - grn_ret - blk + s_ret, 2)

            if stock_filter == "available" and avail <= 0:
                continue
            if stock_filter == "zero" and avail > 0:
                continue

            iid_str = str(s.get("item_id") or "")
            p_info = item_map.get(iid_str) or {}
            item_name = str(p_info.get("item_name") or f"Item #{iid_str}").strip()
            hsn = str(p_info.get("hsn") or "—").strip() or "—"

            mrp = round(_num(s.get("mrp")), 2)
            taxable = round(_num(s.get("Selling_Price") if s.get("Selling_Price") is not None else s.get("selling_price")), 2)
            cgst_pct = round(_num(s.get("CGST_Percentage") if s.get("CGST_Percentage") is not None else s.get("cgst_percent")), 2)
            sgst_pct = round(_num(s.get("SGST_Percentage") if s.get("SGST_Percentage") is not None else s.get("sgst_percent")), 2)
            cgst_amt = round(_num(s.get("CGST_Amt") if s.get("CGST_Amt") is not None else s.get("cgst_amt")), 2)
            sgst_amt = round(_num(s.get("SGST_Amt") if s.get("SGST_Amt") is not None else s.get("sgst_amt")), 2)

            exp = s.get("expiry_date")
            exp_str = exp.strftime("%m/%Y") if hasattr(exp, "strftime") else (str(exp)[:7] if exp else "—")

            oc = str(s.get("outlet_code") or "").strip().upper()
            if avail > 0:
                total_avail_qty += avail
                total_taxable_val += taxable * avail
                total_mrp_val += mrp * avail

            records.append({
                "stock_id": s.get("stock_id"),
                "outlet_code": oc,
                "outlet_name": outlet_names.get(oc, oc),
                "item_id": s.get("item_id"),
                "item_name": item_name,
                "hsn": hsn,
                "batch_number": str(s.get("batch_number") or "—").strip(),
                "expiry_date": exp_str,
                "grn_number": str(s.get("grn_number") or "—").strip(),
                "available_stock": int(avail) if avail.is_integer() else avail,
                "total_stock": int(tot) if tot.is_integer() else tot,
                "mrp": mrp,
                "taxable_amount": taxable,
                "cgst_percent": cgst_pct,
                "sgst_percent": sgst_pct,
                "cgst_amount": cgst_amt,
                "sgst_amount": sgst_amt,
            })

        records.sort(key=lambda r: (r["item_name"].upper(), r["outlet_code"], r["batch_number"]))

        total_records = len(records)
        import math
        total_pages = max(1, math.ceil(total_records / page_size))
        start = (page - 1) * page_size
        paged = records[start:start + page_size]

        return Response({
            "success": True,
            "total_records": total_records,
            "total_pages": total_pages,
            "current_page": page,
            "page_size": page_size,
            "summary": {
                "total_batches": total_records,
                "total_available_qty": int(total_avail_qty) if total_avail_qty.is_integer() else round(total_avail_qty, 2),
                "total_taxable_value": round(total_taxable_val, 2),
                "total_mrp_value": round(total_mrp_val, 2),
            },
            "records": paged,
        })
    except Exception as e:
        logger.error("[outlet_stock_list] %s", e, exc_info=True)
        return Response({"success": False, "error": str(e)}, status=500)
