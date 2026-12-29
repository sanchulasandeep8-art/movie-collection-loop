"""seats.movie aggregation: shows / theatres / cities / price ranges by
movie / city / theatre / movie-city / theatre-movie.

seats.movie gives showtimes + area-level prices (not booked seats), so this
reports coverage (how many shows/theatres each film plays) and pricing, which
complements the BMS/District booked-seat + collection numbers.

Reads seats-shows-{date}.jsonl (show level) and seats-movies-{date}.jsonl
(movie x city summary). Writes CSVs + an Excel workbook.

Usage: python aggregate_seats_movie.py 2026-12-28
"""
import collections, csv, json, os, sys

D = sys.argv[1] if len(sys.argv) > 1 else '2026-12-28'
DATEKEY = D.replace('-', '')
SHOWS = f'seats-shows-{DATEKEY}.jsonl'
MOVIES = f'seats-movies-{DATEKEY}.jsonl'


def load(p):
    if not os.path.exists(p):
        return []
    out = []
    for l in open(p, encoding='utf-8'):
        l = l.strip()
        if l:
            try:
                out.append(json.loads(l))
            except Exception:
                pass
    return out


def write_csv(p, rows, fields=None):
    fields = fields or (list(rows[0].keys()) if rows else ['none'])
    with open(p, 'w', newline='', encoding='utf-8-sig') as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def prices_of(show):
    """(min, max) price for a show, preferring category prices.

    A price of 0 is treated as a placeholder (the aggregator left that tier's
    price unset), not a real free ticket, so it is excluded.  This keeps the
    movie/city/theatre Min Price at the cheapest *priced* tier instead of
    dragging it to 0 because of one unset tier.
    """
    cats = show.get('categories') or []
    ps = [c.get('price') for c in cats
          if isinstance(c.get('price'), (int, float)) and c.get('price') > 0]
    if not ps:
        mn, mx = show.get('min_price'), show.get('max_price')
        ps = [p for p in (mn, mx) if isinstance(p, (int, float)) and p > 0]
    if not ps:
        return None, None
    return min(ps), max(ps)


def _norm(s):
    """Normalize a film/city name for revenue matching."""
    import re as _re
    return _re.sub(r'[^a-z0-9]', '', (s or '').lower())


def _dedup_venue_cities(rows):
    """seats.movie lists the same venue under multiple nearby city slugs
    (e.g. one Kothapeta theatre repeated under 18 towns), and the sources
    spell the same theatre slightly differently ('PVR: X' vs 'PVR X',
    'Miraj Cinemas : X' vs 'Miraj Cinemas: X').  Collapse to one row per
    (venue, event, session) show with ONE canonical spelling and ONE
    canonical city per venue: most common spelling wins; city = the city
    named inside the venue name when present, else most frequent, else
    first alphabetically."""
    seen = {}
    venue_city = collections.defaultdict(collections.Counter)
    venue_name = collections.defaultdict(collections.Counter)
    for r in rows:
        vn = (r.get('venue_name') or '').strip()
        vkey = _norm(vn)
        venue_name[vkey][vn] += 1
        venue_city[vkey][(r.get('city_name') or '').strip()] += 1
        # show identity = venue + film + time + screen: the aggregator
        # re-lists the same show with fresh event/session ids every round,
        # so ids alone never dedup - last occurrence wins (latest fetch)
        skey = (vkey, _norm(r.get('title')), (r.get('time') or '').strip(),
                (r.get('screen_name') or '').strip())
        seen[skey] = r
    canon_name, canon_city = {}, {}
    for vkey, cities in venue_city.items():
        name = min(venue_name[vkey], key=lambda s: -venue_name[vkey][s])
        canon_name[vkey] = name
        pick = next((cn for cn in cities
                     if cn and cn.lower() in name.lower()), None)
        if pick is None:
            pick = min(cities, key=lambda cn: (-cities[cn], cn))
        canon_city[vkey] = pick
    out = []
    for skey, r in seen.items():
        r = dict(r)
        vkey = skey[0]
        r['venue_name'] = canon_name.get(vkey) or r.get('venue_name')
        r['city_name'] = canon_city.get(vkey) or r.get('city_name')
        out.append(r)
    return out


def _tokenize(s):
    import re as _re
    return set(w for w in _re.split(r'[^a-z0-9]+', (s or '').lower()) if w)


def _merge_similar_venues(rows):
    """Same physical theatre, different name structures across sources
    ('G3 Bhaskar Talkies, Santhi Nagar, Gudivada' vs 'G3 Bhaskar Talkies:
    Gudivada').  Greedy merge: venues processed by show count (biggest
    first); one joins an accepted canonical when token Jaccard >= 0.6 or
    one name's tokens are a subset of the other's with >= 3 shared.  The
    group keeps the biggest venue's spelling and one canonical city (the
    city named inside the canonical name, else most frequent)."""
    votes = collections.Counter()
    for r in rows:
        votes[(r.get('venue_name') or '').strip()] += 1
    accepted = []          # [(canonical, tokens)]
    assign = {}
    for vn in sorted(votes, key=lambda k: (-votes[k], k)):
        toks = _tokenize(vn)
        if not toks:
            assign[vn] = vn
            continue
        for can, ctoks in accepted:
            shared = toks & ctoks
            if len(shared) / len(toks | ctoks) >= 0.6 or (
                    (toks <= ctoks or ctoks <= toks) and len(shared) >= 3):
                assign[vn] = can
                break
        else:
            accepted.append((vn, toks))
            assign[vn] = vn
    city_votes = collections.defaultdict(collections.Counter)
    for r in rows:
        can = assign.get((r.get('venue_name') or '').strip(),
                         (r.get('venue_name') or '').strip())
        city_votes[can][(r.get('city_name') or '').strip()] += 1
    out = []
    for r in rows:
        r = dict(r)
        vn = (r.get('venue_name') or '').strip()
        can = assign.get(vn, vn)
        r['venue_name'] = can
        cities = city_votes[can]
        pick = next((cn for cn in cities
                     if cn and cn.lower() in can.lower()), None)
        if pick is None and cities:
            pick = min(cities, key=lambda cn: (-cities[cn], cn))
        elif pick is None:
            pick = r.get('city_name')
        r['city_name'] = pick
        out.append(r)
    return out


def _dedup_shows_by_identity(rows):
    """Final show-level dedup after fuzzy venue merges: two spellings of one
    theatre can still carry the same show twice. Collapse on
    (venue, film, time, screen); last occurrence wins (latest fetch)."""
    seen = {}
    for r in rows:
        key = (_norm(r.get('venue_name')), _norm(r.get('title')),
               (r.get('time') or '').strip(), (r.get('screen_name') or '').strip())
        seen[key] = r
    return list(seen.values())


def load_revenue(datekey, date_iso):
    """Aggregate BookMyShow + District revenue per film and per film x city.

    Returns (rev_film, rev_film_city); each maps a normalized key to
    [gross, tickets, seats].  BMS revenue joins each show to its seat map by
    (venueCode, session) and sums collection / seats_booked / seats_total;
    District sums the same fields from its session rows.  A theatre listed on
    both platforms is counted once in each source.  The data files live one
    level up because this script runs from the seats-movie folder.
    """
    rev_film, rev_film_city = {}, {}

    def _add(film, city, gross, tickets, seats):
        nf = _norm(film)
        if not nf:
            return
        fe = rev_film.setdefault(nf, [0.0, 0, 0])
        fe[0] += gross; fe[1] += tickets; fe[2] += seats
        fce = rev_film_city.setdefault((nf, _norm(city)), [0.0, 0, 0])
        fce[0] += gross; fce[1] += tickets; fce[2] += seats

    # --- BookMyShow: each show joined to its seat map by (venueCode, session) ---
    shows = {}
    for r in load(f'../shows-{datekey}.jsonl'):
        shows.setdefault((r.get('venueCode'), str(r.get('session'))), r)
    seats = {}
    for r in load(f'../seats-{datekey}.jsonl'):
        seats.setdefault((r.get('venueCode'), str(r.get('session'))), r)
    for k, s in shows.items():
        st = seats.get(k)
        if not st:
            continue
        _add(s.get('film'), (s.get('city') or '').replace('-', ' ').title(),
             st.get('collection') or 0, st.get('seats_booked') or 0,
             st.get('seats_total') or 0)

    # --- District: session rows ---
    for r in load(f'../district/sessions-{date_iso}.jsonl'):
        _add(r.get('film'), r.get('city'),
             r.get('collection') or 0, r.get('seats_booked') or 0,
             r.get('seats_total') or 0)

    return rev_film, rev_film_city


def _rev_cols(gross, tickets, seats):
    """Turn [gross, tickets, seats] into (Gross, Tickets, Occ %) columns."""
    if not gross and not tickets:
        return None, None, None
    occ = round(100.0 * tickets / seats, 2) if seats else None
    return round(gross, 2), tickets, occ


def main():
    shows = _dedup_shows_by_identity(
        _merge_similar_venues(_dedup_venue_cities(load(SHOWS))))
    movies = load(MOVIES)
    print(f'show rows: {len(shows)} | movie rows: {len(movies)}')
    if not shows and not movies:
        raise SystemExit('no seats.movie data - run fetch_seats_movie.py first')

    # revenue joined from BookMyShow + District booked-seat data
    rev_film, rev_film_city = load_revenue(DATEKEY, D)

    mv = collections.defaultdict(lambda: {'cities': set(), 'theatres': set(),
                                          'shows': 0, 'langs': set(), 'formats': set(),
                                          'pmin': None, 'pmax': None, 'release': None,
                                          'runtime': None, 'sources': set()})
    city = collections.defaultdict(lambda: {'theatres': set(), 'shows': 0, 'movies': set()})
    th = collections.defaultdict(lambda: {'shows': 0, 'movies': set(), 'cities': set(),
                                          'states': set(), 'pmin': None, 'pmax': None,
                                          'company': None})
    mc = collections.defaultdict(lambda: {'theatres': set(), 'shows': 0,
                                          'pmin': None, 'pmax': None})
    tm = collections.defaultdict(lambda: {'shows': 0})
    show_rows = []

    for s in shows:
        title = s.get('title') or 'Unknown'
        cn = s.get('city_name') or ''
        st = s.get('state') or ''
        ven = s.get('venue_name') or ''
        pmin, pmax = prices_of(s)
        fmt = s.get('format') or ''

        m = mv[title]
        m['cities'].add(cn); m['theatres'].add(ven); m['shows'] += 1
        if s.get('primary_language'):
            m['langs'].add(s.get('primary_language'))
        for lg in (s.get('languages') or []):
            m['langs'].add(lg)
        if fmt:
            m['formats'].add(fmt)
        if pmin is not None:
            m['pmin'] = pmin if m['pmin'] is None else min(m['pmin'], pmin)
        if pmax is not None:
            m['pmax'] = pmax if m['pmax'] is None else max(m['pmax'], pmax)
        if s.get('release_date'):
            m['release'] = s.get('release_date')
        if s.get('runtime_minutes'):
            m['runtime'] = s.get('runtime_minutes')
        for src in (s.get('sources') or []):
            m['sources'].add(src)

        c = city[(cn, st)]
        c['theatres'].add(ven); c['shows'] += 1; c['movies'].add(title)

        t = th[(ven, cn)]
        t['shows'] += 1; t['movies'].add(title); t['cities'].add(cn); t['states'].add(st)
        t['company'] = s.get('company_code') or t['company']
        if pmin is not None:
            t['pmin'] = pmin if t['pmin'] is None else min(t['pmin'], pmin)
        if pmax is not None:
            t['pmax'] = pmax if t['pmax'] is None else max(t['pmax'], pmax)

        k = mc[(title, cn, st)]
        k['theatres'].add(ven); k['shows'] += 1
        if pmin is not None:
            k['pmin'] = pmin if k['pmin'] is None else min(k['pmin'], pmin)
        if pmax is not None:
            k['pmax'] = pmax if k['pmax'] is None else max(k['pmax'], pmax)

        tm[(ven, cn, title)]['shows'] += 1

        show_rows.append({
            'Film': title, 'Language': fmt.split(' • ')[0] if fmt else '',
            'Format': fmt, 'City': cn, 'State': st, 'Theatre': ven,
            'Time': s.get('time'), 'Screen': s.get('screen_name'),
            'Min Price': pmin, 'Max Price': pmax,
            'Availability': s.get('availability'),
            'BMS Code': (s.get('venue_codes') or {}).get('bookmyshow'),
            'District Code': (s.get('venue_codes') or {}).get('district'),
            'Booking URL': s.get('booking_url'),
        })

    # ---- movie rows ----
    movie_rows = []
    for title, m in mv.items():
        g, t, o = _rev_cols(*rev_film.get(_norm(title), [0, 0, 0]))
        movie_rows.append({
            'Film': title, 'Languages': ', '.join(sorted(m['langs'])),
            'Cities': len(m['cities']), 'Theatres': len(m['theatres']),
            'Shows': m['shows'], 'Min Price': m['pmin'], 'Max Price': m['pmax'],
            'Gross': g, 'Tickets': t, 'Occ %': o,
            'Release Date': m['release'], 'Runtime (min)': m['runtime'],
            'Sources': ', '.join(sorted(m['sources'])),
        })
    movie_rows.sort(key=lambda r: -r['Shows'])

    # ---- movie x city rows ----
    mc_rows = []
    for (title, cn, st), k in mc.items():
        g, t, o = _rev_cols(*rev_film_city.get((_norm(title), _norm(cn)), [0, 0, 0]))
        mc_rows.append({
            'Film': title, 'City': cn, 'State': st, 'Theatres': len(k['theatres']),
            'Shows': k['shows'], 'Min Price': k['pmin'], 'Max Price': k['pmax'],
            'Gross': g, 'Tickets': t, 'Occ %': o,
        })
    mc_rows.sort(key=lambda r: (-r['Shows'], r['Film']))

    # ---- city rows ----
    city_rows = []
    for (cn, st), c in city.items():
        city_rows.append({
            'City': cn, 'State': st, 'Theatres': len(c['theatres']),
            'Shows': c['shows'], 'Movies': len(c['movies']),
        })
    city_rows.sort(key=lambda r: -r['Shows'])

    # ---- theatre rows ----
    th_rows = []
    for (ven, cn), t in th.items():
        th_rows.append({
            'Theatre': ven, 'City': cn, 'State': ', '.join(sorted(t['states'])),
            'Company': t['company'], 'Shows': t['shows'], 'Movies': len(t['movies']),
            'Min Price': t['pmin'], 'Max Price': t['pmax'],
        })
    th_rows.sort(key=lambda r: -r['Shows'])

    # ---- theatre x movie rows ----
    tm_rows = []
    for (ven, cn, title), v in tm.items():
        tm_rows.append({'Theatre': ven, 'City': cn, 'Film': title, 'Shows': v['shows']})
    tm_rows.sort(key=lambda r: (-r['Shows'], r['Theatre']))

    # ---- write CSVs ----
    write_csv(f'seats-movie-movies-{DATEKEY}.csv', movie_rows)
    write_csv(f'seats-movie-moviecity-{DATEKEY}.csv', mc_rows)
    write_csv(f'seats-movie-city-{DATEKEY}.csv', city_rows)
    write_csv(f'seats-movie-theatres-{DATEKEY}.csv', th_rows)
    write_csv(f'seats-movie-theatremovie-{DATEKEY}.csv', tm_rows)
    write_csv(f'seats-movie-shows-{DATEKEY}.csv', show_rows)

    # ---- Excel ----
    try:
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active; ws.title = 'Summary'
        ws.append(['Metric', 'Value'])
        ws.append(['Date', D])
        ws.append(['Source', 'seats.movie (BMS + District aggregator)'])
        ws.append(['Movies', len(movie_rows)])
        ws.append(['Cities', len(city_rows)])
        ws.append(['Theatres', len(th_rows)])
        ws.append(['Shows', len(show_rows)])
        ws.append(['Revenue', 'Gross / Tickets / Occ % are joined from BookMyShow + '
                              'District booked-seat data (a theatre on both counts once per source).'])
        ws.append(['Note', 'seats.movie reports showtimes + posted prices; revenue is '
                           'joined from BMS/District booked seats.'])
        ws.append([])
        ws.append(['Top 15 films by shows'])
        ws.append(['Film', 'Cities', 'Theatres', 'Shows', 'Min Price', 'Max Price',
                   'Gross', 'Tickets', 'Occ %'])
        for r in movie_rows[:15]:
            ws.append([r['Film'], r['Cities'], r['Theatres'], r['Shows'],
                       r['Min Price'], r['Max Price'], r['Gross'], r['Tickets'], r['Occ %']])

        def sheet(name, rows, headers):
            w = wb.create_sheet(name)
            w.append(headers)
            for r in rows:
                w.append([r.get(h) for h in headers])

        sheet('Movies', movie_rows,
              ['Film', 'Languages', 'Cities', 'Theatres', 'Shows',
               'Min Price', 'Max Price', 'Gross', 'Tickets', 'Occ %',
               'Release Date', 'Runtime (min)', 'Sources'])
        sheet('MovieCity', mc_rows,
              ['Film', 'City', 'State', 'Theatres', 'Shows', 'Min Price', 'Max Price',
               'Gross', 'Tickets', 'Occ %'])
        sheet('City', city_rows, ['City', 'State', 'Theatres', 'Shows', 'Movies'])
        sheet('Theatres', th_rows,
              ['Theatre', 'City', 'State', 'Company', 'Shows', 'Movies',
               'Min Price', 'Max Price'])
        sheet('TheatreMovie', tm_rows, ['Theatre', 'City', 'Film', 'Shows'])
        sheet('Shows', show_rows,
              ['Film', 'Language', 'Format', 'City', 'State', 'Theatre', 'Time',
               'Screen', 'Min Price', 'Max Price', 'Availability',
               'BMS Code', 'District Code', 'Booking URL'])

        out = f'seats-movie-report-{DATEKEY}.xlsx'
        wb.save(out)
        print(f'Excel written: {out}')
    except ImportError:
        print('openpyxl not available - CSVs written only')

    # ---- console summary ----
    print(f"\n=== seats.movie {D} ===")
    print(f"movies {len(movie_rows)} | cities {len(city_rows)} | "
          f"theatres {len(th_rows)} | shows {len(show_rows)}")
    print('\nTop 10 films by shows:')
    for r in movie_rows[:10]:
        print(f"  {r['Film'][:34]:<34} cities {r['Cities']:>4}  theatres {r['Theatres']:>4}"
              f"  shows {r['Shows']:>5}  Rs{r['Min Price']}-{r['Max Price']}")


if __name__ == '__main__':
    main()