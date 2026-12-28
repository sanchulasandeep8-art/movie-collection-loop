"""District.in session + seat-availability collector for one date.

For every cinema id (from District's cinema sitemap + city API) calls
/gw/consumer/movies/v1/cinema/sessions?meta=1&reqData=1&cinemaId=..&date=..
Each session carries areas[] with exact price, sTotal and sAvail.
booked = sTotal - sAvail; collection = sum(booked * price).

Throttled (low concurrency + pauses), adaptive slowdown on 403/429.
Usage: python fetch_sessions.py [--date 2026-12-19] [--threads 4]
"""
import argparse, json, os, random, re, threading, time
from concurrent.futures import ThreadPoolExecutor
from curl_cffi import requests

BASE = 'https://www.district.in/gw'
TL = threading.local()
LOCK = threading.Lock()
COOLDOWN = [0.0]
STATS = {'ok': 0, 'fail': 0, 'blocked': 0, 'sessions': 0}
STOP = threading.Event()


def headers(city_id=None):
    gt = f"{int(time.time()*1000)}_{random.randint(10**17,10**18-1)}_{''.join(random.choices('abcdef0123456789',k=24))}"
    h = {'Accept': 'application/json', 'Referer': 'https://www.district.in/movies/',
         'x-guest-token': gt, 'x-app-type': 'ed_web', 'x-client-id': 'district-web',
         'x-app-version': '11.11.1'}
    if city_id:
        h['x-city-id'] = str(city_id)
    return h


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


def fetch_sessions(cinema_id, date, attempts=4):
    for i in range(attempts):
        wait_cooling()
        try:
            r = sess().get(BASE + '/consumer/movies/v1/cinema/sessions',
                           params={'meta': 1, 'reqData': 1, 'cinemaId': str(cinema_id), 'date': date},
                           headers=headers(), timeout=20)
            if r.status_code == 200:
                return r.json()
            if r.status_code in (403, 429):
                with LOCK:
                    STATS['blocked'] += 1
                    COOLDOWN[0] = max(COOLDOWN[0], time.time() + 15 + 15 * i)
                time.sleep(1 + i)
            else:
                time.sleep(0.4 + 0.5 * i)
        except Exception:
            time.sleep(0.5 + 0.5 * i)
    return None


def parse_response(j, date):
    meta = j.get('meta') or {}
    cinema = meta.get('cinema') or {}
    movies = {str(m.get('id')): m for m in (meta.get('movies') or [])}
    rows = []
    for s in ((j.get('pageData') or {}).get('sessions') or []):
        if date and s.get('showDate') and s.get('showDate') != date:
            continue
        mv = movies.get(str(s.get('mid')), {})
        areas_out = []
        total = booked = 0
        coll = 0.0
        for a in (s.get('areas') or []):
            st = int(a.get('sTotal') or 0)
            av = int(a.get('sAvail') or 0)
            bk = max(0, st - av)
            price = a.get('price')
            try:
                pf = float(price) if price is not None else 0.0
            except (TypeError, ValueError):
                pf = 0.0
            total += st
            booked += bk
            coll += bk * pf
            areas_out.append({'label': a.get('label'), 'code': a.get('code'),
                              'price': price, 'seats': st, 'available': av,
                              'booked': bk, 'sType': a.get('sType')})
        rows.append({
            'cinemaId': cinema.get('id') or s.get('cid'),
            'cinemaName': cinema.get('name') or cinema.get('label'),
            'city': cinema.get('city'), 'state': cinema.get('state'),
            'address': cinema.get('address'), 'pid': s.get('pid'),
            'sid': str(s.get('sid')), 'movieId': s.get('mid'),
            'contentId': mv.get('contentId'), 'film': mv.get('name') or mv.get('label'),
            'lang': s.get('lang') or mv.get('lang'), 'format': s.get('scrnFmt') or mv.get('scrnFmt'),
            'formatId': s.get('fid') or s.get('mcd'),
            'showTime': s.get('showTime'), 'showTimeText': s.get('showTimeText'),
            'showDate': s.get('showDate'), 'audi': s.get('audi'),
            'sType': s.get('sType'), 'seats_total': total, 'seats_booked': booked,
            'collection': round(coll, 2), 'areas': areas_out,
        })
    return cinema, rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--date', default='2026-12-19')
    ap.add_argument('--threads', type=int, default=3)
    ap.add_argument('--delay', type=float, default=0.25)
    args = ap.parse_args()
    date = args.date

    ids = []
    if os.path.exists('sitemap_cinemas.json'):
        ids = json.load(open('sitemap_cinemas.json'))
    else:
        r = requests.get('https://cdn.district.in/sitemap/sitemap-cinema-detail-pages.xml',
                         impersonate='chrome', timeout=30)
        ids = sorted({int(m.group(1)) for m in
                      (re.search(r'-CD(\d+)$', u) for u in re.findall(r'<loc>([^<]+)</loc>', r.text))
                      if m})
        json.dump(ids, open('sitemap_cinemas.json', 'w'))
    # add ids from city discovery
    if os.path.exists('cinemas.json'):
        known = {c['id'] for c in json.load(open('cinemas.json', encoding='utf-8'))}
        ids = sorted(set(ids) | known)
    print('cinemas to scan:', len(ids))

    out_path = f'sessions-{date}.jsonl'
    meta_path = f'cinemas-{date}.jsonl'
    done_path = f'done-cinemas-{date}.json'
    done = set()
    if os.path.exists(done_path) and os.path.exists(out_path):
        done = set(json.load(open(done_path)))
    todo = [i for i in ids if i not in done]
    print('already done:', len(done), 'todo:', len(todo))

    fh = open(out_path, 'a', encoding='utf-8')
    mfh = open(meta_path, 'a', encoding='utf-8')
    t0 = time.time()
    n_done = [0]

    def work(cid):
        if STOP.is_set():
            return
        j = fetch_sessions(cid, date)
        with LOCK:
            if j is None:
                STATS['fail'] += 1
            else:
                cinema, rows = parse_response(j, date)
                if cinema:
                    mfh.write(json.dumps(cinema, ensure_ascii=False) + '\n')
                for r in rows:
                    fh.write(json.dumps(r, ensure_ascii=False) + '\n')
                fh.flush()
                STATS['ok'] += 1
                STATS['sessions'] += len(rows)
            done.add(cid)
            n_done[0] += 1
            if n_done[0] % 100 == 0:
                el = time.time() - t0
                print(f'[{el:6.1f}s] {n_done[0]}/{len(todo)} cinemas ok {STATS["ok"]} '
                      f'fail {STATS["fail"]} blocked {STATS["blocked"]} '
                      f'sessions {STATS["sessions"]} ({n_done[0]/el:.1f}/s)', flush=True)
                tmp = done_path + '.tmp'
                json.dump(sorted(done), open(tmp, 'w'))
                os.replace(tmp, done_path)
        time.sleep(args.delay)   # gentle pacing

    with ThreadPoolExecutor(max_workers=args.threads) as tp:
        list(tp.map(work, todo))
    fh.close(); mfh.close()
    json.dump(sorted(done), open(done_path, 'w'))
    print(f'done in {time.time()-t0:.1f}s: ok {STATS["ok"]} fail {STATS["fail"]} '
          f'blocked {STATS["blocked"]} sessions {STATS["sessions"]}')


if __name__ == '__main__':
    main()
