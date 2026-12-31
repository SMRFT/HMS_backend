from django.shortcuts import render
from rest_framework.response import Response
from django.http import JsonResponse
from rest_framework import status
from pymongo import MongoClient
from django.utils.timezone import now
from rest_framework.parsers import MultiPartParser, FormParser
from bson import Decimal128, ObjectId
from datetime import datetime, date
from decimal import Decimal, InvalidOperation
from django.utils import timezone
import re
import logging
import json
import os
import ast
from collections import OrderedDict
from typing import Any
from rest_framework.decorators import api_view, permission_classes, parser_classes
from django.views.decorators.csrf import csrf_exempt

# Auth/permissions
from pyauth.auth import HasRoleAndDataPermission

# Logger setup
logger = logging.getLogger(__name__)

from ..models import PharmacyStock, StockTransfer, PharmacyItem
from ..serializers import StockTransferSerializer, PharmacyStockSerializer


# ─────────────────────────────────────────────────────────────────────────────
# SAFE HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def _dec(value, default="0.00"):
    """
    Safely convert any value coming out of a Djongo/MongoDB query to Decimal.
    Handles bson.Decimal128, {"$numberDecimal": "x"}, plain strings, int/float, None.
    """
    try:
        if value in (None, "", "None"):
            return Decimal(default)
        if hasattr(value, "to_decimal"):
            return value.to_decimal()
        if isinstance(value, dict) and "$numberDecimal" in value:
            return Decimal(str(value["$numberDecimal"]))
        cleaned = (
            str(value).strip()
            .replace("\u201c", "").replace("\u201d", "")
            .replace('"', "").replace("'", "").replace(",", "")
        )
        if cleaned in ("", "None"):
            cleaned = default
        return Decimal(cleaned)
    except (InvalidOperation, Exception):
        return Decimal(default)


def _int(value, default=0):
    """Decimal128-safe integer conversion."""
    try:
        return int(_dec(value, str(default)))
    except Exception:
        return default


def _to_mongo_datetime(val):
    """Ensure date/datetime object is safe for PyMongo BSON encoding (datetime.datetime or None)."""
    if val in (None, "", "None"):
        return None
    if isinstance(val, datetime):
        return val
    if isinstance(val, date):
        return datetime.combine(val, datetime.min.time())
    if isinstance(val, str) and val.strip():
        s = val.strip().replace("Z", "+00:00")
        try:
            return datetime.fromisoformat(s)
        except Exception:
            try:
                return datetime.strptime(s[:10], "%Y-%m-%d")
            except Exception:
                return None
    return None


# ─── Financial year + ref-number ─────────────────────────────────────────────

from .mongo_utils import get_hms_db, paginate_queryset, paginate_mongo_query, clean_doc, clean_docs, apply_date_filter
from pymongo import ASCENDING, DESCENDING
from django.db.models import Q


# ─── Financial year + ref-number ─────────────────────────────────────────────

def _current_fin_year():
    today = datetime.today()
    from_yr = today.year if today.month >= 4 else today.year - 1
    return f"{str(from_yr)[-2:]}{str(from_yr + 1)[-2:]}"


def _next_transfer_ref_number():
    """
    Generates the next sequential transfer_ref_number for the current
    financial year.  Format: YYZZ/000001
    """
    prefix = f"{_current_fin_year()}/"
    client, hms_db = get_hms_db()
    top_doc = list(hms_db["hospital_stocktransfer"].find(
        {"transfer_ref_number": {"$regex": f"^{prefix}"}},
        {"transfer_ref_number": 1}
    ).sort("transfer_ref_number", DESCENDING).limit(1))
    max_seq = 0
    if top_doc:
        try:
            seq = int(str(top_doc[0].get("transfer_ref_number", "")).split("/")[-1])
            if seq > max_seq:
                max_seq = seq
        except (ValueError, IndexError):
            pass
    return f"{prefix}{str(max_seq + 1).zfill(6)}"


# ─────────────────────────────────────────────────────────────────────────────
# ACTIVE OUTLETS  (only real outlets — Drug Purchase is frontend-only concept)
# ─────────────────────────────────────────────────────────────────────────────

@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def get_active_stock_outlets(request):
    """
    Returns all outlets where is_stock_outlet=True and is_active=True.
    Drug Purchase is NOT in the DB — it is represented by outlet_code="" on frontend.
    """
    try:
        client, hms_db = get_hms_db()
        outlets = list(hms_db["hospital_outlets"].find(
            {"is_stock_outlet": True, "is_active": True},
            {"_id": 0}
        ))
        return Response({"success": True, "data": clean_docs(outlets)})
    except Exception as e:
        return Response({"success": False, "error": str(e)}, status=500)


@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def get_stocktransfer_departments(request):
    """
    Returns departments from hospital_stocktransfer_department.
    Optional query params:
      dept_type: 'ip' (filters is_ipstock_dept=True) or 'op' (filters is_opstock_dept=True)
    """
    try:
        client, hms_db = get_hms_db()
        dept_type = request.query_params.get("dept_type", "").strip().lower()
        filter_q = {"is_active": True}
        if dept_type == "ip":
            filter_q["is_ipstock_dept"] = True
        elif dept_type == "op":
            filter_q["is_opstock_dept"] = True

        docs = list(hms_db["hospital_stocktransfer_department"].find(
            filter_q,
            {"_id": 0}
        ))
        return Response({"success": True, "data": clean_docs(docs)})
    except Exception as e:
        return Response({"success": False, "error": str(e)}, status=500)



# ─────────────────────────────────────────────────────────────────────────────
# ITEM PARSING / ENRICHMENT HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def parse_transfer_items(raw_items):
    if not raw_items:
        return []

    if isinstance(raw_items, list):
        return raw_items

    if isinstance(raw_items, dict):
        return [raw_items]

    if isinstance(raw_items, str):
        raw_items = raw_items.strip()
        try:
            parsed = json.loads(raw_items)
            if isinstance(parsed, list):
                return parsed
            if isinstance(parsed, dict):
                return [parsed]
        except Exception:
            pass

        try:
            from collections import OrderedDict
            parsed = eval(raw_items, {"OrderedDict": OrderedDict})
            final_items = []
            if isinstance(parsed, list):
                for row in parsed:
                    if isinstance(row, OrderedDict):
                        final_items.append(dict(row))
                    elif isinstance(row, dict):
                        final_items.append(row)
                    elif isinstance(row, list):
                        final_items.append(dict(row))
                return final_items
            elif isinstance(parsed, OrderedDict):
                return [dict(parsed)]
        except Exception:
            pass

    return []


def enrich_items_with_medicine_name(items, hospital_code, branch_code):
    if not items:
        return []

    client, hms_db = get_hms_db()

    item_ids = list({_int(it.get("item_id")) for it in items if it.get("item_id") is not None})
    stock_ids = list({_int(it.get("stock_id")) for it in items if it.get("stock_id") is not None})

    item_map = {}
    if item_ids:
        for p in hms_db["hospital_pharmacyitem"].find({"item_id": {"$in": item_ids}}, {"item_id": 1, "item_name": 1}):
            item_map[int(p.get("item_id"))] = p.get("item_name", "")

    stock_map = {}
    if stock_ids:
        for s in hms_db["hospital_pharmacystock"].find({"stock_id": {"$in": stock_ids}}, {"stock_id": 1, "expiry_date": 1, "Selling_Price": 1, "selling_price": 1, "mrp": 1, "batch_number": 1}):
            sid = _int(s.get("stock_id"))
            stock_map[sid] = {
                "expiry_date": s.get("expiry_date"),
                "selling_price": float(_dec(s.get("Selling_Price") or s.get("selling_price") or s.get("mrp") or 0)),
                "batch_number": str(s.get("batch_number", "") or ""),
            }

    enriched = []
    for item in items:
        if isinstance(item, OrderedDict):
            item = dict(item)
        item_id = _int(item.get("item_id", 0))
        stock_id = _int(item.get("stock_id", 0))
        qty = _int(item.get("transferred_out_quantity", item.get("transfer_quantity", 0)))
        stock_info = stock_map.get(stock_id, {})

        direct_name = str(item.get("item_name") or "").strip()
        item_name = direct_name or item_map.get(item_id, f"Item #{item_id}")

        direct_sp = item.get("Selling_Price") or item.get("selling_price")
        sp = float(_dec(direct_sp)) if direct_sp is not None and str(direct_sp) != "" else stock_info.get("selling_price", 0)

        direct_exp = item.get("expiry_date")
        exp_date = direct_exp if direct_exp else stock_info.get("expiry_date")

        enriched.append({
            "stock_id": stock_id,
            "item_id": item_id,
            "item_name": item_name,
            "batch_number": item.get("batch_number", stock_info.get("batch_number", "")),
            "expiry_date": exp_date,
            "Selling_Price": sp,
            "transferred_out_quantity": qty,
        })

    return enriched


def _enrich_transfers_batch(transfer_list: list, hospital_code: str, branch_code: str) -> list:
    if not transfer_list:
        return transfer_list
    try:
        _, hms_db = get_hms_db()
        outlets = {
            o["outlet_code"]: o.get("outlet_name", "")
            for o in hms_db["hospital_outlets"].find({}, {"outlet_code": 1, "outlet_name": 1})
        }
        depts = {
            d["department_id"]: d.get("department_name", "")
            for d in hms_db["hospital_stocktransfer_department"].find({}, {"department_id": 1, "department_name": 1})
        }
    except Exception:
        outlets = {}
        depts = {}

    for row in transfer_list:
        raw_items = row.get("items", [])
        parsed_items = parse_transfer_items(raw_items)
        row["items"] = enrich_items_with_medicine_name(parsed_items, hospital_code, branch_code)
        from_code = row.get("outlet_code", "")
        to_code = row.get("to_outlet", "")
        row["from_outlet"] = from_code
        row["from_outlet_name"] = outlets.get(from_code, from_code)
        row["to_outlet_name"] = depts.get(to_code) or outlets.get(to_code, to_code)
    return transfer_list


# ─────────────────────────────────────────────────────────────────────────────
# PHARMACY STOCK VIEW
# GET params: item_id, outlet_code, search (item_name prefix)
# Drug Purchase: outlet_code="" (stocks with no outlet_code)
# ─────────────────────────────────────────────────────────────────────────────
@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def pharmacy_stock_view(request, pk=None):

    if request.method == "GET":
        if pk:
            try:
                stock = PharmacyStock.objects.get(stock_id=_int(pk))
                return Response(PharmacyStockSerializer(stock).data)
            except PharmacyStock.DoesNotExist:
                return Response({"error": "Stock record not found"}, status=404)

        try:
            hospital_code = (
                request.data.get("auth-hospital-code") or
                request.headers.get("auth-hospital-code") or "system"
            )
            branch_code = (
                request.data.get("auth-branch-code") or
                request.headers.get("Branch-Code") or "system"
            )

            grn_number        = request.query_params.get("grn_number")
            item_id           = request.query_params.get("item_id")
            outlet_code_param = request.query_params.get("outlet_code", None)
            search            = request.query_params.get("search", "").strip()

            filter_q = {}
            if hospital_code and hospital_code != "system":
                filter_q["hospital_code"] = hospital_code
            if branch_code and branch_code != "system":
                filter_q["branch_code"] = branch_code

            if grn_number:
                filter_q["grn_number"] = grn_number
            if item_id:
                filter_q["item_id"] = _int(item_id)

            if outlet_code_param is not None:
                if outlet_code_param in ("", "None", "null", "system", "OLET006"):
                    filter_q["$or"] = [{"outlet_code": ""}, {"outlet_code": None}, {"outlet_code": "OLET006"}]
                else:
                    filter_q["outlet_code"] = outlet_code_param

            client, hms_db = get_hms_db()
            if search:
                clean_s = re.escape(search.strip())
                item_q = {
                    "is_active": True,
                    "item_name": {"$regex": f"^{clean_s}", "$options": "i"}
                }
                if hospital_code and hospital_code != "system":
                    item_q["hospital_code"] = hospital_code
                if branch_code and branch_code != "system":
                    item_q["branch_code"] = branch_code

                matching_docs = list(hms_db["hospital_pharmacyitem"].find(
                    item_q,
                    {"item_id": 1}
                ).limit(100))
                matching_ids = [d["item_id"] for d in matching_docs if "item_id" in d]
                if not matching_ids:
                    return Response({
                        "success": True, "count": 0, "total_records": 0, "total_pages": 1,
                        "current_page": 1, "page_size": 10, "has_next": False, "has_previous": False,
                        "data": [], "results": []
                    })
                filter_q["item_id"] = {"$in": matching_ids}

            # Enrich helper
            def _enrich_stocks(stock_docs):
                if not stock_docs:
                    return stock_docs
                iids = list({s.get("item_id") for s in stock_docs if s.get("item_id") is not None})
                imap = {}
                if iids:
                    for itm in hms_db["hospital_pharmacyitem"].find({"item_id": {"$in": iids}}, {"item_id": 1, "item_name": 1}):
                        imap[itm.get("item_id")] = itm.get("item_name", "")

                enriched = []
                for row in stock_docs:
                    iid = row.get("item_id")
                    row["item_name"]                = str(imap.get(iid, f"Item #{iid}")).upper()
                    row["mrp"]                      = str(_dec(row.get("mrp", 0)))
                    row["Selling_Price"]            = str(_dec(
                        row.get("Selling_Price") or row.get("selling_price") or row.get("mrp") or 0
                    ))
                    row["CGST_Percentage"]          = str(_dec(row.get("CGST_Percentage", 0)))
                    row["SGST_Percentage"]          = str(_dec(row.get("SGST_Percentage", 0)))
                    row["CGST_Amt"]                 = str(_dec(row.get("CGST_Amt", 0)))
                    row["SGST_Amt"]                 = str(_dec(row.get("SGST_Amt", 0)))
                    t_stock = float(_dec(row.get("total_stock", 0)))
                    s_qty   = float(_dec(row.get("sold_quantity", 0)))
                    to_qty  = float(_dec(row.get("transferred_out_quantity", 0)))
                    grn_ret = float(_dec(row.get("grn_return_quantity", 0)))
                    blk_qty = float(_dec(row.get("blocked_quantity", 0)))
                    sr_qty  = float(_dec(row.get("sales_return_quantity", 0)))

                    row["total_stock"]              = int(t_stock) if t_stock.is_integer() else round(t_stock, 2)
                    row["sold_quantity"]            = int(s_qty) if s_qty.is_integer() else round(s_qty, 2)
                    row["transferred_out_quantity"] = int(to_qty) if to_qty.is_integer() else round(to_qty, 2)
                    row["grn_return_quantity"]      = int(grn_ret) if grn_ret.is_integer() else round(grn_ret, 2)
                    row["blocked_quantity"]         = int(blk_qty) if blk_qty.is_integer() else round(blk_qty, 2)
                    row["sales_return_quantity"]    = int(sr_qty) if sr_qty.is_integer() else round(sr_qty, 2)

                    # Pharmacy available stock formula:
                    # total_stock - sold_quantity - transferred_out_quantity - grn_return_quantity - blocked_quantity + sales_return_quantity
                    avail = max(0.0, t_stock - s_qty - to_qty - grn_ret - blk_qty + sr_qty)
                    avail_val = int(avail) if avail.is_integer() else round(avail, 2)
                    row["available_qty"] = avail_val
                    row["available_stock"] = avail_val
                    enriched.append(row)
                enriched.sort(key=lambda x: str(x.get("item_name") or "").upper())
                return enriched

            return Response(paginate_mongo_query(
                "hospital_pharmacystock",
                filter_q,
                sort=[("stock_id", DESCENDING)],
                request=request,
                enrich_fn=_enrich_stocks
            ))

        except Exception as e:
            logger.error(f"[pharmacy_stock_view] Unhandled error: {e}", exc_info=True)
            return Response({"error": str(e)}, status=500)


# ─────────────────────────────────────────────────────────────────────────────
# STOCK TRANSFER VIEW
# ─────────────────────────────────────────────────────────────────────────────

@api_view(["GET", "POST", "PUT"])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def stock_transfer_view(request, pk=None):

    request_data = request.data if hasattr(request, "data") else request.POST

    # ── Read auth context ─────────────────────────────────────────────────────
    hospital_code = (
        request_data.get("auth-hospital-code")
        or request.headers.get("auth-hospital-code")
        or "system"
    )
    branch_code = (
        request_data.get("auth-branch-code")
        or request.headers.get("auth-branch-code")
        or request.headers.get("Branch-Code")
        or "system"
    )
    raw_outlet = (
        request_data.get("auth-outlet-code")
        or request.headers.get("auth-outlet-code")
        or request.headers.get("Outlet-Code")
        or ""
    )
    # Normalize: treat "null", "None", "system" as Drug Purchase (empty string)
    outlet_code = "" if raw_outlet in ("", "null", "None", "system") else raw_outlet

    user_id = (
        request_data.get("auth-user-id")
        or request.headers.get("auth-user-id")
        or "system"
    )

    is_drug_purchase = (outlet_code in ("", "OLET006"))

    # ─────────────────────────────────────────────────────────────────────────
    # GET
    # ─────────────────────────────────────────────────────────────────────────
    if request.method == "GET":
        # ── SINGLE RECORD ─────────────────────────────────────────────────────
        if pk:
            try:
                st_q = Q(transfer_ref_number=pk)
                if hospital_code and hospital_code != "system":
                    st_q &= Q(hospital_code=hospital_code)
                if branch_code and branch_code != "system":
                    st_q &= Q(branch_code=branch_code)
                st = StockTransfer.objects.get(st_q)
                data = StockTransferSerializer(st).data
                raw_items = data.get("items", [])
                parsed_items = parse_transfer_items(raw_items)
                data["items"] = enrich_items_with_medicine_name(parsed_items, hospital_code, branch_code)
                data["from_outlet"] = data.get("outlet_code", "")
                return Response({"success": True, "data": data})
            except StockTransfer.DoesNotExist:
                return Response({"success": False, "error": "Transfer not found"}, status=404)

        # ── LIST RECORDS ──────────────────────────────────────────────────────
        filter_q = {}
        if hospital_code and hospital_code != "system":
            filter_q["hospital_code"] = hospital_code
        if branch_code and branch_code != "system":
            filter_q["branch_code"] = branch_code

        ref_number = request.GET.get("transfer_ref_number", "").strip()
        if ref_number:
            filter_q["transfer_ref_number"] = ref_number

        transfer_type = (
            request.GET.get("transfer_type")
            or request.GET.get("type")
            or request.GET.get("tab")
            or ""
        ).strip().lower()
        filter_outlet = (
            request.GET.get("filter_outlet")
            or request.GET.get("outlet")
            or ""
        ).strip()
        status_filter = (
            request.GET.get("status")
            or request.GET.get("is_verified")
            or ""
        ).strip()

        and_clauses = []

        # 1. Transfer direction filtering (created vs requested vs all)
        if transfer_type == "created":
            # Transfers created by this outlet (outgoing / sender)
            if is_drug_purchase:
                and_clauses.append({"outlet_code": {"$in": ["", None, "OLET006"]}})
            elif outlet_code:
                and_clauses.append({"outlet_code": outlet_code})
            if filter_outlet and filter_outlet.lower() != "all":
                and_clauses.append({"to_outlet": filter_outlet})
        elif transfer_type == "requested":
            # Transfers requested/destined to this outlet (incoming / receiver)
            if is_drug_purchase:
                and_clauses.append({"to_outlet": {"$in": ["", None, "OLET006"]}})
            elif outlet_code:
                and_clauses.append({"to_outlet": outlet_code})
            if filter_outlet and filter_outlet.lower() != "all":
                if filter_outlet in ("", "OLET006"):
                    and_clauses.append({"outlet_code": {"$in": ["", None, "OLET006"]}})
                else:
                    and_clauses.append({"outlet_code": filter_outlet})
        else:
            # All transfers involving this outlet (either as sender or receiver)
            if is_drug_purchase:
                and_clauses.append({
                    "$or": [
                        {"to_outlet": {"$in": ["", None, "OLET006"]}},
                        {"outlet_code": {"$in": ["", None, "OLET006"]}}
                    ]
                })
            elif outlet_code:
                and_clauses.append({
                    "$or": [{"outlet_code": outlet_code}, {"to_outlet": outlet_code}]
                })
            if filter_outlet and filter_outlet.lower() != "all":
                and_clauses.append({
                    "$or": [{"outlet_code": filter_outlet}, {"to_outlet": filter_outlet}]
                })

        if status_filter and status_filter.lower() != "all":
            and_clauses.append({"is_verified": status_filter})

        client, hms_db = get_hms_db()

        search = request.GET.get("search", "").strip()
        if search:
            reg = {"$regex": re.escape(search), "$options": "i"}
            search_or = [
                {"transfer_ref_number": reg},
                {"is_verified": reg},
                {"remarks": reg},
                {"outlet_code": reg},
                {"to_outlet": reg},
                {"items": reg},
                {"items.item_name": reg},
                {"items.medicine_name": reg},
                {"items.batch_number": reg},
            ]
            # Also match transfers whose items only store item_id by resolving medicine names from PharmacyItem
            matched_items = list(hms_db["hospital_pharmacyitem"].find(
                {"$or": [{"item_name": reg}, {"brand_name": reg}]},
                {"item_id": 1, "_id": 0}
            ).limit(50))
            id_variants = []
            id_strs = []
            for mi in matched_items:
                iid = mi.get("item_id")
                if iid is None or str(iid).strip() == "":
                    continue
                s_id = str(iid).strip()
                id_strs.append(s_id)
                id_variants.append(s_id)
                if s_id.isdigit():
                    id_variants.append(int(s_id))
            if id_variants:
                search_or.append({"items.item_id": {"$in": id_variants}})
                id_alt = "|".join(re.escape(x) for x in set(id_strs))
                search_or.append({"items": {"$regex": f'"item_id"\\s*:\\s*"?(?:{id_alt})"?(?:\\s*,|\\s*\\}})'}})
            and_clauses.append({"$or": search_or})

        if and_clauses:
            if len(and_clauses) == 1:
                filter_q.update(and_clauses[0])
            else:
                filter_q["$and"] = and_clauses

        filter_q = apply_date_filter(filter_q, request, "created_date")

        # ── Calculate tab counts for both categories ──────────────────────────
        base_count_q = {}
        if hospital_code and hospital_code != "system":
            base_count_q["hospital_code"] = hospital_code
        if branch_code and branch_code != "system":
            base_count_q["branch_code"] = branch_code
        base_count_q = apply_date_filter(base_count_q, request, "created_date")

        created_count_q = dict(base_count_q)
        requested_count_q = dict(base_count_q)

        if is_drug_purchase:
            created_count_q["outlet_code"] = {"$in": ["", None, "OLET006"]}
            requested_count_q["to_outlet"] = {"$in": ["", None, "OLET006"]}
        elif outlet_code:
            created_count_q["outlet_code"] = outlet_code
            requested_count_q["to_outlet"] = outlet_code

        created_count = hms_db["hospital_stocktransfer"].count_documents(created_count_q)
        requested_count = hms_db["hospital_stocktransfer"].count_documents(requested_count_q)

        def _enrich_page(data_list):
            return _enrich_transfers_batch(data_list, hospital_code, branch_code)

        paginated_res = paginate_mongo_query(
            "hospital_stocktransfer",
            filter_q,
            sort=[("created_date", DESCENDING)],
            request=request,
            enrich_fn=_enrich_page
        )
        if isinstance(paginated_res, dict):
            paginated_res["created_count"] = created_count
            paginated_res["requested_count"] = requested_count

        return Response(paginated_res)

    # ─────────────────────────────────────────────────────────────────────────
    # POST — Create Draft Transfer
    # ─────────────────────────────────────────────────────────────────────────
    if request.method == "POST":

        data = request_data

        raw_items = data.get("items", [])
        if isinstance(raw_items, str):
            try:
                raw_items = json.loads(raw_items)
            except Exception:
                raw_items = []

        if not raw_items:
            return Response(
                {"success": False, "error": "At least one item is required"},
                status=400,
            )
        
        remarks = str(data.get("remarks", "")).strip()
        if not remarks:
            return Response(
                {"success": False, "error": "Remarks are required"},
                status=400,
            )

        from_outlet = str(data.get("from_outlet") or "").strip()
        to_outlet   = str(data.get("to_outlet")   or "").strip()

        # Both must be explicitly provided (even if empty string for Drug Purchase)
        # But they must differ
        if from_outlet == to_outlet:
            return Response(
                {"success": False, "error": "From Outlet and To Outlet must be different"},
                status=400,
            )

        from django.db.models import Q

        stock_ids = [int(i.get("stock_id")) for i in raw_items if str(i.get("stock_id", "")).isdigit()]
        item_ids = [int(i.get("item_id")) for i in raw_items if str(i.get("item_id", "")).isdigit()]

        filter_q = Q()
        if stock_ids:
            filter_q |= Q(stock_id__in=stock_ids)
        if item_ids:
            filter_q |= Q(item_id__in=item_ids)

        if hospital_code and hospital_code != "system":
            filter_q &= Q(hospital_code=hospital_code)
        if branch_code and branch_code != "system":
            filter_q &= Q(branch_code=branch_code)

        candidate_stocks = list(PharmacyStock.objects.filter(filter_q)) if (stock_ids or item_ids) else []
        errors = []
        processed_items = []

        for idx, item in enumerate(raw_items):
            stock_id         = str(item.get("stock_id",         "")).strip()
            item_id          = str(item.get("item_id",          "")).strip()
            batch_number     = str(item.get("batch_number",     "")).strip()
            outlet_code_item = str(item.get("outlet_code") or from_outlet).strip()
            transfer_qty     = _int(item.get("transfer_quantity", 0))

            if transfer_qty <= 0:
                errors.append(f"Item {idx + 1}: transfer_quantity must be > 0")
                continue

            # Find source stock record from candidates
            source = None
            # 1. Primary match: exact stock_id
            if stock_id:
                for s in candidate_stocks:
                    if hospital_code and hospital_code != "system" and str(getattr(s, "hospital_code", "")) != str(hospital_code):
                        continue
                    if branch_code and branch_code != "system" and str(getattr(s, "branch_code", "")) != str(branch_code):
                        continue
                    if str(getattr(s, "stock_id", "")) == stock_id:
                        source = s
                        break

            # 2. Fallback match: item_id + batch_number + outlet
            if source is None:
                for s in candidate_stocks:
                    if hospital_code and hospital_code != "system" and str(getattr(s, "hospital_code", "")) != str(hospital_code):
                        continue
                    if branch_code and branch_code != "system" and str(getattr(s, "branch_code", "")) != str(branch_code):
                        continue

                    row_outlet = str(getattr(s, "outlet_code", "") or "")
                    outlet_matches = (
                        row_outlet == outlet_code_item or
                        (row_outlet in ("", "OLET006") and outlet_code_item in ("", "OLET006"))
                    )
                    if (
                        str(getattr(s, "item_id", "")) == item_id
                        and str(getattr(s, "batch_number", "")).strip() == batch_number
                        and outlet_matches
                    ):
                        source = s
                        break

            if source is None:
                errors.append(
                    f"Item {idx + 1}: stock record not found "
                    f"(item_id={item_id}, batch={batch_number}, outlet='{outlet_code_item}')"
                )
                continue

            t_stock = float(_dec(getattr(source, "total_stock", 0)))
            s_qty   = float(_dec(getattr(source, "sold_quantity", 0)))
            to_qty  = float(_dec(getattr(source, "transferred_out_quantity", 0)))
            grn_ret = float(_dec(getattr(source, "grn_return_quantity", 0)))
            blk_qty = float(_dec(getattr(source, "blocked_quantity", 0)))
            sr_qty  = float(_dec(getattr(source, "sales_return_quantity", 0)))
            avail_calc = max(0.0, t_stock - s_qty - to_qty - grn_ret - blk_qty + sr_qty)
            available  = int(avail_calc) if avail_calc.is_integer() else round(avail_calc, 2)

            if transfer_qty > available:
                errors.append(
                    f"Item {idx + 1}: requested {transfer_qty}, only {available} available"
                )
                continue

            processed_items.append({
                "stock_id":                 _int(getattr(source, "stock_id", 0)),
                "item_id":                  _int(item_id),
                "batch_number":             batch_number,
                "transferred_out_quantity": transfer_qty,
            })

        if errors:
            return Response({"success": False, "error": errors}, status=400)

        actual_hosp = hospital_code if (hospital_code and hospital_code != "system") else None
        actual_branch = branch_code if (branch_code and branch_code != "system") else None
        if not actual_hosp or not actual_branch:
            for s in candidate_stocks:
                if not actual_hosp:
                    actual_hosp = getattr(s, "hospital_code", None)
                if not actual_branch:
                    actual_branch = getattr(s, "branch_code", None)
                if actual_hosp and actual_branch:
                    break

        transfer_payload = {
            "outlet_code":         from_outlet,
            "to_outlet":           to_outlet,
            "transfer_ref_number": _next_transfer_ref_number(),
            "items":               processed_items,
            "is_verified":         "Draft",
            "remarks":             remarks,          # ← NEW
            "hospital_code":       actual_hosp or "SH001",
            "branch_code":         actual_branch or "SHB001",
            "source_deducted":     True,
        }

        serializer = StockTransferSerializer(data=transfer_payload)

        if serializer.is_valid():
            saved = serializer.save(
                created_by        = user_id,
                created_date      = timezone.now(),
                lastmodified_by   = user_id,
                lastmodified_date = timezone.now(),
                source_deducted   = True,
            )

            # ── Deduct transferred_out_quantity from source pharmacy stock ────────
            client, hms_db = get_hms_db()
            for itm in processed_items:
                s_id = _int(itm.get("stock_id", 0))
                q    = _int(itm.get("transferred_out_quantity", 0))
                if s_id and q > 0:
                    src_obj = PharmacyStock.objects.filter(stock_id=s_id).first()
                    curr_out = _int(getattr(src_obj, "transferred_out_quantity", 0)) if src_obj else 0
                    new_out  = curr_out + q
                    PharmacyStock.objects.filter(stock_id=s_id).update(
                        transferred_out_quantity = new_out,
                        lastmodified_by          = user_id,
                        lastmodified_date        = timezone.now(),
                    )
                    if hms_db is not None:
                        hms_db["hospital_pharmacystock"].update_one(
                            {"stock_id": s_id},
                            {"$set": {
                                "transferred_out_quantity": new_out,
                                "lastmodified_by": str(user_id),
                                "lastmodified_date": timezone.now(),
                            }}
                        )

            response_data = StockTransferSerializer(saved).data
            response_data["from_outlet"] = response_data.get("outlet_code", "")

            raw_items_saved = getattr(saved, "items", [])
            parsed_saved    = parse_transfer_items(raw_items_saved)
            response_data["items"] = enrich_items_with_medicine_name(
                parsed_saved, hospital_code, branch_code
            )

            return Response(
                {
                    "success": True,
                    "message": "Stock transfer created as Draft",
                    "data":    response_data,
                },
                status=201,
            )

        return Response({"success": False, "error": serializer.errors}, status=400)


# ─────────────────────────────────────────────────────────────────────────────
# STOCK TRANSFER ACTION  (approve / reject)
# ─────────────────────────────────────────────────────────────────────────────

@api_view(["POST"])
@permission_classes([HasRoleAndDataPermission])
@csrf_exempt
def stock_transfer_action_view(request):
    """
    Body:
        transfer_ref_number : e.g. "2627/000001"
        action              : "approve" | "reject"
    """
    request_data = request.data if hasattr(request, "data") else request.POST

    # ── Auth context ──────────────────────────────────────────────────────────
    hospital_code = (
        request_data.get("auth-hospital-code")
        or request.headers.get("auth-hospital-code")
        or None
    )
    branch_code = (
        request_data.get("auth-branch-code")
        or request.headers.get("auth-branch-code")
        or request.headers.get("Branch-Code")
        or None
    )
    raw_outlet = (
        request_data.get("auth-outlet-code")
        or request.headers.get("auth-outlet-code")
        or request.headers.get("Outlet-Code")
        or ""
    )
    outlet_code = "" if raw_outlet in ("", "null", "None", "system") else raw_outlet
    is_drug_purchase = (outlet_code in ("", "OLET006"))

    user_id = (
        request_data.get("auth-user-id")
        or request.headers.get("auth-user-id")
        or "system"
    )

    pk     = str(request_data.get("transfer_ref_number", "")).strip()
    action = str(request_data.get("action", "")).strip().lower()

    if not pk:
        return Response({"success": False, "error": "transfer_ref_number is required"}, status=400)

    # ── Fetch transfer ────────────────────────────────────────────────────────
    try:
        obj = StockTransfer.objects.get(transfer_ref_number=pk)
    except StockTransfer.DoesNotExist:
        return Response({"success": False, "error": "Transfer not found"}, status=404)

    if hospital_code and hospital_code != "system" and str(getattr(obj, "hospital_code", "")) != str(hospital_code):
        return Response({"success": False, "error": "Transfer not found"}, status=404)
    if branch_code and branch_code != "system" and str(getattr(obj, "branch_code", "")) != str(branch_code):
        return Response({"success": False, "error": "Transfer not found"}, status=404)

    current_status = str(getattr(obj, "is_verified", ""))

    # ── APPROVE / VERIFY ──────────────────────────────────────────────────────
    if action in ("approve", "verify"):

        if current_status in ("Approved", "Verified"):
            return Response({"success": False, "error": "Transfer is already Approved"}, status=400)
        if current_status == "Rejected":
            return Response({"success": False, "error": "Rejected transfers cannot be approved"}, status=403)

        transfer_to_outlet = str(getattr(obj, "to_outlet", "") or "")
        from_outlet        = str(getattr(obj, "outlet_code", "") or "")

        client, hms_db = get_hms_db()
        is_dept_transfer = bool(
            transfer_to_outlet and (
                transfer_to_outlet.startswith("DPT") or
                (hms_db is not None and hms_db["hospital_stocktransfer_department"].find_one({"department_id": transfer_to_outlet}))
            )
        )

        # Permission: Drug Purchase can verify any; real outlet can only verify if they are the recipient
        # For department transfers, originating / issuing outlet can also verify
        norm_outlet = str(outlet_code or "").strip().upper()
        norm_to     = str(transfer_to_outlet or "").strip().upper()
        norm_from   = str(from_outlet or "").strip().upper()

        is_recipient = (norm_outlet == norm_to) or (is_drug_purchase and norm_to in ("", "OLET006")) or not norm_outlet
        if not is_drug_purchase and not is_recipient:
            if not (is_dept_transfer and (norm_outlet == norm_from or not norm_outlet)):
                return Response(
                    {"success": False, "error": "Only the receiving outlet or issuing pharmacy can verify this transfer"},
                    status=403,
                )
        from django.db.models import Q

        transfer_items = getattr(obj, "items", []) or []
        parsed_items   = parse_transfer_items(transfer_items)

        stock_ids = [int(i.get("stock_id")) for i in parsed_items if str(i.get("stock_id", "")).isdigit()]
        item_ids = [int(i.get("item_id")) for i in parsed_items if str(i.get("item_id", "")).isdigit()]

        filter_q = Q()
        if stock_ids:
            filter_q |= Q(stock_id__in=stock_ids)
        if item_ids:
            filter_q |= Q(item_id__in=item_ids)

        if hospital_code and hospital_code != "system":
            filter_q &= Q(hospital_code=hospital_code)
        if branch_code and branch_code != "system":
            filter_q &= Q(branch_code=branch_code)

        candidate_stocks = list(PharmacyStock.objects.filter(filter_q)) if (stock_ids or item_ids) else []
        errors         = []
        source_deducted = getattr(obj, "source_deducted", False)

        curr_stock_id = 0
        if hms_db is not None:
            last_stock = hms_db["hospital_pharmacystock"].find_one(sort=[("id", -1)], projection={"id": 1, "stock_id": 1})
            curr_stock_id = _int(last_stock.get("stock_id", last_stock.get("id", 0))) if last_stock else 0

        for idx, item in enumerate(parsed_items):
            if isinstance(item, OrderedDict):
                item = dict(item)

            stock_id     = str(item.get("stock_id",     "")).strip()
            item_id      = str(item.get("item_id",      "")).strip()
            batch_number = str(item.get("batch_number", "")).strip()
            transfer_qty = _int(item.get("transferred_out_quantity", item.get("transfer_quantity", 0)))

            if transfer_qty <= 0:
                errors.append(f"Item {idx + 1}: invalid transfer quantity")
                continue

            # Find source stock from candidates
            source = None
            # 1. Primary match: exact stock_id
            if stock_id:
                for s in candidate_stocks:
                    if hospital_code and hospital_code != "system" and str(getattr(s, "hospital_code", "")) != str(hospital_code):
                        continue
                    if branch_code and branch_code != "system" and str(getattr(s, "branch_code", "")) != str(branch_code):
                        continue
                    if str(getattr(s, "stock_id", "")) == stock_id:
                        source = s
                        break

            # 2. Fallback match: item_id + batch_number + outlet
            if source is None:
                for s in candidate_stocks:
                    if hospital_code and hospital_code != "system" and str(getattr(s, "hospital_code", "")) != str(hospital_code):
                        continue
                    if branch_code and branch_code != "system" and str(getattr(s, "branch_code", "")) != str(branch_code):
                        continue
                    row_outlet = str(getattr(s, "outlet_code", "") or "")
                    if (
                        str(getattr(s, "item_id", "")) == item_id
                        and str(getattr(s, "batch_number", "")).strip() == batch_number
                        and row_outlet == from_outlet
                    ):
                        source = s
                        break

            if source is None:
                errors.append(
                    f"Item {idx + 1}: source stock not found "
                    f"(item_id={item_id}, batch={batch_number}, outlet='{from_outlet}')"
                )
                continue

            # If not deducted when entered (legacy transfers), deduct now
            if not source_deducted:
                t_stock = float(_dec(getattr(source, "total_stock", 0)))
                s_qty   = float(_dec(getattr(source, "sold_quantity", 0)))
                to_qty  = float(_dec(getattr(source, "transferred_out_quantity", 0)))
                grn_ret = float(_dec(getattr(source, "grn_return_quantity", 0)))
                blk_qty = float(_dec(getattr(source, "blocked_quantity", 0)))
                sr_qty  = float(_dec(getattr(source, "sales_return_quantity", 0)))
                avail_calc = max(0.0, t_stock - s_qty - to_qty - grn_ret - blk_qty + sr_qty)
                available  = int(avail_calc) if avail_calc.is_integer() else round(avail_calc, 2)
                if transfer_qty > available:
                    errors.append(
                        f"Item {idx + 1} (batch={batch_number}): "
                        f"requested {transfer_qty}, only {available} available at approval time"
                    )
                    continue

                new_transferred_out = _int(getattr(source, "transferred_out_quantity", 0)) + transfer_qty
                PharmacyStock.objects.filter(
                    stock_id      = getattr(source, "stock_id", None),
                    hospital_code = hospital_code,
                    branch_code   = branch_code,
                ).update(
                    transferred_out_quantity = new_transferred_out,
                    lastmodified_by          = user_id,
                    lastmodified_date        = timezone.now(),
                )
                if hms_db is not None:
                    hms_db["hospital_pharmacystock"].update_one(
                        {"stock_id": _int(getattr(source, "stock_id", 0))},
                        {"$set": {
                            "transferred_out_quantity": new_transferred_out,
                            "lastmodified_by": str(user_id),
                            "lastmodified_date": timezone.now(),
                        }}
                    )

            # ── Create destination stock record in hospital_pharmacystock ─────
            try:
                dest_outlet = transfer_to_outlet if transfer_to_outlet not in ("", "null", "None") else "OLET006"
                curr_stock_id += 1
                next_stock_id = curr_stock_id

                # Ensure expiry_date is a valid datetime.datetime for PyMongo BSON encoding
                clean_exp = _to_mongo_datetime(getattr(source, "expiry_date", None))

                dest_doc = {
                    "id":                       next_stock_id,
                    "stock_id":                 next_stock_id,
                    "hospital_code":            hospital_code,
                    "branch_code":              branch_code,
                    "outlet_code":              dest_outlet,
                    "item_id":                  _int(getattr(source, "item_id", 0)),
                    "batch_number":             str(getattr(source, "batch_number", "") or ""),
                    "expiry_date":              clean_exp,
                    "mrp":                      float(_dec(getattr(source, "mrp", 0))),
                    "Selling_Price":            float(_dec(
                        getattr(source, "Selling_Price", None) or
                        getattr(source, "selling_price", None) or
                        getattr(source, "mrp", 0)
                    )),
                    "grn_number":               str(getattr(source, "grn_number", "") or ""),
                    "total_stock":              transfer_qty,
                    "sold_quantity":            0,
                    "transferred_out_quantity": 0,
                    "stock_type":               "grn",
                    "stock_ref_id":             0,
                    "grn_return_quantity":      0,
                    "blocked_quantity":         0.0,
                    "sales_return_quantity":    0,
                    "CGST_Percentage":          float(_dec(getattr(source, "CGST_Percentage", 0))),
                    "SGST_Percentage":          float(_dec(getattr(source, "SGST_Percentage", 0))),
                    "CGST_Amt":                 float(_dec(getattr(source, "CGST_Amt", 0))),
                    "SGST_Amt":                 float(_dec(getattr(source, "SGST_Amt", 0))),
                    "created_by":               str(user_id),
                    "created_date":             timezone.now(),
                    "lastmodified_by":          None,
                    "lastmodified_date":        None,
                }
                if hms_db is not None:
                    hms_db["hospital_pharmacystock"].insert_one(dest_doc)
            except Exception as e:
                errors.append(f"Item {idx + 1}: failed to create destination stock — {e}")
                continue

        if errors:
            return Response({"success": False, "error": errors}, status=400)

        if hms_db is not None and curr_stock_id:
            hms_db["__schema__"].update_one(
                {"name": "hospital_pharmacystock"},
                {"$set": {"auto.seq": curr_stock_id}}
            )

        StockTransfer.objects.filter(transfer_ref_number=pk).update(
            is_verified       = "Verified",
            approved_by       = user_id,
            approved_date     = timezone.now(),
            lastmodified_by   = user_id,
            lastmodified_date = timezone.now(),
        )
        if hms_db is not None:
            hms_db["hospital_stocktransfer"].update_one(
                {"transfer_ref_number": pk},
                {"$set": {
                    "is_verified": "Verified",
                    "approved_by": str(user_id),
                    "approved_date": timezone.now(),
                    "lastmodified_by": str(user_id),
                    "lastmodified_date": timezone.now(),
                }}
            )

        try:
            updated = StockTransfer.objects.get(transfer_ref_number=pk)
        except StockTransfer.DoesNotExist:
            updated = obj

        response_data = StockTransferSerializer(updated).data
        response_data["from_outlet"] = response_data.get("outlet_code", "")

        return Response({
            "success": True,
            "message": "Stock transfer approved successfully",
            "data":    response_data,
        })

    # ── REJECT ────────────────────────────────────────────────────────────────
    if action == "reject":

        if current_status in ("Approved", "Verified"):
            return Response({"success": False, "error": "Approved transfers cannot be cancelled"}, status=403)
        if current_status == "Rejected":
            return Response({"success": False, "error": "Transfer is already Cancelled"}, status=400)

        rejected_reason = str(request_data.get("rejected_reason", "")).strip()
        if not rejected_reason:
            return Response(
                {"success": False, "error": "Rejection reason is required"},
                status=400,
            )

        client, hms_db = get_hms_db()
        source_deducted = getattr(obj, "source_deducted", False)
        # Revert transferred_out_quantity from source if it was deducted on draft creation
        if source_deducted:
            transfer_items = getattr(obj, "items", []) or []
            parsed_items   = parse_transfer_items(transfer_items)
            for item in parsed_items:
                if isinstance(item, OrderedDict):
                    item = dict(item)
                sid = _int(item.get("stock_id", 0))
                transfer_qty = _int(item.get("transferred_out_quantity", item.get("transfer_quantity", 0)))
                if sid and transfer_qty > 0:
                    src = PharmacyStock.objects.filter(stock_id=sid).first()
                    if src:
                        curr_out = _int(getattr(src, "transferred_out_quantity", 0))
                        new_out  = max(0, curr_out - transfer_qty)
                        PharmacyStock.objects.filter(stock_id=sid).update(
                            transferred_out_quantity = new_out,
                            lastmodified_by          = user_id,
                            lastmodified_date        = timezone.now(),
                        )
                        if hms_db is not None:
                            hms_db["hospital_pharmacystock"].update_one(
                                {"stock_id": sid},
                                {"$set": {
                                    "transferred_out_quantity": new_out,
                                    "lastmodified_by": str(user_id),
                                    "lastmodified_date": timezone.now(),
                                }}
                            )

        StockTransfer.objects.filter(transfer_ref_number=pk).update(
            is_verified       = "Rejected",
            rejected_by       = user_id,            # ← NEW
            rejected_date     = timezone.now(),     # ← NEW
            rejected_reason   = rejected_reason,    # ← NEW
            lastmodified_by   = user_id,
            lastmodified_date = timezone.now(),
        )
        if hms_db is not None:
            hms_db["hospital_stocktransfer"].update_one(
                {"transfer_ref_number": pk},
                {"$set": {
                    "is_verified": "Rejected",
                    "rejected_by": str(user_id),
                    "rejected_date": timezone.now(),
                    "rejected_reason": rejected_reason,
                    "lastmodified_by": str(user_id),
                    "lastmodified_date": timezone.now(),
                }}
            )

        try:
            updated = StockTransfer.objects.get(transfer_ref_number=pk)
        except StockTransfer.DoesNotExist:
            updated = obj

        response_data = StockTransferSerializer(updated).data
        response_data["from_outlet"] = response_data.get("outlet_code", "")

        return Response({
            "success": True,
            "message": "Stock transfer cancelled",
            "data":    response_data,
        })

    # ── Unknown action ────────────────────────────────────────────────────────
    return Response(
        {"success": False, "error": f"Unknown action '{action}'. Expected 'approve' or 'reject'."},
        status=400,
    )