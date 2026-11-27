"""牌号核定（grade_rulings）业务规则测试。

覆盖现场约束：
- 改判低牌号要求低牌号所有应验元素落在区间内，不能只看原牌号超差项；
- 低牌号样本/工况支持不足时禁止借原牌号估算，直接回炉挂起；
- 改判后原牌号预留归零；切换失败完整保留原牌号结论，不许半改；
- 已交割炉次保持原记录；
- 重跑同一班组不重复改判、不重复释放台架。
"""

import json

from foundrychem.grade_rulings.analysis import ElementAssessment, RulingLedger, adjudicate_heat, original_grade_blocked
from foundrychem.grade_rulings.contracts import (
    RULING_DELIVERED,
    RULING_DOWNGRADE,
    RULING_HOLD,
    RULING_MAINTAIN,
    HeatRuling,
)
from foundrychem.pipeline import run


def _row(heat="H-1", element="Mn", *, grade="高-G", units=0, reason="合格区间"):
    return dict(heat=heat, element=element, grade=grade, approved_units=units, reason=reason)


GRADE_PASS = "合格区间"


def _verdict(element, state=GRADE_PASS):
    return ElementAssessment(element, 0.7, 0.6, 0.8, 0.59, 0.87, 13, 1.2, state)


def test_approved_recheck_still_counts_as_original_grade_failure():
    # 已批准复验只是拿到纠偏机会，原牌号化学仍超差，必须进入改判/回炉核定。
    blocked, reasons = original_grade_blocked([
        _row(element="Mn", units=4, reason="已批准复验"),
        _row(element="Si", reason="合格区间"),
    ])
    assert blocked == ("Mn",)
    assert "已批准复验" in reasons
    blocked_quota, _ = original_grade_blocked([
        _row(element="Mn", reason="纠偏称量额度不足"),
        _row(element="Si", reason="合格区间"),
    ])
    assert blocked_quota == ()


def _adjudicate(plan_rows, *, candidate="低-G", assessments=None, material_blocked=False):
    """轻量构造 adjudicate_heat 的依赖，专注验证裁决分支。"""
    required = ("Mn", "Si")

    def fake_check_band(spec, errors, support_distance):  # 不会被调用时也安全
        raise AssertionError("assessments 已给出时不应重新评估")

    def fake_make_limit(document):
        return document

    def fake_residual(fit, features):
        return 0.01, 1.0

    def fake_features(reclaim, mass, temp):
        return reclaim, mass, temp

    material = None if material_blocked else dict(reclaim_ratio=0.3, mass_kg=400.0, melt_temp=1380, blocked=False)
    measurements = {("H-1", element): dict(pre_pct=0.7, spread=0.02) for element in required}

    # 通过注入 estimates 键控制；assessments 直接给定时用自定义 assess 路径替代。
    estimates = {("低-G", element): (object(), object()) for element in required}
    grade_bounds = {"高-G": {element: [0.7, 1.0] for element in required},
                    "低-G": {element: [0.59, 0.87] for element in required}}
    if assessments is not None:
        import foundrychem.grade_rulings.analysis as analysis

        original = analysis.assess_candidate_grade
        analysis.assess_candidate_grade = lambda **kwargs: tuple(assessments)
        try:
            return adjudicate_heat(
                heat="H-1", original_grade="高-G", candidate_grade=candidate,
                required_elements=required, material=material, measurements=measurements,
                estimates=estimates, grade_bounds=grade_bounds, assay_spread=0.036,
                required_support=4, distance_limit=7.5, plan_rows=plan_rows,
                delivered=frozenset(), check_band=fake_check_band, make_limit=fake_make_limit,
                residual=fake_residual, features=fake_features,
            )
        finally:
            analysis.assess_candidate_grade = original
    return adjudicate_heat(
        heat="H-1", original_grade="高-G", candidate_grade=candidate,
        required_elements=required, material=material, measurements=measurements,
        estimates=estimates, grade_bounds=grade_bounds, assay_spread=0.036,
        required_support=4, distance_limit=7.5, plan_rows=plan_rows,
        delivered=frozenset(), check_band=fake_check_band, make_limit=fake_make_limit,
        residual=fake_residual, features=fake_features,
    )


def test_downgrade_requires_every_required_element_inside_low_grade_band():
    # 原牌号仅 Mn 超差，但低牌号 Si 也越界：不允许只看超差项，必须整炉回炉挂起。
    plan = [_row(element="Mn", units=6, reason="成分下界偏低"), _row(element="Si", reason="合格区间")]
    assessments = (_verdict("Mn"), _verdict("Si", state="成分上界超差"))
    ruling = _adjudicate(plan, assessments=assessments)
    assert ruling.ruling == RULING_HOLD
    assert ruling.decided_grade == "高-G"  # 切换失败保留原牌号
    assert ruling.released_units == 0  # 原牌号预留不释放，不许半改
    assert "Si" in ruling.reason


def test_insufficient_low_grade_support_never_borrows_original_estimate():
    plan = [_row(element="Mn", units=6, reason="成分下界偏低"), _row(element="Si", units=3, reason="成分下界偏低")]
    assessments = (
        _verdict("Mn", state="合格区间"),
        _verdict("Si", state="历史工况外复验"),
    )
    ruling = _adjudicate(plan, assessments=assessments)
    assert ruling.ruling == RULING_HOLD
    assert ruling.decided_grade == "高-G"
    assert "支持不足" in ruling.reason and "禁止借原牌号估算" in ruling.reason
    assert ruling.released_units == 0


def test_atomic_downgrade_zeroes_original_reservation_and_carries_full_evidence():
    plan = [_row(element="Mn", units=4, reason="成分下界偏低"), _row(element="Si", units=3, reason="成分下界偏低")]
    assessments = (_verdict("Mn"), _verdict("Si"))
    ruling = _adjudicate(plan, assessments=assessments)
    assert ruling.ruling == RULING_DOWNGRADE
    assert ruling.decided_grade == "低-G"
    assert ruling.released_units == 7  # 原牌号台架预留随改判一次性归零释放
    assert {item.element for item in ruling.candidate_elements} == {"Mn", "Si"}
    assert all(item.state == "合格区间" for item in ruling.candidate_elements)
    # 台账往返后证据不丢失、结论不变。
    assert HeatRuling.parse(ruling.to_record()) == ruling


def test_no_candidate_grade_means_hold_with_original_conclusion():
    plan = [_row(element="Mn", units=6, reason="成分上界超差"), _row(element="Si", reason="合格区间")]
    ruling = _adjudicate(plan, candidate=None, assessments=())
    assert ruling.ruling == RULING_HOLD
    assert ruling.decided_grade == "高-G"
    assert ruling.released_units == 0
    assert ruling.candidate_elements == ()


def test_blocked_material_cannot_be_downgraded():
    plan = [_row(element="Mn", reason="料批凭证待查"), _row(element="Si", reason="料批凭证待查")]
    ruling = _adjudicate(plan, assessments=(_verdict("Mn"), _verdict("Si")), material_blocked=True)
    assert ruling.ruling == RULING_HOLD
    assert ruling.released_units == 0


# ---------- 台账与端到端管线 ----------

def test_ledger_is_idempotent_and_never_double_releases(tmp_path):
    ledger_file = tmp_path / "rulings.json"
    ledger = RulingLedger(ledger_file, shift_id="shift-1")
    downgraded = HeatRuling("H-1", "高-G", "低-G", RULING_DOWNGRADE, "依据", ("Mn",), (), 7)
    held = HeatRuling("H-2", "高-G", "高-G", RULING_HOLD, "依据", ("Si",), (), 0)
    first = ledger.commit((downgraded, held), frozenset())
    second = ledger.commit((downgraded, held), frozenset())
    assert first == second
    document = json.loads(ledger_file.read_text(encoding="utf-8"))
    assert len(document["rulings"]) == 2
    assert document["rulings"]["H-1"]["released_units"] == 7
    # 即使本次重算给出不同结论，台账既有改判也不得被推翻或重复释放。
    flipped = HeatRuling("H-1", "高-G", "高-G", RULING_MAINTAIN, "新依据", (), (), 0)
    merged = ledger.commit((flipped, held), frozenset())
    h1 = next(item for item in merged if item.heat == "H-1")
    assert h1.ruling == RULING_DOWNGRADE and h1.released_units == 7


def test_delivered_heats_keep_original_record_and_are_not_ledgared(tmp_path):
    ledger_file = tmp_path / "rulings.json"
    ledger = RulingLedger(ledger_file, shift_id="shift-1")
    delivered_heat = HeatRuling("H-9", "高-G", "高-G", RULING_MAINTAIN, "原结论", (), (), 0)
    merged = ledger.commit((delivered_heat,), frozenset({"H-9"}))
    assert merged[0].ruling == RULING_DELIVERED
    assert merged[0].decided_grade == "高-G" and merged[0].released_units == 0
    # 已交割炉次不进改判台账：纯交割批次连台账文件都不会创建。
    assert not ledger_file.exists()
    assert ledger.load_all() == ()


def test_shift_fingerprint_change_resets_ledger(tmp_path):
    ledger_file = tmp_path / "rulings.json"
    RulingLedger(ledger_file, shift_id="shift-1").commit(
        (HeatRuling("H-1", "高-G", "低-G", RULING_DOWNGRADE, "x", ("Mn",), (), 7),), frozenset()
    )
    fresh = RulingLedger(ledger_file, shift_id="shift-2")
    assert fresh.load_all() == ()  # 新班组重算不继承旧班组的改判


def test_pipeline_downgrades_hj05_and_holds_half_change_back():
    report = run(45)
    rulings = {row["炉次"]: row for row in report["stages"][5]["records"]}
    hj05 = rulings["HJ-05"]
    assert hj05["核定结论"] == RULING_DOWNGRADE
    assert hj05["核定牌号"] == "座体-NG"
    assert hj05["释放台架单位"] == 7
    # 改判必须同时持有低牌号两个元素的独立证据，且全部为合格区间。
    evidence = hj05["低牌号证据"]
    assert {item["元素"] for item in evidence} == {"Mn", "Si"}
    assert all(item["低牌号判定"] == "合格区间" and item["支持样本"] >= 4 for item in evidence)
    # 顶层行整体切换牌号、预留归零，不存在只改一个元素的半改状态。
    hj05_rows = [row for row in report["rows"] if row["heat"] == "HJ-05"]
    assert len(hj05_rows) == 2
    assert all(row["grade"] == "座体-NG" and row["approved_units"] == 0 and row["reason"] == RULING_DOWNGRADE
               for row in hj05_rows)
    # HJ-11 工况外、HJ-09 化验不完整：低牌号证据不足，回炉挂起且不释放预留。
    assert rulings["HJ-11"]["核定结论"] == RULING_HOLD
    assert "支持不足" in rulings["HJ-11"]["核定依据"]
    assert rulings["HJ-09"]["核定结论"] == RULING_HOLD


def test_pipeline_rerun_same_batch_is_byte_stable_and_does_not_re_release():
    first = run(45)
    second = run(45)
    assert first == second  # 含 run_id 的整份快照逐字段一致
    third = run(1)  # 同班组换额度：台账结论沿用，不重复改判
    assert third["ruling_totals"] == first["ruling_totals"]
    assert third["ruling_totals"]["累计释放台架单位"] == 7
    assert all(row["reason"] != "已批准复验" for row in third["rows"] if row["heat"] == "HJ-05")


def test_delivered_heats_remain_untouched_in_pipeline():
    report = run(45)
    rulings = {row["炉次"]: row for row in report["stages"][5]["records"]}
    for heat in ("HJ-04", "HJ-07"):
        assert rulings[heat]["核定结论"] == RULING_DELIVERED
        assert rulings[heat]["核定牌号"] == rulings[heat]["原牌号"]
        assert rulings[heat]["释放台架单位"] == 0
    # 已交割炉次的纠偏行保留原记录，不被改判词覆盖。
    delivered_rows = [row for row in report["rows"] if row["heat"] in ("HJ-04", "HJ-07")]
    assert all(row["reason"] == "合格区间" for row in delivered_rows)
