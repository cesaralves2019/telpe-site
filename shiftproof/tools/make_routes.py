"""Builds the route pages (shiftproof/routes/) from the engine itself.

For every source and target engine, the probe queries in route_probes.py are converted with the
Shiftproof engine; every finding it reports (fixed, check, manual) goes on the page with the query
before and after. Nothing on a route page is written by hand.

    python3 shiftproof/tools/make_routes.py
"""
import html, json, os, sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path[:0] = [os.path.join(ROOT, "engine"), HERE]
import shiftproof as sp  # noqa: E402
import route_probes as rp  # noqa: E402

BUILD = "20261221a"
SITE = "https://telpe.ai/shiftproof/"
MIN_FINDINGS = 3
LIVE = {"postgres", "mysql", "trino", "spark", "duckdb", "sqlite"}
NAMES = dict(sp.DIALECTS)
LEVEL = {"fixed": ("fixed", "corrigido", "fix"), "warning": ("check", "conferir", "chk"), "error": ("manual", "manual", "err")}
ORDER = {"error": 0, "warning": 1, "fixed": 2}
e = html.escape

W = {
    "en": dict(
        title="{a} to {b} migration: what changes in your SQL",
        desc="{n} differences the Shiftproof engine fixes or flags when SQL moves from {a} to {b}, each with the query before and after.",
        kicker="Migration route", lead="When SQL moves from {a} to {b}, these are the {n} things the Shiftproof 1.0 engine fixes or flags. "
        "Each one comes from converting a common query on this route; the SQL below is the engine's real output.",
        open="Open this route in the converter", quiz="Take the 10-question quiz",
        before="{a}", after="{b}, by Shiftproof",
        proveT="Then check that the numbers did not move",
        proveS="Shiftproof writes one fingerprint query per object for both engines: row count, non-NULL and distinct counts per column, "
        "plus the sum, minimum and maximum of numeric columns. Run them yourself, or let the command line run both sides from your machine:",
        liveYes="Every change to the engine is tested in CI against live PostgreSQL, MySQL, Trino, Spark, DuckDB and SQLite.",
        liveNo="{x} has not yet been run live in our tests, so the parity check is the step that tells you the conversion is right.",
        privacy="The converter runs in your browser and the command line runs on your machine: your SQL and data never reach us.",
        more="Other routes from {a}", all="All migration routes", allT="SQL migration routes",
        allS="Every pair of engines Shiftproof converts, with the differences its engine finds on that route. Pick where your SQL comes from and where it goes.",
        from_="From {a}", lang="PT", foot="Shiftproof is made by Telpe AI. Not affiliated with any of the database vendors named here.",
        home="Shiftproof", nav="Open the converter", count="{n} differences"),
    "pt": dict(
        title="Migração de {a} para {b}: o que muda no seu SQL",
        desc="{n} diferenças que o motor do Shiftproof corrige ou aponta quando o SQL vai do {a} para o {b}, cada uma com a query antes e depois.",
        kicker="Rota de migração", lead="Quando o SQL vai do {a} para o {b}, estas são as {n} coisas que o motor do Shiftproof 1.0 corrige ou aponta. "
        "Cada uma vem da conversão de uma query comum nesta rota; o SQL abaixo é a saída real do motor.",
        open="Abrir esta rota no conversor", quiz="Fazer o quiz de 10 perguntas",
        before="{a}", after="{b}, pelo Shiftproof",
        proveT="Depois, confira que os números não mudaram",
        proveS="O Shiftproof escreve uma query de impressão digital por objeto para os dois bancos: linhas, não nulos e distintos por coluna, "
        "mais soma, mínimo e máximo das colunas numéricas. Rode você mesmo, ou deixe a linha de comando rodar os dois lados da sua máquina:",
        liveYes="Toda mudança no motor é testada no CI contra PostgreSQL, MySQL, Trino, Spark, DuckDB e SQLite de verdade.",
        liveNo="O {x} ainda não rodou ao vivo nos nossos testes, então a checagem de paridade é o passo que diz se a conversão está certa.",
        privacy="O conversor roda no seu navegador e a linha de comando roda na sua máquina: seu SQL e seus dados nunca chegam até nós.",
        more="Outras rotas a partir do {a}", all="Todas as rotas de migração", allT="Rotas de migração de SQL",
        allS="Cada par de bancos que o Shiftproof converte, com as diferenças que o motor encontra naquela rota. Escolha de onde o SQL vem e para onde vai.",
        from_="Do {a}", lang="EN", foot="O Shiftproof é feito pela Telpe AI. Sem vínculo com nenhum fornecedor de banco citado aqui.",
        home="Shiftproof", nav="Abrir o conversor", count="{n} diferenças"),
}


def findings(a, b):
    found = {}
    for q in rp.probes(a):
        r = json.loads(sp.convert(q + ";", json.dumps({"source": a, "target": b, "output": "sql"})))
        for it in r["items"]:
            if it.get("error"):
                continue
            for f in it["findings"]:
                if f["level"] in LEVEL and f["code"] not in found:
                    found[f["code"]] = dict(f, before=q, after=it.get("target_sql") or "")
    return sorted(found.values(), key=lambda f: (ORDER[f["level"]], f["code"]))


def page(lang, a, b, fs, routes):
    w, A, B = W[lang], NAMES[a], NAMES[b]
    slug = f"{a}-to-{b}.html"
    pre = "../" if lang == "en" else "../../"
    other = f"pt/{slug}" if lang == "en" else f"../{slug}"
    canon = SITE + ("routes/" if lang == "en" else "routes/pt/") + slug
    items = []
    for f in fs:
        tag_en, tag_pt, cls = LEVEL[f["level"]]
        items.append(
            f'<li class="rf"><p class="rf-msg"><span class="tag {cls}">{tag_en if lang == "en" else tag_pt}</span> {e(f[lang])}</p>'
            f'<div class="rf-code"><div><small>{e(w["before"].format(a=A))}</small><pre>{e(f["before"])}</pre></div>'
            f'<div><small>{e(w["after"].format(b=B))}</small><pre>{e(f["after"])}</pre></div></div></li>')
    untested = [x for x in (a, b) if x not in LIVE]
    live = w["liveYes"] + (" " + w["liveNo"].format(x=" / ".join(NAMES[x] for x in untested)) if untested else "")
    more = "".join(f'<a href="{t}">{e(NAMES[t2])}</a>' for t, t2 in
                   ((f"{a}-to-{x}.html", x) for x in NAMES if (a, x) in routes and x != b))
    title = w["title"].format(a=A, b=B)
    return f"""<!DOCTYPE html>
<html lang="{'en' if lang == 'en' else 'pt-BR'}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(title)} · Shiftproof</title>
<meta name="description" content="{e(w['desc'].format(n=len(fs), a=A, b=B))}">
<link rel="canonical" href="{canon}">
<link rel="alternate" hreflang="en" href="{SITE}routes/{slug}">
<link rel="alternate" hreflang="pt-BR" href="{SITE}routes/pt/{slug}">
<meta name="theme-color" content="#ffffff">
<link rel="stylesheet" href="{pre}assets/sp.css?b={BUILD}">
<link rel="stylesheet" href="{pre}routes/routes.css?b={BUILD}">
</head>
<body>
<header class="top"><div class="wrap">
<a class="brand" href="{pre}"><span class="mark" aria-hidden="true"><b></b><b></b><b></b><b></b><b></b><b></b><b></b><b></b><b></b></span>Shiftproof <small>by Telpe AI</small></a>
<nav><a class="hide-sm" href="{'./' if lang == 'en' else './'}">{e(w['all'])}</a><a class="hide-sm" href="{other}" hreflang="{'pt-BR' if lang == 'en' else 'en'}">{w['lang']}</a>
<a class="btn primary small" href="{pre}app.html?from={a}&amp;to={b}{'&amp;lang=pt' if lang == 'pt' else ''}">{e(w['nav'])}</a></nav>
</div></header>
<main class="wrap rp">
<p class="kicker">{e(w['kicker'])}</p>
<h1>{e(A)} <span class="arrow">→</span> {e(B)}</h1>
<p class="lead">{e(w['lead'].format(a=A, b=B, n=len(fs)))}</p>
<p class="ctas"><a class="btn primary" href="{pre}app.html?from={a}&amp;to={b}{'&amp;lang=pt' if lang == 'pt' else ''}">{e(w['open'])}</a> <a class="btn ghost" href="{pre}quiz.html{'?lang=pt' if lang == 'pt' else ''}">{e(w['quiz'])}</a></p>
<ol class="rfs">
{chr(10).join(items)}
</ol>
<section class="prove">
<h2>{e(w['proveT'])}</h2>
<p>{e(w['proveS'])}</p>
<pre>python cli.py verify --from {a} --to {b} views/ \\
  --source-url "..." --target-url "..."</pre>
<p>{e(live)}</p>
<p>{e(w['privacy'])}</p>
</section>
{f'<nav class="more"><h2>{e(w["more"].format(a=A))}</h2><div>{more}</div></nav>' if more else ''}
</main>
<footer class="foot"><div class="wrap">{e(w['foot'])}</div></footer>
</body>
</html>
"""


def index(lang, routes):
    w = W[lang]
    pre = "../" if lang == "en" else "../../"
    other = "pt/" if lang == "en" else "../"
    groups = []
    for a in NAMES:
        links = "".join(f'<a href="{a}-to-{b}.html">{e(NAMES[b])} <small>{e(w["count"].format(n=routes[(a, b)]))}</small></a>'
                        for b in NAMES if (a, b) in routes)
        if links:
            groups.append(f'<section class="grp"><h2>{e(w["from_"].format(a=NAMES[a]))}</h2><div>{links}</div></section>')
    return f"""<!DOCTYPE html>
<html lang="{'en' if lang == 'en' else 'pt-BR'}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(w['allT'])} · Shiftproof</title>
<meta name="description" content="{e(w['allS'])}">
<link rel="canonical" href="{SITE}routes/{'' if lang == 'en' else 'pt/'}">
<link rel="alternate" hreflang="en" href="{SITE}routes/">
<link rel="alternate" hreflang="pt-BR" href="{SITE}routes/pt/">
<link rel="stylesheet" href="{pre}assets/sp.css?b={BUILD}">
<link rel="stylesheet" href="{pre}routes/routes.css?b={BUILD}">
</head>
<body>
<header class="top"><div class="wrap">
<a class="brand" href="{pre}"><span class="mark" aria-hidden="true"><b></b><b></b><b></b><b></b><b></b><b></b><b></b><b></b><b></b></span>Shiftproof <small>by Telpe AI</small></a>
<nav><a class="hide-sm" href="{other}">{w['lang']}</a><a class="btn primary small" href="{pre}app.html{'?lang=pt' if lang == 'pt' else ''}">{e(w['nav'])}</a></nav>
</div></header>
<main class="wrap rp">
<h1>{e(w['allT'])}</h1>
<p class="lead">{e(w['allS'])}</p>
{chr(10).join(groups)}
</main>
<footer class="foot"><div class="wrap">{e(w['foot'])}</div></footer>
</body>
</html>
"""


def main():
    out = os.path.join(ROOT, "routes")
    os.makedirs(os.path.join(out, "pt"), exist_ok=True)
    data = {}
    for a in NAMES:
        for b in NAMES:
            if a != b:
                fs = findings(a, b)
                if len(fs) >= MIN_FINDINGS:
                    data[(a, b)] = fs
    counts = {k: len(v) for k, v in data.items()}
    urls = [SITE + "quiz.html", SITE + "routes/", SITE + "routes/pt/"]
    for (a, b), fs in data.items():
        for lang, sub in (("en", ""), ("pt", "pt")):
            with open(os.path.join(out, sub, f"{a}-to-{b}.html"), "w", encoding="utf-8") as fh:
                fh.write(page(lang, a, b, fs, counts))
        urls += [f"{SITE}routes/{a}-to-{b}.html", f"{SITE}routes/pt/{a}-to-{b}.html"]
    for lang, sub in (("en", ""), ("pt", "pt")):
        with open(os.path.join(out, sub, "index.html"), "w", encoding="utf-8") as fh:
            fh.write(index(lang, counts))
    with open(os.path.join(ROOT, "sitemap.xml"), "w", encoding="utf-8") as fh:
        fh.write('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n')
        fh.write("".join(f"  <url><loc>{u}</loc></url>\n" for u in urls))
        fh.write("</urlset>\n")
    print(f"{len(data)} routes, {2 * len(data)} pages")


if __name__ == "__main__":
    main()
