"""Pinned, same-origin browser OCR assets; no images leave the browser."""
from pathlib import Path
import io
import os
import tarfile
import threading
import urllib.request

ROOT = Path(__file__).resolve().parent
URL_PREFIX = "/ocr-assets/v1/"
CACHE = ROOT / ".ocr-assets"
PACKAGES = {
    "engine": ("tesseract.js", "5.1.1", ("dist/tesseract.min.js", "dist/worker.min.js")),
    "core": ("tesseract.js-core", "5.1.1", tuple(
        "tesseract-core" + variant + suffix
        for variant in ("", "-simd", "-lstm", "-simd-lstm")
        for suffix in (".wasm.js", ".wasm"))),
    "lang": ("@tesseract.js-data/eng", "1.0.0", ("4.0.0_best_int/eng.traineddata.gz",)),
}
LOCK = threading.Lock()

def _cached(group, name):
    package, _, _ = PACKAGES[group]
    local = ROOT / "node_modules" / package / name
    return local if local.is_file() else CACHE / group / name

def _download(group):
    package, version, names = PACKAGES[group]
    short = package.split("/")[-1]
    url = f"https://registry.npmjs.org/{package}/-/{short}-{version}.tgz"
    with urllib.request.urlopen(url, timeout=25) as response:
        blob = response.read(64 * 1024 * 1024 + 1)
    if len(blob) > 64 * 1024 * 1024:
        raise ValueError("OCR package exceeds size limit")
    try:
        archive = tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz")
    except tarfile.TarError as exc:
        raise ValueError("Invalid OCR package archive") from exc
    with archive:
        for name in names:
            try:
                entry = archive.getmember("package/" + name)
            except KeyError:
                # The .wasm.js builds embed WASM; some distributions omit
                # separate binaries. The JS and language files are mandatory.
                if name.endswith(".wasm"):
                    continue
                raise ValueError("Required OCR asset missing from pinned package")
            if not entry.isfile() or entry.size > 32 * 1024 * 1024:
                raise ValueError("Invalid OCR package asset")
            target = CACHE / group / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(entry) as source:
                raw = source.read()
            temp = target.with_suffix(target.suffix + ".tmp")
            temp.write_bytes(raw)
            os.replace(temp, target)

def get_asset(path):
    if not path.startswith(URL_PREFIX):
        raise KeyError(path)
    group, sep, name = path[len(URL_PREFIX):].partition("/")
    if not sep or group not in PACKAGES or name not in PACKAGES[group][2]:
        raise KeyError(path)
    with LOCK:
        asset = _cached(group, name)
        if not asset.is_file():
            _download(group)
            asset = _cached(group, name)
        if not asset.is_file():
            raise KeyError(path)
    kind = "application/javascript; charset=utf-8" if name.endswith(".js") else ("application/wasm" if name.endswith(".wasm") else "application/octet-stream")
    return asset, kind

def prepare():
    for group, (_, _, names) in PACKAGES.items():
        for name in names:
            if not name.endswith(".wasm"):
                get_asset(URL_PREFIX + group + "/" + name)
    print("Pinned OCR assets ready", flush=True)

if __name__ == "__main__":
    prepare()
