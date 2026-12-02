"""Download the two frontend libraries (marked, DOMPurify) into frontend/vendor/.

The UI has no build step: these files are committed and served by the gateway like the rest of
frontend/. Run this only to (re)create them, for example after changing a version:

    python scripts/vendor_frontend.py

Both files are downloaded before either is written, so a failed run leaves the old files untouched.
The trailing `//# sourceMappingURL=...` comment is removed: the .map files aren't vendored, and the
browser's DevTools would otherwise report a failed source-map load on every page. Exits with code 1
if a download fails or is empty.
"""

import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENDOR_DIR = ROOT / "frontend" / "vendor"
# file in frontend/vendor/ -> source (PROJECT_SPEC.md §2.5). DOMPurify's .mjs is saved as .js, so it is
# served with a JavaScript MIME type (browsers refuse module scripts served as anything else).
LIBRARIES: dict[str, str] = {
    "marked.esm.js": "https://cdn.jsdelivr.net/npm/marked@18.2.1/lib/marked.esm.js",
    "purify.es.js": "https://cdn.jsdelivr.net/npm/dompurify@3.4.18/dist/purify.es.mjs",
}
TIMEOUT_S = 30
SOURCE_MAP_COMMENT = re.compile(rb"\n//# sourceMappingURL=\S*\s*\Z")


class DownloadError(RuntimeError):
    """A library could not be downloaded, or the download was empty."""


def download(url: str) -> bytes:
    """Fetch one file over HTTPS and return its bytes; raises DownloadError on any failure."""
    if not url.startswith("https://"):
        raise DownloadError(f"{url}: only https:// sources are allowed")
    # S310 warns about file:// and custom schemes; only https:// gets this far
    request = urllib.request.Request(url, headers={"User-Agent": "docmind-vendor-frontend"})  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:  # noqa: S310
            data = response.read()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise DownloadError(f"{url}: {exc}") from exc
    if not data.strip():
        raise DownloadError(f"{url}: the download is empty")
    return SOURCE_MAP_COMMENT.sub(b"\n", data)


def vendor(vendor_dir: Path = VENDOR_DIR) -> dict[str, int]:
    """Download every library, then write them all into vendor_dir; returns {file name: size in bytes}."""
    downloads = {name: download(url) for name, url in LIBRARIES.items()}
    vendor_dir.mkdir(parents=True, exist_ok=True)
    for name, data in downloads.items():
        target = vendor_dir / name
        partial = target.with_name(target.name + ".part")
        partial.write_bytes(data)
        partial.replace(target)  # never leave a half-written library behind
    return {name: len(data) for name, data in downloads.items()}


def main() -> int:
    try:
        sizes = vendor()
    except DownloadError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    for name, size in sizes.items():
        print(f"saved frontend/vendor/{name} ({size:,} bytes) from {LIBRARIES[name]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
