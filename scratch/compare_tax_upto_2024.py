import os, datetime
from pymongo import MongoClient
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

cursor = col.find({
    "created_date": {"$lt": datetime.datetime(2025, 1, 1)}
}, {
    "stock_id": 1,
    "created_date": 1,
    "mrp": 1,
    "CGST_Percentage": 1,
    "SGST_Percentage": 1,
    "CGST_Amt": 1,
    "SGST_Amt": 1
})

total_by_year = defaultdict(int)
mismatch_exclusive_by_year = defaultdict(int) # does not match MRP * %
mismatch_inclusive_by_year = defaultdict(int) # does not match (MRP / (1+rate)) * %
mismatch_neither_by_year = defaultdict(int)   # does not match EITHER formula

for d in cursor:
    cdate = d.get("created_date")
    year = cdate.year if isinstance(cdate, datetime.datetime) else (int(str(cdate)[:4]) if cdate and str(cdate)[:4].isdigit() else "Unknown")
    total_by_year[year] += 1
    
    mrp = to_f(d.get("mrp"))
    c_pct = to_f(d.get("CGST_Percentage"))
    s_pct = to_f(d.get("SGST_Percentage"))
    c_amt = to_f(d.get("CGST_Amt"))
    s_amt = to_f(d.get("SGST_Amt"))
    
    if c_pct == 0 and mrp <= 0: continue
    if c_pct == 0 and c_amt == 0: continue
    
    tot_pct = c_pct + s_pct
    tol = 0.05
    
    # Formula 1: Direct percentage of MRP (mrp * pct / 100)
    exp_direct = round(mrp * (c_pct / 100), 2)
    matches_direct = abs(c_amt - exp_direct) <= tol
    
    # Formula 2: Tax inclusive in MRP ((mrp / (1 + tot_pct/100)) * (c_pct/100))
    exp_inc = round((mrp / (1 + tot_pct / 100)) * (c_pct / 100), 2) if tot_pct > 0 else 0.0
    matches_inc = abs(c_amt - exp_inc) <= tol
    
    if not matches_direct:
        mismatch_exclusive_by_year[year] += 1
    if not matches_inc:
        mismatch_inclusive_by_year[year] += 1
    if not matches_direct and not matches_inc:
        mismatch_neither_by_year[year] += 1

print(f"{'Year':<8} | {'Total Records':<14} | {'Mismatch Direct (MRP * %)':<26} | {'Mismatch Inclusive':<20} | {'True Mismatches (Neither)':<26}")
print("-" * 105)

tot_recs = 0
tot_mis_dir = 0
tot_mis_inc = 0
tot_mis_neither = 0

for y in sorted(total_by_year.keys(), key=lambda x: str(x)):
    t = total_by_year[y]
    md = mismatch_exclusive_by_year[y]
    mi = mismatch_inclusive_by_year[y]
    mn = mismatch_neither_by_year[y]
    tot_recs += t
    tot_mis_dir += md
    tot_mis_inc += mi
    tot_mis_neither += mn
    print(f"{str(y):<8} | {t:<14,d} | {md:<26,d} | {mi:<20,d} | {mn:<26,d}")

print("-" * 105)
print(f"{'Total':<8} | {tot_recs:<14,d} | {tot_mis_dir:<26,d} | {tot_mis_inc:<20,d} | {tot_mis_neither:<26,d}")
