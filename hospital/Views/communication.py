import os
import json
import re
import datetime
import requests
import gridfs
from bson.objectid import ObjectId
from pymongo import MongoClient
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.core.mail import EmailMessage
from django.conf import settings
from django.utils.dateparse import parse_date
from django.utils import timezone
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework import status
from pyauth.auth import HasRoleAndDataPermission
from ..models import CommunicationLog

@api_view(['POST'])
@csrf_exempt
def upload_pdf_to_gridfs(request):
    client = None
    try:
        if request.FILES.get("file"):
            file = request.FILES["file"]

            # Validate type
            if file.content_type != "application/pdf":
                return JsonResponse({"error": "Only PDF files are allowed."}, status=400)

            # Limit size (5MB)
            if file.size > 5 * 1024 * 1024:
                return JsonResponse({"error": "File too large (max 5 MB)."}, status=400)

            # Sanitize filename
            safe_name = re.sub(r'[^a-zA-Z0-9_\.\-]', '_', file.name)

            # Connect to DB
            client = MongoClient(os.getenv('GLOBAL_DB_HOST'))
            hms_db = client[os.getenv("HMS_DB_NAME", "HMS")]
            fs = gridfs.GridFS(hms_db)

            # Upload to GridFS
            file_id = fs.put(file, filename=safe_name)

            # Generate access URL dynamically
            from django.urls import reverse
            relative_url = reverse('get_pdf_from_gridfs', args=[str(file_id)])
            public_base_url = os.getenv("PUBLIC_BASE_URL", "").strip()
            if public_base_url:
                file_url = f"{public_base_url.rstrip('/')}{relative_url}"
            else:
                file_url = request.build_absolute_uri(relative_url)

            return JsonResponse({"file_id": str(file_id), "file_url": file_url})
            
        return JsonResponse({"error": "No file uploaded"}, status=400)
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)
    finally:
        if client:
            client.close()


@api_view(['GET'])
@csrf_exempt
def get_pdf_from_gridfs(request, file_id):
    client = None
    try:
        client = MongoClient(os.getenv('GLOBAL_DB_HOST'))
        hms_db = client[os.getenv("HMS_DB_NAME", "HMS")]
        fs = gridfs.GridFS(hms_db)
        
        file = fs.get(ObjectId(file_id))
        response = HttpResponse(file.read(), content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{file.filename}"'
        return response
    except Exception as e:
        return JsonResponse({"error": "File not found or error occurred"}, status=404)
    finally:
        if client:
            client.close()


@api_view(["POST"])
# @permission_classes([HasRoleAndDataPermission])
def send_whatsapp(request):
    try:
        patient_name = request.data.get("patient_name") or request.POST.get("patient_name", "Valued Patient")
        phone = str(request.data.get("phone") or request.POST.get("phone", "")).strip()
        file_url = request.data.get("file_url") or request.POST.get("file_url")
        pdf_name = request.data.get("pdf_name") or request.POST.get("pdf_name")
        patient_id = request.data.get("patient_id") or request.POST.get("patient_id", "")
        category = request.data.get("category") or request.POST.get("category", "UTILITY")

        # If PDF file is passed directly in request (like email), handle PDF upload internally
        uploaded_file = request.FILES.get("file") or request.FILES.get("attachments")
        if not file_url and uploaded_file:
            client = None
            try:
                client = MongoClient(os.getenv('GLOBAL_DB_HOST'))
                hms_db = client[os.getenv("HMS_DB_NAME", "HMS")]
                fs = gridfs.GridFS(hms_db)
                safe_name = re.sub(r'[^a-zA-Z0-9_\.\-]', '_', uploaded_file.name)
                file_id = fs.put(uploaded_file, filename=safe_name)
                from django.urls import reverse
                relative_url = reverse('get_pdf_from_gridfs', args=[str(file_id)])
                public_base_url = os.getenv("PUBLIC_BASE_URL", "").strip()
                if public_base_url:
                    file_url = f"{public_base_url.rstrip('/')}{relative_url}"
                else:
                    file_url = request.build_absolute_uri(relative_url)
            finally:
                if client:
                    client.close()

        if not phone or not file_url:
            return Response({"success": False, "error": "Missing phone or file URL/attachment"}, status=400)

        # Clean phone number (keep digits only)
        clean_phone = re.sub(r'\D', '', phone)
        if not clean_phone.startswith("91"):
            clean_phone = f"91{clean_phone}"

        # Resolve template name from request or environment variables
        req_template = str(request.data.get("template_name", "")).strip()
        if req_template and req_template not in ["discharge", "internship"]:
            template_name = req_template
        elif "discharge" in req_template.lower():
            template_name = (os.getenv("BOTIFY_DISCHARGE_TEMPLATE_NAME") or "sh_discharge_summary_final").strip()
        else:
            template_name = (os.getenv("BOTIFY_INTERNSHIP_TEMPLATE_NAME") or "sh_hr_intership_final").strip()

        # Format Document PDF Name with Student / Patient Name
        if not pdf_name:
            clean_name = re.sub(r'[^a-zA-Z0-9_\s\-]', '', patient_name).strip()
            if "intern" in template_name.lower():
                pdf_name = f"{clean_name}_Internship_Certificate.pdf"
            elif "discharge" in template_name.lower():
                pdf_name = f"{clean_name}_Discharge_Summary.pdf"
            else:
                pdf_name = f"{clean_name}.pdf"

        if not pdf_name.lower().endswith(".pdf"):
            pdf_name = f"{pdf_name}.pdf"

        # Convert local loopback URLs (127.0.0.1 / localhost) to public URL so Meta Cloud servers & recipients can access the PDF
        public_base_url = os.getenv("PUBLIC_BASE_URL", "https://shinova.in/").strip()
        if "127.0.0.1" in file_url or "localhost" in file_url:
            if "/get-file/" in file_url:
                file_id = file_url.split("/get-file/")[1].strip("/")
                from django.urls import reverse
                relative_url = reverse('get_pdf_from_gridfs', args=[file_id])
                file_url = f"{public_base_url.rstrip('/')}{relative_url}"

        # Prepare template data parameters: {{1}} = Name, {{2}} = Public PDF Download URL
        template_data = request.data.get("templateData")
        if not template_data or not isinstance(template_data, list):
            template_data = [patient_name, file_url]

        botify_apikey = (os.getenv("BOTIFY_API_KEY") or "").strip()
        if botify_apikey.startswith("Bearer "):
            clean_api_key = botify_apikey[7:].strip()
            auth_header = botify_apikey
        else:
            clean_api_key = botify_apikey
            auth_header = f"Bearer {botify_apikey}"

        botify_url = "https://login.botify.in/api/whatsapp/external"

        headers = {
            "Authorization": auth_header,
            "Content-Type": "application/json"
        }

        # Build Meta WhatsApp Cloud API standard components structure for Document Header Templates
        components = [
            {
                "type": "header",
                "parameters": [
                    {
                        "type": "document",
                        "document": {
                            "link": file_url,
                            "filename": pdf_name
                        }
                    }
                ]
            },
            {
                "type": "body",
                "parameters": [
                    {
                        "type": "text",
                        "text": str(p)
                    } for p in template_data
                ]
            }
        ]

        body_payload = {
            "to": clean_phone,
            "type": "template",
            "templateName": template_name,
            "templateData": template_data,
            "category": category,
            "components": components,
            "filename": pdf_name,
            "fileName": pdf_name,
            "pdf_name": pdf_name,
            "file_name": pdf_name,
            "url": file_url,
            "file_url": file_url,
            "mediaUrl": file_url,
            "media_url": file_url,
            "header": {
                "type": "document",
                "document": {
                    "link": file_url,
                    "url": file_url,
                    "filename": pdf_name,
                    "fileName": pdf_name
                }
            },
            "document": {
                "link": file_url,
                "url": file_url,
                "filename": pdf_name,
                "fileName": pdf_name
            }
        }

        # Make POST request to Botify API
        r = requests.post(botify_url, json=body_payload, headers=headers, timeout=20)

        try:
            response_json = r.json()
            is_success = r.status_code in [200, 201] and (
                response_json.get("success") is True or
                response_json.get("status") in [True, "success", "200", 200] or
                response_json.get("result") == "success"
            )
        except ValueError:
            response_json = {}
            is_success = r.status_code in [200, 201]

        # Fallback to GET query params if POST method returned 400/405/404 on legacy Botify endpoint
        if not is_success and r.status_code in [400, 404, 405]:
            params = {
                "apikey": clean_api_key,
                "contact": clean_phone,
                "template": template_name,
                "params": ",".join([str(p) for p in template_data]),
                "file_url": file_url,
                "filename": pdf_name,
                "fileName": pdf_name,
            }
            r_fallback = requests.get(botify_url, params=params, timeout=20)
            try:
                fb_json = r_fallback.json()
                if r_fallback.status_code in [200, 201] and (
                    fb_json.get("success") is True or
                    fb_json.get("status") in [True, "success", "200", 200]
                ):
                    r = r_fallback
                    response_json = fb_json
                    is_success = True
            except Exception:
                pass

        status = "Success" if is_success else "Failed"
        
        # Log communication
        CommunicationLog.objects.create(
            patient_id=patient_id,
            patient_name=patient_name,
            type="WhatsApp",
            sender=os.getenv("WHATSAPP_SENDER_NUMBER", "WhatsApp API"),
            recipient=clean_phone,
            status=status,
            details=r.text,
            template_name=template_name,
            created_by=request.data.get('auth-user-id') or request.POST.get('auth-user-id') or request.GET.get('auth-user-id') or 'system',
            branch_code=request.data.get('auth-branch-code') or request.POST.get('auth-branch-code') or request.GET.get('auth-branch-code') or 'system',
            hospital_code=request.data.get('auth-hospital-code') or request.POST.get('auth-hospital-code') or request.GET.get('auth-hospital-code') or 'system'
        )

        if status == "Success":
            return Response({"success": True, "data": response_json})
        return Response({"success": False, "error": r.text}, status=400)

    except Exception as e:
        status = "Failed"
        details = str(e)
        # Log failure
        CommunicationLog.objects.create(
            patient_id=request.data.get("patient_id", ""),
            patient_name=request.data.get("patient_name", ""),
            type="WhatsApp",
            sender=os.getenv("WHATSAPP_SENDER_NUMBER", "WhatsApp API"),
            recipient=str(request.data.get("phone", "")),
            status=status,
            details=details,
            template_name=request.data.get("template_name", ""),
            created_by=request.data.get('auth-user-id') or request.POST.get('auth-user-id') or request.GET.get('auth-user-id') or 'system',
            branch_code=request.data.get('auth-branch-code') or request.POST.get('auth-branch-code') or request.GET.get('auth-branch-code') or 'system',
            hospital_code=request.data.get('auth-hospital-code') or request.POST.get('auth-hospital-code') or request.GET.get('auth-hospital-code') or 'system'
        )
        return Response({"success": False, "error": str(e)}, status=500)


@api_view(['POST'])
@csrf_exempt
@permission_classes([HasRoleAndDataPermission])
def send_email(request):
    recipient_list = request.POST.getlist('recipients') or ['shanmugainnovations@gmail.com']
    try:
        subject = request.POST.get('subject', 'No Subject')
        message = request.POST.get('message', 'No Message')
        from_email = request.POST.get('from_email', settings.DEFAULT_FROM_EMAIL)
        patient_id = request.POST.get('patient_id', '')
        patient_name = request.POST.get('patient_name', '')

        # Create HTML Content
        html_message = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <meta name="viewport" content="width=device-width, initial-scale=1.0">
            <style>
                body {{
                    font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
                    line-height: 1.6;
                    color: #334155;
                    margin: 0;
                    padding: 0;
                    background-color: #f1f5f9;
                }}
                .email-container {{
                    max-width: 600px;
                    margin: 20px auto;
                    background-color: #ffffff;
                    border-radius: 12px;
                    overflow: hidden;
                    box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.1), 0 2px 4px -1px rgba(0, 0, 0, 0.06);
                }}
                .header {{
                    background: linear-gradient(135deg, #4f46e5 0%, #6366f1 100%);
                    padding: 30px 20px;
                    text-align: center;
                }}
                .header h1 {{
                    color: white;
                    margin: 0;
                    font-size: 24px;
                    font-weight: 700;
                    letter-spacing: 0.5px;
                }}
                .content {{
                    padding: 40px 30px;
                }}
                .greeting {{
                    font-size: 18px;
                    font-weight: 600;
                    color: #1e293b;
                    margin-bottom: 20px;
                }}
                .message-body {{
                    font-size: 16px;
                    color: #475569;
                    margin-bottom: 30px;
                }}
                .cta-box {{
                    background-color: #f8fafc;
                    border-left: 4px solid #4f46e5;
                    padding: 20px;
                    margin: 20px 0;
                    border-radius: 4px;
                }}
                .footer {{
                    background-color: #f8fafc;
                    padding: 30px;
                    text-align: center;
                    border-top: 1px solid #e2e8f0;
                }}
                .footer-text {{
                    font-size: 12px;
                    color: #94a3b8;
                    margin: 5px 0;
                }}
                .contact-info {{
                    margin-top: 15px;
                    font-size: 13px;
                    color: #64748b;
                    font-weight: 500;
                }}
                a {{
                    color: #4f46e5;
                    text-decoration: none;
                }}
            </style>
        </head>
        <body>
            <div class="email-container">
                <div class="header">
                    <h1>Shanmuga Hospital Pvt Ltd</h1>
                </div>
                <div class="content">
                    <div class="greeting">Hello,</div>
                    <div class="message-body">
                        {message.replace(chr(10), '<br>')}
                    </div>
                </div>
                <div class="footer">
                    <div class="contact-info">
                        Shanmuga Hospital<br>
                        24, Saradha College Road, Salem-636007, Tamil Nadu
                    </div>
                    <div class="contact-info" style="margin-top: 10px;">
                        <a href="tel:6369131631">6369131631</a> | <a href="tel:04272706666">0427 270 6666</a><br>
                        <a href="mailto:info@shanmugahospital.com">info@shanmugahospital.com</a>
                    </div>
                    <div class="contact-info" style="margin-top: 10px;">
                         <a href="https://shanmugahospital.com/">www.shanmugahospital.com</a>
                    </div>
                    <div class="footer-text" style="margin-top: 20px;">
                        &copy; {datetime.datetime.now().year} Shanmuga Hospital Pvt Ltd. All rights reserved.
                    </div>
                </div>
            </div>
        </body>
        </html>
        """

        if not recipient_list:
            return JsonResponse({'status': 'error', 'message': 'At least one recipient is required to send the email.'}, status=400)
            
        files = request.FILES.getlist('attachments')
        template_name = request.POST.get('template_name', '')
        connection = None

        if template_name in ["internship_certificate", "intern_pending_payment"]:
            hr_email = getattr(settings, 'HMS_HR_EMAIL', None) or os.getenv('HMS_HR_EMAIL', 'najmasmrft@gmail.com')
            hr_password = getattr(settings, 'HMS_HR_EMAIL_PASSWORD', None) or os.getenv('HMS_HR_EMAIL_PASSWORD', 'zpid kdqk tekw ixjk')
            from django.core.mail import get_connection
            connection = get_connection(
                backend=getattr(settings, 'EMAIL_BACKEND', 'django.core.mail.backends.smtp.EmailBackend'),
                host=os.getenv('EMAIL_HOST', getattr(settings, 'EMAIL_HOST', 'smtp.gmail.com')),
                port=int(os.getenv('EMAIL_PORT', getattr(settings, 'EMAIL_PORT', 587))),
                username=hr_email,
                password=hr_password,
                use_tls=os.getenv('EMAIL_USE_TLS', str(getattr(settings, 'EMAIL_USE_TLS', True))).lower() in ('true', '1', 'yes'),
            )
            from_email = hr_email

        email = EmailMessage(
            subject=subject,
            body=html_message,
            from_email=from_email,
            to=recipient_list,
            connection=connection,
        )
        email.content_subtype = "html"
        for file in files:
            email.attach(file.name, file.read(), file.content_type)
        email.send()
        
        # Log success
        CommunicationLog.objects.create(
            patient_id=patient_id,
            patient_name=patient_name,
            type="Email",
            sender=from_email,
            recipient=", ".join(recipient_list),
            status="Success",
            details="Email sent successfully",
            template_name=request.POST.get('template_name', ''),
            created_by=request.data.get('auth-user-id') or request.POST.get('auth-user-id') or request.GET.get('auth-user-id') or 'system',
            branch_code=request.data.get('auth-branch-code') or request.POST.get('auth-branch-code') or request.GET.get('auth-branch-code') or 'system',
            hospital_code=request.data.get('auth-hospital-code') or request.POST.get('auth-hospital-code') or request.GET.get('auth-hospital-code') or 'system'
        )
        
        return JsonResponse({'status': 'success', 'message': 'Email sent successfully!'})
    except Exception as e:
        # Log failure
        recipient_str = ", ".join(recipient_list) if isinstance(recipient_list, list) else str(recipient_list)
        CommunicationLog.objects.create(
            patient_id=request.POST.get('patient_id', ''),
            patient_name=request.POST.get('patient_name', ''),
            type="Email",
            sender=from_email if 'from_email' in locals() else getattr(settings, 'DEFAULT_FROM_EMAIL', ''),
            recipient=recipient_str,
            status="Failed",
            details=str(e),
            template_name=request.POST.get('template_name', ''),
            created_by=request.data.get('auth-user-id') or request.POST.get('auth-user-id') or request.GET.get('auth-user-id') or 'system',
            branch_code=request.data.get('auth-branch-code') or request.POST.get('auth-branch-code') or request.GET.get('auth-branch-code') or 'system',
            hospital_code=request.data.get('auth-hospital-code') or request.POST.get('auth-hospital-code') or request.GET.get('auth-hospital-code') or 'system'
        )
        return JsonResponse({'status': 'error', 'message': str(e)}, status=500)


IST_TZ = datetime.timezone(datetime.timedelta(hours=5, minutes=30))


def _to_ist_datetime(val):
    """Convert a datetime to IST (+05:30), treating naive values as UTC."""
    if not val:
        return None
    if isinstance(val, datetime.datetime):
        dt = val
    elif isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            dt = datetime.datetime.fromisoformat(s)
        except Exception:
            return None
    else:
        return None

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(IST_TZ)


def _make_ist_aware(dt):
    """Attach the configured Django timezone (Asia/Kolkata) to a naive datetime."""
    if timezone.is_naive(dt):
        return timezone.make_aware(dt, timezone.get_current_timezone())
    return dt


@api_view(['GET', 'POST'])
@csrf_exempt
def get_communication_logs(request):
    try:
        if request.method == 'POST':
            from_date_str = request.data.get('from_date')
            to_date_str = request.data.get('to_date')
            date_str = request.data.get('date')
            comm_type = request.data.get('type')
            comm_status = request.data.get('status')
            template_filter = request.data.get('template_name')
        else:
            from_date_str = request.GET.get('from_date')
            to_date_str = request.GET.get('to_date')
            date_str = request.GET.get('date')
            comm_type = request.GET.get('type')
            comm_status = request.GET.get('status')
            template_filter = request.GET.get('template_name')

        if date_str and not from_date_str and not to_date_str:
            from_date_str = date_str
            to_date_str = date_str

        filter_kwargs = {}
        if from_date_str:
            d = parse_date(str(from_date_str).strip()[:10])
            if d:
                filter_kwargs['created_date__gte'] = _make_ist_aware(
                    datetime.datetime.combine(d, datetime.time.min)
                )
        if to_date_str:
            d = parse_date(str(to_date_str).strip()[:10])
            if d:
                filter_kwargs['created_date__lte'] = _make_ist_aware(
                    datetime.datetime.combine(d, datetime.time.max)
                )

        logs = CommunicationLog.objects.filter(**filter_kwargs).order_by('-created_date')

        comm_type_l = str(comm_type).strip().lower() if comm_type else ''
        comm_status_l = str(comm_status).strip().lower() if comm_status else ''
        template_filter_s = str(template_filter).strip() if template_filter else ''

        data = []
        template_map = {}
        summary = {
            "total": 0,
            "email_total": 0,
            "email_success": 0,
            "email_failed": 0,
            "whatsapp_total": 0,
            "whatsapp_success": 0,
            "whatsapp_failed": 0,
            "success": 0,
            "failed": 0,
        }

        for log in logs:
            tpl = (getattr(log, 'template_name', None) or '').strip()
            tpl_key = tpl or 'Unspecified'
            log_type = (log.type or '').strip()
            log_status = (log.status or '').strip()
            type_lower = log_type.lower()
            status_lower = log_status.lower()

            if comm_type_l and comm_type_l != 'all' and type_lower != comm_type_l:
                continue
            if comm_status_l and comm_status_l != 'all' and status_lower != comm_status_l:
                continue
            if template_filter_s and template_filter_s.lower() != 'all' and tpl_key != template_filter_s:
                continue

            is_success = status_lower == 'success'
            is_failed = status_lower == 'failed'

            ist_dt = _to_ist_datetime(log.created_date)

            data.append({
                "id": log.id,
                "date": ist_dt.isoformat() if ist_dt else log.created_date,
                "patientId": log.patient_id or '',
                "patientName": log.patient_name or '',
                "template_name": tpl,
                "templateName": tpl,
                "type": log_type,
                "sender": getattr(log, 'sender', '') or '',
                "recipient": log.recipient or '',
                "status": log_status,
                "details": log.details or '',
                "created_by": getattr(log, 'created_by', '') or '',
            })

            if tpl_key not in template_map:
                template_map[tpl_key] = {
                    "template_name": tpl_key,
                    "total": 0,
                    "email": {"total": 0, "success": 0, "failed": 0},
                    "whatsapp": {"total": 0, "success": 0, "failed": 0},
                    "success": 0,
                    "failed": 0,
                }

            entry = template_map[tpl_key]
            entry["total"] += 1
            summary["total"] += 1

            if is_success:
                entry["success"] += 1
                summary["success"] += 1
            elif is_failed:
                entry["failed"] += 1
                summary["failed"] += 1

            if type_lower == 'email':
                entry["email"]["total"] += 1
                summary["email_total"] += 1
                if is_success:
                    entry["email"]["success"] += 1
                    summary["email_success"] += 1
                elif is_failed:
                    entry["email"]["failed"] += 1
                    summary["email_failed"] += 1
            elif type_lower == 'whatsapp':
                entry["whatsapp"]["total"] += 1
                summary["whatsapp_total"] += 1
                if is_success:
                    entry["whatsapp"]["success"] += 1
                    summary["whatsapp_success"] += 1
                elif is_failed:
                    entry["whatsapp"]["failed"] += 1
                    summary["whatsapp_failed"] += 1

        template_counts = sorted(
            template_map.values(),
            key=lambda x: (-x["total"], x["template_name"].lower())
        )

        return JsonResponse({
            "success": True,
            "data": data,
            "template_counts": template_counts,
            "summary": summary,
        })
    except Exception as e:
        return JsonResponse({"success": False, "error": str(e)}, status=500)
