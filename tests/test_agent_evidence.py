from gatekeeper.agent.evidence import verify_diagnosis

LOG = "line one\nE   AssertionError:   expected 2 but got 3\nFAILED tests/test_math.py::test_add\n"


def failure(**overrides):
    return {"check": "tests", "job_id": 1, "category": "code", "summary": "s", "quotes": [], **overrides}


def test_quotes_present_in_log_are_kept_with_whitespace_normalized():
    result, verified = verify_diagnosis([failure(quotes=["AssertionError: expected 2 but got 3"])], {1: LOG})
    assert verified is True
    assert result[0]["quotes"] == ["AssertionError: expected 2 but got 3"]


def test_invented_quote_is_removed_and_diagnosis_unverified():
    result, verified = verify_diagnosis(
        [failure(quotes=["AssertionError: expected 2 but got 3", "Database connection refused"])], {1: LOG},
    )
    assert verified is False
    assert result[0]["quotes"] == ["AssertionError: expected 2 but got 3"]
    assert result[0]["removed_quotes"] == ["Database connection refused"]


def test_category_without_quotes_is_unverified_but_unknown_is_allowed():
    assert verify_diagnosis([failure()], {1: LOG})[1] is False
    assert verify_diagnosis([failure(category="unknown")], {1: LOG})[1] is True


def test_quote_from_another_jobs_log_does_not_count():
    _, verified = verify_diagnosis([failure(job_id=2, quotes=["FAILED tests/test_math.py"])], {1: LOG, 2: "ok"})
    assert verified is False


def test_too_short_quote_is_not_evidence():
    _, verified = verify_diagnosis([failure(quotes=["E"])], {1: LOG})
    assert verified is False
