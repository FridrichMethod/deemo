"""Offline checks for scripts/fetch_wikis.py: discovery filters, manifest safety, carry-forward and retries.

Nothing touches the network: requests.get is replaced by a fake that serves canned responses (or, in
NotUtf8LocationTests, by a real Session whose adapter sends every request to a loopback server), and ROOT points at a
temporary directory, so the repository's own manifests are never read or written.
"""

import _thread
import collections
import concurrent.futures
import contextlib
import email.utils
import hashlib
import importlib.util
import io
import itertools
import json
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote, urljoin, urlsplit

import requests
from PIL import Image
from requests.structures import CaseInsensitiveDict

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts/fetch_wikis.py"
SPEC = importlib.util.spec_from_file_location("fetch_wikis", SCRIPT)
fetch = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fetch)
# The loopback servers and adapter, shared with tests/test_fetchers.py.
LOOPBACK_SPEC = importlib.util.spec_from_file_location("loopback", REPO / "tests/loopback.py")
loopback = importlib.util.module_from_spec(LOOPBACK_SPEC)
LOOPBACK_SPEC.loader.exec_module(loopback)
MANIFEST = "data/sources/wikis.json"
DISCOVERY = "data/sources/wiki-discovery.json"
ILLUSTRATOR_INDEX = "data/sources/wiki-illustrator-index.json"
ILLUSTRATOR_URL = "https://wikiwiki.jp/deemo/アーティスト別リスト2"
# Where each wiki serves its image files (DOWNLOAD_LOCATIONS in scripts/check_sources.py): only there do downloads go.
BWIKI_IMAGES = "https://patchwiki.biligame.com/images/deemo/"
FANDOM_IMAGES = "https://static.wikia.nocookie.net/deemo/images/"
# FetcherRun replaces it with a no-op; the illustrator index tests put it back.
FETCH_ILLUSTRATOR_INDEX = fetch.fetch_illustrator_index
# FetcherRun collects the reports of retried() instead of printing them; RetryTests prints one with the real report().
REPORT = fetch.report


def dump(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def asset_id(source, file_title):
    return "wikis:" + source + ":" + hashlib.sha256(file_title.encode("utf-8")).hexdigest()[:16]


def image_info(width, height, name="image.png"):
    return {
        "width": width,
        "height": height,
        "size": 1000,
        "mime": "image/png",
        "sha1": "0" * 40,
        "url": f"https://images.example.test/{name}",
        "descriptionurl": f"https://wiki.example.test/{name}",
        "timestamp": "2021-09-01T00:00:00Z",
    }


def allimage(name, width, height):
    """A BWIKI allimages row: underscored name, page title with spaces."""
    return {**image_info(width, height, name), "name": name, "title": "文件:" + name.replace("_", " ")}


def song(title, collections=(), source="fandom"):
    return {
        "title": title,
        "page_url": f"https://{source}.example.test/{title}",
        "source_id": fetch.SOURCES[source]["id"],
        "collections": list(collections),
    }


def discover_bwiki(inventory, fandom_songs=(), bwiki_pages=()):
    """Run BWIKI discovery against a canned allimages inventory and canned song pages."""
    with (
        patch.object(fetch, "category", return_value=[]),
        patch.object(fetch, "pages", return_value=list(bwiki_pages)),
        patch.object(fetch, "allimages", return_value=list(inventory)),
    ):
        return fetch.discover_bwiki(list(fandom_songs))


def fandom_page(title, wikitext, *images):
    return {
        "title": title,
        "pageid": len(title),
        "fullurl": f"https://fandom.example.test/{title}",
        "categories": [],
        "revisions": [{"slots": {"main": {"*": wikitext}}}],
        "images": [{"title": image} for image in images],
    }


def bwiki_song_page(title, collection):
    """A BWIKI song page whose 所属曲包 (collection) parameter is collection."""
    return {
        **fandom_page(title, "{{歌曲|所属曲包=" + collection + "}}"),
        "fullurl": f"https://bwiki.example.test/{title}",
    }


def discover_fandom(song_pages, infos, collection_pages=()):
    """Run Fandom discovery against canned song pages, collection pages and imageinfo."""
    titles = [page["title"] for page in song_pages]
    members = [{"title": title, "ns": 0} for title in titles]
    with (
        patch.object(fetch, "category", lambda source, title: members if title == "Category:Songs" else []),
        patch.object(
            fetch, "pages", lambda source, requested: song_pages if requested == titles else list(collection_pages)
        ),
        patch.object(fetch, "imageinfo", lambda source, requested: infos),
    ):
        return fetch.discover_fandom()


def png(color, width=64, height=48):
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, "PNG")
    return buffer.getvalue()


class FakeResponse:
    def __init__(self, url, status=200, content=b"", headers=None):
        self.url, self.status_code, self.content = url, status, content
        self.headers = CaseInsensitiveDict(headers or {})
        self.consumed = 0  # body bytes handed out by iter_content()
        # The other public attributes of a requests.Response, as requests' HTTPAdapter sets them.
        self.encoding = requests.utils.get_encoding_from_headers(self.headers)
        self.history, self.reason, self.cookies, self.elapsed, self.request = [], None, None, timedelta(0), None

    def json(self):
        return json.loads(self.content)

    @property
    def text(self):
        return self.content.decode("utf-8")

    @property
    def is_redirect(self):
        return "location" in self.headers and self.status_code in (301, 302, 303, 307, 308)

    def iter_content(self, chunk_size=1):
        for start in range(0, len(self.content), chunk_size):
            chunk = self.content[start : start + chunk_size]
            self.consumed += len(chunk)
            yield chunk

    def close(self):
        pass

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Error for url: {self.url}", response=self)


# Only its get_redirect_target() is used: FakeWeb reads the Location of each redirect with it, as Session.send does.
REQUESTS_SESSION = requests.Session()


class FakeWeb:
    """Stands in for requests.get. A route is bytes (200), a (status, body, headers) tuple, or a list of these served
    in turn (the last one repeats); any other URL behaves as if the network were down. Like requests, it follows a
    redirect (a 3xx with a Location) unless allow_redirects=False, and like Session.send it runs the response hooks on
    every response, then reads the Location of every redirect, followed or not, so it raises UnicodeDecodeError for one
    that is not UTF-8 before it returns the response. Every request is recorded in calls, its query parameters in
    params, its allow_redirects and stream options in options, and every response in responses. With a limit, a
    request past that many fails the test, so a client that would never stop asking cannot hang it."""

    def __init__(self):
        self.routes, self.calls, self.params, self.options, self.responses = {}, [], [], [], []
        self.limit = None

    def __call__(self, url, params=None, headers=None, timeout=None, allow_redirects=True, stream=False, hooks=None):
        for _ in range(30):  # requests' default max_redirects
            if self.limit is not None and len(self.calls) >= self.limit:
                raise AssertionError(f"Still requesting after {self.limit} requests: {url}")
            self.calls.append(url)
            self.params.append(params)
            self.options.append({"allow_redirects": allow_redirects, "stream": stream})
            route = self.routes.get(url)
            if isinstance(route, list):
                route = route.pop(0) if len(route) > 1 else route[0]
            if route is None:
                raise requests.ConnectionError(f"offline: {url}")
            status, body, served = route if isinstance(route, tuple) else (200, route, {"Content-Type": "image/png"})
            response = FakeResponse(url, status, body, served)
            self.responses.append(response)
            requests.hooks.dispatch_hook("response", hooks, response)
            REQUESTS_SESSION.get_redirect_target(response)
            if not (allow_redirects and response.is_redirect):
                return response
            url = urljoin(url, response.headers["Location"])
        raise requests.TooManyRedirects(f"Exceeded 30 redirects: {url}")


class FetcherRun(unittest.TestCase):
    """Runs fetch_wikis.main() against a temporary repository root and the fake web."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.web, self.sleeps, self.reports = FakeWeb(), [], []
        for patcher in (
            patch.object(fetch, "ROOT", self.root),
            patch.object(fetch.requests, "get", self.web),
            patch.object(fetch.time, "sleep", self.sleeps.append),
            patch.object(fetch, "report", self.reports.append),
            # No test starts with requests that an earlier one counted towards the quota of BWIKI's API host.
            patch.object(fetch, "EDGEONE_REQUESTS", collections.defaultdict(list)),
            patch.object(fetch, "fetch_illustrator_index", lambda manifest: None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        dump(
            self.root / MANIFEST,
            {
                "schema_version": 1,
                "fetched_at": "2026-01-01T00:00:00Z",
                "failures": [],
                "assets": [],
                "sources": [{**fetch.SOURCES[key], "status": "complete"} for key in ("fandom", "bwiki")],
            },
        )

    def offer(self, name, payload, **extra):
        """A BWIKI candidate for the file name whose download URL, under BWIKI's image path, serves payload."""
        url = f"{BWIKI_IMAGES}{hashlib.sha1(payload).hexdigest()}/{quote(name)}"
        self.web.routes[url] = payload
        with Image.open(io.BytesIO(payload)) as image:
            width, height = image.size
        info = {
            **image_info(width, height, name),
            "url": url,
            "size": len(payload),
            "sha1": hashlib.sha1(payload).hexdigest(),
        }
        return {
            "source": "bwiki",
            "file_title": "文件:" + name,
            "info": info,
            "kind": "song_art",
            "song_titles": [name.rsplit(".", 1)[0]],
            "collections": [],
            "related_pages": [],
            **extra,
        }

    def read(self, relative):
        return json.loads((self.root / relative).read_text(encoding="utf-8"))

    def run_main(self, *args):
        with patch.object(sys, "argv", ["fetch_wikis.py", *args]), patch("builtins.print"):
            return fetch.main()

    def resume(self, *candidates, workers=1):
        dump(
            self.root / DISCOVERY,
            {"schema_version": 1, "fetched_at": "2026-02-02T00:00:00Z", "candidates": list(candidates)},
        )
        self.run_main("--resume", "--workers", str(workers))
        return self.read(MANIFEST)


class CarryForwardTests(FetcherRun):
    def by_title(self, manifest):
        return {record["title"]: record for record in manifest["assets"]}

    def test_removed_candidate_keeps_its_record_and_file(self):
        kept, gone = self.offer("Kept.png", png("red")), self.offer("Gone.png", png("blue"))
        before = self.by_title(self.resume(kept, gone))["Gone"]
        manifest = self.resume(kept)
        records = self.by_title(manifest)
        self.assertEqual(records["Gone"], {**before, "upstream_status": "removed"})
        self.assertNotIn("upstream_status", records["Kept"])
        self.assertTrue((self.root / before["path"]).is_file())
        self.assertEqual(manifest["failures"], [])
        # When the candidate comes back, so does a plain record.
        self.assertEqual(self.by_title(self.resume(kept, gone))["Gone"], before)

    def test_reupload_keeps_the_previous_version_as_superseded(self):
        old = self.offer("Art.png", png("red"))
        first = self.resume(old)["assets"][0]
        new = self.offer("Art.png", png("green"))
        manifest = self.resume(new)
        records = {record["id"]: record for record in manifest["assets"]}
        previous_id = first["id"] + ":" + first["sha256"][:12]
        self.assertEqual(sorted(records), [first["id"], previous_id])
        self.assertEqual(records[first["id"]]["wiki_sha1"], new["info"]["sha1"])
        self.assertNotIn("upstream_status", records[first["id"]])
        self.assertEqual(
            records[previous_id],
            {**first, "id": previous_id, "upstream_status": "superseded", "superseded_by": first["id"]},
        )
        self.assertTrue(all((self.root / record["path"]).is_file() for record in records.values()))
        self.assertNotEqual(records[first["id"]]["path"], first["path"])
        # Resuming the same snapshot again changes nothing.
        self.assertEqual(self.resume(new)["assets"], manifest["assets"])

    def test_revert_to_an_earlier_upload_keeps_one_record_of_its_file(self):
        first = self.resume(self.offer("Art.png", png("red")))["assets"][0]
        green = self.resume(self.offer("Art.png", png("green")))["assets"][0]
        # Upstream reverts to the first upload: the canonical record holds its file again, and only the green version
        # stays superseded; the red one is not also kept as "superseded by" a record of the same file.
        manifest = self.resume(self.offer("Art.png", png("red")))
        records = {record["id"]: record for record in manifest["assets"]}
        green_id = first["id"] + ":" + green["sha256"][:12]
        self.assertEqual(sorted(records), [first["id"], green_id])
        self.assertEqual(
            (records[first["id"]]["path"], records[first["id"]]["sha256"]), (first["path"], first["sha256"])
        )
        self.assertNotIn("upstream_status", records[first["id"]])
        self.assertEqual(
            {**records[green_id], "fetched_at": None},
            {
                **green,
                "fetched_at": None,
                "id": green_id,
                "upstream_status": "superseded",
                "superseded_by": first["id"],
            },
        )
        files = {path.relative_to(self.root).as_posix() for path in (self.root / "assets").rglob("*") if path.is_file()}
        self.assertEqual(sorted(record["path"] for record in records.values()), sorted(files))
        # Resuming the reverted snapshot again changes nothing.
        self.assertEqual(self.resume(self.offer("Art.png", png("red")))["assets"], manifest["assets"])

    def test_verified_rerun_takes_the_mapping_fields_of_the_snapshot(self):
        # A wiki edit can change the illustrator credit, the variant note, the mapping or the file metadata without
        # touching the file. A verified re-run follows the snapshot in every direction, with the key order a fresh
        # download of the same candidate has.
        payload = png("red")
        steps = [
            {"artist": "A", "variant_note": "v", "extmetadata": {"ObjectName": {"value": "Old"}}},
            {"artist": "B", "extmetadata": {"ObjectName": {"value": "New"}}},
            {"mapping_method": "Exact normalized song title / image filename match"},
            {},
            {"artist": "A", "variant_note": "v", "extmetadata": {"ObjectName": {"value": "Old"}}},
        ]
        for index, fields in enumerate(steps):
            with self.subTest(step=index):
                extra = {key: value for key, value in fields.items() if key != "extmetadata"}
                offered = self.offer("Art.png", payload, **extra)
                if "extmetadata" in fields:
                    offered["info"]["extmetadata"] = fields["extmetadata"]
                calls = len(self.web.calls)
                record = self.resume(offered)["assets"][0]
                if index:
                    self.assertEqual(len(self.web.calls), calls)  # verified from the file on disk
                for field in ("artist", "variant_note", "mapping_method"):
                    self.assertEqual(record.get(field), offered.get(field), field)
                self.assertEqual(record.get("wiki_extmetadata"), fields.get("extmetadata"))
                fresh = fetch.download(offered, {})
                self.assertEqual(list(record), list(fresh))
                self.assertEqual({**record, "fetched_at": None}, {**fresh, "fetched_at": None})

    def test_revert_does_not_rewrite_the_file_of_another_record(self):
        # The superseded record of the first upload still points at its file, which holds the reverted bytes already:
        # rewriting it would truncate another record's file if the run died mid-write.
        first = self.resume(self.offer("Art.png", png("red")))["assets"][0]
        self.resume(self.offer("Art.png", png("green")))
        written, write_bytes, replace = [], Path.write_bytes, os.replace

        def spy_write_bytes(path, data):
            written.append(Path(path))
            return write_bytes(path, data)

        def spy_replace(source, target):
            written.append(Path(target))
            return replace(source, target)

        with patch.object(Path, "write_bytes", spy_write_bytes), patch.object(fetch.os, "replace", spy_replace):
            manifest = self.resume(self.offer("Art.png", png("red")))
        self.assertIn(first["path"], [record["path"] for record in manifest["assets"]])
        self.assertNotIn(self.root / first["path"], written)
        self.assertEqual(hashlib.sha256((self.root / first["path"]).read_bytes()).hexdigest(), first["sha256"])

    def test_an_interrupted_image_write_leaves_no_partial_file(self):
        candidate = self.offer("Art.png", png("red"))
        with patch.object(fetch.os, "replace", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            fetch.download(candidate, {})
        self.assertEqual([path for path in (self.root / "assets").rglob("*") if path.is_file()], [])
        # A target that already holds other bytes (a damaged copy being replaced) keeps them, untruncated.
        record = fetch.download(candidate, {})
        target = self.root / record["path"]
        target.write_bytes(b"damaged copy")
        with patch.object(fetch.os, "replace", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            fetch.download(candidate, {})
        self.assertEqual(target.read_bytes(), b"damaged copy")
        self.assertEqual([path.name for path in target.parent.iterdir()], [target.name])

    def test_failed_redownload_keeps_the_verified_record(self):
        old = self.offer("Art.png", png("red"))
        first = self.resume(old)["assets"][0]
        new = self.offer("Art.png", png("green"))
        routes = dict(self.web.routes)
        self.web.routes.clear()  # the CDN is unreachable
        manifest = self.resume(new)
        self.assertEqual(manifest["assets"], [{**first, "upstream_status": "fetch_failed"}])
        self.assertEqual([failure["title"] for failure in manifest["failures"]], ["文件:Art.png"])
        self.assertEqual({source["id"]: source["status"] for source in manifest["sources"]}["wikis:bwiki"], "partial")
        self.assertEqual(self.run_main("--resume"), 1)
        # A later successful retry supersedes the old version instead of dropping it.
        self.web.routes.update(routes)
        records = {record["id"]: record for record in self.resume(new)["assets"]}
        self.assertEqual(records[first["id"] + ":" + first["sha256"][:12]]["upstream_status"], "superseded")
        self.assertEqual(records[first["id"]]["wiki_sha1"], new["info"]["sha1"])


class CheckpointTests(FetcherRun):
    def test_interrupted_run_leaves_every_previous_record(self):
        candidates = [self.offer(f"Art {index:02}.png", png((index * 4, 0, 0))) for index in range(60)]
        self.assertEqual(len(self.resume(*candidates)["assets"]), 60)
        original, calls = fetch.download, []

        def interrupted(candidate, existing):
            calls.append(candidate)
            if len(calls) == 40:
                raise KeyboardInterrupt  # Ctrl-C after the checkpoint written at 25 results
            return original(candidate, existing)

        with patch.object(fetch, "download", interrupted), self.assertRaises(KeyboardInterrupt):
            self.resume(*candidates)
        self.assertEqual(len(self.read(MANIFEST)["assets"]), 60)

    def test_ctrl_c_cancels_the_queued_downloads_and_keeps_the_finished_ones(self):
        # Ctrl-C reaches the main thread while a worker downloads. The queued downloads are cancelled instead of all
        # running to the end, and every download that finished has its record: none is left as a file without one.
        # A shell starts a background job with SIGINT ignored, and interrupt_main() then does nothing at all. Ctrl-C at
        # a terminal reaches Python's own handler, so the test installs it, whoever started the run.
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous)
        candidates = [self.offer(f"Art {index:02}.png", png((index * 4, 0, 0))) for index in range(60)]
        web, saved, write_json = self.web, threading.Event(), fetch.write_json
        requests_made, lock = itertools.count(1), threading.Lock()

        def saving(relative, data):
            write_json(relative, data)
            saved.set()

        def interrupting(url, **options):
            with lock:  # each request takes its own number, whichever thread makes it, so exactly one is the fifth
                number = next(requests_made)
            if number == 6:
                saved.wait(10)  # the request after Ctrl-C waits until the run has saved the manifest
            response = web(url, **options)
            if number == 5:
                _thread.interrupt_main()
            return response

        with (
            patch.object(fetch.requests, "get", interrupting),
            patch.object(fetch, "write_json", saving),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.resume(*candidates)
        # The interrupted download and at most the one the worker had started; the queued ones were cancelled.
        self.assertLessEqual(len(self.web.calls), 5 + 1)
        files = {path.relative_to(self.root).as_posix() for path in (self.root / "assets").rglob("*") if path.is_file()}
        self.assertGreaterEqual(len(files), 5)
        self.assertEqual({record["path"] for record in self.read(MANIFEST)["assets"]}, files)

    def test_an_early_interrupt_keeps_the_failures_of_the_candidates_it_did_not_reach(self):
        # Ctrl-C before the first periodic checkpoint still saves the manifest. A candidate the run has not reached
        # keeps its record (fetch_failed) and its entry in failures, which explains the status; a candidate the run
        # reached has only this run's outcome.
        names = ("Kept", "Back", "Again", "Waiting", "Queued")
        first = {name: self.offer(f"{name}.png", png((index * 40, 0, 0))) for index, name in enumerate(names)}
        self.resume(*first.values())

        def gone(name, where):
            """The candidate re-uploaded (a new SHA-1) at a URL that does not answer."""
            return {**first[name], "info": {**first[name]["info"], "sha1": "e" * 40, "url": BWIKI_IMAGES + where}}

        failing = [first["Kept"], *(gone(name, f"gone/{name}.png") for name in names[1:])]
        previous = self.resume(*failing)
        self.assertEqual(
            [row["title"] for row in previous["failures"]], sorted(f"文件:{name}.png" for name in names[1:])
        )
        back = self.offer("Back.png", png("green"))  # the re-upload of Back answers now
        current = [first["Kept"], back, gone("Again", "moved/Again.png"), failing[3], failing[4]]

        def interrupted(futures):
            # Collects in submission order; Ctrl-C reaches the main thread before the fourth (Waiting) is collected.
            for index, future in enumerate(futures):
                if index == 3:
                    raise KeyboardInterrupt
                concurrent.futures.wait([future])
                yield future

        with patch.object(fetch, "as_completed", interrupted), self.assertRaises(KeyboardInterrupt):
            self.resume(*current)
        saved = self.read(MANIFEST)
        self.assertEqual(
            [(row["title"], row["url"]) for row in saved["failures"]],
            [
                ("文件:Again.png", BWIKI_IMAGES + "moved/Again.png"),  # this run's failure only
                ("文件:Queued.png", BWIKI_IMAGES + "gone/Queued.png"),  # the previous run's, kept as it was
                ("文件:Waiting.png", BWIKI_IMAGES + "gone/Waiting.png"),
            ],
        )
        earlier = {row["title"]: row for row in previous["failures"]}
        self.assertEqual(saved["failures"][1:], [earlier["文件:Queued.png"], earlier["文件:Waiting.png"]])
        # Every fetch_failed record sits next to its entry in failures.
        failed = sorted(
            record["title"] for record in saved["assets"] if record.get("upstream_status") == "fetch_failed"
        )
        self.assertEqual(failed, ["Again", "Queued", "Waiting"])
        # Run to the end, the manifest lists this run's failures only.
        manifest = self.resume(*current)
        self.assertEqual(
            [row["title"] for row in manifest["failures"]], ["文件:Again.png", "文件:Queued.png", "文件:Waiting.png"]
        )
        self.assertEqual(manifest["failures"][0]["url"], BWIKI_IMAGES + "moved/Again.png")

    def test_manifest_write_is_atomic(self):
        fetch.write_json(MANIFEST, {"assets": ["kept"]})
        with patch.object(fetch.os, "replace", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            fetch.write_json(MANIFEST, {"assets": []})
        self.assertEqual(self.read(MANIFEST), {"assets": ["kept"]})
        self.assertEqual([path.name for path in (self.root / MANIFEST).parent.iterdir()], ["wikis.json"])


class DiscoveryRun(FetcherRun):
    FANDOM_STATS = {"song_pages": 1, "collection_pages": 0, "excluded": []}
    BWIKI_STATS = {"song_pages": 0, "allimages_count": 1, "excluded_large_images": []}

    def discover(self, *args):
        """Run main() with canned discovery results; returns the mock standing in for fetch_song_keys."""
        candidate = self.offer("Art.png", png("red"))
        with (
            patch.object(fetch, "discover_fandom", return_value=([], [song("Art")], self.FANDOM_STATS)),
            patch.object(fetch, "discover_bwiki", return_value=([candidate], [], self.BWIKI_STATS)),
            patch.object(fetch, "fetch_song_keys") as song_keys,
        ):
            self.run_main(*args)
        return song_keys


class ModeTests(DiscoveryRun):
    def test_metadata_only_leaves_song_keys_and_images_alone(self):
        manifest = (self.root / MANIFEST).read_bytes()
        self.discover("--metadata-only").assert_not_called()
        self.assertEqual(self.web.calls, [])
        self.assertEqual((self.root / MANIFEST).read_bytes(), manifest)
        self.assertEqual(
            sorted(path.name for path in (self.root / "data/sources").iterdir()),
            ["wiki-discovery.json", "wiki-song-index.json", "wikis.json"],
        )
        self.assertEqual([row["file_title"] for row in self.read(DISCOVERY)["candidates"]], ["文件:Art.png"])
        self.assertFalse((self.root / "assets").exists())

    def test_full_discovery_still_refreshes_song_keys(self):
        self.discover().assert_called_once_with()
        self.assertEqual([record["title"] for record in self.read(MANIFEST)["assets"]], ["Art"])


class IllustratorIndexTests(DiscoveryRun):
    """The Japanese wiki's illustrator directory, saved as reference data next to the wiki manifest."""

    ENTRY = {
        "id": "wikis:wikiwiki-illustrators",
        "name": "Japanese DEEMO Wiki illustrator directory",
        "url": ILLUSTRATOR_URL,
        "status": "complete",
        "notes": "Reference directory for illustrator provenance; availability is checked without authentication or "
        "challenge bypass.",
        "index_path": ILLUSTRATOR_INDEX,
    }
    INDEX = {
        "schema_version": 1,
        "fetched_at": "2026-10-08T00:00:00Z",
        "source_url": ILLUSTRATOR_URL,
        "rows": [{"type": "h2", "text": "illustrator", "links": []}],
    }

    def setUp(self):
        super().setUp()
        manifest = self.read(MANIFEST)
        dump(self.root / MANIFEST, {**manifest, "sources": [*manifest["sources"], self.ENTRY]})
        dump(self.root / ILLUSTRATOR_INDEX, self.INDEX)
        patcher = patch.object(fetch, "fetch_illustrator_index", FETCH_ILLUSTRATOR_INDEX)
        patcher.start()
        self.addCleanup(patcher.stop)

    def entry(self):
        (entry,) = [source for source in self.read(MANIFEST)["sources"] if source["id"] == self.ENTRY["id"]]
        return entry

    def test_resume_leaves_the_reference_index_alone(self):
        # --resume works from the saved snapshot; like the song keys, the unrelated reference index is not refetched.
        self.web.routes[ILLUSTRATOR_URL] = (403, b"Forbidden", {})
        manifest = self.resume(self.offer("Art.png", png("red")))
        self.assertNotIn(ILLUSTRATOR_URL, self.web.calls)
        self.assertEqual(self.entry(), self.ENTRY)
        self.assertEqual(self.read(ILLUSTRATOR_INDEX), self.INDEX)
        self.assertEqual(manifest["failures"], [])

    def test_a_failed_or_empty_refresh_keeps_the_saved_index(self):
        # A Cloudflare 403, or a 200 challenge page without the directory, must not replace a good index.
        challenge = b"<html><body><p>Checking your browser...</p></body></html>"
        for status, body in ((403, b"Forbidden"), (200, challenge)):
            with self.subTest(status=status):
                self.web.routes[ILLUSTRATOR_URL] = (status, body, {"Content-Type": "text/html"})
                self.discover()
                self.assertEqual(self.entry(), self.ENTRY)
                self.assertEqual(self.read(ILLUSTRATOR_INDEX), self.INDEX)
                failures = self.read(MANIFEST)["failures"]
                self.assertEqual(
                    [(row["source_id"], row["stage"]) for row in failures], [(self.ENTRY["id"], "reference_index")]
                )

    def test_a_refresh_redirected_off_the_site_or_too_large_is_recorded(self):
        # The page is fetched like the API: redirects only to https on wikiwiki.jp, a body of at most 64 MiB.
        page = b'<div id="body"><h2>illustrator</h2></div>'
        for name, route, limit in (
            ("off the site", (302, b"", {"Location": "https://evil.example.test/deemo/"}), fetch.MAX_RESPONSE_BYTES),
            ("too large", (200, page, {"Content-Type": "text/html"}), len(page) - 1),
        ):
            with self.subTest(name), patch.object(fetch, "MAX_RESPONSE_BYTES", limit):
                self.web.routes = {ILLUSTRATOR_URL: route, "https://evil.example.test/deemo/": page}
                self.web.calls.clear()
                self.discover()
                # Requested once, never retried, and the redirect target never requested.
                pages = [url for url in self.web.calls if not url.startswith(BWIKI_IMAGES)]  # not the image downloads
                self.assertEqual(pages, [ILLUSTRATOR_URL])
                self.assertEqual(self.entry(), self.ENTRY)
                self.assertEqual(self.read(ILLUSTRATOR_INDEX), self.INDEX)
                (failure,) = self.read(MANIFEST)["failures"]
                self.assertEqual((failure["source_id"], failure["stage"]), (self.ENTRY["id"], "reference_index"))
                self.assertIn("Refusing", failure["error"])

    def test_full_run_refreshes_the_index(self):
        page = '<div id="body"><h2>illustrator</h2><table><tr><td><a href="/deemo/X">X</a></td></tr></table></div>'
        self.web.routes[ILLUSTRATOR_URL] = (200, page.encode("utf-8"), {"Content-Type": "text/html"})
        self.discover()
        self.assertEqual(
            self.read(ILLUSTRATOR_INDEX)["rows"],
            [
                {"type": "h2", "text": "illustrator", "links": []},
                {"type": "tr", "text": "X", "links": [{"text": "X", "url": "/deemo/X"}]},
            ],
        )
        self.assertEqual(self.entry(), self.ENTRY)
        self.assertEqual([source["id"] for source in self.read(MANIFEST)["sources"]][-1], self.ENTRY["id"])
        self.assertEqual(self.read(MANIFEST)["failures"], [])


class DiscoveryStatsTests(DiscoveryRun):
    def test_discovery_snapshot_records_its_statistics(self):
        self.discover("--metadata-only")
        self.assertEqual(self.read(DISCOVERY)["stats"], {"fandom": self.FANDOM_STATS, "bwiki": self.BWIKI_STATS})

    def test_resume_copies_the_snapshot_statistics_into_the_manifest(self):
        dump(
            self.root / DISCOVERY,
            {
                "schema_version": 1,
                "fetched_at": "2026-03-03T00:00:00Z",
                "candidates": [],
                "stats": {"fandom": self.FANDOM_STATS, "bwiki": self.BWIKI_STATS},
            },
        )
        self.run_main("--resume")
        discovery = {source["id"]: source.get("discovery") for source in self.read(MANIFEST)["sources"]}
        self.assertEqual(discovery["wikis:bwiki"], {**self.BWIKI_STATS, "snapshot_fetched_at": "2026-03-03T00:00:00Z"})
        self.assertEqual(
            discovery["wikis:fandom"], {**self.FANDOM_STATS, "snapshot_fetched_at": "2026-03-03T00:00:00Z"}
        )

    def test_resume_of_a_snapshot_without_statistics_keeps_the_previous_ones(self):
        manifest = self.read(MANIFEST)
        manifest["sources"][1]["discovery"] = {"song_pages": 182, "allimages_count": 480, "excluded_large_images": []}
        dump(self.root / MANIFEST, manifest)
        self.resume()
        self.assertEqual(self.read(MANIFEST)["sources"][1]["discovery"], manifest["sources"][1]["discovery"])


class GetTests(FetcherRun):
    """get() fetches this script's fixed URLs (the wikis' api.php, the DeemoSongs JSON, the illustrator index): it
    follows redirects only to https on the URL's own host, at most MAX_REDIRECTS of them, and reads at most
    MAX_RESPONSE_BYTES of a body. Anything else is refused at once, before more is requested or read, and not retried."""

    URL = "https://wiki.biligame.com/deemo/api.php"

    def test_a_response_over_the_size_limit_is_refused_before_more_is_read(self):
        self.assertEqual(fetch.MAX_RESPONSE_BYTES, 64 * 1024 * 1024)
        body = json.dumps({"query": {"pages": {}}}).encode()
        with patch.object(fetch, "MAX_RESPONSE_BYTES", len(body) - 1):
            # Streamed: the read stops at the chunk that crosses the limit.
            self.web.routes[self.URL] = (200, body + bytes(3 * fetch.CHUNK_BYTES), {})
            with self.assertRaisesRegex(fetch.RefusedDownload, "limit"):
                fetch.api("bwiki", list="allimages")
            (response,) = self.web.responses
            self.assertLessEqual(response.consumed, fetch.CHUNK_BYTES)
            # Declared: a Content-Length over the limit is refused before the body is read.
            self.web.routes[self.URL] = (200, body, {"Content-Length": str(len(body))})
            with self.assertRaisesRegex(fetch.RefusedDownload, "limit"):
                fetch.get(self.URL)
            self.assertEqual(self.web.responses[-1].consumed, 0)
        self.assertEqual((len(self.web.calls), self.sleeps), (2, []))  # never retried
        with patch.object(fetch, "MAX_RESPONSE_BYTES", len(body)):
            self.assertEqual(fetch.api("bwiki", list="allimages"), {"query": {"pages": {}}})
        self.assertEqual(self.web.options[-1], {"allow_redirects": False, "stream": True})

    def test_a_real_response_serves_the_bytes_read_under_the_limit(self):
        # requests.Response objects with a body stream, as requests builds them: .content, .text and .json() must serve
        # the bytes read under the limit, decoded as requests decodes them. The responses refuse a write to their
        # private attributes from outside requests, so this holds through requests' public interface alone.
        class PublicOnly(requests.Response):
            def __setattr__(self, name, value):
                writer = sys._getframe(1).f_globals.get("__name__", "")
                if name.startswith("_") and writer.partition(".")[0] != "requests":
                    raise AssertionError(f"{writer} set the private requests.Response.{name}")
                super().__setattr__(name, value)

        def answer(body, content_type):
            def get(url, **options):
                response = PublicOnly()
                response.status_code, response.url, response.raw = 200, url, io.BytesIO(body)
                if content_type is not None:
                    response.headers["Content-Type"] = content_type
                response.encoding = requests.utils.get_encoding_from_headers(response.headers)
                return response

            return patch.object(fetch.requests, "get", get)

        page = "<h2>アーティスト別リスト</h2>".encode()
        with answer(page, "text/html; charset=UTF-8"):
            response = fetch.get(ILLUSTRATOR_URL)
        self.assertEqual((response.content, response.text), (page, page.decode()))
        with answer(page, "text/html"):  # no charset: requests reads text/* as ISO-8859-1
            self.assertEqual(fetch.get(ILLUSTRATOR_URL).text, page.decode("latin-1"))
        data = {"query": {"pages": {"1": {"title": "文件:A.png"}}}}
        with answer(json.dumps(data, ensure_ascii=False).encode(), "application/json"):
            self.assertEqual(fetch.api("bwiki", list="allimages"), data)
        with answer(json.dumps(data, ensure_ascii=False).encode("utf-16"), None):  # requests guesses JSON's encoding
            self.assertEqual(fetch.api("bwiki", list="allimages"), data)
        with answer(page, "text/html"), patch.object(fetch, "MAX_RESPONSE_BYTES", len(page) - 1):
            with self.assertRaisesRegex(fetch.RefusedDownload, "limit"):
                fetch.get(ILLUSTRATOR_URL)

    def test_the_response_with_body_returns_has_the_public_fields_and_no_private_state(self):
        # get() hands back with_body()'s Response. It must carry every public field of the original other than the body
        # (status, headers and URL included, though no caller reads them today), and set nothing private: each private
        # attribute is what requests.Response() starts with, so requests reads the body from raw as from any response.
        original = requests.Response()
        original.status_code, original.url, original.reason = 203, ILLUSTRATOR_URL, "Non-Authoritative Information"
        original.headers.update({"Content-Type": "text/html; charset=UTF-8", "X-Test": "1"})
        original.encoding, original.elapsed, original.history = "UTF-8", timedelta(seconds=3), [requests.Response()]
        original.request = requests.Request("GET", ILLUSTRATOR_URL).prepare()
        original.cookies.set("test", "1")
        body = "<h2>アーティスト別リスト</h2>".encode()
        served = fetch.with_body(original, body)
        self.assertIsInstance(served, requests.Response)
        self.assertIsNot(served, original)
        fresh = vars(requests.Response())
        self.assertEqual(
            {name: value for name, value in vars(served).items() if name.startswith("_")},
            {name: value for name, value in fresh.items() if name.startswith("_")},
        )
        public = ("status_code", "headers", "url", "history", "encoding", "reason", "cookies", "elapsed", "request")
        for field in public:
            with self.subTest(field=field):
                self.assertNotEqual(getattr(original, field), fresh[field])  # so a field left out is noticed
                self.assertEqual(getattr(served, field), getattr(original, field))
        self.assertEqual((served.content, served.text, served.ok), (body, body.decode(), True))

    def test_a_redirect_on_the_same_host_is_followed(self):
        moved = "https://wiki.biligame.com/deemo/w/api.php?action=query&format=json"
        self.web.routes = {
            self.URL: (301, b"", {"Location": "/deemo/w/api.php?action=query&format=json"}),
            moved: b"{}",
        }
        self.assertEqual(fetch.api("bwiki", list="allimages"), {})
        self.assertEqual(self.web.calls, [self.URL, moved])
        # The Location carries its own query; the parameters are sent with the first request only.
        self.assertEqual(self.web.params[0]["list"], "allimages")
        self.assertIsNone(self.web.params[1])
        self.assertEqual(self.web.options, [{"allow_redirects": False, "stream": True}] * 2)

    def test_a_redirect_off_the_host_or_off_https_is_refused(self):
        for location in (
            "https://evil.example.test/deemo/api.php",
            "//evil.example.test/deemo/api.php",
            "http://wiki.biligame.com/deemo/api.php",
            "https://wiki.biligame.com:8443/deemo/api.php",
            "https://user@wiki.biligame.com/deemo/api.php",
            "https://patchwiki.biligame.com/deemo/api.php",  # a sibling host of the same site
            "https://wiki.biligame.com.evil.example.test/deemo/api.php",
            "https://wiki.biligame.com\\@evil.example.test/deemo/api.php",
            "https://127.0.0.1/deemo/api.php",
        ):
            with self.subTest(location=location):
                target = urljoin(self.URL, location)
                self.web.routes = {self.URL: (302, b"", {"Location": location}), target: b"{}"}
                self.web.calls.clear()
                with self.assertRaisesRegex(fetch.RefusedDownload, "Refusing a request off wiki.biligame.com"):
                    fetch.api("bwiki", list="allimages")
                self.assertEqual(self.web.calls, [self.URL])
                self.assertEqual(self.sleeps, [])

    def test_a_redirect_loop_is_cut_off(self):
        self.web.routes[self.URL] = (302, b"", {"Location": self.URL})
        with self.assertRaisesRegex(fetch.RefusedDownload, "redirects"):
            fetch.get(self.URL)
        self.assertEqual(self.web.calls, [self.URL] * (fetch.MAX_REDIRECTS + 1))

    def test_a_url_on_another_host_as_written_is_refused_though_requests_sends_it_to_the_host(self):
        # urllib3 ends the authority at a backslash, so requests sends this URL to the host itself (as "/%5Cdeemo/..."),
        # while urlsplit reads "wiki.biligame.com\deemo" as its host. With no "@", port or other scheme to give it
        # away, only on_host()'s comparison of the hostname as written refuses it.
        host = "wiki.biligame.com"
        for url in ("https://wiki.biligame.com\\deemo/api.php", "https://wiki.biligame.com\\"):
            with self.subTest(url=url):
                sent = requests.Request("GET", url).prepare().url
                self.assertEqual((urlsplit(sent).hostname, urlsplit(url).port), (host, None))
                self.assertNotIn("@", url)
                self.assertFalse(fetch.on_host(url, host))
        self.assertTrue(fetch.on_host("https://WIKI.biligame.com/deemo/api.php", host))  # case alone is no difference


class RetryTests(FetcherRun):
    """The retries of get() for BWIKI's API host, whose rate limiting has a schedule of its own, and for any other
    host (OTHER). An image download retries like any other host
    (DownloadGuardTests.test_rate_limiting_fails_the_candidate_without_trying_its_other_urls)."""

    URL = "https://wiki.biligame.com/deemo/api.php"
    OTHER = fetch.SOURCES["fandom"]["api_url"]
    # The waits after each rate-limited attempt but the last: of a request to BWIKI's API host, and of any other.
    EDGEONE_WAITS = [300] * 9
    WAITS = [5, 10, 20, 30, 30]

    def setUp(self):
        super().setUp()
        self.web.limit = 20  # retried() loops until it returns or raises; a broken bound fails here instead of hanging

    def restart(self, route, url=URL):
        for log in (self.web.calls, self.sleeps, self.reports):
            log.clear()
        self.web.routes[url] = route

    def test_only_a_host_with_an_edgeone_quota_has_the_long_schedule(self):
        """The 45 minutes are for the host that EdgeOne blocks for 30: a Fandom API query, the DeemoSongs mapping, the
        illustrator index and an image download still give up after 95 s, and a Retry-After stays capped at 30 s."""
        long = (fetch.EDGEONE_ATTEMPTS, fetch.EDGEONE_WAIT, fetch.EDGEONE_WAIT)
        short = (fetch.RATE_LIMIT_ATTEMPTS, fetch.RATE_LIMIT_DELAY, fetch.MAX_RETRY_AFTER)
        self.assertEqual((long, short), ((10, 300, 300), (6, 5, 30)))
        for host in fetch.EDGEONE_QUOTA:
            self.assertEqual(fetch.rate_limit_schedule(host), long)
        for host in ("deemo.fandom.com", "raw.githubusercontent.com", "wikiwiki.jp", "patchwiki.biligame.com", None):
            self.assertEqual(fetch.rate_limit_schedule(host), short)
        for status in (429, 567):
            with self.subTest(status=status):
                self.restart((status, b"", {}), self.OTHER)
                with self.assertRaises(requests.HTTPError):
                    fetch.get(self.OTHER)
                self.assertEqual((len(self.web.calls), self.sleeps), (len(self.WAITS) + 1, self.WAITS))
        self.restart(
            [(429, b"", {"Retry-After": "86400"}), (503, b"", {"Retry-After": "86400"}), (200, b"", {})], self.OTHER
        )
        fetch.get(self.OTHER)
        self.assertEqual(self.sleeps, [fetch.MAX_RETRY_AFTER, fetch.MAX_RETRY_AFTER])

    def test_bwiki_edgeone_567_is_retried(self):
        self.web.routes[self.URL] = [(567, b"", {}), (200, b"{}", {})]
        self.assertEqual(fetch.get(self.URL).content, b"{}")
        self.assertEqual((len(self.web.calls), self.sleeps), (2, [300]))

    def test_rate_limiting_is_waited_out_longer_than_a_server_error(self):
        # The source check of 2026-10-19 stopped at a third 567 in a row from BWIKI, 1 s and 2 s after the first.
        for status in (429, 567):
            with self.subTest(status=status):
                self.restart([(status, b"", {})] * len(self.EDGEONE_WAITS) + [(200, b"{}", {})])
                self.assertEqual(fetch.get(self.URL).content, b"{}")
                self.assertEqual((len(self.web.calls), self.sleeps), (len(self.EDGEONE_WAITS) + 1, self.EDGEONE_WAITS))

    def test_a_page_read_outlasts_the_block_measured_on_bwiki(self):
        """The source checks of 2026-10-26, 2026-11-09 and 2026-11-30 stopped at a sixth 567 in a row, 95 s after the
        first. Measured from GitHub's runners on 2026-11-30, EdgeOne blocked an address for 20 to 30 minutes; before
        that, a blocked runner was answered again only when the host name resolved to BWIKI's other CDN, up to ten
        minutes later. A runner blocked 10 s before this script first asked (run 46442452715) was still refused at the
        seventh attempt, 30 minutes on, and answered at the eighth, 35 minutes on, then the last attempt there was. A
        page read asks again every five minutes, twice in the ten minutes over which EdgeOne answers five requests,
        and still once after the 40 minutes that a block may last if those first attempts start it anew."""
        self.assertEqual(fetch.EDGEONE_ATTEMPTS, len(self.EDGEONE_WAITS) + 1)
        self.assertEqual(set(self.EDGEONE_WAITS), {fetch.EDGEONE_WAIT})
        block = 30 * 60
        for answered_after, asked_at in (
            (600, [0, 300, 600]),  # the other CDN takes over ten minutes later
            (block, [0, 300, 600, 900, 1200, 1500, 1800]),  # EdgeOne's own block ends
            (block + 310, [0, 300, 600, 900, 1200, 1500, 1800, 2100, 2400]),  # the block of run 46442452715, and more
        ):
            with self.subTest(answered_after=answered_after):
                self.sleeps.clear()
                asked = []  # the seconds waited before each request; the first request is the one EdgeOne blocks

                def answer(url, *, asked=asked, answered_after=answered_after, **options):
                    asked.append(sum(self.sleeps))
                    return FakeResponse(url, *((567, b"") if asked[-1] < answered_after else (200, b"{}")))

                with patch.object(fetch.requests, "get", answer):
                    self.assertEqual(fetch.get(self.URL).content, b"{}")
                self.assertEqual(asked, asked_at)
        # A block that every attempt of its first ten minutes started anew ends 40 minutes after the first attempt at
        # the latest: one more attempt comes after that.
        self.assertGreater(sum(self.EDGEONE_WAITS), block + 600)

    def test_retry_after_is_honoured_up_to_a_cap(self):
        self.web.routes[self.URL] = [
            (429, b"", {"Retry-After": "7"}),
            (429, b"", {"Retry-After": "86400"}),
            (503, b"", {"Retry-After": "86400"}),
            (200, b"", {}),
        ]
        fetch.get(self.URL)
        self.assertEqual(self.sleeps, [7, fetch.EDGEONE_WAIT, fetch.EDGEONE_WAIT])

    def test_retry_after_may_be_an_http_date(self):
        when = email.utils.format_datetime(datetime.now(timezone.utc) + timedelta(seconds=20), usegmt=True)
        self.web.routes[self.URL] = [(503, b"", {"Retry-After": when}), (200, b"", {})]
        fetch.get(self.URL)
        self.assertTrue(5 <= self.sleeps[0] <= 20, self.sleeps)

    def test_attempts_are_bounded_and_client_errors_fail_at_once(self):
        for route, error, sleeps in (
            ((503, b"", {}), requests.HTTPError, [1, 2]),
            (None, requests.ConnectionError, [1, 2]),  # FakeWeb answers a URL without a route as if offline
            ((429, b"", {}), requests.HTTPError, self.EDGEONE_WAITS),
            ((567, b"", {}), requests.HTTPError, self.EDGEONE_WAITS),
            ((404, b"", {}), requests.HTTPError, []),
        ):
            with self.subTest(route=route):
                self.restart(route)
                with self.assertRaises(error):
                    fetch.get(self.URL)
                self.assertEqual((len(self.web.calls), self.sleeps), (len(sleeps) + 1, sleeps))

    def test_rate_limiting_and_other_errors_are_counted_apart(self):
        """Each kind of failure has its own attempts and its own waits, whatever came before it, so BWIKI's API host
        is asked at most ATTEMPTS + EDGEONE_ATTEMPTS - 1 times for one request."""
        limited, server = (567, b"", {}), (503, b"", {})
        for route, sleeps in (
            ([limited, limited, server, (200, b"{}", {})], [300, 300, 1]),
            ([server, server, limited, limited, limited, (200, b"{}", {})], [1, 2, 300, 300, 300]),
            ([limited] * 3 + [server], [300, 300, 300, 1, 2]),  # the third 503 in a row ends it
            ([server] * 2 + [limited] * 9 + [server], [1, 2, *self.EDGEONE_WAITS]),
            ([server] * 2 + [limited], [1, 2, *self.EDGEONE_WAITS]),  # the tenth 567 ends it
        ):
            with self.subTest(route=route):
                self.restart(list(route))  # FakeWeb pops the responses it serves; the subtest keeps the whole route
                if route[-1][0] == 200:
                    self.assertEqual(fetch.get(self.URL).content, b"{}")
                else:
                    with self.assertRaises(requests.HTTPError):
                        fetch.get(self.URL)
                self.assertEqual((len(self.web.calls), self.sleeps), (len(sleeps) + 1, sleeps))
        self.assertEqual(len(self.web.calls), fetch.ATTEMPTS + fetch.EDGEONE_ATTEMPTS - 1)

    def test_every_wait_is_reported_without_the_query(self):
        """A run's log says what each wait was for: the status and host (or the error's class), which attempt of its
        kind it was, and the wait. The query, a batch of 30 titles, stays out of the line."""
        self.web.routes[self.URL] = [(567, b"", {}), (503, b"", {}), (567, b"", {"Retry-After": "7"}), (200, b"{}", {})]
        fetch.get(self.URL, params={"titles": "A|B"})
        self.assertEqual(
            self.reports,
            [
                "HTTP 567 from wiki.biligame.com: rate-limited attempt 1 of 10, the next one in 300 s",
                "HTTP 503 from wiki.biligame.com: failed attempt 1 of 3, the next one in 1 s",
                "HTTP 567 from wiki.biligame.com: rate-limited attempt 2 of 10, the next one in 7 s",
            ],
        )
        self.restart(None)  # FakeWeb answers a URL without a route as if offline, with an error that names no request
        with self.assertRaises(requests.ConnectionError):
            fetch.get(self.URL)
        self.assertEqual(
            self.reports,
            [f"ConnectionError: failed attempt {attempt} of 3, the next one in {attempt} s" for attempt in (1, 2)],
        )
        request = requests.Request("GET", self.URL, params={"titles": "A|B"}).prepare()
        self.assertEqual(fetch.failed_request(requests.Timeout(request=request)), "Timeout from wiki.biligame.com")

    def test_the_report_goes_to_standard_error(self):
        with contextlib.redirect_stderr(io.StringIO()) as stderr, contextlib.redirect_stdout(io.StringIO()) as stdout:
            REPORT("HTTP 567 from wiki.biligame.com: rate-limited attempt 1 of 10, the next one in 300 s")
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(
            stderr.getvalue(), "HTTP 567 from wiki.biligame.com: rate-limited attempt 1 of 10, the next one in 300 s\n"
        )


class Clock:
    """Stands in for the time module inside fetch_wikis: sleep() records the wait and moves monotonic() on by it."""

    def __init__(self):
        self.now, self.sleeps = 0.0, []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class QuotaTests(FetcherRun):
    """BWIKI's API host is asked for no more than EdgeOne answers: five requests of one address within ten minutes, as
    measured on 2026-11-30, when a sixth got the address blocked for 30 minutes. Only the answers of EdgeOne count; the
    host's other CDN answers without a limit. The clock is a fake that sleep() and each request (one second) move on."""

    API = fetch.SOURCES["bwiki"]["api_url"]
    HOST = "wiki.biligame.com"
    # The headers that told the two CDNs' answers apart on 2026-11-30, and those of EdgeOne's block page.
    EDGEONE = {"EO-LOG-UUID": "16044302372592915582", "EO-Cache-Status": "MISS"}
    OTHER_CDN = {"X-NWS-LOG-UUID": "9807692761433355858", "X-Cache-Lookup": "Cache Miss"}
    BLOCKED = (567, b"<!doctype html>", {"Server": "TencentEdgeOne", "EO-LOG-UUID": "5495618331502363963"})
    BODY = json.dumps({"query": {"categorymembers": [], "pages": {}, "allimages": []}}).encode("utf-8")

    def setUp(self):
        super().setUp()
        self.clock, self.asked = Clock(), []
        web = self.web

        def timed(url, **options):
            """The fake web, where each request is sent at the clock's time and answered a second later."""
            self.asked.append(self.clock.now)
            self.clock.now += 1
            return web(url, **options)

        for patcher in (
            patch.object(fetch, "time", self.clock),
            patch.object(fetch.requests, "get", timed),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.limit, self.seconds = fetch.EDGEONE_QUOTA[self.HOST]

    def answer(self, *headers):
        """Serve the API with one 200 answer per set of headers in turn; the last one repeats."""
        self.web.routes[self.API] = [(200, self.BODY, served) for served in headers]

    def test_the_quota_is_the_one_measured_on_bwiki(self):
        self.assertEqual(urlsplit(self.API).hostname, self.HOST)
        self.assertEqual(fetch.EDGEONE_QUOTA, {self.HOST: (5, 630)})
        self.assertGreater(self.seconds, 600)  # the ten minutes over which EdgeOne counted, and a margin
        self.assertEqual(fetch.EDGEONE_HEADER, "EO-LOG-UUID")

    def test_a_sixth_request_waits_until_edgeone_would_answer_it(self):
        self.answer(self.EDGEONE)
        for _ in range(9):
            fetch.get(self.API)
        # Five at once, answered at 1 to 5 s; the sixth 630 s after the first answer, and the rest right behind it.
        self.assertEqual(self.asked, [0, 1, 2, 3, 4, 631, 632, 633, 634])
        self.assertEqual(self.clock.sleeps, [626])
        self.assertEqual(
            self.reports,
            [
                "EdgeOne answered 5 requests to wiki.biligame.com within 630 s, as many as it answers:"
                " the next request in 626 s"
            ],
        )
        # However they are counted, no six requests come within the ten minutes.
        for first, sixth in zip(self.asked, self.asked[self.limit :], strict=False):
            self.assertGreater(sixth - first, 600)

    def test_a_discovery_that_edgeone_answers_waits_once(self):
        """The nine requests of the source check: the category, its 182 pages in seven batches and allimages."""
        members = [{"title": f"Song {index}", "ns": 0} for index in range(182)]
        body = json.dumps({"query": {"categorymembers": members, "pages": {}, "allimages": []}}).encode("utf-8")
        self.web.routes[self.API] = (200, body, self.EDGEONE)
        fetch.discover_bwiki([])
        self.assertEqual(len(self.asked), 9)
        self.assertEqual(self.clock.sleeps, [626])

    def test_the_other_cdn_is_not_counted(self):
        self.answer(self.OTHER_CDN)
        for _ in range(18):
            fetch.get(self.API)
        self.assertEqual((len(self.asked), self.clock.sleeps), (18, []))

    def test_only_the_answers_of_edgeone_count_when_the_cdns_take_turns(self):
        self.answer(*[self.OTHER_CDN] * 3, *[self.EDGEONE] * 5, self.OTHER_CDN)
        for _ in range(8):
            fetch.get(self.API)
        self.assertEqual(self.clock.sleeps, [])  # three answers of the other CDN, then five of EdgeOne
        fetch.get(self.API)
        # EdgeOne answered five within the time, and which CDN answers the next request is not known beforehand.
        self.assertEqual(self.clock.sleeps, [626])
        fetch.get(self.API)
        self.assertEqual(self.clock.sleeps, [626])  # the other CDN answered the ninth: still five of EdgeOne, now old

    def test_a_wait_under_a_second_is_not_reported(self):
        """The requests after the sixth each wait the moment that the answers before them were apart: on 2026-11-30
        that put "the next request in 0 s" into the log three times."""
        self.answer(self.EDGEONE)
        for _ in range(5):
            fetch.get(self.API)
        self.clock.now = 1 + self.seconds - 0.25  # a quarter of a second before the first answer is old enough
        fetch.get(self.API)
        self.assertEqual((self.clock.sleeps, self.reports), ([0.25], []))

    def test_a_request_without_an_answer_counts(self):
        """A timeout or a lost connection may come after EdgeOne received the request, so it counts like an answer of
        EdgeOne; retried() makes the request again after its 1 s and 2 s."""
        self.answer(self.EDGEONE)
        for _ in range(3):
            fetch.get(self.API)
        self.web.routes[self.API] = None  # FakeWeb answers a URL without a route as if offline
        with self.assertRaises(requests.ConnectionError):
            fetch.get(self.API)
        # Three answers and two failures make five; the third attempt waits until 630 s after the first answer.
        self.assertEqual(self.clock.sleeps, [1, 2, 1 + 630 - 8])
        self.assertEqual(self.asked, [0, 1, 2, 3, 5, 631])

    def test_an_answer_older_than_the_time_no_longer_counts(self):
        self.answer(self.EDGEONE)
        for _ in range(5):
            fetch.get(self.API)
        self.clock.now += self.seconds
        for _ in range(5):
            fetch.get(self.API)
        self.assertEqual((len(self.asked), self.clock.sleeps), (10, []))

    def test_a_refusal_counts_and_the_request_made_again_waits_for_the_quota_too(self):
        ok = (200, self.BODY, self.EDGEONE)
        self.web.routes[self.API] = [ok, ok, ok, ok, self.BLOCKED, (200, self.BODY, self.OTHER_CDN)]
        for _ in range(5):
            fetch.get(self.API)
        # EdgeOne answers four requests and refuses the fifth (the address had been used before): five answers, at 1
        # to 5 s. retried() waits its 300 s, and the quota then keeps the request back until 630 s after the first.
        self.assertEqual(self.clock.sleeps, [300, 1 + 630 - 305])
        self.assertEqual(self.asked, [0, 1, 2, 3, 4, 631])
        self.assertEqual(
            self.reports,
            [
                "HTTP 567 from wiki.biligame.com: rate-limited attempt 1 of 10, the next one in 300 s",
                "EdgeOne answered 5 requests to wiki.biligame.com within 630 s, as many as it answers:"
                " the next request in 326 s",
            ],
        )

    def test_the_attempts_after_a_refusal_stay_within_the_quota_on_their_own(self):
        """Blocked from its first request on, a page read asks every 300 s: never six times within the 630 s."""
        self.web.routes[self.API] = [self.BLOCKED] * 6 + [(200, self.BODY, self.EDGEONE)]
        fetch.get(self.API)
        self.assertEqual(self.clock.sleeps, [300] * 6)
        for first, sixth in zip(self.asked, self.asked[self.limit :], strict=False):
            self.assertGreater(sixth - first, self.seconds)

    def test_a_redirect_target_waits_for_the_quota_too(self):
        moved = f"https://{self.HOST}/deemo/w/api.php"
        self.web.routes[moved] = (200, self.BODY, self.EDGEONE)
        self.answer(*[self.EDGEONE] * 4)
        for _ in range(4):
            fetch.get(self.API)
        self.web.routes[self.API] = (302, b"", {"Location": moved, **self.EDGEONE})
        fetch.get(self.API)
        self.assertEqual(self.web.calls[-2:], [self.API, moved])
        self.assertEqual(self.asked, [0, 1, 2, 3, 4, 631])  # the redirect is the fifth answer, its target the sixth

    def test_no_other_host_has_a_quota(self):
        fandom = fetch.SOURCES["fandom"]["api_url"]
        image = BWIKI_IMAGES + "a/ab/Art.png"  # BWIKI serves its images from another host
        self.web.routes[fandom] = (200, self.BODY, self.EDGEONE)
        self.web.routes[image] = (200, png("red"), {"Content-Type": "image/png", **self.EDGEONE})
        for _ in range(6):
            fetch.get(fandom)
            fetch.get_image("bwiki", image, {})
        self.assertEqual((len(self.asked), self.clock.sleeps), (12, []))

    def test_threads_share_one_count(self):
        """Requests that several threads count at once are all kept, so the request after them waits. (Requests still
        on their way are not counted: six threads asking at once would all pass, and get() is not used that way.)"""
        self.answer(self.EDGEONE)
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
            for future in [executor.submit(fetch.get, self.API) for _ in range(5)]:
                future.result(timeout=60)
        fetch.get(self.API)
        self.assertEqual(len(self.clock.sleeps), 1)
        self.assertGreater(self.asked[-1] - min(self.asked), 600)


class DownloadIntegrityTests(FetcherRun):
    """The checks download() makes before it archives bytes, and --resume makes before it reuses a local file."""

    def files(self):
        return sorted(
            path.relative_to(self.root).as_posix() for path in self.root.rglob("assets/**/*") if path.is_file()
        )

    def test_a_smaller_rendition_than_the_wiki_publishes_is_refused(self):
        # A CDN that serves a downscaled rendition (a thumbnail, a negotiated WebP) must not be archived as the file:
        # the record would claim a full-size file that matches the published dimensions.
        offered = self.offer("Art.png", png("red", 32, 24))
        smaller = {**offered, "info": {**offered["info"], "width": 64, "height": 48}}
        with self.assertRaisesRegex(ValueError, r"Unexpected dimensions: \(32, 24\) != \(64, 48\)"):
            fetch.download(smaller, {})
        self.assertEqual(self.files(), [])
        # In a run, the title is a failure and the verified record of the previous upload is carried forward.
        first = self.resume(self.offer("Art.png", png("red")))["assets"][0]
        reupload = self.offer("Art.png", png("green", 32, 24))
        manifest = self.resume({**reupload, "info": {**reupload["info"], "width": 64, "height": 48}})
        self.assertEqual(manifest["assets"], [{**first, "upstream_status": "fetch_failed"}])
        self.assertEqual([failure["title"] for failure in manifest["failures"]], ["文件:Art.png"])
        self.assertIn("Unexpected dimensions", manifest["failures"][0]["error"])
        self.assertEqual(self.files(), [first["path"]])

    def test_resume_downloads_a_damaged_local_file_again(self):
        candidate = self.offer("Art.png", png("red"))
        first = self.resume(candidate)["assets"][0]
        path = self.root / first["path"]
        damaged = bytearray(path.read_bytes())
        damaged[len(damaged) // 2] ^= 1
        path.write_bytes(bytes(damaged))
        calls = len(self.web.calls)
        again = self.resume(candidate)["assets"][0]
        self.assertGreater(len(self.web.calls), calls)  # the SHA-256 of the local file no longer matches
        self.assertEqual(again["sha256"], first["sha256"])
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), again["sha256"])

    def test_a_payload_with_a_broken_checksum_is_refused(self):
        # A PNG whose IDAT checksum is wrong opens, and reports its size, but fails Image.verify().
        raw = bytearray(png("red"))
        start = raw.index(b"IDAT") - 4
        (length,) = struct.unpack(">I", raw[start : start + 4])
        raw[start + 8 + length] ^= 0xFF
        manifest = self.resume(self.offer("Art.png", bytes(raw)))
        self.assertEqual(manifest["assets"], [])
        self.assertEqual([failure["title"] for failure in manifest["failures"]], ["文件:Art.png"])
        self.assertIn("broken PNG file", manifest["failures"][0]["error"])
        self.assertEqual(self.files(), [])

    def test_a_truncated_jpeg_or_gif_is_refused(self):
        for image_format in ("JPEG", "GIF"):
            with self.subTest(image_format):
                buffer = io.BytesIO()
                Image.effect_noise((64, 48), 80).save(buffer, image_format)
                candidate = self.offer("Art.png", buffer.getvalue()[: len(buffer.getvalue()) // 2])
                with self.assertRaises(OSError):
                    fetch.download(candidate, {})
                self.assertEqual(self.files(), [])

    def test_an_eps_is_refused_before_ghostscript_sees_it(self):
        buffer = io.BytesIO()
        Image.new("RGB", (4, 4)).save(buffer, "EPS")
        candidate = self.offer("Art.png", buffer.getvalue())
        with patch("PIL.EpsImagePlugin.Ghostscript") as ghostscript, self.assertRaisesRegex(ValueError, "EPS"):
            fetch.download(candidate, {})
        ghostscript.assert_not_called()


class DownloadGuardTests(FetcherRun):
    """An image download goes only over https to the wiki's own image path (DOWNLOAD_LOCATIONS in
    scripts/check_sources.py), for the first URL and every redirect, and reads at most MAX_IMAGE_BYTES. The snapshot it
    downloads from comes from a job that runs third-party code, so nothing else in it is trusted."""

    def files(self):
        return sorted(
            path.relative_to(self.root).as_posix() for path in self.root.rglob("assets/**/*") if path.is_file()
        )

    def serve(self, routes):
        """Replace the fake web's routes and forget the requests made so far."""
        self.web.routes = routes
        for log in (self.web.calls, self.web.params, self.web.options, self.web.responses):
            log.clear()

    def refused(self, candidate, *, reason="Refusing"):
        """Resume candidate and check that it failed, with a failure row naming reason, and that no file was written."""
        manifest = self.resume(candidate)
        self.assertEqual(manifest["assets"], [])
        self.assertEqual([failure["title"] for failure in manifest["failures"]], [candidate["file_title"]])
        self.assertIn(reason, manifest["failures"][0]["error"])
        self.assertEqual(self.files(), [])
        return manifest

    def test_only_https_urls_under_the_wiki_image_path_are_requested(self):
        payload = png("red")

        class EveryHostAnswers(dict):
            def get(self, url, default=None):
                return payload

        for source, url in (
            ("bwiki", "http://patchwiki.biligame.com/images/deemo/a/ab/Art.png"),
            ("bwiki", "https://evil.example.test/images/deemo/a/ab/Art.png"),
            ("bwiki", "http://127.0.0.1:8080/images/deemo/a/ab/Art.png"),
            ("bwiki", "https://patchwiki.biligame.com/images/otherwiki/a/ab/Art.png"),
            ("bwiki", FANDOM_IMAGES + "a/ab/Art.png"),  # the other wiki's image path
            ("fandom", "http://static.wikia.nocookie.net/deemo/images/a/ab/Art.png/revision/latest?cb=1"),
            # Dot segments a server could still resolve: a ";" parameter, a backslash, a second percent-decode.
            ("bwiki", BWIKI_IMAGES + "..;/otherwiki/a/ab/Art.png"),
            ("bwiki", BWIKI_IMAGES + "..%5c..%5cotherwiki/a/ab/Art.png"),
            ("fandom", FANDOM_IMAGES + "%252e%252e/%252e%252e/otherwiki/images/a/ab/Art.png/revision/latest?cb=1"),
            # ... or trailing whitespace or a NUL a server could trim, or an overlong UTF-8 "." a lenient decoder reads.
            ("bwiki", BWIKI_IMAGES + "..%20/..%00/otherwiki/a/ab/Art.png"),
            ("bwiki", BWIKI_IMAGES + "%c0%ae%c0%ae/%c0%ae%c0%ae/otherwiki/a/ab/Art.png"),
        ):
            with self.subTest(source=source, url=url):
                offered = self.offer("Art.png", payload)
                candidate = {**offered, "source": source, "info": {**offered["info"], "url": url}}
                self.serve(EveryHostAnswers())  # the host would serve a valid image of the published size
                self.refused(candidate)
                self.assertEqual(self.web.calls, [])

    def test_a_redirect_is_followed_only_while_it_stays_under_the_image_path(self):
        payload = png("red")
        start, inside = BWIKI_IMAGES + "a/ab/Art.png", BWIKI_IMAGES + "b/bc/Art.png"
        for location in (
            "https://evil.example.test/images/deemo/a/ab/Art.png",
            "http://patchwiki.biligame.com/images/deemo/b/bc/Art.png",  # a downgrade to plain http
            "../../../otherwiki/a/ab/Art.png",  # relative: /images/otherwiki/a/ab/Art.png
            "..;/..;/..;/otherwiki/a/ab/Art.png",  # urljoin keeps "..;", which a server may still resolve as ".."
            "https://patchwiki.biligame.com:8443/images/deemo/b/bc/Art.png",
        ):
            with self.subTest(location=location):
                offered = self.offer("Art.png", payload)
                candidate = {**offered, "info": {**offered["info"], "url": start}}
                target = urljoin(start, location)
                self.serve({start: (302, b"", {"Location": location}), target: payload})
                self.refused(candidate)
                self.assertEqual(self.web.calls, [start])
        # A redirect that stays on the image path is followed by hand, and the record names both URLs.
        self.serve({start: (301, b"", {"Location": "/images/deemo/b/bc/Art.png"}), inside: payload})
        offered = self.offer("Art.png", payload)
        (record,) = self.resume({**offered, "info": {**offered["info"], "url": start}})["assets"]
        self.assertEqual((record["download_url"], record["resolved_download_url"]), (start, inside))
        self.assertEqual(self.web.calls, [start, inside])
        self.assertEqual(self.files(), [record["path"]])
        self.assertEqual(self.web.options, [{"allow_redirects": False, "stream": True}] * len(self.web.calls))

    def test_a_utf8_redirect_location_is_followed_as_requests_reads_it(self):
        # http.client decodes header bytes as latin-1, so a raw UTF-8 file name in a Location arrives as mojibake;
        # requests encodes it back and reads it as UTF-8, and so must the hand-made redirect loop.
        payload = png("red")
        start = BWIKI_IMAGES + "a/ab/Art.png"
        location = "/images/deemo/b/bc/中文曲绘 1.png".encode().decode("latin-1")
        target = BWIKI_IMAGES + "b/bc/%E4%B8%AD%E6%96%87%E6%9B%B2%E7%BB%98%201.png"
        self.serve({start: (302, b"", {"Location": location}), target: payload})
        offered = self.offer("Art.png", payload)
        (record,) = self.resume({**offered, "info": {**offered["info"], "url": start}})["assets"]
        self.assertEqual((record["download_url"], record["resolved_download_url"]), (start, target))
        self.assertEqual(self.web.calls, [start, target])

    def test_redirect_targets_are_the_ones_requests_would_follow(self):
        start = BWIKI_IMAGES + "a/ab/Art.png"
        for location in (
            "/images/deemo/b/bc/中文.png",
            "b/Ünïcode name.png",
            "https://patchwiki.biligame.com/images/deemo/c/cd/%E4%B8%AD 文.png",
            "//patchwiki.biligame.com/images/deemo/d/de/Art.png",
            "../../deemo/e/ef/100%25 (b).png",
            "%2e%2e/x.png",
            # urlparse, which requests reads a Location with, drops a tab, CR or LF anywhere (an obs-fold continuation
            # line reaches the header with its CRLF), C0 controls or spaces at the start, and an empty ";" parameter.
            "/images/deemo/f/fa/a\tb.png",
            "/images/deemo/f/fa/a\r\n\tb.png",
            "\x01\x1f /images/deemo/f/fa/c.png",
            "\thttps://patchwiki.biligame.com/images/deemo/f/fa/d.png",
            "/images/deemo/f/fa/e.png;",
        ):
            with self.subTest(location=location):
                redirect = requests.Response()
                redirect.status_code, redirect.url = 302, start
                redirect.headers["Location"] = location.encode().decode("latin-1")  # as http.client hands it over
                redirect.request = requests.Request("GET", start).prepare()
                # The URL requests itself would request next: Session.resolve_redirects, asked for the request.
                with requests.Session() as session:
                    session.trust_env = False  # no proxy or .netrc settings from the environment
                    expected = next(session.resolve_redirects(redirect, redirect.request, yield_requests=True)).url
                self.assertEqual(fetch.redirect_target(redirect), expected)

    def test_a_redirect_location_that_is_not_utf8_is_refused(self):
        start = BWIKI_IMAGES + "a/ab/Art.png"
        offered = self.offer("Art.png", png("red"))
        # The latin-1 byte 0xE9 ("é") on its own is not UTF-8; requests itself fails on it (FakeWeb does as well).
        redirect = FakeResponse(start, 302, headers={"Location": "/images/deemo/b/bc/Caf\xe9.png"})
        with self.assertRaisesRegex(fetch.RefusedDownload, "Location is not UTF-8: '/images/deemo/b/bc/Caf\xe9.png'$"):
            fetch.redirect_target(redirect)
        self.serve({start: (302, b"", {"Location": "/images/deemo/b/bc/Caf\xe9.png"})})
        self.refused({**offered, "info": {**offered["info"], "url": start}}, reason="not UTF-8")
        self.assertEqual(self.web.calls, [start])

    def test_a_redirect_loop_is_cut_off(self):
        start = BWIKI_IMAGES + "a/ab/Art.png"
        offered = self.offer("Art.png", png("red"))
        self.serve({start: (302, b"", {"Location": start})})
        self.refused({**offered, "info": {**offered["info"], "url": start}}, reason="redirects")
        self.assertEqual(self.web.calls, [start] * (fetch.MAX_REDIRECTS + 1))

    def test_a_response_over_the_size_limit_is_refused_before_anything_is_written(self):
        self.assertEqual(fetch.MAX_IMAGE_BYTES, 64 * 1024 * 1024)
        payload = png("red")
        candidate = self.offer("Art.png", payload)
        (url,) = fetch.download_urls(candidate)
        with patch.object(fetch, "MAX_IMAGE_BYTES", len(payload) - 1):
            # Streamed: the read stops at the chunk that crosses the limit.
            self.serve({url: payload + bytes(3 * fetch.CHUNK_BYTES)})
            self.refused(candidate, reason="limit")
            (response,) = self.web.responses
            self.assertLessEqual(response.consumed, fetch.CHUNK_BYTES)
            # Declared: a Content-Length over the limit is refused before the body is read.
            self.serve({url: (200, payload, {"Content-Type": "image/png", "Content-Length": str(len(payload))})})
            self.refused(candidate, reason="limit")
            (response,) = self.web.responses
            self.assertEqual(response.consumed, 0)
        self.serve({url: payload})
        with patch.object(fetch, "MAX_IMAGE_BYTES", len(payload)):
            (record,) = self.resume(candidate)["assets"]
        self.assertEqual((record["bytes"], self.files()), (len(payload), [record["path"]]))

    def test_the_wiki_image_paths_still_download(self):
        bwiki = self.offer("Art.png", png("red"))
        upload = png("green")
        fandom_url = FANDOM_IMAGES + "a/ab/Song.png/revision/latest?cb=20210901000000"
        fandom = {
            "source": "fandom",
            "file_title": "File:Song.png",
            "info": {
                **image_info(64, 48, "Song.png"),
                "url": fandom_url,
                "size": len(upload),
                "sha1": hashlib.sha1(upload).hexdigest(),
            },
            "kind": "song_art",
            "song_titles": ["Song"],
            "collections": [],
            "related_pages": [],
        }
        self.web.routes[FANDOM_IMAGES + "a/ab/Song.png?format=original"] = upload
        records = {record["title"]: record for record in self.resume(bwiki, fandom)["assets"]}
        self.assertEqual(sorted(records), ["Art", "Song"])
        self.assertEqual(records["Song"]["download_url"], FANDOM_IMAGES + "a/ab/Song.png?format=original")
        self.assertEqual(self.read(MANIFEST)["failures"], [])
        # Every URL a resume of the committed snapshot may request passes the same check.
        committed = json.loads((REPO / DISCOVERY).read_text(encoding="utf-8"))["candidates"]
        refused = [
            url
            for row in committed
            for url in fetch.download_urls(row)
            if not fetch.download_allowed(row["source"], url)
        ]
        self.assertGreater(len(committed), 0)
        self.assertEqual(refused, [])

    def fandom(self, payload):
        """A Fandom candidate for payload, and the URLs download() tries for it in turn (see download_urls())."""
        candidate = {
            "source": "fandom",
            "file_title": "File:Song.png",
            "info": {
                **image_info(64, 48, "Song.png"),
                "url": FANDOM_IMAGES + "a/ab/Song.png/revision/latest?cb=20210901000000",
                "size": len(payload),
                "sha1": hashlib.sha1(payload).hexdigest(),
            },
            "kind": "song_art",
            "song_titles": ["Song"],
            "collections": [],
            "related_pages": [],
        }
        return candidate, fetch.download_urls(candidate)

    @staticmethod
    def moving(url, moved):
        """A stand-in for requests.Request.prepare that sends url to moved, as a requests quirk might."""
        prepare = requests.Request.prepare

        def prepared(request):
            result = prepare(request)
            result.url = moved if request.url == url else result.url
            return result

        return patch.object(requests.Request, "prepare", prepared)

    def test_a_url_is_checked_as_requests_sends_it_as_well(self):
        # No URL is known that passes as written but not as requests prepares it (the check decodes the path anyway),
        # so a preparation that moves the URL off the image path stands in for one.
        payload = png("red")
        candidate = self.offer("Art.png", payload)
        (url,) = fetch.download_urls(candidate)
        moved = "https://patchwiki.biligame.com/images/otherwiki/a/ab/Art.png"
        self.assertTrue(fetch.download_allowed("bwiki", url))
        with self.moving(url, moved):
            self.assertTrue(fetch.check_sources.download_url_allowed("bwiki", url))
            self.assertFalse(fetch.download_allowed("bwiki", url))
            self.serve({url: payload, moved: payload})
            self.refused(candidate)
        self.assertEqual(self.web.calls, [])

    def test_a_refused_download_is_not_retried_and_tries_no_other_url(self):
        # Every URL after the first would serve the image; a refusal still fails the candidate at once, without another
        # attempt or URL (unlike a network error, after which the next URL is tried).
        payload = png("green")
        candidate, (first, *others) = self.fandom(payload)
        self.assertEqual(len(others), 2)
        manifest = (self.root / MANIFEST).read_bytes()
        evil = "https://evil.example.test/deemo/images/a/ab/Song.png"
        for name, route, limit, moved in (
            ("refused before it is requested", payload, fetch.MAX_IMAGE_BYTES, FANDOM_IMAGES + "../x.png"),
            ("redirected off the image path", (302, b"", {"Location": evil}), fetch.MAX_IMAGE_BYTES, None),
            (
                "redirected to a Location that is not UTF-8",
                (302, b"", {"Location": "x\xe9.png"}),
                fetch.MAX_IMAGE_BYTES,
                None,
            ),
            ("redirected in a loop", (302, b"", {"Location": first}), fetch.MAX_IMAGE_BYTES, None),
            ("over the size limit", payload, len(payload) - 1, None),
        ):
            with self.subTest(name), patch.object(fetch, "MAX_IMAGE_BYTES", limit):
                # Each case starts afresh: no earlier failure (the URLs keep their order) and no file from an earlier case.
                (self.root / MANIFEST).write_bytes(manifest)
                shutil.rmtree(self.root / "assets", ignore_errors=True)
                self.serve({first: route, evil: payload, **dict.fromkeys(others, payload)})
                self.sleeps.clear()
                with self.moving(first, moved) if moved else contextlib.nullcontext():
                    (failure,) = self.refused(candidate)["failures"]
                self.assertEqual(set(self.web.calls), {first} if moved is None else set())
                self.assertEqual(self.sleeps, [])
                self.assertTrue(failure["error"].startswith("Refusing"), failure["error"])

    def test_rate_limiting_fails_the_candidate_without_trying_its_other_urls(self):
        # Every URL of a candidate is on the host that limits the rate. A server error moves on to the next URL. The
        # failure of the run before does not change their order.
        payload = png("blue")
        candidate, (first, second, _) = self.fandom(payload)
        for status in (429, 567, 503):
            with self.subTest(status=status):
                self.serve({first: (status, b"", {}), second: payload})
                self.sleeps.clear()
                if status == 503:
                    self.assertEqual(len(self.resume(candidate)["assets"]), 1)
                    self.assertEqual(self.web.calls, [first] * fetch.ATTEMPTS + [second])
                else:
                    self.refused(candidate, reason=f"{status} Error")
                    self.assertEqual(self.web.calls, [first] * fetch.RATE_LIMIT_ATTEMPTS)
                    self.assertEqual(self.sleeps, [5, 10, 20, 30, 30])

    def test_downloads_and_the_source_check_share_one_list_of_image_paths(self):
        self.assertEqual(Path(fetch.check_sources.__file__), REPO / "scripts/check_sources.py")
        url = BWIKI_IMAGES + "a/ab/Art.png"
        self.assertTrue(fetch.download_allowed("bwiki", url))
        with patch.dict(fetch.check_sources.DOWNLOAD_LOCATIONS, {"bwiki": ("images.example.test", "/deemo/")}):
            self.assertFalse(fetch.download_allowed("bwiki", url))
            self.assertTrue(fetch.download_allowed("bwiki", "https://images.example.test/deemo/a/ab/Art.png"))


class NotUtf8LocationTests(FetcherRun):
    """A real requests.Session against a loopback server that answers every request with a redirect whose Location
    holds the raw byte 0xE9. requests itself raises UnicodeDecodeError on it inside Session.send, before the fetcher
    sees the response; the fetcher refuses it like any other bad redirect: a download fails its candidate with no retry
    and no other URL tried, the illustrator index records the failure, and get() raises RefusedDownload."""

    def setUp(self):
        super().setUp()
        self.paths = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(handler):
                self.paths.append(handler.path)
                handler.send_response(302)
                handler.send_header("Location", "/Caf\xe9.png")  # http.server encodes it as latin-1: byte 0xE9
                handler.send_header("Content-Length", "0")
                handler.end_headers()

            def log_message(handler, *args):
                pass

        port = loopback.serve(self, Handler)
        session, responses = requests.Session(), []
        session.trust_env = False
        for prefix in ("https://", "http://"):
            session.mount(prefix, loopback.Loopback(port, responses))
        self.addCleanup(session.close)
        self.addCleanup(lambda: [response.close() for response in responses])
        patcher = patch.object(fetch.requests, "get", lambda url, **options: session.get(url, **options))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_download_fails_its_candidate_without_a_retry_or_another_url(self):
        payload = png("green")
        candidate = {
            "source": "fandom",
            "file_title": "File:Song.png",
            "info": {
                **image_info(64, 48, "Song.png"),
                "url": FANDOM_IMAGES + "a/ab/Song.png/revision/latest?cb=20210901000000",
                "size": len(payload),
                "sha1": hashlib.sha1(payload).hexdigest(),
            },
            "kind": "song_art",
            "song_titles": ["Song"],
            "collections": [],
            "related_pages": [],
        }
        self.assertEqual(len(fetch.download_urls(candidate)), 3)
        manifest = self.resume(candidate)
        self.assertEqual(manifest["assets"], [])
        (failure,) = manifest["failures"]
        self.assertEqual(failure["title"], "File:Song.png")
        self.assertTrue(
            failure["error"].startswith("Refusing a redirect whose Location is not UTF-8: '/Caf\xe9.png'"), failure
        )
        self.assertEqual(self.paths, ["/deemo/images/a/ab/Song.png?format=original"])
        self.assertEqual(self.sleeps, [])

    def test_a_page_read_is_refused_and_the_illustrator_index_records_it(self):
        with self.assertRaisesRegex(fetch.RefusedDownload, "Location is not UTF-8: '/Caf\xe9.png'"):
            fetch.api("bwiki", list="allimages")
        manifest = {"sources": [], "failures": []}
        FETCH_ILLUSTRATOR_INDEX(manifest)
        (failure,) = manifest["failures"]
        self.assertEqual(failure["stage"], "reference_index")
        self.assertIn("Refusing a redirect whose Location is not UTF-8", failure["error"])
        self.assertEqual(len(self.paths), 2)  # one request each, none retried
        self.assertEqual(self.sleeps, [])
        self.assertFalse((self.root / ILLUSTRATOR_INDEX).exists())


class RedirectBodyTests(unittest.TestCase):
    """A real requests.Session against a loopback server whose redirects (on a path with "moved", to the same path with
    "final") carry a body of BODY bytes, far over the byte limits (patched to LIMIT). read_body() never reads a
    redirect, and requests reads the rest of a redirect's body before Session.send returns, even for a redirect it does
    not follow, unless the response is closed first; the server counts the bytes of each such body it could send
    before the client closed the connection. Socket buffers hold far less than LIMIT."""

    BODY = 64 * 1024 * 1024
    LIMIT = 8 * 1024 * 1024
    PAYLOAD = png("red")

    def setUp(self):
        port = loopback.serve_redirect_bodies(self)  # it sets self.sent and self.status
        session = requests.Session()
        session.trust_env = False
        for prefix in ("https://", "http://"):
            session.mount(prefix, loopback.Loopback(port, []))
        self.addCleanup(session.close)
        for patcher in (
            patch.object(fetch.requests, "get", lambda url, **options: session.get(url, **options)),
            patch.object(fetch, "MAX_RESPONSE_BYTES", self.LIMIT),
            patch.object(fetch, "MAX_IMAGE_BYTES", self.LIMIT),
            patch.object(fetch.time, "sleep", lambda seconds: self.fail("retried")),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def assert_redirect_body_unread(self):
        size = self.sent.get(timeout=60)
        self.assertTrue(self.sent.empty())
        self.assertLess(size, self.LIMIT, f"{size} of {self.BODY} redirect body bytes were sent")

    def test_a_page_read_reads_no_redirect_body(self):
        for self.status in requests.sessions.REDIRECT_STATI:  # every status requests treats as a redirect
            with self.subTest(status=self.status):
                response = fetch.get("https://deemo.fandom.com/moved/api.php", params={"action": "query"})
                self.assertEqual(
                    (response.url, response.content),
                    ("https://deemo.fandom.com/final/api.php?action=query", self.PAYLOAD),
                )
                self.assert_redirect_body_unread()

    def test_an_image_download_reads_no_redirect_body(self):
        response, body = fetch.get_image("fandom", FANDOM_IMAGES + "a/ab/moved.png", {})
        self.assertEqual((response.url, body), (FANDOM_IMAGES + "a/ab/final.png", self.PAYLOAD))
        self.assert_redirect_body_unread()


class DeliveryNoteTests(FetcherRun):
    OLD_NOTE = (
        "Public full-size CDN PNG delivery fallback used after original endpoints failed; may be CDN-reencoded. "
        "Downloaded bytes preserved unchanged; see original checksum/size comparison fields."
    )

    def fandom(self, name, upload, served):
        """A Fandom candidate for upload whose original endpoints are down and whose format=png fallback serves served."""
        url = f"{FANDOM_IMAGES}a/ab/{name}/revision/latest?cb=1"
        self.web.routes[url + "&format=png"] = served
        with Image.open(io.BytesIO(upload)) as image:
            width, height = image.size
        info = {
            **image_info(width, height, name),
            "url": url,
            "size": len(upload),
            "sha1": hashlib.sha1(upload).hexdigest(),
        }
        return {
            "source": "fandom",
            "file_title": "File:" + name,
            "info": info,
            "kind": "song_art",
            "song_titles": [],
            "collections": [],
            "related_pages": [],
        }

    def test_png_fallback_identical_to_the_upload_is_not_called_reencoded(self):
        record = fetch.download(self.fandom("Longinus.png", png("red"), png("red")), {})
        self.assertTrue(record["download_url"].endswith("&format=png"))
        self.assertTrue(record["wiki_original_sha1_matches"] and record["wiki_original_size_matches"])
        self.assertNotIn("reencoded", record["delivery_note"])
        self.assertIn("SHA-1 and size match the wiki original upload", record["delivery_note"])

    def test_png_fallback_that_differs_from_the_upload_keeps_the_caveat(self):
        record = fetch.download(self.fandom("Longinus.png", png("red"), png("green")), {})
        self.assertFalse(record["wiki_original_sha1_matches"])
        self.assertIn("may be CDN-reencoded", record["delivery_note"])

    def test_verified_record_gets_the_note_its_checksums_support(self):
        candidate = self.fandom("Longinus.png", png("red"), png("red"))
        record = fetch.download(candidate, {})
        calls = len(self.web.calls)
        again = fetch.download(candidate, {record["id"]: {**record, "delivery_note": self.OLD_NOTE}})
        self.assertEqual(len(self.web.calls), calls)  # verified from the file on disk, not downloaded again
        self.assertNotEqual(again["delivery_note"], self.OLD_NOTE)
        self.assertEqual(again, record)
        self.assertEqual(list(again)[-1], "delivery_note")


class CollectionNameTests(unittest.TestCase):
    def test_spellings_that_differ_in_case_spacing_or_punctuation_merge(self):
        names = [
            "Etude collection",
            "RAC collection -1",
            "Deemo's collection Vol.1B",
            "Etude Collection",
            "RAC Collection #1",
            "Deemo's collection Vol. 1B",
            "Deemo's Collection Vol.1",
            "Etude collection",
        ]
        expected = ["Deemo's Collection Vol.1", "Deemo's collection Vol. 1B", "Etude Collection", "RAC Collection #1"]
        self.assertEqual(fetch.unique_collections(names), expected)
        self.assertEqual(fetch.unique_collections(reversed(names)), expected)

    def test_bwiki_song_art_lists_each_collection_once(self):
        # The README's Magnolia example: Fandom and BWIKI spell the same collections differently.
        selected, _, _ = discover_bwiki(
            [allimage("Magnolia.png", 1024, 1024)],
            [
                song("Magnolia", ["Deemo's Collection Vol.1", "Deemo's collection Vol. 1B"]),
                song("Magnolia", ["Deemo's collection Vol.1B"], source="bwiki"),
            ],
        )
        self.assertEqual(selected[0]["collections"], ["Deemo's Collection Vol.1", "Deemo's collection Vol. 1B"])

    def test_bwiki_cover_uses_the_bwiki_spelling_of_its_collection(self):
        # The cover's related page is a BWIKI page, whose title is BWIKI's spelling ("#" cannot appear in a title);
        # a Fandom spelling is used only for a collection that no BWIKI song page names.
        bwiki_pages = [bwiki_song_page("Song A", "Etude collection"), bwiki_song_page("Song B", "RAC collection -1")]
        fandom = [
            song("Song A", ["Etude Collection", "Aioi collection", "Aioi Collection"]),
            song("Song B", ["RAC Collection #1"]),
        ]
        inventory = [
            allimage(name, 180, 180)
            for name in ("Etude_collection.png", "RAC_collection_-1.png", "Aioi_collection.png")
        ]
        expected = {
            "Etude_collection.png": ("Etude collection", "Etude%20collection"),
            "RAC_collection_-1.png": ("RAC collection -1", "RAC%20collection%20-1"),
            "Aioi_collection.png": ("Aioi Collection", "Aioi%20Collection"),
        }
        for pages in (bwiki_pages, bwiki_pages[::-1]):
            selected, _, _ = discover_bwiki(inventory, fandom, pages)
            self.assertEqual(
                {row["info"]["name"]: (row["kind"], row["collections"], row["related_pages"]) for row in selected},
                {
                    name: ("collection_cover", [collection], ["https://wiki.biligame.com/deemo/" + page])
                    for name, (collection, page) in expected.items()
                },
            )

    def test_bwiki_cover_never_links_to_a_title_mediawiki_forbids(self):
        # "#" cannot appear in a title, so a collection spelled with it (BWIKI's own "RAC collection #4", or the
        # Fandom-only "RAC Collection #5") keeps its name but links to the cover file's stem.
        selected, _, _ = discover_bwiki(
            [allimage("RAC_collection_-4.png", 180, 180), allimage("RAC_collection_-5.png", 180, 180)],
            [song("Song C", ["RAC Collection #5"])],
            [bwiki_song_page("Song D", "RAC collection #4")],
        )
        self.assertEqual(
            {row["info"]["name"]: (row["collections"], row["related_pages"]) for row in selected},
            {
                "RAC_collection_-4.png": (
                    ["RAC collection #4"],
                    ["https://wiki.biligame.com/deemo/RAC%20collection%20-4"],
                ),
                "RAC_collection_-5.png": (
                    ["RAC Collection #5"],
                    ["https://wiki.biligame.com/deemo/RAC%20collection%20-5"],
                ),
            },
        )

    def test_fandom_merges_spellings_across_song_pages(self):
        selected, _, _ = discover_fandom(
            [
                fandom_page("Song A", "{{Return|Etude collection}}", "File:Shared.png"),
                fandom_page("Song B", "{{Return|Etude Collection}}", "File:Shared.png"),
            ],
            {"File:Shared.png": image_info(1024, 1024)},
        )
        self.assertEqual(selected[0]["collections"], ["Etude Collection"])


class CollectionAliasTests(FetcherRun):
    def test_every_record_shows_one_spelling_and_keeps_the_others_as_aliases(self):
        songs = [
            song("A", ["RAC Collection #1", "Etude Collection"]),
            song("B", ["RAC collection -1"], source="bwiki"),
            song("C", ["Etude collection"]),
            song("D", ["Sakuzyo collection"]),
        ]
        candidates = [
            {"file_title": "1", "collections": ["RAC collection -1"]},
            {
                "file_title": "2",
                "collections": ["Etude Collection", "RAC Collection #1"],
                "collection_aliases": ["Old"],
            },
            {"file_title": "3", "collections": ["Sakuzyo collection", "Book of Alice"], "collection_aliases": ["Old"]},
            {"file_title": "4", "collections": ["Book of alice", "etude collection"]},
        ]
        result = fetch.with_collection_aliases(candidates, songs)
        # The BWIKI cover's "RAC collection -1" reads as every other record's "RAC Collection #1": the first spelling in
        # code-point order of all that the song pages and the candidates use. A cover's own spelling is one of them.
        self.assertEqual(
            [row["collections"] for row in result],
            [
                ["RAC Collection #1"],
                ["Etude Collection", "RAC Collection #1"],
                ["Sakuzyo collection", "Book of Alice"],
                ["Book of Alice", "Etude Collection"],
            ],
        )
        self.assertEqual(
            [row.get("collection_aliases") for row in result],
            [
                ["RAC collection -1"],
                ["Etude collection", "RAC collection -1", "etude collection"],
                ["Book of alice"],
                ["Book of alice", "Etude collection", "etude collection"],
            ],
        )
        self.assertEqual(
            {tuple(row)[:2] for row in result}, {("file_title", "collections")}
        )  # collections stays in place
        self.assertEqual(candidates[1]["collection_aliases"], ["Old"])  # the input is left as it was
        self.assertEqual(fetch.with_collection_aliases(result, songs), result)
        shown = {}
        for row in result:
            for name in row["collections"]:
                shown.setdefault(fetch.normalized(name), set()).add(name)
        self.assertEqual({key: len(names) for key, names in shown.items() if len(names) > 1}, {})

    def test_a_wrong_fandom_name_becomes_an_alias_of_the_real_one(self):
        songs = [song("Mellow", ["Rabpit Colllection"]), song("Mellow", ["Rabpit collection"], source="bwiki")]
        candidates = [{"collections": ["Rabpit Colllection"]}, {"collections": ["Rabpit collection"]}]
        expected = {"collections": ["Rabpit collection"], "collection_aliases": ["Rabpit Colllection"]}
        self.assertEqual(fetch.with_collection_aliases(candidates, songs), [expected] * 2)
        self.assertEqual(fetch.with_collection_aliases([expected], []), [expected])

    def test_discovery_stores_the_aliases_with_the_snapshot(self):
        candidate = self.offer("Art.png", png("red"), collections=["Etude Collection"])
        with (
            patch.object(fetch, "discover_fandom", return_value=([], [song("Art", ["Etude Collection"])], {})),
            patch.object(
                fetch, "discover_bwiki", return_value=([candidate], [song("Art", ["Etude collection"], "bwiki")], {})
            ),
        ):
            self.run_main("--metadata-only")
        self.assertEqual(self.read(DISCOVERY)["candidates"][0]["collection_aliases"], ["Etude collection"])

    def test_records_keep_the_snapshot_aliases_in_a_stable_place(self):
        offered = self.offer(
            "Art.png", png("red"), collections=["RAC Collection #1"], collection_aliases=["RAC collection -1"]
        )
        candidate = {**offered, "info": {**offered["info"], "sha1": "f" * 40}}  # a checksum caveat adds a delivery_note
        first = self.resume(candidate)["assets"][0]
        self.assertEqual(first["collection_aliases"], ["RAC collection -1"])
        self.assertEqual(list(first)[-2:], ["collection_aliases", "delivery_note"])
        calls = len(self.web.calls)
        again = self.resume(candidate)["assets"][0]
        self.assertEqual(len(self.web.calls), calls)  # verified from the file on disk, not downloaded again
        self.assertEqual(list(again.items()), list(first.items()))
        plain = {key: value for key, value in candidate.items() if key != "collection_aliases"}
        self.assertNotIn("collection_aliases", self.resume(plain)["assets"][0])


class OrderingTests(FetcherRun):
    # Discovers one BWIKI cover in a fresh interpreter, where set iteration order follows PYTHONHASHSEED.
    CHILD = """
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("fetch_wikis", sys.argv[1])
fetch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fetch)
fetch.category = lambda source, title: []
fetch.pages = lambda source, titles: []
fetch.allimages = lambda source: [{"name": "Aioi_collection.png", "title": "Aioi collection.png", "width": 180, "height": 180, "mime": "image/png"}]
songs = [{"title": "A", "page_url": "a", "collections": ["Aioi collection"]}, {"title": "B", "page_url": "b", "collections": ["Aioi Collection"]}]
cover = fetch.discover_bwiki(songs)[0][0]
print(json.dumps(cover["collections"] + cover["related_pages"]))
"""

    def test_failures_are_sorted_whatever_the_completion_order(self):
        candidates = [self.offer(name, png("red")) for name in ("Alpha.png", "Beta.png", "Gamma.png", "Delta.png")]
        self.web.routes.clear()  # every download fails

        def reverse_completion(futures):
            futures = list(futures)
            concurrent.futures.wait(futures)
            return reversed(futures)

        with patch.object(fetch, "as_completed", reverse_completion):
            failures = self.resume(*candidates, workers=4)["failures"]
        self.assertEqual(
            [failure["title"] for failure in failures],
            ["文件:Alpha.png", "文件:Beta.png", "文件:Delta.png", "文件:Gamma.png"],
        )

    def test_cover_collection_spelling_does_not_depend_on_hash_order(self):
        outputs = set()
        env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT") if key in os.environ}
        with tempfile.TemporaryDirectory() as empty:
            for seed in range(12):
                result = subprocess.run(
                    [sys.executable, "-s", "-c", self.CHILD, str(SCRIPT)],
                    cwd=empty,
                    capture_output=True,
                    env={**env, "PYTHONHASHSEED": str(seed)},
                    text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr[-600:])
                outputs.add(result.stdout)
        self.assertEqual(
            [json.loads(output) for output in outputs],
            [["Aioi Collection", "https://wiki.biligame.com/deemo/Aioi%20Collection"]],
        )

    def test_fandom_candidate_lists_do_not_depend_on_page_order(self):
        pages = [fandom_page("Song B", "", "File:Shared.png"), fandom_page("Song A", "", "File:Shared.png")]
        infos = {"File:Shared.png": image_info(1024, 1024)}
        forward, backward = discover_fandom(pages, infos)[0][0], discover_fandom(pages[::-1], infos)[0][0]
        self.assertEqual(forward, backward)
        self.assertEqual(forward["song_titles"], ["Song A", "Song B"])


class DiscoveryFilterTests(unittest.TestCase):
    def test_bwiki_skips_ui_sprites_like_the_fandom_path(self):
        inventory = [
            allimage("Exotic_Collections_Titletab.png", 70, 47),  # imported as a "cover" on 2026-10-08
            allimage("DEEMO_II_collection.png", 512, 512),
            allimage("20210901_collection.png", 512, 512),  # ^\d{8}  only matches the spaced title form
            allimage("Etude_collection.png", 180, 180),
            allimage("Magnolia.png", 1024, 1024),
        ]
        selected, _, stats = discover_bwiki(inventory, [song("Magnolia", ["Etude Collection"])])
        self.assertEqual(
            {row["info"]["name"]: row["kind"] for row in selected},
            {"Etude_collection.png": "collection_cover", "Magnolia.png": "song_art"},
        )
        self.assertEqual(stats["excluded_large_images"], [])

    def test_bwiki_collection_covers_need_a_minimum_edge(self):
        selected, _, _ = discover_bwiki(
            [allimage("Spring_selection.png", 180, 142), allimage("Tiny_collection.png", 99, 300)]
        )
        self.assertEqual([row["info"]["name"] for row in selected], ["Spring_selection.png"])

    def test_fandom_skips_icon_sized_collection_covers(self):
        page = fandom_page(
            "Song A",
            "{{Song|img=Song A.png}}{{Return|Etude Collection}}",
            "File:Song A.png",
            "File:Tiny booksprite.png",
            "File:Etude booksprites.png",
        )
        infos = {
            "File:Song A.png": image_info(1024, 1024),
            "File:Tiny booksprite.png": image_info(64, 64),
            "File:Etude booksprites.png": image_info(512, 512),
        }
        selected, _, stats = discover_fandom([page], infos)
        self.assertEqual(
            {row["file_title"]: row["kind"] for row in selected},
            {"File:Song A.png": "song_art", "File:Etude booksprites.png": "collection_cover"},
        )
        self.assertEqual([row["title"] for row in stats["excluded"]], ["File:Tiny booksprite.png"])

    def test_a_fandom_cover_is_named_by_the_collection_page_that_links_it(self):
        navbox = ("File:Booksprites 4.png", "File:Deemo Reborn Stone Monument.png", "File:Taiko booksprites.png")
        mili, stone, taiko = navbox  # every collection page shows all three
        selected, _, _ = discover_fandom(
            [fandom_page("Song A", "{{Return|Mili collection}}", mili)],
            {title: image_info(450, 450) for title in navbox},
            [
                fandom_page("MILI collection", "[[File:Booksprites_4.png|thumb|left]]", *navbox),
                fandom_page("Stone Monument", "[[File:Deemo Reborn Stone Monument.png|thumb|left]]", *navbox),
            ],
        )
        self.assertEqual(
            {row["file_title"]: (row["collections"], row["related_pages"], row["song_titles"]) for row in selected},
            {
                mili: (["Mili collection"], ["https://fandom.example.test/MILI collection"], []),
                stone: (["Stone Monument"], ["https://fandom.example.test/Stone Monument"], []),
                taiko: ([], [], []),
            },
        )

    def test_fandom_skips_the_background_music_of_deemo_ii(self):
        pages = [
            fandom_page("Daylife", "{{Song\n| book = [[Non-Playable Music in DEEMO II]]\n}}", "File:Daylife.png"),
            fandom_page("Magnolia", "", "File:Magnolia.png"),
        ]
        infos = {f"File:{name}.png": image_info(1024, 1024) for name in ("Daylife", "Magnolia")}
        selected, songs, _ = discover_fandom(pages, infos)
        self.assertEqual([row["title"] for row in songs], ["Magnolia"])
        self.assertEqual([row["file_title"] for row in selected], ["File:Magnolia.png"])


class ContinuationTests(unittest.TestCase):
    """MediaWiki stops a query at its result-size limit and returns `continue`; the rest arrives in later responses."""

    def test_imageinfo_follows_the_continuation(self):
        page = fandom_page("Song A", "{{Song|img=Alpha.png}}", "File:Alpha.png", "File:Beta.png", "File:Gamma.png")
        names = ("Alpha.png", "Beta.png", "Gamma.png")
        requested = []

        def api(source, **params):
            requested.append(params)
            # The first response holds Alpha's imageinfo only, the continued one the other two.
            listed = names[:1] if "iicontinue" not in params else names[1:]
            pages = {
                str(index): {
                    "title": "File:" + name,
                    **({"imageinfo": [image_info(1024, 1024, name)]} if name in listed else {}),
                }
                for index, name in enumerate(names)
            }
            more = (
                {}
                if "iicontinue" in params
                else {"continue": {"iicontinue": "Beta.png|20210901000000", "continue": "||"}}
            )
            return {**more, "query": {"pages": pages}}

        with (
            patch.object(
                fetch,
                "category",
                lambda source, title: [{"title": "Song A", "ns": 0}] if title == "Category:Songs" else [],
            ),
            patch.object(fetch, "pages", lambda source, titles: [page] if titles == ["Song A"] else []),
            patch.object(fetch, "api", api),
        ):
            selected, _, stats = fetch.discover_fandom()
        self.assertEqual([row["file_title"] for row in selected], ["File:" + name for name in names])
        self.assertEqual(stats["excluded"], [])
        self.assertEqual([params.get("iicontinue") for params in requested], [None, "Beta.png|20210901000000"])

    @staticmethod
    def history(name, count):
        """imageinfo rows of the file name, newest first, one per upload."""
        return [
            {**image_info(1024 + index, 1024, name), "timestamp": f"{2024 - index}-01-01T00:00:00Z"}
            for index in range(count)
        ]

    @staticmethod
    def imageinfo_api(histories, requested, *, unfitted=(), page_fields=None):
        """api() answering prop=imageinfo&iilimit=1 as MediaWiki's ApiQueryImageInfo does (REL1_39). Each title gets
        the newest revision at or before iistart. A one-title batch whose file has an older revision is continued with
        iistart set to it ("Only set a query-continue if there was only one title"). A title in unfitted is the one
        whose current revision does not fit the first result: that response lists the page without it and continues
        from the revision's own timestamp."""

        def api(source, **params):
            requested.append(params)
            titles, start = params["titles"].split("|"), params.get("iistart")
            pages, more = {}, {}
            for index, title in enumerate(titles):
                page = {"title": title, **(page_fields or {})}
                shown = [row for row in histories[title] if start is None or row["timestamp"] <= start]
                if title in unfitted and start is None:
                    more = {"iistart": shown[0]["timestamp"]}
                else:
                    page["imageinfo"] = shown[:1]
                    if len(titles) == 1 and len(shown) > 1:
                        more = {"iistart": shown[1]["timestamp"]}
                pages[str(index)] = page
            return {**({"continue": {**more, "continue": "||"}} if more else {}), "query": {"pages": pages}}

        return api

    def test_a_file_with_several_revisions_takes_one_request(self):
        # Only the current revision is wanted; the older ones an iistart continuation brings would be discarded.
        histories = {"File:Alpha.png": self.history("Alpha.png", 4)}
        requested = []
        with patch.object(fetch, "api", self.imageinfo_api(histories, requested)):
            infos = fetch.imageinfo("fandom", ["File:Alpha.png"])
        self.assertEqual(infos, {"File:Alpha.png": histories["File:Alpha.png"][0]})
        self.assertEqual(len(requested), 1)
        # Discovery meets this whenever the candidate count leaves one title for the last batch of 50.
        titles = [f"File:{index:02}.png" for index in range(51)]
        histories = {title: self.history(title[5:], 5 if title == titles[-1] else 1) for title in titles}
        requested.clear()
        with patch.object(fetch, "api", self.imageinfo_api(histories, requested)):
            infos = fetch.imageinfo("fandom", titles)
        self.assertEqual(infos, {title: rows[0] for title, rows in histories.items()})
        self.assertEqual([params["titles"] for params in requested], ["|".join(titles[:50]), titles[-1]])

    def test_a_current_revision_that_arrives_after_a_continuation_is_kept(self):
        # An existing file page, and a file of a shared repository whose local description page is missing.
        for page_fields in ({}, {"missing": "", "known": ""}):
            with self.subTest(page_fields=page_fields):
                histories = {"File:Alpha.png": self.history("Alpha.png", 3)}
                requested = []
                api = self.imageinfo_api(histories, requested, unfitted={"File:Alpha.png"}, page_fields=page_fields)
                with patch.object(fetch, "api", api):
                    infos = fetch.imageinfo("fandom", ["File:Alpha.png"])
                self.assertEqual(infos, {"File:Alpha.png": histories["File:Alpha.png"][0]})
                current = histories["File:Alpha.png"][0]["timestamp"]
                self.assertEqual([params.get("iistart") for params in requested], [None, current])

    def test_pages_keep_revisions_that_arrive_in_a_continuation(self):
        complete = {
            "A": fandom_page("A", "{{Song|Artist=Composer A}}"),
            "B": fandom_page("B", "{{Song|Artist=Composer B}}"),
        }

        def without_revisions(title):
            return {key: value for key, value in complete[title].items() if key != "revisions"}

        def api(source, **params):
            if "rvcontinue" not in params:
                pages = {"1": complete["A"], "2": without_revisions("B")}
                return {"continue": {"rvcontinue": "2|0", "continue": "||"}, "query": {"pages": pages}}
            return {"query": {"pages": {"1": without_revisions("A"), "2": complete["B"]}}}

        with patch.object(fetch, "api", api):
            pages = fetch.pages("fandom", ["A", "B"])
        self.assertEqual(
            {page["title"]: fetch.song_metadata("fandom", page).get("composer") for page in pages},
            {"A": "Composer A", "B": "Composer B"},
        )


class ContinuationLimitTests(FetcherRun):
    """A server that keeps returning `continue` must not keep discovery asking forever, and a list it cuts short must
    not pass for a complete one: the list stops with IncompleteList, and discovery writes no snapshot."""

    API = fetch.SOURCES["fandom"]["api_url"]
    # One body serves every list: a category member, an allimages row and a file page still without imageinfo.
    QUERY = {
        "categorymembers": [{"title": "A", "ns": 0}],
        "allimages": [allimage("A.png", 1024, 1024)],
        "pages": {"1": {"title": "File:A.png", "ns": 6}},
    }
    LISTS = {
        "category": lambda: fetch.category("fandom", "Category:Songs"),
        "allimages": lambda: fetch.allimages("fandom"),
        "pages": lambda: fetch.pages("fandom", ["File:A.png"]),
        "imageinfo": lambda: fetch.imageinfo("fandom", ["File:A.png"]),
    }

    def setUp(self):
        super().setUp()
        self.web.limit = 50  # far above what any case below may ask; without a stop the list would never end

    def answer(self, *continuations):
        """Serve the API with one response per continuation in turn (None: no `continue`); the last one repeats."""
        bodies = [
            json.dumps({**({} if more is None else {"continue": more}), "query": self.QUERY}).encode("utf-8")
            for more in continuations
        ]
        self.web.routes = {self.API: [(200, body, {"Content-Type": "application/json"}) for body in bodies]}
        for log in (self.web.calls, self.web.params):
            log.clear()

    def test_a_repeated_continuation_stops_the_list_as_incomplete(self):
        same = {"xcontinue": "same", "continue": "||"}
        for name, read in self.LISTS.items():
            with self.subTest(list=name):
                self.answer(same)
                with self.assertRaisesRegex(
                    fetch.IncompleteList, "is incomplete: the server repeated the continuation"
                ):
                    read()
                # The first request, then the continued one: its answer repeats the continuation just sent.
                self.assertEqual(len(self.web.calls), 2)
                self.assertEqual(self.web.params[1]["xcontinue"], "same")
            with self.subTest(list=name, continuation={}):
                # An empty continuation asks for what the first request already got.
                self.answer({})
                with self.assertRaisesRegex(fetch.IncompleteList, "is incomplete: the server repeated"):
                    read()
                self.assertEqual(len(self.web.calls), 1)

    def test_a_continuation_cycle_stops_the_list_as_incomplete(self):
        first, second = {"xcontinue": "1", "continue": "||"}, {"xcontinue": "2", "continue": "||"}
        for name, read in self.LISTS.items():
            with self.subTest(list=name):
                self.answer(first, second, first)
                with self.assertRaisesRegex(fetch.IncompleteList, "is incomplete: the server repeated"):
                    read()
                self.assertEqual([params.get("xcontinue") for params in self.web.params], [None, "1", "2"])

    def test_a_continuation_that_is_not_an_object_stops_the_list_as_incomplete(self):
        for name, read in self.LISTS.items():
            with self.subTest(list=name):
                self.answer("||")
                with self.assertRaisesRegex(
                    fetch.IncompleteList, r"is incomplete: the continuation '\|\|' is not an object"
                ):
                    read()
                self.assertEqual(len(self.web.calls), 1)

    def test_an_endless_continuation_stops_after_the_limit(self):
        self.assertGreaterEqual(fetch.MAX_CONTINUATIONS, 1000)  # each request brings up to 500 rows
        endless = [{"xcontinue": str(index), "continue": "||"} for index in range(1, 10)]
        for name, read in self.LISTS.items():
            with self.subTest(list=name), patch.object(fetch, "MAX_CONTINUATIONS", 3):
                # Three continuations are allowed: a list that ends with the third one is complete.
                self.answer(*endless[:3], None)
                read()
                self.assertEqual(len(self.web.calls), 4)
                self.answer(*endless)
                with self.assertRaisesRegex(
                    fetch.IncompleteList, "is incomplete: still continued after 3 continuation requests"
                ):
                    read()
                self.assertEqual([params.get("xcontinue") for params in self.web.params], [None, "1", "2", "3"])

    def test_discovery_writes_no_snapshot_from_an_incomplete_list(self):
        manifest = (self.root / MANIFEST).read_bytes()
        self.answer({"cmcontinue": "page|A", "continue": "-||"})
        with self.assertRaises(fetch.IncompleteList), patch.object(fetch, "fetch_song_keys"):
            self.run_main("--metadata-only")
        self.assertEqual(len(self.web.calls), 2)
        self.assertFalse((self.root / DISCOVERY).exists())
        self.assertEqual((self.root / MANIFEST).read_bytes(), manifest)


class DocumentationTests(unittest.TestCase):
    def assertDocumented(self, documents):
        """Each document (a path under the repository) says each of its phrases word for word."""
        for document, phrases in documents.items():
            text = (REPO / document).read_text(encoding="utf-8")
            for phrase in phrases:
                with self.subTest(document=document, phrase=phrase):
                    self.assertTrue(phrase in text, f"{document} does not say: {phrase}")

    def test_the_continuation_limit_is_documented_as_it_is_applied(self):
        """docs/sources-wikis.md and its Chinese mirror state the limit continued() applies: MAX_CONTINUATIONS
        continuation requests after a list's first request, one more in all, where pages() and imageinfo() continue
        each batch of 30 or 50 titles as a list of its own."""
        batches = {"pages": [], "imageinfo": []}

        def api(source, **params):
            batches["imageinfo" if params["prop"] == "imageinfo" else "pages"].append(params["titles"].count("|") + 1)
            return {"query": {"pages": {}}}

        titles = [f"File:{index}.png" for index in range(101)]
        with patch.object(fetch, "api", api):
            fetch.pages("fandom", titles)
            fetch.imageinfo("fandom", titles)
        self.assertEqual(batches, {"pages": [30, 30, 30, 11], "imageinfo": [50, 50, 1]})
        limit = fetch.MAX_CONTINUATIONS
        self.assertDocumented(
            {
                "docs/sources-wikis.md": (
                    f"for at most {limit:,} continuation requests after its first request, {limit + 1:,} requests in all",
                    "page contents and `imageinfo` are requested for 30 and 50 titles at a time, and each such batch "
                    "counts as one list",
                ),
                "docs/sources-wikis.zh-CN.md": (
                    f"在首次请求之后最多再发出 {limit} 次续查请求，即共 {limit + 1} 次请求",
                    "页面内容与 `imageinfo` 分别按每批 30 个与 50 个标题请求，每一批各算作一个列表",
                ),
            }
        )

    def test_the_retries_are_documented_as_they_are_made(self):
        """docs/sources-wikis.md and its Chinese mirror state which errors are retried, how many attempts each kind
        gets, for BWIKI's API host and for any other, the waits retry_delay() puts between them when the server sends
        no Retry-After, the cap of a Retry-After, and that download() tries no other URL after rate limiting."""

        def waits(status, attempts, first, longest):
            response = requests.Response()
            response.status_code = status
            error = requests.HTTPError(response=response)
            return [f"{fetch.retry_delay(error, attempt, first, longest):g}" for attempt in range(attempts - 1)]

        def listed(items):
            return items[-1] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]

        server = [str(status) for status in sorted(fetch.RETRY_STATUSES - fetch.RATE_LIMITED)]
        self.assertEqual(sorted(fetch.RATE_LIMITED), [429, 567])
        ((bwiki, _),) = fetch.EDGEONE_QUOTA.items()
        attempts, *other = fetch.rate_limit_schedule("deemo.fandom.com")
        edgeone_attempts, *edgeone = fetch.rate_limit_schedule(bwiki)
        # Neither schedule changes the waits after a server error.
        server_waits = waits(503, fetch.ATTEMPTS, *other)
        self.assertEqual(server_waits, waits(503, fetch.ATTEMPTS, *edgeone))
        limit_waits = waits(567, attempts, *other)
        (edgeone_wait,) = set(waits(567, edgeone_attempts, *edgeone))  # the same wait every time
        self.assertDocumented(
            {
                "docs/sources-wikis.md": (
                    f"at most {fetch.ATTEMPTS} attempts on connection errors, timeouts and HTTP {listed(server)}, "
                    f"waiting {listed(server_waits)} s between them",
                    f"at most {attempts} attempts on the rate-limit statuses HTTP 429 and BWIKI's "
                    f"EdgeOne 567, waiting {listed(limit_waits)} s, counted apart from the other errors, "
                    f"or at most {edgeone_attempts} attempts, {edgeone_wait} s apart, for a request to BWIKI's API host",
                    "the server's `Retry-After` replaces any of these waits, "
                    f"capped at {other[1]} s, or at {edgeone[1]} s for BWIKI's API host",
                    "each of these waits is reported on standard error",
                    "Rate limiting (HTTP 429 or 567) instead fails the file at once, with no other URL tried",
                ),
                "docs/sources-wikis.zh-CN.md": (
                    f"连接错误、超时与 HTTP {'、'.join(server)} 最多尝试 {fetch.ATTEMPTS} 次，"
                    f"间隔 {'、'.join(server_waits)} 秒",
                    f"限流状态 HTTP 429 与 BWIKI 的 EdgeOne 567 最多尝试 {attempts} 次，"
                    f"间隔 {'、'.join(limit_waits)} 秒，与其他错误分开计数，"
                    f"对 BWIKI API 主机的请求则最多尝试 {edgeone_attempts} 次，每次间隔 {edgeone_wait} 秒",
                    f"服务器给出 `Retry-After` 时改按它等待，上限 {other[1]} 秒，对 BWIKI API 主机则为 {edgeone[1]} 秒",
                    "上述每次等待都会报告到标准错误",
                    "遇到限流（HTTP 429 或 567）则立即判该文件失败，不再尝试其他 URL",
                ),
            }
        )

    def test_the_quota_is_documented_as_it_is_applied(self):
        """docs/sources-wikis.md and its Chinese mirror state the quota await_quota() keeps for BWIKI's API host, how
        an answer of EdgeOne is recognised, and what was measured: five requests answered and the sixth blocked."""
        ((host, (answered, seconds)),) = fetch.EDGEONE_QUOTA.items()
        self.assertEqual(host, urlsplit(fetch.SOURCES["bwiki"]["api_url"]).hostname)
        self.assertEqual(answered, 5)
        header = fetch.EDGEONE_HEADER
        self.assertDocumented(
            {
                "docs/sources-wikis.md": (
                    f"once EdgeOne, recognised by the `{header}` header of its answers, has answered {answered} "
                    f"requests within {seconds} s, the next request waits until that is no longer so",
                    "reports a wait of a second or more on standard error",
                    "The count is kept within one run",
                    f"`{host}` resolves by turns to Tencent EdgeOne (one address) and to another CDN",
                    "EdgeOne answered five API requests of an address and blocked the sixth with HTTP 567",
                    "nine requests sent 125 s apart were all answered, so it counts over about ten minutes",
                ),
                "docs/sources-wikis.zh-CN.md": (
                    f"一旦 EdgeOne（以其答复中的 `{header}` 响应头识别）在 {seconds} 秒内答复了 {answered} 次请求，"
                    "下一次请求会等到不再如此为止",
                    "并把一秒及以上的等待报告到标准错误",
                    "计数只在一次运行内保留",
                    f"`{host}` 轮流解析到腾讯 EdgeOne（一个地址）和另一个 CDN",
                    "EdgeOne 对同一地址答复五次 API 请求，并以 HTTP 567 拦截第六次",
                    "间隔 125 秒发出的九次请求全部得到答复，可见它按大约十分钟计数",
                ),
            }
        )

    def test_the_source_check_job_outlasts_a_discovery_that_waits(self):
        """The discover job of the check workflow is not cut off by its own timeout while discovery still waits as it
        may: for the quota, then through every attempt of one blocked request, the first of which may wait for the
        quota as well, then for the quota once more."""
        workflow = (REPO / ".github/workflows/check-sources.yml").read_text(encoding="utf-8")
        (minutes,) = re.findall(r"^  discover:\n(?:    .*\n)*?    timeout-minutes: ([0-9]+)$", workflow, re.MULTILINE)
        ((_, seconds),) = fetch.EDGEONE_QUOTA.values()
        response = requests.Response()
        response.status_code = 567
        error = requests.HTTPError(response=response)
        retries = sum(
            fetch.retry_delay(error, attempt, fetch.EDGEONE_WAIT, fetch.EDGEONE_WAIT)
            for attempt in range(fetch.EDGEONE_ATTEMPTS - 1)
        )
        self.assertEqual(retries, 2700)
        # Ten minutes are left for the installation, both wikis' requests and the comparison.
        self.assertGreaterEqual(int(minutes) * 60, 3 * seconds + retries + 600)


class EncodingTests(unittest.TestCase):
    def test_resume_reads_utf8_manifests_under_an_ascii_locale(self):
        """The manifests are UTF-8 (BWIKI titles start with 文件:); reading them must not depend on the locale."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            title = "文件:Magnolia.png"
            dump(
                root / "data/sources/wikis.json",
                {
                    "schema_version": 1,
                    "fetched_at": "2026-01-01T00:00:00Z",
                    "failures": [],
                    "sources": [{**fetch.SOURCES["bwiki"], "status": "complete"}],
                    "assets": [{"id": asset_id("bwiki", title), "source_id": "wikis:bwiki", "title": "Magnolia"}],
                },
            )
            dump(
                root / "data/sources/wiki-discovery.json",
                {
                    "schema_version": 1,
                    "fetched_at": "2026-01-01T00:00:00Z",
                    "candidates": [{"source": "bwiki", "file_title": title, "kind": "song_art", "info": {}}],
                },
            )
            code = (
                "import importlib.util, sys\nfrom pathlib import Path\n"
                "spec = importlib.util.spec_from_file_location('fetch_wikis', sys.argv[1])\n"
                "module = importlib.util.module_from_spec(spec)\nspec.loader.exec_module(module)\n"
                "module.ROOT = Path(sys.argv[2])\nsys.argv = ['fetch_wikis.py', '--resume', '--metadata-only']\n"
                "module.main()\n"
            )
            # LC_ALL=C with UTF-8 mode off makes the locale encoding ASCII, like cp1252/GBK it cannot decode 文件.
            env = {key: value for key, value in os.environ.items() if not key.startswith("LC_")}
            result = subprocess.run(
                [sys.executable, "-I", "-X", "utf8=0", "-c", code, str(SCRIPT), str(root)],
                env={**env, "LC_ALL": "C"},
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(result.returncode, 0, result.stderr[-600:])
            self.assertIn("Resuming saved discovery: 1 candidates", result.stdout)


if __name__ == "__main__":
    unittest.main()
