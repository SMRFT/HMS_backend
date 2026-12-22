from django.shortcuts import render
from datetime import datetime, time
import re
from django.db.models import Q
from rest_framework.response import Response
from django.http import JsonResponse
from rest_framework import status
from django.utils import timezone
from pymongo import MongoClient
import pytz
from django.utils.timezone import now
from rest_framework.parsers import MultiPartParser, FormParser
from bson import Decimal128
import json
from django.views.decorators.csrf import csrf_exempt

# Auth/permissions
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.permissions import AllowAny
from pyauth.auth import HasRoleAndDataPermission

import os
from dotenv import load_dotenv
load_dotenv()
    
from .models import Billing, TempPatientRegistration, Refund, Patient, UHIDCounter, Admission, get_safe_uhid_counter

from .models import Billing
from .serializers import PatientSerializer




def custom_page_not_found(request, exception):
    if 'application/json' in request.META.get('HTTP_ACCEPT', ''):
        return JsonResponse({
            'status': 'error',
            'message': 'Page not found',
            'details': 'The requested URL was not found on this server.'
        }, status=404)
    return render(request, 'errors/404.html', status=404)


    
@api_view(['GET', 'POST'])
@csrf_exempt
@permission_classes([HasRoleAndDataPermission])
def patientCreateView(request):
    # Extract audit info from request data
    employee_id = (
        request.data.get('auth-user-id') or
        request.headers.get('auth-user-id') or
        "system"
    )
    hospital_code = (
        request.data.get('auth-hospital-code') or
        request.headers.get('auth-hospital-code') or
        "system"
    )
    branch_code = (
        request.data.get('auth-branch-code') or
        request.headers.get('auth-branch-code') or
        "system"
    )
    outlet_code = request.data.get('auth-outlet-code')
    
    
    if request.method == 'GET':
        uhid = (request.GET.get('uhid') or '').strip()
        ip_number = (request.GET.get('ip_number') or '').strip()
        mobile = (request.GET.get('mobile') or '').strip()
        search_query = (request.GET.get('q') or request.GET.get('search') or '').strip()

        has_filter = bool(uhid or ip_number or mobile or search_query)
        if has_filter:
            query_filters = Q()
            admitted_uhids = set()

            def build_term_q(val, is_field=None):
                sub_q = Q()
                val = val.strip()
                if not val:
                    return sub_q
                digits = re.sub(r'\D', '', val)

                # 1. Short numeric search (2 to 5 digits): match strictly by END of number (suffix match)
                if val.isdigit() and 2 <= len(val) <= 5:
                    if is_field in (None, 'uhid'):
                        sub_q |= Q(uhid__iendswith=val) | Q(uhid__iendswith=f"/{val}") | Q(uhid__iendswith=f"0{val}")
                    if is_field in (None, 'mobile'):
                        sub_q |= Q(mobilePhone__iendswith=val)
                    if is_field in (None, 'ip'):
                        try:
                            adm_uhids = Admission.objects.filter(
                                Q(ipNumber__iendswith=val) | Q(ipNumber__iexact=val)
                            ).values_list('uhid', flat=True)[:100]
                            for au in adm_uhids:
                                if au:
                                    admitted_uhids.add(au)
                        except Exception as adm_e:
                            print(f"Error querying Admission by IP: {adm_e}")
                    return sub_q

                # 2. 10-digit mobile number: match exact phone variations
                if len(digits) == 10:
                    if is_field in (None, 'mobile'):
                        sub_q |= (
                            Q(mobilePhone=digits) |
                            Q(mobilePhone=f"+91{digits}") |
                            Q(mobilePhone=f"+91 {digits}") |
                            Q(mobilePhone=f"0{digits}") |
                            Q(mobilePhone__iendswith=digits)
                        )
                    if is_field in (None, 'uhid'):
                        sub_q |= Q(uhid__iexact=val) | Q(uhid__iendswith=val)
                    return sub_q

                # 3. Alphanumeric / Name / Full UHID:
                if is_field in (None, 'uhid'):
                    sub_q |= Q(uhid__iexact=val) | Q(uhid__icontains=val) | Q(uhid__iendswith=val)
                if is_field in (None, 'mobile'):
                    if digits:
                        sub_q |= Q(mobilePhone__icontains=digits) | Q(mobilePhone__iendswith=digits)
                    else:
                        sub_q |= Q(mobilePhone__icontains=val)
                if is_field in (None, 'name'):
                    sub_q |= Q(firstName__icontains=val) | Q(lastName__icontains=val)
                if is_field in (None, 'ip'):
                    try:
                        adm_uhids = Admission.objects.filter(
                            Q(ipNumber__iexact=val) | Q(ipNumber__icontains=val) | Q(ipNumber__iendswith=val)
                        ).values_list('uhid', flat=True)[:100]
                        for au in adm_uhids:
                            if au:
                                admitted_uhids.add(au)
                    except Exception as adm_e:
                        print(f"Error querying Admission by IP: {adm_e}")

                return sub_q

            # Apply specific fields
            specific_queries = []
            if uhid:
                uq = build_term_q(uhid, 'uhid')
                if uq: specific_queries.append(uq)
            if mobile:
                mq = build_term_q(mobile, 'mobile')
                if mq: specific_queries.append(mq)
            if ip_number:
                iq = build_term_q(ip_number, 'ip')
                if iq: specific_queries.append(iq)

            if specific_queries:
                for sq in specific_queries:
                    query_filters |= sq

            if search_query:
                q_terms = [t.strip() for t in search_query.split() if t.strip()]
                for qt in q_terms:
                    query_filters |= build_term_q(qt)

            if admitted_uhids:
                query_filters |= Q(uhid__in=list(admitted_uhids)[:100])

            patients = Patient.objects.filter(query_filters).distinct()[:50]
        else:
            patients = Patient.objects.all().order_by('-id')[:50]

        serializer = PatientSerializer(patients, many=True)
        serialized_data = list(serializer.data)

        # Attach latest IP number to serialized patients
        matched_uhids = [p.get('uhid') for p in serialized_data if p.get('uhid')]
        if matched_uhids:
            try:
                admissions = Admission.objects.filter(uhid__in=matched_uhids).order_by('-admissionDateTime')
                adm_map = {}
                for adm in admissions:
                    if adm.uhid not in adm_map:
                        adm_map[adm.uhid] = adm.ipNumber
                for p in serialized_data:
                    p['ip_number'] = adm_map.get(p.get('uhid'), '')
            except Exception as e:
                print(f"Error mapping admissions to patients: {e}")

        return Response(serialized_data, status=status.HTTP_200_OK)

    elif request.method == 'POST':
        print("Received POST data:", request.data)
        
        post_data = request.data.copy() if hasattr(request.data, 'copy') else dict(request.data)
        # Ensure backward compatibility between guardian_name and spouse_name
        if post_data.get('guardian_name') and not post_data.get('spouse_name'):
            post_data['spouse_name'] = post_data.get('guardian_name')
        elif post_data.get('spouse_name') and not post_data.get('guardian_name'):
            post_data['guardian_name'] = post_data.get('spouse_name')

        uhid = post_data.get('uhid')
        patient = None
        is_existing_patient = False

        # If customer type is not insurance, explicitly reset company_code
        cust_type = str(post_data.get('customer_type') or post_data.get('customerType') or '').strip().lower()
        if not cust_type and uhid:
            try:
                temp_p = Patient.objects.get(uhid=uhid)
                cust_type = str(getattr(temp_p, 'customer_type', '')).strip().lower()
            except Patient.DoesNotExist:
                pass

        if cust_type != 'insurance':
            post_data['company_code'] = ''

        if uhid:
            try:
                patient = Patient.objects.get(uhid=uhid)
                is_existing_patient = True
                print(f"Found existing patient: {patient}")
                serializer = PatientSerializer(patient, data=post_data, partial=True)
            except Patient.DoesNotExist:
                print(f"Patient with UHID {uhid} not found. Creating new...")
                serializer = PatientSerializer(data=post_data)
        else:
            print("No UHID provided. Creating new patient...")
            serializer = PatientSerializer(data=post_data)

        if serializer.is_valid():
            print("Serializer Valid. Saving...")
            try:
                # Set audit fields before saving. 
                # Per requirements: only hospital_code is needed here, not branch/outlet.
                save_kwargs = {
                    'lastmodified_by': employee_id,
                    'hospital_code': hospital_code,
                    'branch_code': branch_code,
                    'outlet_code': outlet_code
                }
                if not serializer.instance:
                    save_kwargs['created_by'] = employee_id
                    # Add registration date for new patients in local IST timezone
                    save_kwargs['registration_date'] = (timezone.localdate() if hasattr(timezone, 'localdate') else timezone.localtime(timezone.now()).date()).strftime("%Y-%m-%d")
                    
                patient = serializer.save(**save_kwargs)
                print("Patient Saved:", patient)

                # Explicitly clear company_code / company_name in both ORM and MongoDB when customer_type is not insurance
                if cust_type != 'insurance':
                    if getattr(patient, 'company_code', None):
                        patient.company_code = ''
                        Patient.objects.filter(uhid=patient.uhid).update(company_code='')
                    try:
                        from .Views.dbcollection import patient_collection
                        patient_collection.update_one(
                            {"uhid": patient.uhid},
                            {
                                "$set": {
                                    "company_code": "",
                                    "customer_type": patient.customer_type,
                                },
                                "$unset": {
                                    "customerType": "",
                                    "company_name": "",
                                    "companyName": "",
                                },
                            }
                        )
                    except Exception as mongo_err:
                        print("MongoDB patient company_code clear error in patientCreateView:", mongo_err)
            except Exception as e:
                print("Error saving patient:", e)
                import traceback
                traceback.print_exc()
                raise e


            # ✅ Create Billing record only when appropriate (skip blank demographic-only edits)
            registration_fee = clean_decimal(request.data.get('registrationFee'))
            consulting_fee = clean_decimal(request.data.get('consultingFee'))
            total_fees = clean_decimal(request.data.get('totalFees'))
            payment_method = request.data.get('payment_method', None)
            doctor_id = request.data.get('employeeId', None)
            if isinstance(doctor_id, str):
                doctor_id = doctor_id.strip() or None

            has_visit_billing = bool(doctor_id) or any(
                v is not None and v > 0 for v in (registration_fee, consulting_fee, total_fees)
            )
            if is_existing_patient and not has_visit_billing:
                return Response({
                    "message": "Patient details updated successfully.",
                    "uhid": patient.uhid,
                    "bill_number": None,
                    "bill_created": False,
                    "patient": serializer.data
                }, status=status.HTTP_200_OK)

            # Rapid double-submit guard (60s window for exact same UHID + doctor + total_fees)
            # Allows legitimate revisits for a different doctor even seconds later.
            try:
                from datetime import timedelta
                cutoff = timezone.now() - timedelta(seconds=60)
                recent_dup = Billing.objects.filter(
                    uhid=patient.uhid,
                    outlet_code=outlet_code,
                    doctor_id=doctor_id,
                    total_fees=total_fees,
                    created_date__gte=cutoff,
                    is_active=True
                ).order_by('-created_date').first()
                if recent_dup:
                    return Response({
                        "message": "Patient registered successfully.",
                        "uhid": patient.uhid,
                        "bill_number": recent_dup.bill_number,
                        "bill_created": False,
                        "patient": serializer.data
                    }, status=status.HTTP_200_OK)
            except Exception as dup_err:
                print("Duplicate billing check warning:", dup_err)

            # Determine payment status, timing and method
            payment_timing = request.data.get('payment_timing', 'pay_now')
            raw_payment_status = request.data.get('payment_status')
            cust_type = str(request.data.get('customer_type') or request.data.get('customerType') or getattr(patient, 'customer_type', '')).strip().lower()

            if payment_timing == 'pay_later':
                payment_status = 'Pending'
            else:
                # Pay Now / Cash at counter registration -> Cash Pending
                payment_status = 'Pending' if (not raw_payment_status or raw_payment_status in ['Paid', 'Billing', 'Pending']) else raw_payment_status

            # Enforce payment_method for billing: only 'Cash' or 'Credit' (no 'Insurance Credit')
            if not payment_method or payment_method in ['Insurance Credit', 'Pay Later', 'Credit']:
                if cust_type == 'insurance' or payment_timing == 'pay_later' or payment_method in ['Insurance Credit', 'Pay Later', 'Credit']:
                    payment_method = 'Credit'
                else:
                    payment_method = 'Cash'
            elif str(payment_method).strip().lower() in ['insurance credit', 'pay later']:
                payment_method = 'Credit'

            paid_date = timezone.now() if payment_status == 'Paid' else None

            # Determine bill_type based on outlet_code
            bill_type = None
            if outlet_code == "OLET004":
                bill_type = 19
            elif outlet_code == "OLET003":
                bill_type = 5

            billing = Billing.objects.create(
                patient=patient,
                uhid=patient.uhid,
                registration_fee=registration_fee,
                consulting_fee=consulting_fee,
                total_fees=total_fees,
                payment_method=payment_method,
                payment_status=payment_status,
                paid_date=paid_date,
                doctor_id=doctor_id,
                created_by=employee_id,
                lastmodified_by=employee_id,
                hospital_code=hospital_code,
                branch_code=branch_code,
                outlet_code=outlet_code,
                shiftno=request.data.get('shiftno'),
                bill_type=bill_type
            )

            # Ensure uhid is saved directly on MongoDB document as well
            if patient and patient.uhid and billing and billing.bill_number:
                try:
                    from pymongo import MongoClient
                    mongo_host = os.getenv("GLOBAL_DB_HOST")
                    if mongo_host:
                        m_client = MongoClient(mongo_host, serverSelectionTimeoutMS=2000)
                        m_client["HMS"]["hospital_billing"].update_one(
                            {"bill_number": billing.bill_number},
                            {"$set": {"uhid": patient.uhid}}
                        )
                        m_client.close()
                except Exception as m_err:
                    print("Error ensuring uhid on hospital_billing document:", m_err)

            return Response({
                "message": "Patient registered successfully.",
                "uhid": patient.uhid,
                "bill_number": billing.bill_number,
                "patient": serializer.data
            }, status=status.HTTP_201_CREATED)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


    

from bson import Decimal128
# Helper function to convert Decimal128 fields to float
def convert_decimal128_to_float(data):
    for key, value in data.items():
        if isinstance(value, Decimal128):
            data[key] = float(value.to_decimal())
        elif isinstance(value, dict):
            convert_decimal128_to_float(value)  # Recurse if nested dict
    return data







from .models import Summary
from .serializers import SummarySerializer

@api_view(['GET'])
def get_summaries(request):
    summaries = Summary.objects.all()
    serializer = SummarySerializer(summaries, many=True)
    return Response(serializer.data, status=status.HTTP_200_OK)




from rest_framework.response import Response
from rest_framework.decorators import api_view
from .models import Patient
from .serializers import PatientSerializer

@api_view(['GET'])
def op_patient_detail_by_uhid(request, uhid):
    try:
        patient = Patient.objects.get(uhid=uhid)
        serializer = PatientSerializer(patient)
        return Response(serializer.data)
    except Patient.DoesNotExist:
        return Response({"error": "Patient not found"}, status=404)

    

from rest_framework.response import Response
from rest_framework.decorators import api_view
from .models import Admission
from .serializers import AdmissionSerializer

@api_view(['GET'])
def ip_patient_detail_by_ipNumber(request, ipNumber):
    try:
        patient = Admission.objects.get(ipNumber=ipNumber)
        serializer = AdmissionSerializer(patient)
        return Response(serializer.data)
    except Admission.DoesNotExist:
        return Response({"error": "Patient not found"}, status=404)   
    
    



from rest_framework.decorators import api_view
from rest_framework.response import Response
from .models import ReferenceDoctor
from .serializers import ReferenceDoctorSerializer

# ✅ Save Reference Doctor (POST)
@api_view(['POST'])
def save_reference_doctor(request):
    serializer = ReferenceDoctorSerializer(data=request.data)
    if serializer.is_valid():
        serializer.save()
        return Response({"message": "Reference doctor saved successfully!"}, status=201)
    return Response(serializer.errors, status=400)

# ✅ Get All Reference Doctors (GET)
@api_view(['GET'])
def get_reference_doctors(request):
    doctors = ReferenceDoctor.objects.all()
    serializer = ReferenceDoctorSerializer(doctors, many=True)
    return Response(serializer.data, status=200)

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def get_last_uhid(request):
    try:
        # Determine Financial Year prefix (Starting April)
        today = now()
        fy_year = today.year if today.month >= 4 else today.year - 1
        prefix = f"S0{fy_year % 100:02d}"

        counter = get_safe_uhid_counter(prefix)
        latest_uhid = f"{prefix}/{counter.last_sequence:06d}" if counter.last_sequence > 0 else "None"
        return Response({"uhid": latest_uhid}, status=200)
    except Exception as e:
        return Response({"error": str(e)}, status=500)


@api_view(['GET'])
def get_user_permissions(request):
    """
    Fetches specific page permissions for a user.
    Logic:
    1. Fetch 'primaryRole' and 'additionalRoles' from Global.backend_diagnostics_profile
    2. If 'HMS-P' is present in roles, fetch 'allowed_pages' from HMS.UserPageAccess
    3. Return combined list of roles + allowed_pages
    """
    employee_id = request.GET.get('employeeId')
    
    if not employee_id:
        return Response({"error": "Employee ID is required"}, status=400)

    try:
        mongo_host = os.getenv("GLOBAL_DB_HOST")
        client = MongoClient(mongo_host)
        
        # 1. Fetch Roles from Global DB
        global_db = client['Global']
        diag_collection = global_db['backend_diagnostics_profile']

        query_ids = [employee_id, str(employee_id)]
        try:
            query_ids.append(int(employee_id))
        except (ValueError, TypeError):
            pass
        emp_query = {"employeeId": {"$in": query_ids}}

        user_profile = diag_collection.find_one(
            emp_query,
            {"primaryRole": 1, "additionalRoles": 1, "hms_pages": 1, "allowed_pages": 1, "hms_outlets": 1, "page_outlets": 1, "assigned_nursing_stations": 1, "_id": 0}
        )
        
        # 1. Fetch data from user profile
        roles = []
        hms_pages = []
        allowed_pages = None
        hms_outlets = []
        page_outlets = {}
        assigned_nursing_stations = []
        
        if user_profile:
            p_role = user_profile.get("primaryRole")
            a_roles = user_profile.get("additionalRoles", [])
            hms_pages = user_profile.get("hms_pages", [])
            allowed_pages = user_profile.get("allowed_pages")
            hms_outlets = user_profile.get("hms_outlets", [])
            page_outlets = user_profile.get("page_outlets", {})
            assigned_nursing_stations = user_profile.get("assigned_nursing_stations", [])
            
            if p_role:
                roles.append(p_role)
            if isinstance(a_roles, list):
                roles.extend(a_roles)

        # 2. Determine combined permissions
        # Priority: explicit 'allowed_pages' (dict or list) -> fallback to 'roles'
        if allowed_pages is not None:
            combined_permissions = allowed_pages
        else:
            combined_permissions = list(set(roles))
        
        return Response({
            "employeeId": employee_id, 
            "allowed_pages": combined_permissions,
            "roles": list(set(roles)),
            "hms_pages": list(set(hms_pages)) if isinstance(hms_pages, list) else [],
            "hms_outlets": list(set(hms_outlets)) if isinstance(hms_outlets, list) else [],
            "page_outlets": page_outlets if isinstance(page_outlets, dict) else {},
            "assigned_nursing_stations": list(assigned_nursing_stations) if isinstance(assigned_nursing_stations, list) else []
        }, status=200)

    except Exception as e:
        print(f"Error fetching user permissions: {e}")
        return Response({"error": "Internal Server Error: " + str(e)}, status=500)

@api_view(['POST'])
def update_user_permissions(request):
    """
    Updates the list of allowed pages for a specific employee.
    Expects JSON body: { "employeeId": "...", "allowed_pages": ["...", "..."] }
    """
    try:
        employee_id = request.data.get('employeeId')
        allowed_pages = request.data.get('allowed_pages')

        if not employee_id:
            return Response({"error": "Employee ID is required"}, status=400)
        
        if allowed_pages is None or (not isinstance(allowed_pages, list) and not isinstance(allowed_pages, dict)):
            return Response({"error": "allowed_pages must be a list or dictionary"}, status=400)

        mongo_host = os.getenv("GLOBAL_DB_HOST")
        client = MongoClient(mongo_host)
        global_db = client['Global']
        diag_collection = global_db['backend_diagnostics_profile']

        update_fields = {
            "allowed_pages": allowed_pages,
            "lastmodified_date": datetime.now()
        }

        modified_by = request.data.get('modified_by') or request.data.get('lastmodified_by')
        if modified_by:
            update_fields["lastmodified_by"] = str(modified_by)

        hms_pages = request.data.get('hms_pages')
        if isinstance(hms_pages, list):
            update_fields["hms_pages"] = hms_pages

        hms_outlets = request.data.get('hms_outlets')
        if isinstance(hms_outlets, list):
            update_fields["hms_outlets"] = hms_outlets

        page_outlets = request.data.get('page_outlets')
        if isinstance(page_outlets, dict):
            update_fields["page_outlets"] = page_outlets

        assigned_nursing_stations = request.data.get('assigned_nursing_stations')
        if isinstance(assigned_nursing_stations, list):
            update_fields["assigned_nursing_stations"] = assigned_nursing_stations

        query_ids = [employee_id, str(employee_id)]
        try:
            query_ids.append(int(employee_id))
        except (ValueError, TypeError):
            pass
        emp_query = {"employeeId": {"$in": query_ids}}

        # Upsert the permission record into the Global database
        result = diag_collection.update_one(
            emp_query,
            {"$set": update_fields},
            upsert=True
        )

        return Response({
            "message": "Permissions updated successfully",
            "employeeId": employee_id,
            "allowed_pages": allowed_pages
        }, status=200)

    except Exception as e:
        print(f"Error updating user permissions: {e}")
        return Response({"error": str(e)}, status=500)


from rest_framework.decorators import api_view
from rest_framework.response import Response
from pymongo import MongoClient
import os


@api_view(['GET'])
def get_all_employees(request):
    """
    Fetch employees who have ANY role starting with 'HMS'
    (primaryRole or additionalRoles).
    """

    try:
        mongo_host = os.getenv("GLOBAL_DB_HOST")
        client = MongoClient(mongo_host)

        global_db = client['Global']
        diag_collection = global_db['backend_diagnostics_profile']

        # 🔥 Match roles starting with "HMS"
        query = {
            "$or": [
                {"primaryRole": {"$regex": "^HMS"}},
                {"additionalRoles": {"$elemMatch": {"$regex": "^HMS"}}}
            ]
        }

        # Fetch mappings
        dept_collection = global_db['backend_diagnostics_Departments']
        desig_collection = global_db['backend_diagnostics_Designation']
        
        depts = {d.get('department_code'): d.get('department_name') for d in dept_collection.find({}, {"department_code": 1, "department_name": 1, "_id": 0})}
        desigs = {d.get('Designation_code'): d.get('designation') for d in desig_collection.find({}, {"Designation_code": 1, "designation": 1, "_id": 0})}

        employees = list(diag_collection.find(
            query,
            {
                "employeeId": 1,
                "employeeName": 1,
                "designation": 1,
                "department": 1,
                "hms_pages": 1,
                "allowed_pages": 1,
                "_id": 0
            }
        ))

        for emp in employees:
            dept_code = emp.get('department')
            desig_code = emp.get('designation')
            if dept_code and dept_code in depts:
                emp['department'] = depts[dept_code]
            if desig_code and desig_code in desigs:
                emp['designation'] = desigs[desig_code]

        client.close()
        return Response(employees, status=200)

    except Exception as e:
        print(f"Error fetching employees: {e}")
        return Response({"error": str(e)}, status=500)

from .models import Billing
from .serializers import BillingSerializer
from decimal import Decimal

def clean_decimal(value):
    if value is None or value == "":
        return None
    
    if isinstance(value, (int, float, Decimal)):
        return value
        
    # Force to string for cleaning to handle types like Decimal128 or dirty strings
    # This prevents values from unknown types from falling through to the catch-all 0.0
    s_value = str(value)
    
    # Remove smart quotes and commas
    s_value = s_value.replace('“', '').replace('”', '').replace('"', '').replace(',', '')
    
    try:
        return float(s_value)
    except (ValueError, TypeError):
        return 0.0

@api_view(['GET'])
def registration_bills(request):
    try:
        # Get all billing records, ordered by billed_date descending
        bills = Billing.objects.select_related('patient').all().order_by('-billed_date')
        serializer = BillingSerializer(bills, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

@api_view(['PATCH'])
def update_bill_status(request, bill_number):
    employee_id = request.headers.get('auth-user-id', 'system')
    hospital_code = request.headers.get('hospital-code', 'system')

    try:
        bill = Billing.objects.get(bill_number=bill_number)

        # Clean existing fee fields before saving to fix legacy data issues
        bill.registration_fee = clean_decimal(bill.registration_fee)
        bill.consulting_fee = clean_decimal(bill.consulting_fee)
        bill.total_fees = clean_decimal(bill.total_fees)
        


        payment_status = request.data.get('payment_status')

        if payment_status:
            if payment_status not in ['Paid', 'Pending', 'Unpaid', 'Billing', 'Pending']:
                return Response({"error": "Invalid payment status"}, status=status.HTTP_400_BAD_REQUEST)
            bill.payment_status = payment_status
            
            if payment_status in ['Paid', 'Billing']:
                bill.paid_date = timezone.now()
                bill.shiftno = request.data.get('shiftno')
            else:
                bill.paid_date = None

        payment_method = request.data.get('payment_method')
        transaction_id = request.data.get('transaction_id')

        # Allow updating payment details regardless of status, but enforce logic if needed
        if payment_method:
            if str(payment_method).strip().lower() in ['insurance credit', 'pay later']:
                payment_method = 'Credit'
            bill.payment_method = payment_method
        
        if transaction_id:
            bill.transaction_id = transaction_id
            
        # Update audit fields
        bill.lastmodified_by = employee_id
        bill.hospital_code = hospital_code
        bill.save()
        
        serializer = BillingSerializer(bill)
        return Response(serializer.data, status=status.HTTP_200_OK)
    except Billing.DoesNotExist:
        return Response({"error": "Bill not found"}, status=status.HTTP_404_NOT_FOUND)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
def patient_registration_stats(request):
    try:
        from_date_str = request.GET.get('fromDate')
        to_date_str = request.GET.get('toDate')
        doctor_id = request.GET.get('doctorId')

        ist_tz = pytz.timezone("Asia/Kolkata")
        today = timezone.now().astimezone(ist_tz).date()

        if from_date_str:
            from_date = datetime.strptime(from_date_str, '%Y-%m-%d').date()
        else:
            from_date = today

        if to_date_str:
            to_date = datetime.strptime(to_date_str, '%Y-%m-%d').date()
        else:
            to_date = today

        start_dt = ist_tz.localize(datetime.combine(from_date, time.min)).astimezone(pytz.UTC)
        end_dt = ist_tz.localize(datetime.combine(to_date, time.max)).astimezone(pytz.UTC)

        mongo_host = os.getenv("GLOBAL_DB_HOST")
        if not mongo_host:
            return Response({"error": "Database configuration missing"}, status=500)

        client = MongoClient(mongo_host, serverSelectionTimeoutMS=5000)
        hms_db = client['HMS']
        billing_coll = hms_db['hospital_billing']
        patient_coll = hms_db['hospital_patient']

        bill_query = {
            'billed_date': {'$gte': start_dt, '$lte': end_dt},
            'is_active': {'$ne': False},
            'payment_status': {'$ne': 'Cancelled'}
        }
        if doctor_id:
            d_str = str(doctor_id).strip()
            if d_str.isdigit():
                bill_query['doctor_id'] = {'$in': [d_str, int(d_str)]}
            else:
                bill_query['doctor_id'] = d_str

        # Fetch only needed fields from hospital_billing to avoid overhead
        bills = list(billing_coll.find(
            bill_query,
            {'patient_id': 1, 'uhid': 1, 'bill_number': 1}
        ))

        total_visits = len(bills)
        new_visit_count = 0
        existing_visit_count = 0

        # Optimization: A patient is a new_visit if their registration date (created_date) >= start_dt.
        # Instead of querying all patient records (which triggers slow queries for large date ranges),
        # we only fetch newly registered patients (created_date >= start_dt).
        new_patients = list(patient_coll.find(
            {'created_date': {'$gte': start_dt, '$lte': end_dt}},
            {'id': 1, 'uhid': 1}
        ))

        new_patient_ids = set()
        new_uhids = set()
        for p in new_patients:
            if p.get('id') is not None:
                new_patient_ids.add(p['id'])
                new_patient_ids.add(str(p['id']))
            if p.get('uhid'):
                new_uhids.add(str(p['uhid']).strip())

        for b in bills:
            pid = b.get('patient_id')
            uh = str(b.get('uhid') or '').strip()

            is_new = False
            if pid is not None and (pid in new_patient_ids or str(pid) in new_patient_ids):
                is_new = True
            elif uh and uh in new_uhids:
                is_new = True

            if is_new:
                new_visit_count += 1
            else:
                existing_visit_count += 1

        client.close()

        return Response({
            "new_visit": new_visit_count,
            "existing_visit": existing_visit_count,
            "total_visit": total_visits
        })

    except Exception as e:
        print(f"Error in stats: {e}")
        import traceback
        traceback.print_exc()
        return Response({"error": str(e)}, status=500)


def _to_utc_aware(dt):
    """Ensure a naive MongoDB datetime (stored in UTC) or ISO string is UTC-aware."""
    if not dt:
        return None
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt.replace('Z', '+00:00'))
        except Exception:
            return None
    if timezone.is_naive(dt):
        return pytz.UTC.localize(dt)
    return dt


def _format_ist_str(dt, fmt="%d-%m-%Y %I:%M %p"):
    """Convert a MongoDB UTC datetime/string to IST string."""
    aware_dt = _to_utc_aware(dt)
    if not aware_dt:
        return ""
    ist_tz = pytz.timezone("Asia/Kolkata")
    return aware_dt.astimezone(ist_tz).strftime(fmt)


@api_view(['GET'])
@csrf_exempt
@permission_classes([HasRoleAndDataPermission])
def patient_visit_list(request):
    client = None
    try:
        from_date_str = request.GET.get('fromDate')
        to_date_str = request.GET.get('toDate')
        doctor_id = request.GET.get('doctorId')

        ist_tz = pytz.timezone("Asia/Kolkata")
        today = timezone.now().astimezone(ist_tz).date()

        if from_date_str:
            from_date = datetime.strptime(from_date_str, '%Y-%m-%d').date()
        else:
            from_date = today

        if to_date_str:
            to_date = datetime.strptime(to_date_str, '%Y-%m-%d').date()
        else:
            to_date = today

        start_dt = ist_tz.localize(datetime.combine(from_date, time.min)).astimezone(pytz.UTC)
        end_dt = ist_tz.localize(datetime.combine(to_date, time.max)).astimezone(pytz.UTC)

        mongo_host = os.getenv("GLOBAL_DB_HOST")
        if not mongo_host:
            return Response({"error": "Database configuration missing"}, status=500)

        client = MongoClient(mongo_host, serverSelectionTimeoutMS=5000)
        hms_db = client['HMS']
        global_db = client['Global']

        billing_coll = hms_db['hospital_billing']
        patient_coll = hms_db['hospital_patient']
        refund_coll = hms_db['hospital_refund']
        diag_coll = global_db['backend_diagnostics_profile']

        bill_query = {'billed_date': {'$gte': start_dt, '$lte': end_dt}}
        if doctor_id:
            d_str = str(doctor_id).strip()
            if d_str.isdigit():
                bill_query['doctor_id'] = {'$in': [d_str, int(d_str)]}
            else:
                bill_query['doctor_id'] = d_str

        bills = list(billing_coll.find(bill_query).sort('billed_date', -1))

        all_emp_ids = set()
        bill_numbers = []
        patient_ids = []
        uhids = []

        for b in bills:
            pid = b.get('patient_id')
            if pid is not None:
                if isinstance(pid, int):
                    patient_ids.append(pid)
                elif isinstance(pid, str) and pid.isdigit():
                    patient_ids.append(int(pid))
            uh = b.get('uhid')
            if uh:
                uhids.append(str(uh).strip())

            if b.get('bill_number'):
                bill_numbers.append(b['bill_number'])
            if b.get('doctor_id'):
                all_emp_ids.add(str(b['doctor_id']).strip())
            if b.get('created_by'):
                all_emp_ids.add(str(b['created_by']).strip())
            for h in (b.get('edit_history') or []):
                if h.get('user'):
                    all_emp_ids.add(str(h.get('user')).strip())
                changes = h.get('changes', {})
                if 'doctor' in changes and isinstance(changes['doctor'], dict):
                    old_d = changes['doctor'].get('old')
                    new_d = changes['doctor'].get('new')
                    if old_d: all_emp_ids.add(str(old_d).strip())
                    if new_d: all_emp_ids.add(str(new_d).strip())

        # Batch fetch patients in chunks of 100 to maximize index performance
        patient_map = {}
        pids_list = list(set(patient_ids))
        uhs_list = list(set(uhids))

        for i in range(0, len(pids_list), 100):
            chunk = pids_list[i:i+100]
            for p in patient_coll.find({'id': {'$in': chunk}}):
                if p.get('id') is not None:
                    patient_map[p['id']] = p
                    patient_map[str(p['id'])] = p
                if p.get('uhid'):
                    patient_map[str(p['uhid']).strip()] = p

        missing_uhs = [u for u in uhs_list if u not in patient_map]
        for i in range(0, len(missing_uhs), 100):
            chunk = missing_uhs[i:i+100]
            for p in patient_coll.find({'uhid': {'$in': chunk}}):
                if p.get('id') is not None:
                    patient_map[p['id']] = p
                    patient_map[str(p['id'])] = p
                if p.get('uhid'):
                    patient_map[str(p['uhid']).strip()] = p

        # Batch fetch employee names
        emp_map = {}
        if all_emp_ids:
            try:
                for doc in diag_coll.find({"employeeId": {"$in": list(all_emp_ids)}}, {"employeeId": 1, "employeeName": 1}):
                    if doc.get("employeeId") and doc.get("employeeName"):
                        emp_map[str(doc.get("employeeId")).strip()] = doc.get("employeeName")
            except Exception as ex:
                print(f"Error fetching emp map: {ex}")

        # Batch fetch refunds
        refunds_by_bill = {}
        if bill_numbers:
            try:
                for r in refund_coll.find({'bill_no': {'$in': bill_numbers}}):
                    bno = r.get('bill_no')
                    if bno:
                        refunds_by_bill.setdefault(bno, []).append(r)
            except Exception as ref_err:
                print(f"Error batch fetching refunds: {ref_err}")

        data = []
        for bill in bills:
            p = None
            if bill.get('patient_id') is not None:
                p = patient_map.get(bill.get('patient_id')) or patient_map.get(str(bill.get('patient_id')))
            if not p and bill.get('uhid'):
                p = patient_map.get(str(bill.get('uhid')).strip())

            if not p:
                continue

            p_created = _to_utc_aware(p.get('created_date'))

            if p_created and start_dt:
                visit_type = "New" if p_created >= start_dt else "Review"
            else:
                visit_type = "Review"

            full_name = f"{p.get('salutation') or ''} {p.get('firstName') or ''} {p.get('lastName') or ''}".strip()
            doc_id_val = str(bill.get('doctor_id') or '').strip()
            resolved_doc_name = emp_map.get(doc_id_val) or p.get('doctorName') or bill.get('doctor_id')

            address_parts = [
                p.get('permanent_address'),
                p.get('area'),
                p.get('city'),
                p.get('district'),
                p.get('state'),
                p.get('zipcode')
            ]
            full_address = ", ".join([str(val) for val in address_parts if val]).strip()

            refunds = refunds_by_bill.get(bill.get('bill_number'), [])
            refund_data = []
            total_refunded = 0
            for r in refunds:
                amt = r.get('refund_amount', 0)
                if hasattr(amt, 'to_decimal'):
                    amt = amt.to_decimal()
                try:
                    total_refunded += float(amt)
                except Exception:
                    pass

                ref_dt_str = _format_ist_str(r.get('refund_date'))

                refund_data.append({
                    "refund_bill_no": r.get('refund_bill_no'),
                    "amount": str(r.get('refund_amount', 0)),
                    "status": r.get('status'),
                    "reason": r.get('remarks') or '',
                    "date": ref_dt_str
                })

            formatted_history = []
            cancel_reason = ""
            has_cancel_history = False
            for h in (bill.get('edit_history') or []):
                if not isinstance(h, dict):
                    continue
                raw_user = str(h.get('user', '')).strip()
                resolved_user = emp_map.get(raw_user, raw_user)

                changes = h.get('changes', {})
                formatted_changes = {}
                if isinstance(changes, dict):
                    for f_key, f_val in changes.items():
                        if f_key == 'doctor' and isinstance(f_val, dict):
                            old_id = str(f_val.get('old', '')).strip()
                            new_id = str(f_val.get('new', '')).strip()
                            formatted_changes['doctor'] = {
                                'old': emp_map.get(old_id, old_id),
                                'new': emp_map.get(new_id, new_id)
                            }
                        else:
                            formatted_changes[f_key] = f_val

                h_date = h.get('date')
                if isinstance(h_date, (datetime, str)):
                    formatted_h_dt = _format_ist_str(h_date)
                    if formatted_h_dt:
                        h_date = formatted_h_dt

                reason_val = h.get('reason', '') or h.get('cancel_reason', '') or ''
                if not reason_val and isinstance(h.get('changes'), dict):
                    reason_val = h.get('changes', {}).get('refund', {}).get('reason', '')

                if h.get('is_cancelled'):
                    has_cancel_history = True
                    cancel_reason = str(h.get('cancel_reason') or reason_val or cancel_reason).strip()

                formatted_history.append({
                    'date': h_date,
                    'user': resolved_user,
                    'reason': reason_val,
                    'is_cancelled': bool(h.get('is_cancelled', False)),
                    'cancel_reason': h.get('cancel_reason', ''),
                    'cancelled_by': h.get('cancelled_by', ''),
                    'cancelled_date': _format_ist_str(h.get('cancelled_date')) if h.get('cancelled_date') else '',
                    'changes': formatted_changes
                })

            gender_val = str(p.get('gender') or '')
            g_type = p.get('guardian_type')
            if not g_type or (gender_val.upper().startswith('M') and g_type == 'W/o'):
                g_type = 'S/o'
            elif not g_type:
                g_type = 'D/o' if gender_val.upper().startswith('F') else 'S/o'
            g_name = p.get('guardian_name') or p.get('spouse_name') or ''
            perm_addr = p.get('permanent_address') or ''
            area_val = p.get('area') or ''
            city_val = p.get('city') or ''
            dist_val = p.get('district') or ''

            billed_dt_str = _format_ist_str(bill.get('billed_date'))

            is_active_flag = bill.get('is_active', True) is not False
            pay_stat = bill.get('payment_status')
            is_cancelled_flag = (not is_active_flag) or (str(pay_stat or '').lower() == 'cancelled') or has_cancel_history

            data.append({
                "uhid": p.get('uhid'),
                "patientName": full_name,
                "age": p.get('age'),
                "gender": p.get('gender'),
                "mobile": p.get('mobilePhone'),
                "doctor": bill.get('doctor_id'),
                "doctorName": resolved_doc_name,
                "spouseName": p.get('spouse_name') or '',
                "guardianType": g_type,
                "guardianName": g_name,
                "permanentAddress": perm_addr,
                "area": area_val,
                "city": city_val,
                "district": dist_val,
                "address": full_address,
                "visitType": visit_type,
                "billNumber": bill.get('bill_number'),
                "registrationFee": str(bill.get('registration_fee') or 0),
                "consultingFee": str(bill.get('consulting_fee') or 0),
                "billAmount": str(bill.get('total_fees') or 0),
                "paymentStatus": "Cancelled" if is_cancelled_flag else pay_stat,
                "paymentMethod": bill.get('payment_method') or 'Cash',
                "isActive": is_active_flag,
                "isCancelled": is_cancelled_flag,
                "cancelReason": cancel_reason,
                "date": billed_dt_str,
                "created_by": str(bill.get('created_by') or ''),
                "preparedBy": emp_map.get(str(bill.get('created_by') or '').strip()) or str(bill.get('created_by') or 'Staff'),
                "editHistory": formatted_history,
                "refunds": refund_data,
                "totalRefunded": str(total_refunded)
            })

        return Response(data)

    except Exception as e:
        print(f"Error in visit list: {e}")
        return Response({"error": str(e)}, status=500)
    finally:
        if client:
            client.close()



# QR Registration Views
import uuid
from .models import TempPatientRegistration

@api_view(['GET'])
def generate_qr_session(request):
    try:
        session_id = str(uuid.uuid4())
        # We can pre-create the entry or just let the submission create it.
        # Creating it ensures we can track state if needed.
        TempPatientRegistration.objects.create(session_id=session_id, data="{}")
        return Response({"session_id": session_id})
    except Exception as e:
        return Response({"error": str(e)}, status=500)

@api_view(['POST'])
@permission_classes([AllowAny]) # Public endpoint for patient
def submit_qr_registration(request):
    try:
        session_id = request.data.get('session_id')
        form_data = request.data.get('data')
        
        if not form_data:
            return Response({"error": "Missing data"}, status=400)
            
        # If it's a static QR scan or no session_id, always create a NEW record
        if not session_id or session_id == "static":
            session_id = str(uuid.uuid4())
            temp_reg = TempPatientRegistration(session_id=session_id)
        else:
            # Try to update existing session (e.g. if they refreshed or we pre-generated)
            temp_reg = TempPatientRegistration.objects.filter(session_id=session_id).first()
            if not temp_reg:
                temp_reg = TempPatientRegistration(session_id=session_id)
             
        temp_reg.data = json.dumps(form_data)
        temp_reg.is_consumed = False
        temp_reg.save()
        
        return Response({"message": "Submitted successfully"})
    except Exception as e:
        print(f"Error submitting qr reg: {e}")
        return Response({"error": str(e)}, status=500)

@api_view(['GET'])
def check_qr_status(request):
    try:
        session_id = request.GET.get('session_id')
        if not session_id:
             return Response({"error": "Missing session_id"}, status=400)
             
        temp_reg = TempPatientRegistration.objects.filter(session_id=session_id).first()
        
        if not temp_reg:
             return Response({"status": "invalid"}, status=404)
        
        data_str = temp_reg.data
        if data_str == "{}":
             return Response({"status": "waiting"})
             
        return Response({
            "status": "completed",
            "data": json.loads(data_str)
        })
        
    except Exception as e:
        return Response({"error": str(e)}, status=500)

@api_view(['GET'])
@csrf_exempt
@permission_classes([HasRoleAndDataPermission])
def get_pending_qr_registrations(request):
    try:
        status = request.GET.get('status', 'pending')
        
        # Base query - Djongo SQL2Mongo crashes on is_consumed=False, so filter in Python
        records = list(TempPatientRegistration.objects.all().order_by('-created_at')[:200])
        
        # Filter based on status
        if status == 'pending':
            records = [p for p in records if not p.is_consumed]
        elif status == 'consumed':
            records = [p for p in records if p.is_consumed]
            
        results = []
        for p in records:
            try:
                # Handle potential JSON parsing issues
                if isinstance(p.data, str):
                    try:
                        data = json.loads(p.data)
                    except json.JSONDecodeError:
                        data = {}
                else:
                    data = p.data or {}
                
                # Even if data is empty, we show the record to allow debugging
                results.append({
                    "session_id": p.session_id,
                    "name": f"{data.get('firstName', '')} {data.get('lastName', '')}".strip() or data.get('name') or "Unknown",
                    "mobile": data.get('mobilePhone', '') or data.get('mobile', ''),
                    "age_gender": f"{data.get('age', '')}/{data.get('gender', '')}",
                    "timestamp": p.created_at,
                    "full_data": data,
                    "is_consumed": p.is_consumed
                })
            except Exception as e:
                print(f"Error processing temp reg {p.session_id}: {e}")
                continue
        return Response(results)
    except Exception as e:
        return Response({"error": str(e)}, status=500)

@api_view(['POST'])
def consume_qr_registration(request):
    try:
        session_id = request.data.get('session_id')
        if not session_id:
            return Response({"error": "Missing session_id"}, status=400)
            
        temp_reg = TempPatientRegistration.objects.filter(session_id=session_id).first()
        if not temp_reg:
            return Response({"error": "Not found"}, status=404)
            
        temp_reg.is_consumed = True
        temp_reg.save()
        return Response({"message": "Consumed"})
    except Exception as e:
        return Response({"error": str(e)}, status=500)

@api_view(['GET'])
def get_sidebar_mapping(request):
    """
    Fetch sidebar mapping filtered by permissions
    """

    employee_id = request.GET.get('employeeId')

    if employee_id in [None, "", "null", "undefined"]:
        employee_id = None

    try:
        mongo_host = os.getenv("GLOBAL_DB_HOST")
        if not mongo_host:
            return Response({"error": "Database configuration missing"}, status=500)

        client = MongoClient(mongo_host, serverSelectionTimeoutMS=5000)
        db = client['HMS']

        # 🔹 Fetch all mappings
        mapping_collection = db['frontendendpagemapping']
        all_groups = list(
            mapping_collection.find({}, {'_id': 0}).sort('order', 1)
        )

        # 🔹 No employee → return all
        if not employee_id:
            client.close()
            return Response(all_groups, status=200)

        # 🔹 Fetch roles
        global_db = client['Global']
        diag_collection = global_db['backend_diagnostics_profile']

        query_ids = [employee_id, str(employee_id)]
        try:
            query_ids.append(int(employee_id))
        except (ValueError, TypeError):
            pass
        emp_query = {"employeeId": {"$in": query_ids}}

        user_profile = diag_collection.find_one(
            emp_query,
            {"primaryRole": 1, "additionalRoles": 1, "allowed_pages": 1, "hms_pages": 1, "page_outlets": 1, "_id": 0}
        )

        roles = []
        if user_profile:
            if user_profile.get("primaryRole"):
                roles.append(user_profile["primaryRole"])
            roles.extend(user_profile.get("additionalRoles", []))

        hms_pages = set(user_profile.get("hms_pages") or []) if user_profile else set()
        user_page_outlets = user_profile.get("page_outlets", {}) if user_profile else {}

        # 🔹 Extra permissions (optional)
        extra_permissions = []
        if user_profile and "allowed_pages" in user_profile:
            raw_allowed = user_profile.get("allowed_pages")
            if isinstance(raw_allowed, dict):
                extra_permissions = list(raw_allowed.values())
            elif isinstance(raw_allowed, list):
                extra_permissions = raw_allowed

        allowed_actions = extra_permissions if extra_permissions else roles

        # ============================================================
        # 🔥 PERMISSION EXPANSION & FILTERING
        # ============================================================

        all_permissions = set()
        for group in all_groups:
            for page in group.get('pages', []):
                perms = page.get('permissions', [])
                if isinstance(perms, dict):
                    all_permissions.update(perms.values())
                else:
                    all_permissions.update(perms)

        is_super_admin = any(role in ["HMS-ADMIN", "HMS-SUPERADMIN", "SUPERADMIN"] for role in roles)

        expanded_permissions = set()
        if is_super_admin:
            expanded_permissions = all_permissions
        else:
            for action in allowed_actions:
                expanded_permissions.add(action)
                for perm in all_permissions:
                    if perm.startswith(action + "-"):
                        expanded_permissions.add(perm)

        # ============================================================
        # 🔹 FILTER SIDEBAR
        # ============================================================

        filtered_groups = []

        for group in all_groups:
            allowed_pages = []

            for page in group.get('pages', []):
                # 🔹 Outlet Filter (Supports both multi-outlet list and legacy single outlet string)
                raw_outlets = page.get('outlet_codes')
                if isinstance(raw_outlets, list) and len(raw_outlets) > 0:
                    page_outlets = [str(o).strip() for o in raw_outlets if o]
                elif page.get('outlet_code'):
                    page_outlets = [str(page.get('outlet_code')).strip()]
                else:
                    page_outlets = []

                request_outlet = request.headers.get('Outlet-Code')
                
                # If page restricted to specific outlet(s), skip if doesn't match
                if page_outlets and 'GLOBAL' not in page_outlets and request_outlet:
                    if request_outlet not in page_outlets:
                        continue

                p_id = page.get('page_id')

                # 🔹 User-specific per-page outlet permission check
                if not is_super_admin and request_outlet and p_id is not None and isinstance(user_page_outlets, dict):
                    user_allowed_outlets = user_page_outlets.get(str(p_id)) or user_page_outlets.get(p_id)
                    if isinstance(user_allowed_outlets, list) and len(user_allowed_outlets) > 0:
                        if 'GLOBAL' not in user_allowed_outlets and request_outlet not in user_allowed_outlets:
                            continue

                page_perms = page.get('permissions', [])
                
                if isinstance(page_perms, dict):
                    perm_values = set(page_perms.values())
                elif isinstance(page_perms, list):
                    perm_values = set(page_perms)
                else:
                    perm_values = set()

                # Allowed if super admin OR common page (/Dashboard or empty permissions) OR (hms_pages is configured and p_id in hms_pages) OR (no hms_pages and perm_values match expanded_permissions)
                if is_super_admin:
                    allowed_pages.append(page)
                elif page.get('route') == '/Dashboard' or not perm_values:
                    allowed_pages.append(page)
                elif len(hms_pages) > 0:
                    if p_id is not None and p_id in hms_pages:
                        allowed_pages.append(page)
                else:
                    if (perm_values & expanded_permissions) or not perm_values:
                        allowed_pages.append(page)

            if allowed_pages:
                new_group = group.copy()
                new_group['pages'] = allowed_pages
                filtered_groups.append(new_group)

        client.close()
        return Response(filtered_groups, status=200)

    except Exception as e:
        import traceback
        traceback.print_exc()
        return Response({"error": str(e)}, status=500)

@api_view(['POST'])
def update_sidebar_mapping(request):
    """
    Updates the dynamic sidebar mapping structure in MongoDB.
    """
    try:
        updated_mapping = request.data.get('mapping', [])
        if not isinstance(updated_mapping, list):
            return Response({"error": "Invalid data format. Expected a list."}, status=400)
            
        mongo_host = os.getenv("GLOBAL_DB_HOST")
        if not mongo_host:
            return Response({"error": "Database configuration missing"}, status=500)

        client = MongoClient(mongo_host, serverSelectionTimeoutMS=5000)
        db = client['HMS']
        collection = db['frontendendpagemapping']
        
        # Clear existing mappings and insert the new ones
        collection.delete_many({})
        if updated_mapping:
            collection.insert_many(updated_mapping)
            
        client.close()
        return Response({"message": "Sidebar mapping updated successfully."}, status=200)
        
    except Exception as e:
        print(f"Error in update_sidebar_mapping: {e}")
        import traceback
        traceback.print_exc()
        return Response({"error": str(e)}, status=500)

@api_view(['GET'])
def get_all_outlets(request):
    """
    Fetch all available outlets from the HMS database.
    """
    try:
        mongo_host = os.getenv("GLOBAL_DB_HOST")
        if not mongo_host:
            return Response({"error": "Database configuration missing"}, status=500)

        client = MongoClient(mongo_host, serverSelectionTimeoutMS=5000)
        db = client['HMS']
        collection = db['hospital_outlets']
        
        outlets = list(collection.find({}, {'_id': 0}))
        client.close()
        return Response(outlets, status=200)
    except Exception as e:
        return Response({"error": str(e)}, status=500)


@api_view(['GET'])
def get_employee_designation_api(request):
    """Resolve an employee's designation from Global.backend_diagnostics_profile & Global.backend_diagnostics_Designation."""
    try:
        emp_id = (
            request.GET.get("employeeId")
            or request.headers.get("auth-user-id")
            or getattr(request, "user_id", None)
            or ""
        ).strip()
        if not emp_id:
            return Response({"error": "employeeId is required"}, status=400)

        mongo_host = os.getenv("GLOBAL_DB_HOST")
        if not mongo_host:
            return Response({"error": "Database configuration missing"}, status=500)

        client = MongoClient(mongo_host, serverSelectionTimeoutMS=5000)
        gdb = client["Global"]

        prof = gdb["backend_diagnostics_profile"].find_one(
            {"employeeId": emp_id},
            {"_id": 0, "employeeId": 1, "employeeName": 1, "designation": 1},
        )
        designation_code = (prof or {}).get("designation") or ""
        designation_name = ""

        if designation_code:
            desig_doc = gdb["backend_diagnostics_Designation"].find_one(
                {"Designation_code": designation_code},
                {"_id": 0, "designation": 1},
            )
            designation_name = (desig_doc or {}).get("designation") or designation_code

        if not designation_name:
            lb = gdb["employees_leave_balance"].find_one(
                {"$or": [{"employee_id": emp_id}, {"employee_code": emp_id}]},
                {"_id": 0, "designation": 1, "employee_name": 1},
            )
            if lb and lb.get("designation"):
                designation_name = lb.get("designation")

        client.close()
        return Response(
            {
                "employeeId": emp_id,
                "employeeName": (prof or {}).get("employeeName") or "",
                "designation_code": designation_code,
                "designation": designation_name,
            },
            status=200,
        )
    except Exception as e:
        return Response({"error": str(e)}, status=500)
