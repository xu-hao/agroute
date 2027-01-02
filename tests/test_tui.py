"""Real-Textual behavioral tests for the realtime model-route view (agr tui)."""

from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from conftest import trusted_router

from agroute import AgRouteError, Router, tui as tui_mod
from agroute.routes import DETAIL_FIELDS
from agroute.discovery import (
    discover_claude_candidates,
    discover_codex_candidates,
    parse_agy_models_output,
)

textual = pytest.importorskip("textual", reason="the TUI dependency is not installed")

from agroute.tui import build_app  # noqa: E402
from test_decision_trace import (  # noqa: E402
    DESCRIPTION,
    README_SENTINEL,
    _project_receipt,
    _query_7_1,
    _receipt,
)
from textual.containers import VerticalScroll  # noqa: E402
from textual.events import Resize  # noqa: E402
from textual.geometry import Region, Size  # noqa: E402
from textual.widgets import DataTable, Input, Label, OptionList, Static  # noqa: E402
from tui_helpers import settle  # noqa: E402


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["prompt", "message"])
async def test_codex_invocation_summary_keeps_brief_out_of_dashboard(field):
    snapshot = _make_snapshot()
    snapshot["routes"][0].update(
        execution_mode="native", target_agent="codex", model="gpt-6.2-sol", qualified_model="codex/gpt-6.2-sol",
        invocation={
            "kind": "native_tool", "tool_name": "spawn_agent",
            "parameters": {"model": "gpt-6.2-sol", field: "Long worker instructions"},
        },
    )
    app = build_app(lambda: deepcopy(snapshot), refresh_interval=60.0)
    async with app.run_test(size=(150, 32)) as pilot:
        await settle(app, pilot)
        detail = str(app.query_one("#route-detail", Static).render())
        assert "spawn_agent" in detail and "Long worker instructions" not in detail


@pytest.mark.asyncio
async def test_decision_trace_key_opens_receipt_and_missing_message():
    snapshot = _make_snapshot()
    snapshot["routes"][1]["decision_id"] = None
    loaded = []

    def load(row):
        loaded.append(row["route_id"])
        return _receipt()

    app = build_app(lambda: deepcopy(snapshot), decision_loader=load, refresh_interval=60.0)
    async with app.run_test(size=(150, 32)) as pilot:
        await settle(app, pilot)
        assert loaded == []
        await pilot.press("d")
        await pilot.pause()
        assert loaded == ["route-alpha000001"]
        body = app.screen.query_one("#trace-body", Static)
        assert "stated P_clear" in str(body.render())
        await pilot.press("o")
        await pilot.pause()
        assert "order: cost" in str(body.render())
        await pilot.press("c")
        await pilot.pause()
        assert "Decision inputs & context" in str(body.render())
        await pilot.press("c")
        await pilot.pause()
        assert "order: cost" in str(body.render())
        await pilot.press("escape")
        await pilot.pause()
        await pilot.press("down", "d")
        await pilot.pause()
        message = app.screen.query_one("#show-body", Static)
        assert str(message.render()) == "No linked decision receipt for this route."
        assert loaded == ["route-alpha000001"]


@pytest.mark.asyncio
async def test_decision_trace_context_toggle_shows_task_and_project_context():
    receipt = _receipt()
    receipt["task_type"] = "review"
    receipt["risk_class"] = "critical"
    receipt["host"] = "agy"
    receipt["context"] = {
        "task_text": "Verify full context visibility inside DecisionTrace.",
        "project_context": {
            "revision": "deadbeef1234",
            "parameters": {"files": 42, "has_ci": True},
            "text": "\x0cREADME.md\nProject overview body\n" + "\n".join(f"Overflow line {i}" for i in range(60)),
            "truncated": False,
        },
    }
    receipt["capability"]["reason"] = "High confidence on review tasks."
    receipt["semantic"]["reason"] = "Low rework risk observed."

    snap = _make_snapshot()
    snap["routes"][1]["decision_id"] = None
    app = build_app(
        lambda: deepcopy(snap),
        decision_loader=lambda _row: receipt,
        refresh_interval=60.0,
    )
    async with app.run_test(size=(120, 32)) as pilot:
        await settle(app, pilot)
        await pilot.press("d")
        await pilot.pause()
        trace_txt = str(app.screen.query_one("#trace-body", Static).render())
        keys_txt = str(app.screen.query_one("#show-keys", Static).render())
        assert "c context/inputs" in keys_txt
        assert "Verify full context visibility inside DecisionTrace." in trace_txt
        assert "High confidence on review tasks." in trace_txt

        await pilot.press("c")
        await pilot.pause()
        inputs_txt = str(app.screen.query_one("#trace-body", Static).render())
        assert "Decision inputs & context" in inputs_txt
        assert "Verify full context visibility inside DecisionTrace." in inputs_txt
        assert "── README.md ──" in inputs_txt
        assert "Project overview body" in inputs_txt
        assert "deadbeef1234" in inputs_txt
        assert "Low rework risk observed." in inputs_txt

        # Scroll down inside inputs mode, then press o to switch back to trace view: scroll must reset to (0, 0).
        scroll = app.screen.query_one("#show-scroll", VerticalScroll)
        scroll.scroll_to(0, 20, animate=False)
        await pilot.pause()
        assert scroll.scroll_y > 0

        await pilot.press("o")
        await pilot.pause()
        back_txt = str(app.screen.query_one("#trace-body", Static).render())
        assert "order: cost" in back_txt
        assert scroll.scroll_x == 0 and scroll.scroll_y == 0

        # Enter detail modal points linked routes to d / c, and omits that hint when decision_id is None.
        await pilot.press("escape")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        modal_txt = str(app.screen.query_one("#show-body", Static).render())
        assert "press d (then c)" in modal_txt
        await pilot.press("escape")
        await pilot.pause()
        await pilot.press("down", "enter")
        await pilot.pause()
        unlinked_txt = str(app.screen.query_one("#show-body", Static).render())
        assert "press d (then c)" not in unlinked_txt


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["recorded", "retrieval-query"])
async def test_decision_trace_shows_short_project_description_not_captured_readme(source):
    if source == "recorded":
        receipt = _project_receipt(None, description=DESCRIPTION)
    else:
        receipt = _project_receipt(_query_7_1("Repair rollback ordering across journal flush.", DESCRIPTION))
    snap = _make_snapshot()
    snap["routes"][1]["decision_id"] = None
    app = build_app(lambda: deepcopy(snap), decision_loader=lambda _row: receipt, refresh_interval=60.0)
    async with app.run_test(size=(120, 32)) as pilot:
        await settle(app, pilot)
        await pilot.press("d")
        await pilot.pause()
        trace_txt = str(app.screen.query_one("#trace-body", Static).render())
        assert f"  description: {DESCRIPTION}" in trace_txt
        assert "sections: README.md, pyproject.toml" in trace_txt
        assert README_SENTINEL not in trace_txt and "── README.md ──" not in trace_txt

        await pilot.press("c")
        await pilot.pause()
        inputs_txt = str(app.screen.query_one("#trace-body", Static).render())
        assert "Decision inputs & context" in inputs_txt
        assert f"  description: {DESCRIPTION}" in inputs_txt
        assert "sections: README.md, pyproject.toml" in inputs_txt
        assert "a" * 40 in inputs_txt and "f" * 64 in inputs_txt
        assert README_SENTINEL not in inputs_txt and "Install step" not in inputs_txt
        assert "── README.md ──" not in inputs_txt and "── pyproject.toml ──" not in inputs_txt


@pytest.mark.asyncio
async def test_trace_scrolls_both_axes_with_black_ink_scrollbars():
    receipt = _receipt()
    for index in range(44):
        receipt["capability"]["cells"].append({
            "key": f"extra-{index}", "model": f"fixture/long-inventory-option-{index:02d}",
            "family": f"extra-{index}", "effort": "high", "agent": "codex",
            "P_clear": .94 + index / 1000, "prior": .94 + index / 1000,
            "reversal": False,
        })
        receipt["capability"]["order"].append(f"extra-{index}")
    app = build_app(lambda: deepcopy(_make_snapshot()), decision_loader=lambda row: receipt,
                    refresh_interval=60.0)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(app, pilot)
        await pilot.press("d")
        await pilot.pause()
        scroll = app.screen.query_one("#show-scroll", VerticalScroll)
        body = app.screen.query_one("#trace-body", Static)
        assert scroll.show_vertical_scrollbar
        assert body.styles.text_wrap == "nowrap"
        assert scroll.max_scroll_x > 0
        assert body.size.width > scroll.size.width
        for name in ("scrollbar_background", "scrollbar_background_hover", "scrollbar_background_active"):
            assert getattr(scroll.styles, name).hex == "#FFFFFF"
        for name in ("scrollbar_color", "scrollbar_color_hover", "scrollbar_color_active"):
            assert getattr(scroll.styles, name).hex == "#000000"


@pytest.mark.parametrize("current_repo", [True, False])
def test_cli_trace_lookup_searches_distinct_known_stores(monkeypatch, tmp_path, current_repo):
    from agroute import cli, route_store, routes

    checkout_a, checkout_b, checkout_c = (tmp_path / name for name in ("a", "b", "c"))
    shared_state = tmp_path / "shared" / "agroute"
    other_state = tmp_path / "other" / "agroute"
    shared_hh = shared_state.parent / "howhard"
    other_hh = other_state.parent / "howhard"
    stores = []
    expected = {"format": "howhard-decision-v11"}

    class FakeRouter:
        def __init__(self, *args, **kwargs):
            self.config = SimpleNamespace(capture_root=checkout_b, state_root=shared_state)

    monkeypatch.setattr(cli, "Router", FakeRouter)
    monkeypatch.setattr(routes, "registered_repositories", lambda config: [
        {"capture_root": str(checkout_a), "state_root": str(shared_state)},
        {"capture_root": str(checkout_b), "state_root": str(shared_state)},
        {"capture_root": str(checkout_c), "state_root": str(other_state)},
    ])
    monkeypatch.setattr(routes, "_resolve_howhard_root", lambda capture, state: state.parent / "howhard")

    def load(hh_root, decision_id):
        stores.append(hh_root)
        return expected if hh_root == (shared_hh if current_repo else other_hh) else None

    monkeypatch.setattr(route_store, "load_howhard_decision_document", load)

    def fake_run(snapshot, **kwargs):
        row = {"repository": str(checkout_a), "decision_id": "a" * 64}
        assert kwargs["decision_loader"](row) is expected
        return 0

    monkeypatch.setattr(cli.tui, "run", fake_run)
    args = ["tui", "--no-probe"] + (["--current-repo"] if current_repo else [])
    assert cli.main(args) == 0
    assert stores == ([shared_hh] if current_repo else [shared_hh, other_hh])


def _make_snapshot() -> dict:
    return {
        "format": "agroute-snapshot-v1",
        "captured_at": "2026-11-08T21:00:00Z",
        "default_host": "agy",
        "routed_count": 2,
        "observed_count": 1,
        "agents": {
            "codex": {
                "enabled": True,
                "eligible_as_target": True,
                "target_exclusion_reason": None,
                "eligible_as_host_native": True,
                "host_native_exclusion_reason": None,
                "session_5h": {"used_pct": 42.0, "reset_at": "2026-11-09T01:00:00Z"},
                "weekly_7d": {"used_pct": 18.0, "reset_at": "2026-11-15T00:00:00Z"},
                "rate_limited": False,
                "cooldown_until": None,
                "tiers": {},
            },
            "claude": {
                "enabled": True,
                "eligible_as_target": True,
                "target_exclusion_reason": None,
                "eligible_as_host_native": True,
                "host_native_exclusion_reason": None,
                "session_5h": {"used_pct": 15.0, "reset_at": None},
                "weekly_7d": {"used_pct": 30.0, "reset_at": None},
                "rate_limited": False,
                "cooldown_until": None,
                "tiers": {},
            },
            "agy": {
                "enabled": True,
                "eligible_as_target": True,
                "target_exclusion_reason": None,
                "eligible_as_host_native": True,
                "host_native_exclusion_reason": None,
                "session_5h": {"used_pct": None, "reset_at": None},
                "weekly_7d": {"used_pct": None, "reset_at": None},
                "rate_limited": False,
                "cooldown_until": None,
                "tiers": {},
            },
        },
        "routes": [
            {
                "route_id": "route-alpha000001",
                "decision_id": "dec-alpha-1",
                "status": "routed",
                "execution_mode": "cli",
                "repository": "example-project",
                "repository_id": "repo-example",
                "host_agent": "codex",
                "target_agent": "claude",
                "model": "claude-opus-5-5",
                "qualified_model": "claude/claude-opus-5-5",
                "effort": "high",
                "task_type": "specified-implementation",
                "risk_class": "standard",
                "role": "Worker",
                "label": "Implement example feature",
                "cap_met": True,
                "needs_review": False,
                "host_affinity_applied": False,
                "created_at": "2026-11-08T20:59:30Z",
                "observed_at": None,
                "outcome": None,
                "execution_id": None,
                "tokens": None,
                "seconds": None,
                "cost_usd": None,
                "session_cost_usd": 0.22,
                "needed_credit_usd": 0.3,
                "credit_budget": {"available_credit_usd": 1.5},
                "cost_per_credit": 0.75,
                "monthly_cost_usd": 20.0,
                "weekly_cost_usd": 20.0 * 7.0 / 30.0,
                "invocation": {
                    "kind": "cli_command",
                    "argv": ["claude", "-p", "--model", "claude-opus-5-5", "--effort", "high"],
                },
                "forecasts": [
                    {"model": "claude/claude-opus-5-5", "effort": "high", "clean": 0.96, "loud": 0.03, "silent": 0.01}
                ],
                "note": None,
                "task_text": "Implement example feature\nFull details here.",
            },
            {
                "route_id": "route-beta0000002",
                "decision_id": "dec-beta-2",
                "status": "review",
                "execution_mode": "cli",
                "repository": "example-project",
                "repository_id": "repo-example",
                "host_agent": "codex",
                "target_agent": "agy",
                "model": "gemini-4-argon-high",
                "qualified_model": "agy/gemini-4-argon-high",
                "effort": "high",
                "task_type": "contract-change",
                "risk_class": "contract",
                "role": "Reviewer",
                "label": "Review example API contract",
                "cap_met": False,
                "needs_review": True,
                "host_affinity_applied": False,
                "created_at": "2026-11-08T20:55:00Z",
                "observed_at": None,
                "outcome": None,
                "execution_id": None,
                "tokens": None,
                "seconds": None,
                "cost_usd": None,
                "invocation": {
                    "kind": "cli_command",
                    "argv": ["agy", "-p", "--model", "gemini-4-argon-high", "--effort", "high"],
                },
                "forecasts": [],
                "note": None,
                "task_text": None,
            },
            {
                "route_id": "hh-gamma000003",
                "decision_id": "dec-gamma-3",
                "status": "clean",
                "execution_mode": "native",
                "repository": "/repos/agroute",
                "repository_id": "repo-agroute",
                "host_agent": "codex",
                "target_agent": "codex",
                "model": "gpt-6.1-terra",
                "qualified_model": "codex/gpt-6.1-terra",
                "effort": "medium",
                "task_type": "docs-settled-rules",
                "risk_class": "docs",
                "role": None,
                "label": "#11 Document TUI keybindings",
                "cap_met": True,
                "needs_review": False,
                "host_affinity_applied": False,
                "created_at": "2026-11-08T20:40:00Z",
                "observed_at": "2026-11-08T20:45:00Z",
                "outcome": "clean",
                "execution_id": "agroute-11-docs",
                "tokens": 18400,
                "seconds": 95.0,
                "cost_usd": 0.12,
                "invocation": None,
                "forecasts": [],
                "note": "Completed cleanly on first pass.",
                "task_text": None,
            },
        ],
    }


@pytest.mark.asyncio
async def test_tui_renders_routes_modals_and_filters():
    snap = _make_snapshot()
    app = build_app(lambda: deepcopy(snap), refresh_interval=60.0)

    async with app.run_test(size=(150, 28)) as pilot:
        await settle(app, pilot)

        subject = app.query_one("#route-subject", Static)
        assert "MACHINE │ AGROUTE │ [ROUTES] · quotas (u) │ 0 working · 0 waiting · 0 finished · 0 exited · all repos" in str(subject.render())
        assert len(app.query("#quota-strip")) == 0
        assert len(app.query("#quota-rule")) == 0

        table = app.query_one("#routes", DataTable)
        quotas = app.query_one("#quotas", DataTable)
        assert table.display is True
        assert quotas.display is False
        assert app.focused is table
        assert table.row_count == 3

        status = str(app.query_one("#route-status", Static).render())
        assert "codex OK · claude OK · agy OK · showing 3/3 routes" in status

        detail = app.query_one("#route-detail", Static)
        assert "route-alpha000001" in str(detail.render())
        assert "claude/claude-opus-5-5" in str(detail.render())

        # Toggle observed history off with 'h'
        await pilot.press("h")
        await pilot.pause()
        assert table.row_count == 2

        # Toggle observed history back on with 'h'
        await pilot.press("h")
        await pilot.pause()
        assert table.row_count == 3

        # Open route details modal with Enter and close with Escape
        await pilot.press("enter")
        await pilot.pause()
        show_body = app.screen.query_one("#show-body", Static)
        assert "Route ID: route-alpha000001" in str(show_body.render())
        assert "Forecast panel" in str(show_body.render())
        assert "Session cost USD: 0.22" in str(show_body.render())
        assert "Needed credit USD: 0.3" in str(show_body.render())
        assert "Available credit USD: 1.5" in str(show_body.render())
        assert "Cost per credit: 0.75" in str(show_body.render())
        assert "Monthly subscription cost USD: 20.0" in str(show_body.render())
        assert "Observed cost USD: —" in str(show_body.render())
        await pilot.press("escape")
        await pilot.pause()


        # Switch to QUOTAS view with 'u', open full breakdown modal with Enter, close modal, and return to ROUTES with Tab
        await pilot.press("u")
        await pilot.pause()
        assert table.display is False
        assert quotas.display is True
        assert app.focused is quotas
        assert "MACHINE │ AGROUTE │ routes (u) · [QUOTAS] │ role filter: all (H)" in str(subject.render())
        assert [str(col.label) for col in quotas.ordered_columns] == [
            "POOL",
            "PLAN",
            "ROLE",
            "STATUS",
            "WIN",
            "%USED",
            "%RSV(nom)",
            "%RSV(eff)",
            "%LEFT",
            "$CAP",
            "$USED",
            "$RSV(nom)",
            "$LIVE",
            "$RSV(eff)",
            "$LEFT",
            "RESETS",
        ]
        # Default "all" orders rows left-to-right by POOL -> ROLE -> WIN (target 5h/7d then host 5h/7d per pool)
        assert [str(r.key.value) for r in quotas.ordered_rows] == [
            "codex:shared:5h:target",
            "codex:shared:7d:target",
            "codex:shared:5h:host",
            "codex:shared:7d:host",
            "claude:shared:5h:target",
            "claude:shared:7d:target",
            "claude:shared:5h:host",
            "claude:shared:7d:host",
            "agy:shared:5h:target",
            "agy:shared:7d:target",
            "agy:shared:5h:host",
            "agy:shared:7d:host",
        ]
        codex_5h_t = [c.plain for c in quotas.get_row("codex:shared:5h:target")]
        codex_5h_h = [c.plain for c in quotas.get_row("codex:shared:5h:host")]
        assert codex_5h_t[:15] == [
            "codex", "—", "target", "OK", "5h", "42%", "10%", "10%", "48%", "—", "—", "—", "—", "—", "—"
        ]
        assert codex_5h_h[:15] == [
            "codex", "—", "host", "OK", "5h", "42%", "10%", "10%", "48%", "—", "—", "—", "—", "—", "—"
        ]
        assert "(Enter for full breakdown)" in str(detail.render())

        await pilot.press("enter")
        await pilot.pause()
        usage_body = app.screen.query_one("#show-body", Static)
        assert "[codex]" in str(usage_body.render())
        assert "42.0%" in str(usage_body.render())
        await pilot.press("q")
        await pilot.pause()
        assert quotas.display is True
        assert app.focused is quotas

        await pilot.press("tab")
        await pilot.pause()
        assert table.display is True
        assert quotas.display is False
        assert app.focused is table

        # Open keys help modal with '?' and close
        await pilot.press("question_mark")
        await pilot.pause()
        keys_body = app.screen.query_one("#show-body", Static)
        assert "show selected route details" in str(keys_body.render())
        assert "toggle routes / quotas view" in str(keys_body.render())
        assert "cycle quota role filter" in str(keys_body.render())
        await pilot.press("enter")
        await pilot.pause()

        # Filter by target agent ('a') -> verify Tab inside modal moves focus without switching view -> type 'agy' -> enter
        await pilot.press("a")
        await pilot.pause()
        filter_input = app.screen.query_one("#filter-query", Input)
        assert filter_input is not None
        await pilot.press("tab")
        await pilot.pause()
        assert table.display is True
        assert quotas.display is False
        filter_input.focus()
        await pilot.pause()
        await pilot.press("a", "g", "y")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert table.row_count == 1
        assert "route-beta0000002" in str(detail.render())

        # Reset agent filter ('a' -> enter on "All agents")
        await pilot.press("a")
        await pilot.pause()
        options = app.screen.query_one("#filter-options", OptionList)
        options.highlighted = 0
        await pilot.press("enter")
        await pilot.pause()
        assert table.row_count == 3


@pytest.mark.asyncio
async def test_tui_handles_snapshot_error_gracefully():
    def failing_factory():
        raise AgRouteError("state store is locked by another project")

    app = build_app(failing_factory, refresh_interval=60.0)
    async with app.run_test(size=(90, 24)) as pilot:
        await settle(app, pilot)
        subject = app.query_one("#route-subject", Static)
        assert "unavailable" in str(subject.render())
        detail = app.query_one("#route-detail", Static)
        assert "state store is locked" in str(detail.render())


def test_dynamic_discovery_and_howhard_correlation(tmp_path):
    # 1. Codex discovery reads visible models by priority without assuming model name prefixes
    codex_dir = tmp_path / "custom-codex"
    codex_dir.mkdir()
    (codex_dir / "models_cache.json").write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": "solaris-next-1",
                        "visibility": "list",
                        "priority": 1,
                        "default_reasoning_level": "medium",
                        "supported_reasoning_levels": [{"effort": "low"}, {"effort": "medium"}, {"effort": "high"}],
                    },
                    {
                        "slug": "codex-auto-review",
                        "visibility": "hide",
                        "priority": 2,
                        "supported_reasoning_levels": [{"effort": "medium"}],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    codex_cands = discover_codex_candidates(codex_home=codex_dir)
    assert [c["model"] for c in codex_cands] == ["solaris-next-1", "solaris-next-1", "solaris-next-1"]

    # 2. Claude discovery selects main section models and reads runtime.family dynamically
    claude_dir = tmp_path / "custom-claude"
    (claude_dir / "cache" / "model-catalog").mkdir(parents=True)
    (claude_dir / "cache" / "model-catalog" / "cat.json").write_text(
        json.dumps(
            {
                "version": 2,
                "catalog": {
                    "config": {
                        "models": [
                            {
                                "id": "claude-nova-6-0",
                                "short_name": "Nova",
                                "section": "main",
                                "runtime": {
                                    "family": "nova",
                                    "effort_levels": ["medium", "high", "xhigh"],
                                    "default_effort": "medium",
                                },
                            },
                            {
                                "id": "claude-opus-4-6",
                                "short_name": "Opus 4.6",
                                "section": "overflow",
                                "runtime": {"family": "opus", "effort_levels": ["high"]},
                            },
                        ]
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    claude_cands = discover_claude_candidates(claude_home=claude_dir)
    assert [c["model"] for c in claude_cands] == ["claude-nova-6-0", "claude-nova-6-0", "claude-nova-6-0"]
    assert all(c["tier"] == "nova" for c in claude_cands)

    # 3. Antigravity `agy models` parser strips ANSI spinners and parses all available models
    raw_agy = (
        "\x1b[?25l⠋ Fetching available models...\r"
        "gemini-4-argon-high       Gemini 4 Argon (High)\n"
        "gemini-3.8-flash-low      Gemini 3.8 Flash (Low)\n"
        "claude-opus-5-5-high      Claude Opus 5.5 (High)\n"
    )
    agy_cands = parse_agy_models_output(raw_agy)
    assert agy_cands == [
        {"model": "gemini-4-argon-high", "effort": "high", "tier": "pro", "supports_effort": True, "display_name": "Gemini 4 Argon (High)"},
        {"model": "gemini-3.8-flash-low", "effort": "low", "tier": "flash", "supports_effort": True, "display_name": "Gemini 3.8 Flash (Low)"},
        {"model": "claude-opus-5-5-high", "effort": "high", "tier": "pro", "supports_effort": True, "display_name": "Claude Opus 5.5 (High)"},
    ]

    # 4. End-to-end correlation between agr plan, howhard decisions, and howhard pending.jsonl
    from conftest import write_howhard_payload_decision

    repo = tmp_path / "repo"
    git_dir = repo / ".git"
    hh_dir = git_dir / "howhard"
    hh_dir.mkdir(parents=True)
    state_dir = git_dir / "agroute"

    dec_1 = "1111111111111111111111111111111111111111111111111111111111111111"
    dec_2 = "2222222222222222222222222222222222222222222222222222222222222222"
    (hh_dir / "decision-events.jsonl").write_text(
        json.dumps({"at_utc": "2026-11-08T18:00:00+00:00", "decision_id": dec_1, "task_type": "task"})
        + "\n"
        + json.dumps({"at_utc": "2026-11-08T19:00:00+00:00", "decision_id": dec_2, "task_type": "task"})
        + "\n",
        encoding="utf-8",
    )
    write_howhard_payload_decision(
        hh_dir,
        dec_1,
        {
            "chosen": {"model": "claude/claude-sonnet-4-6", "effort": "high"},
            "task_type": "specified-implementation",
            "risk_class": "standard",
            "context": {"task_text": "#101 Build feature X\nBody text"},
        },
        created_at="2026-11-08T18:00:00+00:00",
    )
    write_howhard_payload_decision(
        hh_dir,
        dec_2,
        {
            "chosen": {"model": "gpt-5.4", "effort": "high"},
            "task_type": "guarded-landing",
            "risk_class": "standard",
            "context": {"task_text": "#102 Land feature X"},
        },
        created_at="2026-11-08T19:00:00+00:00",
    )
    (hh_dir / "pending.jsonl").write_text(
        json.dumps(
            {
                "id": "run-101",
                "decision_id": dec_1,
                "observed_at": "2026-11-08T18:30:00+00:00",
                "outcome": "loud",
                "model": "claude/claude-sonnet-4-6",
                "effort": "high",
                "task_type": "specified-implementation",
                "risk_class": "standard",
            }
        )
        + "\n"
        + json.dumps(
            {
                "id": "run-101-amended",
                "amends": "run-101",
                "observed_at": "2026-11-08T18:45:00+00:00",
                "outcome": "clean",
                "model": "claude/claude-sonnet-4-6",
                "effort": "high",
                "tokens": 12000,
                "seconds": 45.0,
                "cost_usd": 0.08,
                "note": "Amended to clean after verification.",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    router = Router(project=repo, state_directory=state_dir)
    plan = router.plan(
        "agy",
        {
            "decision_id": dec_1,
            "chosen": {"model": "claude/claude-sonnet-4-6", "effort": "high"},
            "cap_met": True,
            "needs_review": False,
        },
        prompt="#101 Build feature X",
        now="2026-11-08T18:00:05Z",
    )
    snap = router.snapshot(now="2026-11-08T20:00:00Z")
    assert snap["routed_count"] == 0
    assert snap["observed_count"] == 2
    assert len(snap["routes"]) == 2

    r_dec1 = router.show_route(plan["route_id"], now="2026-11-08T20:00:00Z")
    assert r_dec1["status"] == "clean"
    assert r_dec1["label"] == "#101 Build feature X"
    assert r_dec1["tokens"] == 12000

    r_dec2 = router.show_route(dec_2[:10], now="2026-11-08T20:00:00Z")
    assert r_dec2["route_status"] is None
    assert r_dec2["status"] == "unrouted"
    assert r_dec2["target_agent"] == "codex"
    assert r_dec2["label"] == "#102 Land feature X"


@pytest.mark.asyncio
async def test_tui_automatically_probes_and_manual_probe_refreshes():
    calls = []
    def probe(manual):
        calls.append(manual)
    app = build_app(lambda: deepcopy(_make_snapshot()), probe_factory=probe, refresh_interval=60)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(app, pilot)
        assert calls == [False]
        await pilot.press('P')
        await settle(app, pilot)
        assert calls == [False, True]


@pytest.mark.asyncio
async def test_probe_single_flight_cooldown_and_manual_bypass():
    import threading

    entered = threading.Event()
    release = threading.Event()
    calls = []

    def probe(manual):
        calls.append(manual)
        entered.set()
        release.wait(5)
        raise ValueError('offline')

    app = build_app(lambda: deepcopy(_make_snapshot()), probe_factory=probe, refresh_interval=60)
    try:
        async with app.run_test(size=(100, 24)) as pilot:
            assert await asyncio.to_thread(entered.wait, 5)
            await pilot.press('P')
            app.action_refresh()
            await pilot.pause()
            assert calls == [False]
            release.set()
            await settle(app, pilot)
            app.action_refresh()
            await pilot.pause()
            assert calls == [False]
            await pilot.press('P')
            await settle(app, pilot)
            assert calls == [False, True]
    finally:
        release.set()


@pytest.mark.asyncio
async def test_tui_automatic_probe_cooldown_counts_from_end(monkeypatch):
    import threading
    from types import SimpleNamespace
    from agroute import tui as tui_mod

    clock = {"now": 1000.0}
    monkeypatch.setattr(tui_mod, "time", SimpleNamespace(monotonic=lambda: clock["now"]))

    entered = threading.Event()
    release = threading.Event()
    calls = []

    def probe(manual):
        calls.append(manual)
        if len(calls) == 1:
            entered.set()
            release.wait(5)
            clock["now"] += 75.0  # Probe takes longer than 60s.

    app = build_app(lambda: deepcopy(_make_snapshot()), probe_factory=probe, refresh_interval=60)
    try:
        async with app.run_test(size=(100, 24)) as pilot:
            assert await asyncio.to_thread(entered.wait, 5)
            release.set()
            await settle(app, pilot)
            assert calls == [False]
            # 59s after end of the 75s probe: no automatic probe starts.
            clock["now"] += 59.0
            app.action_refresh()
            await settle(app, pilot)
            assert calls == [False]
            # 60s after end: automatic probe starts again.
            clock["now"] += 1.0
            app.action_refresh()
            await settle(app, pilot)
            assert calls == [False, False]
            # Key P still starts one immediately inside the cooldown.
            clock["now"] += 5.0
            await pilot.press("P")
            await settle(app, pilot)
            assert calls == [False, False, True]
    finally:
        release.set()


def test_cli_tui_wires_probe_factory(monkeypatch):
    from agroute import cli

    calls = []
    class FakeRouter:
        config = SimpleNamespace(state_root=None, agents={})
        def __init__(self, *args, **kwargs):
            pass
        def tui_probe(self, manual, *, now):
            calls.append((manual, now))
    def fake_run(snapshot, **kwargs):
        kwargs['probe_factory'](False)
        kwargs['probe_factory'](True)
        return 0
    monkeypatch.setattr(cli, 'Router', FakeRouter)
    monkeypatch.setattr(cli.tui, 'run', fake_run)
    assert cli.main(['tui', '--now', '2026-11-09T12:00:00Z']) == 0
    assert calls == [(False, '2026-11-09T12:00:00Z'), (True, '2026-11-09T12:00:00Z')]


@pytest.mark.asyncio
async def test_tui_shows_estimated_credit_alongside_percentages():
    snap = _make_snapshot()
    snap["agents"]["codex"]["effective_plan"] = "plus-20"
    snap["agents"]["codex"]["credit_calibration"] = {
        "shared": {
            "plan": "plus-20",
            "available_credit_usd": 1.6,
            "session_5h": {
                "pool_group": "shared",
                "calibrated_credit_usd": 20.0,
                "used_pct": 42.0,
                "remaining_credit_usd": 1.6,
                "reserve_credit_usd": 10.0,
            },
            "weekly_7d": {
                "pool_group": "shared",
                "calibrated_credit_usd": 50.0,
                "used_pct": 18.0,
                "remaining_credit_usd": 31.0,
                "reserve_credit_usd": 10.0,
            },
        }
    }
    snap["agents"]["codex"]["models"] = {
        "gpt-6.2-sol": {
            "quota_group": "shared",
            "session_5h": {"used_pct": 42.0},
            "weekly_7d": {"used_pct": 18.0},
            "eligible": True,
            "cost_per_credit": 0.0933,
            "credit_budget": {
                "available_credit_usd": 1.6,
                "session_5h_remaining_credit_usd": 1.6,
                "weekly_7d_remaining_credit_usd": 31.0,
            },
        }
    }
    snap["agents"]["claude"]["effective_plan"] = "max-20x"
    snap["agents"]["claude"]["session_5h"] = {"used_pct": None, "reset_at": None}
    snap["agents"]["claude"]["credit_calibration"] = {
        "shared": {
            "plan": "max-20x",
            "available_credit_usd": 620.0,
            "session_5h": {
                "pool_group": "shared",
                "calibrated_credit_usd": 360.0,
                "used_pct": None,
                "remaining_credit_usd": None,
                "reserve_credit_usd": 10.0,
            },
            "weekly_7d": {
                "pool_group": "shared",
                "calibrated_credit_usd": 900.0,
                "used_pct": 30.0,
                "remaining_credit_usd": 620.0,
                "reserve_credit_usd": 10.0,
            },
        },
        "fable": {
            "plan": "max-20x",
            "available_credit_usd": 200.0,
            "weekly_7d": {
                "pool_group": "fable",
                "calibrated_credit_usd": 300.0,
                "used_pct": 30.0,
                "remaining_credit_usd": 200.0,
                "reserve_credit_usd": 10.0,
            },
        },
    }
    snap["agents"]["agy"]["effective_plan"] = "ultra-200"
    snap["agents"]["agy"]["session_5h"] = {"used_pct": 5.44, "reset_at": "2026-11-09T02:00:00Z"}
    snap["agents"]["agy"]["weekly_7d"] = {"used_pct": 16.73, "reset_at": "2026-11-15T00:00:00Z"}
    snap["agents"]["agy"]["credit_calibration"] = {
        "3p": {
            "plan": "ultra-200",
            "available_credit_usd": 15.0,
            "session_5h": {
                "pool_group": "3p",
                "calibrated_credit_usd": 25.0,
                "used_pct": 0.0,
                "remaining_credit_usd": 15.0,
                "reserve_credit_usd": 10.0,
            },
            "weekly_7d": {
                "pool_group": "3p",
                "calibrated_credit_usd": 50.0,
                "used_pct": 6.25,
                "remaining_credit_usd": 36.875,
                "reserve_credit_usd": 10.0,
            },
        },
        "gemini": {
            "plan": "ultra-200",
            "available_credit_usd": 292.592,
            "session_5h": {
                "pool_group": "gemini",
                "calibrated_credit_usd": 320.0,
                "used_pct": 5.44,
                "remaining_credit_usd": 292.592,
                "reserve_credit_usd": 10.0,
            },
            "weekly_7d": {
                "pool_group": "gemini",
                "calibrated_credit_usd": 1350.0,
                "used_pct": 16.73,
                "remaining_credit_usd": 1114.145,
                "reserve_credit_usd": 10.0,
            },
        },
    }

    app = build_app(lambda: deepcopy(snap), refresh_interval=60.0)
    async with app.run_test(size=(160, 32)) as pilot:
        await settle(app, pilot)

        routes_table = app.query_one("#routes", DataTable)
        quotas_table = app.query_one("#quotas", DataTable)
        assert routes_table.display is True
        assert quotas_table.display is False

        status = str(app.query_one("#route-status", Static).render())
        assert "codex OK · claude OK · agy OK · showing 3/3 routes" in status

        # Switch to QUOTAS view via 'u'
        await pilot.press("u")
        await pilot.pause()
        assert routes_table.display is False
        assert quotas_table.display is True
        assert app.focused is quotas_table

        col_labels = [str(col.label) for col in quotas_table.ordered_columns]
        assert col_labels == [
            "POOL",
            "PLAN",
            "ROLE",
            "STATUS",
            "WIN",
            "%USED",
            "%RSV(nom)",
            "%RSV(eff)",
            "%LEFT",
            "$CAP",
            "$USED",
            "$RSV(nom)",
            "$LIVE",
            "$RSV(eff)",
            "$LEFT",
            "RESETS",
        ]
        # Default role filter "all": rows are ordered left-to-right by POOL -> ROLE -> WIN
        # (within each pool, target 5h/7d rows precede host 5h/7d rows without '*' on POOL).
        ordered_keys = [str(r.key.value) for r in quotas_table.ordered_rows]
        expected_all_keys = [
            "codex:shared:5h:target",
            "codex:shared:7d:target",
            "codex:shared:5h:host",
            "codex:shared:7d:host",
            "claude:shared:5h:target",
            "claude:shared:7d:target",
            "claude:shared:5h:host",
            "claude:shared:7d:host",
            "claude:fable:7d:target",
            "claude:fable:7d:host",
            "agy:gemini:5h:target",
            "agy:gemini:7d:target",
            "agy:gemini:5h:host",
            "agy:gemini:7d:host",
            "agy:3p:5h:target",
            "agy:3p:7d:target",
            "agy:3p:5h:host",
            "agy:3p:7d:host",
        ]
        assert ordered_keys == expected_all_keys
        assert [
            (
                quotas_table.get_row(k)[0].plain,
                quotas_table.get_row(k)[2].plain,
                quotas_table.get_row(k)[4].plain,
            )
            for k in ordered_keys
        ] == [
            ("codex", "target", "5h"),
            ("codex", "target", "7d"),
            ("codex", "host", "5h"),
            ("codex", "host", "7d"),
            ("claude/shared", "target", "5h"),
            ("claude/shared", "target", "7d"),
            ("claude/shared", "host", "5h"),
            ("claude/shared", "host", "7d"),
            ("claude/fable", "target", "7d"),
            ("claude/fable", "host", "7d"),
            ("agy/gemini", "target", "5h"),
            ("agy/gemini", "target", "7d"),
            ("agy/gemini", "host", "5h"),
            ("agy/gemini", "host", "7d"),
            ("agy/3p", "target", "5h"),
            ("agy/3p", "target", "7d"),
            ("agy/3p", "host", "5h"),
            ("agy/3p", "host", "7d"),
        ]
        row_5h = quotas_table.get_row("codex:shared:5h:target")
        row_7d = quotas_table.get_row("codex:shared:7d:target")
        assert [c.plain for c in row_5h[:5]] == ["codex", "plus-20", "target", "OK", "5h"]
        assert [c.plain for c in row_7d[:5]] == ["codex", "plus-20", "target", "OK", "7d"]
        assert row_5h[3].style == "bold green"
        # 5h: 42% used, 10% nom rsv, $10/$20 = 50% eff rsv -> 8% left, $8.40 used, $10 nom, $10 eff, $1.60 left
        assert [c.plain for c in row_5h[5:15]] == [
            "42%", "10%", "50%", "8%", "$20", "$8.40", "$10", "—", "$10", "$1.60"
        ]
        assert [c.plain for c in row_7d[5:15]] == [
            "18%", "5%", "20%", "62%", "$50", "$9", "$10", "—", "$10", "$31"
        ]

        claude_shared_7d = quotas_table.get_row("claude:shared:7d:target")
        claude_fable_7d = quotas_table.get_row("claude:fable:7d:target")
        assert claude_shared_7d[0].plain == "claude/shared" and claude_shared_7d[1].plain == "max-20x" and claude_shared_7d[14].plain == "$585"
        assert claude_fable_7d[0].plain == "claude/fable" and claude_fable_7d[14].plain == "$195"

        agy_gem_5h_t = quotas_table.get_row("agy:gemini:5h:target")
        agy_gem_5h_h = quotas_table.get_row("agy:gemini:5h:host")
        agy_3p_5h_h = quotas_table.get_row("agy:3p:5h:host")
        assert agy_gem_5h_t[0].plain == "agy/gemini" and agy_gem_5h_t[2].plain == "target"
        assert agy_gem_5h_h[0].plain == "agy/gemini" and agy_gem_5h_h[2].plain == "host"
        assert agy_3p_5h_h[0].plain == "agy/3p" and agy_3p_5h_h[2].plain == "host"

        # Detail pane shows 6-line summary for highlighted codex pool row with [pool_name · role]
        detail_codex = str(app.query_one("#route-detail", Static).render())
        assert len(detail_codex.splitlines()) == 6
        assert "codex [shared · target] · plan: plus-20" in detail_codex and "status: OK" in detail_codex
        assert "target_eligible: True" in detail_codex
        assert "host_native_eligible: True" in detail_codex
        assert "reserves (5h target): nominal 10% / $10.00 -> effective 50% / $10.00" in detail_codex
        assert "5h session: 42%" in detail_codex and "reset:" in detail_codex
        assert "7d weekly:  18%" in detail_codex and "reset:" in detail_codex
        assert "models (shared): 1/1 eligible" in detail_codex and "(Enter for full breakdown)" in detail_codex

        # Moving cursor down to row 4 (claude:shared:5h:target) updates #route-detail to the highlighted pool
        quotas_table.move_cursor(row=4)
        await pilot.pause()
        detail_claude = str(app.query_one("#route-detail", Static).render())
        assert "claude/shared [shared · target] · plan: max-20x" in detail_claude

        # Pressing 'H' cycles role filter across all -> target -> host -> agy -> claude -> codex -> all
        expected_cycles = [
            (
                "target",
                [
                    "codex:shared:5h:target",
                    "codex:shared:7d:target",
                    "claude:shared:5h:target",
                    "claude:shared:7d:target",
                    "claude:fable:7d:target",
                    "agy:gemini:5h:target",
                    "agy:gemini:7d:target",
                    "agy:3p:5h:target",
                    "agy:3p:7d:target",
                ],
            ),
            (
                "host",
                [
                    "codex:shared:5h:host",
                    "codex:shared:7d:host",
                    "claude:shared:5h:host",
                    "claude:shared:7d:host",
                    "claude:fable:7d:host",
                    "agy:gemini:5h:host",
                    "agy:gemini:7d:host",
                    "agy:3p:5h:host",
                    "agy:3p:7d:host",
                ],
            ),
            (
                "agy",
                [
                    "codex:shared:5h:target",
                    "codex:shared:7d:target",
                    "claude:shared:5h:target",
                    "claude:shared:7d:target",
                    "claude:fable:7d:target",
                    "agy:gemini:5h:host",
                    "agy:gemini:7d:host",
                    "agy:3p:5h:host",
                    "agy:3p:7d:host",
                ],
            ),
            (
                "claude",
                [
                    "codex:shared:5h:target",
                    "codex:shared:7d:target",
                    "claude:shared:5h:host",
                    "claude:shared:7d:host",
                    "claude:fable:7d:host",
                    "agy:gemini:5h:target",
                    "agy:gemini:7d:target",
                    "agy:3p:5h:target",
                    "agy:3p:7d:target",
                ],
            ),
            (
                "codex",
                [
                    "codex:shared:5h:host",
                    "codex:shared:7d:host",
                    "claude:shared:5h:target",
                    "claude:shared:7d:target",
                    "claude:fable:7d:target",
                    "agy:gemini:5h:target",
                    "agy:gemini:7d:target",
                    "agy:3p:5h:target",
                    "agy:3p:7d:target",
                ],
            ),
            ("all", expected_all_keys),
        ]
        for expected_role_filter, expected_keys in expected_cycles:
            await pilot.press("H")
            await pilot.pause()
            subj = str(app.query_one("#route-subject", Static).render())
            assert f"role filter: {expected_role_filter} (H)" in subj
            keys_now = [str(r.key.value) for r in quotas_table.ordered_rows]
            assert keys_now == expected_keys

        # Pressing Enter in #quotas opens the full Agent Usage & Eligibility modal
        await pilot.press("enter")
        await pilot.pause()
        usage_body = str(app.screen.query_one("#show-body", Static).render())
        # Agent top-level 5h/7d lines include estimated credit used/ceiling/left/reserve.
        assert "5h session used: 42.0% (~$8.40/$20.00 credit, ~$1.60 left, $10.00 reserve)" in usage_body
        assert "7d weekly used:  18.0% (~$9.00/$50.00 credit, ~$31.00 left, $10.00 reserve)" in usage_body
        assert "5h session used: —% (est. ceiling ~$360.00 credit, $10.00 reserve)" in usage_body
        assert "5h session used: 5.44% (~$17.41/$320.00 credit, ~$292.59 left, $10.00 reserve)" in usage_body
        # Multi-pool summaries show all calibrated pools (including claude fable and agy 3p/gemini).
        assert "Estimated credit pools (plan: max-20x):" in usage_body
        assert "fable: available=~$200.00 credit" in usage_body
        assert "Estimated credit pools (plan: ultra-200):" in usage_body
        assert "3p: available=~$15.00 credit" in usage_body
        assert "gemini: available=~$292.59 credit" in usage_body
        # Per-model quota shows estimated remaining credit alongside 5h and 7d percentages.
        assert "codex/gpt-6.2-sol [shared]: 5h=42.0% (~$1.60 left) 7d=18.0% (~$31.00 left)" in usage_body
        await pilot.press("q")
        await pilot.pause()
        assert quotas_table.display is True
        assert app.focused is quotas_table

        # Pressing 'u' again returns to ROUTES view
        await pilot.press("u")
        await pilot.pause()
        assert routes_table.display is True
        assert quotas_table.display is False
        assert app.focused is routes_table


@pytest.mark.asyncio
async def test_tui_manual_probe_updates_codex_plus_to_pro_100(tmp_path):
    config = tmp_path / "agroute.toml"
    config.write_text(
        '[agents.codex]\nusage_probe_cmd = ["cat", "codex-usage.json"]\n'
        '[agents.claude]\nenabled = false\n'
        '[agents.agy]\nenabled = false\n',
        encoding="utf-8",
    )
    report = tmp_path / "codex-usage.json"

    def write_report(plan_type):
        limits = {
            "planType": plan_type,
            "primary": {"usedPercent": 25, "windowDurationMins": 300},
            "secondary": {"usedPercent": 40, "windowDurationMins": 10080},
        }
        response = {
            "id": 2,
            "result": {"rateLimits": limits, "rateLimitsByLimitId": {"codex": limits}},
        }
        report.write_text(json.dumps(response), encoding="utf-8")

    router = trusted_router(config, state_directory=tmp_path / "state", include_user_config=False)
    write_report("plus")
    router.usage_probe("codex", now="2026-11-23T17:00:00Z")

    now = "2026-11-23T17:01:00Z"
    app = build_app(
        lambda: router.snapshot(all_repos=False, now=now),
        probe_factory=lambda manual: router.tui_probe(manual, now=now),
        refresh_interval=60.0,
    )
    async with app.run_test(size=(150, 30)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.press("u")
        quotas = app.query_one("#quotas", DataTable)
        assert quotas.get_row("codex:shared:5h:target")[1].plain == "plus-20"

        write_report("prolite")
        await pilot.press("P")
        await app.workers.wait_for_complete()
        await app.workers.wait_for_complete()
        codex = router.usage_show("codex", now=now)["agents"]["codex"]
        assert codex["probe"]["succeeded_at"] == now
        assert quotas.get_row("codex:shared:5h:target")[1].plain == "pro-100"
        assert quotas.get_row("codex:shared:7d:target")[1].plain == "pro-100"
        assert codex["detected_plan"] == codex["effective_plan"] == "pro-100"
        assert codex["monthly_cost_usd"] == 100.0
        assert quotas.get_row("codex:shared:5h:target")[9].plain == "$100"
        assert quotas.get_row("codex:shared:7d:target")[9].plain == "$250"


@pytest.mark.asyncio
async def test_tui_end_to_end_router_snapshot_renders_calibrated_credit(tmp_path):
    cfg = tmp_path / "agroute.toml"
    cfg.write_text(
        """
[agents.codex]
plan = "plus-20"
min_remaining_credit_usd = 5.0

[[agents.codex.cli_candidates]]
model = "gpt-6.2-sol"
effort = "high"
""",
        encoding="utf-8",
    )
    router = Router(cfg, project=tmp_path, state_directory=tmp_path / "state", include_user_config=False)
    router.usage_set(
        "codex",
        session_used_pct=25.0,
        weekly_used_pct=40.0,
        now="2026-11-20T12:00:00Z",
    )

    app = build_app(lambda: router.snapshot(all_repos=False, now="2026-11-20T12:00:00Z"), refresh_interval=60.0)
    async with app.run_test(size=(150, 30)) as pilot:
        await settle(app, pilot)
        await pilot.press("u")
        await pilot.pause()
        quotas_table = app.query_one("#quotas", DataTable)
        assert quotas_table.display is True
        # plus-20 defaults: 5h=$20 (25% used -> $5 used, $5 nom/$5 eff rsv, $10 left), 7d=$50 (40% used -> $20 used, $5 nom/$5 eff rsv, $25 left)
        row_5h = [c.plain for c in quotas_table.get_row("codex:shared:5h:target")]
        row_7d = [c.plain for c in quotas_table.get_row("codex:shared:7d:target")]
        assert row_5h[:5] == ["codex", "plus-20", "target", "OK", "5h"]
        assert row_5h[5:15] == ["25%", "10%", "25%", "50%", "$20", "$5", "$5", "—", "$5", "$10"]
        assert row_7d[:5] == ["codex", "plus-20", "target", "OK", "7d"]
        assert row_7d[5:15] == ["40%", "5%", "10%", "50%", "$50", "$20", "$5", "—", "$5", "$25"]

        await pilot.press("enter")
        await pilot.pause()
        usage_body = str(app.screen.query_one("#show-body", Static).render())
        assert "5h session used: 25.0% (~$5.00/$20.00 credit, ~$10.00 left, $5.00 reserve)" in usage_body
        assert "7d weekly used:  40.0% (~$20.00/$50.00 credit, ~$25.00 left, $5.00 reserve)" in usage_body
        assert "Estimated credit pools (plan: plus-20):" in usage_body
        assert "codex/gpt-6.2-sol [shared]: 5h=25.0% (~$10.00 left) 7d=40.0% (~$25.00 left)" in usage_body


@pytest.mark.asyncio
async def test_tui_calibration_for_view_aligns_target_and_host_percentage_reserves(tmp_path):
    """Worked example (#115): _calibration_for_view aligns target (base) and host (base + host) with $RSV(eff) and $LEFT."""
    from agroute.tui import _calibration_for_view

    # 1. Partial snapshot without `host_credit_calibration`: both is_host=False and is_host=True
    #    reconcile `pct_rsv_nom` (5% on target -> $45, 10% on host -> $90) against `quota_limits`.
    partial_info = {
        "enabled": True,
        "effective_plan": "max-20x",
        "weekly_7d": {"used_pct": 92.0, "reset_at": "2026-11-27T05:00:00Z"},
        "quota_limits": {
            "max_session_used_pct": 95.0,
            "max_weekly_used_pct": 95.0,
            "max_tier_used_pct": 95.0,
            "host_reserve_pct": 5.0,
            "min_remaining_credit_usd": 10.0,
            "host_reserve_credit_usd": 25.0,
        },
        "credit_calibration": {
            "shared": {
                "plan": "max-20x",
                "available_credit_usd": 62.0,
                "weekly_7d": {
                    "pool_group": "shared",
                    "calibrated_credit_usd": 900.0,
                    "used_pct": 92.0,
                    "remaining_credit_usd": 62.0,
                    "reserve_credit_usd": 10.0,
                },
            }
        },
    }
    cal_target = _calibration_for_view(partial_info, is_host=False)
    cal_host = _calibration_for_view(partial_info, is_host=True)
    assert cal_target["shared"]["weekly_7d"]["reserve_credit_usd"] == 45.0
    assert cal_target["shared"]["weekly_7d"]["remaining_credit_usd"] == 27.0
    assert cal_target["shared"]["available_credit_usd"] == 27.0
    assert cal_host["shared"]["weekly_7d"]["reserve_credit_usd"] == 90.0
    assert cal_host["shared"]["weekly_7d"]["remaining_credit_usd"] == 0.0
    assert cal_host["shared"]["available_credit_usd"] == 0.0

    # 2. End-to-end Router.snapshot() renders matching $RSV(eff), $LEFT, STATUS, and #route-detail
    #    for target ($45 reserve -> $27 left, OK) vs host ($90 reserve -> $0 left, BLOCKED).
    cfg = tmp_path / "agroute.toml"
    cfg.write_text(
        """
[agents.claude]
plan = "max-20x"
max_session_used_pct = 95.0
max_weekly_used_pct = 95.0
host_reserve_pct = 5.0
min_remaining_credit_usd = 10.0
host_reserve_credit_usd = 25.0
cli_candidates = [{ model = "claude-sonnet-4-6", effort = "high" }]
native_candidates = [{ model = "claude-sonnet-4-6", effort = "high" }]
""",
        encoding="utf-8",
    )
    router = Router(cfg, project=tmp_path, state_directory=tmp_path / "state", include_user_config=False)
    router.usage_set(
        "claude",
        session_used_pct=10.0,
        weekly_used_pct=92.0,
        now="2026-11-22T06:00:00Z",
    )
    app = build_app(lambda: router.snapshot(all_repos=False, now="2026-11-22T06:00:30Z"), refresh_interval=60.0)
    async with app.run_test(size=(160, 34)) as pilot:
        await settle(app, pilot)
        await pilot.press("u")
        await pilot.pause()
        quotas_table = app.query_one("#quotas", DataTable)
        all_keys = [str(r.key.value) for r in quotas_table.ordered_rows]

        row_t = [c.plain for c in quotas_table.get_row("claude:shared:7d:target")]
        row_h = [c.plain for c in quotas_table.get_row("claude:shared:7d:host")]
        assert row_t[:15] == [
            "claude/shared", "max-20x", "target", "OK", "7d",
            "92%", "5%", "5%", "3%",
            "$900", "$828", "$10", "—", "$45", "$27",
        ]
        assert row_h[:15] == [
            "claude/shared", "max-20x", "host", "BLOCKED", "7d",
            "92%", "10%", "10%", "0%",
            "$900", "$828", "$35", "—", "$90", "$0",
        ]

        quotas_table.move_cursor(row=all_keys.index("claude:shared:7d:target"))
        await pilot.pause()
        detail_t = str(app.query_one("#route-detail", Static).render())
        assert "reserves (7d target): nominal 5% / $10.00 -> effective 5% / $45.00" in detail_t
        assert "7d weekly:  92% (~$828.00/$900.00 credit, ~$27.00 left, $45.00 reserve)" in detail_t

        quotas_table.move_cursor(row=all_keys.index("claude:shared:7d:host"))
        await pilot.pause()
        detail_h = str(app.query_one("#route-detail", Static).render())
        assert "reserves (7d host): nominal 10% (5%+5% host) / $35.00 ($10.00+$25.00 host) -> effective 10% / $90.00" in detail_h
        assert "7d weekly:  92% (~$828.00/$900.00 credit, ~$0.00 left, $90.00 reserve)" in detail_h


def _live_reserve_snapshot(*, live_usd: float) -> dict:
    return {
        "agents": {
            "codex": {
                "enabled": True,
                "plan": "plus-20",
                "quota_limits": {
                    "max_session_used_pct": 90.0,
                    "max_weekly_used_pct": 90.0,
                    "min_remaining_credit_usd": 5.0,
                },
                "session_5h": {"used_pct": 20.0, "reset_at": "2026-11-09T01:00:00Z"},
                "credit_calibration": {
                    "shared": {
                        "session_5h": {
                            "calibrated_credit_usd": 100.0,
                            "used_pct": 20.0,
                            "reserved_credit_usd": live_usd,
                        },
                    },
                },
            },
        },
    }


def test_quota_rows_split_live_reservations_and_include_them_in_effective_percentage():
    """Issue #123: a $3 live reservation on a $100 cap with a dominant 10% cutoff reserve
    must raise %RSV(eff) to 13% (= $RSV(eff) / $CAP) and appear only in the $LIVE column."""
    from agroute.tui import _build_quota_rows, _moment, _quota_detail_text

    rows = _build_quota_rows(
        _live_reserve_snapshot(live_usd=3.0), role_filter="target", now=_moment("2026-11-08T21:00:00Z")
    )
    row = next(r for r in rows if r["key"] == "codex:shared:5h:target")
    assert row["credit_cap"] == "$100"
    assert row["pct_used"] == "20%"
    assert row["credit_used"] == "$20"
    assert row["pct_rsv_nom"] == "10%"
    assert row["credit_rsv_nom"] == "$5"
    assert row["credit_live"] == "$3"
    assert row["credit_rsv_eff"] == "$13"
    assert row["pct_rsv_eff"] == "13%"
    assert row["pct_left"] == "67%"
    assert row["credit_left"] == "$67"
    detail = _quota_detail_text(row)
    assert "reserves (5h target): nominal 10% / $5.00 · live $3.00 -> effective 13% / $13.00" in detail

    idle = next(
        r
        for r in _build_quota_rows(
            _live_reserve_snapshot(live_usd=0.0), role_filter="target", now=_moment("2026-11-08T21:00:00Z")
        )
        if r["key"] == "codex:shared:5h:target"
    )
    assert idle["credit_live"] == "—"
    assert (idle["credit_rsv_nom"], idle["credit_rsv_eff"], idle["pct_rsv_eff"]) == ("$5", "$10", "10%")
    assert (idle["pct_left"], idle["credit_left"]) == ("70%", "$70")
    assert "reserves (5h target): nominal 10% / $5.00 -> effective 10% / $10.00" in _quota_detail_text(idle)


def _strip_detail_fields(snapshot: dict) -> dict:
    trimmed = deepcopy(snapshot)
    for row in trimmed["routes"]:
        for field in DETAIL_FIELDS:
            row.pop(field, None)
    return trimmed


@pytest.mark.asyncio
async def test_detail_timer_callback_succeeds_while_modal_is_open(monkeypatch):
    """Issue #303: _load_detail firing while a modal is pushed must query the main screen, never the modal."""
    full_snapshot = _make_snapshot()
    lazy_snapshot = _strip_detail_fields(full_snapshot)
    full_by_id = {row["route_id"]: deepcopy(row) for row in full_snapshot["routes"]}
    loaded: list[str] = []

    def load_detail(row: dict) -> dict:
        loaded.append(row["route_id"])
        return deepcopy(full_by_id[row["route_id"]])

    monkeypatch.setattr(tui_mod, "DETAIL_REST_SECONDS", 60.0)
    app = build_app(
        lambda: deepcopy(lazy_snapshot),
        detail_loader=load_detail,
        refresh_interval=60.0,
    )
    async with app.run_test(size=(150, 32)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()
        main_screen = app.screen_stack[0]
        assert "invocation: loading …" in str(main_screen.query_one("#route-detail", Static).render())
        assert app._detail_timer is not None

        # Push FilterPicker modal on top of the main screen and ensure queries resolve against
        # screen_stack[0] rather than falling back to the top modal screen.
        await pilot.press("p")
        await pilot.pause()
        assert len(app.screen_stack) == 2
        assert app.screen is not main_screen
        monkeypatch.setattr(app, "_compose_screen", None)

        app._load_detail("route-alpha000001")
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert loaded == ["route-alpha000001"]
        assert len(app.screen_stack) == 2
        assert "cli_command claude -p --model claude-opus-5-5" in str(
            main_screen.query_one("#route-detail", Static).render()
        )

        # Dismiss FilterPicker and confirm the main screen retains the loaded detail.
        await pilot.press("escape")
        await pilot.pause()
        assert len(app.screen_stack) == 1
        assert "cli_command claude -p --model claude-opus-5-5" in str(
            main_screen.query_one("#route-detail", Static).render()
        )


@pytest.mark.asyncio
async def test_background_snapshot_error_and_resize_update_main_screen_while_modal_is_open(monkeypatch):
    """Issue #303: _apply_snapshot, _read_failed, and on_resize must update screen_stack[0] cleanly while a modal is open."""
    snap = _make_snapshot()
    app = build_app(lambda: deepcopy(snap), refresh_interval=60.0)
    async with app.run_test(size=(150, 32)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()
        main_screen = app.screen_stack[0]

        await pilot.press("question_mark")
        await pilot.pause()
        assert len(app.screen_stack) == 2
        assert app.screen is not main_screen
        monkeypatch.setattr(app, "_compose_screen", None)

        updated = deepcopy(snap)
        updated["routes"][0]["label"] = "Updated while modal open"
        app._apply_snapshot(updated)
        await pilot.pause()
        routes_table = main_screen.query_one("#routes", DataTable)
        assert routes_table.get_row("route-alpha000001")[7].plain == "Updated while modal open"

        app.on_resize(Resize(Size(120, 30), Size(120, 30)))
        await pilot.pause()
        assert "Updated while modal open" in str(main_screen.query_one("#route-detail", Static).render())

        app._read_failed(AgRouteError("transient store error"))
        await pilot.pause()
        assert "unavailable" in str(main_screen.query_one("#route-subject", Static).render())
        assert "transient store error" in str(main_screen.query_one("#route-status", Static).render())

        # Modal remains open and intact until dismissed.
        assert len(app.screen_stack) == 2
        assert str(app.screen.query_one("#show-title", Label).render()) == "Keys"
        await pilot.press("escape")
        await pilot.pause()
        assert len(app.screen_stack) == 1


@pytest.mark.asyncio
async def test_teardown_and_unmounted_main_screen_stop_detail_timer_and_skip_callbacks(monkeypatch):
    """Issue #303: on_unmount stops _detail_timer, and unmounted/stopping callbacks exit cleanly without NoMatches."""
    full_snapshot = _make_snapshot()
    lazy_snapshot = _strip_detail_fields(full_snapshot)
    loaded: list[str] = []

    def load_detail(row: dict) -> dict:
        loaded.append(row["route_id"])
        return deepcopy(row)

    monkeypatch.setattr(tui_mod, "DETAIL_REST_SECONDS", 60.0)

    # 1. Mid-teardown: main-screen widgets removed while app is still running.
    app = build_app(
        lambda: deepcopy(lazy_snapshot),
        detail_loader=load_detail,
        history_factory=lambda: deepcopy(lazy_snapshot),
        refresh_interval=60.0,
    )
    async with app.run_test(size=(150, 32)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()
        main_screen = app.screen_stack[0]
        assert app._detail_timer is not None

        await main_screen.query_one("#routes", DataTable).remove()
        app._load_detail("route-alpha000001")
        app._apply_snapshot(deepcopy(lazy_snapshot))
        app.on_resize(Resize(Size(120, 30), Size(120, 30)))
        app._render_resized_table()
        await main_screen.query_one("#route-subject", Static).remove()
        await main_screen.query_one("#route-status", Static).remove()
        await main_screen.query_one("#route-rule", Static).remove()
        await main_screen.query_one("#route-detail", Static).remove()
        app._read_failed(AgRouteError("late error"))
        app.on_resize(Resize(Size(110, 28), Size(110, 28)))
        await app.workers.wait_for_complete()
        assert loaded == []

    # 2. Direct on_unmount stops and clears an active _detail_timer.
    app_unmount = build_app(
        lambda: deepcopy(lazy_snapshot),
        detail_loader=load_detail,
        refresh_interval=60.0,
    )
    async with app_unmount.run_test(size=(150, 32)) as pilot:
        await app_unmount.workers.wait_for_complete()
        await pilot.pause()
        timer = app_unmount._detail_timer
        assert timer is not None
        assert timer._task is not None
        app_unmount.on_unmount()
        assert app_unmount._detail_timer is None
        assert timer._task is None

    # 3. Post-shutdown: run_test() teardown clears _detail_timer via on_unmount and late callbacks bail cleanly.
    app_after = build_app(
        lambda: deepcopy(lazy_snapshot),
        detail_loader=load_detail,
        history_factory=lambda: deepcopy(lazy_snapshot),
        refresh_interval=60.0,
    )
    async with app_after.run_test(size=(150, 32)) as pilot:
        await app_after.workers.wait_for_complete()
        await pilot.pause()
        timer_after = app_after._detail_timer
        assert timer_after is not None
        assert timer_after._task is not None

    assert not app_after.is_running
    assert app_after._detail_timer is None
    assert timer_after._task is None
    app_after._load_detail("route-alpha000001")
    app_after._apply_snapshot(deepcopy(lazy_snapshot))
    app_after._read_failed(AgRouteError("after exit"))
    app_after.on_resize(Resize(Size(120, 30), Size(120, 30)))
    app_after._render_resized_table()
    await app_after._read_history()
    assert loaded == []


def _drawn_lines(widget) -> list[str]:
    strips = widget.render_lines(Region(0, 0, widget.outer_size.width, widget.outer_size.height))
    return ["".join(segment.text for segment in strip) for strip in strips]


def _row_slices(table: DataTable, line: str) -> dict[str, str]:
    pos = 0
    cells: dict[str, str] = {}
    for col in table.ordered_columns:
        width = col.get_render_width(table)
        cells[str(col.label)] = line[pos : pos + width].strip()
        pos += width
    return cells


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "size,extra_rows",
    [
        ((80, 24), 0),
        ((80, 16), 8),
        ((88, 24), 0),
        ((92, 24), 0),
        ((92, 16), 8),
        ((100, 24), 0),
        ((200, 24), 0),
        ((55, 24), 0),
    ],
)
async def test_route_table_keeps_headers_and_short_columns_whole(size, extra_rows):
    snap = _make_snapshot()
    snap["captured_at"] = "2026-11-08T21:00:00Z"
    snap["routes"][0].update(
        state="interrupted",
        needs_review=True,
        outcome="interrupted",
        outcome_source="mismatched_receipt",
        execution_mode="cli",
        repository="/repos/very-long-repository-name",
        host_agent="claude",
        target_agent="codex",
        model="claude-opus-5-5",
        effort="medium",
        label="Long task label that only fits on wide screens",
        created_at="2026-11-08T20:00:01Z",
    )
    snap["routes"][1].update(
        state="called_off",
        cap_met=True,
        needs_review=False,
        outcome="cancelled",
        execution_mode="native",
        repository="agroute",
        host_agent="codex",
        target_agent="codex",
        model="gemini-4-argon-high",
        effort="xhigh",
        label="Review example API contract",
        created_at="2026-11-07T21:01:00Z",
    )
    snap["routes"][2].update(
        state="cancelled",
        cap_met=True,
        needs_review=False,
        outcome="cancelled",
        outcome_source="matched_receipt",
        contradictions=[],
        execution_mode="cli",
        repository="repo-x",
        host_agent="agy",
        target_agent="claude",
        model="gpt-6.1-terra",
        effort="standard",
        label="#11 Document TUI keybindings",
        created_at="2025-11-09T21:00:00Z",
    )
    conflict_row = deepcopy(snap["routes"][2])
    conflict_row.update(
        route_id="route-conflict-001",
        state=None,
        outcome="interrupted",
        outcome_source="mismatched_receipt",
        contradictions=["cancelled_and_graded"],
        effort="high",
        created_at="2023-07-27T21:00:00Z",
    )
    snap["routes"].append(conflict_row)
    epoch_row = deepcopy(snap["routes"][2])
    epoch_row.update(
        route_id="route-epoch-001",
        state="finished",
        outcome="clean",
        effort="low",
        created_at="1970-01-01T00:00:00Z",
    )
    snap["routes"].append(epoch_row)
    for idx in range(extra_rows):
        row = deepcopy(snap["routes"][0])
        row["route_id"] = f"route-extra-{idx:04d}"
        row["created_at"] = "2026-11-08T20:59:01Z"
        snap["routes"].append(row)

    app = build_app(lambda: deepcopy(snap), refresh_interval=60.0)
    async with app.run_test(size=size) as pilot:
        await settle(app, pilot)
        table = app.query_one("#routes", DataTable)
        assert table.virtual_size.width <= table.scrollable_content_region.width
        assert table.max_scroll_x == 0

        avail = table.scrollable_content_region.width
        compact_age = avail < 92
        expected_rows = [
            ("interrupted*", "interrupted!", "medium", "59m" if compact_age else "59m59s"),
            ("called off", "cancelled", "xhigh", "23h" if compact_age else "23h59m"),
            ("cancelled", "cancelled", "std", "364d" if compact_age else "364d00h"),
            ("conflict", "interrupted!?", "high", "1200d"),
            ("finished", "clean", "low", "56y"),
            *[("interrupted*", "interrupted!", "medium", "59s")] * extra_rows,
        ]

        col_labels = [str(col.label) for col in table.ordered_columns]
        assert {"STATE", "MODEL", "AGE"} <= set(col_labels)
        if size[0] >= 80:
            assert {"STATE", "OUTCOME", "REPO", "AGENT", "MODEL", "EFFORT", "LABEL", "AGE"} <= set(col_labels)
        if avail >= 92:
            assert "MODE" in col_labels
            assert next(c.width for c in table.ordered_columns if str(c.label) == "MODEL") >= 10
        else:
            assert "MODE" not in col_labels

        lines = _drawn_lines(table)
        assert lines[0].split() == col_labels

        visible_count = min(len(expected_rows), len(lines) - 1)
        assert visible_count >= 3
        for idx in range(visible_count):
            cells = _row_slices(table, lines[idx + 1])
            exp_state, exp_outcome, exp_effort, exp_age = expected_rows[idx]
            assert cells["STATE"] == exp_state and "…" not in cells["STATE"]
            assert cells["AGE"] == exp_age and "…" not in cells["AGE"]
            if "OUTCOME" in cells:
                assert cells["OUTCOME"] == exp_outcome and "…" not in cells["OUTCOME"]
            if "EFFORT" in cells:
                assert cells["EFFORT"] == exp_effort and "…" not in cells["EFFORT"]
            for col_name, text in cells.items():
                if col_name not in ("REPO", "AGENT", "MODEL", "LABEL"):
                    assert "…" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [(80, 20), (80, 32), (100, 20), (110, 20), (125, 20), (140, 20), (200, 20)])
async def test_quota_table_keeps_headers_and_cells_whole_at_80_and_100_columns(size):
    snap = _make_snapshot()
    snap["agents"]["codex"].update(
        effective_plan="plus-20",
        session_5h={"used_pct": 42.0, "reset_at": "2026-11-09T01:00:00Z"},
        weekly_7d={"used_pct": 18.0, "reset_at": "2026-11-15T00:00:00Z"},
        credit_calibration={
            "shared": {
                "plan": "plus-20",
                "available_credit_usd": 1.6,
                "session_5h": {
                    "pool_group": "shared",
                    "calibrated_credit_usd": 20.0,
                    "used_pct": 42.0,
                    "remaining_credit_usd": 1.6,
                    "reserve_credit_usd": 10.0,
                },
                "weekly_7d": {
                    "pool_group": "shared",
                    "calibrated_credit_usd": 50.0,
                    "used_pct": 18.0,
                    "remaining_credit_usd": 31.0,
                    "reserve_credit_usd": 10.0,
                },
            }
        },
    )
    snap["agents"]["claude"].update(
        effective_plan="max-20x",
        quota_limits={"exclude_quota_groups": ["fable"]},
        credit_calibration={
            "shared": {
                "plan": "max-20x",
                "available_credit_usd": 620.0,
                "session_5h": {"pool_group": "shared", "calibrated_credit_usd": 360.0, "used_pct": 15.0},
                "weekly_7d": {"pool_group": "shared", "calibrated_credit_usd": 900.0, "used_pct": 30.0},
            },
            "fable": {
                "plan": "max-20x",
                "available_credit_usd": 200.0,
                "weekly_7d": {"pool_group": "fable", "calibrated_credit_usd": 300.0, "used_pct": 30.0},
            },
        },
    )
    snap["agents"]["agy"].update(
        effective_plan="ultra-200",
        session_5h={"used_pct": 5.44, "reset_at": "2026-11-09T20:59:00Z"},
        weekly_7d={"used_pct": 16.73, "reset_at": "2026-11-15T00:00:00Z"},
        credit_calibration={
            "gemini": {
                "plan": "ultra-200",
                "available_credit_usd": 292.59,
                "session_5h": {"pool_group": "gemini", "calibrated_credit_usd": 320.0, "used_pct": 5.44, "reserved_credit_usd": 3.0},
                "weekly_7d": {"pool_group": "gemini", "calibrated_credit_usd": 1350.0, "used_pct": 16.73},
            }
        },
    )

    app = build_app(lambda: deepcopy(snap), refresh_interval=60.0)
    async with app.run_test(size=size) as pilot:
        await settle(app, pilot)
        await pilot.press("u")
        await pilot.pause()

        quotas = app.query_one("#quotas", DataTable)
        assert quotas.virtual_size.width <= quotas.scrollable_content_region.width
        assert quotas.max_scroll_x == 0

        col_labels = [str(col.label) for col in quotas.ordered_columns]
        assert {"POOL", "ROLE", "STATUS", "WIN", "%USED", "%LEFT"} <= set(col_labels)
        if size[0] == 200:
            assert len(col_labels) == 16

        lines = _drawn_lines(quotas)
        assert lines[0].split() == col_labels

        visible_rows = min(quotas.row_count, len(lines) - 1)
        assert visible_rows >= 4
        for idx, row_key in enumerate(r.key for r in quotas.ordered_rows[:visible_rows]):
            cells = _row_slices(quotas, lines[idx + 1])
            expected_cells = [c.plain for c in quotas.get_row(row_key)]
            assert len(cells) == len(expected_cells)
            for label, expected_val in zip(col_labels, expected_cells):
                assert cells[label] == expected_val and "…" not in cells[label]

        # Every omitted value for the selected row stays reachable in #route-detail.
        quotas.move_cursor(row=0)
        await pilot.pause()
        detail = str(app.query_one("#route-detail", Static).render())
        assert "plan: plus-20" in detail
        assert "nominal 10% / $10.00 -> effective 50% / $10.00" in detail
        assert "~$8.40/$20.00 credit, ~$1.60 left" in detail
        assert "reset: 2026-11-09T01:00:00Z (4h 00m)" in detail
        assert "left (5h): 8% / $1.60" in detail


@pytest.mark.asyncio
@pytest.mark.parametrize("extra_rows", [0, 8])
async def test_route_table_strips_maker_prefix_so_models_stay_distinct_at_80_columns(extra_rows):
    snap = _make_snapshot()
    snap["routes"] = []
    models = [
        ("r-opus", "claude", "claude-opus-5-6"),
        ("r-fable", "claude", "claude-fable-4-5"),
        ("r-haiku", "claude", "claude-haiku-5-5"),
        ("r-sonnet", "claude", "claude-sonnet-4-6"),
        ("r-gem", "agy", "gemini-4-hydrogen-high"),
        ("r-gpt", "codex", "gpt-6.1-terra"),
    ]
    base = deepcopy(_make_snapshot()["routes"][0])
    for rid, agent, model in models:
        row = deepcopy(base)
        row.update(
            route_id=rid,
            host_agent=agent,
            target_agent=agent,
            model=model,
            qualified_model=f"{agent}/{model}",
            label=f"Task for {model}",
        )
        snap["routes"].append(row)
    for idx in range(extra_rows):
        row = deepcopy(base)
        row.update(route_id=f"r-extra-{idx:02d}", model="claude-opus-5-6", qualified_model="claude/claude-opus-5-6")
        snap["routes"].append(row)

    app = build_app(lambda: deepcopy(snap), refresh_interval=60.0)
    async with app.run_test(size=(80, 22 if extra_rows else 24)) as pilot:
        await settle(app, pilot)
        table = app.query_one("#routes", DataTable)
        if extra_rows:
            assert table.row_count + table.header_height > table.size.height
        lines = _drawn_lines(table)
        shown_models = [_row_slices(table, lines[i + 1])["MODEL"] for i in range(len(models))]
        claude_models = shown_models[:4]
        assert len(set(claude_models)) == 4
        if extra_rows:
            assert claude_models == ["op…5-6", "fa…4-5", "ha…5-5", "so…4-6"]
            assert shown_models[4:] == ["4-…igh", "6.…rra"]
        else:
            assert claude_models == ["opus-5-6", "fab…-4-5", "hai…-5-5", "son…-4-6"]
            assert shown_models[4:] == ["4-h…high", "6.1…erra"]
        assert "claude/claude-opus-5-6" in str(app.query_one("#route-detail", Static).render())


@pytest.mark.asyncio
async def test_column_rebuild_keeps_selection_and_scroll_position_in_both_tables():
    base_snap = _make_snapshot()
    template = deepcopy(base_snap["routes"][0])
    snap = deepcopy(base_snap)
    snap["routes"] = [
        {**deepcopy(template), "route_id": f"route-scroll-{i:02d}", "label": f"Task {i}"}
        for i in range(5)
    ]

    app = build_app(lambda: deepcopy(snap), refresh_interval=60.0)
    async with app.run_test(size=(80, 20)) as pilot:
        await settle(app, pilot)
        table = app.query_one("#routes", DataTable)
        assert table.row_count + table.header_height <= table.size.height
        table.move_cursor(row=3)
        await pilot.pause()
        assert app._selected_id() == "route-scroll-03"

        # Adding rows forces a vertical scrollbar and rebuilds columns from 80 to 78 available width.
        snap["routes"].extend(
            {**deepcopy(template), "route_id": f"route-scroll-{i:02d}", "label": f"Task {i}"}
            for i in range(5, 16)
        )
        app.action_refresh()
        await settle(app, pilot)
        assert table.row_count + table.header_height > table.size.height
        assert app._selected_id() == "route-scroll-03"

        # Scroll down and select a row further down, then resize so columns rebuild in both directions.
        table.move_cursor(row=11, scroll=True)
        await pilot.pause()
        assert app._selected_id() == "route-scroll-11"
        saved_scroll_y = table.scroll_y
        assert saved_scroll_y > 0

        await pilot.resize_terminal(100, 20)
        await settle(app, pilot)
        assert "MODE" in [str(c.label) for c in table.ordered_columns]
        assert app._selected_id() == "route-scroll-11"
        assert table.scroll_y == saved_scroll_y

        await pilot.resize_terminal(80, 20)
        await settle(app, pilot)
        assert "MODE" not in [str(c.label) for c in table.ordered_columns]
        assert app._selected_id() == "route-scroll-11"
        assert table.scroll_y == saved_scroll_y

        # Now test #quotas: start at 150x25 with 12 rows (no scrollbar), then add calibration pools -> 18 rows.
        snap_q = deepcopy(base_snap)
        q_holder = [snap_q]
        app_q = build_app(lambda: deepcopy(q_holder[0]), refresh_interval=60.0)
        async with app_q.run_test(size=(150, 25)) as pilot_q:
            await settle(app_q, pilot_q)
            await pilot_q.press("u")
            await pilot_q.pause()
            quotas = app_q.query_one("#quotas", DataTable)
            assert quotas.row_count + quotas.header_height <= quotas.size.height
            quotas.move_cursor(row=4)
            await pilot_q.pause()
            assert app_q._selected_quota_id() == "claude:shared:5h:target"

            updated_q = deepcopy(base_snap)
            updated_q["agents"]["claude"]["credit_calibration"] = {
                "shared": {"plan": "max-20x", "session_5h": {"used_pct": 15.0}, "weekly_7d": {"used_pct": 30.0}},
                "fable": {"plan": "max-20x", "weekly_7d": {"used_pct": 30.0}},
            }
            updated_q["agents"]["agy"]["credit_calibration"] = {
                "gemini": {"plan": "ultra-200", "session_5h": {"used_pct": 5.0}, "weekly_7d": {"used_pct": 16.0}},
                "3p": {"plan": "ultra-200", "session_5h": {"used_pct": 0.0}, "weekly_7d": {"used_pct": 6.0}},
            }
            q_holder[0] = updated_q
            app_q.action_refresh()
            await settle(app_q, pilot_q)
            assert quotas.row_count + quotas.header_height > quotas.size.height
            assert app_q._selected_quota_id() == "claude:shared:5h:target"

            quotas.move_cursor(row=15, scroll=True)
            await pilot_q.pause()
            selected_q = app_q._selected_quota_id()
            saved_qy = quotas.scroll_y
            assert saved_qy > 0

            await pilot_q.resize_terminal(100, 25)
            await settle(app_q, pilot_q)
            assert app_q._selected_quota_id() == selected_q
            assert quotas.scroll_y == saved_qy

            await pilot_q.resize_terminal(80, 25)
            await settle(app_q, pilot_q)
            assert app_q._selected_quota_id() == selected_q
            assert quotas.scroll_y == saved_qy


@pytest.mark.asyncio
async def test_route_table_keeps_sibling_models_distinct_and_fits_scrollbar_across_widths():
    base = deepcopy(_make_snapshot()["routes"][0])
    models = [
        ("r-opus-5", "claude", "claude-opus-5-5"),
        ("r-opus-6", "claude", "claude-opus-5-6"),
        ("r-sonnet-5", "claude", "claude-sonnet-4-5"),
        ("r-sonnet-6", "claude", "claude-sonnet-4-6"),
        ("r-gpt-hi", "codex", "gpt-5.5-codex-high"),
        ("r-gpt-xh", "codex", "gpt-5.5-codex-xhigh"),
    ]
    snap = _make_snapshot()
    snap["routes"] = [
        {**deepcopy(base), "route_id": rid, "host_agent": ag, "target_agent": ag,
         "model": model, "qualified_model": f"{ag}/{model}", "label": f"Task {rid}"}
        for rid, ag, model in models
    ]
    for i in range(6):
        snap["routes"].append({**deepcopy(base), "route_id": f"r-pad-{i}", "label": f"Pad {i}"})

    # Check both without scrollbar (height 30 -> 12 rows fit) and with scrollbar (height 21 -> 12 rows > table height).
    for height, expect_vscroll in ((30, False), (21, True)):
        app = build_app(lambda: deepcopy(snap), refresh_interval=60.0)
        async with app.run_test(size=(60, height)) as pilot:
            await settle(app, pilot)
            table = app.query_one("#routes", DataTable)
            for width in range(60, 121):
                await pilot.resize_terminal(width, height)
                await settle(app, pilot)
                assert table.show_vertical_scrollbar is expect_vscroll, (width, height)
                assert table.virtual_size.width <= table.scrollable_content_region.width, (width, height)
                assert table.max_scroll_x == 0, (width, height)
                lines = _drawn_lines(table)
                shown = [_row_slices(table, lines[i + 1])["MODEL"] for i in range(len(models))]
                assert shown[0] != shown[1], (width, height, shown[:2])
                assert shown[2] != shown[3], (width, height, shown[2:4])
                if next(c.width for c in table.ordered_columns if str(c.label) == "MODEL") >= 10:
                    assert shown[4] != shown[5], (width, height, shown[4:6])
                if next(c.width for c in table.ordered_columns if str(c.label) == "MODEL") == 7:
                    assert shown[1] == "opu…5-6"


@pytest.mark.asyncio
async def test_scrollbar_width_and_single_resize_render_at_78_to_84_columns():
    snap = _make_snapshot()
    base = deepcopy(snap["routes"][0])
    snap["routes"] = [{**deepcopy(base), "route_id": f"r-{i:02d}"} for i in range(12)]
    app = build_app(lambda: deepcopy(snap), refresh_interval=60.0)
    async with app.run_test(size=(77, 22)) as pilot:
        await settle(app, pilot)
        table = app.query_one("#routes", DataTable)
        quotas = app.query_one("#quotas", DataTable)
        calls: list[str] = []
        orig = app._render_resized_table
        app._render_resized_table = lambda: (calls.append(app._view), orig())[1]
        table.resize_callback = app._render_resized_table
        quotas.resize_callback = app._render_resized_table

        for width in range(78, 85):
            calls.clear()
            await pilot.resize_terminal(width, 22)
            await settle(app, pilot)
            assert len(calls) == 1, (width, calls)
            assert table.show_vertical_scrollbar
            assert table.virtual_size.width <= table.scrollable_content_region.width
            assert table.max_scroll_x == 0

        await pilot.press("u")
        await settle(app, pilot)
        await pilot.resize_terminal(77, 22)
        await settle(app, pilot)
        for width in range(78, 85):
            calls.clear()
            await pilot.resize_terminal(width, 22)
            await settle(app, pilot)
            assert len(calls) == 1, (width, calls)
            assert quotas.show_vertical_scrollbar
            assert quotas.virtual_size.width <= quotas.scrollable_content_region.width
            assert quotas.max_scroll_x == 0


@pytest.mark.asyncio
async def test_quota_table_resize_100_to_60_and_back_matches_fresh_widths():
    snap = _make_snapshot()
    snap["agents"]["codex"].update(
        effective_plan="plus-20",
        session_5h={"used_pct": 42.0, "reset_at": "2026-11-09T01:00:00Z"},
        weekly_7d={"used_pct": 18.0, "reset_at": "2026-11-15T00:00:00Z"},
        credit_calibration={
            "shared": {
                "plan": "plus-20",
                "available_credit_usd": 1.6,
                "session_5h": {"pool_group": "shared", "calibrated_credit_usd": 20.0, "used_pct": 42.0},
                "weekly_7d": {"pool_group": "shared", "calibrated_credit_usd": 50.0, "used_pct": 18.0},
            }
        },
    )

    async def fresh_cols(width: int) -> list[tuple[str, int]]:
        fresh = build_app(lambda: deepcopy(snap), refresh_interval=3600)
        async with fresh.run_test(size=(width, 24)) as pilot:
            await settle(fresh, pilot)
            await pilot.press("u")
            await settle(fresh, pilot)
            q = fresh.query_one("#quotas", DataTable)
            return [(str(c.label), c.width) for c in q.ordered_columns]

    cols_60 = await fresh_cols(60)
    cols_100 = await fresh_cols(100)

    app = build_app(lambda: deepcopy(snap), refresh_interval=3600)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle(app, pilot)
        await pilot.press("u")
        await settle(app, pilot)
        quotas = app.query_one("#quotas", DataTable)
        assert [(str(c.label), c.width) for c in quotas.ordered_columns] == cols_100

        await pilot.resize_terminal(60, 24)
        await settle(app, pilot)
        assert quotas.virtual_size.width <= quotas.scrollable_content_region.width
        assert quotas.max_scroll_x == 0
        assert [(str(c.label), c.width) for c in quotas.ordered_columns] == cols_60

        await pilot.resize_terminal(100, 24)
        await settle(app, pilot)
        assert quotas.virtual_size.width <= quotas.scrollable_content_region.width
        assert quotas.max_scroll_x == 0
        assert [(str(c.label), c.width) for c in quotas.ordered_columns] == cols_100


def _credit_report():
    base = dict(agent="codex", login=None, plan_used="plus-20", plan_reported="plus",
                pool="shared", window="weekly_7d")
    periods = []
    for day, result in enumerate(("lower", "higher", "same", "not measured", "other models", "not enough data")):
        periods.append(dict(base, start=f"2026-11-{19-day:02}T00:00:00Z", end=f"2026-11-{20-day:02}T00:00:00Z",
                            window_minutes=10080, used_points=100, full_usd=50, low_usd=49.5, high_usd=50.51,
                            result=result, reason="Measured work changed.", change_pct=(-50, 25, 0, None, None, None)[day],
                            baseline_usd=100, baseline_count=2, unpriced_pct=0,
                            mix=[dict(model="mini", speed="fast", service_tier="standard", share_pct=100)]))
    return dict(periods=periods, events=[dict(base, agent="claude", login="abc123", at="2026-11-10T00:00:00Z",
                                             event="window absent", reason="The window is no longer reported.")],
                caveats=["Web use can change the estimate."])


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [80, 120])
async def test_credit_history_render_and_navigation(width):
    report = _credit_report()
    snap = _make_snapshot()
    snap["agents"]["codex"]["effective_plan"] = "plus-20"
    app = build_app(lambda: snap, credit_factory=lambda progress: report, refresh_interval=60)
    async with app.run_test(size=(width, 32)) as pilot:
        await settle(app, pilot)
        await pilot.press("?")
        assert "credit history" in str(app.screen.query_one("#show-body", Static).render())
        await pilot.press("escape", "c", "enter")
        await settle(app, pilot)
        table = app.query_one("#credits", DataTable)
        lines = _drawn_lines(table)
        assert "CREDIT HISTORY" in str(app.query_one("#route-subject", Static).render())
        assert "11-19" in lines[1] and "100%" in lines[1] and "$50" in lines[1] and "█" in lines[1]
        for line, label in zip(lines[1:8], ("▼ lower -50.0%", "▲ higher +25.0%", "= same",
                                             "not measured", "other models", "not enough data", "window absent"),
                               strict=True):
            assert label in line
        assert table.max_scroll_x == 0
        if width == 120:
            assert "plus-20" in lines[1] and "49.50–50.51" in lines[1]
        detail = str(app.query_one("#route-detail", Static).render())
        for term in ("default", "plus-20", "shared", "7d", "mini", "fast", "standard", "$100.00", "0.0%", "Web"):
            assert term in detail
        await pilot.press("down", "d")
        assert "11-18" in str(app.screen.query_one("#show-body", Static).render())
        await pilot.press("escape", "a", *"claude", "enter")
        await settle(app, pilot)
        assert table.row_count == 1
        assert "abc123" in str(app.query_one("#route-detail", Static).render())
        await pilot.press("u")
        await settle(app, pilot)
        quotas = app.query_one("#quotas", DataTable)
        assert "7d ▼ lower" in "\n".join(_drawn_lines(quotas))
        report["periods"][0]["result"] = "not measured"
        await pilot.press("r")
        await settle(app, pilot)
        assert "▼ lower" not in "\n".join(_drawn_lines(quotas))
        await pilot.press("tab")
        assert app.query_one("#routes", DataTable).display


@pytest.mark.asyncio
async def test_credit_progress_and_leave_cancels_count():
    import threading

    release = threading.Event()
    cancelled = threading.Event()
    loop_thread = threading.get_ident()

    def count(progress):
        assert threading.get_ident() != loop_thread
        progress(2, 7)
        release.wait(5)
        try:
            progress(3, 7)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return _credit_report()

    app = build_app(_make_snapshot, credit_factory=count, refresh_interval=60)
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(app, pilot)
        try:
            await pilot.press("c")
            await pilot.pause()
            assert "2/7" in str(app.query_one("#route-status", Static).render())
            await pilot.press("c")
            assert app.query_one("#routes", DataTable).display
        finally:
            release.set()
        await settle(app, pilot)
        assert cancelled.is_set()


def test_cli_tui_credit_reader_receives_clock_and_progress(monkeypatch):
    from agroute import cli, usage_history

    calls = []

    def load(config, *, now, progress, graph):
        assert graph
        calls.append((config, now))
        progress(1, 1)
        return _credit_report()

    def run(snapshot, **kwargs):
        progress = []
        assert kwargs["credit_factory"](lambda *args: progress.append(args)) == _credit_report()
        assert progress == [(1, 1)]
        assert calls == [(kwargs["token_config"], "2026-11-09T12:00:00Z")]
        return 0

    monkeypatch.setattr(usage_history, "read_usage_history", load)
    monkeypatch.setattr(cli.tui, "run", run)
    assert cli.main(["tui", "--no-probe", "--now", "2026-11-09T12:00:00Z"]) == 0


@pytest.mark.asyncio
async def test_credit_limits_login_plan_and_withdrawal():
    snap = _make_snapshot()
    snap["agents"]["codex"]["effective_plan"] = "plus-20"
    report = _credit_report()
    weekly = report["periods"][0]
    session = dict(report["periods"][1], window="session_5h", window_minutes=300, unpriced_pct=12.5)
    report["periods"] = [dict(weekly, login="111111111111", result="higher"), weekly, session,
                         dict(weekly, pool="other", result="same")]
    app = build_app(lambda: snap, credit_factory=lambda progress: report, refresh_interval=60,
                    initial_agent_filter="codex")
    async with app.run_test(size=(80, 30)) as pilot:
        await settle(app, pilot)
        await pilot.press("u")
        await settle(app, pilot)
        table = app.query_one("#quotas", DataTable)
        drawn = "\n".join(_drawn_lines(table))
        assert "5h ▲ higher" in drawn and "7d ▼ lower" in drawn and table.max_scroll_x == 0
        await pilot.press("c")
        await settle(app, pilot)
        await pilot.press("l", "5", "h", "enter", "enter")
        await settle(app, pilot)
        assert app.query_one("#credits", DataTable).row_count == 1
        assert "12.5% of tokens" in str(app.query_one("#route-detail", Static).render())
        weekly["plan_used"] = "old"
        report["events"].append(dict(report["events"][0], agent="codex", login=None, window="session_5h",
                                     at="2026-11-21T00:00:00Z"))
        await pilot.press("u")
        await settle(app, pilot)
        drawn = "\n".join(_drawn_lines(table))
        assert "▲ higher" not in drawn and "▼ lower" not in drawn


@pytest.mark.asyncio
async def test_credit_read_failure_empty_and_refresh_preserve_period():
    report = _credit_report()
    empty = dict(periods=[], events=[], caveats=[])
    refreshed = deepcopy(report)
    refreshed["periods"][1]["reason"] = "Updated measurement."
    refreshed["periods"].insert(0, dict(report["periods"][0], end="2026-11-22T00:00:00Z",
                                        start="2026-11-21T00:00:00Z"))
    answers = iter([AgRouteError("locked"), empty, report, refreshed])

    def read(progress):
        answer = next(answers)
        if isinstance(answer, AgRouteError):
            raise answer
        return answer

    app = build_app(_make_snapshot, credit_factory=read, refresh_interval=60)
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(app, pilot)
        await pilot.press("c")
        await settle(app, pilot)
        detail = app.query_one("#route-detail", Static)
        assert "unavailable" in "\n".join(_screen_lines(app))
        await pilot.press("r")
        await settle(app, pilot)
        assert "No quota history" in "\n".join(_screen_lines(app))
        await pilot.press("r")
        await settle(app, pilot)
        await pilot.press("enter", "down", "r")
        await settle(app, pilot)
        assert "Updated measurement" in str(detail.render())


def _screen_lines(app):
    return ["".join(seg.text for seg in strip) for strip in app.screen._compositor.render_strips()]


@pytest.mark.asyncio
async def test_credit_alias_order_and_plan_scope():
    report = _credit_report()
    weekly, old = report["periods"][:2]
    gemini = dict(weekly, agent="agy", pool="gemini")
    previous = dict(old, agent="agy", pool="Gemini Models")
    withdrawal = dict(report["events"][0], agent="agy", login=None, pool="Gemini Models",
                      at="2026-11-21T00:00:00Z")
    plan = dict(withdrawal, agent="codex", pool=None, window=None, event="plan changed", login="other")
    report["periods"] = [previous, old, dict(gemini, pool="3p"), weekly, gemini]
    report["events"] = [withdrawal, plan, dict(plan, agent="agy", login=None, at="2026-11-19T12:00:00Z")]
    snap = _make_snapshot()
    snap["agents"]["codex"]["effective_plan"] = "plus-20"
    app = build_app(lambda: snap, credit_factory=lambda progress: report, refresh_interval=60)
    async with app.run_test(size=(80, 30)) as pilot:
        await settle(app, pilot)
        await pilot.press("u")
        await settle(app, pilot)
        assert "7d ▼ lower" in "\n".join(_screen_lines(app))
        report["events"].append(dict(plan, login=None, at="2026-11-19T12:00:00Z"))
        await pilot.press("r")
        await settle(app, pilot)
        assert "7d ▼ lower" in "\n".join(_screen_lines(app))
        report["events"].append(dict(plan, login=None))
        await pilot.press("r")
        await settle(app, pilot)
        assert "7d ▼ lower" not in "\n".join(_screen_lines(app))
        await pilot.press("c", "a", *"agy", "enter", "l", *"gemini")
        await settle(app, pilot)
        assert app.screen.query_one("#filter-options").option_count == 2
        await pilot.press("enter")
        await settle(app, pilot)
        assert "window absent" in "\n".join(_screen_lines(app))
        await pilot.press("left")
        assert "gemini 7d" in _screen_lines(app)[0]
        await pilot.press("left")
        assert "plan changed" in "\n".join(_screen_lines(app))
        await pilot.press("left")
        assert "Gemini Models 7d" in _screen_lines(app)[0]
        await pilot.press("end", "enter")
        await settle(app, pilot)
        table = app.query_one("#credits", DataTable)
        assert table.row_count == 4
        lines = _drawn_lines(table)
        assert "window absent" in lines[1] and "11-19" in lines[2]
        assert "plan changed" in lines[3] and "11-18" in lines[4]
        await pilot.press("down")
        assert "gemini 7d" in "\n".join(_screen_lines(app))
        await pilot.press("down", "down")
        assert "Gemini Models 7d" in "\n".join(_screen_lines(app))


def _is_braille(text: str) -> bool:
    return any("\u2800" <= ch <= "\u28ff" for ch in text)


@pytest.mark.asyncio
@pytest.mark.parametrize("view", ["detail", "table", "modal"])
async def test_credit_visible_ink_and_long_detail(view):
    from agroute.usage_history import _CAVEATS

    report = _credit_report()
    report["caveats"] = list(_CAVEATS)
    period = report["periods"][0]
    period.update(reason="The measured local work is below the earlier range for this mix of models.",
                  mix=[dict(period["mix"][0], model=f"long-model-name-{n}", share_pct=10) for n in range(10)])
    report["periods"] += [dict(period, end=f"2026-10-{day:02}T00:00:00Z") for day in range(1, 21)]
    app = build_app(_make_snapshot, credit_factory=lambda progress: report, refresh_interval=60)
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(app, pilot)
        await pilot.press("c")
        await settle(app, pilot)
        await pilot.press("enter")
        if view == "detail":
            visible = "\n".join(_screen_lines(app))
            assert "$100.00" in visible and "2026-11-19T00" in visible
            await pilot.press(*(["right"] * 20))
            await settle(app, pilot)
            visible = "\n".join(_screen_lines(app))
            assert "tokens had no price" in visible and "change the estimate" in visible
            await pilot.press("down")
            assert "2026-11-18T00" in "\n".join(_screen_lines(app))
            return
        if view == "modal":
            await pilot.press("d")
            await settle(app, pilot)
        else:
            table = app.query_one("#credits", DataTable)
            assert table.max_scroll_y > 0 and table.show_vertical_scrollbar
            footer = _screen_lines(app)[-1]
            assert "←/→ scroll" in footer and "a agent" in footer and "l limit" in footer
            assert any(segment.style.bgcolor.name == "#111111" and segment.style.color.name == "#ffffff"
                       for line in app.screen._compositor.render_strips()
                       for segment in line if "lower" in segment.text)
        assert "lower" in "\n".join(_screen_lines(app))
        _assert_credit_ink(app)


def _assert_credit_ink(app):
    strips = list(app.screen._compositor.render_strips())
    for line in strips:
        for segment in line:
            if segment.style and segment.text and segment.text.strip():
                fg = segment.style.color.name if segment.style.color else None
                bg = segment.style.bgcolor.name if segment.style.bgcolor else None
                assert fg != bg, segment
                if bg == "#111111":
                    assert fg == "#ffffff", segment
                elif bg in ("#ffffff", "#f7f7f3", "#ddddda"):
                    assert fg in ("#111111", "#000000", "#333333", "#004578", "#d0d1d0"), segment
                elif bg == "#e3e3df":
                    assert fg in ("#111111", "#222222", "#333333", "#1f1f1f", "#0178d4"), segment
    if len(app.screen_stack) == 1:
        top_bg = [s.style.bgcolor.name for s in strips[0] if s.style and s.style.bgcolor]
        status_bg = [s.style.bgcolor.name for s in strips[-2] if s.style and s.style.bgcolor]
        footer_bg = [s.style.bgcolor.name for s in strips[-1] if s.style and s.style.bgcolor]
        assert "#111111" in top_bg
        assert "#e3e3df" in status_bg
        assert "#e3e3df" in footer_bg


@pytest.mark.asyncio
@pytest.mark.parametrize("key,title", [("a", "Target agent filter"), ("l", "Pool and window"), ("?", "Keys")])
async def test_credit_picker_ink_and_editing(monkeypatch, key, title):
    report = _credit_report()
    report["periods"] = [dict(report["periods"][0], pool=f"sample-{i:02}") for i in range(20)]
    monkeypatch.setattr(tui_mod, "registered_agents", lambda: [f"sample-{i:02}" for i in range(20)])
    app = build_app(_make_snapshot, credit_factory=lambda progress: report, refresh_interval=60)
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(app, pilot)
        await pilot.press("c")
        await settle(app, pilot)
        await pilot.press(key)
        await settle(app, pilot)
        assert title in "\n".join(_screen_lines(app))
        _assert_credit_ink(app)
        if key == "?":
            assert "[ / ]" in str(app.screen.query_one("#show-body", Static).render())
            return
        options = app.screen.query_one("#filter-options", OptionList)
        assert options.show_vertical_scrollbar and options.max_scroll_y > 0
        assert "Type to narrow choices" in "\n".join(_screen_lines(app))
        await pilot.press(*"samx", "backspace", "p")
        assert app.screen.query_one(Input).value == "samp"
        _assert_credit_ink(app)
        await pilot.press("tab", "down")
        assert options.highlighted == 2
        assert any(segment.style.bgcolor.name == "#111111" and segment.style.color.name == "#ffffff"
                   for line in app.screen._compositor.render_strips()
                   for segment in line if "sample-01" in segment.text)
        _assert_credit_ink(app)
        await pilot.press("enter")
        assert app.query_one("#credit-graph").display


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [80, 120])
async def test_credit_graph_weekly(width, tmp_path):
    from agroute.token_ledger import scan_tokens
    from agroute.usage_history import read_usage_history
    from test_usage_history import at, work

    router = Router(state_directory=tmp_path / "state")
    for day, used in enumerate([0, 10, 25]):
        router.usage_set("claude", weekly_used_pct=used, weekly_reset_at=at(10080), now=at(day * 1440 + 1439))
        if day:
            work(day * 1440 + 720, 10)
    list(scan_tokens(router.config))

    def load(progress):
        return read_usage_history(router.config, progress=progress, graph=True)

    app = build_app(_make_snapshot, credit_factory=load, refresh_interval=60)
    async with app.run_test(size=(width, 24)) as pilot:
        await settle(app, pilot)
        await pilot.press("c")
        await settle(app, pilot)
        await pilot.press("minus")  # Include all three days.
        lines = _screen_lines(app)
        graph = "\n".join(lines)
        assert "CREDITS │" in lines[0] and "5h" not in graph
        assert "$50.00" in graph and "$66.67" in graph and "15 pts" in graph
        assert "$10.00" in graph and "Day" in graph and "12-01" in graph and "12-03" in graph
        assert "SELECTED READING" in graph and "Burn" in graph
        burn_line = next(line for line in lines if line.strip().startswith("Burn"))
        assert _is_braille(burn_line) and "●" in burn_line
        assert "●" in "\n".join(lines[1:11]) and "┄" in "\n".join(lines[1:11])
        assert _is_braille("\n".join(lines[1:11]))
        assert "$10/d" in graph and "█" in graph
        assert "+50%" in graph and "-33%" in graph and "$0.42/h" in graph
        _assert_credit_ink(app)
        await pilot.press("left")
        assert "2026-12-02" in "\n".join(_screen_lines(app))
        await pilot.press("enter")
        assert app.query_one("#credits", DataTable).display
        detail = str(app.query_one("#route-detail", Static).render())
        assert "$80.00" in detail and "$90.00" in detail and "2026-12-02T23:59" in detail
        await pilot.press("enter")
        assert "2026-12-02" in "\n".join(_screen_lines(app))
        await pilot.press("end")
        assert "2026-12-03" in "\n".join(_screen_lines(app))


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [80, 120])
async def test_credit_graph_reset_gaps(width, tmp_path):
    from agroute.usage_history import read_usage_history
    from test_usage_history import at

    router = Router(state_directory=tmp_path / "state")
    for day, used, reset in [(0, 15, 7), (1, 80, 7), (4, 90, 7), (7, 0, 14), (8, 30, 14), (9, 5, 16)]:
        router.usage_set("claude", weekly_used_pct=used, weekly_reset_at=at(reset*1440), now=at(day*1440))

    def load(progress):
        return read_usage_history(router.config, progress=progress, graph=True)

    app = build_app(_make_snapshot, credit_factory=load, refresh_interval=60)
    async with app.run_test(size=(width, 24)) as pilot:
        await settle(app, pilot)
        await pilot.press("c")
        await settle(app, pilot)
        await pilot.press("minus", "minus", "minus")  # Include both resets.
        lines = _screen_lines(app)
        screen = "\n".join(lines)
        # No token counts: Burn and $/day rows are cleanly omitted.
        assert "Burn" not in screen and "/d" not in screen
        x_labels = next(line for line in lines if "R " in line or "E " in line)
        assert "[" not in x_labels and "]" not in x_labels
        assert "R 00:00" in x_labels or "E 00:00" in x_labels
        assert "┊" in "\n".join(lines[1:13])
        assert "95% left" in screen and "No measured rate" in screen
        assert "100%" in lines[1] and "0%" in "\n".join(lines[8:15])
        assert _is_braille("\n".join(lines[1:14]))
        assert all(line[width//3] == " " for line in lines[1:12])
        await pilot.press("left", "left")
        assert "100% left" in "\n".join(_screen_lines(app))
        await pilot.press("left")
        assert "10% left" in "\n".join(_screen_lines(app))
        await pilot.press("enter")
        assert "2026-12-05" in "\n".join(_screen_lines(app))
        await pilot.press("enter")
        assert "10% left" in "\n".join(_screen_lines(app))


@pytest.mark.asyncio
async def test_credit_graph_volume_and_speed(tmp_path):
    from agroute.token_ledger import scan_tokens
    from agroute.usage_history import read_usage_history
    from test_usage_history import at, work

    router = Router(state_directory=tmp_path / "state")
    for day, used in enumerate([0, 10, 30, 45]):
        router.usage_set("claude", weekly_used_pct=used, weekly_reset_at=at(10080), now=at(day * 1440 + 1439))
        if day:
            work(day * 1440 + 720, 20 if day == 2 else 10, speed="fast" if day == 3 else "standard")
    list(scan_tokens(router.config))

    def load(progress):
        return read_usage_history(router.config, progress=progress, graph=True)

    app = build_app(_make_snapshot, credit_factory=load, refresh_interval=60)
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(app, pilot)
        await pilot.press("c")
        await settle(app, pilot)
        screen = "\n".join(_screen_lines(app))
        assert "Other models" in screen and "15.00 pts/$10" in screen
        await pilot.press("left")
        detail = str(app.query_one("#route-detail", Static).render())
        assert "Day $20.00" in detail and "10.00 pts/$10" in detail
        assert "$100.00" in detail


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["mixed", "frequent", "midday", "drift", "missing", "late"])
async def test_credit_graph_sampling(case, tmp_path):
    from agroute.token_ledger import scan_tokens
    from agroute.usage_history import read_usage_history
    from test_usage_history import at, work

    router = Router(state_directory=tmp_path / "state")
    readings = {
        "mixed": [(0, 0), (1440, 10), (2880, 25)],
        "frequent": [(20*i, i) for i in range(11)],
        "midday": [(1080, 0), (1980, 10), (2580, 20)],
        "drift": [(1080, 0), (2580, 10)],
        "missing": [(0, 0), (60, 10), (120, None), (180, 20)],
        "late": [(0, 0), (2160, 10), (4321, 20)],
    }[case]
    for minute, used in readings:
        if case == "frequent":
            router.usage_set("claude", session_used_pct=used, session_reset_at=at(300), now=at(minute))
        elif used is None:
            # A bare repeat of the reset timestamp is compressed by the history writer.
            limit = dict(kind="weekly_all", status="rejected", resets_at=at(10080))
            report = dict(timestamp=at(minute), usage_report=dict(rate_limits=dict(limits=[limit])))
            router.usage_ingest("claude", json.dumps(report), now=at(minute))
        else:
            router.usage_set("claude", weekly_used_pct=used, weekly_reset_at=at(10080), now=at(minute))
        if used:
            work(minute-10, 1 if case == "frequent" else 10)
    if case == "mixed":
        router.usage_set("claude", weekly_used_pct=0, weekly_reset_at=at(20160), now=at(10080))
    list(scan_tokens(router.config))

    def load(progress):
        return read_usage_history(router.config, progress=progress, graph=True)

    app = build_app(_make_snapshot, credit_factory=load, refresh_interval=60)
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(app, pilot)
        await pilot.press("c")
        await settle(app, pilot)
        if case in ("mixed", "late"):
            await pilot.press("minus", "minus")  # Include the earlier priced interval.
        lines = _screen_lines(app)
        screen = "\n".join(lines)
        assert "$100" in lines[1] and "┄" in lines[1]
        burn_line = next(line for line in lines if line.strip().startswith("Burn"))
        assert _is_braille(burn_line)
        detail = str(app.query_one("#route-detail", Static).render())
        if case in ("missing", "late"):
            assert "No measured rate" in detail
            assert all(line[65] == " " for line in lines[1:12])
            await pilot.press("left")
            detail = str(app.query_one("#route-detail", Static).render())
            if case == "missing":
                assert "unknown" in detail
            else:
                assert "36.00h" in detail
        elif case == "mixed":
            assert "100% left" in detail and "Ceiling  —" in detail
            assert all(line[55] == " " for line in lines[1:10])
            await pilot.press("left")
            assert "$66.67" in str(app.query_one("#route-detail", Static).render())
            await pilot.press("right")
            assert "100% left" in str(app.query_one("#route-detail", Static).render())
        else:
            assert "10 pts / $10.00" in detail and "10.00 pts/$10" in detail
            assert _is_braille(burn_line[40:50])
            if case == "midday":
                await pilot.press("left")
                detail = str(app.query_one("#route-detail", Static).render())
                assert "09:00" in detail and "15.00h" in detail


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["plan changed", "early reset"])
async def test_credit_graph_event_selection(event):
    from agroute.validation import parse_timestamp

    report = _credit_report()
    latest, weekly = report["periods"][:2]
    at = weekly["start"]
    weekly.update(pool="special", samples=[dict(at=parse_timestamp(at), left=97, boundary=event if event == "early reset" else None),
                           dict(at=parse_timestamp(weekly["end"]), left=86, boundary=None)],
                  daily={parse_timestamp(weekly["end"]).date(): 7})
    other = dict(weekly, daily={parse_timestamp(weekly["end"]).date(): 99},
                 samples=[dict(at=parse_timestamp(weekly["end"]), left=1, boundary="reset")])
    report["periods"] = [dict(latest, window="session_5h"), weekly,
                         dict(other, login="other"), dict(other, agent="claude")]
    marker = dict(report["events"][0], agent="codex", login=None, pool="special", event=event, at=at)
    if event == "plan changed":
        marker.update(pool=None, window=None)
    report["events"] = [marker]
    app = build_app(_make_snapshot, credit_factory=lambda progress: report, refresh_interval=60)
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(app, pilot)
        await pilot.press("c")
        await settle(app, pilot)
        await pilot.press("enter", "down", "enter")
        lines = _screen_lines(app)
        screen = "\n".join(lines)
        assert "86% left" in screen and "Day $7.00" in screen
        assert "R " not in screen and "$7/d" in screen
        if event == "plan changed":
            await pilot.press("left")
            assert "97% left" in str(app.query_one("#route-detail", Static).render())
            await pilot.press("left")
        else:
            await pilot.press("enter", "down", "down", "down", "enter")
        assert event in "\n".join(_screen_lines(app))
        await pilot.press("enter")
        assert app.query_one("#credits", DataTable).cursor_row == 4
        await pilot.press("enter", "end")
        assert "special 7d" in _screen_lines(app)[0] and "86% left" in str(app.query_one("#route-detail", Static).render())


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [80, 120])
async def test_credit_graph_unpriced_interval(width, tmp_path):
    from agroute.token_ledger import scan_tokens
    from agroute.usage_history import read_usage_history
    from test_usage_history import at, work

    router = Router(state_directory=tmp_path / "state")
    for hour in range(4):
        router.usage_set("claude", weekly_used_pct=hour*10, weekly_reset_at=at(10080), now=at(hour*60))
    work(30, 10)
    work(150, 10)
    list(scan_tokens(router.config))

    def load(progress):
        return read_usage_history(router.config, progress=progress, graph=True)

    app = build_app(_make_snapshot, credit_factory=load, refresh_interval=60)
    async with app.run_test(size=(width, 24)) as pilot:
        await settle(app, pilot)
        await pilot.press("c")
        await settle(app, pilot)
        lines = _screen_lines(app)
        detail = str(app.query_one("#route-detail", Static).render())
        assert "Day $20.00" in detail and "10 pts / $10.00" in detail
        burn_line = next(line for line in lines if line.strip().startswith("Burn"))
        chart_rows = lines[1:lines.index(burn_line)]
        for fraction in (1/6, 5/6):
            col = 9 + round((width-10)*fraction)
            crossing = "".join(line[col] for line in chart_rows)
            assert _is_braille(crossing)
            assert _is_braille(burn_line[col])
        for fraction in (0.4, 0.5, 0.6):
            col = 9 + round((width-10)*fraction)
            assert all(line[col] == " " for line in chart_rows + [burn_line])
        await pilot.press("left")
        detail = str(app.query_one("#route-detail", Static).render())
        assert "80% left ($80.00)" in detail and "No measured rate" in detail
        await pilot.press("left")
        assert "10 pts / $10.00" in str(app.query_one("#route-detail", Static).render())


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [80, 120])
async def test_credit_graph_plan_tie(width):
    from agroute.validation import parse_timestamp

    report = _credit_report()
    latest = report["periods"][0]
    at = latest["end"]
    latest.update(login="first", start=at, samples=[dict(at=parse_timestamp(at), left=73, boundary=None)])
    report["periods"] = [latest, dict(latest, login="second")]
    marker = dict(report["events"][0], agent="codex", pool=None, window=None, event="plan changed", at=at)
    report["events"] = [dict(marker, login="second"), dict(marker, login="first")]
    app = build_app(_make_snapshot, credit_factory=lambda progress: report, refresh_interval=60)
    async with app.run_test(size=(width, 24)) as pilot:
        await settle(app, pilot)
        await pilot.press("c")
        await settle(app, pilot)
        await pilot.press("end")
        lines = _screen_lines(app)
        screen = "\n".join(lines)
        assert "P " in screen and "73% left" in screen and "first" in lines[0]
        assert "[" not in next(l for l in lines if "P " in l)
        await pilot.press("enter", "enter", "left")
        lines = _screen_lines(app)
        assert "plan changed" in "\n".join(lines) and "first" in lines[0]
        await pilot.press("enter")
        assert app.query_one("#credits", DataTable).cursor_row == 3
        await pilot.press("enter")
        lines = _screen_lines(app)
        assert "plan changed" in "\n".join(lines) and "first" in lines[0]
        await pilot.press("end")
        assert "73% left" in str(app.query_one("#route-detail", Static).render())


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [80, 120])
async def test_main_footer_shows_agent_filter_and_omits_credit_limit(width):
    app = build_app(_make_snapshot, refresh_interval=60.0)
    async with app.run_test(size=(width, 24)) as pilot:
        await settle(app, pilot)
        routes_footer = _screen_lines(app)[-1]
        assert "a agent" in routes_footer
        assert "l limit" not in routes_footer and "credit pool" not in routes_footer
        await pilot.press("l")
        await pilot.pause()
        assert len(app.screen_stack) == 1

        await pilot.press("u")
        await settle(app, pilot)
        quotas_footer = _screen_lines(app)[-1]
        assert "a agent" in quotas_footer
        assert "l limit" not in quotas_footer and "credit pool" not in quotas_footer
        await pilot.press("l")
        await pilot.pause()
        assert len(app.screen_stack) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [120, 80, 48])
async def test_credit_keys_show_agent_and_limit_across_views_and_widths(width):
    app = build_app(_make_snapshot, credit_factory=lambda progress: _credit_report(), refresh_interval=60.0)
    async with app.run_test(size=(width, 24)) as pilot:
        await settle(app, pilot)
        await pilot.press("c")
        await settle(app, pilot)

        graph_keys = _screen_lines(app)[-1]
        assert "a agent" in graph_keys and "l limit" in graph_keys and "Enter log" in graph_keys

        await pilot.press("enter")
        await settle(app, pilot)
        log_keys = _screen_lines(app)[-1]
        assert "a agent" in log_keys and "l limit" in log_keys and "Enter graph" in log_keys

        if width > 48:
            await pilot.resize_terminal(48, 24)
            await settle(app, pilot)
            compact_log_keys = _screen_lines(app)[-1]
            assert "a agent" in compact_log_keys and "l limit" in compact_log_keys and "Enter graph" in compact_log_keys


@pytest.mark.asyncio
async def test_credit_graph_dense_keys():
    """Read the composed screen after real key events, including co-located observations."""
    from datetime import timedelta
    from time import perf_counter

    from agroute.validation import parse_timestamp
    from textual.events import Key

    report = _credit_report()
    row = report["periods"][0]
    end = parse_timestamp(row["end"])
    samples = [dict(at=end - timedelta(days=day), left=85, boundary=None, opening=50)
               for day in range(45, 0, -1)]
    samples += [dict(at=end - timedelta(milliseconds=20000-i), left=80, boundary=None, opening=50)
                for i in range(20000)]
    row.update(samples=samples, start=samples[0]["at"].isoformat())
    report.update(periods=[row], events=[])
    loads = []

    def load(progress):
        loads.append(True)
        return report

    app = build_app(_make_snapshot, credit_factory=load, refresh_interval=3600)
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(app, pilot)
        await pilot.press("c")
        await settle(app, pilot)
        await pilot.press("left")
        selected = len(samples) - 1
        for key, zoom in [(None, "1d"), ("+", "6h"), ("-", "1d"), ("-", "3d"),
                          ("-", "7d"), ("-", "21d"), ("-", "all")]:
            if key:
                await pilot.press(key)
            before = _screen_lines(app)
            assert f"· {zoom} · {selected}/{len(samples)}" in before[0]
            started = perf_counter()
            for _ in range(8):
                app.post_message(Key("left", None))
            await pilot.pause()
            after = _screen_lines(app)
            elapsed = perf_counter() - started
            print(f"{zoom} eight queued arrows to composed screen: {elapsed*1000:.1f} ms")
            assert before != after, "Eight exact readings passed with no visible change"
            selected -= 8
            assert f"· {zoom} · {selected}/{len(samples)}" in after[0]
            assert "●" in "\n".join(after[1:14])
            rail = next(line for line in after if "◆" in line)
            assert "2w" in rail and "◀" in rail
            if zoom in ("21d", "all"):
                assert "·" not in rail
            else:
                assert "·" in rail
        await pilot.press("right", "enter", "enter")
        assert f"· {selected + 1}/{len(samples)}" in _screen_lines(app)[0]
        assert len(loads) == 1


@pytest.mark.asyncio
async def test_credit_graph_pan_edges_resize():
    from datetime import timedelta

    from agroute.validation import parse_timestamp

    report = _credit_report()
    row = report["periods"][0]
    end = parse_timestamp(row["end"])
    samples = [dict(at=end - timedelta(hours=i), left=50+i/2, boundary=None, opening=50)
               for i in [96, 72, 48, 24, 12, 6, 0]]
    row.update(samples=samples, start=samples[0]["at"].isoformat())
    report.update(periods=[row], events=[])
    app = build_app(_make_snapshot, credit_factory=lambda progress: report, refresh_interval=3600)
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(app, pilot)
        await pilot.press("c")
        await settle(app, pilot)
        lines = _screen_lines(app)
        assert "1d · 7/7" in lines[0]
        screen = "\n".join(lines)
        assert "11-19 00:00" in screen and "11-20 00:00" in screen
        rail = next(line for line in lines if "◆" in line)
        assert "All" in rail and "━" in rail and "◆" in rail
        assert "+/- zoom" in lines[-1] and "PgUp/PgDn pan" in lines[-1]
        await pilot.press("left", "left", "left")
        lines = _screen_lines(app)
        assert "11-19 00:00" in "\n".join(lines) and "◆" in next(l for l in lines if "◆" in l)
        await pilot.press("left")
        lines = _screen_lines(app)
        assert "11-18 00:00" in "\n".join(lines) and "11-19 00:00" in "\n".join(lines)
        await pilot.press("pageup")
        lines = _screen_lines(app)
        assert "11-17 00:00" in "\n".join(lines) and "2/7" in lines[0]
        await pilot.press("pagedown", "+", "+")
        lines = _screen_lines(app)
        assert "6h · 3/7" in lines[0] and "11-17 21:00" in "\n".join(lines) and "11-18 03:00" in "\n".join(lines)
        await pilot.press("pageup")  # Skip hours without observations.
        assert "6h · 2/7" in _screen_lines(app)[0]
        await pilot.press("end")
        await pilot.resize_terminal(48, 16)
        await settle(app, pilot)
        lines = _screen_lines(app)
        assert "6h · 7/7" in lines[0] and "◆" in "\n".join(lines)
        assert "50% left ($25.00)" in str(app.query_one("#route-detail", Static).render())
        assert "Enter log" in lines[-1] and "PgUp" in lines[-1] and "a agent" in lines[-1] and "l limit" in lines[-1]


@pytest.mark.asyncio
async def test_credit_graph_dense_extrema_and_marks():
    from datetime import timedelta

    from agroute.validation import parse_timestamp

    report = _credit_report()
    row = report["periods"][0]
    end = parse_timestamp(row["end"])
    samples = [dict(at=end - timedelta(milliseconds=1000-i), left=50, boundary=None, opening=50)
               for i in range(1000)]
    samples[0].update(boundary="break")
    samples[125].update(opening=100, left=100)
    samples[333].update(left=0)
    samples[212].update(boundary="reset")
    samples[555].update(boundary="break", left=None)
    samples.insert(0, dict(at=end-timedelta(days=60), left=75, boundary=None, opening=50))
    row.update(samples=samples, start=samples[0]["at"].isoformat())
    report.update(periods=[row], events=[])
    app = build_app(_make_snapshot, credit_factory=lambda progress: report, refresh_interval=3600)
    async with app.run_test(size=(120, 24)) as pilot:
        await settle(app, pilot)
        await pilot.press("c")
        await settle(app, pilot)
        await pilot.press("-", "-", "-", "-", "-")
        lines = _screen_lines(app)
        assert "all · 1001/1001" in lines[0]
        assert "R " in "\n".join(lines)
        assert "$100" in lines[1] and _is_braille(lines[1])
        assert any(_is_braille(l) for l in lines[8:15]) and any("●" in l for l in lines[1:15])
        assert "50% left ($25.00)" in str(app.query_one("#route-detail", Static).render())
        assert all(line[60] == " " for line in lines[1:13])


def test_credit_graph_early_reset_without_reset_move_and_idle_sliding(tmp_path):
    from datetime import timedelta

    from agroute.credit_graph import GraphView, render, timeline
    from agroute.usage_history import read_usage_history

    router = Router(state_directory=tmp_path / "state")
    reset_at = "2027-01-02T21:51:50Z"
    for ts, used in [
        ("2027-01-01T17:17:05Z", 100.0),
        ("2027-01-01T22:23:39Z", 100.0),
        ("2027-01-01T22:54:32Z", 0.0),
        ("2027-01-01T23:47:07Z", 6.41),
    ]:
        router.usage_ingest("agy", json.dumps({"quota": {
            "gemini-weekly": {"remaining_fraction": round((100 - used) / 100, 6), "reset_time": reset_at}
        }}), now=ts)

    # Also record 12h of 30m idle session_5h probes (>2 full 5h windows) with sliding reset_at = now + 5h at 0% used,
    # followed by an active 15% probe with sliding reset_at = now + 5h.
    base_dt = tui_mod.parse_timestamp("2027-01-01T06:00:00Z")
    for step in range(25):  # 06:00 .. 18:00 UTC (12 hours)
        ts_dt = base_dt + timedelta(minutes=30 * step)
        sliding_dt = ts_dt + timedelta(hours=5)
        router.usage_ingest("agy", json.dumps({"quota": {
            "gemini-5h": {
                "remaining_fraction": 1.0,
                "reset_time": sliding_dt.isoformat().replace("+00:00", "Z"),
            }
        }}), now=ts_dt.isoformat().replace("+00:00", "Z"))
    active_dt = base_dt + timedelta(hours=12, minutes=20)
    router.usage_ingest("agy", json.dumps({"quota": {
        "gemini-5h": {
            "remaining_fraction": 0.85,
            "reset_time": (active_dt + timedelta(hours=5)).isoformat().replace("+00:00", "Z"),
        }
    }}), now=active_dt.isoformat().replace("+00:00", "Z"))

    report = read_usage_history(router.config, agent="agy", now="2027-01-02T00:00:00Z", graph=True)
    rows = sorted(report["periods"] + report["events"],
                  key=lambda r: tui_mod.parse_timestamp(r.get("end") or r["at"]), reverse=True)

    # 1. Weekly series: bracket-free E 22:54 tick + ┊ hairline at 22:54:32Z and NO upward Braille ramp across 22:23 -> 22:54.
    weekly_selected = next(r for r in rows if r["window"] == "weekly_7d" and "event" not in r)
    points, daily = timeline(rows, weekly_selected)
    assert [p["boundary"] for p in points] == [None, None, "early reset", None]
    view = GraphView(points, daily, len(points) - 1, zoom=5)
    lines = render(view, len(points) - 1, 80, 14)
    # Without token counts (agy), Burn and $/day collapse: rows 0..8 are main chart, 9 is └..┴, 10 is X-axis labels.
    assert "Burn" not in "\n".join(lines) and "/d" not in "\n".join(lines)
    x_rule = lines[9]
    x_labels = lines[10]
    assert "E 22:54" in x_labels and "[" not in x_labels and "]" not in x_labels
    n = 80 - 9
    begin, end = view.begin, view.end
    seconds = (end - begin).total_seconds()
    col_before = round((2 * n - 1) * (points[1]["at"] - begin).total_seconds() / seconds) // 2
    col_reset = round((2 * n - 1) * (points[2]["at"] - begin).total_seconds() / seconds) // 2
    assert col_reset - col_before >= 3
    assert x_rule[9 + col_reset] == "┴"
    assert any(row[9 + col_reset] == "┊" for row in lines[:9])
    # Every column strictly between the pre-reset 0%-left reading and the 100%-left early reset must stay blank
    # (no interpolated upward Braille ramp / diagonal steps; render() rstrips trailing spaces).
    plot_rows = [row.ljust(80) for row in lines[:9]]
    for col in range(col_before + 1, col_reset):
        assert all(row[9 + col] == " " for row in plot_rows), (col, [row[9 + col] for row in plot_rows])

    # 2. Idle 12h + first active probe session_5h series: no spurious E markers across >2 windows or first-use anchor.
    session_selected = next(r for r in rows if r["window"] == "session_5h")
    s_points, s_daily = timeline(rows, session_selected)
    assert len(s_points) == 26
    assert [p["boundary"] for p in s_points] == [None] * 26
    assert s_points[-1]["left"] == 85
    s_view = GraphView(s_points, s_daily, len(s_points) - 1, zoom=5)
    s_lines = render(s_view, len(s_points) - 1, 80, 14)
    assert "E" not in s_lines[10] and "┊" not in "\n".join(s_lines[:9])


def test_credit_graph_overview_week_snapping_and_no_early_reset_interpolation():
    from datetime import timedelta
    from agroute.credit_graph import GraphView, overview_capacity, render
    from agroute.validation import parse_timestamp

    # Width-adaptive week snapping with no upper cap and ultra-narrow fallback.
    assert overview_capacity(36)[0] == 6   # < 7 days raw fallback (6d)
    assert overview_capacity(48)[0] == 7   # 1w
    assert overview_capacity(80)[0] == 14  # 2w
    assert overview_capacity(120)[0] == 21 # 3w
    assert overview_capacity(122)[0] == 28 # 4w
    assert overview_capacity(160)[0] == 35 # 5w (no fixed cap)

    start = parse_timestamp("2026-12-01T00:00:00Z")
    # 40-day series with an early reset jump from 10% left to 98% left and daily spend.
    points = []
    daily = {}
    for d in range(40):
        at = start + timedelta(days=d, hours=12)
        daily[at.date()] = (d % 10 + 1) * 20
        if d == 28:
            points.append(dict(at=at, left=10, boundary=None, index=0, series=0,
                               pool="shared", window="weekly_7d", opening=100))
        elif d == 29:
            points.append(dict(at=at, left=98, boundary="early reset", index=0, series=0,
                               pool="shared", window="weekly_7d", opening=100))
        else:
            points.append(dict(at=at, left=80 - (d % 5) * 10, boundary=None, index=0, series=0,
                               pool="shared", window="weekly_7d", opening=100))

    view = GraphView(points, daily, len(points) - 1, zoom=3)  # 7d zoom
    # Check 80 cols -> 2w, peak $/d in gutter, left overflow arrow, no right arrow.
    lines_80 = render(view, len(points) - 1, 80, 17)
    screen_80 = "\n".join(lines_80)
    assert "2w" in screen_80 and "◀" in screen_80 and "▶" not in screen_80
    assert "$200/d ◀" in screen_80
    # Check 122 cols -> 4w, 36 cols -> 6d.
    screen_122 = "\n".join(render(view, len(points) - 1, 122, 17))
    screen_36 = "\n".join(render(view, len(points) - 1, 36, 17))
    assert "4w" in screen_122 and "◀" in screen_122
    assert "6d" in screen_36 and "◀" in screen_36

    # Without local token counts (no daily / no full), Burn and $/day collapse cleanly for more chart height.
    no_tokens_pts = [dict(at=p["at"], left=p["left"], boundary=p["boundary"], index=0, series=0,
                          pool="gemini", window="weekly_7d") for p in points]
    view_nt = GraphView(no_tokens_pts, {}, len(no_tokens_pts) - 1, zoom=3)
    nt_lines = render(view_nt, len(no_tokens_pts) - 1, 80, 17)
    nt_screen = "\n".join(nt_lines)
    assert "Burn" not in nt_screen and "/d" not in nt_screen
    # Main chart gets 2 more rows (Burn + $/day omitted) -> 12 rows before └ instead of 10.
    assert next(i for i, l in enumerate(nt_lines) if "└" in l) > next(i for i, l in enumerate(lines_80) if "└" in l)

    # Zoom to 7d centered around day 29 (early reset): no diagonal Braille across gap before early reset.
    view_er = GraphView(points, daily, 29, zoom=3)
    er_lines = render(view_er, 29, 80, 17)
    er_screen = "\n".join(er_lines)
    assert "E 12:00" in er_screen and "[" not in er_screen
    # Find the hairline column `┊` and verify columns strictly between day 28 and day 29 have no curve.
    hairline_col = er_lines[2].index("┊")
    pre_col = hairline_col - 5
    for row in er_lines[1:9]:
        assert not _is_braille(row[pre_col:hairline_col]), row[pre_col:hairline_col]


@pytest.mark.asyncio
async def test_credit_graph_overview_panning_arrows_and_auto_follow():
    from datetime import timedelta
    from agroute.validation import parse_timestamp

    report = _credit_report()
    row = report["periods"][0]
    end = parse_timestamp(row["end"])
    samples = [dict(at=end - timedelta(days=34 - d), left=90 - (d % 7) * 10, boundary=None, opening=100)
               for d in range(35)]
    daily = {(end - timedelta(days=34 - d)).date(): (d + 1) * 10 for d in range(35)}
    row.update(samples=samples, start=samples[0]["at"].isoformat(), daily=daily)
    report.update(periods=[row], events=[])

    app = build_app(_make_snapshot, credit_factory=lambda progress: report, refresh_interval=3600)
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(app, pilot)
        await pilot.press("c")
        await settle(app, pilot)
        screen = "\n".join(_screen_lines(app))
        rail = next(line for line in _screen_lines(app) if "◆" in line or ("2w" in line and "╵" in line))
        assert "2w" in rail and "◀" in rail and "▶" not in rail
        assert "$350/d ◀" in screen

        # Direct overview pan `[` pages earlier by 2w (14d), showing both `◀` and `▶`.
        await pilot.press("[")
        await settle(app, pilot)
        screen = "\n".join(_screen_lines(app))
        rail = next(line for line in _screen_lines(app) if "2w" in line and "╵" in line)
        assert "◀" in rail and "▶" in rail
        assert "$210/d ◀" in screen

        # Another `[` reaches the earliest span (`▶` only, no `◀`).
        await pilot.press("[")
        await settle(app, pilot)
        rail = next(line for line in _screen_lines(app) if "2w" in line and "╵" in line)
        assert "◀" not in rail and "▶" in rail

        # `]` pages forward again; `End` jumps to latest and auto-follows overview to right edge.
        await pilot.press("]")
        await settle(app, pilot)
        assert "◀" in "\n".join(_screen_lines(app))
        await pilot.press("end")
        await settle(app, pilot)
        rail = next(line for line in _screen_lines(app) if "2w" in line and "╵" in line)
        assert "◀" in rail and "▶" not in rail and "35/35" in _screen_lines(app)[0]

        # `Home` jumps to first reading and auto-follows overview to left edge.
        await pilot.press("home")
        await settle(app, pilot)
        rail = next(line for line in _screen_lines(app) if "2w" in line and "╵" in line)
        assert "1/35" in _screen_lines(app)[0] and "◀" not in rail and "▶" in rail

        # Stepping right (`→`) and paging (`PgDn`) past the right edge of 2w slides overview automatically.
        await pilot.press(*(["right"] * 14))
        await settle(app, pilot)
        rail = next(line for line in _screen_lines(app) if "2w" in line and "╵" in line)
        assert "15/35" in _screen_lines(app)[0] and "◀" in rail and "▶" in rail
        await pilot.press("pagedown", "pagedown", "pagedown")
        await settle(app, pilot)
        rail = next(line for line in _screen_lines(app) if "2w" in line and "╵" in line)
        assert "◀" in rail and "▶" in rail
        await pilot.press("end")
        await settle(app, pilot)
        rail = next(line for line in _screen_lines(app) if "2w" in line and "╵" in line)
        assert "◀" in rail and "▶" not in rail


@pytest.mark.asyncio
async def test_credit_graph_view_scoped_footer_omits_route_and_quota_filters():
    app = build_app(_make_snapshot, credit_factory=lambda progress: _credit_report(), refresh_interval=60.0)
    async with app.run_test(size=(120, 24)) as pilot:
        await settle(app, pilot)
        await pilot.press("c")
        await settle(app, pilot)
        footer = _screen_lines(app)[-1]
        assert "a agent" in footer and "l limit" in footer and "[/] weeks" in footer
        for omitted in ("p repo", "m model", "s state", "h history", "H role", "P probe", "S states"):
            assert omitted not in footer


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [48, 80, 120])
async def test_footer_never_clips_mid_label_across_views_and_widths(width):
    app = build_app(_make_snapshot, credit_factory=lambda progress: _credit_report(), refresh_interval=60.0)
    async with app.run_test(size=(width, 24)) as pilot:
        await settle(app, pilot)
        for view_key in (None, "u", "c", "enter"):
            if view_key:
                await pilot.press(view_key)
                await settle(app, pilot)
            footer_widget = app.query_one("Footer")
            rendered_keys = [
                f"{child.key_display} {child.description}".strip()
                for child in footer_widget.children
                if child.display
            ]
            footer_text = _screen_lines(app)[-1]
            for label in rendered_keys:
                assert label in footer_text, (width, view_key, label, footer_text)
            assert footer_text.rstrip() == footer_text or len(footer_text.rstrip()) <= width
            # Verify no trailing partial token such as `[/] week`, `r ref`, or trailing single letter `u`.
            assert not footer_text.rstrip().endswith(("week", "ref", " u", " c", " r", " q"))


def test_overview_fits_raw_capacity_and_all_28_day_labels():
    from datetime import timedelta
    from agroute.credit_graph import GraphView, overview_capacity, render
    from agroute.validation import parse_timestamp

    start = parse_timestamp("2026-01-01T12:00:00Z")
    pts = [dict(at=start + timedelta(days=d), left=80, boundary=None, index=0, series=0,
                pool="shared", window="weekly_7d", opening=100) for d in range(28)]

    # 16 days fit raw capacity (17) at 80 cols -> All with no overflow arrows (snaps to 14 only when > 17).
    assert overview_capacity(80, total_days=16)[0] == 16
    assert overview_capacity(80, total_days=18)[0] == 14
    v16 = GraphView(pts[:16], {}, 15, zoom=3)
    s16 = "\n".join(render(v16, 15, 80, 12))
    assert "All" in s16 and "◀" not in s16 and "▶" not in s16
    assert "01-01" in s16 and " 02 " in s16 and " 16" in s16

    # 28-day All rail at 122 cols shows day 01-01 followed cleanly by 02, 03, ..., 28 without skipping day 2.
    v28 = GraphView(pts, {}, 27, zoom=3)
    lines28 = render(v28, 27, 122, 12)
    labels28 = lines28[-1]
    assert "All" in lines28[-2] and "◀" not in lines28[-2]
    assert "01-01 02 03 04" in labels28 and "28" in labels28


@pytest.mark.asyncio
async def test_sparse_overview_pan_keeps_cursor_and_48col_early_reset_detail():
    from datetime import timedelta
    from agroute.validation import parse_timestamp

    report = _credit_report()
    row = report["periods"][0]
    start = parse_timestamp("2026-12-01T12:00:00Z")
    end = start + timedelta(days=34)
    # Sparse readings only on day 1 and day 35, with early reset + priced work on day 35.
    samples = [
        dict(at=start, left=90, boundary=None, opening=100),
        dict(at=end - timedelta(hours=4), left=20, boundary=None, opening=100),
        dict(at=end, left=86, boundary="early reset", start=end - timedelta(hours=3),
             full=120.0, points=14.0, work=16.8, hours=3.0, burn_change=-12.0, change=14.0),
    ]
    daily = {end.date(): 16.8}
    row.update(samples=samples, start=samples[0]["at"].isoformat(), end=end.isoformat(), daily=daily)
    report.update(periods=[row], events=[])

    app = build_app(_make_snapshot, credit_factory=lambda progress: report, refresh_interval=3600)
    async with app.run_test(size=(80, 24)) as pilot:
        await settle(app, pilot)
        await pilot.press("c")
        await settle(app, pilot)
        rail = next(line for line in _screen_lines(app) if "2w" in line and "╵" in line)
        assert "◆" in rail and "━" in rail

        # Direct `[` across empty middle weeks jumps to the earlier observation and keeps ◆ and ━ visible.
        await pilot.press("[")
        await settle(app, pilot)
        rail = next(line for line in _screen_lines(app) if "2w" in line and "╵" in line)
        assert "◆" in rail and "━" in rail and "1/3" in _screen_lines(app)[0]

        # Direct `]` across empty middle weeks jumps back to day 35 and keeps ◆ and ━ visible.
        await pilot.press("]")
        await settle(app, pilot)
        rail = next(line for line in _screen_lines(app) if "2w" in line and "╵" in line)
        assert "◆" in rail and "━" in rail and "2/3" in _screen_lines(app)[0]

        # Move to the early-reset reading (3/3) and resize to 48 cols:
        # #detail-pane keeps Time, Event, Quota, Ceil, Rate, Burn, Day visible without clipping.
        await pilot.press("end")
        await pilot.resize_terminal(48, 24)
        await settle(app, pilot)
        screen = "\n".join(_screen_lines(app))
        assert "E 12:00" in screen and "┊" in screen
        detail = str(app.query_one("#route-detail", Static).render())
        for expected in ("12:00 UTC", "E early reset", "86% left", "$120.00", "14p/$16.80", "Burn", "-12% vs prior", "Day $16.80"):
            assert expected in detail, (expected, detail)
        # Ensure all lines inside #detail-pane fit within its height without vertical clipping.
        pane = app.query_one("#detail-pane")
        assert pane.max_scroll_y == 0
