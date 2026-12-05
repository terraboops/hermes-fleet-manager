#!/usr/bin/env python3
"""Switch a fleet session's Claude Code model between turns.

    fleet_model.py set <session|short> <opus|sonnet|haiku> [--why TEXT] [--min-gap-min N]
    fleet_model.py get <session|short>

`set` only acts on a session that is idle at an empty prompt: a slash command typed into a busy
session would be queued as text for the model, not run. It sends `/model <alias>`, waits for Claude
Code's confirmation in the pane, and records the switch in fleet_models.json. It refuses a switch
to the model already recorded, and a switch within --min-gap-min of the last one (default 60),
because every switch makes the next request re-read the whole context uncached.

`get` prints the last recorded switch and the model named on the session's newest assistant turn.
"""
import argparse, json, os, re, subprocess, sys, time

HERE = os.path.dirname(os.path.realpath(__file__))
STATE_DIR = os.path.expanduser("~/.hermes/scripts/cc-watch")
MODELS_FILE = os.path.join(STATE_DIR, "fleet_models.json")
REG = os.path.join(STATE_DIR, "fleet_registry.json")
ALIASES = ("opus", "sonnet", "haiku")
# A running turn shows a spinner line: a glyph, a gerund ending in an ellipsis, then "(<elapsed>".
# Newer builds dropped "esc to interrupt" from it, so the shape is what we match.
BUSY = re.compile(r"esc to interrupt|^\s*\S\s+[A-Z][a-z]+…\s+\(\d", re.I | re.M)
CONFIRM = re.compile(r"set model to", re.I)


def _load():
    try:
        return json.load(open(MODELS_FILE))
    except Exception:
        return {}


def _save(d):
    tmp = MODELS_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f, indent=1)
    os.replace(tmp, MODELS_FILE)


def _entry(ident):
    sessions = json.load(open(REG))["sessions"]
    hits = [e for e in sessions if ident in (e.get("name"), e.get("short"), e.get("uuid"))]
    if len(hits) != 1:
        sys.exit("%s: %s" % ("unknown session" if not hits else "ambiguous", ident))
    return hits[0]


def pane(name, lines=25):
    r = subprocess.run(["tmux", "capture-pane", "-p", "-t", name + ":", "-S", "-%d" % lines],
                       capture_output=True, text=True)
    if r.returncode:
        sys.exit("cannot read pane of %s: %s" % (name, r.stderr.strip()))
    return r.stdout


def composer_empty(text):
    """The line after the last '❯' prompt marker holds nothing but whitespace."""
    rows = [l for l in text.splitlines() if l.strip()]
    for i in range(len(rows) - 1, -1, -1):
        if rows[i].lstrip().startswith("❯"):
            return rows[i].lstrip()[1:].strip() == ""
    return False


def idle(text):
    tail = "\n".join(text.splitlines()[-12:])
    return not BUSY.search(tail) and composer_empty(text)


def transcript_model(e):
    root = os.path.expanduser(e.get("config_dir") or "~/.claude-work")
    uuid = e.get("uuid")
    if not uuid:
        return None
    for dirpath, _, files in os.walk(os.path.join(root, "projects")):
        if uuid + ".jsonl" in files:
            last = None
            with open(os.path.join(dirpath, uuid + ".jsonl")) as f:
                for line in f:
                    if '"assistant"' in line and '"model"' in line:
                        try:
                            last = json.loads(line)["message"].get("model") or last
                        except Exception:
                            pass
            return last
    return None


def _settings_path(e):
    return os.path.join(os.path.expanduser(e.get("config_dir") or "~/.claude-work"), "settings.json")


def _read_default(path):
    try:
        return json.load(open(path)).get("model", None), True
    except Exception:
        return None, False


def _restore_default(path, value):
    """`/model` also saves the choice as the profile default, so every session started later would
    inherit it. Put the default back to what it was: the switch is for this one session."""
    d = json.load(open(path))
    if value is None:
        d.pop("model", None)
    else:
        d["model"] = value
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def cmd_set(a):
    e = _entry(a.session)
    name = e["name"]
    rec = _load().get(name, {})
    if rec.get("model") == a.model:
        print("UNCHANGED %s already on %s (since %s)" % (name, a.model, time.strftime("%H:%M", time.localtime(rec["at"]))))
        return 0
    if rec and time.time() - rec.get("at", 0) < a.min_gap_min * 60:
        print("REFUSED %s: last switch %d min ago (< %d min gap)" % (name, (time.time() - rec["at"]) // 60, a.min_gap_min))
        return 3
    before = pane(name)
    if not idle(before):
        print("REFUSED %s: not idle at an empty prompt; a slash command now would be queued as text" % name)
        return 2
    spath = _settings_path(e)
    prior, readable = _read_default(spath)
    subprocess.run(["tmux", "send-keys", "-t", name + ":", "-l", "/model " + a.model])
    time.sleep(0.8)
    subprocess.run(["tmux", "send-keys", "-t", name + ":", "Enter"])
    for _ in range(20):
        time.sleep(1)
        after = pane(name, 40)
        if CONFIRM.search(after) and after != before:
            d = _load()
            d[name] = {"model": a.model, "at": int(time.time()), "why": a.why or ""}
            _save(d)
            if readable:
                time.sleep(1)
                _restore_default(spath, prior)
            line = [l.strip() for l in after.splitlines() if CONFIRM.search(l)][-1]
            print("SWITCHED %s -> %s (%s)" % (name, a.model, line[:120]))
            return 0
    print("UNCONFIRMED %s: sent /model %s, no confirmation in the pane after 20 s; check it by hand" % (name, a.model))
    return 4


def cmd_get(a):
    e = _entry(a.session)
    rec = _load().get(e["name"])
    print("recorded: %s" % (json.dumps(rec) if rec else "none"))
    print("transcript: %s" % (transcript_model(e) or "unknown"))
    return 0


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("set")
    s.add_argument("session")
    s.add_argument("model", choices=ALIASES)
    s.add_argument("--why", default="")
    s.add_argument("--min-gap-min", type=int, default=60)
    g = sub.add_parser("get")
    g.add_argument("session")
    a = p.parse_args()
    return {"set": cmd_set, "get": cmd_get}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
