import copy

from pm_advisor.evals.scoring import GATES, normalize, score_fields

FIELDS = ["contract_value", "executed", "retainage_pct", "notice_days"]


def contracts(manifest):
    return [c for p in manifest["projects"] for c in p["contracts"]]


def test_ground_truth_scores_100_percent(manifest):
    truth = contracts(manifest)
    scores = score_fields(truth, copy.deepcopy(truth), "contract_number", FIELDS)
    assert all(s.accuracy == 1.0 and s.total == 19 for s in scores.values())


def test_planted_error_and_missing_record_are_caught(manifest):
    truth = contracts(manifest)
    predicted = copy.deepcopy(truth)
    predicted[0]["contract_value"] += 0.01          # one cent off
    del predicted[1]                                  # a whole contract missed
    scores = score_fields(truth, predicted, "contract_number", FIELDS)
    assert scores["contract_value"].correct == 17
    assert scores["contract_value"].accuracy < GATES["field_accuracy_amounts_ids"]
    keys = {e[0] for e in scores["contract_value"].errors}
    assert keys == {truth[0]["contract_number"], truth[1]["contract_number"]}


def test_normalize_amounts_and_dates():
    import datetime as dt
    assert normalize(1245000) == normalize(1245000.0)
    assert normalize(-47250.0) == normalize(-47250)
    assert normalize(dt.date(2025, 4, 18)) == "2025-04-18"
