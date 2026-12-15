"""Tests del buscador documental forense universal (sin filtros site: por disciplina)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import requests

from agents.documentary_search import (
    DEFAULT_DOCUMENTARY_MODEL,
    _OPEN_EXCLUSIONS,
    _collect_candidates,
    _fetch_documentary_excerpt,
    _is_blocked_documentary_url,
    _judge_documentary_candidates,
    _resolve_model_name,
    _unwrap_judge_payload,
    backfill_documentary_references,
    resolve_documentary_references,
)
from agents.handoff import build_forensic_to_market_handoff
import agents.documentary_search as documentary_search


def _base_forensic(**overrides):
    data = {
        "suggested_title": "Plato Limoges Raynaud",
        "category_name": "Porcelana Limoges",
        "taxonomy_key": "porcelana_limoges",
        "technical_summary": "Marca Tressemanes & Vogt / Raynaud.",
        "authenticity_signals": ["Tressemanes Vogt Raynaud Limoges mark"],
        "key_attributes": {"maker": "Raynaud"},
        "documentary_queries": [
            "Raynaud Limoges catalogue pattern",
            '"Tressemanes" "Vogt" "Raynaud" Limoges mark 1919',
        ],
        "documentary_references": [],
        "documentary_search_summary": "",
        "global_audit_trail": [],
    }
    data.update(overrides)
    return data


def test_blocked_marketplaces_auctions_social_and_root_homepages():
    blocked = [
        "https://www.ebay.com/itm/123",
        "https://www.etsy.com/listing/1",
        "https://www.catawiki.com/l/1",
        "https://www.invaluable.com/auction-lot/1",
        "https://www.liveauctioneers.com/item/1",
        "https://www.1stdibs.com/furniture/1",
        "https://www.pinterest.com/pin/1",
        "https://www.instagram.com/p/abc",
        "https://www.raynaud.fr/",
        "https://www.raynaud.fr/en/",
        "https://www.raynaud.fr/fr/",
        "https://example.com/search?q=limoges",
    ]
    for url in blocked:
        assert _is_blocked_documentary_url(url) is True, url

    deep = "https://www.porcelainmarksandmore.com/related/france/limoges-01.php"
    assert _is_blocked_documentary_url(deep) is False


def test_no_hardcoded_discipline_site_filters():
    assert not hasattr(documentary_search, "_discipline_domain_filter")
    source = open(documentary_search.__file__, encoding="utf-8").read()
    assert "site:mikrolisk.de" not in source
    assert "site:porcelainmarksandmore.com" not in source
    assert "_discipline_domain_filter" not in source


def test_default_documentary_model_is_gemini_3_8_flash():
    assert DEFAULT_DOCUMENTARY_MODEL == "gemini-3.8-flash"
    source = open(documentary_search.__file__, encoding="utf-8").read()
    assert "gemini-2.5-flash" not in source
    assert '_JUDGE_MODEL' not in source
    with patch("agents.documentary_search.os.getenv", return_value=""):
        assert _resolve_model_name(None) == "gemini-3.8-flash"
        assert _resolve_model_name("") == "gemini-3.8-flash"
    assert _resolve_model_name("gemini-custom-test") == "gemini-custom-test"


def test_resolve_passes_explicit_model_name_to_generate_content():
    forensic = _base_forensic(documentary_queries=[])
    live = [
        {
            "url": "https://www.iittala.com/en/products/ultima-thule-tumbler",
            "title": "Ultima Thule",
            "snippet": "Tapio Wirkkala",
            "source_name": "iittala.com",
            "origin": "serper_doc",
            "level": 1,
            "host": "iittala.com",
            "key": "https://iittala.com/en/products/ultima-thule-tumbler",
            "fetch_status": "ok",
            "excerpt": "Ultima Thule tumbler designed by Tapio Wirkkala for Iittala.",
        }
    ]
    fake_client = MagicMock()
    fake_response = MagicMock()
    fake_response.text = (
        '[{"index":0,"verdict":"OBJECT_PROOF","reference_type":"official_catalog",'
        '"evidence_quote":"Ultima Thule tumbler designed by Tapio Wirkkala for Iittala.",'
        '"reason":"Ficha oficial"}]'
    )
    fake_response.usage_metadata = MagicMock(prompt_token_count=10, candidates_token_count=5)
    fake_client.models.generate_content.return_value = fake_response

    with (
        patch(
            "agents.documentary_search._plan_documentary_queries",
            return_value=("Iittala Ultima Thule", "Tapio Wirkkala archive", []),
        ),
        patch(
            "agents.documentary_search._collect_candidates",
            return_value=(live, [], 1),
        ),
        patch(
            "agents.documentary_search._enrich_with_excerpts",
            return_value=live,
        ),
        patch(
            "agents.documentary_search._resolve_client",
            return_value=fake_client,
        ),
        patch("agents.documentary_search.log_finops_metric"),
    ):
        refs, _traces, summary = resolve_documentary_references(
            forensic,
            client=fake_client,
            model_name="gemini-custom-test",
        )
    assert fake_client.models.generate_content.called
    assert fake_client.models.generate_content.call_args.kwargs["model"] == "gemini-custom-test"
    assert len(refs) == 1
    assert "positiva" in summary.casefold()


def test_collect_candidates_always_runs_open_tracks_despite_lens_urls():
    lens = [
        {
            "url": f"https://museum.example.org/item/{index}",
            "title": f"Lens {index}",
            "snippet": f"snippet {index}",
            "source": "museum.example.org",
        }
        for index in range(5)
    ]
    organic_a = [
        {
            "link": "https://www.iittala.com/en/products/ultima-thule-tumbler",
            "title": "Ultima Thule tumbler",
            "snippet": "Tapio Wirkkala design",
        }
    ]
    organic_b = [
        {
            "link": "https://collections.vam.ac.uk/item/O999/ultima-thule/",
            "title": "Ultima Thule V&A",
            "snippet": "Finnish glass archive",
        }
    ]
    calls: list[str] = []

    def _fake_serper(query, **_kwargs):
        calls.append(query)
        if "Ultima Thule" in query or "catalogue" in query.casefold() or len(calls) == 1:
            return organic_a
        return organic_b

    with patch(
        "agents.documentary_search._serper_documentary_search",
        side_effect=_fake_serper,
    ):
        rows, traces, serper_calls = _collect_candidates(
            {"taxonomy_key": "vidrio_nordico", "category_name": "Vidrio"},
            lens_visual_matches=lens,
            object_query='Iittala "Ultima Thule" catalogue',
            hallmark_query='"Tapio Wirkkala" Iittala glass archive',
            case_id="EXP-CH-987C",
            user_email=None,
        )
    assert serper_calls == 2
    assert len(calls) == 2
    assert all(_OPEN_EXCLUSIONS in query for query in calls)
    assert all("site:mikrolisk.de" not in query for query in calls)
    assert any("Pista A:" in line for line in traces)
    assert any("Pista B:" in line for line in traces)
    origins = {row["origin"] for row in rows}
    assert "serper_doc" in origins
    lens_count = sum(1 for row in rows if row["origin"] == "lens")
    assert lens_count <= 2


def test_fetch_documentary_excerpt_strips_chrome_and_returns_text():
    html = """
    <html><head><script>evil()</script><style>.x{}</style></head>
    <body>
      <nav>Menu</nav>
      <header>Brand shop</header>
      <main>
        <p>Tressemanes &amp; Vogt mark used by Raynaud after 1919.</p>
      </main>
      <footer>Buy now</footer>
      <aside>Ads</aside>
    </body></html>
    """

    class _Resp:
        status_code = 200
        encoding = "utf-8"
        headers = {"Content-Type": "text/html; charset=utf-8"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def iter_content(self, _size):
            yield html.encode("utf-8")

    with patch("agents.documentary_search.requests.get", return_value=_Resp()):
        status, excerpt = _fetch_documentary_excerpt(
            "https://www.porcelainmarksandmore.com/related/france/limoges-01.php"
        )
    assert status == "ok"
    assert "Tressemanes & Vogt mark used by Raynaud after 1919" in excerpt
    assert "evil()" not in excerpt
    assert "Menu" not in excerpt
    assert "Buy now" not in excerpt


def test_fetch_timeout_returns_blocked_snippet_only():
    with patch(
        "agents.documentary_search.requests.get",
        side_effect=requests.exceptions.Timeout(),
    ):
        status, excerpt = _fetch_documentary_excerpt(
            "https://www.iittala.com/en/products/ultima-thule-tumbler"
        )
    assert status == "blocked_snippet_only"
    assert excerpt == ""


def test_unwrap_judge_payload_accepts_list_and_wrapping_dict():
    direct = [{"index": 0, "verdict": "REJECT"}]
    assert _unwrap_judge_payload(direct) is direct
    wrapped = {"verdicts": [{"index": 0, "verdict": "OBJECT_PROOF"}]}
    assert _unwrap_judge_payload(wrapped) == wrapped["verdicts"]
    nested = {"meta": 1, "results": [{"index": 1, "verdict": "HALLMARK_PROOF"}]}
    assert _unwrap_judge_payload(nested) == nested["results"]


def test_judge_accepts_wrapping_dict_verdicts():
    forensic = _base_forensic()
    candidates = [
        {
            "url": "https://www.iittala.com/en/products/ultima-thule-tumbler",
            "title": "Ultima Thule",
            "snippet": "Tapio Wirkkala",
            "source_name": "iittala.com",
            "origin": "serper_doc",
            "level": 1,
            "host": "iittala.com",
            "key": "https://iittala.com/en/products/ultima-thule-tumbler",
            "fetch_status": "ok",
            "excerpt": "Ultima Thule tumbler designed by Tapio Wirkkala for Iittala.",
        }
    ]
    with (
        patch(
            "agents.documentary_search._gemini_json",
            return_value={
                "verdicts": [
                    {
                        "index": 0,
                        "verdict": "OBJECT_PROOF",
                        "reference_type": "official_catalog",
                        "evidence_quote": "Ultima Thule tumbler designed by Tapio Wirkkala for Iittala.",
                        "reason": "Ficha oficial del modelo",
                    }
                ]
            },
        ),
        patch(
            "agents.documentary_search._resolve_client",
            return_value=MagicMock(),
        ),
    ):
        refs, traces = _judge_documentary_candidates(
            forensic,
            candidates,
            client=MagicMock(),
            case_id="EXP",
            user_email=None,
            max_refs=2,
        )
    assert len(refs) == 1
    assert refs[0].verified_by_judge is True
    assert refs[0].evidence_scope == "object_proof"
    assert any("OBJECT_PROOF" in line for line in traces)


def test_resolve_rejects_when_judge_returns_reject():
    forensic = _base_forensic()
    live = [
        {
            "url": "https://www.raynaud.fr/collections/current",
            "title": "Raynaud shop",
            "snippet": "Buy dinnerware",
            "source_name": "raynaud.fr",
            "origin": "serper_doc",
            "level": 1,
            "host": "raynaud.fr",
            "key": "https://raynaud.fr/collections/current",
            "fetch_status": "ok",
            "excerpt": "Welcome to Raynaud contemporary collections. Shop online.",
        }
    ]
    judge_payload = [
        {
            "index": 0,
            "verdict": "REJECT",
            "reference_type": "official_catalog",
            "evidence_quote": "",
            "reason": "Portada comercial contemporánea",
        }
    ]
    with (
        patch(
            "agents.documentary_search._collect_candidates",
            return_value=(live, ["[DOC_REF] Pista A:"], 1),
        ),
        patch(
            "agents.documentary_search._enrich_with_excerpts",
            return_value=live,
        ),
        patch(
            "agents.documentary_search._gemini_json",
            return_value=judge_payload,
        ),
        patch(
            "agents.documentary_search._resolve_client",
            return_value=MagicMock(),
        ),
    ):
        refs, traces, summary = resolve_documentary_references(forensic, client=MagicMock())
    assert refs == []
    assert "negativa" in summary.casefold()
    assert any("REJECT" in line for line in traces)


def test_resolve_approves_hallmark_and_object_proof_with_quote():
    forensic = _base_forensic()
    live = [
        {
            "url": "https://www.porcelainmarksandmore.com/related/france/limoges-01.php",
            "title": "Limoges marks",
            "snippet": "Tressemanes Vogt",
            "source_name": "porcelainmarksandmore.com",
            "origin": "serper_doc",
            "level": 1,
            "host": "porcelainmarksandmore.com",
            "key": "https://porcelainmarksandmore.com/related/france/limoges-01.php",
            "fetch_status": "ok",
            "excerpt": (
                "The Tressemanes & Vogt / Raynaud factory mark appears after 1919 "
                "on Limoges porcelain blanks."
            ),
        },
        {
            "url": "https://collections.vam.ac.uk/item/O123/limoges-plate/",
            "title": "Limoges plate V&A",
            "snippet": "Raynaud pattern",
            "source_name": "collections.vam.ac.uk",
            "origin": "serper_doc",
            "level": 1,
            "host": "collections.vam.ac.uk",
            "key": "https://collections.vam.ac.uk/item/O123/limoges-plate",
            "fetch_status": "ok",
            "excerpt": "Raynaud Limoges plate, pattern catalogue reference RV-12.",
        },
    ]
    judge_payload = [
        {
            "index": 0,
            "verdict": "HALLMARK_PROOF",
            "reference_type": "hallmark_registry",
            "evidence_quote": "The Tressemanes & Vogt / Raynaud factory mark appears after 1919",
            "reason": "Documenta el punzón concreto",
        },
        {
            "index": 1,
            "verdict": "OBJECT_PROOF",
            "reference_type": "museum_archive",
            "evidence_quote": "Raynaud Limoges plate, pattern catalogue reference RV-12.",
            "reason": "Ficha de museo del modelo",
        },
    ]
    with (
        patch(
            "agents.documentary_search._collect_candidates",
            return_value=(live, [], 2),
        ),
        patch(
            "agents.documentary_search._enrich_with_excerpts",
            return_value=live,
        ),
        patch(
            "agents.documentary_search._gemini_json",
            return_value=judge_payload,
        ),
        patch(
            "agents.documentary_search._resolve_client",
            return_value=MagicMock(),
        ),
    ):
        refs, _traces, summary = resolve_documentary_references(forensic, client=MagicMock())
    assert len(refs) == 2
    assert all(ref.verified_by_judge for ref in refs)
    assert all(ref.evidence_quote for ref in refs)
    scopes = {ref.evidence_scope for ref in refs}
    assert "hallmark_proof" in scopes
    assert "object_proof" in scopes
    assert "positiva" in summary.casefold()


def test_resolve_negative_search_when_all_rejected():
    forensic = _base_forensic()
    live = [
        {
            "url": "https://example.com/guide/how-to-read-limoges-marks",
            "title": "How to read Limoges marks",
            "snippet": "Generic guide",
            "source_name": "example.com",
            "origin": "serper_doc",
            "level": 1,
            "host": "example.com",
            "key": "https://example.com/guide/how-to-read-limoges-marks",
            "fetch_status": "ok",
            "excerpt": "A general introduction to Limoges porcelain marks.",
        }
    ]
    with (
        patch(
            "agents.documentary_search._collect_candidates",
            return_value=(live, ["[DOC_REF] Pista A:"], 2),
        ),
        patch(
            "agents.documentary_search._enrich_with_excerpts",
            return_value=live,
        ),
        patch(
            "agents.documentary_search._gemini_json",
            return_value=[
                {
                    "index": 0,
                    "verdict": "REJECT",
                    "reference_type": "hallmark_registry",
                    "evidence_quote": "",
                    "reason": "Guía genérica",
                }
            ],
        ),
        patch(
            "agents.documentary_search._resolve_client",
            return_value=MagicMock(),
        ),
    ):
        refs, _traces, summary = resolve_documentary_references(forensic, client=MagicMock())
    assert refs == []
    assert "negativa" in summary.casefold()
    assert "2 consulta" in summary or "2 consulta(s)" in summary


def test_backfill_retries_negative_summary_and_skips_verified():
    negative = _base_forensic(
        documentary_references=[],
        documentary_search_summary=(
            "Búsqueda documental negativa: 1 consulta(s) Serper y 0 página(s) auditada(s)."
        ),
    )
    approved = [
        type(
            "Ref",
            (),
            {
                "model_dump": lambda self, mode="json": {
                    "url": "https://www.iittala.com/en/products/ultima-thule-tumbler",
                    "title": "Ultima Thule",
                    "source_name": "iittala.com",
                    "reference_type": "official_catalog",
                    "origin": "serper_doc",
                    "verification_note": "ok",
                    "evidence_quote": "Ultima Thule tumbler by Tapio Wirkkala",
                    "evidence_scope": "object_proof",
                    "verified_by_judge": True,
                }
            },
        )()
    ]
    with patch(
        "agents.documentary_search.resolve_documentary_references",
        return_value=(approved, ["[DOC_REF] OBJECT_PROOF"], "Búsqueda documental positiva."),
    ) as mocked:
        updated = backfill_documentary_references(negative)
    assert mocked.called
    assert updated is not None
    assert updated["documentary_search_summary"] == "Búsqueda documental positiva."
    assert updated["documentary_references"][0]["verified_by_judge"] is True

    already = _base_forensic(
        documentary_references=[
            {
                "url": "https://www.iittala.com/en/products/ultima-thule-tumbler",
                "title": "Ultima Thule",
                "verified_by_judge": True,
                "evidence_quote": "quote",
                "evidence_scope": "object_proof",
            }
        ],
        documentary_search_summary="ya auditado",
    )
    with patch(
        "agents.documentary_search.resolve_documentary_references",
        side_effect=AssertionError("no debe re-ejecutar"),
    ):
        same = backfill_documentary_references(already)
    assert same["documentary_search_summary"] == "ya auditado"


def test_handoff_includes_only_verified_documentary_references():
    handoff = build_forensic_to_market_handoff(
        {
            "suggested_title": "Plato Limoges",
            "taxonomy_key": "porcelana",
            "category_name": "Porcelana",
            "item_type": "Plato",
            "primary_materials": ["porcelana"],
            "detalles_especificos": {"dominio": "singular"},
            "documentary_references": [
                {
                    "url": "https://www.raynaud.fr/",
                    "title": "Home",
                    "source_name": "raynaud.fr",
                    "reference_type": "official_catalog",
                    "verified_by_judge": False,
                    "evidence_quote": "",
                    "evidence_scope": "unverified_legacy",
                },
                {
                    "url": "https://www.porcelainmarksandmore.com/related/france/limoges-01.php",
                    "title": "Limoges marks",
                    "source_name": "porcelainmarksandmore.com",
                    "reference_type": "hallmark_registry",
                    "verified_by_judge": True,
                    "evidence_quote": "Tressemanes & Vogt / Raynaud after 1919",
                    "evidence_scope": "hallmark_proof",
                },
            ],
        }
    )
    refs = handoff.get("documentary_references") or []
    assert len(refs) == 1
    assert "verified_by_judge" not in refs[0]
    assert refs[0]["evidence_quote"] == "Tressemanes & Vogt / Raynaud after 1919"
    assert refs[0]["evidence_scope"] == "hallmark_proof"
    assert refs[0]["url"].startswith("https://www.porcelainmarksandmore.com/")
