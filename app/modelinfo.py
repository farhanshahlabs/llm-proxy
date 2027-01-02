"""What each model is good for, what it costs, how fast it is and how far it is trusted: for the Settings page, and for other
programs that choose a model for a task (GET /v1/models/info).

The owner's own words about a model (good for, note, price, a lower trust level) are kept in the state under "facts", by the id of
the model. The measured figures come from figures.py. What other programs get has fixed fields, calls machines by their name for
sharing, and leaves out a text in which the privacy check finds something.
"""
import ipaddress
import math
import re
import time
from urllib.parse import urlparse

import figures as figures_mod
from privacykit import sanitize
import trust as trust_mod

FORMAT = 1
DAYS = 7
GOOD_FOR, NOTE = 200, 1000        # characters
MEASURED = ("requests", "errors", "wait_s", "wait_s_slow", "first_word_s", "first_word_s_slow", "read_tps", "read_tps_slow", "write_tps", "write_tps_slow")
PRICE = ("in", "out", "cached_in", "cache_write", "above")
_AT_HOME = (".local", ".lan", ".home", ".internal", ".home.arpa", ".localdomain", ".localhost", ".test", ".ts.net")


def text_problem(text, privacy=None):
    """Why other programs don't get this text, or None."""
    found = sanitize.scan_text(text, privacy)
    return "the privacy check would hide " + ", ".join(repr(f["text"]) for f in found[:3]) + " in it" if found else None


def price_problem(price):
    for k, v in price.items():
        if k not in ("in", "out"):
            return "a price has two parts: in and out"
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 0 <= v <= 1e6:
            return "a price is a number of US dollars for a million tokens, 0 or more"
    return None if len(price) == 2 else "a price needs both parts, for reading and for writing"


def on_the_internet(url):
    """Does the address of a machine look like one outside the house?"""
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_global and ip not in ipaddress.ip_network("100.64.0.0/10")
    except (ValueError, TypeError):
        return "." in host and not host.endswith(_AT_HOME)


class ModelInfo:
    def __init__(self, state, fleet, sched, names, trust, snapshot, gateway, version, strip_tools=()):
        """snapshot() -> the figures (figures.Figures); gateway() -> the cloud part or None."""
        self.state, self.fleet, self.sched, self.names, self.trust = state, fleet, sched, names, trust
        self.snapshot, self.gateway, self.version, self.strip_tools = snapshot, gateway, version, strip_tools

    # ------------------------------------------------------------------ the owner's words
    def _catalog(self):
        gw = self.gateway()
        return gw.catalog()["models"] if gw else {}

    def _known(self):
        return set(self.fleet.all_models()) | set(self._catalog()) | set(self.state.view("facts") or {})

    def save(self, body):
        """Raises ValueError with a text for the owner."""
        mid = str(body.get("model") or "")
        if mid not in self._known():
            raise ValueError("unknown model")
        new = dict((self.state.view("facts") or {}).get(mid) or {})
        for k, most in (("good_for", GOOD_FOR), ("note", NOTE)):
            if k in body:
                new[k] = re.sub(r"[^\S\n]+", " ", str(body[k] or "")).strip()
                if len(new[k]) > most:
                    raise ValueError(f"The text is too long: {len(new[k])} of at most {most} characters.")
        if "trust" in body:
            level = body["trust"] or None
            if level not in (None, trust_mod.LIMITED, trust_mod.UNTRUSTED):
                raise ValueError("A model can only be trusted less than the place it runs on: limited or untrusted.")
            new["trust"] = level
        if "price" in body:
            price = body["price"] or None
            if price is not None:
                if mid in self._catalog():
                    raise ValueError("The price of a cloud model is set under Cloud models.")
                wrong = price_problem(price) if isinstance(price, dict) else "a price has two parts: in and out"
                if wrong:
                    raise ValueError("Not a price: " + wrong + ".")
            new["price"] = price
        new = {k: v for k, v in new.items() if v}

        def put(d):
            if new:
                d["facts"][mid] = new
            else:
                d["facts"].pop(mid, None)
        self.state.update(put)
        return mid

    def overview(self):
        """For the Settings page: every place, key, category and model with what is set for it."""
        gw, backends, facts = self.gateway(), self.state.view("backends"), self.state.view("facts") or {}
        catalog, local = self._catalog(), self.fleet.all_models()
        cloud_cats = (gw.settings().get("categories") if gw else None) or {}
        privacy = self.names.privacy()
        real = {self.names.machine(b): v.get("name") or b for b, v in backends.items()}
        measured = {}
        for r in self.snapshot()["models_on_machines"]:
            measured.setdefault(r["model"], []).append(dict({k: r[k] for k in MEASURED}, place=real.get(r["machine"], r["machine"])))
        models = []
        for mid in sorted(set(local) | set(catalog) | set(facts), key=lambda m: (m in catalog, m not in local, m.lower())):      # own ones first
            f, is_cloud = facts.get(mid) or {}, mid in catalog
            models.append({"id": mid, "kind": "cloud" if is_cloud else "local" if mid in local else "gone", "trust": self.trust.model(mid) or "", "good_for": f.get("good_for") or "",
                           "note": f.get("note") or "", "price": (catalog[mid].get("price") if is_cloud else f.get("price")) or None,
                           "measured": measured.get(self.names.model(mid), []),
                           "off": catalog[mid].get("enabled") is False if is_cloud else mid in self.state.view("disabled_models"),
                           "kept_back": {k: p for k in ("good_for", "note") if f.get(k) and (p := text_problem(f[k], privacy))}})
        return {"levels": trust_mod.WHAT,
                "machines": [{"id": b, "name": v.get("name") or b, "trust": self.trust.machine(b), "internet": on_the_internet(v.get("url") or ""), "paused": not v.get("enabled", True)} for b, v in figures_mod.working_first(backends)],
                "accounts": [{"id": a["id"], "label": a["label"], "provider": a["provider"], "trust": a["trust"]} for a in (gw.accounts.list() if gw and gw.accounts else [])],
                "keys": sorted(({"id": i, "name": k.get("name"), "min_trust": k.get("min_trust") or "", "cloud": bool(k.get("cloud"))} for i, k in (self.state.view("approved") or {}).items()), key=lambda k: str(k["name"]).lower()),
                "categories": [{"name": n, "cloud": False, "min_trust": c.get("min_trust") or ""} for n, c in sorted((self.state.view("categories") or {}).items())]
                + [{"name": n, "cloud": True, "min_trust": c.get("min_trust") or ""} for n, c in sorted(cloud_cats.items())],
                "models": models}

    # ------------------------------------------------------------------ for other programs
    def _text(self, text):
        return text if text and self.names.may_show(text, text_problem) else None

    def _facts(self, mid):
        f = (self.state.view("facts") or {}).get(mid) or {}
        return {"good_for": self._text(f.get("good_for")), "note": self._text(f.get("note"))}, f

    def _place(self, name, level, measured, **more):
        m = measured or {}
        return dict({"name": name, "trust": level}, **more, measured={k: m.get(k, 0 if k in ("requests", "errors") else None) for k in MEASURED})

    def _local(self, mid, order, measured):
        backends, name = self.state.view("backends"), self.names.model(mid)
        places = []
        for bid in order:
            b, m, where = backends.get(bid) or {}, self.fleet.machine(bid), self.names.machine(bid)
            if b.get("enabled", True):
                places.append(self._place(where, self.trust.local(mid, bid), measured.get((name, where)), online=bool(m.online),
                                          loaded=bool(m.online) and (m.loaded == mid or mid in (m.resident or [])), running=self.sched.running_on(bid), at_once=self.fleet.capacity((bid, "main"))))
        texts, f = self._facts(mid)
        meta = self.fleet.model_meta(mid)
        return dict({"id": name, "id_is_real": name == mid, "kind": "local", "costs_money": bool(f.get("price") and any(f["price"].values())), "available": any(p["online"] for p in places),
                     "trust": self._least(places)}, **texts, price=f.get("price"), context_length=meta["context_length"], images=meta["vision"],
                    thinking_levels=meta["reasoning_efforts"], tools=False if mid in self.strip_tools else None, places=places)

    def _cloud(self, mid, entry, accounts, measured):
        name, places = self.names.model(mid), []
        for provider in sorted({a["provider"] for a in accounts if a["enabled"] and a["provider"] in (entry.get("providers") or {})}):
            mine = [a for a in accounts if a["enabled"] and a["provider"] == provider]
            where = self.names.place({"provider": provider})
            level = min((self.trust.cloud(mid, a) for a in mine), key=trust_mod.RANK.get)
            places.append(self._place(where, level, measured.get((name, where)), online=any(a["status"] in ("healthy", "half_open", "empty_recheck") for a in mine)))
        texts, _f = self._facts(mid)
        price = {k: entry["price"][k] for k in PRICE if entry["price"].get(k) is not None} if entry.get("price") else None
        return dict({"id": name, "id_is_real": name == mid, "kind": "cloud", "costs_money": True, "available": any(p["online"] for p in places), "trust": self._least(places)}, **texts,
                    price=price, context_length=entry.get("context"), images=entry.get("vision"), thinking_levels=None, tools=None, places=places)

    @staticmethod
    def _least(places):
        return min((p["trust"] for p in places), key=trust_mod.RANK.get, default=None)

    def info(self):
        """What GET /v1/models/info answers."""
        snap, gw = self.snapshot(), self.gateway()
        measured = {(r["model"], r["machine"]): r for r in snap["models_on_machines"]}
        off = set(self.state.view("disabled_models"))
        models = [self._local(mid, order, measured) for mid, order in sorted(self.fleet.all_models().items()) if mid not in off]
        cloud_cats = {}
        if gw and gw.ready():
            accounts = gw.accounts.list()
            models += [self._cloud(mid, e, accounts, measured) for mid, e in sorted(gw.catalog()["models"].items()) if e.get("enabled") is not False]
            cloud_cats = gw.settings().get("categories") or {}
        listed = {m["id"] for m in models}

        def category(name, kind, chain, c):
            ids = [self.names.model(x) for x in chain]
            return {"id": name, "kind": kind, "description": self._text(c.get("description")), "lowest_trust": c.get("min_trust") or None, "models": [x for x in ids if x in listed]}
        cats = [category("default", "local", self.fleet.chain_for(None)[0], {})]
        cats += [category(n, "local", self.fleet.chain_for(n)[0], c) for n, c in sorted((self.state.view("categories") or {}).items())]
        cats += [category(n, "cloud", c.get("models") or [], c) for n, c in sorted(cloud_cats.items())]
        return {"format": FORMAT, "generated": int(time.time()), "proxy_version": self.version, "measured_days": DAYS, "trust_levels": dict(trust_mod.WHAT),
                "now": {k: snap["now"][k] for k in ("waiting", "running", "oldest_wait_s")},
                "categories": [c for c in cats if self.names.may_show(c["id"], figures_mod.model_problem)], "models": models}
