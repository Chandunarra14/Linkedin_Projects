"""Fish Audio as a voice provider: a clean sample of your real voice, a saved Fish voice made from
it, and speech with retry/backoff. Used by every mode that generates speech.

Docs: https://docs.fish.audio. The official SDK is `fish-audio-sdk` (import name `fishaudio`).
"""

import array
import hashlib
import json
import time
from pathlib import Path
from types import SimpleNamespace as NS

from common import replace_words, run
from natural import (FRAME, FRAME_N, RATE, decode, frame_energy, read_wav, tighten_pauses,
                     trim_silence, wav_bytes, write_wav)

# s2.1-pro-free is retired: Fish routes it to s3-pro-free, which stays free under fair use.
MODELS = {"s3-pro-free": "S3 Pro, free (fair use)", "s3-pro": "S3 Pro (paid)",
          "s2.1-pro": "S2.1 Pro (paid, older)"}
DEFAULT_MODEL = "s3-pro-free"
SAMPLING_MODELS = ("s2.1-pro",)    # s3-pro accepts temperature/top_p but they don't change the audio
DEFAULTS = {"fish_model": DEFAULT_MODEL, "speed": 1.0, "temperature": 0.7, "top_p": 0.7,
            "normalize": True, "clone": "saved", "sample": "video"}

# Your voice sample: original audio, light cleanup only (no afftdn: it makes voices sound processed).
SAMPLE_FILTER = "highpass=f=80,loudnorm=I=-16:TP=-1.5:LRA=11"
MAX_SAMPLE = 120.0           # Fish: "a minute or two of clear speech improves fidelity"
CLIP_MIN, CLIP_MAX = 15.0, 28.0   # Fish recommends 10-30s per clip, at most 20 clips per voice
MAX_CLIPS = 20
KEEP_GAP = 0.25              # gaps shorter than this between words stay as they are
JOIN_PAUSE = 0.2             # longer gaps (and removed fillers) become this much silence
EDGE = int(0.01 * RATE)      # 10ms fades where pieces are joined
BACKOFF = (2, 5, 10)         # seconds to wait before retries 1-3 after a rate-limit error


# ---------------------------------------------------------------- your voice sample

def light_audio(src, out):
    """Original audio as 48kHz mono, with only a highpass and loudness normalisation."""
    run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-vn", "-af", SAMPLE_FILTER,
         "-ac", "1", "-ar", str(RATE), "-c:a", "pcm_s16le", str(out)])
    return read_wav(out)


def faded(piece):
    piece = array.array("h", piece)
    n = min(EDGE, len(piece) // 2)
    for i in range(n):
        piece[i] = int(piece[i] * i / n)
        piece[-1 - i] = int(piece[-1 - i] * i / n)
    return piece


def speech_clips(samples, units):
    """Clean, continuous speech from [(start, end, text)] units (fillers already left out):
    short gaps stay natural, long ones become 0.2s, and the result is split into 15-28s clips
    at phrase boundaries. Returns [(samples, transcript)]."""
    runs = []   # [start, end, [texts]] stretches of speech spoken without a long pause
    for start, end, text in units:
        if runs and start - runs[-1][1] < KEEP_GAP and end - runs[-1][0] <= CLIP_MAX:
            runs[-1][1] = end
            runs[-1][2].append(text)
        else:
            runs.append([start, end, [text]])
    clips, cur, texts, total = [], array.array("h"), [], 0.0
    pause = array.array("h", bytes(2 * int(JOIN_PAUSE * RATE)))
    for start, end, words in runs:
        piece = faded(samples[int(start * RATE):int(end * RATE)])
        length = len(piece) / RATE
        if cur and len(cur) / RATE + length > CLIP_MAX:
            clips.append((cur, " ".join(texts)))
            total += len(cur) / RATE
            cur, texts = array.array("h"), []
            if total >= MAX_SAMPLE or len(clips) >= MAX_CLIPS:
                break
        if cur:
            cur.extend(pause)
        cur.extend(piece)
        texts += words
        if len(cur) / RATE >= CLIP_MIN and words[-1].rstrip().endswith((".", "?", "!", "।")):
            clips.append((cur, " ".join(texts)))
            total += len(cur) / RATE
            cur, texts = array.array("h"), []
            if total >= MAX_SAMPLE or len(clips) >= MAX_CLIPS:
                break
    if cur and (len(cur) / RATE >= 5 or not clips) and len(clips) < MAX_CLIPS and total < MAX_SAMPLE:
        clips.append((cur, " ".join(texts)))
    return clips


def units_from_job(job):
    """What you said, with timings. Word-level jobs drop fillers; classic jobs use whole lines."""
    if job.get("words"):
        return [(max(0.0, w["start"] - 0.02), w["end"] + 0.03, w["text"]) for w in job["words"]
                if w.get("timed", True) and not w.get("filler")]
    return [(s["start"], s["end"], s.get("original") or s["text"]) for s in job.get("segments", [])]


def save_sample(folder, clips, **meta):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    info = []
    for k, (samples, text) in enumerate(clips):
        write_wav(folder / f"clip{k}.wav", samples)
        info.append({"file": f"clip{k}.wav", "text": text, "seconds": round(len(samples) / RATE, 2)})
    data = {**meta, "clips": info, "seconds": round(sum(c["seconds"] for c in info), 1), "voice_id": None}
    (folder / "meta.json").write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return data


def video_sample(job, progress):
    """Build (once) the clean voice sample for this video, in jobs/<id>/fish_sample/."""
    folder = Path(job["dir"]) / "fish_sample"
    if (folder / "meta.json").exists():
        return folder
    progress("Making a clean sample of your voice from the video (light cleanup, no fillers)…")
    samples = light_audio(Path(job["dir"]) / job["source"], Path(job["dir"]) / "fish_light.wav")
    clips = speech_clips(samples, units_from_job(job))
    if not clips or sum(len(c[0]) for c in clips) / RATE < 10:
        raise RuntimeError("Fish needs at least 10 seconds of clear speech to clone your voice.")
    save_sample(folder, clips, source="video", name=job.get("video_name", "this video"))
    return folder


def split_upload(samples, piece=25.0, search=3.0):
    """Split an uploaded recording into ~25s clips at the quietest moment near each boundary."""
    energy = frame_energy(samples)
    cuts, at = [0], piece
    while at < len(samples) / RATE - 5:
        lo, hi = int((at - search) / FRAME), int((at + search) / FRAME)
        k = min(range(lo, min(hi, len(energy))), key=lambda i: energy[i])
        cuts.append(k * FRAME_N)
        at = k * FRAME + piece
    cuts.append(len(samples))
    return [samples[a:b] for a, b in zip(cuts, cuts[1:]) if b - a > RATE]


def upload_sample(src, folder, name, transcribe=None):
    """An uploaded recording of your voice, cleaned lightly, long pauses capped, split into clips.
    transcribe(wav_bytes) -> text gives each clip a transcript (Fish clones better with one)."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    samples = tighten_pauses(light_audio(src, folder / "sample.wav"), longest=0.3)
    write_wav(folder / "sample.wav", samples)
    seconds = len(samples) / RATE
    if seconds < 10:
        raise RuntimeError(f"That recording has only {seconds:.0f}s of speech. Fish needs at least 10s.")
    clips = split_upload(samples[:int(MAX_SAMPLE * RATE)])
    texts = []
    for clip in clips:
        try:
            texts.append((transcribe(wav_bytes(clip)) if transcribe else "") or "")
        except Exception:   # a transcript is optional; the saved voice still works without one
            texts.append("")
    return save_sample(folder, list(zip(clips, texts)), source="upload", name=name,
                       created=time.time(), total_seconds=round(seconds, 1))


def load_sample(folder):
    return json.loads((Path(folder) / "meta.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------- talking to Fish

def errors():
    from fishaudio import exceptions
    return exceptions


def with_retry(call, what):
    """Retry rate-limit, fair-use and server errors with backoff (3 times), then explain."""
    ex = errors()
    for attempt in range(len(BACKOFF) + 1):
        try:
            return call()
        except (ex.RateLimitError, ex.ServerError, ex.APIConnectionError, ex.APITimeoutError) as e:
            if attempt == len(BACKOFF):
                kind = ("rate limit or fair-use limit" if isinstance(e, ex.RateLimitError)
                        else "server or connection error")
                raise RuntimeError(f"Fish Audio {what} failed: {kind} ({e}). Tried {attempt + 1} times "
                                   "with waits in between. Wait a few minutes and try again; on the "
                                   "free model, fewer requests at once also helps.") from None
            time.sleep(BACKOFF[attempt])
        except ex.PaymentRequiredError:
            raise RuntimeError(f"Fish Audio {what} failed: this model needs API credit (402). "
                               "Choose 's3-pro-free', or add credit at fish.audio.") from None
        except ex.AuthenticationError:
            raise RuntimeError("Fish Audio rejected FISH_API_KEY (401). Check the key in .env.") from None
        except ex.APIError as e:
            raise RuntimeError(f"Fish Audio {what} failed ({e.status}): {e.message}") from None


def ensure_voice(fc, folder, progress, title):
    """A saved Fish voice made from the sample: created once, reused on later runs."""
    folder = Path(folder)
    meta = load_sample(folder)
    if meta.get("voice_id"):
        try:
            voice = with_retry(lambda: fc.voices.get(meta["voice_id"]), "voice check")
            if voice.state != "failed":
                return meta["voice_id"]
        except RuntimeError as e:
            if "(404)" not in str(e) and "(400)" not in str(e):
                raise
        # deleted on fish.audio, or failed: make a new one below
    progress(f"Creating your saved Fish voice from {meta['seconds']:.0f}s of your speech…")
    clips = [(folder / c["file"]).read_bytes() for c in meta["clips"]]
    texts = [c["text"] for c in meta["clips"]]
    extra = {"texts": texts} if all(texts) else {}   # without texts, Fish transcribes them itself
    voice = with_retry(lambda: fc.voices.create(
        title=title[:60], voices=clips, description="Made by Video Voice Enhancer",
        visibility="private", train_mode="fast", enhance_audio_quality=False, **extra), "voice creation")
    deadline = time.time() + 180
    while voice.state not in ("trained", "failed") and time.time() < deadline:
        time.sleep(2)
        voice = with_retry(lambda: fc.voices.get(voice.id), "voice check")
    if voice.state != "trained":
        raise RuntimeError(f"Fish couldn't train the voice (state: {voice.state}).")
    meta["voice_id"] = voice.id
    (folder / "meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    return voice.id


def reference_clips(folder):
    """Clips that have a transcript, best (longest up to 30s) first, for per-request cloning."""
    meta = load_sample(folder)
    good = [c for c in meta["clips"] if c["text"] and c["seconds"] <= 30]
    good.sort(key=lambda c: -c["seconds"])
    return [((Path(folder) / c["file"]).read_bytes(), c["text"]) for c in good]


def voice_key(voice, language):
    """Cache key for one Fish voice setup (mirrored in the page's voiceKey())."""
    return (f"fish|{voice['fish_model']}|{voice['clone']}|{voice['sample']}|{voice['speed']:.2f}|"
            f"{voice['temperature']:.2f}|{voice['top_p']:.2f}|{int(voice['normalize'])}|{language}")


def label(voice, sample_name):
    how = "saved voice" if voice["clone"] == "saved" else "reference clip"
    return f"Fish Audio {voice['fish_model']} ({how} from {sample_name})"


def speaker(fc, folder, voice, language, progress, prons=None):
    """Something that says text in your Fish voice: .say(text) -> 48kHz samples (edges trimmed),
    .raw(text) -> the WAV Fish returned. Pronunciation fixes are swapped into the text (Fish's
    'alias' pronunciation rules do the same; the SDK doesn't expose them yet)."""
    from fishaudio.types import Prosody, ReferenceAudio, TTSConfig
    meta = load_sample(folder)
    if voice["clone"] == "saved":
        ref = {"reference_id": ensure_voice(fc, folder, progress, f"My voice - {meta.get('name', 'video')}")}
        alt = None
    else:
        refs = reference_clips(folder)
        if not refs:
            raise RuntimeError("Per-request cloning needs a sample clip with a transcript. "
                               "Use 'saved voice' instead.")
        ref = {"references": [ReferenceAudio(audio=refs[0][0], text=refs[0][1])]}
        alt = {"references": [ReferenceAudio(audio=refs[1][0], text=refs[1][1])]} if len(refs) > 1 else None
    sampling = voice["fish_model"] in SAMPLING_MODELS

    def raw(text, speed=None, other=False):
        text = replace_words(text, prons) if prons else text
        cfg = TTSConfig(format="wav", sample_rate=44100, normalize=voice["normalize"], latency="balanced",
                        prosody=Prosody(speed=max(0.5, min(2.0, speed or voice["speed"]))),
                        **({"temperature": voice["temperature"], "top_p": voice["top_p"]} if sampling else {}))
        use = (alt if other and alt else ref)
        return with_retry(lambda: fc.tts.convert(text=text, config=cfg, model=voice["fish_model"], **use),
                          "speech")

    def say(text, speed=None, other=False):
        return trim_silence(decode(raw(text, speed, other)))

    return NS(key=voice_key(voice, language), label=label(voice, meta.get("name", "video")),
              provider="Fish Audio", model=voice["fish_model"], say=say, raw=raw, has_alt=alt is not None)


def natural_takes(spk):
    """Three takes for a Natural edit patch, like the Sarvam ones: 1) natural speed, 2) speed set to
    fit the window, 3) that speed again from a different part of your sample (or a fresh take).
    Fish speed is generated, not a time-stretch, so no take counts toward the stretch limit."""
    def takes(text, window):
        first = tighten_pauses(spk.say(text, speed=1.0))
        speed = round(min(1.8, max(0.7, (len(first) / RATE) / max(window, 0.1))), 2)
        second = tighten_pauses(spk.say(text, speed=speed))
        third = tighten_pauses(spk.say(text, speed=speed, other=True))
        return [first, second, third], None
    return takes


def sample_id(name):
    return hashlib.sha1(f"{name}|{time.time()}".encode()).hexdigest()[:16]
