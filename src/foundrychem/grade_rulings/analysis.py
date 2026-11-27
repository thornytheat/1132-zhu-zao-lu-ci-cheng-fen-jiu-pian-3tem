"""牌号核定的纯领域逻辑与持久化台账。

设计约束（来自现场业务规则）：
1. 改判低牌号要求低牌号侧所有应验元素均落在区间内，不能只看原牌号超差项；
2. 低牌号样本或工况支持不足时禁止借用原牌号估算，直接回炉挂起；
3. 改判后原牌号台架预留归零；切换失败则完整保留原牌号结论，不存在半改；
4. 已交割炉次保持原记录，不进入改判台账；
5. 台账按炉次持久化，重跑同一班组只沿用既有结论，不重复改判、不重复释放台架。
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from threading import RLock

from .contracts import (
    GRADE_PASS_STATE,
    PASS_THROUGH_REASONS,
    RULING_DELIVERED,
    RULING_DOWNGRADE,
    RULING_HOLD,
    RULING_MAINTAIN,
    ElementVerdict,
    HeatRuling,
    RulingError,
)

_LEDGER_LOCK = RLock()


@dataclass(frozen=True, slots=True)
class ElementAssessment:
    """低牌号模型对单元素的独立评估结果。"""

    element: str
    predicted_pct: float
    band_low: float
    band_high: float
    limit_low: float
    limit_high: float
    support: int
    distance: float
    state: str

    def as_verdict(self) -> ElementVerdict:
        return ElementVerdict(
            element=self.element,
            predicted_pct=self.predicted_pct,
            band_low=self.band_low,
            band_high=self.band_high,
            limit_low=self.limit_low,
            limit_high=self.limit_high,
            support=self.support,
            distance=self.distance,
            state=self.state,
        )


def original_grade_blocked(element_rows) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """返回（原牌号未过元素, 未过原因集合）。

    只有“合格区间/无需纠偏”代表化学本身合格，“纠偏称量额度不足”属于额度问题，
    三类均不阻断原牌号；已批准复验说明原牌号化学仍超差、只是获得纠偏机会，
    必须参与改判/回炉核定。
    """
    blocked: list[str] = []
    reasons: set[str] = set()
    for row in element_rows:
        reason = row["reason"]
        if reason not in PASS_THROUGH_REASONS:
            blocked.append(row["element"])
            reasons.add(reason)
    return tuple(sorted(set(blocked))), tuple(sorted(reasons))


def assess_candidate_grade(
    *,
    heat,
    candidate_grade,
    required_elements,
    material,
    measurements,
    estimates,
    grade_bounds,
    assay_spread,
    required_support,
    distance_limit,
    check_band,
    make_limit,
    residual,
    features,
) -> tuple[ElementAssessment, ...]:
    """用低牌号自己的历史模型逐元素评估，禁止借用原牌号模型估算。"""
    assessments: list[ElementAssessment] = []
    for element in sorted(required_elements):
        sample = measurements.get((heat, element))
        bounds = grade_bounds.get(candidate_grade, {}).get(element)
        if sample is None or bounds is None or material is None or material.get("blocked"):
            # 证据链不完整：无法对低牌号形成独立证据。
            assessments.append(
                ElementAssessment(element, 0.0, 0.0, 0.0, bounds[0] if bounds else 0.0,
                                  bounds[1] if bounds else 0.0, 0, 0.0, "低牌号证据不足")
            )
            continue
        fit, errors = estimates[(candidate_grade, element)]
        drift, distance = residual(
            fit, features(material["reclaim_ratio"], material["mass_kg"], material["melt_temp"])
        )
        predicted = max(0.0, sample["pre_pct"] + drift)
        spec = make_limit(
            dict(
                element=element,
                grade=candidate_grade,
                low=bounds[0],
                high=bounds[1],
                predicted=predicted,
                shift=sample["spread"] / 2,
                distance=distance,
                minimum_validation=required_support,
            )
        )
        decision = check_band(spec, errors, support_distance=distance_limit)
        assessments.append(
            ElementAssessment(
                element=element,
                predicted_pct=predicted,
                band_low=decision["low"],
                band_high=decision["high"],
                limit_low=bounds[0],
                limit_high=bounds[1],
                support=errors.support,
                distance=distance,
                state=decision["state"],
            )
        )
    return tuple(assessments)


def _hold_reason(blocked_elements, assessments, required_elements) -> str:
    if not assessments:
        return "未配置可改判的低牌号"
    missing = sorted(set(required_elements) - {item.element for item in assessments})
    unsupported = [item.element for item in assessments if item.state != GRADE_PASS_STATE]
    if missing:
        return f"低牌号证据不完整（缺 {','.join(missing)}）"
    detail = "、".join(f"{item.element}:{item.state}" for item in assessments if item.state != GRADE_PASS_STATE)
    if any(item.state in ("验证炉次不足", "历史工况外复验", "低牌号证据不足") for item in assessments):
        return f"低牌号样本或工况支持不足，禁止借原牌号估算（{detail}）"
    return f"低牌号区间未全部命中（{detail}；原牌号未过 {','.join(blocked_elements) or '无'}）"


def adjudicate_heat(
    *,
    heat,
    original_grade,
    candidate_grade,
    required_elements,
    material,
    measurements,
    estimates,
    grade_bounds,
    assay_spread,
    required_support,
    distance_limit,
    plan_rows,
    delivered,
    check_band,
    make_limit,
    residual,
    features,
) -> HeatRuling:
    """对单炉给出三选一核定结论（不含已交割分支，已交割在台账层处理）。"""
    reserved = sum(row["approved_units"] for row in plan_rows)
    blocked_elements, _ = original_grade_blocked(plan_rows)

    if not blocked_elements:
        # 化学/证据全部通过：复验额度问题不影响原牌号结论。
        return HeatRuling(
            heat=heat,
            original_grade=original_grade,
            decided_grade=original_grade,
            ruling=RULING_MAINTAIN,
            reason="原牌号全部应验元素落在区间内",
            blocked_elements=(),
            candidate_elements=(),
            released_units=0,
        )

    assessments: tuple[ElementAssessment, ...] = ()
    if candidate_grade is not None and material is not None and not material.get("blocked"):
        assessments = assess_candidate_grade(
            heat=heat,
            candidate_grade=candidate_grade,
            required_elements=required_elements,
            material=material,
            measurements=measurements,
            estimates=estimates,
            grade_bounds=grade_bounds,
            assay_spread=assay_spread,
            required_support=required_support,
            distance_limit=distance_limit,
            check_band=check_band,
            make_limit=make_limit,
            residual=residual,
            features=features,
        )

    all_pass = (
        bool(assessments)
        and len({item.element for item in assessments}) == len(required_elements)
        and all(item.state == GRADE_PASS_STATE for item in assessments)
    )
    if all_pass:
        # 原子改判：所有元素独立证据齐备且全部命中低牌号区间，原牌号预留同步归零。
        return HeatRuling(
            heat=heat,
            original_grade=original_grade,
            decided_grade=candidate_grade,
            ruling=RULING_DOWNGRADE,
            reason=f"低牌号 {candidate_grade} 全部应验元素落在区间内，原牌号预留归零",
            blocked_elements=blocked_elements,
            candidate_elements=tuple(item.as_verdict() for item in assessments),
            released_units=reserved,
        )

    # 切换失败：完整保留原牌号结论（含其台架预留），不许半改。
    return HeatRuling(
        heat=heat,
        original_grade=original_grade,
        decided_grade=original_grade,
        ruling=RULING_HOLD,
        reason=_hold_reason(blocked_elements, assessments, required_elements),
        blocked_elements=blocked_elements,
        candidate_elements=tuple(item.as_verdict() for item in assessments),
        released_units=0,
    )


class RulingLedger:
    """班组级核定台账：落盘 JSON，进程内加锁，写入采用临时文件原子替换。"""

    def __init__(self, path: str | os.PathLike[str], shift_id: str):
        self.path = Path(path)
        self.shift_id = shift_id
        self._lock = RLock()

    def _load(self) -> dict:
        if not self.path.exists():
            return {"shift_id": self.shift_id, "rulings": {}}
        try:
            document = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise RulingError("LEDGER_UNREADABLE") from error
        if not isinstance(document, dict) or not isinstance(document.get("rulings"), dict):
            raise RulingError("LEDGER_CORRUPT")
        if document.get("shift_id") != self.shift_id:
            # 班组输入指纹变化意味着这是新一批重算，旧台账不得覆盖新结论。
            return {"shift_id": self.shift_id, "rulings": {}}
        return document

    def _store(self, document: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".rulings-", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(document, handle, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
                handle.write("\n")
            os.replace(tmp_name, self.path)
        except OSError as error:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise RulingError("LEDGER_WRITE_FAILED") from error

    def commit(self, rulings: tuple[HeatRuling, ...], delivered_heats: frozenset[str]) -> tuple[HeatRuling, ...]:
        """合并本次核定结果。

        - 已交割炉次只回显“保持原记录”，不写台账、不释放台架；
        - 台账已有结论的炉次直接沿用，重跑不重复改判、不重复释放；
        - 新结论整体写入，任一写入失败则不改变既有台账。
        """
        with _LEDGER_LOCK, self._lock:
            document = self._load()
            stored = document["rulings"]
            merged: list[HeatRuling] = []
            changed = False
            for ruling in rulings:
                if ruling.heat in delivered_heats:
                    merged.append(
                        HeatRuling(
                            heat=ruling.heat,
                            original_grade=ruling.original_grade,
                            decided_grade=ruling.original_grade,
                            ruling=RULING_DELIVERED,
                            reason="已交割炉次保持原记录",
                            blocked_elements=(),
                            candidate_elements=(),
                            released_units=0,
                        )
                    )
                    continue
                existing = stored.get(ruling.heat)
                if existing is not None:
                    merged.append(HeatRuling.parse(existing))
                    continue
                stored[ruling.heat] = ruling.to_record()
                merged.append(ruling)
                changed = True
            if changed:
                self._store(document)
            return tuple(merged)

    def load_all(self) -> tuple[HeatRuling, ...]:
        with _LEDGER_LOCK, self._lock:
            if not self.path.exists():
                return ()
            document = self._load()
            return tuple(HeatRuling.parse(row) for _, row in sorted(document["rulings"].items()))
