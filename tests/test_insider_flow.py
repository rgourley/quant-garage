"""Offline Form 4 fixtures in the shape returned by Massive."""
import unittest
from unittest.mock import Mock

from quant_garage.skills import insider_flow as flow


def purchase(owner, text):
    return {
        "record_type": "transaction", "transaction_code": "P", "security_type": "non_derivative",
        "owner_name": owner, "accession_number": f"filing-{owner}", "is_director": True,
        "transaction_date": "2026-11-20", "transaction_value": 60_000,
        "transaction_shares": 10_000, "transaction_price_per_share": 6,
        "aff_10b5_one": False, "filing_url": f"https://example.org/{owner}",
        "footnotes": [{"id": "F1", "description": text}],
    }


def scan(rows):
    client = Mock()
    client.paginate.return_value = [(rows, "2026-11-24T22:00:00Z")]
    return flow.run("TEST", client=client)


class OfferingTests(unittest.TestCase):
    def test_registered_direct_offering(self):
        rows = [purchase(str(i), "These shares of common stock of Example Inc. were purchased "
                        "by the reporting person in a registered direct offering.") for i in range(7)]
        result = scan(rows)
        self.assertEqual(result["summary"]["sentiment"], "neutral")
        self.assertEqual(result["summary"]["net_conviction_dollars"], 0)
        self.assertEqual(result["clusters"], [])
        self.assertEqual(result["notable_buys"], [])
        self.assertEqual(result["by_role"], {})
        self.assertEqual(len(result["offering_buys"]), 7)
        self.assertEqual(result["offering_buys"][0]["filing_url"], rows[0]["filing_url"])
        self.assertEqual(result["offering_buys"][0]["accession_number"], "filing-0")
        self.assertIn("Offering purchases", flow.render(result))

    def test_private_placement_and_market_purchases(self):
        rows = [
            purchase("A", "Purchased directly from the Issuer in a private placement."),
            purchase("B", "Includes shares purchased in a prior private placement."),
            purchase("C", "Shares were purchased in the open market after the offering."),
        ]
        result = scan(rows)
        self.assertEqual([r["owner_name"] for r in result["offering_buys"]], ["A"])
        self.assertEqual(result["summary"]["net_conviction_dollars"], 120_000)
        self.assertEqual(result["clusters"][0]["insider_names"], ["B", "C"])
        self.assertEqual(result["by_role"]["Director"]["n_transactions"], 2)

    def test_filing_level_note_is_ambiguous_with_multiple_purchases(self):
        row = purchase("A", "These securities were purchased in a registered direct offering.")
        other = dict(row, transaction_date="2026-11-21")
        result = scan([row, other])
        self.assertEqual(result["offering_buys"], [])
        self.assertEqual(result["by_role"]["Director"]["n_transactions"], 2)

    def test_missing_or_unrelated_notes(self):
        for notes in (None, [], [None, {}], [{"description": "Participation in a future offering."}]):
            self.assertEqual(flow._classify(dict(purchase("A", ""), footnotes=notes)), "conviction_buy")
        row = purchase("A", "These securities were purchased in the registered direct offering.")
        self.assertEqual(flow._classify(dict(row, transaction_code="S")), "discretionary_sale")
        self.assertEqual(flow._classify(dict(row, security_type="derivative")), "non_informative")
