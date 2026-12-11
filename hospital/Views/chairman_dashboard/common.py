import os
from datetime import datetime, date, timedelta
import pytz
from bson import Decimal128
from pymongo import MongoClient
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework import status
from pyauth.auth import HasRoleAndDataPermission

IST = pytz.timezone("Asia/Kolkata")


def get_db():
    client = MongoClient(os.getenv("GLOBAL_DB_HOST"), serverSelectionTimeoutMS=5000)
    return client, client["HMS"], client["Global"]


def to_num(val, default=0.0):
    if val is None or val == "":
        return default
    if isinstance(val, Decimal128):
        try:
            return float(val.to_decimal())
        except Exception:
            return default
    if hasattr(val, "to_decimal"):
        try:
            return float(val.to_decimal())
        except Exception:
            pass
    try:
        return float(str(val).replace(",", "").strip())
    except Exception:
        return default


def parse_dt_ist(val):
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        if val.tzinfo is None:
            return pytz.UTC.localize(val).astimezone(IST)
        return val.astimezone(IST)
    if isinstance(val, date):
        return IST.localize(datetime(val.year, val.month, val.day))
    s = str(val).strip()
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s[:26], fmt)
            if dt.tzinfo is None:
                return IST.localize(dt)
            return dt.astimezone(IST)
        except Exception:
            continue
    return None


def get_period_windows(mode="fy", ref_date=None):
    """
    Returns IST & UTC start/end windows for Today, MTD, YTD (FY Apr-Mar or Calendar Jan-Dec),
    and Same Period Last Year (LY_MTD, LY_YTD).
    """
    now_ist = datetime.now(IST)
    if ref_date:
        try:
            d = datetime.strptime(str(ref_date)[:10], "%Y-%m-%d").date()
        except Exception:
            d = now_ist.date()
    else:
        d = now_ist.date()

    def _bounds(start_d, end_d):
        s_ist = IST.localize(datetime(start_d.year, start_d.month, start_d.day, 0, 0, 0))
        e_ist = IST.localize(datetime(end_d.year, end_d.month, end_d.day, 23, 59, 59, 999999))
        return {
            "start_str": start_d.strftime("%Y-%m-%d"),
            "end_str": end_d.strftime("%Y-%m-%d"),
            "start_ist": s_ist,
            "end_ist": e_ist,
            "start_utc": s_ist.astimezone(pytz.UTC),
            "end_utc": e_ist.astimezone(pytz.UTC),
        }

    mtd_start = date(d.year, d.month, 1)
    if str(mode).lower() == "calendar":
        ytd_start = date(d.year, 1, 1)
    else:
        # Indian Financial Year: April 1 to March 31
        fy_year = d.year if d.month >= 4 else d.year - 1
        ytd_start = date(fy_year, 4, 1)

    ly_d = date(d.year - 1, d.month, min(d.day, 28 if d.month == 2 else 30 if d.month in (4, 6, 9, 11) else 31))
    ly_mtd_start = date(ly_d.year, ly_d.month, 1)
    ly_ytd_start = date(ytd_start.year - 1, ytd_start.month, ytd_start.day)

    days_in_month = max(1, d.day)
    fy_days_elapsed = max(1, (d - ytd_start).days + 1)

    return {
        "mode": "calendar" if str(mode).lower() == "calendar" else "fy",
        "as_of": d.strftime("%Y-%m-%d"),
        "days_in_month_elapsed": days_in_month,
        "ytd_days_elapsed": fy_days_elapsed,
        "today": _bounds(d, d),
        "mtd": _bounds(mtd_start, d),
        "ytd": _bounds(ytd_start, d),
        "ly_mtd": _bounds(ly_mtd_start, ly_d),
        "ly_ytd": _bounds(ly_ytd_start, ly_d),
    }


def date_or_clause(field, win):
    return {
        "$or": [
            {field: {"$gte": win["start_utc"], "$lte": win["end_utc"]}},
            {field: {"$gte": win["start_ist"], "$lte": win["end_ist"]}},
            {field: {"$gte": win["start_str"], "$lte": win["end_str"] + "T23:59:59"}},
        ]
    }


def eval_status(actual, target, higher_is_better=True, warn_ratio=0.90):
    if target is None or target == 0:
        return "green"
    if higher_is_better:
        if actual >= target:
            return "green"
        if actual >= target * warn_ratio:
            return "amber"
        return "red"
    else:
        if actual <= target:
            return "green"
        if actual <= target * (2 - warn_ratio):
            return "amber"
        return "red"


DEFAULT_TARGETS = {
    "annual_revenue_target": 800000000.0,   # ₹80 Cr
    "annual_pat_target": 120000000.0,       # ₹12 Cr
    "monthly_revenue_target": 60000000.0,   # ₹6 Cr/mo
    "daily_revenue_target": 2000000.0,      # ₹20 L/day
    "collection_ratio_target_pct": 85.0,
    "total_beds": 110,
    "icu_beds": 24,
    "min_occupancy_pct": 60.0,
    "daily_admissions_target": 25,
    "daily_opd_target": 250,
    "daily_surgeries_target": 8,
    "daily_cathlab_target": 4,
    "er_conversion_target_pct": 40.0,
    "stuck_discharge_warn_hrs": 3.0,
    "stuck_discharge_red_hrs": 4.0,
    "time_to_treatment_max_mins": 60.0,
    "claim_submission_max_days": 2.0,
    "robot_investment": 140000000.0,        # ₹14 Cr
    "big_discount_alert_amt": 10000.0,
    "minimum_cash_balance": 5000000.0,
}

DEFAULT_DICTIONARY = [
    {"metric": "Gross Revenue", "formula": "Sum of OP + IP Discharge + Pharmacy + Investigation gross amounts before discounts", "owner": "CFO / Billing"},
    {"metric": "Net Revenue", "formula": "Gross Revenue minus Discounts and Disallowances", "owner": "CFO / Accounts"},
    {"metric": "ARPOB", "formula": "Net IP Revenue / Occupied Bed Days", "owner": "COO / CFO"},
    {"metric": "Avg Revenue per IP", "formula": "Net IP Revenue / Total Discharges", "owner": "COO / CFO"},
    {"metric": "Collections", "formula": "Cash + Card + UPI + Bank + Insurance Receipts in period", "owner": "CFO / Cash"},
    {"metric": "Bed Occupancy %", "formula": "(Occupied Beds / Total Operational Beds [110]) * 100", "owner": "COO / Nursing"},
    {"metric": "ALOS", "formula": "Total Occupied Bed Days / Total Discharges", "owner": "COO / MRD"},
    {"metric": "Time to Treatment", "formula": "Median minutes from ER/OPD Arrival to First Medicine/Treatment", "owner": "Medical Supt / ER"},
    {"metric": "Stuck Discharges", "formula": "Patients with 'Sent for billing' / Discharge ordered > 3 hrs without final settlement", "owner": "Billing Head / COO"},
    {"metric": "Realisation %", "formula": "(Insurance Amount Received / Insurance Amount Billed) * 100", "owner": "Insurance Head / CFO"},
]


def get_targets(db):
    doc = db["chairman_kpi_targets"].find_one({"_id": "default"}, {"_id": 0})
    merged = dict(DEFAULT_TARGETS)
    if doc:
        for k, v in doc.items():
            if v is not None:
                merged[k] = v
    return merged


@api_view(["GET", "POST"])
@permission_classes([HasRoleAndDataPermission])
def chairman_targets_api(request):
    client = None
    try:
        client, db, _ = get_db()
        if request.method == "POST":
            payload = request.data or {}
            updates = {}
            for k in DEFAULT_TARGETS:
                if k in payload and payload[k] is not None and payload[k] != "":
                    updates[k] = to_num(payload[k], DEFAULT_TARGETS[k])
            if updates:
                updates["updated_at"] = datetime.now(IST).isoformat()
                db["chairman_kpi_targets"].update_one({"_id": "default"}, {"$set": updates}, upsert=True)
        return Response({"success": True, "targets": get_targets(db)}, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({"success": False, "error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    finally:
        if client:
            client.close()


@api_view(["GET", "POST"])
@permission_classes([HasRoleAndDataPermission])
def chairman_dictionary_api(request):
    client = None
    try:
        client, db, _ = get_db()
        col = db["chairman_metric_dictionary"]
        if request.method == "POST":
            metric = str((request.data or {}).get("metric") or "").strip()
            formula = str((request.data or {}).get("formula") or "").strip()
            owner = str((request.data or {}).get("owner") or "Management").strip()
            if metric and formula:
                col.update_one(
                    {"metric": metric},
                    {"$set": {"metric": metric, "formula": formula, "owner": owner, "updated_at": datetime.now(IST).isoformat()}},
                    upsert=True,
                )
        docs = list(col.find({}, {"_id": 0}))
        if not docs:
            col.insert_many([dict(d) for d in DEFAULT_DICTIONARY])
            docs = list(col.find({}, {"_id": 0}))
        return Response({"success": True, "dictionary": docs}, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({"success": False, "error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    finally:
        if client:
            client.close()
