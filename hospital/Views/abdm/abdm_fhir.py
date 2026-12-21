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
    raw_dob = getattr(patient, "dob", None)
    if raw_dob:
        dob_str = raw_dob.strftime("%Y-%m-%d") if hasattr(raw_dob, "strftime") else str(raw_dob)[:10]
    else:
        dob_str = None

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

    # Default SNOMED CT Composition.type + NRCeS profile (OPConsultation)
    hi_type_coding = {"system": "https://projecteka.in/sct", "code": "371530004", "display": "Clinical consultation report"}
    bundle_profile = "https://nrces.in/ndhm/fhir/r4/StructureDefinition/DocumentBundle"
    comp_profile = "https://nrces.in/ndhm/fhir/r4/StructureDefinition/OPConsultRecord"
    section_title = "Chief complaints / Consultation"

    # Practitioner resource (required by NRCeS Document Composition author)
    practitioner_id = f"prac-{care_context_ref}"
    doc_name = "Attending Physician"
    if record_obj is not None:
        doc_name = str(
            getattr(record_obj, "admittingDoctor", None)
            or getattr(record_obj, "doctor_id", None)
            or getattr(record_obj, "doctorName", None)
            or doc_name
        )
    practitioner_resource = {
        "resourceType": "Practitioner",
        "id": practitioner_id,
        "meta": {"profile": ["https://nrces.in/ndhm/fhir/r4/StructureDefinition/Practitioner"]},
        "name": [{"text": doc_name}],
    }
    extra_resources.append(practitioner_resource)

    if care_context_ref.startswith("IP_ADM_"):
        encounter_class = {"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode", "code": "IMP", "display": "inpatient encounter"}
        ip_label = getattr(record_obj, "ipNumber", None) if record_obj is not None else None
        encounter_title = f"IP Admission ({ip_label or care_context_ref})"
        hi_type_coding = {"system": "https://projecteka.in/sct", "code": "373942005", "display": "Discharge summary"}
        comp_profile = "https://nrces.in/ndhm/fhir/r4/StructureDefinition/DischargeSummaryRecord"
        section_title = "Admission / Clinical Summary"
        if record_obj is not None:
            if getattr(record_obj, "admissionDateTime", None):
                encounter_date = record_obj.admissionDateTime.isoformat()
            if getattr(record_obj, "reasonForAdmission", None):
                cond_id = f"cond-{care_context_ref}"
                extra_resources.append({
                    "resourceType": "Condition",
                    "id": cond_id,
                    "meta": {"profile": ["https://nrces.in/ndhm/fhir/r4/StructureDefinition/Condition"]},
                    "subject": {"reference": f"Patient/{patient_res_id}"},
                    "code": {"text": record_obj.reasonForAdmission},
                })
                section_entries.append({"reference": f"Condition/{cond_id}"})

    elif care_context_ref.startswith(("SUMMARY_", "DISCHARGE_")):
        encounter_class = {"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode", "code": "IMP", "display": "inpatient encounter"}
        sum_label = (
            (getattr(record_obj, "summaryNo", None) or getattr(record_obj, "ipNo", None) or record_obj.pk)
            if record_obj is not None
            else care_context_ref
        )
        encounter_title = f"Discharge Summary ({sum_label})"
        hi_type_coding = {"system": "https://projecteka.in/sct", "code": "373942005", "display": "Discharge summary"}
        comp_profile = "https://nrces.in/ndhm/fhir/r4/StructureDefinition/DischargeSummaryRecord"
        section_title = "Discharge Summary"
        if getattr(record_obj, "date", None):
            encounter_date = record_obj.date.isoformat()
        if getattr(record_obj, "disease", None):
            cond_id = f"cond-{care_context_ref}"
            extra_resources.append({
                "resourceType": "Condition",
                "id": cond_id,
                "meta": {"profile": ["https://nrces.in/ndhm/fhir/r4/StructureDefinition/Condition"]},
                "subject": {"reference": f"Patient/{patient_res_id}"},
                "code": {
                    "coding": [{"code": record_obj.diseaseCode}] if getattr(record_obj, "diseaseCode", None) else [],
                    "text": record_obj.disease,
                },
            })
            section_entries.append({"reference": f"Condition/{cond_id}"})

    elif care_context_ref.startswith(("LAB_", "INV_")):
        encounter_title = f"Diagnostic Report ({care_context_ref})"
        hi_type_coding = {"system": "https://projecteka.in/sct", "code": "721981007", "display": "Diagnostic studies report"}
        comp_profile = "https://nrces.in/ndhm/fhir/r4/StructureDefinition/DiagnosticReportRecord"
        section_title = "Diagnostic Report"
        obs_id = f"obs-{care_context_ref}"
        diag_id = f"diag-{care_context_ref}"
        test_label = str(getattr(record_obj, "itemName", None) or getattr(record_obj, "test_name", None) or f"Diagnostic Investigation {care_context_ref}")
        extra_resources.append({
            "resourceType": "Observation",
            "id": obs_id,
            "status": "final",
            "code": {"text": test_label},
            "subject": {"reference": f"Patient/{patient_res_id}"},
        })
        extra_resources.append({
            "resourceType": "DiagnosticReport",
            "id": diag_id,
            "meta": {"profile": ["https://nrces.in/ndhm/fhir/r4/StructureDefinition/DiagnosticReportLab"]},
            "status": "final",
            "code": {"text": test_label},
            "subject": {"reference": f"Patient/{patient_res_id}"},
            "result": [{"reference": f"Observation/{obs_id}"}],
        })
        section_entries.append({"reference": f"DiagnosticReport/{diag_id}"})

    elif care_context_ref.startswith(("PHARM_", "RX_", "WR_")):
        encounter_title = f"Prescription ({care_context_ref})"
        hi_type_coding = {"system": "https://projecteka.in/sct", "code": "440545006", "display": "Prescription record"}
        comp_profile = "https://nrces.in/ndhm/fhir/r4/StructureDefinition/PrescriptionRecord"
        section_title = "Prescription"
        med_req_id = f"medreq-{care_context_ref}"
        med_label = str(getattr(record_obj, "item_name", None) or getattr(record_obj, "medicine_name", None) or f"Prescribed Medication ({care_context_ref})")
        extra_resources.append({
            "resourceType": "MedicationRequest",
            "id": med_req_id,
            "meta": {"profile": ["https://nrces.in/ndhm/fhir/r4/StructureDefinition/MedicationRequest"]},
            "status": "active",
            "intent": "order",
            "medicationCodeableConcept": {"text": med_label},
            "subject": {"reference": f"Patient/{patient_res_id}"},
            "requester": {"reference": f"Practitioner/{practitioner_id}"},
        })
        section_entries.append({"reference": f"MedicationRequest/{med_req_id}"})

    elif care_context_ref.startswith(("IMM_", "IMMUNIZATION_")):
        encounter_title = f"Immunization Record ({care_context_ref})"
        hi_type_coding = {"system": "https://projecteka.in/sct", "code": "41000179103", "display": "Immunization record"}
        comp_profile = "https://nrces.in/ndhm/fhir/r4/StructureDefinition/ImmunizationRecord"
        section_title = "Immunization"
        imm_id = f"imm-{care_context_ref}"
        vaccine_label = str(getattr(record_obj, "vaccine_name", None) or getattr(record_obj, "item_name", None) or f"Routine Immunization ({care_context_ref})")
        extra_resources.append({
            "resourceType": "Immunization",
            "id": imm_id,
            "meta": {"profile": ["https://nrces.in/ndhm/fhir/r4/StructureDefinition/Immunization"]},
            "status": "completed",
            "vaccineCode": {"text": vaccine_label},
            "patient": {"reference": f"Patient/{patient_res_id}"},
            "occurrenceDateTime": encounter_date,
        })
        section_entries.append({"reference": f"Immunization/{imm_id}"})

    elif care_context_ref.startswith(("DOC_", "HEALTHDOC_")):
        encounter_title = f"Health Document Record ({care_context_ref})"
        hi_type_coding = {"system": "https://projecteka.in/sct", "code": "419891008", "display": "Record artifact"}
        comp_profile = "https://nrces.in/ndhm/fhir/r4/StructureDefinition/HealthDocumentRecord"
        section_title = "Health Document"
        doc_id = f"docref-{care_context_ref}"
        doc_title = str(getattr(record_obj, "title", None) or f"Clinical Document ({care_context_ref})")
        extra_resources.append({
            "resourceType": "DocumentReference",
            "id": doc_id,
            "meta": {"profile": ["https://nrces.in/ndhm/fhir/r4/StructureDefinition/DocumentReference"]},
            "status": "current",
            "type": {"text": doc_title},
            "subject": {"reference": f"Patient/{patient_res_id}"},
            "content": [{"attachment": {"contentType": "application/pdf", "title": doc_title}}],
        })
        section_entries.append({"reference": f"DocumentReference/{doc_id}"})

    elif care_context_ref.startswith("WELLNESS_"):
        encounter_title = f"Wellness Record ({care_context_ref})"
        hi_type_coding = {"system": "https://projecteka.in/sct", "code": "371530004", "display": "Clinical consultation report"}
        comp_profile = "https://nrces.in/ndhm/fhir/r4/StructureDefinition/WellnessRecord"
        section_title = "Vital Signs"
        obs_id = f"vital-{care_context_ref}"
        extra_resources.append({
            "resourceType": "Observation",
            "id": obs_id,
            "meta": {"profile": ["https://nrces.in/ndhm/fhir/r4/StructureDefinition/ObservationVitalSigns"]},
            "status": "final",
            "code": {"text": "Vital Signs Panel"},
            "subject": {"reference": f"Patient/{patient_res_id}"},
            "valueString": str(getattr(record_obj, "summary", None) or "Normal vitals recorded"),
        })
        section_entries.append({"reference": f"Observation/{obs_id}"})

    elif care_context_ref.startswith("OP_BILL_") and record_obj is not None:
        encounter_title = f"OP Visit ({record_obj.bill_number})"
        if getattr(record_obj, "billed_date", None):
            encounter_date = record_obj.billed_date.isoformat()

    encounter_resource = {
        "resourceType": "Encounter",
        "id": encounter_id,
        "meta": {"profile": ["https://nrces.in/ndhm/fhir/r4/StructureDefinition/Encounter"]},
        "status": "finished",
        "class": encounter_class,
        "subject": {"reference": f"Patient/{patient_res_id}"},
        "period": {"start": encounter_date},
    }

    composition_resource = {
        "resourceType": "Composition",
        "id": composition_id,
        "meta": {"profile": [comp_profile]},
        "status": "final",
        "type": {
            "coding": [hi_type_coding],
            "text": encounter_title,
        },
        "subject": {"reference": f"Patient/{patient_res_id}"},
        "encounter": {"reference": f"Encounter/{encounter_id}"},
        "date": _iso_now(),
        "author": [{"reference": f"Practitioner/{practitioner_id}"}, {"reference": f"Organization/{org_id}"}],
        "title": encounter_title,
        "section": [
            {
                "title": section_title,
                "code": {"coding": [hi_type_coding]},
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
        "meta": {"lastUpdated": _iso_now(), "profile": [bundle_profile]},
        "identifier": {"system": "https://ndhm.in", "value": bundle_id},
        "type": "document",
        "timestamp": _iso_now(),
        "entry": entries,
    }
