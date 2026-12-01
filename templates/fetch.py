#!/usr/bin/env python3
"""Fetch the public templates the flow and timsim-mcp presets use into one local directory.

    python3 templates/fetch.py --dest /data/timsim-templates                  # everything in manifest.toml
    python3 templates/fetch.py --dest DIR blank-diapasef-g241217 hela-paper-proteome
    python3 templates/fetch.py --list
    python3 templates/fetch.py --dest DIR --archive fasta.zip=/local/copy/fasta.zip   # offline / mirror

Python >= 3.11, standard library only. Every file is checked against the sha256 in manifest.toml before it is moved into
place, and a file that is already present with the right hash is skipped, so re-running is cheap.
Archive members (for example one blank `.d` inside Zenodo's 19.6 GB `blanks.zip`) are read with HTTP range
requests, so only the member's bytes are downloaded.
Writes `<dest>/assets.toml`, an `[assets]` table a timsim-mcp server config can include as-is.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import shutil
import sys
import tomllib
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
MANIFEST = HERE / "manifest.toml"
UA = {"User-Agent": "timsim-templates-fetch/1"}
CHUNK = 8 * 1024 * 1024


class FetchError(RuntimeError):
    pass


# -- HTTP range access to a remote zip ----------------------------------------------------------------------

class HTTPRangeFile(io.RawIOBase):
    """A seekable read-only view of a remote file, one Range request per read."""

    def __init__(self, url: str):
        self.url, self.pos = url, 0
        req = urllib.request.Request(url, headers={**UA, "Range": "bytes=0-0"})
        with urllib.request.urlopen(req, timeout=120) as r:
            cr = r.headers.get("Content-Range")
            if r.status != 206 or not cr or "/" not in cr:
                raise FetchError(f"{url}: server does not support range requests (status {r.status})")
            self.size = int(cr.rsplit("/", 1)[1])

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, off, whence=io.SEEK_SET):
        self.pos = {io.SEEK_SET: off, io.SEEK_CUR: self.pos + off, io.SEEK_END: self.size + off}[whence]
        return self.pos

    def readinto(self, b):
        if self.pos >= self.size or len(b) == 0:
            return 0
        end = min(self.pos + len(b), self.size) - 1
        req = urllib.request.Request(self.url, headers={**UA, "Range": f"bytes={self.pos}-{end}"})
        with urllib.request.urlopen(req, timeout=300) as r:
            if r.status != 206:
                raise FetchError(f"{self.url}: expected a partial response, got {r.status}")
            data = r.read()
        n = len(data)
        b[:n] = data
        self.pos += n
        return n


def open_archive(src: dict, name: str, local: dict[str, Path]) -> zipfile.ZipFile:
    if name in local:
        return zipfile.ZipFile(local[name])
    url = src["url"].format(file=name)
    return zipfile.ZipFile(io.BufferedReader(HTTPRangeFile(url), buffer_size=CHUNK))


# -- helpers --------------------------------------------------------------------------------------------

def sha256_of(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def present(p: Path, sha: str) -> bool:
    return p.is_file() and sha256_of(p) == sha


def install(stream, target: Path, sha: str, size: int | None) -> None:
    """Copy a stream to target via a temp file; verify size and sha256 before the rename."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".part")
    h, n = hashlib.sha256(), 0
    with open(tmp, "wb") as out:
        while True:
            chunk = stream.read(CHUNK)
            if not chunk:
                break
            out.write(chunk)
            h.update(chunk)
            n += len(chunk)
    if size is not None and n != size:
        tmp.unlink()
        raise FetchError(f"{target.name}: got {n} bytes, expected {size}")
    if h.hexdigest() != sha:
        tmp.unlink()
        raise FetchError(f"{target.name}: sha256 {h.hexdigest()} does not match the manifest ({sha})")
    os.replace(tmp, target)


def load_manifest(path: Path = MANIFEST) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def asset_path(m: dict, aid: str, dest: Path) -> Path:
    a = m["asset"][aid]
    if "repo" in a:
        return (REPO / a["repo"]).resolve()
    base = (dest / a["dest"]).resolve()
    # An archive asset is a directory of members (a .d), unless it is a single file (a FASTA).
    if "archive" in a and a["kind"] != "bruker_d" and len(a["members"]) == 1:
        return base / a["members"][0]["to"]
    return base


# -- per asset ----------------------------------------------------------------------------------------------

def fetch_asset(m: dict, aid: str, dest: Path, local: dict[str, Path], log) -> Path:
    a = m["asset"][aid]
    target = asset_path(m, aid, dest)
    if "repo" in a:
        if not target.is_file():
            raise FetchError(f"{aid}: vendored file {a['repo']} is missing from this checkout")
        return target
    if "generate" in a:
        text = f"# Generated by templates/fetch.py from manifest asset {aid!r}; do not edit.\n"
        for s in a["sources"]:
            fasta = fetch_asset(m, s["fasta"], dest, local, log)
            text += f"[[source]]\npath = {json.dumps(str(fasta))}\norganism = {json.dumps(s['organism'])}\n"
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.is_file() or target.read_text() != text:
            target.write_text(text)
        return target
    src = m["source"][a["source"]]
    if "archive" in a:
        base = (dest / a["dest"]).resolve()
        todo = [mb for mb in a["members"] if not present(base / mb["to"], mb["sha256"])]
        if todo:
            log(f"{aid}: {len(todo)} member(s) from {a['archive']} ({src['accession']})")
            with open_archive(src, a["archive"], local) as z:
                for mb in todo:
                    with z.open(mb["from"]) as s:
                        install(s, base / mb["to"], mb["sha256"], mb.get("bytes"))
        return target
    if "file" in a:
        if present(target, a["sha256"]):
            return target
        if a["file"] in local:
            stream_ctx = open(local[a["file"]], "rb")
        else:
            url = src["url"].format(file=a["file"])
            log(f"{aid}: downloading {url}")
            stream_ctx = urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=300)
        with stream_ctx as s:
            install(s, target, a["sha256"], a.get("bytes"))
        return target
    raise FetchError(f"{aid}: manifest entry has no repo/generate/archive/file")


def closure(m: dict, ids: list[str]) -> list[str]:
    out: list[str] = []

    def add(i):
        if i not in m["asset"]:
            raise FetchError(f"unknown asset {i!r}; see --list")
        for s in m["asset"][i].get("sources", []):
            add(s["fasta"])
        if i not in out:
            out.append(i)

    for i in ids:
        add(i)
    return out


def assets_toml(m: dict, ids: list[str], dest: Path) -> str:
    lines = ["# Generated by templates/fetch.py: paste or include in a timsim-mcp server config.", ""]
    for aid in ids:
        a = m["asset"][aid]
        if a["kind"] not in ("bruker_d", "fasta", "proteome_spec", "design_spec", "mods", "charge_table"):
            continue
        lines += [f"[assets.{aid}]", f"kind = {json.dumps(a['kind'])}",
                  f"path = {json.dumps(str(asset_path(m, aid, dest)))}",
                  f"description = {json.dumps(a.get('description', ''))}", ""]
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("assets", nargs="*", help="asset IDs (default: all)")
    ap.add_argument("--dest", type=Path, default=HERE / "data",
                    help="local templates directory (default: templates/data/, which the repo configs point at)")
    ap.add_argument("--list", action="store_true", help="list assets and their public sources")
    ap.add_argument("--archive", action="append", default=[], metavar="NAME=PATH",
                    help="use a local copy of a source archive or file instead of downloading it")
    a = ap.parse_args(argv)
    m = load_manifest()
    if a.list:
        for aid, e in m["asset"].items():
            src = m["source"].get(e.get("source", ""), {})
            where = e.get("repo") or (f"{src.get('accession')} {e.get('archive', e.get('file', ''))}".strip()
                                      if src else 'generated from ' + ', '.join(x['fasta'] for x in e.get('sources', [])))
            print(f"{aid:34} {e['kind']:14} {where}")
        return 0
    local = {}
    for spec in a.archive:
        name, _, path = spec.partition("=")
        local[name] = Path(path)
    dest = a.dest.resolve()
    ids = closure(m, a.assets or list(m["asset"]))
    try:
        for aid in ids:
            p = fetch_asset(m, aid, dest, local, lambda s: print(s, file=sys.stderr))
            print(f"ok  {aid:34} {p}")
    except (FetchError, OSError, zipfile.BadZipFile, KeyError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    dest.mkdir(parents=True, exist_ok=True)   # vendored-only requests never create it otherwise
    (dest / "assets.toml").write_text(assets_toml(m, ids, dest))
    print(f"wrote {dest / 'assets.toml'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
