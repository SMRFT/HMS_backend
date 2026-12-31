import inspect

class DynamicPageMapping(dict):
    """
    Enhanced dictionary for PAGE_MAPPING that supports:
    1. Single page code string: 'HMS-P-WR'
    2. Multiple allowed page codes: ['HMS-P-WR', 'HMS-P-IB', 'HMS-P-OTM']
       When an endpoint is shared across multiple modules, it dynamically
       checks the caller's verified JWT permissions on the call stack and
       returns the matching permission, allowing all authorized roles access!
    """
    def get(self, key, default=""):
        val = super().get(key, None)
        if val is None and isinstance(key, str) and "?" in key:
            clean_key = key.split("?")[0]
            val = super().get(clean_key, None)
            if val is None and clean_key.rstrip("/"):
                val = super().get(clean_key.rstrip("/") + "/", None)
        if val is None:
            val = default
        if isinstance(val, (list, tuple)):
            frame = inspect.currentframe().f_back
            while frame:
                vJson = frame.f_locals.get('vJson')
                if vJson and isinstance(vJson, dict) and 'allowed-actions' in vJson:
                    user_perms = vJson.get('allowed-actions', [])
                    for candidate in val:
                        if any(k.startswith(candidate) for k in user_perms):
                            return candidate
                    return val[0]
                frame = frame.f_back
            return val[0]
        return val

    def __getitem__(self, key):
        try:
            val = super().__getitem__(key)
        except KeyError:
            if isinstance(key, str) and "?" in key:
                clean_key = key.split("?")[0]
                try:
                    val = super().__getitem__(clean_key)
                except KeyError:
                    val = super().__getitem__(clean_key.rstrip("/") + "/")
            else:
                raise
        if isinstance(val, (list, tuple)):
            frame = inspect.currentframe().f_back
            while frame:
                vJson = frame.f_locals.get('vJson')
                if vJson and isinstance(vJson, dict) and 'allowed-actions' in vJson:
                    user_perms = vJson.get('allowed-actions', [])
                    for candidate in val:
                        if any(k.startswith(candidate) for k in user_perms):
                            return candidate
                    return val[0]
                frame = frame.f_back
            return val[0]
        return val

PAGE_MAPPING = DynamicPageMapping({
    r'^/_b_a_c_k_e_n_d/HMS/patient-inquiry/?(\?.*)?$': 'HMS-P-PIN',
    r'^/_b_a_c_k_e_n_d/HMS/create/?(\?.*)?$': 'HMS-P-AIN',
    '/_b_a_c_k_e_n_d/HMS/patients/register/': 'HMS-P-AIN',
    r'^/_b_a_c_k_e_n_d/HMS/get-reference-doctors/?(\?.*)?$': 'HMS-P-AIN',
    r'^/_b_a_c_k_e_n_d/HMS/patient-registration-stats/?(\?.*)?$': 'HMS-P-AIN',
    r'^/_b_a_c_k_e_n_d/HMS/patient-visit-list/?(\?.*)?$': 'HMS-P-AIN',
    r'^/_b_a_c_k_e_n_d/HMS/cancel-registration-visit/?(\?.*)?$': 'HMS-P-AIN',
    r'^(/_b_a_c_k_e_n_d/HMS)?/patient-master-list/?(\?.*)?$': 'HMS-P-AIN',
    r'^(/_b_a_c_k_e_n_d/HMS)?/patient-master-update(?:/[^/]+)+/?(\?.*)?$': 'HMS-P-AIN',
    r'^(/_b_a_c_k_e_n_d/HMS)?/patient-op-visits(?:/[^/]+)+/?(\?.*)?$': 'HMS-P-AIN',
    r'^(/_b_a_c_k_e_n_d/HMS)?/patient-bill-update(?:/[^/]+)+/?(\?.*)?$': 'HMS-P-AIN',
    r'^/_b_a_c_k_e_n_d/HMS/get-pending-qr-registrations/?(\?.*)?$': 'HMS-P-AIN',
    '/_b_a_c_k_e_n_d/HMS/get-last-uhid/': 'HMS-P-AIN',
    r'^(/_b_a_c_k_e_n_d/HMS)?/insurance-providers/?(\?.*)?$': 'HMS-P-AIN',
    r'^(/_b_a_c_k_e_n_d/HMS)?/insurance-providers/.+$': 'HMS-P-AIN',
    r'^/_b_a_c_k_e_n_d/HMS/process-registration-refund/?(\?.*)?$': 'HMS-P-AIN',
    r'^/_b_a_c_k_e_n_d/HMS/update-registration-visit/?(\?.*)?$': 'HMS-P-AIN',
    r'^/_b_a_c_k_e_n_d/HMS/referred-patients-report/?(\?.*)?$': 'HMS-P-AIN',
    r'^/_b_a_c_k_e_n_d/HMS/front-office-reports/?(\?.*)?$': 'HMS-P-FOR',
    r'^/_b_a_c_k_e_n_d/HMS/RoomOccupencyReport/?(\?.*)?$': ['HMS-P-ROR', 'HMS-P-FOR'],
    r'^/_b_a_c_k_e_n_d/HMS/PreDayRoomOccupancyReport/?(\?.*)?$': ['HMS-P-ROR', 'HMS-P-FOR'],
    r'^(/_b_a_c_k_e_n_d/HMS)?/insurance-credit-report/?(\?.*)?$': ['HMS-P-FOR', 'HMS-P-IB', 'HMS-P-ICD', 'HMS-P-WR', 'HMS-P-PB', 'HMS-P-SB', 'HMS-P-ROR'],
    r'^(/_b_a_c_k_e_n_d/HMS)?/InsuranceReportsDashboard/?(\?.*)?$': ['HMS-P-FOR', 'HMS-P-IB', 'HMS-P-ICD', 'HMS-P-WR', 'HMS-P-PB', 'HMS-P-SB', 'HMS-P-ROR'],
    r'^(/_b_a_c_k_e_n_d/HMS)?/insurance-reports-dashboard/?(\?.*)?$': ['HMS-P-FOR', 'HMS-P-IB', 'HMS-P-ICD', 'HMS-P-WR', 'HMS-P-PB', 'HMS-P-SB', 'HMS-P-ROR'],
    r'^(/_b_a_c_k_e_n_d/HMS)?/insurance-reports/?(\?.*)?$': ['HMS-P-FOR', 'HMS-P-IB', 'HMS-P-ICD', 'HMS-P-WR', 'HMS-P-PB', 'HMS-P-SB', 'HMS-P-ROR'],
    r'^(/_b_a_c_k_e_n_d/HMS)?/report-(patient-wise-pharmacy-ip-bill|lab-abstract|report-patient-wise-pharmacy-ip-bill-old|medicine-abstract|occupancy-company-wise|insurance-bills-status|insurance-branch-dues|companywise-registration|insurance-discharge-bill-all|insurance-discharge-bills-summary|prescription-details)/?(\?.*)?$': ['HMS-P-FOR', 'HMS-P-IB', 'HMS-P-ICD', 'HMS-P-WR', 'HMS-P-PB', 'HMS-P-SB', 'HMS-P-ROR'],
    r'^(/_b_a_c_k_e_n_d/HMS)?/get-ip-numbers-by-uhid/?(\?.*)?$': 'HMS-API-DLD',
    r'^/_b_a_c_k_e_n_d/HMS/get-sidebar-mapping/?(\?.*)?$': 'HMS-P-SB',
    r'^/_b_a_c_k_e_n_d/HMS/report-patient-wise-pharmacy-ip-bill-old/?(\?.*)?$': 'HMS-P-FOR',

    

    # ==================== INSURANCE CLAIMS & MEMBERS ====================
    r'^(/_b_a_c_k_e_n_d/HMS)?/insurance-claims?/?(\?.*)?$': 'HMS-P-ICD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/insurance-claims?/.+$': 'HMS-P-ICD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/insurance-claim-patient-details/?(\?.*)?$': 'HMS-P-ICD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/patient-admission-details/?(\?.*)?$': 'HMS-P-ICD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/insurance-visits/?(\?.*)?$': 'HMS-P-ICD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/insurance-visits/.+$': 'HMS-P-ICD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/insurance-members/?(\?.*)?$': 'HMS-P-ICD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/insurance-members/.+$': 'HMS-P-ICD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/insurance-dependents/?(\?.*)?$': 'HMS-P-ICD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/insurance-dependents/.+$': 'HMS-P-ICD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/insurance-search-patient/?(\?.*)?$': 'HMS-P-ICD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/insurance-search-member/?(\?.*)?$': 'HMS-P-ICD',

    # ==================== WARD REQUEST ====================
    r'^/_b_a_c_k_e_n_d/HMS/wardrequest/?(\?.*)?$': 'HMS-P-WR',
    r'^/_b_a_c_k_e_n_d/HMS/location-mapping/?(\?.*)?$': 'HMS-P-WR',
    r'^/_b_a_c_k_e_n_d/HMS/update_admission_status/?(\?.*)?$': 'HMS-P-WR',
    r'^/_b_a_c_k_e_n_d/HMS/check-patient-billing-clearance/?(\?.*)?$': 'HMS-P-WR',
    r'^/_b_a_c_k_e_n_d/HMS/dosage_master/?(\?.*)?$': 'HMS-P-WR',
    r'^/_b_a_c_k_e_n_d/HMS/get-all-outlets/?(\?.*)?$': 'HMS-P-WR',
    r'^/_b_a_c_k_e_n_d/HMS/ward-bill-types/?(\?.*)?$': 'HMS-P-WR',
    r'^/_b_a_c_k_e_n_d/HMS/save_medicine_ward_request/?(\?.*)?$': 'HMS-P-WR',
    r'^/_b_a_c_k_e_n_d/HMS/update_medicine_ward_request/?(\?.*)?$': 'HMS-P-WR',
    r'^/_b_a_c_k_e_n_d/HMS/update_ward_request_dispatch/?(\?.*)?$': 'HMS-P-WR',
    r'^/_b_a_c_k_e_n_d/HMS/delete_ward_request_item/?(\?.*)?$': 'HMS-P-WR',
    r'^/_b_a_c_k_e_n_d/HMS/transfer_ward_request_items/?(\?.*)?$': 'HMS-P-WR',
    r'^/_b_a_c_k_e_n_d/HMS/cancel_medicine_ward_request/?(\?.*)?$': 'HMS-P-WR',
    r'^/_b_a_c_k_e_n_d/HMS/remove_individual_medicine/?(\?.*)?$': 'HMS-P-WR',
    r'^/_b_a_c_k_e_n_d/HMS/get_medicine_ward_requests/?(\?.*)?$': 'HMS-P-WR',
    r'^/_b_a_c_k_e_n_d/HMS/return_medicine_ward_request/?(\?.*)?$': 'HMS-P-WR',
    r'^/_b_a_c_k_e_n_d/HMS/get_pending_ward_returns/?(\?.*)?$': 'HMS-P-WR',
    r'^/_b_a_c_k_e_n_d/HMS/approve_ward_return/?(\?.*)?$': 'HMS-P-WR',
    r'^/_b_a_c_k_e_n_d/HMS/get_ward_return_details/?(\?.*)?$': 'HMS-P-WR',
    r'^/_b_a_c_k_e_n_d/HMS/get_radiology_ward_requests/?(\?.*)?$': 'HMS-P-WR',
    r'^/_b_a_c_k_e_n_d/HMS/save_radiology_ward_request/?(\?.*)?$': 'HMS-P-WR',
    r'^/_b_a_c_k_e_n_d/HMS/update_radiology_ward_request/?(\?.*)?$': 'HMS-P-WR',
    r'^/_b_a_c_k_e_n_d/HMS/cancel_radiology_ward_request/?(\?.*)?$': 'HMS-P-WR',
    r'^/_b_a_c_k_e_n_d/HMS/remove_individual_radiology/?(\?.*)?$': 'HMS-P-WR',
    r'^/_b_a_c_k_e_n_d/HMS/save_lab_ward_request/?(\?.*)?$': ['HMS-P-WR', 'HMS-P-IB'],
    r'^/_b_a_c_k_e_n_d/HMS/cancel_lab_ward_request/?(\?.*)?$': ['HMS-P-WR', 'HMS-P-IB'],
    r'^/_b_a_c_k_e_n_d/HMS/cancel_individual_ward_request_item/?(\?.*)?$': ['HMS-P-WR', 'HMS-P-IB'],
    r'^/_b_a_c_k_e_n_d/HMS/update_ward_request_item_status/?(\?.*)?$': ['HMS-P-WR', 'HMS-P-IB'],
    r'^/_b_a_c_k_e_n_d/HMS/get_lab_ward_requests/?(\?.*)?$': ['HMS-P-WR', 'HMS-P-IB'],
    r'^/_b_a_c_k_e_n_d/HMS/remove_individual_test/?(\?.*)?$': ['HMS-P-WR', 'HMS-P-IB'],
    r'^/_b_a_c_k_e_n_d/HMS/get_LabBillType_list/?(\?.*)?$': ['HMS-P-WR', 'HMS-P-IB'],
    


    
    # ==================== DIET ====================
    r'^/_b_a_c_k_e_n_d/HMS/get_diet_orders/?(\?.*)?$': 'HMS-P-DO',
    r'^/_b_a_c_k_e_n_d/HMS/get_all_diet_orders/?(\?.*)?$': 'HMS-P-DO',
    r'^/_b_a_c_k_e_n_d/HMS/get_diet_master/?(\?.*)?$': 'HMS-P-DO',
    r'^/_b_a_c_k_e_n_d/HMS/save_diet_master/?(\?.*)?$': 'HMS-P-DO',
    r'^/_b_a_c_k_e_n_d/HMS/save_diet_order/?(\?.*)?$': 'HMS-P-DO',
    r'^/_b_a_c_k_e_n_d/HMS/update_diet_status/?(\?.*)?$': 'HMS-P-DO',
    r'^/_b_a_c_k_e_n_d/HMS/save_diet_extra_master/?(\?.*)?$': 'HMS-P-DO',
    r'^/_b_a_c_k_e_n_d/HMS/get_diet_extra_master/?(\?.*)?$': 'HMS-P-DO',
    r'^/_b_a_c_k_e_n_d/HMS/update_diet_extra_master/?(\?.*)?$': 'HMS-P-DO',
    r'^/_b_a_c_k_e_n_d/HMS/assign_patient_diet_plan/?(\?.*)?$': 'HMS-P-DO',
    r'^/_b_a_c_k_e_n_d/HMS/change_patient_diet_plan/?(\?.*)?$': 'HMS-P-DO',
    r'^/_b_a_c_k_e_n_d/HMS/cancel_patient_diet_plan/?(\?.*)?$': 'HMS-P-DO',
    r'^/_b_a_c_k_e_n_d/HMS/get_patient_diet_plan/?(\?.*)?$': 'HMS-P-DO',
    r'^/_b_a_c_k_e_n_d/HMS/get_active_diet_plans/?(\?.*)?$': 'HMS-P-DO',
    r'^/_b_a_c_k_e_n_d/HMS/sync_daily_diet_orders/?(\?.*)?$': 'HMS-P-DO',
    r'^/_b_a_c_k_e_n_d/HMS/get_diet_preparation_summary/?(\?.*)?$': 'HMS-P-DO',
    r'^/_b_a_c_k_e_n_d/HMS/bulk_update_diet_status/?(\?.*)?$': 'HMS-P-DO',

    # ==================== LAUNDRY ====================
    r'^/_b_a_c_k_e_n_d/HMS/save_laundry_request/?(\?.*)?$': 'HMS-P-LND',
    r'^/_b_a_c_k_e_n_d/HMS/get_laundry_requests/?(\?.*)?$': 'HMS-P-LND',
    r'^/_b_a_c_k_e_n_d/HMS/update_laundry_status/?(\?.*)?$': 'HMS-P-LND',
    r'^/_b_a_c_k_e_n_d/HMS/get_all_laundry_requests/?(\?.*)?$': 'HMS-P-LND',
    r'^/_b_a_c_k_e_n_d/HMS/get_laundry_items_master/?(\?.*)?$': 'HMS-P-LND',
    r'^/_b_a_c_k_e_n_d/HMS/save_laundry_item_master/?(\?.*)?$': 'HMS-P-LND',
    r'^/_b_a_c_k_e_n_d/HMS/delete_laundry_item_master/?(\?.*)?$': 'HMS-P-LND',
    
    # ==================== ROOMS ====================
    r'^/_b_a_c_k_e_n_d/HMS/block/?(\?.*)?$': 'HMS-P-BLK',
    r'^/_b_a_c_k_e_n_d/HMS/block/[0-9]+/?(\?.*)?$': 'HMS-P-BLKD',

    r'^/_b_a_c_k_e_n_d/HMS/room-category/?(\?.*)?$': ['HMS-P-RCAT', 'HMS-P-AIN'],
    r'^/_b_a_c_k_e_n_d/HMS/room-category/[^/]+/?(\?.*)?$': 'HMS-P-RCATD',

    r'^/_b_a_c_k_e_n_d/HMS/room/?(\?.*)?$': 'HMS-P-RM',
    r'^/_b_a_c_k_e_n_d/HMS/room/[^/]+/?(\?.*)?$': 'HMS-P-RMD',

    r'^/_b_a_c_k_e_n_d/HMS/nursingstation/?(\?.*)?$': 'HMS-P-NS',
    r'^/_b_a_c_k_e_n_d/HMS/nursingstation/[^/]+/?(\?.*)?$': 'HMS-P-NSD',

    r'^/_b_a_c_k_e_n_d/HMS/roomservice-description/?(\?.*)?$': 'HMS-P-RSD',
    r'^/_b_a_c_k_e_n_d/HMS/roomservice-description/[^/]+/?(\?.*)?$': 'HMS-P-RSDD',

    r'^/_b_a_c_k_e_n_d/HMS/room-kititems/?(\?.*)?$': 'HMS-P-RKIT',
    r'^/_b_a_c_k_e_n_d/HMS/room-kititems/[^/]+/?(\?.*)?$': 'HMS-P-RKITD',

    r'^/_b_a_c_k_e_n_d/HMS/room-enquiry/?(\?.*)?$': 'HMS-P-RENQ',
    r'^/_b_a_c_k_e_n_d/HMS/update-room-cleaned/?(\?.*)?$': 'HMS-P-RCLN',
    r'^/_b_a_c_k_e_n_d/HMS/book-room/?(\?.*)?$': 'HMS-P-BROOM',

    r'^/_b_a_c_k_e_n_d/HMS/get_active_admission/?(\?.*)?$': 'HMS-P-GADM',
    r'^/_b_a_c_k_e_n_d/HMS/room-shifting/?(\?.*)?$': 'HMS-P-RSHFT',
    r'^/_b_a_c_k_e_n_d/HMS/room-shifting/.+/update/?(\?.*)?$': 'HMS-P-RSHFTD',
    r'^/_b_a_c_k_e_n_d/HMS/room-cleaning-checklist/?(\?.*)?$': ['HMS-P-RENQ', 'HMS-P-RCLN', 'HMS-P-ADML', 'HMS-P-RCC'],
    r'^/_b_a_c_k_e_n_d/HMS/room-cleaning-checklist/[^/]+/?(\?.*)?$': ['HMS-P-RENQ', 'HMS-P-RCLN', 'HMS-P-ADML', 'HMS-P-RCC'],

    # ==================== ADMISSION ====================
    r'^/_b_a_c_k_e_n_d/HMS/autoipNumber/?(\?.*)?$': 'HMS-P-AIN',
    r'^/_b_a_c_k_e_n_d/HMS/admission-list/?(\?.*)?$': 'HMS-P-ADML',
    r'^/_b_a_c_k_e_n_d/HMS/admission-detail/.+/?(\?.*)?$': 'HMS-P-ADMD',
    r'^/_b_a_c_k_e_n_d/HMS/admission-room-search/?(\?.*)?$': 'HMS-P-SRM',
    r'^/_b_a_c_k_e_n_d/HMS/admission-advance/?(\?.*)?$': 'HMS-P-AA',
    r'^/_b_a_c_k_e_n_d/HMS/admission-advance/.+/?(\?.*)?$': 'HMS-P-AA',
    r'^/_b_a_c_k_e_n_d/HMS/today-registered-patients/?(\?.*)?$': 'HMS-P-ADML',
    r'^/_b_a_c_k_e_n_d/HMS/admission-requests/?(\?.*)?$': 'HMS-P-ADML',
    r'^/_b_a_c_k_e_n_d/HMS/admitted-patients/?(\?.*)?$': ['HMS-P-AA', 'HMS-P-GADM', 'HMS-P-RSHFT', 'HMS-P-ADML'],
    r'^/_b_a_c_k_e_n_d/HMS/ip-patient-analysis/?(\?.*)?$': 'HMS-P-IPA',



    # ==================== INVENTORY ====================
    r'^/_b_a_c_k_e_n_d/HMS/pharmacy-category/?(\?.*)?$': 'HMS-P-PC',
    r'^/_b_a_c_k_e_n_d/HMS/pharmacy-category/[^/]+/?(\?.*)?$': 'HMS-P-PCD',

    r'^/_b_a_c_k_e_n_d/HMS/chemical-composition/?(\?.*)?$': 'HMS-P-CC',
    r'^/_b_a_c_k_e_n_d/HMS/chemical-composition/[^/]+/?(\?.*)?$': 'HMS-P-CCD',

    r'^/_b_a_c_k_e_n_d/HMS/vendors/?(\?.*)?$': 'HMS-P-VND',
    r'^/_b_a_c_k_e_n_d/HMS/vendors/[0-9]+/?(\?.*)?$': 'HMS-P-VNDD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/general-store-vendors/?(\?.*)?$': 'HMS-P-VNDD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/general-store-vendors/[^/]+/?(\?.*)?$': 'HMS-P-VNDD',

    r'^/_b_a_c_k_e_n_d/HMS/pharmacy_items/?(\?.*)?$': 'HMS-P-VND',
    r'^/_b_a_c_k_e_n_d/HMS/pharmacy_items/[^/]+/?(\?.*)?$': 'HMS-P-PID',
    r'^/_b_a_c_k_e_n_d/HMS/get_pharmacy_item_tracking/?(\?.*)?$': 'HMS-P-PID',
    r'^/_b_a_c_k_e_n_d/HMS/pharmacy_item_purchase_history/?(\?.*)?$': 'HMS-P-PID',
    r'^/_b_a_c_k_e_n_d/HMS/outlet_stock_list/?(\?.*)?$': 'HMS-P-OSL',

    r'^/_b_a_c_k_e_n_d/HMS/grn/?(\?.*)?$': 'HMS-P-GRN',
    r'^/_b_a_c_k_e_n_d/HMS/grn(?:/[^/]+)+/$': 'HMS-P-GRNA',
    r'^(/_b_a_c_k_e_n_d/HMS)?/grn-receive/?(\?.*)?$': 'HMS-P-GRNA',
    r'^/_b_a_c_k_e_n_d/HMS/grn-items/?(\?.*)?$': 'HMS-P-GRNR',
    r'^/_b_a_c_k_e_n_d/HMS/pharmacy_stock_history/?(\?.*)?$': 'HMS-P-PSH',
    r'^/_b_a_c_k_e_n_d/HMS/grn-ocr/?(\?.*)?$': 'HMS-P-OCR',

    # Purchase Return
    r'^/_b_a_c_k_e_n_d/HMS/purchase-return/?(\?.*)?$': 'HMS-P-GPR',
    r'^/_b_a_c_k_e_n_d/HMS/purchase-return/[^/]+/?(\?.*)?$': 'HMS-P-GPRA',

    r'^/_b_a_c_k_e_n_d/HMS/pharmacy-stock/?(\?.*)?$': ['HMS-P-PER', 'HMS-P-ST', 'HMS-P-STA'],
    r'^/_b_a_c_k_e_n_d/HMS/pharmacy-stock/[^/]+/?(\?.*)?$': 'HMS-P-PER',
    r'^/_b_a_c_k_e_n_d/HMS/get_active_outlets/?(\?.*)?$': 'HMS-P-OS',
    r'^/_b_a_c_k_e_n_d/HMS/pharmacy_expiry_report/?(\?.*)?$': 'HMS-P-PER',

    r'^/_b_a_c_k_e_n_d/HMS/stock-transfer/?(\?.*)?$': 'HMS-P-ST',
    '^/_b_a_c_k_e_n_d/HMS/stock-transfer-action/': 'HMS-P-STA',
    '^/_b_a_c_k_e_n_d/HMS/get_stocktransfer_departments/': 'HMS-P-STA',

    

    r'^/_b_a_c_k_e_n_d/HMS/purchase-order/?$': 'HMS-P-PO',
    r'^/_b_a_c_k_e_n_d/HMS/purchase-order/.+/?$': 'HMS-P-POL',
    r'^/_b_a_c_k_e_n_d/HMS/purchase-order-action/?$': 'HMS-P-POA',
    r'^/_b_a_c_k_e_n_d/HMS/purchase-order-email/?$': 'HMS-P-POA',

    r"^/_b_a_c_k_e_n_d/HMS/medicine-requisition/?$":       "HMS-P-MR",
    r"^/_b_a_c_k_e_n_d/HMS/medicine-requisition/.+/?$":    "HMS-P-MRL",
    r"^/_b_a_c_k_e_n_d/HMS/medicine-requisition-action/?$":"HMS-P-MRA",

    r"^/_b_a_c_k_e_n_d/HMS/purchase-requisition/?$":       "HMS-P-PR",
    r"^/_b_a_c_k_e_n_d/HMS/purchase-requisition/.+/?$":    "HMS-P-PRL",
    r"^/_b_a_c_k_e_n_d/HMS/purchase-requisition-action/?$":"HMS-P-PRA",

    r"^/_b_a_c_k_e_n_d/HMS/medicine-tracking/?$":          "HMS-P-MT",

    # Physical Stock Entry & Approval
    r'^/_b_a_c_k_e_n_d/HMS/pharmacy-stock-batches/?(\?.*)?$': 'HMS-P-MT',
    r'^/_b_a_c_k_e_n_d/HMS/physical-stock-entry/?(\?.*)?$': 'HMS-P-MT',
    r'^/_b_a_c_k_e_n_d/HMS/physical-stock-entry/[0-9]+/?(\?.*)?$': 'HMS-P-MT',
    r'^/_b_a_c_k_e_n_d/HMS/physical-stock-approval/?(\?.*)?$': 'HMS-P-MT',
    r'^/_b_a_c_k_e_n_d/HMS/physical-stock-approval/[0-9]+/?(\?.*)?$': 'HMS-P-MT',



    # ==================== STORES & INVENTORY ====================
    # Item Master & Masters
    r'^(/_b_a_c_k_e_n_d/HMS)?/item-master/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/item-master/[^/]+/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/item-master/price-history/[^/]+/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/department-master/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/department-master/[^/]+/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/group-master/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/group-master/[^/]+/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/category-master/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/category-master/[^/]+/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/group-type-master/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/group-type-master/[^/]+/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/rack-master/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/rack-master/[^/]+/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/shelf-master/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/shelf-master/[^/]+/?(\?.*)?$': 'HMS-API-IT',

    # Stores GRN
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-grn/?(\?.*)?$': 'HMS-P-SGRN',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-grn/.+/?(\?.*)?$': 'HMS-P-SGRN',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-grn-supplier-report/?(\?.*)?$': 'HMS-P-SGRN',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-grn-date-report/?(\?.*)?$': 'HMS-P-SGRN',

    # Stores Intent
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-intent/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-intent/create/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-intent/update/[^/]+/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-intent/delete/[^/]+/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/cathlab-items/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/cathlab-item-batches/[^/]+/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/cathlab-intent/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/cathlab-intent/create/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-indent-returns/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-indent-returns/[^/]+/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-indent-returns/approve/[^/]+/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-indent-returns/reject/[^/]+/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-indent-returns/delete/[^/]+/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-indent-department-report/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-intent-packages(?:/[^/]+)*/?(\?.*)?$': 'HMS-API-IT',

    # Stores Lab Usage
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores_get_lab_items/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores_used_items/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-stores_daily_usage_report/?(\?.*)?$': 'HMS-API-IT',
     '/_b_a_c_k_e_n_d/HMS/get_labitems_requirements/': 'HMS-API-IT',

    # Vending Machine
    r'^(/_b_a_c_k_e_n_d/HMS)?/vending-machine-sales/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/vending-machine-sales/import-excel/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/vending-machine-report/?(\?.*)?$': 'HMS-API-IT',

    # Stores Purchase Orders
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-purchase-orders/?(\?.*)?$': 'HMS-P-PO',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-purchase-orders/[^/]+/?(\?.*)?$': 'HMS-P-PO',

    # Stores Purchase Returns & Debit Notes
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-purchase-returns/?(\?.*)?$': 'HMS-P-GPR',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-purchase-returns/[^/]+/?(\?.*)?$': 'HMS-P-GPR',

    # Stores Advanced Reports & Drug Purchase Reports Dashboard
    r'^(/_b_a_c_k_e_n_d/HMS)?/DrugPurchaseReportsDashboard/?(\?.*)?$': 'HMS-P-DPRD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/drug-purchase-reports-dashboard/?(\?.*)?$': 'HMS-P-DPRD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/drug-purchase-reports/?(\?.*)?$': 'HMS-P-DPRD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/drug-supplier-grn-report/?(\?.*)?$': 'HMS-P-DPRD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/drug-date-grn-report/?(\?.*)?$': 'HMS-P-DPRD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/drug-purchase-analysis-report/?(\?.*)?$': 'HMS-P-DPRD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/drug-supplier-wise-report/?(\?.*)?$': 'HMS-P-DPRD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/drug-previous-day-stock-report/?(\?.*)?$': 'HMS-P-DPRD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/drug-short-expiry-report/?(\?.*)?$': 'HMS-P-DPRD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/drug-purchase-return-report/?(\?.*)?$': 'HMS-P-DPRD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/drug-non-moving-items-report/?(\?.*)?$': 'HMS-P-DPRD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/drug-reorder-level-report/?(\?.*)?$': 'HMS-P-DPRD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/drug-rack-classification-report/?(\?.*)?$': 'HMS-P-DPRD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/drug-grn-general-report/?(\?.*)?$': 'HMS-P-DPRD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/drug-abc-ved-report/?(\?.*)?$': 'HMS-P-DPRD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/drug-department-indent-report/?(\?.*)?$': 'HMS-P-DPRD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/drug-intent-approval-report/?(\?.*)?$': 'HMS-P-DPRD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/drug-opening-stock-report/?(\?.*)?$': 'HMS-P-DPRD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/drug-stock-and-sale-report/?(\?.*)?$': 'HMS-P-DPRD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-purchase-analysis-report/?(\?.*)?$': 'HMS-P-SGRN',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-previous-day-stock-report/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-supplier-wise-report/?(\?.*)?$': 'HMS-P-VNDD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-non-moving-items-report/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-short-expiry-report/?(\?.*)?$': 'HMS-P-PER',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-reorder-level-report/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-rack-classification/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-item-rack-update/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-opening-stock-report/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-item-master-stock-report/?(\?.*)?$': 'HMS-API-IT',
    r'^(/_b_a_c_k_e_n_d/HMS)?/outlet-wise-stock-report/?(\?.*)?$': 'HMS-P-DPRD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/outlet-stock-purchase-history/?(\?.*)?$': 'HMS-P-DPRD',

    # ==================== DISCHARGE ====================
    r'^/_b_a_c_k_e_n_d/HMS/search-admissions/?(\?.*)?$': 'HMS-P-SADM',
    r'^/_b_a_c_k_e_n_d/HMS/discharge/?(\?.*)?$': 'HMS-P-DIS',
    r'^/_b_a_c_k_e_n_d/HMS/search-discharge-patient/?(\?.*)?$': 'HMS-P-SDP',
    r'^/_b_a_c_k_e_n_d/HMS/discharge-billing/?(\?.*)?$': 'HMS-P-DB',
    r'^/_b_a_c_k_e_n_d/HMS/discharge-billing/.+$': 'HMS-P-DB',
    r'^/_b_a_c_k_e_n_d/HMS/discharge-receipt/?(\?.*)?$': 'HMS-P-DB',
    r'^/_b_a_c_k_e_n_d/HMS/gate-pass/?(\?.*)?$': ['HMS-P-DB', 'HMS-P-WR', 'HMS-P-ADML', 'HMS-P-RENQ', 'HMS-P-GP'],
    r'^/_b_a_c_k_e_n_d/HMS/insurance-packages/?(\?.*)?$': 'HMS-P-IPDB',                 
    r'^/_b_a_c_k_e_n_d/HMS/insurance-packages/.+$': 'HMS-P-IPDB',     

    # ==================== NURSING ======================
    r'^/_b_a_c_k_e_n_d/HMS/admission-by-uhid/[^/]+/?(\?.*)?$': 'HMS-P-AUHID',
    r'^/_b_a_c_k_e_n_d/HMS/admission-by-ip/[^/]+/?(\?.*)?$': 'HMS-P-AIP',

    #Vaccination Details:
    '/_b_a_c_k_e_n_d/HMS/vaccination-masters/': 'HMS-P-HVCC',
    r'^/_b_a_c_k_e_n_d/HMS/vaccination-masters/?(\?.*)?$': 'HMS-P-HVCC',
    '/_b_a_c_k_e_n_d/HMS/add-vaccination-master/': 'HMS-P-HVCC',
    r'^/_b_a_c_k_e_n_d/HMS/update-vaccination-master(?:/[^/]+)+/$': 'HMS-P-HVCC',
    r'^/_b_a_c_k_e_n_d/HMS/delete-vaccination-master/.*$': 'HMS-P-HVCC',
    r'^/_b_a_c_k_e_n_d/HMS/pending-vaccinations/?(\?.*)?$': 'HMS-P-HVCC',
    r'^/_b_a_c_k_e_n_d/HMS/today-vaccinations/?(\?.*)?$': 'HMS-P-HVCC',
    r'^/_b_a_c_k_e_n_d/HMS/patient-vaccination(?:/[^/]+)+/$': 'HMS-P-HVCC',
    '/_b_a_c_k_e_n_d/HMS/save-patient-vaccination/': 'HMS-P-HVCC',

    #Investigation Billing:
    r'^/_b_a_c_k_e_n_d/HMS/op-patient(?:/[^/]+)+/?(\?.*)?$': 'HMS-API-UHID',           
    r'^/_b_a_c_k_e_n_d/HMS/ip-patient(?:/[^/]+)+/?(\?.*)?$': 'HMS-P-IB',                 
    '/_b_a_c_k_e_n_d/HMS/doctor_list/': 'HMS-P-IB',                 
    '/_b_a_c_k_e_n_d/HMS/bill-types/': 'HMS-P-IB',      
    r'^/_b_a_c_k_e_n_d/HMS/bill-types(?:/[^/]+)+/?(\?.*)?$': 'HMS-P-IB',                 

    '/_b_a_c_k_e_n_d/HMS/invest-bill-types/': 'HMS-P-IB',                 
    '/_b_a_c_k_e_n_d/HMS/packages/': 'HMS-P-IB',                 
    r'^/_b_a_c_k_e_n_d/HMS/package-items/?(\?.*)?$': ['HMS-P-IB', 'HMS-P-WR', 'HMS-P-OTM', 'HMS-P-OTSS'],                             
    r'^/_b_a_c_k_e_n_d/HMS/investigation-items/?(\?.*)?$': ['HMS-P-IB', 'HMS-P-WR', 'HMS-P-OTM', 'HMS-P-OTSS'],       
    '/_b_a_c_k_e_n_d/HMS/investBilling/': 'HMS-P-IB',                 
    r'^/_b_a_c_k_e_n_d/HMS/investBillingGet/?(\?.*)?$': 'HMS-P-IB',                 
    '/_b_a_c_k_e_n_d/HMS/estimateBilling/': 'HMS-P-IB',                 
    r'^/_b_a_c_k_e_n_d/HMS/get-estimate-billings/?(\?.*)?$': 'HMS-P-IB',                 
    '/_b_a_c_k_e_n_d/HMS/delete-bill/': 'HMS-P-IB',       
    '/_b_a_c_k_e_n_d/HMS/invest-refund/': 'HMS-P-IB',       
    '/_b_a_c_k_e_n_d/HMS/request-bill-edit/': 'HMS-P-IB',
    r'^(/_b_a_c_k_e_n_d/HMS)?/request-bill-edit/?(\?.*)?$': 'HMS-P-IB',       

    #Investigation Reports (RD):
    r'^/_b_a_c_k_e_n_d/HMS/investigations/?(\?.*)?$': 'HMS-API-RD',                
    '/_b_a_c_k_e_n_d/HMS/scan-reports/': 'HMS-API-RD',                 
    '/_b_a_c_k_e_n_d/HMS/hard-bill-types/': 'HMS-API-RD',                 
    r'^/_b_a_c_k_e_n_d/HMS/scan_reports/?(\?.*)?$': 'HMS-API-RD',                 
    r'^/_b_a_c_k_e_n_d/HMS/scan_reports(?:/[^/]+)+/$': 'HMS-API-RD',                 
    r'^/_b_a_c_k_e_n_d/HMS/scan-reports/slot(?:/[^/]+)+/$': 'HMS-API-RD',                 
    r'^/_b_a_c_k_e_n_d/HMS/scan-reports/checkin(?:/[^/]+)+/$': 'HMS-API-RD',                 
    r'^/_b_a_c_k_e_n_d/HMS/scan-reports/scan-started(?:/[^/]+)+/$': 'HMS-API-RD',                 
    r'^/_b_a_c_k_e_n_d/HMS/scan-reports/dispatch(?:/[^/]+)+/$': 'HMS-API-RD',                 
    r'^/_b_a_c_k_e_n_d/HMS/scan-reports/approve(?:/[^/]+)+/$': 'HMS-API-RDA',                 
    r'^/_b_a_c_k_e_n_d/HMS/scan-reports/delete(?:/[^/]+)+/$': 'HMS-API-RDD',  
    r'^/_b_a_c_k_e_n_d/HMS/scan-reports/edit(?:/[^/]+)+/$': 'HMS-API-RDE',  
    r'^/_b_a_c_k_e_n_d/HMS/employee-signature/?(\?.*)?$': 'HMS-API-RD',  
    r'^/_b_a_c_k_e_n_d/HMS/radiology/dicom-study/?(\?.*)?$': 'HMS-API-RD',  

    # MHC Reports:
    r'^/_b_a_c_k_e_n_d/HMS/mhc-investigations/?(\?.*)?$': 'HMS-P-MHC',
    '/_b_a_c_k_e_n_d/HMS/mhc-reports/': 'HMS-P-MHC',
    r'^/_b_a_c_k_e_n_d/HMS/mhc-reports/format/?(\?.*)?$': 'HMS-P-MHC',
    r'^/_b_a_c_k_e_n_d/HMS/mhc-reports/checkin(?:/[^/]+)+/$': 'HMS-P-MHC',
    r'^/_b_a_c_k_e_n_d/HMS/mhc-reports/dispatch(?:/[^/]+)+/$': 'HMS-P-MHC',
    r'^/_b_a_c_k_e_n_d/HMS/mhc-reports/communication-status(?:/[^/]+)+/$': 'HMS-P-MHC',
    r'^/_b_a_c_k_e_n_d/HMS/mhc-reports/visiting-status(?:/[^/]+)+/$': 'HMS-P-MHC',
    r'^/_b_a_c_k_e_n_d/HMS/mhc-reports/approve(?:/[^/]+)+/$': 'HMS-P-MHCA',
    r'^/_b_a_c_k_e_n_d/HMS/mhc-reports/delete(?:/[^/]+)+/$': 'HMS-P-MHCD',
    r'^/_b_a_c_k_e_n_d/HMS/mhc-reports/edit(?:/[^/]+)+/$': 'HMS-P-MHCE',
    r'^/_b_a_c_k_e_n_d/HMS/send-mhc-reminders/.*$': 'HMS-P-MHC',
    r'^/_b_a_c_k_e_n_d/HMS/preview-mhc-reminders/.*$': 'HMS-P-MHC',
    r'^/_b_a_c_k_e_n_d/HMS/mhc-reports(?:/[^/]+)+/$': 'HMS-P-MHC',

    # ==================== TUMOUR BOARD CERTIFICATION ====================
    r'^(/_b_a_c_k_e_n_d/HMS)?/tumour-board-templates/?(\?.*)?$': 'HMS-P-TBC',
    '/_b_a_c_k_e_n_d/HMS/tumour-board-templates/': 'HMS-P-TBC',
    r'^(/_b_a_c_k_e_n_d/HMS)?/tumour-board-patients/search/?(\?.*)?$': 'HMS-P-TBC',
    '/_b_a_c_k_e_n_d/HMS/tumour-board-patients/search/': 'HMS-P-TBC',
    r'^(/_b_a_c_k_e_n_d/HMS)?/tumour-board-patients/detail/?(\?.*)?$': 'HMS-P-TBC',
    '/_b_a_c_k_e_n_d/HMS/tumour-board-patients/detail/': 'HMS-P-TBC',
    r'^(/_b_a_c_k_e_n_d/HMS)?/tumour-board-patient-detail/?(\?.*)?$': 'HMS-P-TBC',
    '/_b_a_c_k_e_n_d/HMS/tumour-board-patient-detail/': 'HMS-P-TBC',
    r'^(/_b_a_c_k_e_n_d/HMS)?/tumour-board-certificates/save/?(\?.*)?$': 'HMS-P-TBC',
    '/_b_a_c_k_e_n_d/HMS/tumour-board-certificates/save/': 'HMS-P-TBC',
    r'^(/_b_a_c_k_e_n_d/HMS)?/tumour-board-certificates/edit/?(\?.*)?$': 'HMS-P-TBCE',
    '/_b_a_c_k_e_n_d/HMS/tumour-board-certificates/edit/': 'HMS-P-TBCE',
    r'^(/_b_a_c_k_e_n_d/HMS)?/tumour-board-certificates/approve(?:/[^/]+)+/?(\?.*)?$': 'HMS-P-TBCA',
    r'^(/_b_a_c_k_e_n_d/HMS)?/tumour-board-certificates/approve/.*$': 'HMS-P-TBCA',
    r'^(/_b_a_c_k_e_n_d/HMS)?/tumour-board-certificates/delete(?:/[^/]+)+/?(\?.*)?$': 'HMS-P-TBCD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/tumour-board-certificates/delete/.*$': 'HMS-P-TBCD',
    r'^(/_b_a_c_k_e_n_d/HMS)?/tumour-board-certificates/?(\?.*)?$': 'HMS-P-TBC',
    '/_b_a_c_k_e_n_d/HMS/tumour-board-certificates/': 'HMS-P-TBC',
    r'^(/_b_a_c_k_e_n_d/HMS)?/tumour-board-certificates(?:/[^/]+)+/?(\?.*)?$': 'HMS-P-TBC',

     #Investigation Reports (RD):      
    r'^/_b_a_c_k_e_n_d/HMS/anc-register/?(\?.*)?$': 'HMS-API-JRD',  
    r'^/_b_a_c_k_e_n_d/HMS/jrd-reports/?(\?.*)?$': 'HMS-API-JRD',  
    '/_b_a_c_k_e_n_d/HMS/jrd-reports/create/': 'HMS-API-JRD', 
    r'^/_b_a_c_k_e_n_d/HMS/jrd-reports/update(?:/[^/]+)+/$': 'HMS-P-JRDE',  
    r'^/_b_a_c_k_e_n_d/HMS/jrd-reports/delete(?:/[^/]+)+/$': 'HMS-P-JRDD',  

    #Summary:    
    r'^/_b_a_c_k_e_n_d/HMS/summaries/?(\?.*)?$': 'HMS-P-SUM',                  
    r'^/_b_a_c_k_e_n_d/HMS/summary-type/?.*$': 'HMS-P-SUM',                  
    r'^/_b_a_c_k_e_n_d/HMS/summary-heading/?.*$': 'HMS-P-SUM',                  
    r'^/_b_a_c_k_e_n_d/HMS/summary-clinical-notes/?.*$': 'HMS-P-SUM',                  
    '/_b_a_c_k_e_n_d/HMS/summaries/create/': 'HMS-P-SUM',                  
    r'^/_b_a_c_k_e_n_d/HMS/check-summary-exists(?:/[^/]+)+/$': 'HMS-P-SUM',                  
    r'^/_b_a_c_k_e_n_d/HMS/check-summary-exists/.*$': 'HMS-P-SUM',                  
    r'^/_b_a_c_k_e_n_d/HMS/preliminary-approve-summary(?:/[^/]+)+/$': 'HMS-P-SUMPA',                  
    r'^/_b_a_c_k_e_n_d/HMS/approve-summary(?:/[^/]+)+/$': 'HMS-P-SUMA',                  
    r'^/_b_a_c_k_e_n_d/HMS/revert-approval-summary(?:/[^/]+)+/$': 'HMS-P-SUMRA',                  
    r'^/_b_a_c_k_e_n_d/HMS/delete-summary(?:/[^/]+)+/$': 'HMS-P-SUMD',                  
    r'^/_b_a_c_k_e_n_d/HMS/revert-summary(?:/[^/]+)+/$': 'HMS-P-SUMD',                  
    r'^/_b_a_c_k_e_n_d/HMS/get-editsummary(?:/[^/]+)+/$': 'HMS-P-SUM',                  
    r'^/_b_a_c_k_e_n_d/HMS/update-summary(?:/[^/]+)+/$': 'HMS-P-SUME',                  
    r'^/_b_a_c_k_e_n_d/HMS/patient-investigations(?:/[^/]+)+/$': 'HMS-P-SUM', 
    r'^/_b_a_c_k_e_n_d/HMS/get-printsummary(?:/[^/]+)+/$': 'HMS-P-SUM',                  
    r'^/_b_a_c_k_e_n_d/HMS/patient-medicines(?:/[^/]+)+/$': 'HMS-P-SUM',                  
    r'^/_b_a_c_k_e_n_d/HMS/patient-discharge-medicines(?:/[^/]+)+/$': 'HMS-P-SUM',                  
    r'^/_b_a_c_k_e_n_d/HMS/upload-pdf/?(\?.*)?$': 'HMS-P-SUM',
    r'^/_b_a_c_k_e_n_d/HMS/get-file(?:/[^/]+)+/$': 'HMS-P-SUM',
    r'^/_b_a_c_k_e_n_d/HMS/send-whatsapp/?(\?.*)?$': 'HMS-API-WTSAP',
    r'^/_b_a_c_k_e_n_d/HMS/send-email/?(\?.*)?$': 'HMS-API-EML',
    r'^/_b_a_c_k_e_n_d/HMS/communication-logs/?(\?.*)?$': 'HMS-P-SUM',

    #dialysis discharge summary:
    r'^/_b_a_c_k_e_n_d/HMS/dialysis_patient_details/?(\?.*)?$': 'HMS-P-CDDS',
    r'^/_b_a_c_k_e_n_d/HMS/create_dialysis_discharge_summary/?(\?.*)?$': 'HMS-P-CDDS',
    r'^/_b_a_c_k_e_n_d/HMS/Print_dialysis_dischargesummary/?(\?.*)?$': 'HMS-P-PDDS',

    #HR: 
    r'^/_b_a_c_k_e_n_d/HMS/hr/internships/?(\?.*)?$': 'HMS-P-HRIN',
    r'^/_b_a_c_k_e_n_d/HMS/hr/internships/autocomplete/?(\?.*)?$': 'HMS-P-HRIN',
    '/_b_a_c_k_e_n_d/HMS/hr/internships/certificate-template/': 'HMS-P-HRIN',
    r'^/_b_a_c_k_e_n_d/HMS/hr/internships/certificate-template(?:/[^/]+)+/$': 'HMS-P-HRIN',
    r'^/_b_a_c_k_e_n_d/HMS/hr/internships/edit(?:/[^/]+)+/$': 'HMS-P-HRIN',
    r'^/_b_a_c_k_e_n_d/HMS/hr/internships/payment(?:/[^/]+)+/$': 'HMS-P-HRINP',
    r'^/_b_a_c_k_e_n_d/HMS/hr/internships/approve(?:/[^/]+)+/$': 'HMS-P-HRINA',

    #Doctor Master: 
    '/_b_a_c_k_e_n_d/HMS/doctor_list_diagnostics/': 'HMS-API-DLD',                  
    '/_b_a_c_k_e_n_d/HMS/doctor_schedule/': 'HMS-P-DRM',
    r'^/_b_a_c_k_e_n_d/HMS/doctor_schedule(?:/[^/]+)+/$': 'HMS-P-DRM',                    
    r'^/_b_a_c_k_e_n_d/HMS/doctor_schedule_upsert(?:/[^/]+)+/$': 'HMS-P-DRM',   
    r'^/_b_a_c_k_e_n_d/HMS/doctor-report/?.*': 'HMS-API-DLD',   

    # Employee Master
    r'^(/_b_a_c_k_e_n_d/HMS)?/employee-master(?:/[^/]+)*/?(\?.*)?$': 'HMS-P-CCC',
    r'^(/_b_a_c_k_e_n_d/HMS)?/stores-intent-department-approval(?:/[^/]+)*/?(\?.*)?$': 'HMS-P-CCC',

    #Package Master:
    '/_b_a_c_k_e_n_d/HMS/investigation-prices/': 'HMS-P-IPKG',                  
    '/_b_a_c_k_e_n_d/HMS/lab-items/': 'HMS-P-IPKG',                 
    '/_b_a_c_k_e_n_d/HMS/packages_crud/': 'HMS-P-IPKG',                  
    '/_b_a_c_k_e_n_d/HMS/packages/create/': 'HMS-P-IPKG',                  
    r'^/_b_a_c_k_e_n_d/HMS/packages(?:/[^/]+)+/$': 'HMS-P-IPKG',                  
    r'^/_b_a_c_k_e_n_d/HMS/packages/update(?:/[^/]+)+/$': 'HMS-P-IPKGE',                  
    r'^/_b_a_c_k_e_n_d/HMS/packages/delete(?:/[^/]+)+/$': 'HMS-P-IPKGD',     

    #MedicinePackage Master:            
    '/_b_a_c_k_e_n_d/HMS/medicine-packages/': 'HMS-P-MPKG',                  
    r'^/_b_a_c_k_e_n_d/HMS/pharmacy-items/?(\?.*)?$': 'HMS-P-MPKG',                
    '/_b_a_c_k_e_n_d/HMS/medicine-packages/create/': 'HMS-P-MPKG',                  
    r'^/_b_a_c_k_e_n_d/HMS/medicine-packages(?:/[^/]+)+/$': 'HMS-P-MPKG',                  
    r'^/_b_a_c_k_e_n_d/HMS/medicine-packages/update(?:/[^/]+)+/$': 'HMS-P-MPKGE',                  
    r'^/_b_a_c_k_e_n_d/HMS/medicine-packages/delete(?:/[^/]+)+/$': 'HMS-P-MPKGD',

    #Bill Type Master:
    '/_b_a_c_k_e_n_d/HMS/bill-types_get/': 'HMS-P-BT',                  
    '/_b_a_c_k_e_n_d/HMS/bill-types/create/': 'HMS-P-BT',                  
    '/_b_a_c_k_e_n_d/HMS/investigation-price/patch-bill-type/': 'HMS-P-BT',       
    r'^/_b_a_c_k_e_n_d/HMS/bill-types_get/?(\?.*)?$': 'HMS-P-BT',                  
    r'^/_b_a_c_k_e_n_d/HMS/bill-types/update(?:/[^/]+)+/$': 'HMS-P-BTE',                  
    r'^/_b_a_c_k_e_n_d/HMS/bill-types/delete(?:/[^/]+)+/$': 'HMS-P-BTD',
    r'^/_b_a_c_k_e_n_d/HMS/bill-types/bulk-ward-config/?(\?.*)?$': 'HMS-P-BTE',                  

    #Investigation Prices:
    '/_b_a_c_k_e_n_d/HMS/investigation-prices_get/': 'HMS-P-IP',                  
    r'^/_b_a_c_k_e_n_d/HMS/investigation-prices_get/?(\?.*)?$': 'HMS-P-IP',                  
    '/_b_a_c_k_e_n_d/HMS/investigation-prices/create/': 'HMS-P-IP',                        
    r'^/_b_a_c_k_e_n_d/HMS/investigation-prices/update(?:/[^/]+)+/$': 'HMS-P-IPE',                  
    r'^/_b_a_c_k_e_n_d/HMS/investigation-prices/update_item(?:/[^/]+)+/$': 'HMS-P-IPE',                  
    r'^/_b_a_c_k_e_n_d/HMS/investigation-prices/delete(?:/[^/]+)+/$': 'HMS-P-IPD',  
    r'^/_b_a_c_k_e_n_d/HMS/investigation-prices/delete_item(?:/[^/]+)+/$': 'HMS-P-IPD',  

    #Report:
    r'^(/_b_a_c_k_e_n_d/HMS)?/dept-budr/?(\?.*)?$': 'HMS-P-DBUDR',  
    r'^(/_b_a_c_k_e_n_d/HMS)?/dept-budr-approve/?(\?.*)?$':   'HMS-P-DBUDA', 
    r'^/_b_a_c_k_e_n_d/HMS/dept-budr-approve(?:/[^/]+)+/$': 'HMS-P-DBUDA',

    #Velavan Items:
    '/_b_a_c_k_e_n_d/HMS/velavan_items/list/': 'HMS-P-VI',               
    '/_b_a_c_k_e_n_d/HMS/velavan_create_item/': 'HMS-P-VI',               
    '/_b_a_c_k_e_n_d/HMS/velavan_get_items/': 'HMS-P-VI',               
    r'^/_b_a_c_k_e_n_d/HMS/velavan_update_item(?:/[^/]+)+/$': 'HMS-P-VIE',               
    r'^/_b_a_c_k_e_n_d/HMS/velavan_delete_item(?:/[^/]+)+/$': 'HMS-P-VID',                
    r'^/_b_a_c_k_e_n_d/HMS/velavan_categories/?(\?.*)?$': ['HMS-P-VI', 'HMS-P-VIE', 'HMS-P-VIN'],
    r'^/_b_a_c_k_e_n_d/HMS/velavan_categories/[^/]+/?(\?.*)?$': ['HMS-P-VI', 'HMS-P-VIE', 'HMS-P-VID', 'HMS-P-VIN'],
                   

    #Velavan Vendors:
    '/_b_a_c_k_e_n_d/HMS/velavan_vendors/list/': 'HMS-P-VV', 
    '/_b_a_c_k_e_n_d/HMS/velavan_create_vendor/': 'HMS-P-VV',               
    '/_b_a_c_k_e_n_d/HMS/velavan_get_vendors/': 'HMS-P-VV',               
    r'^/_b_a_c_k_e_n_d/HMS/velavan_update_vendor(?:/[^/]+)+/$': 'HMS-P-VVE',               
    r'^/_b_a_c_k_e_n_d/HMS/velavan_delete_vendor(?:/[^/]+)+/$': 'HMS-P-VVD',  

    #Velavan Invoices:
    '/_b_a_c_k_e_n_d/HMS/velavan/invoices/': 'HMS-P-VIN',        
    r'^/_b_a_c_k_e_n_d/HMS/velavan/invoices/list/?(\?.*)?$': 'HMS-P-VINR',        
    r'^/_b_a_c_k_e_n_d/HMS/vel-ip-patient(?:/[^/]+)+/$': 'HMS-P-VINR',        
    r'^/_b_a_c_k_e_n_d/HMS/velavan/previous-purchases/?(\?.*)?$': 'HMS-P-VINR',  
    r'^/_b_a_c_k_e_n_d/HMS/velavan/invoices/update(?:/[^/]+)+/$': 'HMS-P-VINE',     
    r'^/_b_a_c_k_e_n_d/HMS/velavan/invoices/approve(?:/[^/]+)+/$': 'HMS-P-VINA',   
    r'^/_b_a_c_k_e_n_d/HMS/implant/requests/report/?(\?.*)?$': 'HMS-P-OTIRV',   
    r'^/_b_a_c_k_e_n_d/HMS/implant/requests/pending-count/?(\?.*)?$': 'HMS-P-OTIRV',   
    r'^/_b_a_c_k_e_n_d/HMS/velavan/purchase-return/?(\?.*)?$': 'HMS-P-VIN', 
    r'^/_b_a_c_k_e_n_d/HMS/velavan/purchase-return/list/?(\?.*)?$': 'HMS-P-VINR', 
    
    # Velavan Sales
    '/_b_a_c_k_e_n_d/HMS/velavan/sales/': 'HMS-P-VS',               
    r'^/_b_a_c_k_e_n_d/HMS/velavan/sales/list/?(\?.*)?$': 'HMS-P-VS',               
    r'^/_b_a_c_k_e_n_d/HMS/velavan/stock/search/?(\?.*)?$': 'HMS-P-VS',               
    r'^/_b_a_c_k_e_n_d/HMS/velavan/stock/by-grn/?(\?.*)?$': 'HMS-P-VS',               
    r'^/_b_a_c_k_e_n_d/HMS/velavan/stock/list/?(\?.*)?$': 'HMS-P-VS',  
    '/_b_a_c_k_e_n_d/HMS/velavan/sales-return/': 'HMS-P-VS',  
    r'^/_b_a_c_k_e_n_d/HMS/velavan/sales-return/list/?(\?.*)?$': 'HMS-P-VS',  
    '/_b_a_c_k_e_n_d/HMS/velavan/dashboard/stats/': 'HMS-P-VS',
    r'^/_b_a_c_k_e_n_d/HMS/velavan/dashboard/stats/?(\?.*)?$': 'HMS-P-VS',  

    #Velavan Customers:     
    '/_b_a_c_k_e_n_d/HMS/velavan_create_customer/': 'HMS-P-VCC',       
    '/_b_a_c_k_e_n_d/HMS/velavan_customers/list/': 'HMS-P-VCC',       
    r'^/_b_a_c_k_e_n_d/HMS/velavan_update_customer(?:/[^/]+)+/$': 'HMS-P-VCE',       
    r'^/_b_a_c_k_e_n_d/HMS/velavan_delete_customer(?:/[^/]+)+/$': 'HMS-P-VCD',       

    #OT Master:
    '/_b_a_c_k_e_n_d/HMS/create_ot/': 'HMS-P-OTM',               
    '/_b_a_c_k_e_n_d/HMS/list_ots/': 'HMS-P-OTM',                  
    r'^/_b_a_c_k_e_n_d/HMS/update_ot(?:/[^/]+)+/$': 'HMS-P-OTME',               
    r'^/_b_a_c_k_e_n_d/HMS/delete_ot(?:/[^/]+)+/$': 'HMS-P-OTMD',  

    #Anesthesia Master:
    '/_b_a_c_k_e_n_d/HMS/create_anes/': 'HMS-P-AM',               
    '/_b_a_c_k_e_n_d/HMS/list_anes/': 'HMS-P-AM',                  
    r'^/_b_a_c_k_e_n_d/HMS/update_anes(?:/[^/]+)+/$': 'HMS-P-AME',               
    r'^/_b_a_c_k_e_n_d/HMS/delete_anes(?:/[^/]+)+/$': 'HMS-P-AMD', 

    #Surgery Schedule:
    '/_b_a_c_k_e_n_d/HMS/create_surgery_schedule/': 'HMS-P-OTSS',               
    r'^/_b_a_c_k_e_n_d/HMS/list_surgery_schedules/?(\?.*)?$': 'HMS-P-OTSS',                
    '/_b_a_c_k_e_n_d/HMS/get_surgery_schedule/': 'HMS-P-OTSS',                
    '/_b_a_c_k_e_n_d/HMS/update_surgery_schedule/': 'HMS-P-OTSSU',                
    '/_b_a_c_k_e_n_d/HMS/cancel_surgery_schedule/': 'HMS-P-OTSSD',                
    '/_b_a_c_k_e_n_d/HMS/update_schedule_status/': 'HMS-P-OTSSA',                
    '/_b_a_c_k_e_n_d/HMS/list_diagnosis/': 'HMS-P-OTSS',
    '/_b_a_c_k_e_n_d/HMS/create_diagnosis/': 'HMS-P-OTSS',
    r'^/_b_a_c_k_e_n_d/HMS/update_diagnosis/\d+/?$': 'HMS-P-OTSS',
    r'^/_b_a_c_k_e_n_d/HMS/delete_diagnosis/\d+/?$': 'HMS-P-OTSS',
    r'^/_b_a_c_k_e_n_d/HMS/ot_staffs/?(\?.*)?$': 'HMS-P-OTSS',

    r'^/_b_a_c_k_e_n_d/HMS/get_medicine_packages/?(\?.*)?$': 'HMS-P-IPKG',  
    r'^/_b_a_c_k_e_n_d/HMS/mark_ot_medicine_received/?(\?.*)?$': 'HMS-P-OTMB',  
    r'^/_b_a_c_k_e_n_d/HMS/get_ot_medicine_ward_requests/?(\?.*)?$': 'HMS-P-OTMB',
    r'^/_b_a_c_k_e_n_d/HMS/get_ot_lab_pending_requests/?(\?.*)?$': 'HMS-P-OTSS',
    r'^/_b_a_c_k_e_n_d/HMS/get_ot_implant_pending_requests/?(\?.*)?$': 'HMS-P-OTSS',                
    r'^/_b_a_c_k_e_n_d/HMS/update_ot_medicine_ward_request/?(\?.*)?$': 'HMS-P-OTMBE',                
    r'^/_b_a_c_k_e_n_d/HMS/delete_ot_medicine_ward_request/?(\?.*)?$': 'HMS-P-OTMBD',  
     r'^/_b_a_c_k_e_n_d/HMS/get_pharmacy_items/?(\?.*)?$': 'HMS-P-OTMB',
    '/_b_a_c_k_e_n_d/HMS/save_ot_medicine_ward_request/': 'HMS-P-OTMB', 

    #Implant Request:
    r'^/_b_a_c_k_e_n_d/HMS/get_implant_items/?(\?.*)?$': 'HMS-P-OTIR',  
    '/_b_a_c_k_e_n_d/HMS/save_implant_request/': 'HMS-P-OTIR',  
    r'^/_b_a_c_k_e_n_d/HMS/get_implant_requests/?(\?.*)?$': 'HMS-P-OTIR',             
    r'^/_b_a_c_k_e_n_d/HMS/get_ward_implant_requests/?(\?.*)?$': 'HMS-P-OTIR',
    r'^/_b_a_c_k_e_n_d/HMS/update_implant_request/?(\?.*)?$': 'HMS-P-OTIRE',                
    r'^/_b_a_c_k_e_n_d/HMS/delete_implant_request/?(\?.*)?$': 'HMS-P-OTIRD',      

    
    
               

    r'^/_b_a_c_k_e_n_d/HMS/crash-cart/items/?(\?.*)?$': 'HMS-P-CL',
    r'^/_b_a_c_k_e_n_d/HMS/crash-cart/daily-check/?(\?.*)?$': 'HMS-P-CL',
    r'^/_b_a_c_k_e_n_d/HMS/crash-cart/monthly-report/?(\?.*)?$': 'HMS-P-CL',

    #Doctor Fee Cuts:
    r'^/_b_a_c_k_e_n_d/HMS/doctor-fee-admitted-patients/?(\?.*)?$': 'HMS-P-DFC',
    r'^/_b_a_c_k_e_n_d/HMS/doctor-fee-cuts/approve-doctor-fee/?(\?.*)?$': 'HMS-P-DFC',
    r'^/_b_a_c_k_e_n_d/HMS/doctor-fee-cuts-report/?(\?.*)?$': 'HMS-P-DFCR',    
    r'^/_b_a_c_k_e_n_d/HMS/send-doctor-fee-cut-monthly-emails/?(\?.*)?$': 'HMS-P-DFCR',

    #Assets Management:
    r'^/_b_a_c_k_e_n_d/HMS/item-master/?(\?.*)?$': 'HMS-API-IT',
    r'^/_b_a_c_k_e_n_d/HMS/item-master/price-history/[^/]+/?(\?.*)?$': 'HMS-API-IT',
    r'^/_b_a_c_k_e_n_d/HMS/item-master/[^/]+/?(\?.*)?$': 'HMS-API-IT',
    r'^/_b_a_c_k_e_n_d/HMS/department-master/?(\?.*)?$': 'HMS-API-IT',
    r'^/_b_a_c_k_e_n_d/HMS/department-master/[^/]+/?(\?.*)?$': 'HMS-API-IT',
    r'^/_b_a_c_k_e_n_d/HMS/group-master/?(\?.*)?$': 'HMS-API-IT',
    r'^/_b_a_c_k_e_n_d/HMS/group-master/[^/]+/?(\?.*)?$': 'HMS-API-IT',
    r'^/_b_a_c_k_e_n_d/HMS/category-master/?(\?.*)?$': 'HMS-API-IT',
    r'^/_b_a_c_k_e_n_d/HMS/category-master/[^/]+/?(\?.*)?$': 'HMS-API-IT',
    r'^/_b_a_c_k_e_n_d/HMS/group-type-master/?(\?.*)?$': 'HMS-API-IT',
    r'^/_b_a_c_k_e_n_d/HMS/group-type-master/[^/]+/?(\?.*)?$': 'HMS-API-IT',
    r'^/_b_a_c_k_e_n_d/HMS/rack-master/?(\?.*)?$': 'HMS-API-IT',
    r'^/_b_a_c_k_e_n_d/HMS/rack-master/[^/]+/?(\?.*)?$': 'HMS-API-IT',
    r'^/_b_a_c_k_e_n_d/HMS/shelf-master/?(\?.*)?$': 'HMS-API-IT',
    r'^/_b_a_c_k_e_n_d/HMS/shelf-master/[^/]+/?(\?.*)?$': 'HMS-API-IT',

    # Stores GRN:
    '/_b_a_c_k_e_n_d/HMS/stores-grn/': 'HMS-P-SGRN',
    '/_b_a_c_k_e_n_d/HMS/stores-grn/.*/': 'HMS-P-SGRN',

    # Stores Intent:
    '/_b_a_c_k_e_n_d/HMS/stores-intent/': 'HMS-API-SINTENT',
    '/_b_a_c_k_e_n_d/HMS/stores-intent/create/': 'HMS-API-SINTENT',
    '/_b_a_c_k_e_n_d/HMS/stores-intent/update/.*/': 'HMS-API-SINTENT',
    '/_b_a_c_k_e_n_d/HMS/stores-intent/delete/.*/': 'HMS-API-SINTENTA',
    '/_b_a_c_k_e_n_d/HMS/stores-stores_daily_usage_report/?(\?.*)?$': 'HMS-P-SDUI',

    # Vending Machine & Stores Reports:
    '/_b_a_c_k_e_n_d/HMS/vending-machine-sales/': 'HMS-P-SGRN',
    r'^/_b_a_c_k_e_n_d/HMS/vending-machine-sales/?(\?.*)?$': 'HMS-P-SGRN',
    '/_b_a_c_k_e_n_d/HMS/vending-machine-sales/import-excel/': 'HMS-P-SGRN',
    r'^/_b_a_c_k_e_n_d/HMS/vending-machine-sales/import-excel/?(\?.*)?$': 'HMS-P-SGRN',
    '/_b_a_c_k_e_n_d/HMS/vending-machine-report/': 'HMS-P-SGRN',
    r'^/_b_a_c_k_e_n_d/HMS/vending-machine-report/?(\?.*)?$': 'HMS-P-SGRN',
    '/_b_a_c_k_e_n_d/HMS/stores-grn-supplier-report/': 'HMS-P-SGRN',
    r'^/_b_a_c_k_e_n_d/HMS/stores-grn-supplier-report/?(\?.*)?$': 'HMS-P-SGRN',
    '/_b_a_c_k_e_n_d/HMS/stores-indent-department-report/': 'HMS-API-SINTENT',
    r'^/_b_a_c_k_e_n_d/HMS/stores-indent-department-report/?(\?.*)?$': 'HMS-API-SINTENT',


 



    
    # Stores Assets Management:
    '/_b_a_c_k_e_n_d/HMS/stores-assets-management/': 'HMS-API-SAM',               
    r'^/_b_a_c_k_e_n_d/HMS/stores-assets-management/[^/]+/?(\?.*)?$': 'HMS-API-SAM',
    '/_b_a_c_k_e_n_d/HMS/stores-assets-management/.*/': 'HMS-API-SAM',

    # Stores Assets Maintenance & Incharge Assign:
    r'^/_b_a_c_k_e_n_d/HMS/stores-assets-maintenance/?(\?.*)?$': 'HMS-API-SAM',               
    r'^/_b_a_c_k_e_n_d/HMS/stores-assets-maintenance/[^/]+/?(\?.*)?$': 'HMS-API-SAM',
    '/_b_a_c_k_e_n_d/HMS/stores-assets-maintenance/.*/': 'HMS-API-SAM',

    # Asset Maintenance Request & Approval:
    r'^/_b_a_c_k_e_n_d/HMS/asset-maintenance-request/?(\?.*)?$': 'HMS-API-SAM',               
    r'^/_b_a_c_k_e_n_d/HMS/asset-maintenance-request/[^/]+/?(\?.*)?$': 'HMS-API-SAM',
    '/_b_a_c_k_e_n_d/HMS/asset-maintenance-request/.*/': 'HMS-API-SAM',

    #Recycle Assets Management:
    '/_b_a_c_k_e_n_d/HMS/recycle_asset/': 'HMS-API-SAM',               
    r'^/_b_a_c_k_e_n_d/HMS/recycle_asset/[^/]+/?(\?.*)?$': 'HMS-API-SAM',               
    '/_b_a_c_k_e_n_d/HMS/recycle_asset/.*/': 'HMS-API-SAM',   

    # PHARMACY 
         r'^/_b_a_c_k_e_n_d/HMS/patient_details/[^/]+/?(\?.*)?$': 'HMS-P-PPD',
         r'^/_b_a_c_k_e_n_d/HMS/get_pharmacy_stock/[^/]+/?(\?.*)?$': 'HMS-P-PGS',               
        '/_b_a_c_k_e_n_d/HMS/get_pharmacy_stock/': 'HMS-P-PGS',
        '/_b_a_c_k_e_n_d/HMS/save_pharmacy_bill/': 'HMS-P-PSB',
        '/_b_a_c_k_e_n_d/HMS/save_estimate_pharmacy_billing/': 'HMS-P-PSB',
        '/_b_a_c_k_e_n_d/HMS/get_pharmacy_BillType/': 'HMS-P-PGPBT',
        r'^/_b_a_c_k_e_n_d/HMS/get_pharmacy_BillType/?(\?.*)?$': 'HMS-P-PGPBT',
        '/_b_a_c_k_e_n_d/HMS/get_estimate_bills/': 'HMS-P-PGEB',
        '/_b_a_c_k_e_n_d/HMS/cancel_estimate_bill/': 'HMS-P-PCEB',      
        '/_b_a_c_k_e_n_d/HMS/get_last_billed_uhid/': 'HMS-P-PGLBU',   
         '/_b_a_c_k_e_n_d/HMS/pharmacy_deletebill/': 'HMS-P-PDB',
          '/_b_a_c_k_e_n_d/HMS/pharmacy_medicinechart/': 'HMS-P-PMC',
          '/_b_a_c_k_e_n_d/HMS/get_medicine_chart/': 'HMS-P-PMC',
          '/_b_a_c_k_e_n_d/HMS/get_ward_bill/': 'HMS-P-PMC',
         '/_b_a_c_k_e_n_d/HMS/get_doctor_prescriptions/': 'HMS-P-PMC',
         r'^/_b_a_c_k_e_n_d/HMS/get_doctor_prescriptions/?(\?.*)?$': 'HMS-P-PMC',
         '/_b_a_c_k_e_n_d/HMS/substitute_medicine/': 'HMS-P-PSM',
         '/_b_a_c_k_e_n_d/HMS/convert_ward_to_bill/': 'HMS-P-PMC',
         '/_b_a_c_k_e_n_d/HMS/finalize_bill/': 'HMS-P-PFB',
         r'^/_b_a_c_k_e_n_d/HMS/searchby_ip/?(\?.*)?$': 'HMS-P-PSIP',
          r'^/_b_a_c_k_e_n_d/HMS/ipadvance_bills/?(\?.*)?$': 'HMS-P-CCIPAB',
          r'/_b_a_c_k_e_n_d/HMS/pharmacy_view_bills/?(\?.*)?$': 'HMS-P-PHVSB',
          r'/_b_a_c_k_e_n_d/HMS/shanmuga360_view_bills/?(\?.*)?$': 'HMS-P-PHVSB',
          r'/_b_a_c_k_e_n_d/HMS/PharmacyBillanalysis/?(\?.*)?$': 'HMS-P-PHVSB',
          r'/_b_a_c_k_e_n_d/HMS/PharmacyItemPatientAnalysis/?(\?.*)?$': 'HMS-P-PHVSB',
          r'/_b_a_c_k_e_n_d/HMS/search_pharmacy_items/?(\?.*)?$': 'HMS-P-PHVSB',
         r'/_b_a_c_k_e_n_d/HMS/admissionstatus/?(\?.*)?$': 'HMS-P-PAS',
          

        #  salesreturn urls
        '/_b_a_c_k_e_n_d/HMS/salesreturn_get_patientdetails/': 'HMS-P-SRGPD',
        r'^/_b_a_c_k_e_n_d/HMS/salesreturn_get_patientdetails/?(\?.*)?$': 'HMS-P-SRGPD',
        '/_b_a_c_k_e_n_d/HMS/salesreturn_get_uhid_bills/': 'HMS-P-SRGPD',
        r'^/_b_a_c_k_e_n_d/HMS/salesreturn_get_uhid_bills/?(\?.*)?$': 'HMS-P-SRGPD',
        '/_b_a_c_k_e_n_d/HMS/gsalesreturn_get_uhid_bills/': 'HMS-P-SRGPD',
        r'^/_b_a_c_k_e_n_d/HMS/gsalesreturn_get_uhid_bills/?(\?.*)?$': 'HMS-P-SRGPD',
        r'^/_b_a_c_k_e_n_d/HMS/get_salesreturn_billdetails/?(\?.*)?$': 'HMS-P-SRBD',
        r'^/_b_a_c_k_e_n_d/HMS/OP_salesreturn_billdetails/?(\?.*)?$': 'HMS-P-OPSRBD',
        r'^/_b_a_c_k_e_n_d/HMS/get_salesreturn_details/?(\?.*)?$': 'HMS-P-PGSRD',


        r'^/_b_a_c_k_e_n_d/HMS/OPPharmacy_pending_bills/?(\?.*)?$': 'HMS-P-CCOPPB',
        r'^/_b_a_c_k_e_n_d/HMS/collect_oppharmacy_payment/?(\?.*)?$': 'HMS-P-PCOPP',
        r'^/_b_a_c_k_e_n_d/HMS/get_active_shift/?(\?.*)?$' : 'HMS-P-CCGAS',
        r'^/_b_a_c_k_e_n_d/HMS/cash_counter_shiftdetails/?(\?.*)?$': 'HMS-P-CCSTSD',
        '/_b_a_c_k_e_n_d/HMS/cashcounter_auto_rollover/': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/cashcounter_auto_rollover/?(\?.*)?$': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/admin_close_shift/?(\?.*)?$': 'HMS-P-CCC',
        

        # Central Cash Counter
        r'^/_b_a_c_k_e_n_d/HMS/cash_counter/?(\?.*)?$': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/cash_counter_manager/?(\?.*)?$': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/get_employee_counter_assignments/?(\?.*)?$': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/assign_employee_cash_counter/?(\?.*)?$': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/get_active_account_heads/?(\?.*)?$': 'HMS-P-CCGAH',
        r'^/_b_a_c_k_e_n_d/HMS/post_receipt_payments/?(\?.*)?$': 'HMS-P-CCPRP',
        r'^/_b_a_c_k_e_n_d/HMS/get_receipt_payments/?(\?.*)?$': 'HMS-P-CCGRP',
        r'^/_b_a_c_k_e_n_d/HMS/get_mainblock_pendingbills/?(\?.*)?$': 'HMS-P-CCGMPB',
        r'^/_b_a_c_k_e_n_d/HMS/update_mainblock_pendingbills/?(\?.*)?$': 'HMS-P-CCUPB',
        r'^/_b_a_c_k_e_n_d/HMS/shift_basis_accounts_report/?(\?.*)?$' : 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/bill_wise_report/?(\?.*)?$' : 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/get_return_bills/?(\?.*)?$' : 'HMS-P-CCGRB',
        r'^/_b_a_c_k_e_n_d/HMS/collectpayment_return_bills/?(\?.*)?$' : 'HMS-P-CCCRB',

        # Accounts Reports Dashboard
        r'^/_b_a_c_k_e_n_d/HMS/discharge-bills-report/?(\?.*)?$': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/advance-registration-report/?(\?.*)?$': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/get_shift_summary_report/?(\?.*)?$': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/bill-cancel-report/?(\?.*)?$': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/credit-card-report/?(\?.*)?$': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/cash-bills-report/?(\?.*)?$': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/date_wise_collection_summary_report/?(\?.*)?$': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/miscellaneous-payment-report/?(\?.*)?$': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/daily-cash-report/?(\?.*)?$': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/debit-bills-report/?(\?.*)?$': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/audit-report/?(\?.*)?$': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/sales-tax-register/?(\?.*)?$': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/stock-report-ip-op/?(\?.*)?$': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/SalesReturnReport/?(\?.*)?$': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/admission-vs-discharge-report/?(\?.*)?$': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/AdmissionVsDischargeReport/?(\?.*)?$': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/patient-advance-report/?(\?.*)?$': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/ip-advance-report/?(\?.*)?$': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/discount-bills-report/?(\?.*)?$': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/purchase-gst-report/?(\?.*)?$': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/op-pharmacy-sales-report/?(\?.*)?$': 'HMS-P-CCC',   
        r'^/_b_a_c_k_e_n_d/HMS/unified-accounts-report/?(\?.*)?$': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/master-accounts/.*$': 'HMS-P-CCC',
        r'^(/_b_a_c_k_e_n_d/HMS)?/consolidated-bill-analysis/?(\?.*)?$': 'HMS-P-CBA',

        #complaints and Tickets
        '/_b_a_c_k_e_n_d/HMS/complaints/': 'HMS-P-CTI',
        r'^/_b_a_c_k_e_n_d/HMS/complaints/hod-list/?(\\?.*)?$': 'HMS-P-CTI',
        r'^/_b_a_c_k_e_n_d/HMS/complaints/hod-departments(?:/[^/]+)*/?(\\?.*)?$': 'HMS-P-CCC',
        r'^/_b_a_c_k_e_n_d/HMS/complaints/admin/?(\\?.*)?$': 'HMS-P-CTIA',
        r'^/_b_a_c_k_e_n_d/HMS/complaints/admin-list/?(\\?.*)?$': 'HMS-P-CTIA',
        r'^/_b_a_c_k_e_n_d/HMS/complaints/(?P<pk>[^/]+)/?$': 'HMS-P-CTI',
        r'^/_b_a_c_k_e_n_d/HMS/complaints/(\\?.*)?$': 'HMS-P-CTI',

        # Company Secretary:

        '/_b_a_c_k_e_n_d/HMS/get_licence_master/': 'HMS-P-CSLM',
        r'/_b_a_c_k_e_n_d/HMS/licence_master_details/?(\\?.*)?$': 'HMS-P-CSLD',
        '/_b_a_c_k_e_n_d/HMS/get_incharge_list/': 'HMS-P-CSIL',
        r'/_b_a_c_k_e_n_d/HMS/licence_renewal/?(\\?.*)?$': 'HMS-P-CSLR',

    #    lab inventory:
     r'/_b_a_c_k_e_n_d/HMS/dealer_items/?(\\?.*)?$': 'HMS-P-LBDI',
     '/_b_a_c_k_e_n_d/HMS/raise_indent/': 'HMS-P-LBRI',

        
        # Vaccination Management & Reminders:
         r'^/_b_a_c_k_e_n_d/HMS/vaccination-masters/.*$': 'HMS-P-HVCC',
        r'^/_b_a_c_k_e_n_d/HMS/add-vaccination-master/.*$': 'HMS-P-HVCC',
        r'^/_b_a_c_k_e_n_d/HMS/update-vaccination-master/.*$': 'HMS-P-HVCC',
        r'^/_b_a_c_k_e_n_d/HMS/delete-vaccination-master/.*$': 'HMS-P-HVCC',
        r'^/_b_a_c_k_e_n_d/HMS/pending-vaccinations/.*$': 'HMS-P-HVCC',
        r'^/_b_a_c_k_e_n_d/HMS/today-vaccinations/.*$': 'HMS-P-HVCC',
        r'^/_b_a_c_k_e_n_d/HMS/patient-vaccination/.*$': 'HMS-P-HVCC',
        r'^/_b_a_c_k_e_n_d/HMS/save-patient-vaccination/.*$': 'HMS-P-HVCC',
        r'^/_b_a_c_k_e_n_d/HMS/send-vaccination-reminders/.*$': 'HMS-P-HVCC',
        r'^/_b_a_c_k_e_n_d/HMS/preview-vaccination-reminders/.*$': 'HMS-P-HVCC',


        # Master Health Checkup
            r'/_b_a_c_k_e_n_d/HMS/mhc_get_package/?(\\?.*)?$': 'HMS-P-MHPCK',
            r'/_b_a_c_k_e_n_d/HMS/mhc_save_details/?(\\?.*)?$': 'HMS-P-MHPSD',
            r'/_b_a_c_k_e_n_d/HMS/mhc_report/?(\\?.*)?$': 'HMS-P-MHCR',
            r'/_b_a_c_k_e_n_d/HMS/mhc_dashboard/?(\\?.*)?$': 'HMS-P-MHCD',
             r'/_b_a_c_k_e_n_d/HMS/getbilltype_mhc/?(\\?.*)?$': 'HMS-P-MHCD',
           r'/_b_a_c_k_e_n_d/HMS/MHCBillAnalysis/?(\\?.*)?$': 'HMS-P-MHCD',
            '/_b_a_c_k_e_n_d/HMS/mhc_source/': 'HMS-P-MHCS',

        # MRD (Medical Records Department)
        r'/_b_a_c_k_e_n_d/HMS/mrd/discharged-files/?(\\?.*)?$': 'HMS-P-MRD',
        r'/_b_a_c_k_e_n_d/HMS/mrd/update-status/?(\\?.*)?$': 'HMS-P-MRD',
        r'/_b_a_c_k_e_n_d/HMS/mrd/stats/?(\\?.*)?$': 'HMS-P-MRD',
        r'/_b_a_c_k_e_n_d/HMS/mrd/upload-pdf/?(\\?.*)?$': 'HMS-P-MRD',
        r'/_b_a_c_k_e_n_d/HMS/mrd/delete-pdf/?(\\?.*)?$': 'HMS-P-MRD',
        r'/_b_a_c_k_e_n_d/HMS/mrd/file/[^/]+/?(\\?.*)?$': 'HMS-P-MRD',

        # OP EMR

        #  Nursing
        r'/_b_a_c_k_e_n_d/HMS/OPEMR_get_billing_patient/?(\\?.*)?$': 'HMS-P-OPEMRGP',
        r'/_b_a_c_k_e_n_d/HMS/OPEMR_VitalEntry/?(\\?.*)?$': 'HMS-P-OPEMRVE',
        r'/_b_a_c_k_e_n_d/HMS/OPEMR_get_vital_history/?(\\?.*)?$': 'HMS-P-OPEMRVE',
        r'/_b_a_c_k_e_n_d/HMS/OPEMR_upload_vital_file/?(\\?.*)?$': 'HMS-P-OPEMRVE',
        r'/_b_a_c_k_e_n_d/HMS/OPEMR_get_vital_file/[^/]+/?(\\?.*)?$': 'HMS-P-OPEMRVE',
        r'/_b_a_c_k_e_n_d/HMS/OPEMR_delete_vital_file/[^/]+/?(\\?.*)?$': 'HMS-P-OPEMRVE',

        # OPDOCTOR
        '/_b_a_c_k_e_n_d/HMS/OPEMR_get_symptoms/': 'HMS-P-OPEMRGS',
        '/_b_a_c_k_e_n_d/HMS/OPEMR_get_diagnostics_tests/': 'HMS-P-OPEMRGD',
        '/_b_a_c_k_e_n_d/HMS/OPEMR_get_radiology_items/': 'HMS-P-OPEMRGD',
        r'/_b_a_c_k_e_n_d/HMS/OPEMR_get_radiology_items/?(\\?.*)?$': 'HMS-P-OPEMRGD',
        '/_b_a_c_k_e_n_d/HMS/OPEMR_get_medicines/': 'HMS-P-OPEMRGM',
        r'/_b_a_c_k_e_n_d/HMS/OPEMR_DoctorConsultation/?(\\?.*)?$': 'HMS-P-OPEMRDC',
        r'/_b_a_c_k_e_n_d/HMS/OPEMR_get_patient_lab_results/?(\\?.*)?$': 'HMS-P-OPEMRDC',
        r'/_b_a_c_k_e_n_d/HMS/OPEMR_get_patient_discharge_summaries/?(\\?.*)?$': 'HMS-P-OPEMRDC',
        '/_b_a_c_k_e_n_d/HMS/OPEMR_upload_vital_file/': 'HMS-P-OPEMRGS',
        '/_b_a_c_k_e_n_d/HMS/OPEMR_get_vital_file/': 'HMS-P-OPEMRGS',
        r'/_b_a_c_k_e_n_d/HMS/OPEMR_delete_vital_file/[^/]+/?(\\?.*)?$': 'HMS-P-OPEMRVE',
         '/_b_a_c_k_e_n_d/HMS/ OPEMR_get_referral_doctors/': 'HMS-P-OPEMRGS',
             '/_b_a_c_k_e_n_d/HMS/ OPEMR_Vitaldashboard/': 'HMS-P-OPEMRGS',
             '/_b_a_c_k_e_n_d/HMS/ OPEMR_patientlivetracking/': 'HMS-P-OPEMRPT',
             '/_b_a_c_k_e_n_d/HMS/ OPEMR_docotordashboard/': 'HMS-P-OPEMDD',

        # IP EMR
        r'^/_b_a_c_k_e_n_d/HMS/IPEMR_get_admitted_patients/?(\?.*)?$': 'HMS-P-IPEMR',
        r'^/_b_a_c_k_e_n_d/HMS/IPEMR_DoctorNotes/?(\?.*)?$': 'HMS-P-IPEMR',
        r'^/_b_a_c_k_e_n_d/HMS/IPEMR_DoctorNotes/(?P<note_id>[^/]+)/?$': 'HMS-P-IPEMR',
        r'^/_b_a_c_k_e_n_d/HMS/IPEMR_NursingNotes/?(\?.*)?$': 'HMS-P-IPEMR',
        r'^/_b_a_c_k_e_n_d/HMS/IPEMR_NursingNotes/(?P<note_id>[^/]+)/?$': 'HMS-P-IPEMR',
        r'^/_b_a_c_k_e_n_d/HMS/IPEMR_get_patient_summary/?(\?.*)?$': 'HMS-P-IPEMR',
        r'^/_b_a_c_k_e_n_d/HMS/IPEMR_patient_history/?(\?.*)?$': 'HMS-P-IPEMR',
        r'^/_b_a_c_k_e_n_d/HMS/IPEMR_doctor_dashboard_analytics/?(\?.*)?$': 'HMS-P-IPEMR',
        '/_b_a_c_k_e_n_d/HMS/OPEMR_get_referral_doctors': 'HMS-P-OPEMRD',
        r'/_b_a_c_k_e_n_d/HMS/OPEMR_get_Doctor_patient/?(\\?.*)?$': 'HMS-P-OPEMRGP',

         # shanmuga360
        '/_b_a_c_k_e_n_d/HMS/360_registration/'     : 'HMS-P-S360',
        '/_b_a_c_k_e_n_d/HMS/get_360_medicinelist/' : 'HMS-P-S360',
        '/_b_a_c_k_e_n_d/HMS/get_360_doctorlist/'   : 'HMS-P-S360',
        '/_b_a_c_k_e_n_d/HMS/get_360_testlist/'     : 'HMS-P-S360',
        r'^/_b_a_c_k_e_n_d/HMS/360_report/?(\?.*)?$': 'HMS-P-S360',
        '/_b_a_c_k_e_n_d/HMS/sample_collector/'     : 'HMS-P-S360',
       
        r'^/_b_a_c_k_e_n_d/HMS/get-all-outlets/?(\?.*)?$': 'HMS-P-WR',
        r'^/_b_a_c_k_e_n_d/HMS/ward-bill-types/?(\?.*)?$': 'HMS-P-WR',
        r'^/_b_a_c_k_e_n_d/HMS/get_nursing_station_pharmacy_stock/?(\?.*)?$': 'HMS-P-WR',
        '/_b_a_c_k_e_n_d/HMS/get_nursing_station_pharmacy_stock/': 'HMS-P-WR',
        r'^/_b_a_c_k_e_n_d/HMS/nursing_station_pharmacy_stock/?(\?.*)?$': 'HMS-P-WR',
        '/_b_a_c_k_e_n_d/HMS/nursing_station_pharmacy_stock/':'HMS-P-WR',
        r'^/_b_a_c_k_e_n_d/HMS/get_nursing_pharmacy_stock/?(\?.*)?$': 'HMS-P-WR',
        '/_b_a_c_k_e_n_d/HMS/get_nursing_pharmacy_stock/': 'HMS-P-WR',

        # Tanuh (Publicly accessible like QRScan / InPatientFeedback)
        r'/_b_a_c_k_e_n_d/HMS/tanuh_breast_cancer_screening/?(\?.*)?$'     : 'HMS-P-TBCS',
        r'/_b_a_c_k_e_n_d/HMS/tanuh_student_surveyor_registration/?(\?.*)?$'     : 'HMS-P-TSSR',

        # Chairman's Dashboard (Standalone Module)
        r'^(/_b_a_c_k_e_n_d/HMS)?/chairman/(home-snapshot|targets|dictionary|revenue|beds-flow|specialty|insurance|doctors|finance-ops|growth-board)/?(\?.*)?$': 'HMS-P-CDASH',
})

 

PAGE_ACTION_MAPPING = {
    'HMS-P-DBUDR': {
        'GET': 'R',
        'POST': 'R',
        'PATCH': 'R',
    },
    'xxx': {
        'DELETE':'RWD',
    },
}

GEN_ACTION_MAPPING = {
    'POST': 'RW',
    'PUT': 'RW',
    'PATCH': 'RW',
    'DELETE': 'RW',
    'GET': 'R',
}