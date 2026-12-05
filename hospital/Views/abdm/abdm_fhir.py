import os
import uuid
from datetime import datetime, timezone


def _iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _fhir_gender(gender: str) -> str:
    g = (gender or "").strip().lower()
    if g in ("m", "male"):
        return "male"
    if g in ("f", "female"):
        return "female"
    if g in ("o", "other"):
        return "other"
    return "unknown"


def build_fhir_bundle(patient, care_context_ref: str, record_obj=None) -> dict:
    """
    Build an ABDM-compliant FHIR R4 Document Bundle for a given Patient & care context.
    Supports OP_BILL_<bill_number>, IP_ADM_<ipNumber>, and SUMMARY_<id>.
    """
    bundle_id = str(uuid.uuid4())
    patient_res_id = str(patient.uhid or patient.pk)
    org_id = os.getenv("ABDM_SERVICE_ID", "HMS_HIP_SERVICE_001")
    org_name = os.getenv("ABDM_HOSPITAL_NAME", "Shanmuga Hospital")
    encounter_id = f"enc-{care_context_ref}"
    composition_id = f"comp-{care_context_ref}"

    full_name = f"{patient.firstName or ''} {patient.lastName or ''}".strip() or patient.uhid
    dob_str = patient.dob.strftime("%Y-%m-%d") if getattr(patient, "dob", None) else None

    patient_resource = {
        "resourceType": "Patient",
        "id": patient_res_id,
        "identifier": [
            {
                "type": {"coding": [{"system": "http://terminology.hl7.org/CodeSystem/v2-0203", "code": "MR"}]},
                "value": str(patient.uhid),
            }
        ],
        "name": [{"text": full_name}],
        "gender": _fhir_gender(getattr(patient, "gender", "")),
        "telecom": [{"system": "phone", "value": str(patient.mobilePhone)}] if getattr(patient, "mobilePhone", None) else [],
    }
    if dob_str:
        patient_resource["birthDate"] = dob_str
    if getattr(patient, "abha_number", None):
        patient_resource["identifier"].append({
            "system": "https://healthid.ndhm.gov.in",
            "value": str(patient.abha_number),
        })

    org_resource = {
        "resourceType": "Organization",
        "id": org_id,
        "name": org_name,
    }

    encounter_class = {"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode", "code": "AMB", "display": "ambulatory"}
    encounter_title = f"OP Consultation ({care_context_ref})"
    encounter_date = _iso_now()
    section_entries = []
    extra_resources = []

    if care_context_ref.startswith("IP_ADM_") and record_obj is not None:
        encounter_class = {"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode", "code": "IMP", "display": "inpatient encounter"}
        encounter_title = f"IP Admission ({record_obj.ipNumber})"
        if getattr(record_obj, "admissionDateTime", None):
            encounter_date = record_obj.admissionDateTime.isoformat()
        if getattr(record_obj, "reasonForAdmission", None):
            cond_id = f"cond-{care_context_ref}"
            extra_resources.append({
                "resourceType": "Condition",
                "id": cond_id,
                "subject": {"reference": f"Patient/{patient_res_id}"},
                "code": {"text": record_obj.reasonForAdmission},
            })
            section_entries.append({"reference": f"Condition/{cond_id}"})

    elif care_context_ref.startswith("SUMMARY_") and record_obj is not None:
        encounter_class = {"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode", "code": "IMP", "display": "inpatient encounter"}
        encounter_title = f"Discharge Summary ({record_obj.summaryNo or record_obj.ipNo or record_obj.pk})"
        if getattr(record_obj, "date", None):
            encounter_date = record_obj.date.isoformat()
        if getattr(record_obj, "disease", None):
            cond_id = f"cond-{care_context_ref}"
            extra_resources.append({
                "resourceType": "Condition",
                "id": cond_id,
                "subject": {"reference": f"Patient/{patient_res_id}"},
                "code": {
                    "coding": [{"code": record_obj.diseaseCode}] if getattr(record_obj, "diseaseCode", None) else [],
                    "text": record_obj.disease,
                },
            })
            section_entries.append({"reference": f"Condition/{cond_id}"})

    elif care_context_ref.startswith("OP_BILL_") and record_obj is not None:
        encounter_title = f"OP Visit ({record_obj.bill_number})"
        if getattr(record_obj, "billed_date", None):
            encounter_date = record_obj.billed_date.isoformat()

    encounter_resource = {
        "resourceType": "Encounter",
        "id": encounter_id,
        "status": "finished",
        "class": encounter_class,
        "subject": {"reference": f"Patient/{patient_res_id}"},
        "period": {"start": encounter_date},
    }

    composition_resource = {
        "resourceType": "Composition",
        "id": composition_id,
        "status": "final",
        "type": {
            "coding": [{"system": "https://projecteka.in/sct", "code": "371530004", "display": "Clinical consultation report"}],
            "text": encounter_title,
        },
        "subject": {"reference": f"Patient/{patient_res_id}"},
        "encounter": {"reference": f"Encounter/{encounter_id}"},
        "date": _iso_now(),
        "author": [{"reference": f"Organization/{org_id}"}],
        "title": encounter_title,
        "section": [
            {
                "title": encounter_title,
                "entry": section_entries or [{"reference": f"Encounter/{encounter_id}"}],
            }
        ],
    }

    entries = [
        {"fullUrl": f"Composition/{composition_id}", "resource": composition_resource},
        {"fullUrl": f"Patient/{patient_res_id}", "resource": patient_resource},
        {"fullUrl": f"Organization/{org_id}", "resource": org_resource},
        {"fullUrl": f"Encounter/{encounter_id}", "resource": encounter_resource},
    ]
    for res in extra_resources:
        entries.append({"fullUrl": f"{res['resourceType']}/{res['id']}", "resource": res})

    return {
        "resourceType": "Bundle",
        "id": bundle_id,
        "meta": {"lastUpdated": _iso_now()},
        "identifier": {"system": "https://ndhm.in", "value": bundle_id},
        "type": "document",
        "timestamp": _iso_now(),
        "entry": entries,
    }
