"""District.in aggregation: exact booked seats and collection (booked x exact
area price) by movie / theatre / state / theatre-movie / show / price tier."""
import collections, csv, json, os, sys

D = sys.argv[1] if len(sys.argv) > 1 else '2026-12-19'
DATEKEY = D.replace('-', '')
SESS = f'sessions-{D}.jsonl'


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


def write_jsonl(p, rows):
    with open(p, 'w', encoding='utf-8') as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + '\n')


def write_csv(p, rows, fields=None):
    fields = fields or (list(rows[0].keys()) if rows else ['none'])
    with open(p, 'w', newline='', encoding='utf-8-sig') as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def main():
    raw = load(SESS)
    sessions = {}
    for r in raw:
        sessions.setdefault((r.get('cinemaId'), str(r.get('sid'))), r)
    print('session rows:', len(raw), 'unique:', len(sessions))

    movies, theatres, states, tmovie = {}, {}, {}, {}
    tier_rows, show_rows = [], []
    for (cid, sid), r in sessions.items():
        film = r.get('film') or 'Unknown'
        city = r.get('city') or ''
        state = r.get('state') or ''
        venue = r.get('cinemaName') or str(cid)
        total = int(r.get('seats_total') or 0)
        booked = int(r.get('seats_booked') or 0)
        coll = float(r.get('collection') or 0)
        # unpriced check from areas
        unpriced = sum((a.get('booked') or 0) for a in (r.get('areas') or [])
                       if a.get('price') in (None, ''))
        m = movies.setdefault(film, {'film': film, 'cities': set(), 'theatres': set(),
                                     'shows': 0, 'seats': 0, 'booked': 0, 'coll': 0.0,
                                     'unpriced': 0, 'langs': set()})
        m['cities'].add((state, city)); m['theatres'].add(cid)
        m['shows'] += 1; m['seats'] += total; m['booked'] += booked
        m['coll'] += coll; m['unpriced'] += unpriced
        if r.get('lang'): m['langs'].add(r.get('lang'))
        t = theatres.setdefault(cid, {'cinemaId': cid, 'venue': venue, 'city': city,
                                      'state': state, 'address': r.get('address') or '',
                                      'shows': 0, 'movies': set(), 'seats': 0,
                                      'booked': 0, 'coll': 0.0, 'unpriced': 0})
        t['shows'] += 1; t['movies'].add(film); t['seats'] += total
        t['booked'] += booked; t['coll'] += coll; t['unpriced'] += unpriced
        s = states.setdefault(state or 'Unknown', {'state': state or 'Unknown',
                                                    'theatres': set(), 'cities': set(),
                                                    'shows': 0, 'seats': 0, 'booked': 0,
                                                    'coll': 0.0, 'unpriced': 0})
        s['theatres'].add(cid); s['cities'].add(city)
        s['shows'] += 1; s['seats'] += total; s['booked'] += booked
        s['coll'] += coll; s['unpriced'] += unpriced
        tm = tmovie.setdefault((cid, film), {'cinemaId': cid, 'venue': venue,
                                              'city': city, 'state': state, 'film': film,
                                              'shows': 0, 'seats': 0, 'booked': 0,
                                              'coll': 0.0})
        tm['shows'] += 1; tm['seats'] += total; tm['booked'] += booked; tm['coll'] += coll
        show_rows.append({
            'film': film, 'lang': r.get('lang') or '', 'format': r.get('format') or '',
            'city': city, 'state': state, 'venue': venue, 'cinemaId': cid,
            'sid': sid, 'date': r.get('showDate') or D,
            'time': r.get('showTimeText') or '', 'sType': r.get('sType'),
            'seats': total, 'seats_booked': booked,
            'occupancy_pct': round(100.0 * booked / total, 1) if total else 0,
            'collection': round(coll, 2)})
        for a in (r.get('areas') or []):
            tier_rows.append({
                'film': film, 'venue': venue, 'cinemaId': cid, 'city': city,
                'state': state, 'date': r.get('showDate') or D,
                'time': r.get('showTimeText') or '', 'sid': sid,
                'area': a.get('label'), 'areaCode': a.get('code'),
                'price': a.get('price'), 'seats': a.get('seats'),
                'available': a.get('available'), 'seats_booked': a.get('booked'),
                'collection': round((a.get('booked') or 0) * float(a.get('price') or 0), 2)})

    def occ(d):
        return round(100.0 * d['booked'] / d['seats'], 1) if d['seats'] else 0.0

    mrows = sorted([{'film': m['film'], 'languages': ','.join(sorted(m['langs'])),
                     'cities': len(m['cities']), 'theatres': len(m['theatres']),
                     'shows': m['shows'], 'seats': m['seats'],
                     'seats_booked': m['booked'], 'occupancy_pct': occ(m),
                     'collection': round(m['coll'], 2), 'unpriced_booked': m['unpriced']}
                    for m in movies.values()], key=lambda x: -x['collection'])
    trows = sorted([{'city': t['city'], 'state': t['state'], 'venue': t['venue'],
                     'cinemaId': t['cinemaId'], 'address': t['address'],
                     'shows': t['shows'], 'movies': len(t['movies']), 'seats': t['seats'],
                     'seats_booked': t['booked'], 'occupancy_pct': occ(t),
                     'collection': round(t['coll'], 2), 'unpriced_booked': t['unpriced']}
                    for t in theatres.values()], key=lambda x: -x['collection'])
    srows = sorted([{'state': s['state'], 'cities': len(s['cities']),
                     'theatres': len(s['theatres']), 'shows': s['shows'],
                     'seats': s['seats'], 'seats_booked': s['booked'],
                     'occupancy_pct': occ(s), 'collection': round(s['coll'], 2),
                     'unpriced_booked': s['unpriced']}
                    for s in states.values()], key=lambda x: -x['collection'])
    tmrows = sorted([{'city': x['city'], 'state': x['state'], 'venue': x['venue'],
                      'cinemaId': x['cinemaId'], 'film': x['film'], 'shows': x['shows'],
                      'seats': x['seats'], 'seats_booked': x['booked'],
                      'collection': round(x['coll'], 2)}
                     for x in tmovie.values()], key=lambda x: -x['collection'])
    show_rows.sort(key=lambda r: -r['collection'])
    tier_rows.sort(key=lambda r: (str(r['cinemaId']), r['time'], str(r['sid']), str(r['area'])))

    for name, rows in (('movie-stats', mrows), ('theatre-stats', trows),
                       ('state-stats', srows), ('theatre-movie-stats', tmrows),
                       ('show-stats', show_rows), ('price-tiers', tier_rows)):
        write_jsonl(f'{name}-{DATEKEY}.jsonl', rows)
        write_csv(f'{name}-{DATEKEY}.csv', rows)

    tot = {'date': D, 'theatres_with_shows': len(trows),
           'cities': len({(x['state'], x['city']) for x in trows}),
           'states': len(srows), 'shows': sum(r['shows'] for r in trows),
           'seats': sum(r['seats'] for r in trows),
           'seats_booked': sum(r['seats_booked'] for r in trows),
           'collection': round(sum(r['collection'] for r in trows), 2),
           'unpriced_booked': sum(r['unpriced_booked'] for r in trows)}
    tot['occupancy_pct'] = round(100.0 * tot['seats_booked'] / tot['seats'], 1) if tot['seats'] else 0
    write_jsonl(f'total-{DATEKEY}.jsonl', [tot])
    write_jsonl(f'total-{DATEKEY}.json', [tot])

    try:
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active; ws.title = 'Movies'
        ws.append(['Film', 'Languages', 'Cities', 'Theatres', 'Shows', 'Seats',
                   'Seats Booked', 'Occupancy %', 'Collection (Rs)',
                   'Booked seats with no price'])
        for r in mrows:
            ws.append([r['film'], r['languages'], r['cities'], r['theatres'], r['shows'],
                       r['seats'], r['seats_booked'], r['occupancy_pct'],
                       r['collection'], r['unpriced_booked']])
        ws2 = wb.create_sheet('Theatres')
        ws2.append(['City', 'State', 'Theatre', 'Cinema ID', 'Shows', 'Movies',
                    'Seats', 'Seats Booked', 'Occupancy %', 'Collection (Rs)',
                    'Booked seats with no price', 'Address'])
        for r in trows:
            ws2.append([r['city'], r['state'], r['venue'], r['cinemaId'], r['shows'],
                        r['movies'], r['seats'], r['seats_booked'], r['occupancy_pct'],
                        r['collection'], r['unpriced_booked'], r['address']])
        ws3 = wb.create_sheet('TheatreMovie')
        ws3.append(['City', 'State', 'Theatre', 'Cinema ID', 'Film', 'Shows',
                    'Seats', 'Seats Booked', 'Collection (Rs)'])
        for r in tmrows:
            ws3.append([r['city'], r['state'], r['venue'], r['cinemaId'], r['film'],
                        r['shows'], r['seats'], r['seats_booked'], r['collection']])
        ws4 = wb.create_sheet('States')
        ws4.append(['State', 'Cities', 'Theatres', 'Shows', 'Seats', 'Seats Booked',
                    'Occupancy %', 'Collection (Rs)', 'Booked seats with no price'])
        for r in srows:
            ws4.append([r['state'], r['cities'], r['theatres'], r['shows'], r['seats'],
                        r['seats_booked'], r['occupancy_pct'], r['collection'],
                        r['unpriced_booked']])
        ws5 = wb.create_sheet('Shows')
        ws5.append(['Film', 'Language', 'Format', 'City', 'State', 'Theatre',
                    'Cinema ID', 'Session', 'Date', 'Time', 'Seats', 'Seats Booked',
                    'Occupancy %', 'Collection (Rs)'])
        for r in show_rows:
            ws5.append([r['film'], r['lang'], r['format'], r['city'], r['state'],
                        r['venue'], r['cinemaId'], r['sid'], r['date'], r['time'],
                        r['seats'], r['seats_booked'], r['occupancy_pct'], r['collection']])
        ws6 = wb.create_sheet('Summary')
        for k, v in tot.items():
            ws6.append([k, v])
        ws7 = wb.create_sheet('PriceTiers')
        ws7.append(['Film', 'Theatre', 'Cinema ID', 'City', 'State', 'Date', 'Time',
                    'Session', 'Area', 'Price (Rs)', 'Seats', 'Available',
                    'Seats Booked', 'Collection (Rs)'])
        for r in tier_rows:
            ws7.append([r['film'], r['venue'], r['cinemaId'], r['city'], r['state'],
                        r['date'], r['time'], r['sid'], r['area'], r['price'],
                        r['seats'], r['available'], r['seats_booked'], r['collection']])
        out = f'district-report-{DATEKEY}.xlsx'
        try:
            wb.save(out)
        except PermissionError:
            wb.save(f'district-report-{DATEKEY}-updated.xlsx')
            out = f'district-report-{DATEKEY}-updated.xlsx'
        print('excel written:', out)
    except Exception as e:
        print('excel error:', e)

    print('TOTAL:', json.dumps(tot))
    print('movies', len(mrows), 'theatres', len(trows), 'states', len(srows))
    for r in mrows[:10]:
        print(f"{r['film'][:34]:<34}{r['shows']:>7}{r['seats_booked']:>9}{r['collection']:>14,.0f}")


if __name__ == '__main__':
    main()
