"""templates/fetch.py (public templates, range-read from archives) and the server's `templates_dir`."""
import hashlib
import http.server
import importlib.util
import threading
import zipfile
from pathlib import Path

import pytest

from timsim_mcp.config import config_from_dict

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("fetch", REPO / "templates" / "fetch.py")
fetch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fetch)


class RangeHandler(http.server.SimpleHTTPRequestHandler):
    """Serves files with single-range support, like Zenodo and PRIDE's HTTPS endpoints."""
    requests_seen: list = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        p = Path(self.directory) / self.path.split("?")[0].lstrip("/")
        data = p.read_bytes()
        rng = self.headers.get("Range")
        type(self).requests_seen.append(rng)
        if rng:
            a, b = rng.split("=")[1].split("-")
            a, b = int(a), min(int(b), len(data) - 1)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {a}-{b}/{len(data)}")
            body = data[a:b + 1]
        else:
            self.send_response(200)
            body = data
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def server(tmp_path):
    root = tmp_path / "www"
    root.mkdir()
    handler = lambda *a, **k: RangeHandler(*a, directory=str(root), **k)
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    RangeHandler.requests_seen = []
    yield root, f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def manifest(url, big_sha, fasta_sha):
    return {
        "source": {"z": {"accession": "Zenodo 1", "url": url + "/{file}", "licence": "CC-BY-4.0"}},
        "asset": {
            "blank": {"kind": "bruker_d", "source": "z", "archive": "blanks.zip", "dest": "z/blank.d",
                      "members": [{"from": "blanks/b.d/analysis.tdf", "to": "analysis.tdf", "bytes": 3,
                                   "sha256": hashlib.sha256(b"tdf").hexdigest()},
                                  {"from": "blanks/b.d/analysis.tdf_bin", "to": "analysis.tdf_bin",
                                   "sha256": big_sha}]},
            "fa": {"kind": "fasta", "source": "z", "archive": "blanks.zip", "dest": "z/fasta",
                   "members": [{"from": "fasta/h.fasta", "to": "h.fasta", "sha256": fasta_sha}]},
            "prot": {"kind": "proteome_spec", "generate": "proteome_spec", "dest": "specs/p.toml",
                     "sources": [{"fasta": "fa", "organism": "HUMAN"}]},
        },
    }


def build_zip(root):
    big = b"\x01" * 3_000_000
    other = bytes(range(256)) * 40_000          # a large member we must NOT download
    fasta = b">p\nPEPTIDEK\n"
    with zipfile.ZipFile(root / "blanks.zip", "w", zipfile.ZIP_STORED) as z:
        z.writestr("blanks/other.d/analysis.tdf_bin", other)
        z.writestr("blanks/b.d/analysis.tdf", b"tdf")
        z.writestr("blanks/b.d/analysis.tdf_bin", big)
        z.writestr("fasta/h.fasta", fasta)
    return hashlib.sha256(big).hexdigest(), hashlib.sha256(fasta).hexdigest()


def test_fetch_reads_only_needed_members_and_verifies(server, tmp_path):
    root, url = server
    big_sha, fasta_sha = build_zip(root)
    m = manifest(url, big_sha, fasta_sha)
    dest = tmp_path / "tpl"
    p = fetch.fetch_asset(m, "prot", dest, {}, lambda s: None)
    fetch.fetch_asset(m, "blank", dest, {}, lambda s: None)
    assert (dest / "z/blank.d/analysis.tdf_bin").read_bytes() == b"\x01" * 3_000_000
    assert f'path = "{dest / "z/fasta/h.fasta"}"' in p.read_text()
    fetched = sum(int(r.split("-")[1]) - int(r.split("=")[1].split("-")[0]) + 1
                  for r in RangeHandler.requests_seen if r)
    assert fetched < (root / "blanks.zip").stat().st_size - 9_000_000   # the 10 MB other.d was never read
    RangeHandler.requests_seen = []
    fetch.fetch_asset(m, "blank", dest, {}, lambda s: None)              # already present: no requests
    assert RangeHandler.requests_seen == []


def test_fetch_refuses_bytes_that_do_not_match(server, tmp_path):
    root, url = server
    big_sha, fasta_sha = build_zip(root)
    m = manifest(url, "0" * 64, fasta_sha)
    with pytest.raises(fetch.FetchError, match="does not match the manifest"):
        fetch.fetch_asset(m, "blank", tmp_path / "tpl", {}, lambda s: None)
    assert not (tmp_path / "tpl/z/blank.d/analysis.tdf_bin").exists()
    assert not list((tmp_path / "tpl").rglob("*.part"))


def test_repo_manifest_is_consistent():
    m = fetch.load_manifest()
    for aid, a in m["asset"].items():
        assert a["kind"], aid
        if "repo" in a:
            assert (REPO / a["repo"]).is_file(), aid
        elif "generate" in a:
            assert all(s["fasta"] in m["asset"] for s in a["sources"]), aid
        else:
            src = m["source"][a["source"]]
            assert src["licence"] and src["accession"] and "{file}" in src["url"], aid
            shas = [mb["sha256"] for mb in a.get("members", [])] + ([a["sha256"]] if "file" in a else [])
            assert shas and all(len(s) == 64 for s in shas), aid


def test_templates_dir_registers_every_preset_asset(tmp_path):
    cfg = config_from_dict({"templates_dir": str(tmp_path / "tpl"), "state_dir": str(tmp_path / "s"),
                            "necroflow": "/bin/true"}, base=tmp_path)
    from timsim_mcp.presets import load_presets
    for p in load_presets(cfg.presets_dir).values():
        assert set(p.assets.values()) <= set(cfg.assets), p.id
    assert cfg.assets["blank-diapasef-g241217"].path == (tmp_path / "tpl/zenodo-15740932/"
                                                         "G241217_011_Slot2-2_1_16312.d").resolve()


def test_vendored_only_fetch_into_a_new_destination(tmp_path):
    dest = tmp_path / "fresh" / "templates"
    assert fetch.main(["--dest", str(dest), "design-dia-h01"]) == 0
    assert "design-dia-h01" in (dest / "assets.toml").read_text()
