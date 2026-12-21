import json
import os
import uuid
from datetime import datetime, timezone

from pymongo import MongoClient
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from .abdm_audit import log_abdm_event
from .abdm_auth import IsABDMGatewayCallback, IsHMSAuthenticated
from .abdm_crypto import decrypt_fhir_bundle, generate_hiu_key_material
from .abdm_integration import DEFAULT_BRIDGE_URL


def _iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _get_db():
    c = MongoClient(os.getenv("GLOBAL_DB_HOST"), serverSelectionTimeoutMS=3000)
    return c, c["HMS"]


# ─────────────────────────────────────────────────────────────────────────────
# ABDM Scan & Pay (HIP/HIU callbacks + HMS order management)
# ─────────────────────────────────────────────────────────────────────────────
@api_view(["POST"])
@permission_classes([IsABDMGatewayCallback])
def scan_pay_open_order_cb(request):
    """Receive PHR patient/share/open-order request and store open order lookup."""
    try:
        data = request.data or {}
        req_id = data.get("requestId") or str(uuid.uuid4())
        log_abdm_event("SCAN_PAY", "v3/patient/share/open-order", "INBOUND", "INBOUND", request_id=req_id)
        c, db = _get_db()
        db["abdm_scan_pay_orders"].insert_one({
            "requestId": req_id,
            "type": "OPEN_ORDER_REQUEST",
            "payload": data,
            "status": "RECEIVED",
            "updatedAt": datetime.now(timezone.utc),
        })
        c.close()
        return Response({"requestId": str(uuid.uuid4()), "timestamp": _iso_now(), "resp": {"requestId": req_id}}, status=status.HTTP_202_ACCEPTED)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["POST"])
@permission_classes([IsABDMGatewayCallback])
def scan_pay_selection_cb(request):
    """Receive patient selection of open order for payment."""
    try:
        data = request.data or {}
        req_id = data.get("requestId") or str(uuid.uuid4())
        order_id = (data.get("order") or {}).get("id") or data.get("orderId") or req_id
        log_abdm_event("SCAN_PAY", "v3/patient/selection", "INBOUND", "INBOUND", request_id=req_id, meta={"orderId": order_id})
        c, db = _get_db()
        db["abdm_scan_pay_orders"].update_one(
            {"orderId": order_id},
            {"$set": {"orderId": order_id, "selectionPayload": data, "status": "SELECTED", "updatedAt": datetime.now(timezone.utc)}},
            upsert=True,
        )
        c.close()
        return Response(status=status.HTTP_202_ACCEPTED)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["POST"])
@permission_classes([IsABDMGatewayCallback])
def scan_pay_notify_cb(request):
    """Receive payment status notification (PAID / FAILED / PENDING)."""
    try:
        data = request.data or {}
        req_id = data.get("requestId") or str(uuid.uuid4())
        order_id = (data.get("payment") or {}).get("orderId") or data.get("orderId") or req_id
        pay_status = (data.get("payment") or {}).get("status") or data.get("status") or "NOTIFIED"
        log_abdm_event("SCAN_PAY", "v3/patient/scan-pay/notify", "INBOUND", "INBOUND", request_id=req_id, meta={"orderId": order_id, "status": pay_status})
        c, db = _get_db()
        db["abdm_scan_pay_orders"].update_one(
            {"orderId": order_id},
            {"$set": {"orderId": order_id, "notifyPayload": data, "status": pay_status, "updatedAt": datetime.now(timezone.utc)}},
            upsert=True,
        )
        c.close()
        return Response(status=status.HTTP_202_ACCEPTED)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["GET"])
@permission_classes([IsHMSAuthenticated])
def list_scan_pay_orders_api(request):
    try:
        c, db = _get_db()
        docs = list(db["abdm_scan_pay_orders"].find({}, {"_id": 0}).sort("updatedAt", -1).limit(100))
        c.close()
        for d in docs:
            if isinstance(d.get("updatedAt"), datetime):
                d["updatedAt"] = d["updatedAt"].isoformat()
        return Response({"success": True, "orders": docs}, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["POST"])
@permission_classes([IsHMSAuthenticated])
def create_scan_pay_order_api(request):
    """Create a local open Scan & Pay order for a patient UHID/bill."""
    try:
        data = request.data or {}
        uhid = (data.get("uhid") or "").strip()
        bill_no = (data.get("billNumber") or "").strip()
        amount = float(data.get("amount") or 0)
        counter_id = (data.get("counterId") or "OPD-1").strip()
        if not uhid or amount <= 0:
            return Response({"error": "uhid and positive amount are required"}, status=status.HTTP_400_BAD_REQUEST)

        order_id = f"SP-{uuid.uuid4().hex[:10].upper()}"
        c, db = _get_db()
        doc = {
            "orderId": order_id,
            "uhid": uhid,
            "billNumber": bill_no,
            "amount": amount,
            "counterId": counter_id,
            "status": "OPEN",
            "updatedAt": datetime.now(timezone.utc),
        }
        db["abdm_scan_pay_orders"].insert_one(doc)
        c.close()
        log_abdm_event("SCAN_PAY", "create_order", "abdm/scan-pay/create-order/", "INTERNAL", meta={"orderId": order_id, "uhid": uhid, "amount": amount})
        doc.pop("_id", None)
        doc["updatedAt"] = doc["updatedAt"].isoformat()
        return Response({"success": True, "order": doc}, status=status.HTTP_201_CREATED)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# ─────────────────────────────────────────────────────────────────────────────
# ABDM Patient Record Share (HIU QR-based record sharing)
# ─────────────────────────────────────────────────────────────────────────────
@api_view(["POST"])
@permission_classes([IsABDMGatewayCallback])
def record_share_request_cb(request):
    """Receive patient QR record-share request as HIU and store ephemeral X25519 key material."""
    try:
        data = request.data or {}
        req_id = data.get("requestId") or str(uuid.uuid4())
        txn_id = data.get("transactionId") or req_id
        log_abdm_event("RECORD_SHARE", "api/v3/patient-record/share", "INBOUND", "INBOUND", request_id=req_id, txn_id=txn_id)

        hiu_keys = generate_hiu_key_material()
        bridge = (os.getenv("ABDM_BRIDGE_URL") or DEFAULT_BRIDGE_URL or "").strip().rstrip("/")
        c, db = _get_db()
        db["abdm_record_share_requests"].update_one(
            {"transactionId": txn_id},
            {"$set": {
                "requestId": req_id,
                "transactionId": txn_id,
                "privateKeyB64": hiu_keys["private_key_b64"],
                "nonceB64": hiu_keys["nonce_b64"],
                "sharePayload": data,
                "status": "SHARE_RECEIVED",
                "updatedAt": datetime.now(timezone.utc),
            }},
            upsert=True,
        )
        c.close()
        return Response({
            "requestId": str(uuid.uuid4()),
            "timestamp": _iso_now(),
            "transactionId": txn_id,
            "dataPushUrl": f"{bridge}/health-information/transfer" if bridge else "/health-information/transfer",
            "keyMaterial": hiu_keys["key_material"],
            "resp": {"requestId": req_id},
        }, status=status.HTTP_202_ACCEPTED)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["POST"])
@permission_classes([IsABDMGatewayCallback])
def record_share_transfer_cb(request):
    """Receive encrypted FHIR bundles at /health-information/transfer and decrypt them."""
    try:
        data = request.data or {}
        txn_id = data.get("transactionId") or ""
        entries = data.get("entries") or []
        sender_km = data.get("keyMaterial")
        log_abdm_event("RECORD_SHARE", "health-information/transfer", "INBOUND", "INBOUND", txn_id=txn_id, meta={"entries": len(entries)})

        c, db = _get_db()
        sess = db["abdm_record_share_requests"].find_one({"transactionId": txn_id})
        if not sess:
            c.close()
            return Response({"error": "Unknown transactionId"}, status=status.HTTP_404_NOT_FOUND)

        decrypted_entries = []
        for entry in entries:
            content_b64 = entry.get("content")
            if not content_b64:
                continue
            plain = decrypt_fhir_bundle(content_b64, sender_km, sess["privateKeyB64"], sess["nonceB64"])
            try:
                parsed = json.loads(plain)
            except Exception:
                parsed = {"raw": plain}
            decrypted_entries.append({"careContextReference": entry.get("careContextReference", ""), "bundle": parsed})

        db["abdm_record_share_requests"].update_one(
            {"transactionId": txn_id},
            {"$set": {"decryptedEntries": decrypted_entries, "status": "TRANSFERRED", "updatedAt": datetime.now(timezone.utc)}},
        )
        c.close()
        return Response({"status": "RECEIVED", "count": len(decrypted_entries)}, status=status.HTTP_202_ACCEPTED)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["POST"])
@permission_classes([IsABDMGatewayCallback])
def record_share_on_notify_cb(request):
    try:
        data = request.data or {}
        log_abdm_event("RECORD_SHARE", "api/v3/patient-record/on-notify", "INBOUND", "INBOUND", request_id=data.get("requestId"))
        return Response(status=status.HTTP_202_ACCEPTED)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["GET"])
@permission_classes([IsHMSAuthenticated])
def list_record_share_api(request):
    try:
        c, db = _get_db()
        docs = list(db["abdm_record_share_requests"].find({}, {"_id": 0, "privateKeyB64": 0, "nonceB64": 0}).sort("updatedAt", -1).limit(100))
        c.close()
        for d in docs:
            if isinstance(d.get("updatedAt"), datetime):
                d["updatedAt"] = d["updatedAt"].isoformat()
        return Response({"success": True, "records": docs}, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
