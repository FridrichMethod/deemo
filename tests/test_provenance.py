"""Offline checks that provenance reaches the pages: wiki art carries the composer of its mapped songs, copied from
the song index by scripts/fetch_wikis.py and kept in the committed snapshot and manifest, and each slide carries the
provenance class of the copy its caption credits, which the slideshow names next to the kind in both languages. The
archive viewer names the wiki a borrowed composer credit comes from, states a carried-forward record's upstream status
and offers the newer version of a superseded one.

Nothing touches the network: the fetcher runs against a temporary root and a fake web that serves canned bytes.
"""

import hashlib
import importlib.util
import io
import json
import re
import sys
import tempfile
import unittest
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

import requests
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = "data/sources/wikis.json"
DISCOVERY = "data/sources/wiki-discovery.json"
SONG_INDEX = "data/sources/wiki-song-index.json"


def load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fetch = load("fetch_wikis", "scripts/fetch_wikis.py")
build = load("build_catalog", "scripts/build_catalog.py")
REGISTER = re.compile(r"DEEMO_I18N\.register\((\{.*\})\);\s*$", re.DOTALL)


def read_json(relative, root=ROOT):
    return json.loads((root / relative).read_text(encoding="utf-8"))


def dump(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def song(title, composer=None, source="fandom"):
    row = {
        "title": title,
        "page_url": f"https://{source}.example.test/{title}",
        "source_id": fetch.SOURCES[source]["id"],
        "collections": [],
    }
    return {**row, "composer": composer} if composer else row


def candidate(titles, source="bwiki", kind="song_art", **extra):
    return {
        "source": source,
        "file_title": "File:" + "+".join(titles or ["cover"]),
        "kind": kind,
        "song_titles": list(titles),
        "collections": [],
        "related_pages": [],
        **extra,
    }


def messages(relative):
    """The en and zh-CN tables a src/i18n/ file registers."""
    return json.loads(REGISTER.search((ROOT / relative).read_text(encoding="utf-8")).group(1))


def function_body(source, name):
    """The body of the JavaScript function declared as `function name(...)` in source. Braces are counted as they
    come, which holds for the functions checked here: their strings and regular expressions keep braces balanced."""
    start = source.index("{", re.search(rf"\bfunction {name}\(", source).end())
    depth = 0
    for index in range(start, len(source)):
        depth += {"{": 1, "}": -1}.get(source[index], 0)
        if not depth:
            return source[start + 1 : index]
    raise AssertionError(f"function {name} is not closed")


class Slides(HTMLParser):
    """The attributes of every slide <img> (class deemo-draw) in a rendered slideshow, in order."""

    def __init__(self, markup):
        super().__init__()
        self.slides = []
        self.feed(markup)
        self.close()

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "img" and "deemo-draw" in (attributes.get("class") or "").split():
            self.slides.append(attributes)


def entry(*records, **fields):
    """A gallery entry as build_catalog.combine() makes it: the first record's fields plus the list of all records."""
    return {**records[0], "provenance": list(records), "gallery": True, **fields}


def png(color, width=64, height=48):
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, "PNG")
    return buffer.getvalue()


# The keys a download or a verified re-run writes at the end of a wiki record, in this order, when it has them.
TAIL = (*fetch.SONG_INDEX_FIELDS, "delivery_note")


def record_tail(record):
    """(the last keys of a wiki record, the TAIL keys it holds in record order): equal when those keys end the record
    in the order download() writes them. merge_assets() carries a record forward as {**previous, upstream fields}, so
    upstream_status and superseded_by follow them and are left out."""
    keys = [key for key in record if key not in fetch.UPSTREAM_FIELDS]
    tail = [key for key in keys if key in TAIL]
    return keys[len(keys) - len(tail) :], tail


class ComposerJoinTests(unittest.TestCase):
    def composers(self, candidates, songs):
        return [row.get("composer") for row in fetch.with_composers(candidates, songs)]

    def test_the_own_wiki_answers_first_and_the_other_wiki_fills_in(self):
        songs = [
            song("Empedrado", "Keikaku Tsuukou feat. Parorto"),
            song("Empedrado", "Yuma.Mizo", "bwiki"),
            song("Altale", None),
            song("Altale", "Sakuzyo", "bwiki"),
            song("Magnolia", "M2U"),
            song("Magnolia", None, "bwiki"),
        ]
        rows = fetch.with_composers(
            [
                candidate(["Empedrado"], "fandom"),
                candidate(["Empedrado"], "bwiki"),
                candidate(["Altale"], "fandom"),
                candidate(["Altale"], "bwiki"),
                candidate(["Magnolia"], "bwiki"),
            ],
            songs,
        )
        self.assertEqual(
            [row.get("composer") for row in rows],
            ["Keikaku Tsuukou feat. Parorto", "Yuma.Mizo", "Sakuzyo", "Sakuzyo", "M2U"],
        )
        # A credit from the other wiki names that wiki, right after the composer.
        self.assertEqual(
            [row.get("composer_source") for row in rows], [None, None, "wikis:bwiki", None, "wikis:fandom"]
        )
        self.assertEqual(list(rows[2])[-2:], ["composer", "composer_source"])

    def test_fandom_categories_answer_when_no_page_names_a_composer(self):
        def categorized(title, *names):
            return {**song(title), "categories": ["Category:Songs", *(f"Category:Songs by {name}" for name in names)]}

        songs = [
            categorized("ALiUS", "Feryquitous"),
            categorized("Loadstar", "M2U", "M2U / Arranger : M2U & NICODE"),
            categorized("Past the Stargazing Season", "H\u00e2\u0088\u0086G Remixed by Mili"),  # mojibake on Fandom
            categorized("Altale", "Sakuzyo (category)"),
            song("Altale", "Sakuzyo", "bwiki"),
        ]
        self.assertEqual(
            self.composers([candidate([row["title"]], "fandom") for row in songs[:4]], songs),
            ["Feryquitous", "M2U / Arranger : M2U & NICODE", None, "Sakuzyo"],
        )

    def test_the_join_is_on_the_exact_song_title(self):
        songs = [song("Witch Hunting", "Lime", "bwiki"), song("Re: the Full moon World.", "M2U", "bwiki")]
        self.assertEqual(
            self.composers([candidate(["Witch hunting"]), candidate(["Re：the Full moon World."])], songs), [None, None]
        )

    def test_several_songs_join_and_respellings_count_once(self):
        songs = [
            song("I race the dawn", "Rabpit"),
            song("Sunset", "Nicode"),
            song("Matricaria -Pazs-", 'NOMA & Apo11o"1.62"program ft.Yuki Shizaki', "bwiki"),
            song("Matricaria ~Pazs~", "NOMA & Apo11o”1.62”program ft. Yuki Shizaki", "bwiki"),
        ]
        self.assertEqual(
            self.composers(
                [
                    candidate(["I race the dawn", "Sunset"], "fandom"),
                    candidate(["Matricaria -Pazs-", "Matricaria ~Pazs~"]),
                ],
                songs,
            ),
            ["Rabpit / Nicode", 'NOMA & Apo11o"1.62"program ft.Yuki Shizaki'],
        )

    def test_names_held_apart_by_a_run_of_spaces_are_split(self):
        # The song index keeps a page's line break between names as a run of spaces, which HTML collapses into one.
        songs = [
            song("Moon without the stars", "Jerry Barnes  Quiana", "bwiki"),
            song("Hey Boy", " Jerry Barnes ", "bwiki"),
            song("Magnolia", "M2U  Vocal by Guriri"),
            song("Altale", "Sakuzyo", "bwiki"),
        ]
        self.assertEqual(
            self.composers(
                [
                    candidate(["Moon without the stars", "Hey Boy"]),
                    candidate(["Magnolia"], "fandom"),
                    candidate(["Altale"]),
                ],
                songs,
            ),
            ["Jerry Barnes / Quiana", "M2U / Vocal by Guriri", "Sakuzyo"],
        )

    def test_covers_and_unmatched_art_get_none_and_a_stale_composer_goes(self):
        songs = [song("AM 05:25", "Ice"), song("Daylife", "Ice")]
        rows = [
            candidate(["AM 05:25", "Daylife"], "fandom", kind="collection_cover"),
            candidate(["Unknown"], composer="Old credit", composer_source="wikis:fandom"),
            candidate([], composer="Old credit"),
        ]
        result = fetch.with_composers(rows, songs)
        self.assertEqual([row.get("composer") for row in result], [None, None, None])
        self.assertEqual(
            [list(row) for row in result],
            [[key for key in row if key not in ("composer", "composer_source")] for row in rows],
        )
        self.assertEqual(rows[1]["composer"], "Old credit")  # the input is left as it was
        # A credit that moves to the own wiki's page drops the other wiki's name.
        own = fetch.with_composers([{**rows[1], "song_titles": ["Daylife"]}], [song("Daylife", "Ice", "bwiki")])
        self.assertEqual((own[0]["composer"], own[0].get("composer_source")), ("Ice", None))


class FakeWeb:
    """Stands in for requests.get: a known URL serves its bytes, any other behaves as if the network were down. The
    response can be streamed, as image downloads are (allow_redirects=False, stream=True)."""

    def __init__(self):
        self.routes, self.calls = {}, []

    def __call__(self, url, params=None, headers=None, timeout=None, **options):
        self.calls.append(url)
        if url not in self.routes:
            raise requests.ConnectionError(f"offline: {url}")
        response = requests.Response()
        response.status_code, response._content, response.url = 200, self.routes[url], url
        response.raw = io.BytesIO(self.routes[url])
        response.headers["Content-Type"] = "image/png"
        return response


class ComposerRecordTests(unittest.TestCase):
    """fetch_wikis.main() against a temporary root and the fake web."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.web = FakeWeb()
        for patcher in (
            patch.object(fetch, "ROOT", self.root),
            patch.object(fetch.requests, "get", self.web),
            patch.object(fetch.time, "sleep", lambda seconds: None),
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
        """A BWIKI song-art candidate for the file name whose download URL, under BWIKI's image path, serves payload."""
        url = f"https://patchwiki.biligame.com/images/deemo/{hashlib.sha1(payload).hexdigest()}/{name}"
        self.web.routes[url] = payload
        with Image.open(io.BytesIO(payload)) as image:
            width, height = image.size
        info = {
            "width": width,
            "height": height,
            "size": len(payload),
            "mime": "image/png",
            "url": url,
            "sha1": hashlib.sha1(payload).hexdigest(),
            "descriptionurl": f"https://wiki.example.test/{name}",
            "timestamp": "2021-09-01T00:00:00Z",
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

    def run_main(self, *args):
        with patch.object(sys, "argv", ["fetch_wikis.py", *args]), patch("builtins.print"):
            fetch.main()

    def resume(self, *candidates):
        dump(
            self.root / DISCOVERY,
            {"schema_version": 1, "fetched_at": "2026-02-02T00:00:00Z", "candidates": list(candidates)},
        )
        self.run_main("--resume", "--workers", "1")
        return read_json(MANIFEST, self.root)

    def test_discovery_stores_the_composer_with_the_snapshot(self):
        art = self.offer("Altale.png", png("red"))
        with (
            patch.object(fetch, "discover_fandom", return_value=([], [song("Altale", "Sakuzyo")], {})),
            patch.object(fetch, "discover_bwiki", return_value=([art], [song("Altale", "sakuzyo", "bwiki")], {})),
        ):
            self.run_main("--metadata-only")
        self.assertEqual(read_json(DISCOVERY, self.root)["candidates"][0]["composer"], "sakuzyo")
        self.assertEqual(self.web.calls, [])

    def test_records_keep_the_composer_in_a_stable_place(self):
        offered = self.offer(
            "Altale.png",
            png("red"),
            collection_aliases=["Etude collection"],
            composer="Sakuzyo",
            composer_source="wikis:fandom",
        )
        art = {**offered, "info": {**offered["info"], "sha1": "f" * 40}}  # a checksum caveat adds a delivery_note
        first = self.resume(art)["assets"][0]
        self.assertEqual(list(first)[-4:], ["composer", "composer_source", "collection_aliases", "delivery_note"])
        self.assertEqual((first["composer"], first["composer_source"]), ("Sakuzyo", "wikis:fandom"))
        calls = len(self.web.calls)
        again = self.resume(art)["assets"][0]
        self.assertEqual(len(self.web.calls), calls)  # verified from the file on disk, not downloaded again
        self.assertEqual(list(again.items()), list(first.items()))
        renamed = self.resume({**art, "composer": "削除"})["assets"][0]
        self.assertEqual(list(renamed.items()), list({**first, "composer": "削除"}.items()))
        own = {key: value for key, value in art.items() if key != "composer_source"}
        self.assertEqual(
            self.resume(own)["assets"][0], {key: value for key, value in first.items() if key != "composer_source"}
        )
        dropped = {key: value for key, value in art.items() if key not in ("composer", "composer_source")}
        self.assertEqual(
            self.resume(dropped)["assets"][0],
            {key: value for key, value in first.items() if key not in ("composer", "composer_source")},
        )

    def test_carried_forward_records_keep_the_composer_in_place(self):
        # The manifest carry-forward: a failed re-download, a re-upload and a file gone from the snapshot keep their
        # composer-bearing record, with the upstream fields after the TAIL keys, which record_tail() accepts.
        offered = self.offer(
            "Altale.png",
            png("red"),
            collection_aliases=["Etude collection"],
            composer="Sakuzyo",
            composer_source="wikis:fandom",
        )
        art = {**offered, "info": {**offered["info"], "sha1": "f" * 40}}
        first = self.resume(art)["assets"][0]
        unreachable = {
            **art,
            "info": {
                **art["info"],
                "sha1": "e" * 40,
                "url": "https://patchwiki.biligame.com/images/deemo/gone/Altale.png",
            },
        }
        failed = self.resume(unreachable)["assets"]
        reupload = self.offer(
            "Altale.png",
            png("blue"),
            collection_aliases=["Etude collection"],
            composer="Sakuzyo",
            composer_source="wikis:fandom",
        )
        superseded = self.resume({**reupload, "info": {**reupload["info"], "sha1": "d" * 40}})["assets"]
        removed = self.resume()["assets"]
        statuses = {"fetch_failed": failed, "superseded": superseded, "removed": removed}
        self.assertEqual(
            {status: [row.get("upstream_status") for row in rows] for status, rows in statuses.items()},
            {
                "fetch_failed": ["fetch_failed"],
                "superseded": [None, "superseded"],
                "removed": ["removed", "superseded"],
            },
        )
        for status, rows in statuses.items():
            for row in rows:
                with self.subTest(status=status, row=row["id"]):
                    self.assertEqual(row["composer"], "Sakuzyo")
                    self.assertEqual(record_tail(row)[1], list(TAIL))
                    self.assertEqual(*record_tail(row))
        self.assertEqual(list(superseded[1])[-2:], ["upstream_status", "superseded_by"])
        self.assertEqual(list(failed[0])[:-1], list(first))
        # Out of place, the composer is still caught.
        moved = {"composer": first["composer"], **{key: value for key, value in first.items() if key != "composer"}}
        self.assertNotEqual(*record_tail({**moved, "upstream_status": "removed"}))


def instant(stamp):
    """A fetched_at timestamp as a datetime (now() leaves out the fraction when it is zero, so strings do not sort)."""
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def composer_drift(manifest, snapshot, keys=("composer", "composer_source")):
    """Ids of the manifest's records whose composer or composer_source (or other keys) differs from their candidate's in
    the snapshot, in manifest order.

    Only a manifest resumed from this snapshot answers to it. The source-check workflow commits a newer snapshot and
    song index on their own (fetch_wikis.py --metadata-only), and the manifest takes their composers at the --resume
    run after that merge; until then it is older than the snapshot, or names an earlier snapshot_fetched_at."""
    if instant(manifest["fetched_at"]) < instant(snapshot["fetched_at"]):
        return []
    earlier = {
        source["id"]
        for source in manifest["sources"]
        if (source.get("discovery") or {}).get("snapshot_fetched_at") not in (None, snapshot["fetched_at"])
    }
    by_id = {fetch.candidate_id(row): row for row in snapshot["candidates"]}
    # A carried-forward record (upstream_status) keeps what it had.
    return [
        record["id"]
        for record in manifest["assets"]
        if record["id"] in by_id
        and record["source_id"] not in earlier
        and not record.get("upstream_status")
        and any(record.get(key) != by_id[record["id"]].get(key) for key in keys)
    ]


class CommittedWikiDataTests(unittest.TestCase):
    """The committed snapshot and manifest hold what the fetcher's own join gives for the committed song index."""

    @classmethod
    def setUpClass(cls):
        cls.songs = read_json(SONG_INDEX)["songs"]
        cls.snapshot = read_json(DISCOVERY)
        cls.candidates = cls.snapshot["candidates"]
        cls.manifest = read_json(MANIFEST)
        cls.assets = cls.manifest["assets"]

    def test_the_snapshot_holds_the_join_of_the_song_index(self):
        expected = fetch.with_composers(self.candidates, self.songs)
        differ = [
            row["file_title"]
            for row, want in zip(self.candidates, expected, strict=True)
            if list(row.items()) != list(want.items())
        ]
        self.assertEqual(differ, [], "Patch the snapshot with fetch_wikis.with_composers()")
        self.assertGreater(sum("composer" in row for row in self.candidates), 400)

    def test_records_carry_their_candidates_composer(self):
        self.assertEqual(composer_drift(self.manifest, self.snapshot), [], "Run fetch_wikis.py --resume")

    def test_every_record_shows_the_same_spelling_of_a_collection(self):
        # BWIKI and Fandom spell collections differently; every record shows one spelling and keeps the others as
        # collection_aliases for search (fetch_wikis.with_collection_aliases(), applied before the composers).
        expected = fetch.with_composers(fetch.with_collection_aliases(self.candidates, self.songs), self.songs)
        differ = [
            row["file_title"]
            for row, want in zip(self.candidates, expected, strict=True)
            if list(row.items()) != list(want.items())
        ]
        self.assertEqual(differ, [], "Patch the snapshot with fetch_wikis.with_collection_aliases()")
        self.assertEqual(
            composer_drift(self.manifest, self.snapshot, ("collections", "collection_aliases")),
            [],
            "Run fetch_wikis.py --resume",
        )
        # Each file on its own: a newer snapshot may spell a collection otherwise until --resume (composer_drift()).
        for rows in (self.candidates, [record for record in self.assets if not record.get("upstream_status")]):
            shown = {}
            for row in rows:
                for name in row["collections"]:
                    shown.setdefault(fetch.normalized(name) or name, set()).add(name)
            self.assertEqual({key: sorted(names) for key, names in shown.items() if len(names) > 1}, {})
            self.assertIn("RAC Collection #1", {name for names in shown.values() for name in names})

    def test_composers_sit_on_song_art_where_a_verified_rerun_puts_them(self):
        wikis = {row["source_id"] for row in self.songs}
        for row in self.candidates + self.assets:
            if "composer" in row or "composer_source" in row:
                with self.subTest(row=row.get("id") or row["file_title"]):
                    self.assertEqual(row["kind"], "song_art")
                    self.assertIn("composer", row)
                    if "composer_source" in row:  # the other wiki, whose song page gave the credit
                        own = row.get("source_id") or fetch.SOURCES[row["source"]]["id"]
                        self.assertLessEqual(set(row["composer_source"].split(" / ")), wikis - {own})
                    if "id" in row:
                        ending, tail = record_tail(row)
                        self.assertEqual(ending, tail, "composer sits where a verified re-run puts it")

    def test_a_newer_snapshot_does_not_hold_back_the_manifest(self):
        # The source-check workflow's pull request: upstream credits BWIKI Magnolia differently, discovery rewrites the
        # song index and the snapshot, and the manifest keeps the earlier credit until the --resume after the merge.
        art = candidate(["Magnolia"], composer="M2U feat. Guriri")
        record = {
            "id": fetch.candidate_id(art),
            "source_id": "wikis:bwiki",
            "kind": "song_art",
            "composer": "M2U feat. Guriri",
        }
        manifest = {"fetched_at": "2026-10-08T11:50:01.560814Z", "sources": [{"id": "wikis:bwiki"}], "assets": [record]}
        resumed = {
            "fetched_at": "2026-10-08T11:40:06.359430Z",
            "candidates": fetch.with_composers([art], [song("Magnolia", "M2U feat. Guriri (arr. someone)", "bwiki")]),
        }
        self.assertEqual(composer_drift(manifest, resumed), [record["id"]])  # resumed from this snapshot: held to it
        self.assertEqual(
            composer_drift({**manifest, "assets": [{**record, "upstream_status": "removed"}]}, resumed), []
        )
        newer = {**resumed, "fetched_at": "2026-10-15T03:00:00Z"}
        self.assertEqual(composer_drift(manifest, newer), [])
        # A manifest that names the snapshot it was resumed from answers to that one only.
        named = {
            **manifest,
            "fetched_at": "2026-10-16T00:00:00Z",
            "sources": [{"id": "wikis:bwiki", "discovery": {"snapshot_fetched_at": resumed["fetched_at"]}}],
        }
        self.assertEqual(composer_drift(named, newer), [])
        self.assertEqual(composer_drift(named, resumed), [record["id"]])

    def test_altale_carries_its_composer_on_both_wikis(self):
        altale = {
            record["source_id"]: record.get("composer")
            for record in self.assets
            if record["title"] == "Altale" and record["kind"] == "song_art"
        }
        # Fandom's Altale page names no composer today, so its credit comes from BWIKI's. Which wiki supplies it is
        # held to the snapshot above, not pinned here: an Artist added upstream moves it to Fandom's own page.
        self.assertEqual(altale, {"wikis:fandom": "Sakuzyo", "wikis:bwiki": "Sakuzyo"})


class SlideProvenanceTests(unittest.TestCase):
    WIKI = {
        "id": "wikis:bwiki:1",
        "source_id": "wikis:bwiki",
        "family": "wikis",
        "kind": "song_art",
        "provenance": "Public community wiki upload; original creator/upload lineage not independently established.",
    }
    REPOST = {
        "id": "archives:tumblr:1",
        "source_id": "archives:tumblr",
        "family": "archives",
        "kind": "song_art",
        "provenance": "community_repost",
    }
    ARTIST = {
        "id": "artists:a:1",
        "source_id": "artists:a",
        "family": "artists",
        "kind": "song_art",
        "rights": "Artist's own.",
    }
    LEGACY = {"id": "legacy:magnolia", "source_id": "legacy", "family": "legacy", "kind": "song_art"}

    def test_the_credited_record_names_the_class(self):
        cases = {
            "wiki upload": (entry(self.WIKI), "wiki"),
            "archives class token": (entry(self.REPOST), "community_repost"),
            "artist upload": (entry(self.ARTIST), None),
            "legacy texture": (entry(self.LEGACY), None),
            "artist file also reposted": (entry(self.ARTIST, self.REPOST), None),
            "wiki file also reposted": (entry(self.WIKI, self.REPOST), "wiki"),
            "prose instead of a token": (entry({**self.REPOST, "provenance": "Reposted somewhere."}), None),
            "a bare record": (self.REPOST, "community_repost"),
        }
        for name, (asset, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(build.slide_provenance(asset).get("data-provenance"), expected)

    def test_each_composer_line_names_the_sources_that_give_it(self):
        names = {"wikis:fandom": "DEEMO Fandom Wiki", "wikis:bwiki": "Bilibili DEEMO Wiki"}
        BWIKI, FANDOM = ["wikis:bwiki", "Bilibili DEEMO Wiki"], ["wikis:fandom", "DEEMO Fandom Wiki"]
        fandom = {
            **self.WIKI,
            "id": "wikis:fandom:1",
            "source_id": "wikis:fandom",
            "composer": "Sakuzyo",
            "composer_source": "wikis:bwiki",
        }
        bwiki = {**self.WIKI, "composer": "Sakuzyo"}
        # Lavuestia Mutanz: BWIKI's upload credits its own spelling; Fandom's copy spells the credit differently.
        respelled = {
            **self.WIKI,
            "id": "wikis:fandom:2",
            "source_id": "wikis:fandom",
            "composer": "Narsil Feat. Himeko",
        }
        cases = {
            "borrowed by the credited record": (entry(fandom), [[BWIKI]]),
            "the credited record gives its own": (entry(bwiki, fandom), None),
            "the supplier's own record follows": (entry(fandom, bwiki), [[BWIKI]]),
            "only another record gives one": (entry(self.REPOST, bwiki), [[BWIKI]]),
            "several suppliers of one credit": (
                entry(self.ARTIST, fandom, {**bwiki, "source_id": "wikis:other"}),
                [[BWIKI, ["wikis:other", "wikis:other"]]],
            ),
            "another spelling from another source": (
                entry({**bwiki, "composer": "Narsil feat. Himeko (Luna)"}, respelled),
                [[], [FANDOM]],
            ),
            "the same credit spelled alike": (entry(bwiki, {**respelled, "composer": "SAKUZYO"}), None),
            "two spellings, neither the caption's": (
                entry(self.REPOST, bwiki, {**respelled, "composer": "Sakuzyo (Ice)"}),
                [[BWIKI], [FANDOM]],
            ),
            "no composer": (entry(self.WIKI), None),
            "a bare record": (fandom, [[BWIKI]]),
        }
        for name, (asset, expected) in cases.items():
            with self.subTest(name):
                shown = build.slide_composer_source(asset, names).get("data-composer-sources")
                self.assertEqual(json.loads(shown) if shown else None, expected)
                if expected:  # one entry per line of the credit the notes show
                    self.assertEqual(len(expected), len(build.slide_notes(asset)["data-composer"].split("\n")))

    def test_rendered_slides_carry_the_class_next_to_the_kind(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "templates").mkdir()
            (root / "templates/slideshow.html").write_text("<main>\n@python-work-area\n</main>\n", encoding="utf-8")
            assets = [
                entry(
                    record,
                    url=f"assets/{index}.png",
                    title=f"Art {index}",
                    source_name="Source",
                    page_url="https://example.test/",
                    width=8,
                    height=8,
                )
                for index, record in enumerate((self.REPOST, self.ARTIST))
            ]
            slides = Slides(build.render_slideshow(root, {"assets": assets})).slides
        self.assertEqual([slide.get("data-provenance") for slide in slides], ["community_repost", None])
        self.assertEqual(list(slides[0])[list(slides[0]).index("data-kind") + 1], "data-provenance")


class CommittedSlideshowTests(unittest.TestCase):
    """The generated slideshow (index.html) qualifies reposts and wiki uploads, and credits wiki art's composer."""

    @classmethod
    def setUpClass(cls):
        cls.slides = Slides((ROOT / "index.html").read_text(encoding="utf-8")).slides
        cls.messages = messages("src/i18n/slideshow.js")
        cls.catalog = read_json("data/catalog.json")

    def test_every_slide_class_has_a_label_in_both_languages(self):
        tokens = {slide["data-provenance"] for slide in self.slides if slide.get("data-provenance")}
        self.assertIn("community_repost", tokens)
        # The slideshow names every class the archive viewer labels, so a new class is labelled on both pages.
        archive = {
            key.split(".", 2)[2] for key in messages("src/i18n/archive.js")["en"] if key.startswith("provenance.class.")
        }
        for language, table in self.messages.items():
            with self.subTest(language=language):
                self.assertEqual(
                    sorted(token for token in tokens | archive if f"slideshow.provenance.{token}" not in table), []
                )

    def test_reposts_and_wiki_uploads_are_qualified(self):
        by_source = {}
        for slide in self.slides:
            by_source.setdefault(slide["data-source-id"].split(":")[0], []).append(slide.get("data-provenance"))
        tumblr = [
            slide.get("data-provenance")
            for slide in self.slides
            if slide["data-source-id"] == "archives:rayarkmusic-tumblr"
        ]
        self.assertTrue(tumblr, "No Tunes of Rayark slides")
        self.assertEqual(set(tumblr), {"community_repost"})
        self.assertEqual(set(by_source["wikis"]), {"wiki"})
        self.assertEqual(set(by_source["legacy"]) | set(by_source["artists"]), {None})

    def test_the_template_qualifies_the_kind(self):
        # No offline test runs the page, so the wiring is checked in the source: notesFor looks up the slide's class
        # label, and when there is one it goes into the eyebrow as a notes-provenance span inside the notes-kind label.
        notes = function_body((ROOT / "templates/slideshow.html").read_text(encoding="utf-8-sig"), "notesFor")
        self.assertRegex(
            notes,
            r'var origin = data\.provenance && DEEMO_I18N\.has\("slideshow\.provenance\." \+ data\.provenance\)'
            r'\s*\? DEEMO_I18N\.t\("slideshow\.provenance\." \+ data\.provenance\) : "";',
        )
        self.assertRegex(
            notes,
            r'var label = element\("span", "notes-kind", kind\);'
            r'\s*if \(origin\) label\.append\(element\("span", "notes-provenance", [^;]*\+ origin\)\);'
            r"\s*eyebrow\.append\(label\);",
        )
        self.assertRegex(notes, r"notes\.append\(eyebrow, title\);")

    def test_the_caption_names_a_community_copy(self):
        # The eyebrow is hidden on the smallest screens and under Alice's dedication, so the caption's source line says
        # it too for a community copy (#asset-origin after the source link), whose source can read as official.
        template = (ROOT / "templates/slideshow.html").read_text(encoding="utf-8-sig")
        markup = '<span data-i18n="slideshow.caption.source">Source</span></a><span id="asset-origin"></span>&nbsp;·'
        self.assertIn(markup, template)
        self.assertTrue(markup in (ROOT / "index.html").read_text(encoding="utf-8"), "Rebuild the catalog")
        caption = function_body(template, "showCaption")
        self.assertRegex(
            caption,
            r"origin\.replaceChildren\(\);\s*if \(/\^community_/\.test\(token\) && "
            r'DEEMO_I18N\.has\("slideshow\.provenance\." \+ token\)\) \{',
        )
        self.assertRegex(
            caption, r'var label = element\("span", null, DEEMO_I18N\.t\("slideshow\.provenance\." \+ token\)\);'
        )
        self.assertRegex(caption, r'origin\.append\("\\u00a0· ", label\);')
        self.assertTrue(
            {"community_repost", "community_edit", "community_scan"}
            <= {key.split(".", 2)[2] for key in self.messages["en"] if key.startswith("slideshow.provenance.")}
        )

    def test_a_borrowed_composer_credit_names_its_source(self):
        # The caption credits the entry's first record, so a credit line that only another source's page gives (a
        # composer_source, or another record's spelling) names that source under it, by id so the slideshow can
        # localize it. Checked against the catalog the slides are built from, not pinned to today's records: which wiki
        # supplies a credit is upstream data.
        names = {source["id"]: source["name"] for source in self.catalog["sources"]}
        entries = {asset["id"]: asset for asset in self.catalog["assets"]}
        borrowed = 0
        for slide in self.slides:
            records = entries[slide["data-id"]]["provenance"]
            credited = [record for record in records if record.get("composer")]
            shown = json.loads(slide.get("data-composer-sources") or "null")
            with self.subTest(slide=slide["data-id"]):
                if shown:
                    self.assertEqual(len(shown), len(slide["data-composer"].split("\n")))
                    for sources in shown:
                        self.assertNotIn(slide["data-source-id"], [key for key, _ in sources])
                        self.assertEqual([name for _, name in sources], [names[key] for key, _ in sources])
                if len(credited) == 1 and credited[0] is records[0]:
                    source = credited[0].get("composer_source")
                    expected = [[[key, names[key]] for key in source.split(" / ")]] if source else None
                    self.assertEqual(shown, expected, "Rebuild the catalog")
                    borrowed += bool(source)
        if any(record.get("composer_source") for record in read_json(MANIFEST)["assets"]):
            self.assertGreater(borrowed, 0)
        for language, table in self.messages.items():
            with self.subTest(language=language):
                self.assertEqual(re.findall(r"\{(\w+)\}", table["slideshow.notes.composer_source"]), ["source"])
        template = (ROOT / "templates/slideshow.html").read_text(encoding="utf-8-sig")
        self.assertRegex(
            function_body(template, "notesFor"),
            r'metaRow\(meta, DEEMO_I18N\.t\("slideshow\.notes\.music"\), data\.composer, composerCredits\(data\)\);\s*'
            r'metaRow\(meta, DEEMO_I18N\.t\("slideshow\.notes\.artist"\), data\.artist\);',
        )
        credits = function_body(template, "composerCredits")
        self.assertRegex(credits, r"JSON\.parse\(data\.composerSources\)")
        self.assertRegex(credits, r'DEEMO_I18N\.t\("slideshow\.notes\.composer_source", \{source: sources\.map\(')
        self.assertRegex(credits, r"return DEEMO_I18N\.sourceName\(source\[0\], source\[1\]\);")

    def test_wiki_art_is_credited_and_found_by_its_composer(self):
        records = [record for asset in self.catalog["assets"] for record in asset["provenance"]]
        manifest = {record["id"]: record.get("composer") for record in read_json(MANIFEST)["assets"]}
        wiki = {record["id"]: record.get("composer") for record in records if record["family"] == "wikis"}
        self.assertEqual(sorted(wiki), sorted(manifest))
        self.assertEqual([key for key in sorted(wiki) if wiki[key] != manifest[key]], [], "Rebuild the catalog")
        # The archive search indexes every record's composer: "Sakuzyo" finds the Fandom and BWIKI Altale too.
        found = {
            record["source_id"]
            for asset in self.catalog["assets"]
            if asset["gallery"]
            if any("Sakuzyo" in (record.get("composer") or "") for record in asset["provenance"])
            for record in asset["provenance"]
            if record["title"] == "Altale"
        }
        self.assertTrue({"legacy", "wikis:fandom", "wikis:bwiki"} <= found, found)
        credited = [
            slide
            for slide in self.slides
            if slide["data-source-id"].startswith("wikis:") and slide.get("data-composer")
        ]
        self.assertGreater(len(credited), 400)
        self.assertIn("Sakuzyo", {slide["data-composer"] for slide in credited if slide["data-title"] == "Altale"})


class ArchiveComposerTests(unittest.TestCase):
    """The archive viewer names the source of a composer credit taken from another wiki's song page."""

    def test_a_borrowed_credit_names_its_source_in_both_languages(self):
        for language, table in messages("src/i18n/archive.js").items():
            with self.subTest(language=language):
                self.assertEqual(re.findall(r"\{(\w+)\}", table["provenance.composer"]), ["composer"])
                self.assertEqual(re.findall(r"\{(\w+)\}", table["provenance.composer_source"]), ["source"])
        # The credit itself always reads exactly as provenance.composer, which the browser smoke test expects; a
        # borrowed one is followed by its own paragraph naming the wiki that gave it.
        script = (ROOT / "src/archive.js").read_text(encoding="utf-8")
        self.assertRegex(
            function_body(script, "provenanceBlock"), r"if \(p\.composer\) block\.append\(\.\.\.composerLines\(p\)\);"
        )
        lines = function_body(script, "composerLines")
        self.assertRegex(
            lines,
            r'const lines = \[element\("p", t\("provenance\.composer", \{composer: textValue\(p\.composer\)\}\)\)\];',
        )
        self.assertRegex(
            lines,
            r'if \(p\.composer_source\) \{\s*const source = textValue\(p\.composer_source\)\.split\(" / "\)'
            r"\.map\(\(id\) => i18n\.sourceName\(id, ",
        )
        self.assertRegex(lines, r'lines\.push\(element\("p", t\("provenance\.composer_source", \{source\}\)\)\);\s*\}')
        self.assertRegex(lines, r"return lines;\s*$")


class ArchiveUpstreamTests(unittest.TestCase):
    """The archive viewer states every upstream status and offers the newer version of a superseded record."""

    def test_every_upstream_status_the_build_accepts_is_labelled(self):
        for language, table in messages("src/i18n/archive.js").items():
            with self.subTest(language=language):
                self.assertEqual(
                    [status for status in build.UPSTREAM_STATUSES if f"upstream.{status}" not in table], []
                )
                self.assertIn("{status}", table["provenance.upstream"])
                self.assertEqual(set(re.findall(r"\{(\w+)\}", table["provenance.superseded_by"])), {"width", "height"})

    def test_a_superseded_record_offers_its_newer_version(self):
        # As for the slideshow, the wiring is checked in the source: the record's upstream notes end with a paragraph
        # holding a button that shows the newer entry, and show() opens that entry, clearing filters that hide it.
        script = (ROOT / "src/archive.js").read_text(encoding="utf-8")
        self.assertRegex(
            function_body(script, "provenanceBlock"),
            r"if \(p\.upstream_status\) block\.append\(\.\.\.upstreamNotes\(p\)\);",
        )
        notes = function_body(script, "upstreamNotes")
        self.assertRegex(notes, r"record\.id === p\.superseded_by")
        self.assertIn('t("provenance.superseded_by", {width: newer.width, height: newer.height})', notes)
        self.assertRegex(notes, r'button\.addEventListener\("click", \(\) => show\(newer\)\);')
        self.assertRegex(notes, r"paragraph\.append\(button\);\s*notes\.push\(paragraph\);")
        self.assertRegex(notes, r"return notes;\s*$")
        show = function_body(script, "show")
        self.assertRegex(show, r'if \(!filtered\.includes\(asset\)\) \{ \$\("filters"\)\.reset\(\); filter\(\); \}')
        self.assertRegex(show, r"const index = filtered\.indexOf\(asset\);\s*if \(index < 0\) return;\s*open\(index\);")
        self.assertRegex(show, r'\$\("viewer-title"\)\.focus\(\);\s*$')


if __name__ == "__main__":
    unittest.main()
