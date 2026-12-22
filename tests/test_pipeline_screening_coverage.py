"""A screening result must disclose incomplete input and malformed scores."""

import pytest

from tools.pipeline.core.ninfer_client import NInferProbeResult
from tools.pipeline.review.systemone_gate import GateDecision, SystemOneDefectGate


class ScreenClient:
    def __init__(self, answers=None):
        self.calls = []
        self.answers = answers

    def probe(self):
        return NInferProbeResult(ok=True, base_url="unused", supports_systemone=True)

    def system_one(self, state, questions, **kwargs):
        self.calls.append(state)
        return {"answers": self.answers or clean_answers()}


def clean_answers():
    return {
        **{
            key: {"noul": 0.01}
            for key in (
                "violates_verbatim",
                "violates_local_first",
                "security_or_windows_bug",
                "silent_swallow_or_gamed_test",
                "concurrency_or_state_hazard",
            )
        },
        "quality_score": {"score": 4.0},
    }


def test_oversize_diff_is_reported_unscreened_not_silently_cut():
    client = ScreenClient()
    diff = "+safe = 1\n" * 1100 + "+os.system(user_input)\n"
    result = SystemOneDefectGate(ninfer=client).inspect_diff("candidate", diff, [])
    assert result.decision == GateDecision.FLAG_FOR_REVIEW
    assert result.skipped_reason
    assert not client.calls


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -1, 2, None])
def test_invalid_defect_score_requires_review(value):
    answers = clean_answers()
    answers["security_or_windows_bug"]["noul"] = value
    result = SystemOneDefectGate(ninfer=ScreenClient(answers)).inspect_diff(
        "candidate", "+x = 1", []
    )
    assert result.decision == GateDecision.FLAG_FOR_REVIEW
    assert result.flags


def test_missing_defect_answer_requires_review():
    answers = clean_answers()
    del answers["concurrency_or_state_hazard"]
    result = SystemOneDefectGate(ninfer=ScreenClient(answers)).inspect_diff(
        "candidate", "+x = 1", []
    )
    assert result.decision == GateDecision.FLAG_FOR_REVIEW


def test_complete_clean_screen_preserves_no_defect_result():
    client = ScreenClient()
    result = SystemOneDefectGate(ninfer=client).inspect_diff("candidate", "+x = 1", [])
    assert result.decision == GateDecision.NO_DEFECT_FLAGGED
    assert len(client.calls) == 1
