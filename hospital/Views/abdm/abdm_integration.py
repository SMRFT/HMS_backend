import os
import uuid
from datetime import datetime, timezone
import requests
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from .abdm_auth import IsHMSAuthenticated
from .abdm_audit import log_abdm_event
from rest_framework.response import Response
from rest_framework import status

BASE_URL = os.getenv("ABDM_BASE_URL", "https://dev.abdm.gov.in/gateway")
DEFAULT_CLIENT_ID = os.getenv("ABDM_CLIENT_ID", "")
DEFAULT_CLIENT_SECRET = os.getenv("ABDM_CLIENT_SECRET", "")
DEFAULT_SERVICE_ID = os.getenv("ABDM_SERVICE_ID", "")
DEFAULT_BRIDGE_URL = os.getenv("ABDM_BRIDGE_URL", "")
ABDM_CM_ID = os.getenv("ABDM_CM_ID", "sbx")


def _gw_headers(token=None):
    h = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "REQUEST-ID": str(uuid.uuid4()),
        "TIMESTAMP": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "X-CM-ID": ABDM_CM_ID,
    }
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def _safe_json(resp):
    if not resp.text:
        return "No response body"
    try:
        return resp.json()
    except ValueError:
        return resp.text[:500]


def get_session_token(client_id, client_secret):
    url = f"{BASE_URL}/v0.5/sessions"
    payload = {
        "clientId": client_id,
        "clientSecret": client_secret
    }
    headers = _gw_headers()
    response = requests.post(url, json=payload, headers=headers, timeout=20)
    log_abdm_event("GATEWAY", "v0.5/sessions", url, "OUTBOUND", request_id=headers["REQUEST-ID"], status_code=response.status_code)
    if response.status_code == 200:
        data = response.json()
        return True, data.get("accessToken"), None
    return False, None, _safe_json(response)

@api_view(['POST'])
@permission_classes([IsHMSAuthenticated])
def update_bridge_url_api(request):
    try:
        data = request.data
        client_id = data.get('clientId') or DEFAULT_CLIENT_ID
        client_secret = data.get('clientSecret') or DEFAULT_CLIENT_SECRET
        bridge_url = data.get('bridgeUrl') or DEFAULT_BRIDGE_URL
        
        if not all([client_id, client_secret, bridge_url]):
            return Response({"error": "Missing required fields"}, status=status.HTTP_400_BAD_REQUEST)
            
        success, token, err = get_session_token(client_id, client_secret)
        if not success:
            return Response({"error": "Failed to get session token", "details": err}, status=status.HTTP_401_UNAUTHORIZED)
            
        url = f"{BASE_URL}/v1/bridges"
        payload = {"url": bridge_url}
        headers = _gw_headers(token)
        response = requests.patch(url, json=payload, headers=headers, timeout=20)
        log_abdm_event("GATEWAY", "update_bridge_url", url, "OUTBOUND", request_id=headers["REQUEST-ID"], status_code=response.status_code)
        
        if response.status_code in [200, 201, 204]:
            return Response({"message": "Bridge URL updated successfully"}, status=status.HTTP_200_OK)
        else:
            return Response({"error": "Failed to update bridge URL", "details": _safe_json(response)}, status=response.status_code)
            
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

@api_view(['POST'])
@permission_classes([IsHMSAuthenticated])
def add_service_api(request):
    try:
        data = request.data
        client_id = data.get('clientId') or DEFAULT_CLIENT_ID
        client_secret = data.get('clientSecret') or DEFAULT_CLIENT_SECRET
        service_id = data.get('serviceId') or DEFAULT_SERVICE_ID
        bridge_url = data.get('bridgeUrl') or DEFAULT_BRIDGE_URL
        
        if not all([client_id, client_secret, service_id, bridge_url]):
            return Response({"error": "Missing required fields"}, status=status.HTTP_400_BAD_REQUEST)
            
        success, token, err = get_session_token(client_id, client_secret)
        if not success:
            return Response({"error": "Failed to get session token", "details": err}, status=status.HTTP_401_UNAUTHORIZED)
            
        url = f"{BASE_URL}/v1/bridges/addUpdateServices"
        payload = [
            {
                "id": service_id,
                "name": "BRIDGE-TEST-HIP",
                "type": "HIP",
                "active": True,
                "alias": ["allias-name"],
                "endpoints": [
                    {
                        "address": bridge_url,
                        "connectionType": "https",
                        "use": "registration"
                    }
                ]
            }
        ]
        headers = _gw_headers(token)
        response = requests.post(url, json=payload, headers=headers, timeout=20)
        log_abdm_event("GATEWAY", "add_service", url, "OUTBOUND", request_id=headers["REQUEST-ID"], status_code=response.status_code)
        
        if response.status_code in [200, 201, 204]:
            return Response({"message": "Service added/updated successfully"}, status=status.HTTP_200_OK)
        else:
            return Response({"error": "Failed to add/update service", "details": _safe_json(response)}, status=response.status_code)
            
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

@api_view(['POST'])
@permission_classes([IsHMSAuthenticated])
def get_services_api(request):
    try:
        data = request.data
        client_id = data.get('clientId') or DEFAULT_CLIENT_ID
        client_secret = data.get('clientSecret') or DEFAULT_CLIENT_SECRET
        
        if not all([client_id, client_secret]):
            return Response({"error": "Missing required fields"}, status=status.HTTP_400_BAD_REQUEST)
            
        success, token, err = get_session_token(client_id, client_secret)
        if not success:
            return Response({"error": "Failed to get session token", "details": err}, status=status.HTTP_401_UNAUTHORIZED)
            
        url = f"{BASE_URL}/v1/bridges/getServices"
        headers = _gw_headers(token)
        response = requests.get(url, headers=headers, timeout=20)
        log_abdm_event("GATEWAY", "get_services", url, "OUTBOUND", request_id=headers["REQUEST-ID"], status_code=response.status_code)
        
        if response.status_code == 200:
            return Response({"message": "Services fetched successfully", "data": _safe_json(response)}, status=status.HTTP_200_OK)
        else:
            return Response({"error": "Failed to fetch services", "details": _safe_json(response)}, status=response.status_code)
            
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
