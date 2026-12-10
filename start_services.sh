#!/bin/bash

# This script is for Linux servers

cleanup() {
    echo "Stopping services..."
    kill $(jobs -p) 2>/dev/null
    exit
}

trap cleanup SIGINT SIGTERM

echo "Starting Django Server on port 2609 (email/reminder workers run via apps.py)..."
# Using nohup to keep it running in the background
export SECURITY_DISABLED=false
nohup python3 manage.py runserver 0.0.0.0:2609 > server.log 2>&1 &

echo "Starting remaining daemon workers not handled by apps.py..."
# Disabled because apps.py auto-triggers these:
# python3 manage.py send_pending_payments_report --daemon > worker.log 2>&1 &
# python3 manage.py send_doctor_fee_cut_monthly_emails --daemon > doctor_fee_cut_worker.log 2>&1 &
# python3 manage.py send_vaccination_reminders --daemon > vaccination_reminders_worker.log 2>&1 &
# python3 manage.py send_mhc_reminders --daemon > mhc_reminders_worker.log 2>&1 &

python3 manage.py send_licence_expiry_emails --daemon --interval 86400 > licence_worker.log 2>&1 &

python3 manage.py send_discharge_visit_reminders --daemon > discharge_visit_reminders_worker.log 2>&1 &

echo "Services started in background. Logs: server.log, licence_worker.log, discharge_visit_reminders_worker.log"
wait

