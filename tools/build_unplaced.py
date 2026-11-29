"""Give a map position to FSA-rated places that the FSA publishes without one.

Councils often send the FSA a place's details but no position. The FSA's search by distance
leaves those places out, so the app would never show them near you. This script places them:

  1. on OpenStreetMap, when the place is tagged with its FSA id or has the same name close to
     its postcode (the same matching as build_positions.py), else
  2. at the centre of its postcode (from another rated place at that postcode, else postcodes.io).

and writes small static files the app merges into its results:

    unplaced/index.json         version, build date, stats, districts {"NN4": [lat, lon, radius_km]}
    unplaced/<DISTRICT>.json    {"<FHRSID>": [lat, lon, how, name, type id, type, rating, date,
                                              address 1-4, postcode, council, scheme, new rating pending]}
                                how: "o" = OpenStreetMap, "p" = postcode centre (approximate)

Two ways to run it (from the project root):
    python tools/build_positions.py --unplaced-out unplaced    # monthly: OpenStreetMap + postcodes
    python tools/build_unplaced.py --refresh                   # weekly: fresh ratings; known places keep
                                                               # their position, new ones go to postcodes
"""
import argparse
import datetime as dt
import json
import math
import shutil
import sys
import time
import urllib.request
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from build_positions import (USER_AGENT, district, get_fsa_places, house_number, in_uk,  # noqa: E402
                             metres, report, similar, tokens, write_json)

POSTCODES_API = 'https://api.postcodes.io/postcodes'
MIN_PLACES = 300_000          # a full UK download has over 450,000 places
UNPLACED_SHARE = (0.05, 0.45)  # expected share of places with no FSA position
MIN_LOCATED = 0.85            # at least this share of them should get a position
MAX_NAME_METRES = 600         # a postcode centre can be a few hundred metres from the shop (business parks)
MAX_ID_METRES = 2000          # sanity limit for OpenStreetMap objects tagged with the place's FSA id


# ---------- OpenStreetMap matching ----------
# Looser than build_positions.locate: we start from the postcode centre, not the shop, and
# OpenStreetMap objects tagged with an FSA id that no longer exists (an old record) can match by name.

def cell(lat, lon):
    return (math.floor(lat / 0.006), math.floor(lon / 0.01))     # roughly 670 m x 680 m


def osm_index(osm_rows, current_ids):
    by_id, grid = {}, defaultdict(lambda: defaultdict(list))
    for r in osm_rows:
        ids = [x.strip() for x in str(r['fid']).replace(',', ';').split(';') if x.strip().isdigit()]
        for one in ids:
            by_id[one] = r
        if r['name'] and not any(x in current_ids for x in ids):
            r['tok'] = tokens(r['name'])
            for k in set(r['tok']) | {''.join(r['tok'])}:
                grid[cell(r['lat'], r['lon'])][k].append(r)
    return by_id, grid


def match_osm(p, lat, lon, index):
    by_id, grid = index
    tagged = by_id.get(str(p['FHRSID']))
    if tagged and metres(lat, lon, tagged['lat'], tagged['lon']) <= MAX_ID_METRES:
        return tagged
    tp = tokens(p.get('BusinessName') or '')
    if not tp:
        return None
    ci, cj = cell(lat, lon)
    seen, cands = set(), []
    for di in (-1, 0, 1):
        for dj in (-1, 0, 1):
            bucket = grid.get((ci + di, cj + dj))
            for k in (set(tp) | {''.join(tp)}) if bucket else ():
                for r in bucket.get(k, ()):
                    if id(r) not in seen and similar(tp, r['tok']):
                        seen.add(id(r))
                        d = metres(lat, lon, r['lat'], r['lon'])
                        if d <= MAX_NAME_METRES:
                            cands.append((d, r))
    fsa_no = house_number(p.get('AddressLine1')) or house_number(p.get('AddressLine2'))
    cands = [(d, r) for d, r in cands if not (fsa_no and r['hn'] and house_number(r['hn']) != fsa_no)]
    same_no = [r for d, r in cands if fsa_no and house_number(r['hn']) == fsa_no]
    if len(same_no) == 1:
        return same_no[0]
    if len(cands) == 1:
        return cands[0][1]
    return None   # none, or two same-named places nearby (another branch): use the postcode instead


def fsa_position(p):
    g = p.get('Geocode') or {}
    try:
        lat, lon = float(g.get('Latitude')), float(g.get('Longitude'))
    except (TypeError, ValueError):
        return None
    return (lat, lon) if in_uk(lat, lon) else None


def norm_postcode(pc):
    return ''.join((pc or '').upper().split())


def postcode_centres(places, wanted, cache_file):
    """{postcode: (lat, lon)} for the wanted postcodes (compact form, e.g. 'NN47PW')."""
    found = {}
    # Rated places with a position usually sit on their postcode's centre: use those first.
    groups = defaultdict(list)
    for p in places:
        pos = fsa_position(p)
        pc = norm_postcode(p.get('PostCode'))
        if pos and pc in wanted:
            groups[pc].append(pos)
    for pc, pts in groups.items():
        found[pc] = (sum(a for a, _ in pts) / len(pts), sum(b for _, b in pts) / len(pts))

    cache = {}
    if cache_file and cache_file.exists():
        cache = json.loads(cache_file.read_text(encoding='utf-8'))
    ask = sorted(pc for pc in wanted if pc not in found and pc not in cache)
    print(f'Postcode centres: {len(found):,} from FSA places, {len(ask):,} to look up on postcodes.io')
    for i in range(0, len(ask), 100):
        batch = ask[i:i + 100]
        body = json.dumps({'postcodes': batch}).encode()
        req = urllib.request.Request(POSTCODES_API, data=body, headers={
            'User-Agent': USER_AGENT, 'Content-Type': 'application/json'})
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=60) as res:
                    results = json.loads(res.read())['result']
                break
            except OSError:
                if attempt == 2:
                    raise
                time.sleep(5)
        for r in results:
            hit = r.get('result')
            cache[norm_postcode(r['query'])] = [hit['latitude'], hit['longitude']] if hit and hit.get('latitude') is not None else None
        time.sleep(0.2)
        print(f'  {min(i + 100, len(ask)):,}/{len(ask):,}', end='\r')
    if ask:
        print()
    if cache_file:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        write_json(cache_file, cache, compact=True)
    for pc in wanted:
        if pc not in found and cache.get(pc):
            found[pc] = tuple(cache[pc])
    return found


def read_previous(out):
    """{FHRSID: (lat, lon, how)} from the published files, and the previous stats."""
    ix_path = out / 'index.json'
    if not ix_path.exists():
        return {}, None
    ix = json.loads(ix_path.read_text(encoding='utf-8'))
    prev = {}
    for d in ix.get('districts', {}):
        f = out / f'{d}.json'
        if f.exists():
            for fid, row in json.loads(f.read_text(encoding='utf-8')).items():
                prev[fid] = (row[0], row[1], row[2])
    return prev, ix.get('stats')


def record(p, lat, lon, how):
    s = lambda k: (p.get(k) or '').strip() if isinstance(p.get(k), str) else (p.get(k) or '')
    return [round(lat, 5), round(lon, 5), how, s('BusinessName'), p.get('BusinessTypeID') or 0, s('BusinessType'),
            str(p.get('RatingValue') or ''), str(p.get('RatingDate') or '')[:10],
            s('AddressLine1'), s('AddressLine2'), s('AddressLine3'), s('AddressLine4'), s('PostCode'),
            s('LocalAuthorityName'), s('SchemeType') or 'FHRS', 1 if p.get('NewRatingPending') in (True, 'true', 'True') else 0]


def build(places, out, osm_rows=None, cache_dir=Path('tools/.cache'), full_build=True, force=False):
    """Write out/ for the places with no FSA position. Returns 0 on success, 1 if checks failed."""
    out = Path(out)
    previous, prev_stats = read_previous(out)
    unplaced = [p for p in places if not fsa_position(p) and district(p.get('PostCode'))]
    stats = {'places': len(places), 'unplaced': len(unplaced), 'osm': 0, 'kept': 0, 'postcode': 0, 'none': 0}

    index = osm_index(osm_rows, {str(p['FHRSID']) for p in places}) if osm_rows is not None else None
    need_centre = set()
    for p in unplaced:
        if index is not None or str(p['FHRSID']) not in previous:
            need_centre.add(norm_postcode(p.get('PostCode')))
    centres = postcode_centres(places, need_centre, cache_dir / 'postcode_centres.json' if cache_dir else None)

    files = defaultdict(dict)
    for p in unplaced:
        fid = str(p['FHRSID'])
        pos = None
        centre = centres.get(norm_postcode(p.get('PostCode')))
        if index is not None:
            r = match_osm(p, centre[0], centre[1], index) if centre else None
            if r and in_uk(r['lat'], r['lon']):
                pos, stats['osm'] = (r['lat'], r['lon'], 'o'), stats['osm'] + 1
        elif fid in previous:
            pos, stats['kept'] = previous[fid], stats['kept'] + 1
        if not pos and centre and in_uk(*centre):
            pos, stats['postcode'] = (centre[0], centre[1], 'p'), stats['postcode'] + 1
        if not pos:
            stats['none'] += 1
            continue
        files[district(p.get('PostCode'))][fid] = record(p, *pos)

    located = stats['unplaced'] - stats['none']
    summary = (f'{stats["places"]:,} places | {stats["unplaced"]:,} without an FSA position | placed {located:,} '
               f'({stats["osm"]:,} OpenStreetMap, {stats["kept"]:,} kept, {stats["postcode"]:,} postcode centre) | '
               f'{stats["none"]:,} not placed | {len(files):,} districts')
    print(summary)

    problems = []
    if full_build:
        share = stats['unplaced'] / max(1, stats['places'])
        if stats['places'] < MIN_PLACES:
            problems.append(f'Only {stats["places"]:,} FSA places were read (expected over {MIN_PLACES:,}).')
        if not UNPLACED_SHARE[0] <= share <= UNPLACED_SHARE[1]:
            problems.append(f'{share:.0%} of places have no FSA position, outside the expected '
                            f'{UNPLACED_SHARE[0]:.0%}-{UNPLACED_SHARE[1]:.0%}.')
    if located < MIN_LOCATED * max(1, stats['unplaced']):
        problems.append(f'Only {located:,} of {stats["unplaced"]:,} places got a position.')
    if prev_stats and prev_stats.get('placed'):
        before = prev_stats['placed']
        if located < 0.8 * before or located > 1.25 * before:
            problems.append(f'Placed places changed from {before:,} to {located:,} (more than expected).')
    if problems and not force:
        report_title(summary, problems)
        print('Not publishing: the existing files are left unchanged.')
        return 1

    tmp = out.with_name(out.name + '.tmp')
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    districts = {}   # district -> [centre lat, centre lon, radius km]
    for d, entries in sorted(files.items()):
        write_json(tmp / f'{d}.json', entries, compact=True)
        lat = sum(r[0] for r in entries.values()) / len(entries)
        lon = sum(r[1] for r in entries.values()) / len(entries)
        radius = max(metres(lat, lon, r[0], r[1]) for r in entries.values()) / 1000
        districts[d] = [round(lat, 4), round(lon, 4), round(radius + 0.05, 2)]
    write_json(tmp / 'index.json', {
        'version': dt.datetime.now(dt.timezone.utc).strftime('%Y%m%d%H%M'),
        'built': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
        'licence': 'Ratings: Food Standards Agency, Open Government Licence. '
                   'Positions © OpenStreetMap contributors (ODbL 1.0) and postcodes.io (OGL; contains OS and Royal Mail data).',
        'stats': {**stats, 'placed': located},
        'districts': districts,
    })
    count = sum(len(json.loads((tmp / f'{d}.json').read_text(encoding='utf-8'))) for d in districts)
    if count != located:
        report_title(summary, [f'Read back {count:,} places from the files, expected {located:,}.'])
        shutil.rmtree(tmp)
        return 1
    if out.exists():
        shutil.rmtree(out)
    tmp.rename(out)
    report_title(summary, [])
    print(f'Wrote {len(districts):,} district files to {out}/')
    return 0


def report_title(summary, problems):
    report(summary, problems, title='Places without an FSA position')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--out', default='unplaced', help='output folder')
    ap.add_argument('--cache', default='tools/.cache', help='download cache folder')
    ap.add_argument('--region', action='append', help='FSA region name to include (for testing)')
    ap.add_argument('--refresh', action='store_true', help='no OpenStreetMap: keep known positions, place new ones by postcode')
    ap.add_argument('--osm', help='Geofabrik .osm.pbf URL or path, to match on OpenStreetMap (slow for the whole UK)')
    ap.add_argument('--force', action='store_true', help='publish even if the sanity checks fail')
    args = ap.parse_args()
    if not args.refresh and not args.osm:
        ap.error('use --refresh, or --osm to match on OpenStreetMap')
    cache = Path(args.cache)
    cache.mkdir(parents=True, exist_ok=True)
    places = get_fsa_places(cache, set(args.region or []))
    osm_rows = None
    if args.osm:
        from build_positions import get_osm_file, read_osm
        osm_rows = read_osm(get_osm_file(args.osm, cache))
    return build(places, args.out, osm_rows, cache, full_build=not args.region, force=args.force)


if __name__ == '__main__':
    sys.exit(main())
