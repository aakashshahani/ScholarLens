"""What becomes of a model's reply before it is shown as a hypothesis."""

from types import SimpleNamespace

import pytest

from agents import hypothesis_agent as agent

LABELS = {"CONFLICT_1": "rel-1", "CONFLICT_2": "rel-2"}


@pytest.mark.parametrize("cites, kept", [
    (["CONFLICT_1", "CONFLICT_2"], ["rel-1", "rel-2"]),
    (["[CONFLICT_2]", 1], ["rel-2", "rel-1"]),            # brackets, or just the number
    ("CONFLICT_1", ["rel-1"]),                            # one label instead of a list
    (["CONFLICT_1", "1", "[CONFLICT_1]"], ["rel-1"]),     # the same one three times
    (["CONFLICT_9", "rel-1", None, {"a": 1}], []),        # invented, or not a label at all
    (None, []),
])
def test_only_conflicts_the_model_was_shown_can_be_cited(cites, kept):
    assert agent._cited_conflicts({"source_conflict_ids": cites}, LABELS) == kept


@pytest.mark.parametrize("reply, statements", [
    ([{"statement": "A"}, {"statement": "  "}, {"rationale": "no statement"}, "text", None], ["A"]),
    ({"hypotheses": [{"statement": "A"}, {"statement": "B"}]}, ["A", "B"]),
    ({"note": "nothing here"}, []),
    ("not a list", []),
    (None, []),
])
def test_one_malformed_item_does_not_lose_the_rest(reply, statements):
    assert [i["statement"] for i in agent._usable_items(reply)] == statements


def test_a_named_paper_gets_an_id_only_if_it_is_in_the_library():
    papers = {"Deep Sleep": "p1", "deep sleep": "p1"}
    found = agent._supporting_papers({"supporting_papers": [
        {"title": " DEEP SLEEP ", "relevant_finding": "x"}, {"title": "Made up"}, "not an object"]}, papers)
    assert [(p["paper_id"], p["relevant_finding"]) for p in found] == [("p1", "x"), ("", "")]


@pytest.mark.parametrize("distances, expected", [
    ([], (0.0, "unknown")),
    ([0.5, 0.31], (0.31, "high")),
    ([0.30], (0.30, "medium")),
    ([0.12], (0.12, "medium")),
    ([0.9, 0.11999], (0.12, "medium")),  # the tier follows the score that is shown
    ([0.05], (0.05, "low")),
])
def test_novelty_is_the_nearest_chunk(distances, expected):
    assert agent._novelty_from([SimpleNamespace(score=d) for d in distances]) == expected


def test_the_prompt_says_what_the_hypotheses_are_grounded_in():
    conflicts = agent._build_prompt("detected_conflicts", "CONTEXT", "Does sleep help?", 3)
    assert "DETECTED CONFLICTS:\n\nCONTEXT" in conflicts and "Does sleep help?" in conflicts
    assert "Generate exactly 3 hypotheses" in conflicts
    gaps = agent._build_prompt("single_paper_gaps", "CONTEXT", None, 5)
    assert "RESEARCH GAPS FROM LIBRARY:\n\nCONTEXT" in gaps and "DETECTED CONFLICTS" not in gaps
