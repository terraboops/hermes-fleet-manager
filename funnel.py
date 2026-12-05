"""The router for enforce mode: which of an armed session's events may reach the operator.

Every event gets one of three outcomes:

    legacy   a hard or unrecognized event. The existing gate decides these; they are exceptions to
             the three-case policy.
    page     one of the three cases (or a hard fault), as an escalation with a reason
    handled  nothing is told to the operator. The ledger records what happened and why

Unknown events fall through to the existing gate rather than disappearing.
"""
import json
import os
import re
import time
from dataclasses import dataclass
from typing import Optional

import clarify
import escalation
import ladder
import obligations
import policy

CLASSIFIER = policy.Rx("classifier_blocks")      # tunable in policy.yaml

REQUESTS = "page-requests.jsonl"
_PAGED = {}          # (session, reason) -> stop start time already paged for


@dataclass
class Action:
    kind: str                                  # legacy | page | handled
    esc: Optional[escalation.Escalation] = None
    note: str = ""


mode = escalation.mode


def is_hard(match):
    return match.startswith(tuple(policy.get("hard_prefixes"))) or "traceback" in match.lower() or bool(CLASSIFIER.search(match))


def _recent(sn, episode, n=6):
    rows = [r for r in escalation.read(escalation.ATTEMPTS)
            if r.get("session") == sn and r.get("episode") == episode and r.get("kind") != "heartbeat"]
    return rows[-n:]


def card(sn, reason, episode="", evidence="", stopped=0):
    """What the operator reads: the situation, what was tried, a recommendation and a default."""
    tried = [r for r in _recent(sn, episode) if r.get("rung") in ("nudge", "challenge", "realign")]
    outs = [r for r in _recent(sn, episode) if r.get("kind") == "outcome"]
    steps = ", ".join(r["rung"] for r in tried) or "nothing"
    last = (outs[-1].get("outcome") if outs else None) or "no answer"
    mins = int(stopped // 60)
    if reason in ("nudge_refused", "no_safe_nudge"):
        # News, not a question: what happened and what was tried. Wording is tunable in policy.yaml.
        detail = (f"Tried: {steps}. Last answer: {last}." if reason == "nudge_refused" else evidence)
        if reason == "nudge_refused" and evidence:
            detail += f" ({evidence[:160]})"
        return policy.inform_text(reason, sn, detail, stopped)
    return f"{sn}: {evidence}"


def _page_once(sn, reason, began, esc):
    key = (sn, reason)
    prev = _PAGED.get(key)
    if prev is not None and abs(prev - began) <= 600:
        return Action("handled", note="already paged for this stop")
    _PAGED[key] = began
    return Action("page", esc)


def recent_landed_nudge(sn, now):
    return any(r.get('session') == sn and r.get('trigger') == 'STALL'
               and r.get('delivered') == 'LANDED' and 0 <= now - r.get('at', 0) < 300
               for r in escalation.read(escalation.ATTEMPTS))


def bare_nudge_allowed(sn, now):
    """Use the existing attempt ledger to prevent a second prompt after a restart."""
    try:
        with open(os.path.join(escalation._dir(), escalation.ATTEMPTS), encoding='utf-8') as f:
            rows = [json.loads(line) for line in f if line.strip()]
    except FileNotFoundError:
        rows = []
    except (OSError, ValueError, TypeError):
        return False
    return not any(r.get('session') == sn and r.get('trigger') == 'NEEDS-INPUT'
                   and r.get('rung') == 'clarify-bare'
                   and 0 <= now - r.get('at', 0) < clarify.REPEAT_WINDOW for r in rows)


_QUESTION_RX = re.compile(r"\?\s*$|^\W*question\b", re.I | re.M)


def the_question(ask, limit=500):
    """The part of a session's message that is the actual ask.

    A NEEDS-INPUT message is often a long status report with the question in its last
    paragraph. Cutting the head of it shows the report and drops the question, so the
    operator is paged without the one thing she has to answer. Prefer the last paragraph
    that asks something; fall back to the head.
    """
    text = (ask or "").strip()
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    paras = [p for p in paras if not re.fullmatch(r"(NEEDS-INPUT|DONE)-\S+", p)]
    asking = [p for p in paras if _QUESTION_RX.search(p)]
    pick = asking[-1] if asking else (paras[0] if paras else "")
    if len(pick) > limit:
        pick = pick[: limit - 1].rstrip() + "…"
    return pick


def route(sn, match, *, ask="", evidence=None, state=None, nudges=None, stopped=0, dispatch=None, path=None,
          manager_owns=False, now=None):
    """Decide one event. Pure apart from `dispatch` (delivering a grounded answer) and the ledger."""
    now = time.time() if now is None else now
    if is_hard(match):
        return Action("legacy", note="hard system event")

    if match.startswith("NEEDS-INPUT-"):
        # Prior words can establish a real gate, but cannot authorize an answer
        # to a bare token. If context is missing or risky, preserve the page.
        if not ask.strip() and evidence is not None:
            risk = (is_hard(evidence) or clarify.gated_shape(evidence)
                    or clarify.INJECTION.search(evidence) or clarify.IRREVERSIBLE.search(evidence)
                    or clarify._pending_re().search(evidence)
                    or clarify.NEEDS_SUPPLY.search(evidence) or "?" in evidence
                    or re.search(r"\b(?:approval|authorization|permission|credential|classifier|blocked|gate|held)\b", evidence, re.I))
            if risk:
                if is_hard(evidence):
                    return Action("page", escalation.Escalation(
                        sn, escalation.Reason.CLASSIFIER_BLOCK, "%s: %s" % (sn, evidence[:500]),
                        rule="classifier block in prior context"))
                sentences = re.split(r"(?<=[.!?])\s+|\n+", evidence)
                important = next((s for s in sentences if re.search(
                    r"\b(?:approval|authorization|permission|credential|classifier|blocked|held)\b",
                    s, re.I)), evidence)
                return Action("page", escalation.Escalation(
                    sn, escalation.Reason.CLARIFICATION_UNGROUNDED,
                    "%s: bare input marker; prior context may contain a held or gated decision: %s" %
                    (sn, important[:500]), rule="prior context requires review"))
            last = (nudges or {}).get("last_nudge_at")
            count = (nudges or {}).get("nudge_count", 0)
            maximum = (nudges or {}).get("nudge_max", 0)
            if state == "IDLE" and 0 < count < maximum and last is not None and 0 <= now - last < 300:
                return Action("handled", note="bare marker; existing nudge ladder in progress")
            if state == "IDLE" and not nudges and recent_landed_nudge(sn, now):
                return Action("handled", note="bare marker; recent landed nudge in ledger")
            if state == "IDLE" and not nudges and dispatch and bare_nudge_allowed(sn, now):
                text = ("Please name the exact blocker. Continue any unblocked work within the existing "
                        "authorization. Do not approve, push, deploy, change security or bypass a held gate.")
                reserved = escalation._append(escalation.ATTEMPTS, {
                    "at": int(now), "session": sn, "trigger": "NEEDS-INPUT",
                    "rung": "clarify-bare", "delivered": "PENDING", "text": text})
                if not reserved:
                    return Action("page", escalation.Escalation(
                        sn, escalation.Reason.FUNNEL_FAULT, "%s: could not record a nudge before dispatch." % sn,
                        rule="attempt ledger unavailable"))
                landed = dispatch(sn, text)
                escalation.record_attempt(sn, "", "NEEDS-INPUT", "clarify-bare", text,
                                          grounded=False, delivered="LANDED" if landed else "FAILED")
                if landed:
                    return Action("handled", note="bare marker; bounded clarification nudge landed")
                return Action("page", escalation.Escalation(
                    sn, escalation.Reason.NO_SAFE_NUDGE, "%s: clarification nudge did not land." % sn,
                    rule="dispatch undelivered"))
        try:
            kind, reason, text, detail = clarify.resolve(sn, ask, dispatch, now)
        except Exception as e:
            return Action("page", escalation.Escalation(
                sn, escalation.Reason.FUNNEL_FAULT, "%s: could not decide what to do with a question (%r)" % (sn, e),
                rule="clarify raised"))
        if kind == "silent":
            return Action("handled", note="%s (%s)" % (text, detail.get("cite")))
        if kind == "answered":
            escalation.record_attempt(sn, "", "NEEDS-INPUT", "answer", text, grounded=True,
                                      cite=detail.get("cite"), delivered="LANDED")
            return Action("handled", note="answered from %s" % detail.get("cite"))
        shown = the_question(ask) or "(the session gave no words with its request)"
        body = ("%s is waiting on a decision the registered goals do not cover: %s Recommendation: reply in "
                "one line; the answer goes to the session. Default: it stays parked." % (sn, shown)
                if reason == "clarification_ungrounded"
                else "%s: %s. Question: %s" % (sn, text, shown))
        return Action("page", escalation.Escalation(sn, escalation.Reason(reason), body, rule=text,
                                                    evidence=[detail.get("cite")] if detail.get("cite") else []))

    if match.startswith("ACK-MISSED-"):
        return Action("page", escalation.Escalation(
            sn, escalation.Reason.NO_SAFE_NUDGE,
            "%s: dispatch receipt requires review. %s Recommendation: inspect the queue and transcript; do not resend an uncertain dispatch." % (sn, match[:300]),
            rule="dispatch undelivered"))

    if match.startswith("STALL"):
        if manager_owns:
            return Action("handled", note="a manager owns this session's ladder")
        ob = obligations.state(path) if path else {"state": "open"}
        if ob["state"] == "complete":
            return Action("handled", note="parked at its finished task")
        if stopped < policy.get("stall_inform_after_s"):
            return Action("handled", note="stall under %d min is not news" % (policy.get("stall_inform_after_s") // 60))
        would = ladder.would_page(state, stopped, nudges)
        if not would:
            return Action("handled", note="ladder in progress")
        ep = (nudges or {}).get("episode_id", "")
        ev = ("It is busy and silent for %d min; a prompt cannot land mid-turn." % (stopped // 60)
              if would == "no_safe_nudge" and (state or "").upper() in ("WORKING", "QUEUED")
              else ("Prompts did not land." if would == "no_safe_nudge" else ""))
        return _page_once(sn, would, now - stopped, escalation.Escalation(
            sn, escalation.Reason(would), card(sn, would, ep, ev, stopped), rule="ladder", evidence=[ep],
            situation="inform"))

    return Action("legacy", note="unrecognized event goes to existing gate")


# ---- pages requested from outside the daemon (fleet_resolve.py escalate) -----------------

def request_page(session, situation, recommendation="", default=""):
    os.makedirs(clarify.FUNNEL_DIR, exist_ok=True)
    with open(os.path.join(clarify.FUNNEL_DIR, REQUESTS), "a", encoding="utf-8") as f:
        f.write(json.dumps({"at": int(time.time()), "session": session, "situation": situation[:600],
                            "recommendation": recommendation[:300], "default": default[:200]}) + "\n")


def drain_requests(pending):
    """Turn queued requests into pages through the door. Returns how many were paged."""
    path = os.path.join(clarify.FUNNEL_DIR, REQUESTS)
    try:
        with open(path, encoding="utf-8") as f:
            rows = [json.loads(l) for l in f if l.strip()]
        os.replace(path, path + ".done")
    except (OSError, ValueError):
        return 0
    for r in rows:
        text = "%s: %s%s%s" % (r["session"], r["situation"],
                               (" Recommendation: " + r["recommendation"]) if r.get("recommendation") else "",
                               (" Default: " + r["default"]) if r.get("default") else "")
        escalation.page(pending, escalation.Escalation(
            r["session"], escalation.Reason.CLARIFICATION_UNGROUNDED, text, rule="requested by overwatch"))
    return len(rows)
