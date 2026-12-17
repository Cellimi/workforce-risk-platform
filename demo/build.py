"""Build the shareable in-browser demo: one folder that runs the real engine in a browser.

    make demo                    # writes build/demo/
    python demo/build.py --out somewhere/

What goes in the folder, and where each piece comes from:

* `index.html` -- the page (`demo/index.html`).
* `py/` -- Pyodide, the Python interpreter compiled to WebAssembly, from its npm release,
  checked against the integrity hash npm publishes for it (`PYODIDE_INTEGRITY`). Served
  from the folder itself, so the page fetches nothing from anywhere else.
* `wheels/` -- the engine's two runtime libraries and theirs, at the exact versions in
  `requirements.lock`, each checked against the fingerprint the lock file holds. pydantic's
  compiled core is its WebAssembly build, which the lock file fingerprints too.
* `wri.zip.b64.txt` -- the engine's source (`src/wri_engine`), its configuration (`config/`), the
  synthetic county at the usual seed, `demo/bridge.py`, and PyYAML's pure-Python modules
  (PyYAML falls back to them when its compiled part is missing, as it is here).

The archives (the standard library, the wheels and the bundle) are written as base64 text,
`<name>.b64.txt`, because an artifact host serves text and scripts but not archives; the page
decodes them in the browser. `--raw` also keeps the plain files, for serving the folder from
any ordinary web server.

Nothing here is a coefficient or a figure: the page asks the engine for every number. The
synthetic county is fictional (rule 4), and a visitor's own files never leave their browser.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "requirements.lock"

PYODIDE_VERSION = "314.0.7"
#: npm's published integrity for the tarball (`npm view pyodide@314.0.7 dist.integrity`).
PYODIDE_INTEGRITY = "sha512-0YvXxEhfEdpLfb/XkM2BFAeMROq0iMUX2bzzH9pOttyMcWkwq+HbE5uyuGD82LN7y2q+SNvi/6V5JEsOlD2R1A=="  # noqa: E501
PYODIDE_FILES = (
    "pyodide.mjs",
    "pyodide.asm.mjs",
    "pyodide.asm.wasm",
    "python_stdlib.zip",
    "pyodide-lock.json",
)
#: Pyodide 314 is Python 3.14 on the pyemscripten_2026_0 platform.
WASM_TAG = "cp314-cp314-pyemscripten_2026_0_wasm32"
#: name on PyPI -> the kind of file wanted. Versions come from requirements.lock.
PACKAGES = {
    "pydantic": "py3-none-any",
    "pydantic-core": WASM_TAG,
    "typing-extensions": "py3-none-any",
    "annotated-types": "py3-none-any",
    "typing-inspection": "py3-none-any",
    "pyyaml": "sdist",
}
SEED = 20260917


def locked() -> dict[str, tuple[str, set[str]]]:
    """name -> (version, the sha256 fingerprints the lock file accepts for it)."""
    out: dict[str, tuple[str, set[str]]] = {}
    for block in re.split(r"\n(?=[a-z0-9])", LOCK.read_text()):
        head = re.match(r"([a-z0-9._-]+)==([^\s\\]+)", block)
        if head:
            out[head.group(1).lower()] = (
                head.group(2),
                set(re.findall(r"sha256:([0-9a-f]{64})", block)),
            )
    return out


def fetch(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=120) as response:
        return response.read()


def pyodide(out: Path) -> None:
    url = f"https://registry.npmjs.org/pyodide/-/pyodide-{PYODIDE_VERSION}.tgz"
    data = fetch(url)
    digest = "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()
    if digest != PYODIDE_INTEGRITY:
        sys.exit(f"pyodide {PYODIDE_VERSION}: integrity mismatch; nothing was built")
    (out / "py").mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        for name in PYODIDE_FILES:
            member = tar.extractfile(f"package/{name}")
            (out / "py" / name).write_bytes(member.read())


def wheels(out: Path, scratch: Path) -> Path:
    """Download each package at its locked version, refuse anything the lock file does not
    fingerprint, and return PyYAML's unpacked source (its modules go in the bundle)."""
    pins = locked()
    (out / "wheels").mkdir()
    yaml_src = None
    for name, kind in PACKAGES.items():
        version, accepted = pins[name]
        meta = json.loads(fetch(f"https://pypi.org/pypi/{name}/{version}/json"))
        if kind == "sdist":
            chosen = next(f for f in meta["urls"] if f["packagetype"] == "sdist")
        else:
            chosen = next(f for f in meta["urls"] if f["filename"].endswith(f"{kind}.whl"))
        data = fetch(chosen["url"])
        digest = hashlib.sha256(data).hexdigest()
        if digest not in accepted:
            sys.exit(f"{chosen['filename']} is not fingerprinted in requirements.lock; stopping")
        if kind == "sdist":
            with tarfile.open(fileobj=io.BytesIO(data)) as tar:
                tar.extractall(scratch, filter="data")
            yaml_src = next(scratch.glob("[pP]y[yY][aA][mM][lL]-*/lib/yaml"))
        else:
            (out / "wheels" / chosen["filename"]).write_bytes(data)
        print(f"  {chosen['filename']}  sha256 {digest[:12]}... matches the lock file")
    return yaml_src


def bundle(out: Path, scratch: Path, yaml_src: Path) -> None:
    county = scratch / "county"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "wri_engine.generator.cli",
            "--seed",
            str(SEED),
            "--out",
            str(county),
        ],
        check=True,
        cwd=ROOT,
        stdout=subprocess.DEVNULL,
    )
    tracked = subprocess.run(
        ["git", "ls-files", "src/wri_engine", "config"],
        check=True,
        cwd=ROOT,
        capture_output=True,
        text=True,
    ).stdout.split()
    with zipfile.ZipFile(out / "wri.zip", "w", zipfile.ZIP_DEFLATED) as z:
        for rel in tracked:
            if rel.endswith((".py", ".yaml")):
                z.write(ROOT / rel, f"wri/{rel}")
        for path in sorted(county.iterdir()):
            z.write(path, f"wri/data/synthetic/{path.name}")
        z.write(ROOT / "demo" / "bridge.py", "wri/demo/bridge.py")
        for path in sorted(yaml_src.glob("*.py")):
            z.write(path, f"site/yaml/{path.name}")


B64 = ".b64.txt"


def as_text(out: Path, raw: bool) -> None:
    """Write each archive as base64 text beside (or, without --raw, in place of) itself."""
    archives = [out / "py" / "python_stdlib.zip", out / "wri.zip", *(out / "wheels").glob("*.whl")]
    for path in archives:
        path.with_name(path.name + B64).write_text(base64.b64encode(path.read_bytes()).decode())
        if not raw:
            path.unlink()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, default=ROOT / "build" / "demo")
    parser.add_argument("--raw", action="store_true", help="keep the archives as well")
    args = parser.parse_args()
    out = args.out.resolve()
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    with tempfile.TemporaryDirectory() as tmp:
        scratch = Path(tmp)
        print(f"Pyodide {PYODIDE_VERSION}")
        pyodide(out)
        print("Packages, at the versions in requirements.lock")
        yaml_src = wheels(out, scratch)
        bundle(out, scratch, yaml_src)
    page = (ROOT / "demo" / "index.html").read_text()
    listing = sorted(p.name for p in (out / "wheels").glob("*.whl"))
    as_text(out, args.raw)
    (out / "index.html").write_text(page.replace("__WHEELS__", json.dumps(listing)))
    print(f"Built {out}")


if __name__ == "__main__":
    main()
