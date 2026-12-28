"""seats.movie collector for one date.

seats.movie (https://seats.movie) is a clean aggregator that already merges
BookMyShow + District into one view.  Its JSON API gives, per movie per city:
  /api/cities                         -> all cities (slug, name, state, code)
  /api/movies?city={slug}             -> movies (event_code, title, codes on
                                         both BMS and District, sources)
  /api/movies/{event_code}/showtimes  -> venues + shows (theatre, time, format,
  ?city={slug}&date={YYYY-MM-DD}        area-level prices, availability)

This collector walks cities -> movies -> showtimes and writes:
  seats-movies-{date}.jsonl      one row per movie x city (counts + codes)
  seats-shows-{date}.jsonl      one row per show (theatre, movie, city, time,
                                format, prices, availability, booking url)
  done-cities-{date}.json       resume marker (which cities are finished)

Resumable: rerun the same command and it continues where it left off.
Throttled (low concurrency + small pauses) to stay polite to the aggregator.

Usage:
    python fetch_seats_movie.py --date 2026-12-28
    python fetch_seats_movie.py --date 2026-12-28 --threads 6 --delay 0.15
    python fetch_seats_movie.py --date 2026-12-28 --limit-cities 20   # quick test
"""
import argparse, json, os, random, threading, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from curl_cffi import requests

BASE = 'https://seats.movie'
HDR = {'Accept': 'application/json', 'Referer': f'{BASE}/',
       'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                      '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36')}
TL = threading.local()
LOCK = threading.Lock()
COOLDOWN = [0.0]
STATS = {'cities_ok': 0, 'cities_fail': 0, 'movies': 0, 'shows': 0,
         'venues': 0, 'blocked': 0}
STOP = threading.Event()


def sess():
    s = getattr(TL, 's', None)
    if s is None:
        s = requests.Session(impersonate='chrome')
        TL.s = s
    return s


def wait_cooling():
    while True:
        with LOCK:
            w = COOLDOWN[0] - time.time()
        if w <= 0:
            break
        time.sleep(min(w, 2))


def api_get(path, params, attempts=4, timeout=20):
    """GET a seats.movie API path, backing off on 403/429. Returns dict or None."""
    for i in range(attempts):
        wait_cooling()
        try:
            r = sess().get(BASE + path, params=params, headers=HDR, timeout=timeout)
            if r.status_code == 200:
                return r.json()
            if r.status_code in (403, 429, 503):
                with LOCK:
                    STATS['blocked'] += 1
                    COOLDOWN[0] = max(COOLDOWN[0], time.time() + 10 + 10 * i)
                time.sleep(1 + i)
            else:
                time.sleep(0.3 + 0.4 * i)
        except Exception:
            time.sleep(0.4 + 0.4 * i)
    return None


def get_cities():
    d = api_get('/api/cities', {}, attempts=5)
    if not isinstance(d, list):
        raise SystemExit('could not load cities from /api/cities')
    return d


def fetch_city(city, date, delay):
    """Movies for one city, then showtimes for each movie. Returns
    (movie_rows, show_rows, venue_count_total)."""
    slug = city['slug']
    cname = city.get('name') or slug
    state = city.get('state') or ''
    movie_list = api_get('/api/movies', {'city': slug})
    if not movie_list or not isinstance(movie_list.get('data'), list):
        return None, None, 0
    movie_rows, show_rows = [], []
    venues_total = 0
    for mv in movie_list['data']:
        code = mv.get('event_code')
        if not code:
            continue
        mv['_city_name'] = cname          # stamp so movie_row/show_row pick them up
        mv['_state'] = state
        st = api_get(f'/api/movies/{code}/showtimes',
                     {'city': slug, 'date': date})
        time.sleep(delay + random.random() * delay)
        if not st or not isinstance(st.get('data'), dict):
            # still record the movie (it exists in this city) with zero counts
            movie_rows.append(movie_row(slug, mv, None))
            continue
        d = st['data']
        venues = d.get('venues') or []
        venues_total += len(venues)
        movie_rows.append(movie_row(slug, mv, d))
        for v in venues:
            for s in (v.get('shows') or []):
                show_rows.append(show_row(slug, mv, v, s, d))
    return movie_rows, show_rows, venues_total


def movie_row(slug, mv, d):
    """One movie x city summary row."""
    return {
        'city_slug': slug,
        'city_name': mv.get('_city_name') or slug,
        'state': mv.get('_state') or '',
        'event_code': mv.get('event_code'),
        'event_group': mv.get('event_group'),
        'title': mv.get('title'),
        'slug': mv.get('slug'),
        'url': mv.get('url'),
        'genres': mv.get('genres'),
        'primary_language': mv.get('primary_language'),
        'languages': mv.get('languages'),
        'certificate': mv.get('certificate'),
        'release_date': mv.get('release_date'),
        'runtime_minutes': mv.get('runtime_minutes'),
        'source': mv.get('source'),
        'sources': mv.get('sources'),
        'codes': mv.get('codes'),
        'pre_booking': mv.get('pre_booking'),
        # showtime-derived counts (None when showtimes not fetched)
        'venue_count': (d or {}).get('venue_count'),
        'show_count': (d or {}).get('show_count'),
        'formats': [f.get('format') for f in ((d or {}).get('formats') or [])],
    }


def show_row(city_slug, mv, v, s, d):
    """One show row (theatre x movie x city x time)."""
    cats = s.get('categories') or []
    return {
        'city_slug': city_slug,
        'city_name': mv.get('_city_name') or city_slug,
        'state': mv.get('_state') or '',
        'title': mv.get('title'),
        'event_code': mv.get('event_code'),
        'movie_slug': mv.get('slug'),
        'venue_code': v.get('venue_code'),
        'venue_name': v.get('venue_name'),
        'company_code': v.get('company_code'),
        'venue_url': v.get('venue_url'),
        'venue_source': v.get('source'),
        'venue_sources': v.get('sources'),
        'venue_codes': v.get('codes'),
        'session_id': s.get('session_id'),
        'time': s.get('time'),
        'time_code': s.get('time_code'),
        'show_datetime': s.get('show_datetime'),
        'format': s.get('format'),
        'subtitle_language': s.get('subtitle_language'),
        'screen_name': s.get('screen_name'),
        'availability': s.get('availability'),
        'avail_status': s.get('avail_status'),
        'min_price': s.get('min_price'),
        'max_price': s.get('max_price'),
        'seats_available': s.get('seats_available'),
        'seats_total': s.get('seats_total'),
        'categories': [{'name': c.get('name'), 'price': c.get('price'),
                        'availability': c.get('availability')} for c in cats],
        'booking_url': s.get('booking_url'),
        'source': s.get('source'),
        'sources': s.get('sources'),
        'sessions': s.get('sessions'),
    }


def write_jsonl(path, rows):
    with open(path, 'a', encoding='utf-8') as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + '\n')
        f.flush()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--date', required=True, help='YYYY-MM-DD')
    ap.add_argument('--threads', type=int, default=6)
    ap.add_argument('--delay', type=float, default=0.15)
    ap.add_argument('--limit-cities', type=int, default=0, help='only first N cities (testing)')
    ap.add_argument('--no-showtimes', action='store_true',
                    help='fetch only the city movie list, skip per-movie showtimes')
    a = ap.parse_args()
    date = a.date
    datekey = date.replace('-', '')
    done_path = f'done-cities-{datekey}.json'
    movies_path = f'seats-movies-{datekey}.jsonl'
    shows_path = f'seats-shows-{datekey}.jsonl'

    print(f'loading cities...', flush=True)
    cities = get_cities()
    if a.limit_cities:
        cities = cities[:a.limit_cities]
    print(f'cities: {len(cities)}', flush=True)

    # resume
    done = set()
    if os.path.exists(done_path):
        try:
            done = set(json.load(open(done_path)))
        except Exception:
            done = set()
    todo = [c for c in cities if c['slug'] not in done]
    print(f'already done: {len(done)} cities, to fetch: {len(todo)}', flush=True)

    t0 = time.time()
    mlock = threading.Lock()

    def mark_done(slug):
        with mlock:
            done.add(slug)
            if len(done) % 25 == 0:
                tmp = done_path + '.tmp'
                json.dump(sorted(done), open(tmp, 'w'))
                os.replace(tmp, done_path)

    def work(c):
        slug = c['slug']
        mrows, srows, vtot = fetch_city(c, date, a.delay)
        if mrows is None:
            with LOCK:
                STATS['cities_fail'] += 1
            return
        # fetch_city already stamped city_name/state via movie_row/show_row
        with LOCK:
            mrows_clean = [{k: v for k, v in r.items() if not k.startswith('_')} for r in mrows]
            write_jsonl(movies_path, mrows_clean)
            if srows:
                srows_clean = [{k: v for k, v in r.items() if not k.startswith('_')} for r in srows]
                write_jsonl(shows_path, srows_clean)
            STATS['cities_ok'] += 1
            STATS['movies'] += len(mrows_clean)
            STATS['shows'] += len(srows)
            STATS['venues'] += vtot
            if STATS['cities_ok'] % 20 == 0:
                el = time.time() - t0
                print(f"  {STATS['cities_ok']}/{len(todo)} cities ok | "
                      f"movies {STATS['movies']} shows {STATS['shows']} "
                      f"venues {STATS['venues']} | {el/60:.1f} min", flush=True)
        mark_done(slug)

    if a.no_showtimes:
        # lightweight: just the movie list per city (counts will be null)
        def light(c):
            ml = api_get('/api/movies', {'city': c['slug']})
            rows = []
            if ml and isinstance(ml.get('data'), list):
                for mv in ml['data']:
                    mv['_city_name'] = c.get('name') or c['slug']
                    mv['_state'] = c.get('state') or ''
                    rows.append(movie_row(c['slug'], mv, None))
            with LOCK:
                clean = [{k: v for k, v in r.items() if not k.startswith('_')} for r in rows]
                write_jsonl(movies_path, clean)
                STATS['cities_ok'] += 1
                STATS['movies'] += len(clean)
            mark_done(c['slug'])
        work = light

    with ThreadPoolExecutor(max_workers=a.threads) as tp:
        futs = [tp.submit(work, c) for c in todo]
        for f in as_completed(futs):
            try:
                f.result()
            except Exception as e:
                with LOCK:
                    STATS['cities_fail'] += 1
                print(f'  city error: {e}', flush=True)

    # persist final done set
    tmp = done_path + '.tmp'
    json.dump(sorted(done), open(tmp, 'w'))
    os.replace(tmp, done_path)
    el = time.time() - t0
    print(f"done in {el/60:.1f} min: cities ok {STATS['cities_ok']} fail {STATS['cities_fail']} "
          f"| movies {STATS['movies']} shows {STATS['shows']} venues {STATS['venues']} "
          f"| blocked {STATS['blocked']}", flush=True)


if __name__ == '__main__':
    main()