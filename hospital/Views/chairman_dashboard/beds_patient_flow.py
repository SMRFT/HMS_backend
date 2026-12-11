from datetime import datetime, timedelta
from collections import defaultdict
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework import status
from pyauth.auth import HasRoleAndDataPermission
from .common import IST, date_or_clause, get_db, get_period_windows, get_targets, parse_dt_ist


@api_view(["GET"])
@permission_classes([HasRoleAndDataPermission])
def chairman_beds_flow_api(request):
    """
    Section 3: Beds, Census & Patient Flow (Live Bed Board + 9-step Flow + Stuck Discharges + ALOS/LAMA/Readmissions).
    """
    client = None
    try:
        client, db, _ = get_db()
        mode = (request.GET.get("mode") or "fy").strip().lower()
        wins = get_period_windows(mode=mode)
        targets = get_targets(db)
        now_ist = datetime.now(IST)

        # 1. Live Bed Board from hospital_room + hospital_admission
        rooms = list(db["hospital_room"].find({"is_active": True}, {"room_number": 1, "room_category": 1, "beds": 1, "room_status": 1, "_id": 0}))
        active_adms = list(db["hospital_admission"].find(
            {"is_admitted": True, "is_discharged": {"$ne": True}, "is_cancelled": {"$ne": True}},
            {"ipNumber": 1, "uhid": 1, "room_details": 1, "ward_status": 1, "ward_status_history": 1, "admissionDateTime": 1, "customer_type": 1, "_id": 0},
        ))

        occ_map = {}
        stuck_discharges = []
        cat_counts = defaultdict(lambda: {"occupied": 0, "total": 0})
        for a in active_adms:
            rd = a.get("room_details") or []
            ar = next((r for r in rd if isinstance(r, dict) and r.get("is_roomActive") is True), None) or (rd[-1] if rd else {})
            rno = str(ar.get("roomNo") or "").strip()
            bno = str(ar.get("bedNo") or "1").strip()
            rcat = str(ar.get("room_category") or "GENERAL").strip()
            occ_map[(rno, bno)] = a
            cat_counts[rcat]["occupied"] += 1
            if str(a.get("ward_status") or "").strip().lower() == "sent for billing":
                sb_dt = None
                for h in reversed(a.get("ward_status_history") or []):
                    if isinstance(h, dict) and str(h.get("status") or "").strip().lower() == "sent for billing":
                        sb_dt = parse_dt_ist(h.get("updated_at"))
                        break
                hrs = round((now_ist - sb_dt).total_seconds() / 3600.0, 1) if sb_dt else 0.0
                stuck_discharges.append({
                    "ipNumber": a.get("ipNumber"),
                    "uhid": a.get("uhid"),
                    "roomNo": rno,
                    "hours_waiting": hrs,
                    "customer_type": a.get("customer_type") or "GENERAL",
                    "severity": "red" if hrs >= float(targets["stuck_discharge_red_hrs"]) else ("amber" if hrs >= float(targets["stuck_discharge_warn_hrs"]) else "green"),
                })

        # Uncleaned vacated beds
        uncleaned_rooms = set()
        for a in db["hospital_admission"].find({"room_details": {"$elemMatch": {"is_roomActive": False, "is_roomCleaned": False}}}, {"room_details": 1, "_id": 0}):
            for r in (a.get("room_details") or []):
                if isinstance(r, dict) and r.get("is_roomActive") is False and r.get("is_roomCleaned") is False:
                    uncleaned_rooms.add(str(r.get("roomNo") or "").strip())

        bed_board = []
        status_summary = {"occupied": 0, "vacant": 0, "cleaning": 0, "blocked": 0}
        for rm in rooms:
            rno = str(rm.get("room_number") or "").strip()
            rcat = str(rm.get("room_category") or "GENERAL").strip()
            cat_counts[rcat]["total"] += 1
            occ_adm = next((v for (rn, _), v in occ_map.items() if rn == rno), None)
            if occ_adm:
                b_state = "Occupied"
                status_summary["occupied"] += 1
            elif rno in uncleaned_rooms:
                b_state = "Being Cleaned"
                status_summary["cleaning"] += 1
            elif str(rm.get("room_status") or "").lower() in ("blocked", "maintenance"):
                b_state = "Blocked"
                status_summary["blocked"] += 1
            else:
                b_state = "Vacant"
                status_summary["vacant"] += 1
            bed_board.append({
                "roomNo": rno,
                "category": rcat,
                "status": b_state,
                "ipNumber": occ_adm.get("ipNumber") if occ_adm else None,
            })

        # 2. Discharges MTD: ALOS, Discharges before noon %, LAMA/DAMA, Readmissions
        dis_mtd = list(db["hospital_admission"].find(
            {"$and": [{"is_discharged": True, "is_cancelled": {"$ne": True}}, date_or_clause("dischargeDateTime", wins["mtd"])]},
            {"ipNumber": 1, "uhid": 1, "admissionDateTime": 1, "dischargeDateTime": 1, "ward_status": 1, "reasonForDischarge": 1, "_id": 0},
        ))
        los_list = []
        before_noon = 0
        lama_list = []
        for d in dis_mtd:
            adt = parse_dt_ist(d.get("admissionDateTime"))
            ddt = parse_dt_ist(d.get("dischargeDateTime"))
            if adt and ddt:
                los_list.append(max(1.0, (ddt - adt).total_seconds() / 86400.0))
            if ddt and ddt.hour < 12:
                before_noon += 1
            rsn = str(d.get("reasonForDischarge") or d.get("ward_status") or "").upper()
            if any(x in rsn for x in ("LAMA", "DAMA", "AGAINST")):
                lama_list.append({"ipNumber": d.get("ipNumber"), "uhid": d.get("uhid"), "reason": rsn})

        alos = round(sum(los_list) / len(los_list), 2) if los_list else 0.0
        before_noon_pct = round((before_noon / max(1, len(dis_mtd))) * 100.0, 1)
        total_beds = max(1, int(targets["total_beds"]))
        occ_pct = round((len(active_adms) / total_beds) * 100.0, 1)

        return Response({
            "success": True,
            "dashboard": {
                "occupied_beds": len(active_adms),
                "total_beds": total_beds,
                "occupancy_pct": occ_pct,
                "bed_status_summary": status_summary,
                "category_occupancy": [{"category": k, **v} for k, v in cat_counts.items()],
                "alos": alos,
                "discharges_mtd": len(dis_mtd),
                "discharges_before_noon_pct": before_noon_pct,
                "bed_turnover": round(len(dis_mtd) / total_beds, 2),
                "stuck_discharges_count": len(stuck_discharges),
            },
            "reports": {
                "bed_board": bed_board,
                "stuck_discharges": sorted(stuck_discharges, key=lambda x: -x["hours_waiting"]),
                "lama_dama": lama_list,
            },
        }, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({"success": False, "error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    finally:
        if client:
            client.close()
