#!/usr/bin/env python3
"""
多航空低價機票抓價引擎（fli 引擎＋3 執行緒併發加速版，適用 GitHub Actions 免費雲端排程）
支援追蹤：台灣虎航 (IT)、樂桃 (MM)、中華航空 (CI)、長榮航空 (BR)、星宇航空 (JX)

預設模式：使用開源 flights (fli) 套件（內建瀏覽器 TLS 偽裝與 SOCS Consent Cookie，無須 API Key）
備援模式：若設定環境變數 SERPAPI_API_KEY，會自動切換改用 SerpApi Google Flights 引擎
"""

import argparse
import json
import os
import random
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config.json"
OUTPUT_PATH = ROOT / "docs" / "data.json"

TAIPEI_TZ = timezone(timedelta(hours=8))

# 航空公司名稱模糊比對表（當無法直接取得兩碼 IATA 時備援比對）
AIRLINE_PATTERNS = {
    "IT": ["tigerair", "台灣虎航", "虎航"],
    "MM": ["peach", "樂桃"],
    "CI": ["china airlines", "中華航空", "華航"],
    "BR": ["eva air", "長榮"],
    "JX": ["starlux", "星宇"],
}

_DEBUG_PRINTED = False
_DEBUG_LOCK = threading.Lock()
_THREAD_LOCAL = threading.local()


def load_json(path: Path, default: Any) -> Any:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return default
    return default


def match_airline_code(raw_name: str, allowed_codes: List[str]) -> Optional[str]:
    if not raw_name:
        return None
    up = raw_name.strip().upper()
    if up in allowed_codes:
        return up
    low = raw_name.strip().lower()
    for code in allowed_codes:
        for pat in AIRLINE_PATTERNS.get(code, []):
            if pat in low:
                return code
    return None


def convert_price_to_twd(raw_price: Any, currency: Optional[str], usd_to_twd: float) -> Optional[int]:
    if raw_price is None:
        return None
    if isinstance(raw_price, (int, float)):
        val = float(raw_price)
    else:
        m = re.search(r"([0-9][0-9,]*\.?[0-9]*)", str(raw_price))
        if not m:
            return None
        val = float(m.group(1).replace(",", ""))
    if val <= 0:
        return None

    cur = (currency or "").upper()
    if cur == "TWD":
        return int(round(val))
    if cur == "USD" or (not cur and val < 1500):
        return int(round(val * usd_to_twd))
    return int(round(val))


def fmt_dt(dt_obj: Any) -> str:
    if dt_obj is None:
        return ""
    if hasattr(dt_obj, "strftime"):
        return dt_obj.strftime("%H:%M")
    s = str(dt_obj).strip()
    m = re.search(r"(\d{1,2}:\d{2})", s)
    return m.group(1) if m else s[:16]


def fmt_dur(mins: Any) -> str:
    if isinstance(mins, (int, float)) and mins > 0:
        m = int(round(mins))
        return f"{m // 60}h{m % 60:02d}m"
    return str(mins or "")[:16]


def get_fli_client():
    client = getattr(_THREAD_LOCAL, "fli_client", None)
    if client is None:
        from fli.search import SearchFlights
        client = SearchFlights()
        _THREAD_LOCAL.fli_client = client
    return client


def fetch_one_way_fli(
    origin: str,
    dest: str,
    flight_date: str,
    allowed_codes: List[str],
    nonstop_only: bool,
    usd_to_twd: float,
) -> Dict[str, Dict[str, Any]]:
    """使用 flights (fli) 套件查詢單日單程各目標航空最低價。"""
    global _DEBUG_PRINTED
    from fli.models import (
        Airport,
        FlightSearchFilters,
        FlightSegment,
        MaxStops,
        PassengerInfo,
        SeatType,
        SortBy,
    )

    dep_ap = Airport[origin]
    arr_ap = Airport[dest]
    stops_enum = MaxStops.NON_STOP if nonstop_only else MaxStops.ANY

    filters = FlightSearchFilters(
        passenger_info=PassengerInfo(adults=1),
        flight_segments=[
            FlightSegment(
                departure_airport=[[dep_ap, 0]],
                arrival_airport=[[arr_ap, 0]],
                travel_date=flight_date,
            )
        ],
        seat_type=SeatType.ECONOMY,
        stops=stops_enum,
        sort_by=SortBy.CHEAPEST,
    )

    client = get_fli_client()
    # 嘗試傳入 currency="TWD"（若該版本 search 不接受 currency 參數則自動改用預設幣別並換算）
    try:
        flights = client.search(filters, currency="TWD") or []
    except TypeError:
        flights = client.search(filters) or []

    with _DEBUG_LOCK:
        if not _DEBUG_PRINTED:
            _DEBUG_PRINTED = True
            if flights:
                f0 = flights[0]
                leg0 = f0.legs[0] if getattr(f0, "legs", None) else None
                al0 = getattr(getattr(leg0, "airline", None), "name", None) or getattr(leg0, "airline", None)
                print(
                    f"[診斷] {origin}->{dest} {flight_date} 取得 {len(flights)} 筆｜"
                    f"首筆：airline={al0}, price={getattr(f0, 'price', None)}, "
                    f"currency={getattr(f0, 'currency', None)}, stops={getattr(f0, 'stops', None)}"
                )
            else:
                print(f"[診斷] {origin}->{dest} {flight_date} 取得 0 筆")

    best_by_airline: Dict[str, Dict[str, Any]] = {}
    for f in flights:
        stops = getattr(f, "stops", 0)
        if nonstop_only and stops not in (0, None):
            continue

        legs = getattr(f, "legs", None) or []
        if not legs:
            continue

        first_leg = legs[0]
        last_leg = legs[-1]
        al_obj = getattr(first_leg, "airline", None)
        al_code_raw = getattr(al_obj, "name", None) or ""
        al_val_raw = getattr(al_obj, "value", None) or str(al_obj or "")

        code = match_airline_code(al_code_raw, allowed_codes) or match_airline_code(al_val_raw, allowed_codes)
        if not code:
            continue

        price = convert_price_to_twd(
            getattr(f, "price", None),
            getattr(f, "currency", None),
            usd_to_twd,
        )
        if not price:
            continue

        prev = best_by_airline.get(code)
        if prev is None or price < prev["price"]:
            best_by_airline[code] = {
                "price": price,
                "dep": fmt_dt(getattr(first_leg, "departure_datetime", None)),
                "arr": fmt_dt(getattr(last_leg, "arrival_datetime", None)),
                "dur": fmt_dur(getattr(f, "duration", None)),
            }

    return best_by_airline


def fetch_one_way_serpapi(
    api_key: str,
    origin: str,
    dest: str,
    flight_date: str,
    allowed_codes: List[str],
    nonstop_only: bool,
    usd_to_twd: float,
) -> Dict[str, Dict[str, Any]]:
    """使用 SerpApi Google Flights 引擎查詢單日單程各目標航空最低價。"""
    params = {
        "engine": "google_flights",
        "departure_id": origin,
        "arrival_id": dest,
        "outbound_date": flight_date,
        "type": "2",
        "currency": "TWD",
        "hl": "zh-tw",
        "gl": "tw",
        "include_airlines": ",".join(allowed_codes),
        "api_key": api_key,
    }
    if nonstop_only:
        params["stops"] = "1"

    resp = requests.get("https://serpapi.com/search", params=params, timeout=30)
    resp.raise_for_status()
    payload = resp.json()

    best_by_airline: Dict[str, Dict[str, Any]] = {}
    all_items = (payload.get("best_flights") or []) + (payload.get("other_flights") or [])

    for item in all_items:
        legs = item.get("flights") or []
        if not legs:
            continue
        if nonstop_only and len(legs) > 1:
            continue

        first_leg = legs[0]
        last_leg = legs[-1]
        code = match_airline_code(first_leg.get("airline", ""), allowed_codes)
        if not code:
            continue

        price = convert_price_to_twd(item.get("price"), "TWD", usd_to_twd)
        if not price:
            continue

        dep_raw = (first_leg.get("departure_airport") or {}).get("time", "")
        arr_raw = (last_leg.get("arrival_airport") or {}).get("time", "")
        dep_hm = dep_raw.split(" ")[-1] if dep_raw else ""
        arr_hm = arr_raw.split(" ")[-1] if arr_raw else ""
        mins = item.get("total_duration") or 0

        prev = best_by_airline.get(code)
        if prev is None or price < prev["price"]:
            best_by_airline[code] = {
                "price": price,
                "dep": dep_hm,
                "arr": arr_hm,
                "dur": fmt_dur(mins),
            }

    return best_by_airline


def main():
    parser = argparse.ArgumentParser(description="fli 3 併發多航空抓價並輸出 docs/data.json")
    parser.add_argument("--route", type=str, default="", help="僅更新指定航點代碼（例如 NRT），留空則更新全部啟用航線")
    parser.add_argument("--days", type=int, default=0, help="覆寫往前掃描天數（預設讀 config.json）")
    parser.add_argument("--workers", type=int, default=0, help="覆寫併發執行緒數量（預設讀 config.json，建議 3）")
    parser.add_argument("--engine", type=str, default="auto", choices=["auto", "fli", "serpapi"])
    args = parser.parse_args()

    cfg = load_json(CONFIG_PATH, {})
    existing = load_json(OUTPUT_PATH, {})
    existing_routes = existing.get("routes", {}) if not existing.get("is_sample") else {}

    origin = cfg.get("origin", "TPE")
    allowed_codes = list(cfg.get("airlines", {}).keys())
    allowed_set = set(allowed_codes)
    nonstop_only = bool(cfg.get("nonstop_only", True))
    usd_to_twd = float(cfg.get("usd_to_twd_fallback", 32.5))
    delay_min, delay_max = cfg.get("request_delay_sec", [0.8, 1.6])
    scan_days = args.days if args.days > 0 else int(cfg.get("scan_days_ahead", 90))
    start_offset = int(cfg.get("start_offset_days", 3))
    max_workers = args.workers if args.workers > 0 else int(cfg.get("max_workers", 3))
    max_workers = max(1, min(max_workers, 6))

    serpapi_key = os.environ.get("SERPAPI_API_KEY", "").strip()
    if args.engine == "serpapi" or (args.engine == "auto" and serpapi_key):
        engine = "serpapi"
        if not serpapi_key:
            print("錯誤：指定 serpapi 模式但未設定 SERPAPI_API_KEY", file=sys.stderr)
            sys.exit(1)
    else:
        engine = "fli"

    today = datetime.now(TAIPEI_TZ).date()
    target_dates = [(today + timedelta(days=start_offset + i)).isoformat() for i in range(scan_days)]
    valid_set = set(target_dates)
    display_months = sorted({d[:7] for d in target_dates})

    target_route_filter = args.route.strip().upper()
    enabled_routes = [r for r in cfg.get("routes", []) if r.get("enabled", True)]
    enabled_codes = {r["code"].upper() for r in enabled_routes}
    if target_route_filter:
        routes_cfg = [r for r in cfg.get("routes", []) if r["code"].upper() == target_route_filter]
    else:
        routes_cfg = enabled_routes

    routes_out: Dict[str, Any] = {}
    for code, rdata in existing_routes.items():
        if code not in enabled_codes:
            continue
        ob_clean = {
            dt: {ac: info for ac, info in fares.items() if ac in allowed_set}
            for dt, fares in rdata.get("outbound", {}).items()
            if dt in valid_set
        }
        ib_clean = {
            dt: {ac: info for ac, info in fares.items() if ac in allowed_set}
            for dt, fares in rdata.get("inbound", {}).items()
            if dt in valid_set
        }
        routes_out[code] = {
            "code": code,
            "name": rdata.get("name", code),
            "region": rdata.get("region", ""),
            "outbound": {k: v for k, v in ob_clean.items() if v},
            "inbound": {k: v for k, v in ib_clean.items() if v},
        }

    warnings: List[str] = []
    lock = threading.Lock()

    print(
        f"[開始更新] 引擎={engine} | 併發={max_workers} | 航線={len(routes_cfg)} 條 | "
        f"天數={scan_days} | 航空={','.join(allowed_codes)}"
    )

    def fetch_task(direction: str, dep_ap: str, arr_ap: str, d: str) -> Tuple[str, str, Optional[Dict[str, Any]], Optional[str]]:
        try:
            if engine == "serpapi":
                fares = fetch_one_way_serpapi(
                    serpapi_key, dep_ap, arr_ap, d, allowed_codes, nonstop_only, usd_to_twd
                )
            else:
                fares = fetch_one_way_fli(
                    dep_ap, arr_ap, d, allowed_codes, nonstop_only, usd_to_twd
                )
            time.sleep(random.uniform(delay_min, delay_max))
            return direction, d, fares, None
        except Exception as exc:
            time.sleep(random.uniform(delay_min, delay_max))
            return direction, d, None, f"{dep_ap}-{arr_ap} {d} 抓取失敗：{exc}"

    for r in routes_cfg:
        code = r["code"].upper()
        prev_route = routes_out.get(code, {})
        outbound_map = dict(prev_route.get("outbound", {}))
        inbound_map = dict(prev_route.get("inbound", {}))

        tasks = []
        for d in target_dates:
            tasks.append(("outbound", origin, code, d))
            tasks.append(("inbound", code, origin, d))

        t0 = time.time()
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [pool.submit(fetch_task, *t) for t in tasks]
            for fut in as_completed(futures):
                direction, d, fares, err = fut.result()
                with lock:
                    if err:
                        warnings.append(err)
                    elif fares:
                        if direction == "outbound":
                            outbound_map[d] = fares
                        else:
                            inbound_map[d] = fares

        routes_out[code] = {
            "code": code,
            "name": r["name"],
            "region": r["region"],
            "outbound": dict(sorted(outbound_map.items())),
            "inbound": dict(sorted(inbound_map.items())),
        }
        elapsed = time.time() - t0
        print(
            f"  完成 {code} ({r['name']})｜去程 {len(outbound_map)} 天 / 回程 {len(inbound_map)} 天｜耗時 {elapsed:.1f} 秒"
        )

    output_payload = {
        "is_sample": False,
        "updated_at": datetime.now(TAIPEI_TZ).strftime("%Y-%m-%d %H:%M"),
        "engine": f"{engine} ({max_workers}x)",
        "origin": origin,
        "origin_name": cfg.get("origin_name", "台北桃園"),
        "currency": cfg.get("currency", "TWD"),
        "min_trip_days": cfg.get("min_trip_days", 3),
        "max_trip_days": cfg.get("max_trip_days", 10),
        "display_months": display_months,
        "airlines": cfg.get("airlines", {}),
        "holidays": cfg.get("holidays", []),
        "route_list": [
            {"code": r["code"], "name": r["name"], "region": r["region"]}
            for r in enabled_routes
        ],
        "routes": routes_out,
        "warnings_count": len(warnings),
    }

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(json.dumps(output_payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"[完成] 已寫入 {OUTPUT_PATH}（警告 {len(warnings)} 筆）")
    if warnings:
        print(f"[首筆警告範例] {warnings[0]}")


if __name__ == "__main__":
    main()