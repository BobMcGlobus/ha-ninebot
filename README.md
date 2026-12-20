# Ninebot Scooter — Home Assistant integration

A local, Bluetooth-LE integration for **Segway / Ninebot** kick-scooters. No
cloud account, no MQTT, no bridge — Home Assistant talks to the scooter directly
over BLE (through the local adapter or any connectable ESPHome Bluetooth proxy).

Both protocol generations are implemented: the classic one used by the MAX G30 and
its relatives, and the newer AES-encrypted one used by models such as the Max G3.
See [Model support](#model-support) for what is confirmed on real hardware, and
[the account lock](#newer-models-and-the-account-lock) if a newer scooter refuses
to pair.

> **Status: beta.** Sensors and controls are confirmed working on a **MAX G30D**,
> an **F65I** and a **Max G3**; sensors on an **F40**.
> Started as a packaged, HACS-installable fork of
> [ownbee/ninebot-integration](https://github.com/ownbee/ninebot-integration) +
> [ownbee/ninebot-ble](https://github.com/ownbee/ninebot-ble), with the protocol
> library and its `miauth` crypto **vendored in** so nothing is pip-installed at
> runtime.

## What you get

Sensors, polled while the scooter is awake and in range:

- **Battery**: charge %, voltage, current, two temperatures, health, capacity,
  remaining mAh, BMS serial & firmware
- **Ride data**: total mileage, trip mileage, remaining & predicted range,
  average speed, total/riding operation time, power (W)
- **Controller**: body temperature, supply voltage, firmware versions (ESC / BLE),
  error & alarm codes
- **State**: lock, speed-limit, buzzer/alarm, activated, external battery present,
  operating mode (Normal/Eco/Sport), KERS level, cruise control, tail light,
  configured speed limits

Entity names and their states are translated into German; anything else shows
in English. More languages are a translation file each
(`custom_components/ninebot_scooter/translations/`).

### Controls

Every control reads the register back after writing and raises an error if the
scooter did not accept the change. A value read back is not proof that anything
changed on the scooter: on a G30D the tail light and ride mode registers took the
new value, or refused it, without any visible effect. Which values the Segway app
writes for these on a G30 is being checked.

- **Lock** — the scooter's built-in lock, with the commands the app uses (since
  v0.20.0b6). Locking is refused unless the scooter reports standing still.
- **Ride mode** (select): Normal / Eco / Sport
- **Recuperation / KERS** (select): Off / Medium / Strong
- **Cruise control** (switch)
- **Tail light** (switch)

#### Controls on an E2

The E2 family speaks the classic protocol but keeps several settings elsewhere
than a G30 does, so it gets its own controls, mapped from the app on an E2 Plus
([#17](https://github.com/BobMcGlobus/ha-ninebot/issues/17)):

- **Energy recovery** (select): Off / Low / Strong
- **Start speed** (select): 3 / 4 / 5 km/h
- **Ride mode** as a sensor only: the scooter switches it with its button, and
  the app cannot change it either.

The G30's tail light, cruise control, lock and speed-limit controls are not
created on an E2: there they would write registers that mean something else.

#### Controls on the newer protocol (Max G3 and relatives)

A capture of the official app changing settings on a Max G3 ([#8](https://github.com/BobMcGlobus/ha-ninebot/issues/8))
showed exactly how it writes each one, so these are reproduced byte for byte —
the integration sends the same command the app does, and reads the value back to
confirm it took:

- **Energy recovery** (select): Off / Low / Standard
- **Start speed** (select): 3 / 4 / 5 km/h. What the app offers depends on the
  country; a scooter set to something else, such as 0 km/h, shows that value,
  but the integration only sets these three
- **Charge limit** (number): 80–100 %
- **Auto power-off** (number): 1–30 min
- **Sound volume** (number): 5–100 %
- **Custom button** (select): what the leftmost handlebar button does — hazard
  lights / energy recovery level / Boost

All six are confirmed on a Max G3, the labels included, by checking what the
app shows after each change. Energy recovery shipped in v0.18.0 and v0.18.1 as "Ride mode" by mistake:
on a Max G3 it changes the energy recovery level, not the mode on the dashboard.
Switching the ride mode is not supported: no capture so far shows the app doing
it. The current mode (Walk / Eco / Drive / Sport) is shown as a sensor. On an F3 the same register was read as the ride mode, so if you own
one, please say in an issue whether it follows the app's energy recovery setting
or the mode button.

Only settings whose register, range and effect are unambiguous are exposed.
Several more that the app writes — the on/off switches for traction control,
hill-hold, the alarm and the lights, the per-mode speed limits, and a few
registers whose purpose is not yet clear — are deliberately left out until each
is confirmed, because a wrong value in a register whose meaning is uncertain is
the one way to put a setting into a state the app cannot undo. They will be added
as they are pinned down.

> **Help wanted: the LightBar and under-deck lights on the Max G3.** According
> to Segway's app, the LightBar (the daytime running light on the handlebar) is
> not supported on German and Italian versions of the Max G3, and the white /
> yellow under-deck lights are only supported outside the EU. The scooter the
> capture above came from is a German one, so there is no record of how the app
> switches either, and as far as we know they cannot be switched on the scooter
> itself. If your app shows one of these settings and you can record an Android
> Bluetooth log (see
> [Getting in anyway](#getting-in-anyway-reuse-the-apps-password)) while switching
> it on and off a few times, please open an issue. **Do not attach the log
> publicly:** it contains your scooter's pairing password. We will sort out a
> private way to send it.

Not every model pairs the same way. A G30D registers Home Assistant when you
press its power button; an **F65I never acknowledges pairing at all**, and a short
press on it just toggles the headlight. That turns out not to matter: the
encrypted session is established by the first exchange, so where the confirmation
never arrives the integration checks whether the scooter answers an encrypted
read and carries on if it does. It remembers that per scooter, so later polls skip
the wait.

Locking flips a single bit of a packed status word, leaving the other flags in it
untouched. Some firmwares may only permit this from the official app — you'll get
an explicit error rather than a silent no-op.

The **polling interval** (default 30 s) is configurable under the integration's
**Configure** button.

**In range**, **Last seen** and **Signal strength** stay current for a parked
scooter whatever this is set to. They come from Home Assistant's own record of
the scooter's Bluetooth packets and need no connection, so they wake nothing.
Last seen is refreshed every few minutes while the scooter stands still, and
In range switches off about five minutes after the last packet.

The **parked polling interval** (in minutes, default 0 = off), also under
**Configure**, reads a scooter that is parked but still in Bluetooth range.
Without it a parked scooter is read when it turns up and then not again until it
is ridden, or leaves and comes back: Home Assistant only passes on an
advertisement that has changed, and a parked scooter's does not. **10 minutes**
is the suggested value if you want it, for example to follow a charge. It never
reads more often than the polling interval. Two things to know before turning it
on:

- **A sleeping scooter wakes up for each read, and some models chime when they
  do.** An F3 chimes once per read, and read every 5 minutes it never went back
  to sleep at all.
- **Whether a read keeps an older model from switching itself off is not yet
  known.** If it does, a G30D or another classic model left switched on would
  never power off and would drain its battery. Reports either way are welcome.

**Only poll when heard by** and **Minimum signal to poll**, also under
**Configure**, decide where a reading may start. With several Bluetooth proxies
on the way home, the first one you ride past starts a reading that breaks off a
few seconds later, and each failure delays the next attempt, the one at the
parking spot. Choose the adapters at the parking spot, and a reading starts only
once one of them hears the scooter, optionally only at a minimum signal. The
list shows the scooter's current signal at each adapter, so pick them while the
scooter stands there. Nothing chosen and no minimum is the default: any
sighting starts a reading.

Home Assistant still picks the adapter that connects, usually the one with the
strongest signal; an integration cannot pin it to one. It keeps each adapter's
last sighting for about three minutes, so right after riding close past a proxy
it may still try that one first and then fall back to the next. Listen-only
proxies such as Shelly can start a reading but cannot connect.

### Normal mode speed limit (disabled by default)

`number.<scooter>_normal_mode_speed_limit` writes the scooter's normal-mode speed
limit register.

> **This does not unlock a higher top speed.** On a G30D the scooter accepts the
> write and reports the new value, but the speed actually ridden does not change —
> the model's cap is enforced elsewhere. The register is exposed for
> experimentation, not as a working "unlock".

> ⚠️ **Read before enabling.** Raising the limit beyond the speed your model is
> homologated for (20 km/h for a German G30D) voids its type approval — and with
> it your insurance cover — on public roads. In Germany riding uninsured is a
> criminal offence, not a fine. The scooter's brakes, frame and lights were
> certified for the original speed. Whether you may use this on private land, on
> public roads, or at all, is your responsibility and depends on where you are.

Safeguards: the entity is disabled by default, values are clamped to
6–30 km/h, and the integration refuses to write at all if it cannot make sense of
the register the scooter reports (encoding differs between firmwares). Every write
is read back and an error is raised if the scooter did not accept it.

## Model support

| Model | Protocol | Status |
|---|---|---|
| MAX G30 / G30D | legacy | ✅ Confirmed working — sensors + controls |
| **Ninebot F40** | legacy | ✅ Confirmed working — sensors, paired first try |
| E / ES / other F series | legacy | Likely to work — untested |
| **Ninebot F65I** | legacy | ✅ Confirmed working — sensors + controls. Never acknowledges pairing and has no button confirmation; the integration reads it without one |
| **Segway E110SE** | Encryption2 | ⚠️ Handshake completes with a recovered pairing password, then authentication goes unanswered — [#7](https://github.com/BobMcGlobus/ha-ninebot/issues/7) |
| **Ninebot F3** | Encryption2 | ✅ Confirmed working — vehicle data plus a battery board: pack voltage, current, capacity, cell voltages, temperatures |
| **Max G3 / G3 Plus** | Encryption2 | ✅ Confirmed working on **two** scooters — vehicle data plus the battery board: pack voltage, current, cell voltages, capacities, charger state, ride mode, energy recovery. Controls on one of them ([see above](#controls-on-the-newer-protocol-max-g3-and-relatives)). Needs the app's pairing password if already paired ([see below](#newer-models-and-the-account-lock)) |
| **Max G2** | legacy | ✅ Confirmed working on one scooter bound to the Segway app — sensors, authenticating with the app's key as the **Pairing password** ([see below](#getting-in-anyway-reuse-the-apps-password)), alongside the app; confirmed on a second one ([#16](https://github.com/BobMcGlobus/ha-ninebot/issues/16)). The key is required: pairing by button is refused on this model. Ride mode and the lock are not mapped for this model yet |
| **Ninebot E2 Plus** | legacy | ⚠️ Sensors work with the Segway app's key as the **Pairing password**: classic protocol, authenticated from the phone's address. Its own settings ([below](#controls-on-an-e2)) are in a pre-release, v0.20.0b1. Pairing by button is refused, as on the G2 — [#17](https://github.com/BobMcGlobus/ha-ninebot/issues/17) |
| F2, F65, other E-series | Encryption2 | Untested — reports welcome |

**Works on every model, whatever the protocol:** presence (**In range**),
**Signal strength** and **Last seen**. These come from the Bluetooth
advertisement, so they need no connection, no pairing and no supported protocol —
useful on their own for knowing when the scooter arrives, leaves, or is moved.

> **Automate on Last seen, not on In range.** A scooter only advertises while it
> is awake, and some models beacon just a couple of times a day, when physically
> handled. `In range` is a presence flag and can lag the last real advertisement;
> it is not a heartbeat. If you need "has this thing been heard recently", use
> **Last seen** or **Last updated**, which carry an actual timestamp.

> **Another Bluetooth central can lock the integration out.** A phone with the
> Segway app connected holds the link, and the integration then sees nothing at
> all — no advertisement, no error, just silence. If polling stops working while
> the scooter is plainly awake, close the official app fully rather than leaving
> it in the background. (An earlier version of this file claimed charging does
> not wake the Bluetooth stack. That was wrong: a Max G3 has since been polled
> every minute across a full 84-minute charge without a single failure.)

Newer vehicles speak a different, AES-encrypted protocol. Which GATT service they
use varies: some expose Segway's own `6e400001-0000-0000-006e-696e65626f74`
("ninebot" in ASCII) *and* the classic Nordic UART service, answering on the
classic one (a Max G3 does this); others expose only Nordic UART and are
indistinguishable from a classic scooter until the handshake is tried. So the
service list alone does not identify the protocol — the integration tries the
classic handshake first and falls back to the newer one if the vehicle answers
GATT but not the handshake, then remembers the result. Writes (controls) are
implemented for the legacy protocol only.

### What some sensors really mean

Not every register holds a live measurement, and this varies by model:

- **Battery health** and **Battery factory capacity** are nominal values on at
  least the F40 — health reads a flat 100 % and factory capacity equals the pack's
  rated capacity. Do not read them as a measured state of health.
- **BMS-side registers read zero on some models** (BMS serial and firmware,
  balancing status, overflow/over-discharge counters). The F40 reports zeros
  throughout; the G30D reports real values.
- **Tail light** reads a bitfield rather than a plain 0/1 on some models (512 on
  the F40, 1 on the G30D), so the switch treats any non-zero value as "on".
- There are no per-cell voltages in this protocol — only the cell under/over
  voltage condition flags.
- **Power** is computed from battery voltage × current rather than read from a
  register, so it goes negative while charging.
- **On a Max G3, six registers are mapped so far**: battery, total mileage,
  remaining range, temperature, and two lifetime counters — **Awake time**
  (seconds the vehicle has spent powered on, not wall clock) and **Riding time**
  (advances only while the wheels turn). Each was confirmed by predicting the value
  from the scooter's own display *before* reading the register. Register indexes
  are per board and differ by vehicle class: the E-series keeps its data on the
  dashboard, kick scooters on the VCU. Until v0.11.0 the integration read
  dashboard indexes out of a G3's VCU, which is why it reported a range of
  1924.9 km and a speed of 1387.5 km/h — those were ASCII characters of the
  vehicle identifier. **There is no pack voltage yet**: registers `0x43`–`0x48`
  look like voltages but did not move at all across a 52.9 V → 47.6 V discharge,
  so they are a static block. The remaining registers are not guessed at; see
  [issue #5](https://github.com/BobMcGlobus/ha-ninebot/issues/5) to help map them.
- **Bluetooth pairing code** (register `0x17`) is no longer read, since v0.19.8.
  It read as zeros on a G30D and an F40 and is too short to hold the 16-byte
  pairing key, but a pairing secret does not belong in entity states or
  diagnostics.

### Finding registers on an unmapped model

Two services let you probe a scooter directly from **Developer tools → Actions**,
without writing code or capturing Bluetooth:

- **Ninebot Scooter: Read register** — read one address and see it interpreted
  every plausible way at once (hex, 16-bit both byte orders, 32-bit, and as text
  when every byte is printable).
- **Ninebot Scooter: Scan registers** — read a run of addresses in one
  connection, skipping the ones that answer with zeros.

The method that actually works: **scan, change something physical, scan again,
and compare.** A register that moves when the battery drains is a charge level; a
register that moves only while the wheels turn is a riding counter; one that
never moves through a full charge is not a measurement at all. Every value
currently mapped for the Max G3 was found this way, and one that *looked* right
on a single reading turned out to be a constant.

Which board to ask depends on the protocol. The classic one addresses `0x20`
control, `0x21` Bluetooth and `0x22` battery; the newer one uses `0x01` for the
E-series dashboard and `0x16` for a kick scooter's vehicle controller. If a board
answers nothing at all, that is itself worth reporting.

**If your model doesn't work, the most useful thing you can send** is the
integration's **Download diagnostics** file, attached to an issue. It records what
the scooter advertises, which GATT services it exposes, and why the last attempt
failed — enough to tell whether the protocol can apply. No coding needed. It
holds no pairing password or key, and the serial numbers it reads are left out.

## Newer models and the account lock

A Max G3 is confirmed working with this integration: it completes the encrypted
handshake, authenticates, and its registers read back correctly.

**Up to and including v0.10.0 this looked like an account lock, and that diagnosis
was wrong.** Every frame larger than 20 bytes was being split across two Bluetooth
writes, and the vehicle discards a frame it receives in fragments. `PRE_COMM`
(13 bytes) fitted and always worked; `AUTH` (27) and `SET_PWD` (29) did not and
were dropped without a reply. That looked identical to a vehicle refusing to
pair. Fixed in v0.11.0 — see
[issue #4](https://github.com/BobMcGlobus/ha-ninebot/issues/4).

What is still true: a vehicle that has been paired with the official app reports
`stored password: True`, and the following do **not** clear that flag (all tested
on a Max G3):

- Unlinking the vehicle in the app ("entkoppeln")
- Deleting the Bluetooth bond on the phone
- Clearing the Segway app's storage and cache
- A button-combo factory reset on the scooter itself
- Registering the scooter to a **different Segway account**

What is **no longer established**: whether such a vehicle actually refuses a new
pairing. That was never tested, because our pairing request never arrived intact.
If your G3 has never been paired with the app, try the normal button-press pairing
first — and please report the result either way. If it does refuse, the password
route below works and is confirmed on hardware.

### Getting in anyway: reuse the app's password

The integration has a **Pairing password** option (under *Configure*). Given the
password the app itself uses, it skips pairing entirely and authenticates
directly. Two ways to obtain it, both requiring access to your own devices:

> **Classic-protocol scooters bound to the app** (a Max G2, for one) take the same
> `<SERIAL>_decrypt` value. On those it is the app key the scooter was bound with,
> and given it the integration authenticates the way the app does: no button
> press, no re-binding, and the app keeps working (just not at the same moment).
> With the field empty, a classic scooter pairs by button exactly as before -
> **except a Max G2, which needs the key**: a button pairing there lasts a single
> connection and replaces the app's own pairing, so the integration refuses it
> ([#16](https://github.com/BobMcGlobus/ha-ninebot/issues/16)).
>
> Both ways below give you the key. On a G2 the capture route works too:
> `extract_pairing_password.py` on a capture of the app pairing anew reports it
> as a gen2 password, and that value is the key the classic handshake needs.

**From the app's local data** — the app keeps its own copy, keyed by serial:

```bash
python3 tools/recover_password_from_app.py APPDATA --capture btsnoop_hci.log --name <SERIAL>
```

> **The password shown under *Configure* may not be the one you entered.** If the
> vehicle is ever re-paired from Home Assistant, the integration generates a new
> one, stores it, and the field is overwritten. It keeps working here — the
> vehicle holds the new one — but the old value is what stops matching anywhere
> else, such as when decoding a capture. Always take the password from the field
> rather than from your notes.

> **Re-pairing the official app can invalidate the password you recovered.** The
> app asserts a password before it authenticates, so a fresh pairing — installing
> the app on another phone, for instance — can replace the one the vehicle holds.
> If the integration stops updating after you touched the app, recover the
> password again rather than assuming the old one still applies.

> A password that is wrong in any byte fails **silently**: the vehicle cannot
> authenticate the frame, so it drops it without answering, and the symptom is a
> timeout at authentication rather than a refusal. If setup gets as far as
> `PRE_COMM ok` and then times out on command `0x5D`, suspect the password before
> anything else.

`APPDATA` can be an iOS `com.ninebot.segway.plist` (key `<SERIAL>_decrypt`), an
Android shared-prefs XML or database, or an `adb backup` file. Every 16-byte value
found is **verified against the AUTH handshake** in a Bluetooth capture of the same
scooter, so the password it prints is proven correct before you use it. Paste the
result into the **Pairing password** option.

- **iOS is the easy route:** a normal *unencrypted* Finder/iTunes backup contains
  the plist. No jailbreak needed. If you would rather not touch the command line at
  all, you can read the value straight out of the backup with a plist viewer
  ([iBackup Viewer](https://www.imactools.com/iphonebackupviewer/) is one, thanks
  to @bassemolufda for the walkthrough):

  1. Make an **unencrypted** backup of the iPhone with Finder/iTunes.
  2. Open it in iBackup Viewer and pick **AppDomain → com.ninebot.segway**.
  3. Open **Library/Preferences/com.ninebot.segway.plist** (Preview → Automatic).
  4. Under **Root** find the key **`<SERIAL>_decrypt`**; its value is the password.
  5. Paste that into the **Pairing password** option.

  Read this way the value is not verified against a capture first, so if
  authentication then times out, double-check you copied the right key (it is the
  one named for *your* serial) and see the note above about wrong passwords failing
  silently.
- **On Android, `adb backup` does not work** — Segway ships the app with
  `allowBackup=false`, so the backup comes out empty (a 1 KB file of zeros). Root
  access is needed to read `/data/data/com.ninebot.segway/shared_prefs/`. A full
  **bug report** does work though and needs no root: *Developer options → Bug
  report → Full*, which contains `FS/data/log/bt/btsnoop_hci.log` — enough for
  the capture route below. (Thanks @edweiss412.)

**From a first-time pairing capture** — if the scooter has never been paired, or
you are pairing a fresh one, record it with Android's Bluetooth HCI snoop log and:

```bash
python3 tools/extract_pairing_password.py btsnoop_hci.log --name <SERIAL>
```

**Once you have the password, you can read the whole capture.** That is how the
F3's battery board was found — by watching which registers the app asks for,
rather than sweeping addresses:

```bash
python3 tools/decode_capture.py capture.log --name <SERIAL> --password <HEX> --all
```

It prints which registers the app read, which it wrote, and refuses to print
anything at all if too little of the capture decodes — a wrong password
otherwise yields a handful of chance matches that look exactly like findings.
**The password stays on your machine**; share the output, not the key. The write
commands in that output are the only way to learn how to *change* a setting on
the newer protocol, which the integration cannot do yet.

This reads the password straight out of the exchange, and verifies it against
the app's own authentication frame in the same capture before printing it. It
only works during a genuine first pairing: a reconnect never transmits the
password.

> **If the power button never confirms a pairing, go straight to this route.**
> Some models accept a button confirmation only rarely or not at all — an F3 took
> about fifteen attempts across three different radios to confirm once. Chasing
> the button on those is wasted effort. Add `--all` to
print every decrypted frame, which is also the easiest way to see which boards and
registers a model really uses.

## Requirements

- Home Assistant **2024.12** or newer with the Bluetooth integration set up
  (USB adapter passed through, or an ESPHome proxy with `active: true`).
- The scooter must be **awake** and within Bluetooth range when polled.
- Firmware new enough to speak the encrypted (miauth) protocol — very old
  firmwares may not work.

## Installation

### Home Assistant 2026.11 and newer

[![Open your Home Assistant instance and open this repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=BobMcGlobus&repository=ha-ninebot&category=integration)

Until this is in the default catalog, add it as a **custom repository**:

1. **Settings → Marketplace**, and connect your GitHub account. Adding a
   repository by link needs it, and without it **you get no updates** for this
   integration.
2. **Add from link**, enter `BobMcGlobus/ha-ninebot`, then **Add**.
3. Install **Ninebot Scooter**.

Home Assistant checks a custom repository for updates every 48 hours. After an
update, restart Home Assistant to apply it. To test pre-releases, turn on the
**Pre-release** switch on the repository's device page under *Marketplace*.

### Older versions, with HACS

1. HACS → three-dot menu → **Custom repositories**
2. Repository: `https://github.com/BobMcGlobus/ha-ninebot`, category **Integration**
3. Install **Ninebot Scooter**, then restart Home Assistant.

### Adding the scooter

The scooter is auto-discovered via its Bluetooth advertisement. Go to
**Settings → Devices & Services**, you should see a discovered *Ninebot* device —
or add it manually via **Add Integration → Ninebot Scooter**.

### First-time pairing

On first connect the scooter registers Home Assistant as an authorised client.
When Home Assistant asks — a notification appears in the UI — **press the power
button on the scooter once** to confirm. The key is generated locally and then
stored, so this is a one-time step; no cloud login is involved.

> Notes:
> - Ninebot scooters remember a single paired client. Pairing Home Assistant may
>   require you to re-pair the official Segway-Ninebot app afterwards, and vice
>   versa.
> - On **newer models already paired with the app**, the button press cannot work
>   at all — see [the account lock](#newer-models-and-the-account-lock).
> - A **classic scooter already bound to the app** needs no button press either:
>   enter the app's key as the pairing password
>   ([how](#getting-in-anyway-reuse-the-apps-password)), and both keep working.

## Credits

- [ownbee/ninebot-ble](https://github.com/ownbee/ninebot-ble) (MIT) — protocol
  library, vendored in `custom_components/ninebot_scooter/ninebot_ble/`.
- [dnandha/miauth](https://github.com/dnandha/miauth) (AGPL-3.0) — Ninebot crypto,
  vendored in `.../ninebot_ble/_miauth/`; itself a port of
  [scooterhacking/NinebotCrypto](https://github.com/scooterhacking/NinebotCrypto).

## License

Because this project bundles AGPL-3.0 code (`miauth`), the whole project is
distributed under the **GNU AGPL-3.0**. See [LICENSE](LICENSE) and
[NOTICE](NOTICE).

This project is not affiliated with, endorsed by, or supported by Segway or
Ninebot. Use at your own risk.
