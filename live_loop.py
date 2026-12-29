"""Live theatre-wise collection job.

Every round:
  1. District and BookMyShow run AT THE SAME TIME (all movies, theatre-wise)
  2. merge + de-duplicate both sites
  3. write city-wise clean CSV (City, State, Gross, Shows, Tickets, ATP, FF/SO, Occ %)
  4. send the CSV to Telegram
  5. break: round < 15 min -> 3 min; round >= 15 min -> 1 min
Errors: reported to Telegram, the site is retried once, then the loop continues.
At 02:00 IST: an extra pass for the next 2 days (up to 1 hour).

Usage:
  python live_loop.py                    # run forever
  python live_loop.py --once --date 2026-12-22
  python live_loop.py --no-telegram
"""
import argparse, atexit, ctypes, json, os, shutil, subprocess, sys, threading, time, traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from curl_cffi import requests, CurlMime

IST = timezone(timedelta(hours=5, minutes=30))
ROOT = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable
LOG_DIR = os.path.join(ROOT, 'live-logs')
os.makedirs(LOG_DIR, exist_ok=True)
TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN', '9195216489:AAFESVGbHqJ1rMzvD8RfXNGq2BBDBJyCyGY')
CHAT_ID = os.environ.get('TELEGRAM_CHAT_ID', '')
CHAT_FILE = os.path.join(ROOT, 'telegram-chat.json')
LOCK_FILE = os.path.join(ROOT, 'live-loop.lock')
WARNED = [False]
SNAP_ROOT = os.path.join(ROOT, 'snapshots')
LOG_FILE = None
LOG_LOCK = threading.Lock()


def snapshot(iso, keep_bms=False):
    """Move the previous round's raw files aside so this round re-fetches
    fresh live data (seat counts change all the time). Keeps last 2.
    When keep_bms=True (resuming after a BMS timeout), only District is rotated."""
    K = iso.replace('-', '')
    ts = datetime.now(IST).strftime('%Y%m%d-%H%M%S')
    dest = os.path.join(SNAP_ROOT, K, ts)
    os.makedirs(dest, exist_ok=True)
    rels = [f'district/sessions-{iso}.jsonl', f'district/done-cinemas-{iso}.json']
    if not keep_bms:
        rels = [f'seats-{K}.jsonl', f'shows-{K}.jsonl', f'fails-{K}.jsonl', f'done-venues-{K}.json'] + rels
    for rel in rels:
        p = os.path.join(ROOT, rel)
        if os.path.exists(p):
            try:
                os.replace(p, os.path.join(dest, os.path.basename(rel)))
            except OSError:
                pass
    base = os.path.join(SNAP_ROOT, K)
    olds = sorted(os.listdir(base))[:-2]
    for old in olds:
        shutil.rmtree(os.path.join(base, old), ignore_errors=True)
    return dest


def log(msg):
    line = f"[{datetime.now(IST):%Y-%m-%d %H:%M:%S}] {msg}"
    with LOG_LOCK:
        try:
            if sys.stdout is not None:
                print(line, flush=True)
        except Exception:
            pass
        if LOG_FILE:
            try:
                with open(LOG_FILE, 'a', encoding='utf-8') as f:
                    f.write(line + '\n')
            except OSError:
                pass


def _pid_alive(pid):
    if not pid or pid <= 0:
        return False
    if os.name != 'nt':
        # POSIX: signal-0 probe (checks existence without sending a real signal)
        try:
            os.kill(int(pid), 0)
            return True
        except OSError:
            return False
    try:
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
        k32.CloseHandle(h)
        return bool(ok and code.value == STILL_ACTIVE)
    except Exception:
        return False


def acquire_lock():
    """Prevent overlapping runs atomically (in addition to Task Scheduler IgnoreNew)."""
    payload = json.dumps({'pid': os.getpid(), 'started': datetime.now(IST).isoformat()}).encode('utf-8')
    for _attempt in range(3):
        try:
            fd = os.open(LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, payload)
            finally:
                os.close(fd)
            atexit.register(release_lock)
            return True
        except FileExistsError:
            old_pid = 0
            stale = False
            try:
                with open(LOCK_FILE, encoding='utf-8') as f:
                    data = json.load(f)
                old_pid = int(data.get('pid') or 0)
            except FileNotFoundError:
                continue
            except Exception:
                # Another process may have just created the file and is writing its PID.
                try:
                    if time.time() - os.path.getmtime(LOCK_FILE) < 30:
                        time.sleep(0.25)
                        try:
                            with open(LOCK_FILE, encoding='utf-8') as f:
                                data = json.load(f)
                            old_pid = int(data.get('pid') or 0)
                        except Exception:
                            log('another live_loop instance is starting up - skipping')
                            return False
                    else:
                        stale = True
                except OSError:
                    continue
            if old_pid and _pid_alive(old_pid) and old_pid != os.getpid():
                log(f'another live_loop instance is already running (pid {old_pid}) - skipping')
                return False
            if old_pid == 0 and not stale:
                log('another live_loop instance holds lock file - skipping')
                return False
            try:
                os.remove(LOCK_FILE)
            except FileNotFoundError:
                pass
            except OSError as e:
                log(f'could not remove stale lock ({e}) - skipping')
                return False
    log('could not acquire live_loop lock after retries - skipping')
    return False


def release_lock():
    try:
        if os.path.exists(LOCK_FILE):
            with open(LOCK_FILE, encoding='utf-8') as f:
                data = json.load(f)
            if int(data.get('pid') or 0) == os.getpid():
                os.remove(LOCK_FILE)
    except Exception:
        pass


# ---------------------- telegram ----------------------
def tg(method, files=None, timeout=25, **params):
    url = f'https://api.telegram.org/bot{TOKEN}/{method}'
    try:
        if files:
            mp = CurlMime()
            for name, (fname, fh, ctype) in files.items():
                mp.addpart(name=name, content_type=ctype, filename=fname, data=fh.read())
            r = requests.post(url, data=params, multipart=mp, impersonate='chrome', timeout=timeout)
        else:
            r = requests.post(url, data=params, impersonate='chrome', timeout=timeout)
        j = r.json()
        if not j.get('ok'):
            log('telegram error: ' + str(j)[:300])
        return j
    except Exception as e:
        log('telegram unreachable: ' + str(e)[:150])
        return {}


def chat_id():
    global CHAT_ID
    if CHAT_ID:
        return CHAT_ID
    if os.path.exists(CHAT_FILE):
        try:
            CHAT_ID = str(json.load(open(CHAT_FILE)).get('chat_id') or '')
        except Exception:
            pass
    if not CHAT_ID:
        j = tg('getUpdates', timeout=0)
        for u in (j.get('result') or []):
            for k in ('channel_post', 'message', 'edited_channel_post', 'my_chat_member'):
                ch = (u.get(k) or {}).get('chat') or {}
                if ch.get('id'):
                    CHAT_ID = str(ch['id'])
                    json.dump({'chat_id': CHAT_ID, 'title': ch.get('title') or ch.get('username')},
                              open(CHAT_FILE, 'w'))
                    log('telegram chat id detected: ' + CHAT_ID)
                    break
            if CHAT_ID:
                break
    return CHAT_ID


def send_msg(text):
    cid = chat_id()
    if not cid:
        if not WARNED[0]:
            log('no telegram chat id yet - post one message in the channel to enable sending')
            WARNED[0] = True
        return
    tg('sendMessage', chat_id=cid, text=text[:3900], disable_web_page_preview='true')


def send_doc(path, caption=''):
    cid = chat_id()
    if not cid or not os.path.exists(path):
        return
    ext = os.path.splitext(path)[1].lower()
    ctype = {'.csv': 'text/csv',
             '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
             '.json': 'application/json'}.get(ext, 'application/octet-stream')
    with open(path, 'rb') as f:
        tg('sendDocument', chat_id=cid, caption=caption[:1000], timeout=120,
           files={'document': (os.path.basename(path), f, ctype)})


def push_breakdown_to_site(iso, source):
    """Push rich Ticket Mode breakdowns (seats-movie or bms-district) to boxofficecollections.in."""
    try:
        from push_ticket_mode import push_source
        j = push_source(iso, source)
        if not j.get('skipped'):
            log(f"ticket-mode sync OK ({iso}, {source}): matched={j.get('matched')} upserted={j.get('upserted')}")
    except Exception as e:
        log(f"ticket-mode sync failed ({source}, non-fatal): {str(e)[:150]}")


def push_to_site(path, iso):
    """Push merged live city CSV straight to boxofficecollections.in (never fatal)."""
    cfg_path = os.path.join(ROOT, '.site_ingest.json')
    if not os.path.exists(cfg_path) or not os.path.exists(path):
        return
    try:
        cfg = json.load(open(cfg_path, encoding='utf-8'))
        url = cfg.get('url', 'https://boxofficecollections.in/api/ingest/city-csv')
        secret = cfg.get('secret', '')
        if not secret:
            return
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            csv_text = f.read()
        r = requests.post(
            f'{url}?date={iso}',
            headers={'x-secret': secret, 'Content-Type': 'text/csv; charset=utf-8'},
            data=csv_text.encode('utf-8'),
            timeout=45,
        )
        if r.status_code == 200:
            j = r.json()
            log(f"site sync OK ({iso}): matched={j.get('matched')} snapshots={j.get('snapshots')} days={j.get('dayUpdates')}")
        else:
            log(f"site sync HTTP {r.status_code}: {r.text[:160]}")
    except Exception as e:
        log(f"site sync failed (non-fatal): {str(e)[:150]}")


_NO_WINDOW = 0x08000000 if os.name == 'nt' else 0


# ---------------------- subprocess helpers ----------------------
def _kill_tree(pid):
    try:
        if os.name == 'nt':
            subprocess.run(['taskkill', '/T', '/F', '/PID', str(pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=15, creationflags=_NO_WINDOW)
        else:
            # POSIX: children run in their own session (start_new_session=True),
            # so kill the whole process group; fall back to the single pid.
            import signal
            try:
                os.killpg(os.getpgid(int(pid)), signal.SIGKILL)
            except OSError:
                os.kill(int(pid), signal.SIGKILL)
    except Exception:
        pass


def run(cmd, cwd, tag, timeout=1800):
    log(f'run {tag}')
    env = os.environ.copy()
    env['PYTHONUNBUFFERED'] = '1'
    p = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, errors='replace', env=env, creationflags=_NO_WINDOW,
                         start_new_session=True)
    rc = 0
    out = ''
    try:
        out, _ = p.communicate(timeout=timeout)
        rc = p.returncode
    except subprocess.TimeoutExpired:
        log(f'TIMEOUT {tag} after {timeout}s - killing pid {p.pid}')
        _kill_tree(p.pid)
        try:
            out, _ = p.communicate(timeout=10)
        except Exception:
            pass
        out = (out or '') + f'\n[TIMEOUT after {timeout}s]\n'
        rc = 124
    with open(os.path.join(LOG_DIR, tag + '.log'), 'a', encoding='utf-8') as f:
        f.write(f'=== {datetime.now(IST):%Y-%m-%d %H:%M:%S} ===\n')
        f.write((out or '')[-20000:])
        f.write(f'\n[exit {rc}]\n')
    if rc:
        # echo failure output to stdout so it lands in CI step logs
        print(f'--- {tag} failed (rc={rc}) - output tail ---')
        print((out or '')[-3000:])
    return rc


def district_round(iso):
    # always aggregate, even if the fetch timed out (partial sessions still
    # feed the merged report); generous timeout for throttled datacenter IPs
    rf = run([PY, 'fetch_sessions.py', '--date', iso, '--threads', '3', '--delay', '0.25'],
             os.path.join(ROOT, 'district'), f'district-fetch-{iso}', timeout=2400)
    ra = run([PY, 'aggregate_district.py', iso], os.path.join(ROOT, 'district'),
             f'district-agg-{iso}', timeout=300)
    return rf or ra


# rolling focus window (hours): seat layouts only for shows starting within
# this window; 0 = fetch seats for every show. (fast_scrape --seat-window)
SEAT_WINDOW = 4.0


def bms_round(iso, venue_threads=20, seat_threads=35, timeout=2700,
              proxies='', no_proxy=False, proxy_limit=60):
    K = iso.replace('-', '')
    cmd = [PY, 'fast_scrape.py', '--date', K, '--venue-threads', str(venue_threads),
           '--seat-threads', str(seat_threads), '--proxy-limit', str(proxy_limit),
           '--seat-window', str(SEAT_WINDOW)]
    if proxies:
        cmd += ['--proxies', proxies]
    if no_proxy:
        cmd += ['--no-proxy']
    return run(cmd, ROOT, f'bms-{iso}', timeout=timeout)


def seatsmovie_round(iso, timeout=3600, threads=8, delay=0.1):
    """seats.movie (BMS+District aggregator): shows/theatres/prices per movie.
    Supplementary source - its failure never fails the round."""
    rc = run([PY, 'fetch_seats_movie.py', '--date', iso, '--threads', str(threads),
              '--delay', str(delay)], os.path.join(ROOT, 'seats-movie'),
             f'seatsmovie-fetch-{iso}', timeout=timeout)
    if rc:
        return rc
    return run([PY, 'aggregate_seats_movie.py', iso], os.path.join(ROOT, 'seats-movie'),
                f'seatsmovie-agg-{iso}', timeout=300)


def merge_round(iso):
    K = iso.replace('-', '')
    rc = run([PY, 'theatre-movie-report.py', iso], ROOT, f'merge-{iso}', timeout=300)
    return (rc, os.path.join(ROOT, f'movie-city-clean-{K}.csv'),
            os.path.join(ROOT, f'theatre-movie-report-{K}.xlsx'))


def _count_lines(path):
    try:
        with open(path, 'rb') as f:
            return sum(1 for _ in f)
    except OSError:
        return 0


def bms_coverage(iso):
    """(shows, seats, venues_done, venues_active_total) for the completeness gate.
    venues_done counts BMS venues whose showtimes were already fetched; the
    total is the active (not 'down') venues in the cached all-India list."""
    K = iso.replace('-', '')
    n_shows = _count_lines(os.path.join(ROOT, f'shows-{K}.jsonl'))
    n_seats = _count_lines(os.path.join(ROOT, f'seats-{K}.jsonl'))
    try:
        done = len(json.load(open(os.path.join(ROOT, f'done-venues-{K}.json'))))
    except Exception:
        done = 0
    try:
        venues = json.load(open(os.path.join(ROOT, 'all-venues.json')))
        total = sum(1 for v in venues if not v.get('down'))
    except Exception:
        total = 0
    return n_shows, n_seats, done, total


# ---------------------- one round ----------------------
def do_round(iso, send=True, fresh=True, venue_threads=20, seat_threads=35, bms_timeout=2700,
             proxies='', no_proxy=False, proxy_limit=60):
    t0 = time.time()
    K = iso.replace('-', '')
    resume_flag = os.path.join(ROOT, f'bms-resume-{K}.flag')
    seats_path = os.path.join(ROOT, f'seats-{K}.jsonl')
    resuming_bms = bool(fresh and os.path.exists(resume_flag) and _count_lines(seats_path) > 0)
    if resuming_bms:
        log(f'resuming BMS for {iso} from {_count_lines(seats_path)} saved seat rows')
    if fresh:
        snapshot(iso, keep_bms=resuming_bms)
    with ThreadPoolExecutor(max_workers=3) as tp:
        fd = tp.submit(district_round, iso)
        fb = tp.submit(bms_round, iso, venue_threads, seat_threads, bms_timeout,
                       proxies, no_proxy, proxy_limit)
        fse = tp.submit(seatsmovie_round, iso)
        rse = fse.result()
        if not rse:
            push_breakdown_to_site(iso, 'seats-movie')
        rd, rb = fd.result(), fb.result()
    if rse:
        log(f'seats.movie round rc={rse} (supplementary - not fatal)')
    if rd or rb:
        # Don't retry a site that already burned its full timeout
        retry_d = rd and rd != 124
        retry_b = rb and rb != 124
        if retry_d or retry_b:
            log(f'site error district={rd} bms={rb}; retrying failed non-timeout sites once')
            if retry_d:
                rd = district_round(iso)
            if retry_b:
                rb = bms_round(iso, venue_threads, seat_threads, bms_timeout,
                               proxies, no_proxy, proxy_limit)
    # --- smart auto-fill: guarantee full BMS coverage before sending ---
    # Re-runs BMS incrementally (fast_scrape resumes from done-venues + seats,
    # so only the missing venues/shows are fetched) until coverage is good.
    # This turns a sparse round (e.g. 126 shows) into a full one without a
    # costly re-fetch from zero.
    MIN_SHOWS, MIN_COVERAGE, MAX_FILL = 12000, 0.90, 3
    for fill in range(1, MAX_FILL + 1):
        n_shows, n_seats, done, total = bms_coverage(iso)
        cov = (done / total) if total else 0
        # require BOTH enough shows AND high venue coverage for "full" results;
        # each fill re-runs BMS (resumable) to retry throttled/failed venues
        if n_shows >= MIN_SHOWS and (not total or cov >= MIN_COVERAGE):
            log(f'BMS coverage good: {done}/{total} venues ({cov*100:.0f}%), '
                f'{n_shows} shows, {n_seats} seat rows')
            break
        log(f'BMS coverage low ({done}/{total} venues {cov*100:.0f}%, '
            f'{n_shows} shows) - auto-fill {fill}/{MAX_FILL} (incremental resume)')
        rb = bms_round(iso, venue_threads, seat_threads, bms_timeout, proxies,
                       no_proxy, proxy_limit)
        if rb:                       # timed out or failed again - stop filling
            break
    n_shows, n_seats, done, total = bms_coverage(iso)
    cov = (done / total) if total else 0
    if rb == 124:
        # Save partial BMS progress so the next tick finishes instead of restarting from 0
        try:
            with open(resume_flag, 'w', encoding='utf-8') as f:
                f.write(datetime.now(IST).isoformat())
            log(f'marked {iso} BMS for resume on next round ({n_seats} seat rows kept)')
        except OSError:
            pass
    elif rb == 0 and os.path.exists(resume_flag):
        try:
            os.remove(resume_flag)
        except OSError:
            pass
    # rc=124 (BMS timeout) is already handled above via the resume flag, so
    # don't raise for it - only raise for true failures (other rc values).
    if (rd and rd != 124) or (rb and rb != 124):
        # rc=124 = timeout, already handled (district: partial data still
        # aggregated; bms: resume flag) - don't fail the round over it
        raise RuntimeError(f'round {iso}: district rc={rd}, bms rc={rb}')
    rc, csvp, xlsxp = merge_round(iso)
    if rc:
        raise RuntimeError(f'merge failed for {iso} (rc={rc})')
    dur = time.time() - t0
    log(f'round {iso} done in {dur/60:.1f} min '
        f'(BMS {done}/{total} venues {cov*100:.0f}%, {n_seats}/{n_shows} shows)')
    push_to_site(csvp, iso)
    push_breakdown_to_site(iso, 'bms-district')
    # Re-run seats.movie aggregation now that THIS round's BMS+District booked
    # seats are complete, so Gross / Tickets / Occ % are freshly joined before
    # pushing to Ticket Mode (zero network requests, pure local join).
    sm_agg_rc = run([PY, 'aggregate_seats_movie.py', iso],
                    os.path.join(ROOT, 'seats-movie'),
                    f'seatsmovie-agg-{iso}', timeout=300)
    if not sm_agg_rc:
        push_breakdown_to_site(iso, 'seats-movie')
    else:
        log(f'seats.movie post-merge re-agg rc={sm_agg_rc} (non-fatal)')
    # ONE report per round: the refreshed seats.movie Excel (coverage + prices +
    # Gross/Tickets/Occ % joined from the now-complete BMS+District data) with
    # the round summary in the caption.  Falls back to the merged CSV if missing.
    if send:
        note = f' - {cov*100:.0f}% venue coverage' if total else ''
        sm_xlsx = os.path.join(ROOT, 'seats-movie', f'seats-movie-report-{K}.xlsx')
        if os.path.exists(sm_xlsx):
            send_doc(sm_xlsx, f'Movie report {iso} | {dur/60:.0f} min{note} | '
                              f'{n_shows:,} shows, {n_seats:,} seats | '
                              f'BMS + District + seats.movie')
        else:
            send_msg(f'✅ Round {iso} complete in {dur/60:.1f} min{note} '
                     f'({n_seats:,}/{n_shows:,} shows)')
            send_doc(csvp, f'Movie x City clean data {iso}')
    return dur


# ---------------------- main ----------------------
def main():
    global LOG_FILE
    ap = argparse.ArgumentParser()
    ap.add_argument('--date', help='fixed date YYYY-MM-DD (default: today IST)')
    ap.add_argument('--once', action='store_true')
    ap.add_argument('--next-days', action='store_true',
                    help='run the next-2-days pass (used by the daily 02:00 AM task)')
    ap.add_argument('--rounds', type=int, default=0, help='stop after N rounds (0 = forever)')
    ap.add_argument('--no-telegram', action='store_true')
    ap.add_argument('--interval', type=int, default=0,
                    help='fixed cadence in seconds: start a round every N seconds')
    ap.add_argument('--break-short', type=int, default=180)
    ap.add_argument('--break-long', type=int, default=60)
    ap.add_argument('--night-hour', type=int, default=2,
                    help='hour (IST) for the once-daily advance-sales pass (default 2 = 2 AM)')
    ap.add_argument('--daily-start-hour', type=int, default=5,
                    help='hour (IST) daily collection resumes after the night window (default 5 = 5 AM)')
    ap.add_argument('--daily-stop-hour', type=int, default=1,
                    help='hour (IST) daily collection pauses for the night window (default 1 = 1 AM)')
    ap.add_argument('--venue-threads', type=int, default=20)
    ap.add_argument('--seat-threads', type=int, default=35)
    ap.add_argument('--bms-timeout', type=int, default=3600,
                    help='max seconds for one BMS scrape before aborting (default: 3600 = 60 min)')
    ap.add_argument('--proxies', default='',
                    help='comma-separated proxy URLs passed to the BMS scraper')
    ap.add_argument('--no-proxy', action='store_true',
                    help='disable public proxy rotation in the BMS scraper')
    ap.add_argument('--proxy-limit', type=int, default=60,
                    help='max validated public proxies to keep per round (default 60)')
    ap.add_argument('--log-file', help='append log lines directly to this file')
    ap.add_argument('--no-fresh', action='store_true',
                    help='resume instead of re-fetching a fresh snapshot')
    a = ap.parse_args()
    send = not a.no_telegram
    if a.log_file:
        LOG_FILE = a.log_file if os.path.isabs(a.log_file) else os.path.join(ROOT, a.log_file)

    if not acquire_lock():
        return

    if a.next_days:
        now = datetime.now(IST)
        log('next-days pass starting')
        start = time.time()
        for off in (1, 2):
            d = (now.date() + timedelta(days=off)).isoformat()
            if time.time() - start > 3600:
                log('next-days pass hit 1h budget - stopping')
                break
            try:
                do_round(d, send=send, fresh=not a.no_fresh,
                         venue_threads=a.venue_threads, seat_threads=a.seat_threads,
                         bms_timeout=a.bms_timeout, proxies=a.proxies, no_proxy=a.no_proxy,
                         proxy_limit=a.proxy_limit)
            except Exception as e:
                log(f'night pass {d} error: {e}')
                log(traceback.format_exc()[-1500:])
                if send:
                    send_msg(f'❌ night pass {d}: {str(e)[:800]}')
        log('next-days pass done')
        return

    if a.once:
        iso = a.date or datetime.now(IST).date().isoformat()
        try:
            do_round(iso, send=send, fresh=not a.no_fresh,
                     venue_threads=a.venue_threads, seat_threads=a.seat_threads,
                     bms_timeout=a.bms_timeout, proxies=a.proxies, no_proxy=a.no_proxy,
                         proxy_limit=a.proxy_limit)
        except Exception as e:
            log('ERROR ' + str(e))
            log(traceback.format_exc()[-1500:])
            if send:
                send_msg('❌ ERROR in round: ' + str(e)[:900])
            sys.exit(1)
        return

    log('live loop starting')
    send_msg('🚀 Live collection job started (District + BookMyShow, theatre-wise)')
    done_rounds = 0
    last_night = None
    stop_file = os.path.join(ROOT, 'live-loop.stop')
    while True:
        if os.path.exists(stop_file):
            log('stop file found - exiting')
            break
        now = datetime.now(IST)
        # Night window (default 01:00-05:00 IST): no daily collection.  One
        # advance-sales pass for the next 2 days fires at --night-hour (default
        # 02:00), running to full coverage via the auto-fill gate; then the loop
        # idles until --daily-start-hour (default 05:00) when daily work resumes.
        if not a.date and a.daily_stop_hour <= now.hour < a.daily_start_hour:
            if now.hour == a.night_hour and last_night != now.date().isoformat():
                last_night = now.date().isoformat()
                log(f'{a.night_hour:02d}:00 advance-sales pass for the next 2 days')
                start = time.time()
                for off in (1, 2):
                    d = (now.date() + timedelta(days=off)).isoformat()
                    if time.time() - start > 3600:
                        log('advance-sales pass hit 1h budget - stopping')
                        break
                    try:
                        do_round(d, send=send, fresh=not a.no_fresh,
                                 venue_threads=a.venue_threads, seat_threads=a.seat_threads,
                                 bms_timeout=a.bms_timeout, proxies=a.proxies,
                                 no_proxy=a.no_proxy, proxy_limit=a.proxy_limit)
                    except Exception as e:
                        log(f'night pass {d} error: {e}')
                        if send:
                            send_msg(f'❌ night pass {d}: {str(e)[:800]}')
                log('advance-sales pass done')
            time.sleep(300)
            continue
        # Daily hours (default 05:00-01:00 IST): normal rounds
        iso = a.date or now.date().isoformat()
        try:
            dur = do_round(iso, send=send, fresh=not a.no_fresh,
                           venue_threads=a.venue_threads, seat_threads=a.seat_threads,
                           bms_timeout=a.bms_timeout)
            if a.interval:
                wait = max(0, a.interval - dur)
            else:
                wait = a.break_short if dur < 15 * 60 else a.break_long
            log(f'break {wait}s (round {dur/60:.1f} min)')
            time.sleep(wait)
        except Exception as e:
            log('ERROR ' + str(e))
            log(traceback.format_exc()[-1500:])
            if send:
                send_msg('❌ ERROR in live loop: ' + str(e)[:900])
            time.sleep(60)
        done_rounds += 1
        if a.rounds and done_rounds >= a.rounds:
            break
    log('live loop stopped')


if __name__ == '__main__':
    main()
