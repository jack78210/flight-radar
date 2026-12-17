#!/usr/bin/env python3
"""
多航空低價機票抓價引擎（3 執行緒併發加速版，相容 fast-flights v3 / v2）
支援追蹤：台灣虎航 (IT)、樂桃 (MM)、中華航空 (CI)、長榮航空 (BR)、星宇航空 (JX)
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

# 航空公司名稱模糊比對表（對應 Google Flights 回傳之中英文名稱）
AIRLINE_PATTERNS = {
    "IT": ["tigerair", "台灣虎航", "虎航"],
    "MM": ["peach", "樂桃"],
    "CI": ["china airlines", "中華航空", "華航"],
    "BR": ["eva air", "長榮"],
    "JX": ["starlux", "星宇"],
}

_DEBUG_PRINTED = False
_DEBUG_LOCK = threading.Lock()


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
    low = raw_name.strip().lower()
    if low.upper() in allowed_codes:
        return low.upper()
    for code in allowed_codes:
        for pat in AIRLINE_PATTERNS.get(code, []):
            if pat in low:
                return code
    return None


def parse_price_twd(raw_price: Any, usd_to_twd: float) -> Optional[int]:
    if raw_price is None:
        return None
    if isinstance(raw_price, (int, float)):
        val = int(round(raw_price))
        if val <= 0:
            return None
        # 若回傳純數字且小於 1500，通常是美元計價，自動換算台幣
        if val < 1500:
            return int(round(val * usd_to_twd))
        return val
    text = str(raw_price).strip()
    if not text:
        return None
    m = re.search(r"([0-9][0-9,]*)", text)
    if not m:
        return None
    val = int(m.group(1).replace(",", ""))
    if val <= 0:
        return None
    upper = text.upper()
    if ("NT$" not in upper) and ("TWD" not in upper) and ("$" in text or "USD" in upper):
        if val < 2000:
            return int(round(val * usd_to_twd))
    return val


def fmt_time_field(val: Any) -> str:
    """將 fast-flights v3 的 SimpleDatetime 物件或字串統一格式化為 HH:MM。"""
    if val is None:
        return ""
    if hasattr(val, "time") and isinstance(val.time, (tuple, list)) and len(val.time) >= 2:
        return f"{int(val.time[0]):02d}:{int(val.time[1]):02d}"
    if hasattr(val, "hour") and hasattr(val, "minute"):
        return f"{int(val.hour):02d}:{int(val.minute):02d}"
    s = str(val).strip()
    m = re.search(r"(\d{1,2}:\d{2})", s)
    return m.group(1) if m else s[:16]


def fmt_duration_field(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, (int, float)) and val > 0:
        mins = int(round(val))
        return f"{mins // 60}h{mins % 60:02d}m"
    return str(val)[:16]


def extract_flight_list(res: Any) -> List[Any]:
    """相容 fast-flights v3（直接回傳 list / ResultList）與 v2（回傳物件含 .flights）。"""
    if res is None:
        return []
    if isinstance(res, list):
        return res
    if hasattr(res, "flights") and res.flights is not None:
        return list(res.flights)
    if hasattr(res, "__iter__") and not isinstance(res, (str, bytes, dict)):
        return list(res)
    return []


def fetch_one_way_fast_flights(
    origin: str,
    dest: str,
    flight_date: str,
    allowed_codes: List[str],
    nonstop_only: bool,
    usd_to_twd: float,
) -> Dict[str, Dict[str, Any]]:
    """使用 fast-flights 查詢單日單程各目標航空最低價（相容 v3 / v2 API）。"""
    global _DEBUG_PRINTED
    best_by_airline: Dict[str, Dict[str, Any]] = {}

    try:
        from fast_flights import FlightQuery, Passengers, create_query, get_flights

        fq = FlightQuery(
            date=flight_date,
            from_airport=origin,
            to_airport=dest,
            max_stops=0 if nonstop_only else 1,
        )
        try:
            query = create_query(
                flights=[fq],
                seat="economy",
                trip="one-way",
                passengers=Passengers(adults=1),
                currency="TWD",
            )
        except TypeError:
            query = create_query(
                flights=[fq],
                seat="economy",
                trip="one-way",
                passengers=Passengers(adults=1),
            )
        res = get_flights(query)
        flights = extract_flight_list(res)
    except ImportError:
        from fast_flights import FlightData, Passengers, get_flights

        res = get_flights(
            flight_data=[FlightData(date=flight_date, from_airport=origin, to_airport=dest)],
            trip="one-way",
            seat="economy",
            passengers=Passengers(adults=1),
            fetch_mode="fallback",
        )
        flights = extract_flight_list(res)

    with _DEBUG_LOCK:
        if not _DEBUG_PRINTED:
            _DEBUG_PRINTED = True
            sample_repr = repr(flights[0])[:300] if flights else f"empty (res_type={type(res).__name__})"
            print(f"[診斷] {origin}->{dest} {flight_date} 取得 {len(flights)} 筆｜首筆結構：{sample_repr}")

    for f in flights:
        # 判斷轉機次數（v3 用 len(f.flights)-1，v2 用 f.stops）
        legs = getattr(f, "flights", None)
        if isinstance(legs, list) and len(legs) > 0:
            if nonstop_only and len(legs) > 1:
                continue
            dep_raw = getattr(legs[0], "departure", None)
            arr_raw = getattr(legs[-1], "arrival", None)
            total_mins = sum(getattr(leg, "duration", 0) or 0 for leg in legs if isinstance(getattr(leg, "duration", None), (int, float)))
            dur_raw = total_mins if total_mins > 0 else getattr(legs[0], "duration", "")
        else:
            stops = getattr(f, "stops", 0)
            if nonstop_only and stops not in (0, "0", "Nonstop", None):
                continue
            dep_raw = getattr(f, "departure", "")
            arr_raw = getattr(f, "arrival", "")
            dur_raw = getattr(f, "duration", "")

        raw_airlines = getattr(f, "airlines", None) or getattr(f, "name", "")
        if isinstance(raw_airlines, list):
            airline_str = " ".join(str(x) for x in raw_airlines)
        else:
            airline_str = str(raw_airlines)

        code = match_airline_code(airline_str, allowed_codes)
        if not code:
            continue

        price = parse_price_twd(getattr(f, "price", None), usd_to_twd)
        if not price:
            continue

        prev = best_by_airline.get(code)
        if prev is None or price < prev["price"]:
            best_by_airline[code] = {
                "price": price,
                "dep": fmt_time_field(dep_raw),
                "arr": fmt_time_field(arr_raw),
                "dur": fmt_duration_field(dur_raw),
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

        price = parse_price_twd(item.get("price"), usd_to_twd)
        if not price:
            continue

        dep_raw = (first_leg.get("departure_airport") or {}).get("time", "")
        arr_raw = (last_leg.get("arrival_airport") or {}).get("time", "")
        dep_hm = dep_raw.split(" ")[-1] if dep_raw else ""
        arr_hm = arr_raw.split(" ")[-1] if arr_raw else ""
        mins = item.get("total_duration") or 0
        dur = f"{mins // 60}h{mins % 60:02d}m" if mins else ""

        prev = best_by_airline.get(code)
        if prev is None or price < prev["price"]:
            best_by_airline[code] = {
                "price": price,
                "dep": dep_hm,
                "arr": arr_hm,
                "dur": dur,
            }

    return best_by_airline


def main():
    parser = argparse.ArgumentParser(description="3 併發多航空抓價並輸出 docs/data.json")
    parser.add_argument("--route", type=str, default="", help="僅更新指定航點代碼（例如 NRT），留空則更新全部啟用航線")
    parser.add_argument("--days", type=int, default=0, help="覆寫往前掃描天數（預設讀 config.json）")
    parser.add_argument("--workers", type=int, default=0, help="覆寫併發執行緒數量（預設讀 config.json，建議 3）")
    parser.add_argument("--engine", type=str, default="auto", choices=["auto", "fast_flights", "serpapi"])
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
        engine = "fast_flights"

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
                fares = fetch_one_way_fast_flights(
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