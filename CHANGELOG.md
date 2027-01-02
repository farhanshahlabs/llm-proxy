# Changelog

Updating an existing install: [docs/UPDATING.md](docs/UPDATING.md) (it has a "From 3.x to 4.0" section).

## 4.11.1

The first version on GitHub since 4.0.1. Settings, keys and history stay as they are, and nothing has to be set. Coming from 4.0.1? Everything below down to 4.0.1 is new for you, and
[docs/UPDATING.md](docs/UPDATING.md#from-401-to-4111) says what to look at first.

- **More API keys are recognised as keys**, and shown as `key-1234` instead of by name: long ones of small letters and digits only, or capitals and digits only, and ids like `0f8e...-...`. A program
  with such a key has a new name in the figures from now on. An approved key stays approved and keeps the name it has: if that name is the key itself, give it another one.
- Claude Sonnet 5.6, if you add it: switching thinking off no longer sends a setting that it refuses.
- The guides name no particular computers any more, and say how long the tests really take.

## 4.11.0

Settings, keys and history stay as they are, and nothing has to be set.

- **What left for the first time** (Settings, *Activity and clients*): words and field names that went to a cloud model for the first time in 7 days, newest first. One press adds a word to
  those that are always hidden. The list is encrypted and deleted with the 7-day records. See [What left for the first time](docs/CLOUD.md#what-left-for-the-first-time).
- **Ask first**: if you want it, the first 3 requests of a new program wait until you have seen what would be sent, also on a phone. Without an answer a local model takes them. You get one alert per program, not one per request. See
  [Ask first](docs/CLOUD.md#ask-first).
- **The privacy check can be used without the proxy:** it is a package of its own now, `app/privacykit/`, for other programs that talk to an AI model. Copy the folder, or
  `pip install ./app/privacykit`; an example is in [its README](app/privacykit/README.md). The proxy uses the same one, and what is detected did not change.
- **Security and limits**, after a look at the whole proxy. It is worth updating if others can reach your proxy, above all through another proxy in front of it:
  a body that nobody reads is never taken for the next request of the connection, a header that can be read in two ways is refused, large requests together can't take all the memory of the computer any more, and a stranger's large
  request to a settings address isn't read at all. In Docker the container has limits for memory, processors, processes and log files, and no more rights than it needs.
- **Figures over a long time come faster:** *All* over 200,000 requests in less than half the time, and when several pages or programs ask for the same figures, they are computed once.
- Repaired: a program that asks with `HEAD` and then hangs up left an error in the log.
- Repaired: an imported history with parts of a second in its times left *Use* and the client pages empty.

## 4.10.0

Settings, keys and history stay as they are, and nothing has to be set. What programs may notice: [docs/UPDATING.md](docs/UPDATING.md#from-49-to-410).

- **Stopped machines are no longer at the top of the dashboard**, like paused ones. They stand in the tab *Machines*, under *Not running*, and the menu says how many there are. **Start** has a
  stopped LocalLLMServer load its usual model; the next request for one of its models does that too. A machine that stops answering stays at the top and says so for an hour, then it is under
  *Not running* as well, and the count in the menu turns orange. If no machine is running at all, the top says so. That a model was unloaded or stopped stands under Events.
- **The dashboard is in tabs:** Queue, Use, Clients, Machines, Models, Cost, and Log and alerts. On a phone it was one page of about 30 screens; now no tab is longer than five, and what is running and
  waiting comes first. Links to a part of the page still work, and each tab has an address of its own, like `/dashboard#log`. The time range you choose counts for all tabs that show figures.
- **The queue, recent requests and events begin with 10 on a phone, clients, keys and tags with 4.** One press shows the rest. Each takes two to five lines instead of one line for every detail.
- **Trial mode: try the privacy check on your own requests before you switch cloud models on.** Requests for cloud models are answered by a local model and checked
  afterwards, and Settings, Activity and clients, shows each one as it would have been sent. Nothing goes to the cloud, and no cloud account is needed. On a wish it also looks at what
  programs with *Cloud allowed* ask of local models. See [Trial mode](docs/CLOUD.md#trial-mode).
- **Cloud models for programs that speak Anthropic's or OpenAI's newer format**: `/v1/messages` and `/v1/responses` work with every cloud model, streamed,
  with tools, pictures and thinking. Until now they got a 400. Every request goes through the same privacy checks and budgets as before. What the proxy can't
  do, like going on from an answer stored at the provider, gets a 400 that says so. See [Three formats](docs/CLOUD.md#three-formats).
- **A second look at names and images**, if you want it (Settings, *Privacy*, *Advanced*): another local model checks again what may hold a name or came with images, and if
  it finds something private that would still be sent, the request stays local. See [Second look](docs/CLOUD.md#second-look).
- **Back up and restore all settings with a button** (Settings, *Export and import*): machines, API keys, cloud accounts, budgets, privacy settings, in one file that is
  encrypted with the vault key. It works on a new computer, also with another vault key, and undoes a mistake on the same one. Keep the vault key in another place than the file. See
  [Backup and restore](docs/CONFIGURATION.md#backup-and-restore).
- **An error in a stream that has already begun is told in the program's own format** at `/v1/messages` and `/v1/responses`, also for local models. Before, it came in
  the chat format, which such programs don't notice.
- **Why a request stayed at home** stands in Settings, *Activity and clients*, beside what was sent: a reason in plain words, never the request itself. A picture that was sent as a description counts as a change.
- **A monthly report for each client**, at the end of its page: requests, tokens, cost, what was hidden and what stayed in the house.
- **Switching cloud models off counts at once**, also for a request that is being checked at that moment: a local model answers it.

## 4.9.0

Settings, keys and history stay as they are. What changes for programs and existing installs: [docs/UPDATING.md](docs/UPDATING.md#from-48-to-49).

- **Machines with an https address are really called encrypted.** Before, only the check was; the requests and the machine's key went out as plain text.
  The machine's certificate is checked before anything is sent. If it made the certificate itself, the dashboard shows the fingerprint, and you
  trust it once with a press. If the machine shows another one later, it gets nothing until you looked. **If you have such a machine, give it a new key.**
- **A cloud model that is asked in another format than chat says so**, with a 400 that names the right address. Before, it was sent an empty conversation, which cost money.
- **A client that hangs up no longer keeps a machine busy.** The machine stops within two seconds, also before the first word and in background work.
- **Cloud replies that break off count in your budgets.** They were booked as $0, although the provider charges for them. What is held before a request
  counts tools, several answers (`n`) and the dearer `service_tier: priority` too, so a limit can't be passed that way.
- **No text can freeze the proxy.** Some requests to a cloud model kept the privacy check busy for minutes or for ever, and nobody else got an answer
  meanwhile; a single word of 60 letters was enough. Those searches are quick now. The check also runs in processes of its own (up to four, about 40 MB each)
  and has a time limit: a request that takes longer is answered by a local model, and the others don't notice.
- **A power cut or a full disk no longer costs the settings.** A damaged settings file was silently replaced by an empty one, and an install without its
  own admin key was then open to everybody. Now earlier versions are kept and used, the damaged file stays for you to look at, the dashboard says
  what happened, and nothing ever starts open because of it.
- **Stored keys and logs are for the proxy only.** The files can't be read by other users of the computer, and with a vault key set the keys of your machines are encrypted.
- **What is kept for 7 days is gone after 7 days**, also when the proxy runs for months: it cleans up every hour, on the disk and in its memory. Before, only at a start.
- **Clients take turns.** One program with 200 requests in line made everybody else of the same priority wait for all of them. Now a machine serves one of each in turn;
  a client with weight 2 gets two turns for one of the others.
- **A long privacy check is no longer silent.** A streamed request gets a first sign of life after 4 seconds, so programs don't give up and send everything again.
  A picture is read once in a conversation, not again with each message.
- **Trying out admin keys is slow now, everywhere.** Only the sign-in page had a limit, and it could lock you out; the same key in a header could be tried without end.
  Now each further wrong key costs a second, two at a time, and whoever is signed in or had the right key before doesn't notice.
- **Signing out really ends the sign-in**, and *Sign out everywhere* on the Settings page (Overview) ends all of them. Before, all browsers shared one that lasted 30 days.
  **You have to sign in once after this update.**
- **Requests that are never finished are closed after 30 seconds.** A few hundred of them could hold the proxy for ever.
- **Broken requests get one clear 400** and reach neither a machine nor the cloud. `HEAD` is answered, for monitors.

## 4.8.0

Changes show at once. Nothing has to be set, and settings, keys and history stay as they are.

- **What you change is seen right away, everywhere on the page**, without a reload: a machine you pause, a key you revoke, a priority or an order you
  change, a cloud account you add. Before, the button you had just pressed kept its own table from being drawn again until you pressed somewhere else, and
  the settings page renewed only the part in which something was changed.
- **Other open windows and devices show it too**, the dashboard within about 2 seconds, the settings page at once, the chat within 5. The pages don't ask the proxy more often for it.
- **If the proxy refuses a change, or doesn't answer, the switch goes back and the page says why.** On the dashboard it often said nothing.
- **Nothing you are typing is touched**: the cursor stays, open lists and pages stay open, and the page doesn't jump. A form you have begun to fill in is
  left alone. If the same setting was changed in another window meanwhile, the page says so and asks once more before yours replaces it.
- Two quick presses on ◀, ▶ or ↑ move the same thing by two places. The theme, signing in and signing out go along to the other windows of the browser.
- What was changed is marked for a moment, unless your system is set to less movement.
- Repaired: while you were signed out, the field for the admin key was emptied every 5 seconds. Changing the cloud permission or the trust level of a key
  could bring back the key's old name.
- The text about budgets says what really happens: a request that would go over a limit is refused.
- For programs: `/api/...` answers the admin with a mark (`X-Rev`), and [`GET /api/changes`](docs/CONFIGURATION.md) waits for the next change.

## 4.7.0

Three improvements for the queue and for tablets. Nothing has to be set, and settings, keys and history stay as they are.

### Next: serve a waiting client before all others

- **The button *Next* in the live queue**, beside each waiting request and on the client's page. The request is served as soon as a machine it can use
  is free, before everybody who waits and everybody who comes later, whatever their priority. What runs already is not interrupted.
- It is **for one request**: after it the usual order goes on, so nobody else waits longer than that one turn. The queue shows who is next, in which order if
  you marked several, and *Undo next* takes it back. The activity log has a line for each of it.
- Only the admin can do it, and visitors don't see that it was done. Trust levels count as before: it changes the order, never the machine.
- Details: [docs/ROUTING.md](docs/ROUTING.md#next-in-line).

### Paused machines are out of the way

- The top of the dashboard shows only machines that work. Paused ones stand below the others under *Machines*, on one line each with the button *Resume*, and the
  menu says how many there are. The settings pages use the same order. If every machine is paused, the top says so.
- A machine that you pause while it answers stays at the top until it is done.

### Everything in line

- **Dots stand beside their text**, everywhere. In the live queue they had slipped onto a line of their own when the window was as wide as a tablet.
- **The live queue and the recent requests fit on a tablet.** Names of clients were cut into single letters there, and buttons stuck out of their card.
- Boxes to tick stand beside the first line of their text, tables begin under their title, numbers end on one line, and small labels that
  move to the next line begin at its start.
- New tests measure all this in a real browser at six sizes, where Chrome or Chromium is installed.

## 4.6.0

Which model for which task, and less to see for visitors without the admin key. Nothing has to be set, and settings, keys and history stay as they are.

### Trust levels ([docs/MODELS.md](docs/MODELS.md))

- **Three levels**: *trusted* (your own machines, where all of them start), *limited* (a service that promises to keep nothing) and *not trusted* (every
  cloud account until you say otherwise). A single model can be set lower than the place it runs on.
- **An API key or a category can ask for a lowest level**, and its requests never go below it.
- Requests that must stay in the house, and the check for private data itself, only run on trusted machines.
- A level only makes things stricter: what goes to a cloud service is checked for private data at every level.

### What each model is good for

- **Your notes for each model** in Settings, tab *Models and trust*: what it is good for, a note, a price, beside what the proxy measured: waiting time, time to
  the first word, reading and writing speed on each machine.
- **One address for other programs**, `/v1/models/info`, so that they can choose a model for a task: trust, price, notes, abilities and figures. It needs a key made for
  it, which opens nothing else, and is off until you switch sharing on. The page shows exactly what a program gets.

### Without the admin key, less is shown

- The real names of machines, in the dashboard, `/metrics`, reply headers and error messages: visitors and programs without an approved key read *Machine 1* or
  the name you chose for sharing.
- Budgets and cloud accounts in `/metrics`. If your Prometheus used them, see [docs/UPDATING.md](docs/UPDATING.md#from-45-to-46).
- What others asked for: `/v1/queue` showed the requests of any client to everybody who sent its name.

### Repaired

- Two machines whose names differ only in an emoji or in letters like 家 can both be added.
- The chat page shows such names as they are.

## 4.5.0

A page for each client, and a new look. Nothing has to be set, and settings, keys and history stay as they are.

### See what a client does

- **Press a client** in the live queue, or wherever else its name stands. Its page opens from the side: what it runs and waits for right now, requests and tokens
  over 24 hours, 7 or 30 days, waiting time and speed with the slowest tenth, its models and machines, what went wrong and how often, what the privacy
  check did, its key and limits, and its last 50 requests. From there it can be put first in line, slowed down or paused for 30 minutes.
- The page has an address of its own (`/dashboard#client=...`), so it can be bookmarked. Only the admin sees it.

### A new look for dashboard, settings and chat

- **At the top, what happens right now**: who waits, and a lane for each machine with the requests on it and the places that are free.
- Each client has a mark in its own colour, the same in the queue, the lists and the charts.
- Three large figures with their course instead of ten equal boxes, and the parts of the page in an order: queue, use, clients, machines, cost, log.
- On a phone every button is big enough for a thumb, and rows show only what they have to say. Text is easier to read in light and in dark.
- Movement stops for people who switched it off on their device.

### Repaired

- Signed-out visitors no longer see the events, in which names of clients and addresses can stand.
- On a busy computer the statistics, and since 4.4 also an export, could miss the requests of the last moment.
- A record that something else wrote into the database made a whole export unusable.

## 4.4.0

The figures for other programs, and the history as a file. Everything new is off until you use it, in the settings.

### Share the figures ([docs/SHARING.md](docs/SHARING.md))

- **Home Assistant** shows tokens, requests, waiting time, speed, errors, cost and the state of the machines by itself, through an MQTT broker.
  Switched off, the sensors are removed again.
- **One address** (`/v1/stats`) and **a live stream** (`/v1/stats/stream`) for your own programs, **counters for Prometheus**, and a dashboard for Grafana.
- Shared are sums and measurements, never a request, an answer, who asked, an address or an error message. Each program gets a key that opens
  nothing else. Machines are called *Machine 1, 2 ...* until you choose a name for sharing. The page shows exactly what each receiver gets.

### Export and import of statistics and logs

- **One file with the whole history**, before a big update or to move to another computer. The file and the page say what is private in it;
  one tick leaves that out. Only with the admin key.
- **Import** shows first what would be added, then adds all of it or nothing, after a copy of the database. Nothing is added twice, nothing that is here is
  changed. Records keep their time.

### Repaired

- Records of requests that came while the database was busy for more than 10 seconds were lost.
- Names of AI models such as `Qwen/Qwen3-Coder-480B-A35B-Instruct-FP8` were hidden from cloud models as if they were keys.

## 4.3.0

What the checks still missed. 64 known cases of 4.2 are closed, and about 220 more that were found while trying; no
known one is left open in `app/privacy_cases.json`. **The patterns can't know a name in a sentence or what is private by its
meaning** (illness, money, plans): keep a local checking model set, and look at your own texts under Preview before you
switch cloud models on.

### Found by the patterns now, without a model

- **Passwords and codes in 26 languages**, before or after the word that tells ("Sunflower77x is the wifi password"), beside a
  user name, in commands, made of ordinary words, spelled letter by letter, or written as codes of letters. Door, alarm, card and
  two-factor codes, licence keys, backup codes, wallet words, smart home pairing codes.
- **Personal numbers and places**: identity numbers of 11 countries, passports, licences, insurance and customer numbers, dates of
  birth, number plates, card codes, accounts, phones and e-mails in more spellings, streets with a number, coordinates in links
  and in words, user names in folders, profiles, names in mail headers, greetings and signatures.
- **Split values**: a short answer to "What is the door code?", a key in two halves. A secret that is spread over two parts of one
  message keeps the request local.
- **Names in other forms**: once found, also `Mikon`, `Mikolle`, `SaraPhone`, `sara2`, `saranphone`. A name that is still readable at the
  end keeps the request local.
- **Keys that look like ids**, when the sentence says that they are keys; text packed as hex or base64; password hashes.
- **Home Assistant**: names of things, places, hosts and users in its own fields. A cloud model can still work on a dashboard.

### Replies

- **A real value is no longer put into a web address that you didn't mention**, in answers and in tool calls, also for commands
  that need no `http://` (`nslookup`, `ssh`, `curl host`). Setting `protect_links`, on by default.

### Fewer harmless texts changed

- Version numbers, order and part numbers, commit links, freephone numbers, support addresses of well-known companies, plots and
  constants stay as they are.

### Settings page

- The self-test starts with the lasting test set: what is missed per kind, by the patterns alone and with the model, with the
  examples. It shows numbers of cases and no percentage any more: "100%" of a few samples read as if nothing could get through.

### Faster

- A text that was checked before isn't searched again, so a long conversation costs almost nothing per turn.

## 4.2.0

The leaks that needed nothing but an ordinary request are closed. **Update before switching cloud models on.**

**Not closed yet**, and planned for 4.3: with patterns alone (the local checking model may catch part of it) passwords in
other languages and word orders, several kinds of personal numbers, values split over messages, names inside other
words or in Finnish forms, and keys that look like ids. Every such case is listed in `app/privacy_cases.json` with the
mark `gap`. The safe choice is to leave cloud models off until then.

### Update from 4.1

- **Docker: the port now listens on this computer only, unless `.env` says otherwise.** If other computers or phones use
  the proxy, it needs `PROXY_BIND=0.0.0.0` in `.env` before the update; step A5b of the update guide writes the address it
  has now. The dashboard and `/api/state` (`only_here`) say it when other computers can't reach the proxy. The image is tagged with its version instead of `latest`, and the
  Python image and `cryptography` have fixed versions.

### Private values that could get through and are now hidden

- **A password followed by ordinary words** (`password: ... for the router`, `(the old one)`, `is the new one`), in
  lines, tables, tool calls and codes. The value alone is then hidden everywhere else in the request too, also the user
  name and password out of a link (`postgres://user:password@host`).
- **Only known fields leave.** The request for a provider is built from a list of known fields with known types. Fields
  nobody knows, free text in `service_tier` or `role`, pictures hidden in a text part, and call ids (replaced by
  `call_1`, `call_2` ...) can't carry anything out. An unknown kind of message part stays local.
- **Claude's thinking blocks** go back only if this proxy received them itself in the same conversation. Before, any text
  in `thinking_blocks` was passed on unread.
- **A picture is sent only when it was provably read.** The local model has to say that it saw the picture and could read
  all of it, its answer must not be cut off, and it must have read a random number from a test picture before. Before, "I
  can't see any image" counted as harmless. Animations and thumbnails, which nobody read, are removed.
- **What the local model finds is never forgotten.** `Mikko Virtanen` for `Virtanen, Mikko` or `5A3` for `5 A 3` is found
  in the text; what can't be found is asked once more, and then the request stays local. Before, it was sent.
- **Each API key has its own placeholders.** Two people whose programs start with the same words shared one store: one
  could ask the model for `__SECRET_1__` and got the other's password. Only placeholders of the same request are put back.
  Running conversations get new numbers once.
- Pictures and other data packed inside a text are always hidden, and a certificate that was cut off no longer hides the
  random strings after it from the check.
- Not passed on any more: OpenRouter's `models`, `route`, `plugins` and `transforms`, audio output, and the place in
  `web_search_options`.

### Tests

- `app/privacy_cases.json` is the lasting test set of the gatekeeper: 150 made-up leaks and 50 harmless texts, sent
  through the whole proxy to a stand-in cloud. Known gaps are marked with the step that will close them; a new one fails
  the build.

### Reliability

- **One failed request can't block the others any more.** Any unexpected error gives the request's place in the queue
  back and the client gets one clear error. Before, an odd address such as `/v1/café` stopped the proxy for everybody
  until a restart, and anyone in the network could do that, without a key.
- Machine and client names with emoji or letters outside Latin work in reply headers (percent-encoded there).
- An address that tries to leave `/v1` (`/v1/../admin/...`) gets `404` instead of being passed to a machine.
- After a streamed request that had to wait, an error on the same connection is a proper answer again.

### Thinking levels

- `/v1/models` lists each model's thinking levels in the field names apps read: `reasoning` (`supported_efforts`,
  `default_effort`, like OpenRouter), `supported_parameters` and `capabilities` (`thinking`, `vision`), next to
  `reasoning_efforts`. New: `GET /v1/models/{id}`.
- A request with a level and `enable_thinking: false` no longer fails on templates such as Qwen4's: the level wins.
- The chat page has a level picker with the levels of the selected model, and the dashboard shows each request's level
  in the live queue and recent requests (grey = the model's default).

## 4.1.0

Safer for new installs, and ready to share.

- **A new install makes its own admin key** on the first start, in the file `admin_key` in the data folder. Before, a new
  install without a key could be changed by anyone who could reach it. Existing installs keep working as they are;
  `open_admin` keeps a new one open on purpose.
- **Other web sites can't change settings any more.** Without an admin key, any page open in your browser could. `/v1`
  can still be used from any page; the new `cors_origins` limits it to the ones you list. If you have your own web page
  that reads `/api/...`, add its address there.
- Requests over 100 MB (`max_body_mb`), with a broken length or sent in chunks get a clear error.
- The pages tell the browser to load nothing from other sites, and the Python version is no longer sent.
- A category whose machines are all running other models now says so, instead of "No machine is set up to serve it".
- `install.sh` starts without example machines.
- The README is shorter; details moved to `docs/ROUTING.md` and `docs/CONFIGURATION.md`.

## Privacy fixes between 4.0.1 and 4.1.0

**The 4.0.1 on GitHub does not have these.** Update before switching cloud models on. Nothing changes for local models.

### Values that could get through and are now hidden

- **Tool-call arguments**: a value whose key gives it away (`{"password": "x"}`, `{"pin": 4471}`), keys that are
  themselves private (`{"192.168.1.5": ...}`), defaults in tool schemas, and `name`/`value` pairs.
- **Text without Latin letters** (Arabic, Cyrillic, Greek, Chinese ...) was never shown to the checking model.
- **Attachments nobody could check** (documents other than PDF, audio, video) were passed on. They now stay local. A
  picture pasted inside a text is hidden.
- Secrets in escaped JSON, XML, YAML blocks and lists, Markdown and CSV tables, byte lists (Zigbee `network_key`),
  `sshpass -p` / `mysql -p` and similar commands, and `redis://:password@host` links.
- Passwords that contain `(`, `%d`, `{}` or start with `!`, `*`, `#`; key names such as `password2`, `pw`,
  `PGPASSWORD`, and "password" in other languages; about 19 more API key formats; PINs in sentences; Finnish
  identity codes.
- The same secret written URL-, base64-, hex- or HTML-encoded; look-alike and invisible characters; names in parts
  (`Virtanen` after `Mikko Virtanen`) or with an ending (`Saras`).
- Always-hide words of 5+ letters are found inside longer words too (`Rosewoods`, `rosewoodwifi`).

### Stricter

- After replacing, the request is searched once more for every secret found; if one is still readable it stays local.
- Wrong privacy settings (a mistyped name, a text instead of a list) are refused instead of silently protecting nothing.
- The Preview runs the final check in patterns-only mode too, and lists what the model found.

### Settings page

- Six tabs instead of one long page, a "Find a setting" box, a setup checklist, plain names for what is hidden, a
  warning when a kind is off, and a bar with Save / Discard while privacy changes are unsaved.

## 4.0.1

- **Thinking levels for apps.** `/v1/models` lists each model's thinking levels in the field names apps read:
  `reasoning` (`supported_efforts`, `default_effort`, like OpenRouter), `supported_parameters` and `capabilities`
  (`thinking`, `vision`), next to `reasoning_efforts`. Categories and aliases show the levels of their first model.
  Taken from LocalLLMServer 1.4.1+ (`reasoning` in `/admin/info`), or built from `reasoning_efforts` of older ones.
  New: `GET /v1/models/{id}`.
- **A level always turns thinking on.** A request with a level and `enable_thinking: false` no longer fails on
  templates such as Qwen4's (the level wins).
- **Chat page:** the Thinking checkbox is now a level picker with the levels of the selected model.
- **Dashboard:** the live queue and recent requests show each request's thinking level (grey = the model's default).
  The levels come from the machines every few seconds, so a different model brings its own levels automatically.

## 4.0.0

The proxy now scales to dozens of machines and hundreds of clients, survives busy machines better, routes images,
long prompts and PDFs to machines that can take them, and can optionally send requests to paid cloud models behind a
local privacy gatekeeper. Settings, approved keys and history from 3.x carry over.

### Scaling

Measured with `tools/loadtest.py` (30 fake machines, 300 clients, one laptop): about 81 requests/s routed instead of
4.9, and about 12 ms of proxy CPU per request instead of 210 ms.

- Settings are read from a shared snapshot instead of being copied on every look-up.
- Waiting requests are indexed per machine slot and woken only when a slot they can use frees up, instead of every
  request re-checking every 0.5 s.
- The place-in-line estimate is worked out every few seconds instead of on every wake-up.
- Request logs are written in batches by one thread.
- The listen queue is 4,096 connections (was 128).
- Dashboards share a 5-second stats cache.
- Paused machines aren't health-checked any more (they are checked again when resumed).

### Reliability

- **Slow health checks don't mark a busy machine offline.** A machine that connects but answers slowly stays online
  until `health_misses` (3) slow answers in a row, each allowed `health_timeout` (10 s). A refused connection still
  counts at once. Busy machines keep their prompt-cache memory.
- **A machine that answers "busy" gets fewer requests for 10 minutes.** If it answers 409/429 while the proxy
  thought it had room, the proxy learns its real capacity: at most what it was running then.
- **Retries of a busy machine back off** (2, 4, 8 ... 30 s) instead of every 2 s.
- **The circuit breaker forgets old failures** when a machine comes back after an outage, so one later failure can't
  trip it.

### Routing

- **Queue status in the reasoning field** (opt-in). With the request header `X-LocalLLM-Status: reasoning`, a
  waiting streamed request also gets its place in line as real chunks in `delta.reasoning_content` /
  `delta.reasoning` ("Queued: 2 ahead of you, 1 running, about 5 min."), which apps like OpenCode show. Sent when
  the numbers change, else once a minute, always before any model output.
- **Early headers for background streams.** A streamed background request gets its headers and `: working`
  keep-alives at once, even when a machine takes it straight away (its reply is still collected completely before it
  is sent). Clients with header timeouts no longer give up and retry.
- **Keep-alives before the first byte.** While a machine reads a long prompt, a streamed request starts its stream
  after `keepalive_seconds` (15 s) and gets SSE comments (and, with the status header, "Reading your prompt on
  ..."), so idle timeouts don't drop it. A failure after that still moves to the next machine.
- **Images only to vision models.** A request with images skips models a machine serves text-only, instead of a
  wasted round trip or a model switch. If no model in its chain reads images: a clear `400 images_not_supported` at
  once.
- **Context-aware routing.** A long prompt skips machines whose context window is too small, as long as some machine
  can take it whole (a smaller machine might silently compact the conversation).
- **Richer `/v1/models`.** Each model, category and alias lists `context_length` (also as `max_context_length` and
  `max_model_len`), `vision`, `reasoning_efforts` and, for categories, `priority` and `description`.
- **PDF attachments.** `file` / `input_file` parts with a PDF become its text plus page images (first 20 pages at
  110 dpi; `LLM_PROXY_PDF_MAX_PAGES`, `LLM_PROXY_PDF_DPI`), which any vision model can read. Needs poppler
  (`pdftoppm`, `pdftotext`; in the Docker image). Without it: a clear `400 pdf_not_supported`.
- **Queue timeouts aren't retried at once.** A request that waited too long in line gets `503 queue_timeout` with
  `x-should-retry: false` and `Retry-After: 600`, so SDKs don't put it straight back in line for hours.
  `queue_timeout_status` changes the status (e.g. `422` for clients that retry every 5xx).

### Security

- **Clients' `Authorization` headers are never passed on** to machines or providers. A machine that requires a key
  gets the one set for it (`backends[].api_key`, or `POST /api/machines/settings`). Machine keys never appear in
  `/api/state`.
- **`X-Forwarded-For` / `X-Real-IP` are believed only from `trusted_proxies`** (default: this machine only;
  `PROXY_TRUSTED_PROXIES` in `.env`).
- **Signed-out `/api/state` is reduced** to routing health: no client names, keys, addresses, machine URLs, errors,
  alert targets or limits.

### Cloud & privacy (optional, off by default)

Details: [docs/CLOUD.md](docs/CLOUD.md).

- **Cloud models**: Anthropic, OpenAI, DeepSeek and OpenRouter with API keys, several accounts each. One canonical
  name per model, mapped to each provider's id. Only for approved API keys with *cloud allowed*; names, IP addresses
  and unapproved keys are refused. Used only when a request names a cloud model or cloud category.
- **Privacy gatekeeper**: every part of the request is checked by code (`sanitize.py`: secrets, keys, tokens,
  addresses, card numbers, IBANs, GPS ..., and values under secret-looking key names in YAML/JSON/INI/.env) and by a
  local model (`gatekeeper.py`: names, street addresses, secrets in sentences). The model can only make things
  stricter; it fails closed. Images are read by a local vision model first (`images.py`); metadata (EXIF/GPS, PNG
  text) is stripped from images that go out.
- **Placeholders and vault**: consistent per conversation, realistic stand-ins for IPs, MACs and e-mails, stored
  encrypted (`vault.py`, AES-256-GCM via `PROXY_VAULT_KEY`), deleted 7 days after last use. Real values are put
  back into replies, across stream chunks and inside tool-call arguments (`restore.py`).
- **Kept local**: anything doubtful is answered by a local category instead, with `X-LocalLLM-Note: kept local
  (<reason>)`. Cloud replies carry `X-LocalLLM-Privacy`.
- **Budgets** (`budget.py`): money and token limits per day, week or month; reserve before, settle after; alerts at
  80% and 100%; `429 budget_exceeded`.
- **Accounts and failover** (`accounts.py`): rate limits cool down, empty accounts are skipped and re-checked,
  revoked keys are disabled, provider errors open a circuit breaker; conversations stick to their account for the
  provider's prompt cache.
- **Anthropic translation** (`anthropic_api.py`): OpenAI chat format to the Messages API and back, incl. tools,
  streaming, images, thinking (signed thinking blocks round-trip via `thinking_blocks`) and prompt-cache markers.
- **Claude Code add-on** (`claude_code.py`): chat-only use of your own subscription, all tools off; personal use
  only; Docker build argument `WITH_CLAUDE_CODE=1`.
- **Settings page** (`/settings`, admin only), **Preview** (what would be sent), **Self-test** (fake samples with
  planted secrets and names; catch rate per kind), and a **7-day record** of the anonymised requests as sent.
- New dependency for these features only: `cryptography` (in the Docker image). Everything else stays standard
  library.

### Ops

- **`/metrics`** in Prometheus text format: machines up, running and capacity, queue waiting/running/oldest wait,
  uptime, and the cloud gauges. No labels with client names or IP addresses.
- **`tools/loadtest.py`**: the real proxy in front of many fake machines and clients; reports throughput, latency
  percentiles, proxy overhead, errors and CPU.
- New request-log columns (`backend_id`, `busy_retries`, `provider`, `account`, `cost_usd`, `verdict`, `findings`,
  `internal`), added automatically on the first start.
- The Docker image adds poppler (PDFs), tzdata (budget periods) and `cryptography`; the optional Claude Code variant
  adds Node.js.
- New docs: [docs/DOCKER_SETUP.md](docs/DOCKER_SETUP.md), [docs/UPDATING.md](docs/UPDATING.md),
  [docs/CLOUD.md](docs/CLOUD.md), [CONTRIBUTING.md](CONTRIBUTING.md).

## 3.x (summary)

Versions before 4.0 had no changelog. The main steps:

- **3.0**: the project layout used since (code in `app/`, settings in `config/config.json`, data in a separate data
  folder); background work waits for idle machines according to recent demand (`background_activity_window`,
  `background_busy_requests`).
- **3.2**: the admin key: changing settings needs it, API keys need approval for normal priority, unapproved and
  untagged callers count half (`unapproved_weight`, `unapproved_priority`); `strip_tools_models` for models too small
  to use tools.
- **3.4**: prompt-cache-aware ordering: an agent's next turn goes back to the machine that has its conversation
  cached (`cache_affinity_seconds`, `cache_conversations`, `cache_min_tokens`).
- Also during 3.x: client weights (`-2x`), timed boost / throttle / pause per client, the place in line
  (`/v1/queue`, `X-LocalLLM-Queue-Ahead`), thinking options retried without them when a model refuses them, and
  reasoning levels mapped onto what a model accepts.

Before 3.x: categories and priorities, background aging (2.x); failover between machines and the dashboard (1.x).
