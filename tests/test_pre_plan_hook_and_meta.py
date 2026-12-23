"""Plan admission at the CLI, Python API, subprocess and durable-store boundaries."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from conftest import trusted_router, write_howhard_payload_decision

from agroute import AgRouteError, Router, load_config
from agroute.cli import main
from agroute.route_store import read_reservation_snapshot, read_route_records
from agroute.routes import mint_route_id
from agroute.tui import _modal_detail

NOW = "2026-12-15T12:00:00Z"
RECEIPT = {"decision_id": "a" * 64, "chosen": {"model": "codex/gpt-5.4", "effort": "high"},
           "selection": {"cap_met": True, "needs_review": False}}


def setup_router(root, script=None, *, timeout=10, extra=""):
    argv = []
    if script is not None:
        (root / "admit.py").write_text(script)
        argv = [sys.executable, "admit.py"]
    config = root / "agroute.toml"
    config.write_text(f"[hooks]\npre_plan = {json.dumps(argv)}\npre_plan_timeout_seconds = {timeout}\n{extra}")
    (root / "decision.json").write_text(json.dumps(RECEIPT))
    return trusted_router(config, state_directory=root / "state", include_user_config=False)


def flags(root):
    return ["--config", str(root / "agroute.toml"), "--state-dir", str(root / "state"),
            "--no-user-config", "--now", NOW]


def cli_plan(root):
    return ["plan", *flags(root), "--host", "agy", "--include-agents", "codex",
            "--pid", str(os.getpid()), "--decision", str(root / "decision.json"), "--json"]


def plan(router, **kwargs):
    return router.plan("agy", RECEIPT, include_agents=["codex"], pid=os.getpid(), now=NOW, **kwargs)


@pytest.mark.parametrize("args,error", [
    (["--meta", "a=b", "--meta", "a=c"], "duplicate --meta key 'a'"),
    (["--meta", "word"], "--meta expected 'KEY=VALUE', got 'word'"),
    (["--meta", "=value"], "meta key"),
    (["--meta", "key="], "meta.key"),
    (["--meta", "a=b\tc"], "printable"),
])
def test_cli_meta_errors_precede_state_and_hook(tmp_path, capsys, args, error):
    setup_router(tmp_path, "raise SystemExit('unexpected hook')")
    assert main(cli_plan(tmp_path) + args) == 1
    assert error in capsys.readouterr().err
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize("meta", [[], False, 0, "", [(1, 2)], {1: "value"}, {"": "value"},
                                  {"é": "x"}, {"a/b": "c"}, {" k": "v"}, {"a" * 65: "v"},
                                  {"key": ""}, {"key": 1}, {"key": " x"}, {"key": "x "},
                                  {"key": "a\0b"}, {"key": "a\x7fb"}, {"key": "x" * 1025},
                                  {str(i): "x" for i in range(33)}])
def test_api_rejects_invalid_meta_before_hook(tmp_path, meta):
    router = setup_router(tmp_path, "raise SystemExit('unexpected hook')")
    with pytest.raises(AgRouteError, match="meta"):
        plan(router, meta=meta)
    assert not (tmp_path / "state").exists()


def test_cli_meta_round_trip_and_offline_continuation(tmp_path, capsys):
    router = setup_router(tmp_path)
    assert main(cli_plan(tmp_path) + ["--meta", "ticket=abc", "--meta", "filter=a=b"]) == 0
    result = json.loads(capsys.readouterr().out)
    rid = result["route_id"]
    expected = {"ticket": "abc", "filter": "a=b"}
    assert result["meta"] == expected
    assert read_route_records(router.config.state_root)[0]["meta"] == expected
    assert main(["list", *flags(tmp_path), "--current-repo", "--json"]) == 0
    row, = json.loads(capsys.readouterr().out)["routes"]
    assert row["meta"] == expected
    assert main(["show", rid, *flags(tmp_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["meta"] == expected
    assert main(["show", rid, *flags(tmp_path)]) == 0
    assert "Meta: filter=a=b, ticket=abc" in capsys.readouterr().out
    assert "Meta: filter=a=b, ticket=abc" in _modal_detail(row)
    closed = router.close_route(rid, switched_to="codex/gpt-5.4", effort="high", now=NOW)
    assert router.show_route(closed["continuation_route_id"], now=NOW)["meta"] == {}
    assert router.show_route(rid, now=NOW)["meta"] == expected


def test_switched_continuation_skips_pre_plan_and_projects_active_route(tmp_path, capsys):
    router = setup_router(tmp_path)
    parent = plan(router, meta={"ticket": "abc"}, role="Builder", session_id="owner-1")
    setup_router(tmp_path, "raise SystemExit('offline continuation must skip pre_plan')")
    assert main(["close", parent["route_id"], *flags(tmp_path), "--switched-to", "codex/gpt-5.4",
                 "--effort", "high", "--json"]) == 0
    closed = json.loads(capsys.readouterr().out)
    cont_id = closed["continuation_route_id"]
    assert router.show_route(cont_id, now=NOW)["decision_id"] is None
    assert router.show_route(cont_id, now=NOW)["meta"] == {}
    setup_router(tmp_path, CAPTURE)
    assert main([*cli_plan(tmp_path), "--meta", "ticket=next"]) == 0
    capsys.readouterr()
    active, = json.loads((tmp_path / "payload.json").read_text())["active_routes"]
    assert active["route_id"] == cont_id
    assert active["decision_id"] is None
    assert active["meta"] == {}
    assert active["route_status"] == "routed"
    assert active["role"] == "Builder"
    assert active["owner_session"] == {"host": "agy", "session_id": "owner-1"}


def test_identity_and_metadata_boundaries(tmp_path):
    router = setup_router(tmp_path)
    args = (NOW, RECEIPT["decision_id"], "agy", "codex", "gpt-5.4", "high")
    legacy = "route-" + hashlib.sha256(":".join(args).encode()).hexdigest()[:12]
    empty = plan(router)
    assert empty["meta"] == {}
    assert empty["route_id"] == mint_route_id(*args, meta={}) == legacy
    assert "meta" not in read_route_records(router.config.state_root)[0]
    assert router.show_route(legacy, now=NOW)["meta"] == {}
    meta = {**{str(i): "é" * 1024 for i in range(31)}, "A._-" * 16: "ok"}
    tagged = plan(router, meta=meta)
    assert tagged["meta"] == meta
    assert tagged["route_id"] == mint_route_id(*args, meta=dict(reversed(meta.items())))
    changed = plan(router, meta={"ticket": "new"})
    replacement = plan(router, meta={"ticket": "replacement"}, replaces=tagged["route_id"])
    assert len({legacy, tagged["route_id"], changed["route_id"], replacement["route_id"]}) == 4
    assert router.show_route(tagged["route_id"], now=NOW)["superseded_by"] == replacement["route_id"]
    assert router.show_route(replacement["route_id"], now=NOW)["meta"] == {"ticket": "replacement"}


@pytest.mark.parametrize("toml", ['hooks = false', '[hooks]\nunknown = 1', '[hooks]\npre_plan = "run"',
                                  '[hooks]\npre_plan = [1]', '[hooks]\npre_plan = ["ok", ""]',
                                  *[f"[hooks]\npre_plan_timeout_seconds = {s}"
                                    for s in ("true", '"1"', "0", "-1", "300.1", "nan", "inf")]])
def test_invalid_hooks(tmp_path, toml):
    config = tmp_path / "agroute.toml"
    config.write_text(toml)
    with pytest.raises(AgRouteError, match="hooks"):
        load_config(config, include_user_config=False)


def test_hook_layers_config_show_and_set_plan(tmp_path, capsys, monkeypatch):
    assert load_config(include_user_config=False).hooks == {"pre_plan": [], "pre_plan_timeout_seconds": 10.0}
    config = tmp_path / "agroute.toml"
    user = tmp_path / "user.toml"
    monkeypatch.setenv("AGROUTE_USER_CONFIG", str(user))
    user.write_text('[hooks]\npre_plan = ["user-command"]\npre_plan_timeout_seconds = 30\n')
    config.write_text("[hooks]\npre_plan_timeout_seconds = 300\n")
    assert load_config(config).hooks == {"pre_plan": ["user-command"], "pre_plan_timeout_seconds": 300.0}
    section = '# project policy\n[hooks]\npre_plan = [] # disabled here\n'
    config.write_text(section)
    args = ["--config", str(config), "--state-dir", str(tmp_path / "state"), "--json"]
    assert main(["config", "set-plan", "codex", "pro-200", "--project", *args]) == 0
    capsys.readouterr()
    assert section in config.read_text()
    assert main(["config", "show", *args]) == 0
    assert json.loads(capsys.readouterr().out)["hooks"] == {"pre_plan": [], "pre_plan_timeout_seconds": 30.0}
    # Invalid lower-layer values are still rejected when a project overrides them.
    user.write_text('[hooks]\npre_plan = false\n')
    with pytest.raises(AgRouteError, match="user config.hooks.pre_plan"):
        load_config(config)


CAPTURE = """import json, os, sys
from pathlib import Path
p = json.load(sys.stdin)
assert os.environ["AGROUTE_IN_PRE_PLAN"] == "1"
Path("payload.json").write_text(json.dumps(p))
print(json.dumps({"warnings": [" inspect ", "second"]}))
"""


def test_hook_payload_projected_open_routes_and_warnings(tmp_path):
    router = setup_router(tmp_path, CAPTURE, extra='[profiles.focus]\ninclude_agents = ["codex"]\n')
    first = plan(router, meta={"ticket": "first"}, role="Builder", session_id="first-owner")
    p = json.loads((tmp_path / "payload.json").read_text())
    assert p["active_routes"] == []
    assert p["prompt"] is p["profile"] is p["subagent_type"] is p["replaces"] is None
    closed = plan(router, meta={"done": "yes"})
    router.close_route(closed["route_id"], status="done", now=NOW)
    old_row = router.show_route(first["route_id"], now=NOW)
    result = plan(router, meta={"ticket": "next"}, prompt="Review the parser", role="Reviewer", profile="focus",
                  subagent_type="general", workspace="inherit", replaces=first["route_id"], session_id="second-owner")
    assert result["warnings"][-2:] == ["pre_plan: inspect", "pre_plan: second"]
    fields = ("route_id", "decision_id", "host_agent", "target_agent", "model", "qualified_model", "effort",
              "execution_mode", "route_status", "run_state", "role", "profile", "meta", "owner_session", "created_at")
    assert old_row["role"] == "Builder"
    assert json.loads((tmp_path / "payload.json").read_text()) == {
        "format": "agroute-pre-plan-v1", "evaluated_at": NOW, "capture_root": str(tmp_path),
        "state_root": str(tmp_path / "state"), "host_agent": "agy", "target_agent": "codex", "execution_mode": "cli",
        "profile": "focus", "decision_id": RECEIPT["decision_id"], "howhard_cell": RECEIPT["chosen"],
        "resolved_target": {"agent": "codex", "model": "gpt-5.4", "effort": "high", "surface": "cli"},
        "needs_review": False, "cap_met": True, "role": "Reviewer", "subagent_type": "general",
        "workspace": "inherit", "replaces": first["route_id"], "prompt": "Review the parser", "meta": {"ticket": "next"},
        "owner_session": {"host": "agy", "session_id": "second-owner"}, "owner_process": result["owner_process"],
        "active_routes": [{key: old_row[key] for key in fields}],
    }
    assert result["owner_process"]["pid"] == os.getpid()


@pytest.mark.parametrize("output", ["", "plain text", '{"format":"custom-result-v1","admitted":true}',
                                    '{"warnings":"message"}'])
def test_zero_exit_admits_without_warnings(tmp_path, output):
    router = setup_router(tmp_path, f"print({output!r})")
    result = plan(router)
    assert not any(w.startswith("pre_plan:") for w in result["warnings"])
    assert read_route_records(router.config.state_root)[0]["route_id"] == result["route_id"]


@pytest.mark.parametrize("script,timeout,detail", [
    ("import sys\nprint('fallback')\nprint('policy refused', file=sys.stderr)\nsys.exit(1)", 10, "refused admission: policy refused"),
    ("print('reason from stdout')\nraise SystemExit(2)", 10, "refused admission: reason from stdout"),
    ("raise SystemExit(3)", 10, "exited with status 3"),
    ("import time\ntime.sleep(5)", 0.1, "timed out after 0.1s"),
    (None, 10, "failed to execute pre_plan hook"),
])
def test_hook_failures_leave_fresh_store_unclaimed(tmp_path, capsys, script, timeout, detail):
    router = setup_router(tmp_path, script, timeout=timeout)
    if script is None:
        router.config.config_path.write_text('[hooks]\npre_plan = ["missing-admission-command"]\n')
        trusted_router(router.config.config_path, state_directory=tmp_path / "state", include_user_config=False)
    assert main(cli_plan(tmp_path)) == 1
    assert detail in capsys.readouterr().err
    assert sorted(p.name for p in router.config.state_root.iterdir()) == ["pre_plan.lock"]
    assert not router.config.identity_path.exists()


def test_refusal_keeps_existing_route_reservation_and_database(tmp_path, capsys, monkeypatch):
    from agroute.adapters import get_adapter

    extra = '[agents.codex]\nplan = "plus-20"\nusage_stale_after_seconds = 1\n'
    initial = setup_router(tmp_path, extra=extra)
    receipt = {**RECEIPT, "chosen": {**RECEIPT["chosen"], "needed_credit_usd": 1}}
    parent = initial.plan("agy", receipt, now=NOW, include_agents=["codex"], pid=os.getpid())
    root = initial.config.state_root
    # This receipt is an uncached decision summary when the hook inspects active routes.
    write_howhard_payload_decision(tmp_path / "howhard", RECEIPT["decision_id"], RECEIPT)
    before = (root / "routes.sqlite3").read_bytes()
    before_usage = (root / "usage.json").read_bytes()
    held = read_reservation_snapshot(root)
    assert json.loads(held)["reservations"][0]["route_id"] == parent["route_id"]
    monkeypatch.setattr(
        get_adapter("codex"),
        "probe_usage",
        lambda cwd: {"session_5h": {"used_pct": 25, "reset_at": "2026-12-15T17:05:00Z"}},
    )
    setup_router(tmp_path, "raise SystemExit('cannot replace')", extra=extra)
    (tmp_path / "decision.json").write_text(json.dumps(receipt))
    args = cli_plan(tmp_path)
    later = "2026-12-15T12:05:00Z"
    args[args.index(NOW)] = later  # forces a probe that could release credit
    assert main([*args, "--replaces", parent["route_id"], "--meta", "new=yes"]) == 1
    assert "pre_plan hook refused admission: cannot replace" in capsys.readouterr().err
    assert (root / "routes.sqlite3").read_bytes() == before
    assert (root / "usage.json").read_bytes() == before_usage
    assert read_reservation_snapshot(root) == held
    assert initial.show_route(parent["route_id"], now=NOW)["route_status"] == "routed"

    admit_hook = """import json, sys
from pathlib import Path
p = json.load(sys.stdin)
raw = json.loads(Path(p["state_root"], "usage.json").read_text())
assert raw["agents"]["codex"]["session_5h"]["used_pct"] == 0
"""
    setup_router(tmp_path, admit_hook, extra=extra)
    (tmp_path / "decision.json").write_text(json.dumps(receipt))
    assert main([*args, "--replaces", parent["route_id"], "--meta", "new=yes"]) == 0
    admitted = json.loads(capsys.readouterr().out)
    assert (root / "usage.json").read_bytes() != before_usage
    committed_codex = json.loads((root / "usage.json").read_text())["agents"]["codex"]
    assert committed_codex["session_5h"]["used_pct"] == 25
    assert committed_codex["updated_at"] == later
    assert committed_codex["probe"]["succeeded_at"] == later
    assert [r["route_id"] for r in json.loads(read_reservation_snapshot(root))["reservations"]] == [
        admitted["route_id"]
    ]


@pytest.mark.parametrize("mutation", ["usage_set", "reservation_close"])
def test_concurrent_quota_change_during_pre_plan_fails_closed(tmp_path, capsys, monkeypatch, mutation):
    from agroute.adapters import get_adapter

    extra = '[agents.codex]\nplan = "plus-20"\nusage_stale_after_seconds = 1\n'
    initial = setup_router(tmp_path, extra=extra)
    receipt = {**RECEIPT, "chosen": {**RECEIPT["chosen"], "needed_credit_usd": 1}}
    parent = initial.plan("agy", receipt, now=NOW, include_agents=["codex"], pid=os.getpid())
    root = initial.config.state_root
    write_howhard_payload_decision(tmp_path / "howhard", RECEIPT["decision_id"], RECEIPT)
    monkeypatch.setattr(
        get_adapter("codex"),
        "probe_usage",
        lambda cwd: {"session_5h": {"used_pct": 15, "reset_at": "2026-12-15T17:05:00Z"}},
    )
    if mutation == "usage_set":
        cmd = [sys.executable, "-m", "agroute", "usage", "set", "--agent", "codex",
               "--session-used-pct", "42", *flags(tmp_path)]
    else:
        cmd = [sys.executable, "-m", "agroute", "close", parent["route_id"],
               "--status", "cancelled", *flags(tmp_path)]
    hook = f"""import os, subprocess
from pathlib import Path
env = {{k: v for k, v in os.environ.items() if k != "AGROUTE_IN_PRE_PLAN"}}
subprocess.run({cmd!r}, check=True, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
Path("concurrent_usage.bytes").write_bytes(Path({str(root)!r}, "usage.json").read_bytes())
"""
    setup_router(tmp_path, hook, extra=extra)
    (tmp_path / "decision.json").write_text(json.dumps(receipt))
    before_routes = read_route_records(root)
    args = cli_plan(tmp_path)
    args[args.index(NOW)] = "2026-12-15T12:05:00Z"
    assert main([*args, "--meta", "ticket=conflict"]) == 1
    assert "plan: quota state changed during pre_plan admission; retry planning" in capsys.readouterr().err
    assert (root / "usage.json").read_bytes() == (tmp_path / "concurrent_usage.bytes").read_bytes()
    if mutation == "usage_set":
        assert json.loads((root / "usage.json").read_text())["agents"]["codex"]["session_5h"]["used_pct"] == 42
        assert read_route_records(root) == before_routes
    else:
        assert json.loads((root / "usage.json").read_text())["agents"]["codex"]["session_5h"]["used_pct"] == 0
        records = read_route_records(root)
        assert [r.get("close_status", "plan") for r in records] == ["plan", "cancelled"]


def test_readonly_pre_plan_lock_fails_preflight_before_probe(tmp_path, monkeypatch):
    from agroute.adapters import get_adapter

    router = setup_router(tmp_path, extra='[agents.codex]\nusage_stale_after_seconds = 1\n')
    plan(router)
    lock_path = router.config.state_root / "pre_plan.lock"
    assert lock_path.is_file()
    monkeypatch.setattr(
        get_adapter("codex"),
        "probe_usage",
        lambda cwd: (_ for _ in ()).throw(AssertionError("probe ran before writable preflight")),
    )
    real_access = os.access
    monkeypatch.setattr(
        os,
        "access",
        lambda p, mode, *a, **kw: False if (Path(p) == lock_path and mode & os.W_OK) else real_access(p, mode, *a, **kw),
    )
    with pytest.raises(AgRouteError, match=r"pre_plan\.lock"):
        router.plan("agy", RECEIPT, include_agents=["codex"], pid=os.getpid(), now="2026-12-15T12:05:00Z")


def test_profile_and_credit_refusals_precede_hook(tmp_path):
    router = setup_router(tmp_path, CAPTURE, extra=(
        '[profiles.other]\ninclude_agents = ["agy"]\n[agents.codex]\nplan = "plus-20"\n'
    ))
    with pytest.raises(AgRouteError, match="profile"):
        router.plan("agy", RECEIPT, now=NOW, profile="other")
    costly = {**RECEIPT, "chosen": {**RECEIPT["chosen"], "needed_credit_usd": 1000}}
    with pytest.raises(AgRouteError, match="exceeding remaining credit"):
        router.plan("agy", costly, now=NOW, include_agents=["codex"])
    assert not (tmp_path / "payload.json").exists()
    assert not (router.config.state_root / "store.json").exists()


def test_hook_sees_host_affinity_target_and_review_route(tmp_path):
    router = setup_router(tmp_path, CAPTURE, extra='[routing]\nhost_affinity_epsilon = 0.5\n')
    receipt = {**RECEIPT, "selection": {"needs_review": True, "cap_met": False}, "candidates": [
        {**RECEIPT["chosen"], "J": 2.0}, {"model": "agy/gemini-2.5-flash", "effort": "medium", "J": 2.1},
    ]}
    first = router.plan("agy", receipt, pid=os.getpid(), now=NOW)
    assert first["host_affinity_applied"]
    payload = json.loads((tmp_path / "payload.json").read_text())
    assert payload["execution_mode"] == "native" and payload["target_agent"] == "agy"
    assert payload["howhard_cell"] == {"model": "agy/gemini-2.5-flash", "effort": "medium"}
    assert payload["resolved_target"] == first["resolved_target"]
    assert payload["needs_review"] is True and payload["cap_met"] is False
    plan(router)
    row, = json.loads((tmp_path / "payload.json").read_text())["active_routes"]
    assert row["route_id"] == first["route_id"] and row["route_status"] == "review"


def test_fresh_hook_can_list_without_creating_database(tmp_path):
    write_howhard_payload_decision(tmp_path / "howhard", RECEIPT["decision_id"], RECEIPT)
    hook = f'''import subprocess, sys
subprocess.run([sys.executable, "-m", "agroute", "list", "--json", *{flags(tmp_path)!r}], check=True)
raise SystemExit("fresh refusal")
'''
    router = setup_router(tmp_path, hook)
    with pytest.raises(AgRouteError, match="fresh refusal"):
        plan(router)
    assert not (router.config.state_root / "routes.sqlite3").exists()
    assert not (router.config.state_root / "store.json").exists()


def test_hook_may_read_routes_and_refuses_recursive_plan(tmp_path):
    router = setup_router(tmp_path)
    parent = plan(router)
    hook = f'''import json, sqlite3, subprocess, sys
from pathlib import Path
p = json.load(sys.stdin)
with sqlite3.connect(Path(p["state_root"], "routes.sqlite3").as_uri() + "?mode=ro", uri=True) as db:
    assert db.execute("SELECT count(*) FROM route_events").fetchone()[0] == 1
base = [sys.executable, "-m", "agroute"]
for args in {[["list", "--current-repo", "--json", *flags(tmp_path)],
              ["show", parent["route_id"], *flags(tmp_path)], ["usage", "show", *flags(tmp_path)]]!r}:
    subprocess.run(base + args, check=True, stdout=subprocess.PIPE, timeout=4)
nested = subprocess.run(base + {cli_plan(tmp_path)!r}, capture_output=True, text=True, timeout=4)
assert nested.returncode == 1 and "refusing recursive agr plan invocation inside pre_plan hook" in nested.stderr
'''
    router = setup_router(tmp_path, hook, timeout=20)
    assert plan(router, meta={"nested": "yes"})["route_id"] != parent["route_id"]


def test_parallel_planners_cannot_both_admit_the_same_ticket(tmp_path):
    hook = '''import json, sys, time
from pathlib import Path
p = json.load(sys.stdin)
if any(r["meta"].get("ticket") == p["meta"]["ticket"] for r in p["active_routes"]):
    raise SystemExit("ticket already active")
Path("entered").touch()
time.sleep(0.6)
'''
    router = setup_router(tmp_path, hook)
    router.usage_set("codex", session_used_pct=5, now=NOW)
    args = [sys.executable, "-m", "agroute", *cli_plan(tmp_path), "--meta", "ticket=shared"]
    with subprocess.Popen(args + ["--meta", "worker=a"], stdout=subprocess.PIPE, stderr=subprocess.PIPE) as first:
        deadline = time.monotonic() + 5
        while not (tmp_path / "entered").exists() and first.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert (tmp_path / "entered").exists()
        second = subprocess.run(args + ["--meta", "worker=b"], capture_output=True, timeout=10)
        stdout, stderr = first.communicate(timeout=10)
    assert first.returncode == 0, stderr
    assert second.returncode == 1 and b"ticket already active" in second.stderr
    record, = read_route_records(router.config.state_root)
    assert record["route_id"] == json.loads(stdout)["route_id"]
