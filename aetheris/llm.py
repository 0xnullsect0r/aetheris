"""Claude API client with hard spend caps (enforced before every call, recorded after)."""
import logging
from datetime import datetime

import anthropic

from . import config, db

log = logging.getLogger("aetheris.llm")
client = anthropic.AsyncAnthropic(api_key=config.ANTHROPIC_API_KEY, max_retries=3)


class BudgetExceeded(Exception):
    pass


def _today() -> str:
    return datetime.now(config.TZ).strftime("%Y-%m-%d")


def spent_today() -> float:
    r = db.one("SELECT COALESCE(SUM(usd),0) s FROM spend WHERE day=?", _today())
    return r["s"]


def spent_month() -> float:
    r = db.one("SELECT COALESCE(SUM(usd),0) s FROM spend WHERE day LIKE ?", _today()[:7] + "%")
    return r["s"]


def budget_line() -> str:
    return (f"API spend today ${spent_today():.2f}/${config.DAILY_CAP_USD:.0f}, "
            f"month ${spent_month():.2f}/${config.MONTHLY_CAP_USD:.0f}")


def check_budget() -> None:
    if spent_today() >= config.DAILY_CAP_USD:
        raise BudgetExceeded(f"daily cap ${config.DAILY_CAP_USD:.0f} reached")
    if spent_month() >= config.MONTHLY_CAP_USD:
        raise BudgetExceeded(f"monthly cap ${config.MONTHLY_CAP_USD:.0f} reached")


def _cost(model: str, usage) -> float:
    pin, pout, pcr, pcw = config.PRICES.get(model, config.PRICES["claude-sonnet-5-5"])
    cr = getattr(usage, "cache_read_input_tokens", 0) or 0
    cw = getattr(usage, "cache_creation_input_tokens", 0) or 0
    return (usage.input_tokens * pin + usage.output_tokens * pout + cr * pcr + cw * pcw) / 1e6


def record(model: str, usage) -> float:
    usd = _cost(model, usage)
    db.ex("INSERT INTO spend(day,model,usd,calls) VALUES(?,?,?,1) ON CONFLICT(day,model) "
          "DO UPDATE SET usd=usd+excluded.usd, calls=calls+1", _today(), model, usd)
    # usage.server_tool_use.web_search_requests costs $10/1000
    stu = getattr(usage, "server_tool_use", None)
    n = getattr(stu, "web_search_requests", 0) if stu else 0
    if n:
        db.ex("UPDATE spend SET usd=usd+? WHERE day=? AND model=?", n * 0.01, _today(), model)
    return usd


async def _call(kw: dict, on_event=None):
    """One model call. on_event=None: messages.create, as always. Otherwise the same request streamed: every raw
    stream event is passed to on_event (sync; its errors are logged, never raised) and the final Message returned."""
    api = client.beta.messages if kw.get("betas") else client.messages
    if on_event is None:
        return await api.create(**kw)
    async with api.stream(**kw) as stream:
        async for ev in stream:
            try:
                on_event(ev)
            except Exception:
                log.debug("stream event callback failed", exc_info=True)
        return await stream.get_final_message()


async def create(on_event=None, **kw):
    """messages.create with the budget gate. Returns the Message. on_event: stream the call (see _call); the gate
    and the spend record are the same either way."""
    check_budget()
    model = kw.setdefault("model", config.BRAIN_MODEL)
    resp = await _call(kw, on_event)
    usd = record(model, resp.usage)
    log.info("llm %s in=%s out=%s cr=%s $%.4f stop=%s", model, resp.usage.input_tokens,
             resp.usage.output_tokens, getattr(resp.usage, "cache_read_input_tokens", 0), usd, resp.stop_reason)
    return resp


async def quick(prompt: str, system: str = "", max_tokens: int = 2000, model: str | None = None,
                subscription: bool = True) -> str:
    """One-shot cheap call (Haiku by default) returning text. With the brain on the subscription
    (brain.backend: subscription) it runs there first and uses the API (spend cap) only if that fails;
    subscription=False: API only (latency-critical callers: a Claude Code start costs seconds)."""
    from . import sub_brain
    if subscription and sub_brain.enabled():
        try:
            return await sub_brain.quick(prompt, system=system, model=model or config.SMALL_MODEL)
        except sub_brain.Unavailable as e:
            log.warning("quick call: subscription unavailable (%s); using the API", e)
    kw = dict(model=model or config.SMALL_MODEL, max_tokens=max_tokens,
              messages=[{"role": "user", "content": prompt}], output_config={"effort": "low"})
    if system:
        kw["system"] = system
    resp = await create(**kw)
    return "".join(b.text for b in resp.content if b.type == "text").strip()
