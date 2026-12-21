import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import requests
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from .abdm_auth import IsABDMGatewayCallback, IsHMSAuthenticated
from .abdm_audit import log_abdm_event
from rest_framework.response import Response

from ...models import ABDMHIUConsentRequest, ABDMHIUHealthInfo, ABDMHIUKeySession
from .abdm_crypto import decrypt_fhir_bundle, generate_hiu_key_material
from .abdm_integration import (
    BASE_URL,
    DEFAULT_BRIDGE_URL,
    DEFAULT_CLIENT_ID,
    DEFAULT_CLIENT_SECRET,
    DEFAULT_SERVICE_ID,
    get_session_token,
)

ABDM_CM_ID = os.getenv("ABDM_CM_ID", "sbx")


def _iso_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def call_gateway(endpoint, payload, token):
    url = f"{BASE_URL}/{endpoint}"
    req_id = (payload or {}).get("requestId") or str(uuid.uuid4())
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
        "X-CM-ID": ABDM_CM_ID,
        "REQUEST-ID": req_id,
        "TIMESTAMP": (payload or {}).get("timestamp") or _iso_now(),
    }
    resp = requests.post(url, json=payload, headers=headers, timeout=30)
    log_abdm_event(
        "M3_HIU",
        endpoint,
        url,
        "OUTBOUND",
        request_id=(payload or {}).get("requestId", ""),
        txn_id=(payload or {}).get("transactionId", ""),
        status_code=resp.status_code,
        error=resp.text if resp.status_code >= 400 else None,
    )
    return resp


@api_view(["POST"])
@permission_classes([IsHMSAuthenticated])
def create_consent_request_api(request):
    """HMS Doctor / HIU raises a consent request to fetch patient records from other HIPs."""
    try:
        data = request.data
        patient_abha = (data.get("patientAbha") or "").strip()
        hi_types = data.get("hiTypes") or ["OPConsultation", "DischargeSummary", "DiagnosticReport", "Prescription"]
        purpose_code = data.get("purposeCode") or "CAREMGT"
        date_from = data.get("dateFrom") or (datetime.now(timezone.utc) - timedelta(days=365)).strftime("%Y-%m-%dT00:00:00.000Z")
        date_to = data.get("dateTo") or _iso_now()
        data_erase_at = data.get("dataEraseAt") or (datetime.now(timezone.utc) + timedelta(days=30)).strftime("%Y-%m-%dT23:59:59.000Z")
        requester_name = data.get("requesterName") or "Dr. HMS Physician"

        if not patient_abha:
            return Response({"error": "patientAbha is required"}, status=status.HTTP_400_BAD_REQUEST)

        success, token, err = get_session_token(DEFAULT_CLIENT_ID, DEFAULT_CLIENT_SECRET)
        if not success:
            return Response({"error": "Failed to get session token", "details": err}, status=status.HTTP_401_UNAUTHORIZED)

        req_id = str(uuid.uuid4())
        hiu_id = DEFAULT_SERVICE_ID or "HMS_HIU_SERVICE_001"

        ABDMHIUConsentRequest.objects.create(
            request_id=req_id,
            patient_abha=patient_abha,
            purpose_code=purpose_code,
            hi_types=hi_types,
            date_from=date_from,
            date_to=date_to,
            data_erase_at=data_erase_at,
            status="REQUESTED",
        )

        payload = {
            "requestId": req_id,
            "timestamp": _iso_now(),
            "consent": {
                "purpose": {"text": "Care Management", "code": purpose_code},
                "patient": {"id": patient_abha},
                "hiu": {"id": hiu_id},
                "requester": {
                    "name": requester_name,
                    "identifier": {"type": "REGNO", "value": "HMS-DOC-001", "system": "https://www.mciindia.org"},
                },
                "hiTypes": hi_types,
                "permission": {
                    "accessMode": "VIEW",
                    "dateRange": {"from": date_from, "to": date_to},
                    "dataEraseAt": data_erase_at,
                    "frequency": {"unit": "HOUR", "value": 1, "repeats": 0},
                },
            },
        }
        resp = call_gateway("v0.5/consent-requests/init", payload, token)
        return Response(
            {"requestId": req_id, "gatewayStatus": resp.status_code, "message": "Consent request initiated"},
            status=status.HTTP_200_OK,
        )
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["POST"])
@permission_classes([IsABDMGatewayCallback])
def consent_request_on_init(request):
    """Gateway callback confirming consent request creation with consentRequest.id."""
    try:
        data = request.data
        resp_req_id = data.get("resp", {}).get("requestId")
        consent_req_id = data.get("consentRequest", {}).get("id")
        log_abdm_event("M3_HIU", "v0.5/consent-requests/on-init", "INBOUND", "INBOUND", request_id=data.get("requestId"), meta={"respRequestId": resp_req_id, "consentRequestId": consent_req_id})
        if resp_req_id and consent_req_id:
            obj = ABDMHIUConsentRequest.objects.filter(request_id=resp_req_id).first()
            if obj:
                obj.consent_request_id = consent_req_id
                obj.save()
        return Response(status=status.HTTP_202_ACCEPTED)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["POST"])
@permission_classes([IsABDMGatewayCallback])
def consent_hiu_notify(request):
    """Gateway callback when patient GRANTS / DENIES / REVOKES consent."""
    try:
        data = request.data
        req_id = data.get("requestId")
        notification = data.get("notification", {})
        consent_req_id = notification.get("consentRequestId")
        consent_status = notification.get("status", "GRANTED")
        log_abdm_event("M3_HIU", "v0.5/consents/hiu/notify", "INBOUND", "INBOUND", request_id=req_id, meta={"consentRequestId": consent_req_id, "status": consent_status})
        artefacts = notification.get("consentArtefacts", [])
        artefact_ids = [a.get("id") for a in artefacts if a.get("id")]

        obj = ABDMHIUConsentRequest.objects.filter(consent_request_id=consent_req_id).first()
        if obj:
            obj.status = consent_status
            if artefact_ids:
                obj.consent_artefact_ids = artefact_ids
            obj.save()

        success, token, _ = get_session_token(DEFAULT_CLIENT_ID, DEFAULT_CLIENT_SECRET)
        if success:
            ack_payload = {
                "requestId": str(uuid.uuid4()),
                "timestamp": _iso_now(),
                "acknowledgement": [{"status": "OK", "consentId": cid} for cid in artefact_ids]
                or [{"status": "OK", "consentId": consent_req_id or ""}],
                "resp": {"requestId": req_id},
            }
            call_gateway("v0.5/consents/hiu/on-notify", ack_payload, token)

            if consent_status == "GRANTED":
                for cid in artefact_ids:
                    call_gateway(
                        "v0.5/consents/fetch",
                        {"requestId": str(uuid.uuid4()), "timestamp": _iso_now(), "consentId": cid},
                        token,
                    )

        return Response(status=status.HTTP_202_ACCEPTED)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["POST"])
@permission_classes([IsABDMGatewayCallback])
def consent_on_fetch(request):
    """Gateway callback delivering full consent artefact details."""
    try:
        data = request.data
        consent = data.get("consent", {})
        detail = consent.get("consentDetail", {})
        consent_id = detail.get("consentId")
        log_abdm_event("M3_HIU", "v0.5/consents/on-fetch", "INBOUND", "INBOUND", request_id=data.get("requestId"), meta={"consentId": consent_id})
        if consent_id:
            for obj in ABDMHIUConsentRequest.objects.all():
                if consent_id in (obj.consent_artefact_ids or []):
                    existing = obj.consent_artefacts or []
                    already = any(
                        (a.get("consentDetail") or {}).get("consentId") == consent_id
                        for a in existing if isinstance(a, dict)
                    )
                    if not already:
                        existing.append(consent)
                        obj.consent_artefacts = existing
                        obj.save()
                    break
        return Response(status=status.HTTP_202_ACCEPTED)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["POST"])
@permission_classes([IsHMSAuthenticated])
def fetch_health_records_api(request):
    """HMS triggers HIU health-information/cm/request for a granted consentId."""
    try:
        data = request.data
        consent_id = (data.get("consentId") or "").strip()
        if not consent_id:
            return Response({"error": "consentId is required"}, status=status.HTTP_400_BAD_REQUEST)

        success, token, err = get_session_token(DEFAULT_CLIENT_ID, DEFAULT_CLIENT_SECRET)
        if not success:
            return Response({"error": "Failed to get session token", "details": err}, status=status.HTTP_401_UNAUTHORIZED)

        hiu_keys = generate_hiu_key_material()
        req_id = str(uuid.uuid4())
        txn_placeholder = req_id
        ABDMHIUKeySession.objects.create(
            transaction_id=txn_placeholder,
            consent_id=consent_id,
            private_key_b64=hiu_keys["private_key_b64"],
            nonce_b64=hiu_keys["nonce_b64"],
            status="REQUESTED",
        )

        bridge = (os.getenv("ABDM_BRIDGE_URL") or DEFAULT_BRIDGE_URL or "").strip().rstrip("/")
        data_push_url = (data.get("dataPushUrl") or "").strip() or (f"{bridge}/abdm/m3/data-push/" if bridge else "")
        if not data_push_url:
            return Response({"error": "ABDM_BRIDGE_URL is not configured for dataPushUrl"}, status=status.HTTP_400_BAD_REQUEST)

        date_from = data.get("dateFrom") or (datetime.now(timezone.utc) - timedelta(days=365)).strftime("%Y-%m-%dT00:00:00.000Z")
        date_to = data.get("dateTo") or _iso_now()

        payload = {
            "requestId": req_id,
            "timestamp": _iso_now(),
            "hiRequest": {
                "consent": {"id": consent_id},
                "dateRange": {"from": date_from, "to": date_to},
                "dataPushUrl": data_push_url,
                "keyMaterial": hiu_keys["key_material"],
            },
        }
        resp = call_gateway("v0.5/health-information/cm/request", payload, token)
        return Response(
            {"requestId": req_id, "gatewayStatus": resp.status_code, "dataPushUrl": data_push_url},
            status=status.HTTP_200_OK,
        )
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["POST"])
@permission_classes([IsABDMGatewayCallback])
def health_information_cm_on_request(request):
    """Gateway callback acknowledging HI request and providing transactionId."""
    try:
        data = request.data
        resp_req_id = data.get("resp", {}).get("requestId")
        hi_req = data.get("hiRequest", {})
        txn_id = hi_req.get("transactionId")
        session_status = hi_req.get("sessionStatus", "ACKNOWLEDGED")
        log_abdm_event("M3_HIU", "v0.5/health-information/cm/on-request", "INBOUND", "INBOUND", request_id=data.get("requestId"), txn_id=txn_id, meta={"sessionStatus": session_status})

        if resp_req_id and txn_id:
            sess = ABDMHIUKeySession.objects.filter(transaction_id=resp_req_id).first()
            if sess:
                sess.transaction_id = txn_id
                sess.status = session_status
                sess.save()
        return Response(status=status.HTTP_202_ACCEPTED)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["POST"])
@permission_classes([IsABDMGatewayCallback])
def hiu_data_push(request):
    """DataPushUrl endpoint: receives encrypted FHIR bundles from HIP, decrypts & stores them."""
    try:
        data = request.data
        txn_id = data.get("transactionId")
        entries = data.get("entries", [])
        sender_key_material = data.get("keyMaterial")
        log_abdm_event("M3_HIU", "abdm/m3/data-push/", "INBOUND", "INBOUND", txn_id=txn_id, meta={"entries": len(entries)})

        sess = ABDMHIUKeySession.objects.filter(transaction_id=txn_id).first()
        if not sess:
            return Response({"error": "Unknown transactionId"}, status=status.HTTP_404_NOT_FOUND)

        saved_count = 0
        for entry in entries:
            content_b64 = entry.get("content")
            ctx_ref = entry.get("careContextReference", "")
            if not content_b64:
                continue

            decrypted_str = decrypt_fhir_bundle(
                content_b64,
                sender_key_material,
                sess.private_key_b64,
                sess.nonce_b64,
            )
            fhir_json = json.loads(decrypted_str)
            ABDMHIUHealthInfo.objects.create(
                transaction_id=txn_id,
                consent_id=sess.consent_id,
                care_context_ref=ctx_ref,
                fhir_bundle=fhir_json,
                raw_meta={"media": entry.get("media"), "checksum": entry.get("checksum")},
            )
            saved_count += 1

        sess.status = "RECEIVED"
        sess.save()
        return Response({"status": "OK", "received": saved_count}, status=status.HTTP_202_ACCEPTED)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["GET"])
@permission_classes([IsHMSAuthenticated])
def list_hiu_consent_requests_api(request):
    try:
        reqs = ABDMHIUConsentRequest.objects.all().order_by("-id")[:100]
        data = [
            {
                "request_id": r.request_id,
                "consent_request_id": r.consent_request_id,
                "patient_abha": r.patient_abha,
                "purpose_code": r.purpose_code,
                "hi_types": r.hi_types,
                "date_from": r.date_from,
                "date_to": r.date_to,
                "status": r.status,
                "consent_artefact_ids": r.consent_artefact_ids,
                "created_date": r.created_date.isoformat() if r.created_date else None,
            }
            for r in reqs
        ]
        return Response(data, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["GET"])
@permission_classes([IsHMSAuthenticated])
def list_hiu_records_api(request):
    try:
        consent_id = (request.GET.get("consent_id") or "").strip()
        qs = ABDMHIUHealthInfo.objects.filter(consent_id=consent_id) if consent_id else ABDMHIUHealthInfo.objects.all()
        records = qs.order_by("-id")[:100]
        data = [
            {
                "id": rec.pk,
                "transaction_id": rec.transaction_id,
                "consent_id": rec.consent_id,
                "care_context_ref": rec.care_context_ref,
                "fhir_bundle": rec.fhir_bundle,
                "created_date": rec.created_date.isoformat() if rec.created_date else None,
            }
            for rec in records
        ]
        return Response(data, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
