"""The route journal is the local Fireworks meter. Admission shares the plan publication lock."""

from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
import json
import os

from .adapters import OpenHandsAdapter
from .pricing import unwritten_cache_rates
from .route_store import ROUTE_ATTACH_FORMAT, ROUTE_CLOSE_FORMAT, ROUTE_ENDED_FORMAT, read_route_records
from .validation import AgRouteError, format_timestamp, keys, number, parse_timestamp, table


def configure(cfg, raw):
    if cfg["native_candidates"] or cfg["cli_candidates"] or cfg["prices"]:
        raise AgRouteError("agents.openhands: use meter for the fixed Fireworks worker")
    if not cfg["enabled"]:
        return
    where = "agents.openhands.meter"
    table(raw, where)
    keys(raw, ["cap_usd", "reserve_usd", "window_seconds", "input", "cache_read", "output"], where=where)
    meter = {k: number(v, f"{where}.{k}", positive=True, maximum=10**9) for k, v in raw.items()}
    if meter["reserve_usd"] > meter["cap_usd"] or not meter["window_seconds"].is_integer():
        raise AgRouteError(f"{where}: reservation must fit cap and window must be whole seconds")
    cfg["meter"] = meter
    model = OpenHandsAdapter.model
    cfg["cli_candidates"] = [{"model": model, "effort": None}]
    cfg["prices"][model] = unwritten_cache_rates(meter["input"], meter["output"], meter["cache_read"])


def events(root, window, *, exclude=()):
    """Convert route transitions into signed USD changes to paid and held amounts."""
    changes = defaultdict(lambda: [Decimal(0), Decimal(0)])
    plans = {}
    launched = set()
    for row in read_route_records(root):
        rid = row.get("route_id")
        kind = row.get("format")
        if kind == "agroute-route-v1" and row.get("meter"):
            plans[rid] = row
            changes[parse_timestamp(row["created_at"])][1] += Decimal(str(row["meter"]["reserve_usd"]))
        elif rid in plans:
            if kind == ROUTE_ATTACH_FORMAT and row.get("worker_process"):
                launched.add(rid)
            elif kind == ROUTE_CLOSE_FORMAT and rid not in launched:
                changes[parse_timestamp(row["closed_at"])][1] -= Decimal(str(plans.pop(rid)["meter"]["reserve_usd"]))
            elif kind == ROUTE_ENDED_FORMAT and "meter_usd" in row:
                at = parse_timestamp(row["ended_at"])
                amount = Decimal(str(row["meter_usd"]))
                changes[at][0] += amount
                changes[at][1] -= Decimal(str(plans.pop(rid)["meter"]["reserve_usd"]))
                changes[at + timedelta(seconds=window)][0] -= amount
    for rid in (set(exclude) & plans.keys()) - launched:
        changes[parse_timestamp(plans[rid]["created_at"])][1] -= Decimal(str(plans[rid]["meter"]["reserve_usd"]))
    return changes


def balance(config, now, *, exclude=(), samples=None):
    meter = config.agents["openhands"]["meter"]
    cap = Decimal(str(meter["cap_usd"]))
    changes = events(config.state_root, meter["window_seconds"], exclude=exclude)
    paid = held = Decimal(0)
    for at in sorted(changes):
        if at > now:
            break
        spend, reserve = changes[at]
        paid += spend
        held += reserve
        if samples is not None:
            samples.append(dict(at=at, left=float(max(0, cap-paid-held)*100/cap),
                                period=float(cap), boundary=None))
    available = max(Decimal(0), cap-paid-held)
    blocked = None
    if available < Decimal(str(meter["reserve_usd"])):
        blocked = "OpenHands rolling spending limit: insufficient USD for another reservation"
    return dict(cap_usd=float(cap), window_seconds=meter["window_seconds"], spent_usd=float(paid),
                reserved_usd=float(held), available_usd=float(available), blocked=blocked)


def settings(config, name, now, *, exclude=()):
    cfg = config.agents[name]
    if name == "openhands" and cfg["enabled"]:
        return dict(cfg, balance=balance(config, now, exclude=exclude))
    return cfg


def measure(home, meter):
    """The SDK aggregates each usage ID separately. Prompt totals include cache hits."""
    try:
        paths = list(Path(home, ".openhands", "conversations").glob("*/base_state.json"))
        if len(paths) != 1:
            return None
        state = json.loads(paths[0].read_bytes())
        groups = state["stats"]["usage_to_metrics"]
        cost = Decimal(0)
        for group in groups.values():
            tokens = group["accumulated_token_usage"]
            prompt, cached, output = (tokens[key] for key in
                                      ("prompt_tokens", "cache_read_tokens", "completion_tokens"))
            if any(type(n) is not int or n < 0 for n in (prompt, cached, output)) or cached > prompt:
                return None
            for name, count in (("input", prompt-cached), ("cache_read", cached), ("output", output)):
                cost += count * Decimal(str(meter[name]))
        return float(cost / 1_000_000) if cost else None
    except (KeyError, TypeError, AttributeError, ValueError, OSError, OverflowError):
        return None


def environment(home):
    if not os.environ.get("FIREWORKS_API_KEY", "").strip():
        raise AgRouteError("OpenHands needs FIREWORKS_API_KEY for Fireworks")
    env = dict(os.environ, HOME=home, USERPROFILE=home,
               LLM_API_KEY=os.environ["FIREWORKS_API_KEY"],
               LLM_MODEL="openai/accounts/fireworks/models/deepseek-v4p1-flash",
               LLM_BASE_URL="https://api.fireworks.ai/inference/v1")
    env.pop("FIREWORKS_API_KEY", None)
    return env


def check_launch(config, route_id, now):
    """Recheck opt-in, cancellation, and single use while holding the usage lock."""
    from .routes import resolve_open_plan_route

    plan = resolve_open_plan_route(config.state_root, route_id, action="exec")
    if config.agents["openhands"]["meter"] != plan["meter"]:
        raise AgRouteError("OpenHands pricing or limits changed, create a new plan")
    for row in read_route_records(config.state_root):
        if row.get("route_id") == route_id and row.get("worker_process"):
            raise AgRouteError("OpenHands requires a new reservation for each launch")
    reserved = plan["meter"]["reserve_usd"]
    available = balance(config, now)
    if available["reserved_usd"] < reserved or balance(config, now, exclude=[route_id])["blocked"]:
        raise AgRouteError("OpenHands rolling spending limit exceeded")


def final_answer(stream, home):
    try:
        paths = list(Path(home, ".openhands", "conversations").glob("*/base_state.json"))
        if len(paths) != 1 or json.loads(paths[0].read_bytes()).get("execution_status") != "finished":
            return None
    except (ValueError, OSError, AttributeError):
        return None

    stream.seek(0)
    answer = None
    for line in stream:
        # CLI 1.16 interleaves a banner and farewell with JSONL.
        if not line.lstrip().startswith(b"{"):
            continue
        try:
            event = json.loads(line)
            if event["kind"] in {"AgentErrorEvent", "ConversationErrorEvent"}:
                return None
            if event["kind"] == "ConversationStateUpdateEvent" and event.get("value") == "error":
                return None
            if event["kind"] == "ActionEvent" and (event.get("action") or {}).get("kind") == "FinishAction":
                answer = event["action"]["message"].strip()
            if event["kind"] == "MessageEvent" and event["source"] == "agent":
                answer = "\n".join(item["text"] for item in event["llm_message"]["content"]
                                   if item.get("type") == "text").strip()
        except (KeyError, AttributeError, ValueError, TypeError):
            return None
    return answer


def history(config, now, graph):
    samples = []
    totals = balance(config, now, samples=samples)
    cap = totals["cap_usd"]
    left = totals["available_usd"]
    if not samples or samples[-1]["at"] < now:
        samples.append(dict(at=now, left=100*left/cap, period=cap, boundary=None))
    row = dict(agent="openhands", login=None, plan_used="Fireworks", plan_reported=None,
               pool="metered", window="rolling", window_minutes=totals["window_seconds"]/60,
               start=format_timestamp(samples[0]["at"]), end=format_timestamp(now),
               result="metered", reason=f"${left:.6g} available after spend and holds",
               full_usd=cap, low_usd=cap, high_usd=cap, used_points=100*(1-left/cap),
               reset_at=None, credit_usd=totals["spent_usd"], baseline_usd=None,
               change_pct=None, baseline_count=0, mix=[], unpriced_pct=None, meter=totals)
    if graph:
        row["samples"] = samples
    return row
