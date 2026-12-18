"""Tests del buscador documental forense universal (sin filtros site: por disciplina)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import requests

from agents.documentary_search import (
    DEFAULT_DOCUMENTARY_MODEL,
    _OPEN_EXCLUSIONS,
    _collect_candidates,
    _documentary_models_from_rows,
    _extract_internal_drilldown_candidates,
    _extract_technical_identifiers,
    _fallback_query_plan,
    _fetch_documentary_excerpt,
    _documentary_serper_query,
    _forensic_brief,
    _has_current_documentary_pass,
    _is_technical_identifier_query,
    _pick_diverse,
    _is_blocked_documentary_url,
    _judge_documentary_candidates,
    _normalize_judge_row,
    _rank_and_select_approved,
    _resolve_model_name,
    _sanitize_documentary_url,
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
        '[{"index":0,"evidence_tier":3,"verdict":"OBJECT_PROOF","reference_type":"official_catalog",'
        '"role_label":"FICHA OFICIAL DE PRODUCTO",'
        '"evidence_quote":"Ultima Thule tumbler designed by Tapio Wirkkala for Iittala.",'
        '"reason":"Ficha oficial del modelo concreto"}]'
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


def test_forensic_brief_includes_serial_decoding():
    forensic = _base_forensic(
        serial_decoding={
            "patent_numbers": ["US PAT 2354561", "PAT 3810750"],
            "decoded_series": "Rollagas 1950s",
        }
    )
    brief = _forensic_brief(forensic)
    assert "serial_decoding:" in brief
    assert "2354561" in brief
    assert "3810750" in brief


def test_is_technical_identifier_query_detects_patent_codes():
    assert _is_technical_identifier_query("US2354561 lighter patent") is True
    assert _is_technical_identifier_query("CH3810750 patent") is True
    assert _is_technical_identifier_query("Dunhill 3810750 patent filing") is True
    assert _is_technical_identifier_query("Iittala Ultima Thule glass archive") is False


def test_documentary_serper_query_omits_site_exclusions_for_patents():
    patent_q = _documentary_serper_query("US2354561 lighter patent")
    general_q = _documentary_serper_query("Iittala Ultima Thule glass archive")
    assert _OPEN_EXCLUSIONS not in patent_q
    assert _OPEN_EXCLUSIONS in general_q


def test_collect_candidates_patent_track_without_open_exclusions():
    captured: list[str] = []

    def _fake_serper(query, **_kwargs):
        captured.append(query)
        return []

    with patch(
        "agents.documentary_search._serper_documentary_search",
        side_effect=_fake_serper,
    ):
        _collect_candidates(
            {},
            lens_visual_matches=[],
            object_query="US2354561 lighter patent",
            hallmark_query="US2354561 lighter patent",
            case_id=None,
            user_email=None,
        )
    assert captured
    assert all(_OPEN_EXCLUSIONS not in q for q in captured)


def test_collect_candidates_max_one_per_host_and_organic_serper_order():
    organic_a = [
        {
            "link": f"https://www.picclick.fr/item/{index}",
            "title": f"Picclick {index}",
            "snippet": f"snippet {index}",
        }
        for index in range(4)
    ]
    organic_b = [
        {
            "link": "https://www.dunhill.com/en/collection/rollagas",
            "title": "Rollagas collection",
            "snippet": "official",
        },
        {
            "link": "https://patents.google.com/patent/US2354561",
            "title": "Patent 2354561",
            "snippet": "lighter mechanism",
        },
    ]
    call_index = {"n": 0}

    def _fake_serper(query, **_kwargs):
        call_index["n"] += 1
        return organic_a if call_index["n"] == 1 else organic_b

    with patch(
        "agents.documentary_search._serper_documentary_search",
        side_effect=_fake_serper,
    ):
        rows, _traces, _calls = _collect_candidates(
            {},
            lens_visual_matches=[],
            object_query="Dunhill Rollagas query A",
            hallmark_query="Dunhill patent 2354561 query B",
            case_id=None,
            user_email=None,
        )
    serper_rows = [row for row in rows if row["origin"] == "serper_doc"]
    picclick = [row for row in serper_rows if row["host"] == "picclick.fr"]
    assert len(picclick) == 1
    assert len(serper_rows) == 3
    hosts = [row["host"] for row in serper_rows]
    assert hosts[0] == "picclick.fr"
    assert "dunhill.com" in hosts
    assert "patents.google.com" in hosts
    assert serper_rows[0]["rank"] == 0
    assert serper_rows[0]["track_idx"] == 0


def test_pick_diverse_never_exceeds_max_per_host_without_second_pass():
    rows = [
        {"key": f"k{i}", "host": "repeat.example.org", "url": f"https://repeat.example.org/{i}"}
        for i in range(4)
    ] + [{"key": "k-other", "host": "other.example.org", "url": "https://other.example.org/1"}]
    picked = _pick_diverse(rows, 8, seen_keys=set(), seen_hosts=set(), max_per_host=1)
    assert len(picked) == 2
    assert sum(1 for row in picked if row["host"] == "repeat.example.org") == 1


def test_judge_prompt_rejects_brand_heritage_and_institutional_history():
    forensic = _base_forensic()
    candidates = [
        {
            "url": "https://www.dunhill.com/en/about/heritage",
            "title": "Our Heritage",
            "snippet": "Since 1907",
            "source_name": "dunhill.com",
            "origin": "serper_doc",
            "level": 1,
            "host": "dunhill.com",
            "key": "https://dunhill.com/en/about/heritage",
            "fetch_status": "ok",
            "excerpt": "Brand history timeline across decades.",
        }
    ]
    captured: dict[str, str] = {}

    def _capture_gemini(*_args, **kwargs):
        captured["prompt"] = str(kwargs.get("prompt") or "")
        return []

    with (
        patch("agents.documentary_search._gemini_json", side_effect=_capture_gemini),
        patch(
            "agents.documentary_search._resolve_client",
            return_value=MagicMock(),
        ),
    ):
        _judge_documentary_candidates(
            forensic,
            candidates,
            client=MagicMock(),
            case_id=None,
            user_email=None,
        )
    prompt = captured.get("prompt", "")
    assert "heritage" in prompt.casefold()
    assert "about" in prompt.casefold()
    assert "cronolog" in prompt.casefold()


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


def test_sanitize_documentary_url_strips_tracking_not_functional_params():
    dirty = (
        "https://www.iittala.com/en/products/foo?"
        "utm_source=google&srsltid=abc&gclid=1&variant=red"
    )
    clean = _sanitize_documentary_url(dirty)
    assert "srsltid" not in clean
    assert "utm_source" not in clean
    assert "gclid" not in clean
    assert "variant=red" in clean


def test_rank_by_tier_excludes_context_when_two_strong_proofs_exist():
    approved = [
        {
            "url": "https://www.emmamuseum.fi/en/exhibitions/ultima-thule",
            "key": "k1",
            "host": "emmamuseum.fi",
            "evidence_tier": 1,
            "reference_type": "museum_archive",
            "evidence_scope": "context_reference",
            "role_label": "EXPOSICIÓN MUSEÍSTICA",
            "title": "Expo",
            "source_name": "emmamuseum.fi",
            "origin": "serper_doc",
            "verification_note": "contexto",
            "evidence_quote": "cita expo",
        },
        {
            "url": "https://www.britishmuseum.org/collection/object/123",
            "key": "k2",
            "host": "britishmuseum.org",
            "evidence_tier": 3,
            "reference_type": "museum_archive",
            "evidence_scope": "object_proof",
            "role_label": "FICHA DE MUSEO",
            "title": "BM object",
            "source_name": "britishmuseum.org",
            "origin": "serper_doc",
            "verification_note": "ficha",
            "evidence_quote": "cita bm",
        },
        {
            "url": "https://www.iittala.com/en/collections/ultima-thule",
            "key": "k3",
            "host": "iittala.com",
            "evidence_tier": 2,
            "reference_type": "official_catalog",
            "evidence_scope": "object_proof",
            "role_label": "CATÁLOGO OFICIAL DE COLECCIÓN",
            "title": "Colección",
            "source_name": "iittala.com",
            "origin": "serper_doc",
            "verification_note": "colección",
            "evidence_quote": "cita colección",
        },
    ]
    picked = _rank_and_select_approved(approved, 2)
    assert len(picked) == 2
    hosts = {row["host"] for row in picked}
    assert "emmamuseum.fi" not in hosts
    assert hosts == {"britishmuseum.org", "iittala.com"}


def test_rank_no_tier1_padding_when_one_tier3_exists():
    approved = [
        {
            "url": "https://collections.vam.ac.uk/item/O999/ultima-thule/",
            "key": "k2",
            "host": "collections.vam.ac.uk",
            "evidence_tier": 3,
            "reference_type": "museum_archive",
            "evidence_scope": "object_proof",
            "role_label": "FICHA DE MUSEO",
            "title": "V&A object",
            "source_name": "collections.vam.ac.uk",
            "origin": "serper_doc",
            "verification_note": "ficha",
            "evidence_quote": "cita vam",
        },
        {
            "url": "https://www.emmamuseum.fi/en/exhibitions/glass",
            "key": "k1",
            "host": "emmamuseum.fi",
            "evidence_tier": 1,
            "reference_type": "museum_archive",
            "evidence_scope": "context_reference",
            "role_label": "EXPOSICIÓN MUSEÍSTICA",
            "title": "Expo",
            "source_name": "emmamuseum.fi",
            "origin": "serper_doc",
            "verification_note": "contexto",
            "evidence_quote": "cita expo",
        },
    ]
    picked = _rank_and_select_approved(approved, 2)
    assert len(picked) == 1
    assert picked[0]["host"] == "collections.vam.ac.uk"
    assert picked[0]["evidence_tier"] == 3


def test_normalize_judge_row_rejects_explicit_evidence_tier_zero():
    row = {
        "url": "https://example.com/list/all-models",
        "title": "List",
        "source_name": "example.com",
        "origin": "serper_doc",
        "host": "example.com",
        "key": "k",
    }
    item = {
        "verdict": "OBJECT_PROOF",
        "evidence_tier": 0,
        "evidence_quote": "brief mention in a long list",
        "reference_type": "official_catalog",
    }
    assert _normalize_judge_row(item, row) is None


def test_backfill_prunes_tier1_padding_when_tier3_present_without_serper():
    mixed = _base_forensic(
        documentary_references=[
            {
                "url": "https://collections.vam.ac.uk/item/O123/plate/",
                "title": "V&A plate",
                "source_name": "collections.vam.ac.uk",
                "reference_type": "museum_archive",
                "origin": "serper_doc",
                "verified_by_judge": True,
                "evidence_tier": 3,
                "evidence_quote": "Raynaud plate museum ficha",
                "evidence_scope": "object_proof",
                "role_label": "FICHA DE MUSEO",
            },
            {
                "url": "https://www.emmamuseum.fi/en/exhibitions/porcelain",
                "title": "Exhibition note",
                "source_name": "emmamuseum.fi",
                "reference_type": "museum_archive",
                "origin": "serper_doc",
                "verified_by_judge": True,
                "evidence_tier": 1,
                "evidence_quote": "Mentions Raynaud in passing",
                "evidence_scope": "context_reference",
                "role_label": "EXPOSICIÓN MUSEÍSTICA",
            },
        ],
        documentary_search_summary=(
            "Búsqueda documental positiva: 2 prueba(s) verificada(s) (context_reference, object_proof)."
        ),
        global_audit_trail=[],
    )
    with (
        patch(
            "agents.documentary_search.resolve_documentary_references",
            side_effect=AssertionError("no debe re-ejecutar búsqueda"),
        ),
        patch(
            "agents.documentary_search._serper_documentary_search",
            side_effect=AssertionError("no debe llamar Serper"),
        ),
        patch(
            "agents.documentary_search._gemini_json",
            side_effect=AssertionError("no debe llamar Gemini"),
        ),
    ):
        updated = backfill_documentary_references(mixed)
    assert updated is not None
    refs = updated["documentary_references"]
    assert len(refs) == 1
    assert refs[0]["evidence_tier"] == 3
    assert "vam.ac.uk" in refs[0]["url"]
    assert any("Poda v3.1" in line for line in updated["global_audit_trail"])
    assert "1 prueba(s)" in updated["documentary_search_summary"]


def test_rank_keeps_at_most_one_tier1_when_only_context_exists():
    approved = [
        {
            "url": "https://a.example.org/context-1",
            "key": "k1",
            "host": "a.example.org",
            "evidence_tier": 1,
            "reference_type": "museum_archive",
            "evidence_scope": "context_reference",
            "role_label": "REFERENCIA ENCICLOPÉDICA",
            "title": "A",
            "source_name": "a",
            "origin": "serper_doc",
            "verification_note": "n1",
            "evidence_quote": "q1",
        },
        {
            "url": "https://b.example.org/context-2",
            "key": "k2",
            "host": "b.example.org",
            "evidence_tier": 1,
            "reference_type": "museum_archive",
            "evidence_scope": "context_reference",
            "role_label": "EXPOSICIÓN MUSEÍSTICA",
            "title": "B",
            "source_name": "b",
            "origin": "serper_doc",
            "verification_note": "n2",
            "evidence_quote": "q2",
        },
    ]
    picked = _rank_and_select_approved(approved, 2)
    assert len(picked) == 1
    assert picked[0]["evidence_scope"] == "context_reference"
    assert picked[0]["evidence_tier"] == 1


def test_has_current_documentary_pass_requires_tier_at_least_two():
    legacy = _base_forensic(
        documentary_references=[
            {
                "url": "https://www.iittala.com/en/products/foo",
                "verified_by_judge": True,
                "evidence_tier": 0,
                "evidence_quote": "legacy",
            }
        ]
    )
    assert _has_current_documentary_pass(legacy) is False
    tier1_context = _base_forensic(
        documentary_references=[
            {
                "url": "https://www.emmamuseum.fi/en/exhibitions/glass",
                "verified_by_judge": True,
                "evidence_tier": 1,
                "evidence_quote": "context only",
            }
        ]
    )
    assert _has_current_documentary_pass(tier1_context) is False
    modern = _base_forensic(
        documentary_references=[
            {
                "url": "https://www.iittala.com/en/products/foo",
                "verified_by_judge": True,
                "evidence_tier": 2,
                "evidence_quote": "quote",
            }
        ]
    )
    assert _has_current_documentary_pass(modern) is True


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
                        "evidence_tier": 3,
                        "verdict": "OBJECT_PROOF",
                        "reference_type": "official_catalog",
                        "role_label": "FICHA OFICIAL DE PRODUCTO",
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
        approved, traces = _judge_documentary_candidates(
            forensic,
            candidates,
            client=MagicMock(),
            case_id="EXP",
            user_email=None,
        )
        refs = _documentary_models_from_rows(_rank_and_select_approved(approved, 2))
    assert len(refs) == 1
    assert refs[0].verified_by_judge is True
    assert refs[0].evidence_scope == "object_proof"
    assert refs[0].evidence_tier == 3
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
            "evidence_tier": 3,
            "verdict": "HALLMARK_PROOF",
            "reference_type": "hallmark_registry",
            "role_label": "REGISTRO DE PUNZÓN / MARCA",
            "evidence_quote": "The Tressemanes & Vogt / Raynaud factory mark appears after 1919",
            "reason": "Documenta el punzón concreto",
        },
        {
            "index": 1,
            "evidence_tier": 3,
            "verdict": "OBJECT_PROOF",
            "reference_type": "museum_archive",
            "role_label": "FICHA DE MUSEO",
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
                "evidence_tier": 3,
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


def test_drilldown_html_replaces_parent_when_child_is_tier3():
    forensic = _base_forensic(suggested_title="Ultima Thule Tumbler", category_name="Vidrio")
    parent = {
        "url": "https://www.iittala.com/en/collections/ultima-thule",
        "title": "Ultima Thule collection",
        "snippet": "",
        "source_name": "iittala.com",
        "origin": "serper_doc",
        "level": 1,
        "host": "iittala.com",
        "key": "https://iittala.com/en/collections/ultima-thule",
        "fetch_status": "ok",
        "excerpt": "Ultima Thule glass collection by Tapio Wirkkala.",
        "raw_html": (
            '<a href="/en/products/ultima-thule-tumbler-95cl">Ultima Thule tumbler 95cl</a>'
        ),
        "evidence_tier": 2,
        "reference_type": "official_catalog",
        "evidence_scope": "object_proof",
        "verification_note": "colección",
        "evidence_quote": "colección",
        "role_label": "CATÁLOGO OFICIAL DE COLECCIÓN",
    }
    children = _extract_internal_drilldown_candidates(
        parent,
        forensic,
        object_query='Iittala "Ultima Thule" tumbler',
        seen_keys={parent["key"]},
    )
    assert len(children) == 1
    assert "ultima-thule-tumbler" in children[0]["url"]
    child_live = [
        {
            **children[0],
            "fetch_status": "ok",
            "excerpt": "Ultima Thule tumbler 95cl designed by Tapio Wirkkala.",
            "raw_html": "",
        }
    ]
    round1 = [parent]
    judge_side_effect = [
        (round1, []),
        (
            [
                {
                    **child_live[0],
                    "evidence_tier": 3,
                    "reference_type": "official_catalog",
                    "evidence_scope": "object_proof",
                    "verification_note": "ficha exacta",
                    "evidence_quote": "Ultima Thule tumbler 95cl designed by Tapio Wirkkala.",
                    "role_label": "FICHA OFICIAL DE PRODUCTO",
                    "parent_key": parent["key"],
                }
            ],
            [],
        ),
    ]

    def _fake_judge(_forensic, candidates, **_kwargs):
        return judge_side_effect.pop(0)

    with (
        patch(
            "agents.documentary_search._plan_documentary_queries",
            return_value=("Ultima Thule", "Tapio archive", []),
        ),
        patch(
            "agents.documentary_search._collect_candidates",
            return_value=([parent], [], 1),
        ),
        patch(
            "agents.documentary_search._enrich_with_excerpts",
            side_effect=lambda rows: rows,
        ),
        patch(
            "agents.documentary_search._judge_documentary_candidates",
            side_effect=_fake_judge,
        ),
        patch(
            "agents.documentary_search._plan_rescue_query",
            side_effect=AssertionError("rescue no debe dispararse"),
        ),
    ):
        refs, _traces, _summary = resolve_documentary_references(forensic, client=MagicMock())
    assert len(refs) == 1
    assert refs[0].evidence_tier == 3
    assert "products" in refs[0].url


def test_no_drilldown_or_rescue_when_round1_has_two_tier3():
    forensic = _base_forensic()
    live = [
        {
            "url": f"https://museum.example.org/object/{index}",
            "title": f"Obj {index}",
            "snippet": "sn",
            "source_name": "museum.example.org",
            "origin": "serper_doc",
            "level": 1,
            "host": "museum.example.org",
            "key": f"https://museum.example.org/object/{index}",
            "fetch_status": "ok",
            "excerpt": f"Museum object proof {index}",
        }
        for index in (1, 2)
    ]
    approved = [
        {
            "url": row["url"],
            "title": row["title"],
            "source_name": row["source_name"],
            "origin": row["origin"],
            "host": row["host"],
            "key": row["key"],
            "reference_type": "museum_archive",
            "evidence_scope": "object_proof",
            "verification_note": "ficha",
            "evidence_quote": row["excerpt"],
            "evidence_tier": 3,
            "role_label": "FICHA DE MUSEO",
        }
        for row in live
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
            "agents.documentary_search._judge_documentary_candidates",
            return_value=(approved, []),
        ),
        patch(
            "agents.documentary_search._extract_internal_drilldown_candidates",
            side_effect=AssertionError("drill-down no debe dispararse"),
        ),
        patch(
            "agents.documentary_search._plan_rescue_query",
            side_effect=AssertionError("rescue no debe dispararse"),
        ),
    ):
        refs, _traces, summary = resolve_documentary_references(forensic, client=MagicMock())
    assert len(refs) == 2
    assert all(ref.evidence_tier == 3 for ref in refs)
    assert "positiva" in summary.casefold()


def test_rescue_round_when_no_tier2_or_tier3():
    forensic = _base_forensic()
    tier1_only = [
        {
            "url": "https://www.emmamuseum.fi/en/exhibitions/glass",
            "title": "Exhibition",
            "snippet": "snippet",
            "source_name": "emmamuseum.fi",
            "origin": "serper_doc",
            "level": 1,
            "host": "emmamuseum.fi",
            "key": "https://emmamuseum.fi/en/exhibitions/glass",
            "fetch_status": "ok",
            "excerpt": "Exhibition mentions Ultima Thule by Tapio Wirkkala.",
        }
    ]
    rescue_shell = {
        "url": "https://www.iittala.com/fi/tuotteet/ultima-thule-lasi",
        "title": "Ultima Thule",
        "snippet": "suomalainen lasi",
        "source_name": "iittala.com",
        "origin": "serper_doc",
        "level": 1,
        "host": "iittala.com",
        "key": "https://iittala.com/fi/tuotteet/ultima-thule-lasi",
        "fetch_status": "ok",
        "excerpt": "Ultima Thule lasi Tapio Wirkkala.",
        "raw_html": "",
    }
    with (
        patch(
            "agents.documentary_search._collect_candidates",
            return_value=(tier1_only, [], 2),
        ),
        patch(
            "agents.documentary_search._enrich_with_excerpts",
            side_effect=lambda rows: rows,
        ),
        patch(
            "agents.documentary_search._judge_documentary_candidates",
            side_effect=[
                (
                    [
                        {
                            **tier1_only[0],
                            "reference_type": "museum_archive",
                            "evidence_scope": "context_reference",
                            "verification_note": "expo",
                            "evidence_quote": "Exhibition mentions Ultima Thule",
                            "evidence_tier": 1,
                            "role_label": "EXPOSICIÓN MUSEÍSTICA",
                        }
                    ],
                    ["[DOC_REF] REJECT other"],
                ),
                (
                    [
                        {
                            **rescue_shell,
                            "reference_type": "official_catalog",
                            "evidence_scope": "object_proof",
                            "verification_note": "ficha fi",
                            "evidence_quote": "Ultima Thule lasi Tapio Wirkkala.",
                            "evidence_tier": 3,
                            "role_label": "FICHA OFICIAL DE PRODUCTO",
                        }
                    ],
                    [],
                ),
            ],
        ),
        patch(
            "agents.documentary_search._plan_rescue_query",
            return_value='Iittala "Ultima Thule" tuote arkisto',
        ),
        patch(
            "agents.documentary_search._serper_documentary_search",
            return_value=[{"link": rescue_shell["url"], "title": rescue_shell["title"], "snippet": "fi"}],
        ),
    ):
        refs, traces, _summary = resolve_documentary_references(forensic, client=MagicMock())
    assert any(ref.evidence_tier == 3 for ref in refs)
    assert refs


def test_extract_technical_identifiers_from_patent_prose():
    forensic = _base_forensic(
        serial_decoding={
            "swiss": "PAT. No 3810750",
            "us": "US PAT No 2354561",
        },
    )
    ordered = _extract_technical_identifiers(forensic)
    assert "US2354561" in ordered
    assert "3810750" in ordered
    assert ordered.index("US2354561") < ordered.index("3810750")


def test_fallback_query_plan_compact_and_patent_hallmark():
    long_signal = " ".join(["Tressemanes Vogt Raynaud Limoges mark detail"] * 8)
    forensic = _base_forensic(
        suggested_title="Encendedor Dunhill Rollagas variant",
        category_name="Encendedores de lujo coleccionables antiguos",
        authenticity_signals=[long_signal],
        serial_decoding={"us": "US PAT No 2354561"},
    )
    object_query, hallmark_query = _fallback_query_plan(forensic)
    assert len(object_query.split()) <= 8
    assert long_signal.split()[0] not in object_query
    assert hallmark_query == "US2354561 patent"
    assert _is_technical_identifier_query(hallmark_query)


def test_rescue_deterministic_when_gemini_plan_returns_none():
    forensic = _base_forensic(
        serial_decoding={
            "us": "US PAT No 2354561",
            "ch": "PAT. No 3810750",
        },
    )
    tier1_only = [
        {
            "url": "https://www.emmamuseum.fi/en/exhibitions/glass",
            "title": "Exhibition",
            "snippet": "snippet",
            "source_name": "emmamuseum.fi",
            "origin": "serper_doc",
            "level": 1,
            "host": "emmamuseum.fi",
            "key": "https://emmamuseum.fi/en/exhibitions/glass",
            "fetch_status": "ok",
            "excerpt": "Context only.",
        }
    ]
    rescue_shell = {
        "url": "https://patents.example.com/3810750",
        "title": "Patent 3810750",
        "snippet": "archive",
        "source_name": "patents.example.com",
        "origin": "serper_doc",
        "level": 1,
        "host": "patents.example.com",
        "key": "https://patents.example.com/3810750",
        "fetch_status": "ok",
        "excerpt": "Patent document 3810750.",
        "raw_html": "",
    }
    serper_queries: list[str] = []

    def _capture_rescue_serper(query: str, **kwargs):
        serper_queries.append(query)
        return [
            {
                "link": rescue_shell["url"],
                "title": rescue_shell["title"],
                "snippet": rescue_shell["snippet"],
            }
        ]

    with (
        patch(
            "agents.documentary_search._plan_documentary_queries",
            return_value=(
                "Encendedor Dunhill catalogue archive",
                "US2354561 patent",
                [],
            ),
        ),
        patch(
            "agents.documentary_search._collect_candidates",
            return_value=(tier1_only, [], 2),
        ),
        patch(
            "agents.documentary_search._enrich_with_excerpts",
            side_effect=lambda rows: rows,
        ),
        patch(
            "agents.documentary_search._judge_documentary_candidates",
            side_effect=[
                (
                    [
                        {
                            **tier1_only[0],
                            "reference_type": "museum_archive",
                            "evidence_scope": "context_reference",
                            "verification_note": "expo",
                            "evidence_quote": "Context only.",
                            "evidence_tier": 1,
                            "role_label": "EXPOSICIÓN MUSEÍSTICA",
                        }
                    ],
                    ["[DOC_REF] REJECT other"],
                ),
                (
                    [
                        {
                            **rescue_shell,
                            "reference_type": "official_catalog",
                            "evidence_scope": "object_proof",
                            "verification_note": "pat",
                            "evidence_quote": "Patent document 3810750.",
                            "evidence_tier": 2,
                            "role_label": "REGISTRO DE PATENTE",
                        }
                    ],
                    [],
                ),
            ],
        ),
        patch(
            "agents.documentary_search._plan_rescue_query",
            return_value=None,
        ),
        patch(
            "agents.documentary_search._serper_documentary_search",
            side_effect=_capture_rescue_serper,
        ),
    ):
        _refs, traces, _summary = resolve_documentary_references(forensic, client=MagicMock())
    assert any("Rescate determinista" in line for line in traces)
    assert serper_queries
    assert "3810750" in serper_queries[0].casefold()
