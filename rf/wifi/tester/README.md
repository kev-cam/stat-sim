# A Wi-Fi tester inside the simulation

A station that answers: it finds a device over the air of the arena, joins it or lets it join, puts it through its
tests and prints a line for each.  802.11a/g (OFDM, 20 MHz), open networks.

Needs an nvc at 322dbb5e3 or later, with `arena_promise` (`lib/sv2vhdl/arena_pkg.vhd`), as everything here with a radio in it does.

    make                                             libwifi_station.so (g++, FFTW)
    python3 station_check.py                         its radio by itself, against ../wifi_phy.py
    NB=... python3 selftest.py --work DIR            a device that ought to pass, then with 11 faults, one at a time; on WPA2 again, with 10
    NB=... WIPHY_SRC=... WIPHY_HOST_PKG=... \
        python3 ../wiphy/wiphy_tester.py --work DIR ap|client|both      bladeRF-wiphy (about 7 minutes a part)

| part | file |
|---|---|
| antenna's side, called every 50 ns | `wifi_tester.vhd` |
| radio, and the MAC that cannot wait: ACK, CTS, carrier sense, backoff | `wifi_station.cpp`, on `../rt/wifi_baseband.h` |
| scripts: the tests, and an access point's and a station's software for a device without its own | `wifi_tester.py` |

The simulation stands still while a script thinks, so scripts are read from top to bottom ("send, wait for") and a run
is the same every time.  `tester.log` in the run's directory has every frame.

## The tests

| step | what is asked |
|---|---|
| beacon, beacon time, probe, authenticate, associate | the device as an access point: found and joined; as a station: that it asks, and acknowledges the answers |
| ack, ack time, ack rate | data at the 8 rates acknowledged; 16 us (SIFS and signal extension) within 0.9; at the highest basic rate not above the frame's |
| echo, tx quality, carrier | the data come back; EVM within the rate's limit, the tester's noise taken off; 25 ppm |
| not for it, bad FCS | no ACK to another's frame or a broken one |
| rts | CTS in 16 us |
| retry | without an ACK: sent again, Retry bit, same sequence number |
| difs, backoff, defer | gaps between its frames; their spread in slots; a channel that is busy |
| qos ack, no ack, block ack | QoS data: acknowledged if it asks for that; not with the policy No Ack, nor if it is left to a Block Ack |
| last symbol | every OFDM symbol the frame's length calls for |

The three on QoS are for any device that acknowledges QoS data; one that does not gets a note and no verdict.

With `--wpa PASSPHRASE` the network is one of WPA2 (CCMP, preshared key; [`../wifi_rsn.py`](../wifi_rsn.py)): all of the above under
encryption, and

| step | what is asked |
|---|---|
| wpa2 | the RSN element: CCMP, preshared key, the Privacy bit |
| passphrase | an answer made with a wrong one, or a message 3 with a wrong MIC, is not taken |
| handshake | the four messages; the third again when the fourth does not come |
| retry bit | a frame first heard as a retry opens: the Retry bit does not count in the MIC |
| replay, changed, clear | a recorded frame, one changed on the way, one without protection: acknowledged by the radio, but not taken |
| full size | a packet of 1500 octets, 1552 on the air, there and back |
| group key | a broadcast under it |
| message 3 | (stations) again, late: the packet numbers must go on (the KRACK attack) |
| its frames | every protected frame opens, packet numbers rise, a retry is the same frame |

bladeRF-wiphy and openwifi leave all of WPA2 to Linux, and here that is our stand-in (`AccessPoint`, `Client`).  Of a
device like that these steps show that its radio passes protected frames unharmed; that keys are handled as they should be
they show of our software only, not of Linux's.

Use it within some 60 m at 0 dBm: further off the link itself loses the fast rates, and the tests say so as failures.

## What it finds in bladeRF-wiphy

Commit `8623814`, 10 m away, 2026-12-29; the lines that fail.

As an access point (12 other steps pass):

    FAIL  ack time     6.38 to 12.28 us after the frame; 16 within 0.9
    FAIL  ack rate     6 for 12 (12), 6 for 18 (12), 6 for 24 (24), 6 for 36 (24), 6 for 48 (24), 6 for 54 (24) Mb/s: sent for frame (due)
    FAIL  rts          no CTS
    FAIL  difs         between its frames 25.00 to 601.40 us after the ACK; 34 at least
    FAIL  backoff      9 gaps, in slots after DIFS: [-1, 63]; 0 to 15 at random
    FAIL  defer        the channel busy with another's frame, its next starts 25.1, 601.2, 25.3, 601.2 us after that; 34 at least
    FAIL  last symbol  missing in frames of 34 octets at 6 Mb/s, 136 octets at 6 Mb/s, 139 octets at 6 Mb/s

As a station (9 other steps pass):

    FAIL  ack          data at 0 of 8 rates acknowledged; not at 6, 9, 12, 18, 24, 36, 48, 54 Mb/s
    FAIL  ack time     6.38 to 10.28 us after the frame; 16 within 0.9
    FAIL  rts          no CTS
    FAIL  difs         between its frames 25.00 to 601.30 us after the ACK; 34 at least
    FAIL  backoff      9 gaps, in slots after DIFS: [-1, 63]; 0 to 15 at random
    FAIL  defer        the channel busy with another's frame, its next starts 601.1, 25.1, 25.3, 25.2 us after that; 34 at least
    FAIL  last symbol  missing in frames of 34 octets at 6 Mb/s, 52 octets at 6 Mb/s, 136 octets at 6 Mb/s, 139 octets at 6 Mb/s

These are the faults that `../wiphy` found with frames made beforehand (../README.md), by one command.  On a WPA2 network (`--wpa`, 2026-12-31) both
parts join and pass the steps on the keys; nothing else fails than without.  New: a counter
in `wlan_modulator.vhd` that stops a simulator at the 631st OFDM symbol sent (harmless in hardware; `wiphy_build.py`
mends its copy).

## A new device

Write a bench like `../wiphy/wiphy_tester_tb.vhd`: `wifi_tester` and the device's radio, an antenna each.  A device whose
joining is done by software elsewhere gets it from `DeviceHost` with `AccessPoint` or `Client`, over whatever its host
interface is (`../wiphy/wiphy_live_host.vhd` is one, `../openwifi/openwifi_station.vhd` another); a device with its own needs none.  `run_tests` does the rest.

## Limits

- The station has the four access classes of QoS (`set classes 1`, tried in [`share`](../share/README.md)); the tests of a
  single device ask only for the ACKs.  Nobody announces QoS on joining (no WMM elements).
- WPA2 with a passphrase only: no 802.1X, WPA3, protected management frames or change of the group key.
- No aggregation, no 802.11b rates, no fragments, no power saving; one device at a time.
- The tester does not hear while it sends.
- The planted faults show that the tests catch those; tester and reference device share their code, so a
  misreading of the standard common to both would pass.  Intervals and limits are from recollection.  The WPA2 part is held against others: the vectors of the
  standard, and a network of hostapd and wpa_supplicant on Linux, recorded (`python3 ../wifi_rsn.py check`).
- The tests run in one simulation; federated runs are in `../share`.
- `set sharing 1` gives the station the rules for a channel with others on it (window, EIFS, reservations); the tests here
  leave it off.  Several stations at once: [`../share`](../share/README.md).
