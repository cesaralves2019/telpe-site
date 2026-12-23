// Engines and outputs, shared by the converter and the project page.
import { LEVELS } from "./levels.js?b=20261223a";
export const DIALECTS = {
  athena: "Amazon Athena", presto: "Presto", trino: "Trino", spark: "Spark SQL", databricks: "Databricks",
  hive: "Hive", bigquery: "BigQuery", snowflake: "Snowflake", redshift: "Amazon Redshift", postgres: "PostgreSQL",
  mysql: "MySQL", tsql: "SQL Server", oracle: "Oracle", duckdb: "DuckDB", clickhouse: "ClickHouse", sqlite: "SQLite",
  teradata: "Teradata",
};
export const SOURCES = { pyspark: "PySpark / AWS Glue job (.py)", ...DIALECTS, db2: "IBM Db2", cobol: "COBOL + embedded SQL (Db2)",
  abap: "SAP ABAP (ABAP SQL, CDS, AMDP, BW)" };
// targets: every SQL engine, plus PySpark (DataFrame API code) and SAP (ABAP SQL and CDS views)
export const TARGETS = { ...DIALECTS, pyspark: "PySpark (DataFrame API)", abap: "SAP ABAP (ABAP SQL, CDS)" };
// verified, beta or experimental: levels.js is written from the engine by tools/make_routes.py
export const levelOf = (from, to) => LEVELS[from + ">" + to] || "experimental";
export function showLevel(el, from, to) {
  const l = levelOf(from, to);
  el.hidden = from === to; el.className = "level " + l; el.textContent = window.SP.t("lvl." + l); el.title = window.SP.t("lvl." + l + "S");
}
export const SPARKISH = new Set(["spark", "databricks", "hive"]);
export function outputsFor(target, source) {
  if (target === "abap") return ["cds", "abap", "assessment"];
  if (target === "pyspark") return ["dataframe", "dataframe_glue", "pyspark", "sql", "parity", "assessment"];
  if (source === "cobol") return ["cobol", "sql", "assessment", "parity"];
  let out = ["sql", "dbt"];
  if (SPARKISH.has(target)) out = (target === "hive" ? ["glue", "pyspark"] : ["glue", "pyspark", "databricks"]).concat(out);
  if (target === "athena") out = ["athena_deploy"].concat(out);
  return out.concat(["parity", "assessment"]);
}
