"""f_prices: a server's published prices, the cost and the reservation worked out from them, and the usage meter's
fallback rates. The usage objects and charges are real answers from xAI's API and from Google's OpenAI-compatible
endpoint, shortened to the fields that matter. What every transport reserves and books: test_transport_costs.py."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "brain"))

from f_prices import (billed_tokens, ceiling, clean_price, price_bound, price_cost, published_price,   # noqa: E402
                      snapshot_rates)

# One row of xAI's GET /v1/models, as answered: ticks per token, 10**10 ticks to the dollar.
GROK = {"id": "grok-4.3", "prompt_text_token_price": 12500, "cached_prompt_text_token_price": 2000,
        "completion_text_token_price": 25000, "prompt_text_token_price_long_context": 25000,
        "cached_prompt_text_token_price_long_context": 4000, "completion_text_token_price_long_context": 50000,
        "long_context_threshold": 200000, "context_length": 1000000}
PRICE = {"input": 1.25, "cache_read": 0.2, "output": 2.5,
         "long_context": {"input": 2.5, "cache_read": 0.4, "output": 5.0, "above": 200000}}


def xai(prompt, cached, completion, reasoning):
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion + reasoning,
            "prompt_tokens_details": {"text_tokens": prompt, "cached_tokens": cached},
            "completion_tokens_details": {"reasoning_tokens": reasoning}}


class PublishedPriceTests(unittest.TestCase):
    def test_a_listed_row_becomes_usd_per_million(self):
        self.assertEqual(published_price(GROK), PRICE)

    def test_a_row_without_prices_has_none(self):
        for row in (None, {}, {"id": "m"}, {"id": "grok-imagine-image", "context_length": 16000},
                    dict(GROK, prompt_text_token_price="12500"), dict(GROK, completion_text_token_price=True),
                    dict(GROK, prompt_text_token_price=-1), dict(GROK, completion_text_token_price=10 ** 400)):
            self.assertIsNone(published_price(row), row)

    def test_missing_parts_fall_back(self):
        plain = {k: v for k, v in GROK.items() if "long_context" not in k and "cached" not in k}
        self.assertEqual(published_price(plain), {"input": 1.25, "cache_read": 1.25, "output": 2.5})

    def test_a_saved_price_is_checked_when_read(self):
        self.assertEqual(clean_price(PRICE), PRICE)
        self.assertEqual(clean_price({"input": 1, "output": 2}), {"input": 1.0, "cache_read": 1.0, "output": 2.0})
        for entry in (None, [], {}, {"input": 1}, {"input": "1", "output": 2}, {"input": -1, "output": 2},
                      {"input": float("nan"), "output": 2}):
            self.assertIsNone(clean_price(entry), entry)
        self.assertNotIn("long_context", clean_price(dict(PRICE, long_context={"input": 1, "above": 5})))


class CostTests(unittest.TestCase):
    def test_the_published_prices_give_the_charge_xai_reported(self):
        # (usage, the cost_in_usd_ticks xAI put in the same answer): a model that thinks, and one that does not
        for usage, ticks in ((xai(199, 128, 1, 99), 3643500), (xai(14218, 128, 1, 570), 190656000),
                             (xai(14218, 128, 1, 551), 190181000), (xai(191, 128, 1, 0), 1068500),
                             (xai(14210, 128, 1, 0), 176306000), (xai(14210, 14208, 1, 0), 28466000)):
            self.assertAlmostEqual(price_cost(PRICE, usage)[0], ticks / 10 ** 10, places=12)

    def test_the_basis_says_what_the_amount_is_made_of(self):
        self.assertEqual(price_cost(PRICE, xai(199, 128, 1, 99))[1],
                         {"prompt_tokens": 199, "cached_tokens": 128, "output_tokens": 100,
                          "usd_per_million": {"input": 1.25, "cache_read": 0.2, "output": 2.5}})

    def test_thinking_is_output_wherever_the_provider_counts_it(self):
        self.assertEqual(billed_tokens(xai(199, 128, 1, 99)), (199, 128, 100))             # beside completion_tokens
        self.assertEqual(billed_tokens({"prompt_tokens": 8, "completion_tokens": 1, "total_tokens": 66}), (8, 0, 58))
        self.assertEqual(billed_tokens({"prompt_tokens": 9, "completion_tokens": 40, "total_tokens": 49,
                                        "completion_tokens_details": {"reasoning_tokens": 30}}), (9, 0, 40))
        self.assertEqual(billed_tokens({"prompt_tokens": 15836, "completion_tokens": 3, "total_tokens": 15839,
                                        "prompt_tokens_details": {"cached_tokens": 12260}}), (15836, 12260, 3))
        self.assertEqual(billed_tokens({"prompt_tokens": 5, "completion_tokens": 2}), (5, 0, 2))
        self.assertEqual(billed_tokens(None), (0, 0, 0))
        self.assertEqual(billed_tokens({"prompt_tokens": 5, "prompt_tokens_details": {"cached_tokens": 99}}), (5, 5, 0))

    def test_a_long_prompt_is_priced_at_the_long_context_rates(self):
        usage = {"prompt_tokens": 200001, "completion_tokens": 10, "total_tokens": 200011}
        self.assertAlmostEqual(price_cost(PRICE, usage)[0], (200001 * 2.5 + 10 * 5.0) / 1e6)
        usage["prompt_tokens"], usage["total_tokens"] = 200000, 200010
        self.assertAlmostEqual(price_cost(PRICE, usage)[0], (200000 * 1.25 + 10 * 2.5) / 1e6)

    def test_the_reservation_is_the_request_and_the_answer_at_the_dearest_rates(self):
        self.assertEqual(ceiling(PRICE), {"input": 2.5, "output": 5.0})
        self.assertAlmostEqual(price_bound(PRICE, 8000, 1024), ((8000 + 4096) * 2.5 + 1024 * 5.0) / 1e6 * 1.1 + 0.00001)
        self.assertAlmostEqual(price_bound({"input": 1.0, "cache_read": 1.0, "output": 2.0}, 904, None), 0.00551)


class SnapshotRateTests(unittest.TestCase):
    """What the usage meter falls back to."""

    def test_each_transport_has_its_rates(self):
        zero = {"input": 0.0, "output": 0.0, "cache_read": 0.0}
        self.assertEqual(snapshot_rates({"transport": "ollama"}), zero)
        self.assertEqual(snapshot_rates({"transport": "openai_compat"}), zero)
        self.assertEqual(snapshot_rates({"transport": "openai_compat", "price": PRICE}),
                         {"input": 1.25, "output": 2.5, "cache_read": 0.2})
        alibaba = {"transport": "alibaba", "price": {"base": {"input": 1.6, "output": 6.4, "output_thinking": 9.6, "cache_read": 0.32}}}
        self.assertEqual(snapshot_rates(alibaba), {"input": 1.6, "output": 9.6, "cache_read": 0.32})
        alibaba["price"]["base"] = {"input": 0.4, "output": 1.2}
        self.assertEqual(snapshot_rates(alibaba), {"input": 0.4, "output": 1.2, "cache_read": 0.4})
        router = {"transport": "openrouter", "reservation_input_rate": 3.0,
                  "max_price": {"prompt": 2.0, "completion": 15.0, "request": 0.0}}
        rates = {"input": 3.0, "output": 15.0, "cache_read": 3.0, "cache_write_5m": 3.0, "cache_write_1h": 3.0}
        self.assertEqual(snapshot_rates(router), rates)
        del router["transport"]                                    # the embedding config names no transport
        self.assertEqual(snapshot_rates(router), rates)


if __name__ == "__main__":
    unittest.main()
