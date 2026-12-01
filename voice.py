"""Discord voice: join a channel, transcribe each user locally (Parakeet by
default, or Vosk), reply through the AI, and speak the reply back (Piper or
pyttsx3) + ffmpeg.

Ported from Steve-pt2/discord_bot.py, but self-contained - no voice_server,
transcription runs in-process.
"""

import asyncio
import json
import os
import queue
import re
import shutil
import tempfile
import threading
import time
import wave
from pathlib import Path

# Wake word: only reply to utterances that actually address Steve -
# "steve", "hey steve", "ok steve", etc. Also catches the most common
# Vosk mishearings of the name.
WAKE_RE = re.compile(r"\b(hey |ok |okay )?(steve|steven|stevie)\b", re.IGNORECASE)

import numpy as np
import discord
import discord.opus as _opus

from state import BASE, load_config, update_config

# Swallow corrupted Opus packets instead of crashing the receive thread
_orig_decode = _opus.Decoder.decode
_decode_stats = {"ok": 0, "fail": 0}

def _safe_decode(self, data, *, fec=False):
    try:
        pcm = _orig_decode(self, data, fec=fec)
        _decode_stats["ok"] += 1
        return pcm
    except _opus.OpusError as e:
        _decode_stats["fail"] += 1
        n = _decode_stats["fail"]
        if n <= 10 or n % 100 == 0:
            head = data[:8].hex() if data else None
            print(f"[voice-dbg] opus decode FAIL #{n} (ok={_decode_stats['ok']}): "
                  f"{e} | len={len(data) if data else None} head={head}")
        return b"\x00" * (960 * 2 * 2)

_opus.Decoder.decode = _safe_decode

from discord.ext import voice_recv  # noqa: E402  (import after opus patch)

# Discord voice is end-to-end encrypted (DAVE) and the server refuses
# non-E2EE clients (close code 4017), but voice_recv predates E2EE: it hands
# the opus decoder frames that are still DAVE-encrypted. discord.py already
# maintains a davey session for *sending* - reuse it to decrypt what we
# receive, right before opus decode.
try:
    import davey as _davey
    from discord.ext.voice_recv import opus as _vr_opus

    _orig_decode_packet = _vr_opus.PacketDecoder._decode_packet
    _dave_dbg = {"ok": 0, "fail": 0}

    def _dave_decode_packet(self, packet):
        try:
            data = getattr(packet, "decrypted_data", None)
            if packet and data and not packet.is_silence():
                vc = self.sink.voice_client
                st = vc._connection
                sess = getattr(st, "dave_session", None)
                if sess is not None and getattr(st, "dave_protocol_version", 0) > 0:
                    uid = vc._get_id_from_ssrc(self.ssrc)
                    if uid:
                        packet.decrypted_data = bytes(
                            sess.decrypt(uid, _davey.MediaType.audio, bytes(data)))
                        _dave_dbg["ok"] += 1
        except Exception as e:
            _dave_dbg["fail"] += 1
            n = _dave_dbg["fail"]
            if n <= 5 or n % 200 == 0:
                print(f"[voice-dbg] DAVE decrypt fail #{n} (ok={_dave_dbg['ok']}): {e}")
        return _orig_decode_packet(self, packet)

    _vr_opus.PacketDecoder._decode_packet = _dave_decode_packet
    print("[voice] DAVE E2EE receive decryption enabled")
except Exception as _e:
    print(f"[voice] DAVE receive patch failed: {_e}")

# Phrases STT engines produce on silence/noise - never worth replying to
_BASE_HALLUCINATIONS = {
    "subtitles by the amara.org community", "subtitles by amara.org",
    "transcribed by the amara.org community", "captions by the amara.org community",
    "i'm not sure", "i don't know", "i'm going to go", "i'm going to take a look",
    "for more information, visit www.fema.org", "www.movieweb.com",
    "i love you", "the", "a", "uh", "um", "huh", "hmm", "but",
}


class UserAudioBuffer:
    """Collects one user's 48kHz stereo PCM into utterances and transcribes
    each one. A silence timer closes the utterance (Discord stops sending
    packets when a user goes quiet). Parakeet transcribes the whole
    utterance then (well under a second); Vosk is fed WHILE they talk."""

    SOURCE_RATE = 48000
    TARGET_RATE = 16000
    CHANNELS = 2
    FEED_SAMPLES = 24000     # resample + feed every 0.5s of audio
    MAX_UTTERANCE = 48000 * 60

    def __init__(self, user, manager, vc):
        self.user = user
        self.manager = manager
        self.vc = vc
        self.speaking = False
        self._timer = None
        self._chunk = []         # 48k mono frames awaiting the next feed
        self._chunk_len = 0
        self._utt_len = 0
        self._q = queue.Queue()
        threading.Thread(target=self._feed_loop, daemon=True).start()

    @property
    def name(self):
        return getattr(self.user, "display_name", None) or str(self.user)

    def push(self, pcm_bytes):
        if self.manager.speaking:      # drop audio while Steve is talking
            if self.speaking:
                self._abort()
            return
        audio = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32)
        if len(audio) % self.CHANNELS == 0:
            audio = audio.reshape(-1, self.CHANNELS).mean(axis=1)
        energy = np.sqrt(np.mean(audio ** 2)) if len(audio) else 0
        loud = energy > self.manager.energy_threshold

        if self.speaking:
            # mid-utterance: keep EVERY frame (quiet ones too) so the audio
            # stays continuous - dropping them garbles transcription
            self._append(audio)
            if loud:                    # only loud frames push the deadline back
                self._reset_timer()
        elif loud:
            print(f"[voice] speech from {self.name} (energy={energy:.0f})")
            self.speaking = True
            self._append(audio)
            self._reset_timer()

    def _append(self, audio):
        self._chunk.append(audio)
        self._chunk_len += len(audio)
        self._utt_len += len(audio)
        if self._chunk_len >= self.FEED_SAMPLES:
            self._q.put(("audio", np.concatenate(self._chunk)))
            self._chunk, self._chunk_len = [], 0
        if self._utt_len > self.MAX_UTTERANCE:
            self._on_silence()          # cap - flush runaway utterances

    def _reset_timer(self):
        if self._timer:
            self._timer.cancel()
        self._timer = threading.Timer(self.manager.pause_threshold, self._on_silence)
        self._timer.daemon = True
        self._timer.start()

    def _abort(self):
        if self._timer:
            self._timer.cancel()
            self._timer = None
        self._chunk, self._chunk_len, self._utt_len = [], 0, 0
        self.speaking = False
        self._q.put(("abort", None))

    def _on_silence(self):
        self._timer = None
        self.speaking = False
        if self._chunk:
            self._q.put(("audio", np.concatenate(self._chunk)))
            self._chunk, self._chunk_len = [], 0
        self._utt_len = 0
        self._q.put(("final", time.monotonic()))

    def _prep(self, audio48):
        """48k mono float -> 16k int16 for the speech model."""
        try:
            from scipy.signal import resample_poly
            audio = resample_poly(audio48, 1, 3)
        except ImportError:
            n = int(len(audio48) * self.TARGET_RATE / self.SOURCE_RATE)
            audio = np.interp(np.linspace(0, len(audio48) - 1, n),
                              np.arange(len(audio48)), audio48)
        audio = audio - np.mean(audio)
        return np.clip(audio, -32768, 32767).astype(np.int16)

    def _feed_loop(self):
        rec, chunks = None, []      # rec: a Vosk recognizer fed as they talk, or None
        while True:
            kind, data = self._q.get()
            try:
                if kind == "audio":
                    x = self._prep(data)
                    if not chunks and not self.manager.use_parakeet():
                        rec = self.manager.new_recognizer()
                    if rec is not None:
                        rec.AcceptWaveform(x.tobytes())
                    chunks.append(x)
                elif kind == "abort":
                    rec, chunks = None, []
                elif kind == "final":
                    audio = np.concatenate(chunks) if chunks else None
                    if audio is not None and len(audio) >= self.TARGET_RATE // 2:
                        t0 = time.monotonic()
                        text = self.manager.transcribe(audio, rec).strip()
                        self.manager.save_debug(audio)
                        print(f"[timing] transcribe {time.monotonic()-t0:.2f}s "
                              f"(utterance {len(audio)/self.TARGET_RATE:.1f}s)")
                        self.manager.on_transcript(self.name, text, self.vc, data)
                    rec, chunks = None, []
            except Exception as e:
                print(f"[voice] feed error ({self.name}): {e}")
                rec, chunks = None, []


class TranscriptionSink(voice_recv.AudioSink):
    def __init__(self, manager, vc, bot_user_id):
        super().__init__()
        self.manager = manager
        self.vc = vc
        self.bot_user_id = bot_user_id
        self.buffers = {}
        self._last_seq = {}

    def wants_opus(self):
        return False

    def write(self, user, data):
        if user is None or user.id == self.bot_user_id:
            return
        try:
            pkt = data.packet
            kind = type(pkt).__name__
            seq = getattr(pkt, "sequence", -1)
            last = self._last_seq.get(user.id)
            if kind != "RTPPacket" or (last is not None and seq != last + 1):
                print(f"[voice-dbg] {user.display_name}: {kind} seq {last}->{seq}"
                      + (" SILENCE" if pkt.is_silence() else ""))
            self._last_seq[user.id] = seq

            buf = self.buffers.get(user.id)
            if buf is None:
                print(f"[voice] now listening to: {user.display_name}")
                buf = self.buffers[user.id] = UserAudioBuffer(user, self.manager, self.vc)
            buf.push(data.pcm)
        except Exception as e:
            print(f"[voice] sink error: {e}")

    def cleanup(self):
        self.buffers.clear()


# a soundboard sound in the middle of a reply: Steve waits this long after
# starting it before he talks again (Discord doesn't say how long a sound is;
# they're 5 seconds at most, most of the punch is in the first second or two)
SOUND_GAP = 2.0


# the default "better voice": Piper, a local neural TTS (voice.ttsEngine =
# "piper", or unset). voice.ttsEngine = "basic" gets the old pyttsx3 voice.
# Voices are downloaded once into voice.piperVoiceDir; the list is at
# https://rhasspy.github.io/piper-samples/
DEFAULT_PIPER_VOICE = "en_US-kusal-medium"
PIPER_RETRY_SECONDS = 300   # after Piper fails to load, use the basic voice this long before retrying

# the default speech recognition: NVIDIA Parakeet TDT (voice.sttEngine =
# "parakeet", or unset), run locally with onnx-asr. Far better than Vosk at
# accents, cheap mics and casual speech - on accented conversation over
# Discord-quality audio it got 22% of words wrong vs Vosk gigaspeech's 37%,
# and runs ~18x faster than real time on a CPU. The int8 model (~670 MB) is
# downloaded once from Hugging Face. voice.sttEngine = "vosk" gets the old
# streaming Vosk recognizer, which is also the fallback if Parakeet can't load.
DEFAULT_PARAKEET_MODEL = "nemo-parakeet-tdt-0.6b-v3"
PARAKEET_RETRY_SECONDS = 300   # after Parakeet fails to load, use Vosk this long before retrying


def install_path(path):
    """A path from config.json: absolute as given, otherwise relative to the
    Steve install folder."""
    return Path(path) if os.path.isabs(path) else (BASE / path).resolve()


class SoundCue:
    """A soundboard sound waiting its turn in the TTS queue."""

    def __init__(self, name, pause=0.0):
        self.name = name        # the sound the AI picked
        self.pause = pause      # seconds to let it play before the next speech


class ClipCue:
    """A downloaded sound clip (a MyInstants sound) that Steve plays through
    his own voice connection, waiting its turn in the TTS queue."""

    def __init__(self, path):
        self.path = path


def clip_options(dcfg):
    """ffmpeg output options for a sound clip: cut it short and turn it down
    (meme sounds are often long or very loud)."""
    def num(key, default, low, high):
        try:
            return min(high, max(low, float(dcfg.get(key, default))))
        except (TypeError, ValueError):
            return default
    return (f"-t {num('myInstantsMaxSeconds', 10, 1, 60):g} "
            f"-af volume={num('myInstantsVolume', 0.5, 0.05, 2):g}")


class VoiceManager:
    """One per bot: vosk model, TTS queue, hallucination list, join/leave."""

    def __init__(self, state, brain, broadcaster):
        self.state = state
        self.brain = brain
        self.broadcaster = broadcaster
        self.loop = None                 # bot's event loop, set on join
        self.speaking = False
        self.reconnect_flags = {}        # guild_id -> bool
        self.targets = {}                # guild_id -> channel Steve should be in
        self._loops = {}                 # guild_id -> its one reconnect task
        self.last_transcription = {}     # display name -> last raw text
        # soundboard hooks, set by discord_bot: sound names the AI may pick
        # for a reply (async, guild -> list or None), and playing its pick
        # (async, guild + sound name)
        self.sound_names = None
        self.play_sound = None
        self._model = None
        self._model_lock = threading.Lock()
        self._parakeet = None             # (model name, loaded onnx-asr model)
        self._parakeet_lock = threading.Lock()
        self._parakeet_failed = None      # (model name, monotonic time it last failed to load)
        self._tts_queue = queue.Queue()
        self._tts_engine = None           # lazily-created, reused pyttsx3 engine (see _get_tts_engine)
        self._piper = None                # (voice name, loaded PiperVoice)
        self._piper_lock = threading.Lock()
        self._piper_loading = False       # a background download/load is running
        self._piper_failed = None         # (voice name, monotonic time it last failed to load)
        self.hallucinations = set(_BASE_HALLUCINATIONS)
        for p in load_config().get("discord", {}).get("customHallucinations", []):
            self.hallucinations.add(p.lower().strip())
        threading.Thread(target=self._tts_worker, daemon=True).start()

    # ---- config shortcuts ----
    @property
    def _vcfg(self):
        return load_config().get("voice", {})

    @property
    def energy_threshold(self):
        return float(self._vcfg.get("energyThreshold", 200))

    @property
    def pause_threshold(self):
        return float(self._vcfg.get("pauseThreshold", 1.5))

    # ---- join / leave ----
    async def join(self, channel, bot):
        """Go to `channel` and stay there: it becomes this server's target,
        and the server's single reconnect loop brings Steve back to it if
        the connection drops."""
        self.loop = asyncio.get_running_loop()
        self.warm_up_tts()
        self.warm_up_stt()
        gid = channel.guild.id
        self.targets[gid] = channel
        self.reconnect_flags[gid] = True
        vc = await self._connect(channel, bot)
        task = self._loops.get(gid)
        if task is None or task.done():
            self._loops[gid] = bot.loop.create_task(self._reconnect_loop(bot, channel.guild))
        return vc

    async def _connect(self, channel, bot):
        # one voice channel per server: leave any other channel in THIS
        # server, but stay in the other servers' channels
        for vc in list(bot.voice_clients):
            if vc.guild == channel.guild:
                await vc.disconnect(force=True)
        vc = await channel.connect(cls=voice_recv.VoiceRecvClient)
        vc.listen(TranscriptionSink(self, vc, bot.user.id))
        print(f"[voice] joined {channel.name} ({channel.id})")
        await self._set_channel_status(channel, "🎙️ Steve is listening")
        return vc

    async def leave(self, guild):
        self.reconnect_flags[guild.id] = False
        self.targets.pop(guild.id, None)
        if guild.voice_client:
            channel = guild.voice_client.channel
            await guild.voice_client.disconnect(force=True)
            if channel:
                await self._set_channel_status(channel, "")

    async def _set_channel_status(self, channel, status):
        """Best-effort: set the voice channel's status text (needs the 'Set
        Voice Channel Status' permission). Silently no-ops if the discord.py
        version doesn't support it or the bot lacks permission."""
        try:
            await channel.edit(status=status)
        except Exception as e:
            print(f"[voice] couldn't set channel status (needs 'Set Voice "
                  f"Channel Status' permission + a recent discord.py): {e}")

    async def _reconnect_loop(self, bot, guild):
        """One per server. Reconnects to the server's CURRENT target if the
        connection drops - never to a channel from an earlier join. If
        someone drags Steve to another channel, that becomes the target."""
        await asyncio.sleep(5)
        while self.reconnect_flags.get(guild.id, False):
            target = self.targets.get(guild.id)
            if target is None:
                break
            vc = discord.utils.get(bot.voice_clients, guild=guild)
            if vc is not None and vc.is_connected():
                here = getattr(vc, "channel", None)
                if here is not None and here.id != target.id:
                    self.targets[guild.id] = here          # moved by someone: follow
            else:
                print(f"[voice] dropped - reconnecting to {target.name}...")
                try:
                    await self._connect(target, bot)
                except Exception as e:
                    print(f"[voice] reconnect failed: {e}")
                    await asyncio.sleep(10)
                    continue
            await asyncio.sleep(5)

    # ---- transcription ----
    def _get_model(self):
        with self._model_lock:
            if self._model is None:
                from vosk import Model, SetLogLevel
                SetLogLevel(-1)
                path = self._vcfg.get("voskModelPath", "")
                p = install_path(path) if path else path
                if not p or not os.path.isdir(str(p)):
                    # fallback: model folder shipped alongside the code (VM installs)
                    local = BASE / "vosk-model-en-us-0.42-gigaspeech"
                    if local.is_dir():
                        p = local
                print(f"[voice] loading vosk model: {p}")
                self._model = Model(str(p))
                print("[voice] vosk model ready")
            return self._model

    def new_recognizer(self):
        from vosk import KaldiRecognizer
        return KaldiRecognizer(self._get_model(), 16000)

    def use_parakeet(self, vcfg=None):
        vcfg = self._vcfg if vcfg is None else vcfg
        return str(vcfg.get("sttEngine") or "parakeet").lower() == "parakeet"

    def transcribe(self, audio16, rec=None):
        """Text of one whole utterance (16 kHz int16). `rec`: a Vosk
        recognizer already fed it while they talked (voice.sttEngine =
        "vosk"); otherwise Parakeet, or Vosk if Parakeet can't be loaded."""
        if rec is None:
            model = self._get_parakeet()
            if model is not None:
                return model.recognize(audio16.astype(np.float32) / 32768, sample_rate=16000)
            rec = self.new_recognizer()
            rec.AcceptWaveform(audio16.tobytes())
        return json.loads(rec.FinalResult()).get("text", "")

    def _get_parakeet(self):
        """The loaded Parakeet model, loading (and the first time,
        downloading) it if needed, or None if it can't be loaded. Callers
        wait while another thread is loading it."""
        name = self._vcfg.get("parakeetModel") or DEFAULT_PARAKEET_MODEL
        with self._parakeet_lock:
            if self._parakeet and self._parakeet[0] == name:
                return self._parakeet[1]
            failed = self._parakeet_failed
            if failed and failed[0] == name and time.monotonic() - failed[1] < PARAKEET_RETRY_SECONDS:
                return None
            t0 = time.monotonic()
            print(f"[voice] loading speech model {name} (downloads ~670 MB the first time) ...")
            try:
                import onnx_asr
                model = onnx_asr.load_model(name, quantization="int8")
            except Exception as e:
                print(f"[voice] couldn't load {name}, using Vosk instead for now: {e}")
                self._parakeet_failed = (name, time.monotonic())
                return None
            print(f"[voice] speech model ready ({time.monotonic()-t0:.0f}s)")
            self._parakeet, self._parakeet_failed = (name, model), None
            return model

    def warm_up_stt(self):
        """Load Parakeet in the background so it's ready for the first thing
        anyone says."""
        if self.use_parakeet():
            threading.Thread(target=self._get_parakeet, daemon=True).start()

    def is_hallucination(self, text):
        return text.lower().rstrip(".,!? ") in self.hallucinations

    def add_hallucination(self, phrase):
        phrase = phrase.lower().strip(".,!? ")
        self.hallucinations.add(phrase)
        def add(cfg):
            existing = cfg.setdefault("discord", {}).setdefault("customHallucinations", [])
            if phrase not in existing:
                existing.append(phrase)
        try:
            update_config(add)
        except Exception as e:
            print(f"[voice] failed to save hallucination: {e}")

    def save_debug(self, audio_int16):
        """Overwrite debug_last.wav with the most recent utterance so it can
        be listened to when Steve mishears something."""
        try:
            import wave
            with wave.open(str(BASE / "debug_last.wav"), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(audio_int16.tobytes())
        except Exception:
            pass

    def on_transcript(self, name, text, vc, started):
        """Called from a buffer's feed thread when an utterance is final."""
        print(f"[voice] {name}: '{text or '(empty)'}'")
        if not text or len(text) < 2:
            return
        self.last_transcription[name] = text
        if self.is_hallucination(text):
            print(f"[voice] hallucination from {name} - ignored")
            return
        if load_config().get("voice", {}).get("requireWakeWord", True):
            m = WAKE_RE.search(text)
            if not m:
                return   # nobody said "steve" / "hey steve" - stay quiet
            # strip the wake phrase so the AI just sees the actual question
            text = (text[:m.start()] + text[m.end():]).strip(" ,.!?") or text
        if self.loop:
            asyncio.run_coroutine_threadsafe(self._reply(name, text, vc, started), self.loop)

    async def _reply(self, name, text, vc, started):
        prompt = f'[{name} says in the voice call]: {text}'
        await self._set_channel_status(vc.channel, "💭 Steve is thinking...")
        t0 = time.monotonic()
        sounds = await self.sound_names(vc.guild) if self.sound_names else None
        reply = await self.brain.ask(f"voice:{vc.guild.id}", prompt, "discord_voice", name,
                                     sounds=sounds)
        print(f"[timing] AI {time.monotonic()-t0:.1f}s | "
              f"total since silence {time.monotonic()-started:.1f}s")
        if not reply:
            await self._set_channel_status(vc.channel, "🎙️ Steve is listening")
            return
        print(f"[voice] Steve: {reply}")
        await self.broadcaster.send({"type": "steve", "source": "discord",
                                     "user": name, "question": text, "text": reply})
        self.speak(vc, reply)   # also plays the soundboard sound the AI picked, at its spot

    # ---- TTS out ----
    def speak(self, vc, text):
        """Queue text to be spoken into the voice channel. A reply carrying a
        soundboard pick (ai.Reply .sound / .sound_at) gets the sound queued at
        its spot: Steve speaks up to there, plays it, then says the rest -
        usually that's simply after he's finished talking."""
        if not (vc and vc.is_connected()):
            return
        if not getattr(text, "sound", None) or not self.play_sound:
            self._tts_queue.put((str(text), vc))
            return
        at = text.sound_at if text.sound_at is not None else len(text)
        before, after = text[:at].strip(), text[at:].strip()
        if before:
            self._tts_queue.put((before, vc))
        self._tts_queue.put((SoundCue(text.sound, pause=SOUND_GAP if after else 0), vc))
        if after:
            self._tts_queue.put((after, vc))

    def queue_clip(self, vc, path):
        """Queue a sound clip to play through Steve's voice connection after
        anything he's already saying."""
        if vc and vc.is_connected():
            self._tts_queue.put((ClipCue(path), vc))

    def _play_cue(self, cue, vc):
        """Play a queued soundboard sound (from the TTS thread), then give it
        a moment to be heard if Steve has more to say. A MyInstants pick
        comes back from play_sound as a downloaded file, which plays right
        here - its own length is the wait."""
        if not self.loop or not vc.is_connected():
            return
        fut = asyncio.run_coroutine_threadsafe(self.play_sound(vc.guild, cue.name), self.loop)
        try:
            clip = fut.result(timeout=20)
        except Exception as e:
            print(f"[soundboard] couldn't play {cue.name!r}: {e}")
            return
        if isinstance(clip, str):
            self._play_clip(clip, vc)
        elif cue.pause:
            time.sleep(cue.pause)

    def _play_clip(self, path, vc):
        dcfg = load_config().get("discord", {})
        self._play_file(path, vc, options=clip_options(dcfg))

    def _schedule_status(self, channel, status):
        """Fire-and-forget channel status update from a non-async thread."""
        if self.loop and channel:
            asyncio.run_coroutine_threadsafe(self._set_channel_status(channel, status), self.loop)

    def _tts_worker(self):
        while True:
            text, vc = self._tts_queue.get()
            try:
                if isinstance(text, SoundCue):
                    self._play_cue(text, vc)
                elif isinstance(text, ClipCue):
                    self._play_clip(text.path, vc)
                else:
                    self._render_and_play(text, vc)
            except Exception as e:
                print(f"[voice] TTS error: {e}")
            finally:
                if self._tts_queue.empty():
                    self.speaking = False
                    self._schedule_status(vc.channel, "🎙️ Steve is listening")

    def _get_tts_engine(self):
        """pyttsx3's espeak driver on Linux fires its synthesis callback on a
        background thread via a weakref to the engine's proxy. Calling
        pyttsx3.init() fresh every utterance let that engine (and its weakly
        referenced proxy) get garbage-collected mid-callback under load,
        producing "ReferenceError: weakly-referenced object no longer
        exists" spam and intermittent silent (0-byte) renders. Keeping one
        engine alive for the whole process avoids both."""
        if self._tts_engine is None:
            import pyttsx3
            self._tts_engine = pyttsx3.init()
        return self._tts_engine

    def use_piper(self, vcfg=None):
        vcfg = self._vcfg if vcfg is None else vcfg
        return str(vcfg.get("ttsEngine") or "piper").lower() == "piper"

    def _synthesize(self, text):
        """Render text to a temp WAV with the configured TTS engine, returning
        its path or None. The better (Piper) voice falls back to the basic
        one whenever it can't be used (still downloading, failed to load), so
        Steve never goes silent or waits over it."""
        vcfg = self._vcfg               # one config read per spoken line
        if self.use_piper(vcfg):
            try:
                tmp = self._synthesize_piper(text, vcfg)
                if tmp:
                    return tmp
            except Exception as e:
                print(f"[voice] better voice not used for this line ({e}) - using the basic voice")
        return self._synthesize_basic(text, vcfg)

    @staticmethod
    def _piper_name(vcfg):
        return str(vcfg.get("piperVoice") or DEFAULT_PIPER_VOICE).strip()

    def _ready_piper_voice(self, vcfg):
        """The configured Piper voice if it's loaded. Never downloads or loads
        on the speaking thread: if it isn't ready, this starts loading it in
        the background and raises, so the line uses the basic voice."""
        name = self._piper_name(vcfg)
        loaded = self._piper
        if loaded and loaded[0] == name:
            return loaded[1]
        self._start_piper_load(vcfg)
        raise RuntimeError(f"voice {name!r} isn't ready yet")

    def _start_piper_load(self, vcfg):
        """Download (if needed) and load the configured Piper voice on a
        background thread - one at a time, and not again for a while after a
        failure, so a missing internet connection doesn't retry every line."""
        name = self._piper_name(vcfg)
        with self._piper_lock:
            if self._piper_loading or (self._piper and self._piper[0] == name):
                return
            failed = self._piper_failed
            if failed and failed[0] == name and time.monotonic() - failed[1] < PIPER_RETRY_SECONDS:
                return
            self._piper_loading = True
        folder = install_path(vcfg.get("piperVoiceDir") or "./piper-voices")
        threading.Thread(target=self._load_piper, args=(name, folder), daemon=True).start()

    def _load_piper(self, name, folder):
        try:
            from piper import PiperVoice
            model = folder / f"{name}.onnx"
            if not model.is_file() or not model.with_name(model.name + ".json").is_file():
                self._download_piper_voice(name, folder)
            t0 = time.monotonic()
            self._piper = (name, PiperVoice.load(model))
            self._piper_failed = None
            print(f"[voice] better voice ready: Piper {name} ({time.monotonic()-t0:.1f}s)")
        except Exception as e:
            self._piper_failed = (name, time.monotonic())
            print(f"[voice] couldn't get the better voice ({name}) ready: {e}")
        finally:
            with self._piper_lock:
                self._piper_loading = False

    @staticmethod
    def _download_piper_voice(name, folder):
        """Fetch a Piper voice (model + config, ~20-120 MB) into `folder`. It
        downloads into a temp folder first so an interrupted download never
        leaves a broken half-file behind."""
        from piper.download_voices import download_voice
        folder.mkdir(parents=True, exist_ok=True)
        print(f"[voice] downloading Piper voice {name} (one-time) into {folder} ...")
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            download_voice(name, Path(tmp))
            for f in Path(tmp).iterdir():
                os.replace(f, folder / f.name)
        print(f"[voice] downloaded Piper voice {name}")

    def warm_up_tts(self):
        """Get the better voice downloaded and loaded in the background, so
        it's ready before Steve needs to speak."""
        vcfg = self._vcfg
        if self.use_piper(vcfg):
            self._start_piper_load(vcfg)

    def _synthesize_piper(self, text, vcfg):
        from piper import SynthesisConfig
        voice = self._ready_piper_voice(vcfg)
        t0 = time.monotonic()
        rate = float(vcfg.get("ttsRate", 1.0) or 1.0)
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            tmp = f.name
        try:
            with wave.open(tmp, "wb") as wav:
                voice.synthesize_wav(text, wav, syn_config=SynthesisConfig(length_scale=1.0 / max(rate, 0.1)))
        except Exception:
            os.unlink(tmp)
            raise
        print(f"[timing] TTS render (Piper) {time.monotonic()-t0:.1f}s")
        if os.path.getsize(tmp) > 44:      # more than a bare WAV header
            return tmp
        os.unlink(tmp)
        return None

    def _synthesize_basic(self, text, vcfg=None, retry=True):
        """Render text to a temp WAV, returning its path or None on failure.
        pyttsx3's espeak driver on Linux occasionally has runAndWait() return
        before the background synth thread has actually finished writing the
        file (a known driver flakiness, independent of engine reuse) - that
        shows up as a 0-byte file plus a harmless-but-noisy ReferenceError
        from the stale callback. One immediate retry with a fresh engine
        clears it almost every time instead of just silently dropping the
        reply."""
        t0 = time.monotonic()
        engine = self._get_tts_engine()
        rate = float((self._vcfg if vcfg is None else vcfg).get("ttsRate", 1.0))
        engine.setProperty("rate", int(175 * rate))
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            tmp = f.name
        engine.save_to_file(text, tmp)
        engine.runAndWait()
        print(f"[timing] TTS render {time.monotonic()-t0:.1f}s")
        if os.path.exists(tmp) and os.path.getsize(tmp) > 0:
            return tmp
        try:
            os.unlink(tmp)
        except OSError:
            pass
        print("[voice] TTS produced no audio - resetting the engine" + (" and retrying" if retry else ""))
        self._tts_engine = None   # force a fresh engine, this one's in a bad state
        return self._synthesize_basic(text, vcfg, retry=False) if retry else None

    def _render_and_play(self, text, vc):
        if not shutil.which("ffmpeg"):
            print("[voice] ffmpeg not found - cannot speak")
            return
        tmp = self._synthesize(text)
        if tmp is None:
            print("[voice] TTS failed twice in a row - giving up on this reply")
            return
        try:
            self._play_file(tmp, vc)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def _play_file(self, path, vc, options=None):
        """Play an audio file into the voice channel (from the TTS thread)
        and wait for it to finish."""
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            print("[voice] ffmpeg not found - cannot play audio")
            return
        if not vc.is_connected():
            return
        self.speaking = True
        self._schedule_status(vc.channel, "🗣️ Steve is speaking...")
        done = threading.Event()
        vc.play(discord.FFmpegPCMAudio(str(path), executable=ffmpeg, options=options),
                after=lambda err: done.set())
        done.wait(timeout=120)
