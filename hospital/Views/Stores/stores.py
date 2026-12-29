import json
import re
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework import status
from .models import (
    ItemMaster, Department, Group, Category, GroupType, Rack, Shelf, storesGRN, storesIntent, cathlabIntent,
    Stores_LabApprovedItem, Stores_LabUsedQtyDetail, GeneralStoreVendor, VendingMachineSale,
    StoresPurchaseOrder, StoresPurchaseReturn, StoresIndentReturn, ItemOpeningStockLog,
    StoresIntentDepartmentApproval, LabItemRequirement
)
from .serializer import (
    ItemMasterSerializer, DepartmentSerializer, 
    GroupSerializer, CategorySerializer, GroupTypeSerializer, RackSerializer, ShelfSerializer,
    StoresGRNSerializer, StoresIntentSerializer, CathLabIntentSerializer, get_employee_map_for_grns, get_department_map_for_grns,
    get_department_candidates,
    Stores_LabApprovedItemSerializer, Stores_LabUsedQtyDetailSerializer, GeneralStoreVendorSerializer,
    VendingMachineSaleSerializer, StoresPurchaseOrderSerializer, StoresPurchaseReturnSerializer,
    StoresIndentReturnSerializer, ItemOpeningStockLogSerializer, get_lookup_maps,
    StoresIntentDepartmentApprovalSerializer, LabItemRequirementSerializer
)
from django.db.models import Q
from django.shortcuts import get_object_or_404
from datetime import datetime, timedelta, date
from pyauth.auth import HasRoleAndDataPermission
from ..dbcollection import department_collection, stores_intent_dept_approval_collection, hms_db
from django.utils import timezone

def get_financial_year_string():
    now = datetime.now()
    if now.month <= 3:
        return f"{(now.year - 1) % 100:02d}{now.year % 100:02d}"
    else:
        return f"{now.year % 100:02d}{(now.year + 1) % 100:02d}"

def generate_custom_id(model_class, id_field_name, prefix, sequence_length):
    fy_str = get_financial_year_string()
    base_prefix = f"{prefix}{fy_str}"
    exact_pattern = f"^{re.escape(base_prefix)}\\d{{{sequence_length}}}$"
    try:
        from ..dbcollection import hms_db
        col_name = model_class._meta.db_table
        col = hms_db[col_name]
        last_doc = col.find_one(
            {id_field_name: {'$regex': exact_pattern}},
            sort=[(id_field_name, -1)]
        )
        max_seq = 0
        if last_doc:
            val = str(last_doc.get(id_field_name, ''))
            rem = val[len(base_prefix):]
            if rem.isdigit() and len(rem) == sequence_length:
                max_seq = int(rem)
        new_sequence = max_seq + 1
        new_id = f"{base_prefix}{str(new_sequence).zfill(sequence_length)}"
        while col.find_one({id_field_name: new_id}):
            new_sequence += 1
            new_id = f"{base_prefix}{str(new_sequence).zfill(sequence_length)}"
        return new_id
    except Exception:
        last_records = model_class.objects.filter(**{f"{id_field_name}__startswith": base_prefix}).order_by('-created_date')
        max_seq = 0
        for rec in last_records:
            last_id = str(getattr(rec, id_field_name, '') or '')
            rem = last_id[len(base_prefix):]
            if rem.isdigit() and len(rem) == sequence_length:
                max_seq = max(max_seq, int(rem))
        new_sequence = max_seq + 1
        return f"{base_prefix}{new_sequence:0{sequence_length}d}"

def generate_custom_id_without_fy(model_class, id_field_name, prefix, sequence_length):
    base_prefix = f"{prefix}"
    try:
        from ..dbcollection import hms_db
        col_name = model_class._meta.db_table
        col = hms_db[col_name]
        import re as _re
        last_doc = col.find_one(
            {id_field_name: {'$regex': f'^{_re.escape(base_prefix)}'}},
            sort=[(id_field_name, -1)]
        )
        max_seq = 0
        if last_doc:
            val = str(last_doc.get(id_field_name, ''))
            rem = val[len(base_prefix):]
            if rem.isdigit():
                max_seq = int(rem)
        new_sequence = max_seq + 1
        new_id = f"{base_prefix}{str(new_sequence).zfill(sequence_length)}"
        while col.find_one({id_field_name: new_id}):
            new_sequence += 1
            new_id = f"{base_prefix}{str(new_sequence).zfill(sequence_length)}"
        return new_id
    except Exception:
        last_record = model_class.objects.filter(**{f"{id_field_name}__startswith": base_prefix}).order_by('-created_date').first()
        if last_record:
            last_id = getattr(last_record, id_field_name)
            try:
                last_sequence = int(last_id.replace(base_prefix, ''))
                new_sequence = last_sequence + 1
            except ValueError:
                new_sequence = 1
        else:
            new_sequence = 1
        return f"{base_prefix}{new_sequence:0{sequence_length}d}"

# --- Item Master Views ---

def get_employee_name_map():
    """
    Build employeeId -> employeeName mapping from Global.backend_diagnostics_profile.
    """
    try:
        from ..dbcollection import profile_collection
        emp_map = {}
        for p in profile_collection.find({}, {"employeeId": 1, "employeeName": 1, "name": 1, "_id": 1}):
            eid = str(p.get("employeeId") or p.get("_id") or "").strip()
            name = str(p.get("employeeName") or p.get("name") or "").strip()
            if eid and name:
                emp_map[eid] = name
        return emp_map
    except Exception as e:
        print(f"Error building employee_name_map: {e}")
        return {}


@api_view(['GET', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def item_master_list_create(request):
    employee_id  = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')
    
    if request.method == 'GET':
        search = request.query_params.get('search') or request.GET.get('search')
        dept = request.query_params.get('department') or request.GET.get('department')
        cat = request.query_params.get('category') or request.GET.get('category')
        grp = request.query_params.get('group') or request.GET.get('group')
        
        try:
            from ..dbcollection import hms_db, department_collection
            from bson import Decimal128
            import re

            col = hms_db['hospital_itemmaster']
            mongo_q = {"is_active": True}

            if search:
                s_str = str(search).strip()
                escaped = re.escape(s_str)
                mongo_q["$or"] = [
                    {"itemName": {"$regex": escaped, "$options": "i"}},
                    {"item_id": {"$regex": escaped, "$options": "i"}},
                    {"hsn": {"$regex": escaped, "$options": "i"}},
                    {"barcode": {"$regex": escaped, "$options": "i"}}
                ]

            if dept:
                dept_str = str(dept).strip()
                target_d = dept_str.lower()
                dept_candidates = {dept_str}
                try:
                    # In-memory scan of the small department collection (~70 docs) is instantaneous and exact
                    for d_doc in department_collection.find({"is_active": True}):
                        d_code = str(d_doc.get('department_code') or '').strip().lower()
                        d_name = str(d_doc.get('department_name') or '').strip().lower()
                        d_id = str(d_doc.get('department_id') or '').strip().lower()
                        if target_d in (d_code, d_name, d_id):
                            for k in ('department_code', 'department_name', 'department_id'):
                                if d_doc.get(k):
                                    dept_candidates.add(str(d_doc[k]))
                            break
                except Exception:
                    pass
                mongo_q["department"] = {"$in": list(dept_candidates)}

            if cat:
                cat_str = str(cat).strip()
                cat_candidates = {cat_str}
                cat_obj = Category.objects.filter(Q(category_id=cat_str) | Q(category_name__iexact=cat_str)).first()
                if cat_obj:
                    if cat_obj.category_id: cat_candidates.add(str(cat_obj.category_id))
                    if cat_obj.category_name: cat_candidates.add(str(cat_obj.category_name))
                mongo_q["category"] = {"$in": list(cat_candidates)}

            if grp:
                grp_str = str(grp).strip()
                grp_candidates = {grp_str}
                grp_obj = Group.objects.filter(Q(group_id=grp_str) | Q(group_name__iexact=grp_str)).first()
                if grp_obj:
                    if grp_obj.group_id: grp_candidates.add(str(grp_obj.group_id))
                    if grp_obj.group_name: grp_candidates.add(str(grp_obj.group_name))
                mongo_q["group"] = {"$in": list(grp_candidates)}

            # Lean projection of required item fields for high-speed transmission
            item_projection = {
                'item_id': 1, 'itemName': 1, 'department': 1, 'department_code': 1,
                'department_name': 1, 'category': 1, 'group': 1, 'group_type': 1,
                'hsn': 1, 'hsn_code': 1, 'total_quantity': 1, 'approved_quantity': 1,
                'opening_stock': 1, 'stockReorderLevel': 1,
                'unit_price': 1, 'rate': 1, 'mrp': 1, 'tax': 1, 'ved_category': 1,
                'abc_category': 1, 'is_VM': 1, 'barcode': 1
            }
            # Fetch directly with index then sort in Python memory (avoids slow Mongo sort stage)
            raw_items = list(col.find(mongo_q, item_projection))

            serialized_items = []
            for item in raw_items:
                doc_id = str(item.pop('_id', ''))
                item['id'] = str(item.get('item_id') or doc_id)
                item['_id'] = doc_id
                for k, v in list(item.items()):
                    if isinstance(v, Decimal128):
                        item[k] = float(str(v))
                    elif hasattr(v, 'isoformat'):
                        item[k] = v.isoformat()
                # Defaults
                if 'unit_price' not in item or item['unit_price'] is None:
                    item['unit_price'] = 0.0
                if 'ved_category' not in item or not item['ved_category']:
                    item['ved_category'] = 'D'
                if 'abc_category' not in item or not item['abc_category']:
                    item['abc_category'] = 'C'
                if 'is_VM' not in item:
                    item['is_VM'] = False
                serialized_items.append(item)

            # Sort alphabetically (A to Z) case-insensitive
            serialized_items.sort(key=lambda x: (x.get('itemName') or '').lower())
            return Response(serialized_items)

        except Exception as fast_err:
            print(f"Fallback to ORM for item_master: {fast_err}")
            items = ItemMaster.objects.filter(is_active__in=[True])
            if search:
                items = items.filter(Q(itemName__icontains=search) | Q(item_id__icontains=search) | Q(hsn__icontains=search) | Q(barcode__icontains=search))
            if dept:
                dept_str = str(dept).strip()
                items = items.filter(Q(department=dept_str) | Q(department__iexact=dept_str))
            if cat:
                cat_str = str(cat).strip()
                items = items.filter(Q(category=cat_str) | Q(category__iexact=cat_str))
            if grp:
                grp_str = str(grp).strip()
                items = items.filter(Q(group=grp_str) | Q(group__iexact=grp_str))
            items = items.order_by('itemName')
            serializer = ItemMasterSerializer(items, many=True)
            return Response(serializer.data)

    elif request.method == 'POST':
        data = request.data.copy()
        if not data.get('item_id'):
            data['item_id'] = generate_custom_id(ItemMaster, 'item_id', 'ITM', 7)

        data['created_by'] = employee_id
        data['branch_code'] = branch_code
        data['outlet_code'] = outlet_code
        data['hospital_code'] = hospital_code

        opening_stock_val = data.get('opening_stock')
        remark_val = data.get('remark') or data.get('opening_stock_remark') or ''

        serializer = ItemMasterSerializer(data=data)
        if serializer.is_valid():
            created_item = serializer.save()
            try:
                op_stock = float(opening_stock_val) if opening_stock_val not in (None, '') else 0.0
            except (ValueError, TypeError):
                op_stock = 0.0

            if op_stock > 0 or remark_val:
                try:
                    log_id = generate_custom_id_without_fy(ItemOpeningStockLog, 'log_id', 'OSL', 6)
                    ItemOpeningStockLog.objects.create(
                        log_id=log_id,
                        item_id=created_item.item_id,
                        item_name=created_item.itemName,
                        opening_stock=op_stock,
                        previous_opening_stock=0.00,
                        remark=remark_val,
                        department=created_item.department,
                        group=created_item.group,
                        category=created_item.category,
                        action_type='INITIAL',
                        created_by=employee_id,
                        branch_code=branch_code,
                        outlet_code=outlet_code,
                        hospital_code=hospital_code,
                        is_active=True
                    )
                except Exception as log_err:
                    print(f"Error creating ItemOpeningStockLog on create: {log_err}")

            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

@api_view(['GET', 'PATCH', 'DELETE'])
@permission_classes([HasRoleAndDataPermission])
def item_master_detail(request, pk):
    employee_id  = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')
    
    try:
        item = ItemMaster.objects.filter(pk=pk, is_active__in=[True]).first()
        if not item:
            return Response({"error": "Item not found or already deleted"}, status=status.HTTP_404_NOT_FOUND)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    if request.method == 'GET':
        serializer = ItemMasterSerializer(item)
        return Response(serializer.data)

    elif request.method == 'PATCH':
        data = request.data.copy()
        data['lastmodified_by'] = employee_id
        data['branch_code'] = branch_code
        data['outlet_code'] = outlet_code
        data['hospital_code'] = hospital_code

        if data.get('unit_price') is None or data.get('unit_price') == '':
            data['unit_price'] = 0.00
        if data.get('ved_category') is None or data.get('ved_category') == '':
            data['ved_category'] = 'D'
        if data.get('abc_category') is None or data.get('abc_category') == '':
            data['abc_category'] = 'C'
        if 'is_VM' in data:
            data['is_VM'] = bool(data.get('is_VM'))

        prev_opening_stock = safe_float(item.opening_stock, 0.0)
        has_opening_stock_in_req = 'opening_stock' in data
        remark_val = data.get('remark') or data.get('opening_stock_remark') or ''
        
        serializer = ItemMasterSerializer(item, data=data, partial=True)
        if serializer.is_valid():
            updated_item = serializer.save()

            if has_opening_stock_in_req or remark_val:
                try:
                    new_opening_stock = safe_float(updated_item.opening_stock, 0.0)
                    if abs(new_opening_stock - prev_opening_stock) > 0.0001 or remark_val:
                        log_id = generate_custom_id_without_fy(ItemOpeningStockLog, 'log_id', 'OSL', 6)
                        ItemOpeningStockLog.objects.create(
                            log_id=log_id,
                            item_id=updated_item.item_id,
                            item_name=updated_item.itemName,
                            opening_stock=new_opening_stock,
                            previous_opening_stock=prev_opening_stock,
                            remark=remark_val,
                            department=updated_item.department,
                            group=updated_item.group,
                            category=updated_item.category,
                            action_type='UPDATE' if prev_opening_stock > 0 else 'INITIAL',
                            created_by=employee_id,
                            branch_code=branch_code,
                            outlet_code=outlet_code,
                            hospital_code=hospital_code,
                            is_active=True
                        )
                except Exception as log_err:
                    print(f"Error creating ItemOpeningStockLog on update: {log_err}")

            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    elif request.method == 'DELETE':
        item.is_active = False
        item.save()
        return Response({"message": "Item soft deleted successfully"}, status=status.HTTP_204_NO_CONTENT)

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def item_price_history(request, item_id):
    employee_id  = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')

    try:
        import json
        from ..dbcollection import hms_db
        from datetime import datetime, date

        from_date_str = request.query_params.get('from_date') or request.GET.get('from_date')
        to_date_str = request.query_params.get('to_date') or request.GET.get('to_date')

        item_id_str = str(item_id).strip()
        id_queries = [
            {'items.item_id': item_id_str},
            {'items.id': item_id_str},
            {'items.itemId': item_id_str},
        ]
        if item_id_str.isdigit():
            id_queries.append({'items.item_id': int(item_id_str)})
            id_queries.append({'items.id': int(item_id_str)})

        query = {
            'is_active': {'$ne': False},
            '$or': id_queries
        }

        if from_date_str:
            try:
                from_d = datetime.strptime(from_date_str, "%Y-%m-%d")
                query.setdefault('date', {})['$gte'] = from_d
            except Exception:
                pass

        if to_date_str:
            try:
                to_d = datetime.strptime(to_date_str, "%Y-%m-%d")
                query.setdefault('date', {})['$lte'] = to_d
            except Exception:
                pass

        cursor = hms_db['hospital_storesgrn'].find(
            query,
            {'grn_number': 1, 'date': 1, 'vendor_id': 1, 'vendor_name': 1, 'supplier': 1, 'supplier_name': 1, 'items': 1}
        ).sort('date', -1).limit(250)

        grn_docs = list(cursor)

        # Build vendor lookup from hospital_generalstorevendor and hospital_vendor for any missing vendor_name
        missing_vids = set()
        for grn in grn_docs:
            v_name = str(grn.get('vendor_name') or grn.get('supplier_name') or '').strip()
            vid = str(grn.get('vendor_id') or grn.get('supplier') or '').strip()
            if not v_name and vid:
                missing_vids.add(vid)

        vendor_name_map = {}
        if missing_vids:
            vid_list = list(missing_vids)
            for col_name in ('hospital_generalstorevendor', 'hospital_vendor', 'hospital_velavan_vendors'):
                for vdoc in hms_db[col_name].find(
                    {'$or': [{'vendor_id': {'$in': vid_list}}, {'vendor_code': {'$in': vid_list}}]},
                    {'vendor_id': 1, 'vendor_code': 1, 'name': 1, 'vendor_name': 1}
                ):
                    vname = str(vdoc.get('name') or vdoc.get('vendor_name') or '').strip()
                    if not vname:
                        continue
                    for key_field in ('vendor_id', 'vendor_code'):
                        k = str(vdoc.get(key_field) or '').strip()
                        if k and k not in vendor_name_map:
                            vendor_name_map[k] = vname

        def _safe_float(val, default=0.0):
            if val is None or val == '':
                return default
            try:
                return float(str(val))
            except (ValueError, TypeError):
                return default

        history = []
        for grn in grn_docs:
            items = grn.get('items', [])
            if isinstance(items, str):
                try:
                    items = json.loads(items)
                except Exception:
                    items = []
            if isinstance(items, list):
                vid = str(grn.get('vendor_id') or grn.get('supplier') or '').strip()
                resolved_vname = (
                    str(grn.get('vendor_name') or grn.get('supplier_name') or '').strip()
                    or vendor_name_map.get(vid)
                    or vid
                )
                for itm in items:
                    if not isinstance(itm, dict):
                        continue
                    i_id = str(itm.get('item_id') or itm.get('id') or itm.get('itemId') or '').strip()
                    if i_id == item_id_str:
                        rate_val = (
                            itm.get('purchaseCost')
                            if itm.get('purchaseCost') not in (None, '', 0, '0')
                            else None
                        )
                        if rate_val is None:
                            for k in ('unitPrice', 'rate', 'purchase_price', 'unit_price', 'price', 'net_amount'):
                                v = itm.get(k)
                                if v not in (None, '', 0, '0'):
                                    rate_val = v
                                    break
                        if rate_val is not None:
                            rate = _safe_float(rate_val, None)
                            if rate is None:
                                continue
                            g_date = grn.get('date')
                            if isinstance(g_date, (datetime, date)):
                                date_str = g_date.strftime("%Y-%m-%d")
                            elif g_date:
                                date_str = str(g_date)[:10]
                            else:
                                date_str = None

                            qty_val = _safe_float(itm.get('quantity') or 0, 0)
                            history.append({
                                "grn_number": grn.get('grn_number'),
                                "date": date_str,
                                "vendor_id": vid,
                                "vendor_name": resolved_vname,
                                "rate": round(rate, 2),
                                "quantity": int(qty_val) if qty_val.is_integer() else round(qty_val, 2)
                            })

        history.sort(key=lambda h: h.get('date') or '', reverse=True)

        if not history:
            return Response({"history": [], "lowest": 0, "highest": 0, "average": 0})

        rates = [h['rate'] for h in history if h['rate'] > 0]
        return Response({
            "history": history,
            "lowest": round(min(rates), 2) if rates else 0,
            "highest": round(max(rates), 2) if rates else 0,
            "average": round(sum(rates) / len(rates), 2) if rates else 0,
        })

    except Exception as e:
        print("Error in item_price_history:", str(e))
        return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

# --- Department Views ---
def serialize_doc(doc):
    """Convert MongoDB document to JSON serializable with both department_id and department_code"""
    doc['_id'] = str(doc['_id'])
    code = doc.get('department_code') or doc.get('department_id') or str(doc.get('_id'))
    if not doc.get('department_id'):
        doc['department_id'] = code
    if not doc.get('department_code'):
        doc['department_code'] = code
    doc['id'] = doc.get('department_id')
    return doc


@api_view(['GET', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def department_list_create(request):

    employee_id = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')

    # ✅ GET → Fetch all active departments (both Store Department model and Global department_collection)
    if request.method == 'GET':
        dept_list = []
        seen_keys = set()

        # 1. Primary: Department model (hospital_department) where stores items are linked
        for dept in Department.objects.filter(is_active__in=[True]).order_by('-created_date'):
            d_id = getattr(dept, 'department_id', None)
            d_name = getattr(dept, 'department_name', None)
            if d_id and d_name:
                key = (str(d_id).strip().lower(), str(d_name).strip().lower())
                if key not in seen_keys:
                    seen_keys.add(key)
                    dept_list.append({
                        'id': d_id,
                        'department_id': d_id,
                        'department_code': d_id,
                        'department_name': d_name,
                        'is_active': bool(getattr(dept, 'is_active', True)),
                        'created_date': dept.created_date.isoformat() if getattr(dept, 'created_date', None) else None
                    })

        # 2. Secondary: Global department_collection if not already present
        try:
            departments = list(
                department_collection.find(
                    {"is_active": True}
                ).sort("created_date", -1)
            )
            for doc in departments:
                d_id = doc.get('department_code') or doc.get('department_id') or str(doc.get('_id'))
                d_name = doc.get('department_name')
                if d_id and d_name:
                    name_key = str(d_name).strip().lower()
                    if name_key not in [k[1] for k in seen_keys]:
                        seen_keys.add((str(d_id).strip().lower(), name_key))
                        dept_list.append({
                            'id': d_id,
                            'department_id': d_id,
                            'department_code': d_id,
                            'department_name': d_name,
                            'is_active': bool(doc.get('is_active', True)),
                            'created_date': doc.get('created_date').isoformat() if hasattr(doc.get('created_date'), 'isoformat') else str(doc.get('created_date') or '')
                        })
        except Exception:
            pass

        dept_list.sort(key=lambda x: str(x.get('department_name', '')).lower())
        return Response(dept_list)

    # ✅ POST → Insert new department
    elif request.method == 'POST':
        data = request.data.copy()
        dept_name = data.get('department_name')
        if not data.get('department_id'):
            data['department_id'] = generate_custom_id_without_fy(Department, 'department_id', 'DPT', 5)
        dept_id = data.get('department_id')
        data['department_code'] = data.get('department_code') or dept_id

        data['created_by'] = employee_id
        data['branch_code'] = branch_code
        data['outlet_code'] = outlet_code
        data['hospital_code'] = hospital_code
        data['is_active'] = True

        # Save to Department model
        try:
            Department.objects.create(
                department_id=dept_id,
                department_name=dept_name,
                is_active=True,
                created_by=employee_id,
                branch_code=branch_code,
                outlet_code=outlet_code,
                hospital_code=hospital_code
            )
        except Exception:
            pass

        # Also insert into department_collection
        try:
            data['created_date'] = timezone.now().isoformat()
            department_collection.insert_one(dict(data))
        except Exception:
            pass

        return Response({
            'id': dept_id,
            'department_id': dept_id,
            'department_code': dept_id,
            'department_name': dept_name,
            'is_active': True
        }, status=status.HTTP_201_CREATED)

@api_view(['GET', 'PATCH', 'DELETE'])
@permission_classes([HasRoleAndDataPermission])
def department_detail(request, pk):
    employee_id  = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')
    
    try:
        item = Department.objects.filter(Q(department_id=pk) | Q(department_id__iexact=pk) | Q(department_name__iexact=pk), is_active__in=[True]).first()
        if not item:
            # Check in department_collection
            from bson import ObjectId
            q = {"$or": [{"department_code": pk}, {"department_name": pk}]}
            if ObjectId.is_valid(pk):
                q["$or"].append({"_id": ObjectId(pk)})
            doc = department_collection.find_one(q)
            if not doc:
                return Response({"error": "Department not found or already deleted"}, status=status.HTTP_404_NOT_FOUND)
            if request.method == 'GET':
                return Response(serialize_doc(doc))
            elif request.method == 'PATCH':
                data = request.data.copy()
                data['lastmodified_by'] = employee_id
                data['lastmodified_date'] = timezone.now().isoformat()
                department_collection.update_one({"_id": doc["_id"]}, {"$set": dict(data)})
                updated = department_collection.find_one({"_id": doc["_id"]})
                return Response(serialize_doc(updated))
            elif request.method == 'DELETE':
                department_collection.update_one({"_id": doc["_id"]}, {"$set": {"is_active": False, "lastmodified_by": employee_id}})
                return Response({"message": "Department soft deleted successfully"}, status=status.HTTP_204_NO_CONTENT)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    if request.method == 'GET':
        serializer = DepartmentSerializer(item)
        return Response(serializer.data)

    elif request.method == 'PATCH':
        data = request.data.copy()
        data['lastmodified_by'] = employee_id
        data['branch_code'] = branch_code
        data['outlet_code'] = outlet_code

        serializer = DepartmentSerializer(item, data=data, partial=True)
        if serializer.is_valid():
            serializer.save()
            try:
                department_collection.update_one(
                    {"department_code": item.department_id},
                    {"$set": {"department_name": item.department_name, "lastmodified_by": employee_id}}
                )
            except Exception:
                pass
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    elif request.method == 'DELETE':
        item.is_active = False
        item.lastmodified_by = employee_id
        item.save()
        try:
            department_collection.update_one(
                {"department_code": item.department_id},
                {"$set": {"is_active": False, "lastmodified_by": employee_id}}
            )
        except Exception:
            pass
        return Response({"message": "Department soft deleted successfully"}, status=status.HTTP_204_NO_CONTENT)

# --- Group Views ---
@api_view(['GET', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def group_list_create(request):
    employee_id  = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')
    
    if request.method == 'GET':
        try:
            from ..dbcollection import hms_db
            from bson import Decimal128
            g_col = hms_db['hospital_group']
            raw_groups = list(g_col.find({"is_active": True}))
            serialized_groups = []
            for g in raw_groups:
                doc_id = str(g.pop('_id', ''))
                g['id'] = str(g.get('group_id') or doc_id)
                g['_id'] = doc_id
                for k, val in list(g.items()):
                    if isinstance(val, Decimal128):
                        g[k] = float(str(val))
                    elif hasattr(val, 'isoformat'):
                        g[k] = val.isoformat()
                serialized_groups.append(g)
            serialized_groups.sort(key=lambda x: str(x.get('created_date') or ''), reverse=True)
            return Response(serialized_groups)
        except Exception as fast_g_err:
            print(f"Fallback to ORM for group: {fast_g_err}")
            items = Group.objects.filter(is_active__in=[True]).order_by('-created_date')
            serializer = GroupSerializer(items, many=True)
            return Response(serializer.data)

    elif request.method == 'POST':
        data = request.data.copy()
        if not data.get('group_id'):
            data['group_id'] = generate_custom_id_without_fy(Group, 'group_id', 'GRP', 5)

        data['created_by'] = employee_id
        data['branch_code'] = branch_code
        data['outlet_code'] = outlet_code

        serializer = GroupSerializer(data=data)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

@api_view(['GET', 'PATCH', 'DELETE'])
@permission_classes([HasRoleAndDataPermission])
def group_detail(request, pk):
    employee_id  = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')
    
    try:
        item = Group.objects.filter(pk=pk, is_active__in=[True]).first()
        if not item:
            return Response({"error": "Group not found or already deleted"}, status=status.HTTP_404_NOT_FOUND)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    if request.method == 'GET':
        serializer = GroupSerializer(item)
        return Response(serializer.data)

    elif request.method == 'PATCH':
        data = request.data.copy()

        data['lastmodified_by'] = employee_id
        data['branch_code'] = branch_code
        data['outlet_code'] = outlet_code

        serializer = GroupSerializer(item, data=data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    elif request.method == 'DELETE':
        item.is_active = False
        item.save()
        return Response({"message": "Group soft deleted successfully"}, status=status.HTTP_204_NO_CONTENT)

# --- Category Views ---
@api_view(['GET', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def category_list_create(request):
    employee_id  = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')
    
    if request.method == 'GET':
        try:
            from ..dbcollection import hms_db
            from bson import Decimal128
            c_col = hms_db['hospital_category']
            raw_cats = list(c_col.find({"is_active": True}))
            serialized_cats = []
            for c in raw_cats:
                doc_id = str(c.pop('_id', ''))
                c['id'] = str(c.get('category_id') or doc_id)
                c['_id'] = doc_id
                for k, val in list(c.items()):
                    if isinstance(val, Decimal128):
                        c[k] = float(str(val))
                    elif hasattr(val, 'isoformat'):
                        c[k] = val.isoformat()
                serialized_cats.append(c)
            serialized_cats.sort(key=lambda x: str(x.get('created_date') or ''), reverse=True)
            return Response(serialized_cats)
        except Exception as fast_c_err:
            print(f"Fallback to ORM for category: {fast_c_err}")
            items = Category.objects.filter(is_active__in=[True]).order_by('-created_date')
            serializer = CategorySerializer(items, many=True)
            return Response(serializer.data)

    elif request.method == 'POST':
        data = request.data.copy()
        if not data.get('category_id'):
            data['category_id'] = generate_custom_id_without_fy(Category, 'category_id', 'CAT', 5)

        data['created_by'] = employee_id
        data['branch_code'] = branch_code
        data['outlet_code'] = outlet_code
    
        serializer = CategorySerializer(data=data)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

@api_view(['GET', 'PATCH', 'DELETE'])
@permission_classes([HasRoleAndDataPermission])
def category_detail(request, pk):
    employee_id  = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')
    
    try:
        item = Category.objects.filter(pk=pk, is_active__in=[True]).first()
        if not item:
            return Response({"error": "Category not found or already deleted"}, status=status.HTTP_404_NOT_FOUND)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    if request.method == 'GET':
        serializer = CategorySerializer(item)
        return Response(serializer.data)

    elif request.method == 'PATCH':
        data = request.data.copy()

        data['lastmodified_by'] = employee_id
        data['branch_code'] = branch_code
        data['outlet_code'] = outlet_code

        serializer = CategorySerializer(item, data=data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    elif request.method == 'DELETE':
        item.is_active = False
        item.save()
        return Response({"message": "Category soft deleted successfully"}, status=status.HTTP_204_NO_CONTENT)

# --- Group Type Views ---
@api_view(['GET', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def group_type_list_create(request):
    employee_id  = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')
    
    if request.method == 'GET':
        try:
            from ..dbcollection import hms_db
            from bson import Decimal128
            gt_col = hms_db['hospital_grouptype']
            raw_grpts = list(gt_col.find({"is_active": True}))
            serialized_grpts = []
            for gt in raw_grpts:
                doc_id = str(gt.pop('_id', ''))
                gt['id'] = str(gt.get('group_type_id') or doc_id)
                gt['_id'] = doc_id
                for k, val in list(gt.items()):
                    if isinstance(val, Decimal128):
                        gt[k] = float(str(val))
                    elif hasattr(val, 'isoformat'):
                        gt[k] = val.isoformat()
                serialized_grpts.append(gt)
            serialized_grpts.sort(key=lambda x: str(x.get('created_date') or ''), reverse=True)
            return Response(serialized_grpts)
        except Exception as fast_gt_err:
            print(f"Fallback to ORM for group_type: {fast_gt_err}")
            items = GroupType.objects.filter(is_active__in=[True]).order_by('-created_date')
            serializer = GroupTypeSerializer(items, many=True)
            return Response(serializer.data)

    elif request.method == 'POST':
        data = request.data.copy()
        if not data.get('group_type_id'):
            data['group_type_id'] = generate_custom_id_without_fy(GroupType, 'group_type_id', 'GRPT', 5)

        data['created_by'] = employee_id
        data['branch_code'] = branch_code
        data['outlet_code'] = outlet_code

        serializer = GroupTypeSerializer(data=data)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

@api_view(['GET', 'PATCH', 'DELETE'])
@permission_classes([HasRoleAndDataPermission])
def group_type_detail(request, pk):
    print("auth-user-id", request.data.get('auth-user-id'))
    employee_id  = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')
    
    try:
        item = GroupType.objects.filter(pk=pk, is_active__in=[True]).first()
        if not item:
            return Response({"error": "GroupType not found or already deleted"}, status=status.HTTP_404_NOT_FOUND)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    if request.method == 'GET':
        serializer = GroupTypeSerializer(item)
        return Response(serializer.data)

    elif request.method == 'PATCH':
        data = request.data.copy()

        data['lastmodified_by'] = employee_id
        data['branch_code'] = branch_code
        data['outlet_code'] = outlet_code

        serializer = GroupTypeSerializer(item, data=data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    elif request.method == 'DELETE':
        item.is_active = False
        item.lastmodified_by = employee_id
        item.save()
        return Response({"message": "GroupType soft deleted successfully"}, status=status.HTTP_204_NO_CONTENT)


# --- Rack Views ---
@api_view(['GET', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def rack_master_list_create(request):
    employee_id  = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')
    
    if request.method == 'GET':
        items = Rack.objects.filter(is_active__in=[True]).order_by('rack_name')
        serializer = RackSerializer(items, many=True)
        return Response(serializer.data)

    elif request.method == 'POST':
        data = request.data.copy()
        if not data.get('rack_id'):
            data['rack_id'] = generate_custom_id_without_fy(Rack, 'rack_id', 'RCK', 4)

        data['created_by'] = employee_id
        data['branch_code'] = branch_code
        data['outlet_code'] = outlet_code

        serializer = RackSerializer(data=data)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['GET', 'PATCH', 'DELETE'])
@permission_classes([HasRoleAndDataPermission])
def rack_master_detail(request, pk):
    employee_id  = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')
    
    try:
        item = Rack.objects.filter(pk=pk, is_active__in=[True]).first()
        if not item:
            return Response({"error": "Rack not found or already deleted"}, status=status.HTTP_404_NOT_FOUND)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    if request.method == 'GET':
        serializer = RackSerializer(item)
        return Response(serializer.data)

    elif request.method == 'PATCH':
        data = request.data.copy()
        data['lastmodified_by'] = employee_id
        data['branch_code'] = branch_code
        data['outlet_code'] = outlet_code

        serializer = RackSerializer(item, data=data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    elif request.method == 'DELETE':
        item.is_active = False
        item.lastmodified_by = employee_id
        item.save()
        return Response({"message": "Rack soft deleted successfully"}, status=status.HTTP_204_NO_CONTENT)


# --- Shelf Views ---
@api_view(['GET', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def shelf_master_list_create(request):
    employee_id  = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')
    
    if request.method == 'GET':
        rack_id = request.query_params.get('rack_id')
        queryset = Shelf.objects.filter(is_active__in=[True])
        if rack_id:
            queryset = queryset.filter(rack_id=rack_id)
        items = queryset.order_by('shelf_name')
        serializer = ShelfSerializer(items, many=True)
        return Response(serializer.data)

    elif request.method == 'POST':
        data = request.data.copy()
        if not data.get('shelf_id'):
            data['shelf_id'] = generate_custom_id_without_fy(Shelf, 'shelf_id', 'SHF', 4)

        data['created_by'] = employee_id
        data['branch_code'] = branch_code
        data['outlet_code'] = outlet_code

        serializer = ShelfSerializer(data=data)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['GET', 'PATCH', 'DELETE'])
@permission_classes([HasRoleAndDataPermission])
def shelf_master_detail(request, pk):
    employee_id  = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')
    
    try:
        item = Shelf.objects.filter(pk=pk, is_active__in=[True]).first()
        if not item:
            return Response({"error": "Shelf not found or already deleted"}, status=status.HTTP_404_NOT_FOUND)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    if request.method == 'GET':
        serializer = ShelfSerializer(item)
        return Response(serializer.data)

    elif request.method == 'PATCH':
        data = request.data.copy()
        data['lastmodified_by'] = employee_id
        data['branch_code'] = branch_code
        data['outlet_code'] = outlet_code

        serializer = ShelfSerializer(item, data=data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    elif request.method == 'DELETE':
        item.is_active = False
        item.lastmodified_by = employee_id
        item.save()
        return Response({"message": "Shelf soft deleted successfully"}, status=status.HTTP_204_NO_CONTENT)


def _grn_matches_purchase_category(grn, purchase_category):
    pc_filter = str(purchase_category or '').strip().lower()
    if not pc_filter or pc_filter == 'all':
        return True
    grn_pc = str(getattr(grn, 'purchase_category', '') or '').strip().lower()
    grn_pm = str(getattr(grn, 'payment_mode', '') or '').strip().lower()
    if grn_pc:
        return grn_pc == pc_filter
    if pc_filter == 'cash':
        return grn_pm == 'cash'
    if pc_filter == 'credit':
        return grn_pm != 'cash'
    return False


def _find_duplicate_stores_grn_invoice(vendor_id, invoice_no, exclude_grn_number=None):
    """Returns existing active, non-cancelled GRN number if the same vendor + invoice_no already exists."""
    vid = str(vendor_id or '').strip()
    inv_no = str(invoice_no or '').strip()
    if not vid or not inv_no:
        return None
    from ..dbcollection import hms_db
    query = {
        "vendor_id": vid,
        "invoice_no": {"$regex": f"^{re.escape(inv_no)}$", "$options": "i"},
        "is_active": {"$ne": False},
        "is_cancelled": {"$ne": True},
    }
    if exclude_grn_number:
        query["grn_number"] = {"$ne": str(exclude_grn_number).strip()}
    existing = hms_db['hospital_storesgrn'].find_one(query, {"grn_number": 1, "_id": 0})
    return (existing.get("grn_number") or "Existing GRN") if existing else None


# --- Stores GRN Views ---
@api_view(['GET', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def stores_grn_list_create(request):
    employee_id  = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')
    
    if request.method == 'GET':
        from_date = request.query_params.get('from_date') or request.GET.get('from_date')
        to_date = request.query_params.get('to_date') or request.GET.get('to_date')
        department = request.query_params.get('department') or request.GET.get('department')

        queryset = storesGRN.objects.filter(is_active__in=[True]).order_by('-created_date')
        
        if from_date and to_date:
            try:
                f_d = datetime.strptime(str(from_date).strip(), '%Y-%m-%d').date()
                t_d = datetime.strptime(str(to_date).strip(), '%Y-%m-%d').date()
                queryset = queryset.filter(date__gte=f_d, date__lte=t_d)
            except Exception:
                queryset = queryset.filter(date__range=[from_date, to_date])
        elif from_date:
            try:
                f_d = datetime.strptime(str(from_date).strip(), '%Y-%m-%d').date()
                queryset = queryset.filter(date__gte=f_d)
            except Exception:
                queryset = queryset.filter(date__gte=from_date)
        elif to_date:
            try:
                t_d = datetime.strptime(str(to_date).strip(), '%Y-%m-%d').date()
                queryset = queryset.filter(date__lte=t_d)
            except Exception:
                queryset = queryset.filter(date__lte=to_date)

        if department:
            dept_cands = get_department_candidates(department)
            queryset = queryset.filter(department__in=list(dept_cands))

        category = request.query_params.get('category') or request.GET.get('category') or request.query_params.get('purchase_category') or request.GET.get('purchase_category')
        if category and str(category).strip().upper() != 'ALL':
            queryset = [g for g in queryset if _grn_matches_purchase_category(g, category)]

        # Single GRN details lookup by GRN number (fast targeted fetch)
        grn_number = request.query_params.get('grn_number') or request.GET.get('grn_number')
        if grn_number:
            import urllib.parse
            clean_grn = urllib.parse.unquote(str(grn_number)).strip()
            grn_obj = storesGRN.objects.filter(grn_number=clean_grn, is_active__in=[True]).first()
            if not grn_obj:
                grn_obj = storesGRN.objects.filter(grn_number__iexact=clean_grn, is_active__in=[True]).first()
            if not grn_obj:
                return Response({"error": "GRN not found"}, status=status.HTTP_404_NOT_FOUND)
            emp_map = get_employee_map_for_grns([grn_obj])
            dept_map = get_department_map_for_grns([grn_obj])
            serializer = StoresGRNSerializer(grn_obj, context={'employee_map': emp_map, 'department_map': dept_map})
            return Response(serializer.data)

        # Fast lightweight response for GRN numbers dropdown
        only_numbers = (
            request.query_params.get('only_numbers') or 
            request.query_params.get('summary_only') or 
            request.query_params.get('only_grn_numbers') or 
            request.GET.get('only_numbers')
        )
        if only_numbers:
            search_q = (
                request.query_params.get('search') or
                request.GET.get('search') or
                request.query_params.get('q') or ''
            ).strip()
            limit_raw = (request.query_params.get('limit') or request.GET.get('limit') or '100').strip().lower()
            if search_q:
                if isinstance(queryset, list):
                    sq_l = search_q.lower()
                    queryset = [
                        g for g in queryset
                        if sq_l in str(getattr(g, 'grn_number', '') or '').lower()
                        or sq_l in str(getattr(g, 'invoice_no', '') or '').lower()
                    ]
                else:
                    queryset = queryset.filter(
                        Q(grn_number__icontains=search_q) | Q(invoice_no__icontains=search_q)
                    )
            if limit_raw != 'all':
                try:
                    limit_val = max(1, min(int(limit_raw), 1000))
                except ValueError:
                    limit_val = 100
                queryset = queryset[:limit_val]
            if isinstance(queryset, list):
                raw_vals = [
                    {
                        'grn_number': getattr(g, 'grn_number', None),
                        'invoice_no': getattr(g, 'invoice_no', None),
                        'date': getattr(g, 'date', None),
                        'department': getattr(g, 'department', None),
                        'vendor_id': getattr(g, 'vendor_id', None),
                    }
                    for g in queryset
                ]
            else:
                raw_vals = list(queryset.values('grn_number', 'invoice_no', 'date', 'department', 'vendor_id'))
            formatted_vals = []
            for item in raw_vals:
                d_val = item.get('date')
                if d_val:
                    if hasattr(d_val, 'strftime'):
                        d_val = d_val.strftime('%Y-%m-%d')
                    else:
                        d_val = str(d_val)
                formatted_vals.append({
                    'grn_number': item.get('grn_number'),
                    'invoice_no': item.get('invoice_no') or '',
                    'date': d_val or '',
                    'department': item.get('department') or '',
                    'vendor_id': item.get('vendor_id') or ''
                })
            return Response(formatted_vals)
            
        emp_map = get_employee_map_for_grns(queryset)
        dept_map = get_department_map_for_grns(queryset)
        serializer = StoresGRNSerializer(queryset, many=True, context={'employee_map': emp_map, 'department_map': dept_map})
        return Response(serializer.data)

    elif request.method == 'POST':
        data = request.data.copy()
        
        # Check if this is a filter request (search by date range)
        from_date = data.get('from_date')
        to_date = data.get('to_date')
        department = data.get('department')
        
        if from_date or to_date or (department and not data.get('items')):
            queryset = storesGRN.objects.filter(is_active__in=[True]).order_by('-created_date')
            if from_date and to_date:
                try:
                    f_d = datetime.strptime(str(from_date).strip(), '%Y-%m-%d').date()
                    t_d = datetime.strptime(str(to_date).strip(), '%Y-%m-%d').date()
                    queryset = queryset.filter(date__gte=f_d, date__lte=t_d)
                except Exception:
                    queryset = queryset.filter(date__range=[from_date, to_date])
            elif from_date:
                try:
                    f_d = datetime.strptime(str(from_date).strip(), '%Y-%m-%d').date()
                    queryset = queryset.filter(date__gte=f_d)
                except Exception:
                    queryset = queryset.filter(date__gte=from_date)
            elif to_date:
                try:
                    t_d = datetime.strptime(str(to_date).strip(), '%Y-%m-%d').date()
                    queryset = queryset.filter(date__lte=t_d)
                except Exception:
                    queryset = queryset.filter(date__lte=to_date)

            if department:
                dept_cands = get_department_candidates(department)
                queryset = queryset.filter(department__in=list(dept_cands))

            category = data.get('category') or data.get('purchase_category')
            if category and str(category).strip().upper() != 'ALL':
                queryset = [g for g in queryset if _grn_matches_purchase_category(g, category)]
            
            emp_map = get_employee_map_for_grns(queryset)
            dept_map = get_department_map_for_grns(queryset)
            serializer = StoresGRNSerializer(queryset, many=True, context={'employee_map': emp_map, 'department_map': dept_map})
            return Response(serializer.data)

        # Prevent duplicate invoice_no for the same vendor
        if data.get('invoice_no') is not None:
            data['invoice_no'] = str(data.get('invoice_no') or '').strip()
        dup_grn_no = _find_duplicate_stores_grn_invoice(data.get('vendor_id'), data.get('invoice_no'))
        if dup_grn_no:
            return Response({
                "error": f"Invoice number '{data.get('invoice_no')}' already exists for this vendor (GRN: {dup_grn_no}).",
                "already_exists": True,
                "existing_grn": dup_grn_no,
            }, status=status.HTTP_400_BAD_REQUEST)

        # Auto-generate department-based GRN number (e.g. 27/2627/000001 for Cath Lab, 36/2627/000001 for General Store)
        if not data.get('grn_number'):
            dept_val = str(data.get('department') or '').strip()
            dept_name_val = str(data.get('department_name') or '').strip().lower()

            name_to_code = {
                'cath lab': '27',
                'cathlab': '27',
                'general purchase & store': '36',
                'general store': '36',
                'general': '36',
                'stores': '36',
                'ot': '43',
                'operation theatre': '43',
                'lab': '02',
                'laboratory': '02',
                'pharmacy': '21',
                'drug purchase': '19',
            }
            if dept_val.lower() in name_to_code:
                dept_code = name_to_code[dept_val.lower()]
            elif dept_name_val in name_to_code:
                dept_code = name_to_code[dept_name_val]
            else:
                m_dept = re.search(r'(\d+)', dept_val)
                if m_dept:
                    dept_code = f"{int(m_dept.group(1)):02d}"
                else:
                    dept_code = "36"

            fy_str = get_financial_year_string()
            prefix = f"{dept_code}/{fy_str}/"

            try:
                from ..dbcollection import hms_db
                col = hms_db['hospital_storesgrn']

                # Look for highest 6-digit sequence matching this department prefix (e.g. 27/2627/000001)
                pattern = rf'^{dept_code}/{fy_str}/(\d{{6}})$'
                max_seq = 0
                for doc in col.find({'grn_number': {'$regex': f'^{dept_code}/{fy_str}/'}}, {'grn_number': 1}):
                    grn_no = str(doc.get('grn_number') or '')
                    m = re.search(pattern, grn_no)
                    if m:
                        try:
                            seq = int(m.group(1))
                            if seq > max_seq:
                                max_seq = seq
                        except ValueError:
                            pass

                new_sequence = max_seq + 1
                new_grn_number = f"{prefix}{new_sequence:06d}"
                while col.find_one({'grn_number': new_grn_number}):
                    new_sequence += 1
                    new_grn_number = f"{prefix}{new_sequence:06d}"

                data['grn_number'] = new_grn_number
            except Exception:
                last_record = storesGRN.objects.filter(grn_number__startswith=prefix).order_by('-created_date').first()
                if last_record and last_record.grn_number:
                    try:
                        last_sequence = int(last_record.grn_number.split('/')[-1])
                        new_sequence = last_sequence + 1
                    except (IndexError, ValueError):
                        new_sequence = 1
                else:
                    new_sequence = 1
                data['grn_number'] = f"{prefix}{new_sequence:06d}"
            
        # Initial Payment Status
        if 'payment_status' not in data or not data['payment_status']:
            data['payment_status'] = [{
                "status": "Not Paid",
                "amount_paid": 0,
                "pending_amount": data.get('net_invoice_amount', 0),
                "payment_method": None,
                "payment_details": None,
                "paid_by": None
            }]
        elif isinstance(data.get('payment_status'), str):
            import json
            try:
                data['payment_status'] = json.loads(data['payment_status'])
            except:
                pass
            
        data['total_amount_paid'] = 0
        data['created_by'] = employee_id
        data['branch_code'] = branch_code
        data['outlet_code'] = outlet_code
        
        # Parse items if strictly stringified
        if isinstance(data.get('items'), str):
            import json
            try:
                data['items'] = json.loads(data['items'])
            except:
                pass
            
        serializer = StoresGRNSerializer(data=data)
        if serializer.is_valid():
            grn_instance = serializer.save()
            
            # Update Item quantities & track pre/post approval stock
            # IMPORTANT: Stock is ONLY added to ItemMaster.total_quantity if the GRN is approved
            items = grn_instance.items
            if isinstance(items, list):
                items_updated = False
                for item_data in items:
                    if isinstance(item_data, dict):
                        item_id = item_data.get('item_id') or item_data.get('id') or item_data.get('itemId')
                        quantity = item_data.get('quantity', 0)
                        free = item_data.get('free', 0)
                        
                        try:
                            quantity = int(quantity)
                        except (ValueError, TypeError):
                            quantity = 0
                            
                        try:
                            free = int(free)
                        except (ValueError, TypeError):
                            free = 0
                            
                        total_addition = quantity + free
                        
                        if item_id:
                            try:
                                item_obj = ItemMaster.objects.get(item_id=str(item_id))
                                stock_before = item_obj.total_quantity or 0
                                if grn_instance.is_approved:
                                    stock_after = stock_before + total_addition
                                    item_obj.total_quantity = stock_after
                                    item_obj.save()
                                else:
                                    stock_after = stock_before
                                
                                item_data['quantity_before_approval'] = stock_before
                                item_data['added_quantity'] = total_addition
                                item_data['quantity_after_approval'] = stock_after
                                items_updated = True
                            except ItemMaster.DoesNotExist:
                                item_data['quantity_before_approval'] = 0
                                item_data['added_quantity'] = total_addition
                                item_data['quantity_after_approval'] = total_addition if grn_instance.is_approved else 0
                                items_updated = True

                if items_updated:
                    grn_instance.items = items
                    grn_instance.save()
                            
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

@api_view(['GET', 'PATCH', 'DELETE'])
@permission_classes([HasRoleAndDataPermission])
def stores_grn_detail(request, pk):
    employee_id  = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')
    
    grn = None
    try:
        if pk:
            import urllib.parse
            pk = urllib.parse.unquote(str(pk)).strip('/')
        grn = storesGRN.objects.filter(grn_number=pk, is_active__in=[True]).first()
        if not grn:
            from bson import ObjectId
            grn = storesGRN.objects.filter(_id=ObjectId(pk), is_active__in=[True]).first()
    except Exception:
        pass
        
    if not grn:
        return Response({"error": "GRN not found or already deleted"}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        emp_map = get_employee_map_for_grns([grn])
        dept_map = get_department_map_for_grns([grn])
        serializer = StoresGRNSerializer(grn, context={'employee_map': emp_map, 'department_map': dept_map})
        return Response(serializer.data)

    elif request.method == 'PATCH':
        import json
        data = request.data.copy()

        # Check if cancellation requested via PATCH
        if data.get('action') == 'cancel' or data.get('is_cancelled') is True:
            if grn.is_approved:
                return Response({"error": "Approved GRNs cannot be cancelled."}, status=status.HTTP_400_BAD_REQUEST)
            cancellation_remarks = (
                data.get('cancellation_remarks')
                or data.get('remark')
                or data.get('remarks')
                or data.get('cancelled_reason')
            )
            if not cancellation_remarks or not str(cancellation_remarks).strip():
                return Response({"error": "Cancellation remark is required to cancel a GRN."}, status=status.HTTP_400_BAD_REQUEST)
            from django.utils import timezone
            now = timezone.now()
            storesGRN.objects.filter(grn_number=grn.grn_number).update(
                is_active=False,
                is_cancelled=True,
                cancellation_remarks=str(cancellation_remarks).strip(),
                cancelled_by=employee_id,
                cancelled_date=now,
                lastmodified_by=employee_id,
                lastmodified_date=now
            )
            return Response({"message": "GRN cancelled successfully", "grn_number": grn.grn_number}, status=status.HTTP_200_OK)

        # --- Payment-safe merge logic ---
        # The frontend sends the full payment_status array. We trust the frontend to have
        # built the correct full array (existing + new entries). We only need to ensure that
        # if the incoming array is SHORTER than the stored array (i.e. frontend accidentally
        # lost entries), we use the longer stored array and only append truly new entries.
        incoming_payments = data.get('payment_status', None)
        if incoming_payments is not None:
            if isinstance(incoming_payments, str):
                try:
                    incoming_payments = json.loads(incoming_payments)
                except Exception:
                    incoming_payments = []

            # Get the existing stored payments
            existing_payments = grn.payment_status
            if isinstance(existing_payments, str):
                try:
                    existing_payments = json.loads(existing_payments)
                except Exception:
                    existing_payments = []
            if not isinstance(existing_payments, list):
                existing_payments = []

            # Collect timestamps of already stored payments
            existing_timestamps = {p.get('timestamp') for p in existing_payments if p.get('timestamp')}

            # Append any new payments from the incoming data that are not yet stored
            merged = list(existing_payments)
            for p in incoming_payments:
                if p.get('timestamp') not in existing_timestamps:
                    merged.append(p)

            # If merged list is shorter or equal (i.e. incoming was missing history), use merged
            # which guarantees we never shrink the array
            data['payment_status'] = merged

        if 'invoice_no' in data or 'vendor_id' in data:
            if 'invoice_no' in data:
                data['invoice_no'] = str(data.get('invoice_no') or '').strip()
            check_vendor = data.get('vendor_id') if 'vendor_id' in data else grn.vendor_id
            check_invoice = data.get('invoice_no') if 'invoice_no' in data else grn.invoice_no
            dup_grn_no = _find_duplicate_stores_grn_invoice(check_vendor, check_invoice, exclude_grn_number=grn.grn_number)
            if dup_grn_no:
                return Response({
                    "error": f"Invoice number '{check_invoice}' already exists for this vendor (GRN: {dup_grn_no}).",
                    "already_exists": True,
                    "existing_grn": dup_grn_no,
                }, status=status.HTTP_400_BAD_REQUEST)

        data['lastmodified_by'] = employee_id
        data['branch_code'] = branch_code
        data['outlet_code'] = outlet_code

        serializer = StoresGRNSerializer(grn, data=data, partial=True)
        if serializer.is_valid():
            # ── Stock update on approval ─────────────────────────────────────
            approving_now = (
                data.get('is_approved') is True
                and not grn.is_approved           # only if not already approved
            )
            if approving_now:
                items = grn.items
                if isinstance(items, str):
                    try:
                        items = json.loads(items)
                    except Exception:
                        items = []
                if not isinstance(items, list):
                    items = []

                for item in items:
                    if isinstance(item, dict):
                        item_id = item.get('item_id') or item.get('id') or item.get('itemId')
                        qty = int(item.get('quantity') or 0)
                        free = int(item.get('free') or 0)
                        total_addition = qty + free
                        
                        if item_id:
                            try:
                                master = ItemMaster.objects.get(item_id=str(item_id))
                                stock_before = master.total_quantity or 0
                                stock_after = stock_before + total_addition
                                master.total_quantity = stock_after
                                master.save()

                                item['quantity_before_approval'] = stock_before
                                item['added_quantity'] = total_addition
                                item['quantity_after_approval'] = stock_after
                            except ItemMaster.DoesNotExist:
                                item['quantity_before_approval'] = 0
                                item['added_quantity'] = total_addition
                                item['quantity_after_approval'] = total_addition

                grn.items = items
                grn.is_approved = True
                grn.save()
                # Also persist items without double-saving over the approval state
                return Response(StoresGRNSerializer(grn, context={'employee_map': get_employee_map_for_grns([grn]), 'department_map': get_department_map_for_grns([grn])}).data)
            # ────────────────────────────────────────────────────────────────
            serializer.save()
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    elif request.method == 'DELETE':
        if grn.is_approved:
            return Response({"error": "Approved GRNs cannot be cancelled."}, status=status.HTTP_400_BAD_REQUEST)

        cancellation_remarks = (
            (request.data.get('cancellation_remarks') if hasattr(request, 'data') and isinstance(request.data, dict) else None)
            or (request.data.get('remark') if hasattr(request, 'data') and isinstance(request.data, dict) else None)
            or (request.data.get('remarks') if hasattr(request, 'data') and isinstance(request.data, dict) else None)
            or (request.data.get('cancelled_reason') if hasattr(request, 'data') and isinstance(request.data, dict) else None)
            or request.query_params.get('cancellation_remarks')
            or request.query_params.get('remark')
            or request.query_params.get('remarks')
            or request.query_params.get('cancelled_reason')
        )
        if not cancellation_remarks or not str(cancellation_remarks).strip():
            return Response({"error": "Cancellation remark is required to cancel a GRN."}, status=status.HTTP_400_BAD_REQUEST)

        cancellation_remarks = str(cancellation_remarks).strip()
        from django.utils import timezone
        now = timezone.now()

        storesGRN.objects.filter(grn_number=grn.grn_number).update(
            is_active=False,
            is_cancelled=True,
            cancellation_remarks=cancellation_remarks,
            cancelled_by=employee_id,
            cancelled_date=now,
            lastmodified_by=employee_id,
            lastmodified_date=now
        )
        return Response({"message": "GRN cancelled successfully", "grn_number": grn.grn_number}, status=status.HTTP_200_OK)

from rest_framework.decorators import api_view
from rest_framework.response import Response
from django.db import connection
from datetime import datetime

@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
def get_stores_intents(request):
    employee_id  = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')
    
    from_date = request.data.get('from_date')
    to_date = request.data.get('to_date')
    department_filter = request.data.get('department')
    departments_list = request.data.get('departments')
    hod_status = request.data.get('hod_status')

    scoped_employee_id = request.data.get('scoped_employee_id') or request.data.get('employee_id_for_hod')
    only_my_intents = request.data.get('only_my_intents')
    created_by_filter = request.data.get('created_by')

    query = {
        "is_active": True
    }

    if only_my_intents:
        target_creator = str(employee_id or created_by_filter or '').strip()
        if target_creator and target_creator != 'system':
            query["created_by"] = target_creator
        elif created_by_filter:
            query["created_by"] = str(created_by_filter).strip()
    elif created_by_filter:
        query["created_by"] = str(created_by_filter).strip()

    if departments_list and isinstance(departments_list, list) and len(departments_list) > 0:
        query["department"] = {"$in": departments_list}
    elif scoped_employee_id:
        dept_doc = stores_intent_dept_approval_collection.find_one({"employee_id": str(scoped_employee_id).strip(), "is_active": True})
        if not dept_doc:
            dept_doc = stores_intent_dept_approval_collection.find_one({"employee_id": str(scoped_employee_id).strip()})
        assigned_depts = (dept_doc.get("departments") if dept_doc else []) or []
        query["department"] = {"$in": assigned_depts}
    elif department_filter:
        dept_str = str(department_filter).strip()
        cands = list(get_department_candidates(dept_str))
        if len(cands) == 1:
            query["department"] = cands[0]
        elif len(cands) > 1:
            query["department"] = {"$in": cands}
        else:
            query["department"] = dept_str

    if hod_status:
        if hod_status == 'Pending':
             query["$and"] = query.get("$and", []) + [
                {"hod_status": {"$ne": "Rejected"}},
                {"$or": [
                    {"hod_status": "Pending"},
                    {"hod_status": {"$exists": False}},
                    {"hod_status": None},
                    {"is_hod_approved": False},
                    {"is_hod_approved": {"$exists": False}},
                    {"is_hod_approved": None}
                ]}
            ]
        elif hod_status == 'Approved':
            query["$or"] = [
                {"hod_status": "Approved"},
                {"is_hod_approved": True}
            ]
        elif hod_status == 'Rejected':
            query["hod_status"] = "Rejected"

    # Date filter
    if from_date or to_date:
        query["date"] = {}

        if from_date:
            query["date"]["$gte"] = datetime.strptime(from_date, "%Y-%m-%d")

        if to_date:
            query["date"]["$lte"] = datetime.strptime(to_date, "%Y-%m-%d").replace(hour=23, minute=59, second=59, microsecond=999999)

    db = connection.cursor().db_conn

    intent_collection = db["hospital_storesintent"]
    dept_collection = db["hospital_department"]
    item_collection = db["hospital_itemmaster"]

    # ✅ Department mapping (from Global.backend_diagnostics_Departments and Department model)
    dept_map = {}
    for doc in department_collection.find({'is_active': True}, {'department_code': 1, 'department_id': 1, 'department_name': 1}):
        code = doc.get('department_code') or doc.get('department_id') or str(doc.get('_id'))
        name = doc.get('department_name')
        if code and name:
            dept_map[str(code)] = name
    for d in Department.objects.filter(is_active__in=[True]).only('department_id', 'department_name'):
        if d.department_id and d.department_name and str(d.department_id) not in dept_map:
            dept_map[str(d.department_id)] = d.department_name

    # ✅ Fast Item stock mapping using lean projection
    item_map = {
        i["item_id"]: {
            "total_quantity": i.get("total_quantity", 0),
            "opening_stock": i.get("opening_stock", 0),
            "approved_quantity": i.get("approved_quantity", 0)
        }
        for i in item_collection.find({"is_active": True}, {"item_id": 1, "total_quantity": 1, "opening_stock": 1, "approved_quantity": 1, "_id": 0})
        if "item_id" in i
    }

    data = list(intent_collection.find(query).sort("created_date", -1))
    emp_map = get_employee_name_map()

    ns_map = {}
    try:
        ns_collection = db["hospital_nursingstation"]
        for ns in ns_collection.find({"is_active": True}, {"ward_id": 1, "ward_name": 1}):
            w_id = str(ns.get("ward_id"))
            w_name = ns.get("ward_name")
            if w_id and w_name:
                ns_map[w_id] = w_name
                ns_map[str(ns.get("_id"))] = w_name
    except Exception:
        pass

    for d in data:
        d["_id"] = str(d["_id"])

        # ✅ Department name
        dept_code = d.get("department")
        d["department_name"] = dept_map.get(dept_code) or dept_code or "General"

        # ✅ Nursing Station name mapping (single field: nursing_station)
        ns_val = d.get("nursing_station") or d.get("nursing_station_name")
        if ns_val:
            d["nursing_station"] = ns_map.get(str(ns_val), str(ns_val))

        # Map created_by to employeeName from backend_diagnostics_profile
        cb = str(d.get("created_by") or d.get("user") or "").strip()
        d["created_by_name"] = emp_map.get(cb) or cb or "Department User"

        # HOD / Department Admin approval fields
        d["is_hod_approved"] = bool(d.get("is_hod_approved", False))
        d["hod_status"] = d.get("hod_status") or ("Approved" if d.get("is_hod_approved") else "Pending")
        d["hod_approved_by"] = d.get("hod_approved_by") or ""
        d["hod_approved_by_name"] = emp_map.get(str(d.get("hod_approved_by") or "")) or d.get("hod_approved_by") or ""
        # Store / Admin approver name (from last item approval entry or lastmodified_by if approved)
        store_appr_id = ""
        for _it in (d.get("items") or []):
            if isinstance(_it, dict):
                _appr_list = (_it.get("approval") or {}).get("approvals") or []
                for _ap in _appr_list:
                    if isinstance(_ap, dict) and _ap.get("approved_by"):
                        store_appr_id = str(_ap.get("approved_by")).strip()
                        _ap["approved_by_name"] = emp_map.get(store_appr_id) or store_appr_id
        if not store_appr_id and d.get("is_approved"):
            store_appr_id = str(d.get("approved_by") or d.get("lastmodified_by") or "").strip()
        d["store_approved_by"] = store_appr_id
        d["store_approved_by_name"] = emp_map.get(store_appr_id) or store_appr_id if store_appr_id else ""
        d["hod_remarks"] = d.get("hod_remarks") or ""
        h_date = d.get("hod_approved_date")
        d["hod_approved_date"] = h_date.isoformat() if isinstance(h_date, (datetime, date)) else (str(h_date) if h_date else None)

        # ✅ Add stock inside items
        for item in d.get("items", []):
            item_id = item.get("item_id")

            stock_data = item_map.get(item_id, {})

            total_qty = safe_float(stock_data.get("total_quantity", 0))
            opening_qty = safe_float(stock_data.get("opening_stock", 0))
            approved_qty = safe_float(stock_data.get("approved_quantity", 0))

            # ✅ Calculate available stock: total_quantity + opening_stock - approved_quantity
            item["available_stock"] = total_qty + opening_qty - approved_qty
            item["total_stock"] = total_qty + opening_qty

    return Response(data)

@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
def create_stores_intent(request):
    employee_id  = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')
    
    data = request.data.copy()

    data['intent_id'] = generate_custom_id(
        storesIntent,
        'intent_id',
        'SINT',
        5
    )

    data['created_by'] = employee_id
    data['branch_code'] = branch_code
    data['outlet_code'] = outlet_code

    def _to_int_qty(val):
        import re as _re
        s = str(val if val is not None else '').strip()
        if _re.fullmatch(r'\d+(\.\d+)?', s):
            try:
                return int(float(s))
            except Exception:
                return 0
        return 0

    if isinstance(data.get('items'), list):
        sanitized_items = []
        for it in data['items']:
            if isinstance(it, dict):
                it_copy = dict(it)
                it_copy['quantity'] = _to_int_qty(it_copy.get('quantity'))
                it_copy['approved_quantity'] = _to_int_qty(it_copy.get('approved_quantity'))
                sanitized_items.append(it_copy)
        data['items'] = sanitized_items

    # Enforce server-controlled initial workflow flags (prevent self-approval via body payload)
    data['is_approved'] = False
    data['is_hod_approved'] = False
    data['hod_status'] = 'Pending'
    data.pop('hod_approved_by', None)
    data.pop('hod_approved_date', None)
    data.pop('approved_by', None)
    data.pop('approved_date', None)

    # Auto-approve HOD stage if the creator is an assigned HOD for the indent department
    try:
        emp_id_str = str(employee_id or '').strip()
        dept_raw = str(data.get('department') or '').strip()
        if emp_id_str and dept_raw:
            hod_doc = stores_intent_dept_approval_collection.find_one(
                {"employee_id": emp_id_str, "is_active": {"$ne": False}},
                {"departments": 1, "_id": 0}
            )
            assigned_depts = (hod_doc.get("departments") if hod_doc else None) or []
            if assigned_depts:
                dept_tokens = {dept_raw.upper()}
                dept_doc = department_collection.find_one(
                    {"$or": [{"department_code": dept_raw}, {"department_name": dept_raw}]},
                    {"department_code": 1, "department_name": 1, "_id": 0}
                )
                if dept_doc:
                    if dept_doc.get("department_code"):
                        dept_tokens.add(str(dept_doc["department_code"]).strip().upper())
                    if dept_doc.get("department_name"):
                        dept_tokens.add(str(dept_doc["department_name"]).strip().upper())

                assigned_upper = {str(d).strip().upper() for d in assigned_depts if str(d).strip()}
                if dept_tokens & assigned_upper:
                    data['is_hod_approved'] = True
                    data['hod_status'] = 'Approved'
                    data['hod_approved_by'] = emp_id_str
                    data['hod_approved_date'] = timezone.now()
                    if not data.get('hod_remarks'):
                        data['hod_remarks'] = 'Auto-approved (Raised by HOD)'
    except Exception as hod_err:
        print(f"Error checking HOD auto-approval on create_stores_intent: {hod_err}")

    serializer = StoresIntentSerializer(data=data)

    if serializer.is_valid():
        serializer.save()
        return Response(
            {
                "message": "Created successfully",
                "data": serializer.data
            },
            status=status.HTTP_201_CREATED
        )

    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

@api_view(['PATCH'])
@permission_classes([HasRoleAndDataPermission])
def update_stores_intent(request, pk):
    employee_id  = request.data.get('auth-user-id')
    branch_code = request.data.get('auth-branch-code')
    hospital_code = request.data.get('auth-hospital-code')

    obj = storesIntent.objects.filter(intent_id=pk).first()
    is_cathlab = False
    if not obj:
        obj = cathlabIntent.objects.filter(intent_id=pk).first()
        if obj:
            is_cathlab = True
        else:
            db = connection.cursor().db_conn
            cl_doc = db["hospital_cathlabintent"].find_one({"intent_id": pk, "is_active": True})
            if not cl_doc:
                return Response({"error": "Intent not found or already deleted"}, status=status.HTTP_404_NOT_FOUND)
            obj = cathlabIntent(**{k: v for k, v in cl_doc.items() if k != '_id'})
            is_cathlab = True

    if not obj.is_active:
        return Response({"error": "Intent not found or already deleted"}, status=status.HTTP_404_NOT_FOUND)

    # Check if this is a store-level approval attempt without prior HOD approval
    is_store_approval_attempt = request.data.get('is_approved') is True or any(
        (isinstance(it, dict) and it.get('approval', {}).get('approved') is True)
        for it in (request.data.get('items') or [])
    )
    is_hod_approving_now = request.data.get('is_hod_approved') is True or request.data.get('hod_status') == 'Approved'
    already_hod_approved = bool(getattr(obj, 'is_hod_approved', False) or getattr(obj, 'hod_status', '') == 'Approved' or is_cathlab)

    # Separation of duties: disallow combined HOD + Store approval in a single PATCH
    if is_hod_approving_now and is_store_approval_attempt:
        return Response({
            "error": "HOD approval and Store approval must be submitted as separate steps."
        }, status=status.HTTP_400_BAD_REQUEST)

    if is_store_approval_attempt and not is_hod_approving_now and not already_hod_approved:
        return Response({
            "error": "Store approval not allowed: This intent requisition is pending Department HOD / Admin approval."
        }, status=status.HTTP_400_BAD_REQUEST)

    def _to_int_qty(val):
        import re as _re
        s = str(val if val is not None else '').strip()
        if _re.fullmatch(r'\d+(\.\d+)?', s):
            try:
                return int(float(s))
            except Exception:
                return 0
        return 0

    # Parse old items safely (handle JSON string & sum duplicate item_id lines)
    raw_old_items = obj.items or []
    if isinstance(raw_old_items, str):
        try:
            import json as _json
            raw_old_items = _json.loads(raw_old_items)
        except Exception:
            raw_old_items = []
    old_items = {}
    if isinstance(raw_old_items, list):
        for it in raw_old_items:
            if isinstance(it, dict) and it.get('item_id'):
                oid = str(it.get('item_id')).strip()
                old_items[oid] = old_items.get(oid, 0) + _to_int_qty(it.get('approved_quantity'))

    data = request.data.copy()
    if isinstance(data.get('items'), list):
        cleaned_items = []
        for it in data['items']:
            if isinstance(it, dict):
                it_copy = dict(it)
                q_int = _to_int_qty(it_copy.get('quantity'))
                a_int = _to_int_qty(it_copy.get('approved_quantity'))
                it_copy['quantity'] = q_int
                it_copy['approved_quantity'] = a_int
                if a_int >= q_int and q_int > 0:
                    it_copy['status'] = 'Approved'
                elif a_int > 0:
                    it_copy['status'] = 'Partially Approved'
                cleaned_items.append(it_copy)
        data['items'] = cleaned_items
        if cleaned_items and all(_to_int_qty(it.get('approved_quantity')) >= _to_int_qty(it.get('quantity')) for it in cleaned_items):
            if any(_to_int_qty(it.get('approved_quantity')) > 0 or _to_int_qty(it.get('quantity')) == 0 for it in cleaned_items):
                data['is_approved'] = True
    data['lastmodified_by'] = employee_id
    data['branch_code'] = branch_code
    data['hospital_code'] = hospital_code

    if 'hod_status' in data or 'is_hod_approved' in data:
        if not data.get('hod_approved_by'):
            data['hod_approved_by'] = employee_id
        if not data.get('hod_approved_date'):
            data['hod_approved_date'] = timezone.now()

    serializer_class = CathLabIntentSerializer if is_cathlab else StoresIntentSerializer
    serializer = serializer_class(obj, data=data, partial=True)

    if serializer.is_valid():
        instance = serializer.save()
        items = instance.items or []

        # Ensure Mongo document directly stores fields
        db = connection.cursor().db_conn
        target_col = "hospital_cathlabintent" if is_cathlab else "hospital_storesintent"
        update_set = {
            "items": items,
            "is_approved": bool(instance.is_approved),
            "lastmodified_by": employee_id,
            "lastmodified_date": timezone.now()
        }
        for h_f in ['is_hod_approved', 'hod_status', 'hod_approved_by', 'hod_approved_date', 'hod_remarks']:
            if h_f in data:
                update_set[h_f] = data[h_f]
        try:
            db[target_col].update_one({"intent_id": pk}, {"$set": update_set})
        except Exception:
            pass

        new_qty_by_item = {}
        approved_item_ids = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("item_id") or "").strip()
            if not item_id:
                continue
            new_qty = _to_int_qty(item.get("approved_quantity"))
            new_qty_by_item[item_id] = new_qty_by_item.get(item_id, 0) + new_qty
            if (
                bool((item.get("approval") or {}).get("approved", False))
                or item.get("status") in ["Approved", "Partially Approved"]
                or new_qty > int(old_items.get(item_id, 0))
                or (bool(instance.is_approved) and new_qty > 0)
            ):
                approved_item_ids.add(item_id)

        # Atomic PyMongo $inc on ItemMaster.approved_quantity (race-safe & Decimal128-safe)
        for item_id in approved_item_ids:
            old_qty = int(old_items.get(item_id, 0))
            new_qty = int(new_qty_by_item.get(item_id, 0))
            diff = new_qty - old_qty
            if diff != 0:
                try:
                    db["hospital_itemmaster"].update_one(
                        {"item_id": item_id},
                        {"$inc": {"approved_quantity": diff}}
                    )
                except Exception as stock_err:
                    import logging
                    logging.getLogger(__name__).exception("Failed updating approved_quantity for %s: %s", item_id, stock_err)

        # --- DEPT002: Save/accumulate approved items in Stores_LabApprovedItem ---
        dept_code = instance.department
        if dept_code == 'DEPT002':
            for item in items:
                item_id = item.get("item_id")
                is_approved = item.get("approval", {}).get("approved", False)
                new_qty = int(item.get("approved_quantity", 0))
                old_qty = int(old_items.get(item_id, 0)) if item_id else 0
                diff = new_qty - old_qty  # Only the newly approved quantity in this call

                if is_approved and item_id and diff > 0:
                    lab_item = Stores_LabApprovedItem.objects.filter(
                        item_id=item_id,
                        branch_code=branch_code,
                        hospital_code=hospital_code,
                    ).first()
                    if lab_item:
                        # Same item approved again (same branch/hospital) -> accumulate, don't duplicate
                        lab_item.quantity = (lab_item.quantity or 0) + diff
                        lab_item.lastmodified_by = employee_id
                        lab_item.save()
                    else:
                        Stores_LabApprovedItem.objects.create(
                            item_id=item_id,
                            name=item.get("name", ""),
                            hsn=item.get("hsn", None),
                            quantity=diff,
                            created_by=employee_id,
                            branch_code=branch_code,
                            hospital_code=hospital_code,
                        )
        # ---------------------------------------------------------------

        return Response({"message": "Updated successfully", "data": serializer.data})
    return Response(serializer.errors, status=400)





@api_view(['DELETE'])
@permission_classes([HasRoleAndDataPermission])
def soft_delete_intent(request, pk):
    employee_id  = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')
    
    obj = storesIntent.objects.filter(intent_id=pk).first()
    is_cl = False
    if not obj:
        obj = cathlabIntent.objects.filter(intent_id=pk).first()
        is_cl = True
    if not obj:
        db = connection.cursor().db_conn
        cl_raw = db["hospital_cathlabintent"].find_one({"intent_id": pk, "is_active": True})
        if cl_raw:
            db["hospital_cathlabintent"].update_one(
                {"intent_id": pk},
                {"$set": {"is_active": False, "lastmodified_by": employee_id, "lastmodified_date": timezone.now()}}
            )
            return Response({"message": "Soft deleted successfully"})
        return Response({"error": "Intent not found or already deleted"}, status=status.HTTP_404_NOT_FOUND)

    if not obj.is_active:
        return Response({"error": "Intent not found or already deleted"}, status=status.HTTP_404_NOT_FOUND)

    # Revert approved quantities in ItemMaster before soft deleting
    items = obj.items or []
    for item in items:
        item_id = item.get("item_id")
        approved_qty = int(item.get("approved_quantity", 0))
        is_item_approved = item.get("approval", {}).get("approved", False)

        if is_item_approved and item_id and approved_qty > 0:
            try:
                item_obj = ItemMaster.objects.get(item_id=item_id)
                item_obj.approved_quantity = max(0, item_obj.approved_quantity - approved_qty)
                item_obj.lastmodified_by = employee_id
                item_obj.branch_code = branch_code
                item_obj.outlet_code = outlet_code
                
                item_obj.save()
            except ItemMaster.DoesNotExist:
                continue

    if is_cl:
        cathlabIntent.objects.filter(intent_id=obj.intent_id).update(is_active=False, lastmodified_by=employee_id)
    else:
        storesIntent.objects.filter(intent_id=obj.intent_id).update(is_active=False, lastmodified_by=employee_id)

    return Response({"message": "Soft deleted successfully"})


# --- Lab Approved Items Views ---

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def stores_get_lab_items(request):
    """Return all DEPT002 items from hospital_itemmaster with available_stock = total_quantity - approved_quantity."""
    from ..dbcollection import hospital_itemmaster

    branch_code = request.data.get('auth-branch-code')
    hospital_code = request.data.get('auth-hospital-code')
    outlet_code = request.data.get('auth-outlet-code')

    query = {
        "department": "DEPT002",
        "is_active": True,
    }
    if hospital_code:
        query["hospital_code"] = hospital_code[0] if isinstance(hospital_code, (list, tuple)) and hospital_code else hospital_code

    docs = list(hospital_itemmaster.find(query).sort("created_date", -1))

    result = []
    for doc in docs:
        total_qty = int(float(doc.get("total_quantity") or 0))
        approved_qty = int(float(doc.get("approved_quantity") or 0))
        available_stock = max(0, total_qty - approved_qty)
        created_dt = doc.get("created_date")
        result.append({
            "id": str(doc.get("_id")),
            "item_id": doc.get("item_id"),
            "name": doc.get("itemName") or doc.get("name") or "",
            "itemName": doc.get("itemName") or "",
            "hsn": doc.get("hsn") or "",
            "department": doc.get("department") or "DEPT002",
            "hospital_code": doc.get("hospital_code") or "",
            "branch_code": doc.get("branch_code") or "",
            "outlet_code": doc.get("outlet_code") or "",
            "total_quantity": total_qty,
            "approved_quantity": approved_qty,
            "available_stock": available_stock,
            "created_date": created_dt.isoformat() if hasattr(created_dt, "isoformat") else created_dt,
        })

    return Response(result)


@api_view(['GET', 'POST', 'PATCH'])
# @permission_classes([HasRoleAndDataPermission])
def get_labitems_requirements(request):
    """GET saved lab item requirements, POST new requirements, or PATCH to approve using LabItemRequirement model & serializer."""
    data = request.data if isinstance(getattr(request, "data", None), dict) else {}
    employee_id = data.get('auth-user-id') 
    branch_code = data.get('auth-branch-code') 
    hospital_code = data.get('auth-hospital-code') 
    outlet_code = data.get('auth-outlet-code') 
    if isinstance(outlet_code, (list, tuple)):
        outlet_code = outlet_code[0] if outlet_code else ''
    if isinstance(hospital_code, (list, tuple)):
        hospital_code = hospital_code[0] if hospital_code else ''
    if isinstance(branch_code, (list, tuple)):
        branch_code = branch_code[0] if branch_code else ''

    if request.method == 'PATCH':
        import json
        req_id = str(data.get("request_id") or "").strip()
        if not req_id:
            return Response({"success": False, "error": "request_id is required"}, status=400)
        obj = LabItemRequirement.objects.filter(request_id=req_id).first()
        if not obj:
            return Response({"success": False, "error": "Lab requirement not found"}, status=404)

        new_status = str(data.get("status") or "Approved").strip()
        existing_items = obj.items
        if isinstance(existing_items, str):
            try:
                existing_items = json.loads(existing_items)
            except Exception:
                existing_items = []
        if not isinstance(existing_items, list):
            existing_items = []

        incoming_items = data.get("items")
        if isinstance(incoming_items, list) and len(incoming_items) > 0:
            incoming_by_id = {}
            for inc in incoming_items:
                if isinstance(inc, dict) and inc.get("item_id") is not None:
                    incoming_by_id[str(inc.get("item_id")).strip()] = inc
            updated_items = []
            for idx_it, ex in enumerate(existing_items):
                if not isinstance(ex, dict):
                    continue
                ex_copy = dict(ex)
                ex_iid = str(ex_copy.get("item_id") or "").strip()
                inc_match = incoming_by_id.get(ex_iid)
                if inc_match is None and idx_it < len(incoming_items) and isinstance(incoming_items[idx_it], dict):
                    inc_match = incoming_items[idx_it]
                if inc_match is not None:
                    app_raw = inc_match.get("approved_qty")
                    if app_raw is None:
                        app_raw = inc_match.get("received")
                    if app_raw is None:
                        app_raw = inc_match.get("requirements")
                    if app_raw is None:
                        app_raw = ex_copy.get("requirements") or ex_copy.get("quantity") or 0
                    approved_val = float(app_raw)
                else:
                    approved_val = float(ex_copy.get("requirements") or ex_copy.get("quantity") or 0)
                if new_status.lower() == "approved":
                    ex_copy["approved_qty"] = approved_val
                    ex_copy["received"] = approved_val
                updated_items.append(ex_copy)
            obj.items = updated_items
        elif new_status.lower() == "approved":
            updated_items = []
            for ex in existing_items:
                if not isinstance(ex, dict):
                    continue
                ex_copy = dict(ex)
                req_qty = float(ex_copy.get("requirements") or ex_copy.get("quantity") or 0)
                ex_copy["approved_qty"] = req_qty
                ex_copy["received"] = req_qty
                updated_items.append(ex_copy)
            obj.items = updated_items

        obj.status = new_status
        obj.lastmodified_by = str(employee_id or "system")
        obj.save()
        return Response({"success": True, "request_id": req_id, "data": LabItemRequirementSerializer(obj).data})

    if request.method == 'GET':
        qs = LabItemRequirement.objects.filter(is_active__in=[True]).order_by('-created_date')
        if hospital_code:
            qs = qs.filter(hospital_code=hospital_code)
        if branch_code:
            qs = qs.filter(branch_code=branch_code)
        serializer = LabItemRequirementSerializer(qs[:200], many=True)
        return Response({"success": True, "data": serializer.data})

    items = data.get("items") or []
    if not isinstance(items, list) or len(items) == 0:
        return Response({"success": False, "error": "At least one item is required"}, status=400)

    clean_items = []
    for it in items:
        if not isinstance(it, dict):
            continue
        clean_items.append({
            "item_id": it.get("item_id"),
            "name": it.get("name") or it.get("itemName") or "",
            "hsn": it.get("hsn") or "",
            "available_stock": float(it.get("available_stock") or 0),
            "requirements": float(it.get("requirements") or it.get("quantity") or 0),
            "received": float(it.get("received") or 0),
        })

    req_id = generate_custom_id(LabItemRequirement, 'request_id', 'LREQ', 4)
    payload = {
        "request_id": req_id,
        "date": data.get("date") or timezone.now().strftime("%Y-%m-%d"),
        "department": data.get("department") or "DEPT002",
        "items": clean_items,
        "status": "Pending",
        "is_active": True,
        "hospital_code": str(hospital_code or ""),
        "branch_code": str(branch_code or ""),
        "outlet_code": str(outlet_code or ""),
        "created_by": str(employee_id),
        "lastmodified_by": str(employee_id),
    }
    serializer = LabItemRequirementSerializer(data=payload)
    if serializer.is_valid():
        serializer.save()
        return Response({"success": True, "request_id": req_id, "data": serializer.data}, status=201)
    return Response({"success": False, "error": serializer.errors}, status=400)



@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
def stores_used_items(request):
    from ..dbcollection import hospital_itemmaster, hms_db

    employee_id  = request.data.get('auth-user-id')
    branch_code = request.data.get('auth-branch-code')
    hospital_code = request.data.get('auth-hospital-code')
    auth_outlet = request.data.get('auth-outlet-code')
    used_date = request.data.get('used_date') or datetime.now().strftime('%Y-%m-%d')

    if isinstance(hospital_code, (list, tuple)):
        hospital_code = hospital_code[0] if hospital_code else None
    if isinstance(branch_code, (list, tuple)):
        branch_code = branch_code[0] if branch_code else None

    items_to_process = []
    
    # Check if request has bulk items
    bulk_items = request.data.get('items')
    if bulk_items and isinstance(bulk_items, list):
        items_to_process = bulk_items
    else:
        # Single item request
        item_id = request.data.get('item_id') or request.data.get('lab_approved_item_id')
        new_used_qty = request.data.get('used_qty')
        if not item_id or str(item_id).strip().lower() in ('none', 'null', 'undefined'):
            return Response({'error': 'item_id is required'}, status=status.HTTP_400_BAD_REQUEST)
        if new_used_qty is None:
            return Response({'error': 'used_qty is required'}, status=status.HTTP_400_BAD_REQUEST)
        items_to_process = [{
            'item_id': item_id,
            'used_qty': new_used_qty,
            'hospital_code': request.data.get('hospital_code'),
            'branch_code': request.data.get('branch_code'),
            'outlet_code': request.data.get('outlet_code'),
        }]

    # Validate all items first against hospital_itemmaster
    validated_items = []
    pending_by_doc = {}
    for it in items_to_process:
        it_id = it.get('item_id')
        it_qty = it.get('used_qty')
        if not it_id:
            return Response({'error': 'item_id is required for all items'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            it_qty = int(it_qty)
        except (ValueError, TypeError):
            return Response({'error': f'used_qty must be an integer for item {it_id}'}, status=status.HTTP_400_BAD_REQUEST)
        if it_qty <= 0:
            return Response({'error': f'used_qty must be greater than 0 for item {it_id}'}, status=status.HTTP_400_BAD_REQUEST)

        it_hospital = it.get('hospital_code') or hospital_code
        it_branch = it.get('branch_code') or branch_code
        it_outlet = it.get('outlet_code')
        if isinstance(it_hospital, (list, tuple)):
            it_hospital = it_hospital[0] if it_hospital else None
        if isinstance(it_branch, (list, tuple)):
            it_branch = it_branch[0] if it_branch else None
        if isinstance(it_outlet, (list, tuple)):
            it_outlet = it_outlet[0] if it_outlet else None

        item_query = {
            "item_id": it_id,
            "department": "DEPT002",
            "is_active": True,
        }
        if it_hospital:
            item_query["hospital_code"] = it_hospital
        if it_branch:
            item_query["branch_code"] = it_branch
        if it_outlet:
            item_query["outlet_code"] = it_outlet
        elif auth_outlet:
            if isinstance(auth_outlet, (list, tuple)):
                out_list = [str(o).strip() for o in auth_outlet if o]
                if "system" not in out_list:
                    out_list.append("system")
                item_query["outlet_code"] = {"$in": out_list}
            else:
                item_query["outlet_code"] = {"$in": [str(auth_outlet).strip(), "system"]}

        item_doc = hospital_itemmaster.find_one(item_query)
        if not item_doc:
            return Response({'error': f'DEPT002 item not found: {it_id}'}, status=status.HTTP_404_NOT_FOUND)

        total_qty = int(float(item_doc.get("total_quantity") or 0))
        curr_approved = int(float(item_doc.get("approved_quantity") or 0))
        doc_key = str(item_doc["_id"])
        already_queued = pending_by_doc.get(doc_key, 0)
        available_stock = max(0, total_qty - curr_approved - already_queued)
        if it_qty > available_stock:
            item_name = item_doc.get("itemName") or it_id
            return Response({
                'error': f'Cannot exceed available stock for item "{item_name}". Available stock: {available_stock}'
            }, status=status.HTTP_400_BAD_REQUEST)

        pending_by_doc[doc_key] = already_queued + it_qty
        validated_items.append((item_doc, it_qty))

    # Get or create the usage detail for the date
    usage_detail, created = Stores_LabUsedQtyDetail.objects.get_or_create(
        date=used_date,
        defaults={
            'items': [],
            'created_by': employee_id,
            'branch_code': branch_code,
            'hospital_code': hospital_code,
        }
    )
    import json
    existing_items = usage_detail.items
    if isinstance(existing_items, str):
        try:
            existing_items = json.loads(existing_items)
        except Exception:
            existing_items = []
    if not isinstance(existing_items, list):
        existing_items = []

    formatted_date = str(used_date)[:10]

    for item_doc, it_qty in validated_items:
        # 1) Increment approved_quantity in hospital_itemmaster by item_id, department, outlet_code, hospital_code, branch_code
        hospital_itemmaster.update_one(
            {
                "_id": item_doc["_id"],
                "item_id": item_doc.get("item_id"),
                "department": "DEPT002",
                "outlet_code": item_doc.get("outlet_code"),
                "hospital_code": item_doc.get("hospital_code"),
                "branch_code": item_doc.get("branch_code"),
            },
            {
                "$inc": {"approved_quantity": it_qty},
                "$set": {
                    "lastmodified_by": employee_id,
                    "lastmodified_date": datetime.now(),
                },
            },
        )

        # 2) Store each usage entry into usage_detail items list with date
        existing_items.append({
            'date': formatted_date,
            'item_id': item_doc.get('item_id'),
            'name': item_doc.get('itemName') or item_doc.get('name') or '',
            'hsn': item_doc.get('hsn') or '',
            'used_qty': it_qty,
            'created_by': employee_id,
            'lastmodified_by': employee_id,
        })

    usage_detail.items = existing_items
    usage_detail.lastmodified_by = employee_id
    usage_detail.save()

    # Direct PyMongo update to ensure native BSON Array of Objects in MongoDB, bypassing Djongo JSONField stringification
    try:
        hms_db["hospital_stores_labusedqtydetail"].update_one(
            {"$or": [{"date": usage_detail.date}, {"date": used_date}]},
            {"$set": {"items": existing_items}}
        )
    except Exception:
        pass

    return Response({
        'message': 'Usage recorded successfully',
        'processed_count': len(validated_items),
        'hospital_code': hospital_code,
        'branch_code': branch_code,
        'outlet_code': auth_outlet,
    })


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def stores_lab_used_qty_report(request):
    """
    Fetch date-wise lab daily usage records within a date range (from_date to to_date).
    Matches created_by / lastmodified_by against backend_diagnostics_profile collection 
    (from dbcollection.py) on employeeId to return employeeName.
    """
    try:
        from_date = request.query_params.get('from_date') 
        to_date = request.query_params.get('to_date') 
        single_date = request.query_params.get('date')

        if single_date and not from_date and not to_date:
            from_date = single_date
            to_date = single_date

        from ..dbcollection import hms_db, profile_collection
        col = hms_db["hospital_stores_labusedqtydetail"]
        raw_docs = list(col.find({}))

        # Collect all employee IDs to resolve names in bulk
        employee_ids = set()
        for doc in raw_docs:
            if doc.get('created_by'):
                employee_ids.add(str(doc.get('created_by')).strip())
            if doc.get('lastmodified_by'):
                employee_ids.add(str(doc.get('lastmodified_by')).strip())
            items = doc.get('items') or []
            if isinstance(items, str):
                try:
                    items = json.loads(items)
                except Exception:
                    items = []
            if isinstance(items, list):
                for it in items:
                    if isinstance(it, dict):
                        if it.get('created_by'):
                            employee_ids.add(str(it.get('created_by')).strip())
                        if it.get('lastmodified_by'):
                            employee_ids.add(str(it.get('lastmodified_by')).strip())

        # Map employeeId -> employeeName from backend_diagnostics_profile collection
        employee_map = {}
        if employee_ids:
            profiles = list(profile_collection.find(
                {"employeeId": {"$in": list(employee_ids)}},
                {"employeeId": 1, "employeeName": 1, "name": 1, "_id": 0}
            ))
            for p in profiles:
                emp_id = str(p.get("employeeId") or "").strip()
                emp_name = p.get("employeeName") or p.get("name") or ""
                if emp_id and emp_name:
                    employee_map[emp_id] = emp_name

        reports = []
        flattened_items = []

        for doc in raw_docs:
            doc_date_raw = doc.get('date')
            doc_date_str = ""
            if isinstance(doc_date_raw, datetime):
                import pytz
                ist_tz = pytz.timezone("Asia/Kolkata")
                dt_u = pytz.utc.localize(doc_date_raw) if doc_date_raw.tzinfo is None else doc_date_raw
                doc_date_str = dt_u.astimezone(ist_tz).strftime('%Y-%m-%d')
            elif isinstance(doc_date_raw, dict) and '$date' in doc_date_raw:
                doc_date_str = str(doc_date_raw['$date'])[:10]
            elif doc_date_raw:
                doc_date_str = str(doc_date_raw)[:10]

            c_by = str(doc.get('created_by') or '').strip()
            m_by = str(doc.get('lastmodified_by') or '').strip()
            c_by_name = employee_map.get(c_by, c_by)
            m_by_name = employee_map.get(m_by, m_by)

            items_raw = doc.get('items') or []
            if isinstance(items_raw, str):
                try:
                    items_raw = json.loads(items_raw)
                except Exception:
                    items_raw = []
            if not isinstance(items_raw, list):
                items_raw = []

            doc_branch = doc.get('branch_code') or doc.get('branch') or doc.get('auth-branch-code') or request.query_params.get('auth-branch-code') or request.query_params.get('branch_code') or 'SHB001'
            doc_hospital = doc.get('hospital_code') or doc.get('hospital') or doc.get('auth-hospital-code') or request.query_params.get('auth-hospital-code') or request.query_params.get('hospital_code') or 'SH001'

            processed_items = []
            for it in items_raw:
                if not isinstance(it, dict):
                    continue
                it_date = str(it.get('date') or doc_date_str)[:10]

                # Filter by date range if provided
                if from_date and it_date < from_date:
                    continue
                if to_date and it_date > to_date:
                    continue

                it_c_by = str(it.get('created_by') or c_by).strip()
                it_m_by = str(it.get('lastmodified_by') or m_by).strip()

                item_obj = {
                    'date': it_date,
                    'item_id': it.get('item_id', ''),
                    'name': it.get('name', ''),
                    'hsn': it.get('hsn', ''),
                    'used_qty': it.get('used_qty', 0),
                    'created_by': it_c_by,
                    'created_by_name': employee_map.get(it_c_by, it_c_by),
                    'lastmodified_by': it_m_by,
                    'lastmodified_by_name': employee_map.get(it_m_by, it_m_by),
                    'branch_code': it.get('branch_code') or doc_branch,
                    'hospital_code': it.get('hospital_code') or doc_hospital,
                }
                processed_items.append(item_obj)
                flattened_items.append(item_obj)

            if processed_items:
                reports.append({
                    'record_date': doc_date_str,
                    'created_by': c_by,
                    'created_by_name': c_by_name,
                    'lastmodified_by': m_by,
                    'lastmodified_by_name': m_by_name,
                    'branch_code': doc_branch,
                    'hospital_code': doc_hospital,
                    'items': processed_items
                })

        # Sort descending by date
        flattened_items.sort(key=lambda x: x['date'], reverse=True)
        reports.sort(key=lambda x: x['record_date'], reverse=True)

        return Response({
            'success': True,
            'from_date': from_date,
            'to_date': to_date,
            'total_items_count': len(flattened_items),
            'reports': reports,
            'flattened_items': flattened_items
        }, status=status.HTTP_200_OK)

    except Exception as e:
        import logging
        logging.getLogger(__name__).exception("Stores operation failed")
        return Response({
            'success': False,
            'error': 'Internal server error'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# --- General Store Vendor Views ---

@api_view(['GET', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def general_store_vendor_list_create(request):
    employee_id = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')

    if request.method == 'GET':
        try:
            from ..dbcollection import hms_db
            from bson import Decimal128
            v_col = hms_db['hospital_generalstorevendor']
            raw_vendors = list(v_col.find({"is_active": True}))
            serialized_vendors = []
            for v in raw_vendors:
                doc_id = str(v.pop('_id', ''))
                v['id'] = str(v.get('vendor_id') or doc_id)
                v['_id'] = doc_id
                for k, val in list(v.items()):
                    if isinstance(val, Decimal128):
                        v[k] = float(str(val))
                    elif hasattr(val, 'isoformat'):
                        v[k] = val.isoformat()
                serialized_vendors.append(v)
            serialized_vendors.sort(key=lambda x: str(x.get('created_date') or ''), reverse=True)
            return Response({"success": True, "data": serialized_vendors}, status=status.HTTP_200_OK)
        except Exception as fast_v_err:
            print(f"Fallback to ORM for general_store_vendor: {fast_v_err}")
            vendors = list(GeneralStoreVendor.objects.filter(is_active__in=[True]))
            vendors.sort(key=lambda x: x.created_date if x.created_date else timezone.now(), reverse=True)
            serializer = GeneralStoreVendorSerializer(vendors, many=True)
            return Response({"success": True, "data": serializer.data}, status=status.HTTP_200_OK)

    elif request.method == 'POST':
        data = request.data.copy()
        if not data.get('vendor_id'):
            data['vendor_id'] = generate_custom_id(GeneralStoreVendor, 'vendor_id', 'GSV', 5)

        data['created_by'] = employee_id
        data['branch_code'] = branch_code
        data['outlet_code'] = outlet_code
        data['hospital_code'] = hospital_code

        serializer = GeneralStoreVendorSerializer(data=data)
        if serializer.is_valid():
            serializer.save()
            return Response({"success": True, "data": serializer.data}, status=status.HTTP_201_CREATED)
        return Response({"success": False, "error": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)

@api_view(['GET', 'PUT', 'PATCH', 'DELETE'])
@permission_classes([HasRoleAndDataPermission])
def general_store_vendor_detail(request, pk):
    employee_id = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')

    try:
        vendor = GeneralStoreVendor.objects.filter(pk=pk, is_active__in=[True]).first()
        if not vendor:
            return Response({"success": False, "error": "Vendor not found"}, status=status.HTTP_404_NOT_FOUND)
    except Exception as e:
        return Response({"success": False, "error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    if request.method == 'GET':
        serializer = GeneralStoreVendorSerializer(vendor)
        return Response({"success": True, "data": serializer.data}, status=status.HTTP_200_OK)

    elif request.method in ['PUT', 'PATCH']:
        data = request.data.copy()
        data['lastmodified_by'] = employee_id
        data['branch_code'] = branch_code
        data['outlet_code'] = outlet_code

        serializer = GeneralStoreVendorSerializer(vendor, data=data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return Response({"success": True, "data": serializer.data}, status=status.HTTP_200_OK)
        return Response({"success": False, "error": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)

    elif request.method == 'DELETE':
        vendor.is_active = False
        vendor.save()
        return Response({"success": True, "message": "Vendor deleted successfully"}, status=status.HTTP_200_OK)


# --- Vending Machine API Views ---

@api_view(['GET', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def vending_machine_sales_list_create(request):
    employee_id = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')

    if request.method == 'GET':
        from_date = request.query_params.get('from_date') or request.GET.get('from_date')
        to_date = request.query_params.get('to_date') or request.GET.get('to_date')
        item_id = request.query_params.get('item_id') or request.GET.get('item_id')

        qs = VendingMachineSale.objects.filter(is_active__in=[True]).order_by('-date', '-created_date')
        if from_date:
            qs = qs.filter(date__gte=from_date)
        if to_date:
            qs = qs.filter(date__lte=to_date)
        if item_id:
            qs = qs.filter(item_id=item_id)

        serializer = VendingMachineSaleSerializer(qs, many=True)
        return Response({"success": True, "data": serializer.data}, status=status.HTTP_200_OK)

    elif request.method == 'POST':
        data = request.data.copy()
        if isinstance(data, list):
            saved_records = []
            for item in data:
                if not item.get('sale_id'):
                    item['sale_id'] = generate_custom_id_without_fy(VendingMachineSale, 'sale_id', 'VMS', 8)
                item['created_by'] = employee_id
                item['branch_code'] = branch_code
                item['outlet_code'] = outlet_code
                ser = VendingMachineSaleSerializer(data=item)
                if ser.is_valid():
                    sale_inst = ser.save()
                    # Add quantity_sold to approved_quantity in ItemMaster
                    if sale_inst.item_id:
                        it_obj = ItemMaster.objects.filter(item_id=sale_inst.item_id, is_active__in=[True]).first()
                        if it_obj:
                            it_obj.approved_quantity = int(it_obj.approved_quantity or 0) + int(sale_inst.quantity_sold or 1)
                            it_obj.save()
                    saved_records.append(ser.data)
            return Response({"success": True, "data": saved_records}, status=status.HTTP_201_CREATED)

        if not data.get('sale_id'):
            data['sale_id'] = generate_custom_id_without_fy(VendingMachineSale, 'sale_id', 'VMS', 8)

        qty = int(data.get('quantity_sold') or 1)
        price = float(data.get('unit_price') or 0.0)
        data['quantity_sold'] = qty
        data['unit_price'] = price
        data['total_sales_amount'] = float(data.get('total_sales_amount') or (qty * price))
        data['created_by'] = employee_id
        data['branch_code'] = branch_code
        data['outlet_code'] = outlet_code

        serializer = VendingMachineSaleSerializer(data=data)
        if serializer.is_valid():
            sale_inst = serializer.save()
            # Add quantity_sold to approved_quantity in ItemMaster
            if sale_inst.item_id:
                it_obj = ItemMaster.objects.filter(item_id=sale_inst.item_id, is_active__in=[True]).first()
                if it_obj:
                    it_obj.approved_quantity = int(it_obj.approved_quantity or 0) + int(sale_inst.quantity_sold or 1)
                    it_obj.save()
            return Response({"success": True, "data": serializer.data}, status=status.HTTP_201_CREATED)
        return Response({"success": False, "error": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
def vending_machine_sales_import_excel(request):
    employee_id = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')

    excel_file = request.FILES.get('file')
    sales_json_list = request.data.get('items')

    imported_sales = []
    
    # If file uploaded
    if excel_file:
        try:
            import zipfile
            import xml.etree.ElementTree as ET
            from datetime import datetime

            z = zipfile.ZipFile(excel_file)
            sheet_tree = ET.fromstring(z.read('xl/worksheets/sheet1.xml'))
            rows = sheet_tree.findall('{http://schemas.openxmlformats.org/spreadsheetml/2006/main}sheetData/{http://schemas.openxmlformats.org/spreadsheetml/2006/main}row')
            
            shared_strings = []
            if 'xl/sharedStrings.xml' in z.namelist():
                tree = ET.fromstring(z.read('xl/sharedStrings.xml'))
                for elem in tree.findall('{http://schemas.openxmlformats.org/spreadsheetml/2006/main}si'):
                    text = ''.join([t.text for t in elem.findall('.//{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t') if t.text])
                    shared_strings.append(text)

            row_data_list = []
            for r in rows:
                row_vals = []
                for c in r.findall('{http://schemas.openxmlformats.org/spreadsheetml/2006/main}c'):
                    t = c.attrib.get('t')
                    v = c.find('{http://schemas.openxmlformats.org/spreadsheetml/2006/main}v')
                    val = v.text if v is not None else ''
                    if t == 's' and val != '':
                        try:
                            val = shared_strings[int(val)]
                        except Exception:
                            pass
                    row_vals.append(val)
                row_data_list.append(row_vals)

            if len(row_data_list) > 1:
                header = [str(h).strip().lower() for h in row_data_list[0]]
                
                # Map column indices
                def get_idx(candidates):
                    for cand in candidates:
                        for idx, h in enumerate(header):
                            if cand in h:
                                return idx
                    return -1

                id_idx = get_idx(['id', 'raw_id'])
                prod_id_idx = get_idx(['product id', 'product_id', 'item_id'])
                name_idx = get_idx(['name', 'product name', 'product_name'])
                brand_idx = get_idx(['brand name', 'brand'])
                cat_idx = get_idx(['category name', 'category'])
                price_idx = get_idx(['price', 'rate', 'amount'])
                created_idx = get_idx(['createdat', 'created_at', 'date'])
                qty_idx = get_idx(['qty', 'quantity', 'sold'])
                img_idx = get_idx(['imagelink', 'image_link', 'image'])

                for row in row_data_list[1:]:
                    if not row or not any(row):
                        continue
                    p_name = row[name_idx] if name_idx != -1 and name_idx < len(row) else 'Vending Item'
                    p_id = row[prod_id_idx] if prod_id_idx != -1 and prod_id_idx < len(row) else ''
                    p_price_str = row[price_idx] if price_idx != -1 and price_idx < len(row) else '0'
                    p_date_str = row[created_idx] if created_idx != -1 and created_idx < len(row) else ''
                    p_qty_str = row[qty_idx] if qty_idx != -1 and qty_idx < len(row) else '1'
                    brand_name = row[brand_idx] if brand_idx != -1 and brand_idx < len(row) else ''
                    cat_name = row[cat_idx] if cat_idx != -1 and cat_idx < len(row) else ''
                    image_link = row[img_idx] if img_idx != -1 and img_idx < len(row) else None

                    try:
                        price = float(p_price_str)
                    except Exception:
                        price = 0.0

                    try:
                        qty = int(float(p_qty_str))
                    except Exception:
                        qty = 1

                    sale_date = timezone.now().date()
                    if p_date_str:
                        for fmt in ("%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d", "%Y-%m-%d"):
                            try:
                                sale_date = datetime.strptime(p_date_str.strip(), fmt).date()
                                break
                            except Exception:
                                pass

                    # Dynamic resolution for Group, GroupType, Department, Category, Vendor
                    grp = Group.objects.filter(group_name__iexact='Vending Machine', is_active__in=[True]).first()
                    if not grp:
                        grp_id = generate_custom_id_without_fy(Group, 'group_id', 'GRP', 5)
                        grp = Group.objects.create(group_id=grp_id, group_name='Vending Machine', is_active=True, created_by=employee_id, branch_code=branch_code, outlet_code=outlet_code)

                    grpt = GroupType.objects.filter(group_type_name__iexact='Vending Machine', is_active__in=[True]).first()
                    if not grpt:
                        grpt_id = generate_custom_id_without_fy(GroupType, 'group_type_id', 'GRPT', 5)
                        grpt = GroupType.objects.create(group_type_id=grpt_id, group_type_name='Vending Machine', is_active=True, created_by=employee_id, branch_code=branch_code, outlet_code=outlet_code)

                    dept = Department.objects.filter(department_name__iexact='Vending Machine', is_active__in=[True]).first()
                    if not dept:
                        dept_id = generate_custom_id_without_fy(Department, 'department_id', 'DPT', 5)
                        dept = Department.objects.create(department_id=dept_id, department_name='Vending Machine', is_active=True, created_by=employee_id, branch_code=branch_code, outlet_code=outlet_code)

                    cat_obj = None
                    if cat_name:
                        cat_obj = Category.objects.filter(category_name__iexact=cat_name.strip(), is_active__in=[True]).first()
                        if not cat_obj:
                            cat_id = generate_custom_id_without_fy(Category, 'category_id', 'VMC', 5)
                            cat_obj = Category.objects.create(category_id=cat_id, category_name=cat_name.strip(), is_active=True, created_by=employee_id, branch_code=branch_code, outlet_code=outlet_code)

                    vendor_obj = None
                    if brand_name:
                        vendor_obj = GeneralStoreVendor.objects.filter(name__iexact=brand_name.strip(), is_active__in=[True]).first()
                        if not vendor_obj:
                            vendor_id = generate_custom_id(GeneralStoreVendor, 'vendor_id', 'GSV', 5)
                            vendor_obj = GeneralStoreVendor.objects.create(vendor_id=vendor_id, name=brand_name.strip(), vendor_type='BOTH', is_active=True, created_by=employee_id, branch_code=branch_code, outlet_code=outlet_code)

                    # Auto-match or create/update ItemMaster with proper IDs and add approved_quantity
                    item_master_obj = None
                    if p_id:
                        item_master_obj = ItemMaster.objects.filter(item_id=p_id, is_active__in=[True]).first()
                    if not item_master_obj and p_name:
                        item_master_obj = ItemMaster.objects.filter(itemName__iexact=p_name.strip(), is_active__in=[True]).first()

                    if not item_master_obj:
                        item_master_obj = ItemMaster(item_id=p_id or generate_custom_id(ItemMaster, 'item_id', 'ITM', 7))

                    item_master_obj.itemName = p_name.strip()
                    item_master_obj.group = grp.group_id if grp else None
                    item_master_obj.group_type = grpt.group_type_id if grpt else None
                    item_master_obj.category = cat_obj.category_id if cat_obj else item_master_obj.category
                    item_master_obj.department = dept.department_id if dept else item_master_obj.department
                    item_master_obj.supplier = vendor_obj.vendor_id if vendor_obj else item_master_obj.supplier
                    item_master_obj.manufacturer = vendor_obj.vendor_id if vendor_obj else item_master_obj.manufacturer
                    item_master_obj.unit_price = price if price > 0 else (item_master_obj.unit_price or 0.00)
                    item_master_obj.approved_quantity = int(item_master_obj.approved_quantity or 0) + qty
                    item_master_obj.is_VM = True
                    item_master_obj.is_active = True
                    item_master_obj.created_by = item_master_obj.created_by or employee_id
                    item_master_obj.branch_code = item_master_obj.branch_code or branch_code
                    item_master_obj.outlet_code = item_master_obj.outlet_code or outlet_code
                    item_master_obj.save()

                    sale_rec = VendingMachineSale(
                        sale_id=generate_custom_id_without_fy(VendingMachineSale, 'sale_id', 'VMS', 8),
                        item_id=item_master_obj.item_id if item_master_obj else p_id,
                        product_name=p_name.strip(),
                        brand_id=vendor_obj.vendor_id if vendor_obj else None,
                        brand_name=vendor_obj.name if vendor_obj else brand_name.strip(),
                        category_id=cat_obj.category_id if cat_obj else None,
                        category_name=cat_obj.category_name if cat_obj else cat_name.strip(),
                        unit_price=price,
                        quantity_sold=qty,
                        total_sales_amount=price * qty,
                        date=sale_date,
                        image_link=image_link,
                        excel_product_id=p_id,
                        source='EXCEL_IMPORT',
                        created_by=employee_id,
                        branch_code=branch_code,
                        outlet_code=outlet_code
                    )
                    sale_rec.save()
                    imported_sales.append(VendingMachineSaleSerializer(sale_rec).data)

        except Exception as e:
            return Response({"success": False, "error": f"Failed to parse Excel file: {str(e)}"}, status=status.HTTP_400_BAD_REQUEST)

    elif sales_json_list:
        if isinstance(sales_json_list, str):
            sales_json_list = json.loads(sales_json_list)
        for item in sales_json_list:
            p_name = item.get('name') or item.get('product_name') or 'Vending Item'
            p_id = item.get('Product Id') or item.get('product_id') or item.get('item_id') or ''
            brand_name = item.get('Brand Name') or item.get('brand_name') or item.get('brand') or ''
            cat_name = item.get('Category Name') or item.get('category_name') or item.get('category') or ''
            price = float(item.get('Price') or item.get('price') or 0.0)
            qty = int(item.get('quantity_sold') or item.get('quantity') or 1)
            p_date_str = item.get('createdAt') or item.get('date') or ''
            image_link = item.get('imageLink') or item.get('image_link') or None

            sale_date = timezone.now().date()
            if p_date_str:
                for fmt in ("%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d", "%Y-%m-%d"):
                    try:
                        sale_date = datetime.strptime(str(p_date_str).strip(), fmt).date()
                        break
                    except Exception:
                        pass

            # Dynamic resolution
            grp = Group.objects.filter(group_name__iexact='Vending Machine', is_active__in=[True]).first()
            grpt = GroupType.objects.filter(group_type_name__iexact='Vending Machine', is_active__in=[True]).first()
            dept = Department.objects.filter(department_name__iexact='Vending Machine', is_active__in=[True]).first()

            cat_obj = None
            if cat_name:
                cat_obj = Category.objects.filter(category_name__iexact=cat_name.strip(), is_active__in=[True]).first()
                if not cat_obj:
                    cat_id = generate_custom_id_without_fy(Category, 'category_id', 'VMC', 5)
                    cat_obj = Category.objects.create(category_id=cat_id, category_name=cat_name.strip(), is_active=True, created_by=employee_id, branch_code=branch_code, outlet_code=outlet_code)

            vendor_obj = None
            if brand_name:
                vendor_obj = GeneralStoreVendor.objects.filter(name__iexact=brand_name.strip(), is_active__in=[True]).first()
                if not vendor_obj:
                    vendor_id = generate_custom_id(GeneralStoreVendor, 'vendor_id', 'GSV', 5)
                    vendor_obj = GeneralStoreVendor.objects.create(vendor_id=vendor_id, name=brand_name.strip(), vendor_type='BOTH', is_active=True, created_by=employee_id, branch_code=branch_code, outlet_code=outlet_code)

            item_master_obj = None
            if p_id:
                item_master_obj = ItemMaster.objects.filter(item_id=p_id, is_active__in=[True]).first()
            if not item_master_obj and p_name:
                item_master_obj = ItemMaster.objects.filter(itemName__iexact=p_name.strip(), is_active__in=[True]).first()

            if not item_master_obj:
                item_master_obj = ItemMaster(item_id=p_id or generate_custom_id(ItemMaster, 'item_id', 'ITM', 7))

            item_master_obj.itemName = p_name.strip()
            item_master_obj.group = grp.group_id if grp else None
            item_master_obj.group_type = grpt.group_type_id if grpt else None
            item_master_obj.category = cat_obj.category_id if cat_obj else item_master_obj.category
            item_master_obj.department = dept.department_id if dept else item_master_obj.department
            item_master_obj.supplier = vendor_obj.vendor_id if vendor_obj else item_master_obj.supplier
            item_master_obj.manufacturer = vendor_obj.vendor_id if vendor_obj else item_master_obj.manufacturer
            item_master_obj.unit_price = price if price > 0 else (item_master_obj.unit_price or 0.00)
            item_master_obj.approved_quantity = int(item_master_obj.approved_quantity or 0) + qty
            item_master_obj.is_VM = True
            item_master_obj.is_active = True
            item_master_obj.created_by = item_master_obj.created_by or employee_id
            item_master_obj.branch_code = item_master_obj.branch_code or branch_code
            item_master_obj.outlet_code = item_master_obj.outlet_code or outlet_code
            item_master_obj.save()

            sale_rec = VendingMachineSale(
                sale_id=generate_custom_id_without_fy(VendingMachineSale, 'sale_id', 'VMS', 8),
                item_id=item_master_obj.item_id if item_master_obj else p_id,
                product_name=p_name.strip(),
                brand_id=vendor_obj.vendor_id if vendor_obj else None,
                brand_name=vendor_obj.name if vendor_obj else brand_name.strip(),
                category_id=cat_obj.category_id if cat_obj else None,
                category_name=cat_obj.category_name if cat_obj else cat_name.strip(),
                unit_price=price,
                quantity_sold=qty,
                total_sales_amount=price * qty,
                date=sale_date,
                image_link=image_link,
                excel_product_id=p_id,
                source='EXCEL_IMPORT',
                created_by=employee_id,
                branch_code=branch_code,
                outlet_code=outlet_code
            )
            sale_rec.save()
            imported_sales.append(VendingMachineSaleSerializer(sale_rec).data)

    return Response({
        "success": True,
        "message": f"Successfully imported {len(imported_sales)} sales records.",
        "data": imported_sales
    }, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def vending_machine_report(request):
    from_date_str = request.query_params.get('from_date') or request.GET.get('from_date')
    to_date_str = request.query_params.get('to_date') or request.GET.get('to_date')

    def _safe_num(v):
        if v is None or v == '':
            return 0.0
        try:
            return float(str(v))
        except Exception:
            return 0.0

    # 1. Load Category & Department mappings
    cat_map = {
        c.category_id: c.category_name
        for c in Category.objects.filter(is_active__in=[True])
        if c.category_id and c.category_name
    }
    dept_map = {}
    for doc in department_collection.find({'is_active': True}):
        code = doc.get('department_code') or doc.get('department_id') or str(doc.get('_id'))
        name = doc.get('department_name')
        if code and name:
            dept_map[str(code)] = name
    for d in Department.objects.filter(is_active__in=[True]):
        if d.department_id and d.department_name and str(d.department_id) not in dept_map:
            dept_map[str(d.department_id)] = d.department_name

    vendor_map = {
        str(v.vendor_id): v.name
        for v in GeneralStoreVendor.objects.filter(is_active__in=[True])
        if v.vendor_id and v.name
    }

    # 2. Get all VM items and index ItemMaster
    vm_items = list(ItemMaster.objects.filter(is_VM__in=[True], is_active__in=[True]))
    all_active_items = list(ItemMaster.objects.filter(is_active__in=[True]))
    item_master_by_id = {item.item_id: item for item in all_active_items if item.item_id}
    item_master_by_name = {item.itemName.strip().lower(): item for item in all_active_items if item.itemName}

    # 3. Fetch Sales
    sales_qs = VendingMachineSale.objects.filter(is_active__in=[True])
    if from_date_str:
        sales_qs = sales_qs.filter(date__gte=from_date_str)
    if to_date_str:
        sales_qs = sales_qs.filter(date__lte=to_date_str)

    # 4. Fetch Approved GRNs
    grn_qs = storesGRN.objects.filter(is_active__in=[True], is_approved__in=[True])
    if from_date_str:
        grn_qs = grn_qs.filter(date__gte=from_date_str)
    if to_date_str:
        grn_qs = grn_qs.filter(date__lte=to_date_str)

    # 5. Process and Aggregate Sales by Canonical Product Key
    sales_by_item = {}
    for sale in sales_qs:
        matched_item = None
        if sale.item_id and sale.item_id in item_master_by_id:
            matched_item = item_master_by_id[sale.item_id]
        elif sale.product_name and sale.product_name.strip().lower() in item_master_by_name:
            matched_item = item_master_by_name[sale.product_name.strip().lower()]

        canonical_key = matched_item.item_id if matched_item else (sale.item_id or sale.product_name.strip())
        prod_name = matched_item.itemName if matched_item else sale.product_name.strip()
        
        qty = int(sale.quantity_sold or 0)
        u_price = _safe_num(sale.unit_price)
        s_amt = _safe_num(sale.total_sales_amount)
        if s_amt == 0 and qty > 0 and u_price > 0:
            s_amt = qty * u_price

        if canonical_key not in sales_by_item:
            sales_by_item[canonical_key] = {
                'product_name': prod_name,
                'item_id': canonical_key,
                'quantity_sold': 0,
                'total_sales_amount': 0.0,
                'unit_price': u_price,
                'matched_item': matched_item
            }
        
        sales_by_item[canonical_key]['quantity_sold'] += qty
        sales_by_item[canonical_key]['total_sales_amount'] += s_amt
        if u_price > 0:
            sales_by_item[canonical_key]['unit_price'] = u_price

    # 6. Process and Aggregate GRNs by Canonical Product Key
    grn_by_item = {}
    for grn in grn_qs:
        items = grn.items
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except Exception:
                items = []
        if not isinstance(items, list):
            continue

        for it in items:
            it_id = str(it.get('item_id') or it.get('id') or '').strip()
            it_name = str(it.get('itemName') or it.get('name') or '').strip()
            qty = int(it.get('quantity') or 0)
            free = int(it.get('free') or 0)
            total_qty = qty + free
            cost_amt = _safe_num(
                it.get('purchaseCost') or 
                it.get('total_amount') or 
                it.get('itemValue') or 
                it.get('baseAmount') or 
                (total_qty * _safe_num(it.get('unitPrice')))
            )

            matched_item = None
            if it_id and it_id in item_master_by_id:
                matched_item = item_master_by_id[it_id]
            elif it_name and it_name.lower() in item_master_by_name:
                matched_item = item_master_by_name[it_name.lower()]

            canonical_key = matched_item.item_id if matched_item else (it_id or it_name)
            prod_name = matched_item.itemName if matched_item else it_name

            if not canonical_key:
                continue

            if canonical_key not in grn_by_item:
                grn_by_item[canonical_key] = {
                    'item_id': canonical_key,
                    'product_name': prod_name,
                    'grn_qty': 0,
                    'grn_value': 0.0,
                    'matched_item': matched_item
                }
            grn_by_item[canonical_key]['grn_qty'] += total_qty
            grn_by_item[canonical_key]['grn_value'] += cost_amt

    # 7. Collect unique items in order
    seen_keys = set()
    all_keys = []

    for item in vm_items:
        if item.item_id and item.item_id not in seen_keys:
            seen_keys.add(item.item_id)
            all_keys.append(item.item_id)

    for key in sales_by_item.keys():
        if key not in seen_keys:
            seen_keys.add(key)
            all_keys.append(key)

    for key, g_info in grn_by_item.items():
        if key not in seen_keys:
            if g_info.get('matched_item') and g_info['matched_item'].is_VM:
                seen_keys.add(key)
                all_keys.append(key)

    report_list = []
    total_sales_qty_sum = 0
    total_sales_val_sum = 0.0
    total_grn_qty_sum = 0
    total_grn_val_sum = 0.0
    total_margin_sum = 0.0

    for key in all_keys:
        item_master = item_master_by_id.get(key)
        if not item_master and key in item_master_by_name:
            item_master = item_master_by_name[key]

        s_info = sales_by_item.get(key, {})
        g_info = grn_by_item.get(key, {})

        prod_name = (
            (item_master.itemName if item_master else None) or 
            s_info.get('product_name') or 
            g_info.get('product_name') or 
            key
        )
        item_id_val = (
            (item_master.item_id if item_master else None) or 
            s_info.get('item_id') or 
            g_info.get('item_id') or 
            key
        )

        s_qty = s_info.get('quantity_sold', 0)
        s_val = s_info.get('total_sales_amount', 0.0)
        
        unit_price = s_info.get('unit_price')
        if not unit_price or unit_price <= 0:
            unit_price = _safe_num(item_master.unit_price if item_master else 0.0)

        if s_val == 0.0 and s_qty > 0 and unit_price > 0:
            s_val = s_qty * unit_price

        g_qty = g_info.get('grn_qty', 0)
        g_val = g_info.get('grn_value', 0.0)
        avg_grn_unit_cost = round(g_val / g_qty, 2) if g_qty > 0 else 0.0

        total_qty = safe_float(getattr(item_master, 'total_quantity', 0) if item_master else 0)
        opening_qty = safe_float(getattr(item_master, 'opening_stock', 0) if item_master else 0)
        approved_qty = safe_float(getattr(item_master, 'approved_quantity', 0) if item_master else 0)
        available_stock = max(0, total_qty + opening_qty - approved_qty)

        cost_per_unit = avg_grn_unit_cost if avg_grn_unit_cost > 0 else 0.0
        cogs = s_qty * cost_per_unit
        item_margin = round(s_val - cogs, 2) if s_qty > 0 else 0.0

        total_sales_qty_sum += s_qty
        total_sales_val_sum += s_val
        total_grn_qty_sum += g_qty
        total_grn_val_sum += g_val
        total_margin_sum += item_margin

        cat_raw = item_master.category if item_master else '-'
        cat_display = cat_map.get(cat_raw) or cat_raw or '-'

        dept_raw = item_master.department if item_master else '-'
        dept_display = dept_map.get(dept_raw) or dept_raw or '-'

        supp_raw = item_master.supplier if item_master else '-'
        supp_display = vendor_map.get(str(supp_raw)) or supp_raw or '-'

        report_list.append({
            'item_id': item_id_val,
            'product_name': prod_name,
            'category': cat_display,
            'category_code': cat_raw,
            'department': dept_display,
            'department_code': dept_raw,
            'supplier': supp_display,
            'supplier_code': supp_raw,
            'unit_price': round(unit_price, 2),
            'sales_qty': s_qty,
            'sales_value': round(s_val, 2),
            'grn_received_qty': g_qty,
            'grn_total_value': round(g_val, 2),
            'avg_grn_unit_cost': avg_grn_unit_cost,
            'total_quantity': total_qty,
            'approved_quantity': approved_qty,
            'available_quantity': available_stock,
            'current_master_stock': total_qty,
            'stock_balance': available_stock,
            'estimated_margin': item_margin,
            'is_VM': True if item_master else False
        })

    summary = {
        'total_vm_products': len(report_list),
        'total_sales_quantity': total_sales_qty_sum,
        'total_sales_value': round(total_sales_val_sum, 2),
        'total_grn_quantity': total_grn_qty_sum,
        'total_grn_value': round(total_grn_val_sum, 2),
        'total_master_stock': sum(it.get('total_quantity', 0) for it in report_list),
        'total_approved_quantity': sum(it.get('approved_quantity', 0) for it in report_list),
        'total_available_stock': sum(it.get('available_quantity', 0) for it in report_list),
        'net_margin': round(total_margin_sum, 2)
    }

    return Response({
        "success": True,
        "summary": summary,
        "data": report_list
    }, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def stores_grn_supplier_report(request):
    from_date = request.query_params.get('from_date') or request.GET.get('from_date')
    to_date = request.query_params.get('to_date') or request.GET.get('to_date')
    vendor_id = request.query_params.get('vendor_id') or request.GET.get('vendor_id')
    search_query = request.query_params.get('search') or request.GET.get('search') or ''
    department_filter = request.query_params.get('department') or request.GET.get('department')
    purchase_category = (request.query_params.get('purchase_category') or request.GET.get('purchase_category') or request.query_params.get('category') or request.GET.get('category') or '').strip()

    # Get all active vendors
    vendors_qs = GeneralStoreVendor.objects.filter(is_active__in=[True])
    vendor_map = {str(v.vendor_id): v.name for v in vendors_qs}
    all_vendors = [{'vendor_id': str(v.vendor_id), 'name': v.name} for v in vendors_qs if v.vendor_id and v.name]
    all_vendors.sort(key=lambda x: str(x['name']).lower())

    # Fetch GRNs - active GRNs (both Approved and Pending), filter strictly on invoice_date (falling back to date if invoice_date is null)
    date_type = (request.query_params.get('date_type') or request.GET.get('date_type') or 'grn').strip().lower()
    use_invoice_date = date_type in ('invoice', 'invoice_date', 'inv')

    grn_qs = storesGRN.objects.filter(is_active__in=[True])
    if use_invoice_date:
        if from_date and to_date:
            grn_qs = grn_qs.filter(
                Q(invoice_date__gte=from_date, invoice_date__lte=to_date) |
                Q(invoice_date__isnull=True, date__gte=from_date, date__lte=to_date)
            )
        elif from_date:
            grn_qs = grn_qs.filter(
                Q(invoice_date__gte=from_date) |
                Q(invoice_date__isnull=True, date__gte=from_date)
            )
        elif to_date:
            grn_qs = grn_qs.filter(
                Q(invoice_date__lte=to_date) |
                Q(invoice_date__isnull=True, date__lte=to_date)
            )
    else:
        if from_date and to_date:
            grn_qs = grn_qs.filter(
                Q(date__gte=from_date, date__lte=to_date) |
                Q(date__isnull=True, invoice_date__gte=from_date, invoice_date__lte=to_date)
            )
        elif from_date:
            grn_qs = grn_qs.filter(
                Q(date__gte=from_date) |
                Q(date__isnull=True, invoice_date__gte=from_date)
            )
        elif to_date:
            grn_qs = grn_qs.filter(
                Q(date__lte=to_date) |
                Q(date__isnull=True, invoice_date__lte=to_date)
            )
    if vendor_id:
        grn_qs = grn_qs.filter(vendor_id=vendor_id)
    if department_filter and department_filter != 'ALL':
        dept_str = str(department_filter).strip()
        dept_candidates = get_department_candidates(dept_str)
        q_dept = Q()
        for cand in dept_candidates:
            q_dept |= Q(department=cand) | Q(department__iexact=cand)
        grn_qs = grn_qs.filter(q_dept)

    # Group GRNs by Supplier
    supplier_groups = {}
    total_grns_count = 0
    grand_total_amount = 0.0
    grand_total_paid = 0.0
    grand_pending_amount = 0.0
    grand_tax_amount = 0.0

    for grn in grn_qs:
        if getattr(grn, 'is_cancelled', False) or not _grn_matches_purchase_category(grn, purchase_category):
            continue
        v_id = str(grn.vendor_id or 'UNKNOWN')
        v_name = vendor_map.get(v_id) or v_id

        # Search filter match
        if search_query:
            sq = search_query.lower()
            if sq not in v_name.lower() and sq not in v_id.lower() and sq not in str(grn.grn_number).lower() and sq not in str(grn.invoice_no).lower():
                continue

        if v_id not in supplier_groups:
            supplier_groups[v_id] = {
                'vendor_id': v_id,
                'vendor_name': v_name,
                'total_grns': 0,
                'taxable_amount': 0.0,
                'tax_amount': 0.0,
                'total_amount': 0.0,
                'total_paid': 0.0,
                'pending_amount': 0.0,
                'total_items_qty': 0,
                'grns': []
            }

        # Calculate GRN items count & amounts
        items = grn.items
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except Exception:
                items = []
        if not isinstance(items, list):
            items = []

        def _safe_num(v):
            if v is None or v == '':
                return 0.0
            try:
                return float(str(v))
            except Exception:
                return 0.0

        item_qty = 0
        for it in items:
            if isinstance(it, dict):
                q = _safe_num(it.get('quantity'))
                f = _safe_num(it.get('free'))
                item_qty += int(q + f)
        
        round_amt = _safe_num(getattr(grn, 'round_amount', 0))
        tot_amt = _safe_num(grn.net_invoice_amount) or (_safe_num(grn.total_amount) + round_amt)
        tot_paid = _safe_num(grn.total_amount_paid)
        pend_amt = max(0.0, tot_amt - tot_paid)
        tax_amt = _safe_num(grn.cgst) + _safe_num(grn.sgst) + _safe_num(grn.igst) + _safe_num(grn.local_tax)
        taxable_amt = _safe_num(grn.taxable_amount) or max(0.0, tot_amt - tax_amt - round_amt)

        group = supplier_groups[v_id]
        group['total_grns'] += 1
        group['taxable_amount'] += taxable_amt
        group['tax_amount'] += tax_amt
        group['total_amount'] += tot_amt
        group['total_paid'] += tot_paid
        group['pending_amount'] += pend_amt
        group['total_items_qty'] += item_qty

        group['grns'].append({
            'grn_number': grn.grn_number,
            'date': grn.date,
            'invoice_no': grn.invoice_no,
            'invoice_date': grn.invoice_date,
            'round_amount': round(round_amt, 2),
            'total_amount': round(tot_amt, 2),
            'total_paid': round(tot_paid, 2),
            'pending_amount': round(pend_amt, 2),
            'items_count': len(items),
            'items': items,
            'is_approved': grn.is_approved
        })

        total_grns_count += 1
        grand_total_amount += tot_amt
        grand_total_paid += tot_paid
        grand_pending_amount += pend_amt
        grand_tax_amount += tax_amt

    # Fetch unified purchase returns from hospital_purchasereturn AND hospital_storespurchasereturn
    from hospital.Views.mongo_utils import get_unified_purchase_returns
    unified_returns = get_unified_purchase_returns(
        from_date=from_date,
        to_date=to_date,
        vendor_id=vendor_id,
        search_query=search_query,
        vendor_map=vendor_map,
        department=department_filter,
        purchase_category=purchase_category
    )

    total_returns_count = 0
    grand_return_amount = 0.0

    for ret in unified_returns:
        v_id = str(ret.get('vendor_id') or 'UNKNOWN')
        v_name = ret.get('vendor_name') or vendor_map.get(v_id) or v_id
        ret_amt = _safe_num(ret.get('total_amount'))

        if v_id not in supplier_groups:
            supplier_groups[v_id] = {
                'vendor_id': v_id,
                'vendor_name': v_name,
                'total_grns': 0,
                'taxable_amount': 0.0,
                'tax_amount': 0.0,
                'total_amount': 0.0,
                'total_paid': 0.0,
                'pending_amount': 0.0,
                'total_items_qty': 0,
                'grns': [],
                'total_returns': 0,
                'return_amount': 0.0,
                'net_amount': 0.0,
                'returns': []
            }

        group = supplier_groups[v_id]
        if 'total_returns' not in group:
            group['total_returns'] = 0
            group['return_amount'] = 0.0
            group['net_amount'] = group.get('total_amount', 0.0)
            group['returns'] = []

        group['total_returns'] += 1
        group['return_amount'] += ret_amt
        group['returns'].append(ret)

        total_returns_count += 1
        grand_return_amount += ret_amt

    supplier_list = list(supplier_groups.values())
    supplier_list.sort(key=lambda s: str(s.get('vendor_name', '')).lower())
    for s in supplier_list:
        # Sort GRN invoices inside each supplier by invoice date and grn date in ascending order
        s['grns'].sort(key=lambda g: (str(g.get('invoice_date') or g.get('date') or ''), str(g.get('date') or '')))
        if 'returns' in s and isinstance(s['returns'], list):
            s['returns'].sort(key=lambda r: str(r.get('date') or ''))
        s['taxable_amount'] = round(s['taxable_amount'], 2)
        s['tax_amount'] = round(s['tax_amount'], 2)
        s['total_amount'] = round(s['total_amount'], 2)
        s['total_paid'] = round(s['total_paid'], 2)
        s['pending_amount'] = round(s['pending_amount'], 2)
        s['total_returns'] = s.get('total_returns', 0)
        s['return_amount'] = round(s.get('return_amount', 0.0), 2)
        s['net_amount'] = round(s['total_amount'] - s['return_amount'], 2)
        s['returns'] = s.get('returns', [])

    summary = {
        'total_suppliers': len(supplier_list),
        'total_grns': total_grns_count,
        'grand_tax_amount': round(grand_tax_amount, 2),
        'grand_total_amount': round(grand_total_amount, 2),
        'grand_total_paid': round(grand_total_paid, 2),
        'grand_pending_amount': round(grand_pending_amount, 2),
        'total_returns': total_returns_count,
        'grand_return_amount': round(grand_return_amount, 2),
        'grand_net_amount': round(grand_total_amount - grand_return_amount, 2)
    }

    return Response({
        "success": True,
        "summary": summary,
        "data": supplier_list,
        "vendors": all_vendors
    }, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def stores_grn_date_report(request):
    """
    Date-Based Stores GRN Report:
    Groups goods received notes (hospital_storesgrn) and purchase returns / debit notes (hospital_storespurchasereturn)
    by date with day of week, supplier count, gross purchases, returns, and net purchases.
    """
    from_date = request.query_params.get('from_date') or request.GET.get('from_date')
    to_date = request.query_params.get('to_date') or request.GET.get('to_date')
    vendor_id = request.query_params.get('vendor_id') or request.GET.get('vendor_id')
    search_query = request.query_params.get('search') or request.GET.get('search') or ''
    department_filter = request.query_params.get('department') or request.GET.get('department')
    purchase_category = (request.query_params.get('purchase_category') or request.GET.get('purchase_category') or request.query_params.get('category') or request.GET.get('category') or '').strip()

    vendors_qs = GeneralStoreVendor.objects.filter(is_active__in=[True])
    vendor_map = {str(v.vendor_id): v.name for v in vendors_qs}
    all_vendors = [{'vendor_id': str(v.vendor_id), 'name': v.name} for v in vendors_qs if v.vendor_id and v.name]
    all_vendors.sort(key=lambda x: str(x['name']).lower())

    date_type = (request.query_params.get('date_type') or request.GET.get('date_type') or 'grn').strip().lower()
    use_invoice_date = date_type in ('invoice', 'invoice_date', 'inv')

    grn_qs = storesGRN.objects.filter(is_active__in=[True])
    if use_invoice_date:
        if from_date and to_date:
            grn_qs = grn_qs.filter(
                Q(invoice_date__gte=from_date, invoice_date__lte=to_date) |
                Q(invoice_date__isnull=True, date__gte=from_date, date__lte=to_date)
            )
        elif from_date:
            grn_qs = grn_qs.filter(
                Q(invoice_date__gte=from_date) |
                Q(invoice_date__isnull=True, date__gte=from_date)
            )
        elif to_date:
            grn_qs = grn_qs.filter(
                Q(invoice_date__lte=to_date) |
                Q(invoice_date__isnull=True, date__lte=to_date)
            )
    else:
        if from_date and to_date:
            grn_qs = grn_qs.filter(
                Q(date__gte=from_date, date__lte=to_date) |
                Q(date__isnull=True, invoice_date__gte=from_date, invoice_date__lte=to_date)
            )
        elif from_date:
            grn_qs = grn_qs.filter(
                Q(date__gte=from_date) |
                Q(date__isnull=True, invoice_date__gte=from_date)
            )
        elif to_date:
            grn_qs = grn_qs.filter(
                Q(date__lte=to_date) |
                Q(date__isnull=True, invoice_date__lte=to_date)
            )
    if vendor_id and vendor_id != 'all':
        grn_qs = grn_qs.filter(vendor_id=vendor_id)
    if department_filter and department_filter != 'ALL':
        dept_str = str(department_filter).strip()
        dept_candidates = get_department_candidates(dept_str)
        q_dept = Q()
        for cand in dept_candidates:
            q_dept |= Q(department=cand) | Q(department__iexact=cand)
        grn_qs = grn_qs.filter(q_dept)

    def _safe_num(v):
        if v is None or v == '':
            return 0.0
        try:
            return float(str(v))
        except Exception:
            return 0.0

    def _format_date(d):
        if not d:
            return ""
        if hasattr(d, 'strftime'):
            return d.strftime('%Y-%m-%d')
        return str(d).strip()[:10]

    date_groups = {}
    total_grns_count = 0
    grand_total_amount = 0.0
    grand_total_paid = 0.0
    grand_pending_amount = 0.0
    grand_tax_amount = 0.0

    for grn in grn_qs:
        if getattr(grn, 'is_cancelled', False) or not _grn_matches_purchase_category(grn, purchase_category):
            continue
        if use_invoice_date:
            d_str = _format_date(grn.invoice_date)
            if not d_str:
                d_str = _format_date(grn.date)
        else:
            d_str = _format_date(grn.date)
            if not d_str:
                d_str = _format_date(grn.invoice_date)
        if not d_str:
            d_str = _format_date(grn.created_date)
        if not d_str:
            d_str = "UNKNOWN"

        v_id = str(grn.vendor_id or 'UNKNOWN')
        v_name = vendor_map.get(v_id) or v_id

        # Items
        items = grn.items
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except Exception:
                items = []
        if not isinstance(items, list):
            items = []

        item_qty = 0
        for it in items:
            if isinstance(it, dict):
                q = _safe_num(it.get('quantity'))
                f = _safe_num(it.get('free'))
                item_qty += int(q + f)

        round_amt = _safe_num(getattr(grn, 'round_amount', 0))
        tot_amt = _safe_num(grn.net_invoice_amount) or (_safe_num(grn.total_amount) + round_amt)
        tot_paid = _safe_num(grn.total_amount_paid)
        pend_amt = max(0.0, tot_amt - tot_paid)
        tax_amt = _safe_num(grn.cgst) + _safe_num(grn.sgst) + _safe_num(grn.igst) + _safe_num(grn.local_tax)
        taxable_amt = _safe_num(grn.taxable_amount) or max(0.0, tot_amt - tax_amt - round_amt)

        if d_str not in date_groups:
            dow = ""
            try:
                dow = datetime.strptime(d_str, '%Y-%m-%d').strftime('%A')
            except Exception:
                pass
            date_groups[d_str] = {
                'date': d_str,
                'day_of_week': dow,
                'total_grns': 0,
                'suppliers': set(),
                'taxable_amount': 0.0,
                'tax_amount': 0.0,
                'total_amount': 0.0,
                'total_paid': 0.0,
                'pending_amount': 0.0,
                'total_items_qty': 0,
                'grns': [],
                'total_returns': 0,
                'return_amount': 0.0,
                'net_amount': 0.0,
                'returns': []
            }

        dg = date_groups[d_str]
        dg['total_grns'] += 1
        dg['suppliers'].add(v_name)
        dg['taxable_amount'] += taxable_amt
        dg['tax_amount'] += tax_amt
        dg['total_amount'] += tot_amt
        dg['total_paid'] += tot_paid
        dg['pending_amount'] += pend_amt
        dg['total_items_qty'] += item_qty

        dg['grns'].append({
            'grn_number': grn.grn_number,
            'date': d_str,
            'invoice_no': grn.invoice_no,
            'invoice_date': _format_date(grn.invoice_date),
            'vendor_id': v_id,
            'vendor_name': v_name,
            'department': grn.department or '',
            'round_amount': round(round_amt, 2),
            'tax_amount': round(tax_amt, 2),
            'total_amount': round(tot_amt, 2),
            'total_paid': round(tot_paid, 2),
            'pending_amount': round(pend_amt, 2),
            'items_count': len(items),
            'items': items,
            'is_approved': grn.is_approved
        })

        total_grns_count += 1
        grand_total_amount += tot_amt
        grand_total_paid += tot_paid
        grand_pending_amount += pend_amt
        grand_tax_amount += tax_amt

    # Fetch unified purchase returns from hospital_purchasereturn AND hospital_storespurchasereturn
    from hospital.Views.mongo_utils import get_unified_purchase_returns
    unified_returns = get_unified_purchase_returns(
        from_date=from_date,
        to_date=to_date,
        vendor_id=vendor_id,
        search_query=search_query,
        vendor_map=vendor_map,
        department=department_filter,
        purchase_category=purchase_category
    )

    total_returns_count = 0
    grand_return_amount = 0.0

    for ret in unified_returns:
        d_str = ret.get('date') or 'UNKNOWN'
        v_name = ret.get('vendor_name') or 'UNKNOWN'
        ret_amt = _safe_num(ret.get('total_amount'))

        if d_str not in date_groups:
            dow = ""
            try:
                dow = datetime.strptime(d_str, '%Y-%m-%d').strftime('%A')
            except Exception:
                pass
            date_groups[d_str] = {
                'date': d_str,
                'day_of_week': dow,
                'total_grns': 0,
                'suppliers': set(),
                'taxable_amount': 0.0,
                'tax_amount': 0.0,
                'total_amount': 0.0,
                'total_paid': 0.0,
                'pending_amount': 0.0,
                'total_items_qty': 0,
                'grns': [],
                'total_returns': 0,
                'return_amount': 0.0,
                'net_amount': 0.0,
                'returns': []
            }

        dg = date_groups[d_str]
        dg['suppliers'].add(v_name)
        dg['total_returns'] += 1
        dg['return_amount'] += ret_amt
        dg['returns'].append(ret)

        total_returns_count += 1
        grand_return_amount += ret_amt

    # Convert suppliers set to count, round values
    date_list = []
    for d_str, dg in date_groups.items():
        dg['taxable_amount'] = round(dg['taxable_amount'], 2)
        dg['tax_amount'] = round(dg['tax_amount'], 2)
        dg['total_amount'] = round(dg['total_amount'], 2)
        dg['total_paid'] = round(dg['total_paid'], 2)
        dg['pending_amount'] = round(dg['pending_amount'], 2)
        dg['return_amount'] = round(dg['return_amount'], 2)
        dg['net_amount'] = round(dg['total_amount'] - dg['return_amount'], 2)
        dg['suppliers_count'] = len(dg['suppliers'])
        dg['suppliers'] = sorted(list(dg['suppliers']))
        
        # Search query check
        if search_query:
            sq = search_query.lower()
            match = (
                sq in d_str.lower() or 
                sq in dg['day_of_week'].lower() or
                any(sq in s.lower() for s in dg['suppliers']) or
                any(sq in str(g.get('grn_number', '')).lower() or sq in str(g.get('invoice_no', '')).lower() or sq in str(g.get('vendor_name', '')).lower() for g in dg['grns']) or
                any(sq in str(r.get('debit_note_no', '')).lower() or sq in str(r.get('return_id', '')).lower() or sq in str(r.get('vendor_name', '')).lower() for r in dg['returns'])
            )
            if not match:
                continue

        date_list.append(dg)

    # Sort dates ascending (earliest date first) as requested
    date_list.sort(key=lambda x: str(x['date']))
    for dg in date_list:
        dg['grns'].sort(key=lambda g: (
            str(g.get('vendor_name') or '').strip().lower(),
            str(g.get('invoice_date') or g.get('date') or ''),
            str(g.get('date') or ''),
            str(g.get('grn_number') or ''),
        ))
        dg['returns'].sort(key=lambda r: (
            str(r.get('vendor_name') or '').strip().lower(),
            str(r.get('date') or ''),
        ))

    summary = {
        'total_dates': len(date_list),
        'total_grns': total_grns_count,
        'grand_tax_amount': round(grand_tax_amount, 2),
        'grand_total_amount': round(grand_total_amount, 2),
        'grand_total_paid': round(grand_total_paid, 2),
        'grand_pending_amount': round(grand_pending_amount, 2),
        'total_returns': total_returns_count,
        'grand_return_amount': round(grand_return_amount, 2),
        'grand_net_amount': round(grand_total_amount - grand_return_amount, 2)
    }

    return Response({
        "success": True,
        "summary": summary,
        "data": date_list,
        "vendors": all_vendors
    }, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def stores_indent_department_report(request):
    from_date = request.query_params.get('from_date') or request.GET.get('from_date')
    to_date = request.query_params.get('to_date') or request.GET.get('to_date')
    department_filter = request.query_params.get('department') or request.GET.get('department')
    search_query = request.query_params.get('search') or request.GET.get('search') or ''

    # Get department names map (from Global.backend_diagnostics_Departments and Department model)
    dept_map = {}
    for doc in department_collection.find({'is_active': True}):
        code = doc.get('department_code') or doc.get('department_id') or str(doc.get('_id'))
        name = doc.get('department_name')
        if code and name:
            dept_map[str(code)] = name
    for d in Department.objects.filter(is_active__in=[True]):
        if d.department_id and d.department_name and str(d.department_id) not in dept_map:
            dept_map[str(d.department_id)] = d.department_name

    # Fetch Indents
    indent_qs = storesIntent.objects.filter(is_active__in=[True]).order_by('-date')
    if from_date:
        indent_qs = indent_qs.filter(date__gte=from_date)
    if to_date:
        indent_qs = indent_qs.filter(date__lte=to_date)
    if department_filter:
        dept_str = str(department_filter).strip()
        dept_cands = list(get_department_candidates(dept_str))
        q_dept = Q()
        for cand in dept_cands:
            q_dept |= Q(department=cand) | Q(department__iexact=cand)
        if dept_cands:
            indent_qs = indent_qs.filter(q_dept)
        else:
            indent_qs = indent_qs.filter(department=dept_str)

    # Group Indents by Department
    dept_groups = {}
    total_indents_count = 0
    total_approved_count = 0
    total_pending_count = 0
    total_requested_qty = 0

    for indent in indent_qs:
        d_id = str(indent.department or 'GENERAL')
        d_name = dept_map.get(d_id) or d_id

        if search_query:
            sq = search_query.lower()
            if sq not in d_name.lower() and sq not in d_id.lower() and sq not in str(indent.intent_id).lower():
                continue

        if d_id not in dept_groups:
            dept_groups[d_id] = {
                'department_id': d_id,
                'department_name': d_name,
                'total_indents': 0,
                'approved_indents': 0,
                'pending_indents': 0,
                'total_items_count': 0,
                'total_requested_qty': 0,
                'intents': []
            }

        items = indent.items
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except Exception:
                items = []
        if not isinstance(items, list):
            items = []

        indent_item_qty = 0
        for it in items:
            if isinstance(it, dict):
                try:
                    indent_item_qty += int(float(str(it.get('quantity') or it.get('intent_qty') or 0)))
                except Exception:
                    pass
        is_appr = bool(indent.is_approved)

        grp = dept_groups[d_id]
        grp['total_indents'] += 1
        if is_appr:
            grp['approved_indents'] += 1
            total_approved_count += 1
        else:
            grp['pending_indents'] += 1
            total_pending_count += 1

        grp['total_items_count'] += len(items)
        grp['total_requested_qty'] += indent_item_qty

        grp['intents'].append({
            'intent_id': indent.intent_id,
            'date': indent.date,
            'department': indent.department,
            'department_name': d_name,
            'is_approved': is_appr,
            'items_count': len(items),
            'items': items
        })

        total_indents_count += 1
        total_requested_qty += indent_item_qty

    department_list = list(dept_groups.values())

    summary = {
        'total_departments': len(department_list),
        'total_indents': total_indents_count,
        'total_approved': total_approved_count,
        'total_pending': total_pending_count,
        'total_requested_quantity': total_requested_qty
    }

    return Response({
        "success": True,
        "summary": summary,
        "data": department_list
    }, status=status.HTTP_200_OK)


# ==============================================================================
# Helper functions for safe numerical and date conversions with Decimal128 support
# ==============================================================================

def safe_float(val, default=0.0):
    if val is None:
        return default
    try:
        return float(str(val))
    except Exception:
        return default

def safe_int(val, default=0):
    if val is None:
        return default
    try:
        return int(float(str(val)))
    except Exception:
        return default

def safe_date(val, default=None):
    if val is None:
        return default
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    if isinstance(val, str):
        for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%Y", "%Y/%m/%d", "%d-%m-%Y"):
            try:
                return datetime.strptime(val.strip(), fmt).date()
            except Exception:
                pass
    return default


# ==============================================================================
# 1. Purchase Order Views
# ==============================================================================

@api_view(['GET', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def stores_purchase_order_list_create(request):
    employee_id = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')

    if request.method == 'GET':
        from_date = request.query_params.get('from_date') or request.GET.get('from_date')
        to_date = request.query_params.get('to_date') or request.GET.get('to_date')
        vendor_id = request.query_params.get('vendor_id') or request.GET.get('vendor_id')
        status_filter = request.query_params.get('status') or request.GET.get('status')
        search_query = request.query_params.get('search') or request.GET.get('search') or ''

        qs = StoresPurchaseOrder.objects.filter(is_active__in=[True]).order_by('-po_date', '-created_date')
        if from_date:
            qs = qs.filter(po_date__gte=from_date)
        if to_date:
            qs = qs.filter(po_date__lte=to_date)
        if vendor_id:
            qs = qs.filter(vendor_id=vendor_id)
        if status_filter:
            qs = qs.filter(status=status_filter)

        serializer = StoresPurchaseOrderSerializer(qs, many=True)
        po_list = serializer.data

        if search_query:
            sq = search_query.lower()
            po_list = [
                p for p in po_list 
                if sq in str(p.get('po_number', '')).lower() 
                or sq in str(p.get('vendor_name', '')).lower()
                or sq in str(p.get('vendor_id', '')).lower()
            ]

        total_amount = sum(safe_float(p.get('total_amount')) for p in po_list)

        return Response({
            "success": True,
            "count": len(po_list),
            "total_amount": round(total_amount, 2),
            "data": po_list
        }, status=status.HTTP_200_OK)

    elif request.method == 'POST':
        data = request.data.copy()
        if not data.get('po_number'):
            data['po_number'] = generate_custom_id(StoresPurchaseOrder, 'po_number', 'PO', 5)

        data['created_by'] = employee_id
        data['branch_code'] = branch_code
        data['outlet_code'] = outlet_code
        data['hospital_code'] = hospital_code

        # If vendor_name is missing, look it up
        v_id = data.get('vendor_id')
        if v_id and not data.get('vendor_name'):
            vendor = GeneralStoreVendor.objects.filter(vendor_id=v_id, is_active__in=[True]).first()
            if vendor:
                data['vendor_name'] = vendor.name

        serializer = StoresPurchaseOrderSerializer(data=data)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['GET', 'PATCH', 'DELETE'])
@permission_classes([HasRoleAndDataPermission])
def stores_purchase_order_detail(request, pk):
    employee_id = request.data.get('auth-user-id', 'system')
    po = StoresPurchaseOrder.objects.filter(po_number=pk, is_active__in=[True]).first()
    if not po:
        return Response({"error": "Purchase Order not found"}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        serializer = StoresPurchaseOrderSerializer(po)
        return Response(serializer.data)

    elif request.method == 'PATCH':
        data = request.data.copy()
        data['lastmodified_by'] = employee_id
        serializer = StoresPurchaseOrderSerializer(po, data=data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    elif request.method == 'DELETE':
        if str(po.status or '').upper() in ('APPROVED', 'RECEIVED', 'SENT'):
            return Response({"error": "Cannot delete an approved/closed Purchase Order"}, status=status.HTTP_400_BAD_REQUEST)
        po.is_active = False
        po.lastmodified_by = employee_id
        po.save(update_fields=['is_active', 'lastmodified_by'])
        return Response({"message": "Purchase order deleted successfully"}, status=status.HTTP_200_OK)


# ==============================================================================
# 2. Purchase Return Views (Return to Vendor & Debit Note)
# ==============================================================================

def _deduct_purchase_return_stock(items, employee_id):
    if isinstance(items, str):
        try:
            items = json.loads(items)
        except Exception:
            items = []
    if not isinstance(items, list):
        return

    for it in items:
        if not isinstance(it, dict):
            continue
        it_id = str(it.get('item_id') or it.get('id') or '').strip()
        it_name = str(it.get('itemName') or it.get('name') or '').strip()
        ret_qty = int(round(safe_float(it.get('return_qty') or it.get('quantity') or 0)))

        if ret_qty > 0 and (it_id or it_name):
            item_master = None
            if it_id:
                item_master = ItemMaster.objects.filter(item_id=it_id, is_active__in=[True]).first()
            if not item_master and it_name:
                item_master = ItemMaster.objects.filter(itemName__iexact=it_name, is_active__in=[True]).first()
            if item_master:
                curr_qty = int(round(safe_float(item_master.total_quantity)))
                curr_app = int(round(safe_float(item_master.approved_quantity)))
                item_master.total_quantity = max(0, curr_qty - ret_qty)
                item_master.approved_quantity = max(0, curr_app - ret_qty)
                item_master.lastmodified_by = employee_id
                item_master.save(update_fields=['total_quantity', 'approved_quantity', 'lastmodified_by'])


def generate_department_return_id(dept_raw=None, grn_number=None):
    fy_str = get_financial_year_string()
    dept_code = "36"
    src = str(dept_raw or '').strip()
    if not src and grn_number and '/' in str(grn_number):
        src = str(grn_number).split('/')[0].strip()
    if src:
        m_dept = re.search(r'(\d+)', src)
        if m_dept:
            dept_code = f"{int(m_dept.group(1)):02d}"

    base_prefix = f"RTV-{dept_code}-{fy_str}-"
    exact_pattern = f"^{re.escape(base_prefix)}(\\d{{5}})$"
    try:
        from ..dbcollection import hms_db
        col = hms_db[StoresPurchaseReturn._meta.db_table]
        max_seq = 0
        for doc in col.find({'return_id': {'$regex': f'^{re.escape(base_prefix)}'}}, {'return_id': 1}):
            val = str(doc.get('return_id') or '')
            m = re.match(exact_pattern, val)
            if m:
                seq = int(m.group(1))
                if seq > max_seq:
                    max_seq = seq
        new_sequence = max_seq + 1
        new_id = f"{base_prefix}{new_sequence:05d}"
        while col.find_one({'return_id': new_id}):
            new_sequence += 1
            new_id = f"{base_prefix}{new_sequence:05d}"
        return new_id
    except Exception:
        last_records = StoresPurchaseReturn.objects.filter(return_id__startswith=base_prefix).order_by('-created_date')
        max_seq = 0
        for rec in last_records:
            m = re.match(exact_pattern, str(getattr(rec, 'return_id', '') or ''))
            if m:
                max_seq = max(max_seq, int(m.group(1)))
        return f"{base_prefix}{max_seq + 1:05d}"


@api_view(['GET', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def stores_purchase_return_list_create(request):
    employee_id = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')

    if request.method == 'GET':
        from_date = request.query_params.get('from_date') or request.GET.get('from_date')
        to_date = request.query_params.get('to_date') or request.GET.get('to_date')
        vendor_id = request.query_params.get('vendor_id') or request.GET.get('vendor_id')
        department_filter = (request.query_params.get('department') or request.GET.get('department') or '').strip()
        purchase_category = (request.query_params.get('purchase_category') or request.GET.get('purchase_category') or request.query_params.get('category') or request.GET.get('category') or '').strip()
        status_filter = (request.query_params.get('status') or request.GET.get('status') or '').strip().upper()
        search_query = request.query_params.get('search') or request.GET.get('search') or ''

        qs = StoresPurchaseReturn.objects.filter(is_active__in=[True]).order_by('-return_date', '-created_date')
        if from_date:
            qs = qs.filter(return_date__gte=from_date)
        if to_date:
            qs = qs.filter(return_date__lte=to_date)
        if vendor_id:
            qs = qs.filter(vendor_id=vendor_id)
        if status_filter == 'PENDING':
            qs = qs.filter(status__iexact='PENDING')
        elif status_filter in ('APPROVED', 'COMPLETED'):
            qs = qs.filter(Q(is_approved=True) | Q(status__in=['APPROVED', 'COMPLETED']))
        if search_query:
            qs = qs.filter(
                Q(return_id__icontains=search_query) |
                Q(grn_number__icontains=search_query) |
                Q(return_invoice_no__icontains=search_query) |
                Q(vendor_name__icontains=search_query) |
                Q(debit_note_no__icontains=search_query)
            )

        serializer = StoresPurchaseReturnSerializer(qs, many=True)
        return_list = list(serializer.data)

        # Enrich department / department_name / purchase_category from matching GRN and Department master
        grn_nos = list({str(r.get('grn_number')).strip() for r in return_list if r.get('grn_number')})
        grn_dept_map = {}
        grn_cat_map = {}
        if grn_nos:
            for g in storesGRN.objects.filter(grn_number__in=grn_nos):
                g_key = str(g.grn_number)
                grn_dept_map[g_key] = str(getattr(g, 'department', '') or '').strip()
                grn_cat_map[g_key] = (
                    str(getattr(g, 'purchase_category', '') or '').strip(),
                    str(getattr(g, 'payment_mode', '') or '').strip()
                )

        dept_name_map = {}
        for d in Department.objects.all():
            d_code = str(getattr(d, 'department_code', '') or getattr(d, 'department_id', '') or '').strip()
            d_name = str(getattr(d, 'department_name', '') or getattr(d, 'name', '') or '').strip()
            if d_code and d_name:
                dept_name_map[d_code.lower()] = d_name

        dept_cands_lower = set()
        if department_filter and department_filter.upper() != 'ALL':
            dept_cands_lower = {str(c).strip().lower() for c in get_department_candidates(department_filter) if c}

        pc_filter = purchase_category.lower() if purchase_category and purchase_category.upper() != 'ALL' else ''

        enriched_list = []
        for r in return_list:
            gno = str(r.get('grn_number') or '').strip()
            dept_code = str(r.get('department') or '').strip()
            if not dept_code and gno:
                dept_code = grn_dept_map.get(gno, '')
            if not dept_code and gno and '/' in gno:
                dept_code = gno.split('/')[0].strip()
            dept_name = str(r.get('department_name') or '').strip() or dept_name_map.get(dept_code.lower(), '')
            r['department'] = dept_code
            r['department_name'] = dept_name

            g_pc, g_pm = grn_cat_map.get(gno, ('', ''))
            r['purchase_category'] = g_pc or ('Cash' if g_pm.lower() == 'cash' else ('Credit' if g_pm else ''))

            if dept_cands_lower:
                if dept_code.lower() not in dept_cands_lower and dept_name.lower() not in dept_cands_lower:
                    continue
            if pc_filter:
                eff_pc = g_pc.lower()
                eff_pm = g_pm.lower()
                if eff_pc:
                    if eff_pc != pc_filter:
                        continue
                elif pc_filter == 'cash' and eff_pm != 'cash':
                    continue
                elif pc_filter == 'credit' and eff_pm == 'cash':
                    continue
            enriched_list.append(r)

        total_return_value = sum(safe_float(r.get('total_return_amount')) for r in enriched_list)

        return Response({
            "success": True,
            "count": len(enriched_list),
            "total_return_value": round(total_return_value, 2),
            "data": enriched_list
        }, status=status.HTTP_200_OK)

    elif request.method == 'POST':
        data = request.data.copy()

        # Resolve department from payload or linked GRN
        grn_no = data.get('grn_number')
        grn_obj = storesGRN.objects.filter(grn_number=grn_no, is_active__in=[True]).first() if grn_no else None
        if not data.get('department') and grn_obj:
            data['department'] = getattr(grn_obj, 'department', '') or ''
        if not data.get('department_name') and data.get('department'):
            d_obj = Department.objects.filter(department_code=str(data['department']).strip()).first()
            if d_obj:
                data['department_name'] = getattr(d_obj, 'department_name', '') or ''

        if not data.get('return_id'):
            data['return_id'] = generate_department_return_id(data.get('department'), grn_no)
        if not data.get('debit_note_no'):
            data['debit_note_no'] = generate_custom_id(StoresPurchaseReturn, 'debit_note_no', 'DBN', 5)

        data['status'] = 'PENDING'
        data['is_approved'] = False
        data['created_by'] = employee_id
        data['branch_code'] = branch_code
        data['outlet_code'] = outlet_code
        data['hospital_code'] = hospital_code

        # If vendor_name is missing, look it up
        v_id = data.get('vendor_id')
        if v_id and not data.get('vendor_name'):
            vendor = GeneralStoreVendor.objects.filter(vendor_id=v_id, is_active__in=[True]).first()
            if vendor:
                data['vendor_name'] = vendor.name

        serializer = StoresPurchaseReturnSerializer(data=data)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['GET', 'PATCH', 'DELETE'])
@permission_classes([HasRoleAndDataPermission])
def stores_purchase_return_detail(request, pk):
    employee_id = request.data.get('auth-user-id', 'system')
    ret = StoresPurchaseReturn.objects.filter(return_id=pk, is_active__in=[True]).first()
    if not ret:
        return Response({"error": "Purchase Return not found"}, status=status.HTTP_404_NOT_FOUND)

    already_approved = bool(
        getattr(ret, 'is_approved', False)
        or str(ret.status or '').upper() in ('APPROVED', 'COMPLETED')
    )

    if request.method == 'GET':
        serializer = StoresPurchaseReturnSerializer(ret)
        return Response(serializer.data)

    elif request.method == 'PATCH':
        data = request.data.copy()
        data['lastmodified_by'] = employee_id

        approving_now = (
            (data.get('is_approved') is True
             or str(data.get('status') or '').upper() == 'APPROVED'
             or data.get('action') == 'approve')
            and not already_approved
        )
        if approving_now:
            data['is_approved'] = True
            data['status'] = 'APPROVED'
            data['approved_by'] = employee_id
            data['approved_date'] = timezone.now()

        serializer = StoresPurchaseReturnSerializer(ret, data=data, partial=True)
        if serializer.is_valid():
            updated_ret = serializer.save()
            if approving_now:
                _deduct_purchase_return_stock(updated_ret.items, employee_id)
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    elif request.method == 'DELETE':
        if already_approved:
            return Response({"error": "Approved Purchase Returns cannot be deleted"}, status=status.HTTP_400_BAD_REQUEST)
        ret.is_active = False
        ret.lastmodified_by = employee_id
        ret.save(update_fields=['is_active', 'lastmodified_by'])
        return Response({"message": "Purchase return deleted successfully"}, status=status.HTTP_200_OK)


# ==============================================================================
# 3. Purchase Analysis Report
# ==============================================================================

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def stores_purchase_analysis_report(request):
    from_date = request.query_params.get('from_date') or request.GET.get('from_date')
    to_date = request.query_params.get('to_date') or request.GET.get('to_date')
    vendor_filter = request.query_params.get('vendor_id') or request.GET.get('vendor_id')
    department_filter = request.query_params.get('department') or request.GET.get('department')
    purchase_category = (request.query_params.get('purchase_category') or request.GET.get('purchase_category') or request.query_params.get('category') or request.GET.get('category') or '').strip()

    vendor_map = {v.vendor_id: v.name for v in GeneralStoreVendor.objects.filter(is_active__in=[True]) if v.vendor_id}

    grn_qs = storesGRN.objects.filter(is_active__in=[True], is_approved__in=[True])
    if from_date and to_date:
        grn_qs = grn_qs.filter(
            Q(invoice_date__gte=from_date, invoice_date__lte=to_date) |
            Q(invoice_date__isnull=True, date__gte=from_date, date__lte=to_date)
        )
    elif from_date:
        grn_qs = grn_qs.filter(
            Q(invoice_date__gte=from_date) |
            Q(invoice_date__isnull=True, date__gte=from_date)
        )
    elif to_date:
        grn_qs = grn_qs.filter(
            Q(invoice_date__lte=to_date) |
            Q(invoice_date__isnull=True, date__lte=to_date)
        )
    if vendor_filter:
        grn_qs = grn_qs.filter(vendor_id=vendor_filter)
    if department_filter and department_filter != 'ALL':
        dept_str = str(department_filter).strip()
        dept_candidates = get_department_candidates(dept_str)
        q_dept = Q()
        for cand in dept_candidates:
            q_dept |= Q(department=cand) | Q(department__iexact=cand)
        grn_qs = grn_qs.filter(q_dept)

    monthly_spend = {}
    vendor_spend = {}
    item_analysis = {}
    total_spend = 0.0
    total_tax = 0.0
    total_discount = 0.0
    total_grns = 0

    for grn in grn_qs:
        if getattr(grn, 'is_cancelled', False) or not _grn_matches_purchase_category(grn, purchase_category):
            continue
        tot_amt = safe_float(grn.net_invoice_amount) or (safe_float(grn.total_amount) + safe_float(getattr(grn, 'round_amount', 0)))
        tax = safe_float(grn.cgst) + safe_float(grn.sgst) + safe_float(grn.igst) + safe_float(grn.local_tax)
        disc = safe_float(grn.total_discount)
        v_id = str(grn.vendor_id or 'UNKNOWN')
        v_name = vendor_map.get(v_id) or v_id

        total_spend += tot_amt
        total_tax += tax
        total_discount += disc
        total_grns += 1

        # Month grouping (YYYY-MM)
        m_key = grn.date.strftime('%Y-%m') if grn.date else 'Unknown'
        if m_key not in monthly_spend:
            monthly_spend[m_key] = {'month': m_key, 'total_amount': 0.0, 'tax_amount': 0.0, 'grn_count': 0}
        monthly_spend[m_key]['total_amount'] += tot_amt
        monthly_spend[m_key]['tax_amount'] += tax
        monthly_spend[m_key]['grn_count'] += 1

        # Vendor grouping
        if v_id not in vendor_spend:
            vendor_spend[v_id] = {'vendor_id': v_id, 'vendor_name': v_name, 'total_amount': 0.0, 'grn_count': 0}
        vendor_spend[v_id]['total_amount'] += tot_amt
        vendor_spend[v_id]['grn_count'] += 1

        # Item-wise spend & rate tracking
        items = grn.items
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except Exception:
                items = []
        if isinstance(items, list):
            for it in items:
                i_id = str(it.get('item_id') or it.get('id') or it.get('itemName') or 'UNKNOWN')
                i_name = it.get('itemName') or it.get('name') or i_id
                rate = safe_float(it.get('rate') or it.get('purchase_price') or it.get('unit_price') or it.get('price'))
                qty = safe_float(it.get('quantity'))
                net = safe_float(it.get('net_amount')) or (rate * qty)

                if i_id not in item_analysis:
                    item_analysis[i_id] = {
                        'item_id': i_id,
                        'item_name': i_name,
                        'total_quantity': 0.0,
                        'total_spend': 0.0,
                        'rates': [],
                        'min_rate': rate,
                        'max_rate': rate
                    }
                item_analysis[i_id]['total_quantity'] += qty
                item_analysis[i_id]['total_spend'] += net
                if rate > 0:
                    item_analysis[i_id]['rates'].append(rate)
                    item_analysis[i_id]['min_rate'] = min(item_analysis[i_id]['min_rate'], rate)
                    item_analysis[i_id]['max_rate'] = max(item_analysis[i_id]['max_rate'], rate)

    # Format monthly trends
    monthly_trends = sorted(list(monthly_spend.values()), key=lambda x: x['month'])
    for m in monthly_trends:
        m['total_amount'] = round(m['total_amount'], 2)
        m['tax_amount'] = round(m['tax_amount'], 2)

    # Format vendor breakdown (sorted desc)
    vendor_breakdown = sorted(list(vendor_spend.values()), key=lambda x: x['total_amount'], reverse=True)
    for v in vendor_breakdown:
        v['total_amount'] = round(v['total_amount'], 2)
        v['share_percentage'] = round((v['total_amount'] / total_spend * 100) if total_spend > 0 else 0, 2)

    # Format top items (sorted desc by spend)
    top_items = sorted(list(item_analysis.values()), key=lambda x: x['total_spend'], reverse=True)
    for it in top_items:
        it['total_spend'] = round(it['total_spend'], 2)
        it['avg_rate'] = round(sum(it['rates'])/len(it['rates']), 2) if it['rates'] else 0.0
        it.pop('rates', None)

    return Response({
        "success": True,
        "summary": {
            "total_spend": round(total_spend, 2),
            "total_tax": round(total_tax, 2),
            "total_discount": round(total_discount, 2),
            "total_grns": total_grns,
            "average_grn_value": round(total_spend / total_grns, 2) if total_grns > 0 else 0.0
        },
        "monthly_trends": monthly_trends,
        "vendor_breakdown": vendor_breakdown,
        "top_items": top_items[:50]
    }, status=status.HTTP_200_OK)


# ==============================================================================
# 4. Previous Day / Daily Stock Movement Report
# ==============================================================================

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def stores_previous_day_stock_report(request):
    report_date_str = request.query_params.get('date') or request.GET.get('date')
    search_query = request.query_params.get('search') or request.GET.get('search') or ''
    department_filter = request.query_params.get('department') or request.GET.get('department')
    group_filter = request.query_params.get('group') or request.GET.get('group')

    today = datetime.now().date()
    if report_date_str:
        try:
            target_date = datetime.strptime(report_date_str, "%Y-%m-%d").date()
        except Exception:
            target_date = today - timedelta(days=1)
    else:
        target_date = today - timedelta(days=1)

    target_date_str = target_date.strftime("%Y-%m-%d")

    cat_map, dept_map, group_map, _, _ = get_lookup_maps()

    # Fetch all items
    cat_map, dept_map, group_map, _, _ = get_lookup_maps()

    items_qs = ItemMaster.objects.filter(is_active__in=[True]).order_by('itemName')
    if department_filter:
        dept_str = str(department_filter).strip()
        dept_candidates = get_department_candidates(dept_str)
        q_dept = Q()
        for cand in dept_candidates:
            q_dept |= Q(department=cand) | Q(department__iexact=cand)
        items_qs = items_qs.filter(q_dept)
    if group_filter:
        grp_f_str = str(group_filter).strip()
        grp_obj = Group.objects.filter(Q(group_id=grp_f_str) | Q(group_name__iexact=grp_f_str)).first()
        g_candidates = [grp_f_str]
        if grp_obj:
            if grp_obj.group_id: g_candidates.append(grp_obj.group_id)
            if grp_obj.group_name: g_candidates.append(grp_obj.group_name)
        items_qs = items_qs.filter(group__in=list(set(g_candidates)))

    # Inward for target date from GRN
    inward_map = {}
    grns_on_date = storesGRN.objects.filter(is_active__in=[True], is_approved__in=[True], date=target_date)
    for grn in grns_on_date:
        items = grn.items
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except Exception:
                items = []
        if isinstance(items, list):
            for it in items:
                i_id = str(it.get('item_id') or it.get('id') or '')
                qty = safe_float(it.get('quantity')) + safe_float(it.get('free'))
                inward_map[i_id] = inward_map.get(i_id, 0.0) + qty

    # Outward for target date from approved Indents
    outward_map = {}
    intents_on_date = storesIntent.objects.filter(is_active__in=[True], date=target_date, is_approved__in=[True])
    for ind in intents_on_date:
        items = ind.items
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except Exception:
                items = []
        if isinstance(items, list):
            for it in items:
                i_id = str(it.get('item_id') or '')
                qty = safe_float(it.get('approved_quantity') or it.get('quantity'))
                outward_map[i_id] = outward_map.get(i_id, 0.0) + qty

    # Purchase returns on target date
    returns_map = {}
    returns_on_date = StoresPurchaseReturn.objects.filter(is_active__in=[True], return_date=target_date)
    for ret in returns_on_date:
        items = ret.items
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except Exception:
                items = []
        if isinstance(items, list):
            for it in items:
                i_id = str(it.get('item_id') or it.get('id') or '')
                qty = safe_float(it.get('return_qty') or it.get('quantity'))
                returns_map[i_id] = returns_map.get(i_id, 0.0) + qty

    stock_records = []
    total_opening_qty = 0.0
    total_inward_qty = 0.0
    total_outward_qty = 0.0
    total_returns_qty = 0.0
    total_closing_qty = 0.0
    total_closing_value = 0.0

    for itm in items_qs:
        i_id = str(itm.item_id)
        i_name = itm.itemName

        grp_code = str(itm.group or '').strip()
        grp_name = group_map.get(grp_code) or grp_code
        cat_code = str(itm.category or '').strip()
        cat_name = cat_map.get(cat_code) or cat_code

        if search_query:
            sq = search_query.lower()
            if (sq not in i_name.lower() and 
                sq not in i_id.lower() and 
                sq not in grp_name.lower() and 
                sq not in cat_name.lower() and
                sq not in grp_code.lower() and
                sq not in cat_code.lower()):
                continue

        current_stock = safe_float(itm.total_quantity)
        inward = inward_map.get(i_id, 0.0)
        outward = outward_map.get(i_id, 0.0)
        returned = returns_map.get(i_id, 0.0)
        
        # If target_date is today or previous day, calculate Opening = Closing - Inward + Outward + Returned
        closing = current_stock
        opening = max(0.0, closing - inward + outward + returned)
        unit_price = safe_float(itm.unit_price)
        valuation = closing * unit_price

        total_opening_qty += opening
        total_inward_qty += inward
        total_outward_qty += outward
        total_returns_qty += returned
        total_closing_qty += closing
        total_closing_value += valuation

        stock_records.append({
            'item_id': i_id,
            'item_name': i_name,
            'department': dept_map.get(str(itm.department)) or itm.department or 'Stores',
            'group': grp_name,
            'group_name': grp_name,
            'group_code': grp_code,
            'category': cat_name,
            'category_name': cat_name,
            'category_code': cat_code,
            'rack_no': itm.rack_no or '',
            'shelf_no': itm.shelf_no or '',
            'opening_stock': round(opening, 2),
            'inward_qty': round(inward, 2),
            'outward_qty': round(outward, 2),
            'return_qty': round(returned, 2),
            'closing_stock': round(closing, 2),
            'unit_price': round(unit_price, 2),
            'stock_valuation': round(valuation, 2)
        })

    return Response({
        "success": True,
        "date": target_date_str,
        "summary": {
            "total_items": len(stock_records),
            "total_opening_qty": round(total_opening_qty, 2),
            "total_inward_qty": round(total_inward_qty, 2),
            "total_outward_qty": round(total_outward_qty, 2),
            "total_returns_qty": round(total_returns_qty, 2),
            "total_closing_qty": round(total_closing_qty, 2),
            "total_closing_value": round(total_closing_value, 2)
        },
        "data": stock_records
    }, status=status.HTTP_200_OK)


# ==============================================================================
# Stores Item Master Stock Listing Report (Stock, MRP, Sales Value, Purchase Value)
# ==============================================================================

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def stores_item_master_stock_report(request):
    """
    Returns Stores Item Master stock listing formatted matching the hospital stock report:
    S.no, Item Name, Department, Stock, MRP, Sales Value, Purchase Value.
    """
    search_query = (request.query_params.get('search') or request.GET.get('search') or '').strip()
    dept_filter = request.query_params.get('department') or request.GET.get('department')
    cat_filter = request.query_params.get('category') or request.GET.get('category')
    group_filter = request.query_params.get('group') or request.GET.get('group')
    stock_filter = (request.query_params.get('stock_filter') or request.GET.get('stock_filter') or 'in_stock').strip().lower()

    try:
        from ..dbcollection import hms_db, department_collection
        import re

        mongo_q = {"is_active": True}

        if search_query:
            escaped = re.escape(search_query)
            mongo_q["$or"] = [
                {"itemName": {"$regex": escaped, "$options": "i"}},
                {"item_id": {"$regex": escaped, "$options": "i"}},
                {"hsn": {"$regex": escaped, "$options": "i"}},
                {"barcode": {"$regex": escaped, "$options": "i"}}
            ]

        if dept_filter:
            dept_str = str(dept_filter).strip()
            target_d = dept_str.lower()
            dept_candidates = {dept_str}
            try:
                for d_doc in department_collection.find({"is_active": True}):
                    d_code = str(d_doc.get('department_code') or '').strip().lower()
                    d_name = str(d_doc.get('department_name') or '').strip().lower()
                    d_id = str(d_doc.get('department_id') or '').strip().lower()
                    if target_d in (d_code, d_name, d_id):
                        for k in ('department_code', 'department_name', 'department_id'):
                            if d_doc.get(k):
                                dept_candidates.add(str(d_doc[k]))
                        break
            except Exception:
                pass
            mongo_q["department"] = {"$in": list(dept_candidates)}

        if cat_filter:
            cat_str = str(cat_filter).strip()
            cat_candidates = [cat_str]
            cat_obj = Category.objects.filter(Q(category_id=cat_str) | Q(category_name__iexact=cat_str)).first()
            if cat_obj:
                if cat_obj.category_id: cat_candidates.append(str(cat_obj.category_id))
                if cat_obj.category_name: cat_candidates.append(str(cat_obj.category_name))
            mongo_q["category"] = {"$in": list(set(cat_candidates))}

        if group_filter:
            grp_str = str(group_filter).strip()
            grp_candidates = [grp_str]
            grp_obj = Group.objects.filter(Q(group_id=grp_str) | Q(group_name__iexact=grp_str)).first()
            if grp_obj:
                if grp_obj.group_id: grp_candidates.append(str(grp_obj.group_id))
                if grp_obj.group_name: grp_candidates.append(str(grp_obj.group_name))
            mongo_q["group"] = {"$in": list(set(grp_candidates))}

        if stock_filter == 'in_stock':
            mongo_q["total_quantity"] = {"$gt": 0}
        elif stock_filter == 'zero_stock':
            zero_cond = {"$or": [
                {"total_quantity": {"$lte": 0}},
                {"total_quantity": None},
                {"total_quantity": {"$exists": False}}
            ]}
            if "$or" in mongo_q:
                existing_or = mongo_q.pop("$or")
                mongo_q.setdefault("$and", []).extend([{"$or": existing_or}, zero_cond])
            else:
                mongo_q["$or"] = zero_cond["$or"]

        # Fast lookup of latest MRP and Purchase Rate from GRNs
        grn_pipeline = [
            {'$match': {'is_active': True, 'items': {'$exists': True, '$ne': []}}},
            {'$sort': {'date': 1, 'created_date': 1}},
            {'$unwind': '$items'},
            {'$project': {
                'item_id': {'$ifNull': ['$items.item_id', {'$ifNull': ['$items.id', '$items.itemId']}]},
                'mrp': '$items.mrp',
                'unitPrice': {'$ifNull': ['$items.unitPrice', '$items.unitCost']}
            }},
            {'$match': {'item_id': {'$ne': None}}},
            {'$group': {
                '_id': '$item_id',
                'mrp': {'$last': '$mrp'},
                'price': {'$last': '$unitPrice'}
            }}
        ]
        grn_prices = {doc['_id']: doc for doc in hms_db['hospital_storesgrn'].aggregate(grn_pipeline)}

        cat_map, dept_map, group_map, _, _ = get_lookup_maps()

        item_projection = {
            'item_id': 1, 'itemName': 1, 'department': 1, 'category': 1, 'group': 1,
            'hsn': 1, 'total_quantity': 1, 'opening_stock': 1, 'approved_quantity': 1, 'unit_price': 1,
            'mrp': 1, 'rack_no': 1, 'shelf_no': 1
        }

        col = hms_db['hospital_itemmaster']
        raw_items = list(col.find(mongo_q, item_projection))
        raw_items.sort(key=lambda x: (x.get('itemName') or '').lower())

        records = []
        tot_stock_units = 0.0
        tot_sales_value = 0.0
        tot_purchase_value = 0.0

        for idx, it in enumerate(raw_items):
            iid = str(it.get('item_id') or it.get('_id') or '')
            price_info = grn_prices.get(iid, {})

            stock_val = max(0.0, safe_float(it.get('total_quantity')) + safe_float(it.get('opening_stock')) - safe_float(it.get('approved_quantity')))
            raw_mrp = it.get('mrp') or price_info.get('mrp') or it.get('unit_price') or 0
            raw_price = it.get('unit_price') or price_info.get('price') or 0

            mrp = safe_float(raw_mrp)
            purch_rate = safe_float(raw_price)

            sales_val = round(stock_val * mrp, 2)
            purch_val = round(stock_val * purch_rate, 2)

            tot_stock_units += stock_val
            tot_sales_value += sales_val
            tot_purchase_value += purch_val

            dept_raw = it.get('department') or ''
            dept_display = dept_map.get(dept_raw, dept_raw) or '—'

            cat_raw = it.get('category') or ''
            cat_display = cat_map.get(cat_raw, cat_raw) or '—'

            grp_raw = it.get('group') or ''
            grp_display = group_map.get(grp_raw, grp_raw) or '—'

            records.append({
                'sl_no': idx + 1,
                'item_id': iid,
                'item_name': it.get('itemName') or '—',
                'department': dept_display,
                'department_code': dept_raw,
                'category': cat_display,
                'group': grp_display,
                'hsn': it.get('hsn') or '—',
                'rack_no': it.get('rack_no') or '',
                'shelf_no': it.get('shelf_no') or '',
                'stock': int(stock_val) if stock_val.is_integer() else round(stock_val, 2),
                'mrp': round(mrp, 2),
                'purchase_rate': round(purch_rate, 2),
                'sales_value': sales_val,
                'purchase_value': purch_val
            })

        return Response({
            "success": True,
            "summary": {
                "total_items": len(records),
                "total_stock_units": round(tot_stock_units, 2),
                "total_sales_value": round(tot_sales_value, 2),
                "total_purchase_value": round(tot_purchase_value, 2)
            },
            "data": records
        }, status=status.HTTP_200_OK)

    except Exception as e:
        print(f"Error in stores_item_master_stock_report: {e}")
        return Response({"success": False, "error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# ==============================================================================
# 5. Supplier Wise List & Purchase Report
# ==============================================================================

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def stores_supplier_wise_list_report(request):
    search_query = request.query_params.get('search') or request.GET.get('search') or ''
    city_filter = request.query_params.get('city') or request.GET.get('city')
    state_filter = request.query_params.get('state') or request.GET.get('state')
    department_filter = request.query_params.get('department') or request.GET.get('department')
    purchase_category = (request.query_params.get('purchase_category') or request.GET.get('purchase_category') or request.query_params.get('category') or request.GET.get('category') or '').strip()

    vendors = GeneralStoreVendor.objects.filter(is_active__in=[True]).order_by('name')
    if city_filter:
        vendors = vendors.filter(city__iexact=city_filter)
    if state_filter:
        vendors = vendors.filter(state__iexact=state_filter)

    grn_qs = storesGRN.objects.filter(is_active__in=[True], is_approved__in=[True])
    has_dept_filter = bool(department_filter and str(department_filter).strip().upper() != 'ALL')
    if has_dept_filter:
        dept_candidates = get_department_candidates(str(department_filter).strip())
        q_dept = Q()
        for cand in dept_candidates:
            q_dept |= Q(department=cand) | Q(department__iexact=cand)
        grn_qs = grn_qs.filter(q_dept)
    has_cat_filter = bool(purchase_category and purchase_category.upper() != 'ALL')

    # Pre-aggregate GRN data per vendor
    grn_stats = {}
    for grn in grn_qs:
        if getattr(grn, 'is_cancelled', False) or not _grn_matches_purchase_category(grn, purchase_category):
            continue
        v_id = str(grn.vendor_id or '')
        if not v_id:
            continue
        tot = safe_float(grn.net_invoice_amount) or (safe_float(grn.total_amount) + safe_float(getattr(grn, 'round_amount', 0)))
        paid = safe_float(grn.total_amount_paid)
        pend = max(0.0, tot - paid)

        if v_id not in grn_stats:
            grn_stats[v_id] = {
                'total_grns': 0,
                'total_purchase_amount': 0.0,
                'total_paid': 0.0,
                'total_pending': 0.0,
                'last_purchase_date': None,
                'items_supplied': set()
            }
        grn_stats[v_id]['total_grns'] += 1
        grn_stats[v_id]['total_purchase_amount'] += tot
        grn_stats[v_id]['total_paid'] += paid
        grn_stats[v_id]['total_pending'] += pend
        if grn.date:
            if not grn_stats[v_id]['last_purchase_date'] or grn.date > grn_stats[v_id]['last_purchase_date']:
                grn_stats[v_id]['last_purchase_date'] = grn.date

        items = grn.items
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except Exception:
                items = []
        if isinstance(items, list):
            for it in items:
                name = it.get('itemName') or it.get('name')
                if name:
                    grn_stats[v_id]['items_supplied'].add(name)

    supplier_list = []
    grand_total_purchases = 0.0
    grand_total_paid = 0.0
    grand_total_pending = 0.0

    for v in vendors:
        v_id = str(v.vendor_id)
        name = v.name

        if search_query:
            sq = search_query.lower()
            if (sq not in name.lower() and sq not in v_id.lower() 
                and sq not in str(v.phone or '').lower() 
                and sq not in str(v.email or '').lower()
                and sq not in str(v.gstin or '').lower()):
                continue

        stats = grn_stats.get(v_id, {
            'total_grns': 0,
            'total_purchase_amount': 0.0,
            'total_paid': 0.0,
            'total_pending': 0.0,
            'last_purchase_date': None,
            'items_supplied': set()
        })

        if (has_dept_filter or has_cat_filter) and stats['total_grns'] == 0:
            continue

        tot_p = stats['total_purchase_amount']
        tot_pd = stats['total_paid']
        tot_pnd = stats['total_pending']

        grand_total_purchases += tot_p
        grand_total_paid += tot_pd
        grand_total_pending += tot_pnd

        supplier_list.append({
            'vendor_id': v_id,
            'vendor_name': name,
            'vendor_type': v.vendor_type,
            'contact_person': v.contact_person or '',
            'phone': v.phone or '',
            'email': v.email or '',
            'city': v.city or '',
            'state': v.state or '',
            'gstin': v.gstin or '',
            'payment_terms': v.payment_terms or '',
            'total_grns': stats['total_grns'],
            'total_purchase_amount': round(tot_p, 2),
            'total_paid': round(tot_pd, 2),
            'pending_amount': round(tot_pnd, 2),
            'last_purchase_date': stats['last_purchase_date'].strftime('%Y-%m-%d') if stats['last_purchase_date'] else None,
            'items_supplied_count': len(stats['items_supplied']),
            'items_sample': list(stats['items_supplied'])[:5]
        })

    return Response({
        "success": True,
        "summary": {
            "total_suppliers": len(supplier_list),
            "grand_total_purchases": round(grand_total_purchases, 2),
            "grand_total_paid": round(grand_total_paid, 2),
            "grand_total_pending": round(grand_total_pending, 2)
        },
        "data": supplier_list
    }, status=status.HTTP_200_OK)


# ==============================================================================
# 6. Non-Moving Items Report (Dead Stock / Slow Moving)
# ==============================================================================

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def stores_non_moving_items_report(request):
    days_threshold = safe_int(request.query_params.get('days') or request.GET.get('days'), 30)
    search_query = request.query_params.get('search') or request.GET.get('search') or ''
    department_filter = request.query_params.get('department') or request.GET.get('department')
    group_filter = request.query_params.get('group') or request.GET.get('group')

    cat_map, dept_map, group_map, _, _ = get_lookup_maps()

    today = datetime.now().date()
    cutoff_date = today - timedelta(days=days_threshold)

    # Collect all items with recent outward movement (indents within cutoff_date)
    recent_moved_item_ids = set()
    recent_intents = storesIntent.objects.filter(is_active__in=[True], date__gte=cutoff_date, is_approved__in=[True])
    for ind in recent_intents:
        items = ind.items
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except Exception:
                items = []
        if isinstance(items, list):
            for it in items:
                i_id = str(it.get('item_id') or '')
                if i_id:
                    recent_moved_item_ids.add(i_id)

    # Find last outward date for all items
    last_outward_map = {}
    for ind in storesIntent.objects.filter(is_active__in=[True], is_approved__in=[True]).order_by('-date'):
        items = ind.items
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except Exception:
                items = []
        if isinstance(items, list):
            for it in items:
                i_id = str(it.get('item_id') or '')
                if i_id and i_id not in last_outward_map and ind.date:
                    last_outward_map[i_id] = ind.date

    # Find last inward date for all items
    last_inward_map = {}
    for grn in storesGRN.objects.filter(is_active__in=[True], is_approved__in=[True]).order_by('-date'):
        items = grn.items
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except Exception:
                items = []
        if isinstance(items, list):
            for it in items:
                i_id = str(it.get('item_id') or it.get('id') or '')
                if i_id and i_id not in last_inward_map and grn.date:
                    last_inward_map[i_id] = grn.date

    items_qs = ItemMaster.objects.filter(is_active__in=[True], total_quantity__gt=0).order_by('-total_quantity')
    if department_filter:
        dept_str = str(department_filter).strip()
        dept_cands = list(get_department_candidates(dept_str))
        q_dept = Q()
        for cand in dept_cands:
            q_dept |= Q(department=cand) | Q(department__iexact=cand)
        if dept_cands:
            items_qs = items_qs.filter(q_dept)
        else:
            items_qs = items_qs.filter(department=dept_str)
    if group_filter:
        items_qs = items_qs.filter(group=group_filter)

    non_moving_items = []
    total_idle_qty = 0.0
    total_idle_value = 0.0

    for itm in items_qs:
        i_id = str(itm.item_id)
        if i_id in recent_moved_item_ids:
            continue

        i_name = itm.itemName
        if search_query:
            sq = search_query.lower()
            if sq not in i_name.lower() and sq not in i_id.lower():
                continue

        qty = safe_float(itm.total_quantity)
        unit_price = safe_float(itm.unit_price)
        idle_value = qty * unit_price

        last_out_d = safe_date(last_outward_map.get(i_id))
        last_in_d = safe_date(last_inward_map.get(i_id))
        created_d = safe_date(itm.created_date)

        # Days without movement
        ref_date = last_out_d or last_in_d or created_d or today
        days_idle = max(0, (today - ref_date).days) if ref_date else days_threshold

        total_idle_qty += qty
        total_idle_value += idle_value

        grp_code = str(itm.group or '').strip()
        grp_name = group_map.get(grp_code) or grp_code
        cat_code = str(itm.category or '').strip()
        cat_name = cat_map.get(cat_code) or cat_code

        non_moving_items.append({
            'item_id': i_id,
            'item_name': i_name,
            'department': dept_map.get(str(itm.department)) or itm.department or 'Stores',
            'group': grp_name,
            'group_name': grp_name,
            'group_code': grp_code,
            'category': cat_name,
            'category_name': cat_name,
            'category_code': cat_code,
            'rack_no': itm.rack_no or '',
            'shelf_no': itm.shelf_no or '',
            'stock_on_hand': qty,
            'unit_price': round(unit_price, 2),
            'idle_valuation': round(idle_value, 2),
            'last_inward_date': last_in_d.strftime('%Y-%m-%d') if last_in_d else None,
            'last_outward_date': last_out_d.strftime('%Y-%m-%d') if last_out_d else None,
            'days_idle': max(days_threshold, days_idle)
        })

    non_moving_items.sort(key=lambda x: x['days_idle'], reverse=True)

    return Response({
        "success": True,
        "days_threshold": days_threshold,
        "summary": {
            "total_non_moving_items": len(non_moving_items),
            "total_idle_quantity": round(total_idle_qty, 2),
            "total_idle_value": round(total_idle_value, 2)
        },
        "data": non_moving_items
    }, status=status.HTTP_200_OK)


# ==============================================================================
# 7. Short Expiry List Report
# ==============================================================================

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def stores_short_expiry_report(request):
    days_threshold = safe_int(request.query_params.get('days') or request.GET.get('days'), 90)
    search_query = request.query_params.get('search') or request.GET.get('search') or ''
    vendor_filter = request.query_params.get('vendor_id') or request.GET.get('vendor_id')
    department_filter = request.query_params.get('department') or request.GET.get('department')
    purchase_category = (request.query_params.get('purchase_category') or request.GET.get('purchase_category') or request.query_params.get('category') or request.GET.get('category') or '').strip()

    today = datetime.now().date()
    expiry_limit = today + timedelta(days=days_threshold)

    vendor_map = {v.vendor_id: v.name for v in GeneralStoreVendor.objects.filter(is_active__in=[True]) if v.vendor_id}

    expiry_items = []
    total_short_expiry_qty = 0.0
    total_short_expiry_value = 0.0
    critical_count = 0
    expired_count = 0

    grn_qs = storesGRN.objects.filter(is_active__in=[True], is_approved__in=[True]).order_by('-date')
    if vendor_filter:
        grn_qs = grn_qs.filter(vendor_id=vendor_filter)
    if department_filter and department_filter != 'ALL':
        dept_str = str(department_filter).strip()
        dept_candidates = get_department_candidates(dept_str)
        q_dept = Q()
        for cand in dept_candidates:
            q_dept |= Q(department=cand) | Q(department__iexact=cand)
        grn_qs = grn_qs.filter(q_dept)

    for grn in grn_qs:
        if getattr(grn, 'is_cancelled', False) or not _grn_matches_purchase_category(grn, purchase_category):
            continue
        v_id = str(grn.vendor_id or '')
        v_name = vendor_map.get(v_id) or v_id
        items = grn.items
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except Exception:
                items = []
        if isinstance(items, list):
            for it in items:
                exp_str = it.get('expiry_date') or it.get('exp_date') or it.get('expiry')
                if not exp_str:
                    continue

                try:
                    exp_date = None
                    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%Y", "%Y/%m/%d"):
                        try:
                            exp_date = datetime.strptime(str(exp_str).strip(), fmt).date()
                            break
                        except Exception:
                            pass
                    if not exp_date:
                        continue
                except Exception:
                    continue

                if exp_date <= expiry_limit:
                    i_id = str(it.get('item_id') or it.get('id') or '')
                    i_name = it.get('itemName') or it.get('name') or i_id
                    qty = safe_float(it.get('quantity'))
                    rate = safe_float(it.get('rate') or it.get('purchase_price') or it.get('unit_price'))
                    val = qty * rate
                    days_remaining = (exp_date - today).days

                    status_label = 'EXPIRED' if days_remaining < 0 else ('CRITICAL' if days_remaining <= 30 else 'ALERT')
                    if days_remaining < 0:
                        expired_count += 1
                    elif days_remaining <= 30:
                        critical_count += 1

                    if search_query:
                        sq = search_query.lower()
                        if sq not in i_name.lower() and sq not in i_id.lower() and sq not in str(it.get('batch_no', '')).lower():
                            continue

                    total_short_expiry_qty += qty
                    total_short_expiry_value += val

                    expiry_items.append({
                        'grn_number': grn.grn_number,
                        'grn_date': grn.date.strftime('%Y-%m-%d') if grn.date else None,
                        'vendor_id': v_id,
                        'vendor_name': v_name,
                        'item_id': i_id,
                        'item_name': i_name,
                        'batch_no': it.get('batch_no') or it.get('batch') or 'N/A',
                        'expiry_date': exp_date.strftime('%Y-%m-%d'),
                        'days_remaining': days_remaining,
                        'status': status_label,
                        'quantity': qty,
                        'rate': round(rate, 2),
                        'total_value': round(val, 2),
                        'rack_no': it.get('rack_no') or '',
                        'shelf_no': it.get('shelf_no') or ''
                    })

    expiry_items.sort(key=lambda x: x['days_remaining'])

    return Response({
        "success": True,
        "days_threshold": days_threshold,
        "summary": {
            "total_items": len(expiry_items),
            "expired_count": expired_count,
            "critical_count": critical_count,
            "total_quantity": round(total_short_expiry_qty, 2),
            "total_value": round(total_short_expiry_value, 2)
        },
        "data": expiry_items
    }, status=status.HTTP_200_OK)


# ==============================================================================
# 8. Reorder Level Indication Report
# ==============================================================================

@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def stores_reorder_level_report(request):
    status_filter = request.query_params.get('status') or request.GET.get('status') # OUT_OF_STOCK, LOW_STOCK, ADEQUATE
    search_query = request.query_params.get('search') or request.GET.get('search') or ''
    department_filter = request.query_params.get('department') or request.GET.get('department')
    group_filter = request.query_params.get('group') or request.GET.get('group')

    items_qs = ItemMaster.objects.filter(is_active__in=[True]).order_by('itemName')
    if department_filter:
        dept_str = str(department_filter).strip()
        dept_cands = list(get_department_candidates(dept_str))
        q_dept = Q()
        for cand in dept_cands:
            q_dept |= Q(department=cand) | Q(department__iexact=cand)
        if dept_cands:
            items_qs = items_qs.filter(q_dept)
        else:
            items_qs = items_qs.filter(department=dept_str)
    if group_filter:
        items_qs = items_qs.filter(group=group_filter)

    cat_map, dept_map, group_map, _, _ = get_lookup_maps()
    report_items = []
    out_of_stock_count = 0
    low_stock_count = 0
    adequate_count = 0
    total_reorder_est_cost = 0.0

    for itm in items_qs:
        i_id = str(itm.item_id)
        i_name = itm.itemName

        if search_query:
            sq = search_query.lower()
            if sq not in i_name.lower() and sq not in i_id.lower():
                continue

        current_stock = safe_float(itm.total_quantity)
        reorder_level = safe_float(itm.stockReorderLevel)

        if current_stock <= 0:
            stock_status = 'OUT_OF_STOCK'
            out_of_stock_count += 1
        elif reorder_level > 0 and current_stock <= reorder_level:
            stock_status = 'LOW_STOCK'
            low_stock_count += 1
        else:
            stock_status = 'ADEQUATE'
            adequate_count += 1

        if status_filter and stock_status != status_filter:
            continue

        unit_price = safe_float(itm.unit_price)
        suggested_reorder_qty = max(0.0, (reorder_level * 2) - current_stock) if reorder_level > 0 else (10.0 if current_stock <= 0 else 0.0)
        est_cost = suggested_reorder_qty * unit_price
        total_reorder_est_cost += est_cost

        grp_code = str(itm.group or '').strip()
        grp_name = group_map.get(grp_code) or grp_code
        cat_code = str(itm.category or '').strip()
        cat_name = cat_map.get(cat_code) or cat_code

        report_items.append({
            'item_id': i_id,
            'item_name': i_name,
            'department': dept_map.get(str(itm.department)) or itm.department or 'Stores',
            'group': grp_name,
            'group_name': grp_name,
            'group_code': grp_code,
            'category': cat_name,
            'category_name': cat_name,
            'category_code': cat_code,
            'ved_category': itm.ved_category or 'D',
            'abc_category': itm.abc_category or 'C',
            'rack_no': itm.rack_no or '',
            'shelf_no': itm.shelf_no or '',
            'current_stock': current_stock,
            'reorder_level': reorder_level,
            'stock_status': stock_status,
            'unit_price': round(unit_price, 2),
            'suggested_reorder_qty': round(suggested_reorder_qty, 2),
            'estimated_reorder_cost': round(est_cost, 2)
        })

    # Sort so OUT_OF_STOCK and LOW_STOCK appear first
    order_map = {'OUT_OF_STOCK': 0, 'LOW_STOCK': 1, 'ADEQUATE': 2}
    report_items.sort(key=lambda x: (order_map.get(x['stock_status'], 3), -x['suggested_reorder_qty']))

    return Response({
        "success": True,
        "summary": {
            "total_items_tracked": len(report_items),
            "out_of_stock_count": out_of_stock_count,
            "low_stock_count": low_stock_count,
            "adequate_count": adequate_count,
            "total_estimated_reorder_cost": round(total_reorder_est_cost, 2)
        },
        "data": report_items
    }, status=status.HTTP_200_OK)


# ==============================================================================
# 9. Barcode Entry & Rack Classification Views
# ==============================================================================

@api_view(['GET', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def stores_item_rack_update(request):
    employee_id = request.data.get('auth-user-id', 'system')

    if request.method == 'GET':
        rack = request.query_params.get('rack_no') or request.GET.get('rack_no')
        shelf = request.query_params.get('shelf_no') or request.GET.get('shelf_no')
        barcode = request.query_params.get('barcode') or request.GET.get('barcode')
        department = request.query_params.get('department') or request.GET.get('department')
        search_query = request.query_params.get('search') or request.GET.get('search') or ''

        qs = ItemMaster.objects.filter(is_active__in=[True]).order_by('rack_no', 'shelf_no', 'itemName')
        if rack:
            qs = qs.filter(rack_no__iexact=rack)
        if shelf:
            qs = qs.filter(shelf_no__iexact=shelf)
        if barcode:
            qs = qs.filter(barcode=barcode)
        if department:
            dept_str = str(department).strip()
            matched_depts = list(Department.objects.filter(
                Q(department_id__iexact=dept_str) | Q(department_name__iexact=dept_str)
            ).values_list('department_id', flat=True))
            matched_depts.append(dept_str)
            qs = qs.filter(department__in=matched_depts)
        if search_query:
            qs = qs.filter(
                Q(itemName__icontains=search_query) |
                Q(item_id__icontains=search_query) |
                Q(barcode__icontains=search_query) |
                Q(rack_no__icontains=search_query)
            )

        serializer = ItemMasterSerializer(qs, many=True)
        items_list = serializer.data

        # Distinct racks & shelves list for dropdowns (from Rack & Shelf masters + ItemMaster)
        master_racks = list(Rack.objects.filter(is_active__in=[True]).values_list('rack_name', flat=True))
        item_racks = list(ItemMaster.objects.filter(is_active__in=[True]).values_list('rack_no', flat=True).distinct())
        all_racks = sorted(list(set([r for r in (master_racks + item_racks) if r])))

        master_shelves = list(Shelf.objects.filter(is_active__in=[True]).values_list('shelf_name', flat=True))
        item_shelves = list(ItemMaster.objects.filter(is_active__in=[True]).values_list('shelf_no', flat=True).distinct())
        all_shelves = sorted(list(set([s for s in (master_shelves + item_shelves) if s])))

        rack_objects = list(Rack.objects.filter(is_active__in=[True]).values('rack_id', 'rack_name', 'description'))
        shelf_objects = list(Shelf.objects.filter(is_active__in=[True]).values('shelf_id', 'shelf_name', 'rack_id', 'description'))

        return Response({
            "success": True,
            "racks": all_racks,
            "shelves": all_shelves,
            "rack_masters": rack_objects,
            "shelf_masters": shelf_objects,
            "data": items_list
        }, status=status.HTTP_200_OK)

    elif request.method == 'POST':
        # Support bulk update via "items" list or single item update
        items_payload = request.data.get('items')
        if items_payload and isinstance(items_payload, list):
            updated_count = 0
            for entry in items_payload:
                it_id = entry.get('item_id')
                if not it_id:
                    continue
                itm = ItemMaster.objects.filter(item_id=it_id, is_active__in=[True]).first()
                if itm:
                    if 'rack_no' in entry:
                        itm.rack_no = entry.get('rack_no')
                    if 'shelf_no' in entry:
                        itm.shelf_no = entry.get('shelf_no')
                    if 'bin_no' in entry:
                        itm.bin_no = entry.get('bin_no')
                    if 'barcode' in entry:
                        itm.barcode = entry.get('barcode')
                    itm.lastmodified_by = employee_id
                    itm.save()
                    updated_count += 1

            return Response({
                "success": True,
                "message": f"Successfully updated {updated_count} items with rack and barcode details"
            }, status=status.HTTP_200_OK)

        item_id = request.data.get('item_id')
        if not item_id:
            return Response({"error": "item_id or items list is required"}, status=status.HTTP_400_BAD_REQUEST)

        item = ItemMaster.objects.filter(item_id=item_id, is_active__in=[True]).first()
        if not item:
            return Response({"error": "Item not found"}, status=status.HTTP_404_NOT_FOUND)

        if 'rack_no' in request.data:
            item.rack_no = request.data.get('rack_no')
        if 'shelf_no' in request.data:
            item.shelf_no = request.data.get('shelf_no')
        if 'bin_no' in request.data:
            item.bin_no = request.data.get('bin_no')
        if 'barcode' in request.data:
            item.barcode = request.data.get('barcode')

        item.lastmodified_by = employee_id
        item.save()

        serializer = ItemMasterSerializer(item)
        return Response({
            "success": True,
            "message": "Item rack & barcode details updated successfully",
            "data": serializer.data
        }, status=status.HTTP_200_OK)


# ==============================================================================
# 10. Stores Indent Return Views (Department Indent Returns & Approval)
# ==============================================================================

@api_view(['GET', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def stores_indent_return_list_create(request):
    employee_id = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    outlet_code = request.data.get('auth-outlet-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')

    if request.method == 'GET':
        from_date = request.query_params.get('from_date') or request.GET.get('from_date')
        to_date = request.query_params.get('to_date') or request.GET.get('to_date')
        department = request.query_params.get('department') or request.GET.get('department')
        status_filter = request.query_params.get('status') or request.GET.get('status')
        intent_id = request.query_params.get('intent_id') or request.GET.get('intent_id')
        search_query = request.query_params.get('search') or request.GET.get('search') or ''

        qs = StoresIndentReturn.objects.filter(is_active__in=[True]).order_by('-return_date', '-created_date')
        if from_date:
            qs = qs.filter(return_date__gte=from_date)
        if to_date:
            qs = qs.filter(return_date__lte=to_date)
        if department:
            dept_str = str(department).strip()
            dept_cands = list(get_department_candidates(dept_str))
            q_dept = Q()
            for cand in dept_cands:
                q_dept |= Q(department=cand) | Q(department__iexact=cand) | Q(department_name__iexact=cand)
            if dept_cands:
                qs = qs.filter(q_dept)
            else:
                qs = qs.filter(Q(department=dept_str) | Q(department_name=dept_str))
        if status_filter:
            qs = qs.filter(status=status_filter)
        if intent_id:
            qs = qs.filter(intent_id=intent_id)

        serializer = StoresIndentReturnSerializer(qs, many=True)
        return_list = serializer.data

        emp_map = get_employee_name_map()
        for r in return_list:
            cb = str(r.get("created_by") or r.get("user") or "").strip()
            r["created_by_name"] = emp_map.get(cb) or cb or "Department User"

        if search_query:
            sq = search_query.lower()
            return_list = [
                r for r in return_list
                if sq in str(r.get('return_id', '')).lower()
                or sq in str(r.get('intent_id', '')).lower()
                or sq in str(r.get('department_name', '')).lower()
                or sq in str(r.get('remarks', '')).lower()
            ]

        return Response({
            "success": True,
            "count": len(return_list),
            "data": return_list
        }, status=status.HTTP_200_OK)

    elif request.method == 'POST':
        data = request.data.copy()
        if not data.get('return_id'):
            data['return_id'] = generate_custom_id(StoresIndentReturn, 'return_id', 'INRET', 5)

        data['created_by'] = employee_id
        data['branch_code'] = branch_code
        data['outlet_code'] = outlet_code
        data['hospital_code'] = hospital_code

        # Department name lookup if not provided
        dept_code = data.get('department')
        if dept_code and not data.get('department_name'):
            dept = Department.objects.filter(department_id=dept_code, is_active__in=[True]).first()
            if dept:
                data['department_name'] = dept.department_name

        items = data.get('items', [])
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except Exception:
                items = []

        total_qty = sum(safe_int(it.get('return_quantity') or it.get('quantity') or 0) for it in items)
        total_val = sum(safe_float(it.get('return_quantity') or it.get('quantity') or 0) * safe_float(it.get('unit_price') or 0) for it in items)

        data['total_returned_qty'] = total_qty
        data['total_returned_value'] = total_val
        data['status'] = 'Pending'

        serializer = StoresIndentReturnSerializer(data=data)
        if serializer.is_valid():
            serializer.save()
            return Response({
                "success": True,
                "message": "Indent return submitted successfully and sent for approval",
                "data": serializer.data
            }, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
def stores_indent_return_approve(request, pk):
    employee_id = request.data.get('auth-user-id', 'system')
    branch_code = request.data.get('auth-branch-code', 'system')
    hospital_code = request.data.get('auth-hospital-code', 'system')

    ret_obj = StoresIndentReturn.objects.filter(return_id=pk, is_active__in=[True]).first()
    if not ret_obj:
        return Response({"error": "Indent return record not found"}, status=status.HTTP_404_NOT_FOUND)

    if ret_obj.status == 'Approved':
        return Response({"error": "This return is already approved"}, status=status.HTTP_400_BAD_REQUEST)

    items = ret_obj.items or []
    if isinstance(items, str):
        try:
            items = json.loads(items)
        except Exception:
            items = []

    # Optional custom approval item adjustments passed in request
    req_items = request.data.get('items')
    if req_items and isinstance(req_items, list):
        items = req_items
        ret_obj.items = req_items

    for it in items:
        item_id = it.get('item_id')
        ret_qty = safe_int(it.get('return_quantity') or it.get('quantity') or 0)

        if item_id and ret_qty > 0:
            # 1. Deduct approved_quantity from ItemMaster (which increases available stock in Central Stores)
            try:
                item_master = ItemMaster.objects.filter(item_id=item_id).first()
                if item_master:
                    item_master.approved_quantity = max(0, (item_master.approved_quantity or 0) - ret_qty)
                    item_master.lastmodified_by = employee_id
                    item_master.save()
            except Exception as e:
                print(f"Error updating ItemMaster on return: {e}")

            # 2. If Department is DEPT002 (Lab), deduct from Stores_LabApprovedItem
            if ret_obj.department == 'DEPT002':
                lab_item = Stores_LabApprovedItem.objects.filter(
                    item_id=item_id,
                    branch_code=branch_code,
                    hospital_code=hospital_code
                ).first()
                if lab_item:
                    lab_item.quantity = max(0, (lab_item.quantity or 0) - ret_qty)
                    lab_item.lastmodified_by = employee_id
                    lab_item.save()

            # 3. Update original storesIntent record returned_quantity
            if ret_obj.intent_id:
                intent_obj = storesIntent.objects.filter(intent_id=ret_obj.intent_id, is_active__in=[True]).first()
                if intent_obj and intent_obj.items:
                    updated_items = []
                    for ind_it in intent_obj.items:
                        if str(ind_it.get('item_id')) == str(item_id):
                            curr_ret = int(ind_it.get('returned_quantity') or 0)
                            ind_it['returned_quantity'] = curr_ret + ret_qty
                        updated_items.append(ind_it)
                    intent_obj.items = updated_items
                    intent_obj.lastmodified_by = employee_id
                    intent_obj.save()

    ret_obj.status = 'Approved'
    ret_obj.approved_by = employee_id
    ret_obj.approved_date = timezone.now()
    ret_obj.lastmodified_by = employee_id
    ret_obj.save()

    serializer = StoresIndentReturnSerializer(ret_obj)
    return Response({
        "success": True,
        "message": "Indent return approved successfully. Stock restored to central inventory.",
        "data": serializer.data
    }, status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([HasRoleAndDataPermission])
def stores_indent_return_reject(request, pk):
    employee_id = request.data.get('auth-user-id', 'system')
    ret_obj = StoresIndentReturn.objects.filter(return_id=pk, is_active__in=[True]).first()
    if not ret_obj:
        return Response({"error": "Indent return record not found"}, status=status.HTTP_404_NOT_FOUND)

    if ret_obj.status == 'Approved':
        return Response({"error": "Approved returns cannot be rejected"}, status=status.HTTP_400_BAD_REQUEST)

    rejection_reason = request.data.get('rejection_reason', 'Rejected by Stores Manager')
    ret_obj.status = 'Rejected'
    ret_obj.rejection_reason = rejection_reason
    ret_obj.approved_by = employee_id
    ret_obj.approved_date = timezone.now()
    ret_obj.lastmodified_by = employee_id
    ret_obj.save()

    serializer = StoresIndentReturnSerializer(ret_obj)
    return Response({
        "success": True,
        "message": "Indent return marked as Rejected.",
        "data": serializer.data
    }, status=status.HTTP_200_OK)


@api_view(['DELETE'])
@permission_classes([HasRoleAndDataPermission])
def stores_indent_return_delete(request, pk):
    employee_id = request.data.get('auth-user-id', 'system')
    ret_obj = StoresIndentReturn.objects.filter(return_id=pk, is_active__in=[True]).first()
    if not ret_obj:
        return Response({"error": "Indent return record not found"}, status=status.HTTP_404_NOT_FOUND)

    if ret_obj.status == 'Approved':
        return Response({"error": "Approved returns cannot be deleted"}, status=status.HTTP_400_BAD_REQUEST)

    ret_obj.is_active = False
    ret_obj.lastmodified_by = employee_id
    ret_obj.save()
    return Response({"success": True, "message": "Indent return deleted successfully"}, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([HasRoleAndDataPermission])
def stores_opening_stock_report(request):
    """
    Returns audit log report of Item Opening Stock entries.
    Supports filtering by from_date, to_date, department, group, search.
    """
    from_date_str = request.query_params.get('from_date') or request.GET.get('from_date')
    to_date_str = request.query_params.get('to_date') or request.GET.get('to_date')
    search = request.query_params.get('search') or request.GET.get('search')
    department = request.query_params.get('department') or request.GET.get('department')
    group = request.query_params.get('group') or request.GET.get('group')

    logs = ItemOpeningStockLog.objects.filter(is_active__in=[True])

    if from_date_str:
        try:
            from_d = datetime.strptime(from_date_str.strip(), "%Y-%m-%d").date()
            from_dt = timezone.make_aware(datetime.combine(from_d, datetime.min.time())) if timezone.is_aware(timezone.now()) else datetime.combine(from_d, datetime.min.time())
            logs = logs.filter(created_date__gte=from_dt)
        except Exception:
            pass

    if to_date_str:
        try:
            to_d = datetime.strptime(to_date_str.strip(), "%Y-%m-%d").date()
            to_dt = timezone.make_aware(datetime.combine(to_d, datetime.max.time())) if timezone.is_aware(timezone.now()) else datetime.combine(to_d, datetime.max.time())
            logs = logs.filter(created_date__lte=to_dt)
        except Exception:
            pass

    if department:
        dept_str = str(department).strip()
        dept_candidates = get_department_candidates(dept_str)
        q_dept = Q()
        for cand in dept_candidates:
            q_dept |= Q(department=cand) | Q(department__iexact=cand) | Q(department_name__iexact=cand)
        logs = logs.filter(q_dept)

    if group:
        grp_str = str(group).strip()
        grp_obj = Group.objects.filter(Q(group_id=grp_str) | Q(group_name__iexact=grp_str)).first()
        grp_code = grp_obj.group_id if grp_obj else grp_str
        logs = logs.filter(Q(group=grp_code) | Q(group__iexact=grp_str))

    if search:
        s = search.strip()
        logs = logs.filter(
            Q(item_id__icontains=s) |
            Q(item_name__icontains=s) |
            Q(log_id__icontains=s) |
            Q(remark__icontains=s)
        )

    logs = logs.order_by('-created_date')

    serializer = ItemOpeningStockLogSerializer(logs, many=True)
    serialized_data = serializer.data

    total_logs = len(serialized_data)
    unique_items = len(set(log.get('item_id') for log in serialized_data if log.get('item_id')))
    total_opening_stock = sum(float(log.get('opening_stock') or 0.0) for log in serialized_data)

    return Response({
        "success": True,
        "summary": {
            "total_logs": total_logs,
            "unique_items": unique_items,
            "total_opening_stock": round(total_opening_stock, 2)
        },
        "results": serialized_data
    })


@api_view(['GET', 'POST', 'PATCH', 'DELETE'])
@permission_classes([HasRoleAndDataPermission])
def stores_intent_department_approval_view(request, employee_id=None):
    col = stores_intent_dept_approval_collection

    if request.method == 'GET':
        emp_query = employee_id or request.GET.get('employee_id')
        if emp_query:
            emp_clean = str(emp_query).strip()
            doc = col.find_one({"employee_id": emp_clean, "is_active": True})
            if not doc:
                doc = col.find_one({"employee_id": emp_clean})
            depts = (doc.get("departments") if doc else []) or []
            return Response({
                "success": True,
                "data": {
                    "employee_id": emp_clean,
                    "departments": depts,
                    "created_by": doc.get("created_by") if doc else None,
                    "created_date": doc.get("created_date") if doc else None,
                    "lastmodified_by": doc.get("lastmodified_by") if doc else None,
                    "lastmodified_date": doc.get("lastmodified_date") if doc else None
                }
            })
        else:
            docs = list(col.find({"is_active": True}))
            emp_map = get_employee_name_map()
            results = []
            for d in docs:
                eid = str(d.get("employee_id") or "").strip()
                if eid:
                    results.append({
                        "employee_id": eid,
                        "employee_name": emp_map.get(eid, eid),
                        "departments": d.get("departments") or [],
                        "departments_count": len(d.get("departments") or []),
                        "created_by": d.get("created_by"),
                        "created_date": d.get("created_date")
                    })
            return Response({"success": True, "data": results})

    elif request.method in ['POST', 'PATCH']:
        data = request.data or {}
        emp_id = str(data.get("employee_id") or employee_id or "").strip()
        if not emp_id:
            return Response({"success": False, "error": "employee_id is required"}, status=status.HTTP_400_BAD_REQUEST)

        raw_depts = data.get("departments")
        departments_list = list(raw_depts) if isinstance(raw_depts, list) else []
        auth_user = request.data.get('auth-user-id') or request.META.get('HTTP_AUTH_USER_ID') or str(getattr(request, 'user', 'system')) or 'system'
        now_dt = timezone.now()

        existing = col.find_one({"employee_id": emp_id})
        update_set = {
            "departments": departments_list,
            "is_active": True,
            "lastmodified_by": auth_user,
            "lastmodified_date": now_dt
        }
        if not existing:
            update_set["employee_id"] = emp_id
            update_set["created_by"] = auth_user
            update_set["created_date"] = now_dt

        col.update_one({"employee_id": emp_id}, {"$set": update_set}, upsert=True)
        return Response({
            "success": True,
            "message": "Store Intent department assignments saved successfully",
            "data": {
                "employee_id": emp_id,
                "departments": departments_list
            }
        })

    elif request.method == 'DELETE':
        emp_id = str(employee_id or request.GET.get('employee_id') or request.data.get('employee_id') or "").strip()
        if not emp_id:
            return Response({"success": False, "error": "employee_id is required"}, status=status.HTTP_400_BAD_REQUEST)
        col.update_one({"employee_id": emp_id}, {"$set": {"departments": [], "is_active": False, "lastmodified_date": timezone.now()}})
        return Response({"success": True, "message": "Assignments deleted successfully"})


def _sanitize_package_items(raw_items):
    import re as _re
    cleaned = []
    if not isinstance(raw_items, list):
        return cleaned
    for it in raw_items:
        if not isinstance(it, dict):
            continue
        iid = str(it.get("item_id") or "").strip()
        if not iid:
            continue
        q_str = str(it.get("quantity") if it.get("quantity") is not None else "0").strip()
        qty = int(float(q_str)) if _re.fullmatch(r"\d+(\.\d+)?", q_str) else 0
        if qty <= 0:
            continue
        cleaned.append({
            "item_id": iid,
            "name": str(it.get("name") or it.get("itemName") or "").strip(),
            "hsn": str(it.get("hsn") or "-").strip() or "-",
            "quantity": qty,
        })
    return cleaned


def _is_hod_for_department(auth_user, dept):
    emp_id = str(auth_user or "").strip()
    dept_str = str(dept or "").strip()
    if not emp_id or not dept_str:
        return False
    hod_doc = stores_intent_dept_approval_collection.find_one(
        {"employee_id": emp_id, "is_active": {"$ne": False}},
        {"departments": 1, "_id": 0}
    )
    assigned = (hod_doc.get("departments") if hod_doc else None) or []
    if not assigned:
        return False
    assigned_upper = {str(d).strip().upper() for d in assigned if str(d).strip()}
    dept_tokens = {dept_str.upper()}
    try:
        d_doc = department_collection.find_one(
            {"$or": [{"department_code": dept_str}, {"department_name": dept_str}, {"department_id": dept_str}]},
            {"department_code": 1, "department_name": 1, "department_id": 1, "_id": 0}
        )
        if d_doc:
            for k in ("department_code", "department_name", "department_id"):
                if d_doc.get(k):
                    dept_tokens.add(str(d_doc[k]).strip().upper())
    except Exception:
        pass
    return bool(dept_tokens & assigned_upper)


@api_view(['GET', 'POST'])
@permission_classes([HasRoleAndDataPermission])
def stores_intent_packages_list_create(request):
    col = hms_db["hospital_storesintentpackage"]

    if request.method == 'GET':
        dept = str(request.GET.get('department') or '').strip()
        ns = str(request.GET.get('nursing_station') or '').strip()
        query = {"is_active": {"$ne": False}}
        and_clauses = []
        if dept and dept.upper() != 'ALL':
            and_clauses.append({"$or": [{"department": dept}, {"departments": dept}]})
        if ns and ns.upper() != 'ALL':
            and_clauses.append({"$or": [
                {"nursing_station": ns},
                {"nursing_station_id": ns},
                {"nursing_stations": ns},
                {"nursing_station_ids": ns},
                {"nursing_stations": {"$size": 0}},
                {"$and": [
                    {"nursing_station": {"$in": ["", None]}},
                    {"nursing_stations": {"$exists": False}},
                ]},
            ]})
        if and_clauses:
            query["$and"] = and_clauses
        docs = list(col.find(query).sort("package_name", 1))
        results = []
        for d in docs:
            d["_id"] = str(d["_id"])
            if isinstance(d.get("created_date"), (datetime, date)):
                d["created_date"] = d["created_date"].isoformat()
            if isinstance(d.get("lastmodified_date"), (datetime, date)):
                d["lastmodified_date"] = d["lastmodified_date"].isoformat()
            results.append(d)
        return Response({"success": True, "data": results})

    elif request.method == 'POST':
        data = request.data or {}
        pkg_name = str(data.get("package_name") or "").strip()
        raw_depts = data.get("departments")
        if isinstance(raw_depts, list) and raw_depts:
            dept_list = [str(d).strip() for d in raw_depts if str(d).strip()]
        else:
            single_d = str(data.get("department") or "").strip()
            dept_list = [single_d] if single_d else []
        dept = dept_list[0] if dept_list else ""

        raw_dept_names = data.get("department_names")
        if isinstance(raw_dept_names, list) and raw_dept_names:
            dept_names = [str(n).strip() for n in raw_dept_names if str(n).strip()]
        else:
            dept_names = [str(data.get("department_name") or dept).strip()] if dept else []

        raw_ns = data.get("nursing_stations")
        if isinstance(raw_ns, list):
            ns_list = [str(n).strip() for n in raw_ns if str(n).strip()]
        else:
            single_ns = str(data.get("nursing_station") or "").strip()
            ns_list = [single_ns] if single_ns else []

        raw_ns_ids = data.get("nursing_station_ids")
        if isinstance(raw_ns_ids, list):
            ns_ids = [str(n).strip() for n in raw_ns_ids if str(n).strip()]
        else:
            single_ns_id = str(data.get("nursing_station_id") or "").strip()
            ns_ids = [single_ns_id] if single_ns_id else []

        if not pkg_name:
            return Response({"success": False, "error": "package_name is required"}, status=status.HTTP_400_BAD_REQUEST)
        if not dept_list:
            return Response({"success": False, "error": "At least one department is required"}, status=status.HTTP_400_BAD_REQUEST)

        auth_user = data.get('auth-user-id') or request.META.get('HTTP_AUTH_USER_ID') or 'system'
        for d_code in dept_list:
            if not _is_hod_for_department(auth_user, d_code):
                return Response(
                    {"success": False, "error": f"Only an assigned Department HOD can create intent packages for department '{d_code}'."},
                    status=status.HTTP_403_FORBIDDEN
                )

        items = _sanitize_package_items(data.get("items"))
        if not items:
            return Response({"success": False, "error": "At least one item with quantity > 0 is required"}, status=status.HTTP_400_BAD_REQUEST)

        # Generate sequential SPKG00001 ID
        last_doc = col.find_one({"package_id": {"$regex": r"^SPKG\d+$"}}, sort=[("package_id", -1)])
        next_num = 1
        if last_doc and last_doc.get("package_id"):
            try:
                next_num = int(str(last_doc["package_id"])[4:]) + 1
            except Exception:
                next_num = col.count_documents({}) + 1
        pkg_id = f"SPKG{next_num:05d}"

        auth_user = data.get('auth-user-id') or request.META.get('HTTP_AUTH_USER_ID') or 'system'
        branch_code = data.get('auth-branch-code') or 'SHB001'
        hospital_code = data.get('auth-hospital-code') or 'SH001'
        now_dt = timezone.now()

        doc = {
            "package_id": pkg_id,
            "package_name": pkg_name,
            "department": dept,
            "departments": dept_list,
            "department_name": dept_names[0] if dept_names else dept,
            "department_names": dept_names,
            "nursing_station": ns_list[0] if ns_list else "",
            "nursing_stations": ns_list,
            "nursing_station_id": ns_ids[0] if ns_ids else "",
            "nursing_station_ids": ns_ids,
            "items": items,
            "is_active": True,
            "branch_code": branch_code,
            "hospital_code": hospital_code,
            "created_by": str(auth_user),
            "created_date": now_dt,
            "lastmodified_by": str(auth_user),
            "lastmodified_date": now_dt,
        }
        res = col.insert_one(doc)
        doc["_id"] = str(res.inserted_id)
        doc["created_date"] = now_dt.isoformat()
        doc["lastmodified_date"] = now_dt.isoformat()
        return Response({"success": True, "message": "Package created successfully", "data": doc}, status=status.HTTP_201_CREATED)


@api_view(['GET', 'PATCH', 'DELETE'])
@permission_classes([HasRoleAndDataPermission])
def stores_intent_package_detail(request, pk):
    col = hms_db["hospital_storesintentpackage"]
    doc = col.find_one({"package_id": str(pk).strip(), "is_active": {"$ne": False}})
    if not doc:
        return Response({"success": False, "error": "Package not found"}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'GET':
        doc["_id"] = str(doc["_id"])
        if isinstance(doc.get("created_date"), (datetime, date)):
            doc["created_date"] = doc["created_date"].isoformat()
        if isinstance(doc.get("lastmodified_date"), (datetime, date)):
            doc["lastmodified_date"] = doc["lastmodified_date"].isoformat()
        return Response({"success": True, "data": doc})

    elif request.method == 'PATCH':
        data = request.data or {}
        auth_user = data.get('auth-user-id') or request.META.get('HTTP_AUTH_USER_ID') or 'system'
        existing_depts = doc.get("departments") if isinstance(doc.get("departments"), list) and doc.get("departments") else ([doc.get("department")] if doc.get("department") else [])
        raw_new_depts = data.get("departments")
        if isinstance(raw_new_depts, list) and raw_new_depts:
            new_depts = [str(d).strip() for d in raw_new_depts if str(d).strip()]
        elif "department" in data and str(data.get("department") or "").strip():
            new_depts = [str(data.get("department")).strip()]
        else:
            new_depts = existing_depts

        for d_code in set(existing_depts + new_depts):
            if d_code and not _is_hod_for_department(auth_user, d_code):
                return Response(
                    {"success": False, "error": f"Only an assigned Department HOD can modify intent packages for department '{d_code}'."},
                    status=status.HTTP_403_FORBIDDEN
                )

        update_set = {
            "lastmodified_by": str(auth_user),
            "lastmodified_date": timezone.now(),
        }
        if "package_name" in data:
            name_val = str(data.get("package_name") or "").strip()
            if not name_val:
                return Response({"success": False, "error": "package_name cannot be empty"}, status=status.HTTP_400_BAD_REQUEST)
            update_set["package_name"] = name_val
        if "departments" in data or "department" in data:
            update_set["departments"] = new_depts
            update_set["department"] = new_depts[0] if new_depts else ""
        if "department_names" in data or "department_name" in data:
            raw_names = data.get("department_names")
            if isinstance(raw_names, list) and raw_names:
                dnames = [str(n).strip() for n in raw_names if str(n).strip()]
            else:
                dnames = [str(data.get("department_name") or "").strip()]
            update_set["department_names"] = dnames
            update_set["department_name"] = dnames[0] if dnames else ""
        if "nursing_stations" in data or "nursing_station" in data:
            raw_ns = data.get("nursing_stations")
            if isinstance(raw_ns, list):
                ns_list = [str(n).strip() for n in raw_ns if str(n).strip()]
            else:
                single_ns = str(data.get("nursing_station") or "").strip()
                ns_list = [single_ns] if single_ns else []
            update_set["nursing_stations"] = ns_list
            update_set["nursing_station"] = ns_list[0] if ns_list else ""
        if "nursing_station_ids" in data or "nursing_station_id" in data:
            raw_ns_ids = data.get("nursing_station_ids")
            if isinstance(raw_ns_ids, list):
                ns_ids = [str(n).strip() for n in raw_ns_ids if str(n).strip()]
            else:
                single_ns_id = str(data.get("nursing_station_id") or "").strip()
                ns_ids = [single_ns_id] if single_ns_id else []
            update_set["nursing_station_ids"] = ns_ids
            update_set["nursing_station_id"] = ns_ids[0] if ns_ids else ""
        if "items" in data:
            items = _sanitize_package_items(data.get("items"))
            if not items:
                return Response({"success": False, "error": "At least one item with quantity > 0 is required"}, status=status.HTTP_400_BAD_REQUEST)
            update_set["items"] = items

        col.update_one({"_id": doc["_id"]}, {"$set": update_set})
        updated = col.find_one({"_id": doc["_id"]})
        updated["_id"] = str(updated["_id"])
        if isinstance(updated.get("created_date"), (datetime, date)):
            updated["created_date"] = updated["created_date"].isoformat()
        if isinstance(updated.get("lastmodified_date"), (datetime, date)):
            updated["lastmodified_date"] = updated["lastmodified_date"].isoformat()
        return Response({"success": True, "message": "Package updated successfully", "data": updated})

    elif request.method == 'DELETE':
        auth_user = (request.data or {}).get('auth-user-id') or request.META.get('HTTP_AUTH_USER_ID') or 'system'
        if not _is_hod_for_department(auth_user, doc.get("department")):
            return Response(
                {"success": False, "error": "Only an assigned Department HOD can delete intent packages for this department."},
                status=status.HTTP_403_FORBIDDEN
            )
        col.update_one(
            {"_id": doc["_id"]},
            {"$set": {"is_active": False, "lastmodified_by": str(auth_user), "lastmodified_date": timezone.now()}}
        )
        return Response({"success": True, "message": "Package deleted successfully"})






