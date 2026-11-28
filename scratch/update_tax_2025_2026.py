import os, datetime, time
from pymongo import MongoClient, UpdateOne
from dotenv import load_dotenv
from collections import defaultdict

load_dotenv("/Users/parthibanmurugan/Desktop/Live Projects/HMS/HMS_backend/.env")
client = MongoClient(os.environ.get("GLOBAL_DB_HOST"))
db = client["HMS"]
col = db["hospital_pharmacystock"]

def to_f(v):
    if v is None: return 0.0
    try: return float(str(v))
    except: return 0.0

start_2025 = datetime.datetime(2025, 1, 1)

print(f"Scanning pharmacy_stock for 2025 and 2026 records (created_date >= {start_2025})...")
t0 = time.time()

cursor = col.find({"created_date": {"$gte": start_2025}}, {
    "stock_id": 1,
    "created_date": 1,
    "mrp": 1,
    "Selling_Price": 1,
    "CGST_Percentage": 1,
    "SGST_Percentage": 1,
    "CGST_Amt": 1,
    "SGST_Amt": 1
})

bulk_ops = []
by_year = defaultdict(int)
sample_updates = []

for d in cursor:
    mrp = to_f(d.get("mrp"))
    sp = to_f(d.get("Selling_Price"))
    c_pct = to_f(d.get("CGST_Percentage"))
    s_pct = to_f(d.get("SGST_Percentage"))
    c_amt = to_f(d.get("CGST_Amt"))
    s_amt = to_f(d.get("SGST_Amt"))
    tot_pct = c_pct + s_pct
    
    if tot_pct > 0 and mrp > 0:
        base = round(mrp / (1.0 + tot_pct / 100.0), 2)
        proper_c = round(base * (c_pct / 100.0), 2)
        proper_s = round(base * (s_pct / 100.0), 2)
    else:
        base = mrp
        proper_c = 0.0
        proper_s = 0.0
        
    set_fields = {}
    if abs(c_amt - proper_c) > 0.009:
        set_fields["CGST_Amt"] = proper_c
    if abs(s_amt - proper_s) > 0.009:
        set_fields["SGST_Amt"] = proper_s
    if (abs(sp - mrp) <= 0.01 or sp == 0 or sp > mrp) and base > 0 and abs(sp - base) > 0.009:
        set_fields["Selling_Price"] = base
        
    if set_fields:
        cdate = d.get("created_date")
        year = cdate.year if isinstance(cdate, datetime.datetime) else "Other"
        by_year[year] += 1
        
        if len(sample_updates) < 8:
            sample_updates.append({
                "stock_id": d.get("stock_id"),
                "year": year,
                "date": str(cdate)[:10],
                "mrp": mrp,
                "c_pct": c_pct,
                "old_cgst": c_amt,
                "new_cgst": proper_c,
                "old_sgst": s_amt,
                "new_sgst": proper_s,
                "old_sp": sp,
                "new_sp": set_fields.get("Selling_Price", sp)
            })
            
        bulk_ops.append(UpdateOne(
            {"_id": d["_id"]},
            {"$set": set_fields}
        ))

print(f"Total documents identified for update: {len(bulk_ops)} in {time.time() - t0:.2f}s")
for y in sorted(by_year.keys(), key=lambda x: str(x)):
    print(f"  Year {y}: {by_year[y]:,} records")

if bulk_ops:
    print(f"\nExecuting bulk updates in batches of 1,000...")
    batch_size = 1000
    total_modified = 0
    t_exec = time.time()
    
    for i in range(0, len(bulk_ops), batch_size):
        batch = bulk_ops[i:i + batch_size]
        res = col.bulk_write(batch, ordered=False)
        total_modified += res.modified_count
        print(f"  Batch {i // batch_size + 1}: Modified {res.modified_count} documents")
        
    print(f"Bulk update complete! Total modified: {total_modified:,} in {time.time() - t_exec:.2f}s")

# Verification
print("\n--- Verifying Updated Records in 2025 & 2026 ---")
remaining_cursor = col.find({"created_date": {"$gte": start_2025}}, {
    "stock_id": 1, "mrp": 1, "CGST_Percentage": 1, "SGST_Percentage": 1, "CGST_Amt": 1, "SGST_Amt": 1
})

remaining_mismatches = 0
for d in remaining_cursor:
    mrp = to_f(d.get("mrp"))
    c_pct = to_f(d.get("CGST_Percentage"))
    s_pct = to_f(d.get("SGST_Percentage"))
    c_amt = to_f(d.get("CGST_Amt"))
    s_amt = to_f(d.get("SGST_Amt"))
    tot_pct = c_pct + s_pct
    
    if tot_pct > 0 and mrp > 0:
        base = round(mrp / (1.0 + tot_pct / 100.0), 2)
        proper_c = round(base * (c_pct / 100.0), 2)
        proper_s = round(base * (s_pct / 100.0), 2)
    else:
        proper_c = 0.0
        proper_s = 0.0
        
    if abs(c_amt - proper_c) > 0.01 or abs(s_amt - proper_s) > 0.01:
        remaining_mismatches += 1

print(f"Remaining tax mismatches in 2025 & 2026: {remaining_mismatches}")
