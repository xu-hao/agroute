"""Receipt boundary checks for the decision trace model and Rich graph."""

from copy import deepcopy
import json
from pathlib import Path

import pytest

from agroute.decision_trace import build_decision_trace, render_decision_trace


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
    assert "#2" in plain and "[fit]" in plain and "★" in plain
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


def test_v11_excluded_tier_uses_receipt_reason_without_refusing_on_trial():
    receipt = _receipt()
    excluded = receipt["selection"]["cells"][2]
    excluded["credit_ok"] = True
    receipt["why"] = [{"model": "fixture/over", "effort": "high",
                       "reason": "silent-cap", "message": "excluded: pi below trial_probability"}]
    trace = build_decision_trace(receipt)
    assert trace["rows"][2]["tier"] == "on-trial"
    assert trace["refused"][0]["refusal_reason"] == "excluded: pi below trial_probability"
    assert "pi below trial_probability" in render_decision_trace(trace)[-1].plain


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
    plain = "\n".join(line.plain for line in render_decision_trace(trace))
    assert f"{kind} P_clear" in plain and "★" in plain


def test_option_label_names_the_agent_once_and_keeps_the_effort():
    trace = build_decision_trace(_receipt())
    trace["rows"][0].update(agent="codex", model="codex/" + "a-very-long-model-name" * 3)
    trace["rows"][1].update(agent="claude", model="fixture/fit")
    plain = [line.plain for line in render_decision_trace(trace)]
    assert "codex/codex/" not in plain[4] and "… / low  " in plain[4]
    assert "claude/fixture/fit / medium" in plain[5]
