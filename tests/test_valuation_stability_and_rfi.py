"""Regresión: paridad RFI UI/orquestador, rescate visual y guardia anti-degradación."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from agents.market_analyst import MarketIntelligenceAgent
from agents.orchestrator import ExpertCouncilOrchestrator
from agents.schemas import MarketComparable, MarketValuationReport
from utils.expedient_workflow import market_valuation_is_computed
from utils.rfi_workflow import get_expedient_rfi_snapshot

RFI_PROMPT = "¿Puede confirmar el punzón en la base del pie?"


def _forensic_metadata(*, with_open_rfi: bool = True) -> dict:
    requests = []
    if with_open_rfi:
        requests.append(
            {
                "user_prompt": RFI_PROMPT,
                "direct_question": RFI_PROMPT,
                "request_type": "verificacion_visual",
                "is_resolved": False,
                "internal_reasoning": "Dato físico requerido para cierre pericial.",
            }
        )
    return {
        "taxonomy_key": "test_obj",
        "category_name": "Objeto de prueba",
        "suggested_title": "Pieza test",
        "technical_summary": "Resumen técnico de prueba.",
        "forensic_report": {
            "taxonomy_key": "test_obj",
            "category_name": "Objeto de prueba",
            "suggested_title": "Pieza test",
            "technical_summary": "Resumen técnico de prueba.",
            "expert_requests": requests,
        },
        "global_audit_trail": [],
    }


def test_rfi_snapshot_and_recalculate_agree_when_question_answered():
    meta = _forensic_metadata(with_open_rfi=True)
    meta["question_answers"] = {RFI_PROMPT: "Punzón legible: hallmarks visibles en la base."}
    dictamen = "## Alertas\nSin alertas críticas.\n\n## Dictamen\nTexto."
    snap = get_expedient_rfi_snapshot(meta, dictamen, meta.get("question_answers"))
    assert snap["is_paused"] is False
    assert snap["pending_count"] == 0

    orch = ExpertCouncilOrchestrator(legacy_agent=MagicMock())
    orch.legacy_agent.update_appraisal.return_value = dictamen
    orch.legacy_agent.drain_api_metrics.return_value = []
    empty_bad = MarketValuationReport(
        estimated_value_low="Pendiente",
        estimated_value_high="Pendiente",
        external_comparables=[],
    )
    with (
        patch(
            "agents.documentary_search.backfill_documentary_references",
            return_value=None,
        ),
        patch.object(orch.market_agent, "analyze", return_value=empty_bad),
        patch(
            "agents.orchestrator._resolve_recalc_evidence_images",
            return_value=[],
        ),
    ):
        result = orch.recalculate_market_and_buyers(
            case_id="EXP-CH-RFI-OK",
            metadata=meta,
            object_description="Pieza test",
            context_notes="Notas",
            dictamen_text=dictamen,
            case_folder="/tmp",
            legacy_agent=orch.legacy_agent,
        )
    assert result.get("rfi_paused") is not True
    assert result.get("orchestrator_halt") != "RFI"


def test_rfi_snapshot_and_recalculate_agree_when_pending():
    meta = _forensic_metadata(with_open_rfi=True)
    dictamen = "## Alertas\nPregunta abierta.\n\n## Dictamen\nTexto."
    snap = get_expedient_rfi_snapshot(meta, dictamen)
    assert snap["is_paused"] is True
    assert len(snap["pending_requests"]) >= 1

    orch = ExpertCouncilOrchestrator(legacy_agent=MagicMock())
    result = orch.recalculate_market_and_buyers(
        case_id="EXP-CH-RFI-BLOCK",
        metadata=meta,
        object_description="Pieza test",
        context_notes="Notas",
        dictamen_text=dictamen,
        case_folder="/tmp",
        legacy_agent=orch.legacy_agent,
    )
    assert result.get("rfi_paused") is True
    assert result.get("orchestrator_halt") == "RFI"
    questions = result.get("pending_rfi_questions") or []
    assert any(RFI_PROMPT.casefold() in str(q).casefold() for q in questions)


def test_visual_rescue_adopts_valid_comparables():
    agent = MarketIntelligenceAgent()
    agent.client = MagicMock()
    mismatch = MarketComparable(
        title="Lote mixto ebay",
        url="https://example.com/lot-mix",
        price_estimate="100 EUR",
        visual_verdict="VISUAL_MISMATCH",
        visual_audit_note="conjunto de piezas distintas",
        match_tier="CATEGORY_PROXY",
    )
    report = MarketValuationReport(
        estimated_value_low=50,
        estimated_value_high=150,
        external_comparables=[mismatch],
    )
    rescued = MarketComparable(
        title="Pieza individual",
        url="https://example.com/single",
        price_estimate="120 EUR",
        match_tier="EXACT_MATCH",
    )
    rescue_report = MarketValuationReport(
        estimated_value_low=80,
        estimated_value_high=130,
        external_comparables=[rescued],
    )
    judged_valid = rescued.model_copy(
        update={"visual_verdict": "EXACT_VISUAL", "match_tier": "EXACT_MATCH"}
    )
    calls = {"n": 0}

    def _fake_visual_judge(comps, **_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return [mismatch], ["[VISUAL_JUDGE] mismatch"]
        return [judged_valid], ["[VISUAL_JUDGE] exact"]

    with (
        patch("agents.market_analyst.run_visual_judge", side_effect=_fake_visual_judge),
        patch.object(
            agent,
            "_generate_json",
            return_value=json.dumps(rescue_report.model_dump(), ensure_ascii=False),
        ),
        patch.object(agent, "_sanitize_comparable_urls", side_effect=lambda r: r),
        patch.object(agent, "_apply_price_type_guards", side_effect=lambda r: r),
        patch.object(agent, "_self_audit_report", side_effect=lambda r, *a, **k: r),
        patch.object(agent, "_run_existence_pivot", return_value=""),
    ):
        finalized = agent._finalize_priced_report(
            report,
            {"taxonomy_key": "test"},
            case_id="EXP-VIS-RESCUE",
            user_email=None,
            search_tool=MagicMock(),
        )
    trail = " ".join(finalized.global_audit_trail or [])
    assert "[VISUAL_RESCUE]" in trail
    assert "recuperados" in trail.casefold()
    assert calls["n"] == 2


def test_visual_rescue_skipped_when_first_pass_has_valid_comparables():
    agent = MarketIntelligenceAgent()
    agent.client = MagicMock()
    exact = MarketComparable(
        title="Match",
        url="https://example.com/ok",
        price_estimate="90 EUR",
        visual_verdict="EXACT_VISUAL",
        match_tier="EXACT_MATCH",
    )
    report = MarketValuationReport(
        estimated_value_low=70,
        estimated_value_high=110,
        external_comparables=[exact],
    )
    with (
        patch("agents.market_analyst.run_visual_judge", return_value=([exact], [])) as mock_judge,
        patch.object(agent, "_run_visual_mismatch_rescue") as mock_rescue,
        patch.object(agent, "_self_audit_report", side_effect=lambda r, *a, **k: r),
        patch.object(agent, "_run_existence_pivot", return_value=""),
    ):
        agent._finalize_priced_report(
            report,
            {},
            case_id="EXP-VIS-SKIP",
            user_email=None,
            search_tool=MagicMock(),
        )
    mock_judge.assert_called_once()
    mock_rescue.assert_not_called()


def test_recalculate_preserves_prior_market_when_new_report_not_computable():
    prior = {
        "estimated_value_low": 80,
        "estimated_value_high": 130,
        "currency": "EUR",
        "external_comparables": [],
        "global_audit_trail": [],
    }
    assert market_valuation_is_computed(prior) is True
    meta = _forensic_metadata(with_open_rfi=False)
    meta["market_valuation_report"] = dict(prior)
    meta["market_value_range"] = "80 € – 130 €"
    dictamen = "## Dictamen\nBanda previa.\n\n---\n**Mercado Secundario Minorista** | 80 € – 130 €\n"
    bad = MarketValuationReport(
        estimated_value_low="Pendiente",
        estimated_value_high="Pendiente",
        external_comparables=[],
    )
    orch = ExpertCouncilOrchestrator(legacy_agent=MagicMock())
    orch.legacy_agent.update_appraisal.return_value = dictamen
    orch.legacy_agent.drain_api_metrics.return_value = []
    with (
        patch(
            "agents.documentary_search.backfill_documentary_references",
            return_value=None,
        ),
        patch.object(orch.market_agent, "analyze", return_value=bad),
        patch(
            "agents.orchestrator._resolve_recalc_evidence_images",
            return_value=[],
        ),
    ):
        result = orch.recalculate_market_and_buyers(
            case_id="EXP-GUARD-1",
            metadata=meta,
            object_description="Pieza test",
            context_notes="Notas",
            dictamen_text=dictamen,
            case_folder="/tmp",
            legacy_agent=orch.legacy_agent,
        )
    assert result.get("valuation_preserved_from_prior") is True
    preserved = result.get("market_valuation_report") or {}
    assert market_valuation_is_computed(preserved)
    assert preserved.get("estimated_value_low") == 80
    trail = result.get("global_audit_trail") or []
    assert any("[VALUATION_GUARD]" in str(line) for line in trail)
    orch.legacy_agent.update_appraisal.assert_not_called()
    assert market_valuation_is_computed(
        {"estimated_value_low": result.get("market_valuation_low"), "estimated_value_high": result.get("market_valuation_high")}
    ) or market_valuation_is_computed(preserved)


def test_recalculate_preserves_prior_when_recalc_has_band_but_zero_visual_support():
    prior = {
        "estimated_value_low": 130,
        "estimated_value_high": 220,
        "confidence_score": 60,
        "currency": "EUR",
        "external_comparables": [
            {
                "url": "https://auction.example.com/lot-valid",
                "title": "Lote consolidado",
                "price_estimate": "180 EUR",
                "visual_verdict": "EXACT_VISUAL",
                "price_type": "sold_auction",
            },
        ],
        "global_audit_trail": [],
    }
    meta = _forensic_metadata(with_open_rfi=False)
    meta["market_valuation_report"] = dict(prior)
    meta["market_value_range"] = "130 € – 220 €"
    dictamen = "## Dictamen\nBanda previa.\n\n---\n**Mercado Secundario Minorista** | 130 € – 220 €\n"
    mismatches = [
        {
            "url": f"https://auction.example.com/bad-{index}",
            "title": f"Lote descartado {index}",
            "price_estimate": f"{40 + index * 10} EUR",
            "visual_verdict": "VISUAL_MISMATCH",
            "price_type": "sold_auction",
        }
        for index in range(3)
    ]
    degraded = MarketValuationReport(
        estimated_value_low=40,
        estimated_value_high=75,
        confidence_score=35,
        external_comparables=mismatches,
    )
    orch = ExpertCouncilOrchestrator(legacy_agent=MagicMock())
    orch.legacy_agent.update_appraisal.return_value = dictamen
    orch.legacy_agent.drain_api_metrics.return_value = []
    with (
        patch(
            "agents.documentary_search.backfill_documentary_references",
            return_value=None,
        ),
        patch.object(orch.market_agent, "analyze", return_value=degraded),
        patch(
            "agents.orchestrator._resolve_recalc_evidence_images",
            return_value=[],
        ),
    ):
        result = orch.recalculate_market_and_buyers(
            case_id="EXP-GUARD-VISUAL",
            metadata=meta,
            object_description="Pieza test",
            context_notes="Notas",
            dictamen_text=dictamen,
            case_folder="/tmp",
            legacy_agent=orch.legacy_agent,
        )
    assert result.get("valuation_preserved_from_prior") is True
    preserved = result.get("market_valuation_report") or {}
    assert preserved.get("estimated_value_low") == 130
    assert preserved.get("estimated_value_high") == 220
    trail = result.get("global_audit_trail") or []
    assert any("[VALUATION_GUARD]" in str(line) for line in trail)
    orch.legacy_agent.update_appraisal.assert_not_called()
    assert result.get("dictamen_text") == dictamen


def test_visual_rescue_prompt_requires_brand_anchor_and_negative_exclusions():
    agent = MarketIntelligenceAgent()
    report = MarketValuationReport(
        estimated_value_low=50,
        estimated_value_high=90,
        external_comparables=[
            MarketComparable(
                url="https://auction.example.com/rollagas",
                title="Dunhill Rollagas",
                price_estimate="60 EUR",
                visual_verdict="VISUAL_MISMATCH",
                what_differs="Modelo Rollagas descartado",
            ),
        ],
    )
    captured: dict[str, str] = {}

    def _capture_generate(system: str, prompt: str, **kwargs):
        captured["system"] = system
        raise ValueError("stop-after-capture")

    handoff = {"suggested_title": "Dunhill Unique", "maker": "Dunhill"}
    with patch.object(agent, "_generate_json", side_effect=_capture_generate):
        try:
            agent._run_visual_mismatch_rescue(
                report,
                handoff,
                search_tool=MagicMock(),
                case_id="EXP-RESCUE-PROMPT",
                user_email=None,
                lens_visual_matches=None,
                evidence_image_paths=None,
            )
        except ValueError as exc:
            assert str(exc) == "stop-after-capture"
    system = captured.get("system") or ""
    assert "Anclaje estricto de marca" in system
    assert "-Rollagas" in system
    assert "operadores negativos" in system.casefold()


def test_restore_visual_judgement_blocks_similar_visual_re_escalation_to_exact():
    agent = MarketIntelligenceAgent()
    judged = [
        MarketComparable(
            title="Lote variante",
            url="https://auction.example.com/lot-1",
            visual_verdict="SIMILAR_VISUAL",
            visual_audit_note="modelo distinto",
            visual_completeness_mismatch=False,
            thumbnail_url="https://img.example/1.jpg",
            match_tier="CLOSE_VARIANT",
        ),
    ]
    revised = MarketValuationReport(
        estimated_value_low=50,
        estimated_value_high=100,
        external_comparables=[
            {
                "title": "Lote variante",
                "url": "https://auction.example.com/lot-1",
                "price_estimate": "80 EUR",
                "match_tier": "EXACT_MATCH",
            },
        ],
    )
    restored = agent._restore_visual_judgement(revised, judged)
    kept = restored.external_comparables[0]
    assert kept.visual_verdict == "SIMILAR_VISUAL"
    assert kept.match_tier == "CLOSE_VARIANT"
    assert kept.match_tier != "EXACT_MATCH"


def test_recalculate_allows_new_report_when_no_prior_computable():
    meta = _forensic_metadata(with_open_rfi=False)
    meta["market_valuation_report"] = {
        "estimated_value_low": "Pendiente",
        "estimated_value_high": "Pendiente",
    }
    dictamen = "## Dictamen\nSin banda.\n"
    fresh = MarketValuationReport(
        estimated_value_low=40,
        estimated_value_high=60,
        external_comparables=[],
    )
    orch = ExpertCouncilOrchestrator(legacy_agent=MagicMock())
    orch.legacy_agent.update_appraisal.return_value = dictamen
    orch.legacy_agent.drain_api_metrics.return_value = []
    with (
        patch(
            "agents.documentary_search.backfill_documentary_references",
            return_value=None,
        ),
        patch.object(orch.market_agent, "analyze", return_value=fresh),
        patch(
            "agents.orchestrator._resolve_recalc_evidence_images",
            return_value=[],
        ),
    ):
        result = orch.recalculate_market_and_buyers(
            case_id="EXP-GUARD-2",
            metadata=meta,
            object_description="Pieza test",
            context_notes="Notas",
            dictamen_text=dictamen,
            case_folder="/tmp",
            legacy_agent=orch.legacy_agent,
        )
    assert result.get("valuation_preserved_from_prior") is False
    saved = result.get("market_valuation_report") or {}
    assert saved.get("estimated_value_low") == 40