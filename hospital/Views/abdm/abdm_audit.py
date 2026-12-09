import os
from datetime import datetime, timezone
from pymongo import MongoClient
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework import status
from .abdm_auth import IsHMSAuthenticated


def _get_hms_db():
    uri = os.getenv("GLOBAL_DB_HOST")
    if not uri:
        return None, None
    client = MongoClient(uri, serverSelectionTimeoutMS=3000)
    return client, client["HMS"]


def log_abdm_event(
    milestone: str,
    action: str,
    endpoint: str,
    direction: str = "OUTBOUND",
    request_id: str = "",
    txn_id: str = "",
    status_code=None,
    error: str = None,
    meta: dict = None,
):
    """Non-blocking ABDM transaction audit logger for NHA/WASA audit traceability."""
    client = None
    try:
        client, db = _get_hms_db()
        if db is None:
            return
        db["abdm_audit_logs"].insert_one({
            "milestone": milestone,
            "action": action,
            "endpoint": endpoint,
            "direction": direction,
            "request_id": str(request_id or ""),
            "txn_id": str(txn_id or ""),
            "status_code": status_code,
            "error": str(error)[:1000] if error else None,
            "meta": meta or {},
            "timestamp": datetime.now(timezone.utc),
        })
    except Exception:
        pass
    finally:
        if client:
            try:
                client.close()
            except Exception:
                pass


@api_view(["GET"])
@permission_classes([IsHMSAuthenticated])
def list_abdm_audit_logs_api(request):
    """List recent ABDM audit trail entries (filterable by milestone or txn_id)."""
    client = None
    try:
        client, db = _get_hms_db()
        if db is None:
            return Response({"success": True, "logs": []})
        q = {}
        milestone = (request.GET.get("milestone") or "").strip()
        txn_id = (request.GET.get("txn_id") or "").strip()
        if milestone:
            q["milestone"] = milestone
        if txn_id:
            q["txn_id"] = txn_id
        limit = min(int(request.GET.get("limit") or 100), 500)
        docs = list(
            db["abdm_audit_logs"]
            .find(q, {"_id": 0})
            .sort("timestamp", -1)
            .limit(limit)
        )
        for d in docs:
            if isinstance(d.get("timestamp"), datetime):
                d["timestamp"] = d["timestamp"].isoformat()
        return Response({"success": True, "count": len(docs), "logs": docs}, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({"success": False, "error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    finally:
        if client:
            try:
                client.close()
            except Exception:
                pass
