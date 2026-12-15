import gzip
import json
import tempfile
import unittest
from pathlib import Path

from merge import combine_element, merge, read_document


def shard(directory, region, boundary_id, shared=False, empty=False):
    root = directory / 'shards' / region.replace('/', '-') / 'v1'
    build = root / 'builds' / 'test'
    element = {'type': 'way', 'id': boundary_id, 'tags': {'leisure': 'golf_course'},
               'geometry': [{'lat': 50, 'lon': 7}]}
    docs = {'tiles/560/748.json': {'elements': [] if empty else [element]}}
    if not empty:
        docs[f'courses/way-{boundary_id}.json'] = {'elements': [element]}
    if shared:
        docs['courses/way-9.json'] = {'elements': [element]}
    for name, value in docs.items():
        path = build / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(gzip.compress(json.dumps(value).encode()))
    meta = {'schema': 1, 'build': 'test', 'cellDegrees': .25, 'attribution': 'OSM',
            'regions': [region], 'osmTimestamp': '2026-09-26T00:00:00Z',
            'courseCount': int(not empty) + int(shared), 'tileCount': 1}
    (root / 'meta.json').write_text(json.dumps(meta))
    return root


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.regions = ['europe/germany', 'europe/france']

    def shard(self, *args, **kwargs):
        return shard(self.root, *args, **kwargs)

    def combine(self, regions=None):
        return merge(self.root / 'shards', self.root / 'out', regions or self.regions)

    def test_border_tiles_and_course_files_preserve_both_regions(self):
        self.shard(self.regions[0], 1, shared=True)
        self.shard(self.regions[1], 2, shared=True)
        meta = self.combine()
        self.assertEqual(meta['courseCount'], 3)
        self.assertEqual(meta['tileCount'], 1)
        for name in ('tiles/560/748.json', 'courses/way-9.json'):
            doc = read_document(self.root / 'out/v1/builds/test' / name)
            self.assertEqual({e['id'] for e in doc['elements']}, {1, 2})
        self.assertGreater(meta['compressedBytes'], 0)

    def test_duplicate_elements_are_not_duplicated(self):
        self.shard(self.regions[0], 1)
        self.shard(self.regions[1], 1)
        self.assertEqual(self.combine()['courseCount'], 1)
        doc = read_document(self.root / 'out/v1/builds/test/courses/way-1.json')
        self.assertEqual(len(doc['elements']), 1)

    def test_complementary_border_relation_members_are_preserved(self):
        a = {'type': 'relation', 'id': 1, 'members': [
            {'type': 'way', 'ref': 10, 'role': 'outer'},
            {'type': 'way', 'ref': 11, 'role': 'inner'}]}
        b = {'type': 'relation', 'id': 1, 'members': [
            {'type': 'way', 'ref': 10, 'role': 'outer', 'geometry': [{'lat': 1, 'lon': 2}]},
            {'type': 'way', 'ref': 12, 'role': 'inner'}]}
        result = combine_element(a, b)
        self.assertEqual({m['ref'] for m in result['members']}, {10, 11, 12})
        self.assertEqual(result['members'][0]['geometry'], [{'lat': 1, 'lon': 2}])

    def test_missing_region_blocks_publish(self):
        self.shard(self.regions[0], 1)
        with self.assertRaisesRegex(ValueError, 'Missing regions'):
            self.combine()
        self.assertFalse((self.root / 'out').exists())

    def test_incomplete_artifact_is_rejected(self):
        root = self.shard(self.regions[0], 1)
        self.shard(self.regions[1], 2)
        (root / 'builds/test/courses/way-1.json').unlink()
        with self.assertRaisesRegex(ValueError, 'Incomplete artifact'):
            self.combine()

    def test_zero_course_country_is_rejected(self):
        self.shard(self.regions[0], 1, empty=True)
        self.shard(self.regions[1], 2)
        with self.assertRaisesRegex(ValueError, 'No courses'):
            self.combine()

    def test_explicit_empty_microstate_retains_lookup_coverage(self):
        self.shard('europe/monaco', 1, empty=True)
        meta = self.combine(['europe/monaco'])
        self.assertEqual(meta['courseCount'], 0)
        self.assertEqual(meta['tileCount'], 1)

    def test_verified_empty_russian_region_retains_coverage(self):
        self.shard('russia/kaliningrad', 1, empty=True)
        self.assertEqual(self.combine(['russia/kaliningrad'])['tileCount'], 1)

    def test_reused_artifacts_get_a_new_immutable_publication_id(self):
        self.shard(self.regions[0], 1)
        self.shard(self.regions[1], 2)
        meta = merge(self.root / 'shards', self.root / 'out', self.regions, 'retry')
        self.assertEqual(meta['build'], 'retry')
        self.assertTrue((self.root / 'out/v1/builds/retry/courses/way-1.json').exists())
        self.assertTrue((self.root / 'shards/europe-germany/v1/builds/test/courses/way-1.json').exists())

    def test_new_region_can_join_reused_artifacts_with_new_publication_id(self):
        root = self.shard(self.regions[0], 1)
        self.shard(self.regions[1], 2)
        meta = json.loads((root / 'meta.json').read_text())
        meta['build'] = 'new-region'
        meta['osmTimestamp'] = '2026-09-27T00:00:00Z'
        (root / 'meta.json').write_text(json.dumps(meta))
        (root / 'builds/test').rename(root / 'builds/new-region')
        with self.assertRaisesRegex(ValueError, 'Incompatible build'):
            self.combine()
        combined = merge(self.root / 'shards', self.root / 'out', self.regions, 'combined')
        self.assertEqual(combined['courseCount'], 2)
        self.assertEqual(combined['osmTimestamp'], '2026-09-26T00:00:00Z')
        self.assertEqual(combined['regionStats'][self.regions[0]]['osmTimestamp'], '2026-09-27T00:00:00Z')
        self.assertTrue((self.root / 'out/v1/builds/combined/courses/way-1.json').exists())
        self.assertTrue((self.root / 'out/v1/builds/combined/courses/way-2.json').exists())

    def test_mismatched_grid_is_rejected_even_with_new_publication_id(self):
        root = self.shard(self.regions[0], 1)
        self.shard(self.regions[1], 2)
        meta = json.loads((root / 'meta.json').read_text())
        meta['cellDegrees'] = .5
        (root / 'meta.json').write_text(json.dumps(meta))
        with self.assertRaisesRegex(ValueError, 'Incompatible'):
            merge(self.root / 'shards', self.root / 'out', self.regions, 'combined')

if __name__ == '__main__':
    unittest.main()
