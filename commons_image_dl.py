#!/usr/bin/env python3
# Copyright (C) 2026 MENJ
# Developed and coded by MENJ.
# SPDX-License-Identifier: GPL-3.0-only
"""Automatically discover and download Wikimedia Commons and Flickr images."""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from uuid import uuid4

import requests
from PIL import Image, UnidentifiedImageError

API = "https://commons.wikimedia.org/w/api.php"
MAGNUS = "https://magnustools.toolforge.org/commonsapi/"
USER_AGENT = "commons-image-dl/0.2 (https://github.com/menj/commons-image-dl)"
MIMES = {"jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp",
         "gif": "image/gif", "tiff": "image/tiff", "bmp": "image/bmp"}
EXTENSIONS = {v: ("jpg" if k == "jpeg" else k) for k, v in MIMES.items()}
FLICKR_REST = "https://api.flickr.com/services/rest/"
FLICKR_WEB = "https://www.flickr.com"
# Flickr licence IDs, as listed by flickr.photos.licenses.getInfo.
FLICKR_LICENSES = {
    0: ("All Rights Reserved", ""),
    1: ("CC BY-NC-SA 2.0", "https://creativecommons.org/licenses/by-nc-sa/2.0/"),
    2: ("CC BY-NC 2.0", "https://creativecommons.org/licenses/by-nc/2.0/"),
    3: ("CC BY-NC-ND 2.0", "https://creativecommons.org/licenses/by-nc-nd/2.0/"),
    4: ("CC BY 2.0", "https://creativecommons.org/licenses/by/2.0/"),
    5: ("CC BY-SA 2.0", "https://creativecommons.org/licenses/by-sa/2.0/"),
    6: ("CC BY-ND 2.0", "https://creativecommons.org/licenses/by-nd/2.0/"),
    7: ("No known copyright restrictions", "https://www.flickr.com/commons/usage/"),
    8: ("United States Government Work", "https://www.usa.gov/government-copyright"),
    9: ("CC0 1.0", "https://creativecommons.org/publicdomain/zero/1.0/"),
    10: ("Public Domain Mark 1.0", "https://creativecommons.org/publicdomain/mark/1.0/"),
    11: ("CC BY 4.0", "https://creativecommons.org/licenses/by/4.0/"),
    12: ("CC BY-SA 4.0", "https://creativecommons.org/licenses/by-sa/4.0/"),
    13: ("CC BY-ND 4.0", "https://creativecommons.org/licenses/by-nd/4.0/"),
    14: ("CC BY-NC 4.0", "https://creativecommons.org/licenses/by-nc/4.0/"),
    15: ("CC BY-NC-SA 4.0", "https://creativecommons.org/licenses/by-nc-sa/4.0/"),
    16: ("CC BY-NC-ND 4.0", "https://creativecommons.org/licenses/by-nc-nd/4.0/"),
}
# Size suffixes in ascending order; "o" is the uploaded original.
FLICKR_SIZES = ["sq", "q", "t", "s", "n", "w", "m", "z", "c", "l", "h", "k", "3k", "4k", "f", "5k", "6k", "o"]
LOG = logging.getLogger("commons-image-dl")


class DownloadError(Exception):
    """An actionable network, API, or file-validation failure."""


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def plain(value):
    parser = PlainText()
    parser.feed(str(value or ""))
    return " ".join(" ".join(parser.parts).split())


def atomic_text(path, value):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".commons-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(value)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            result.update(chunk)
    return result.hexdigest()


def retry_delay(value, attempt):
    try:
        delay = float(value)
    except (ValueError, TypeError):
        try:
            delay = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            delay = 2 ** attempt
    return max(1.0, delay) if math.isfinite(delay) else 2 ** attempt


class Client:
    def __init__(self, user_agent=USER_AGENT, retries=3, delay=0.5, timeout=30):
        self.session = requests.Session()
        self.session.headers["User-Agent"] = user_agent
        self.retries, self.delay, self.timeout = retries, delay, timeout
        self.last_request = 0.0

    def close(self):
        self.session.close()

    def get(self, url, **kwargs):
        for attempt in range(self.retries + 1):
            time.sleep(max(0, self.delay - (time.monotonic() - self.last_request)))
            self.last_request = time.monotonic()
            try:
                response = self.session.get(url, timeout=(10, self.timeout), **kwargs)
            except requests.RequestException as exc:
                if attempt == self.retries:
                    raise DownloadError(str(exc)) from exc
                time.sleep(2 ** attempt)
                continue
            if response.status_code == 429 or 500 <= response.status_code < 600:
                wait = retry_delay(response.headers.get("Retry-After"), attempt)
                response.close()
                if attempt < self.retries:
                    # Do not hammer a service asking for a long pause.
                    if wait > 300:
                        raise DownloadError(f"Server requests retry after {wait:.0f}s; rerun later")
                    time.sleep(wait)
                    continue
            try:
                response.raise_for_status()
            except requests.RequestException as exc:
                response.close()
                raise DownloadError(str(exc)) from exc
            return response
        raise DownloadError("Retry budget exhausted")

    def api(self, **params):
        for attempt in range(self.retries + 1):
            with self.get(API, params={"action": "query", "format": "json",
                                     "formatversion": 2, "maxlag": 5, **params}) as response:
                try:
                    data = response.json()
                except ValueError as exc:
                    raise DownloadError("API returned invalid JSON") from exc
                header = response.headers.get("Retry-After")
            if not isinstance(data, dict):
                raise DownloadError("API returned an unexpected response")
            error = data.get("error")
            if not error:
                return data
            if error.get("code") in {"maxlag", "ratelimited"} and attempt < self.retries:
                wait = retry_delay(header, attempt)
                if wait > 300:
                    raise DownloadError("API requests a long pause; rerun later")
                time.sleep(wait)
                continue
            raise DownloadError(f"API {error.get('code')}: {error.get('info')}")
        raise DownloadError("API retry budget exhausted")

    def pages(self, params, args):
        continuation = {}
        seen_tokens = set()
        while True:
            data = self.api(**params, **continuation)
            pages = data.get("query", {}).get("pages", [])
            yield from sorted(pages, key=lambda p: p.get("index", p.get("pageid", 0)))
            continuation = data.get("continue", {})
            if not continuation:
                break
            token = json.dumps(continuation, sort_keys=True)
            if token in seen_tokens:
                raise DownloadError("API repeated a continuation token")
            seen_tokens.add(token)

    def discover(self, args):
        info = {"prop": "imageinfo", "iiprop": "url|size|mime|sha1|extmetadata|timestamp|user",
                "iiextmetadatalanguage": args.language}
        if args.query or args.queries_file:
            queries = args.query or []
            if args.queries_file:
                queries = [line.strip() for line in args.queries_file.read_text(encoding="utf-8").splitlines()
                           if line.strip() and not line.lstrip().startswith("#")]
                if not queries:
                    raise DownloadError("Queries file contains no queries")
            for query in queries:
                for page in self.pages({**info, "generator": "search", "gsrnamespace": 6,
                                        "gsrsearch": query, "gsrlimit": 20}, args):
                    yield page, query
        elif args.category:
            title = args.category if args.category.startswith("Category:") else "Category:" + args.category
            for page in self.pages({**info, "generator": "categorymembers", "gcmtitle": title,
                                    "gcmtype": "file", "gcmlimit": 20}, args):
                yield page, title
        elif args.file:
            for title in args.file:
                title = re.sub(r"^(?:File|Image):", "", title)
                for page in self.pages({**info, "titles": "File:" + title, "redirects": 1}, args):
                    yield page, title
        elif args.page_id:
            for page_id in args.page_id:
                for page in self.pages({**info, "pageids": page_id}, args):
                    yield page, str(page_id)
        elif args.uploader:
            for page in self.pages({**info, "generator": "allimages", "gaiuser": args.uploader,
                                    "gaisort": "timestamp", "gailimit": 20}, args):
                yield page, args.uploader
        elif args.near:
            for page in self.pages({**info, "generator": "geosearch", "ggsnamespace": 6,
                                    "ggsprimary": "all", "ggscoord": "|".join(map(str, args.near)),
                                    "ggsradius": args.radius, "ggslimit": 50}, args):
                yield page, str(args.near)
        else:
            # Random discovery has no exhaustion signal; the caller caps candidates.
            while True:
                data = self.api(**info, generator="random", grnnamespace=6, grnlimit=20)
                pages = data.get("query", {}).get("pages", [])
                if not pages:
                    break
                for page in pages:
                    yield page, "random"

    def categories(self, page_id):
        tags = []
        for page in self.pages({"pageids": page_id, "prop": "categories",
                                "clshow": "!hidden", "cllimit": "max"}, None):
            for category in page.get("categories", []):
                tag = plain(category.get("title", "").removeprefix("Category:"))
                if tag and tag not in tags:
                    tags.append(tag)
        return tags

    def enrich(self, title, args):
        with self.get(MAGNUS, params={"image": title.removeprefix("File:"), "format": "json",
                                      "languages": args.language + "|default", "sdc": ""}) as response:
            try:
                return response.json()
            except ValueError as exc:
                raise DownloadError("Magnus API returned invalid JSON") from exc

    # Flickr. With FLICKR_API_KEY set, the official REST API is used; without
    # it, the public search and photo pages are read from their embedded JSON.

    def flickr_api(self, key, method, **params):
        try:
            with self.get(FLICKR_REST, params={"method": method, "api_key": key, "format": "json",
                                               "nojsoncallback": 1, **params}) as response:
                data = response.json()
        except ValueError as exc:
            raise DownloadError("Flickr API returned invalid JSON") from exc
        except DownloadError as exc:
            # Request errors can quote the URL; never echo the key.
            raise DownloadError(str(exc).replace(key, "***")) from None
        if not isinstance(data, dict) or data.get("stat") != "ok":
            message = data.get("message", "unexpected response") if isinstance(data, dict) else "unexpected response"
            raise DownloadError(f"Flickr API: {message}")
        return data

    def flickr_models(self, url, **params):
        with self.get(url, params=params) as response:
            text = response.text
        return flickr_models(text)

    def flickr_photo(self, photo_id, args):
        key = os.environ.get("FLICKR_API_KEY", "").strip()
        if key:
            info = self.flickr_api(key, "flickr.photos.getInfo", photo_id=photo_id)["photo"]
            sizes = self.flickr_api(key, "flickr.photos.getSizes", photo_id=photo_id)["sizes"]["size"]
            return flickr_from_api_info(info, sizes)
        models = self.flickr_models(f"{FLICKR_WEB}/photo.gne", id=photo_id)
        photos = models.get("photo-models") or []
        if not photos or not isinstance(photos[0].get("data"), dict):
            raise DownloadError(f"Flickr photo {photo_id} not found or not public")
        return flickr_from_page(photos[0]["data"], models)

    def flickr_discover(self, args):
        licenses = ",".join(str(n) for n in args.flickr_license)
        key = os.environ.get("FLICKR_API_KEY", "").strip()
        if args.flickr_photo:
            for value in args.flickr_photo:
                photo_id = flickr_photo_id(value)
                yield self.flickr_photo_or_error(photo_id, args), photo_id
            return
        for query in args.flickr_query:
            seen_pages = set()
            for number in range(1, 1000):
                if key:
                    data = self.flickr_api(key, "flickr.photos.search", text=query, license=licenses,
                                           media="photos", sort="relevance", content_types=0,
                                           extras=FLICKR_EXTRAS, per_page=50, page=number)["photos"]
                    for photo in data.get("photo", []):
                        yield flickr_from_api_search(photo), query
                    if number >= int(data.get("pages") or 0):
                        break
                    continue
                models = self.flickr_models(f"{FLICKR_WEB}/search/", text=query, license=licenses,
                                            page=number)
                search = (models.get("search-photos-lite-models") or [{}])[0].get("data") or {}
                items = (((search.get("photos") or {}).get("data") or {}).get("_data")) or []
                fresh = [item["data"] for item in items
                         if isinstance(item, dict) and isinstance(item.get("data"), dict)
                         and item["data"].get("id") not in seen_pages]
                if not fresh:
                    break
                for lite in fresh:
                    seen_pages.add(lite.get("id"))
                    # Search results carry reduced sizes only; the photo page
                    # lists the original.
                    yield self.flickr_photo_or_error(str(lite["id"]), args), query

    def flickr_photo_or_error(self, photo_id, args):
        # One unreadable photo is a failure for the manifest, not the end of the run.
        try:
            return self.flickr_photo(photo_id, args)
        except DownloadError as exc:
            return {"id": photo_id, "error": str(exc)}


FLICKR_EXTRAS = ",".join(["license", "owner_name", "path_alias", "description", "tags", "date_upload",
                          "original_format", "o_dims"] + ["url_" + label for label in FLICKR_SIZES if label != "sq"])


def flickr_models(text):
    """Return the "main" model map Flickr embeds in its pages as modelExport."""
    marker = text.find("modelExport:")
    if marker < 0:
        raise DownloadError("Flickr page carries no photo data; the layout may have changed")
    try:
        data, _ = json.JSONDecoder().raw_decode(text[marker + len("modelExport:"):].lstrip())
    except ValueError as exc:
        raise DownloadError("Flickr page data could not be parsed") from exc
    main = data.get("main") if isinstance(data, dict) else None
    if not isinstance(main, dict):
        raise DownloadError("Flickr page data has an unexpected shape")
    return main


def flickr_photo_id(value):
    value = str(value).strip()
    if value.isdigit():
        return value
    match = re.search(r"flickr\.com/photos/[^/]+/(\d+)", value) or re.search(r"[?&]id=(\d+)", value)
    if not match:
        raise DownloadError(f"Not a Flickr photo ID or URL: {value}")
    return match.group(1)


def https(url):
    url = str(url or "").replace("\\/", "/")
    return "https:" + url if url.startswith("//") else url


def size_rank(label):
    return FLICKR_SIZES.index(label) if label in FLICKR_SIZES else -1


def flickr_photo(photo_id, title, description, license_id, owner, owner_id, path_alias, sizes,
                 tags=(), uploaded=None):
    return {"id": str(photo_id), "title": title or "", "description": plain(description),
            "license": int(license_id) if str(license_id).lstrip("-").isdigit() else None,
            "owner": owner or "", "owner_id": owner_id or "", "path_alias": path_alias or "",
            "sizes": [s for s in sizes if s[1]],
            "tags": [t for t in tags if t and any(c.isalnum() for c in t)], "uploaded": uploaded}


def flickr_from_page(data, models):
    owner = (data.get("owner") or {}).get("data") or {}
    if not owner:
        people = models.get("person-models") or [{}]
        owner = people[0].get("data") or {}
    sizes = [(label, https(entry.get("data", {}).get("url") or entry.get("data", {}).get("displayUrl")),
              entry.get("data", {}).get("width") or 0, entry.get("data", {}).get("height") or 0)
             for label, entry in ((data.get("sizes") or {}).get("data") or {}).items()
             if isinstance(entry, dict)]
    meta = ((models.get("photo-head-meta-models") or [{}])[0].get("data")) or {}
    tags = [t.strip() for t in str(meta.get("keywords", "")).split(",")]
    return flickr_photo(data.get("id"), data.get("title"), data.get("description"), data.get("license"),
                        owner.get("realname") or owner.get("username"), owner.get("nsid") or owner.get("id"),
                        owner.get("pathAlias"), sizes, tags)


def flickr_from_api_search(photo):
    sizes = [(label, photo.get("url_" + label), int(photo.get("width_" + label) or 0),
              int(photo.get("height_" + label) or 0)) for label in FLICKR_SIZES if photo.get("url_" + label)]
    return flickr_photo(photo.get("id"), photo.get("title"), (photo.get("description") or {}).get("_content"),
                        photo.get("license"), photo.get("ownername"), photo.get("owner"),
                        photo.get("pathalias"), sizes, str(photo.get("tags", "")).split(),
                        photo.get("dateupload"))


def flickr_from_api_info(info, sizes):
    labels = {"Square": "sq", "Large Square": "q", "Thumbnail": "t", "Small": "s", "Small 320": "n",
              "Small 400": "w", "Medium": "m", "Medium 640": "z", "Medium 800": "c", "Large": "l",
              "Large 1600": "h", "Large 2048": "k", "X-Large 3K": "3k", "X-Large 4K": "4k",
              "X-Large 4K (4:3)": "f", "X-Large 5K": "5k", "X-Large 6K": "6k", "Original": "o"}
    found = [(labels.get(s.get("label"), s.get("label")), s.get("source"), int(s.get("width") or 0),
              int(s.get("height") or 0)) for s in sizes if s.get("media", "photo") == "photo"]
    owner = info.get("owner") or {}
    tags = [t.get("raw") for t in (info.get("tags") or {}).get("tag", [])]
    return flickr_photo(info.get("id"), (info.get("title") or {}).get("_content"),
                        (info.get("description") or {}).get("_content"), info.get("license"),
                        owner.get("realname") or owner.get("username"), owner.get("nsid"),
                        owner.get("path_alias"), found, tags, info.get("dateuploaded"))


def flickr_record(photo, source, args):
    if photo.get("license") not in args.flickr_license or not photo.get("sizes"):
        return None
    label, url, width, height = max(photo["sizes"], key=lambda s: (size_rank(s[0]), s[2] * s[3]))
    extension = Path(url.split("?")[0]).suffix.lower().lstrip(".")
    mime = MIMES.get("jpeg" if extension in {"jpg", "jpeg"} else extension)
    if mime is None or mime not in {MIMES[fmt] for fmt in args.formats}:
        return None
    if width < args.min_width or height < args.min_height:
        return None
    name, license_url = FLICKR_LICENSES.get(photo["license"], ("", ""))
    owner = photo["owner"]
    page = f"{FLICKR_WEB}/photos/{photo['path_alias'] or photo['owner_id']}/{photo['id']}/"
    title = photo["title"] or f"Flickr photo {photo['id']}"
    uploaded = photo.get("uploaded")
    if uploaded and str(uploaded).isdigit():
        uploaded = datetime.fromtimestamp(int(uploaded), timezone.utc).isoformat()
    metadata = {"Artist": owner, "Credit": f"{owner} on Flickr" if owner else "Flickr",
                "LicenseShortName": name, "LicenseUrl": license_url, "UsageTerms": name,
                "ImageDescription": photo["description"], "FlickrLicenseId": str(photo["license"])}
    record = {"provider": "flickr", "page_id": int(photo["id"]), "photo_id": photo["id"], "title": title,
              "discovery_source": source, "description_url": page, "original_url": url,
              "download_url": url, "size_label": label, "mime": mime, "original_mime": mime,
              "original_width": width, "original_height": height, "width": width, "height": height,
              "source_sha1": None, "upload_timestamp": uploaded, "uploader": owner, "author": owner,
              "credit": metadata["Credit"], "license": name, "license_url": license_url,
              "description": photo["description"], "metadata": metadata,
              "retrieved_at": datetime.now(timezone.utc).isoformat()}
    if args.include_tags:
        record["tags"] = list(dict.fromkeys(photo.get("tags", [])))
    return record


def record_for(page, source, args):
    if page.get("missing") or not page.get("imageinfo"):
        return None
    info = page["imageinfo"][0]
    if not info.get("mime", "").startswith("image/"):
        return None
    if info.get("width", 0) < args.min_width or info.get("height", 0) < args.min_height:
        return None
    mime = info.get("mime")
    if not info.get("url"):
        return None
    if mime not in {MIMES[fmt] for fmt in args.formats}:
        return None
    raw = info.get("extmetadata", {})
    metadata = {key: plain(value.get("value")) for key, value in raw.items() if isinstance(value, dict)}
    license_name = metadata.get("LicenseShortName", "")
    if args.license and license_name.casefold() not in {v.casefold() for v in args.license}:
        return None
    return {"provider": "commons", "page_id": page["pageid"], "title": page["title"], "discovery_source": source,
            "description_url": info.get("descriptionurl"), "original_url": info.get("url"),
            "download_url": info.get("url"),
            "mime": mime, "original_mime": info.get("mime"),
            "original_width": info.get("width"), "original_height": info.get("height"),
            "width": info.get("width"),
            "height": info.get("height"),
            "source_sha1": info.get("sha1"), "upload_timestamp": info.get("timestamp"),
            "uploader": info.get("user"), "author": metadata.get("Artist", ""),
            "credit": metadata.get("Credit", ""), "license": license_name,
            "license_url": metadata.get("LicenseUrl", ""),
            "description": metadata.get("ImageDescription", ""),
            "metadata": metadata, "raw_extmetadata": raw,
            "retrieved_at": datetime.now(timezone.utc).isoformat()}


def filename(record):
    flickr = record.get("provider") == "flickr"
    title = record["title"].removeprefix("File:")
    stem = re.sub(r"[^A-Za-z0-9_-]+", "-", title if flickr else Path(title).stem).strip("-")[:90] or "image"
    variant = hashlib.sha256((record["download_url"] + str(record["source_sha1"])).encode()).hexdigest()[:12]
    prefix = f"flickr-{record['page_id']}" if flickr else str(record["page_id"])
    return f"{prefix}-{stem}-{variant}.{EXTENSIONS[record['mime']]}"


def attribution(record):
    return (f"{record['title']}\nAuthor: {record['author'] or 'Not supplied'}\n"
            f"Description: {record.get('description') or 'Not supplied'}\n"
            f"Tags: {', '.join(record.get('tags', [])) or 'Not supplied'}\n"
            f"Credit: {record['credit'] or 'Not supplied'}\n"
            f"Source: {record['description_url']}\n"
            f"License: {record['license'] or 'Not supplied'}\n"
            f"License URL: {record['license_url'] or 'Not supplied'}\n"
            f"Usage terms: {record['metadata'].get('UsageTerms', 'See source file page')}\n")


def save_image(client, record, output, max_bytes):
    target = output / filename(record)
    sidecar = target.with_name(target.name + ".json")
    credit = target.with_name(target.name + ".txt")
    if any(p.is_symlink() for p in (target, sidecar, credit)):
        raise DownloadError("Refusing to follow an output symlink")
    if target.exists():
        try:
            old = json.loads(sidecar.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise DownloadError(f"Existing file has no valid sidecar: {target.name}") from exc
        if (old.get("download_url") != record["download_url"] or
                old.get("source_sha1") != record["source_sha1"] or
                old.get("sha256") != digest(target)):
            raise DownloadError(f"Existing file failed integrity check: {target.name}")
        # Refresh metadata and regenerate credits on a verified rerun.
        record.update(local_file=target.name, sha256=old["sha256"], bytes=target.stat().st_size,
                      status="existing")
    else:
        fd, name = tempfile.mkstemp(dir=output, prefix=".commons-", suffix=".part")
        os.close(fd)
        temp = Path(name)
        try:
            with client.get(record["download_url"], stream=True) as response:
                content_type = response.headers.get("Content-Type", "").split(";")[0].strip()
                if content_type not in {record["mime"], "application/octet-stream"}:
                    raise DownloadError(f"Unexpected download Content-Type: {content_type}")
                total = 0
                with temp.open("wb") as handle:
                    for chunk in response.iter_content(65536):
                        total += len(chunk)
                        if max_bytes is not None and total > max_bytes:
                            raise DownloadError("Image exceeds --max-bytes")
                        handle.write(chunk)
                if total == 0:
                    raise DownloadError("Server returned an empty file; rerun later")
            with Image.open(temp) as image:
                actual_mime = Image.MIME.get(image.format)
                if actual_mime != record["mime"]:
                    raise DownloadError("Downloaded format does not match API metadata")
                image.verify()
            record.update(local_file=target.name, bytes=total, sha256=digest(temp), status="downloaded")
            # Atomic, exclusive publication: never expose a partially written image.
            os.link(temp, target)
        except (requests.RequestException, UnidentifiedImageError, Image.DecompressionBombError) as exc:
            raise DownloadError(str(exc)) from exc
        finally:
            temp.unlink(missing_ok=True)
    atomic_text(sidecar, json.dumps(record, ensure_ascii=False, indent=2) + "\n")
    atomic_text(credit, attribution(record))
    return record


def positive(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--query", action="append", help="Search phrase; repeat for multiple queries")
    source.add_argument("--queries-file", type=Path, help="UTF-8 file, one search phrase per line")
    source.add_argument("--category", help="Direct members only; optional Category: prefix")
    source.add_argument("--file", action="append", help="Exact filename; repeat for multiple files")
    source.add_argument("--page-id", type=positive, action="append", help="Exact Commons page ID; repeat for multiple files")
    source.add_argument("--uploader", help="Files whose latest version was uploaded by this user")
    source.add_argument("--near", nargs=2, type=float, metavar=("LAT", "LON"))
    source.add_argument("--random", action="store_true")
    source.add_argument("--flickr-query", action="append", help="Flickr search phrase; repeat for multiple queries")
    source.add_argument("--flickr-photo", action="append", help="Flickr photo ID or URL; repeat for multiple photos")
    p.add_argument("--count", type=positive, default=10, help="Total images across all sources (default: 10)")
    p.add_argument("--output", type=Path, default=Path("downloads"))
    p.add_argument("--min-width", type=positive, default=1, help="Minimum original width")
    p.add_argument("--min-height", type=positive, default=1, help="Minimum original height")
    p.add_argument("--formats", nargs="+", choices=sorted(MIMES), default=["jpeg", "png", "webp"])
    p.add_argument("--license", action="append", help="Exact LicenseShortName match, e.g. CC BY-SA 4.0")
    p.add_argument("--flickr-license", type=int, nargs="+", choices=sorted(FLICKR_LICENSES),
                   default=[7, 9, 10], metavar="ID",
                   help="Flickr licence IDs to accept (default: 7 9 10, the public-domain marks)")
    p.add_argument("--language", default="en")
    p.add_argument("--radius", type=positive, default=1000, help="Geo radius in metres, 10 to 10000")
    p.add_argument("--max-candidates", type=positive, default=1000)
    p.add_argument("--max-bytes", type=positive, help="Optional byte limit per original (default: unlimited)")
    p.add_argument("--user-agent", default=USER_AGENT)
    p.add_argument("--include-tags", action="store_true", help="Fetch all non-hidden Commons categories as tags")
    p.add_argument("--magnus", action="store_true", help="Include optional Magnus JSON and structured data")
    p.add_argument("--dry-run", action="store_true", help="Discover and save a manifest without downloading")
    p.add_argument("--verbose", action="store_true")
    return p


def run(args, client):
    args.output.mkdir(parents=True, exist_ok=True)
    results, failures, seen = [], [], set()
    examined = 0
    error = None
    try:
        flickr = bool(args.flickr_query or args.flickr_photo)
        for page, source in (client.flickr_discover(args) if flickr else client.discover(args)):
            examined += 1
            key = page.get("id") if flickr else page.get("pageid")
            if flickr and page.get("error"):
                failures.append({"title": f"Flickr photo {page['id']}", "error": page["error"]})
                LOG.warning("Skipping Flickr photo %s: %s", page["id"], page["error"])
            elif key not in seen:
                seen.add(key)
                record = flickr_record(page, source, args) if flickr else record_for(page, source, args)
                if record:
                    try:
                        if args.include_tags and not flickr:
                            record["tags"] = client.categories(record["page_id"])
                        if args.magnus and not flickr:
                            try:
                                record["magnus"] = client.enrich(record["title"], args)
                            except DownloadError as exc:
                                record["magnus_error"] = str(exc)
                                LOG.warning("Optional enrichment failed: %s", exc)
                        if args.dry_run:
                            record["status"] = "planned"
                        else:
                            save_image(client, record, args.output, args.max_bytes)
                        results.append(record)
                        LOG.info("%s: %s", record["status"], record["title"])
                    except (DownloadError, OSError, ValueError) as exc:
                        failures.append({"title": record["title"], "error": str(exc)})
                        LOG.warning("Skipping %s: %s", record["title"], exc)
            if len(results) >= args.count or examined >= args.max_candidates:
                break
    except (DownloadError, OSError, ValueError) as exc:
        error = str(exc)
        LOG.error("Discovery stopped: %s", exc)
    report = {"requested": args.count, "matched": len(results), "examined": examined,
              "complete": len(results) >= args.count, "dry_run": args.dry_run,
              "error": error, "failures": failures, "images": results}
    report_path = args.output / ("manifest-" + uuid4().hex + ".json")
    atomic_text(report_path, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"matched": len(results), "requested": args.count,
                      "manifest": str(report_path), "complete": report["complete"]}))
    return 0 if report["complete"] else 1


def main(argv=None):
    p = parser()
    args = p.parse_args(argv)
    if args.near and not (-90 <= args.near[0] <= 90 and -180 <= args.near[1] <= 180):
        p.error("Latitude/longitude must be finite and in range")
    if not 10 <= args.radius <= 10000:
        p.error("--radius must be between 10 and 10000")
    if args.query and any(not query.strip() for query in args.query):
        p.error("Search queries must not be empty")
    if args.flickr_query and any(not query.strip() for query in args.flickr_query):
        p.error("Search queries must not be empty")
    if (args.flickr_query or args.flickr_photo) and (args.magnus or args.license):
        p.error("--magnus and --license apply to Commons only; use --flickr-license for Flickr")
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(message)s")
    client = Client(args.user_agent)
    try:
        return run(args, client)
    except (OSError, DownloadError) as exc:
        LOG.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        LOG.error("Interrupted")
        return 130
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
