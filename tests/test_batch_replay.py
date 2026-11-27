from foundrychem.pipeline import run


def _dosing_states(report):
    # M5 原始处置词保留在“称料纠偏”环节；顶层 rows 是牌号核定后的有效处置。
    dosing_stage = next(stage for stage in report["stages"] if stage["title"] == "称料纠偏")
    return {row["reason"] for row in dosing_stage["records"]}


def _dosing_reserved(report):
    dosing_stage = next(stage for stage in report["stages"] if stage["title"] == "称料纠偏")
    return sum(row["approved_units"] for row in dosing_stage["records"])


def test_shift_replays_lab_coverage_and_release_actions():
    report=run(35)
    assert len(report["rows"]) >= 24
    assert {"料批凭证待查","关联成分化验不完整","历史工况外复验","成分上界超差"} <= _dosing_states(report)
    assert len(report["stages"])==7
    assert {"维持原牌号","改判低牌号","回炉挂起","已交割保持原记录"} >= {
        row["核定结论"] for row in report["stages"][5]["records"]
    }
    assert report["ruling_totals"]["核定炉次"] == 13


def test_allowance_materially_changes_reservations_without_changing_evidence():
    small,large=run(1),run(60)
    assert small["stages"][3]==large["stages"][3]
    # 额度差异体现在称料纠偏环节的预留；牌号核定结论不随额度变化。
    assert _dosing_reserved(small) < _dosing_reserved(large)
    assert small["ruling_totals"] == large["ruling_totals"]
    assert small["audit_id"]!=large["audit_id"]
