from rest_framework.decorators import api_view, permission_classes
from pyauth.auth import HasRoleAndDataPermission
from django.http import JsonResponse
from django.db.models import Count, Sum
from ...models import Patient, Billing
from datetime import datetime, timedelta
import pytz

@api_view(['GET'])
# @permission_classes([HasRoleAndDataPermission]) 
def marketing_area_zipcode_report(request):
    try:
        from_date_str = request.GET.get('from_date')
        to_date_str = request.GET.get('to_date')

        if not from_date_str or not to_date_str:
            return JsonResponse({'error': 'from_date and to_date are required'}, status=400)

        # Assuming the date format is YYYY-MM-DD
        try:
            from_dt = datetime.strptime(from_date_str, '%Y-%m-%d').replace(hour=0, minute=0, second=0)
            to_dt = datetime.strptime(to_date_str, '%Y-%m-%d').replace(hour=23, minute=59, second=59)
            
            # Localize to IST if needed, for now just use simple filtering
            if from_dt.tzinfo is None:
                from_dt = pytz.utc.localize(from_dt)
                to_dt = pytz.utc.localize(to_dt)
        except ValueError:
            return JsonResponse({'error': 'Invalid date format. Use YYYY-MM-DD'}, status=400)

        # Base patient query based on created_date (or registration date)
        patients_qs = Patient.objects.filter(created_date__gte=from_dt, created_date__lte=to_dt)
        
        hospital_code = (
            (request.data.get('auth-hospital-code') if isinstance(getattr(request, 'data', None), dict) else None)
            or request.headers.get('auth-hospital-code')
            or request.META.get('HTTP_AUTH_HOSPITAL_CODE')
            or ''
        )
        if hospital_code and hospital_code != 'system':
            patients_qs = patients_qs.filter(hospital_code=hospital_code)

        # Fetch all matching patients once and batch-load their Billings (eliminates N+1)
        all_patients = list(patients_qs)
        all_uhids = [p.uhid for p in all_patients if p.uhid]
        rev_by_uhid = {}
        if all_uhids:
            for p_uhid, fee in Billing.objects.filter(patient_id__in=all_uhids).values_list('patient_id', 'total_fees'):
                if fee is not None:
                    try:
                        val = float(fee.to_decimal()) if hasattr(fee, 'to_decimal') else float(str(fee))
                    except Exception:
                        val = 0.0
                    rev_by_uhid[p_uhid] = rev_by_uhid.get(p_uhid, 0.0) + val

        grouped = {}
        for p in all_patients:
            area = p.area or 'Unknown'
            zipcode = p.zipcode or 'Unknown'
            g_key = (area, zipcode)
            if g_key not in grouped:
                grouped[g_key] = {'area': area, 'zipcode': zipcode, 'patient_count': 0, 'total_revenue': 0.0, 'patients': []}
            p_revenue = rev_by_uhid.get(p.uhid, 0.0)
            grouped[g_key]['patient_count'] += 1
            grouped[g_key]['total_revenue'] += p_revenue
            grouped[g_key]['patients'].append({
                'uhid': p.uhid,
                'name': f"{p.firstName or ''} {p.lastName or ''}".strip(),
                'phone': p.mobilePhone,
                'age': p.age,
                'gender': p.gender,
                'revenue': round(p_revenue, 2)
            })

        result_data = sorted(
            [
                {**v, 'total_revenue': round(v['total_revenue'], 2)}
                for v in grouped.values()
            ],
            key=lambda x: x['patient_count'],
            reverse=True
        )

        return JsonResponse({'data': result_data}, status=200)

    except Exception as e:
        import traceback
        traceback.print_exc()
        return JsonResponse({'error': str(e)}, status=500)
