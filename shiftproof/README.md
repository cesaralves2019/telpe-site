# Shiftproof

Beta. Converts SQL from Athena, Presto and Trino to Spark, AWS Glue and Databricks, and between 17 engines in all,
and writes the queries that compare both sides. Live at https://telpe.ai/shiftproof/.

Every route has a level (`level()` in `engine/shiftproof.py`), shown in the converter, on the landing and on the
route pages:

| Level | What it means | Routes between the 17 engines |
|---|---|---|
| verified | rules, a fixture, and both engines running for real in CI | 5: Trino to Spark; Oracle, SQL Server and MySQL to PostgreSQL; PostgreSQL to DuckDB |
| beta | tested rules for the family of engines, but no fixture for this exact route or an engine that CI cannot run | 96 |
| experimental | no end-to-end test; never called clean | 171 |

COBOL, SAP ABAP and the BI converter (Power BI and Tableau) are experimental. After changing levels, texts or rules:
`python3 shiftproof/tools/make_routes.py` (route pages, sitemap, `assets/levels.js`) and
`node shiftproof/tools/fill_html.mjs` (English texts into the HTML).

Engines (source and target): Athena, Presto, Trino, Spark SQL, Databricks, Hive, BigQuery, Snowflake, Redshift,
PostgreSQL, MySQL, SQL Server, Oracle, DuckDB, ClickHouse, SQLite. PySpark / AWS Glue `.py` scripts as a source.

PySpark as a target (`engine/dataframe.py`): any source is converted to Spark SQL first, with every Spark check,
then written as DataFrame API code (`spark.table`, `join`, `where`, `groupBy`/`agg`, `select`, `orderBy`, window
functions, `union`). An expression with no plain DataFrame call stays as `F.expr("<Spark SQL>")`, and a query
shape the DataFrame API cannot say safely (correlated subqueries, QUALIFY, LATERAL VIEW, ...) stays whole as
`spark.sql(...)` with the reason in the report. `tests/test_dataframe.py` runs every sample query on a local
Spark both ways and needs the same rows (outputs `dataframe`, `dataframe_glue`).

Legacy sources: IBM Db2, COBOL programs with EXEC SQL (the program is written back with the converted SQL),
Teradata BTEQ scripts; stored procedures are kept whole and flagged.

SAP ABAP, both directions (`engine/sap.py`). As a source: ABAP SQL in programs, classes and function modules
(old and strict syntax), CDS views and view entities (associations, parameters, `$session`), CDS analytical
queries (`@Analytics.query`, `provider contract analytical_query`), AMDP SQLScript methods, and BW
transformation routines (start/end routines, field routines). The client (MANDT), selection ranges
(`IN s_xxx`), `FOR ALL ENTRIES`, `IS INITIAL`, `SELECT SINGLE`, `UP TO n ROWS`, `ORDER BY PRIMARY KEY`, `div`,
`division` and the date functions keep SAP's meaning; BW lookup loops (`LOOP AT ... READ TABLE ...`) become one
`UPDATE`. ABAP logic that is not data access is listed for rewrite, never dropped. Optional SAP context makes
it exact: `define table` sources, a DD03L export (CSV/TSV) or abapGit `.tabl.xml` / `.dtel.xml` files. As a
target: CDS view entities, `define table`, and ABAP SQL (7.54+ strict syntax) in a class or a program.
Classic BEx queries (RSZ tables) have no text form to read; CDS analytical queries are supported.

Outputs: SQL script in dependency order, dbt models (`ref()` / `source()`), AWS Glue job, PySpark script,
Databricks notebook, Athena deploy script (boto3), parity checks, migration assessment (Markdown + CSV, no
statement limit), COBOL program, SAP CDS views + ABAP class (abapGit layout), ABAP program.

## Whole project (Pro)

`/shiftproof/project.html`: drop a folder or a `.zip` (stored or deflate; up to 5,000 files and 64 MB of code).
Every SQL, PySpark, BTEQ, PL/SQL, COBOL and ABAP/CDS file is converted on its own and keeps its path under `converted/`;
the chosen output, `shiftproof_checks.sql`, the assessment and the report cover all files together, so
dependencies across files are respected. Free shows the readiness dashboard and the assessment; Pro downloads
the converted project as a `.zip` and prints a PDF report (the browser's own Save as PDF). Engine:
`convert_project(files_json, options_json)`; zip reader/writer: `assets/zip.js`.

The PDF opens with a page for whoever decides: the verdict in one sentence, risk (low, medium, high), the
effort in working days (a range, called an estimate), the risk areas in business terms (numbers, text, dates and types, functions,
procedures) with how many objects each touches, and the plan with hours per phase. The details for the
engineers follow. The same summary heads `shiftproof_assessment.md` (`executive()` in the engine).

## Test results (demo)

`/shiftproof/demo.html`: the Northbay sample warehouse (`demo/northbay`, PostgreSQL) converted to
Databricks by plain sqlglot and by Shiftproof, both run on real PostgreSQL and Spark with the same data
(`demo/prove.py`, job `demo` in `.github/workflows/shiftproof-live.yml`, result in `demo/proof.json`).
`project.html?demo=northbay` opens the same project with the Pro deliverables unlocked.

## Pass rate on SQL that is not ours (corpus)

`corpus/run.py`, job `corpus` in the same workflow, result in `corpus/results.json`, shown on the same page. The
queries are TPC-H and TPC-DS, in the editions published by Apache Spark and sqlglot, and two public dbt projects
(`corpus/sources.json` has each address, sha256 and licence). They are downloaded at each run and never copied into this
repository: the TPC text belongs to the TPC. Each query runs on the old engine as published, is converted, and runs
on the new one with the same data; every failure is listed, with or without a warning from Shiftproof.
Snowflake, BigQuery, Databricks, Redshift and Teradata are not there: they do not run in CI.

## Licenses

A Pro key is a signed token checked offline. With the license server on (`license/worker.js`, deployed by
`.github/workflows/shiftproof-license.yml` once its three secrets exist), each key also needs a seat: 2
devices by default, a 3rd is refused; see `license/README.md`.

## dbt projects

A folder or `.zip` with `dbt_project.yml` (page above, or `python cli.py dbt <project> --from snowflake --to databricks --out migrated/`):
models, snapshots, analyses and tests are converted with their Jinja kept (`{{ }}` masked as names,
`{% %}` as comments, whole `{% for %}` loops kept as written; if a tag would move, the file is kept as it
was and marked for a person). Macros are converted in place; `snowflake__x` style versions stay as they
are, and the new database gets its own `databricks__x`, converted from the old one. YAML, seeds and docs
are copied. Adds `shiftproof_checks.sql` (one fingerprint per model), `shiftproof_profiles_example.yml`
and `shiftproof_report.md`. `tests/test_dbt.py` builds the converted test project with dbt-duckdb when
`SHIFTPROOF_DBT` points at a dbt.

## Copy the data (Pro)

The project page lists the tables the code reads and does not create (dbt `source()` included, with the
schema from its YAML) and puts a copy kit in `copy/` of the Pro download: `01_unload_<old>.sql` and
`02_load_<new>.sql` (native bulk route through Parquet in cloud storage, where both engines have one:
Snowflake, Databricks, Spark, BigQuery, Redshift and Athena unload; Databricks, Spark, Snowflake,
BigQuery, DuckDB and ClickHouse load), `tables.txt` and a README. For any other pair, or smaller tables:

```bash
export SHIFTPROOF_LICENSE=...
python cli.py copy --from postgres --to snowflake --tables copy/tables.txt \
  --source-url 'postgres://me:${PGPASSWORD}@host/db' --target-url 'snowflake://me@acct/DB/PUBLIC?authenticator=externalbrowser'
python cli.py copy --from snowflake --to databricks --tables a.b,c.d --kit copy/ --stage s3://bucket/sp/
```

Reads in batches, creates each table from the values it sees, writes, then compares the row counts.

## Command line

```bash
pip install sqlglot==30.40.0
curl -sO "https://telpe.ai/shiftproof/engine/{shiftproof,check,prepare,cli,verify,license,copydata,prcomment,bi,bicli,biformula,biread,biwrite,sap,dataframe}.py"
curl -sO https://telpe.ai/shiftproof/engine/functions.json
curl -sO https://telpe.ai/shiftproof/engine/SHA256SUMS
sha256sum -c SHA256SUMS          # every line must say OK (macOS: shasum -a 256 -c SHA256SUMS)

python cli.py engines
python cli.py check   --from athena --to spark views/ --fail-on warning   # exit 1 when something needs a look
python cli.py convert --from bigquery --to snowflake --output dbt --checks models/ --out build/
python cli.py report  --from snowflake --to databricks models/ --lang pt > report.md
python cli.py assess  --from teradata --to snowflake bteq/ --csv inventory.csv
python cli.py convert --from cobol --to oracle src/*.cbl --out migrated/
python cli.py convert --from abap --to snowflake src/ --sap-context ddic/dd03l.csv --sap-client 100 --out migrated/
python cli.py convert --from postgres --to abap --output cds views/ --out sap/
python cli.py convert --from tsql --to pyspark views/ --out jobs/
```

The list comes from the same site, so it catches a broken or partial download. To compare with what is in the repository:
`curl -s https://raw.githubusercontent.com/cesaralves2019/telpe-site/main/shiftproof/engine/SHA256SUMS | sha256sum -c`.

## Parity run on both databases (`verify`)

```bash
pip install pyathena databricks-sql-connector      # only the drivers for your two engines
export DATABRICKS_TOKEN=...  SHIFTPROOF_LICENSE=... # Pro key: all objects (free: 3 per run)
python cli.py verify --from athena --to databricks views/ \
  --source-url "athena://eu-west-1/?s3_staging_dir=s3://bucket/tmp/" \
  --target-url 'databricks://${DATABRICKS_TOKEN}@host/sql/1.0/warehouses/ID'
```

Runs the parity fingerprints on both engines (row count, non-NULL and distinct counts per column) plus the SUM
of numeric columns and the MIN and MAX of numbers, text and dates (byte order, so collations do not matter). Then
it compares a sample of rows by key: the first and last 20 values of the first column that is unique on both sides
(`--sample-rows N`, 0 for none; text is hidden in the report unless `--show-values`). A fingerprint covers up to 20
columns per object: the report says so and lists the ones left out. It is strong evidence, not every row.
Prints a Markdown table (also to the GitHub step summary), exits 1 when anything differs or could not run, and keeps `shiftproof_verified.json`: objects verified, when, and a hash
of their numbers. Accepts SQL files (the checks are built) or a `shiftproof_checks.sql`. Connection URLs:
sqlite, duckdb, postgres, redshift, mysql, mssql, oracle, snowflake, databricks, athena, trino, presto,
bigquery, clickhouse, spark (see `engine/verify.py`); `${NAME}` is read from the environment. Read only;
nothing leaves the machine. The Pro key is checked offline (`engine/license.py`, Ed25519).

Exit codes: 0 ok, 1 findings at or above `--fail-on`, 2 usage or input error.

## GitHub Action

```yaml
- uses: actions/checkout@v4
- uses: cesaralves2019/telpe-site/shiftproof/action@v1
  with:
    from: athena
    to: spark
    paths: views/ jobs/*.sql
    fail-on: warning   # error (default), warning or never
```

The report is written to the job summary.

`v1` follows the compatible versions; each release also has its own tag (`v0.0.1-beta`). To be sure that the code never
changes under you, use the full commit SHA of a release (`...action@<40 hex digits>`). Never use `@main`: it is whatever
was pushed last. The Action pins what it runs itself (`actions/setup-python` by SHA, sqlglot by version and sha256 in
`action/requirements.txt`); in `drivers`, write the versions you tested (`databricks-sql-connector==4.0.0`). Connection
URLs are never printed: errors from the drivers have the host, the password and the URL removed.

### Pull request comments for teams (Pro)

```yaml
on: pull_request
permissions:
  contents: read
  pull-requests: write
jobs:
  shiftproof:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: cesaralves2019/telpe-site/shiftproof/action@v1
        with:
          from: snowflake
          to: databricks
          paths: models/
          comment: true
          license: ${{ secrets.SHIFTPROOF_LICENSE }}
          # optional: compare the changed objects on both databases in every pull request
          drivers: snowflake-connector-python databricks-sql-connector
          source-url: ${{ secrets.SHIFTPROOF_SOURCE_URL }}
          target-url: ${{ secrets.SHIFTPROOF_TARGET_URL }}
```

One comment per pull request, updated on every push: each changed object with its conversion status and
its parity status, read from `shiftproof_verified.json` (verified, verified but changed since, not yet
verified) or from the verify run in this pull request. Commit `shiftproof_verified.json` after a verify
run so the team keeps the list of what already matched.

## Python

```python
import json, shiftproof
r = json.loads(shiftproof.convert(sql, json.dumps({"source": "redshift", "target": "bigquery", "output": "dbt"})))
print(shiftproof.report_markdown(r))
for f in r["files"]:
    print(f["path"])
```

## Parity checks

`--output parity` (or `--checks` on `convert`) writes `shiftproof_checks.sql`: for every object, one query per engine
with the row count and the non-NULL and distinct counts of each column. Run both after the migration; every number
must match.

## Layout

- `engine/check.py`: the last look at every converted statement. It is read back strictly in the target's dialect, searched
  for constructs and functions the target does not have (`engine/functions.json`, written by `tools/make_functions.py`)
  and, where an engine is at hand, prepared there against empty tables (`engine/prepare.py`: DuckDB and SQLite when
  installed, others with `SHIFTPROOF_CHECK="postgres=postgres://... spark=spark://local"`, a scratch database). What does
  not pass is an error. Routes without end-to-end tests (`covered()` in `shiftproof.py`) give "not verified", never "clean".
- `engine/shiftproof.py`: the engine (rules, report, outputs). `engine/cli.py`: the command line.
- `engine/sqlglot-30.40.0-py3-none-any.whl`: vendored for the browser (Pyodide).
- `assets/`: the web page (no build step). `action/`: the GitHub Action.
- `tests/`: `python3 -m pytest shiftproof/tests -q`; `tests/fixtures/` holds one real-world case per route.

## BI reports: Power BI <-> Tableau

`/shiftproof/bi.html`: drop a Tableau workbook (`.twb`, `.twbx`) or a Power BI project (the `.pbip` folder, or a
`.zip` of it). The direction follows the file. A `.pbix` is a closed binary: save it as a Power BI project first.

- Free: the data model in the other tool's format (tables, columns, types, relationships, connections and
  every calculation that translates), and the readiness figures on screen.
- Pro: pages, charts, filters and dashboards rebuilt, plus the full assessment (PDF and Markdown): what was
  converted, what needs a check and what a person must rebuild, each with the reason.
- A formula with no faithful translation is never half translated: it is written as `BLANK()` / `NULL` with the
  original kept beside it, and listed as "rebuild".
- "Compare the numbers": export the same chart as CSV from both tools; the page pairs rows and columns and shows
  every number that differs.

Engine: `engine/biformula.py` (Tableau calculations <-> DAX), `biread.py`, `biwrite.py`, `bi.py`; standard
library only. Command line: `python engine/bicli.py convert report.twb --out out/` and
`python engine/bicli.py compare old.csv new.csv`. The page never reads the data of a dropped report; `convert --data` also
carries the `.csv` files it reads (inside the Power BI query plus a `data/` copy, or packed in the `.twbx`). The two
samples do that with made-up data: `python3 tools/make_bi_samples.py` rebuilds them from `tools/superstore.twb`. Tests: `python3 -m pytest shiftproof/tests/test_bi.py`
(fixtures in `tests/bi/`). Generated Tableau workbooks are checked against Tableau's published XSD and generated
TMDL models against Microsoft's TMDL reader; neither replaces opening the file in the real desktop tool.
