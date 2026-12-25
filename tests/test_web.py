"""Fast tests for the static web build. No browser and no network."""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import inspect
import json
import re
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def build():
    return load_module("web_build", ROOT / "web" / "build.py")


@pytest.fixture(scope="module")
def boot():
    return load_module("web_boot", ROOT / "web" / "boot.py")


def test_app_zip_is_deterministic_and_clean(build):
    first = build.app_zip_bytes(ROOT)
    second = build.app_zip_bytes(ROOT)
    assert first == second and len(first) > 1000
    with zipfile.ZipFile(build.io.BytesIO(first)) as archive:
        names = archive.namelist()
        assert names == sorted(names)
        assert all("__pycache__" not in name for name in names)
        assert not any(name.startswith("haascam/static/") for name in names)
        assert "haascam/api.py" in names
        assert "samples/mounting_plate.step" in names
        for info in archive.infolist():
            assert info.date_time == build.ZIP_DATE


def test_index_has_no_absolute_static_urls_and_build_inserts_files(build):
    index = (ROOT / "haascam" / "static" / "index.html").read_text(encoding="utf-8")
    assert not re.search(r"(?<![.\w])/static/", index)
    assert 'href="./static/css/app.css"' in index
    assert 'src="./static/js/main.js"' in index
    assert '"./static/vendor/three/three.module.js"' in index

    built = build.build_index(index)
    assert built.index("pages.css") < built.index(build.IMPORTMAP_MARKER)
    assert built.index("bridge.js") < built.index('src="./static/js/main.js"')
    assert built.index(build.NOTICE_TEXT) > built.index(build.HEADER_END_MARKER)
    assert 'href="notices.html"' in built

    with pytest.raises(build.BuildError):
        build.build_index("<html><head></head><body></body></html>")
    with pytest.raises(build.BuildError):
        build.build_index('<html><head><script type="importmap">{}</script></head><body></body></html>')


def test_build_index_adds_link_preview_metadata(build):
    template = (ROOT / "haascam" / "static" / "index.html").read_text(encoding="utf-8")
    assert 'name="description"' not in template
    assert "og:title" not in template
    built = build.build_index(template)
    for tag in (
        '<meta name="description" content="Turn a STEP file into G-code for a Haas Desktop Mill. '
        'Runs in your browser; files are not uploaded.">',
        '<meta property="og:title" content="Haas Desktop Mill CAM">',
        '<meta property="og:description" content="Turn a STEP file into G-code for a Haas Desktop Mill. '
        'Runs in your browser; files are not uploaded.">',
        '<meta property="og:type" content="website">',
        '<meta property="og:url" content="https://kartbala07.github.io/HaasDesktopCAM/">',
    ):
        assert built.count(tag) == 1
    assert built.index('<meta property="og:title"') < built.index(build.HEAD_END_MARKER)

    missing_head = (
        f"<html><head>{build.IMPORTMAP_MARKER}</script>"
        f"<body>{build.HEADER_END_MARKER}</body></html>"
    )
    with pytest.raises(build.BuildError, match="</head>"):
        build.build_index(missing_head)


def test_lock_entries_are_pinned(build):
    lock = build.load_lock()
    files = lock["files"]
    assert len(files) >= 20
    paths = set()
    for entry in files:
        assert entry["path"].startswith("pyodide/")
        assert entry["url"].startswith("https://")
        assert isinstance(entry["size"], int) and entry["size"] > 0
        assert re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])
        assert entry["path"] not in paths
        paths.add(entry["path"])
    names = {Path(entry["path"]).name for entry in files}
    for needed in (
        "pyodide.mjs",
        "pyodide.asm.mjs",
        "pyodide.asm.wasm",
        "python_stdlib.zip",
        "pyodide-lock.json",
        "python_multipart-0.0.37-py3-none-any.whl",
    ):
        assert needed in names
    assert any(name.startswith("cadquery_ocp_novtk_ocp_wasm-") for name in names)


def test_load_lock_accepts_repo_lock_and_rejects_bad_entries(build, tmp_path):
    lock = build.load_lock(ROOT / "web" / "lock.json")
    assert lock["files"]

    def write_variant(name: str, mutate) -> Path:
        data = json.loads((ROOT / "web" / "lock.json").read_text(encoding="utf-8"))
        mutate(data["files"][0])
        path = tmp_path / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    missing = write_variant("missing-sha.json", lambda entry: entry.pop("sha256"))
    with pytest.raises(build.BuildError):
        build.load_lock(missing)

    bad = write_variant("bad-sha.json", lambda entry: entry.update(sha256="not-a-sha256"))
    with pytest.raises(build.BuildError):
        build.load_lock(bad)

    insecure = write_variant(
        "http-url.json", lambda entry: entry.update(url="http://example.com/pyodide.mjs")
    )
    with pytest.raises(build.BuildError):
        build.load_lock(insecure)


def test_out_refuses_a_folder_with_other_files(build, tmp_path):
    out = tmp_path / "not-a-site"
    out.mkdir()
    keep = out / "keep.txt"
    keep.write_text("keep me", encoding="utf-8")
    with pytest.raises(build.BuildError):
        build.build_site(out)
    assert keep.read_text(encoding="utf-8") == "keep me"


def test_web_ai_reports_unavailable(boot):
    ai = boot._make_ai()
    assert asyncio.run(ai.availability()) == (False, boot.WEB_AI_DETAIL)


def _anthropic_attributes(source: str) -> set[str]:
    tree = ast.parse(source)
    names: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "anthropic"
        ):
            names.add(node.attr)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == "anthropic"
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)
        ):
            names.add(node.args[1].value)
    return names


def test_anthropic_stub_has_every_attribute_used_by_client(boot):
    client_source = (ROOT / "haascam" / "agents" / "client.py").read_text(encoding="utf-8")
    used = _anthropic_attributes(client_source)
    assert "AuthenticationError" in used and "AsyncAnthropic" in used and "transform_schema" in used

    stub = boot.build_anthropic_stub()
    for name in sorted(used | set(boot.ANTHROPIC_NAMES)):
        assert hasattr(stub, name), f"anthropic stub is missing {name}"
    for name in ("AuthenticationError", "PermissionDeniedError", "NotFoundError", "RateLimitError",
                 "APIStatusError", "APITimeoutError", "APIConnectionError", "CredentialsError",
                 "WorkloadIdentityError"):
        assert issubclass(getattr(stub, name), Exception)
    assert boot.WEB_AI_DETAIL == (
        "The web version uses fixed rules only. To use Claude, run the app on your own computer."
    )
    assert inspect.iscoroutinefunction(boot.start)
    assert inspect.iscoroutinefunction(boot.handle)
    params = list(inspect.signature(boot.handle).parameters)
    assert params == ["method", "path", "headers", "body_bytes"]


def test_to_thread_awaits_save_before_running_func(boot, monkeypatch):
    events: list[str] = []

    def work(value: int) -> int:
        events.append("work")
        return value + 1

    async def save() -> None:
        await asyncio.sleep(0)
        events.append("save")

    monkeypatch.setattr(boot, "save_now", save, raising=False)
    assert asyncio.run(boot._to_thread(work, 41)) == 42
    assert events == ["save", "work"]

    events.clear()
    monkeypatch.delattr(boot, "save_now", raising=False)
    assert asyncio.run(boot._to_thread(work, 1)) == 2
    assert events == ["work"]
