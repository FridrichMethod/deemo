#!/usr/bin/env python3
"""Fetch public DEEMO archival artwork without audio or image conversion.

Run from any directory: python -I scripts/fetch_archives.py
Dependencies: requests, beautifulsoup4, Pillow.
Publicly accessible does not imply redistribution permission.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import io
import ipaddress
import json
import os
import re
import sys
import threading
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlparse, urlsplit

import requests
from bs4 import BeautifulSoup
from PIL import Image
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = "data/sources/archives.json"
STAMP = datetime.now(timezone.utc).isoformat()
LOCAL = threading.local()
MANIFEST = {"schema_version": 1, "fetched_at": STAMP, "sources": [], "assets": [], "failures": []}
LOCK = threading.Lock()
CAA_MBID = "fb7dec3c-01cd-4659-a398-e4494b824db4"
MAX_REDIRECTS = 5
# Hosts each fetch may reach; an entry also admits its subdomains. Checked on the hostname of every
# request and redirect hop, never by substring.
CAA_HOSTS = ("coverartarchive.org", "archive.org")
TUMBLR_HOSTS = ("tumblr.com",)
TUMBLR_MEDIA_HOSTS = ("media.tumblr.com",)
OFFICIAL_HOSTS = ("deemo.com",)
PROMO_HOSTS = ("rayark.promo",)
ARCHIVE_ORG_HOSTS = ("archive.org",)
# The reviewed redirects a reachability check follows from a catalogued page to another host than its own and its
# "www." sibling (see redirect_hosts()): (page host pattern, target host, evidence). The pattern is one host, or
# "*.example.com" for every subdomain of example.com. The evidence is the ids of the committed rows of
# data/sources/archives.json whose page (url), on a host the pattern matches, was redirected to the target host: a row
# from a run without the entry records the redirect it did not follow (access_status redirected_off_site, the target in
# redirect_location), and one from a run with it ends there (resolved_url). An entry is added only for a redirect seen
# there. No committed row was redirected to another host, so none is listed. A target that is an IP address is never
# followed (see followed()).
CROSS_HOST_REDIRECTS = ()


def reset():
    MANIFEST.update(fetched_at=STAMP, sources=[], assets=[], failures=[])


class CappedRetry(Retry):
    """Waits at most 30 s for a Retry-After. urllib3 alone waits up to 6 hours; its retry_after_max needs 2.6.3."""

    def get_retry_after(self, response):
        seconds = super().get_retry_after(response)
        return None if seconds is None else min(seconds, 30)


def session():
    if not hasattr(LOCAL, "session"):
        s = requests.Session()
        s.headers["User-Agent"] = "DEEMO-public-art-archive/1.0 (personal collection; public images only)"
        # raise_on_status=False: after the retries, hand back the last 429/5xx response instead of
        # raising RetryError, so callers can record the real status code.
        s.mount(
            "https://",
            HTTPAdapter(
                max_retries=CappedRetry(
                    total=2, backoff_factor=0.7, status_forcelist=[429, 500, 502, 503, 504], raise_on_status=False
                )
            ),
        )
        LOCAL.session = s
    return LOCAL.session


def https(url):
    """Upgrade an http:// scheme to https:// (only the scheme, never text later in the URL)."""
    return "https://" + url[len("http://") :] if url.startswith("http://") else url


def host_allowed(url, hosts):
    """True for an https URL whose hostname is one of hosts or a subdomain of one.

    The hostname checked is the one requests connects to: it is read from the URL as requests
    prepares it. A URL whose raw form names another host (urllib3 reads a backslash as the start of
    the path, so "https://a.example\\@b.example/" goes to a.example) or carries user info is refused.
    """
    if not isinstance(url, str):
        return False
    try:
        raw = urlsplit(url)
        sent = urlsplit(requests.Request("GET", url).prepare().url)
        ports = {raw.port, sent.port}
    except (ValueError, requests.RequestException):
        return False
    host = (sent.hostname or "").rstrip(".")
    return (
        sent.scheme == "https"
        and raw.hostname == sent.hostname
        and ports <= {None, 443}
        and "@" not in raw.netloc + sent.netloc
        and any(host == allowed or host.endswith("." + allowed) for allowed in hosts)
    )


def not_utf8(header):
    """The refusal of a redirect whose Location header (as http.client decodes it, latin-1) is not UTF-8: InvalidURL,
    both a ValueError and a RequestException, so it fails a download, a page read or a reachability check like any
    other failed request, and nothing more is requested."""
    return requests.exceptions.InvalidURL(f"Refusing a redirect whose Location is not UTF-8: {header!r}")


def close_redirect(r, *args, **kwargs):
    """The response hook of send(): closes a redirect response as soon as requests has its status line and headers.
    Session.send reads the rest of a redirect's body before it returns, streamed or not, even for a redirect it does
    not follow (to release the connection, while it prepares the request Response.next would send); once the response
    is closed, nothing more of it is read."""
    if r.is_redirect:
        r.close()


def send(url, **options):
    """session().get(url, **options), following no redirect; a redirect response is closed before its body is read (see
    close_redirect()). requests still reads its Location (Session.send prepares the request Response.next would send)
    and raises UnicodeDecodeError, which is no RequestException, for a Location that is not UTF-8 before it returns the
    response: that is raised as not_utf8()."""
    try:
        return session().get(url, allow_redirects=False, hooks={"response": close_redirect}, **options)
    except UnicodeDecodeError as error:
        raise not_utf8(bytes(error.object).decode("latin-1")) from None


def redirect_target(r):
    """The absolute URL the redirect response r sends to, read from its Location as requests reads it: http.client
    decodes header bytes as latin-1, so the header is encoded back and decoded as UTF-8 (a raw UTF-8 path stays itself
    instead of turning into mojibake), parsed with urlparse (which drops tabs, CR and LF anywhere and C0 controls or
    spaces at the start), requoted, and resolved against r's URL. A Location that is not UTF-8 raises not_utf8(); a
    real requests session refuses it already in send(), so this only guards a response that did not come through it."""
    header = r.headers["location"]
    try:
        location = header.encode("latin-1").decode("utf-8")
    except UnicodeError:
        raise not_utf8(header) from None
    return urljoin(r.url, requests.utils.requote_uri(urlparse(location).geturl()))


def get(url, hosts):
    """GET url over https, following redirects (see redirect_target()) only while every hop stays within hosts."""
    url = https(url)
    for _ in range(MAX_REDIRECTS + 1):
        if not host_allowed(url, hosts):
            raise ValueError(f"Refusing URL outside the expected hosts ({', '.join(hosts)}): {url}")
        r = send(url, timeout=(15, 60))
        if not r.is_redirect:
            r.raise_for_status()
            return r
        url = redirect_target(r)
    raise ValueError(f"Too many redirects: {url}")


def source(sid, name, url, status, notes, **extra):
    row = {"id": "archives:" + sid, "name": name, "url": url, "status": status, "notes": notes, **extra}
    MANIFEST["sources"].append(row)
    return row


def failure(sid, url, exc, **extra):
    with LOCK:
        MANIFEST["failures"].append(
            {"source_id": "archives:" + sid, "url": url, "error": str(exc), "checked_at": STAMP, **extra}
        )


def download(sid, key, title, page, url, kind, hosts, **extra):
    try:
        r = get(url, hosts)
        blob = r.content
        if blob.startswith(b"%PDF-"):
            fmt, width, height, ext = "PDF", None, None, ".pdf"
        else:
            with Image.open(io.BytesIO(blob)) as im:
                width, height, fmt = im.width, im.height, im.format
                im.verify()
            # Before anything decodes it: Pillow hands an EPS to Ghostscript.
            ext = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "GIF": ".gif"}.get(fmt)
            if not ext:
                raise ValueError(f"Unsupported original format: {fmt}")
            # verify() reads little beyond the header of a JPEG or GIF; decoding the whole image rejects a truncated one.
            with Image.open(io.BytesIO(blob)) as im:
                im.load()
        digest = hashlib.sha256(blob).hexdigest()
        filename = re.sub(r"[^a-zA-Z0-9_-]", "-", str(key)).strip("-") + ext
        base = Path("assets/public/archives") / sid / filename
        beside = base.with_name(base.stem + "-" + digest[:12] + ext)
        if (ROOT / base).exists():
            # Preserve the previous remote version if the source changes.
            path = base if holds(ROOT / base, digest) else beside
        else:
            # The base file is missing. An earlier run may have stored these bytes beside it; keep
            # using that copy, because a second copy at the base path would leave it unreferenced.
            path = beside if holds(ROOT / beside, digest) else base
        target = ROOT / path
        keep_file(target, blob, digest)
        row = {
            "id": f"archives:{sid}:{key}",
            "source_id": "archives:" + sid,
            "title": title,
            "kind": kind,
            "page_url": page,
            "download_url": url,
            "resolved_url": r.url,
            "path": path.as_posix(),
            "width": width,
            "height": height,
            "format": fmt,
            "bytes": len(blob),
            "sha256": digest,
            "fetched_at": STAMP,
            "game": "DEEMO",
            **extra,
        }
        with LOCK:
            MANIFEST["assets"].append(row)
        return row
    except Exception as exc:
        failure(sid, url, exc, asset_id=f"archives:{sid}:{key}")
        return None


def pool(fn, items, workers=5):
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        return list(executor.map(fn, items))


def cover_art_archive():
    sid = "cover-art-archive"
    page = f"https://musicbrainz.org/release/{CAA_MBID}/cover-art"
    record = source(
        sid,
        "DEEMO Song Collection — Cover Art Archive",
        page,
        "fetched",
        "Community scans of official soundtrack packaging. Original API image files, not thumbnails; booklet spreads are references, not independent song masters.",
    )
    api = f"https://coverartarchive.org/release/{CAA_MBID}"
    try:
        data = get(api, CAA_HOSTS).json()
    except Exception as exc:
        failure(sid, api, exc)
        return
    record["images_listed"] = len(data["images"])
    pool(
        lambda img: download(
            sid,
            img["id"],
            "DEEMO Song Collection — " + ", ".join(img["types"] or ["scan"]),
            page,
            https(img["image"]),
            "reference",
            hosts=CAA_HOSTS,
            provenance="community_scan",
            scan_types=img["types"],
            api_approved=img["approved"],
        ),
        data["images"],
        3,
    )


def tumblr_api(blog, tag, start=0):
    url = f"https://{blog}.tumblr.com/api/read/json?tagged={quote(tag)}&num=50&start={start}"
    text = get(url, TUMBLR_HOSTS).text
    if not text.startswith("var tumblr_api_read = "):
        raise ValueError(f"Tumblr public API unavailable at {url}")
    return json.loads(text.split(" = ", 1)[1].strip().rstrip(";"))


def tumblr_tag(blog, tag):
    start, posts = 0, []
    while True:
        data = tumblr_api(blog, tag, start)
        posts.extend(data["posts"])
        start += len(data["posts"])
        if not data["posts"] or start >= int(data["posts-total"]):
            return posts


def post_covers(html, post):
    """Cover URLs of one repost: `_cover.` images on Tumblr media hosts, then the API photo URLs.

    Duplicates are dropped but empty API entries are kept, so the 1-based position (part of the
    asset id) of every cover stays as before; callers skip the empty entries.
    """
    soup = BeautifulSoup(html, "html.parser")
    covers = [
        img["src"]
        for img in soup.find_all("img", src=True)
        if host_allowed(https(img["src"]), TUMBLR_MEDIA_HOSTS) and "_cover." in urlsplit(img["src"]).path
    ]
    # Some posts are standalone photos, already exposing largest API images.
    photos = post.get("photos", []) or ([post] if post.get("photo-url-1280") else [])
    covers += [p.get("photo-url-1280") or p.get("photo-url-500") for p in photos]
    return list(dict.fromkeys(covers))


def tumblr_mirror():
    sid, blog = "rayarkmusic-tumblr", "rayarkmusic"
    page = f"https://{blog}.tumblr.com/deemo"
    record = source(
        sid,
        "Tunes of Rayark — DEEMO",
        page,
        "fetched",
        "Unofficial repost blog. Only image covers of DEEMO posts are fetched; no audio. FAQ describes cleaned artwork edits; these are not author masters.",
        faq_url=f"https://{blog}.tumblr.com/faq",
        provenance="community_repost",
    )
    try:
        doc = BeautifulSoup(get(page, TUMBLR_HOSTS).text, "html.parser")
    except Exception as exc:
        failure(sid, page, exc)
        return
    tags = [
        unquote(a["href"].split("/tagged/", 1)[1])
        for a in doc.find_all("a", href=True)
        if "/tagged/" in a["href"] and "Miscellaneous" not in a["href"]
    ]
    # Tumblr's login page also answers 200; read as an empty blog, it would mark every archived repost "removed".
    if not tags:
        failure(sid, page, "No /tagged/ links on the page")
        return

    def collect(tag):
        try:
            posts = tumblr_tag(blog, tag)
            return tag, posts
        except Exception as exc:
            failure(sid, f"https://{blog}.tumblr.com/tagged/{quote(tag)}", exc)
            return tag, []

    groups = pool(collect, tags, 4)
    record["tag_counts"] = {tag: len(posts) for tag, posts in groups}
    posts = {p["id"]: p for _, group in groups for p in group}
    record["posts_listed"] = len(posts)

    def fetch_post(post):
        post_url = post["url-with-slug"]
        try:
            covers = post_covers(get(post_url, TUMBLR_HOSTS).text, post)
            title = post.get("id3-title") or post.get("slug", post["id"])
            if not any(covers):
                failure(sid, post_url, "No public image cover found in post HTML/API")
            for n, url in enumerate(covers, 1):
                if url:
                    download(
                        sid,
                        f"{post['id']}-{n}",
                        title,
                        post_url,
                        url,
                        "song_art",
                        hosts=TUMBLR_MEDIA_HOSTS,
                        provenance="community_repost",
                        tags=post.get("tags", []),
                        quality_notes="May include typography, cleaned background, or reduced Tumblr audio-cover resolution.",
                    )
        except Exception as exc:
            failure(sid, post_url, exc)

    pool(fetch_post, posts.values(), 5)


CLEANED_NOTE = "Fan edits linked by the Tunes of Rayark FAQ."


def cleaned_note(posts_listed, downloaded):
    """Describe the Kitsunefreak result without claiming images that were not retained."""
    if downloaded:
        return (
            CLEANED_NOTE
            + " Public largest-size Tumblr images retained unchanged; source image was edited by uploader, not a production master."
        )
    if not posts_listed:
        return CLEANED_NOTE + " The public Tumblr API returned no DEEMO-tagged posts, so no images were retained."
    return CLEANED_NOTE + " No images were retained in this run; see failures."


def tumblr_cleaned():
    sid, blog = "kitsunefreak-cleaned", "kitsunefreak"
    page = f"https://{blog}.tumblr.com/tagged/my%20edit"
    record = source(
        sid, "Kitsunefreak cleaned DEEMO artwork", page, "fetched", CLEANED_NOTE, provenance="community_edit"
    )
    try:
        posts = tumblr_tag(blog, "my edit")
    except Exception as exc:
        failure(sid, page, exc)
        return
    posts = [
        p
        for p in posts
        if "deemo" in json.dumps(p.get("tags", [])).lower() or "deemo" in p.get("photo-caption", "").lower()
    ]
    record["posts_listed"] = len(posts)
    downloaded = 0
    for post in posts:
        photos = post.get("photos", []) or ([post] if post.get("photo-url-1280") else [])
        title = BeautifulSoup(post.get("photo-caption", ""), "html.parser").get_text(" ", strip=True)[:160] or post.get(
            "slug", post["id"]
        )
        for n, photo in enumerate(photos, 1):
            url = photo.get("photo-url-1280") or photo.get("photo-url-500")
            if url:
                downloaded += (
                    download(
                        sid,
                        f"{post['id']}-{n}",
                        title,
                        post["url"],
                        url,
                        "illustration",
                        hosts=TUMBLR_MEDIA_HOSTS,
                        provenance="community_edit",
                        tags=post.get("tags", []),
                    )
                    is not None
                )
    record["notes"] = cleaned_note(len(posts), downloaded)


def unique_official_images(sid, urls):
    """The image URLs whose file stem, the key of their asset id, no other URL shares, sorted by stem.

    Two URLs with one stem (a desktop and a mobile copy) would be one asset id: neither is downloaded, and each is
    recorded as a failure of that id, so its archived record is kept as fetch_failed and the run exits non-zero."""
    by_key = {}
    for url in sorted(urls):
        by_key.setdefault(Path(urlparse(url).path).stem, []).append(url)
    unique = []
    for key, same in sorted(by_key.items()):
        if len(same) == 1:
            unique.extend(same)
            continue
        for url in same:
            failure(sid, url, f"Duplicate image name {key}: {', '.join(same)}", asset_id=f"archives:{sid}:{key}")
    return unique


def official():
    sid, page = "official-deemo", "https://deemo.com/"
    source(
        sid,
        "DEEMO official website",
        page,
        "fetched",
        "Official website key art. Decorative illustrations; not a complete song-art library.",
        mirror_url="https://rayark.com/g/deemo/",
    )
    try:
        soup = BeautifulSoup(get(page, OFFICIAL_HOSTS).text, "html.parser")
        names = {"index_pic.png", "about_pic.png", "screen_pic.png", "contact_pic.png"}
        images = {
            urljoin(page, img["src"])
            for img in soup.find_all("img", src=True)
            if Path(urlparse(img["src"]).path).name in names
        }
        images = unique_official_images(sid, images)
        pool(
            lambda url: download(
                sid,
                Path(urlparse(url).path).stem,
                "DEEMO official website — " + Path(urlparse(url).path).stem,
                page,
                url,
                "illustration",
                hosts=OFFICIAL_HOSTS,
                rights_holder="Rayark / credited original artists",
                provenance="official_website",
            ),
            images,
            3,
        )
    except Exception as exc:
        failure(sid, page, exc)
    # The reference PDFs do not depend on the website page, so they are fetched even when it fails.
    for key, title, url in [
        (
            "deemo-exhibition",
            "DEEMO Exhibition — official English guide",
            "https://rayark.promo/deemo_exhibition_en.pdf",
        ),
        (
            "rayark-brand-assets",
            "Rayark Game Brand Assets",
            "https://rayark.promo/rayark_site/RAYARK_GameBrandAssets.pdf",
        ),
    ]:
        source(
            key, title, url, "fetched", "Official reference PDF. Retained as reference; excluded from song-art gallery."
        )
        download(key, key, title, url, url, "reference", hosts=PROMO_HOSTS, provenance="official_reference")


CATALOG_ENTRIES = [
    (
        "kadokawa-artbook",
        "DEEMO Visual Collection",
        "https://www.kadokawa.co.jp/product/322109001023/",
        "purchase_required",
        "Official 400+ artwork book; purchases are out of scope, so it was not bought or downloaded.",
    ),
    (
        "bookwalker-artbook",
        "DEEMO Visual Collection — BookWalker",
        "https://bookwalker.jp/deebf58ee2-8a3a-4e18-bdc2-6f75f704dd7a/",
        "purchase_required",
        "Paid DRM ebook; no purchase, preview extraction, or DRM bypass attempted.",
    ),
    (
        "reddit-34",
        "DEEMO 3.4 extracted OST thread",
        "https://www.reddit.com/r/TrueDeemo/comments/c3dw62/",
        "index_only",
        "Historical soundtrack bundle; earlier source audit attributes artwork to Wikia. No audio downloaded.",
    ),
    (
        "reddit-4x",
        "DEEMO 4.x extracted OST thread",
        "https://www.reddit.com/r/TrueDeemo/comments/mzq53n/deemo_4x_extracted_ost/",
        "historical_unavailable",
        "Earlier search found reports of dead links; uploader mentions image scaling, so not native-resolution masters.",
    ),
    (
        "reddit-5x",
        "DEEMO 5.x extracted OST + Artwork thread",
        "https://www.reddit.com/r/TrueDeemo/comments/sgcr9r/deemo_5x_extracted_ost_artwork/",
        "historical_unavailable",
        "Earlier search found MEGA takedown reports. Uploader describes Wikia WebP converted to PNG. Not an independent master-art source.",
    ),
    (
        "reddit-art-database",
        "DEEMO in-game art database discussion",
        "https://www.reddit.com/r/TrueDeemo/comments/ssnzv6/",
        "index_only",
        "Discussion, not a verified downloadable higher-resolution archive.",
    ),
    (
        "original-extraction-blog",
        "Original repository extraction provenance",
        "https://2heng.xin/2018/04/05/python-pil/",
        "index_only",
        "Original repo author's explanation of Unity extraction and PIL processing. Attribution retained as provenance.",
    ),
    (
        "baidu-original",
        "Original extraction Baidu share",
        "https://pan.baidu.com/s/1HAux7DxzkJqcVysQ2hBCLA",
        "unverified_download",
        "Original repo-era Unity assets. Web share alone does not supply anonymous raw files; not evidence of higher-quality art.",
    ),
    (
        "baidu-tools",
        "Original extraction tools Baidu share",
        "https://pan.baidu.com/s/1eIyEgsc1WOJo6piwjgH-pQ",
        "out_of_scope",
        "Tools linked in extraction blog, not song-art masters.",
    ),
    (
        "dropbox-historical",
        "Historical Dropbox artwork share",
        "https://www.dropbox.com/sh/qdzxn3menwuk5he/AAAL2v6303lMlAf1ma54tJjga?dl=0",
        "historical_unavailable",
        "Checked shared-folder URL returns a Dropbox Error page despite HTTP 200; no public files available.",
    ),
    (
        "zerochan",
        "Zerochan DEEMO index",
        "https://www.zerochan.net/Deemo",
        "mixed_content_index",
        "Mixed official art, fanart, crops, and potential upscales; no verified new source singled out. Artist originals are handled separately.",
    ),
    (
        "safebooru",
        "Safebooru DEEMO tag",
        "https://safebooru.org/index.php?page=post&s=list&tags=deemo",
        "mixed_content_index",
        "Mixed third-party image board; no independently verified new official song art. Not batch imported as masters.",
    ),
    (
        "tumgik-blazewu",
        "Tumgik mirror of Blaze Wu",
        "https://www.tumgik.com/wublaze",
        "mirror_index",
        "Third-party mirror; fetch author Tumblr through the artist-source importer instead.",
    ),
    (
        "blazewu-tumblr",
        "Blaze Wu MILI Collection Vol.2",
        "https://wublaze.tumblr.com/post/129276170315/deemomili-collection-vol2songs-illustration",
        "delegated",
        "Author's original upload; handled by the separate artist-source importer to avoid duplicate ownership.",
    ),
    (
        "bilibili-video-search",
        "Bilibili DEEMO artwork videos",
        "https://search.bilibili.com/all?keyword=DEEMO%20%E6%9B%B2%E7%BB%98",
        "index_only",
        "Video search leads are recompressed frames, not loose native artwork; no videos/audio downloaded.",
    ),
    (
        "steam-reborn",
        "DEEMO -Reborn-",
        "https://store.steampowered.com/app/1282210/DEEMO_Reborn/",
        "purchase_required",
        "Paid game; purchases are out of scope, so it was not bought or downloaded. Shared original-game songs are only a subset.",
    ),
    (
        "steamdb-reborn",
        "DEEMO -Reborn- songcover bundle index",
        "https://steamdb.info/depot/1282212/",
        "index_only",
        "Lists Unity songcover bundles, not publicly downloadable image files. Actual texture dimensions remain unverified.",
    ),
    (
        "illustrator-directory",
        "Japanese DEEMO illustrator directory",
        "https://wikiwiki.jp/deemo/%E3%82%A2%E3%83%BC%E3%83%86%E3%82%A3%E3%82%B9%E3%83%88%E5%88%A5%E3%83%AA%E3%82%B9%E3%83%882",
        "delegated",
        "Same page as wikis:wikiwiki-illustrators; handled by the wiki importer to avoid duplicate ownership.",
    ),
]


def ip_literal(host):
    """Whether host, without case, brackets or a final dot, names an IP address rather than a domain: an IPv4 or IPv6
    address, or a host whose last label is a number (the WHATWG URL standard's "ends in a number"), such as 127.1,
    2130706433 or 0x7f000001, which requests sends unchanged and the system resolver reads as an IPv4 address."""
    host = host.rstrip(".").lower()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return re.fullmatch(r"[0-9]+|0x[0-9a-f]*", host.rpartition(".")[2]) is not None


def redirect_hosts(host):
    """The hosts a reachability check of a page on host follows a redirect to: host itself, its "www." sibling (host
    without its leading "www.", or with "www." added when it has none: www.www.example.com is no sibling of
    www.example.com), and the target of each CROSS_HOST_REDIRECTS entry whose pattern matches host. Host names are
    compared without case or a final dot. A page on an IP address (see ip_literal()) follows no redirect."""
    host = (host or "").rstrip(".").lower()
    if not host or ip_literal(host):
        return set()
    hosts = {host, host.removeprefix("www.") if host.startswith("www.") else "www." + host}
    hosts.update(
        target
        for pattern, target, _ in CROSS_HOST_REDIRECTS
        if host == pattern or (pattern.startswith("*.") and host.endswith(pattern[1:]))
    )
    return hosts


def followed(location, hosts):
    """Whether a reachability check follows a redirect to location: an https URL (see host_allowed()) whose host is
    exactly one of hosts (see redirect_hosts()), not merely a subdomain of one, and no IP address (see ip_literal())."""
    try:
        target = (urlsplit(location).hostname or "").rstrip(".")
    except ValueError:
        # Defensive, for a direct caller: reach() passes a Location that redirect_target() has already parsed.
        return False
    return target in hosts and not ip_literal(target) and host_allowed(location, (target,))


def reach(url):
    """The final response of url, following at most MAX_REDIRECTS redirects over https to url's own host, to its "www."
    sibling, or along a reviewed CROSS_HOST_REDIRECTS entry (see redirect_hosts()), and the target of the first
    redirect that goes anywhere else (see redirect_target(); not requested), or None. No body is read, a redirect's
    included (see close_redirect()), except that urllib3 drains a 429 or 5xx response before it retries the request."""
    hosts = redirect_hosts(urlsplit(url).hostname)
    for _ in range(MAX_REDIRECTS + 1):
        r = send(url, timeout=(12, 35), stream=True)
        r.close()
        if not r.is_redirect:
            return r, None
        location = redirect_target(r)
        if not followed(location, hosts):
            return r, location
        url = location
    raise requests.TooManyRedirects(f"Too many redirects: {url}")


def check_entry(entry):
    sid, name, url, status, notes = entry
    row = source(sid, name, url, status, notes)
    try:
        r, off_site = reach(url)
        row.update(http_status=r.status_code, resolved_url=r.url, checked_at=STAMP)
        if off_site is not None:
            row.update(access_status="redirected_off_site", redirect_location=off_site)
            return row
        if r.status_code >= 400:
            row["access_status"] = "blocked" if r.status_code in (401, 403, 429) else "http_error"
        else:
            row["access_status"] = "page_reachable"
    except (requests.RequestException, ValueError) as exc:
        # A ValueError too: for a redirect whose Location urlparse cannot read ("https://[::1/x"), requests raises one,
        # which is no RequestException, inside Session.send, and redirect_target() would raise it as well.
        row["access_status"] = "request_failed"
        row["access_error"] = str(exc)
    return row


def catalog():
    # Created first: main() files an unexpected error escaping this step under this source id.
    sid = "internet-archive-202606"
    row = source(
        sid,
        "Internet Archive DEEMO OST 202606",
        "https://archive.org/details/deemo_ost-_202606",
        "excluded_audio_derivatives",
        "Metadata examined without downloading audio. PNG files derived from FLAC and spectrograms are audio visualizations, not original loose cover art. Audio metadata itself attributes embedded pictures to DEEMO Wiki.",
    )
    pool(check_entry, CATALOG_ENTRIES, 5)
    metadata = "https://archive.org/metadata/deemo_ost-_202606"
    try:
        data = get(metadata, ARCHIVE_ORG_HOSTS).json()
        row["file_formats"] = dict(Counter(f.get("format", "unknown") for f in data.get("files", [])))
    except Exception as exc:
        failure(sid, metadata, exc)
    row["checked_at"] = STAMP


# Each step records its own network failures against the real source; the source id and URL here
# only label an unexpected error that escapes a step.
STEPS = (
    (cover_art_archive, "cover-art-archive", f"https://musicbrainz.org/release/{CAA_MBID}/cover-art"),
    (tumblr_mirror, "rayarkmusic-tumblr", "https://rayarkmusic.tumblr.com/deemo"),
    (tumblr_cleaned, "kitsunefreak-cleaned", "https://kitsunefreak.tumblr.com/tagged/my%20edit"),
    (official, "official-deemo", "https://deemo.com/"),
    (catalog, "internet-archive-202606", "https://archive.org/details/deemo_ost-_202606"),
)


def carry_forward(previous, manifest):
    """Merge the previous manifest into this run's result so no verified record is dropped.

    A previous record this run did not reproduce stays, with upstream_status "removed" when its
    source was read without error and no longer lists it, or "fetch_failed" when the record or its
    source failed this run. When upstream bytes changed, the new version keeps the canonical id and
    the old one stays as "<id>:<old sha256[:12]>" with upstream_status "superseded" and superseded_by
    naming the canonical id. When upstream reverts to an earlier version, the canonical record holds
    those bytes and that file again, so the superseded copy of it is not kept twice. Files are never
    deleted; sources of kept records are kept too. The one record dropped is one whose file was
    missing, so that this run stored other bytes at its path: its bytes are gone.
    """
    records = {row["id"]: row for row in manifest["assets"]}
    held = {row["path"]: row["sha256"] for row in manifest["assets"]}
    failed_assets = {row["asset_id"] for row in manifest["failures"] if row.get("asset_id")}
    failed_sources = {row["source_id"] for row in manifest["failures"]}
    for old in previous.get("assets", []):
        if held.get(old["path"], old["sha256"]) != old["sha256"]:
            print(f"Dropped {old['id']}: its file {old['path']} was missing and now holds other bytes", flush=True)
            continue
        new = records.get(old["id"])
        if new is not None:
            if new["sha256"] != old["sha256"]:
                version = {
                    **old,
                    "id": f"{old['id']}:{old['sha256'][:12]}",
                    "upstream_status": "superseded",
                    "superseded_by": old["id"],
                }
                records.setdefault(version["id"], version)
        elif old.get("upstream_status") == "superseded":
            records.setdefault(old["id"], old)
        elif old["id"] in failed_assets or old["source_id"] in failed_sources:
            status = "removed" if old.get("upstream_status") == "removed" else "fetch_failed"
            records[old["id"]] = {**old, "upstream_status": status}
        else:
            records[old["id"]] = {**old, "upstream_status": "removed"}

    def restored(row):
        canonical = records.get(row.get("superseded_by"))
        return (
            row.get("upstream_status") == "superseded"
            and canonical is not None
            and (canonical["sha256"], canonical["path"]) == (row["sha256"], row["path"])
        )

    manifest["assets"] = [row for row in records.values() if not restored(row)]
    missing = {row["source_id"] for row in manifest["assets"]} - {row["id"] for row in manifest["sources"]}
    manifest["sources"].extend(row for row in previous.get("sources", []) if row["id"] in missing)


def main():
    reset()
    path = ROOT / MANIFEST_PATH
    previous = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    for fn, sid, url in STEPS:
        print(f"Fetching {fn.__name__}", flush=True)
        try:
            fn()
        except Exception as exc:
            failure(sid, url, exc)
            print(f"FAILED {fn.__name__}: {exc}", flush=True)
    counts = Counter(a["source_id"] for a in MANIFEST["assets"])
    failed = Counter(f["source_id"] for f in MANIFEST["failures"])
    for row in MANIFEST["sources"]:
        row["assets_downloaded"] = counts[row["id"]]
        if row["status"] == "fetched":
            if failed[row["id"]]:
                row["status"] = "partial" if row["assets_downloaded"] else "failed"
            elif not row["assets_downloaded"]:
                row["status"] = "no_assets_fetched"
    carry_forward(previous, MANIFEST)
    # Written once, at the end: an interrupted run leaves the previous manifest untouched.
    save()
    print(
        json.dumps(
            {
                "sources": len(MANIFEST["sources"]),
                "assets": len(MANIFEST["assets"]),
                "failures": len(MANIFEST["failures"]),
                "counts": counts,
            },
            indent=2,
        ),
        flush=True,
    )
    return 1 if MANIFEST["failures"] else 0


def replace_file(path, data):
    """Write bytes through a temporary sibling and os.replace, so no partial file is ever left at path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        temporary.write_bytes(data)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def holds(path, digest):
    """True when path is a file whose SHA-256 is digest."""
    return path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == digest


def keep_file(path, blob, digest):
    """Store blob at path; an identical file is left alone and different bytes are never overwritten."""
    if path.exists():
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError(f"Refusing to overwrite different bytes at {path}")
        return
    replace_file(path, blob)


def write_json(path, data):
    """Replace the manifest atomically, so a killed run never leaves truncated JSON."""
    replace_file(path, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def save():
    MANIFEST["sources"].sort(key=lambda row: row["id"])
    MANIFEST["assets"].sort(key=lambda row: row["id"])
    # Failures arrive in thread-completion order; sort them so reruns give stable diffs.
    MANIFEST["failures"].sort(key=lambda row: (row["source_id"], row.get("asset_id", ""), row["url"], row["error"]))
    write_json(ROOT / MANIFEST_PATH, MANIFEST)


def verify():
    """Validate all recorded files without making network requests."""
    manifest = json.loads((ROOT / MANIFEST_PATH).read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 1
    sources = {row["id"] for row in manifest["sources"]}
    assert len(sources) == len(manifest["sources"]), "Duplicate source ID"
    for row in manifest.get("failures", []):
        assert row["source_id"] in sources and row["url"], row
    ids = set()
    for asset in manifest["assets"]:
        assert asset["id"] not in ids, asset["id"]
        ids.add(asset["id"])
        assert asset["source_id"] in sources, asset["source_id"]
        path = (ROOT / asset["path"]).resolve()
        assert path.is_relative_to(ROOT), path
        blob = path.read_bytes()
        assert len(blob) == asset["bytes"], asset["path"]
        assert hashlib.sha256(blob).hexdigest() == asset["sha256"], asset["path"]
        if asset["format"] == "PDF":
            assert blob.startswith(b"%PDF-"), asset["path"]
        else:
            with Image.open(io.BytesIO(blob)) as image:
                assert (image.width, image.height, image.format) == (
                    asset["width"],
                    asset["height"],
                    asset["format"],
                ), asset["path"]
                image.verify()
            with Image.open(io.BytesIO(blob)) as image:
                image.load()  # raises on an image that does not decode completely
    for asset in manifest["assets"]:
        assert asset.get("superseded_by", asset["id"]) in ids, asset["id"]
    print(f"Verified {len(ids)} assets; checksums, bytes, dimensions, formats, IDs and source references valid.")


if __name__ == "__main__":
    if sys.argv[1:] == ["--verify"]:
        verify()
    elif sys.argv[1:]:
        raise SystemExit("Usage: python -I scripts/fetch_archives.py [--verify]")
    else:
        raise SystemExit(main())
