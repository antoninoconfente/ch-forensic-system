"""Motor híbrido de precios: reglas deterministas, sin red ni LLM."""

from __future__ import annotations

import re

from agents.schemas import MarketComparable, MarketValuationReport

FX_TO_EUR = {"EUR": 1.0, "USD": 0.92, "GBP": 1.17, "CHF": 1.05}

_OPEN_MARKET_RE = re.compile(
    r"(?<![a-z0-9])(?:ebay|etsy|1stdibs|chrono24|vinted|wallapop|todocoleccion|chairish|pamono)(?![a-z0-9])",
    re.IGNORECASE,
)
_NUMBER_TOKEN = re.compile(r"\d{1,3}(?:[.\s]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?")
_RANGE_SPLIT = re.compile(r"[-–—]")
_TIER_WEIGHTS = {
    "EXACT_MATCH": 1.0,
    "CLOSE_VARIANT": 0.65,
    "CATEGORY_PROXY": 0.35,
    "": 0.25,
    "INSUFFICIENT_DATA": 0.25,
}


def enforce_comparable_price_type(comp: MarketComparable) -> tuple[MarketComparable, str | None]:
    """Reclasifica un remate declarado en un marketplace de anuncios abiertos."""
    if comp.price_type != "sold_auction":
        return comp, None
    host_blob = f"{comp.url or ''} {comp.source or ''}"
    if not _OPEN_MARKET_RE.search(host_blob):
        return comp, None
    updated = comp.model_copy(update={"price_type": "active_listing"})
    title = (comp.title or comp.url or "comparable").strip()
    note = (
        "[PRICE_TYPE_GUARD] Reclasificado como anuncio activo "
        f"(marketplace abierto sin confirmación de remate): {title}"
    )
    return updated, note


def _parse_localized_number(token: str) -> float | None:
    text = token.strip().replace(" ", "")
    if not text:
        return None
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        parts = text.split(",")
        if len(parts) > 2 or (len(parts) == 2 and len(parts[-1]) == 3):
            text = text.replace(",", "")
        else:
            text = text.replace(",", ".")
    elif "." in text:
        parts = text.split(".")
        if len(parts) > 2 or (len(parts) == 2 and len(parts[-1]) == 3):
            text = text.replace(".", "")
    try:
        value = float(text)
    except ValueError:
        return None
    return value if value > 0 else None


def _currency_code(price_text: str) -> str:
    folded = price_text.upper()
    if "CHF" in folded:
        return "CHF"
    if "GBP" in folded or "£" in price_text:
        return "GBP"
    if "USD" in folded or "US$" in folded.replace(" ", "") or "$" in price_text:
        return "USD"
    return "EUR"


def parse_price_to_eur(price_text: str) -> float | None:
    """Convierte un importe o rango textual a EUR. None si no hay cifra válida."""
    raw = str(price_text or "").strip()
    if not raw:
        return None
    tokens = [_parse_localized_number(match.group(0)) for match in _NUMBER_TOKEN.finditer(raw)]
    amounts = [value for value in tokens if value is not None]
    if not amounts:
        return None
    if len(amounts) >= 2 and _RANGE_SPLIT.search(raw):
        amount = (amounts[0] + amounts[1]) / 2.0
    else:
        amount = amounts[0]
    rate = FX_TO_EUR.get(_currency_code(raw), 1.0)
    eur = amount * rate
    return eur if eur > 0 else None


def _weight_for(match_tier: str) -> float:
    return _TIER_WEIGHTS.get(match_tier or "", 0.25)


def _weighted_percentile(pairs: list[tuple[float, float]], quantile: float) -> float:
    ordered = sorted(pairs, key=lambda item: item[0])
    total = sum(weight for _, weight in ordered)
    if total <= 0:
        return ordered[0][0]
    target = total * quantile
    acc = 0.0
    for price, weight in ordered:
        acc += weight
        if acc >= target:
            return price
    return ordered[-1][0]


def _effective_eur(raw_eur: float, price_type: str, liquidity_discount: float) -> float:
    if price_type == "active_listing":
        return raw_eur * (1.0 - liquidity_discount)
    if price_type in {"sold_auction", "catalog_estimate"}:
        return raw_eur
    return raw_eur * 0.80


def compute_statistical_anchor(
    comparables: list[MarketComparable],
    *,
    liquidity_discount: float = 0.35,
) -> dict:
    """Ancla ponderada por nivel de coincidencia, con descuento de liquidez."""
    rows: list[dict] = []
    weighted: list[tuple[float, float]] = []
    exact_count = 0
    close_count = 0
    for comp in comparables or []:
        raw_eur = parse_price_to_eur(str(comp.price_estimate or ""))
        verdict = str(getattr(comp, "visual_verdict", "") or "")
        completeness = bool(getattr(comp, "visual_completeness_mismatch", False))
        if raw_eur is None and verdict != "VISUAL_MISMATCH":
            continue
        tier = str(comp.match_tier or "").strip()
        verdict_upper = str(verdict or "").strip().upper()
        if verdict_upper == "SIMILAR_VISUAL" and tier.upper() == "EXACT_MATCH":
            tier = "CLOSE_VARIANT"
        if verdict == "VISUAL_MISMATCH":
            rows.append(
                {
                    "title": comp.title or "",
                    "url": comp.url or "",
                    "source": comp.source or "",
                    "price_type": comp.price_type or "",
                    "match_tier": tier,
                    "raw_eur": None if raw_eur is None else round(raw_eur, 2),
                    "effective_eur": None,
                    "weight": 0.0,
                    "liquidity_discount_applied": comp.price_type == "active_listing",
                    "excluded_by_visual_judge": True,
                    "completeness_mismatch": completeness,
                }
            )
            continue
        if tier.upper() == "EXACT_MATCH":
            exact_count += 1
        elif tier.upper() == "CLOSE_VARIANT":
            close_count += 1
        effective = _effective_eur(raw_eur, comp.price_type or "", liquidity_discount)
        weight = _weight_for(tier)
        if completeness:
            weight = min(weight, 0.20)
        weighted.append((effective, weight))
        rows.append(
            {
                "title": comp.title or "",
                "url": comp.url or "",
                "source": comp.source or "",
                "price_type": comp.price_type or "",
                "match_tier": tier,
                "raw_eur": round(raw_eur, 2),
                "effective_eur": round(effective, 2),
                "weight": weight,
                "liquidity_discount_applied": comp.price_type == "active_listing",
                "excluded_by_visual_judge": False,
                "completeness_mismatch": completeness,
            }
        )

    valid_count = sum(1 for row in rows if not row.get("excluded_by_visual_judge"))
    if valid_count == 0:
        anchor_mid = None
        anchor_low = None
        anchor_high = None
        max_effective = None
    elif valid_count == 1:
        anchor_mid = weighted[0][0]
        anchor_low = anchor_mid * 0.80
        anchor_high = anchor_mid * 1.20
        max_effective = anchor_mid
    else:
        anchor_mid = _weighted_percentile(weighted, 0.50)
        anchor_low = _weighted_percentile(weighted, 0.25)
        anchor_high = _weighted_percentile(weighted, 0.75)
        max_effective = max(price for price, _weight in weighted)

    if exact_count >= 2:
        confidence_cap = 95
    elif exact_count == 1:
        confidence_cap = 80
    elif close_count >= 2:
        confidence_cap = 70
    elif close_count == 1:
        confidence_cap = 60
    elif valid_count >= 1:
        confidence_cap = 50
    else:
        confidence_cap = 35

    return {
        "anchor_mid": None if anchor_mid is None else round(anchor_mid, 2),
        "anchor_low": None if anchor_low is None else round(anchor_low, 2),
        "anchor_high": None if anchor_high is None else round(anchor_high, 2),
        "max_effective_eur": None if max_effective is None else round(max_effective, 2),
        "valid_count": valid_count,
        "exact_count": exact_count,
        "close_count": close_count,
        "confidence_cap": confidence_cap,
        "liquidity_discount": liquidity_discount,
        "comparables": rows,
    }


def _amount_eur(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if number > 0 else None
    return parse_price_to_eur(str(value))


def detect_valuation_red_flags(
    report: MarketValuationReport,
    anchor: dict,
    *,
    has_intrinsic_floor: bool = False,
) -> list[str]:
    """Banderas objetivas de la banda frente al ancla neta en EUR."""
    flags: list[str] = []
    low = _amount_eur(report.estimated_value_low)
    high = _amount_eur(report.estimated_value_high)
    ceiling = _amount_eur(report.recommended_acquisition_ceiling)
    if low is not None and high is not None and low > high:
        flags.append(
            f"Incoherencia matemática: el mínimo ({low:.0f} EUR) supera al máximo ({high:.0f} EUR)."
        )
    if low is not None and high is not None and ceiling is not None and ceiling >= high:
        flags.append(
            "Incoherencia matemática: el techo de adquisición "
            f"({ceiling:.0f} EUR) no queda por debajo del máximo ({high:.0f} EUR)."
        )
    valid_count = int(anchor.get("valid_count") or 0)
    max_effective = anchor.get("max_effective_eur")
    anchor_high = anchor.get("anchor_high")
    if (
        valid_count >= 2
        and not has_intrinsic_floor
        and high is not None
        and isinstance(max_effective, (int, float))
        and max_effective > 0
        and high > float(max_effective) * 1.6
    ):
        multiple = high / float(max_effective)
        flags.append(
            "Desviación marcada sobre comparables: la banda alta "
            f"{high:.0f} EUR es {multiple:.2f}× el máximo neto "
            f"({float(max_effective):.0f} EUR, con descuento de liquidez ya aplicado)."
        )
    if (
        valid_count >= 2
        and not has_intrinsic_floor
        and low is not None
        and isinstance(anchor_high, (int, float))
        and float(anchor_high) > 0
        and low > float(anchor_high) * 1.5
    ):
        flags.append(
            "Desviación marcada sobre la mediana: el mínimo "
            f"{low:.0f} EUR supera 1,5× el techo estadístico "
            f"({float(anchor_high):.0f} EUR)."
        )
    return flags
