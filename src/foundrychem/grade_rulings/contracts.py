"""炉次可交割牌号核定的领域契约。

核定结论只有三类：
- 维持原牌号（含已交割炉次，保持原记录）
- 改判低牌号（低牌号全部应验元素均落在区间内，且证据充分）
- 回炉挂起（原牌号不可交割，又不具备改判条件）

核定台账以落盘 JSON 持久化，保证重跑同一班组时不重复改判、不重复释放台架。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from math import isfinite
from unicodedata import normalize


class RulingError(ValueError):
    """牌号核定输入不合法。"""


def _label(document: Mapping, key: str, *, max_chars: int, normalize_text: bool = False) -> str:
    raw = document.get(key)
    if not isinstance(raw, str):
        raise RulingError(f"{key}:TEXT_REQUIRED")
    value = normalize("NFKC", raw).strip() if normalize_text else raw.strip()
    if not value or len(value) > max_chars or not all(ch.isprintable() for ch in value):
        raise RulingError(f"{key}:TEXT_INVALID")
    return value


def _number(document: Mapping, key: str, *, whole: bool = False) -> float:
    raw = document.get(key)
    if isinstance(raw, bool) or raw is None:
        raise RulingError(f"{key}:NUMBER_REQUIRED")
    try:
        number = float(raw)
    except (ValueError, TypeError, OverflowError) as error:
        raise RulingError(f"{key}:NUMBER_INVALID") from error
    if not isfinite(number):
        raise RulingError(f"{key}:NUMBER_NONFINITE")
    if whole:
        if not number.is_integer():
            raise RulingError(f"{key}:INTEGER_REQUIRED")
        return int(number)
    return number


# 原牌号化学/证据层面通过的 M5 处置词；额度类处置同样不阻断原牌号。
# 已批准复验意味着原牌号化学仍超差、只是获得纠偏机会，必须参与改判/回炉核定。
PASS_THROUGH_REASONS = frozenset({
    "合格区间",
    "无需纠偏",
    "纠偏称量额度不足",
})

# 改判低牌号时，低牌号侧允许出现的唯一通过态。
GRADE_PASS_STATE = "合格区间"

RULING_MAINTAIN = "维持原牌号"
RULING_DOWNGRADE = "改判低牌号"
RULING_HOLD = "回炉挂起"
RULING_DELIVERED = "已交割保持原记录"


@dataclass(frozen=True, slots=True)
class ElementVerdict:
    """单个元素在候选低牌号下的核定证据。"""

    element: str
    predicted_pct: float
    band_low: float
    band_high: float
    limit_low: float
    limit_high: float
    support: int
    distance: float
    state: str

    @classmethod
    def parse(cls, document: Mapping) -> "ElementVerdict":
        element = _label(document, "element", max_chars=18)
        state = _label(document, "state", max_chars=24)
        return cls(
            element=element,
            predicted_pct=_number(document, "predicted_pct"),
            band_low=_number(document, "band_low"),
            band_high=_number(document, "band_high"),
            limit_low=_number(document, "limit_low"),
            limit_high=_number(document, "limit_high"),
            support=int(_number(document, "support", whole=True)),
            distance=_number(document, "distance"),
            state=state,
        )

    def evidence(self) -> dict:
        return {
            "元素": self.element,
            "估计终检（%）": round(self.predicted_pct, 5),
            "置信下界": round(self.band_low, 5),
            "置信上界": round(self.band_high, 5),
            "低牌号下界": self.limit_low,
            "低牌号上界": self.limit_high,
            "支持样本": self.support,
            "工况距离": round(self.distance, 3),
            "低牌号判定": self.state,
        }


@dataclass(frozen=True, slots=True)
class HeatRuling:
    """单炉核定结论，是台账中可持久化的最小单元。"""

    heat: str
    original_grade: str
    decided_grade: str
    ruling: str
    reason: str
    blocked_elements: tuple[str, ...]
    candidate_elements: tuple[ElementVerdict, ...]
    released_units: int

    @classmethod
    def parse(cls, document: Mapping) -> "HeatRuling":
        try:
            heat = _label(document, "heat", max_chars=34)
            original_grade = _label(document, "original_grade", max_chars=32)
            decided_grade = _label(document, "decided_grade", max_chars=32)
            ruling = _label(document, "ruling", max_chars=24)
            reason = _label(document, "reason", max_chars=80)
            released = int(_number(document, "released_units", whole=True))
            blocked_raw = document.get("blocked_elements", ())
            candidate_raw = document.get("candidate_elements", ())
            if not isinstance(blocked_raw, list) or not isinstance(candidate_raw, list):
                raise RulingError("document:LIST_REQUIRED")
            blocked = tuple(_label({"v": value}, "v", max_chars=18) for value in blocked_raw)
            candidates = tuple(ElementVerdict.parse(value) for value in candidate_raw)
        except RulingError:
            raise
        if released < 0:
            raise RulingError("released_units:NUMBER_RANGE")
        if ruling not in (RULING_MAINTAIN, RULING_DOWNGRADE, RULING_HOLD, RULING_DELIVERED):
            raise RulingError("ruling:UNKNOWN_RULING")
        return cls(heat, original_grade, decided_grade, ruling, reason, blocked, candidates, released)

    def to_record(self) -> dict:
        """序列化为可 JSON 持久化的纯数据结构。"""
        return {
            "heat": self.heat,
            "original_grade": self.original_grade,
            "decided_grade": self.decided_grade,
            "ruling": self.ruling,
            "reason": self.reason,
            "blocked_elements": list(self.blocked_elements),
            "candidate_elements": [
                {
                    "element": item.element,
                    "predicted_pct": item.predicted_pct,
                    "band_low": item.band_low,
                    "band_high": item.band_high,
                    "limit_low": item.limit_low,
                    "limit_high": item.limit_high,
                    "support": item.support,
                    "distance": item.distance,
                    "state": item.state,
                }
                for item in self.candidate_elements
            ],
            "released_units": self.released_units,
        }

    def evidence(self) -> dict:
        return {
            "炉次": self.heat,
            "原牌号": self.original_grade,
            "核定牌号": self.decided_grade,
            "核定结论": self.ruling,
            "核定依据": self.reason,
            "原牌号未过元素": list(self.blocked_elements),
            "释放台架单位": self.released_units,
            "低牌号证据": [item.evidence() for item in self.candidate_elements],
        }
