# gemini-prices

The Gemini API reports no charge with its answers and gives no prices to an API key. OpenAmika therefore prices
calls to it from a reviewed table, `config/hosted_prices.json`, the way it prices Alibaba Model Studio from
`config/pricing.json`. This tool reads that table's numbers again from the place Google publishes them for programs:
the Cloud Billing Catalog.

You only need it to check or refresh the table. Using Gemini needs none of this.

## What you need

- A Google Cloud account, and a project with the **Cloud Billing API** enabled. Reading the catalog costs nothing.
- The `gcloud` CLI, signed in: `gcloud auth login`.

A Gemini API key is not enough: the catalog refuses it.

## Use

```
python contrib/gemini-prices/update_gemini_prices.py --project <your project id>
python contrib/gemini-prices/update_gemini_prices.py --project <your project id> --write
```

The first form shows what would change. The second writes `config/hosted_prices.json`. `--model gemini-3.7-flash` adds
a model to the list. Then read `git diff config/hosted_prices.json` before you commit: the table is reviewed, and
this tool only saves the typing.

## What it reads

For each model, the three standard text SKUs of the "Gemini API" service (`AEFD-7695-64FA`): input, cached input and
output tokens. Thinking is billed as output. It does not read the batch, flex or priority tiers, other kinds of
input, cache storage or grounding. A model whose three SKUs are not all found, each with one flat per-token price in
USD, is reported; the tool then writes nothing, since the table has one date for all of its prices, and exits with
status 1.

It asks `gcloud` for a short-lived access token, uses it for that run only, and stores and prints nothing of it.

## Announced changes

The catalog has no future prices (it refuses a time in the future). A change that Google has announced is entered by
hand from its [price page](https://aistudio.google.com/docs/pricing), as a row in the model's `changes`: `from` (the
day, counted in UTC) and the rates that change. The tool shows these rows and keeps them. Once the day has come, it
drops the row and takes the catalog's rates; a rate that it does not read (`cache_write`) stays in the entry as it
was, so check that one by hand when an input price changes.

Tests: `tests/test_gemini_prices.py`.
