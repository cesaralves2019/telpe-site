// Página inicial: a escultura de partículas (um nome de banco vira "=" e depois o outro banco) e o
// antes e depois de consultas reais. As conversões são saídas do motor; só as notas foram encurtadas.
// Com "reduzir movimento" ligado, tudo aparece parado.
(function () {
  const still = matchMedia("(prefers-reduced-motion: reduce)").matches;
  const $ = (id) => document.getElementById(id);
  const esc = (s) => s.replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));
  const pt = () => SP.lang === "pt";

  // ------------------------------------------------------------ rotas da escultura
  // f = corrigidos, c = para conferir, n = notas
  const ROUTES = [
    { a: "Athena", b: "Spark", from: "athena", to: "spark", f: 4, c: 1, n: 0 },
    { a: "Snowflake", b: "Databricks", from: "snowflake", to: "databricks", f: 2, c: 0, n: 1 },
    { a: "Teradata", b: "BigQuery", from: "teradata", to: "bigquery", f: 1, c: 1, n: 0 },
    { a: "Oracle", b: "Postgres", from: "oracle", to: "postgres", f: 3, c: 0, n: 0 },
    { a: "COBOL", b: "Oracle", from: "cobol", to: "oracle", f: 5, c: 1, n: 0 }
  ];
  function resText(R) {
    const p = pt(), parts = [];
    if (R.f) parts.push(`${R.f} ${p ? (R.f > 1 ? "corrigidos" : "corrigido") : "fixed"}`);
    if (R.c) parts.push(`<span class="red">${R.c} ${p ? "para conferir" : "to check"}</span>`);
    if (R.n) parts.push(`${R.n} ${p ? (R.n > 1 ? "notas" : "nota") : (R.n > 1 ? "notes" : "note")}`);
    return parts.join(" · ");
  }

  const box = $("sculpt"), cv = $("cv"), ctx = cv.getContext("2d");
  let W = 0, H = 0, dpr = 1, P = [], r = 0, stage = 0, timer = 0, px = -1e4, py = -1e4, running = false;
  let seed = 3; const rnd = () => (seed = seed * 16807 % 2147483647) / 2147483647;

  // Lê os pixels de um texto desenhado fora da tela e devolve pontos onde há tinta
  function sample(txt) {
    const c = document.createElement("canvas"), g = c.getContext("2d"); c.width = W; c.height = H;
    let fs = Math.min(H * 0.66, 320); g.font = `700 ${fs}px Geist, sans-serif`;
    while (g.measureText(txt).width > W * 0.9 && fs > 20) { fs -= 4; g.font = `700 ${fs}px Geist, sans-serif`; }
    g.textAlign = "center"; g.textBaseline = "middle"; g.fillStyle = "#000"; g.fillText(txt, W / 2, H / 2);
    const d = g.getImageData(0, 0, W, H).data, step = Math.max(4, Math.round(Math.sqrt(W * H / 11000))), out = [];
    for (let y = 0; y < H; y += step) for (let x = 0; x < W; x += step) if (d[(y * W + x) * 4 + 3] > 128) out.push([x, y]);
    return out;
  }
  function aim(txt) {
    const pts = sample(txt);
    for (let i = pts.length - 1; i > 0; i--) { const j = Math.floor(rnd() * (i + 1)); [pts[i], pts[j]] = [pts[j], pts[i]]; }
    P.forEach((p, i) => {
      if (i < pts.length) { p.tx = pts[i][0]; p.ty = pts[i][1]; p.dust = false; }
      else { p.tx = rnd() * W; p.ty = rnd() * H; p.dust = true; } // o que sobra vira poeira em volta
    });
  }
  function size() {
    dpr = Math.min(2, devicePixelRatio || 1); W = box.clientWidth; H = box.clientHeight;
    cv.width = W * dpr; cv.height = H * dpr; ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    seed = 3;
    P = Array.from({ length: Math.round(Math.min(9000, W * H / 55)) }, () => ({ x: rnd() * W, y: rnd() * H, vx: 0, vy: 0, tx: 0, ty: 0, heat: 0, dust: true }));
    show(stage, true);
  }
  function words() { const R = ROUTES[r]; return [R.a, "=", R.b]; }
  function caption() {
    const R = ROUTES[r];
    $("route").innerHTML = `<b>${R.a}</b> → <b>${R.b}</b>`;
    $("res").innerHTML = resText(R);
    $("open1").href = `app.html?from=${R.from}&to=${R.to}`;
  }
  function show(s, jump) {
    stage = s; aim(words()[s]);
    if (jump || still) P.forEach((p) => { p.x = p.tx; p.y = p.ty; p.heat = 0; });
    if (s === 0) caption();
    if (still) draw();
  }
  function advance() {
    if (stage < 2) show(stage + 1); else { r = (r + 1) % ROUTES.length; show(0); }
    clearTimeout(timer); if (!still) timer = setTimeout(advance, stage === 1 ? 1100 : 2800);
  }
  function draw() {
    ctx.clearRect(0, 0, W, H);
    ctx.fillStyle = "rgba(18,18,18,0.07)";
    for (const p of P) if (p.dust) ctx.fillRect(p.x - 0.6, p.y - 0.6, 1.2, 1.2);
    for (const p of P) {
      if (p.dust) continue;
      ctx.fillStyle = p.heat > 0.15 ? "#ff3d1f" : "#121212";
      ctx.fillRect(p.x - 1.3, p.y - 1.3, 2.6, 2.6);
    }
  }
  function tick() {
    if (!running) return;
    for (const p of P) {
      // mola até o alvo, atrito, e o cursor (ou o dedo) empurra os pontos para longe
      let ax = (p.tx - p.x) * 0.045, ay = (p.ty - p.y) * 0.045;
      const dx = p.x - px, dy = p.y - py, d2 = dx * dx + dy * dy;
      if (d2 < 6400) { const f = (6400 - d2) / 6400 * 2.2, d = Math.sqrt(d2) || 1; ax += dx / d * f; ay += dy / d * f; }
      p.vx = (p.vx + ax) * 0.82; p.vy = (p.vy + ay) * 0.82; p.x += p.vx; p.y += p.vy;
      p.heat = Math.min(1, Math.abs(p.vx) + Math.abs(p.vy)) * 0.9 + p.heat * 0.1;
    }
    draw(); requestAnimationFrame(tick);
  }

  // ------------------------------------------------------------ antes e depois
  const FULL = { athena: "Amazon Athena", spark: "Spark SQL", snowflake: "Snowflake", databricks: "Databricks", teradata: "Teradata", bigquery: "BigQuery" };
  const EX = [
    { from: "athena", to: "spark",
      src: "SELECT order_date,\n  sum(qty) / count(*) AS avg_qty,\n  array_agg(sku ORDER BY ts) AS skus,\n  url_extract_host(ref) AS host,\n  tags[1] AS first_tag\nFROM sales.orders\nGROUP BY order_date",
      dst: "SELECT\n  order_date,\n  SUM(qty) / COUNT(*) AS avg_qty,\n  TRANSFORM(ARRAY_SORT(COLLECT_LIST(\n    STRUCT(ts AS k, sku AS v))), s -> s.v) AS skus,\n  PARSE_URL(ref, 'HOST') AS host,\n  tags[0] AS first_tag\nFROM sales.orders\nGROUP BY\n  order_date",
      hl: [2, 3, 4, 5, 6],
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
  let ex = 0;
  function showEx(i) {
    ex = i; const e = EX[i];
    $("src-name").textContent = FULL[e.from];
    $("dst-name").textContent = FULL[e.to];
    $("src").textContent = e.src;
    $("dst").innerHTML = e.dst.split("\n").map((l, j) => e.hl.includes(j) ? `<em>${esc(l)}</em>` : esc(l)).join("\n");
    $("notes").innerHTML = e.n.map((x) => `<li><span class="lv ${x[0]}">${esc(SP.t("lv." + x[0]))}</span><span>${esc(pt() ? x[2] : x[1])}</span></li>`).join("");
    document.querySelectorAll(".route-pick").forEach((b) => b.setAttribute("aria-pressed", String(+b.dataset.i === i)));
  }

  document.addEventListener("DOMContentLoaded", () => {
    $("picks").innerHTML = EX.map((e, i) => `<button class="route-pick" data-i="${i}" aria-pressed="false">${FULL[e.from]} → ${FULL[e.to]}</button>`).join("");
    $("picks").addEventListener("click", (e) => { const b = e.target.closest(".route-pick"); if (b) showEx(+b.dataset.i); });
    showEx(0);

    box.addEventListener("pointermove", (e) => { const b = box.getBoundingClientRect(); px = e.clientX - b.left; py = e.clientY - b.top; });
    box.addEventListener("pointerleave", () => { px = py = -1e4; });
    box.addEventListener("click", () => advance());
    $("nextb").addEventListener("click", () => { r = (r + 1) % ROUTES.length; show(0, still); clearTimeout(timer); if (!still) timer = setTimeout(advance, 2800); });
    const ro = new ResizeObserver(() => { if (Math.abs(box.clientWidth - W) > 2 || Math.abs(box.clientHeight - H) > 2) size(); });
    // Só anima com a escultura visível; fora da tela o laço para, para poupar bateria.
    const io = new IntersectionObserver((es) => { const v = es.some((x) => x.isIntersecting); if (v && !running && !still) { running = true; requestAnimationFrame(tick); } else if (!v) running = false; });
    document.fonts.ready.then(() => {
      ro.observe(box); size();
      if (!still) {
        // entrada: os pontos começam espalhados e se juntam no primeiro nome
        P.forEach((p) => { p.x = rnd() * W; p.y = rnd() * H; p.heat = 1; });
        io.observe(box); timer = setTimeout(advance, 3000);
      }
    });
    SP.onLang(() => { caption(); showEx(ex); });
  });
})();
