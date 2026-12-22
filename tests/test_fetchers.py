"""Offline checks for the artist and archive fetchers (no network: HTTP is faked or served on loopback)."""

import ast
import contextlib
import functools
import hashlib
import importlib.util
import io
import json
import random
import re
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urljoin, urlsplit

import requests
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]


def load(name, relative=None):
    spec = importlib.util.spec_from_file_location(name, ROOT / (relative or f"scripts/{name}.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


artists = load("fetch_artists")
archives = load("fetch_archives")
wikis = load("fetch_wikis")  # only its copy of redirect_target(), compared with the other two
catalog = load("build_catalog")
# The loopback servers and adapter, shared with tests/test_fetch_wikis.py.
loopback = load("loopback", "tests/loopback.py")


def png(color, size=(4, 4)):
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, "PNG")
    return buffer.getvalue()


NOISE_SIZE = (64, 48)


def truncated(fmt):
    """The first half of a noise image in fmt: its header opens and verify() passes, but it cannot be decoded."""
    buffer = io.BytesIO()
    pixels = random.Random(0).randbytes(NOISE_SIZE[0] * NOISE_SIZE[1] * 3)
    Image.frombytes("RGB", NOISE_SIZE, pixels).save(buffer, fmt)
    return buffer.getvalue()[: len(buffer.getvalue()) // 2]


def corrupt_chunk_png():
    """A 4x4 PNG whose IDAT checksum is wrong: it decodes, but verify() rejects it."""
    data = bytearray(png("red"))
    idat = data.index(b"IDAT")
    data[idat + 4 + int.from_bytes(data[idat - 4 : idat], "big")] ^= 0xFF
    return bytes(data)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def duplicate_problems(assets):
    """Records whose duplicate_of does not name another record with the same bytes and file that owns that file."""
    problems = []
    for asset in assets.values():
        target = assets.get(asset.get("duplicate_of"))
        if "duplicate_of" in asset and (
            target is None
            or "duplicate_of" in target
            or (target["sha256"], target["path"]) != (asset["sha256"], asset["path"])
        ):
            problems.append(f"{asset['id']} -> {asset['duplicate_of']}")
    return problems


def catalog_problems(root, assets):
    """What scripts/build_catalog.py --verify rejects in these records: each record's own checks, then superseded_by."""
    problems, ids = [], {asset["id"] for asset in assets}
    for asset in assets:
        try:
            catalog.validate_asset(root, asset, verify=True)
        except (OSError, ValueError) as error:
            problems.append(f"{asset['id']}: {error}")
        successor = asset.get("superseded_by")
        if successor is not None and (successor == asset["id"] or successor not in ids):
            problems.append(f"superseded_by names no other asset: {asset['id']} -> {successor}")
    return problems


def response(url, status=200, body=b"", headers=None):
    result = requests.Response()
    result.status_code = status
    result._content = body if isinstance(body, bytes) else body.encode("utf-8")
    result._content_consumed = True  # the body is already read, so close() has no connection to release
    result.headers.update(headers or {})
    result.url = url
    result.encoding = "utf-8"
    return result


# Only its get_redirect_target() is used: FakeWeb reads the Location of each redirect with it, as Session.send does.
REQUESTS_SESSION = requests.Session()


class FakeWeb:
    """Serves canned responses by exact URL; anything else fails like an unreachable host.

    Like requests, it follows redirects itself (with no host check) unless allow_redirects=False,
    so a fetcher that stops passing allow_redirects=False fails the redirect tests. Like
    Session.send, it runs the response hooks on every response, then reads the Location of every
    redirect, followed or not, and so raises UnicodeDecodeError for one that is not UTF-8 before it
    returns the response.
    """

    def __init__(self, routes=None):
        self.routes = dict(routes or {})
        self.requested = []
        self.lock = threading.Lock()

    def __call__(self, url, allow_redirects=True, hooks=None, **kwargs):
        for _ in range(10):
            with self.lock:
                self.requested.append(url)
            route = self.routes.get(url)
            if route is None:
                raise requests.ConnectionError(f"offline test: {url}")
            status, body, headers = route if isinstance(route, tuple) else (200, route, {})
            result = response(url, status, body, headers)
            requests.hooks.dispatch_hook("response", hooks, result)
            REQUESTS_SESSION.get_redirect_target(result)
            if not (allow_redirects and result.is_redirect):
                return result
            url = urljoin(url, result.headers["location"])
        raise requests.TooManyRedirects(url)

    get = __call__


class TempRoot(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "data/sources").mkdir(parents=True)

    def put(self, relative, data):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return relative

    def write_manifest(self, name, manifest):
        path = self.root / f"data/sources/{name}.json"
        path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return path

    def read_manifest(self, name):
        return json.loads((self.root / f"data/sources/{name}.json").read_text(encoding="utf-8"))

    def archived_files(self):
        return {path.relative_to(self.root).as_posix() for path in (self.root / "assets").rglob("*") if path.is_file()}


# ---------------------------------------------------------------- fetch_artists

PIXIV = {"snowegg": {"artist": "SnowEgg", "user_id": "7", "posts": {"1": "Test Collection"}}}
PAGE_URL = "https://www.pixiv.net/en/artworks/1"
OLD_P0 = "https://i.pximg.net/img-original/img/2021/01/01/00/00/00/1_p0.png"
NEW_P0 = "https://i.pximg.net/img-original/img/2022/01/01/00/00/00/1_p0.png"


def pixiv_routes(pages):
    metadata = {
        "error": False,
        "body": {
            "userId": "7",
            "userName": "SnowEgg",
            "illustTitle": "Live title",
            "createDate": "2021-01-01T00:00:00+00:00",
            "uploadDate": "2022-01-01T00:00:00+00:00",
            "illustComment": "",
            "tags": {"tags": []},
        },
    }
    body = [{"urls": {"original": url}, "width": 4, "height": 4} for url in pages]
    return {
        "https://www.pixiv.net/ajax/illust/1": json.dumps(metadata),
        "https://www.pixiv.net/ajax/illust/1/pages": json.dumps({"error": False, "body": body}),
    }


class ArtistsTests(TempRoot):
    def setUp(self):
        super().setUp()
        for target, value in (("ROOT", self.root), ("PIXIV_POSTS", PIXIV)):
            patcher = patch.object(artists, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name in ("collect_jimdo", "collect_tumblr", "collect_reference"):
            patcher = patch.object(artists, name, lambda *args, **kwargs: None)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(artists.time, "sleep", lambda seconds: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def previous_record(self, index, data, url):
        path = self.put(f"assets/public/artists/snowegg/pixiv-1-p{index:02d}.png", data)
        return {
            "id": f"artists:pixiv:1:p{index}",
            "source_id": "artists:pixiv:1",
            "artist": "SnowEgg",
            "title": f"Test Collection — page {index + 1}",
            "kind": "song_art",
            "page_url": PAGE_URL,
            "download_url": url,
            "path": path,
            "width": 4,
            "height": 4,
            "format": "PNG",
            "mode": "RGB",
            "bytes": len(data),
            "sha256": sha(data),
            "fetched_at": "2026-01-01T00:00:00+00:00",
            "game": "DEEMO",
        }

    def seed(self):
        self.old = {0: png("red"), 1: png("green")}
        records = [
            self.previous_record(0, self.old[0], OLD_P0),
            self.previous_record(1, self.old[1], OLD_P0.replace("_p0", "_p1")),
        ]
        source = {
            "id": "artists:pixiv:1",
            "name": "Archived title",
            "url": PAGE_URL,
            "artist": "SnowEgg",
            "status": "complete",
            "platform": "Pixiv",
            "access": "public_without_login",
            "artist_display_name": "SnowEgg",
            "description": "kept",
            "asset_count": 2,
        }
        self.write_manifest("artists", {"schema_version": 1, "sources": [source], "assets": records, "failures": []})

    def run_main(self, web, *flags):
        with (
            patch.object(artists.requests, "get", web),
            patch.object(sys, "argv", ["fetch_artists.py", "--workers", "2", *flags]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            return artists.main()

    def test_reupload_keeps_old_file_and_record_as_superseded(self):
        self.seed()
        new = png("blue")
        web = FakeWeb({**pixiv_routes([NEW_P0]), NEW_P0: new})
        self.assertEqual(self.run_main(web), 0)
        old_path = self.root / "assets/public/artists/snowegg/pixiv-1-p00.png"
        self.assertEqual(old_path.read_bytes(), self.old[0], "archived bytes were overwritten in place")
        assets = {asset["id"]: asset for asset in self.read_manifest("artists")["assets"]}
        canonical = assets["artists:pixiv:1:p0"]
        self.assertEqual(canonical["sha256"], sha(new))
        self.assertEqual(canonical["path"], f"assets/public/artists/snowegg/pixiv-1-p00-{sha(new)[:12]}.png")
        self.assertEqual((self.root / canonical["path"]).read_bytes(), new)
        superseded = assets[f"artists:pixiv:1:p0:{sha(self.old[0])[:12]}"]
        self.assertEqual(superseded["upstream_status"], "superseded")
        self.assertEqual(superseded["superseded_by"], "artists:pixiv:1:p0")
        self.assertEqual(superseded["path"], "assets/public/artists/snowegg/pixiv-1-p00.png")
        self.assertEqual(superseded["sha256"], sha(self.old[0]))
        self.assertEqual(assets["artists:pixiv:1:p1"]["upstream_status"], "removed")
        self.assertTrue((self.root / assets["artists:pixiv:1:p1"]["path"]).is_file())

        # A rerun against the same upstream reuses the files and leaves the manifest unchanged.
        first = self.read_manifest("artists")
        web = FakeWeb(pixiv_routes([NEW_P0]))
        self.assertEqual(self.run_main(web), 0)
        second = self.read_manifest("artists")
        self.assertNotIn(NEW_P0, web.requested)
        first.pop("fetched_at"), second.pop("fetched_at")
        self.assertEqual(first, second)

    def test_lost_file_is_refetched_without_a_superseded_record(self):
        self.seed()
        (self.root / "assets/public/artists/snowegg/pixiv-1-p00.png").unlink()  # missing from the checkout
        new = png("blue")
        web = FakeWeb({**pixiv_routes([OLD_P0, OLD_P0.replace("_p0", "_p1")]), OLD_P0: new})
        self.assertEqual(self.run_main(web), 0)
        assets = self.read_manifest("artists")["assets"]
        self.assertEqual(
            [(a["id"], a["path"], a["sha256"], a.get("upstream_status")) for a in assets],
            [
                ("artists:pixiv:1:p0", "assets/public/artists/snowegg/pixiv-1-p00.png", sha(new), None),
                ("artists:pixiv:1:p1", "assets/public/artists/snowegg/pixiv-1-p01.png", sha(self.old[1]), None),
            ],
        )
        for asset in assets:
            self.assertEqual(sha((self.root / asset["path"]).read_bytes()), asset["sha256"], asset["id"])

        # Green replaces blue, so blue is kept as superseded at p00.png; green is p1's archived bytes, so p0 shares
        # p01.png instead of storing a second copy. When p00.png is then lost and upstream serves white, white takes
        # that path and the blue record, whose bytes are gone, is dropped.
        p1_url, green_url, white_url = OLD_P0.replace("_p0", "_p1"), NEW_P0, NEW_P0.replace("/2022/", "/2023/")
        web.routes.update({**pixiv_routes([green_url, p1_url]), green_url: png("green")})
        self.assertEqual(self.run_main(web), 0)
        (self.root / "assets/public/artists/snowegg/pixiv-1-p00.png").unlink()
        web.routes.update({**pixiv_routes([white_url, p1_url]), white_url: png("white")})
        self.assertEqual(self.run_main(web), 0)
        assets = self.read_manifest("artists")["assets"]
        green = "assets/public/artists/snowegg/pixiv-1-p01.png"
        self.assertEqual(self.archived_files(), {"assets/public/artists/snowegg/pixiv-1-p00.png", green})
        self.assertEqual(
            [(a["id"], a["path"], a["sha256"]) for a in assets],
            [
                ("artists:pixiv:1:p0", "assets/public/artists/snowegg/pixiv-1-p00.png", sha(png("white"))),
                (f"artists:pixiv:1:p0:{sha(png('green'))[:12]}", green, sha(png("green"))),
                ("artists:pixiv:1:p1", "assets/public/artists/snowegg/pixiv-1-p01.png", sha(self.old[1])),
            ],
        )
        for asset in assets:
            self.assertEqual(sha((self.root / asset["path"]).read_bytes()), asset["sha256"], asset["id"])

    def test_lost_superseded_file_leaves_the_canonical_record_on_its_copy(self):
        self.seed()
        p1_url = OLD_P0.replace("_p0", "_p1")
        web = FakeWeb({**pixiv_routes([NEW_P0, p1_url]), NEW_P0: png("blue"), p1_url: self.old[1]})
        self.assertEqual(self.run_main(web), 0)

        def summary():
            return [
                (a["id"], a["path"], a["sha256"], a.get("upstream_status"))
                for a in self.read_manifest("artists")["assets"]
            ]

        before = summary()
        lost = "assets/public/artists/snowegg/pixiv-1-p00.png"
        self.assertEqual(
            [row[:2] for row in before],
            [
                ("artists:pixiv:1:p0", f"assets/public/artists/snowegg/pixiv-1-p00-{sha(png('blue'))[:12]}.png"),
                (f"artists:pixiv:1:p0:{sha(self.old[0])[:12]}", lost),
                ("artists:pixiv:1:p1", "assets/public/artists/snowegg/pixiv-1-p01.png"),
            ],
        )
        # The superseded red file is lost and upstream still serves blue, from the cache or downloaded
        # again: nothing moves, so no copy is left without a record.
        (self.root / lost).unlink()
        for flags in ((), ("--refresh",)):
            self.assertEqual(self.run_main(web, *flags), 0)
            self.assertEqual(summary(), before, flags)
            self.assertFalse((self.root / lost).exists(), "a second copy of blue was written")
            self.assertEqual({row[1] for row in before} - {lost}, self.archived_files(), flags)

    def test_revert_deduplicated_to_another_page_keeps_every_file_referenced(self):
        red, blue = png("red"), png("blue")
        p1_url = OLD_P0.replace("_p0", "_p1")
        p0 = self.previous_record(0, red, OLD_P0)
        p1 = self.previous_record(1, red, p1_url)  # red at pixiv-1-p01.png, now the superseded version
        blue_path = self.put(f"assets/public/artists/snowegg/pixiv-1-p01-{sha(blue)[:12]}.png", blue)
        assets = [
            p0,
            {**p1, "path": blue_path, "sha256": sha(blue), "bytes": len(blue)},
            {**p1, "id": f"{p1['id']}:{sha(red)[:12]}", "upstream_status": "superseded", "superseded_by": p1["id"]},
        ]
        self.write_manifest("artists", {"schema_version": 1, "sources": [], "assets": assets, "failures": []})
        # Upstream reverts page 2 to red, the bytes of page 1, so its record now points at pixiv-1-p00.png.
        web = FakeWeb({**pixiv_routes([OLD_P0, p1_url]), OLD_P0: red, p1_url: red})
        self.assertEqual(self.run_main(web, "--refresh"), 0)
        result = {asset["id"]: asset for asset in self.read_manifest("artists")["assets"]}
        self.assertEqual(
            sorted(result), sorted([p0["id"], p1["id"], f"{p1['id']}:{sha(blue)[:12]}", f"{p1['id']}:{sha(red)[:12]}"])
        )
        self.assertEqual((result[p1["id"]]["path"], result[p1["id"]]["duplicate_of"]), (p0["path"], p0["id"]))
        files = {path.relative_to(self.root).as_posix() for path in (self.root / "assets").rglob("*") if path.is_file()}
        self.assertEqual(
            {asset["path"] for asset in result.values()}, files, "an archived file is no longer referenced"
        )

    def test_duplicate_stem_stops_main_before_any_download(self):
        self.seed()
        before = (self.root / "data/sources/artists.json").read_bytes()

        def collect_jimdo(manifest, jobs, previous=()):
            jobs.append(
                {
                    "id": "artists:jimdo:kolokolsan:clash",
                    "source_id": "artists:jimdo:kolokolsan",
                    "directory": "snowegg",
                    "stem": "pixiv-1-p00",
                    "page_url": artists.JIMDO_URL,
                    "download_url": LIGHTBOX.format(key="i0000000000000001").replace(
                        "/transf/dimension=2048x2048:format=png/", "/transf/none/"
                    ),
                }
            )

        web = FakeWeb({**pixiv_routes([NEW_P0]), NEW_P0: png("blue")})
        with (
            patch.object(artists, "collect_jimdo", collect_jimdo),
            self.assertRaisesRegex(SystemExit, "snowegg/pixiv-1-p00"),
        ):
            self.run_main(web)
        self.assertEqual(web.requested, list(pixiv_routes([NEW_P0])), "a download started before the duplicate check")
        self.assertEqual((self.root / "data/sources/artists.json").read_bytes(), before)

    def test_removed_record_stays_removed_when_its_source_fails(self):
        self.seed()
        manifest = self.read_manifest("artists")
        manifest["assets"][1]["upstream_status"] = "removed"
        self.write_manifest("artists", manifest)
        self.assertEqual(self.run_main(FakeWeb()), 1)
        self.assertEqual(
            [(a["id"], a["upstream_status"]) for a in self.read_manifest("artists")["assets"]],
            [("artists:pixiv:1:p0", "fetch_failed"), ("artists:pixiv:1:p1", "removed")],
        )

    def test_record_of_an_unconfigured_source_keeps_its_source_row(self):
        self.seed()
        manifest = self.read_manifest("artists")
        data = png("yellow")
        retired = {
            "id": "artists:pixiv:2",
            "name": "Retired",
            "url": "https://www.pixiv.net/en/artworks/2",
            "artist": "SnowEgg",
            "status": "complete",
            "platform": "Pixiv",
            "access": "public_without_login",
            "asset_count": 1,
        }
        manifest["sources"].append(retired)
        manifest["assets"].append(
            {
                **manifest["assets"][0],
                "id": "artists:pixiv:2:p0",
                "source_id": retired["id"],
                "path": self.put("assets/public/artists/snowegg/pixiv-2-p00.png", data),
                "download_url": OLD_P0.replace("1_p0", "2_p0"),
                "bytes": len(data),
                "sha256": sha(data),
            }
        )
        self.write_manifest("artists", manifest)
        self.assertEqual(self.run_main(FakeWeb(pixiv_routes([OLD_P0, OLD_P0.replace("_p0", "_p1")]))), 0)
        result = self.read_manifest("artists")
        self.assertIn(retired, result["sources"])
        self.assertEqual(
            {a["id"]: a.get("upstream_status") for a in result["assets"]},
            {"artists:pixiv:1:p0": None, "artists:pixiv:1:p1": None, "artists:pixiv:2:p0": "removed"},
        )

    def test_discovery_failure_keeps_previous_assets(self):
        self.seed()
        self.assertEqual(self.run_main(FakeWeb()), 1)
        manifest = self.read_manifest("artists")
        assets = {asset["id"]: asset for asset in manifest["assets"]}
        self.assertEqual(set(assets), {"artists:pixiv:1:p0", "artists:pixiv:1:p1"})
        self.assertTrue(all(asset["upstream_status"] == "fetch_failed" for asset in assets.values()))
        source = manifest["sources"][0]
        self.assertEqual(
            (source["status"], source["name"], source["description"], source["asset_count"]),
            ("failed", "Archived title", "kept", 2),
        )
        self.assertEqual([(f["source_id"], f["url"]) for f in manifest["failures"]], [("artists:pixiv:1", PAGE_URL)])

    def test_pixiv_artwork_of_another_owner_or_restricted_is_refused(self):
        for change in ({"userId": "8"}, {"xRestrict": 1}, {"isMasked": True}):
            with self.subTest(change):
                routes = pixiv_routes([OLD_P0])
                metadata = json.loads(routes["https://www.pixiv.net/ajax/illust/1"])
                metadata["body"].update(change)
                routes["https://www.pixiv.net/ajax/illust/1"] = json.dumps(metadata)
                manifest, jobs = {"sources": [], "failures": []}, []
                with patch.object(artists.requests, "get", FakeWeb(routes)):
                    artists.collect_pixiv(manifest, jobs)
                self.assertEqual(jobs, [])
                self.assertEqual(manifest["sources"][0]["status"], "failed")
                self.assertEqual(
                    [(f["source_id"], f["url"]) for f in manifest["failures"]], [("artists:pixiv:1", PAGE_URL)]
                )
                self.assertRegex(manifest["failures"][0]["error"], "Unexpected artwork owner|Restricted artwork")
        # The unchanged metadata is accepted, so each refusal above is the check it names.
        manifest, jobs = {"sources": [], "failures": []}, []
        with patch.object(artists.requests, "get", FakeWeb(pixiv_routes([OLD_P0]))):
            artists.collect_pixiv(manifest, jobs)
        self.assertEqual(([job["download_url"] for job in jobs], manifest["failures"]), ([OLD_P0], []))

    def test_failures_are_written_in_a_stable_order(self):
        posts = {"snowegg": {**PIXIV["snowegg"], "posts": {"3": "C", "2": "B", "1": "A"}}}
        with patch.object(artists, "PIXIV_POSTS", posts):
            self.assertEqual(self.run_main(FakeWeb()), 1)
        self.assertEqual(
            [f["source_id"] for f in self.read_manifest("artists")["failures"]],
            ["artists:pixiv:1", "artists:pixiv:2", "artists:pixiv:3"],
        )

    def test_download_failure_marks_record_fetch_failed(self):
        self.seed()
        web = FakeWeb({**pixiv_routes([NEW_P0, OLD_P0.replace("_p0", "_p1")]), NEW_P0: (503, b"", {})})
        self.assertEqual(self.run_main(web), 1)
        manifest = self.read_manifest("artists")
        assets = {asset["id"]: asset for asset in manifest["assets"]}
        self.assertEqual(assets["artists:pixiv:1:p0"]["upstream_status"], "fetch_failed")
        self.assertNotIn("upstream_status", assets["artists:pixiv:1:p1"])
        self.assertEqual(manifest["sources"][0]["status"], "partial")
        self.assertEqual(manifest["failures"][0]["asset_id"], "artists:pixiv:1:p0")

    def test_dedup_primary_does_not_depend_on_completion_order(self):
        data = png("purple")
        jobs = [
            {
                "id": f"artists:pixiv:9:p{i}",
                "source_id": "artists:pixiv:9",
                "directory": "x",
                "stem": f"pixiv-9-p{i:02d}",
                "download_url": f"https://i.pximg.net/{i}.png",
                "page_url": PAGE_URL,
            }
            for i in (0, 1)
        ]
        for slow in ("artists:pixiv:9:p0", "artists:pixiv:9:p1"):

            def fake_download(job, cache, refresh, slow=slow):
                threading.Event().wait(0.2 if job["id"] == slow else 0)  # time.sleep is patched out in setUp
                return job, data, "2026-01-01T00:00:00+00:00"

            manifest = {"assets": [], "failures": []}
            with patch.object(artists, "download", fake_download), contextlib.redirect_stdout(io.StringIO()):
                artists.fetch_all(manifest, list(reversed(jobs)), {}, False, 2)
            by_id = {asset["id"]: asset for asset in manifest["assets"]}
            self.assertEqual(by_id["artists:pixiv:9:p0"]["path"], "assets/public/artists/x/pixiv-9-p00.png")
            self.assertNotIn("duplicate_of", by_id["artists:pixiv:9:p0"])
            self.assertEqual(by_id["artists:pixiv:9:p1"]["duplicate_of"], "artists:pixiv:9:p0")

    def test_an_image_that_does_not_verify_or_decode_is_not_saved(self):
        job = {**self.pixiv_job(9), "kind": "song_art"}
        for data, error in ((corrupt_chunk_png(), "broken PNG"), (truncated("JPEG"), "truncated")):
            with self.subTest(error):
                manifest = {"assets": [], "failures": []}
                with (
                    patch.object(artists, "download", lambda job, cache, refresh, data=data: (job, data, "2026")),
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    artists.fetch_all(manifest, [job], {}, False, 1)
                self.assertEqual(manifest["assets"], [])
                self.assertEqual(
                    [(f["asset_id"], f["url"]) for f in manifest["failures"]], [(job["id"], job["download_url"])]
                )
                self.assertIn(error, manifest["failures"][0]["error"])
                self.assertEqual(self.archived_files(), set())

    def test_a_cached_file_that_no_longer_holds_its_bytes_is_downloaded_again(self):
        self.seed()
        p1_url = OLD_P0.replace("_p0", "_p1")
        (self.root / "assets/public/artists/snowegg/pixiv-1-p01.png").write_bytes(png("white"))  # changed locally
        web = FakeWeb({**pixiv_routes([OLD_P0, p1_url]), p1_url: self.old[1]})
        self.assertEqual(self.run_main(web), 0)
        self.assertIn(p1_url, web.requested)
        self.assertNotIn(OLD_P0, web.requested, "the intact cached file of page 1 was not reused")
        assets = self.read_manifest("artists")["assets"]
        self.assertEqual(
            [(a["id"], a["sha256"]) for a in assets],
            [("artists:pixiv:1:p0", sha(self.old[0])), ("artists:pixiv:1:p1", sha(self.old[1]))],
        )
        for asset in assets:
            self.assertEqual(sha((self.root / asset["path"]).read_bytes()), asset["sha256"], asset["id"])

    def pixiv_job(self, post):
        return {
            "id": f"artists:pixiv:{post}:p0",
            "source_id": f"artists:pixiv:{post}",
            "directory": "x",
            "stem": f"pixiv-{post}-p00",
            "download_url": f"https://i.pximg.net/{post}.png",
            "page_url": PAGE_URL,
        }

    def run_jobs(self, previous, served, *posts):
        """fetch_all() then carry_forward() as main() runs them, each post's job served the given bytes."""
        manifest = {"sources": [], "assets": [], "failures": []}

        def fake_download(job, cache, refresh):
            return job, served[job["id"]], "2026-02-02T00:00:00+00:00"

        with patch.object(artists, "download", fake_download), contextlib.redirect_stdout(io.StringIO()):
            artists.fetch_all(manifest, [self.pixiv_job(post) for post in posts], {}, False, 2, previous)
            artists.carry_forward({"assets": previous, "sources": []}, manifest)
        return {asset["id"]: asset for asset in manifest["assets"]}

    def archived(self, post, data):
        path = self.put(f"assets/public/artists/x/pixiv-{post}-p00.png", data)
        return {
            **self.pixiv_job(post),
            "path": path,
            "bytes": len(data),
            "sha256": sha(data),
            "fetched_at": "2026-01-01T00:00:00+00:00",
        }

    def test_new_upload_with_archived_bytes_reuses_the_archived_record_and_file(self):
        red = png("red")
        archived = {key: value for key, value in self.archived(2, red).items() if key not in ("directory", "stem")}
        # A new upload whose id sorts first has the archived bytes: it becomes a duplicate of the archived record,
        # whose file it shares, rather than a second copy that would leave the archived file unreferenced.
        records = self.run_jobs([archived], {"artists:pixiv:1:p0": red, "artists:pixiv:2:p0": red}, 2, 1)
        self.assertEqual(
            {key: (row["path"], row.get("duplicate_of")) for key, row in records.items()},
            {
                "artists:pixiv:1:p0": (archived["path"], "artists:pixiv:2:p0"),
                "artists:pixiv:2:p0": (archived["path"], None),
            },
        )
        self.assertEqual(self.archived_files(), {archived["path"]})
        # Upstream then drops the archived upload: its record stays, removed, and still owns the file.
        records = self.run_jobs(list(records.values()), {"artists:pixiv:1:p0": red}, 1)
        self.assertEqual(
            {key: (row["path"], row.get("duplicate_of"), row.get("upstream_status")) for key, row in records.items()},
            {
                "artists:pixiv:1:p0": (archived["path"], "artists:pixiv:2:p0", None),
                "artists:pixiv:2:p0": (archived["path"], None, "removed"),
            },
        )
        self.assertEqual(self.archived_files(), {archived["path"]})

    def test_archived_bytes_whose_record_moved_on_keep_their_file(self):
        red, blue = png("red"), png("blue")
        archived = {key: value for key, value in self.archived(2, red).items() if key not in ("directory", "stem")}
        # The archived upload is re-uploaded as blue while two other posts serve its red bytes: the first of them stands
        # in as the primary of red, on the archived file, so duplicate_of never names a record with other bytes.
        records = self.run_jobs(
            [archived], {"artists:pixiv:1:p0": red, "artists:pixiv:2:p0": blue, "artists:pixiv:3:p0": red}, 1, 2, 3
        )
        blue_path = f"assets/public/artists/x/pixiv-2-p00-{sha(blue)[:12]}.png"
        superseded = f"artists:pixiv:2:p0:{sha(red)[:12]}"
        self.assertEqual(
            {
                key: (row["path"], row["sha256"], row.get("duplicate_of"), row.get("superseded_by"))
                for key, row in records.items()
            },
            {
                "artists:pixiv:1:p0": (archived["path"], sha(red), None, None),
                "artists:pixiv:2:p0": (blue_path, sha(blue), None, None),
                "artists:pixiv:3:p0": (archived["path"], sha(red), "artists:pixiv:1:p0", None),
                superseded: (archived["path"], sha(red), None, "artists:pixiv:2:p0"),
            },
        )
        self.assertEqual(self.archived_files(), {archived["path"], blue_path})

    def test_a_carried_forward_duplicate_never_names_a_record_with_other_bytes(self):
        # p1 is a duplicate of p0. In one run p0 is re-uploaded as blue while p1 fails, is no longer listed or is
        # re-uploaded too: p1's green row is carried forward, and its duplicate_of must not keep naming p0, which now
        # holds blue.
        green, p1_url, new_p1 = png("green"), OLD_P0.replace("_p0", "_p1"), NEW_P0.replace("_p0", "_p1")
        p0_green, p1_green = f"artists:pixiv:1:p0:{sha(green)[:12]}", f"artists:pixiv:1:p1:{sha(green)[:12]}"
        for pages, served, flags, code, linked in (
            # p1 is the current record of the green file, so it owns it rather than naming p0's superseded version.
            ([NEW_P0, p1_url], {p1_url: (503, b"", {})}, ("--refresh",), 1, ("artists:pixiv:1:p1", None)),
            ([NEW_P0], {}, (), 0, ("artists:pixiv:1:p1", None)),
            # Both pages moved on, so only superseded versions hold green: the first of them owns the file.
            ([NEW_P0, new_p1], {new_p1: png("yellow")}, (), 0, (p1_green, p0_green)),
        ):
            with self.subTest(pages=pages, served=list(served)):
                p0 = self.previous_record(0, green, OLD_P0)
                p1 = {**p0, "id": "artists:pixiv:1:p1", "download_url": p1_url, "duplicate_of": p0["id"]}
                self.write_manifest("artists", {"schema_version": 1, "sources": [], "assets": [p0, p1], "failures": []})
                web = FakeWeb({**pixiv_routes(pages), NEW_P0: png("blue"), **served})
                self.assertEqual(self.run_main(web, *flags), code)
                assets = {asset["id"]: asset for asset in self.read_manifest("artists")["assets"]}
                self.assertEqual(duplicate_problems(assets), [])
                self.assertEqual(assets[p0["id"]]["sha256"], sha(png("blue")))
                row, owner = linked
                self.assertEqual((assets[row]["path"], assets[row].get("duplicate_of")), (p0["path"], owner))
                self.assertEqual({asset["path"] for asset in assets.values()}, self.archived_files())
                for path in self.archived_files():
                    (self.root / path).unlink()

    def test_a_superseded_version_whose_canonical_record_is_dropped_becomes_that_record(self):
        p00, p01 = "assets/public/artists/snowegg/pixiv-1-p00.png", "assets/public/artists/snowegg/pixiv-1-p01.png"
        p1_old, p1_new = OLD_P0.replace("_p0", "_p1"), NEW_P0.replace("_p0", "_p1")
        green_url = NEW_P0.replace("/2022/", "/2023/")
        # In the last run page 2 is deleted, or its download fails.
        for pages, flags, code, status in (
            ([green_url], (), 0, "removed"),
            ([green_url, p1_new], ("--refresh",), 1, "fetch_failed"),
        ):
            with self.subTest(status=status):
                for path in self.archived_files():
                    (self.root / path).unlink()
                (self.root / "data/sources/artists.json").unlink(missing_ok=True)
                web = FakeWeb({**pixiv_routes([OLD_P0, p1_old]), OLD_P0: png("red"), p1_old: png("white")})
                self.assertEqual(self.run_main(web), 0)
                # Page 2 is re-uploaded with page 1's bytes: p1 shares p00.png, and white stays as p1's superseded
                # version.
                web.routes.update({**pixiv_routes([OLD_P0, p1_new]), p1_new: png("red")})
                self.assertEqual(self.run_main(web), 0)
                assets = {asset["id"]: asset for asset in self.read_manifest("artists")["assets"]}
                self.assertEqual(assets["artists:pixiv:1:p1"]["path"], p00)
                white = f"artists:pixiv:1:p1:{sha(png('white'))[:12]}"
                self.assertEqual(assets[white]["superseded_by"], "artists:pixiv:1:p1")
                # p00.png is lost and page 1 is re-uploaded as green. Green is stored at the lost path, so p0 and
                # p1, whose bytes are gone, are dropped; p1's white version is then p1 again.
                (self.root / p00).unlink()
                web.routes.update({**pixiv_routes(pages), green_url: png("green"), p1_new: (503, b"", {})})
                self.assertEqual(self.run_main(web, *flags), code)
                result = self.read_manifest("artists")["assets"]
                self.assertEqual(catalog_problems(self.root, result), [])
                self.assertEqual(
                    [(a["id"], a["path"], a["sha256"], a.get("upstream_status")) for a in result],
                    [
                        ("artists:pixiv:1:p0", p00, sha(png("green")), None),
                        ("artists:pixiv:1:p1", p01, sha(png("white")), status),
                    ],
                )
                self.assertEqual({a["path"] for a in result}, self.archived_files())

    def test_a_new_upload_of_bytes_kept_only_as_a_superseded_version_reuses_its_file(self):
        p00, red, blue = "assets/public/artists/snowegg/pixiv-1-p00.png", png("red"), png("blue")
        p1_url = NEW_P0.replace("_p0", "_p1")
        web = FakeWeb({**pixiv_routes([OLD_P0]), OLD_P0: red, NEW_P0: blue, p1_url: red})
        self.assertEqual(self.run_main(web), 0)
        # Page 1 is re-uploaded as blue, so red stays only as p0's superseded version; then red is added as page 2.
        web.routes.update(pixiv_routes([NEW_P0]))
        self.assertEqual(self.run_main(web), 0)
        web.routes.update(pixiv_routes([NEW_P0, p1_url]))
        self.assertEqual(self.run_main(web), 0)
        added = self.read_manifest("artists")
        assets = {asset["id"]: asset for asset in added["assets"]}
        self.assertEqual(
            {asset["id"]: asset["path"] for asset in assets.values() if asset["sha256"] == sha(red)},
            {f"artists:pixiv:1:p0:{sha(red)[:12]}": p00, "artists:pixiv:1:p1": p00},
        )
        self.assertNotIn("duplicate_of", assets["artists:pixiv:1:p1"])
        self.assertEqual(
            self.archived_files(), {p00, f"assets/public/artists/snowegg/pixiv-1-p00-{sha(blue)[:12]}.png"}
        )
        self.assertEqual(catalog_problems(self.root, added["assets"]), [])
        # A rerun against the same upstream leaves the manifest unchanged.
        self.assertEqual(self.run_main(web), 0)
        rerun = self.read_manifest("artists")
        added.pop("fetched_at"), rerun.pop("fetched_at")
        self.assertEqual(rerun, added)

    def test_download_refuses_other_hosts_and_redirects(self):
        job = {"id": "artists:pixiv:1:p0", "source_id": "artists:pixiv:1", "page_url": PAGE_URL}
        # urllib3 reads the backslash as the start of the path, so the second URL goes to 169.254.169.254.
        for url in (
            "https://i.pximg.net.evil.example/1_p0.png",
            "https://169.254.169.254\\@i.pximg.net/img-original/1_p0.png",
            "http://i.pximg.net/img-original/1_p0.png",
        ):
            web = FakeWeb()
            with patch.object(artists.requests, "get", web), self.assertRaisesRegex(ValueError, "expected hosts"):
                artists.download({**job, "download_url": url}, {}, False)
            self.assertEqual(web.requested, [])
        # Every hop is checked against the platform's image host, not only the first: an https redirect to another
        # host, or to another platform's image host, is refused too.
        for location in (
            "http://169.254.169.254/latest",
            "https://169.254.169.254\\@i.pximg.net/1_p0.png",
            "https://attacker.example/1_p0.png",
            "https://image.jimcdn.com/app/cms/image/transf/none/1_p0.png",
        ):
            web = FakeWeb({NEW_P0: (302, b"", {"Location": location}), location: png("red")})
            with patch.object(artists.requests, "get", web), self.assertRaisesRegex(ValueError, "expected hosts"):
                artists.download({**job, "download_url": NEW_P0}, {}, False)
            self.assertEqual(web.requested, [NEW_P0])
        # A relative Location is resolved against the hop that sent it.
        moved = "https://i.pximg.net/img-master/1_p0.png"
        web = FakeWeb({NEW_P0: (302, b"", {"Location": "/img-master/1_p0.png"}), moved: png("red")})
        with patch.object(artists.requests, "get", web):
            self.assertEqual(artists.download({**job, "download_url": NEW_P0}, {}, False)[1], png("red"))
        self.assertEqual(web.requested, [NEW_P0, moved])


class TumblrArtistTests(unittest.TestCase):
    # Many posts inserted out of order, so neither dict nor set iteration order is sorted by chance.
    POSTS = {
        post: f"Collection {post}"
        for post in ("907", "15", "311", "42", "7", "128", "64", "999", "3", "250", "76", "501")
    }

    def setUp(self):
        patcher = patch.object(artists, "TUMBLR_POSTS", self.POSTS)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_failures_use_real_sources_in_stable_order(self):
        expected = [f"artists:tumblr:{post}" for post in sorted(self.POSTS)]
        manifest = {"sources": [], "failures": []}
        with (
            patch.object(artists.time, "sleep", lambda seconds: None),
            patch.object(artists.requests, "get", FakeWeb()),
        ):
            artists.collect_tumblr(manifest, [])
        self.assertEqual([row["id"] for row in manifest["sources"]], expected)
        self.assertTrue(all(row["status"] == "failed" for row in manifest["sources"]))
        self.assertEqual(
            [(f["source_id"], f["url"]) for f in manifest["failures"]],
            [(source_id, artists.TUMBLR_API) for source_id in expected],
        )

        web = FakeWeb({artists.TUMBLR_API: "var tumblr_api_read = " + json.dumps({"posts": []}) + ";"})
        manifest = {"sources": [], "failures": []}
        with patch.object(artists.requests, "get", web):
            artists.collect_tumblr(manifest, [])
        self.assertEqual([f["source_id"] for f in manifest["failures"]], expected)


TUMBLR_POST = "129276170315"
TUMBLR_IMAGE = "https://64.media.tumblr.com/abc/tumblr_x_1280.png"


class ArtistRunTests(TempRoot):
    """Runs fetch_artists.main() with only the LIVE collector and the PIXIV posts; the others find nothing."""

    LIVE = None
    PIXIV = {}
    TUMBLR = {TUMBLR_POST: "Mili Collection Vol. 2"}

    def run_main(self, web, *flags):
        with contextlib.ExitStack() as stack:
            for name in {"collect_jimdo", "collect_tumblr", "collect_reference"} - {self.LIVE}:
                stack.enter_context(patch.object(artists, name, lambda *args, **kwargs: None))
            stack.enter_context(patch.object(artists, "ROOT", self.root))
            stack.enter_context(patch.object(artists, "PIXIV_POSTS", self.PIXIV))
            stack.enter_context(patch.object(artists, "TUMBLR_POSTS", self.TUMBLR))
            stack.enter_context(patch.object(artists.time, "sleep", lambda seconds: None))
            stack.enter_context(patch.object(artists.requests, "get", web))
            stack.enter_context(patch.object(sys, "argv", ["fetch_artists.py", *flags]))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            return artists.main()

    def manifest(self):
        manifest = self.read_manifest("artists")
        manifest.pop("fetched_at")
        for asset in manifest["assets"]:
            self.assertEqual(sha((self.root / asset["path"]).read_bytes()), asset["sha256"], asset["id"])
        return manifest, {asset["id"]: asset for asset in manifest["assets"]}


class TumblrRefetchTests(ArtistRunTests):
    """A re-uploaded Tumblr image can keep its URL, so only the bytes tell its versions apart."""

    LIVE = "collect_tumblr"

    def test_unchanged_url_reupload_is_stable_and_a_revert_is_listed_once(self):
        post = {
            "id": TUMBLR_POST,
            "url-with-slug": f"https://wublaze.tumblr.com/post/{TUMBLR_POST}/x",
            "photos": [{"photo-url-1280": TUMBLR_IMAGE}],
        }
        red, blue = png("red"), png("blue")
        web = FakeWeb(
            {artists.TUMBLR_API: "var tumblr_api_read = " + json.dumps({"posts": [post]}) + ";", TUMBLR_IMAGE: red}
        )
        canonical = f"artists:tumblr:{TUMBLR_POST}:p0"
        stem = f"assets/public/artists/blaze-wu/tumblr-{TUMBLR_POST}-p00"
        self.assertEqual(self.run_main(web), 0)

        web.routes[TUMBLR_IMAGE] = blue
        self.assertEqual(self.run_main(web, "--refresh"), 0)
        refreshed, assets = self.manifest()
        self.assertEqual(sorted(assets), [canonical, f"{canonical}:{sha(red)[:12]}"])
        self.assertEqual(
            (assets[canonical]["sha256"], assets[canonical]["path"]), (sha(blue), f"{stem}-{sha(blue)[:12]}.png")
        )
        self.assertEqual(assets[f"{canonical}:{sha(red)[:12]}"]["path"], f"{stem}.png")

        # Without --refresh the cached copy of the URL is the canonical record, never the superseded one.
        web.requested.clear()
        self.assertEqual(self.run_main(web), 0)
        self.assertNotIn(TUMBLR_IMAGE, web.requested)
        self.assertEqual(self.manifest()[0], refreshed)

        # Upstream reverts: the red version is canonical again and is not also kept as superseded.
        web.routes[TUMBLR_IMAGE] = red
        self.assertEqual(self.run_main(web, "--refresh"), 0)
        reverted, assets = self.manifest()
        self.assertEqual(sorted(assets), [canonical, f"{canonical}:{sha(blue)[:12]}"])
        self.assertEqual((assets[canonical]["sha256"], assets[canonical]["path"]), (sha(red), f"{stem}.png"))
        self.assertEqual(assets[f"{canonical}:{sha(blue)[:12]}"]["path"], f"{stem}-{sha(blue)[:12]}.png")
        self.assertEqual(self.run_main(web), 0)
        self.assertEqual(self.manifest()[0], reverted)

    def test_a_removed_record_with_the_same_url_never_stands_in_for_the_canonical_one(self):
        def api(*urls):
            post = {
                "id": TUMBLR_POST,
                "url-with-slug": f"https://wublaze.tumblr.com/post/{TUMBLR_POST}/x",
                "photos": [{"photo-url-1280": url} for url in urls],
            }
            return "var tumblr_api_read = " + json.dumps({"posts": [post]}) + ";"

        first, second = TUMBLR_IMAGE, TUMBLR_IMAGE.replace("_1280.", "_b_1280.")
        web = FakeWeb({artists.TUMBLR_API: api(first, second), first: png("red"), second: png("green")})
        self.assertEqual(self.run_main(web), 0)
        # The first photo is deleted: page 1 now has the second photo's URL, and page 2's record stays as removed
        # with that same URL. The second photo is then re-uploaded as blue under its URL.
        web.routes[artists.TUMBLR_API] = api(second)
        self.assertEqual(self.run_main(web), 0)
        web.routes[second] = png("blue")
        self.assertEqual(self.run_main(web, "--refresh"), 0)
        refreshed, assets = self.manifest()
        canonical, removed = f"artists:tumblr:{TUMBLR_POST}:p0", f"artists:tumblr:{TUMBLR_POST}:p1"
        self.assertEqual(
            (assets[canonical]["sha256"], assets[removed]["upstream_status"]), (sha(png("blue")), "removed")
        )
        self.assertEqual(assets[removed]["download_url"], second)

        # A plain rerun against the same upstream reuses the canonical record's bytes, not the removed record's.
        web.requested.clear()
        self.assertEqual(self.run_main(web), 0)
        self.assertNotIn(second, web.requested)
        self.assertEqual(self.manifest()[0], refreshed)


class TumblrPayloadTests(ArtistRunTests):
    """A Tumblr API payload shaped unlike the usual one fails the posts it concerns, never the whole run."""

    LIVE = "collect_tumblr"
    PIXIV = PIXIV
    OTHER = "99918307835"
    TUMBLR = {TUMBLR_POST: "Mili Collection Vol. 2", OTHER: "Eshen Chen Collection Vol. 1"}

    def web(self, payload):
        return FakeWeb(
            {
                artists.TUMBLR_API: "var tumblr_api_read = " + json.dumps(payload) + ";",
                TUMBLR_IMAGE: png("red"),
                **pixiv_routes([OLD_P0]),
                OLD_P0: png("blue"),
            }
        )

    def test_a_malformed_known_post_fails_only_that_post(self):
        good = {
            "id": self.OTHER,
            "url-with-slug": f"https://wublaze.tumblr.com/post/{self.OTHER}/x",
            "photos": [{"photo-url-1280": TUMBLR_IMAGE}],
        }
        photo = {"photo-url-1280": TUMBLR_IMAGE.replace("tumblr_x", "tumblr_y")}
        page = f"https://wublaze.tumblr.com/post/{TUMBLR_POST}/x"
        for label, broken in (
            ("url-with-slug", {"id": TUMBLR_POST, "photos": [photo]}),
            ("get", {"id": TUMBLR_POST, "url-with-slug": page, "photos": [photo, "not a photo"]}),
        ):
            with self.subTest(label):
                self.assertEqual(self.run_main(self.web({"posts": [broken, good]})), 1)
                manifest, assets = self.manifest()
                # Pixiv and the other post are archived; no job of the broken post started.
                self.assertEqual(sorted(assets), ["artists:pixiv:1:p0", f"artists:tumblr:{self.OTHER}:p0"])
                failure = f"artists:tumblr:{TUMBLR_POST}"
                self.assertEqual(
                    [(f["source_id"], f["url"]) for f in manifest["failures"]], [(failure, artists.TUMBLR_API)]
                )
                self.assertIn(label, manifest["failures"][0]["error"])
                self.assertEqual(
                    {row["id"]: row["status"] for row in manifest["sources"]},
                    {"artists:pixiv:1": "complete", failure: "failed", f"artists:tumblr:{self.OTHER}": "complete"},
                )

    def test_posts_outside_the_known_list_are_ignored(self):
        def post(post_id, image):
            return {
                "id": post_id,
                "url-with-slug": f"https://wublaze.tumblr.com/post/{post_id}/x",
                "photos": [{"photo-url-1280": image}],
            }

        other_image, unknown_image = (
            TUMBLR_IMAGE.replace("tumblr_x", "tumblr_o"),
            TUMBLR_IMAGE.replace("tumblr_x", "tumblr_u"),
        )
        web = self.web(
            {"posts": [post("555", unknown_image), post(TUMBLR_POST, TUMBLR_IMAGE), post(self.OTHER, other_image)]}
        )
        web.routes.update({other_image: png("green"), unknown_image: png("white")})
        self.assertEqual(self.run_main(web), 0)
        manifest, assets = self.manifest()
        self.assertNotIn(unknown_image, web.requested)
        self.assertEqual(
            sorted(assets),
            ["artists:pixiv:1:p0", f"artists:tumblr:{TUMBLR_POST}:p0", f"artists:tumblr:{self.OTHER}:p0"],
        )
        self.assertNotIn("artists:tumblr:555", {row["id"] for row in manifest["sources"]})

    def test_a_payload_without_posts_fails_every_known_post(self):
        self.assertEqual(self.run_main(self.web({"items": []})), 1)
        manifest, assets = self.manifest()
        self.assertEqual(sorted(assets), ["artists:pixiv:1:p0"])
        self.assertEqual(
            [(f["source_id"], f["url"]) for f in manifest["failures"]],
            [(f"artists:tumblr:{post}", artists.TUMBLR_API) for post in sorted(self.TUMBLR)],
        )


JIMDO_HTML = '<a data-href="{lightbox}"><img alt="{caption}" data-orig-width="{w}" data-orig-height="{h}"></a>'
LIGHTBOX = "https://image.jimcdn.com/app/cms/image/transf/dimension=2048x2048:format=png/path/s1/image/{key}/version/1/image.png"


class JimdoTests(TempRoot):
    def collect(self, images, previous=()):
        html = "".join(JIMDO_HTML.format(**image) for image in images)
        manifest, jobs = {"sources": [], "failures": []}, []
        with patch.object(artists.requests, "get", FakeWeb({artists.JIMDO_URL: html})):
            artists.collect_jimdo(manifest, jobs, previous)
        return manifest, jobs

    def image(self, title, key):
        return {
            "lightbox": LIGHTBOX.format(key=key),
            "caption": f"【Rayark様 音楽ゲーム「Deemo」】楽曲「{title}」アートワーク",
            "w": 4,
            "h": 4,
        }

    def test_committed_records_keep_their_ids_and_file_names(self):
        committed = json.loads((ROOT / "data/sources/artists.json").read_text(encoding="utf-8"))
        records = [asset for asset in committed["assets"] if asset["source_id"] == "artists:jimdo:kolokolsan"]
        self.assertEqual(len(records), 5)
        images = [
            {
                "lightbox": r["advertised_lightbox_url"],
                "caption": r["source_caption"],
                "w": r["source_dimensions"][0],
                "h": r["source_dimensions"][1],
            }
            for r in records
        ]
        manifest, jobs = self.collect(images, committed["assets"])
        self.assertEqual(manifest["failures"], [])
        self.assertEqual(
            sorted((job["id"], job["stem"], job["download_url"]) for job in jobs),
            sorted((r["id"], Path(r["path"]).stem, r["download_url"]) for r in records),
        )

    def test_new_stems_are_unique_and_never_empty(self):
        manifest, jobs = self.collect(
            [
                self.image("月光", "i0000000000000001"),
                self.image("花の言葉", "i0000000000000002"),
                self.image("Glaciology!", "i0000000000000003"),
                self.image("glaciology", "i0000000000000004"),
            ]
        )
        self.assertEqual(manifest["failures"], [])
        self.assertEqual(
            [job["stem"] for job in jobs],
            [
                "jimdo-i0000000000000001",
                "jimdo-i0000000000000002",
                "glaciology-i0000000000000003",
                "glaciology-i0000000000000004",
            ],
        )
        self.assertEqual(len({job["id"] for job in jobs}), 4)
        self.assertTrue(all(job["id"].endswith(":" + job["stem"]) for job in jobs))

    def test_only_images_labelled_deemo_become_jobs(self):
        other = {
            **self.image("Other", "i0000000000000002"),
            "caption": "【Rayark様 音楽ゲーム「Cytus」】楽曲「Other」アートワーク",
        }
        manifest, jobs = self.collect([self.image("Glaciology", "i0000000000000001"), other])
        self.assertEqual(manifest["failures"], [])
        self.assertEqual([job["title"] for job in jobs], ["Glaciology"])

    def test_duplicate_image_fails_fast(self):
        manifest, jobs = self.collect([self.image("A", "i0000000000000001"), self.image("B", "i0000000000000001")])
        self.assertEqual(jobs, [])
        self.assertEqual(manifest["sources"][0]["status"], "failed")
        self.assertIn("Duplicate", manifest["failures"][0]["error"])

    def test_lightbox_must_be_a_transform_url_on_the_jimdo_host(self):
        for lightbox in (
            "https://evil.example/image.jimcdn.com/app/cms/image/transf/none/image/i0000000000000001/x.png",
            "https://evil.example\\@image.jimcdn.com/app/cms/image/transf/none/image/i0000000000000001/x.png",
            "https://image.jimcdn.com/app/other/image/i0000000000000001/version/1/x.png",
        ):
            image = {**self.image("A", "i0000000000000001"), "lightbox": lightbox}
            manifest, jobs = self.collect([image])
            self.assertEqual(jobs, [], lightbox)
            self.assertEqual(manifest["sources"][0]["status"], "failed")

    def test_duplicate_jobs_abort_before_downloading(self):
        job = {"id": "artists:x:1", "directory": "x", "stem": "one"}
        with self.assertRaises(SystemExit):
            artists.require_unique([job, dict(job)])
        with self.assertRaises(SystemExit):
            artists.require_unique([job, {**job, "id": "artists:x:2"}])


class JimdoRefetchTests(ArtistRunTests):
    """A Jimdo re-upload keeps its image id, so the canonical record keeps its asset id and file stem."""

    LIVE = "collect_jimdo"
    KEY = "i0000000000000001"

    def page(self, version):
        lightbox = LIGHTBOX.format(key=self.KEY).replace("/version/1/", f"/version/{version}/")
        html = JIMDO_HTML.format(
            lightbox=lightbox, caption="【Rayark様 音楽ゲーム「Deemo」】楽曲「Glaciology」アートワーク", w=4, h=4
        )
        return html, re.sub(r"/transf/[^/]+/", "/transf/none/", lightbox)

    def test_reupload_keeps_the_canonical_id_and_stem_on_a_cached_rerun(self):
        red, blue = png("red"), png("blue")
        html, first = self.page(1)
        web = FakeWeb({artists.JIMDO_URL: html, first: red})
        canonical = f"artists:jimdo:kolokolsan:glaciology-{self.KEY}"
        stem = f"assets/public/artists/kolokolsan/glaciology-{self.KEY}"
        self.assertEqual(self.run_main(web), 0)

        html, second = self.page(2)
        web.routes.update({artists.JIMDO_URL: html, second: blue})
        self.assertEqual(self.run_main(web), 0)
        reuploaded, assets = self.manifest()
        self.assertEqual(sorted(assets), [canonical, f"{canonical}:{sha(red)[:12]}"])
        self.assertEqual(
            (assets[canonical]["sha256"], assets[canonical]["path"]), (sha(blue), f"{stem}-{sha(blue)[:12]}.png")
        )
        self.assertEqual(assets[f"{canonical}:{sha(red)[:12]}"]["path"], f"{stem}.png")

        # The image id maps to the canonical record, never to the superseded version listed after it.
        web.requested.clear()
        self.assertEqual(self.run_main(web), 0)
        self.assertEqual(web.requested, [artists.JIMDO_URL])
        self.assertEqual(self.manifest()[0], reuploaded)


# --------------------------------------------------------------- fetch_archives

CAA_API = f"https://coverartarchive.org/release/{archives.CAA_MBID}"


def caa_image(image_id):
    return {
        "id": image_id,
        "types": ["Front"],
        "approved": True,
        "image": f"http://coverartarchive.org/release/{archives.CAA_MBID}/{image_id}.jpg",
    }


class ArchivesTests(TempRoot):
    def setUp(self):
        super().setUp()
        patcher = patch.object(archives, "ROOT", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)
        archives.reset()
        self.addCleanup(archives.reset)

    def run_main(self, web, steps=None):
        with (
            patch.object(archives, "session", lambda: web),
            patch.object(archives, "STEPS", archives.STEPS if steps is None else steps),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            return archives.main()

    def caa_step(self):
        return [step for step in archives.STEPS if step[1] == "cover-art-archive"]

    def caa_record(self, image_id, data):
        path = self.put(f"assets/public/archives/cover-art-archive/{image_id}.png", data)
        return {
            "id": f"archives:cover-art-archive:{image_id}",
            "source_id": "archives:cover-art-archive",
            "title": "scan",
            "kind": "reference",
            "page_url": "https://musicbrainz.org/x",
            "download_url": f"https://coverartarchive.org/release/{archives.CAA_MBID}/{image_id}.jpg",
            "path": path,
            "width": 4,
            "height": 4,
            "format": "PNG",
            "bytes": len(data),
            "sha256": sha(data),
            "fetched_at": "2026-01-01T00:00:00+00:00",
            "game": "DEEMO",
        }

    def test_offline_run_attributes_failures_and_exits_nonzero(self):
        old = png("red")
        self.write_manifest(
            "archives",
            {
                "schema_version": 1,
                "sources": [
                    {
                        "id": "archives:cover-art-archive",
                        "name": "CAA",
                        "url": "https://musicbrainz.org/x",
                        "status": "fetched",
                        "notes": "",
                    }
                ],
                "assets": [
                    self.caa_record(11, old),
                    {**self.caa_record(12, png("green")), "upstream_status": "removed"},
                ],
                "failures": [],
            },
        )
        self.assertEqual(self.run_main(FakeWeb()), 1)
        manifest = self.read_manifest("archives")
        sources = {row["id"]: row for row in manifest["sources"]}
        self.assertTrue(manifest["failures"])
        for failure in manifest["failures"]:
            self.assertIn(failure["source_id"], sources)
            self.assertTrue(failure["url"].startswith("https://"), failure)
        self.assertIn(
            ("archives:cover-art-archive", CAA_API), [(f["source_id"], f["url"]) for f in manifest["failures"]]
        )
        for sid in (
            "cover-art-archive",
            "rayarkmusic-tumblr",
            "kitsunefreak-cleaned",
            "official-deemo",
            "deemo-exhibition",
            "rayark-brand-assets",
        ):
            self.assertEqual(sources[f"archives:{sid}"]["status"], "failed", sid)
        self.assertEqual(sources["archives:steam-reborn"]["access_status"], "request_failed")
        self.assertEqual(
            manifest["failures"],
            sorted(manifest["failures"], key=lambda f: (f["source_id"], f.get("asset_id", ""), f["url"], f["error"])),
        )
        kept = manifest["assets"]
        # A record already marked removed stays removed when its source fails.
        self.assertEqual(
            [(a["id"], a["upstream_status"]) for a in kept],
            [("archives:cover-art-archive:11", "fetch_failed"), ("archives:cover-art-archive:12", "removed")],
        )
        self.assertEqual((self.root / kept[0]["path"]).read_bytes(), old)
        self.assertNotIn("retained unchanged", sources["archives:kitsunefreak-cleaned"]["notes"])

    def test_unexpected_step_error_is_filed_under_an_existing_source(self):
        class Broken:
            def get(self, url, **kwargs):
                raise RuntimeError(f"unexpected: {url}")  # not a RequestException, so check_entry lets it escape

        self.assertEqual(self.run_main(Broken()), 1)
        manifest = self.read_manifest("archives")
        sources = {row["id"] for row in manifest["sources"]}
        for failure in manifest["failures"]:
            self.assertIn(failure["source_id"], sources)
            self.assertTrue(failure["url"], failure)
        self.assertIn(
            ("archives:internet-archive-202606", "https://archive.org/details/deemo_ost-_202606"),
            [(f["source_id"], f["url"]) for f in manifest["failures"]],
        )
        with contextlib.redirect_stdout(io.StringIO()):
            archives.verify()

    def test_partial_source_and_removed_record(self):
        web = FakeWeb(
            {
                CAA_API: json.dumps({"images": [caa_image(11), caa_image(12)]}),
                f"https://coverartarchive.org/release/{archives.CAA_MBID}/11.jpg": png("red"),
            }
        )
        self.assertEqual(self.run_main(web, self.caa_step()), 1)
        source = self.read_manifest("archives")["sources"][0]
        self.assertEqual((source["status"], source["assets_downloaded"]), ("partial", 1))
        failure = self.read_manifest("archives")["failures"][0]
        self.assertEqual(failure["asset_id"], "archives:cover-art-archive:12")

        old = png("green")
        self.write_manifest(
            "archives", {"schema_version": 1, "sources": [], "assets": [self.caa_record(13, old)], "failures": []}
        )
        web.routes[f"https://coverartarchive.org/release/{archives.CAA_MBID}/12.jpg"] = png("blue")
        archives.reset()
        self.assertEqual(self.run_main(web, self.caa_step()), 0)
        assets = {a["id"]: a for a in self.read_manifest("archives")["assets"]}
        self.assertEqual(assets["archives:cover-art-archive:13"]["upstream_status"], "removed")
        self.assertNotIn("upstream_status", assets["archives:cover-art-archive:11"])

    def test_record_of_an_unconfigured_source_keeps_its_source_row(self):
        retired = {
            "id": "archives:retired",
            "name": "Retired",
            "url": "https://deemo.com/old",
            "status": "fetched",
            "notes": "",
        }
        record = {**self.caa_record(11, png("red")), "id": "archives:retired:11", "source_id": retired["id"]}
        self.write_manifest("archives", {"schema_version": 1, "sources": [retired], "assets": [record], "failures": []})
        self.assertEqual(self.run_main(FakeWeb({CAA_API: json.dumps({"images": []})}), self.caa_step()), 0)
        manifest = self.read_manifest("archives")
        self.assertIn(retired, manifest["sources"])
        self.assertEqual([(a["id"], a["upstream_status"]) for a in manifest["assets"]], [(record["id"], "removed")])
        with contextlib.redirect_stdout(io.StringIO()):
            archives.verify()

    def test_lost_file_is_refetched_without_a_superseded_record(self):
        url = f"https://coverartarchive.org/release/{archives.CAA_MBID}/11.jpg"
        record = self.caa_record(11, png("red"))
        (self.root / record["path"]).unlink()  # the archived file is missing from the checkout
        self.write_manifest("archives", {"schema_version": 1, "sources": [], "assets": [record], "failures": []})
        web = FakeWeb({CAA_API: json.dumps({"images": [caa_image(11)]}), url: png("blue")})
        self.assertEqual(self.run_main(web, self.caa_step()), 0)
        self.assertEqual(
            [(a["id"], a["path"], a["sha256"]) for a in self.read_manifest("archives")["assets"]],
            [(record["id"], record["path"], sha(png("blue")))],
        )
        with contextlib.redirect_stdout(io.StringIO()):
            archives.verify()

        # Green replaces blue, so blue is kept as superseded at 11.png. When 11.png is then lost and
        # upstream serves red, red takes that path and the blue record, whose bytes are gone, is dropped.
        web.routes[url] = png("green")
        archives.reset()
        self.assertEqual(self.run_main(web, self.caa_step()), 0)
        (self.root / record["path"]).unlink()
        web.routes[url] = png("red")
        archives.reset()
        self.assertEqual(self.run_main(web, self.caa_step()), 0)
        green = f"assets/public/archives/cover-art-archive/11-{sha(png('green'))[:12]}.png"
        self.assertEqual(
            sorted((a["id"], a["path"], a["sha256"]) for a in self.read_manifest("archives")["assets"]),
            [
                (record["id"], record["path"], sha(png("red"))),
                (f"{record['id']}:{sha(png('green'))[:12]}", green, sha(png("green"))),
            ],
        )
        with contextlib.redirect_stdout(io.StringIO()):
            archives.verify()

        # 11.png is lost once more and upstream reverts to green, which is already stored beside it.
        # The canonical record moves onto that copy rather than a second one at 11.png, and the red
        # record stays listed as superseded: --verify reports its missing file until it is restored.
        (self.root / record["path"]).unlink()
        web.routes[url] = png("green")
        archives.reset()
        self.assertEqual(self.run_main(web, self.caa_step()), 0)
        assets = self.read_manifest("archives")["assets"]
        self.assertEqual(
            sorted((a["id"], a["path"], a.get("upstream_status")) for a in assets),
            [(record["id"], green, None), (f"{record['id']}:{sha(png('red'))[:12]}", record["path"], "superseded")],
        )
        self.assertFalse((self.root / record["path"]).exists(), "a second copy of green was written")
        with self.assertRaises(FileNotFoundError), contextlib.redirect_stdout(io.StringIO()):
            archives.verify()
        self.put(record["path"], png("red"))  # restored from git
        self.assertEqual({a["path"] for a in assets}, self.archived_files(), "an archived file is no longer referenced")
        with contextlib.redirect_stdout(io.StringIO()):
            archives.verify()

    def test_lost_superseded_file_leaves_the_canonical_record_on_its_copy(self):
        url = f"https://coverartarchive.org/release/{archives.CAA_MBID}/11.jpg"
        record = self.caa_record(11, png("red"))
        self.write_manifest("archives", {"schema_version": 1, "sources": [], "assets": [record], "failures": []})
        web = FakeWeb({CAA_API: json.dumps({"images": [caa_image(11)]}), url: png("blue")})
        self.assertEqual(self.run_main(web, self.caa_step()), 0)
        before = self.read_manifest("archives")["assets"]
        self.assertEqual(
            sorted((a["id"], a["path"]) for a in before),
            [
                (record["id"], f"assets/public/archives/cover-art-archive/11-{sha(png('blue'))[:12]}.png"),
                (f"{record['id']}:{sha(png('red'))[:12]}", record["path"]),
            ],
        )

        # The superseded red file is lost and upstream still serves blue: nothing moves, so no copy is
        # left without a record, and --verify reports the lost file until it is restored.
        (self.root / record["path"]).unlink()
        archives.reset()
        self.assertEqual(self.run_main(web, self.caa_step()), 0)
        self.assertEqual(self.read_manifest("archives")["assets"], before)
        self.assertFalse((self.root / record["path"]).exists(), "a second copy of blue was written")
        with self.assertRaises(FileNotFoundError), contextlib.redirect_stdout(io.StringIO()):
            archives.verify()
        self.put(record["path"], png("red"))  # restored from git
        self.assertEqual({a["path"] for a in before}, self.archived_files(), "an archived file is no longer referenced")
        with contextlib.redirect_stdout(io.StringIO()):
            archives.verify()

    def test_reupload_supersedes_previous_version(self):
        old, new = png("red"), png("blue")
        self.write_manifest(
            "archives", {"schema_version": 1, "sources": [], "assets": [self.caa_record(11, old)], "failures": []}
        )
        web = FakeWeb(
            {
                CAA_API: json.dumps({"images": [caa_image(11)]}),
                f"https://coverartarchive.org/release/{archives.CAA_MBID}/11.jpg": new,
            }
        )
        self.assertEqual(self.run_main(web, self.caa_step()), 0)
        assets = {a["id"]: a for a in self.read_manifest("archives")["assets"]}
        canonical = assets["archives:cover-art-archive:11"]
        self.assertEqual(canonical["path"], f"assets/public/archives/cover-art-archive/11-{sha(new)[:12]}.png")
        superseded = assets[f"archives:cover-art-archive:11:{sha(old)[:12]}"]
        self.assertEqual(
            (superseded["upstream_status"], superseded["superseded_by"], superseded["path"]),
            ("superseded", "archives:cover-art-archive:11", "assets/public/archives/cover-art-archive/11.png"),
        )
        self.assertEqual((self.root / superseded["path"]).read_bytes(), old)

        # Upstream reverts to the old bytes: they are canonical again and listed once.
        web.routes[f"https://coverartarchive.org/release/{archives.CAA_MBID}/11.jpg"] = old
        archives.reset()
        self.assertEqual(self.run_main(web, self.caa_step()), 0)
        assets = {a["id"]: a for a in self.read_manifest("archives")["assets"]}
        self.assertEqual(
            sorted(assets), ["archives:cover-art-archive:11", f"archives:cover-art-archive:11:{sha(new)[:12]}"]
        )
        self.assertEqual(
            (assets["archives:cover-art-archive:11"]["sha256"], assets["archives:cover-art-archive:11"]["path"]),
            (sha(old), "assets/public/archives/cover-art-archive/11.png"),
        )
        self.assertEqual(
            assets[f"archives:cover-art-archive:11:{sha(new)[:12]}"]["superseded_by"], "archives:cover-art-archive:11"
        )

    def test_manifest_is_written_once_and_never_on_interrupt(self):
        path = self.write_manifest("archives", {"schema_version": 1, "sources": [], "assets": [], "failures": []})
        before = path.read_bytes()
        image = "https://deemo.com/a.png"
        web = FakeWeb({image: png("red")})

        def first():
            archives.source("x", "X", "https://deemo.com/", "fetched", "")
            archives.download("x", "a", "A", "https://deemo.com/", image, "illustration", hosts=archives.OFFICIAL_HOSTS)

        def second():
            archives.source("y", "Y", "https://deemo.com/", "fetched", "")

        def interrupted():
            raise KeyboardInterrupt

        # The first step completes and adds a source and an asset; the interrupt in the second leaves the manifest as it was.
        with self.assertRaises(KeyboardInterrupt):
            self.run_main(web, [(first, "x", "https://deemo.com/"), (interrupted, "y", "https://deemo.com/")])
        self.assertEqual(path.read_bytes(), before)
        archives.reset()
        writes = []
        original = archives.write_json
        with patch.object(archives, "write_json", lambda *args: (writes.append(args[0]), original(*args))):
            self.assertEqual(
                self.run_main(web, [(first, "x", "https://deemo.com/"), (second, "y", "https://deemo.com/")]), 0
            )
        self.assertEqual(writes, [path])
        self.assertEqual([asset["id"] for asset in self.read_manifest("archives")["assets"]], ["archives:x:a"])

        # A run killed before the rename leaves the complete previous manifest and no temporary file.
        current = path.read_bytes()
        with patch.object(archives.os, "replace", side_effect=OSError("killed")), self.assertRaises(OSError):
            archives.write_json(path, {"partial": True})
        self.assertEqual(path.read_bytes(), current)
        self.assertEqual(list(self.root.glob("data/sources/.*")), [])

    def test_verify_checks_failure_sources_and_superseded_by(self):
        record = self.caa_record(11, png("red"))
        source = {
            "id": "archives:cover-art-archive",
            "name": "CAA",
            "url": "https://musicbrainz.org/x",
            "status": "partial",
            "notes": "",
        }
        version = {
            **record,
            "id": record["id"] + ":0123456789ab",
            "upstream_status": "superseded",
            "superseded_by": record["id"],
        }
        good = {
            "schema_version": 1,
            "sources": [source],
            "assets": [record, version],
            "failures": [{"source_id": source["id"], "url": CAA_API, "error": "offline"}],
        }
        self.write_manifest("archives", good)
        with contextlib.redirect_stdout(io.StringIO()):
            archives.verify()
        for bad in (
            {**good, "failures": [{"source_id": "archives:catalog", "url": CAA_API, "error": "offline"}]},
            {**good, "failures": [{"source_id": source["id"], "url": "", "error": "offline"}]},
            {**good, "assets": [record, {**version, "superseded_by": "archives:cover-art-archive:12"}]},
        ):
            self.write_manifest("archives", bad)
            with self.assertRaises(AssertionError), contextlib.redirect_stdout(io.StringIO()):
                archives.verify()
        # The recorded file itself: its byte count, SHA-256, dimensions and format.
        for change in (
            {"bytes": record["bytes"] + 1},
            {"sha256": sha(png("blue"))},
            {"width": 5},
            {"height": 3},
            {"format": "JPEG"},
        ):
            self.write_manifest("archives", {**good, "assets": [{**record, **change}, version]})
            with (
                self.subTest(change),
                self.assertRaises(AssertionError),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                archives.verify()

    def test_an_image_that_fails_verification_is_not_archived(self):
        # Its IDAT checksum is wrong: the image decodes, so only verify() rejects it.
        url, data = "https://deemo.com/img/index_pic.png", corrupt_chunk_png()
        with patch.object(archives, "session", return_value=FakeWeb({url: data})):
            row = archives.download(
                "official-deemo", "index_pic", "T", "https://deemo.com/", url, "illustration", hosts=("deemo.com",)
            )
        self.assertIsNone(row)
        failures = archives.MANIFEST["failures"]
        self.assertEqual([(f["asset_id"], f["url"]) for f in failures], [("archives:official-deemo:index_pic", url)])
        self.assertIn("broken PNG", failures[0]["error"])
        self.assertEqual(self.archived_files(), set())
        source = {
            "id": "archives:cover-art-archive",
            "name": "CAA",
            "url": "https://musicbrainz.org/x",
            "status": "fetched",
        }
        record = self.caa_record(11, data)
        self.write_manifest("archives", {"schema_version": 1, "sources": [source], "assets": [record], "failures": []})
        with self.assertRaisesRegex(SyntaxError, "broken PNG"), contextlib.redirect_stdout(io.StringIO()):
            archives.verify()

    def test_an_image_that_does_not_decode_completely_is_not_archived(self):
        source = {"id": "archives:official-deemo", "name": "Official", "url": "https://deemo.com/", "status": "partial"}
        for fmt in ("JPEG", "GIF"):
            with self.subTest(fmt=fmt):
                archives.reset()
                url, cut = f"https://deemo.com/img/index_pic.{fmt.lower()}", truncated(fmt)
                with patch.object(archives, "session", return_value=FakeWeb({url: cut})):
                    row = archives.download(
                        "official-deemo",
                        "index_pic",
                        "T",
                        "https://deemo.com/",
                        url,
                        "illustration",
                        hosts=("deemo.com",),
                    )
                self.assertIsNone(row)
                failures = archives.MANIFEST["failures"]
                self.assertEqual(
                    [(f["asset_id"], f["url"]) for f in failures], [("archives:official-deemo:index_pic", url)]
                )
                self.assertIn("truncated", failures[0]["error"])
                self.assertEqual(self.archived_files(), set())

                # --verify decodes every recorded image completely as well.
                width, height = NOISE_SIZE
                record = {
                    **self.caa_record(11, cut),
                    "source_id": source["id"],
                    "format": fmt,
                    "width": width,
                    "height": height,
                }
                self.write_manifest(
                    "archives", {"schema_version": 1, "sources": [source], "assets": [record], "failures": []}
                )
                with self.assertRaisesRegex(OSError, "truncated"), contextlib.redirect_stdout(io.StringIO()):
                    archives.verify()
                (self.root / record["path"]).unlink()

    def test_an_eps_is_refused_before_ghostscript_sees_it(self):
        buffer = io.BytesIO()
        Image.new("RGB", (4, 4)).save(buffer, "EPS")
        eps, url = buffer.getvalue(), "https://deemo.com/img/index_pic.png"
        with (
            patch("PIL.EpsImagePlugin.Ghostscript") as ghostscript,
            patch.object(archives, "session", return_value=FakeWeb({url: eps})),
        ):
            archives.reset()
            archives.download("official-deemo", "x", "T", "https://deemo.com/", url, "illustration", ("deemo.com",))
            with self.assertRaisesRegex(ValueError, "EPS"):
                artists.save_asset({"id": "artists:x", "directory": "x", "stem": "x"}, eps, "", {})
        self.assertIn("EPS", archives.MANIFEST["failures"][0]["error"])
        ghostscript.assert_not_called()

    def test_cover_filter_checks_hostnames(self):
        html = "".join(
            f'<img src="{src}">'
            for src in (
                "https://64.media.tumblr.com/tumblr_x_cover.jpg",
                "https://attacker.example/x?media.tumblr.com/_cover.png",
                "http://169.254.169.254/latest/media.tumblr.com/_cover.png",
                "https://media.tumblr.com.attacker.example/a_cover.png",
                "https://attacker.example\\@64.media.tumblr.com/tumblr_y_cover.png",
                "https://64.media.tumblr.com/tumblr_x_1280.jpg",
            )
        )
        self.assertEqual(archives.post_covers(html, {}), ["https://64.media.tumblr.com/tumblr_x_cover.jpg"])

    def test_get_checks_every_redirect_hop(self):
        start = "https://coverartarchive.org/release/x/1.jpg"
        web = FakeWeb(
            {
                start: (307, b"", {"Location": "https://archive.org/download/x/1.jpg"}),
                # A relative Location is resolved against the hop that sent it.
                "https://archive.org/download/x/1.jpg": (302, b"", {"Location": "/items/x/1.jpg"}),
                "https://archive.org/items/x/1.jpg": (302, b"", {"Location": "https://ia800.us.archive.org/1.jpg"}),
                "https://ia800.us.archive.org/1.jpg": png("red"),
            }
        )
        with patch.object(archives, "session", lambda: web):
            self.assertEqual(archives.get(start, archives.CAA_HOSTS).url, "https://ia800.us.archive.org/1.jpg")
            self.assertEqual(
                web.requested,
                [
                    start,
                    "https://archive.org/download/x/1.jpg",
                    "https://archive.org/items/x/1.jpg",
                    "https://ia800.us.archive.org/1.jpg",
                ],
            )
            for location in (
                "https://attacker.example/1.jpg",
                "http://archive.org/1.jpg",
                "http://169.254.169.254/",
                "https://attacker.example\\@archive.org/1.jpg",
            ):
                web.routes[start] = (302, b"", {"Location": location})
                web.requested.clear()
                with self.assertRaisesRegex(ValueError, "expected hosts"):
                    archives.get(start, archives.CAA_HOSTS)
                self.assertEqual(web.requested, [start])
            with self.assertRaisesRegex(ValueError, "expected hosts"):
                archives.get("https://evil.example/?coverartarchive.org", archives.CAA_HOSTS)

    def test_kitsunefreak_note_matches_the_result(self):
        url = "https://kitsunefreak.tumblr.com/api/read/json?tagged=my%20edit&num=50&start=0"
        empty = "var tumblr_api_read = " + json.dumps({"posts": [], "posts-total": 0}) + ";"
        with patch.object(archives, "session", lambda: FakeWeb({url: empty})):
            archives.tumblr_cleaned()
        row = archives.MANIFEST["sources"][0]
        self.assertNotIn("retained unchanged", row["notes"])
        self.assertIn("no images were retained", row["notes"])
        archives.reset()
        post = {
            "id": 5,
            "url": "https://kitsunefreak.tumblr.com/post/5",
            "tags": ["deemo"],
            "photo-caption": "Edit",
            "photo-url-1280": "https://64.media.tumblr.com/5_1280.png",
        }
        one = "var tumblr_api_read = " + json.dumps({"posts": [post], "posts-total": 1}) + ";"
        with patch.object(archives, "session", lambda: FakeWeb({url: one, post["photo-url-1280"]: png("red")})):
            archives.tumblr_cleaned()
        self.assertIn("retained unchanged", archives.MANIFEST["sources"][0]["notes"])


MIRROR = "https://rayarkmusic.tumblr.com"
MIRROR_API = f"{MIRROR}/api/read/json?tagged=Deemo%20Songs&num=50&start=0"
COVER_OK = "https://64.media.tumblr.com/a/tumblr_77_cover.png"
COVER_MOVED = "https://64.media.tumblr.com/b/tumblr_77b_cover.png"
IA_METADATA = "https://archive.org/metadata/deemo_ost-_202606"
EXHIBITION_PDF = "https://rayark.promo/deemo_exhibition_en.pdf"
BRAND_PDF = "https://rayark.promo/rayark_site/RAYARK_GameBrandAssets.pdf"


class ArchiveSiteTests(TempRoot):
    """tumblr_mirror, official and the Internet Archive lookup succeed offline, and off-host bait in
    the pages, the API data or a redirect is never requested."""

    def setUp(self):
        super().setUp()
        patcher = patch.object(archives, "ROOT", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)
        archives.reset()
        self.addCleanup(archives.reset)

    def run_steps(self, web, *names):
        steps = [step for step in archives.STEPS if step[0].__name__ in names]
        self.assertEqual(len(steps), len(names))
        with (
            patch.object(archives, "session", lambda: web),
            patch.object(archives, "STEPS", steps),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            code = archives.main()
            archives.verify()
        self.assertEqual(
            [url for url in web.requested if "attacker.example" in url], [], "an off-host URL was requested"
        )
        return code, self.read_manifest("archives")

    def web(self):
        posts = [
            {"id": "77", "url-with-slug": f"{MIRROR}/post/77/song", "id3-title": "Song", "tags": ["deemo"]},
            {"id": "78", "url-with-slug": "https://attacker.example/post/78", "id3-title": "Bait"},
        ]
        return FakeWeb(
            {
                f"{MIRROR}/deemo": f'<a href="{MIRROR}/tagged/Deemo%20Songs">DEEMO</a><a href="{MIRROR}/tagged/Miscellaneous">misc</a>',
                MIRROR_API: "var tumblr_api_read = " + json.dumps({"posts": posts, "posts-total": 2}) + ";",
                # The off-host cover comes first, so letting it through would also renumber the real covers.
                f"{MIRROR}/post/77/song": f'<img src="https://attacker.example/tumblr_x_cover.png"><img src="{COVER_OK}"><img src="{COVER_MOVED}">',
                COVER_OK: png("red"),
                COVER_MOVED: (302, b"", {"Location": "https://attacker.example/tumblr_77b_cover.png"}),
                "https://deemo.com/": '<img src="/img/index_pic.png"><img src="https://attacker.example/about_pic.png"><img src="/img/logo.png">',
                "https://deemo.com/img/index_pic.png": (
                    301,
                    b"",
                    {"Location": "https://www.deemo.com/img/index_pic.png"},
                ),
                "https://www.deemo.com/img/index_pic.png": png("green"),
                EXHIBITION_PDF: b"%PDF-1.4 exhibition",
                BRAND_PDF: b"%PDF-1.4 brand assets",
                IA_METADATA: json.dumps({"files": [{"format": "Flac"}, {"format": "PNG"}, {"format": "PNG"}]}),
            }
        )

    def test_pages_images_and_pdfs_come_only_from_their_hosts(self):
        code, manifest = self.run_steps(self.web(), "tumblr_mirror", "official", "catalog")
        self.assertEqual(code, 1)
        assets = {asset["id"]: asset for asset in manifest["assets"]}
        self.assertEqual(
            sorted(assets),
            [
                "archives:deemo-exhibition:deemo-exhibition",
                "archives:official-deemo:index_pic",
                "archives:rayark-brand-assets:rayark-brand-assets",
                "archives:rayarkmusic-tumblr:77-1",
            ],
        )
        self.assertEqual(assets["archives:rayarkmusic-tumblr:77-1"]["resolved_url"], COVER_OK)
        self.assertEqual(
            assets["archives:official-deemo:index_pic"]["resolved_url"], "https://www.deemo.com/img/index_pic.png"
        )
        self.assertEqual(assets["archives:deemo-exhibition:deemo-exhibition"]["format"], "PDF")
        self.assertEqual(
            sorted((f["source_id"], f.get("asset_id", ""), f["url"]) for f in manifest["failures"]),
            [
                (
                    "archives:official-deemo",
                    "archives:official-deemo:about_pic",
                    "https://attacker.example/about_pic.png",
                ),
                ("archives:rayarkmusic-tumblr", "", "https://attacker.example/post/78"),
                ("archives:rayarkmusic-tumblr", "archives:rayarkmusic-tumblr:77-2", COVER_MOVED),
            ],
        )
        ia = next(row for row in manifest["sources"] if row["id"] == "archives:internet-archive-202606")
        self.assertEqual(ia["file_formats"], {"Flac": 1, "PNG": 2})

    def test_two_official_images_with_one_name_are_both_refused(self):
        # Both would be archives:official-deemo:index_pic: neither is downloaded, and the archived record is kept.
        web, base = self.web(), "https://deemo.com/res/img"
        web.routes.update(
            {
                "https://deemo.com/": f'<img src="{base}/index_pic.png"><img src="{base}/sp/index_pic.png"><img src="{base}/about_pic.png">',
                f"{base}/index_pic.png": png("red"),
                f"{base}/sp/index_pic.png": png("blue"),
                f"{base}/about_pic.png": png("green"),
            }
        )
        data, sid = png("white"), "official-deemo"
        previous = {
            "id": f"archives:{sid}:index_pic",
            "source_id": f"archives:{sid}",
            "title": "index_pic",
            "kind": "illustration",
            "page_url": "https://deemo.com/",
            "download_url": f"{base}/index_pic.png",
            "path": self.put(f"assets/public/archives/{sid}/index_pic.png", data),
            "width": 4,
            "height": 4,
            "format": "PNG",
            "bytes": len(data),
            "sha256": sha(data),
            "fetched_at": "2026-01-01T00:00:00+00:00",
            "game": "DEEMO",
        }
        self.write_manifest("archives", {"schema_version": 1, "sources": [], "assets": [previous], "failures": []})
        code, manifest = self.run_steps(web, "official")
        self.assertEqual(code, 1)
        self.assertEqual(
            [(f["asset_id"], f["url"]) for f in manifest["failures"]],
            [(previous["id"], f"{base}/index_pic.png"), (previous["id"], f"{base}/sp/index_pic.png")],
        )
        self.assertTrue(all("Duplicate image name" in f["error"] for f in manifest["failures"]), manifest["failures"])
        assets = {asset["id"]: asset for asset in manifest["assets"]}
        self.assertEqual(assets[previous["id"]], {**previous, "upstream_status": "fetch_failed"})
        self.assertEqual(assets[f"archives:{sid}:about_pic"]["sha256"], sha(png("green")))
        self.assertEqual({asset["path"] for asset in assets.values()}, self.archived_files())
        status = {row["id"]: row["status"] for row in manifest["sources"]}
        self.assertEqual(status[f"archives:{sid}"], "partial")

    def test_redirects_off_the_official_and_archive_hosts_are_refused(self):
        web = self.web()
        web.routes["https://deemo.com/"] = (302, b"", {"Location": "https://attacker.example/"})
        web.routes[IA_METADATA] = (302, b"", {"Location": "https://attacker.example/metadata"})
        code, manifest = self.run_steps(web, "official", "catalog")
        self.assertEqual(code, 1)
        failures = [(f["source_id"], f["url"]) for f in manifest["failures"]]
        self.assertIn(("archives:official-deemo", "https://deemo.com/"), failures)
        self.assertIn(("archives:internet-archive-202606", IA_METADATA), failures)
        # The reference PDFs do not depend on the website page.
        self.assertEqual(
            sorted(asset["id"] for asset in manifest["assets"]),
            ["archives:deemo-exhibition:deemo-exhibition", "archives:rayark-brand-assets:rayark-brand-assets"],
        )

    def test_a_final_server_error_fails_the_page_instead_of_reading_it_as_empty(self):
        # The session hands back the last 429/5xx after its retries, so get() must raise on it;
        # otherwise an empty error page would mark every archived record of the page "removed".
        web = self.web()
        previous = []
        for sid, key, page, color in (
            ("official-deemo", "index_pic", "https://deemo.com/", "green"),
            ("rayarkmusic-tumblr", "77-1", f"{MIRROR}/deemo", "red"),
        ):
            web.routes[page] = (503, b"", {})
            data = png(color)
            previous.append(
                {
                    "id": f"archives:{sid}:{key}",
                    "source_id": f"archives:{sid}",
                    "title": key,
                    "kind": "illustration",
                    "page_url": page,
                    "download_url": f"{page}{key}.png",
                    "path": self.put(f"assets/public/archives/{sid}/{key}.png", data),
                    "width": 4,
                    "height": 4,
                    "format": "PNG",
                    "bytes": len(data),
                    "sha256": sha(data),
                    "fetched_at": "2026-01-01T00:00:00+00:00",
                    "game": "DEEMO",
                }
            )
        self.write_manifest("archives", {"schema_version": 1, "sources": [], "assets": previous, "failures": []})
        code, manifest = self.run_steps(web, "tumblr_mirror", "official")
        self.assertEqual(code, 1)
        assets = {asset["id"]: asset for asset in manifest["assets"]}
        self.assertEqual(
            [assets[row["id"]].get("upstream_status") for row in previous], ["fetch_failed", "fetch_failed"]
        )
        self.assertEqual(
            [(f["source_id"], f["url"]) for f in manifest["failures"]],
            [("archives:official-deemo", "https://deemo.com/"), ("archives:rayarkmusic-tumblr", f"{MIRROR}/deemo")],
        )
        self.assertTrue(all("503" in f["error"] for f in manifest["failures"]), manifest["failures"])
        status = {row["id"]: row["status"] for row in manifest["sources"]}
        self.assertEqual(
            (status["archives:official-deemo"], status["archives:rayarkmusic-tumblr"]), ("failed", "failed")
        )

    def test_get_raises_after_max_redirects(self):
        page = f"{MIRROR}/deemo"
        web = FakeWeb({page: (302, b"", {"Location": page})})
        with (
            patch.object(archives, "session", return_value=web),
            self.assertRaisesRegex(ValueError, "Too many redirects"),
        ):
            archives.get(page, archives.TUMBLR_HOSTS)
        self.assertEqual(web.requested, [page] * (archives.MAX_REDIRECTS + 1))

    def test_a_redirect_loop_fails_the_page_instead_of_reading_it_as_empty(self):
        # Were get() to return the last 3xx, the mirror page would be read as listing no tags and every archived
        # repost would be marked "removed", with exit status 0.
        page, data, sid = f"{MIRROR}/deemo", png("red"), "rayarkmusic-tumblr"
        previous = {
            "id": f"archives:{sid}:77-1",
            "source_id": f"archives:{sid}",
            "title": "Song",
            "kind": "song_art",
            "page_url": f"{MIRROR}/post/77/song",
            "download_url": COVER_OK,
            "path": self.put(f"assets/public/archives/{sid}/77-1.png", data),
            "width": 4,
            "height": 4,
            "format": "PNG",
            "bytes": len(data),
            "sha256": sha(data),
            "fetched_at": "2026-01-01T00:00:00+00:00",
            "game": "DEEMO",
        }
        self.write_manifest("archives", {"schema_version": 1, "sources": [], "assets": [previous], "failures": []})
        web = self.web()
        web.routes[page] = (302, b"", {"Location": page})
        code, manifest = self.run_steps(web, "tumblr_mirror")
        self.assertEqual(code, 1)
        self.assertEqual([(f["source_id"], f["url"]) for f in manifest["failures"]], [(f"archives:{sid}", page)])
        self.assertIn("Too many redirects", manifest["failures"][0]["error"])
        self.assertEqual(
            [(a["id"], a.get("upstream_status")) for a in manifest["assets"]], [(previous["id"], "fetch_failed")]
        )
        self.assertEqual({row["id"]: row["status"] for row in manifest["sources"]}, {f"archives:{sid}": "failed"})

    def test_a_mirror_page_without_tag_links_is_a_failure(self):
        # Tumblr redirects a blog hidden from logged-out visitors to its login page, which answers 200.
        page, login = f"{MIRROR}/deemo", "https://www.tumblr.com/login_required/rayarkmusic"
        web = self.web()
        web.routes.update({page: (302, b"", {"Location": login}), login: "<title>Tumblr</title>"})
        code, manifest = self.run_steps(web, "tumblr_mirror")
        self.assertEqual(code, 1)
        self.assertEqual(
            [(f["source_id"], f["url"]) for f in manifest["failures"]], [("archives:rayarkmusic-tumblr", page)]
        )
        self.assertEqual([row["status"] for row in manifest["sources"]], ["failed"])


class ConnectionHostTests(unittest.TestCase):
    """The allow-list must judge the host requests really connects to, read here from the real HTTPAdapter."""

    HOSTS = ("media.tumblr.com",)
    REFUSED = (
        "https://attacker.example\\@64.media.tumblr.com/x_cover.png",
        "https://64.media.tumblr.com\\.attacker.example/x_cover.png",
        "https://64.media.tumblr.com@attacker.example/x_cover.png",
        "https://user:secret@64.media.tumblr.com/x_cover.png",
        "https://64.media.tumblr.com%2eattacker.example/x_cover.png",
        "https://64.media.tumblr.com:8443/x_cover.png",
        "https://xmedia.tumblr.com/x_cover.png",
        "https:///x_cover.png",
    )
    ACCEPTED = (
        "https://64.media.tumblr.com/x_cover.png",
        "HTTPS://64.MEDIA.TUMBLR.COM./x_cover.png",
        "https://64.media.tumblr.com#@attacker.example/",
        "https://64.media.tumblr.com?@attacker.example/",
    )

    def setUp(self):
        self.addCleanup(lambda: hasattr(archives.LOCAL, "session") and delattr(archives.LOCAL, "session"))

    def connection_hosts(self, call):
        hosts = []

        def send(adapter, request, **kwargs):
            hosts.append(adapter.build_connection_pool_key_attributes(request, True, None)[0]["host"])
            raise requests.ConnectionError("offline test")

        with (
            patch.object(requests.adapters.HTTPAdapter, "send", send),
            contextlib.suppress(ValueError, requests.ConnectionError),
        ):
            call()
        return hosts

    def test_only_allowed_connection_hosts_are_contacted(self):
        fetches = {
            "archives.get": lambda url: archives.get(url, self.HOSTS),
            "artists.get_within": lambda url: artists.get_within(url, {}, self.HOSTS),
        }
        for name, fetch in fetches.items():
            for module in (archives, artists):
                for url in self.REFUSED:
                    self.assertFalse(module.host_allowed(url, self.HOSTS), (module.__name__, url))
                for url in self.ACCEPTED:
                    self.assertTrue(module.host_allowed(url, self.HOSTS), (module.__name__, url))
            for url in self.REFUSED:
                self.assertEqual(self.connection_hosts(functools.partial(fetch, url)), [], (name, url))
            for url in self.ACCEPTED:
                hosts = self.connection_hosts(functools.partial(fetch, url))
                self.assertEqual([host.rstrip(".") for host in hosts], ["64.media.tumblr.com"], (name, url))

    def test_hosts_match_whole_labels_over_https_only(self):
        for module in (archives, artists):
            self.assertFalse(module.host_allowed("https://evilarchive.org/x", ("archive.org",)), module.__name__)
            self.assertTrue(module.host_allowed("https://ia800.us.archive.org/x", ("archive.org",)), module.__name__)
            self.assertFalse(
                module.host_allowed("http://i.pximg.net/img-original/1_p0.png", ("i.pximg.net",)), module.__name__
            )

    def test_only_the_scheme_is_upgraded_to_https(self):
        self.assertEqual(archives.https("http://deemo.com/a.png"), "https://deemo.com/a.png")
        for url in ("https://deemo.com/a?next=http://deemo.com/", "ftp://example.org/?http://deemo.com/"):
            self.assertEqual(archives.https(url), url)


class KeepFileTests(TempRoot):
    def test_different_bytes_are_never_written_over_an_archived_file(self):
        old, new = png("red"), png("blue")
        for module in (artists, archives):
            path = self.root / f"{module.__name__}.png"
            path.write_bytes(old)
            module.keep_file(path, old, sha(old))
            with self.assertRaisesRegex(ValueError, "Refusing to overwrite"):
                module.keep_file(path, new, sha(new))
            self.assertEqual(path.read_bytes(), old)
            fresh = self.root / f"{module.__name__}-new.png"
            module.keep_file(fresh, new, sha(new))
            self.assertEqual(fresh.read_bytes(), new)


class ManifestWriteTests(TempRoot):
    def test_interrupted_manifest_write_keeps_the_previous_file(self):
        for module in (artists, archives):
            path = self.write_manifest(module.__name__, {"previous": True})
            before = path.read_bytes()
            with patch.object(module.os, "replace", side_effect=OSError("killed")), self.assertRaises(OSError):
                module.write_json(path, {"partial": True})
            self.assertEqual(path.read_bytes(), before, module.__name__)
            self.assertEqual(list(path.parent.glob(".*")), [], module.__name__)


class CatalogCheckTests(unittest.TestCase):
    """A reachability check of a catalogued page follows a redirect only over https to that page's own host, to its
    "www." sibling, or along a reviewed CROSS_HOST_REDIRECTS entry; any other redirect is recorded as
    redirected_off_site and not requested."""

    URL = "https://www.reddit.com/r/TrueDeemo/comments/c3dw62/"

    def setUp(self):
        archives.reset()
        self.addCleanup(archives.reset)

    def check(self, web):
        with patch.object(archives, "session", return_value=web):
            return archives.check_entry(("reddit-34", "Thread", self.URL, "index_only", ""))

    def test_a_redirect_off_the_site_is_recorded_but_not_followed(self):
        for location in (
            "http://169.254.169.254/latest/meta-data/",
            "https://169.254.169.254/latest/meta-data/",
            "https://attacker.example/c3dw62/",
            "http://www.reddit.com/r/TrueDeemo/comments/c3dw62/",
            "https://www.reddit.com.attacker.example/",
            "https://attacker.example\\@www.reddit.com/",
        ):
            web = FakeWeb({self.URL: (302, b"", {"Location": location}), location: "bait"})
            row = self.check(web)
            self.assertEqual(web.requested, [self.URL], location)
            # The target is recorded as requests would request it: requoted, so a backslash is percent-encoded.
            self.assertEqual(
                (row["access_status"], row["http_status"], row["resolved_url"], row["redirect_location"]),
                ("redirected_off_site", 302, self.URL, requests.utils.requote_uri(location)),
            )

    def test_a_redirect_within_the_site_is_followed(self):
        # Several hops from the page's host to its www sibling and back. Each hop's target is also allowed relative to
        # the hop before it, so which host a hop is judged against is pinned by the next test.
        title = "https://www.reddit.com/r/TrueDeemo/comments/c3dw62/title/"
        bare = "https://reddit.com/r/TrueDeemo/comments/c3dw62/title/"
        final = "https://www.reddit.com/r/TrueDeemo/comments/c3dw62/title/?sort=new"
        hops = {
            self.URL: (301, b"", {"Location": "/r/TrueDeemo/comments/c3dw62/title/"}),
            title: (302, b"", {"Location": bare}),
            bare: (302, b"", {"Location": final}),
            final: "page",
        }
        web = FakeWeb(hops)
        row = self.check(web)
        self.assertEqual(web.requested, list(hops))
        self.assertEqual(
            (row["access_status"], row["http_status"], row["resolved_url"]), ("page_reachable", 200, final)
        )
        self.assertNotIn("redirect_location", row)

    def test_every_hop_is_judged_against_the_catalogued_pages_host(self):
        # The second hop of each chain goes to a host allowed relative to the first hop's host but not to the page's
        # host, so the check stops there, where judging each hop against the hop before it would follow it:
        # reddit.com is the www sibling of www.reddit.com but not of www.www.reddit.com (the sibling rule adds or
        # removes one "www.", so it is not transitive), and neither www.b.example nor c.example is a.example, its www
        # sibling or the target of an entry for a.example.
        reviewed = (("a.example", "b.example", ("archives:a",)), ("b.example", "c.example", ("archives:b",)))
        for page, hop, target in (
            ("https://www.www.reddit.com/x", "https://www.reddit.com/x", "https://reddit.com/x"),
            ("https://a.example/x", "https://b.example/x", "https://www.b.example/x"),
            ("https://a.example/x", "https://b.example/x", "https://c.example/x"),
        ):
            web = FakeWeb({page: (302, b"", {"Location": hop}), hop: (302, b"", {"Location": target}), target: "bait"})
            with (
                self.subTest(page=page, target=target),
                patch.object(archives, "CROSS_HOST_REDIRECTS", reviewed),
                patch.object(archives, "session", return_value=web),
            ):
                row = archives.check_entry(("page", "Page", page, "index_only", ""))
                self.assertEqual(web.requested, [page, hop])
                self.assertEqual(
                    (row["access_status"], row["http_status"], row["resolved_url"], row["redirect_location"]),
                    ("redirected_off_site", 302, hop, target),
                )

    def test_a_redirect_loop_is_a_failed_request(self):
        web = FakeWeb({self.URL: (302, b"", {"Location": self.URL})})
        row = self.check(web)
        self.assertEqual(row["access_status"], "request_failed")
        self.assertIn("Too many redirects", row["access_error"])
        self.assertEqual(len(web.requested), archives.MAX_REDIRECTS + 1)

    def check_page(self, url, location):
        """Check the catalogued page url, which redirects to location (served if it is requested); returns
        (row, requested URLs)."""
        target = urljoin(url, location)
        web = FakeWeb({url: (302, b"", {"Location": location}), target: "page"})
        with patch.object(archives, "session", return_value=web):
            row = archives.check_entry(("page", "Page", url, "index_only", ""))
        return row, web.requested

    def assert_followed(self, url, location):
        row, requested = self.check_page(url, location)
        target = urljoin(url, location)
        self.assertEqual(requested, [url, target])
        self.assertEqual(
            (row["access_status"], row["http_status"], row["resolved_url"]), ("page_reachable", 200, target)
        )
        self.assertNotIn("redirect_location", row)

    def assert_not_followed(self, url, location):
        row, requested = self.check_page(url, location)
        self.assertEqual(requested, [url])
        self.assertEqual(
            (row["access_status"], row["http_status"], row["resolved_url"], row["redirect_location"]),
            ("redirected_off_site", 302, url, urljoin(url, requests.utils.requote_uri(location))),
        )

    def test_a_redirect_to_the_same_host_or_its_www_sibling_is_followed(self):
        for url, location in (
            ("https://search.bilibili.com/all?keyword=DEEMO", "/all?keyword=DEEMO&page=1"),
            ("https://www.kadokawa.co.jp/product/322109001023/", "https://kadokawa.co.jp/product/322109001023/"),
            ("https://bookwalker.jp/de0/", "https://www.bookwalker.jp/de0/"),
            ("https://pan.baidu.com/s/1", "https://PAN.Baidu.COM/s/2"),  # host names compare without case,
            ("https://www.reddit.com/r/x/", "https://www.reddit.com./r/x/"),  # without a final dot
            ("https://www.reddit.com/r/x/", "https://www.reddit.com:443/r/x/"),  # and on the https port
        ):
            with self.subTest(url=url, location=location):
                self.assert_followed(url, location)

    def test_a_redirect_to_any_other_host_is_not_followed(self):
        for url, location in (
            # Sibling hosts of the same organisation: none of them is listed in CROSS_HOST_REDIRECTS.
            ("https://wublaze.tumblr.com/post/129276170315/x", "https://www.tumblr.com/wublaze/129276170315/x"),
            ("https://search.bilibili.com/all?keyword=DEEMO", "https://www.bilibili.com/search?keyword=DEEMO"),
            ("https://www.kadokawa.co.jp/product/322109001023/", "https://store.kadokawa.co.jp/shop/g/g322109001023/"),
            ("https://pan.baidu.com/s/1HAux7DxzkJqcVysQ2hBCLA", "https://yun.baidu.com/s/1HAux7DxzkJqcVysQ2hBCLA"),
            ("https://bookwalker.jp/de0/", "https://global.bookwalker.jp/de0/"),
            ("https://www.reddit.com/r/x/", "https://old.reddit.com/r/x/"),
            # A subdomain of the page's host or of its www sibling, and hosts that only look alike.
            ("https://www.reddit.com/r/x/", "https://evil.www.reddit.com/r/x/"),
            ("https://www.reddit.com/r/x/", "https://www.www.reddit.com/r/x/"),
            ("https://reddit.com/r/x/", "https://evil.reddit.com/r/x/"),
            ("https://reddit.com/r/x/", "https://wwwreddit.com/r/x/"),
            ("https://wublaze.tumblr.com/post/1/x", "https://wublaze.tumblr.com.evil.example/post/1/x"),
            # The same host, but not over https on its port without user info, or not as requests would connect.
            ("https://wublaze.tumblr.com/post/1/x", "http://wublaze.tumblr.com/post/1/x"),
            ("https://search.bilibili.com/all", "https://search.bilibili.com:8443/all"),
            ("https://search.bilibili.com/all", "https://user@search.bilibili.com/all"),
            ("https://search.bilibili.com/all", "https://search.bilibili.com\\@evil.example/all"),
            # IP address literals.
            ("https://wublaze.tumblr.com/post/1/x", "https://192.0.2.1/post/1/x"),
            ("https://wublaze.tumblr.com/post/1/x", "https://[2001:db8::1]/post/1/x"),
            ("https://wublaze.tumblr.com/post/1/x", "https://2130706433/post/1/x"),
            ("https://www.2.1/page", "https://192.0.2.1/other"),
        ):
            with self.subTest(url=url, location=location):
                self.assert_not_followed(url, location)

    def test_a_reviewed_cross_host_redirect_is_followed_only_where_it_applies(self):
        reviewed = (
            ("*.tumblr.com", "www.tumblr.com", ("archives:a",)),
            ("*.example.com", "cdn.example.net", ("archives:b",)),
            ("bookwalker.jp", "global.bookwalker.jp", ("archives:c",)),
        )
        with patch.object(archives, "CROSS_HOST_REDIRECTS", reviewed):
            self.assert_followed("https://wublaze.tumblr.com/post/1/x", "https://www.tumblr.com/wublaze/1/x")
            self.assert_followed("https://a.b.tumblr.com/post/1/x", "https://WWW.Tumblr.com./wublaze/1/x")
            self.assert_followed("https://shop.example.com/x", "https://cdn.example.net/x")
            self.assert_followed("https://bookwalker.jp/de0/", "https://global.bookwalker.jp/de0/")
            for url, location in (
                ("https://example.com/x", "https://cdn.example.net/x"),  # "*." needs a label in front
                ("https://wublaze.tumblr.com/post/1/x", "https://other.tumblr.com/post/1/x"),  # only the listed target
                ("https://wublaze.tumblr.com/post/1/x", "https://evil.www.tumblr.com/post/1/x"),
                ("https://wublaze.tumblr.com.evil.example/x", "https://www.tumblr.com/x"),
                ("https://www.bookwalker.jp/de0/", "https://global.bookwalker.jp/de0/"),  # an exact pattern is one host
                ("https://wublaze.tumblr.com/post/1/x", "http://www.tumblr.com/wublaze/1/x"),
                ("https://wublaze.tumblr.com/post/1/x", "https://www.tumblr.com:8443/wublaze/1/x"),
                ("https://wublaze.tumblr.com/post/1/x", "https://user@www.tumblr.com/wublaze/1/x"),
            ):
                with self.subTest(url=url, location=location):
                    self.assert_not_followed(url, location)

    def test_redirect_hosts(self):
        # A host and the one that differs from it only by a leading "www.": one is dropped or added, never stacked.
        self.assertEqual(archives.redirect_hosts("WWW.Kadokawa.CO.JP."), {"www.kadokawa.co.jp", "kadokawa.co.jp"})
        self.assertEqual(archives.redirect_hosts("bookwalker.jp"), {"bookwalker.jp", "www.bookwalker.jp"})
        self.assertEqual(archives.redirect_hosts("www.www.example.com"), {"www.www.example.com", "www.example.com"})
        # Only "www." followed by a dot counts as the prefix: www2 and wwwexample are names of their own.
        self.assertEqual(archives.redirect_hosts("www2.example.com"), {"www2.example.com", "www.www2.example.com"})
        self.assertEqual(archives.redirect_hosts("wwwexample.com"), {"wwwexample.com", "www.wwwexample.com"})
        for host in ("", None):
            self.assertEqual(archives.redirect_hosts(host), set())

    # IP addresses in every spelling requests sends unchanged and the system resolver reads as one: IPv4 and IPv6,
    # in brackets or not, with a final dot, with a zone, and the IPv4 shorthands (127.1, decimal, hex, octal).
    IP_HOSTS = (
        "192.0.2.1",
        "192.0.2.1.",
        "2001:DB8::1",
        "[2001:db8::1]",
        "[2001:db8::1].",
        "::ffff:192.0.2.1",
        "fe80::1%25eth0",
        "127.1",
        "2130706433",
        "0X7F000001",
        "0x7f.1",
        "017700000001",
        "0x",  # a bare "0x" is a number to WHATWG too
        "a.0x",
        "www.192.0.2.1",  # whose www sibling would be one
    )

    def test_ip_literal(self):
        for host in self.IP_HOSTS:
            with self.subTest(host=host):
                self.assertTrue(archives.ip_literal(host))
                self.assertEqual(archives.redirect_hosts(host), set())
        # Domains with digits in them are not IP addresses: their last label is no number.
        for host in ("4.example", "1.2.3.4.example", "0x7f.example", "www.example.123a", "0xg", "[example.com]", ""):
            with self.subTest(host=host):
                self.assertFalse(archives.ip_literal(host))
        self.assertEqual(archives.redirect_hosts("4.example"), {"4.example", "www.4.example"})

    def test_a_page_on_an_ip_address_follows_no_redirect(self):
        for url, location in (
            ("https://192.0.2.1/x", "/y"),
            ("https://192.0.2.1./x", "https://192.0.2.1/y"),
            ("https://[2001:db8::1]/x", "https://[2001:DB8::1]/y"),
            ("https://127.1/x", "https://127.1/y"),
            ("https://2130706433/x", "/y"),
            ("https://www.192.0.2.1/x", "https://192.0.2.1/x"),
        ):
            with self.subTest(url=url, location=location):
                self.assert_not_followed(url, location)

    def test_followed_refuses_a_location_urlsplit_cannot_read(self):
        # reach() never passes one (redirect_target() has read the Location with urlparse); a direct caller gets False
        # instead of the ValueError, as from host_allowed().
        hosts = {"example.com", "::1", "ex#ample.com"}
        for location in (
            "https://[::1/x",
            "https://example.com]/x",
            "https://[example.com]/x",
            "https://ex\uff03ample.com/x",  # a FULLWIDTH NUMBER SIGN, which NFKC turns into "#"
        ):
            with self.subTest(location=location):
                self.assertFalse(archives.followed(location, hosts))

    def test_a_redirect_to_an_ip_address_is_not_followed_even_when_listed(self):
        reviewed = (
            ("shop.example.com", "192.0.2.1", ("archives:a",)),
            ("*.example.org", "2001:db8::1", ("archives:b",)),
            ("bookwalker.jp", "2130706433", ("archives:c",)),
        )
        with patch.object(archives, "CROSS_HOST_REDIRECTS", reviewed):
            for url, location in (
                ("https://shop.example.com/x", "https://192.0.2.1/x"),
                ("https://a.example.org/x", "https://[2001:db8::1]/x"),
                ("https://bookwalker.jp/de0/", "https://2130706433/de0/"),
            ):
                with self.subTest(url=url, location=location):
                    self.assert_not_followed(url, location)
        for location in (
            "https://192.0.2.1/x",
            "https://192.0.2.1./x",
            "https://[2001:db8::1]/x",
            "https://[fe80::1%25eth0]/x",
            "https://127.1/x",
            "https://2130706433/x",
            "https://0x7f000001/x",
        ):
            with self.subTest(location=location):
                self.assertFalse(archives.followed(location, {urlsplit(location).hostname.rstrip(".")}))


def as_received(location):
    """location as http.client hands a Location header over: its UTF-8 bytes decoded as latin-1."""
    return location.encode().decode("latin-1")


def followed(start, header):
    """The URL requests itself would request after start answered with a redirect whose Location is header (as
    http.client hands it over): requests.Session.resolve_redirects, asked for its next request instead of sending it."""
    redirect = response(start, 302, headers={"Location": header})
    redirect.request = requests.Request("GET", start).prepare()
    with requests.Session() as session:
        session.trust_env = False  # no proxy or .netrc settings from the environment
        return next(session.resolve_redirects(redirect, redirect.request, yield_requests=True)).url


# Locations whose target requests reads differently from the raw text: urlparse drops a tab, CR or LF anywhere (an
# obs-fold continuation line reaches the header with its CRLF), C0 controls or spaces at the start, and an empty ";"
# parameter at the end.
UNPARSED_LOCATIONS = (
    "/x/a\tb.jpg",
    "/x/a\r\n\tb.jpg",
    "\x01\x1f /x/c.jpg",
    "\thttps://ia800.us.archive.org/2.jpg",
    "/x/d.jpg;",
)


class RedirectLocationTests(unittest.TestCase):
    """get() and the reachability checks read a redirect's Location as requests does: http.client decodes header bytes
    as latin-1, so a raw UTF-8 path arrives as mojibake; it is encoded back, read as UTF-8 and requoted."""

    IMAGE = "https://archive.org/download/x/1.jpg"
    PAGE = "https://www.reddit.com/r/TrueDeemo/comments/c3dw62/"

    def setUp(self):
        archives.reset()
        self.addCleanup(archives.reset)

    def check(self, web):
        with patch.object(archives, "session", return_value=web):
            return archives.check_entry(("reddit-34", "Thread", self.PAGE, "index_only", ""))

    def test_get_follows_a_utf8_location_as_requests_reads_it(self):
        target = "https://archive.org/items/x/%E4%B8%AD%E6%96%87%E6%9B%B2%E7%BB%98%201.jpg"
        web = FakeWeb(
            {self.IMAGE: (302, b"", {"Location": as_received("/items/x/中文曲绘 1.jpg")}), target: png("red")}
        )
        with patch.object(archives, "session", return_value=web):
            self.assertEqual(archives.get(self.IMAGE, archives.CAA_HOSTS).url, target)
        self.assertEqual(web.requested, [self.IMAGE, target])

    def test_a_reachability_check_follows_a_utf8_location_as_requests_reads_it(self):
        target = "https://www.reddit.com/r/TrueDeemo/comments/c3dw62/%E6%9B%B2%E7%BB%98/"
        web = FakeWeb(
            {self.PAGE: (301, b"", {"Location": as_received("/r/TrueDeemo/comments/c3dw62/曲绘/")}), target: ""}
        )
        row = self.check(web)
        self.assertEqual(web.requested, [self.PAGE, target])
        self.assertEqual(
            (row["access_status"], row["http_status"], row["resolved_url"]), ("page_reachable", 200, target)
        )
        # ... and records the target of a redirect off the site in the same form, not as mojibake.
        web = FakeWeb({self.PAGE: (302, b"", {"Location": as_received("https://attacker.example/曲绘/")})})
        row = self.check(web)
        self.assertEqual(web.requested, [self.PAGE])
        self.assertEqual(
            (row["access_status"], row["redirect_location"]),
            ("redirected_off_site", "https://attacker.example/%E6%9B%B2%E7%BB%98/"),
        )

    def test_redirect_targets_are_the_ones_requests_would_follow(self):
        for start, location in (
            (self.IMAGE, "/items/x/中文.jpg"),
            (self.IMAGE, "y/Ünïcode name.jpg"),
            (self.IMAGE, "https://ia800.us.archive.org/%E4%B8%AD 文.jpg"),
            (self.IMAGE, "//ia800.us.archive.org/1.jpg"),
            (self.IMAGE, "../../x/100%25 (b).jpg"),
            (self.IMAGE, "%2e%2e/x.jpg"),
            (self.PAGE, "https://attacker.example\\@www.reddit.com/"),
            (self.PAGE, "?query=é#fragment"),
            (self.PAGE, "/%zz/"),
            *((self.IMAGE, location) for location in UNPARSED_LOCATIONS),
        ):
            with self.subTest(location=location):
                redirect = response(start, 302, headers={"Location": as_received(location)})
                self.assertEqual(archives.redirect_target(redirect), followed(start, as_received(location)))

    def test_a_location_that_is_not_utf8_is_refused(self):
        # The latin-1 byte 0xE9 ("é") on its own is not UTF-8; requests itself fails on it (FakeWeb does as well).
        location = "/items/x/Caf\xe9.jpg"
        with self.assertRaisesRegex(requests.exceptions.InvalidURL, "Location is not UTF-8: '/items/x/Caf\xe9.jpg'$"):
            archives.redirect_target(response(self.IMAGE, 302, headers={"Location": location}))
        web = FakeWeb({self.IMAGE: (302, b"", {"Location": location}), urljoin(self.IMAGE, location): png("red")})
        with (
            patch.object(archives, "session", return_value=web),
            self.assertRaisesRegex(ValueError, "Location is not UTF-8"),
        ):
            archives.get(self.IMAGE, archives.CAA_HOSTS)
        self.assertEqual(web.requested, [self.IMAGE])
        # A reachability check fails as a request instead of following or recording a misread target.
        web = FakeWeb({self.PAGE: (302, b"", {"Location": location}), urljoin(self.PAGE, location): ""})
        row = self.check(web)
        self.assertEqual(web.requested, [self.PAGE])
        self.assertEqual(row["access_status"], "request_failed")
        self.assertIn("Location is not UTF-8", row["access_error"])
        self.assertNotIn("redirect_location", row)


class ArtistRedirectLocationTests(unittest.TestCase):
    """fetch_artists' get_within() reads a redirect's Location as fetch_archives does, which is how requests reads it."""

    JOB = {"id": "artists:pixiv:1:p0", "source_id": "artists:pixiv:1", "page_url": PAGE_URL, "download_url": NEW_P0}

    def download(self, web):
        with patch.object(artists.requests, "get", web):
            return artists.download(self.JOB, {}, False)[1]

    def test_a_download_follows_a_utf8_location_as_requests_reads_it(self):
        target = "https://i.pximg.net/img-original/img/2022/%E4%B8%AD%E6%96%87%E6%9B%B2%E7%BB%98%201_p0.png"
        location = as_received("/img-original/img/2022/中文曲绘 1_p0.png")
        web = FakeWeb({NEW_P0: (302, b"", {"Location": location}), target: png("red")})
        self.assertEqual(self.download(web), png("red"))
        self.assertEqual(web.requested, [NEW_P0, target])
        # The host check judges that same target: a UTF-8 Location off the image host is refused and named as such.
        web = FakeWeb({NEW_P0: (302, b"", {"Location": as_received("https://attacker.example/曲绘.png")})})
        with self.assertRaisesRegex(ValueError, "expected hosts.*: https://attacker.example/%E6%9B%B2%E7%BB%98.png$"):
            self.download(web)
        self.assertEqual(web.requested, [NEW_P0])

    def test_redirect_targets_are_the_ones_the_archive_fetcher_and_requests_follow(self):
        for location in (
            "/img-original/中文.png",
            "img/Ünïcode name.png",
            "https://i.pximg.net/%E4%B8%AD 文.png",
            "//i.pximg.net/1_p0.png",
            "../../x/100%25 (b).png",
            "%2e%2e/x.png",
            "https://attacker.example\\@i.pximg.net/",
            "?query=é#fragment",
            "/%zz/",
            *UNPARSED_LOCATIONS,
        ):
            with self.subTest(location=location):
                redirect = response(NEW_P0, 302, headers={"Location": as_received(location)})
                self.assertEqual(artists.redirect_target(redirect), followed(NEW_P0, as_received(location)))
                # The three fetchers keep their own copies of the helper; they must read every Location alike.
                self.assertEqual(artists.redirect_target(redirect), archives.redirect_target(redirect))
                self.assertEqual(artists.redirect_target(redirect), wikis.redirect_target(redirect))

    def test_a_location_that_is_not_utf8_is_refused_without_a_retry(self):
        # The latin-1 byte 0xE9 ("é") on its own is not UTF-8; requests itself fails on it (FakeWeb does as well).
        location = "/img-original/Caf\xe9.png"
        with self.assertRaisesRegex(ValueError, "Location is not UTF-8: '/img-original/Caf\xe9.png'$"):
            artists.redirect_target(response(NEW_P0, 302, headers={"Location": location}))
        web = FakeWeb({NEW_P0: (302, b"", {"Location": location}), urljoin(NEW_P0, location): png("red")})
        with patch.object(artists.time, "sleep") as sleep, self.assertRaisesRegex(ValueError, "Location is not UTF-8"):
            self.download(web)
        self.assertEqual(web.requested, [NEW_P0])
        sleep.assert_not_called()


class RetryStatusTests(unittest.TestCase):
    """The real HTTPAdapter/Retry stack against a loopback server: the final 429/5xx must reach the caller."""

    def setUp(self):
        self.hits = []
        self.headers = {}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(handler):
                self.hits.append(handler.path)
                handler.send_response(int(handler.path.strip("/")))
                for header in self.headers.items():
                    handler.send_header(*header)
                handler.send_header("Content-Length", "0")
                handler.end_headers()

            def log_message(handler, *args):
                pass

        self.port = loopback.serve(self, Handler)
        archives.reset()
        self.addCleanup(archives.reset)
        session = archives.session()
        session.trust_env = False
        session.mount("http://", session.get_adapter("https://example.invalid/"))
        self.addCleanup(lambda: delattr(archives.LOCAL, "session"))

    def check(self, status):
        base = f"http://127.0.0.1:{self.port}"
        return archives.check_entry((f"t{status}", "Test", f"{base}/{status}", "index_only", ""))

    def test_rate_limit_is_blocked_and_server_error_is_http_error(self):
        row = self.check(429)
        self.assertEqual((row["access_status"], row["http_status"]), ("blocked", 429))
        self.assertEqual(len(self.hits), 3, "retries must still happen before giving up")
        row = self.check(503)
        self.assertEqual((row["access_status"], row["http_status"]), ("http_error", 503))
        self.assertEqual(self.check(403)["access_status"], "blocked")

    def test_a_retry_after_is_obeyed_up_to_30_seconds(self):
        for asked, waited in ((10, 10), (3600, 30)):
            self.headers = {"Retry-After": str(asked)}
            with self.subTest(asked=asked), patch("time.sleep") as sleep:
                self.check(429)
                self.assertEqual([call.args for call in sleep.call_args_list], [(waited,)] * 2)


class UnreadableLocationTests(unittest.TestCase):
    """A real requests.Session against a loopback server whose redirects send a Location requests cannot read: the raw
    byte 0xE9, which is not UTF-8 (on a path with "moved"), or a URL urlparse refuses (on a path with "broken"). On
    such a Location requests itself raises UnicodeDecodeError or ValueError inside Session.send, before a fetcher sees
    the response; each fetcher records it as a failed request of that entry, retries nothing and goes on."""

    LOCATIONS = {"moved": "/Caf\xe9.png", "broken": "https://[::1/x"}  # http.server sends them as latin-1: 0xE9

    def setUp(self):
        self.paths = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(handler):
                self.paths.append(handler.path)
                location = next((value for key, value in self.LOCATIONS.items() if key in handler.path), None)
                body = b"" if location else b'{"files": []}'
                handler.send_response(302 if location else 200)
                if location:
                    handler.send_header("Location", location)
                handler.send_header("Content-Length", str(len(body)))
                handler.end_headers()
                handler.wfile.write(body)

            def log_message(handler, *args):
                pass

        port = loopback.serve(self, Handler)
        self.session, responses = requests.Session(), []
        self.session.trust_env = False
        for prefix in ("https://", "http://"):
            self.session.mount(prefix, loopback.Loopback(port, responses))
        self.addCleanup(self.session.close)
        self.addCleanup(lambda: [response.close() for response in responses])
        archives.reset()
        self.addCleanup(archives.reset)

    def test_a_reachability_check_fails_as_a_request_and_the_catalog_goes_on(self):
        entries = [
            ("moved", "Moved", "https://www.reddit.com/r/TrueDeemo/moved/", "index_only", ""),
            ("broken", "Broken", "https://www.reddit.com/r/TrueDeemo/broken/", "index_only", ""),
            ("plain", "Plain", "https://www.reddit.com/r/TrueDeemo/plain/", "index_only", ""),
        ]
        with (
            patch.object(archives, "session", return_value=self.session),
            patch.object(archives, "CATALOG_ENTRIES", entries),
        ):
            archives.catalog()
        rows = {row["id"]: row for row in archives.MANIFEST["sources"]}
        moved = rows["archives:moved"]
        self.assertEqual((moved["access_status"], moved.get("http_status")), ("request_failed", None))
        self.assertIn("Refusing a redirect whose Location is not UTF-8: '/Caf\xe9.png'", moved["access_error"])
        self.assertNotIn("redirect_location", moved)
        broken = rows["archives:broken"]
        self.assertEqual((broken["access_status"], broken["access_error"]), ("request_failed", "Invalid IPv6 URL"))
        self.assertEqual(rows["archives:plain"]["access_status"], "page_reachable")
        self.assertEqual(rows["archives:internet-archive-202606"]["file_formats"], {})
        self.assertEqual(archives.MANIFEST["failures"], [])
        self.assertEqual(
            sorted(self.paths),
            ["/metadata/deemo_ost-_202606", "/r/TrueDeemo/broken/", "/r/TrueDeemo/moved/", "/r/TrueDeemo/plain/"],
        )

    def test_a_download_or_page_read_is_a_failure_of_its_entry(self):
        image = "https://archive.org/download/moved/1.jpg"
        with patch.object(archives, "session", return_value=self.session), patch.object(archives, "CAA_MBID", "moved"):
            self.assertIsNone(
                archives.download("cover-art-archive", "1", "Scan", "", image, "reference", archives.CAA_HOSTS)
            )
            archives.cover_art_archive()
        self.assertEqual(
            [(row["url"], row.get("asset_id")) for row in archives.MANIFEST["failures"]],
            [(image, "archives:cover-art-archive:1"), ("https://coverartarchive.org/release/moved", None)],
        )
        for row in archives.MANIFEST["failures"]:
            self.assertIn("Refusing a redirect whose Location is not UTF-8", row["error"])
        self.assertEqual(self.paths, ["/download/moved/1.jpg", "/release/moved"])

    def test_an_artist_download_or_page_read_fails_at_once(self):
        job = {
            "id": "artists:pixiv:1:p0",
            "source_id": "artists:pixiv:1",
            "page_url": PAGE_URL,
            "download_url": "https://i.pximg.net/img-original/moved/1_p0.png",
        }
        manifest = {"sources": [], "assets": [], "failures": []}
        with (
            patch.object(artists.requests, "get", lambda url, **options: self.session.get(url, **options)),
            patch.object(artists, "REFERENCE_URL", "https://princeofglass.blogspot.com/p/moved.html"),
            patch.object(artists.time, "sleep") as sleep,
            patch("builtins.print"),
        ):
            artists.collect_reference(manifest)
            artists.fetch_all(manifest, [job], {}, False, 1)
        self.assertEqual(
            [(row["source_id"], row.get("asset_id")) for row in manifest["failures"]],
            [("artists:blogspot:siyouko-career", None), ("artists:pixiv:1", "artists:pixiv:1:p0")],
        )
        for row in manifest["failures"]:
            self.assertIn("Refusing a redirect whose Location is not UTF-8", row["error"])
        self.assertEqual(manifest["assets"], [])
        self.assertEqual(self.paths, ["/p/moved.html", "/img-original/moved/1_p0.png"])
        sleep.assert_not_called()


class RedirectBodyTests(unittest.TestCase):
    """A real requests session against a loopback server whose redirects (on a path with "moved", to the same path with
    "final") carry a body of BODY bytes. requests reads the rest of a redirect's body before Session.send returns, even
    for a redirect it does not follow, unless the response is closed first; the server counts the bytes of each such
    body it could send before the client closed the connection. Socket buffers hold far less than LIMIT."""

    BODY = 64 * 1024 * 1024
    LIMIT = 8 * 1024 * 1024
    PAYLOAD = png("red")

    def setUp(self):
        self.port = loopback.serve_redirect_bodies(self)  # it sets self.sent and self.status
        archives.reset()
        self.addCleanup(archives.reset)

    def assert_redirect_bodies_unread(self, count):
        sent = [self.sent.get(timeout=60) for _ in range(count)]
        self.assertTrue(self.sent.empty())
        for size in sent:
            self.assertLess(size, self.LIMIT, f"{size} of {self.BODY} redirect body bytes were sent")

    def loopback_session(self):
        """A requests.Session that sends everything to the loopback server, closed when the test ends."""
        session = requests.Session()
        session.trust_env = False
        for prefix in ("https://", "http://"):
            session.mount(prefix, loopback.Loopback(self.port, []))
        self.addCleanup(session.close)
        return session

    def archive_session(self):
        """fetch_archives' own session, its adapters replaced by ones that send everything to the loopback server."""
        session = archives.session()
        session.trust_env = False
        for prefix in ("https://", "http://"):
            session.mount(prefix, loopback.Loopback(self.port, []))
        self.addCleanup(lambda: (session.close(), delattr(archives.LOCAL, "session")))
        return session

    def test_a_reachability_check_reads_no_redirect_body(self):
        self.archive_session()
        for self.status in requests.sessions.REDIRECT_STATI:  # every status requests treats as a redirect
            with self.subTest(status=self.status):
                entry = ("moved", "Moved", "https://www.reddit.com/r/TrueDeemo/moved/", "index_only", "")
                row = archives.check_entry(entry)
                self.assertEqual(
                    (row["access_status"], row["resolved_url"]),
                    ("page_reachable", "https://www.reddit.com/r/TrueDeemo/final/"),
                )
                self.assert_redirect_bodies_unread(1)

    def test_an_archive_download_or_page_read_reads_no_redirect_body(self):
        self.archive_session()
        response = archives.get("https://archive.org/download/moved/1.jpg", archives.CAA_HOSTS)
        self.assertEqual((response.url, response.content), ("https://archive.org/download/final/1.jpg", self.PAYLOAD))
        self.assert_redirect_bodies_unread(1)

    def test_an_artist_download_or_page_read_reads_no_redirect_body(self):
        session = self.loopback_session()
        for self.status in requests.sessions.REDIRECT_STATI:  # every status requests treats as a redirect
            with self.subTest(status=self.status), patch.object(artists.requests, "get", session.get):
                # A download follows its redirects by hand (get_within()); a page read lets requests follow them.
                image = artists.request(
                    "https://i.pximg.net/img-original/moved/1_p0.png", PAGE_URL, artists.DOWNLOAD_HOSTS["pixiv"]
                )
                page = artists.request("https://princeofglass.blogspot.com/p/moved.html")
                self.assertEqual(
                    (image.url, image.content), ("https://i.pximg.net/img-original/final/1_p0.png", self.PAYLOAD)
                )
                self.assertEqual(
                    (page.url, page.content), ("https://princeofglass.blogspot.com/p/final.html", self.PAYLOAD)
                )
                self.assertEqual([response.status_code for response in page.history], [self.status])
                self.assert_redirect_bodies_unread(2)


# ----------------------------------------------------------- committed data, code


def host(url):
    """The host name of url as redirect_hosts() and followed() compare it: without case or a final dot."""
    return (urlsplit(url).hostname or "").rstrip(".")


def shows_redirect(row, pattern, target):
    """Whether a row of data/sources/archives.json shows the redirect of a CROSS_HOST_REDIRECTS entry: its page (url) is
    on a host the pattern matches, and it was redirected from there to the target host. A run without the entry
    records the redirect it did not follow (access_status redirected_off_site, the target in redirect_location); a run
    with it ends there (resolved_url)."""
    page = host(row["url"])
    if page == target or not (page == pattern or (pattern.startswith("*.") and page.endswith(pattern[1:]))):
        return False
    if row.get("access_status") == "redirected_off_site" and host(row.get("redirect_location", "")) == target:
        return True
    return host(row.get("resolved_url", "")) == target


def unshown_redirects(sources):
    """(pattern, target, cited id) for each CROSS_HOST_REDIRECTS entry that cites no row (cited id None), and for each
    cited id that names no row of sources (by id) or a row that does not show the entry's redirect (see
    shows_redirect())."""
    unshown = []
    for pattern, target, evidence in archives.CROSS_HOST_REDIRECTS:
        if not evidence:
            unshown.append((pattern, target, None))
        unshown.extend(
            (pattern, target, source_id)
            for source_id in evidence
            if source_id not in sources or not shows_redirect(sources[source_id], pattern, target)
        )
    return unshown


class CommittedDataTests(unittest.TestCase):
    def setUp(self):
        self.manifest = json.loads((ROOT / "data/sources/archives.json").read_text(encoding="utf-8"))
        self.sources = {row["id"]: row for row in self.manifest["sources"]}

    def test_catalog_rows_match_the_script(self):
        for sid, name, url, status, notes in archives.CATALOG_ENTRIES:
            row = self.sources[f"archives:{sid}"]
            self.assertEqual((row["name"], row["url"], row["status"], row["notes"]), (name, url, status, notes))

    def test_notes_use_maintainer_wording(self):
        for row in self.manifest["sources"]:
            self.assertIsNone(re.search(r"\buser\b|workspace", row.get("notes", ""), re.I), row["id"])

    def test_every_committed_reachability_row_ended_on_a_host_its_check_follows(self):
        # The page's own host, its www sibling, or a CROSS_HOST_REDIRECTS target (see redirect_hosts()).
        rows = [row for row in self.manifest["sources"] if "resolved_url" in row]
        self.assertTrue(rows)
        for row in rows:
            with self.subTest(row=row["id"]):
                hosts = archives.redirect_hosts(urlsplit(row["url"]).hostname)
                self.assertIn(urlsplit(row["resolved_url"]).hostname, hosts)

    def test_every_reviewed_cross_host_redirect_cites_committed_rows_that_show_it(self):
        self.assertEqual(unshown_redirects(self.sources), [])

    def test_a_cited_row_shows_the_redirect_whether_or_not_its_check_followed_it(self):
        # The committed list is empty, so the check above runs here against a patched list and rows made for it: what
        # check_entry() records for a page that redirects to the target, from a run without the entry and one with it.
        page, location = "https://wublaze.tumblr.com/post/1/x", "https://www.tumblr.com/wublaze/1/x"
        pattern, target = "*.tumblr.com", "www.tumblr.com"
        entry = (pattern, target, ("archives:stopped", "archives:followed"))
        archives.reset()
        self.addCleanup(archives.reset)
        web = FakeWeb({page: (302, b"", {"Location": location}), location: "page"})
        with patch.object(archives, "session", return_value=web):
            stopped = archives.check_entry(("stopped", "Post", page, "index_only", ""))
            with patch.object(archives, "CROSS_HOST_REDIRECTS", (entry,)):
                followed = archives.check_entry(("followed", "Post", page, "index_only", ""))
        self.assertEqual((stopped["access_status"], stopped["redirect_location"]), ("redirected_off_site", location))
        self.assertEqual((followed["access_status"], followed["resolved_url"]), ("page_reachable", location))
        sources = {"archives:stopped": stopped, "archives:followed": followed}
        with patch.object(archives, "CROSS_HOST_REDIRECTS", (entry,)):
            self.assertEqual(unshown_redirects(sources), [])
            # Host names compare without a final dot, as redirect_hosts() and followed() compare them.
            for name, row in (
                ("redirected to www.tumblr.com.", {**stopped, "redirect_location": "https://www.tumblr.com./x"}),
                ("ended on www.tumblr.com.", {**followed, "resolved_url": "https://www.tumblr.com./wublaze/1/x"}),
                ("on wublaze.tumblr.com.", {**followed, "url": "https://wublaze.tumblr.com./post/1/x"}),
            ):
                with self.subTest(row=name):
                    self.assertEqual(unshown_redirects({**sources, "archives:stopped": row}), [])
            for name, row in (
                ("redirected to another host", {**stopped, "redirect_location": "https://other.tumblr.com/post/1/x"}),
                ("not marked redirected_off_site", {**stopped, "access_status": "page_reachable"}),
                ("not redirected", {**followed, "resolved_url": page}),
                # The target host itself, not a host whose name only ends with it.
                ("redirected to notwww.tumblr.com", {**stopped, "redirect_location": "https://notwww.tumblr.com/x"}),
                ("ended on notwww.tumblr.com", {**followed, "resolved_url": "https://notwww.tumblr.com/wublaze/1/x"}),
                ("on the target host itself", {**followed, "url": location}),
                ("on a host the pattern does not match", {**followed, "url": "https://tumblr.com.example/post/1/x"}),
                # The host must end with the pattern's domain, not merely contain it.
                ("on x.tumblr.com.example", {**followed, "url": "https://x.tumblr.com.example/post/1/x"}),
                # "*.tumblr.com" matches the subdomains of tumblr.com only, as in redirect_hosts().
                ("on tumblr.com itself", {**followed, "url": "https://tumblr.com/post/1/x"}),
                ("on eviltumblr.com", {**followed, "url": "https://eviltumblr.com/post/1/x"}),
            ):
                with self.subTest(row=name):
                    cited = {**sources, "archives:stopped": row}
                    self.assertEqual(unshown_redirects(cited), [(pattern, target, "archives:stopped")])
        # An entry must cite at least one row, and only rows that are committed.
        with patch.object(
            archives, "CROSS_HOST_REDIRECTS", ((pattern, target, ("archives:missing",)), (pattern, target, ()))
        ):
            self.assertEqual(
                unshown_redirects(sources), [(pattern, target, "archives:missing"), (pattern, target, None)]
            )

    def test_illustrator_directory_is_delegated_to_the_wiki_importer(self):
        row = self.sources["archives:illustrator-directory"]
        self.assertEqual(row["status"], "delegated")
        self.assertIn("wikis:wikiwiki-illustrators", row["notes"])

    def test_kitsunefreak_note_does_not_claim_retained_images(self):
        row = self.sources["archives:kitsunefreak-cleaned"]
        self.assertEqual(row["assets_downloaded"], 0)
        self.assertEqual(row["notes"], archives.cleaned_note(row["posts_listed"], 0))
        self.assertNotIn("retained unchanged", row["notes"])

    def test_text_io_names_utf8(self):
        for name in ("fetch_artists", "fetch_archives"):
            tree = ast.parse((ROOT / f"scripts/{name}.py").read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", None)) in (
                    "read_text",
                    "write_text",
                ):
                    self.assertIn("encoding", [keyword.arg for keyword in node.keywords], f"{name}.py:{node.lineno}")


if __name__ == "__main__":
    unittest.main()
