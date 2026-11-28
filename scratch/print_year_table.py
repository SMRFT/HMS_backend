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

cursor = col.find({"created_date": {"$lt": datetime.datetime(2025, 1, 1)}}, {
    "mrp": 1, "Selling_Price": 1, "CGST_Percentage": 1, "SGST_Percentage": 1, "CGST_Amt": 1, "SGST_Amt": 1, "created_date": 1
})

data = defaultdict(lambda: defaultdict(int))

for d in cursor:
    cdate = d.get("created_date")
    year = cdate.year if isinstance(cdate, datetime.datetime) else (int(str(cdate)[:4]) if cdate and str(cdate)[:4].isdigit() else "Unknown")
    data[year]["total"] += 1
    
    mrp = to_f(d.get("mrp"))
    sp = to_f(d.get("Selling_Price"))
    c_pct = to_f(d.get("CGST_Percentage"))
    s_pct = to_f(d.get("SGST_Percentage"))
    c_amt = to_f(d.get("CGST_Amt"))
    
    tot_pct = c_pct + s_pct
    if c_pct == 0 and mrp <= 0: continue
    if c_pct == 0 and c_amt == 0: continue
    
    exp_inc = round((mrp / (1 + tot_pct / 100)) * (c_pct / 100), 2) if tot_pct > 0 else 0.0
    exp_dir = round(mrp * (c_pct / 100), 2)
    exp_sp = round(sp * (c_pct / 100), 2) if sp > 0 else -1
    
    tol = 0.05
    if abs(c_amt - exp_inc) <= tol:
        data[year]["inclusive"] += 1
    elif abs(c_amt - exp_dir) <= tol:
        data[year]["direct"] += 1
    elif abs(c_amt - exp_sp) <= tol:
        data[year]["discounted_sp"] += 1
    else:
        data[year]["hard_mismatch"] += 1

print("| Year | Total Records | Matches Tax-Inclusive MRP | Matches Direct MRP% | Mismatch vs Inclusive MRP | True Calculation Errors |")
print("| :---: | :---: | :---: | :---: | :---: | :---: |")

tot_all = 0
tot_inc = 0
tot_dir = 0
tot_mis_inc = 0
tot_hard = 0

for y in sorted(data.keys(), key=lambda x: str(x)):
    row = data[y]
    t = row["total"]
    inc = row["inclusive"]
    dr = row["direct"]
    dsp = row["discounted_sp"]
    hm = row["hard_mismatch"]
    mis_inc = dr + dsp + hm
    
    tot_all += t
    tot_inc += inc
    tot_dir += dr
    tot_mis_inc += mis_inc
    tot_hard += hm
    
    print(f"| **{y}** | {t:,} | {inc:,} | {dr:,} | **{mis_inc:,}** | **{hm:,}** |")

print("| :---: | :---: | :---: | :---: | :---: | :---: |")
print(f"| **Total** | **{tot_all:,}** | **{tot_inc:,}** | **{tot_dir:,}** | **{tot_mis_inc:,}** | **{tot_hard:,}** |")
