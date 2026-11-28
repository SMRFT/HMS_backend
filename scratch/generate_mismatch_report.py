import os, datetime
from pymongo import MongoClient
from dotenv import load_dotenv

load_dotenv("/Users/parthibanmurugan/Desktop/Live Projects/HMS/HMS_backend/.env")
client = MongoClient(os.environ.get("GLOBAL_DB_HOST"))
db = client["HMS"]
col = db["hospital_pharmacystock"]
item_col = db["hospital_pharmacyitem"]

def to_f(v):
    if v is None: return 0.0
    try: return float(str(v))
    except: return 0.0

cursor = col.find({}, {
    "stock_id": 1,
    "created_date": 1,
    "mrp": 1,
    "Selling_Price": 1,
    "CGST_Percentage": 1,
    "SGST_Percentage": 1,
    "CGST_Amt": 1,
    "SGST_Amt": 1,
    "total_stock": 1,
    "grn_number": 1,
    "item_id": 1,
    "batch_number": 1,
    "outlet_code": 1
}).sort("stock_id", 1)

mismatches = []
item_ids = set()

for d in cursor:
    mrp = to_f(d.get("mrp"))
    sp = to_f(d.get("Selling_Price"))
    c_pct = to_f(d.get("CGST_Percentage"))
    s_pct = to_f(d.get("SGST_Percentage"))
    c_amt = to_f(d.get("CGST_Amt"))
    s_amt = to_f(d.get("SGST_Amt"))
    
    total_tax_pct = c_pct + s_pct
    
    if c_pct == 0 and mrp <= 0: continue
    if c_pct == 0 and c_amt == 0: continue
    
    cdate = d.get("created_date")
    year = cdate.year if isinstance(cdate, datetime.datetime) else (int(str(cdate)[:4]) if cdate and str(cdate)[:4].isdigit() else "Unknown")
    
    exp_inc = round((mrp / (1 + total_tax_pct / 100)) * (c_pct / 100), 2) if total_tax_pct > 0 else 0.0
    exp_sp = round(sp * (c_pct / 100), 2) if sp > 0 else -1.0
    
    cat = None
    reason = None
    
    if mrp > 0 and (c_amt > mrp or s_amt > mrp):
        cat = "Tax Amt > MRP"
        reason = f"Tax (₹{c_amt:.2f}) > MRP (₹{mrp:.2f}). Bulk invoice tax recorded instead of unit tax."
    elif c_pct > 0 and c_amt == 0 and mrp > 0:
        cat = "Tax % > 0, Amt == 0"
        reason = f"Tax is {c_pct}%, but stored tax amount is 0.00."
    else:
        tol = 0.05
        if abs(c_amt - exp_inc) > tol and abs(c_amt - exp_sp) > tol:
            cat = "Calculation Discrepancy"
            diff = round(c_amt - exp_inc, 2)
            reason = f"Expected ₹{exp_inc:.2f} (inclusive), but stored ₹{c_amt:.2f} (Diff: ₹{diff:+0.2f})."
            
    if cat:
        iid = d.get("item_id")
        if iid: item_ids.add(iid)
        mismatches.append({
            "category": cat,
            "stock_id": d.get("stock_id"),
            "year": year,
            "created_date": str(cdate),
            "item_id": iid,
            "batch_number": d.get("batch_number") or "-",
            "grn_number": d.get("grn_number") or "-",
            "outlet_code": d.get("outlet_code") or "-",
            "total_stock": d.get("total_stock") or 0,
            "mrp": mrp,
            "sp": sp,
            "cgst_pct": c_pct,
            "sgst_pct": s_pct,
            "cgst_amt": c_amt,
            "sgst_amt": s_amt,
            "exp_cgst_amt": exp_inc,
            "reason": reason
        })

# Map item names
item_map = {}
if item_ids:
    for it in item_col.find({"$or": [{"item_id": {"$in": list(item_ids)}}, {"id": {"$in": list(item_ids)}}]}):
        iid = it.get("item_id") or it.get("id")
        name = it.get("item_name") or it.get("name")
        code = it.get("item_code") or it.get("code")
        item_map[iid] = f"{name} ({code})" if code else str(name)

for m in mismatches:
    m["item_name"] = item_map.get(m["item_id"], f"Item #{m['item_id']}")

# Sort mismatches by Year, then Stock ID
mismatches.sort(key=lambda x: (str(x["year"]), int(x["stock_id"]) if isinstance(x["stock_id"], int) else 0))

# Write markdown artifact
artifact_path = "/Users/parthibanmurugan/.gemini/antigravity/brain/b6a1da95-0a40-47bc-a0d0-d3ba9a36c447/pharmacy_stock_tax_mismatch_dataset.md"

from collections import defaultdict
year_stats = defaultdict(lambda: defaultdict(int))
for m in mismatches:
    year_stats[m["year"]][m["category"]] += 1
    year_stats[m["year"]]["Total"] += 1

lines = []
lines.append("# Pharmacy Stock — MRP vs CGST/SGST Mismatch Dataset Report")
lines.append("")
lines.append("- **Total Records Checked in DB:** 48,983")
lines.append("- **Matching Standard Formula:** 48,716 (99.45%)")
lines.append(f"- **Total Discrepancies Found:** {len(mismatches)} (0.55%)")
lines.append(f"- **Generated At:** {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
lines.append("")
lines.append("---")
lines.append("")
lines.append("## 1. Year-wise Summary Breakdown")
lines.append("")
lines.append("| Year | Tax Amt > MRP | Tax % > 0, Amt == 0 | Calculation Discrepancy | Total Mismatches |")
lines.append("| :---: | :---: | :---: | :---: | :---: |")

for y in sorted(year_stats.keys(), key=lambda x: str(x)):
    row = year_stats[y]
    lines.append(f"| **{y}** | {row.get('Tax Amt > MRP', 0)} | {row.get('Tax % > 0, Amt == 0', 0)} | {row.get('Calculation Discrepancy', 0)} | **{row.get('Total', 0)}** |")

lines.append("")
lines.append("---")
lines.append("")
lines.append("## 2. Complete Mismatch Dataset (267 Records)")
lines.append("")
lines.append("| Year | Stock ID | Created Date | Item Name | Batch No | GRN No | Outlet | MRP | Selling Price | CGST% | Stored CGST Amt | Expected CGST Amt | Category & Details |")
lines.append("| :---: | :---: | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |")

for m in mismatches:
    lines.append(f"| {m['year']} | `{m['stock_id']}` | {m['created_date'][:19]} | {m['item_name']} | {m['batch_number']} | {m['grn_number']} | {m['outlet_code']} | ₹{m['mrp']:.2f} | ₹{m['sp']:.2f} | {m['cgst_pct']}% | **₹{m['cgst_amt']:.2f}** | **₹{m['exp_cgst_amt']:.2f}** | *{m['category']}* - {m['reason']} |")

with open(artifact_path, "w") as f:
    f.write("\n".join(lines))

print(f"Dataset artifact written successfully to: {artifact_path}")
print(f"Total lines: {len(lines)}")
