#!/usr/bin/env python3
"""Fetch public DEEMO 1 wiki artwork without altering the downloaded images.

Dependencies: requests, Pillow. Run from anywhere; paths are relative to this repo.
The manifests preserve source metadata separately from measured downloaded bytes.
Image downloads go only to the wikis' image paths listed in scripts/check_sources.py.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import re
import sys
import threading
import time
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from io import BytesIO
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse, urlsplit

import requests
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
SOURCES = {
    "fandom": {
        "id": "wikis:fandom",
        "name": "DEEMO Wiki / Fandom (DEEMO 1 song categories)",
        "url": "https://deemo.fandom.com/wiki/Category:Songs",
        "api_url": "https://deemo.fandom.com/api.php",
        "page_base": "https://deemo.fandom.com/wiki/",
        "song_category": "Category:Songs",
    },
    "bwiki": {
        "id": "wikis:bwiki",
        "name": "Bilibili DEEMO Wiki",
        "url": "https://wiki.biligame.com/deemo/分类:歌曲",
        "api_url": "https://wiki.biligame.com/deemo/api.php",
        "page_base": "https://wiki.biligame.com/deemo/",
        "song_category": "Category:歌曲",
    },
}
HEADERS = {"User-Agent": "DEEMO-Public-Art-Archive/1.0 (personal research; 4 workers max)"}
# Transient statuses worth another attempt; 567 is BWIKI's EdgeOne rate limiting.
RETRY_STATUSES = {429, 500, 502, 503, 504, 567}
ATTEMPTS = 3
# Rate limiting outlasts a server hiccup, so these statuses get RATE_LIMIT_ATTEMPTS attempts, counted apart from the
# other errors (see retried()), and without a Retry-After the waits start at RATE_LIMIT_DELAY seconds and double up to
# MAX_RETRY_AFTER (5, 10, 20, 30 and 30 s), which also caps a Retry-After so that a run stays bounded. A host of
# EDGEONE_QUOTA has a schedule of its own (see rate_limit_schedule()).
RATE_LIMITED = {429, 567}
RATE_LIMIT_ATTEMPTS = 6
RATE_LIMIT_DELAY = 5
MAX_RETRY_AFTER = 30
# BWIKI's API host resolves by turns to Tencent EdgeOne and to another CDN. Measured from GitHub's runners on
# 2026-11-30, EdgeOne answered five API requests of an address and blocked the sixth with HTTP 567 whether the six were
# sent within 5 s or over 5 minutes, also over one keep-alive connection; nine requests sent 125 s apart were all
# answered. A blocked address was still blocked 20 minutes later and answered again after 30, for five requests more.
# The other CDN answered every request. Discovery sends BWIKI nine requests, so it used to be blocked whenever EdgeOne
# answered them (the source checks of 2026-10-19, 2026-10-26, 2026-11-09 and 2026-11-30). EDGEONE_QUOTA is the most a
# host is asked for, as (requests, seconds): the five requests within the ten minutes measured, and half a minute more.
# Only the requests that EdgeOne answered count, by EDGEONE_HEADER, its request ID on every answer, and those that got
# no answer. See await_quota() and count_request().
EDGEONE_HEADER = "EO-LOG-UUID"
EDGEONE_QUOTA = {"wiki.biligame.com": (5, 630)}
EDGEONE_REQUESTS = defaultdict(list)  # host: time.monotonic() at each of the latest requests that count
QUOTA_LOCK = threading.Lock()
# A request to a host of EDGEONE_QUOTA that is rate limited all the same gets EDGEONE_ATTEMPTS attempts and waits
# EDGEONE_WAIT seconds before each further one (2,700 s in all), which also caps a Retry-After there. Discovery needs
# every one of these requests, and EdgeOne blocked an address for up to 30 minutes, or 35 when this script asked again
# every five minutes from 10 s into the block: a request sent while more than five came within the ten minutes seems
# to start the block anew, which the first two attempts here can do, so a block may last 40 minutes from its start.
# The attempts go on for 45, they are far fewer than EdgeOne answers, and one of them is answered as soon as the host
# name resolves to BWIKI's other CDN, which took up to ten minutes.
EDGEONE_ATTEMPTS = 10
EDGEONE_WAIT = 300
TIMEOUT = (10, 25)  # seconds to connect, and to wait for each read
# A request follows at most this many redirects, each checked like the first URL (see download_allowed() and get()).
MAX_REDIRECTS = 5
# The most bytes read from one image response, read in CHUNK_BYTES pieces; the largest wiki image is about 2.1 MiB.
MAX_IMAGE_BYTES = 64 * 1024 * 1024
# The most bytes read from one response of get(): an API query, the DeemoSongs JSON or the illustrator index page.
MAX_RESPONSE_BYTES = 64 * 1024 * 1024
CHUNK_BYTES = 1024 * 1024
# The public attributes of a requests.Response other than its body: those requests itself keeps when it pickles one.
RESPONSE_FIELDS = ("status_code", "headers", "url", "history", "encoding", "reason", "cookies", "elapsed", "request")
# The most continuation requests one MediaWiki list (or one batch of titles) may take, far above any real list: each
# request brings up to 500 rows, so as many requests would list half a million.
MAX_CONTINUATIONS = 1000
RASTER = re.compile(r"\.(png|jpe?g|webp|gif)$", re.I)
UI = re.compile(r"^(arrow|bbook|ac-icon|fc-icon|logo|wikilogo)(\.|$)|titletab|screenshot|^\d{8} |DEEMO[ _]II", re.I)
# Shortest edge of a collection cover; anything smaller is a UI tab or icon (the smallest real cover is 142 px).
MIN_COVER_EDGE = 100
# Characters MediaWiki forbids in page titles, so a link built from a name containing one cannot resolve.
ILLEGAL_TITLE = re.compile(r"[#<>\[\]{}|]")
COMPOSER_CATEGORY = "Category:Songs by "
# Fandom's song pages link five collections under a misspelled or short name; its redirects give the pages' titles.
COLLECTION_NAMES = {
    "Eshen Chen Collection": "Eshen Chen collection Vol.1:Transmission",
    "M2U x Nicode Collection": "M2U \u00d7 Nicode collection",
    "M2U x Nicode Collection Vol.2": "M2U \u00d7 Nicode collection Vol.2",
    "Rabpit Colllection": "Rabpit collection",
    "Sakuzyo Colllection": "Sakuzyo collection",
}
# The manifest's entry for the Japanese wiki's illustrator directory, reference data kept next to the wiki sources.
ILLUSTRATOR_SOURCE_ID = "wikis:wikiwiki-illustrators"
# Optional record fields describing how a carried-forward record relates to the current upstream file.
UPSTREAM_FIELDS = ("upstream_status", "superseded_by")
# Optional candidate fields a record copies at its end, in this order (then delivery_note), on download and re-run.
SONG_INDEX_FIELDS = ("composer", "composer_source", "collection_aliases")
# Optional candidate fields a record copies after "provenance", in this order, on download and re-run.
CANDIDATE_FIELDS = ("artist", "variant_note", "mapping_method")
# The optional fields download() writes after "provenance", in its order; a re-run puts a new one in the same place.
AFTER_PROVENANCE = ("provenance", *CANDIDATE_FIELDS, "layout_note", "wiki_extmetadata")


def _load_source_check():
    """scripts/check_sources.py, loaded by its path (python -I puts no script directory on sys.path). Its
    DOWNLOAD_LOCATIONS and download_url_allowed() say where each wiki serves its images: the source check refuses a
    proposed snapshot on the same terms, so the two cannot drift apart. It uses only the standard library."""
    path = Path(__file__).resolve().with_name("check_sources.py")
    spec = importlib.util.spec_from_file_location("check_sources", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check_sources = _load_source_check()


class IncompleteList(RuntimeError):
    """A MediaWiki list that could not be read to its end: the server repeated a continuation, sent one that is not an
    object, or still continued after MAX_CONTINUATIONS continuation requests (MAX_CONTINUATIONS + 1 requests in all).
    Discovery stops with it, so no snapshot is written from a list cut short."""


class RefusedDownload(ValueError):
    """A request not made or a response not read: an image URL outside the wiki's image path, a URL of get() off its
    first URL's https host, a redirect whose Location is not UTF-8, too many redirects, or a body over its byte limit
    (MAX_IMAGE_BYTES or MAX_RESPONSE_BYTES). It is not retried, and no other URL of an image candidate is tried."""


def now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def http_status(error):
    """The status of an HTTPError's response, or None for any other requests error."""
    return error.response.status_code if isinstance(error, requests.HTTPError) else None


def retry_delay(error, attempt, first, longest):
    """Seconds to wait before the next attempt, where attempt counts (from 0) the earlier failures of error's kind (see
    retried()): the server's Retry-After (seconds or an HTTP date), or else exponential backoff from first seconds for
    a RATE_LIMITED status, either one capped at longest; for any other error without a Retry-After, 1 s, then 2 s."""
    response = getattr(error, "response", None)
    value = response.headers.get("Retry-After") if response is not None else None
    if value:
        try:
            seconds = float(value)
        except ValueError:
            try:
                seconds = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
            except (TypeError, ValueError):
                seconds = math.nan
        if not math.isnan(seconds):
            return min(max(seconds, 0.0), longest)
    if http_status(error) in RATE_LIMITED:
        return min(first * 2**attempt, longest)
    return min(2**attempt, 8)


def report(message):
    """A line on standard error about a wait, before a failed request is made again or for a host's quota, so that a
    run's log shows what the run waited for and how long (standard output keeps the progress lines and a full run's
    JSON summary)."""
    print(message, file=sys.stderr, flush=True)


def failed_request(error):
    """A requests error for a log line, without the URL's query (a batch of 30 titles): the status and host of an
    HTTPError ("HTTP 567 from wiki.biligame.com"), else the error's class and, if requests names it, the host."""
    status = http_status(error)
    url = getattr(error.response if status is not None else error.request, "url", None)
    host = urlsplit(url).hostname if isinstance(url, str) else None
    return (f"HTTP {status}" if status is not None else type(error).__name__) + (f" from {host}" if host else "")


def rate_limit_schedule(host):
    """What a request to host gets after rate limiting, as (attempts, first wait, longest wait) in seconds: for a host
    of EDGEONE_QUOTA, EDGEONE_ATTEMPTS attempts EDGEONE_WAIT apart; for any other, RATE_LIMIT_ATTEMPTS attempts from
    RATE_LIMIT_DELAY to MAX_RETRY_AFTER apart. The longest wait also caps a Retry-After (see retry_delay())."""
    if host in EDGEONE_QUOTA:
        return EDGEONE_ATTEMPTS, EDGEONE_WAIT, EDGEONE_WAIT
    return RATE_LIMIT_ATTEMPTS, RATE_LIMIT_DELAY, MAX_RETRY_AFTER


def retried(call, *args, schedule):
    """call(*args), called again after a connection error, a timeout or an HTTP error whose status is in
    RETRY_STATUSES, waiting retry_delay() in between and saying so with report(); any other HTTP error is raised at
    once. schedule is a rate_limit_schedule(): rate limiting (a RATE_LIMITED status) and the other retried errors are
    counted apart, and the error that is the schedule's attempts-th of the one kind or the ATTEMPTS-th of the other is
    raised, so call is made at most ATTEMPTS + the schedule's attempts - 1 times."""
    rate_limit_attempts, first, longest = schedule
    failures = Counter()  # the failed calls so far, keyed by whether they were rate limited
    while True:
        try:
            return call(*args)
        except requests.RequestException as error:
            status = http_status(error)
            if status is not None and status not in RETRY_STATUSES:
                raise
            limited = status in RATE_LIMITED
            limit = rate_limit_attempts if limited else ATTEMPTS
            if failures[limited] + 1 >= limit:
                raise
            delay = retry_delay(error, failures[limited], first, longest)
            failures[limited] += 1
            kind = "rate-limited attempt" if limited else "failed attempt"
            report(f"{failed_request(error)}: {kind} {failures[limited]} of {limit}, the next one in {delay:g} s")
            time.sleep(delay)


def on_host(url, host):
    """Whether url is an https URL on exactly host, with no user or port other than 443, both as written and as requests
    sends it (urllib3 reads a backslash as the start of the path, so "https://a\\@b/" goes to a)."""
    try:
        raw = urlsplit(url)
        sent = urlsplit(requests.Request("GET", url).prepare().url)
        ports = {raw.port, sent.port}
    except (ValueError, requests.RequestException):
        return False
    return (
        raw.scheme == sent.scheme == "https"
        and raw.hostname == sent.hostname == host
        and ports <= {None, 443}
        and "@" not in raw.netloc + sent.netloc
    )


def with_body(response, body):
    """A requests.Response like response (its RESPONSE_FIELDS) whose body is body. requests reads that body from raw,
    the response's file-like body, as it reads any other, so .content, .text and .json() serve these bytes decoded as
    requests decodes them. Only public attributes are set: nothing depends on where requests keeps a body it has read."""
    served = requests.Response()
    for field in RESPONSE_FIELDS:
        setattr(served, field, getattr(response, field))
    served.raw = BytesIO(body)
    return served


def not_utf8(header):
    """The refusal of a redirect whose Location header (as http.client decodes it, latin-1) is not UTF-8: a
    RefusedDownload, so it is not retried and nothing more is requested."""
    return RefusedDownload(f"Refusing a redirect whose Location is not UTF-8: {header!r}")


def close_redirect(response, *args, **kwargs):
    """The response hook of send(): closes a redirect response as soon as requests has its status line and headers.
    Session.send reads the rest of a redirect's body before it returns, even for a redirect it does not follow (to
    release the connection, while it prepares the request Response.next would send), and read_body() never reads a
    redirect, so no byte limit would apply to that body; once the response is closed, nothing more of it is read."""
    if response.is_redirect:
        response.close()


def await_quota(host):
    """Waits until EdgeOne would answer one more request to host, a host of EDGEONE_QUOTA: until fewer requests than
    the quota's count (see count_request()) within the quota's seconds, and says so with report() unless the wait is
    under a second. The wait comes before it is known which CDN answers next, and no host waits while only the other
    CDN has answered. It holds for requests made one after another, as the callers of get() make them: a request
    still on its way is not counted, so several threads asking at once could pass together."""
    if host not in EDGEONE_QUOTA:
        return
    requests_allowed, seconds = EDGEONE_QUOTA[host]
    with QUOTA_LOCK:
        counted = EDGEONE_REQUESTS[host]
        wait = counted[-requests_allowed] + seconds - time.monotonic() if len(counted) >= requests_allowed else 0
    if wait >= 1:
        report(
            f"EdgeOne answered {requests_allowed} requests to {host} within {seconds} s, as many as it answers:"
            f" the next request in {wait:.0f} s"
        )
    if wait > 0:
        time.sleep(wait)


def count_request(url, response=None):
    """Counts a request of url towards the quota of url's host if EdgeOne answered it, a refusal included, or if it
    got no answer (response None): it may have reached EdgeOne all the same. An answer of the host's other CDN is not
    counted. Only as many requests as the quota's are kept."""
    host = urlsplit(url).hostname
    if host in EDGEONE_QUOTA and (response is None or EDGEONE_HEADER in response.headers):
        with QUOTA_LOCK:
            counted = EDGEONE_REQUESTS[host]
            counted.append(time.monotonic())
            del counted[: -EDGEONE_QUOTA[host][0]]


def send(url, headers, **options):
    """requests.get(url) with HEADERS and headers, this script's timeout and options, streamed and following no redirect;
    a redirect response is closed before its body is read (see close_redirect()). requests still reads its Location
    (Session.send prepares the request Response.next would send) and raises UnicodeDecodeError, which is no
    RequestException, for a Location that is not UTF-8 before it returns the response: that is raised as not_utf8().
    The request is counted towards its host's quota, whether it was answered or failed (see count_request())."""
    try:
        response = requests.get(
            url,
            headers={**HEADERS, **headers},
            timeout=TIMEOUT,
            allow_redirects=False,
            stream=True,
            hooks={"response": close_redirect},
            **options,
        )
    except UnicodeDecodeError as error:
        count_request(url)
        raise not_utf8(bytes(error.object).decode("latin-1")) from None
    except requests.RequestException:
        count_request(url)
        raise
    count_request(url, response)
    return response


def page_response(url, params, headers):
    """One request of get(), following no redirect, its body read here up to MAX_RESPONSE_BYTES, so a connection lost
    mid-body is retried like any other request. A response that is not a redirect is returned with the bytes read as
    its body (see with_body()). Every one of these requests, also one that retried() makes again, first waits for its
    host's quota of EdgeOne answers, if it has one (see await_quota())."""
    await_quota(urlsplit(url).hostname)
    response = send(url, headers or {}, params=params)
    try:
        response.raise_for_status()
        return response if response.is_redirect else with_body(response, read_body(response, MAX_RESPONSE_BYTES))
    finally:
        response.close()


def get(url, *, params=None, headers=None):
    """The response of url, one of this script's fixed https URLs (the wikis' api.php, the DeemoSongs JSON, the
    illustrator index), with its body read.

    Redirects are followed by hand (see redirect_target()), at most MAX_REDIRECTS of them and only to https URLs on url's
    own host, and the body is read up to MAX_RESPONSE_BYTES; otherwise RefusedDownload is raised before anything more is
    requested or read. Connection errors and RETRY_STATUSES are retried (see retried()), rate limiting on the schedule
    of url's host (see rate_limit_schedule()). Every request waits for its host's quota of EdgeOne answers, if it has
    one (see page_response())."""
    host = urlsplit(url).hostname
    for _ in range(MAX_REDIRECTS + 1):
        if not on_host(url, host):
            raise RefusedDownload(f"Refusing a request off {host}: {url!r}")
        response = retried(page_response, url, params, headers, schedule=rate_limit_schedule(host))
        if not response.is_redirect:
            return response
        url, params = redirect_target(response), None  # the Location carries its own query
    raise RefusedDownload(f"Refusing to follow more than {MAX_REDIRECTS} redirects: {url!r}")


def download_allowed(source, url):
    """Whether url may be requested for an image of source: an https URL under that wiki's image path, as
    check_sources.download_url_allowed() decides from DOWNLOAD_LOCATIONS, both as written and as requests sends it."""
    if not check_sources.download_url_allowed(source, url):
        return False
    try:
        sent = requests.Request("GET", url).prepare().url
    except (ValueError, requests.RequestException):
        return False
    return check_sources.download_url_allowed(source, sent)


def read_body(response, limit):
    """The body of a streamed response. Past limit bytes it raises RefusedDownload: at once when the Content-Length
    says so, otherwise at the chunk that crosses the limit, so no more is read or kept."""
    declared = str(response.headers.get("Content-Length") or "")
    if re.fullmatch(r"[0-9]+", declared) and int(declared) > limit:
        raise RefusedDownload(
            f"Refusing a response of {int(declared)} bytes, over the {limit}-byte limit: {response.url!r}"
        )
    chunks, size = [], 0
    for chunk in response.iter_content(chunk_size=CHUNK_BYTES):
        size += len(chunk)
        if size > limit:
            raise RefusedDownload(f"Refusing a response over the {limit}-byte limit: {response.url!r}")
        chunks.append(chunk)
    return b"".join(chunks)


def image_response(url, headers):
    """One request of an image download, following no redirect: (response, body), body None for a redirect. The body
    is streamed and read here, so a connection lost mid-body is retried like any other request (see get_image())."""
    response = send(url, headers)
    try:
        response.raise_for_status()
        return response, None if response.is_redirect else read_body(response, MAX_IMAGE_BYTES)
    finally:
        response.close()


def redirect_target(response):
    """The absolute URL a redirect response sends to, read from its Location as requests reads it: http.client decodes
    header bytes as latin-1, so the header is encoded back and decoded as UTF-8 (a raw UTF-8 file name stays itself
    instead of turning into mojibake), parsed with urlparse (which drops tabs, CR and LF anywhere and C0 controls or
    spaces at the start), requoted, and resolved against the response's URL. A Location that is not UTF-8 raises
    not_utf8(); requests refuses it already in send(), so this only guards a response that did not come through it."""
    header = response.headers["Location"]
    try:
        location = header.encode("latin-1").decode("utf-8")
    except UnicodeError:
        raise not_utf8(header) from None
    return urljoin(response.url, requests.utils.requote_uri(urlparse(location).geturl()))


def get_image(source, url, headers):
    """The final response of an image download of source, and its body.

    Every URL requested, the first and each redirect target, must pass download_allowed(); redirects are followed by
    hand (see redirect_target()), at most MAX_REDIRECTS of them, and the body is read up to MAX_IMAGE_BYTES. Otherwise RefusedDownload is
    raised before anything more is requested or read. Connection errors and RETRY_STATUSES are retried like get()."""
    for _ in range(MAX_REDIRECTS + 1):
        if not download_allowed(source, url):
            raise RefusedDownload(f"Refusing a download URL outside the wiki's image path: {url!r}")
        response, body = retried(image_response, url, headers, schedule=rate_limit_schedule(urlsplit(url).hostname))
        if body is not None:
            return response, body
        url = redirect_target(response)
    raise RefusedDownload(f"Refusing to follow more than {MAX_REDIRECTS} redirects: {url!r}")


def api(source, **params):
    result = get(SOURCES[source]["api_url"], params={"action": "query", "format": "json", **params}).json()
    if "error" in result:
        raise RuntimeError(str(result["error"]))
    return result


def continued(source, label, **params):
    """Each response of the api() query params, following its `continue` until a response has none; the caller may
    stop early. A continuation the server already sent (it would loop), one that is not an object, or one more after
    MAX_CONTINUATIONS continuation requests raises IncompleteList, naming label: a list is never cut short silently."""
    incomplete = f"{source} {label} is incomplete"
    continuation, sent = {}, {json.dumps({})}
    for _ in range(MAX_CONTINUATIONS + 1):
        result = api(source, **params, **continuation)
        yield result
        if "continue" not in result:
            return
        continuation = result["continue"]
        if not isinstance(continuation, dict):
            raise IncompleteList(f"{incomplete}: the continuation {continuation!r} is not an object")
        key = json.dumps(continuation, sort_keys=True)
        if key in sent:
            raise IncompleteList(f"{incomplete}: the server repeated the continuation {continuation!r}")
        sent.add(key)
    raise IncompleteList(f"{incomplete}: still continued after {MAX_CONTINUATIONS} continuation requests")


def category(source, title):
    rows = []
    for result in continued(source, f"{title} members", list="categorymembers", cmtitle=title, cmlimit="max"):
        rows.extend(row for row in result.get("query", {}).get("categorymembers", []) if row["ns"] == 0)
    return rows


def allimages(source):
    rows = []
    for result in continued(
        source, "allimages", list="allimages", ailimit="max", aiprop="size|url|mime|timestamp|sha1"
    ):
        rows.extend(result.get("query", {}).get("allimages", []))
    return rows


def pages(source, titles):
    merged = {}
    for start in range(0, len(titles), 30):
        batch = titles[start : start + 30]
        for result in continued(
            source,
            f"pages {batch[0]!r} and the {len(batch) - 1} after it",
            titles="|".join(batch),
            redirects=1,
            prop="revisions|images|categories|info",
            rvprop="content|timestamp",
            rvslots="main",
            imlimit="max",
            cllimit="max",
            inprop="url",
        ):
            for page in result.get("query", {}).get("pages", {}).values():
                if "missing" in page:
                    continue
                target = merged.setdefault(page["title"], {**page, "images": [], "categories": []})
                for field in ("images", "categories"):
                    seen = {row["title"] for row in target[field]}
                    target[field].extend(row for row in page.get(field, []) if row["title"] not in seen)
                # A continued response can bring what the first copy of the page lacked, such as its revisions
                # (the wikitext) when the result-size limit stopped the first one.
                for key, value in page.items():
                    target.setdefault(key, value)
    return list(merged.values())


def awaits_imageinfo(page):
    """Whether an imageinfo response page names a file MediaWiki can describe: any page but a missing one that no file
    repository knows ("known" marks a file kept in a shared repository without a local description page)."""
    return "missing" not in page or "known" in page


def imageinfo(source, titles):
    """The current revision's imageinfo of each file in titles that has one, keyed by page title."""
    infos = {}
    for start in range(0, len(titles), 50):
        batch = titles[start : start + 50]
        # At its result-size limit MediaWiki answers only part of the batch and returns `continue` for the rest; for a
        # one-title batch that `continue` can bring the current revision (iistart set to its own timestamp).
        for result in continued(
            source,
            f"imageinfo of {batch[0]!r} and the {len(batch) - 1} files after it",
            titles="|".join(batch),
            prop="imageinfo",
            iiprop="size|url|mime|timestamp|sha1|extmetadata",
            iilimit=1,
        ):
            listed = result.get("query", {}).get("pages", {}).values()
            for page in listed:
                if page.get("imageinfo"):
                    infos.setdefault(page["title"], page["imageinfo"][0])
            # A one-title batch is also continued (iistart) through every older revision of its file, one request
            # each, which setdefault() would discard: stop once each file of the batch has its current revision.
            if not any(awaits_imageinfo(page) and page["title"] not in infos for page in listed):
                break
    return infos


def normalized(value):
    return "".join(c for c in unicodedata.normalize("NFKC", value).casefold() if c.isalnum())


def unique_collections(names):
    """Sorted collection names, keeping one spelling of names that differ only in case, spacing or punctuation
    ("Etude Collection" / "Etude collection"); the first in code-point order wins, whatever the page or set order."""
    chosen = {}
    for name in sorted(set(names)):
        chosen.setdefault(normalized(name) or name, name)
    return sorted(chosen.values())


def with_collection_aliases(candidates, songs):
    """The candidates, each showing the one spelling of each of its collections that every record shows, and given
    the other spellings as collection_aliases.

    The wikis spell a collection differently ("RAC Collection #1" on Fandom, "RAC collection -1" on BWIKI), so records
    of the same collection would otherwise disagree. Of all the spellings that the song pages of either wiki and the
    candidates use for names that differ only in case, spacing or punctuation, every record shows the first in
    code-point order, as unique_collections() picks within one record. The other spellings are the aliases, so a
    search for one of them still finds the record; the archive searches them, but does not show them. Aliases the
    candidates already carry count as spellings too, so applying this to its own result changes nothing. A name of
    COLLECTION_NAMES is a spelling of the collection it stands for, but never the one shown."""

    def folded(name):
        name = COLLECTION_NAMES.get(name, name)
        return normalized(name) or name

    spellings = defaultdict(set)
    for name in [
        *(name for song in songs for name in song["collections"]),
        *(
            name
            for candidate in candidates
            for name in candidate["collections"] + candidate.get("collection_aliases", [])
        ),
    ]:
        spellings[folded(name)] |= {name, COLLECTION_NAMES.get(name, name)}
    result = []
    for candidate in candidates:
        keys = list(dict.fromkeys(folded(name) for name in candidate["collections"]))
        shown = [min(spellings[key] - COLLECTION_NAMES.keys()) for key in keys]
        aliases = sorted({alias for key in keys for alias in spellings[key]} - set(shown))
        rest = {key: value for key, value in candidate.items() if key != "collection_aliases"}
        result.append({**rest, "collections": shown, **({"collection_aliases": aliases} if aliases else {})})
    return result


def with_composers(candidates, songs):
    """The candidates, each piece of song art given the composer of the songs it is mapped to.

    The join is on the exact song title: a candidate's song_titles are titles of song pages in the song index. The
    candidate's own wiki answers first, since its titles come from that wiki's pages; the other wiki's page of the same
    title answers only when none of the own wiki's pages names a composer (the wikis credit some songs differently).
    Several composers are joined with " / " in song-title order, and spellings that differ only in case, spacing or
    punctuation count once. A page's credit that holds several names apart only by a run of spaces (all the song index
    kept of a line break: "Jerry Barnes  Quiana") is split into those names, which HTML would otherwise run together
    into one. A composer taken from the other wiki also gets composer_source, that wiki's source id:
    otherwise the credit would read as the candidate's own wiki's. Collection covers get none: a cover is not one
    song's artwork.

    When neither wiki's page has a composer, the names come from Fandom's categories "Songs by <composer>": most of its
    song pages leave the credit to a Lua module, which only adds that category."""
    by_title, by_category = defaultdict(list), defaultdict(list)
    for song in songs:
        if song.get("composer"):
            by_title[song["title"]].append(song)
            continue
        # One category name is mojibake on Fandom itself; its control characters give it away.
        names = [
            name.removeprefix(COMPOSER_CATEGORY)
            for name in song.get("categories", [])
            if name.startswith(COMPOSER_CATEGORY) and name.isprintable()
        ]
        if names:
            by_category[song["title"]].append({**song, "composer": "  ".join(names)})
    result = []
    for candidate in candidates:
        rest = {key: value for key, value in candidate.items() if key not in ("composer", "composer_source")}
        credits, own = [], SOURCES[candidate["source"]]["id"]
        if candidate.get("kind") == "song_art":
            titles = candidate.get("song_titles", [])
            matched = [song for title in titles for song in by_title.get(title, ())] or [
                song for title in titles for song in by_category.get(title, ())
            ]
            credits = [song for song in matched if song["source_id"] == own] or matched
        composers = {}
        for song in credits:
            for name in re.split(r"\s{2,}| / ", song["composer"].strip()):
                composers.setdefault(normalized(name) or name, name)
        other = " / ".join(dict.fromkeys(song["source_id"] for song in credits if song["source_id"] != own))
        credit = {"composer": " / ".join(composers.values())} if composers else {}
        result.append({**rest, **credit, **({"composer_source": other} if other else {})})
    return result


def parameter(wikitext, name):
    match = re.search(r"\|\s*" + re.escape(name) + r"\s*=\s*([^|\n}]*)", wikitext, re.I)
    return re.sub(r"<!--.*?-->", "", match.group(1)).strip() if match else ""


def wikitext(page):
    revisions = page.get("revisions", [])
    return revisions[0].get("slots", {}).get("main", {}).get("*", "") if revisions else ""


def song_metadata(source, page):
    content = wikitext(page)
    collections = re.findall(r"\{\{Return\|([^|}\n]+)(?:\|([^}\n]+))?", content)
    row = {
        "title": page["title"],
        "page_url": page.get("fullurl", SOURCES[source]["page_base"] + quote(page["title"])),
        "source_id": SOURCES[source]["id"],
        "page_id": page["pageid"],
        "categories": [x["title"] for x in page.get("categories", [])],
        "image_files": [x["title"] for x in page.get("images", []) if RASTER.search(x["title"])],
    }
    # The Song template's Artist means composer, not illustrator.
    composer = parameter(content, "作曲家") if source == "bwiki" else parameter(content, "Artist")
    illustrator = parameter(content, "Illustrator") or parameter(content, "画师") or parameter(content, "曲绘作者")
    if composer:
        row["composer"] = composer
    if illustrator:
        row["illustrator"] = illustrator
    if source == "bwiki":
        row["collections"] = [parameter(content, "所属曲包")] if parameter(content, "所属曲包") else []
    else:
        row["collections"] = list(dict.fromkeys(display or target for target, display in collections))
    row["game"] = "DEEMO"
    return row


def discover_fandom():
    song_pages = pages("fandom", [x["title"] for x in category("fandom", "Category:Songs")])
    # DEEMO II's background music has no DEEMO II category; its pages name the game in the template's book.
    song_pages = [
        p
        for p in song_pages
        if not any("DEEMO II Songs" in c["title"] for c in p.get("categories", []))
        and "DEEMO II" not in parameter(wikitext(p), "book")
    ]
    songs = [song_metadata("fandom", page) for page in song_pages]
    candidates = {}
    # Merge in title order, so the lists and artist of an image shared by several pages do not depend on API order.
    # strict=True: songs is built from song_pages one row per page just above, so the lengths are always equal.
    for page, song in sorted(zip(song_pages, songs, strict=True), key=lambda pair: pair[1]["title"]):
        content = wikitext(page)
        primary = normalized(parameter(content, "img") or page["title"])
        for image in page.get("images", []):
            filename = image["title"].split(":", 1)[1]
            if not RASTER.search(filename) or UI.search(filename):
                continue
            stem = filename.rsplit(".", 1)[0]
            kind = "collection_cover" if "booksprite" in filename.lower() else "song_art"
            entry = candidates.setdefault(
                image["title"], {"kind": kind, "song_titles": [], "related_pages": [], "collections": []}
            )
            if kind == "collection_cover":
                continue  # not a song's artwork: its collection page names it below
            if song["title"] not in entry["song_titles"]:
                entry["song_titles"].append(song["title"])
            entry["related_pages"] = sorted(set(entry["related_pages"] + [song["page_url"]]))
            entry["collections"] = unique_collections(entry["collections"] + song["collections"])
            if normalized(stem) != primary:
                entry["variant_note"] = (
                    "Additional raster image referenced by the song page; may be alternate artwork or a composite."
                )
            if song.get("illustrator"):
                entry["artist"] = song["illustrator"]
    collection_names = [x["title"] for x in category("fandom", "Category:Books")]
    # Song Return templates also resolve older numbered collection aliases.
    for page in song_pages:
        collection_names.extend(re.findall(r"\{\{Return\|([^|}\n]+)", wikitext(page)))
    collection_pages = pages("fandom", sorted(set(collection_names)))
    covers = re.compile(
        r"booksprites?|^deemo reborn |"
        r"^(collection \d+|deemo1[ab]|ad-piano [23]?|nmst2|djmax|egoist|vocal|team grimoire)\.",
        re.I,
    )
    # A cover takes the song pages' spelling of its collection, if any, so that it adds no other to the records.
    spellings = {normalized(name): name for song in songs for name in song["collections"]}
    for page in collection_pages:
        if any("DEEMO II" in c["title"] for c in page.get("categories", [])):
            continue
        # The navbox puts every cover on every collection page; the page's own cover is the file its wikitext links.
        own = {normalized(name) for name in re.findall(r"\[\[(?:File|Image):([^|\]]+)", wikitext(page), re.I)}
        for image in page.get("images", []):
            filename = image["title"].split(":", 1)[1]
            if RASTER.search(filename) and not UI.search(filename) and covers.search(filename):
                entry = candidates.setdefault(
                    image["title"],
                    {"kind": "collection_cover", "song_titles": [], "related_pages": [], "collections": []},
                )
                if normalized(filename) in own:
                    collection = spellings.get(normalized(page["title"]), page["title"])
                    entry["related_pages"] = sorted({*entry["related_pages"], page["fullurl"]})
                    entry["collections"] = unique_collections([*entry["collections"], collection])
    infos = imageinfo("fandom", sorted(candidates))
    selected = []
    excluded = []
    for title, candidate in sorted(candidates.items()):
        info = infos.get(title)
        if not info or not info.get("mime", "").startswith("image/"):
            excluded.append({"title": title, "reason": "No downloadable image metadata"})
            continue
        if candidate["kind"] == "song_art" and min(info["width"], info["height"]) < 300:
            excluded.append(
                {
                    "title": title,
                    "reason": "Small UI/icon-sized image on song page",
                    "width": info["width"],
                    "height": info["height"],
                }
            )
            continue
        if candidate["kind"] == "collection_cover" and min(info["width"], info["height"]) < MIN_COVER_EDGE:
            excluded.append(
                {
                    "title": title,
                    "reason": "Icon-sized collection image",
                    "width": info["width"],
                    "height": info["height"],
                }
            )
            continue
        selected.append({"source": "fandom", "file_title": title, "info": info, **candidate})
    return selected, songs, {"song_pages": len(songs), "collection_pages": len(collection_pages), "excluded": excluded}


def discover_bwiki(fandom_songs):
    song_pages = pages("bwiki", [x["title"] for x in category("bwiki", "Category:歌曲")])
    songs = [song_metadata("bwiki", page) for page in song_pages]
    lookup = defaultdict(list)
    for song in songs + fandom_songs:
        lookup[normalized(song["title"])].append(song)
    # A cover's related page is a BWIKI page, so BWIKI's own spelling of a collection names it; a Fandom spelling only
    # fills in a collection that no BWIKI song page names. The record then shows the spelling every record shows
    # (with_collection_aliases()), but its related page keeps the BWIKI title.
    collection_lookup = {}
    for group in (songs, fandom_songs):
        for name in unique_collections(collection for song in group for collection in song["collections"]):
            collection_lookup.setdefault(normalized(name), name)
    inventory = allimages("bwiki")
    selected = []
    excluded_large = []
    for info in inventory:
        if not info.get("mime", "").startswith("image/") or not RASTER.search(info["name"]):
            continue
        # The same UI exclusion as the Fandom path, applied to the page-title form (spaces, not underscores).
        if UI.search(info["name"].replace("_", " ")):
            continue
        stem = info["name"].rsplit(".", 1)[0].replace("_", " ")
        related = lookup.get(normalized(stem), [])
        if related and min(info["width"], info["height"]) >= 300:
            selected.append(
                {
                    "source": "bwiki",
                    "file_title": info["title"],
                    "info": info,
                    "kind": "song_art",
                    "song_titles": sorted({s["title"] for s in related}),
                    "related_pages": sorted({s["page_url"] for s in related}),
                    "collections": unique_collections(c for s in related for c in s["collections"]),
                    "mapping_method": "Exact normalized song title / image filename match",
                }
            )
        elif (
            normalized(stem) in collection_lookup
            or re.search(r"collection|selection|^Book of |^Epilogue$|^Shattered Memories", stem, re.I)
        ) and min(info["width"], info["height"]) >= MIN_COVER_EDGE:
            collection = collection_lookup.get(normalized(stem), stem)
            # A spelling that cannot be a title ("RAC collection #4") links to the file's own stem, which always can.
            page = stem if ILLEGAL_TITLE.search(collection) else collection
            selected.append(
                {
                    "source": "bwiki",
                    "file_title": info["title"],
                    "info": info,
                    "kind": "collection_cover",
                    "song_titles": [],
                    "collections": [collection],
                    "related_pages": [SOURCES["bwiki"]["page_base"] + quote(page)],
                }
            )
        elif min(info["width"], info["height"]) >= 500:
            excluded_large.append(
                {
                    "title": info["title"],
                    "width": info["width"],
                    "height": info["height"],
                    "reason": "No exact song/collection title mapping; not automatically identified as song artwork",
                }
            )
    return (
        selected,
        songs,
        {"song_pages": len(songs), "allimages_count": len(inventory), "excluded_large_images": excluded_large},
    )


def asset_filename(title, digest, image_format):
    stem = title.split(":", 1)[-1].rsplit(".", 1)[0]
    stem = re.sub(r"[^\w.-]+", "_", unicodedata.normalize("NFKC", stem), flags=re.UNICODE).strip("._")[:90] or "image"
    extension = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp", "GIF": "gif"}[image_format]
    return f"{stem}--{digest[:12]}.{extension}"


def delivery_note(url, size_matches, sha1_matches):
    """The caveat shown with a download, or None when the bytes are the plain original upload."""
    if "format=png" in url:
        if size_matches and sha1_matches:
            return (
                "Retrieved through the public full-size CDN PNG fallback (format=png); SHA-1 and size match the wiki "
                "original upload. Downloaded bytes preserved unchanged."
            )
        return (
            "Retrieved through the public full-size CDN PNG fallback (format=png); may be CDN-reencoded, since the "
            "checksum/size differ from the wiki original upload. Downloaded bytes preserved unchanged."
        )
    if not size_matches or not sha1_matches:
        return (
            "Full-size public CDN file matches published dimensions but differs from the wiki original upload "
            "checksum/size; downloaded bytes preserved unchanged."
        )
    return None


def candidate_id(candidate):
    return "wikis:" + candidate["source"] + ":" + hashlib.sha256(candidate["file_title"].encode()).hexdigest()[:16]


def placed(record, fields):
    """record with fields applied, each a key of AFTER_PROVENANCE with its value, or None to drop the key.

    A key the record already holds keeps its place, so a record whose fields did not change keeps its key order. A new
    key goes where download() writes it: after the nearest key before it in AFTER_PROVENANCE that the record holds."""
    result = {key: fields.get(key, value) for key, value in record.items()}
    for index, key in enumerate(AFTER_PROVENANCE):
        if key in result or fields.get(key) is None:
            continue
        items = list(result.items())
        anchor = next((name for name in reversed(AFTER_PROVENANCE[:index]) if name in result), None)
        position = len(items) if anchor is None else list(result).index(anchor) + 1
        result = dict(items[:position] + [(key, fields[key])] + items[position:])
    return {key: value for key, value in result.items() if value is not None}


def download_urls(candidate):
    """The URLs download() tries for the candidate's file, in order; get_image() checks each before requesting it."""
    info = candidate["info"]
    if candidate["source"] != "fandom":
        return [info["url"]]
    # Public Fandom CDN supports format=original, disabling implicit WebP negotiation.
    separator = "&" if "?" in info["url"] else "?"
    urls = [info["url"].split("/revision/", 1)[0] + "?format=original", info["url"] + separator + "format=original"]
    if candidate.get("try_canonical_first"):
        urls.reverse()
    png_url = info["url"] + separator + "format=png"
    return [png_url, *urls] if candidate.get("try_png_first") else [*urls, png_url]


def download(candidate, existing):
    source = candidate["source"]
    info = candidate["info"]
    asset_id = candidate_id(candidate)
    if asset_id in existing:
        previous = existing[asset_id]
        path = ROOT / previous["path"]
        if (
            path.is_file()
            and hashlib.sha256(path.read_bytes()).hexdigest() == previous["sha256"]
            and previous.get("wiki_sha1") == info.get("sha1")
        ):
            download_sha1 = hashlib.sha1(path.read_bytes()).hexdigest()
            current = {
                key: value
                for key, value in previous.items()
                if key not in UPSTREAM_FIELDS + SONG_INDEX_FIELDS + ("delivery_note",)
            }
            # The mapping fields and the wiki's file metadata come from the snapshot, like the song-index fields: a
            # corrected or removed credit or note reaches the record without the file changing.
            current = placed(
                current,
                {
                    **{field: candidate.get(field) for field in CANDIDATE_FIELDS},
                    "wiki_extmetadata": info.get("extmetadata") or None,
                },
            )
            record = {
                **current,
                "kind": candidate["kind"],
                "song_titles": candidate["song_titles"],
                "collections": candidate["collections"],
                "related_pages": candidate["related_pages"],
                "download_sha1": download_sha1,
                "wiki_original_size_matches": path.stat().st_size == info["size"],
                "wiki_original_sha1_matches": download_sha1 == info.get("sha1"),
            }
            record.update({field: candidate[field] for field in SONG_INDEX_FIELDS if candidate.get(field)})
            note = delivery_note(
                previous.get("download_url", ""),
                record["wiki_original_size_matches"],
                record["wiki_original_sha1_matches"],
            )
            if note:
                record["delivery_note"] = note
            return record
    attempted_failures = []
    # A RefusedDownload is not a network error: it fails the candidate at once, with no other URL tried. Nor is another
    # URL tried after rate limiting: every URL of a candidate is on one host, the one that limits the rate.
    for url in download_urls(candidate):
        try:
            response, payload = get_image(source, url, {"Referer": quote(SOURCES[source]["url"], safe=":/")})
            break
        except requests.RequestException as error:
            attempted_failures.append({"url": url, "error": str(error)})
            if http_status(error) in RATE_LIMITED:
                raise RuntimeError(json.dumps(attempted_failures)) from None
    else:
        raise RuntimeError(json.dumps(attempted_failures))
    with Image.open(BytesIO(payload)) as image:
        image_format = image.format
        width, height = image.size
        image.verify()
    if image_format not in {"JPEG", "PNG", "WEBP", "GIF"}:
        raise ValueError(f"Unsupported actual image format: {image_format}")
    if (width, height) != (info["width"], info["height"]):
        raise ValueError(f"Unexpected dimensions: {(width, height)} != {(info['width'], info['height'])}")
    digest = hashlib.sha256(payload).hexdigest()
    relative = Path("assets/public/wikis") / source / asset_filename(candidate["file_title"], digest, image_format)
    target = ROOT / relative
    # The name ends in the SHA-256, so the file may hold these bytes already: upstream reverted to an earlier upload
    # whose superseded record keeps that file. Leave it alone rather than rewrite another record's file.
    if not (target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() == digest):
        write_atomic(target, payload)
    record = {
        "id": asset_id,
        "source_id": SOURCES[source]["id"],
        "title": candidate["file_title"].split(":", 1)[-1].rsplit(".", 1)[0],
        "kind": candidate["kind"],
        "page_url": info["descriptionurl"],
        "download_url": url,
        "resolved_download_url": response.url,
        "wiki_original_url": info["url"],
        "path": relative.as_posix(),
        "width": width,
        "height": height,
        "format": image_format,
        "bytes": len(payload),
        "sha256": digest,
        "fetched_at": now(),
        "game": "DEEMO",
        "content_type": response.headers.get("Content-Type"),
        "wiki_mime": info.get("mime"),
        "wiki_sha1": info.get("sha1"),
        "wiki_timestamp": info.get("timestamp"),
        "download_sha1": hashlib.sha1(payload).hexdigest(),
        "wiki_original_size_matches": len(payload) == info["size"],
        "wiki_original_sha1_matches": hashlib.sha1(payload).hexdigest() == info.get("sha1"),
        "song_titles": candidate["song_titles"],
        "collections": candidate["collections"],
        "related_pages": candidate["related_pages"],
        "provenance": "Public community wiki upload; original creator/upload lineage not independently established.",
    }
    for field in CANDIDATE_FIELDS:
        if field in candidate:
            record[field] = candidate[field]
    if width == 2 * height or height == 2 * width:
        record["layout_note"] = (
            "2:1 aspect ratio; may contain a texture atlas or combined artwork. Download preserved without cropping."
        )
    if info.get("extmetadata"):
        record["wiki_extmetadata"] = info["extmetadata"]
    if attempted_failures:
        record["download_attempt_failures"] = attempted_failures
    # Placed as a verified re-run places them, so a later --resume keeps the key order.
    record.update({field: candidate[field] for field in SONG_INDEX_FIELDS if candidate.get(field)})
    note = delivery_note(url, record["wiki_original_size_matches"], record["wiki_original_sha1_matches"])
    if note:
        record["delivery_note"] = note
    return record


def failure_key(failure):
    return tuple(str(failure.get(field) or "") for field in ("source_id", "title", "url", "stage", "error"))


def failure_candidate_id(failure):
    """The id of the candidate a download failure is about, or None for any other failure (the reference index)."""
    source = next((key for key, value in SOURCES.items() if value["id"] == failure.get("source_id")), None)
    title = failure.get("title")
    return candidate_id({"source": source, "file_title": title}) if source and isinstance(title, str) else None


def merge_assets(existing, candidate_ids, results, failed_ids):
    """The manifest's records: this run's results merged over the previous records, so none is silently dropped.

    existing maps ids to the previous records, candidate_ids are the ids in the discovery snapshot, results maps ids to
    records verified or downloaded in this run, and failed_ids are candidates whose download failed. A previous record
    whose candidate left the snapshot stays as upstream_status "removed"; one whose re-download failed stays as
    "fetch_failed". When a re-uploaded file was downloaded, the new bytes keep the canonical id (deep links stay stable)
    and the previous version keeps its file and record under "<id>:<sha256[:12]>" as "superseded". When upstream reverts
    to an earlier version, the canonical record holds that version's file again, so its superseded record (the same
    path and bytes) is not kept as well. Files are never deleted. Candidates without an outcome yet keep their previous
    record unchanged.
    """
    merged = {}
    for asset_id, previous in existing.items():
        record = results.get(asset_id)
        if record is not None:
            if record["sha256"] != previous["sha256"]:
                previous_id = f"{asset_id}:{previous['sha256'][:12]}"
                merged[previous_id] = {
                    **previous,
                    "id": previous_id,
                    "upstream_status": "superseded",
                    "superseded_by": asset_id,
                }
        elif asset_id in failed_ids:
            merged[asset_id] = {**previous, "upstream_status": "fetch_failed"}
        elif asset_id in candidate_ids or previous.get("upstream_status") == "superseded":
            merged[asset_id] = previous
        else:
            merged[asset_id] = {**previous, "upstream_status": "removed"}
    merged.update(results)

    def restored(record):
        canonical = merged.get(record.get("superseded_by"))
        return (
            record.get("upstream_status") == "superseded"
            and canonical is not None
            and (canonical["sha256"], canonical["path"]) == (record["sha256"], record["path"])
        )

    return [merged[asset_id] for asset_id in sorted(merged) if not restored(merged[asset_id])]


def download_all(candidates, existing, manifest, workers, previous_failures=()):
    """Download or verify every candidate; returns (candidate ids, results by id, ids whose download failed).

    The manifest is saved after every 25 results. On Ctrl-C, or any other exception that stops the run, the queued
    downloads are cancelled, the running ones finish writing their files, and the manifest is saved with every
    download that finished before the exception propagates, so no downloaded file is left without its record. Each
    save also keeps the previous_failures (the previous manifest's) of the candidates without an outcome yet."""
    candidate_ids = {candidate_id(item) for item in candidates}
    results, failed_ids, jobs = {}, set(), {}

    def checkpoint():
        # A checkpoint holds every previous record too, so an interrupted run never shrinks the manifest, and the
        # previous failures of the candidates it has not reached: a fetch_failed record keeps the entry explaining it,
        # and the next run its retry hints. A finished run has reached every candidate, so it lists its own only.
        manifest["assets"] = merge_assets(existing, candidate_ids, results, failed_ids)
        manifest["failures"].sort(key=failure_key)  # completion order varies between runs
        pending = candidate_ids - results.keys() - failed_ids
        waiting = [failure for failure in previous_failures if failure_candidate_id(failure) in pending]
        write_json(
            "data/sources/wikis.json",
            {**manifest, "failures": sorted(manifest["failures"] + waiting, key=failure_key)},
        )

    def collect(future):
        item = jobs[future]
        try:
            record = future.result()
            results[record["id"]] = record
        except Exception as error:
            failed_ids.add(candidate_id(item))
            manifest["failures"].append(
                {
                    "source_id": SOURCES[item["source"]]["id"],
                    "url": item["info"]["url"],
                    "title": item["file_title"],
                    "error": str(error),
                }
            )

    def harvest():
        """Add the record of every finished download that is not collected yet; True when there was one."""
        found = False
        for future in jobs:
            if future.done() and not future.cancelled() and future.exception() is None:
                record = future.result()
                found = found or results.get(record["id"]) is not record
                results[record["id"]] = record
        return found

    with ThreadPoolExecutor(max_workers=workers) as executor:
        try:
            for item in candidates:
                jobs[executor.submit(download, item, existing)] = item
            for index, future in enumerate(as_completed(jobs), 1):
                collect(future)
                if index % 25 == 0 or index == len(candidates):
                    print(
                        f"Downloaded/verified {index}/{len(candidates)}; failures={len(manifest['failures'])}",
                        flush=True,
                    )
                    checkpoint()
        except BaseException:
            # Without this, leaving the with block would wait for every queued download (each with its retries),
            # and the downloads finished since the last checkpoint would lose their records.
            executor.shutdown(wait=False, cancel_futures=True)
            harvest()
            checkpoint()
            executor.shutdown(wait=True)  # the running downloads finish writing their files
            if harvest():
                checkpoint()
            raise
    return candidate_ids, results, failed_ids


def resumed_sources(sources, snapshot):
    """The previous manifest's sources, each with the discovery statistics of the snapshot being resumed when the
    snapshot recorded them; for an older snapshot without statistics the previous ones are kept."""
    stats = snapshot.get("stats", {})
    keys = {SOURCES[key]["id"]: key for key in stats if key in SOURCES}
    return [
        {**source, "discovery": {**stats[keys[source["id"]]], "snapshot_fetched_at": snapshot.get("fetched_at")}}
        if source["id"] in keys
        else source
        for source in sources
    ]


def write_atomic(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Write next to the target, then rename over it: an interrupted run never leaves a truncated file behind. The name
    # is unique per thread, since the download workers write images concurrently.
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(temporary, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def write_json(relative, data):
    write_atomic(ROOT / relative, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def fetch_song_keys():
    url = "https://raw.githubusercontent.com/syuchan1005/DeemoSongs/master/DeemoSongs.json"
    response = get(url)
    data = response.json()
    write_json(
        "data/sources/song-mapping.json",
        {
            "schema_version": 1,
            "fetched_at": now(),
            "source_url": "https://github.com/syuchan1005/DeemoSongs",
            "download_url": url,
            "sha256": hashlib.sha256(response.content).hexdigest(),
            "data": data,
            "notes": "Public legacy game-key/song-title mapping; upstream data may predate later DEEMO releases. No art included.",
            "license": "MIT",
            "license_path": "licenses/DeemoSongs-MIT.txt",
        },
    )


def fetch_illustrator_index(manifest):
    """Refresh the saved illustrator directory and its source entry in the manifest.

    A failed fetch, or a page without the directory (a challenge or maintenance page), is recorded in the failures and
    keeps the entry the manifest already holds, so a transient block never replaces a good index or drops its path."""
    previous = next((s for s in manifest["sources"] if s["id"] == ILLUSTRATOR_SOURCE_ID), None)
    source = {
        "id": ILLUSTRATOR_SOURCE_ID,
        "name": "Japanese DEEMO Wiki illustrator directory",
        "url": "https://wikiwiki.jp/deemo/アーティスト別リスト2",
        "status": "unavailable",
        "notes": "Reference directory for illustrator provenance; availability is checked without authentication or challenge bypass.",
    }
    try:
        response = get(source["url"])
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(response.text, "html.parser")
        main = soup.select_one("#body") or soup.select_one("main") or soup
        rows = []
        for element in main.find_all(["h2", "h3", "h4", "tr"]):
            rows.append(
                {
                    "type": element.name,
                    "text": element.get_text(" ", strip=True),
                    "links": [
                        {"text": link.get_text(" ", strip=True), "url": link.get("href")}
                        for link in element.find_all("a", href=True)
                    ],
                }
            )
        if not rows:
            raise ValueError("The page holds no headings or table rows of the illustrator directory")
        write_json(
            "data/sources/wiki-illustrator-index.json",
            {"schema_version": 1, "fetched_at": now(), "source_url": source["url"], "rows": rows},
        )
        source.update(status="complete", index_path="data/sources/wiki-illustrator-index.json")
    except Exception as error:
        manifest["failures"].append(
            {"source_id": source["id"], "url": source["url"], "error": str(error), "stage": "reference_index"}
        )
        source = previous or source
    manifest["sources"] = [s for s in manifest["sources"] if s["id"] != source["id"]] + [source]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--metadata-only", action="store_true", help="Discover sources and metadata without downloading image bytes"
    )
    parser.add_argument(
        "--resume", action="store_true", help="Reuse the saved discovery snapshot and verify/retry its image downloads"
    )
    parser.add_argument("--workers", type=int, default=4, choices=range(1, 5))
    args = parser.parse_args()
    manifest_path = ROOT / "data/sources/wikis.json"
    previous = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
    existing = {asset["id"]: asset for asset in previous.get("assets", [])}
    manifest = {"schema_version": 1, "fetched_at": now(), "sources": [], "assets": [], "failures": []}
    if args.resume:
        snapshot = json.loads((ROOT / "data/sources/wiki-discovery.json").read_text(encoding="utf-8"))
        candidates = snapshot["candidates"]
        for candidate in candidates:
            if "booksprite" in candidate["file_title"].lower():
                candidate["kind"] = "collection_cover"
        manifest["sources"] = resumed_sources(previous["sources"], snapshot)
        print(f"Resuming saved discovery: {len(candidates)} candidates", flush=True)
    else:
        print("Discovering Fandom original-DEEMO song pages...", flush=True)
        fandom, fandom_songs, fandom_stats = discover_fandom()
        print(f"Fandom: {len(fandom_songs)} song pages, {len(fandom)} image candidates", flush=True)
        print("Discovering BWIKI song pages and original allimages inventory...", flush=True)
        bwiki, bwiki_songs, bwiki_stats = discover_bwiki(fandom_songs)
        print(f"BWIKI: {len(bwiki_songs)} song pages, {len(bwiki)} image candidates", flush=True)
        stats, discovered_at = {"fandom": fandom_stats, "bwiki": bwiki_stats}, now()
        for source in ("fandom", "bwiki"):
            manifest["sources"].append(
                {
                    **SOURCES[source],
                    "status": "discovered",
                    "discovery": {**stats[source], "snapshot_fetched_at": discovered_at},
                    "notes": "Only original DEEMO and its ports. DEEMO II categories, audio, charts, screenshots and unrelated UI are excluded.",
                }
            )
        # The reference index keeps its entry until fetch_illustrator_index() refreshes it, checkpoints included.
        manifest["sources"] += [s for s in previous.get("sources", []) if s["id"] == ILLUSTRATOR_SOURCE_ID]
        songs = fandom_songs + bwiki_songs
        write_json("data/sources/wiki-song-index.json", {"schema_version": 1, "fetched_at": now(), "songs": songs})
        candidates = with_composers(with_collection_aliases(fandom + bwiki, songs), songs)
        # The statistics travel with the snapshot, so a later --resume can describe the enumeration it resumes.
        write_json(
            "data/sources/wiki-discovery.json",
            {"schema_version": 1, "fetched_at": discovered_at, "stats": stats, "candidates": candidates},
        )
    if args.metadata_only:
        if not manifest_path.exists():
            write_json("data/sources/wikis.json", manifest)
        return
    if not args.resume:
        # The legacy song-key mapping is unrelated to the wiki candidates, so only a full run refreshes it.
        fetch_song_keys()
    previous_failures = {failure.get("title"): failure for failure in previous.get("failures", [])}
    for candidate in candidates:
        if candidate["file_title"] in previous_failures:
            candidate["try_canonical_first"] = True
            if str(previous_failures[candidate["file_title"]].get("error", "")).startswith("[{"):
                candidate["try_png_first"] = True
    candidate_ids, results, failed_ids = download_all(
        candidates, existing, manifest, args.workers, previous.get("failures", [])
    )
    manifest["assets"] = merge_assets(existing, candidate_ids, results, failed_ids)
    wiki_ids = {source["id"] for source in SOURCES.values()}
    for source in manifest["sources"]:
        if source["id"] not in wiki_ids:
            continue  # the reference index has no assets; its entry keeps the status of its last refresh
        source["asset_count"] = sum(asset["source_id"] == source["id"] for asset in manifest["assets"])
        source["failure_count"] = sum(failure["source_id"] == source["id"] for failure in manifest["failures"])
        source["status"] = "partial" if source["failure_count"] else "complete"
    if not args.resume:
        # Like the song keys, the reference index is unrelated to the saved snapshot, so only a full run refreshes it.
        fetch_illustrator_index(manifest)
    manifest["fetched_at"] = now()
    manifest["assets"].sort(key=lambda row: row["id"])
    manifest["failures"].sort(key=failure_key)
    write_json("data/sources/wikis.json", manifest)
    print(
        json.dumps(
            {
                "assets": len(manifest["assets"]),
                "failures": len(manifest["failures"]),
                "bytes": sum(x["bytes"] for x in manifest["assets"]),
                "kinds": dict(Counter(x["kind"] for x in manifest["assets"])),
            }
        ),
        flush=True,
    )


if __name__ == "__main__":
    main()
