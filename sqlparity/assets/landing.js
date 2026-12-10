// Página inicial: o painel de partidas (letras que giram até parar) e a "viagem" de uma consulta,
// em que o SQL de origem vira o de destino caractere por caractere. As conversões são saídas reais
// do motor; só as notas foram encurtadas. Sem movimento quando o aparelho pede menos movimento.
(function () {
  const still = matchMedia("(prefers-reduced-motion: reduce)").matches;
  const $ = (id) => document.getElementById(id);
  const esc = (s) => s.replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));
  const CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789";
  const rnd = (s) => s[Math.floor(Math.random() * s.length)];

  // ------------------------------------------------------------ painel de partidas
  const CELLS = 30; // 10 origem, espaço, 10 destino, espaço, 8 situação
  const ST = { landed: ["LANDED", "CHEGOU", "green"], check: ["CHECK", "CONFIRA", "amber"], boarding: ["BOARDING", "EMBARQUE", ""] };
  const SETS = [
    [["athena", "spark", "ATHENA", "SPARK", "check"], ["snowflake", "databricks", "SNOWFLAKE", "DATABRICKS", "landed"], ["teradata", "bigquery", "TERADATA", "BIGQUERY", "check"],
     ["oracle", "postgres", "ORACLE", "POSTGRES", "landed"], ["cobol", "oracle", "COBOL+DB2", "ORACLE", "boarding"], ["redshift", "snowflake", "REDSHIFT", "SNOWFLAKE", "landed"]],
    [["tsql", "databricks", "SQL SERVER", "DATABRICKS", "landed"], ["bigquery", "snowflake", "BIGQUERY", "SNOWFLAKE", "check"], ["pyspark", "athena", "GLUE JOB", "ATHENA", "landed"],
     ["db2", "postgres", "DB2", "POSTGRES", "check"], ["mysql", "postgres", "MYSQL", "POSTGRES", "landed"], ["teradata", "snowflake", "TERADATA", "SNOWFLAKE", "boarding"]]
  ];
  let set = 0, rowsEl = null, cells = [], spinning = new Set(), ticking = null;

  function pad(s, n) { return (s + " ".repeat(n)).slice(0, n); }
  function rowText(r) { const st = ST[r[4]]; return pad(r[2], 10) + pad(r[3], 10) + pad(SP.lang === "pt" ? st[1] : st[0], 8); }

  function buildBoard() {
    rowsEl = $("rows");
    const cell = (j) => j === 10 || j === 21 ? '<span class="flap gap"></span>' : '<span class="flap blank"> </span>';
    rowsEl.innerHTML = SETS[0].map(() => `<a class="board-row">${Array.from({ length: CELLS }, (_, j) => cell(j)).join("")}</a>`).join("");
    cells = [...rowsEl.querySelectorAll(".board-row")].map((a) => [...a.querySelectorAll(".flap:not(.gap)")]);
  }
  function showSet(k, animate) {
    set = k;
    SETS[k].forEach((r, i) => {
      const a = rowsEl.children[i], txt = rowText(r), colour = ST[r[4]][2];
      a.href = `app.html?from=${r[0]}&to=${r[1]}`;
      a.setAttribute("aria-label", `${r[2]} → ${r[3]}`);
      cells[i].forEach((c, j) => {
        const ch = txt[j];
        c.classList.toggle("amber", j >= 20 && colour === "amber");
        c.classList.toggle("green", j >= 20 && colour === "green");
        if (!animate) { spinning.delete(c); c.textContent = ch; c.classList.toggle("blank", ch === " "); return; }
        // Cada letra gira algumas vezes, da esquerda para a direita, até parar no destino.
        c.dataset.to = ch;
        c.dataset.n = String(3 + Math.floor(j * 0.35) + i + Math.floor(Math.random() * 5));
        spinning.add(c);
      });
    });
    if (animate && !ticking) ticking = setInterval(tick, 55);
  }
  function tick() {
    for (const c of spinning) {
      let n = +c.dataset.n - 1;
      c.dataset.n = String(n);
      c.classList.remove("spin"); void c.offsetWidth; c.classList.add("spin");
      if (n <= 0) { c.textContent = c.dataset.to; c.classList.toggle("blank", c.dataset.to === " "); spinning.delete(c); }
      else { c.textContent = rnd(CHARS); c.classList.remove("blank"); }
    }
    if (!spinning.size) { clearInterval(ticking); ticking = null; }
  }
  function clock() { const d = new Date(); $("clock").textContent = d.toTimeString().slice(0, 5); }

  // ------------------------------------------------------------ a viagem de uma consulta
  const FULL = { athena: "Amazon Athena", spark: "Spark SQL", snowflake: "Snowflake", databricks: "Databricks", teradata: "Teradata", bigquery: "BigQuery" };
  const R = [
    { from: "athena", to: "spark",
      src: "SELECT order_date,\n  sum(qty) / count(*) AS avg_qty,\n  array_agg(sku ORDER BY ts) AS skus,\n  url_extract_host(ref) AS host,\n  tags[1] AS first_tag\nFROM sales.orders\nGROUP BY order_date",
      dst: "SELECT\n  order_date,\n  SUM(qty) / COUNT(*) AS avg_qty,\n  TRANSFORM(ARRAY_SORT(COLLECT_LIST(\n    STRUCT(ts AS k, sku AS v))), s -> s.v) AS skus,\n  PARSE_URL(ref, 'HOST') AS host,\n  tags[0] AS first_tag\nFROM sales.orders\nGROUP BY\n  order_date",
      hl: [3, 4, 5, 6],
      n: [["warning", "Integer division: Athena gives 7/2 = 3, Spark gives 3.5. Decide which one you want.", "Divisão inteira: o Athena dá 7/2 = 3, o Spark dá 3,5. Decida qual você quer."],
          ["fixed", "Ordered array_agg rewritten so Spark keeps the order.", "array_agg ordenado reescrito para o Spark manter a ordem."],
          ["fixed", "Arrays start at 1 in Athena and at 0 in Spark: index shifted.", "Arrays começam em 1 no Athena e em 0 no Spark: índice ajustado."],
          ["fixed", "url_extract_host has no Spark twin: now PARSE_URL.", "url_extract_host não existe no Spark: agora é PARSE_URL."]] },
    { from: "snowflake", to: "databricks",
      src: "SELECT customer_id,\n  IFF(status = 'paid', amount, 0) AS paid,\n  amount::NUMBER(10,2) AS amount,\n  DATEADD(day, 30, created_at) AS renews\nFROM raw.orders\nQUALIFY ROW_NUMBER() OVER (\n  PARTITION BY customer_id\n  ORDER BY created_at DESC) = 1",
      dst: "SELECT\n  customer_id,\n  IF(status = 'paid', amount, 0) AS paid,\n  CAST(amount AS DECIMAL(10, 2)) AS amount,\n  DATEADD(DAY, 30, created_at) AS renews\nFROM raw.orders\nQUALIFY\n  ROW_NUMBER() OVER (PARTITION BY customer_id\n  ORDER BY created_at DESC NULLS FIRST) = 1",
      hl: [2, 3, 8],
      n: [["info", "A bad CAST fails in Snowflake but turns into NULL in Databricks. Compare NULL counts after the first run.", "Um CAST inválido falha no Snowflake, mas vira NULL no Databricks. Compare as contagens de NULL depois da primeira execução."],
          ["fixed", "NULLs sort differently: NULLS FIRST added to keep Snowflake's order.", "NULL ordena diferente: NULLS FIRST acrescentado para manter a ordem do Snowflake."],
          ["fixed", "IFF and :: casts rewritten for Databricks.", "IFF e o cast com :: reescritos para o Databricks."]] },
    { from: "teradata", to: "bigquery",
      src: "SEL acct_id,\n  ZEROIFNULL(fee) AS fee,\n  tx_date\nFROM risk.transactions\nWHERE tx_date > CURRENT_DATE - 30",
      dst: "SELECT\n  acct_id,\n  COALESCE(fee, 0) AS fee,\n  tx_date\nFROM risk.transactions\nWHERE\n  tx_date > CURRENT_DATE - 30",
      hl: [0, 2, 7],
      n: [["fixed", "SEL and ZEROIFNULL are Teradata only: now SELECT and COALESCE.", "SEL e ZEROIFNULL só existem no Teradata: agora SELECT e COALESCE."],
          ["warning", "Date minus a number: Teradata subtracts days. Check that BigQuery does the same.", "Data menos um número: o Teradata subtrai dias. Confira se o BigQuery faz o mesmo."]] }
  ];
  let cur = 0, run = 0, seen = false;

  function finalDst(r) { return r.dst.split("\n").map((l, j) => r.hl.includes(j) ? `<span class="hl">${esc(l)}</span>` : esc(l)).join("\n"); }
  function notes(r, animate) {
    const pt = SP.lang === "pt";
    $("notes").innerHTML = r.n.map((x) => `<li${animate ? "" : ' class="in"'}><span class="lv ${x[0]}">${esc(SP.t("lv." + x[0]))}</span><span>${esc(pt ? x[2] : x[1])}</span></li>`).join("");
    if (animate) [...$("notes").children].forEach((li, i) => setTimeout(() => li.classList.add("in"), 150 + i * 260));
  }
  function show(i, animate) {
    cur = i;
    const r = R[i], me = ++run;
    $("src-name").textContent = FULL[r.from];
    $("dst-name").textContent = FULL[r.to];
    $("src").textContent = r.src;
    $("open-route").href = `app.html?from=${r.from}&to=${r.to}`;
    document.querySelectorAll(".route-pick").forEach((p) => p.setAttribute("aria-pressed", String(+p.dataset.i === i)));
    if (!animate || still) { $("dst").innerHTML = finalDst(r); notes(r, false); return; }
    $("notes").innerHTML = "";
    // Cada caractere do destino tem a sua hora de parar; até lá mostra uma letra qualquer.
    const T = r.dst, stop = [...T].map((_, k) => (k / T.length) * 1100 + Math.random() * 350), t0 = performance.now();
    (function frame(now) {
      if (me !== run) return;
      const el = now - t0;
      if (el >= 1500) { $("dst").innerHTML = finalDst(r); notes(r, true); return; }
      let out = "";
      for (let k = 0; k < T.length; k++) {
        const ch = T[k];
        out += ch === "\n" || ch === " " || el >= stop[k] ? esc(ch) : `<span class="sc">${rnd(CHARS)}</span>`;
      }
      $("dst").innerHTML = out;
      requestAnimationFrame(frame);
    })(t0);
  }

  document.addEventListener("DOMContentLoaded", () => {
    // entrada: título, texto e painel aparecem em sequência
    document.querySelectorAll(".reveal").forEach((el, i) => setTimeout(() => el.classList.add("in"), still ? 0 : 120 + i * 140));
    buildBoard();
    clock(); setInterval(clock, 30000);
    if (still) showSet(0, false);
    else { setTimeout(() => showSet(0, true), 500); setInterval(() => { if (!document.hidden) showSet((set + 1) % SETS.length, true); }, 9000); }

    $("picks").insertAdjacentHTML("afterbegin", R.map((r, i) => `<button class="route-pick" data-i="${i}" aria-pressed="false">${FULL[r.from]} → ${FULL[r.to]}</button>`).join(""));
    $("picks").addEventListener("click", (e) => { const b = e.target.closest(".route-pick"); if (b) show(+b.dataset.i, true); });
    show(0, false);
    $("dst").textContent = ""; $("notes").innerHTML = "";
    // A viagem só começa quando a seção aparece na tela.
    const io = new IntersectionObserver((es) => { if (es.some((x) => x.isIntersecting) && !seen) { seen = true; show(cur, true); io.disconnect(); } }, { threshold: 0.3 });
    if (still) show(0, false); else io.observe($("trip"));

    SP.onLang(() => { showSet(set, false); if (seen || still) show(cur, false); });
  });
})();
