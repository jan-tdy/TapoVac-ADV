"""Regression tests for #173 (a mid-run dock must not end the planner's run) and #181 (mop drying does)."""
from custom_components.tapo_rv30.planlogic import RUN_END_GRACE, RUN_MAX_AGE, run_verdict


def _run(ago=600):
    return {"started": 1000.0 - ago}


NOW = 1000.0


def test_mid_run_docks_keep_the_run_open():
    for code in (5, 9, 15, 4, 1):  # charging, emptying, washing, returning, cleaning
        run = _run()
        assert run_verdict(run, code, NOW) is None, code
        assert run_verdict(run, code, NOW + 3600) is None, code


def test_at_rest_status_must_hold_before_the_run_finishes():
    run = _run()
    assert run_verdict(run, 6, NOW) is None
    assert run_verdict(run, 6, NOW + RUN_END_GRACE - 1) is None
    assert run_verdict(run, 6, NOW + RUN_END_GRACE) == "finished"


def test_resuming_resets_the_rest_timer():
    run = _run()
    assert run_verdict(run, 6, NOW) is None
    assert run_verdict(run, 1, NOW + 60) is None
    assert "rest_since" not in run
    assert run_verdict(run, 6, NOW + RUN_END_GRACE + 60) is None


def test_just_started_run_is_not_finished():
    run = _run(ago=30)
    assert run_verdict(run, 0, NOW + 1000 - 1000) is None
    assert run_verdict(run, 0, NOW + RUN_END_GRACE) is None  # started 30s before NOW, rest only now


def test_stale_run_is_dropped():
    assert run_verdict(_run(ago=RUN_MAX_AGE + 1), 5, NOW) == "stale"


def test_error_run_ends_once_docked_even_while_charging():
    """Issue #177: after an error (empty water tank) the robot sits charging and never resumes."""
    run = _run()
    assert run_verdict(run, 16, NOW, error=True) is None          # drying mop, error just raised
    assert run_verdict(run, 5, NOW + 60) is None                  # error cleared, charging
    assert run_verdict(run, 5, NOW + RUN_END_GRACE + 60) == "finished"


def test_charging_without_an_error_still_keeps_the_run_open():
    run = _run()
    assert run_verdict(run, 5, NOW) is None
    assert run_verdict(run, 5, NOW + 3600) is None


def test_mop_drying_ends_the_run_once_it_holds():
    """Issue #181: drying only starts after cleaning is done; do not wait hours for it to finish."""
    run = _run()
    assert run_verdict(run, 16, NOW) is None
    assert run_verdict(run, 16, NOW + RUN_END_GRACE - 1) is None
    assert run_verdict(run, 16, NOW + RUN_END_GRACE) == "finished"


def test_drying_then_charged_does_not_restart_the_rest_timer():
    run = _run()
    assert run_verdict(run, 16, NOW) is None
    assert run_verdict(run, 6, NOW + 60) is None
    assert run_verdict(run, 16, NOW + RUN_END_GRACE) == "finished"  # timer ran from the first at-rest status


def test_mop_wash_then_drying_mid_run_is_not_the_end():
    """Wash, back to cleaning, and only the final drying (held 3 min) closes the run."""
    run = _run()
    assert run_verdict(run, 15, NOW) is None
    assert run_verdict(run, 15, NOW + 3600) is None
    assert run_verdict(run, 1, NOW + 3700) is None
    assert run_verdict(run, 5, NOW + 4000) is None   # recharge mid-run
    assert run_verdict(run, 1, NOW + 5000) is None
    assert run_verdict(run, 16, NOW + 6000) is None
    assert run_verdict(run, 16, NOW + 6000 + RUN_END_GRACE) == "finished"


def test_brief_drying_blip_does_not_end_the_run():
    run = _run()
    assert run_verdict(run, 16, NOW) is None
    assert run_verdict(run, 1, NOW + 30) is None     # robot went back to work
    assert "rest_since" not in run
    assert run_verdict(run, 16, NOW + RUN_END_GRACE + 60) is None
