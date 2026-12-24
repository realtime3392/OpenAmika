"""The reviewed price table for hosted APIs that list no prices (config/hosted_prices.json), how the OpenAI-compatible
transport uses it for a Gemini model, and the tool that reads the table again from Google's Cloud Billing Catalog. The
usage objects are real answers of Google's OpenAI-compatible endpoint; the SKUs are copied from the catalog."""
import contextlib
import copy
import datetime
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "brain"))
sys.path.insert(0, str(ROOT / "tests"))

import f_openrouter                                                                # noqa: E402
from _role_transports import Reply, roles                                          # noqa: E402
from f_compat import compat_role_config, load_compat_config, save_compat_config   # noqa: E402
from f_ollama import ANSWER_TOKENS                                                 # noqa: E402
from f_prices import ceiling, clean_price, price_cost, reviewed_model, snapshot_rates   # noqa: E402
from f_roles import short_answer                                                   # noqa: E402

spec = importlib.util.spec_from_file_location("update_gemini_prices", ROOT / "contrib/gemini-prices/update_gemini_prices.py")
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)

HOST = "generativelanguage.googleapis.com"
GEMINI = f"https://{HOST}/v1beta/openai"
TABLE = json.loads((ROOT / "config/hosted_prices.json").read_text(encoding="utf-8"))
# gemini-3.8-flash: its price through 2026, and the one Google announced for 2027
FLASH = {"input": 0.75, "cache_read": 0.075, "output": 3.75,
         "changes": [{"from": "2027-01-01", "input": 1.5, "cache_read": 0.15, "output": 7.5}]}


def utc(*when):
    return datetime.datetime(*when, tzinfo=datetime.timezone.utc)


def clock(now):
    """datetime.datetime as a module sees it, standing at `now`."""
    return type("Clock", (datetime.datetime,), {"now": classmethod(lambda cls, tz=None: now)})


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
                self.assertEqual(set(entry) - {"thinking_tokens", "cache_write", "changes"},
                                 {"input", "cache_read", "output", "skus"}, name)
                price = clean_price(entry)
                self.assertEqual([c["from"] for c in price.get("changes", [])], [c["from"] for c in entry.get("changes", [])], name)
                for rates in [price] + price.get("changes", []):
                    self.assertTrue(0 < rates["cache_read"] <= rates["input"] < rates["output"], name)
                    self.assertGreaterEqual(rates.get("cache_write", rates["input"]), rates["input"], name)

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


class DatedRateTests(unittest.TestCase):
    """A price that changes on an announced day: a call is priced at the rates in force when it was made."""
    USAGE = {"prompt_tokens": 10000, "prompt_tokens_details": {"cached_tokens": 4000}, "completion_tokens": 100, "total_tokens": 10500}

    def cost(self, model, *when):
        return price_cost(reviewed_model(TABLE, GEMINI, model)["price"], self.USAGE, utc(*when))

    def test_flash_doubles_on_the_first_of_january(self):
        before = (6000 * 0.75 + 4000 * 0.075 + 500 * 3.75) / 1e6
        for when, cost in (((2026, 12, 31), before), ((2026, 12, 31, 23, 59), before), ((2027, 1, 1), 2 * before),
                           ((2027, 1, 2), 2 * before), ((2027, 1, 13), 2 * before)):
            self.assertAlmostEqual(self.cost("gemini-3.8-flash", *when)[0], cost, places=12, msg=when)

    def test_gemini_4_input_is_booked_as_a_cache_write_from_the_twelfth_of_january(self):
        for model, rate_in, cached, out in (("gemini-4-argon", 4, 0.2, 20), ("gemini-4-carbon", 4, 0.2, 20),
                                            ("gemini-4-hydrogen", 1.5, 0.075, 7.5), ("gemini-4-neon", 3, 0.15, 15)):
            for when, factor in (((2027, 1, 1), 1), ((2027, 1, 11, 23, 59), 1), ((2027, 1, 12), 1.25), ((2027, 1, 13), 1.25)):
                cost, basis = self.cost(model, *when)
                self.assertAlmostEqual(cost, (6000 * rate_in * factor + 4000 * cached + 500 * out) / 1e6, places=12, msg=(model, when))
                rates = {"input": rate_in, "cache_read": cached, "output": out}
                self.assertEqual(basis["usd_per_million"], rates if factor == 1 else dict(rates, cache_write=rate_in * 1.25))

    def test_the_day_is_counted_in_utc(self):
        pacific = datetime.timezone(datetime.timedelta(hours=-8))
        for hour, rate in ((15, 0.75), (16, 1.5)):                       # 16:00 at UTC-8 is midnight UTC
            at = datetime.datetime(2026, 12, 31, hour, tzinfo=pacific)
            self.assertEqual(price_cost(FLASH, self.USAGE, at)[1]["usd_per_million"]["input"], rate)

    def test_a_change_names_only_what_changes_and_changes_add_up(self):
        price = clean_price({"input": 1, "cache_read": 0.1, "output": 2, "changes": [
            {"from": "2030-03-01", "output": 5}, {"from": "2030-02-01", "cache_write": 1.25},
            {"from": "soon", "input": 9}, {"from": "2030-04-01", "input": "9"},
            {"from": "2030-04-01", "cache_write": "9"}, {"from": "2030-04-01", "cache_read": -1}, {"from": "2030-04-01"}, None]})
        self.assertEqual(price["changes"], [
            {"from": "2030-02-01", "input": 1.0, "cache_read": 0.1, "output": 2.0, "cache_write": 1.25},
            {"from": "2030-03-01", "input": 1.0, "cache_read": 0.1, "output": 5.0, "cache_write": 1.25}])
        self.assertEqual(clean_price(price), price)

    def test_the_reservation_and_the_fallback_take_the_dearest_rates_listed(self):
        self.assertEqual(ceiling(FLASH), {"input": 1.5, "output": 7.5})
        self.assertEqual(snapshot_rates({"transport": "openai_compat", "price": FLASH}), {"input": 1.5, "output": 7.5, "cache_read": 0.15})
        neon = reviewed_model(TABLE, GEMINI, "gemini-4-neon")["price"]
        self.assertEqual(ceiling(neon), {"input": 3.75, "output": 15})
        self.assertEqual(snapshot_rates({"transport": "openai_compat", "price": neon}), {"input": 3.75, "output": 15, "cache_read": 0.15})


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

    def test_a_call_reaches_the_ledger_at_the_price_of_its_day(self):
        with tempfile.TemporaryDirectory() as folder:
            made = roles(Path(folder) / "her", compat_base=GEMINI)
            try:
                (made.root / "config/hosted_prices.json").write_text(json.dumps(TABLE), encoding="utf-8")
                save_compat_config(made.root, {"base_url": GEMINI, "models": [{"name": "models/gemini-3.8-flash"}]})
                made.manager.reload_compat()
                made.http.script = lambda url, body: Reply({
                    "model": "models/gemini-3.8-flash", "usage": {"completion_tokens": 1, "prompt_tokens": 8, "total_tokens": 66},
                    "choices": [{"message": {"role": "assistant", "content": "1"}, "finish_reason": "stop"}]})
                cost = (8 * 0.75 + 58 * 3.75) / 1e6
                for now, expected in ((utc(2026, 12, 31, 23, 59), cost), (utc(2027, 1, 1), 2 * cost), (utc(2027, 1, 2), 2 * cost)):
                    with patch.object(f_openrouter, "datetime", clock(now)):       # one process that runs over the change
                        made.g["F_ROLE_COMPLETE"]("surface", [{"role": "user", "content": "u"}],
                                                  option="surface:compat:models/gemini-3.8-flash")
                    with made.meter.read_connection() as conn:
                        row = conn.execute("SELECT * FROM requests ORDER BY rowid DESC").fetchone()
                    self.assertAlmostEqual(row["cost_usd"], expected, places=12, msg=now)
                    self.assertEqual((row["status"], row["cost_source"]), ("complete", "price_table"))
                    self.assertGreater(row["reservation_usd"], row["cost_usd"])
            finally:
                made.memory.close()

    def test_a_call_that_broke_off_is_estimated_not_booked_at_zero(self):
        with tempfile.TemporaryDirectory() as folder:
            made = roles(Path(folder) / "her", compat_base=GEMINI)
            try:
                (made.root / "config/hosted_prices.json").write_text(json.dumps(TABLE), encoding="utf-8")
                save_compat_config(made.root, {"base_url": GEMINI, "models": [{"name": "models/gemini-4-neon"}]})
                made.manager.reload_compat()
                finished = Reply({"model": "models/gemini-4-neon", "usage": {"completion_tokens": 1, "prompt_tokens": 1000, "total_tokens": 1066},
                                  "choices": [{"message": {"role": "assistant", "content": "1"}, "finish_reason": "stop"}]})

                def call():
                    made.g["F_ROLE_COMPLETE"]("surface", [{"role": "user", "content": "u"}], option="surface:compat:models/gemini-4-neon")
                made.http.script = lambda url, body: finished
                call()
                made.http.script = lambda url, body: ConnectionResetError("broke off")
                with self.assertRaises(ConnectionResetError):
                    call()
                with made.meter.read_connection() as conn:
                    row = conn.execute("SELECT * FROM requests ORDER BY rowid DESC").fetchone()
                self.assertEqual((row["status"], row["cost_usd"], row["cost_source"], row["estimate_basis"]),
                                 ("unknown", None, "unavailable", "recent_mean"))
                # the input of the finished call, at the dearest input rate listed (a cache write)
                self.assertAlmostEqual(row["estimated_unrecorded_usd"], 1000 * 3.75 / 1e6, places=12)
            finally:
                made.memory.close()


class CatalogToolTests(unittest.TestCase):
    def test_the_three_standard_text_skus_make_a_price(self):
        rates, missing = tool.rates_from_skus(SKUS, "gemini-3.8-flash")
        self.assertEqual(missing, [])
        listed = TABLE["servers"][HOST]["models"]["gemini-3.8-flash"]
        self.assertEqual(rates, {key: listed[key] for key in ("input", "cache_read", "output", "skus")})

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
        unnamed, later = sku("x", "d", 1e-6), sku("x", "d", 1e-6)
        del unnamed["pricingInfo"][0]["pricingExpression"]["tieredRates"][0]["unitPrice"]["currencyCode"]
        later["pricingInfo"][0]["pricingExpression"]["tieredRates"][0]["startUsageAmount"] = 1000     # free up to there
        self.assertIsNone(tool.usd_per_million(unnamed))
        self.assertIsNone(tool.usd_per_million(later))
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

    def test_a_refresh_keeps_a_coming_change_and_retires_a_past_one(self):
        table = copy.deepcopy(TABLE)
        server = table["servers"][HOST]
        january = {"from": "2027-01-01", "input": 1.5, "cache_read": 0.15, "output": 7.5}
        march = {"from": "2027-03-01", "output": 16.0}
        entry = {"input": 0.75, "cache_read": 0.075, "output": 3.75, "skus": server["models"]["gemini-3.8-flash"]["skus"],
                 "changes": [january, {"from": "2027-01-12", "cache_write": 3.75}, march]}
        server["models"] = {"gemini-3.8-flash": entry}

        def refresh(day, scale):
            """The entry after a --write on that day with the catalog's rates scaled, and what the tool said."""
            rows = [sku(row["skuId"], row["description"], rate * scale * 1e-6) for row, rate in zip(SKUS, (0.75, 0.075, 3.75))]
            today = SimpleNamespace(datetime=clock(utc(*day)), timezone=datetime.timezone)
            with tempfile.TemporaryDirectory() as folder:
                file, skus = Path(folder) / "prices.json", Path(folder) / "skus.jsonl"
                file.write_text(json.dumps(table), encoding="utf-8")
                skus.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
                with patch.object(tool, "FILE", file), patch.object(tool, "datetime", today), \
                        contextlib.redirect_stdout(io.StringIO()) as said, \
                        patch.object(sys, "argv", ["tool", "--project", "p", "--skus", str(skus), "--write"]):
                    self.assertEqual(tool.main(), 0)
                return json.loads(file.read_text(encoding="utf-8"))["servers"][HOST]["models"]["gemini-3.8-flash"], said.getvalue()
        kept, said = refresh((2026, 12, 31), 1)
        self.assertEqual(kept, entry)
        self.assertIn("2027-01-01", said)                                 # what the catalog cannot confirm is shown
        # two changes have come: the catalog's rates win, the one it does not list stays, the third still waits
        self.assertEqual(refresh((2027, 1, 12), 4)[0], {"input": 3.0, "cache_read": 0.3, "output": 15.0, "cache_write": 3.75,
                                                       "skus": entry["skus"], "changes": [march]})
        self.assertNotIn("changes", refresh((2027, 3, 1), 4)[0])


if __name__ == "__main__":
    unittest.main()
