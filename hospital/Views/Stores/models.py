from django.db import models
from django.utils.timezone import now
from django.utils import timezone
from ...models import AuditModel


class ItemMaster(AuditModel):
    item_id = models.CharField(max_length=50,primary_key=True)
    itemName = models.CharField(max_length=255)
    group = models.CharField(max_length=100, null=True, blank=True)
    group_type = models.CharField(max_length=50, null=True, blank=True)
    category = models.CharField(max_length=100, null=True, blank=True)
    department = models.CharField(max_length=50, null=True, blank=True)
    hsn = models.CharField(max_length=20, blank=True, null=True)
    stockReorderLevel = models.CharField(max_length=100, null=True, blank=True)
    supplier = models.CharField(max_length=255, null=True, blank=True)
    manufacturer = models.CharField(max_length=255, null=True, blank=True)
    total_quantity = models.IntegerField(default=0)
    approved_quantity = models.IntegerField(default=0)
    opening_stock = models.DecimalField(max_digits=15, decimal_places=2, default=0.00, null=True, blank=True)
    VED_CHOICES = [
        ('V', 'Vital'),
        ('E', 'Essential'),
        ('D', 'Desirable'),
    ]
    ABC_CHOICES = [
        ('A', 'A - High Value'),
        ('B', 'B - Medium Value'),
        ('C', 'C - Low Value'),
    ]
    rack_no = models.CharField(max_length=50, null=True, blank=True)
    shelf_no = models.CharField(max_length=50, null=True, blank=True)
    bin_no = models.CharField(max_length=50, null=True, blank=True)
    barcode = models.CharField(max_length=100, null=True, blank=True)
    unit_price = models.DecimalField(max_digits=15, decimal_places=2, default=0.00)
    ved_category = models.CharField(max_length=10, choices=VED_CHOICES, default='D')
    abc_category = models.CharField(max_length=10, choices=ABC_CHOICES, default='C', null=True, blank=True)
    is_VM = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return self.itemName

    def save(self, *args, **kwargs):
        for field in self._meta.fields:
            if field.get_internal_type() == 'DecimalField':
                val = getattr(self, field.name, None)
                if hasattr(val, 'to_decimal'):
                    setattr(self, field.name, val.to_decimal())
        if self.pk:  # If updating existing record
            self.lastmodified_date = timezone.now()
        super().save(*args, **kwargs)

class Department(AuditModel):
    department_id = models.CharField(max_length=50,primary_key=True)
    department_name = models.CharField(max_length=255)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return self.department_name

class Group(AuditModel):
    group_id = models.CharField(max_length=50,primary_key=True)
    group_name = models.CharField(max_length=255)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return self.group_name

class Category(AuditModel):
    category_id = models.CharField(max_length=50,primary_key=True)
    category_name = models.CharField(max_length=255)
    group = models.CharField(max_length=100, null=True, blank=True)
    group_type = models.CharField(max_length=50, null=True, blank=True)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return self.category_name

class GroupType(AuditModel):
    group_type_id = models.CharField(max_length=50,primary_key=True)
    group_type_name = models.CharField(max_length=255)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return self.group_type_name

class Rack(AuditModel):
    rack_id = models.CharField(max_length=50, primary_key=True)
    rack_name = models.CharField(max_length=255)
    description = models.CharField(max_length=255, null=True, blank=True)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return f"{self.rack_name} ({self.rack_id})"

class Shelf(AuditModel):
    shelf_id = models.CharField(max_length=50, primary_key=True)
    shelf_name = models.CharField(max_length=255)
    rack_id = models.CharField(max_length=50, null=True, blank=True)
    description = models.CharField(max_length=255, null=True, blank=True)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return f"{self.shelf_name} ({self.shelf_id})"

from djongo import models as djongo_models

class storesGRN(AuditModel):

    grn_number = models.CharField(max_length=50, unique=True, primary_key=True)
    is_active = models.BooleanField(default=True)
    # Import djongo models to bypass the Django JSONField stringification issue
    payment_status = djongo_models.JSONField(default=list, blank=True)

    total_amount_paid = models.DecimalField(max_digits=15, decimal_places=2, default=0)

    purchase_category = models.CharField(max_length=50,null=True,blank=True)
    department = models.CharField(max_length=100, null=True, blank=True)

    vendor_id = models.CharField(max_length=255, blank=True, null=True)

    date = models.DateField()

    invoice_no = models.CharField(max_length=100)
    invoice_date = models.DateField()

    credit_period = models.CharField(max_length=50, blank=True, null=True)
    due_date = models.DateField(blank=True, null=True)

    payment_mode = models.CharField(max_length=50, blank=True, null=True)

    items = djongo_models.JSONField(default=list, blank=True)

    non_taxable_amount = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    taxable_amount = models.DecimalField(max_digits=20, decimal_places=2, default=0)

    tax_paid_to_supplier = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    local_tax = models.DecimalField(max_digits=20, decimal_places=2, default=0)

    remarks = models.TextField(blank=True, null=True)

    cgst = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    sgst = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    igst = models.DecimalField(max_digits=20, decimal_places=2, default=0)

    cess = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    central_sales_tax = models.DecimalField(max_digits=20, decimal_places=2, default=0)

    round_amount = models.DecimalField(max_digits=20, decimal_places=2, default=0)

    total_amount = models.DecimalField(max_digits=20, decimal_places=2, default=0)

    tax_on_free_items = models.DecimalField(max_digits=20, decimal_places=2, default=0)

    total_discount = models.DecimalField(max_digits=20, decimal_places=2, default=0)

    net_invoice_amount = models.DecimalField(max_digits=20, decimal_places=2, default=0)

    quotation_rate = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    courier_transport_charge = models.DecimalField(max_digits=20, decimal_places=2, default=0)     
    is_approved = models.BooleanField(default=False)    
    
    # Cancellation tracking
    is_cancelled = models.BooleanField(default=False)
    cancellation_remarks = models.TextField(blank=True, null=True)
    cancelled_by = models.CharField(max_length=100, blank=True, null=True)
    cancelled_date = models.DateTimeField(blank=True, null=True)
    
    def __str__(self):
        return f"{self.grn_number} - {self.vendor_id or ''}"    

class storesIntent(AuditModel):
    intent_id = models.CharField(max_length=50,primary_key=True)
    is_active = models.BooleanField(default=True)
    date = models.DateField()
    items = djongo_models.JSONField(default=list, blank=True)
    department = models.CharField(max_length=50,null=True,blank=True)
    nursing_station = models.CharField(max_length=150,null=True,blank=True)
    nursing_station_id = models.CharField(max_length=50,null=True,blank=True)
    is_approved = models.BooleanField(default=False)
    is_hod_approved = models.BooleanField(default=False)
    hod_status = models.CharField(max_length=50, default='Pending', null=True, blank=True)
    hod_approved_by = models.CharField(max_length=100, null=True, blank=True)
    hod_approved_date = models.DateTimeField(null=True, blank=True)
    hod_remarks = models.TextField(null=True, blank=True)

    def __str__(self):
        return f"{self.intent_id} - {self.date}"    


class cathlabIntent(AuditModel):
    intent_id = models.CharField(max_length=50, primary_key=True)
    ipnumber = models.CharField(max_length=50, null=True, blank=True, default='')
    patient_name = models.CharField(max_length=255, null=True, blank=True, default='')
    uhid = models.CharField(max_length=50, null=True, blank=True, default='')
    is_active = models.BooleanField(default=True)
    date = models.DateField()
    items = djongo_models.JSONField(default=list, blank=True)
    department = models.CharField(max_length=50, default='DEPT027', null=True, blank=True)
    is_approved = models.BooleanField(default=True)
    is_billed = models.BooleanField(default=False)
    is_hod_approved = models.BooleanField(default=True)
    hod_status = models.CharField(max_length=50, default='Approved', null=True, blank=True)
    hod_approved_by = models.CharField(max_length=100, null=True, blank=True)
    hod_approved_date = models.DateTimeField(null=True, blank=True)
    hod_remarks = models.TextField(null=True, blank=True)

    class Meta:
        db_table = "hospital_cathlabintent"

    def __str__(self):
        return f"{self.intent_id} - {self.ipnumber or ''}"    


class StoresIntentDepartmentApproval(AuditModel):
    employee_id = models.CharField(max_length=100, unique=True)
    departments = models.JSONField(default=list, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "hospital_storesintentdepartmentapproval"
        ordering = ["-created_date"]

    def __str__(self):
        return f"{self.employee_id} - {len(self.departments or [])} departments"



from django.db import models

class Stores_LabApprovedItem(AuditModel):
    item_id = models.CharField(max_length=50,primary_key=True)
    name = models.CharField(max_length=255)
    date = models.DateTimeField(default=now)
    hsn = models.CharField(max_length=50, null=True, blank=True)
    quantity = models.IntegerField()
    used_qty = models.IntegerField(null=True, blank=True, default=None)

    def __str__(self):
        return f"{self.name} ({self.item_id})"


class Stores_LabUsedQtyDetail(AuditModel):
    """Daily usage record per date, storing an array of items used on that date."""
    date = models.DateTimeField(max_length=50, primary_key=True)  # Format: YYYY-MM-DD
    items = djongo_models.JSONField(default=list, blank=True)  # [{"item_id": "...", "name": "...", "used_qty": n, "hsn": "..."}, ...]

    def __str__(self):
        return f"{self.date} — {len(self.items)} items"


class GeneralStoreVendor(AuditModel):
    VENDOR_TYPE_CHOICES = [
        ('SUPPLIER', 'Supplier'),
        ('MANUFACTURER', 'Manufacturer'),
        ('BOTH', 'Both'),
    ]

    vendor_id = models.CharField(max_length=50, unique=True, primary_key=True)
    vendor_type = models.CharField(max_length=50, choices=VENDOR_TYPE_CHOICES)
    name = models.CharField(max_length=255)
    address_line1 = models.CharField(max_length=255, null=True, blank=True)
    address_line2 = models.CharField(max_length=255, null=True, blank=True)
    city = models.CharField(max_length=100, null=True, blank=True)
    state = models.CharField(max_length=100, null=True, blank=True)
    pincode = models.CharField(max_length=20, null=True, blank=True)

    # Contact Information
    contact_person = models.CharField(max_length=255, null=True, blank=True)
    phone = models.CharField(max_length=30, null=True, blank=True)
    email = models.EmailField(max_length=255, null=True, blank=True)

    # Additional Fields
    gstin = models.CharField(max_length=50, null=True, blank=True)
    payment_terms = models.CharField(max_length=50, null=True, blank=True)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return f"{self.vendor_id} - {self.name}"


class VendingMachineSale(AuditModel):
    sale_id = models.CharField(max_length=50, primary_key=True)
    item_id = models.CharField(max_length=50, null=True, blank=True)
    product_name = models.CharField(max_length=255)
    brand_id = models.CharField(max_length=100, null=True, blank=True)
    brand_name = models.CharField(max_length=255, null=True, blank=True)
    category_id = models.CharField(max_length=100, null=True, blank=True)
    category_name = models.CharField(max_length=255, null=True, blank=True)
    unit_price = models.DecimalField(max_digits=15, decimal_places=2, default=0.00)
    quantity_sold = models.IntegerField(default=1)
    total_sales_amount = models.DecimalField(max_digits=15, decimal_places=2, default=0.00)
    date = models.DateField(default=now)
    image_link = models.CharField(max_length=500, null=True, blank=True)
    excel_product_id = models.CharField(max_length=100, null=True, blank=True)
    source = models.CharField(max_length=50, default='MANUAL')
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return f"{self.product_name} - Qty: {self.quantity_sold} - {self.date}"


class StoresPurchaseOrder(AuditModel):
    po_number = models.CharField(max_length=50, unique=True, primary_key=True)
    vendor_id = models.CharField(max_length=255, blank=True, null=True)
    vendor_name = models.CharField(max_length=255, blank=True, null=True)
    po_date = models.DateField(default=now)
    expected_delivery_date = models.DateField(blank=True, null=True)
    quotation_ref_no = models.CharField(max_length=255, blank=True, null=True)
    subject = models.TextField(blank=True, null=True)
    payment_terms = models.CharField(max_length=100, blank=True, null=True)
    shipping_address = models.TextField(blank=True, null=True)
    billing_address = models.TextField(blank=True, null=True)
    terms_and_conditions = models.TextField(blank=True, null=True)
    items = djongo_models.JSONField(default=list, blank=True)
    subtotal = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    tax_amount = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    discount_amount = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    round_amount = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    total_amount = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    advance_percent = models.DecimalField(max_digits=7, decimal_places=2, default=0)
    advance_amount = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    status = models.CharField(max_length=50, default='APPROVED') # DRAFT, APPROVED, SENT, RECEIVED, CANCELLED
    remarks = models.TextField(blank=True, null=True)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return f"PO: {self.po_number} - {self.vendor_name or self.vendor_id}"


class StoresPurchaseReturn(AuditModel):
    return_id = models.CharField(max_length=50, unique=True, primary_key=True)
    grn_number = models.CharField(max_length=50, blank=True, null=True)
    return_invoice_no = models.CharField(max_length=100, blank=True, null=True)
    department = models.CharField(max_length=50, blank=True, null=True)
    department_name = models.CharField(max_length=255, blank=True, null=True)
    vendor_id = models.CharField(max_length=255, blank=True, null=True)
    vendor_name = models.CharField(max_length=255, blank=True, null=True)
    return_date = models.DateField(default=now)
    return_reason = models.CharField(max_length=100, default='DAMAGED') # DAMAGED, EXPIRED, EXCESS, QUALITY_REJECTED, OTHER
    debit_note_no = models.CharField(max_length=50, blank=True, null=True)
    items = djongo_models.JSONField(default=list, blank=True)
    total_return_amount = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    status = models.CharField(max_length=50, default='PENDING') # PENDING, APPROVED, COMPLETED
    is_approved = models.BooleanField(default=False)
    approved_by = models.CharField(max_length=255, blank=True, null=True)
    approved_date = models.DateTimeField(blank=True, null=True)
    remarks = models.TextField(blank=True, null=True)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return f"Return: {self.return_id} (GRN: {self.grn_number})"


class StoresIndentReturn(AuditModel):
    return_id = models.CharField(max_length=50, unique=True, primary_key=True)
    intent_id = models.CharField(max_length=50, blank=True, null=True)
    department = models.CharField(max_length=50, blank=True, null=True)
    department_name = models.CharField(max_length=255, blank=True, null=True)
    return_date = models.DateField(default=now)
    return_reason = models.CharField(max_length=100, default='EXCESS') # EXCESS, DAMAGED, EXPIRED, NOT_REQUIRED, OTHER
    items = djongo_models.JSONField(default=list, blank=True)
    total_returned_qty = models.IntegerField(default=0)
    total_returned_value = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    status = models.CharField(max_length=50, default='Pending') # Pending, Approved, Rejected
    approved_by = models.CharField(max_length=255, blank=True, null=True)
    approved_date = models.DateTimeField(blank=True, null=True)
    rejection_reason = models.TextField(blank=True, null=True)
    remarks = models.TextField(blank=True, null=True)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return f"IndentReturn: {self.return_id} (Intent: {self.intent_id})"


class ItemOpeningStockLog(AuditModel):
    log_id = models.CharField(max_length=50, primary_key=True)
    item_id = models.CharField(max_length=50)
    item_name = models.CharField(max_length=255, null=True, blank=True)
    opening_stock = models.DecimalField(max_digits=15, decimal_places=2, default=0.00)
    previous_opening_stock = models.DecimalField(max_digits=15, decimal_places=2, default=0.00, null=True, blank=True)
    remark = models.TextField(null=True, blank=True)
    department = models.CharField(max_length=50, null=True, blank=True)
    department_name = models.CharField(max_length=255, null=True, blank=True)
    group = models.CharField(max_length=100, null=True, blank=True)
    category = models.CharField(max_length=100, null=True, blank=True)
    action_type = models.CharField(max_length=50, default='INITIAL') # INITIAL, UPDATE
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['-created_date']

    def __str__(self):
        return f"{self.log_id} - {self.item_id}: {self.opening_stock}"


class LabItemRequirement(AuditModel):
    request_id = models.CharField(max_length=50, primary_key=True)
    date = models.CharField(max_length=20)
    department = models.CharField(max_length=50, default='DEPT002')
    items = djongo_models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=50, default='Pending')
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['-created_date']

    def __str__(self):
        return f"{self.request_id} ({self.department})"
