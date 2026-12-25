# CasualGolf course data

Build golf course maps and a geographic lookup index from [OpenStreetMap](https://www.openstreetmap.org/).
The full dataset covers the 56 extracts in [regions.txt](regions.txt), including
European countries and islands, European Russian districts and Hong Kong.
The sample covers Andorra, Monaco and Berlin.

## Test locally

Install Python 3.12 and the osmium command line tools. On macOS use
`brew install osmium-tool`. On Ubuntu use `sudo apt-get install osmium-tool`.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest -bv
```

The tests run offline after installation. A synthetic course exercises PBF
filtering, hole counting, tile generation, merging and archive verification.

## Build a sample

Run these commands from the repository root. The output directory must be new.

```sh
set -e
build=$(date -u +%Y%m%dT%H%M%SZ)
for region in europe/andorra europe/monaco europe/germany/berlin; do
  slug=$(echo "$region" | tr / -)
  python build.py --regions "$region" --build "$build" --allow-empty \
    --out "shards/$build/$slug"
done
python bundle.py --smoke --build "$build" --shards "shards/$build" --out "dist/$build"
(cd "dist/$build" && shasum -a 256 -c courses.zip.sha256)
```

The downloader resolves current [Geofabrik extracts](https://download.geofabrik.de/),
checks sizes and MD5 sums, and resumes partial transfers when possible. The
`--keep-raw` option lets local reruns reuse a verified extract. A full build
transfers tens of gigabytes. Process regions separately and limit concurrency.

## GitHub Actions

Pushes to main and pull requests run the tests. Every Monday at 03:17 UTC,
the workflow starts a full build and creates an attested public release
when all regions and checks pass. The release tag is `data-<build>` and the
assets are `courses.zip` and `courses.zip.sha256`.
Select **Actions → Course data → Run workflow** on main and choose a mode.

| Mode | Output |
| --- | --- |
| `smoke` | Sample archive for three regions. This is the default. |
| `full` | Complete validated archive for all configured regions. |
| `release` | Full build and public GitHub release with a SHA-256 checksum and build attestation. |

If a runner cannot reach Geofabrik after a short retry, the workflow gives
that region up to four fresh runners. The last one keeps retrying for about two minutes. Missing files, invalid checksums and
course validation errors never trigger a runner change. Only a successful
build produces a region artifact.

For a failed region, use **Re-run failed jobs** within seven days. The same
run can reuse successful region artifacts with the original build ID. Once
artifacts expire, start a new run. Only compressed outputs are uploaded.
The release job runs only after a complete build on main. To check a release
locally, download both assets and run the following commands.

```sh
shasum -a 256 -c courses.zip.sha256
gh attestation verify courses.zip --repo konradbiko/casualgolf-course-data \
  --source-ref refs/heads/main \
  --signer-workflow konradbiko/casualgolf-course-data/.github/workflows/course-data.yml
```

## Format and checks

- `v1/meta.json` is a plain JSON manifest with a build ID, source dates, counts and coverage.
- `v1/builds/<build>/courses/<type>-<id>.json` contains golf and water features in a facility's bounding box.
- `v1/builds/<build>/tiles/<row>/<col>.json` contains course boundaries for a 0.25° cell.
  Rows start at −90° latitude and columns at −180° longitude. An empty tile records coverage.

Course and tile files contain gzip-compressed JSON in Overpass geometry format.
[checks.json](checks.json) sets minimum mapped hole counts at reference
facilities. Coverage overlaps are merged by OpenStreetMap object ID.
Packaging requires a complete inventory from one run, sources no older than
eight days, readable documents and a matching boundary in every course file.

## Data attribution

© [OpenStreetMap contributors](https://www.openstreetmap.org/copyright).
The generated database and OpenStreetMap-derived reference data are available
under the [Open Database License 1.0](https://opendatacommons.org/licenses/odbl/1-0/).
Regional extracts and coverage polygons come from [Geofabrik](https://download.geofabrik.de/).
