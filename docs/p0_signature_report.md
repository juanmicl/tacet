# P0 RF signature report

Status: pipeline, CLI and self-tests in place (`uv run python -m tests`).
**ELRS results measured** (2026-09-19 bench session, notebook
`notebooks/01_bench_overview.ipynb` executed with outputs). **DJI O4 first
signature measured 2026-10-10** via the Pluto+ (bench, 5.1 GHz EU band):
+25.7 dB matched SNR in a 2 MHz bin, continuous transmission when present,
channel wanders within 5.17-5.25 GHz (Results section below).

## Goal

Characterize the RF signatures of our actual target links at the bench —
the ELRS 2.4 GHz control link and the DJI O4 5.1/5.8 GHz video link — with
measurable, publishable numbers: occupied bandwidth, duty cycle, spectral
flatness, burst structure and clipping QC. Detection claims later in the
project are only as good as these measured references.

## Method

- HackRF One, cs8 (complex int8) at 20 Msps, receive-only
  (`hackrf_transfer -r` via the `tacet capture` CLI). Capture protocol,
  gains and safety rules: `docs/capture_protocol_p0.md`.
- Every capture is indexed in `manifest.json` (device, protocol, purpose,
  center frequency, gains, antenna, operator notes, sha256 per channel).
- Per capture, `tacet.dsp.features` computes:
  1. QC over the whole file: `rail_fraction`, streamed block by block
     (int8 rails = clipping; above 0.1% the capture is invalid).
  2. Features on the first 2 s segment: DC removal, Welch PSD, 99%
     occupied bandwidth, spectral flatness (geometric/arithmetic mean
     ratio), time envelope with the center-DC bins excluded, duty cycle
     and burst structure at -35 dB relative to the envelope peak.
- Every session includes ONE TX-OFF control capture per window at the
  same gain (`protocol: noise`). Signal features are reported as measured
  and interpreted only against the matched control: whatever shows up in
  the control (noise, spurs, other users of the band) is not the target's
  signature. SNR is reported two ways: window-mean PSD ratio (labeled
  LOWER BOUND, since averaging over 20 MHz dilutes FHSS energy) and
  per-frequency-bin ratio (median over bins where signal exceeds the
  control by >3 dB). The duty-cycle threshold is derived from the
  matched control's envelope (95th percentile), not from a constant.
- All primitives have synthetic self-tests; the numbers below come from
  recordings, not simulations.

## Results — DJI O4 video link via HackRF (blocked)

Status: **characterization blocked by receiver sensitivity** (superseded
by the Pluto+ results below). The O4 air
unit transmits (goggles receive video at all times), but the HackRF One
cannot resolve the signal at 5.x GHz. Measured 2026-09-22.

### What we tested

| Test | Antenna | Gain | Result |
| --- | --- | --- | --- |
| Dual-band 2.4/5.8, 5.1 GHz, ~1 m | dual-band whip | 8/8, 16/16, 32/32 | no signal above noise |
| Dual-band, 5.8 GHz, ~1 m | dual-band whip | 16/16 | no signal above noise |
| Dual-band, 5.8 GHz, 0 cm (antennas touching) | dual-band whip | 8/8 | no signal above noise |
| Patch 9.4 dBi LHCP, 5.8 GHz, ~1 m | Aihasd Triple Feed Patch | 16/16 | no signal above noise |
| Patch 9.4 dBi LHCP, 5.8 GHz, ~30 cm | Aihasd Triple Feed Patch | 32/32 | marginal (~2 dB above matched control) |
| WiFi 5 GHz (reference, routers) | Aihasd Triple Feed Patch | 32/32 | CLEAR: 5180 MHz +26.7 dB, multiple channels visible |

The WiFi reference proves the antenna, coax, and HackRF work correctly at
5.x GHz for sufficiently strong signals (WiFi routers emit 100+ mW). The
O4 air unit (10-50 mW, unconfirmed) falls below the HackRF One's internal
noise at 5.8 GHz.

### Root cause: HackRF One noise figure at 5.8 GHz

- HackRF dev mailing list describes the device as "extremely deaf" at
  higher frequencies without an external LNA.
- HackRF Pro (announced Dec 2025) improves the noise figure significantly
  but still recommends an LNA for weak-signal reception.
- Projects that successfully detect DJI signals at 5.8 GHz use more
  sensitive SDRs: DroneSecurity uses a USRP B210 (~2,000 EUR); the ANTSDR
  project uses dedicated hardware (~200 EUR). None report success with
  the HackRF One.

### Hardware decision

The Pluto+ (AD9363, ~180 EUR) is the correct platform for O4
characterization:
- noise figure ~3-5 dB (vs HackRF's 8-15+ at 5.8 GHz)
- 12-bit ADC (24 dB more dynamic range than HackRF's 8-bit)
- already planned for P3 passive radar (dual coherent RX)
- the coherence characterization experiment (notebook 02) is already
  built and waiting for the hardware

The Pluto+ arrived on 2026-10-10; the first O4 signature was measured the
same day (Results section below). The HackRF One remains adequate for
2.4 GHz ELRS detection (demonstrated at +13 dB SNR at 1 m) and general
wideband spectrum scanning.

## Results — DJI O4 video link (5.1 GHz EU)

Measured 2026-10-10, bench, quad powered (props off, battery in, no
goggles connected: the air unit emits standalone), Pluto+ RX1 with a
2.4/5.8 dual-band whip (detuned at 5.1), gain 40 dB manual, 2 Msps
analysis window placed by sweep on the live channel.

| metric | value (5196 MHz, 11.8 s, matched control) |
| --- | --- |
| matched SNR (median, occupied bins) | +25.7 dB (p25 +24.0, p75 +27.3) |
| per-bin occupied fraction (window) | 100% (signal fills the window) |
| spectral flatness | 0.8914 |
| occupied BW (99%, window-limited) | >= 1.95 MHz (channel ~6 MHz per sweep) |
| duty while present at bin | 100% (continuous, no bursts) |
| bin presence (131 ms blocks) | 46% of blocks hot (41/90) |
| matched control (id) | 20261010T135315Z |

Notes:

- The analysis window is host-limited to 2 Msps (Python streaming ceiling
  on this setup, measured the same day); the occupied-bandwidth figure is
  a lower bound. The fine sweep saw a contiguous hot block of ~6 MHz
  (5194-5202) and the true bandwidth needs the planned streaming capture
  cycle at 10-20 Msps.
- The channel is agile on a minutes scale: 5230 (13:40 sweep), 5194-5202
  (13:43), 5196 (13:52). A detector must scan the 5.17-5.25 band rather
  than watch one bin; the sweep-to-capture gap must be minimal (the
  capture above started under 1 s after the sweep located the channel).
- Capture continuity is ~78% of real time (retrieval gaps between 131 ms
  blocks); duty and burst statistics are per-block and unaffected within
  blocks.
- An earlier same-day capture attempt at 5198 returned a verified null
  (the quad battery was disconnected before it ran); it is kept in the
  manifest as a labeled background/null record.
- One session, bench distance, indoor. Numbers are bench-range
  characterizations, not detection-range claims.

**Headline: O4 at bench via Pluto+ is an easy energy target: +25.7 dB
matched SNR in a single 2 MHz bin, continuous transmission while the
channel is in the bin, and a flat OFDM-like spectrum that fills whatever
window it is given. Detection difficulty is band coverage (agile channel
within 5.17-5.25 GHz), not sensitivity.**

### Transport note (2026-10-10 evening): sustained capture rate on this host

The streaming capture cycle enabled the first hardware measurement of
sustained Pluto+ to host
throughput. Summary of every measurement (rate guard arbitrating, mono
aborts below 90% of requested):

- 20 Msps requested: 3.5 Msps over the USB gadget (17.5%), 5.8 Msps via
  the streaming path and 6.2 Msps via the buffered reference over
  gigabit Ethernet (~29-31%). Both implementations agree within 5%, so
  the streaming code is not the bottleneck.
- Reduced rates (`--rate-msps`) over gigabit: 3.1 Msps at a 5 Msps
  request (62.3%), 1.92 at 2.56 (74.9%); buffered reference at 2.56:
  1.97 (77.0%). Over USB: 1.63 at 2.56 (63.7%), 1.99 after a Pluto+
  power cycle (77.6%). The power cycle did not restore the numbers
  below.
- The morning O4 captures (13:45-13:52) passed the same guard at
  2 Msps. That pass is not reproduced this evening on either transport
  and stays unreconciled (plausibly a healthier USB link at that time).

Findings:

- The per-buffer overhead is FIXED, not proportional: ~0.13 s per buffer
  over gigabit and ~0.23 s over USB, size-independent across 1.7-4.2 MB
  buffers, identical for the buffered and streaming implementations. A
  time-sized buffer (4 s) keeps the ratio highest, but:
- Fill time caps the buffer: a 2**23 buffer (3.3 s silent fill at
  2.56 Msps) dropped the link with errno 110 on BOTH transports. The
  stream buffer cap is 2**21 (fill ~1 s or less).
- Net result: the best sustained rate measured today is ~77% of
  2.56 Msps cs16 (~5 MB/s), and no (rate, transport) pair passes the
  90% guard this evening.

Consequences:

- The true-O4-bandwidth item above stays OPEN: it needs at least
  10 Msps. Transport tuning backlog: iperf3 against the Pluto+ over
  Ethernet, Pluto-side TCP buffers and TCP_NODELAY, CPU governor, and a
  controlled repeat of the morning conditions (fresh boot, USB) to
  reconcile the unreproduced pass.
- Detection impact: none for the hopping architecture. O4 is an easy
  energy target (+25.7 dB matched SNR in 2 MHz); coverage of the agile
  5.17-5.25 GHz channel comes from sweeping in windows the transport
  sustains, not from wideband instantaneous bandwidth.
- Reduced-rate streaming is available now: `tacet capture stream ...
  --rate-msps N` (2.083-61.44; the AD9361 rounds to the nearest
  realizable rate). At this evening's measured ceiling the 90% guard
  still aborts; the guard doing its job is itself verified on hardware
  (clean abort, zero-orphan, rc 2, six times today).

## Results — ELRS control link (2.4 GHz ISM)

Measured 2026-09-19, bench, Boxer only (drone off), RadioMaster Boxer at
100 mW fixed TX power, ~1 m from HackRF antenna, indoor.

| metric | 2440 MHz @ 16 dB | 2450 MHz @ 16 dB | 2465 MHz @ 16 dB | 2450 re-scan |
| --- | --- | --- | --- | --- |
| occupied BW (99%) | 19.5 MHz | 19.5 MHz | 19.5 MHz | 19.5 MHz |
| block duty (mean ± σ, 100 ms) | 35.3% ± 18.3% | 7.2% ± 10.6% | 31.6% ± 14.5% | 29.1% ± 12.5% |
| rail fraction (whole) | 0.000000% | 0.000000% | 0.000000% | 0.000000% |
| SNR lower bound (window-mean) | +11.8 dB | -0.0 dB | +13.0 dB | +7.4 dB |
| per-bin occupied fraction | 88.3% | 4.1% | 94.0% | 81.9% |
| median per-bin SNR (occupied) | +13.1 dB | +4.1 dB | +12.9 dB | +7.3 dB |
| matched control (id) | 005401Z | 005404Z | 005408Z | 005404Z |

Notes:
- Gain setting: lna 8 dB / vga 8 dB (clean at 100 mW, ~1 m; 32/32
  saturates — rail QC rejects those captures).
- Occupied bandwidth fills the full 20 MHz window in active captures:
  expected for a frequency-hopping link visiting the whole ISM band.
- The 2450 MHz window was captured twice: the first time showed
  ambient-level duty (7.2%), the re-scan minutes later showed 29.1%.
  The block-by-block analysis (30 × 100 ms blocks) shows the separation
  (21.9 pp) is below the block-to-block spread (23.1 pp): the temporal
  lumpiness of the FHSS sequence is **not yet established** at this
  capture length. A 60 s capture would settle it.
- A 16/16 capture at 2440 MHz (not shown in the table; higher gain)
  showed +21.0 dB window-mean SNR with 93.8% occupied bins, confirming
  the signal is ELRS, not noise.
- TX power as configured on the Boxer: 100 mW (20 dBm).
- Measurements taken with transmitter only (no receiver connected, no
  telemetry). Duty cycle may shift slightly when the drone is linked
  (telemetry slots and link adaptation change the packet pattern).
- Session: 20260919T004638Z through 20260919T005913Z (5 signal + 5
  matched control recordings, ~10 min total bench time).

**Headline: ELRS at 100 mW, ~1 m, lna 8/vga 8: consistently detectable
(+7 to +13 dB window-mean SNR) when the FHSS sequence is visiting the
observed window. Single-window duty cycle is NOT a stable metric at 3 s
captures — detector design must account for dwell time per window.**

### Detector-design implications

1. **One 20 MHz window is sufficient**: the FHSS visits all frequencies
   uniformly. A 10-pass sweep across the full ISM band (2400-2480 MHz,
   5 positions, ~50 s) showed every window active in every pass with
   consistent duty (18-35% depending on band edge). No temporal
   clustering, no frequency gaps. Detection range is a link-budget
   question, not a coverage question.
2. **Link budget calibrated**: at 5 cm the signal arrives at +17 dB
   peak with lna 16/vga 16. At ~1 m it measured -18 dB (yesterday,
   consistent with FSPL). At 100-500 m the expected signal level
   (-60 to -74 dBm) leaves 15-30 dB of margin above the HackRF noise
   floor, supporting the 0.3-2 km detection goal for the RF layer.
3. **Per-bin SNR is the right metric for FHSS**: the window-mean dilutes
   the signal by averaging over empty hops. The occupied-bin fraction
   (82-94% when active) and the median per-bin ratio (+7 to +13 dB) are
   the honest detection margins.
4. **No clipping at bench distance with 8/8 gains**: the signal chain
   has headroom. At longer ranges, gains can go up before hitting rails
   (the saturated 32/32 capture shows 3.9% rails at ambient WiFi alone).
5. **Signal level varies with exact antenna distance**: captures at
   nominally the same bench distance showed ~9 dB variation, consistent
   with 2-3x actual distance differences (6 dB per doubling). Calibrated
   distance measurements (walk-tests) will resolve this.
 6. **O4 detection is a coverage problem, not a sensitivity problem**:
    +25.7 dB matched SNR in a 2 MHz bin at bench means a simple energy
    detector works once the bin is on the channel; the channel wanders
    within 5.17-5.25 GHz on a minutes scale, so the detector scans the
    band (a handful of 2 MHz bins or one wide window). The flat,
    window-filling spectrum (flatness 0.89) distinguishes O4 from WiFi
    bursts; continuous occupancy while present distinguishes it from
    ELRS duty-cycled hopping.

## Honest-results note

If the numbers come out messier than the textbook pictures — chirps too
sparse inside one 20 MHz window, video duty cycle drifting with scene
content, flatness polluted by background carriers — the measured values
stand as they are. They are the reference the detector will be held to;
the honest number is still the deliverable, and a detection threshold that
only works on clean synthetic data will be documented as exactly that.

## Interpretation guide

Full plots and per-capture detail: `notebooks/01_bench_overview.ipynb`.
Reading rules of thumb:

- Flatness near 1 with a wide occupied bandwidth is the OFDM-like video
  signature; measured O4 is continuous while present (duty 100% within
  blocks), unlike ELRS hopping. Flatness near 0 means a few dominant
  bins (tones), which is neither O4 nor noise.
- ELRS chirps appear as diagonal ridges in the spectrogram; a single
  20 MHz window sees only the hops landing inside it, so the reported duty
  cycle is a per-window figure, not the whole link.
- Anything present at equal level in the TX-OFF control is background, not
  signature.
- Rail fraction above 0.1% invalidates the capture (clipping): drop gains
  and re-record per the capture protocol.

## Safety

Receive-only throughout: the HackRF runs `hackrf_transfer -r` and nothing
else; the Pluto+ backend mutes both TX channels at -89.75 dB on every
device open and never touches TX buffers. No jamming, no injection, no
transmissions from our equipment. Bench transmissions come only from the
Boxer and the quads under test, props off, at legal powers.

## Reproducing

Run `notebooks/01_bench_overview.ipynb` against the project venv. Without
captures it executes top-to-bottom on clearly labeled synthetic fallback
data (pipeline demonstration only; those numbers are not measurements).
Capture sessions follow `docs/capture_protocol_p0.md`. The O4 numbers
come from the 2026-10-10 session: sweep plus matched-control captures
under `data/o4_signature/` indexed in `manifest.json` (the analysis is a
per-block pass with the same `tacet.dsp.features` API); Pluto+ setup and
recovery procedures are in `docs/pluto_bringup.md`.
