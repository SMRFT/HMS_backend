import os, time
from collections import defaultdict
from pymongo import MongoClient, UpdateOne, DeleteMany
from dotenv import load_dotenv

load_dotenv("/Users/parthibanmurugan/Desktop/Live Projects/HMS/HMS_backend/.env")
client = MongoClient(os.environ.get("GLOBAL_DB_HOST"))
db = client["HMS"]
col = db["hospital_pharmacystock"]

def to_f(v):
    if v is None: return 0.0
    try: return float(str(v))
    except: return 0.0

def to_num(v):
    v = round(v, 4)
    return int(v) if v.is_integer() else v

t0 = time.time()
total_before = col.count_documents({})
print(f"Total documents before merge: {total_before}")

groups = defaultdict(list)
cursor = col.find({}, {
    "stock_id": 1, "item_id": 1, "batch_number": 1, "outlet_code": 1,
    "total_stock": 1, "sold_quantity": 1, "transferred_out_quantity": 1,
    "grn_return_quantity": 1, "sales_return_quantity": 1, "blocked_quantity": 1
})

for d in cursor:
    key = (
        str(d.get("item_id") if d.get("item_id") is not None else ""),
        str(d.get("batch_number") if d.get("batch_number") is not None else "").strip(),
        str(d.get("outlet_code") if d.get("outlet_code") is not None else "").strip(),
    )
    groups[key].append(d)

dup_groups = {k: v for k, v in groups.items() if len(v) > 1}
print(f"Total unique (item_id, batch_number, outlet_code) groups: {len(groups)}")
print(f"Duplicate groups to merge (count > 1): {len(dup_groups)}")

update_ops = []
delete_ids = []

for key, docs in dup_groups.items():
    # Sort so a doc with total_stock > 0 (and lowest stock_id) is chosen as primary
    docs_sorted = sorted(
        docs,
        key=lambda x: (0 if to_f(x.get("total_stock")) > 0 else 1, to_f(x.get("stock_id")))
    )
    primary = docs_sorted[0]
    duplicates = docs_sorted[1:]

    sum_tot = sum(to_f(d.get("total_stock")) for d in docs)
    sum_sold = sum(to_f(d.get("sold_quantity")) for d in docs)
    sum_trf = sum(to_f(d.get("transferred_out_quantity")) for d in docs)
    sum_grn_ret = sum(to_f(d.get("grn_return_quantity")) for d in docs)
    sum_sls_ret = sum(to_f(d.get("sales_return_quantity")) for d in docs)
    sum_blk = sum(to_f(d.get("blocked_quantity")) for d in docs)

    update_ops.append(UpdateOne(
        {"_id": primary["_id"]},
        {"$set": {
            "total_stock": to_num(sum_tot),
            "sold_quantity": to_num(sum_sold),
            "transferred_out_quantity": to_num(sum_trf),
            "grn_return_quantity": to_num(sum_grn_ret),
            "sales_return_quantity": to_num(sum_sls_ret),
            "blocked_quantity": to_num(sum_blk),
        }}
    ))

    for dup in duplicates:
        delete_ids.append(dup["_id"])

print(f"Primary documents to update: {len(update_ops)}")
print(f"Duplicate documents to delete: {len(delete_ids)}")

if update_ops:
    modified = 0
    for i in range(0, len(update_ops), 1000):
        res = col.bulk_write(update_ops[i:i+1000], ordered=False)
        modified += res.modified_count
    print(f"Updated primary documents: {modified}")

if delete_ids:
    deleted = 0
    for i in range(0, len(delete_ids), 1000):
        res = col.delete_many({"_id": {"$in": delete_ids[i:i+1000]}})
        deleted += res.deleted_count
    print(f"Deleted duplicate documents: {deleted}")

total_after = col.count_documents({})
print(f"Total documents after merge: {total_after} (elapsed {time.time() - t0:.2f}s)")
