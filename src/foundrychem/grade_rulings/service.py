"""牌号核定编排：逐炉裁决、台账提交、核定后纠偏单重构。"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence

from .analysis import RulingLedger, adjudicate_heat
from .contracts import (
    RULING_DELIVERED,
    RULING_DOWNGRADE,
    RULING_HOLD,
    RULING_MAINTAIN,
    HeatRuling,
)


def _measurements_index(measurements: Iterable[Mapping]) -> dict[tuple[str, str], dict]:
    return {(row["heat"], row["element"]): dict(row) for row in measurements}


def rule_shift(
    *,
    plan_rows: Sequence[Mapping],
    materials_by_heat: Mapping[str, Mapping],
    measurements: Iterable[Mapping],
    estimates: Mapping,
    config: Mapping,
    grade_chain: Mapping[str, str],
    delivered_heats: frozenset[str],
    ledger: RulingLedger,
    check_band: Callable,
    make_limit: Callable,
    residual: Callable,
    features: Callable,
) -> tuple[tuple[HeatRuling, ...], tuple[dict, ...], dict]:
    """对班组内全部炉次核定可交割牌号，并返回核定后的有效纠偏行。"""
    measured = _measurements_index(measurements)
    grade_bounds = config["grade_bounds"]
    global_required = tuple(next(iter(grade_bounds.values())).keys())
    grouped: dict[str, list[Mapping]] = defaultdict(list)
    for row in plan_rows:
        grouped[row["heat"]].append(row)

    provisional: list[HeatRuling] = []
    for heat in sorted(grouped):
        rows = sorted(grouped[heat], key=lambda item: item["element"])
        original_grade = rows[0]["grade"]
        material = materials_by_heat.get(heat)
        required = tuple(grade_bounds[original_grade].keys()) if original_grade in grade_bounds else global_required
        if heat in delivered_heats:
            provisional.append(
                HeatRuling(
                    heat=heat,
                    original_grade=original_grade,
                    decided_grade=original_grade,
                    ruling=RULING_DELIVERED,
                    reason="已交割炉次保持原记录",
                    blocked_elements=(),
                    candidate_elements=(),
                    released_units=0,
                )
            )
            continue
        provisional.append(
            adjudicate_heat(
                heat=heat,
                original_grade=original_grade,
                candidate_grade=grade_chain.get(original_grade),
                required_elements=required,
                material=material,
                measurements=measured,
                estimates=estimates,
                grade_bounds=grade_bounds,
                assay_spread=config["assay_spread"],
                required_support=config["required_support"],
                distance_limit=config["distance_limit"],
                plan_rows=rows,
                delivered=delivered_heats,
                check_band=check_band,
                make_limit=make_limit,
                residual=residual,
                features=features,
            )
        )

    rulings = ledger.commit(tuple(provisional), delivered_heats)
    ruling_by_heat = {item.heat: item for item in rulings}

    effective_rows: list[dict] = []
    for row in sorted(plan_rows, key=lambda item: (item["heat"], item["element"])):
        ruling = ruling_by_heat[row["heat"]]
        updated = dict(row)
        if ruling.ruling == RULING_DOWNGRADE:
            # 原子改判：整炉切到低牌号，原牌号台架预留归零，不允许只改单个元素。
            updated["grade"] = ruling.decided_grade
            updated["approved_units"] = 0
            updated["reason"] = RULING_DOWNGRADE
            verdict = next((v for v in ruling.candidate_elements if v.element == row["element"]), None)
            if verdict is not None:
                updated["predicted"] = round(verdict.predicted_pct, 5)
                updated["low"] = round(verdict.band_low, 5)
                updated["high"] = round(verdict.band_high, 5)
        elif ruling.ruling == RULING_HOLD:
            # 切换失败保留原牌号结论，但该炉不再占用原牌号台架预留。
            updated["approved_units"] = 0
            updated["reason"] = RULING_HOLD
        # 维持原牌号与已交割炉次：原记录（含预留与处置词）原样保留。
        effective_rows.append(updated)

    counts = {
        RULING_MAINTAIN: sum(item.ruling == RULING_MAINTAIN for item in rulings),
        RULING_DOWNGRADE: sum(item.ruling == RULING_DOWNGRADE for item in rulings),
        RULING_HOLD: sum(item.ruling == RULING_HOLD for item in rulings),
        RULING_DELIVERED: sum(item.ruling == RULING_DELIVERED for item in rulings),
    }
    totals = {
        "核定炉次": len(rulings),
        "维持原牌号炉次": counts[RULING_MAINTAIN],
        "改判低牌号炉次": counts[RULING_DOWNGRADE],
        "回炉挂起炉次": counts[RULING_HOLD],
        "已交割保持炉次": counts[RULING_DELIVERED],
        "累计释放台架单位": sum(item.released_units for item in rulings),
    }
    return rulings, tuple(effective_rows), totals
