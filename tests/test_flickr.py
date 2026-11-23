# Copyright (C) 2026 MENJ
# Developed and coded by MENJ.
# SPDX-License-Identifier: GPL-3.0-only
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

import commons_image_dl as dl


def size(url, width, height):
    return {"data": {"displayUrl": url, "width": width, "height": height, "url": url}, "exportMetaType": "pojo"}


def photo_data(photo_id="123", license_id=9, original=True):
    sizes = {"m": size(f"//live.staticflickr.com/1/{photo_id}_a.jpg", 432, 500),
             "l": size(f"//live.staticflickr.com/1/{photo_id}_a_b.jpg", 885, 1024)}
    if original:
        sizes["o"] = size(f"//live.staticflickr.com/1/{photo_id}_b_o.jpg", 1555, 1800)
    return {"_flickrModelRegistry": "photo-models", "id": photo_id, "title": "Koran, fol. 27b",
            "description": "A <b>Maghribi</b> Quran.", "license": license_id,
            "sizes": {"data": sizes},
            "owner": {"data": {"pathAlias": "medmss", "username": "Walters", "realname": "", "nsid": "1@N03"}}}


def page_html(main):
    return ("<script>window.x = {modelExport: " + json.dumps({"legend": [], "main": main})
            + ", other: 1};</script>")


def photo_page(photo_id="123", license_id=9, original=True):
    return page_html({"photo-models": [{"data": photo_data(photo_id, license_id, original)}],
                      "photo-head-meta-models": [{"data": {"keywords": "quran, •, manuscript"}}]})


def search_page(ids, earlier=0):
    items = [{"data": None}] * earlier + [{"data": {"id": i, "license": 9}} for i in ids]
    return page_html({"search-photos-lite-models": [{"data": {"photos": {"data": {"_data": items}}}}]})


def text_response(text):
    r = Mock(status_code=200, headers={}, text=text)
    r.__enter__ = Mock(return_value=r)
    r.__exit__ = Mock(return_value=False)
    return r


def json_response(data):
    r = text_response("")
    r.json.return_value = data
    return r


class FlickrTests(unittest.TestCase):
    def args(self, *argv):
        return dl.parser().parse_args(list(argv) or ["--flickr-query", "quran"])

    def test_page_models_are_parsed(self):
        photo = dl.flickr_from_page(photo_data(), dl.flickr_models(photo_page()))
        self.assertEqual(photo["owner"], "Walters")
        self.assertEqual(photo["description"], "A Maghribi Quran.")
        self.assertIn(("o", "https://live.staticflickr.com/1/123_b_o.jpg", 1555, 1800), photo["sizes"])
        with self.assertRaises(dl.DownloadError):
            dl.flickr_models("<html>no data</html>")

    def test_record_picks_original_and_maps_licence(self):
        photo = dl.flickr_from_page(photo_data(), {})
        record = dl.flickr_record(photo, "quran", self.args("--flickr-query", "quran", "--include-tags"))
        self.assertEqual(record["size_label"], "o")
        self.assertEqual((record["width"], record["height"]), (1555, 1800))
        self.assertEqual(record["license"], "CC0 1.0")
        self.assertEqual(record["license_url"], "https://creativecommons.org/publicdomain/zero/1.0/")
        self.assertEqual(record["description_url"], "https://www.flickr.com/photos/medmss/123/")
        self.assertEqual(record["mime"], "image/jpeg")
        self.assertTrue(dl.filename(record).startswith("flickr-123-Koran-fol-27b-"))

    def test_largest_size_used_when_original_is_withheld(self):
        photo = dl.flickr_from_page(photo_data(original=False), {})
        self.assertEqual(dl.flickr_record(photo, "q", self.args())["size_label"], "l")

    def test_licence_and_dimension_filters(self):
        restricted = dl.flickr_from_page(photo_data(license_id=4), {})
        self.assertIsNone(dl.flickr_record(restricted, "q", self.args()))
        self.assertIsNotNone(dl.flickr_record(restricted, "q", self.args("--flickr-query", "q",
                                                                        "--flickr-license", "4")))
        photo = dl.flickr_from_page(photo_data(), {})
        self.assertIsNone(dl.flickr_record(photo, "q", self.args("--flickr-query", "q", "--min-width", "2000")))

    def test_photo_id_from_url(self):
        self.assertEqual(dl.flickr_photo_id("https://www.flickr.com/photos/medmss/4690325515/"), "4690325515")
        self.assertEqual(dl.flickr_photo_id("4690325515"), "4690325515")
        with self.assertRaises(dl.DownloadError):
            dl.flickr_photo_id("https://example.com/")

    @patch.dict(os.environ, {"FLICKR_API_KEY": ""})
    def test_keyless_search_pages_until_exhausted(self):
        client = dl.Client()
        pages = {1: search_page(["1", "2"]), 2: search_page(["3"], earlier=2), 3: search_page([], earlier=3)}
        try:
            def get(url, params=None, **kwargs):
                if url.endswith("/search/"):
                    self.assertEqual(params["license"], "7,9,10")
                    return text_response(pages[params["page"]])
                return text_response(photo_page(params["id"]))
            client.get = Mock(side_effect=get)
            found = [p["id"] for p, _ in client.flickr_discover(self.args())]
            self.assertEqual(found, ["1", "2", "3"])
        finally:
            client.close()

    @patch.dict(os.environ, {"FLICKR_API_KEY": "secret-key"})
    def test_api_search_is_used_with_a_key(self):
        client = dl.Client()
        api = {"stat": "ok", "photos": {"page": 1, "pages": 1, "photo": [{
            "id": "9", "title": "Mosque", "license": "10", "ownername": "Owner", "owner": "2@N01",
            "pathalias": "", "description": {"_content": "Text"}, "tags": "mosque dome",
            "url_l": "https://live.staticflickr.com/9_l.jpg", "width_l": "1024", "height_l": "768",
            "url_o": "https://live.staticflickr.com/9_o.png", "width_o": "4000", "height_o": "3000"}]}}
        try:
            client.get = Mock(return_value=json_response(api))
            [(photo, _)] = list(client.flickr_discover(self.args()))
            params = client.get.call_args.kwargs["params"]
            self.assertEqual(params["method"], "flickr.photos.search")
            self.assertEqual(params["license"], "7,9,10")
            record = dl.flickr_record(photo, "q", self.args())
            self.assertEqual((record["size_label"], record["mime"]), ("o", "image/png"))
            self.assertEqual(record["license"], "Public Domain Mark 1.0")
            self.assertEqual(record["description_url"], "https://www.flickr.com/photos/2@N01/9/")
        finally:
            client.close()

    @patch.dict(os.environ, {"FLICKR_API_KEY": "secret-key"})
    def test_api_errors_never_echo_the_key(self):
        client = dl.Client()
        try:
            client.get = Mock(side_effect=dl.DownloadError("403 for url ...api_key=secret-key"))
            with self.assertRaises(dl.DownloadError) as caught:
                client.flickr_api("secret-key", "flickr.photos.search")
            self.assertNotIn("secret-key", str(caught.exception))
            client.get = Mock(return_value=json_response({"stat": "fail", "message": "Invalid API Key"}))
            with self.assertRaisesRegex(dl.DownloadError, "Invalid API Key"):
                client.flickr_api("secret-key", "flickr.photos.search")
        finally:
            client.close()

    @patch.dict(os.environ, {"FLICKR_API_KEY": ""})
    def test_run_downloads_and_records_unreadable_photos(self):
        buffer = io.BytesIO()
        Image.new("RGB", (4, 4)).save(buffer, "JPEG")
        client = dl.Client()

        def get(url, params=None, **kwargs):
            if url.endswith("/photo.gne"):
                return text_response(photo_page() if params["id"] == "123" else "<html></html>")
            r = text_response("")
            r.headers = {"Content-Type": "image/jpeg"}
            r.iter_content.return_value = [buffer.getvalue()]
            return r
        try:
            client.get = Mock(side_effect=get)
            with tempfile.TemporaryDirectory() as tmp:
                args = self.args("--flickr-photo", "123", "--flickr-photo", "456", "--count", "2",
                                 "--output", tmp)
                with patch("builtins.print"):
                    self.assertEqual(dl.run(args, client), 1)
                manifest = json.loads(next(Path(tmp).glob("manifest-*.json")).read_text())
                self.assertEqual(manifest["matched"], 1)
                self.assertEqual(manifest["failures"][0]["title"], "Flickr photo 456")
                credit = next(Path(tmp).glob("flickr-123-*.txt")).read_text()
                self.assertIn("Source: https://www.flickr.com/photos/medmss/123/", credit)
                self.assertIn("License: CC0 1.0", credit)
        finally:
            client.close()

    def test_commons_only_options_are_rejected(self):
        with patch("sys.stderr"), self.assertRaises(SystemExit):
            dl.main(["--flickr-query", "q", "--magnus"])


if __name__ == "__main__":
    unittest.main()
