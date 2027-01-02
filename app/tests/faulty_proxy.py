"""The real proxy, but a request with the header "X-Fault: <place>" fails there with an error nobody expected.
Used by test_queue_place.py. Not part of the product."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import proxy  # noqa: E402


def breaks(name, place, after=False):
    """Handler.<name> raises when the request asks for this place."""
    real = getattr(proxy.Handler, name)

    def wrapped(self, *args, **kw):
        wanted = self.headers.get("X-Fault") == place
        if wanted and not after:
            raise RuntimeError("planted " + place)
        out = real(self, *args, **kw)
        if wanted:
            raise RuntimeError("planted " + place)
        return out
    setattr(proxy.Handler, name, wrapped)


breaks("_schedule", "in-line")              # it has its place in line, but no machine yet
breaks("_try_machine", "on-machine")        # a machine was taken for it
breaks("_send_head", "half-head", after=True)   # the headers just went out
breaks("_finish_rec", "after-reply")        # the client has its answer, the bookkeeping fails

if __name__ == "__main__":
    proxy.main()
