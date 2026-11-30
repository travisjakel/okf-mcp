"""okf-mcp — MCP server exposing okf-ingest's consume verbs as agent tools.

Usage:
    okf-mcp <bundle> [<bundle> ...]

    okf-mcp [--untyped keep] [--refresh] [--cache-dir <dir>] <bundle> ...

Each <bundle> is a directory (an OKF bundle of markdown files), a .duckdb
catalog produced by `okf ingest`, or a remote bundle (a git URL, or an http(s)
tar/zip), optionally prefixed with a name:
    okf-mcp ~/wiki notes=~/vault snapshot=./kb.duckdb
    okf-mcp crossplane=https://github.com/org/repo.git#subdir=catalog

A remote bundle is fetched once into a local cache (~/.cache/okf-mcp, or
$OKF_MCP_CACHE, or --cache-dir) and read from there on later starts, so the
server starts without the network. `#subdir=<path>` and `&branch=<ref>` say
where the bundle is; `--refresh` re-fetches every remote bundle at startup,
and the okf_refresh tool re-fetches one on request.

--untyped keep reads a .md file with no `type` as a concept anyway. Under OKF
v0.3 such a file is not a concept, so a notes vault that was never written as
OKF would otherwise show nothing.

Runs on stdio (the standard MCP local-server transport). Directory bundles are
ingested into disposable in-memory catalogs at startup; sources are never
written to. Register with an MCP client, e.g.:
    claude mcp add okf -- okf-mcp ~/my-bundle
"""
from __future__ import annotations

import datetime
import sys
from typing import Optional

from mcp.server.mcpserver import MCPServer

from . import registry as R

mcp = MCPServer("okf")
reg = R.BundleRegistry()


@mcp.tool()
def okf_list_bundles() -> list[dict]:
    """List the knowledge bundles this server exposes: name, source, concept
    count, and each bundle's own `title`, `description` and `license` (OKF SPEC
    8.1). The description says what the bundle covers and when to use it, so
    read it to choose a bundle. Call this first when unsure which bundle to
    target; every other tool takes an optional `bundle` name and defaults to
    the first bundle."""
    with reg.lock:
        return R.list_bundles(reg)


@mcp.tool()
def okf_search(term: str, bundle: Optional[str] = None, limit: int = 20,
               current_only: bool = False) -> list[dict]:
    """Find concepts whose title or body contains `term` (case-insensitive
    substring). Call this to locate relevant concepts before reading them —
    returns path/type/title/description; follow up with okf_get_concept or
    okf_context on a returned path. Pass current_only=true to leave out
    concepts that are deprecated or whose status is not draft/stable (OKF SPEC
    5.4), when you want only what is current."""
    with reg.lock:
        return R.search(reg, term, bundle, limit, current_only)


@mcp.tool()
def okf_get_concept(path: str, bundle: Optional[str] = None) -> dict:
    """Read one concept (its frontmatter fields and full markdown body). Accepts
    a bundle-relative path ('ops/backups.md') OR a name — resolved like a
    [[wikilink]] by id, alias, title, or filename stem ('agent memory
    architecture' works). Ambiguous names return the candidates."""
    with reg.lock:
        return R.get_concept(reg, path, bundle)


@mcp.tool()
def okf_context(start: Optional[str] = None, depth: int = 1,
                max_tokens: int = 8000, bundle: Optional[str] = None,
                rank: str = "ppr", query: Optional[str] = None,
                now: Optional[str] = None, current_only: bool = False) -> dict:
    """Assemble a curated, index-first context blob: index.md plus the concept
    at `start` (a path or a wikilink-style name — id/alias/title/stem all
    resolve) and its most relevant neighborhood, as one markdown string
    (capped near `max_tokens`). Selection is ranked by exact Personalized
    PageRank over the author's link graph by default — the pages that matter
    most to the topic fill the budget first; pass rank='bfs' for a plain
    depth-limited neighborhood. Or pass `query` (a free-text question)
    INSTEAD of `start`: seed concepts are chosen lexically, then ranked by
    multi-seed PageRank — use this when you don't know which concept to
    start from. Omit both to pack the whole bundle. Each concept that is
    deprecated, draft, stale or unverified carries a one-line note. Pass
    current_only=true to leave out concepts that are not current (deprecated,
    or a status outside draft/stable) and to swap a deprecated concept for the
    replacement its `superseded_by` names; the result then lists what was
    `replaced` and `excluded`."""
    with reg.lock:
        return R.context(reg, start, depth, max_tokens, bundle, rank, query, now,
                         current_only)


@mcp.tool()
def okf_related(concept: str, k: int = 10, bundle: Optional[str] = None) -> list[dict]:
    """The k concepts most relevant to `concept` by link structure (exact
    Personalized PageRank — deterministic, no embeddings, seed excluded).
    Call to discover what else matters about a topic when keyword search
    isn't enough; `concept` accepts a path or a wikilink-style name."""
    with reg.lock:
        return R.related(reg, concept, k, bundle)


@mcp.tool()
def okf_computations(bundle: Optional[str] = None) -> list[dict]:
    """List the bundle's Attested Computations (OKF SPEC 10): the sanctioned way
    to compute each value, with its runtime, its typed parameters, the executor
    that runs it, the receipt fields a run must return, and the attester that
    checks that receipt. Call this before computing a number the bundle already
    defines -- the contract says you may supply VALUES for the declared
    parameters and may not author or edit the computation. Returns the
    computation text itself, so you can see exactly what is sanctioned.
    `attestable` is false when the concept has no runtime, no attester that
    resolves, or no computation that can be found: do not present a value from
    such a concept as attested."""
    with reg.lock:
        return R.computations(reg, bundle)


@mcp.tool()
def okf_trust(concept: Optional[str] = None, bundle: Optional[str] = None) -> list[dict]:
    """Trust and lifecycle for concepts (OKF SPEC 5): `trust_tier` is
    unverified / machine-confirmed / human-reviewed, counting only sign-offs
    made at or after the content last changed, so a review of an earlier text
    does not count. `status` is draft/stable/deprecated, `is_current` is false
    for a deprecated concept or one whose status is outside that vocabulary,
    `superseded_by` is the concept that replaces a deprecated one, and
    `stale_after` is the instant past which the content should be checked again
    before being served. Call this to decide how much weight to give a concept,
    or to find what has gone stale. A `status` value outside the spec's
    vocabulary is reported in `status_raw` and left out of `status` rather
    than guessed at."""
    with reg.lock:
        return R.trust(reg, bundle, concept)


@mcp.tool()
def okf_impact(concept: str, bundle: Optional[str] = None) -> dict:
    """Report what links to and from a concept: outbound links, inbound links
    (backlinks), and the full transitive set of concepts reachable from it.
    Call this to answer 'what depends on X' or 'what breaks if X changes'.
    `concept` accepts a path or a wikilink-style name (id/alias/title/stem)."""
    with reg.lock:
        return R.impact(reg, concept, bundle)


@mcp.tool()
def okf_sql(query: str, bundle: Optional[str] = None) -> list[dict]:
    """Run a read-only SQL (SELECT/WITH) query against the bundle's DuckDB
    catalog. Tables: okf_bundle (okf_version, title, description, license,
    n_concepts, conformant), okf_concept (path, type, title, description, tags,
    timestamp, body, content_hash, status, status_raw, stale_after,
    trust_tier), okf_link (src_path, dst_raw, dst_path, resolved, kind,
    target), okf_validation (path, severity, rule, message), okf_source,
    okf_computation. Use for
    structured questions the other tools don't cover, e.g. counting concepts
    by type or listing everything tagged 'x'."""
    with reg.lock:
        return R.sql(reg, query, bundle)


@mcp.tool()
def okf_diff(bundle: Optional[str] = None) -> dict:
    """Report what changed in a bundle since this server loaded it (or since
    the last okf_refresh): concepts added/removed/changed, type/title changes,
    links added/removed and newly broken/fixed. For a directory bundle this
    reads the files again; for a remote bundle it fetches the source again and
    compares, without replacing the loaded copy. Call this to re-sync your
    understanding after the bundle may have changed; if it shows changes, call
    okf_refresh to load them."""
    with reg.lock:
        return R.diff(reg, bundle)


@mcp.tool()
def okf_refresh(bundle: Optional[str] = None) -> dict:
    """Reload a bundle so the catalog reflects its current content: a
    directory bundle is re-read, a remote bundle is fetched again into the
    local cache and re-read. Call after okf_diff reports changes, or when you
    know the bundle was edited since the server started."""
    with reg.lock:
        return reg.refresh(bundle)


@mcp.tool()
def okf_doctor(bundle: Optional[str] = None, stale_days: Optional[int] = None) -> dict:
    """Health report for a bundle: score (0-100 = % of concepts with zero
    findings), error/warning counts, and per-rule counts (broken links,
    orphans, missing fields, duplicate titles; timestamps older than
    `stale_days` if given). Call before relying heavily on a bundle, or to
    answer 'is this knowledge base healthy'."""
    now = None
    if stale_days is not None:
        now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with reg.lock:
        return R.doctor(reg, bundle, stale_days, now)


def main(argv: Optional[list[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print(__doc__)
        return 0 if args else 2
    if args[0] == "--version":
        from . import __version__
        print(__version__)
        return 0
    # Options may appear anywhere; everything else is a bundle.
    rest, i = [], 0
    while i < len(args):
        a = args[i]
        if a == "--refresh":
            reg.refresh_remote = True
        elif a in ("--untyped", "--cache-dir"):
            if i + 1 >= len(args):
                print(f"{a} needs a value", file=sys.stderr)
                return 2
            if a == "--untyped":
                if args[i + 1] not in ("skip", "keep"):
                    print("--untyped must be skip or keep", file=sys.stderr)
                    return 2
                reg.untyped = args[i + 1]
            else:
                reg.cache_dir = args[i + 1]
            i += 1
        elif a.startswith("--"):
            print(f"unknown option: {a}", file=sys.stderr)
            return 2
        else:
            rest.append(a)
        i += 1
    if not rest:
        print("no bundle given", file=sys.stderr)
        return 2
    for a in rest:
        if "=" in a and not a.split("=", 1)[0].startswith((".", "/", "\\")) \
                and ":" not in a.split("=", 1)[0]:
            name, source = a.split("=", 1)
        else:
            name, source = None, a
        if name is None:
            plain, opts = R.parse_source(source)
            base = plain.rstrip("/\\").replace("\\", "/").rsplit("/", 1)[-1]
            for ext in (".duckdb", ".git", ".tar.gz", ".tgz", ".zip", ".tar"):
                if base.endswith(ext):
                    base = base[:-len(ext)]
                    break
            name = base
        reg.add(name, source)
    try:
        mcp.run()          # stdio transport
    finally:
        reg.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
