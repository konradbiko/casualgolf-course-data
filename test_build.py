"""Offline regression test through osmium, course generation, merge and packaging."""
import gzip
import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

import build
from bundle import package
from merge import EMPTY_REGIONS, read_regions


class BuildTests(unittest.TestCase):
    def test_inventory_has_checks_or_explicit_empty_coverage(self):
        regions = read_regions("regions.txt")
        checks = json.loads(Path("checks.json").read_text())
        checked = set()
        for item in checks:
            matching = [r for r in regions if item["region"] == r or item["region"].startswith(r + "/")]
            self.assertEqual(len(matching), 1, item["region"])
            checked.update(matching)
        self.assertEqual(checked | EMPTY_REGIONS, set(regions))

    def test_synthetic_course(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            raw = root / "example.osm.pbf"
            subprocess.run(["osmium", "cat", "tests/course.osm", "-o", raw,
                            f"--output-header=osmosis_replication_timestamp={stamp}"], check=True)
            args = SimpleNamespace(work=root, out=root / "shards/example", regions=["example"],
                                   keep_raw=False, build="trial")
            with patch("build.fetch", return_value=(raw, Path("tests/course.poly"))):
                meta, routes = build.build(args)
            self.assertFalse(raw.exists())
            self.assertEqual(meta["osmTimestamp"], stamp)
            self.assertEqual(routes, {"way/7": 1})
            checks = root / "checks.json"
            checks.write_text(json.dumps([{"name": "Example", "region": "example",
                                           "id": "way/7", "minHoleRoutes": 1}]))
            self.assertFalse(build.check(meta, routes, args.regions, checks))
            self.assertTrue(build.check(meta, {}, args.regions, checks))
            archive = package(root / "shards", root / "out", args.regions, args.build)
            with ZipFile(archive) as z:
                doc = json.loads(gzip.decompress(z.read("v1/builds/trial/courses/way-7.json")))
                self.assertEqual([e["id"] for e in doc["elements"]], [7, 8])
                self.assertEqual(json.loads(z.read("v1/meta.json"))["courseCount"], 1)
