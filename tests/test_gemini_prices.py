"""The reviewed price table for hosted APIs that list no prices (config/hosted_prices.json), how the OpenAI-compatible
transport uses it for a Gemini model, and the tool that reads the table again from Google's Cloud Billing Catalog. The
usage objects are real answers of Google's OpenAI-compatible endpoint; the SKUs are copied from the catalog."""
import contextlib
import copy
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "brain"))
sys.path.insert(0, str(ROOT / "tests"))

from _role_transports import Reply, roles                                          # noqa: E402
from f_compat import compat_role_config, load_compat_config, save_compat_config   # noqa: E402
from f_ollama import ANSWER_TOKENS                                                 # noqa: E402
from f_prices import price_cost, reviewed_model                                    # noqa: E402
from f_roles import short_answer                                                   # noqa: E402

spec = importlib.util.spec_from_file_location("update_gemini_prices", ROOT / "contrib/gemini-prices/update_gemini_prices.py")
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)

HOST = "generativelanguage.googleapis.com"
GEMINI = f"https://{HOST}/v1beta/openai"
TABLE = json.loads((ROOT / "config/hosted_prices.json").read_text(encoding="utf-8"))
FLASH = {"input": 0.75, "cache_read": 0.075, "output": 3.75}                    # gemini-3.8-flash


def sku(sku_id, description, usd_per_token, unit="count", tiers=1):
    return {"skuId": sku_id, "description": description, "pricingInfo": [{"pricingExpression": {
        "usageUnit": unit, "tieredRates": [{"startUsageAmount": 0, "unitPrice": {
            "currencyCode": "USD", "units": "0", "nanos": round(usd_per_token * 1e9)}}] * tiers}}]}


SKUS = [sku("4F40-96C8-648E", "Generate content input token count gemini 3.8 flash text", 0.75e-6),
        sku("A1C3-9773-AA71", "Generate content cached input token count gemini 3.8 flash text", 0.075e-6),
        sku("C5EE-B267-EE7E", "Generate content output token count gemini 3.8 flash text", 3.75e-6),
        sku("8941-08A5-3D90", "Generate content input token count gemini 3.8 flash text flex", 0.375e-6),
        sku("66F0-401E-0336", "Generate content input token count gemini 3.8 flash text batch", 0.375e-6),
        sku("25D2-14F6-B4CC", "Generate content input token count gemini 4 neon text", 3e-6),
        sku("D4AA-2AC4-00B7", "Generate content input token count gemini 3.8 flash image", 0.75e-6),
        sku("0000-0000-0000", "Generate content cached content storage token hours gemini 3.8 flash", 1e-6, unit="h")]


class ReviewedTableTests(unittest.TestCase):
    def test_the_shipped_table_is_well_formed(self):
        self.assertEqual(TABLE["unit"], "USD per million tokens")
        for host, server in TABLE["servers"].items():
            self.assertEqual(host, host.lower())
            self.assertTrue(server["base_url"].startswith("https://" + host + "/"))
            for key in ("provider", "price_source", "price_date"):
                self.assertTrue(server[key], key)
            for name, entry in server["models"].items():
                self.assertEqual(set(entry) - {"thinking_tokens"}, {"input", "cache_read", "output", "skus"}, name)
                self.assertTrue(0 < entry["cache_read"] <= entry["input"] < entry["output"], name)

    def test_a_server_is_matched_by_its_host_over_https(self):
        for name in ("gemini-3.8-flash", "models/gemini-3.8-flash"):                # the second as Google lists it
            self.assertEqual(reviewed_model(TABLE, GEMINI, name), {"price": FLASH, "thinking_tokens": 4096})
        self.assertIsNotNone(reviewed_model(TABLE, "HTTPS://GenerativeLanguage.GoogleAPIs.com/v1beta/openai", "gemini-4-neon"))
        for other in (f"http://{HOST}/v1beta/openai", "https://api.example.com/v1", f"https://{HOST}.example.com/v1"):
            self.assertIsNone(reviewed_model(TABLE, other, "gemini-3.8-flash"), other)
        for name in ("gemini-3.7-flash", "", None):
            self.assertIsNone(reviewed_model(TABLE, GEMINI, name), name)
        for odd in (None, [], {}, {"servers": []}, {"servers": {HOST: {"models": {"gemini-3.8-flash": {"input": 1}}}}}):
            self.assertIsNone(reviewed_model(odd, GEMINI, "gemini-3.8-flash"), odd)

    def test_a_models_own_thinking_budget_wins_over_the_servers(self):
        price = {"input": 1, "output": 2}
        table = {"servers": {"h.example.com": {"thinking_tokens": 1000, "models": {
            "a": price, "b": dict(price, thinking_tokens=3000), "c": dict(price, thinking_tokens=True)}}}}
        self.assertEqual([reviewed_model(table, "https://h.example.com/v1", name)["thinking_tokens"] for name in "abc"],
                         [1000, 3000, 0])

    def test_real_gemini_answers_are_priced_with_thinking_as_output(self):
        # a short call to a thinking model: 57 thinking tokens appear only in total_tokens
        self.assertAlmostEqual(price_cost(FLASH, {"completion_tokens": 1, "prompt_tokens": 8, "total_tokens": 66})[0],
                               (8 * 0.75 + 58 * 3.75) / 1e6)
        # the same long prompt again: most of it is cached input
        usage = {"completion_tokens": 0, "prompt_tokens": 15836, "prompt_tokens_details": {"cached_tokens": 13785}, "total_tokens": 15897}
        self.assertAlmostEqual(price_cost(FLASH, usage)[0], (2051 * 0.75 + 13785 * 0.075 + 61 * 3.75) / 1e6)


class TransportTests(unittest.TestCase):
    """A Gemini model as a role option: its price and its thinking budget come from the table."""

    def compat(self, **doc):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "config").mkdir()
            (root / "config/hosted_prices.json").write_text(json.dumps(TABLE), encoding="utf-8")
            save_compat_config(root, {"base_url": GEMINI, "detected_at": "t", **doc})
            return load_compat_config(root)

    def test_a_listed_model_is_priced_and_no_other(self):
        compat = self.compat(models=[{"name": "models/gemini-3.8-flash"}, {"name": "models/gemini-3.7-flash"}])
        self.assertEqual(compat_role_config(compat, "models/gemini-3.8-flash", "surface")["price"], FLASH)
        self.assertNotIn("price", compat_role_config(compat, "models/gemini-3.7-flash", "surface"))
        self.assertNotIn("reviewed", json.dumps(compat))                # a detect saves the config, not the table

    def test_a_published_price_wins(self):
        compat = self.compat(models=[{"name": "models/gemini-3.8-flash"}],
                             prices={"models/gemini-3.8-flash": {"input": 2.0, "output": 10.0}})
        self.assertEqual(compat_role_config(compat, "models/gemini-3.8-flash", "surface")["price"],
                         {"input": 2.0, "cache_read": 2.0, "output": 10.0})

    def test_an_entry_is_judged_by_its_own_server(self):
        compat = self.compat(base_url="https://api.example.com/v1", models=[
            {"name": "models/gemini-3.8-flash"},
            {"name": "gemini", "served_name": "models/gemini-3.8-flash", "base_url": GEMINI}])
        self.assertNotIn("price", compat_role_config(compat, "models/gemini-3.8-flash", "surface"))
        self.assertEqual(compat_role_config(compat, "gemini", "surface")["price"], FLASH)

    def test_a_listed_model_gets_the_thinking_budget(self):
        compat = self.compat(models=[
            {"name": "models/gemini-4-hydrogen"}, {"name": "models/gemini-3.7-flash"},
            {"name": "tuned", "served_name": "models/gemini-4-hydrogen", "thinking_tokens": 500},
            {"name": "none", "served_name": "models/gemini-4-hydrogen", "thinking_tokens": 0},
            {"name": "elsewhere", "served_name": "models/gemini-4-hydrogen", "base_url": "http://box:8610/v1"}])
        extra = {m["name"]: compat_role_config(compat, m["name"], "surface")["max_tokens"] - ANSWER_TOKENS["surface"]
                 for m in compat["models"]}
        self.assertEqual(extra, {"models/gemini-4-hydrogen": 4096, "models/gemini-3.7-flash": 0, "tuned": 500, "none": 0,
                                 "elsewhere": 0})

    def test_a_short_answer_keeps_the_room_a_listed_model_thinks_in(self):
        compat = self.compat(models=[{"name": "models/gemini-4-hydrogen"}, {"name": "models/gemini-3.7-flash"}])
        thinks = compat_role_config(compat, "models/gemini-4-hydrogen", "surface")
        self.assertIs(short_answer(thinks, 16, compat), thinks)
        self.assertEqual(short_answer(compat_role_config(compat, "models/gemini-3.7-flash", "surface"), 16, compat)["max_tokens"], 16)

    def test_a_call_reaches_the_ledger_at_the_tables_price(self):
        with tempfile.TemporaryDirectory() as folder:
            made = roles(Path(folder) / "her", compat_base=GEMINI)
            try:
                (made.root / "config/hosted_prices.json").write_text(json.dumps(TABLE), encoding="utf-8")
                save_compat_config(made.root, {"base_url": GEMINI, "models": [{"name": "models/gemini-3.8-flash"}]})
                made.manager.reload_compat()
                made.http.script = lambda url, body: Reply({
                    "model": "models/gemini-3.8-flash", "usage": {"completion_tokens": 1, "prompt_tokens": 8, "total_tokens": 66},
                    "choices": [{"message": {"role": "assistant", "content": "1"}, "finish_reason": "stop"}]})
                made.g["F_ROLE_COMPLETE"]("surface", [{"role": "user", "content": "u"}], option="surface:compat:models/gemini-3.8-flash")
                with made.meter.read_connection() as conn:
                    row = conn.execute("SELECT * FROM requests").fetchone()
                self.assertAlmostEqual(row["cost_usd"], (8 * 0.75 + 58 * 3.75) / 1e6)
                self.assertEqual((row["status"], row["cost_source"]), ("complete", "price_table"))
                self.assertGreater(row["reservation_usd"], row["cost_usd"])
            finally:
                made.memory.close()


class CatalogToolTests(unittest.TestCase):
    def test_the_three_standard_text_skus_make_a_price(self):
        rates, missing = tool.rates_from_skus(SKUS, "gemini-3.8-flash")
        self.assertEqual(missing, [])
        self.assertEqual(rates, TABLE["servers"][HOST]["models"]["gemini-3.8-flash"])

    def test_a_model_without_all_three_is_not_priced(self):
        rates, missing = tool.rates_from_skus(SKUS, "gemini-4-neon")
        self.assertIsNone(rates)
        self.assertEqual(len(missing), 2)
        self.assertEqual(tool.rates_from_skus(SKUS + [SKUS[0]], "gemini-3.8-flash")[0], None)       # two SKUs match: ambiguous
        self.assertEqual(tool.rates_from_skus([], "gemini-3.8-flash")[0], None)

    def test_only_a_flat_per_token_price_in_usd_counts(self):
        self.assertEqual(tool.usd_per_million(SKUS[0]), 0.75)
        self.assertIsNone(tool.usd_per_million(SKUS[-1]))                                              # priced per hour
        self.assertIsNone(tool.usd_per_million(sku("x", "d", 1e-6, tiers=2)))
        euro = sku("x", "d", 1e-6)
        euro["pricingInfo"][0]["pricingExpression"]["tieredRates"][0]["unitPrice"]["currencyCode"] = "EUR"
        self.assertIsNone(tool.usd_per_million(euro))
        self.assertIsNone(tool.usd_per_million({}))

    def test_it_writes_only_when_asked_and_only_when_every_model_was_priced(self):
        table = copy.deepcopy(TABLE)
        server = table["servers"][HOST]
        server.update(price_date="2000-01-01", models={"gemini-3.8-flash": dict(server["models"]["gemini-3.8-flash"], input=9.0, thinking_tokens=99)})
        with tempfile.TemporaryDirectory() as folder:
            file, skus = Path(folder) / "prices.json", Path(folder) / "skus.jsonl"
            file.write_text(json.dumps(table), encoding="utf-8")
            skus.write_text("\n".join(json.dumps(row) for row in SKUS), encoding="utf-8")

            def run(*more):
                with patch.object(tool, "FILE", file), contextlib.redirect_stdout(io.StringIO()), \
                        patch.object(sys, "argv", ["tool", "--project", "p", "--skus", str(skus), *more]):
                    status = tool.main()
                return status, json.loads(file.read_text(encoding="utf-8"))
            self.assertEqual(run(), (0, table))
            self.assertEqual(run("--write", "--model", "gemini-4-neon"), (1, table))
            status, written = run("--write")
            entry = written["servers"][HOST]["models"]["gemini-3.8-flash"]
            self.assertEqual((status, entry["input"], entry["thinking_tokens"]), (0, 0.75, 99))
            self.assertNotEqual(written["servers"][HOST]["price_date"], "2000-01-01")


if __name__ == "__main__":
    unittest.main()
