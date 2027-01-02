"""An attack at random: made-up passwords, names and numbers, cut up in many ways, in many places. None may be readable in
what would leave, also not when somebody leaves out the signs between the letters."""
import json
import os
import random
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from privacykit import sanitize  # noqa: E402
from privacykit import spelled  # noqa: E402
from privacykit import vault  # noqa: E402

GAPS = [" ", "  ", ", ", ",", "-", " - ", ".", "_", "/", " / ", "|", "·", " · ", "*", ":", ";", "\n", "\r\n", " \n", "–", "—", "~", "+"]
PLACES = ["%s", "it is %s and that is all", "Password:\n%s\n", "my name is %s.", "- %s\n- other", "(%s)", "\"%s\"", "| what | %s |", "note = '%s'", "# %s", "call %s now", "x: %s"]


def secret(rnd):
    kind = rnd.choice("pnd")
    if kind == "d":                                        # a number: a phone, an account
        while True:
            s = "0" + "".join(rnd.choice("0123456789") for _ in range(rnd.randint(8, 12)))
            if len(set(s)) >= 5 and spelled._steps(s) < 0.5:
                return s
    if kind == "n":
        return rnd.choice(["Mikko", "Virtanen", "Aleksandra", "Korhonen", "Meikalainen", "Yevgenia", "Bartosz"])
    return "".join(rnd.choice("ABCDEFGHJKLMNPQRSTUVWXYZ") for _ in range(3)) + rnd.choice(["sunny", "talvi", "kesak", "winter"]) + "".join(rnd.choice("23456789") for _ in range(3))


def leaves(body):
    r = sanitize.scan_request(body)
    if r["verdict"] == "keep_local":
        return ""
    out, _ = sanitize.anonymise_request(body, vault.Vault(None).session("x"), r["findings"])
    return "\n".join(t for _p, t in sanitize._texts(out))


class Attack(unittest.TestCase):
    def test_at_random(self):
        seed = int(os.environ.get("ATTACK_SEED", "20261229"))
        rnd, read = random.Random(seed), []
        for _ in range(int(os.environ.get("ATTACKS", "1500"))):
            s, gap, place = secret(rnd), rnd.choice(GAPS), rnd.choice(PLACES)
            if s.isdigit() and "," in gap + ";" or s.isdigit() and gap in (",", ", ", ";", "."):
                gap = " "                                  # 3, 1, 4, 1, 5 is a list of numbers in any program, 1.3.6.1.5 names a standard
            text = place % gap.join(s)
            body = {"messages": [{"role": "user", "content": text}]} if rnd.random() < 0.7 else {"messages": [
                {"role": "assistant", "content": None, "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "f", "arguments": json.dumps({"a": text})}}]}]}
            if s.lower() in re.sub(r"[\W_]", "", leaves(body)).lower():
                read.append((s, repr(gap), text))
        self.assertFalse(read, f"seed {seed}, {len(read)} readable, for example {read[:5]}")

    def test_what_people_write_like_that_stays(self):
        for text in ("a, b, c, d, e", "x y z w", "1 2 3 4 5 6 7 8", "0 1 0 1 1 0 0 1 0", "N O T E", "i, j, k, n, m", "[3, 1, 4, 1, 5, 9, 2, 6]", "a + b - c * d", "J. R. R. Tolkien", "U.S.A. and E.U.",
                     "1.2.3.4.5", "A-B-C-D-E-F", "- a\n- b\n- c\n- d\n- e", "y = m * x + b", "1/2/3/4/5/6/7/8"):
            self.assertEqual([text[a:b] for a, b in spelled.find(text)], [], text)


if __name__ == "__main__":
    unittest.main()
