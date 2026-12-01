"""The voice toggle: Piper (the better voice) by default, the basic pyttsx3
voice with voice.ttsEngine = "basic" or when Piper can't be used."""

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import TempConfig

try:
    import voice
    HAVE_DEPS = True
except Exception:          # discord.py / voice deps not installed
    HAVE_DEPS = False


class _Stub:
    mode = "casual"
    profile_name = "casual"


@unittest.skipUnless(HAVE_DEPS, "voice deps missing")
class EngineChoice(unittest.TestCase):
    def make(self, drop_engine=False, **vcfg):
        def tweak(c):
            c["voice"].update(vcfg)
            if drop_engine:
                c["voice"].pop("ttsEngine", None)   # an older config.json without the setting
        tc = TempConfig(tweak)
        tc.start()
        self.addCleanup(tc.stop)
        with contextlib.redirect_stdout(io.StringIO()):
            vm = voice.VoiceManager(_Stub(), None, None)
        vm._synthesize_basic = mock.Mock(return_value="basic.wav")
        vm._synthesize_piper = mock.Mock(return_value="piper.wav")
        return vm

    def test_piper_by_default(self):
        for kwargs in ({"drop_engine": True}, {"ttsEngine": None}, {"ttsEngine": ""}):
            with self.subTest(**kwargs):
                vm = self.make(**kwargs)
                if kwargs.get("drop_engine"):
                    self.assertNotIn("ttsEngine", vm._vcfg)
                self.assertEqual(vm._synthesize("hi"), "piper.wav")
                vm._synthesize_basic.assert_not_called()

    def test_example_config_uses_piper(self):
        from helpers import EXAMPLE
        self.assertEqual(EXAMPLE["voice"]["ttsEngine"], "piper")

    def test_basic_still_available(self):
        vm = self.make(ttsEngine="basic")
        self.assertEqual(vm._synthesize("hi"), "basic.wav")
        vm._synthesize_piper.assert_not_called()

    def test_toggle_value_case_insensitive(self):
        vm = self.make(ttsEngine="Piper")
        self.assertEqual(vm._synthesize("hi"), "piper.wav")

    def test_piper_failure_falls_back_to_basic(self):
        vm = self.make(ttsEngine="piper")
        vm._synthesize_piper.side_effect = RuntimeError("no internet")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(vm._synthesize("hi"), "basic.wav")
        self.assertIn("basic voice", out.getvalue())

    def test_empty_piper_render_falls_back_to_basic(self):
        vm = self.make(ttsEngine="piper")
        vm._synthesize_piper.return_value = None
        self.assertEqual(vm._synthesize("hi"), "basic.wav")


@unittest.skipUnless(HAVE_DEPS, "voice deps missing")
class PiperVoiceLoading(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        tc = TempConfig(lambda c: c["voice"].update(ttsEngine="piper", piperVoice="en_US-test-low",
                                                    piperVoiceDir=self.dir.name))
        tc.start()
        self.addCleanup(tc.stop)
        with contextlib.redirect_stdout(io.StringIO()):
            self.vm = voice.VoiceManager(_Stub(), None, None)

    def fake_download(self, name, folder):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{name}.onnx").write_bytes(b"model")
        (folder / f"{name}.onnx.json").write_text("{}")

    def test_never_loads_on_the_speaking_thread(self):
        # not loaded yet: start the background load and raise at once, so the
        # line uses the basic voice instead of waiting for a download
        with mock.patch.object(voice.threading, "Thread") as thread:
            with self.assertRaises(RuntimeError):
                self.vm._ready_piper_voice(self.vm._vcfg)
            with self.assertRaises(RuntimeError):
                self.vm._ready_piper_voice(self.vm._vcfg)
        thread.assert_called_once()                 # one load at a time
        self.assertEqual(thread.call_args.kwargs["target"], self.vm._load_piper)

    def test_background_load_downloads_once_then_voice_is_ready(self):
        loaded = object()
        folder = Path(self.dir.name)
        with mock.patch.object(voice.VoiceManager, "_download_piper_voice",
                               side_effect=self.fake_download) as dl, \
                mock.patch("piper.PiperVoice.load", return_value=loaded) as load, \
                contextlib.redirect_stdout(io.StringIO()):
            self.vm._load_piper("en_US-test-low", folder)
            self.vm._load_piper("en_US-test-low", folder)     # files there now: no new download
        dl.assert_called_once()
        load.assert_called_with(folder / "en_US-test-low.onnx")
        self.assertIs(self.vm._ready_piper_voice(self.vm._vcfg), loaded)
        self.assertFalse(self.vm._piper_loading)

    def test_failed_load_is_not_retried_right_away(self):
        with mock.patch.object(voice.VoiceManager, "_download_piper_voice",
                               side_effect=OSError("offline")), \
                contextlib.redirect_stdout(io.StringIO()):
            self.vm._load_piper("en_US-test-low", Path(self.dir.name))
        self.assertEqual(self.vm._piper_failed[0], "en_US-test-low")
        with mock.patch.object(voice.threading, "Thread") as thread:
            self.vm.warm_up_tts()                     # within PIPER_RETRY_SECONDS: no new attempt
        thread.assert_not_called()

    def test_interrupted_download_leaves_no_half_file(self):
        def broken(name, folder):
            (folder / f"{name}.onnx").write_bytes(b"half")
            raise OSError("connection reset")
        with mock.patch("piper.download_voices.download_voice", side_effect=broken), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(OSError):
                voice.VoiceManager._download_piper_voice("en_US-test-low", Path(self.dir.name))
        self.assertEqual(os.listdir(self.dir.name), [])


if __name__ == "__main__":
    unittest.main()
