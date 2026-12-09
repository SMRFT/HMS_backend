import json
import os
import uuid
from datetime import datetime, timezone

import requests
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from .abdm_auth import IsABDMGatewayCallback, IsHMSAuthenticated
from .abdm_audit import log_abdm_event
from rest_framework.response import Response

from ...models import (
    ABDMConsent,
    ABDMLinkRequest,
    ABHAProfile,
    Admission,
    Billing,
    Patient,
    Summary,
)
from .abdm_crypto import encrypt_fhir_bundle
from .abdm_fhir import build_fhir_bundle
from .abdm_integration import (
    BASE_URL,
    DEFAULT_CLIENT_ID,
    DEFAULT_CLIENT_SECRET,
    get_session_token,
)

ABDM_CM_ID = os.getenv("ABDM_CM_ID", "sbx")


def _iso_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def call_gateway(endpoint, payload, token):
    url = f"{BASE_URL}/{endpoint}"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
        "X-CM-ID": ABDM_CM_ID,
    }
    resp = requests.post(url, json=payload, headers=headers, timeout=30)
    log_abdm_event(
        "M2_HIP",
        endpoint,
        url,
        "OUTBOUND",
        request_id=(payload or {}).get("requestId", ""),
        txn_id=(payload or {}).get("transactionId", ""),
        status_code=resp.status_code,
        error=resp.text if resp.status_code >= 400 else None,
    )
    return resp


def _find_patient(patient_data):
    """Match a Patient record using ABDM verified/unverified identifiers or ABHAProfile."""
    identifiers = (
        patient_data.get("verifiedIdentifiers", [])
        + patient_data.get("unverifiedIdentifiers", [])
    )
    abha_id = patient_data.get("id")

    for ident in identifiers:
        itype = (ident.get("type") or "").upper()
        ival = (ident.get("value") or "").strip()
        if not ival:
            continue
        if itype in ("NDHM_HEALTH_NUMBER", "ABHA_NUMBER", "HEALTH_NUMBER"):
            patient = Patient.objects.filter(abha_number=ival).first()
            if patient:
                return patient, [itype]
        if itype == "MOBILE":
            clean_mobile = ival[-10:]
            patient = Patient.objects.filter(mobilePhone__endswith=clean_mobile).first()
            if patient:
                return patient, ["MOBILE"]

    if abha_id:
        profile = ABHAProfile.objects.filter(abha_address=abha_id).first()
        if profile and profile.abha_number:
            patient = Patient.objects.filter(abha_number=profile.abha_number).first()
            if patient:
                return patient, ["NDHM_HEALTH_ID"]

    return None, []


def _get_patient_care_contexts(patient):
    """Collect real OP Billing, IP Admission, and Discharge Summary care contexts."""
    contexts = []
    for bill in Billing.objects.filter(uhid=patient.uhid).order_by("-billed_date"):
        if not getattr(bill, "is_active", True):
            continue
        date_str = bill.billed_date.strftime("%d-%b-%Y") if bill.billed_date else ""
        contexts.append({
            "referenceNumber": f"OP_BILL_{bill.bill_number}",
            "display": f"OP Visit {date_str} ({bill.bill_number})".strip(),
        })
        if len(contexts) >= 20:
            break

    adm_count = 0
    for adm in Admission.objects.filter(uhid=patient.uhid).order_by("-admissionDateTime"):
        if getattr(adm, "is_cancelled", False):
            continue
        date_str = adm.admissionDateTime.strftime("%d-%b-%Y") if adm.admissionDateTime else ""
        contexts.append({
            "referenceNumber": f"IP_ADM_{adm.ipNumber}",
            "display": f"IP Admission {date_str} ({adm.ipNumber})".strip(),
        })
        adm_count += 1
        if adm_count >= 20:
            break

    summ_count = 0
    for summ in Summary.objects.filter(uhid=patient.uhid).order_by("-id"):
        if not getattr(summ, "is_active", True):
            continue
        label = summ.summaryNo or summ.ipNo or str(summ.pk)
        contexts.append({
            "referenceNumber": f"SUMMARY_{summ.pk}",
            "display": f"Discharge Summary ({label})",
        })
        summ_count += 1
        if summ_count >= 20:
            break

    return contexts


def _resolve_record_for_context(uhid, care_context_ref):
    if care_context_ref.startswith("OP_BILL_"):
        bill_no = care_context_ref[len("OP_BILL_"):]
        return Billing.objects.filter(uhid=uhid, bill_number=bill_no).first()
    if care_context_ref.startswith("IP_ADM_"):
        ip_no = care_context_ref[len("IP_ADM_"):]
        return Admission.objects.filter(uhid=uhid, ipNumber=ip_no).first()
    if care_context_ref.startswith("SUMMARY_"):
        pk = care_context_ref[len("SUMMARY_"):]
        return Summary.objects.filter(uhid=uhid, pk=pk).first()
    return None


@api_view(["POST"])
@permission_classes([IsABDMGatewayCallback])
def discover_care_contexts(request):
    try:
        data = request.data
        req_id = data.get("requestId")
        transaction_id = data.get("transactionId")
        patient_data = data.get("patient", {})

        success, token, err = get_session_token(DEFAULT_CLIENT_ID, DEFAULT_CLIENT_SECRET)
        if not success:
            return Response({"error": "Failed to get token", "details": err}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        patient, matched_by = _find_patient(patient_data)
        if not patient:
            payload = {
                "requestId": str(uuid.uuid4()),
                "timestamp": _iso_now(),
                "transactionId": transaction_id,
                "error": {"code": 1000, "message": "Patient not found in hospital records"},
                "resp": {"requestId": req_id},
            }
            call_gateway("v0.5/care-contexts/on-discover", payload, token)
            return Response(status=status.HTTP_202_ACCEPTED)

        care_contexts = _get_patient_care_contexts(patient)
        full_name = f"{patient.firstName or ''} {patient.lastName or ''}".strip() or patient.uhid

        payload = {
            "requestId": str(uuid.uuid4()),
            "timestamp": _iso_now(),
            "transactionId": transaction_id,
            "patient": {
                "referenceNumber": patient.uhid,
                "display": full_name,
                "careContexts": care_contexts,
                "matchedBy": matched_by or ["MOBILE"],
            },
            "resp": {"requestId": req_id},
        }
        call_gateway("v0.5/care-contexts/on-discover", payload, token)
        return Response(status=status.HTTP_202_ACCEPTED)

    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["POST"])
@permission_classes([IsABDMGatewayCallback])
def link_init(request):
    try:
        data = request.data
        req_id = data.get("requestId")
        transaction_id = data.get("transactionId")
        patient_info = data.get("patient", {})
        uhid = patient_info.get("referenceNumber", "")
        abha_address = patient_info.get("id", "")
        care_contexts = patient_info.get("careContexts", [])

        success, token, err = get_session_token(DEFAULT_CLIENT_ID, DEFAULT_CLIENT_SECRET)
        if not success:
            return Response({"error": "Failed to get token", "details": err}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        reference_number = str(uuid.uuid4())
        ABDMLinkRequest.objects.update_or_create(
            transaction_id=transaction_id,
            defaults={
                "reference_number": reference_number,
                "uhid": uhid,
                "abha_address": abha_address,
                "care_contexts": care_contexts,
                "status": "INITIATED",
            },
        )

        payload = {
            "requestId": str(uuid.uuid4()),
            "timestamp": _iso_now(),
            "transactionId": transaction_id,
            "link": {
                "referenceNumber": reference_number,
                "authenticationType": "DIRECT",
                "meta": {
                    "communicationMedium": "MOBILE",
                    "communicationHint": "OTP",
                    "communicationExpiry": _iso_now(),
                },
            },
            "resp": {"requestId": req_id},
        }
        call_gateway("v0.5/links/link/on-init", payload, token)
        return Response(status=status.HTTP_202_ACCEPTED)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["POST"])
@permission_classes([IsABDMGatewayCallback])
def link_confirm(request):
    try:
        data = request.data
        req_id = data.get("requestId")
        confirmation = data.get("confirmation", {})
        link_ref = confirmation.get("linkRefNumber", "")

        success, token, err = get_session_token(DEFAULT_CLIENT_ID, DEFAULT_CLIENT_SECRET)
        if not success:
            return Response({"error": "Failed to get token", "details": err}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        link_req = ABDMLinkRequest.objects.filter(reference_number=link_ref).first()
        if not link_req:
            payload = {
                "requestId": str(uuid.uuid4()),
                "timestamp": _iso_now(),
                "error": {"code": 1000, "message": "Invalid link reference number"},
                "resp": {"requestId": req_id},
            }
            call_gateway("v0.5/links/link/on-confirm", payload, token)
            return Response(status=status.HTTP_202_ACCEPTED)

        link_req.status = "CONFIRMED"
        link_req.save()

        patient = Patient.objects.filter(uhid=link_req.uhid).first()
        full_name = f"{patient.firstName or ''} {patient.lastName or ''}".strip() if patient else link_req.uhid
        all_contexts = {c["referenceNumber"]: c["display"] for c in _get_patient_care_contexts(patient)} if patient else {}
        confirmed_contexts = [
            {
                "referenceNumber": c.get("referenceNumber"),
                "display": all_contexts.get(c.get("referenceNumber"), c.get("referenceNumber")),
            }
            for c in (link_req.care_contexts or [])
        ]

        payload = {
            "requestId": str(uuid.uuid4()),
            "timestamp": _iso_now(),
            "patient": {
                "referenceNumber": link_req.uhid,
                "display": full_name,
                "careContexts": confirmed_contexts,
            },
            "resp": {"requestId": req_id},
        }
        call_gateway("v0.5/links/link/on-confirm", payload, token)
        return Response(status=status.HTTP_202_ACCEPTED)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["POST"])
@permission_classes([IsHMSAuthenticated])
def add_care_contexts_api(request):
    """HIP-initiated care context linking for an existing patient."""
    try:
        data = request.data
        uhid = data.get("uhid")
        access_token = data.get("accessToken")  # ABDM link token if available
        if not uhid or not access_token:
            return Response({"error": "uhid and accessToken are required"}, status=status.HTTP_400_BAD_REQUEST)

        patient = Patient.objects.filter(uhid=uhid).first()
        if not patient:
            return Response({"error": "Patient not found"}, status=status.HTTP_404_NOT_FOUND)

        success, token, err = get_session_token(DEFAULT_CLIENT_ID, DEFAULT_CLIENT_SECRET)
        if not success:
            return Response({"error": "Failed to get session token", "details": err}, status=status.HTTP_401_UNAUTHORIZED)

        care_contexts = data.get("careContexts") or _get_patient_care_contexts(patient)
        full_name = f"{patient.firstName or ''} {patient.lastName or ''}".strip() or patient.uhid
        payload = {
            "requestId": str(uuid.uuid4()),
            "timestamp": _iso_now(),
            "link": {
                "accessToken": access_token,
                "patient": {
                    "referenceNumber": patient.uhid,
                    "display": full_name,
                    "careContexts": care_contexts,
                },
            },
        }
        resp = call_gateway("v0.5/links/link/add-contexts", payload, token)
        return Response({"status": resp.status_code, "message": "Add care-contexts request sent"}, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["POST"])
@permission_classes([IsABDMGatewayCallback])
def consent_hip_notify(request):
    """Handle ABDM Gateway consent artefact notifications (GRANTED / REVOKED / EXPIRED)."""
    try:
        data = request.data
        req_id = data.get("requestId")
        notification = data.get("notification", {})
        consent_id = notification.get("consentId")
        consent_status = notification.get("status", "GRANTED")
        detail = notification.get("consentDetail", {})

        if consent_id:
            ABDMConsent.objects.update_or_create(
                consent_id=consent_id,
                defaults={
                    "status": consent_status,
                    "patient_abha": detail.get("patient", {}).get("id", ""),
                    "hip_id": detail.get("hip", {}).get("id", ""),
                    "hi_types": detail.get("hiTypes", []),
                    "care_contexts": detail.get("careContexts", []),
                    "date_from": detail.get("permission", {}).get("dateRange", {}).get("from", ""),
                    "date_to": detail.get("permission", {}).get("dateRange", {}).get("to", ""),
                    "data_erase_at": detail.get("permission", {}).get("dataEraseAt", ""),
                    "raw_notification": data,
                },
            )

        success, token, _ = get_session_token(DEFAULT_CLIENT_ID, DEFAULT_CLIENT_SECRET)
        if success:
            payload = {
                "requestId": str(uuid.uuid4()),
                "timestamp": _iso_now(),
                "acknowledgement": {"status": "OK", "consentId": consent_id},
                "resp": {"requestId": req_id},
            }
            call_gateway("v0.5/consents/hip/on-notify", payload, token)

        return Response(status=status.HTTP_202_ACCEPTED)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["POST"])
@permission_classes([IsABDMGatewayCallback])
def health_information_hip_request(request):
    """Handle HIU health information request: validate consent, build FHIR, encrypt & push."""
    try:
        data = request.data
        req_id = data.get("requestId")
        transaction_id = data.get("transactionId")
        hi_request = data.get("hiRequest", {})
        consent_id = hi_request.get("consent", {}).get("id")
        data_push_url = hi_request.get("dataPushUrl")
        key_material = hi_request.get("keyMaterial")

        success, token, err = get_session_token(DEFAULT_CLIENT_ID, DEFAULT_CLIENT_SECRET)
        if not success:
            return Response({"error": "Failed to get token", "details": err}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        consent = ABDMConsent.objects.filter(consent_id=consent_id, status="GRANTED").first()
        if not consent:
            on_req_payload = {
                "requestId": str(uuid.uuid4()),
                "timestamp": _iso_now(),
                "hiRequest": {"transactionId": transaction_id, "sessionStatus": "ERRORED"},
                "error": {"code": 1000, "message": "Valid granted consent not found"},
                "resp": {"requestId": req_id},
            }
            call_gateway("v0.5/health-information/hip/on-request", on_req_payload, token)
            return Response(status=status.HTTP_202_ACCEPTED)

        # Acknowledge the request first
        on_req_payload = {
            "requestId": str(uuid.uuid4()),
            "timestamp": _iso_now(),
            "hiRequest": {"transactionId": transaction_id, "sessionStatus": "ACKNOWLEDGED"},
            "resp": {"requestId": req_id},
        }
        call_gateway("v0.5/health-information/hip/on-request", on_req_payload, token)

        # Build, encrypt & push FHIR bundles for each consented care context
        encrypted_entries = []
        status_responses = []
        hip_key_material = None

        for ctx in (consent.care_contexts or []):
            uhid = ctx.get("patientReference")
            ctx_ref = ctx.get("careContextReference")
            patient = Patient.objects.filter(uhid=uhid).first()
            if not patient:
                continue

            record_obj = _resolve_record_for_context(uhid, ctx_ref)
            bundle = build_fhir_bundle(patient, ctx_ref, record_obj)
            encrypted = encrypt_fhir_bundle(json.dumps(bundle), key_material)
            hip_key_material = encrypted["key_material"]

            encrypted_entries.append({
                "content": encrypted["encrypted_data"],
                "media": "application/fhir+json",
                "checksum": "",
                "careContextReference": ctx_ref,
            })
            status_responses.append({
                "careContextReference": ctx_ref,
                "hiStatus": "DELIVERED",
                "description": "Delivered successfully",
            })

        if data_push_url and encrypted_entries and hip_key_material:
            push_payload = {
                "pageNumber": 0,
                "pageCount": 1,
                "transactionId": transaction_id,
                "entries": encrypted_entries,
                "keyMaterial": hip_key_material,
            }
            requests.post(data_push_url, json=push_payload, timeout=30)

        notify_payload = {
            "requestId": str(uuid.uuid4()),
            "timestamp": _iso_now(),
            "notification": {
                "consentId": consent_id,
                "transactionId": transaction_id,
                "doneAt": _iso_now(),
                "notifier": {"type": "HIP", "id": consent.hip_id or os.getenv("ABDM_SERVICE_ID", "")},
                "statusNotification": {
                    "sessionStatus": "TRANSFERRED" if status_responses else "FAILED",
                    "hipId": consent.hip_id or os.getenv("ABDM_SERVICE_ID", ""),
                    "statusResponses": status_responses,
                },
            },
        }
        call_gateway("v0.5/health-information/notify", notify_payload, token)
        return Response(status=status.HTTP_202_ACCEPTED)

    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["GET"])
@permission_classes([IsHMSAuthenticated])
def list_consents_api(request):
    try:
        consents = ABDMConsent.objects.all().order_by("-id")[:100]
        data = [
            {
                "consent_id": c.consent_id,
                "status": c.status,
                "patient_abha": c.patient_abha,
                "hip_id": c.hip_id,
                "hi_types": c.hi_types,
                "care_contexts": c.care_contexts,
                "date_from": c.date_from,
                "date_to": c.date_to,
                "data_erase_at": c.data_erase_at,
                "created_date": c.created_date.isoformat() if c.created_date else None,
            }
            for c in consents
        ]
        return Response(data, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["GET"])
@permission_classes([IsHMSAuthenticated])
def list_link_requests_api(request):
    try:
        links = ABDMLinkRequest.objects.all().order_by("-id")[:100]
        data = [
            {
                "transaction_id": l.transaction_id,
                "reference_number": l.reference_number,
                "uhid": l.uhid,
                "abha_address": l.abha_address,
                "care_contexts": l.care_contexts,
                "status": l.status,
                "created_date": l.created_date.isoformat() if l.created_date else None,
            }
            for l in links
        ]
        return Response(data, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["GET"])
@permission_classes([IsHMSAuthenticated])
def patient_care_contexts_api(request):
    try:
        uhid = (request.GET.get("uhid") or "").strip()
        if not uhid:
            return Response({"error": "uhid query param is required"}, status=status.HTTP_400_BAD_REQUEST)
        patient = Patient.objects.filter(uhid=uhid).first()
        if not patient:
            return Response({"error": "Patient not found"}, status=status.HTTP_404_NOT_FOUND)
        full_name = f"{patient.firstName or ''} {patient.lastName or ''}".strip() or patient.uhid
        return Response(
            {
                "uhid": patient.uhid,
                "name": full_name,
                "abha_number": patient.abha_number,
                "care_contexts": _get_patient_care_contexts(patient),
            },
            status=status.HTTP_200_OK,
        )
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
