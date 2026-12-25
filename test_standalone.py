import errno
import gzip
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from hashlib import md5, sha256
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from zipfile import ZipFile

import bundle
import download
from merge import read_regions
import test_pipeline


class Response(io.BytesIO):
    def __init__(self, data, status=200, span=None):
        super().__init__(data)
        self.status = status
        self.headers = {"Content-Range": span}


class DownloadTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "test.pbf"
        self.data = b"123456"
        self.checksum = md5(self.data, usedforsecurity=False).hexdigest()

    def run_download(self, *responses):
        with patch.object(download, "request", side_effect=responses) as get, patch("download.time.sleep"):
            download.transfer("url", self.path, len(self.data), self.checksum)
        self.assertEqual(self.path.read_bytes(), self.data)
        return get.call_args_list

    @patch("download.time.sleep")
    def test_unreachable_runner_requests_fresh_attempt(self, sleep):
        for code in (errno.ENETUNREACH, errno.EHOSTUNREACH):
            with self.subTest(code=code):
                request = Mock(side_effect=URLError(OSError(code, "unreachable")))
                with self.assertRaises(download.NetworkUnavailable):
                    download.retry(request)
                self.assertEqual(request.call_count, 2)

    @patch("download.time.sleep")
    def test_temporary_network_outage_can_recover_locally(self, sleep):
        request = Mock(side_effect=[URLError(OSError(errno.ENETUNREACH, "no route")), "ok"])
        self.assertEqual(download.retry(request), "ok")
        sleep.assert_called_once_with(5)

    @patch.dict("os.environ", {"FINAL_ATTEMPT": "true"})
    @patch("download.time.sleep")
    def test_final_runner_uses_every_retry(self, sleep):
        request = Mock(side_effect=URLError(OSError(errno.ENETUNREACH, "no route")))
        with self.assertRaises(download.NetworkUnavailable):
            download.retry(request)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [5, 15, 30, 60])

    def test_missing_extract_is_not_a_runner_failure(self):
        request = Mock(side_effect=HTTPError("url", 404, "not found", {}, None))
        with self.assertRaises(HTTPError):
            download.retry(request)
        request.assert_called_once()

    def test_disconnect_resumes_at_verified_offset(self):
        calls = self.run_download(Response(b"123"), Response(b"456", 206, "bytes 3-5/6"))
        self.assertEqual(calls[1].kwargs, {"Range": "bytes=3-"})

    def test_ignored_range_replaces_partial(self):
        self.run_download(Response(b"123"), Response(self.data))

    def test_bad_range_restarts_without_corrupting_data(self):
        calls = self.run_download(Response(b"123"), Response(b"456", 206, "bytes 2-4/6"), Response(self.data))
        self.assertFalse(calls[-1].kwargs)

    def test_bad_checksum_retries_from_zero(self):
        calls = self.run_download(Response(b"123450"), Response(self.data))
        self.assertFalse(calls[-1].kwargs)

    def test_permanent_failure_never_commits_partial_file(self):
        with self.assertRaisesRegex(OSError, "checksum"):
            self.run_download(*[Response(b"xxxxxx") for _ in range(5)])
        self.assertFalse(self.path.exists())

    def test_reuse_verified_download_only(self):
        self.path.write_bytes(b"abcdef")
        self.run_download(Response(self.data))
        self.assertEqual(self.run_download(), [])


class BundleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.region = "europe/germany"
        self.path = test_pipeline.shard(self.root, self.region, 1)
        self.meta = self.path / "meta.json"
        self.update(osmTimestamp=datetime.now(timezone.utc).isoformat())

    def update(self, **items):
        meta = json.loads(self.meta.read_text())
        self.meta.write_text(json.dumps({**meta, **items}))

    def package(self):
        return bundle.package(self.root / "shards", self.root / "out", [self.region], "test")

    def test_complete_archive_and_digest(self):
        archive = self.package()
        with ZipFile(archive) as z:
            self.assertIsNone(z.testzip())
            self.assertEqual(set(z.namelist()), {"v1/meta.json", "v1/builds/test/courses/way-1.json",
                                                 "v1/builds/test/tiles/560/748.json"})
        self.assertEqual(archive.with_suffix(".zip.sha256").read_text().split()[0],
                         sha256(archive.read_bytes()).hexdigest())

    def test_mixed_runs_rejected(self):
        self.update(build="other")
        with self.assertRaisesRegex(ValueError, "Wrong build"):
            self.package()

    def test_old_extract_rejected(self):
        self.update(osmTimestamp="2000-01-01T00:00:00Z")
        with self.assertRaisesRegex(ValueError, "Stale"):
            self.package()

    def test_missing_course_boundary_rejected(self):
        (self.path / "builds/test/courses/way-1.json").write_bytes(gzip.compress(b'{"elements":[]}'))
        with self.assertRaisesRegex(ValueError, "Missing course boundary"):
            self.package()
        self.assertFalse((self.root / "out/courses.zip.sha256").exists())

    def test_bad_gzip_rejected(self):
        (self.path / "builds/test/tiles/560/748.json").write_bytes(b"broken")
        with self.assertRaises(gzip.BadGzipFile):
            self.package()

    def test_size_limit_prevents_archive(self):
        with patch("bundle.merge", return_value={"schema": 1, "cellDegrees": 0.25, "courseCount": 1,
                                                "tileCount": 1, "compressedBytes": 1_000_000_001}):
            with patch.object(Path, "rglob", return_value=[Path("a"), Path("b")]):
                with self.assertRaisesRegex(ValueError, "limit"):
                    self.package()
        self.assertFalse((self.root / "out/courses.zip").exists())

    def test_matrix_has_unique_artifact_names(self):
        regions = read_regions(bundle.REGIONS)
        self.assertEqual(len(bundle.matrix(regions)["include"]), len(regions))
        with self.assertRaises(ValueError):
            bundle.matrix(["a/b-c", "a-b/c"])
