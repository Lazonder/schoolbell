# Schoolbell

[Nederlands](README.nl.md) · English

A school bell that runs on a Raspberry Pi — or any other Linux
computer, such as an old laptop. It plays sounds at the times you
set, has a web page where you manage everything from your browser,
and can show a big countdown to the next bell on a screen in the
staff room.

Built for use inside a school network. The interface is available
in Dutch, English, German and French.

---

## What it does

**Schedules**: you make one or more *schedules* (the Dutch word
"rooster"). A schedule is a list of moments — each moment has a
time, a name like "Start of class" or "Lunch break", and a sound
file. You can assign a different schedule to every weekday (the
*default week*, "standaardweek"), or override one specific date in
the *calendar* ("agenda"). Dates without an override follow the
default week: change it, and the whole calendar changes along.
Overrides are highlighted in the calendar.

**Sounds**: upload your own mp3 / wav / ogg files through the web
page and pick which one rings at each moment. Each moment can also
have an optional **warning bell** that plays a few minutes before
the main one — handy for "two minutes left" cues.

**Stop button**: a long jingle blaring over the intercom at the
wrong moment? One click on *Stop playback* (on the Sounds page)
silences everything right away — test sounds and a scheduled bell
that is still playing alike.

**Holidays**: the bell fetches the official Dutch school holidays
from rijksoverheid.nl by itself, about once a month (or right away
with *Refresh from rijksoverheid.nl* on the calendar page). One click
on *Import holidays* then switches the bell off in every week that
falls inside a holiday, for the region you chose in *Settings*.

**Public countdown**: visit `https://<pi-ip>/now` from any browser
in the school. You'll see a big "Next bell: Lunch break / 3:42"
display that updates by itself. Nothing to log into.

**Health page**: visit `/healthz` to get a quick yes/no on whether
the system is working. Useful if you want to set up automatic
monitoring.

---

## How it's put together

A *daemon* — a program that runs all the time in the background —
plays the bell sounds at the right moments. A *web app* lets you
edit the schedules from your browser. The two talk to each other
through a small internal API.

```
Your browser
   ↓ over the school network (HTTPS)
Nginx (a web server) on port 443
   ↓ (port 80 redirects to 443 automatically)
The Schoolbell web app (Flask)
   ↑ the daemon asks it every few seconds what to ring
Schoolbell daemon → speaker
```

`Nginx` and `Flask` are the two pieces of standard web software
this app runs on. You don't need to know them in detail — the
install script sets them up for you.

---

## Installing it

You need:

* A Raspberry Pi (any model with audio output, tested on Pi 3 and 4)
* A fresh install of **Raspberry Pi OS**
* An admin (`sudo`) account
* Internet access for the install

No Raspberry Pi at hand? Any computer running Debian or Ubuntu
Linux works the same way — an old laptop is fine, and brings its
own screen, keyboard and battery. (Windows is not supported: the
app relies on Linux-only features for audio and file locking.)

Then:

```bash
git clone https://github.com/Lazonder/schoolbell.git
cd schoolbell
sudo ./install.sh
```

The script does everything: installs Python, sets up the web server,
creates a random admin password, and starts the bell daemon. It
prints the password **once**, in a box about halfway through its
output (step 4b) — write it down. The script keeps printing after
that, so scroll back up if you missed it.

When it's done, open a browser to `https://<your-pi's-ip>/`
(or `https://schoolbell.local/`). The first visit per device will
show a "connection is not private" warning — that's expected for a
self-signed certificate inside a school LAN. Click *Advanced →
proceed*. See the admin guide for details.

For full installation details, troubleshooting, and how to recover
a lost password, see the [Admin guide](docs/admin-guide.md).

---

## Languages

The interface is available in **Dutch**, **English**, **German**
and **French**. Pick one in *Settings* (or *Voorkeuren* in Dutch).
The default is Dutch; setting *Automatic* makes the page follow the
language of the visitor's browser.

Want to add another language? See [CONTRIBUTING.md](CONTRIBUTING.md)
— no programming needed for translation work, just a `.po` file
editor.

---

## Users and security

Everyone who manages the bell gets their own account. An **admin**
can do everything, including creating accounts; a regular user only
sees the tabs an admin granted them (for example only *Sounds*).
Permission changes take effect on the user's very next click — no
need to log out and back in.

Some protection is built in: all traffic runs over HTTPS, forms are
protected against forged submissions from other websites, and
whoever keeps guessing passwords is automatically blocked for a
while. Still, the app is designed for a school network, not for the
open internet.

---

## Roadmap

Planned additions: password reset by e-mail. See
[docs/roadmap.md](docs/roadmap.md) for the full list with scope and
motivation per item. Multi-user support with per-tab permissions
is already in — see
[docs/admin-guide.md#user-management](docs/admin-guide.md#user-management).

---

## What if something breaks

The daemon writes a *heartbeat file* every couple of seconds so
the web page knows it's alive. If you see a red dot in the top
bar of the web page instead of a green one, the daemon stopped.
Check the logs with:

```bash
journalctl -u schoolbell-daemon.service
```

For more on debugging, see the [Admin guide](docs/admin-guide.md).

---

## License

Schoolbell is released under the **MIT license** — see the
[LICENSE](LICENSE) file. In short: you can use, modify and share
this code freely, including in commercial settings, as long as you
keep the copyright notice in copies you distribute. There is no
warranty.

---

## Built with

[Flask](https://flask.palletsprojects.com/) ·
[Flask-Babel](https://python-babel.github.io/flask-babel/) ·
[pygame-ce](https://pyga.me/) ·
[gunicorn](https://gunicorn.org/) ·
[nginx](https://nginx.org/) ·
[Raspberry Pi OS](https://www.raspberrypi.com/software/)

---

## Acknowledgements

The earliest idea for Schoolbell was inspired by
[AlarmPi](https://github.com/MckennaCisler/AlarmPi) by Mckenna
Cisler — a Raspberry Pi alarm clock with a web configuration
interface. Schoolbell shares no code with AlarmPi and has grown
into a different project for a different purpose (a school bell on
a school network rather than a personal alarm clock), but the
original spark of "Pi + daemon + web interface + sound files" came
from there.
