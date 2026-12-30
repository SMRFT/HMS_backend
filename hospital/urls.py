from django.urls import path, re_path, include
from . import views
from .Views import (
    admission,
    departmentBilling,
    discharge,
    gatepass,
    doctormaster,
    ICD11,
    inventory,
    medicine_requisition,
    stocktransfer,
    expirymedicine,
    chandra_ocr,
    package_crud,
    pharmacy,
    cashcounter,
    radiology,
    mhc,
    jrdReport,
    room,
    pharmacynotification,
    NursingStation,
    dashboard,
    advanced_dashboard,
    doctor_dashboard,
    department_dashboard,
    insurance_provider,
    summary,
    investigation_price,
    billType,
    velavan,
    otMaster,
    anesthesia,
    surgeryschedule,
    customer_type,
    doctor_reports,
    DietOrder,
    purchasereturn,
    purchase_order,
    Purchase_Requisition,
    front_office_reports,
    registration_updates,
    op_emr,
    laundry,
    physicalstockentry,
    salesreturn,
    medicine_package,
    companysecretary,
    communication,
    hr,
    labinventory,
    DoctorFeeCuts,
    MHC,
    vaccination,
    patient_inquiry,
    mrd,
    OPEMR,
    IPEMR,
    Shanmuga360,
    insurance_packages,
    Tanuh,
    employee_master,
    report_config_views,
    tumourboard,
    ward_geo_verification,
    outlet_stock_report,
    patient_master,
    consolidated_bill_analysis,
)
from .Views.abdm import abdm_integration, abdm_m1, abdm_m2_hip, abdm_m3_hiu, abdm_m4_hpr_hfr, abdm_audit, abdm_extras
from .Views.chairman_dashboard import (
    common as chairman_common,
    home_snapshot as chairman_home,
    revenue_billing as chairman_rev,
    beds_patient_flow as chairman_beds,
    specialty_services as chairman_spec,
    insurance_receivables as chairman_ins,
    doctors_referrals as chairman_doc,
    costs_inventory_nabh as chairman_fin,
    marketing_investor_projects as chairman_growth,
)
from .auth import permissions_map
from .Views.AccountsReport import (
    shift_basis_report,
    cash_counter_manager,
    bill_wise_report,
    accounting_reports,
    purchase_gst_report,
    op_pharmacy_sales_report,
    cashcounter_rollover_service,
    unified_accounts_report,
)
from .Views.Stores import stores, cathlab_intent
from .Views.Assets import assets
from .Views.Insurance import insurance
from .Views.Reports import roomoccupencyreport, marketing_reports, salesreturnreport, insurance_credit_report, drug_purchase_reports, admission_vs_discharge_report, insurance_dedicated_apis
from .Views.INPatientcare import ip_patient_analysis
from .Views.Complaints import complaints
from .Views.QRScan import qrscan


handler404 = 'hospital.views.custom_page_not_found'

urlpatterns = [
    # Crash Cart URLs
    path('crash-cart/items/', NursingStation.get_crash_cart_items, name='get_crash_cart_items'),
    path('crash-cart/daily-check/', NursingStation.save_crash_cart_daily_check, name='save_crash_cart_daily_check'),
    path('crash-cart/monthly-report/', NursingStation.get_crash_cart_monthly_report, name='get_crash_cart_monthly_report'),

    # Admission URLs
    path('autoipNumber/', admission.get_next_ip_number, name='get_next_ip_number'), 
    path('admission/', admission.admission_view, name='admission'),
    path('admission/<str:uhid>/', admission.admission_detail, name='admission_detail'), 
    path('search-rooms/', admission.search_rooms, name='search-rooms'), 
    path('admission/<path:ipNumber>/', admission.admission_detail, name='admission_detail'),
    path('admission-list/', admission.admission_view, name='admission'),
    path('admission-detail/<str:uhid>/', admission.admission_detail, name='admission_detail'), 
    path('admission-room-search/', admission.search_rooms, name='search-rooms'), 
    path('admission-detail/<path:ipNumber>/', admission.admission_detail, name='admission_detail'),
    path('admission-advance/', admission.admission_advance, name='admission_advance_list'),
    path('admission-advance/<path:ipNumber>/', admission.admission_advance, name='admission_advance_detail'),
    path('ip-advance-refunds/', admission.ip_advance_refunds_list, name='ip_advance_refunds_list'),
    path('admission-mlc-doc/<path:filename>/', admission.get_mlc_doc, name='admission_mlc_doc'),
    path('admission-mlc-doc/<path:filename>', admission.get_mlc_doc, name='admission_mlc_doc_noslash'),
    path('today-registered-patients/', admission.today_registered_patients, name='today_registered_patients'),
    path('admission-requests/', admission.today_registered_patients, name='admission_requests'),
    path('admitted-patients/', admission.admitted_patients, name='admitted_patients'),

    
    # Inventory URLs
    # Vendor URLs
    path("vendors/", inventory.vendor_view, name="vendor-list"),
    path("vendors/<str:pk>/", inventory.vendor_view, name="vendor-detail"),
    path("general-store-vendors/", stores.general_store_vendor_list_create, name="general-store-vendor-list-create"),
    path("general-store-vendors/<str:pk>/", stores.general_store_vendor_detail, name="general-store-vendor-detail"),

    # Stock URLs (Supporting both dash and underscore formatting if referenced across platforms)
    path("pharmacy-items/", inventory.pharmacy_item_view, name="pharmacy-item-list"),
    path("pharmacy-items/<int:pk>/", inventory.pharmacy_item_view, name="pharmacy-item-detail"),
    path("pharmacy_items/", inventory.pharmacy_item_view, name="pharmacy-item-list-alt"),
    path("pharmacy_items/<int:pk>/", inventory.pharmacy_item_view, name="pharmacy-item-detail-alt"),
    path("get_pharmacy_item_tracking/", inventory.get_pharmacy_item_tracking, name="get_pharmacy_item_tracking"),
    path("pharmacy_item_purchase_history/", inventory.pharmacy_item_purchase_history, name="pharmacy_item_purchase_history"),
    path("outlet_stock_list/", inventory.outlet_stock_list, name="outlet_stock_list"),

    path("pharmacy-category/", inventory.pharmacycategory_view, name="pharmacy-category-list"),
    path("pharmacy-category/<int:pk>/", inventory.pharmacycategory_view, name="pharmacy-category-detail"),

    # Chemical Composition URLs
    path("chemical-composition/", inventory.chemical_composition_view, name="chemical-composition-list"),
    path("chemical-composition/<int:pk>/", inventory.chemical_composition_view, name="chemical-composition-detail"),

    # Pharmacy Category URLs
    path('get_pharmacy_stock/', pharmacy.get_pharmacy_stock, name='get_pharmacy_stock'),
    path('save_pharmacy_bill/', pharmacy.save_pharmacy_bill, name='save_pharmacy_bill'),
    path('save_estimate_pharmacy_billing/', pharmacy.save_estimate_pharmacy_billing, name='save_estimate_pharmacy_billing'),
    path('get_ward_bill/', pharmacy.get_medicine_chart, name='get_ward_bill'),
    path('get_pharmacy_BillType/', pharmacy.get_pharmacy_BillType, name='get_pharmacy_BillType'),
    path('get_estimate_bills/', pharmacy.get_estimate_bills, name='get_estimate_bills'),
    path('cancel_estimate_bill/', pharmacy.cancel_estimate_bill, name='cancel_estimate_bill'),
    path('release_expired_estimates/', pharmacy.release_expired_estimates_api, name='release_expired_estimates'),
    path('dispatch_pending_items/', pharmacy.dispatch_pending_items, name='dispatch_pending_items'),
    path('get_last_billed_uhid/', pharmacy.get_last_billed_uhid, name='get_last_billed_uhid'),
    path('pharmacy_view_bills/', pharmacy.pharmacy_view_bills, name='pharmacy_view_bills'),
    path('collect_oppharmacy_payment/', pharmacy.collect_oppharmacy_payment, name='collect_oppharmacy_payment'),
    path('pharmacy_deletebill/', pharmacy.pharmacy_deletebill, name='pharmacy_deletebill'),
    path('pharmacy_medicinechart/', pharmacy.pharmacy_medicinechart, name='pharmacy_medicinechart'),
    path('get_doctor_prescriptions/', pharmacy.get_doctor_prescriptions, name='get_doctor_prescriptions'),
    path('admissionstatus/', pharmacy.admissionstatus, name='admissionstatus'),
    path('patient_details/', pharmacy.patient_details, name='patient_details'),
    path("substitute_medicine/",  pharmacy.substitute_medicine),
    path("finalize_bill/",   pharmacy.finalize_bill),
    path("get_medicine_chart/",    pharmacy.get_medicine_chart,    name="get_medicine_chart"),
    path("convert_ward_to_bill/",  pharmacy.convert_ward_to_bill,  name="convert_ward_to_bill"),
    path("get_employee_name/", pharmacy.get_employee_name_api, name='get_employee_name'),
    path("cashcounter_outlet/",   pharmacy.cashcounter_outlet),
    path('PharmacyBillanalysis/', pharmacy.PharmacyBillanalysis, name='PharmacyBillanalysis'),
    path('PharmacyItemPatientAnalysis/', pharmacy.PharmacyItemPatientAnalysis, name='PharmacyItemPatientAnalysis'),
    path('search_pharmacy_items/', pharmacy.search_pharmacy_items, name='search_pharmacy_items'),
    # path('pharmacy_billing_Cancel/', pharmacy.pharmacy_billing_Cancel, name='pharmacy_billing_Cancel'),


    
    # GRN URLs
    path('grn-receive/', inventory.grn_receive_view, name='grn_receive'),
    re_path(r'^_b_a_c_k_e_n_d/HMS/grn-receive/?$', inventory.grn_receive_view, name='grn_receive_prefix'),
    path('check-grn-invoice/', inventory.check_grn_invoice, name='check_grn_invoice'),
    path('grn/', inventory.grn_view, name='grn_list'),
    re_path(r'^grn/(?P<pk>.+)/$', inventory.grn_view, name='grn_detail'),
    path("pharmacy_stock_history/", inventory.pharmacy_stock_history, name="pharmacy_stock_history"),
    path("grn-ocr/", chandra_ocr.grn_ocr_scan, name="grn_ocr_scan"),

    # Stock Transfer URLs
    path('get_active_outlets/', stocktransfer.get_active_stock_outlets, name='get_active_stock_outlets'),
    path('get_stocktransfer_departments/', stocktransfer.get_stocktransfer_departments, name='get_stocktransfer_departments'),
    re_path(r'^_b_a_c_k_e_n_d/HMS/pharmacy-stock/?$', stocktransfer.pharmacy_stock_view, name='pharmacy-stock'),
    re_path(r'^_b_a_c_k_e_n_d/HMS/pharmacy-stock/(?P<pk>\d+)/?$', stocktransfer.pharmacy_stock_view, name='pharmacy-stock-detail'),
    path('stock-transfer/', stocktransfer.stock_transfer_view, name='stock_transfer_list'),
    path("stock-transfer-action/", stocktransfer.stock_transfer_action_view, name="stock_transfer_action"),

    # Expiry Medicines URLs
    path('expiry-medicines/', expirymedicine.expiry_medicine_view, name='expiry_medicines_list'),
    re_path(r'^expiry-medicines/(?P<pk>[^/]+)/?$', expirymedicine.expiry_medicine_view, name='expiry_medicines_detail'),
    path("expiry-medicines-action/", expirymedicine.expiry_medicine_action_view, name="expiry_medicines_action"),

    path("purchase-return/", purchasereturn.purchase_return_view, name="purchase-return-list"),
    path("purchase-return/<str:pk>/", purchasereturn.purchase_return_view, name="purchase-return-detail"),
    path("grn-items/", purchasereturn.get_grn_items, name="grn-items"),

    path("medicine-requisition/", medicine_requisition.medicine_requisition_view, name="medicine_requisition_list"),
    path("medicine-requisition/<path:pk>/", medicine_requisition.medicine_requisition_view, name="medicine_requisition_detail"),
    path("medicine-requisition-action/", medicine_requisition.medicine_requisition_action_view, name="medicine_requisition_action"),

    path("purchase-order/", purchase_order.purchase_order_view, name="purchase_order_list"),
    path("purchase-order/<path:pk>/", purchase_order.purchase_order_view, name="purchase_order_detail"),
    path("purchase-order-action/", purchase_order.purchase_order_action_view, name="purchase_order_action"),
    path("purchase-order-email/", purchase_order.purchase_order_email_view, name="purchase_order_email"),

    # Purchase Requisition
    path("purchase-requisition/", Purchase_Requisition.purchase_requisition_view, name="purchase_requisition_list"),
    path("purchase-requisition/<str:pk>/", Purchase_Requisition.purchase_requisition_view, name="purchase_requisition_detail"),
    path("purchase-requisition-action/", Purchase_Requisition.purchase_requisition_action_view, name="purchase_requisition_action"),
    path("pharmacy-stock-batches/", physicalstockentry.pharmacy_stock_batches_view, name="pharmacy-stock-batches"),
 
    # Physical stock entry CRUD
    path("physical-stock-entry/", physicalstockentry.physical_stock_entry_view, name="physical-stock-entry-list"),
    path("physical-stock-entry/<int:pk>/", physicalstockentry.physical_stock_entry_view, name="physical-stock-entry-detail"),
 
    # Approval
    path("physical-stock-approval/", physicalstockentry.physical_stock_approval_view, name="physical-stock-approval-list"),
    path("physical-stock-approval/<int:pk>/", physicalstockentry.physical_stock_approval_view, name="physical-stock-approval-detail"),

    path('medicine-tracking/', inventory.medicine_tracking, name='medicine_tracking'),
    path('pharmacy/notifications/', pharmacynotification.pharmacy_notifications, name='pharmacy-notifications'),
    path('pharmacy_expiry_report/', pharmacy.pharmacy_expiry_report, name='pharmacy_expiry_report'),

    path('get_pharmacy_BillType/', pharmacy.get_pharmacy_BillType, name='get_pharmacy_BillType'),
    path('get_estimate_bills/', pharmacy.get_estimate_bills, name='get_estimate_bills'),
    path('cancel_estimate_bill/', pharmacy.cancel_estimate_bill, name='cancel_estimate_bill'),
    path('release_expired_estimates/', pharmacy.release_expired_estimates_api, name='release_expired_estimates'),
    path('dispatch_pending_items/', pharmacy.dispatch_pending_items, name='dispatch_pending_items'),
    path('get_last_billed_uhid/', pharmacy.get_last_billed_uhid, name='get_last_billed_uhid'),
    path('pharmacy_view_bills/', pharmacy.pharmacy_view_bills, name='pharmacy_view_bills'),
    path('shanmuga360_view_bills/', pharmacy.shanmuga360_view_bills, name='shanmuga360_view_bills'),
    
    path('collect_oppharmacy_payment/', pharmacy.collect_oppharmacy_payment, name='collect_oppharmacy_payment'),
    path('pharmacy_deletebill/', pharmacy.pharmacy_deletebill, name='pharmacy_deletebill'),
    path('pharmacy_medicinechart/', pharmacy.pharmacy_medicinechart, name='pharmacy_medicinechart'),
    path('admissionstatus/', pharmacy.admissionstatus, name='admissionstatus'),
    path('patient_details/', pharmacy.patient_details, name='patient_details'),
    path("substitute_medicine/", pharmacy.substitute_medicine),
    path("finalize_bill/", pharmacy.finalize_bill),
    path("get_medicine_chart/",   pharmacy.get_medicine_chart,   name="get_medicine_chart2"),
    path("convert_ward_to_bill/", pharmacy.convert_ward_to_bill, name="convert_ward_to_bill2"),
    path("cashcounter_outlet/", pharmacy.cashcounter_outlet),
    path('searchby_ip/', pharmacy.searchby_ip, name='searchby_ip'),

    # Central Cash Counter
    path('cash_counter_shiftdetails/', cashcounter.cash_counter_shiftdetails, name='cash_counter_shiftdetails'),
    path('admin_close_shift/', cashcounter.admin_close_shift, name='admin_close_shift'),
    path('admin_close_cashcounter_shift/', cashcounter.admin_close_shift, name='admin_close_cashcounter_shift'),
    path('cashcounter_auto_rollover/', cashcounter_rollover_service.cashcounter_auto_rollover_api, name='cashcounter_auto_rollover'),
    path('get_active_shift/', cashcounter.get_active_shift, name='get_active_shift'),
    path('get_shift_summary_report/', cashcounter.get_shift_summary_report, name='get_shift_summary_report'),
    path('get_active_account_heads/', cashcounter.get_active_account_heads, name='get_active_account_heads'),
    path('post_receipt_payments/', cashcounter.post_receipt_payments, name='post_receipt_payments'),
    path("get_receipt_payments/", cashcounter.get_receipt_payments),
    path("ipadvance_bills/", cashcounter.ipadvance_bills),
    path("get_mainblock_pendingbills/", cashcounter.get_mainblock_pendingbills),
    path("update_mainblock_pendingbills/", cashcounter.update_mainblock_pendingbills),
    path("get_registration_bills/", cashcounter.get_registration_bills),
    path('OPPharmacy_pending_bills/', cashcounter.OPPharmacy_pending_bills, name='OPPharmacy_pending_bills'),
    path('collectpayment_return_bills/', cashcounter.collectpayment_return_bills, name='collectpayment_return_bills'),
    path('get_card_payment_list/', cashcounter.get_card_payment_list, name='get_card_payment_list'),


    # Medicine Package Master
    path('medicine-packages/', medicine_package.get_medicine_packages, name='get_medicine_packages'),
    path('medicine-packages/create/', medicine_package.create_medicine_package, name='create_medicine_package'),
    path('medicine-packages/<str:pkg_id>/', medicine_package.get_medicine_package, name='get_medicine_package'),
    path('medicine-packages/update/<str:pkg_id>/', medicine_package.update_medicine_package, name='update_medicine_package'),
    path('medicine-packages/delete/<str:pkg_id>/', medicine_package.delete_medicine_package, name='delete_medicine_package'),
    path('pharmacy-items-pkg/', medicine_package.get_pharmacy_items, name='get_pharmacy_items_pkg'),

    # Room URLs
    path('block/', room.block_view, name='block_list_create'),
    path('block/<int:pk>/', room.block_view, name='block_update_delete'),
    path('room-category/', room.room_category_view, name='room_category_list_create'),
    path('room-category/<str:pk>/', room.room_category_view, name='room_category_update_delete'),
    path('nursingstation/', room.nursingstation_view, name='nursingstation_list_create'),
    path('nursingstation/<str:pk>/', room.nursingstation_view, name='nursingstationupdate_delete'),
    path('roomservice-description/', room.room_service_description_view, name='room_service_description_view_list_create'),
    path('roomservice-description/<str:pk>/', room.room_service_description_view, name='room_service_description_view_update_delete'),
    path('room-kititems/', room.room_kititems_view, name='room_kititems_list_create'),
    path('room-kititems/<str:pk>/', room.room_kititems_view, name='room_kititems_update_delete'),
    path('room/', room.room_view, name='room_list_create'),
    path('room/<str:pk>/', room.room_view, name='room_update_delete'),
    path("room-enquiry/", room.room_enquiry_view, name="room_enquiry"),
    path("update-room-cleaned/", room.update_room_cleaned_view, name="update_room_cleaned"),
    path("book-room/", room.book_room_view, name="book_room"),
    path('get_active_admission/', room.get_active_admission, name='get_active_admission'), 
    path("room-shifting/", room.room_shifting_view, name="room_shifting"),
    path("room-shifting/<path:ip_number>/update/", room.room_shifting_detail_view, name="room_shifting_detail"),
    path("room-cleaning-checklist/", room.room_cleaning_checklist_view, name="room_cleaning_checklist"),
    path("room-cleaning-checklist/<str:pk>/", room.room_cleaning_checklist_view, name="room_cleaning_checklist_detail"),

    # Discharge URLs
    path("search-discharge-patient/", discharge.search_discharge_patient, name="search-discharge-patient"),
    path("discharge-bill-medicines/", discharge.get_discharge_bill_medicines, name="discharge-bill-medicines"),
    path("discharge-billing/requests/", discharge.get_discharge_requests, name="discharge-requests"),
    path("gate-pass/", gatepass.gate_pass_view, name="gate_pass"),
    path("discharge-billing/signatories/", discharge.get_discharge_signatories, name="discharge-signatories"),
    path("discharge-billing/", discharge.discharge_billing_list_create, name="discharge-billing-list-create"),
    path("discharge-receipt/", discharge.discharge_receipt_view, name="discharge-receipt"),
    path("discharge-billing/<str:pk>/", discharge.discharge_billing_detail, name="discharge-billing-detail"),
    path("discharge-billing/<str:pk>/convert-to-bill/", discharge.convert_estimate_to_bill, name="discharge-billing-convert"),
    path("discharge-billing/<str:pk>/cancel/", discharge.cancel_discharge_billing, name="discharge-billing-cancel"),
    path("discharge-billing/<str:pk>/convert-to-insurance/", discharge.convert_bill_to_insurance, name="discharge-billing-convert-insurance"),
    path("discharge-billing/send-visit-reminders/", discharge.send_discharge_visit_reminders_api, name="discharge-billing-send-visit-reminders"),
    path("send-discharge-visit-reminder/", discharge.send_single_discharge_visit_reminder_api, name="send-single-discharge-visit-reminder"),
    path("patient-next-visit-logs/", discharge.patient_next_visit_logs_api, name="patient-next-visit-logs"),
    
    # Dialysis Discharge Summary url's
    path("create_dialysis_discharge_summary/", discharge.create_dialysis_discharge_summary, name="create_dialysis_discharge_summary"),
    path("Print_dialysis_dischargesummary/", discharge.Print_dialysis_dischargesummary, name="Print_dialysis_dischargesummary"),
    path('dialysis_patient_details/', discharge.dialysis_patient_details, name='dialysis_patient_details'),

    # Patient URLs
    path('patient-inquiry/', patient_inquiry.patient_inquiry_view, name='patient-inquiry'),
    path('patients/register/', views.patientCreateView, name='patient-register'),
    path('create/', views.patientCreateView, name='patient-list'),
    path('get-last-uhid/', views.get_last_uhid, name='get_last_uhid'),
    path('patient-registration-stats/', views.patient_registration_stats, name='patient_registration_stats'),
    path('patient-visit-list/', views.patient_visit_list, name='patient_visit_list'),
    path('patient-master-list/', patient_master.patient_master_list, name='patient_master_list'),
    path('patient-master-update/<path:uhid>/', patient_master.patient_master_update, name='patient_master_update'),
    path('patient-op-visits/<path:uhid>/', patient_master.patient_op_visits, name='patient_op_visits'),
    path('patient-bill-update/<path:bill_number>/', patient_master.patient_bill_update, name='patient_bill_update'),
    path('generate-qr-session/', views.generate_qr_session, name='generate_qr_session'),
    path('submit-qr-registration/', views.submit_qr_registration, name='submit_qr_registration'),
    path('check-qr-status/', views.check_qr_status, name='check_qr_status'),
    path('get-pending-qr-registrations/', views.get_pending_qr_registrations, name='get_pending_qr_registrations'),
    path('consume-qr-registration/', views.consume_qr_registration, name='consume_qr_registration'),
    path('add-reference-doctor/', views.save_reference_doctor, name='save_reference_doctor'),
    path('get-reference-doctors/', views.get_reference_doctors, name='get_reference_doctors'),

    # Customer Type URLs
    path('customer-types/', customer_type.customer_type_list, name='customer_type_list'),
    path('customer-types/<int:pk>/', customer_type.customer_type_detail, name='customer_type_detail'),

    # Radiology Reports
    path('investigations/', radiology.get_investigations, name='get_investigations'),
    path('scan-reports/', radiology.create_scan_report, name='create_scan_report'),  
    path('hard-bill-types/', radiology.get_hard_bill_types, name='get_hard_bill_types'),  
    re_path(r'^scan-reports/slot/(?P<investBillNo>.+)/(?P<item_id>.+)/$', radiology.update_slot_datetime, name='update_slot_datetime'),   
    re_path(r'^scan-reports/approve/(?P<investBillNo>.+)/(?P<item_id>.+)/$', radiology.approve_scan_report, name='approve_scan_report'),
    re_path(r'^scan-reports/delete/(?P<investBillNo>.+)/(?P<item_id>.+)/$', radiology.soft_delete_scan_report, name='soft_delete_scan_report'),
    re_path(r'^scan-reports/edit/(?P<investBillNo>.+)/(?P<item_id>.+)/$', radiology.edit_scan_report_impression, name='edit_scan_report_impression'),
    re_path(r'^scan-reports/checkin/(?P<investBillNo>.+)/(?P<item_id>.+)/$', radiology.patient_checkin, name='patient_checkin'),
    re_path(r'^scan-reports/scan-started/(?P<investBillNo>.+)/(?P<item_id>.+)/$', radiology.scan_started, name='scan_started'),
    re_path(r'^scan-reports/dispatch/(?P<investBillNo>.+)/(?P<item_id>.+)/$', radiology.dispatch_report, name='dispatch_report'),
    path('scan-reports/format/', radiology.get_radiology_format, name='get_radiology_format'),  
    path('employee-signature/', radiology.get_employee_signature_by_id, name='employee-signature'),  
    path('radiology/dicom-study/', radiology.get_dicom_study_url, name='get_dicom_study_url'),

    # MHC Reports (Master Health Check-up)
    path('mhc-investigations/', mhc.get_mhc_investigations, name='get_mhc_investigations'),
    path('mhc-reports/', mhc.create_mhc_report, name='create_mhc_report'),
    path('mhc-reports/format/', mhc.get_mhc_format, name='get_mhc_format'),
    re_path(r'^mhc-reports/edit/(?P<investBillNo>.+)/$', mhc.edit_mhc_report, name='edit_mhc_report'),
    re_path(r'^mhc-reports/approve/(?P<investBillNo>.+)/$', mhc.approve_mhc_report, name='approve_mhc_report'),
    re_path(r'^mhc-reports/delete/(?P<investBillNo>.+)/$', mhc.soft_delete_mhc_report, name='soft_delete_mhc_report'),
    re_path(r'^mhc-reports/checkin/(?P<investBillNo>.+)/$', mhc.mhc_patient_checkin, name='mhc_patient_checkin'),
    re_path(r'^mhc-reports/dispatch/(?P<investBillNo>.+)/$', mhc.mhc_dispatch_report, name='mhc_dispatch_report'),
    re_path(r'^mhc-reports/communication-status/(?P<investBillNo>.+)/$', mhc.update_mhc_communication_status, name='update_mhc_communication_status'),
    re_path(r'^mhc-reports/visiting-status/(?P<investBillNo>.+)/$', mhc.update_mhc_visiting_status, name='update_mhc_visiting_status'),
    path('send-mhc-reminders/', mhc.send_mhc_reminders_api, name='send_mhc_reminders_api'),
    path('preview-mhc-reminders/', mhc.preview_mhc_reminders_api, name='preview_mhc_reminders_api'),
    re_path(r'^mhc-reports/(?P<investBillNo>.+)/$', mhc.get_mhc_report_by_bill, name='get_mhc_report_by_bill'),
    
    # JRD Reports
    path('anc-register/', jrdReport.get_anc_register, name='get_anc_register'),
    path('jrd-reports/', jrdReport.list_jrd_reports, name='jrd_list'),
    path('jrd-reports/create/', jrdReport.create_jrd_report, name='jrd_create'),
    re_path(r'^jrd-reports/update/(?P<jrd_id>\d+)/$', jrdReport.update_jrd_report, name='update_jrd_report'),
    re_path(r'^jrd-reports/delete/(?P<jrd_id>\d+)/$', jrdReport.delete_jrd_report, name='delete_jrd_report'),

    # Tumour Board Certification
    path('tumour-board-templates/', tumourboard.get_tumour_board_templates, name='get_tumour_board_templates'),
    path('tumour-board-patients/search/', tumourboard.search_tumour_board_patients, name='search_tumour_board_patients'),
    path('tumour-board-patients/detail/', tumourboard.get_tumour_board_patient_detail, name='get_tumour_board_patient_detail'),
    path('tumour-board-patient-detail/', tumourboard.get_tumour_board_patient_detail, name='get_tumour_board_patient_detail_alias'),
    path('tumour-board-certificates/', tumourboard.list_tumour_board_certificates, name='list_tumour_board_certificates'),
    path('tumour-board-certificates/save/', tumourboard.save_tumour_board_certificate, name='save_tumour_board_certificate'),
    path('tumour-board-certificates/edit/', tumourboard.save_tumour_board_certificate, name='edit_tumour_board_certificate'),
    re_path(r'^tumour-board-certificates/delete/(?P<cert_id>[\w%/-]+)/$', tumourboard.delete_tumour_board_certificate, name='delete_tumour_board_certificate'),
    re_path(r'^tumour-board-certificates/approve/(?P<cert_id>[\w%/-]+)/$', tumourboard.approve_tumour_board_certificate, name='approve_tumour_board_certificate'),
    
    # Summary
    path('summaries/', summary.get_summaries, name='get_summaries'),
    path('summary-type/', summary.summary_type, name='summary_type'),
    path('summary-type/create/', summary.summary_type, name='create_summary_type'),
    re_path(r'^summary-type/update/(?P<summary_no>[\w%/-]+)/$', summary.update_summary_type, name='update_summary_type'),
    re_path(r'^summary-type/delete/(?P<summary_no>[\w%/-]+)/$', summary.delete_summary_type, name='delete_summary_type'),
    path('summary-heading/', summary.summary_heading, name='summary_heading'),
    path('summary-heading/create/', summary.summary_heading, name='create_summary_heading'),
    re_path(r'^summary-heading/update/(?P<heading_no>[\w%/-]+)/$', summary.update_summary_heading, name='update_summary_heading'),
    re_path(r'^summary-heading/delete/(?P<heading_no>[\w%/-]+)/$', summary.delete_summary_heading, name='delete_summary_heading'),
    path('summary-clinical-notes/', summary.summary_clinical_notes, name='summary_clinical_notes'),
    path('ai-summarize-notes/', summary.ai_summarize_notes, name='ai_summarize_notes'),
    path('summaries/create/', summary.create_summary, name='create_summary'),   
    re_path(r'^check-summary-exists/(?P<ip_no>.+)/$', summary.check_summary_exists, name='check_summary_exists'),
    re_path(r'^preliminary-approve-summary/(?P<ip_no>.+)/$', summary.preliminary_approve_summary, name='preliminary_approve_summary'),
    re_path(r'^approve-summary/(?P<ip_no>.+)/$', summary.approve_summary, name='approve_summary'),
    re_path(r'^revert-approval-summary/(?P<ip_no>.+)/$', summary.revert_approval_summary, name='revert_approval_summary'),
    re_path(r'^delete-summary/(?P<ip_no>.+)/$', summary.delete_summary, name='delete_summary'),
    re_path(r'^revert-summary/(?P<ip_no>.+)/$', summary.revert_summary, name='revert_summary'),
    re_path(r'^get-editsummary/(?P<ip_no>.+)/$', summary.get_editsummary, name='get_editsummary'),
    re_path(r'^update-summary/(?P<ip_no>.+)/$', summary.update_summary_fields, name='update_summary_fields'),
    re_path(r'^patient-investigations/(?P<ip_no>[\w%/-]+)/$', summary.get_patient_investigations, name='get_patient_investigations'),
    re_path(r'^get-printsummary/(?P<ip_no>.+)/$', summary.get_printsummary, name='get_printsummary'),
    re_path(r'^patient-medicines/(?P<ip_no>.+)/$', summary.get_patient_medicines, name='get_patient_medicines'),
    re_path(r'^patient-discharge-medicines/(?P<ip_no>.+)/$', summary.get_patient_discharge_medicines, name='get_patient_discharge_medicines'),
    path('upload-pdf/', communication.upload_pdf_to_gridfs, name='upload_pdf_to_gridfs'),
    re_path(r'^get-file/(?P<file_id>.+)/$', communication.get_pdf_from_gridfs, name='get_pdf_from_gridfs'),
    path('send-whatsapp/', communication.send_whatsapp, name='send_whatsapp'),
    path('send-email/', communication.send_email, name='send_email'),
    path('communication-logs/', communication.get_communication_logs, name='get_communication_logs'),

    # ICD11
    path("icd11/search/", ICD11.icd11_search, name='icd11_search'),
    path("icd11/entity/<str:entity_id>/", ICD11.icd11_detail),

    # Investigation Billing
    re_path(r'^op-patient/(?P<uhid>[\w%/-]+)/$', departmentBilling.op_patient_detail_by_uhid, name='op-patient-detail-by-uhid'),
    re_path(r'^ip-patient/(?P<ipNumber>[\w%/-]+)/$', departmentBilling.ip_patient_detail_by_ipNumber, name='ip-patient-detail-by-ipNumber'),  
    path('invest-bill-types/', departmentBilling.get_invest_bill_types, name='get_invest_bill_types'),  
    path('bill-types/', departmentBilling.get_bill_types, name='get_bill_types'),     
    path('packages/', departmentBilling.get_packages, name='get_packages'),
    path('package-items/', departmentBilling.get_package_items, name='get_package_items'),
    path('investigation-items/', departmentBilling.get_investigation_items, name='get_investigation_items'),
    path('investBilling/', departmentBilling.invest_billing_create, name='invest-billing-create'),
    path('investBillingGet/', departmentBilling.billing_report_view, name='billing_report_view'),
    path('estimateBilling/', departmentBilling.estimate_billing_create, name='estimate_billing_create'),
    path('get-estimate-billings/', departmentBilling.estimate_billing_list, name='estimate-billing-list'),
    path('delete-bill/', departmentBilling.delete_bill_view, name='delete_bill_view'),
    path('invest-refund/', departmentBilling.invest_refund_create, name='invest_refund_create'),

    # Doctor Master & Dashboards
    path('doctor-dashboard/stats/', doctor_dashboard.doctor_dashboard_stats, name='doctor_dashboard_stats'),
    path('department-dashboard/stats/', department_dashboard.department_dashboard_stats, name='department_dashboard_stats'),
    path('doctor_list_diagnostics/', doctormaster.doctor_list_from_diagnostics, name='doctor_list_diagnostics'), 
    path('doctor_schedule/', doctormaster.doctor_schedule_list, name='doctor_schedule_list'),
    path('doctor_schedule/<str:employee_id>/', doctormaster.doctor_schedule_detail, name='doctor_schedule_detail'),
    path('doctor_schedule_upsert/<str:employee_id>/', doctormaster.doctor_schedule_upsert, name='doctor_schedule_upsert'),

    # Nursing Station / Ward Requests
    path("wardrequest/", NursingStation.get_admission_list, name="wardrequest"),
    path("update_admission_status/", NursingStation.update_admission_status, name="update_admission_status"),
    path("check-patient-billing-clearance/", NursingStation.check_patient_billing_clearance, name="check-patient-billing-clearance"),
    path("location-mapping/", NursingStation.get_location_mapping, name="location-mapping"),
    path("get_wards_list/", NursingStation.get_wards_list, name="get_wards_list"),
    path("hospital_nursingstation/", NursingStation.get_wards_list, name="hospital_nursingstation_list"),
    path("hospital-nursingstations/", NursingStation.get_wards_list, name="hospital_nursingstations_list"),
    path("uhidadmissionstatus/", NursingStation.uhidadmissionstatus, name="uhidadmissionstatus"),
    path("get_LabBillType_list/", NursingStation.get_LabBillType_list, name="get_LabBillType_list"),
    path("get_lab_ward_requests/", NursingStation.get_lab_ward_requests, name="get_lab_ward_requests"),
    path("save_lab_ward_request/", NursingStation.save_lab_ward_request, name="save_lab_ward_request"),
    path("cancel_lab_ward_request/", NursingStation.cancel_lab_ward_request, name="cancel_lab_ward_request"),
    path("remove_individual_test/", NursingStation.remove_individual_test_from_lab_ward_request, name="remove_individual_test"),
    path("cancel_individual_ward_request_item/", NursingStation.cancel_individual_ward_request_item, name="cancel_individual_ward_request_item"),
    path("update_ward_request_item_status/", NursingStation.update_ward_request_item_status, name="update_ward_request_item_status"),
    path("get_medicine_ward_requests/", NursingStation.get_medicine_ward_requests, name="get_medicine_ward_requests"),
    path("save_medicine_ward_request/", NursingStation.save_medicine_ward_request, name="save_medicine_ward_request"),
    path("return_medicine_ward_request/", NursingStation.return_medicine_ward_request, name="return_medicine_ward_request"),
    path("get_pending_ward_returns/", NursingStation.get_pending_ward_returns, name="get_pending_ward_returns"),
    path("approve_ward_return/", NursingStation.approve_ward_return, name="approve_ward_return"),
    path("get_ward_return_details/", NursingStation.get_ward_return_details, name="get_ward_return_details"),
    path("update_medicine_ward_request/", NursingStation.update_medicine_ward_request, name="update_medicine_ward_request"),
    path("update_ward_request_dispatch/", NursingStation.update_ward_request_dispatch, name="update_ward_request_dispatch"),
    path("delete_ward_request_item/", NursingStation.delete_ward_request_item, name="delete_ward_request_item"),
    path("transfer_ward_request_items/", NursingStation.transfer_ward_request_items, name="transfer_ward_request_items"),
    path("cancel_medicine_ward_request/", NursingStation.cancel_medicine_ward_request, name="cancel_medicine_ward_request"),
    path("remove_individual_medicine/", NursingStation.remove_individual_medicine_from_ward_request, name="remove_individual_medicine"),
    path("get_radiology_ward_requests/", NursingStation.get_radiology_ward_requests, name="get_radiology_ward_requests"),
    path("save_radiology_ward_request/", NursingStation.save_radiology_ward_request, name="save_radiology_ward_request"),
    path("cancel_radiology_ward_request/", NursingStation.cancel_radiology_ward_request, name="cancel_radiology_ward_request"),
    path("remove_individual_radiology/", NursingStation.remove_individual_test_from_radiology_ward_request, name="remove_individual_radiology"),
    path("dosage_master/", NursingStation.dosage_master_view, name="dosage_master"),
    path("ward-bill-types/", NursingStation.get_ward_bill_types, name="get_ward_bill_types"),
    path("get_nursing_station_pharmacy_stock/", NursingStation.get_nursing_station_pharmacy_stock, name="get_nursing_station_pharmacy_stock"),
    path("nursing_station_pharmacy_stock/", NursingStation.get_nursing_station_pharmacy_stock, name="nursing_station_pharmacy_stock"),
    path("get_nursing_pharmacy_stock/", NursingStation.get_nursing_station_pharmacy_stock, name="get_nursing_pharmacy_stock"),
    
    # Package Master
    path('investigation-prices/', package_crud.get_bill_types, name='get_bill_types'),
    path('lab-items/', package_crud.get_lab_items, name='get_lab_items'),
    path('outlets/', package_crud.get_outlets, name='get_outlets'),
    path('packages_crud/', package_crud.get_packages, name='get_packages'),
    path('packages/create/', package_crud.create_package, name='create_package'),
    path('packages/<int:package_no>/', package_crud.get_package, name='get_package'),
    path('packages/update/<int:package_no>/', package_crud.update_package, name='update_package'),
    path('packages/delete/<int:package_no>/', package_crud.delete_package, name='delete_package'),

    # Insurance Packages Master & Items API
    path('insurance-packages/schemes/', insurance_packages.get_insurance_package_schemes, name='get_insurance_package_schemes'),
    path('insurance-packages/items/', insurance_packages.insurance_package_items_list_create, name='insurance_package_items'),
    path('insurance-packages/items/<str:item_id>/', insurance_packages.insurance_package_item_detail, name='insurance_package_item_detail'),
    path('insurance-packages/items/<str:item_id>/toggle-active/', insurance_packages.toggle_insurance_package_item_active, name='insurance_package_toggle_active'),
    path('insurance-packages/', insurance_packages.insurance_packages_hub, name='insurance_packages_hub'),

    # Investigation Price Master
    path('investigation-prices_get/', investigation_price.get_investigation_prices, name='get_investigation_prices'),
    path('investigation-prices/create/', investigation_price.create_investigation_price, name='create_investigation_price'),
    path('investigation-prices/update/<str:bill_type_no>/', investigation_price.update_investigation_price, name='update_investigation_price'),
    path('investigation-prices/delete/<str:bill_type_no>/', investigation_price.delete_investigation_price, name='delete_investigation_price'),
    path('investigation-prices/update_item/<str:bill_type_no>/<int:item_id>/', investigation_price.update_investigation_item, name='update_investigation_item'),
    path('investigation-prices/delete_item/<str:bill_type_no>/<int:item_id>/', investigation_price.delete_investigation_item, name='delete_investigation_item'),

    # Bill Type Master
    path('bill-types_get/', billType.get_bill_types, name='get_bill_types'),
    path('bill-types/create/', billType.create_bill_type, name='create_bill_type'),
    path('bill-types/update/<int:bill_type_int>/', billType.update_bill_type, name='update_bill_type'),
    path('bill-types/delete/<int:bill_type_int>/', billType.delete_bill_type, name='delete_bill_type'),
    path('bill-types/bulk-ward-config/', billType.bulk_update_ward_billtype_config, name='bulk_update_ward_billtype_config'),
    path('investigation-price/patch-bill-type/', billType.patch_bill_type_prices, name='patch_bill_type_prices'),

    # Reports
    path('dept-budr/', departmentBilling.dept_budr_view, name='dept_budr_view'),
    path('dept-budr-approve/', departmentBilling.dept_budr_approve_view, name='dept_budr_approve_view'),
    path('request-bill-edit/', departmentBilling.request_bill_edit_view, name='request_bill_edit_view'),
    path('doctor-report/', doctor_reports.doctor_report_view, name='doctor_report_view'),
    path('front-office-reports/', front_office_reports.front_office_report_view, name='front_office_reports'),
    path('RoomOccupencyReport/', roomoccupencyreport.room_occupancy_report_view, name='room_occupancy_report'),
    path('PreDayRoomOccupancyReport/', roomoccupencyreport.previous_day_room_occupancy_view, name='pre_day_room_occupancy_report'),
    path('insurance-credit-report/', insurance_credit_report.insurance_credit_report_view, name='insurance_credit_report'),
    path('InsuranceReportsDashboard/', insurance_credit_report.insurance_credit_report_view, name='insurance_reports_dashboard'),
    path('insurance-reports-dashboard/', insurance_credit_report.insurance_credit_report_view, name='insurance_reports_dashboard_kebab'),
    path('insurance-reports/', insurance_credit_report.insurance_credit_report_view, name='insurance_reports'),

    # Dedicated Specialized Insurance Reports APIs
    path('report-patient-wise-pharmacy-ip-bill/', insurance_dedicated_apis.patient_wise_pharmacy_ip_bill_api, name='report_patient_wise_pharmacy_ip_bill'),
    path('report-patient-wise-pharmacy-ip-bill-old/', insurance_dedicated_apis.patient_wise_pharmacy_ip_bill_old_api, name='report_patient_wise_pharmacy_ip_bill_old'),
    path('report-lab-abstract/', insurance_dedicated_apis.lab_abstract_api, name='report_lab_abstract'),
    path('report-occupancy-company-wise/', insurance_dedicated_apis.occupancy_company_wise_api, name='report_occupancy_company_wise'),
    path('report-insurance-bills-status/', insurance_dedicated_apis.insurance_bills_status_api, name='report_insurance_bills_status'),
    path('report-insurance-branch-dues/', insurance_dedicated_apis.insurance_branch_dues_api, name='report_insurance_branch_dues'),
    path('report-companywise-registration/', insurance_dedicated_apis.companywise_registration_api, name='report_companywise_registration'),
    path('report-insurance-discharge-bill-all/', insurance_dedicated_apis.insurance_discharge_bill_all_api, name='report_insurance_discharge_bill_all'),
    path('report-insurance-discharge-bills-summary/', insurance_dedicated_apis.insurance_discharge_bills_summary_api, name='report_insurance_discharge_bills_summary'),
    path('report-prescription-details/', insurance_dedicated_apis.prescription_details_api, name='report_prescription_details'),
    path('report-medicine-abstract/', insurance_dedicated_apis.medicine_abstract_api, name='report_medicine_abstract'),
    path('report-medicine-abstract-old/', insurance_dedicated_apis.medicine_abstract_old_api, name='report_medicine_abstract_old'),
    path('get-ip-numbers-by-uhid/', insurance_dedicated_apis.get_ip_numbers_by_uhid_api, name='get_ip_numbers_by_uhid'),

    path('DrugPurchaseReportsDashboard/', drug_purchase_reports.drug_purchase_reports_dashboard_view, name='drug_purchase_reports_dashboard'),
    path('drug-purchase-reports-dashboard/', drug_purchase_reports.drug_purchase_reports_dashboard_view, name='drug_purchase_reports_dashboard_kebab'),
    path('drug-purchase-reports/', drug_purchase_reports.drug_purchase_reports_dashboard_view, name='drug_purchase_reports'),

    # Separate Drug Purchase Reports APIs (like Stores Reports)
    path('drug-supplier-grn-report/', drug_purchase_reports.drug_supplier_grn_report_view, name='drug_supplier_grn_report'),
    path('drug-date-grn-report/', drug_purchase_reports.drug_date_grn_report_view, name='drug_date_grn_report'),
    path('drug-purchase-analysis-report/', drug_purchase_reports.drug_purchase_analysis_report_view, name='drug_purchase_analysis_report'),
    path('drug-supplier-wise-report/', drug_purchase_reports.drug_supplier_wise_report_view, name='drug_supplier_wise_report'),
    path('drug-previous-day-stock-report/', drug_purchase_reports.drug_previous_day_stock_report_view, name='drug_previous_day_stock_report'),
    path('drug-short-expiry-report/', drug_purchase_reports.drug_short_expiry_report_view, name='drug_short_expiry_report'),
    path('drug-purchase-return-report/', drug_purchase_reports.drug_purchase_return_report_view, name='drug_purchase_return_report'),
    path('drug-non-moving-items-report/', drug_purchase_reports.drug_non_moving_items_report_view, name='drug_non_moving_items_report'),
    path('drug-reorder-level-report/', drug_purchase_reports.drug_reorder_level_report_view, name='drug_reorder_level_report'),
    path('drug-rack-classification-report/', drug_purchase_reports.drug_rack_classification_report_view, name='drug_rack_classification_report'),
    path('drug-grn-general-report/', drug_purchase_reports.drug_grn_general_report_view, name='drug_grn_general_report'),
    path('drug-abc-ved-report/', drug_purchase_reports.drug_abc_ved_report_view, name='drug_abc_ved_report'),
    path('drug-department-indent-report/', drug_purchase_reports.drug_department_indent_report_view, name='drug_department_indent_report'),
    path('drug-intent-approval-report/', drug_purchase_reports.drug_intent_approval_report_view, name='drug_intent_approval_report'),
    path('drug-opening-stock-report/', drug_purchase_reports.drug_opening_stock_report_view, name='drug_opening_stock_report'),
    path('drug-stock-and-sale-report/', drug_purchase_reports.drug_stock_and_sale_report_view, name='drug_stock_and_sale_report'),
    path('ip-patient-analysis/', ip_patient_analysis.ip_patient_analysis_view, name='ip_patient_analysis'),
    path('SalesReturnReport/', salesreturnreport.sales_return_report_view, name='sales_return_report'),
    path('admission-vs-discharge-report/', admission_vs_discharge_report.admission_vs_discharge_report_view, name='admission_vs_discharge_report'),
    path('AdmissionVsDischargeReport/', admission_vs_discharge_report.admission_vs_discharge_report_view, name='AdmissionVsDischargeReport'),
    path('marketing-area-zipcode-report/', marketing_reports.marketing_area_zipcode_report, name='marketing_area_zipcode_report'),

    # Velavan Items
    path('velavan_items/list/', velavan.list_items, name='list_items'),
    path('velavan_get_items/', velavan.velavan_get_items, name='velavan_get_items'),
    path('velavan_create_item/', velavan.velavan_create_item, name='velavan_create_item'),
    path('velavan_update_item/<str:item_id>/', velavan.velavan_update_item, name='velavan_update_item'),
    path('velavan_delete_item/<str:item_id>/', velavan.velavan_delete_item, name='velavan_delete_item'),

    # Velavan Categories
    path('velavan_categories/', velavan.velavan_categories_view, name='velavan_categories'),
    path('velavan_categories/<str:category_id>/', velavan.velavan_categories_view, name='velavan_category_detail'),
    
    # Velavan Vendor
    path('velavan_vendors/list/', velavan.list_vendors, name='list_vendors'),
    path('velavan_get_vendors/', velavan.velavan_get_vendors, name='velavan_get_vendors'),
    path('velavan_create_vendor/', velavan.velavan_create_vendor, name='velavan_create_vendor'),
    path("velavan_update_vendor/<str:vendor_id>/", velavan.velavan_update_vendor, name="velavan_update_vendor"),
    path("velavan_delete_vendor/<str:vendor_id>/", velavan.velavan_delete_vendor, name="velavan_delete_vendor"),

    # Velavan Invoice
    path('velavan/invoices/', velavan.create_velavan_in, name='create_velavan_in'),
    path('velavan/invoices/list/', velavan.list_velavan_invoices, name='list_velavan_invoices'),
    path('velavan/previous-purchases/', velavan.get_previous_purchases, name='previous_purchases'),
    path('velavan/invoices/update/<path:grn_number>/', velavan.update_velavan_invoice, name='update_velavan_invoice'),  
    path('velavan/invoices/approve/<path:grn_number>/', velavan.approve_velavan_invoice, name='approve_velavan_invoice'), 
    re_path(r'^vel-ip-patient/(?P<ipNumber>[\w%/-]+)/$', velavan.get_ip_patient, name='get_ip_patient'),  
    path('velavan/purchase-return/', velavan.create_velavan_purchase_return, name='create_velavan_purchase_return'),
    path('velavan/purchase-return/list/', velavan.list_velavan_purchase_returns, name='list_velavan_purchase_returns'),
    
    # Velavan Sales
    path('velavan/sales/', velavan.create_velavan_sale, name='create_velavan_sale'),
    path('velavan/sales/list/', velavan.list_velavan_sales, name='list_velavan_sales'),
    path('velavan/stock/list/', velavan.velavan_get_stock, name='velavan_get_stock'),
    path('velavan/stock/search/', velavan.velavan_search_stock, name='velavan_search_stock'),
    path('velavan/stock/by-grn/', velavan.velavan_stock_by_grn, name='velavan_stock_by_grn'),
    path('velavan/sales-return/', velavan.create_velavan_sales_return, name='create_velavan_sales_return'),
    path('velavan/sales-return/list/', velavan.list_velavan_sales_returns, name='list_velavan_sales_returns'),
     #Velavan Customers:
    path('velavan_customers/list/', velavan.velavan_get_customers, name='velavan_get_customers'),
    path('velavan_create_customer/', velavan.velavan_create_customer, name='velavan_create_customer'),
    path('velavan_update_customer/<str:customer_id>/', velavan.velavan_update_customer, name='velavan_update_customer'),
    path('velavan_delete_customer/<str:customer_id>/', velavan.velavan_delete_customer, name='velavan_delete_customer'),
    path('velavan/dashboard/stats/', velavan.get_velavan_dashboard_stats, name='get_velavan_dashboard_stats'),

    # Dashboard URLs
    path('dashboard/stats/', dashboard.dashboard_stats, name='dashboard_stats'),
    path('advanced-dashboard/stats/', advanced_dashboard.advanced_dashboard_stats, name='advanced_dashboard_stats'),
    # OP EMR URLs
    path('op-emr/queue/', op_emr.get_op_doctor_queue, name='get_op_doctor_queue'),
    path('op-emr/patient-history/', op_emr.get_patient_emr_history, name='get_patient_emr_history'),
    path('op-emr/save-consultation/', op_emr.save_op_consultation, name='save_op_consultation'),
    path('op-emr/rx-templates/', op_emr.rx_templates_api, name='rx_templates_api'),

    # User Permissions (Dynamic Table)
    path('user-permissions/', views.get_user_permissions, name='get_user_permissions'),
    path('update-user-permissions/', views.update_user_permissions, name='update_user_permissions'),
    path('get-all-employees/', views.get_all_employees, name='get_all_employees'),
    path('registration-bills/', views.registration_bills, name='registration_bills'),
    re_path(r'^update-bill-status/(?P<bill_number>.+)/$', views.update_bill_status, name='update_bill_status'),
    path('update-registration-visit/', registration_updates.update_registration_visit, name='update_registration_visit'),
    path('process-registration-refund/', registration_updates.process_registration_refund, name='process_registration_refund'),
    path('cancel-registration-visit/', registration_updates.cancel_pending_registration_visit, name='cancel_pending_registration_visit'),
    path('get-sidebar-mapping/', views.get_sidebar_mapping, name='get_sidebar_mapping'),
    path('update-sidebar-mapping/', views.update_sidebar_mapping, name='update_sidebar_mapping'),
    path('get-all-outlets/', views.get_all_outlets, name='get_all_outlets'),
    
    # Insurance Provider URLs
    path('insurance-providers/', insurance_provider.insurance_provider_list_create, name='insurance_provider_list_create'),
    path('insurance-providers/<str:pk>/', insurance_provider.insurance_provider_detail, name='insurance_provider_detail'),
  
    # Stores URLs
    path('item-master/', stores.item_master_list_create, name='item_master_list_create'),
    path('item-master/price-history/<str:item_id>/', stores.item_price_history, name='item_price_history'),
    path('item-master/<str:pk>/', stores.item_master_detail, name='item_master_detail'),
    path('department-master/', stores.department_list_create, name='department_list_create'),
    path('department-master/<str:pk>/', stores.department_detail, name='department_detail'),
    path('group-master/', stores.group_list_create, name='group_list_create'),
    path('group-master/<str:pk>/', stores.group_detail, name='group_detail'),
    path('category-master/', stores.category_list_create, name='category_list_create'),
    path('category-master/<str:pk>/', stores.category_detail, name='category_detail'),
    path('group-type-master/', stores.group_type_list_create, name='group_type_list_create'),
    path('group-type-master/<str:pk>/', stores.group_type_detail, name='group_type_detail'),
    path('rack-master/', stores.rack_master_list_create, name='rack_master_list_create'),
    path('rack-master/<str:pk>/', stores.rack_master_detail, name='rack_master_detail'),
    path('shelf-master/', stores.shelf_master_list_create, name='shelf_master_list_create'),
    path('shelf-master/<str:pk>/', stores.shelf_master_detail, name='shelf_master_detail'),
    path('stores-grn/', stores.stores_grn_list_create, name='stores_grn_list_create'),
    path('stores-grn/<path:pk>/', stores.stores_grn_detail, name='stores_grn_detail'),
    path('stores-intent/', stores.get_stores_intents, name='get_stores_intents'),
    path('stores-intent/create/', stores.create_stores_intent, name='create_stores_intent'),
    path('stores-intent/update/<str:pk>/', stores.update_stores_intent, name='update_stores_intent'),
    path('stores-intent/delete/<str:pk>/', stores.soft_delete_intent, name='soft_delete_intent'),
    # Cath Lab Intent Requisition
    path('cathlab-items/', cathlab_intent.get_cathlab_items, name='get_cathlab_items'),
    path('cathlab-item-batches/<path:item_id>/', cathlab_intent.get_cathlab_item_batches, name='get_cathlab_item_batches'),
    path('cathlab-intent/', cathlab_intent.get_cathlab_intents, name='get_cathlab_intents'),
    path('cathlab-intent/create/', cathlab_intent.create_cathlab_intent, name='create_cathlab_intent'),
    path('cathlab-intent/update/<str:pk>/', cathlab_intent.update_cathlab_intent, name='update_cathlab_intent'),
    path('cathlab-intent/delete/<str:pk>/', cathlab_intent.delete_cathlab_intent, name='delete_cathlab_intent'),
    path('cathlab-intent/return/<str:pk>/', cathlab_intent.return_cathlab_intent, name='return_cathlab_intent'),
    path('cathlab-stock-report/', cathlab_intent.get_cathlab_stock_report, name='get_cathlab_stock_report'),
    path('stores-intent-department-approval/', stores.stores_intent_department_approval_view, name='stores_intent_department_approval_view'),
    path('stores-intent-department-approval/<str:employee_id>/', stores.stores_intent_department_approval_view, name='stores_intent_department_approval_detail'),
    path('stores-intent-packages/', stores.stores_intent_packages_list_create, name='stores_intent_packages_list_create'),
    path('stores-intent-packages/<str:pk>/', stores.stores_intent_package_detail, name='stores_intent_package_detail'),
    path('stores-indent-returns/', stores.stores_indent_return_list_create, name='stores_indent_return_list_create'),
    path('stores-indent-returns/approve/<str:pk>/', stores.stores_indent_return_approve, name='stores_indent_return_approve'),
    path('stores-indent-returns/reject/<str:pk>/', stores.stores_indent_return_reject, name='stores_indent_return_reject'),
    path('stores-indent-returns/delete/<str:pk>/', stores.stores_indent_return_delete, name='stores_indent_return_delete'),
    path('stores_get_lab_items/', stores.stores_get_lab_items, name='stores_get_lab_items'),
    path('get_labitems_requirements/', stores.get_labitems_requirements, name='get_labitems_requirements'),
    path('stores_used_items/', stores.stores_used_items, name='stores_used_items'),
    path('stores-stores_daily_usage_report/', stores.stores_lab_used_qty_report, name='stores_lab_used_qty_report'),
    path('vending-machine-sales/', stores.vending_machine_sales_list_create, name='vending_machine_sales_list_create'),
    path('vending-machine-sales/import-excel/', stores.vending_machine_sales_import_excel, name='vending_machine_sales_import_excel'),
    path('vending-machine-report/', stores.vending_machine_report, name='vending_machine_report'),
    path('stores-grn-supplier-report/', stores.stores_grn_supplier_report, name='stores_grn_supplier_report'),
    path('stores-grn-date-report/', stores.stores_grn_date_report, name='stores_grn_date_report'),
    path('stores-indent-department-report/', stores.stores_indent_department_report, name='stores_indent_department_report'),
    
    # Stores Purchase Orders
    path('stores-purchase-orders/', stores.stores_purchase_order_list_create, name='stores_purchase_order_list_create'),
    path('stores-purchase-orders/<str:pk>/', stores.stores_purchase_order_detail, name='stores_purchase_order_detail'),

    # Stores Purchase Returns & Debit Notes
    path('stores-purchase-returns/', stores.stores_purchase_return_list_create, name='stores_purchase_return_list_create'),
    path('stores-purchase-returns/<path:pk>/', stores.stores_purchase_return_detail, name='stores_purchase_return_detail'),

    # Stores Advanced Reports
    path('stores-purchase-analysis-report/', stores.stores_purchase_analysis_report, name='stores_purchase_analysis_report'),
    path('stores-previous-day-stock-report/', stores.stores_previous_day_stock_report, name='stores_previous_day_stock_report'),
    path('stores-supplier-wise-report/', stores.stores_supplier_wise_list_report, name='stores_supplier_wise_list_report'),
    path('stores-non-moving-items-report/', stores.stores_non_moving_items_report, name='stores_non_moving_items_report'),
    path('stores-short-expiry-report/', stores.stores_short_expiry_report, name='stores_short_expiry_report'),
    path('stores-reorder-level-report/', stores.stores_reorder_level_report, name='stores_reorder_level_report'),
    path('stores-opening-stock-report/', stores.stores_opening_stock_report, name='stores_opening_stock_report'),
    path('stores-item-master-stock-report/', stores.stores_item_master_stock_report, name='stores_item_master_stock_report'),
    path('outlet-wise-stock-report/', outlet_stock_report.outlet_wise_stock_report, name='outlet_wise_stock_report'),
    path('outlet-stock-purchase-history/', inventory.pharmacy_item_purchase_history, name='outlet_stock_purchase_history'),
    path('stores-rack-classification/', stores.stores_item_rack_update, name='stores_item_rack_update'),



    

    # Assets Master
    path('stores-assets-management/', assets.stores_assets_management_list_create, name='stores_assets_management_list_create'),
    path('stores-assets-management/<path:pk>/', assets.stores_assets_management_detail, name='stores_assets_management_detail'),
    path('stores-assets-maintenance/', assets.stores_assets_maintenance_details, name='stores_assets_maintenance_details'),
    path('stores-assets-maintenance/<path:pk>/', assets.stores_assets_maintenance_details, name='stores_assets_maintenance_details'),
    path('asset-maintenance-request/', assets.asset_maintenance_request_list_detail, name='asset_maintenance_request_list_detail'),
    path('asset-maintenance-request/<path:pk>/', assets.asset_maintenance_request_list_detail, name='asset_maintenance_request_detail'),
    path("recycle_asset/", assets.create_recycle_asset, name="create_recycle_asset"),
    path("recycle_asset/<path:pk>/", assets.update_recycle_asset, name="update_recycle_asset"),

    # OT Master
    path('create_ot/', otMaster.create_ot, name='create_ot'),
    path('list_ots/', otMaster.list_ots, name='list_ots'),
    path('update_ot/<str:ot_id>/', otMaster.update_ot, name='update_ot'),
    path('delete_ot/<str:ot_id>/', otMaster.delete_ot, name='delete_ot'), 

    # Anesthesia Master
    path('create_anes/', anesthesia.create_anes, name='create_anes'),
    path('list_anes/', anesthesia.list_anes, name='list_anes'),
    path('update_anes/<str:anesthesia_id>/', anesthesia.update_anes, name='update_anes'),
    path('delete_anes/<str:anesthesia_id>/', anesthesia.delete_anes, name='delete_anes'), 

    # Surgery Schedule
    path("create_surgery_schedule/", surgeryschedule.create_surgery_schedule, name='create_surgery_schedule'),
    path("list_surgery_schedules/", surgeryschedule.list_surgery_schedules, name='list_surgery_schedules'),
    path("ot_staffs/", surgeryschedule.ot_staffs, name='ot_staffs'),
    path("get_surgery_schedule/", surgeryschedule.get_surgery_schedule, name='get_surgery_schedule'),
    path("update_surgery_schedule/", surgeryschedule.update_surgery_schedule, name='update_surgery_schedule'),
    path("cancel_surgery_schedule/", surgeryschedule.cancel_surgery_schedule, name='cancel_surgery_schedule'),
    path("update_schedule_status/", surgeryschedule.update_schedule_status, name='update_schedule_status'),
    path("list_diagnosis/", surgeryschedule.list_diagnosis, name='list_diagnosis'),
    path("create_diagnosis/", surgeryschedule.create_diagnosis, name='create_diagnosis'),
    path("update_diagnosis/<int:diagnostics_id>/", surgeryschedule.update_diagnosis, name='update_diagnosis'),
    path("delete_diagnosis/<int:diagnostics_id>/", surgeryschedule.delete_diagnosis, name='delete_diagnosis'),    
    path("get_ot_medicine_ward_requests/", surgeryschedule.get_ot_medicine_ward_requests, name="get_ot_medicine_ward_requests"),
    path("get_ot_lab_pending_requests/", surgeryschedule.get_ot_lab_pending_requests, name="get_ot_lab_pending_requests"),
    path("get_ot_implant_pending_requests/", surgeryschedule.get_ot_implant_pending_requests, name="get_ot_implant_pending_requests"),
    path('get_pharmacy_items/', surgeryschedule.get_pharmacy_items, name='get_pharmacy_items'),
    path('get_medicine_packages/', surgeryschedule.get_medicine_packages, name='get_medicine_packages'),
    path("save_ot_medicine_ward_request/", surgeryschedule.save_ot_medicine_ward_request, name="save_ot_medicine_ward_request"),
    path("update_ot_medicine_ward_request/", surgeryschedule.update_ot_medicine_ward_request, name="update_ot_medicine_ward_request"),
    path("delete_ot_medicine_ward_request/", surgeryschedule.delete_ot_medicine_ward_request, name="delete_ot_medicine_ward_request"),
    path("mark_ot_medicine_received/", surgeryschedule.mark_ot_medicine_received, name="mark_ot_medicine_received"),
    path("get_implant_items/",       surgeryschedule.get_implant_items, name="get_implant_items"),
    path("save_implant_request/",     surgeryschedule.save_implant_request, name="save_implant_request"),
    path("get_implant_requests/",     surgeryschedule.get_implant_requests, name="get_implant_requests"),
    path("get_ward_implant_requests/", surgeryschedule.get_ward_implant_requests, name="get_ward_implant_requests"),
    path("update_implant_request/",   surgeryschedule.update_implant_request, name="update_implant_request"),
    path("delete_implant_request/",   surgeryschedule.delete_implant_request, name="delete_implant_request"),
    path("implant/requests/report/", surgeryschedule.list_implant_requests_report, name="list_implant_requests_report"),
    path("implant/requests/pending-count/", surgeryschedule.get_pending_implant_requests_count, name="get_pending_implant_requests_count"),

    # Diet / Food Ordering
    path("save_diet_order/", DietOrder.save_diet_order, name="save_diet_order"),
    path("get_diet_orders/", DietOrder.get_diet_orders, name="get_diet_orders"),
    path("update_diet_status/", DietOrder.update_diet_status, name="update_diet_status"),
    path("get_all_diet_orders/", DietOrder.get_all_diet_orders, name="get_all_diet_orders"),
    path("get_diet_master/", DietOrder.get_diet_master, name="get_diet_master"),
    path("save_diet_master/", DietOrder.save_diet_master, name="save_diet_master"),
    path("get_diet_extra_master/", DietOrder.get_diet_extra_master, name="get_diet_extra_master"),
    path("save_diet_extra_master/", DietOrder.save_diet_extra_master, name="save_diet_extra_master"),
    path("add_extra_to_order/", DietOrder.add_extra_to_order, name="add_extra_to_order"),
    path("update_diet_order_extras/", DietOrder.update_diet_order_extras, name="update_diet_order_extras"),
    path("assign_patient_diet_plan/", DietOrder.assign_patient_diet_plan, name="assign_patient_diet_plan"),
    path("change_patient_diet_plan/", DietOrder.assign_patient_diet_plan, name="change_patient_diet_plan"),
    path("cancel_patient_diet_plan/", DietOrder.cancel_patient_diet_plan, name="cancel_patient_diet_plan"),
    path("get_patient_diet_plan/", DietOrder.get_patient_diet_plan, name="get_patient_diet_plan"),
    path("get_active_diet_plans/", DietOrder.get_active_diet_plans, name="get_active_diet_plans"),
    path("sync_daily_diet_orders/", DietOrder.sync_daily_diet_orders, name="sync_daily_diet_orders"),
    path("get_diet_preparation_summary/", DietOrder.get_diet_preparation_summary, name="get_diet_preparation_summary"),
    path("bulk_update_diet_status/", DietOrder.bulk_update_diet_status, name="bulk_update_diet_status"),

    # Laundry Ward Request
    path("save_laundry_request/", laundry.save_laundry_request, name="save_laundry_request"),
    path("get_laundry_requests/", laundry.get_laundry_requests, name="get_laundry_requests"),
    path("update_laundry_status/", laundry.update_laundry_status, name="update_laundry_status"),
    path("get_all_laundry_requests/", laundry.get_all_laundry_requests, name="get_all_laundry_requests"),
    path("save_laundry_item_master/", laundry.save_laundry_item_master, name="save_laundry_item_master"),
    path("get_laundry_items_master/", laundry.get_laundry_items_master, name="get_laundry_items_master"),
    path("delete_laundry_item_master/", laundry.delete_laundry_item_master, name="delete_laundry_item_master"),

    # Accounts Report URLs
    path("shift_basis_accounts_report/", shift_basis_report.shift_basis_accounts_report, name="shift_basis_accounts_report"),
    path("bill_wise_report/", bill_wise_report.bill_wise_report, name="bill_wise_report"),
    path("cash_counter_manager/", cash_counter_manager.cash_counter_manager, name="cash_counter_manager"),
    path("get_employee_counter_assignments/", cash_counter_manager.get_employee_counter_assignments, name="get_employee_counter_assignments"),
    path("assign_employee_cash_counter/", cash_counter_manager.assign_employee_cash_counter, name="assign_employee_cash_counter"),
    path('discharge-bills-report/', accounting_reports.discharge_bills_report, name='discharge_bills_report'),
    path('advance-registration-report/', accounting_reports.advance_registration_report, name='advance_registration_report'),
    path('get_shift_summary_report/', accounting_reports.get_shift_summary_report, name='get_shift_summary_report'),
    path('bill-cancel-report/', accounting_reports.bill_cancel_report, name='bill_cancel_report'),
    path('credit-card-report/', accounting_reports.credit_card_report, name='credit_card_report'),
    path('cash-bills-report/', accounting_reports.cash_bills_report, name='cash_bills_report'),
    path('unified-accounts-report/', unified_accounts_report.unified_accounts_report_api, name='unified_accounts_report'),
    path('master-accounts/', include('hospital.Views.MasterAccountsReport.master_urls')),
    path('date_wise_collection_summary_report/', accounting_reports.date_wise_collection_summary_report, name='date_wise_collection_summary_report'),
    path('miscellaneous-payment-report/', accounting_reports.miscellaneous_payment_report, name='miscellaneous_payment_report'),
    path('daily-cash-report/', accounting_reports.daily_cash_report, name='daily_cash_report'),
    path('debit-bills-report/', accounting_reports.debit_bills_report, name='debit_bills_report'),
    path('audit-report/', accounting_reports.audit_report, name='audit_report'),
    path('sales-tax-register/', accounting_reports.sales_tax_register, name='sales_tax_register'),
    path('stock-report-ip-op/', accounting_reports.stock_report_ip_op, name='stock_report_ip_op'),
    path('patient-advance-report/', accounting_reports.patient_advance_details_report, name='patient_advance_details_report'),
    path('ip-advance-report/', accounting_reports.patient_advance_details_report, name='ip_advance_report'),
    path('discount-bills-report/', accounting_reports.discount_bills_report, name='discount_bills_report'),
    path('purchase-gst-report/', purchase_gst_report.purchase_gst_report_api, name='purchase_gst_report'),
    path('op-pharmacy-sales-report/', op_pharmacy_sales_report.op_pharmacy_sales_report_api, name='op_pharmacy_sales_report'),

    # Sales Return URLs
    path("salesreturn_get_patientdetails/", salesreturn.salesreturn_get_patientdetails, name="salesreturn_get_patientdetails"),
    path("get_salesreturn_billdetails/", salesreturn.get_salesreturn_billdetails, name="get_salesreturn_billdetails"),
    path("OP_salesreturn_billdetails/", salesreturn.OP_salesreturn_billdetails, name="OP_salesreturn_billdetails"),
    path("get_salesreturn_details/", salesreturn.get_salesreturn_details, name="get_salesreturn_details"),
    path("get_salesreturn_print_details/", salesreturn.get_salesreturn_print_details, name="get_salesreturn_print_details"),
    path("gsalesreturn_get_uhid_bills/", salesreturn.salesreturn_get_uhid_bills, name="salesreturn_get_uhid_bills"),
    path("salesreturn_get_uhid_bills/", salesreturn.salesreturn_get_uhid_bills, name="salesreturn_get_uhid_bills"),
    path("get_return_bills/", salesreturn.get_return_bills, name="get_return_bills"),

    # Insurance Claim URLs
    path('insurance-claims/', insurance.insurance_claim_view, name='insurance_claim_list'),
    path('insurance-claims/<str:claim_id>/', insurance.insurance_claim_view, name='insurance_claim_detail'),
    path('patient-admission-details/', insurance.get_patient_admission_details, name='patient_admission_details'),

    # Complaints & Tickets
    path('complaints/', complaints.complaint_list_create, name='complaint_list_create'),
    path('complaints/departments/', complaints.complaints_departments, name='complaints_departments'),
    path('complaints/hod-list/', complaints.complaints_hod_list, name='complaints_hod_list'),
    path('complaints/hod-departments/', complaints.complaint_hod_department_approval_list, name='complaint_hod_department_approval_list'),
    path('complaints/hod-departments/<str:employee_id>/', complaints.complaint_hod_department_approval_detail, name='complaint_hod_department_approval_detail'),
    path('complaints/admin/', complaints.complaints_admin_list, name='complaints_admin_list_legacy'),
    path('complaints/admin-list/', complaints.complaints_admin_list, name='complaints_admin_list'),
    path('complaints/<path:pk>/', complaints.complaint_detail, name='complaint_detail'),

    #companysecretary
    path('get_licence_master/', companysecretary.get_licence_master, name='get_licence_masters'),
    path('licence_master_details/', companysecretary.licence_master_details, name='licence_master_details'),
    path('get_incharge_list/', companysecretary.get_incharge_list, name='get_incharge_list'),
    path('licence_master_details/<int:s_no>/', companysecretary.licence_master_details),
    path('licence_master_details/<int:s_no>/renew/', companysecretary.licence_renewal, name='licence-renewal'),


    # lab Inventory
     path('dealer_items/', labinventory.dealer_items, name='dealer_items'),
     path('raise_indent/', labinventory.raise_indent, name='raise_indent'),
    
    
    # HR Internship Management
    path('hr/internships/', hr.list_or_create_internships, name='list_or_create_internships'),
    path('hr/internships/autocomplete/', hr.get_internship_autocomplete, name='get_internship_autocomplete'),
    path('hr/internships/certificate-template/', hr.certificate_template_list_or_create, name='certificate_template_list_or_create'),
    path('hr/internships/certificate-template/<int:template_id>/', hr.certificate_template_detail, name='certificate_template_detail'),
    path('hr/internships/edit/<str:pk>/', hr.detail_or_update_internship, name='detail_or_update_internship'),
    path('hr/internships/payment/<str:pk>/', hr.add_payment, name='add_payment'),
    path('hr/internships/approve/<str:pk>/', hr.approve_internship_certificate, name="approve_internship_certificate"),

    # Chairman's Dashboard (Standalone Module)
    path('chairman/home-snapshot/', chairman_home.chairman_home_snapshot_api, name='chairman_home_snapshot'),
    path('chairman/targets/', chairman_common.chairman_targets_api, name='chairman_targets'),
    path('chairman/dictionary/', chairman_common.chairman_dictionary_api, name='chairman_dictionary'),
    path('chairman/revenue/', chairman_rev.chairman_revenue_api, name='chairman_revenue'),
    path('chairman/beds-flow/', chairman_beds.chairman_beds_flow_api, name='chairman_beds_flow'),
    path('chairman/specialty/', chairman_spec.chairman_specialty_api, name='chairman_specialty'),
    path('chairman/insurance/', chairman_ins.chairman_insurance_api, name='chairman_insurance'),
    path('chairman/doctors/', chairman_doc.chairman_doctors_api, name='chairman_doctors'),
    path('chairman/finance-ops/', chairman_fin.chairman_finance_ops_api, name='chairman_finance_ops'),
    path('chairman/growth-board/', chairman_growth.chairman_growth_board_api, name='chairman_growth_board'),

    # ABDM Integration API
    path('abdm/update-bridge-url/', abdm_integration.update_bridge_url_api, name='update_bridge_url_api'),
    path('abdm/add-service/', abdm_integration.add_service_api, name='add_service_api'),
    path('abdm/get-services/', abdm_integration.get_services_api, name='get_services_api'),

    # ABDM Milestone 1
    path('abdm/m1/generate-otp/', abdm_m1.generate_otp_api, name='abdm_m1_generate_otp'),
    path('abdm/m1/verify-otp/', abdm_m1.verify_otp_api, name='abdm_m1_verify_otp'),
    path('abdm/m1/login-otp/', abdm_m1.login_generate_otp_api, name='abdm_m1_login_otp'),
    path('abdm/m1/login-verify/', abdm_m1.login_verify_otp_api, name='abdm_m1_login_verify'),
    path('abdm/m1/check-local/', abdm_m1.check_local_abha_api, name='abdm_m1_check_local'),
    path('abdm/m1/abha-card/', abdm_m1.abha_card_download_api, name='abdm_m1_abha_card'),
    path('abdm/m1/link-patient/', abdm_m1.link_abha_to_patient_api, name='abdm_m1_link_patient'),
    path('v0.5/patients/profile/share', abdm_m1.scan_and_share_profile, name='abdm_m1_scan_share'),
    path('abdm/m1/scan-share-tokens/', abdm_m1.list_scan_share_tokens_api, name='abdm_m1_scan_share_tokens'),
    path("abha-profiles/", abdm_m1.abha_profile_list_api, name="abha_profile_list_api"),
    path("abdm/audit-logs/", abdm_audit.list_abdm_audit_logs_api, name="abdm_audit_logs"),

    # ABDM Milestone 2 (HIP)
    path('v0.5/care-contexts/discover', abdm_m2_hip.discover_care_contexts, name='abdm_m2_discover'),
    path('v0.5/links/link/init', abdm_m2_hip.link_init, name='abdm_m2_link_init'),
    path('v0.5/links/link/confirm', abdm_m2_hip.link_confirm, name='abdm_m2_link_confirm'),
    path('v0.5/consents/hip/notify', abdm_m2_hip.consent_hip_notify, name='abdm_m2_consent_notify'),
    path('v0.5/health-information/hip/request', abdm_m2_hip.health_information_hip_request, name='abdm_m2_hi_request'),
    path('abdm/m2/add-contexts/', abdm_m2_hip.add_care_contexts_api, name='abdm_m2_add_contexts'),
    path('abdm/m2/consents/', abdm_m2_hip.list_consents_api, name='abdm_m2_consents'),
    path('abdm/m2/links/', abdm_m2_hip.list_link_requests_api, name='abdm_m2_links'),
    path('abdm/m2/patient-contexts/', abdm_m2_hip.patient_care_contexts_api, name='abdm_m2_patient_contexts'),
    path('abdm/m2/auth-init/', abdm_m2_hip.hip_auth_init_api, name='abdm_m2_auth_init'),
    path('abdm/m2/auth-confirm/', abdm_m2_hip.hip_auth_confirm_api, name='abdm_m2_auth_confirm'),
    path('abdm/m2/auth-status/', abdm_m2_hip.hip_auth_status_api, name='abdm_m2_auth_status'),
    path('v0.5/users/auth/on-init', abdm_m2_hip.hip_auth_on_init, name='abdm_m2_auth_on_init'),
    path('v0.5/users/auth/on-confirm', abdm_m2_hip.hip_auth_on_confirm, name='abdm_m2_auth_on_confirm'),

    # ABDM Milestone 3 (HIU)
    path('abdm/m3/consent-request/', abdm_m3_hiu.create_consent_request_api, name='abdm_m3_consent_request'),
    path('abdm/m3/consent-requests/', abdm_m3_hiu.list_hiu_consent_requests_api, name='abdm_m3_consent_requests'),
    path('abdm/m3/fetch-records/', abdm_m3_hiu.fetch_health_records_api, name='abdm_m3_fetch_records'),
    path('abdm/m3/records/', abdm_m3_hiu.list_hiu_records_api, name='abdm_m3_records'),
    path('abdm/m3/data-push/', abdm_m3_hiu.hiu_data_push, name='abdm_m3_data_push'),
    path('v0.5/consent-requests/on-init', abdm_m3_hiu.consent_request_on_init, name='abdm_m3_on_init'),
    path('v0.5/consents/hiu/notify', abdm_m3_hiu.consent_hiu_notify, name='abdm_m3_hiu_notify'),
    path('v0.5/consents/on-fetch', abdm_m3_hiu.consent_on_fetch, name='abdm_m3_on_fetch'),
    path('v0.5/health-information/cm/on-request', abdm_m3_hiu.health_information_cm_on_request, name='abdm_m3_cm_on_request'),

    # ABDM Milestone 4 (HFR & HPR)
    path('abdm/m4/hfr/search/', abdm_m4_hpr_hfr.hfr_search_api, name='abdm_m4_hfr_search'),
    path('abdm/m4/hfr/save/', abdm_m4_hpr_hfr.hfr_save_api, name='abdm_m4_hfr_save'),
    path('abdm/m4/hfr/list/', abdm_m4_hpr_hfr.hfr_list_api, name='abdm_m4_hfr_list'),
    path('abdm/m4/link-bridge/', abdm_m4_hpr_hfr.link_bridge_facility_api, name='abdm_m4_link_bridge'),

    # ABDM Scan & Pay + Patient Record Share
    path('v3/patient/share/open-order', abdm_extras.scan_pay_open_order_cb, name='abdm_scan_pay_open_order'),
    path('v3/patient/selection', abdm_extras.scan_pay_selection_cb, name='abdm_scan_pay_selection'),
    path('v3/patient/scan-pay/notify', abdm_extras.scan_pay_notify_cb, name='abdm_scan_pay_notify'),
    path('abdm/scan-pay/orders/', abdm_extras.list_scan_pay_orders_api, name='abdm_scan_pay_orders'),
    path('abdm/scan-pay/create-order/', abdm_extras.create_scan_pay_order_api, name='abdm_scan_pay_create_order'),
    path('api/v3/patient-record/share', abdm_extras.record_share_request_cb, name='abdm_record_share_req'),
    path('api/v3/patient-record/on-notify', abdm_extras.record_share_on_notify_cb, name='abdm_record_share_on_notify'),
    path('health-information/transfer', abdm_extras.record_share_transfer_cb, name='abdm_record_share_transfer'),
    path('abdm/record-share/list/', abdm_extras.list_record_share_api, name='abdm_record_share_list'),
    path('abdm/m4/hpr/verify/', abdm_m4_hpr_hfr.hpr_verify_and_link_api, name='abdm_m4_hpr_verify'),
    path('abdm/m4/hpr/list/', abdm_m4_hpr_hfr.hpr_list_api, name='abdm_m4_hpr_list'),

    # Doctor Fee Cuts URLs
    path('doctor-fee-admitted-patients/', DoctorFeeCuts.get_admitted_doctor_fee_patients, name='get_admitted_doctor_fee_patients'),
    path('doctor-fee-cuts/approve-doctor-fee/', DoctorFeeCuts.save_doctor_fee_claim, name='save_doctor_fee_claim'),
    path('doctor-fee-cuts-report/', DoctorFeeCuts.get_doctor_fee_cuts_report, name='get_doctor_fee_cuts_report'),
    path('send-doctor-fee-cut-monthly-emails/', DoctorFeeCuts.send_monthly_doctor_fee_cut_emails, name='send_monthly_doctor_fee_cut_emails'),

    # Vaccination Management URLs
    path('vaccination-masters/', vaccination.get_vaccination_masters, name='get_vaccination_masters'),
    path('add-vaccination-master/', vaccination.add_vaccination_master, name='add_vaccination_master'),
    re_path(r'^update-vaccination-master/(?P<v_id>\d+)/$', vaccination.update_vaccination_master, name='update_vaccination_master'),
    re_path(r'^delete-vaccination-master/(?P<v_id>\d+)/$', vaccination.delete_vaccination_master, name='delete_vaccination_master'),
    path('pending-vaccinations/', vaccination.get_pending_vaccinations, name='get_pending_vaccinations'),
    path('today-vaccinations/', vaccination.get_today_entered_vaccinations, name='get_today_entered_vaccinations'),
    re_path(r'^patient-vaccination/(?P<uhid>[\w%/-]+)/$', vaccination.get_patient_vaccination, name='get_patient_vaccination'),
    path('save-patient-vaccination/', vaccination.save_patient_vaccination, name='save_patient_vaccination'),
    path('send-vaccination-reminders/', vaccination.send_vaccination_reminders_view, name='send_vaccination_reminders'),
    path('preview-vaccination-reminders/', vaccination.preview_vaccination_reminders_view, name='preview_vaccination_reminders'),

    # QR Scan / InPatient & OutPatient Feedback URLs
    path('inpatient-feedback/', qrscan.inpatient_feedback_list_create, name='inpatient_feedback_list_create'),
    path('inpatient-feedback/<str:feedback_id>/', qrscan.inpatient_feedback_detail, name='inpatient_feedback_detail'),
    path('inpatient_feedback/', qrscan.inpatient_feedback_list_create, name='inpatient_feedback_list_create_alt'),
    path('hospital/inpatient-feedback/', qrscan.inpatient_feedback_list_create, name='inpatient_feedback_list_create_hosp'),

    path('outpatient-feedback/', qrscan.outpatient_feedback_list_create, name='outpatient_feedback_list_create'),
    path('outpatient-feedback/<str:feedback_id>/', qrscan.outpatient_feedback_detail, name='outpatient_feedback_detail'),
    path('outpatient_feedback/', qrscan.outpatient_feedback_list_create, name='outpatient_feedback_list_create_alt'),
    path('hospital/outpatient-feedback/', qrscan.outpatient_feedback_list_create, name='outpatient_feedback_list_create_hosp'),

    # Master Health Checkup
    path('mhc_get_package/', MHC.mhc_get_package, name='mhc_get_package'),
    path('mhc_save_details/', MHC.mhc_save_details, name='mhc_save_details'),
    path('mhc_report/', MHC.mhc_report, name='mhc_report'),
    path('mhc_dashboard/', MHC.mhc_dashboard, name='mhc_dashboard'),
    path('getbilltype_mhc/', MHC.getbilltype_mhc, name='getbilltype_mhc'),
    path('MHCBillAnalysis/', MHC.mhc_bill_analysis, name='MHCBillAnalysis'),
    path('mhc_source/', MHC.mhc_source, name='mhc_source'),

    # MRD (Medical Records Department)
    path('mrd/discharged-files/', mrd.mrd_discharged_files, name='mrd-discharged-files'),
    path('mrd/update-status/', mrd.mrd_update_status, name='mrd-update-status'),
    path('mrd/stats/', mrd.mrd_stats, name='mrd-stats'),
    path('mrd/upload-pdf/', mrd.mrd_upload_pdf, name='mrd-upload-pdf'),
    re_path(r'^mrd/file/(?P<file_id>[^/]+)/$', mrd.mrd_get_pdf, name='mrd-get-pdf'),
    path('mrd/delete-pdf/', mrd.mrd_delete_pdf, name='mrd-delete-pdf'),


    # OPEMR
    path('OPEMR_get_billing_patient/', OPEMR.OPEMR_get_billing_patient, name='OPEMR_get_billing_patient'),
    path('OPEMR_get_Doctor_patient/', OPEMR.OPEMR_get_Doctor_patient, name='OPEMR_get_Doctor_patient'),
    path('OPEMR_VitalEntry/', OPEMR.OPEMR_VitalEntry, name='OPEMR_VitalEntry'),
    path('OPEMR_get_vital_history/', OPEMR.OPEMR_get_vital_history, name='OPEMR_get_vital_history'),
    path('OPEMR_get_symptoms/', OPEMR.OPEMR_get_symptoms, name='OPEMR_get_symptoms'),
    path('OPEMR_get_diagnostics_tests/', OPEMR.OPEMR_get_diagnostics_tests, name='OPEMR_get_diagnostics_tests'),
    path('OPEMR_get_medicines/', OPEMR.OPEMR_get_medicines, name='OPEMR_get_medicines'),
    path('OPEMR_DoctorConsultation/', OPEMR.OPEMR_DoctorConsultation, name='OPEMR_DoctorConsultation'),
    path('OPEMR_get_patient_lab_results/', OPEMR.OPEMR_get_patient_lab_results, name='OPEMR_get_patient_lab_results'),
    path('OPEMR_get_referral_doctors/', OPEMR.OPEMR_get_referral_doctors, name='OPEMR_get_referral_doctors'),
    path('OPEMR_Vitaldashboard/', OPEMR.OPEMR_Vitaldashboard, name='OPEMR_Vitaldashboard'),
    path('OPEMR_doctordashboard/', OPEMR.OPEMR_docotordashboard, name='OPEMR_docotordashboard'),
    path('OPEMR_patientlivetracking/', OPEMR.OPEMR_patientlivetracking, name='OPEMR_patientlivetracking'),
    path('OPEMR_upload_vital_file/', OPEMR.OPEMR_upload_vital_file, name='OPEMR_upload_vital_file'),
    path('OPEMR_get_vital_file/<str:file_id>/', OPEMR.OPEMR_get_vital_file, name='OPEMR_get_vital_file'),
    path('OPEMR_delete_vital_file/<str:file_id>/', OPEMR.OPEMR_delete_vital_file, name='OPEMR_delete_vital_file'),
    path('OPEMR_get_radiology_items/', OPEMR.OPEMR_get_radiology_items, name='OPEMR_get_radiology_items'),
    path('OPEMR_get_patient_discharge_summaries/', OPEMR.OPEMR_get_patient_discharge_summaries, name='OPEMR_get_patient_discharge_summaries'),

    # IPEMR
    path('IPEMR_get_admitted_patients/', IPEMR.IPEMR_get_admitted_patients, name='IPEMR_get_admitted_patients'),
    path('IPEMR_DoctorNotes/', IPEMR.IPEMR_DoctorNotes, name='IPEMR_DoctorNotes'),
    path('IPEMR_DoctorNotes/<str:note_id>/', IPEMR.IPEMR_DoctorNotes_detail, name='IPEMR_DoctorNotes_detail'),
    path('IPEMR_NursingNotes/', IPEMR.IPEMR_NursingNotes, name='IPEMR_NursingNotes'),
    path('IPEMR_NursingNotes/<str:note_id>/', IPEMR.IPEMR_NursingNotes_detail, name='IPEMR_NursingNotes_detail'),
    path('IPEMR_get_patient_summary/', IPEMR.IPEMR_get_patient_summary, name='IPEMR_get_patient_summary'),
    path('IPEMR_patient_history/', IPEMR.IPEMR_patient_history, name='IPEMR_patient_history'),
    path('IPEMR_doctor_dashboard_analytics/', IPEMR.IPEMR_doctor_dashboard_analytics, name='IPEMR_doctor_dashboard_analytics'),
    


    # Shanmuga360
    path('360_registration/', Shanmuga360.shanmuga360_registration, name='360_registration'),
    path('get_360_medicinelist/', Shanmuga360.get_360_medicinelist, name='get_360_medicinelist'),
    path('get_360_doctorlist/', Shanmuga360.get_360_doctorlist, name='get_360_doctorlist'),
    path('get_360_testlist/', Shanmuga360.get_360_testlist, name='get_360_testlist'),
    path('360_report/', Shanmuga360.shanmuga360_report, name='360_report'),
    path('sample_collector/', Shanmuga360.get_sample_collector, name='sample_collector'),

    # Insurance Member Master & Visits
    path('insurance-claim/', insurance.insurance_claim_view, name='insurance_claim_list_create'),
    path('insurance-claim/<str:claim_id>/', insurance.insurance_claim_view, name='insurance_claim_detail'),
    path('insurance-claim-patient-details/', insurance.get_patient_admission_details, name='insurance_claim_patient_details'),
    path('insurance-members/', insurance.insurance_member_view, name='insurance_members_list_create'),
    path('insurance-members/<path:member_number>/', insurance.insurance_member_view, name='insurance_members_detail'),
    path('insurance-dependents/', insurance.insurance_member_dependent_view, name='insurance_dependents_list_create'),
    path('insurance-dependents/detail/<str:dependent_id>/', insurance.insurance_member_dependent_view, name='insurance_dependents_detail'),
    path('insurance-dependents/<path:member_number>/', insurance.insurance_member_dependent_view, name='insurance_dependents_by_member'),
    path('insurance-visits/', insurance.insurance_member_visit_view, name='insurance_visits_list_create'),
    path('insurance-visits/<path:visit_ref>/', insurance.insurance_member_visit_view, name='insurance_visits_detail'),
    path('insurance-search-patient/', insurance.search_patient_details_by_uhid, name='insurance_search_patient'),
    path('insurance-search-member/', insurance.search_insurance_member_by_number, name='insurance_search_member'),


    # Tanuh
    path('tanuh_breast_cancer_screening/', Tanuh.tanuh_breast_cancer_screening, name='tanuh_breast_cancer_screening'),
    path('tanuh_student_surveyor_registration/', Tanuh.tanuh_student_surveyor_registration, name='tanuh_student_surveyor_registration'),

    # Employee Master
    path('employee-master/', employee_master.employee_master_list, name='employee_master_list'),
    path('employee-master/<str:employee_id>/', employee_master.employee_master_detail, name='employee_master_detail'),
    path('employee-designation/', views.get_employee_designation_api, name='employee_designation'),

    # Report Master & Dynamic Report Allocation Configuration
    path('report-master/', report_config_views.report_master_list_create, name='report_master_list_create'),
    path('report-master/<str:report_id>/', report_config_views.report_master_detail, name='report_master_detail'),
    path('report-configuration-master/', report_config_views.report_configuration_master_view, name='report_configuration_master_view'),
    path('report-configuration-copy/', report_config_views.report_configuration_copy_view, name='report_configuration_copy_view'),
    path('my-report-permissions/', report_config_views.my_report_permissions_view, name='my_report_permissions_view'),

    # Ward Geo-tagged Bedside Verification
    path('ward-geo-verification/', ward_geo_verification.ward_geo_verification_view, name='ward_geo_verification_view'),
    path('ward-geo-verification/photo/<str:file_id>/', ward_geo_verification.stream_geo_photo, name='stream_geo_photo'),

    # Consolidated IP Bill Analysis (Advance + Pharmacy + Investigation Cash & Credit)
    path('consolidated-bill-analysis/', consolidated_bill_analysis.consolidated_bill_analysis_view, name='consolidated_bill_analysis'),
]








