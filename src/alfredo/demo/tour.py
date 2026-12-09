"""Scripted walkthrough: what a `work` vs a `personal` agent gets for the same question.

The point of Alfredo is to hand an agent the RIGHT context: scoped (a work agent never sees
health or finance), curated (outdated facts are superseded, not duplicated) and compact,
instead of pasting the whole memory into the prompt. The tour measures exactly that.
"""

from __future__ import annotations

import math
import os
from contextlib import contextmanager
from typing import Iterator

from alfredo.service import MemoryService

PRIVATE_CIRCLES = ("health", "finance")
TOUR_TOP_K = 5

QUESTIONS: tuple[dict, ...] = (
    {
        "question": "What should I focus on this week at work?",
        "query": "Tidepath v3 Ballast deadline priorities",
        "point": "A work question: both agents get the same pro context, no private life leaks in.",
    },
    {
        "question": "Who is Jonah Reyes and how do I know him?",
        "query": "Jonah Reyes",
        "entity": "Jonah Reyes",
        "point": "Same person, two circles: a work agent sees the colleague, not the climbing friend.",
    },
    {
        "question": "Where do I live now and how do I get to work?",
        "query": "home commute",
        "history": True,
        "point": "Superseded facts stay as history: agents get the current answer, not every past version.",
    },
    {
        "question": "How are my knee and my half marathon training going?",
        "query": "knee running half marathon",
        "point": "Health is sensitive: never visible to work, locked behind human approval (HITL) for personal.",
    },
)


def estimate_tokens(text: str) -> int:
    """Rough token count (about 4 characters per token for English prose)."""
    return math.ceil(len(text) / 4) if text else 0


def _render_item(item: dict) -> str:
    if item.get("item_type") == "episode" or "occurred_at" in item:
        day = str(item.get("occurred_at") or "")[:10]
        return f"- ({day}) {item.get('title', '')}: {item.get('content', '')}"
    return f"- {item.get('title') or item.get('category', '')}: {item.get('content', '')}"


def render_context(items: list[dict]) -> str:
    return "\n".join(_render_item(i) for i in items)


def _shorten(text: str, width: int = 92) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= width else text[: width - 3].rstrip() + "..."


@contextmanager
def _hitl_auto_deny() -> Iterator[None]:
    """The tour never opens an approval dialog: sensitive access is treated as denied."""
    previous = os.environ.get("ALFREDO_HITL_AUTO")
    os.environ["ALFREDO_HITL_AUTO"] = "deny"
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("ALFREDO_HITL_AUTO", None)
        else:
            os.environ["ALFREDO_HITL_AUTO"] = previous


def dump_everything(svc: MemoryService) -> dict:
    """The naive baseline: every fact (including outdated versions) and every episode."""
    with svc.db.session() as conn:
        facts = [dict(r) for r in conn.execute("SELECT * FROM facts ORDER BY valid_from").fetchall()]
        episodes = [
            dict(r) for r in conn.execute("SELECT * FROM episodes ORDER BY occurred_at").fetchall()
        ]
    for e in episodes:
        e["item_type"] = "episode"
    items = facts + episodes
    text = render_context(items)
    return {
        "items": len(items),
        "tokens": estimate_tokens(text),
        "private_circles": sum(1 for i in items if i["circle"] in PRIVATE_CIRCLES),
        "sensitive": sum(1 for i in items if i["sensitivity"] in ("sensitive", "secret")),
        "secret": sum(1 for i in items if i["sensitivity"] == "secret"),
        "outdated": sum(
            1 for f in facts if f["valid_until"] is not None or f["superseded_by"] is not None
        ),
    }


def _profile_line(svc: MemoryService, name: str) -> str:
    p = svc.get_profile(name)
    circles = "all circles" if p.allowed_circles is None else (", ".join(p.allowed_circles) or "no circle")
    hitl = "/".join(p.require_hitl_for)
    return f"{circles}; max sensitivity '{p.max_sensitivity}'; {hitl} need human approval"


def _ask(svc: MemoryService, question: str, profile: str, agent: str) -> list[dict]:
    return svc.search(
        query=question, profile_name=profile, agent_name=agent, top_k=TOUR_TOP_K
    )


def _withheld(svc: MemoryService, question: str, profile: str) -> int:
    """How many top matches exist beyond what the profile may see without approval."""
    everything = svc.search(
        query=question, profile_name="ui", agent_name="demo-tour-reference", top_k=TOUR_TOP_K
    )
    p = svc.get_profile(profile)
    return sum(
        1
        for h in everything
        if not p.can_access(h["circle"], h["sensitivity"]) or p.needs_hitl(h["sensitivity"])
    )


def run_tour(svc: MemoryService) -> str:
    """Run the scripted comparison and return it as plain text."""
    out: list[str] = []
    w = out.append
    settings_name = "Alex Morgan"
    try:
        from alfredo.user_settings import load_user_settings

        settings_name = load_user_settings(svc.config).user_name
    except Exception:
        pass

    with _hitl_auto_deny():
        base = dump_everything(svc)
        w("Alfredo demo tour: the right context, scoped and compact")
        w("=" * 60)
        w(f"Persona: {settings_name} (fictitious). Embeddings: {svc.embedder.backend}")
        if svc.embedder.settings.provider == "hash":
            w("Note: hash vectors are demo-only (not semantic); ranking leans on keywords.")
        w("")
        w("Agents in this tour:")
        w(f"  work agent     (claude-code, profile=work): {_profile_line(svc, 'work')}")
        w(f"  personal agent (lmstudio, profile=personal): {_profile_line(svc, 'personal')}")
        w("  Approval dialogs are auto-denied during the tour.")
        w("")
        w('Baseline "dump everything" into the prompt:')
        w(
            f"  {base['items']} items, ~{base['tokens']:,} tokens, including "
            f"{base['private_circles']} health/finance items, {base['sensitive']} sensitive or "
            f"secret items and {base['outdated']} outdated fact versions."
        )

        for idx, q in enumerate(QUESTIONS, start=1):
            question = q["query"]
            w("")
            w("-" * 60)
            user_question = q["question"]
            w(f'Q{idx}. User: "{user_question}"')
            w(f'    Agent search query: "{question}"')
            w(f"    {q['point']}")
            if q.get("history"):
                with_history = svc.search(
                    query=question,
                    profile_name="ui",
                    agent_name="demo-tour-reference",
                    include_historical=True,
                    top_k=20,
                )
                outdated = [h for h in with_history if h.get("valid_until")]
                if outdated:
                    w(
                        f"    {len(outdated)} outdated versions match too (old flat, earlier "
                        "commutes): kept as history, never sent by default:"
                    )
                    for h in outdated:
                        until = str(h["valid_until"])[:10]
                        w(f"      (until {until}) {_shorten(h['content'], 80)}")
            for label, profile, agent in (
                ("work agent", "work", "claude-code"),
                ("personal agent", "personal", "lmstudio"),
            ):
                hits = _ask(svc, question, profile, f"demo-tour-{agent}")
                text = render_context(hits)
                tokens = estimate_tokens(text)
                ratio = (100.0 * tokens / base["tokens"]) if base["tokens"] else 0.0
                blocked = sum(1 for h in hits if h["circle"] in PRIVATE_CIRCLES)
                w("")
                w(f"  {label} ({profile}):")
                if not hits:
                    w("    (nothing in scope)")
                for h in hits:
                    w(f"    [{h['circle']}/{h['sensitivity']}] {_shorten(_render_item(h)[2:])}")
                withheld = _withheld(svc, question, profile)
                w(
                    f"    -> {len(hits)} items, ~{tokens} tokens ({ratio:.1f}% of the dump), "
                    f"health/finance items: {blocked}, withheld by scope or HITL: {withheld}"
                )
                if q.get("entity"):
                    try:
                        ctx = svc.get_entity_context(
                            name=q["entity"], profile_name=profile, agent_name=f"demo-tour-{agent}"
                        )
                    except PermissionError:
                        ctx = None
                    if ctx:
                        rels = sorted(
                            {
                                f"{r['from_name']} -[{r['relation_type']}]-> {r['to_name']}"
                                for r in ctx["relations"]
                            }
                        )
                        w(f"    graph links visible to this agent ({len(rels)}):")
                        for rel in rels:
                            w(f"      {rel}")

        w("")
        w("-" * 60)
        w("Core memory block loaded at session start (get_core_memory):")
        rows = [("dump everything", base["items"], base["tokens"], base["private_circles"])]
        for profile in ("work", "personal"):
            core = svc.get_core_memory(profile_name=profile, agent_name=f"demo-tour-{profile}")
            items = core["facts"] + [
                {**e, "item_type": "episode"} for e in core["recent_episodes"]
            ]
            rows.append(
                (
                    f"{profile} core memory",
                    len(items),
                    estimate_tokens(render_context(items)),
                    sum(1 for i in items if i["circle"] in PRIVATE_CIRCLES),
                )
            )
        w(f"  {'context':<22}{'items':>7}{'~tokens':>10}{'health/finance':>17}")
        for name, n, tok, priv in rows:
            w(f"  {name:<22}{n:>7}{tok:>10,}{priv:>17}")
        w("")
        w("Takeaways:")
        w("  * Scoped: the work agent never received a health or finance item.")
        w("  * Curated: superseded facts (old job, old flat, old running goal) stay as history only.")
        w("  * Relational: the same person carries different links per circle.")
        w("  * Compact: each answer is a few hundred tokens instead of the whole memory.")
        w("Open Studio on this data with: alfredo demo ui")
    return "\n".join(out)
