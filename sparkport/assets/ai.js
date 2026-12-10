// Optional AI review. The user's own Anthropic API key goes from this browser straight to the
// Anthropic API; nothing is proxied through telpe.ai.
import Anthropic from "https://esm.sh/@anthropic-ai/sdk@1.19.0";

const SYSTEM = `You are a senior data engineer reviewing a migration of Amazon Athena (Presto/Trino) SQL views to Apache Spark SQL running in AWS Glue 4.0+ (Spark 3.3+, ANSI mode off, session time zone UTC).
You receive the original Athena SQL, the Spark SQL produced by an automatic converter, and the converter's own findings.
Your job: find anything that would make the Spark version fail or return different results from Athena, beyond what the findings already say.
Check in particular: integer vs decimal division, NULL ordering, array indexing, ordinality, regexp group defaults, JSON functions, date/time patterns and time zones, CAST failure semantics, functions that do not exist in Spark, implicit type coercions, string/date comparisons, window frames, and aggregate ordering.
Answer in this shape, with short headings:
1. Verdict: one line (safe to run / needs changes / will fail).
2. Issues: a numbered list. For each: the exact expression, what differs, and the fix.
3. Corrected Spark SQL: only the statements you changed, complete, in a sql code block. Omit this section if nothing changes.
Be concrete and brief. Do not repeat findings that are already handled unless the handling is wrong.`;

export async function review({ apiKey, items, lang, onText }) {
  const client = new Anthropic({ apiKey, dangerouslyAllowBrowser: true });
  const parts = items.map((it, i) => {
    const f = it.findings.map((x) => `- [${x.level}] ${x.en}`).join("\n") || "- none";
    return `### Statement ${i + 1}: ${it.name}\n\nOriginal Athena SQL:\n\`\`\`sql\n${it.source}\n\`\`\`\n\nConverted Spark SQL:\n\`\`\`sql\n${it.spark_sql}\n\`\`\`\n\nConverter findings:\n${f}`;
  });
  const user = parts.join("\n\n") + `\n\n${lang === "pt" ? "Answer in Brazilian Portuguese." : "Answer in English."}`;
  const stream = client.beta.messages.stream({
    model: "claude-opus-5-5",
    max_tokens: 16000,
    betas: ["server-side-fallback-2026-07-01"],
    fallbacks: "default",
    output_config: { effort: "medium" },
    system: SYSTEM,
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
