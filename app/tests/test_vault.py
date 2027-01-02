"""Tests for vault.py: consistent placeholders, stand-ins, collisions, identifier forms, threads, expiry, encryption.

Run from app/:  python -m unittest tests.test_vault"""
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from privacykit import secretbox  # noqa: E402
from privacykit import vault  # noqa: E402

KEY = "test-vault-key-0123456789abcdef"


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class MemoryVaultTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.v = vault.Vault(self.tmp.name, box=None)

    def tearDown(self):
        self.tmp.cleanup()

    def test_generic_placeholders_are_consistent_and_counted_per_kind(self):
        s = self.v.session("conv1")
        a = s.placeholder_for("hunter2!", "secret")
        b = s.placeholder_for("other-pass", "secret")
        p = s.placeholder_for("Sara Virtanen", "person")
        self.assertEqual((a, b, p), ("__SECRET_1__", "__SECRET_2__", "__PERSON_1__"))
        self.assertEqual(s.placeholder_for("hunter2!", "secret"), a)
        self.assertEqual(self.v.session("conv1").placeholder_for("hunter2!", "secret"), a)   # same object, next turn
        self.assertEqual(s.real_for(a), "hunter2!")
        self.assertIsNone(s.real_for("__SECRET_9__"))
        self.assertEqual(s.placeholder_for("x", "url_credentials"), "__URL_CREDENTIALS_1__")

    def test_conversations_are_separate(self):
        a = self.v.session("c1").placeholder_for("abc12345", "secret")
        b = self.v.session("c2").placeholder_for("zzz99999", "secret")
        self.assertEqual(a, b)                          # both __SECRET_1__, different conversations
        self.assertEqual(self.v.session("c1").real_for(a), "abc12345")
        self.assertEqual(self.v.session("c2").real_for(b), "zzz99999")

    def test_standins(self):
        s = self.v.session("c")
        self.assertEqual(s.placeholder_for("10.0.0.5", "ip"), "192.0.2.1")
        self.assertEqual(s.placeholder_for("10.0.0.6", "ip"), "192.0.2.2")
        self.assertEqual(s.placeholder_for("fe80::1ff:fe23:4567:890a", "ip"), "2001:db8::1")
        self.assertEqual(s.placeholder_for("aa:bb:cc:11:22:33", "mac"), "02:00:00:00:00:01")
        self.assertEqual(s.placeholder_for("AA-BB-CC-11-22-34", "mac"), "02-00-00-00-00-02")
        self.assertEqual(s.placeholder_for("00:17:88:01:02:03:04:05", "mac"), "02:00:00:00:00:00:00:03")
        self.assertEqual(s.placeholder_for("matti@gmail.com", "email"), "user1@example.com")
        self.assertEqual(s.placeholder_for("not an ip", "ip"), "__IP_1__")            # falls back to generic
        self.assertTrue(s.is_issued("02:00:00:00:00:01"))
        self.assertTrue(s.is_issued("02:00:00:00:00:01".upper()))
        self.assertTrue(s.is_issued("2001:DB8::1"))
        self.assertEqual(s.real_for("2001:DB8::1"), "fe80::1ff:fe23:4567:890a")
        self.assertFalse(s.is_issued("192.0.2.99"))

    def test_ipv4_ranges_roll_over_then_fall_back(self):
        s = self.v.session("c")
        issued = [s.placeholder_for("10.1.%d.%d" % (i // 250, i % 250), "ip") for i in range(254 * 3 + 1)]
        self.assertEqual(issued[253], "192.0.2.254")
        self.assertEqual(issued[254], "198.51.100.1")
        self.assertEqual(issued[508], "203.0.113.1")
        self.assertEqual(issued[-1], "__IP_1__")
        self.assertEqual(len(set(issued)), len(issued))

    def test_reserved_text_is_never_issued(self):
        s = self.v.session("c")
        s.reserve_existing("docs say use 192.0.2.1 and user1@example.com and __SECRET_1__ and 02:00:00:00:00:01")
        self.assertEqual(s.placeholder_for("10.0.0.1", "ip"), "192.0.2.2")
        self.assertEqual(s.placeholder_for("a@b.fi", "email"), "user2@example.com")
        self.assertEqual(s.placeholder_for("pw123456", "secret"), "__SECRET_2__")
        self.assertEqual(s.placeholder_for("aa:bb:cc:dd:ee:01", "mac"), "02:00:00:00:00:02")
        # the reservation is replaced, not added to
        s.reserve_existing(["only", "this"])
        self.assertEqual(s.placeholder_for("10.0.0.2", "ip"), "192.0.2.3")
        s.reserve_existing("light.secret_3_lamp")
        self.assertEqual(s.placeholder_for("zz", "secret", ".zz_"), "secret_4")   # secret_3 is in the text

    def test_identifier_form(self):
        s = self.v.session("c")
        self.assertEqual(s.placeholder_for("Sara", "person", " Sara'"), "__PERSON_1__")
        self.assertEqual(s.placeholder_for("sara", "person", ".sara_"), "person_1")      # shares the number
        self.assertEqual(s.placeholder_for("sara", "person", " sara "), "__PERSON_2__")  # plain lower-case: own
        self.assertEqual(s.placeholder_for("matti", "person", "matti_"), "person_3")       # clipped context
        m = s.mappings()
        self.assertEqual(m["person_1"], "sara")
        self.assertEqual(m["__PERSON_1__"], "Sara")
        self.assertEqual(s.placeholder_for("10.0.0.1", "ip", ".10.0.0.1_"), "192.0.2.1")  # stand-ins ignore context

    def test_threads_get_one_placeholder_per_value(self):
        results = []
        values = ["value-%03d-xyz" % i for i in range(60)]

        def work():
            s = self.v.session("shared")
            results.append(tuple(s.placeholder_for(v, "secret") for v in values))

        threads = [threading.Thread(target=work) for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(set(results)), 1)
        self.assertEqual(len(set(results[0])), 60)
        self.assertEqual(len(self.v.session("shared").mappings()), 60)

    def test_memory_mode_writes_nothing(self):
        self.v.session("c").placeholder_for("pw123456", "secret")
        self.assertEqual(os.listdir(self.tmp.name), [])

    def test_ttl_and_prune(self):
        clock = Clock()
        v = vault.Vault(self.tmp.name, box=None, ttl_days=7, clock=clock)
        v.session("old").placeholder_for("pw-old-1", "secret")
        clock.t += 3 * 86400
        v.session("new").placeholder_for("pw-new-1", "secret")
        clock.t += 3 * 86400
        v.session("old")                                 # touched: expiry extended
        clock.t += 5 * 86400                              # "new" unused for 8 days, "old" for 5
        self.assertEqual(v.prune(), 1)
        self.assertEqual(v.session("old").mappings(), {"__SECRET_1__": "pw-old-1"})
        self.assertEqual(v.session("new").mappings(), {})
        clock.t += 8 * 86400
        self.assertEqual(v.session("old").mappings(), {})   # expired on access too


@unittest.skipUnless(secretbox.AESGCM, "needs the cryptography package")
class EncryptedVaultTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_persisted_encrypted_and_reloaded(self):
        box = secretbox.Box(self.tmp.name, KEY)
        v = vault.Vault(self.tmp.name, box=box)
        s = v.session("conv-a")
        with s.batch():
            p1 = s.placeholder_for("Very-Secret-Password-42", "secret")
            p2 = s.placeholder_for("10.20.30.40", "ip")
            p3 = s.placeholder_for("sara", "person", ".sara_")
        v.close()
        with open(os.path.join(self.tmp.name, "vault.db"), "rb") as f:
            raw = f.read()
        for plain in (b"Very-Secret-Password-42", b"10.20.30.40", b"conv-a", b"__SECRET_1__"):
            self.assertNotIn(plain, raw)

        v2 = vault.Vault(self.tmp.name, box=secretbox.Box(self.tmp.name, KEY))
        s2 = v2.session("conv-a")
        self.assertEqual(s2.mappings(), {p1: "Very-Secret-Password-42", p2: "10.20.30.40", p3: "sara"})
        self.assertEqual(s2.placeholder_for("Very-Secret-Password-42", "secret"), p1)
        self.assertEqual(s2.placeholder_for("another-one", "secret"), "__SECRET_2__")    # counter continues
        self.assertEqual(s2.placeholder_for("10.20.30.41", "ip"), "192.0.2.2")
        self.assertEqual(s2.placeholder_for("Sara", "person"), "__PERSON_1__")            # shares the number
        v2.close()

    def test_wrong_key_reads_as_empty(self):
        v = vault.Vault(self.tmp.name, box=secretbox.Box(self.tmp.name, KEY))
        v.session("c").placeholder_for("pw-123456", "secret")
        v.close()
        v2 = vault.Vault(self.tmp.name, box=secretbox.Box(self.tmp.name, "a-completely-different-key-999"))
        self.assertEqual(v2.session("c").mappings(), {})
        self.assertEqual(v2.load_errors, 1)
        v2.close()

    def test_expired_rows_are_deleted(self):
        clock = Clock()
        v = vault.Vault(self.tmp.name, box=secretbox.Box(self.tmp.name, KEY), ttl_days=7, clock=clock)
        v.session("c1").placeholder_for("pw-123456", "secret")
        v.session("c2").placeholder_for("pw-654321", "secret")
        v.close()
        clock.t += 8 * 86400
        v2 = vault.Vault(self.tmp.name, box=secretbox.Box(self.tmp.name, KEY), ttl_days=7, clock=clock)  # prunes
        self.assertEqual(v2.session("c1").mappings(), {})
        v2.close()
        import sqlite3
        db = sqlite3.connect(os.path.join(self.tmp.name, "vault.db"))
        self.assertEqual(db.execute("SELECT COUNT(*) FROM vault").fetchone()[0], 0)
        db.close()


if __name__ == "__main__":
    unittest.main()
