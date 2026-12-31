# Testing a Wi-Fi design: a guide

The tester is a Wi-Fi station inside a simulation.  It finds your device over a simulated radio channel, joins it (or lets it
join), puts it through some twenty tests and prints a line for each.  Your device is its real HDL; no hardware is needed.

This guide goes from nothing to a report on an open design, then to a design of your own.  The other READMEs are the reference.

1. [Install](#1-install)
2. [Check the installation](#2-check-the-installation)
3. [Test an open design](#3-test-an-open-design)
4. [Read the report](#4-read-the-report)
5. [Other conditions: WPA2, distance, Linux](#5-other-conditions)
6. [Test your own design](#6-test-your-own-design)
7. [When something goes wrong](#7-when-something-goes-wrong)

**What it covers:** 802.11a/g (OFDM, 20 MHz), access point or station, open networks and WPA2 with a passphrase.
**What it does not:** 802.11b, n, ac or ax rates, aggregation, WPA3, power saving.  A pass here is not a certification.

## 1. Install

Linux on x86-64; WSL 2 will do.  These are the packages on Debian or Ubuntu (tried on Ubuntu 26.04):

    sudo apt-get install build-essential git automake autoconf flex check llvm-dev pkg-config zlib1g-dev \
        libdw-dev libffi-dev libzstd-dev libfftw3-dev python3-numpy verilator

Everything below goes into one directory, `~/plugfest`:

    mkdir -p ~/plugfest && cd ~/plugfest
    git clone --depth 1 https://github.com/kev-cam/stat-sim.git
    git clone https://github.com/kev-cam/nvc.git

The simulator is **this fork of nvc**.  The nvc of your distribution does not have the radio channel and will not work.

    cd ~/plugfest/nvc && ./autogen.sh && mkdir build && cd build && ../configure && make -j8

It need not be installed; the tests are told where it was built, by `NB`:

    export NB=~/plugfest/nvc/build

Last, the tester's own radio:

    make -C ~/plugfest/stat-sim/rf/wifi/tester

## 2. Check the installation

    cd ~/plugfest/stat-sim/rf/wifi/tester
    python3 selftest.py --work ~/plugfest/selftest

It takes about a minute with 32 processors.  The tester meets a device that ought to pass, in four ways, then the same device with one fault at a time,
which it has to find.  The last line should be

    all as it should be

If it is, the installation is good.

## 3. Test an open design

[openwifi](https://github.com/open-sdr/openwifi-hw) is the quicker of the two that are ready to run.  Fetch it, and the receiver it
uses, at the revisions tried here:

    cd ~/plugfest
    git clone --filter=blob:none https://github.com/open-sdr/openwifi-hw.git && git -C openwifi-hw checkout fa6c896
    git clone --filter=blob:none -b dot11zynq https://github.com/open-sdr/openofdm.git && git -C openofdm checkout 2bb3ad1

Neither is part of this repository, and they have licenses of their own.  Then

    cd ~/plugfest/stat-sim/rf/wifi/openwifi
    python3 openwifi_tester.py --hw ~/plugfest/openwifi-hw --rx ~/plugfest/openofdm --work ~/plugfest/openwifi both

`both` tests it as an access point (`ap`) and as a station (`client`).  It takes under a minute.  Repeating it with `--keep` saves building
openwifi again.

The other is bladeRF-wiphy; it takes about 10 minutes:

    cd ~/plugfest
    git clone https://github.com/Nuand/bladeRF-wiphy.git && git -C bladeRF-wiphy checkout 8623814
    curl -LO https://raw.githubusercontent.com/Nuand/bladeRF/master/hdl/fpga/ip/nuand/synthesis/fifo_readwrite_p.vhd
    export WIPHY_SRC=~/plugfest/bladeRF-wiphy WIPHY_HOST_PKG=~/plugfest/fifo_readwrite_p.vhd
    cd stat-sim/rf/wifi/wiphy
    python3 wiphy_tester.py --work ~/plugfest/wiphy both

## 4. Read the report

This is openwifi as an access point, some lines left out:

      openwifi as an access point
        PASS  beacon       3 of 3 heard, -65.2 dBm, EVM -29 dB
        PASS  associate    ACK (try 1); status 0, id 1
        PASS  ack          data at 8 of 8 rates acknowledged
        PASS  ack time     15.78 to 15.88 us after the frame; 16 within 0.9
        FAIL  ack rate     6 for 12 (12), 6 for 18 (12), 6 for 24 (24), ... Mb/s: sent for frame (due)
        PASS  echo         8 of 8 frames came back
        FAIL  backoff      9 gaps, in slots after DIFS: [0]; 0 to 15 at random
        FAIL  block ack    QoS data left to a Block Ack: 3 of 3 acknowledged all the same
        PASS  carrier      -0.3 to +0.3 ppm; 25 at most at 2.4 GHz
        (ap: 54.6 ms simulated in 29 s; .../openwifi/ap/tester.log, device.log)
        3 test(s) failed

| | |
|---|---|
| `PASS` | the device did what the standard asks |
| `FAIL` | it did not; the line has what was measured, then what is due |
| `NOTE` | measured or left out, no verdict |

The three failures are openwifi's own, and expected: if you see these three and no others, your run went as ours did.  The exit
status is 0 whenever the tests ran to their end.  In a script, `--strict` makes it 1 if any failed.

What a failure means, and where to look first:

| step | if it fails | look at |
|---|---|---|
| beacon, beacon time, probe, authenticate, associate | nobody can join, or a sleeping station wakes at the wrong time | the device's software; whether anything gets out of the transmitter at all |
| ack | frames are lost, everything is sent again and again | the receiver at the rates named; the address filter |
| ack time | others take the ACK for lost, or speak over it | the wait of 16 us after a frame, with the delays of receiver, transmitter and converters |
| ack rate | time wasted on the air; nothing breaks | the choice of the rate for ACK and CTS |
| echo | it receives and does not deliver, or cannot send | the way to and from the host |
| tx quality, carrier, last symbol | receivers lose frames at the fast rates | the transmitter: scaling, clipping, the end of a frame |
| not for it, bad FCS | it acknowledges what it should not: frames are lost for good, unnoticed | address and checksum before the ACK |
| rts | no protection from stations it cannot hear | the CTS |
| retry | one lost ACK loses a frame, or delivers it twice | the retry counter, the Retry bit, the sequence number |
| difs, backoff, defer | unfair, or colliding, on a channel with others | carrier sense and the random wait |
| qos ack, no ack, block ack | trouble with devices that use QoS | the ACK policy in the QoS field |
| wpa2, handshake, replay, message 3 and the other steps on keys | can be insecure | hostapd or wpa_supplicant, or what stands for them |

Every frame is in `tester.log`, in the directory that the last lines of the report name: time in microseconds, who sent what, at what
rate and level, and what answered it.  `device.log` beside it has the same from the side of the device's software.  Find
the frame there before you look for the fault in waveforms.  A run repeats exactly (not with `--linux`, whose
nonces differ), so a time found once can be used again.

## 5. Other conditions

These go with both testers, and can be combined:

| option | |
|---|---|
| `--wpa "some passphrase"` | a WPA2 network, and the tests of the keys |
| `--metres 40` | the distance; 10 if not given |
| `--power -10` | the tester's transmit power in dBm; 0 if not given |
| `--ppm 10` | the error of the device's carrier, but not of its sampling clock: see [below](#7-when-something-goes-wrong) |
| `--channel 11` | 6 if not given |
| `--beacon 100` | beacon interval in units of 1.024 ms; short if not given, because time is slow here |
| `--linux`, `--tools`, `--root`, `--driver` | real Linux software in place of our scripts |

**Linux.**  Without `--linux`, small scripts of ours stand for the software that a real device has.  With it, that is a Linux kernel with
hostapd or wpa_supplicant: [`tester/README.md`](tester/README.md#linux-as-the-devices-software) has how to build it.  openwifi can also run
its own Linux driver: [`openwifi/README.md`](openwifi/README.md#with-its-own-driver-2026-12-31).

**More than one device.**  [`pair`](pair/README.md) puts two designs on the air together, openwifi with its own Linux driver if you like, [`share`](share/README.md) several stations on a
full channel.

## 6. Test your own design

You write three things.  Copy the ones for openwifi, in `openwifi/`, and change them; together they are some 250 lines.

**A station** (`openwifi_station.vhd`): your design with an antenna.  Its parts:

- *Your design.*  VHDL goes in as it is.  openwifi is Verilog, compiled with Verilator into a library that the VHDL calls for each
  sample; `openwifi_build.py` and `openwifi_device.cpp` are how.
- *The radio*, `wiphy/wiphy_radio.vhd`, a model of the AD9361.  Your converters connect here: signed, 12 bits in the low end of a
  16-bit word, 20 million samples a second, on a clock of 40 MHz.  If your design has gain control of its own, start with
  `gain_mode => 2`, the chip's.
- *The host's side*: the frames that your design's software would give it, and those it would hand up.  Four calls do it:

  | call | |
  |---|---|
  | `wh_open(NAME)` | once; `NAME` is `device` |
  | `wh_clock(h, clk)` | each clock or sample; says how many frames wait to be sent |
  | `wh_packet(h, buf)` | takes the next one: rate code 0 to 7 (6 to 54 Mb/s), a number, how many octets, then the octets without FCS |
  | `wh_receive(h, clk, kind, arg, n, buf)` | kind 1: a frame received, `arg` its rate code, with FCS; kind 2: the frame with number `arg` was acknowledged; 3: it was not |

  A design that joins networks by itself needs none of it.

**A bench** (`openwifi_tester_tb.vhd`): the tester and your station, an antenna each.  Only the name of your station changes.

**A script** (`openwifi_tester.py`): the list of VHDL sources, the libraries to load, and your device's MAC address; `run_tests` does the
rest.

Go in this order, each step on the last:

1. Your design as an access point.  Until `beacon` passes, nothing else can: `device.air.log` tells whether anything is sent.
2. `ack` and `echo`.  Now it receives, and the host's side is right.
3. The remaining steps, then `client`, then `--wpa`.

## 7. When something goes wrong

| | |
|---|---|
| `no .../libwifi_station.so: run make in ...` | the last step of [Install](#1-install) |
| `needs --nvc-build (or NB)` | `export NB=~/plugfest/nvc/build`, in each new shell |
| nvc ends with an error | the message has the end of `nvc.log`; the whole is in the run's directory |
| `time is up` | the tests did not get to their end in the simulated time: `--limit 800` allows more (ms).  If the device never answers, `tester.log` shows where it stopped |
| many failures at once, at the fast rates | too far, or too little power: try `--metres 10 --power 0` |
| long frames are lost with `--ppm`, `full size` fails | maybe not your design's fault.  A real crystal moves carrier and sampling clock together; our radio moves only the carrier.  A receiver that infers one from the other, as openwifi's does, is misled: with 1552 octets it fails from 15 to 20 ppm on, here only |
| `ack time` differs from a board's | delays of board and converters are the model's, not yours; see [`openwifi/README.md`](openwifi/README.md) |

What the tests themselves leave out is in [`tester/README.md`](tester/README.md#limits).  They were written from knowledge of the standard, not
beside its text, so doubt a surprising verdict and check it against the clause.
