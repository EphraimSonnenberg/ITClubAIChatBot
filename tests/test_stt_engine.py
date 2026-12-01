"""Speech recognition: Parakeet by default, Vosk with voice.sttEngine =
"vosk" or when Parakeet can't be loaded."""

import contextlib
import io
import sys
import unittest
from types import SimpleNamespace as NS
from unittest import mock

import numpy as np

from helpers import TempConfig

try:
    import voice
    HAVE_DEPS = True
except Exception:          # discord.py / voice deps not installed
    HAVE_DEPS = False


class _Stub:
    mode = "casual"
    profile_name = "casual"


def make_manager(test, drop_engine=False, **vcfg):
    def tweak(c):
        c["voice"].update(vcfg)
        if drop_engine:
            c["voice"].pop("sttEngine", None)   # an older config.json without the setting
    tc = TempConfig(tweak)
    tc.start()
    test.addCleanup(tc.stop)
    with contextlib.redirect_stdout(io.StringIO()):
        return voice.VoiceManager(_Stub(), None, None)


class FakeRecognizer:
    def __init__(self, text="vosk words"):
        self.fed, self.text = [], text

    def AcceptWaveform(self, data):
        self.fed.append(data)

    def FinalResult(self):
        return '{"text": "%s"}' % self.text


@unittest.skipUnless(HAVE_DEPS, "voice deps missing")
class EngineChoice(unittest.TestCase):
    def test_parakeet_by_default(self):
        for kwargs in ({"drop_engine": True}, {"sttEngine": None}, {"sttEngine": "Parakeet"}):
            with self.subTest(**kwargs):
                self.assertTrue(make_manager(self, **kwargs).use_parakeet())

    def test_example_config_uses_parakeet(self):
        from helpers import EXAMPLE
        self.assertEqual(EXAMPLE["voice"]["sttEngine"], "parakeet")

    def test_vosk_still_available(self):
        self.assertFalse(make_manager(self, sttEngine="vosk").use_parakeet())


@unittest.skipUnless(HAVE_DEPS, "voice deps missing")
class Transcribe(unittest.TestCase):
    AUDIO = (np.ones(16000) * 1000).astype(np.int16)

    def test_parakeet_gets_float_audio(self):
        vm = make_manager(self)
        model = mock.Mock()
        model.recognize.return_value = "Hey Steve."
        vm._get_parakeet = mock.Mock(return_value=model)
        self.assertEqual(vm.transcribe(self.AUDIO), "Hey Steve.")
        samples = model.recognize.call_args.args[0]
        self.assertEqual(samples.dtype, np.float32)
        self.assertAlmostEqual(float(samples[0]), 1000 / 32768)
        self.assertEqual(model.recognize.call_args.kwargs["sample_rate"], 16000)

    def test_falls_back_to_vosk(self):
        vm = make_manager(self)
        vm._get_parakeet = mock.Mock(return_value=None)
        rec = FakeRecognizer()
        vm.new_recognizer = mock.Mock(return_value=rec)
        self.assertEqual(vm.transcribe(self.AUDIO), "vosk words")
        self.assertEqual(rec.fed, [self.AUDIO.tobytes()])


@unittest.skipUnless(HAVE_DEPS, "voice deps missing")
class ParakeetLoading(unittest.TestCase):
    def load(self, vm, load_model):
        fake = NS(load_model=load_model)
        with mock.patch.dict(sys.modules, {"onnx_asr": fake}), \
                contextlib.redirect_stdout(io.StringIO()):
            return vm._get_parakeet()

    def test_loads_once_int8(self):
        vm = make_manager(self)
        load_model = mock.Mock(return_value="model")
        self.assertEqual(self.load(vm, load_model), "model")
        self.assertEqual(self.load(vm, load_model), "model")
        load_model.assert_called_once_with(voice.DEFAULT_PARAKEET_MODEL, quantization="int8")

    def test_failed_load_not_retried_right_away(self):
        vm = make_manager(self)
        load_model = mock.Mock(side_effect=OSError("offline"))
        self.assertIsNone(self.load(vm, load_model))
        self.assertIsNone(self.load(vm, load_model))
        load_model.assert_called_once()
        # ...but is tried again after the retry window
        name, at = vm._parakeet_failed
        vm._parakeet_failed = (name, at - voice.PARAKEET_RETRY_SECONDS - 1)
        load_model.side_effect, load_model.return_value = None, "model"
        self.assertEqual(self.load(vm, load_model), "model")

    def test_warm_up_only_when_parakeet_is_on(self):
        for engine, starts in (("parakeet", True), ("vosk", False)):
            with self.subTest(engine=engine), mock.patch.object(voice.threading, "Thread") as thread:
                vm = make_manager(self, sttEngine=engine)
                thread.reset_mock()
                vm.warm_up_stt()
                self.assertEqual(thread.called, starts)


@unittest.skipUnless(HAVE_DEPS, "voice deps missing")
class FeedLoop(unittest.TestCase):
    """UserAudioBuffer: one utterance in, one transcript out."""

    def run_utterance(self, engine):
        vm = make_manager(self, sttEngine=engine)
        model = mock.Mock()
        model.recognize.return_value = " parakeet words "
        vm._get_parakeet = mock.Mock(return_value=model)
        rec = FakeRecognizer()
        vm.new_recognizer = mock.Mock(return_value=rec)
        vm.save_debug = mock.Mock()
        heard = []
        vm.on_transcript = lambda name, text, vc, started: heard.append(text)
        with mock.patch.object(voice.threading, "Thread"):       # drive the loop by hand
            buf = voice.UserAudioBuffer(NS(display_name="Sam"), vm, None)
        chunk = np.ones(24000, dtype=np.float32) * 1000            # 0.5 s at 48 kHz
        for item in [("audio", chunk), ("audio", chunk), ("final", 0.0)]:
            buf._q.put(item)
        buf._q.put(("stop", None))
        get = buf._q.get
        def get_or_stop():
            item = get()
            if item[0] == "stop":
                raise SystemExit
            return item
        buf._q.get = get_or_stop
        with self.assertRaises(SystemExit), contextlib.redirect_stdout(io.StringIO()):
            buf._feed_loop()
        return vm, model, rec, heard

    def test_parakeet_transcribes_the_whole_utterance(self):
        vm, model, rec, heard = self.run_utterance("parakeet")
        self.assertEqual(heard, ["parakeet words"])
        self.assertEqual(len(model.recognize.call_args.args[0]), 16000)   # both chunks, at 16 kHz
        vm.new_recognizer.assert_not_called()

    def test_vosk_is_fed_while_they_talk(self):
        vm, model, rec, heard = self.run_utterance("vosk")
        self.assertEqual(heard, ["vosk words"])
        self.assertEqual(len(rec.fed), 2)
        vm.new_recognizer.assert_called_once()
        vm._get_parakeet.assert_not_called()


if __name__ == "__main__":
    unittest.main()
