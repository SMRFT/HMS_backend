import os, sys, json
sys.path.append(r'E:\HMS\HMS_backend')
os.chdir(r'E:\HMS\HMS_backend')
os.environ['ENV_CLASSIFICATION'] = 'test'
os.environ['PERMISSIONS_FILE'] = r'E:\HMS\HMS_backend\hospital\auth\permissions_map.py'
from dotenv import load_dotenv
load_dotenv(override=True)
import manage
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'shanmugahospital_backend.settings-test')
import django
django.setup()
from hospital.Views.inventory import get_hms_db
client, db = get_hms_db()

grns = list(db['hospital_grn'].find().sort('created_date', -1).limit(10))
for g in grns:
    items = g.get('items', [])
    if isinstance(items, str):
        items = json.loads(items)
    for it in items[:1]:
        print('GRN:', g.get('grn_number'), 'Inv:', g.get('invoice_no'))
        print('  Keys in item:', list(it.keys()))
        print('  packing:', it.get('packing'), 'unit:', it.get('unit'), 'quantity:', it.get('quantity'), 'qty:', it.get('qty'))
        print('  packing_price:', it.get('packing_price'), 'unit_price:', it.get('unit_price'), 'rate:', it.get('rate'))
        print('  mrp:', it.get('mrp'), 'pack_mrp:', it.get('pack_mrp'))
        print('  p_cost:', it.get('purchase_cost'), 'p_cost_disp:', it.get('purchase_cost_display'))
