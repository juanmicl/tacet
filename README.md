# Tacet: Passive Drone Detection Layer

[![tests](https://img.shields.io/github/actions/workflow/status/juanmicl/tacet/tests.yml?style=for-the-badge&label=tests)](https://github.com/juanmicl/tacet/actions/workflows/tests.yml)
[![Python](https://img.shields.io/badge/python-3.13%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg?style=for-the-badge)](LICENSE)
<!-- Enable on first PyPI release (check name availability first):
[![PyPI](https://img.shields.io/pypi/v/tacet?style=for-the-badge)](https://pypi.org/project/tacet/)
-->

*Tacet*: in a musical score, it marks the instrument that stays silent. This
is the sensor that never transmits.

Low-cost, receive-only drone detection for critical infrastructure. RF
signature analysis, acoustic arrays, and passive radar, fused by a Bayesian
multi-target tracker. The system emits nothing, jams nothing, and does not
assume a prime-contractor budget.

> Status: early research and prototyping. Current phase: bench
> characterization, and well underway: ELRS and DJI O4 signatures measured
> on the bench, first detectors built and honestly validated (one marginal,
> one honest miss), and a public-dataset baseline done (DroneDetect, mean
> AUC 0.795). Everything here is receive-only and legal for private
> operators in the EU.

---

## Why

Most counter-drone products fail at three things:

1. Silent drones. Fiber-optic and fully autonomous UAVs emit nothing on RF,
   so RF-only detection (the cheap approach sold today) is blind to exactly
   the threat that worries security teams.
2. Price. Airport-grade systems cost six figures. Prisons, solar farms,
   ports, and data centers have real drone problems and no airport budget.
3. Legality. In the EU, private operators may not jam or intercept. The
   legal market is passive detection, which is also the stealthiest
   architecture: an undetectable sensor cannot be targeted.

Tacet is a layered answer: three sensing modalities, each covering the blind
spot of the others, fused into tracks with quantified uncertainty.

## What the captures look like

ELRS control link at 2440 MHz, received by our HackRF One at bench distance
(~1 m, TX power 100 mW). Left: signal with the transmitter on. Right: matched
control with nothing transmitting. The frequency-hopping pattern fills the
20 MHz window with bursts that land well above the noise floor.

![ELRS vs control](docs/img/elrs_vs_control_2440mhz.png)

Measured numbers behind this capture: +13 dB median per-bin SNR, 88%
occupied frequency bins, 35% duty cycle. Full analysis in
[notebooks/01_bench_overview.ipynb](notebooks/01_bench_overview.ipynb)
and [docs/p0_signature_report.md](docs/p0_signature_report.md).

The DJI O4 video link is the harder target: below the HackRF's noise floor
at 5.8 GHz, it fell to the Pluto+ (AD9363). Measured on the bench at
+25.7 dB matched SNR in a 2 MHz bin, continuous transmission while the air
unit is powered, channel wandering within 5.17-5.25 GHz. Numbers in the
[O4 results section](docs/p0_signature_report.md#results--dji-o4-video-link-51-ghz-eu)
of [docs/p0_signature_report.md](docs/p0_signature_report.md).

## Quickstart

No SDR required: tests and notebooks run on synthetic signals.

```bash
git clone https://github.com/juanmicl/tacet
cd tacet
uv sync                                # numpy / scipy / matplotlib / pandas
uv run python -m tests                 # synthetic self-tests, all modules
```

Bench captures go through one device-agnostic CLI (dry-run touches
nothing):

```bash
uv run tacet capture control --device pluto --freq-mhz 98.5 --gain-db 30 \
    --label background --condition tx_off --dry-run
```

Long recordings use the `stream` scenario: buffers go to disk as they
arrive, so a session is limited by free disk space rather than by RAM.

```bash
uv run tacet capture stream --device pluto --freq-mhz 5196 --gain-db 30 \
    --label dji_o4 --condition tx_off --rate-msps 2.56 --duration-s 60
```

`--duration-s 0` runs until Ctrl+C. A line on stderr reports samples,
achieved rate, drops and free disk every 5 s, and each session writes a
JSON sidecar with its stop reason. A mono capture is aborted when the
Pluto+ delivers less than 90% of the requested rate. On our bench
(October 2026) the Pluto+ to host link sustained about 77% of 2.56 Msps
and no rate passed that guard, so `stream` is covered by unit tests only
and no hardware run has completed yet. The measurements are in the
transport note of [docs/p0_signature_report.md](docs/p0_signature_report.md).

Notebooks live in `notebooks/`, answer one question each, and run top to
bottom against the project venv (notebook 02 falls back to clearly labeled
synthetic data when no recordings exist). For bench captures with the
Pluto+: `uv sync --extra acquisition`. Current index: 01 bench overview,
02 Pluto+ coherence, 03 DroneDetect benchmark, 04 ELRS detector ROC,
05 detector diagnosis, 06 modulation characterization, 07 DVDA validation.

## Architecture

```mermaid
flowchart LR
    RF[RF Signature Node<br/>HackRF / RTL-SDR / Pluto+<br/>2.4 GHz ELRS · 5.1 GHz O4 · 5.8 GHz OFDM] --> F((Fusion<br/>Tracker<br/>GNN + EKF/UKF))
    AC[Acoustic Node<br/>MEMS mic array + ESP32<br/>bearing + rotor harmonics] --> F
    PR["Passive Radar<br/>Pluto+ (AD9363) coherent dual-RX, DVB-T illuminators<br/>range + Doppler + micro-Doppler"] --> F
    RID[Remote ID Sniffers<br/>ESP32 × N · BLE / WiFi NaN] --> F
    F --> D[SQLite detections + dashboard]
    D --> A[Alerts · SMS / MQTT]
```

| Module | Detects | Range (target) | Cost/node |
| --- | --- | --- | --- |
| RF signature | Control & video links (ELRS, DJI OFDM, analog) | 0.3–2 km | €60–400 |
| Acoustic array | Rotor harmonics; works against RF-silent drones | 100–300 m | €30 |
| Passive radar (DVB-T) | Kinematics of airborne reflectors; propeller micro-Doppler for small drones | 0.5–3 km for large targets; FPV-size: shorter, to be measured | €180 |
| Remote ID sniffer | Compliant UAVs (cooperative layer) | 100–500 m | €8 |
| Fusion tracker | Single coherent track from all sensors (Stone Soup) | — | — |

## Roadmap

| Phase | Scope | Deliverable |
| --- | --- | --- |
| P0, Bench (now) | RF signatures of own FPV drones (ELRS 2.4, DJI O4 5.8), SNR-vs-range curves | `dataset v0.1` + measured detection ranges |
| P1, Baselines | Pipeline on public datasets (DroneDetect, DroneRF): loader → features → model → ROC | Reproducible benchmark notebook |
| P2, Acoustic node | 4–8 MEMS mic array, SRP-PHAT bearing, rotor-band classifier | Acoustic detection vs. own drones |
| P3, Passive radar | Pluto+ + DVB-T reference/surveillance, clutter cancellation, CAF, CFAR | Range-Doppler detections of own drones |
| P4, Fusion | GNN data association, EKF/UKF tracks from all modalities | Single fused track, live demo |
| P5, Mesh | 2+ autonomous nodes (Pi + RTL-SDR), time-synced detections, TDOA geolocation | Multi-node geolocalized demo |
| P6, Pilot | Real-site deployment, alerting, ops feedback | Field report + metrics |

Progress so far: DroneDetect benchmark (notebook 03), ELRS occupancy and
DVDA detectors (notebooks 04-07, honestly reported), O4 signature
measured 2026-10-10.

## Hardware (current lab)

- HackRF One + dual-band 2.4/5.8 antenna + FPV 5.8 antennas
- Pluto+ (AD9363): dual coherent RX over Ethernet. In the lab since
  2026-10-10 and already the bench capture backend for the 5.1 GHz O4
  measurements; the planned passive-radar unit. Cheaper than a KrakenSDR
  and, more importantly, it can actually capture a full 8 MHz DVB-T
  channel.
- 2× Raspberry Pi 3B+ (node brains) · ESP32 (Remote ID + acoustic DSP)
- Planned: 2× RTL-SDR (~€60), MEMS I2S mics (~€20)
- Test targets: a 5" FPV quad (ELRS + DJI O4) and a 250 g FPV quad, both
  owned and legal

## Data strategy

- Public baselines: DroneDetect (IEEE DataPort) and DroneRF, used with
  proper attribution for pipeline validation and benchmarks. The
  DroneDetect baseline is done and reproducible:
  [notebooks/03_dronedetect_benchmark.ipynb](notebooks/03_dronedetect_benchmark.ipynb)
  and
  [docs/dronedetect_benchmark_report.md](docs/dronedetect_benchmark_report.md).
- Own dataset: labeled IQ and acoustic recordings of modern FPV links
  (ELRS, DJI O4) at known distances, powers, and environments. To our
  knowledge no public dataset covers these; release policy is TBD.
- All recordings follow a strict manifest schema (v2 wrapper with
  `schema_version` + `recordings`). Each entry carries device, protocol,
  physical band, ML label, condition, distance, TX power, antenna,
  environment, LOS, ELRS profile when applicable, and the governance
  fields (`contributor`, `source`, `consent`, `site_anonymized`) — no
  entry without them; `tacet manifest validate` enforces the contract.

```
repo/
├── src/tacet/    # package code: loaders (cs8/cs16/f32 → complex64,
│                 # manifest ingestion), dsp (features, detectors),
│                 # nodes: capture backends (HackRF, Pluto+); trackers later
├── tests/        # synthetic self-tests (import tacet.*)
├── notebooks/    # experiments (numbered, reproducible)
├── docs/         # experiment reports
└── data/         # gitignored; manifest + checksums tracked
```

## Non-goals

- No neutralization (jamming or spoofing): illegal for private EU
  operators, and not our layer.
- No intercepting communication content; detection of emitters only.
- No weapons integration.

## License

Code: MIT, from day one (licenses matter). Dataset licenses: TBD, stated
per release.

## Legal notice

Tacet is receive-only passive sensing. It does not jam, decrypt, or
intercept content. Operators remain responsible for compliance with local
radio and privacy law.
