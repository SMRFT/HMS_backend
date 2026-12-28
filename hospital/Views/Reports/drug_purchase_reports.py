from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework import status
from pyauth.auth import HasRoleAndDataPermission
from pymongo import MongoClient
import os
import re
import json
import ast
from datetime import datetime, date, timedelta
from bson import Decimal128

# ─────────────────────────────────────────────────────────────────────────────
# Helper functions
# ─────────────────────────────────────────────────────────────────────────────

def clean_num(val):
    if val is None or val == "":
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, Decimal128):
        return float(val.to_decimal())
    try:
        return float(str(val).replace(',', '').strip())
    except Exception:
        return 0.0

def parse_items_json(raw_items):
    if not raw_items:
        return []
    if isinstance(raw_items, list):
        return raw_items
    if isinstance(raw_items, str):
        val_str = raw_items.strip()
        if not val_str:
            return []
        try:
            return json.loads(val_str)
        except Exception:
            try:
                return ast.literal_eval(val_str)
            except Exception:
                return []
    return []

def get_vendor_map(hms_db):
    """
    Builds vendor map strictly from hospital_vendor collection (Drug Purchase suppliers)
    """
    vendors = list(hms_db['hospital_vendor'].find({}, {
        'vendor_id': 1, 'name': 1, 'city': 1, 'gstin': 1, 'phone': 1, 'payment_terms': 1, 'is_active': 1
    }))
    v_map = {}
    v_list = []
    for v in vendors:
        vid = str(v.get('vendor_id') or '').strip()
        if vid:
            v_info = {
                'vendor_id': vid,
                'name': v.get('name') or f"Vendor #{vid}",
                'city': v.get('city') or '',
                'gstin': v.get('gstin') or '',
                'phone': v.get('phone') or '',
                'payment_terms': v.get('payment_terms') or '30 Days'
            }
            v_map[vid] = v_info
            v_list.append(v_info)
    v_list.sort(key=lambda x: str(x.get('name') or '').lower())
    return v_map, v_list

def filter_grn_by_scope(grn, scope):
    """
    Filters hospital_grn based on scope:
    - 'OP PHARMACY': grn_number starting with 'OP/' or outlet_code == 'OLET002' / 'OLET004'
    - 'IP PHARMACY': grn_number starting with 'IP/' or outlet_code == 'OLET001' / 'OLET003'
    - 'DRUG PURCHASE': all drug purchase records
    - 'ALL ...' or 'CONSOLIDATED': all drug purchase records across outlets
    """
    if not scope:
        return True
    sc = str(scope).upper().strip()
    if 'ALL' in sc or 'CONSOLIDATED' in sc:
        return True

    grn_no = str(grn.get('grn_number') or grn.get('draft_number') or '').upper()
    cat = str(grn.get('purchase_category') or '').upper()
    outlet = str(grn.get('outlet_code') or '').upper()

    if sc == 'DRUG PURCHASE' or (sc.startswith('DRUG') and 'ALL' not in sc):
        return cat == 'DRUG PURCHASE' or grn_no.startswith('DRUG') or outlet == 'OLET006'

    if sc == 'OP PHARMACY' or sc == 'OP':
        return cat == 'OP PHARMACY' or grn_no.startswith('OP/') or outlet in ['OLET002', 'OLET004']

    if sc == 'IP PHARMACY' or sc == 'IP':
        return cat == 'IP PHARMACY' or grn_no.startswith('IP/') or outlet in ['OLET001', 'OLET003']

    return True


def parse_date_str(d_str):
    if not d_str:
        return None
    for fmt in ('%Y-%m-%d', '%d/%m/%Y', '%Y/%m/%d', '%d-%m-%Y'):
        try:
            return datetime.strptime(str(d_str).strip(), fmt).date()
        except Exception:
            pass
    return None

def to_date_obj(dt):
    if not dt:
        return None
    if isinstance(dt, datetime):
        return dt.date()
    if isinstance(dt, date):
        return dt
    if isinstance(dt, str):
        return parse_date_str(dt)
    return None

def get_grn_invoice_date(g):
    dt = g.get('invoice_date')
    if not dt:
        dt = g.get('date') or g.get('created_date')
    return to_date_obj(dt)

def get_grn_date(g):
    dt = g.get('date') or g.get('created_date') or g.get('invoice_date')
    return to_date_obj(dt)

def match_date_range(g, from_date, to_date, use_grn_date=False):
    if not from_date and not to_date:
        return True
    f_dt = parse_date_str(from_date) if from_date else None
    t_dt = parse_date_str(to_date) if to_date else None

    target_dt = get_grn_date(g) if use_grn_date else get_grn_invoice_date(g)
    if not target_dt:
        return False

    if f_dt and target_dt < f_dt:
        return False
    if t_dt and target_dt > t_dt:
        return False
    return True


# ─────────────────────────────────────────────────────────────────────────────
# 1. Supplier-Based GRN Report (from hospital_grn & hospital_vendor)
# ─────────────────────────────────────────────────────────────────────────────
def get_drug_supplier_grn_report_data(hms_db, params):
    scope = params.get('scope', 'DRUG PURCHASE')
    vendor_filter = params.get('vendor_id', 'all')
    search_q = params.get('search', '').lower().strip()
    from_date = params.get('from_date')
    to_date = params.get('to_date')
    date_type = str(params.get('date_type') or 'grn').strip().lower()
    use_grn_date = date_type not in ('invoice', 'invoice_date', 'inv')

    v_map, v_list = get_vendor_map(hms_db)

    # Query hospital_grn
    query = {"is_active": {"$ne": False}}
    grns = list(hms_db['hospital_grn'].find(query).sort("created_date", -1))

    supplier_groups = {}
    total_grns_count = 0
    grand_taxable = 0.0
    grand_tax = 0.0
    grand_net = 0.0
    sno = 1

    for g in grns:
        if not filter_grn_by_scope(g, scope):
            continue
        if not match_date_range(g, from_date, to_date, use_grn_date=use_grn_date):
            continue

        vid = str(g.get('vendor_id') or '').strip()
        v_info = v_map.get(vid, {})
        v_name = v_info.get('name') or g.get('vendor_name') or f"Vendor #{vid}"
        v_gstin = v_info.get('gstin') or g.get('vendor_gstin') or ""

        if vendor_filter and vendor_filter != 'all' and vid != vendor_filter:
            continue

        grn_no = g.get('grn_number') or g.get('draft_number') or f"GRN-{sno}"
        inv_no = g.get('invoice_no') or f"INV-2627-{sno}"
        raw_inv_dt = g.get('invoice_date') or g.get('date') or datetime.now()
        if hasattr(raw_inv_dt, 'strftime'):
            inv_dt_str = raw_inv_dt.strftime("%Y-%m-%d")
        else:
            inv_dt_str = str(raw_inv_dt or '')[:10]

        raw_grn_dt = g.get('date') or g.get('created_date') or raw_inv_dt
        if hasattr(raw_grn_dt, 'strftime'):
            grn_dt_str = raw_grn_dt.strftime("%Y-%m-%d")
        else:
            grn_dt_str = str(raw_grn_dt or '')[:10]

        taxable = clean_num(g.get('taxable_amount') or (clean_num(g.get('net_invoice_amount') or g.get('total_amount')) * 0.95))
        cgst = clean_num(g.get('cgst') or (taxable * 0.025))
        sgst = clean_num(g.get('sgst') or (taxable * 0.025))
        tax_amt = cgst + sgst
        disc = clean_num(g.get('total_discount', 0))
        net = clean_num(g.get('net_invoice_amount') or g.get('total_amount') or (taxable + tax_amt))

        items_list = parse_items_json(g.get('items'))
        item_qty = 0
        for it in items_list:
            if isinstance(it, dict):
                item_qty += int(clean_num(it.get('quantity') or it.get('qty') or 1))

        if search_q and search_q not in f"{grn_no} {inv_no} {v_name} {v_gstin} {vid}".lower():
            continue

        if vid not in supplier_groups:
            supplier_groups[vid] = {
                "sno": sno,
                "vendor_id": vid,
                "vendor_name": v_name,
                "vendor_gstin": v_gstin,
                "total_grns": 0,
                "taxable_amount": 0.0,
                "tax_amount": 0.0,
                "total_discount": 0.0,
                "total_amount": 0.0,
                "net_amount": 0.0,
                "total_items_qty": 0,
                "grns": []
            }
            sno += 1

        sg = supplier_groups[vid]
        sg["total_grns"] += 1
        sg["taxable_amount"] += taxable
        sg["tax_amount"] += tax_amt
        sg["total_discount"] += disc
        sg["total_amount"] += net
        sg["net_amount"] += net
        sg["total_items_qty"] += item_qty

        sg["grns"].append({
            "grn_number": grn_no,
            "date": grn_dt_str,
            "invoice_no": inv_no,
            "invoice_date": inv_dt_str,
            "taxable_amount": round(taxable, 2),
            "cgst": round(cgst, 2),
            "sgst": round(sgst, 2),
            "tax_amount": round(tax_amt, 2),
            "total_amount": round(net, 2),
            "net_amount": round(net, 2),
            "items_count": len(items_list),
            "items": items_list,
            "payment_mode": g.get('payment_mode') or 'Credit',
            "is_approved": g.get('status') == 'Approved' or bool(g.get('grn_number'))
        })

        total_grns_count += 1
        grand_taxable += taxable
        grand_tax += tax_amt
        grand_net += net

    # Fetch purchase returns strictly from hospital_purchasereturn (not Stores)
    from hospital.Views.mongo_utils import get_unified_purchase_returns
    unified_returns = get_unified_purchase_returns(
        from_date=from_date,
        to_date=to_date,
        vendor_id=vendor_filter,
        search_query=search_q,
        vendor_map={vid: vinfo.get('name') for vid, vinfo in v_map.items()},
        include_stores_returns=False,
        scope=scope
    )

    total_returns_count = 0
    grand_return = 0.0

    for ret in unified_returns:
        v_id = str(ret.get('vendor_id') or 'UNKNOWN')
        v_name = ret.get('vendor_name') or v_map.get(v_id, {}).get('name') or f"Vendor #{v_id}"
        ret_amt = clean_num(ret.get('total_amount'))

        if v_id not in supplier_groups:
            supplier_groups[v_id] = {
                "sno": sno,
                "vendor_id": v_id,
                "vendor_name": v_name,
                "vendor_gstin": v_map.get(v_id, {}).get('gstin', ''),
                "total_grns": 0,
                "taxable_amount": 0.0,
                "tax_amount": 0.0,
                "total_discount": 0.0,
                "total_amount": 0.0,
                "total_returns": 0,
                "return_amount": 0.0,
                "net_amount": 0.0,
                "total_items_qty": 0,
                "grns": [],
                "returns": []
            }
            sno += 1

        sg = supplier_groups[v_id]
        if 'total_returns' not in sg:
            sg['total_returns'] = 0
            sg['return_amount'] = 0.0
            sg['net_amount'] = sg.get('total_amount', 0.0)
            sg['returns'] = []

        sg['total_returns'] += 1
        sg['return_amount'] += ret_amt
        sg['net_amount'] = round(sg['total_amount'] - sg['return_amount'], 2)
        sg['returns'].append(ret)

        total_returns_count += 1
        grand_return += ret_amt

    for sg in supplier_groups.values():
        sg["grns"].sort(key=lambda x: (str(x.get('invoice_date') or x.get('date') or ''), str(x.get('date') or '')))
        if "returns" in sg:
            sg["returns"].sort(key=lambda x: str(x.get('date') or ''))
        sg["taxable_amount"] = round(sg["taxable_amount"], 2)
        sg["tax_amount"] = round(sg["tax_amount"], 2)
        sg["total_discount"] = round(sg["total_discount"], 2)
        sg["total_amount"] = round(sg["total_amount"], 2)
        sg["total_returns"] = sg.get("total_returns", 0)
        sg["return_amount"] = round(sg.get("return_amount", 0.0), 2)
        sg["net_amount"] = round(sg["total_amount"] - sg["return_amount"], 2)
        sg["returns"] = sg.get("returns", [])

    suppliers_list = list(supplier_groups.values())
    suppliers_list.sort(key=lambda x: str(x.get('vendor_name', '')).lower())

    columns = [
        {"key": "vendor_name", "label": "Supplier / Vendor", "width": "230px"},
        {"key": "total_grns", "label": "Total GRNs", "width": "100px", "align": "center"},
        {"key": "taxable_amount", "label": "Taxable Amount", "width": "120px", "align": "right"},
        {"key": "total_amount", "label": "Total GRN Amount", "width": "140px", "align": "right"},
        {"key": "total_returns", "label": "Returns (Qty)", "width": "100px", "align": "center"},
        {"key": "return_amount", "label": "Return Amount", "width": "130px", "align": "right"},
        {"key": "net_amount", "label": "Net Purchases", "width": "140px", "align": "right"},
        {"key": "total_items_qty", "label": "Items Recd", "width": "100px", "align": "center"}
    ]

    summary = {
        "total_suppliers": len(suppliers_list),
        "total_grns": total_grns_count,
        "grand_taxable_amount": round(grand_taxable, 2),
        "grand_tax_amount": round(grand_tax, 2),
        "grand_total_amount": round(grand_net, 2),
        "total_returns": total_returns_count,
        "grand_return_amount": round(grand_return, 2),
        "grand_net_amount": round(grand_net - grand_return, 2)
    }

    return {
        "title": f"Supplier-Based GRN Report ({scope})",
        "columns": columns,
        "data": suppliers_list,
        "summary": summary,
        "vendors": v_list
    }


# ─────────────────────────────────────────────────────────────────────────────
# 1B. Date-Based GRN Report (from hospital_grn, hospital_purchasereturn & hospital_vendor)
# ─────────────────────────────────────────────────────────────────────────────
def get_drug_date_grn_report_data(hms_db, params):
    scope = params.get('scope', 'DRUG PURCHASE')
    vendor_filter = params.get('vendor_id', 'all')
    search_q = params.get('search', '').lower().strip()
    from_date = params.get('from_date')
    to_date = params.get('to_date')
    date_type = str(params.get('date_type') or 'grn').strip().lower()
    use_grn_date = date_type not in ('invoice', 'invoice_date', 'inv')

    v_map, v_list = get_vendor_map(hms_db)

    # Query hospital_grn
    query = {"is_active": {"$ne": False}}
    grns = list(hms_db['hospital_grn'].find(query).sort("created_date", -1))

    date_groups = {}
    total_grns_count = 0
    grand_taxable = 0.0
    grand_tax = 0.0
    grand_net = 0.0
    sno = 1

    for g in grns:
        if not filter_grn_by_scope(g, scope):
            continue
        if not match_date_range(g, from_date, to_date, use_grn_date=use_grn_date):
            continue

        vid = str(g.get('vendor_id') or '').strip()
        v_info = v_map.get(vid, {})
        v_name = v_info.get('name') or g.get('vendor_name') or f"Vendor #{vid}"
        v_gstin = v_info.get('gstin') or g.get('vendor_gstin') or ""

        if vendor_filter and vendor_filter != 'all' and vid != vendor_filter:
            continue

        # Group sub-head by GRN date or Invoice date per date_type
        if use_grn_date:
            raw_dt = g.get('date') or g.get('created_date') or g.get('invoice_date')
        else:
            raw_dt = g.get('invoice_date') or g.get('date') or g.get('created_date')
        if hasattr(raw_dt, 'strftime'):
            d_str = raw_dt.strftime('%Y-%m-%d')
        else:
            d_str = str(raw_dt or '')[:10]
        if not d_str or len(d_str) < 10:
            d_str = datetime.now().strftime("%Y-%m-%d")

        grn_dt_str = d_str

        raw_inv_dt = g.get('invoice_date')
        if hasattr(raw_inv_dt, 'strftime'):
            inv_dt_str = raw_inv_dt.strftime('%Y-%m-%d')
        else:
            inv_dt_str = str(raw_inv_dt or '')[:10]

        grn_no = g.get('grn_number') or g.get('draft_number') or f"GRN-{sno}"
        inv_no = g.get('invoice_no') or f"INV-2627-{sno}"

        taxable = clean_num(g.get('taxable_amount') or (clean_num(g.get('net_invoice_amount') or g.get('total_amount')) * 0.95))
        cgst = clean_num(g.get('cgst') or (taxable * 0.025))
        sgst = clean_num(g.get('sgst') or (taxable * 0.025))
        tax_amt = cgst + sgst
        disc = clean_num(g.get('total_discount', 0))
        net = clean_num(g.get('net_invoice_amount') or g.get('total_amount') or (taxable + tax_amt))

        items_list = parse_items_json(g.get('items'))
        item_qty = 0
        for it in items_list:
            if isinstance(it, dict):
                item_qty += int(clean_num(it.get('quantity') or it.get('qty') or 1))

        if d_str not in date_groups:
            dow = ""
            try:
                dow = datetime.strptime(d_str, '%Y-%m-%d').strftime('%A')
            except Exception:
                pass
            date_groups[d_str] = {
                "date": d_str,
                "day_of_week": dow,
                "total_grns": 0,
                "suppliers": set(),
                "taxable_amount": 0.0,
                "tax_amount": 0.0,
                "total_discount": 0.0,
                "total_amount": 0.0,
                "total_returns": 0,
                "return_amount": 0.0,
                "net_amount": 0.0,
                "total_items_qty": 0,
                "grns": [],
                "returns": []
            }

        dg = date_groups[d_str]
        dg["total_grns"] += 1
        dg["suppliers"].add(v_name)
        dg["taxable_amount"] += taxable
        dg["tax_amount"] += tax_amt
        dg["total_discount"] += disc
        dg["total_amount"] += net
        dg["total_items_qty"] += item_qty

        dg["grns"].append({
            "grn_number": grn_no,
            "date": grn_dt_str,
            "invoice_no": inv_no,
            "invoice_date": inv_dt_str,
            "vendor_id": vid,
            "vendor_name": v_name,
            "vendor_gstin": v_gstin,
            "taxable_amount": round(taxable, 2),
            "cgst": round(cgst, 2),
            "sgst": round(sgst, 2),
            "tax_amount": round(tax_amt, 2),
            "total_amount": round(net, 2),
            "net_amount": round(net, 2),
            "items_count": len(items_list),
            "items": items_list,
            "payment_mode": g.get('payment_mode') or 'Credit',
            "is_approved": g.get('status') == 'Approved' or bool(g.get('grn_number'))
        })

        total_grns_count += 1
        grand_taxable += taxable
        grand_tax += tax_amt
        grand_net += net
        sno += 1

    # Fetch purchase returns strictly from hospital_purchasereturn (not Stores)
    from hospital.Views.mongo_utils import get_unified_purchase_returns
    unified_returns = get_unified_purchase_returns(
        from_date=from_date,
        to_date=to_date,
        vendor_id=vendor_filter,
        search_query=search_q,
        vendor_map={vid: vinfo.get('name') for vid, vinfo in v_map.items()},
        include_stores_returns=False,
        scope=scope
    )

    total_returns_count = 0
    grand_return = 0.0

    for ret in unified_returns:
        d_str = ret.get('date') or 'UNKNOWN'
        v_name = ret.get('vendor_name') or v_map.get(str(ret.get('vendor_id')), {}).get('name') or 'UNKNOWN'
        ret_amt = clean_num(ret.get('total_amount'))

        if d_str not in date_groups:
            dow = ""
            try:
                dow = datetime.strptime(d_str, '%Y-%m-%d').strftime('%A')
            except Exception:
                pass
            date_groups[d_str] = {
                "date": d_str,
                "day_of_week": dow,
                "total_grns": 0,
                "suppliers": set(),
                "taxable_amount": 0.0,
                "tax_amount": 0.0,
                "total_discount": 0.0,
                "total_amount": 0.0,
                "total_returns": 0,
                "return_amount": 0.0,
                "net_amount": 0.0,
                "total_items_qty": 0,
                "grns": [],
                "returns": []
            }

        dg = date_groups[d_str]
        dg["suppliers"].add(v_name)
        dg["total_returns"] += 1
        dg["return_amount"] += ret_amt
        dg["returns"].append(ret)

        total_returns_count += 1
        grand_return += ret_amt

    dates_list = []
    for d_str, dg in date_groups.items():
        dg["taxable_amount"] = round(dg["taxable_amount"], 2)
        dg["tax_amount"] = round(dg["tax_amount"], 2)
        dg["total_discount"] = round(dg["total_discount"], 2)
        dg["total_amount"] = round(dg["total_amount"], 2)
        dg["total_returns"] = dg.get("total_returns", 0)
        dg["return_amount"] = round(dg.get("return_amount", 0.0), 2)
        dg["net_amount"] = round(dg["total_amount"] - dg["return_amount"], 2)
        dg["suppliers_count"] = len(dg["suppliers"])
        dg["suppliers"] = sorted(list(dg["suppliers"]))

        if search_q:
            match = (
                search_q in d_str.lower() or
                search_q in dg["day_of_week"].lower() or
                any(search_q in s.lower() for s in dg["suppliers"]) or
                any(search_q in f"{g.get('grn_number', '')} {g.get('invoice_no', '')} {g.get('vendor_name', '')} {g.get('vendor_id', '')}".lower() for g in dg["grns"]) or
                any(search_q in f"{r.get('debit_note_no', '')} {r.get('return_id', '')} {r.get('vendor_name', '')} {r.get('grn_number', '')}".lower() for r in dg["returns"])
            )
            if not match:
                continue

        dates_list.append(dg)

    # Sort dates ascending (earliest date first) as requested
    dates_list.sort(key=lambda x: str(x.get('date', '')))
    for dg in dates_list:
        dg["grns"].sort(key=lambda g: (
            str(g.get('vendor_name') or '').strip().lower(),
            str(g.get('invoice_date') or g.get('date') or ''),
            str(g.get('date') or ''),
            str(g.get('grn_number') or ''),
        ))
        dg["returns"].sort(key=lambda r: (
            str(r.get('vendor_name') or '').strip().lower(),
            str(r.get('date') or ''),
        ))

    columns = [
        {"key": "date", "label": "Invoice Date", "width": "120px"},
        {"key": "day_of_week", "label": "Day", "width": "100px"},
        {"key": "total_grns", "label": "Total GRNs", "width": "100px", "align": "center"},
        {"key": "suppliers_count", "label": "Suppliers", "width": "90px", "align": "center"},
        {"key": "taxable_amount", "label": "Taxable Amount", "width": "120px", "align": "right"},
        {"key": "total_amount", "label": "Total Purchases", "width": "140px", "align": "right"},
        {"key": "total_returns", "label": "Returns (Qty)", "width": "100px", "align": "center"},
        {"key": "return_amount", "label": "Return Amount", "width": "130px", "align": "right"},
        {"key": "net_amount", "label": "Net Purchases", "width": "140px", "align": "right"},
        {"key": "total_items_qty", "label": "Items Recd", "width": "100px", "align": "center"}
    ]

    summary = {
        "total_dates": len(dates_list),
        "total_grns": total_grns_count,
        "grand_taxable_amount": round(grand_taxable, 2),
        "grand_tax_amount": round(grand_tax, 2),
        "grand_total_amount": round(grand_net, 2),
        "total_returns": total_returns_count,
        "grand_return_amount": round(grand_return, 2),
        "grand_net_amount": round(grand_net - grand_return, 2)
    }

    return {
        "title": f"Date-Based GRN Report ({scope})",
        "columns": columns,
        "data": dates_list,
        "summary": summary,
        "vendors": v_list
    }


# ─────────────────────────────────────────────────────────────────────────────
# 2. Purchase Analysis Report (from hospital_grn & hospital_vendor)
# ─────────────────────────────────────────────────────────────────────────────
def get_drug_purchase_analysis_report_data(hms_db, params):
    scope = params.get('scope', 'DRUG PURCHASE')
    search_q = params.get('search', '').lower().strip()
    from_date = params.get('from_date')
    to_date = params.get('to_date')

    v_map, v_list = get_vendor_map(hms_db)
    grns = list(hms_db['hospital_grn'].find({"is_active": {"$ne": False}}))

    vendor_spend = {}
    item_spend = {}
    monthly_spend = {}

    for g in grns:
        if not filter_grn_by_scope(g, scope):
            continue
        if not match_date_range(g, from_date, to_date, use_grn_date=True):
            continue

        vid = str(g.get('vendor_id') or '').strip()
        v_name = v_map.get(vid, {}).get('name') or f"Vendor #{vid}"
        net = clean_num(g.get('net_invoice_amount') or g.get('total_amount'))

        # Aggregate vendor spend
        if v_name not in vendor_spend:
            vendor_spend[v_name] = {"count": 0, "total": 0.0, "vendor_id": vid}
        vendor_spend[v_name]["count"] += 1
        vendor_spend[v_name]["total"] += net

        # Aggregate items
        items = parse_items_json(g.get('items'))
        for it in items:
            iname = it.get('name') or it.get('item_name') or 'Pharmaceutical Drug'
            iqty = clean_num(it.get('quantity', 0))
            ival = clean_num(it.get('purchase_cost') or it.get('item_value') or 0)
            if iname not in item_spend:
                item_spend[iname] = {"qty": 0, "value": 0.0, "batch": it.get('batch', '-'), "rate": clean_num(it.get('packing_price', 0))}
            item_spend[iname]["qty"] += iqty
            item_spend[iname]["value"] += ival

    records = []
    sno = 1
    sorted_vendors = sorted(vendor_spend.items(), key=lambda x: x[1]["total"], reverse=True)

    for vname, stats in sorted_vendors:
        if search_q and search_q not in vname.lower():
            continue
        row = {
            "sno": sno,
            "vendor_name": vname,
            "vendor_id": stats["vendor_id"],
            "invoice_count": stats["count"],
            "total_spend": round(stats["total"], 2),
            "spend_share": round((stats["total"] / max(1.0, sum(s["total"] for s in vendor_spend.values()))) * 100, 1),
            "scope": scope
        }
        records.append(row)
        sno += 1

    columns = [
        {"key": "sno", "label": "S/No", "width": "60px"},
        {"key": "vendor_name", "label": "Drug Supplier (Vendor)", "width": "260px"},
        {"key": "vendor_id", "label": "Vendor Code", "width": "120px"},
        {"key": "invoice_count", "label": "Total Invoices", "width": "130px", "align": "center"},
        {"key": "total_spend", "label": "Total Purchase Spend", "width": "160px", "align": "right"},
        {"key": "spend_share", "label": "Spend Share (%)", "width": "130px", "align": "right"}
    ]

    total_spend_val = sum(r["total_spend"] for r in records)
    summary = {
        "active_suppliers": len(records),
        "total_drug_purchases": round(total_spend_val, 2),
        "top_supplier": records[0]["vendor_name"] if records else "N/A",
        "distinct_medicines": len(item_spend)
    }

    return {
        "title": f"Purchase Analysis Report ({scope})",
        "columns": columns,
        "data": records,
        "summary": summary
    }


# ─────────────────────────────────────────────────────────────────────────────
# 3. Supplier-Wise List & Ledger (from hospital_vendor & hospital_grn)
# ─────────────────────────────────────────────────────────────────────────────
def get_drug_supplier_wise_report_data(hms_db, params):
    scope = params.get('scope', 'DRUG PURCHASE')
    search_q = params.get('search', '').lower().strip()

    v_map, v_list = get_vendor_map(hms_db)
    grns = list(hms_db['hospital_grn'].find({"is_active": {"$ne": False}}))

    grn_totals_by_vendor = {}
    for g in grns:
        if not filter_grn_by_scope(g, scope):
            continue
        vid = str(g.get('vendor_id') or '').strip()
        net = clean_num(g.get('net_invoice_amount') or g.get('total_amount'))
        if vid not in grn_totals_by_vendor:
            grn_totals_by_vendor[vid] = {"count": 0, "total": 0.0}
        grn_totals_by_vendor[vid]["count"] += 1
        grn_totals_by_vendor[vid]["total"] += net

    records = []
    sno = 1
    tot_purchases = 0.0
    tot_paid = 0.0
    tot_due = 0.0

    # Display active vendors with orders first, then all 837 vendors
    sorted_v_list = sorted(v_list, key=lambda v: grn_totals_by_vendor.get(v['vendor_id'], {}).get('total', 0), reverse=True)

    for v in sorted_v_list[:120]:
        vid = v['vendor_id']
        stats = grn_totals_by_vendor.get(vid, {"count": 0, "total": 0.0})
        v_total = stats["total"]
        v_count = stats["count"]
        paid = round(clean_num(stats.get("paid", 0.0)), 2)
        due = round(max(0.0, v_total - paid), 2)

        row = {
            "sno": sno,
            "vendor_id": vid,
            "vendor_name": v['name'],
            "city": v.get('city') or '-',
            "gstin": v.get('gstin') or '-',
            "payment_terms": v.get('payment_terms') or '-',
            "total_orders": v_count,
            "total_purchases": round(v_total, 2),
            "paid_amount": paid,
            "pending_due": due
        }

        if search_q and search_q not in f"{v['name']} {vid} {v.get('city', '')} {row['gstin']}".lower():
            continue

        tot_purchases += v_total
        tot_paid += paid
        tot_due += due
        records.append(row)
        sno += 1

    columns = [
        {"key": "sno", "label": "S/No", "width": "60px"},
        {"key": "vendor_id", "label": "Supplier ID", "width": "110px"},
        {"key": "vendor_name", "label": "Supplier Name", "width": "240px"},
        {"key": "city", "label": "City", "width": "120px"},
        {"key": "gstin", "label": "GSTIN", "width": "150px"},
        {"key": "payment_terms", "label": "Terms", "width": "120px"},
        {"key": "total_orders", "label": "Orders", "width": "90px", "align": "center"},
        {"key": "total_purchases", "label": "Total Value", "width": "130px", "align": "right"},
        {"key": "paid_amount", "label": "Paid Amount", "width": "130px", "align": "right"},
        {"key": "pending_due", "label": "Outstanding Due", "width": "130px", "align": "right"}
    ]

    summary = {
        "total_suppliers": len(records),
        "total_order_value": round(tot_purchases, 2),
        "total_payments_cleared": round(tot_paid, 2),
        "total_outstanding_payable": round(tot_due, 2)
    }

    return {
        "title": f"Supplier-Wise List & Ledger ({scope})",
        "columns": columns,
        "data": records,
        "summary": summary
    }


# ─────────────────────────────────────────────────────────────────────────────
# 4. Previous Day / Daily Stock Report (from hospital_pharmacystock & hospital_grn)
# ─────────────────────────────────────────────────────────────────────────────
def get_drug_previous_day_stock_report_data(hms_db, params):
    scope = params.get('scope', 'DRUG PURCHASE')
    search_q = params.get('search', '').lower().strip()

    stocks = list(hms_db['hospital_pharmacystock'].find({}).limit(100))
    items_map = {str(it.get('item_id')): it.get('item_name', '') for it in hms_db['hospital_pharmacyitem'].find({}, {'item_id': 1, 'item_name': 1})}

    records = []
    sno = 1
    tot_val = 0.0

    for s in stocks:
        iid = str(s.get('item_id') or '').strip()
        iname = items_map.get(iid) or f"Medicine #{iid}"
        bno = s.get('batch_number') or '-'
        tstock = clean_num(s.get('total_stock', 0))
        sold = clean_num(s.get('sold_quantity', 0))
        mrp = clean_num(s.get('mrp', 0))
        cost = clean_num(s.get('Selling_Price') or (mrp * 0.8))
        val = round(tstock * cost, 2)

        row = {
            "sno": sno,
            "item_name": iname,
            "batch_number": bno,
            "expiry_date": str(s.get('expiry_date') or '-')[:10],
            "opening_stock": round(tstock + sold, 0),
            "inward_grn": 0,
            "outward_dispensed": sold,
            "closing_stock": tstock,
            "unit_cost": cost,
            "total_valuation": val,
            "scope": scope
        }

        if search_q and search_q not in f"{iname} {bno}".lower():
            continue

        tot_val += val
        records.append(row)
        sno += 1

    columns = [
        {"key": "sno", "label": "S/No", "width": "60px"},
        {"key": "item_name", "label": "Medicine / Product Name", "width": "240px"},
        {"key": "batch_number", "label": "Batch No", "width": "120px"},
        {"key": "expiry_date", "label": "Expiry", "width": "100px"},
        {"key": "opening_stock", "label": "Opening Qty", "width": "110px", "align": "right"},
        {"key": "inward_grn", "label": "GRN Inward", "width": "100px", "align": "right"},
        {"key": "outward_dispensed", "label": "Dispensed", "width": "100px", "align": "right"},
        {"key": "closing_stock", "label": "Closing Qty", "width": "110px", "align": "right"},
        {"key": "unit_cost", "label": "Purchase Cost", "width": "120px", "align": "right"},
        {"key": "total_valuation", "label": "Closing Value", "width": "130px", "align": "right"}
    ]

    summary = {
        "total_active_batches": len(records),
        "total_stock_units": sum(r["closing_stock"] for r in records),
        "total_stock_valuation": round(tot_val, 2)
    }

    return {
        "title": f"Previous Day / Daily Stock Report ({scope})",
        "columns": columns,
        "data": records,
        "summary": summary
    }


# ─────────────────────────────────────────────────────────────────────────────
# 5. Short Expiry & Expired List (from hospital_pharmacystock & hospital_vendor)
# ─────────────────────────────────────────────────────────────────────────────
def get_drug_short_expiry_report_data(hms_db, params):
    scope = (params.get('scope') or 'DRUG PURCHASE').strip()
    search_q = (params.get('search') or '').lower().strip()
    days_thresh = int(params.get('days') or 90)

    sc_up = scope.upper()
    if 'ALL' in sc_up or 'CONSOLIDATED' in sc_up:
        target_outlets = ['OLET001', 'OLET002', 'OLET006']
    elif 'IP' in sc_up:
        target_outlets = ['OLET001']
    elif 'OP' in sc_up:
        target_outlets = ['OLET002']
    elif 'DRUG' in sc_up:
        target_outlets = ['OLET006']
    else:
        target_outlets = ['OLET001', 'OLET002', 'OLET006']

    outlet_labels = {
        'OLET001': 'IP PHARMACY',
        'OLET002': 'OP PHARMACY',
        'OLET006': 'DRUG PURCHASE',
    }

    items_map = {
        str(it.get('item_id')): str(it.get('item_name') or '').strip()
        for it in hms_db['hospital_pharmacyitem'].find(
            {'is_active': True, 'is_blocked': {'$ne': True}},
            {'item_id': 1, 'item_name': 1, '_id': 0}
        )
        if it.get('item_id') is not None
    }

    stocks = hms_db['hospital_pharmacystock'].find(
        {'outlet_code': {'$in': target_outlets}},
        {
            'outlet_code': 1, 'item_id': 1, 'batch_number': 1, 'expiry_date': 1,
            'total_stock': 1, 'sold_quantity': 1, 'transferred_out_quantity': 1,
            'grn_return_quantity': 1, 'blocked_quantity': 1, 'sales_return_quantity': 1,
            'Selling_Price': 1, 'mrp': 1, '_id': 0
        }
    )

    rows_unsorted = []
    now = datetime.now()

    for s in stocks:
        iid = str(s.get('item_id') or '').strip()
        iname = items_map.get(iid)
        if not iname:
            continue

        qty = clean_num(s.get('total_stock')) - (
            clean_num(s.get('sold_quantity'))
            + clean_num(s.get('transferred_out_quantity'))
            + clean_num(s.get('grn_return_quantity'))
            + clean_num(s.get('blocked_quantity'))
            - clean_num(s.get('sales_return_quantity'))
        )
        if qty <= 0:
            continue

        exp_val = s.get('expiry_date')
        exp_dt = None
        if isinstance(exp_val, datetime):
            exp_dt = exp_val
        elif exp_val:
            exp_str = str(exp_val).strip()[:10]
            for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
                try:
                    exp_dt = datetime.strptime(exp_str, fmt)
                    break
                except Exception:
                    continue
        if not exp_dt:
            continue

        days_left = (exp_dt.date() - now.date()).days
        if days_left > days_thresh:
            continue

        bno = str(s.get('batch_number') or '-').strip()
        status_tag = (
            "EXPIRED" if days_left <= 0
            else ("CRITICAL (<30d)" if days_left <= 30
            else ("WARNING (<60d)" if days_left <= 60
            else "NEAR EXPIRY (<90d)"))
        )
        cost = clean_num(s.get('Selling_Price')) or clean_num(s.get('mrp'))
        oc = str(s.get('outlet_code') or '').strip().upper()
        oname = outlet_labels.get(oc, oc)

        if search_q and search_q not in f"{iname} {bno} {status_tag} {oname}".lower():
            continue

        rows_unsorted.append({
            "item_name": iname,
            "batch_number": bno,
            "expiry_date": exp_dt.strftime("%d/%m/%Y"),
            "days_left": days_left,
            "remaining_qty": int(qty) if qty == int(qty) else round(qty, 2),
            "unit_cost": round(cost, 2),
            "loss_exposure": round(qty * cost, 2),
            "status": status_tag,
            "scope": oname,
        })

    rows_unsorted.sort(key=lambda r: (r["days_left"], r["item_name"].upper()))
    records = []
    for idx, r in enumerate(rows_unsorted, start=1):
        r["sno"] = idx
        records.append(r)

    columns = [
        {"key": "sno", "label": "S/No", "width": "60px"},
        {"key": "item_name", "label": "Medicine / Product Name", "width": "240px"},
        {"key": "batch_number", "label": "Batch No", "width": "120px"},
        {"key": "expiry_date", "label": "Expiry Date", "width": "110px"},
        {"key": "days_left", "label": "Days Left", "width": "90px", "align": "center"},
        {"key": "remaining_qty", "label": "Stock Qty", "width": "100px", "align": "right"},
        {"key": "unit_cost", "label": "Unit Cost", "width": "110px", "align": "right"},
        {"key": "loss_exposure", "label": "Value at Risk", "width": "120px", "align": "right"},
        {"key": "status", "label": "Risk Alert", "width": "140px"}
    ]

    summary = {
        "total_at_risk_batches": len(records),
        "expired_batches": sum(1 for r in records if r["days_left"] <= 0),
        "critical_near_expiry": sum(1 for r in records if 0 < r["days_left"] <= 60),
        "total_loss_exposure": round(sum(r["loss_exposure"] for r in records), 2)
    }

    return {
        "title": f"Short Expiry & Expired List ({scope})",
        "columns": columns,
        "data": records,
        "summary": summary
    }


# ─────────────────────────────────────────────────────────────────────────────
# 6. Purchase Return & Debit Notes (from hospital_purchasereturn & hospital_vendor)
# ─────────────────────────────────────────────────────────────────────────────
def get_drug_purchase_return_report_data(hms_db, params):
    scope = params.get('scope', 'DRUG PURCHASE')
    search_q = params.get('search', '').lower().strip()
    from_date = params.get('from_date')
    to_date = params.get('to_date')

    v_map, _ = get_vendor_map(hms_db)
    returns = list(hms_db['hospital_purchasereturn'].find({"is_active": {"$ne": False}}).sort("created_date", -1))

    records = []
    sno = 1
    tot_ret = 0.0

    for pr in returns:
        if (from_date or to_date) and not match_date_range(pr, from_date, to_date, use_grn_date=True):
            continue
        vid = str(pr.get('vendor_id') or '').strip()
        v_name = v_map.get(vid, {}).get('name') or pr.get('vendor_name') or (f"Vendor #{vid}" if vid else '-')
        items = parse_items_json(pr.get('items'))
        item_title = (items[0].get('name') or items[0].get('item_name')) if (items and isinstance(items[0], dict)) else (pr.get('item_name') or '-')
        ret_qty = sum(clean_num(it.get('quantity') or it.get('return_qty') or it.get('returned_qty') or 0) for it in items if isinstance(it, dict)) or clean_num(pr.get('returned_qty') or 0)
        ret_val = round(clean_num(pr.get('total_amount') or pr.get('net_amount') or pr.get('return_amount') or 0), 2)
        pr_dt = to_date_obj(pr.get('date') or pr.get('return_date') or pr.get('created_date'))
        dt_str = pr_dt.strftime("%d/%m/%Y") if pr_dt else '-'

        row = {
            "sno": sno,
            "debit_note_no": pr.get('debit_note_no') or pr.get('return_no') or pr.get('purchase_return_no') or str(pr.get('_id', '')),
            "date": dt_str,
            "grn_number": pr.get('grn_number') or pr.get('draft_number') or '-',
            "vendor_name": v_name,
            "item_name": item_title,
            "returned_qty": ret_qty,
            "return_reason": pr.get('reason') or pr.get('remarks') or '-',
            "debit_amount": ret_val,
            "status": str(pr.get('status') or ('APPROVED' if pr.get('is_approved') else 'PENDING')).upper()
        }

        if search_q and search_q not in f"{row['debit_note_no']} {v_name} {item_title} {row['grn_number']}".lower():
            continue

        tot_ret += ret_val
        records.append(row)
        sno += 1

    columns = [
        {"key": "sno", "label": "S/No", "width": "60px"},
        {"key": "debit_note_no", "label": "Debit Note No", "width": "130px"},
        {"key": "date", "label": "Date", "width": "110px"},
        {"key": "grn_number", "label": "Ref GRN No", "width": "130px"},
        {"key": "vendor_name", "label": "Supplier / Vendor", "width": "220px"},
        {"key": "item_name", "label": "Drug Item", "width": "200px"},
        {"key": "returned_qty", "label": "Return Qty", "width": "100px", "align": "right"},
        {"key": "return_reason", "label": "Reason for Return", "width": "200px"},
        {"key": "debit_amount", "label": "Debit Note Value", "width": "130px", "align": "right"},
        {"key": "status", "label": "Status", "width": "160px"}
    ]

    summary = {
        "total_debit_notes": len(records),
        "total_returned_value": round(tot_ret, 2)
    }

    return {
        "title": f"Purchase Return & Debit Notes ({scope})",
        "columns": columns,
        "data": records,
        "summary": summary
    }


# ─────────────────────────────────────────────────────────────────────────────
# 7. Non-Moving Items Report (from hospital_pharmacystock & hospital_pharmacyitem)
# ─────────────────────────────────────────────────────────────────────────────
def get_drug_non_moving_report_data(hms_db, params):
    scope = params.get('scope', 'DRUG PURCHASE')
    search_q = params.get('search', '').lower().strip()
    try:
        days_thresh = max(0, int(params.get('days') or 30))
    except (ValueError, TypeError):
        days_thresh = 30

    now = datetime.now().date()
    stocks = list(hms_db['hospital_pharmacystock'].find(
        {"sold_quantity": {"$in": [0, "0", None]}, "total_stock": {"$gt": 0}},
        {"item_id": 1, "batch_number": 1, "total_stock": 1, "Selling_Price": 1, "MRP": 1, "created_date": 1, "lastmodified_date": 1}
    ).limit(500))
    items_map = {str(it.get('item_id')): it.get('item_name', '') for it in hms_db['hospital_pharmacyitem'].find({}, {'item_id': 1, 'item_name': 1})}

    records = []
    sno = 1
    tot_idle = 0.0

    for s in stocks:
        iid = str(s.get('item_id') or '').strip()
        iname = items_map.get(iid) or f"Medicine #{iid}"
        bno = s.get('batch_number') or '-'
        qty = clean_num(s.get('total_stock', 0))
        cost = clean_num(s.get('Selling_Price') or s.get('MRP') or 0)
        idle_val = round(qty * cost, 2)
        ref_dt = to_date_obj(s.get('lastmodified_date') or s.get('created_date'))
        idle_days = max(0, (now - ref_dt).days) if ref_dt else 0

        if idle_days < days_thresh:
            continue

        row = {
            "sno": sno,
            "item_name": iname,
            "batch_number": bno,
            "idle_days": idle_days,
            "stock_quantity": qty,
            "unit_price": cost,
            "idle_capital": idle_val,
            "category": "SLOW MOVING" if idle_days < 120 else "DEAD STOCK",
            "scope": scope
        }

        if search_q and search_q not in f"{iname} {bno}".lower():
            continue

        tot_idle += idle_val
        records.append(row)
        sno += 1

    columns = [
        {"key": "sno", "label": "S/No", "width": "60px"},
        {"key": "item_name", "label": "Medicine / Product Name", "width": "250px"},
        {"key": "batch_number", "label": "Batch No", "width": "120px"},
        {"key": "idle_days", "label": "Idle Days", "width": "100px", "align": "center"},
        {"key": "stock_quantity", "label": "Idle Qty", "width": "100px", "align": "right"},
        {"key": "unit_price", "label": "Unit Cost", "width": "110px", "align": "right"},
        {"key": "idle_capital", "label": "Blocked Capital", "width": "130px", "align": "right"},
        {"key": "category", "label": "Stock Health", "width": "130px"}
    ]

    summary = {
        "non_moving_batches": len(records),
        "total_dead_stock_units": sum(r["stock_quantity"] for r in records),
        "total_idle_capital": round(tot_idle, 2)
    }

    return {
        "title": f"Non-Moving Items Report (Dead Stock) ({scope})",
        "columns": columns,
        "data": records,
        "summary": summary
    }


# ─────────────────────────────────────────────────────────────────────────────
# 8. Reorder Level Indication (from hospital_pharmacyitem & hospital_pharmacystock)
# ─────────────────────────────────────────────────────────────────────────────
def get_drug_reorder_level_report_data(hms_db, params):
    scope = params.get('scope', 'DRUG PURCHASE')
    search_q = params.get('search', '').lower().strip()

    stock_by_item = {}
    for agg in hms_db['hospital_pharmacystock'].aggregate([
        {"$group": {"_id": "$item_id", "qty": {"$sum": "$total_stock"}}}
    ]):
        if agg.get("_id") is not None:
            stock_by_item[str(agg["_id"]).strip()] = clean_num(agg.get("qty"))

    items = list(hms_db['hospital_pharmacyitem'].find(
        {"is_active": True},
        {"item_id": 1, "item_name": 1, "category": 1, "reorder_level": 1}
    ))
    records = []
    sno = 1

    for it in items:
        iid = str(it.get('item_id') or '').strip()
        iname = it.get('item_name', '')
        reorder = clean_num(it.get('reorder_level') or 0)
        if reorder <= 0:
            continue
        cur_stock = round(stock_by_item.get(iid, 0.0), 0)
        if cur_stock >= reorder:
            continue
        shortage = max(0, reorder - cur_stock)
        suggested = max(reorder * 2, shortage * 2)

        row = {
            "sno": sno,
            "item_name": iname,
            "category": it.get('category') or '-',
            "current_stock": cur_stock,
            "reorder_threshold": reorder,
            "shortage": shortage,
            "suggested_order": suggested,
            "urgency": "CRITICAL" if cur_stock <= (reorder * 0.3) else "ORDER RECOMMENDED"
        }

        if search_q and search_q not in f"{iname} {row['category']}".lower():
            continue

        records.append(row)
        sno += 1

    columns = [
        {"key": "sno", "label": "S/No", "width": "60px"},
        {"key": "item_name", "label": "Medicine / Product Name", "width": "250px"},
        {"key": "category", "label": "Category", "width": "130px"},
        {"key": "current_stock", "label": "Current Stock", "width": "110px", "align": "right"},
        {"key": "reorder_threshold", "label": "Reorder Level", "width": "110px", "align": "right"},
        {"key": "shortage", "label": "Shortage Qty", "width": "110px", "align": "right"},
        {"key": "suggested_order", "label": "Suggested PO Qty", "width": "130px", "align": "right"},
        {"key": "urgency", "label": "Priority", "width": "150px"}
    ]

    summary = {
        "low_stock_items": len(records),
        "critical_reorders": sum(1 for r in records if r["urgency"] == "CRITICAL")
    }

    return {
        "title": f"Reorder Level Indication ({scope})",
        "columns": columns,
        "data": records,
        "summary": summary
    }


# ─────────────────────────────────────────────────────────────────────────────
# 9. Barcode Entry & Rack Classification (from hospital_pharmacyitem)
# ─────────────────────────────────────────────────────────────────────────────
def get_drug_rack_classification_report_data(hms_db, params):
    scope = params.get('scope', 'DRUG PURCHASE')
    search_q = params.get('search', '').lower().strip()

    items = list(hms_db['hospital_pharmacyitem'].find({"is_active": True}).limit(500))
    records = []
    sno = 1
    unique_racks = set()
    unique_shelves = set()

    for it in items:
        iname = it.get('item_name', '')
        rack_no = it.get('OP_rack_no') if scope == 'OP PHARMACY' else (it.get('IP_rack_no') or it.get('G_rack_no') or '')
        shelf_no = it.get('OP_shelf_no') if scope == 'OP PHARMACY' else (it.get('IP_shelf_no') or it.get('G_shelf_no') or '')
        barcode = str(it.get('barcode') or it.get('ean_code') or f"890{str(it.get('item_id', '')).zfill(9)}")

        r_str = str(rack_no).strip() or '-'
        s_str = str(shelf_no).strip() or '-'
        if r_str != '-':
            unique_racks.add(r_str)
        if s_str != '-':
            unique_shelves.add(s_str)

        row = {
            "sno": sno,
            "item_name": iname,
            "barcode": barcode,
            "category": it.get('category') or '-',
            "rack_no": r_str,
            "shelf_no": s_str,
            "outlet": scope
        }

        if search_q and search_q not in f"{iname} {barcode} {row['rack_no']}".lower():
            continue

        records.append(row)
        sno += 1

    columns = [
        {"key": "sno", "label": "S/No", "width": "60px"},
        {"key": "item_name", "label": "Drug Item Name", "width": "260px"},
        {"key": "barcode", "label": "Barcode / EAN", "width": "150px"},
        {"key": "category", "label": "Formulation / Category", "width": "150px"},
        {"key": "rack_no", "label": "Designated Rack", "width": "130px"},
        {"key": "shelf_no", "label": "Designated Shelf", "width": "130px"},
        {"key": "outlet", "label": "Location / Outlet", "width": "140px"}
    ]

    summary = {
        "mapped_items": len(records),
        "total_active_racks": len(unique_racks),
        "total_active_shelves": len(unique_shelves)
    }

    return {
        "title": f"Barcode Entry & Rack Classification ({scope})",
        "columns": columns,
        "data": records,
        "summary": summary
    }


# ─────────────────────────────────────────────────────────────────────────────
# 10. Stores GRN General Report (from hospital_grn & hospital_vendor)
# ─────────────────────────────────────────────────────────────────────────────
def get_drug_grn_general_report_data(hms_db, params):
    # Returns itemized line-by-line GRN detail
    scope = params.get('scope', 'DRUG PURCHASE')
    search_q = params.get('search', '').lower().strip()
    from_date = params.get('from_date')
    to_date = params.get('to_date')

    v_map, _ = get_vendor_map(hms_db)
    grns = list(hms_db['hospital_grn'].find({"is_active": {"$ne": False}}))

    records = []
    sno = 1
    tot_item_val = 0.0
    tot_taxable_val = 0.0
    tot_tax_val = 0.0

    for g in grns:
        if not filter_grn_by_scope(g, scope):
            continue
        if not match_date_range(g, from_date, to_date, use_grn_date=True):
            continue

        vid = str(g.get('vendor_id') or '').strip()
        v_name = v_map.get(vid, {}).get('name') or g.get('vendor_name') or f"Vendor #{vid}"
        grn_no = g.get('grn_number') or g.get('draft_number')
        inv_no = g.get('invoice_no') or '-'
        inv_dt = str(g.get('invoice_date') or g.get('date') or '')[:10]

        items = parse_items_json(g.get('items'))
        for it in items:
            if not isinstance(it, dict):
                continue
            iname = it.get('name') or 'Pharmaceutical Medicine'
            bno = it.get('batch', '-')
            exp = it.get('expiry', '-')
            qty = clean_num(it.get('quantity') or it.get('qty') or 0)
            free = clean_num(it.get('free') or it.get('free_qty') or 0)
            price = clean_num(it.get('unit_price') or it.get('packing_price') or it.get('item_value') or 0)
            mrp = clean_num(it.get('mrp') or it.get('max_packing_mrp') or 0)

            gross = qty * price
            disc_amt = clean_num(it.get('purchase_discount_amt') or 0)
            if disc_amt == 0 and clean_num(it.get('purchase_discount') or 0) > 0:
                disc_amt = gross * clean_num(it.get('purchase_discount')) / 100.0

            deduct_disc = it.get('deduct_discount_for_tax', True)
            explicit_taxable = clean_num(it.get('taxable_amount') or 0)
            if explicit_taxable > 0:
                taxable = explicit_taxable
            else:
                taxable = max(0.0, gross - disc_amt) if deduct_disc else gross

            cgst_a = clean_num(it.get('cgst_amt') or 0)
            sgst_a = clean_num(it.get('sgst_amt') or 0)
            igst_a = clean_num(it.get('igst_amt') or 0)
            tax_amt = cgst_a + sgst_a + igst_a
            tax_rate = clean_num(it.get('purchase_tax_rate') or 0)
            if tax_amt == 0 and tax_rate > 0:
                tax_amt = taxable * tax_rate / 100.0

            cost = (taxable + tax_amt) if deduct_disc else (max(0.0, gross - disc_amt) + tax_amt)

            row = {
                "sno": sno,
                "grn_number": grn_no,
                "invoice_no": inv_no,
                "date": inv_dt,
                "vendor_name": v_name,
                "item_name": iname,
                "batch": bno,
                "expiry": exp,
                "quantity": qty,
                "free_qty": free,
                "unit_rate": round(price, 2),
                "mrp": round(mrp, 2),
                "discount_amount": round(disc_amt, 2),
                "taxable_amount": round(taxable, 2),
                "tax_amount": round(tax_amt, 2),
                "total_cost": round(cost, 2)
            }

            if search_q and search_q not in f"{grn_no} {inv_no} {v_name} {iname} {bno}".lower():
                continue

            tot_taxable_val += taxable
            tot_tax_val += tax_amt
            tot_item_val += cost
            records.append(row)
            sno += 1

    columns = [
        {"key": "sno", "label": "S/No", "width": "60px"},
        {"key": "grn_number", "label": "GRN No", "width": "130px"},
        {"key": "invoice_no", "label": "Invoice No", "width": "120px"},
        {"key": "date", "label": "Date", "width": "100px"},
        {"key": "vendor_name", "label": "Drug Supplier (Vendor)", "width": "200px"},
        {"key": "item_name", "label": "Medicine Name", "width": "220px"},
        {"key": "batch", "label": "Batch", "width": "110px"},
        {"key": "expiry", "label": "Expiry", "width": "90px"},
        {"key": "quantity", "label": "Billed Qty", "width": "90px", "align": "right"},
        {"key": "free_qty", "label": "Free", "width": "70px", "align": "right"},
        {"key": "unit_rate", "label": "Unit Rate", "width": "100px", "align": "right"},
        {"key": "mrp", "label": "MRP", "width": "95px", "align": "right"},
        {"key": "taxable_amount", "label": "Taxable Amt", "width": "115px", "align": "right"},
        {"key": "tax_amount", "label": "Tax Amt", "width": "95px", "align": "right"},
        {"key": "total_cost", "label": "Line Total", "width": "120px", "align": "right"}
    ]

    summary = {
        "total_line_items": len(records),
        "total_received_qty": sum(r["quantity"] + r["free_qty"] for r in records),
        "total_taxable_amount": round(tot_taxable_val, 2),
        "total_tax_amount": round(tot_tax_val, 2),
        "total_grn_value": round(tot_item_val, 2)
    }

    return {
        "title": f"Drug Purchase GRN General Report ({scope})",
        "columns": columns,
        "data": records,
        "summary": summary
    }


# ─────────────────────────────────────────────────────────────────────────────
# 11. Stores ABC & VED Analysis Report (from hospital_grn & hospital_pharmacyitem)
# ─────────────────────────────────────────────────────────────────────────────
def get_drug_abc_ved_report_data(hms_db, params):
    scope = params.get('scope', 'DRUG PURCHASE')
    search_q = params.get('search', '').lower().strip()

    # Aggregate actual spend from non-cancelled GRNs
    spend_by_item = {}
    for g in hms_db['hospital_grn'].find({"is_active": {"$ne": False}}, {"items": 1}):
        for it in parse_items_json(g.get('items')):
            if isinstance(it, dict):
                iid = str(it.get('item_id') or it.get('id') or '').strip()
                qty = clean_num(it.get('quantity') or it.get('qty') or 0)
                price = clean_num(it.get('unit_price') or it.get('packing_price') or it.get('item_value') or 0)
                if iid:
                    spend_by_item[iid] = spend_by_item.get(iid, 0.0) + (qty * price)

    items = list(hms_db['hospital_pharmacyitem'].find({"is_active": True}, {"item_id": 1, "item_name": 1, "category": 1, "high_risk": 1, "ved_category": 1}))
    records = []
    sno = 1

    for it in items:
        iid = str(it.get('item_id') or '').strip()
        iname = it.get('item_name', '')
        annual_spend = round(spend_by_item.get(iid, 0.0), 2)
        abc = "A (High Value)" if annual_spend >= 150000 else ("B (Medium Value)" if annual_spend >= 60000 else "C (Low Value)")
        ved_raw = str(it.get('ved_category') or '').strip().upper()
        if it.get('high_risk') or ved_raw == 'V':
            ved = "Vital (Life Saving)"
        elif ved_raw == 'E':
            ved = "Essential"
        else:
            ved = "Desirable"

        row = {
            "sno": sno,
            "item_name": iname,
            "category": it.get('category') or '-',
            "annual_spend": annual_spend,
            "abc_class": abc,
            "ved_class": ved,
            "composite_matrix": f"{abc[0]}-{ved[0]}",
            "control_policy": "Strict Daily Control" if "A" in abc or "Vital" in ved else "Routine Periodic Review"
        }

        if search_q and search_q not in f"{iname} {abc} {ved}".lower():
            continue

        records.append(row)
        sno += 1

    columns = [
        {"key": "sno", "label": "S/No", "width": "60px"},
        {"key": "item_name", "label": "Medicine / Product Name", "width": "250px"},
        {"key": "category", "label": "Category", "width": "120px"},
        {"key": "annual_spend", "label": "Annual Spend", "width": "130px", "align": "right"},
        {"key": "abc_class", "label": "ABC Category", "width": "140px"},
        {"key": "ved_class", "label": "VED Criticality", "width": "150px"},
        {"key": "composite_matrix", "label": "Matrix", "width": "80px", "align": "center"},
        {"key": "control_policy", "label": "Inventory Control Policy", "width": "180px"}
    ]

    summary = {
        "analyzed_medicines": len(records),
        "class_a_items": sum(1 for r in records if "A" in r["abc_class"]),
        "vital_drugs": sum(1 for r in records if "Vital" in r["ved_class"])
    }

    return {
        "title": f"Drug Purchase ABC & VED Analysis Report ({scope})",
        "columns": columns,
        "data": records,
        "summary": summary
    }


# ─────────────────────────────────────────────────────────────────────────────
# 12. Department-Based Indent Report
# ─────────────────────────────────────────────────────────────────────────────
def get_drug_indent_report_data(hms_db, params):
    scope = params.get('scope', 'DRUG PURCHASE')
    search_q = params.get('search', '').lower().strip()
    from_date = params.get('from_date')
    to_date = params.get('to_date')

    intents = list(hms_db['hospital_storesintent'].find({"is_active": {"$ne": False}}).sort("created_date", -1).limit(300))
    records = []
    sno = 1

    for ind in intents:
        if (from_date or to_date) and not match_date_range(ind, from_date, to_date, use_grn_date=True):
            continue
        ind_no = str(ind.get('intent_id') or ind.get('indent_no') or '-')
        dname = str(ind.get('department') or '-')
        r_dt_obj = to_date_obj(ind.get('date') or ind.get('created_date'))
        r_dt = r_dt_obj.strftime("%d/%m/%Y") if r_dt_obj else '-'
        status_val = "APPROVED & ISSUED" if ind.get('is_approved') else ("PENDING STORE APPROVAL" if ind.get('is_hod_approved') else "PENDING HOD APPROVAL")

        for it in parse_items_json(ind.get('items')):
            if not isinstance(it, dict):
                continue
            iname = str(it.get('name') or it.get('item_name') or '-')
            req_qty = clean_num(it.get('quantity') or it.get('requested_qty') or 0)
            app_qty = clean_num(it.get('approved_quantity') or 0)

            row = {
                "sno": sno,
                "indent_no": ind_no,
                "date": r_dt,
                "department": dname,
                "item_name": iname,
                "requested_qty": req_qty,
                "approved_qty": app_qty,
                "status": status_val
            }
            if search_q and search_q not in f"{ind_no} {dname} {iname}".lower():
                continue
            records.append(row)
            sno += 1

    columns = [
        {"key": "sno", "label": "S/No", "width": "60px"},
        {"key": "indent_no", "label": "Indent No", "width": "130px"},
        {"key": "date", "label": "Date", "width": "110px"},
        {"key": "department", "label": "Hospital Department", "width": "200px"},
        {"key": "item_name", "label": "Requested Drug Item", "width": "220px"},
        {"key": "requested_qty", "label": "Requested Qty", "width": "110px", "align": "right"},
        {"key": "approved_qty", "label": "Approved Qty", "width": "110px", "align": "right"},
        {"key": "status", "label": "Approval Status", "width": "160px"}
    ]

    summary = {
        "total_indents": len(records),
        "issued_indents": sum(1 for r in records if "ISSUED" in r["status"]),
        "pending_approvals": sum(1 for r in records if "PENDING" in r["status"])
    }

    return {
        "title": f"Department-Based Indent Report ({scope})",
        "columns": columns,
        "data": records,
        "summary": summary
    }


# ─────────────────────────────────────────────────────────────────────────────
# 12B. Stores Intent Approval Report (from Drug Purchase)
# ─────────────────────────────────────────────────────────────────────────────
def get_drug_intent_approval_report_data(hms_db, params):
    scope = params.get('scope', 'DRUG PURCHASE')
    search_q = params.get('search', '').lower().strip()
    from_date = params.get('from_date')
    to_date = params.get('to_date')

    intents = list(hms_db['hospital_storesintent'].find({"is_active": {"$ne": False}}).sort("created_date", -1).limit(300))
    records = []
    sno = 1

    for ind in intents:
        if (from_date or to_date) and not match_date_range(ind, from_date, to_date, use_grn_date=True):
            continue
        ind_no = str(ind.get('intent_id') or '-')
        dname = str(ind.get('department') or '-')
        r_dt_obj = to_date_obj(ind.get('date') or ind.get('created_date'))
        r_dt = r_dt_obj.strftime("%d/%m/%Y") if r_dt_obj else '-'
        status_val = "APPROVED" if ind.get('is_approved') else (str(ind.get('hod_status') or 'PENDING').upper())
        approved_by = str(ind.get('approved_by') or ind.get('hod_approved_by') or '-')

        for it in parse_items_json(ind.get('items')):
            if not isinstance(it, dict):
                continue
            iname = str(it.get('name') or it.get('item_name') or '-')
            req_qty = clean_num(it.get('quantity') or 0)
            app_qty = clean_num(it.get('approved_quantity') or 0)

            row = {
                "sno": sno,
                "intent_no": ind_no,
                "date": r_dt,
                "requesting_unit": dname,
                "medicine_name": iname,
                "requested_qty": req_qty,
                "approved_qty": app_qty,
                "approved_by": approved_by,
                "approval_status": status_val
            }
            if search_q and search_q not in f"{ind_no} {dname} {iname} {status_val}".lower():
                continue
            records.append(row)
            sno += 1

    columns = [
        {"key": "sno", "label": "S/No", "width": "60px"},
        {"key": "intent_no", "label": "Intent No", "width": "130px"},
        {"key": "date", "label": "Intent Date", "width": "110px"},
        {"key": "requesting_unit", "label": "Department / Unit", "width": "190px"},
        {"key": "medicine_name", "label": "Drug / Medicine Name", "width": "230px"},
        {"key": "requested_qty", "label": "Requested Qty", "width": "110px", "align": "right"},
        {"key": "approved_qty", "label": "Approved Qty", "width": "110px", "align": "right"},
        {"key": "approved_by", "label": "Approved By", "width": "150px"},
        {"key": "approval_status", "label": "Status", "width": "160px"}
    ]

    summary = {
        "total_intents": len(records),
        "approved": sum(1 for r in records if "APPROVED" in r["approval_status"]),
        "pending": sum(1 for r in records if "REVIEW" in r["approval_status"])
    }

    return {
        "title": f"Drug Purchase Intent Approval Report ({scope})",
        "columns": columns,
        "data": records,
        "summary": summary
    }




# ─────────────────────────────────────────────────────────────────────────────
# 13. Opening Stock Audit Report (from hospital_pharmacyitem & hospital_pharmacystock)
# ─────────────────────────────────────────────────────────────────────────────
def get_drug_opening_stock_report_data(hms_db, params):
    scope = (params.get('scope') or 'DRUG PURCHASE').strip()
    search_q = (params.get('search') or '').lower().strip()
    now_dt = datetime.now()
    fy_year = now_dt.year if now_dt.month >= 4 else now_dt.year - 1
    default_fy_start = f"{fy_year}-04-01"

    from_date = parse_date_str(params.get('from_date')) or datetime.strptime(default_fy_start, "%Y-%m-%d").date()
    to_date = parse_date_str(params.get('to_date')) or now_dt.date()

    # Build item_id -> (item_name, brand_name) lookup from active unblocked pharmacy items
    brand_by_name = {}
    id_by_name = {}
    for it in hms_db['hospital_pharmacyitem'].find(
        {'is_active': True, 'is_blocked': {'$ne': True}},
        {'item_id': 1, 'item_name': 1, 'brand_name': 1, '_id': 0}
    ):
        iid = it.get('item_id', '-')
        iname = str(it.get('item_name') or '').strip()
        bname = str(it.get('brand_name') or iname).strip()
        if iname:
            id_by_name[iname.upper()] = iid
            brand_by_name[iname.upper()] = bname

    # Compute real opening stock by rolling back movements from [from_date .. to_date]
    ss_res = get_drug_stock_and_sale_report_data(hms_db, {
        'scope': scope,
        'search': search_q,
        'from_date': from_date.strftime("%Y-%m-%d"),
        'to_date': to_date.strftime("%Y-%m-%d"),
    })

    audit_date_str = from_date.strftime("%d/%m/%Y")
    records = []
    tot_open_val = 0.0

    for row_ss in ss_res.get("data", []):
        open_qty = clean_num(row_ss.get("opening"))
        if open_qty <= 0:
            continue
        iname = str(row_ss.get("product") or "").strip()
        cl_stk = clean_num(row_ss.get("closing_stock"))
        pur_val = clean_num(row_ss.get("purchase_value"))
        unit_rate = round(pur_val / cl_stk, 2) if cl_stk > 0 and pur_val > 0 else 0.0
        val = round(open_qty * unit_rate, 2)
        tot_open_val += val

        records.append({
            "sno": len(records) + 1,
            "item_id": id_by_name.get(iname.upper(), "-"),
            "item_name": iname,
            "brand_name": brand_by_name.get(iname.upper(), iname),
            "audit_date": audit_date_str,
            "opening_stock": int(open_qty) if open_qty == int(open_qty) else round(open_qty, 2),
            "unit_rate": unit_rate,
            "total_opening_valuation": val,
            "audited_by": "SYSTEM STOCK LEDGER",
            "remarks": f"Computed opening balance as of {audit_date_str}",
            "scope": row_ss.get("outlet_name") or scope,
        })

    columns = [
        {"key": "sno", "label": "S/No", "width": "60px"},
        {"key": "item_id", "label": "Item Code", "width": "100px"},
        {"key": "item_name", "label": "Drug Item Name", "width": "240px"},
        {"key": "brand_name", "label": "Brand Name", "width": "180px"},
        {"key": "audit_date", "label": "Financial Year Start", "width": "130px"},
        {"key": "opening_stock", "label": "Opening Stock", "width": "110px", "align": "right"},
        {"key": "unit_rate", "label": "Unit Cost", "width": "110px", "align": "right"},
        {"key": "total_opening_valuation", "label": "Opening Valuation", "width": "140px", "align": "right"},
        {"key": "audited_by", "label": "Audited By", "width": "180px"}
    ]

    summary = {
        "audited_items": len(records),
        "total_opening_valuation": round(tot_open_val, 2)
    }

    return {
        "title": f"Opening Stock Audit Report ({scope})",
        "columns": columns,
        "data": records,
        "summary": summary
    }


# ─────────────────────────────────────────────────────────────────────────────
# 14. Stock and Sale Report (Opening, Purchase, S.Return, Dept.Receipts, Sales, Purch.Ret, Dept Iss, Cl. Stock, Pur.Value)
# ─────────────────────────────────────────────────────────────────────────────
def get_drug_stock_and_sale_report_data(hms_db, params):
    scope = (params.get('scope') or 'ALL (IP PHARMACY, OP PHARMACY, DRUG PURCHASE)').strip()
    search_q = (params.get('search') or '').lower().strip()
    vendor_filter = (params.get('vendor_id') or 'all').strip()
    from_date = parse_date_str(params.get('from_date'))
    to_date = parse_date_str(params.get('to_date'))

    now_dt = datetime.now()
    if not to_date:
        to_date = now_dt.date()
    if not from_date:
        from_date = to_date - timedelta(days=21)

    sc_up = scope.upper()
    if 'ALL' in sc_up or 'CONSOLIDATED' in sc_up:
        target_outlets = ['OLET001', 'OLET002', 'OLET006']
    elif 'IP' in sc_up:
        target_outlets = ['OLET001']
    elif 'OP' in sc_up:
        target_outlets = ['OLET002']
    elif 'DRUG' in sc_up:
        target_outlets = ['OLET006']
    else:
        target_outlets = ['OLET001', 'OLET002', 'OLET006']

    outlet_labels = {
        'OLET001': 'IP PHARMACY',
        'OLET002': 'OP PHARMACY',
        'OLET006': 'DRUG PURCHASE',
    }
    outlet_order = {'OLET001': 1, 'OLET002': 2, 'OLET006': 3}
    target_set = set(target_outlets)

    v_map, v_list = get_vendor_map(hms_db)

    # 1. Item master names (active & unblocked only)
    item_names = {}
    for it in hms_db['hospital_pharmacyitem'].find(
        {'is_active': True, 'is_blocked': {'$ne': True}},
        {'item_id': 1, 'item_name': 1, '_id': 0}
    ):
        iid = str(it.get('item_id') or '').strip()
        if iid:
            item_names[iid] = str(it.get('item_name') or '').strip()

    # 2. Current live available stock & fallback unit cost per (outlet_code, item_id)
    curr_stock = {}
    stock_cost = {}
    for s in hms_db['hospital_pharmacystock'].find(
        {'outlet_code': {'$in': target_outlets}},
        {
            'outlet_code': 1, 'item_id': 1, 'total_stock': 1,
            'sold_quantity': 1, 'transferred_out_quantity': 1,
            'grn_return_quantity': 1, 'blocked_quantity': 1,
            'sales_return_quantity': 1,
            'Selling_Price': 1, 'mrp': 1, '_id': 0
        }
    ):
        oc = str(s.get('outlet_code') or '').strip().upper()
        iid = str(s.get('item_id') or '').strip()
        if not oc or not iid or iid not in item_names:
            continue
        k = (oc, iid)
        avail = clean_num(s.get('total_stock')) - (
            clean_num(s.get('sold_quantity'))
            + clean_num(s.get('transferred_out_quantity'))
            + clean_num(s.get('grn_return_quantity'))
            + clean_num(s.get('blocked_quantity'))
            - clean_num(s.get('sales_return_quantity'))
        )
        curr_stock[k] = curr_stock.get(k, 0.0) + avail
        if k not in stock_cost:
            sp = clean_num(s.get('Selling_Price'))
            mrp = clean_num(s.get('mrp'))
            c = sp if sp > 0 else (mrp * 0.8 if mrp > 0 else 0.0)
            if c > 0:
                stock_cost[k] = c

    def _infer_outlet(doc):
        oc = str(doc.get('outlet_code') or '').strip().upper()
        if oc in outlet_labels:
            return oc
        cat = str(doc.get('purchase_category') or '').strip().upper()
        if 'IP' in cat:
            return 'OLET001'
        if 'OP' in cat:
            return 'OLET002'
        if 'DRUG' in cat:
            return 'OLET006'
        return ''

    def _to_ist_date(val):
        if isinstance(val, datetime):
            return (val + timedelta(hours=5, minutes=30)).date()
        return to_date_obj(val)

    # Movement accumulators
    purchase_qty = {}
    sret_qty = {}
    dept_rec_qty = {}
    sales_qty = {}
    pret_qty = {}
    dept_iss_qty = {}
    after_end_net = {}
    latest_vendor = {}
    latest_cost = {}

    # 3. Purchases (hospital_grn) - also captures latest vendor_id & unit_price
    grn_docs = list(hms_db['hospital_grn'].find(
        {'is_active': {'$ne': False}},
        {'outlet_code': 1, 'purchase_category': 1, 'grn_date': 1, 'created_date': 1, 'vendor_id': 1, 'status': 1, 'items': 1, '_id': 0}
    ))
    grn_docs.sort(key=lambda g: str(get_grn_date(g) or ''))
    for g in grn_docs:
        if str(g.get('status') or '').strip().lower() == 'cancelled':
            continue
        oc = _infer_outlet(g)
        vid = str(g.get('vendor_id') or '').strip()
        gd = _to_ist_date(get_grn_date(g))
        for it in parse_items_json(g.get('items')):
            if not isinstance(it, dict):
                continue
            iid = str(it.get('item_id') or '').strip()
            if not iid:
                continue
            if vid:
                latest_vendor[iid] = vid
            up = clean_num(it.get('unit_price'))
            if up > 0:
                latest_cost[iid] = up
            if oc not in target_set or not gd:
                continue
            qty = clean_num(it.get('total_stock')) or (clean_num(it.get('quantity')) + clean_num(it.get('free') or it.get('free_qty')))
            if qty <= 0:
                continue
            k = (oc, iid)
            if from_date <= gd <= to_date:
                purchase_qty[k] = purchase_qty.get(k, 0.0) + qty
            elif gd > to_date:
                after_end_net[k] = after_end_net.get(k, 0.0) + qty

    f_dt_buf = datetime.combine(from_date - timedelta(days=1), datetime.min.time())

    # 4. Sales Return (hospital_salesreturn)
    for sr in hms_db['hospital_salesreturn'].find(
        {'outlet_code': {'$in': target_outlets}, '$or': [{'return_bill_date': {'$gte': f_dt_buf}}, {'created_date': {'$gte': f_dt_buf}}]},
        {'outlet_code': 1, 'return_bill_date': 1, 'return_date': 1, 'created_date': 1, 'medicine_particulars': 1, 'returned_items': 1, '_id': 0}
    ):
        oc = str(sr.get('outlet_code') or '').strip().upper()
        sd = _to_ist_date(sr.get('return_bill_date') or sr.get('return_date') or sr.get('created_date'))
        if oc not in target_set or not sd or sd < from_date:
            continue
        meds = parse_items_json(sr.get('medicine_particulars')) or parse_items_json(sr.get('returned_items'))
        for it in meds:
            if not isinstance(it, dict):
                continue
            iid = str(it.get('item_id') or '').strip()
            qty = clean_num(it.get('return_qty') or it.get('qty'))
            if not iid or qty <= 0:
                continue
            k = (oc, iid)
            if sd <= to_date:
                sret_qty[k] = sret_qty.get(k, 0.0) + qty
            else:
                after_end_net[k] = after_end_net.get(k, 0.0) + qty

    # 5. Stock Transfer (hospital_stocktransfer) -> Dept.Receipts & Dept Iss
    for st in hms_db['hospital_stocktransfer'].find(
        {
            'is_verified': 'Verified',
            '$or': [{'outlet_code': {'$in': target_outlets}}, {'to_outlet': {'$in': target_outlets}}],
            '$and': [{'$or': [{'approved_date': {'$gte': f_dt_buf}}, {'created_date': {'$gte': f_dt_buf}}]}]
        },
        {'outlet_code': 1, 'to_outlet': 1, 'approved_date': 1, 'created_date': 1, 'items': 1, '_id': 0}
    ):
        from_oc = str(st.get('outlet_code') or '').strip().upper()
        to_oc = str(st.get('to_outlet') or '').strip().upper()
        td = _to_ist_date(st.get('approved_date') or st.get('created_date'))
        if not td or td < from_date:
            continue
        for it in parse_items_json(st.get('items')):
            if not isinstance(it, dict):
                continue
            iid = str(it.get('item_id') or '').strip()
            qty = clean_num(it.get('transferred_out_quantity') or it.get('quantity') or it.get('qty'))
            if not iid or qty <= 0:
                continue
            if to_oc in target_set:
                k = (to_oc, iid)
                if td <= to_date:
                    dept_rec_qty[k] = dept_rec_qty.get(k, 0.0) + qty
                else:
                    after_end_net[k] = after_end_net.get(k, 0.0) + qty
            if from_oc in target_set:
                k = (from_oc, iid)
                if td <= to_date:
                    dept_iss_qty[k] = dept_iss_qty.get(k, 0.0) + qty
                else:
                    after_end_net[k] = after_end_net.get(k, 0.0) - qty

    # 6. Sales (hospital_pharmacybilling)
    for pb in hms_db['hospital_pharmacybilling'].find(
        {'outlet_code': {'$in': target_outlets}, 'bill_date': {'$gte': f_dt_buf}, 'is_deleted': {'$ne': True}, 'is_active': {'$ne': False}},
        {'outlet_code': 1, 'bill_date': 1, 'billing_status': 1, 'medicine_particulars': 1, '_id': 0}
    ):
        if str(pb.get('billing_status') or '').strip().lower() not in ('paid', 'billed', 'completed'):
            continue
        oc = str(pb.get('outlet_code') or '').strip().upper()
        bd = _to_ist_date(pb.get('bill_date'))
        if oc not in target_set or not bd or bd < from_date:
            continue
        for it in parse_items_json(pb.get('medicine_particulars')):
            if not isinstance(it, dict):
                continue
            if bool(it.get('is_deleted')) or bool(it.get('deleted_is')):
                continue
            iid = str(it.get('item_id') or '').strip()
            qty = clean_num(it.get('dispatched_qty') or it.get('qty'))
            if not iid or qty <= 0:
                continue
            k = (oc, iid)
            if bd <= to_date:
                sales_qty[k] = sales_qty.get(k, 0.0) + qty
            else:
                after_end_net[k] = after_end_net.get(k, 0.0) - qty

    # 7. Purchase Return (hospital_purchasereturn)
    for pr in hms_db['hospital_purchasereturn'].find(
        {'outlet_code': {'$in': target_outlets}, '$or': [{'purchase_return_bill_date': {'$gte': f_dt_buf}}, {'created_date': {'$gte': f_dt_buf}}]},
        {'outlet_code': 1, 'purchase_return_bill_date': 1, 'created_date': 1, 'status': 1, 'items': 1, '_id': 0}
    ):
        if str(pr.get('status') or '').strip().lower() == 'cancelled':
            continue
        oc = str(pr.get('outlet_code') or '').strip().upper()
        prd = _to_ist_date(pr.get('purchase_return_bill_date') or pr.get('created_date'))
        if oc not in target_set or not prd or prd < from_date:
            continue
        for it in parse_items_json(pr.get('items')):
            if not isinstance(it, dict):
                continue
            iid = str(it.get('item_id') or '').strip()
            qty = clean_num(it.get('return_qty') or it.get('qty'))
            if not iid or qty <= 0:
                continue
            k = (oc, iid)
            if prd <= to_date:
                pret_qty[k] = pret_qty.get(k, 0.0) + qty
            else:
                after_end_net[k] = after_end_net.get(k, 0.0) - qty

    all_keys = (
        set(curr_stock.keys())
        | set(purchase_qty.keys())
        | set(sret_qty.keys())
        | set(dept_rec_qty.keys())
        | set(sales_qty.keys())
        | set(pret_qty.keys())
        | set(dept_iss_qty.keys())
    )

    rows_unsorted = []
    for k in all_keys:
        oc, iid = k
        pur = purchase_qty.get(k, 0.0)
        sret = sret_qty.get(k, 0.0)
        drec = dept_rec_qty.get(k, 0.0)
        sal = sales_qty.get(k, 0.0)
        pret = pret_qty.get(k, 0.0)
        diss = dept_iss_qty.get(k, 0.0)

        cl_stk = round(curr_stock.get(k, 0.0) - after_end_net.get(k, 0.0), 2)
        net_range = (pur + sret + drec) - (sal + pret + diss)
        opening = round(cl_stk - net_range, 2)

        if opening == 0 and pur == 0 and sret == 0 and drec == 0 and sal == 0 and pret == 0 and diss == 0 and cl_stk == 0:
            continue

        vid = latest_vendor.get(iid, '')
        if vendor_filter and vendor_filter.lower() != 'all' and vid != vendor_filter:
            continue

        iname = item_names.get(iid) or f"Item #{iid}"
        oname = outlet_labels.get(oc, oc)
        vname = v_map.get(vid, {}).get('name', '') if vid else ''

        if search_q and search_q not in f"{iname} {vid} {vname} {oname}".lower():
            continue

        ucost = latest_cost.get(iid) or stock_cost.get(k, 0.0)
        pval = round(cl_stk * ucost, 2)

        rows_unsorted.append({
            "_sort": (outlet_order.get(oc, 99), iname.upper()),
            "outlet_name": oname,
            "product": iname,
            "company": vid or "-",
            "company_name": vname,
            "opening": int(opening) if opening == int(opening) else opening,
            "purchase": int(pur) if pur == int(pur) else pur,
            "sales_return": int(sret) if sret == int(sret) else sret,
            "dept_receipts": int(drec) if drec == int(drec) else drec,
            "sales": int(sal) if sal == int(sal) else sal,
            "purchase_return": int(pret) if pret == int(pret) else pret,
            "dept_issue": int(diss) if diss == int(diss) else diss,
            "closing_stock": int(cl_stk) if cl_stk == int(cl_stk) else cl_stk,
            "purchase_value": pval,
        })

    rows_unsorted.sort(key=lambda r: r["_sort"])

    records = []
    tot_pur_value = 0.0
    tot_sales = 0.0
    tot_closing = 0.0
    for idx, r in enumerate(rows_unsorted, start=1):
        r.pop("_sort", None)
        r["sno"] = idx
        tot_pur_value += r["purchase_value"]
        tot_sales += r["sales"]
        tot_closing += r["closing_stock"]
        records.append(r)

    columns = [
        {"key": "sno", "label": "Sl No", "width": "60px"},
        {"key": "outlet_name", "label": "Outlet", "width": "130px"},
        {"key": "product", "label": "Product", "width": "240px"},
        {"key": "company", "label": "Company", "width": "100px"},
        {"key": "opening", "label": "Opening", "width": "90px", "align": "right"},
        {"key": "purchase", "label": "Purchase", "width": "90px", "align": "right"},
        {"key": "sales_return", "label": "S.Return", "width": "90px", "align": "right"},
        {"key": "dept_receipts", "label": "Dept.Receipts", "width": "110px", "align": "right"},
        {"key": "sales", "label": "Sales", "width": "90px", "align": "right"},
        {"key": "purchase_return", "label": "Purch.Ret", "width": "95px", "align": "right"},
        {"key": "dept_issue", "label": "Dept Iss", "width": "90px", "align": "right"},
        {"key": "closing_stock", "label": "Cl. Stock", "width": "95px", "align": "right"},
        {"key": "purchase_value", "label": "Pur.Value", "width": "120px", "align": "right"},
    ]

    summary = {
        "total_products": len(records),
        "total_sales_qty": round(tot_sales, 2),
        "total_closing_stock": round(tot_closing, 2),
        "total_purchase_value": round(tot_pur_value, 2),
    }

    return {
        "title": f"Stock and Sale Report ({from_date.strftime('%d/%m/%Y')} to {to_date.strftime('%d/%m/%Y')})",
        "columns": columns,
        "data": records,
        "summary": summary,
        "vendors": v_list,
    }


def _handle_report_request(request, data_fetcher):
    client = None
    try:
        from ..MasterAccountsReport.core_ledger_engine import get_db as _get_pooled_db
        client, hms_db, _ = _get_pooled_db()

        scope = (request.GET.get('scope') or request.GET.get('department') or 'DRUG PURCHASE').strip()
        params = {
            "scope": scope,
            "search": request.GET.get('search', ''),
            "vendor_id": request.GET.get('vendor_id', 'all'),
            "from_date": request.GET.get('from_date') or request.GET.get('start_date'),
            "to_date": request.GET.get('to_date') or request.GET.get('end_date'),
            "date_type": request.GET.get('date_type', 'grn'),
            "days": request.GET.get('days'),
            "status": request.GET.get('status')
        }

        res_data = data_fetcher(hms_db, params)
        if 'vendors' not in res_data or not res_data.get('vendors'):
            _, v_list = get_vendor_map(hms_db)
            res_data['vendors'] = v_list
        
        res_data['departments'] = [
            {"id": "ALL (IP PHARMACY, OP PHARMACY, DRUG PURCHASE)", "name": "CONSOLIDATED (ALL: IP, OP, DRUG PURCHASE)"},
            {"id": "IP PHARMACY", "name": "IP PHARMACY"},
            {"id": "OP PHARMACY", "name": "OP PHARMACY"},
            {"id": "DRUG PURCHASE", "name": "DRUG PURCHASE (CENTRAL)"}
        ]

        return Response({
            "success": True,
            "permission": "HMS-P-DPRD",
            "scope": scope,
            **res_data
        }, status=status.HTTP_200_OK)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"success": False, "error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# ─────────────────────────────────────────────────────────────────────────────
# 14 Separate Dedicated API Views for Drug Purchase Reports
# ─────────────────────────────────────────────────────────────────────────────
@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def drug_supplier_grn_report_view(request):
    """Supplier-Based GRN Report from hospital_grn & hospital_vendor"""
    return _handle_report_request(request, get_drug_supplier_grn_report_data)

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def drug_date_grn_report_view(request):
    """Date-Based GRN Report from hospital_grn, hospital_purchasereturn & hospital_vendor"""
    return _handle_report_request(request, get_drug_date_grn_report_data)

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def drug_purchase_analysis_report_view(request):
    """Purchase Analysis Report from hospital_grn & hospital_vendor"""
    return _handle_report_request(request, get_drug_purchase_analysis_report_data)

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def drug_supplier_wise_report_view(request):
    """Supplier-Wise List & Ledger from hospital_vendor & hospital_grn"""
    return _handle_report_request(request, get_drug_supplier_wise_report_data)

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def drug_previous_day_stock_report_view(request):
    """Previous Day / Daily Stock Report from hospital_pharmacystock"""
    return _handle_report_request(request, get_drug_previous_day_stock_report_data)

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def drug_short_expiry_report_view(request):
    """Short Expiry & Expired List from hospital_pharmacystock"""
    return _handle_report_request(request, get_drug_short_expiry_report_data)

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def drug_purchase_return_report_view(request):
    """Purchase Return & Debit Notes from hospital_purchasereturn / hospital_grn"""
    return _handle_report_request(request, get_drug_purchase_return_report_data)

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def drug_non_moving_items_report_view(request):
    """Non-Moving Items Report (Dead Stock) from hospital_pharmacystock"""
    return _handle_report_request(request, get_drug_non_moving_report_data)

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def drug_reorder_level_report_view(request):
    """Reorder Level Indication from hospital_pharmacystock"""
    return _handle_report_request(request, get_drug_reorder_level_report_data)

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def drug_rack_classification_report_view(request):
    """Barcode Entry & Rack Classification from hospital_pharmacystock"""
    return _handle_report_request(request, get_drug_rack_classification_report_data)

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def drug_grn_general_report_view(request):
    """Drug Purchase GRN General Report from hospital_grn"""
    return _handle_report_request(request, get_drug_grn_general_report_data)

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def drug_abc_ved_report_view(request):
    """Drug Purchase ABC & VED Analysis Report from hospital_pharmacystock"""
    return _handle_report_request(request, get_drug_abc_ved_report_data)

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def drug_department_indent_report_view(request):
    """Department-Based Indent Report from hospital_indent"""
    return _handle_report_request(request, get_drug_indent_report_data)

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def drug_intent_approval_report_view(request):
    """Drug Purchase Intent Approval Report from hospital_indent"""
    return _handle_report_request(request, get_drug_intent_approval_report_data)

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def drug_opening_stock_report_view(request):
    """Opening Stock Audit Report from hospital_pharmacyitem"""
    return _handle_report_request(request, get_drug_opening_stock_report_data)

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def drug_stock_and_sale_report_view(request):
    """Stock and Sale Report across IP Pharmacy, OP Pharmacy, and Drug Purchase"""
    return _handle_report_request(request, get_drug_stock_and_sale_report_data)


# ─────────────────────────────────────────────────────────────────────────────
# Main Unified Dispatcher View
# ─────────────────────────────────────────────────────────────────────────────
@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def drug_purchase_reports_dashboard_view(request):
    """
    Main Drug Purchase Reports API dispatcher.
    Uses separate functions to query drug purchase collections: hospital_grn and hospital_vendor.
    Supports ?report_key=<key>&scope=<scope>
    Protected by: HMS-P-DPRD
    """
    client = None
    try:
        from ..MasterAccountsReport.core_ledger_engine import get_db as _get_pooled_db
        client, hms_db, _ = _get_pooled_db()

        report_key = (request.GET.get('report_key') or request.GET.get('report_type') or '').lower().strip()
        scope = (request.GET.get('scope') or request.GET.get('department') or 'DRUG PURCHASE').strip()

        params = {
            "scope": scope,
            "search": request.GET.get('search', ''),
            "vendor_id": request.GET.get('vendor_id', 'all'),
            "from_date": request.GET.get('from_date') or request.GET.get('start_date'),
            "to_date": request.GET.get('to_date') or request.GET.get('end_date'),
            "date_type": request.GET.get('date_type', 'grn'),
            "days": request.GET.get('days'),
            "status": request.GET.get('status')
        }

        # Dispatch to separate specialized functions
        if 'date_grn' in report_key or 'stores_date_grn' in report_key:
            res_data = get_drug_date_grn_report_data(hms_db, params)
        elif 'supplier_grn' in report_key or 'stores_supplier_grn' in report_key:
            res_data = get_drug_supplier_grn_report_data(hms_db, params)
        elif 'purchase_analysis' in report_key:
            res_data = get_drug_purchase_analysis_report_data(hms_db, params)
        elif 'supplier_wise' in report_key:
            res_data = get_drug_supplier_wise_report_data(hms_db, params)
        elif 'previous_day' in report_key or 'daily_stock' in report_key:
            res_data = get_drug_previous_day_stock_report_data(hms_db, params)
        elif 'short_expiry' in report_key:
            res_data = get_drug_short_expiry_report_data(hms_db, params)
        elif 'purchase_return' in report_key or 'debit_note' in report_key:
            res_data = get_drug_purchase_return_report_data(hms_db, params)
        elif 'non_moving' in report_key or 'dead_stock' in report_key:
            res_data = get_drug_non_moving_report_data(hms_db, params)
        elif 'reorder' in report_key:
            res_data = get_drug_reorder_level_report_data(hms_db, params)
        elif 'rack' in report_key or 'barcode' in report_key:
            res_data = get_drug_rack_classification_report_data(hms_db, params)
        elif 'grn_general' in report_key:
            res_data = get_drug_grn_general_report_data(hms_db, params)
        elif 'abc_ved' in report_key:
            res_data = get_drug_abc_ved_report_data(hms_db, params)
        elif 'intent_approval' in report_key:
            res_data = get_drug_intent_approval_report_data(hms_db, params)
        elif 'indent' in report_key:
            res_data = get_drug_indent_report_data(hms_db, params)
        elif 'stock_and_sale' in report_key or 'stock_sale' in report_key:
            res_data = get_drug_stock_and_sale_report_data(hms_db, params)
        elif 'opening_stock' in report_key:
            res_data = get_drug_opening_stock_report_data(hms_db, params)
        else:
            # Executive Dashboard Overview across hospital_grn & hospital_vendor
            v_map, v_list = get_vendor_map(hms_db)
            grns = list(hms_db['hospital_grn'].find({"is_active": {"$ne": False}}))
            filtered_grns = [g for g in grns if filter_grn_by_scope(g, scope)]
            tot_purchase = sum(clean_num(g.get('net_invoice_amount') or g.get('total_amount')) for g in filtered_grns)

            res_data = {
                "title": f"Drug Purchase Dashboard Summary ({scope})",
                "summary": {
                    "scope": scope,
                    "total_drug_grns": len(filtered_grns),
                    "total_drug_suppliers": len(v_list),
                    "total_purchase_spend": round(tot_purchase, 2),
                    "active_inventory_batches": hms_db['hospital_pharmacystock'].count_documents({})
                },
                "vendors": v_list
            }

        # Always provide vendors & departments for frontend filter controls
        if 'vendors' not in res_data or not res_data.get('vendors'):
            _, v_list = get_vendor_map(hms_db)
            res_data['vendors'] = v_list
        
        res_data['departments'] = [
            {"id": "ALL (IP PHARMACY, OP PHARMACY, DRUG PURCHASE)", "name": "CONSOLIDATED (ALL: IP, OP, DRUG PURCHASE)"},
            {"id": "IP PHARMACY", "name": "IP PHARMACY"},
            {"id": "OP PHARMACY", "name": "OP PHARMACY"},
            {"id": "DRUG PURCHASE", "name": "DRUG PURCHASE (CENTRAL)"}
        ]

        return Response({
            "success": True,
            "permission": "HMS-P-DPRD",
            "scope": scope,
            **res_data
        }, status=status.HTTP_200_OK)

    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"success": False, "error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
