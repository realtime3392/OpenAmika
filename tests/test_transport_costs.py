"""What each role transport reserves before a call and books after it, through the real clients, the role manager and the
usage ledger, with a stand-in HTTP layer (_role_transports). The expected amounts are worked out here from the reviewed
prices and the request that was sent, so a change in how one transport is priced cannot move another's unseen."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _role_transports import ALIBABA_MODEL, OR_MODEL, Reply, pricing, roles          # noqa: E402

HOSTED = "https://api.example.com/v1"
MESSAGES = [{"role": "system", "content": "You answer with a number."}, {"role": "user", "content": "你好, how sure are you?"}]
ZERO = {"input": 0.0, "output": 0.0, "cache_read": 0.0}


class TransportCosts(unittest.TestCase):
    def machinery(self, **options):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        made = roles(Path(folder.name) / "her", **options)
        self.addCleanup(made.memory.close)
        return made

    def call(self, made, option):
        """One metered call on a surface option: (the ledger's row, its config, the body that was sent)."""
        made.g["F_ROLE_COMPLETE"]("surface", MESSAGES, option=option)
        with made.meter.read_connection() as conn:
            row = dict(conn.execute("SELECT * FROM requests ORDER BY rowid DESC").fetchone())
        self.assertEqual((row["status"], row["usage_complete"], row["pricing_status"]), ("complete", 1, "priced"))
        row["rates"] = json.loads(row["pricing_json"])["rates"]
        return row, made.manager.options["surface"][option]["config"], made.http.chats()[-1]["body"]

    def bound(self, body, rate_in, tokens_out, rate_out):
        size = len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        return ((size + 4096) * rate_in + tokens_out * rate_out) / 1e6 * 1.10 + 0.00001

    def test_openrouter_reserves_at_its_ceiling_and_books_the_reported_charge(self):
        made = self.machinery()
        for option in ("or:surface", "surface:or-think"):
            row, config, body = self.call(made, option)
            rate_in, rate_out = config["reservation_input_rate"], config["max_price"]["completion"]
            self.assertGreater(min(rate_in, rate_out), 0)
            self.assertAlmostEqual(row["reservation_usd"], self.bound(body, rate_in, body["max_tokens"], rate_out), places=12)
            self.assertEqual((row["model"], row["cost_usd"], row["cost_source"]), (OR_MODEL, 0.00006, "provider_reported"))
            self.assertEqual(row["rates"], {"input": rate_in, "output": rate_out, "cache_read": rate_in,
                                            "cache_write_5m": rate_in, "cache_write_1h": rate_in})

    def test_model_studio_reserves_at_its_ceiling_and_books_from_the_reviewed_table(self):
        made = self.machinery()
        listed = pricing()["models"][ALIBABA_MODEL]
        for option in ("surface:alibaba", "surface:alibaba-think"):
            row, config, body = self.call(made, option)
            thinking = option.endswith("think")
            rate_out = listed.get("output_thinking", listed["output"]) if thinking else listed["output"]
            self.assertAlmostEqual(row["reservation_usd"], self.bound(
                body, config["max_price"]["prompt"], config["output_cap_total"], config["max_price"]["completion"]), places=12)
            self.assertAlmostEqual(row["cost_usd"], (400 * listed["input"] + 3 * rate_out) / 1e6, places=12)
            self.assertEqual((row["model"], row["cost_source"]), (ALIBABA_MODEL, "price_table"))
            self.assertEqual(row["rates"], {"input": listed["input"], "cache_read": listed.get("cache_read", listed["input"]),
                                            "output": max(listed["output"], listed.get("output_thinking", 0))})

    def test_ollama_and_a_server_of_your_own_cost_nothing(self):
        made = self.machinery()
        for option in ("surface:ollama:qwen2.5:7b", "surface:compat:fast"):
            row, _, _ = self.call(made, option)
            self.assertEqual((row["cost_usd"], row["rates"], row["cost_source"]), (0.0, ZERO, "snapshot_rates"), option)
            self.assertEqual(row["reservation_usd"], 0.00001, option)

    def test_a_hosted_server_without_a_known_price_costs_what_it_reports(self):
        made = self.machinery(compat_base=HOSTED)
        usage = {"prompt_tokens": 400, "completion_tokens": 3}
        for extra, cost, source in (({}, 0.0, "snapshot_rates"), ({"cost_in_usd_ticks": 2500000}, 0.00025, "provider_reported"),
                                    ({"cost": 0.002}, 0.002, "provider_reported")):
            made.http.script = lambda url, body: Reply({"model": body["model"], "usage": dict(usage, **extra), "choices": [
                {"message": {"role": "assistant", "content": "0.8"}, "finish_reason": "stop"}]})
            row, _, _ = self.call(made, "surface:compat:fast")
            self.assertEqual((row["cost_usd"], row["cost_source"], row["reservation_usd"], row["rates"]),
                             (cost, source, 0.00001, ZERO))


if __name__ == "__main__":
    unittest.main()
