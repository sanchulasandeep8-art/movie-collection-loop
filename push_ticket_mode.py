"""Build compact live Ticket Mode JSON payloads from seats.movie + BMS/District
CSVs and POST them to https://boxofficecollections.in/api/ingest/breakdown.

Usage:
    python push_ticket_mode.py                   # today IST, both sources
    python push_ticket_mode.py 2026-12-28        # specific date, both sources
    python push_ticket_mode.py 2026-12-28 seats  # seats-movie only
    python push_ticket_mode.py 2026-12-28 bms    # BMS+District only
"""
import csv
import json
import os
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from curl_cffi import requests

IST = timezone(timedelta(hours=5, minutes=30))
ROOT = os.path.dirname(os.path.abspath(__file__))

CHAIN_PATTERNS = [
    (re.compile(r"^pvr\b|pvr[: ]", re.I), "PVR"),
    (re.compile(r"\binox\b", re.I), "INOX"),
    (re.compile(r"cinepolis|cinépolis", re.I), "Cinepolis"),
    (re.compile(r"\bmiraj\b", re.I), "Miraj Cinemas"),
    (re.compile(r"moviemax", re.I), "MovieMax"),
    (re.compile(r"carnival", re.I), "Carnival"),
    (re.compile(r"mukta\s*a2", re.I), "Mukta A2"),
    (re.compile(r"asian|amb\b|prasads", re.I), "Asian / AMB / Prasads"),
]


def classify_chain(cinema: str) -> str:
    for rx, label in CHAIN_PATTERNS:
        if rx.search(cinema or ""):
            return label
    return "Regional & Single Screens"


def _f(v, default=0.0):
    try:
        return float(str(v).replace(",", "").strip())
    except Exception:
        return default


def _i(v, default=0):
    return int(round(_f(v, default)))


def _load_cfg():
    cfg_path = os.path.join(ROOT, ".site_ingest.json")
    if not os.path.exists(cfg_path):
        raise RuntimeError(f"Missing {cfg_path}")
    cfg = json.load(open(cfg_path, encoding="utf-8"))
    base_url = cfg.get("url", "https://boxofficecollections.in/api/ingest/city-csv")
    breakdown_url = re.sub(r"/api/ingest/[^/?#]+.*$", "/api/ingest/breakdown", base_url)
    secret = cfg.get("secret", "")
    if not secret:
        raise RuntimeError("Missing secret in .site_ingest.json")
    return breakdown_url, secret


def build_seats_movie_payload(iso: str) -> list[dict]:
    K = iso.replace("-", "")
    sm_dir = os.path.join(ROOT, "seats-movie")
    movies_p = os.path.join(sm_dir, f"seats-movie-movies-{K}.csv")
    mc_p = os.path.join(sm_dir, f"seats-movie-moviecity-{K}.csv")
    tm_p = os.path.join(sm_dir, f"seats-movie-theatremovie-{K}.csv")
    if not os.path.exists(movies_p):
        return []

    movies = {}
    with open(movies_p, encoding="utf-8-sig", errors="replace", newline="") as f:
        for r in csv.DictReader(f):
            name = (r.get("Film") or "").strip()
            if not name:
                continue
            movies[name] = {
                "title": name,
                "shows": _i(r.get("Shows")),
                "cities": _i(r.get("Cities")),
                "theatres": _i(r.get("Theatres")),
                "tickets": _i(r.get("Tickets")),
                "grossRs": round(_f(r.get("Gross")), 2),
                "occ": _f(r.get("Occ %")) if (r.get("Occ %") or "").strip() else None,
                "minPrice": _f(r.get("Min Price")) if (r.get("Min Price") or "").strip() else None,
                "maxPrice": _f(r.get("Max Price")) if (r.get("Max Price") or "").strip() else None,
                "ff": 0,
                "so": 0,
                "cityRows": [],
                "stateRows": [],
                "cinemaRows": [],
                "chainRows": [],
            }

    state_agg = defaultdict(lambda: defaultdict(lambda: {"shows": 0, "booked": 0, "totalSeats": 0, "gross": 0.0, "occ_w": 0.0, "occ_s": 0}))
    city_buf = defaultdict(list)

    if os.path.exists(mc_p):
        with open(mc_p, encoding="utf-8-sig", errors="replace", newline="") as f:
            for r in csv.DictReader(f):
                name = (r.get("Film") or "").strip()
                if name not in movies:
                    continue
                city = (r.get("City") or "Unknown").strip()
                state = (r.get("State") or "India").strip()
                shows = _i(r.get("Shows"))
                tickets = _i(r.get("Tickets"))
                gross = round(_f(r.get("Gross")), 2)
                occ = _f(r.get("Occ %")) if (r.get("Occ %") or "").strip() else 0.0
                est_seats = int(round(tickets / (occ / 100.0))) if tickets > 0 and occ > 0 else 0
                city_buf[name].append({
                    "key": city,
                    "secondary": state,
                    "shows": shows,
                    "booked": tickets,
                    "totalSeats": est_seats,
                    "gross": gross,
                    "ff": 0,
                    "so": 0,
                })
                sa = state_agg[name][state]
                sa["shows"] += shows
                sa["booked"] += tickets
                sa["totalSeats"] += est_seats
                sa["gross"] += gross
                if shows > 0 and occ > 0:
                    sa["occ_w"] += occ * shows
                    sa["occ_s"] += shows

    for name, rows in city_buf.items():
        rows.sort(key=lambda x: (x["gross"], x["shows"]), reverse=True)
        movies[name]["cityRows"] = rows[:150]
    for name, smap in state_agg.items():
        srows = [
            {
                "key": st,
                "shows": v["shows"],
                "booked": v["booked"],
                "totalSeats": v["totalSeats"],
                "gross": round(v["gross"], 2),
                "ff": 0,
                "so": 0,
            }
            for st, v in smap.items()
        ]
        srows.sort(key=lambda x: (x["gross"], x["shows"]), reverse=True)
        movies[name]["stateRows"] = srows[:45]

    chain_agg = defaultdict(lambda: defaultdict(lambda: {"shows": 0, "booked": 0, "totalSeats": 0, "gross": 0.0}))
    cin_buf = defaultdict(list)
    if os.path.exists(tm_p):
        with open(tm_p, encoding="utf-8-sig", errors="replace", newline="") as f:
            for r in csv.DictReader(f):
                name = (r.get("Film") or "").strip()
                if name not in movies:
                    continue
                cinema = (r.get("Theatre") or "").strip()
                city = (r.get("City") or "").strip()
                shows = _i(r.get("Shows"))
                ch = classify_chain(cinema)
                chain_agg[name][ch]["shows"] += shows
                if shows >= 2:
                    cin_buf[name].append({
                        "cinema": cinema,
                        "city": city,
                        "shows": shows,
                        "booked": 0,
                        "totalSeats": 0,
                        "gross": 0,
                    })
    for name, cmap in chain_agg.items():
        crows = [{"key": ch, **v, "ff": 0, "so": 0} for ch, v in cmap.items()]
        crows.sort(key=lambda x: x["shows"], reverse=True)
        movies[name]["chainRows"] = crows
    for name, rows in cin_buf.items():
        rows.sort(key=lambda x: x["shows"], reverse=True)
        movies[name]["cinemaRows"] = rows[:15]

    return [m for m in movies.values() if m["shows"] > 0]


def build_bms_district_payload(iso: str) -> list[dict]:
    K = iso.replace("-", "")
    mc_p = os.path.join(ROOT, f"movie-city-clean-{K}.csv")
    tm_p = os.path.join(ROOT, f"theatre-movie-stats-{K}.csv")
    if not os.path.exists(mc_p):
        return []

    movies = {}
    state_agg = defaultdict(lambda: defaultdict(lambda: {"shows": 0, "booked": 0, "totalSeats": 0, "gross": 0.0, "ff": 0, "so": 0}))
    city_buf = defaultdict(list)

    with open(mc_p, encoding="utf-8-sig", errors="replace", newline="") as f:
        for r in csv.DictReader(f):
            name = (r.get("Movie Name") or "").strip()
            if not name:
                continue
            city = (r.get("City") or "Unknown").strip()
            state = (r.get("State") or "India").strip()
            gross = round(_f(r.get("Gross")), 2)
            shows = _i(r.get("Shows"))
            tickets = _i(r.get("Tickets"))
            occ = _f(r.get("Occ %"))
            ff_so = str(r.get("FF/SO") or "0/0").split("/")
            ff = _i(ff_so[0]) if len(ff_so) >= 1 else 0
            so = _i(ff_so[1]) if len(ff_so) >= 2 else 0
            est_seats = int(round(tickets / (occ / 100.0))) if tickets > 0 and occ > 0 else 0

            ent = movies.setdefault(name, {
                "title": name, "shows": 0, "cities": 0, "theatres": 0,
                "tickets": 0, "grossRs": 0.0, "occ_w": 0.0, "occ_s": 0,
                "ff": 0, "so": 0, "city_set": set(),
                "cityRows": [], "stateRows": [], "cinemaRows": [], "chainRows": [],
            })
            ent["shows"] += shows
            ent["tickets"] += tickets
            ent["grossRs"] += gross
            ent["ff"] += ff
            ent["so"] += so
            if city:
                ent["city_set"].add(city.lower())
            if shows > 0 and 0 <= occ <= 100:
                ent["occ_w"] += occ * shows
                ent["occ_s"] += shows

            city_buf[name].append({
                "key": city, "secondary": state,
                "shows": shows, "booked": tickets, "totalSeats": est_seats,
                "gross": gross, "ff": ff, "so": so,
            })
            sa = state_agg[name][state]
            sa["shows"] += shows
            sa["booked"] += tickets
            sa["totalSeats"] += est_seats
            sa["gross"] += gross
            sa["ff"] += ff
            sa["so"] += so

    chain_agg = defaultdict(lambda: defaultdict(lambda: {"shows": 0, "booked": 0, "totalSeats": 0, "gross": 0.0, "ff": 0, "so": 0}))
    cin_buf = defaultdict(list)
    if os.path.exists(tm_p):
        with open(tm_p, encoding="utf-8-sig", errors="replace", newline="") as f:
            for r in csv.DictReader(f):
                name = (r.get("film") or "").strip()
                if name not in movies:
                    continue
                cinema = (r.get("venue") or "").strip()
                city = (r.get("city") or "").strip()
                shows = _i(r.get("shows"))
                seats = _i(r.get("seats"))
                booked = _i(r.get("seats_booked"))
                gross = round(_f(r.get("collection")), 2)
                occ = round((booked / seats) * 100.0, 2) if seats > 0 else 0.0
                atp = round(gross / booked, 2) if booked > 0 else 0.0
                ch = classify_chain(cinema)
                ca = chain_agg[name][ch]
                ca["shows"] += shows
                ca["booked"] += booked
                ca["totalSeats"] += seats
                ca["gross"] += gross
                if seats > 0:
                    ratio = booked / seats
                    if 0.60 <= ratio < 0.95:
                        ca["ff"] += 1
                    elif ratio >= 0.95:
                        ca["so"] += 1
                if booked > 0 or gross > 0:
                    cin_buf[name].append({
                        "cinema": cinema, "city": city,
                        "shows": shows, "booked": booked, "totalSeats": seats,
                        "gross": gross, "occ": occ, "atp": atp,
                    })

    out = []
    for name, ent in movies.items():
        if ent["shows"] <= 0:
            continue
        c_rows = sorted(city_buf[name], key=lambda x: (x["gross"], x["shows"]), reverse=True)[:150]
        s_rows = sorted(
            [{"key": st, **v, "gross": round(v["gross"], 2)} for st, v in state_agg[name].items()],
            key=lambda x: (x["gross"], x["shows"]),
            reverse=True,
        )[:45]
        ch_rows = sorted(
            [{"key": ch, **v, "gross": round(v["gross"], 2)} for ch, v in chain_agg[name].items()],
            key=lambda x: (x["gross"], x["shows"]),
            reverse=True,
        )
        t_rows = sorted(cin_buf[name], key=lambda x: (x["gross"], x["booked"]), reverse=True)[:15]
        out.append({
            "title": name,
            "shows": ent["shows"],
            "cities": len(ent["city_set"]),
            "theatres": len(cin_buf[name]),
            "tickets": ent["tickets"],
            "grossRs": round(ent["grossRs"], 2),
            "occ": round(ent["occ_w"] / ent["occ_s"], 2) if ent["occ_s"] > 0 else None,
            "ff": ent["ff"],
            "so": ent["so"],
            "cityRows": c_rows,
            "stateRows": s_rows,
            "cinemaRows": t_rows,
            "chainRows": ch_rows,
        })
    return out


def push_source(iso: str, source: str) -> dict:
    url, secret = _load_cfg()
    movies = build_seats_movie_payload(iso) if source == "seats-movie" else build_bms_district_payload(iso)
    if not movies:
        return {"ok": True, "skipped": True, "source": source}
    r = requests.post(
        url,
        headers={"x-secret": secret, "Content-Type": "application/json"},
        data=json.dumps({"date": iso, "source": source, "movies": movies}).encode("utf-8"),
        timeout=60,
    )
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
    return r.json()


def main():
    args = sys.argv[1:]
    iso = args[0] if args and re.match(r"^\d{4}-\d{2}-\d{2}$", args[0]) else datetime.now(IST).date().isoformat()
    mode = args[1] if len(args) > 1 else "both"
    sources = ["seats-movie", "bms-district"] if mode == "both" else (["seats-movie"] if "seat" in mode else ["bms-district"])
    for src in sources:
        res = push_source(iso, src)
        print(f"[{iso}] {src}: {json.dumps(res)}")


if __name__ == "__main__":
    main()
