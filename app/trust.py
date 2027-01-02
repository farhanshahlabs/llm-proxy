"""How far each place is trusted with private data. Three levels:

  trusted    our own machine: nothing leaves the house
  limited    a service that promises to keep nothing (zero data retention). Nobody here can check that promise
  untrusted  a service that may keep what it gets and learn from it, such as ChatGPT or Claude

A machine is trusted until the owner says otherwise. A cloud account is not trusted until the owner sets it to limited; more
than that isn't possible. A model can be set lower than the place it runs on (some programs on an own computer hand certain
models on to a cloud), never higher.

An API key or a category can ask for a lowest level. A request never goes to a place below it: it waits, is answered by another
model or gets an error. What must stay in the house (kept-local requests, and the check for private data itself) only runs on
trusted machines. A level only makes things stricter: whatever goes to a cloud service is checked for private data at every level.
"""
TRUSTED, LIMITED, UNTRUSTED = "trusted", "limited", "untrusted"
RANK = {UNTRUSTED: 0, LIMITED: 1, TRUSTED: 2}
SAY = {TRUSTED: "trusted", LIMITED: "limited trust", UNTRUSTED: "not trusted"}
WHAT = {TRUSTED: "Your own machine: nothing leaves the house.",
        LIMITED: "A service that promises to keep nothing (zero data retention). Nobody can check that from here.",
        UNTRUSTED: "A service that may keep what it gets and learn from it."}


def rank(level):
    """For comparing. Nothing set = no lowest level. A word that isn't known here asks for the most."""
    return RANK.get(level, 2) if level else 0


def lower(a, b):
    return a if RANK[a] <= RANK[b] else b


def lowest_level(value, most=TRUSTED):
    """A lowest level as the owner sets it: "limited", "trusted" or None (none). Raises ValueError."""
    if value in (None, "", UNTRUSTED):
        return None
    if value not in RANK or RANK[value] > RANK[most]:
        raise ValueError("lowest trust level: none, limited" + (" or trusted" if most == TRUSTED else ""))
    return value


class Trust:
    def __init__(self, state):
        self.state = state

    def machine(self, bid):
        level = (self.state.view("backends").get(bid) or {}).get("trust") or TRUSTED
        return level if level in RANK else UNTRUSTED

    def model(self, mid):
        """The level set for the model itself, or None: as the place it runs on."""
        level = ((self.state.view("facts") or {}).get(mid) or {}).get("trust")
        return None if not level else level if level in RANK else UNTRUSTED

    def _with_model(self, level, mid):
        own = self.model(mid)
        return lower(level, own) if own else level

    def local(self, mid, bid):
        return self._with_model(self.machine(bid), mid)

    def cloud(self, mid, account):
        return self._with_model(LIMITED if (account or {}).get("trust") == LIMITED else UNTRUSTED, mid)
