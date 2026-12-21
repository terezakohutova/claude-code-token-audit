<img src=".github/brand/header.png" alt="Token Audit: Finds which Claude Code subagents waste tokens and why. One offline Python script." width="100%">

# Claude Code token audit

Finds out which of your Claude Code subagents waste tokens, and why. It reads the local session logs and checks every agent for tool definitions it carries in every request but never calls, screenshots that stay in context, files read whole again and again, preloaded skills and short runs that cost more to start than they do. Then it writes ranked proposals with a measured savings estimate.

One Python file, standard library only, no network. A subagent definition with a persona (Tomáš Baťa) runs it for you and edits a definition only when you say yes. A second script, `weekly_check.py`, turns it into a weekly health check at zero tokens: token trend against the previous week, startup context, stuck processes and files that grew too big.

## Run it

```
python token_audit.py --repo path/to/your/project
```

That audits the session files changed in the last 7 days in `~/.claude/projects` (or `$CLAUDE_CONFIG_DIR/projects`) against the agents in `path/to/your/project/.claude/agents`. Useful flags:

| Flag | What it does |
|---|---|
| `--days 14` | another window (by file modification time, so a resumed older session counts whole) |
| `--top 15` | longer lists of eaters and proposals |
| `--agent code-reviewer` | one subagent type only |
| `--out report.md`, `--json agg.json` | also write the report or the raw aggregates to a file |
| `--list-sessions`, `--session "checkout"` | one row per named session, main thread plus its subagents |
| `--projects DIR` | another log folder |

Try it without your own logs first:

```
python examples/make_synthetic_logs.py demo-logs # git-ignored
python token_audit.py --projects demo-logs/projects --repo examples/demo-project
```

## What came out on the demo

The demo is a made-up web shop with three subagents: `code-reviewer` (Opus, high effort), `browser-checker` (takes screenshots) and `docs-writer` (preloads a long style guide). Its logs are written by [examples/make_synthetic_logs.py](examples/make_synthetic_logs.py), and [examples/sample-report.md](examples/sample-report.md) is the unedited output of the command above (made with a fixed report date). On every CI run a test regenerates the logs and the report and fails if the report differs. The top proposals:

1. **short subagent runs** - `code-reviewer`: 5 of 5 runs had at most 4 requests, median startup context ~5 125 tok. Saving ~48 639 WT.
2. **screenshots** - `browser-checker`: 32 images, ~43 680 tok. Saving ~39 094 WT.
3. **repeated read** - `docs/api-spec.md` read again twice within the same run. Saving ~34 800 WT.
4. **unused tool grant** - `browser-checker`: 6 of its 9 tools never called (`Grep, Read, WebFetch, mcp__browser__console_messages, mcp__browser__form_input, mcp__browser__upload_file`). Saving ~17 458 WT.

It also flags `code-reviewer` for a human look: Opus at high effort for 2.6 requests and about 1 200 output tokens per run.

## What it measures

| Metric | Source in the logs | Precision |
|---|---|---|
| Tokens per agent (input, cache write, cache read, output) | `message.usage`, deduplicated by message id + request id | exact |
| Startup context of a run | usage of the first request | exact |
| System prompt and tool definition size | `api-request-shape` record (`system`, `tools`) | estimate, characters/3.5 |
| Unused tool grants | tools in `api-request-shape` vs. actual `tool_use` calls | exact counts, estimated tokens |
| Screenshots | images in tool results, width*height/750 | estimate |
| Big and repeated file reads | `Read` results, repeats within one run | estimate |
| Short subagent runs | runs with at most 4 requests | exact |
| Skills | `Skill` calls and slash commands, plus `SKILL.md` size | estimate |
| Model and effort | `message.model`, `effort` | exact |

**WT (weighted tokens)** = input + 1.25 * cache write 5 min + 2 * cache write 1 h + 0.1 * cache read + 5 * output. A relative cost in "fresh input token" units of the same model, from the ratios in Anthropic's price list. It does not compare Opus with Sonnet.

**Carry.** Content that enters the context at request *i* is paid once as a cache write and then as a cache read in every later request of that run. A 20k-token file read at the start of a 200-request run costs about 25k + 200 * 20k * 0.1 = 425k WT. Compaction shortens this, so carry is an upper estimate; the totals per agent are exact.

`api-request-shape` records appear in logs from about Claude Code 2.1.300 on. Older logs still get the token numbers, and the report says what it could not measure.

## Privacy

Session logs hold your conversations. The report carries only numbers, agent, skill, tool and model names, session names and the paths of files that were read (relative to the project, or with your home folder shown as `~`). No prompt, reply or tool output. A test fills the synthetic logs with a marker string in every prompt, reply, tool result and system prompt and fails if the marker shows up in the report, the JSON or the session table. Keep reports out of git anyway, since file paths and session names can say more than you want.

## The agent

[.claude/agents/token-auditor.md](.claude/agents/token-auditor.md) runs the script, checks each finding against the actual definition (a tool that is never called may still be described for a rare case), ranks proposals and edits a definition only on your explicit go. Structural changes (merging agents, a different model) it only proposes. It speaks as Tomáš Baťa, the Czech shoemaker who ran his company on numbers measured every day, in chat only.

To use it, copy `token_audit.py`, `weekly_check.py` and `.claude/agents/token-auditor.md` into your project, keeping the same relative layout, and add `token-audit-reports/` to `.gitignore`.

## Weekly check (zero tokens)

`weekly_check.py` is meant for a scheduler, once a week before you start work. It calls no model, so it costs nothing to run. It reads the session logs through `token_audit.py`, looks at the process list and a few file sizes, and writes a short report whose first line is the whole verdict, e.g. `Weekly check 2026-01-07: tokens +32 % against 2025-12-31; 3x orphaned node`. Anything it could not check (no session logs in the window, no earlier run to compare with, one that is too close or older than three windows, no main-thread session for the startup check, a log folder that does not exist, a process list it could not read, free RAM it could not measure, a capped file that does not exist) is in that line too, after `NOT CHECKED:`, so a wrong path never reads as "no findings". Parts you turned off with `--no-audit` or `--no-processes` follow after `SKIPPED:`, and the number of notes about the state file is given there as well. Your morning routine or a person reads that one line; the rest is there when something is flagged.

```
python weekly_check.py --repo path/to/your/project
```

| Part | What it reports | Finding when |
|---|---|---|
| Tokens | total WT for the window, main thread WT, median startup context of the main thread, screenshots, the three agents that grew most, a trend table of the last 12 runs | total grew more than 25 % against the previous run, or more than 50 % against the latest run three to six windows before that (slow creep); startup context median above 70 000 tok |
| Machine | free RAM; for each watched process name its count, memory and how many are older than 24 h; processes whose parent is gone; tools that run too long; tools that should run and do not | free RAM under 4 GB; any watched process too old; more than 12 `node`; an orphan; a `long_running` tool over its hours; a `must_run` tool missing |
| Files | sizes of files every session loads (CLAUDE.md, a running to-do list) against a cap; total size of the session logs | a file over its cap; logs over 5 GB |

All thresholds and names live in a JSON config, see [examples/weekly-check.example.json](examples/weekly-check.example.json). Unknown keys, wrong types, `NaN`, infinite, huge or negative numbers, two names for the same process, the same file twice (`notes\todo.md` and `notes/todo.md`; backslashes work on every system) and file paths outside `--repo` stop the run with exit code 2 before anything is written, so a typo in a key never turns a check off quietly. A mistyped process name cannot be caught this way (a process that is not running looks the same), so check the first report. `long_running` is for a backup or sync tool that should finish within some hours, `must_run` for a client that should always be up. Names are executable names without `.exe`, compared case-insensitively: a tool started as `python3 backup.py` shows up as `python3`, and on Linux `ps` cuts names to 15 characters, which the check accounts for (two configured names that share their first 15 characters show up under NOT CHECKED there).

| Flag | What it does |
|---|---|
| `--config weekly-check.json` | your thresholds and process names |
| `--no-audit` | machine and files only, seconds instead of minutes on big logs |
| `--no-processes` | skip RAM and processes |
| `--processes-from snapshot.json` | read processes and RAM from a saved snapshot (demo, tests) |
| `--strict` | exit code 1 on a finding, 3 when there is no finding but something was not checked, for a scheduler that alerts on failure. Always: 2 for a bad argument, config, snapshot or output path (nothing is written), 4 for an unexpected internal error, so a crash never looks like a finding |
| `--this-project-only` | count only sessions that ran inside `--repo`; by default every project in the log folder counts |
| `--out`, `--state` | report and state file (default `token-audit-reports/` in `--repo`) |

It only reads. It never stops a process, even an orphaned one: it prints the PIDs and you decide. A process counts as orphaned when its parent is gone, when its parent PID now belongs to a younger process (a reused PID), or on Linux and macOS when it was handed to PID 1. On systemd desktops orphans are often handed to `systemd --user` instead, which this does not catch.

How the comparison works: each run is stored by date and window length. A run compares with the latest earlier run of the same `--days` that is at least one window back (a day early is fine), so an ad-hoc run in the middle of the week does not become next Monday's baseline, and a `--days 14` run never replaces the weekly one. If the only earlier run is closer, the windows overlap and the trend is NOT CHECKED rather than compared. Runs over another log folder (or with and without `--this-project-only`) are never compared with each other; the state stores a short hash of that scope, not the path. Entries without a scope (written by hand, like the demo's earlier runs) match any scope. The state file keeps the runs of the last 16 windows of each length, so a burst of daily runs cannot push the weekly ones out; the trend table shows the last 12 runs of the current length.

The state file is handled with care. If `--state` points at a folder, at a file that is not exactly this tool's state (an empty file, `{}`, another tool's JSON even with a `history` key, a JSON-with-comments settings file), or at the config, snapshot or report, the run stops with exit 2 and touches nothing. Only a file that starts exactly like this tool's state but is cut off is moved aside as `.bad` (then `.bad1`, `.bad2`, never overwritten). Malformed entries are dropped with a note; entries dated after today are kept but not compared. `--out` replaces only an earlier report of this tool (a file whose first line is `Weekly check YYYY-MM-DD: ` followed by its version line), never any other file and never the state under another spelling: the report is written first, and if both names turn out to be one file the run stops before the state is written. On Windows a name with `:`, a trailing dot or space, or a short 8.3 form (`~1`) is refused, since those reach other files or streams. Files saved with a UTF-8 BOM, as Windows tools often do, are read normally.

Processes are read with `Get-CimInstance` on Windows and `ps` on Linux and macOS. Free RAM is measured on Windows and Linux; on macOS the report says it was not measured. GB here means 1024³ bytes.

Privacy: the report and state file carry numbers, dates, agent names, PIDs, the process names you configured and the file paths from `file_caps`. No message content and no other process names. By default the token numbers cover every project in the log folder, so agent names from other projects can show up under "Biggest increases"; use `--this-project-only` when that matters.

Try it on the demo (made-up logs, a made-up machine with a stuck backup and three orphaned `node` processes, and two earlier runs for the trend):

```
python examples/make_synthetic_logs.py demo-logs
python -c "import shutil; shutil.copy('examples/weekly-state.example.json', 'demo-logs/weekly-state.json')"
python weekly_check.py --projects demo-logs/projects --repo examples/demo-project --config examples/weekly-check.example.json --processes-from examples/process-snapshot.example.json --state demo-logs/weekly-state.json --out demo-logs/weekly-check.md
```

[examples/sample-weekly-check.md](examples/sample-weekly-check.md) is the unedited output, made with a fixed date (2026-01-07). Your run differs in the date, and because the made-up earlier runs are then old, it also says `NOT CHECKED: token trend (previous 7-day run is N days old)`. A test regenerates the sample on every CI run.

A snapshot for `--processes-from` is JSON: `{"ram_free_gb": 3.2 or null, "posix": false, "processes": [{"name": "node", "pid": 5000, "ppid": 4100, "age_h": 40, "mb": 80}]}`, see [examples/process-snapshot.example.json](examples/process-snapshot.example.json). `posix: true` turns on the Linux rules (15-character names, PID 1 as orphan parent).

Schedule it weekly, for example Monday 7:30:

```
# Linux or macOS, crontab -e
30 7 * * 1 cd ~/projects/shop && python3 /path/to/weekly_check.py --repo . --config weekly-check.json

# Windows, once in a terminal (pythonw: no console window)
schtasks /Create /SC WEEKLY /D MON /ST 07:30 /TN "Claude weekly check" /TR "pythonw D:\tools\token-audit\weekly_check.py --repo D:\projects\shop"
```

## Prior art

Several good tools already count Claude Code tokens. This one does not replace them:

- [ccusage](https://github.com/ryoppippi/ccusage) (MIT): usage and cost by day, month, session, 5-hour block, model and project. The message id + request id deduplication here is the same approach; no code is taken from it.
- Claude Code's own `/usage` (recent versions): share of usage by skill, subagent, plugin and MCP server.
- [token-reporter-plugin](https://github.com/emasoft/token-reporter-plugin) (MIT): hook-based report per subagent, skill and tool for the current session.
- [token-optimizer](https://github.com/alexgreensh/token-optimizer) (PolyForm Noncommercial): per-component audit, re-read detection and coaching with savings estimates.

What this one adds: unused tool grants measured from the real request shape, screenshot cost per agent, the carry model for anything that stays in context, a static size audit of your agent definitions next to their measured runs, and all of it as one offline MIT script you can read in ten minutes.

## Tests

```
python -m unittest discover -s tests -v
```

CI runs them on Linux and Windows with Python 3.10 and 3.13, including one run of `weekly_check.py` against the real machine of the runner.

## Česky

`token_audit.py` změří z lokálních logů Claude Code, kolik tokenů skutečně stojí každý subagent, skill a hlavní vlákno, a navrhne konkrétní úspory s odhadem v číslech: nástroje, které agent nosí v každém požadavku a nikdy nezavolá, screenshoty, opakované čtení stejného souboru, krátké běhy subagentů. Jeden soubor, jen standardní knihovna, nic neposílá ven.

`weekly_check.py` z toho dělá týdenní kontrolu, která nestojí ani jeden token. Pustí se z plánovače jednou týdně a první řádek reportu je celý verdikt: spotřeba proti minulému týdnu, startovní kontext hlavního vlákna, zaseknuté a osiřelé procesy, nástroj, který běží déle, než má, a soubory, které se čtou v každé session a přerostly svůj strop. Co nešlo zkontrolovat (žádné logy, chybí s čím porovnat, nečitelný seznam procesů, chybějící soubor), stojí v prvním řádku za `NOT CHECKED:`, vypnuté části za `SKIPPED:`, takže špatná cesta nikdy nevypadá jako „bez nálezů“. Jen čte, nic nezabíjí ani needituje, prahy a názvy procesů jsou v JSON konfiguraci.

U sebe ho pouštím každé pondělí v 7:30, než začnu pracovat.

## License

MIT, see [LICENSE](LICENSE).

---

<sub>Part of <a href="https://github.com/terezakohutova">Tereza Kohutová's collection</a> of tested tools for marketing work with Claude Code.</sub>
