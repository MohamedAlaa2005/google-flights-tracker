import os
import sys
import re
import time
import math
import json
import logging
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
import urllib.request
from datetime import datetime, date, timedelta, timezone
from pathlib import Path
from typing import Optional, List, Dict, Callable

from playwright.sync_api import sync_playwright
from routes import get_route, TOP_250_ROUTES
import database

sys.stdout.reconfigure(encoding='utf-8')
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("GoogleFlightsEngine")

PORT = int(os.getenv("CHROME_DEBUG_PORT", "9222"))
PROFILE_DIR = os.getenv("CHROME_PROFILE_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "chrome_profile"))
HEADLESS = os.getenv("HEADLESS", "true").lower() in ("true", "1", "yes")

CHROME_CANDIDATES = [
    os.getenv("CHROME_BIN"),
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/snap/bin/chromium",
]
CHROME_CANDIDATES = [c for c in CHROME_CANDIDATES if c]

TIME_RE = re.compile(r"^(\d{1,2}:\d{2}\s?[AP]M)\s?(\+\d)?$")
DUR_RE = re.compile(r"^(?:(\d+)\s*hr)?\s*(?:(\d+)\s*min)?$")
STOPS_RE = re.compile(r"^(Nonstop|\d+\s+stops?)$", re.I)
CO2_RE = re.compile(r"([\d,]+)\s*kg CO2e")
EMIS_RE = re.compile(r"([+-]?\d+)%\s*emissions")
PRICE_RE = re.compile(r"^\$(\d[\d,]*)$")

AIRLINE_IATA_MAP = {
    "aegean": "A3", "aer lingus": "EI", "aeromexico": "AM", "air arabia": "G9",
    "air astana": "KC", "air canada": "AC", "air china": "CA", "air europa": "UX",
    "air france": "AF", "air india": "AI", "air india express": "IX", "air macau": "NX",
    "air new zealand": "NZ", "air serbia": "JU", "airasia": "AK", "airasia x": "D7",
    "akasa air": "QP", "alaska": "AS", "all nippon airways": "NH", "ana": "NH",
    "allegiant": "G4", "american": "AA", "asiana": "OZ", "austrian": "OS",
    "avianca": "AV", "azul": "AD", "bamboo airways": "QH", "batik air": "ID",
    "british airways": "BA", "brussels airlines": "SN", "cathay pacific": "CX",
    "cebu pacific": "5J", "china airlines": "CI", "china eastern": "MU",
    "china southern": "CZ", "condor": "DE", "copa": "CM", "delta": "DL",
    "easyjet": "U2", "egyptair": "MS", "el al": "LY", "emirates": "EK",
    "ethiopian": "ET", "etihad": "EY", "eurowings": "EW", "eva air": "BR",
    "fiji airways": "FJ", "finnair": "AY", "flair airlines": "F8", "flyadeal": "F3",
    "flydubai": "FZ", "flynas": "XY", "frontier": "F9", "garuda indonesia": "GA",
    "gol": "G3", "gulf air": "GF", "hainan": "HU", "hawaiian": "HA",
    "iberia": "IB", "icelandair": "FI", "indigo": "6E", "ita": "AZ",
    "jal": "JL", "jazeera airways": "J9", "jeju air": "7C", "jet2": "LS",
    "jetblue": "B6", "jetstar": "JQ", "jin air": "LJ", "kenya airways": "KQ",
    "klm": "KL", "korean air": "KE", "kuwait airways": "KU", "latam": "LA",
    "lot": "LO", "lufthansa": "LH", "malaysia airlines": "MH",
    "middle east airlines": "ME", "norse atlantic": "N0", "norwegian": "DY",
    "oman air": "WY", "pegasus": "PC", "philippine airlines": "PR",
    "play": "OG", "porter": "PD", "qantas": "QF", "qatar airways": "QR",
    "royal air maroc": "AT", "royal brunei": "BI", "royal jordanian": "RJ",
    "ryanair": "FR", "sas": "SK", "saudia": "SV", "scoot": "TR",
    "shenzhen": "ZH", "singapore airlines": "SQ", "sky airline": "H2",
    "southwest": "WN", "spicejet": "SG", "spirit": "NK", "spring airlines": "9C",
    "srilankan": "UL", "sunexpress": "XQ", "swiss": "LX", "tap air portugal": "TP",
    "thai airways": "TG", "transavia": "TO", "tui": "BY", "turkish airlines": "TK",
    "t'way air": "TW", "united": "UA", "vietjet": "VJ", "vietnam airlines": "VN",
    "virgin atlantic": "VS", "virgin australia": "VA", "viva": "VB",
    "viva aerobus": "VB", "volaris": "Y4", "vueling": "VY", "westjet": "WS",
    "wizz air": "W6", "wizz air malta": "W4", "zipair": "ZG",
}


def clean_airline_name(raw: str) -> str:
    """Strips codeshare 'Operated by ...' suffixes and normalizes whitespace."""
    if not raw:
        return "Unknown"
    cleaned = re.sub(r"\s*Operated by.*$", "", raw, flags=re.I).strip()
    return cleaned or raw.strip() or "Unknown"


def get_airline_code(airline_name: str) -> Optional[str]:
    """Maps an airline name to its real 2-letter IATA code when known."""
    if not airline_name or airline_name in ("Unknown", "Multiple Airlines", "Google Flights"):
        return None
    low = airline_name.lower().strip()
    if low in AIRLINE_IATA_MAP:
        return AIRLINE_IATA_MAP[low]
    first_part = low.split(",")[0].strip()
    if first_part in AIRLINE_IATA_MAP:
        return AIRLINE_IATA_MAP[first_part]
    for name_key, code in sorted(AIRLINE_IATA_MAP.items(), key=lambda kv: -len(kv[0])):
        if low.startswith(name_key):
            return code
    return None

# Thread-safe in-memory cache for route typical price ranges
ROUTE_RANGE_CACHE: Dict = {}
CACHE_LOCK = threading.Lock()

AIRPORTS_COORDS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "airports_coords.json")
AIRPORT_COORDS: Dict = {}
if os.path.exists(AIRPORTS_COORDS_FILE):
    try:
        with open(AIRPORTS_COORDS_FILE, "r", encoding="utf-8") as f:
            AIRPORT_COORDS = json.load(f)
    except Exception:
        pass


def calculate_distance_km(orig: str, dest: str) -> Optional[int]:
    """Calculates Great Circle distance between two airports in km using Haversine formula."""
    if not orig or not dest:
        return None
    o = AIRPORT_COORDS.get(orig.upper().strip())
    d = AIRPORT_COORDS.get(dest.upper().strip())
    if not o or not d:
        return None
    lat1, lon1 = float(o["lat"]), float(o["lon"])
    lat2, lon2 = float(d["lat"]), float(d["lon"])
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2)**2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return int(round(R * c))


CHROME_PROC = None


def kill_chrome():
    """Terminates Chrome process and cleans stale profile lock files."""
    global CHROME_PROC
    if CHROME_PROC:
        try:
            CHROME_PROC.terminate()
            CHROME_PROC.wait(timeout=3)
        except Exception:
            try:
                CHROME_PROC.kill()
            except Exception:
                pass
        CHROME_PROC = None

    # Kill any lingering chrome processes bound to remote-debugging-port
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/IM", "chrome.exe", "/T"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            subprocess.run(["pkill", "-9", "-f", f"remote-debugging-port={PORT}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["pkill", "-9", "-f", "chrome"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["pkill", "-9", "-f", "chromium"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass

    # Clean Singleton locks so Chrome never gets blocked on restart
    for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        lock_file = os.path.join(PROFILE_DIR, lock_name)
        if os.path.exists(lock_file):
            try:
                os.remove(lock_file)
            except Exception:
                pass
    time.sleep(0.5)


def restart_chrome():
    """Cleanly restarts Chrome to release accumulated memory."""
    logger.info("Recycling Chrome process for clean memory state...")
    kill_chrome()
    return start_chrome()


def find_chrome():
    for path in CHROME_CANDIDATES:
        if path and os.path.exists(path):
            return path
    try:
        with sync_playwright() as p:
            pw_path = p.chromium.executable_path
            if pw_path and os.path.exists(pw_path):
                return pw_path
    except Exception:
        pass
    return None


def chrome_ready():
    try:
        urllib.request.urlopen(f"http://localhost:{PORT}/json/version", timeout=1.0)
        return True
    except Exception:
        return False


def start_chrome():
    """Starts Chrome with optimized memory settings and CDP enabled."""
    global CHROME_PROC
    if chrome_ready():
        return CHROME_PROC

    # Clean stale lock files before launching
    for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        lock_file = os.path.join(PROFILE_DIR, lock_name)
        if os.path.exists(lock_file):
            try:
                os.remove(lock_file)
            except Exception:
                pass

    chrome_path = find_chrome()
    if not chrome_path:
        raise FileNotFoundError("Could not find chrome.exe or chromium.")

    args = [
        chrome_path,
        f"--remote-debugging-port={PORT}",
        f"--user-data-dir={PROFILE_DIR}",
        "--no-first-run",
        "--no-default-browser-check",
        "--window-size=1600,1000",
        "--disable-gpu",
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--mute-audio",
        "--disable-blink-features=AutomationControlled",
        "--js-flags=--max-old-space-size=512",
    ]
    if HEADLESS:
        args += [
            "--headless=new",
            "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        ]
    else:
        args += ["--start-minimized"]

    CHROME_PROC = subprocess.Popen(args)

    for _ in range(35):
        if chrome_ready():
            return CHROME_PROC
        time.sleep(0.3)

    # If first attempt timed out, kill zombies and retry once
    logger.warning("Port 9222 not ready on first attempt. Killing zombies and retrying...")
    kill_chrome()
    CHROME_PROC = subprocess.Popen(args)
    for _ in range(35):
        if chrome_ready():
            return CHROME_PROC
        time.sleep(0.3)

    raise TimeoutError("Chrome launched but port 9222 not ready after retry.")


def click_if_exists(locator, timeout=1500):
    try:
        locator.first.click(timeout=timeout)
        return True
    except Exception:
        return False


def to_24h(t):
    return datetime.strptime(t.replace(" ", "").upper(), "%I:%M%p").strftime("%H:%M")


def parse_flight_text(text: str, flight_date_str: str) -> Optional[Dict]:
    """Parses Google Flights flight card text using exact regex patterns from user's dwsd.py."""
    lines = [l.strip() for l in text.split("\n") if l.strip() and l.strip() not in ("–", "-")]

    times = []
    last_idx = -1
    for i, l in enumerate(lines):
        m = TIME_RE.match(l)
        if m:
            times.append((m.group(1), m.group(2)))
            last_idx = i
            if len(times) == 2:
                break
    if len(times) < 2:
        return None

    (dep, _), (arr, plus) = times
    arr_offset = int(plus[1:]) if plus else 0

    airline = lines[last_idx + 1] if last_idx + 1 < len(lines) else ""
    rest = lines[last_idx + 2:]

    duration = stops = layover = None
    co2 = emis = price = None

    for j, l in enumerate(rest):
        if duration is None and l and DUR_RE.match(l) and ("hr" in l or "min" in l):
            m = DUR_RE.match(l)
            duration = int(m.group(1) or 0) * 60 + int(m.group(2) or 0)
            continue
        if stops is None and STOPS_RE.match(l):
            stops = 0 if l.lower() == "nonstop" else int(l.split()[0])
            if stops > 0 and j + 1 < len(rest) and not CO2_RE.search(rest[j + 1]):
                layover = rest[j + 1]
            continue
        if co2 is None:
            m = CO2_RE.search(l)
            if m:
                co2 = int(m.group(1).replace(",", ""))
                continue
        if emis is None:
            m = EMIS_RE.search(l)
            if m:
                emis = int(m.group(1))
                continue
            if "avg emissions" in l.lower():
                emis = 0
                continue
        m = PRICE_RE.match(l)
        if m:
            price = int(m.group(1).replace(",", ""))

    if price is None or duration is None or stops is None:
        return None

    try:
        d0 = date.fromisoformat(flight_date_str)
        dep24, arr24 = to_24h(dep), to_24h(arr)
        arr_date = d0 + timedelta(days=arr_offset)
    except Exception:
        dep24, arr24 = dep, arr
        arr_date = flight_date_str

    is_self_transfer = bool(
        "self transfer" in text.lower() or
        "self-transfer" in text.lower() or
        "self transfer" in airline.lower() or
        "self-transfer" in airline.lower() or
        "separate tickets" in text.lower()
    )
    airline = clean_airline_name(airline)

    return {
        "dep_time": dep24,
        "arr_time": arr24,
        "arr_day_offset": arr_offset,
        "dep_datetime": f"{flight_date_str} {dep24}",
        "arr_datetime": f"{arr_date} {arr24}",
        "airline": airline,
        "is_self_transfer": is_self_transfer,
        "duration_min": duration,
        "stops": stops,
        "layover": layover or "",
        "emissions_pct": emis if emis is not None else "",
        "price_usd": price,
    }


def extract_price_insights(page) -> Dict[str, str]:
    """
    Extracts official Google Flights Price Insights & ML Prediction Advice directly from the Price Insights card:
    - price_labels: Google's exact heading (e.g. 'Prices are currently typical for your search', 'Prices are currently low for your search')
    - price_rating: Google's rating ('low', 'typical', 'high')
    - prediction_advice: Google's typical price range & status (e.g. 'The least expensive flights for similar trips usually cost between $130–190. ($149 is typical)')
    """
    try:
        target = page.locator('text=Prices are currently').first
        if target.count() > 0:
            # Click to expand card if collapsed
            try:
                chevron_or_parent = target.locator('xpath=ancestor::div[contains(@class, "IhZhl") or @role="heading"]/..')
                chevron_or_parent.first.click(timeout=1000)
                page.wait_for_timeout(600)
            except Exception:
                pass

            card = target.locator('xpath=ancestor::div[contains(@class, "L9Lk9b") or contains(@class, "IhZhl")]/../../..')
            text = card.inner_text() if card.count() > 0 else page.inner_text('body')

            # 1. Headline & Rating
            headline_m = re.search(r'Prices are currently\s+(low|typical|high)[^\n]*', text, re.I)
            if headline_m:
                headline = headline_m.group(0).strip()
                rating = headline_m.group(1).lower()
            else:
                headline = target.inner_text().strip()
                rating = 'low' if 'low' in headline.lower() else ('high' if 'high' in headline.lower() else 'typical')

            # 2. Similar trips range advice e.g. "The least expensive flights for similar trips to Rome usually cost between $130–190."
            range_m = re.search(r'usually cost between\s+\$?([\d,]+)(?:\s*(?:[-–—to]|and)\s*|\s+)\$?([\d,]+)', text, re.I)
            if not range_m:
                range_m = re.search(r'between\s+\$?([\d,]+)(?:\s*(?:[-–—to]|and)\s*|\s+)\$?([\d,]+)', text, re.I)

            indicator_m = re.search(r'\$?[\d,]+\s+is\s+(low|typical|high)', text, re.I)

            t_min = None
            t_max = None
            range_text = None
            if range_m:
                try:
                    t_min = float(range_m.group(1).replace(',', ''))
                    t_max = float(range_m.group(2).replace(',', ''))
                    range_text = f"The least expensive flights usually cost between ${t_min:.0f}–${t_max:.0f}."
                except Exception:
                    pass

            advice = ""
            if range_m and indicator_m:
                advice = f"{range_text} ({indicator_m.group(0).strip()})"
            elif range_m:
                advice = range_text
            elif indicator_m:
                advice = f"{indicator_m.group(0).strip()} for this route"
            else:
                # Look for booking timing advice
                timing_m = re.search(r'The cheapest time to book[^\n]*', text, re.I)
                unlikely_m = re.search(r'Prices are unlikely to drop[^\n]*', text, re.I)
                if timing_m:
                    advice = timing_m.group(0).strip()
                elif unlikely_m:
                    advice = unlikely_m.group(0).strip()
                else:
                    advice = headline

            return {
                "price_rating": rating,
                "price_labels": headline,
                "prediction_advice": advice,
                "typical_min": t_min,
                "typical_max": t_max,
                "range_text": range_text
            }
    except Exception as e:
        logger.warning(f"Failed extracting price insights: {e}")

    return {
        "price_rating": "typical",
        "price_labels": "Prices are currently typical for your search",
        "prediction_advice": "Prices are currently typical for this route",
        "typical_min": None,
        "typical_max": None,
        "range_text": None
    }


def evaluate_price_against_range(best_price: float, insights: Dict) -> Dict:
    """
    Compares the TRUE verified cheapest flight price against Google's authoritative typical range.
    Google's card initially evaluates the first/top flight (which is often expensive, e.g. $236 is high),
    so we re-evaluate using the true lowest price ($197) against Google's predicted bounds ($115 - $205):
    - best_price < typical_min: 'low'
    - typical_min <= best_price <= typical_max: 'typical'
    - best_price > typical_max: 'high'
    """
    t_min = insights.get("typical_min")
    t_max = insights.get("typical_max")
    range_text = insights.get("range_text")
    t_range_str = f"${t_min:.0f}–${t_max:.0f}" if (t_min is not None and t_max is not None) else ""

    if t_min is not None and t_max is not None:
        if best_price < t_min:
            rating = "low"
            label = "Prices are currently low for your search"
            status = f"${best_price:.0f} is low"
        elif best_price > t_max:
            rating = "high"
            label = "Prices are currently high for your search"
            status = f"${best_price:.0f} is high"
        else:
            rating = "typical"
            label = "Prices are currently typical for your search"
            status = f"${best_price:.0f} is typical"

        prefix = range_text or f"The least expensive flights usually cost between {t_range_str}."
        advice = f"{prefix} ({status})"
        return {
            "price_rating": rating,
            "price_labels": label,
            "prediction_advice": advice,
            "typical_min": t_min,
            "typical_max": t_max,
            "typical_range": t_range_str
        }

    return {
        "price_rating": insights.get("price_rating", "typical"),
        "price_labels": insights.get("price_labels", "Prices are currently typical for your search"),
        "prediction_advice": insights.get("prediction_advice", "Prices are currently typical for this route"),
        "typical_min": t_min,
        "typical_max": t_max,
        "typical_range": t_range_str
    }


def read_cheapest_flight(page, flight_date_str: str) -> Optional[Dict]:
    """
    Parses top flight candidates on page and strictly selects the TRUE MINIMUM price.
    Prevents picking high-priced sponsored / unsorted first items.
    """
    try:
        page.locator("li").filter(has_text=re.compile(r"\$\d")).first.wait_for(state="visible", timeout=4000)
    except Exception:
        pass

    rows = page.locator("li").filter(has_text=re.compile(r"\$\d"))
    count = min(rows.count(), 12)
    candidates = []
    for i in range(count):
        try:
            text = rows.nth(i).inner_text(timeout=1500)
        except Exception:
            continue
        if "AM" not in text and "PM" not in text:
            continue
        fl = parse_flight_text(text, flight_date_str)
        if fl:
            candidates.append(fl)
    
    if candidates:
        # Strictly return the absolute cheapest flight found among candidates
        return min(candidates, key=lambda f: f["price_usd"])
    return None


def scrape_cheapest_flight(
    origin: str,
    destination: str,
    flight_date: str,
    adults: int = 1,
    currency: str = "USD"
) -> Optional[Dict]:
    """Scrapes the TRUE cheapest flight for a single day."""
    res = scrape_30_days_range(
        origin=origin,
        destination=destination,
        start_date=flight_date,
        days_count=1,
        currency=currency,
        save_to_supabase=False
    )
    return res[0] if res else None


def _scrape_worker_chunk(
    worker_id: int,
    origin: str,
    destination: str,
    route_info: Dict,
    current_dt: date,
    day_indices: List[int],
    total_days: int,
    currency: str,
    save_to_supabase: bool,
    delay_sec: float,
    prog_lock: threading.Lock,
    prog_counter: List[int],
    on_progress: Optional[Callable[[int, int, dict], None]]
) -> List[Dict]:
    worker_results = []
    chunk_desc = f"{day_indices[0]} to {day_indices[-1]}" if day_indices else "none"
    logger.info(f"[Worker {worker_id}] Starting chunk: {len(day_indices)} days (Offset {chunk_desc})...")

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(f"http://localhost:{PORT}")
        context = browser.contexts[0] if browser.contexts else browser.new_context()

        for day_idx in day_indices:
            target_date_str = (current_dt + timedelta(days=day_idx)).strftime("%Y-%m-%d")
            url = (
                "https://www.google.com/travel/flights"
                f"?q=Flights%20from%20{origin}%20airport%20to%20{destination}%20airport%20on%20{target_date_str}%20oneway"
                f"&curr={currency}&hl=en&gl=eg"
            )

            # Fresh page per date to keep memory clean
            page = context.new_page()
            page.set_viewport_size({"width": 1400, "height": 900})

            try:
                page.goto(url, wait_until="domcontentloaded", timeout=20000)

                for label in ("Accept all", "Reject all"):
                    if click_if_exists(page.get_by_role("button", name=label), timeout=1000):
                        break

                page.wait_for_timeout(1000)

                # 1. Extract official Google Flights Price Insights FIRST (while Price Insights card is live on initial page)
                insights = extract_price_insights(page)

                # Inherit typical range across dates on the same route if missing on this specific date
                route_key = (origin, destination)
                with CACHE_LOCK:
                    if insights.get("typical_min") is not None:
                        ROUTE_RANGE_CACHE[route_key] = insights
                    elif route_key in ROUTE_RANGE_CACHE:
                        cached = ROUTE_RANGE_CACHE[route_key]
                        insights["typical_min"] = cached.get("typical_min")
                        insights["typical_max"] = cached.get("typical_max")
                        insights["range_text"] = cached.get("range_text")

                # 2. Click "Cheapest" tab and wait for Google Flights to re-sort
                try:
                    cheapest_tab = page.get_by_role("tab", name=re.compile("Cheapest", re.I))
                    if cheapest_tab.count() > 0:
                        cheapest_tab.first.click(timeout=4000)
                        page.wait_for_timeout(2000)
                except Exception:
                    pass

                page.mouse.wheel(0, 500)
                page.wait_for_timeout(600)

                best = read_cheapest_flight(page, target_date_str)
                if not best:
                    page.mouse.wheel(0, 500)
                    page.wait_for_timeout(800)
                    best = read_cheapest_flight(page, target_date_str)

                if best:
                    best_price = float(best["price_usd"])
                    # Compare true cheapest price against Google's authoritative typical range
                    eval_insights = evaluate_price_against_range(best_price, insights)

                    stops_count = best["stops"]
                    stops_label = "Nonstop" if stops_count == 0 else (f"{stops_count} stop" if stops_count == 1 else f"{stops_count} stops")
                    dur_h = best["duration_min"] // 60
                    dur_m = best["duration_min"] % 60
                    total_time_str = f"{dur_h}h {dur_m}m" if dur_h > 0 else f"{dur_m}m"

                    d0_obj = datetime.strptime(target_date_str, "%Y-%m-%d").date()
                    utc_today = datetime.now(timezone.utc).date()
                    days_before = max(0, (d0_obj - utc_today).days)
                    day_of_week = d0_obj.strftime("%A")
                    iata_code = get_airline_code(best["airline"])

                    record = {
                        "id": f"GF_{origin}_{destination}_{target_date_str}",
                        "origin_code": origin,
                        "origin_city": route_info.get("originCity", origin),
                        "origin_country": route_info.get("originCountry", "International"),
                        "departure_airport_name": f"{origin} International Airport",
                        "destination_code": destination,
                        "destination_city": route_info.get("destinationCity", destination),
                        "destination_country": route_info.get("destinationCountry", "International"),
                        "arrival_airport_name": f"{destination} Airport",
                        "departure_date": target_date_str,
                        "return_date": None,
                        "current_lowest_price": best_price,
                        "currency": currency,
                        "price_delta": 0.0,
                        "price_labels": eval_insights["price_labels"],
                        "price_rating": eval_insights["price_rating"],
                        "prediction_advice": eval_insights["prediction_advice"],
                        "typical_price_min": eval_insights.get("typical_min"),
                        "typical_price_max": eval_insights.get("typical_max"),
                        "typical_price_range": eval_insights.get("typical_range", ""),
                        "airline": best["airline"],
                        "airline_code": iata_code,
                        "airline_logo": f"https://www.gstatic.com/flights/airline_logos/70px/{iata_code}.png" if iata_code else None,
                        "stops": stops_label,
                        "stop_count": stops_count,
                        "stop_details": best.get("layover") or ("Direct Nonstop Flight" if stops_count == 0 else f"{stops_count} stop(s)"),
                        "is_self_transfer": best.get("is_self_transfer", False),
                        "departure_time": best["dep_time"],
                        "arrival_time": best["arr_time"],
                        "total_time": total_time_str,
                        "duration_minutes": best["duration_min"],
                        "days_before": days_before,
                        "day_of_week": day_of_week,
                        "distance_km": calculate_distance_km(origin, destination),
                        "source_url": url,
                        "adults": 1
                    }

                    # In-memory collection; saved in high-performance batch after chunk completion
                    record["saved_to_db"] = False

                    worker_results.append(record)
                    logger.info(f"[Worker {worker_id}] [OK] [{target_date_str}] Cheapest: ${record['current_lowest_price']} on {record['airline']} ({record['stops']}) | {record['price_rating'].upper()}")

                    with prog_lock:
                        prog_counter[0] += 1
                        if on_progress:
                            on_progress(prog_counter[0], total_days, record)
                else:
                    logger.warning(f"[Worker {worker_id}] No flights found for {target_date_str}")
                    with prog_lock:
                        prog_counter[0] += 1
                        if on_progress:
                            on_progress(prog_counter[0], total_days, {"date": target_date_str, "error": "No flights found"})

            except Exception as day_err:
                logger.error(f"[Worker {worker_id}] Error scraping date {target_date_str}: {day_err}")
                with prog_lock:
                    prog_counter[0] += 1
                    if on_progress:
                        on_progress(prog_counter[0], total_days, {"date": target_date_str, "error": str(day_err)})

            finally:
                try:
                    page.close()
                except Exception:
                    pass

            if delay_sec > 0:
                time.sleep(delay_sec)

    return worker_results


def scrape_30_days_range(
    origin: str,
    destination: str,
    start_date: Optional[str] = None,
    days_count: int = 30,
    currency: str = "USD",
    save_to_supabase: bool = True,
    delay_sec: float = 0.2,
    num_workers: int = 3,
    on_progress: Optional[Callable[[int, int, dict], None]] = None
) -> List[Dict]:
    """
    Parallel Scraper: divides 30 days into 3 workers with 10 days each:
    - Worker 1: Days 0..9 (10 days)
    - Worker 2: Days 10..19 (10 days)
    - Worker 3: Days 20..29 (10 days)
    """
    origin = origin.upper().strip()
    destination = destination.upper().strip()
    route_info = get_route(origin, destination)

    if start_date:
        current_dt = datetime.strptime(start_date, "%Y-%m-%d").date()
    else:
        current_dt = date.today()

    start_chrome()

    # Determine chunks: for 30 days, exactly 3 chunks of 10 days
    actual_workers = min(num_workers, days_count)
    chunk_size = (days_count + actual_workers - 1) // actual_workers
    chunks = []
    for w in range(actual_workers):
        start_idx = w * chunk_size
        end_idx = min(start_idx + chunk_size, days_count)
        if start_idx < days_count:
            chunks.append(list(range(start_idx, end_idx)))

    logger.info(f"Launching {len(chunks)} parallel workers for {origin}->{destination} ({days_count} days total, ~{chunk_size} days each)...")

    prog_lock = threading.Lock()
    prog_counter = [0]
    all_results = []

    t_start = time.time()
    with ThreadPoolExecutor(max_workers=len(chunks)) as executor:
        futures = [
            executor.submit(
                _scrape_worker_chunk,
                w_id + 1,
                origin,
                destination,
                route_info,
                current_dt,
                chunk,
                days_count,
                currency,
                save_to_supabase,
                delay_sec,
                prog_lock,
                prog_counter,
                on_progress
            )
            for w_id, chunk in enumerate(chunks)
        ]
        for f in futures:
            try:
                res = f.result()
                all_results.extend(res)
            except Exception as e:
                logger.error(f"Worker thread error: {e}")

    # Chronologically sort results
    all_results.sort(key=lambda r: r.get("departure_date", ""))
    total_elapsed = round(time.time() - t_start, 1)
    logger.info(f"[OK] Completed {len(all_results)} dates in parallel in {total_elapsed}s ({len(chunks)} workers, ~{chunk_size} days each)!")

    if save_to_supabase and all_results:
        try:
            cnt = database.save_flights_batch(all_results, trip_type="one-way")
            for r in all_results:
                r["saved_to_db"] = True
            logger.info(f"[Supabase DB] Batch saved {cnt} one-way flights for {origin}->{destination} in 1 query.")
        except Exception as batch_err:
            logger.error(f"[Supabase DB] Error batch saving {origin}->{destination}: {batch_err}")

    return all_results


def scrape_all_250_routes(
    save_to_supabase: bool = True,
    routes_subset: Optional[List[Dict]] = None,
    days_count: int = 30,
    on_route_progress: Optional[Callable[[int, int, str, dict], None]] = None,
    stop_checker: Optional[Callable[[], bool]] = None
) -> Dict:
    """Runs 30-day scans across all routes using Headless Chrome with resilience & auto-recovery."""
    target_routes = routes_subset or TOP_250_ROUTES
    total_routes = len(target_routes)
    total_saved = 0
    route_stats = {}

    try:
        for r_idx, route in enumerate(target_routes):
            if stop_checker and stop_checker():
                logger.info("Batch cancelled.")
                break

            # Periodically recycle Chrome to prevent memory bloat on CI/CD runners
            if r_idx > 0 and r_idx % 15 == 0:
                restart_chrome()

            orig = route["origin"]
            dest = route["destination"]
            route_key = f"{orig}-{dest}"

            def _day_cb(day_num, total_days, day_data):
                if on_route_progress:
                    on_route_progress(r_idx + 1, total_routes, route_key, {
                        "day": day_num,
                        "total_days": total_days,
                        "flight": day_data
                    })

            try:
                day_results = scrape_30_days_range(
                    origin=orig,
                    destination=dest,
                    days_count=days_count,
                    save_to_supabase=save_to_supabase,
                    delay_sec=0.3,
                    on_progress=_day_cb
                )
                total_saved += len(day_results)
                route_stats[route_key] = len(day_results)
            except Exception as route_err:
                logger.error(f"[ROUTE ERROR] Route {r_idx + 1}/{total_routes} ({route_key}) failed: {route_err}. Recovering Chrome and continuing...")
                restart_chrome()
                route_stats[route_key] = 0

    finally:
        kill_chrome()

    return {
        "total_routes_processed": len(route_stats),
        "total_saved_flights": total_saved,
        "details": route_stats
    }


def _scrape_round_trip_worker_chunk(
    worker_id: int,
    origin: str,
    destination: str,
    route_info: Dict,
    current_dt: date,
    day_indices: List[int],
    total_days: int,
    return_window_days: int,
    currency: str,
    save_to_supabase: bool,
    delay_sec: float,
    prog_lock: threading.Lock,
    prog_counter: List[int],
    on_progress: Optional[Callable[[int, int, dict], None]]
) -> List[Dict]:
    worker_results = []
    chunk_desc = f"{day_indices[0]} to {day_indices[-1]}" if day_indices else "none"
    logger.info(f"[RT Worker {worker_id}] Starting round-trip chunk: {len(day_indices)} departure days (Offset {chunk_desc})...")

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(f"http://localhost:{PORT}")
        context = browser.contexts[0] if browser.contexts else browser.new_context()

        for day_idx in day_indices:
            dep_dt = current_dt + timedelta(days=day_idx)
            dep_date_str = dep_dt.strftime("%Y-%m-%d")
            # Default initial return date (e.g. 7 days out)
            init_offset = min(7, return_window_days)
            init_ret_str = (dep_dt + timedelta(days=init_offset)).strftime("%Y-%m-%d")

            initial_url = (
                "https://www.google.com/travel/flights"
                f"?q=Flights%20from%20{origin}%20airport%20to%20{destination}%20airport%20departing%20{dep_date_str}%20returning%20{init_ret_str}"
                f"&curr={currency}&hl=en&gl=eg"
            )

            page = context.new_page()
            page.set_viewport_size({"width": 1400, "height": 900})

            try:
                page.goto(initial_url, wait_until="domcontentloaded", timeout=20000)

                for label in ("Accept all", "Reject all"):
                    if click_if_exists(page.get_by_role("button", name=label), timeout=1000):
                        break

                page.wait_for_timeout(1000)

                # 1. Open Return Date calendar to read all return day prices in window
                ret_input = page.locator("input[aria-label='Return']").first
                if ret_input.count() > 0:
                    ret_input.click(timeout=3000)
                    page.wait_for_timeout(1000)

                # Window: [dep_date + 1, ..., dep_date + return_window_days]
                window_dates = [(dep_dt + timedelta(days=d)).strftime("%Y-%m-%d") for d in range(1, return_window_days + 1)]
                date_prices = {}
                for d_str in window_dates:
                    cell = page.locator(f"[data-iso='{d_str}']")
                    if cell.count() > 0:
                        txt = cell.first.inner_text().replace("\n", " ")
                        m = re.search(r"\$([\d,]+)", txt)
                        if m:
                            p_val = int(m.group(1).replace(",", ""))
                            date_prices[d_str] = p_val

                if not date_prices:
                    # Fallback: if calendar didn't populate, use init_ret_str
                    best_ret_date = init_ret_str
                    cheapest_calendar_price = None
                else:
                    best_ret_date = min(date_prices.keys(), key=lambda d: date_prices[d])
                    cheapest_calendar_price = date_prices[best_ret_date]

                # 2. Navigate to the verified cheapest return date flight results
                target_url = (
                    "https://www.google.com/travel/flights"
                    f"?q=Flights%20from%20{origin}%20airport%20to%20{destination}%20airport%20departing%20{dep_date_str}%20returning%20{best_ret_date}"
                    f"&curr={currency}&hl=en&gl=eg"
                )

                if best_ret_date != init_ret_str or not date_prices:
                    page.goto(target_url, wait_until="domcontentloaded", timeout=20000)
                    page.wait_for_timeout(1200)
                else:
                    # Close the Return Date calendar dialog so Cheapest tab & flight cards are clickable
                    try:
                        page.keyboard.press("Escape")
                        page.wait_for_timeout(600)
                    except Exception:
                        page.goto(target_url, wait_until="domcontentloaded", timeout=20000)
                        page.wait_for_timeout(1200)

                # 3. Extract Price Insights
                insights = extract_price_insights(page)
                route_key = (origin, destination)
                with CACHE_LOCK:
                    if insights.get("typical_min") is not None:
                        ROUTE_RANGE_CACHE[route_key] = insights
                    elif route_key in ROUTE_RANGE_CACHE:
                        cached = ROUTE_RANGE_CACHE[route_key]
                        insights["typical_min"] = cached.get("typical_min")
                        insights["typical_max"] = cached.get("typical_max")
                        insights["range_text"] = cached.get("range_text")

                # 4. Click "Cheapest" tab if available
                try:
                    cheapest_tab = page.get_by_role("tab", name=re.compile("Cheapest", re.I))
                    if cheapest_tab.count() > 0:
                        cheapest_tab.first.click(timeout=4000)
                        page.wait_for_timeout(1800)
                except Exception:
                    pass

                page.mouse.wheel(0, 500)
                page.wait_for_timeout(600)

                best_flight = read_cheapest_flight(page, dep_date_str)
                if not best_flight:
                    page.mouse.wheel(0, 500)
                    page.wait_for_timeout(800)
                    best_flight = read_cheapest_flight(page, dep_date_str)

                # Determine final price and flight card details
                if best_flight:
                    flight_price = float(best_flight["price_usd"])
                    airline = best_flight["airline"]
                    stops_count = best_flight["stops"]
                    stops_label = "Nonstop" if stops_count == 0 else (f"{stops_count} stop" if stops_count == 1 else f"{stops_count} stops")
                    dur_h = best_flight["duration_min"] // 60
                    dur_m = best_flight["duration_min"] % 60
                    total_time_str = f"{dur_h}h {dur_m}m" if dur_h > 0 else f"{dur_m}m"
                    duration_min = best_flight["duration_min"]
                    is_self_transfer = best_flight.get("is_self_transfer", False)
                    dep_time = best_flight["dep_time"]
                    arr_time = best_flight["arr_time"]
                    stop_details = best_flight.get("layover") or ("Direct Nonstop Flight" if stops_count == 0 else f"{stops_count} stop(s)")
                elif cheapest_calendar_price:
                    flight_price = float(cheapest_calendar_price)
                    airline = "Unknown"
                    stops_count = None
                    stops_label = "Unknown"
                    total_time_str = "Unknown"
                    duration_min = None
                    is_self_transfer = False
                    dep_time = None
                    arr_time = None
                    stop_details = "Calendar price only"
                else:
                    flight_price = None

                if flight_price is not None:
                    utc_today = datetime.now(timezone.utc).date()
                    days_before = max(0, (dep_dt - utc_today).days)
                    day_of_week = dep_dt.strftime("%A")

                    # If date_prices found for window, save ALL return dates (1 to return_window_days)
                    # so the departure day is repeated for every return option!
                    if not date_prices:
                        date_prices = {best_ret_date: int(flight_price)}

                    saved_count_for_day = 0
                    for ret_d in window_dates:
                        if ret_d not in date_prices:
                            continue
                        ret_p = float(flight_price) if (ret_d == best_ret_date and best_flight) else float(date_prices[ret_d])
                        eval_insights = evaluate_price_against_range(ret_p, insights)
                        ret_url = (
                            "https://www.google.com/travel/flights"
                            f"?q=Flights%20from%20{origin}%20airport%20to%20{destination}%20airport%20departing%20{dep_date_str}%20returning%20{ret_d}"
                            f"&curr={currency}&hl=en&gl=eg"
                        )

                        if ret_d == best_ret_date:
                            card_airline = airline
                            card_stops = stops_label
                            card_stop_count = stops_count
                            card_details = stop_details
                            card_st = is_self_transfer
                            card_dep = dep_time
                            card_arr = arr_time
                            card_tot = total_time_str
                            card_dur = duration_min
                        else:
                            card_airline = airline
                            card_stops = stops_label
                            card_stop_count = stops_count
                            card_details = f"Round trip returning {ret_d}"
                            card_st = is_self_transfer
                            card_dep = dep_time
                            card_arr = arr_time
                            card_tot = total_time_str
                            card_dur = duration_min

                        iata_code = get_airline_code(card_airline)

                        record = {
                            "id": f"GF_RT_{origin}_{destination}_{dep_date_str}_{ret_d}",
                            "origin_code": origin,
                            "origin_city": route_info.get("originCity", origin),
                            "origin_country": route_info.get("originCountry", "International"),
                            "departure_airport_name": f"{origin} International Airport",
                            "destination_code": destination,
                            "destination_city": route_info.get("destinationCity", destination),
                            "destination_country": route_info.get("destinationCountry", "International"),
                            "arrival_airport_name": f"{destination} Airport",
                            "departure_date": dep_date_str,
                            "return_date": ret_d,
                            "current_lowest_price": ret_p,
                            "currency": currency,
                            "price_delta": 0.0,
                            "price_labels": eval_insights["price_labels"],
                            "price_rating": eval_insights["price_rating"],
                            "prediction_advice": eval_insights["prediction_advice"],
                            "typical_price_min": eval_insights.get("typical_min"),
                            "typical_price_max": eval_insights.get("typical_max"),
                            "typical_price_range": eval_insights.get("typical_range", ""),
                            "airline": card_airline,
                            "airline_code": iata_code,
                            "airline_logo": f"https://www.gstatic.com/flights/airline_logos/70px/{iata_code}.png" if iata_code else None,
                            "stops": card_stops,
                            "stop_count": card_stop_count,
                            "stop_details": card_details,
                            "is_self_transfer": card_st,
                            "departure_time": card_dep,
                            "arrival_time": card_arr,
                            "total_time": card_tot,
                            "duration_minutes": card_dur,
                            "days_before": days_before,
                            "day_of_week": day_of_week,
                            "distance_km": calculate_distance_km(origin, destination),
                            "source_url": ret_url,
                            "adults": 1
                        }

                        # In-memory collection; saved in high-performance batch after chunk completion
                        record["saved_to_db"] = False

                        worker_results.append(record)
                        saved_count_for_day += 1

                    logger.info(
                        f"[RT Worker {worker_id}] [OK] Dep {dep_date_str}: Saved {saved_count_for_day} return options "
                        f"(Cheapest: ${date_prices.get(best_ret_date)} on {best_ret_date}) | Airline: {airline}"
                    )

                    with prog_lock:
                        prog_counter[0] += 1
                        if on_progress:
                            on_progress(prog_counter[0], total_days, record)
                else:
                    logger.warning(f"[RT Worker {worker_id}] No round-trip flights found for dep {dep_date_str}")
                    with prog_lock:
                        prog_counter[0] += 1
                        if on_progress:
                            on_progress(prog_counter[0], total_days, {"date": dep_date_str, "error": "No flights found"})

            except Exception as day_err:
                logger.error(f"[RT Worker {worker_id}] Error scraping RT date {dep_date_str}: {day_err}")
                with prog_lock:
                    prog_counter[0] += 1
                    if on_progress:
                        on_progress(prog_counter[0], total_days, {"date": dep_date_str, "error": str(day_err)})

            finally:
                try:
                    page.close()
                except Exception:
                    pass

            if delay_sec > 0:
                time.sleep(delay_sec)

    return worker_results


def scrape_round_trip_range(
    origin: str,
    destination: str,
    start_date: Optional[str] = None,
    days_count: int = 14,
    return_window_days: int = 14,
    currency: str = "USD",
    save_to_supabase: bool = True,
    delay_sec: float = 0.2,
    num_workers: int = 3,
    on_progress: Optional[Callable[[int, int, dict], None]] = None
) -> List[Dict]:
    """
    Parallel Round-Trip Scraper:
    For each departure day i (0..days_count-1), checks return dates in window [i+1 .. i+return_window_days]
    (e.g., 1:[2..14], 2:[3..15], ...) and captures the cheapest round trip option.
    Divides departure days across num_workers (default 3).
    """
    origin = origin.upper().strip()
    destination = destination.upper().strip()
    route_info = get_route(origin, destination)

    if start_date:
        current_dt = datetime.strptime(start_date, "%Y-%m-%d").date()
    else:
        current_dt = date.today()

    start_chrome()

    actual_workers = min(num_workers, days_count)
    chunk_size = (days_count + actual_workers - 1) // actual_workers
    chunks = []
    for w in range(actual_workers):
        start_idx = w * chunk_size
        end_idx = min(start_idx + chunk_size, days_count)
        if start_idx < days_count:
            chunks.append(list(range(start_idx, end_idx)))

    logger.info(
        f"Launching {len(chunks)} parallel RT workers for {origin}->{destination} "
        f"({days_count} departure days, return window 1-{return_window_days}d)..."
    )

    prog_lock = threading.Lock()
    prog_counter = [0]
    all_results = []

    t_start = time.time()
    with ThreadPoolExecutor(max_workers=len(chunks)) as executor:
        futures = [
            executor.submit(
                _scrape_round_trip_worker_chunk,
                w_id + 1,
                origin,
                destination,
                route_info,
                current_dt,
                chunk,
                days_count,
                return_window_days,
                currency,
                save_to_supabase,
                delay_sec,
                prog_lock,
                prog_counter,
                on_progress
            )
            for w_id, chunk in enumerate(chunks)
        ]
        for f in futures:
            try:
                res = f.result()
                all_results.extend(res)
            except Exception as e:
                logger.error(f"RT Worker thread error: {e}")

    all_results.sort(key=lambda r: r.get("departure_date", ""))
    total_elapsed = round(time.time() - t_start, 1)
    logger.info(f"[OK] Completed {len(all_results)} round-trip dates in parallel in {total_elapsed}s!")

    if save_to_supabase and all_results:
        try:
            cnt = database.save_flights_batch(all_results, trip_type="round-trip")
            for r in all_results:
                r["saved_to_db"] = True
            logger.info(f"[Supabase DB] Batch saved {cnt} round-trip flights for {origin}->{destination} in 1 query.")
        except Exception as batch_err:
            logger.error(f"[Supabase DB] Error batch saving RT {origin}->{destination}: {batch_err}")

    return all_results


def scrape_all_250_routes_round_trip(
    save_to_supabase: bool = True,
    routes_subset: Optional[List[Dict]] = None,
    days_count: int = 14,
    return_window_days: int = 14,
    on_route_progress: Optional[Callable[[int, int, str, dict], None]] = None,
    stop_checker: Optional[Callable[[], bool]] = None
) -> Dict:
    """Runs round-trip scans across routes using Headless Chrome with resilience & auto-recovery."""
    target_routes = routes_subset or TOP_250_ROUTES
    total_routes = len(target_routes)
    total_saved = 0
    route_stats = {}

    try:
        for r_idx, route in enumerate(target_routes):
            if stop_checker and stop_checker():
                logger.info("Batch cancelled.")
                break

            # Periodically recycle Chrome to prevent memory bloat on CI/CD runners
            if r_idx > 0 and r_idx % 15 == 0:
                restart_chrome()

            orig = route["origin"]
            dest = route["destination"]
            route_key = f"{orig}-{dest}"

            def _day_cb(day_num, total_days, day_data):
                if on_route_progress:
                    on_route_progress(r_idx + 1, total_routes, route_key, {
                        "day": day_num,
                        "total_days": total_days,
                        "flight": day_data
                    })

            try:
                day_results = scrape_round_trip_range(
                    origin=orig,
                    destination=dest,
                    days_count=days_count,
                    return_window_days=return_window_days,
                    save_to_supabase=save_to_supabase,
                    delay_sec=0.3,
                    on_progress=_day_cb
                )
                total_saved += len(day_results)
                route_stats[route_key] = len(day_results)
            except Exception as route_err:
                logger.error(f"[ROUTE ERROR] RT Route {r_idx + 1}/{total_routes} ({route_key}) failed: {route_err}. Recovering Chrome and continuing...")
                restart_chrome()
                route_stats[route_key] = 0

    finally:
        kill_chrome()

    return {
        "total_routes_processed": len(route_stats),
        "total_saved_flights": total_saved,
        "details": route_stats
    }


if __name__ == "__main__":
    print("Testing TRUE Cheapest Flight Extraction (CAI -> CDG on 2026-11-05)...")
    t0 = time.time()
    rec = scrape_cheapest_flight("CAI", "CDG", "2026-11-05")
    elapsed = time.time() - t0
    if rec:
        print(f"\n[OK] DONE in {elapsed:.1f}s!")
        print(f"TRUE Cheapest: ${rec['current_lowest_price']} | Airline: {rec['airline']} | Stops: {rec['stops']} | Schedule: {rec['departure_time']}->{rec['arrival_time']}")
    else:
        print("No flight found.")
