"""Comprehensive v0.3.1 backend tests: alert sound engine, updatedAt, TradingView version sync,
health diagnostics, alert reliability fixes, feed/EOF fixes, calc_bars_count, and MT5 symbol parsing."""
from __future__ import annotations

import array
import asyncio
import base64
import math
import sys
import threading
import time

import pytest
from talyx_sdk import ContractError

from modules.chart.backend import feeds as chart_feeds
from modules.chart.backend.alert_health import inspect_script_outputs
from modules.chart.backend.alert_sound import (
    AFPLAY_PATH,
    BUILTIN_SOUNDS,
    PcmWave,
    SoundLibrary,
    SoundPlayer,
    afplay_play,
    decode_wav_bytes,
    default_driver,
    encode_wav_bytes,
    render_pcm,
    scale_pcm16,
    winmm_play,
)
from modules.chart.backend.alerting import Notifier
from modules.chart.backend.orderflow_alerts import FootprintAlertSession
from modules.chart.backend.pine.engine import PineEngine
from modules.chart.backend.wire import (
    AlertCreate,
    AlertState,
    AlertUpdate,
    AlertUpdateLatest,
    SoundUpload,
)
from tests.unit.chart.fake_market import BTC, FakeMarket, series_of
from tests.unit.chart.test_alerts import flat, make, series_alert, settle
from tests.unit.chart.test_pine_engine import SYMINFO, Collector, bars, columns, project


def _purge_pyne_import_hook() -> None:
    """Remove pynecore's PyneImportHook from sys.meta_path so Cython modules like zmq remain importable."""
    sys.meta_path[:] = [f for f in sys.meta_path if type(f).__name__ != "PyneImportHook"]


def _sine_wav(duration_s: float = 0.25, rate: int = 16_000, freq: float = 440.0, amp: float = 0.5) -> bytes:
    n = int(rate * duration_s)
    samples = array.array("h", (int(round(amp * 32767 * math.sin(2 * math.pi * freq * i / rate))) for i in range(n)))
    return encode_wav_bytes(PcmWave(sample_rate=rate, channels=1, frames=samples.tobytes()))


# ── Item 8: Alert sound engine, PCM scaling/loop/preempt/close, legacy v0.3.0 compat & updatedAt ──


def test_alert_sound_pcm_scaling_duration_looping_and_trimming():
    wav_bytes = _sine_wav(duration_s=0.2, rate=10_000, amp=0.5)
    pcm = decode_wav_bytes(wav_bytes)
    assert pcm.sample_rate == 10_000 and pcm.channels == 1

    # Volume 0.0 silences every sample; 0.5 halves peak amplitude; 1.0 preserves exact bytes.
    assert scale_pcm16(pcm.frames, 0.0) == bytes(len(pcm.frames))
    assert scale_pcm16(pcm.frames, 1.0) == pcm.frames
    orig = array.array("h")
    orig.frombytes(pcm.frames)
    halved = array.array("h")
    halved.frombytes(scale_pcm16(pcm.frames, 0.5))
    assert max(abs(x) for x in halved) == pytest.approx(max(abs(x) for x in orig) / 2, abs=2)

    # duration=0 plays once; duration=0.1 trims; duration=1.5 loops to exact frame count.
    once = render_pcm(pcm, volume=0.8, duration=0.0)
    assert len(once) == len(pcm.frames)
    trimmed = render_pcm(pcm, volume=0.8, duration=0.1)
    assert len(trimmed) == int(0.1 * 10_000) * 2
    looped = render_pcm(pcm, volume=0.8, duration=1.5)
    assert len(looped) == int(1.5 * 10_000) * 2


def test_sound_library_builtins_and_custom_upload_delete(tmp_path):
    lib = SoundLibrary(tmp_path / "sounds")
    listed = lib.list()
    assert [item["id"] for item in listed] == [item["id"] for item in BUILTIN_SOUNDS]
    assert all(item["builtin"] and item["duration"] > 0 for item in listed)

    # Valid upload succeeds and persists.
    uploaded = lib.upload("My Tone", _sine_wav(0.3))
    assert uploaded["id"].startswith("custom:") and not uploaded["builtin"]
    assert any(item["id"] == uploaded["id"] for item in lib.list())
    assert lib.resolve(uploaded["id"], fallback_default=False).is_file()

    # Invalid payload is rejected; built-ins cannot be deleted.
    with pytest.raises(ContractError):
        lib.upload("Bad", b"not-a-wav")
    with pytest.raises(ContractError):
        lib.delete("default")

    lib.delete(uploaded["id"])
    assert not any(item["id"] == uploaded["id"] for item in lib.list())
    # Fallback resolves deleted custom ID to built-in default safely.
    assert lib.resolve(uploaded["id"], fallback_default=True).name == "default.wav"


def test_sound_player_preempts_and_closes_nonblocking(tmp_path):
    lib = SoundLibrary(tmp_path / "sounds")
    started = threading.Event()
    aborted = threading.Event()
    finished = threading.Event()
    played: list[int] = []

    def fake_driver(_pcm: PcmWave, frames: bytes, stop_event: threading.Event) -> None:
        played.append(len(frames))
        started.set()
        if stop_event.wait(timeout=5.0):
            aborted.set()
        finished.set()

    player = SoundPlayer(lib, driver=fake_driver)
    player.play("default", volume=0.7, duration=5.0)
    assert not finished.is_set()
    assert started.wait(timeout=2.0)

    player.close(timeout=2.0)
    assert aborted.is_set()
    assert finished.is_set()
    assert len(played) == 1


def test_default_driver_selects_afplay_on_darwin_and_winmm_on_win32(monkeypatch, tmp_path):
    lib = SoundLibrary(tmp_path / "sounds")
    monkeypatch.setattr(sys, "platform", "darwin")
    assert default_driver() is afplay_play
    assert SoundPlayer(lib)._driver is afplay_play
    assert AFPLAY_PATH == "/usr/bin/afplay"

    monkeypatch.setattr(sys, "platform", "win32")
    assert default_driver() is winmm_play
    assert SoundPlayer(lib)._driver is winmm_play


def test_afplay_driver_writes_valid_wav_terminates_fast_and_cleans_up_temp_file(tmp_path):
    """Real subprocess playback: validates rendered WAV, rapid stop/preempt termination, and zero leftover WAVs."""
    import json

    temp_dir = tmp_path / "wav-tmp"
    temp_dir.mkdir()
    report_path = tmp_path / "report.json"
    ready_path = tmp_path / "ready.flag"
    pcm = decode_wav_bytes(_sine_wav(duration_s=0.15, rate=16_000, amp=0.5))
    frames = render_pcm(pcm, volume=0.5, duration=0.15)

    # 1. Normal completion: subprocess reads & verifies temp WAV, then temp WAV is unlinked on exit.
    inspect_script = (
        "import json, pathlib, sys, wave\n"
        "wav_path = pathlib.Path(sys.argv[1])\n"
        "with wave.open(str(wav_path), 'rb') as r:\n"
        "    info = {'rate': r.getframerate(), 'channels': r.getnchannels(), 'width': r.getsampwidth(), 'bytes': len(r.readframes(r.getnframes()))}\n"
        "pathlib.Path(sys.argv[2]).write_text(json.dumps(info), encoding='utf-8')\n"
    )
    afplay_play(
        pcm,
        frames,
        threading.Event(),
        command_builder=lambda wav: [sys.executable, "-B", "-c", inspect_script, str(wav), str(report_path)],
        temp_dir=temp_dir,
    )
    info = json.loads(report_path.read_text(encoding="utf-8"))
    assert info == {"rate": 16_000, "channels": 1, "width": 2, "bytes": len(frames)}
    assert list(temp_dir.iterdir()) == []

    # 2. Rapid interrupt via stop_event terminates long-running player immediately and removes temp WAV.
    sleep_script = (
        "import pathlib, sys, time\n"
        "assert pathlib.Path(sys.argv[1]).is_file()\n"
        "pathlib.Path(sys.argv[2]).write_text('started', encoding='utf-8')\n"
        "time.sleep(30.0)\n"
    )
    stop_event = threading.Event()
    done = threading.Event()
    errors: list[BaseException] = []

    def _run_afplay() -> None:
        try:
            afplay_play(
                pcm,
                frames,
                stop_event,
                command_builder=lambda wav: [sys.executable, "-B", "-c", sleep_script, str(wav), str(ready_path)],
                temp_dir=temp_dir,
            )
        except BaseException as exc:  # noqa: BLE001 -- record thread error for assertion
            errors.append(exc)
        finally:
            done.set()

    worker = threading.Thread(target=_run_afplay, daemon=True)
    worker.start()
    deadline = time.monotonic() + 5.0
    while not ready_path.is_file() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert ready_path.is_file(), "Playback subprocess did not start in time"
    assert len(list(temp_dir.glob("talyx-alert-*.wav"))) == 1

    t0 = time.perf_counter()
    stop_event.set()
    assert done.wait(timeout=2.0), "afplay_play did not terminate on stop_event"
    elapsed_s = time.perf_counter() - t0
    worker.join(timeout=1.0)
    assert errors == []
    assert elapsed_s < 0.5, f"afplay termination took too long: {elapsed_s:.3f}s"
    assert list(temp_dir.iterdir()) == []

    # 3. Pre-set stop_event skips file creation and process spawn altogether.
    preset = threading.Event()
    preset.set()
    spawned = False

    def _never_spawn(_wav):
        nonlocal spawned
        spawned = True
        return [sys.executable, "-c", ""]

    afplay_play(pcm, frames, preset, command_builder=_never_spawn, temp_dir=temp_dir)
    assert not spawned
    assert list(temp_dir.iterdir()) == []

    # 4. Non-zero exit raises OSError AND still removes the temp WAV file.
    with pytest.raises(OSError, match="afplay exited with code 7"):
        afplay_play(
            pcm,
            frames,
            threading.Event(),
            command_builder=lambda _wav: [sys.executable, "-B", "-c", "raise SystemExit(7)"],
            temp_dir=temp_dir,
        )
    assert list(temp_dir.iterdir()) == []

    # 5. Teardown failure in finally (TimeoutExpired / OSError on terminate/kill) must NOT leak the temp WAV.
    import subprocess

    from modules.chart.backend import alert_sound as alert_sound_mod

    class _StubbornProc:
        returncode = None

        def poll(self):
            return None

        def terminate(self):
            raise OSError("process termination denied")

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired(cmd="afplay", timeout=timeout or 0.1)

        def kill(self):
            raise OSError("kill failed")

    orig_popen = alert_sound_mod.subprocess.Popen
    stop_immediately = threading.Event()
    try:
        def _fake_popen(*_args, **_kwargs):
            stop_immediately.set()
            return _StubbornProc()

        alert_sound_mod.subprocess.Popen = _fake_popen  # type: ignore[assignment]
        afplay_play(pcm, frames, stop_immediately, temp_dir=temp_dir)
    finally:
        alert_sound_mod.subprocess.Popen = orig_popen
    assert list(temp_dir.iterdir()) == []


def test_notifier_delivers_silent_toast_nonblocking_sound_and_isolates_errors(tmp_path):
    async def scenario():
        calls: list[tuple[str, dict, str | None]] = []
        mobile_delivered = False
        sound_started = threading.Event()
        sound_aborted = threading.Event()
        sound_finished = threading.Event()

        class _Ctx:
            async def call(self, name, value, *, workspace=None):
                nonlocal mobile_delivered
                calls.append((name, value, workspace))
                if name == "platform.notifications.channels":
                    return [{"id": "ch1", "enabled": True, "configured": True}]
                if name == "platform.notifications.send":
                    mobile_delivered = True
                    assert not sound_finished.is_set()
                    return {}
                return {}

        def slow_driver(_pcm, _frames, stop_event):
            sound_started.set()
            if stop_event.wait(timeout=5.0):
                sound_aborted.set()
            sound_finished.set()

        lib = SoundLibrary(tmp_path / "sounds")
        player = SoundPlayer(lib, driver=slow_driver)
        notifier = Notifier(_Ctx(), sound_player=player)
        nav = {"workspaceId": "w1", "panel": "chart.main", "state": {"objectId": "chart:c1"}}

        result = await notifier.deliver(
            {"toast": True, "sound": True, "mobile": True, "soundId": "bell", "soundVolume": 50, "soundDuration": 5},
            "BTC Alert",
            "Crossed 100",
            "n-1",
            workspace="w1",
            navigation=nav,
        )
        assert result == {"toast": "sent", "sound": "sent", "mobile": "sent"}
        assert mobile_delivered is True
        assert not sound_finished.is_set()
        assert (
            "platform.notifications.toast",
            {"title": "BTC Alert", "message": "Crossed 100", "silent": True, "navigation": nav},
            "w1",
        ) in calls
        assert (
            "platform.notifications.send",
            {"notificationId": "n-1", "channelIds": ["ch1"], "title": "BTC Alert", "body": "Crossed 100", "navigation": nav},
            "w1",
        ) in calls
        assert sound_started.wait(timeout=2.0)
        notifier.close()
        assert sound_aborted.is_set()

        # Audio / IO errors are isolated and never leak out of deliver().
        class _BrokenPlayer:
            def play(self, *_a, **_kw):
                raise OSError("audio device removed")

            def close(self):
                pass

        broken = Notifier(_Ctx(), sound_player=_BrokenPlayer())
        res2 = await broken.deliver({"toast": True, "sound": True, "mobile": False}, "T", "M", "n-2")
        assert res2 == {"toast": "sent", "sound": "failed"}

    asyncio.run(scenario())


def test_legacy_v030_alert_loads_with_updated_at_fallback_and_system_events_preserve_updated_at(tmp_path):
    async def scenario():
        market = FakeMarket()
        app = make(tmp_path, market)
        # Seed a legacy v0.3.0 alert lacking updatedAt and sound override fields.
        legacy = {
            "id": "al-legacy001",
            "revision": 1,
            "state": "active",
            "reason": None,
            "source": None,
            "outdated": False,
            "createdAt": 1_700_000_000_000,
            "lastFiredAt": None,
            "fireCount": 0,
            "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC)},
            "conditions": [{"left": {"kind": "price", "field": "close"}, "op": "crossing", "right": {"kind": "value", "value": 100.0}}],
            "frequency": "once_per_bar",
            "expiresAt": None,
            "message": "Legacy",
            "name": "Legacy",
            "channels": {"toast": True, "sound": True, "mobile": False},
        }
        app.store.put_object("alert_drawings", {"id": legacy["id"], "shapes": {}}, "w1")
        app.store.put_object("alert_pins", {"id": legacy["id"], "pins": {}}, "w1")
        app.store.put_object("alert", {"id": legacy["id"], "value": legacy}, "w1")

        loaded = app.alerts.get("w1", legacy["id"])
        assert loaded["updatedAt"] == 1_700_000_000_000

        # System events (source_changed, fire, set_state) must NOT overwrite updatedAt.
        app.workspace_opened("w1")
        session = await market.session(BTC["instrumentId"])
        rows = flat(60)
        session.replace(rows[:50])
        session.status("recovering", {"code": "net", "message": "Reconnecting"})
        await settle(lambda: (app.alerts.get("w1", legacy["id"])["source"] or {}).get("code") == "recovering")
        assert app.alerts.get("w1", legacy["id"])["updatedAt"] == 1_700_000_000_000

        session.status("live")
        session.update({**rows[50], "close": 95.0})
        session.update({**rows[50], "close": 105.0})
        await settle(lambda: app.alerts.get("w1", legacy["id"])["fireCount"] == 1)
        assert app.alerts.get("w1", legacy["id"])["updatedAt"] == 1_700_000_000_000

        # User update DOES advance updatedAt.
        cur = app.alerts.get("w1", legacy["id"])
        spec = {k: cur[k] for k in ("target", "conditions", "frequency", "expiresAt", "message", "name", "channels")}
        updated = await app.update_alert("w1", AlertUpdate.model_validate({
            "alertId": cur["id"], "revision": cur["revision"], "spec": {**spec, "name": "Renamed"},
        }))
        assert updated["updatedAt"] > 1_700_000_000_000
        await app.close()

    asyncio.run(scenario())


# ── Item 9: TradingView version sync, immutable pinning, health diagnostics & alert fixes ──


@pytest.mark.slow
def test_immutable_pinning_native_builtin_and_update_to_latest_validation(tmp_path):
    async def scenario():
        folder = tmp_path / "indicators"
        folder.mkdir(exist_ok=True)
        script = folder / "sig.py"
        script.write_text(
            '"""@pyne"""\n'
            'from pynecore.lib import alertcondition, close, plot, script\n\n'
            '@script.indicator("Sig")\n'
            'def main():\n'
            '    plot(close, "upper")\n'
            '    alertcondition(close > 100, "Breakout")\n',
            encoding="utf-8",
        )
        market = FakeMarket()
        app = make(tmp_path, market)
        app.workspace_opened("w1")

        # 1. Pins.definition() ALWAYS returns immutable pinned_code/<digest>/ even when unchanged.
        ref = {"source": "user", "id": "sig.py"}
        digest1 = app.alerts.pins.pin(ref)
        defn, changed = app.alerts.pins.definition(ref, digest1)
        assert not changed
        assert str(app.alerts.pins.directory.resolve()) in str(defn.path.resolve())

        # Native builtin is never falsely marked outdated.
        _native_def, native_changed = app.alerts.pins.definition({"source": "builtin", "id": "footprint"}, "old-digest")
        assert native_changed is False

        # 2. Create alert referencing plot "upper".
        alert = await app.create_alert("w1", AlertCreate.model_validate({"spec": {
            "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC)},
            "conditions": [{"left": {"kind": "indicator", "definition": ref, "output": "upper"},
                            "op": "greater", "right": {"kind": "value", "value": 100}}],
            "frequency": "once_per_bar_close",
        }}))
        session = await market.session(BTC["instrumentId"])
        session.replace(flat(30))
        session.status("live")
        await settle(lambda: alert["id"] in app.alerts.running and all(
            tap.ready for w in app.alerts.running[alert["id"]] for tap in w.taps.values()
        ))

        # 3. Edit script on disk to have a syntax error on line 5 -> check_health flags outdated=True.
        script.write_text(
            '"""@pyne"""\n'
            'from pynecore.lib import close, plot, script\n\n'
            '@script.indicator("Sig")\n'
            'def main(:\n'
            '    plot(close, "upper")\n',
            encoding="utf-8",
        )
        app.alerts.check_health("w1")
        assert app.alerts.get("w1", alert["id"])["outdated"] is True

        # update_to_latest rejects syntax error WITH line number and leaves running alert untouched!
        with pytest.raises(ContractError) as exc:
            await app.update_alert_latest("w1", AlertUpdateLatest(alertId=alert["id"], revision=alert["revision"]))
        assert "line 5" in exc.value.message.lower() or "5" in exc.value.message
        assert app.alerts.get("w1", alert["id"])["state"] == "active"
        assert alert["id"] in app.alerts.running

        # 4. Valid syntax, but plot "upper" was renamed to "top" -> rejected before stopping alert!
        script.write_text(
            '"""@pyne"""\n'
            'from pynecore.lib import close, plot, script\n\n'
            '@script.indicator("Sig")\n'
            'def main():\n'
            '    plot(close, "top")\n',
            encoding="utf-8",
        )
        with pytest.raises(ContractError) as renamed:
            await app.update_alert_latest("w1", AlertUpdateLatest(alertId=alert["id"], revision=alert["revision"]))
        assert "upper" in renamed.value.message
        assert app.alerts.get("w1", alert["id"])["state"] == "active"

        # 5. Restore plot "upper" with modified logic -> update_to_latest succeeds, clears outdated!
        script.write_text(
            '"""@pyne"""\n'
            'from pynecore.lib import close, plot, script\n\n'
            '@script.indicator("Sig")\n'
            'def main():\n'
            '    plot(close + 10, "upper")\n',
            encoding="utf-8",
        )
        updated = await app.update_alert_latest("w1", AlertUpdateLatest(alertId=alert["id"], revision=alert["revision"]))
        assert updated["outdated"] is False
        assert updated["revision"] == alert["revision"] + 1
        assert updated["updatedAt"] >= alert["updatedAt"]
        await app.close()

    asyncio.run(scenario())


@pytest.mark.slow
def test_worker_restarted_does_not_pause_alert_and_health_reports_feed_states(tmp_path, monkeypatch):
    monkeypatch.setattr(chart_feeds, "RECONNECT_DELAYS", (0.01, 0.01))

    async def scenario():
        market = FakeMarket()
        app = make(tmp_path, market)
        app.workspace_opened("w1")

        alert = await app.create_alert("w1", AlertCreate.model_validate({"spec": {
            "target": {"kind": "series", "instrument": BTC, "series": series_of(BTC)},
            "conditions": [{"left": {"kind": "indicator", "definition": {"source": "builtin", "id": "rsi"}, "output": "rsi"},
                            "op": "greater", "right": {"kind": "value", "value": 50}}],
            "frequency": "once_per_bar_close",
        }}))
        session = await market.session(BTC["instrumentId"])
        session.replace(flat(40))
        session.status("live")
        await settle(lambda: alert["id"] in app.alerts.running and all(
            tap.ready for w in app.alerts.running[alert["id"]] for tap in w.taps.values()
        ))

        # worker_restarted must keep alert Active (not paused) and surface transient status.
        tap = next(iter(app.alerts.running[alert["id"]][0].taps.values()))
        tap({"op": "error", "code": "worker_restarted", "message": "Restarting"})
        cur = app.alerts.get("w1", alert["id"])
        assert cur["state"] == "active"
        assert (cur["source"] or {}).get("code") == "worker_restarted"

        # Replacement clears worker_restarted notice.
        tap({"op": "replace", "time": [1], "values": {"rsi": [55.0]}, "meta": [{"id": "rsi", "kind": "plot"}]})
        assert app.alerts.get("w1", alert["id"])["source"] is None

        # Non-live feed states are surfaced accurately (connecting, history_only, market_closed).
        for state in ("connecting", "history_only", "market_closed"):
            session.status(state)
            await settle(lambda s=state: (app.alerts.get("w1", alert["id"])["source"] or {}).get("code") == s)

        # Clean stream EOF on an already-live feed with bars enters recovering and auto-reconnects
        # without falsely reporting healthy/live or pausing active alerts.
        await session.close()
        await settle(lambda: len(market.sessions) >= 2 and (app.alerts.get("w1", alert["id"])["source"] or {}).get("code") == "recovering")
        cur = app.alerts.get("w1", alert["id"])
        assert cur["state"] == "active"
        assert (cur["source"] or {}).get("detail") == "stream_ended"

        # A terminal feed error stops reconnecting and pauses the alert with source_failed.
        market.sessions[-1].queue.put_nowait(ContractError("forbidden", "access revoked"))
        await settle(lambda: app.alerts.get("w1", alert["id"])["state"] == "paused")
        assert app.alerts.get("w1", alert["id"])["reason"]["code"] == "source_failed"
        await app.close()

    asyncio.run(scenario())


def test_update_validates_before_stopping_and_expired_set_state_returns_expired(tmp_path):
    async def scenario():
        market = FakeMarket()
        app = make(tmp_path, market)
        app.workspace_opened("w1")
        alert = await app.create_alert("w1", series_alert(BTC, frequency="once_per_bar"))
        session = await market.session(BTC["instrumentId"])
        session.replace(flat(20))
        session.status("live")
        await settle(lambda: alert["id"] in app.alerts.running)

        # Invalid update (missing indicator) must fail BEFORE stopping the running alert.
        bad_spec = {
            **{k: alert[k] for k in ("target", "frequency", "expiresAt", "message", "name", "channels")},
            "conditions": [{"left": {"kind": "indicator", "definition": {"source": "user", "id": "nope.py"}, "output": "x"},
                            "op": "greater", "right": {"kind": "value", "value": 1}}],
        }
        with pytest.raises(ContractError):
            await app.update_alert("w1", AlertUpdate.model_validate({
                "alertId": alert["id"], "revision": alert["revision"], "spec": bad_spec,
            }))
        assert alert["id"] in app.alerts.running
        assert app.alerts.get("w1", alert["id"])["state"] == "active"

        # Resuming an alert whose expiresAt already passed fails with invalid_input and leaves it expired.
        expired_alert = await app.create_alert("w1", series_alert(BTC, expiresAt=1))
        assert expired_alert["state"] == "expired"
        with pytest.raises(ContractError) as expired_err:
            await app.set_alert_state("w1", AlertState(alertId=expired_alert["id"], revision=expired_alert["revision"], state="active"))
        assert expired_err.value.code == "invalid_input"
        assert app.alerts.get("w1", expired_alert["id"])["state"] == "expired"
        await app.close()

    asyncio.run(scenario())


def test_workspace_opened_isolates_settings_error_and_publishes_non_default_alert_defaults(tmp_path):
    async def scenario():
        # 1. Non-default settings publish alert_defaults after read_alert_defaults finishes.
        market = FakeMarket()
        market.settings["alertSoundVolume"] = 35
        app = make(tmp_path, market)
        stream = app.workspace_stream("w1")
        snap = await anext(stream)
        assert snap["type"] == "snapshot"
        app.workspace_opened("w1")
        item = await asyncio.wait_for(anext(stream), 5)
        assert item["type"] == "alert_defaults" and item["value"]["soundVolume"] == 35
        await app.close()

        # 2. Failure in read_alert_defaults must NOT skip alerts.workspace_opened().
        class _BrokenSettingsMarket(FakeMarket):
            async def read_settings(self, value):
                raise RuntimeError("settings store unavailable")

        m2 = _BrokenSettingsMarket()
        app2 = make(tmp_path / "broken", m2)
        await app2.create_alert("w1", series_alert(BTC))
        app2.workspace_opened("w1")
        session = await m2.session(BTC["instrumentId"])
        assert session is not None
        await app2.close()

    asyncio.run(scenario())


def test_footprint_alert_session_reports_eof_and_unexpected_errors():
    async def scenario():
        events: list[dict] = []

        class _EofSub:
            def __aiter__(self):
                return self

            async def __anext__(self):
                raise StopAsyncIteration

            async def close(self):
                pass

        class _ErrSub:
            def __aiter__(self):
                return self

            async def __anext__(self):
                raise RuntimeError("socket reset")

            async def close(self):
                pass

        for sub_factory in (_EofSub, _ErrSub):
            events.clear()

            class _Ctx:
                async def subscribe(self, _name, _params):
                    return sub_factory()

            raw = type("Raw", (), {
                "series": {"timeframe": "5m"},
                "instrument": BTC,
                "hub": type("Hub", (), {"market": type("M", (), {"ctx": _Ctx()})()})(),
                "columns": {"time": []},
                "key": "k",
            })()
            sess = FootprintAlertSession(raw, raw, {}, events.append)
            await sess.run()
            assert len(events) == 1 and events[0]["op"] == "error"

    asyncio.run(scenario())


# ── Item 10 backend: feeds.py, calc_bars_count, warmup coalescing & MT5 symbol parsing ──


def test_feeds_failed_fill_zero_bar_filling_eof_and_retry(tmp_path):
    async def scenario():
        market = FakeMarket()
        app = make(tmp_path, market)
        feed = await app.hub.acquire(BTC, series_of(BTC))
        session = await market.session(BTC["instrumentId"])

        replaced_calls = 0

        class _Listener:
            def on_replaced(self, _f):
                nonlocal replaced_calls
                replaced_calls += 1

            def on_status(self, _f):
                pass

        feed.listeners.append(_Listener())

        # 0-bar filling page must NOT trigger on_replaced or set ready/whole.
        session.replace([], fill="filling")
        await session.drained()
        assert replaced_calls == 0 and not feed.ready.is_set() and not feed.whole.is_set()

        # fill.state == "failed" with 0 bars must NOT set whole=True.
        session.replace([], fill="failed")
        await session.drained()
        assert not feed.whole.is_set()

        # Clean stream EOF transitions feed to failed and sets _ended.
        await session.close()
        await settle(lambda: feed._ended and feed.status is not None and feed.status["state"] == "failed")

        # retry() re-subscribes an _ended feed.
        before_count = len(market.sessions)
        await feed.retry()
        assert len(market.sessions) == before_count + 1
        assert not feed._ended

        await app.hub.release(feed)
        await app.close()

    asyncio.run(scenario())


def test_calc_bars_count_limits_secondary_start_and_mt5_rpartition_parsing(tmp_path):
    try:
        from modules.chart.backend.pine.feed import TalyxFeed, TalyxFeedConfig

        tf = TalyxFeed(config=TalyxFeedConfig(directory=str(tmp_path)))
        tf.symbol = "MT5:MetaQuotes-Demo:EURUSD"
        tf.timeframe = "15"
        info = tf.update_symbol_info()
        assert info.prefix == "MT5:MetaQuotes-Demo"
        assert info.ticker == "EURUSD"
    finally:
        _purge_pyne_import_hook()

    # calc_bars_count propagates into PineEngine.need() to bound secondary start time.
    async def scenario():
        engine = PineEngine(tmp_path / "logs")
        rows = bars(500, 1)
        engine.set_series("s", SYMINFO, columns(rows), None)
        requested_starts: list[int | None] = []

        def supply(symbol, timeframe, start):
            requested_starts.append(start)
            return lambda: None

        engine.supply = supply
        fake_worker = type("W", (), {"secondaries": set()})()
        fake_inst = type("I", (), {"key": "s"})()

        engine.need(fake_worker, ("OKX:ETHUSDT", "60"), fake_inst, calc_bars_count=50)
        assert requested_starts == [rows[-50]["time"]]

        # Without calc_bars_count, start is bar 0 (earlier -> replaces supply).
        engine.need(fake_worker, ("OKX:ETHUSDT", "60"), fake_inst, calc_bars_count=None)
        assert requested_starts[-1] == rows[0]["time"]
        await engine.close()

    asyncio.run(scenario())


@pytest.mark.slow
def test_warmup_initial_forming_bar_watchdog_pending_and_coalescing(tmp_path):
    async def scenario():
        engine = PineEngine(tmp_path / "logs")
        rows = bars(40, 1)
        # Start with an initial forming bar.
        engine.set_series("s", SYMINFO, columns(rows[:39]), rows[39])
        src = (
            '"""@pyne"""\n'
            'from pynecore.lib import close, plot, script\n\n'
            '@script.indicator("Fast")\n'
            'def main():\n'
            '    plot(close, "c")\n'
        )
        defn = project(tmp_path / "fast", {"main.py": src})
        collector = Collector()
        inst = await engine.attach("s", defn, {}, collector)
        await collector.wait(2)  # replace + initial update
        # Initial forming bar update must NOT underflow or mis-pop live pending entries.
        assert len(inst.pending) == 0

        # Send multiple live forming ticks back-to-back -> pending drains back to 0 cleanly.
        for i in range(5):
            engine.bar("s", {**rows[39], "close": rows[39]["close"] + i + 1}, False, seq=i + 1)
        await settle(lambda: len(inst.pending) == 0)
        assert inst.output is not None
        await engine.close()

    asyncio.run(scenario())


def test_inspect_script_outputs_handles_duplicates_and_empty_titles(tmp_path):
    p = tmp_path / "ind.py"
    p.write_text(
        '"""@pyne"""\n'
        'from pynecore.lib import close, plot, script\n'
        '@script.indicator("T")\n'
        'def main():\n'
        '    plot(close, "")\n'
        '    plot(close, "MA")\n'
        '    plot(close, "MA")\n',
        encoding="utf-8",
    )
    outputs, dynamic = inspect_script_outputs(p)
    assert not dynamic
    assert outputs == {"", "MA", "MA 0"}


def test_sound_upload_route_validation(tmp_path):
    async def scenario():
        app = make(tmp_path, FakeMarket())
        encoded = base64.b64encode(_sine_wav(0.2)).decode("ascii")
        entry = await app.upload_sound("w1", SoundUpload(name="Ping 2", data=encoded))
        assert entry["name"] == "Ping 2" and entry["id"].startswith("custom:")
        listed = await app.list_sounds("w1", None)
        assert any(s["id"] == entry["id"] for s in listed["sounds"])
        await app.close()

    asyncio.run(scenario())


def test_split_symbol_handles_mt5_and_crypto_derivatives():
    from modules.chart.backend.pine.symbols import split_symbol

    assert split_symbol("MT5:MetaQuotes-Demo:EURUSD") == ("MT5:MetaQuotes-Demo", "EURUSD")
    assert split_symbol("mt5:ICMarkets-Live:BTCUSD.m") == ("mt5:ICMarkets-Live", "BTCUSD.m")
    assert split_symbol("OKX:BTC/USDT:USDT") == ("OKX", "BTC/USDT:USDT")
    assert split_symbol("OKX:BTC/USDT") == ("OKX", "BTC/USDT")
    assert split_symbol("AAPL") == ("", "AAPL")


def test_pins_handle_identical_content_under_two_different_filenames(tmp_path):
    """P0 regression: two user indicators sharing the same SHA-256 digest must both exist in pinned_code/<digest>/."""
    from modules.chart.backend.pine.indicators import Catalog, Pins

    user_dir = tmp_path / "user_ind"
    (user_dir / "sub").mkdir(parents=True)
    src = (
        '"""@pyne"""\n'
        'from pynecore.lib import close, plot, script\n\n'
        '@script.indicator("Same")\n'
        'def main():\n'
        '    plot(close, "v")\n'
    )
    (user_dir / "ind.py").write_text(src, encoding="utf-8")
    (user_dir / "sub" / "ind.py").write_text(src, encoding="utf-8")
    catalog = Catalog(None, user_dir)
    pins = Pins(catalog, tmp_path / "pinned")
    d1 = pins.pin({"source": "user", "id": "ind.py"})
    d2 = pins.pin({"source": "user", "id": "sub/ind.py"})
    assert d1 == d2
    defn_a, changed_a = pins.definition({"source": "user", "id": "ind.py"}, d1)
    defn_b, changed_b = pins.definition({"source": "user", "id": "sub/ind.py"}, d2)
    assert not changed_a and not changed_b
    assert defn_a.path.is_file() and defn_a.path.name == "ind.py"
    assert defn_b.path.is_file() and defn_b.path.parent.name == "sub"


def test_diagnose_source_checks_second_operand_on_shared_indicator_tap():
    """P1 regression: diagnose_source must detect missing_output on right/right2 operands sharing a tap."""
    from modules.chart.backend.alert_health import diagnose_source
    from modules.chart.backend.alerting import tap_key

    op_left = {"kind": "indicator", "definition": {"source": "user", "id": "macd.py"}, "params": {}, "output": "MACD"}
    op_right = {"kind": "indicator", "definition": {"source": "user", "id": "macd.py"}, "params": {}, "output": "Signal"}
    key = tap_key(op_left)
    assert key == tap_key(op_right)

    fake_tap = type("Tap", (), {
        "restarting": False, "ready": True, "operand": op_left,
        "values": {"MACD": [1.0]}, "meta_ids": {"MACD"},
    })()
    fake_feed = type("Feed", (), {"status": {"state": "live"}, "_ended": False, "_closed": False})()
    fake_watching = type("Watching", (), {"watch": type("W", (), {"feed": fake_feed})(), "taps": {key: fake_tap}})()
    alert = {"conditions": [{"left": op_left, "op": "crossing_up", "right": op_right}]}
    action, info = diagnose_source(alert, [fake_watching], tap_key)
    assert action == "source"
    assert info is not None and info["code"] == "missing_output"
    assert "Signal" in info["message"]


def test_truncated_wav_alignment_and_60s_loop_render():
    """Truncated odd-byte WAV does not raise ValueError and 60s loop render produces exact length."""
    wav = _sine_wav(0.25)
    pcm = decode_wav_bytes(wav[:-1])
    assert len(pcm.frames) % 2 == 0 and len(pcm.frames) > 0
    rendered = render_pcm(pcm, volume=0.5, duration=60.0)
    assert len(rendered) == 60 * pcm.sample_rate * 2


@pytest.mark.timing
def test_60s_loop_render_stays_under_100ms():
    wav = _sine_wav(0.25)
    pcm = decode_wav_bytes(wav)
    t0 = time.perf_counter()
    rendered = render_pcm(pcm, volume=0.5, duration=60.0)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert len(rendered) == 60 * pcm.sample_rate * 2
    assert elapsed_ms < 100.0, f"60s loop render took {elapsed_ms:.1f} ms"
