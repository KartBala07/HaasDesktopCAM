"""Fast tests for the static web build. No browser and no network."""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import inspect
import json
import re
import shutil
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

    version = "a1b2c3d4e5f6"
    prefix = f"v/{version}/"
    built = build.build_index(index, version)
    assert built.index(f"{prefix}pages.css") < built.index(build.IMPORTMAP_MARKER)
    assert built.index(f"{prefix}bridge.js") < built.index(f'src="{prefix}static/js/main.js"')
    assert built.index(build.NOTICE_TEXT) > built.index(build.HEADER_END_MARKER)
    assert 'href="notices.html"' in built
    assert f'data-web-version="{version}"' in built
    for expected in (
        f'href="{prefix}pages.css"',
        f'src="{prefix}bridge.js"',
        f'href="{prefix}static/css/app.css"',
        f'src="{prefix}static/js/main.js"',
        f'"./{prefix}static/vendor/three/three.module.js"',
    ):
        assert expected in built
    assert '"./static/' not in built and '"./pages.css"' not in built and '"./bridge.js"' not in built

    with pytest.raises(build.BuildError):
        build.build_index("<html><head></head><body></body></html>", version)
    with pytest.raises(build.BuildError):
        build.build_index(
            '<html><head><script type="importmap">{}</script></head><body></body></html>', version
        )


def test_build_index_adds_link_preview_metadata(build):
    template = (ROOT / "haascam" / "static" / "index.html").read_text(encoding="utf-8")
    assert 'name="description"' not in template
    assert "og:title" not in template
    built = build.build_index(template, "a1b2c3d4e5f6")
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
        build.build_index(missing_head, "a1b2c3d4e5f6")


@pytest.fixture(scope="module")
def site(build, tmp_path_factory):
    out = tmp_path_factory.mktemp("web-site") / "site"
    return build.build_site(out)


def test_root_has_only_page_shell_and_pyodide(build, site):
    out = site["out"]
    version = site["version"]
    assert {p.name for p in out.iterdir()} == {
        "index.html",
        "notices.html",
        ".nojekyll",
        "pyodide",
        "v",
        "version.json",
    }
    assert [p.name for p in (out / "v").iterdir()] == [version]
    version_dir = out / "v" / version
    for name in ("bridge.js", "pages.css", "worker.js", "boot.py", "app.zip", "web-manifest.json"):
        assert (version_dir / name).is_file(), name
    assert (version_dir / "static" / "css" / "app.css").is_file()
    assert (version_dir / "static" / "js" / "main.js").is_file()
    assert not (version_dir / "pyodide").exists()
    for old in ("static", "bridge.js", "pages.css", "worker.js", "boot.py", "app.zip", "web-manifest.json"):
        assert not (out / old).exists(), old
    assert (out / "pyodide" / "pyodide.mjs").is_file()
    assert (out / "pyodide" / "pyodide.asm.wasm").is_file()
    assert not (out / "pyodide" / "version.json").exists()


def test_every_local_link_in_index_exists_and_is_versioned(build, site):
    out = site["out"]
    version = site["version"]
    prefix = f"v/{version}/"
    page = (out / "index.html").read_text(encoding="utf-8")
    refs = re.findall(r'(?:href|src)="([^"]+)"', page)
    local = []
    for ref in refs:
        if ref.startswith(("data:", "http://", "https://", "//", "#", "mailto:")):
            continue
        path = ref.split("#")[0].split("?")[0]
        if not path:
            continue
        assert not path.startswith("/"), f"absolute link in index.html: {ref}"
        local.append(path)
        assert (out / path).resolve().is_file(), f"index.html link {ref} does not exist in the site"
    for expected in (
        f"{prefix}pages.css",
        f"{prefix}bridge.js",
        f"{prefix}static/css/app.css",
        f"{prefix}static/css/panels.css",
        f"{prefix}static/js/main.js",
        "notices.html",
    ):
        assert expected in local
    for path in local:
        assert path == "notices.html" or path.startswith(prefix), path
    map_match = re.search(r'<script type="importmap">\s*(\{.*?\})\s*</script>', page, flags=re.S)
    assert map_match, "import map is missing"
    imports = json.loads(map_match.group(1))["imports"]
    assert imports
    for target in imports.values():
        assert not target.startswith("/"), target
        assert target.startswith(("./", "../", "http://", "https://")) or target.startswith(prefix), target
        local_target = target[2:] if target.startswith("./") else target
        assert local_target.startswith(prefix), target
        assert (out / local_target).resolve().is_file(), target


def test_fonts_are_in_the_built_site_and_in_notices(site):
    out = site["out"]
    version = site["version"]
    fonts = out / "v" / version / "static" / "fonts"
    for name in (
        "archivo-var.woff2",
        "geist-var.woff2",
        "geist-mono-var.woff2",
        "OFL-Archivo.txt",
        "OFL-Geist.txt",
        "OFL-GeistMono.txt",
    ):
        assert (fonts / name).is_file(), name
    notices = (out / "notices.html").read_text(encoding="utf-8")
    for name, source in (
        ("Archivo", "https://github.com/Omnibus-Type/Archivo"),
        ("Geist", "https://github.com/vercel/geist-font"),
        ("Geist Mono", "https://github.com/vercel/geist-font"),
    ):
        assert name in notices
        assert source in notices
    assert notices.count("OFL-1.1") >= 3
    css = (out / "v" / version / "static" / "css" / "app.css").read_text(encoding="utf-8")
    for face in ("../fonts/archivo-var.woff2", "../fonts/geist-var.woff2", "../fonts/geist-mono-var.woff2"):
        assert face in css


def test_notices_page_styles_are_versioned_and_exist(site):
    out = site["out"]
    version = site["version"]
    page = (out / "notices.html").read_text(encoding="utf-8")
    assert f'href="v/{version}/pages.css"' in page
    assert f'href="v/{version}/static/css/app.css"' in page
    for ref in re.findall(r'href="([^"]+)"', page):
        if ref.startswith(("http://", "https://", "data:", "#")):
            continue
        path = ref.split("#")[0].split("?")[0]
        if not path:
            continue
        assert not path.startswith("/"), ref
        assert (out / path).resolve().exists(), f"notices.html link {ref} does not exist"


def test_version_json_matches_page_and_is_deterministic(build, site, tmp_path):
    out = site["out"]
    version = site["version"]
    assert re.fullmatch(r"[0-9a-f]{12}", version)
    assert json.loads((out / "version.json").read_text(encoding="utf-8")) == {"version": version}
    page = (out / "index.html").read_text(encoding="utf-8")
    assert f'data-web-version="{version}"' in page
    assert [p.name for p in (out / "v").iterdir()] == [version]

    second_out = tmp_path / "second"
    second = build.build_site(second_out)
    assert second["version"] == version
    assert json.loads((second_out / "version.json").read_text(encoding="utf-8")) == {
        "version": version
    }

    changed_root = tmp_path / "changed-root"
    shutil.copytree(
        ROOT / "haascam",
        changed_root / "haascam",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"),
    )
    css = changed_root / "haascam" / "static" / "css" / "app.css"
    css.write_bytes(css.read_bytes() + b"\n/* one static file changed */\n")
    changed_out = tmp_path / "changed-site"
    changed = build.build_site(changed_out, root=changed_root)
    assert changed["version"] != version
    assert json.loads((changed_out / "version.json").read_text(encoding="utf-8")) == {
        "version": changed["version"]
    }
    changed_page = (changed_out / "index.html").read_text(encoding="utf-8")
    assert f'data-web-version="{changed["version"]}"' in changed_page
    assert (changed_out / "v" / changed["version"] / "static" / "css" / "app.css").is_file()


def test_bridge_and_worker_use_their_own_urls_and_check_updates():
    bridge = (ROOT / "web" / "bridge.js").read_text(encoding="utf-8")
    assert "document.currentScript" in bridge
    assert 'new URL("worker.js", BRIDGE_URL)' in bridge
    assert 'new URL("web-manifest.json", BRIDGE_URL)' in bridge
    assert 'new URL("version.json", SITE_URL)' in bridge
    assert 'cache: "no-store"' in bridge
    assert 'cache: "reload"' in bridge
    assert "sessionStorage" in bridge
    worker = (ROOT / "web" / "worker.js").read_text(encoding="utf-8")
    assert 'new URL("../../pyodide/", self.location.href)' in worker
    assert 'new URL("web-manifest.json", base)' in worker
    assert 'new URL("app.zip", base)' in worker
    assert 'new URL("boot.py", base)' in worker
    assert 'new URL("pyodide/' not in worker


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
