"""Build the static web version into a folder (site/ by default).

Standard library only. Downloads are pinned in web/lock.json (URL, size, sha256) and cached
in web/.cache/; every cached or downloaded file is checked against the lock.

    uv run python web/build.py [--out site]
"""

from __future__ import annotations

import argparse
import email
import hashlib
import html
import io
import json
import re
import shutil
import sys
import urllib.request
import zipfile
from pathlib import Path

WEB_DIR = Path(__file__).resolve().parent
ROOT = WEB_DIR.parent
LOCK_PATH = WEB_DIR / "lock.json"
CACHE_DIR = WEB_DIR / ".cache"

ZIP_DATE = (2026, 1, 1, 0, 0, 0)
IMPORTMAP_MARKER = '<script type="importmap">'
HEADER_END_MARKER = "</header>"
HEAD_END_MARKER = "</head>"
VERSION_LENGTH = 12
PLACEHOLDER_VERSION = "0" * VERSION_LENGTH
PAGE_TITLE = "Haas Desktop Mill CAM"
PAGE_DESCRIPTION = (
    "Turn a STEP file into G-code for a Haas Desktop Mill. "
    "Runs in your browser; files are not uploaded."
)
PAGE_URL = "https://kartbala07.github.io/HaasDesktopCAM/"
NOTICE_TEXT = (
    "Web version: runs in this browser, files are not uploaded. "
    "Rules only, no AI. Dry run every program before cutting. "
    "Independent tool. Not affiliated with or endorsed by Haas Automation, Inc."
)
THEME_SCRIPT = (
    "  <script>\n"
    "    (function () {\n"
    '      var theme = "dark";\n'
    "      try {\n"
    '        var saved = localStorage.getItem("haascam.theme");\n'
    '        if (saved === "light" || saved === "dark") theme = saved;\n'
    "      } catch (err) {}\n"
    '      document.documentElement.dataset.theme = theme;\n'
    "      var meta = document.querySelector('meta[name=\"color-scheme\"]');\n"
    '      if (meta) meta.setAttribute("content", theme);\n'
    "    })();\n"
    "  </script>\n"
)


class BuildError(Exception):
    """A problem building the site; the message says what to fix."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_lock(path: Path = LOCK_PATH) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise BuildError(f"Cannot read {path}: {exc}") from exc
    except ValueError as exc:
        raise BuildError(f"{path} is not valid JSON: {exc}") from exc
    files = data.get("files")
    if not isinstance(files, list) or not files:
        raise BuildError(f"{path} has no files list.")
    seen_paths = set()
    for i, entry in enumerate(files):
        if not isinstance(entry, dict):
            raise BuildError(f"{path}: entry {i} is not an object.")
        for key in ("path", "url", "size", "sha256"):
            if key not in entry or entry[key] in ("", None):
                raise BuildError(f"{path}: entry {i} has no {key}.")
        if not isinstance(entry["size"], int) or entry["size"] <= 0:
            raise BuildError(f"{path}: entry {i} has a bad size.")
        if not re.fullmatch(r"[0-9a-f]{64}", str(entry["sha256"])):
            raise BuildError(f"{path}: entry {i} has a bad sha256.")
        if not str(entry["url"]).startswith("https://"):
            raise BuildError(f"{path}: entry {i} url is not https.")
        if entry["path"] in seen_paths:
            raise BuildError(f"{path}: duplicate path {entry['path']}.")
        seen_paths.add(entry["path"])
    return data


def _download(url: str, dest: Path, size: int, sha256: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    temp = dest.with_name(dest.name + ".part")
    request = urllib.request.Request(url, headers={"User-Agent": "haascam-build/1"})
    digest = hashlib.sha256()
    total = 0
    try:
        with urllib.request.urlopen(request, timeout=180) as response, temp.open("wb") as out:
            while True:
                chunk = response.read(1 << 20)
                if not chunk:
                    break
                total += len(chunk)
                if total > size:
                    raise BuildError(f"{url} is larger than the pinned size.")
                digest.update(chunk)
                out.write(chunk)
        if total != size:
            raise BuildError(f"{url}: got {total} bytes, expected {size}.")
        if digest.hexdigest() != sha256:
            raise BuildError(f"{url}: sha256 does not match the lock.")
        temp.replace(dest)
    except OSError as exc:
        raise BuildError(f"Cannot download {url}: {exc}") from exc
    finally:
        if temp.exists():
            temp.unlink()


def ensure_cached(entry: dict, cache_dir: Path = CACHE_DIR) -> Path:
    """Return the cached copy of one locked file, verifying size and sha256 every time."""
    dest = Path(cache_dir) / entry["path"]
    if dest.exists():
        if dest.stat().st_size == entry["size"] and sha256_file(dest) == entry["sha256"]:
            return dest
        dest.unlink()
    _download(entry["url"], dest, entry["size"], entry["sha256"])
    if dest.stat().st_size != entry["size"] or sha256_file(dest) != entry["sha256"]:
        raise BuildError(f"Cached file {dest} does not match the lock after download.")
    return dest


def app_zip_bytes(root: Path = ROOT) -> bytes:
    """Deterministic zip of the haascam package (no static, no __pycache__) plus samples."""
    root = Path(root)
    files: list[tuple[str, Path]] = []
    package = root / "haascam"
    if not package.is_dir():
        raise BuildError(f"Missing package folder {package}.")
    for path in sorted(package.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(package)
        if rel.parts and rel.parts[0] == "static":
            continue
        if "__pycache__" in rel.parts or path.suffix == ".pyc" or path.name == ".DS_Store":
            continue
        files.append((f"haascam/{rel.as_posix()}", path))
    samples = root / "samples"
    if samples.is_dir():
        for path in sorted(samples.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(samples)
            if "__pycache__" in rel.parts or path.name == ".DS_Store" or rel.parts[0].startswith("."):
                continue
            files.append((f"samples/{rel.as_posix()}", path))
    if not files:
        raise BuildError("No app files found to zip.")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for arcname, source in sorted(files, key=lambda item: item[0]):
            info = zipfile.ZipInfo(arcname, date_time=ZIP_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, source.read_bytes())
    return buffer.getvalue()


def static_files(static_dir: Path) -> dict[str, bytes]:
    """Every file under the static folder, keyed by its site-relative path."""
    static_dir = Path(static_dir)
    files: dict[str, bytes] = {}
    for path in sorted(static_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(static_dir)
        if "__pycache__" in rel.parts or path.suffix == ".pyc" or path.name == ".DS_Store":
            continue
        files[f"static/{rel.as_posix()}"] = path.read_bytes()
    return files


def compute_version(files: dict[str, bytes]) -> str:
    """First 12 hex of sha256 over the sorted (relative path, bytes) of the app files."""
    digest = hashlib.sha256()
    for rel in sorted(files):
        data = files[rel]
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()[:VERSION_LENGTH]


def build_index(template: str, version: str) -> str:
    """Put pages.css and bridge.js before the app module, the notice under the header,
    the link-preview metadata at the end of the head and every app file under v/<version>/."""
    tag = re.search(r"<html\b[^>]*>", template, flags=re.IGNORECASE)
    if not tag:
        raise BuildError("haascam/static/index.html has no <html> tag.")
    html_tag = tag.group(0)
    if "data-web-version" not in html_tag:
        if html_tag.endswith("/>"):
            new_tag = html_tag[:-2] + f' data-web-version="{version}"/>'
        else:
            new_tag = html_tag[:-1] + f' data-web-version="{version}">'
        template = template[: tag.start()] + new_tag + template[tag.end() :]
    if template.count(IMPORTMAP_MARKER) != 1:
        raise BuildError(
            "haascam/static/index.html has no single importmap script tag to insert the web files before."
        )
    if template.count(HEADER_END_MARKER) != 1:
        raise BuildError(
            "haascam/static/index.html has no single </header> to insert the web notice after."
        )
    if template.count(HEAD_END_MARKER) != 1:
        raise BuildError(
            "haascam/static/index.html has no single </head> to insert the link-preview metadata before."
        )
    prefix = f"v/{version}/"
    before, importmap = template.split(IMPORTMAP_MARKER, 1)
    importmap, after = importmap.split("</script>", 1)
    template = (
        before.replace("./static/", f"{prefix}static/")
        + IMPORTMAP_MARKER
        + importmap.replace("./static/", f"./{prefix}static/")
        + "</script>"
        + after.replace("./static/", f"{prefix}static/")
    )
    inserted = template.replace(
        IMPORTMAP_MARKER,
        f'<link rel="stylesheet" href="{prefix}pages.css">\n'
        f'  <script src="{prefix}bridge.js"></script>\n  ' + IMPORTMAP_MARKER,
        1,
    )
    notice = (
        f'<p class="web-notice"><span>{html.escape(NOTICE_TEXT)}</span> '
        '<a href="notices.html">Notices</a></p>'
    )
    inserted = inserted.replace(HEADER_END_MARKER, f"{HEADER_END_MARKER}\n    {notice}", 1)
    description = html.escape(PAGE_DESCRIPTION)
    metadata = (
        f'  <meta name="description" content="{description}">\n'
        f'  <meta property="og:title" content="{html.escape(PAGE_TITLE)}">\n'
        f'  <meta property="og:description" content="{description}">\n'
        '  <meta property="og:type" content="website">\n'
        f'  <meta property="og:url" content="{html.escape(PAGE_URL)}">\n'
    )
    inserted = inserted.replace(HEAD_END_MARKER, f"{metadata}{HEAD_END_MARKER}", 1)
    return inserted


def _wheel_metadata(path: Path) -> dict:
    with zipfile.ZipFile(path) as archive:
        names = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
        if not names:
            raise BuildError(f"{path} has no METADATA file.")
        text = archive.read(sorted(names)[0]).decode("utf-8", "replace")
    message = email.message_from_string(text)
    return {
        "name": (message.get("Name") or path.name).strip(),
        "version": (message.get("Version") or "").strip(),
        "license_expression": (message.get("License-Expression") or "").strip(),
        "license": (message.get("License") or "").strip(),
        "classifiers": message.get_all("Classifier") or [],
        "project_urls": message.get_all("Project-URL") or [],
        "home_page": (message.get("Home-page") or "").strip(),
    }


def _normalise_license(text: str) -> str:
    value = " ".join(text.split())
    mapping = {
        "MIT License": "MIT",
        "BSD License": "BSD-3-Clause",
        "BSD 3-Clause": "BSD-3-Clause",
        "BSD 3-Clause License": "BSD-3-Clause",
        "Apache Software License": "Apache-2.0",
        "Apache License 2.0": "Apache-2.0",
        "Python Software Foundation License": "PSF-2.0",
    }
    return mapping.get(value, value)


def _license_of(meta: dict) -> str:
    if meta["license_expression"]:
        return _normalise_license(meta["license_expression"])
    if meta["license"]:
        first = meta["license"].strip().splitlines()[0].strip()
        if first and len(first) <= 120 and first.lower() not in ("unknown", "none"):
            return _normalise_license(first)
    labels = [
        item.split(" :: ")[-1].strip()
        for item in meta["classifiers"]
        if item.startswith("License ::")
    ]
    if labels:
        return " / ".join(_normalise_license(label) for label in labels)
    return "See the component's source."


def _source_of(meta: dict, fallback: str = "") -> str:
    preferred: dict[str, str] = {}
    for raw in meta["project_urls"]:
        if "," not in raw:
            continue
        label, url = raw.split(",", 1)
        preferred[label.strip().lower()] = url.strip()
    for key in ("source", "source code", "repository", "homepage", "home", "documentation"):
        if preferred.get(key):
            return preferred[key]
    if meta["home_page"]:
        return meta["home_page"]
    by_label = [preferred[key] for key in sorted(preferred)]
    if by_label:
        return by_label[0]
    return fallback or "https://pypi.org/"


def _geos_version(entries: list[dict], cache_dir: Path) -> str:
    for entry in entries:
        if Path(entry["path"]).name.startswith("shapely-") and entry["path"].endswith(".whl"):
            path = cache_dir / entry["path"]
            try:
                with zipfile.ZipFile(path) as archive:
                    for name in archive.namelist():
                        if name.endswith("libgeos.so"):
                            found = set(
                                re.findall(rb"(?<![0-9.])(3\.\d{1,2}\.\d{1,2})(?![0-9.])", archive.read(name))
                            )
                            versions = sorted(v.decode() for v in found)
                            if len(versions) == 1:
                                return versions[0]
            except (OSError, zipfile.BadZipFile):
                pass
    return "bundled with shapely"


def _three_version(static_dir: Path) -> str:
    core = static_dir / "vendor" / "three" / "three.core.js"
    try:
        text = core.read_text(encoding="utf-8", errors="replace")[:200000]
        match = re.search(r"REVISION\s*=\s*['\"]([^'\"]+)['\"]", text)
        if match:
            return match.group(1)
    except OSError:
        pass
    return "bundled"


def _three_license(static_dir: Path) -> str:
    licence = static_dir / "vendor" / "three" / "LICENSE"
    try:
        text = licence.read_text(encoding="utf-8", errors="replace")[:2000]
    except OSError:
        return "MIT"
    if "MIT License" in text:
        return "MIT"
    first = text.strip().splitlines()[0].strip() if text.strip() else ""
    return first or "MIT"


def notices_html(lock: dict, cache_dir: Path, static_dir: Path, version: str) -> str:
    """Build notices.html, reading licence data from each wheel's own METADATA."""
    prefix = f"v/{version}/"
    entries = lock["files"]
    wheels: list[tuple[str, dict]] = []
    for entry in entries:
        if not entry["path"].endswith(".whl"):
            continue
        path = cache_dir / entry["path"]
        wheels.append((path.name, _wheel_metadata(path)))
    ocp_name = next((name for name, _ in wheels if name.startswith("cadquery_ocp_novtk_ocp_wasm-")), None)
    ocp_meta = next((meta for name, meta in wheels if name == ocp_name), None)

    rows: list[tuple[str, str, str, str]] = [
        ("Pyodide", lock.get("pyodide_version", "314.0.8"), "MPL-2.0", "https://github.com/pyodide/pyodide"),
        ("CPython", "3.14.2", "PSF-2.0", "https://github.com/python/cpython"),
        (
            "OpenCASCADE Technology (OCCT)",
            "7.9.3",
            "LGPL-2.1 with the Open CASCADE exception",
            "https://github.com/Open-Cascade-SAS/OCCT",
        ),
        (
            "OCP (OpenCASCADE Python bindings)",
            "7.9.3",
            "Apache-2.0",
            "https://github.com/CadQuery/OCP",
        ),
        (
            "OCP.wasm build",
            (ocp_meta or {}).get("version", "7.9.3.1"),
            _license_of(ocp_meta) if ocp_meta else "MIT",
            "https://github.com/yeicor/OCP.wasm",
        ),
        ("GEOS", _geos_version(entries, cache_dir), "LGPL-2.1", "https://github.com/libgeos/geos"),
        (
            "three.js",
            _three_version(static_dir),
            _three_license(static_dir),
            "https://github.com/mrdoob/three.js",
        ),
        ("Archivo", "variable", "OFL-1.1", "https://github.com/Omnibus-Type/Archivo"),
        ("Geist", "variable", "OFL-1.1", "https://github.com/vercel/geist-font"),
        ("Geist Mono", "variable", "OFL-1.1", "https://github.com/vercel/geist-font"),
    ]
    for name, meta in sorted(wheels, key=lambda item: (item[1]["name"].casefold(), item[0])):
        if name == ocp_name:
            continue
        rows.append(
            (meta["name"], meta["version"], _license_of(meta), _source_of(meta))
        )

    body_rows = []
    for name, version, licence, source in rows:
        source_text = html.escape(source)
        source_cell = (
            f'<a href="{source_text}" rel="noopener">{source_text}</a>'
            if source.startswith("http")
            else source_text
        )
        body_rows.append(
            "<tr>"
            f"<td>{html.escape(name)}</td>"
            f"<td>{html.escape(version)}</td>"
            f"<td>{html.escape(licence)}</td>"
            f"<td>{source_cell}</td>"
            "</tr>"
        )
    rows_html = "\n        ".join(body_rows)
    return (
        "<!doctype html>\n"
        '<html lang="en" data-theme="dark">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '  <meta name="color-scheme" content="dark">\n'
        + THEME_SCRIPT
        + "  <title>Notices - Haas Desktop Mill CAM</title>\n"
        '  <link rel="icon" href="data:,">\n'
        f'  <link rel="stylesheet" href="{prefix}static/css/app.css">\n'
        f'  <link rel="stylesheet" href="{prefix}pages.css">\n'
        "</head>\n"
        '<body class="notices-page">\n'
        "  <main>\n"
        '    <a class="back" href="./">Back to the app</a>\n'
        "    <h1>Notices and licences</h1>\n"
        "    <p>Haas Desktop Mill CAM web version includes the following software. "
        "Each component is used under its own licence. The source links open other sites.</p>\n"
        "    <table>\n"
        "      <thead><tr><th>Name</th><th>Version</th><th>Licence</th><th>Source</th></tr></thead>\n"
        f"      <tbody>\n        {rows_html}\n      </tbody>\n"
        "    </table>\n"
        '    <p class="notices-licences">Full licence texts: '
        '<a href="https://www.gnu.org/licenses/old-licenses/lgpl-2.1.html" rel="noopener">LGPL-2.1</a>, '
        '<a href="https://github.com/Open-Cascade-SAS/OCCT/blob/master/OCCT_LGPL_EXCEPTION.txt" rel="noopener">'
        "Open CASCADE exception</a>, "
        '<a href="https://www.mozilla.org/MPL/2.0/" rel="noopener">MPL-2.0</a> and '
        '<a href="https://www.apache.org/licenses/LICENSE-2.0" rel="noopener">Apache-2.0</a>. '
        "These libraries are included unmodified as separate files in the "
        "<code>pyodide/</code> folder, so they can be replaced.</p>\n"
        "  </main>\n"
        "</body>\n"
        "</html>\n"
    )


def _verify_out(raw_out: Path) -> Path:
    out = Path(raw_out).resolve()
    if out == ROOT or out == WEB_DIR or ROOT.is_relative_to(out):
        raise BuildError(f"Refusing to replace {out}; choose a separate output folder.")
    if out.exists():
        if not out.is_dir():
            raise BuildError(f"Refusing to replace {out}; it is not a folder.")
        if (
            any(out.iterdir())
            and not (out / "version.json").is_file()
            and not (out / "web-manifest.json").is_file()
        ):
            raise BuildError(
                f"Refusing to replace {out}; it is not empty and does not hold version.json "
                "from an earlier build."
            )
    return out


def build_site(
    out_dir: Path,
    *,
    root: Path = ROOT,
    web_dir: Path = WEB_DIR,
    lock_path: Path = LOCK_PATH,
    cache_dir: Path = CACHE_DIR,
) -> dict:
    root = Path(root)
    web_dir = Path(web_dir)
    lock = load_lock(lock_path)
    out = _verify_out(Path(out_dir))

    cached: dict[str, Path] = {}
    for entry in lock["files"]:
        cached[entry["path"]] = ensure_cached(entry, cache_dir)

    static_dir = root / "haascam" / "static"
    template = (static_dir / "index.html").read_text(encoding="utf-8")
    static = static_files(static_dir)
    app_zip = app_zip_bytes(root)
    web_names = ("bridge.js", "pages.css", "worker.js", "boot.py")
    web_files = {name: (web_dir / name).read_bytes() for name in web_names}

    def version_json_text(value: str) -> str:
        return json.dumps({"version": value}) + "\n"

    worker_bytes = 0
    pyodide_bytes = 0
    for entry in lock["files"]:
        pyodide_bytes += entry["size"]
        name = Path(entry["path"]).name
        if not entry["path"].startswith("pyodide/") or name in ("pyodide.mjs", "pyodide.asm.mjs"):
            continue
        worker_bytes += entry["size"]
    worker_bytes += len(app_zip) + len(web_files["boot.py"])

    app_bytes = (
        len(app_zip)
        + sum(len(data) for data in web_files.values())
        + sum(len(data) for data in static.values())
    )
    # The version string always has VERSION_LENGTH characters, so these lengths do not
    # depend on the version's value; the manifest can be hashed before the version exists.
    first_visit_bytes = (
        len(build_index(template, PLACEHOLDER_VERSION).encode("utf-8"))
        + len(notices_html(lock, cache_dir, static_dir, PLACEHOLDER_VERSION).encode("utf-8"))
        + len(version_json_text(PLACEHOLDER_VERSION).encode("utf-8"))
        + app_bytes
        + pyodide_bytes
    )
    manifest = {
        "pyodideVersion": lock.get("pyodide_version", ""),
        "firstVisitBytes": first_visit_bytes,
        "workerBytes": worker_bytes,
        "pyodidePackages": lock.get("pyodide_packages", []),
        "extraWheels": lock.get("extra_wheels", []),
    }
    manifest_text = json.dumps(manifest, indent=2, sort_keys=True) + "\n"

    version_inputs: dict[str, bytes] = dict(static)
    version_inputs.update(web_files)
    version_inputs["app.zip"] = app_zip
    version_inputs["web-manifest.json"] = manifest_text.encode("utf-8")
    version_inputs["index.template.html"] = template.encode("utf-8")
    version = compute_version(version_inputs)

    if out.exists():
        if out.is_dir():
            shutil.rmtree(out)
        else:
            raise BuildError(f"Refusing to replace {out}; it is not a folder.")
    out.mkdir(parents=True)

    version_dir = out / "v" / version
    version_dir.mkdir(parents=True)
    for rel, data in static.items():
        target = version_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    for name, data in web_files.items():
        (version_dir / name).write_bytes(data)
    (version_dir / "app.zip").write_bytes(app_zip)
    (version_dir / "web-manifest.json").write_text(manifest_text, encoding="utf-8")

    pyodide_dir = out / "pyodide"
    pyodide_dir.mkdir()
    for entry in lock["files"]:
        target = out / entry["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(cached[entry["path"]], target)

    (out / "index.html").write_text(build_index(template, version), encoding="utf-8")
    (out / "notices.html").write_text(
        notices_html(lock, cache_dir, static_dir, version), encoding="utf-8"
    )
    (out / "version.json").write_text(version_json_text(version), encoding="utf-8")
    (out / ".nojekyll").write_bytes(b"")

    total_bytes = sum(path.stat().st_size for path in out.rglob("*") if path.is_file())
    actual_first_visit = total_bytes - len(manifest_text.encode("utf-8"))
    if actual_first_visit != first_visit_bytes:
        raise BuildError(
            f"Internal size mismatch: first visit {actual_first_visit} != {first_visit_bytes}."
        )
    return {
        "out": out,
        "version": version,
        "total_bytes": total_bytes,
        "first_visit_bytes": first_visit_bytes,
        "worker_bytes": worker_bytes,
        "files": sum(1 for path in out.rglob("*") if path.is_file()),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the static web version.")
    parser.add_argument("--out", default="site", help="output folder (default: site)")
    args = parser.parse_args(argv)
    try:
        stats = build_site(Path(args.out))
    except BuildError as exc:
        print(f"Build failed: {exc}", file=sys.stderr)
        return 1
    out = stats["out"]
    mb = stats["total_bytes"] / (1024 * 1024)
    print(f"Built {out}")
    print(f"Total site size: {mb:.1f} MB ({stats['total_bytes']} bytes, {stats['files']} files)")
    print(
        "First visit downloads about "
        f"{stats['first_visit_bytes'] / (1024 * 1024):.1f} MB"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
