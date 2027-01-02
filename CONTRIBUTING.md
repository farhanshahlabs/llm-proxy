# Contributing

## Running it from source

```bash
python3 app/proxy.py                                                # http://localhost:8000
```

Settings and history go to the data folder; set `LLM_PROXY_DATA_DIR` to a scratch folder while you develop.

## Tests

```bash
python3 -m pip install "cryptography==51.0.1"                           # the cloud tests need it
cd app && python3 -W ignore -m unittest discover -s tests           # everything, about 12 minutes
cd app/tests && python3 -W ignore -m unittest test_privacy_gaps     # one file
python3 tools/loadtest.py --machines 30 --clients 300               # load test
python3 tools/update_test.py <folder of an older version>           # sets it up in Docker, updates it to this one, compares
```

The tests start the real proxy against stand-in machines and providers. They need no models, accounts or internet. On a Mac
they show no notifications: `tests/test_proxy.py` switches them off for everything a test starts, so import from there in a new test.

## Guidelines

- **Standard library only** (Python 3.9+), except `cryptography` for the cloud features. The pages are single HTML files
  without a build step, and load nothing from other sites.
- **The gatekeeper fails closed.** When something can't be checked, the request stays local. A change to what is detected
  (`app/privacykit/`) needs a test with a value that must be hidden and a harmless one that must stay.
- **Only made-up data** in tests, issues and screenshots. Never paste real logs, keys, names or addresses.
- Add a line to [CHANGELOG.md](CHANGELOG.md) for anything a user would notice.

Contributions are accepted under the project's license, [GPL-3.0](LICENSE).
