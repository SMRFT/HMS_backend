import os, time
from pymongo import MongoClient, UpdateOne
from dotenv import load_dotenv

load_dotenv("/Users/parthibanmurugan/Desktop/Live Projects/HMS/HMS_backend/.env")
client = MongoClient(os.environ.get("GLOBAL_DB_HOST"))
db = client["HMS"]
col = db["hospital_pharmacystock"]

def to_f(v):
    if v is None: return 0.0
    try: return float(str(v))
    except: return 0.0

t0 = time.time()
cursor = col.find({}, {
    "stock_id": 1, "total_stock": 1, "sold_quantity": 1, "blocked_quantity": 1,
    "transferred_out_quantity": 1, "grn_return_quantity": 1, "sales_return_quantity": 1
})

bulk_ops = []
for d in cursor:
    tot = to_f(d.get("total_stock"))
    sold = to_f(d.get("sold_quantity"))
    blk = to_f(d.get("blocked_quantity"))
    trf = to_f(d.get("transferred_out_quantity"))
    grn_ret = to_f(d.get("grn_return_quantity"))
    sls_ret = to_f(d.get("sales_return_quantity"))

    new_sold = max(0.0, sold)
    new_blk = max(0.0, blk)
    new_trf = max(0.0, trf)
    new_grn_ret = max(0.0, grn_ret)
    new_sls_ret = max(0.0, sls_ret)

    if new_sold > tot:
        new_sold = tot
    if new_trf > tot:
        new_trf = tot

    avail = tot - new_blk - new_trf - new_grn_ret + new_sls_ret

    if avail < 0:
        # Reduce blocked_quantity first
        excess = -avail
        reduce_blk = min(new_blk, excess)
        new_blk = round(new_blk - reduce_blk, 4)
        excess = round(excess - reduce_blk, 4)

        if excess > 0:
            reduce_grn = min(new_grn_ret, excess)
            new_grn_ret = round(new_grn_ret - reduce_grn, 4)
            excess = round(excess - reduce_grn, 4)

        if excess > 0:
            reduce_trf = min(new_trf, excess)
            new_trf = round(new_trf - reduce_trf, 4)
            excess = round(excess - reduce_trf, 4)

    avail = round(tot - new_blk - new_trf - new_grn_ret + new_sls_ret, 4)
    if avail > tot:
        new_sls_ret = round(new_blk + new_trf + new_grn_ret, 4)

    set_fields = {}
    if abs(new_sold - sold) > 1e-6:
        set_fields["sold_quantity"] = int(new_sold) if new_sold.is_integer() else new_sold
    if abs(new_blk - blk) > 1e-6:
        set_fields["blocked_quantity"] = int(new_blk) if new_blk.is_integer() else new_blk
    if abs(new_trf - trf) > 1e-6:
        set_fields["transferred_out_quantity"] = int(new_trf) if new_trf.is_integer() else new_trf
    if abs(new_grn_ret - grn_ret) > 1e-6:
        set_fields["grn_return_quantity"] = int(new_grn_ret) if new_grn_ret.is_integer() else new_grn_ret
    if abs(new_sls_ret - sls_ret) > 1e-6:
        set_fields["sales_return_quantity"] = int(new_sls_ret) if new_sls_ret.is_integer() else new_sls_ret

    if set_fields:
        bulk_ops.append(UpdateOne({"_id": d["_id"]}, {"$set": set_fields}))

print(f"Identified {len(bulk_ops)} documents to update in {time.time() - t0:.2f}s")

if bulk_ops:
    total_modified = 0
    for i in range(0, len(bulk_ops), 1000):
        res = col.bulk_write(bulk_ops[i:i+1000], ordered=False)
        total_modified += res.modified_count
    print(f"Modified {total_modified} documents.")

# Verify
neg_after = 0
gt_tot_after = 0
for d in col.find({}, {"total_stock": 1, "sold_quantity": 1, "blocked_quantity": 1, "transferred_out_quantity": 1, "grn_return_quantity": 1, "sales_return_quantity": 1}):
    tot = to_f(d.get("total_stock"))
    sold = to_f(d.get("sold_quantity"))
    blk = to_f(d.get("blocked_quantity"))
    trf = to_f(d.get("transferred_out_quantity"))
    grn_ret = to_f(d.get("grn_return_quantity"))
    sls_ret = to_f(d.get("sales_return_quantity"))
    avail = round(tot - blk - trf - grn_ret + sls_ret, 4)
    if avail < -0.001:
        neg_after += 1
    if avail > tot + 0.001 or sold > tot + 0.001 or blk > tot + 0.001 or trf > tot + 0.001:
        gt_tot_after += 1

print(f"Verification -> Negative available_stock: {neg_after}, Exceeding total_stock: {gt_tot_after}")
