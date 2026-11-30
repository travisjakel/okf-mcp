"""OKF v0.3 surface and remote bundles (0.6.0). Offline: the remote fetch is
replaced by a function that hands back a local directory, so the cache logic is
exercised without the network."""
import os
import shutil
import sys
import textwrap

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import okf  # noqa: E402
from okf_mcp import registry as R  # noqa: E402
from okf_mcp import server as S  # noqa: E402


def write(d, rel, text):
    p = d / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(textwrap.dedent(text), encoding="utf-8", newline="\n")


def make_v03(tmp_path, name="b03"):
    d = tmp_path / name
    write(d, "index.md", """\
        ---
        okf_version: "0.3"
        title: Margins
        description: Margin metrics for the retail book. Use it for margin questions.
        license: CC-BY-4.0
        ---
        # Metrics
        * [Old margin](old.md) - retired
        * [New margin](new.md) - current
        * [Odd status](odd.md) - producer status
        * [Rewritten](rewritten.md) - reviewed before the last change
        * [Calc](calc.md) - a computation with no attester
        """)
    write(d, "README.md", "# Readme\n\nNot a concept.\n")
    write(d, "old.md", """\
        ---
        type: Metric
        title: Old margin
        description: Retired margin definition.
        status: deprecated
        superseded_by: /new.md
        ---
        The old margin formula.
        """)
    write(d, "new.md", """\
        ---
        type: Metric
        title: New margin
        description: Current margin definition.
        status: stable
        ---
        The margin formula in use.
        """)
    write(d, "odd.md", """\
        ---
        type: Metric
        title: Odd status
        description: A status outside the vocabulary.
        status: archived
        ---
        A margin note.
        """)
    write(d, "rewritten.md", """\
        ---
        type: Metric
        title: Rewritten
        description: A human reviewed an earlier text.
        generated: { by: agent/x, at: "2026-06-20T00:00:00Z" }
        verified: { by: "human:ann", at: "2026-06-01T00:00:00Z" }
        ---
        A margin page rewritten after its review.
        """)
    write(d, "calc.md", """\
        ---
        type: Attested Computation
        title: Calc
        description: A computation nobody can attest.
        runtime: sql
        ---
        # Computation

        ```sql
        SELECT 1
        ```
        """)
    return d


@pytest.fixture()
def reg(tmp_path):
    r = R.BundleRegistry(cache_dir=str(tmp_path / "cache"))
    r.add("m", str(make_v03(tmp_path)))
    yield r
    r.close()


def test_list_bundles_carries_bundle_metadata(reg):
    b = R.list_bundles(reg)[0]
    assert b["okf_version"] == "0.3"
    assert b["title"] == "Margins"
    assert b["description"].startswith("Margin metrics for the retail book")
    assert b["license"] == "CC-BY-4.0"
    assert b["n_concepts"] == 5            # README.md is not a concept (SPEC 3.2)


def test_current_only_search_and_context(reg):
    every = [h["path"] for h in R.search(reg, "margin")]
    assert {"old.md", "odd.md", "new.md"} <= set(every)
    cur = [h["path"] for h in R.search(reg, "margin", current_only=True)]
    assert "old.md" not in cur and "odd.md" not in cur and "new.md" in cur
    # rewritten.md carries NO status. Absent means stable (SPEC 5.4), so the
    # filter keeps it; 0.6.0 dropped it (a NULL predicate, not a FALSE one).
    assert "rewritten.md" in cur
    # default context keeps everything and annotates it
    ctx = R.context(reg, max_tokens=10 ** 6)
    assert {"old.md", "odd.md"} <= set(ctx["included"])
    assert "superseded by new.md" in ctx["text"]
    # the filter swaps the deprecated concept for its replacement and says so
    cx = R.context(reg, max_tokens=10 ** 6, current_only=True)
    assert "old.md" not in cx["included"] and "odd.md" not in cx["included"]
    assert cx["replaced"] == [{"from": "old.md", "to": "new.md"}]
    assert cx["excluded"] == ["odd.md"]
    assert cx["included"].count("new.md") == 1


def test_trust_and_attestable(reg):
    t = {r["path"]: r for r in R.trust(reg)}
    assert t["old.md"]["is_current"] is False and t["old.md"]["superseded_by"] == "new.md"
    assert t["odd.md"]["is_current"] is False and t["odd.md"]["status_raw"] == "archived"
    assert t["new.md"]["is_current"] is True
    assert t["rewritten.md"]["status"] is None and t["rewritten.md"]["is_current"] is True
    # SPEC 5.3: a review older than generated.at does not count
    assert t["rewritten.md"]["trust_tier"] == "unverified"
    c = R.computations(reg)
    assert [x["path"] for x in c] == ["calc.md"]
    assert c[0]["attestable"] is False      # no attester (SPEC 10.2)
    assert c[0]["computation"] == "SELECT 1"


def test_untyped_keep(tmp_path):
    d = make_v03(tmp_path, "vault")
    r = R.BundleRegistry(untyped="keep")
    try:
        r.add("v", str(d))
        assert R.list_bundles(r)[0]["n_concepts"] == 6      # README.md read as a concept
    finally:
        r.close()


def test_parse_source():
    url = "https://github.com/org/repo.git"
    assert R.parse_source(url) == (url, {})
    assert R.parse_source(url + "#catalog") == (url, {"subdir": "catalog"})
    assert R.parse_source(url + "#subdir=a/b&branch=main") == (url, {"subdir": "a/b", "branch": "main"})
    # a local path is never split, even with a '#' in it
    assert R.parse_source("./notes#1") == ("./notes#1", {})
    assert R.is_remote("git@github.com:org/repo.git") and not R.is_remote("C:/bundles/x")


def test_remote_bundle_is_cached_and_refreshed(tmp_path, monkeypatch):
    upstream = make_v03(tmp_path, "upstream")
    calls = []

    def fake_fetch(source, subdir=None, branch=None):
        calls.append((source, subdir, branch))
        work = tmp_path / ("fetch%d" % len(calls))
        shutil.copytree(upstream, work)
        return str(work), "git", lambda: shutil.rmtree(work, ignore_errors=True)

    monkeypatch.setattr(okf, "fetch", fake_fetch)
    url = "https://example.org/acme/kb.git#subdir=catalog&branch=main"
    cache = str(tmp_path / "cache")

    r1 = R.BundleRegistry(cache_dir=cache)
    b = r1.add("kb", url)
    assert b.kind == "remote" and b.source == "https://example.org/acme/kb.git"
    assert calls == [("https://example.org/acme/kb.git", "catalog", "main")]
    assert os.path.isfile(os.path.join(b.path, "index.md"))
    row = R.list_bundles(r1)[0]
    assert row["kind"] == "remote" and row["subdir"] == "catalog" and row["fetched_at"]
    assert row["title"] == "Margins"
    r1.close()

    # a second start reads the cache: no fetch
    r2 = R.BundleRegistry(cache_dir=cache)
    r2.add("kb", url)
    assert len(calls) == 1
    assert R.search(r2, "margin")

    # upstream changes: diff sees it (one fetch, cache untouched), refresh loads it
    write(upstream, "extra.md", "---\ntype: Metric\ntitle: Extra\n---\nNew upstream page.\n")
    d = R.diff(r2)
    assert d["added"] == ["extra.md"] and len(calls) == 2
    assert not os.path.exists(os.path.join(r2.get().path, "extra.md"))
    out = r2.refresh()
    assert len(calls) == 3 and out["n_concepts"] == 6 and out["fetched_at"]
    assert R.diff(r2)["identical"] is True
    r2.close()

    # --refresh re-fetches at startup
    r3 = R.BundleRegistry(cache_dir=cache, refresh_remote=True)
    r3.add("kb", url)
    assert len(calls) == 5      # 3, plus the identical-diff fetch, plus this one
    r3.close()


def test_a_failed_fetch_keeps_the_cached_copy(tmp_path, monkeypatch):
    upstream = make_v03(tmp_path, "upstream")
    state = {"fail": False}

    def fake_fetch(source, subdir=None, branch=None):
        if state["fail"]:
            raise RuntimeError("network down")
        work = tmp_path / "fetchwork"
        shutil.rmtree(work, ignore_errors=True)
        shutil.copytree(upstream, work)
        return str(work), "git", lambda: shutil.rmtree(work, ignore_errors=True)

    monkeypatch.setattr(okf, "fetch", fake_fetch)
    r = R.BundleRegistry(cache_dir=str(tmp_path / "cache"))
    r.add("kb", "https://example.org/acme/kb.git")
    state["fail"] = True
    with pytest.raises(RuntimeError):
        r.refresh()
    assert os.path.isfile(os.path.join(r.get().path, "index.md"))
    assert R.search(r, "margin")            # still served from the previous copy
    r.close()


def test_cli_options(tmp_path, monkeypatch, capsys):
    try:
        assert S.main(["--untyped", "sometimes", "x"]) == 2
        assert S.main(["--nope", "x"]) == 2
        assert S.main(["--untyped", "keep"]) == 2       # no bundle given
        assert S.main(["--version"]) == 0
    finally:
        S.reg.untyped = "skip"                          # the registry is module-level
    import okf_mcp
    assert okf_mcp.__version__ in capsys.readouterr().out
