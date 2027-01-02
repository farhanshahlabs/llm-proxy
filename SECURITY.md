# Security

## Reporting a problem

Please don't open a public issue for a security problem. Use **Report a vulnerability** on this repository's *Security*
tab, which only the maintainers can see. Include the version (shown on the dashboard), what you did and what happened.

**Never include real secrets or personal data.** If the privacy gatekeeper let something through, replace it with a
made-up value of the same shape, and check on *Settings > Test privacy* that the made-up one gets through as well.

Fixes are made for the latest version only.

## What counts

- Private data that reaches a cloud provider although its kind is switched on in the privacy settings. A name or address
  that only the local model could have recognised is a known limit, but examples still help.
- Reading or changing settings, keys or other clients' data without the admin key.
- Cloud keys or vault contents that show up in logs, pages or error messages.

## Known limits

- Anyone who can reach the port can send requests to your local models, at low priority. Keep it on a trusted network.
- The proxy's own port has no TLS; use a VPN or a reverse proxy. Machines with an `https://` address are called encrypted, and only after their
  certificate was checked; machines with `http://` are not.
- An install that runs without an admin key (from before 4.1, or with `open_admin`) can be changed by anyone who can
  reach it.
- What the gatekeeper can't protect is listed in [docs/CLOUD.md](docs/CLOUD.md#what-it-protects-and-what-it-doesnt).
