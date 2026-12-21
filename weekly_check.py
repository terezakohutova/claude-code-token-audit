#!/usr/bin/env python3
"""Weekly health check for a Claude Code setup, at zero tokens. It reads the local
session logs (through token_audit.py), the process list and a few file sizes, and
writes a short Markdown report whose first line is the whole verdict: findings, and
anything that could not be checked. It never calls a model, stops no process,
changes no file except its own report and state, and sends nothing anywhere.

Usage:
  python weekly_check.py --repo path/to/project              # full run
  python weekly_check.py --repo . --no-audit                 # machine and files only, seconds
  python weekly_check.py --repo . --config weekly-check.json # your own thresholds
  python weekly_check.py --repo . --strict                   # exit 1 on findings, 3 if something was not checked

What it checks:
  tokens     total weighted tokens (WT) for the window, main thread, median startup
             context of the main thread, screenshots, biggest increases per agent,
             compared with the previous run of the same window length and scope
             (state file) and with the latest run three to six windows before
             that one (slow creep)
  machine    free RAM; for each watched process name: count, memory, how many are
             older than N hours; processes without a live parent; tools that run
             longer than they should; tools that should be running and are not
  files      sizes of files that every session loads (CLAUDE.md, to-do lists)
             against a cap; total size of the session logs

Where it writes (both default to <repo>/token-audit-reports/, keep that git-ignored):
  report     weekly-check-YYYY-MM-DD.md   (--out to change)
  state      weekly-check-state.json      (--state to change; runs of the last 16 windows)

Exit codes: 0 done, 1 findings (--strict), 3 something could not be checked
(--strict, no findings), 2 bad arguments, config, snapshot or output path (nothing
written), 4 unexpected internal error.
"""
import argparse
import datetime as dt
import hashlib
import json
import math
import os
import platform
import re
import statistics
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import token_audit as ta  # noqa: E402

__version__ = "1.1.0"
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # no console flashing when run by a scheduler with pythonw
HISTORY_KEEP = 12        # rows in the trend table
HISTORY_WINDOWS = 16     # the state keeps runs of the last 16 windows of each length
MAX_DAYS = 3650
COMM_LEN = 15  # Linux `ps -o comm` cuts process names to 15 characters
STATE_KEYS = {"history", "last_run", "last_summary"}
NUM_FIELDS = ("total_wt", "main_wt", "start_median", "images")
DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")

DEFAULTS = {
    "start_context_max": 70000,     # main thread startup context, median, tokens
    "token_growth_max_pct": 25,     # total WT growth against the previous run
    "token_creep_max_pct": 50,      # total WT growth against the run three before the previous one
    "ram_free_gb_min": 4,
    "watch": {"claude": 24, "node": 24},   # process name: report those older than N hours
    "max_count": {"node": 12},              # process name: more than this many is a finding
    "orphans": ["node"],                    # process names whose parent should still be alive
    "long_running": {},                     # process name: hours it should never exceed (a backup, a sync)
    "must_run": [],                         # process names that should always be running
    "file_caps": {"CLAUDE.md": 14000},      # path relative to --repo: bytes
    "logs_gb_max": 5,                       # total size of *.jsonl session logs
}
NAME_KEYS = ("watch", "max_count", "orphans", "long_running", "must_run")


class InputError(Exception):
    """Bad config, snapshot or path: exit code 2, nothing written."""


def finite_number(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return False
    try:
        return math.isfinite(float(v)) and v >= 0
    except OverflowError:  # an integer too big for a float
        return False


def whole_number(v):
    return isinstance(v, int) and not isinstance(v, bool)


def reject_constant(c):
    raise ValueError(f"{c} is not allowed")


def load_json(path, what):
    try:
        with open(path, encoding="utf-8-sig") as f:  # a BOM is normal for files saved on Windows
            return json.load(f, parse_constant=reject_constant)
    except (OSError, ValueError, RecursionError) as e:
        raise InputError(f"cannot read {what} {path}: {type(e).__name__}: {str(e)[:200]}")


def norm(name):
    n = os.path.basename(str(name).replace("\\", "/")).lower()
    return n[:-4] if n.endswith(".exe") else n


def load_config(path):
    cfg = json.loads(json.dumps(DEFAULTS))
    if not path:
        return cfg
    user = load_json(path, "config")
    if not isinstance(user, dict):
        raise InputError("config must be a JSON object")
    for k, v in user.items():
        if k.startswith("_"):
            continue  # comments
        if k not in DEFAULTS:
            raise InputError(f"unknown config key {k!r} (known: {', '.join(DEFAULTS)})")
        want = type(DEFAULTS[k])
        if want in (int, float):
            if not finite_number(v):
                raise InputError(f"config {k!r} must be a finite number >= 0")
        elif not isinstance(v, want):
            raise InputError(f"config key {k!r} must be a {'JSON object' if want is dict else 'list'}")
        elif isinstance(v, dict):
            for kk, vv in v.items():
                if not finite_number(vv):
                    raise InputError(f"config {k}.{kk} must be a finite number >= 0")
        elif not all(isinstance(x, str) and x.strip() for x in v):
            raise InputError(f"config {k!r} must be a list of names")
        cfg[k] = v
    for k in NAME_KEYS:
        seen = {}
        for name in cfg[k]:
            n = norm(name)
            if n in seen:
                raise InputError(f"config {k!r} names {seen[n]!r} and {name!r} match the same process")
            seen[n] = name
        cfg[k] = {norm(n): v for n, v in cfg[k].items()} if isinstance(cfg[k], dict) else [norm(n) for n in cfg[k]]
    for rel in cfg["file_caps"]:
        if os.path.isabs(rel) or re.match(r"^([A-Za-z]:|[\\/])", rel) or ".." in re.split(r"[\\/]", rel):
            raise InputError(f"file_caps path {rel!r} must be relative to --repo and stay inside it")
    seen = {}
    for rel in cfg["file_caps"]:
        k = os.path.normcase(os.path.normpath(rel.replace("\\", "/")))
        if k in seen:
            raise InputError(f"file_caps {seen[k]!r} and {rel!r} are the same file")
        seen[k] = rel
    cfg["file_caps"] = {rel.replace("\\", "/"): v for rel, v in cfg["file_caps"].items()}
    return cfg


# ---------------------------------------------------------------- machine
def run_cmd(args, timeout=60):
    try:
        r = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           creationflags=NOWIN, timeout=timeout)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def powershell(cmd):
    return run_cmd(["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd])


def parse_etime(s):
    """ps etime '[[dd-]hh:]mm:ss' -> hours."""
    try:
        days, _, rest = s.strip().rpartition("-")
        parts = [int(x) for x in rest.split(":")]
        while len(parts) < 3:
            parts.insert(0, 0)
        h, m, sec = parts[-3:]
        return (int(days or 0) * 86400 + h * 3600 + m * 60 + sec) / 3600
    except ValueError:
        return None


def processes_live():
    """All processes as dicts {name, pid, ppid, age_h, mb}; [] when the list cannot be read."""
    out = []
    if platform.system() == "Windows":
        js = powershell("Get-CimInstance Win32_Process | Select-Object Name,ProcessId,ParentProcessId,"
                        "@{n='Start';e={if($_.CreationDate){$_.CreationDate.ToUniversalTime().ToString('s')}}},"
                        "@{n='MB';e={[int]($_.WorkingSetSize/1MB)}} | ConvertTo-Json -Compress")
        try:
            data = json.loads(js) if js else []
        except ValueError:
            return []
        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        for p in data if isinstance(data, list) else [data]:
            if not isinstance(p, dict):
                continue
            age = None
            if p.get("Start"):
                try:
                    age = (now - dt.datetime.fromisoformat(p["Start"])).total_seconds() / 3600
                except ValueError:
                    pass
            out.append({"name": norm(p.get("Name") or ""), "pid": p.get("ProcessId"),
                        "ppid": p.get("ParentProcessId"), "age_h": age, "mb": p.get("MB") or 0})
        return out
    txt = run_cmd(["ps", "-A", "-o", "pid=,ppid=,etime=,rss=,comm="])
    for ln in txt.splitlines():
        parts = ln.split(None, 4)
        if len(parts) < 5:
            continue
        try:
            out.append({"name": norm(parts[4].strip()), "pid": int(parts[0]), "ppid": int(parts[1]),
                        "age_h": parse_etime(parts[2]), "mb": int(parts[3]) // 1024})
        except ValueError:
            continue
    return out


def ram_free_gb_live():
    if platform.system() == "Windows":
        v = powershell("(Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory")
        try:
            return int(v) / 1024 / 1024
        except ValueError:
            return None
    try:
        with open("/proc/meminfo", encoding="ascii") as f:
            for ln in f:
                if ln.startswith("MemAvailable:"):
                    return int(ln.split()[1]) / 1024 / 1024
    except (OSError, ValueError, IndexError):
        pass
    return None  # macOS and others: not measured


def load_snapshot(path):
    """A saved machine state instead of the live one (demo, tests, another machine's export).
    Anything malformed is an InputError, never a silent 'no findings'."""
    d = load_json(path, "snapshot")
    if not isinstance(d, dict) or not isinstance(d.get("processes"), list):
        raise InputError("snapshot must be an object with a 'processes' list")
    free = d.get("ram_free_gb")
    if free is not None and not finite_number(free):
        raise InputError("snapshot ram_free_gb must be a number >= 0 or null")
    procs = []
    for i, p in enumerate(d["processes"]):
        if not isinstance(p, dict) or not isinstance(p.get("name"), str) or not p["name"].strip():
            raise InputError(f"snapshot process #{i} needs a 'name'")
        pid, ppid = p.get("pid"), p.get("ppid", -1)
        if isinstance(pid, str) and pid.strip().isdigit():
            pid = int(pid)
        if isinstance(ppid, str) and ppid.strip().isdigit():
            ppid = int(ppid)
        if not whole_number(pid) or not whole_number(ppid):
            raise InputError(f"snapshot process #{i} needs whole-number 'pid' and 'ppid'")
        age, mb = p.get("age_h"), p.get("mb", 0)
        if (age is not None and not finite_number(age)) or not finite_number(mb if mb is not None else 0):
            raise InputError(f"snapshot process #{i}: 'age_h' and 'mb' must be numbers >= 0")
        procs.append({"name": norm(p["name"]), "pid": pid, "ppid": ppid, "age_h": age, "mb": int(mb or 0)})
    posix = d.get("posix", False)
    if not isinstance(posix, bool):
        raise InputError("snapshot 'posix' must be true or false")
    return procs, free, posix


def machine_section(cfg, procs, free, posix):
    """Returns (lines, findings, unchecked)."""
    lines, finds, unchecked = ["", "## Machine"], [], []
    if free is None:
        lines.append("- Free RAM: not measured on this system")
        unchecked.append("free RAM")
    else:
        lines.append(f"- Free RAM: {free:.1f} GB (min {cfg['ram_free_gb_min']:g})")
        if free < cfg["ram_free_gb_min"]:
            finds.append(f"free RAM only {free:.1f} GB")
    if not procs:
        lines.append("- Process list: could not be read")
        unchecked.append("process list")
        return lines, finds, unchecked

    def key(n):
        return n[:COMM_LEN] if posix else n

    by = {}
    for p in procs:
        by.setdefault(key(p["name"]), []).append(p)
    byid = {p["pid"]: p for p in procs}
    names = list(dict.fromkeys(list(cfg["watch"]) + list(cfg["max_count"]) + list(cfg["orphans"])))
    if posix:
        for k in NAME_KEYS:
            cut = {}
            for n in cfg[k]:
                if key(n) in cut:
                    unchecked.append(f"{k} names {cut[key(n)]} and {n} (the same {COMM_LEN} characters on Linux)")
                cut.setdefault(key(n), n)
    for n in names:
        lst = by.get(key(n), [])
        mb = sum(p["mb"] or 0 for p in lst)
        row = f"- {n}: {len(lst)} processes, {mb} MB"
        if n in cfg["watch"]:
            hours = cfg["watch"][n]
            old = [p for p in lst if p["age_h"] is not None and p["age_h"] > hours]
            row += f", older than {hours:g} h: {len(old)}"
            if old:
                row += f" (PID {', '.join(str(p['pid']) for p in old[:8])})"
                finds.append(f"{len(old)}x {n} older than {hours:g} h")
        lines.append(row)
        if n in cfg["max_count"] and len(lst) > cfg["max_count"][n]:
            finds.append(f"{len(lst)} {n} processes ({mb} MB)")

    def orphan(p):
        parent = byid.get(p["ppid"])
        if parent is None or (posix and p["ppid"] == 1):
            return True
        # a parent younger than its child is a reused PID, so the real parent is gone
        return parent["age_h"] is not None and p["age_h"] is not None and parent["age_h"] < p["age_h"]

    for n in cfg["orphans"]:
        orph = [p for p in by.get(key(n), []) if orphan(p)]
        if orph:
            lines.append(f"- {n} without a live parent: {len(orph)} (PID {', '.join(str(p['pid']) for p in orph[:8])})")
            finds.append(f"{len(orph)}x orphaned {n}")
    for n, hours in cfg["long_running"].items():
        for p in by.get(key(n), []):
            if p["age_h"] is not None and p["age_h"] > hours:
                lines.append(f"- {n}: PID {p['pid']} running {p['age_h']:.0f} h (max {hours:g} h)")
                finds.append(f"{n} running {p['age_h']:.0f} h (stuck?)")
    for n in cfg["must_run"]:
        if by.get(key(n)):
            lines.append(f"- {n}: running ({len(by[key(n)])} processes)")
        else:
            lines.append(f"- {n}: NOT RUNNING")
            finds.append(f"{n} is not running")
    return lines, finds, unchecked


# ---------------------------------------------------------------- tokens
def under(path, base):
    p = os.path.normcase(os.path.abspath(path)).rstrip("\\/")
    b = os.path.normcase(os.path.abspath(base)).rstrip("\\/")
    return p == b or p.startswith(b + os.sep)


def token_numbers(projects, days, repo, now, this_project_only=False):
    runs = ta.collect(projects, now - dt.timedelta(days=days))
    if this_project_only:
        runs = [r for r in runs if r["cwd"] and under(r["cwd"], repo)]
    if not runs:
        return None
    _agents_def, skills_def = ta.load_definitions(repo)
    by_agent = ta.analyse(runs, skills_def)[0]
    main = by_agent.get(ta.MAIN) or {}
    return {"days": days,
            "total_wt": int(round(sum(a["wt"] for a in by_agent.values()))),
            "main_wt": int(round(main.get("wt", 0))),
            "start_median": int(statistics.median(main["startups"])) if main.get("startups") else None,
            "images": sum(a["img"] for a in by_agent.values()),
            "agents": {name: int(round(a["wt"])) for name, a in sorted(by_agent.items())}}


def pct(new, old, label):
    if new is None or not old:
        return ""
    return f" ({(new - old) / old * 100:+.0f} % vs {label})"


def days_between(a, b):
    return (dt.date.fromisoformat(b) - dt.date.fromisoformat(a)).days


def scope_id(projects, repo, this_project_only):
    """Short hash of what was counted, so runs over other log folders are never compared.
    A hash, not the path, so the state file carries no local path."""
    s = os.path.normcase(os.path.abspath(projects)) + "|" + (os.path.normcase(os.path.abspath(repo)) if this_project_only else "*")
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:12]


def pick_previous(history, today, days, scope=None):
    """Latest earlier run with the same window at least days-1 days back (a weekly run a day
    early still counts); else the latest earlier one with the same window. Returns (prev, older)
    where older is the latest same-window run three to six windows before prev (creep check)."""
    same = [h for h in history if h["date"] < today and h["days"] == days and h.get("scope") in (None, scope)]
    spaced = [h for h in same if days_between(h["date"], today) >= days - 1]
    prev = (spaced or same or [None])[-1]
    if prev is None:
        return None, None
    before = [h for h in same if 3 * days - 1 <= days_between(h["date"], prev["date"]) <= 6 * days + 1]
    return prev, (before[-1] if before else None)


def token_section(cfg, cur, prev, older, today):
    """Returns (lines, findings, unchecked)."""
    lines, finds, unchecked = [f"## Tokens (last {cur['days']} days)"], [], []
    p = prev or {}
    pd = p.get("date", "")
    f = ta.fmt
    compare = bool(prev)
    if prev:
        gap = days_between(pd, today)
        if gap < cur["days"] - 1:
            lines.append(f"- Previous {cur['days']}-day run was only {gap} days ago ({pd}), so the windows overlap.")
            unchecked.append(f"token trend (previous {cur['days']}-day run only {gap} days ago)")
            compare = False
        elif gap > 3 * cur["days"]:
            lines.append(f"- Previous {cur['days']}-day run is {gap} days old ({pd}).")
            unchecked.append(f"token trend (previous {cur['days']}-day run is {gap} days old)")
            compare = older = False
        elif not p.get("total_wt"):
            unchecked.append(f"token trend (run {pd} has no total)")
            compare = False
    else:
        lines.append(f"- No earlier {cur['days']}-day run in the state file, so no comparison this time.")
        unchecked.append(f"token trend (no earlier {cur['days']}-day run)")
    lines.append(f"- Total: {f(cur['total_wt'])} WT" + pct(cur["total_wt"], p.get("total_wt"), pd))
    start = (f"; startup context median {f(cur['start_median'])} tok" + pct(cur["start_median"], p.get("start_median"), pd)
             if cur["start_median"] is not None else "")
    lines.append(f"- Main thread: {f(cur['main_wt'])} WT{start}")
    lines.append(f"- Screenshots: {cur['images']}" + pct(cur["images"], p.get("images"), pd))
    if p.get("agents"):
        deltas = sorted(((cur["agents"].get(k, 0) - p["agents"].get(k, 0), k)
                         for k in set(cur["agents"]) | set(p["agents"])), reverse=True)
        ups = [(d, k) for d, k in deltas if d > 0][:3]
        if ups:
            lines.append("- Biggest increases: " + ", ".join(
                f"`{k}` +{f(d)} WT" + (f" (+{d / p['agents'][k] * 100:.0f} %)" if p["agents"].get(k) else " (new)")
                for d, k in ups))
    if compare and cur["total_wt"] > p["total_wt"] * (1 + cfg["token_growth_max_pct"] / 100):
        finds.append(f"tokens +{(cur['total_wt'] - p['total_wt']) / p['total_wt'] * 100:.0f} % against {pd}")
    elif older and older.get("total_wt") and cur["total_wt"] > older["total_wt"] * (1 + cfg["token_creep_max_pct"] / 100):
        finds.append(f"tokens +{(cur['total_wt'] - older['total_wt']) / older['total_wt'] * 100:.0f} % since {older['date']} (slow creep)")
    if cur["start_median"] is None:
        unchecked.append("startup context (no main-thread session in the window)")
    elif cur["start_median"] > cfg["start_context_max"]:
        finds.append(f"startup context {cur['start_median'] / 1000:.0f}k tok (cap {cfg['start_context_max'] / 1000:.0f}k)")
    return lines, finds, unchecked


def trend_section(history):
    if len(history) < 2:
        return []
    L = ["", "## Trend", "", "| Run | Days | Total WT | Main thread WT | Startup median | Screenshots |", "|---|---:|---:|---:|---:|---:|"]
    for h in history[-HISTORY_KEEP:]:
        cell = [ta.fmt(h[k]) if h.get(k) is not None else "-" for k in NUM_FIELDS]
        L.append(f"| {h['date']} | {h['days']} | {cell[0]} | {cell[1]} | {cell[2]} | {cell[3]} |")
    return L


# ---------------------------------------------------------------- files
def files_section(cfg, repo, projects):
    lines, finds, unchecked = ["", "## Files every session loads"], [], []
    for rel, cap in cfg["file_caps"].items():
        p = os.path.join(repo, rel)
        if not os.path.isfile(p):
            lines.append(f"- {rel}: {'not a file' if os.path.exists(p) else 'missing'}")
            unchecked.append(rel)
            continue
        size = os.path.getsize(p)
        lines.append(f"- {rel}: {ta.fmt(size)} B (cap {ta.fmt(cap)})")
        if size > cap:
            finds.append(f"{rel} {ta.fmt(size)} B (cap {ta.fmt(cap)})")
    total = 0
    if not os.path.isdir(projects):
        lines.append("- Session logs: folder not found")
        unchecked.append("session log folder")
        return lines, finds, unchecked
    for root, _d, files in os.walk(projects):
        for fn in files:
            if fn.endswith(".jsonl"):
                try:
                    total += os.path.getsize(os.path.join(root, fn))
                except OSError:
                    pass
    gb = total / 1024 ** 3
    lines.append(f"- Session logs: {gb:.2f} GB" if gb >= 0.1 else f"- Session logs: {total / 1024 ** 2:.1f} MB")
    if gb > cfg["logs_gb_max"]:
        finds.append(f"session logs {gb:.1f} GB (cap {cfg['logs_gb_max']:g} GB)")
    return lines, finds, unchecked


# ---------------------------------------------------------------- state
def clean_entry(h):
    """A history entry with the expected shape, or None."""
    if not isinstance(h, dict) or not isinstance(h.get("date"), str) or not DATE_RE.match(h["date"]):
        return None
    try:
        dt.date.fromisoformat(h["date"])
    except ValueError:
        return None
    if not isinstance(h.get("days"), int) or isinstance(h.get("days"), bool) or not 1 <= h["days"] <= MAX_DAYS:
        return None
    if any(h.get(k) is not None and not finite_number(h.get(k)) for k in NUM_FIELDS):
        return None
    agents = h.get("agents", {})
    if not isinstance(agents, dict) or not all(isinstance(k, str) and finite_number(v) for k, v in agents.items()):
        return None
    scope = h.get("scope")
    if scope is not None and not (isinstance(scope, str) and re.fullmatch(r"[0-9a-f]{12}", scope)):
        return None
    e = {"date": h["date"], "days": h["days"], **{k: h.get(k) for k in NUM_FIELDS}, "agents": agents}
    if scope:
        e["scope"] = scope
    return e


def aside_name(path):
    n, i = path + ".bad", 1
    while os.path.exists(n):
        n, i = f"{path}.bad{i}", i + 1
    return n


def read_state(path, today):
    """Returns (state, notes, aside). Refuses (InputError) a path that is not this tool's state
    file. For a file that is clearly this tool's state but damaged (cut off mid-write), aside is
    the fresh name main() moves it to just before writing; nothing is moved here."""
    if os.path.isdir(path):
        raise InputError(f"--state {path} is a folder")
    if not os.path.exists(path):
        return {"history": []}, [], None
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            text = f.read()
    except OSError as e:
        raise InputError(f"cannot read --state {path}: {e}")
    try:
        st = json.loads(text, parse_constant=reject_constant)
    except (ValueError, RecursionError) as e:
        if not text.startswith('{\n "history": ['):  # exactly how this tool starts its own file
            raise InputError(f"--state {path} is not readable JSON and does not look like a weekly_check state file; refusing to touch it")
        bad = aside_name(path)
        return {"history": []}, [f"state file was damaged ({type(e).__name__}), moved to {os.path.basename(bad)}; no comparison this run"], bad
    if not isinstance(st, dict) or not isinstance(st.get("history"), list) or not set(st) <= STATE_KEYS:
        raise InputError(f"--state {path} does not look like a weekly_check state file; refusing to touch it")
    hist, dropped, future = [], 0, 0
    for h in st["history"]:
        c = clean_entry(h)
        if c is None:
            dropped += 1
        else:
            future += c["date"] > today
            hist.append(c)
    if st["history"] and not hist:
        raise InputError(f"--state {path} has a history list with no entry this tool wrote; refusing to touch it")
    hist.sort(key=lambda h: (h["date"], h["days"]))
    notes = [f"{dropped} malformed history entr{'y' if dropped == 1 else 'ies'} dropped from the state file"] if dropped else []
    if future:
        notes.append(f"{future} history entr{'y is' if future == 1 else 'ies are'} dated after {today}; kept, but not compared")
    return {"history": hist}, notes, None


def prune(history, today):
    """Keep runs of the last HISTORY_WINDOWS windows of each length (and all future-dated ones)."""
    return [h for h in history if h["date"] > today or days_between(h["date"], today) <= HISTORY_WINDOWS * h["days"]]


def write_atomic(path, text):
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".weekly-check-", suffix=".tmp")  # new file, never an existing one
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def move_no_replace(src, dst):
    """Rename that refuses to replace an existing target (os.replace would)."""
    if os.name == "nt":
        os.rename(src, dst)  # Windows rename fails if dst exists
    else:
        os.link(src, dst)    # fails if dst exists
        os.unlink(src)


def same_file(a, b):
    if os.path.exists(a) and os.path.exists(b):
        try:
            return os.path.samefile(a, b)  # also catches links
        except OSError:
            pass
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def check_writable(path, what):
    """Refuse a target whose parent is a file, or an existing file that is not our own output."""
    parent = os.path.dirname(os.path.abspath(path))
    while parent and not os.path.exists(parent):
        nxt = os.path.dirname(parent)
        if nxt == parent:
            break
        parent = nxt
    if parent and not os.path.isdir(parent):
        raise InputError(f"{what} {path}: {parent} is a file, not a folder")
    if os.path.isdir(path):
        raise InputError(f"{what} {path} is a folder")
    if platform.system() == "Windows":
        rest = os.path.splitdrive(os.path.abspath(path))[1]
        base = os.path.basename(path)
        if ":" in rest or base != base.rstrip(". ") or re.search(r"~[0-9]", base):
            raise InputError(f"{what} {path}: use a plain file name (no ':', no trailing dot or space, no short 8.3 name)")


def looks_like_our_report(path):
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            lines = [f.readline() for _ in range(3)]
    except OSError:
        return False
    return (bool(re.match(r"Weekly check [0-9]{4}-[0-9]{2}-[0-9]{2}: ", lines[0])) and lines[1] == "\n"
            and lines[2].startswith("_weekly_check.py ") and "Read-only: it called no model" in lines[2])


# ---------------------------------------------------------------- main
def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", default=".", help="project folder: file caps are relative to it, reports go to its token-audit-reports/")
    ap.add_argument("--projects", default=None, help="session log folder (default: $CLAUDE_CONFIG_DIR/projects or ~/.claude/projects)")
    ap.add_argument("--this-project-only", action="store_true", help="count only sessions that ran inside --repo (default: every project in the log folder)")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--config", help="JSON with thresholds, see examples/weekly-check.example.json")
    ap.add_argument("--out", help="report file (default <repo>/token-audit-reports/weekly-check-DATE.md)")
    ap.add_argument("--state", help="state file (default <repo>/token-audit-reports/weekly-check-state.json)")
    ap.add_argument("--no-audit", action="store_true", help="skip the token part (seconds instead of minutes on big logs)")
    ap.add_argument("--no-processes", action="store_true", help="skip RAM and processes")
    ap.add_argument("--processes-from", help="read processes and RAM from a JSON snapshot instead of this machine")
    ap.add_argument("--strict", action="store_true", help="exit 1 on findings, 3 when something could not be checked")
    ap.add_argument("--today", help=argparse.SUPPRESS)  # fixed date for reproducible examples and tests
    ap.add_argument("--version", action="version", version=__version__)
    a = ap.parse_args(argv)
    if not 1 <= a.days <= MAX_DAYS:
        ap.error(f"--days must be between 1 and {MAX_DAYS}")
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    today = a.today or dt.date.today().isoformat()
    try:
        try:
            if not DATE_RE.match(today):
                raise ValueError
            dt.date.fromisoformat(today)
        except ValueError:
            raise InputError("--today must be a real date YYYY-MM-DD")
        if not os.path.isdir(a.repo):
            raise InputError(f"--repo {a.repo} is not a folder")
        cfg = load_config(a.config)
        reports = os.path.join(a.repo, "token-audit-reports")
        out = a.out or os.path.join(reports, f"weekly-check-{today}.md")
        state_path = a.state or os.path.join(reports, "weekly-check-state.json")
        check_writable(out, "--out")
        check_writable(state_path, "--state")
        for other in [x for x in (a.config, a.processes_from) if x] + [out]:
            if same_file(state_path, other):
                raise InputError("--state must be its own file, not the config, snapshot or report")
        for other in [x for x in (a.config, a.processes_from) if x]:
            if same_file(out, other):
                raise InputError("--out must not be the config or snapshot")
        if os.path.exists(out) and not looks_like_our_report(out):
            raise InputError(f"--out {out} exists and is not a weekly_check report; refusing to overwrite it")
        snapshot = load_snapshot(a.processes_from) if (a.processes_from and not a.no_processes) else None
        state, notes, aside = read_state(state_path, today)
        if aside and same_file(out, aside):
            raise InputError("--out must not be the name the damaged state is moved to")
    except InputError as e:
        print(f"weekly_check: {e}", file=sys.stderr)
        return 2

    projects = a.projects or ta.default_projects()
    history = state["history"]
    body, finds, unchecked = [], [], []
    scope = scope_id(projects, a.repo, a.this_project_only)

    if not a.no_audit:
        cur = token_numbers(projects, a.days, a.repo, dt.datetime.now(), a.this_project_only)
        if cur is None:
            body += [f"## Tokens (last {a.days} days)", "- No session logs in the window."]
            unchecked.append("tokens (no session logs in the window)")
        else:
            cur["date"] = today
            cur["scope"] = scope
            prev, older = pick_previous(history, today, a.days, scope)
            lines, f, u = token_section(cfg, cur, prev, older, today)
            body += lines
            finds += f
            unchecked += u
            history = [h for h in history if (h["date"], h["days"], h.get("scope")) != (today, a.days, scope)] + [cur]
            history.sort(key=lambda h: (h["date"], h["days"]))
            body += trend_section([h for h in history if h["days"] == a.days and h.get("scope") in (None, scope)])
    if not a.no_processes:
        procs, free, posix = snapshot if snapshot else (processes_live(), ram_free_gb_live(), platform.system() != "Windows")
        lines, f, u = machine_section(cfg, procs, free, posix)
        body += lines
        finds += f
        unchecked += u
    lines, f, u = files_section(cfg, a.repo, projects)
    body += lines
    finds += f
    unchecked += u

    head = f"Weekly check {today}: " + ("; ".join(finds) if finds else "no findings")
    if unchecked:
        head += "; NOT CHECKED: " + ", ".join(unchecked)
    skipped = [x for x, on in (("tokens (--no-audit)", a.no_audit), ("machine (--no-processes)", a.no_processes)) if on]
    if skipped:
        head += "; SKIPPED: " + ", ".join(skipped)
    if notes:
        head += f"; {len(notes)} NOTE{'S' if len(notes) > 1 else ''} in the report"
    intro = [head, "", f"_weekly_check.py {__version__}. Read-only: it called no model, stopped no process and "
             "changed no file except this report and its state file._", ""]
    intro += [f"> Note: {n}" for n in notes] + ([""] if notes else [])
    state = {"history": prune(history, today), "last_run": today, "last_summary": head}
    try:
        if aside:
            move_no_replace(state_path, aside)
            if os.path.exists(out) and same_file(out, aside):
                raise InputError("--out is the moved-aside state file")
        if os.path.exists(out) and not looks_like_our_report(out):
            raise InputError(f"--out {out} exists and is not a weekly_check report; refusing to overwrite it")
        write_atomic(out, "\n".join(intro + body) + "\n")
        # the report first: if --out and --state turn out to be one file under two spellings,
        # the state is not written over the report (and nothing else was there to lose)
        if os.path.exists(state_path) and same_file(state_path, out):
            raise InputError("--out and --state are the same file")
        write_atomic(state_path, json.dumps(state, ensure_ascii=False, indent=1) + "\n")
    except (OSError, InputError) as e:
        print(f"weekly_check: cannot write: {e}", file=sys.stderr)
        return 2
    print(head)
    print(f"Report: {out}")
    if a.strict and finds:
        return 1
    if a.strict and unchecked:
        return 3
    return 0


def cli():
    try:
        return main()
    except Exception as e:  # noqa: BLE001 - a crash must not look like "findings" (exit 1) to a scheduler
        print(f"weekly_check: internal error {type(e).__name__}: {e}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    sys.exit(cli())
