"""BookMyShow all-India fast collector: every theatre, shows, booked seats,
ticket prices and collection (movie-wise / theatre-wise / state-wise).

Flow (single run, no AWS, no proxies needed):
  1. GET https://in.bookmyshow.com/cinemas  -> embedded __INITIAL_STATE__
     contains ALL 3,139 BMS venues (code, name, city, state) in one request.
  2. GET /api/v3/mobile/showtimes/byvenue?dateCode=&venueCode=&appCode=WEB
     for every venue (JSON, ~15KB, session ids + category prices).
  3. POST services-in.bookmyshow.com/doTrans.aspx GETSEATLAYOUT per show,
     AES-256-CBC decrypt, count booked seats per area and multiply by the
     exact category price (AreaCatCode -> CurPrice) to get collection.
  4. Aggregate -> movie-stats / theatre-stats / state-stats + Excel.

Usage:
    python fast_scrape.py                 # today (IST), all India
    python fast_scrape.py --date 20261219
    python fast_scrape.py --limit 100     # quick test on first 100 venues
"""
import argparse, base64, collections, datetime, json, os, random, re, sys, threading, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from curl_cffi import requests
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

AES_KEY = b"kYp3s6v9y$B&E)H+MbQeThWmZq4t7w!z"
AES_IV = b"\x00" * 16
DOTRANS = "https://services-in.bookmyshow.com/doTrans.aspx"
DOTRANS_ALT = "https://services-in.bms.bz/doTrans.aspx"   # separate host, no rate limit
SHOWTIMES_API = "https://in.bookmyshow.com/api/v3/mobile/showtimes/byvenue"
VENUES_PAGE = "https://in.bookmyshow.com/cinemas"
SITE = "https://in.bookmyshow.com"
HDR = {"Accept": "application/json", "Referer": "https://in.bookmyshow.com/",
       "Origin": "https://in.bookmyshow.com"}
PROFILES = ["chrome", "chrome99", "chrome110", "chrome124", "chrome131"]

# ---- public proxy rotation (spreads requests over many IPs so BMS throttles less) ----
PROXY_LIST = []
PROXY_LOCK = threading.Lock()
PROXY_SOURCES = [
    # --- GitHub raw lists (the big aggregators the search engines index) ---
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/https.txt",
    "https://raw.githubusercontent.com/clarketm/proxy-list/master/proxy-list-raw.txt",
    "https://raw.githubusercontent.com/ShiftyTR/Proxy-List/master/http.txt",
    "https://raw.githubusercontent.com/ShiftyTR/Proxy-List/master/https.txt",
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt",
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/https.txt",
    "https://raw.githubusercontent.com/zloi-user/hideip.me/main/http.txt",
    "https://raw.githubusercontent.com/hendrikb-gr/ProxyList/master/list.txt",
    "https://raw.githubusercontent.com/BerylBravo/proxy-list/main/proxies.txt",
    "https://raw.githubusercontent.com/SaalimAli786/Proxy-Lists/main/http.txt",
    "https://raw.githubusercontent.com/proxy4parsing/proxy-list/main/http.txt",
    # --- API endpoints (proxy aggregators) ---
    "https://api.proxyscrape.com/v2/?request=getproxies&protocol=http&timeout=5000&country=all",
    "https://api.proxyscrape.com/v2/?request=getproxies&protocol=http&timeout=10000&country=all&ssl=all&anonymity=all",
    "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http&timeout=7000&country=all&ssl=all&anonymity=elite",
    "https://www.proxy-list.download/api/v1/get?type=http",
    "https://www.proxy-list.download/api/v1/get?type=https",
    "https://spys.me/proxy.txt",
    "http://pubproxy.com/api/proxy?limit=20&format=txt&type=http",
    # --- HTML proxy sites (regex-extracted ip:port pairs) ---
    "https://free-proxy-list.net/",
    "https://sslproxies.org/",
    "https://www.us-proxy.org/",
    "https://proxyspace.pro/http.txt",
    "https://proxyspace.pro/https.txt",
    # --- India-focused sources (BMS is an Indian site - local IPs get kinder
    #     routing/throttling than the random global mix above) ---
    "https://geonode.com/free-proxy-list/india",
    "https://proxy5.net/free-proxy/india",
    "https://api.proxyscrape.com/v2/?request=getproxies&protocol=http&timeout=5000&country=IN",
    "https://www.proxy-list.download/api/v1/get?type=http&country=IN",
]


def pick_proxy(i=0):
    """Return a curl_cffi proxies dict for request attempt i, or None when
    proxies are disabled / unavailable (direct connection)."""
    with PROXY_LOCK:
        if not PROXY_LIST:
            return None
        p = PROXY_LIST[i % len(PROXY_LIST)]
    return {"http": p, "https": p}


def fetch_public_proxies(limit=60, timeout=8):
    """Pull free public HTTP proxies from every source in PROXY_SOURCES and
    keep the ones that actually answer a BMS request. Returns a list of
    'http://ip:port' strings, deduplicated across all sources."""
    ip_port = re.compile(r"(\d{1,3}(?:\.\d{1,3}){3}):\d*")
    candidates, seen = [], set()

    def add(ip, port):
        key = f"{ip}:{port}"
        if re.match(r"^\d{1,3}(\.\d{1,3}){3}$", ip) and key not in seen:
            seen.add(key)
            candidates.append("http://" + key)

    for url in PROXY_SOURCES:
        try:
            r = requests.get(url, impersonate="chrome", timeout=12)
            if r.status_code != 200:
                continue
            text = r.text
            if "<html" in text[:500].lower():     # HTML site -> grab ip/port pairs
                for m in re.finditer(
                        r"(\d{1,3}(?:\.\d{1,3}){3})\D{1,30}(\d{2,5})", text):
                    add(m.group(1), m.group(2))
                continue
            for line in text.splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "://" in line:
                    line = line.split("://", 1)[1]
                line = line.rstrip("/")
                parts = re.split(r"[:\s]+", line)
                if len(parts) >= 2 and ip_port.match(parts[0] + ":"):
                    add(parts[0], parts[1].split("/")[0])
                elif re.match(r"^\d{1,3}(\.\d{1,3}){3}:\d{2,5}$", line):
                    ip, port = line.split(":")
                    add(ip, port)
        except Exception:
            continue
    log(f"proxy sources: {len(candidates)} unique ip:port candidates")
    random.shuffle(candidates)
    candidates = candidates[:limit * 6]          # cap validation work

    def test(p):
        try:
            r = requests.get(VENUES_PAGE, proxies={"http": p, "https": p},
                             impersonate="chrome", timeout=timeout)
            return p if r.status_code < 500 else None
        except Exception:
            return None

    good = []
    with ThreadPoolExecutor(max_workers=12) as tp:  # validate in parallel
        for res in tp.map(test, candidates):
            if res and len(good) < limit:
                good.append(res)
    return good


STOP = threading.Event()
LOCK = threading.Lock()
STATE = {"venue_done": 0, "seat_done": 0, "seat_ok": 0, "seat_fail": 0,
         "http_429": 0, "http_503": 0, "sessions": 0}
COOLDOWN_UNTIL = 0.0
THROTTLE_STREAK = 0
HOST_503_STREAK = {DOTRANS_ALT: 0, DOTRANS: 0}
HOST_DOWN_UNTIL = {DOTRANS_ALT: 0.0, DOTRANS: 0.0}
T0 = time.time()


def _pick_host(i, prefer_main=False):
    """Pick a healthy seat host; bypass either host while its circuit is open."""
    now = time.monotonic()
    primary = DOTRANS if prefer_main else DOTRANS_ALT
    backup = DOTRANS_ALT if prefer_main else DOTRANS
    p_down = now < HOST_DOWN_UNTIL.get(primary, 0.0)
    b_down = now < HOST_DOWN_UNTIL.get(backup, 0.0)
    if p_down and not b_down:
        return backup, True
    if b_down and not p_down:
        return primary, False
    if prefer_main:
        return (DOTRANS if i % 2 == 0 else DOTRANS_ALT), False
    return (DOTRANS_ALT if (i == 0 or (i % 2 == 0 and i < 5)) else DOTRANS), False


def _note_host_503(url):
    """Open a 120s circuit breaker on a host returning sustained 503s."""
    opened = False
    both_down = False
    with LOCK:
        STATE["http_503"] += 1
        HOST_503_STREAK[url] = HOST_503_STREAK.get(url, 0) + 1
        now = time.monotonic()
        if HOST_503_STREAK[url] >= 15 and now >= HOST_DOWN_UNTIL.get(url, 0.0):
            HOST_DOWN_UNTIL[url] = now + 120.0
            HOST_503_STREAK[url] = 0
            opened = True
        both_down = (now < HOST_DOWN_UNTIL.get(DOTRANS_ALT, 0.0)
                     and now < HOST_DOWN_UNTIL.get(DOTRANS, 0.0))
    if opened:
        log(f"circuit-open 120s for {url} (sustained HTTP 503) - routing to backup host")
    if both_down:
        _note_throttle(503, count_503=False)


def _note_host_ok(url):
    with LOCK:
        HOST_503_STREAK[url] = 0
        if HOST_DOWN_UNTIL.get(url, 0.0):
            HOST_DOWN_UNTIL[url] = 0.0


def _wait_cooldown():
    # No global freeze on 429 — rely on per-worker jittered sleep so healthy capacity isn't stalled.
    return


def _note_throttle(status, count_503=True):
    """Track 429/503 counts cleanly without freezing all worker threads."""
    with LOCK:
        if status == 429:
            STATE["http_429"] += 1
        elif status == 503 and count_503:
            STATE["http_503"] += 1


def _note_ok():
    return


def log(msg):
    print(f"[{time.time() - T0:6.1f}s] {msg}", flush=True)


# --------------------------------------------------------------------------
# 1. venue discovery (all India, one request)
# --------------------------------------------------------------------------
def extract_initial_state(html):
    start = html.find("window.__INITIAL_STATE__ = ")
    if start < 0:
        return None
    start = html.find("{", start)
    depth = 0
    instr = False
    esc = False
    for i in range(start, len(html)):
        ch = html[i]
        if instr:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                instr = False
        else:
            if ch == '"':
                instr = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return json.loads(html[start:i + 1])
    return None


def find_venues(obj):
    if isinstance(obj, dict):
        v = obj.get("venues")
        if (isinstance(v, list) and v and isinstance(v[0], dict)
                and "VenueCode" in v[0]):
            return v
        for val in obj.values():
            r = find_venues(val)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for val in obj[:60]:
            r = find_venues(val)
            if r is not None:
                return r
    return None


def fetch_venues():
    cache = "all-venues.json"
    # datacenter IPs (CI runners) get throttled harder than home IPs - retry
    # with growing timeouts, alternating proxy and direct so one bad route
    # can't sink the whole round
    for attempt, tmo in enumerate((40, 70, 110)):
        try:
            proxies = pick_proxy(attempt) if attempt % 2 == 0 else None
            r = requests.get(VENUES_PAGE, proxies=proxies, impersonate="chrome", timeout=tmo)
            if r.status_code == 200:
                venues = find_venues(extract_initial_state(r.text))
                if venues:
                    slim = [{"code": v["VenueCode"], "name": v["VenueName"],
                             "city": v.get("City", ""), "state": v.get("State", ""),
                             "region": v.get("RegionCode", ""),
                             "down": str(v.get("isDown", "")).lower() == "true"}
                            for v in venues]
                    # the national /cinemas page can be a SUBSET of the full list
                    # gathered from city pages - merge instead of overwriting
                    if os.path.exists(cache):
                        try:
                            merged = {v["code"]: v for v in json.load(open(cache, encoding="utf-8"))}
                            for v in slim:
                                merged[v["code"]] = v
                            slim = list(merged.values())
                        except Exception:
                            pass
                    json.dump(slim, open(cache, "w", encoding="utf-8"), ensure_ascii=False)
                    return slim
                log(f"venue page 200 but no venues parsed (attempt {attempt + 1})")
            else:
                log(f"venue page HTTP {r.status_code} (attempt {attempt + 1})")
        except Exception as e:
            log(f"venue page fetch failed (attempt {attempt + 1}): {e}")
    if os.path.exists(cache):
        log(f"using cached venues from {cache}")
        return json.load(open(cache, encoding="utf-8"))
    raise SystemExit("cannot load venue list")


# --------------------------------------------------------------------------
# 2 + 3. showtimes + seat layout
# --------------------------------------------------------------------------
TL = threading.local()


def sess():
    s = getattr(TL, "s", None)
    if s is None:
        s = requests.Session(impersonate="chrome")
        TL.s = s
    return s


def get_json(url, params, attempts=6):
    for i in range(attempts):
        try:
            # last two attempts go direct so dead proxies can't blank a venue
            r = sess().get(url, params=params, headers=HDR,
                           proxies=pick_proxy(i) if i < attempts - 2 else None,
                           impersonate=PROFILES[i % len(PROFILES)], timeout=15)
            if r.status_code == 200:
                return r.json()
            if r.status_code == 429:
                with LOCK:
                    STATE["http_429"] += 1
                time.sleep(0.6 + random.random() * 0.8 + 0.3 * i)
            else:
                time.sleep(0.3 + 0.3 * i)
        except Exception:
            time.sleep(0.3 + 0.3 * i)
    return None


def parse_showtimes(data, venue, date):
    """rows for every show of this venue on date (API or HTML state shape)."""
    rows = []
    if isinstance(data, dict) and isinstance(data.get("showDetailsTransformed"), dict):
        sds = [data["showDetailsTransformed"]]
    else:
        sds = (data or {}).get("ShowDetails") or []
    for sd in sds:
        if sd.get("Date") and str(sd.get("Date")) != date:
            continue
        for ev in (sd.get("Event") or []):
            title = (ev.get("EventTitle") or "").strip()
            for ce in (ev.get("ChildEvents") or []):
                film = (ce.get("EventName") or title).strip()
                et = ce.get("EventCode") or ev.get("EventGroup") or ""
                for st in (ce.get("ShowTimes") or []):
                    sid = st.get("SessionId")
                    if not sid:
                        continue
                    cats = {}
                    prices = []
                    for c in (st.get("Categories") or []):
                        try:
                            p = float(c.get("CurPrice") or 0)
                        except (TypeError, ValueError):
                            p = 0.0
                        code = str(c.get("AreaCatCode") or "").strip()
                        if p > 0:
                            prices.append(p)
                            if code:
                                cats[code] = p
                    try:
                        mp = float(st.get("MinPrice") or 0)
                    except (TypeError, ValueError):
                        mp = 0.0
                    avg_price = sum(prices) / len(prices) if prices else mp
                    rows.append({
                        "film": title or film, "variant": film, "et": et,
                        "city": venue["city"], "state": venue["state"],
                        "venue": venue["name"], "venueCode": venue["code"],
                        "date": date, "time": st.get("ShowTime") or "",
                        "session": str(sid), "price": round(avg_price, 2),
                        "min_price": mp,
                        "max_price": _f(st.get("MaxPrice")),
                        "cats": cats,
                    })
    return rows


def _f(x):
    try:
        return float(x or 0)
    except (TypeError, ValueError):
        return 0.0


HTML_HDR = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Referer": SITE + "/",
            # classic 403-bypass headers (cheap and harmless; Akamai mostly keys
            # on IP reputation + TLS fingerprint, but these slip past simpler
            # WAF rules at zero cost)
            "X-Forwarded-For": "103.216.82.19",
            "X-Real-IP": "103.216.82.19"}


def fetch_showtimes_html(venue, date, max_hops=4):
    """Showtimes for one venue via its buytickets HTML page (the mobile JSON
    API is rate-limited on this IP; HTML pages are not).  Returns list
    (possibly empty) or None when the page could not be resolved."""
    region = (venue.get("region") or "x").lower()
    cur = f"{SITE}/cinemas/{region}/x/buytickets/{venue['code']}/{date}"
    r = None
    for _ in range(max_hops):
        # try the rotating proxy first, then fall back to a direct connection
        # so a dead free proxy never costs us a venue's showtimes
        r = None
        for attempt in range(4):
            proxies = pick_proxy(attempt) if attempt < 3 else None   # attempt 3 = direct
            try:
                resp = sess().get(cur, headers=HTML_HDR, proxies=proxies, impersonate="chrome",
                                  timeout=20, allow_redirects=False)
                if resp.status_code in (429, 503):    # BMS throttling -> back off & retry
                    time.sleep(0.6 + 0.5 * attempt)
                    continue
                r = resp
                break
            except Exception:
                if attempt == 3:            # direct also failed -> give up on this hop
                    return None
                time.sleep(0.4 + 0.4 * attempt)
        if r is None:                       # every attempt throttled or failed
            return None
        if r.status_code in (301, 302, 303, 307, 308):
            loc = r.headers.get("location")
            if not loc:
                return []
            cur = loc if loc.startswith("http") else SITE + loc
            continue
        break
    if r is None:
        return None
    if r.status_code != 200:
        time.sleep(0.4)
        return None
    if len(r.content) > 1_000_000:      # redirect to national /cinemas page
        return []
    st = extract_initial_state(r.text)
    if not st:
        return []
    api = st.get("venueShowtimesFunctionalApi") or {}
    for qk, qv in (api.get("queries") or {}).items():
        if qk.startswith("getShowtimesByVenue") and isinstance(qv, dict):
            data = qv.get("data")
            if data:
                return parse_showtimes(data, venue, date)
    return []


def decrypt_layout(b64):
    raw = base64.b64decode(b64)
    dec = Cipher(algorithms.AES(AES_KEY), modes.CBC(AES_IV)).decryptor()
    padded = dec.update(raw) + dec.finalize()
    pad = padded[-1]
    if 1 <= pad <= 16:
        padded = padded[:-pad]
    return padded.decode("utf-8", errors="replace")


def parse_layout(plain):
    """Decode BookMyShow seat-layout plaintext (verified against BMS's own
    frontend parser, module 86558):

      area line : description:areaId:areaCode:areaNumber:selected:selSeats[:sofaSeats]
      row line  : rowId:rowNumber:seat:seat:...
      seat token: <areaId><status><seatNumber>[+<cinemaSeatNo>[+<ranking>]]

    status (the single digit right after the area letter):
      0 gangway, 1 available, 2 booked/held, 3 other category,
      4 best seat, 7 handicapped, 8 companion, 9 social distancing

    Returns dict: total (non-gangway), booked (status==2), status_counts,
    areas {areaId: {area, code, total, booked}}.
    """
    if "||" in plain:
        areas_part, rows_part = plain.split("||", 1)
    else:
        areas_part, rows_part = "", plain
    areas = {}
    for a in areas_part.split("|"):
        f = a.split(":")
        if len(f) >= 3:
            areas[f[1].strip()] = {"area": f[0].strip(), "code": f[2].strip(),
                                   "total": 0, "booked": 0}
    status_counts = collections.Counter()
    total = booked = 0
    for row in re.split(r"[;|]", rows_part):
        f = row.strip().split(":")
        if len(f) < 3:
            continue
        for tok in f[2:]:
            tok = tok.strip()
            if len(tok) < 2 or not tok[0].isalnum():
                continue
            area = tok[0]
            status = int(tok[1]) if tok[1].isdigit() else 1
            status_counts[status] += 1
            if status == 0:
                continue
            total += 1
            a = areas.get(area)
            if a is None:
                a = areas[area] = {"area": area, "code": "", "total": 0, "booked": 0}
            a["total"] += 1
            if status == 2:
                booked += 1
                a["booked"] += 1
    return {"total": total, "booked": booked,
            "status_counts": dict(status_counts), "areas": areas}


def _price_for(cats, code):
    """Exact category price for an area code (from showtime Categories)."""
    if not cats:
        return None
    if code in cats:
        return cats[code]
    c0 = code.lstrip("0") or "0"
    for k, v in cats.items():
        if (k.lstrip("0") or "0") == c0:
            return v
    if code.upper() in cats:
        return cats[code.upper()]
    for k, v in cats.items():
        if k.upper() == code.upper():
            return v
    return None


def seat_call(row, attempts=6, prefer_main=False, req_timeout=15):
    form = {
        "strAppCode": "WEB", "lngTransactionIdentifier": "0",
        "strCommand": "GETSEATLAYOUT", "strVenueCode": row["venueCode"],
        "strParam1": row["session"], "strParam2": "WEB",
        "strParam3": "", "strParam4": "", "strParam5": "Y",
        "strParam6": "Y", "strParam7": "N", "strParam8": "",
        "strParam9": "", "strParam10": "", "strFormat": "json",
    }
    last = ""
    for i in range(attempts):
        if STOP.is_set():
            return None
        _wait_cooldown()
        url, bypassed = _pick_host(i, prefer_main=prefer_main)
        try:
            # last two attempts go direct, so dead free proxies can't wipe a show's seats
            r = sess().post(url, data=form, headers=HDR,
                            proxies=pick_proxy(i) if i < attempts - 2 else None,
                            impersonate=PROFILES[i % len(PROFILES)], timeout=req_timeout)
            if r.status_code == 429:
                last = "HTTP 429"
                _note_throttle(429)
                time.sleep(0.8 + random.random() * 1.0 + 0.5 * i)
                continue
            if r.status_code == 503:
                last = "HTTP 503"
                _note_host_503(url)
                # Fast failover to backup host without pointless sleep if other host is healthy
                other = DOTRANS if url == DOTRANS_ALT else DOTRANS_ALT
                if time.monotonic() < HOST_DOWN_UNTIL.get(other, 0.0):
                    time.sleep(0.6 + random.random() * 0.8 + 0.5 * i)
                continue
            if r.status_code != 200:
                last = f"HTTP {r.status_code}"
                time.sleep(0.2 + 0.2 * i)
                continue
            _note_host_ok(url)
            _note_ok()
            bms = (r.json() or {}).get("BookMyShow", {})
            if str(bms.get("blnSuccess", "")).lower() != "true" or not bms.get("strData"):
                last = f"{bms.get('blnSuccess')}/{bms.get('intException')}"
                if str(bms.get("intException")) in ("3", "1135"):
                    time.sleep(0.25)
                    continue
                return None
            plain = decrypt_layout(bms["strData"])
            parsed = parse_layout(plain)
            cats = row.get("cats") or {}
            areas_out = []
            coll = 0.0
            unpriced = 0
            price_min = price_max = None
            for aid, a in parsed["areas"].items():
                p = _price_for(cats, a["code"])
                if p is not None:
                    price_min = p if price_min is None else min(price_min, p)
                    price_max = p if price_max is None else max(price_max, p)
                c_a = (a["booked"] * p) if p is not None else 0.0
                if a["booked"] and p is None:
                    unpriced += a["booked"]
                coll += c_a
                areas_out.append({
                    "area": a["area"], "areaId": aid, "areaCode": a["code"],
                    "price": p, "seats": a["total"], "booked": a["booked"],
                    "collection": round(c_a, 2) if p is not None else None})
            out = dict(row)
            out.pop("cats", None)
            out.update({
                "seats_total": parsed["total"], "seats_booked": parsed["booked"],
                "collection": round(coll, 2), "unpriced_booked": unpriced,
                "price_min": price_min, "price_max": price_max,
                "status_counts": parsed["status_counts"], "areas": areas_out})
            return out
        except Exception as e:
            last = str(e)[:60]
            time.sleep(0.25 + 0.25 * i)
    return {"_err": last, "session": row["session"], "venueCode": row["venueCode"]}


# --------------------------------------------------------------------------
# aggregation / reports
# --------------------------------------------------------------------------
def load_jsonl(path):
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except Exception:
                    pass
    return out


def write_jsonl(path, rows):
    with open(path, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def aggregate(date, outdir="."):
    """Join show listing + corrected seat layouts.  Every theatre/movie/state
    that had a show is included; seats_booked and collection are exact
    (status==2 seats x exact area-category price); no averages."""
    def _latest_wins(rows):
        """Rows accumulate across rounds/fills - newest fetched_at wins."""
        out = {}
        for r in rows:
            k = (r.get("venueCode"), str(r.get("session")))
            prev = out.get(k)
            if prev is None or r.get("fetched_at", 0) >= prev.get("fetched_at", 0):
                out[k] = r
        return out

    shows = _latest_wins(load_jsonl(os.path.join(outdir, f"shows-{date}.jsonl")))
    seats = _latest_wins(load_jsonl(os.path.join(outdir, f"seats-{date}.jsonl")))

    movies, theatres, states, tmovie = {}, {}, {}, {}
    tier_rows = []
    show_rows = []
    region_by_code = {}
    if os.path.exists(os.path.join(outdir, "all-venues.json")):
        try:
            for v in json.load(open(os.path.join(outdir, "all-venues.json"), encoding="utf-8")):
                region_by_code[v.get("code")] = (v.get("region") or "x").lower()
        except Exception:
            pass

    for k, sh in shows.items():
        film = sh.get("film") or "Unknown"
        city = sh.get("city") or ""
        state = sh.get("state") or ""
        venue = sh.get("venue") or sh.get("venueCode") or "?"
        code = sh.get("venueCode") or ""
        st = seats.get(k)
        covered = st is not None
        total = int((st or {}).get("seats_total") or 0)
        booked = int((st or {}).get("seats_booked") or 0)
        coll = float((st or {}).get("collection") or 0)
        unpriced = int((st or {}).get("unpriced_booked") or 0)

        m = movies.setdefault(film, {"film": film, "cities": set(), "theatres": set(),
                                     "shows": 0, "covered": 0, "seats": 0,
                                     "booked": 0, "coll": 0.0, "unpriced": 0})
        m["cities"].add(city); m["theatres"].add(code or (city, venue))
        m["shows"] += 1; m["covered"] += 1 if covered else 0
        m["seats"] += total; m["booked"] += booked; m["coll"] += coll
        m["unpriced"] += unpriced

        tk = code or (city, venue)
        t = theatres.setdefault(tk, {"venueCode": code, "venue": venue, "city": city,
                                     "state": state, "region": region_by_code.get(code, "x"),
                                     "shows": 0, "covered": 0,
                                     "movies": set(), "seats": 0, "booked": 0,
                                     "coll": 0.0, "unpriced": 0})
        t["shows"] += 1; t["covered"] += 1 if covered else 0
        t["movies"].add(film)
        t["seats"] += total; t["booked"] += booked; t["coll"] += coll
        t["unpriced"] += unpriced

        s = states.setdefault(state or "Unknown", {"state": state or "Unknown",
                                                    "theatres": set(), "cities": set(),
                                                    "shows": 0, "covered": 0,
                                                    "seats": 0, "booked": 0, "coll": 0.0,
                                                    "unpriced": 0})
        s["theatres"].add(tk); s["cities"].add(city)
        s["shows"] += 1; s["covered"] += 1 if covered else 0
        s["seats"] += total; s["booked"] += booked; s["coll"] += coll
        s["unpriced"] += unpriced

        tm = tmovie.setdefault((tk, film), {"venueCode": code, "venue": venue,
                                            "city": city, "state": state, "film": film,
                                            "shows": 0, "covered": 0, "seats": 0,
                                            "booked": 0, "coll": 0.0})
        tm["shows"] += 1; tm["covered"] += 1 if covered else 0
        tm["seats"] += total; tm["booked"] += booked; tm["coll"] += coll

        show_rows.append({
            "film": film, "variant": sh.get("variant") or "", "city": city,
            "state": state, "venue": venue, "venueCode": code,
            "date": sh.get("date") or date, "time": sh.get("time") or "",
            "session": str(sh.get("session")), "seat_layout": covered,
            "seats": total, "seats_booked": booked,
            "collection": round(coll, 2),
            "price_min": (st or {}).get("price_min"),
            "price_max": (st or {}).get("price_max"),
            "unpriced_booked": unpriced,
        })
        if covered:
            for a in (st.get("areas") or []):
                tier_rows.append({
                    "film": film, "city": city, "state": state, "venue": venue,
                    "venueCode": code, "date": sh.get("date") or date,
                    "time": sh.get("time") or "", "session": str(sh.get("session")),
                    "area": a.get("area"), "price": a.get("price"),
                    "seats": a.get("seats"), "seats_booked": a.get("booked"),
                    "collection": a.get("collection")})

    def occ(d):
        return round(100.0 * d["booked"] / d["seats"], 1) if d["seats"] else 0.0

    mrows = [{
        "film": m["film"], "cities": len(m["cities"]), "theatres": len(m["theatres"]),
        "shows": m["shows"], "shows_with_seat_data": m["covered"],
        "seats": m["seats"], "seats_booked": m["booked"],
        "occupancy_pct": occ(m), "collection": round(m["coll"], 2),
        "unpriced_booked": m["unpriced"],
    } for m in movies.values()]
    mrows.sort(key=lambda r: -r["collection"])

    trows = [{
        "city": t["city"], "state": t["state"], "venue": t["venue"],
        "venueCode": t["venueCode"], "shows": t["shows"],
        "shows_with_seat_data": t["covered"], "movies": len(t["movies"]),
        "seats": t["seats"], "seats_booked": t["booked"],
        "occupancy_pct": occ(t), "collection": round(t["coll"], 2),
        "unpriced_booked": t["unpriced"],
        "bms_url": (f"{SITE}/cinemas/{t['region']}/x/buytickets/"
                    f"{t['venueCode']}/{date}" if t["venueCode"] else ""),
    } for t in theatres.values()]
    trows.sort(key=lambda r: -r["collection"])

    srows = [{
        "state": s["state"], "cities": len(s["cities"]), "theatres": len(s["theatres"]),
        "shows": s["shows"], "shows_with_seat_data": s["covered"],
        "seats": s["seats"], "seats_booked": s["booked"],
        "occupancy_pct": occ(s), "collection": round(s["coll"], 2),
        "unpriced_booked": s["unpriced"],
    } for s in states.values()]
    srows.sort(key=lambda r: -r["collection"])

    tmrows = [{
        "city": x["city"], "state": x["state"], "venue": x["venue"],
        "venueCode": x["venueCode"], "film": x["film"], "shows": x["shows"],
        "shows_with_seat_data": x["covered"], "seats": x["seats"],
        "seats_booked": x["booked"], "collection": round(x["coll"], 2),
    } for x in tmovie.values()]
    tmrows.sort(key=lambda r: -r["collection"])

    show_rows.sort(key=lambda r: -r["collection"])
    tier_rows.sort(key=lambda r: (r["venueCode"], r["time"], r["session"], r["area"] or ""))

    write_jsonl(os.path.join(outdir, f"movie-stats-{date}.jsonl"), mrows)
    write_jsonl(os.path.join(outdir, f"theatre-stats-{date}.jsonl"), trows)
    write_jsonl(os.path.join(outdir, f"state-stats-{date}.jsonl"), srows)
    write_jsonl(os.path.join(outdir, f"theatre-movie-stats-{date}.jsonl"), tmrows)
    write_jsonl(os.path.join(outdir, f"show-stats-{date}.jsonl"), show_rows)
    write_jsonl(os.path.join(outdir, f"price-tiers-{date}.jsonl"), tier_rows)
    import csv
    for name, rows in (("movie-stats", mrows), ("theatre-stats", trows),
                       ("state-stats", srows), ("theatre-movie-stats", tmrows),
                       ("show-stats", show_rows), ("price-tiers", tier_rows)):
        with open(os.path.join(outdir, f"{name}-{date}.csv"), "w",
                  newline="", encoding="utf-8-sig") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()) if rows else ["none"])
            w.writeheader()
            w.writerows(rows)

    tot = {
        "date": date,
        "theatres_with_shows": len(trows),
        "theatres_with_seat_data": sum(1 for r in trows if r["shows_with_seat_data"]),
        "shows": sum(r["shows"] for r in trows),
        "shows_with_seat_data": sum(r["shows_with_seat_data"] for r in trows),
        "seats": sum(r["seats"] for r in trows),
        "seats_booked": sum(r["seats_booked"] for r in trows),
        "collection": round(sum(r["collection"] for r in trows), 2),
        "unpriced_booked_seats": sum(int((st or {}).get("unpriced_booked") or 0)
                                     for st in seats.values()),
    }
    tot["occupancy_pct"] = round(100.0 * tot["seats_booked"] / tot["seats"], 1) if tot["seats"] else 0
    write_jsonl(os.path.join(outdir, f"total-{date}.jsonl"), [tot])

    # Excel
    try:
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = "Movies"
        ws.append(["Film", "Cities", "Theatres", "Shows", "Shows with seat data",
                   "Seats", "Seats Booked", "Occupancy %", "Collection (Rs)",
                   "Booked seats with no price"])
        for r in mrows:
            ws.append([r["film"], r["cities"], r["theatres"], r["shows"],
                       r["shows_with_seat_data"], r["seats"], r["seats_booked"],
                       r["occupancy_pct"], r["collection"], r["unpriced_booked"]])
        ws2 = wb.create_sheet("Theatres")
        ws2.append(["City", "State", "Theatre", "Code", "Shows",
                    "Shows with seat data", "Movies", "Seats", "Seats Booked",
                    "Occupancy %", "Collection (Rs)", "Booked seats with no price",
                    "BMS link"])
        for r in trows:
            ws2.append([r["city"], r["state"], r["venue"], r["venueCode"],
                        r["shows"], r["shows_with_seat_data"], r["movies"],
                        r["seats"], r["seats_booked"], r["occupancy_pct"],
                        r["collection"], r["unpriced_booked"], r["bms_url"]])
        ws3 = wb.create_sheet("TheatreMovie")
        ws3.append(["City", "State", "Theatre", "Code", "Film", "Shows",
                    "Shows with seat data", "Seats", "Seats Booked",
                    "Collection (Rs)"])
        for r in tmrows:
            ws3.append([r["city"], r["state"], r["venue"], r["venueCode"],
                        r["film"], r["shows"], r["shows_with_seat_data"],
                        r["seats"], r["seats_booked"], r["collection"]])
        ws4 = wb.create_sheet("States")
        ws4.append(["State", "Cities", "Theatres", "Shows",
                    "Shows with seat data", "Seats", "Seats Booked",
                    "Occupancy %", "Collection (Rs)", "Booked seats with no price"])
        for r in srows:
            ws4.append([r["state"], r["cities"], r["theatres"], r["shows"],
                        r["shows_with_seat_data"], r["seats"], r["seats_booked"],
                        r["occupancy_pct"], r["collection"], r["unpriced_booked"]])
        ws5 = wb.create_sheet("Shows")
        ws5.append(["Film", "Variant", "City", "State", "Theatre", "Code",
                    "Date", "Time", "Session", "Seat layout", "Seats",
                    "Seats Booked", "Collection (Rs)", "Min Price (Rs)",
                    "Max Price (Rs)"])
        for r in show_rows:
            ws5.append([r["film"], r["variant"], r["city"], r["state"],
                        r["venue"], r["venueCode"], r["date"], r["time"],
                        r["session"], "yes" if r["seat_layout"] else "no",
                        r["seats"], r["seats_booked"], r["collection"],
                        r["price_min"], r["price_max"]])
        ws6 = wb.create_sheet("Summary")
        for k, v in tot.items():
            ws6.append([k, v])
        out_xlsx = os.path.join(outdir, f"bms-report-{date}.xlsx")
        try:
            wb.save(out_xlsx)
        except PermissionError:
            out_xlsx = os.path.join(outdir, f"bms-report-{date}-updated.xlsx")
            wb.save(out_xlsx)
        log(f"excel written: {os.path.basename(out_xlsx)}")
    except Exception as e:
        log(f"excel error: {e}")
    return mrows, trows, srows, tot


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=(datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)).strftime("%Y%m%d"))
    ap.add_argument("--venue-threads", type=int, default=25)
    ap.add_argument("--seat-threads", type=int, default=30)
    ap.add_argument("--limit", type=int, default=0, help="only first N active venues (testing)")
    ap.add_argument("--skip-down", action="store_true", default=True)
    ap.add_argument("--showtimes-only", action="store_true")
    ap.add_argument("--proxies", default="",
                    help="comma-separated proxy URLs, e.g. http://1.2.3.4:8080,http://5.6.7.8:3128")
    ap.add_argument("--no-proxy", action="store_true",
                    help="disable public proxy rotation (direct connection)")
    ap.add_argument("--proxy-limit", type=int, default=60,
                    help="max validated public proxies to keep (default 60)")
    ap.add_argument("--seat-window", type=float, default=4.0,
                    help="hours: only fetch seat layouts for shows starting within "
                         "this window (0 = every show)")
    args = ap.parse_args()
    date = args.date

    # ---- proxy setup ----
    global PROXY_LIST
    if args.proxies:
        PROXY_LIST = [p.strip() for p in args.proxies.split(",") if p.strip()]
    elif not args.no_proxy:
        log("fetching public proxies (validating against BMS)...")
        PROXY_LIST = fetch_public_proxies(limit=args.proxy_limit)
    log(f"proxies: {len(PROXY_LIST)} in rotation" if PROXY_LIST
        else "proxies: none - direct connection")

    log("loading all-India venue list...")
    venues = fetch_venues()
    active = [v for v in venues if not v.get("down")]
    if args.limit:
        active = active[:args.limit]
    log(f"venues: {len(venues)} total, {len(active)} active to scan for {date}")

    shows_path = f"shows-{date}.jsonl"
    seats_path = f"seats-{date}.jsonl"
    fails_path = f"fails-{date}.jsonl"

    # resume: skip venues already fetched today (a venue marker file)
    done_path = f"done-venues-{date}.json"
    done = set()
    if os.path.exists(done_path):
        try:
            done = set(json.load(open(done_path)))
        except Exception:
            done = set()
    # only resume if the seats file exists too
    if not os.path.exists(seats_path):
        done = set()
    todo = [v for v in active if v["code"] not in done]
    log(f"already done: {len(done)} venues, to fetch: {len(todo)}")

    shows_fh = open(shows_path, "a", encoding="utf-8")
    seats_fh = open(seats_path, "a", encoding="utf-8")
    fails_fh = open(fails_path, "a", encoding="utf-8")
    io_lock = threading.Lock()
    venues_lock = threading.Lock()

    def mark_done(code):
        with venues_lock:
            done.add(code)
            if len(done) % 50 == 0:
                tmp = done_path + ".tmp"
                json.dump(sorted(done), open(tmp, "w"))
                os.replace(tmp, done_path)

    def handle_venue(v):
        rows = fetch_showtimes_html(v, date)
        ok = rows is not None
        rows = rows or []
        if rows:
            with io_lock:
                for r in rows:
                    r["fetched_at"] = time.time()
                    shows_fh.write(json.dumps({k: r[k] for k in (
                        "film", "variant", "et", "city", "state", "venue",
                        "venueCode", "date", "time", "session", "price",
                        "cats", "fetched_at")}, ensure_ascii=False) + "\n")
                shows_fh.flush()
        with LOCK:
            STATE["venue_done"] += 1
            if STATE["venue_done"] % 100 == 0:
                log(f"showtimes {STATE['venue_done']}/{len(todo)} venues, "
                    f"{STATE['sessions']} shows queued")
        if ok:                        # keep failed venues for a rerun
            mark_done(v["code"])
        return rows

    # Phase 1: showtimes for every venue
    all_sessions = []
    t1 = time.time()
    with ThreadPoolExecutor(max_workers=args.venue_threads) as tp:
        futs = [tp.submit(handle_venue, v) for v in todo]
        for f in as_completed(futs):
            try:
                rows = f.result()
            except Exception:
                rows = []
            if rows:
                all_sessions.extend(rows)
                with LOCK:
                    STATE["sessions"] += len(rows)
    log(f"showtimes done in {time.time() - t1:.1f}s: "
        f"{len(all_sessions)} shows across {sum(1 for _ in all_sessions)} sessions")
    with venues_lock:                 # persist final done set
        tmp = done_path + ".tmp"
        json.dump(sorted(done), open(tmp, "w"))
        os.replace(tmp, done_path)
    if not all_sessions and not os.path.exists(shows_path):
        log("no shows found")
        return
    if args.showtimes_only:
        log("showtimes-only: skipping seat layouts")
        return

    # resume seats: use ALL shows on disk (so interrupted seat phases resume)
    # NB session ids repeat across venues -> key on (venueCode, session)
    seen_s, all_on_disk = set(), []
    for r in load_jsonl(shows_path):
        k = (r.get("venueCode"), r.get("session"))
        if k in seen_s:
            continue
        seen_s.add(k)
        all_on_disk.append(r)
    # rebuild cats per show from the in-memory rows
    cat_by_s = {(r.get("venueCode"), r["session"]): r for r in all_sessions}
    existing = {}
    for r in load_jsonl(seats_path):
        k = (r.get("venueCode"), r.get("session"))
        prev = existing.get(k)
        if prev is None or r.get("fetched_at", 0) >= prev:
            existing[k] = r.get("fetched_at", 0)
    # Refresh rule: a show whose latest seat data is older than REFRESH_SECS
    # becomes a candidate again, so live bookings keep flowing in until the
    # show starts (instead of freezing at the first fetch).
    REFRESH_SECS = 5400   # 90 min
    now_ts = time.time()

    def _needs_seat(k):
        ts = existing.get(k)
        return ts is None or (now_ts - ts) > REFRESH_SECS

    to_seat = [cat_by_s.get((r.get("venueCode"), r["session"]), r)
               for r in all_on_disk
               if _needs_seat((r.get("venueCode"), r.get("session")))]
    # rolling focus window: seat layouts only for shows starting within the
    # next --seat-window hours (their numbers are the ones actually moving);
    # the rest keep their last-fetched seats and re-enter the window as
    # showtime approaches. 0 = fetch every show (old behaviour).
    if args.seat_window > 0:
        now_ist = datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)
        cutoff = now_ist + datetime.timedelta(hours=args.seat_window)

        def _starts_within(r):
            t = (r.get("time") or "").strip()
            d = str(r.get("date") or date).strip()
            if not t:
                return True                      # unparseable -> fetch anyway
            for fmt in ("%Y%m%d %I:%M %p", "%Y%m%d %I:%M%p", "%Y%m%d %H:%M"):
                try:
                    return datetime.datetime.strptime(f"{d} {t}", fmt) <= cutoff
                except ValueError:
                    continue
            return True                          # unknown format -> fetch

        kept = [r for r in to_seat if _starts_within(r)]
        log(f"seat window {args.seat_window:g}h: fetching {len(kept)}/{len(to_seat)} "
            f"shows (rest keep last-fetched seats)")
        to_seat = kept
    log(f"seat layouts to fetch: {len(to_seat)} (already have {len(existing)})")

    # Phase 2: seat layouts
    t2 = time.time()
    round_fails = {}
    row_by_k = {(r.get("venueCode"), r.get("session")): r for r in to_seat}
    ok_keys = set(existing)

    def handle_seat(row):
        out = seat_call(row)
        k = (row.get("venueCode"), row.get("session"))
        with LOCK:
            STATE["seat_done"] += 1
            if out and "_err" not in out:
                STATE["seat_ok"] += 1
                ok_keys.add(k)
            else:
                STATE["seat_fail"] += 1
                if out and "_err" in out:
                    round_fails[k] = out
            if STATE["seat_done"] % 250 == 0:
                el = time.time() - t2
                rate = STATE["seat_done"] / el if el > 0 else 0
                log(f"seats {STATE['seat_done']}/{len(to_seat)} "
                    f"(ok {STATE['seat_ok']}, fail {STATE['seat_fail']}, "
                    f"429s {STATE['http_429']}, 503s {STATE['http_503']}, {rate:.1f}/s)")
        with io_lock:
            if out and "_err" not in out:
                out["fetched_at"] = time.time()
                seats_fh.write(json.dumps(out, ensure_ascii=False) + "\n")
                seats_fh.flush()
        return out

    with ThreadPoolExecutor(max_workers=args.seat_threads) as tp:
        futs = [tp.submit(handle_seat, r) for r in to_seat]
        for f in as_completed(futs):
            try:
                f.result()
            except Exception:
                pass
    log(f"seats done in {time.time() - t2:.1f}s: ok {STATE['seat_ok']}, fail {STATE['seat_fail']}, 429s {STATE['http_429']}, 503s {STATE['http_503']}")

    # Phase 2b: fast, capped retry pass for transient errors (max ~60s budget)
    def _is_transient(err):
        e = (err or "").lower()
        return any(tok in e for tok in ("429", "502", "503", "504", "timed out", "timeout", "reset", "curl"))

    retry_keys = [k for k, f in round_fails.items() if _is_transient(f.get("_err"))]
    recovered = 0
    if retry_keys and not STOP.is_set():
        retry_deadline = time.monotonic() + 60.0
        log(f"retry pass: {len(retry_keys)} transient failures (60s cap, 2 attempts)")
        time.sleep(3.0)
        global COOLDOWN_UNTIL, THROTTLE_STREAK
        with LOCK:
            COOLDOWN_UNTIL = 0.0
            THROTTLE_STREAK = 0

        def _retry_one(k):
            if time.monotonic() >= retry_deadline:
                return k, None
            return k, seat_call(row_by_k[k], attempts=2, prefer_main=False, req_timeout=8)

        with ThreadPoolExecutor(max_workers=min(20, args.seat_threads)) as tp:
            for f in as_completed([tp.submit(_retry_one, k) for k in retry_keys if k in row_by_k]):
                try:
                    k, out = f.result()
                except Exception:
                    continue
                if out and "_err" not in out:
                    recovered += 1
                    ok_keys.add(k)
                    round_fails.pop(k, None)
                    with io_lock:
                        out["fetched_at"] = time.time()
                        seats_fh.write(json.dumps(out, ensure_ascii=False) + "\n")
                        seats_fh.flush()
                elif out and "_err" in out:
                    round_fails[k] = out
        log(f"retry pass recovered {recovered}/{len(retry_keys)}")

    # Phase 2c: carry forward last REAL scraped layout from previous snapshots
    # (never fabricate/invent fake seat layouts or bookings)
    missing_keys = [k for k in row_by_k if k not in ok_keys]
    carried = 0
    if missing_keys:
        snap_base = os.path.join("snapshots", date)
        if os.path.isdir(snap_base):
            want = set(missing_keys)
            for ts in sorted(os.listdir(snap_base), reverse=True):
                if not want:
                    break
                sp = os.path.join(snap_base, ts, f"seats-{date}.jsonl")
                if not os.path.exists(sp):
                    continue
                for r in load_jsonl(sp):
                    k = (r.get("venueCode"), r.get("session"))
                    if k in want and "_err" not in r and r.get("seats_total"):
                        r["carried_from"] = ts
                        with io_lock:
                            seats_fh.write(json.dumps(r, ensure_ascii=False) + "\n")
                            seats_fh.flush()
                        ok_keys.add(k)
                        round_fails.pop(k, None)
                        want.discard(k)
                        carried += 1
        if carried:
            log(f"carried forward {carried} previously scraped real layouts from snapshots")

    shows_fh.close(); seats_fh.close(); fails_fh.close()
    # Rewrite fails file with only genuinely still-missing failures
    with open(fails_path, "w", encoding="utf-8") as fh:
        for f in round_fails.values():
            fh.write(json.dumps(f, ensure_ascii=False) + "\n")
    if round_fails:
        log(f"remaining unrecovered shows (no real layout available): {len(round_fails)}")

    # Phase 3: aggregate
    mrows, trows, srows, tot = aggregate(date)
    log("===== TOTALS =====")
    log(f"date {date}: {tot['theatres_with_shows']} theatres | {tot['shows']} shows | "
        f"{tot['seats']:,} seats | {tot['seats_booked']:,} booked "
        f"({tot['occupancy_pct']}%) | collection Rs {tot['collection']:,.0f}")
    log("===== TOP 20 MOVIES BY COLLECTION =====")
    log(f"{'film':<44}{'theatres':>9}{'shows':>7}{'booked':>9}{'collection':>14}")
    for r in mrows[:20]:
        log(f"{r['film'][:44]:<44}{r['theatres']:>9}{r['shows']:>7}{r['seats_booked']:>9}{r['collection']:>14,.0f}")
    log("===== TOP 15 STATES =====")
    for r in srows[:15]:
        log(f"{r['state'][:24]:<24}{r['theatres']:>6}{r['shows']:>7}{r['seats_booked']:>9}{r['collection']:>14,.0f}")
    log("done")


if __name__ == "__main__":
    main()
