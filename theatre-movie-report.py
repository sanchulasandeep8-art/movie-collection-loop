"""Theatre-wise report WITH movie names, BookMyShow + District, de-duplicated.

Usage: python theatre-movie-report.py 2026-12-22

For each theatre and each movie: Gross, Shows, Tickets, ATP, FF/SO, Occ %.
The same physical theatre across BMS/District is merged; the same movie inside
it is merged too; the most complete record is kept per (theatre, movie).
"""
import difflib, json, os, re, sys, unicodedata
from collections import defaultdict
from openpyxl import Workbook

DATE = sys.argv[1] if len(sys.argv) > 1 else '2026-12-22'
K = DATE.replace('-', '')
OUT = f'theatre-movie-report-{K}.xlsx'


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


def ascii_low(s):
    return unicodedata.normalize('NFKD', s or '').encode('ascii', 'ignore').decode().lower()


def ncity(c):
    s = ' '.join(re.sub(r'[^a-z0-9 ]', ' ', ascii_low(c)).split())
    for a, b in [('bangalore', 'bengaluru'), ('gurgaon', 'gurugram'), ('trivandrum', 'thiruvananthapuram'),
                 ('cochin', 'kochi'), ('vizag', 'visakhapatnam'), ('pondicherry', 'puducherry'),
                 ('trichy', 'tiruchirappalli'), ('mysore', 'mysuru'), ('hubli', 'hubballi'),
                 ('belgaum', 'belagavi'), ('allahabad', 'prayagraj'), ('baroda', 'vadodara'),
                 ('calcutta', 'kolkata'), ('bombay', 'mumbai'), ('madras', 'chennai')]:
        s = s.replace(a, b)
    return s.replace(' ', '')


def ntokens(s, stop):
    return {t for t in re.findall(r'[a-z0-9]+', ascii_low(s)) if t not in stop}


VSTOP = {'the', 'theatre', 'theater', 'cinemas', 'cinema', 'multiplex', 'complex', 'ac',
         'a/c', '4k', '2k', '3d', 'dolby', 'atmos', 'laser', 'sony', 'rgb', 'dts',
         '7.1', '5.1', 'screen', 'screens', 'mall', 'audi', 'king', 's'}
FSTOP = {'the', 'a', 'an', 'movie', 'film', '3d', '2d', 'imax', 'hindi', 'english',
         'tamil', 'telugu', 'kannada', 'malayalam', 'gujarati', 'bengali', 'marathi',
         'punjabi', 'with', 'subtitles', 'subtitle', 'atmos', 'dolby', '4k', 'laser'}


def sim(a, b):
    if not a or not b:
        return 0.0
    jac = len(a & b) / len(a | b)
    ratio = difflib.SequenceMatcher(None, ' '.join(sorted(a)), ' '.join(sorted(b))).ratio()
    contain = (a <= b or b <= a) and len(a & b) / min(len(a), len(b)) >= 0.6
    return 1.0 if contain else max(jac, ratio * 0.95)


def clean_film(f):
    f = re.sub(r'\s*\([^)]*\)\s*$', '', f or '').strip()
    return f or (f or 'Unknown')


# ---------- records ----------
records = []   # {'site','venue','city','state','film','shows','tickets','gross','seats','ff','so'}

# BMS
shows = {}
for r in load(f'shows-{K}.jsonl'):
    shows.setdefault((r.get('venueCode'), str(r.get('session'))), r)
seats = {}
for p in (f'seats-{K}.jsonl',):
    for r in load(p):
        seats.setdefault((r.get('venueCode'), str(r.get('session'))), r)
bms = defaultdict(lambda: {'venue': '', 'city': '', 'state': '', 'shows': 0, 'tickets': 0,
                           'gross': 0.0, 'seats': 0, 'ff': 0, 'so': 0})
for k, s in shows.items():
    d = bms[(s['venueCode'], s['film'])]
    d['venue'] = s.get('venue') or d['venue']
    d['city'] = (s.get('city') or '').replace('-', ' ').title() or d['city']
    d['state'] = s.get('state') or d['state']
    d['shows'] += 1
    st = seats.get(k)
    if st:
        d['tickets'] += st['seats_booked']; d['gross'] += st['collection']; d['seats'] += st['seats_total']
        if st['seats_total'] and st['seats_booked'] >= st['seats_total']:
            d['so'] += 1
        elif st['seats_total'] and st['seats_booked'] / st['seats_total'] >= 0.8:
            d['ff'] += 1
for (code, film), d in bms.items():
    records.append({'site': 'BMS', 'venue': d['venue'] or code, 'city': d['city'],
                    'state': d['state'], 'film': clean_film(film), **{x: d[x] for x in
                    ('shows', 'tickets', 'gross', 'seats', 'ff', 'so')}})

# District
dist = defaultdict(lambda: {'venue': '', 'city': '', 'state': '', 'shows': 0, 'tickets': 0,
                            'gross': 0.0, 'seats': 0, 'ff': 0, 'so': 0})
for r in load(f'district/sessions-{DATE}.jsonl'):
    film = r.get('film') or 'Unknown'
    d = dist[(r.get('cinemaId'), film)]
    d['venue'] = r.get('cinemaName') or d['venue']
    d['city'] = r.get('city') or d['city']
    d['state'] = r.get('state') or d['state']
    d['shows'] += 1
    d['tickets'] += r.get('seats_booked') or 0
    d['gross'] += r.get('collection') or 0
    d['seats'] += r.get('seats_total') or 0
    t = r.get('seats_total') or 0; b = r.get('seats_booked') or 0
    if t and b >= t:
        d['so'] += 1
    elif t and b / t >= 0.8:
        d['ff'] += 1
for (cid, film), d in dist.items():
    records.append({'site': 'District', 'venue': d['venue'] or str(cid), 'city': d['city'],
                    'state': d['state'], 'film': clean_film(film), **{x: d[x] for x in
                    ('shows', 'tickets', 'gross', 'seats', 'ff', 'so')}})

# ---------- canonical city/state labels (merge split rows) ----------
CITY_CANON = {'bangalore': 'Bengaluru', 'mysore': 'Mysuru', 'trivandrum': 'Thiruvananthapuram',
              'cochin': 'Kochi', 'vizag': 'Visakhapatnam', 'pondicherry': 'Puducherry',
              'trichy': 'Tiruchirappalli', 'hubli': 'Hubballi', 'belgaum': 'Belagavi',
              'gurgaon': 'Gurugram', 'bombay': 'Mumbai', 'madras': 'Chennai',
              'calcutta': 'Kolkata', 'baroda': 'Vadodara', 'allahabad': 'Prayagraj',
              'mangalore': 'Mangaluru', 'new delhi': 'Delhi', 'delhi ncr': 'Delhi'}


def canon_city(c):
    s = re.sub(r'\s+', ' ', (c or '')).strip()
    s = re.sub(r'\s*\(.*?\)\s*', ' ', s).strip()   # 'Gurugram (Gurgaon)' -> 'Gurugram'
    return CITY_CANON.get(s.lower(), s.title() if s.islower() else s)


def canon_state(st, city):
    c = (city or '').lower()
    if c in ('noida', 'greater noida', 'ghaziabad'):
        return 'Uttar Pradesh'
    if c in ('gurugram', 'faridabad'):
        return 'Haryana'
    if c == 'delhi':
        return 'Delhi'
    if c == 'chandigarh':
        return 'Chandigarh'
    if c in ('puducherry', 'pondicherry'):
        return 'Puducherry'
    if 'jammu' in c:
        return 'Jammu and Kashmir'
    s = (st or '').strip()
    low = s.lower()
    if not s or low == 'ncr':
        return 'Delhi'
    if 'jammu' in low:
        return 'Jammu and Kashmir'
    if 'andaman' in low:
        return 'Andaman and Nicobar Islands'
    return s.title()


for r in records:
    r['city'] = canon_city(r['city'])
    r['state'] = canon_state(r['state'], r['city'])

print('records (theatre-movie):', len(records),
      '| BMS', sum(1 for r in records if r['site'] == 'BMS'),
      '| District', sum(1 for r in records if r['site'] == 'District'))

# ---------- cluster theatres (per city) ----------
parent = list(range(len(records)))


def find(i):
    while parent[i] != i:
        parent[i] = parent[parent[i]]
        i = parent[i]
    return i


def union(i, j):
    ri, rj = find(i), find(j)
    if ri != rj:
        parent[rj] = ri


vkey = [(ncity(r['city']), ntokens(r['venue'], VSTOP)) for r in records]
for i in range(len(records)):
    for j in range(i + 1, len(records)):
        if vkey[i][0] != vkey[j][0]:
            continue
        a, b = vkey[i][1], vkey[j][1]
        city_tok = vkey[i][0]
        if city_tok:
            a, b = a | {city_tok}, b | {city_tok}
        if sim(a, b) >= 0.6:
            union(i, j)
tgroups = defaultdict(list)
for i in range(len(records)):
    tgroups[find(i)].append(i)

# ---------- inside each theatre cluster: 1-to-1 movie matching ----------
rows = []
for members in tgroups.values():
    b_idx = [i for i in members if records[i]['site'] == 'BMS']
    d_idx = [i for i in members if records[i]['site'] == 'District']
    pairs = []
    for bi in b_idx:
        for di in d_idx:
            sc = sim(ntokens(records[bi]['film'], FSTOP), ntokens(records[di]['film'], FSTOP))
            if sc >= 0.55:
                pairs.append((sc, bi, di))
    pairs.sort(key=lambda x: -x[0])
    used_b, used_d, merged = set(), set(), []
    for sc, bi, di in pairs:
        if bi in used_b or di in used_d:
            continue
        used_b.add(bi); used_d.add(di); merged.append((bi, di))

    def emit(idxs):
        best = max((records[i] for i in idxs), key=lambda r: (r['tickets'], r['gross']))
        rows.append({'Theatre Name': max((records[i]['venue'] for i in idxs), key=len),
                     'City': best['city'], 'State': best['state'],
                     'Movie': best['film'],
                     'Sources': '+'.join(sorted({records[i]['site'] for i in idxs})),
                     'Gross': round(best['gross'], 2), 'Shows': best['shows'],
                     'Tickets': best['tickets'], 'Seats': best['seats'],
                     'ATP': round(best['gross'] / best['tickets'], 2) if best['tickets'] else 0,
                     'FF/SO': f"{best['ff']}/{best['so']}",
                     'Occ %': round(100.0 * best['tickets'] / best['seats'], 2) if best['seats'] else 0})

    for bi, di in merged:
        emit([bi, di])
    for i in members:
        if i not in used_b and i not in used_d:
            emit([i])
rows.sort(key=lambda r: -r['Gross'])

# ---------- city-wise clean aggregation ----------
city = defaultdict(lambda: {'gross': 0.0, 'shows': 0, 'tickets': 0, 'seats': 0, 'ff': 0, 'so': 0})
for r in rows:
    c = city[(re.sub(r'\s+', ' ', (r['City'] or '')).strip().title(), r['State'])]
    c['gross'] += r['Gross']; c['shows'] += r['Shows']; c['tickets'] += r['Tickets']
    c['seats'] += r.get('Seats') or 0
    ff, so = (r['FF/SO'].split('/') + ['0'])[:2]
    c['ff'] += int(ff or 0); c['so'] += int(so or 0)
crows = []
for (ct, st), c in city.items():
    crows.append({'City': ct, 'State': st, 'Gross': round(c['gross'], 2),
                  'Shows': c['shows'], 'Tickets': c['tickets'],
                  'ATP': round(c['gross'] / c['tickets'], 2) if c['tickets'] else 0,
                  'FF/SO': f"{c['ff']}/{c['so']}",
                  'Occ %': round(100.0 * c['tickets'] / c['seats'], 2) if c['seats'] else 0})
crows.sort(key=lambda r: -r['Gross'])
with open(f'city-clean-{K}.csv', 'w', newline='', encoding='utf-8-sig') as f:
    import csv as _csv
    w = _csv.DictWriter(f, fieldnames=['City', 'State', 'Gross', 'Shows', 'Tickets', 'ATP', 'FF/SO', 'Occ %'])
    w.writeheader(); w.writerows(crows)
print('city-clean CSV written:', len(crows), 'cities')

# ---------- movie x city clean aggregation ----------
mcity = defaultdict(lambda: {'gross': 0.0, 'shows': 0, 'tickets': 0, 'seats': 0, 'ff': 0, 'so': 0})
for r in rows:
    k = (r['Movie'], re.sub(r'\s+', ' ', (r['City'] or '')).strip(), r['State'])
    c = mcity[k]
    c['gross'] += r['Gross']; c['shows'] += r['Shows']; c['tickets'] += r['Tickets']
    c['seats'] += r.get('Seats') or 0
    ff, so = (r['FF/SO'].split('/') + ['0'])[:2]
    c['ff'] += int(ff or 0); c['so'] += int(so or 0)
mcrows = []
for (mv, ct, st), c in mcity.items():
    mcrows.append({'Movie Name': mv, 'City': ct, 'State': st,
                   'Gross': round(c['gross'], 2), 'Shows': c['shows'],
                   'Tickets': c['tickets'],
                   'ATP': round(c['gross'] / c['tickets'], 2) if c['tickets'] else 0,
                   'FF/SO': f"{c['ff']}/{c['so']}",
                   'Occ %': round(100.0 * c['tickets'] / c['seats'], 2) if c['seats'] else 0})
mcrows.sort(key=lambda r: (r['Movie Name'], -r['Gross']))
with open(f'movie-city-clean-{K}.csv', 'w', newline='', encoding='utf-8-sig') as f:
    import csv as _csv2
    w = _csv2.DictWriter(f, fieldnames=['Movie Name', 'City', 'State', 'Gross', 'Shows',
                                       'Tickets', 'ATP', 'FF/SO', 'Occ %'])
    w.writeheader(); w.writerows(mcrows)
print('movie-city-clean CSV written:', len(mcrows), 'movie-city rows')

# ---------- excel ----------
HEAD = ['Theatre Name', 'City', 'State', 'Movie', 'Sources', 'Gross', 'Shows', 'Tickets', 'ATP', 'FF/SO', 'Occ %']
wb = Workbook()
ws = wb.active; ws.title = 'Summary'
ws.append(['Metric', 'Value'])
for site in ('BMS', 'District'):
    rs = [r for r in records if r['site'] == site]
    ws.append([site, f"{len(rs)} theatre-movie rows, {sum(r['tickets'] for r in rs):,} tickets, "
                    f"Rs {sum(r['gross'] for r in rs)/1e7:.2f} Cr, {sum(r['shows'] for r in rs):,} shows"])
ws.append([])
ws.append(['Naive sum', f"{len(records)} rows, {sum(r['tickets'] for r in records):,} tickets, "
                         f"Rs {sum(r['gross'] for r in records)/1e7:.2f} Cr (double counts)"])
ws.append(['Clean combined', f"{len(rows)} theatre-movie rows, {sum(r['Tickets'] for r in rows):,} tickets, "
                             f"Rs {sum(r['Gross'] for r in rows)/1e7:.2f} Cr"])
ws.append(['NOTE', 'BMS seat maps may still be filling in (coverage partial); District is complete. '
                   'FF/SO = shows >=80% full / 100% full. ATP = Gross/Tickets.'])
for title, data in (('MovieCity', mcrows), ('City', crows), ('Combined', rows),
                    ('BMS', [{'Theatre Name': r['venue'], 'City': r['city'], 'State': r['state'],
                              'Movie': r['film'], 'Sources': r['site'], 'Gross': round(r['gross'], 2),
                              'Shows': r['shows'], 'Tickets': r['tickets'],
                              'ATP': round(r['gross'] / r['tickets'], 2) if r['tickets'] else 0,
                              'FF/SO': f"{r['ff']}/{r['so']}",
                              'Occ %': round(100.0 * r['tickets'] / r['seats'], 2) if r['seats'] else 0}
                             for r in records if r['site'] == 'BMS']),
                    ('District', [{'Theatre Name': r['venue'], 'City': r['city'], 'State': r['state'],
                                   'Movie': r['film'], 'Sources': r['site'], 'Gross': round(r['gross'], 2),
                                   'Shows': r['shows'], 'Tickets': r['tickets'],
                                   'ATP': round(r['gross'] / r['tickets'], 2) if r['tickets'] else 0,
                                   'FF/SO': f"{r['ff']}/{r['so']}",
                                   'Occ %': round(100.0 * r['tickets'] / r['seats'], 2) if r['seats'] else 0}
                                  for r in records if r['site'] == 'District'])):
    w = wb.create_sheet(title)
    w.append(HEAD)
    for r in sorted(data, key=lambda x: -x['Gross']):
        w.append([r.get(h) for h in HEAD])
try:
    wb.save(OUT)
except PermissionError:
    OUT = OUT.replace('.xlsx', '-updated.xlsx')
    wb.save(OUT)
print('written:', OUT)
print(f"clean combined: {len(rows)} theatre-movie rows | {sum(r['Tickets'] for r in rows):,} tickets | "
      f"Rs {sum(r['Gross'] for r in rows)/1e7:.2f} Cr")
for r in rows[:12]:
    print(f"{r['Theatre Name'][:38]:<38}{r['City'][:12]:<12}{r['Movie'][:24]:<24}{r['Sources']:<14}"
          f"{r['Gross']:>10,.0f}{r['Shows']:>4}{r['Tickets']:>6}{r['ATP']:>7}{r['Occ %']:>7}")
