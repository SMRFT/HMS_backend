import os
import threading
import time
from django.apps import AppConfig


class HospitalConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'hospital'

    def ready(self):
        # Run background thread in main worker process (guard against double execution in runserver reload)
        if os.environ.get('RUN_MAIN') == 'true' or not os.environ.get('DJANGO_SETTINGS_MODULE'):
            def _estimate_cleaner_worker():
                time.sleep(10)  # Wait for Django server startup
                while True:
                    try:
                        from hospital.Views.pharmacy import process_expired_estimate_bills
                        process_expired_estimate_bills()
                    except Exception as err:
                        pass
                    time.sleep(300)  # Check every 5 minutes

            t = threading.Thread(target=_estimate_cleaner_worker, daemon=True, name="EstimateAutoDeleteWorker")
            t.start()

            def _cashcounter_rollover_worker():
                time.sleep(15)  # Wait for Django server startup
                while True:
                    try:
                        from hospital.Views.AccountsReport.cashcounter_rollover_service import trigger_rollover_check
                        trigger_rollover_check()
                    except Exception:
                        pass
                    time.sleep(25)  # Check every 25 seconds for exact 23:59 / 00:00 IST

            t_rollover = threading.Thread(target=_cashcounter_rollover_worker, daemon=True, name="CashCounterAutoRolloverWorker")
            t_rollover.start()

            def _run_ist_worker(initial_delay, should_run, run_fn, sleep_on_run, sleep_idle):
                import pytz
                from datetime import datetime

                time.sleep(initial_delay)
                ist = pytz.timezone("Asia/Kolkata")
                last_run_date = None
                while True:
                    now_ist = datetime.now(ist)
                    today = now_ist.date()
                    if should_run(now_ist, last_run_date, today):
                        try:
                            run_fn()
                        except Exception:
                            pass
                        last_run_date = today
                        time.sleep(sleep_on_run)
                    else:
                        time.sleep(sleep_idle)

            def _run_pending_payments():
                from hospital.management.commands.send_pending_payments_report import Command
                Command().send_report(force=False)

            # def _run_doctor_fee_cut():
            #     from hospital.management.commands.send_doctor_fee_cut_monthly_emails import Command
            #     Command().send_report(force=False)

            def _run_vaccination_reminders():
                from hospital.Views.vaccination import process_pending_vaccination_reminders
                process_pending_vaccination_reminders(force=False)

            def _run_mhc_reminders():
                from hospital.Views.mhc import process_pending_mhc_reminders
                process_pending_mhc_reminders(force=False)

            workers = [
                (
                    "PendingPaymentsReportWorker",
                    15,
                    lambda now, last, today: now.hour == 10 and last != today,
                    _run_pending_payments,
                    3600,
                    60,
                ),
                # (
                #     "DoctorFeeCutMonthlyEmailWorker",
                #     20,
                #     lambda now, last, today: now.day == 1 and now.hour == 8 and last != today,
                #     _run_doctor_fee_cut,
                #     3600,
                #     300,
                # ),
                (
                    "VaccinationRemindersWorker",
                    25,
                    lambda now, last, today: now.hour >= 10 and last != today,
                    _run_vaccination_reminders,
                    60,
                    60,
                ),
                (
                    "MhcRemindersWorker",
                    30,
                    lambda now, last, today: now.hour >= 10 and last != today,
                    _run_mhc_reminders,
                    60,
                    60,
                ),
            ]

            for name, delay, should_run, fn, sleep_on_run, sleep_idle in workers:
                threading.Thread(
                    target=_run_ist_worker,
                    args=(delay, should_run, fn, sleep_on_run, sleep_idle),
                    daemon=True,
                    name=name,
                ).start()
