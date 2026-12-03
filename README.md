# Before You Eat

A hobby PWA that shows UK food hygiene ratings for the places nearest to you: 0 to 5 in England, Wales and
Northern Ireland, Pass / Improvement required in Scotland.
Plain HTML, CSS and JavaScript. No build step, no backend.

The same site is also the Android app (a Trusted Web Activity on Google Play) and the iPhone app (a native
wrapper around the live site, with iOS location, a home-screen widget and App Store tips), so changes here reach
both apps without a new app build. The apps add a few small differences, detected in `app.js` (`inIOSApp`,
`inAndroidApp`): no "Add to home screen" tips, and no Ko-fi link in either app, because Google Play and the
App Store don't allow outside payment links. The Android app takes tips through Google Play Billing instead
(`setUpPlayTips` in `app.js`, shown only when Play Billing is available), and the iPhone app turns the Ko-fi
button into App Store tips itself.

## Scotland is different

England, Wales and Northern Ireland use the **Food Hygiene Rating Scheme** (FHRS): 0 to 5, with three sub-scores.
Scotland uses Food Standards Scotland's **Food Hygiene Information Scheme** (FHIS): **Pass** or **Improvement required**,
plus Awaiting inspection / Exempt, and no sub-scores. Both come from the same FSA API (`SchemeType` is `FHRS` or `FHIS`;
Scottish `RatingValue`s contain spaces, e.g. `Improvement Required`).

The app shows each place in its own scheme, so lists and maps near the border mix the two:

- FHRS: number tiles in greens / amber / reds, number pins on the map
- FHIS: word tiles in their own colours (blue Pass, brown Improve) and ✓ / ! pins, because the two scales aren't comparable
- Scottish detail pages explain the scheme and have no sub-score section
- The quick rating filter on results ("3 and up", "4 and 5") lets Pass through and hides Improvement required

## Files

- `index.html`: page structure (list, detail, saved places, settings)
- `styles.css`: styles, light and dark themes, rating tile colours
- `app.js`: everything else (location, FSA API, search, navigation, saved places, sharing, settings)
- `sw.js`: service worker for offline use. Bump `VERSION` when you deploy.
- `manifest.webmanifest`, `icons/`: home-screen install
- `icons/share-card.png` (made from `tools/share-card.html` with headless Chrome at 1200×630): the link preview image
  (Open Graph tags in `index.html` and `privacy.html`). It never shows a rating number, so a shared place rated 4
  doesn't appear next to a "5".
- `positions/`: exact map positions per postcode district (generated, see below)
- `tools/build_positions.py`: builds `positions/`
- `unplaced/`, `tools/build_unplaced.py`: places the FSA publishes without a position, placed by us (see below)
- `.github/workflows/positions.yml`: monthly GitHub Action that rebuilds `positions/`, `unplaced/` and `cuisine/`
- `history/`, `tools/record_history.py`, `.github/workflows/history.yml`: weekly rating history and `unplaced/` refresh
  (see below)
- `cuisine/`, `tools/build_cuisine.py`: cuisine of food places from OpenStreetMap, Overture Maps and business names
  (see below)
- `vendor/leaflet/`: map library

## Run locally

```bash
python -m http.server 8411 --directory .
```

Then open http://localhost:8411. Location only works on `localhost` or `https://`.

## Deploy (free)

**GitHub Pages** (public repository): Settings → Pages → Source "Deploy from a branch" → branch `main`, folder `/ (root)`.
The site appears at `https://<username>.github.io/<repo>/` a minute or two after each push.

**Cloudflare Pages** (works with private repositories too): Workers & Pages → Create → Pages → Connect to Git →
pick the repository. Framework preset "None", build command empty, output directory `/`.
The site appears at `https://<project>.pages.dev` and redeploys on every push, including the monthly data commits.

Bump `VERSION` in `sw.js` when you change app files, so installed copies refresh promptly.

## Monthly data refresh

`.github/workflows/positions.yml` runs on the 2nd of each month at 03:00 UTC (and on demand from the Actions tab →
Refresh map positions → Run workflow). It rebuilds `positions/` and `unplaced/`, then `cuisine/`, and commits only
if a district file changed. A full run takes about 15 minutes.
For it to push, the repository needs Settings → Actions → General → Workflow permissions → "Read and write permissions".
With GitHub Pages, check the site redeploys after the bot's commit; Cloudflare Pages always does.

## Exact map positions (`positions/`)

The FSA often gives a business only its postcode's centre point. `tools/build_positions.py` matches FSA places
to OpenStreetMap (by FSA id tag, or by name close by with a house-number check) and writes one small file per
postcode district, e.g. `positions/SW1A.json`. The app loads these on the map; places without a match stay at the
postcode point and get spread apart when zoomed in.

```bash
pip install -r tools/requirements.txt
python tools/build_positions.py
```

That builds the whole UK (downloads about 2 GB from Geofabrik plus the FSA's bulk files,
cached in `tools/.cache`). For a quicker regional build:

```bash
python tools/build_positions.py --region London --osm https://download.geofabrik.de/europe/united-kingdom/england/greater-london-latest.osm.pbf
```

Re-run every month or so and redeploy. Each build has a new version in `positions/index.json`; the app checks it
on every online launch, so phones pick up new data automatically. The position files are derived from
OpenStreetMap and are shared under the Open Database Licence, like the map data.

## Checks and failure emails

Every data job checks its result before publishing and leaves the published files unchanged if something looks wrong:

| Job | Stops if |
|---|---|
| Map positions | a download fails; under 300,000 FSA places; exact-position rate outside 35-60%; positions outside the UK; places, exact positions or district files drop more than 10% or jump more than 20% since the last build; files don't read back |
| Cuisines | a download fails; under 200,000 Overture food places or 300,000 FSA places; restaurant coverage outside 35-80%; places with a cuisine drop more than 10% or jump more than 20%; files don't read back |
| Places without a position | under 300,000 FSA places; share without a position outside 5-45%; under 85% of them placed; placed places drop more than 20% or jump more than 25%; files don't read back |
| Rating history | under 300,000 places; more than 30% of ratings changed or more than 20% of places new in one run; FSA places drop more than 10% or jump more than 20% since the last run |

A stopped job makes the run fail. If the cuisine step fails, the new positions are still committed and the run is
marked failed at the end. GitHub emails failed runs to the account owner (github.com/settings/notifications →
Actions → Email, "Only notify for failed workflows"); there is no mail code in the repository. Each run's summary
page shows the numbers and any failed check. Scheduled workflows pause after 60 days without repository activity;
the weekly history commits keep the repository active.

## Cuisines (`cuisine/`)

`tools/build_cuisine.py` runs after `build_positions.py` and records what kind of food each place serves, taking the
first of three sources: the OpenStreetMap cuisine tag of the matched place; the category of an Overture Maps place
with a similar name at the same postcode or within 150 m (latest release, UK food and drink places only, read with
DuckDB); or clear words and chains in the business name ("Pizza", "Tandoori", "Greggs"). Files are per postcode
district, e.g. `cuisine/SW1A.json` = `{"<FHRSID>": ["italian;pizza", "osm"]}`, where the second value is the source
(`osm`, `overture` or `name`). `cuisine/index.json` has the coverage per business type and source. The build refuses
to publish if the Overture download looks incomplete or coverage drops or jumps sharply.

Higher-rated places nearby appears on places rated 0-2 (Improvement required in Scotland). It suggests up to five
places of the same FSA business type rated 3 or more (Pass in Scotland), within about 500 m, widening to about 1.6 km
if needed. When the place's cuisine is known it opens on that cuisine ("Indian or similar"), with "Any cuisine" one
tap away. `CUISINE_GROUPS` in `app.js` treats similar values as one cuisine (cafe and coffee_shop, pizza and pizzeria) and leaves out values that
don't describe the food. `CUISINE_FAMILIES` links similar cuisines (dessert, bakery and café; the fast-food
family; East Asian; and so on): when no higher-rated place with the same cuisine is nearby, similar ones are shown
instead, and the app says so. Places without a known cuisine just get the any-cuisine list. Suggestions are chosen only
by hygiene rating, distance and cuisine; they are not recommendations, and the app says so on screen and in Settings.

Councils file some cafés, coffee shops and bakeries as "Other catering premises", the same type as church halls,
clubs and home caterers, which the nearby list leaves out by default. When `cuisine/` has such a place as a food place
from OpenStreetMap or Overture (not a guess from its name), the app shows it with "Restaurants, cafés and canteens"
(`markServesFood` and `typeShown` in `app.js`).

Cuisine data © OpenStreetMap contributors (Open Database Licence) and Overture Maps: data from Meta and Microsoft
under CDLA Permissive 2.0, and Copyright 2024 Foursquare Labs, Inc., under the Apache License 2.0.

## Places without a position (`unplaced/`)

Councils often send the FSA a place's details without its position (in West Northamptonshire almost half of all
places, in Liverpool about one in seven). The FSA's search by distance leaves those places out, so "near you" and
postcode searches never showed them. `tools/build_unplaced.py` places them: on OpenStreetMap when the place is
tagged with its FSA id or has the same name within 600 m of its postcode's centre, else on the OpenStreetMap
building with the same house number and street near the postcode ("134B East End Road" matches 134B, else 134),
else on Overture Maps when a
place there has the same name at the same postcode or within 600 m, else at the postcode's centre (from another
rated place at the same postcode, else postcodes.io). A name match is only used when it points to one place
(candidates within 60 m of each other count as one); two same-named places nearby, such as two branches, could be
either, so the place goes on its postcode. The run's summary counts how many went on their postcode because of
that and how many because nothing matched. Places with no postcode at all (mostly home businesses whose address
is kept private) are left out, as on the FSA's own site. Files are per postcode district, e.g.
`unplaced/NN4.json` = `{"<FHRSID>": [lat, lon, how, name, type id, type, rating, date, address 1-4, postcode,
council, scheme, new rating pending]}` with how `"o"` (OpenStreetMap), `"a"` (OpenStreetMap address), `"v"`
(Overture Maps) or `"p"` (postcode centre);
`unplaced/index.json` lists each district's centre and radius so the app loads only the files near a search.

The monthly positions run rebuilds it with OpenStreetMap (`build_positions.py --unplaced-out unplaced`); the weekly
history run refreshes the ratings (`build_unplaced.py --refresh`): known places keep their position, new ones go on
their postcode. The app merges these places into searches near a point by distance, and on a full postcode search
also asks the FSA for everything at that postcode, so a place too new for the files still shows. Opening such a
place loads its latest record from the FSA. Places only placed by postcode say so on their page.

Every place's page has a "Pin in the wrong place? Tell us" link under the address: a `mailto:` to
swisstophapps@gmail.com with the place's name, address, FSA number, shown position and where that position came
from filled in. Fix reported positions on OpenStreetMap (ideally adding the `fhrs:id` tag), and the next monthly
build picks them up.

## Rating history (`history/`)

The FSA only publishes each place's current rating. `tools/record_history.py` keeps a history: it saves every place's
rating and inspection date, and adds an entry whenever either changes. Files are per postcode district, e.g.
`history/SW1A.json` = `{"<FHRSID>": [["1", "2025-03-12"], ["5", "2026-08-03"]]}` (oldest first).
Recording started on 18 October 2026; the first entry for each place is its rating on that day.
`.github/workflows/history.yml` runs it every Monday and commits only when something changed. It refuses to save
if the download looks incomplete or an implausible number of ratings changed at once.

## Rating filter and sort

Above the results, **Rating** (Any rating, 3 and up, 4 and 5) and **Sort** (Nearest, Highest rating, A to Z) change
only what's shown from the places already loaded, so they never ask the API again; the map follows the filter. Both are
remembered. The filter is never on by default, and the line under it always says how many places it hides, with a
**Show all** button. Place pages also say when the inspection was over 2 years ago, and link to the FSA's
"Report a food problem" page (now on GOV.UK).

## Saved places and sharing

A place's page has **Save** and **Share** buttons. Saved places are listed under **Saved** in the header. They are kept
in the phone's storage only (`sotd:savedPlaces`, at most 100), each with its full record as last checked, so the list
and the places' pages work without signal. Opening the list online checks each place again (at most once an hour,
three requests at a time); a changed rating is noted for 30 days, and a place the FSA no longer lists is marked.
Any fresh record of a saved place from other results updates it too.
**Share** uses the phone's share sheet (Web Share API) with the rating, inspection date and a `#/place/<FHRSID>` link;
without one it copies the text and link. Both are plain web features, so the website and the Android app get them alike.

## Settings

- `TIP_URL` at the top of `app.js`: the Ko-fi link behind "Buy me a coffee". The button stays hidden if this is empty.

## Data sources

- Food Standards Agency, Food Hygiene Rating Scheme API (`api.ratings.food.gov.uk`, header `x-api-version: 2`), under the Open Government Licence v3.0.
  The API rate-limits bursts of requests from one IP address. The app sends one request per screen of results.
- postcodes.io for postcode search, with the FSA as a fallback, and for the centres of postcodes in `unplaced/`
  (Open Government Licence; contains OS data and Royal Mail data, © Crown copyright and database right).
- Exact positions, positions for places without one, and cuisines: OpenStreetMap (ODbL) and Overture Maps places
  (CDLA Permissive 2.0 and Apache 2.0),
  built monthly into static files, see above.
- Map: Leaflet 1.9.4, bundled in `vendor/leaflet` (BSD-2 licence; checksums match the official release).
  The map images come from OpenStreetMap's free tile servers, which have a
  [fair-use policy](https://operations.osmfoundation.org/policies/tiles/). If the app gets busy, switch the
  tile URL in `ensureMap()` in `app.js` to a free-tier provider such as MapTiler or Stadia.
