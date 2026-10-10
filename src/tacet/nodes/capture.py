"""Bench capture CLI: device-agnostic front-end (RECEIVE ONLY).

Never transmits: every device backend only records. This module owns the
session hygiene — argparse (including --device), scenario x device
resolution, session dirs and timestamps, the disk 2x check, dry-run,
manifest append, and zero-orphan pruning — and assembles the full v2
manifest entry around per-backend capture parts (assemble_entry).
Device drivers live in tacet.nodes.backends (hackrf today; pluto lands
with the Pluto+ bring-up).
"""

import argparse
import json
import math
import os
import shutil
import subprocess  # retained: tests patch capture.subprocess (module object)
import sys
from datetime import datetime, timezone
from pathlib import Path

from tacet.loaders import manifest as manifest_mod
from tacet.nodes.backends import hackrf, pluto

# --- Re-exports: symbols moved to the hackrf backend ------------------------
# Kept importable (and patchable) as capture.<symbol> because the existing
# test suite and any external scripts reference them here.
FS = hackrf.FS
BYTES_PER_SAMPLE = hackrf.BYTES_PER_SAMPLE
SCAN_BANDS_MHZ = hackrf.SCAN_BANDS_MHZ
SCAN_STEP_MHZ = hackrf.SCAN_STEP_MHZ
SCAN_SETTLE_S = hackrf.SCAN_SETTLE_S
ELRS_DEFAULT_MHZ = hackrf.ELRS_DEFAULT_MHZ
PROTOCOL_BY_SCENARIO = hackrf.PROTOCOL_BY_SCENARIO
SCENARIOS = hackrf.SCENARIOS
band_for_freq_mhz = hackrf.band_for_freq_mhz
o4_scan_bins = hackrf.o4_scan_bins
validate_gains = hackrf.validate_gains
validate_duration = hackrf.validate_duration
validate_freq_mhz = hackrf.validate_freq_mhz
build_argv = hackrf.build_argv
build_entry = hackrf.build_entry

# Registered device backends; the CLI scenario menu is the union of their
# SCENARIOS registries.
BACKENDS = {"hackrf": hackrf, "pluto": pluto}

# Stream sessions are open-ended (duration 0 = until Ctrl+C) and have no
# byte estimate, so they get a fixed free-disk floor instead of the 2x
# estimate: ~2 minutes of headroom at the 20 Msps ~80 MB/s cs16 rate.
MIN_FREE_BYTES = 10 * 1024**3


def _disk_free(path: Path) -> int:
    """Free bytes at ``path`` (seam: tests pin this for the precheck)."""
    return shutil.disk_usage(str(path)).free


def _session_root(backend, scenario: str) -> Path:
    """data/<subdir> session root for a scenario.

    Backends may map scenarios to a dedicated subdir (the pluto
    coherence-cal sessions live under data/coherence_cal/, notebook 02's
    layout); everything else stays in data/signature_capture/.
    """
    mapping = getattr(backend, "SESSION_SUBDIR", {})
    return Path("data") / mapping.get(scenario, "signature_capture")


def _scenario_menu() -> list:
    """Union of scenario names across registered backends (the CLI menu).

    A name may exist on several devices (e.g. ``control``); the
    scenario x device resolution after parsing rejects invalid pairs.
    """
    names: set = set()
    for dev in BACKENDS.values():
        names.update(dev.SCENARIOS)
    return sorted(names)


def validate_power(power_mw: float | None) -> None:
    if power_mw is None:
        return
    if power_mw <= 0:
        raise ValueError(f"--power must be > 0 mW, got {power_mw}")


def assemble_entry(parts: dict, ns, session_dir: Path, index: int) -> dict:
    """Assemble the full v2 entry around backend capture parts.

    Front-end-owned fields are built here: the session-scoped id scheme
    ({session}_{scenario}_{index:03d}), the UTC timestamp, the session
    dir, duration, and governance defaults. ``parts`` carries the
    backend fragments: device, protocol, purpose, center frequency,
    sample rate, format, band, channels (+sha256), gain, and extras.
    A ``duration_s`` in ``parts`` (the stream backend's byte-derived
    value) wins over ``ns.duration_s``; the buffered scenarios do not
    set it and keep the requested duration.

    ns attributes read: scenario, duration_s, notes, antenna, label,
    condition, distance_m, environment, los, contributor — plus the
    optional elrs_profile and power.
    """
    entry = {
        "id": f"{session_dir.name}_{ns.scenario}_{int(index):03d}",
        "schema_version": "2.0",
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "device": parts["device"],
        "protocol": parts["protocol"],
        "purpose": parts["purpose"],
        "center_freq_hz": parts["center_freq_hz"],
        "sample_rate_sps": parts["sample_rate_sps"],
        "format": parts["format"],
        "duration_s": float(parts.get("duration_s", ns.duration_s)),
        "channels": parts["channels"],
        "antenna": ns.antenna,
        "operator_notes": ns.notes + parts.get("notes_warn", ""),
        "band": parts["band"],
        "label": ns.label,
        "condition": ns.condition,
        "distance_m": ns.distance_m,            # required-nullable: explicit
        "environment": ns.environment,
        "los": ns.los,                          # required-nullable: explicit
        "contributor": ns.contributor,
        # Governance stays front-end-owned: backends cannot override it.
        "source": "own_capture",
        "consent": "private",
        "site_anonymized": True,
        "gain": parts["gain"],
    }
    if getattr(ns, "elrs_profile", None) is not None:
        entry["elrs_profile"] = ns.elrs_profile
    if getattr(ns, "power", None):
        entry["tx_power_dbm"] = float(10.0 * math.log10(ns.power))
    return entry


def _prune_empty_dirs(session_dir: Path) -> None:
    """Remove now-empty session dirs up to but not including data/."""
    d = session_dir
    while d.name != "data" and d != d.parent:
        try:
            d.rmdir()  # succeeds only when the directory is empty
        except OSError:
            break
        d = d.parent


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="tacet capture",
        description="Bench capture scenarios (RECEIVE ONLY: backends "
                    "record, never transmit).",
    )
    parser.add_argument(
        "scenario", nargs="?", choices=sorted(_scenario_menu()),
        help="capture scenario (see --list)",
    )
    parser.add_argument(
        "--device", default="hackrf", choices=sorted(BACKENDS),
        help="capture device backend (default: hackrf)",
    )
    parser.add_argument(
        "--freq-mhz", type=float, default=None,
        help="center frequency in MHz (required for o4-fixed/control; "
             "default 2440 for elrs-bench, 98.5 for pluto coherence-cal)",
    )
    parser.add_argument(
        "--rate-msps", type=float, default=None,
        help="pluto stream: override the scenario sample rate in Msps "
             "(the device rounds to the nearest realizable AD9361 rate; "
             "range 2.083-61.44)",
    )
    parser.add_argument(
        "--uri", default="ip:192.168.2.1",
        help="Pluto+ URI (default: ip:192.168.2.1)",
    )
    parser.add_argument(
        "--gain-db", type=float, default=None,
        help="Pluto+ RX hardware gain in dB, 0-74.5 (required for pluto)",
    )
    parser.add_argument(
        "--scan-fm", action="store_true",
        help="pluto coherence-cal: scan 88-108 MHz for the strongest FM "
             "carrier before the capture",
    )
    parser.add_argument(
        "--duration-s", type=float, default=None,
        help="capture seconds (default: 5.0; stream: 0 = until Ctrl+C)")
    parser.add_argument(
        "--protocol", default=None,
        choices=["elrs", "dji_o4", "dji_o3", "analog_fpv", "fm_carrier",
                 "dvbt", "noise", "other"],
        help="override the backend's default protocol classification "
             "(manifest v2)")
    parser.add_argument("--lna", type=int, default=32)
    parser.add_argument("--vga", type=int, default=32)
    parser.add_argument(
        "--label",
        choices=["elrs", "dji_o4", "analog_fpv", "background", "interference"],
        help="ML signal class in the recording (required, manifest v2)")
    parser.add_argument(
        "--condition",
        choices=["bench", "flying", "walk", "tx_off"],
        help="experimental condition (required, manifest v2)")
    parser.add_argument(
        "--environment", default="indoor_bench",
        choices=["indoor_bench", "rural", "urban", "open_field"])
    parser.add_argument("--distance-m", type=float, default=None)
    parser.add_argument(
        "--los", action=argparse.BooleanOptionalAction, default=None,
        help="line of sight; omit for null (not meaningful)")
    parser.add_argument(
        "--elrs-profile", default=None,
        help="ELRS packet rate / mode (e.g. D500); expected on ELRS captures")
    parser.add_argument("--contributor", default="juanmicl")
    parser.add_argument(
        "--power", type=float, default=None,
        help="known TX power in mW (elrs-bench only)",
    )
    parser.add_argument("--notes", default="")
    parser.add_argument("--antenna", default="dual-band 2.4/5.8 SMA")
    parser.add_argument(
        "--dwell-s", type=float, default=0.5,
        help="seconds per bin for o4-scan",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="print the argv and manifest entry; touch nothing",
    )
    parser.add_argument(
        "--repo-root", default=None,
        help="repo root anchor (default: nearest ancestor with pyproject.toml)",
    )
    parser.add_argument("--list", action="store_true", help="list scenarios")

    args = parser.parse_args(argv)

    if args.list:
        for dev_name, dev in sorted(BACKENDS.items()):
            print(f"{dev_name}:")
            for scenario, desc in dev.SCENARIOS.items():
                print(f"  {scenario}: {desc}")
        return 0
    if args.scenario is None:
        parser.error("a scenario is required (see --list)")
    # --label/--condition stay required for every real run; they are
    # checked here (not via argparse required=True) so `--list` works.
    missing = [opt for opt, val in (("--label", args.label),
                                    ("--condition", args.condition))
               if val is None]
    if missing:
        parser.error("the following arguments are required: "
                     + ", ".join(missing))

    # Scenario x device resolution: reject unsupported pairs.
    backend = BACKENDS[args.device]
    if args.scenario not in backend.SCENARIOS:
        print(f"error: scenario '{args.scenario}' is not supported by "
              f"device '{args.device}'", file=sys.stderr)
        return 2

    # Duration default: resolved per scenario BEFORE validate (so every
    # backend sees a concrete float). The open-ended stream runs until
    # Ctrl+C (0) unless told otherwise; every other scenario keeps its
    # 5.0 s bench default.
    if args.duration_s is None:
        args.duration_s = 0.0 if args.scenario == "stream" else 5.0

    # Validation first.
    try:
        backend.validate(args)
        validate_power(args.power)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.power is not None and args.scenario != "elrs-bench":
        print("error: --power applies to elrs-bench only", file=sys.stderr)
        return 2
    if not backend.scan_requested(args):
        # Scan scenarios resolve their center from the scan below.
        try:
            args.freq_mhz = backend.build_center_hz(args.scenario, args)
            # Unmapped frequencies must fail BEFORE any hardware run,
            # session directory or dry-run output (zero-orphan invariant).
            band_for_freq_mhz(args.freq_mhz)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    root = Path(manifest_mod._repo_root(args.repo_root))
    os.chdir(root)  # anchor the relative session paths below (any cwd)
    if args.scenario == "elrs-bench" and args.elrs_profile is None:
        print("warning: --elrs-profile not given; log the ELRS packet "
              "rate/mode (e.g. D500) so captures stay comparable",
              file=sys.stderr)
    if args.dry_run:
        if backend.scan_requested(args) and args.freq_mhz is None:
            backend.scan_plan(args)
            return 0
        try:
            freq_mhz = backend.build_center_hz(args.scenario, args)
            band_for_freq_mhz(freq_mhz)  # unmapped freqs fail before output
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        session_dir = (
            _session_root(backend, args.scenario)
            / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
        rel_path = str(session_dir / f"{args.scenario}_000"
                       f"{getattr(backend, 'FILE_EXT', '.cs8')}")
        parts = backend.entry_parts(args, rel_path, sha256="(dry-run)")
        entry = assemble_entry(parts, args, session_dir, 0)
        print(f"repo root: {root}")
        print_plan = getattr(backend, "print_plan", None)
        if print_plan is not None:
            print_plan(args, rel_path)
        else:
            n_samples = int(round(args.duration_s * FS))
            print(" ".join(build_argv(
                int(freq_mhz * 1e6), n_samples, args.lna, args.vga,
                rel_path)))
        print(json.dumps(entry, indent=2))
        return 0

    # Real capture path.
    try:
        backend.check_available()
    except (RuntimeError, ValueError) as exc:
        # RuntimeError: hackrf device tooling missing; ValueError: pluto
        # dependency missing (pyadi extra) — both printed verbatim, rc 2.
        print(exc, file=sys.stderr)
        return 2
    # Disk-headroom estimate: backends source an on-disk byte rate per
    # scenario (pluto: bytes_per_second(scenario) from SCENARIO_CONFIG);
    # without it, fall back to the HackRF cs8 rate.
    bps_fn = getattr(backend, "bytes_per_second", None)
    bytes_per_second = (bps_fn(args.scenario) if bps_fn is not None
                        else BYTES_PER_SAMPLE * FS)
    est_bytes = bytes_per_second * args.duration_s
    free = shutil.disk_usage(str(root)).free
    if free < 2 * est_bytes:
        print(f"insufficient disk: need ~{est_bytes/1e6:.0f} MB, "
              f"free {free/1e6:.0f} MB", file=sys.stderr)
        return 2
    # Stream-only floor (after the estimate check, which is trivially
    # satisfied at duration 0): an open-ended session has no byte
    # estimate, so demand the fixed 10 GiB headroom before starting.
    if args.scenario == "stream":
        stream_free = _disk_free(root)
        if stream_free < MIN_FREE_BYTES:
            print(f"error: insufficient disk for stream (need "
                  f"{MIN_FREE_BYTES / 2**30:g} GiB free, have "
                  f"{stream_free / 2**30:.2f} GiB)", file=sys.stderr)
            return 2
    session_dir = (
        _session_root(backend, args.scenario)
        / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
    try:
        if args.scenario == "stream":
            # Session collision guard: a same-second rerun must never
            # silently merge into an existing (possibly still-live)
            # stream session; exist_ok=False turns the collision into
            # the FileExistsError guard below.
            session_dir.mkdir(parents=True)
        else:
            session_dir.mkdir(parents=True, exist_ok=True)
    except FileExistsError:
        print(f"error: session dir already exists: {session_dir}",
              file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"error: cannot create session dir: {exc}", file=sys.stderr)
        return 2
    try:
        # Generic backend contract: an optional scan() resolves the
        # center for scan scenarios before the capture step.
        scan_fn = getattr(backend, "scan", None)
        if scan_fn is not None and backend.scan_requested(args):
            winner = scan_fn(args, session_dir)
            if winner is None:
                _prune_empty_dirs(session_dir)
                print(f"{args.scenario}: no bin produced a dwell capture",
                      file=sys.stderr)
                return 2
            args.freq_mhz = float(winner)
            # Backend-agnostic defense: a scan winner outside every mapped
            # band must fail BEFORE the capture begins (zero files).
            try:
                band_for_freq_mhz(args.freq_mhz)
            except ValueError as exc:
                _prune_empty_dirs(session_dir)
                print(f"error: {exc}", file=sys.stderr)
                return 2
        parts = backend.capture_once(args, session_dir, 0)
        if parts is None:
            _prune_empty_dirs(session_dir)  # backend removed its files
            return 2
        entry = assemble_entry(parts, args, session_dir, 0)
        try:
            manifest_mod.append_entry(entry)
        except ValueError as exc:
            # Zero-orphan: the manifest rejected the entry (e.g. a
            # duplicate id) AFTER the files were written — remove this
            # capture's full file set (channel files + sidecar) so no
            # orphan data survives, manifest stays byte-unchanged.
            for ch in parts.get("channels", []):
                Path(ch["path"]).unlink(missing_ok=True)
            sidecar = parts.get("sidecar_path")
            if sidecar:
                Path(sidecar).unlink(missing_ok=True)
            _prune_empty_dirs(session_dir)
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(f"captured {parts['channels'][0]['path']} "
              f"({parts['size_bytes']} bytes){parts['notes_warn']}")
    except ValueError as exc:
        # Deliberate backend aborts (e.g. the pluto mono rate guard):
        # house error + exit 2, never a traceback. The backend already
        # removed its files (zero-orphan); prune the empty session dirs.
        _prune_empty_dirs(session_dir)
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        # backends already removed their partial files; prune empty dirs
        _prune_empty_dirs(session_dir)
        print("interrupted", file=sys.stderr)
        return 130
    return 0
