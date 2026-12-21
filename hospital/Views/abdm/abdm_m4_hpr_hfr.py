import os
import uuid
from datetime import datetime, timezone

import requests
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from .abdm_auth import IsHMSAuthenticated
from .abdm_audit import log_abdm_event
from rest_framework.response import Response

from ...models import ABDMFacilityProfile, ABDMProfessionalLink
from .abdm_integration import (
    BASE_URL,
    DEFAULT_CLIENT_ID,
    DEFAULT_CLIENT_SECRET,
    DEFAULT_SERVICE_ID,
    get_session_token,
)

HFR_BASE_URL = os.getenv("ABDM_HFR_BASE_URL", "https://hfrsbx.abdm.gov.in/api/v1")
HPR_BASE_URL = os.getenv("ABDM_HPR_BASE_URL", "https://hpridsbx.abdm.gov.in/api/v1")


def _abdm_headers(token):
    return {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
        "REQUEST-ID": str(uuid.uuid4()),
        "TIMESTAMP": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
    }


def _safe_json(resp):
    if not resp.text:
        return "No response body"
    try:
        return resp.json()
    except ValueError:
        return resp.text[:500]


@api_view(["POST"])
@permission_classes([IsHMSAuthenticated])
def hfr_search_api(request):
    """Search Health Facility Registry (HFR) by facilityId or facilityName."""
    try:
        data = request.data
        facility_id = (data.get("facilityId") or "").strip()
        facility_name = (data.get("facilityName") or "").strip()

        if not facility_id and not facility_name:
            return Response(
                {"error": "facilityId or facilityName is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        success, token, err = get_session_token(DEFAULT_CLIENT_ID, DEFAULT_CLIENT_SECRET)
        if not success:
            return Response(
                {"error": "Failed to get session token", "details": err},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        payload = {}
        if facility_id:
            payload["facilityId"] = facility_id
        if facility_name:
            payload["facilityName"] = facility_name

        resp = requests.post(
            f"{HFR_BASE_URL}/facility/search",
            json=payload,
            headers=_abdm_headers(token),
            timeout=20,
        )
        log_abdm_event("M4", "hfr_search", f"{HFR_BASE_URL}/facility/search", "OUTBOUND", status_code=resp.status_code)
        if resp.status_code == 200:
            return Response(_safe_json(resp), status=status.HTTP_200_OK)
        return Response(
            {
                "error": "HFR search returned non-200",
                "statusCode": resp.status_code,
                "details": _safe_json(resp),
            },
            status=resp.status_code,
        )
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["POST"])
@permission_classes([IsHMSAuthenticated])
def hfr_save_api(request):
    """Save or update an HFR Facility Profile in HMS and link Bridge Service ID."""
    try:
        data = request.data
        facility_id = (data.get("facilityId") or "").strip()
        facility_name = (data.get("facilityName") or "").strip()
        if not facility_id or not facility_name:
            return Response(
                {"error": "facilityId and facilityName are required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        obj, _ = ABDMFacilityProfile.objects.update_or_create(
            facility_id=facility_id,
            defaults={
                "facility_name": facility_name,
                "facility_type": data.get("facilityType", "Hospital"),
                "state": data.get("state", ""),
                "district": data.get("district", ""),
                "address": data.get("address", ""),
                "bridge_service_id": data.get("bridgeServiceId") or DEFAULT_SERVICE_ID,
                "raw_data": data,
            },
        )
        return Response(
            {
                "message": "Facility profile saved",
                "facility_id": obj.facility_id,
                "facility_name": obj.facility_name,
            },
            status=status.HTTP_200_OK,
        )
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["GET"])
@permission_classes([IsHMSAuthenticated])
def hfr_list_api(request):
    try:
        items = ABDMFacilityProfile.objects.all().order_by("-id")[:100]
        data = [
            {
                "facility_id": f.facility_id,
                "facility_name": f.facility_name,
                "facility_type": f.facility_type,
                "state": f.state,
                "district": f.district,
                "address": f.address,
                "bridge_service_id": f.bridge_service_id,
            }
            for f in items
        ]
        return Response(data, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["POST"])
@permission_classes([IsHMSAuthenticated])
def link_bridge_facility_api(request):
    """Link an HFR Facility ID to the ABDM Bridge via POST /v1/bridges/MutipleHRPAddUpdateServices."""
    try:
        data = request.data or {}
        facility_id = (data.get("facilityId") or data.get("bridgeId") or DEFAULT_SERVICE_ID or "").strip()
        facility_name = (data.get("facilityName") or data.get("hipName") or os.getenv("ABDM_HOSPITAL_NAME", "Shanmuga Hospital")).strip()
        service_types = data.get("types") or ["HIP", "HIU"]
        active = bool(data.get("active", True))

        if not facility_id:
            return Response({"error": "facilityId (HFR ID) is required"}, status=status.HTTP_400_BAD_REQUEST)

        success, token, err = get_session_token(DEFAULT_CLIENT_ID, DEFAULT_CLIENT_SECRET)
        if not success:
            return Response({"error": "Failed to get session token", "details": err}, status=status.HTTP_401_UNAUTHORIZED)

        url = f"{BASE_URL}/v1/bridges/MutipleHRPAddUpdateServices"
        payload = [
            {
                "bridgeId": facility_id,
                "hipName": facility_name,
                "type": t,
                "active": active,
            }
            for t in service_types
        ]
        resp = requests.post(url, json=payload, headers=_abdm_headers(token), timeout=20)
        log_abdm_event("M4", "link_bridge_facility", url, "OUTBOUND", status_code=resp.status_code, meta={"facilityId": facility_id, "types": service_types})
        return Response(
            {"statusCode": resp.status_code, "details": _safe_json(resp)},
            status=status.HTTP_200_OK if resp.status_code < 400 else resp.status_code,
        )
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["POST"])
@permission_classes([IsHMSAuthenticated])
def hpr_verify_and_link_api(request):
    """Verify Doctor HPID via ABDM HPR (if reachable) and save/link in HMS."""
    try:
        data = request.data
        hpr_id = (data.get("hprId") or "").strip()
        doctor_name = (data.get("doctorName") or "").strip()
        if not hpr_id:
            return Response({"error": "hprId is required"}, status=status.HTTP_400_BAD_REQUEST)

        verification_status = "PENDING_SANDBOX"
        hpr_remote_data = {}

        success, token, _ = get_session_token(DEFAULT_CLIENT_ID, DEFAULT_CLIENT_SECRET)
        if success:
            try:
                resp = requests.post(
                    f"{HPR_BASE_URL}/search/hprId",
                    json={"hprId": hpr_id},
                    headers=_abdm_headers(token),
                    timeout=15,
                )
                if resp.status_code == 200:
                    hpr_remote_data = _safe_json(resp)
                    if isinstance(hpr_remote_data, dict):
                        verification_status = "VERIFIED"
                        doctor_name = doctor_name or hpr_remote_data.get("name", hpr_id)
                log_abdm_event("M4", "hpr_verify", f"{HPR_BASE_URL}/search/hprId", "OUTBOUND", status_code=resp.status_code, meta={"hprId": hpr_id})
            except Exception:
                pass

        obj, _ = ABDMProfessionalLink.objects.update_or_create(
            hpr_id=hpr_id,
            defaults={
                "doctor_name": doctor_name or hpr_id,
                "doctor_code": data.get("doctorCode", ""),
                "registration_number": data.get("registrationNumber", ""),
                "council_name": data.get("councilName", ""),
                "speciality": data.get("speciality", ""),
                "verification_status": verification_status,
                "raw_data": hpr_remote_data or data,
            },
        )
        return Response(
            {
                "message": "HPR Professional linked",
                "hpr_id": obj.hpr_id,
                "doctor_name": obj.doctor_name,
                "verification_status": obj.verification_status,
            },
            status=status.HTTP_200_OK,
        )
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["GET"])
@permission_classes([IsHMSAuthenticated])
def hpr_list_api(request):
    try:
        items = ABDMProfessionalLink.objects.all().order_by("-id")[:100]
        data = [
            {
                "hpr_id": p.hpr_id,
                "doctor_name": p.doctor_name,
                "doctor_code": p.doctor_code,
                "registration_number": p.registration_number,
                "council_name": p.council_name,
                "speciality": p.speciality,
                "verification_status": p.verification_status,
            }
            for p in items
        ]
        return Response(data, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["POST"])
@permission_classes([IsHMSAuthenticated])
def link_bridge_facility_api(request):
    """Link an HFR Facility ID to the ABDM Bridge via POST /v1/bridges/MutipleHRPAddUpdateServices."""
    try:
        data = request.data or {}
        facility_id = (data.get("facilityId") or data.get("bridgeId") or DEFAULT_SERVICE_ID or "").strip()
        facility_name = (data.get("facilityName") or data.get("hipName") or os.getenv("ABDM_HOSPITAL_NAME", "Shanmuga Hospital")).strip()
        service_types = data.get("types") or ["HIP", "HIU"]
        active = bool(data.get("active", True))

        if not facility_id:
            return Response({"error": "facilityId (HFR ID) is required"}, status=status.HTTP_400_BAD_REQUEST)

        success, token, err = get_session_token(DEFAULT_CLIENT_ID, DEFAULT_CLIENT_SECRET)
        if not success:
            return Response({"error": "Failed to get session token", "details": err}, status=status.HTTP_401_UNAUTHORIZED)

        url = f"{BASE_URL}/v1/bridges/MutipleHRPAddUpdateServices"
        payload = [
            {
                "bridgeId": facility_id,
                "hipName": facility_name,
                "type": t,
                "active": active,
            }
            for t in service_types
        ]
        resp = requests.post(url, json=payload, headers=_abdm_headers(token), timeout=20)
        log_abdm_event("M4", "link_bridge_facility", url, "OUTBOUND", status_code=resp.status_code, meta={"facilityId": facility_id, "types": service_types})
        return Response(
            {"statusCode": resp.status_code, "details": _safe_json(resp)},
            status=status.HTTP_200_OK if resp.status_code < 400 else resp.status_code,
        )
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
