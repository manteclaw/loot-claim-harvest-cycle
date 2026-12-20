#!/usr/bin/env python3
"""Offline tests for claim_cycle.py's pure helpers (ABI encoders and
selectors). The cycle itself is integration code against a live
protocol; its read-only rehearsal is `claim_cycle.py --plan`.

Run:  python3 -m unittest test_claim_cycle -v
No network, no chain reads, no key file. Importing claim_cycle
reads configuration from the environment; the tests only touch
pure functions, so the placeholder defaults are fine.
"""
import unittest

from claim_cycle import enc_addr, enc_u256, sel, u256

A = "0x1111111111111111111111111111111111111111"


class TestSelectors(unittest.TestCase):
    def test_known_selectors(self):
        self.assertEqual(sel("balanceOf(address)"), "0x70a08231")
        self.assertEqual(sel("approve(address,uint256)"), "0x095ea7b3")
        self.assertEqual(sel("allowance(address,address)"), "0xdd62ed3e")


class TestEncoders(unittest.TestCase):
    def test_enc_addr(self):
        self.assertEqual(enc_addr(A), "0" * 24 + "1" * 40)

    def test_enc_addr_is_lowercase(self):
        self.assertEqual(
            enc_addr("0xABCDEFabcdefABCDEFabcdefABCDEFabcdefABCD"),
            "0" * 24 + "abcdefabcdefabcdefabcdefabcdefabcdefabcd")

    def test_enc_u256(self):
        self.assertEqual(enc_u256(255), "0" * 62 + "ff")
        self.assertEqual(enc_u256(0), "0" * 64)

    def test_u256_parsing(self):
        self.assertEqual(u256("0xff"), 255)
        self.assertEqual(u256("0x"), 0)
        self.assertEqual(u256(None), 0)


if __name__ == "__main__":
    unittest.main()
