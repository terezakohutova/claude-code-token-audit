Weekly check 2026-01-07: tokens +32 % against 2025-12-31; free RAM only 3.2 GB; 1x claude older than 24 h; 4x node older than 24 h; 14 node processes (1575 MB); 3x orphaned node; backup-tool running 9 h (stuck?); sync-client is not running; notes/todo.md 3 606 B (cap 3 000)

_weekly_check.py 1.1.0. Read-only: it called no model, stopped no process and changed no file except this report and its state file._

## Tokens (last 7 days)
- Total: 741 033 WT (+32 % vs 2025-12-31)
- Main thread: 352 835 WT; startup context median 15 528 tok (+3 % vs 2025-12-31)
- Screenshots: 32 (+52 % vs 2025-12-31)
- Biggest increases: `browser-checker` +146 600 WT (+124 %), `(main thread)` +72 735 WT (+26 %), `docs-writer` +2 014 WT (+4 %)

## Trend

| Run | Days | Total WT | Main thread WT | Startup median | Screenshots |
|---|---:|---:|---:|---:|---:|
| 2025-12-24 | 7 | 498 200 | 251 300 | 14 900 | 18 |
| 2025-12-31 | 7 | 560 400 | 280 100 | 15 100 | 21 |
| 2026-01-07 | 7 | 741 033 | 352 835 | 15 528 | 32 |

## Machine
- Free RAM: 3.2 GB (min 4)
- claude: 2 processes, 1150 MB, older than 24 h: 1 (PID 4100)
- node: 14 processes, 1575 MB, older than 24 h: 4 (PID 5000, 5003, 5007, 5011)
- node without a live parent: 3 (PID 5003, 5007, 5011)
- backup-tool: PID 6100 running 9 h (max 6 h)
- sync-client: NOT RUNNING

## Files every session loads
- CLAUDE.md: 141 B (cap 14 000)
- notes/todo.md: 3 606 B (cap 3 000)
- Session logs: 0.5 MB
