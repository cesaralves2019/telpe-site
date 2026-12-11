# telpe.ai

Static site, deployed from `main`.

## The root page

`index.html` sends telpe.ai to Shiftproof (`/shiftproof/`).

## Ireland.gov (demo)

`ireland/index.html` (telpe.ai/ireland/) is a demo by Telpe AI: one question box in front of Ireland's public services, in the manner of
America.gov. A sticky band at the top of every screen says **it is a demo and not a government website**; the footer
repeats it with the non-affiliation note and the CC BY 4.0 credit. Everything else reads as the service itself.
It carries 74 plain-language guides (passports, driving licence, PPS number, immigration, benefits, health, tax,
housing, work, and so on), each saying who it is for, what you need, the steps, cost and time, the usual "in my
case" situations, and the official pages it was read from; plus four working "Quick help" tools (official
application trackers, who to tell when you move or change name, a Working Family Payment estimate, phone lines).
Every button opens the official service in a new tab; nothing is submitted on the page.

| Path | What it is |
| --- | --- |
| `content/ie/*.json` | The guides, one file per topic. Only facts read on an official page on the checked date; each guide lists those pages in `src`. `content/ie/NOTES.md` has the content model and working notes. |
| `content/ie/sets/life-events.json` | "What is happening" sets (moved to Ireland, having a baby, lost my job, ...). |
| `tools/ie_build.py` | Validates the guides (ids, internal links, https) and writes them into `ireland/index.html`. Run it after editing content: `python3 tools/ie_build.py`. |
| `tools/ie_check_links.py` | One request per link used in the guides; skips sites whose robots.txt disallows or refuses automated readers. Runs on GitHub (`.github/workflows/ie-data.yml`) and commits `data/ie/links-report.json`. |

Sources are Irish public bodies (gov.ie, Citizens Information, DFA, HSE, Revenue, NDLS/RSA, Immigration Service
Delivery, RTB, An Garda Síochána); their content is re-usable under CC BY 4.0 with attribution, which the page
gives. gov.ie refuses automated readers (HTTP 403), so its catalogue of about 1,400 service pages is not copied:
the search links to gov.ie's own listing instead.

## Earlier pages kept in this repo

| Folder | What it is | Live at |
| --- | --- | --- |
| `company.html`, `studio.html`, `game.html` | The original Telpe AI page (headline and the isometric massing model) and its two companions. | `/company.html` |
| `projects/apuracao-2026/` | 2026 Brazilian runoff results tracker on official TSE data (race card, state map, march-of-the-count chart, projection + Monte Carlo, chatbot, PT/EN/ES). `standalone.html` is the single-file copy; `tools/mock/` is the fake TSE mirror used to test it. | `/projects/apuracao-2026/` |
| `shiftproof/` | Shiftproof (formerly SQLParity, and before that SparkPort): converts SQL between 17 engines (Athena, Presto, Trino, Spark, Databricks, Hive, BigQuery, Snowflake, Redshift, Postgres, MySQL, SQL Server, Oracle, DuckDB, ClickHouse, SQLite, Teradata) and reads IBM Db2, COBOL with EXEC SQL, Teradata BTEQ and PySpark / AWS Glue scripts; risk report per statement; outputs SQL script, dbt models, AWS Glue job, PySpark script, Databricks notebook, Athena deploy script or parity checks. Runs in the browser (Pyodide + the vendored sqlglot wheel in `shiftproof/engine/`), as a CLI (`shiftproof/engine/cli.py`) and as a GitHub Action (`shiftproof/action/`). Details in [shiftproof/README.md](shiftproof/README.md). Free plan converts 3 statements per run in the browser; Pro (coming soon) waitlist is [issue #1](https://github.com/cesaralves2019/telpe-site/issues/1). Tests: `python3 -m pytest shiftproof/tests` (needs `sqlglot==30.40.0`). | `/shiftproof/` |
| `sparkport/` | Redirects to `/shiftproof/` (old name), keeping the query string. | `/sparkport/` |
| `sqlparity/` | Redirects to `/shiftproof/` (old name), keeping the query string. | `/sqlparity/` |
| `projects/tenders/` | Telpe Tenders: landing, `how.html`, `try.html`, `pricing.html`, and the Python service in `backend/`. | `/projects/tenders/` |

Data and automation for the tracker stay at the root so the GitHub Actions keep working: `data/r1-march.json`,
`data/series.json`, `data/live/`, `data/r1/`, `tools/build_r1_march.py`, `tools/record_series.py`,
`tools/eval_projection.py`.
