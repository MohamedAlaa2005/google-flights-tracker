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
from typing import Optional, List, Dict, Callable, Set, Tuple

from playwright.sync_api import sync_playwright
from routes import get_route, TOP_250_ROUTES
import database

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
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

TIME_RE = re.compile(r"^(\d{1,2}:\d{2}(?:\s?[AP]M)?)\s?(\+\d)?$", re.I)
DUR_RE = re.compile(r"^(?:(\d+)\s*d\s*)?(?:(\d+)\s*hr)?\s*(?:(\d+)\s*min)?$", re.I)
STOPS_RE = re.compile(r"^(Nonstop|\d+\s+stops?)$", re.I)
CO2_RE = re.compile(r"([\d,]+)\s*kg CO2e", re.I)
EMIS_RE = re.compile(r"([+-]?\d+)%\s*emissions", re.I)
PRICE_RE = re.compile(r"(?:^|\bfrom\s+)\$(\d[\d,]*)(?:\s*(?:round\s*trip|one\s*way))?$", re.I)
BADGE_NOISE_RE = re.compile(
    r"^(self[\s-]*transfer|separate tickets.*|change of airport.*|overnight.*|arrives\b.*|departs\b.*|baggage.*|carry-on.*)$",
    re.I,
)

AIRLINE_IATA_MAP = {
    "aegean": "A3", "aer lingus": "EI", "aerolineas argentinas": "AR", "aeromexico": "AM",
    "air arabia": "G9", "air astana": "KC", "air blue": "PA", "air cairo": "SM",
    "air canada": "AC", "air china": "CA", "air europa": "UX", "air france": "AF",
    "air india": "AI", "air india express": "IX", "air macau": "NX", "air new zealand": "NZ",
    "air premia": "YP", "air seoul": "RS", "air serbia": "JU", "airasia": "AK",
    "airasia x": "D7", "airblue": "PA", "ajet": "VF", "akasa air": "QP",
    "alaska": "AS", "all nippon airways": "NH", "allegiant": "G4", "american": "AA",
    "ana": "NH", "arajet": "DM", "asiana": "OZ", "austrian": "OS",
    "avianca": "AV", "azul": "AD", "bamboo airways": "QH", "batik air": "ID",
    "british airways": "BA", "brussels airlines": "SN", "cathay pacific": "CX",
    "cebu pacific": "5J", "china airlines": "CI", "china eastern": "MU",
    "china southern": "CZ", "condor": "DE", "copa": "CM", "delta": "DL",
    "easyjet": "U2", "egyptair": "MS", "el al": "LY", "emirates": "EK",
    "ethiopian": "ET", "etihad": "EY", "eurowings": "EW", "eva air": "BR",
    "fiji airways": "FJ", "finnair": "AY", "fitsair": "8D", "flair airlines": "F8",
    "flyadeal": "F3", "flydubai": "FZ", "flynas": "XY", "flysafair": "FA",
    "frontier": "F9", "garuda indonesia": "GA", "gol": "G3",
    "green africa airways": "Q9", "gulf air": "GF", "hainan": "HU", "hawaiian": "HA",
    "hk express": "UO", "hong kong express": "UO", "iberia": "IB", "icelandair": "FI",
    "indigo": "6E", "ita": "AZ", "jal": "JL", "jazeera": "J9",
    "jazeera airways": "J9", "jeju air": "7C", "jet2": "LS", "jetblue": "B6",
    "jetstar": "JQ", "jin air": "LJ", "kenya airways": "KQ", "klm": "KL",
    "km malta airlines": "KM", "korean air": "KE", "kuwait airways": "KU", "latam": "LA",
    "lion": "JT", "lion air": "JT", "lot": "LO", "lufthansa": "LH",
    "malaysia airlines": "MH", "middle east airlines": "ME", "nesma airlines": "NE",
    "nile air": "NP", "norse atlantic": "N0", "norwegian": "DY", "oman air": "WY",
    "peach": "MM", "peach aviation": "MM", "pegasus": "PC", "philippine airlines": "PR",
    "play": "OG", "porter": "PD", "qantas": "QF", "qatar airways": "QR",
    "royal air maroc": "AT", "royal brunei": "BI", "royal jordanian": "RJ",
    "ryanair": "FR", "sas": "SK", "saudia": "SV", "scoot": "TR",
    "shenzhen": "ZH", "singapore airlines": "SQ", "sky airline": "H2", "sky express": "GQ",
    "skymark": "BC", "skymark airlines": "BC", "southwest": "WN", "spicejet": "SG",
    "spirit": "NK", "spring airlines": "9C", "srilankan": "UL", "sunexpress": "XQ",
    "swiss": "LX", "tap air portugal": "TP", "thai airways": "TG", "thai lion air": "SL",
    "thai vietjet air": "VZ", "transavia": "TO", "tui": "BY", "turkish airlines": "TK",
    "t'way air": "TW", "united": "UA", "us bangla airlines": "BS",
    "us-bangla airlines": "BS", "vietjet": "VJ", "vietnam airlines": "VN",
    "vietravel airlines": "VU", "virgin atlantic": "VS", "virgin australia": "VA",
    "viva": "VB", "viva aerobus": "VB", "volaris": "Y4", "volotea": "V7",
    "vueling": "VY", "westjet": "WS", "wizz air": "W6", "wizz air malta": "W4",
    "zipair": "ZG",
}

# Known airline prefixes/tokens used to split concatenated DOM spans (e.g. "LufthansaSWISS", "Aer LingusAmerican")
_KNOWN_AIRLINE_TOKENS = set(AIRLINE_IATA_MAP.keys()) | {"swiss", "british", "turkish", "air", "tap"}


def clean_airline_name(raw: str) -> str:
    """Strips codeshare 'Operated by ...' suffixes, splits concatenated airlines, and normalizes whitespace."""
    if not raw:
        return "Unknown"
    cleaned = re.sub(r"\s*Operated by.*$", "", raw, flags=re.I).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned:
        return "Unknown"

    parts = []
    for chunk in [p.strip() for p in cleaned.split(",") if p.strip()]:
        if chunk.lower() in _KNOWN_AIRLINE_TOKENS:
            parts.append(chunk)
            continue
        # Split CamelCase boundary only when both sides look like separate known airline names (not JetBlue/easyJet).
        candidate = re.sub(r"([a-z])([A-Z])", r"\1|\2", chunk)
        if "|" in candidate:
            subparts = [s.strip() for s in candidate.split("|") if s.strip()]
            if len(subparts) >= 2 and all(
                (sp.lower() in _KNOWN_AIRLINE_TOKENS or sp.isupper() or len(sp) >= 5)
                for sp in subparts
            ) and chunk.lower() not in AIRLINE_IATA_MAP:
                parts.extend(subparts)
                continue
        parts.append(chunk)

    return ", ".join(parts) if parts else "Unknown"


def get_airline_code(airline_name: str) -> Optional[str]:
    """Maps an airline name to its real 2-letter IATA code when known."""
    if not airline_name or airline_name in ("Unknown", "Multiple Airlines", "Google Flights"):
        return None
    low = airline_name.lower().strip()
    if low in AIRLINE_IATA_MAP:
        return AIRLINE_IATA_MAP[low]
    sorted_items = sorted(AIRLINE_IATA_MAP.items(), key=lambda kv: -len(kv[0]))
    for part in low.split(","):
        token = part.strip()
        if not token:
            continue
        if token in AIRLINE_IATA_MAP:
            return AIRLINE_IATA_MAP[token]
        for name_key, code in sorted_items:
            if token.startswith(name_key):
                return code
    return None


ROUTE_RANGE_CACHE: Dict = {}
CACHE_LOCK = threading.Lock()
_CONFIGURED_CONTEXT_IDS: Set[int] = set()
_CHROME_LOCK = threading.Lock()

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
    r_earth = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return int(round(r_earth * c))


CHROME_PROC = None


def kill_chrome():
    """Terminates Chrome process and cleans stale profile lock files."""
    global CHROME_PROC
    with _CHROME_LOCK:
        _CONFIGURED_CONTEXT_IDS.clear()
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

        try:
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/F", "/IM", "chrome.exe", "/T"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                subprocess.run(["pkill", "-9", "-f", f"remote-debugging-port={PORT}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                subprocess.run(["pkill", "-9", "-f", "chrome"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                subprocess.run(["pkill", "-9", "-f", "chromium"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass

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
    with _CHROME_LOCK:
        if chrome_ready():
            return CHROME_PROC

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

        logger.warning("Port 9222 not ready on first attempt. Killing zombies and retrying...")
        CHROME_PROC.kill()
        CHROME_PROC = None
        CHROME_PROC = subprocess.Popen(args)
        for _ in range(35):
            if chrome_ready():
                return CHROME_PROC
            time.sleep(0.3)

        raise TimeoutError("Chrome launched but port 9222 not ready after retry.")


def _abort_heavy_assets(route):
    """Block images, fonts, and media so pages load 3-5x faster with lower Chrome RAM."""
    try:
        if route.request.resource_type in ("image", "media", "font"):
            route.abort()
        else:
            route.continue_()
    except Exception:
        pass


def configure_context(context) -> None:
    """Install one-time asset blocking on a Playwright BrowserContext."""
    ctx_id = id(context)
    with CACHE_LOCK:
        if ctx_id in _CONFIGURED_CONTEXT_IDS:
            return
        _CONFIGURED_CONTEXT_IDS.add(ctx_id)
    try:
        context.route("**/*", _abort_heavy_assets)
    except Exception:
        pass


def click_if_exists(locator, timeout=1000):
    try:
        if locator.count() > 0:
            locator.first.click(timeout=timeout)
            return True
    except Exception:
        pass
    return False


def dismiss_consent_if_present(page) -> None:
    """Only attempt consent click if consent dialog/URL is actually present (avoids 2s blind wait)."""
    try:
        if "consent.google" not in page.url and page.locator("button:has-text('Accept all'), button:has-text('Reject all')").count() == 0:
            return
        for label in ("Accept all", "Reject all"):
            if click_if_exists(page.get_by_role("button", name=label), timeout=800):
                break
    except Exception:
        pass


def to_24h(t: str) -> str:
    clean = t.replace("\u202f", "").replace("\xa0", "").replace(" ", "").upper()
    if clean.endswith(("AM", "PM")):
        return datetime.strptime(clean, "%I:%M%p").strftime("%H:%M")
    return datetime.strptime(clean, "%H:%M").strftime("%H:%M")


def parse_flight_text(text: str, flight_date_str: str) -> Optional[Dict]:
    """Parses Google Flights flight card text cleanly, skipping self-transfer badges for airline."""
    lines = [
        l.replace("\u202f", " ").replace("\xa0", " ").strip()
        for l in text.split("\n")
        if l.strip() and l.strip() not in ("–", "-", "—")
    ]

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

    airline = ""
    rest_start = last_idx + 1
    for idx in range(last_idx + 1, len(lines)):
        cand = lines[idx]
        if re.match(r"^\+\d+$", cand):
            if arr_offset == 0:
                arr_offset = int(cand[1:])
            continue
        if BADGE_NOISE_RE.match(cand):
            continue
        if (
            (DUR_RE.match(cand) and ("hr" in cand.lower() or "min" in cand.lower()))
            or STOPS_RE.match(cand)
            or PRICE_RE.match(cand)
            or CO2_RE.search(cand)
        ):
            rest_start = idx
            break
        airline = cand
        rest_start = idx + 1
        break

    rest = lines[rest_start:]

    duration = stops = layover = None
    co2 = emis = price = None

    for j, l in enumerate(rest):
        if duration is None and l and DUR_RE.match(l) and ("hr" in l.lower() or "min" in l.lower()):
            m = DUR_RE.match(l)
            days_v = int(m.group(1) or 0)
            hrs_v = int(m.group(2) or 0)
            mins_v = int(m.group(3) or 0)
            duration = days_v * 1440 + hrs_v * 60 + mins_v
            continue
        if stops is None and STOPS_RE.match(l):
            stops = 0 if l.lower() == "nonstop" else int(l.split()[0])
            if stops > 0 and j + 1 < len(rest) and not CO2_RE.search(rest[j + 1]) and not PRICE_RE.match(rest[j + 1]):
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
        elif price is None and "$" in l and "usually" not in l.lower() and "co2" not in l.lower():
            m2 = re.search(r"\$(\d[\d,]*)", l)
            if m2:
                price = int(m2.group(1).replace(",", ""))

    if price is None or duration is None or stops is None:
        return None

    try:
        d0 = date.fromisoformat(flight_date_str)
        dep24, arr24 = to_24h(dep), to_24h(arr)
        arr_date = d0 + timedelta(days=arr_offset)
    except Exception:
        dep24, arr24 = dep, arr
        arr_date = flight_date_str

    low_text = text.lower()
    is_self_transfer = bool(
        "self transfer" in low_text
        or "self-transfer" in low_text
        or "separate tickets" in low_text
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
    """Extracts official Google Flights Price Insights with tight bounded timeouts (never 30s hang)."""
    default = {
        "price_rating": "typical",
        "price_labels": "Prices are currently typical for your search",
        "prediction_advice": "Prices are currently typical for this route",
        "typical_min": None,
        "typical_max": None,
        "range_text": None,
    }
    try:
        target = page.locator("text=Prices are currently").first
        if target.count() == 0:
            return default

        # Expand collapsed card if needed with strict 600ms timeout
        try:
            chevron_or_parent = target.locator('xpath=ancestor::div[contains(@class, "IhZhl") or @role="heading"]/..')
            if chevron_or_parent.count() > 0:
                chevron_or_parent.first.click(timeout=600)
                page.wait_for_timeout(250)
        except Exception:
            pass

        text = ""
        try:
            card = target.locator('xpath=ancestor::div[contains(@class, "L9Lk9b") or contains(@class, "IhZhl")]/../../..')
            if card.count() > 0:
                text = card.first.inner_text(timeout=1200)
        except Exception:
            text = ""

        if not text:
            try:
                text = target.inner_text(timeout=800)
            except Exception:
                return default

        headline_m = re.search(r"Prices are currently\s+(low|typical|high)[^\n]*", text, re.I)
        if headline_m:
            headline = headline_m.group(0).strip()
            rating = headline_m.group(1).lower()
        else:
            headline = text.splitlines()[0].strip() if text else default["price_labels"]
            rating = "low" if "low" in headline.lower() else ("high" if "high" in headline.lower() else "typical")

        range_m = re.search(r"usually cost between\s+\$?([\d,]+)(?:\s*(?:[-–—to]|and)\s*|\s+)\$?([\d,]+)", text, re.I)
        if not range_m:
            range_m = re.search(r"between\s+\$?([\d,]+)(?:\s*(?:[-–—to]|and)\s*|\s+)\$?([\d,]+)", text, re.I)
        indicator_m = re.search(r"\$?[\d,]+\s+is\s+(low|typical|high)", text, re.I)

        t_min = t_max = range_text = None
        if range_m:
            try:
                t_min = float(range_m.group(1).replace(",", ""))
                t_max = float(range_m.group(2).replace(",", ""))
                range_text = f"The least expensive flights usually cost between ${t_min:.0f}–${t_max:.0f}."
            except Exception:
                pass

        if range_m and indicator_m:
            advice = f"{range_text} ({indicator_m.group(0).strip()})"
        elif range_m:
            advice = range_text
        elif indicator_m:
            advice = f"{indicator_m.group(0).strip()} for this route"
        else:
            timing_m = re.search(r"The cheapest time to book[^\n]*", text, re.I)
            unlikely_m = re.search(r"Prices are unlikely to drop[^\n]*", text, re.I)
            advice = (timing_m or unlikely_m).group(0).strip() if (timing_m or unlikely_m) else headline

        return {
            "price_rating": rating,
            "price_labels": headline,
            "prediction_advice": advice,
            "typical_min": t_min,
            "typical_max": t_max,
            "range_text": range_text,
        }
    except Exception as e:
        logger.debug("Price insights extraction skipped/timed out: %s", e)
        return default


def evaluate_price_against_range(best_price: float, insights: Dict) -> Dict:
    """Compares true cheapest flight price against Google's authoritative typical bounds."""
    t_min = insights.get("typical_min")
    t_max = insights.get("typical_max")
    range_text = insights.get("range_text")
    t_range_str = f"${t_min:.0f}–${t_max:.0f}" if (t_min is not None and t_max is not None) else ""

    if t_min is not None and t_max is not None:
        if best_price < t_min:
            rating, label, status = "low", "Prices are currently low for your search", f"${best_price:.0f} is low"
        elif best_price > t_max:
            rating, label, status = "high", "Prices are currently high for your search", f"${best_price:.0f} is high"
        else:
            rating, label, status = "typical", "Prices are currently typical for your search", f"${best_price:.0f} is typical"

        prefix = range_text or f"The least expensive flights usually cost between {t_range_str}."
        return {
            "price_rating": rating,
            "price_labels": label,
            "prediction_advice": f"{prefix} ({status})",
            "typical_min": t_min,
            "typical_max": t_max,
            "typical_range": t_range_str,
        }

    return {
        "price_rating": insights.get("price_rating", "typical"),
        "price_labels": insights.get("price_labels", "Prices are currently typical for your search"),
        "prediction_advice": insights.get("prediction_advice", "Prices are currently typical for this route"),
        "typical_min": t_min,
        "typical_max": t_max,
        "typical_range": t_range_str,
    }


def read_flight_options(page, flight_date_str: str) -> Tuple[Optional[Dict], Optional[float]]:
    """Scan up to 25 flight cards and return `(absolute_cheapest, cheapest_nonstop_price)`."""
    try:
        page.locator("li").filter(has_text=re.compile(r"\$\d")).first.wait_for(state="visible", timeout=3000)
    except Exception:
        pass

    rows = page.locator("li").filter(has_text=re.compile(r"\$\d"))
    count = min(rows.count(), 25)
    candidates = []
    for i in range(count):
        try:
            text = rows.nth(i).inner_text(timeout=900)
        except Exception:
            continue
        if "AM" not in text and "PM" not in text and ":" not in text:
            continue
        fl = parse_flight_text(text, flight_date_str)
        if fl:
            candidates.append(fl)

    if not candidates:
        return None, None
    best = min(candidates, key=lambda f: f["price_usd"])
    nonstop_prices = [float(f["price_usd"]) for f in candidates if f["stops"] == 0]
    cheapest_nonstop = min(nonstop_prices) if nonstop_prices else None
    return best, cheapest_nonstop


def read_cheapest_flight(page, flight_date_str: str) -> Optional[Dict]:
    """Backwards-compatible wrapper returning strictly the minimum-price flight card."""
    best, _ = read_flight_options(page, flight_date_str)
    return best


def scrape_cheapest_flight(
    origin: str,
    destination: str,
    flight_date: str,
    adults: int = 1,
    currency: str = "USD",
) -> Optional[Dict]:
    """Scrapes the TRUE cheapest flight for a single day."""
    res = scrape_30_days_range(
        origin=origin,
        destination=destination,
        start_date=flight_date,
        days_count=1,
        currency=currency,
        save_to_supabase=False,
    )
    return res[0] if res else None


def _page_explicitly_empty(page) -> bool:
    try:
        empty_loc = page.locator("text=/No flights found|No options matching|No results returned/i")
        return empty_loc.count() > 0
    except Exception:
        return False


def _scrape_single_oneway_date(
    context,
    origin: str,
    destination: str,
    route_info: Dict,
    target_date_str: str,
    currency: str,
    max_retries: int = 2,
) -> Optional[Dict]:
    url = (
        "https://www.google.com/travel/flights"
        f"?q=Flights%20from%20{origin}%20airport%20to%20{destination}%20airport%20on%20{target_date_str}%20oneway"
        f"&curr={currency}&hl=en&gl=eg"
    )
    for attempt in range(max_retries + 1):
        page = context.new_page()
        page.set_viewport_size({"width": 1400, "height": 900})
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=20000)
            dismiss_consent_if_present(page)

            try:
                page.locator("li").filter(has_text=re.compile(r"\$\d")).first.wait_for(state="visible", timeout=5500)
            except Exception:
                if _page_explicitly_empty(page):
                    return None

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

            try:
                cheapest_tab = page.get_by_role("tab", name=re.compile("Cheapest", re.I))
                if cheapest_tab.count() > 0:
                    cheapest_tab.first.click(timeout=2500)
                    page.wait_for_timeout(750)
            except Exception:
                pass

            page.mouse.wheel(0, 500)
            page.wait_for_timeout(300)

            best, cheapest_nonstop = read_flight_options(page, target_date_str)
            if not best:
                page.mouse.wheel(0, 600)
                page.wait_for_timeout(600)
                best, cheapest_nonstop = read_flight_options(page, target_date_str)

            if best:
                best_price = float(best["price_usd"])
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

                return {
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
                    "cheapest_nonstop_price": cheapest_nonstop,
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
                    "adults": 1,
                    "saved_to_db": False,
                }
        except Exception as err:
            logger.debug("[%s->%s %s] attempt %d failed: %s", origin, destination, target_date_str, attempt + 1, err)
        finally:
            try:
                page.close()
            except Exception:
                pass

        if attempt < max_retries:
            time.sleep(0.8 + attempt * 0.7)

    return None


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
    on_progress: Optional[Callable[[int, int, dict], None]],
) -> List[Dict]:
    worker_results = []
    chunk_desc = f"{day_indices[0]} to {day_indices[-1]}" if day_indices else "none"
    logger.info(f"[Worker {worker_id}] Starting chunk: {len(day_indices)} days (Offset {chunk_desc})...")

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(f"http://localhost:{PORT}")
        context = browser.contexts[0] if browser.contexts else browser.new_context()
        configure_context(context)

        for day_idx in day_indices:
            target_date_str = (current_dt + timedelta(days=day_idx)).strftime("%Y-%m-%d")
            record = _scrape_single_oneway_date(
                context=context,
                origin=origin,
                destination=destination,
                route_info=route_info,
                target_date_str=target_date_str,
                currency=currency,
                max_retries=2,
            )

            if record:
                worker_results.append(record)
                logger.info(
                    f"[Worker {worker_id}] [OK] [{target_date_str}] Cheapest: ${record['current_lowest_price']} "
                    f"on {record['airline']} ({record['stops']}) | {record['price_rating'].upper()}"
                )
                with prog_lock:
                    prog_counter[0] += 1
                    if on_progress:
                        on_progress(prog_counter[0], total_days, record)
            else:
                logger.warning(f"[Worker {worker_id}] No flights found for {target_date_str} after retries")
                with prog_lock:
                    prog_counter[0] += 1
                    if on_progress:
                        on_progress(prog_counter[0], total_days, {"date": target_date_str, "error": "No flights found"})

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
    existing_dates: Optional[Set[str]] = None,
    on_progress: Optional[Callable[[int, int, dict], None]] = None,
) -> List[Dict]:
    """Parallel 30-day one-way scraper using UTC-consistent date alignment and retries."""
    origin = origin.upper().strip()
    destination = destination.upper().strip()
    route_info = get_route(origin, destination)

    if start_date:
        current_dt = datetime.strptime(start_date, "%Y-%m-%d").date()
    else:
        current_dt = datetime.now(timezone.utc).date()

    pending_indices = [
        idx
        for idx in range(days_count)
        if not existing_dates or (current_dt + timedelta(days=idx)).strftime("%Y-%m-%d") not in existing_dates
    ]
    if not pending_indices:
        logger.info(f"[SKIP] {origin}->{destination}: all {days_count} dates already scraped today.")
        return []

    start_chrome()

    actual_workers = min(num_workers, len(pending_indices))
    chunk_size = (len(pending_indices) + actual_workers - 1) // actual_workers
    chunks = [pending_indices[i : i + chunk_size] for i in range(0, len(pending_indices), chunk_size)]

    logger.info(
        f"Launching {len(chunks)} parallel workers for {origin}->{destination} "
        f"({len(pending_indices)}/{days_count} days pending)..."
    )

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
                len(pending_indices),
                currency,
                save_to_supabase,
                delay_sec,
                prog_lock,
                prog_counter,
                on_progress,
            )
            for w_id, chunk in enumerate(chunks)
        ]
        for f in futures:
            try:
                all_results.extend(f.result())
            except Exception as e:
                logger.error(f"Worker thread error: {e}")

    all_results.sort(key=lambda r: r.get("departure_date", ""))
    total_elapsed = round(time.time() - t_start, 1)
    logger.info(f"[OK] Completed {len(all_results)}/{len(pending_indices)} dates in {total_elapsed}s!")

    if save_to_supabase and all_results:
        try:
            cnt = database.save_flights_batch(all_results, trip_type="one-way")
            for r in all_results:
                r["saved_to_db"] = True
            logger.info(f"[Supabase DB] Batch saved {cnt} one-way flights for {origin}->{destination}.")
        except Exception as batch_err:
            logger.error(f"[Supabase DB] Error batch saving {origin}->{destination}: {batch_err}")

    return all_results


def scrape_all_250_routes(
    save_to_supabase: bool = True,
    routes_subset: Optional[List[Dict]] = None,
    days_count: int = 30,
    delay_sec: float = 0.2,
    existing_dates_by_route: Optional[Dict[Tuple[str, str], Set[str]]] = None,
    on_route_progress: Optional[Callable[[int, int, str, dict], None]] = None,
    stop_checker: Optional[Callable[[], bool]] = None,
) -> Dict:
    """Runs 30-day scans across routes with Chrome recycling and route-level retry."""
    target_routes = routes_subset or TOP_250_ROUTES
    total_routes = len(target_routes)
    total_saved = 0
    route_stats = {}

    try:
        for r_idx, route in enumerate(target_routes):
            if stop_checker and stop_checker():
                logger.info("Batch cancelled.")
                break

            if r_idx > 0 and r_idx % 20 == 0:
                restart_chrome()

            orig = route["origin"]
            dest = route["destination"]
            route_key = f"{orig}-{dest}"
            existing = existing_dates_by_route.get((orig, dest)) if existing_dates_by_route else None

            def _day_cb(day_num, total_days, day_data):
                if on_route_progress:
                    on_route_progress(
                        r_idx + 1,
                        total_routes,
                        route_key,
                        {"day": day_num, "total_days": total_days, "flight": day_data},
                    )

            day_results: List[Dict] = []
            for route_attempt in range(2):
                try:
                    day_results = scrape_30_days_range(
                        origin=orig,
                        destination=dest,
                        days_count=days_count,
                        save_to_supabase=save_to_supabase,
                        delay_sec=delay_sec,
                        existing_dates=existing,
                        on_progress=_day_cb,
                    )
                    if day_results or existing or route_attempt == 1:
                        break
                    logger.warning(f"[ROUTE RETRY] {route_key} returned 0 dates; recycling Chrome and retrying...")
                    restart_chrome()
                except Exception as route_err:
                    logger.error(
                        f"[ROUTE ERROR] Route {r_idx + 1}/{total_routes} ({route_key}) attempt {route_attempt + 1} failed: {route_err}"
                    )
                    restart_chrome()

            total_saved += len(day_results)
            route_stats[route_key] = len(day_results)

    finally:
        kill_chrome()

    return {
        "total_routes_processed": len(route_stats),
        "total_saved_flights": total_saved,
        "details": route_stats,
    }


def _scrape_single_rt_date(
    context,
    origin: str,
    destination: str,
    route_info: Dict,
    dep_dt: date,
    return_window_days: int,
    currency: str,
    max_retries: int = 2,
) -> List[Dict]:
    dep_date_str = dep_dt.strftime("%Y-%m-%d")
    init_offset = min(7, return_window_days)
    init_ret_str = (dep_dt + timedelta(days=init_offset)).strftime("%Y-%m-%d")
    initial_url = (
        "https://www.google.com/travel/flights"
        f"?q=Flights%20from%20{origin}%20airport%20to%20{destination}%20airport%20departing%20{dep_date_str}%20returning%20{init_ret_str}"
        f"&curr={currency}&hl=en&gl=eg"
    )
    window_dates = [(dep_dt + timedelta(days=d)).strftime("%Y-%m-%d") for d in range(1, return_window_days + 1)]

    for attempt in range(max_retries + 1):
        page = context.new_page()
        page.set_viewport_size({"width": 1400, "height": 900})
        try:
            page.goto(initial_url, wait_until="domcontentloaded", timeout=20000)
            dismiss_consent_if_present(page)

            try:
                page.locator("input[aria-label='Return'], li").first.wait_for(state="visible", timeout=5000)
            except Exception:
                pass

            ret_input = page.locator("input[aria-label='Return']").first
            if ret_input.count() > 0:
                try:
                    ret_input.click(timeout=2500)
                    try:
                        page.locator(f"[data-iso='{window_dates[-1]}']").filter(has_text="$").first.wait_for(state="visible", timeout=2200)
                    except Exception:
                        page.wait_for_timeout(500)
                except Exception:
                    pass

            raw_cells = page.evaluate(
                """(dates) => {
                    const out = {};
                    for (const d of dates) {
                        const el = document.querySelector(`[data-iso="${d}"]`);
                        if (el) out[d] = el.innerText || "";
                    }
                    return out;
                }""",
                window_dates,
            )
            date_prices = {}
            for d_str, txt in (raw_cells or {}).items():
                m = re.search(r"\$([\d,]+)", txt.replace("\n", " "))
                if m:
                    date_prices[d_str] = int(m.group(1).replace(",", ""))

            if not date_prices:
                best_ret_date = init_ret_str
                cheapest_calendar_price = None
            else:
                best_ret_date = min(date_prices.keys(), key=lambda d: date_prices[d])
                cheapest_calendar_price = date_prices[best_ret_date]

            target_url = (
                "https://www.google.com/travel/flights"
                f"?q=Flights%20from%20{origin}%20airport%20to%20{destination}%20airport%20departing%20{dep_date_str}%20returning%20{best_ret_date}"
                f"&curr={currency}&hl=en&gl=eg"
            )
            navigated_target = False
            if best_ret_date != init_ret_str or not date_prices:
                page.goto(target_url, wait_until="domcontentloaded", timeout=20000)
                dismiss_consent_if_present(page)
                navigated_target = True
                try:
                    page.locator("li").filter(has_text=re.compile(r"\$\d")).first.wait_for(state="visible", timeout=7000)
                except Exception:
                    pass
            else:
                try:
                    page.keyboard.press("Escape")
                    page.locator("li").filter(has_text=re.compile(r"\$\d")).first.wait_for(state="visible", timeout=3500)
                except Exception:
                    page.goto(target_url, wait_until="domcontentloaded", timeout=20000)
                    dismiss_consent_if_present(page)
                    navigated_target = True
                    try:
                        page.locator("li").filter(has_text=re.compile(r"\$\d")).first.wait_for(state="visible", timeout=7000)
                    except Exception:
                        pass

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

            try:
                cheapest_tab = page.get_by_role("tab", name=re.compile("Cheapest", re.I))
                if cheapest_tab.count() > 0:
                    cheapest_tab.first.click(timeout=2500)
                    page.wait_for_timeout(800)
            except Exception:
                pass

            page.mouse.wheel(0, 500)
            page.wait_for_timeout(300)

            best_flight, cheapest_nonstop = read_flight_options(page, dep_date_str)
            if not best_flight:
                page.mouse.wheel(0, 600)
                page.wait_for_timeout(600)
                best_flight, cheapest_nonstop = read_flight_options(page, dep_date_str)

            if not best_flight:
                try:
                    best_tab = page.get_by_role("tab", name=re.compile("Best", re.I))
                    if best_tab.count() > 0:
                        best_tab.first.click(timeout=2500)
                        page.wait_for_timeout(800)
                        best_flight, cheapest_nonstop = read_flight_options(page, dep_date_str)
                except Exception:
                    pass

            if not best_flight and not navigated_target:
                try:
                    page.goto(target_url, wait_until="domcontentloaded", timeout=20000)
                    dismiss_consent_if_present(page)
                    page.locator("li").filter(has_text=re.compile(r"\$\d")).first.wait_for(state="visible", timeout=7000)
                    page.mouse.wheel(0, 500)
                    page.wait_for_timeout(400)
                    best_flight, cheapest_nonstop = read_flight_options(page, dep_date_str)
                except Exception:
                    pass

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
            elif cheapest_calendar_price and attempt == max_retries:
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
                cheapest_nonstop = None
            else:
                flight_price = None

            if flight_price is not None:
                utc_today = datetime.now(timezone.utc).date()
                days_before = max(0, (dep_dt - utc_today).days)
                day_of_week = dep_dt.strftime("%A")
                if not date_prices:
                    date_prices = {best_ret_date: int(flight_price)}

                iata_code = get_airline_code(airline)
                dist_km = calculate_distance_km(origin, destination)
                records = []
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
                    records.append(
                        {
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
                            "cheapest_nonstop_price": cheapest_nonstop if ret_d == best_ret_date else None,
                            "currency": currency,
                            "price_delta": 0.0,
                            "price_labels": eval_insights["price_labels"],
                            "price_rating": eval_insights["price_rating"],
                            "prediction_advice": eval_insights["prediction_advice"],
                            "typical_price_min": eval_insights.get("typical_min"),
                            "typical_price_max": eval_insights.get("typical_max"),
                            "typical_price_range": eval_insights.get("typical_range", ""),
                            "airline": airline,
                            "airline_code": iata_code,
                            "airline_logo": f"https://www.gstatic.com/flights/airline_logos/70px/{iata_code}.png" if iata_code else None,
                            "stops": stops_label,
                            "stop_count": stops_count,
                            "stop_details": stop_details if ret_d == best_ret_date else f"Round trip returning {ret_d}",
                            "is_self_transfer": is_self_transfer,
                            "departure_time": dep_time,
                            "arrival_time": arr_time,
                            "total_time": total_time_str,
                            "duration_minutes": duration_min,
                            "days_before": days_before,
                            "day_of_week": day_of_week,
                            "distance_km": dist_km,
                            "source_url": ret_url,
                            "adults": 1,
                            "saved_to_db": False,
                        }
                    )
                if records:
                    return records
        except Exception as err:
            logger.debug("[RT %s->%s %s] attempt %d failed: %s", origin, destination, dep_date_str, attempt + 1, err)
        finally:
            try:
                page.close()
            except Exception:
                pass

        if attempt < max_retries:
            time.sleep(0.8 + attempt * 0.7)

    return []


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
    on_progress: Optional[Callable[[int, int, dict], None]],
) -> List[Dict]:
    worker_results = []
    chunk_desc = f"{day_indices[0]} to {day_indices[-1]}" if day_indices else "none"
    logger.info(f"[RT Worker {worker_id}] Starting round-trip chunk: {len(day_indices)} departure days (Offset {chunk_desc})...")

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(f"http://localhost:{PORT}")
        context = browser.contexts[0] if browser.contexts else browser.new_context()
        configure_context(context)

        for day_idx in day_indices:
            dep_dt = current_dt + timedelta(days=day_idx)
            dep_date_str = dep_dt.strftime("%Y-%m-%d")
            day_records = _scrape_single_rt_date(
                context=context,
                origin=origin,
                destination=destination,
                route_info=route_info,
                dep_dt=dep_dt,
                return_window_days=return_window_days,
                currency=currency,
                max_retries=2,
            )

            if day_records:
                worker_results.extend(day_records)
                best_rec = min(day_records, key=lambda r: r["current_lowest_price"])
                logger.info(
                    f"[RT Worker {worker_id}] [OK] Dep {dep_date_str}: Saved {len(day_records)} return options "
                    f"(Cheapest: ${best_rec['current_lowest_price']} on {best_rec['return_date']}) | Airline: {best_rec['airline']}"
                )
                with prog_lock:
                    prog_counter[0] += 1
                    if on_progress:
                        on_progress(prog_counter[0], total_days, best_rec)
            else:
                logger.warning(f"[RT Worker {worker_id}] No round-trip flights found for dep {dep_date_str}")
                with prog_lock:
                    prog_counter[0] += 1
                    if on_progress:
                        on_progress(prog_counter[0], total_days, {"date": dep_date_str, "error": "No flights found"})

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
    existing_dates: Optional[Set[str]] = None,
    on_progress: Optional[Callable[[int, int, dict], None]] = None,
) -> List[Dict]:
    """Parallel Round-Trip Scraper with UTC alignment, asset blocking, and retries."""
    origin = origin.upper().strip()
    destination = destination.upper().strip()
    route_info = get_route(origin, destination)

    if start_date:
        current_dt = datetime.strptime(start_date, "%Y-%m-%d").date()
    else:
        current_dt = datetime.now(timezone.utc).date()

    pending_indices = [
        idx
        for idx in range(days_count)
        if not existing_dates or (current_dt + timedelta(days=idx)).strftime("%Y-%m-%d") not in existing_dates
    ]
    if not pending_indices:
        logger.info(f"[RT SKIP] {origin}->{destination}: all {days_count} departure dates already scraped today.")
        return []

    start_chrome()

    actual_workers = min(num_workers, len(pending_indices))
    chunk_size = (len(pending_indices) + actual_workers - 1) // actual_workers
    chunks = [pending_indices[i : i + chunk_size] for i in range(0, len(pending_indices), chunk_size)]

    logger.info(
        f"Launching {len(chunks)} parallel RT workers for {origin}->{destination} "
        f"({len(pending_indices)}/{days_count} departure days, return window 1-{return_window_days}d)..."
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
                len(pending_indices),
                return_window_days,
                currency,
                save_to_supabase,
                delay_sec,
                prog_lock,
                prog_counter,
                on_progress,
            )
            for w_id, chunk in enumerate(chunks)
        ]
        for f in futures:
            try:
                all_results.extend(f.result())
            except Exception as e:
                logger.error(f"RT Worker thread error: {e}")

    all_results.sort(key=lambda r: r.get("departure_date", ""))
    total_elapsed = round(time.time() - t_start, 1)
    logger.info(f"[OK] Completed {len(all_results)} round-trip rows in parallel in {total_elapsed}s!")

    if save_to_supabase and all_results:
        try:
            cnt = database.save_flights_batch(all_results, trip_type="round-trip")
            for r in all_results:
                r["saved_to_db"] = True
            logger.info(f"[Supabase DB] Batch saved {cnt} round-trip flights for {origin}->{destination}.")
        except Exception as batch_err:
            logger.error(f"[Supabase DB] Error batch saving RT {origin}->{destination}: {batch_err}")

    return all_results


def scrape_all_250_routes_round_trip(
    save_to_supabase: bool = True,
    routes_subset: Optional[List[Dict]] = None,
    days_count: int = 14,
    return_window_days: int = 14,
    delay_sec: float = 0.2,
    existing_dates_by_route: Optional[Dict[Tuple[str, str], Set[str]]] = None,
    on_route_progress: Optional[Callable[[int, int, str, dict], None]] = None,
    stop_checker: Optional[Callable[[], bool]] = None,
) -> Dict:
    """Runs round-trip scans across routes with Chrome recycling and route-level retry."""
    target_routes = routes_subset or TOP_250_ROUTES
    total_routes = len(target_routes)
    total_saved = 0
    route_stats = {}

    try:
        for r_idx, route in enumerate(target_routes):
            if stop_checker and stop_checker():
                logger.info("Batch cancelled.")
                break

            if r_idx > 0 and r_idx % 20 == 0:
                restart_chrome()

            orig = route["origin"]
            dest = route["destination"]
            route_key = f"{orig}-{dest}"
            existing = existing_dates_by_route.get((orig, dest)) if existing_dates_by_route else None

            def _day_cb(day_num, total_days, day_data):
                if on_route_progress:
                    on_route_progress(
                        r_idx + 1,
                        total_routes,
                        route_key,
                        {"day": day_num, "total_days": total_days, "flight": day_data},
                    )

            day_results: List[Dict] = []
            for route_attempt in range(2):
                try:
                    day_results = scrape_round_trip_range(
                        origin=orig,
                        destination=dest,
                        days_count=days_count,
                        return_window_days=return_window_days,
                        save_to_supabase=save_to_supabase,
                        delay_sec=delay_sec,
                        existing_dates=existing,
                        on_progress=_day_cb,
                    )
                    if day_results or existing or route_attempt == 1:
                        break
                    logger.warning(f"[RT ROUTE RETRY] {route_key} returned 0 rows; recycling Chrome and retrying...")
                    restart_chrome()
                except Exception as route_err:
                    logger.error(
                        f"[ROUTE ERROR] RT Route {r_idx + 1}/{total_routes} ({route_key}) attempt {route_attempt + 1} failed: {route_err}"
                    )
                    restart_chrome()

            total_saved += len(day_results)
            route_stats[route_key] = len(day_results)

    finally:
        kill_chrome()

    return {
        "total_routes_processed": len(route_stats),
        "total_saved_flights": total_saved,
        "details": route_stats,
    }


if __name__ == "__main__":
    print("Testing TRUE Cheapest Flight Extraction (CAI -> CDG)...")
    t0 = time.time()
    rec = scrape_cheapest_flight("CAI", "CDG", (datetime.now(timezone.utc).date() + timedelta(days=7)).strftime("%Y-%m-%d"))
    elapsed = time.time() - t0
    if rec:
        print(f"\n[OK] DONE in {elapsed:.1f}s!")
        print(
            f"TRUE Cheapest: ${rec['current_lowest_price']} (nonstop: {rec.get('cheapest_nonstop_price')}) | "
            f"Airline: {rec['airline']} | Stops: {rec['stops']} | Schedule: {rec['departure_time']}->{rec['arrival_time']}"
        )
    else:
        print("No flight found.")
