"""Regression tests for the hosted OCR asset boundary (no network)."""
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from http.server import ThreadingHTTPServer
from urllib.request import urlopen
from urllib.error import HTTPError

import cloud_server
import ocr_assets


class OCRAssetTests(unittest.TestCase):
    def test_allowlisted_only_and_cache_headers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            asset = root / "engine/dist/tesseract.min.js"
            asset.parent.mkdir(parents=True)
            asset.write_bytes(b"/* fixture OCR */")
            with patch.object(ocr_assets, "ROOT", root), patch.object(ocr_assets, "CACHE", root), patch.object(ocr_assets, "_download") as download:
                http = ThreadingHTTPServer(("127.0.0.1", 0), cloud_server.CloudHandler)
                thread = threading.Thread(target=http.serve_forever, daemon=True)
                thread.start()
                base = "http://127.0.0.1:" + str(http.server_port)
                try:
                    with urlopen(base + "/ocr-assets/v1/engine/dist/tesseract.min.js", timeout=5) as response:
                        self.assertEqual(response.read(), b"/* fixture OCR */")
                        self.assertIn("immutable", response.headers["Cache-Control"])
                        self.assertIn("javascript", response.headers["Content-Type"])
                    for path in ("/ocr-assets/v1/engine/../../server.py", "/ocr-assets/v1/engine/package.json", "/ocr-assets/v1/unknown/worker.min.js"):
                        with self.assertRaises(HTTPError) as error:
                            urlopen(base + path, timeout=5)
                        self.assertEqual(error.exception.code, 404)
                    download.assert_not_called()
                finally:
                    http.shutdown()
                    http.server_close()
                    thread.join(timeout=2)
