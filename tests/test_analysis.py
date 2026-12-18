import httpx
import pytest

from gatekeeper.analysis import LocalExplainer, explain_locally, recommend
from gatekeeper.github_client import Observation, Snapshot

SHA = "a" * 40
REQUIRED = ({"name": "tests", "kind": "check_run", "source_id": 7},)


def snapshot(status, conclusion):
    return Snapshot(
        repository="example/training",
        commit_sha=SHA,
        environment="training",
        required_checks=REQUIRED,
        observations=(
            Observation(
                name="tests", kind="check_run", source_id=7, status=status,
                conclusion=conclusion, run_id=201, attempt=1, suite_id=101, check_id=401,
            ),
        ),
        observed_at="2026-01-01T10:00:00Z",
    )


@pytest.mark.parametrize(
    ("status", "conclusion", "action"),
    [
        ("completed", "success", "deploy"),
        ("completed", "failure", "delay"),
        ("in_progress", None, "delay"),
        ("unknown", None, "delay"),
    ],
)
def test_recommendation_contains_facts_and_uncertainty(status, conclusion, action):
    result = recommend(snapshot(status, conclusion))
    assert result.action == action
    assert result.expected_result
    assert result.risks
    assert result.rollback
    assert result.alternative
    assert result.uncertainty
    assert result.facts
    assert result.mode == "deterministic"
    assert str(conclusion) in " ".join(result.facts)


def test_missing_required_observation_cannot_be_success():
    incomplete = Snapshot("example/training", SHA, "training", REQUIRED, (), "2026-01-01T10:00:00Z")
    assert recommend(incomplete).action == "delay"


def test_local_model_only_receives_selected_facts_and_cannot_change_decision():
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(200, json={"response": "The release is ready."})

    model = LocalExplainer("training-model", http=httpx.Client(transport=httpx.MockTransport(handle)))
    result = explain_locally(recommend(snapshot("completed", "failure")), model)
    assert result.action == "delay"
    assert result.mode == "local_llm"
    assert result.llm_status == "available"
    assert seen[0].url.host == "127.0.0.1"
    assert b"Authorization" not in seen[0].content
    assert b"tools" not in seen[0].content


def test_unavailable_model_is_explicit_and_never_reported_as_model_output():
    def handle(request):
        raise httpx.ConnectError("unavailable", request=request)

    model = LocalExplainer("training-model", http=httpx.Client(transport=httpx.MockTransport(handle)))
    result = explain_locally(recommend(snapshot("completed", "success")), model)
    assert result.action == "deploy"
    assert result.mode == "deterministic"
    assert result.llm_status == "unavailable"
    assert result.llm_explanation is None


def _snapshot_with(status, conclusion):
    from gatekeeper.github_client import Observation, Snapshot
    required = ({"name": "tests", "kind": "check_run", "source_id": 1},)
    return Snapshot("example/training", "a" * 40, "training", required,
                    (Observation("tests", "check_run", 1, status, conclusion),), "2026-01-01T10:00:00Z")


@pytest.mark.parametrize("status,conclusion,action,confidence", [
    ("completed", "success", "deploy", "medium"),
    ("completed", "failure", "delay", "high"),
    ("in_progress", None, "delay", "low"),
    ("unknown", None, "delay", "low"),
])
def test_recommendation_always_states_confidence_and_rejected_alternatives(status, conclusion, action, confidence):
    from gatekeeper.analysis import recommend
    result = recommend(_snapshot_with(status, conclusion))
    assert result.action == action
    assert result.confidence == confidence and result.confidence_reason
    assert len(result.alternatives_considered) >= 2
    assert all(item["option"] and item["rejected_because"] for item in result.alternatives_considered)
    assert result.alternative.startswith("Ничего не делать")
