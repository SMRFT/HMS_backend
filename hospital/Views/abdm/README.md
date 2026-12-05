# ABDM / ABHA Integration — Production Checklist

Currently, the ABDM integration is configured for **Sandbox (Testing)** in `.env`.
When moving to **Production (Live)**, complete the following steps:

---

## 1. Update Backend `.env` (`HMS_backend/.env`)

Replace the sandbox values with your NHA/ABDM production credentials and endpoints:

```env
ABDM_CLIENT_ID=<YOUR_PRODUCTION_CLIENT_ID>
ABDM_CLIENT_SECRET=<YOUR_PRODUCTION_CLIENT_SECRET>
ABDM_BASE_URL=<ABDM_PRODUCTION_GATEWAY_URL>
ABDM_ABHA_BASE_URL=https://abha.abdm.gov.in/abha/api/v3
ABDM_CM_ID=abdm
ABDM_BRIDGE_URL=https://<your-production-domain>/
ABDM_SERVICE_ID=<YOUR_PRODUCTION_HIP_SERVICE_ID>
```

> **Note:** Keep `ABDM_CLIENT_SECRET` only in `HMS_backend/.env`. Never expose it in frontend code or `.env` on the client side.

---

## 2. Update Frontend `.env` (`HMS_Frontend/.env`)

Update the public ABDM values and backend base URL for production:

```env
REACT_APP_BACKEND_HMS_BASE_URL=<YOUR_PRODUCTION_BACKEND_URL>
REACT_APP_ABDM_CLIENT_ID=<YOUR_PRODUCTION_CLIENT_ID>
REACT_APP_ABDM_SERVICE_ID=<YOUR_PRODUCTION_HIP_SERVICE_ID>
REACT_APP_ABDM_BRIDGE_URL=https://<your-production-domain>/
```

---

## 3. Register Production Bridge URL & HIP Service

1. Ensure your production backend is reachable over **HTTPS** (ABDM requires valid SSL/TLS).
2. Register the production bridge URL and HIP service ID either from:
   - The **ABDM Settings** page in the frontend (`/ABDMSettings`), or
   - Running `python hospital/Views/abdm/abdm_setup.py` with production `.env` loaded.

---

## 4. Secure API Endpoints (Permissions)

Currently, the ABDM views use `@permission_classes([AllowAny])` for testing:
- **`hospital/Views/abdm/abdm_integration.py`** (`update_bridge_url_api`, `add_service_api`, `get_services_api`)
- **`hospital/Views/abdm/abdm_m1.py`** (`generate_otp_api`, `verify_otp_api`, `abha_profile_list_api`)
- **`hospital/Views/abdm/abdm_m2_hip.py`** (`discover_care_contexts`, `link_init`, `link_confirm`)

Before going live:
1. Change internal HMS endpoints (`abdm/*`, `abha-profiles/`) from `AllowAny` to `IsAuthenticated` (with appropriate admin/staff role checks).
2. Add ABDM Gateway token/signature verification on HIP callback endpoints (`v0.5/*`).

---

## 5. Replace Placeholder HIP Data (`abdm_m2_hip.py`)

In `hospital/Views/abdm/abdm_m2_hip.py`, replace the test placeholders (`"HOSP_PATIENT_1"`, `"VISIT_01"`, `"John Doe"`, `"OPD Visit - General Medicine"`) with actual `Patient` and visit/encounter records from the database.

---

## 6. Frontend UI Labels (Optional)

- Update sandbox-specific labels in:
  - `HMS_Frontend/src/Components/ABDM/ABDMSettings.js` (`"Client ID (Sandbox ID)"`)
  - `HMS_Frontend/src/Components/ABDM/CreateABHAModal.js` (`"(Mandatory for Sandbox)"`)
- Remove the duplicate `ABDMSettings.jsx` if only `ABDMSettings.js` is needed.
