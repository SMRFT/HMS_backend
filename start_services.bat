@echo off
echo Starting HMS Services...

echo Starting Django Server on port 2609 (email/reminder workers run via apps.py)...
start "Django Server" cmd /k "venv\Scripts\python manage.py runserver 0.0.0.0:2609"

REM Disabled because hospital/apps.py auto-triggers these:
REM start "Automation Worker" cmd /k "venv\Scripts\python manage.py send_pending_payments_report --daemon"
REM start "Doctor Fee Cut Emails" cmd /k "venv\Scripts\python manage.py send_doctor_fee_cut_monthly_emails --daemon"
REM start "Vaccination Reminders Worker" cmd /k "venv\Scripts\python manage.py send_vaccination_reminders --daemon"
REM start "MHC Reminders Worker" cmd /k "venv\Scripts\python manage.py send_mhc_reminders --daemon"

echo Send licence expiry emails (Daemon)...
start "Licence Expiry Emails" cmd /k "venv\Scripts\python manage.py send_licence_expiry_emails --daemon --run-hour 10"

echo Starting Discharge Visit Reminders Worker (Daemon)...
start "Discharge Visit Reminders Worker" cmd /k "venv\Scripts\python manage.py send_discharge_visit_reminders --daemon"

echo Services started. You can close this window.
pause

