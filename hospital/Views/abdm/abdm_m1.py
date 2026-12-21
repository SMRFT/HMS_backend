import os
import requests
import uuid
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from .abdm_auth import IsABDMGatewayCallback, IsHMSAuthenticated
from .abdm_audit import log_abdm_event
from rest_framework.response import Response
from rest_framework import status
from .abdm_integration import get_session_token, BASE_URL, DEFAULT_CLIENT_ID, DEFAULT_CLIENT_SECRET
from ...models import ABHAProfile, Patient
from ...serializers import ABHAProfileSerializer

ABHA_BASE_URL = os.getenv("ABDM_ABHA_BASE_URL", "https://abhasbx.abdm.gov.in/abha/api/v3")

import base64
import uuid
import json
from datetime import datetime, timezone
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.serialization import load_pem_public_key

def encrypt_with_abdm_public_key(text, token):
    try:
        cert_url = f"{ABHA_BASE_URL}/profile/public/certificate"
        headers = {
            "Authorization": f"Bearer {token}",
            "REQUEST-ID": str(uuid.uuid4()),
            "TIMESTAMP": datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')
        }
        cert_response = requests.get(cert_url, headers=headers)
        if cert_response.status_code == 200:
            cert_json = cert_response.json()
            pub_key_base64 = cert_json.get("publicKey", "")
            
            # Format as PEM
            pem_string = f"-----BEGIN PUBLIC KEY-----\n{pub_key_base64}\n-----END PUBLIC KEY-----"
            
            public_key = load_pem_public_key(pem_string.encode('utf-8'))
            encrypted = public_key.encrypt(
                text.encode('utf-8'),
                padding.OAEP(
                    mgf=padding.MGF1(algorithm=hashes.SHA1()),
                    algorithm=hashes.SHA1(),
                    label=None
                )
            )
            return base64.b64encode(encrypted).decode('utf-8')
    except Exception as e:
        print("Encryption error:", e)
    return text

@api_view(['POST'])
@permission_classes([IsHMSAuthenticated])
def generate_otp_api(request):
    try:
        data = request.data
        client_id = data.get('clientId') or DEFAULT_CLIENT_ID
        client_secret = data.get('clientSecret') or DEFAULT_CLIENT_SECRET
        aadhaar = data.get('aadhaar')
        
        if not aadhaar:
            return Response({"error": "Aadhaar number is required"}, status=status.HTTP_400_BAD_REQUEST)
            
        success, token, err = get_session_token(client_id, client_secret)
        if not success:
            return Response({"error": "Failed to get session token", "details": err}, status=status.HTTP_401_UNAUTHORIZED)
            
        url = f"{ABHA_BASE_URL}/enrollment/request/otp"
        payload = {
            "scope": ["abha-enrol"],
            "loginHint": "aadhaar",
            "loginId": encrypt_with_abdm_public_key(aadhaar, token),
            "otpSystem": "aadhaar"
        }
        
        req_id = str(uuid.uuid4())
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "REQUEST-ID": req_id,
            "TIMESTAMP": datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z'),
        }
        response = requests.post(url, json=payload, headers=headers, timeout=30)
        log_abdm_event("M1", "generate_otp_enrol", url, "OUTBOUND", request_id=req_id, status_code=response.status_code)
        
        if response.status_code == 200:
            return Response(response.json(), status=status.HTTP_200_OK)
        else:
            return Response({"error": "Failed to generate OTP", "details": response.json() if response.text else "Unknown error"}, status=response.status_code)
            
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

@api_view(['POST'])
@permission_classes([IsHMSAuthenticated])
def verify_otp_api(request):
    try:
        data = request.data
        client_id = data.get('clientId') or DEFAULT_CLIENT_ID
        client_secret = data.get('clientSecret') or DEFAULT_CLIENT_SECRET
        otp = data.get('otp')
        txn_id = data.get('txnId')
        mobile = data.get('mobile')
        
        if not all([otp, txn_id]):
            return Response({"error": "OTP and txnId are required"}, status=status.HTTP_400_BAD_REQUEST)
            
        success, token, err = get_session_token(client_id, client_secret)
        if not success:
            return Response({"error": "Failed to get session token", "details": err}, status=status.HTTP_401_UNAUTHORIZED)
            
        url = f"{ABHA_BASE_URL}/enrollment/enrol/byAadhaar"
        payload = {
            "authData": {
                "authMethods": ["otp"],
                "otp": {
                    "txnId": txn_id,
                    "otpValue": encrypt_with_abdm_public_key(otp, token)
                }
            },
            "consent": {
                "code": "abha-enrollment",
                "version": "1.4"
            }
        }
        if mobile:
            payload["authData"]["otp"]["mobile"] = mobile

        from datetime import datetime, timezone
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "REQUEST-ID": str(uuid.uuid4()),
            "TIMESTAMP": datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z'),
            "T-TOKEN": txn_id
        }
        
        response = requests.post(url, json=payload, headers=headers)
        
        if response.status_code == 200:
            resp_data = response.json()
            profile = resp_data.get('ABHAProfile', {})
            abha_number = profile.get('ABHANumber')
            if abha_number:
                # Save to database
                defaults = {
                    'first_name': profile.get('firstName'),
                    'last_name': profile.get('lastName'),
                    'dob': profile.get('dob'),
                    'gender': profile.get('gender'),
                    'abha_address': profile.get('preferredAddress') or (profile.get('phrAddress')[0] if isinstance(profile.get('phrAddress'), list) and profile.get('phrAddress') else None) or profile.get('address'),
                    'abha_mobile': profile.get('mobile'),
                    'abha_photo': profile.get('photo'),
                    'abha_status': profile.get('abhaStatus'),
                    'abha_type': profile.get('abhaType'),
                    'abha_district_name': profile.get('districtName'),
                    'abha_state_name': profile.get('stateName'),
                    'abha_pincode': profile.get('pinCode') or profile.get('pincode'),
                    'abha_full_address': profile.get('address')
                }
                ABHAProfile.objects.update_or_create(abha_number=abha_number, defaults=defaults)
                uhid_val = (data.get("uhid") or "").strip()
                if uhid_val:
                    _sync_abha_to_patient(uhid_val, abha_number, defaults.get("abha_address") or "")
            log_abdm_event("M1", "verify_otp_enrol", url, "OUTBOUND", txn_id=txn_id, status_code=response.status_code)
            return Response(resp_data, status=status.HTTP_200_OK)
        else:
            return Response({"error": "Failed to verify OTP", "details": response.json() if response.text else "Unknown error"}, status=response.status_code)
            
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
@permission_classes([IsHMSAuthenticated])
def abha_profile_list_api(request):
    try:
        profiles = ABHAProfile.objects.all().order_by('-id')
        serializer = ABHAProfileSerializer(profiles, many=True)
        # Deduplicate by abha_number, preferring records with mobile & address populated
        dedup = {}
        ordered = []
        for item in serializer.data:
            key = (item.get("abha_number") or "").strip()
            if not key:
                ordered.append(item)
                continue
            if key not in dedup:
                dedup[key] = dict(item)
                ordered.append(dedup[key])
            else:
                existing = dedup[key]
                for fld, val in item.items():
                    if val not in (None, "", []) and existing.get(fld) in (None, "", []):
                        existing[fld] = val
        return Response(ordered, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
@permission_classes([IsHMSAuthenticated])
def check_local_abha_api(request):
    """Check if an ABHA Number / Mobile / UHID / Name already exists in local ABHAProfile or hospital_patient."""
    try:
        q = (request.GET.get("query") or request.GET.get("loginId") or "").strip()
        if not q:
            return Response({"found": False, "matches": []}, status=status.HTTP_200_OK)

        import re
        from pymongo import MongoClient

        escaped = re.escape(q)
        digits_only = re.sub(r"\D", "", q)
        c = MongoClient(os.getenv("GLOBAL_DB_HOST"), serverSelectionTimeoutMS=3000)
        db = c["HMS"]

        matches = []
        seen_abha = set()

        # 1. Search hospital_abhaprofile
        abha_or = [
            {"abha_number": {"$regex": escaped, "$options": "i"}},
            {"abha_address": {"$regex": escaped, "$options": "i"}},
            {"abha_mobile": {"$regex": escaped, "$options": "i"}},
            {"first_name": {"$regex": escaped, "$options": "i"}},
        ]
        if len(digits_only) == 14:
            formatted = f"{digits_only[:2]}-{digits_only[2:6]}-{digits_only[6:10]}-{digits_only[10:]}"
            abha_or.append({"abha_number": formatted})
        elif len(digits_only) == 10:
            abha_or.append({"abha_mobile": digits_only})

        for doc in db["hospital_abhaprofile"].find({"$or": abha_or}, {"_id": 0}).limit(10):
            anum = (doc.get("abha_number") or "").strip()
            if anum and anum in seen_abha:
                # Merge missing fields into existing match
                prev = next((m for m in matches if m.get("abha_number") == anum), None)
                if prev:
                    for k, v in doc.items():
                        if v not in (None, "", []) and prev.get(k) in (None, "", []):
                            prev[k] = v
                continue
            if anum:
                seen_abha.add(anum)
            doc["source"] = "hospital_abhaprofile"
            matches.append(doc)

        # 2. Search hospital_patient
        pat_or = [
            {"abha_number": {"$regex": escaped, "$options": "i"}},
            {"abha_address": {"$regex": escaped, "$options": "i"}},
            {"mobilePhone": {"$regex": escaped, "$options": "i"}},
            {"uhid": {"$regex": escaped, "$options": "i"}},
        ]
        if len(digits_only) == 14:
            formatted = f"{digits_only[:2]}-{digits_only[2:6]}-{digits_only[6:10]}-{digits_only[10:]}"
            pat_or.append({"abha_number": formatted})
        elif len(digits_only) == 10:
            pat_or.append({"mobilePhone": digits_only})

        for p in db["hospital_patient"].find(
            {"$or": pat_or},
            {"_id": 0, "uhid": 1, "firstName": 1, "lastName": 1, "dob": 1, "gender": 1,
             "mobilePhone": 1, "abha_number": 1, "abha_address": 1, "area": 1, "city": 1, "state": 1, "pincode": 1}
        ).limit(10):
            anum = (p.get("abha_number") or "").strip()
            if anum and anum in seen_abha:
                prev = next((m for m in matches if m.get("abha_number") == anum), None)
                if prev and not prev.get("uhid"):
                    prev["uhid"] = p.get("uhid")
                continue
            matches.append({
                "source": "hospital_patient",
                "uhid": p.get("uhid") or "",
                "abha_number": anum,
                "abha_address": p.get("abha_address") or "",
                "first_name": p.get("firstName") or "",
                "last_name": p.get("lastName") or "",
                "dob": str(p.get("dob") or "")[:10],
                "gender": p.get("gender") or "",
                "abha_mobile": p.get("mobilePhone") or "",
                "abha_full_address": ", ".join(x for x in [p.get("area"), p.get("city"), p.get("state")] if x),
                "abha_pincode": p.get("pincode") or "",
                "abha_state_name": p.get("state") or "",
                "abha_district_name": p.get("city") or "",
            })

        c.close()
        return Response({"found": len(matches) > 0, "matches": matches}, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


def _sync_abha_to_patient(uhid_val: str, abha_number: str, abha_address: str = ""):
    if not uhid_val or not abha_number:
        return
    try:
        from pymongo import MongoClient
        c = MongoClient(os.getenv("GLOBAL_DB_HOST"), serverSelectionTimeoutMS=3000)
        conflict = c["HMS"]["hospital_patient"].find_one(
            {"abha_number": abha_number, "uhid": {"$ne": uhid_val}},
            {"uhid": 1, "firstName": 1},
        )
        if conflict:
            c.close()
            raise ValueError(f"ABHA {abha_number} is already linked to another patient (UHID: {conflict.get('uhid')})")
        c["HMS"]["hospital_patient"].update_one(
            {"uhid": uhid_val},
            {"$set": {"abha_number": abha_number, "abha_address": abha_address or ""}},
        )
        c.close()
    except ValueError:
        raise
    except Exception:
        pass
    Patient.objects.filter(uhid=uhid_val).update(abha_number=abha_number)


@api_view(['POST'])
@permission_classes([IsHMSAuthenticated])
def login_generate_otp_api(request):
    """M1: Generate OTP for existing ABHA login/verification (Aadhaar, Mobile, or ABHA Number)."""
    try:
        data = request.data
        client_id = data.get('clientId') or DEFAULT_CLIENT_ID
        client_secret = data.get('clientSecret') or DEFAULT_CLIENT_SECRET
        login_id = (data.get('loginId') or data.get('abhaNumber') or data.get('mobile') or "").strip()
        login_hint = (data.get('loginHint') or "abha-number").strip()  # abha-number | mobile | aadhaar
        otp_system = (data.get('otpSystem') or ("aadhaar" if login_hint == "aadhaar" else "abdm")).strip()

        if not login_id:
            return Response({"error": "loginId (ABHA Number / Mobile / Aadhaar) is required"}, status=status.HTTP_400_BAD_REQUEST)

        success, token, err = get_session_token(client_id, client_secret)
        if not success:
            return Response({"error": "Failed to get session token", "details": err}, status=status.HTTP_401_UNAUTHORIZED)

        url = f"{ABHA_BASE_URL}/profile/login/request/otp"
        req_id = str(uuid.uuid4())
        payload = {
            "scope": ["abha-login", f"{login_hint}-verify"],
            "loginHint": login_hint,
            "loginId": encrypt_with_abdm_public_key(login_id, token),
            "otpSystem": otp_system,
        }
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "REQUEST-ID": req_id,
            "TIMESTAMP": datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z'),
        }
        resp = requests.post(url, json=payload, headers=headers, timeout=30)
        log_abdm_event("M1", "login_generate_otp", url, "OUTBOUND", request_id=req_id, status_code=resp.status_code)
        if resp.status_code == 200:
            return Response(resp.json(), status=status.HTTP_200_OK)
        return Response({"error": "Failed to send ABHA login OTP", "details": resp.json() if resp.text else "Unknown error"}, status=resp.status_code)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
@permission_classes([IsHMSAuthenticated])
def login_verify_otp_api(request):
    """M1: Verify OTP for existing ABHA login, save profile, and optionally link to UHID."""
    try:
        data = request.data
        client_id = data.get('clientId') or DEFAULT_CLIENT_ID
        client_secret = data.get('clientSecret') or DEFAULT_CLIENT_SECRET
        otp = (data.get('otp') or "").strip()
        txn_id = (data.get('txnId') or "").strip()
        login_hint = (data.get('loginHint') or "abha-number").strip()
        uhid_val = (data.get('uhid') or "").strip()

        if not otp or not txn_id:
            return Response({"error": "otp and txnId are required"}, status=status.HTTP_400_BAD_REQUEST)

        success, token, err = get_session_token(client_id, client_secret)
        if not success:
            return Response({"error": "Failed to get session token", "details": err}, status=status.HTTP_401_UNAUTHORIZED)

        url = f"{ABHA_BASE_URL}/profile/login/verify"
        req_id = str(uuid.uuid4())
        payload = {
            "scope": ["abha-login", f"{login_hint}-verify"],
            "authData": {
                "authMethods": ["otp"],
                "otp": {
                    "txnId": txn_id,
                    "otpValue": encrypt_with_abdm_public_key(otp, token),
                },
            },
        }
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "REQUEST-ID": req_id,
            "TIMESTAMP": datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z'),
        }
        resp = requests.post(url, json=payload, headers=headers, timeout=30)
        log_abdm_event("M1", "login_verify_otp", url, "OUTBOUND", request_id=req_id, txn_id=txn_id, status_code=resp.status_code)
        if resp.status_code == 200:
            resp_data = resp.json()
            accounts = resp_data.get("accounts") or ([resp_data.get("ABHAProfile")] if resp_data.get("ABHAProfile") else [])
            raw_prof = dict(accounts[0]) if accounts and isinstance(accounts[0], dict) else {}

            # Fetch full profile from /profile/account using returned X-Token so address, dob, mobile, photo are populated
            x_token = (resp_data.get("tokens") or {}).get("token") or resp_data.get("token") or ""
            if x_token:
                try:
                    prof_resp = requests.get(
                        f"{ABHA_BASE_URL}/profile/account",
                        headers={
                            "Authorization": f"Bearer {token}",
                            "X-Token": f"Bearer {x_token}" if not x_token.lower().startswith("bearer ") else x_token,
                            "REQUEST-ID": str(uuid.uuid4()),
                            "TIMESTAMP": datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z'),
                        },
                        timeout=20,
                    )
                    if prof_resp.status_code == 200 and isinstance(prof_resp.json(), dict):
                        full_prof = prof_resp.json()
                        for k, v in full_prof.items():
                            if v not in (None, "", []):
                                raw_prof[k] = v
                        resp_data["fullProfile"] = full_prof
                except Exception:
                    pass

            # Normalize name, dob, photo, address, pincode
            if raw_prof:
                if not raw_prof.get("firstName") and raw_prof.get("name"):
                    parts = str(raw_prof.get("name")).strip().split(" ", 1)
                    raw_prof["firstName"] = parts[0]
                    raw_prof["lastName"] = parts[1] if len(parts) > 1 else raw_prof.get("lastName", "")
                if not raw_prof.get("dob") and raw_prof.get("yearOfBirth"):
                    d_part = str(raw_prof.get("dayOfBirth") or "01").zfill(2)
                    m_part = str(raw_prof.get("monthOfBirth") or "01").zfill(2)
                    raw_prof["dob"] = f"{d_part}-{m_part}-{raw_prof.get('yearOfBirth')}"
                if not raw_prof.get("photo") and raw_prof.get("profilePhoto"):
                    raw_prof["photo"] = raw_prof.get("profilePhoto")
                if not raw_prof.get("pinCode") and raw_prof.get("pincode"):
                    raw_prof["pinCode"] = raw_prof.get("pincode")
                resp_data["ABHAProfile"] = raw_prof

                abha_num = raw_prof.get("ABHANumber") or raw_prof.get("abhaNumber")
                abha_addr = raw_prof.get("preferredAbhaAddress") or raw_prof.get("preferredAddress") or (raw_prof.get("phrAddress") or [""])[0] or ""
                if abha_num:
                    from pymongo import MongoClient
                    c = MongoClient(os.getenv("GLOBAL_DB_HOST"), serverSelectionTimeoutMS=3000)
                    existing_doc = c["HMS"]["hospital_abhaprofile"].find_one({"abha_number": abha_num}) or {}
                    update_fields = {
                        "abha_number": abha_num,
                        "first_name": raw_prof.get("firstName") or existing_doc.get("first_name") or "",
                        "last_name": raw_prof.get("lastName") or existing_doc.get("last_name") or "",
                        "dob": raw_prof.get("dob") or existing_doc.get("dob") or "",
                        "gender": raw_prof.get("gender") or existing_doc.get("gender") or "",
                        "abha_address": abha_addr or existing_doc.get("abha_address") or "",
                        "abha_mobile": raw_prof.get("mobile") or existing_doc.get("abha_mobile") or "",
                        "abha_photo": raw_prof.get("photo") or existing_doc.get("abha_photo") or "",
                        "abha_status": raw_prof.get("status") or raw_prof.get("abhaStatus") or existing_doc.get("abha_status") or "",
                        "abha_type": raw_prof.get("abhaType") or existing_doc.get("abha_type") or "",
                        "abha_district_name": raw_prof.get("districtName") or existing_doc.get("abha_district_name") or "",
                        "abha_state_name": raw_prof.get("stateName") or existing_doc.get("abha_state_name") or "",
                        "abha_pincode": raw_prof.get("pinCode") or raw_prof.get("pincode") or existing_doc.get("abha_pincode") or "",
                        "abha_full_address": raw_prof.get("address") or existing_doc.get("abha_full_address") or "",
                    }
                    c["HMS"]["hospital_abhaprofile"].update_one(
                        {"abha_number": abha_num},
                        {"$set": update_fields},
                        upsert=True,
                    )
                    c.close()
                    if uhid_val:
                        _sync_abha_to_patient(uhid_val, abha_num, abha_addr)
            return Response(resp_data, status=status.HTTP_200_OK)
        return Response({"error": "Failed to verify ABHA login OTP", "details": resp.json() if resp.text else "Unknown error"}, status=resp.status_code)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
@permission_classes([IsHMSAuthenticated])
def abha_card_download_api(request):
    """M1: Fetch ABHA Card (base64 PDF/PNG) using X-Token from ABHA login/enrolment."""
    try:
        data = request.data
        client_id = data.get('clientId') or DEFAULT_CLIENT_ID
        client_secret = data.get('clientSecret') or DEFAULT_CLIENT_SECRET
        x_token = (data.get('xToken') or data.get('X-Token') or "").strip()
        if not x_token:
            return Response({"error": "xToken is required to download ABHA card"}, status=status.HTTP_400_BAD_REQUEST)

        success, token, err = get_session_token(client_id, client_secret)
        if not success:
            return Response({"error": "Failed to get session token", "details": err}, status=status.HTTP_401_UNAUTHORIZED)

        url = f"{ABHA_BASE_URL}/profile/account/abha-card"
        req_id = str(uuid.uuid4())
        headers = {
            "Authorization": f"Bearer {token}",
            "X-Token": f"Bearer {x_token}" if not x_token.lower().startswith("bearer ") else x_token,
            "REQUEST-ID": req_id,
            "TIMESTAMP": datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z'),
        }
        resp = requests.get(url, headers=headers, timeout=30)
        log_abdm_event("M1", "abha_card_download", url, "OUTBOUND", request_id=req_id, status_code=resp.status_code)
        if resp.status_code == 200:
            content_type = resp.headers.get("Content-Type", "application/pdf")
            encoded = base64.b64encode(resp.content).decode("utf-8")
            return Response({"success": True, "contentType": content_type, "cardBase64": encoded}, status=status.HTTP_200_OK)
        return Response({"error": "Failed to download ABHA card", "details": resp.text}, status=resp.status_code)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
@permission_classes([IsHMSAuthenticated])
def link_abha_to_patient_api(request):
    """M1: Link a verified ABHA Number / Address to an HMS Patient (UHID)."""
    try:
        uhid_val = (request.data.get("uhid") or "").strip()
        abha_num = (request.data.get("abha_number") or request.data.get("ABHANumber") or "").strip()
        abha_addr = (request.data.get("abha_address") or "").strip()
        if not uhid_val or not abha_num:
            return Response({"error": "uhid and abha_number are required"}, status=status.HTTP_400_BAD_REQUEST)
        _sync_abha_to_patient(uhid_val, abha_num, abha_addr)
        log_abdm_event("M1", "link_abha_patient", "abdm/m1/link-patient/", "INTERNAL", meta={"uhid": uhid_val, "abha_number": abha_num})
        return Response({"success": True, "uhid": uhid_val, "abha_number": abha_num, "abha_address": abha_addr}, status=status.HTTP_200_OK)
    except ValueError as ve:
        return Response({"error": str(ve)}, status=status.HTTP_409_CONFLICT)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
@permission_classes([IsABDMGatewayCallback])
def scan_and_share_profile(request):
    """M1 Scan & Share: Receive patient demographic share from ABHA app and issue OPD token."""
    try:
        from pymongo import MongoClient
        data = request.data or {}
        req_id = data.get("requestId") or str(uuid.uuid4())
        profile = data.get("profile") or {}
        patient_data = profile.get("patient") or {}
        hip_code = (profile.get("hipCode") or "").strip()
        counter_id = (profile.get("counterId") or "OPD-1").strip()

        c = MongoClient(os.getenv("GLOBAL_DB_HOST"), serverSelectionTimeoutMS=3000)
        db = c["HMS"]
        token_num = db["abdm_scan_share_tokens"].count_documents({"date": datetime.now(timezone.utc).strftime("%Y-%m-%d")}) + 1
        token_entry = {
            "requestId": req_id,
            "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "tokenNumber": token_num,
            "hipCode": hip_code,
            "counterId": counter_id,
            "abhaNumber": patient_data.get("healthIdNumber") or "",
            "abhaAddress": patient_data.get("healthId") or "",
            "name": patient_data.get("name") or "",
            "gender": patient_data.get("gender") or "",
            "yearOfBirth": patient_data.get("yearOfBirth") or "",
            "mobile": next((i.get("value") for i in (patient_data.get("identifiers") or []) if i.get("type") == "MOBILE"), ""),
            "rawProfile": patient_data,
            "createdAt": datetime.now(timezone.utc),
        }
        db["abdm_scan_share_tokens"].insert_one(token_entry)
        c.close()

        log_abdm_event("M1", "scan_and_share_receive", "v0.5/patients/profile/share", "INBOUND", request_id=req_id, status_code=202)
        on_share_payload = {
            "requestId": str(uuid.uuid4()),
            "timestamp": datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z'),
            "acknowledgement": {
                "status": "SUCCESS",
                "abhaAddress": token_entry["abhaAddress"],
                "profile": {
                    "context": counter_id,
                    "tokenNumber": str(token_num),
                    "expiry": "1800",
                },
            },
            "resp": {"requestId": req_id},
        }
        try:
            from .abdm_integration import call_gateway
            ok, gw_token, _ = get_session_token(DEFAULT_CLIENT_ID, DEFAULT_CLIENT_SECRET)
            if ok and gw_token:
                gw_resp = call_gateway("v0.5/patients/profile/on-share", on_share_payload, gw_token)
                log_abdm_event("M1", "scan_and_share_on_share", "v0.5/patients/profile/on-share", "OUTBOUND", request_id=on_share_payload["requestId"], status_code=gw_resp.status_code)
        except Exception:
            pass
        return Response(on_share_payload, status=status.HTTP_202_ACCEPTED)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
@permission_classes([IsHMSAuthenticated])
def list_scan_share_tokens_api(request):
    """List OPD Scan & Share queue tokens received from ABDM."""
    try:
        from pymongo import MongoClient
        c = MongoClient(os.getenv("GLOBAL_DB_HOST"), serverSelectionTimeoutMS=3000)
        db = c["HMS"]
        date_str = (request.GET.get("date") or datetime.now(timezone.utc).strftime("%Y-%m-%d")).strip()
        docs = list(db["abdm_scan_share_tokens"].find({"date": date_str}, {"_id": 0}).sort("tokenNumber", -1).limit(100))
        c.close()
        for d in docs:
            if isinstance(d.get("createdAt"), datetime):
                d["createdAt"] = d["createdAt"].isoformat()
        return Response({"success": True, "tokens": docs}, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
