"""Video Voice Enhancer: clean a video's audio, fix the words, and re-voice it with Sarvam AI."""

import base64
import inspect
import json
import os
import re
import threading
import time
import traceback
import typing
import uuid
import wave
from collections import Counter
from pathlib import Path

from flask import Flask, abort, jsonify, render_template, request, send_from_directory
from werkzeug.utils import secure_filename  # ships with Flask, not an extra dependency

import fish
import natural
import rephrase
from common import (AUDIO_FILTER, PAD, ai_cleanup, cut_wav, detect_speech, keyterms_from, mux,
                    parse_pairs, probe, replace_words, run, srt_time, to_pcm)

BASE_DIR = Path(__file__).resolve().parent
JOBS_DIR = BASE_DIR / "jobs"
ENV_FILE = BASE_DIR / ".env"
# The account allows only 10 pronunciation dictionaries, so we create one once and reuse it.
DICT_ID_FILE = BASE_DIR / ".pronunciation_dict_id"
VOICES_DIR = BASE_DIR / "voices"   # uploaded voice samples, reusable across videos

TTS_RATE = 24000      # the re-voice track is built as 16-bit mono PCM at this rate
MAX_TEMPO = 1.3       # faster than this starts to sound unnatural
MODES = ("revoice", "clean", "natural", "rephrase")

LANG_NAMES = {
    "as": "Assamese", "bn": "Bengali", "en": "English", "gu": "Gujarati", "hi": "Hindi",
    "kn": "Kannada", "ml": "Malayalam", "mr": "Marathi", "od": "Odia", "pa": "Punjabi",
    "ta": "Tamil", "te": "Telugu",
}

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 ** 3  # 2 GB

jobs = {}                  # job_id -> state dict, also saved to jobs/<id>/job.json
jobs_lock = threading.Lock()
JOB_ID = re.compile(r"[0-9a-f]{32}")


# ---------------------------------------------------------------- API key + client

def read_env(var):
    """Read a key from .env on every call, so pasting a key needs no restart."""
    if not ENV_FILE.exists():
        return ""
    for line in ENV_FILE.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            name, value = line.split("=", 1)
            if name.strip() == var:
                return value.strip().strip('"').strip("'")
    return ""


def get_api_key():
    return read_env("SARVAM_API_KEY")


def get_fish_key():
    return read_env("FISH_API_KEY")


def get_fish_client():
    """Build a Fish Audio client. Tests replace this function with a fake."""
    from fishaudio import FishAudio
    key = get_fish_key()
    if not key:
        raise RuntimeError("FISH_API_KEY is missing. Add it to the .env file next to app.py.")
    return FishAudio(api_key=key)


def get_client():
    """Build a Sarvam client. Tests replace this function with a fake."""
    from sarvamai import SarvamAI
    key = get_api_key()
    if not key:
        raise RuntimeError("SARVAM_API_KEY is missing. Add it to the .env file next to app.py.")
    return SarvamAI(api_subscription_key=key)


# ---------------------------------------------------------------- SDK introspection

def literal_values(func, param):
    """Pull the allowed values out of an SDK parameter's Literal[...] annotation."""
    annotation = inspect.signature(func, eval_str=True).parameters[param].annotation
    found = []

    def walk(t):
        if typing.get_origin(t) is typing.Literal:
            found.extend(typing.get_args(t))
        else:
            for arg in typing.get_args(t):
                walk(arg)

    walk(annotation)
    return found


def load_sdk_options():
    """Speakers and languages straight from the installed SDK, so the lists stay current."""
    from sarvamai.text_to_speech.client import TextToSpeechClient
    from sarvamai.voice_cloning.client import VoiceCloningClient

    speakers = literal_values(TextToSpeechClient.convert, "speaker")
    v4 = []
    for name in speakers:
        if "_" in name:
            # Names look like "kavitha_te_conversation"; "enhi" means English + Hindi.
            tag = name.split("_")[1]
            langs = [tag[i:i + 2] for i in range(0, len(tag), 2)] if len(tag) % 2 == 0 else [tag]
            v4.append({"name": name, "langs": langs})
    return {
        "speakers": {"bulbul:v3": [s for s in speakers if "_" not in s], "bulbul:v4-flash": v4},
        "tts_langs": literal_values(TextToSpeechClient.convert, "language_code"),
        "clone_langs": literal_values(VoiceCloningClient.convert, "language_code"),
    }


SDK = load_sdk_options()


# ---------------------------------------------------------------- job state helpers

def update(job_id, **fields):
    with jobs_lock:
        jobs[job_id].update(fields)
        persist(job_id)


def persist(job_id):
    """Save the job next to its files, so it can be reopened after a refresh or restart.
    Call with jobs_lock held."""
    job = jobs[job_id]
    path = Path(job["dir"]) / "job.json"
    try:
        # take_cache holds raw audio for Natural edit patches: memory only.
        data = json.dumps({k: v for k, v in job.items() if k != "take_cache"}, ensure_ascii=False, default=str)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(data, encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:  # Windows: a virus scanner or indexer may hold the file briefly
                if attempt == 4:
                    raise
                time.sleep(0.1)
    except (OSError, TypeError, ValueError, RuntimeError):
        traceback.print_exc()  # a failed save only loses reopen-ability, never the running job


def get_job(job_id):
    """The job from memory, or reloaded from jobs/<id>/job.json after an app restart."""
    with jobs_lock:
        if job_id in jobs:
            return jobs[job_id]
        path = JOBS_DIR / job_id / "job.json"
        if not JOB_ID.fullmatch(job_id) or not path.exists():
            return None
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        job["dir"] = str(path.parent)
        if job.get("status") in ("queued", "working"):
            # Whatever was running died with the old app. Go back to the last usable step.
            ready = "review" if job.get("words") or job.get("segments") else "error"
            job.update(status=ready, progress="", error="The app was restarted while this was "
                       "running, so it stopped. Start that step again.")
        jobs[job_id] = job
        return job


def safe_error(exc):
    """Readable error text for the UI, with the API key scrubbed just in case."""
    msg = f"{type(exc).__name__}: {exc}"
    for key in (get_api_key(), get_fish_key()):
        if key:
            msg = msg.replace(key, "***")
    return msg


def run_in_background(job_id, target, *args):
    def runner():
        try:
            target(job_id, *args)
        except Exception as exc:  # show the real error instead of failing silently
            traceback.print_exc()
            update(job_id, status="error", error=safe_error(exc), progress="")
    threading.Thread(target=runner, daemon=True).start()


def progress_for(job_id):
    return lambda text: update(job_id, progress=text)


# ---------------------------------------------------------------- phase 1: clean + transcribe

def phase_transcribe(job_id):
    job = jobs[job_id]
    folder, settings = Path(job["dir"]), job["settings"]
    src = folder / job["source"]

    update(job_id, status="working", progress="Checking the video…")
    info = probe(src)
    if not info["has_video"]:
        raise RuntimeError("This file has no video stream.")
    if not info["has_audio"]:
        raise RuntimeError("This video has no audio track, so there is nothing to clean or transcribe.")
    duration = info["duration"]
    update(job_id, duration=duration)

    if settings["mode"] in ("natural", "rephrase"):
        result = natural.transcribe(job, get_client(), progress_for(job_id))
        if settings["mode"] == "rephrase":
            job.update(result)
            result["rephrase"] = rephrase.init_state(job)
        update(job_id, status="review", progress="", **result)
        return

    update(job_id, progress="Cleaning the audio (noise reduction + volume leveling)…")
    clean48, clean16 = folder / "clean_audio.wav", folder / "clean16.wav"
    run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-vn", "-af", AUDIO_FILTER,
         "-ac", "1", "-ar", "48000", "-c:a", "pcm_s16le", str(clean48)])
    run(["ffmpeg", "-y", "-v", "error", "-i", str(clean48), "-ar", "16000", "-c:a", "pcm_s16le",
         str(clean16)])

    if settings["mode"] == "clean":
        update(job_id, progress="Putting the cleaned audio back on the video…")
        mux(src, clean48, folder / "final.mp4")
        update(job_id, status="done", progress="Done. Your audio is cleaned.",
               outputs={"video": "final.mp4", "wav": "clean_audio.wav"})
        return

    update(job_id, progress="Finding where you speak…")
    intervals = detect_speech(clean16, duration)
    if not intervals:
        raise RuntimeError("No speech was found in this video (it may be silent or very quiet).")

    client = get_client()
    fixes = parse_pairs(settings["word_fixes"], "=>")
    keyterms = keyterms_from(fixes)

    segments, detected = [], []
    for i, (start, end) in enumerate(intervals, 1):
        update(job_id, progress=f"Transcribing {i}/{len(intervals)}…")
        audio = cut_wav(clean16, max(0.0, start - PAD), min(duration, end + PAD), folder / "segment.wav")
        kwargs = {"keyterms": keyterms} if keyterms else {}
        resp = client.speech_to_text.transcribe(
            file=("segment.wav", audio, "audio/wav"), model="saaras:v4", mode="transcribe",
            language_code=settings["language"], **kwargs)
        heard = (resp.transcript or "").strip()
        if not heard:
            continue  # a cough or noise, not speech
        if resp.language_code:
            detected.append(resp.language_code)
        segments.append({"id": len(segments) + 1, "start": start, "end": end, "flag": None,
                         "original": heard, "text": replace_words(heard, fixes)})

    if not segments:
        raise RuntimeError("Speech-to-text returned no words for this video.")

    if settings["ai_cleanup"]:
        for i, seg in enumerate(segments, 1):
            update(job_id, progress=f"Smart cleanup {i}/{len(segments)}…")
            cleaned, flag = ai_cleanup(client, seg["text"])
            # Apply the word fixes again, in case the AI undid one of them.
            seg["text"], seg["flag"] = replace_words(cleaned, fixes), flag

    language = settings["language"]
    if language == "unknown":
        language = Counter(detected).most_common(1)[0][0] if detected else "en-IN"
    settings = {**settings, "language": language}
    update(job_id, status="review", progress="", segments=segments, settings=settings,
           speech_segments=[[s["start"], s["end"]] for s in segments])


# ---------------------------------------------------------------- voices (Sarvam or Fish)

def fish_sample_folder(job, voice, progress):
    if voice["sample"] == "video":
        return fish.video_sample(job, progress)
    folder = VOICES_DIR / voice["sample"]
    if not (folder / "meta.json").exists():
        raise RuntimeError("That uploaded voice sample no longer exists. Upload it again.")
    return folder


def make_speaker(job, voice, progress, prons=None):
    """A speaker for any provider: .say(text) -> samples, .key for caching, .label for the UI."""
    if voice["type"] == "fish":
        folder = fish_sample_folder(job, voice, progress)
        return fish.speaker(get_fish_client(), folder, voice, job["settings"]["language"], progress, prons)
    return rephrase.sarvam_speaker(get_client(), job, voice, SDK["clone_langs"], SDK["tts_langs"], progress)


# ---------------------------------------------------------------- phase 2: re-voice (classic)

def pronunciation_dict_id(client, language, pronunciations):
    """Create the dictionary once, then update it on later runs (accounts allow only 10)."""
    payload = json.dumps({"pronunciations": {language: pronunciations}}, ensure_ascii=False).encode()
    file = ("pronunciations.json", payload, "application/json")
    saved = DICT_ID_FILE.read_text().strip() if DICT_ID_FILE.exists() else ""
    if saved:
        try:
            return client.pronunciation_dictionary.update(dict_id=saved, file=file).dictionary_id
        except Exception:
            pass  # it may have been deleted on the server; make a fresh one below
    dict_id = client.pronunciation_dictionary.create(file=file).dictionary_id
    DICT_ID_FILE.write_text(dict_id)
    return dict_id


def pick_reference(job):
    """Pick a clean 6-15s stretch of the original voice, closest to 10s, for cloning."""
    spans = job["speech_segments"]
    good = [s for s in spans if 6 <= s[1] - s[0] <= 15]
    if good:
        return min(good, key=lambda s: abs((s[1] - s[0]) - 10))
    # No single segment fits: take up to 10s of audio starting at the first speech.
    start = spans[0][0]
    end = min(job["duration"], start + 10)
    if end - start < 3:
        raise RuntimeError("Not enough speech (need at least 3 seconds) to clone your voice.")
    return [start, end]


def phase_generate(job_id, segments, voice):
    job = jobs[job_id]
    folder, duration = Path(job["dir"]), job["duration"]
    language = job["settings"]["language"]
    clone = voice["type"] == "clone"
    if voice["type"] == "fish":
        return phase_generate_fish(job_id, segments, voice, parse_pairs(voice.get("pronunciations", ""), "="))

    supported = SDK["clone_langs"] if clone else SDK["tts_langs"]
    if language not in supported:
        kind = "voice cloning" if clone else "Sarvam voices"
        raise RuntimeError(f"Language '{language}' isn't supported by {kind}. "
                           f"Supported: {', '.join(supported)}.")

    prons = parse_pairs(voice.get("pronunciations", ""), "=")
    client = get_client()
    dict_id, note = None, ""
    if prons and not clone:
        update(job_id, progress="Saving pronunciation fixes…")
        try:
            dict_id = pronunciation_dict_id(client, language, prons)
        except Exception as exc:
            note = f" (Pronunciation dictionary failed, used text substitution instead: {safe_error(exc)})"
    # The cloning endpoint has no dict_id, so swap the words in the text itself.
    use_substitution = prons and dict_id is None

    ref = None
    if clone:
        update(job_id, progress="Picking a clean sample of your voice…")
        start, end = pick_reference(job)
        ref = cut_wav(folder / "clean_audio.wav", start, end, folder / "reference.wav")

    pace = float(voice.get("pace", 1.0))
    label = "Sarvam voice cloning" if clone else f"Sarvam {voice['model']} ({voice['speaker']})"
    clips = []
    for i, seg in enumerate(segments, 1):
        update(job_id, progress=f"Generating voice {i}/{len(segments)}…")
        text = replace_words(seg["text"], prons) if use_substitution else seg["text"]
        if clone:
            resp = client.voice_cloning.convert(
                text=text, ref_audio=("reference.wav", ref, "audio/wav"), language_code=language,
                pace=pace, speech_sample_rate=TTS_RATE, output_audio_codec="wav")
            # audio_b64 is the current field; audio is its deprecated alias.
            audios = [base64.b64decode(getattr(resp, "audio_b64", None) or resp.audio)]
        else:
            kwargs = {"dict_id": dict_id} if dict_id else {}
            resp = client.text_to_speech.convert(
                text=text, language_code=language, speaker=voice["speaker"], model=voice["model"],
                pace=pace, speech_sample_rate=TTS_RATE, output_audio_codec="wav", **kwargs)
            audios = [base64.b64decode(a) for a in resp.audios]  # long text can come back in parts
        clips.append([b"".join(to_pcm(a) for a in audios), audios])
    place_voice(job_id, segments, clips, label, note)


def phase_generate_fish(job_id, segments, voice, prons):
    """Classic re-voice with Fish: each line in your Fish voice (pronunciations swapped into the text)."""
    job = jobs[job_id]
    spk = make_speaker(job, voice, progress_for(job_id), prons)
    clips = []
    for i, seg in enumerate(segments, 1):
        update(job_id, progress=f"Generating voice {i}/{len(segments)} ({spk.label})…")
        audio = spk.raw(seg["text"])
        clips.append([to_pcm(audio), [audio]])
    place_voice(job_id, segments, clips, spk.label, "")


def place_voice(job_id, segments, clips, label, note):
    job = jobs[job_id]
    folder, duration = Path(job["dir"]), job["duration"]

    # Place each clip at its original start, or right after the previous one if that ran long.
    update(job_id, progress="Timing the new voice to the video…")
    total = int(duration * TTS_RATE)
    track = bytearray(total * 2)
    placed, cursor, overruns = [], 0.0, 0
    for i, (seg, (pcm, audios)) in enumerate(zip(segments, clips)):
        start = max(seg["start"], cursor)
        next_start = segments[i + 1]["start"] if i + 1 < len(segments) else duration
        room = next_start - start
        length = len(pcm) / 2 / TTS_RATE
        if length > room:
            tempo = min(MAX_TEMPO, length / max(room, 0.01))
            pcm = b"".join(to_pcm(a, tempo) for a in audios)
            length = len(pcm) / 2 / TTS_RATE
            if length > room + 0.05:
                overruns += 1
        a = int(start * TTS_RATE) * 2
        chunk = pcm[: max(0, len(track) - a)]  # trim anything past the end of the video
        track[a:a + len(chunk)] = chunk
        end = min(duration, start + length)
        placed.append((start, end, seg["text"]))
        cursor = start + length

    update(job_id, progress="Writing the voice track…")
    with wave.open(str(folder / "voice.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(TTS_RATE)
        w.writeframes(bytes(track))

    update(job_id, progress="Putting the new voice on the video…")
    mux(folder / job["source"], folder / "voice.wav", folder / "final.mp4")

    lines = [f"{n}\n{srt_time(s)} --> {srt_time(e)}\n{t}\n" for n, (s, e, t) in enumerate(placed, 1)]
    (folder / "subtitles.srt").write_text("\n".join(lines), encoding="utf-8")

    msg = f"Done. Voice: {label}."
    if overruns:
        msg += f" {overruns} line(s) still run longer than the gap after them, even at {MAX_TEMPO}x speed."
    update(job_id, status="done", progress=msg + note, voice_label=label,
           outputs={"video": "final.mp4", "srt": "subtitles.srt", "wav": "voice.wav"})


# ---------------------------------------------------------------- natural edit: build + export

def phase_natural_build(job_id, req):
    job = jobs[job_id]
    voice, takes_fn, desc = req.get("voice"), None, None
    if voice and voice["type"] == "fish":
        # patch_text already swaps in pronunciation fixes, so the speaker doesn't do it again
        spk = make_speaker(job, voice, progress_for(job_id))
        takes_fn, desc = fish.natural_takes(spk), {"label": spk.label, "provider": spk.provider,
                                                   "model": spk.model}
    report, plan, files, srt = natural.build(job, get_client(), req, progress_for(job_id), takes_fn, desc)
    update(job_id, status="report", progress="", report=report, plan=plan, srt=srt,
           files=sorted(set(job.get("files") or []) | files), last_request=req, outputs={})


def phase_natural_export(job_id):
    diff = natural.export(jobs[job_id], progress_for(job_id))
    update(job_id, status="done",
           progress=f"Exported. Video and audio lengths match (within {diff * 1000:.0f} ms).",
           outputs={"video": "final.mp4", "srt": "subtitles.srt", "edits": "edit_list.json"})


# ---------------------------------------------------------------- routes

PUBLIC_KEYS = ["id", "status", "progress", "error", "segments", "outputs", "settings", "video_name",
               "source", "duration", "words", "edits", "suggestions", "sentence_flags", "report",
               "natural_defaults", "last_request", "video_info", "rephrase", "voice_label"]


@app.get("/")
def index():
    config = {"has_key": bool(get_api_key()), "has_fish_key": bool(get_fish_key()), "lang_names": LANG_NAMES,
              "fish_models": fish.MODELS, "fish_defaults": fish.DEFAULTS,
              "fish_sampling_models": list(fish.SAMPLING_MODELS), **SDK}
    return render_template("index.html", config=config)


@app.post("/api/upload")
def upload():
    file = request.files.get("video")
    if not file or not file.filename:
        return jsonify(error="Please choose a video file."), 400
    mode = request.form.get("mode", "revoice")
    language = request.form.get("language", "en-IN")
    if mode not in MODES:
        return jsonify(error="Unknown mode."), 400
    if language != "unknown" and language not in SDK["tts_langs"]:
        return jsonify(error=f"Unsupported language: {language}"), 400
    if mode != "clean" and not get_api_key():
        return jsonify(error="Add SARVAM_API_KEY to .env to use this mode. "
                             "'Clean audio only' works without a key."), 400

    job_id = uuid.uuid4().hex
    folder = JOBS_DIR / job_id
    folder.mkdir(parents=True)
    name = secure_filename(file.filename) or "video.mp4"
    ext = Path(name).suffix.lower() or ".mp4"
    source = "source" + ext  # fixed name so the file route can whitelist it
    file.save(folder / source)

    settings = {"mode": mode, "language": language,
                "word_fixes": request.form.get("word_fixes", ""),
                # Rephrase rewrites everything anyway, so per-sentence cleanup suggestions are skipped.
                "ai_cleanup": mode != "rephrase" and request.form.get("ai_cleanup") in ("1", "true", "on")}
    with jobs_lock:
        jobs[job_id] = {"id": job_id, "dir": str(folder), "source": source, "video_name": name,
                        "status": "queued", "progress": "Starting…", "error": None,
                        "segments": [], "outputs": {}, "settings": settings, "duration": 0,
                        "clone_langs": SDK["clone_langs"]}
        persist(job_id)
    run_in_background(job_id, phase_transcribe)
    return jsonify(job_id=job_id)


@app.get("/api/job/<job_id>")
def job_status(job_id):
    job = get_job(job_id)
    if not job:
        return jsonify(error="Job not found. Its folder may have been deleted."), 404
    with jobs_lock:
        return jsonify({k: job.get(k) for k in PUBLIC_KEYS})


def check_voice(voice):
    """(voice, None) if the voice settings are valid, else (None, error message)."""
    voice = voice if isinstance(voice, dict) else {}
    if voice.get("type") not in ("clone", "stock", "fish"):
        return None, "Choose a voice provider."
    if voice["type"] == "stock":
        model = voice.get("model")
        if model not in SDK["speakers"]:
            return None, "Unknown voice model."
        names = [s if isinstance(s, str) else s["name"] for s in SDK["speakers"][model]]
        if voice.get("speaker") not in names:
            return None, "Choose a speaker for this model."
    try:
        pace = min(1.4, max(0.7, float(voice.get("pace", 1.0))))
    except (TypeError, ValueError):
        return None, "Invalid pace."
    out = {"type": voice["type"], "pace": round(pace, 2), "pronunciations": voice.get("pronunciations", "")}
    if voice["type"] == "stock":
        out.update(model=voice["model"], speaker=voice["speaker"])
    if voice["type"] == "fish":
        if not get_fish_key():
            return None, "FISH_API_KEY is missing from .env, so Fish Audio isn't available."
        try:
            out.update(
                fish_model=str(voice.get("fish_model", fish.DEFAULT_MODEL)),
                speed=round(min(2.0, max(0.5, float(voice.get("speed", 1.0)))), 2),
                temperature=round(min(1.0, max(0.0, float(voice.get("temperature", 0.7)))), 2),
                top_p=round(min(1.0, max(0.0, float(voice.get("top_p", 0.7)))), 2),
                normalize=bool(voice.get("normalize", True)),
                clone=str(voice.get("clone", "saved")), sample=str(voice.get("sample", "video")))
        except (TypeError, ValueError):
            return None, "Invalid Fish settings."
        if out["fish_model"] not in fish.MODELS:
            return None, "Unknown Fish model."
        if out["clone"] not in ("saved", "reference"):
            return None, "Unknown cloning method."
        if out["sample"] != "video" and not (JOB_ID.fullmatch(out["sample"] + "0" * 16)
                                             and (VOICES_DIR / out["sample"] / "meta.json").exists()):
            return None, "That voice sample wasn't found."
    return out, None


@app.post("/api/job/<job_id>/generate")
def generate(job_id):
    job = get_job(job_id)
    if not job:
        return jsonify(error="Job not found."), 404
    if job["status"] == "working" or not job.get("speech_segments"):
        return jsonify(error="This job isn't ready to generate yet."), 409
    if not get_api_key():
        return jsonify(error="SARVAM_API_KEY is missing from .env."), 400

    body = request.get_json(silent=True) or {}
    voice, problem = check_voice(body.get("voice"))
    if problem:
        return jsonify(error=problem), 400
    try:
        segments = sorted(
            ({"start": float(s["start"]), "end": float(s["end"]), "text": str(s["text"]).strip()}
             for s in body.get("segments", [])), key=lambda s: s["start"])
    except (KeyError, TypeError, ValueError):
        return jsonify(error="Invalid segments."), 400
    segments = [s for s in segments if s["text"]]
    if not segments:
        return jsonify(error="There are no lines to voice."), 400

    update(job_id, status="working", progress="Starting…", error=None, segments=body["segments"])
    run_in_background(job_id, phase_generate, segments, voice)
    return jsonify(ok=True)


@app.post("/api/job/<job_id>/natural/build")
def natural_build(job_id):
    job = get_job(job_id)
    if not job or job["settings"]["mode"] != "natural":
        return jsonify(error="Job not found."), 404
    if job["status"] == "working" or not job.get("words"):
        return jsonify(error="This job isn't ready yet."), 409
    if not get_api_key():
        return jsonify(error="SARVAM_API_KEY is missing from .env."), 400
    req = request.get_json(silent=True) or {}
    n = len(job["words"])
    try:
        edits = {}
        for k, v in (req.get("edits") or {}).items():
            if not 0 <= int(k) < n or not isinstance(v, dict):
                raise ValueError
            rep = v.get("replace")
            edits[str(int(k))] = {"replace": None if rep is None else str(rep).strip(),
                                  "fix_pron": bool(v.get("fix_pron"))}
        req["edits"] = edits
        req["keep"] = [int(k) for k in req.get("keep") or [] if 0 <= int(k) < n]
        if req.get("voice") and req["voice"].get("type") == "fish":
            req["voice"], problem = check_voice(req["voice"])
            if problem:
                return jsonify(error=problem), 400
        else:
            req["voice"] = None
        for k, v in (req.get("settings") or {}).items():
            if k not in natural.DEFAULT_SETTINGS:
                raise ValueError
            req["settings"][k] = bool(v) if isinstance(natural.DEFAULT_SETTINGS[k], bool) else float(v)
    except (TypeError, ValueError):
        return jsonify(error="Invalid edit request."), 400
    update(job_id, status="working", progress="Starting…", error=None)
    run_in_background(job_id, phase_natural_build, req)
    return jsonify(ok=True)


@app.post("/api/job/<job_id>/natural/export")
def natural_export(job_id):
    job = get_job(job_id)
    if not job or job["settings"]["mode"] != "natural":
        return jsonify(error="Job not found."), 404
    if job["status"] != "report" or not job.get("plan"):
        return jsonify(error="Build the preview and review the quality report first."), 409
    update(job_id, status="working", progress="Starting…", error=None)
    run_in_background(job_id, phase_natural_export)
    return jsonify(ok=True)


# ---------------------------------------------------------------- rephrase full transcript

def run_rephrase_step(job_id, target, *args):
    """Like run_in_background, but a failure keeps the job editable: the error is shown and you
    stay on the rephrase screen with all your text."""
    def runner():
        try:
            message = target(job_id, *args)
            update(job_id, status="review", progress=message)
        except Exception as exc:
            traceback.print_exc()
            update(job_id, status="review", error=safe_error(exc), progress="")
    update(job_id, status="working", progress="Starting…", error=None)
    threading.Thread(target=runner, daemon=True).start()


def add_files(job_id, names):
    with jobs_lock:
        job = jobs[job_id]
        job["files"] = sorted(set(job.get("files") or []) | set(names))
        persist(job_id)


def phase_rephrase(job_id, tone):
    job = jobs[job_id]
    rephrase.run_rephrase(job, get_client(), tone, progress_for(job_id))
    flags = len(job["rephrase"]["flags"])
    return f"{rephrase.LABELS[tone]}: done." + (f" {flags} paragraph(s) need a look." if flags else "")


def phase_rephrase_audio(job_id, voice, force):
    job = jobs[job_id]
    spk = make_speaker(job, voice, progress_for(job_id))
    made, total = rephrase.generate_audio(job, spk, force, progress_for(job_id))
    audio = job["rephrase"]["audio"]
    add_files(job_id, [t["file"] for t in audio["sentences"]] +
              ["rephrased.wav", "rephrased.mp3", "rephrased.txt", "rephrased.srt"])
    reused = total - made
    return (f"Audio ready ({spk.label}): {total} sentences ({made} new, {reused} reused), "
            f"{audio['duration']:.1f}s, {audio['loudness']:.1f} LUFS.")


def phase_rephrase_compare(job_id, fish_voice, sarvam_voice):
    job = jobs[job_id]
    speakers = [make_speaker(job, sarvam_voice, progress_for(job_id)),
                make_speaker(job, fish_voice, progress_for(job_id))]
    names = rephrase.compare(job, speakers, progress_for(job_id))
    add_files(job_id, names)
    return "Comparison ready: the same sentences in both voices."


def phase_rephrase_video(job_id, kind, orientation):
    job = jobs[job_id]
    name, info = rephrase.make_video(job, kind, orientation, progress_for(job_id))
    add_files(job_id, [name, "rephrased.srt"])
    with jobs_lock:
        job["rephrase"]["video"] = {"file": name, "kind": kind, "duration": info["duration"]}
        persist(job_id)
    return "Video ready."


def rephrase_job(job_id, need_key=False):
    """(job, None) when the job can take a rephrase request, else (None, error response)."""
    job = get_job(job_id)
    if not job or job["settings"]["mode"] != "rephrase" or not job.get("rephrase"):
        return None, (jsonify(error="Job not found."), 404)
    if job["status"] == "working":
        return None, (jsonify(error="Wait for the current step to finish."), 409)
    if need_key and not get_api_key():
        return None, (jsonify(error="SARVAM_API_KEY is missing from .env."), 400)
    return job, None


def text_list(value, n):
    if not isinstance(value, list) or len(value) > n + 50:
        raise ValueError
    return [str(v)[:20000] for v in value]


@app.post("/api/job/<job_id>/rephrase/save")
def rephrase_save(job_id):
    """Autosave of either panel (the page calls this shortly after you stop typing)."""
    job = get_job(job_id)
    if not job or job["settings"]["mode"] != "rephrase" or not job.get("rephrase"):
        return jsonify(error="Job not found."), 404
    body = request.get_json(silent=True) or {}
    n = len(job["rephrase"]["raw"])
    try:
        original = text_list(body["original"], n) if "original" in body else None
        rephrased = text_list(body["rephrased"], n) if "rephrased" in body else None
    except (TypeError, ValueError):
        return jsonify(error="Invalid text."), 400
    with jobs_lock:
        rephrase.save(job, original, rephrased)
        persist(job_id)
        return jsonify(ok=True, versions=job["rephrase"]["versions"])


@app.post("/api/job/<job_id>/rephrase/run")
def rephrase_run(job_id):
    job, err = rephrase_job(job_id, need_key=True)
    if err:
        return err
    tone = (request.get_json(silent=True) or {}).get("action")
    if tone not in rephrase.TONES:
        return jsonify(error="Unknown action."), 400
    if tone not in ("rephrase", "again") and not any(job["rephrase"]["rephrased"]):
        return jsonify(error="Rephrase first, then change the tone."), 409
    run_rephrase_step(job_id, phase_rephrase, tone)
    return jsonify(ok=True)


@app.post("/api/job/<job_id>/rephrase/restore")
def rephrase_restore(job_id):
    job, err = rephrase_job(job_id)
    if err:
        return err
    try:
        with jobs_lock:
            rephrase.restore(job, str((request.get_json(silent=True) or {}).get("version_id")))
            persist(job_id)
    except ValueError as exc:
        return jsonify(error=str(exc)), 404
    return jsonify(ok=True)


@app.post("/api/job/<job_id>/rephrase/reset_original")
def rephrase_reset(job_id):
    job, err = rephrase_job(job_id)
    if err:
        return err
    with jobs_lock:
        rephrase.reset_original(job)
        persist(job_id)
    return jsonify(ok=True)


@app.post("/api/job/<job_id>/rephrase/audio")
def rephrase_audio(job_id):
    job, err = rephrase_job(job_id, need_key=True)
    if err:
        return err
    body = request.get_json(silent=True) or {}
    voice, problem = check_voice(body.get("voice"))
    if problem:
        return jsonify(error=problem), 400
    force = body.get("force") or []
    if not isinstance(force, list):
        return jsonify(error="Invalid request."), 400
    run_rephrase_step(job_id, phase_rephrase_audio, voice, {str(t).strip() for t in force})
    return jsonify(ok=True)


@app.post("/api/job/<job_id>/rephrase/compare")
def rephrase_compare(job_id):
    job, err = rephrase_job(job_id, need_key=True)
    if err:
        return err
    body = request.get_json(silent=True) or {}
    fish_voice, problem = check_voice({**(body.get("fish") or {}), "type": "fish"})
    if problem:
        return jsonify(error=problem), 400
    sarvam_voice, problem = check_voice({"type": "clone", "pace": (body.get("sarvam") or {}).get("pace", 1.0)})
    if problem:
        return jsonify(error=problem), 400
    if not any(job["rephrase"]["rephrased"]):
        return jsonify(error="Rephrase first, then compare voices."), 409
    run_rephrase_step(job_id, phase_rephrase_compare, fish_voice, sarvam_voice)
    return jsonify(ok=True)


@app.get("/api/voices")
def voices_list():
    out = []
    for meta_file in sorted(VOICES_DIR.glob("*/meta.json")):
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        out.append({"id": meta_file.parent.name, "name": meta.get("name"), "seconds": meta.get("seconds"),
                    "total_seconds": meta.get("total_seconds"), "created": meta.get("created"),
                    "clips": len(meta.get("clips", [])), "has_fish_voice": bool(meta.get("voice_id"))})
    return jsonify(voices=sorted(out, key=lambda v: -(v["created"] or 0)))


@app.post("/api/voices")
def voices_upload():
    """Upload a separate clean recording of your voice (1-3 minutes) to use instead of the video's."""
    file = request.files.get("sample")
    if not file or not file.filename:
        return jsonify(error="Choose an audio or video file with your voice."), 400
    name = (request.form.get("name") or Path(secure_filename(file.filename)).stem or "My voice")[:60]
    vid = fish.sample_id(name)
    folder = VOICES_DIR / vid
    folder.mkdir(parents=True)
    ext = Path(secure_filename(file.filename)).suffix.lower() or ".wav"
    src = folder / ("original" + ext)
    file.save(src)
    language = request.form.get("language", "en-IN")

    def transcribe(wav):
        if not get_api_key():
            return ""
        resp = get_client().speech_to_text.transcribe(
            file=("clip.wav", wav, "audio/wav"), model="saaras:v4", mode="transcribe",
            language_code=language if language in SDK["tts_langs"] else "unknown")
        return (resp.transcript or "").strip()

    try:
        meta = fish.upload_sample(src, folder, name, transcribe)
    except Exception as exc:
        import shutil
        shutil.rmtree(folder, ignore_errors=True)
        return jsonify(error=safe_error(exc)), 400
    warn = ""
    if not 60 <= meta["total_seconds"] <= 180:
        warn = f"This sample is {meta['total_seconds']:.0f}s of speech; 1-3 minutes works best."
    return jsonify(id=vid, name=name, seconds=meta["seconds"], clips=len(meta["clips"]), warning=warn)


@app.get("/api/voices/<vid>/sample")
def voices_sample(vid):
    folder = VOICES_DIR / vid
    if not re.fullmatch(r"[0-9a-f]{16}", vid) or not (folder / "sample.wav").exists():
        abort(404)
    return send_from_directory(folder, "sample.wav")


@app.post("/api/job/<job_id>/rephrase/video")
def rephrase_video(job_id):
    job, err = rephrase_job(job_id)
    if err:
        return err
    body = request.get_json(silent=True) or {}
    kind, orientation = body.get("kind"), body.get("orientation", "vertical")
    if kind not in ("voiceover", "captions") or orientation not in ("vertical", "horizontal"):
        return jsonify(error="Invalid video options."), 400
    if not job["rephrase"].get("audio"):
        return jsonify(error="Generate the audio first."), 409
    run_rephrase_step(job_id, phase_rephrase_video, kind, orientation)
    return jsonify(ok=True)


@app.get("/api/job/<job_id>/file/<name>")
def job_file(job_id, name):
    job = get_job(job_id)
    if not job:
        abort(404)
    allowed = {job["source"], *job.get("outputs", {}).values(), *(job.get("files") or [])}
    if name not in allowed:  # nothing else in the job folder (or elsewhere) is served
        abort(404)
    download = request.args.get("download") == "1"
    stem = Path(job["video_name"]).stem
    return send_from_directory(job["dir"], name, as_attachment=download,
                               download_name=f"{stem}_{name}" if download else None)


@app.errorhandler(413)
def too_large(_e):
    return jsonify(error="That file is larger than 2 GB."), 413


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False, threaded=True)
