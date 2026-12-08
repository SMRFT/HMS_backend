import os, datetime
from pymongo import MongoClient
from dotenv import load_dotenv
from collections import defaultdict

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
    "stock_id": 1, "item_id": 1, "batch_number": 1, "outlet_code": 1, "created_date": 1,
    "total_stock": 1, "sold_quantity": 1, "blocked_quantity": 1,
    "transferred_out_quantity": 1, "grn_return_quantity": 1, "sales_return_quantity": 1
}).sort("stock_id", 1)

mismatches = []
item_ids = set()

for d in cursor:
    tot = to_f(d.get("total_stock"))
    sold = to_f(d.get("sold_quantity"))
    blk = to_f(d.get("blocked_quantity"))
    trf = to_f(d.get("transferred_out_quantity"))
    grn_ret = to_f(d.get("grn_return_quantity"))
    sls_ret = to_f(d.get("sales_return_quantity"))

    avail = round(tot - blk - trf - grn_ret + sls_ret, 4)

    reasons = []
    if avail < -0.001:
        reasons.append("Negative Available Stock")
    if blk > tot:
        reasons.append("blocked > total_stock")
    if sold > tot:
        reasons.append("sold > total_stock")
    if trf > tot:
        reasons.append("transferred > total_stock")

    if reasons:
        iid = d.get("item_id")
        if iid is not None:
            item_ids.add(iid)
        mismatches.append({
            "stock_id": d.get("stock_id"),
            "item_id": iid,
            "batch": d.get("batch_number") or "-",
            "outlet": d.get("outlet_code") or "-",
            "created_date": str(d.get("created_date") or "")[:10],
            "tot": tot,
            "sold": sold,
            "blk": blk,
            "trf": trf,
            "grn_ret": grn_ret,
            "sls_ret": sls_ret,
            "avail": avail,
            "reasons": ", ".join(reasons)
        })

item_map = {}
if item_ids:
    for it in item_col.find({"$or": [{"item_id": {"$in": list(item_ids)}}, {"id": {"$in": list(item_ids)}}]}, {"item_id": 1, "id": 1, "item_name": 1, "name": 1}):
        iid = it.get("item_id") or it.get("id")
        item_map[iid] = it.get("item_name") or it.get("name") or f"Item #{iid}"

artifact_path = "/Users/parthibanmurugan/.gemini/antigravity/brain/b6a1da95-0a40-47bc-a0d0-d3ba9a36c447/pharmacy_stock_quantity_mismatch_report.md"

neg_count = sum(1 for m in mismatches if m["avail"] < -0.001)
other_count = len(mismatches) - neg_count

lines = [
    "# Pharmacy Stock — Quantity & Available Stock Mismatch Report",
    "",
    f"- **Generated At:** {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
    f"- **Formula:** `available_stock = total_stock - blocked_quantity - transferred_out_quantity - grn_return_quantity + sales_return_quantity`",
    f"- **Negative Available Stock (`< 0`):** {neg_count}",
    f"- **Non-negative Available Stock, but `blocked`/`sold`/`transferred` > `total_stock`:** {other_count}",
    f"- **Total Mismatched Documents:** {len(mismatches)}",
    "",
    "---",
    "",
    "| # | Stock ID | Outlet | Created | Item Name | Batch | Total | Sold | Blocked | Transferred | GRN Ret | Sales Ret | Available | Reason |",
    "| :-: | :---: | :---: | :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |"
]

for idx, m in enumerate(mismatches, 1):
    iname = item_map.get(m["item_id"], f"Item #{m['item_id']}")
    lines.append(
        f"| {idx} | `{m['stock_id']}` | {m['outlet']} | {m['created_date']} | {iname} | {m['batch']} | "
        f"{m['tot']:g} | {m['sold']:g} | {m['blk']:g} | {m['trf']:g} | {m['grn_ret']:g} | {m['sls_ret']:g} | "
        f"**{m['avail']:g}** | {m['reasons']} |"
    )

with open(artifact_path, "w") as f:
    f.write("\n".join(lines))

print(f"Wrote {len(mismatches)} mismatches to {artifact_path}")
