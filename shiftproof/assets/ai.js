// Optional AI review and conversion. The user's own Anthropic API key goes from this browser
// straight to the Anthropic API; nothing is proxied through telpe.ai.
import Anthropic from "https://esm.sh/@anthropic-ai/sdk@1.19.0";

function system(source, target, output) {
  return `You are a senior data engineer reviewing a SQL migration from ${source} to ${target}. The deliverable is: ${output}.
You receive the original code, the ${target} SQL produced by an automatic converter, and the converter's own findings.
Your job: find anything that would make the converted version fail or return different results from the original, beyond what the findings already say.
Check in particular: integer vs decimal division and division by zero, NULL ordering, array indexing, unnest/explode semantics, regexp group defaults, JSON functions, date/time patterns and time zones, CAST failure semantics, functions that do not exist on the target, implicit type coercions, string/date comparisons, identifier quoting and case, window frames, and aggregate ordering.
Statements marked "procedure" (stored procedures, functions, triggers, PL/SQL or T-SQL blocks) were NOT converted by the rules: rewrite each one completely for ${target}, using its procedural language if it has one (PL/pgSQL, Snowflake Scripting, T-SQL, PL/SQL) or, if it has none (Spark, Athena, BigQuery without scripting), the closest idiomatic form, and say which.
If the original is a COBOL program with embedded SQL, keep host variables (:WS-NAME) and the EXEC SQL structure, and check SQLCODE handling for ${target}.
If the original is SAP ABAP (ABAP SQL, CDS views, AMDP SQLScript or BW transformation routines), check the client (MANDT) handling, FOR ALL ENTRIES duplicates and empty tables, selection ranges, IS INITIAL versus NULL, and ABAP logic statements marked "procedure": rewrite those as ${target} SQL or say why they cannot move. If the target is SAP ABAP, check that the ABAP SQL and CDS are valid for ABAP 7.54 or later and on SAP HANA.
If the original is a PySpark or AWS Glue script, also translate the DataFrame API steps (select, filter, groupBy, join, withColumn, write, ...) into ${target} SQL, so the whole job can move.
Answer in this shape, with short headings:
1. Verdict: one line (safe to run / needs changes / will fail).
2. Issues: a numbered list. For each: the exact expression, what differs, and the fix.
3. Corrected ${target} SQL: only the statements you changed or added, complete, in a sql code block. Omit this section if nothing changes.
Be concrete and brief. Do not repeat findings that are already handled unless the handling is wrong.`;
}

export async function review({ apiKey, items, script, source, target, output, lang, onText }) {
  const client = new Anthropic({ apiKey, dangerouslyAllowBrowser: true });
  const parts = [];
  if (script && script.trim()) parts.push(`### Original script\n\`\`\`${/EXEC\s+SQL/i.test(script) ? "cobol" : /^\s*(REPORT|CLASS|FUNCTION|SELECT\s+FROM|define\s|@)/im.test(script) && !/^\s*(import|from)\s/m.test(script) ? "abap" : "python"}\n${script}\n\`\`\``);
  items.forEach((it, i) => {
    const f = it.findings.map((x) => `- [${x.level}] ${x.en}`).join("\n") || "- none";
    const conv = it.kind === "procedure" ? "(not converted: procedural code, rewrite it)" : `\`\`\`sql\n${it.target_sql}\n\`\`\``;
    parts.push(`### Statement ${i + 1}: ${it.name} (${it.kind})\n\nOriginal (${source}):\n\`\`\`sql\n${it.source}\n\`\`\`\n\nConverted (${target}):\n${conv}\n\nConverter findings:\n${f}`);
  });
  const user = parts.join("\n\n") + `\n\n${lang === "pt" ? "Answer in Brazilian Portuguese." : "Answer in English."}`;
  const stream = client.beta.messages.stream({
    model: "claude-opus-5-5",
    max_tokens: 16000,
    betas: ["server-side-fallback-2026-07-01"],
    fallbacks: "default",
    output_config: { effort: "medium" },
    system: system(source, target, output),
    messages: [{ role: "user", content: user }],
  });
  stream.on("text", (delta) => onText(delta));
  const msg = await stream.finalMessage();
  if (msg.stop_reason === "refusal") throw new Error("the model declined this request");
  return msg;
}

export function explainError(err) {
  if (err instanceof Anthropic.AuthenticationError) return "invalid API key (401)";
  if (err instanceof Anthropic.PermissionDeniedError) return "this key has no access to the model (403)";
  if (err instanceof Anthropic.RateLimitError) return "rate limit reached, try again in a minute (429)";
  if (err instanceof Anthropic.BadRequestError) return "request rejected (400): " + err.message;
  if (err instanceof Anthropic.APIError) return `API error ${err.status ?? ""}: ${err.message}`;
  return String((err && err.message) || err);
}
