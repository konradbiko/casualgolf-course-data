"""Resumable, checksum-verified Geofabrik extracts. Only complete files reach osmium."""
import errno
import hashlib
import http.client
import os
import re
import shutil
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = "https://download.geofabrik.de"
HEADERS = {"User-Agent": "CasualGolf-data-build/2.0 (+https://github.com/konradbiko/casualgolf-course-data)"}


class NetworkUnavailable(OSError):
    """This runner cannot reach the source. A fresh runner may have connectivity."""


def retry(operation):
    for delay in (5, 15, 30, 60, None):
        try:
            return operation()
        except (OSError, http.client.HTTPException) as error:
            if isinstance(error, urllib.error.HTTPError) and error.code < 500 and error.code not in (408, 429):
                raise
            reason = getattr(error, "reason", error)
            if getattr(reason, "errno", None) in (errno.ENETUNREACH, errno.EHOSTUNREACH):
                # One short retry covers a local routing hiccup. Avoid spending
                # nearly two more minutes on a runner with no route to the host,
                # unless no fresh runner is left to take over.
                if delay is None or (delay != 5 and os.environ.get("FINAL_ATTEMPT") != "true"):
                    raise NetworkUnavailable(str(error)) from error
            if delay is None:
                raise
            print(f"{error}, retrying in {delay}s", flush=True)
            time.sleep(delay)


def request(url, method="GET", **headers):
    req = urllib.request.Request(url, headers={**HEADERS, **headers}, method=method)
    return urllib.request.urlopen(req, timeout=90)


def small_file(url):
    def read():
        with request(url) as response:
            data = response.read()
            if not data:
                raise OSError("Empty response")
            return data
    return retry(read)


def md5(path):
    # Geofabrik supplies MD5 for detecting transfer errors.
    digest = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def transfer(url, target, size, checksum):
    # A new upstream version must never inherit bytes from a previous one.
    partial = target.with_suffix(f".{checksum}.part")
    if target.exists() and target.stat().st_size == size and md5(target) == checksum:
        return

    def attempt():
        offset = partial.stat().st_size if partial.exists() else 0
        if offset > size:
            partial.unlink()
            offset = 0
        if offset < size:
            headers = {"Range": f"bytes={offset}-"} if offset else {}
            print(f"Downloading {url} from byte {offset} of {size}", flush=True)
            with request(url, **headers) as response:
                if response.status == 206:
                    if response.headers.get("Content-Range") != f"bytes {offset}-{size - 1}/{size}":
                        partial.unlink(missing_ok=True)
                        raise OSError("Unexpected Content-Range")
                    mode = "ab"
                elif response.status == 200:
                    mode = "wb"  # Server ignored Range and sent the entire file.
                else:
                    raise OSError(f"Unexpected download status {response.status}")
                with partial.open(mode) as stream:
                    shutil.copyfileobj(response, stream, 1024 * 1024)
        if partial.stat().st_size != size:
            raise OSError("Incomplete extract")
        if md5(partial) != checksum:
            partial.unlink()
            raise OSError("Extract checksum mismatch")
        partial.replace(target)

    retry(attempt)


def fetch(region, work):
    def resolve():
        with request(f"{BASE}/{region}-latest.osm.pbf", method="HEAD") as response:
            return response.geturl(), int(response.headers["Content-Length"])
    start = time.monotonic()
    url, size = retry(resolve)
    # Usually a dated URL, occasionally a mirror's latest file.
    checksum = small_file(url + ".md5").decode().split()[0].lower()
    if not re.fullmatch("[0-9a-f]{32}", checksum) or size <= 0:
        raise ValueError(f"Invalid source metadata for {region}")
    slug = region.replace("/", "-")
    raw = Path(work) / f"{slug}.osm.pbf"
    poly = Path(work) / f"{slug}.poly"
    polygon = small_file(f"{BASE}/{region}.poly")
    if not polygon.strip().endswith(b"END"):
        raise ValueError(f"Incomplete polygon for {region}")
    poly.write_bytes(polygon)
    transfer(url, raw, size, checksum)
    print(f"Verified {size:,} bytes in {time.monotonic() - start:.1f}s", flush=True)
    return raw, poly
