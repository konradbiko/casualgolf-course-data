"""Plan the region matrix and package a complete, verified run."""
import argparse
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zipfile import ZipFile

from merge import merge, read_document, read_regions

SMOKE = ["europe/andorra", "europe/monaco", "europe/germany/berlin"]
REGIONS = Path(__file__).with_name("regions.txt")


def matrix(regions):
    jobs = [{"region": region, "slug": region.replace("/", "-")} for region in regions]
    if not jobs or len({job["slug"] for job in jobs}) != len(jobs):
        raise ValueError("Missing or duplicate region slug")
    return {"include": jobs}


def check_time(stamp, now):
    source = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if not now - timedelta(days=8) <= source <= now + timedelta(hours=1):
        raise ValueError(f"Stale or future source timestamp {stamp}")


def package(shards, out, regions, build):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", build):
        raise ValueError("Invalid build ID")
    now = datetime.now(timezone.utc)
    for path in shards.glob("*/v1/meta.json"):
        part = json.loads(path.read_text())
        if part["build"] != build:
            raise ValueError(f"Wrong build in {path}")
        check_time(part["osmTimestamp"], now)
    meta = merge(shards, out, regions)
    if meta["schema"] != 1 or meta["cellDegrees"] != 0.25 or not meta["courseCount"]:
        raise ValueError("Unexpected grid, schema or empty course inventory")
    root = out / "v1" / "builds" / build
    files = sorted(root.rglob("*.json"))
    if len(files) != meta["courseCount"] + meta["tileCount"]:
        raise ValueError("Unexpected files in dataset")
    if len(files) + 1 > 100_000 or meta["compressedBytes"] > 1_000_000_000:
        raise ValueError("Dataset exceeds the 100,000-file or 1 GB limit")
    archive = out / "courses.zip"
    pending = out / "courses.zip.part"
    with ZipFile(pending, "w") as bundle:
        bundle.write(out / "v1/meta.json", "v1/meta.json")
        for path in files:
            elements = read_document(path)["elements"]
            if not isinstance(elements, list):
                raise ValueError(f"Invalid elements in {path}")
            if path.parent.name == "courses" and not any(
                f"{e['type']}-{e['id']}" == path.stem and e.get("tags", {}).get("leisure") == "golf_course"
                for e in elements
            ):
                raise ValueError(f"Missing course boundary in {path}")
            bundle.write(path, path.relative_to(out))
    pending.replace(archive)
    digest = hashlib.sha256()
    with archive.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    archive.with_suffix(".zip.sha256").write_text(f"{digest.hexdigest()}  {archive.name}\n")
    print(f"Verified {len(files)} documents. Oldest source {meta['osmTimestamp']}")
    return archive


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke", action="store_true", help="use three sample regions")
    parser.add_argument("--shards", type=Path, default=Path("shards"))
    parser.add_argument("--out", type=Path, default=Path("dist"))
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--matrix", action="store_true")
    action.add_argument("--build")
    args = parser.parse_args()
    regions = SMOKE if args.smoke else read_regions(REGIONS)
    if args.matrix:
        print(json.dumps(matrix(regions)))
    else:
        package(args.shards, args.out, regions, args.build)
