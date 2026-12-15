#!/usr/bin/env python3
"""Combine independently built regions, preserving overlapping lookup tiles."""
import argparse
import gzip
import json
import shutil
from pathlib import Path


# These small regions may legitimately have no OSM golf_course boundaries.
EMPTY_REGIONS = {f'europe/{name}' for name in (
    'albania', 'andorra', 'faroe-islands', 'kosovo', 'liechtenstein',
    'macedonia', 'moldova', 'monaco', 'montenegro',
)}
EMPTY_REGIONS.add('russia/kaliningrad')


def read_regions(path):
    return [line.split('#')[0].strip() for line in Path(path).read_text().splitlines()
            if line.split('#')[0].strip()]


def read_document(path):
    with gzip.open(path, 'rt') as stream:
        return json.load(stream)


def combine_element(first, second):
    preferred = max((first, second), key=lambda e: len(json.dumps(e)))
    if first.get('type') != 'relation':
        return preferred
    members = {}
    for element in (first, second):
        for member in element.get('members', []):
            key = (member['type'], member['ref'], member.get('role', ''))
            members[key] = max((members.get(key, {}), member), key=lambda m: len(json.dumps(m)))
    return {**preferred, 'members': list(members.values())}


def merge_document(source, target):
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        return
    elements = {}
    for path in (target, source):
        for element in read_document(path)['elements']:
            key = (element['type'], element['id'])
            # Keep complementary relation members from both sides of a border.
            elements[key] = combine_element(elements[key], element) if key in elements else element
    payload = json.dumps({'elements': [elements[k] for k in sorted(elements)]},
                         ensure_ascii=False, separators=(',', ':')).encode()
    if len(payload) > 12_000_000:
        raise ValueError(f'Merged document exceeds the app import limit: {target}')
    target.write_bytes(gzip.compress(payload, compresslevel=9, mtime=0))


def merge(shards, out, regions, build_id=None):
    paths = sorted(Path(shards).glob('*/v1/meta.json'))
    seen, stats, timestamps = set(), {}, []
    combined = None
    # Validate the complete artifact inventory before producing any output.
    for path in paths:
        meta = json.loads(path.read_text())
        if len(meta['regions']) != 1:
            raise ValueError(f'Expected one region in {path}')
        region = meta['regions'][0]
        if region in seen or region not in regions:
            raise ValueError(f'Duplicate or unexpected region: {region}')
        seen.add(region)
        if not meta['osmTimestamp']:
            raise ValueError(f'Missing source timestamp: {region}')
        if not meta['courseCount'] and region not in EMPTY_REGIONS:
            raise ValueError(f'No courses found in {region}')
        if combined is None:
            combined = dict(meta)
        for key in ('schema', 'build', 'cellDegrees', 'attribution'):
            if key == 'build' and build_id:
                continue
            if meta[key] != combined[key]:
                raise ValueError(f'Incompatible {key}: {region}')
        root = path.parent / 'builds' / meta['build']
        courses = sorted((root / 'courses').glob('*.json'))
        tiles = list((root / 'tiles').glob('*/*.json'))
        if len(courses) != meta['courseCount'] or len(tiles) != meta['tileCount'] or not tiles:
            raise ValueError(f'Incomplete artifact: {region}')
        sample = max(courses, key=lambda p: p.stat().st_size) if courses else None
        stats[region] = {'courseCount': len(courses), 'tileCount': len(tiles),
                         'osmTimestamp': meta['osmTimestamp'],
                         'sampleCourse': sample.stem if sample else None}
        timestamps.append(meta['osmTimestamp'])
    if seen != set(regions):
        raise ValueError(f'Missing regions: {sorted(set(regions) - seen)}')
    if combined is None:
        raise ValueError('No region artifacts')
    output = Path(out) / 'v1'
    if output.exists():
        raise ValueError(f'Output already exists: {output}; use a fresh directory')
    combined['build'] = build_id or combined['build']
    target = output / 'builds' / combined['build']
    for path in paths:
        source = path.parent / 'builds' / json.loads(path.read_text())['build']
        for file in sorted(source.rglob('*.json')):
            merge_document(file, target / file.relative_to(source))
    combined.update(regions=regions, regionStats=stats, osmTimestamp=min(timestamps),
                    courseCount=len(list((target / 'courses').glob('*.json'))),
                    tileCount=len(list((target / 'tiles').glob('*/*.json'))),
                    compressedBytes=sum(p.stat().st_size for p in target.rglob('*.json')))
    (output / 'meta.json').write_text(json.dumps(combined, indent=2) + '\n')
    print(f"Merged {len(regions)} regions: {combined['courseCount']} courses, "
          f"{combined['tileCount']} tiles, {combined['compressedBytes'] / 1_000_000:.1f} MB", flush=True)
    return combined


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--shards', required=True)
    parser.add_argument('--out', default='dist')
    parser.add_argument('--regions-file', default=Path(__file__).with_name('regions.txt'))
    parser.add_argument('--build', help='new publication ID when reusing region artifacts')
    args = parser.parse_args()
    merge(args.shards, args.out, read_regions(args.regions_file), args.build)
