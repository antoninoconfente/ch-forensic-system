"""UI de comparables y blindaje de auto-revisión del tasador."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from agents.market_analyst import MarketIntelligenceAgent
from agents.schemas import MarketComparable, MarketValuationReport
from ui import contract_views


def test_unverified_label_is_explicit():
    assert contract_views._VISUAL_VERDICT_LABELS["UNVERIFIED"] == "Sin verificación visual"


def test_split_comparables_separates_visual_mismatch():
    rows = [
        {"title": "Activo", "visual_verdict": "EXACT_VISUAL"},
        {"title": "Descartado", "visual_verdict": "VISUAL_MISMATCH"},
        {"title": "Sin juzgar", "visual_verdict": "UNVERIFIED"},
    ]
    active, discarded = contract_views._split_comparables_by_visual_verdict(rows)
    assert len(active) == 2
    assert len(discarded) == 1
    assert discarded[0]["title"] == "Descartado"


def test_render_comparables_uses_expansion_for_discarded_only():
    rows = [
        {"title": "Ok", "visual_verdict": "EXACT_VISUAL", "source": "x"},
        {"title": "Bad", "visual_verdict": "VISUAL_MISMATCH", "source": "y"},
    ]
    expansion_labels: list[str] = []
    card_calls: list[bool] = []

    class _ExpansionCtx:
        def classes(self, *_args, **_kwargs):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def _track_card(_row, *, visual_mismatch=False):
        card_calls.append(visual_mismatch)

    def _fake_expansion(label):
        expansion_labels.append(str(label))
        return _ExpansionCtx()

    with (
        patch.object(contract_views, "_heading"),
        patch.object(contract_views, "_render_comparable_card", side_effect=_track_card),
        patch.object(contract_views.ui, "html"),
        patch.object(contract_views.ui, "expansion", side_effect=_fake_expansion),
    ):
        contract_views._render_comparables("Comparables externos", rows, is_internal=False)

    assert any("descartados por auditoría visual" in label for label in expansion_labels)
    assert card_calls.count(False) == 1
    assert card_calls.count(True) == 1


def test_restore_visual_judgement_drops_unjudged_comparables():
    agent = MarketIntelligenceAgent()
    judged = [
        MarketComparable(
            title="Lote A",
            url="https://example.com/a",
            visual_verdict="EXACT_VISUAL",
            visual_audit_note="ok",
            visual_completeness_mismatch=False,
            thumbnail_url="https://img/a.jpg",
            match_tier="EXACT_MATCH",
        )
    ]
    revised = MarketValuationReport(
        estimated_value_low=50,
        estimated_value_high=100,
        external_comparables=[
            {
                "title": "Lote A",
                "url": "https://example.com/a",
                "price_estimate": "80 EUR",
            },
            {
                "title": "Inyectado",
                "url": "https://evil.com/new",
                "price_estimate": "40 EUR",
            },
        ],
    )
    restored = agent._restore_visual_judgement(revised, judged)
    assert len(restored.external_comparables) == 1
    kept = restored.external_comparables[0]
    assert kept.visual_verdict == "EXACT_VISUAL"
    assert kept.visual_audit_note == "ok"
    assert any(
        "Descartado comparable no auditado visualmente" in line
        for line in (restored.global_audit_trail or [])
    )