import re
import datetime
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework import status
from django.shortcuts import get_object_or_404
from django.utils import timezone
from datetime import datetime, timedelta
from django.db.models import Q
from pyauth.auth import HasRoleAndDataPermission
import traceback

from .models import MasterHealthcheckup
from .serializer import MasterHealthcheckupSerializer
from ..dbcollection import (
    MHC_Package as MHC_Package_Collection,
    MHC_Source as MHC_Source_Collection,
    hms_db,
    hms_billtype,
)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def mhc_get_package(request):
    """
    GET: Returns all active MHC packages from MongoDB (hospital_MHC_Package)
    Only returns documents where is_active = True
    Returns package_name and package_fee for dropdown usage
    """
    try:
        packages = list(
            MHC_Package_Collection.find(
                {'is_active': True},
                {'_id': 0, 'package_name': 1, 'package_fee': 1}
            )
        )
        return Response({'packages': packages}, status=status.HTTP_200_OK)
    except Exception as e:
        traceback.print_exc()
        return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
# @permission_classes([HasRoleAndDataPermission])
def mhc_source(request):
    """
    GET: Returns all active MHC sources from MongoDB (hospital_MHC_Source)
    Only returns documents where is_active = True
    """
    try:
        sources = list(
            MHC_Source_Collection.find(
                {'is_active': True},
                {'_id': 0, 'source': 1}
            )
        )
        return Response({'sources': sources}, status=status.HTTP_200_OK)
    except Exception as e:
        traceback.print_exc()
        return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET', 'POST', 'PUT', 'PATCH'])
@permission_classes([HasRoleAndDataPermission])
def mhc_save_details(request):
    """
    GET:         Returns all saved MHC patient details
    POST/PUT:    Saves a new MHC patient record OR updates existing record if 'id' or '_id' provided
    """
    if request.method == 'GET':
        try:
            queryset = MasterHealthcheckup.objects.all().order_by('-created_date')
            serializer = MasterHealthcheckupSerializer(queryset, many=True)
            return Response(serializer.data, status=status.HTTP_200_OK)
        except Exception as e:
            traceback.print_exc()
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    # Check if updating existing record
    mhc_no = request.data.get('mhc_no')
    record_id = request.data.get('id') or request.data.get('_id')
    
    if mhc_no is not None or record_id or request.method in ['PUT', 'PATCH']:
        if mhc_no is None and not record_id:
            return Response({'error': 'mhc_no or Record ID is required for update'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            instance = None

            # 1. Primary lookup using mhc_no
            if mhc_no is not None:
                try:
                    instance = MasterHealthcheckup.objects.filter(mhc_no=int(mhc_no)).first()
                except Exception:
                    pass

            # 2. Fallback lookup using record_id
            if not instance and record_id:
                try:
                    instance = MasterHealthcheckup.objects.get(id=str(record_id))
                except Exception:
                    pass

            if not instance:
                return Response({'error': 'Record not found'}, status=status.HTTP_404_NOT_FOUND)

            data = request.data.copy()
            employee_id = data.get('auth-user-id')
            data['lastmodified_by'] = employee_id

            # Sanitize age
            if 'age' in data:
                age_val = data.get('age')
                if age_val in [None, '', 'null', 'None', 'undefined']:
                    data['age'] = None
                elif isinstance(age_val, str):
                    digits = re.findall(r'\d+', age_val)
                    data['age'] = int(digits[0]) if digits else None
                elif isinstance(age_val, (int, float)):
                    data['age'] = int(age_val)

            # Sanitize fee decimal fields
            for field in ['package_fee', 'doctor_fee', 'add_tests', 'pharmacy', 'ip', 'total_fees']:
                if field in data and data.get(field) in ['', None, 'null', 'None', 'undefined']:
                    data[field] = None

            # Strip description if empty/whitespace
            if 'description' in data and not str(data.get('description', '')).strip():
                data.pop('description', None)

            # Store telecaller_id + telecaller_date only when description is provided (e.g. from followup page)
            if 'description' in data and str(data['description']).strip():
                telecaller_id = data.get('telecaller_id') or employee_id
                if telecaller_id:
                    data['telecaller_id'] = telecaller_id
                    data['telecaller_date'] = timezone.now()
            else:
                data.pop('telecaller_id', None)
                data.pop('telecaller_date', None)

            serializer = MasterHealthcheckupSerializer(instance, data=data, partial=True)
            if serializer.is_valid():
                update_dict = {
                    k: v for k, v in serializer.validated_data.items()
                    if k not in ['id', '_id', 'created_by', 'created_date']
                }
                update_dict['lastmodified_by'] = employee_id
                update_dict['lastmodified_date'] = timezone.now()

                # Update data using mhc_no as primary update key
                if instance.mhc_no is not None:
                    MasterHealthcheckup.objects.filter(mhc_no=instance.mhc_no).update(**update_dict)
                    updated_instance = MasterHealthcheckup.objects.filter(mhc_no=instance.mhc_no).first()
                else:
                    MasterHealthcheckup.objects.filter(id=str(instance.id)).update(**update_dict)
                    updated_instance = MasterHealthcheckup.objects.filter(id=str(instance.id)).first()

                if updated_instance:
                    return Response(MasterHealthcheckupSerializer(updated_instance).data, status=status.HTTP_200_OK)
                return Response({'message': 'Master Health Checkup updated successfully'}, status=status.HTTP_200_OK)
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        except MasterHealthcheckup.DoesNotExist:
            return Response({'error': 'Record not found'}, status=status.HTTP_404_NOT_FOUND)
        except Exception as e:
            traceback.print_exc()
            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    # POST - save new MHC details
    try:
        data = request.data.copy()
        employee_id = data.get("auth-user-id")

        # 1. Store created_by and created_date
        data['created_by'] = employee_id
        data['created_date'] = timezone.now()

        # Sanitize age
        if 'age' in data:
            age_val = data.get('age')
            if age_val in [None, '', 'null', 'None', 'undefined']:
                data['age'] = None
            elif isinstance(age_val, str):
                digits = re.findall(r'\d+', age_val)
                data['age'] = int(digits[0]) if digits else None
            elif isinstance(age_val, (int, float)):
                data['age'] = int(age_val)

        # Sanitize fee decimal fields
        for field in ['package_fee', 'doctor_fee', 'add_tests', 'pharmacy', 'ip', 'total_fees']:
            if field in data and data.get(field) in ['', None, 'null', 'None', 'undefined']:
                data[field] = None

        # 3. Only store description if it has a value, and store telecaller info only if description exists
        if not data.get('description', '').strip():
            data.pop('description', None)
            data.pop('telecaller_id', None)
            data.pop('telecaller_date', None)
        else:
            data['telecaller_id'] = employee_id
            data['telecaller_date'] = timezone.now()

        serializer = MasterHealthcheckupSerializer(data=data)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    except Exception as e:
        traceback.print_exc()
        return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)




@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def mhc_report(request):
    """
    GET: Returns MHC patient records filtered by from_date and to_date.
    Query params:
        from_date  - YYYY-MM-DD  (defaults to today)
        to_date    - YYYY-MM-DD  (defaults to today)
    """
    try:
        today_str = timezone.now().date().isoformat()
        from_date_str = (request.query_params.get('from_date') or today_str).strip()
        to_date_str   = (request.query_params.get('to_date')   or today_str).strip()

        from_dt = datetime.strptime(from_date_str, '%Y-%m-%d').replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        to_dt = datetime.strptime(to_date_str, '%Y-%m-%d').replace(
            hour=23, minute=59, second=59, microsecond=999999
        )
        if timezone.is_naive(from_dt):
            from_dt = timezone.make_aware(from_dt)
        if timezone.is_naive(to_dt):
            to_dt = timezone.make_aware(to_dt)

        filter_by = (request.query_params.get('filter_by') or request.query_params.get('type') or '').strip().lower()

        if filter_by in ('follow_up', 'followup') or request.query_params.get('is_followup') == 'true':
            # Follow-up Report: filter by follow_up date
            queryset = MasterHealthcheckup.objects.filter(
                follow_up__gte=from_date_str,
                follow_up__lte=to_date_str + '\uffff'
            ).order_by('follow_up', '-mhc_no')
        else:
            # Registration / Checkup Report: filter by registration_date or created_date
            queryset = MasterHealthcheckup.objects.filter(
                Q(registration_date__gte=from_date_str, registration_date__lte=to_date_str + '\uffff') |
                Q(
                    Q(registration_date__isnull=True) | Q(registration_date=''),
                    created_date__gte=from_dt,
                    created_date__lte=to_dt
                )
            ).order_by('-registration_date', '-created_date', '-mhc_no')

        serializer = MasterHealthcheckupSerializer(queryset, many=True)
        results = list(serializer.data)

        if filter_by not in ('follow_up', 'followup') and request.query_params.get('is_followup') != 'true':
            import pytz
            from ..dbcollection import hms_db, patient_collection

            ist_tz = pytz.timezone("Asia/Kolkata")
            from_dt_utc = ist_tz.localize(datetime.strptime(from_date_str[:10], '%Y-%m-%d').replace(hour=0, minute=0, second=0, microsecond=0)).astimezone(pytz.utc).replace(tzinfo=None)
            to_dt_utc   = ist_tz.localize(datetime.strptime(to_date_str[:10], '%Y-%m-%d').replace(hour=23, minute=59, second=59, microsecond=999999)).astimezone(pytz.utc).replace(tzinfo=None)

            auth_hospital = request.data.get("auth-hospital-code")
            auth_branch   = request.data.get("auth-branch-code")
            auth_outlet   = request.data.get("auth-outlet-code")
            if isinstance(auth_hospital, (list, tuple)):
                auth_hospital = auth_hospital[0] if auth_hospital else None
            if isinstance(auth_branch, (list, tuple)):
                auth_branch = auth_branch[0] if auth_branch else None

            mhc_bt_docs = _get_mhc_billtype_docs(auth_hospital, auth_branch, auth_outlet)
            allowed_bill_types = []
            for b in mhc_bt_docs:
                bt_val = b.get("bill_type")
                if bt_val is not None:
                    allowed_bill_types.extend([bt_val, str(bt_val)])
                    try:
                        allowed_bill_types.append(int(bt_val))
                    except (ValueError, TypeError):
                        pass
            allowed_bill_types = list(dict.fromkeys(allowed_bill_types))

            inv_q = {
                "is_active": True,
                "doctor": "MHC001",
                "$or": [
                    {"investBillDate": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
                    {"investBillDate": {"$exists": False}, "created_date": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
                    {"investBillDate": None, "created_date": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
                ],
            }
            if allowed_bill_types:
                inv_q["bill_type"] = {"$in": allowed_bill_types}
            else:
                inv_q["billTypeNo"] = "PACK"
            if auth_hospital:
                inv_q["hospital_code"] = auth_hospital
            if auth_branch:
                inv_q["branch_code"] = auth_branch

            seen_uhids = {str(r.get('op_number') or '').strip() for r in results if r.get('op_number')}
            extra_docs = []
            for idoc in hms_db["hospital_investbilling"].find(inv_q).sort("investBillDate", -1):
                u = str(idoc.get("uhid") or "").strip()
                if u and u in seen_uhids:
                    continue
                if u:
                    seen_uhids.add(u)
                extra_docs.append(idoc)

            if extra_docs:
                extra_uhids = [str(d.get("uhid") or "").strip() for d in extra_docs if d.get("uhid")]
                pat_map = {}
                for p in patient_collection.find({"uhid": {"$in": extra_uhids}}):
                    pu = str(p.get("uhid") or "").strip()
                    if pu and pu not in pat_map:
                        pat_map[pu] = p

                pkg_name_map = {}
                for pk in hms_db["hospital_package"].find({"is_active": True}, {"packageNo": 1, "packageName": 1, "_id": 0}):
                    if pk.get("packageNo") is not None and pk.get("packageName"):
                        pkg_name_map[str(pk["packageNo"]).strip()] = str(pk["packageName"]).strip()

                outlet_counter_map = {}
                cc_q = {"is_active": True}
                if auth_hospital:
                    cc_q["hospital_code"] = auth_hospital
                if auth_branch:
                    cc_q["branch_code"] = auth_branch
                for cc in hms_db["hospital_cashcounter"].find(cc_q, {"outlet": 1, "outlet_code": 1, "counter_name": 1, "_id": 0}):
                    o_key = str(cc.get("outlet") or cc.get("outlet_code") or "").strip()
                    cname = str(cc.get("counter_name") or "").strip()
                    if o_key and cname and o_key not in outlet_counter_map:
                        outlet_counter_map[o_key] = cname

                mhc_pkg_names = {
                    str(d.get("package_name")).strip().upper()
                    for d in MHC_Package_Collection.find({"is_active": True}, {"package_name": 1, "_id": 0})
                    if d.get("package_name")
                }

                for idoc in extra_docs:
                    u = str(idoc.get("uhid") or "").strip()
                    p = pat_map.get(u, {})
                    full_name = " ".join(str(x).strip() for x in [p.get("salutation"), p.get("firstName"), p.get("lastName")] if x).strip() or "Unknown"
                    dt_val = idoc.get("investBillDate") or idoc.get("created_date")
                    reg_d = ""
                    if isinstance(dt_val, datetime):
                        dt_u = pytz.utc.localize(dt_val) if dt_val.tzinfo is None else dt_val
                        reg_d = dt_u.astimezone(ist_tz).strftime("%Y-%m-%d")
                    pid = idoc.get("package_id")
                    pkg_name = pkg_name_map.get(str(pid).strip(), f"Package #{pid}" if pid is not None else "") if pid is not None else ""
                    pkg_upper = pkg_name.strip().upper()
                    cat = "MHC" if (pkg_upper in mhc_pkg_names or any(pkg_upper.startswith(m) for m in mhc_pkg_names)) else "Others"
                    raw_amt = idoc.get("finalPrice") if idoc.get("finalPrice") not in (None, "") else idoc.get("total")
                    try:
                        amt_f = round(float(str(raw_amt or 0)), 2)
                    except (TypeError, ValueError):
                        amt_f = 0.0

                    results.append({
                        "mhc_no": idoc.get("investBillNo") or "",
                        "registration_date": reg_d,
                        "created_date": dt_val.isoformat() if isinstance(dt_val, datetime) else "",
                        "patient_name": full_name,
                        "age": p.get("age") or idoc.get("age") or "",
                        "gender": p.get("gender") or "",
                        "contact_number": p.get("mobilePhone") or "",
                        "op_number": u,
                        "package": pkg_name,
                        "package_category": cat,
                        "package_fee": amt_f,
                        "doctor_fee": 0.0,
                        "add_tests": 0.0,
                        "pharmacy": 0.0,
                        "ip": 0.0,
                        "total_fees": amt_f,
                        "source": p.get("source_of_visit") or "",
                        "notes": "",
                        "follow_up": "",
                    })

        return Response(results, status=status.HTTP_200_OK)
    except ValueError as ve:
        return Response({'error': f'Invalid date format: {ve}'}, status=status.HTTP_400_BAD_REQUEST)
    except Exception as e:
        traceback.print_exc()
        return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def mhc_dashboard(request):
    """
    GET: Returns month-wise aggregated dashboard data.
    Query params:
        from_date - YYYY-MM-DD (defaults to first day of current year)
        to_date   - YYYY-MM-DD (defaults to today)

    Returns:
        monthly_summary  : [{month, patient_count, total_revenue}]
        category_revenue : [{month, MHC, Others, total}]
        fee_breakdown    : [{month, package_fee, doctor_fee, add_tests, pharmacy, ip, total}]
        grand_totals     : summary of all columns
    """
    try:
        today = timezone.now().date()
        default_from = today.replace(month=1, day=1).isoformat()
        from_date_str = request.query_params.get('from_date', default_from)
        to_date_str   = request.query_params.get('to_date', today.isoformat())

        from_dt = datetime.strptime(from_date_str, '%Y-%m-%d').replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        to_dt = datetime.strptime(to_date_str, '%Y-%m-%d').replace(
            hour=23, minute=59, second=59, microsecond=999999
        )
        if timezone.is_naive(from_dt):
            from_dt = timezone.make_aware(from_dt)
        if timezone.is_naive(to_dt):
            to_dt = timezone.make_aware(to_dt)

        records = MasterHealthcheckup.objects.filter(
            Q(registration_date__gte=from_date_str, registration_date__lte=to_date_str + '\uffff') |
            Q(
                Q(registration_date__isnull=True) | Q(registration_date=''),
                created_date__gte=from_dt,
                created_date__lte=to_dt
            )
        ).values(
            'op_number', 'registration_date', 'created_date', 'package', 'package_category',
            'package_fee', 'doctor_fee', 'add_tests', 'pharmacy', 'ip', 'total_fees'
        )

        # --- Aggregate by month key (e.g. "Jan-2026") ---
        from collections import defaultdict

        seen_uhids_by_month = defaultdict(set)
        monthly_patients  = defaultdict(int)
        monthly_total     = defaultdict(float)
        category_rev      = defaultdict(lambda: {'MHC': 0.0, 'Others': 0.0})
        category_patients = defaultdict(lambda: {'MHC': 0, 'Others': 0})
        fee_rev           = defaultdict(lambda: {
            'package_fee': 0.0, 'doctor_fee': 0.0,
            'add_tests': 0.0, 'pharmacy': 0.0, 'ip': 0.0
        })
        package_patients  = defaultdict(int)
        package_revenue   = defaultdict(float)
        package_matrix_dict = defaultdict(lambda: {'category': 'Others', 'months': defaultdict(int)})
        month_order       = []  # preserves sorted order

        for rec in records:
            reg_date_str = rec.get('registration_date')
            mkey = None
            if reg_date_str and isinstance(reg_date_str, str) and len(reg_date_str.strip()) >= 7:
                try:
                    rd = datetime.strptime(reg_date_str.strip()[:10], '%Y-%m-%d')
                    mkey = rd.strftime('%b-%Y')
                except Exception:
                    pass
            if not mkey:
                dt = rec.get('created_date')
                if hasattr(dt, 'strftime'):
                    mkey = dt.strftime('%b-%Y')
                else:
                    mkey = 'Unknown'

            if mkey not in month_order:
                month_order.append(mkey)

            # Convert safely: handles Decimal128 (BSON), Python Decimal, int, float, None
            def toF(v):
                if v is None:
                    return 0.0
                try:
                    return float(str(v))
                except (TypeError, ValueError):
                    return 0.0


            u = str(rec.get('op_number') or '').strip()
            is_new_patient = (not u) or (u not in seen_uhids_by_month[mkey])
            if u:
                seen_uhids_by_month[mkey].add(u)

            if is_new_patient:
                monthly_patients[mkey] += 1
            monthly_total[mkey]    += toF(rec['total_fees'])

            cat = rec.get('package_category') or 'Others'
            if cat not in ('MHC', 'Others'):
                cat = 'Others'
            category_rev[mkey][cat]      += toF(rec['total_fees'])
            if is_new_patient:
                category_patients[mkey][cat] += 1

            pkg_name = rec.get('package') or 'Unspecified'
            if is_new_patient:
                package_patients[pkg_name] += 1
                package_matrix_dict[pkg_name]['months'][mkey] += 1
            package_revenue[pkg_name]  += toF(rec['total_fees'])
            package_matrix_dict[pkg_name]['category'] = cat

            fee_rev[mkey]['package_fee'] += toF(rec['package_fee'])
            fee_rev[mkey]['doctor_fee']  += toF(rec['doctor_fee'])
            fee_rev[mkey]['add_tests']   += toF(rec['add_tests'])
            fee_rev[mkey]['pharmacy']    += toF(rec['pharmacy'])
            fee_rev[mkey]['ip']          += toF(rec['ip'])

        # --- Also include hospital_investbilling matching getbilltype_mhc (billTypeNo: "PACK", is_active: True) ---
        auth_hospital = request.data.get("auth-hospital-code")
        auth_branch   = request.data.get("auth-branch-code")
        auth_outlet   = request.data.get("auth-outlet-code")
        if isinstance(auth_hospital, (list, tuple)):
            auth_hospital = auth_hospital[0] if auth_hospital else None
        if isinstance(auth_branch, (list, tuple)):
            auth_branch = auth_branch[0] if auth_branch else None

        req_bill_types = request.query_params.get("bill_types", "").strip()
        allowed_bill_types = []
        if req_bill_types:
            for part in req_bill_types.split(","):
                p = part.strip()
                if p:
                    try:
                        allowed_bill_types.append(int(p))
                    except (ValueError, TypeError):
                        pass
                    allowed_bill_types.append(p)
        else:
            mhc_bt_docs = _get_mhc_billtype_docs(auth_hospital, auth_branch, auth_outlet)
            for b in mhc_bt_docs:
                bt_val = b.get("bill_type")
                if bt_val is not None:
                    allowed_bill_types.append(bt_val)
                    try:
                        allowed_bill_types.append(int(bt_val))
                    except (ValueError, TypeError):
                        pass
                    allowed_bill_types.append(str(bt_val))
        allowed_bill_types = list(dict.fromkeys(allowed_bill_types))

        import pytz
        ist_tz = pytz.timezone("Asia/Kolkata")
        from_dt_utc = from_dt.astimezone(ist_tz).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(pytz.utc).replace(tzinfo=None)
        to_dt_utc   = to_dt.astimezone(ist_tz).replace(hour=23, minute=59, second=59, microsecond=999999).astimezone(pytz.utc).replace(tzinfo=None)

        invest_query = {
            "is_active": True,
            "doctor": "MHC001",
            "$or": [
                {"investBillDate": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
                {"investBillDate": {"$exists": False}, "created_date": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
                {"investBillDate": None, "created_date": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
            ],
        }
        if allowed_bill_types:
            invest_query["bill_type"] = {"$in": allowed_bill_types}
        else:
            invest_query["billTypeNo"] = "PACK"
        if auth_hospital:
            invest_query["hospital_code"] = auth_hospital
        if auth_branch:
            invest_query["branch_code"] = auth_branch

        invest_docs = list(hms_db["hospital_investbilling"].find(
            invest_query,
            {"uhid": 1, "investBillDate": 1, "created_date": 1, "package_id": 1, "total": 1, "finalPrice": 1, "_id": 0}
        ))

        pkg_name_map = {}
        for pdoc in hms_db["hospital_package"].find({"is_active": True}, {"packageNo": 1, "packageName": 1, "_id": 0}):
            pno = pdoc.get("packageNo")
            pname = pdoc.get("packageName")
            if pno is not None and pname:
                pkg_name_map[str(pno).strip()] = str(pname).strip()

        mhc_pkg_names = {
            str(d.get("package_name")).strip().upper()
            for d in MHC_Package_Collection.find({"is_active": True}, {"package_name": 1, "_id": 0})
            if d.get("package_name")
        }

        def _to_float_safe(v):
            if v is None:
                return 0.0
            try:
                return float(str(v))
            except (TypeError, ValueError):
                return 0.0

        for idoc in invest_docs:
            dt_val = idoc.get("investBillDate") or idoc.get("created_date")
            mkey = None
            if isinstance(dt_val, datetime):
                dt_u = pytz.utc.localize(dt_val) if dt_val.tzinfo is None else dt_val
                mkey = dt_u.astimezone(ist_tz).strftime('%b-%Y')
            elif isinstance(dt_val, str) and len(dt_val.strip()) >= 7:
                try:
                    rd = datetime.strptime(dt_val.strip()[:10], '%Y-%m-%d')
                    mkey = rd.strftime('%b-%Y')
                except Exception:
                    pass
            if not mkey:
                mkey = 'Unknown'

            if mkey not in month_order:
                month_order.append(mkey)

            amt = _to_float_safe(idoc.get("finalPrice") if idoc.get("finalPrice") not in (None, "") else idoc.get("total"))
            pid = idoc.get("package_id")
            pkg_name = pkg_name_map.get(str(pid).strip(), f"Package #{pid}" if pid is not None else "Unspecified") if pid is not None else "Unspecified"
            pkg_upper = pkg_name.strip().upper()
            cat = "MHC" if (pkg_upper in mhc_pkg_names or any(pkg_upper.startswith(m) for m in mhc_pkg_names)) else "Others"

            u = str(idoc.get("uhid") or "").strip()
            is_new_patient = (not u) or (u not in seen_uhids_by_month[mkey])
            if u:
                seen_uhids_by_month[mkey].add(u)

            if is_new_patient:
                monthly_patients[mkey] += 1
            monthly_total[mkey]    += amt

            category_rev[mkey][cat]      += amt
            if is_new_patient:
                category_patients[mkey][cat] += 1

            if is_new_patient:
                package_patients[pkg_name] += 1
                package_matrix_dict[pkg_name]['months'][mkey] += 1
            package_revenue[pkg_name]  += amt
            package_matrix_dict[pkg_name]['category'] = cat

            fee_rev[mkey]['package_fee'] += amt

        # Sort months chronologically
        from datetime import datetime as dt_cls
        def month_sort_key(m):
            try:
                return dt_cls.strptime(m, '%b-%Y')
            except Exception:
                return dt_cls.min

        month_order_sorted = sorted(set(month_order), key=month_sort_key)

        r2 = lambda v: round(v, 2)

        monthly_summary = [
            {
                'month':          m,
                'patient_count':  monthly_patients[m],
                'total_revenue':  r2(monthly_total[m]),
            }
            for m in month_order_sorted
        ]

        category_revenue = [
            {
                'month':  m,
                'MHC':    r2(category_rev[m]['MHC']),
                'Others': r2(category_rev[m]['Others']),
                'total':  r2(category_rev[m]['MHC'] + category_rev[m]['Others']),
            }
            for m in month_order_sorted
        ]

        category_patients_list = [
            {
                'month':  m,
                'MHC':    category_patients[m]['MHC'],
                'Others': category_patients[m]['Others'],
                'total':  category_patients[m]['MHC'] + category_patients[m]['Others'],
            }
            for m in month_order_sorted
        ]

        fee_breakdown = [
            {
                'month':       m,
                'package_fee': r2(fee_rev[m]['package_fee']),
                'doctor_fee':  r2(fee_rev[m]['doctor_fee']),
                'add_tests':   r2(fee_rev[m]['add_tests']),
                'pharmacy':    r2(fee_rev[m]['pharmacy']),
                'ip':          r2(fee_rev[m]['ip']),
                'total':       r2(monthly_total[m]),
            }
            for m in month_order_sorted
        ]

        package_summary = [
            {
                'package':       pkg,
                'patient_count': package_patients[pkg],
                'total_revenue': r2(package_revenue[pkg]),
            }
            for pkg in package_patients
        ]

        package_matrix_list = [
            {
                'package':        pkg,
                'category':       pinfo['category'],
                'monthly_counts': {m: pinfo['months'][m] for m in month_order_sorted},
                'total_patients': sum(pinfo['months'].values())
            }
            for pkg, pinfo in package_matrix_dict.items()
        ]

        grand_totals = {
            'patient_count':       sum(monthly_patients.values()),
            'total_revenue':       r2(sum(monthly_total.values())),
            'MHC':                 r2(sum(category_rev[m]['MHC']      for m in month_order_sorted)),
            'Others':              r2(sum(category_rev[m]['Others']    for m in month_order_sorted)),
            'patients_MHC':        sum(category_patients[m]['MHC']    for m in month_order_sorted),
            'patients_Others':     sum(category_patients[m]['Others'] for m in month_order_sorted),
            'patients_total':      sum(monthly_patients.values()),
            'package_fee':         r2(sum(fee_rev[m]['package_fee']   for m in month_order_sorted)),
            'doctor_fee':          r2(sum(fee_rev[m]['doctor_fee']    for m in month_order_sorted)),
            'add_tests':           r2(sum(fee_rev[m]['add_tests']     for m in month_order_sorted)),
            'pharmacy':            r2(sum(fee_rev[m]['pharmacy']      for m in month_order_sorted)),
            'ip':                  r2(sum(fee_rev[m]['ip']            for m in month_order_sorted)),
            'pkg_patients_total':  sum(package_patients.values()),
            'pkg_revenue_total':   r2(sum(package_revenue.values())),
            'monthly_patient_totals': {m: monthly_patients[m] for m in month_order_sorted},
        }

        return Response({
            'monthly_summary':      monthly_summary,
            'category_patients':    category_patients_list,
            'category_revenue':     category_revenue,
            'fee_breakdown':        fee_breakdown,
            'package_summary':      package_summary,
            'package_matrix':       package_matrix_list,
            'months_list':          month_order_sorted,
            'grand_totals':         grand_totals,
        }, status=status.HTTP_200_OK)

    except ValueError as ve:
        return Response({'error': f'Invalid date format: {ve}'}, status=status.HTTP_400_BAD_REQUEST)
    except Exception as e:
        traceback.print_exc()
        return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


def _get_mhc_billtype_docs(hospital_code=None, branch_code=None, outlet_code=None):
    """Fetch active hospital_billtype documents with billTypeNo='PACK' across all outlets for hospital/branch."""
    query = {
        "is_active": True,
        "billTypeNo": "PACK",
    }
    if hospital_code:
        query["hospital_code"] = hospital_code
    if branch_code:
        query["branch_code"] = branch_code
    return list(hms_billtype.find(query, {"_id": 0}))


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def getbilltype_mhc(request):
    """
    GET: Returns active bill types from hospital_billtype with billTypeNo="PACK"
    filtered by hospital_code, branch_code, and outlet_code.
    """
    try:
        hospital_code = request.data.get("auth-hospital-code")
        branch_code   = request.data.get("auth-branch-code")
        outlet_code   = request.data.get("auth-outlet-code")

        if isinstance(hospital_code, (list, tuple)):
            hospital_code = hospital_code[0] if hospital_code else None
        if isinstance(branch_code, (list, tuple)):
            branch_code = branch_code[0] if branch_code else None

        docs = _get_mhc_billtype_docs(hospital_code, branch_code, outlet_code)
        return Response({"success": True, "data": docs}, status=status.HTTP_200_OK)
    except Exception as e:
        traceback.print_exc()
        return Response({"success": False, "error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def mhc_bill_analysis(request):
    """
    GET: Returns full patient journey / bill analysis for Master Health Checkup patients
    (from hospital_masterhealthcheckup and hospital_investbilling PACK bills), including:
    - Patient details (hospital_patient)
    - Doctors / Consultations (hospital_billing)
    - Lab / Investigation / Package bills & sections visited (hospital_investbilling)
    - Pharmacy bills (hospital_pharmacybilling)
    - IP Admission conversion status (hospital_admission)
    """
    try:
        import pytz
        from ..dbcollection import (
            hms_db,
            global_db,
            patient_collection,
            pharmacy_billing_collection,
            admission_collection,
        )

        ist_tz = pytz.timezone("Asia/Kolkata")
        today_ist = datetime.now(ist_tz).date()
        from_date_str = (request.query_params.get("from_date") or today_ist.isoformat()).strip()
        to_date_str   = (request.query_params.get("to_date") or today_ist.isoformat()).strip()
        search_uhid   = (request.query_params.get("uhid") or "").strip()

        from_dt_ist = ist_tz.localize(datetime.strptime(from_date_str[:10], "%Y-%m-%d").replace(hour=0, minute=0, second=0, microsecond=0))
        to_dt_ist   = ist_tz.localize(datetime.strptime(to_date_str[:10], "%Y-%m-%d").replace(hour=23, minute=59, second=59, microsecond=999999))
        from_dt_utc = from_dt_ist.astimezone(pytz.utc).replace(tzinfo=None)
        to_dt_utc   = to_dt_ist.astimezone(pytz.utc).replace(tzinfo=None)

        auth_hospital = request.data.get("auth-hospital-code")
        auth_branch   = request.data.get("auth-branch-code")
        auth_outlet   = request.data.get("auth-outlet-code")
        if isinstance(auth_hospital, (list, tuple)):
            auth_hospital = auth_hospital[0] if auth_hospital else None
        if isinstance(auth_branch, (list, tuple)):
            auth_branch = auth_branch[0] if auth_branch else None

        def _to_f(val):
            if val is None or val == "":
                return 0.0
            try:
                return round(float(str(val)), 2)
            except (TypeError, ValueError):
                return 0.0

        def _fmt_ist(dt_val):
            if not dt_val:
                return ""
            if isinstance(dt_val, datetime):
                dt_u = pytz.utc.localize(dt_val) if dt_val.tzinfo is None else dt_val
                return dt_u.astimezone(ist_tz).strftime("%Y-%m-%d %I:%M %p")
            return str(dt_val)[:19]

        def _ist_date_str(dt_val):
            if not dt_val:
                return ""
            if isinstance(dt_val, datetime):
                dt_u = pytz.utc.localize(dt_val) if dt_val.tzinfo is None else dt_val
                return dt_u.astimezone(ist_tz).strftime("%Y-%m-%d")
            s = str(dt_val).strip()
            if len(s) >= 10 and s[4] == "-" and s[7] == "-":
                return s[:10]
            return ""

        def _ist_dt_obj(dt_val):
            if not dt_val:
                return None
            if isinstance(dt_val, datetime):
                dt_u = pytz.utc.localize(dt_val) if dt_val.tzinfo is None else dt_val
                return dt_u.astimezone(ist_tz)
            s = str(dt_val).strip()
            for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                try:
                    return ist_tz.localize(datetime.strptime(s[:len(fmt) + 3 if "%f" in fmt else len(fmt)], fmt))
                except Exception:
                    pass
            try:
                return ist_tz.localize(datetime.strptime(s[:10], "%Y-%m-%d"))
            except Exception:
                return None

        journey_summary = request.query_params.get("journey_summary") in ("1", "true", "True")
        journey_month   = (request.query_params.get("journey_month") or "").strip()

        if (journey_summary or journey_month) and search_uhid:
            import calendar
            from collections import defaultdict

            u_target = search_uhid.strip()

            # Resolve patient's first-ever MHC date across MHC, PACK(MHC001), and Consult(MHC001)
            first_mhc_dates = []
            for mr in MasterHealthcheckup.objects.filter(op_number=u_target).values("registration_date", "created_date"):
                ds = _ist_date_str(mr.get("registration_date") or mr.get("created_date"))
                if ds:
                    first_mhc_dates.append(ds)
            hp_q = {"uhid": u_target, "is_active": True, "doctor": "MHC001", "billTypeNo": "PACK"}
            if auth_hospital:
                hp_q["hospital_code"] = auth_hospital
            if auth_branch:
                hp_q["branch_code"] = auth_branch
            for pdoc in hms_db["hospital_investbilling"].find(hp_q, {"investBillDate": 1, "created_date": 1, "_id": 0}):
                ds = _ist_date_str(pdoc.get("investBillDate") or pdoc.get("created_date"))
                if ds:
                    first_mhc_dates.append(ds)
            hc_q = {"uhid": u_target, "is_active": True, "doctor_id": "MHC001"}
            if auth_hospital:
                hc_q["hospital_code"] = auth_hospital
            if auth_branch:
                hc_q["branch_code"] = auth_branch
            for cdoc in hms_db["hospital_billing"].find(hc_q, {"billed_date": 1, "created_date": 1, "_id": 0}):
                ds = _ist_date_str(cdoc.get("billed_date") or cdoc.get("created_date"))
                if ds:
                    first_mhc_dates.append(ds)
            first_mhc_date = min(first_mhc_dates) if first_mhc_dates else ""
            first_mhc_ym = first_mhc_date[:7] if first_mhc_date else ""

            if journey_summary:
                month_mods = defaultdict(set)
                month_cnts = defaultdict(int)

                def _add_month(ds, mod_name):
                    if not ds or len(ds) < 7:
                        return
                    ym = ds[:7]
                    if first_mhc_ym and ym < first_mhc_ym:
                        return
                    month_mods[ym].add(mod_name)
                    month_cnts[ym] += 1

                for mr in MasterHealthcheckup.objects.filter(op_number=u_target).values("registration_date", "created_date"):
                    ds = _ist_date_str(mr.get("registration_date") or mr.get("created_date"))
                    mod = "Master Health Checkup" if (ds and first_mhc_ym and ds[:7] == first_mhc_ym) else "MHC Follow-up"
                    _add_month(ds, mod)

                inv_base_q = {"uhid": u_target, "is_active": True}
                if auth_hospital:
                    inv_base_q["hospital_code"] = auth_hospital
                if auth_branch:
                    inv_base_q["branch_code"] = auth_branch
                for iv in hms_db["hospital_investbilling"].find(inv_base_q, {"billTypeNo": 1, "doctor": 1, "investBillDate": 1, "created_date": 1, "item.billTypeNo": 1, "_id": 0}):
                    ds = _ist_date_str(iv.get("investBillDate") or iv.get("created_date"))
                    btno = str(iv.get("billTypeNo") or "").upper()
                    if btno == "PACK" and str(iv.get("doctor") or "") == "MHC001":
                        mod = "Master Health Checkup" if (ds and first_mhc_ym and ds[:7] == first_mhc_ym) else "MHC Follow-up"
                    elif btno.startswith("LAB") or any(str(it.get("billTypeNo") or "").upper().startswith("LAB") for it in (iv.get("item") or [])):
                        mod = "Lab Investigation"
                    else:
                        mod = "Investigation Billing"
                    _add_month(ds, mod)

                ph_base_q = {"uhid": u_target, "is_active": True}
                if auth_hospital:
                    ph_base_q["hospital_code"] = auth_hospital
                if auth_branch:
                    ph_base_q["branch_code"] = auth_branch
                for ph in pharmacy_billing_collection.find(ph_base_q, {"bill_date": 1, "created_date": 1, "_id": 0}):
                    ds = _ist_date_str(ph.get("bill_date") or ph.get("created_date"))
                    _add_month(ds, "Pharmacy Billing")

                cb_base_q = {"uhid": u_target, "is_active": True}
                if auth_hospital:
                    cb_base_q["hospital_code"] = auth_hospital
                if auth_branch:
                    cb_base_q["branch_code"] = auth_branch
                for cb in hms_db["hospital_billing"].find(cb_base_q, {"doctor_id": 1, "billed_date": 1, "created_date": 1, "_id": 0}):
                    ds = _ist_date_str(cb.get("billed_date") or cb.get("created_date"))
                    mod = "MHC Follow-up" if str(cb.get("doctor_id") or "") == "MHC001" else "Consultation"
                    _add_month(ds, mod)

                adm_base_q = {"uhid": u_target, "is_cancelled": {"$ne": True}}
                if auth_hospital:
                    adm_base_q["hospital_code"] = auth_hospital
                if auth_branch:
                    adm_base_q["branch_code"] = auth_branch
                for ad in admission_collection.find(adm_base_q, {"admissionDateTime": 1, "created_date": 1, "_id": 0}):
                    ds = _ist_date_str(ad.get("admissionDateTime") or ad.get("created_date"))
                    _add_month(ds, "IP Admission")

                years_map = defaultdict(list)
                for ym in sorted(month_cnts.keys()):
                    yr, mo = ym.split("-")
                    years_map[yr].append({
                        "ym": ym,
                        "year": yr,
                        "month_num": int(mo),
                        "month_name": calendar.month_name[int(mo)],
                        "is_first_mhc": (ym == first_mhc_ym),
                        "modules": sorted(month_mods[ym]),
                        "activity_count": month_cnts[ym],
                    })

                years_list = [{"year": yr, "months": years_map[yr]} for yr in sorted(years_map.keys())]
                return Response({
                    "success": True,
                    "uhid": u_target,
                    "first_mhc_date": first_mhc_date,
                    "years": years_list,
                }, status=status.HTTP_200_OK)

            if journey_month:
                yr_i, mo_i = int(journey_month[:4]), int(journey_month[5:7])
                last_day = calendar.monthrange(yr_i, mo_i)[1]
                m_from_str = f"{yr_i:04d}-{mo_i:02d}-01"
                m_to_str   = f"{yr_i:04d}-{mo_i:02d}-{last_day:02d}"
                m_from_ist = ist_tz.localize(datetime(yr_i, mo_i, 1, 0, 0, 0, 0))
                m_to_ist   = ist_tz.localize(datetime(yr_i, mo_i, last_day, 23, 59, 59, 999999))
                m_from_utc = m_from_ist.astimezone(pytz.utc).replace(tzinfo=None)
                m_to_utc   = m_to_ist.astimezone(pytz.utc).replace(tzinfo=None)

                doc_name_map = {}
                for doc in global_db["backend_diagnostics_profile"].find({}, {"employeeId": 1, "employeeName": 1, "_id": 0}):
                    eid = str(doc.get("employeeId") or "").strip()
                    if eid:
                        doc_name_map[eid] = doc.get("employeeName") or eid
                pkg_name_map = {}
                for pk in hms_db["hospital_package"].find({"is_active": True}, {"packageNo": 1, "packageName": 1, "_id": 0}):
                    if pk.get("packageNo") is not None and pk.get("packageName"):
                        pkg_name_map[str(pk["packageNo"]).strip()] = str(pk["packageName"]).strip()

                outlet_counter_map = {}
                cc_q = {"is_active": True}
                if auth_hospital:
                    cc_q["hospital_code"] = auth_hospital
                if auth_branch:
                    cc_q["branch_code"] = auth_branch
                for cc in hms_db["hospital_cashcounter"].find(cc_q, {"outlet": 1, "outlet_code": 1, "counter_name": 1, "_id": 0}):
                    o_key = str(cc.get("outlet") or cc.get("outlet_code") or "").strip()
                    cname = str(cc.get("counter_name") or "").strip()
                    if o_key and cname and o_key not in outlet_counter_map:
                        outlet_counter_map[o_key] = cname

                activities = []

                # 1. Master Health Checkup records in month
                m_mhc_qs = MasterHealthcheckup.objects.filter(
                    op_number=u_target
                ).filter(
                    Q(registration_date__gte=m_from_str, registration_date__lte=m_to_str + "\uffff") |
                    Q(Q(registration_date__isnull=True) | Q(registration_date=""), created_date__gte=m_from_utc, created_date__lte=m_to_utc)
                ).values("mhc_no", "registration_date", "created_date", "package", "package_category", "total_fees", "source")
                for mr in m_mhc_qs:
                    dt_raw = mr.get("created_date") or mr.get("registration_date")
                    dt_obj = _ist_dt_obj(dt_raw)
                    ds = _ist_date_str(mr.get("registration_date") or mr.get("created_date"))
                    mod = "Master Health Checkup" if (ds and first_mhc_ym and ds[:7] == first_mhc_ym) else "MHC Follow-up"
                    activities.append({
                        "sort_ts": dt_obj.isoformat() if dt_obj else ds,
                        "datetime": dt_obj.strftime("%d/%m/%Y %I:%M %p") if dt_obj else ds,
                        "module": mod,
                        "bill_no": mr.get("mhc_no") or "—",
                        "details": f"Package: {mr.get('package') or '—'} ({mr.get('package_category') or 'MHC'})" + (f" • Source: {mr.get('source')}" if mr.get("source") else ""),
                        "amount": _to_f(mr.get("total_fees")),
                        "payment_status": "Recorded",
                        "items": [],
                    })

                # 2. Consultations / Follow-ups (hospital_billing)
                cb_q = {
                    "uhid": u_target,
                    "is_active": True,
                    "$or": [
                        {"billed_date": {"$gte": m_from_utc, "$lte": m_to_utc}},
                        {"billed_date": {"$exists": False}, "created_date": {"$gte": m_from_utc, "$lte": m_to_utc}},
                        {"billed_date": None, "created_date": {"$gte": m_from_utc, "$lte": m_to_utc}},
                    ],
                }
                if auth_hospital:
                    cb_q["hospital_code"] = auth_hospital
                if auth_branch:
                    cb_q["branch_code"] = auth_branch
                for cb in hms_db["hospital_billing"].find(cb_q):
                    dt_raw = cb.get("billed_date") or cb.get("created_date")
                    dt_obj = _ist_dt_obj(dt_raw)
                    did = str(cb.get("doctor_id") or "").strip()
                    dname = doc_name_map.get(did, did or "—")
                    mod = "MHC Follow-up" if did == "MHC001" else "Consultation"
                    activities.append({
                        "sort_ts": dt_obj.isoformat() if dt_obj else "",
                        "datetime": dt_obj.strftime("%d/%m/%Y %I:%M %p") if dt_obj else "—",
                        "module": mod,
                        "bill_no": cb.get("bill_number") or "—",
                        "details": f"Doctor: {dname} • Status: {cb.get('consultation_status') or '—'}",
                        "amount": _to_f(cb.get("total_fees")),
                        "payment_status": cb.get("payment_status") or "—",
                        "items": [],
                    })

                # 3. Investigation / Lab / Package Billing (hospital_investbilling)
                iv_q = {
                    "uhid": u_target,
                    "is_active": True,
                    "$or": [
                        {"investBillDate": {"$gte": m_from_utc, "$lte": m_to_utc}},
                        {"investBillDate": {"$exists": False}, "created_date": {"$gte": m_from_utc, "$lte": m_to_utc}},
                        {"investBillDate": None, "created_date": {"$gte": m_from_utc, "$lte": m_to_utc}},
                    ],
                }
                if auth_hospital:
                    iv_q["hospital_code"] = auth_hospital
                if auth_branch:
                    iv_q["branch_code"] = auth_branch
                for iv in hms_db["hospital_investbilling"].find(iv_q):
                    dt_raw = iv.get("investBillDate") or iv.get("created_date")
                    dt_obj = _ist_dt_obj(dt_raw)
                    ds = _ist_date_str(dt_raw)
                    btno = str(iv.get("billTypeNo") or "").upper()
                    did = str(iv.get("doctor") or "").strip()
                    dname = doc_name_map.get(did, did or "—")
                    pid = iv.get("package_id")
                    pname = pkg_name_map.get(str(pid).strip(), "") if pid is not None else ""
                    if btno == "PACK" and did == "MHC001":
                        mod = "Master Health Checkup" if (ds and first_mhc_ym and ds[:7] == first_mhc_ym) else "MHC Follow-up"
                    elif btno.startswith("LAB") or any(str(it.get("billTypeNo") or "").upper().startswith("LAB") for it in (iv.get("item") or [])):
                        mod = "Lab Investigation"
                    else:
                        mod = "Investigation Billing"
                    items_list = [
                        {"name": it.get("itemName") or "Item", "status": it.get("status") or "Pending"}
                        for it in (iv.get("item") or [])
                    ]
                    det_parts = []
                    if pname:
                        det_parts.append(f"Package: {pname}")
                    det_parts.append(f"Dr: {dname}")
                    det_parts.append(f"{len(items_list)} test(s)")
                    activities.append({
                        "sort_ts": dt_obj.isoformat() if dt_obj else "",
                        "datetime": dt_obj.strftime("%d/%m/%Y %I:%M %p") if dt_obj else "—",
                        "module": mod,
                        "bill_no": iv.get("investBillNo") or "—",
                        "details": " • ".join(det_parts),
                        "amount": _to_f(iv.get("finalPrice") if iv.get("finalPrice") not in (None, "") else iv.get("total")),
                        "payment_status": iv.get("paymentStatus") or "—",
                        "items": items_list,
                    })

                # 4. Pharmacy Billing (hospital_pharmacybilling)
                ph_q = {
                    "uhid": u_target,
                    "is_active": True,
                    "$or": [
                        {"bill_date": {"$gte": m_from_utc, "$lte": m_to_utc}},
                        {"bill_date": {"$exists": False}, "created_date": {"$gte": m_from_utc, "$lte": m_to_utc}},
                        {"bill_date": None, "created_date": {"$gte": m_from_utc, "$lte": m_to_utc}},
                    ],
                }
                if auth_hospital:
                    ph_q["hospital_code"] = auth_hospital
                if auth_branch:
                    ph_q["branch_code"] = auth_branch
                for ph in pharmacy_billing_collection.find(ph_q):
                    dt_raw = ph.get("bill_date") or ph.get("created_date")
                    dt_obj = _ist_dt_obj(dt_raw)
                    meds = ph.get("medicine_particulars") or []
                    o_code = str(ph.get("outlet_code") or "").strip()
                    o_display = outlet_counter_map.get(o_code, o_code or "—")
                    activities.append({
                        "sort_ts": dt_obj.isoformat() if dt_obj else "",
                        "datetime": dt_obj.strftime("%d/%m/%Y %I:%M %p") if dt_obj else "—",
                        "module": "Pharmacy Billing",
                        "bill_no": ph.get("bill_no") or "—",
                        "details": f"Outlet: {o_display} • Mode: {ph.get('billing_mode') or '—'} ({ph.get('payment_mode') or '—'}) • {len(meds)} item(s)",
                        "amount": _to_f(ph.get("net_amount")),
                        "payment_status": ph.get("billing_status") or "—",
                        "items": [],
                    })

                # 5. IP Admissions (hospital_admission)
                ad_q = {
                    "uhid": u_target,
                    "is_cancelled": {"$ne": True},
                    "$or": [
                        {"admissionDateTime": {"$gte": m_from_utc, "$lte": m_to_utc}},
                        {"admissionDateTime": {"$exists": False}, "created_date": {"$gte": m_from_utc, "$lte": m_to_utc}},
                        {"admissionDateTime": None, "created_date": {"$gte": m_from_utc, "$lte": m_to_utc}},
                    ],
                }
                if auth_hospital:
                    ad_q["hospital_code"] = auth_hospital
                if auth_branch:
                    ad_q["branch_code"] = auth_branch
                for ad in admission_collection.find(ad_q):
                    dt_raw = ad.get("admissionDateTime") or ad.get("created_date")
                    dt_obj = _ist_dt_obj(dt_raw)
                    did = str(ad.get("admittingDoctor") or "").strip()
                    dname = doc_name_map.get(did, did or "—")
                    rooms = ad.get("room_details") or []
                    active_rm = next((r for r in rooms if r.get("is_roomActive")), rooms[-1] if rooms else {})
                    rm_str = f"{active_rm.get('roomNo') or '—'}" + (f" / {active_rm.get('bedNo')}" if active_rm.get("bedNo") else "")
                    activities.append({
                        "sort_ts": dt_obj.isoformat() if dt_obj else "",
                        "datetime": dt_obj.strftime("%d/%m/%Y %I:%M %p") if dt_obj else "—",
                        "module": "IP Admission",
                        "bill_no": ad.get("ipNumber") or "—",
                        "details": f"Dr: {dname} • Room: {rm_str}",
                        "amount": None,
                        "payment_status": "Admitted" if ad.get("is_admitted") else (ad.get("ward_status") or "Discharged"),
                        "items": [],
                    })

                activities.sort(key=lambda x: x.get("sort_ts") or "")
                return Response({
                    "success": True,
                    "uhid": u_target,
                    "month": journey_month,
                    "activities": activities,
                }, status=status.HTTP_200_OK)

        # 0. Build first-ever MHC visit date per UHID across all historical MHC sources
        first_mhc_date_by_uhid = {}
        def _record_first_mhc(u_val, d_str):
            if not u_val or not d_str:
                return
            if u_val not in first_mhc_date_by_uhid or d_str < first_mhc_date_by_uhid[u_val]:
                first_mhc_date_by_uhid[u_val] = d_str

        for h_rec in MasterHealthcheckup.objects.all().values("op_number", "registration_date", "created_date"):
            hu = str(h_rec.get("op_number") or "").strip()
            hd = _ist_date_str(h_rec.get("registration_date") or h_rec.get("created_date"))
            _record_first_mhc(hu, hd)

        # 1. Fetch MHC records from hospital_masterhealthcheckup
        mhc_qs = MasterHealthcheckup.objects.filter(
            Q(registration_date__gte=from_date_str[:10], registration_date__lte=to_date_str[:10] + '\uffff') |
            Q(
                Q(registration_date__isnull=True) | Q(registration_date=''),
                created_date__gte=from_dt_utc,
                created_date__lte=to_dt_utc,
            )
        ).values(
            "mhc_no", "registration_date", "created_date", "patient_name", "age", "gender",
            "contact_number", "op_number", "package", "package_category",
            "package_fee", "doctor_fee", "add_tests", "pharmacy", "ip", "total_fees", "source",
        )
        mhc_records = list(mhc_qs)

        # 2. Fetch active PACK bill_types & hospital_investbilling PACK bills
        mhc_bt_docs = _get_mhc_billtype_docs(auth_hospital, auth_branch, auth_outlet)
        allowed_bill_types = []
        for b in mhc_bt_docs:
            bt_val = b.get("bill_type")
            if bt_val is not None:
                allowed_bill_types.extend([bt_val, str(bt_val)])
                try:
                    allowed_bill_types.append(int(bt_val))
                except (ValueError, TypeError):
                    pass
        allowed_bill_types = list(dict.fromkeys(allowed_bill_types))

        pack_query = {
            "is_active": True,
            "doctor": "MHC001",
            "$or": [
                {"investBillDate": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
                {"investBillDate": {"$exists": False}, "created_date": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
                {"investBillDate": None, "created_date": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
            ],
        }
        if allowed_bill_types:
            pack_query["bill_type"] = {"$in": allowed_bill_types}
        else:
            pack_query["billTypeNo"] = "PACK"
        if auth_hospital:
            pack_query["hospital_code"] = auth_hospital
        if auth_branch:
            pack_query["branch_code"] = auth_branch

        pack_invest_docs = list(hms_db["hospital_investbilling"].find(pack_query))

        # Collect UHIDs from both sources
        uhid_set = set()
        mhc_by_uhid = {}
        for rec in mhc_records:
            u = str(rec.get("op_number") or "").strip()
            if u:
                if search_uhid and (
                    search_uhid.lower() not in u.lower()
                    and search_uhid.lower() not in str(rec.get("patient_name") or "").lower()
                    and search_uhid.lower() not in str(rec.get("contact_number") or "").lower()
                ):
                    continue
                uhid_set.add(u)
                mhc_by_uhid.setdefault(u, []).append({
                    "mhc_no": rec.get("mhc_no"),
                    "registration_date": rec.get("registration_date") or _fmt_ist(rec.get("created_date"))[:10],
                    "package": rec.get("package") or "",
                    "package_category": rec.get("package_category") or "",
                    "package_fee": _to_f(rec.get("package_fee")),
                    "doctor_fee": _to_f(rec.get("doctor_fee")),
                    "add_tests": _to_f(rec.get("add_tests")),
                    "total_fees": _to_f(rec.get("total_fees")),
                    "source": rec.get("source") or "",
                    "patient_name": rec.get("patient_name") or "",
                    "age": rec.get("age"),
                    "gender": rec.get("gender") or "",
                    "contact_number": rec.get("contact_number") or "",
                })

        for pdoc in pack_invest_docs:
            u = str(pdoc.get("uhid") or "").strip()
            if u:
                uhid_set.add(u)

        # 2b. Also include patients with hospital_billing consultation for doctor_id: "MHC001"
        mhc_consult_q = {
            "is_active": True,
            "doctor_id": "MHC001",
            "$or": [
                {"billed_date": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
                {"billed_date": {"$exists": False}, "created_date": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
                {"billed_date": None, "created_date": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
            ],
        }
        if auth_hospital:
            mhc_consult_q["hospital_code"] = auth_hospital
        if auth_branch:
            mhc_consult_q["branch_code"] = auth_branch
        for cdoc in hms_db["hospital_billing"].find(mhc_consult_q, {"uhid": 1, "_id": 0}):
            u = str(cdoc.get("uhid") or "").strip()
            if u:
                uhid_set.add(u)

        # 2c. Complete first-ever MHC date map from historical PACK (MHC001) & hospital_billing (MHC001)
        hist_pack_q = {"is_active": True, "doctor": "MHC001"}
        if allowed_bill_types:
            hist_pack_q["bill_type"] = {"$in": allowed_bill_types}
        else:
            hist_pack_q["billTypeNo"] = "PACK"
        if auth_hospital:
            hist_pack_q["hospital_code"] = auth_hospital
        if auth_branch:
            hist_pack_q["branch_code"] = auth_branch
        for hdoc in hms_db["hospital_investbilling"].find(hist_pack_q, {"uhid": 1, "investBillDate": 1, "created_date": 1, "_id": 0}):
            _record_first_mhc(str(hdoc.get("uhid") or "").strip(), _ist_date_str(hdoc.get("investBillDate") or hdoc.get("created_date")))

        hist_consult_q = {"is_active": True, "doctor_id": "MHC001"}
        if auth_hospital:
            hist_consult_q["hospital_code"] = auth_hospital
        if auth_branch:
            hist_consult_q["branch_code"] = auth_branch
        for hcdoc in hms_db["hospital_billing"].find(hist_consult_q, {"uhid": 1, "billed_date": 1, "created_date": 1, "_id": 0}):
            _record_first_mhc(str(hcdoc.get("uhid") or "").strip(), _ist_date_str(hcdoc.get("billed_date") or hcdoc.get("created_date")))

        # 2d. Include previously registered MHC patients who returned in [from_dt_utc, to_dt_utc]
        #     for ANY qualifying service (Lab/Investigation Billing, Pharmacy Billing, or Consultation/Follow-up)
        to_ym = to_date_str[:7]
        remaining_hist_uhids = [
            u for u, fdate in first_mhc_date_by_uhid.items()
            if u not in uhid_set and fdate and fdate[:7] <= to_ym
        ]
        if remaining_hist_uhids:
            ret_inv_q = {
                "uhid": {"$in": remaining_hist_uhids},
                "is_active": True,
                "$or": [
                    {"investBillDate": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
                    {"investBillDate": {"$exists": False}, "created_date": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
                    {"investBillDate": None, "created_date": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
                ],
            }
            if auth_hospital:
                ret_inv_q["hospital_code"] = auth_hospital
            if auth_branch:
                ret_inv_q["branch_code"] = auth_branch
            for rdoc in hms_db["hospital_investbilling"].find(ret_inv_q, {"uhid": 1, "_id": 0}):
                ru = str(rdoc.get("uhid") or "").strip()
                if ru:
                    uhid_set.add(ru)

            ret_pharm_q = {
                "uhid": {"$in": remaining_hist_uhids},
                "is_active": True,
                "$or": [
                    {"bill_date": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
                    {"bill_date": {"$exists": False}, "created_date": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
                    {"bill_date": None, "created_date": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
                ],
            }
            if auth_hospital:
                ret_pharm_q["hospital_code"] = auth_hospital
            if auth_branch:
                ret_pharm_q["branch_code"] = auth_branch
            for rpdoc in pharmacy_billing_collection.find(ret_pharm_q, {"uhid": 1, "_id": 0}):
                rpu = str(rpdoc.get("uhid") or "").strip()
                if rpu:
                    uhid_set.add(rpu)

            ret_cons_q = {
                "uhid": {"$in": remaining_hist_uhids},
                "is_active": True,
                "$or": [
                    {"billed_date": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
                    {"billed_date": {"$exists": False}, "created_date": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
                    {"billed_date": None, "created_date": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
                ],
            }
            if auth_hospital:
                ret_cons_q["hospital_code"] = auth_hospital
            if auth_branch:
                ret_cons_q["branch_code"] = auth_branch
            for rcdoc in hms_db["hospital_billing"].find(ret_cons_q, {"uhid": 1, "_id": 0}):
                rcu = str(rcdoc.get("uhid") or "").strip()
                if rcu:
                    uhid_set.add(rcu)

        uhid_list = sorted(uhid_set)
        if not uhid_list:
            return Response({"success": True, "count": 0, "data": []}, status=status.HTTP_200_OK)

        # 3. Bulk-fetch patient master, packages, consultations, all investigations, pharmacy bills, and admissions
        patient_map = {}
        for p in patient_collection.find({"uhid": {"$in": uhid_list}}):
            u = str(p.get("uhid") or "").strip()
            if u and u not in patient_map:
                patient_map[u] = p

        pkg_name_map = {}
        for pk in hms_db["hospital_package"].find({"is_active": True}, {"packageNo": 1, "packageName": 1, "_id": 0}):
            if pk.get("packageNo") is not None and pk.get("packageName"):
                pkg_name_map[str(pk["packageNo"]).strip()] = str(pk["packageName"]).strip()

        bt_no_name_map = {"CONS01": "CONSULTATION"}
        bt_id_name_map = {}
        bt_q = {"is_active": True}
        if auth_hospital:
            bt_q["hospital_code"] = auth_hospital
        if auth_branch:
            bt_q["branch_code"] = auth_branch
        for bt in hms_billtype.find(bt_q, {"billTypeNo": 1, "bill_type": 1, "bill_name": 1, "_id": 0}).sort("bill_type", 1):
            bname = str(bt.get("bill_name") or "").strip()
            bno = str(bt.get("billTypeNo") or "").strip().upper()
            bid = bt.get("bill_type")
            if bno and bname and bno not in bt_no_name_map:
                bt_no_name_map[bno] = bname
            if bid is not None and bname:
                bt_id_name_map[str(bid).strip()] = bname

        # Consultations (hospital_billing) within date range
        bill_q = {
            "uhid": {"$in": uhid_list},
            "is_active": {"$ne": False},
            "billed_date": {"$gte": from_dt_utc, "$lte": to_dt_utc},
        }
        if auth_hospital:
            bill_q["hospital_code"] = auth_hospital
        if auth_branch:
            bill_q["branch_code"] = auth_branch
        consult_docs = list(hms_db["hospital_billing"].find(bill_q).sort("billed_date", -1))

        # All Investigation / Lab bills (hospital_investbilling) within date range
        all_inv_q = {
            "uhid": {"$in": uhid_list},
            "is_active": True,
            "$or": [
                {"investBillDate": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
                {"investBillDate": {"$exists": False}, "created_date": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
                {"investBillDate": None, "created_date": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
            ],
        }
        if auth_hospital:
            all_inv_q["hospital_code"] = auth_hospital
        if auth_branch:
            all_inv_q["branch_code"] = auth_branch
        all_invest_docs = list(hms_db["hospital_investbilling"].find(all_inv_q).sort("investBillDate", -1))

        # Pharmacy bills (hospital_pharmacybilling) within date range
        pharm_q = {
            "uhid": {"$in": uhid_list},
            "is_active": {"$ne": False},
            "is_deleted": {"$ne": True},
            "billing_status": {"$nin": ["Cancelled", "cancelled"]},
            "$or": [
                {"bill_date": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
                {"created_date": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
            ],
        }
        if auth_hospital:
            pharm_q["hospital_code"] = auth_hospital
        if auth_branch:
            pharm_q["branch_code"] = auth_branch
        pharm_docs = list(pharmacy_billing_collection.find(pharm_q).sort("bill_date", -1))

        # IP Admissions (hospital_admission) — currently admitted OR admitted during date range
        adm_q = {
            "uhid": {"$in": uhid_list},
            "is_cancelled": {"$ne": True},
            "$or": [
                {"is_admitted": True},
                {"admissionDateTime": {"$gte": from_dt_utc, "$lte": to_dt_utc}},
            ],
        }
        if auth_hospital:
            adm_q["hospital_code"] = auth_hospital
        if auth_branch:
            adm_q["branch_code"] = auth_branch
        adm_docs = list(admission_collection.find(adm_q).sort("admissionDateTime", -1))

        # Resolve doctor / employee names in bulk from Global.backend_diagnostics_profile
        emp_ids = set()
        for c in consult_docs:
            if c.get("doctor_id"):
                emp_ids.add(str(c["doctor_id"]).strip())
        for inv in all_invest_docs:
            if inv.get("doctor"):
                emp_ids.add(str(inv["doctor"]).strip())
        for a in adm_docs:
            if a.get("admittingDoctor"):
                emp_ids.add(str(a["admittingDoctor"]).strip())
            if a.get("consultingDoctor"):
                emp_ids.add(str(a["consultingDoctor"]).strip())

        emp_map = {}
        if emp_ids:
            for prof in global_db["backend_diagnostics_profile"].find(
                {"employeeId": {"$in": list(emp_ids)}},
                {"employeeId": 1, "employeeName": 1, "_id": 0},
            ):
                eid = str(prof.get("employeeId") or "").strip()
                ename = str(prof.get("employeeName") or "").strip()
                if eid and ename:
                    emp_map[eid] = ename

        # Group records by UHID
        consult_by_u = {}
        for c in consult_docs:
            u = str(c.get("uhid") or "").strip()
            did = str(c.get("doctor_id") or "").strip()
            consult_by_u.setdefault(u, []).append({
                "bill_number": c.get("bill_number") or "",
                "doctor_id": did,
                "doctor_name": emp_map.get(did, did or "—"),
                "bill_type": c.get("bill_type"),
                "total_fees": _to_f(c.get("total_fees")),
                "payment_method": c.get("payment_method") or "",
                "payment_status": c.get("payment_status") or "",
                "consultation_status": c.get("consultation_status") or "",
                "billed_date": _fmt_ist(c.get("billed_date")),
            })

        invest_by_u = {}
        for inv in all_invest_docs:
            u = str(inv.get("uhid") or "").strip()
            did = str(inv.get("doctor") or "").strip()
            pid = inv.get("package_id")
            pkg_name = pkg_name_map.get(str(pid).strip(), "") if pid is not None and str(pid).strip() != "" else ""
            raw_items = inv.get("item") if isinstance(inv.get("item"), list) else []
            sections = sorted({
                bt_no_name_map.get(str(it.get("billTypeNo") or "").strip().upper(), str(it.get("billTypeNo") or "").strip())
                for it in raw_items if isinstance(it, dict) and it.get("billTypeNo")
            })
            if not sections and inv.get("billTypeNo"):
                inv_bno = str(inv.get("billTypeNo") or "").strip().upper()
                sections = [bt_id_name_map.get(str(inv.get("bill_type") or "").strip(), bt_no_name_map.get(inv_bno, inv_bno))]
            invest_by_u.setdefault(u, []).append({
                "investBillNo": inv.get("investBillNo") or "",
                "bill_type": inv.get("bill_type"),
                "bill_name": bt_id_name_map.get(str(inv.get("bill_type") or "").strip(), ""),
                "billTypeNo": inv.get("billTypeNo") or "",
                "package_id": pid,
                "package_name": pkg_name,
                "doctor_id": did,
                "doctor_name": emp_map.get(did, did or "—"),
                "total": _to_f(inv.get("total")),
                "discount": _to_f(inv.get("discount")),
                "finalPrice": _to_f(inv.get("finalPrice") if inv.get("finalPrice") not in (None, "") else inv.get("total")),
                "paymentMethod": inv.get("paymentMethod") or inv.get("payment_method") or "",
                "paymentStatus": inv.get("paymentStatus") or "",
                "investBillDate": _fmt_ist(inv.get("investBillDate") or inv.get("created_date")),
                "sections": sections,
                "items": [
                    {
                        "itemName": it.get("itemName") or "",
                        "billTypeNo": it.get("billTypeNo") or "",
                        "section_name": bt_no_name_map.get(str(it.get("billTypeNo") or "").strip().upper(), str(it.get("billTypeNo") or "").strip()),
                        "price": _to_f(it.get("price")),
                        "quantity": it.get("quantity") or 1,
                        "status": it.get("status") or "",
                    }
                    for it in raw_items if isinstance(it, dict)
                ],
            })

        pharm_by_u = {}
        for ph in pharm_docs:
            u = str(ph.get("uhid") or "").strip()
            meds = ph.get("medicine_particulars") if isinstance(ph.get("medicine_particulars"), list) else []
            pharm_by_u.setdefault(u, []).append({
                "bill_no": ph.get("bill_no") or "",
                "outlet_code": ph.get("outlet_code") or "",
                "billing_mode": ph.get("billing_mode") or "",
                "billing_status": ph.get("billing_status") or "",
                "payment_mode": ph.get("payment_mode") or "",
                "net_amount": _to_f(ph.get("net_amount") if ph.get("net_amount") is not None else ph.get("total_amount")),
                "bill_date": _fmt_ist(ph.get("bill_date") or ph.get("created_date")),
                "item_count": len(meds),
            })

        adm_by_u = {}
        for a in adm_docs:
            u = str(a.get("uhid") or "").strip()
            ad_doc = str(a.get("admittingDoctor") or "").strip()
            rooms = a.get("room_details") if isinstance(a.get("room_details"), list) else []
            active_room = next((r for r in rooms if isinstance(r, dict) and r.get("is_roomActive")), rooms[-1] if rooms else {})
            adm_by_u.setdefault(u, []).append({
                "ipNumber": a.get("ipNumber") or "",
                "is_admitted": bool(a.get("is_admitted", False)),
                "is_discharged": bool(a.get("is_discharged", False)),
                "ward_status": a.get("ward_status") or "",
                "admissionDateTime": _fmt_ist(a.get("admissionDateTime")),
                "admittingDoctor": emp_map.get(ad_doc, ad_doc or "—"),
                "roomNo": active_room.get("roomNo") or "" if isinstance(active_room, dict) else "",
                "bedNo": active_room.get("bedNo") or "" if isinstance(active_room, dict) else "",
            })

        # Build final patient journey list
        result = []
        for u in uhid_list:
            p = patient_map.get(u, {})
            mhc_list = mhc_by_uhid.get(u, [])
            mhc_first = mhc_list[0] if mhc_list else {}
            full_name = " ".join(
                str(x).strip() for x in [p.get("salutation"), p.get("firstName"), p.get("lastName")] if x
            ).strip() or mhc_first.get("patient_name") or "Unknown"

            if search_uhid:
                sq = search_uhid.lower()
                phone_str = str(p.get("mobilePhone") or mhc_first.get("contact_number") or "").lower()
                if sq not in u.lower() and sq not in full_name.lower() and sq not in phone_str:
                    continue

            consults = consult_by_u.get(u, [])
            invests = invest_by_u.get(u, [])
            pharms = pharm_by_u.get(u, [])
            adms = adm_by_u.get(u, [])

            # Collect all doctors seen & all sections visited
            doctors_seen = []
            seen_doc_set = set()
            for c in consults:
                dn = c.get("doctor_name")
                if dn and dn != "—" and dn not in seen_doc_set:
                    seen_doc_set.add(dn)
                    doctors_seen.append(dn)
            for iv in invests:
                dn = iv.get("doctor_name")
                if dn and dn != "—" and dn not in seen_doc_set:
                    seen_doc_set.add(dn)
                    doctors_seen.append(dn)
            if p.get("doctorName") and p.get("doctorName") not in seen_doc_set:
                doctors_seen.append(p.get("doctorName"))

            sections_visited = sorted({sec for iv in invests for sec in (iv.get("sections") or [])})
            if pharms:
                sections_visited.append("PHARMACY")
            if adms:
                sections_visited.append("IP ADMISSION")

            total_invest_amt = sum(iv.get("finalPrice", 0.0) for iv in invests)
            total_consult_amt = sum(c.get("total_fees", 0.0) for c in consults)
            total_pharm_amt = sum(ph.get("net_amount", 0.0) for ph in pharms)

            addr_parts = [p.get("permanent_address"), p.get("area"), p.get("district"), p.get("state"), p.get("zipcode")]
            address = ", ".join(str(x).strip() for x in addr_parts if x and str(x).strip())

            from_ym = from_date_str[:7]
            to_ym = to_date_str[:7]
            first_mhc_date = first_mhc_date_by_uhid.get(u, "")
            first_mhc_ym = first_mhc_date[:7] if first_mhc_date else ""
            patient_type = "New" if (first_mhc_ym and from_ym <= first_mhc_ym <= to_ym) else "Old"

            result.append({
                "uhid": u,
                "patient_name": full_name,
                "patient_type": patient_type,
                "first_mhc_date": first_mhc_date,
                "age": p.get("age") if p.get("age") is not None else mhc_first.get("age"),
                "gender": p.get("gender") or mhc_first.get("gender") or "",
                "mobile": p.get("mobilePhone") or mhc_first.get("contact_number") or "",
                "address": address,
                "registration_date": p.get("registration_date") or mhc_first.get("registration_date") or "",
                "customer_type": p.get("customer_type") or "General",
                "referredBy": p.get("referredBy") or "",
                "source_of_visit": p.get("source_of_visit") or mhc_first.get("source") or "",
                "doctors_seen": doctors_seen,
                "sections_visited": sections_visited,
                "converted_to_ip": len(adms) > 0,
                "is_currently_admitted": any(a.get("is_admitted") for a in adms),
                "admissions": adms,
                "mhc_registrations": mhc_list,
                "consultations": consults,
                "investigations": invests,
                "pharmacy_bills": pharms,
                "totals": {
                    "consultations": round(total_consult_amt, 2),
                    "investigations": round(total_invest_amt, 2),
                    "pharmacy": round(total_pharm_amt, 2),
                    "grand_total": round(total_consult_amt + total_invest_amt + total_pharm_amt, 2),
                },
            })

        new_patients_count = sum(1 for r in result if r.get("patient_type") == "New")
        old_patients_count = sum(1 for r in result if r.get("patient_type") == "Old")

        return Response({
            "success": True,
            "count": len(result),
            "summary": {
                "total_patients": len(result),
                "new_patients": new_patients_count,
                "old_patients": old_patients_count,
            },
            "from_date": from_date_str[:10],
            "to_date": to_date_str[:10],
            "data": result,
        }, status=status.HTTP_200_OK)

    except Exception as e:
        traceback.print_exc()
        return Response({"success": False, "error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

