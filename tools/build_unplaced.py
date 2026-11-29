"""Give a map position to FSA-rated places that the FSA publishes without one.

Councils often send the FSA a place's details but no position. The FSA's search by distance
leaves those places out, so the app would never show them near you. This script places them:

  1. on OpenStreetMap, when the place is tagged with its FSA id or has the same name close to
     its postcode, else
  2. on the OpenStreetMap building with its house number and street ("134 East End Road"), else
  3. on Overture Maps, when a place there has the same name at the same postcode or close to it, else
  4. at the centre of its postcode (from another rated place at that postcode, else postcodes.io).

A name match is only used when it points to one place: two same-named places nearby (say two
branches of a chain) could be either, so the place goes on its postcode instead.

and writes small static files the app merges into its results:

    unplaced/index.json         version, build date, stats, districts {"NN4": [lat, lon, radius_km]}
    unplaced/<DISTRICT>.json    {"<FHRSID>": [lat, lon, how, name, type id, type, rating, date,
                                              address 1-4, postcode, council, scheme, new rating pending]}
                                how: "o" = OpenStreetMap, "a" = OpenStreetMap address, "v" = Overture Maps,
                                     "p" = postcode centre (approximate)

Two ways to run it (from the project root):
    python tools/build_positions.py --unplaced-out unplaced    # monthly: OpenStreetMap, Overture, postcodes
    python tools/build_unplaced.py --refresh                   # weekly: fresh ratings; known places keep
                                                               # their position, new ones go to postcodes
"""
import argparse
import datetime as dt
import json
import math
import re
import shutil
import sys
import time
import unicodedata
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
SAME_PLACE_METRES = 60        # candidates this close together are one place mapped twice (shop and building)
MAX_SAME_POSTCODE_METRES = 2000   # an Overture place with the same postcode can't be further than this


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


def pick(p, cands):
    """The one place the candidates point to, as (row, 'one'), or (None, 'none' / 'many')."""
    fsa_no = house_number(p.get('AddressLine1')) or house_number(p.get('AddressLine2'))
    # A different house number means a different shop (e.g. another branch).
    cands = sorted(((d, r) for d, r in cands if not (fsa_no and r.get('hn') and house_number(r['hn']) != fsa_no)),
                   key=lambda c: c[0])
    if not cands:
        return None, 'none'
    same_no = [r for d, r in cands if fsa_no and house_number(r.get('hn')) == fsa_no]
    if len(same_no) == 1:
        return same_no[0], 'one'
    first = cands[0][1]
    if all(metres(first['lat'], first['lon'], r['lat'], r['lon']) <= SAME_PLACE_METRES for _, r in cands):
        return first, 'one'
    return None, 'many'


def near_named(tp, lat, lon, grid):
    """(distance, row) for rows in the grid with a similar name within MAX_NAME_METRES."""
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
    return cands


def match_osm(p, lat, lon, index):
    by_id, grid = index
    tagged = by_id.get(str(p['FHRSID']))
    if tagged and metres(lat, lon, tagged['lat'], tagged['lon']) <= MAX_ID_METRES:
        return tagged, 'one'
    tp = tokens(p.get('BusinessName') or '')
    return pick(p, near_named(tp, lat, lon, grid)) if tp else (None, 'none')


# ---------- Address matching (OpenStreetMap house numbers) ----------
# OpenStreetMap often has a building's house number and street even where the shop itself isn't
# mapped. "134 East End Road" at a postcode can then be matched to that building.

STREET_WORDS = {'rd': 'road', 'st': 'street', 'ave': 'avenue', 'av': 'avenue', 'ln': 'lane', 'dr': 'drive',
                'cres': 'crescent', 'pl': 'place', 'sq': 'square', 'gdns': 'gardens', 'ct': 'court', 'ter': 'terrace',
                'terr': 'terrace', 'pde': 'parade', 'hwy': 'highway', 'gr': 'grove', 'cl': 'close', 'bvd': 'boulevard'}
ADDRESS = re.compile(r'^\s*(\d+)\s*([a-z])?(?:\s*[-/&]\s*\d+[a-z]?)?\s*,?\s+([a-z][a-z .\'-]+)$', re.I)


def street_key(s):
    words = re.sub(r"[^a-z ]+", ' ', unicodedata.normalize('NFKD', s or '').encode('ascii', 'ignore').decode().lower()).split()
    return ' '.join(STREET_WORDS.get(w, w) for w in words if w != 'the')


def fsa_address(p):
    """(house number, letter, street key) from the FSA address lines, e.g. ('134', 'b', 'east end road')."""
    for k in ('AddressLine1', 'AddressLine2', 'AddressLine3'):
        m = ADDRESS.match(p.get(k) or '')
        if m and len(m.group(3)) >= 4:
            return m.group(1), (m.group(2) or '').lower(), street_key(m.group(3))
    return None


def read_osm_addresses(path, wanted_cells):
    """{(street key, house number): [rows]} for OpenStreetMap objects with a house number near the wanted places."""
    import osmium
    found, n = defaultdict(list), 0
    fp = osmium.FileProcessor(str(path)).with_locations().with_filter(osmium.filter.KeyFilter('addr:housenumber'))
    for obj in fp:
        t = obj.tags
        street = t.get('addr:street') or t.get('addr:place')
        m = re.match(r'\s*(\d+)\s*([a-z])?', t.get('addr:housenumber', ''), re.I)
        if not street or not m:
            continue
        if obj.is_node():
            lat, lon = obj.location.lat, obj.location.lon
        elif obj.is_way():
            pts = [x.location for x in obj.nodes if x.location.valid()]
            if not pts:
                continue
            lat, lon = sum(x.lat for x in pts) / len(pts), sum(x.lon for x in pts) / len(pts)
        else:
            continue
        if cell(lat, lon) not in wanted_cells:
            continue
        found[(street_key(street), m.group(1))].append(
            {'lat': lat, 'lon': lon, 'letter': (m.group(2) or '').lower(), 'pc': norm_postcode(t.get('addr:postcode'))})
        n += 1
    print(f'OpenStreetMap addresses: {n:,} house numbers near places without an FSA position')
    return found


def match_address(p, lat, lon, index):
    a = fsa_address(p)
    if not a:
        return None, 'none'
    number, letter, street = a
    pc = norm_postcode(p.get('PostCode'))
    cands = [r for r in index.get((street, number), ())
             if (r['pc'] == pc or metres(lat, lon, r['lat'], r['lon']) <= MAX_NAME_METRES)]
    if letter:   # 134B: the B building if there is one, else the 134 building
        exact = [r for r in cands if r['letter'] == letter]
        cands = exact or [r for r in cands if not r['letter']]
    return pick({}, [(metres(lat, lon, r['lat'], r['lon']), r) for r in cands])


# ---------- Overture Maps matching ----------

def get_overture_places(cache, release, wanted_postcodes, wanted_cells):
    """Named UK places from Overture (any kind: shops, cafés, care homes...), kept only where they could match."""
    import duckdb   # only needed here
    from build_cuisine import latest_overture_release
    release = release or latest_overture_release()
    dest = cache / f'overture_places_{release}.parquet'
    if dest.exists():
        print(f'Using cached {dest.name}')
    else:
        for old in cache.glob('overture_places_*.parquet'):
            old.unlink()
        print(f'Extracting UK places from Overture release {release} …')
        con = duckdb.connect()
        con.execute("INSTALL httpfs; LOAD httpfs; SET s3_region='us-west-2';")
        src = f's3://overturemaps-us-west-2/release/{release}/theme=places/type=place/*.parquet'
        tmp = dest.with_suffix('.tmp')
        con.execute(f"""
            COPY (
              SELECT names."primary" AS name, addresses[1].postcode AS postcode,
                     (bbox.ymin + bbox.ymax) / 2 AS lat, (bbox.xmin + bbox.xmax) / 2 AS lon
              FROM read_parquet('{src}')
              WHERE bbox.xmin BETWEEN -8.7 AND 2.1 AND bbox.ymin BETWEEN 49.8 AND 61.0
                AND (addresses[1].country = 'GB' OR addresses[1].country IS NULL)
                AND names."primary" IS NOT NULL
                AND (operating_status IS NULL OR operating_status = 'open')
            ) TO '{tmp.as_posix()}' (FORMAT parquet, COMPRESSION zstd)""")
        tmp.rename(dest)
    by_pc, grid, kept = defaultdict(list), defaultdict(lambda: defaultdict(list)), 0
    cur = duckdb.connect().execute(f"SELECT name, postcode, lat, lon FROM '{dest.as_posix()}'")
    while rows := cur.fetchmany(200_000):
        for name, pc, lat, lon in rows:
            pc = norm_postcode(pc)
            c = cell(lat, lon)
            if pc not in wanted_postcodes and c not in wanted_cells:
                continue
            tok = tokens(name)
            if not tok:
                continue
            r = {'lat': lat, 'lon': lon, 'tok': tok, 'hn': ''}
            kept += 1
            if pc in wanted_postcodes:
                by_pc[pc].append(r)
            if c in wanted_cells:
                for k in set(tok) | {''.join(tok)}:
                    grid[c][k].append(r)
    print(f'Overture Maps {release}: {kept:,} named places near places without an FSA position')
    return release, (by_pc, grid)


def match_overture(p, lat, lon, index):
    by_pc, grid = index
    tp = tokens(p.get('BusinessName') or '')
    if not tp:
        return None, 'none'
    same_pc = [(metres(lat, lon, r['lat'], r['lon']), r) for r in by_pc.get(norm_postcode(p.get('PostCode')), ())
               if similar(tp, r['tok'])]
    same_pc = [(d, r) for d, r in same_pc if d <= MAX_SAME_POSTCODE_METRES]
    if same_pc:
        return pick(p, same_pc)
    return pick(p, near_named(tp, lat, lon, grid))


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


def build(places, out, osm_rows=None, cache_dir=Path('tools/.cache'), full_build=True, force=False,
          overture=True, overture_release=None, osm_path=None):
    """Write out/ for the places with no FSA position. Returns 0 on success, 1 if checks failed.
    With osm_rows: match on OpenStreetMap (and Overture, unless overture=False). Without: keep the
    published positions and put new places on their postcode."""
    out = Path(out)
    previous, prev_stats = read_previous(out)
    unplaced = [p for p in places if not fsa_position(p) and district(p.get('PostCode'))]
    stats = {'places': len(places), 'unplaced': len(unplaced), 'osm': 0, 'address': 0, 'overture': 0, 'kept': 0, 'postcode': 0,
             'none': 0, 'postcode_many': 0, 'postcode_no_match': 0}

    index = osm_index(osm_rows, {str(p['FHRSID']) for p in places}) if osm_rows is not None else None
    need_centre = set()
    for p in unplaced:
        if index is not None or str(p['FHRSID']) not in previous:
            need_centre.add(norm_postcode(p.get('PostCode')))
    centres = postcode_centres(places, need_centre, cache_dir / 'postcode_centres.json' if cache_dir else None)

    ov_index, release, addr_index = None, None, None
    wanted_cells = {(ci + di, cj + dj) for la, lo in centres.values() for ci, cj in [cell(la, lo)]
                    for di in (-1, 0, 1) for dj in (-1, 0, 1)}
    if index is not None and osm_path:
        addr_index = read_osm_addresses(osm_path, wanted_cells)
    if index is not None and overture:
        try:
            release, ov_index = get_overture_places(cache_dir, overture_release, set(centres), wanted_cells)
        except Exception as e:   # Overture is a bonus: carry on with OpenStreetMap and postcodes
            print(f'Overture Maps not used: {e}')

    files = defaultdict(dict)
    for p in unplaced:
        fid = str(p['FHRSID'])
        pos = None
        centre = centres.get(norm_postcode(p.get('PostCode')))
        if index is not None and centre:
            r, why = match_osm(p, centre[0], centre[1], index)
            if r and in_uk(r['lat'], r['lon']):
                pos, stats['osm'] = (r['lat'], r['lon'], 'o'), stats['osm'] + 1
            if not pos and addr_index is not None:
                r, why_a = match_address(p, centre[0], centre[1], addr_index)
                if r and in_uk(r['lat'], r['lon']):
                    pos, stats['address'] = (r['lat'], r['lon'], 'a'), stats['address'] + 1
                why = 'many' if 'many' in (why, why_a) else why
            if not pos and ov_index is not None:
                r, why2 = match_overture(p, centre[0], centre[1], ov_index)
                if r and in_uk(r['lat'], r['lon']):
                    pos, stats['overture'] = (r['lat'], r['lon'], 'v'), stats['overture'] + 1
                why = 'many' if 'many' in (why, why2) else why
            if not pos:
                stats['postcode_many' if why == 'many' else 'postcode_no_match'] += 1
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
               f'({stats["osm"]:,} OpenStreetMap, {stats["address"]:,} by address, {stats["overture"]:,} Overture, {stats["kept"]:,} kept, '
               f'{stats["postcode"]:,} postcode centre) | {stats["none"]:,} not placed | {len(files):,} districts')
    if index is not None:
        summary += (f' | on the postcode because of two or more same-named places nearby: {stats["postcode_many"]:,}, '
                    f'no match found: {stats["postcode_no_match"]:,}')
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
                   'Positions © OpenStreetMap contributors (ODbL 1.0), Overture Maps (CDLA Permissive 2.0 and Apache 2.0) '
                   'and postcodes.io (OGL; contains OS and Royal Mail data).',
        'overture_release': release,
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
    ap.add_argument('--no-overture', action='store_true', help="with --osm: don't also match on Overture Maps")
    ap.add_argument('--no-addresses', action='store_true', help="with --osm: don't also match by house number and street")
    ap.add_argument('--overture-release', help='Overture release, e.g. 2026-09-23.1 (default: the latest)')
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
        osm_path = get_osm_file(args.osm, cache)
        osm_rows = read_osm(osm_path)
    return build(places, args.out, osm_rows, cache, full_build=not args.region, force=args.force,
                 overture=not args.no_overture, overture_release=args.overture_release,
                 osm_path=osm_path if args.osm and not args.no_addresses else None)


if __name__ == '__main__':
    sys.exit(main())
