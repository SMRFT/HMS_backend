# ABDM (M1 → M4) End-to-End Testing Guide

Follow these steps from start to finish to test **M1 (ABHA)**, **M2 (HIP)**, **M3 (HIU)**, and **M4 (HFR/HPR)** in your HMS.

---

## Step 1: Start Backend, Ngrok & Frontend

1. **Start Django Backend:**
   ```powershell
   cd "d:\Parthi\New HMS\HMS_backend"
   .\venv\Scripts\python.exe manage.py runserver 0.0.0.0:8000
   ```
2. **Start Ngrok (for ABDM Gateway callbacks):**
   ```powershell
   ngrok http 8000
   ```
   - Copy the `https://....ngrok-free.dev` URL.
   - Ensure `ABDM_BRIDGE_URL` in `HMS_backend/.env` and **Callback URL** in the ABDM Sandbox Portal match this URL.
   - Monitor live incoming Gateway requests at: `http://127.0.0.1:4040`
3. **Start React Frontend:**
   ```powershell
   cd "d:\Parthi\New HMS\HMS_Frontend"
   npm start
   ```
4. **Verify Sidebar Menu:**
   - Log in to HMS and open the **`ABHA / ABDM`** group in the sidebar. You should see:
     - **ABHA Patients** (`/ABHAPatients`)
     - **ABDM Consents & Links** (`/ABDMConsents`)
     - **ABDM HIU Records** (`/ABDMHIU`)
     - **ABDM HFR & HPR** (`/ABDMRegistry`)
     - **ABDM Settings** (`/ABDMSettings`)

---

## Step 2: Test Milestone 1 (M1 — ABHA Creation & Linking)

1. Open **Patient Registration** (`/PatientRegistrationForm`).
2. Click **Link ABHA** -> enter Sandbox Aadhaar & request OTP (`POST /abdm/m1/generate-otp/`).
3. Enter OTP & verify (`POST /abdm/m1/verify-otp/`).
   - Patient form fields auto-fill with ABHA details, and profile saves to `ABHAProfile`.
4. Open **ABHA Patients** (`/ABHAPatients`) -> verify the linked profile appears in Card/List view (`GET /abha-profiles/`).

---

## Step 3: Test Milestone 2 (M2 — HIP: Sharing Hospital Records)

1. **Preview Patient Care Contexts (Browser / UI):**
   - Open **ABDM Consents & Links** (`/ABDMConsents`) -> **Link Care Contexts** tab.
   - Enter UHID (e.g. `S025/011900`) and click **Preview Care Contexts** (`GET /abdm/m2/patient-contexts/?uhid=S025/011900`).
   - It should display real OP Billing / IP Admission / Discharge Summary records.
2. **Test Discovery Callback (Postman or ABDM Sandbox PHR App):**
   - `POST https://<your-ngrok-domain>/v0.5/care-contexts/discover`
   ```json
   {
     "requestId": "11111111-1111-1111-1111-111111111111",
     "transactionId": "22222222-2222-2222-2222-222222222222",
     "patient": {
       "id": "test@sbx",
       "verifiedIdentifiers": [
         { "type": "MOBILE", "value": "7904119642" }
       ]
     }
   }
   ```
   - Expected: `202 Accepted` (visible in `http://127.0.0.1:4040`).
3. **Test Link & Consent Flow:**
   - When ABDM Gateway calls `/v0.5/links/link/init`, `/v0.5/links/link/confirm`, and `/v0.5/consents/hip/notify`, check **ABDM Consents & Links** (`/ABDMConsents`) -> the new Consent & Link records appear in the tables.
   - When `/v0.5/health-information/hip/request` is called for a `GRANTED` consent, the backend builds the FHIR Bundle, encrypts it with Fidelius (`X25519 + AES-GCM`), and pushes it to `dataPushUrl`.

---

## Step 4: Test Milestone 3 (M3 — HIU: Fetching External Records)

1. Open **ABDM HIU Records** (`/ABDMHIU`).
2. Under **Raise New HIU Consent Request**:
   - Enter Patient ABHA Address (e.g. `parthiban@sbx`).
   - Select Purpose (`CAREMGT`), HI Types (`OPConsultation`, `DischargeSummary`, etc.), and Date Range.
   - Click **Send Consent Request** (`POST /abdm/m3/consent-request/`).
3. Once the patient approves in the PHR app (`/v0.5/consents/hiu/notify` updates status to `GRANTED`):
   - Click **Fetch Records** (`POST /abdm/m3/fetch-records/`).
4. When the remote HIP pushes encrypted data to `/abdm/m3/data-push/`, the backend decrypts it and saves it.
5. Switch to the **Fetched Records** tab to view the decrypted FHIR JSON bundle.

---

## Step 5: Test Milestone 4 (M4 — HFR & HPR Registry)

1. Open **ABDM HFR & HPR** (`/ABDMRegistry`).
2. **HFR Tab (Health Facility Registry):**
   - Enter `HFR Facility ID`, `Facility Name`, `District`, `State`, `Bridge Service ID`.
   - Click **Save Facility** (`POST /abdm/m4/hfr/save/`) -> verify it appears in the table (`GET /abdm/m4/hfr/list/`).
3. **HPR Tab (Healthcare Professionals Registry):**
   - Enter Doctor `HPR ID` (e.g. `dr.arun@hpr.abdm`), `Doctor Name`, `HMS Doctor Code`, `Reg No.`, `Speciality`.
   - Click **Verify & Link HPR** (`POST /abdm/m4/hpr/verify/`) -> verify it appears in the table (`GET /abdm/m4/hpr/list/`).

---

## Step 6: Going to Production

Before moving from Sandbox to Live, follow all steps in `hospital/Views/abdm/README.md`.
