#!/usr/bin/env python3
"""Read the Gemini API's list prices again from Google's Cloud Billing Catalog, into config/hosted_prices.json.

The Gemini API gives no prices to an API key, so OpenAmika prices its calls from a reviewed table. This script
refreshes that table for whoever has a Google Cloud account. It needs the gcloud CLI, signed in, and a project with
the Cloud Billing API enabled:

    gcloud auth login
    python contrib/gemini-prices/update_gemini_prices.py --project <your project id>            # shows the changes
    python contrib/gemini-prices/update_gemini_prices.py --project <your project id> --write    # and writes them

It asks gcloud for a short-lived access token, uses it for this run only, and stores and prints nothing of it. It
prices the models already listed in the file; --model adds one. A model whose three standard text SKUs (input,
cached input, output) are not all found is reported, nothing is written then (the file has one date for all of its
prices), and the exit status is 1. The catalog shows no future prices: an announced change ("changes" in the file) is
kept until its day has come, and is entered by hand from Google's price page. Read the result before committing it:
`git diff config/hosted_prices.json`.
"""
import argparse
import datetime
import json
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SERVICE = "AEFD-7695-64FA"                 # "Gemini API" in the Cloud Billing Catalog
SERVER = "generativelanguage.googleapis.com"
FILE = Path(__file__).resolve().parents[2] / "config" / "hosted_prices.json"
# The standard text SKUs are described exactly like this, with the model's name in words ("gemini 3.8 flash").
DESCRIPTIONS = {"input": "generate content input token count {} text",
                "cache_read": "generate content cached input token count {} text",
                "output": "generate content output token count {} text"}


def usd_per_million(sku):
    """The price of a per-token SKU with one flat rate, in USD per million tokens; None for any other SKU."""
    try:
        expression = sku["pricingInfo"][0]["pricingExpression"]
        tiers = expression["tieredRates"]
        if expression.get("usageUnit") != "count" or len(tiers) != 1 or tiers[0].get("startUsageAmount"):
            return None
        price = tiers[0]["unitPrice"]
        if price.get("currencyCode") != "USD":
            return None
        return round((int(price.get("units", 0)) + price.get("nanos", 0) / 1e9) * 1e6, 6)
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def rates_from_skus(skus, model):
    """({input, cache_read, output, skus}, []) for a model such as "gemini-3.8-flash", or (None, what is missing)."""
    words = model.replace("-", " ").lower()
    found, missing = {}, []
    for rate, pattern in DESCRIPTIONS.items():
        wanted = pattern.format(words)
        matches = [s for s in skus if " ".join(str(s.get("description", "")).lower().replace("_", " ").split()) == wanted]
        price = usd_per_million(matches[0]) if len(matches) == 1 else None
        if price is None:
            missing.append(f"{rate}: {len(matches)} SKU(s) described '{wanted}' with one flat per-token price")
        else:
            found[rate] = (price, matches[0]["skuId"])
    if missing:
        return None, missing
    return {**{rate: price for rate, (price, _) in found.items()}, "skus": {rate: sku for rate, (_, sku) in found.items()}}, []


def retire_changes(entry, today):
    """An entry without the dated changes that have come. What they set stays, until the catalog's rates replace it."""
    changes = sorted(entry.get("changes", []), key=lambda change: change["from"])
    kept = {key: value for key, value in entry.items() if key != "changes"}
    for change in changes:
        if change["from"] <= today:
            kept.update((key, value) for key, value in change.items() if key != "from")
    coming = [change for change in changes if change["from"] > today]
    return {**kept, "changes": coming} if coming else kept


def fetch_skus(token, project):
    skus, page = [], ""
    while True:
        query = urllib.parse.urlencode({"pageSize": 5000, **({"pageToken": page} if page else {})})
        request = urllib.request.Request(f"https://cloudbilling.googleapis.com/v1/services/{SERVICE}/skus?{query}",
                                         headers={"Authorization": "Bearer " + token, "x-goog-user-project": project})
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                answer = json.load(response)
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", "replace").replace(token, "<token>")[:300]
            raise SystemExit(f"The Cloud Billing Catalog answered HTTP {error.code}: {detail}")
        skus += answer.get("skus", [])
        page = answer.get("nextPageToken", "")
        if not page:
            return skus


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--project", required=True, help="a Google Cloud project with the Cloud Billing API enabled")
    parser.add_argument("--model", action="append", default=[], help="also price this model (for example gemini-3.7-flash)")
    parser.add_argument("--skus", help="read the SKUs from this JSON-lines file and ask nothing of Google")
    parser.add_argument("--write", action="store_true", help="write config/hosted_prices.json (default: only show)")
    args = parser.parse_args()
    doc = json.loads(FILE.read_text(encoding="utf-8"))
    server = doc["servers"][SERVER]
    if args.skus:
        skus = [json.loads(line) for line in Path(args.skus).read_text(encoding="utf-8").splitlines() if line.strip()]
    else:
        got = subprocess.run(["gcloud", "auth", "print-access-token"], capture_output=True, text=True, shell=sys.platform == "win32")
        token = got.stdout.strip()
        if got.returncode or not token:
            raise SystemExit("gcloud gave no access token: run `gcloud auth login` first")
        skus = fetch_skus(token, args.project)
    print(f"{len(skus)} SKUs read")
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    changed, failed = False, False
    for model in sorted(set(server["models"]) | set(args.model)):
        rates, missing = rates_from_skus(skus, model)
        old = server["models"].get(model)
        # what else an entry says (its own thinking_tokens, a coming change) stays
        entry = {**retire_changes(old or {}, today), **(rates or {})}
        if rates is None:
            failed = True
            print(f"{model}: NOT priced")
            for line in missing:
                print("   " + line)
        elif entry == old:
            print(f"{model}: unchanged ({rates['input']} in, {rates['cache_read']} cached, {rates['output']} out)")
        else:
            changed = True
            before = "new" if old is None else f"was {old.get('input')} in, {old.get('cache_read')} cached, {old.get('output')} out"
            print(f"{model}: {rates['input']} in, {rates['cache_read']} cached, {rates['output']} out ({before})")
            server["models"][model] = entry
        for change in entry.get("changes", []):
            print(f"   announced, not in the catalog: {json.dumps(change)}")
    if changed and args.write and not failed:
        server["price_date"] = doc["snapshot_date"] = today
        FILE.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
        print(f"wrote {FILE}: read `git diff` before committing")
    elif changed:
        print("not written: " + ("not every model could be priced" if failed else "run again with --write"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
