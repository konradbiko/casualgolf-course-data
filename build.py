#!/usr/bin/env python3
"""Build static OpenStreetMap golf course and lookup tile files.

Each course contains golf and water features inside a facility's bounding box
in Overpass `out geom` JSON.
Tile files answer the boundary search around a point.

Layout (under --out):
  v1/meta.json
  v1/builds/<build>/tiles/<row>/<col>.json
  v1/builds/<build>/courses/<way|relation>-<id>.json
Course and tile JSON files are gzip-compressed. The manifest is plain JSON.
"""
import argparse
import gzip
import json
import math
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone

import osmium

from download import NetworkUnavailable, fetch

SCHEMA = 1
CELL_DEGREES = 0.25          # tile grid; the app computes the same cells
INDEX_DEGREES = 0.05         # internal spatial index only
MAX_IMPORT_DIAGONAL_M = 15_000  # the app refuses larger facilities
MAX_ELEMENT_POINTS = 50_000  # skip giant water relations (whole rivers)
MAX_COURSE_BYTES = 12_000_000  # the app rejects responses over 15 MB
ATTRIBUTION = "© OpenStreetMap contributors · ODbL 1.0"
FILTER = ["nwr/leisure=golf_course", "nwr/golf", "nwr/natural=water"]


def log(message):
    print(message, flush=True)


# ---------------------------------------------------------------- download

def prepare_region(region, work, keep_raw):
    raw, poly = fetch(region, work)
    filtered = os.path.join(work, region.replace("/", "-") + "-golf.osm.pbf")
    start = time.monotonic()
    info = json.loads(subprocess.check_output(["osmium", "fileinfo", "-j", raw]))
    timestamp = info["header"]["option"]["osmosis_replication_timestamp"]
    subprocess.run(["osmium", "tags-filter", raw, *FILTER, "-o", filtered, "--overwrite"], check=True)
    log(f"Filtered {region} in {time.monotonic() - start:.1f}s")
    if not keep_raw:
        raw.unlink()
    return filtered, poly, timestamp


def read_poly(path):
    """Geofabrik .poly: outer rings as [(lon, lat)]; holes ('!' sections) are ignored."""
    rings, ring, hole = [], None, False
    with open(path) as file:
        lines = [line.strip() for line in file][1:]
    for line in lines:
        if not line:
            continue
        if ring is None:
            if line == "END":
                break
            ring, hole = [], line.startswith("!")
        elif line == "END":
            if not hole:
                rings.append(ring)
            ring = None
        else:
            lon, lat = map(float, line.split()[:2])
            ring.append((lon, lat))
    return rings


# ---------------------------------------------------------------- geometry

def contains(ring, lon, lat):
    inside, j = False, len(ring) - 1
    for i in range(len(ring)):
        (xi, yi), (xj, yj) = ring[i], ring[j]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def bbox(points):
    lats = [p[0] for p in points]
    lons = [p[1] for p in points]
    return (min(lats), min(lons), max(lats), max(lons))


def union(boxes):
    boxes = [b for b in boxes if b]
    if not boxes:
        return None
    return (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))


def intersects(a, b):
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def diagonal_m(box):
    lat1, lon1, lat2, lon2 = map(math.radians, box)
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6_371_000 * math.asin(math.sqrt(h))


def cell(lat, lon, size):
    return int(math.floor((lat + 90) / size)), int(math.floor((lon + 180) / size))


def cells(box, size):
    r0, c0 = cell(box[0], box[1], size)
    r1, c1 = cell(box[2], box[3], size)
    return [(r, c) for r in range(r0, r1 + 1) for c in range(c0, c1 + 1)]


# ---------------------------------------------------------------- OSM loading

def tags_of(obj):
    return {tag.k: tag.v for tag in obj.tags}


def relevant(tags):
    return "golf" in tags or tags.get("leisure") == "golf_course" or tags.get("natural") == "water"


def point(location):
    return (round(location.lat, 7), round(location.lon, 7))


class Dataset:
    """Top-level elements in Overpass JSON shape, each with a bounding box."""

    def __init__(self, path):
        self.relations = {}
        member_ways = set()
        for rel in osmium.FileProcessor(path, osmium.osm.RELATION):
            tags = tags_of(rel)
            if not relevant(tags):
                continue
            members = [(m.type, m.ref, m.role) for m in rel.members]
            self.relations[rel.id] = (tags, members)
            member_ways.update(ref for kind, ref, _ in members if kind == "w")

        self.nodes, self.ways, self.way_tags = {}, {}, {}
        self.broken = 0
        for obj in osmium.FileProcessor(path, osmium.osm.NODE | osmium.osm.WAY).with_locations():
            if obj.is_node():
                tags = tags_of(obj)
                if "golf" in tags and obj.location.valid():
                    self.nodes[obj.id] = (tags, point(obj.location))
                continue
            tags = tags_of(obj)
            if not relevant(tags) and obj.id not in member_ways:
                continue
            try:
                coords = [point(n.location) for n in obj.nodes]
            except osmium.InvalidLocationError:
                coords = [point(n.location) for n in obj.nodes if n.location.valid()]
                self.broken += 1
            if len(coords) < 2:
                continue
            self.ways[obj.id] = coords
            if relevant(tags):
                self.way_tags[obj.id] = tags

    @staticmethod
    def geometry(coords):
        return [{"lat": lat, "lon": lon} for lat, lon in coords]

    def elements(self):
        """Yields (key, tags, bbox, points, json) for every searchable element."""
        for node_id, (tags, (lat, lon)) in self.nodes.items():
            element = {"type": "node", "id": node_id, "lat": lat, "lon": lon, "tags": tags}
            yield f"node/{node_id}", tags, (lat, lon, lat, lon), 1, element
        for way_id, tags in self.way_tags.items():
            coords = self.ways[way_id]
            element = {"type": "way", "id": way_id, "tags": tags, "geometry": self.geometry(coords)}
            yield f"way/{way_id}", tags, bbox(coords), len(coords), element
        for rel_id, (tags, members) in self.relations.items():
            # Course-membership relations only need member IDs; area relations need geometry.
            with_geometry = tags.get("golf") != "course"
            out, boxes, points = [], [], 0
            for kind, ref, role in members:
                if kind == "w":
                    member = {"type": "way", "ref": ref, "role": role}
                    coords = self.ways.get(ref)
                    if coords:
                        boxes.append(bbox(coords))
                        points += len(coords)
                        if with_geometry:
                            member["geometry"] = self.geometry(coords)
                    out.append(member)
                elif kind == "n":
                    member = {"type": "node", "ref": ref, "role": role}
                    if ref in self.nodes:
                        lat, lon = self.nodes[ref][1]
                        member.update(lat=lat, lon=lon)
                        boxes.append((lat, lon, lat, lon))
                    out.append(member)
                else:
                    out.append({"type": "relation", "ref": ref, "role": role})
            box = union(boxes)
            if box is None:
                continue
            yield f"relation/{rel_id}", tags, box, points, {"type": "relation", "id": rel_id, "tags": tags, "members": out}


# ---------------------------------------------------------------- build

def encode(element):
    return json.dumps(element, ensure_ascii=False, separators=(",", ":"))


def document(parts):
    return ('{"elements":[' + ",".join(parts) + "]}").encode()


def write(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as file:
        file.write(gzip.compress(payload, compresslevel=9, mtime=0))


def boundary_rings(element):
    """Outer rings as [(lon, lat)] for validation, mirroring the app's parser loosely."""
    if element["type"] == "way":
        return [[(p["lon"], p["lat"]) for p in element["geometry"]]]
    return [[(p["lon"], p["lat"]) for p in m.get("geometry", [])] for m in element["members"]
            if m["type"] == "way" and m.get("role") in ("outer", "")]


def build(args):
    work = os.path.abspath(args.work)
    os.makedirs(work, exist_ok=True)
    filtered, coverage, timestamps = [], [], []
    for region in args.regions:
        path, poly, timestamp = prepare_region(region, work, args.keep_raw)
        filtered.append(path)
        coverage.extend(read_poly(poly))
        if timestamp:
            timestamps.append(timestamp)

    merged = os.path.join(work, "merged-golf.osm.pbf")
    if len(filtered) == 1:
        merged = filtered[0]
    else:
        subprocess.run(["osmium", "merge", *filtered, "-o", merged, "--overwrite"], check=True)

    start = time.monotonic()
    log("Loading golf data")
    data = Dataset(merged)
    encoded, boxes, boundaries = {}, {}, []
    index, large, hole_ends = {}, [], {}
    skipped_large = 0
    for key, tags, box, points, element in data.elements():
        if points > MAX_ELEMENT_POINTS:
            skipped_large += 1
            continue
        encoded[key] = encode(element)
        boxes[key] = box
        if tags.get("leisure") == "golf_course" and element["type"] != "node":
            boundaries.append((key, element))
        if tags.get("golf") == "hole" and element["type"] == "way":
            ends = element["geometry"][0], element["geometry"][-1]
            hole_ends[key] = [(p["lon"], p["lat"]) for p in ends]
        covered = cells(box, INDEX_DEGREES)
        if len(covered) > 400:
            large.append(key)
        else:
            for c in covered:
                index.setdefault(c, []).append(key)
    log(f"{len(boundaries)} course boundaries, {len(encoded)} elements, {skipped_large} oversized skipped, {data.broken} ways with missing nodes")

    build_id = args.build or datetime.now(timezone.utc).strftime("%Y%m%dT%H%MZ")
    root = os.path.join(os.path.abspath(args.out), "v1")
    build_dir = os.path.join(root, "builds", build_id)
    if os.path.exists(build_dir):
        shutil.rmtree(build_dir)

    tiles, course_files, too_large, biggest = {}, 0, 0, 0
    routes = {}
    for key, element in boundaries:
        box = boxes[key]
        for c in cells(box, CELL_DEGREES):
            tiles.setdefault(c, []).append(key)
        if diagonal_m(box) >= MAX_IMPORT_DIAGONAL_M:
            too_large += 1
            continue
        candidates = set(large)
        for c in cells(box, INDEX_DEGREES):
            candidates.update(index.get(c, ()))
        members = sorted(k for k in candidates if intersects(boxes[k], box))
        payload = document([encoded[k] for k in members])
        if len(payload) > MAX_COURSE_BYTES:
            log(f"WARNING {key} is {len(payload)} bytes; skipped")
            too_large += 1
            continue
        biggest = max(biggest, len(payload))
        kind, osm_id = key.split("/")
        write(os.path.join(build_dir, "courses", f"{kind}-{osm_id}.json"), payload)
        course_files += 1
        rings = boundary_rings(element)
        # Same rule as the app: a route belongs here if an endpoint is inside the boundary.
        routes[key] = sum(1 for k in members if k in hole_ends
                          and any(contains(r, lon, lat) for r in rings for lon, lat in hole_ends[k]))

    # Every covered cell gets a file, so a missing tile means "outside coverage".
    for ring in coverage:
        lons, lats = [p[0] for p in ring], [p[1] for p in ring]
        for r, c in cells((min(lats), min(lons), max(lats), max(lons)), CELL_DEGREES):
            south, west = r * CELL_DEGREES - 90, c * CELL_DEGREES - 180
            probes = [(west + dx * CELL_DEGREES, south + dy * CELL_DEGREES) for dx in (0, 0.5, 1) for dy in (0, 0.5, 1)]
            if any(contains(ring, lon, lat) for lon, lat in probes):
                tiles.setdefault((r, c), [])
    for (r, c), keys in tiles.items():
        write(os.path.join(build_dir, "tiles", str(r), f"{c}.json"), document([encoded[k] for k in sorted(set(keys))]))

    meta = {
        "schema": SCHEMA,
        "build": build_id,
        "cellDegrees": CELL_DEGREES,
        "attribution": ATTRIBUTION,
        "osmTimestamp": min(timestamps) if timestamps else None,
        "regions": args.regions,
        "courseCount": course_files,
        "tileCount": len(tiles),
    }
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, "meta.json"), "w") as file:
        json.dump(meta, file, indent=1)
    log(f"Build {build_id}: {course_files} course files (largest {biggest // 1024} KB raw), "
        f"{too_large} too large to import, {len(tiles)} tiles")
    log(f"Processed courses and tiles in {time.monotonic() - start:.1f}s")
    return meta, routes


def check(meta, routes, regions, path, allow_empty=False):
    """Known facilities must keep their mapped holes; guards against a bad extract or filter."""
    failures = []
    with open(path) as file:
        checks = json.load(file)
    for item in checks:
        if not any((item["region"] == region or item["region"].startswith(region + "/")) for region in regions):
            continue
        found = routes.get(item["id"])
        if found is None or found < item["minHoleRoutes"]:
            failures.append(f"{item['name']} ({item['id']}): {found} hole routes, expected ≥ {item['minHoleRoutes']}")
        else:
            log(f"Check passed: {item['name']} has {found} hole routes")
    if meta["courseCount"] == 0 and not allow_empty:
        failures.append("No course files were produced")
    return failures


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--regions", nargs="+", required=True, help="Geofabrik region paths, e.g. europe/germany")
    parser.add_argument("--checks", default=os.path.join(here, "checks.json"))
    parser.add_argument("--work", default="work", help="download and scratch directory")
    parser.add_argument("--out", default="dist")
    parser.add_argument("--build", help="build ID (default: UTC timestamp)")
    parser.add_argument("--keep-raw", action="store_true", help="keep full extracts for local re-runs")
    parser.add_argument("--allow-empty", action="store_true", help="allow a covered region with no mapped golf facilities")
    args = parser.parse_args()
    if args.build and (not args.build[0].isalnum() or not args.build.replace("-", "").replace("_", "").isalnum()):
        parser.error("Use a build ID consisting of letters, digits, hyphens and underscores")
    for region in args.regions:
        if not all(part.replace("-", "").isalnum() for part in region.split("/")):
            parser.error("Invalid region path")
    try:
        meta, routes = build(args)
    except NetworkUnavailable as error:
        log(f"Source unreachable: {error}")
        sys.exit(os.EX_TEMPFAIL)  # 75 on Linux, reserved here for fresh-runner retries
    failures = check(meta, routes, args.regions, args.checks, args.allow_empty)
    if failures:
        log("Build checks failed:\n  " + "\n  ".join(failures))
        sys.exit(1)


if __name__ == "__main__":
    main()
