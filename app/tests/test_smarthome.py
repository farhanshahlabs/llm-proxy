"""A cloud model works on a dashboard of Home Assistant without seeing one name of the house, and the names come back."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from privacykit import smarthome  # noqa: E402
from test_cloud_e2e import CloudCase  # noqa: E402

DASHBOARD = """title: Meikalainen Home
views:
  - title: Oskar's corner
    cards:
      - type: entities
        title: Lights for Aurora
        entities:
          - entity: light.oskars_lamp
            name: Oskar's lamp
          - entity: light.kitchen_ceiling
            name: Kitchen ceiling
"""
NAMES = ("Meikalainen", "Oskar", "oskar", "Aurora")


class TestDashboard(CloudCase):
    def test_edited_by_a_model_that_sees_no_name(self):
        seen = []

        def model(text):                                   # it does what was asked, with what it was given
            seen.append(text)
            return text.split("---\n")[1].replace("type: entities", "type: glance").replace("ceiling\n", "ceiling\n            icon: mdi:ceiling-light\n")
        self.fake.reply = model
        for stream in (False, True):
            st, data, _ = self.ask("Make it a glance card. Answer with the YAML only.\n---\n" + DASHBOARD, stream=stream)
            self.assertEqual(st, 200, data)
            if stream:
                data = "".join(c["delta"].get("content") or "" for line in data.decode().splitlines() if line.startswith("data: {")
                               for c in json.loads(line[6:])["choices"])
            else:
                data = data["choices"][0]["message"]["content"]
            for name in NAMES:
                self.assertNotIn(name, seen[-1])
            for general in ("Home", "corner", "Lights", "kitchen_ceiling", "Kitchen ceiling", "entities"):
                self.assertIn(general, seen[-1])           # it still knows what it works on
            self.assertEqual(data.strip(), DASHBOARD.replace("type: entities", "type: glance").replace(
                "ceiling\n", "ceiling\n            icon: mdi:ceiling-light\n").strip())


class TestWords(unittest.TestCase):
    def private(self, value):
        return [value[a:b] for a, b in smarthome.private_words(value)]

    def test_general_words_stay(self):
        for name in ("Kitchen Motion Sensor", "Philips Hue Bridge", "Living Room Lights", "Olohuone valo", "Energy today", "Zigbee2MQTT Bridge", "Bedroom window left", "Heat Pump Power"):
            self.assertEqual(self.private(name), [], name)

    def test_names_dont(self):
        self.assertEqual(self.private("Sara's bedroom lamp"), ["Sara"])
        self.assertEqual(self.private("Villa Rosewood"), ["Villa", "Rosewood"])

    def test_only_in_texts_about_a_home(self):
        self.assertEqual(smarthome.find("title: Rosewood\nname: Oskar"), [])
        self.assertEqual(smarthome.find("title: Rosewood\nsections:\n  - name: Oskar"), [])       # any program can have sections
        self.assertTrue(smarthome.find("title: Rosewood\nviews:\n  - title: Oskar\n    cards: []"))
        self.assertTrue(smarthome.find("title: Rosewood\nsections:\n  - name: Oskar\n    entity: light.lamp"))


if __name__ == "__main__":
    unittest.main()
