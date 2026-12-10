# Northbay Retail: a sample PostgreSQL warehouse

A small, made-up retail warehouse used to demonstrate Shiftproof: four source tables (`orders`,
`customers`, `order_items`, `products`), staging views, marts, reports and one PL/pgSQL function.
It is written the way PostgreSQL and Redshift teams write SQL, including the habits that change
meaning on another engine: `::numeric` casts, `EXTRACT(DOW ...)`, integer division.

`../prove.py` loads the same data into PostgreSQL and Spark, converts every view twice (a plain
conversion and Shiftproof) and compares the answers of both engines. Its last result is in
`../proof.json`; the demo page shows it.
