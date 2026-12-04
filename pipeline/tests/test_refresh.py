from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import urllib.error
import zipfile
from email.message import Message
from pathlib import Path
from unittest import TestCase, main, mock, skipUnless

from pipeline import config, d1_api, load, validate
from pipeline.discovery import relations as d_relations
from pipeline.ingest import extrait_consolidation_quebec
from pipeline.model import Article, DISPOSITION_SORT_BASE, Division, Law, sort_key
from pipeline.refresh import (
    ErreurAcquisition,
    ErreurPrevol,
    ErreurValidation,
    ParsedCombo,
    apply_refresh,
    build_markdown_report,
    build_sources_manifest,
    diff_combo_d1,
    download_with_retry,
    verify_expected_plan,
)

def _sample_combo(law_id: str = "loi-x", lang: str = "fr", date: str = "2026-10-15",
                  art_text: str = "Texte un.", repealed: int = 0) -> ParsedCombo:
    law = Law(
        id=law_id,
        name_fr="Loi test",
        name_en="Test Act",
        official_cite="RLRQ, c. X-1",
        consol_date_fr=date if lang == "fr" else None,
        consol_date_en=date if lang == "en" else None,
    )
    divs = [
        Division(
            law_id=law_id, lang=lang, kind="chapitre", path="ga:l_i",
            number="I", heading="CHAPITRE UN", parent_path=None, sort_order=1,
        )
    ]
    arts = [
        Article(
            law_id=law_id, lang=lang, number="1", text=art_text,
            division_path="ga:l_i", html="<div id='se:1'>x</div>",
            history="2020, c. 1, a. 1.", repealed=repealed,
        )
    ]
    load.prepare(law, divs, arts, id_base=100)
    rep = validate.validate(law_id, lang, divs, arts)
    return ParsedCombo(law_id=law_id, lang=lang, cfg_law={"id": law_id},
                       law=law, divisions=divs, articles=arts, report=rep)


def _mock_mcp_get_articles(articles_list, args: dict):
    from_b = args["from"]
    to_b = args["to"]
    nums = {a.number for a in articles_list}
    bad = [b for b in (from_b, to_b) if not b[:1].isdigit() and b not in nums]
    if bad:
        return {
            "content": [
                {
                    "type": "text",
                    "text": f"Borne(s) de plage introuvable(s) dans {args['law']} ({args.get('lang', 'fr')}) : {', '.join(bad)}.",
                }
            ],
            "isError": True,
        }
    lo, hi = sorted((sort_key(from_b), sort_key(to_b)))
    rows = [
        {
            "number": a.number,
            "text": a.text,
            "history": a.history,
            "division_path": a.division_path,
            "repealed": bool(a.repealed),
        }
        for a in sorted(articles_list, key=lambda x: (x.sort_key or 0, x.id or 0))
        if lo <= (a.sort_key or 0) <= hi
    ]
    off = int(args.get("offset") or 0)
    lim = int(args.get("limit") or 200)
    page_rows = rows[off : off + lim]
    if not page_rows:
        return {
            "content": [{"type": "text", "text": "Aucun article dans cette plage/liste."}],
            "isError": True,
        }
    return {"structuredContent": {"total": len(rows), "articles": page_rows}}

class _FakeD1:
    name = "fake"

    def __init__(self, *, divs: list[dict], arts: list[dict], aliases: list[dict] | None = None):
        self.divs = divs
        self.arts = arts
        self.aliases = aliases or []
        self.executed_files: list[tuple[str, str]] = []
        self.queries: list[str] = []

    def run(self, sql: str):
        self.queries.append(sql)
        if "FROM divisions d" in sql:
            return self.divs
        if "FROM articles " in sql:
            return [] if "OFFSET 1000" in sql else self.arts
        if "FROM article_numbers" in sql:
            return self.aliases
        return []

    def run_file(self, sql_path: Path):
        self.executed_files.append((sql_path.name, sql_path.read_text(encoding="utf-8")))

class TestExtractionQuebec(TestCase):
    def test_extrait_consolidation_quebec(self):
        html_ok = (
            '<p>Mise à jour au 1 janvier 1999</p>'
            '<div class="text-end">À jour au 1<sup>er</sup> avril 2026</div>'
        )
        self.assertEqual(extrait_consolidation_quebec(html_ok), "2026-04-01")
        html_oct = '<div class="text-end"> À jour au 15 octobre 2026 </div>'
        self.assertEqual(extrait_consolidation_quebec(html_oct), "2026-10-15")
        self.assertIsNone(extrait_consolidation_quebec("<div>sans bannière</div>"))

class TestValidateWitnessDrift(TestCase):
    def _ccq_like(self, *, n_int: int, extra_decimals: int, n_ss: int):
        divs: list[Division] = []
        for kind, count in (
            ("livre", 10), ("titre", 45), ("chapitre", 160), ("section", 270),
            ("sous-section", n_ss), ("niveau6", 86), ("niveau7", 13), ("niveau8", 3),
        ):
            for i in range(count):
                divs.append(Division(
                    law_id="ccq", lang="fr", kind=kind,
                    path=f"ga:{kind}_{i}", number="I", heading=f"{kind} {i}",
                    repealed=1 if (kind == "section" and i < 2) or (kind == "chapitre" and i < 1) or (kind == "sous-section" and i < 1) else 0,
                    sort_order=len(divs),
                ))
        arts: list[Article] = []
        for i in range(1, n_int + 1):
            arts.append(Article(
                law_id="ccq", lang="fr", number=str(i),
                text="(Abrogé)." if i <= 68 else f"Art {i}.",
                division_path="ga:livre_0",
                repealed=1 if i <= 68 else 0,
            ))
        for j in range(1, extra_decimals + 1):
            arts.append(Article(
                law_id="ccq", lang="fr", number=f"100.{j}",
                text=f"Dec {j}.", division_path="ga:livre_0",
            ))
        arts.append(Article(law_id="ccq", lang="fr", number="préliminaire", text="Prélim.", division_path="disp"))
        arts.append(Article(law_id="ccq", lang="fr", number="finales", text="Final.", division_path="disp"))
        return divs, arts

    def test_tolere_hausse_mineure_et_refuse_chute_ou_rupture_structurelle(self):
        exp = validate.EXPECTED[("ccq", "fr")]
        divs, arts = self._ccq_like(
            n_int=exp["int_max"],
            extra_decimals=exp["decimals"] + 1,
            n_ss=exp["div_by_kind"]["sous-section"] + 1,
        )
        rep_strict = validate.validate("ccq", "fr", divs, arts, allow_witness_drift=False)
        self.assertFalse(rep_strict.ok)

        rep_drift = validate.validate("ccq", "fr", divs, arts, allow_witness_drift=True)
        self.assertTrue(rep_drift.ok, "\n".join(rep_drift.lines))
        self.assertGreater(len(rep_drift.witness_deltas), 0)

        divs_sh, arts_sh = self._ccq_like(
            n_int=exp["int_max"] - 25,
            extra_decimals=exp["decimals"],
            n_ss=exp["div_by_kind"]["sous-section"],
        )
        rep_shrink = validate.validate("ccq", "fr", divs_sh, arts_sh, allow_witness_drift=True)
        self.assertFalse(rep_shrink.ok)

        divs[1].path = divs[0].path
        rep_dup = validate.validate("ccq", "fr", divs, arts, allow_witness_drift=True)
        self.assertFalse(rep_dup.ok)

        rep_empty = validate.validate("loi-x", "fr", divs[:1], [arts_sh[-1]], allow_witness_drift=False)
        self.assertFalse(rep_empty.ok)
        self.assertIn("extraction vide", "\n".join(rep_empty.lines))

class TestLoadIncrementalSql(TestCase):
    def test_to_sql_sans_fts_et_metadata_only_invariant_3(self):
        c = _sample_combo("ccq", "fr", date="2026-10-15")
        sql_no_fts = load.to_sql(c.law, c.divisions, c.articles, "fr", rebuild_fts=False)
        self.assertNotIn("articles_fts", sql_no_fts)

        meta_fr = load.metadata_only_sql(c.law, "fr")
        self.assertIn("consol_date_fr=excluded.consol_date_fr", meta_fr)
        self.assertNotIn("consol_date_en=excluded", meta_fr)
        self.assertNotIn("name_en=excluded", meta_fr)
        self.assertNotIn("official_cite_en=excluded", meta_fr)

        fts_sql = load.fts_rebuild_sql()
        self.assertIn("VALUES('rebuild')", fts_sql)
        self.assertIn("VALUES('integrity-check', 1)", fts_sql)
        self.assertEqual(
            load.fts_integrity_check_sql(),
            "INSERT INTO articles_fts(articles_fts, rank) VALUES('integrity-check', 1);\n",
        )

    def test_to_sql_fts_incremental_et_index_fk_sqlite(self):
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.executescript(
                """
                CREATE TABLE laws (
                  id TEXT PRIMARY KEY, name_fr TEXT NOT NULL, name_en TEXT NOT NULL,
                  official_cite TEXT NOT NULL, consol_date_fr TEXT, consol_date_en TEXT,
                  fonction TEXT, forum TEXT, scope_fr TEXT, parent_law_id TEXT, name_norm TEXT,
                  official_cite_en TEXT, chapter TEXT, jurisdiction TEXT NOT NULL DEFAULT 'qc',
                  in_force INTEGER NOT NULL DEFAULT 1, last_amended TEXT,
                  unit TEXT NOT NULL DEFAULT 'article',
                  source TEXT NOT NULL DEFAULT 'epub',
                  domain TEXT NOT NULL DEFAULT 'core'
                );
                CREATE TABLE divisions (
                  id INTEGER PRIMARY KEY, law_id TEXT NOT NULL REFERENCES laws(id),
                  lang TEXT NOT NULL, kind TEXT NOT NULL, number TEXT, heading TEXT,
                  history TEXT, path TEXT NOT NULL, repealed INTEGER NOT NULL DEFAULT 0,
                  parent_id INTEGER REFERENCES divisions(id), sort_order INTEGER NOT NULL,
                  heading_norm TEXT
                );
                CREATE TABLE articles (
                  id INTEGER PRIMARY KEY, law_id TEXT NOT NULL REFERENCES laws(id),
                  lang TEXT NOT NULL, number TEXT NOT NULL, sort_key INTEGER NOT NULL,
                  division_id INTEGER REFERENCES divisions(id), division_path TEXT NOT NULL,
                  text TEXT NOT NULL, html TEXT, history TEXT, repealed INTEGER NOT NULL DEFAULT 0,
                  marginal_note TEXT, footnotes TEXT, links TEXT
                );
                CREATE TABLE article_numbers (
                  law_id TEXT NOT NULL REFERENCES laws(id), lang TEXT NOT NULL,
                  number TEXT NOT NULL, article_id INTEGER NOT NULL REFERENCES articles(id),
                  PRIMARY KEY (law_id, lang, number)
                );
                CREATE INDEX idx_art_lookup ON articles(law_id, lang, number);
                CREATE VIRTUAL TABLE articles_fts USING fts5(
                  text, marginal_note, law_id UNINDEXED, lang UNINDEXED, number UNINDEXED,
                  content='articles', content_rowid='id'
                );
                """
            )
            mig_0006 = (config.REPO_ROOT / "migrations" / "0006_fk_indexes.sql").read_text(
                encoding="utf-8"
            )
            conn.executescript(mig_0006)

            c_ccq_1 = _sample_combo("ccq", "fr", date="2026-04-07", art_text="Ancien vocable.")
            c_ccq_1.articles[0].alias_numbers = ["1"]
            load.prepare(c_ccq_1.law, c_ccq_1.divisions, c_ccq_1.articles, id_base=10)
            c_cpc = _sample_combo("cpc", "fr", date="2026-04-07", art_text="Témoin intangible.")
            load.prepare(c_cpc.law, c_cpc.divisions, c_cpc.articles, id_base=50000)

            conn.executescript(load.to_sql(c_ccq_1.law, c_ccq_1.divisions, c_ccq_1.articles, "fr", rebuild_fts=True))
            conn.executescript(load.to_sql(c_cpc.law, c_cpc.divisions, c_cpc.articles, "fr", rebuild_fts=True))
            conn.executescript(load.fts_integrity_check_sql())

            c_ccq_2 = _sample_combo("ccq", "fr", date="2026-10-15", art_text="Nouvelle rédaction.")
            c_ccq_2.articles[0].alias_numbers = ["1"]
            load.prepare(c_ccq_2.law, c_ccq_2.divisions, c_ccq_2.articles, id_base=10)
            conn.executescript(load.to_sql(c_ccq_2.law, c_ccq_2.divisions, c_ccq_2.articles, "fr", rebuild_fts=True))
            conn.executescript(load.fts_integrity_check_sql())

            old_hits = conn.execute(
                "SELECT number FROM articles_fts WHERE articles_fts MATCH '{text}: Ancien'"
            ).fetchall()
            new_hits = conn.execute(
                "SELECT law_id, number FROM articles_fts WHERE articles_fts MATCH '{text}: Nouvelle'"
            ).fetchall()
            other_hits = conn.execute(
                "SELECT law_id, number FROM articles_fts WHERE articles_fts MATCH '{text}: intangible'"
            ).fetchall()
            self.assertEqual(old_hits, [])
            self.assertEqual(new_hits, [("ccq", "1")])
            self.assertEqual(other_hits, [("cpc", "1")])

            plan_art = conn.execute(
                "EXPLAIN QUERY PLAN SELECT 1 FROM articles WHERE division_id = 10"
            ).fetchall()
            plan_num = conn.execute(
                "EXPLAIN QUERY PLAN SELECT 1 FROM article_numbers WHERE article_id = 10"
            ).fetchall()
            self.assertIn("idx_art_division_id", str(plan_art))
            self.assertIn("idx_art_num_article_id", str(plan_num))
        finally:
            conn.close()

class TestDiffEtApply(TestCase):
    def _stored_from(self, combo: ParsedCombo):
        law = combo.law
        stored_law = {
            "id": law.id,
            "name_fr": law.name_fr,
            "name_en": law.name_en,
            "official_cite": law.official_cite,
            "consol_date_fr": law.consol_date_fr,
            "consol_date_en": law.consol_date_en,
            "name_norm": law.name_norm,
            "official_cite_en": law.official_cite_en,
            "chapter": law.chapter,
            "jurisdiction": law.jurisdiction,
            "in_force": law.in_force,
            "last_amended": law.last_amended,
            "unit": law.unit,
            "source": law.source,
            "domain": law.domain,
        }
        divs = [
            {
                "kind": d.kind, "number": d.number, "heading": d.heading,
                "history": d.history, "path": d.path, "repealed": d.repealed,
                "parent_path": d.parent_path, "sort_order": d.sort_order,
                "heading_norm": d.heading_norm,
            }
            for d in combo.divisions
        ]
        arts = [
            {
                "number": a.number, "sort_key": a.sort_key, "division_path": a.division_path,
                "text": a.text, "html": a.html, "history": a.history, "repealed": a.repealed,
                "marginal_note": a.marginal_note, "footnotes": a.footnotes, "links": a.links,
            }
            for a in combo.articles
        ]
        return stored_law, divs, arts

    def test_diff_combo_d1_classe_unchanged_metadata_only_et_content_changed(self):
        c = _sample_combo("loi-x", "fr", date="2026-10-15", art_text="Identique.")
        stored_law, divs, arts = self._stored_from(c)
        db = _FakeD1(divs=divs, arts=arts)

        self.assertEqual(diff_combo_d1(db, c, stored_law).status, "unchanged")

        stored_law_old = dict(stored_law, consol_date_fr="2026-04-07")
        d_meta = diff_combo_d1(db, c, stored_law_old)
        self.assertEqual(d_meta.status, "metadata_only")
        self.assertEqual(d_meta.old_consol_date, "2026-04-07")
        self.assertEqual(d_meta.new_consol_date, "2026-10-15")

        c_mod = _sample_combo("loi-x", "fr", date="2026-10-15", art_text="(Abrogé).", repealed=1)
        d_mod = diff_combo_d1(db, c_mod, stored_law_old)
        self.assertEqual(d_mod.status, "content_changed")
        self.assertEqual(d_mod.repealed_articles, ["1"])
        self.assertEqual(d_mod.modified_articles[0][0], "1")

        md = build_markdown_report([c_mod], [d_mod], lims_sha="a" * 40, warnings=[], staging_verified=True)
        self.assertIn("`content_changed`", md)
        self.assertIn("`" + "a" * 40 + "`", md)

    def test_apply_refresh_prevol_bloque_toute_ecriture_d1(self):
        c = _sample_combo("loi-x", "fr", date="2026-10-15", art_text="Modifié.")
        stored_law, divs, arts = self._stored_from(_sample_combo("loi-x", "fr", date="2026-04-07", art_text="Ancien."))
        db = _FakeD1(divs=divs, arts=arts)
        diff = diff_combo_d1(db, c, stored_law)

        bookmark_called = False

        def fail_ping(_u, _t, _l, _k):
            raise ErreurPrevol("backfill indisponible")

        def track_bookmark():
            nonlocal bookmark_called
            bookmark_called = True
            return "bm"

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"BACKFILL_TOKEN": "tok"}):
            with self.assertRaises(ErreurPrevol):
                apply_refresh(
                    db, [c], [diff],
                    target="cloud", full_corpus=False, out_dir=Path(tmp),
                    ping_fn=fail_ping, bookmark_fn=track_bookmark,
                )
        self.assertEqual(db.executed_files, [])
        self.assertFalse(bookmark_called)

    def test_apply_refresh_cloud_enchaîne_full_et_incremental_et_fts_par_bascule(self):
        c_fr = _sample_combo("loi-x", "fr", date="2026-10-15", art_text="Nouveau texte.")
        c_meta = _sample_combo("loi-z", "fr", date="2026-10-15", art_text="Same.")
        c_en = _sample_combo("loi-y", "en", date="2026-10-15", art_text="Same.")
        s_fr, d_fr, a_fr = self._stored_from(_sample_combo("loi-x", "fr", date="2026-04-07", art_text="Ancien texte."))
        s_meta, d_meta, a_meta = self._stored_from(_sample_combo("loi-z", "fr", date="2026-04-07", art_text="Same."))
        s_en, d_en, a_en = self._stored_from(_sample_combo("loi-y", "en", date="2026-04-07", art_text="Same."))
        db = _FakeD1(divs=[], arts=[])

        diff_fr = diff_combo_d1(_FakeD1(divs=d_fr, arts=a_fr), c_fr, s_fr)
        diff_meta = diff_combo_d1(_FakeD1(divs=d_meta, arts=a_meta), c_meta, s_meta)
        diff_en = diff_combo_d1(_FakeD1(divs=d_en, arts=a_en), c_en, s_en)

        events: list[str] = []
        sql_contents: dict[str, str] = {}

        def fake_ping(_u, _t, law, kind):
            events.append(f"ping:{law}:{kind}")
            return (True, 0 if law == "loi-x" else 10)

        def fake_bookmark():
            events.append("bookmark")
            return "bm-123"

        def fake_backfill(args, **_kw):
            events.append("backfill:" + " ".join(args))

        def record_run_file(sql_path: Path):
            events.append("sql:" + sql_path.name)
            sql_contents[sql_path.name] = sql_path.read_text(encoding="utf-8")

        db.run_file = record_run_file  # type: ignore[method-assign]

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"BACKFILL_TOKEN": "tok"}):
            res = apply_refresh(
                db, [c_fr, c_meta, c_en], [diff_fr, diff_meta, diff_en],
                target="cloud", full_corpus=False, out_dir=Path(tmp),
                ping_fn=fake_ping, bookmark_fn=fake_bookmark, backfill_fn=fake_backfill,
            )

        self.assertEqual(res["bookmark"], "bm-123")
        self.assertEqual(res["applied_meta"], 2)
        self.assertEqual(res["applied_content"], 1)
        self.assertEqual(res["vector_laws"], ["loi-x", "loi-z"])
        self.assertNotIn("VALUES('rebuild')", sql_contents["loi-x-fr.sql"])
        self.assertIn("SELECT 'delete', id, text, marginal_note", sql_contents["loi-x-fr.sql"])
        self.assertIn("INSERT INTO articles_fts(rowid, text, marginal_note", sql_contents["loi-x-fr.sql"])
        self.assertEqual(events, [
            "ping:loi-x:articles",
            "ping:loi-x:divisions",
            "ping:loi-z:articles",
            "ping:loi-z:divisions",
            "bookmark",
            "sql:metadata-1.sql",
            "sql:loi-x-fr.sql",
            "sql:fts-check.sql",
            "backfill:--laws loi-x --mode full --prune",
            "backfill:--laws loi-z --mode incremental --prune",
        ])

    def test_verify_expected_plan_refuse_toute_derive_source(self):
        c = _sample_combo("loi-x", "fr", date="2026-10-15")
        c.source_sha256 = "abc123"
        expected = {"lims_sha": None, "sources": build_sources_manifest([c])}
        verify_expected_plan([c], None, expected)

        c.source_sha256 = "modified"
        with self.assertRaises(ErreurPrevol):
            verify_expected_plan([c], None, expected)

        c.source_sha256 = "abc123"
        c.law.consol_date_fr = "2026-11-01"
        with self.assertRaises(ErreurPrevol):
            verify_expected_plan([c], None, expected)

    def test_reprise_refresh_state_meme_si_d1_unchanged(self):
        c = _sample_combo("loi-x", "fr", date="2026-10-15", art_text="Identique.")
        stored_law, divs, arts = self._stored_from(c)

        class _PendingD1(_FakeD1):
            def __init__(self):
                super().__init__(divs=divs, arts=arts)
                self.pending = json.dumps({
                    "vector_laws": ["loi-x"],
                    "discovery_laws": ["loi-x"],
                    "full_corpus": False,
                    "fts_dirty": True,
                    "relations_dirty": False,
                })

            def run(self, sql: str):
                self.queries.append(sql)
                if "SELECT value FROM refresh_state" in sql and self.pending:
                    return [{"value": self.pending}]
                if "DELETE FROM refresh_state" in sql:
                    self.pending = ""
                    return []
                return super().run(sql)

        db = _PendingD1()
        diff = diff_combo_d1(db, c, stored_law)
        self.assertEqual(diff.status, "unchanged")

        events: list[str] = []
        db.run_file = lambda p: events.append("sql:" + p.name)  # type: ignore[method-assign]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"BACKFILL_TOKEN": "tok"}):
            res = apply_refresh(
                db, [c], [diff],
                target="cloud", full_corpus=False, out_dir=Path(tmp),
                ping_fn=lambda _u, _t, _l, _k: (True, 5),
                bookmark_fn=lambda: "bm-resumed",
                backfill_fn=lambda args, **_kw: events.append("backfill:" + " ".join(args)),
            )

        self.assertEqual(res["vector_laws"], ["loi-x"])
        self.assertEqual(events, [
            "sql:fts-check.sql",
            "backfill:--laws loi-x --mode incremental --prune",
        ])
        self.assertEqual(db.pending, "")

    def test_fts_check_en_echec_bascule_sur_fts_rebuild(self):
        c = _sample_combo("loi-x", "fr", date="2026-10-15", art_text="Identique.")
        stored_law, divs, arts = self._stored_from(c)

        class _FailingCheckD1(_FakeD1):
            def __init__(self):
                super().__init__(divs=divs, arts=arts)
                self.pending = json.dumps({
                    "vector_laws": ["loi-x"],
                    "discovery_laws": ["loi-x"],
                    "full_corpus": False,
                    "fts_dirty": True,
                    "relations_dirty": False,
                })

            def run(self, sql: str):
                if "SELECT value FROM refresh_state" in sql and self.pending:
                    return [{"value": self.pending}]
                if "DELETE FROM refresh_state" in sql:
                    self.pending = ""
                    return []
                return super().run(sql)

        db = _FailingCheckD1()
        diff = diff_combo_d1(db, c, stored_law)
        events: list[str] = []

        def run_file_with_check_failure(p: Path):
            events.append("sql:" + p.name)
            if p.name == "fts-check.sql":
                raise d1_api.D1Error("database disk image is malformed")

        db.run_file = run_file_with_check_failure  # type: ignore[method-assign]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"BACKFILL_TOKEN": "tok"}):
            apply_refresh(
                db, [c], [diff],
                target="cloud", full_corpus=False, out_dir=Path(tmp),
                ping_fn=lambda _u, _t, _l, _k: (True, 5),
                bookmark_fn=lambda: "bm-fallback",
                backfill_fn=lambda args, **_kw: events.append("backfill:" + " ".join(args)),
            )

        self.assertEqual(events, [
            "sql:fts-check.sql",
            "sql:fts-rebuild.sql",
            "backfill:--laws loi-x --mode incremental --prune",
        ])

    def test_relations_only_laws_preserve_autres_lois_auto(self):
        db = _FakeD1(divs=[], arts=[])
        with tempfile.TemporaryDirectory() as tmp:
            epub = Path(tmp) / "C-73.2-R.6-fr.epub"
            with zipfile.ZipFile(epub, "w") as zf:
                zf.writestr("page1.xhtml", "<html><body><p>Texte</p></body></html>")
            d_relations.build(db, samples_dir=Path(tmp), only_laws={"c-73.2-r.6"})
        deletes = [q for q in db.queries if "DELETE FROM law_relations" in q]
        self.assertEqual(
            deletes,
            ["DELETE FROM law_relations WHERE source = 'auto' AND from_law_id IN ('c-73.2-r.6')"],
        )

    def test_diff_combo_d1_refuse_chute_anormale_sur_autre_loi(self):
        c_old = _sample_combo("loi-z", "fr", date="2026-04-07")
        c_old.articles = [
            Article(law_id="loi-z", lang="fr", number=str(i), text=f"Art {i}.",
                    division_path="ga:l_i", html="<div>x</div>", history=None, repealed=0)
            for i in range(1, 15)
        ]
        load.prepare(c_old.law, c_old.divisions, c_old.articles, id_base=100)
        stored_law, divs, arts = self._stored_from(c_old)

        c_shrunk = _sample_combo("loi-z", "fr", date="2026-10-15")
        db = _FakeD1(divs=divs, arts=arts)
        with self.assertRaises(ErreurValidation):
            diff_combo_d1(db, c_shrunk, stored_law)

    def test_diff_combo_d1_detecte_changement_links(self):
        c_old = _sample_combo("loi-pdf", "fr", date="2026-01-01", art_text="Texte.")
        c_old.law.source = "pdf"
        c_old.articles[0].links = '[{"label":"L","url":"https://example.org"}]'
        stored_law, divs, arts = self._stored_from(c_old)

        c_new = _sample_combo("loi-pdf", "fr", date="2026-01-01", art_text="Texte.")
        c_new.law.source = "pdf"
        c_new.articles[0].links = '[{"label":"L","url":"https://example.org/v2"}]'
        db = _FakeD1(divs=divs, arts=arts)
        diff = diff_combo_d1(db, c_new, stored_law)
        self.assertEqual(diff.status, "content_changed")
        self.assertEqual(len(diff.modified_articles), 1)

    def test_acquire_all_pdf_fr_only_saute_en(self):
        from pipeline import refresh as R

        c_fr = _sample_combo("pdf-test", "fr", date="2026-02-23", art_text="Directive.")
        c_fr.law.source = "pdf"
        cfg_pdf = {
            "id": "pdf-test",
            "source": "pdf",
            "jurisdiction": "qc",
            "name_fr": "Directives test",
            "name_en": "Directives test",
            "official_cite": "Dir. test",
            "fonction": "directive",
            "langs": ["fr"],
            "pdf": {"fr": "dummy.pdf"},
            "consolidation_source": {"fr": "https://example.org/doc.pdf"},
        }

        class _FakeBilan:
            source_sha256 = "deadbeef"
            span_accounting = {"total": 10, "accounted": 10, "unclassified": 0}
            toc_titles = ["CHAPITRE UN"]
            toc_exempt_headings: list[str] = []

        c_fr.divisions[0].path = "ph1:1"
        c_fr.articles[0].division_path = "ph1:1"
        with mock.patch("pipeline.config.load_all_laws", return_value=[cfg_pdf]):
            with mock.patch(
                "pipeline.ingest._acquiert_pdf",
                return_value=(c_fr.divisions, c_fr.articles, _FakeBilan()),
            ) as m_acq:
                combos, _sha, warnings = R.acquire_all(law_ids=["pdf-test"])
        self.assertEqual(len(combos), 1)
        self.assertEqual(combos[0].lang, "fr")
        self.assertEqual(m_acq.call_count, 1)
        self.assertEqual(warnings, [])

    def test_acquire_all_pdf_respecte_skip_toc_parity_et_strip_parentheticals(self):
        from pipeline import refresh as R

        c_skip = _sample_combo("pdf-skip", "fr", date="2026-02-23", art_text="Directive.")
        c_skip.law.source = "pdf"
        c_skip.divisions[0].path = "ph1:1"
        c_skip.articles[0].division_path = "ph1:1"
        cfg_skip = {
            "id": "pdf-skip", "source": "pdf", "jurisdiction": "qc",
            "name_fr": "Skip", "name_en": "Skip", "official_cite": "Skip",
            "fonction": "directive", "langs": ["fr"], "pdf": {"fr": "dummy.pdf"},
        }

        class _BilanSkip:
            source_sha256 = "abc"
            span_accounting = {"total": 5, "accounted": 5, "unclassified": 0}
            toc_titles: list[str] = []
            toc_exempt_headings: list[str] = []
            skip_toc_parity = True
            toc_strip_parentheticals = False

        with mock.patch("pipeline.config.load_all_laws", return_value=[cfg_skip]):
            with mock.patch("pipeline.ingest._acquiert_pdf", return_value=(c_skip.divisions, c_skip.articles, _BilanSkip())):
                combos, _sha, _w = R.acquire_all(law_ids=["pdf-skip"])
        self.assertEqual(len(combos), 1)
        self.assertTrue(combos[0].report.ok)

        c_strip = _sample_combo("pdf-strip", "fr", date="2026-02-23", art_text="Directive.")
        c_strip.law.source = "pdf"
        c_strip.divisions[0].path = "ph1:1"
        c_strip.divisions[0].heading = "CHAPITRE UN (art. 51 C.p.c.)"
        c_strip.articles[0].division_path = "ph1:1"
        cfg_strip = dict(cfg_skip, id="pdf-strip")

        class _BilanStrip:
            source_sha256 = "def"
            span_accounting = {"total": 5, "accounted": 5, "unclassified": 0}
            toc_titles = ["CHAPITRE UN"]
            toc_exempt_headings: list[str] = []
            skip_toc_parity = False
            toc_strip_parentheticals = True

        with mock.patch("pipeline.config.load_all_laws", return_value=[cfg_strip]):
            with mock.patch("pipeline.ingest._acquiert_pdf", return_value=(c_strip.divisions, c_strip.articles, _BilanStrip())):
                combos_s, _sha, _w = R.acquire_all(law_ids=["pdf-strip"])
        self.assertEqual(len(combos_s), 1)
        self.assertTrue(combos_s[0].report.ok)

    def test_exclude_pdf_ignore_entrees_pdf_et_desactive_full_corpus(self):
        from pipeline import refresh as R

        c_lims = _sample_combo("ca-l-1", "fr", date="2026-10-01", art_text="Texte fédéral.")
        c_lims.law.source = "lims"
        c_lims.law.jurisdiction = "ca"
        cfg_pdf = {
            "id": "qccs-dist-mtl", "source": "pdf", "jurisdiction": "qc",
            "name_fr": "Directive", "name_en": "Directive", "official_cite": "Dir.",
            "fonction": "directive", "langs": ["fr"], "pdf": {"fr": "absent.pdf"},
        }
        cfg_lims = {
            "id": "ca-l-1", "source": "lims", "jurisdiction": "ca",
            "name_fr": "Loi LIMS", "name_en": "LIMS Act", "official_cite": "L.R.C.",
            "langs": ["fr"],
        }

        class _BilanLims:
            source_sha256 = "1234"
            numeros_refuses: set[str] = set()

        with tempfile.TemporaryDirectory() as tmp_out:
            with mock.patch("pipeline.config.load_all_laws", return_value=[cfg_pdf, cfg_lims]), \
                 mock.patch("pipeline.refresh.ensure_lims_repo", return_value="deadbeef"), \
                 mock.patch("pipeline.ingest._acquiert_pdf", side_effect=AssertionError("PDF ne doit pas être acquis")), \
                 mock.patch("pipeline.ingest._acquiert_lims", return_value=(c_lims.divisions, c_lims.articles, _BilanLims())), \
                 mock.patch(
                     "pipeline.refresh.diff_all_mcp",
                     return_value=[
                         R.ComboDiff(
                             law_id="ca-l-1", lang="fr", status="unchanged",
                             old_consol_date="2026-10-01", new_consol_date="2026-10-01",
                         ),
                         R.ComboDiff(
                             law_id="ca-l-1", lang="en", status="unchanged",
                             old_consol_date="2026-10-01", new_consol_date="2026-10-01",
                         ),
                     ],
                 ):
                rc = R.main([
                    "--mode", "prepare",
                    "--exclude-pdf",
                    "--ensure-lims-repo",
                    "--compare-mcp",
                    "--out-dir", tmp_out,
                ])
            self.assertEqual(rc, 0)
            plan = json.loads((Path(tmp_out) / "refresh-plan.json").read_text(encoding="utf-8"))
            self.assertFalse(plan["full_corpus"])
            self.assertEqual(list(plan["sources"].keys()), ["ca-l-1|fr", "ca-l-1|en"])
            self.assertTrue(any("source='pdf'" in w for w in plan["warnings"]))

    def test_sync_discovery_inclut_pdf_reglement_dans_qc_targeted(self):
        from pipeline import refresh as R

        db = _FakeD1(divs=[], arts=[])
        with mock.patch("pipeline.discovery.load.seed_laws"), \
             mock.patch("pipeline.discovery.load.validate", return_value=[]), \
             mock.patch("pipeline.discovery.relations.epubs_manquants", return_value=[]), \
             mock.patch("pipeline.discovery.relations.build") as m_rel:
            R._sync_discovery_and_relations(
                db,
                target="local",
                full_corpus=False,
                targeted_ids={"v-1.1-r.10"},
                relations_dirty=True,
                samples_dir=None,
            )
        m_rel.assert_called_once()
        self.assertEqual(m_rel.call_args.kwargs.get("only_laws"), {"v-1.1-r.10"})

    @skipUnless(
        all(
            (config.SAMPLES_DIR / cfg["pdf"]["fr"]).exists()
            for cfg in config.load_all_laws()
            if cfg.get("source") == "pdf"
        ),
        "PDF vague 1 absents de pipeline/samples/",
    )
    def test_acquire_all_tous_les_15_pdf_reels(self):
        from pipeline import ingest as I
        from pipeline import refresh as R

        cfgs = [cfg for cfg in config.load_all_laws() if cfg.get("source") == "pdf"]
        by_id = {cfg["id"]: cfg for cfg in cfgs}
        pdf_ids = [cfg["id"] for cfg in cfgs]
        self.assertEqual(len(pdf_ids), 15)
        with tempfile.TemporaryDirectory() as tmp_out:
            with mock.patch.object(I, "OUT_DIR", Path(tmp_out)):
                for lid in pdf_ids:
                    combos, _sha, warnings = R.acquire_all(law_ids=[lid])
                    expected_langs = by_id[lid].get("langs") or ["fr"]
                    self.assertEqual(len(combos), len(expected_langs), lid)
                    for combo in combos:
                        self.assertTrue(combo.report.ok, f"{lid}/{combo.lang}: {combo.report.lines}")
                    self.assertEqual(warnings, [], lid)

    def test_diff_all_mcp_inclut_annexes_disposition_sort_base_et_get_division(self):
        from pipeline.model import DISPOSITION_SORT_BASE, sort_key
        from pipeline import refresh as R

        law_a = Law(
            id="qccs-dist-mtl", name_fr="Directives", name_en="Directives",
            official_cite="Directives C.S. (District de Montréal)",
            consol_date_fr="2026-02-23", source="pdf", unit="paragraphe",
        )
        divs_a = [
            Division(law_id="qccs-dist-mtl", lang="fr", kind="partie", path="ph1:1", heading="DIRECTIVES", sort_order=1),
            Division(law_id="qccs-dist-mtl", lang="fr", kind="annexe", path="ps:1", heading="ANNEXES", sort_order=2),
        ]
        arts_a = [
            Article(law_id="qccs-dist-mtl", lang="fr", number="1", text="Texte 1.", division_path="ph1:1", sort_key=sort_key("1")),
            Article(law_id="qccs-dist-mtl", lang="fr", number="annexe-division-1", text="Formulaire 1.", division_path="ps:1", sort_key=DISPOSITION_SORT_BASE),
        ]
        load.prepare(law_a, divs_a, arts_a, id_base=100)
        combo_a = ParsedCombo(
            law_id="qccs-dist-mtl", lang="fr",
            cfg_law={"id": "qccs-dist-mtl", "source": "pdf", "jurisdiction": "qc"},
            law=law_a, divisions=divs_a, articles=arts_a,
            report=validate.validate("qccs-dist-mtl", "fr", divs_a, arts_a),
        )

        law_b = Law(
            id="qccs-div-mtl", name_fr="Div Mtl", name_en="Div Mtl",
            official_cite="Directives C.S. (Division de Montréal)",
            consol_date_fr="2026-01-01", source="pdf", unit="paragraphe",
        )
        divs_b = [
            Division(law_id="qccs-div-mtl", lang="fr", kind="partie", path="ph1:1", heading="CORPS", sort_order=1),
            Division(law_id="qccs-div-mtl", lang="fr", kind="annexe", path="ps:1", heading="ANNEXES", sort_order=2),
        ]
        arts_b = [
            Article(law_id="qccs-div-mtl", lang="fr", number="1", text="Texte 1.", division_path="ph1:1", sort_key=sort_key("1")),
            Article(law_id="qccs-div-mtl", lang="fr", number="annexe-division-1", text="Formulaire 1.", division_path="ps:1", sort_key=DISPOSITION_SORT_BASE + 1_000_000),
        ]
        load.prepare(law_b, divs_b, arts_b, id_base=200)
        combo_b = ParsedCombo(
            law_id="qccs-div-mtl", lang="fr",
            cfg_law={"id": "qccs-div-mtl", "source": "pdf", "jurisdiction": "qc"},
            law=law_b, divisions=divs_b, articles=arts_b,
            report=validate.validate("qccs-div-mtl", "fr", divs_b, arts_b),
        )

        class _FakeMcp:
            def __init__(self):
                self.calls: list[tuple[str, dict]] = []

            def connect(self):
                pass

            def call_tool(self, name: str, args: dict):
                self.calls.append((name, args))
                if name == "list_laws":
                    return {"structuredContent": {"laws": [
                        {"id": "qccs-dist-mtl", "name_fr": "Directives", "official_cite": "Directives C.S. (District de Montréal)", "consol_date_fr": "2026-02-23", "article_count": 2},
                        {"id": "qccs-div-mtl", "name_fr": "Div Mtl", "official_cite": "Directives C.S. (Division de Montréal)", "consol_date_fr": "2026-01-01", "article_count": 2},
                    ]}}
                lid = args["law"]
                if name == "get_structure":
                    ds = divs_a if lid == "qccs-dist-mtl" else divs_b
                    return {"structuredContent": {"tree": [
                        {"path": d.path, "kind": d.kind, "number": d.number, "heading": d.heading, "repealed": False, "children": []}
                        for d in ds
                    ]}}
                if name == "get_articles":
                    src = arts_a if lid == "qccs-dist-mtl" else arts_b
                    return _mock_mcp_get_articles(src, args)
                if name == "get_division":
                    src = arts_a if lid == "qccs-dist-mtl" else arts_b
                    p = args["path"]
                    rows = [
                        {"number": a.number, "text": a.text, "history": a.history, "division_path": a.division_path, "repealed": bool(a.repealed)}
                        for a in src if a.division_path == p
                    ]
                    return {"structuredContent": {"articles": rows, "pagination": {"total": len(rows)}}}
                raise AssertionError(f"outil inattendu : {name}")

        client = _FakeMcp()
        with mock.patch("pipeline.refresh.McpReadClient", return_value=client):
            diffs = R.diff_all_mcp([combo_a, combo_b], "https://legislation.test/mcp", deep_mcp=True)
        self.assertEqual([d.status for d in diffs], ["unchanged", "unchanged"])
        self.assertEqual(diffs[0].added_articles, [])
        self.assertEqual(diffs[1].added_articles, [])
        self.assertIn(("list_laws", {"domains": ["all"], "structure": False, "lang": "fr"}), client.calls)
        get_art_bounds = [(a["from"], a["to"]) for n, a in client.calls if n == "get_articles"]
        self.assertEqual(get_art_bounds, [("0", "0-fin"), ("0", "0-fin")])

    def test_apply_refresh_relations_dirty_pour_pdf_reglement_seul(self):
        from pipeline import refresh as R

        c_old = _sample_combo("v-1.1-r.10", "fr", date="2026-01-01", art_text="Ancien texte.")
        c_old.law.source = "pdf"
        c_old.cfg_law = {"id": "v-1.1-r.10", "source": "pdf", "fonction": "reglement", "jurisdiction": "qc"}
        stored_law, divs, arts = self._stored_from(c_old)

        c_new = _sample_combo("v-1.1-r.10", "fr", date="2026-07-04", art_text="Nouveau texte.")
        c_new.law.source = "pdf"
        c_new.cfg_law = {"id": "v-1.1-r.10", "source": "pdf", "fonction": "reglement", "jurisdiction": "qc"}
        db = _FakeD1(divs=divs, arts=arts)
        diff = diff_combo_d1(db, c_new, stored_law)
        self.assertEqual(diff.status, "content_changed")

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("pipeline.refresh._sync_discovery_and_relations") as m_sync:
                apply_refresh(
                    db, [c_new], [diff],
                    target="local", full_corpus=False, out_dir=Path(tmp),
                )
        m_sync.assert_called_once()
        self.assertIs(m_sync.call_args.kwargs.get("relations_dirty"), True)

    def test_load_to_sql_decoupe_links_et_history_depassant_100ko(self):
        huge_links = json.dumps(
            [{"label": f"Lien {i}", "url": f"https://example.org/doc/{i:04d}/{'x' * 80}"} for i in range(1100)],
            ensure_ascii=False,
        )
        huge_hist = "Modification : " + ("A.M. 2026-01, a. 1 ; " * 5500)
        self.assertGreater(len(huge_links.encode("utf-8")), 100_000)
        self.assertGreater(len(huge_hist.encode("utf-8")), 100_000)

        law = Law(id="qccs-big", name_fr="Big", name_en="Big", official_cite="Big", source="pdf")
        divs = [Division(law_id="qccs-big", lang="fr", kind="partie", path="ph1:1", heading="H", history=huge_hist, sort_order=1)]
        arts = [Article(
            law_id="qccs-big", lang="fr", number="1", text="Texte court.",
            division_path="ph1:1", html="<p>x</p>", history=huge_hist, links=huge_links,
        )]
        load.prepare(law, divs, arts, id_base=10)
        sql = load.to_sql(law, divs, arts, "fr", rebuild_fts=False)
        stmts = [s.strip() for s in sql.split(";\n") if s.strip() and not s.strip().startswith("--")]
        max_bytes = max(len(s.encode("utf-8")) for s in stmts)
        self.assertLessEqual(max_bytes, 100_000)
        self.assertIn("UPDATE _stg_articles SET links = links ||", sql)
        self.assertIn("UPDATE _stg_articles SET history = history ||", sql)
        self.assertIn("UPDATE _stg_divisions SET history = history ||", sql)

    def test_diff_all_mcp_annexe_avant_corps_et_loi_mixte_partie_annexe(self):
        from pipeline.model import DISPOSITION_SORT_BASE, sort_key
        from pipeline import refresh as R

        law = Law(
            id="syn-mix", name_fr="Loi mixte", name_en="Mixed law",
            official_cite="Loi mixte", consol_date_fr="2026-01-01", source="pdf", unit="article",
        )
        divs = [
            Division(law_id="syn-mix", lang="fr", kind="partie", path="ph1:1", heading="PARTIE 1", sort_order=1),
            Division(law_id="syn-mix", lang="fr", kind="partie", path="ph1:2", heading="PARTIE 2", sort_order=2),
            Division(law_id="syn-mix", lang="fr", kind="annexe", path="ps:1", heading="ANNEXES", sort_order=3),
        ]
        arts = [
            Article(law_id="syn-mix", lang="fr", number="intro-partie-1", text="Intro P1.", division_path="ph1:1", sort_key=DISPOSITION_SORT_BASE + 1_000_000),
            Article(law_id="syn-mix", lang="fr", number="1", text="Article 1.", division_path="ph1:1", sort_key=sort_key("1")),
            Article(law_id="syn-mix", lang="fr", number="intro-partie-2", text="Intro P2.", division_path="ph1:2", sort_key=DISPOSITION_SORT_BASE + 2_000_000),
            Article(law_id="syn-mix", lang="fr", number="2", text="Article 2.", division_path="ph1:2", sort_key=sort_key("2")),
            Article(law_id="syn-mix", lang="fr", number="annexe-a", text="Annexe A.", division_path="ps:1", sort_key=DISPOSITION_SORT_BASE + 3_000_000),
        ]
        load.prepare(law, divs, arts, id_base=500)
        combo = ParsedCombo(
            law_id="syn-mix", lang="fr",
            cfg_law={"id": "syn-mix", "source": "pdf", "jurisdiction": "qc"},
            law=law, divisions=divs, articles=arts,
            report=validate.validate("syn-mix", "fr", divs, arts),
        )

        law_only_ann = Law(
            id="syn-ann", name_fr="Loi annexe", name_en="Ann law",
            official_cite="Loi annexe", consol_date_fr="2026-01-01", source="pdf", unit="article",
        )
        divs_only_ann = [
            Division(law_id="syn-ann", lang="fr", kind="partie", path="ph1:1", heading="P1", sort_order=1),
            Division(law_id="syn-ann", lang="fr", kind="partie", path="ph1:2", heading="P2", sort_order=2),
            Division(law_id="syn-ann", lang="fr", kind="annexe", path="ps:1", heading="ANNEXES", sort_order=3),
        ]
        arts_only_ann = [
            Article(law_id="syn-ann", lang="fr", number="1", text="Art 1.", division_path="ph1:1", sort_key=sort_key("1")),
            Article(law_id="syn-ann", lang="fr", number="2", text="Art 2.", division_path="ph1:2", sort_key=sort_key("2")),
            Article(law_id="syn-ann", lang="fr", number="annexe-1", text="Annexe 1.", division_path="ps:1", sort_key=DISPOSITION_SORT_BASE + 1_000_000),
        ]
        load.prepare(law_only_ann, divs_only_ann, arts_only_ann, id_base=600)
        combo_only_ann = ParsedCombo(
            law_id="syn-ann", lang="fr",
            cfg_law={"id": "syn-ann", "source": "pdf", "jurisdiction": "qc"},
            law=law_only_ann, divisions=divs_only_ann, articles=arts_only_ann,
            report=validate.validate("syn-ann", "fr", divs_only_ann, arts_only_ann),
        )

        class _FakeMcp:
            def __init__(self, target_combos):
                self.by_id = {c.law_id: c for c in target_combos}
                self.div_calls: dict[str, list[str]] = {c.law_id: [] for c in target_combos}

            def connect(self):
                pass

            def call_tool(self, name: str, args: dict):
                if name == "list_laws":
                    return {"structuredContent": {"laws": [
                        {
                            "id": c.law_id,
                            "name_fr": c.law.name_fr,
                            "official_cite": c.law.official_cite,
                            "consol_date_fr": c.law.consol_date_fr,
                            "article_count": len(c.articles),
                        }
                        for c in self.by_id.values()
                    ]}}
                c = self.by_id[args["law"]]
                if name == "get_structure":
                    return {"structuredContent": {"tree": [
                        {"path": d.path, "kind": d.kind, "number": d.number, "heading": d.heading, "repealed": False, "children": []}
                        for d in c.divisions
                    ]}}
                if name == "get_articles":
                    return _mock_mcp_get_articles(c.articles, args)
                if name == "get_division":
                    p = args["path"]
                    self.div_calls[c.law_id].append(p)
                    rows = [
                        {"number": a.number, "text": a.text, "history": a.history, "division_path": a.division_path, "repealed": bool(a.repealed)}
                        for a in c.articles if a.division_path == p
                    ]
                    return {"structuredContent": {"articles": rows, "pagination": {"total": len(rows)}}}
                raise AssertionError(f"outil inattendu : {name}")

        client = _FakeMcp([combo, combo_only_ann])
        with mock.patch("pipeline.refresh.McpReadClient", return_value=client):
            diffs = R.diff_all_mcp([combo, combo_only_ann], "https://legislation.test/mcp", deep_mcp=True)

        self.assertEqual(client.div_calls["syn-mix"][0], "ps:1")
        self.assertEqual(client.div_calls["syn-ann"], ["ps:1"])
        self.assertEqual([d.status for d in diffs], ["unchanged", "unchanged"])

        moved_arts = [
            Article(
                law_id="syn-mix", lang="fr", number=a.number, text=a.text,
                division_path=("ph1:2" if a.number == "intro-partie-1" else a.division_path),
                sort_key=a.sort_key,
            )
            for a in arts
        ]
        load.prepare(law, divs, moved_arts, id_base=500)
        combo_moved = ParsedCombo(
            law_id="syn-mix", lang="fr",
            cfg_law={"id": "syn-mix", "source": "pdf", "jurisdiction": "qc"},
            law=law, divisions=divs, articles=moved_arts,
            report=combo.report,
        )
        client2 = _FakeMcp([combo])
        with mock.patch("pipeline.refresh.McpReadClient", return_value=client2):
            diffs_moved = R.diff_all_mcp([combo_moved], "https://legislation.test/mcp", deep_mcp=True)
        self.assertEqual(diffs_moved[0].status, "content_changed")

    @skipUnless(
        all(
            (config.SAMPLES_DIR / cfg["pdf"]["fr"]).exists()
            for cfg in config.load_all_laws()
            if cfg.get("id") in ("qccs-div-mtl", "v-1.1-r.21", "amf-ig-31-103")
        ),
        "PDF mixtes absents de pipeline/samples/",
    )
    def test_diff_all_mcp_reels_mixtes_partie_et_annexe_unchanged(self):
        from pipeline import ingest as I
        from pipeline import refresh as R
        from pipeline.model import sort_key

        with tempfile.TemporaryDirectory() as tmp_out:
            with mock.patch.object(I, "OUT_DIR", Path(tmp_out)):
                combos, _sha, _warnings = R.acquire_all(law_ids=["qccs-div-mtl", "v-1.1-r.21", "amf-ig-31-103"])
        self.assertEqual(len(combos), 3)

        class _RealMirrorMcp:
            def __init__(self, target_combos):
                self.by_id = {c.law_id: c for c in target_combos}
                self.div_calls: dict[str, list[str]] = {c.law_id: [] for c in target_combos}

            def connect(self):
                pass

            def call_tool(self, name: str, args: dict):
                if name == "list_laws":
                    return {"structuredContent": {"laws": [
                        {
                            "id": c.law_id,
                            "name_fr": c.law.name_fr,
                            "official_cite": c.law.official_cite,
                            "official_cite_en": c.law.official_cite_en,
                            "consol_date_fr": c.law.consol_date_fr,
                            "article_count": len(c.articles),
                        }
                        for c in self.by_id.values()
                    ]}}
                c = self.by_id[args["law"]]
                if name == "get_structure":
                    by_p = {d.path: {
                        "path": d.path, "kind": d.kind, "number": d.number,
                        "heading": d.heading, "repealed": bool(d.repealed), "children": [],
                    } for d in c.divisions}
                    roots = []
                    for d in c.divisions:
                        node = by_p[d.path]
                        if d.parent_path and d.parent_path in by_p:
                            by_p[d.parent_path]["children"].append(node)
                        else:
                            roots.append(node)
                    return {"structuredContent": {"tree": roots}}
                if name == "get_articles":
                    return _mock_mcp_get_articles(c.articles, args)
                if name == "get_division":
                    p = args["path"]
                    self.div_calls[c.law_id].append(p)
                    prefix = f"{p}-"
                    rows = [
                        {"number": a.number, "text": a.text, "history": a.history, "division_path": a.division_path, "repealed": bool(a.repealed)}
                        for a in c.articles
                        if a.division_path == p or a.division_path.startswith(prefix)
                    ]
                    off = int(args.get("offset") or 0)
                    lim = int(args.get("limit") or 200)
                    return {"structuredContent": {"articles": rows[off:off + lim], "pagination": {"total": len(rows)}}}
                raise AssertionError(f"outil inattendu : {name}")

        client = _RealMirrorMcp(combos)
        with mock.patch("pipeline.refresh.McpReadClient", return_value=client):
            diffs = R.diff_all_mcp(combos, "https://legislation.test/mcp", deep_mcp=True)
        for d in diffs:
            self.assertEqual(d.status, "unchanged", f"{d.law_id}: {d}")
            first_div = client.div_calls[d.law_id][0]
            self.assertTrue(first_div.startswith("ps:"), f"{d.law_id} premier appel get_division={first_div}")

    def test_diff_all_mcp_loi_uniquement_annexe_hors_plage_prefixe(self):
        from pipeline import refresh as R

        law = Law(
            id="ann-seule", name_fr="Annexe seule", name_en="Annex only",
            official_cite="RLRQ, c. A-0", consol_date_fr="2026-05-01",
            source="pdf", unit="article",
        )
        divs = [
            Division(law_id="ann-seule", lang="fr", kind="annexe", path="ps:1", heading="ANNEXE A", sort_order=1),
        ]
        arts = [
            Article(
                law_id="ann-seule", lang="fr", number="annexe-a", text="Annexe A.",
                division_path="ps:1", sort_key=DISPOSITION_SORT_BASE + 1_000_000,
            ),
        ]
        load.prepare(law, divs, arts, id_base=700)
        combo = ParsedCombo(
            law_id="ann-seule", lang="fr",
            cfg_law={"id": "ann-seule", "source": "pdf", "jurisdiction": "qc"},
            law=law, divisions=divs, articles=arts,
            report=validate.validate("ann-seule", "fr", divs, arts),
        )

        class _FakeAnnOnlyMcp:
            def __init__(self):
                self.div_calls: list[str] = []

            def connect(self):
                pass

            def call_tool(self, name: str, args: dict):
                if name == "list_laws":
                    return {"structuredContent": {"laws": [{
                        "id": "ann-seule",
                        "name_fr": law.name_fr,
                        "official_cite": law.official_cite,
                        "consol_date_fr": law.consol_date_fr,
                        "article_count": 1,
                    }]}}
                if name == "get_structure":
                    return {"structuredContent": {"tree": [{
                        "path": d.path, "kind": d.kind, "number": d.number,
                        "heading": d.heading, "repealed": False, "children": [],
                    } for d in divs]}}
                if name == "get_articles":
                    return _mock_mcp_get_articles(arts, args)
                if name == "get_division":
                    self.div_calls.append(args["path"])
                    rows = [
                        {
                            "number": a.number, "text": a.text, "history": a.history,
                            "division_path": a.division_path, "repealed": bool(a.repealed),
                        }
                        for a in arts if a.division_path == args["path"]
                    ]
                    return {"structuredContent": {"articles": rows, "pagination": {"total": len(rows)}}}
                raise AssertionError(f"outil inattendu : {name}")

        client = _FakeAnnOnlyMcp()
        with mock.patch("pipeline.refresh.McpReadClient", return_value=client):
            diffs = R.diff_all_mcp([combo], "https://legislation.test/mcp", deep_mcp=True)
        self.assertEqual([d.status for d in diffs], ["unchanged"])
        self.assertEqual(client.div_calls, ["ps:1"])


class TestDownloadWithRetry(TestCase):
    def test_download_with_retry_survit_aux_502_transitoires(self):
        class _FakeResp:
            def __init__(self, payload: bytes) -> None:
                self._payload = payload

            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *_exc: object) -> bool:
                return False

            def read(self) -> bytes:
                return self._payload

        url = "https://www.legisquebec.gouv.qc.ca/fr/epub/cs/CCQ-1991.epub"
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "CCQ-fr.epub"
            err502 = urllib.error.HTTPError(url, 502, "Bad Gateway", hdrs=Message(), fp=None)
            with (
                mock.patch(
                    "pipeline.refresh.urllib.request.urlopen",
                    side_effect=[err502, err502, _FakeResp(b"PK\x03\x04epub")],
                ),
                mock.patch("pipeline.refresh.time.sleep") as sleep_mock,
            ):
                out = download_with_retry(url, dest)
            self.assertEqual(out, dest)
            self.assertEqual(dest.read_bytes(), b"PK\x03\x04epub")
            self.assertEqual([c.args[0] for c in sleep_mock.call_args_list], [3, 6])
            self.assertEqual(list(dest.parent.glob(".*.part")), [])

            dest_fail = Path(tmp) / "FAIL-fr.epub"
            with (
                mock.patch("pipeline.refresh.urllib.request.urlopen", side_effect=err502),
                mock.patch("pipeline.refresh.time.sleep") as sleep_fail,
            ):
                with self.assertRaises(ErreurAcquisition):
                    download_with_retry(url, dest_fail, essais=2)
            self.assertEqual([c.args[0] for c in sleep_fail.call_args_list], [3])
            self.assertFalse(dest_fail.exists())
            self.assertEqual(list(dest_fail.parent.glob(".*.part")), [])

    def test_mcp_read_client_retry_after_entier_date_http_et_invalide(self):
        from pipeline import refresh as R

        self.assertEqual(R._parse_retry_after("12"), 12)
        self.assertEqual(R._parse_retry_after("not-a-date"), 5)
        self.assertEqual(R._parse_retry_after(None), 5)
        self.assertGreater(R._parse_retry_after("Wed, 01 Jan 2099 00:00:00 GMT"), 60)

        class _FakeJsonResp:
            headers = {"Content-Type": "application/json"}

            def __enter__(self) -> _FakeJsonResp:
                return self

            def __exit__(self, *_exc: object) -> bool:
                return False

            def read(self) -> bytes:
                return b'{"jsonrpc":"2.0","id":1,"result":{"tools":[]}}'

        hdrs = Message()
        hdrs["Retry-After"] = "Fri, 04 Dec 2026 00:00:00 GMT"
        err503 = urllib.error.HTTPError(
            "https://legislation.test/mcp", 503, "Service Unavailable", hdrs=hdrs, fp=None
        )
        client = R.McpReadClient("https://legislation.test/mcp", token="tok", pace_sec=0.0)
        with (
            mock.patch(
                "pipeline.refresh.urllib.request.urlopen",
                side_effect=[err503, _FakeJsonResp()],
            ),
            mock.patch("pipeline.refresh.time.sleep") as sleep_mock,
        ):
            res = client._rpc("tools/list", {})
        self.assertEqual(res, {"tools": []})
        self.assertEqual([c.args[0] for c in sleep_mock.call_args_list], [1])


if __name__ == "__main__":
    main()
