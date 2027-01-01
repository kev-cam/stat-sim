# Wi-Fi (802.11 OFDM): a reference, and an outside modem under test

New here, or with a design to test?  Start with the [guide](GUIDE.md).

A start on doing for Wi-Fi what [`../cc2652r`](../cc2652r/README.md) does for Bluetooth LE: a
reference for the physical layer and the MAC frames, written from the standard, and somebody else's
modem run in nvc and judged against it.  The modem is Nuand's bladeRF-wiphy, an 802.11a/g modem in
VHDL for the bladeRF 2.0 micro.  It runs here whole (transmitter, receiver, acknowledgements,
channel access, host interface), and this page says how, what the bench checks and what it found.

The modem runs twice over.  On a wire, at its converters' samples, with frames from the reference put
on the wire beside it; and in the air: behind a model of its board's radio chip, with an antenna, some
metres of free space from the reference's station, in the arena that this directory's neighbours
share (see [In the arena](#in-the-arena)).  A tester that joins a
device and answers it while the simulation runs is in [`tester`](tester/README.md).  What is not here
yet is anything between the antennas but free space (see [Limits](#limits)).

## The parts

| part | file | what it is |
|---|---|---|
| physical layer | `wifi_phy.py` | the 20 MHz OFDM PPDU, 6 to 54 Mb/s: `encode` a PSDU to samples, `decode` samples to a PSDU with rate, length, EVM, carrier offset |
| MAC frames | `wifi_mac.py` | the frames a test needs (data, ACK, RTS, beacon, probe, authentication, association), the FCS, the intervals of the OFDM PHY, a parser |
| WPA2 | `wifi_rsn.py`, `rsn_linux.txt` | CCMP, the keys, both ends of the 4-way handshake; a WPA2 exchange recorded from Linux to check it against |
| build | `wiphy/wiphy_build.py` | compiles a bladeRF-wiphy checkout into nvc libraries, with the stand-ins below and a few changes made to copies of its files |
| vendor stand-ins | `wiphy/altera_mf_sim.vhd`, `lpm_sim.vhd`, `wlan_pll_sim.vhd` | what the design takes from the FPGA vendor: `scfifo`, `dcfifo`, `lpm_divide`, and the receiver's PLL |
| bench | `wiphy/wiphy_pair_tb.vhd` | one or two `wlan_top` on a wire, each with a host; injected frames; logs of the wire and of what the hosts are told |
| runner | `wiphy/wiphy_pair.py` | writes the scenarios, runs them, decodes the wire with `wifi_phy` and `wifi_mac`, prints a line per check |
| the air | `wifi_air_pkg.vhd`, `rf_spec_antenna_wifi.vhd` | a stream of samples through the Wi-Fi stations' arena (`rf_air_wifi` in `../ad9361/rf_spectrum_pkg.vhd`), and the antenna for it |
| reference's station | `wifi_air_tester.vhd` | an ideal radio in the arena: sends the samples it is given, writes down what its antenna hears |
| air check | `tb_wifi_air.vhd`, `wifi_air_check.py` | three such stations and streams that overlap: every sample heard against free space |
| radio | `wiphy/wiphy_radio.vhd` | the AD9361 of a bladeRF 2.0 micro between the modem and its antenna, from the chip model of `../ad9361` |
| arena bench | `wiphy/wiphy_arena_tb.vhd` | up to three stations (modem, host, radio, antenna) and the reference's station, in the arena |
| arena runner | `wiphy/wiphy_arena.py` | the scenarios in the arena: distances, levels, carrier offsets; one simulation, or one per station |

`python3 wifi_phy.py check`, `python3 wifi_mac.py check` and `python3 wifi_rsn.py check` run the references' own checks
(every rate through a channel with noise, carrier offset and echoes; the frame formats).

The modem is not part of this repository: <https://github.com/Nuand/bladeRF-wiphy> (GPL-2.0; the
runs below are of commit `8623814`, 2024-04-14).  Its host interface's types are in one file of
<https://github.com/Nuand/bladeRF>, `hdl/fpga/ip/nuand/synthesis/fifo_readwrite_p.vhd`.

## The set-up, on a wire

      host 0 (sta0.script)                         host 1          reference frames
          |  packets, status                          |             wifi_phy.encode
      wlan_top                                    wlan_top              |
          |  DAC, ADC: 20 MS/s on 40 MHz              |                 |
          +---------------------- the wire -----------+-----------------+
                                     |
                                  air.log  ->  wifi_phy.decode, wifi_mac.Frame  ->  checks

- A **host** hands its modem frames at given times and logs what the modem hands back: received
  frames and transmit status.  It follows the packet mode of the bladeRF's `fifo_reader`, which is
  what feeds `wlan_top` on the board.
- The **wire** carries each station's DAC samples to the other's ADC with a gain, adds the injected
  samples and a little noise, and clips at 12 bits.  A path of it can be cut for a time.
- **Reference frames** are made beforehand, so the reference cannot react.  Where a test needs an
  answer at a time the modem decides (an acknowledgement of its own frame), the scenario is run
  twice: once to see when, once with the answer in place.  The simulation repeats exactly.
- With two stations the second is another copy of the modem.  Both then have the same address:
  the modem's is a constant in `wlan_rx.vhd` (`70:B3:D5:7D:80:01`).

## What it needs

- An nvc build (`--nvc-build` or `NB`) at 6843f9926 or later, where its regression tests
  `selfinst1` to `selfinst4` pass.  The design's FFT is an architecture that instantiates another
  architecture of its own entity, with expressions for actuals; nvc before that evaluated them
  against the wrong port and the transmitter's data symbols came out as zeros.  The device's
  radio (`wiphy/wiphy_radio.vhd`) and the tester need 322dbb5e3 or later (`arena_promise`).
- A bladeRF-wiphy checkout (`--src` or `WIPHY_SRC`) and `fifo_readwrite_p.vhd` (`--host-pkg` or
  `WIPHY_HOST_PKG`).
- Python 3 with numpy.

## Running it

    wiphy_pair.py --work <dir> ack       reference frames to the modem: acknowledgements, timing, what its host gets
    wiphy_pair.py --work <dir> send      its host sends: broadcast, a frame nobody answers, one that is answered
    wiphy_pair.py --work <dir> defer     its host has frames while the wire is busy
    wiphy_pair.py --work <dir> pair      two modems, one sends to the other
    wiphy_pair.py --work <dir> levels    one frame at a row of input levels
    wiphy_pair.py --work <dir> all

    --keep       use the libraries already in <dir>
    -v           the timeline of each run: every frame on the wire and every packet to a host

The build takes a few seconds and a scenario half a minute to two (one nvc thread; `ack` is 4 ms of
simulated time in 50 s).  The exit status is 0 when no check fails.

## What the bench checks

A line per check: `PASS`, `FAIL`, or `NOTE` for something measured that is not a requirement.
Times are at the modem's samples; a frame ends where its last OFDM symbol does.

| scenario | check | what is done and looked for |
|---|---|---|
| `ack` | `ack 6` .. `ack 54` | a 100-octet data frame to the modem at each rate: its host gets it, and an ACK to the sender follows |
| | `other address`, `broadcast`, `bad FCS` | frames it must not acknowledge |
| | `from an AP` | a frame as an access point sends it (From DS: receiver, BSSID, source) to the modem's address: it is to be acknowledged, to the access point |
| | `its BSS, another`, `its BSS, to all` | such frames of a BSS that bears the modem's own address, to another station and to all: not its to acknowledge |
| | `probe request`, `long frame`, `shortest data` | a management frame, 1536 octets at 54 Mb/s, 28 octets |
| | `sifs` | the acknowledgements start 16 us after the frame, within 0.9 us |
| | `ack rate` | the rate of the acknowledgements |
| | `rts` | an RTS to it is answered by a CTS |
| `send` | `broadcast` | a broadcast from its host is sent once, FCS right |
| | `no answer` | an unanswered frame is sent again with the retry bit, and the host is told there was no acknowledgement |
| | `answered` | with an ACK 16 us after the frame it is sent once and the host is told it was acknowledged |
| | `retry limit` | how often it sends an unanswered frame |
| `defer` | `defer`, `own next` | a frame handed over while the wire is busy, and the one behind it, wait DIFS (34 us) at least |
| | `idle access` | how soon a frame goes out on an idle wire |
| | `backoff` | two frames handed over together, the first acknowledged: the wire turns busy again while the second waits, and it starts DIFS and 0 to 15 slots after (34 to 169 us) |
| `pair` | `pair` | one modem's frame reaches the other's host, is acknowledged, and its own host is told so |
| `levels` | `input level` | the ADC levels at which a 54 Mb/s frame is received |
| all | `whole frames` | every frame the modem sent has the OFDM symbols its SIGNAL field calls for |

## Results so far

bladeRF-wiphy `8623814`, built as described under [Changes](#changes-made-to-simulate-it).

    ack
    PASS  ack 6            ACK at 6 Mb/s, 3.18 us after the frame; host got the frame: yes
    PASS  ack 9            ACK at 6 Mb/s, 7.17 us after the frame; host got the frame: yes
    PASS  ack 12           ACK at 6 Mb/s, 3.48 us after the frame; host got the frame: yes
    PASS  ack 18           ACK at 6 Mb/s, 7.17 us after the frame; host got the frame: yes
    PASS  ack 24           ACK at 6 Mb/s, 7.47 us after the frame; host got the frame: yes
    PASS  ack 36           ACK at 6 Mb/s, 8.08 us after the frame; host got the frame: yes
    PASS  ack 48           ACK at 6 Mb/s, 7.47 us after the frame; host got the frame: yes
    PASS  ack 54           ACK at 6 Mb/s, 8.97 us after the frame; host got the frame: yes
    PASS  other address    nothing sent; host got the frame: yes
    PASS  broadcast        nothing sent; host got the frame: yes
    PASS  bad FCS          nothing sent; host got the frame: no
    PASS  probe request    ACK at 6 Mb/s, 3.18 us after the frame; host got the frame: yes
    PASS  long frame       ACK at 6 Mb/s, 9.47 us after the frame; host got the frame: yes
    PASS  shortest data    ACK at 6 Mb/s, 8.78 us after the frame; host got the frame: yes
    FAIL  from an AP       no acknowledgement; host got the frame: yes
    FAIL  its BSS, another SENT an ACK to 02:00:00:00:00:02; host got the frame: yes
    FAIL  its BSS, to all  SENT an ACK to 02:00:00:00:00:02; host got the frame: yes
    FAIL  sifs             acknowledgements start 3.18 to 9.47 us after the frame (16 us, +-0.9)
    NOTE  ack rate         always 6 Mb/s (with 6, 12 and 24 basic the standard asks for 6/12/24 by the frame's rate)
    FAIL  rts              an RTS to it gets no answer (a CTS is due)
    PASS  whole frames     13 frame(s) sent, all with the symbols their length calls for
    send
    PASS  broadcast        sent 1 time(s), at 12 Mb/s, FCS right, 10.57 us after its host gave it
    PASS  no answer        2 transmission(s): 24 Mb/s, then 18 Mb/s (retry bit); 125.3 us from the end of one to the start of the next; host told: no acknowledgement
    NOTE  retry limit      2 transmissions of an unanswered frame (the standard's default is 7 for a short frame)
    FAIL  whole frames     2 of 5 frame(s) a symbol short: 76 octets at 12 Mb/s, 88 octets at 18 Mb/s (16 + 8 x octets + 6 tail bits need one symbol more than 16 + 8 x octets)
    PASS  answered         acknowledged 16 us after its end: sent 1 time(s); host told: acknowledged
    defer
    FAIL  defer            frame handed over while the wire was busy starts 26.20 us after the busy frame ends (DIFS is 34 us, and a backoff of 0 to 15 slots of 9 us follows it)
    FAIL  own next         its next frame starts 19.62 us after its own (DIFS and a backoff: 34 us at least)
    NOTE  idle access      a frame handed over on an idle wire starts 10.58 us later
    FAIL  backoff          with a frame waiting, the wire turns busy again (the ACK of the frame before it): it starts 602.20, 602.20, 26.20, 26.20 us after that ACK (DIFS and 0 to 15 slots: 34 to 169 us)
    pair
    PASS  pair             sent 1 time(s); the other acknowledged 1 time(s), 7.10 us after the frame; the other's host got the frame: yes; sender's host told: acknowledged
    levels
    NOTE  input level      a 54 Mb/s frame is received at 450, 600, 800, 1000, 1200 rms and not at 150, 300, 1400, 1700, 2000 (a 12-bit converter's full scale is 2047)

What the bench found in the design:

- **The transmitter leaves out the last OFDM symbol of some frames.**  It sends as many data
  symbols as 16 + 8 x octets bits need, not counting the six tail bits; when those need a symbol of
  their own the frame is one symbol short of what its SIGNAL field says: every third length at
  6 Mb/s, every sixth at 12 Mb/s, two of every nine at 9 Mb/s, one in 27 at 54 Mb/s (the 100-octet
  frame of the design's own transmit bench is one of them at 6 and at 12 Mb/s).  The missing symbol
  holds only tail and padding, so a receiver that gets zeros there still has the frame; one that
  gets noise or the next transmission there decodes the frame's last bits, its FCS, without the
  code's termination.
- **Acknowledgements come early, and when the decoder is done.**  They start 7.2 to 9.5 us after
  the frame, and 3.2 to 3.5 us after it when its last symbol holds only tail and padding (the three
  such frames of the run); the standard has 16 us within 0.9 us.  The converters' and filters'
  delays on the board come on top of this and are not modelled here.
- **Channel access is not the standard's.**  It does defer to energy on the wire.  A frame waiting
  while the wire is busy goes out 19 to 28 us after the busy frame ends, by that frame's level (its
  detector smooths the power and takes longer to fall under its threshold from higher up: 18.8 us
  after a frame of 330 rms, 22.0 us after one of 514, 26.2 us after one of 1000, the level of these
  runs, 28.3 us after one of 1400; for a frame of 300 rms it does not wait at all), and the next
  one 20 us after the modem's own frame, where DIFS is 34 us and a backoff of 0 to 15 slots of 9 us
  follows it.  The modem has no backoff until the wire turns busy again while a frame waits; its
  contention mask then widens from the top bit, and the wait is the 26 us of these runs, or 576 us
  longer (128 units of 4.5 us), by a bit taken from the ADC's samples: 602, 602, 26 and 26 us in
  four tries.
- **The address of the acknowledgement is in a register that the receive framer's reset function
  does not mention**, and the framer resets between the frame and the acknowledgement.  A simulator
  makes the address undefined and the ACK goes out with dead address and FCS.  Hardware presumably
  keeps a register that its reset does not name (the board's acknowledgements would not arrive
  otherwise); the copy used here is changed to hold it, and everything above about acknowledgements
  rests on that.
- **A frame over about 1470 octets stops a simulator**: five bit counts in three files are
  declared to 12000.  Ranges like that are synthesised as 14 bits; the copies used here say so.
- **From an access point, it acknowledges by a rule of its own.**  A frame with From DS set and the
  modem's address as its receiver is not acknowledged.  One with the modem's address in the second
  field, the BSSID of such a frame, is acknowledged whoever it is for, a broadcast too, and the
  acknowledgement goes to the frame's third address, its source, not to its sender
  (`wlan_rx_framer.vhd`, lines 389 to 400: without From DS the first address is compared with the
  modem's, with it the second).  Frames from a station to it (To DS) and management frames it
  acknowledges as it should: it answers as an access point does, not as a station of one.
- **No CTS** to an RTS; **acknowledgements always at 6 Mb/s**; an unanswered frame is sent **twice**,
  the second time one rate lower; every frame with a right FCS is handed to the host, acknowledgements
  and other stations' frames included.
- **The receiver's input level has a floor and a ceiling.**  Its burst detector needs about 390 rms
  (in ADC counts; `wlan_agc.vhd` compares the smoothed power with 150000): a 54 Mb/s frame is
  received at 450 and not at 300.  At the top, with a converter that does not clip, frames are
  received at 1500 and not at 1600: the acquisition's correlator has overflowed its 32 bits by
  then and the FFT window lands 16 samples early, into the symbol before, which the low rates
  survive and the high ones do not.  The bench's 12-bit converter clips first: there the frame is
  received at 1200 and lost at 1400.  On the board the RFIC's gain control is to put the signal in
  between.  The design's own receive bench reads the files its transmit bench writes, which are at
  1845 rms.

And in the tools:

- **nvc** looked up the names in an actual of an instance in the instance's own scope first.
  When an architecture instantiates another architecture of its entity, or itself, the two scopes
  hold the same declarations, and the instance's port was connected to itself: for an expression
  actual, for a conversion on either side (one of them crashed).  Repaired in `src/lower.c`
  (6843f9926), with the tests `selfinst1` to `selfinst4`.  One corner is left, and not tested:
  where such an actual names a generic that the instance gives another value and the formal's type
  depends on that generic too, the type is evaluated with the outer value.
- **A vendor stand-in has to keep the vendor's latencies.**  The receiver finds its FFT window by
  counting samples out of a dual-clock FIFO from a mark that does not go through the FIFO.  The first
  stand-in passed words straight through; the vendor's takes two write clocks and a read clock
  (the FIFO user guide's table).  The stand-ins here keep those numbers, and the PLL stand-in puts
  its edges in the same delta cycle as the reference's, because the design also passes signals
  between the two clocks directly.

## In the arena

The same modem with what stands between it and the air on its board, the AD9361, and an antenna,
some metres from the reference's station: in the arena that the AD9361 link and the Bluetooth radios
of [`../ad9361`](../README.md) and [`../cc2652r`](../cc2652r/README.md) use (nvc's `--std=2040` mode,
its resolver plugin and `libarena`).  The arena gives every path between two antennas its free-space
loss, the carrier's phase over it and its delay, and several simulations can share it.

      host (staS.script, staS.log)                        tester.tx          tester.rx
          |  packets, status                                  |                  ^
      wlan_top                                          wifi_air_tester ---------+
          |  DAC and ADC words, gain lock                     |
      wiphy_radio  (AD9361 model; staS.air.log)               |
          |                                                   |
      antenna at (x, y)  . . . . . .  the arena  . . . . . .  antenna at the origin

- **The band.**  `rf_air_wifi` (`../ad9361/rf_spectrum_pkg.vhd`, band `wifi20_td`) is an arena whose
  path delays are in time, on the grid of a 20 MHz channel sampled at 20 MS/s: 64 lines 312.5 kHz
  apart, an event 3.2 us long.  Its antennas tell it the carrier their station listens on, and what
  an antenna hears is put together on that carrier's grid: a sender within 10 MHz of it is moved
  there by whole lines, one further off is not heard, and neither depends on who else is on the air.
  It is a band of its own.  The Bluetooth radios' arena has another grid (500 kHz, 2 us), and signals
  of two grids cannot be added line by line, so the two do not meet yet though at 2.4 GHz they
  share the air.
- **A stream through it** (`wifi_air_pkg.vhd`).  A sender puts 64 consecutive samples on the air as
  one event, and ends a transmission with a silent one.  The arena adds what several senders have on
  the air line by line, though their blocks do not start together.  A receiver takes that sum apart
  again from its changes: every event at its pin is one sender's next block, so the change in the
  sum is the change in that sender's block, and a sender's events are 3.2 us apart to the
  femtosecond, which tells one sender's from another's.  It then reads each sender's samples in
  their own time, from its own next sampling instant after they arrive: a path costs its delay
  rounded up to that (and half a sample more from a modem, whose DAC words fall between
  everybody's sampling instants).
- **The radio** (`wiphy/wiphy_radio.vhd`) is the chip model of `../ad9361` one sample at a time:
  attenuator, compression, carrier leakage, noise and LO phase noise on the way out; noise figure,
  compression, quadrature errors, gain steps and the 12-bit ADC on the way in; the gain fixed, or the
  model's slow or fast attack (whose levels and steps are that model's own assumptions: the data
  sheet has them as plots).  With the fast attack the modem also gets the gain-lock pulse that the
  bladeRF's top level makes for it from a pin of the chip (`bladerf-wlan.vhd`), on which it starts
  its acquisition afresh; its own requests for gain are left open, as that top level leaves them.
  A block goes out when its last sample is in, so what the modem sends is on the air 3.15 us after
  its DAC: that is the model's latency, standing where the chip's own would be, which is not
  modelled.  The chip's analog filters are left out.
- **The reference's station** (`wifi_air_tester.vhd`) is ideal.  It sends the frames `wifi_phy.py`
  made, with no latency of its own, at the power the scenario names, and writes down what its
  antenna hears, without noise, for `wifi_phy.py` to decode.  Where a test needs an answer placed by
  what the modem did, the scenario is run twice, as on the wire.
- **Federated** (`--fed`): the reference's station and every modem each in a simulation of its own,
  launched together by nvc's `arena_ctl.py` and meeting in the arena.  The files they write have to
  be those of the one simulation, byte for byte.

It needs an nvc build with the arena support (`lib/sv2vhdl/libresolver.so`, `libarena.so`), as
`../cc2652r` does.  The modem's libraries are built once more, for `--std=2040`; the modem behaves
the same in it.

    wifi_air_check.py --work <dir> [--fed] [-v]      the arena itself, against free space
    wiphy/wiphy_arena.py --work <dir> ack            reference frames to a modem --dist metres away
    wiphy/wiphy_arena.py --work <dir> send           its host sends; what the reference's antenna makes of it
    wiphy/wiphy_arena.py --work <dir> defer          its host has frames while a frame is on the air, strong and weak
    wiphy/wiphy_arena.py --work <dir> pair           two modems --dist apart
    wiphy/wiphy_arena.py --work <dir> hidden         two modems in each other's reach, and out of it
    wiphy/wiphy_arena.py --work <dir> range          where the link ends, and what ends it
    wiphy/wiphy_arena.py --work <dir> cfo            the two references apart
    wiphy/wiphy_arena.py --work <dir> all

    --fed            also with a simulation per station
    --dist M         metres between the two ends (10)
    --power DBM      the reference station's transmit power (0)
    --gain-mode N    the modems' receive gain: 0 fixed (--gain), 1 slow attack, 2 fast attack (2)
    --channel N      6 (2437 MHz); a 5 GHz channel such as 36 does too
    --keep, -v       as on the wire

`all` with `--fed` took 24 minutes on the machine these results are from (one nvc thread for
each simulation), 10 of them in `range`.

### What is checked

`wifi_air_check.py`: three to five ideal stations send streams of random samples that overlap, from
places whose paths differ.  Every sample each of them hears is compared with the others' samples
scaled by lambda / (4 pi d), turned by the carrier's phase over the path, moved to the listener's
channel and delayed by the path: one sender, two and three at once, two that arrive together,
transmissions that follow each other closely, a weak signal under a strong one, a path of exactly one
sample, two paths a hair apart either side of a sampling instant, four senders whose events arrive in
the same instant, a sender on the next channel, a listener between two channels, a sender 25 MHz
off.

| scenario | check | what is done and looked for |
|---|---|---|
| `ack` | `ack 6` .. `ack 54`, `long frame` | as on the wire, from 10 m: the host gets the frame, the ACK is in the modem's DAC words, and the reference's antenna hears and decodes it |
| | `other address`, `broadcast`, `bad FCS`, `from an AP`, `its BSS, another`, `its BSS, to all` | as on the wire |
| | `ack timing` | when the acknowledgements are on the air, at the modem's antenna |
| | `ack level` | they are heard at what the chip model puts out, less the path |
| `send` | `broadcast`, `no answer`, `answered` | as on the wire; the answer is sent 16 us after the reference's antenna has heard the frame end |
| | `on the air` | the reference's antenna decodes every transmission of the modem as its DAC had it |
| `defer` | `defer`, `own next`, `idle access` | as on the wire, the busy frame from the reference |
| | `carrier sense` | the same with the busy frame at -79, -83 and -85 dBm at the modem: it has to wait from -82 dBm up |
| `pair` | `pair`, `overheard` | two modems 10 m apart; what the reference's antenna, 1 m from the sender, makes of the exchange |
| `hidden` | `in reach`, `hidden` | two modems 20 m and 60 m each side of the reference's station; the second has a frame while the first's is on the air |
| `range` | `range 6`, `range 54` | five frames at each of the two rates at each distance: the lowest level down to which all of them reach the host |
| | `floor`, `floor cause` | what sets that level at 6 Mb/s: further out again with the chip's gain fixed at full and 14 dB of gain after the ADC, which moves the level the modem sees and leaves the signal against the noise where it was |
| `cfo` | `carrier offset` | the modem's reference 0, 25, 50, -50 and 80 ppm off the reference station's: frames to it, and its acknowledgements back |
| all | `whole frames`, `federated` | as on the wire; with `--fed`, that the simulations per station wrote the same files |

### Results in the arena

bladeRF-wiphy `8623814`, built as described under [Changes](#changes-made-to-simulate-it); channel 6,
isotropic antennas, the reference's station at 0 dBm, the modems' chip at no attenuation and on fast
attack.  The levels are this chip model's, which has the data sheet's typical values and is not good
to a decibel; the fractions in the tables are of five frames on one run of the noise, not statistics;
and the standard's figures are those of IEEE 802.11's OFDM PHYs as remembered, not read off its text.

    PASS one sender          3 stations, 2047 samples heard, worst error 1.8e-15 of the largest (0.2 s); federated (0.9 s): the same files
    PASS two that overlap    3 stations, 2869 samples heard, worst error 3.5e-15 of the largest (0.3 s); federated (0.9 s): the same files
    PASS three at once       3 stations, 3306 samples heard, worst error 3.3e-13 of the largest (0.3 s); federated (1.0 s): the same files
    PASS arriving together   3 stations, 1792 samples heard, worst error 3.9e-15 of the largest (0.2 s); federated (1.1 s): the same files
    PASS one after another   3 stations, 5998 samples heard, worst error 1.9e-15 of the largest (0.3 s); federated (1.0 s): the same files
    PASS weak under strong   3 stations, 3900 samples heard, worst error 2.5e-15 of the largest (0.3 s); federated (1.0 s): the same files
    PASS a sample of path    3 stations, 1443 samples heard, worst error 3.2e-15 of the largest (0.3 s); federated (0.9 s): the same files
    PASS a hair apart        3 stations, 2177 samples heard, worst error 4.5e-15 of the largest (0.2 s); federated (1.0 s): the same files
    PASS fourth joins three  5 stations, 3460 samples heard, worst error 2.5e-15 of the largest (0.4 s); federated (1.8 s): the same files
    PASS two start, one ends 4 stations, 1917 samples heard, worst error 3.3e-15 of the largest (0.4 s); federated (1.4 s): the same files
    PASS neighbour channel   3 stations, 2868 samples heard, worst error 3.3e-15 of the largest (0.3 s); federated (1.0 s): the same files
    PASS between two         3 stations, 1141 samples heard, worst error 4.2e-15 of the largest (0.3 s); federated (0.9 s): the same files
    PASS far channel         3 stations, 319 samples heard, worst error 1.4e-15 of the largest (0.2 s); federated (0.9 s): the same files
    all cases passed

        ack
          the modem 10 m from the reference's station, channel 6 (2437 MHz): free space 60.2 dB, -60.2 dBm at its antenna; the path's 33.4 ns are 50 ns to its next sampling instant
    PASS  ack 6            ACK on the air 6.33 us after the frame (its DAC 3.17 us); heard at -65.1 dBm, EVM -38 dB; host got the frame: yes; receive gain 54 dB
    PASS  ack 9            ACK on the air 10.32 us after the frame (its DAC 7.17 us); heard at -65.1 dBm, EVM -38 dB; host got the frame: yes; receive gain 54 dB
    PASS  ack 12           ACK on the air 6.62 us after the frame (its DAC 3.48 us); heard at -65.1 dBm, EVM -38 dB; host got the frame: yes; receive gain 54 dB
    PASS  ack 18           ACK on the air 10.32 us after the frame (its DAC 7.17 us); heard at -65.1 dBm, EVM -38 dB; host got the frame: yes; receive gain 54 dB
    PASS  ack 24           ACK on the air 10.62 us after the frame (its DAC 7.47 us); heard at -65.1 dBm, EVM -37 dB; host got the frame: yes; receive gain 54 dB
    PASS  ack 36           ACK on the air 11.22 us after the frame (its DAC 8.07 us); heard at -65.1 dBm, EVM -37 dB; host got the frame: yes; receive gain 54 dB
    PASS  ack 48           ACK on the air 10.62 us after the frame (its DAC 7.47 us); heard at -65.1 dBm, EVM -38 dB; host got the frame: yes; receive gain 54 dB
    PASS  ack 54           ACK on the air 12.12 us after the frame (its DAC 8.97 us); heard at -65.1 dBm, EVM -37 dB; host got the frame: yes; receive gain 54 dB
    PASS  other address    nothing sent; host got the frame: yes; receive gain 54 dB
    PASS  broadcast        nothing sent; host got the frame: yes; receive gain 54 dB
    PASS  bad FCS          nothing sent; host got the frame: no; receive gain 54 dB
    PASS  long frame       ACK on the air 12.62 us after the frame (its DAC 9.47 us); heard at -65.1 dBm, EVM -37 dB; host got the frame: yes; receive gain 54 dB
    FAIL  from an AP       nothing sent; host got the frame: yes; receive gain 54 dB
    FAIL  its BSS, another SENT an ACK to 02:00:00:00:00:02; host got the frame: yes; receive gain 54 dB
    FAIL  its BSS, to all  SENT an ACK to 02:00:00:00:00:02; host got the frame: yes; receive gain 54 dB
    NOTE  ack timing       acknowledgements are on the air 6.33 to 12.62 us after the frame, at the modem's antenna (16 us is the standard's; 3.15 us of it is this radio model's block of 64 samples)
    PASS  ack level        heard at -65.1 to -65.1 dBm, EVM -37 to -38 dB; the chip model puts them out at -4.9 dBm (the modem's words are 12.9 dB under the DAC's full scale), and the path leaves -65.1 dBm
    PASS  whole frames     11 frame(s) sent, all with the symbols their length calls for
    PASS  federated        a simulation per station, one arena (150 s; the one simulation 55 s): the same files
        send
    PASS  broadcast        sent 1 time(s), at 12 Mb/s, FCS right, on the air 13.73 us after its host gave it
    PASS  no answer        2 transmission(s): 24 Mb/s, then 18 Mb/s (retry bit); host told: no acknowledgement
    PASS  on the air       the reference's antenna, 10 m away, decodes 5 of the modem's 5 transmissions as sent: -65.1 to -65.0 dBm (within 0.0 dB of what the chip model puts out, less the path), EVM -38 to -39 dB (-10 dB for the 2 that are a symbol short: silence is where their last symbol should be)
    FAIL  whole frames     2 of 5 frame(s) a symbol short: 76 octets at 12 Mb/s, 88 octets at 18 Mb/s (16 + 8 x octets + 6 tail bits need one symbol more than 16 + 8 x octets)
    PASS  answered         acknowledged by the reference 16 us after it heard the frame end (16.12 us after the end at the modem's antenna): sent 1 time(s); host told: acknowledged
    PASS  federated        a simulation per station, one arena (141 s; the one simulation 51 s): the same files
        defer
    FAIL  defer            a frame handed over while the air was busy (-60.2 dBm) is on the air 25.02 us after the busy frame ends at the modem's antenna (its DAC 21.88 us; DIFS is 34 us, and a backoff of 0 to 15 slots of 9 us follows it)
    FAIL  own next         its next frame starts 19.62 us after its own (DIFS and a backoff: 34 us at least)
    NOTE  idle access      a frame handed over on idle air is on it 13.72 us later
    PASS  carrier sense    at -79 dBm (19 dB over the noise) it waits: on the air 25.2 us after the busy frame; at -83 dBm (15 dB over the noise) it waits: on the air 22.0 us after the busy frame; at -85 dBm (13 dB over the noise) it does not wait: on the air 368.4 us before the busy frame ends (the standard's level for it is -82 dBm; -76 dBm at 2.4 GHz in its older editions)
        pair
    PASS  pair             two modems 10 m apart: sent 1 time(s); the other acknowledged 1 time(s), on the air 10.22 us after the frame at its antenna; gains 59 and 59 dB; the other's host got the frame: yes; sender's host told: acknowledged
    NOTE  overheard        the reference's antenna, 1 m from the sender, decodes 2 of the 2 transmissions: data at -45.0 dBm; ACK at -65.9 dBm
    PASS  federated        a simulation per station, one arena (57 s; the one simulation 35 s): the same files
        hidden
    PASS  in reach         two modems 20 m each side of the reference's station, 40 m apart, hear each other at -77.1 dBm (20.9 dB over the noise): the second waits, and is on the air 26.6 us after the first ends at its antenna; the reference's antenna decodes 2 of the 2 frames
    NOTE  hidden           two modems 60 m each side of the reference's station, 120 m apart, hear each other at -86.6 dBm (11.3 dB over the noise): the second does not wait: on the air 39.6 us after the first begins there, the two overlap for 48.4 us; the reference's antenna decodes 0 of the 2 frames (under -82 dBm the standard asks for no carrier sense)
    PASS  federated        a simulation per station, one arena (44 s; the one simulation 27 s): the same files
        range
          a 100-octet frame at 0 dBm from the origin, 5 at each rate; isotropic antennas, channel 6; the modem's receive gain: fast attack
           distance  level dBm  S/N dB  gain dB   ADC rms  6 Mb/s: host/ACK/heard   54 Mb/s: host/ACK/heard
               10 m      -60.2    37.8       54       509  5 / 5 / 5 of 5            5 / 5 / 5 of 5
               30 m      -69.7    28.2       64       537  5 / 5 / 5 of 5            5 / 5 / 5 of 5
               60 m      -75.7    22.2    70-72       536  5 / 5 / 5 of 5            2 / 2 / 2 of 5
               80 m      -78.2    19.7    72-73       506  5 / 5 / 5 of 5            1 / 1 / 1 of 5
              100 m      -80.2    17.8       73       454  5 / 5 / 5 of 5            0 / 0 / 0 of 5
              105 m      -80.6    17.3       73       432  4 / 4 / 4 of 5            0 / 0 / 0 of 5
              115 m      -81.4    16.6       73       395  0 / 0 / 0 of 5            0 / 0 / 0 of 5
              130 m      -82.5    15.5       73       349  0 / 0 / 0 of 5            0 / 0 / 0 of 5
              200 m      -86.2    11.7       73       227  0 / 0 / 0 of 5            0 / 0 / 0 of 5
    NOTE  range 6          every frame reaches the host down to -80.2 dBm (100 m), none at -81.4 dBm (115 m); the standard asks for -82 dBm
    PASS  range 54         every frame reaches the host down to -69.7 dBm (30 m), none at -80.2 dBm (100 m); the standard asks for -65 dBm
    NOTE  floor            the modem gives a frame up when its smoothed power at the ADC falls to 150000 (387 rms; wlan_agc.vhd, wlan_rx_controller.vhd); at the chip's full gain (72.9 dB) a frame of -81.4 dBm has that for its mean, 16.5 dB over the noise (-98.0 dBm in 20 MHz)
          6 Mb/s with the gain fixed at full and 14 dB more after the ADC (the signal against the noise is as before):
           distance  level dBm  S/N dB  gain dB   ADC rms  6 Mb/s: host/ACK/heard
              130 m      -82.5    15.5       73      1750  5 / 5 / 5 of 5
              200 m      -86.2    11.7       73      1138  5 / 5 / 5 of 5
              300 m      -89.7     8.2       73       759  5 / 5 / 5 of 5
              400 m      -92.2     5.7       73       569  5 / 5 / 5 of 5
              450 m      -93.2     4.7       73       506  5 / 5 / 5 of 5
              500 m      -94.2     3.8       73       455  3 / 3 / 3 of 5
              600 m      -95.7     2.2       73       379  0 / 0 / 0 of 5
    NOTE  floor cause      with 14 dB after the ADC every 6 Mb/s frame reaches the host down to -93.2 dBm (450 m, 4.7 dB over the noise); beyond that: 3 of 5 at -94.2 dBm, 0 of 5 at -95.7 dBm.  The threshold, not the noise, ends the link without it: 13 dB sooner
        cfo
          the modem's reference off by so much against the reference station's, 10 m apart; 2 frames at each rate
               ppm        kHz  6 Mb/s: host   54 Mb/s: host  its ACKs as the reference measures their carrier
                 0        0.0  2 of 2         2 of 2         4 heard, +0.4 kHz
                25       60.9  2 of 2         2 of 2         4 heard, +61.3 kHz
                50      121.8  2 of 2         2 of 2         4 heard, +122.2 kHz
               -50     -121.8  2 of 2         2 of 2         4 heard, -121.5 kHz
                80      195.0  0 of 2         0 of 2         none heard
    PASS  carrier offset   every frame reaches the host, and every ACK the reference, with the carriers up to 50 ppm apart (two stations each 25 ppm off, the standard's tolerance in this band); the reference measures the modem's own carrier within 0.4 kHz of where its error puts it; frames are lost at 80 ppm
    6 check(s) failed

What the air adds to what the wire showed:

- **The chip's gain control and the modem get on.**  On fast attack the gain settles inside the
  short training field (54 dB for a frame at -60 dBm, 64 dB at -70 dBm), and the modem receives all
  eight rates and a frame of 1536 octets.  Its own frames leave the chip model at -4.9 dBm (its DAC
  words are 12.9 dB under full scale) and are decoded 10 m away as its DAC had them, with an EVM of
  -37 to -39 dB as the reference measures it.
- **Its receive floor is a threshold, not the noise.**  At 6 Mb/s every frame reaches the host down
  to -80.2 dBm, four of five at -80.6 dBm and none at -81.4 dBm, where the signal is still 16.6 dB
  over the noise.  The modem takes a burst to be on while the smoothed power at the ADC is over
  150000 (387 rms, `wlan_agc.vhd`) and gives a frame up as soon as it is not
  (`wlan_rx_controller.vhd`); at the chip's full gain of 72.9 dB a frame of -81.4 dBm has just that
  for its mean, and one a little stronger dips under it part-way.  With the gain held at full and
  14 dB more after the ADC, which leaves the signal against the noise where it was, every frame
  reaches the host down to -93.2 dBm, 4.7 dB over the noise: 13 dB further.  (Three of five arrive at
  -94.2 dBm and none at -95.7 dBm, where the scaled level is under the threshold again; these runs do
  not say which of the two ends it there.)  The standard's floor at 6 Mb/s is -82 dBm, so by this
  chip model's numbers the modem is about there, with nothing in hand.  At 54 Mb/s, where the noise
  decides, all frames arrive at -69.7 dBm, two and one of five at -75.7 and -78.2 dBm and none at
  -80.2 dBm (the standard: -65 dBm).
- **It waits for more than it receives.**  A frame handed over while a frame at -83 dBm is on the air
  waits for it, though no frame reaches the host at that level; at -85 dBm it does not wait and goes
  out on top of the other.  (The detector also fires on single samples over 300000, which a frame's
  peaks reach from a few decibels further down than its mean reaches 150000.)  The standard's level
  for carrier sense is -82 dBm.  So two modems 120 m apart, at -86.6 dBm and 11.3 dB over the noise,
  are hidden from each other: the second's frame goes out 39.6 us after the first's begins there,
  and the reference's station between them decodes neither.  40 m apart, at -77.1 dBm, the second
  waits.
- **Acknowledgements are on the air 6.3 to 12.6 us after the frame**: the wire's 3.2 to 9.5 us at the
  DAC, and the radio model's 3.15 us, in whose place the chip's own latency would come.  A frame
  that waited for a busy one is on the air 25.0 us after it (21.9 us at the DAC: the gain control
  settles a frame at about 510 rms; see channel access above).  An acknowledgement that the
  reference sends 16 us after it heard the frame end is taken, and two modems 10 m apart exchange a
  frame and its acknowledgement.
- **A carrier offset does not trouble it** within the standard's tolerance.  Frames at 6 and 54 Mb/s
  reach the host with the two references up to 50 ppm apart (122 kHz; at 2.4 GHz each may be 25 ppm
  off), and the reference measures the modem's own carrier within 0.4 kHz of where its error puts
  it.  At 80 ppm nothing is received.
- **What it does with an access point's frames** (above) was found here: two modems have one address
  between them, and each acknowledged the other's broadcasts.
- **The simulations per station agree with the one simulation**: the same files, byte for byte, in
  `ack`, `send`, `pair` and `hidden` (two and three simulations), at two to three times the run time.

And in the tools:

- **nvc's resolver plugin took a signal declared in a generate for one net**, whatever the
  iteration: nvc gave it only the spelling of a port map's actual, and it looked for the signal in
  the architecture.  Two stations' antenna feeds, declared in the stations' generate, became one
  wire, and the modems were joined to each other without the air between them.  Repaired in nvc
  (bed396a75): it now names the net of each port by the signal and the region that declares it
  (`nvc_vhpi_get_port_map_nets`; test `resolver1`), for generates, block statements and what is
  nested in them, and follows an alias or a block's port to its signal.  The pins that an
  architecture's port maps leave open turned out to be one net as well, called "open"; each is a
  net of its own now.  Which part of a signal a pin is on, nvc still read off the port map as it
  is written: an index it could not evaluate without running the design (one by a function, say)
  made one net of all such pins of a signal, and every slice was one net.  Since 9336956a0 the
  part is what the simulator's kernel joined the pin's port to, whatever the port map's words
  (test `resolver2`), and the plugin says where it still has to go by the spelling.  The benches
  here keep their feeds as a vector in the architecture, which an nvc from before the repairs
  gets right too; written the natural way they give the same files with the repaired one.
- **An arena that adds on the first sender's grid loses the others** when that sender is 10 MHz or
  more off (`arena_hear_td_now`, which the Bluetooth radios' band uses): a station far off channel
  can take a receiver's own channel away, and which one does depends on the order of the stations.
  The Wi-Fi band adds on the receiver's grid instead.  Three errors of the first version of the
  stream handling here (this one, events dropped by their marker, and a tolerance on arrival times
  that merged two senders a sample apart) were found by review, not by the scenarios, which use one
  channel and few senders; each now has a case in `wifi_air_check.py` that fails without its
  repair.

## Changes made to simulate it

`wiphy_build.py` makes them in copies, never in the checkout, and prints each one.

| file | change | why |
|---|---|---|
| `fft.vhd` | architecture `arch` moved before `mult` | `mult` instantiates it; nvc binds an instance when it analyses it |
| `wlan_tx_p.vhd` | one assignment dropped | it assigns 0 to a field of range 1 to 1366, then 1 |
| `wlan_bsd.vhd` | a range written out | a pure function sizes a variable by a port's range |
| `wlan_rx_p.vhd`, `wlan_rx_controller.vhd`, `wlan_depuncturer.vhd` | ranges to 12000 made 14 bits | see above |
| `wlan_rx_framer.vhd` | `ack_mac` holds through `NULL_STATE` | see above |

The files are analysed with `--relaxed` (a shared variable that is not of a protected type).

## Limits

- The 20 MHz OFDM rates only.  The design's DSSS receive path is built and idle.
- Free space only between the antennas: no reflections, no fading, no interference but the stations'
  own.  A path's delay is rounded up to the receiver's next sampling instant.  A modem's
  reference error moves its carrier and its clock, sampling included; the stations of ours (`wifi_air_tester.vhd`, `tester`) have a
  clock without error, and an offset given to them is the carrier's only.  Antennas do not move.  A receiver
  keeps six senders apart at once.
- The radio is the AD9361 model one sample at a time, without the chip's filters and with a latency
  that is the model's (a block of 64 samples on the way out), not the chip's; its fast attack is the
  model's own guess at the chip's.  A station does not hear itself.  On the wire there is no radio
  at all: no gain control, no carrier offset.
- The Wi-Fi arena is a band of its own.  Bluetooth and Wi-Fi at 2.4 GHz do not meet in it yet (two
  grids).  A receiver hears what is within 10 MHz of its carrier with nothing filtered: the part of
  a neighbouring channel that is over the edge of its 20 MHz comes back in at the other edge.
- In the benches of this page the reference's frames are made before the run.  The tester that
  answers a device while it runs is in [`tester`](tester/README.md).
- A second outside design, openwifi, is in [`openwifi`](openwifi/README.md); the two on the air together in [`pair`](pair/README.md),
  several stations on a full channel in [`share`](share/README.md).
