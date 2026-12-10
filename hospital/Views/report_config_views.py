import json
import re
from datetime import datetime
from bson import ObjectId
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework import status
from django.utils import timezone
from pymongo.errors import NotPrimaryError
from hospital.Views.dbcollection import hms_db
from hospital.Views.report_defaults import seed_default_report_masters


def _now():
    return datetime.utcnow()


def serialize_doc(doc):
    if not doc:
        return None
    d = dict(doc)
    if '_id' in d:
        d['_id'] = str(d['_id'])
    # Normalize aliases
    group_name = d.get('group') or d.get('report_title') or ''
    group_id = d.get('group_id')
    if group_id is None:
        group_id = d.get('report_id')

    d['group'] = group_name
    d['group_id'] = group_id
    d['report_title'] = group_name
    d['report_id'] = str(group_id) if group_id is not None else ''

    # Ensure pages array
    pages = d.get('pages')
    if pages is None:
        raw_reports = d.get('reports')
        if isinstance(raw_reports, dict):
            pages = []
            for idx, (route, meta) in enumerate(raw_reports.items(), 1):
                if isinstance(meta, dict):
                    pages.append({
                        "name": meta.get('title') or route,
                        "route": route,
                        "description": meta.get('description', ''),
                        "icon": meta.get('icon', 'FileText'),
                        "permissions": {meta.get('title', route): meta.get('permission', '')},
                        "page_id": meta.get('page_id', idx)
                    })
                else:
                    pages.append({
                        "name": str(meta),
                        "route": route,
                        "description": "",
                        "icon": "FileText",
                        "permissions": {},
                        "page_id": idx
                    })
        else:
            pages = []
    
    # Ensure StoresDateGrnReport and DrugDateGrnReport are included
    if str(group_name).strip().lower() in ['stores report', 'stores'] or str(group_id).strip() == '1':
        if not any(p.get('route') == '/StoresDateGrnReport' for p in pages):
            stores_date_card = {
                'page_id': 21,
                'name': 'Date-Based GRN Report',
                'route': '/StoresDateGrnReport',
                'icon': 'CalendarDays',
                'description': 'Chronological Goods Received Note (GRN) report categorized by Date with active suppliers, gross purchases, returns, and net purchases.',
                'permissions': {'Date-Based GRN Report': 'HMS-P-SGRN'}
            }
            s_idx = next((i for i, p in enumerate(pages) if p.get('route') == '/StoresSupplierGrnReport'), -1)
            if s_idx != -1:
                pages.insert(s_idx + 1, stores_date_card)
            else:
                pages.append(stores_date_card)

    elif str(group_name).strip().lower() in ['drug purchase reports', 'drug purchase report'] or str(group_id).strip() == '6':
        if not any(p.get('route') == '/DrugDateGrnReport' for p in pages):
            drug_date_card = {
                'page_id': 615,
                'name': 'Date-Based GRN Report (ALL (IP PHARMACY, OP PHARMACY, DRUG PURCHASE))',
                'route': '/DrugDateGrnReport',
                'icon': 'CalendarDays',
                'description': 'Goods Received Note (GRN) report categorized by Date with day of week, supplier count, gross purchases, returns, and net purchases from hospital_grn and hospital_vendor.',
                'permissions': {'Date-Based GRN Report (ALL (IP PHARMACY, OP PHARMACY, DRUG PURCHASE))': 'HMS-P-DPRD'}
            }
            d_idx = next((i for i, p in enumerate(pages) if p.get('route') == '/DrugSupplierGrnReport'), -1)
            if d_idx != -1:
                pages.insert(d_idx + 1, drug_date_card)
            else:
                pages.append(drug_date_card)
        if not any(p.get('route') == '/DrugStockAndSaleReport' for p in pages):
            pages.append({
                'page_id': 616,
                'name': 'Stock and Sale Report',
                'route': '/DrugStockAndSaleReport',
                'icon': 'Layers',
                'description': 'Product-wise Opening, Purchase, S.Return, Dept.Receipts, Sales, Purch.Ret, Dept Iss, Cl. Stock, and Pur.Value across IP, OP & Drug Purchase.',
                'permissions': {'Stock and Sale Report': 'HMS-P-DPRD'}
            })

    elif str(group_name).strip().lower() in ['insurance reports', 'insurance report'] or str(group_id).strip() == '5':
        if not any(p.get('route') == '/InsuranceDischargeBillsSummaryReport' for p in pages):
            pages.append({
                'page_id': 534,
                'name': 'Insurance Discharge Patient Bills Summary',
                'route': '/InsuranceDischargeBillsSummaryReport',
                'icon': 'ClipboardList',
                'description': 'Date-grouped insurance inpatient discharge bills summary with admission & discharge dates, advance adjustments, and cash/credit settlements.',
                'permissions': {'Insurance Discharge Patient Bills Summary': 'HMS-RPT-INSURANCE'}
            })

    elif str(group_name).strip().lower() in ['front office reports', 'front office'] or str(group_id).strip() == '4':
        fo_extra_pages = [
            {
                'page_id': 411,
                'name': 'Daily Investigation Count',
                'route': '/DailyInvestigationCount',
                'icon': 'Activity',
                'description': 'Date-wise Lab, Radiology & Diagnostics test counts with Cash & Credit totals.',
                'permissions': {'Daily Investigation Count': 'HMS-RPT-DAILY-INVESTIGATION'}
            },
            {
                'page_id': 412,
                'name': 'Cash & Credit Records',
                'route': '/CashAndCreditRecords',
                'icon': 'Wallet',
                'description': 'Bill-wise Cash vs. Credit (Card, UPI, Insurance) records across OP, Investigations & Pharmacy.',
                'permissions': {'Cash & Credit Records': 'HMS-RPT-CASH-CREDIT-RECORDS'}
            },
            {
                'page_id': 413,
                'name': 'OP Pharmacy Bills',
                'route': '/OPPharmacyBills',
                'icon': 'Pill',
                'description': 'Complete OP Pharmacy billing register with payment mode, discount, GST & net sales.',
                'permissions': {'OP Pharmacy Bills': 'HMS-RPT-OP-PHARMACY-BILLS'}
            },
        ]
        existing_routes = {p.get('route') for p in pages}
        for ep in fo_extra_pages:
            if ep['route'] not in existing_routes:
                pages.append(ep)

    elif str(group_name).strip().lower() in ['master accounts', 'master accounts reports'] or str(group_id).strip() == '7':
        if not any(p.get('route') == '/MasterDoctorRevenueReport' for p in pages):
            doc_rev_card = {
                'page_id': 736,
                'name': 'Doctor Revenue Report',
                'description': 'Date-wise detailed bills analysis grouped by Doctor and Bill Type with purchase value deduction and payment mode/company.',
                'icon': 'Stethoscope',
                'route': '/MasterDoctorRevenueReport',
                'permissions': {'Doctor Revenue Report': 'HMS-MACC-DOC-REV-RPT'}
            }
            bt_idx = next((i for i, p in enumerate(pages) if p.get('route') == '/MasterBillTypeWiseReport'), -1)
            if bt_idx != -1:
                pages.insert(bt_idx + 1, doc_rev_card)
            else:
                pages.append(doc_rev_card)
        if not any(p.get('route') == '/MasterDoctorWiseIPCollection' for p in pages):
            pages.append({
                'page_id': 738,
                'name': 'Doctor Wise IP Collection',
                'description': 'Doctor-wise IP discharge collection grouped by Particular Head with Bill Date, Bill/IP/OP Numbers, Amount, and Cash Bill flag.',
                'icon': 'Stethoscope',
                'route': '/MasterDoctorWiseIPCollection',
                'permissions': {'Doctor Wise IP Collection': 'HMS-MACC-DOC-IP-COL'}
            })
        if not any(p.get('route') == '/MasterDoctorWiseOPCollection' for p in pages):
            pages.append({
                'page_id': 739,
                'name': 'Doctor Wise OP Collection',
                'description': 'Doctor-wise OP registration and consultation detailed report with patient demographics, Reg/Cons fees, and Company.',
                'icon': 'Stethoscope',
                'route': '/MasterDoctorWiseOPCollection',
                'permissions': {'Doctor Wise OP Collection': 'HMS-MACC-DOC-OP-COL'}
            })
        if not any(p.get('route') == '/MasterAllConsolidatedBillReport' for p in pages):
            cons_card = {
                'page_id': 737,
                'name': 'All Consolidated Bill Report',
                'description': 'Unified register of all bills across Paid, Pending, Cancel, Return, and Refund statuses.',
                'icon': 'FileSpreadsheet',
                'route': '/MasterAllConsolidatedBillReport',
                'permissions': {'All Consolidated Bill Report': 'HMS-MACC-ALL-BILLS-RPT'}
            }
            bw_idx = next((i for i, p in enumerate(pages) if p.get('route') == '/MasterBillWiseReport'), -1)
            if bw_idx != -1:
                pages.insert(bw_idx + 1, cons_card)
            else:
                pages.append(cons_card)
        if not any(p.get('route') == '/InsuranceDischargeBillsSummaryReport' for p in pages):
            ins_dis_card = {
                'page_id': 740,
                'name': 'Insurance Discharge Patient Bills Summary',
                'description': 'Insurance inpatient discharge bills summary with admission & discharge dates, advance adjustments, cash, card, and credit settlements.',
                'icon': 'ShieldCheck',
                'route': '/InsuranceDischargeBillsSummaryReport',
                'permissions': {'Insurance Discharge Patient Bills Summary': 'HMS-MACC-INS-DISCHARGE-BILLS-RPT'}
            }
            db_idx = next((i for i, p in enumerate(pages) if p.get('route') == '/MasterDischargeBillsReport'), -1)
            if db_idx != -1:
                pages.insert(db_idx + 1, ins_dis_card)
            else:
                pages.append(ins_dis_card)

    d['pages'] = pages

    # Normalize dates
    for k in ['created_date', 'lastmodified_date']:
        if isinstance(d.get(k), datetime):
            d[k] = d[k].isoformat()
    return d


@api_view(['GET', 'POST'])
@permission_classes([AllowAny])
def report_master_list_create(request):
    """
    GET: List all ReportMaster documents from MongoDB (hospital_reportmaster).
         Optional query params:
         - ?group=Stores (matches group/report_title)
         - ?group_id=1
    POST: Create or update a ReportMaster group and its pages array.
    """
    collection = hms_db['hospital_reportmaster']

    if request.method == 'GET':
        if str(request.GET.get('seed', '')).lower() in ['true', '1'] or collection.count_documents({}) == 0:
            seed_default_report_masters(force=(str(request.GET.get('seed', '')).lower() in ['true', '1']))

        query = {}
        group_filter = request.GET.get('group') or request.GET.get('report_title')
        if group_filter:
            regex_pat = re.compile(f".*{re.escape(group_filter.strip())}.*", re.IGNORECASE)
            query['$or'] = [
                {'group': {'$regex': regex_pat}},
                {'report_title': {'$regex': regex_pat}}
            ]

        gid_filter = request.GET.get('group_id') or request.GET.get('report_id')
        if gid_filter:
            try:
                numeric_gid = int(gid_filter)
                query['$or'] = [{'group_id': numeric_gid}, {'group_id': str(numeric_gid)}, {'report_id': str(gid_filter)}]
            except ValueError:
                query['$or'] = [{'group_id': gid_filter}, {'report_id': str(gid_filter)}]

        cursor = collection.find(query).sort('order', 1)
        data = [serialize_doc(doc) for doc in cursor]

        # Best-effort attempt to persist any missing default pages to MongoDB if writable
        for item in data:
            if item.get('group') in ['Stores Report', 'Drug Purchase Reports'] and item.get('_id'):
                try:
                    collection.update_one({'_id': ObjectId(item['_id'])}, {'$set': {'pages': item.get('pages', [])}})
                except Exception:
                    pass

        return Response({"success": True, "count": len(data), "data": data}, status=status.HTTP_200_OK)

    elif request.method == 'POST':
        payload = request.data or {}
        group_name = str(payload.get('group') or payload.get('report_title') or '').strip()
        if not group_name:
            return Response({"success": False, "message": "group or report_title is required"}, status=status.HTTP_400_BAD_REQUEST)

        group_id = payload.get('group_id')
        if group_id is None or str(group_id).strip() == '':
            group_id = payload.get('report_id')

        if group_id is None or str(group_id).strip() == '':
            # Autoincrement highest group_id
            existing = list(collection.find({}, {'group_id': 1}))
            max_id = 0
            for e in existing:
                try:
                    max_id = max(max_id, int(e.get('group_id', 0)))
                except (ValueError, TypeError):
                    pass
            group_id = max_id + 1
        else:
            try:
                group_id = int(group_id)
            except ValueError:
                group_id = str(group_id).strip()

        order = payload.get('order', 1)
        try:
            order = int(order)
        except (ValueError, TypeError):
            order = 1

        pages = payload.get('pages')
        if pages is None:
            raw_reports = payload.get('reports')
            if isinstance(raw_reports, dict):
                pages = []
                for idx, (route, meta) in enumerate(raw_reports.items(), 1):
                    if isinstance(meta, dict):
                        pages.append({
                            "name": meta.get('title') or meta.get('name') or route,
                            "route": route,
                            "description": meta.get('description', ''),
                            "icon": meta.get('icon', 'FileText'),
                            "permissions": meta.get('permissions') or {meta.get('title', route): meta.get('permission', '')},
                            "page_id": meta.get('page_id', idx)
                        })
                    else:
                        pages.append({
                            "name": str(meta),
                            "route": route,
                            "description": "",
                            "icon": "FileText",
                            "permissions": {},
                            "page_id": idx
                        })
            elif isinstance(raw_reports, str):
                try:
                    parsed = json.loads(raw_reports)
                    if isinstance(parsed, list):
                        pages = parsed
                    elif isinstance(parsed, dict):
                        pages = [{"name": str(v), "route": k, "page_id": i+1} for i, (k, v) in enumerate(parsed.items())]
                except Exception:
                    pages = []
            else:
                pages = []

        current_user = request.headers.get('auth-user-id') or payload.get('created_by') or 'system'
        now = _now()

        update_filter = {
            '$or': [
                {'group_id': group_id},
                {'group_id': str(group_id)},
                {'report_id': str(group_id)},
                {'group': group_name}
            ]
        }

        doc = {
            'group': group_name,
            'group_id': group_id,
            'order': order,
            'pages': pages,
            'is_active': payload.get('is_active', True),
            'lastmodified_by': current_user,
            'lastmodified_date': now
        }

        existing_doc = collection.find_one(update_filter)
        try:
            if existing_doc:
                collection.update_one({'_id': existing_doc['_id']}, {'$set': doc})
                doc['_id'] = existing_doc['_id']
            else:
                doc['created_by'] = current_user
                doc['created_date'] = now
                ins = collection.insert_one(doc)
                doc['_id'] = ins.inserted_id
        except NotPrimaryError:
            doc['_id'] = existing_doc['_id'] if existing_doc else str(ObjectId())
            return Response({
                "success": True,
                "read_only": True,
                "message": "Connected to read-only database replica. Report master staged for UI session.",
                "data": serialize_doc(doc)
            }, status=status.HTTP_200_OK)

        return Response({
            "success": True,
            "message": "Report master saved successfully",
            "data": serialize_doc(doc)
        }, status=status.HTTP_200_OK)


@api_view(['GET', 'PUT', 'DELETE'])
@permission_classes([AllowAny])
def report_master_detail(request, report_id):
    """
    GET, PUT, DELETE a specific ReportMaster group by group_id or group name.
    """
    collection = hms_db['hospital_reportmaster']
    target = str(report_id).strip()

    or_conditions = [{'group': target}, {'report_id': target}]
    try:
        or_conditions.append({'group_id': int(target)})
    except ValueError:
        pass
    or_conditions.append({'group_id': target})

    doc = collection.find_one({'$or': or_conditions})
    if not doc:
        return Response({"success": False, "message": "Report master not found"}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        return Response({"success": True, "data": serialize_doc(doc)}, status=status.HTTP_200_OK)

    elif request.method == 'PUT':
        payload = request.data or {}
        updates = {
            'lastmodified_by': request.headers.get('auth-user-id') or 'system',
            'lastmodified_date': _now()
        }

        if 'group' in payload or 'report_title' in payload:
            updates['group'] = payload.get('group') or payload.get('report_title')
        if 'order' in payload:
            try:
                updates['order'] = int(payload['order'])
            except (ValueError, TypeError):
                pass
        if 'pages' in payload and isinstance(payload['pages'], list):
            updates['pages'] = payload['pages']
        if 'is_active' in payload:
            updates['is_active'] = bool(payload['is_active'])

        try:
            collection.update_one({'_id': doc['_id']}, {'$set': updates})
            updated_doc = collection.find_one({'_id': doc['_id']}) or {**doc, **updates}
        except NotPrimaryError:
            updated_doc = {**doc, **updates}

        return Response({
            "success": True,
            "message": "Report master updated successfully",
            "data": serialize_doc(updated_doc)
        }, status=status.HTTP_200_OK)

    elif request.method == 'DELETE':
        # Soft delete or deactivate
        collection.update_one({'_id': doc['_id']}, {
            '$set': {
                'is_active': False,
                'lastmodified_by': request.headers.get('auth-user-id') or 'system',
                'lastmodified_date': _now()
            }
        })
        return Response({"success": True, "message": "Report master deactivated"}, status=status.HTTP_200_OK)


@api_view(['GET', 'POST'])
@permission_classes([AllowAny])
def report_configuration_master_view(request):
    """
    GET: Retrieve report configuration for a specific employee (?employeeId=...).
    POST: Save or update report configuration for an employee in format:
          {
            "employeeid": "EMP123",
            "report_permissions": { "route/page": "pageid" },
            "reports": { "group_id": "group_name" }
          }
    """
    collection = hms_db['hospital_reportconfigurationmaster']

    if request.method == 'GET':
        employee_id = request.GET.get('employeeId') or request.GET.get('employee_id') or request.GET.get('employeeid')
        if not employee_id:
            return Response({"success": False, "message": "employeeId is required"}, status=status.HTTP_400_BAD_REQUEST)

        emp_str = str(employee_id).strip()
        doc = collection.find_one({
            '$or': [
                {'employeeid': emp_str},
                {'employee_id': emp_str}
            ]
        })

        if not doc:
            return Response({
                "success": True,
                "data": {
                    "employeeid": emp_str,
                    "employee_id": emp_str,
                    "report_permissions": {},
                    "reports": {},
                    "is_configured": False
                }
            }, status=status.HTTP_200_OK)

        d = dict(doc)
        d['_id'] = str(d.get('_id'))
        d['employeeid'] = d.get('employeeid') or d.get('employee_id') or emp_str
        d['employee_id'] = d['employeeid']
        d['is_configured'] = True

        for k in ['created_date', 'lastmodified_date']:
            if isinstance(d.get(k), datetime):
                d[k] = d[k].isoformat()

        return Response({"success": True, "data": d}, status=status.HTTP_200_OK)

    elif request.method == 'POST':
        payload = request.data or {}
        employee_id = payload.get('employeeid') or payload.get('employee_id') or payload.get('employeeId')
        if not employee_id:
            return Response({"success": False, "message": "employeeid is required"}, status=status.HTTP_400_BAD_REQUEST)

        emp_str = str(employee_id).strip()
        report_permissions = payload.get('report_permissions') or {}
        reports = payload.get('reports') or {}

        if isinstance(report_permissions, str):
            try:
                report_permissions = json.loads(report_permissions)
            except Exception:
                report_permissions = {}

        if isinstance(reports, str):
            try:
                reports = json.loads(reports)
            except Exception:
                reports = {}

        current_user = request.headers.get('auth-user-id') or payload.get('created_by') or 'system'
        now = _now()

        filter_q = {
            '$or': [
                {'employeeid': emp_str},
                {'employee_id': emp_str}
            ]
        }

        existing = collection.find_one(filter_q)
        update_data = {
            'employeeid': emp_str,
            'employee_id': emp_str,
            'report_permissions': report_permissions,
            'reports': reports,
            'is_active': True,
            'lastmodified_by': current_user,
            'lastmodified_date': now
        }

        try:
            if existing:
                collection.update_one({'_id': existing['_id']}, {'$set': update_data})
                update_data['_id'] = str(existing['_id'])
            else:
                update_data['created_by'] = current_user
                update_data['created_date'] = now
                ins = collection.insert_one(update_data)
                update_data['_id'] = str(ins.inserted_id)
        except NotPrimaryError:
            update_data['_id'] = str(existing['_id']) if existing else str(ObjectId())
            return Response({
                "success": True,
                "read_only": True,
                "message": "Connected to read-only database replica. Report configuration staged for UI session.",
                "data": update_data
            }, status=status.HTTP_200_OK)

        for k in ['created_date', 'lastmodified_date']:
            if isinstance(update_data.get(k), datetime):
                update_data[k] = update_data[k].isoformat()

        return Response({
            "success": True,
            "message": "Report configuration saved successfully",
            "data": update_data
        }, status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([AllowAny])
def report_configuration_copy_view(request):
    """
    Copy or transfer report configuration from a source employee to target employees.
    Payload:
    {
        "source_employee_id": "EMP001",
        "target_employee_ids": ["EMP002", "EMP003"],
        "is_transfer": false
    }
    """
    collection = hms_db['hospital_reportconfigurationmaster']
    payload = request.data or {}

    source_emp = str(payload.get('source_employee_id') or payload.get('source_employeeid') or '').strip()
    target_emps = payload.get('target_employee_ids') or payload.get('target_employeeids') or []
    is_transfer = bool(payload.get('is_transfer', False))

    if not source_emp:
        return Response({"success": False, "message": "source_employee_id is required"}, status=status.HTTP_400_BAD_REQUEST)

    if not target_emps or not isinstance(target_emps, list):
        return Response({"success": False, "message": "target_employee_ids must be a non-empty list"}, status=status.HTTP_400_BAD_REQUEST)

    source_doc = collection.find_one({
        '$or': [
            {'employeeid': source_emp},
            {'employee_id': source_emp}
        ]
    })

    if not source_doc:
        return Response({"success": False, "message": f"Source employee {source_emp} has no report configuration"}, status=status.HTTP_404_NOT_FOUND)

    current_user = request.headers.get('auth-user-id') or 'system'
    now = _now()
    src_perms = dict(source_doc.get('report_permissions') or {})
    src_reports = dict(source_doc.get('reports') or {})

    applied_count = 0
    for target_id in target_emps:
        t_str = str(target_id).strip()
        if not t_str or t_str == source_emp:
            continue

        existing_t = collection.find_one({
            '$or': [
                {'employeeid': t_str},
                {'employee_id': t_str}
            ]
        })

        t_doc = {
            'employeeid': t_str,
            'employee_id': t_str,
            'report_permissions': dict(src_perms),
            'reports': dict(src_reports),
            'is_active': True,
            'lastmodified_by': current_user,
            'lastmodified_date': now
        }

        if existing_t:
            collection.update_one({'_id': existing_t['_id']}, {'$set': t_doc})
        else:
            t_doc['created_by'] = current_user
            t_doc['created_date'] = now
            collection.insert_one(t_doc)
        applied_count += 1

    if is_transfer:
        collection.update_one({'_id': source_doc['_id']}, {
            '$set': {
                'report_permissions': {},
                'reports': {},
                'lastmodified_by': current_user,
                'lastmodified_date': now
            }
        })

    return Response({
        "success": True,
        "message": f"Successfully {'transferred' if is_transfer else 'copied'} report permissions to {applied_count} employee(s)",
        "applied_count": applied_count
    }, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([AllowAny])
def my_report_permissions_view(request):
    """
    Returns the current employee's active report permissions and allocated reports.
    Checks ?employeeId=... or request headers.
    """
    employee_id = request.GET.get('employeeId') or request.GET.get('employee_id') or request.headers.get('auth-user-id')
    if not employee_id:
        return Response({"success": False, "message": "employeeId is required"}, status=status.HTTP_400_BAD_REQUEST)

    emp_str = str(employee_id).strip()
    collection = hms_db['hospital_reportconfigurationmaster']

    doc = collection.find_one({
        '$or': [
            {'employeeid': emp_str},
            {'employee_id': emp_str}
        ],
        'is_active': True
    })

    if not doc:
        return Response({
            "success": True,
            "has_custom_config": False,
            "report_permissions": {},
            "reports": {}
        }, status=status.HTTP_200_OK)

    report_perms = dict(doc.get('report_permissions') or {})
    reports_obj = dict(doc.get('reports') or {})

    # Auto-grant newly added Doctor Revenue Report to users who already have Master Accounts access
    has_master_access = any(
        bool(v) and ('/Master' in str(k) or 'Master' in str(k))
        for k, v in report_perms.items()
    )
    if has_master_access and '/MasterDoctorRevenueReport' not in report_perms:
        report_perms['/MasterDoctorRevenueReport'] = True
        report_perms['Doctor Revenue Report'] = True
    if has_master_access and '/MasterAllConsolidatedBillReport' not in report_perms:
        report_perms['/MasterAllConsolidatedBillReport'] = True
        report_perms['All Consolidated Bill Report'] = True
    if has_master_access and '/MasterDoctorWiseIPCollection' not in report_perms:
        report_perms['/MasterDoctorWiseIPCollection'] = True
        report_perms['Doctor Wise IP Collection'] = True
    if has_master_access and '/MasterDoctorWiseOPCollection' not in report_perms:
        report_perms['/MasterDoctorWiseOPCollection'] = True
        report_perms['Doctor Wise OP Collection'] = True

    return Response({
        "success": True,
        "has_custom_config": True,
        "employeeid": emp_str,
        "report_permissions": report_perms,
        "reports": reports_obj
    }, status=status.HTTP_200_OK)
