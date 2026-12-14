"""No-hardware self-tests for the Pluto+ capture backend (Task 3).

The FakeAd9361 here exposes ONLY the real pyadi attribute surface and
raises on unknown attribute names: that is the guard against the
notebook-02 silent-no-op bug class, where a typo'd property write on the
real AD9361 object was silently ignored and the configuration never
reached the hardware. Seams under test: ``pluto._set_device_factory``,
``pluto._clock`` (rate guard) and ``pluto._wall_clock`` (stream
heartbeat), each reset in try/finally.
"""

import contextlib
import io
import json
import math
import os
import sys
import tempfile
import time
from datetime import datetime as _real_datetime
from datetime import timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

from tacet.loaders import manifest as manifest_mod
from tacet.nodes import capture
from tacet.nodes.backends import pluto

DUAL_RATE = 2_560_000          # coherence work (notebook-02 layout)
MONO_RATE = 20_000_000         # widest single-RX bench rate
BUF_DUAL = 2_560_000           # ~1 s per rx() at 2.56 Msps
BUF_MONO = 2 ** 20             # ~52 ms per rx() at 20 Msps
TX_MUTE_DB = -89.75


# --- The restricted fake -----------------------------------------------------


class FakeAd9361:
    """pyadi AD9361 fake exposing ONLY the real attribute surface.

    ``__setattr__`` records every accepted write (in order) and RAISES
    on any attribute name the real object does not have — the direct
    guard against the notebook-02 silent-no-op bug class. ``rx()``
    returns whatever the scripted ``rx_fn(sdr)`` produces (single array
    for mono, ``[chA, chB]`` for dual).
    """

    REAL_ATTRS = frozenset({
        "gain_control_mode_chan0", "gain_control_mode_chan1",
        "rx_hardwaregain_chan0", "rx_hardwaregain_chan1",
        "tx_hardwaregain_chan0", "tx_hardwaregain_chan1",
        "rx_enabled_channels", "sample_rate", "rx_rf_bandwidth",
        "rx_lo", "rx_buffer_size",
    })

    DEFAULTS = {
        "gain_control_mode_chan0": "slow_attack",
        "gain_control_mode_chan1": "slow_attack",
        "rx_hardwaregain_chan0": 0.0,
        "rx_hardwaregain_chan1": 0.0,
        "tx_hardwaregain_chan0": 0.0,
        "tx_hardwaregain_chan1": 0.0,
        "rx_enabled_channels": [],
        "sample_rate": 30_720_000,
        "rx_rf_bandwidth": 4_000_000,
        "rx_lo": 2_400_000_000,
        "rx_buffer_size": 1024,
    }

    def __init__(self, rx_fn=None):
        object.__setattr__(self, "_writes", [])
        object.__setattr__(self, "_rx_calls", 0)
        object.__setattr__(self, "_rx_fn", rx_fn)
        object.__setattr__(self, "_rxadc", _FakeRxAdc(self._writes))
        for name, value in self.DEFAULTS.items():
            object.__setattr__(self, name, value)

    def __setattr__(self, name, value):
        if name not in self.REAL_ATTRS:
            raise AttributeError(
                f"FakeAd9361 has no pyadi attribute {name!r} "
                "(notebook-02 silent-no-op guard)")
        object.__setattr__(self, name, value)
        self._writes.append((name, value))

    def rx(self):
        object.__setattr__(self, "_rx_calls", self._rx_calls + 1)
        if self._rx_fn is None:
            raise RuntimeError("no rx() behaviour scripted")
        return self._rx_fn(self)


class _FakeRxAdc:
    """Stand-in for the real ``sdr._rxadc`` kernel-buffer tweak target."""

    def __init__(self, writes):
        self._writes = writes

    def set_kernel_buffers_count(self, n):
        self._writes.append(("_rxadc.set_kernel_buffers_count", n))


def dual_rx_fn(buf=BUF_DUAL, second=None, fail_on_call=None, fail_exc=None):
    """Script dual ``rx()``: [chA, chB] arrays; optional failure injection."""
    def rx_fn(sdr):
        if fail_on_call is not None and sdr._rx_calls == fail_on_call:
            raise fail_exc
        z = np.zeros(buf, dtype=np.complex64)
        return [z, z.copy() if second is None else second]
    return rx_fn


def mono_rx_fn(buf=BUF_MONO, short=None, fail_on_call=None, fail_exc=None):
    """Script mono ``rx()``: one array; optional short reads / failures."""
    n = short if short is not None else buf
    def rx_fn(sdr):
        if fail_on_call is not None and sdr._rx_calls == fail_on_call:
            raise fail_exc
        return np.zeros(n, dtype=np.complex64)
    return rx_fn


# --- Seams and scaffolding ---------------------------------------------------


def scripted_clock(values):
    """Clock seam returning the scripted values in order."""
    it = iter(values)
    return lambda: next(it)


def window_clock(windows, t0=0.0):
    """Clock script emitting two calls per timed rx(): (before, after)."""
    vals = []
    t = t0
    for w in windows:
        vals.extend([t, t + w])
        t += w
    return scripted_clock(vals)


def _repo_schema() -> str:
    """Manifest schema text from the real repo root (src-layout parents)."""
    return Path(capture.__file__).resolve().parents[3].joinpath(
        "manifest.schema.json").read_text(encoding="utf-8")


def _fixed_datetime(stamp):
    """Drop-in datetime class whose now() is pinned to a UTC stamp."""
    dt = _real_datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(
        tzinfo=timezone.utc)
    class _Fixed(_real_datetime):
        @classmethod
        def now(cls, tz=None):
            return dt if tz is None else dt.astimezone(tz)
    return _Fixed


@contextlib.contextmanager
def _pluto_ctx(rx_fn=None, clock=None, stamp=None):
    """Fake repo root + pluto seams (factory, clock, check_available).

    Mirrors test_capture._fake_repo_ctx for the pluto backend; every seam
    is reset in the finally block.
    """
    old_cwd = os.getcwd()
    with tempfile.TemporaryDirectory() as tmp:
        os.chdir(tmp)
        try:
            (Path(tmp) / "pyproject.toml").write_text("", encoding="utf-8")
            (Path(tmp) / "manifest.schema.json").write_text(
                _repo_schema(), encoding="utf-8")
            made = []

            def factory(uri):
                sdr = FakeAd9361(rx_fn=rx_fn)
                made.append(sdr)
                return sdr

            pluto._set_device_factory(factory)
            saved_clock = pluto._clock
            if clock is not None:
                pluto._clock = clock
            saved_dt = capture.datetime
            if stamp is not None:
                capture.datetime = _fixed_datetime(stamp)
            with mock.patch.object(pluto, "check_available", lambda: None):
                yield SimpleNamespace(tmp=Path(tmp), made=made)
        finally:
            pluto._set_device_factory(None)
            pluto._clock = saved_clock
            capture.datetime = saved_dt
            os.chdir(old_cwd)


COHERENCE_ARGS = ["coherence-cal", "--device", "pluto", "--gain-db", "40",
                  "--label", "interference", "--condition", "bench"]


def _run_main(argv):
    """Run capture.main with stdio captured; return (rc, out, err)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = capture.main(argv)
    return rc, out.getvalue(), err.getvalue()


def _hostile_channel():
    """A channel buffer that deterministically fails the cs16 conversion."""
    return np.array([None], dtype=object)


def _stream_stats(n):
    import hashlib
    return {"bytes": [0] * n,
            "hashers": [hashlib.sha256() for _ in range(n)],
            "error": None, "items": 0}


# --- 1. The notebook-02 guard ------------------------------------------------


def test_fake_rejects_unknown_attributes():
    sdr = FakeAd9361()
    try:
        sdr.does_not_exist = 1
        raise AssertionError("unknown attribute write must raise")
    except AttributeError as exc:
        assert "does_not_exist" in str(exc)


# --- 2. Pinned pyadi write order ----------------------------------------------


def test_open_pluto_write_order():
    pluto._set_device_factory(lambda uri: FakeAd9361())
    try:
        sdr = pluto.open_pluto("ip:fake", 98.5e6, 40.0, DUAL_RATE, dual=True)
        writes = list(sdr._writes)
        # TX muted FIRST, both channels, at -89.75 (receive-only invariant).
        assert writes[0] == ("tx_hardwaregain_chan0", TX_MUTE_DB)
        assert writes[1] == ("tx_hardwaregain_chan1", TX_MUTE_DB)
        # sample_rate directly after the mutes...
        assert writes[2] == ("sample_rate", DUAL_RATE)
        names = [n for n, _ in writes]

        def idx(name):
            return names.index(name)

        # ...then the pinned global -> rx chain order.
        assert idx("rx_rf_bandwidth") < idx("rx_lo")
        assert (idx("rx_lo")
                < idx("gain_control_mode_chan0")
                < idx("rx_hardwaregain_chan0"))
        assert (idx("gain_control_mode_chan1")
                < idx("rx_hardwaregain_chan1")
                < idx("rx_enabled_channels")
                < idx("rx_buffer_size")
                < idx("_rxadc.set_kernel_buffers_count"))
        assert writes[-1][0] == "_rxadc.set_kernel_buffers_count"
        # Dual: both RX channels enabled; ~1 s per rx() at 2.56 Msps.
        assert sdr.rx_enabled_channels == [0, 1]
        assert sdr.rx_buffer_size == BUF_DUAL
        assert sdr.gain_control_mode_chan0 == "manual"
        assert sdr.rx_hardwaregain_chan0 == 40.0
        # Never anything TX beyond the two mutes (no tx buffers, no tx()).
        tx_writes = [n for n, _ in writes if "tx" in n]
        assert tx_writes == ["tx_hardwaregain_chan0", "tx_hardwaregain_chan1"]

        mono = pluto.open_pluto("ip:fake", 5.8e9, 30.0, MONO_RATE, dual=False)
        assert mono.rx_enabled_channels == [0]
        assert mono.rx_buffer_size == BUF_MONO
    finally:
        pluto._set_device_factory(None)


# --- 3. Validator envelope ----------------------------------------------------


def make_ns(freq_mhz=5800.0, duration_s=1.0, gain_db=30.0,
            scenario="o4-capture", uri="ip:fake", notes="",
            rate_msps=None):
    return SimpleNamespace(freq_mhz=freq_mhz, duration_s=duration_s,
                           gain_db=gain_db, lna=32, vga=32,
                           scenario=scenario, scan_fm=False,
                           uri=uri, notes=notes, rate_msps=rate_msps)


def test_validate_envelope_pluto():
    pluto.validate(make_ns(98.5, 5.0, 40.0))       # FM coherence carrier: pass
    pluto.validate(make_ns(87.5, 5.0, 40.0))       # lower FM edge: pass
    for bad in [make_ns(69.0, 5.0, 40.0), make_ns(6001.0, 5.0, 40.0)]:
        try:
            pluto.validate(bad)
            raise AssertionError(f"must reject freq {bad.freq_mhz}")
        except ValueError:
            pass
    # Duration caps are per scenario and RAM-bound: pyadi rx() delivers
    # complex128 (16 B/sample) and capture_once accumulates all buffers
    # before one concatenate (~2x peak). The 20 Msps mono o4-capture
    # caps at 15 s, the 2.56 Msps dual scenarios at 120 s.
    pluto.validate(make_ns(98.5, 120.0, 40.0, scenario="coherence-cal"))
    pluto.validate(make_ns(5800, 15.0, 40.0))   # o4-capture at its cap: pass
    for bad in [make_ns(98.5, 120.5, 40.0, scenario="coherence-cal"),
                make_ns(5800, 15.5, 40.0)]:
        try:
            pluto.validate(bad)
            raise AssertionError(f"must reject duration {bad.duration_s} "
                                 f"for {bad.scenario}")
        except ValueError:
            pass
    for bad in [make_ns(98.5, 5.0, -1.0), make_ns(98.5, 5.0, 74.6)]:
        try:
            pluto.validate(bad)
            raise AssertionError(f"must reject gain {bad.gain_db}")
        except ValueError:
            pass
    pluto.validate(make_ns(98.5, 5.0, 0.0))        # 0 dB: pass
    pluto.validate(make_ns(98.5, 5.0, 74.5))       # 74.5 dB: pass (no steps)


# --- 3b. stream scenario: uncapped duration envelope + IQ conversion ----------


def test_validate_stream_duration_zero_and_uncapped():
    ns = make_ns(scenario="stream", duration_s=0.0)
    pluto.validate(ns)                                # must not raise
    pluto.validate(make_ns(scenario="stream", duration_s=600.0))


def test_validate_stream_rejects_negative():
    try:
        pluto.validate(make_ns(scenario="stream", duration_s=-1.0))
        raise AssertionError("expected ValueError for a negative duration")
    except ValueError as exc:
        assert "0 or more" in str(exc)


def test_validate_o4_capture_still_capped():
    try:
        pluto.validate(make_ns(scenario="o4-capture", duration_s=16.0))
        raise AssertionError("expected ValueError above the o4-capture cap")
    except ValueError as exc:
        assert "1-15" in str(exc)


# --- 3d. stream --rate-msps override --------------------------------------------


def test_validate_stream_rate_msps():
    # 5.0 Msps sits inside the AD9361 realizable range: pass.
    pluto.validate(make_ns(scenario="stream", duration_s=1.0,
                           rate_msps=5.0))
    for bad in (1.0, 100.0):
        try:
            pluto.validate(make_ns(scenario="stream", duration_s=1.0,
                                   rate_msps=bad))
            raise AssertionError(f"must reject --rate-msps {bad}")
        except ValueError as exc:
            assert "2.083-61.44" in str(exc)
    # The override is stream-only by design.
    try:
        pluto.validate(make_ns(scenario="o4-capture", duration_s=1.0,
                               rate_msps=5.0))
        raise AssertionError("must reject --rate-msps off stream")
    except ValueError as exc:
        assert "applies to stream only" in str(exc)


def test_effective_rate_override_and_default():
    # No override: the scenario default; 2.5 Msps: rounded to an int sps.
    assert pluto.effective_rate(make_ns(scenario="stream")) == 20_000_000
    assert pluto.effective_rate(
        make_ns(scenario="stream", rate_msps=2.5)) == 2_500_000


def test_to_iq_bytes_matches_write_cs16():
    with tempfile.TemporaryDirectory() as tmp:
        z = np.array([1e5 - 2e5j, -40000 + 40000j], dtype=np.complex64)
        p = Path(tmp) / "ref.cs16"
        pluto._write_cs16(p, z)
        assert pluto._to_iq_bytes(z) == p.read_bytes()


# --- 3c. Streaming writer thread -----------------------------------------------


def test_stream_writer_writes_and_hashes():
    with tempfile.TemporaryDirectory() as tmp:
        import hashlib, queue, threading
        p = Path(tmp) / "s_000.cs16"
        q, ev = queue.Queue(), threading.Event()
        stats = _stream_stats(1)
        t = threading.Thread(target=pluto._stream_writer, args=(q, [p], stats, ev))
        t.start()
        data = b"\x01\x02\x03\x04"
        q.put(data); q.put(None); t.join(timeout=5)
        assert p.read_bytes() == data
        assert stats["bytes"] == [4] and stats["items"] == 1
        assert stats["hashers"][0].hexdigest() == hashlib.sha256(data).hexdigest()


def test_stream_writer_dual_tuple_one_item_two_channels():
    with tempfile.TemporaryDirectory() as tmp:
        import queue, threading
        p1, p2 = Path(tmp) / "a.cs16", Path(tmp) / "b.cs16"
        q, ev = queue.Queue(), threading.Event()
        stats = _stream_stats(2)
        t = threading.Thread(target=pluto._stream_writer, args=(q, [p1, p2], stats, ev))
        t.start()
        q.put((b"\x01\x01", b"\x02\x02")); q.put(None); t.join(timeout=5)
        assert p1.read_bytes() == b"\x01\x01" and p2.read_bytes() == b"\x02\x02"
        assert stats["bytes"] == [2, 2] and stats["items"] == 1


def test_stream_writer_enospc_sets_stop_event():
    with tempfile.TemporaryDirectory() as tmp:
        import errno, os, queue, threading
        class BoomFile:
            def write(self, data): raise OSError(errno.ENOSPC, "no space")
            def close(self): pass
        q, ev = queue.Queue(), threading.Event()
        stats = _stream_stats(1)
        old = pluto._opener
        pluto._opener = lambda path, mode: BoomFile()
        try:
            t = threading.Thread(target=pluto._stream_writer,
                                 args=(q, [Path(tmp) / "x.cs16"], stats, ev))
            t.start()
            q.put(b"data"); t.join(timeout=5)
        finally:
            pluto._opener = old
        assert ev.is_set()
        assert isinstance(stats["error"], OSError)


def test_stream_writer_close_failure_never_raises():
    with tempfile.TemporaryDirectory() as tmp:
        # A close()-time flush failure (real ENOSPC class: buffered writes
        # succeed, close re-flushes and re-raises) must not escape the
        # writer: error recorded, stop_event set, no traceback on stderr.
        import errno, queue, threading
        class CloseBoom:
            def write(self, data): pass
            def close(self): raise OSError(errno.ENOSPC, "no space on close")
        q, ev = queue.Queue(), threading.Event()
        stats = _stream_stats(1)
        old = pluto._opener
        pluto._opener = lambda path, mode: CloseBoom()
        err = io.StringIO()
        try:
            t = threading.Thread(target=pluto._stream_writer,
                                 args=(q, [Path(tmp) / "x.cs16"], stats, ev))
            t.start()
            q.put(b"data"); q.put(None)
            with contextlib.redirect_stderr(err):
                t.join(timeout=5)
        finally:
            pluto._opener = old
        assert not t.is_alive()
        assert "Traceback" not in err.getvalue()   # nothing escaped the writer
        assert isinstance(stats["error"], OSError)
        assert ev.is_set()


def test_stream_writer_mid_open_failure_closes_opened():
    with tempfile.TemporaryDirectory() as tmp:
        # If the second channel open fails, the FIRST already-opened file
        # must still be closed by the finally block (no fd leak), with the
        # error recorded and the producer told to stop.
        import errno, queue, threading
        opened, closed = [], []
        class Fake:
            def write(self, data): pass
            def close(self): closed.append("closed")
        def opener(path, mode):
            if len(opened) == 1:
                raise OSError(errno.ENOSPC, "no space on second open")
            opened.append(Fake())
            return opened[-1]
        q, ev = queue.Queue(), threading.Event()
        stats = _stream_stats(2)
        old = pluto._opener
        pluto._opener = opener
        try:
            t = threading.Thread(target=pluto._stream_writer,
                                 args=(q, [Path(tmp) / "a.cs16",
                                           Path(tmp) / "b.cs16"], stats, ev))
            t.start()
            q.put(b"data"); t.join(timeout=5)
        finally:
            pluto._opener = old
        assert closed == ["closed"]        # the first open survived as a close
        assert isinstance(stats["error"], OSError)
        assert ev.is_set()
        assert stats["items"] == 0


# --- 4. Entry schema round-trip through the REAL front-end ---------------------


def test_coherence_entry_schema_round_trip():
    ns = SimpleNamespace(
        scenario="coherence-cal", freq_mhz=98.5, duration_s=1.0,
        gain_db=40.0, uri="ip:fake", notes="", antenna="ANT500",
        label="interference", condition="bench", distance_m=None,
        environment="indoor_bench", los=None, contributor="juanmicl",
        elrs_profile=None, power=None)
    with _pluto_ctx(rx_fn=dual_rx_fn()):
        session_dir = Path("data/coherence_cal/S")
        parts = pluto.capture_once(ns, session_dir, 0)
        assert parts is not None
        entry = capture.assemble_entry(parts, ns, session_dir, 0)
        manifest_mod.validate_entry(entry)     # must pass the v2 schema
        assert entry["device"] == "pluto_plus"
        assert entry["format"] == "cs16"
        assert entry["protocol"] == "fm_carrier"
        assert entry["purpose"] == "coherence_cal"
        assert entry["band"] == "VHF FM broadcast"
        assert entry["gain"] == {"mode": "manual", "rx1_db": 40.0,
                                 "rx2_db": 40.0}
        assert len(entry["channels"]) == 2
        for ch in entry["channels"]:
            assert len(ch["sha256"]) == 64     # real sha256 of a real file
        assert "rf_chain" in entry["operator_notes"]


# --- 5. Zero-orphan: the FULL file set dies on every failure leg ---------------


def test_zero_orphan_file_set():
    # Leg (a): the second channel write raises (chA already on disk).
    with _pluto_ctx(rx_fn=dual_rx_fn(second=_hostile_channel())):
        rc, out, err = _run_main(COHERENCE_ARGS + ["--duration-s", "1"])
        assert rc == 2
        assert list(Path("data").rglob("*")) == []      # no channel files
        assert not Path("manifest.json").exists()

    # Leg (b): KeyboardInterrupt injected between buffers.
    with _pluto_ctx(rx_fn=dual_rx_fn(fail_on_call=3,
                                     fail_exc=KeyboardInterrupt())):
        rc, out, err = _run_main(COHERENCE_ARGS + ["--duration-s", "1"])
        assert rc == 130
        assert "interrupted" in err
        assert list(Path("data").rglob("*")) == []
        assert not Path("manifest.json").exists()

    # Leg (c): append_entry fails AFTER both files were written
    # (pre-seeded duplicate id): files removed, manifest byte-unchanged.
    stamp = "20261010T120000Z"
    with _pluto_ctx(rx_fn=dual_rx_fn(), stamp=stamp):
        Path("manifest.json").write_text(json.dumps({
            "schema_version": "2.0",
            "recordings": [{"id": f"{stamp}_coherence-cal_000"}],
        }), encoding="utf-8")
        before = Path("manifest.json").read_bytes()
        rc, out, err = _run_main(COHERENCE_ARGS + ["--duration-s", "1"])
        assert rc == 2
        assert "duplicate recording id" in err
        assert Path("manifest.json").read_bytes() == before
        assert list(Path("data").rglob("*")) == []      # files + sidecar gone


# --- 6/7/8. The rate guard ------------------------------------------------------


def test_rate_guard_discards_first_buffer():
    # First measured window pathologically slow, next 3 at exactly 100%:
    # the capture must PROCEED and the sidecar must record the true rate.
    fine = BUF_MONO / MONO_RATE
    ns = SimpleNamespace(scenario="o4-capture", freq_mhz=5800,
                         duration_s=0.2, gain_db=30.0, uri="ip:fake",
                         notes="")
    with _pluto_ctx(rx_fn=mono_rx_fn(),
                    clock=window_clock([50.0, fine, fine, fine])) as ctx:
        parts = pluto.capture_once(ns, Path("data/signature_capture/S"), 0)
        assert parts is not None
        assert parts["notes_warn"] == ""
        sidecar = json.loads(Path(parts["sidecar_path"]).read_text())
        assert abs(sidecar["achieved_rate_sps"] - MONO_RATE) / MONO_RATE < 0.01
        assert ctx.made[0]._rx_calls == 1 + 4    # warm-up discard + 4 reads


def test_mono_rate_shortfall_aborts_zero_orphan():
    # Consistent 50% delivery on a mono scenario: ValueError, no files.
    slow = BUF_MONO / (0.5 * MONO_RATE)
    ns = SimpleNamespace(scenario="o4-capture", freq_mhz=5800,
                         duration_s=0.2, gain_db=30.0, uri="ip:fake",
                         notes="")
    with _pluto_ctx(rx_fn=mono_rx_fn(), clock=window_clock([slow] * 4)):
        session_dir = Path("data/signature_capture/S")
        try:
            pluto.capture_once(ns, session_dir, 0)
            raise AssertionError("expected the rate guard to abort")
        except ValueError as exc:
            assert "rate guard" in str(exc)
        assert list(Path("data").rglob("*")) == []
        assert not Path("manifest.json").exists()


def test_mono_rate_shortfall_clean_error_through_main():
    # The deliberate rate-guard ValueError must surface as the house
    # `error: ...` + rc 2 through capture.main — never a traceback.
    slow = BUF_MONO / (0.5 * MONO_RATE)
    n_reads = max(4, math.ceil(MONO_RATE * 1.0 / BUF_MONO))  # duration 1 s
    with _pluto_ctx(rx_fn=mono_rx_fn(),
                    clock=window_clock([slow] * n_reads)):
        rc, out, err = _run_main(
            ["o4-capture", "--device", "pluto", "--freq-mhz", "5800",
             "--gain-db", "30", "--label", "dji_o4",
             "--condition", "bench", "--duration-s", "1"])
        assert rc == 2
        assert "error:" in err
        assert "rate guard" in err
        assert "Traceback" not in err
        assert list(Path("data").rglob("*")) == []
        assert not Path("manifest.json").exists()


def test_dual_rate_shortfall_warns_not_aborts():
    # Dual at 80%: capture completes; the sidecar records the achieved
    # rate and a rate warning lands in operator_notes.
    slow = BUF_DUAL / (0.8 * DUAL_RATE)
    with _pluto_ctx(rx_fn=dual_rx_fn(), clock=window_clock([slow] * 4)):
        rc, out, err = _run_main(COHERENCE_ARGS + ["--duration-s", "1"])
        assert rc == 0
        doc = json.loads(Path("manifest.json").read_text(encoding="utf-8"))
        entry = doc["recordings"][0]
        assert "rate warning" in entry["operator_notes"]
        assert len(entry["channels"]) == 2
        sidecar_path = Path("data/coherence_cal")
        sidecars = list(sidecar_path.rglob("*.json"))
        assert len(sidecars) == 1
        sidecar = json.loads(sidecars[0].read_text())
        assert sidecar["requested_rate_sps"] == DUAL_RATE
        assert sidecar["achieved_rate_sps"] < DUAL_RATE


# --- 9. FM scan with a leading transient per bin --------------------------------


def test_scan_fm_picks_strongest():
    # The scan range must stop short of 108 MHz (band map is exclusive
    # there): a 108.0 winner would raise inside entry_parts AFTER the
    # files were written.
    bins = pluto.fm_scan_bins()
    assert bins[0] == 88.0 and bins[-1] < 108.0
    # Scripted steady powers with the LARGEST transient parked on a
    # NON-winner bin: without the 0.1 s settle discard the transient bin
    # (98.0) flips the winner and this test FAILS; with it, the steady
    # winner (98.2) must come through.
    powers = {98.0: 4.0, 98.2: 9.0, 98.4: 1.0}      # steady winner: 98.2
    transients = {98.0: 1e6, 98.2: 1.0, 98.4: 1.0}  # peak transient: 98.0
    settle = int(0.1 * DUAL_RATE)

    def rx_fn(sdr):
        mhz = round(sdr.rx_lo / 1e6, 6)
        z = np.zeros(BUF_DUAL, dtype=np.complex64)
        z[:settle] = transients[mhz] * (1 + 1j)     # leading transient
        z[settle:] = math.sqrt(powers[mhz]) * (1 + 0j)
        return [z, z.copy()]

    with _pluto_ctx(rx_fn=rx_fn) as ctx:
        with mock.patch.object(pluto, "fm_scan_bins",
                               lambda: [98.0, 98.2, 98.4]):
            rc, out, err = _run_main(COHERENCE_ARGS + [
                "--scan-fm", "--duration-s", "1"])
        assert rc == 0
        doc = json.loads(Path("manifest.json").read_text(encoding="utf-8"))
        entry = doc["recordings"][0]
        assert entry["center_freq_hz"] == 98.2e6    # steady winner...
        assert entry["band"] == "VHF FM broadcast"
        # ...and the winner became rx_lo on the capture device (the last
        # fake the factory built is the capture-phase device).
        last = ctx.made[-1]
        lo_writes = [v for n, v in last._writes if n == "rx_lo"]
        assert lo_writes[-1] == 98_200_000
        # No scan dwell artifacts: only the two channel files + sidecar.
        files = sorted(p.name for p in Path("data").rglob("*") if p.is_file())
        assert files == ["coherence-cal_000.json",
                         "coherence-cal_000_ch1.cs16",
                         "coherence-cal_000_ch2.cs16"]


# --- 10. check_available hint ----------------------------------------------------


def test_check_available_hint():
    saved = sys.modules.get("adi")
    sys.modules["adi"] = None
    try:
        try:
            pluto.check_available()
            raise AssertionError("expected ValueError without pyadi")
        except ValueError as exc:
            assert "uv sync --extra acquisition" in str(exc)
    finally:
        if saved is None:
            sys.modules.pop("adi", None)
        else:
            sys.modules["adi"] = saved


# --- 11. Dry-run: config preview, no device, no files ----------------------------


def test_dry_run_output():
    def boom(uri):
        raise AssertionError("device must not be opened in dry-run")

    pluto._set_device_factory(boom)
    try:
        with _fake_repo_only():
            before = sorted(str(p) for p in Path(".").rglob("*"))
            rc, out, err = _run_main(
                COHERENCE_ARGS + ["--dry-run", "--duration-s", "5"])
            assert rc == 0
            after = sorted(str(p) for p in Path(".").rglob("*"))
            assert before == after                 # nothing created
            assert '"sha256": "(dry-run)"' in out
            assert "ip:192.168.2.1" in out         # config shown
            assert "coherence_cal" in out          # session root shown
            rc, out, err = _run_main(
                ["o4-capture", "--device", "pluto", "--freq-mhz", "5800",
                 "--gain-db", "30", "--label", "dji_o4", "--condition",
                 "bench", "--dry-run"])
            assert rc == 0
            assert '"sha256": "(dry-run)"' in out
    finally:
        pluto._set_device_factory(None)


@contextlib.contextmanager
def _fake_repo_only():
    """Chdir into a fake repo root (pyproject + schema), no device seams."""
    old_cwd = os.getcwd()
    with tempfile.TemporaryDirectory() as tmp:
        os.chdir(tmp)
        try:
            (Path(tmp) / "pyproject.toml").write_text("", encoding="utf-8")
            (Path(tmp) / "manifest.schema.json").write_text(
                _repo_schema(), encoding="utf-8")
            yield
        finally:
            os.chdir(old_cwd)


# --- 12. Dual vs mono channel counts ---------------------------------------------


def test_dual_vs_mono_channel_counts():
    dual_ns = SimpleNamespace(scenario="coherence-cal", freq_mhz=98.5,
                              duration_s=1.0, gain_db=40.0, uri="ip:fake",
                              notes="")
    with _pluto_ctx(rx_fn=dual_rx_fn()):
        parts = pluto.capture_once(dual_ns, Path("data/coherence_cal/S"), 0)
        assert len(parts["channels"]) == 2
        for ch in parts["channels"]:
            assert Path(ch["path"]).stat().st_size == DUAL_RATE * 4

    mono_ns = SimpleNamespace(scenario="o4-capture", freq_mhz=5800,
                              duration_s=0.25, gain_db=30.0, uri="ip:fake",
                              notes="")
    with _pluto_ctx(rx_fn=mono_rx_fn()):
        parts = pluto.capture_once(mono_ns, Path("data/signature_capture/S"),
                                   0)
        assert len(parts["channels"]) == 1
        assert Path(parts["channels"][0]["path"]).stat().st_size == 5_000_000 * 4


# --- 13. Byte-count warning path --------------------------------------------------


def test_byte_count_warning_path():
    # The fake delivers half-size buffers: fewer samples than requested,
    # the mismatch is noted and the capture is KEPT.
    with _pluto_ctx(rx_fn=mono_rx_fn(short=BUF_MONO // 2)):
        rc, out, err = _run_main(
            ["control", "--device", "pluto", "--freq-mhz", "2440",
             "--gain-db", "30", "--label", "background",
             "--condition", "tx_off", "--duration-s", "1"])
        assert rc == 0
        doc = json.loads(Path("manifest.json").read_text(encoding="utf-8"))
        entry = doc["recordings"][0]
        assert "byte-count" in entry["operator_notes"]
        files = list(Path("data").rglob("*.cs16"))
        assert len(files) == 1                       # capture kept


def test_post_write_failure_cleans_file_set():
    # A failure in the post-write assembly (sidecar write here) after
    # the channel files are on disk must still remove the FULL file set:
    # files gone, no manifest entry, the error surfaces.
    def boom(*args, **kwargs):
        raise OSError("disk full while writing the sidecar")

    dual_ns = SimpleNamespace(
        scenario="coherence-cal", freq_mhz=98.5, duration_s=1.0,
        gain_db=40.0, uri="ip:fake", notes="", antenna="ANT500",
        label="interference", condition="bench", distance_m=None,
        environment="indoor_bench", los=None, contributor="juanmicl",
        elrs_profile=None, power=None)
    with _pluto_ctx(rx_fn=dual_rx_fn()):
        with mock.patch.object(pluto, "_write_sidecar", boom):
            try:
                pluto.capture_once(dual_ns, Path("data/coherence_cal/S"), 0)
                raise AssertionError("expected the sidecar failure")
            except OSError as exc:
                assert "sidecar" in str(exc)
        assert [p for p in Path("data").rglob("*") if p.is_file()] == []
        # the empty session dirs stay: dir pruning is front-end-owned
        assert not Path("manifest.json").exists()


# --- 14. Stream capture: producer loop, early rate guard, zero-orphan ----------


def _raising_opener(path, mode):
    """Opener seam that fails at OPEN with ENOSPC (disk full at start)."""
    import errno
    raise OSError(errno.ENOSPC, "no space left on device")


def test_stream_target_stop_full_path():
    # duration 1.0 s -> target 20e6 samples -> ceil(20e6 / 2**20) = 20 reads.
    # rx() is paced (50 ms per buffer) so the fake producer is slower than
    # the real writer thread (sha256 + 4 MiB write per buffer): the queue
    # never fills and drops == 0 is deterministic instead of a race
    # against this host's disk/hash throughput.
    def paced_rx_fn(sdr):
        time.sleep(0.05)
        return np.zeros(BUF_MONO, dtype=np.complex64)

    ns = make_ns(scenario="stream", freq_mhz=5196.0, duration_s=1.0)
    with _pluto_ctx(rx_fn=paced_rx_fn):
        session = Path("data/signature_capture/20261010T000000Z")
        session.mkdir(parents=True)
        parts = pluto.capture_once(ns, session, 0)
        assert parts is not None
        base = session / "stream_000.cs16"
        assert base.exists()
        assert parts["duration_s"] > 0.9          # byte-derived, ~1.0
        import hashlib
        assert parts["channels"][0]["sha256"] == \
            hashlib.sha256(base.read_bytes()).hexdigest()
        side = json.loads((session / "stream_000.json").read_text())
        assert side["stop_reason"] == "target"
        assert side["drops"] == 0 and side["requested_duration_s"] == 1.0
        assert side["duration_s"] == parts["duration_s"]


def test_stream_reduced_rate_full_path():
    # --rate-msps 2.5: target = 2.5e6 samples -> ceil(2.5e6 / 2**20) = 3
    # buffers. The device open must see sample_rate 2_500_000, and the
    # entry/sidecar must record the override (not the 20 Msps scenario
    # default). Real clock: the sub-ms rx() windows give ratio >> 0.9,
    # so the early rate guard stays out of the way.
    ns = make_ns(scenario="stream", freq_mhz=5196.0, duration_s=1.0,
                 rate_msps=2.5)
    with _pluto_ctx(rx_fn=mono_rx_fn()) as ctx:
        session = Path("data/signature_capture/20261010T000013Z")
        session.mkdir(parents=True)
        parts = pluto.capture_once(ns, session, 0)
        assert parts is not None
        assert parts["sample_rate_sps"] == 2_500_000.0
        assert ("sample_rate", 2_500_000) in ctx.made[0]._writes
        base = session / "stream_000.cs16"
        assert base.exists()
        assert base.stat().st_size == 4 * 3 * BUF_MONO   # stop at 3 buffers
        side = json.loads((session / "stream_000.json").read_text())
        assert side["requested_rate_sps"] == 2_500_000.0
        assert side["stop_reason"] == "target"


def test_stream_early_rate_guard_zero_orphan():
    # scripted clock: consecutive calls 0.2 s apart -> each rx() window
    # is 0.2 s -> achieved = 2**20 / 0.2 = 5.24 Msps -> ratio 0.26 < 0.90
    seq = iter([0.0, 0.2, 0.4, 0.6, 0.8, 1.0, 1.2, 1.4, 1.6, 1.8, 2.0])
    ns = make_ns(scenario="stream", freq_mhz=5196.0, duration_s=5.0)
    # 11 scripted values cover every consumer: the producer's wall-clock
    # reads (start + one per return) plus 2 per timed rx() window.
    with _pluto_ctx(rx_fn=mono_rx_fn(), clock=lambda: next(seq)):
        session = Path("data/signature_capture/20261010T000001Z")
        session.mkdir(parents=True)
        try:
            pluto.capture_once(ns, session, 0)
            raise AssertionError("expected the rate guard to abort")
        except ValueError as exc:
            assert "rate guard" in str(exc)
        assert not (session / "stream_000.cs16").exists()
        assert not (session / "stream_000.json").exists()


def test_stream_enospc_first_write_discards():
    # opener raises OSError(ENOSPC) at open -> zero bytes -> None
    ns = make_ns(scenario="stream", freq_mhz=5196.0, duration_s=1.0)
    with _pluto_ctx(rx_fn=mono_rx_fn()):
        session = Path("data/signature_capture/20261010T000002Z")
        session.mkdir(parents=True)
        old = pluto._opener
        pluto._opener = _raising_opener
        try:
            assert pluto.capture_once(ns, session, 0) is None
        finally:
            pluto._opener = old
        assert not (session / "stream_000.cs16").exists()


# --- 15. Stream failure taxonomy: interrupt / rx error / disk-full / drops ----


def test_stream_interrupt_keeps_partial():
    # duration 0 = "until Ctrl+C": the producer must NOT stop on its own
    # (target 0 never trips the sample-count stop), so the KeyboardInterrupt
    # injected at rx() call 3 is the stop. Call arithmetic: call 1 is the
    # discarded warm-up, call 2 is the first streamed buffer, call 3 raises.
    # An interrupt is a NORMAL end for a duration-0 stream: the partial is
    # KEPT, with no "[stream partial: ...]" label.
    ns = make_ns(scenario="stream", freq_mhz=5196.0, duration_s=0.0)
    with _pluto_ctx(rx_fn=mono_rx_fn(fail_on_call=3,
                                     fail_exc=KeyboardInterrupt())):
        session = Path("data/signature_capture/20261010T000003Z")
        session.mkdir(parents=True)
        parts = pluto.capture_once(ns, session, 0)
        assert parts is not None
        base = session / "stream_000.cs16"
        assert base.exists()
        assert base.stat().st_size == 4 * BUF_MONO     # one streamed buffer
        side = json.loads((session / "stream_000.json").read_text())
        assert side["stop_reason"] == "interrupt"
        assert side["duration_s"] > 0
        assert side["duration_s"] == parts["duration_s"]
        assert side["requested_duration_s"] == 0.0
        assert side["drops"] == 0
        assert parts["notes_warn"] == ""   # kept, no partial label


def test_stream_rx_error_keeps_partial():
    # call 1 = discarded warm-up; call 2 = first streamed buffer (hits
    # disk); call 3 = rx() raises RuntimeError -> "rx_error". Bytes already
    # on disk make it a KEPT partial. The zero-byte leg (failure on the
    # very first producer read, call 2 overall) pins the boundary: no data
    # -> the FULL file set is discarded and capture_once returns None.
    ns = make_ns(scenario="stream", freq_mhz=5196.0, duration_s=0.0)
    with _pluto_ctx(rx_fn=mono_rx_fn(fail_on_call=3,
                                     fail_exc=RuntimeError("link died"))):
        session = Path("data/signature_capture/20261010T000004Z")
        session.mkdir(parents=True)
        parts = pluto.capture_once(ns, session, 0)
        assert parts is not None
        base = session / "stream_000.cs16"
        assert base.exists()
        assert base.stat().st_size == 4 * BUF_MONO
        side = json.loads((session / "stream_000.json").read_text())
        assert side["stop_reason"] == "rx_error"
        assert "stream partial: rx_error" in parts["notes_warn"]

    ns = make_ns(scenario="stream", freq_mhz=5196.0, duration_s=0.0)
    with _pluto_ctx(rx_fn=mono_rx_fn(fail_on_call=2,
                                     fail_exc=RuntimeError("link died"))):
        session = Path("data/signature_capture/20261010T000005Z")
        session.mkdir(parents=True)
        assert pluto.capture_once(ns, session, 0) is None
        assert not (session / "stream_000.cs16").exists()
        assert not (session / "stream_000.json").exists()


def test_stream_enospc_midstream_keeps_partial():
    # The writer's file accepts exactly 2 write() calls then raises
    # ENOSPC; the first two writes are forwarded to the REAL file on disk
    # so the kept partial is verified where it lands. The producer
    # (duration 0, no target stop) keeps feeding until stop_event,
    # "writer_stopped"/None maps to "disk_full" via stats["error"].errno,
    # and the two buffers on disk are a KEPT partial whose sha256 covers
    # exactly the bytes on disk.
    import errno

    class _RealThenFull:
        """Forward the first 2 writes to the real file, then disk-full."""

        def __init__(self, f):
            self._f = f
            self._left = 2

        def write(self, data):
            if self._left == 0:
                raise OSError(errno.ENOSPC, "no space left on device")
            self._left -= 1
            self._f.write(data)

        def close(self):
            self._f.close()

    ns = make_ns(scenario="stream", freq_mhz=5196.0, duration_s=0.0)
    with _pluto_ctx(rx_fn=mono_rx_fn()):
        session = Path("data/signature_capture/20261010T000006Z")
        session.mkdir(parents=True)
        old = pluto._opener
        pluto._opener = lambda path, mode: _RealThenFull(open(path, mode))
        try:
            parts = pluto.capture_once(ns, session, 0)
        finally:
            pluto._opener = old
        assert parts is not None
        base = session / "stream_000.cs16"
        assert base.exists()
        assert base.stat().st_size == 2 * 4 * BUF_MONO
        import hashlib
        assert parts["channels"][0]["sha256"] == \
            hashlib.sha256(base.read_bytes()).hexdigest()
        side = json.loads((session / "stream_000.json").read_text())
        assert side["stop_reason"] == "disk_full"
        assert side["duration_s"] == parts["duration_s"]
        assert side["duration_s"] == 2 * BUF_MONO / MONO_RATE
        assert "stream partial: disk_full" in parts["notes_warn"]


def test_stream_close_failure_maps_target_to_disk_full():
    # A writer close()-time ENOSPC after a clean target stop must not be
    # recorded as a clean "target" capture: the stop-reason mapping covers
    # every stop reason except "early_rate_guard", because a recorded
    # stats["error"] always means the tail is untrusted.
    import errno

    class _CloseFull:
        """Writes land on the real file; close() re-raises ENOSPC."""

        def __init__(self, f):
            self._f = f

        def write(self, data):
            self._f.write(data)

        def close(self):
            self._f.close()
            raise OSError(errno.ENOSPC, "no space on close")

    ns = make_ns(scenario="stream", freq_mhz=5196.0, duration_s=1.0)
    with _pluto_ctx(rx_fn=mono_rx_fn()):
        session = Path("data/signature_capture/20261010T000008Z")
        session.mkdir(parents=True)
        old = pluto._opener
        pluto._opener = lambda path, mode: _CloseFull(open(path, mode))
        try:
            parts = pluto.capture_once(ns, session, 0)
        finally:
            pluto._opener = old
        assert parts is not None
        base = session / "stream_000.cs16"
        assert base.exists()
        assert base.stat().st_size > 0
        side = json.loads((session / "stream_000.json").read_text())
        assert side["stop_reason"] == "disk_full"
        assert side["duration_s"] == parts["duration_s"]
        assert "stream partial: disk_full" in parts["notes_warn"]


def test_stream_produce_counts_drops_without_blocking():
    # Unit test of the producer loop (no threads, no real writer): the
    # fake queue REJECTS exactly the first 3 puts (queue.Full) and
    # accepts the rest. A drop costs neither the sample nor an extra
    # rx(): 3 reads, 3 drops, target reached on read 3.
    import queue
    import threading

    class _RejectFirst3:
        def __init__(self):
            self.rejects_left = 3
            self.accepted = []

        def put(self, item, block=True, timeout=None):
            if self.rejects_left > 0:
                self.rejects_left -= 1
                raise queue.Full
            self.accepted.append(item)

    class _StubSdr:
        def __init__(self):
            self.calls = 0

        def rx(self):
            self.calls += 1
            return np.zeros(BUF_MONO, dtype=np.complex64)

    # Scripted clock (pluto._clock seam): wall_start + 2 reads per timed
    # rx() + the final wall read = 8 calls; every window is 1 ms, so the
    # early rate guard (ratio ~52) stays out of the way deterministically.
    seq = iter([0.000, 0.001, 0.002, 0.003, 0.004, 0.005, 0.006, 0.007])
    sdr, fake_q = _StubSdr(), _RejectFirst3()
    ev = threading.Event()                     # real Event, never set
    old_clock = pluto._clock
    pluto._clock = lambda: next(seq)
    try:
        stats = pluto._stream_produce(sdr, fake_q, ev,
                                      target=3 * BUF_MONO, rate=MONO_RATE)
    finally:
        pluto._clock = old_clock
    assert stats["drops"] == 3
    assert stats["stop_reason"] == "target"
    assert stats["samples"] == 3 * BUF_MONO    # drops do not consume samples
    assert sdr.calls == 3                      # a drop never triggers a re-read
    assert stats["windows"] == [0.001, 0.001, 0.001]
    assert not ev.is_set()                     # producer never sets the event


def test_stream_produce_heartbeat_line():
    # Progress heartbeat (one line every ~5 s with samples,
    # achieved rate, drops, free space): a scripted _wall_clock that
    # crosses the 5 s threshold mid-capture fires exactly one stderr
    # line. No sleeps; _clock (rate guard) and _wall_clock (heartbeat)
    # are scripted independently so neither consumes the other's values.
    import queue
    import threading

    class _AcceptQueue:
        def __init__(self):
            self.accepted = []

        def put(self, item, block=True, timeout=None):
            self.accepted.append(item)

    class _StubSdr:
        def __init__(self):
            self.calls = 0

        def rx(self):
            self.calls += 1
            return np.zeros(BUF_MONO, dtype=np.complex64)

    # _clock: wall_start + 2 reads per timed rx() + the final wall read;
    # every window 1 ms so the early rate guard stays clear.
    clock_seq = iter([0.000, 0.001, 0.002, 0.003, 0.004, 0.005,
                      0.006, 0.007])
    # _wall_clock: the init beat + one gate read per iteration; the 6.0
    # gate (iteration 2) is the first past the 5 s threshold.
    wall_seq = iter([0.0, 1.0, 6.0, 7.0])
    sdr, fake_q = _StubSdr(), _AcceptQueue()
    ev = threading.Event()                     # real Event, never set
    old_clock, old_wall = pluto._clock, pluto._wall_clock
    pluto._clock = lambda: next(clock_seq)
    pluto._wall_clock = lambda: next(wall_seq)
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            stats = pluto._stream_produce(
                sdr, fake_q, ev, target=3 * BUF_MONO, rate=MONO_RATE,
                free_fn=lambda: 10 * 2**30)
    finally:
        pluto._clock = old_clock
        pluto._wall_clock = old_wall
    assert stats["stop_reason"] == "target"
    line = err.getvalue().strip()
    assert line.startswith("stream: ")
    assert f"{BUF_MONO} samples" in line       # one buffer banked pre-gate
    assert "1048.58 Msps achieved" in line     # BUF_MONO / 1 ms window
    assert "0 drops" in line
    assert "10.00 GiB free" in line


def test_stream_produce_interrupt_in_body_not_at_rx():
    # A KeyboardInterrupt landing in the per-iteration body AFTER rx()
    # (here: the queue put) must finalize as a clean "interrupt" stop
    # instead of escaping the producer (which would make _stream_once
    # discard the capture); the half-processed buffer is not enqueued
    # and not counted.
    import threading

    class _KiOnFirstPut:
        def __init__(self):
            self.calls = 0

        def put(self, item, block=True, timeout=None):
            self.calls += 1
            raise KeyboardInterrupt

    class _StubSdr:
        def __init__(self):
            self.calls = 0

        def rx(self):
            self.calls += 1
            return np.zeros(BUF_MONO, dtype=np.complex64)

    clock_seq = iter([0.000, 0.001, 0.002, 0.003, 0.004, 0.005,
                      0.006, 0.007])
    wall_seq = iter([0.0, 1.0])                # init beat + iteration-1 gate
    sdr, fake_q = _StubSdr(), _KiOnFirstPut()
    ev = threading.Event()
    old_clock, old_wall = pluto._clock, pluto._wall_clock
    pluto._clock = lambda: next(clock_seq)
    pluto._wall_clock = lambda: next(wall_seq)
    try:
        stats = pluto._stream_produce(sdr, fake_q, ev,
                                      target=0, rate=MONO_RATE)
    finally:
        pluto._clock = old_clock
        pluto._wall_clock = old_wall
    assert stats["stop_reason"] == "interrupt"
    assert stats["samples"] == 0               # buffer never enqueued
    assert sdr.calls == 1                      # rx() itself had succeeded
    assert fake_q.calls == 1


# --- 16. Stream front-end: duration default, protocol flag, precheck,
# ---     session collision guard ---------------------------------------------


STREAM_ARGS = ["stream", "--device", "pluto", "--freq-mhz", "5196",
               "--gain-db", "30", "--label", "dji_o4",
               "--condition", "tx_off"]


def _paced_rx(sdr):
    # 50 ms per 2**20-sample buffer (~21 Msps requested 20 Msps): the
    # early rate guard stays out of the way and the writer thread (4 MiB
    # sha256+write per buffer) always keeps up, so drops == 0 and the
    # byte-derived duration is deterministic.
    time.sleep(0.05)
    return np.zeros(BUF_MONO, dtype=np.complex64)


def _roomy_disk():
    """_disk_free stand-in reporting 100 GiB free (hermetic rc-0 runs)."""
    return lambda path: capture.MIN_FREE_BYTES * 10


def test_assemble_entry_prefers_parts_duration():
    # The stream backend derives duration_s from the bytes on disk; that
    # value must win over ns.duration_s (0.0 for an until-Ctrl+C stream).
    ns = SimpleNamespace(
        scenario="stream", freq_mhz=5196.0, duration_s=0.0, gain_db=30.0,
        uri="ip:fake", notes="", antenna="dual-band 2.4/5.8 SMA",
        label="dji_o4", condition="tx_off", distance_m=None,
        environment="indoor_bench", los=None, contributor="juanmicl",
        elrs_profile=None, power=None)
    minimal_parts = pluto.entry_parts(ns, "data/x/stream_000.cs16",
                                      "(dry-run)")
    entry = capture.assemble_entry({**minimal_parts, "duration_s": 3.5},
                                   ns, Path("data/x/20261010T000003Z"), 0)
    assert entry["duration_s"] == 3.5
    # Fallback leg: parts without duration_s keep the ns value (the
    # buffered scenarios' behaviour, unchanged).
    entry = capture.assemble_entry(dict(minimal_parts), ns,
                                   Path("data/x/20261010T000003Z"), 0)
    assert entry["duration_s"] == 0.0


def test_duration_default_resolves_by_scenario():
    # --duration-s omitted: stream defaults to 0.0 (until Ctrl+C); every
    # other scenario keeps the 5.0 s bench default. Pinned via dry-run
    # entries (no device, no files).
    with _fake_repo_only():
        rc, out, err = _run_main(STREAM_ARGS + ["--dry-run"])
        assert rc == 0, (out, err)
        entry = json.loads(out[out.index("{"):])
        assert entry["duration_s"] == 0.0

    with _fake_repo_only():
        rc, out, err = _run_main(
            ["o4-capture", "--device", "pluto", "--freq-mhz", "5800",
             "--gain-db", "30", "--label", "dji_o4", "--condition",
             "bench", "--dry-run"])
        assert rc == 0, (out, err)
        entry = json.loads(out[out.index("{"):])
        assert entry["duration_s"] == 5.0


def test_stream_main_full_path_rc0():
    # duration 1.0 s through the REAL front-end: main creates the session
    # dir, the manifest lands, and the entry's duration_s is the
    # byte-derived one (> 0.9), not a value parroted from the args.
    with _pluto_ctx(rx_fn=_paced_rx, stamp="20261010T000007Z") as ctx:
        with mock.patch.object(capture, "_disk_free", _roomy_disk()):
            rc, out, err = _run_main(STREAM_ARGS + [
                "--duration-s", "1.0", "--repo-root", str(ctx.tmp)])
        assert rc == 0, (out, err)
        doc = json.loads(Path("manifest.json").read_text(encoding="utf-8"))
        entry = doc["recordings"][-1]
        assert entry["duration_s"] > 0.9
        assert Path(entry["channels"][0]["path"]).exists()
        assert entry["device"] == "pluto_plus"


def test_stream_main_interrupt_rc0():
    # duration 0 = "until Ctrl+C": the factory scripts KI on rx() call 3
    # (call 1 warm-up, call 2 first streamed buffer). The backend catches
    # the interrupt internally and returns parts, so main appends the
    # manifest entry and exits 0 — never the front-end's 130 path.
    with _pluto_ctx(rx_fn=mono_rx_fn(fail_on_call=3,
                                     fail_exc=KeyboardInterrupt()),
                    stamp="20261010T000009Z") as ctx:
        with mock.patch.object(capture, "_disk_free", _roomy_disk()):
            rc, out, err = _run_main(STREAM_ARGS + [
                "--duration-s", "0.0", "--repo-root", str(ctx.tmp)])
        assert rc == 0, (out, err)
        doc = json.loads(Path("manifest.json").read_text(encoding="utf-8"))
        entry = doc["recordings"][-1]
        assert entry["duration_s"] > 0          # schema: exclusiveMinimum 0
        assert Path(entry["channels"][0]["path"]).exists()


def test_stream_main_rejects_existing_session_dir():
    # The collision guard fires at the mkdir site, BEFORE any device
    # open: a factory that records construction must never be called and
    # the error must name the existing session dir (rc 2, no traceback).
    stamp = "20261010T000010Z"
    with _pluto_ctx(rx_fn=mono_rx_fn(), stamp=stamp) as ctx:
        (Path("data/signature_capture") / stamp).mkdir(parents=True)

        def boom(uri):
            ctx.made.append(uri)
            raise AssertionError("device must not be constructed")

        pluto._set_device_factory(boom)
        try:
            rc, out, err = _run_main(STREAM_ARGS + [
                "--duration-s", "0.0", "--repo-root", str(ctx.tmp)])
        finally:
            pluto._set_device_factory(None)
        assert rc == 2
        assert "session dir already exists" in err
        assert "Traceback" not in err
        assert ctx.made == []                   # guard fired pre-open
        assert not Path("manifest.json").exists()


def test_stream_mkdir_oserror_diagnostics():
    # An OSError that is NOT the collision (PermissionError on the data/
    # parent here) must get its own diagnostic, not the misleading
    # "already exists" message; rc 2, no traceback.
    import errno

    with _pluto_ctx(rx_fn=mono_rx_fn(), stamp="20261010T000012Z") as ctx:
        def denied(path, *args, **kwargs):
            raise PermissionError(errno.EACCES, "permission denied",
                                  str(path))

        with mock.patch.object(capture, "_disk_free", _roomy_disk()):
            with mock.patch.object(Path, "mkdir", denied):
                rc, out, err = _run_main(STREAM_ARGS + [
                    "--duration-s", "0.0", "--repo-root", str(ctx.tmp)])
        assert rc == 2
        assert "cannot create session dir" in err
        assert "already exists" not in err
        assert "Traceback" not in err
        assert not Path("manifest.json").exists()


def test_stream_precheck_refuses_small_disk():
    # The stream-only 10 GiB floor (capture._disk_free seam pinned to 0)
    # refuses before the session dir or the device exist.
    assert capture.MIN_FREE_BYTES == 10 * 1024**3
    with _pluto_ctx(rx_fn=mono_rx_fn(), stamp="20261010T000011Z") as ctx:
        with mock.patch.object(capture, "_disk_free", lambda path: 0):
            rc, out, err = _run_main(STREAM_ARGS + [
                "--duration-s", "0.0", "--repo-root", str(ctx.tmp)])
        assert rc == 2
        assert "insufficient disk" in err
        assert "Traceback" not in err
        assert ctx.made == []                   # device never opened
        assert list(Path("data").rglob("*")) == []   # no session dir


def test_protocol_flag_and_fallback():
    # Dry-run (no device): --protocol overrides the scenario default;
    # without it, stream falls back to its SCENARIO_CONFIG protocol.
    with _fake_repo_only():
        rc, out, err = _run_main(STREAM_ARGS + [
            "--dry-run", "--duration-s", "5.0", "--protocol", "dji_o4"])
        assert rc == 0, (out, err)
        entry = json.loads(out[out.index("{"):])
        assert entry["protocol"] == "dji_o4"

    with _fake_repo_only():
        rc, out, err = _run_main(STREAM_ARGS + [
            "--dry-run", "--duration-s", "5.0"])
        assert rc == 0, (out, err)
        entry = json.loads(out[out.index("{"):])
        assert entry["protocol"] == "other"


def test_stream_buffer_scales_for_reduced_rate():
    # 2.5 Msps x STREAM_BUFFER_S (4.0 s) = 10e6 samples -> capped at
    # 2**21 (fill time ~1 s; bigger buffers dropped the link, see the
    # STREAM_BUFFER_MAX comment). The sized buffer amortizes the fixed
    # per-transfer overhead (2026-10-10 bench: ~0.13 s gigabit / ~0.23 s
    # USB per buffer) so the rate-guard ratio stays as high as the
    # transport allows. Non-stream scenarios keep the 2**20 mono default
    # (pinned by test_open_pluto_write_order).
    ns = make_ns(scenario="stream", freq_mhz=5196.0, duration_s=1.0,
                 rate_msps=2.5)
    with _pluto_ctx(rx_fn=mono_rx_fn()) as ctx:
        session = Path("data/signature_capture/20261010T000014Z")
        session.mkdir(parents=True)
        parts = pluto.capture_once(ns, session, 0)
        assert parts is not None
        assert ("rx_buffer_size", 2 ** 21) in ctx.made[0]._writes
        side = json.loads((session / "stream_000.json").read_text())
        assert side["stop_reason"] == "target"


def test_stream_rate_msps_dry_run():
    # --dry-run --rate-msps 5: the printed entry carries the override
    # (5 Msps instead of the 20 Msps scenario default); no device, no
    # files.
    with _fake_repo_only():
        rc, out, err = _run_main(STREAM_ARGS + [
            "--dry-run", "--duration-s", "5.0", "--rate-msps", "5"])
        assert rc == 0, (out, err)
        entry = json.loads(out[out.index("{"):])
        assert entry["sample_rate_sps"] == 5_000_000.0


if __name__ == "__main__":
    tests = [
        (name, fn)
        for name, fn in sorted(globals().items())
        if name.startswith("test_") and callable(fn)
    ]
    failures = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"FAIL {name}: {exc}")
    print(f"{len(tests) - failures}/{len(tests)} tests passed")
    sys.exit(1 if failures else 0)
