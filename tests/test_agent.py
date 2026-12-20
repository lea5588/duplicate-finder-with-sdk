"""Tests for the agent's tools (Run). No API calls: the agent's judgement is simulated,
and the Recycle Bin and the action log are replaced with fakes."""

import os

import pytest

import actions
import agent
import config
from make_fixtures import create_fixtures


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = create_fixtures(str(tmp_path / "data"))
    trashed = []
    monkeypatch.setattr(actions, "move_to_recycle_bin", lambda path: trashed.append(path) and None)
    monkeypatch.setattr(config, "ACTIONS_LOG_PATH", str(tmp_path / "logs" / "actions_log.csv"))
    monkeypatch.setattr(config, "RUNS_DIR", str(tmp_path / "runs"))
    return root, trashed


def make_run(root, decision, include_cross_project=False):
    """A run whose "user" always gives the same decision (a function of the payload)."""
    ask = {"duplicate": decision, "zip": lambda p: {"action": "skip"}, "empty_folders": lambda p: {"delete": []}}
    return agent.Run.new([root], ask, include_cross_project)


def judgement(group, keep, verdict="identical"):
    return {"group_id": group["id"], "verdict": verdict, "confidence": 0.9, "reason": "לשמור, למחוק", "keep": keep}


def test_next_item_describes_group_without_file_contents(env):
    root, _ = env
    run = make_run(root, lambda p: {"action": "skip"})
    text = run.next_item()
    assert text.startswith("group_id: ") and "Folders:" in text and "unique files" in text
    assert run.state["current"]["type"] == "duplicate"


def test_follow_recommendation_deletes_only_the_unkept_member(env):
    root, trashed = env
    run = make_run(root, lambda p: {"action": "delete", "paths": [
        m["path"] for m in p["item"]["members"] if m["id"] not in p["recommendation"]["keep"]]})
    run.next_item()
    group = run.state["current"]
    text, is_error = run.review_group(judgement(group, ["A"]))
    assert not is_error
    assert trashed == [m["path"] for m in group["members"] if m["id"] != "A"] or len(trashed) == len(group["members"]) - 1
    assert group["members"][0]["path"] not in trashed
    assert run.state["log"][-1]["recommendation_outcome"] == actions.OUTCOME_FOLLOWED


def test_invalid_judgement_returns_error_then_shows_group_without_recommendation(env):
    root, _ = env
    seen = []
    run = make_run(root, lambda p: seen.append(p["recommendation"]) or {"action": "skip"})
    run.next_item()
    bad = judgement(run.state["current"], ["Z"])
    assert run.review_group(bad)[1] is True  # First failure: the agent may retry
    assert run.state["current"] is not None
    assert run.review_group(bad)[1] is False  # Second failure: the human sees it without a recommendation
    assert seen == [None] and any("לא התקבלה המלצה" in w for w in run.state["warnings"])


def test_different_verdict_is_logged_and_not_shown(env):
    root, trashed = env
    run = make_run(root, lambda p: pytest.fail("the user must not be asked"))
    run.next_item()
    group = run.state["current"]
    run.review_group(judgement(group, [], verdict="different"))
    assert run.state["log"][-1]["action"] == actions.ACTION_DIFFERENT and not trashed


def test_deleting_all_members_is_refused(env):
    root, trashed = env
    run = make_run(root, lambda p: {"action": "delete", "paths": [m["path"] for m in p["item"]["members"]]})
    run.next_item()
    run.review_group(judgement(run.state["current"], ["A"]))
    assert not trashed and any("אסור למחוק" in w for w in run.state["warnings"])


def test_wrong_group_id_is_rejected(env):
    root, _ = env
    run = make_run(root, lambda p: {"action": "skip"})
    run.next_item()
    assert run.review_group({**judgement(run.state["current"], ["A"]), "group_id": "nope"})[1] is True


def test_run_is_saved_and_resumes_with_the_same_item(env):
    root, _ = env
    run = make_run(root, lambda p: {"action": "skip"})
    run.next_item()
    current_id = run.state["current"]["id"]
    resumed = agent.Run.load(run.state["id"], run.ask)
    assert os.path.exists(agent.Run.path(run.state["id"]))
    assert resumed.state["current"] is None and resumed.state["queue"][0]["id"] == current_id


def test_finishing_the_queue_produces_a_summary(env):
    root, _ = env
    run = make_run(root, lambda p: {"action": "skip"})
    while run.state["summary"] is None:
        text = run.next_item()
        if run.state["current"]:
            run.review_group(judgement(run.state["current"], ["A"]))
    assert run.state["summary"]["skipped"] >= 1 and text == "הריצה הסתיימה. אין עוד פריטים."
