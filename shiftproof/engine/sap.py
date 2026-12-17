"""SAP sources for Shiftproof: ABAP programs and classes (ABAP SQL), CDS views (including analytical
queries, the S/4HANA and BW/4HANA way to define a query), AMDP methods (SQLScript), BW transformation
routines (start, end and field routines), and the ABAP Dictionary as context.

What converts and what does not, in short:
- ABAP SQL, CDS views and AMDP SQLScript are SQL: they become SQL for any target engine, with SAP's own
  rules written out (client handling, FOR ALL ENTRIES, ranges, IS INITIAL, SELECT SINGLE, UP TO n ROWS).
- Internal-table logic converts only for patterns with an exact SQL meaning (DELETE itab WHERE, a LOOP
  that looks values up with READ TABLE and sets fields, field routines). Anything else is listed as
  ABAP logic to rewrite: never dropped, never guessed.
- The ABAP Dictionary (tables, keys, types) is what makes the conversion exact. It comes from
  "define table" sources, a DD03L export, or abapGit files (.tabl.xml, .dtel.xml). Without it the
  converter says what it had to assume.

Everything is turned into PostgreSQL-flavoured standard SQL first, then the normal engine converts that
to the target, so every target rule and finding applies.
"""
from __future__ import annotations

import csv
import io
import re

import sqlglot
from sqlglot import exp

SAP_NAME = "SAP ABAP"

# ---------------------------------------------------------------- findings (code: level, en, pt)

T = {
    "abap_blocks": ("info", "Read {what}.", "Lido: {what_pt}."),
    "abap_none": ("error", "No ABAP SQL, CDS view or AMDP method found in this input.",
                  "Nenhum ABAP SQL, CDS view ou método AMDP encontrado nesta entrada."),
    "abap_host_vars": ("info", "ABAP variables kept as parameters: {vars}. Bind them when you run the SQL.",
                       "Variáveis ABAP mantidas como parâmetros: {vars}. Passe os valores ao rodar o SQL."),
    "abap_into": ("info", "INTO {into} removed: the rows are what this query returns. In the outputs it is a view named {name}.",
                  "INTO {into} removido: as linhas são o que esta consulta devolve. Nas saídas ela vira uma view chamada {name}."),
    "abap_client_added": ("fixed", "ABAP reads only the logon client: {conds} added, as SAP does implicitly.",
                          "O ABAP lê só o mandante do logon: {conds} adicionado, como o SAP faz por baixo."),
    "abap_client": ("warning", "ABAP filters client-dependent tables by the logon client without saying so ({tables}). Add the client condition (for example MANDT = '100'), or give the client and the table definitions in the SAP context so Shiftproof adds it.",
                    "O ABAP filtra as tabelas dependentes de mandante pelo mandante do logon sem escrever isso ({tables}). Acrescente a condição (por exemplo MANDT = '100'), ou informe o mandante e as definições das tabelas no contexto SAP para o Shiftproof acrescentar."),
    "abap_client_param": ("warning", "Client condition added with the parameter :client ({tables}): give the client in the SAP context to write the value.",
                          "Condição de mandante acrescentada com o parâmetro :client ({tables}): informe o mandante no contexto SAP para escrever o valor."),
    "abap_client_off": ("info", "{how}: this statement reads {what}, so no client condition was added.",
                        "{how}: este comando lê {what_pt}, então nenhuma condição de mandante foi acrescentada."),
    "abap_single": ("warning", "SELECT SINGLE without the full key ({missing}) returns any one matching row in SAP; LIMIT 1 here can return another one. Add an ORDER BY to make both sides return the same row.",
                    "SELECT SINGLE sem a chave completa ({missing}) devolve qualquer linha que bata no SAP; o LIMIT 1 aqui pode devolver outra. Ponha um ORDER BY para os dois lados devolverem a mesma linha."),
    "abap_single_ok": ("fixed", "SELECT SINGLE with the full key: written as LIMIT 1 (at most one row can match).",
                       "SELECT SINGLE com a chave completa: escrito como LIMIT 1 (no máximo uma linha bate)."),
    "abap_single_nokey": ("warning", "SELECT SINGLE: written as LIMIT 1. If the WHERE does not give the full key, SAP and {dst} can return different rows; the table key is not known (add the table definition in the SAP context to check it).",
                          "SELECT SINGLE: escrito como LIMIT 1. Se o WHERE não der a chave completa, o SAP e o {dst} podem devolver linhas diferentes; a chave da tabela não é conhecida (inclua a definição da tabela no contexto SAP para conferir)."),
    "abap_upto": ("warning", "UP TO {n} ROWS without ORDER BY: SAP returns any {n} rows, and so does LIMIT {n}, but not necessarily the same ones. Add an ORDER BY if the rows matter.",
                  "UP TO {n} ROWS sem ORDER BY: o SAP devolve quaisquer {n} linhas, e o LIMIT {n} também, mas não necessariamente as mesmas. Ponha um ORDER BY se as linhas importam."),
    "abap_fae": ("warning", "FOR ALL ENTRIES IN {itab}: written as EXISTS over a table {itab} (load the internal table into it) plus DISTINCT, because SAP removes duplicate rows. Difference to keep in mind: when {itab} is empty, SAP ignores the WHERE and reads the whole table; this SQL returns no rows. Check that the program tests {itab} IS NOT INITIAL first.",
                 "FOR ALL ENTRIES IN {itab}: escrito como EXISTS sobre uma tabela {itab} (carregue a tabela interna nela) mais DISTINCT, porque o SAP tira as linhas repetidas. Diferença a lembrar: com {itab} vazia o SAP ignora o WHERE e lê a tabela inteira; este SQL não devolve nada. Confira se o programa testa {itab} IS NOT INITIAL antes."),
    "abap_fae_guarded": ("fixed", "FOR ALL ENTRIES IN {itab}: written as EXISTS over a table {itab} (load the internal table into it) plus DISTINCT, because SAP removes duplicate rows. The program runs it only when {itab} is not empty, so an empty {itab} gives no rows on both sides.",
                         "FOR ALL ENTRIES IN {itab}: escrito como EXISTS sobre uma tabela {itab} (carregue a tabela interna nela) mais DISTINCT, porque o SAP tira as linhas repetidas. O programa só roda isso com {itab} preenchida, então {itab} vazia não dá linhas nos dois lados."),
    "abap_sort": ("info", "SORT {names}: sorts an internal table. A SQL table has no order, so there is nothing to convert; put an ORDER BY where the rows are read if the order matters.",
                  "SORT {names}: ordena uma tabela interna. Tabela SQL não tem ordem, então não há o que converter; ponha ORDER BY onde as linhas são lidas se a ordem importa."),
    "abap_range": ("fixed", "{col} IN {rng}: a selection range (SIGN, OPTION, LOW, HIGH) written out in full, with SAP's rules: an empty range selects everything, E rows exclude, CP/NP become LIKE. Load the range into a table {rng} with columns sign, option, low, high.",
                   "{col} IN {rng}: uma faixa de seleção (SIGN, OPTION, LOW, HIGH) escrita por inteiro, com as regras do SAP: faixa vazia seleciona tudo, linhas E excluem, CP/NP viram LIKE. Carregue a faixa numa tabela {rng} com as colunas sign, option, low, high."),
    "abap_initial": ("fixed", "{col} IS {neg}INITIAL: written as a comparison with the initial value of its type {typ} ({val}).",
                     "{col} IS {neg}INITIAL: escrito como comparação com o valor inicial do tipo {typ} ({val})."),
    "abap_initial_guess": ("warning", "{col} IS {neg}INITIAL: the type of {col} is not known, so it was written as = '' (a text field). For numbers the initial value is 0, for DATS '00000000', for NUMC zeros. Give the table definition in the SAP context to make it exact.",
                           "{col} IS {neg}INITIAL: o tipo de {col} não é conhecido, então foi escrito como = '' (campo texto). Para números o valor inicial é 0, para DATS '00000000', para NUMC zeros. Inclua a definição da tabela no contexto SAP para ficar exato."),
    "abap_null_initial": ("warning", "LEFT OUTER JOIN: when there is no match, SAP hands the program the initial value (blank, 0) in {cols}; {dst} returns NULL. If the code after it compares with blank or 0, wrap the columns in COALESCE.",
                          "LEFT OUTER JOIN: quando não há correspondência, o SAP entrega ao programa o valor inicial (branco, 0) em {cols}; o {dst} devolve NULL. Se o código depois compara com branco ou 0, envolva as colunas em COALESCE."),
    "abap_order_pk": ("fixed", "ORDER BY PRIMARY KEY written as ORDER BY {cols}.", "ORDER BY PRIMARY KEY escrito como ORDER BY {cols}."),
    "abap_order_pk_unknown": ("warning", "ORDER BY PRIMARY KEY removed: the key of {table} is not known. Add the table definition in the SAP context, or write the key columns.",
                              "ORDER BY PRIMARY KEY removido: a chave de {table} não é conhecida. Inclua a definição da tabela no contexto SAP, ou escreva as colunas da chave."),
    "abap_buffer": ("info", "{what}: SAP-only option, removed; it does not change the rows.", "{what}: opção só do SAP, removida; não muda as linhas."),
    "abap_function": ("fixed", "ABAP SQL function {name} written as {target}.", "Função do ABAP SQL {name} escrita como {target}."),
    "abap_length": ("fixed", "LENGTH ignores trailing blanks in ABAP SQL: written as LENGTH(RTRIM(...)).",
                    "O LENGTH ignora brancos no fim no ABAP SQL: escrito como LENGTH(RTRIM(...))."),
    "abap_division": ("warning", "DIVISION({a}, {b}, {d}): written as ROUND(decimal division, {d}). SAP rounds half away from zero; check that {dst} rounds the same way at decimal place {d}.",
                      "DIVISION({a}, {b}, {d}): escrito como ROUND(divisão decimal, {d}). O SAP arredonda metade para longe do zero; confira se o {dst} arredonda igual na casa decimal {d}."),
    "abap_currency": ("error", "{name}: currency and unit conversion read SAP's tables (TCURR, TCURX, T006) and rules; there is no SQL equivalent. Copy those tables and rewrite the conversion, or convert the amounts before loading.",
                      "{name}: a conversão de moeda e unidade lê as tabelas e regras do SAP (TCURR, TCURX, T006); não há equivalente em SQL. Copie essas tabelas e reescreva a conversão, ou converta os valores antes de carregar."),
    "abap_path": ("error", "Path expression {path}: it follows a CDS association that is not in this input. Add the CDS view that defines it.",
                  "Expressão de caminho {path}: ela segue uma associação CDS que não está nesta entrada. Inclua a CDS view que a define."),
    "abap_bw_names": ("info", "SAP BW tables: {tables}. Names starting with /BIC/ or /BI0/ are kept quoted as they are.",
                      "Tabelas do SAP BW: {tables}. Nomes que começam com /BIC/ ou /BI0/ ficam entre aspas como estão."),
    "abap_logic": ("error", "ABAP logic that is not SQL ({kinds}; {lines} line(s) in {where}): kept out of the SQL. Rewrite it for {dst}, or use the AI conversion below.",
                   "Lógica ABAP que não é SQL ({kinds}; {lines} linha(s) em {where}): fica fora do SQL. Reescreva para o {dst}, ou use a conversão com IA abaixo."),
    "abap_auth": ("warning", "AUTHORITY-CHECK ({objs}): SAP's authorisation checks do not move with the SQL. Rebuild them as access rules (row-level security, grants) on {dst}.",
                  "AUTHORITY-CHECK ({objs}): as verificações de autorização do SAP não vão junto com o SQL. Refaça como regras de acesso (segurança por linha, permissões) no {dst}."),
    "abap_select_loop": ("warning", "SELECT ... ENDSELECT is a loop: the query is converted, the {n} statement(s) inside the loop are ABAP logic and are not.",
                         "SELECT ... ENDSELECT é um laço: a consulta é convertida, os {n} comando(s) dentro do laço são lógica ABAP e não."),
    "abap_dml_key": ("error", "{stmt} with a work area or internal table updates rows by the table key, and the key of {table} is not known. Give the table definition in the SAP context.",
                     "{stmt} com área de trabalho ou tabela interna atualiza linhas pela chave da tabela, e a chave de {table} não é conhecida. Inclua a definição da tabela no contexto SAP."),
    "abap_dml": ("fixed", "{stmt} FROM {src}: written as {sql} by the key of {table}; load {src} into a table with that name.",
                 "{stmt} FROM {src}: escrito como {sql} pela chave de {table}; carregue {src} numa tabela com esse nome."),
    "abap_cast_type": ("fixed", "ABAP type {abap} written as {sql}.", "Tipo ABAP {abap} escrito como {sql}."),
    "abap_cast_unknown": ("warning", "CAST to {typ}: a data element whose type is not known; written as VARCHAR. Give its definition (.dtel.xml or DD03L) in the SAP context.",
                          "CAST para {typ}: um elemento de dados de tipo desconhecido; escrito como VARCHAR. Inclua a definição (.dtel.xml ou DD03L) no contexto SAP."),
    "abap_system_field": ("fixed", "{name} written as {sql}: SAP dates and times are text (YYYYMMDD, HHMMSS), and so is the result.",
                          "{name} escrito como {sql}: datas e horas do SAP são texto (AAAAMMDD, HHMMSS), e o resultado também."),
    "abap_session": ("warning", "{name}: a value of the SAP session, kept as the parameter {param}. Bind it when you run the SQL.",
                     "{name}: um valor da sessão SAP, mantido como o parâmetro {param}. Passe o valor ao rodar o SQL."),
    "abap_dats": ("info", "SAP dates (DATS) are text YYYYMMDD in the database; the converted SQL keeps them as text, so comparisons and sorting stay the same. Date functions convert them on the fly.",
                  "Datas SAP (DATS) são texto AAAAMMDD no banco; o SQL convertido mantém como texto, então comparações e ordenação ficam iguais. As funções de data convertem na hora."),
    # CDS
    "cds_view": ("info", "CDS {kind} {name}{sqlview}: converted as a view. Annotations are SAP metadata and were removed{ann}.",
                 "CDS {kind} {name}{sqlview}: convertida como view. As anotações são metadados SAP e foram retiradas{ann_pt}."),
    "cds_assoc": ("fixed", "Association {assoc} used in {where}: written as a LEFT OUTER JOIN {target}, which is what SAP generates.",
                  "Associação {assoc} usada em {where}: escrita como LEFT OUTER JOIN {target}, que é o que o SAP gera."),
    "cds_assoc_many": ("warning", "Association {assoc} is to-many ({card}) and is used in the field list: SAP's join repeats rows the same way, but check that this is what the view should return.",
                       "A associação {assoc} é para-muitos ({card}) e é usada na lista de campos: o join do SAP repete linhas do mesmo jeito, mas confira se é isso que a view deve devolver."),
    "cds_exposed": ("info", "Associations published for consumers ({names}) are not columns; they were left out. A consumer that follows them gets the join written out.",
                    "Associações publicadas para os consumidores ({names}) não são colunas; ficaram de fora. Quem as seguir recebe o join escrito."),
    "cds_params": ("warning", "Parameters {params}: a view on {dst} has no parameters. They are kept as :name placeholders; filter in the query that reads the view, or turn it into a table function.",
                   "Parâmetros {params}: uma view no {dst} não tem parâmetros. Ficaram como marcadores :nome; filtre na consulta que lê a view, ou transforme em função de tabela."),
    "cds_table_function": ("error", "CDS table function {name}: its logic is in the AMDP method {impl}. Include that class: the method body is what gets converted.",
                           "Função de tabela CDS {name}: a lógica está no método AMDP {impl}. Inclua essa classe: é o corpo do método que é convertido."),
    "cds_extend": ("warning", "CDS view extension {name}: its fields belong to {base}. Add them to the converted {base} by hand.",
                   "Extensão de CDS view {name}: os campos pertencem a {base}. Acrescente-os à {base} convertida à mão."),
    "cds_query": ("fixed", "Analytical query {name}: written as GROUP BY {dims} with the measures aggregated ({aggs}). Calculated measures are computed on the aggregated values, as the analytic engine does.",
                  "Consulta analítica {name}: escrita como GROUP BY {dims} com as medidas agregadas ({aggs}). As medidas calculadas são feitas sobre os valores agregados, como o motor analítico faz."),
    "cds_query_free": ("info", "Free characteristics {names} are not in the initial drill-down, so they are not grouped. Add them to the GROUP BY to drill down.",
                       "Características livres {names} não estão no detalhamento inicial, então não são agrupadas. Acrescente ao GROUP BY para detalhar."),
    "cds_query_manual": ("error", "{what} in the analytical query: the analytic engine does this after the SQL (exception aggregation, hierarchies, totals, conversions). Rewrite it on {dst}.",
                         "{what} na consulta analítica: o motor analítico faz isso depois do SQL (agregação de exceção, hierarquias, totais, conversões). Reescreva no {dst}."),
    "cds_query_measure": ("warning", "{names}: not marked as a measure in this input, so they were grouped as characteristics. Include the cube view, or mark them with @Aggregation.default, if they are key figures.",
                          "{names}: não estão marcados como medida nesta entrada, então foram agrupados como características. Inclua a cube view, ou marque com @Aggregation.default, se forem índices."),
    # DDIC
    "ddic_table": ("info", "Table {name} from the ABAP Dictionary: {n} fields, key {key}{client}.",
                   "Tabela {name} do dicionário ABAP: {n} campos, chave {key}{client_pt}."),
    "ddic_curr": ("warning", "{cols}: SAP amounts (CURR) are stored with 2 decimals whatever the currency; for currencies with other decimals (JPY, KRW, BHD...) the stored number is shifted. Convert with TCURX when you copy the data, or every amount in those currencies is off by a factor of 10 to 1000.",
                  "{cols}: valores SAP (CURR) ficam gravados com 2 casas decimais, seja qual for a moeda; para moedas com outras casas (JPY, KRW, BHD...) o número gravado está deslocado. Converta com a TCURX ao copiar os dados, ou todo valor nessas moedas fica errado por um fator de 10 a 1000."),
    "ddic_numc": ("info", "{cols}: NUMC is text made of digits with leading zeros; kept as text so '0001' stays '0001'.",
                  "{cols}: NUMC é texto de dígitos com zeros à esquerda; mantido como texto para '0001' continuar '0001'."),
    "ddic_dats": ("info", "{cols}: DATS/TIMS are text (YYYYMMDD, HHMMSS) in SAP; kept as text, with '00000000' as the empty date. Change to DATE only together with the queries that read them.",
                  "{cols}: DATS/TIMS são texto (AAAAMMDD, HHMMSS) no SAP; mantidos como texto, com '00000000' como data vazia. Mude para DATE só junto com as consultas que os leem."),
    "ddic_unknown": ("warning", "{cols}: typed by data elements whose type is not known; written as VARCHAR(255). Add the data elements (.dtel.xml or a DD03L export with DATATYPE and LENG).",
                     "{cols}: tipados por elementos de dados de tipo desconhecido; escritos como VARCHAR(255). Inclua os elementos de dados (.dtel.xml ou exportação da DD03L com DATATYPE e LENG)."),
    "ddic_float": ("warning", "{cols}: decimal floating point (DF16/DF34, DECFLOAT) has no exact match; written as DECIMAL(34, 10). Check the scale of your values.",
                   "{cols}: ponto flutuante decimal (DF16/DF34, DECFLOAT) não tem equivalente exato; escrito como DECIMAL(34, 10). Confira a escala dos seus valores."),
    # AMDP
    "amdp": ("info", "AMDP method {name} (SQLScript for SAP HANA): {n} table variable(s) converted as views in order{out}.",
             "Método AMDP {name} (SQLScript do SAP HANA): {n} variável(is) de tabela convertidas como views, em ordem{out}."),
    "amdp_logic": ("error", "SQLScript logic in {name} ({kinds}): not SQL queries, kept out. Rewrite it for {dst}, or use the AI conversion below.",
                   "Lógica SQLScript em {name} ({kinds}): não são consultas SQL, ficaram de fora. Reescreva para o {dst}, ou use a conversão com IA abaixo."),
    "amdp_div": ("warning", "Division {expr}: SAP HANA and {dst} can type a division of whole numbers differently (whole or decimal result). Check the type of both sides, and CAST one to DECIMAL if decimals are expected.",
                 "Divisão {expr}: o SAP HANA e o {dst} podem tipar diferente uma divisão de números inteiros (resultado inteiro ou decimal). Confira o tipo dos dois lados e faça CAST de um para DECIMAL se espera decimais."),
    "abap_div": ("warning", "Division {expr}: SAP divides with / only in decimal or floating point (formulas of the analytic engine run in decimal floating point). If both sides are whole numbers on {dst}, the result is truncated: CAST one side to DECIMAL.",
                 "Divisão {expr}: o SAP só divide com / em decimal ou ponto flutuante (fórmulas do motor analítico rodam em ponto flutuante decimal). Se os dois lados forem inteiros no {dst}, o resultado é truncado: faça CAST de um lado para DECIMAL."),
    "cds_call_params": ("warning", "{view}({args}): the parameters are passed here, but the converted {view} keeps them as placeholders. Filter it with these values in this view.",
                        "{view}({args}): os parâmetros são passados aqui, mas a {view} convertida os mantém como marcadores. Filtre-a com estes valores nesta view."),
    "amdp_function": ("fixed", "SAP HANA function {name} written as {target}.", "Função do SAP HANA {name} escrita como {target}."),
    # internal tables and BW routines
    "itab_table": ("info", "Internal table {name}: the SQL works on a table with this name. Load the rows into it first (for BW: the data package), then run the statements in order.",
                   "Tabela interna {name}: o SQL trabalha numa tabela com este nome. Carregue as linhas nela antes (no BW: o pacote de dados) e rode os comandos em ordem."),
    "itab_delete": ("fixed", "DELETE {name} WHERE ...: written as DELETE FROM {name} WHERE the same condition.",
                    "DELETE {name} WHERE ...: escrito como DELETE FROM {name} WHERE com a mesma condição."),
    "itab_loop": ("fixed", "LOOP AT {name} that sets {fields}: written as one UPDATE of {name}. Values read with READ TABLE become correlated subqueries; sy-subrc tests become EXISTS.",
                  "LOOP AT {name} que preenche {fields}: escrito como um UPDATE de {name}. Valores lidos com READ TABLE viram subconsultas correlacionadas; testes de sy-subrc viram EXISTS."),
    "itab_lookup": ("warning", "READ TABLE {name} WITH KEY {key}: SAP takes the first row with that key. If {name} can hold more than one row per key, MAX(...) here can pick another value. Make the key unique (it usually is for master data).",
                    "READ TABLE {name} WITH KEY {key}: o SAP pega a primeira linha com essa chave. Se {name} puder ter mais de uma linha por chave, o MAX(...) aqui pode pegar outro valor. Garanta a chave única (em dados mestres normalmente é)."),
    "itab_round": ("warning", "{field} = {expr}: ABAP rounds arithmetic to the decimals of the target field (half away from zero) and rounds whole-number division. Check that {dst} stores the same value.",
                   "{field} = {expr}: o ABAP arredonda a conta para as casas do campo de destino (metade para longe do zero) e arredonda divisão de inteiros. Confira se o {dst} grava o mesmo valor."),
    "itab_field_routine": ("fixed", "Field routine {name}: RESULT written as a column computed from SOURCE_FIELDS.",
                           "Rotina de campo {name}: RESULT escrito como coluna calculada a partir de SOURCE_FIELDS."),
    "itab_cp": ("fixed", "{expr}: CP is a pattern match that ignores case; written as UPPER(...) LIKE UPPER(...) with * as % and + as _.",
                "{expr}: CP é comparação por padrão que ignora maiúsculas; escrita como UPPER(...) LIKE UPPER(...) com * como % e + como _."),
    "itab_concat": ("fixed", "CONCATENATE ignores trailing blanks of text fields: written with RTRIM on each part.",
                    "CONCATENATE ignora brancos no fim de campos texto: escrito com RTRIM em cada parte."),
}


def finding(c, code, **kw):
    level, en, pt = T[code]
    kw.setdefault("src", c.sname)
    kw.setdefault("dst", c.dname)
    for k in list(kw):
        kw.setdefault(k + "_pt", kw[k])
    return {"level": level, "code": code, "en": en.format(**kw), "pt": pt.format(**kw)}


# ---------------------------------------------------------------- ABAP Dictionary

# Built-in Dictionary types: (generic SQL type, is_text) builders
NUMERIC = {"INT1", "INT2", "INT4", "INT8", "DEC", "CURR", "QUAN", "FLTP", "D16N", "D34N", "D16D", "D34D", "DF16_DEC",
           "DF34_DEC", "DF16_RAW", "DF34_RAW", "DECFLOAT16", "DECFLOAT34", "PREC"}
TEXT = {"CHAR", "NUMC", "CLNT", "LANG", "CUKY", "UNIT", "DATS", "TIMS", "ACCP", "SSTRING", "STRING", "LCHR", "SSTR", "STRG"}

# The handful of SAP data elements almost every program touches (S/4HANA lengths). Used only when the
# context does not define them; anything else is reported as unknown.
COMMON_DTEL = {
    "mandt": ("CLNT", 3, 0), "matnr": ("CHAR", 40, 0), "werks_d": ("CHAR", 4, 0), "vbeln": ("CHAR", 10, 0),
    "vbeln_va": ("CHAR", 10, 0), "vbeln_vl": ("CHAR", 10, 0), "vbeln_vf": ("CHAR", 10, 0), "posnr": ("NUMC", 6, 0),
    "posnr_va": ("NUMC", 6, 0), "kunnr": ("CHAR", 10, 0), "lifnr": ("CHAR", 10, 0), "bukrs": ("CHAR", 4, 0),
    "waers": ("CUKY", 5, 0), "meins": ("UNIT", 3, 0), "spras": ("LANG", 1, 0), "erdat": ("DATS", 8, 0),
    "budat": ("DATS", 8, 0), "datum": ("DATS", 8, 0), "uzeit": ("TIMS", 6, 0), "ernam": ("CHAR", 12, 0),
    "gjahr": ("NUMC", 4, 0), "monat": ("NUMC", 2, 0), "belnr_d": ("CHAR", 10, 0), "buzei": ("NUMC", 3, 0),
    "hkont": ("CHAR", 10, 0), "saknr": ("CHAR", 10, 0), "kostl": ("CHAR", 10, 0), "prctr": ("CHAR", 10, 0),
    "vkorg": ("CHAR", 4, 0), "vtweg": ("CHAR", 2, 0), "spart": ("CHAR", 2, 0), "auart": ("CHAR", 4, 0),
    "ebeln": ("CHAR", 10, 0), "ebelp": ("NUMC", 5, 0), "lgort_d": ("CHAR", 4, 0), "charg_d": ("CHAR", 10, 0),
    "netwr": ("CURR", 15, 2), "netwr_ap": ("CURR", 15, 2), "wrbtr": ("CURR", 13, 2), "dmbtr": ("CURR", 13, 2),
    "kwmeng": ("QUAN", 15, 3), "menge_d": ("QUAN", 13, 3), "land1": ("CHAR", 3, 0), "name1_gp": ("CHAR", 35, 0),
    "ort01_gp": ("CHAR", 35, 0), "xfeld": ("CHAR", 1, 0), "flag": ("CHAR", 1, 0), "abap_boolean": ("CHAR", 1, 0),
    "timestamp": ("DEC", 15, 0), "timestampl": ("DEC", 21, 7), "sysuuid_x16": ("RAW", 16, 0),
    "/bi0/oicalday": ("DATS", 8, 0), "/bi0/oicalmonth": ("NUMC", 6, 0), "/bi0/oifiscper": ("NUMC", 7, 0),
    "/bi0/oimaterial": ("CHAR", 40, 0), "/bi0/oiplant": ("CHAR", 4, 0), "/bi0/oicustomer": ("CHAR", 10, 0),
    "/bi0/oicurrency": ("CUKY", 5, 0), "/bi0/oiunit": ("UNIT", 3, 0), "rsobjvers": ("CHAR", 1, 0),
    "rsrecordmode": ("CHAR", 1, 0), "rsdatastatus": ("CHAR", 1, 0),
}


def sql_type(t, n, d):
    """Generic SQL type for a Dictionary type (PostgreSQL spelling: the engine converts it)."""
    t = (t or "").upper()
    n, d = int(n or 0), int(d or 0)
    if t in ("CHAR", "NUMC", "LANG", "CUKY", "UNIT", "CLNT", "ACCP", "SSTRING", "SSTR"):
        default = {"LANG": 1, "CUKY": 5, "UNIT": 3, "CLNT": 3, "ACCP": 6}.get(t, 1)
        return f"VARCHAR({n or default})"
    if t == "DATS":
        return "VARCHAR(8)"
    if t == "TIMS":
        return "VARCHAR(6)"
    if t in ("STRING", "STRG", "LCHR"):
        return "TEXT"
    if t in ("INT1", "INT2"):
        return "SMALLINT"
    if t == "INT4":
        return "INTEGER"
    if t == "INT8":
        return "BIGINT"
    if t in ("DEC", "CURR", "QUAN"):
        return f"DECIMAL({n or 15}, {d})"
    if t in ("FLTP",):
        return "DOUBLE PRECISION"
    if t in ("D16N", "D34N", "D16D", "D34D", "DF16_DEC", "DF34_DEC", "DF16_RAW", "DF34_RAW", "DECFLOAT16", "DECFLOAT34"):
        return "DECIMAL(34, 10)"
    if t == "PREC":
        return "SMALLINT"
    if t in ("RAW", "LRAW", "RSTR", "RAWSTRING", "GEOM_EWKB"):
        return "BYTEA"
    if t in ("DATN",):
        return "DATE"
    if t in ("TIMN",):
        return "TIME"
    if t in ("UTCL", "UTCLONG"):
        return "TIMESTAMP"
    return None


def initial_value(t, n):
    """SQL literal of the initial value of a Dictionary type."""
    t = (t or "").upper()
    n = int(n or 0)
    if t == "DATS":
        return exp.Literal.string("00000000")
    if t == "TIMS":
        return exp.Literal.string("000000")
    if t in ("NUMC", "ACCP"):
        return exp.Literal.string("0" * (n or 1))
    if t in NUMERIC:
        return exp.Literal.number(0)
    return exp.Literal.string("")


def _fname(n):
    """DDIC field name as written in SQL: plain names lower case, /ns/ names as they are."""
    return n if n.startswith("/") else n.lower()


class Ddic:
    """Tables, structures and data elements known from the context."""

    def __init__(self):
        self.tables = {}   # name -> {"fields": [ {name, type, len, dec, key, dtel} ], "kind": table|structure}
        self.dtel = {}     # data element -> (type, len, dec)
        self.views = set() # CDS views, AMDP results and internal tables of the input: not database tables

    def add_field(self, tab, name, typ, ln, dec, key, dtel=None, kind="table"):
        t = self.tables.setdefault(tab.lower(), {"fields": [], "kind": kind, "name": tab})
        if any(f["name"].lower() == name.lower() for f in t["fields"]):
            return
        t["fields"].append({"name": name, "type": (typ or "").upper(), "len": int(ln or 0), "dec": int(dec or 0),
                            "key": bool(key), "dtel": dtel})

    def resolve(self):
        """Fill types from data elements, expand includes."""
        for t in self.tables.values():
            out = []
            for f in t["fields"]:
                if f["type"] == ".INCLUDE" or f["name"].upper().startswith(".INCLU"):
                    inc = self.tables.get((f["dtel"] or "").lower())
                    if inc:
                        out += [dict(g, key=g["key"] or f["key"]) for g in inc["fields"]]
                    continue
                if (not f["type"] or f["type"] not in NUMERIC | TEXT | {"RAW", "LRAW", "RSTR", "DATN", "TIMN", "UTCL", "UTCLONG"}) and f["dtel"]:
                    d = self.dtel.get(f["dtel"].lower()) or COMMON_DTEL.get(f["dtel"].lower())
                    if d:
                        f["type"], f["len"], f["dec"] = d
                out.append(f)
            t["fields"] = out

    def table(self, name):
        return self.tables.get((name or "").lower().strip('"'))

    def field(self, tab, col):
        t = self.table(tab)
        if not t:
            return None
        return next((f for f in t["fields"] if f["name"].lower() == col.lower().strip('"')), None)

    def client_col(self, tab):
        t = self.table(tab)
        if not t or t["kind"] != "table":
            return None
        for f in t["fields"]:
            if f["key"] and f["type"] == "CLNT":
                return _fname(f["name"])
        return None

    def keys(self, tab):
        t = self.table(tab)
        return [_fname(f["name"]) for f in t["fields"] if f["key"] and f["type"] != "CLNT"] if t else None

    def __bool__(self):
        return bool(self.tables)


_ANN_VALUE = re.compile(r"\s*:\s*")


def _skip_annotation(s, i):
    """s[i] == '@'. Returns (end index, name, raw value)."""
    m = re.compile(r"@<?\s*([\w.]+)").match(s, i)
    if not m:
        return i + 1, "", ""
    j = m.end()
    name = m.group(1)
    k = j
    while k < len(s) and s[k] in " \t":
        k += 1
    if k < len(s) and s[k] == ":":
        k += 1
        while k < len(s) and s[k] in " \t\r\n":
            k += 1
        start = k
        if k < len(s) and s[k] in "{[":
            depth, q = 0, False
            while k < len(s):
                ch = s[k]
                if ch == "'":
                    q = not q
                elif not q:
                    if ch in "{[":
                        depth += 1
                    elif ch in "}]":
                        depth -= 1
                        if depth == 0:
                            k += 1
                            break
                k += 1
        elif k < len(s) and s[k] == "'":
            k = s.find("'", k + 1)
            k = len(s) if k < 0 else k + 1
        else:
            m2 = re.compile(r"[#\w.\-+]+").match(s, k)
            k = m2.end() if m2 else k
        return k, name, s[start:k].strip()
    return j, name, "true"


def strip_annotations(s):
    """Remove CDS annotations. Returns (text, [(name, value)])."""
    out, anns, i, q = [], [], 0, False
    while i < len(s):
        ch = s[i]
        if ch == "'" and not q:
            q = True
        elif ch == "'" and q:
            q = False
        elif not q and ch == "@":
            end, name, val = _skip_annotation(s, i)
            anns.append((name, val))
            out.append(" ")
            i = end
            continue
        out.append(ch)
        i += 1
    return "".join(out), anns


def cds_comments(s):
    """Drop // and /* */ comments outside quotes."""
    s = re.sub(r"/\*.*?\*/", lambda m: re.sub(r"[^\n]", " ", m.group(0)), s, flags=re.S)
    out = []
    for line in s.split("\n"):
        q, cut = False, None
        for i, ch in enumerate(line):
            if ch == "'":
                q = not q
            elif not q and line[i:i + 2] == "//":
                cut = i
                break
        out.append(line[:cut] if cut is not None else line)
    return "\n".join(out)


def parse_define_table(src, ddic):
    """'define table name { key f : type; ... }' and 'define structure' (ABAP Dictionary in ADT)."""
    found = []
    text, _ = strip_annotations(cds_comments(src))
    for m in re.finditer(r"\bdefine\s+(table|structure)\s+([\w/]+)\s*\{(.*?)\}", text, re.I | re.S):
        kind, name, body = m.group(1).lower(), m.group(2), m.group(3)
        for part in body.split(";"):
            part = " ".join(part.split())
            if not part:
                continue
            inc = re.match(r"include\s+([\w/]+)", part, re.I)
            if inc:
                ddic.add_field(name, ".INCLUDE", ".INCLUDE", 0, 0, False, inc.group(1), kind)
                continue
            fm = re.match(r"(key\s+)?([\w/]+)\s*:\s*(.+?)(\s+not\s+null)?(\s+with\s+.*)?$", part, re.I)
            if not fm:
                continue
            key, fname, typ = bool(fm.group(1)), fm.group(2), fm.group(3).strip()
            bt = re.match(r"abap\.(\w+)(?:\s*\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\))?", typ, re.I)
            if bt:
                ddic.add_field(name, fname, bt.group(1), bt.group(2) or 0, bt.group(3) or 0, key, None, kind)
            else:
                ddic.add_field(name, fname, "", 0, 0, key, typ.split()[0], kind)
        found.append((kind, name))
    return found


def parse_dd03l(text, ddic):
    """A DD03L (or DD03P/DD03VV) export: CSV or tab-separated with a header row."""
    lines = [l for l in text.splitlines() if l.strip()]
    if not lines:
        return 0
    head = lines[0]
    delim = "\t" if "\t" in head else (";" if head.count(";") > head.count(",") else ",")
    rows = list(csv.reader(io.StringIO("\n".join(lines)), delimiter=delim))
    cols = [c.strip().upper() for c in rows[0]]
    if "TABNAME" not in cols or "FIELDNAME" not in cols:
        return 0
    ix = {c: i for i, c in enumerate(cols)}
    g = lambda r, c: (r[ix[c]].strip() if c in ix and ix[c] < len(r) else "")
    n = 0
    for r in rows[1:]:
        tab, fld = g(r, "TABNAME"), g(r, "FIELDNAME")
        if not tab or not fld:
            continue
        ddic.add_field(tab, fld, g(r, "DATATYPE"), g(r, "LENG") or 0, g(r, "DECIMALS") or 0,
                       g(r, "KEYFLAG").upper() == "X", g(r, "ROLLNAME") or (g(r, "PRECFIELD") if fld.startswith(".") else None))
        n += 1
    return n


def parse_abapgit_xml(text, ddic):
    """abapGit serialisations: tables (.tabl.xml: DD02V + DD03P) and data elements (.dtel.xml: DD04V)."""
    n = 0
    tab = re.search(r"<DD02V>.*?<TABNAME>([^<]+)</TABNAME>.*?</DD02V>", text, re.S)
    tclass = re.search(r"<TABCLASS>([^<]+)</TABCLASS>", text)
    kind = "structure" if tclass and tclass.group(1).strip().upper() in ("INTTAB", "APPEND") else "table"
    if tab:
        for m in re.finditer(r"<DD03P>(.*?)</DD03P>", text, re.S):
            body = m.group(1)
            g = lambda t: (re.search(f"<{t}>([^<]*)</{t}>", body) or [None, ""])[1].strip()
            fld = g("FIELDNAME")
            if not fld:
                continue
            if fld.startswith(".INCLU"):
                ddic.add_field(tab.group(1), ".INCLUDE", ".INCLUDE", 0, 0, g("KEYFLAG") == "X", g("PRECFIELD") or g("ROLLNAME"), kind)
                continue
            ddic.add_field(tab.group(1), fld, g("DATATYPE"), g("LENG") or 0, g("DECIMALS") or 0, g("KEYFLAG") == "X",
                           g("ROLLNAME") or None, kind)
            n += 1
    for m in re.finditer(r"<DD04V>(.*?)</DD04V>", text, re.S):
        body = m.group(1)
        g = lambda t: (re.search(f"<{t}>([^<]*)</{t}>", body) or [None, ""])[1].strip()
        if g("ROLLNAME") and g("DATATYPE"):
            ddic.dtel[g("ROLLNAME").lower()] = (g("DATATYPE").upper(), int(g("LENG") or 0), int(g("DECIMALS") or 0))
            n += 1
    return n


def load_context(text, ddic):
    """Anything the user gave as SAP context: define table/structure, DD03L export, abapGit XML."""
    if not text or not text.strip():
        return
    if "<DD03P>" in text or "<DD04V>" in text:
        for chunk in re.split(r"(?=<\?xml)", text):
            parse_abapgit_xml(chunk, ddic)
    if re.search(r"\bdefine\s+(table|structure)\b", text, re.I):
        parse_define_table(text, ddic)
    if re.search(r"\bTABNAME\b", text.split("\n", 1)[0], re.I):
        parse_dd03l(text, ddic)


# ---------------------------------------------------------------- ABAP source text

def abap_code(text):
    """Blank out ABAP comments (* in column 1, " to end of line) keeping the line structure."""
    out = []
    for line in text.split("\n"):
        if line.startswith("*"):
            out.append("")
            continue
        q, cut = None, None
        for i, ch in enumerate(line):
            if q:
                if ch == q:
                    q = None
            elif ch in "'`|":
                q = ch
            elif ch == '"':
                cut = i
                break
        out.append(line[:cut] if cut is not None else line)
    return "\n".join(out)


def split_abap(code):
    """ABAP statements end with a period outside literals. Returns [(line, text)]; chained statements
    (DATA: a, b.) are left as one text."""
    out, cur, q, start, line = [], [], None, None, 1
    i = 0
    while i < len(code):
        ch = code[i]
        if ch == "\n":
            line += 1
        if q:
            cur.append(ch)
            if ch == q:
                q = None
        elif ch in "'`|":
            q = ch
            cur.append(ch)
            if start is None:
                start = line
        elif ch == "." and (i + 1 == len(code) or code[i + 1] in " \t\r\n"):
            s = "".join(cur).strip()
            if s:
                out.append((start or line, s))
            cur, start = [], None
        else:
            if start is None and not ch.isspace():
                start = line
            cur.append(ch)
        i += 1
    s = "".join(cur).strip()
    if s:
        out.append((start or line, s))
    return out


DECL = re.compile(r"^(DATA|TYPES|CONSTANTS|PARAMETERS|PARAMETER|SELECT-OPTIONS|RANGES|STATICS|FIELD-SYMBOLS|TABLES|CLASS-DATA|NODES)(?![\w-])\s*:?\s*(.*)$", re.I | re.S)
STRUCTURE = re.compile(r"^(REPORT|PROGRAM|FUNCTION-POOL|INCLUDE|CLASS|ENDCLASS|METHOD|ENDMETHOD|METHODS|CLASS-METHODS|"
                       r"PUBLIC|PROTECTED|PRIVATE|INTERFACES|INTERFACE|ENDINTERFACE|FORM|ENDFORM|FUNCTION|ENDFUNCTION|MODULE|ENDMODULE|"
                       r"START-OF-SELECTION|END-OF-SELECTION|INITIALIZATION|AT\s+SELECTION-SCREEN|TOP-OF-PAGE|END-OF-PAGE|"
                       r"SELECTION-SCREEN|ALIASES|EVENTS|DEFINE|END-OF-DEFINITION|TYPE-POOLS|LOAD-OF-PROGRAM)\b", re.I)


def declarations(stmts):
    """Names of variables, field symbols and ranges declared in the program."""
    names, ranges = set(), set()
    for _, s in stmts:
        flat = " ".join(s.split())
        m = DECL.match(flat)
        if m:
            kw = m.group(1).upper()
            for part in re.split(r",(?![^(]*\))", m.group(2)):
                nm = re.match(r"\s*(<[\w-]+>|[\w/]+)", part)
                if not nm:
                    continue
                if kw in ("TYPES", "TABLES", "NODES"):
                    continue  # TABLES dbtab declares a work area named like the table: the name stays a table
                names.add(nm.group(1).lower())
                if kw in ("SELECT-OPTIONS", "RANGES") or re.search(r"\bRANGE\s+OF\b", part, re.I):
                    ranges.add(nm.group(1).lower())
        for d in re.findall(r"\bDATA\s*\(\s*([\w]+)\s*\)", flat, re.I):
            names.add(d.lower())
        for d in re.findall(r"\bFIELD-SYMBOL\s*\(\s*(<[\w]+>)\s*\)", flat, re.I):
            names.add(d.lower())
        mm = re.match(r"^(?:CLASS-)?METHODS\s+\w+\s+(.*)$", flat, re.I) or re.match(r"^FORM\s+\w+\s+(.*)$", flat, re.I)
        if mm:
            for p in re.findall(r"(?:VALUE\s*\(\s*)?(\w+)\s*\)?\s+TYPE\b", mm.group(1), re.I):
                names.add(p.lower())
            for p in re.findall(r"\b(\w+)\s+TYPE\s+RANGE\s+OF\b", mm.group(1), re.I):
                ranges.add(p.lower())
    names |= {"source_package", "result_package", "source_fields", "result"}
    return names, ranges


# ---------------------------------------------------------------- ABAP SQL -> standard SQL text

class Lit:
    """Hide literals from the regular expressions."""

    def __init__(self):
        self.vals = []

    def hide(self, s):
        def sub(m):
            v = m.group(0)
            if v.startswith("`"):
                v = "'" + v[1:-1].replace("'", "''") + "'"
            self.vals.append(v)
            return f" ⟦{len(self.vals) - 1}⟧ "
        return re.sub(r"'(?:[^']|'')*'|`(?:[^`]|``)*`", sub, s)

    def show(self, s):
        return re.sub(r"\s?⟦(\d+)⟧\s?", lambda m: self.vals[int(m.group(1))], s)


ABAP_TYPES = {"INT1": "SMALLINT", "INT2": "SMALLINT", "INT4": "INTEGER", "INT8": "BIGINT", "FLTP": "DOUBLE PRECISION",
              "DATS": "VARCHAR(8)", "TIMS": "VARCHAR(6)", "CLNT": "VARCHAR(3)", "LANG": "VARCHAR(1)", "CUKY": "VARCHAR(5)",
              "UNIT": "VARCHAR(3)", "STRING": "TEXT", "SSTRING": "TEXT", "DATN": "DATE", "TIMN": "TIME", "UTCLONG": "TIMESTAMP",
              "D16N": "DECIMAL(34, 10)", "D34N": "DECIMAL(34, 10)", "DECFLOAT16": "DECIMAL(34, 10)", "DECFLOAT34": "DECIMAL(34, 10)"}
SPECIAL = {"abap_true": "'X'", "abap_false": "''", "space": "''", "abap_undefined": "'-'"}


def _cast_types(s, notes, ddic):
    """CAST( x AS CHAR( 10 ) ), CDS abap.dec( 15, 2 ), data elements."""
    def sub(m):
        typ, a, b = m.group(1), m.group(2), m.group(3)
        T_ = typ.upper().replace("ABAP.", "")
        if T_ in ("CHAR", "NUMC", "SSTRING", "ACCP"):
            out = f"VARCHAR({a or 1})"
        elif T_ in ("DEC", "CURR", "QUAN"):
            out = f"DECIMAL({a or 15}, {b or 0})"
        elif T_ in ABAP_TYPES:
            out = ABAP_TYPES[T_]
        else:
            d = ddic.dtel.get(typ.lower()) or COMMON_DTEL.get(typ.lower())
            if d:
                out = sql_type(*d) or "VARCHAR(255)"
            else:
                notes.append(("abap_cast_unknown", {"typ": typ}))
                return " AS VARCHAR(255)"
        if (typ.upper(), out) not in [(n[1].get("abap"), n[1].get("sql")) for n in notes if n[0] == "abap_cast_type"]:
            notes.append(("abap_cast_type", {"abap": typ + (f"({a}{', ' + b if b else ''})" if a else ""), "sql": out}))
        return f" AS {out}"
    return re.sub(r"\bAS\s+((?:abap\.)?[\w/]+)\s*(?:\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\))?(?=\s*\))", sub, s, flags=re.I)


def _bw_name(name):
    return '"' + name.upper() + '"'


_KEYWORDS = {"select", "from", "where", "and", "or", "not", "in", "like", "between", "is", "null", "as", "on", "join", "inner",
             "left", "right", "outer", "cross", "group", "by", "order", "having", "union", "all", "distinct", "case", "when",
             "then", "else", "end", "exists", "asc", "desc", "ascending", "descending", "with", "fields", "into", "table", "up",
             "to", "rows", "single", "for", "entries", "count", "sum", "avg", "min", "max", "cast", "coalesce", "initial",
             "escape", "set", "values", "offset", "intersect", "except", "true", "false", "client", "specified", "using",
             "bypassing", "buffer", "corresponding", "of", "appending", "package", "size", "primary", "key", "connection",
             "update", "delete", "insert", "modify", "lateral", "over", "partition", "nulls", "first", "last", "abap", "hierarchy"}


def normalize_sql(stmt, declared, ranges, ddic, opts):
    """One ABAP SQL statement (SELECT / WITH / UPDATE / DELETE FROM / INSERT / MODIFY / OPEN CURSOR) as
    PostgreSQL text with ABAP markers for the parts that need the syntax tree. Returns a dict."""
    lit = Lit()
    s = lit.hide(" ".join(stmt.split()))
    info = {"notes": [], "ph": [], "name": None, "into": None, "single": False, "upto": None, "fae": None,
            "ranges": [], "kind": "select", "order_pk": False, "loop": False, "dml": None}
    notes = info["notes"]

    def ph(src):
        key = f"__hv{len(info['ph']) + 1}__"
        info["ph"].append((key, ":" + src.lstrip("@:").strip()))
        return f" {key} "

    m = re.match(r"OPEN\s+CURSOR\s+(?:WITH\s+HOLD\s+)?@?(?:DATA\s*\(\s*)?([\w-]+)\s*\)?\s+FOR\s+(.*)$", s, re.I)
    if m:
        info["name"] = "cursor_" + m.group(1)
        s = m.group(2)
    # DML on database tables
    dm = re.match(r"(UPDATE|MODIFY|INSERT|DELETE)\s+(?:INTO\s+|FROM\s+)?([\w/]+)\s+(FROM|VALUES)\s+(TABLE\s+)?@?([\w<>-]+)\s*$", s, re.I)
    if dm:
        info["kind"] = "dml"
        info["dml"] = {"stmt": dm.group(1).upper(), "table": dm.group(2), "src": dm.group(5).lower(), "table_src": bool(dm.group(4))}
        return info
    dm2 = re.match(r"INSERT\s+(?:INTO\s+)?([\w/]+)\s+FROM\s+\((.*)\)\s*$", s, re.I)
    if dm2:  # INSERT dbtab FROM ( SELECT ... )
        s = f"INSERT INTO {dm2.group(1)} {dm2.group(2)}"
        info["kind"] = "insert_select"
    if re.match(r"(UPDATE|DELETE\s+FROM)\b", s, re.I):
        info["kind"] = "dml_where"

    # host expressions @( ... ) and variables
    def hostexpr(m):
        depth, i = 0, m.end()
        while i < len(s):
            if s[i] == "(":
                depth += 1
            elif s[i] == ")":
                if depth == 0:
                    break
                depth -= 1
            i += 1
        return i
    out, i = [], 0
    while True:
        m = re.compile(r"@\s*\(").search(s, i)
        if not m:
            out.append(s[i:])
            break
        end = hostexpr(m)
        out.append(s[i:m.start()])
        out.append(ph(lit.show(s[m.end():end]).strip()))
        i = end + 1
    s = "".join(out)

    # INTO / APPENDING (anywhere), with the target name
    intos = list(re.finditer(r"\b(INTO|APPENDING)\s+(CORRESPONDING\s+FIELDS\s+OF\s+)?(TABLE\s+)?(@?\s*DATA\s*\(\s*[\w]+\s*\)|@?\s*FINAL\s*\(\s*[\w]+\s*\)|\(\s*[^)]*\)|@?[\w<>~-]+)"
                             r"(\s+PACKAGE\s+SIZE\s+\S+)?(\s+INDICATORS\s+.*?(?=\s+(?:FROM|WHERE|GROUP|HAVING|ORDER|UP|OFFSET|FOR|BYPASSING|CONNECTION|UNION)\b|$))?", s, re.I))
    if info["kind"] not in ("dml_where", "insert_select"):
        for m in reversed(intos):
            tgt = m.group(4)
            nm = re.search(r"\(\s*([\w]+)\s*\)", tgt) if re.search(r"DATA|FINAL", tgt, re.I) else None
            name = (nm.group(1) if nm else tgt.lstrip("@").strip()).lower()
            if info["into"] is None:
                info["into"] = (m.group(0).strip(), name, bool(m.group(3)))
            s = s[:m.start()] + " " + s[m.end():]
    if re.match(r"SELECT\b", s, re.I) and info["into"] is None and info["kind"] == "select" and not info["name"]:
        info["loop"] = True  # SELECT ... ENDSELECT

    # options that do not change the rows
    for pat, what in ((r"\bBYPASSING\s+BUFFER\b", "BYPASSING BUFFER"), (r"\bCONNECTION\s+\S+", "CONNECTION"),
                      (r"%_HINTS\s+.*$", "%_HINTS"), (r"\bWITH\s+PRIVILEGED\s+ACCESS\b", "WITH PRIVILEGED ACCESS"),
                      (r"\bPRIVILEGED\s+ACCESS\b", "PRIVILEGED ACCESS"), (r"\bEXTENDED\s+RESULT\s+@?\S+", "EXTENDED RESULT")):
        if re.search(pat, s, re.I):
            notes.append(("abap_buffer", {"what": what}))
            s = re.sub(pat, " ", s, flags=re.I)
    m = re.search(r"\bUSING\s+(CLIENT\s+(\S+)|ALL\s+CLIENTS|CLIENTS\s+IN\s+\S+)", s, re.I)
    if m:
        info["client_mode"] = ("using", m.group(2)) if m.group(2) else ("all", None)
        s = s.replace(m.group(0), " ")
    m = re.search(r"\bCLIENT\s+SPECIFIED(\s+[\w~]+)?\b", s, re.I)
    if m:
        info["client_mode"] = ("all", None)
        s = s.replace(m.group(0), " ")
    if re.match(r"SELECT\s+SINGLE\b", s, re.I):
        info["single"] = True
        s = re.sub(r"^SELECT\s+SINGLE(\s+FOR\s+UPDATE)?", "SELECT", s, flags=re.I)
    m = re.search(r"\bUP\s+TO\s+(\S+)\s+ROWS\b", s, re.I)
    if m:
        n = m.group(1).lstrip("@")
        info["upto"] = n if n.isdigit() else ph(n).strip()
        s = s.replace(m.group(0), " ")
    m = re.search(r"\bOFFSET\s+(\S+)", s, re.I)
    if m:
        info["offset"] = m.group(1).lstrip("@") if m.group(1).lstrip("@").isdigit() else ph(m.group(1)).strip()
        s = s.replace(m.group(0), " ")
    m = re.search(r"\bFOR\s+ALL\s+ENTRIES\s+IN\s+@?([\w<>-]+)", s, re.I)
    if m:
        info["fae"] = m.group(1).lower()
        s = s.replace(m.group(0), " ")
        s = re.sub(r"@?\b" + re.escape(info["fae"]) + r"-([\w/]+)", lambda mm: f" __fae__.{mm.group(1)} ", s, flags=re.I)
    if re.search(r"\bORDER\s+BY\s+PRIMARY\s+KEY\b", s, re.I):
        info["order_pk"] = True
        s = re.sub(r"\bORDER\s+BY\s+PRIMARY\s+KEY\b", " ", s, flags=re.I)

    # new syntax: SELECT FROM src FIELDS list ... -> SELECT list FROM src ...
    m = re.match(r"SELECT\s+(DISTINCT\s+)?FROM\s+(.*?)\s+FIELDS\s+(.*?)(\s+(?:WHERE|GROUP\s+BY|HAVING|ORDER\s+BY|UNION|INTERSECT|EXCEPT)\b.*|$)", s, re.I)
    if m:
        s = f"SELECT {m.group(1) or ''}{m.group(3)} FROM {m.group(2)}{m.group(4)}"
    s = re.sub(r"\bFIELDS\b", " ", s, flags=re.I)

    # ABAP CTE names +name, column selector ~, operators, ASCENDING/DESCENDING
    s = re.sub(r"(?<![\w)])\+(\w+)", r"cte_\1", s)
    s = re.sub(r"([\w/]+)~", lambda mm: mm.group(1) + ".", s)
    s = re.sub(r"\\_(\w+)", r"_\1", s)
    for a, b in (("EQ", "="), ("NE", "<>"), ("LT", "<"), ("GT", ">"), ("LE", "<="), ("GE", ">=")):
        s = re.sub(rf"(?<=\s){a}(?=\s)", b, s, flags=re.I)
    s = re.sub(r"\s><\s", " <> ", s)
    s = re.sub(r"\s=<\s", " <= ", s)
    s = re.sub(r"\s=>\s", " >= ", s)
    s = re.sub(r"\bASCENDING\b", "ASC", s, flags=re.I)
    s = re.sub(r"\bDESCENDING\b", "DESC", s, flags=re.I)

    # ranges: col [NOT] IN @rng / IN rng (no parenthesis)
    def rng(mm):
        col, neg, name = mm.group(1), mm.group(2), mm.group(3)
        if name.lower() in ("select",):
            return mm.group(0)
        info["ranges"].append((col, name.lower()))
        return f" {'NOT ' if neg else ''}__abap_range({col}, __rng{len(info['ranges']) - 1}__) "
    s = re.sub(r"([\w./\"]+)\s+(NOT\s+)?IN\s+@?([\w<>-]+)(?!\s*\()(?=\s|$)", rng, s, flags=re.I)
    s = re.sub(r"([\w./\"]+)\s+IS\s+(NOT\s+)?INITIAL\b", lambda mm: f" {'NOT ' if mm.group(2) else ''}__abap_initial({mm.group(1)}) ", s, flags=re.I)

    # host variables: @name, @struct-comp, and (old syntax) declared names or names with a component
    def hv(mm):
        name = mm.group(1)
        low = name.lower()
        if low in SPECIAL:
            return " " + SPECIAL[low] + " "
        if low.startswith("sy-"):
            return f" __sy__{low[3:]} "
        return ph(name)
    s = re.sub(r"@\s*([\w<>/]+(?:-[\w/]+)*)", hv, s)
    s = re.sub(r"(?<![\w.:\"'⟦])((?:<[\w]+>|[A-Za-z_][\w]*)(?:-[A-Za-z_/][\w/]*)+)(?![\w(])", hv, s)

    def old_var(mm):
        w = mm.group(0)
        low = w.lower()
        if low in SPECIAL:
            return SPECIAL[low]
        if low in declared and low not in ("result", "source_fields") and low not in _KEYWORDS:
            return ph(w).strip()
        return w
    s = re.sub(r"(?<![\w.\"⟦/])(?:<[\w]+>|[A-Za-z_]\w*)(?![\w(.⟧])", old_var, s)
    # a table name is never a variable, even when TABLES or DATA gives a work area the same name
    s = re.sub(r"\b(FROM|JOIN|UPDATE|INTO|DELETE\s+FROM)\s+(__hv(\d+)__)",
               lambda mm: mm.group(1) + " " + info["ph"][int(mm.group(3)) - 1][1].lstrip(":"), s, flags=re.I)

    # old syntax select list without commas: SELECT a b c FROM
    m = re.match(r"(SELECT\s+(?:DISTINCT\s+)?)(.*?)(\s+FROM\s+.*)$", s, re.I)
    if m and "," not in _top(m.group(2)) and m.group(2).strip() not in ("*",):
        toks = _tokens_top(m.group(2))
        items, k = [], 0
        while k < len(toks):
            if k + 2 < len(toks) and toks[k + 1].upper() == "AS":
                items.append(f"{toks[k]} AS {toks[k + 2]}")
                k += 3
            else:
                items.append(toks[k])
                k += 1
        if len(items) > 1:
            s = m.group(1) + ", ".join(items) + m.group(3)

    # BW and namespace names /BIC/X, /BI0/X
    bw = []

    def ns(mm):
        name = mm.group(1)
        bw.append(name.upper())
        return " " + _bw_name(name) + " "
    s = re.sub(r"(?<![\w\"])(/\w+/\w+)", ns, s)
    if bw:
        info["bw"] = list(dict.fromkeys(bw))

    s = _cast_types(s, notes, ddic)
    s = lit.show(s)
    # numbers and spacing ABAP style: SUM( x ) is fine for the parser
    sql = " ".join(s.split())
    if info["upto"] or info["single"] or info.get("offset"):
        pass
    info["sql"] = sql
    return info


def _top(s):
    """s with parenthesised parts blanked (to look for top-level commas)."""
    out, depth = [], 0
    for ch in s:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        out.append(ch if depth == 0 else " ")
    return "".join(out)


def _tokens_top(s):
    toks, cur, depth = [], "", 0
    for ch in s:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch.isspace() and depth == 0:
            if cur:
                toks.append(cur)
            cur = ""
        else:
            cur += ch
    if cur:
        toks.append(cur)
    # glue "SUM" "(" back: tokens like SUM( x ) were split only at top level, so they are whole
    return toks


# ---------------------------------------------------------------- syntax tree rules

def _range_predicate(col, name):
    """SAP selection-range semantics for col IN rng (sign, option, low, high)."""
    r = "r_" + re.sub(r"\W", "_", name)

    def rc(c):
        return exp.Column(this=exp.to_identifier(c, quoted=c == "option"), table=exp.to_identifier(r))

    def like(neg):
        # % and _ in the value are plain characters in SAP: escaped with #, then * -> % and + -> _
        pat = rc("low")
        for a, b in (("#", "##"), ("%", "#%"), ("_", "#_"), ("*", "%"), ("+", "_")):
            pat = exp.Anonymous(this="REPLACE", expressions=[pat, exp.Literal.string(a), exp.Literal.string(b)])
        e = exp.Escape(this=exp.Like(this=col.copy(), expression=pat), expression=exp.Literal.string("#"))
        return exp.Not(this=e) if neg else e
    opts = [("EQ", exp.EQ(this=col.copy(), expression=rc("low"))), ("NE", exp.NEQ(this=col.copy(), expression=rc("low"))),
            ("GT", exp.GT(this=col.copy(), expression=rc("low"))), ("GE", exp.GTE(this=col.copy(), expression=rc("low"))),
            ("LT", exp.LT(this=col.copy(), expression=rc("low"))), ("LE", exp.LTE(this=col.copy(), expression=rc("low"))),
            ("BT", exp.Between(this=col.copy(), low=rc("low"), high=rc("high"))),
            ("NB", exp.Not(this=exp.Between(this=col.copy(), low=rc("low"), high=rc("high")))),
            ("CP", like(False)), ("NP", like(True))]
    match = exp.or_(*[exp.paren(exp.and_(exp.EQ(this=rc("option"), expression=exp.Literal.string(o)), cond)) for o, cond in opts])
    tab = exp.Table(this=exp.to_identifier(name), alias=exp.TableAlias(this=exp.to_identifier(r)))

    def exists(where):
        q = exp.select(exp.Literal.number(1)).from_(tab.copy())
        if where is not None:
            q = q.where(where)
        return exp.Exists(this=q)
    sign = lambda v: exp.EQ(this=rc("sign"), expression=exp.Literal.string(v))
    # included when there are no I rows (an empty range selects everything) or an I row matches,
    # and no E row matches
    inc = exp.or_(exp.Not(this=exists(sign("I"))), exists(exp.and_(sign("I"), exp.paren(match.copy()))))
    exc = exp.Not(this=exists(exp.and_(sign("E"), exp.paren(match.copy()))))
    return exp.paren(exp.and_(exp.paren(inc), exc))


def _tables_of(select):
    """alias -> table name for the FROM and JOINs of one SELECT."""
    out = {}
    for t in select.find_all(exp.Table):
        if t.find_ancestor(exp.Select) is not select:
            continue
        out[(t.alias_or_name or "").lower()] = t.name
        out.setdefault(t.name.lower(), t.name)
    return out


def _qualify(col, select, ddic):
    """An unqualified column of the outer query, qualified so a subquery cannot capture it."""
    tabs = {k: v for k, v in _tables_of(select).items()}
    real = [t for t in select.find_all(exp.Table) if t.find_ancestor(exp.Select) is select]
    if len(real) == 1:
        return exp.Column(this=col.this.copy(), table=_tref(real[0]))
    hits = [t for t in real if ddic.field(t.name, col.name)]
    if len(hits) == 1:
        return exp.Column(this=col.this.copy(), table=_tref(hits[0]))
    return col


def _tref(t):
    """The identifier to qualify a column of table t (its alias, or its name, quoted if it was)."""
    a = t.args.get("alias")
    if a is not None and a.this is not None:
        return a.this.copy()
    return t.this.copy()


def _col_type(col, select, ddic):
    tabs = _tables_of(select)
    if col.table:
        tn = tabs.get(col.table.lower())
        f = ddic.field(tn, col.name) if tn else None
        return f
    hits = [ddic.field(tn, col.name) for tn in set(tabs.values())]
    hits = [h for h in hits if h]
    return hits[0] if len(hits) == 1 else None


def _sy(name, c, client):
    n = name.lower()
    if n == "datum":
        return exp.TimeToStr(this=exp.CurrentDate(), format=exp.Literal.string("%Y%m%d")), "sy-datum"
    if n == "uzeit":
        return exp.TimeToStr(this=exp.CurrentTimestamp(), format=exp.Literal.string("%H%M%S")), "sy-uzeit"
    if n == "mandt" and client:
        return exp.Literal.string(client), "sy-mandt"
    if n == "uname":
        return exp.CurrentUser(), "sy-uname"
    return None, "sy-" + n


def apply_rules(tree, info, c, ddic, opts, findings, placeholders):
    """ABAP SQL semantics on the parsed statement (PostgreSQL syntax tree)."""
    client = (opts.get("sap_client") or "").strip() or None
    # system fields and session values
    for col in list(tree.find_all(exp.Column)):
        if col.name.startswith("__sy__"):
            new, nm = _sy(col.name[6:], c, client)
            if new is not None:
                findings.append(finding(c, "abap_system_field", name=nm, sql=new.sql(c.dst)))
                col.replace(new)
            else:
                key = f"__hv{len(placeholders) + 1}__"
                placeholders.append((key, ":" + nm))
                findings.append(finding(c, "abap_session", name=nm, param=":" + nm))
                col.replace(exp.column(key))
    selects = list(tree.find_all(exp.Select))
    # IS INITIAL
    for fn in list(tree.find_all(exp.Anonymous)):
        if fn.name.lower() == "__abap_initial" and fn.expressions:
            col = fn.expressions[0]
            neg = isinstance(fn.parent, exp.Not)
            sel = fn.find_ancestor(exp.Select)
            f = _col_type(col, sel, ddic) if isinstance(col, exp.Column) and sel is not None else None
            if f and f["type"]:
                val = initial_value(f["type"], f["len"])
                findings.append(finding(c, "abap_initial", col=col.sql("postgres"), neg="NOT " if neg else "",
                                        typ=f["type"] + (f"({f['len']})" if f["len"] else ""), val=val.sql("postgres")))
            else:
                val = exp.Literal.string("")
                findings.append(finding(c, "abap_initial_guess", col=col.sql("postgres"), neg="NOT " if neg else ""))
            fn.replace(exp.EQ(this=col.copy(), expression=val))
    # ranges
    for fn in list(tree.find_all(exp.Anonymous)):
        if fn.name.lower() == "__abap_range" and len(fn.expressions) == 2:
            col, name = fn.expressions[0], fn.expressions[1].name
            mm = re.fullmatch(r"__rng(\d+)__", name)
            if mm:
                name = info["ranges"][int(mm.group(1))][1]
            sel = fn.find_ancestor(exp.Select)
            if isinstance(col, exp.Column) and not col.table and sel is not None:
                col = _qualify(col, sel, ddic)
            findings.append(finding(c, "abap_range", col=col.sql("postgres"), rng=name))
            fn.replace(_range_predicate(col, name))
    # ABAP SQL functions
    abap_functions(tree, c, findings)
    for sel in selects:
        if sel.find_ancestor(exp.Select) is not None and sel.parent_select is not None:
            pass
    top = tree if isinstance(tree, exp.Select) else (tree.find(exp.Select) if isinstance(tree, (exp.Union, exp.Intersect, exp.Except)) else None)
    # FOR ALL ENTRIES
    if info.get("fae") and isinstance(tree, exp.Select):
        where = tree.args.get("where")
        cond = where.this.copy() if where is not None else exp.true()
        for cc in list(cond.find_all(exp.Column)):
            if not cc.table and cc.find_ancestor(exp.Select) is None:
                cc.replace(_qualify(cc, tree, ddic))
        sub = exp.select(exp.Literal.number(1)).from_(exp.Table(this=exp.to_identifier(info["fae"]), alias=exp.TableAlias(this=exp.to_identifier("__fae__")))).where(cond)
        tree.set("where", exp.Where(this=exp.Exists(this=sub)))
        tree.set("distinct", exp.Distinct())
        findings.append(finding(c, "abap_fae_guarded" if info["fae"] in info.get("guards", ()) else "abap_fae", itab=info["fae"]))
    # ORDER BY PRIMARY KEY
    if info.get("order_pk") and isinstance(tree, exp.Select):
        tabs = list(dict.fromkeys(_tables_of(tree).values()))
        keys = ddic.keys(tabs[0]) if len(tabs) == 1 else None
        if keys:
            tree.order_by(*[exp.column(k) for k in keys], copy=False)
            findings.append(finding(c, "abap_order_pk", cols=", ".join(keys)))
        else:
            findings.append(finding(c, "abap_order_pk_unknown", table=", ".join(tabs) or "?"))
    # SELECT SINGLE / UP TO n ROWS
    if isinstance(tree, exp.Select):
        if info.get("single"):
            tree.limit(1, copy=False)
            tabs = list(dict.fromkeys(_tables_of(tree).values()))
            keys = ddic.keys(tabs[0]) if len(tabs) == 1 else None
            if keys is None:
                findings.append(finding(c, "abap_single_nokey"))
            else:
                given = set()
                w = tree.args.get("where")
                if w is not None:
                    for eq in w.find_all(exp.EQ):
                        for side in (eq.this, eq.expression):
                            if isinstance(side, exp.Column):
                                given.add(side.name.lower())
                missing = [k for k in keys if k.lower() not in given]
                if missing and not tree.args.get("order"):
                    findings.append(finding(c, "abap_single", missing=", ".join(missing)))
                else:
                    findings.append(finding(c, "abap_single_ok"))
        elif info.get("upto"):
            n = info["upto"]
            tree.limit(exp.Literal.number(n) if str(n).isdigit() else exp.column(n), copy=False)
            if not tree.args.get("order"):
                findings.append(finding(c, "abap_upto", n=n if str(n).isdigit() else "n"))
        if info.get("offset"):
            o = info["offset"]
            tree.offset(exp.Literal.number(o) if str(o).isdigit() else exp.column(o), copy=False)
    # client handling
    client_rules(tree, info, c, ddic, client, findings, placeholders)
    # NULL from outer joins becomes the initial value in ABAP
    if info.get("kind") == "select" and isinstance(tree, exp.Select):
        outer = [j for j in tree.args.get("joins") or [] if (j.side or "").upper() in ("LEFT", "RIGHT", "FULL")]
        if outer:
            aliases = {(j.this.alias_or_name or "").lower() for j in outer}
            cols = [e.alias_or_name for e in tree.expressions if any((cc.table or "").lower() in aliases for cc in e.find_all(exp.Column))]
            if cols:
                findings.append(finding(c, "abap_null_initial", cols=", ".join(cols[:6])))
    if info.get("bw"):
        findings.append(finding(c, "abap_bw_names", tables=", ".join(bw_describe(n) for n in info["bw"][:6])))
    return tree


def bw_describe(name):
    """What a BW generated table is, from its name."""
    m = re.match(r"/(BIC|BI0)/([A-Z])(\w+)$", name.upper())
    if not m:
        return name
    ns, letter, rest = m.groups()
    what = {"P": "master data attributes", "Q": "time-dependent attributes", "T": "texts", "S": "SIDs", "X": "attribute SIDs",
            "Y": "time-dependent attribute SIDs", "H": "hierarchy", "M": "master data view", "F": "InfoCube fact table",
            "E": "InfoCube compressed facts", "D": "InfoCube dimension"}.get(letter)
    if letter == "A" and rest[-1:].isdigit():
        what = {"1": "aDSO inbound table", "2": "aDSO active data", "3": "aDSO change log", "6": "aDSO reference points",
                "7": "aDSO reporting view", "8": "aDSO external SAP HANA view"}.get(rest[-1], "aDSO table")
    elif letter == "A":
        what = "DSO active data"
    return f"{name} ({what})" if what else name


def client_rules(tree, info, c, ddic, client, findings, placeholders):
    mode = info.get("client_mode")
    if mode and mode[0] == "all":
        findings.append(finding(c, "abap_client_off", how="CLIENT SPECIFIED / USING ALL CLIENTS", what="every client", what_pt="todos os mandantes"))
        return
    value = None
    if mode and mode[0] == "using":
        v = mode[1].lstrip("@")
        value = exp.Literal.string(v.strip("'")) if v.startswith("'") or v.isdigit() else None
    if value is None and client:
        value = exp.Literal.string(client)
    unknown, added, param = [], [], []
    targets = []
    for sel in tree.find_all(exp.Select):
        for t in sel.find_all(exp.Table):
            if t.find_ancestor(exp.Select) is not sel:
                continue
            targets.append((sel, t))
    if isinstance(tree, (exp.Update, exp.Delete)):
        t = tree.this if isinstance(tree.this, exp.Table) else tree.find(exp.Table)
        if t is not None:
            targets.append((tree, t))
    for owner, t in targets:
        name = t.name
        if not name or name.startswith("__") or name.lower().startswith("cte_") or name.lower() in ("__fae__",):
            continue
        if name.lower() == info.get("fae") or name.lower() in {r[1] for r in info.get("ranges", [])} or name.lower().startswith("r_"):
            continue
        if any(name.lower() == x.lower() for x in info.get("itabs", ())) or name.lower() in ddic.views:
            continue
        if not ddic.table(name):
            if ddic and ddic.table(name) is None and name.lower() in ddic.tables:
                continue
            unknown.append(name)
            continue
        col = ddic.client_col(name)
        if not col:
            continue
        v = value
        if v is None:
            key = f"__hv{len(placeholders) + 1}__"
            placeholders.append((key, ":client"))
            v = exp.column(key)
            param.append(name)
        cond = exp.EQ(this=exp.Column(this=exp.to_identifier(col), table=_tref(t)), expression=v.copy())
        join = t.find_ancestor(exp.Join)
        if join is not None and join.find_ancestor(exp.Select) is owner:
            on = join.args.get("on")
            join.set("on", exp.and_(on.copy(), cond) if on is not None else cond)
        elif isinstance(owner, exp.Select):
            owner.where(cond, copy=False)
        else:
            w = owner.args.get("where")
            owner.set("where", exp.Where(this=exp.and_(w.this.copy(), cond) if w is not None else cond))
        added.append(cond.sql("postgres"))
    if added and not param:
        findings.append(finding(c, "abap_client_added", conds=", ".join(dict.fromkeys(added))))
    if param:
        findings.append(finding(c, "abap_client_param", tables=", ".join(dict.fromkeys(param))))
    if unknown:
        findings.append(finding(c, "abap_client", tables=", ".join(dict.fromkeys(unknown))))


def _dats_to_date(e):
    return exp.StrToDate(this=e, format=exp.Literal.string("%Y%m%d"))


def abap_functions(tree, c, findings):
    """ABAP SQL / CDS built-in functions -> standard expressions."""
    # the postgres reader turns div(a, b) into CAST(a DIV b AS DECIMAL): ABAP div truncates toward zero
    for cast in list(tree.find_all(exp.Cast)):
        if isinstance(cast.this, exp.IntDiv) and cast.to.this == exp.DataType.Type.DECIMAL and not cast.to.expressions:
            x, y = cast.this.this.copy(), cast.this.expression.copy()
            new = exp.Mul(this=exp.Mul(this=exp.Sign(this=x.copy()), expression=exp.Sign(this=y.copy())),
                          expression=exp.Paren(this=exp.IntDiv(this=exp.Abs(this=x), expression=exp.Abs(this=y))))
            if cast is tree:
                tree = new
            else:
                cast.replace(new)
    for fn in list(tree.find_all(exp.Anonymous, exp.Length, exp.Concat, exp.Round, exp.Mod)):
        if fn.parent is None and fn is not tree:
            continue
        if isinstance(fn, exp.Length):
            if not isinstance(fn.this, exp.Trim):
                fn.set("this", exp.Trim(this=fn.this.copy(), position="TRAILING"))
                findings.append(finding(c, "abap_length"))
            continue
        if isinstance(fn, exp.Concat):
            args = fn.expressions
            if len(args) == 2:
                fn.replace(exp.DPipe(this=args[0].copy(), expression=args[1].copy()))
            continue
        if not isinstance(fn, exp.Anonymous):
            continue
        n, a = fn.name.lower(), fn.expressions
        new = None
        if n == "div" and len(a) == 2:
            x, y = a[0].copy(), a[1].copy()
            new = exp.Mul(this=exp.Mul(this=exp.Sign(this=x.copy()), expression=exp.Sign(this=y.copy())),
                          expression=exp.IntDiv(this=exp.Abs(this=x), expression=exp.Abs(this=y)))
        elif n == "division" and len(a) == 3:
            new = exp.Round(this=exp.Div(this=exp.Cast(this=a[0].copy(), to=exp.DataType.build("DECIMAL(31, 10)")), expression=a[1].copy()),
                            decimals=a[2].copy())
            findings.append(finding(c, "abap_division", a=a[0].sql("postgres"), b=a[1].sql("postgres"), d=a[2].sql("postgres")))
            fn.replace(new)
            continue
        elif n == "concat_with_space" and len(a) == 3:
            new = exp.DPipe(this=exp.DPipe(this=a[0].copy(), expression=exp.Anonymous(this="REPEAT", expressions=[exp.Literal.string(" "), a[2].copy()])),
                            expression=a[1].copy())
        elif n == "dats_days_between" and len(a) == 2:
            new = exp.DateDiff(this=_dats_to_date(a[1].copy()), expression=_dats_to_date(a[0].copy()), unit=exp.var("DAY"))
        elif n == "dats_add_days" and len(a) >= 2:
            new = exp.TimeToStr(this=exp.DateAdd(this=_dats_to_date(a[0].copy()), expression=a[1].copy(), unit=exp.var("DAY")), format=exp.Literal.string("%Y%m%d"))
        elif n == "dats_add_months" and len(a) >= 2:
            new = exp.TimeToStr(this=exp.AddMonths(this=_dats_to_date(a[0].copy()), expression=a[1].copy()), format=exp.Literal.string("%Y%m%d"))
        elif n == "dats_is_valid" and len(a) == 1:
            new = None  # no portable equivalent: left for the unknown-function check
        elif n == "instr" and len(a) == 2:
            new = exp.StrPosition(this=a[0].copy(), substr=a[1].copy())
        elif n in ("ltrim", "rtrim") and len(a) == 2:
            new = exp.Trim(this=a[0].copy(), expression=a[1].copy(), position="LEADING" if n == "ltrim" else "TRAILING")
        elif n in ("currency_conversion", "unit_conversion", "fltp_to_dec", "get_numeric_value", "curr_to_decfloat_amount"):
            findings.append(finding(c, "abap_currency", name=n.upper()))
            continue
        elif n in ("tstmp_current_utctimestamp", "utcl_current"):
            new = exp.CurrentTimestamp()
        if new is not None:
            findings.append(finding(c, "abap_function", name=n.upper(), target=new.sql(c.dst)))
            fn.replace(new)


# ---------------------------------------------------------------- CDS views

CDS_DEFINE = re.compile(r"\bdefine\s+(root\s+)?(transient\s+)?(view\s+entity|view|table\s+function|abstract\s+entity|custom\s+entity|hierarchy)\s+([\w/]+)", re.I)


def split_cds(text):
    """Separate CDS definitions in one text. Returns [(line, source)] with annotations kept."""
    code = cds_comments(text)
    starts = []
    for m in re.finditer(r"\b(define|extend\s+view(?:\s+entity)?)\b", code, re.I):
        if re.match(r"define\s+(table|structure)\b", code[m.start():], re.I):
            continue
        # include the annotations right before
        k = m.start()
        while True:
            prev = code.rfind("\n", 0, k - 1)
            line = code[prev + 1:k].strip()
            if k > 0 and (line.startswith("@") or line.endswith(",") or line.startswith("}") or line.startswith("]") or line.startswith("'")) and not re.search(r"\}\s*$", code[:prev + 1].rstrip()[-1:] or ""):
                if line.startswith("@") or line.startswith("'") or line.startswith("]") or line.endswith(","):
                    k = prev + 1 if prev >= 0 else 0
                    if prev < 0:
                        break
                    continue
            break
        starts.append(k)
    out = []
    for i, a in enumerate(starts):
        b = starts[i + 1] if i + 1 < len(starts) else len(code)
        out.append((code.count("\n", 0, a) + 1, code[a:b].strip()))
    return out


def _split_top(s, sep=","):
    parts, cur, depth, q = [], "", 0, False
    for ch in s:
        if ch == "'":
            q = not q
        if not q:
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth -= 1
            if ch == sep and depth == 0:
                parts.append(cur)
                cur = ""
                continue
        cur += ch
    if cur.strip():
        parts.append(cur)
    return parts


def _find_top(s, pattern, start=0):
    """First match of pattern at parenthesis/brace depth 0 and outside quotes."""
    depth, q = 0, False
    rx = re.compile(pattern, re.I)
    i = start
    while i < len(s):
        ch = s[i]
        if ch == "'":
            q = not q
        elif not q:
            if depth == 0:
                m = rx.match(s, i)
                if m and (i == 0 or not (s[i].isalnum() or s[i] == "_") or not (s[i - 1].isalnum() or s[i - 1] == "_")):
                    return m
            if ch in "([":
                depth += 1
            elif ch in ")]":
                depth -= 1
        i += 1
    return None


def _brace_block(s, i):
    """s[i] == '{'. Returns end index (after the matching '}')."""
    depth, q = 0, False
    for k in range(i, len(s)):
        ch = s[k]
        if ch == "'":
            q = not q
        elif not q:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return k + 1
    return len(s)


class CdsView:
    def __init__(self):
        self.name = ""
        self.kind = "view"
        self.sqlview = None
        self.anns = []
        self.params = []
        self.branches = []   # each: {"distinct", "from", "assoc": {alias: {...}}, "elements": [...], "where", "group", "having", "op"}
        self.query = False
        self.cube = False
        self.base = None


def parse_cds(src):
    """One CDS definition -> CdsView (or None)."""
    text = src
    head_anns = []
    m = CDS_DEFINE.search(text)
    if not m:
        return None
    pre, body = text[:m.start()], text[m.start():]
    _, head_anns = strip_annotations(pre)
    v = CdsView()
    v.anns = head_anns
    v.name = m.group(4)
    kind = " ".join(m.group(3).lower().split())
    v.kind = ("transient " if m.group(2) else "") + kind
    for n, val in head_anns:
        if n.lower() == "abapcatalog.sqlviewname":
            v.sqlview = val.strip("'")
        if n.lower() == "analytics.query" and val.lower() == "true":
            v.query = True
        if n.lower() == "analytics.datacategory" and val.upper() in ("#CUBE", "#FACT"):
            v.cube = True
    if v.kind.startswith("transient") or re.search(r"provider\s+contract\s+analytical_query", body, re.I):
        v.query = True
    if kind in ("table function", "abstract entity", "custom entity", "hierarchy"):
        impl = re.search(r"implemented\s+by\s+method\s+([\w=>]+)", body, re.I)
        v.base = impl.group(1) if impl else None
        return v
    rest = text[m.end():]
    pm = re.match(r"\s*with\s+parameters\s+(.*?)\s+as\s+(select|projection)\b", rest, re.I | re.S)
    if pm:
        ptxt, _ = strip_annotations(pm.group(1))
        v.params = [re.match(r"\s*([\w]+)", p).group(1) for p in _split_top(ptxt) if re.match(r"\s*[\w]+", p)]
        rest = " as " + rest[pm.start(2):]
    rest = re.sub(r"\bprovider\s+contract\s+\w+", " ", rest, flags=re.I)
    # branches separated by UNION [ALL]
    pos, op = 0, None
    raw_branches = []
    while True:
        sm = re.compile(r"\s*(?:as\s+)?(select\s+(distinct\s+)?from|projection\s+on)\s+", re.I).match(rest, pos)
        if not sm:
            break
        brace = rest.find("{", sm.end())
        if brace < 0:
            break
        end = _brace_block(rest, brace)
        tail_m = re.compile(r"(.*?)(?=\bunion\b|\bexcept\b|\bintersect\b|$)", re.I | re.S).match(rest, end)
        tail = tail_m.group(1) if tail_m else ""
        raw_branches.append((op, sm.group(1).lower().startswith("projection"), bool(sm.group(2)), rest[sm.end():brace], rest[brace + 1:end - 1], tail))
        nxt = tail_m.end() if tail_m else len(rest)
        um = re.compile(r"\s*(union\s+all|union|except|intersect)\s+", re.I).match(rest, nxt)
        if not um:
            break
        op = " ".join(um.group(1).upper().split())
        pos = um.end()
    for op, proj, distinct, from_txt, elems_txt, tail in raw_branches:
        b = {"op": op, "projection": proj, "distinct": distinct, "assoc": {}, "elements": [], "where": None, "group": None, "having": None}
        ft, _ = strip_annotations(from_txt)
        # associations / compositions
        am = _find_top(ft, r"\b(association|composition)\b")
        if am:
            assoc_txt, ft = ft[am.start():], ft[:am.start()]
            for a in re.finditer(r"\b(association|composition)\s*(\[[^\]]*\])?\s*(?:of\s+(?:exact\s+one|many|one)\s+to\s+(?:exact\s+one|many|one)\s+)?(?:to|of)\s+([\w/]+)\s+as\s+(\w+)(?:\s+on\s+(.*?))?(?=\s+\b(?:association|composition)\b|$)",
                                 " ".join(assoc_txt.split()), re.I):
                card = a.group(2) or "[0..1]"
                many = bool(re.search(r"\*|\.\.\s*\d*[2-9]", card)) or a.group(1).lower() == "composition"
                b["assoc"][a.group(4).lower()] = {"alias": a.group(4), "target": a.group(3), "on": a.group(5), "card": card, "many": many}
        b["from"] = " ".join(ft.split())
        et, _ = cds_comments(elems_txt), None
        for part in _split_top(et):
            ptxt, anns = strip_annotations(part)
            ptxt = " ".join(ptxt.split())
            if not ptxt:
                continue
            key = bool(re.match(r"key\s+", ptxt, re.I))
            ptxt = re.sub(r"^key\s+", "", ptxt, flags=re.I)
            ptxt = re.sub(r"^virtual\s+", "", ptxt, flags=re.I)
            ptxt = re.sub(r"\s*:\s*(redirected\s+to.*|localized)$", "", ptxt, flags=re.I)
            am2 = _find_top(ptxt, r"\s+as\s+(\w+)\s*$")
            alias = am2.group(1) if am2 else None
            expr_ = ptxt[:am2.start()] if am2 else ptxt
            b["elements"].append({"expr": expr_.strip(), "alias": alias, "key": key, "anns": anns})
        t2, _ = strip_annotations(tail)
        t2 = " ".join(t2.split())
        for kw, nxt in (("where", r"group\s+by|having|$"), ("group by", r"having|$"), ("having", r"$")):
            mm = re.search(r"\b" + kw.replace(" ", r"\s+") + r"\b(.*?)(?=\b(?:" + nxt + r"))", t2, re.I)
            if mm:
                b[kw.split()[0]] = mm.group(1).strip()
        v.branches.append(b)
    return v


def _ann(anns, name):
    for n, val in anns:
        if n.lower() == name.lower():
            return val
    return None


def _elem_name(e):
    if e["alias"]:
        return e["alias"]
    m = re.match(r"^[\w$]+(?:\.[\w/]+)*$", e["expr"])
    return e["expr"].split(".")[-1] if m else None


def cds_to_sql(v, views, c, findings, client):
    """A parsed CDS view -> SELECT text (ABAP-like syntax, handled by normalize_sql afterwards)."""
    parts = []
    params = set(p.lower() for p in v.params)
    for b in v.branches:
        assoc = b["assoc"]
        used, joins, exposed = [], [], []
        proj = {(_elem_name(e) or "").lower(): e["expr"] for e in b["elements"]}

        def path(expr):
            # _assoc[filter].field  /  _a._b.field
            def sub(m):
                chain = m.group(0)
                segs = re.findall(r"(_\w+)(\[[^\]]*\])?\.", chain)
                field = chain.split(".")[-1]
                prev_alias = None
                for name, flt in segs:
                    a = assoc.get(name.lower())
                    if not a:
                        tv = views.get((prev_alias or "").lower())
                        findings.append(finding(c, "abap_path", path=chain))
                        return chain
                    key = (name.lower(), flt or "")
                    alias = name + ("_f%d" % (len(used) + 1) if flt else "")
                    if key not in [u[0] for u in used]:
                        on = a["on"] or "1 = 1"
                        on = re.sub(r"\$projection\.(\w+)", lambda mm: proj.get(mm.group(1).lower(), mm.group(1)), on, flags=re.I)
                        on = re.sub(r"\b" + re.escape(a["alias"]) + r"\.", alias + ".", on)
                        cond = on
                        if flt:
                            f = flt.strip("[]")
                            f = re.sub(r"^\s*\d+\s*:\s*", "", f)
                            inner = bool(re.search(r"\binner\b", f, re.I))
                            f = re.sub(r"\b(inner|left\s+outer)\b\s*(where)?", "", f, flags=re.I).strip()
                            if f:
                                f = re.sub(r"(?<![\w.$])([A-Za-z_]\w*)(?=\s*(=|<>|<=|>=|<|>|\bis\b|\blike\b|\bbetween\b|\bin\b))", alias + r".\1", f, flags=re.I)
                                f = _session(f, client)
                                cond = f"({on}) AND {f}"
                        used.append((key, alias))
                        joins.append(f"LEFT OUTER JOIN {a['target']} AS {alias} ON {cond}")
                        findings.append(finding(c, "cds_assoc", assoc=a["alias"], where=v.name, target=a["target"]))
                        if a["many"]:
                            findings.append(finding(c, "cds_assoc_many", assoc=a["alias"], card=a["card"]))
                    else:
                        alias = dict(used)[key]
                    prev_alias = alias
                return f"{prev_alias}.{field}"
            return re.sub(r"(?<![\w.$])(_\w+(?:\[[^\]]*\])?\.)+[\w/]+", sub, expr)

        cols = []
        for e in b["elements"]:
            ex = e["expr"]
            if re.fullmatch(r"_\w+", ex) and ex.lower() in assoc:
                exposed.append(ex)
                continue
            ex = path(ex)
            ex = re.sub(r"\$parameters\.(\w+)", r"@\1", ex, flags=re.I)
            ex = re.sub(r"(?<![\w:]):(\w+)", lambda mm: "@" + mm.group(1) if mm.group(1).lower() in params else mm.group(0), ex)
            ex = _session(ex, client)
            name = _elem_name(e)
            cols.append(ex + (f" AS {e['alias']}" if e["alias"] else ""))
        where = b["where"]
        if where:
            where = _session(path(re.sub(r"\$parameters\.(\w+)", r"@\1", where, flags=re.I)), client)
            where = re.sub(r"(?<![\w:]):(\w+)", lambda mm: "@" + mm.group(1) if mm.group(1).lower() in params else mm.group(0), where)
        frm = _call_params(b["from"], c, findings)
        sql = f"SELECT {'DISTINCT ' if b['distinct'] else ''}{', '.join(cols)} FROM {frm}"
        if joins:
            sql += " " + " ".join(joins)
        if where:
            sql += f" WHERE {where}"
        if b["group"]:
            sql += f" GROUP BY {b['group']}"
        if b["having"]:
            sql += f" HAVING {path(b['having'])}"
        parts.append(((b["op"] + " ") if b["op"] else "") + sql)
        if exposed:
            findings.append(finding(c, "cds_exposed", names=", ".join(exposed)))
    if v.params:
        findings.append(finding(c, "cds_params", params=", ".join(":" + p for p in v.params)))
    return " ".join(parts)


def _call_params(frm, c, findings):
    """view( p: value, ... ) in a FROM: SQL views take no parameters."""
    def sub(m):
        findings.append(finding(c, "cds_call_params", view=m.group(1), args=" ".join(m.group(2).split())))
        return m.group(1)
    return re.sub(r"([\w/]+)\s*\(\s*(\w+\s*:[^)]*)\)", sub, frm)


def _session(ex, client):
    ex = re.sub(r"\$session\.system_date", "sy-datum", ex, flags=re.I)
    ex = re.sub(r"\$session\.client", "sy-mandt", ex, flags=re.I)
    ex = re.sub(r"\$session\.system_language", "sy-langu", ex, flags=re.I)
    ex = re.sub(r"\$session\.user_date", "sy-datlo", ex, flags=re.I)
    ex = re.sub(r"\$session\.user_timezone", "sy-zonlo", ex, flags=re.I)
    ex = re.sub(r"\$session\.user", "sy-uname", ex, flags=re.I)
    return ex


AGG = {"#SUM": "SUM", "#MAX": "MAX", "#MIN": "MIN", "#AVG": "AVG", "#COUNT": "COUNT", "#COUNT_DISTINCT": "COUNT_DISTINCT"}


def cds_query_sql(v, cdsviews, c, findings):
    """Analytical query (classic @Analytics.query or transient view entity): GROUP BY the drill-down."""
    b = v.branches[0]
    src = b["from"].split()[0] if b["from"] else ""
    cube = cdsviews.get(src.lower())
    cube_aggs = {}
    if cube and cube.branches:
        for e in cube.branches[0]["elements"]:
            ag = _ann(e["anns"], "Aggregation.default") or _ann(e["anns"], "DefaultAggregation")
            if ag:
                cube_aggs[(_elem_name(e) or "").lower()] = ag.upper()
    dims, measures, formulas, free, guess, manual = [], [], [], [], [], []
    alias_of = {}
    for e in b["elements"]:
        name = _elem_name(e) or e["expr"]
        ag = (_ann(e["anns"], "Aggregation.default") or _ann(e["anns"], "DefaultAggregation") or "").upper()
        base = e["expr"].split(".")[-1].lower()
        if not ag and base in cube_aggs and re.fullmatch(r"[\w.]+", e["expr"]):
            ag = cube_aggs[base]
        axis = (_ann(e["anns"], "AnalyticsDetails.query.axis") or "").upper()
        if any(n.lower().startswith("analyticsdetails.exceptionaggregation") for n, _ in e["anns"]):
            manual.append(f"exception aggregation on {name}")
        if any(n.lower() in ("analyticsdetails.query.displayhierarchy", "analyticsdetails.query.hierarchybinding") or n.lower().startswith("analyticsdetails.query.hierarchy") for n, _ in e["anns"]):
            manual.append(f"hierarchy on {name}")
        if ag == "#FORMULA":
            formulas.append((name, e["expr"]))
        elif ag in AGG:
            measures.append((name, AGG[ag], e["expr"]))
        elif ag == "#NONE" or not ag:
            if axis == "#FREE":
                free.append(name)
            else:
                dims.append((name, e["expr"]))
                if not cube and re.search(r"(amount|quantity|qty|value|revenue|sales|cost|netwr|menge|betrag)", name, re.I) and not cube_aggs:
                    guess.append(name)
        alias_of[name.lower()] = name
    for n, val in v.anns:
        if n.lower().startswith("analyticsdetails.query.totals") or n.lower().startswith("analyticsdetails.query.resultvaluessource"):
            manual.append("result rows (totals)")
    agg_expr = {}
    cols = []
    for name, ex in dims:
        cols.append(f"{ex} AS {name}")
    for name, fnm, ex in measures:
        e2 = f"COUNT(DISTINCT {ex})" if fnm == "COUNT_DISTINCT" else f"{fnm}({ex})"
        agg_expr[name.lower()] = e2
        cols.append(f"{e2} AS {name}")
    for name, ex in formulas:
        def sub(m):
            n = m.group(1).lower()
            if n in agg_expr:
                return "(" + agg_expr[n] + ")"
            if n in cube_aggs and cube_aggs[n] in AGG:
                f_ = AGG[cube_aggs[n]]
                return f"(COUNT(DISTINCT {m.group(1)}))" if f_ == "COUNT_DISTINCT" else f"({f_}({m.group(1)}))"
            return m.group(0)
        e2 = re.sub(r"(?<![\w.])([A-Za-z_]\w*)(?![\w(])", sub, re.sub(r"\$projection\.", "", ex, flags=re.I))
        agg_expr[name.lower()] = e2
        cols.append(f"{e2} AS {name}")
    where = b["where"]
    sql = f"SELECT {', '.join(cols)} FROM {_call_params(b['from'], c, findings)}"
    if where:
        sql += f" WHERE {_session(re.sub(r'[$]parameters[.](\\w+)', r'@\\1', where, flags=re.I), None)}"
    if dims and (measures or formulas):
        sql += " GROUP BY " + ", ".join(ex for _, ex in dims)
    findings.append(finding(c, "cds_query", name=v.name, dims=", ".join(n for n, _ in dims) or "-",
                            aggs=", ".join(f"{f}({n})" for n, f, _ in measures) + (", " if measures and formulas else "") + ", ".join(n for n, _ in formulas)))
    if free:
        findings.append(finding(c, "cds_query_free", names=", ".join(free)))
    if guess and not measures and not formulas:
        findings.append(finding(c, "cds_query_measure", names=", ".join(guess)))
    for mtxt in dict.fromkeys(manual):
        findings.append(finding(c, "cds_query_manual", what=mtxt))
    if v.params:
        findings.append(finding(c, "cds_params", params=", ".join(":" + p for p in v.params)))
    return sql


# ---------------------------------------------------------------- AMDP (SQLScript)

AMDP = re.compile(r"\bMETHOD\s+([\w~]+)\s+BY\s+DATABASE\s+(PROCEDURE|FUNCTION|GRAPH\s+WORKSPACE)\s+FOR\s+HDB\s+LANGUAGE\s+(SQLSCRIPT|GRAPH|LLANG)(.*?)\.\s*(.*?)\bENDMETHOD\s*\.", re.I | re.S)


def hana_functions(tree, c, findings, client, placeholders):
    for fn in list(tree.find_all(exp.Anonymous)):
        n, a = fn.name.lower(), fn.expressions
        new = None
        if n == "add_days" and len(a) == 2:
            new = exp.DateAdd(this=a[0].copy(), expression=a[1].copy(), unit=exp.var("DAY"))
        elif n == "add_months" and len(a) == 2:
            new = exp.AddMonths(this=a[0].copy(), expression=a[1].copy())
        elif n == "add_years" and len(a) == 2:
            new = exp.AddMonths(this=a[0].copy(), expression=exp.Mul(this=a[1].copy(), expression=exp.Literal.number(12)))
        elif n == "days_between" and len(a) == 2:
            new = exp.DateDiff(this=a[1].copy(), expression=a[0].copy(), unit=exp.var("DAY"))
        elif n == "ifnull" and len(a) == 2:
            new = exp.Coalesce(this=a[0].copy(), expressions=[a[1].copy()])
        elif n == "ndiv0" and len(a) == 2:
            new = exp.Case(ifs=[exp.If(this=exp.EQ(this=a[1].copy(), expression=exp.Literal.number(0)), true=exp.Literal.number(0))],
                           default=exp.Div(this=a[0].copy(), expression=a[1].copy()))
        elif n in ("to_integer", "to_int") and len(a) == 1:
            new = exp.Cast(this=a[0].copy(), to=exp.DataType.build("INT"))
        elif n == "to_bigint" and len(a) == 1:
            new = exp.Cast(this=a[0].copy(), to=exp.DataType.build("BIGINT"))
        elif n == "to_double" and len(a) == 1:
            new = exp.Cast(this=a[0].copy(), to=exp.DataType.build("DOUBLE PRECISION"))
        elif n in ("to_nvarchar", "to_varchar") and len(a) == 1:
            new = exp.Cast(this=a[0].copy(), to=exp.DataType.build("VARCHAR"))
        elif n in ("to_nvarchar", "to_varchar") and len(a) == 2:
            fmt = a[1].name if isinstance(a[1], exp.Literal) else None
            py = _hana_fmt(fmt) if fmt else None
            if py:
                new = exp.TimeToStr(this=a[0].copy(), format=exp.Literal.string(py))
        elif n == "to_decimal" and a:
            p = a[1].sql() if len(a) > 1 else "34"
            s = a[2].sql() if len(a) > 2 else "0"
            new = exp.Cast(this=a[0].copy(), to=exp.DataType.build(f"DECIMAL({p}, {s})"))
        elif n == "to_dats" and len(a) == 1:
            new = exp.TimeToStr(this=a[0].copy(), format=exp.Literal.string("%Y%m%d"))
        elif n == "locate" and len(a) == 2:
            new = exp.StrPosition(this=a[0].copy(), substr=a[1].copy())
        elif n == "session_context" and a and isinstance(a[0], exp.Literal) and a[0].name.upper() == "CLIENT":
            if client:
                new = exp.Literal.string(client)
            else:
                key = f"__hv{len(placeholders) + 1}__"
                placeholders.append((key, ":client"))
                findings.append(finding(c, "abap_session", name="SESSION_CONTEXT('CLIENT')", param=":client"))
                fn.replace(exp.column(key))
                continue
        elif n == "map" and len(a) >= 3:
            ifs = [exp.If(this=exp.EQ(this=a[0].copy(), expression=a[k].copy()), true=a[k + 1].copy()) for k in range(1, len(a) - 1, 2)]
            new = exp.Case(ifs=ifs, default=a[-1].copy() if len(a) % 2 == 0 else None)
        if new is not None:
            findings.append(finding(c, "amdp_function", name=n.upper(), target=new.sql(c.dst)))
            fn.replace(new)
    if isinstance(tree, exp.Expression) and c.dst:
        for d in tree.find_all(exp.Div):
            findings.append(finding(c, "amdp_div", expr=d.sql("postgres")[:60]))
            break


def _hana_fmt(f):
    m = {"YYYYMMDD": "%Y%m%d", "YYYY-MM-DD": "%Y-%m-%d", "YYYYMM": "%Y%m", "YYYY": "%Y", "HH24MISS": "%H%M%S"}
    return m.get(f.upper())


def amdp_statements(name, body):
    """SQLScript body -> [(kind, var, sql)]"""
    out = []
    from shiftproof import split_statements
    for line, st in split_statements(body, "postgres"):
        st = st.strip()
        m = re.match(r"(\w+)\s*=\s*(SELECT\b.*|\(\s*SELECT\b.*|WITH\b.*)$", st, re.I | re.S)
        if m:
            out.append(("assign", m.group(1), m.group(2)))
            continue
        m = re.match(r"RETURN\s+(SELECT\b.*|WITH\b.*)$", st, re.I | re.S)
        if m:
            out.append(("return", "result", m.group(1)))
            continue
        m = re.match(r"(INSERT|UPDATE|DELETE|MERGE|UPSERT|REPLACE|TRUNCATE)\b", st, re.I)
        if m and m.group(1).upper() in ("INSERT", "UPDATE", "DELETE", "MERGE"):
            out.append(("dml", None, st))
            continue
        kw = (re.match(r"\s*([A-Za-z_]+)", st) or [None, "?"])[1].upper()
        out.append(("logic", kw, st))
    return out


# ---------------------------------------------------------------- internal tables and BW routines

class Untranslatable(Exception):
    pass


ITAB_OPS = {"=": exp.EQ, "<>": exp.NEQ, "<": exp.LT, ">": exp.GT, "<=": exp.LTE, ">=": exp.GTE}
ITAB_WORDOPS = {"EQ": "=", "NE": "<>", "LT": "<", "GT": ">", "LE": "<=", "GE": ">="}


class RowCtx:
    """What names mean inside a loop body or a routine: row fields, lookups, locals."""

    def __init__(self, row_names, table, c):
        self.row = {r.lower() for r in row_names}
        self.table = table
        self.c = c
        self.state = {}          # field -> current SQL expression
        self.lookups = {}        # work area name -> (itab, cond builder)
        self.subrc = None        # SQL boolean for sy-subrc = 0
        self.findings = []
        self.alias = "t"

    def field(self, name):
        n = name.lower()
        if n in self.state:
            return self.state[n].copy()
        return _col(name, self.alias)


def _col(name, table=None):
    """A column; SAP namespace names (/BIC/X) are quoted as they are stored, in upper case."""
    ident = exp.to_identifier(name.upper(), quoted=True) if "/" in name else exp.to_identifier(name)
    return exp.Column(this=ident, table=exp.to_identifier(table) if table else None)


def _abap_value(tok, ctx):
    """One ABAP operand -> SQL expression."""
    t = tok.strip()
    if re.fullmatch(r"'(?:[^']|'')*'|`(?:[^`]|``)*`", t):
        v = t[1:-1].replace("''", "'") if t[0] == "'" else t[1:-1].replace("``", "`")
        return exp.Literal.string(v)
    if re.fullmatch(r"-?\d+", t):
        return exp.Literal.number(t)
    low = t.lower()
    if low in SPECIAL:
        return exp.Literal.string(SPECIAL[low].strip("'"))
    if low == "sy-datum":
        return exp.TimeToStr(this=exp.CurrentDate(), format=exp.Literal.string("%Y%m%d"))
    # offset/length: f+3(2), f(4), f+2
    m = re.fullmatch(r"(.+?)(?:\+(\d+))?(?:\((\d+)\))?", t)
    base, off, ln = (m.group(1), m.group(2), m.group(3)) if m else (t, None, None)
    if (off or ln) and re.fullmatch(r"[\w<>-]+", base):
        inner = _abap_value(base, ctx)
        args = dict(this=inner, start=exp.Literal.number(int(off or 0) + 1))
        if ln:
            args["length"] = exp.Literal.number(ln)
        return exp.Substring(**args)
    m = re.fullmatch(r"(<[\w]+>|[\w]+)-([\w/]+)", t)
    if m:
        owner, comp = m.group(1).lower(), m.group(2)
        if owner in ctx.row:
            return ctx.field(comp)
        if owner in ctx.lookups:
            itab, cond = ctx.lookups[owner]
            q = exp.select(exp.Max(this=exp.column(comp, table="l"))).from_(exp.Table(this=exp.to_identifier(itab), alias=exp.TableAlias(this=exp.to_identifier("l")))).where(cond.copy())
            return exp.Subquery(this=q)
        raise Untranslatable(t)
    if re.fullmatch(r"[\w/]+", t) and low in ctx.state:
        return ctx.state[low].copy()
    raise Untranslatable(t)


def _abap_expr(text, ctx):
    """ABAP arithmetic / string expression (operands separated by spaces) -> SQL."""
    t = " ".join(text.split())
    fm = re.fullmatch(r"(strlen|to_upper|to_lower|condense|abs|ceil|floor)\(\s*(.*?)\s*\)", t, re.I)
    if fm:
        inner = _abap_expr(fm.group(2), ctx)
        n = fm.group(1).lower()
        return {"strlen": lambda x: exp.Length(this=exp.Trim(this=x, position="TRAILING")), "to_upper": lambda x: exp.Upper(this=x),
                "to_lower": lambda x: exp.Lower(this=x), "condense": lambda x: exp.Trim(this=x), "abs": lambda x: exp.Abs(this=x),
                "ceil": lambda x: exp.Ceil(this=x), "floor": lambda x: exp.Floor(this=x)}[n](inner)
    toks = re.findall(r"'(?:[^']|'')*'|`(?:[^`]|``)*`|\(|\)|&&|[^\s()]+(?:\([^)]*\))?", t)
    if not toks:
        raise Untranslatable(text)
    # precedence: * / before + - ; && lowest
    out = []
    for tk in toks:
        out.append(tk)
    def parse(tokens):
        # shunting-yard light
        prec = {"&&": 1, "+": 2, "-": 2, "*": 3, "/": 3}
        vals, ops = [], []

        def apply():
            op = ops.pop()
            b, a = vals.pop(), vals.pop()
            if op == "+":
                vals.append(exp.Add(this=a, expression=b))
            elif op == "-":
                vals.append(exp.Sub(this=a, expression=b))
            elif op == "*":
                vals.append(exp.Mul(this=a, expression=b))
            elif op == "/":
                vals.append(exp.Div(this=a, expression=b))
            elif op == "&&":
                vals.append(exp.DPipe(this=a, expression=b))
        i = 0
        while i < len(tokens):
            tk = tokens[i]
            if tk == "(":
                depth, j = 1, i + 1
                while j < len(tokens) and depth:
                    depth += {"(": 1, ")": -1}.get(tokens[j], 0)
                    j += 1
                vals.append(exp.paren(parse(tokens[i + 1:j - 1])))
                i = j
                continue
            if tk in prec:
                while ops and prec[ops[-1]] >= prec[tk]:
                    apply()
                ops.append(tk)
            elif tk.upper() in ("DIV", "MOD"):
                raise Untranslatable(tk)
            else:
                vals.append(_abap_value(tk, ctx))
            i += 1
        while ops:
            apply()
        if len(vals) != 1:
            raise Untranslatable(" ".join(tokens))
        return vals[0]
    return parse(out)


def _abap_cond(text, ctx):
    """ABAP logical expression -> SQL boolean."""
    t = " ".join(text.split())
    toks = re.findall(r"'(?:[^']|'')*'|`(?:[^`]|``)*`|\(|\)|[^\s()]+(?:\([^)]*\))?", t)

    def parse_or(i):
        left, i = parse_and(i)
        while i < len(toks) and toks[i].upper() == "OR":
            right, i = parse_and(i + 1)
            left = exp.or_(left, right)
        return left, i

    def parse_and(i):
        left, i = parse_not(i)
        while i < len(toks) and toks[i].upper() == "AND":
            right, i = parse_not(i + 1)
            left = exp.and_(left, right)
        return left, i

    def parse_not(i):
        if i < len(toks) and toks[i].upper() == "NOT":
            e, i = parse_not(i + 1)
            return exp.Not(this=e), i
        return parse_atom(i)

    def parse_atom(i):
        if toks[i] == "(":
            e, i = parse_or(i + 1)
            if i >= len(toks) or toks[i] != ")":
                raise Untranslatable(t)
            return exp.paren(e), i + 1
        if toks[i].lower() == "sy-subrc" and i + 2 < len(toks):
            op = ITAB_WORDOPS.get(toks[i + 1].upper(), toks[i + 1])
            if ctx.subrc is None:
                raise Untranslatable("sy-subrc")
            if op == "=" and toks[i + 2] == "0":
                return ctx.subrc.copy(), i + 3
            if op == "<>" and toks[i + 2] == "0":
                return exp.Not(this=ctx.subrc.copy()), i + 3
            raise Untranslatable("sy-subrc")
        a = _abap_value(toks[i], ctx)
        if i + 1 >= len(toks):
            raise Untranslatable(t)
        op = toks[i + 1].upper()
        if op == "IS":
            neg = i + 2 < len(toks) and toks[i + 2].upper() == "NOT"
            k = i + 3 if neg else i + 2
            if k < len(toks) and toks[k].upper() == "INITIAL":
                ctx.findings.append(("abap_initial_guess", {"col": toks[i], "neg": "NOT " if neg else ""}))
                e = exp.EQ(this=a, expression=exp.Literal.string(""))
                return (exp.Not(this=e) if neg else e), k + 1
            raise Untranslatable(t)
        if op == "BETWEEN":
            lo, hi = _abap_value(toks[i + 2], ctx), _abap_value(toks[i + 4], ctx)
            return exp.Between(this=a, low=lo, high=hi), i + 5
        if op in ("CP", "NP"):
            pat = _abap_value(toks[i + 2], ctx)
            if not isinstance(pat, exp.Literal):
                raise Untranslatable(t)
            raw = pat.name
            p = raw.replace("#", "##").replace("%", "#%").replace("_", "#_").replace("*", "%").replace("+", "_")
            e = exp.Like(this=exp.Upper(this=a), expression=exp.Literal.string(p.upper()))
            if p != raw.replace("*", "%").replace("+", "_"):
                e = exp.Escape(this=e, expression=exp.Literal.string("#"))
            ctx.findings.append(("itab_cp", {"expr": " ".join(toks[i:i + 3])}))
            return (exp.Not(this=e) if op == "NP" else e), i + 3
        op = ITAB_WORDOPS.get(op, op)
        if op in ITAB_OPS:
            b = _abap_value(toks[i + 2], ctx)
            return ITAB_OPS[op](this=a, expression=b), i + 3
        raise Untranslatable(t)

    e, i = parse_or(0)
    if i != len(toks):
        raise Untranslatable(t)
    return e


def _key_cond(keytxt, ctx):
    """WITH [TABLE] KEY k1 = v1 k2 = v2 -> l.k1 = v1 AND ..."""
    pairs = re.findall(r"([\w/]+)\s*=\s*('(?:[^']|'')*'|[^\s]+)", keytxt)
    if not pairs:
        raise Untranslatable(keytxt)
    cond = None
    for k, v in pairs:
        if k.upper() in ("BINARY", "SEARCH"):
            continue
        e = exp.EQ(this=exp.column(k, table="l"), expression=_abap_value(v, ctx))
        cond = e if cond is None else exp.and_(cond, e)
    return cond, [k for k, _ in pairs]


def translate_body(stmts, ctx, assign_target):
    """Statements of a loop body / routine -> ctx.state (field -> SQL). assign_target(name) returns the field
    name when the left side is a row field (or RESULT), else None."""
    i = 0
    guard_stack = []

    def guard():
        g = None
        for x in guard_stack:
            g = x if g is None else exp.and_(g, x)
        return g

    def assign(field, value):
        g = guard()
        if g is not None:
            value = exp.Case(ifs=[exp.If(this=g.copy(), true=value)], default=ctx.field(field))
        ctx.state[field.lower()] = value
        ctx.assigned.append(field)

    while i < len(stmts):
        s = " ".join(stmts[i].split())
        up = s.upper()
        m = re.match(r"READ\s+TABLE\s+([\w<>-]+)\s+(?:INTO\s+(?:DATA\s*\(\s*)?([\w<>-]+)\)?|ASSIGNING\s+(?:FIELD-SYMBOL\s*\(\s*)?(<[\w]+>)\)?|TRANSPORTING\s+NO\s+FIELDS)\s+WITH\s+(?:TABLE\s+)?KEY\s+(.*?)(\s+BINARY\s+SEARCH)?$", s, re.I)
        if m:
            itab, wa = m.group(1).lower(), (m.group(2) or m.group(3) or "").lower()
            cond, keys = _key_cond(m.group(4), ctx)
            if guard_stack:
                raise Untranslatable("READ TABLE inside IF")
            if wa:
                ctx.lookups[wa] = (itab, cond)
            sub = exp.select(exp.Literal.number(1)).from_(exp.Table(this=exp.to_identifier(itab), alias=exp.TableAlias(this=exp.to_identifier("l")))).where(cond.copy())
            ctx.subrc = exp.Exists(this=sub)
            ctx.findings.append(("itab_lookup", {"name": itab, "key": ", ".join(keys)}))
            ctx.used_tables.add(itab)
            i += 1
            continue
        m = re.match(r"IF\s+(.*)$", s, re.I)
        if m:
            guard_stack.append(_abap_cond(m.group(1), ctx))
            i += 1
            continue
        if up == "ELSE":
            if not guard_stack:
                raise Untranslatable("ELSE")
            guard_stack[-1] = exp.Not(this=exp.paren(guard_stack[-1]))
            i += 1
            continue
        m = re.match(r"ELSEIF\s+(.*)$", s, re.I)
        if m:
            raise Untranslatable("ELSEIF")
        if up == "ENDIF":
            if not guard_stack:
                raise Untranslatable("ENDIF")
            guard_stack.pop()
            i += 1
            continue
        m = re.match(r"CLEAR\s+([\w<>-]+)$", s, re.I)
        if m:
            f = assign_target(m.group(1))
            if not f:
                raise Untranslatable(s)
            assign(f, exp.Literal.string(""))
            ctx.findings.append(("abap_initial_guess", {"col": m.group(1), "neg": ""}))
            i += 1
            continue
        m = re.match(r"CONCATENATE\s+(.*?)\s+INTO\s+([\w<>-]+)(?:\s+SEPARATED\s+BY\s+('(?:[^']|'')*'|\S+))?(\s+RESPECTING\s+BLANKS)?$", s, re.I)
        if m:
            f = assign_target(m.group(2))
            if not f:
                raise Untranslatable(s)
            parts = re.findall(r"'(?:[^']|'')*'|`(?:[^`]|``)*`|\S+", m.group(1))
            sep = _abap_value(m.group(3), ctx) if m.group(3) else None
            val = None
            for p in parts:
                v = _abap_value(p, ctx)
                if not m.group(4) and not (isinstance(v, exp.Literal) and p.startswith("`")):
                    v = exp.Trim(this=v, position="TRAILING")
                val = v if val is None else (exp.DPipe(this=exp.DPipe(this=val, expression=sep.copy()), expression=v) if sep is not None else exp.DPipe(this=val, expression=v))
            ctx.findings.append(("itab_concat", {}))
            assign(f, val)
            i += 1
            continue
        m = re.match(r"([\w<>-]+)\s*=\s*(.+)$", s, re.I)
        if m and not re.match(r"(MODIFY|APPEND|INSERT)\b", up):
            f = assign_target(m.group(1))
            if not f:
                raise Untranslatable(s)
            val = _abap_expr(m.group(2), ctx)
            if val.find(exp.Div, exp.Mul) is not None or isinstance(val, (exp.Div, exp.Mul)):
                ctx.findings.append(("itab_round", {"field": m.group(1), "expr": m.group(2)}))
            assign(f, val)
            i += 1
            continue
        m = re.match(r"MODIFY\s+([\w<>-]+)\s+FROM\s+([\w<>-]+)(\s+TRANSPORTING\s+.*)?$", s, re.I)
        if m and m.group(1).lower() == (ctx.table or "").lower():
            i += 1
            continue
        raise Untranslatable(s)
    if guard_stack:
        raise Untranslatable("IF without ENDIF")


def translate_loop(header, body, c):
    """LOOP AT itab ASSIGNING <x> | INTO wa [WHERE cond]. ... ENDLOOP -> (UPDATE sql, findings, deps)."""
    m = re.match(r"LOOP\s+AT\s+([\w<>-]+)\s+(?:ASSIGNING\s+(?:FIELD-SYMBOL\s*\(\s*)?(<[\w]+>)\)?|INTO\s+(?:DATA\s*\(\s*)?([\w-]+)\)?|REFERENCE\s+INTO\s+(?:DATA\s*\(\s*)?([\w-]+)\)?)(?:\s+WHERE\s+(.*))?$", " ".join(header.split()), re.I)
    if not m:
        raise Untranslatable(header)
    table = m.group(1).lower()
    row = (m.group(2) or m.group(3) or m.group(4)).lower()
    if m.group(3):
        # INTO wa: changes count only if written back with MODIFY
        if not any(re.match(r"MODIFY\s+" + re.escape(table) + r"\s+FROM\s+" + re.escape(row), " ".join(x.split()), re.I) for x in body):
            raise Untranslatable("LOOP INTO without MODIFY")
    ctx = RowCtx([row], table, c)
    ctx.assigned, ctx.used_tables = [], set()
    ctx.alias = table
    where = _abap_cond(m.group(5), ctx) if m.group(5) else None

    def target(lhs):
        mm = re.fullmatch(r"(<[\w]+>|[\w]+)-([\w/]+)", lhs.strip(), re.I)
        if mm and mm.group(1).lower() == row:
            return mm.group(2)
        return None
    translate_body(body, ctx, target)
    fields = list(dict.fromkeys(ctx.assigned))
    if not fields:
        raise Untranslatable("loop sets no fields")
    upd = exp.Update(this=exp.Table(this=exp.to_identifier(table)),
                     expressions=[exp.EQ(this=_col(f), expression=ctx.state[f.lower()]) for f in fields])
    if where is not None:
        upd.set("where", exp.Where(this=where))
    return upd, ctx, fields


def translate_field_routine(name, body, c):
    """BW field routine: RESULT computed from SOURCE_FIELDS -> SELECT ..., expr AS result FROM source_fields."""
    ctx = RowCtx(["source_fields"], "source_fields", c)
    ctx.assigned, ctx.used_tables = [], set()
    ctx.alias = "source_fields"

    def target(lhs):
        return "result" if lhs.strip().lower() == "result" else None
    stmts = [s for s in body if not re.match(r"(DATA|CONSTANTS|FIELD-SYMBOLS|TYPES)\b", s.strip(), re.I)]
    translate_body(stmts, ctx, target)
    if "result" not in ctx.state:
        raise Untranslatable("no RESULT")
    q = exp.select(exp.Star(), exp.alias_(ctx.state["result"], "result")).from_("source_fields")
    return q, ctx


# ---------------------------------------------------------------- program extraction

def _blocks(stmts):
    """Group statements into routines (METHOD/FORM/FUNCTION/MODULE) for the report."""
    where, out = "program", []
    for line, s in stmts:
        m = re.match(r"(METHOD|FORM|FUNCTION|MODULE)\s+([\w~=>/-]+)", s, re.I)
        if m:
            where = f"{m.group(1).lower()} {m.group(2)}"
        out.append((line, s, where))
        if re.match(r"(ENDMETHOD|ENDFORM|ENDFUNCTION|ENDMODULE)\b", s, re.I):
            where = "program"
    return out


SQL_START = re.compile(r"^(SELECT|WITH|OPEN\s+CURSOR|UPDATE|INSERT|MODIFY|DELETE)(?![\w-])", re.I)


def is_db_statement(s, declared):
    """True when an UPDATE/INSERT/MODIFY/DELETE statement works on a database table, not an internal table."""
    flat = " ".join(s.split())
    if re.match(r"(SELECT|WITH|OPEN\s+CURSOR)\b", flat, re.I):
        return not re.match(r"WITH\s+(KEY|TABLE\s+KEY)\b", flat, re.I)
    if re.match(r"DELETE\s+ADJACENT\b", flat, re.I) or re.match(r"(INSERT|MODIFY|DELETE)\s+(TABLE|LINES)\b", flat, re.I):
        return False
    m = re.match(r"(UPDATE|INSERT|MODIFY|DELETE)\s+(?:FROM\s+|INTO\s+)?([\w/<>-]+)", flat, re.I)
    if not m:
        return False
    tgt = m.group(2).lower()
    if tgt in declared or tgt.startswith("<"):
        # INSERT wa INTO TABLE itab, MODIFY itab FROM wa, DELETE itab WHERE ...
        return False
    if re.match(r"INSERT\s+[\w<>-]+\s+INTO\s+(TABLE\s+)?[\w<>-]+", flat, re.I) and not re.match(r"INSERT\s+INTO\b", flat, re.I):
        return False
    if re.match(r"DELETE\s+[\w<>-]+\s+(WHERE|INDEX)\b", flat, re.I) and tgt not in declared and not re.match(r"DELETE\s+FROM\b", flat, re.I):
        # DELETE itab WHERE: internal unless it is a known database table form (DELETE FROM dbtab WHERE)
        return False
    return True


FILE_MARK = re.compile(r"^\*@@shiftproof-file[^\n]*$", re.M)


def extract(text, c, opts, ddic):
    """Everything SQL in an ABAP / CDS / AMDP input (several files are separated by a FILE_MARK line).
    Returns (raw items, batch notes)."""
    raw, notes, what = [], [], []
    # 1. Dictionary definitions in the input itself, for every file
    found_tables = []
    if re.search(r"\bdefine\s+(table|structure)\b", text, re.I):
        found_tables = parse_define_table(text, ddic)
    if "<DD03P>" in text or "<DD04V>" in text:
        load_context(text, ddic)
    ddic.resolve()
    for chunk in FILE_MARK.split(text):
        if not chunk.strip() or "<DD03P>" in chunk or "<DD04V>" in chunk or re.match(r"\s*TABNAME\b", chunk, re.I):
            continue
        _extract_one(chunk, c, opts, ddic, raw, notes, what)
    for kind, name in found_tables:
        if kind == "table":
            raw.append({"line": 1, "ddic_table": name, "name": name.lower(), "findings": [], "source_text": _define_src(text, name)})
    if found_tables:
        what.append(f"{len(found_tables)} Dictionary definition(s)")
    if not raw:
        notes.append(("abap_none", {}))
    elif what:
        notes.insert(0, ("abap_blocks", {"what": "; ".join(what), "what_pt": "; ".join(_pt(w) for w in what)}))
    return raw, notes


def _define_src(text, name):
    m = re.search(r"(?:@[^\n]*\n\s*)*\bdefine\s+(?:table|structure)\s+" + re.escape(name) + r"\s*\{.*?\}", text, re.I | re.S)
    return m.group(0) if m else ""


def _extract_one(text, c, opts, ddic, raw, notes, what):
    found_tables = re.search(r"\bdefine\s+(table|structure)\b", text, re.I)
    # 2. CDS views
    cds = []
    if CDS_DEFINE.search(cds_comments(text)) or re.search(r"\bextend\s+view\b", text, re.I):
        for line, src in split_cds(text):
            v = parse_cds(src)
            if v is None:
                em = re.match(r".*?\bextend\s+view(?:\s+entity)?\s+([\w/]+)\s+with\s+([\w/]+)?", " ".join(strip_annotations(src)[0].split()), re.I)
                if em:
                    notes.append(("cds_extend", {"name": em.group(2) or em.group(1), "base": em.group(1)}))
                continue
            cds.append((line, v))
        cdsviews = {v.name.lower(): v for _, v in cds}
        ddic.views |= set(cdsviews) | {v.sqlview.lower() for v in cdsviews.values() if v.sqlview}
        for line, v in cds:
            f = []
            if v.kind in ("table function", "abstract entity", "custom entity", "hierarchy"):
                if v.kind == "table function":
                    raw.append({"line": line, "proc": v.name, "kind": "procedure", "text": src_of(text, line),
                                "findings": [finding(c, "cds_table_function", name=v.name, impl=v.base or "?")]})
                continue
            if not v.branches:
                continue
            if v.query:
                body = cds_query_sql(v, cdsviews, c, f)
            else:
                body = cds_to_sql(v, cdsviews, c, f, opts.get("sap_client"))
            f.insert(0, finding(c, "cds_view", kind=v.kind, name=v.name, sqlview=f" (SQL view {v.sqlview})" if v.sqlview else "",
                                ann=" (analytical query)" if v.query else "", ann_pt=" (consulta analítica)" if v.query else ""))
            raw.append({"line": line, "abap": body, "name": v.name, "view": True, "findings": f, "params": v.params, "source_text": src_of_cds(text, v.name)})
        what.append(f"{len(cds)} CDS definition(s)")
    # 3. AMDP methods (removed from the ABAP text afterwards)
    amdp_spans = []
    for m in AMDP.finditer(text):
        amdp_spans.append((m.start(), m.end()))
        name = m.group(1).split("~")[-1].split("=>")[-1]
        line = text.count("\n", 0, m.start()) + 1
        body = m.group(5)
        offset_line = text.count("\n", 0, m.start(5)) + 1
        stmts = amdp_statements(name, body)
        logic, n = [], 0
        out_names = []
        names = {var.lower(): f"{name}_{var}".lower() for k, var, _ in stmts if k == "assign"}
        for k, var, sql in stmts:
            if k in ("assign", "return"):
                n += 1
                nm = names.get(var.lower(), f"{name}_{var}".lower()) if k == "assign" else name.lower()
                raw.append({"line": offset_line, "amdp": sql, "name": nm, "view": True, "findings": [], "tvars": names, "source_text": f"{var} = {sql}" if k == "assign" else f"RETURN {sql}"})
                out_names.append(nm)
            elif k == "dml":
                raw.append({"line": offset_line, "amdp": sql, "name": f"{name}_dml_{len(raw) + 1}", "view": False, "findings": [], "tvars": names, "source_text": sql})
            else:
                logic.append(var)
        f = [finding(c, "amdp", name=name, n=n, out=f": {', '.join(out_names[-1:])} is the result" if out_names else "",
                     out_pt=f": {', '.join(out_names[-1:])} é o resultado" if out_names else "")]
        if logic:
            kinds = ", ".join(f"{k} ×{v}" for k, v in sorted({x: logic.count(x) for x in logic}.items()))
            raw.append({"line": line, "proc": name, "kind": "procedure", "text": m.group(0),
                        "findings": [finding(c, "amdp_logic", name=name, kinds=kinds)]})
        notes.append(("__finding__", f[0]))
        what.append(f"AMDP {name}")
    abap_text = text
    for a, b in reversed(amdp_spans):
        abap_text = abap_text[:a] + re.sub(r"[^\n]", " ", abap_text[a:b]) + abap_text[b:]
    if cds:
        abap_text = ""  # a CDS source is not ABAP statements
    if found_tables and not re.search(r"\b(SELECT|LOOP|METHOD|FORM|REPORT)\b", re.sub(r"\bdefine\s+(table|structure).*?\}", " ", text, flags=re.I | re.S), re.I):
        abap_text = ""
    # 4. ABAP statements
    if abap_text.strip():
        code = abap_code(abap_text)
        stmts = split_abap(code)
        declared, ranges = declarations(stmts)
        blocks = _blocks(stmts)
        logic = {}
        auth = []
        i = 0
        n_sql = 0
        if_stack, sorts = [], []
        while i < len(blocks):
            line, s, where = blocks[i]
            flat = " ".join(s.split())
            up = flat.upper()
            mm = re.match(r"METHOD\s+(compute_[\w/]+|start_routine|end_routine|expert_routine)\b", flat, re.I)
            if mm and mm.group(1).lower().startswith("compute_"):
                # BW field routine: everything up to ENDMETHOD
                j = i + 1
                body = []
                while j < len(blocks) and not re.match(r"ENDMETHOD\b", blocks[j][1], re.I):
                    body.append(blocks[j][1])
                    j += 1
                try:
                    q, ctx = translate_field_routine(mm.group(1), body, c)
                    f = [finding(c, "itab_field_routine", name=mm.group(1))] + [finding(c, code, **kw) for code, kw in ctx.findings]
                    raw.append({"line": line, "sql_tree": q, "name": mm.group(1).lower(), "view": True, "findings": f,
                                "source_text": "\n".join(x.strip() + "." for x in [s] + body + ["ENDMETHOD"])})
                    n_sql += 1
                except Untranslatable:
                    for _, s2, w2 in blocks[i + 1:j]:
                        _count_logic(logic, s2, w2, blocks[i][0])
                i = j + 1
                continue
            if re.match(r"LOOP\s+AT\b", flat, re.I):
                # find ENDLOOP (nested loops make it logic)
                depth, j = 1, i + 1
                body = []
                while j < len(blocks) and depth:
                    t2 = blocks[j][1].strip().upper()
                    if t2.startswith("LOOP AT"):
                        depth += 1
                    elif t2.startswith("ENDLOOP"):
                        depth -= 1
                        if depth == 0:
                            break
                    body.append(blocks[j][1])
                    j += 1
                try:
                    upd, ctx, fields = translate_loop(flat, body, c)
                    tbl = upd.this.name
                    f = [finding(c, "itab_loop", name=tbl, fields=", ".join(fields))] + [finding(c, code, **kw) for code, kw in ctx.findings]
                    raw.append({"line": line, "sql_tree": upd, "name": f"{tbl}_loop_{line}", "view": False, "findings": f, "itab": tbl,
                                "source_text": "\n".join(x.strip() + "." for x in [s] + body + ["ENDLOOP"])})
                    n_sql += 1
                except Untranslatable:
                    for _, s2, w2 in blocks[i:j + 1]:
                        _count_logic(logic, s2, w2, line)
                i = j + 1
                continue
            dm = re.match(r"DELETE\s+([\w<>-]+)\s+WHERE\s+(.*)$", flat, re.I)
            if dm and not re.match(r"DELETE\s+FROM\b", flat, re.I) and (dm.group(1).lower() in declared or dm.group(1).lower().startswith("<")):
                tname = dm.group(1).lower()
                ctx = RowCtx([], tname, c)
                ctx.assigned, ctx.used_tables = [], set()
                ctx.alias = None
                try:
                    cond = _abap_cond_cols(dm.group(2), ctx)
                    d = exp.Delete(this=exp.Table(this=exp.to_identifier(tname)), where=exp.Where(this=cond))
                    f = [finding(c, "itab_delete", name=tname)] + [finding(c, code, **kw) for code, kw in ctx.findings]
                    raw.append({"line": line, "sql_tree": d, "name": f"{tname}_delete_{line}", "view": False, "findings": f, "itab": tname,
                                "source_text": s.strip() + "."})
                    n_sql += 1
                except Untranslatable:
                    _count_logic(logic, s, where, line)
                i += 1
                continue
            gm = re.match(r"IF\s+(?:NOT\s+([\w<>-]+)(?:\[\])?\s+IS\s+INITIAL|([\w<>-]+)(?:\[\])?\s+IS\s+NOT\s+INITIAL)$", flat, re.I)
            if gm and (gm.group(1) or gm.group(2)).lower() in declared:
                if_stack.append(("guard", (gm.group(1) or gm.group(2)).lower()))
                i += 1
                continue
            if re.match(r"IF\b", flat, re.I):
                if_stack.append(("logic", None))
            elif re.match(r"ENDIF\b", flat, re.I) and if_stack:
                if if_stack.pop()[0] == "guard":
                    i += 1
                    continue
            sm_ = re.match(r"SORT\s+([\w<>-]+)(?:\[\])?(\s+.*)?$", flat, re.I)
            if sm_ and sm_.group(1).lower() in declared and not (i + 1 < len(blocks) and re.match(r"DELETE\s+ADJACENT\b", blocks[i + 1][1], re.I)):
                sorts.append(sm_.group(1).lower())
                i += 1
                continue
            if SQL_START.match(flat) and is_db_statement(flat, declared):
                info = normalize_sql(flat, declared, ranges, ddic, opts)
                info["itabs"] = declared
                info["guards"] = {g for k, g in if_stack if k == "guard"}
                if info.get("loop"):
                    # SELECT ... ENDSELECT
                    j, inner = i + 1, 0
                    while j < len(blocks) and not re.match(r"ENDSELECT\b", blocks[j][1], re.I):
                        inner += 1
                        j += 1
                    if j < len(blocks):
                        info["notes"].append(("abap_select_loop", {"n": inner}))
                        for _, s2, w2 in blocks[i + 1:j]:
                            _count_logic(logic, s2, w2, line)
                        i = j
                raw.append({"line": line, "abap_info": info, "name": None, "findings": [], "source_text": s.strip() + "."})
                n_sql += 1
                i += 1
                continue
            if re.match(r"AUTHORITY-CHECK\b", flat, re.I):
                om = re.search(r"OBJECT\s+'([^']+)'", flat, re.I)
                auth.append(om.group(1) if om else "?")
            if not (DECL.match(flat) or STRUCTURE.match(flat) or re.match(r"(END\w+|ENDSELECT)\b", flat, re.I) or not flat):
                _count_logic(logic, s, where, line)
            i += 1
        if auth:
            notes.append(("abap_auth", {"objs": ", ".join(dict.fromkeys(auth))}))
        if sorts:
            notes.append(("abap_sort", {"names": ", ".join(dict.fromkeys(sorts))}))
        for where, info in logic.items():
            kinds = ", ".join(f"{k} ×{v}" for k, v in sorted(info["kinds"].items()))
            raw.append({"line": info["first"], "proc": where, "kind": "procedure", "text": "\n".join(info["text"]),
                        "findings": [finding(c, "abap_logic", kinds=kinds, lines=info["lines"], where=where)], "loc": info["lines"]})
        if n_sql or logic:
            what.append(f"{n_sql} ABAP SQL statement(s) and internal-table step(s)")


def _pt(w):
    return (w.replace("CDS definition(s)", "definição(ões) CDS").replace("ABAP SQL statement(s) and internal-table step(s)", "comando(s) ABAP SQL e passo(s) de tabela interna")
            .replace("Dictionary definition(s)", "definição(ões) do dicionário"))


def src_of_cds(text, name):
    for line, src in split_cds(text):
        if re.search(r"\b(?:view(?:\s+entity)?)\s+" + re.escape(name) + r"\b", src, re.I):
            return src
    return ""


def src_of(text, line):
    return "\n".join(text.split("\n")[line - 1:line + 40])


def _count_logic(logic, s, where, line):
    kw = (re.match(r"\s*([A-Za-z][\w-]*)", s) or [None, "?"])[1].upper()
    if re.match(r"[\w<>-]+\s*=", s.strip()):
        kw = "assignment"
    if kw in ("ENDIF", "ENDLOOP", "ENDDO", "ENDWHILE", "ENDCASE", "ELSE", "ENDTRY", "ENDSELECT", "ENDAT"):
        kw = None
    b = logic.setdefault(where, {"kinds": {}, "lines": 0, "first": line, "text": []})
    if kw:
        b["kinds"][kw] = b["kinds"].get(kw, 0) + 1
    b["lines"] += s.count("\n") + 1
    b["text"].append(s.strip() + ".")


def _abap_cond_cols(text, ctx):
    """Condition of DELETE itab WHERE: bare names are columns of the table."""
    class Cols(RowCtx):
        pass
    t = " ".join(text.split())
    # bare names -> columns: use a lookup ctx whose 'state' answers every bare field
    orig = _abap_value

    toks = re.findall(r"'(?:[^']|'')*'|`(?:[^`]|``)*`|\(|\)|[^\s()]+", t)
    words = {"AND", "OR", "NOT", "IS", "INITIAL", "BETWEEN", "CP", "NP", "EQ", "NE", "LT", "GT", "LE", "GE", "=", "<>", "<", ">", "<=", ">=", "(", ")", "IN"}
    if any(tk.upper() == "IN" for tk in toks):
        raise Untranslatable("IN range on internal table")
    for tk in toks:
        if tk.upper() not in words and re.fullmatch(r"[A-Za-z_/][\w/]*", tk) and tk.lower() not in SPECIAL:
            ctx.state[tk.lower()] = _col(tk)
    return _abap_cond(t, ctx)


# ---------------------------------------------------------------- the per-item conversion

def to_sql(item, c, opts, ddic, cdsviews=None):
    """An extracted item -> (postgres SQL text, findings, placeholders, name, flags)."""
    findings = list(item.get("findings") or [])
    placeholders = []
    name = item.get("name")
    if "ddic_table" in item:
        t = ddic.table(item["ddic_table"])
        cols, curr, numc, dats, unk, flt = [], [], [], [], [], []
        for f in t["fields"]:
            st = sql_type(f["type"], f["len"], f["dec"])
            if st is None:
                unk.append(f["name"])
                st = "VARCHAR(255)"
            if f["type"] == "CURR":
                curr.append(f["name"])
            if f["type"] in ("NUMC",):
                numc.append(f["name"])
            if f["type"] in ("DATS", "TIMS"):
                dats.append(f["name"])
            if f["type"].startswith(("D16", "D34", "DF", "DECFLOAT")):
                flt.append(f["name"])
            cols.append(f"{_ident(f['name'])} {st}" + (" NOT NULL" if f["key"] else ""))
        keys = [f["name"] for f in t["fields"] if f["key"]]
        if keys:
            cols.append(f"PRIMARY KEY ({', '.join(_ident(k) for k in keys)})")
        sql = f"CREATE TABLE {_ident(t['name'])} ({', '.join(cols)})"
        cc = ddic.client_col(t["name"])
        findings.append(finding(c, "ddic_table", name=t["name"], n=len(t["fields"]), key=", ".join(keys) or "-",
                                client=f"; client-dependent ({cc})" if cc else "", client_pt=f"; dependente de mandante ({cc})" if cc else ""))
        for code, cl in (("ddic_curr", curr), ("ddic_numc", numc), ("ddic_dats", dats), ("ddic_unknown", unk), ("ddic_float", flt)):
            if cl:
                findings.append(finding(c, code, cols=", ".join(cl)))
        return sql, findings, placeholders, t["name"].lower(), {}
    if "sql_tree" in item:
        abap_divisions(item["sql_tree"], c, findings)
        return item["sql_tree"].sql("postgres"), findings, placeholders, name, {"as_view": item.get("view"), "tree": item["sql_tree"]}
    if "amdp" in item:
        sql = item["amdp"]
        tv = item.get("tvars") or {}
        sql = re.sub(r":(\w+)", lambda m: tv.get(m.group(1).lower(), m.group(0)), sql)
        sql = re.sub(r"\bFROM\s+DUMMY\b", "", sql, flags=re.I)
        m = re.match(r"\s*SELECT\s+TOP\s+(\d+)\s+(.*)$", sql, re.I | re.S)
        if m:
            sql = f"SELECT {m.group(2)} LIMIT {m.group(1)}"

        def pv(m):
            key = f"__hv{len(placeholders) + 1}__"
            placeholders.append((key, ":" + m.group(1)))
            return key
        sql = re.sub(r"(?<![\w:]):(\w+)", pv, sql)
        sql = re.sub(r'"(/\w+/\w+)"', lambda m: '"' + m.group(1).upper() + '"', sql)
        try:
            tree = sqlglot.parse_one(sql, read="postgres")
        except Exception:
            return sql, findings, placeholders, name, {"as_view": item.get("view")}
        hana_functions(tree, c, findings, (opts.get("sap_client") or "").strip() or None, placeholders)
        return tree.sql("postgres"), findings, placeholders, name, {"as_view": item.get("view"), "tree": tree}
    # ABAP SQL (program statement, or CDS view written in ABAP-like SQL)
    if "abap" in item:
        declared = {p.lower() for p in item.get("params") or []}
        info = normalize_sql(item["abap"], declared, set(), ddic, opts)
        info["kind"] = "select"
    else:
        info = item["abap_info"]
    findings += [finding(c, code, **kw) for code, kw in info["notes"]]
    placeholders += info["ph"]
    if info.get("kind") == "dml":
        return _dml(info, c, ddic, findings, placeholders)
    try:
        tree = sqlglot.parse_one(info["sql"], read="postgres")
    except Exception:
        return info["sql"], findings, placeholders, name or info.get("name"), {"raw": True}
    apply_rules(tree, info, c, ddic, opts, findings, placeholders)
    if info.get("into") and not name:
        into_txt, nm, is_table = info["into"]
        if re.fullmatch(r"[\w]+", nm):
            name = nm
            findings.append(finding(c, "abap_into", into=into_txt.split()[-1], name=nm))
    name = name or info.get("name")
    if info["ph"]:
        findings.insert(0, finding(c, "abap_host_vars", vars=", ".join(dict.fromkeys(p[1] for p in info["ph"]))))
    abap_divisions(tree, c, findings)
    return tree.sql("postgres"), findings, placeholders, name, {"as_view": bool(item.get("view") or (info.get("into") and info["into"][2])), "tree": tree}


def abap_divisions(tree, c, findings):
    for d in tree.find_all(exp.Div):
        if isinstance(d.this, exp.Cast) and d.this.to.is_type(exp.DataType.Type.DECIMAL):
            continue  # DIVISION(): already decimal
        findings.append(finding(c, "abap_div", expr=d.sql("postgres")[:60]))
        break


def _ident(n):
    return '"' + n.upper() + '"' if "/" in n else n.lower()


def _dml(info, c, ddic, findings, placeholders):
    d = info["dml"]
    tab, src, stmt = d["table"], d["src"], d["stmt"]
    t = ddic.table(tab)
    keys = [f["name"] for f in t["fields"] if f["key"]] if t else None
    name = f"{stmt.lower()}_{tab.lower()}"
    if stmt == "INSERT":
        sql = f"INSERT INTO {_ident(tab)} SELECT * FROM {src}"
        findings.append(finding(c, "abap_dml", stmt=stmt, src=src, sql="INSERT ... SELECT", table=tab))
        return sql, findings, placeholders, name, {}
    if not keys:
        findings.append(finding(c, "abap_dml_key", stmt=stmt, table=tab))
        return f"-- {stmt} {tab} FROM {src}: needs the key of {tab}", findings, placeholders, name, {"raw": True}
    on = " AND ".join(f"t.{_ident(k)} = s.{_ident(k)}" for k in keys)
    cols = [f["name"] for f in t["fields"]]
    nonkey = [x for x in cols if x not in keys]
    if stmt == "DELETE":
        sql = f"DELETE FROM {_ident(tab)} AS t WHERE EXISTS (SELECT 1 FROM {src} AS s WHERE {on})"
        how = "DELETE ... WHERE EXISTS"
    elif stmt == "UPDATE":
        sets = ", ".join(f"{_ident(x)} = (SELECT s.{_ident(x)} FROM {src} AS s WHERE {on})" for x in nonkey)
        sql = f"UPDATE {_ident(tab)} AS t SET {sets} WHERE EXISTS (SELECT 1 FROM {src} AS s WHERE {on})"
        how = "UPDATE ... WHERE EXISTS"
    else:
        sets = ", ".join(f"{_ident(x)} = s.{_ident(x)}" for x in nonkey)
        sql = (f"MERGE INTO {_ident(tab)} AS t USING {src} AS s ON {on} WHEN MATCHED THEN UPDATE SET {sets} "
               f"WHEN NOT MATCHED THEN INSERT ({', '.join(_ident(x) for x in cols)}) VALUES ({', '.join('s.' + _ident(x) for x in cols)})")
        how = "MERGE"
    findings.append(finding(c, "abap_dml", stmt=stmt, src=src, sql=how, table=tab))
    return sql, findings, placeholders, name, {}


# ================================================================ SAP ABAP as the target
# Any SQL source -> ABAP SQL (strict syntax, AS ABAP 7.54 or newer) and CDS view entities. The source is
# converted to standard SQL by the normal engine first; this renders that syntax tree in ABAP. What ABAP
# cannot express is reported, never written as something that only looks right.

TT = {
    "abapt_view": ("info", "{name} written as the CDS view entity {cds}{renamed}.", "{name} escrita como a CDS view entity {cds}{renamed_pt}."),
    "abapt_no_cds": ("warning", "{name} cannot be a CDS view entity ({why}): written as an ABAP SQL SELECT instead (use it in a class, or move the logic to an AMDP).",
                     "{name} não pode ser uma CDS view entity ({why}): escrita como SELECT de ABAP SQL (use numa classe, ou leve a lógica para um AMDP)."),
    "abapt_div": ("warning", "{expr}: ABAP SQL and CDS divide with / only in floating point; written as DIVISION( ..., 10 ), a decimal result rounded to 10 places. {note}",
                  "{expr}: ABAP SQL e CDS só dividem com / em ponto flutuante; escrito como DIVISION( ..., 10 ), resultado decimal arredondado em 10 casas. {note_pt}"),
    "abapt_null": ("warning", "NULL does not exist in ABAP variables: when these rows are read into an internal table, NULL becomes the initial value (blank, 0, '00000000'). Code that tests IS NULL after reading must test IS INITIAL, and blank and NULL become the same.",
                   "NULL não existe nas variáveis ABAP: quando estas linhas são lidas numa tabela interna, NULL vira o valor inicial (branco, 0, '00000000'). Código que testa IS NULL depois de ler precisa testar IS INITIAL, e branco e NULL ficam iguais."),
    "abapt_client": ("info", "ABAP SQL and CDS filter client-dependent tables by the logon client on their own: no client condition is needed. Tables copied into SAP need a client field (MANDT) as the first key field to be client-dependent.",
                     "ABAP SQL e CDS filtram sozinhos as tabelas dependentes de mandante pelo mandante do logon: não precisa de condição de mandante. Tabelas copiadas para o SAP precisam de um campo de mandante (MANDT) como primeiro campo da chave para serem dependentes de mandante."),
    "abapt_unsupported": ("error", "{what}: no ABAP SQL equivalent; kept as {sql} and marked. Rewrite it by hand or in an AMDP (SQLScript).",
                          "{what}: sem equivalente em ABAP SQL; mantido como {sql} e marcado. Reescreva à mão ou num AMDP (SQLScript)."),
    "abapt_date": ("warning", "{expr}: SAP dates (DATS) are text YYYYMMDD; date arithmetic is written with DATS_ functions. Check that the columns are DATS, or use DATN types and DATN_ functions.",
                   "{expr}: datas SAP (DATS) são texto AAAAMMDD; a conta com datas foi escrita com funções DATS_. Confira se as colunas são DATS, ou use tipos DATN e funções DATN_."),
    "abapt_table": ("info", "Table {name} written as an ABAP Dictionary table ({ddic}): client field MANDT added as the first key field, names in upper case.",
                    "Tabela {name} escrita como tabela do dicionário ABAP ({ddic}): campo de mandante MANDT acrescentado como primeiro campo da chave, nomes em maiúsculas."),
    "abapt_name": ("warning", "Name {name} is longer than SAP allows ({limit} characters): written as {new}. Rename it where it is used.",
                   "O nome {name} é maior do que o SAP permite ({limit} caracteres): escrito como {new}. Renomeie onde ele é usado."),
    "abapt_type": ("warning", "{col}: {typ} has no exact ABAP Dictionary type; written as {ddic}.", "{col}: {typ} não tem tipo exato no dicionário ABAP; escrito como {ddic}."),
    "abapt_concat": ("warning", "{expr}: ABAP SQL ignores trailing blanks of text fields in comparisons and CONCAT; values that end in blanks compare and join differently.",
                     "{expr}: o ABAP SQL ignora brancos no fim de campos texto em comparações e CONCAT; valores que terminam em branco comparam e juntam diferente."),
    "abapt_dml": ("info", "{stmt}: written as ABAP SQL. Run it inside a class or program; changes are committed with COMMIT WORK.",
                  "{stmt}: escrito como ABAP SQL. Rode numa classe ou programa; as mudanças são confirmadas com COMMIT WORK."),
}
T.update(TT)

ABAP_RELEASE = "7.54"


class AbapRender:
    """Render a PostgreSQL-flavoured syntax tree as ABAP SQL (mode 'sql') or CDS (mode 'cds')."""

    def __init__(self, c, mode="sql", names=None):
        self.c, self.mode, self.names = c, mode, names or {}
        self.findings, self.unsupported = [], []
        self.ctes = set()

    def f(self, code, **kw):
        fd = finding(self.c, code, **kw)
        if fd not in self.findings:
            self.findings.append(fd)

    def fn(self, name, *args):
        return f"{name}( {', '.join(args)} )" if args else f"{name}( )"

    def ident(self, name):
        return self.names.get(name.lower(), name)

    def col(self, e):
        name = e.name
        if e.table:
            sep = "~" if self.mode == "sql" else "."
            return f"{e.table}{sep}{name}"
        return name

    def lit(self, e):
        if e.is_string:
            v = e.this
            return "'" + v.replace("'", "''") + "'"
        return e.this

    def bad(self, e, what):
        sql = e.sql("postgres")
        self.f("abapt_unsupported", what=what, sql=sql[:80])
        self.unsupported.append(what)
        return sql

    def r(self, e):  # noqa: C901 - one branch per node type
        E = exp
        if e is None:
            return ""
        if isinstance(e, E.Column):
            if isinstance(e.this, E.Star):
                return f"{e.table}~*" if e.table and self.mode == "sql" else "*"
            return self.col(e)
        if isinstance(e, E.Star):
            return "*"
        if isinstance(e, E.Literal):
            return self.lit(e)
        if isinstance(e, E.Null):
            return "NULL"
        if isinstance(e, E.Boolean):
            return "'X'" if e.this else "' '"
        if isinstance(e, E.Paren):
            return f"( {self.r(e.this)} )"
        if isinstance(e, E.Alias):
            return f"{self.r(e.this)} AS {e.alias}"
        if isinstance(e, E.Neg):
            return f"-{self.r(e.this)}"
        if isinstance(e, E.Not):
            return f"NOT {self.r(e.this)}"
        if isinstance(e, (E.Add, E.Sub)) and self.is_date(e.this) and (self.is_num(e.expression) or isinstance(e.expression, E.Interval)):
            n = e.expression
            if isinstance(n, E.Interval):
                unit = (n.text("unit") or "DAY").upper().rstrip("S")
                if unit not in ("DAY",):
                    if unit == "MONTH" or unit == "YEAR":
                        k = self.r(n.this) if unit == "MONTH" else f"{self.r(n.this)} * 12"
                        k = k.strip("'")
                        self.f("abapt_date", expr=e.sql("postgres")[:60])
                        return self.fn("dats_add_months", self.r(e.this), ("-" if isinstance(e, E.Sub) else "") + k, "'FAIL'")
                    return self.bad(e, f"date arithmetic in {unit}")
                n = n.this
            k = self.r(n).strip("'")
            self.f("abapt_date", expr=e.sql("postgres")[:60])
            return self.fn("dats_add_days", self.r(e.this), ("-" if isinstance(e, E.Sub) else "") + k, "'FAIL'")
        bin_ops = {E.EQ: "=", E.NEQ: "<>", E.GT: ">", E.GTE: ">=", E.LT: "<", E.LTE: "<=", E.And: "AND", E.Or: "OR",
                   E.Add: "+", E.Sub: "-", E.Mul: "*"}
        for k, op in bin_ops.items():
            if type(e) is k:
                return f"{self.r(e.this)} {op} {self.r(e.expression)}"
        if isinstance(e, E.Div):
            self.f("abapt_div", expr=e.sql("postgres")[:60], note="", note_pt="")
            return self.fn("division", self.r(e.this), self.r(e.expression), "10")
        if isinstance(e, E.IntDiv):
            return self.fn("div", self.r(e.this), self.r(e.expression))
        if isinstance(e, E.Mod):
            return self.fn("mod", self.r(e.this), self.r(e.expression))
        if isinstance(e, E.DPipe):
            if self.mode == "sql":
                return f"{self.r(e.this)} && {self.r(e.expression)}"
            return self.fn("concat", self.r(e.this), self.r(e.expression))
        if isinstance(e, E.Concat):
            parts = [self.r(a) for a in e.expressions]
            if self.mode == "sql":
                return " && ".join(parts)
            out = parts[0]
            for p in parts[1:]:
                out = self.fn("concat", out, p)
            return out
        if isinstance(e, E.Escape):
            return f"{self.r(e.this)} ESCAPE {self.r(e.expression)}"
        if isinstance(e, E.Like):
            return f"{self.r(e.this)} LIKE {self.r(e.expression)}"
        if isinstance(e, E.ILike):
            return f"upper( {self.r(e.this)} ) LIKE upper( {self.r(e.expression)} )"
        if isinstance(e, E.Between):
            return f"{self.r(e.this)} BETWEEN {self.r(e.args['low'])} AND {self.r(e.args['high'])}"
        if isinstance(e, E.Is):
            if isinstance(e.expression, E.Null):
                return f"{self.r(e.this)} IS NULL"
            return self.bad(e, "IS TRUE / IS FALSE")
        if isinstance(e, E.In):
            if e.args.get("query"):
                if self.mode == "cds":
                    return self.bad(e, "IN (subquery) in a CDS view")
                return f"{self.r(e.this)} IN ( {self.r(e.args['query'].this if isinstance(e.args['query'], E.Subquery) else e.args['query'])} )"
            vals = [self.r(v) for v in e.expressions]
            if self.mode == "cds":
                return "( " + " OR ".join(f"{self.r(e.this)} = {v}" for v in vals) + " )"
            return f"{self.r(e.this)} IN ( {', '.join(vals)} )"
        if isinstance(e, E.Exists):
            if self.mode == "cds":
                return self.bad(e, "EXISTS in a CDS view")
            inner = e.this.this if isinstance(e.this, E.Subquery) else e.this
            return f"EXISTS ( {self.r(inner)} )"
        if isinstance(e, E.Subquery):
            if self.mode == "cds":
                return self.bad(e, "subquery in a CDS view")
            return f"( {self.r(e.this)} )"
        if isinstance(e, E.Case):
            parts = ["CASE"]
            if e.this is not None:
                parts.append(self.r(e.this))
            for w in e.args.get("ifs") or []:
                parts.append(f"WHEN {self.r(w.this)} THEN {self.r(w.args['true'])}")
            if e.args.get("default") is not None:
                parts.append(f"ELSE {self.r(e.args['default'])}")
            parts.append("END")
            return " ".join(parts)
        if isinstance(e, E.If):
            return f"CASE WHEN {self.r(e.this)} THEN {self.r(e.args['true'])}" + (f" ELSE {self.r(e.args['false'])}" if e.args.get("false") else "") + " END"
        if isinstance(e, E.Cast) or isinstance(e, E.TryCast):
            return self.cast(e)
        if isinstance(e, E.Coalesce):
            args = [self.r(e.this)] + [self.r(x) for x in e.expressions]
            if self.mode == "cds":
                out = args[-1]
                for a in reversed(args[:-1]):
                    out = self.fn("coalesce", a, out)
                return out
            return self.fn("coalesce", *args)
        if isinstance(e, E.Nullif):
            return f"CASE WHEN {self.r(e.this)} = {self.r(e.expression)} THEN NULL ELSE {self.r(e.this)} END"
        aggs = {E.Sum: "SUM", E.Avg: "AVG", E.Min: "MIN", E.Max: "MAX"}
        for k, n in aggs.items():
            if type(e) is k:
                inner = e.this
                if isinstance(inner, E.Distinct):
                    return f"{n}( DISTINCT {self.r(inner.expressions[0])} )"
                return f"{n}( {self.r(inner)} )"
        if isinstance(e, E.Count):
            inner = e.this
            if inner is None or isinstance(inner, E.Star):
                return "COUNT(*)"
            if isinstance(inner, E.Distinct):
                return f"COUNT( DISTINCT {self.r(inner.expressions[0])} )"
            return f"COUNT( {self.r(inner)} )"
        if isinstance(e, E.Upper):
            return self.fn("upper", self.r(e.this))
        if isinstance(e, E.Lower):
            return self.fn("lower", self.r(e.this))
        if isinstance(e, E.Length):
            self.f("abapt_concat", expr=e.sql("postgres")[:60])
            return self.fn("length", self.r(e.this))
        if isinstance(e, E.Substring):
            args = [self.r(e.this), self.r(e.args.get("start") or E.Literal.number(1))]
            if e.args.get("length") is not None:
                args.append(self.r(e.args["length"]))
            else:
                args.append(self.fn("length", self.r(e.this)))
            return self.fn("substring", *args)
        if isinstance(e, E.Trim):
            pos = (e.args.get("position") or "BOTH").upper()
            ch = self.r(e.expression) if e.expression is not None else "' '"
            if pos == "LEADING":
                return self.fn("ltrim", self.r(e.this), ch)
            if pos == "TRAILING":
                return self.fn("rtrim", self.r(e.this), ch)
            return self.fn("ltrim", self.fn("rtrim", self.r(e.this), ch), ch)
        if isinstance(e, E.Round):
            return self.fn("round", self.r(e.this), self.r(e.args.get("decimals") or E.Literal.number(0)))
        if isinstance(e, E.Abs):
            return self.fn("abs", self.r(e.this))
        if isinstance(e, E.Ceil):
            return self.fn("ceil", self.r(e.this))
        if isinstance(e, E.Floor):
            return self.fn("floor", self.r(e.this))
        if isinstance(e, E.Replace):
            return self.fn("replace", self.r(e.this), self.r(e.expression), self.r(e.args.get("replacement")))
        if isinstance(e, E.Left) or isinstance(e, E.Right):
            return self.fn("left" if isinstance(e, E.Left) else "right", self.r(e.this), self.r(e.expression))
        if isinstance(e, E.Pad):
            return self.fn("lpad" if e.args.get("is_left") else "rpad", self.r(e.this), self.r(e.expression), self.r(e.args.get("fill_pattern") or E.Literal.string(" ")))
        if isinstance(e, E.CurrentDate):
            self.f("abapt_date", expr="CURRENT_DATE")
            return "@sy-datum" if self.mode == "sql" else "$session.system_date"
        if isinstance(e, (E.CurrentTimestamp,)):
            return self.fn("tstmp_current_utctimestamp")
        if isinstance(e, (E.DateAdd, E.DateSub)) and (e.text("unit") or "DAY").upper() in ("DAY", ""):
            self.f("abapt_date", expr=e.sql("postgres")[:60])
            n = self.r(e.expression) if isinstance(e, E.DateAdd) else f"-{self.r(e.expression)}"
            return self.fn("dats_add_days", self.r(e.this), n, "'FAIL'")
        if isinstance(e, E.DateDiff) and (e.text("unit") or "DAY").upper() == "DAY":
            self.f("abapt_date", expr=e.sql("postgres")[:60])
            return self.fn("dats_days_between", self.r(e.expression), self.r(e.this))
        if isinstance(e, E.Window):
            if self.mode == "cds":
                return self.bad(e, "window function in a CDS view")
            spec = []
            if e.args.get("partition_by"):
                spec.append("PARTITION BY " + ", ".join(self.r(p) for p in e.args["partition_by"]))
            if e.args.get("order"):
                spec.append("ORDER BY " + ", ".join(self.ordered(o) for o in e.args["order"].expressions))
            if e.args.get("spec"):
                return self.bad(e, "window frame (ROWS/RANGE BETWEEN)")
            return f"{self.r(e.this)} OVER( {' '.join(spec)} )"
        win = {E.RowNumber: "ROW_NUMBER", E.Rank if hasattr(E, "Rank") else None: "RANK", E.DenseRank if hasattr(E, "DenseRank") else None: "DENSE_RANK"}
        for k, n in win.items():
            if k is not None and type(e) is k:
                return f"{n}( )"
        if isinstance(e, (E.Lead, E.Lag)) if hasattr(E, "Lead") else False:
            return self.fn("LEAD" if isinstance(e, E.Lead) else "LAG", *[self.r(x) for x in [e.this] + [e.args.get(a) for a in ("offset", "default") if e.args.get(a) is not None]])
        if isinstance(e, E.Extract):
            unit = e.this.name.upper()
            v = self.r(e.expression)
            pos = {"YEAR": ("1", "4"), "MONTH": ("5", "2"), "DAY": ("7", "2")}.get(unit)
            if pos:
                self.f("abapt_date", expr=e.sql("postgres")[:60])
                return self.fn("CAST", f"{self.fn('substring', v, pos[0], pos[1])} AS INT4").replace("CAST( ", "CAST( ")
            return self.bad(e, f"EXTRACT({unit})")
        if isinstance(e, (E.Select, E.Union, E.Except, E.Intersect)):
            return self.query(e)
        if isinstance(e, E.Anonymous):
            return self.bad(e, f"function {e.name}")
        if isinstance(e, E.Func):
            return self.bad(e, f"function {e.sql_name() if hasattr(e, 'sql_name') else type(e).__name__}")
        return self.bad(e, type(e).__name__)

    @staticmethod
    def is_date(x):
        return isinstance(x, exp.CurrentDate) or (isinstance(x, exp.Cast) and x.to.is_type(exp.DataType.Type.DATE)) or isinstance(x, (exp.DateAdd, exp.DateSub, exp.StrToDate))

    @staticmethod
    def is_num(x):
        return isinstance(x, exp.Literal) and not x.is_string or (isinstance(x, exp.Neg) and isinstance(x.this, exp.Literal))

    def cast(self, e):
        t = e.to
        T_ = exp.DataType.Type
        params = [p.sql() for p in t.expressions]
        if t.this in (T_.VARCHAR, T_.CHAR, T_.NVARCHAR, T_.NCHAR):
            n = params[0] if params else "255"
            typ = f"CHAR( {n} )" if int(n) <= 1333 else "SSTRING( 1333 )"
            cds = f"abap.char( {n} )" if int(n) <= 1333 else "abap.sstring( 1333 )"
        elif t.this in (T_.TEXT,):
            typ, cds = "SSTRING( 1333 )", "abap.sstring( 1333 )"
        elif t.this in (T_.INT, T_.MEDIUMINT):
            typ, cds = "INT4", "abap.int4"
        elif t.this in (T_.SMALLINT, T_.TINYINT):
            typ, cds = "INT2", "abap.int2"
        elif t.this in (T_.BIGINT,):
            typ, cds = "INT8", "abap.int8"
        elif t.this in (T_.DECIMAL,):
            p_, s_ = (params + ["31", "0"])[:2] if params else ("31", "10")
            p_ = str(min(int(p_), 31))
            typ, cds = f"DEC( {p_}, {s_} )", f"abap.dec( {p_}, {s_} )"
        elif t.this in (T_.DOUBLE, T_.FLOAT):
            typ, cds = "FLTP", "abap.fltp"
        elif t.this in (T_.DATE,):
            self.f("abapt_date", expr=e.sql("postgres")[:60])
            typ, cds = "DATS", "abap.dats"
        else:
            return self.bad(e, f"CAST to {t.sql('postgres')}")
        if self.mode == "sql":
            return f"CAST( {self.r(e.this)} AS {typ} )"
        return f"cast( {self.r(e.this)} as {cds} )"

    def ordered(self, o):
        if isinstance(o, exp.Ordered):
            s = self.r(o.this) + (" DESCENDING" if o.args.get("desc") else " ASCENDING")
            return s
        return self.r(o)

    def from_(self, sel):
        out = []
        frm = sel.args.get("from_") or sel.args.get("from")
        if frm is not None:
            out.append(self.table(frm.this))
        for j in sel.args.get("joins") or []:
            side = (j.side or "").upper()
            kind = (j.kind or "").upper()
            if kind == "CROSS" or (j.args.get("on") is None and not j.args.get("using")):
                out.append(f"CROSS JOIN {self.table(j.this)}")
                continue
            word = {"LEFT": "LEFT OUTER JOIN", "RIGHT": "RIGHT OUTER JOIN", "FULL": None}.get(side, "INNER JOIN")
            if word is None:
                self.bad(j, "FULL OUTER JOIN")
                word = "LEFT OUTER JOIN"
            if j.args.get("using"):
                cond = " AND ".join(f"{self.r(frm.this)}~{u.name} = {self.table(j.this, alias_only=True)}~{u.name}" for u in j.args["using"])
            else:
                cond = self.r(j.args["on"])
            out.append(f"{word} {self.table(j.this)} ON {cond}")
        return " ".join(out)

    def table(self, t, alias_only=False):
        if isinstance(t, exp.Subquery):
            return self.bad(t, "subquery in FROM")
        if not isinstance(t, exp.Table):
            return self.bad(t, type(t).__name__)
        name = t.name
        if name.lower() in self.ctes:
            name = "+" + name
        else:
            full = ".".join(p for p in (t.text("db"), t.name) if p)
            name = self.names.get(full.lower()) or self.ident(name)
            if name.startswith("@"):
                if self.mode == "cds":
                    self.unsupported.append(f"reads {t.name}, which is not a CDS view")
                elif not t.alias:
                    return f"{name} AS {t.name}"
        if alias_only:
            return t.alias or name
        return name + (f" AS {t.alias}" if t.alias else "")

    def query(self, q, into=None):
        if isinstance(q, (exp.Union, exp.Except, exp.Intersect)):
            op = {exp.Union: "UNION", exp.Except: "EXCEPT", exp.Intersect: "INTERSECT"}[type(q)]
            if isinstance(q, exp.Union) and not q.args.get("distinct"):
                op += " ALL"
            elif isinstance(q, exp.Union):
                op += " DISTINCT"
            return f"{self.query(q.this)} {op} {self.query(q.expression)}"
        sel = q
        parts = []
        with_ = sel.args.get("with_") or sel.args.get("with")
        if with_ is not None:
            ctes = []
            for cte in with_.expressions:
                self.ctes.add(cte.alias.lower())
            for cte in with_.expressions:
                ctes.append(f"+{cte.alias} AS ( {self.query(cte.this)} )")
            parts.append("WITH " + ", ".join(ctes))
        cols = ", ".join(self.r(x) for x in sel.expressions)
        distinct = "DISTINCT " if sel.args.get("distinct") else ""
        parts.append(f"SELECT {distinct}FROM {self.from_(sel)}")
        parts.append(f"FIELDS {cols}")
        if sel.args.get("where"):
            parts.append("WHERE " + self.r(sel.args["where"].this))
        if sel.args.get("group"):
            parts.append("GROUP BY " + ", ".join(self.r(g) for g in sel.args["group"].expressions))
        if sel.args.get("having"):
            parts.append("HAVING " + self.r(sel.args["having"].this))
        if sel.args.get("order"):
            parts.append("ORDER BY " + ", ".join(self.ordered(o) for o in sel.args["order"].expressions))
        if into:
            parts.append(into)
        if sel.args.get("limit"):
            lim = sel.args["limit"]
            parts.append(f"UP TO {self.r(lim.expression)} ROWS")
        if sel.args.get("offset"):
            parts.append(f"OFFSET {self.r(sel.args['offset'].expression)}")
        return " ".join(parts)

    # ---- CDS
    def cds(self, sel, name, label):
        """A SELECT as a CDS view entity, or None (with self.why) when CDS cannot express it."""
        why = []
        if sel.find(exp.With) is not None:
            why.append("common table expressions")
        if sel.find(exp.Window) is not None:
            why.append("window functions")
        if any(isinstance(x, exp.Subquery) for x in sel.find_all(exp.Subquery)) or sel.find(exp.Exists) is not None:
            why.append("subqueries")
        if isinstance(sel, exp.Select) and (sel.args.get("order") or sel.args.get("limit")):
            why.append("ORDER BY / LIMIT (a view has no order)")
        if isinstance(sel, exp.Select) and any(isinstance(x, exp.Star) or (isinstance(x, exp.Column) and isinstance(x.this, exp.Star)) for x in sel.expressions):
            why.append("SELECT * (CDS needs the field list)")
        if why:
            self.why = ", ".join(why)
            return None
        branches = []
        node = sel
        stack = []
        while isinstance(node, exp.Union):
            stack.append(node)
            node = node.this
        selects = [node] + [u.expression for u in reversed(stack)]
        ops = ["UNION" + ("" if u.args.get("distinct") else " ALL") for u in reversed(stack)]
        for k, s in enumerate(selects):
            if not isinstance(s, exp.Select):
                self.why = "set operation other than UNION"
                return None
            els = []
            for x in s.expressions:
                if isinstance(x, exp.Alias):
                    els.append(f"  {self.r(x.this)} as {x.alias}")
                elif isinstance(x, exp.Column):
                    els.append(f"  {self.r(x)}")
                else:
                    els.append(f"  {self.r(x)} as col_{len(els) + 1}")
            b = [f"{'select distinct' if s.args.get('distinct') else 'select'} from {self.from_(s)}", "{", ",\n".join(els), "}"]
            if s.args.get("where"):
                b.append("where " + self.r(s.args["where"].this))
            if s.args.get("group"):
                b.append("group by " + ", ".join(self.r(g) for g in s.args["group"].expressions))
            if s.args.get("having"):
                b.append("having " + self.r(s.args["having"].this))
            branches.append(("\n" + ops[k - 1] + " " if k else "") + "\n".join(b))
        head = [f"@AccessControl.authorizationCheck: #NOT_REQUIRED", f"@EndUserText.label: '{label[:60]}'",
                f"define view entity {name}", "  as " + branches[0]] + branches[1:]
        text = "\n".join(head)
        text = re.sub(r"\b(SELECT|FROM|INNER JOIN|LEFT OUTER JOIN|RIGHT OUTER JOIN|CROSS JOIN|ON|AND|OR|NOT|AS|CASE|WHEN|THEN|ELSE|END|IS NULL|LIKE|BETWEEN|ESCAPE)\b",
                      lambda m: m.group(0).lower(), text)
        return text


def cds_name(name, used):
    """A CDS entity name: Z..., letters/digits/underscore, at most 30 characters."""
    base = re.sub(r"[^A-Za-z0-9_]", "_", name.split(".")[-1]).upper()
    if not base.startswith(("Z", "Y")):
        base = "Z" + base if len(base) < 30 else "Z" + base[:29]
    new = base[:30]
    k = 1
    while new in used:
        k += 1
        new = base[:30 - len(str(k)) - 1] + "_" + str(k)
    used.add(new)
    return new


DDIC_OF = {"INT": "abap.int4", "BIGINT": "abap.int8", "SMALLINT": "abap.int2", "TINYINT": "abap.int1", "DOUBLE": "abap.fltp",
           "FLOAT": "abap.fltp", "DATE": "abap.dats", "TEXT": "abap.string(0)", "BOOLEAN": "abap_boolean", "TIMESTAMP": "abap.utclong",
           "TIMESTAMPTZ": "abap.utclong", "TIME": "abap.tims", "UUID": "sysuuid_x16", "BINARY": "abap.rawstring(0)", "VARBINARY": "abap.rawstring(0)"}


def table_to_ddic(tree, c, findings):
    """CREATE TABLE (parsed) -> ABAP Dictionary 'define table' source."""
    schema = tree.this
    tname = schema.this.name if isinstance(schema, exp.Schema) else tree.this.name
    new = re.sub(r"[^A-Za-z0-9_]", "_", tname).upper()
    if not new.startswith(("Z", "Y")):
        new = "Z" + new
    if len(new) > 16:
        n2 = new[:16]
        findings.append(finding(c, "abapt_name", name=tname, limit=16, new=n2))
        new = n2
    pk = set()
    for cons in schema.expressions if isinstance(schema, exp.Schema) else []:
        if isinstance(cons, exp.PrimaryKey):
            pk |= {x.name.lower() for x in cons.expressions}
    lines, keys, rest = [], [], []
    for col in schema.expressions if isinstance(schema, exp.Schema) else []:
        if not isinstance(col, exp.ColumnDef):
            continue
        cname = col.name
        is_key = cname.lower() in pk or any(isinstance(k.args.get("kind"), exp.PrimaryKeyColumnConstraint) for k in col.args.get("constraints") or [])
        dt = col.args.get("kind")
        tt = dt.this.name if dt is not None else "VARCHAR"
        params = [p.sql() for p in dt.expressions] if dt is not None else []
        if tt in ("VARCHAR", "CHAR", "NVARCHAR", "NCHAR"):
            n = int(params[0]) if params else 255
            ddic = f"abap.char({n})" if n <= 1333 else "abap.string(0)"
        elif tt == "DECIMAL":
            p_, s_ = (int(params[0]) if params else 31), (int(params[1]) if len(params) > 1 else 0)
            if p_ > 31:
                findings.append(finding(c, "abapt_type", col=cname, typ=dt.sql("postgres"), ddic=f"abap.dec(31,{min(s_, 14)})"))
                p_ = 31
            ddic = f"abap.dec({p_},{min(s_, 14)})"
        elif tt in DDIC_OF:
            ddic = DDIC_OF[tt]
            if tt in ("BOOLEAN", "TIMESTAMPTZ", "DATE", "TEXT"):
                findings.append(finding(c, "abapt_type", col=cname, typ=tt, ddic=ddic))
        else:
            ddic = "abap.string(0)"
            findings.append(finding(c, "abapt_type", col=cname, typ=dt.sql("postgres") if dt is not None else "?", ddic=ddic))
        fname = re.sub(r"[^A-Za-z0-9_]", "_", cname).upper()[:30]
        line = f"  {'key ' if is_key else ''}{fname.lower()} : {ddic}{' not null' if is_key else ''};"
        (keys if is_key else rest).append(line)
    body = ["  key mandt : mandt not null;"] + keys + rest
    findings.append(finding(c, "abapt_table", name=tname, ddic=new))
    text = "\n".join([f"@EndUserText.label : '{tname[:60]}'", "@AbapCatalog.enhancement.category : #NOT_EXTENSIBLE",
                      "@AbapCatalog.tableCategory : #TRANSPARENT", "@AbapCatalog.deliveryClass : #A",
                      "@AbapCatalog.dataMaintenance : #RESTRICTED", f"define table {new.lower()} {{", *body, "}"])
    return text, new


def render_item(it, c, names, used, prefer_cds=True):
    """Turn one converted item (standard SQL in it['target_sql'] / it['select_sql']) into ABAP."""
    findings = []
    sql = it.get("pg_sql") or it["target_sql"]
    try:
        tree = sqlglot.parse_one(sql, read="postgres")
    except Exception:
        return
    if it["kind"] == "ddl" or (isinstance(tree, exp.Create) and (tree.args.get("kind") or "").upper() == "TABLE" and tree.expression is None):
        text, new = table_to_ddic(tree, c, findings)
        it["abap_ddic"] = text
        it["target_sql"] = text
        it["findings"] += findings
        names[it["name"].lower()] = new.lower()
        names.setdefault(it["name"].split(".")[-1].lower(), new.lower())
        return
    body = tree.expression if isinstance(tree, exp.Create) else tree
    try:
        from sqlglot.optimizer.eliminate_subqueries import eliminate_subqueries
        if isinstance(body, exp.Select) and any(isinstance(j.this, exp.Subquery) for j in body.args.get("joins") or []) or \
                (isinstance(body, exp.Select) and isinstance((body.args.get("from_") or body.args.get("from") or exp.From()).this, exp.Subquery)):
            body = eliminate_subqueries(body.copy())
    except Exception:
        pass
    if isinstance(body, (exp.Select, exp.Union, exp.Except, exp.Intersect)):
        rr = AbapRender(c, "sql", names)
        target = rr.query(body, into=f"INTO TABLE @DATA({re.sub(r'[^A-Za-z0-9_]', '_', it['name'].split('.')[-1]).lower()[:30]})") + "."
        it["abap_sql"] = target
        if it["kind"] in ("view", "query"):
            cname = names.get(it["name"].lower()) or cds_name(it["name"], used)
            names[it["name"].lower()] = cname
            names.setdefault(it["name"].split(".")[-1].lower(), cname)
            rc_ = AbapRender(c, "cds", names)
            cds = rc_.cds(body, cname, it["name"])
            itab = re.sub(r"[^A-Za-z0-9_]", "_", it["name"].split(".")[-1]).lower()[:30]
            if cds is None:
                findings.append(finding(c, "abapt_no_cds", name=it["name"], why=rc_.why))
            elif rc_.unsupported:
                findings.append(finding(c, "abapt_no_cds", name=it["name"], why=", ".join(dict.fromkeys(rc_.unsupported))))
                cds = None
                rc_.findings = [fd for fd in rc_.findings if fd["code"] != "abapt_unsupported"]
            if cds is None:
                # later statements read the internal table this SELECT fills
                names[it["name"].lower()] = "@" + itab
                names[it["name"].split(".")[-1].lower()] = "@" + itab
                used.discard(cname)
            else:
                it["abap_cds"] = cds
                renamed = cname.lower() != it["name"].split(".")[-1].lower()
                findings.append(finding(c, "abapt_view", name=it["name"], cds=cname, renamed=" (SAP names start with Z and have at most 30 characters)" if renamed else "",
                                        renamed_pt=" (nomes SAP começam com Z e têm no máximo 30 caracteres)" if renamed else ""))
                for fd in rc_.findings:
                    if fd not in rr.findings:
                        rr.findings.append(fd)
        if body.find(exp.Join) is not None and any((j.side or "").upper() in ("LEFT", "RIGHT", "FULL") for j in body.find_all(exp.Join)) or body.find(exp.Coalesce, exp.Nullif) is not None:
            findings.append(finding(c, "abapt_null"))
        findings += rr.findings
        # the ABAP program output shows plain queries as ABAP SQL; views stay CDS in both outputs
        it["target_sql"] = it.get("abap_cds") if it.get("abap_cds") and (prefer_cds or it["kind"] == "view") else target
    elif isinstance(body, (exp.Update, exp.Delete, exp.Insert)):
        rr = AbapRender(c, "sql", names)
        try:
            if isinstance(body, exp.Delete):
                text = f"DELETE FROM {rr.table(body.this)}" + (f" WHERE {rr.r(body.args['where'].this)}" if body.args.get("where") else "") + "."
            elif isinstance(body, exp.Update):
                sets = ", ".join(f"{rr.r(e.this)} = {rr.r(e.expression)}" for e in body.expressions)
                text = f"UPDATE {rr.table(body.this)} SET {sets}" + (f" WHERE {rr.r(body.args['where'].this)}" if body.args.get("where") else "") + "."
            else:
                src = body.expression
                tgt = body.this.this if isinstance(body.this, exp.Schema) else body.this
                if isinstance(src, exp.Select):
                    text = f"INSERT {rr.table(tgt)} FROM ( {rr.query(src)} )."
                else:
                    text = rr.bad(body, "INSERT ... VALUES (use a work area: INSERT dbtab FROM @wa)")
        except Exception:
            text = rr.bad(body, type(body).__name__)
        findings.append(finding(c, "abapt_dml", stmt=type(body).__name__.upper()))
        findings += rr.findings
        it["target_sql"] = text
        it["abap_sql"] = text
    it["findings"] = [f for f in it["findings"] if f["code"] not in ABAP_TARGET_DROP] + findings


# Findings about PostgreSQL (the carrier) that do not apply when the target is ABAP.
ABAP_TARGET_DROP = {"int_div", "int_div_literal", "div_to_typed", "sum_div", "nulls_order", "datetime_pattern", "decimal_default",
                    "decimal_unbounded", "cast_lenient_to_strict", "cast_strict_to_lenient", "like_case", "like_case_warn", "collation_eq",
                    "round_float", "unknown_function", "passthrough_function"}


def abap_outputs(items, order, c, fmt, head):
    by = {it["name"]: it for it in items}
    files = []
    if fmt == "cds":
        for n in order:
            it = by[n]
            if it.get("abap_cds"):
                nm = re.search(r"define view entity (\w+)", it["abap_cds"]).group(1).lower()
                files.append({"path": f"src/{nm}.ddls.asddls", "content": it["abap_cds"] + "\n"})
            elif it.get("abap_ddic"):
                nm = re.search(r"define table (\w+)", it["abap_ddic"]).group(1)
                files.append({"path": f"src/{nm}.tabl.astabldt", "content": it["abap_ddic"] + "\n"})
        rest = [by[n] for n in order if not by[n].get("abap_cds") and not by[n].get("abap_ddic") and by[n].get("abap_sql")]
        if rest:
            files.append({"path": "src/zcl_shiftproof_queries.clas.abap", "content": abap_class(rest, head)})
    else:
        lines = [f"* ABAP SQL, {head}", "* Requires AS ABAP 7.54 or newer (strict ABAP SQL syntax).",
                 "* Names starting with Z are CDS view entities and tables from the CDS output: create those first.",
                 "REPORT zshiftproof_queries.", "", "START-OF-SELECTION."]
        for n in order:
            it = by[n]
            if it.get("abap_ddic"):
                lines += [f"* Table {n}: create it in ABAP Development Tools as", *["*   " + l for l in it["abap_ddic"].split("\n")], ""]
                continue
            if it.get("abap_sql"):
                lines += [f"* {n}", *_wrap_abap(it["abap_sql"]), ""]
        files.append({"path": "zshiftproof_queries.prog.abap", "content": "\n".join(lines) + "\n"})
    return files


def abap_class(items, head):
    lines = [f"\"! Queries that cannot be CDS view entities, {head}", "CLASS zcl_shiftproof_queries DEFINITION PUBLIC FINAL CREATE PUBLIC.",
             "  PUBLIC SECTION.", "    METHODS run.", "ENDCLASS.", "", "CLASS zcl_shiftproof_queries IMPLEMENTATION.", "  METHOD run."]
    for it in items:
        lines += [f"    \" {it['name']}", *["  " + l for l in _wrap_abap(it["abap_sql"])], ""]
    lines += ["  ENDMETHOD.", "ENDCLASS."]
    return "\n".join(lines) + "\n"


_CLAUSE = re.compile(r"(?:FIELDS|WHERE|GROUP BY|HAVING|ORDER BY|INTO|APPENDING|UP TO|OFFSET|UNION(?: ALL| DISTINCT)?|"
                     r"(?:INNER|LEFT OUTER|RIGHT OUTER|CROSS) JOIN|SET)$")


def _wrap_abap(stmt, width=100):
    """One clause per line (FIELDS, WHERE, GROUP BY, ...), long clauses wrapped between words;
    never breaks inside a string literal or before a closing parenthesis."""
    words, cur, q, depth = [], "", False, 0
    for ch in stmt:
        if ch == "'":
            q = not q
        if not q:
            depth += (ch == "(") - (ch == ")")
        if ch == " " and not q:
            words.append((cur, depth))
            cur = ""
        else:
            cur += ch
    words.append((cur, depth))
    merged = []
    for w, d in words:
        if not w:
            continue
        if merged and (w[0] in "),"):
            merged[-1] = (merged[-1][0] + " " + w, merged[-1][1], merged[-1][2])
        else:
            merged.append((w, d, False))
    # clause keywords at the top level start a new line
    toks, i = [], 0
    while i < len(merged):
        w, d, _ = merged[i]
        two = w + " " + merged[i + 1][0] if i + 1 < len(merged) else ""
        three = two + " " + merged[i + 2][0] if i + 2 < len(merged) else ""
        if d == 0 and _CLAUSE.match(three or "-") and i:
            toks.append((three, True)); i += 3; continue
        if d == 0 and _CLAUSE.match(two or "-") and i:
            toks.append((two, True)); i += 2; continue
        if d == 0 and _CLAUSE.match(w) and i:
            toks.append((w, True)); i += 1; continue
        toks.append((w, False)); i += 1
    out, line = [], "  "
    for w, brk in toks:
        if line.strip() and (brk or len(line) + len(w) + 1 > width):
            out.append(line.rstrip())
            line = "    " if brk else "      "
        line += w + " "
    out.append(line.rstrip())
    return out
