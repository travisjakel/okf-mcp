"""okf-mcp — bundle registry and tool logic.

Plain functions over a BundleRegistry so the logic is testable without an MCP
transport; okf_mcp.server wraps these as MCP tools. All operations are
READ-ONLY with respect to the source bundles: directory sources are ingested
into disposable in-memory DuckDB catalogs at startup (refresh re-ingests),
.duckdb sources are opened read-only, and remote sources (a git URL or an
http(s) tar/zip) are fetched once into a local cache and read from there.
Everything is deterministic okf-ingest code — no model calls.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
from dataclasses import dataclass, field
import datetime as _dt
from typing import Any, Optional

import duckdb
import okf
from okf.diff import diff as okf_diff
from okf.doctor import doctor as okf_doctor
from okf.graph import backlinks as okf_backlinks, impact as okf_impact, ppr as okf_ppr


@dataclass
class Bundle:
    name: str
    source: str          # directory, .duckdb path, or the URL of a remote bundle
    kind: str            # "dir" | "catalog" | "remote"
    con: Any             # duckdb connection
    path: Optional[str] = None      # the directory read (the cache, for a remote)
    opts: dict = field(default_factory=dict)    # remote only: subdir, branch
    fetched_at: Optional[str] = None            # remote only


REMOTE_PREFIXES = ("http://", "https://", "git@", "ssh://", "git://")


def is_remote(source: str) -> bool:
    return source.startswith(REMOTE_PREFIXES)


def parse_source(spec: str) -> tuple:
    """Split a bundle source into (source, opts). A remote source may carry a
    `#fragment` naming where the bundle is: `#catalog` or `#subdir=catalog`, and
    `#subdir=catalog&branch=main`. A local path is returned unchanged."""
    if not is_remote(spec) or "#" not in spec:
        return spec, {}
    base, frag = spec.split("#", 1)
    opts = {}
    for part in frag.split("&"):
        if not part:
            continue
        if "=" in part:
            k, v = part.split("=", 1)
            if k in ("subdir", "branch") and v:
                opts[k] = v
        else:
            opts["subdir"] = part
    return base, opts


def default_cache_dir() -> str:
    return os.environ.get("OKF_MCP_CACHE") or os.path.join(
        os.path.expanduser("~"), ".cache", "okf-mcp")


class BundleRegistry:
    """Named OKF bundles the server exposes. The first added is the default."""

    def __init__(self, untyped: str = "skip", cache_dir: Optional[str] = None,
                 refresh_remote: bool = False) -> None:
        self.bundles: dict[str, Bundle] = {}
        # mcp SDK v2 runs sync tool handlers on worker threads; DuckDB
        # connections must not be hit concurrently, so tool wrappers hold this.
        self.lock = threading.Lock()
        # "skip" is OKF (a .md with no `type` is not a concept, SPEC 3.2);
        # "keep" reads it as a concept anyway, for a notes vault.
        self.untyped = untyped
        self.cache_dir = cache_dir or default_cache_dir()
        self.refresh_remote = refresh_remote

    def add(self, name: str, source: str) -> Bundle:
        if name in self.bundles:
            raise ValueError(f"duplicate bundle name: {name}")
        source, opts = parse_source(source)
        if is_remote(source):
            path, fetched_at = self._cached(source, opts, force=self.refresh_remote)
            con, _ = okf.ingest(path, untyped=self.untyped)
            b = Bundle(name, source, "remote", con, path, opts, fetched_at)
            self.bundles[name] = b
            return b
        source = os.path.abspath(source)
        if source.endswith(".duckdb") and os.path.isfile(source):
            con = duckdb.connect(source, read_only=True)
            b = Bundle(name, source, "catalog", con)
        elif os.path.isdir(source):
            con, _ = okf.ingest(source, untyped=self.untyped)   # in-memory catalog
            b = Bundle(name, source, "dir", con, source)
        else:
            raise ValueError(f"not a bundle dir, .duckdb catalog or remote URL: {source}")
        self.bundles[name] = b
        return b

    # ---- remote bundles: fetched once, read from a local cache -----------------

    def _cache_key(self, source: str, opts: dict) -> str:
        ident = json.dumps([source, opts.get("subdir"), opts.get("branch")])
        return hashlib.sha1(ident.encode("utf-8")).hexdigest()[:16]

    def _cached(self, source: str, opts: dict, force: bool = False) -> tuple:
        """The local directory holding a remote bundle, fetching it when it is
        not cached yet or `force` is set. Returns (path, fetched_at).

        The fetch is okf-ingest's own (`okf.fetch`): a shallow git clone, or a
        tar/zip download whose members are checked against path traversal
        before extraction. Only the bundle directory is kept. The copy is
        written beside the cache entry and swapped in, so a fetch that fails
        leaves the previous copy in place."""
        entry = os.path.join(self.cache_dir, self._cache_key(source, opts))
        bundle_dir = os.path.join(entry, "bundle")
        meta_path = os.path.join(entry, "meta.json")
        if os.path.isdir(bundle_dir) and not force:
            try:
                with open(meta_path, encoding="utf-8") as fh:
                    return bundle_dir, json.load(fh).get("fetched_at")
            except (OSError, ValueError):
                return bundle_dir, None
        os.makedirs(entry, exist_ok=True)
        d, _kind, cleanup = okf.fetch(source, subdir=opts.get("subdir"),
                                      branch=opts.get("branch"))
        try:
            tmp = bundle_dir + ".new"
            shutil.rmtree(tmp, ignore_errors=True)
            shutil.copytree(d, tmp, ignore=shutil.ignore_patterns(".git"))
        finally:
            cleanup()
        old = bundle_dir + ".old"
        shutil.rmtree(old, ignore_errors=True)
        if os.path.isdir(bundle_dir):
            os.replace(bundle_dir, old)
        os.replace(tmp, bundle_dir)
        shutil.rmtree(old, ignore_errors=True)
        fetched_at = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(meta_path, "w", encoding="utf-8") as fh:
            json.dump({"source": source, "subdir": opts.get("subdir"),
                       "branch": opts.get("branch"), "fetched_at": fetched_at}, fh)
        return bundle_dir, fetched_at

    def get(self, name: Optional[str] = None) -> Bundle:
        if not self.bundles:
            raise RuntimeError("no bundles loaded")
        if name is None:
            return next(iter(self.bundles.values()))
        if name not in self.bundles:
            raise ValueError(
                f"unknown bundle {name!r}; available: {', '.join(self.bundles)}")
        return self.bundles[name]

    def refresh(self, name: Optional[str] = None) -> dict:
        b = self.get(name)
        if b.kind == "catalog":
            raise ValueError(f"bundle {b.name!r} is a static catalog; nothing to refresh")
        if b.kind == "remote":
            b.path, b.fetched_at = self._cached(b.source, b.opts, force=True)
        old = b.con
        b.con, summary = okf.ingest(b.path, untyped=self.untyped)
        old.close()
        keep = ("n_concepts", "conformant", "links_total", "links_broken", "not_concepts")
        out = {"bundle": b.name, **{k: v for k, v in summary.items() if k in keep}}
        if b.kind == "remote":
            out["fetched_at"] = b.fetched_at
        return out

    def close(self) -> None:
        for b in self.bundles.values():
            try:
                b.con.close()
            except Exception:
                pass


# ---- tool logic -------------------------------------------------------------

def _rows(cur) -> list[dict]:
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def _norm(s: str) -> str:
    """Comparison key: lowercase, alphanumerics only ('Agent Memory — arch.' ==
    'agent_memory_arch')."""
    return "".join(ch for ch in s.lower() if ch.isalnum())


def resolve(b: Bundle, ref: str) -> str:
    """Resolve a concept reference to its bundle path, deterministically.

    Precedence mirrors okf-ingest's [[wikilink]] resolver: exact path ->
    frontmatter id -> alias -> title -> filename stem (each tier compared
    case-insensitively on alphanumerics, so 'agent memory architecture'
    matches ops/agent_memory_architecture.md). A tier with multiple matches
    raises with the candidates rather than guessing; no match raises with a
    hint to use search.
    """
    import json

    ref = ref.strip()
    rows = _rows(b.con.execute(
        "SELECT path, title, frontmatter FROM okf_concept ORDER BY path"))
    known = {r["path"] for r in rows}
    if ref in known:
        return ref
    if not ref.endswith(".md") and f"{ref}.md" in known:
        return f"{ref}.md"

    key = _norm(ref)
    tiers: dict[str, list[str]] = {"id": [], "alias": [], "title": [], "stem": []}
    for r in rows:
        fm = {}
        try:
            fm = json.loads(r["frontmatter"] or "{}")
        except Exception:
            pass
        if fm.get("id") is not None and _norm(str(fm["id"])) == key:
            tiers["id"].append(r["path"])
        for a in (fm.get("aliases") or []):
            if _norm(str(a)) == key:
                tiers["alias"].append(r["path"])
        if r["title"] and _norm(r["title"]) == key:
            tiers["title"].append(r["path"])
        stem = r["path"].rsplit("/", 1)[-1]
        stem = stem[:-3] if stem.endswith(".md") else stem
        if _norm(stem) == key:
            tiers["stem"].append(r["path"])
    for tier in ("id", "alias", "title", "stem"):
        hits = sorted(set(tiers[tier]))
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise ValueError(
                f"ambiguous concept {ref!r} (by {tier}): {', '.join(hits)} — pass the exact path")
    raise ValueError(
        f"concept not found: {ref!r} — try okf_search to locate it, or pass a bundle-relative path")


def _columns(b: Bundle, table: str) -> set:
    return {r[0] for r in b.con.execute(f"DESCRIBE {table}").fetchall()}


# What the SPEC 5.4 filter to current knowledge leaves out: a deprecated
# concept, and a concept whose `status` is outside draft/stable/deprecated.
# coalesce() on purpose: with a bare `status = 'deprecated'` the predicate is
# NULL for a concept with no status, `NOT NULL` is NULL, and the filter drops
# it (0.6.0 did, and reported is_current as null).
_NOT_CURRENT = ("(coalesce(status, '') = 'deprecated' OR "
                "(status IS NULL AND coalesce(status_raw, '') <> ''))")


def list_bundles(reg: BundleRegistry) -> list[dict]:
    """One row per bundle. `title`, `description` and `license` are the SPEC 8.1
    bundle metadata from the root index.md: the description says what the
    bundle covers and when to use it, which is how an agent holding several
    bundles picks one."""
    out = []
    first = next(iter(reg.bundles.values()), None)
    for b in reg.bundles.values():
        n = b.con.execute(
            "SELECT count(*) FROM okf_concept WHERE reserved = FALSE").fetchone()[0]
        row = {"name": b.name, "source": b.source, "kind": b.kind,
               "n_concepts": n, "default": b is first}
        # A catalog written by okf-ingest < 0.14 has no metadata columns.
        cols = _columns(b, "okf_bundle")
        want = [c for c in ("okf_version", "title", "description", "license", "conformant")
                if c in cols]
        if want:
            r = b.con.execute(f"SELECT {', '.join(want)} FROM okf_bundle LIMIT 1").fetchone()
            if r:
                row.update(dict(zip(want, r)))
        for c in ("okf_version", "title", "description", "license"):
            row.setdefault(c, None)
        if b.kind == "remote":
            row["fetched_at"] = b.fetched_at
            row.update({k: v for k, v in b.opts.items()})
        out.append(row)
    return out


def search(reg: BundleRegistry, term: str, bundle: Optional[str] = None,
           limit: int = 20, current_only: bool = False) -> list[dict]:
    b = reg.get(bundle)
    cur = f" AND NOT {_NOT_CURRENT}" if current_only else ""
    return _rows(b.con.execute(
        "SELECT path, type, title, description FROM okf_concept "
        f"WHERE (body ILIKE ? OR title ILIKE ?){cur} ORDER BY path LIMIT ?",
        [f"%{term}%", f"%{term}%", int(limit)]))


def sql(reg: BundleRegistry, query: str, bundle: Optional[str] = None) -> list[dict]:
    q = query.lstrip().lower()
    if not (q.startswith("select") or q.startswith("with")):
        raise ValueError("only SELECT/WITH queries are allowed")
    b = reg.get(bundle)
    return _rows(b.con.execute(query))


def get_concept(reg: BundleRegistry, path: str, bundle: Optional[str] = None) -> dict:
    b = reg.get(bundle)
    rows = _rows(b.con.execute(
        "SELECT path, type, title, description, tags, timestamp, body "
        "FROM okf_concept WHERE path = ?", [resolve(b, path)]))
    return rows[0]


def context(reg: BundleRegistry, start: Optional[str] = None, depth: int = 1,
            max_tokens: int = 8000, bundle: Optional[str] = None,
            rank: str = "ppr", query: Optional[str] = None,
            now: Optional[str] = None, current_only: bool = False) -> dict:
    b = reg.get(bundle)
    if start is not None:
        start = resolve(b, start)
    # `now` defaults to the wall clock so a served context blob always carries
    # its SPEC 5.5 staleness notes. Lifecycle is annotated, never used to drop
    # a concept (SPEC 11: surface, do not silently drop).
    if now is None:
        now = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return okf.context(b.con, start=start, depth=depth, max_tokens=max_tokens,
                       rank=rank, query=query, now=now, current_only=current_only)


def computations(reg: BundleRegistry, bundle: Optional[str] = None) -> list[dict]:
    """The bundle's SPEC 10 Attested Computation contracts, from the catalog."""
    b = reg.get(bundle)
    # SPEC 10.2 / 10.3: a value MUST NOT be shown as attested without a runtime
    # and an attester, and a computation that cannot be found makes the concept
    # not attestable. Derived here from what the catalog holds.
    has_target = "target" in _columns(b, "okf_link")
    missing_attester = (
        "EXISTS (SELECT 1 FROM okf_link l WHERE l.src_path = c.path "
        "AND l.kind = 'attester' AND l.target = 'missing')" if has_target else "FALSE")
    return _rows(b.con.execute(
        "SELECT c.path, c.runtime, c.form, c.computation_path, c.computation, "
        "c.n_parameters, c.parameters, c.executor, c.receipt, c.attester, "
        "(coalesce(c.runtime, '') <> '' AND coalesce(c.attester, '') <> '' "
        f"AND c.computation IS NOT NULL AND NOT {missing_attester}) AS attestable "
        "FROM okf_computation c ORDER BY c.path"))


def trust(reg: BundleRegistry, bundle: Optional[str] = None,
          concept: Optional[str] = None) -> list[dict]:
    """SPEC 5 trust tier and lifecycle per concept, from the catalog."""
    b = reg.get(bundle)
    sup = ("(SELECT l.dst_path FROM okf_link l WHERE l.src_path = c.path AND l.resolved "
           "AND l.kind = 'superseded_by' LIMIT 1)" if "kind" in _columns(b, "okf_link")
           else "NULL")
    q = ("SELECT c.path, c.type, c.title, c.status, c.status_raw, "
         f"NOT {_NOT_CURRENT} AS is_current, {sup} AS superseded_by, "
         "c.stale_after, c.trust_tier, c.verified_at, c.verified_by, c.generated_by "
         "FROM okf_concept c WHERE c.reserved = FALSE")
    if concept:
        return _rows(b.con.execute(q + " AND c.path = ?", [resolve(b, concept)]))
    return _rows(b.con.execute(q + " ORDER BY c.path"))


def related(reg: BundleRegistry, concept: str, k: int = 10,
            bundle: Optional[str] = None) -> list:
    b = reg.get(bundle)
    start = resolve(b, concept)
    rows = okf_ppr(b.con, start, k=None)
    # drop the seed and reserved hub pages (index/log) — noise for agents
    return [r for r in rows if r["path"] != start and not r["reserved"]][:int(k)]


def impact(reg: BundleRegistry, concept: str, bundle: Optional[str] = None) -> dict:
    b = reg.get(bundle)
    return okf_impact(b.con, resolve(b, concept))


def backlinks(reg: BundleRegistry, concept: str, bundle: Optional[str] = None) -> list:
    b = reg.get(bundle)
    return okf_backlinks(b.con, resolve(b, concept))


def diff(reg: BundleRegistry, bundle: Optional[str] = None) -> dict:
    b = reg.get(bundle)
    if b.kind == "catalog":
        raise ValueError(
            f"bundle {b.name!r} is a static catalog; drift-diff needs a directory source")
    if b.kind == "remote":
        # What changed upstream since this bundle was fetched: compare the loaded
        # catalog with a fresh fetch, without replacing the cached copy.
        d, _kind, cleanup = okf.fetch(b.source, subdir=b.opts.get("subdir"),
                                      branch=b.opts.get("branch"))
        try:
            return okf_diff(b.con, d, untyped=reg.untyped)
        finally:
            cleanup()
    return okf_diff(b.con, b.path, untyped=reg.untyped)


def doctor(reg: BundleRegistry, bundle: Optional[str] = None,
           stale_days: Optional[int] = None, now: Optional[str] = None) -> dict:
    b = reg.get(bundle)
    return okf_doctor(b.con, now=now, stale_days=stale_days)
