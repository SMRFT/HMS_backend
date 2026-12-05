import datetime
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework import status
from django.shortcuts import get_object_or_404
from django.utils import timezone
from datetime import datetime, timedelta
from pyauth.auth import HasRoleAndDataPermission

from .models import Complaint
from .serializer import ComplaintSerializer

def populate_reporter_and_assignee_names(data):
    if not data:
        return data
        
    is_list = isinstance(data, list)
    items = data if is_list else [data]
    
    # Extract unique reporter, assignee, and hod_approved_by IDs
    user_ids = set()
    for item in items:
        if item.get('reporter'):
            user_ids.add(item.get('reporter'))
        if item.get('assignee'):
            user_ids.add(item.get('assignee'))
        if item.get('hod_approved_by'):
            user_ids.add(item.get('hod_approved_by'))
        if item.get('admin_approved_by'):
            user_ids.add(item.get('admin_approved_by'))
            
    user_ids = list(user_ids)
    if not user_ids:
        for item in items:
            item['reporter_name'] = item.get('reporter')
            item['assignee_name'] = item.get('assignee')
            item['hod_approved_by_name'] = item.get('hod_approved_by')
            item['admin_approved_by_name'] = item.get('admin_approved_by')
            if not item.get('hod_approval_status'):
                st = str(item.get('status') or 'Pending').strip().lower()
                item['hod_approval_status'] = 'HOD Approved' if st in ('in progress', 'completed') else 'Pending HOD'
            if not item.get('admin_approval_status'):
                st = str(item.get('status') or 'Pending').strip().lower()
                item['admin_approval_status'] = 'Admin Approved' if st in ('in progress', 'completed') else 'Pending Admin'
        return data
        
    try:
        import os
        from pymongo import MongoClient
        mongo_host = os.getenv("GLOBAL_DB_HOST")
        client = MongoClient(mongo_host)
        global_db = client['Global']
        profile_coll = global_db['backend_diagnostics_profile']
        
        profiles = list(profile_coll.find({"employeeId": {"$in": user_ids}}, {"employeeId": 1, "employeeName": 1}))
        profile_map = {p.get('employeeId'): p.get('employeeName') for p in profiles}
        client.close()
    except Exception as e:
        print(f"Error populating reporter/assignee names: {e}")
        profile_map = {}
        
    for item in items:
        rep_id = item.get('reporter')
        item['reporter_name'] = profile_map.get(rep_id, rep_id)
        
        ass_id = item.get('assignee')
        item['assignee_name'] = profile_map.get(ass_id, ass_id)

        hod_id = item.get('hod_approved_by')
        item['hod_approved_by_name'] = profile_map.get(hod_id, hod_id)

        admin_id = item.get('admin_approved_by')
        item['admin_approved_by_name'] = profile_map.get(admin_id, admin_id)

        if not item.get('hod_approval_status'):
            st = str(item.get('status') or 'Pending').strip().lower()
            item['hod_approval_status'] = 'HOD Approved' if st in ('in progress', 'completed') else 'Pending HOD'
        if not item.get('admin_approval_status'):
            st = str(item.get('status') or 'Pending').strip().lower()
            item['admin_approval_status'] = 'Admin Approved' if st in ('in progress', 'completed') else 'Pending Admin'
        
    return data

@api_view(['GET', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def complaint_list_create(request):
    employee_id = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')

    if request.method == 'GET':
        # If employee_id query param is provided, filter by reporter
        reporter_id = request.query_params.get('employee_id')
        if reporter_id:
            complaints = Complaint.objects.filter(reporter=reporter_id).order_by('-reported_date')
        else:
            complaints = Complaint.objects.all().order_by('-reported_date')
            
        serializer = ComplaintSerializer(complaints, many=True)
        return Response(populate_reporter_and_assignee_names(serializer.data))

    elif request.method == 'POST':
        data = request.data.copy()
        
        # Set audit and defaults
        data['created_by'] = employee_id
        data['branch_code'] = branch_code
        data['outlet_code'] = outlet_code
        data['hospital_code'] = hospital_code
        
        if not data.get('reporter'):
            data['reporter'] = employee_id
            
        if not data.get('status'):
            data['status'] = 'Pending'

        if not data.get('hod_approval_status'):
            data['hod_approval_status'] = 'Pending HOD'

        if not data.get('admin_approval_status'):
            data['admin_approval_status'] = 'Pending Admin'
            
        serializer = ComplaintSerializer(data=data)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

@api_view(['GET', 'PATCH', 'DELETE'])
@permission_classes([HasRoleAndDataPermission])
def complaint_detail(request, pk):
    employee_id = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')

    complaint = get_object_or_404(Complaint, pk=pk)

    if request.method == 'GET':
        serializer = ComplaintSerializer(complaint)
        return Response(populate_reporter_and_assignee_names(serializer.data))

    elif request.method == 'PATCH':
        data = request.data.copy()
        data['lastmodified_by'] = employee_id
        data['branch_code'] = branch_code
        data['outlet_code'] = outlet_code
        data['hospital_code'] = hospital_code
        
        # If status is changing to Completed, auto-populate final completion date
        if data.get('status') == 'Completed' and complaint.status != 'Completed' and not data.get('final_completion_date'):
            data['final_completion_date'] = timezone.now().date().strftime('%Y-%m-%d')

        # Handle HOD approval / rejection metadata
        new_hod_status = data.get('hod_approval_status')
        if new_hod_status in ('HOD Approved', 'HOD Rejected'):
            if not data.get('hod_approved_by'):
                data['hod_approved_by'] = employee_id
            if not data.get('hod_approved_date'):
                data['hod_approved_date'] = timezone.now()
            if new_hod_status == 'HOD Rejected' and not data.get('status'):
                data['status'] = 'Rejected'

        # Handle Admin approval / rejection metadata
        new_admin_status = data.get('admin_approval_status')
        if new_admin_status in ('Admin Approved', 'Admin Rejected'):
            if not data.get('admin_approved_by'):
                data['admin_approved_by'] = employee_id
            if not data.get('admin_approved_date'):
                data['admin_approved_date'] = timezone.now()
            if new_admin_status == 'Admin Rejected' and not data.get('status'):
                data['status'] = 'Rejected'

        # Gate Administration & Actions edits until Admin Approved (unless approving/rejecting now or legacy active/completed)
        admin_action_fields = {'status', 'priority', 'severity', 'assignee', 'due_date', 'rca'}
        is_editing_admin_actions = any(k in request.data for k in admin_action_fields)
        is_hod_only_update = new_hod_status in ('HOD Approved', 'HOD Rejected')
        if is_editing_admin_actions and not is_hod_only_update and new_admin_status not in ('Admin Approved', 'Admin Rejected'):
            current_admin_status = (getattr(complaint, 'admin_approval_status', None) or '').strip().lower()
            current_ticket_status = (complaint.status or '').strip().lower()
            if current_admin_status != 'admin approved' and current_ticket_status not in ('in progress', 'completed'):
                return Response(
                    {"error": "Admin approval is required before working on Administration & Actions."},
                    status=status.HTTP_400_BAD_REQUEST
                )

        serializer = ComplaintSerializer(complaint, data=data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    elif request.method == 'DELETE':
        complaint.delete()
        return Response({"message": "Complaint deleted successfully"}, status=status.HTTP_204_NO_CONTENT)

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def complaints_admin_list(request):
    from_date = request.query_params.get('from_date')
    to_date = request.query_params.get('to_date')

    # Defaults to last 15 days
    if not from_date:
        from_date = (timezone.now() - timedelta(days=15)).strftime('%Y-%m-%d')
    if not to_date:
        to_date = timezone.now().strftime('%Y-%m-%d')

    try:
        from_dt = datetime.strptime(from_date, '%Y-%m-%d').date()
        to_dt = datetime.strptime(to_date, '%Y-%m-%d').date()
    except ValueError:
        return Response({"error": "Invalid date format. Use YYYY-MM-DD."}, status=status.HTTP_400_BAD_REQUEST)

    # Fetch all complaints to filter in Python memory, avoiding Djongo translation anomalies
    all_complaints = Complaint.objects.all().order_by('-reported_date')
    
    pending_list = []
    awaiting_hod_list = []
    completed_list = []
    
    for c in all_complaints:
        c_status = (c.status or "Pending").strip().lower()
        hod_status = (getattr(c, 'hod_approval_status', None) or ("HOD Approved" if c_status in ("in progress", "completed") else "Pending HOD")).strip().lower()
        if c_status in ('completed', 'rejected'):
            rep_date = c.reported_date.date() if hasattr(c.reported_date, 'date') else c.reported_date
            if from_dt <= rep_date <= to_dt:
                completed_list.append(c)
        elif hod_status == 'hod approved':
            pending_list.append(c)
        else:
            awaiting_hod_list.append(c)

    pending_serializer = ComplaintSerializer(pending_list, many=True)
    awaiting_hod_serializer = ComplaintSerializer(awaiting_hod_list, many=True)
    completed_serializer = ComplaintSerializer(completed_list, many=True)

    return Response({
        "pending": populate_reporter_and_assignee_names(pending_serializer.data),
        "awaiting_hod": populate_reporter_and_assignee_names(awaiting_hod_serializer.data),
        "completed": populate_reporter_and_assignee_names(completed_serializer.data),
        "from_date": from_date,
        "to_date": to_date
    })

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def complaints_departments(request):
    try:
        import os
        from pymongo import MongoClient
        mongo_host = os.getenv("GLOBAL_DB_HOST")
        client = MongoClient(mongo_host)
        global_db = client['Global']
        dept_collection = global_db['backend_diagnostics_Departments']
        
        depts = list(dept_collection.find({}, {"department_code": 1, "department_name": 1, "_id": 0}))
        client.close()
        return Response(depts, status=200)
    except Exception as e:
        return Response({"error": str(e)}, status=500)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def complaints_hod_list(request):
    """
    Returns complaints filtered by the logged-in HOD's assigned departments
    (configured in Employee Master -> Complaint HOD Approval).
    """
    import os
    from pymongo import MongoClient

    from_date = request.query_params.get('from_date')
    to_date = request.query_params.get('to_date')
    employee_id = (
        request.query_params.get('employee_id')
        or request.headers.get('auth-user-id')
        or request.data.get('auth-user-id')
        or ''
    ).strip()

    if not from_date:
        from_date = (timezone.now() - timedelta(days=15)).strftime('%Y-%m-%d')
    if not to_date:
        to_date = timezone.now().strftime('%Y-%m-%d')

    try:
        from_dt = datetime.strptime(from_date, '%Y-%m-%d').date()
        to_dt = datetime.strptime(to_date, '%Y-%m-%d').date()
    except ValueError:
        return Response({"error": "Invalid date format. Use YYYY-MM-DD."}, status=status.HTTP_400_BAD_REQUEST)

    assigned_codes = []
    allowed_tokens = set()
    is_super_admin = employee_id.upper() == 'HMS'
    try:
        client = MongoClient(os.getenv("GLOBAL_DB_HOST"))
        hms_db = client['HMS']
        global_db = client['Global']

        if employee_id:
            assign_doc = hms_db['hospital_complaint_hod_department_approval'].find_one(
                {"employeeId": employee_id, "is_active": {"$ne": False}},
                {"departments": 1, "_id": 0}
            )
            if assign_doc and isinstance(assign_doc.get('departments'), list):
                assigned_codes = [str(d).strip() for d in assign_doc['departments'] if str(d).strip()]

            if not is_super_admin:
                emp_doc = global_db['backend_diagnostics_EmployeeProfile'].find_one(
                    {"employeeId": employee_id},
                    {"primaryRole": 1, "additionalRoles": 1, "_id": 0}
                )
                if emp_doc:
                    roles = [emp_doc.get('primaryRole')] + (emp_doc.get('additionalRoles') or [])
                    if 'HMS-R-SA' in roles:
                        is_super_admin = True

        dept_docs = list(global_db['backend_diagnostics_Departments'].find(
            {}, {"department_code": 1, "department_name": 1, "_id": 0}
        ))
        code_to_name = {str(d.get('department_code') or '').strip().upper(): str(d.get('department_name') or '').strip() for d in dept_docs}
        name_to_code = {str(d.get('department_name') or '').strip().upper(): str(d.get('department_code') or '').strip() for d in dept_docs}

        for tok in assigned_codes:
            t_up = tok.upper()
            allowed_tokens.add(t_up)
            if t_up in code_to_name and code_to_name[t_up]:
                allowed_tokens.add(code_to_name[t_up].upper())
            if t_up in name_to_code and name_to_code[t_up]:
                allowed_tokens.add(name_to_code[t_up].upper())

        client.close()
    except Exception as e:
        print(f"Error loading HOD department assignments: {e}")

    has_all_departments = is_super_admin and not assigned_codes

    all_complaints = Complaint.objects.all().order_by('-reported_date')
    pending_list = []
    approved_list = []
    rejected_list = []

    for c in all_complaints:
        c_dept = str(c.department or '').strip().upper()
        if not has_all_departments and (not allowed_tokens or c_dept not in allowed_tokens):
            continue

        c_status = (c.status or "Pending").strip().lower()
        hod_status = (getattr(c, 'hod_approval_status', None) or ("HOD Approved" if c_status in ("in progress", "completed") else "Pending HOD")).strip().lower()
        rep_date = c.reported_date.date() if hasattr(c.reported_date, 'date') else c.reported_date

        if hod_status == 'hod approved':
            if from_dt <= rep_date <= to_dt:
                approved_list.append(c)
        elif hod_status == 'hod rejected' or c_status == 'rejected':
            if from_dt <= rep_date <= to_dt:
                rejected_list.append(c)
        else:
            pending_list.append(c)

    return Response({
        "pending": populate_reporter_and_assignee_names(ComplaintSerializer(pending_list, many=True).data),
        "approved": populate_reporter_and_assignee_names(ComplaintSerializer(approved_list, many=True).data),
        "rejected": populate_reporter_and_assignee_names(ComplaintSerializer(rejected_list, many=True).data),
        "assigned_departments": ["ALL"] if has_all_departments else assigned_codes,
        "is_all_departments": has_all_departments,
        "from_date": from_date,
        "to_date": to_date,
    })


@api_view(['GET', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def complaint_hod_department_approval_list(request):
    import os
    from pymongo import MongoClient
    client = MongoClient(os.getenv("GLOBAL_DB_HOST"))
    try:
        hms_db = client['HMS']
        coll = hms_db['hospital_complaint_hod_department_approval']
        if request.method == 'GET':
            docs = list(coll.find({"is_active": {"$ne": False}}, {"_id": 0}))
            return Response({"success": True, "data": docs})

        emp_id = str(request.data.get('employeeId') or '').strip()
        depts = request.data.get('departments') or []
        if not emp_id:
            return Response({"success": False, "error": "employeeId is required"}, status=400)
        auth_user = request.data.get('auth-user-id') or request.headers.get('auth-user-id') or 'system'
        now_dt = timezone.now()
        coll.update_one(
            {"employeeId": emp_id},
            {
                "$set": {
                    "employeeId": emp_id,
                    "departments": list(depts),
                    "is_active": True,
                    "lastmodified_by": auth_user,
                    "lastmodified_date": now_dt,
                },
                "$setOnInsert": {
                    "created_by": auth_user,
                    "created_date": now_dt,
                }
            },
            upsert=True
        )
        return Response({"success": True, "employeeId": emp_id, "departments": list(depts)})
    finally:
        client.close()


@api_view(['GET', 'PATCH', 'DELETE'])
@permission_classes([HasRoleAndDataPermission])
def complaint_hod_department_approval_detail(request, employee_id):
    import os
    from pymongo import MongoClient
    client = MongoClient(os.getenv("GLOBAL_DB_HOST"))
    try:
        hms_db = client['HMS']
        coll = hms_db['hospital_complaint_hod_department_approval']
        if request.method == 'GET':
            doc = coll.find_one({"employeeId": str(employee_id), "is_active": {"$ne": False}}, {"_id": 0})
            return Response(doc or {"employeeId": str(employee_id), "departments": []})
        elif request.method == 'PATCH':
            depts = request.data.get('departments') or []
            auth_user = request.data.get('auth-user-id') or request.headers.get('auth-user-id') or 'system'
            now_dt = timezone.now()
            coll.update_one(
                {"employeeId": str(employee_id)},
                {
                    "$set": {
                        "employeeId": str(employee_id),
                        "departments": list(depts),
                        "is_active": True,
                        "lastmodified_by": auth_user,
                        "lastmodified_date": now_dt,
                    },
                    "$setOnInsert": {
                        "created_by": auth_user,
                        "created_date": now_dt,
                    }
                },
                upsert=True
            )
            return Response({"success": True, "employeeId": str(employee_id), "departments": list(depts)})
        elif request.method == 'DELETE':
            coll.delete_one({"employeeId": str(employee_id)})
            return Response({"success": True})
    finally:
        client.close()
