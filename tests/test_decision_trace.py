"""Receipt boundary checks for the decision trace model and Rich graph."""

from copy import deepcopy
import json
from pathlib import Path

import pytest

from agroute.decision_trace import build_decision_trace, render_decision_inputs, render_decision_trace


def _receipt(capability_format="howhard-capability-v7", decision_format="howhard-decision-v11"):
    # Small receipts using the public capability, selection, and sampling shapes.
    cells = [
        {"key": "a", "model": "fixture/weak", "family": "weak", "effort": "low", "position": 0,
         "agent": "codex", "P_clear": .35, "prior": .40, "reversal": False},
        {"key": "b", "model": "fixture/fit", "family": "fit", "effort": "medium", "position": 1,
         "agent": "claude", "P_clear": .71, "prior": .75, "reversal": True},
        {"key": "c", "model": "fixture/strong", "family": "strong", "effort": "high", "position": 2,
         "agent": "agy", "P_clear": .93, "prior": .92, "reversal": False},
        {"key": "d", "model": "fixture/over", "family": "over", "effort": "high", "position": 3,
         "agent": "agy", "P_clear": .98, "prior": .98, "reversal": False},
    ]
    if capability_format != "howhard-capability-v7":
        for cell in cells:
            cell.pop("prior")
            cell.pop("reversal")
    if decision_format != "howhard-decision-v11":
        for cell in cells:
            cell.pop("agent")
    selection_cells = [
        {"model": "fixture/fit", "family": "fit", "effort": "medium", "J": 12., "sampled_J": 11.,
         "credit_ok": True, "tier": "trusted", "admissible": True},
        {"model": "fixture/strong", "family": "strong", "effort": "high", "J": 14., "sampled_J": 9.,
         "credit_ok": True, "tier": "on-trial", "admissible": False},
        {"model": "fixture/over", "family": "over", "effort": "high", "J": 25., "sampled_J": 20.,
         "credit_ok": False, "tier": "excluded", "admissible": False},
    ]
    if decision_format != "howhard-decision-v11":
        for cell in selection_cells:
            cell.pop("tier")
        selection_cells[1]["admissible"] = True
    receipt = {
        "format": decision_format,
        "chosen": {"model": "fixture/strong", "family": "strong", "effort": "high"},
        "capability": {"format": capability_format, "order": ["a", "b", "c", "d"],
                       "lower": "b", "upper": "c", "band": ["b", "c"], "cells": cells},
        "selection": {"cells": selection_cells, "exploration": {
            "pool": "trusted-and-on-trial", "reason": "sampled-within-posterior-overlap",
            "eligible_cells": [{"model": "fixture/fit", "effort": "medium"},
                               {"model": "fixture/strong", "effort": "high"}]}},
        "semantic": {"sampling": {"cells": [
            {"family": "fit", "effort": "medium", "cost_sd": 3.},
            {"family": "strong", "effort": "high", "cost_sd": 4.},
            {"family": "over", "effort": "high", "cost_sd": 2.},
        ]}},
    }
    if decision_format != "howhard-decision-v11":
        receipt["selection"]["exploration"].pop("pool")
    return receipt


@pytest.mark.parametrize("cap_format,dec_format,kind", [
    ("howhard-capability-v7", "howhard-decision-v11", "stated"),
    ("howhard-capability-v6", "howhard-decision-v11", "position-derived"),
    ("howhard-capability-v5", "howhard-decision-v10", "position-derived"),
])
def test_trace_extracts_three_receipt_shapes(cap_format, dec_format, kind):
    receipt = _receipt(cap_format, dec_format)
    original = deepcopy(receipt)
    trace = build_decision_trace(receipt)
    assert receipt == original
    assert trace["probability_kind"] == kind
    assert (trace["band_start"], trace["band_end"]) == ("b", "c")
    assert (trace["reach_probability"], trace["winner_probability"]) == (.93, .93)
    assert trace["winner"] == ("fixture/strong", "high")
    assert trace["winner_draw"] == 9.
    assert [r["model"] for r in trace["rows"]] == ["fixture/weak", "fixture/fit", "fixture/strong"]
    assert [r["rank"] for r in trace["rows"]] == [1, 2, 3]
    assert [r["in_band"] for r in trace["rows"]] == [False, True, True]
    assert trace["refused"][0]["refusal_reason"] == "insufficient credit"
    assert trace["rows"][2]["competing"] and trace["rows"][2]["winner"]
    assert trace["rows"][2]["admissible"] is (dec_format != "howhard-decision-v11")
    assert trace["rows"][2]["cost_sd"] == 4.
    if kind == "stated":
        assert trace["rows"][1]["prior"] == .75 and trace["rows"][1]["reversal"]
    else:
        assert "prior" not in trace["rows"][1]
    if dec_format == "howhard-decision-v10":
        assert "agent" not in trace["rows"][1]
        assert trace["pool"] is None

    rendered = render_decision_trace(trace)
    plain = "\n".join(line.plain for line in rendered)
    assert f"{kind} P_clear" in plain
    winner_line = next(line.plain for line in rendered if "fixture/strong" in line.plain)
    assert "#2" in plain and "[fit]" in plain and "★" in winner_line.split("│", 1)[1]
    assert "refused before race" in plain and "insufficient credit" in plain
    assert ("reversal" in plain) == (kind == "stated")
    assert ("stated → posterior" in plain) == (kind == "stated")
    assert [r["model"] for r in trace["rows"]] == ["fixture/weak", "fixture/fit", "fixture/strong"]


def test_trace_cost_order_and_dropped_forecast():
    receipt = _receipt()
    receipt["selection"]["cells"][1]["J"] = 8.
    receipt["selection"]["exploration"]["eligible_cells"] = [{"model": "fixture/fit", "effort": "medium"}]
    trace = build_decision_trace(receipt)
    lines = render_decision_trace(trace, order="cost")
    plain = [line.plain for line in lines]
    assert "order: cost" in plain[0]
    assert "fixture/strong" in plain[4] and "fixture/fit" in plain[5]
    assert "× out" in plain[4] and "├" in plain[4]


def test_v11_excluded_tier_reason_comes_from_recorded_probabilities():
    receipt = _receipt()
    excluded = receipt["selection"]["cells"][2]
    excluded["credit_ok"] = True
    excluded["pi"] = .08
    excluded["P_silent_accepted"] = {"mean": .32, "upper": .56}
    receipt["selection"]["sampling_policy"] = {"trial_probability": .20}
    receipt["selection"]["constants"] = {"epsilon": .10}
    trace = build_decision_trace(receipt)
    assert trace["rows"][2]["tier"] == "on-trial"
    reason = trace["refused"][0]["refusal_reason"]
    assert "pi 0.08" in reason and "trial_probability 0.2" in reason
    assert "epsilon 0.1" in reason and "P_silent_accepted" in reason
    refused_line = next(line.plain for line in render_decision_trace(trace) if "fixture/over" in line.plain)
    assert reason in refused_line


def test_all_excluded_fallback_keeps_competitors_and_winner_in_race():
    receipt = _receipt()
    for cell in receipt["selection"]["cells"]:
        cell["tier"] = "excluded"
        cell["admissible"] = False
        cell["credit_ok"] = True
    receipt["selection"]["exploration"]["pool"] = "all-excluded"
    trace = build_decision_trace(receipt)
    assert {r["model"] for r in trace["rows"]} >= {"fixture/fit", "fixture/strong"}
    assert trace["rows"][2]["winner"] and trace["rows"][2]["competing"]
    winner_line = next(line.plain for line in render_decision_trace(trace)
                       if "fixture/strong" in line.plain)
    assert "★" in winner_line.split("│", 1)[1]


def test_legacy_flag_review_keeps_inadmissible_winner_in_race():
    receipt = _receipt("howhard-capability-v5", "howhard-decision-v10")
    receipt["selection"]["cells"][1]["admissible"] = False
    trace = build_decision_trace(receipt)
    assert trace["rows"][2]["model"] == "fixture/strong"
    assert trace["rows"][2]["winner"]
    assert "★" in next(line.plain for line in render_decision_trace(trace)
                       if "fixture/strong" in line.plain).split("│", 1)[1]


def test_capability_and_cost_lanes_align_across_reversal_labels():
    trace = build_decision_trace(_receipt())
    rows = [line.plain for line in render_decision_trace(trace) if line.plain.startswith("#") and "fixture/" in line.plain]
    assert len({line.index("│") for line in rows}) == 1


def test_tier_label_is_present_only_when_receipt_records_it():
    current = build_decision_trace(_receipt())
    old = build_decision_trace(_receipt("howhard-capability-v5", "howhard-decision-v10"))
    current_row = next(line.plain for line in render_decision_trace(current)
                       if "fixture/strong" in line.plain)
    old_row = next(line.plain for line in render_decision_trace(old)
                   if "fixture/strong" in line.plain)
    assert "[on-trial]" in current_row
    assert "[on-trial]" not in old_row


def test_collision_retains_expected_cost_and_winner_marks_on_option_row():
    receipt = json.loads((FIXTURES / "decision-v11-capability-v6.json").read_text())
    trace = build_decision_trace(receipt)
    winner = next(line.plain for line in render_decision_trace(trace)
                  if "fixture/model-c" in line.plain)
    lane = winner.split("│", 1)[1].split("  25.36", 1)[0]
    assert "█" in lane and "★" in lane and "┊" in lane


def test_credit_refusal_uses_recorded_budget_values():
    receipt = _receipt()
    credit = receipt["selection"]["cells"][2]
    credit.update(available_credit_usd=.05, credit_p80_usd=.12)
    trace = build_decision_trace(receipt)
    reason = trace["refused"][0]["refusal_reason"]
    assert "credit_p80_usd 0.12" in reason and "available_credit_usd 0.05" in reason


FIXTURES = Path(__file__).parent / "fixtures" / "howhard-receipts"


@pytest.mark.parametrize("name,kind,refused", [
    ("decision-v11-capability-v6.json", "position-derived", []),
    ("decision-v10.json", "position-derived", ["fixture/model-b"]),
])
def test_trace_reads_receipts_howhard_wrote(name, kind, refused):
    # Receipts written by howhard itself (copied from its test fixtures), not shapes made here.
    receipt = json.loads((FIXTURES / name).read_text())
    trace = build_decision_trace(receipt)
    assert trace["probability_kind"] == kind
    assert [r["model"] for r in trace["refused"]] == refused
    assert trace["winner"] == (receipt["chosen"]["model"], receipt["chosen"]["effort"])
    assert {r["model"] for r in trace["rows"] + trace["refused"]} == {c["model"] for c in receipt["capability"]["cells"]}
    rendered = [line.plain for line in render_decision_trace(trace)]
    assert f"{kind} P_clear" in rendered[0]
    winner_line = next(line for line in rendered if receipt["chosen"]["model"] in line)
    assert "★" in winner_line.split("│", 1)[1]


def test_refused_fit_endpoint_keeps_capability_lane():
    receipt = json.loads((FIXTURES / "decision-v10.json").read_text())
    trace = build_decision_trace(receipt)
    refused = next(line.plain for line in render_decision_trace(trace)
                   if "fixture/model-b" in line.plain)
    assert "#2" in refused and "0.96" in refused
    assert "[fit]" in refused and "┃" in refused
    assert "│ ×" in refused


def test_option_label_names_the_agent_once_and_keeps_the_effort():
    trace = build_decision_trace(_receipt())
    trace["rows"][0].update(agent="codex", model="codex/" + "a-very-long-model-name" * 3)
    trace["rows"][1].update(agent="claude", model="fixture/fit")
    plain = [line.plain for line in render_decision_trace(trace)]
    assert "codex/codex/" not in plain[4] and "… / low  " in plain[4]
    assert "claude/fixture/fit / medium" in plain[5]


def test_header_titles_sit_over_their_columns():
    trace = build_decision_trace(_receipt())
    plain = [line.plain for line in render_decision_trace(trace)]
    header = next(line for line in plain if line.startswith("#rank"))
    rows = [line for line in plain if line.startswith("#") and not line.startswith("#rank")]
    assert {line.index("│") for line in rows} == {header.index("│")}
    assert header.index("option / effort") == 6 and all(line[5] == " " and line[6] != " " for line in rows)
    assert {line.index("█") for line in rows} == {header.index("P_clear")}


def test_trace_extracts_and_renders_decision_inputs_task_and_project_context():
    receipt = json.loads((FIXTURES / "decision-v11-capability-v6.json").read_text())
    receipt["host"] = "agy"
    receipt["project"] = "demo-repo"
    receipt["context"]["task_text"] = "Repair rollback ordering across journal flush.\nVerify atomic replay."
    full_revision = "a" * 40
    full_fingerprint = "f" * 64
    receipt["context"]["project_context"]["revision"] = full_revision
    receipt["context"]["project_context"]["fingerprint"] = full_fingerprint
    receipt["context"]["project_context"]["truncated"] = True
    receipt["context"]["project_context"]["parameters"] = {"files": 18, "branch": "main", "skipped": None}
    receipt["context"]["project_context"]["text"] = (
        "\x0cREADME.md\nFirst section line\n"
        + "\n".join(f"Detail line {i}" for i in range(12))
        + "\n\x0cpyproject.toml\nname = 'demo'\n"
    )
    receipt["cost_policy"]["unknown_price_models"] = ["fixture/model-x"]
    long_lesson_body = "\n".join(f"Lesson detail line {i}" for i in range(1, 10))
    receipt["semantic"]["memories"].append({
        "id": "mem-lesson-1",
        "version": 1,
        "active": False,
        "title": "Rollback replays must preserve idempotency",
        "body": long_lesson_body,
        "scope": "project",
        "evidence_ids": ["run-0"],
        "parents": [],
    })
    receipt["semantic"]["evidence_candidates"]["candidates"][0].update({
        "ticket": "#187",
        "active_seconds": 125.4,
    })
    receipt["semantic"]["stored_forecasts"] = [
        {"family": "weak", "effort": "high", "sources": [{"prototype_id": "p1", "weight": 1.0, "share": 1.0}]}
    ]

    original = deepcopy(receipt)
    trace = build_decision_trace(receipt)
    assert receipt == original

    inputs = trace["inputs"]
    assert inputs["task_type"] == "task"
    assert inputs["risk_class"] == "standard"
    assert inputs["host"] == "agy"
    assert inputs["project"] == "demo-repo"
    assert inputs["seed"] == 7
    assert "Repair rollback ordering" in inputs["task_text"]
    assert inputs["project_context"]["revision"] == full_revision
    assert inputs["project_context"]["fingerprint"] == full_fingerprint
    assert inputs["project_context"]["truncated"] is True
    assert inputs["project_context"]["parameters"] == {"files": 18, "branch": "main", "skipped": None}
    assert inputs["project_context"]["sections"] == ["README.md", "pyproject.toml"]
    assert inputs["constants"]["C_silent"] == 1000.0
    assert inputs["cost_policy"] == {
        "comparison": "full-cost",
        "basis": "legacy-unspecified",
        "worker_money_included": True,
        "unknown_price_models": ["fixture/model-x"],
    }
    assert inputs["capability_reason"] == "Synthetic fit band"
    assert inputs["semantic_reason"] == "Synthetic forecasts"
    lesson = next(m for m in inputs["memories"] if m["id"] == "mem-lesson-1")
    assert lesson["scope"] == "project"
    assert lesson["active"] is False
    assert lesson["is_execution"] is False
    assert "Lesson detail line 9" in lesson["body"]
    assert any(m["is_execution"] and m["id"].startswith("execution:") for m in inputs["memories"])
    assert inputs["evidence_candidates"]["matched"] == 7
    first_cand = inputs["evidence_candidates"]["candidates"][0]
    assert first_cand["id"] == "run-6"
    assert first_cand["family"] == "native-c616dad02ea5553a62dace50aa7f1b4ecd0f0757957a52076ef0f86f6ebdef7e"
    assert first_cand["effort"] == "high"
    assert first_cand["outcome"] == "clean"
    assert first_cand["similarity"] == pytest.approx(0.9996646498695336)
    assert first_cand["days"] == pytest.approx(7.47019675925926e-06)
    assert first_cand["active_seconds"] == 125.4
    assert first_cand["ticket"] == "#187"
    assert inputs["stored_forecasts"] == [{"family": "weak", "effort": "high", "source_count": 1}]

    # Summary trace includes inputs below graph and truncates long project context with a hint.
    trace_plain = "\n".join(line.plain for line in render_decision_trace(trace))
    trace_flat = " ".join(trace_plain.split())
    assert "decision inputs (press c for full view)" in trace_plain
    assert "task_type=task" in trace_plain and "risk=standard" in trace_plain
    assert "host=agy" in trace_plain and "project=demo-repo" in trace_plain
    assert "C_loud=$50" in trace_plain and "C_silent=$1000" in trace_plain and "epsilon=0.1" in trace_plain
    assert (
        "Cost policy: comparison=full-cost · worker_money_included=True · "
        "basis=legacy-unspecified · unknown_price_models=1"
    ) in trace_flat
    assert "Repair rollback ordering" in trace_plain
    assert "parameters: branch=main, files=18" in trace_plain
    assert "sections: README.md, pyproject.toml" in trace_plain
    assert "Synthetic fit band" in trace_plain and "Synthetic forecasts" in trace_plain
    assert "mem-lesson-1: Rollback replays must preserve idempotency [project] (inactive)" in trace_plain
    assert "Evidence candidates: 7 matched" in trace_plain
    assert (
        "run-6 · clean · family=native-c616dad02ea5553a62dace50aa7f1b4ecd0f0757957a52076ef0f86f6ebdef7e"
        " · effort=high · sim=1.000 · days=0.0 · active=125s · ticket=#187"
    ) in trace_flat
    assert "Reused prototype forecasts: 1 cells" in trace_plain
    assert "press c for full project context" in trace_plain
    assert "\x0c" not in trace_plain

    # Dedicated inputs view renders full project context, untruncated lesson bodies, execution memories,
    # and respects the caller-supplied wrap width even with 40-hex revision and 64-hex fingerprint.
    full_lines = render_decision_inputs(trace, width=90)
    assert all(len(line.plain) <= 90 for line in full_lines), [line.plain for line in full_lines if len(line.plain) > 90]
    full_plain = "\n".join(line.plain for line in full_lines)
    assert "Decision inputs & context" in full_plain
    assert full_revision in full_plain
    assert "fingerprint=" in full_plain and "f" * 30 in full_plain
    assert "truncated=True" in full_plain
    assert "── README.md ──" in full_plain
    assert "── pyproject.toml ──" in full_plain
    assert "name = 'demo'" in full_plain
    assert "Lesson detail line 1" in full_plain and "Lesson detail line 9" in full_plain
    assert "Execution memories (" in full_plain
    assert "execution:run-0:" in full_plain
    assert "weak / high (1 prototype sources)" in full_plain
    assert "\x0c" not in full_plain


def test_trace_handles_minimal_receipt_and_empty_input_subobjects():
    trace = build_decision_trace(_receipt())
    plain = "\n".join(line.plain for line in render_decision_trace(trace))
    assert "decision inputs" not in plain
    empty_inputs = "\n".join(line.plain for line in render_decision_inputs(trace))
    assert "No decision inputs recorded in this receipt." in empty_inputs

    # cost_policy containing only empty unknown_price_models produces no empty inputs section.
    receipt_empty_cp = _receipt()
    receipt_empty_cp["cost_policy"] = {"unknown_price_models": []}
    trace_cp = build_decision_trace(receipt_empty_cp)
    assert trace_cp["inputs"]["cost_policy"] == {}
    assert "decision inputs" not in "\n".join(line.plain for line in render_decision_trace(trace_cp))
    assert "No decision inputs recorded in this receipt." in "\n".join(
        line.plain for line in render_decision_inputs(trace_cp)
    )

    # project_context whose parameters are all None emits no bare "parameters:" line and keeps "(empty)".
    receipt_null_params = _receipt()
    receipt_null_params["context"] = {"project_context": {"parameters": {"branch": None, "files": None}}}
    trace_pc = build_decision_trace(receipt_null_params)
    pc_plain = "\n".join(line.plain for line in render_decision_inputs(trace_pc, width=80))
    assert "Project context:" in pc_plain
    assert "parameters:" not in pc_plain
    assert "  (empty)" in pc_plain


# --- Short project description in the decision inputs (#259) -------------------------------------

README_SENTINEL = "RAW README SENTINEL"
PROJECT_TEXT = (
    "\x0cREADME.md\nDemo routes agent work across subscriptions.\n"
    + README_SENTINEL + "\n"
    + "\n".join(f"Install step {i}" for i in range(12))
    + "\n\x0cpyproject.toml\nname = 'demo'\n"
)
PROJECT_PARAMETERS = {"files": 18, "has_ci": True}
DESCRIPTION = "Demo routes agent work across subscriptions."
TASK_TEXT = "Repair rollback ordering across journal flush."


def _query_7_1(task_text, description):
    # The experience.search query howhard 7.1.0 and later records: task first, then the
    # project characteristics and the short project description as the final two lines.
    return (f"Task: {task_text}\nTask category: task\n"
            f"Project characteristics: {json.dumps(PROJECT_PARAMETERS, sort_keys=True)}\n"
            f"Project description: {description}")


def _query_legacy(task_text):
    # The query howhard before 7.1.0 recorded: the captured project text, no description.
    return (f"Task: {task_text}\nTask category: task\nProject context: {PROJECT_TEXT}\n"
            f"Project characteristics: {json.dumps(PROJECT_PARAMETERS, sort_keys=True)}")


def _project_receipt(query, *, task_text=TASK_TEXT, description=None):
    """A receipt howhard wrote, with a captured README snapshot and the given retrieval query."""
    receipt = json.loads((FIXTURES / "decision-v11-capability-v6.json").read_text())
    receipt["context"]["task_text"] = task_text
    receipt["context"]["project_context"].update(
        revision="a" * 40, fingerprint="f" * 64, truncated=True,
        parameters=dict(PROJECT_PARAMETERS), text=PROJECT_TEXT,
    )
    if description is not None:
        receipt["context"]["project_context"]["description"] = description
    if query is None:
        del receipt["semantic"]["retrieval"]
    else:
        receipt["semantic"]["retrieval"][0]["request"]["query"] = query
    return receipt


def _views(receipt):
    """The summary trace and the full inputs view, as plain text."""
    trace = build_decision_trace(receipt)
    return trace, {
        "summary": "\n".join(line.plain for line in render_decision_trace(trace)),
        "full": "\n".join(line.plain for line in render_decision_inputs(trace, width=90)),
    }


def _description_lines(plain):
    return [line for line in plain.splitlines() if line.startswith("  description:")]


def _assert_raw_snapshot_hidden(plain):
    assert README_SENTINEL not in plain and "Install step" not in plain
    assert "name = 'demo'" not in plain
    assert "── README.md ──" not in plain and "── pyproject.toml ──" not in plain


@pytest.mark.parametrize("view", ["summary", "full"])
def test_recorded_project_description_replaces_raw_project_text(view):
    receipt = _project_receipt(None, description="Demo routes agent work\nacross subscriptions.")
    original = deepcopy(receipt)
    trace, views = _views(receipt)
    assert receipt == original
    plain = views[view]
    assert _description_lines(plain) == [f"  description: {DESCRIPTION}"]
    _assert_raw_snapshot_hidden(plain)
    assert trace["inputs"]["project_context"]["description"] == DESCRIPTION
    assert "press c for full project context" not in plain
    # The metadata lines stay.
    assert "truncated=True" in plain and "parameters: files=18, has_ci=True" in plain
    assert "sections: README.md, pyproject.toml" in plain
    assert "revision=" + ("a" * (40 if view == "full" else 12)) in plain
    assert "fingerprint=" + ("f" * (64 if view == "full" else 12)) in plain


def test_summary_limits_a_long_description_and_full_view_shows_all_of_it():
    long_description = " ".join(f"word{i:03d}" for i in range(400))
    _, views = _views(_project_receipt(None, description=long_description))
    assert "word000" in views["summary"] and "word399" not in views["summary"]
    assert "… (press c for full project context)" in views["summary"]
    assert "word000" in views["full"] and "word399" in views["full"]
    assert "press c for full project context" not in views["full"]
    for plain in views.values():
        _assert_raw_snapshot_hidden(plain)


@pytest.mark.parametrize("view", ["summary", "full"])
def test_description_derived_from_retrieval_query_replaces_raw_project_text(view):
    receipt = _project_receipt(_query_7_1(TASK_TEXT, DESCRIPTION))
    trace, views = _views(receipt)
    plain = views[view]
    assert _description_lines(plain) == [f"  description: {DESCRIPTION}"]
    _assert_raw_snapshot_hidden(plain)
    assert trace["inputs"]["project_context"]["description"] == DESCRIPTION
    assert "sections: README.md, pyproject.toml" in plain
    assert "parameters: files=18, has_ci=True" in plain


@pytest.mark.parametrize("view", ["summary", "full"])
def test_recorded_description_wins_over_a_different_retrieval_query_description(view):
    receipt = _project_receipt(_query_7_1(TASK_TEXT, "A different description derived from the query."),
                               description=DESCRIPTION)
    trace, views = _views(receipt)
    plain = views[view]
    assert _description_lines(plain) == [f"  description: {DESCRIPTION}"]
    assert "A different description" not in plain
    _assert_raw_snapshot_hidden(plain)
    assert trace["inputs"]["project_context"]["description"] == DESCRIPTION


@pytest.mark.parametrize("view", ["summary", "full"])
def test_retrieval_query_description_ignores_task_text_that_quotes_the_markers(view):
    quoted = "Fix the label.\nProject characteristics: {}\nProject description: SPOOFED by the task"
    receipt = _project_receipt(_query_7_1(quoted, "The real description."), task_text=quoted)
    # A model-authored follow-up search recorded after the system query is not the project description.
    receipt["semantic"]["retrieval"].append({"request": {
        "tool": "experience.search",
        "query": "Look for similar work.\nProject characteristics: {}\nProject description: follow-up"},
        "result": {"selected": []}})
    trace, views = _views(receipt)
    plain = views[view]
    assert _description_lines(plain) == ["  description: The real description."]
    assert "SPOOFED by the task" in plain  # the task prompt itself is still shown as written
    assert "follow-up" not in plain
    _assert_raw_snapshot_hidden(plain)
    assert trace["inputs"]["project_context"]["description"] == "The real description."


@pytest.mark.parametrize("view", ["summary", "full"])
@pytest.mark.parametrize("tail", ["Project description: ", "Project description:"])
def test_empty_derived_description_is_explicit_and_never_shows_raw_project_text(view, tail):
    query = _query_7_1(TASK_TEXT, "").removesuffix("Project description: ") + tail
    trace, views = _views(_project_receipt(query))
    plain = views[view]
    assert _description_lines(plain) == ["  description: (empty)"]
    _assert_raw_snapshot_hidden(plain)
    assert trace["inputs"]["project_context"]["description"] == ""


@pytest.mark.parametrize("view", ["summary", "full"])
def test_legacy_receipt_without_description_still_shows_raw_project_text(view):
    # Before 7.1.0 the query carried the project text and nothing recorded a description, even
    # when the task text itself quotes the new marker.
    quoted = "Fix it.\nProject characteristics: {}\nProject description: quoted by the task"
    trace, views = _views(_project_receipt(_query_legacy(quoted), task_text=quoted))
    plain = views[view]
    assert _description_lines(plain) == []
    assert trace["inputs"]["project_context"].get("description") is None
    assert "── README.md ──" in plain and README_SENTINEL in plain
    if view == "full":
        assert "── pyproject.toml ──" in plain and "name = 'demo'" in plain and "Install step 11" in plain


@pytest.mark.parametrize("view", ["summary", "full"])
def test_unreadable_description_and_retrieval_fall_back_to_raw_project_text(view):
    for description, retrieval in ((42, "oops"), ("", [None, {"request": "x"}, {"request": {"tool": "experience.search"}}])):
        receipt = _project_receipt(None, description=description)
        receipt["semantic"]["retrieval"] = retrieval
        trace, views = _views(receipt)
        assert README_SENTINEL in views[view] and _description_lines(views[view]) == []
        assert trace["inputs"]["project_context"].get("description") is None
