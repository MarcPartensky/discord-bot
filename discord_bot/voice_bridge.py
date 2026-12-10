"""Voice bridge: Discord voice channel <-> Hermes voice app.

The Hermes voice app (NixOS service ``services/hermes-voice``, loopback port
8999) exposes a single ``POST /turn``: it takes a 16 kHz mono WAV, transcribes
it (faster-whisper), runs the turn through the Hermes agent and streams back
NDJSON events: ``transcript``, one ``audio`` event per synthesized sentence
(24 kHz mono WAV, base64), the final ``answer`` and ``timings``.

This module is the other half of that bridge, inside the Discord bot:

* ``VoiceSink`` records the voice channel. py-cord hands the decoder thread
  PCM 48 kHz stereo s16le per user, silence padded, so the sink can cut
  utterances with a simple energy VAD and emit one 16 kHz mono WAV per
  utterance.
* ``VoiceBridge`` posts each WAV to ``/turn``, posts the transcript and the
  answer as text in the bound channel, and plays the synthesized chunks back
  into the channel as one gapless 48 kHz stereo stream.

Nothing here needs an audio device on the host: the audio lives in the
Discord voice channel.
"""

import asyncio
import audioop
import base64
import io
import json
import logging
import os
import threading
import time
import urllib.request
import wave
from collections import deque

import discord

logger = logging.getLogger(__name__)

VOICE_URL = os.environ.get("HERMES_VOICE_URL", "http://127.0.0.1:8999/turn")
VOICE_BASE = VOICE_URL.rsplit("/", 1)[0]
# The voice app is a Sablier deployment: it is scaled to zero when nobody uses
# it, and a request for its public host through the front (services/sablier,
# loopback port 9080) both wakes it and renews its five minute session. Direct
# calls to VOICE_URL do not count, hence the wake and the periodic ping.
WAKE_URL = os.environ.get("HERMES_VOICE_WAKE_URL", "http://127.0.0.1:9080/")
WAKE_HOST = os.environ.get(
    "HERMES_VOICE_WAKE_HOST", "voice-cascade.marcpartensky.com"
)
KEEPALIVE_S = float(os.environ.get("HERMES_VOICE_KEEPALIVE_S", "180"))
READY_TIMEOUT_S = float(os.environ.get("HERMES_VOICE_READY_TIMEOUT_S", "120"))
# One utterance ends after this much trailing silence...
SILENCE_MS = int(os.environ.get("HERMES_VOICE_SILENCE_MS", "700"))
# ...is dropped below this much actual speech...
MIN_SPEECH_MS = int(os.environ.get("HERMES_VOICE_MIN_SPEECH_MS", "400"))
# ...and is force-cut at this length (the agent gets a huge prompt otherwise).
MAX_UTTERANCE_MS = int(os.environ.get("HERMES_VOICE_MAX_UTTERANCE_MS", "15000"))
# RMS gate on 16-bit samples: speech is well above 300, line noise below 150.
RMS_START = int(os.environ.get("HERMES_VOICE_RMS_START", "300"))
RMS_KEEP = int(os.environ.get("HERMES_VOICE_RMS_KEEP", "150"))

# Discord voice: 48 kHz, 2 channels, 16-bit, 20 ms frames.
DISCORD_RATE = 48000
DISCORD_CHANNELS = 2
FRAME_MS = 20
FRAME_BYTES = DISCORD_RATE * DISCORD_CHANNELS * 2 * FRAME_MS // 1000  # 3840
PREROLL_FRAMES = 10  # 200 ms kept before the first voiced frame


def _get(url: str, host: str | None = None, timeout: float = 5.0) -> bytes:
    """Small blocking GET, used for the health check and the wake ping."""
    headers = {"Host": host} if host else {}
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read(4096)


def voice_ready() -> bool:
    """True when the app itself answers /healthz (the front answers HTML)."""
    try:
        return b"ok" in _get(VOICE_BASE + "/healthz", timeout=3)
    except Exception:
        return False


def wake_voice() -> None:
    """Ask the Sablier front for the app: it scales the pod up and proxies."""
    try:
        _get(WAKE_URL, host=WAKE_HOST, timeout=20)
    except Exception:
        logger.debug("voice: wake request failed", exc_info=True)


def wav_16k_mono(pcm_48k_stereo: bytes) -> bytes:
    """Convert Discord's 48 kHz stereo PCM to the 16 kHz mono WAV /turn wants."""
    mono = audioop.tomono(pcm_48k_stereo, 2, 0.5, 0.5)
    pcm16, _ = audioop.ratecv(mono, 2, 1, DISCORD_RATE, 16000, None)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm16)
    return buf.getvalue()


def pcm_48k_stereo(wav: bytes) -> bytes:
    """Convert a WAV chunk from the TTS side to Discord's PCM format."""
    with wave.open(io.BytesIO(wav), "rb") as w:
        rate, channels = w.getframerate(), w.getnchannels()
        frames = w.readframes(w.getnframes())
    if channels == 2:
        frames = audioop.tomono(frames, 2, 0.5, 0.5)
    if rate != DISCORD_RATE:
        frames, _ = audioop.ratecv(frames, 2, 1, rate, DISCORD_RATE, None)
    return audioop.tostereo(frames, 2, 1.0, 1.0)


class _Utterance:
    """Per-user VAD state."""

    __slots__ = ("speaking", "frames", "preroll", "speech_ms", "silence_ms", "last")

    def __init__(self):
        self.speaking = False
        self.frames = []
        self.preroll = deque(maxlen=PREROLL_FRAMES)
        self.speech_ms = 0
        self.silence_ms = 0
        self.last = time.monotonic()


class VoiceSink(discord.sinks.Sink):
    """Sink that turns one speaker's stream into WAV utterances.

    ``allowed`` is called with the Discord user id from the decoder thread.
    ``on_utterance(user_id, wav_bytes)`` is called from that same thread.
    """

    # py-cord's sink event router (the DAVE reception branch, PR #3202) asks
    # the sink for these two members but its own ``Sink`` base class does not
    # define them, so ``start_recording`` raises AttributeError before a single
    # packet arrives. This sink has no event listeners and no children.
    __sink_listeners__: list = []

    def walk_children(self):
        return ()

    def __init__(self, on_utterance, allowed=None):
        super().__init__(filters=None)
        self.on_utterance = on_utterance
        self.allowed = allowed or (lambda user_id: True)
        self._states = {}
        # ``write`` runs in the decoder thread, ``flush_idle`` in the event
        # loop: both cut utterances, so the state needs a lock.
        self._lock = threading.Lock()

    def write(self, data, user):
        if not self.allowed(user):
            return
        with self._lock:
            state = self._states.get(user)
            if state is None:
                state = self._states[user] = _Utterance()

            now = time.monotonic()
            # No packet ever follows the last silence frame of a turn: cut on
            # the clock, not only on incoming zeros.
            if state.speaking and (now - state.last) * 1000 > SILENCE_MS:
                self._flush(user, state)
            state.last = now

            for i in range(0, len(data) - FRAME_BYTES + 1, FRAME_BYTES):
                self._frame(user, state, data[i:i + FRAME_BYTES])

    def _frame(self, user, state, frame):
        energy = audioop.rms(frame, 2)
        voiced = energy >= (RMS_KEEP if state.speaking else RMS_START)

        if not state.speaking:
            if voiced:
                state.speaking = True
                state.frames = list(state.preroll)
                state.preroll.clear()
                state.speech_ms = FRAME_MS
                state.silence_ms = 0
                state.frames.append(frame)
            else:
                state.preroll.append(frame)
            return

        state.frames.append(frame)
        if voiced:
            state.speech_ms += FRAME_MS
            state.silence_ms = 0
        else:
            state.silence_ms += FRAME_MS

        if state.silence_ms >= SILENCE_MS or len(state.frames) * FRAME_MS >= MAX_UTTERANCE_MS:
            self._flush(user, state)

    def flush_idle(self):
        """Cut utterances whose speaker went quiet (called from the event loop)."""
        now = time.monotonic()
        with self._lock:
            for user, state in list(self._states.items()):
                if state.speaking and (now - state.last) * 1000 > SILENCE_MS:
                    self._flush(user, state)

    def _flush(self, user, state):
        frames, speech_ms = state.frames, state.speech_ms
        state.speaking = False
        state.frames = []
        state.speech_ms = 0
        state.silence_ms = 0
        state.preroll.clear()
        if speech_ms < MIN_SPEECH_MS or not frames:
            return
        try:
            wav = wav_16k_mono(b"".join(frames))
        except Exception:  # pragma: no cover - defensive
            logger.exception("voice: conversion failed for user %s", user)
            return
        try:
            self.on_utterance(user, wav)
        except Exception:  # pragma: no cover - defensive
            logger.exception("voice: utterance dispatch failed")

    def cleanup(self):
        self.finished = True
        with self._lock:
            for user, state in list(self._states.items()):
                if state.speaking:
                    self._flush(user, state)
            self._states.clear()


class _StreamSource(discord.AudioSource):
    """Gapless source: plays a PCM buffer that is filled while it plays.

    TTS chunks arrive one sentence at a time while the earlier ones are already
    playing. Chaining ``vc.play()`` per chunk leaves an audible hole between
    sentences, so the bridge keeps one source alive and feeds it.
    """

    def __init__(self):
        self._buffer = bytearray()
        self._closed = False
        self._cond = threading.Condition()
        # Same frame size the built-in PCMAudio source reads.
        self._frame = discord.opus.Encoder.FRAME_SIZE
        self._starved_since = None
        self._starve_limit = 30.0  # seconds of silence before giving up
        self.played_ms = 0

    def feed(self, pcm: bytes):
        with self._cond:
            self._buffer += pcm
            self._starved_since = None

    def close(self):
        with self._cond:
            self._closed = True

    def read(self) -> bytes:
        with self._cond:
            if not self._buffer:
                if self._closed:
                    return b""
                # Never block the player thread: send silence to keep the
                # stream paced while the next sentence is still being
                # synthesized, and give up if the turn died silently.
                now = time.monotonic()
                self._starved_since = self._starved_since or now
                if now - self._starved_since > self._starve_limit:
                    self._closed = True
                    return b""
                return b"\x00" * self._frame
            chunk = bytes(self._buffer[:self._frame])
            del self._buffer[:self._frame]
        self.played_ms += FRAME_MS
        return chunk + b"\x00" * (self._frame - len(chunk))


class VoiceBridge:
    """One instance per guild: records a voice channel and answers in it."""

    def __init__(self, bot, vc, text_channel, allowed):
        self.bot = bot
        self.vc = vc
        self.text_channel = text_channel
        self.allowed = allowed
        self._loop = bot.loop
        self._utterances = asyncio.Queue()  # (user_id, wav_bytes)
        self._events = asyncio.Queue()      # NDJSON objects
        self._tasks = []
        self._source = None
        self._sink = None
        self._stopped = False

    # --- lifecycle ---------------------------------------------------------

    async def start(self):
        self._sink = VoiceSink(self._dispatch_utterance, self.allowed)
        self.vc.start_recording(self._sink, self._on_recording_done)
        self._tasks = [
            self._loop.create_task(self._turn_worker()),
            self._loop.create_task(self._event_worker()),
            self._loop.create_task(self._idle_watch()),
            self._loop.create_task(self._prewarm()),
            self._loop.create_task(self._keepalive()),
        ]
        logger.info("voice: bridge attached to %s", self.vc.channel)

    async def stop(self):
        self._stopped = True
        try:
            if self.vc.is_connected() and self.vc.recording:
                self.vc.stop_recording()
        except Exception:
            logger.exception("voice: stop_recording failed")
        for task in self._tasks:
            task.cancel()
        self._tasks = []
        if self._source is not None:
            self._source.close()
            self._source = None
        if self.vc.is_connected() and self.vc.is_playing():
            self.vc.stop()

    async def _on_recording_done(self, sink, *args):
        logger.info("voice: recording stopped")

    # --- recording side ----------------------------------------------------

    def _dispatch_utterance(self, user_id, wav):
        # Decoder thread: hand the utterance to the event loop.
        try:
            self._loop.call_soon_threadsafe(self._utterances.put_nowait, (user_id, wav))
        except RuntimeError:  # loop closed during shutdown
            pass

    async def _idle_watch(self):
        while not self._stopped:
            await asyncio.sleep(0.25)
            if not self.vc.is_connected():
                logger.info("voice: channel connection lost, stopping bridge")
                await self.stop()
                return
            if self._sink is not None:
                self._sink.flush_idle()

    async def _prewarm(self):
        """Sablier keeps the app asleep: wake it as soon as we join a channel."""
        if await asyncio.to_thread(voice_ready):
            return
        logger.info("voice: app asleep, waking it")
        await asyncio.to_thread(wake_voice)

    async def _keepalive(self):
        """Renew the Sablier session so the app survives a whole conversation."""
        while not self._stopped:
            await asyncio.sleep(KEEPALIVE_S)
            if await asyncio.to_thread(voice_ready):
                await asyncio.to_thread(wake_voice)
            else:
                logger.info("voice: app went to sleep, waking it")
                await asyncio.to_thread(wake_voice)

    async def _ensure_ready(self) -> bool:
        """Wake the app if it is asleep and wait until it answers /healthz."""
        if await asyncio.to_thread(voice_ready):
            return True
        await self._say_text("> Waking the voice app up, one moment...")
        await asyncio.to_thread(wake_voice)
        deadline = time.monotonic() + READY_TIMEOUT_S
        while time.monotonic() < deadline:
            await asyncio.sleep(2)
            if await asyncio.to_thread(voice_ready):
                return True
        return False

    async def _turn_worker(self):
        while not self._stopped:
            user_id, wav = await self._utterances.get()
            try:
                await self._run_turn(user_id, wav)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("voice: turn failed")
                await self._say_text(f"> Voice turn failed: `{exc}`")

    async def _run_turn(self, user_id, wav):
        member = await self._member(user_id)
        name = member.display_name if member else f"user {user_id}"
        if self.vc.is_connected() and self.vc.is_playing():
            self.vc.stop()  # a new turn interrupts the previous answer
        logger.info("voice: turn from %s (%d bytes)", name, len(wav))
        if not await self._ensure_ready():
            await self._say_text(
                "> The voice app did not come back; check `hermes-voice` on tower."
            )
            return
        await asyncio.to_thread(self._post_turn, wav, name)

    def _post_turn(self, wav, name):
        """Blocking: POST the WAV and stream NDJSON back into the event queue."""
        request = urllib.request.Request(
            VOICE_URL,
            data=wav,
            headers={"Content-Type": "application/octet-stream"},
        )
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                for raw in response:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        event = json.loads(raw)
                    except ValueError:
                        continue
                    event["_speaker"] = name
                    self._loop.call_soon_threadsafe(self._events.put_nowait, event)
        except Exception as exc:
            self._loop.call_soon_threadsafe(
                self._events.put_nowait, {"type": "error", "error": str(exc), "_speaker": name}
            )

    # --- answer side -------------------------------------------------------

    async def _event_worker(self):
        while not self._stopped:
            event = await self._events.get()
            kind = event.get("type")
            try:
                if kind == "transcript":
                    await self._say_text(f"> **{event['_speaker']}**: {event['text']}")
                elif kind == "audio":
                    self._feed_audio(base64.b64decode(event["b64"]))
                elif kind == "answer":
                    await self._say_text(f"> **hermes**: {event['text']}")
                elif kind == "error":
                    await self._say_text(f"> Voice error: `{event['error']}`")
                elif kind == "done":
                    logger.info("voice: done (%s)", event.get("timings"))
                    self._close_stream()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("voice: event %r failed", kind)

    def _feed_audio(self, wav):
        pcm = pcm_48k_stereo(wav)
        if self._source is None or not self.vc.is_playing():
            self._source = _StreamSource()
            self._source.feed(pcm)
            self.vc.play(self._source, after=self._on_playback_done)
        else:
            self._source.feed(pcm)

    def _close_stream(self):
        if self._source is not None:
            self._source.close()

    def _on_playback_done(self, error):
        if error:
            logger.error("voice: playback error: %s", error)

    # --- helpers -----------------------------------------------------------

    async def _member(self, user_id):
        guild = getattr(self.vc, "guild", None)
        if guild is None:
            return None
        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except discord.HTTPException:
                return None
        return member

    async def _say_text(self, content):
        if self.text_channel is None:
            return
        try:
            await self.text_channel.send(content[:1900])
        except discord.HTTPException:
            logger.exception("voice: text channel send failed")
