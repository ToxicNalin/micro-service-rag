"""Step 6.1: scripts/vendor_frontend.py and the static frontend's rules (CSP-safe HTML, local imports)."""

import importlib.util
import io
import re
import urllib.error
from html.parser import HTMLParser
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend"
JS_FILES = sorted((FRONTEND / "js").glob("*.js"))


def _load_vendor_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("vendor_frontend", ROOT / "scripts" / "vendor_frontend.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


vendor_frontend = _load_vendor_script()
LIBRARY_BODY = b"export { x as default };\n"


@pytest.fixture
def cdn(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Replace urlopen: each library URL serves a small module (or raises), and every request is recorded."""
    files: dict[str, bytes | Exception] = {
        url: LIBRARY_BODY + b"//# sourceMappingURL=lib.js.map\n" for url in vendor_frontend.LIBRARIES.values()
    }
    requested: list[tuple[str, str | None, float]] = []

    def fake_urlopen(request: object, timeout: float) -> io.BytesIO:
        url = request.full_url  # type: ignore[attr-defined]
        requested.append((url, request.get_header("User-agent"), timeout))  # type: ignore[attr-defined]
        body = files[url]
        if isinstance(body, Exception):
            raise body
        return io.BytesIO(body)

    monkeypatch.setattr(vendor_frontend.urllib.request, "urlopen", fake_urlopen)
    return SimpleNamespace(files=files, requested=requested)


# ---------- scripts/vendor_frontend.py ----------


def test_libraries_are_the_pinned_versions_from_the_spec() -> None:
    assert vendor_frontend.LIBRARIES == {
        "marked.esm.js": "https://cdn.jsdelivr.net/npm/marked@18.2.1/lib/marked.esm.js",
        "purify.es.js": "https://cdn.jsdelivr.net/npm/dompurify@3.4.18/dist/purify.es.mjs",
    }


def test_vendor_downloads_both_files(tmp_path: Path, cdn: SimpleNamespace) -> None:
    target = tmp_path / "vendor"  # created on demand
    sizes = vendor_frontend.vendor(target)
    assert sorted(p.name for p in target.iterdir()) == ["marked.esm.js", "purify.es.js"]  # no .part leftovers
    for name in ("marked.esm.js", "purify.es.js"):
        assert (target / name).read_bytes() == LIBRARY_BODY  # the source-map comment is gone
        assert sizes[name] == len(LIBRARY_BODY)
    assert [url for url, _, _ in cdn.requested] == list(vendor_frontend.LIBRARIES.values())
    assert all(agent and timeout == vendor_frontend.TIMEOUT_S for _, agent, timeout in cdn.requested)


def test_only_a_trailing_source_map_comment_is_removed(tmp_path: Path, cdn: SimpleNamespace) -> None:
    body = b'const s = "//# sourceMappingURL=keep.map";\nexport { s };\n'
    cdn.files[vendor_frontend.LIBRARIES["marked.esm.js"]] = body
    vendor_frontend.vendor(tmp_path)
    assert (tmp_path / "marked.esm.js").read_bytes() == body


@pytest.mark.parametrize("empty", [b"", b"  \n\t\n"])
def test_an_empty_download_fails_and_changes_nothing(
    tmp_path: Path, cdn: SimpleNamespace, empty: bytes
) -> None:
    (tmp_path / "marked.esm.js").write_bytes(b"old marked")
    cdn.files[vendor_frontend.LIBRARIES["purify.es.js"]] = empty  # the second download is empty
    with pytest.raises(vendor_frontend.DownloadError, match="empty"):
        vendor_frontend.vendor(tmp_path)
    # nothing is written until both downloads succeed
    assert (tmp_path / "marked.esm.js").read_bytes() == b"old marked"
    assert not (tmp_path / "purify.es.js").exists()


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.HTTPError("https://cdn.example/x", 404, "Not Found", None, None),  # type: ignore[arg-type]
        urllib.error.URLError("no route to host"),
        TimeoutError("timed out"),
    ],
)
def test_a_failed_download_raises(tmp_path: Path, cdn: SimpleNamespace, error: Exception) -> None:
    cdn.files[vendor_frontend.LIBRARIES["marked.esm.js"]] = error
    with pytest.raises(vendor_frontend.DownloadError):
        vendor_frontend.vendor(tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_main_reports_a_failure_with_exit_code_1(
    cdn: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    cdn.files[vendor_frontend.LIBRARIES["marked.esm.js"]] = urllib.error.URLError("offline")
    assert vendor_frontend.main() == 1  # fails before writing, so the real frontend/vendor is untouched
    assert "error:" in capsys.readouterr().err


def test_only_https_sources_are_fetched(cdn: SimpleNamespace) -> None:
    with pytest.raises(vendor_frontend.DownloadError, match="https"):
        vendor_frontend.download("http://cdn.jsdelivr.net/npm/marked@18.2.1/lib/marked.esm.js")
    assert cdn.requested == []


def test_the_vendored_files_are_committed() -> None:
    marked = (FRONTEND / "vendor" / "marked.esm.js").read_text(encoding="utf-8")
    purify = (FRONTEND / "vendor" / "purify.es.js").read_text(encoding="utf-8")
    assert "marked v18.2.1" in marked and "as marked" in marked
    assert "DOMPurify 3.4.18" in purify and "export { purify_default as default }" in purify
    assert "sourceMappingURL" not in marked + purify


# ---------- frontend/index.html ----------


class _Page(HTMLParser):
    """Collects every tag with its attributes, and each <script>'s attributes and body."""

    def __init__(self) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.scripts: list[dict] = []
        self._script: dict | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))
        if tag == "script":
            self._script = {"attrs": dict(attrs), "body": ""}
            self.scripts.append(self._script)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._script = None

    def handle_data(self, data: str) -> None:
        if self._script is not None:
            self._script["body"] += data


@pytest.fixture(scope="module")
def page() -> _Page:
    parser = _Page()
    parser.feed((FRONTEND / "index.html").read_text(encoding="utf-8"))
    return parser


def test_index_loads_app_js_as_its_only_script(page: _Page) -> None:
    # the CSP is script-src 'self': an inline script would be blocked
    assert [(s["attrs"].get("src"), s["attrs"].get("type"), s["body"].strip()) for s in page.scripts] == [
        ("js/app.js", "module", "")
    ]


def test_index_has_no_inline_event_handlers_or_javascript_urls(page: _Page) -> None:
    for tag, attrs in page.tags:
        assert not [name for name in attrs if name.startswith("on")], f"<{tag}> has an inline handler"
        for name in ("href", "src", "action", "formaction"):
            assert not (attrs.get(name) or "").strip().lower().startswith("javascript:"), f"<{tag} {name}>"


def test_index_has_both_views(page: _Page) -> None:
    ids = {attrs.get("id") for _, attrs in page.tags}
    assert {"auth-view", "app-view", "login-form", "register-form", "messages", "chat-form", "toasts"} <= ids
    hidden = {attrs.get("id") for _, attrs in page.tags if "hidden" in attrs}
    assert {"auth-view", "app-view"} <= hidden  # app.js decides which one to show


def test_index_assets_are_local_files(page: _Page) -> None:
    for tag, attrs in page.tags:
        for name in ("href", "src"):
            value = attrs.get(name)
            if tag == "a" or not value or value.startswith("data:"):
                continue
            assert not re.match(r"^([a-z]+:)?//", value), f"<{tag} {name}={value}> is not same-origin"
            assert (FRONTEND / value).is_file(), f"<{tag} {name}={value}> does not exist"


def test_forms_post_so_a_password_never_lands_in_the_url(page: _Page) -> None:
    forms = [attrs for tag, attrs in page.tags if tag == "form"]
    assert forms and all(attrs.get("method") == "post" for attrs in forms)


# ---------- frontend/js ----------

_IMPORT = re.compile(r"""(?:\bfrom\s*|\bimport\s*\(?\s*)["']([^"']+)["']""")


@pytest.mark.parametrize("js", JS_FILES, ids=lambda p: p.name)
def test_js_imports_are_relative_and_exist(js: Path) -> None:
    for spec in _IMPORT.findall(js.read_text(encoding="utf-8")):
        assert spec.startswith(("./", "../")), f"{js.name} imports {spec!r} (only local files are allowed)"
        assert (js.parent / spec).resolve().is_file(), f"{js.name} imports a missing file {spec!r}"


def test_ui_imports_the_vendored_libraries_as_specified() -> None:
    ui = (FRONTEND / "js" / "ui.js").read_text(encoding="utf-8")
    assert 'import { marked } from "../vendor/marked.esm.js";' in ui
    assert 'import DOMPurify from "../vendor/purify.es.js";' in ui


@pytest.mark.parametrize("js", JS_FILES, ids=lambda p: p.name)
def test_js_never_uses_web_storage(js: Path) -> None:
    # the access token lives in memory only (§1.4 A); the refresh token is an httpOnly cookie
    assert not re.search(r"\b(?:local|session)Storage\s*[.\[]", js.read_text(encoding="utf-8"))


def test_the_spec_functions_are_exported() -> None:
    exported = {
        js.name: set(
            re.findall(r"export\s+(?:async\s+)?(?:function|const|class)\s+(\w+|\$\$?)", js.read_text("utf-8"))
        )
        for js in JS_FILES
    }
    assert {"$", "$$", "esc", "renderMarkdown", "toast", "formatBytes", "formatDate"} <= exported["ui.js"]
    assert {
        "setAccessToken", "getAccessToken", "refreshAccessToken", "apiFetch", "apiJson",
        "streamChat", "parseSSEBlock", "ApiError",
    } <= exported["api.js"]  # fmt: skip
    assert {
        "showLogin", "showRegister", "login", "register", "logout", "restoreSession", "getCurrentUser",
    } <= exported["auth.js"]  # fmt: skip
    assert {
        "loadDocuments", "renderDocuments", "uploadFiles", "trackJob", "deleteDocument", "selectedDocIds",
    } <= exported["documents.js"]  # fmt: skip
    assert {
        "loadSessions", "renderSessions", "openSession", "newSession", "deleteSession", "currentSessionId",
    } <= exported["sessions.js"]  # fmt: skip
    assert {
        "sendMessage", "renderUserMessage", "createBotMessage", "handleEvent", "renderSources", "renderDone",
        "stopGeneration",
    } <= exported["chat.js"]  # fmt: skip
    assert {
        "loadUsers", "renderUsers", "createUser", "updateUser", "deactivateUser", "clearCache",
    } <= exported["admin.js"]  # fmt: skip
    assert {"boot", "showApp", "showAuth"} <= exported["app.js"]


def test_every_id_the_js_looks_up_exists_in_index(page: _Page) -> None:
    # $("#login-form") on a missing id returns null and fails only at run time, in the browser
    ids = {attrs.get("id") for _, attrs in page.tags}
    for js in JS_FILES:
        wanted = set(re.findall(r"""\$\$?\(\s*["']#([\w-]+)""", js.read_text(encoding="utf-8")))
        assert wanted <= ids, f"{js.name} looks up missing ids: {sorted(wanted - ids)}"
