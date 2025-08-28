# app.py (v1.2.7)
import os, json, re
import datetime as dt
from typing import List, Optional, Dict, Any, Tuple
from fastapi import FastAPI, Body, Response, Request
from pydantic import BaseModel, Field
from starlette.responses import RedirectResponse

# OBUS core: imza -> post_with_session(cfg=..., path=..., data_obj=...)
from obus_core import post_with_session  # type: ignore

APP_VERSION = "1.2.7"

LOGS_ENDPOINT_PRIMARY = "/web/webagentlogsbydate"
LOGS_ENDPOINT_FALLBACK = "/web/WebAgentLogsByDate"

app = FastAPI(title="OBUS Satış & İade API", version=APP_VERSION)

# ----------------- Middleware -----------------
@app.middleware("http")
async def normalize_double_slash(request: Request, call_next):
    """Çoklu slash'ları normalize et -> 307 redirect"""
    p = request.url.path
    fixed = re.sub(r"/+", "/", p)
    if fixed != p:
        qs = request.url.query
        url = fixed + (("?" + qs) if qs else "")
        return RedirectResponse(url=url, status_code=307)
    return await call_next(request)

# ----------------- CFG -----------------
def _bool_env(name: str, default: bool = False) -> bool:
    val = (os.getenv(name) or "").strip().lower()
    if val in ("1", "true", "yes", "on"): return True
    if val in ("0", "false", "no", "off"): return False
    return default

def _int_env(name: str) -> Optional[int]:
    v = os.getenv(name)
    if not v: return None
    v = v.strip()
    if v.startswith(("+","-")): v = v[1:]
    return int(v) if v.isdigit() else None

def _load_cfg() -> Optional[Dict[str, Any]]:
    raw = os.getenv("OBUS_CFG_JSON")
    if raw:
        try:
            cfg = json.loads(raw)
            if isinstance(cfg, dict) and cfg.get("base_url"):
                return cfg
        except Exception:
            pass

    base_url = (os.getenv("OBUS_BASE_URL") or "").strip()
    if not base_url:
        return None
    base_url = base_url.rstrip("/")

    cfg: Dict[str, Any] = {
        "base_url": base_url,
        "auth": {
            "basic_web": os.getenv("OBUS_AUTH_BASIC_WEB") or "",
            "basic_web_alt": os.getenv("OBUS_AUTH_BASIC_WEB_ALT") or "",
            "basic_client": os.getenv("OBUS_AUTH_BASIC") or "",
            "web_token": os.getenv("OBUS_WEB_TOKEN") or "",
        },
        "partner": {
            "code": os.getenv("OBUS_PARTNER_CODE") or "",
        },
        "language": os.getenv("OBUS_LANGUAGE") or "tr-TR",
        "force_web_auth": _bool_env("FORCE_WEB_AUTH", True),
    }

    bid = _int_env("BRANCH_ID")
    uid = _int_env("USER_ID")
    if bid is not None: cfg["branch_id"] = bid
    if uid is not None: cfg["user_id"] = uid

    return cfg

_CFG = _load_cfg()

# ----------------- Modeller -----------------
class SalesRefundsBody(BaseModel):
    startDate: str = Field(..., description="YYYY-MM-DD")
    endDate: str = Field(..., description="YYYY-MM-DD")
    creation_time: int = Field(1, ge=0, le=1, description="1: order creation time, 0: sales/sales-date time")

class SalesRefundsByUsersBody(SalesRefundsBody):
    userIds: List[int] = Field(default_factory=list, description="Kullanıcı ID listesi (boş = tüm kullanıcılar)")
    branchId: Optional[int] = Field(None, description="Şube ID (opsiyonel)")

# ----------------- Yardımcılar -----------------
STATE_SALE = {"purchased", "sale", "sold"}
STATE_REFUND = {"refunded", "purchaserefunded", "cancelled"}

def _as_float(v) -> Optional[float]:
    try:
        if v is None: return None
        if isinstance(v, (int, float)): return float(v)
        return float(str(v).replace(",", "."))
    except Exception:
        return None

def _row_amount(row: Dict[str, Any]) -> Optional[float]:
    for k in ("total-amount", "totalAmount", "amount", "price", "fare", "sales-person-price"):
        if k in row and row[k] is not None:
            val = _as_float(row[k])
            if val is not None: return val
    return None

def _normalize_state(s: Any) -> str:
    return str(s or "").strip().lower()

def _is_refund_state(s: str) -> bool:
    s = _normalize_state(s)
    return ("refund" in s) or (s in STATE_REFUND)

def _is_sale_state(s: str) -> bool:
    s = _normalize_state(s)
    return (s in STATE_SALE)

def _to_int_maybe(x: Any) -> Optional[int]:
    if isinstance(x, int): return x
    if isinstance(x, str):
        xs = x.strip()
        if xs.startswith(("+","-")): xs = xs[1:]
        if xs.isdigit():
            try: return int(x.strip())
            except Exception: return None
    return None

def _obus_post(path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    if _CFG is None:
        print("[obus_post] CFG eksik: OBUS_BASE_URL ayarla ve AUTH env ver.")
        return {}
    try:
        return post_with_session(cfg=_CFG, path=path, data_obj=payload) or {}  # type: ignore
    except Exception as e:
        print(f"[obus_post] {path} hata: {e}")
        return {}

# ----------------- OBUS çağrısı -----------------
def _fetch_logs(start_date: str, end_date: str, creation_time: int,
                branch_id: Optional[int] = None) -> List[Dict[str, Any]]:
    tz = os.getenv("OBUS_TZ_OFFSET", "+03:00")
    payload = {
        "data": {
            "start-date": f"{start_date}T00:00:01.00{tz}",
            "end-date":   f"{end_date}T23:59:59.00{tz}",
            "is-order-creation-time": int(creation_time),
        }
    }
    if branch_id is not None:
        payload["data"]["branch-id"] = branch_id

    resp = _obus_post(LOGS_ENDPOINT_PRIMARY, payload)
    data = resp.get("data")
    if not data:
        resp = _obus_post(LOGS_ENDPOINT_FALLBACK, payload)
        data = resp.get("data")

    if isinstance(data, dict):
        logs = data.get("logs") or data.get("items") or []
    elif isinstance(data, list):
        logs = data
    else:
        logs = resp.get("logs", [])

    return [row for row in logs if isinstance(row, dict)]

# ----------------- Özetleme -----------------
def _summarize_from_logs(
    logs: List[Dict[str, Any]],
    filter_user_id: Optional[int] = None,
    filter_branch_id: Optional[int] = None
) -> Tuple[Dict[str, float], Dict[str, int]]:
    total_sales = total_refunds = 0.0
    sales_cnt = refund_cnt = 0

    for row in logs:
        uid = _to_int_maybe(row.get("user-id") or row.get("sales-user-id"))
        bid = _to_int_maybe(row.get("branch-id") or row.get("sales-branch-id"))
        if filter_user_id is not None and uid != _to_int_maybe(filter_user_id):
            continue
        if filter_branch_id is not None and bid != _to_int_maybe(filter_branch_id):
            continue

        st = _normalize_state(row.get("state"))
        amt = _row_amount(row)

        if _is_refund_state(st):
            refund_cnt += 1
            if amt is not None: total_refunds += amt
        elif _is_sale_state(st):
            sales_cnt += 1
            if amt is not None: total_sales += amt

    return (
        {"totalSales": round(total_sales, 2),
         "totalRefunds": round(total_refunds, 2),
         "netRevenue": round(total_sales - total_refunds, 2)},
        {"salesCount": sales_cnt, "refundCount": refund_cnt},
    )

def _unique_user_ids_from_logs(logs: List[Dict[str, Any]], branch_id: Optional[int]) -> List[int]:
    s = set()
    for row in logs:
        bid = _to_int_maybe(row.get("branch-id") or row.get("sales-branch-id"))
        if branch_id is not None and bid != _to_int_maybe(branch_id):
            continue
        uid = _to_int_maybe(row.get("user-id") or row.get("sales-user-id"))
        if uid is not None: s.add(uid)
    return sorted(s)

# ----------------- Endpoints -----------------
@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return Response(status_code=204)

@app.head("/", include_in_schema=False)
def root_head():
    return Response(status_code=200)

@app.get("/", summary="Health")
def root():
    return {
        "ok": True,
        "message": "OBUS Bridge API aktif",
        "version": APP_VERSION,
        "endpoints": ["/getSalesAndRefunds", "/getSalesAndRefundsByUsers", "/healthz"],
        "cfgLoaded": bool(_CFG),
    }

@app.get("/healthz", summary="Liveness/Readiness")
def healthz():
    return {"status": "ok", "ts": dt.datetime.utcnow().isoformat() + "Z", "cfgLoaded": bool(_CFG)}

@app.post("/getSalesAndRefunds", summary="Tarihe göre satış ve iade özeti")
def get_sales_and_refunds(body: SalesRefundsBody = Body(...)):
    logs = _fetch_logs(body.startDate, body.endDate, body.creation_time)
    if not logs:
        return {"status": 200, "summary": None, "cfgLoaded": bool(_CFG)}
    amounts, counts = _summarize_from_logs(logs)
    if amounts["totalSales"] or amounts["totalRefunds"]:
        return {"status": 200, "summary": amounts, "cfgLoaded": bool(_CFG)}
    if counts["salesCount"] or counts["refundCount"]:
        return {"status": 200, "summary": counts, "cfgLoaded": bool(_CFG)}
    return {"status": 200, "summary": None, "cfgLoaded": bool(_CFG)}

@app.post("/getSalesAndRefundsByUsers", summary="Kullanıcı bazlı satış/iade özeti")
def get_sales_and_refunds_by_users(body: SalesRefundsByUsersBody = Body(...)):
    logs = _fetch_logs(body.startDate, body.endDate, body.creation_time, branch_id=body.branchId)
    if not logs:
        return {"ok": True,
                "range": {"startDate": body.startDate, "endDate": body.endDate,
                          "creation_time": body.creation_time, "branchId": body.branchId},
                "results": [], "teamSummary": None, "cfgLoaded": bool(_CFG)}

    user_ids = body.userIds if body.userIds else _unique_user_ids_from_logs(logs, body.branchId)

    results = []
    team_sales_amt = team_ref_amt = 0.0
    team_sales_cnt = team_ref_cnt = 0

    for uid in user_ids:
        amounts, counts = _summarize_from_logs(logs, uid, body.branchId)
        summary: Optional[Dict[str, Any]] = None
        if amounts["totalSales"] or amounts["totalRefunds"]:
            summary = amounts
            team_sales_amt += amounts["totalSales"]
            team_ref_amt += amounts["totalRefunds"]
        elif counts["salesCount"] or counts["refundCount"]:
            summary = counts
            team_sales_cnt += counts["salesCount"]
            team_ref_cnt += counts["refundCount"]
        results.append({"userId": uid, "status": 200, "summary": summary})

    teamSummary = None
    if team_sales_amt or team_ref_amt:
        teamSummary = {"totalSales": round(team_sales_amt, 2),
                       "totalRefunds": round(team_ref_amt, 2),
                       "netRevenue": round(team_sales_amt - team_ref_amt, 2)}
    elif team_sales_cnt or team_ref_cnt:
        teamSummary = {"salesCount": team_sales_cnt, "refundCount": team_ref_cnt}

    return {"ok": True,
            "range": {"startDate": body.startDate, "endDate": body.endDate,
                      "creation_time": body.creation_time, "branchId": body.branchId},
            "results": results, "teamSummary": teamSummary, "cfgLoaded": bool(_CFG)}
