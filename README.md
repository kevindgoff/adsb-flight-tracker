# Home ADS-B flight tracker

A small Python web app that runs beside PiAware. You type in the flights you
care about; it watches your receiver, shows them on a map with a countdown,
keeps a status log every few minutes, and announces them on your Home
Assistant speakers when they come in range, at 10 minutes out and when they land.

It reads the `aircraft.json` file that dump1090-fa already writes once a
second, so SkyAware and FlightAware feeding are untouched, and PiAware
updates won't break it. Standard library only: no `pip install`.

## Install on the PiAware Pi

```bash
sudo mkdir -p /opt/flight-tracker && sudo chown pi: /opt/flight-tracker
# copy this folder's contents into /opt/flight-tracker, then:
cd /opt/flight-tracker
cp config.example.json config.json
chmod 600 config.json          # it holds your Home Assistant token
nano config.json               # see "Settings" below
python3 -m flight_tracker --config config.json   # try it, Ctrl-C to stop
```

Open `http://<pi address>:8090/`.

To run it all the time:

```bash
cp flight-tracker.example.service flight-tracker.service   # your copy; git ignores it
nano flight-tracker.service          # change User= if your login isn't pi
sudo cp flight-tracker.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now flight-tracker
journalctl -u flight-tracker -f      # logs
```

After changing your `flight-tracker.service`, copy it again and run
`sudo systemctl daemon-reload && sudo systemctl restart flight-tracker`.
Python 3.8 or newer is needed (`python3 --version`).

## Settings (config.json)

- **receiver**: where to read aircraft. On the Pi, `file:/run/dump1090-fa/aircraft.json`
  is the most direct; `http://127.0.0.1:8080/data/aircraft.json` also works. From
  another machine, use `http://<pi address>:8080/data/aircraft.json`.
- **default_airport / airports**: Dulles, Reagan and BWI are built in. Add others with name, lat, lon.
- **tracking.announce_minutes_out**: a list, e.g. `[20, 10]` for two warnings.
- **tracking.status_every_minutes**: how often a status line goes in the log while a flight is in range.
- **home_assistant**:
  - `url` and `token`: make a long-lived access token on your HA profile page, under Security.
  - `satellites`: the `assist_satellite.*` entities to announce on (Satellite1 and HA Voice).
  - `media_players`: the matching `media_player.*` entities whose volume is raised.
  - `announce_volume`: 0.8. The app reads each speaker's level first and puts it back after.
  - `usual_volumes`: levels to restore if a speaker's level can't be read.
  Look up the exact entity IDs in HA under Settings, Devices & services, Entities;
  the ones in the example are placeholders.
  Leave `token` empty to run without speakers.

Test the speakers from a shell:
`curl -X POST http://<pi address>:8090/api/test-announce -d '{}'`

## FlightAware AeroAPI key (optional)

The key is a paid credential, so it never goes in `config.json`, on a command
line, in the web page or in the logs. Store it one of these ways:

- **Running by hand**: `python3 -m flight_tracker.aeroapi set-key` prompts for it
  without echoing and saves it to `~/.config/flight-tracker/aeroapi_key` (mode 600).
- **As a service**: follow the comment in your `flight-tracker.service` to put it in
  `/etc/flight-tracker/aeroapi_key` (root-only) and enable `LoadCredential=`; systemd
  hands it to the app without the `pi` user being able to read the file.
- **Quick test**: `AEROAPI_KEY=... python3 -m flight_tracker ...` also works.

Check it with `python3 -m flight_tracker.aeroapi check`. The app refuses a key
file other users can read, and only sends the key over HTTPS to
`aeroapi.flightaware.com` (redirects are refused). To keep it somewhere else,
set `"aeroapi": {"key_file": "/path/to/file"}` in `config.json`.

With a key set up, each flight you add is looked up on FlightAware until your
receiver hears it: where it's coming from, its tail number and the callsign it
really flies under, FlightAware's arrival estimate (the countdown follows it),
and takeoff, delays, cancellation and diversion, which are logged and announced.
Once the receiver hears the flight, no more calls are made.

Every call is billed, so the app stops at `aeroapi.max_calls_per_month`
(default 500; the count is in `aeroapi_usage.json` in the data folder and shown
at the top of the page). A typical flight costs about 5–12 calls: one when
added, one a couple of hours before departure, one around takeoff, then every
30 minutes in the air (every 15 in the last hour). Other settings:
`delay_alert_minutes` (default 15) and `announce` (turn off `departed`,
`delayed`, `cancelled` or `diverted` announcements). Nothing is spoken for
what's already true when you add a flight; it goes in the log.

## Using it

- **Flight**: `UA1234`, `DL 567` or a callsign like `UAL1234`.
- **Tail number**: add it (e.g. `N320NB`) when a flight might not broadcast its
  callsign; some airline flights don't. US tail numbers are turned into the
  aircraft's hex code automatically; for others, type the hex code.
- **Who's on it**: used in announcements: "Sam's flight, United 1234 is in range…"
- **Expected**: optional, e.g. `9:30 PM`. Shows a countdown before the flight reaches the
  receiver. Once it's heard, the countdown switches to the receiver's own estimate.

Each flight goes Waiting → In range → On final → Landed. Landing is called when a
flight on short final (within 8 nm, below 3,000 ft) stops being heard for 45
seconds, or reports being on the ground. The landing time shown is an estimate.
Landed flights clear off after an hour. The watch list survives restarts.

## Limits

- Without a FlightAware key: no estimate before a flight reaches the receiver
  unless you give an expected time, and regional flights (United Express, Delta
  Connection, American Eagle), which broadcast the operating airline's callsign,
  need their tail number. With a key, both are filled in for you.
- Announcements need Home Assistant up; problems show at the top of the page.
- No login: anyone on your home network can open the page. Don't forward the port.

## Tests

`python3 -m unittest discover -s tests -t .`
