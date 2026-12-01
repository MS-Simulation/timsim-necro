"""Registered assets: the only inputs a job can name (MCP_PLAN.md principle 6).

A client names an asset by ID; it never passes a path. Each ID maps to an operator-declared path.
When an asset is resolved, this module:

- canonicalises the path, follows symlinks and requires the target to lie inside an `asset_roots` entry;
- checks the asset's shape for its kind;
- validates TOML specs' nested file references, which must themselves be registered assets (so a
  proteome spec cannot smuggle in an unregistered FASTA);
- fingerprints the content, so a plan can be bound to the exact bytes it was made from.

Bruker `.d` fingerprints hash `analysis.tdf` (metadata; small) and record the size and mtime of
`analysis.tdf_bin` (the multi-GB peak store) without hashing it. This mirrors the flow's own reference
invalidator. MCP_PLAN.md principle 7 flags that this is not enough for the reference-noise path, which
reads binary peaks. Hashing `analysis.tdf_bin` is a policy switch here (`deep_bruker=True`), off by default
because it costs minutes per resolve.
"""
from __future__ import annotations

import hashlib
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .config import AssetDecl, ServerConfig


class AssetError(ValueError):
    pass


@dataclass(frozen=True)
class ResolvedAsset:
    id: str
    kind: str
    path: Path            # canonical
    fingerprint: str      # "sha256:<hex>" over the content (see module doc for .d)
    nested: tuple[str, ...] = ()   # asset IDs this one references


_REF_KEYS = {"path", "file", "fasta", "table", "charge_table"}
_hash_cache: dict[tuple, str] = {}


CACHE_MIN_BYTES = 64 * 1024**2   # smaller files are always re-hashed (FASTAs, specs: milliseconds)


def _sha256_file(p: Path) -> str:
    """Content hash. Files under CACHE_MIN_BYTES are always hashed: a stat-keyed cache can miss a same-size
    rewrite inside one timestamp tick, and plan binding must not. Larger files are cached by
    (device, inode, size, mtime, ctime)."""
    st = p.stat()
    key = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    big = st.st_size >= CACHE_MIN_BYTES
    if big and key in _hash_cache:
        return _hash_cache[key]
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    if big:
        _hash_cache[key] = h.hexdigest()
    return h.hexdigest()


def _inside(p: Path, roots: list[Path]) -> bool:
    return any(p == r or r in p.parents for r in roots)


class AssetRegistry:
    def __init__(self, cfg: ServerConfig, *, deep_bruker: bool = False):
        self.cfg = cfg
        self.deep_bruker = deep_bruker
        if cfg.assets and not cfg.asset_roots:
            raise AssetError("assets are registered but `asset_roots` is empty; declare where assets may live")

    def ids(self) -> list[str]:
        return sorted(self.cfg.assets)

    def describe(self) -> list[dict]:
        out = []
        for aid in self.ids():
            d = self.cfg.assets[aid]
            try:
                self.resolve(aid)
                ok, why = True, ""
            except AssetError as e:
                ok, why = False, str(e)
            out.append({"id": aid, "kind": d.kind, "description": d.description, "available": ok,
                        "problem": why})
        return out

    # -- resolution -------------------------------------------------------------------------------------

    def _canonical(self, decl: AssetDecl) -> Path:
        p = decl.path.resolve()
        if not p.exists():
            raise AssetError(f"asset {decl.id!r} is missing on this machine")
        if not _inside(p, self.cfg.asset_roots):
            raise AssetError(f"asset {decl.id!r} resolves outside the configured asset roots (symlink?)")
        return p

    def _by_path(self) -> dict[Path, str]:
        out = {}
        for aid, d in self.cfg.assets.items():
            try:
                out[d.path.resolve()] = aid
            except OSError:
                continue
        return out

    def resolve(self, aid: str, *, kind: str | None = None, _seen: frozenset = frozenset()) -> ResolvedAsset:
        if not isinstance(aid, str) or aid not in self.cfg.assets:
            raise AssetError(f"unknown asset {aid!r}; registered: {self.ids()}")
        if aid in _seen:
            raise AssetError(f"asset {aid!r} references itself through nested specs")
        decl = self.cfg.assets[aid]
        if kind is not None and decl.kind != kind:
            raise AssetError(f"asset {aid!r} is a {decl.kind}, expected a {kind}")
        p = self._canonical(decl)
        if decl.kind == "bruker_d":
            return self._resolve_bruker(decl, p)
        if not p.is_file():
            raise AssetError(f"asset {aid!r} ({decl.kind}) must be a regular file")
        nested: list[str] = []
        parts = [_sha256_file(p)]
        if decl.kind in ("proteome_spec", "design_spec", "mods"):
            for ref in self._nested_refs(decl, p):
                sub = self.resolve(ref, _seen=_seen | {aid})
                nested.append(ref)
                parts.append(f"{ref}={sub.fingerprint}")
        fp = hashlib.sha256("\n".join(parts).encode()).hexdigest() if nested else parts[0]
        return ResolvedAsset(aid, decl.kind, p, f"sha256:{fp}", tuple(nested))

    def _resolve_bruker(self, decl: AssetDecl, p: Path) -> ResolvedAsset:
        tdf, tdf_bin = p / "analysis.tdf", p / "analysis.tdf_bin"
        if not p.is_dir() or not tdf.is_file() or not tdf_bin.is_file():
            raise AssetError(f"asset {decl.id!r} is not a Bruker .d (needs analysis.tdf + analysis.tdf_bin)")
        for f in (tdf, tdf_bin):
            if not _inside(f.resolve(), self.cfg.asset_roots):
                raise AssetError(f"asset {decl.id!r}: {f.name} resolves outside the asset roots")
        st = tdf_bin.stat()
        if self.deep_bruker:
            bin_part = _sha256_file(tdf_bin)
        else:
            bin_part = f"size={st.st_size};mtime_ns={st.st_mtime_ns}"
        fp = hashlib.sha256(f"tdf={_sha256_file(tdf)}\ntdf_bin={bin_part}".encode()).hexdigest()
        return ResolvedAsset(decl.id, decl.kind, p, f"sha256:{fp}")

    def _nested_refs(self, decl: AssetDecl, p: Path) -> list[str]:
        """Every file a TOML spec points at must be a registered asset; return their IDs."""
        try:
            doc = tomllib.loads(p.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
            raise AssetError(f"asset {decl.id!r}: not valid TOML ({e})") from e
        by_path = self._by_path()
        refs: list[str] = []

        def walk(node, key=None):
            if isinstance(node, dict):
                for k, v in node.items():
                    walk(v, k)
            elif isinstance(node, list):
                for v in node:
                    walk(v, key)
            elif isinstance(node, str):
                looks_like_path = node.startswith(("/", "./", "../", "~")) or (
                    key in _REF_KEYS and ("/" in node or "." in node))
                if not looks_like_path:
                    return
                target = (p.parent / Path(node).expanduser()).resolve()
                aid = by_path.get(target)
                if aid is None:
                    raise AssetError(f"asset {decl.id!r} references {node!r}, which is not a registered asset")
                if aid not in refs:
                    refs.append(aid)

        walk(doc)
        return refs
