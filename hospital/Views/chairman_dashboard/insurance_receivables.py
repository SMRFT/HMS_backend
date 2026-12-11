from collections import defaultdict
from datetime import datetime
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework import status
from pyauth.auth import HasRoleAndDataPermission
from .common import IST, get_db, parse_dt_ist, to_num


@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def chairman_insurance_api(request):
    """
    Section 5: Insurance, Schemes & Receivables
    (CMCHIS, ECHS, CGHS, Railways, ESI, Private TPAs: Ageing 0-30/31-60/61-90/91-180/180+, Query, Realisation %, DSO).
    """
    client = None
    try:
        client, db, _ = get_db()
        now_ist = datetime.now(IST)

        ageing_buckets = {"0_30": 0.0, "31_60": 0.0, "61_90": 0.0, "91_180": 0.0, "180_plus": 0.0}
        by_payer = defaultdict(lambda: {"billed": 0.0, "received": 0.0, "outstanding": 0.0, "claims": 0, "under_query": 0, "rejected": 0})
        under_query_list = []

        for cl in db["hospital_insuranceclaim"].find({}, {"_id": 0}):
            payer = str(cl.get("insurance_company") or cl.get("company_name") or cl.get("tpa_name") or "Other TPA").strip()
            billed = to_num(cl.get("claim_amount") or cl.get("billed_amount"))
            recvd = to_num(cl.get("received_amount") or cl.get("settled_amount"))
            st = str(cl.get("status") or "").strip().lower()
            out = max(0.0, billed - recvd) if st not in ("settled", "paid", "closed") else 0.0

            by_payer[payer]["claims"] += 1
            by_payer[payer]["billed"] += billed
            by_payer[payer]["received"] += recvd
            by_payer[payer]["outstanding"] += out
            if "query" in st:
                by_payer[payer]["under_query"] += 1
                cdt = parse_dt_ist(cl.get("claim_date") or cl.get("created_date"))
                days_p = (now_ist - cdt).days if cdt else 0
                under_query_list.append({
                    "claim_no": cl.get("claim_number") or cl.get("ipNumber"),
                    "payer": payer,
                    "amount": out or billed,
                    "days_pending": days_p,
                })
            if "reject" in st:
                by_payer[payer]["rejected"] += 1

            if out > 0:
                cdt = parse_dt_ist(cl.get("claim_date") or cl.get("created_date"))
                age = (now_ist - cdt).days if cdt else 0
                if age <= 30:
                    ageing_buckets["0_30"] += out
                elif age <= 60:
                    ageing_buckets["31_60"] += out
                elif age <= 90:
                    ageing_buckets["61_90"] += out
                elif age <= 180:
                    ageing_buckets["91_180"] += out
                else:
                    ageing_buckets["180_plus"] += out

        payer_rows = []
        tot_billed = 0.0
        tot_recvd = 0.0
        tot_out = 0.0
        for p_name, vals in sorted(by_payer.items(), key=lambda x: -x[1]["outstanding"]):
            tot_billed += vals["billed"]
            tot_recvd += vals["received"]
            tot_out += vals["outstanding"]
            real_pct = round((vals["received"] / vals["billed"] * 100.0), 1) if vals["billed"] > 0 else 0.0
            payer_rows.append({
                "payer": p_name,
                "claims": vals["claims"],
                "billed": round(vals["billed"], 2),
                "received": round(vals["received"], 2),
                "outstanding": round(vals["outstanding"], 2),
                "realisation_pct": real_pct,
                "under_query": vals["under_query"],
                "rejected": vals["rejected"],
            })

        return Response({
            "success": True,
            "dashboard": {
                "total_billed": round(tot_billed, 2),
                "total_received": round(tot_recvd, 2),
                "total_outstanding": round(tot_out, 2),
                "realisation_pct": round((tot_recvd / tot_billed * 100.0), 1) if tot_billed > 0 else 0.0,
                "ageing_buckets": {k: round(v, 2) for k, v in ageing_buckets.items()},
                "claims_under_query_count": len(under_query_list),
            },
            "reports": {
                "payer_breakdown": payer_rows,
                "claims_under_query": sorted(under_query_list, key=lambda x: -x["days_pending"])[:100],
            },
        }, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({"success": False, "error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    finally:
        if client:
            client.close()
