"""One theatre-wise round for every site (all movies), for a given date.

Each collector loops THEATRES: for every cinema it pulls all of that day's
shows and their seat maps, so a single round covers every movie - no
per-movie runs. Runs are resumable: rerun the same command and it continues.

Usage:
    python run_all_theatres.py --date 2026-12-21
    python run_all_theatres.py --date 2026-12-21 --sites district,pvr
    python run_all_theatres.py --date 2026-12-21 --sites bms --rps 3

Default sites: District + BookMyShow.
"""
import argparse, os, subprocess, sys, time

ROOT = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable


def run(cmd, cwd, log_path):
    print(f">> [{os.path.basename(cwd) or 'root'}] {' '.join(cmd[1:])}", flush=True)
    with open(log_path, 'a', encoding='utf-8') as log:
        p = subprocess.run(cmd, cwd=cwd, stdout=log, stderr=subprocess.STDOUT)
    print(f"   exit {p.returncode}  (log: {os.path.relpath(log_path, ROOT)})", flush=True)
    return p.returncode


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--date', required=True, help='YYYY-MM-DD (or YYYYMMDD for bms)')
    ap.add_argument('--sites', default='district,bms,seatsmovie')
    ap.add_argument('--rps', type=float, default=3.0)
    ap.add_argument('--bms-threads', type=int, default=70)
    a = ap.parse_args()
    iso = a.date if '-' in a.date else f'{a.date[:4]}-{a.date[4:6]}-{a.date[6:]}'
    K = iso.replace('-', '')
    sites = [s.strip() for s in a.sites.split(',') if s.strip()]
    if 'inox' in sites:
        sites = [s if s != 'inox' else 'inx' for s in sites]

    jobs = {
        'district': [
            ([PY, 'fetch_sessions.py', '--date', iso, '--threads', '3', '--delay', '0.25'], 'district'),
            ([PY, 'aggregate_district.py', iso], 'district'),
        ],
        'cinepolis': [
            ([PY, 'fetch_cinepolis.py', '--date', iso, '--rps', str(max(1.5, a.rps / 2))], 'cinepolis'),
            ([PY, 'aggregate_cinepolis.py', iso], 'cinepolis'),
        ],
        'pvr': [
            ([PY, 'fetch_pvr.py', '--phase', 'all', '--date', iso, '--rps', str(a.rps)], 'pvr'),
            ([PY, 'aggregate_pvr.py', iso], 'pvr'),
        ],
        'inx': [
            ([PY, 'fetch_inox.py', '--phase', 'all', '--date', iso, '--rps', str(a.rps)], 'inox'),
            ([PY, 'aggregate_inox.py', iso], 'inox'),
        ],
        'bms': [
            ([PY, 'fast_scrape.py', '--date', K, '--venue-threads', '25',
              '--seat-threads', str(a.bms_threads)], ''),
        ],
        'seatsmovie': [
            ([PY, 'fetch_seats_movie.py', '--date', iso, '--threads', '8',
              '--delay', '0.1'], 'seats-movie'),
            ([PY, 'aggregate_seats_movie.py', iso], 'seats-movie'),
        ],
    }

    t0 = time.time()
    print(f'=== theatre-wise round {iso} | sites: {", ".join(sites)} ===', flush=True)
    for site in sites:
        if site not in jobs:
            print(f'unknown site {site}; choose from {list(jobs)}')
            continue
        for cmd, folder in jobs[site]:
            cwd = os.path.join(ROOT, folder) if folder else ROOT
            log = os.path.join(ROOT, f'loop-{K}-{site}.log')
            run(cmd, cwd, log)
    # one merged, de-duplicated report when both aggregators ran
    if 'district' in sites and 'bms' in sites:
        print('>> merging BookMyShow + District into one de-duplicated report', flush=True)
        run([PY, 'theatre-movie-report.py', iso], ROOT,
            os.path.join(ROOT, f'loop-{K}-combined.log'))
    print(f'=== round finished in {(time.time()-t0)/60:.1f} min ===', flush=True)


if __name__ == '__main__':
    main()
