"""Rephrase full transcript: rewrite what you said into a smooth script, then voice it.

The original and the rephrased text are both kept as paragraphs that line up one-to-one, so
they can be compared side by side. Audio is made sentence by sentence and cached, so editing one
sentence only remakes that sentence.
"""

import array
import base64
import hashlib
import json
import re
import time
from pathlib import Path
from types import SimpleNamespace as NS

from common import cut_wav, fact_diff, norm_word, probe, run, srt_time, strip_think
from natural import (FILLERS, RATE, Track, active_db, clip16, decode, edited_text, loudnorm,
                     measure_loudness, pick_references, read_wav, tighten_pauses, trim_silence,
                     write_wav)

MODEL = "sarvam-105b"
MAX_VERSIONS = 10
PARAGRAPH_GAP = 1.5          # a pause this long after a full sentence starts a new paragraph
MAX_SENTENCES = 5            # ...and so does a paragraph getting this long
FORCE_BREAK = 9              # break even mid-thought if a paragraph runs this long
CHUNK_WORDS = 600            # paragraphs are rewritten together, up to this many words per call
MARK = re.compile(r"\[(\d+)\]\s*")
TERMINAL = tuple(".?!।॥")
SENTENCE_GAP, PARAGRAPH_GAP_AUDIO = 0.25, 0.6
PAUSE_CAP = 0.35             # the cloned voice can pause 0.7s at a comma; cap pauses inside a sentence
SENTENCE_SPLIT = re.compile(r"(?<=[.!?।])\s+")

BASE_PROMPT = (
    "You turn a spoken transcript into a script for a confident presenter. Rewrite the numbered "
    "paragraphs you are given:\n"
    "- Make each sentence flow from the previous one. Use a light transition (like 'So', "
    "'That's why', 'Here's the thing', 'On top of that') only where it really helps; don't "
    "overuse them.\n"
    "- Clear, confident, professional spoken language, the way a good presenter talks. Short, "
    "well-formed sentences that are easy to say out loud.\n"
    "- Remove fillers, repeats, false starts and rambling.\n"
    "- Keep the speaker's meaning, points and their order. Keep the same language and script.\n"
    "- NEVER change names, job titles, companies, tools, products or numbers. Copy them exactly.\n"
    "- No hype, buzzwords, emojis, or claims the speaker didn't make.\n"
    "- The paragraphs were split at pauses, so a thought can run from one paragraph into the "
    "next. Finish it in whichever paragraph reads best, but never repeat a point and never add "
    "words to complete a thought the speaker didn't finish. Every paragraph you return must hold "
    "complete sentences. A paragraph may be left empty if its words moved to a neighbour.\n"
    "Return exactly as many paragraphs as you were given, in the same order, each starting with "
    "its number in brackets like [1]. No notes, headings or quotes."
)
TONES = {
    "rephrase": ("", 0.4),
    "again": ("Write a fresh variation, different from earlier attempts.", 0.9),
    "casual": ("Make it more casual and conversational, like talking to a colleague, "
               "while staying clear.", 0.5),
    "professional": ("Make it more polished and professional, like a keynote.", 0.4),
    "shorter": ("Make it about 30% shorter. Keep every point.", 0.4),
}
LABELS = {"rephrase": "Rephrased", "again": "Rephrase again", "casual": "More casual",
          "professional": "More professional", "shorter": "Shorter"}


# ---------------------------------------------------------------- text structure

def paragraphs_from_words(words, edits=None):
    """Join the word-level transcript into paragraphs of sentences (word fixes applied)."""
    edits = edits or {}
    words = [{**w, "text": edited_text(w, edits.get(str(w["i"])))} for w in words]
    paragraphs, current, sentence, last_end, count = [], [], [], None, 0
    for w in words:
        new_sentence = sentence and w["sentence"] != sentence[-1]["sentence"]
        if new_sentence:
            gap = w["start"] - last_end
            current.append(" ".join(x["text"] for x in sentence))
            count += 1
            sentence = []
            done = current[-1].rstrip().endswith(TERMINAL)  # don't split a sentence in two
            if (done and (gap >= PARAGRAPH_GAP or count >= MAX_SENTENCES)) or count >= FORCE_BREAK:
                paragraphs.append(" ".join(current))
                current, count = [], 0
        sentence.append(w)
        last_end = w["end"]
    if sentence:
        current.append(" ".join(x["text"] for x in sentence))
    if current:
        paragraphs.append(" ".join(current))
    return [re.sub(r"\s+", " ", p).strip() for p in paragraphs]


def to_text(paragraphs):
    return "\n\n".join(p.strip() for p in paragraphs)


def from_text(text):
    return [re.sub(r"\s*\n\s*", " ", p).strip() for p in re.split(r"\n\s*\n", text or "")]


def sentences(paragraphs):
    """[(paragraph_index, sentence_text)] for every non-empty sentence."""
    out = []
    for p, para in enumerate(paragraphs):
        out += [(p, s.strip()) for s in SENTENCE_SPLIT.split(para or "") if s.strip()]
    return out


def word_count(text, skip_fillers=False):
    words = text.split()
    if skip_fillers:
        words = [w for w in words if norm_word(w) not in FILLERS]
        # stutters ("I I") count once
        words = [w for k, w in enumerate(words) if k == 0 or norm_word(w) != norm_word(words[k - 1])]
    return len(words)


# ---------------------------------------------------------------- files (autosave)

def files(folder):
    folder = Path(folder)
    return folder / "original_edited.txt", folder / "rephrased.txt", folder / "versions.json"


def init_state(job):
    """Set up (or reload) the rephrase state for a job that has a word-level transcript."""
    folder = Path(job["dir"])
    orig_file, reph_file, ver_file = files(folder)
    raw = paragraphs_from_words(job["words"], job.get("edits"))
    original = from_text(orig_file.read_text(encoding="utf-8")) if orig_file.exists() else raw
    rephrased = from_text(reph_file.read_text(encoding="utf-8")) if reph_file.exists() else []
    versions = json.loads(ver_file.read_text(encoding="utf-8")) if ver_file.exists() else []
    if not orig_file.exists():
        orig_file.write_text(to_text(original), encoding="utf-8")
    return {"raw": raw, "original": align(original, len(raw)), "rephrased": align(rephrased, len(raw)),
            "flags": {}, "notes": [], "versions": versions, "audio": job.get("rephrase", {}).get("audio")}


def align(paragraphs, n):
    """Keep exactly n paragraphs so both panels line up row by row."""
    paragraphs = [str(p).strip() for p in paragraphs]
    if n and len(paragraphs) > n:   # extra paragraphs typed into the last box: fold them in
        paragraphs = paragraphs[:n - 1] + [" ".join(paragraphs[n - 1:])]
    return paragraphs + [""] * (n - len(paragraphs))


def save(job, original=None, rephrased=None):
    """Autosave one or both panels. A burst of manual edits becomes one 'Manual edit' version."""
    state = job["rephrase"]
    orig_file, reph_file, _ = files(job["dir"])
    n = len(state["raw"])
    if original is not None:
        state["original"] = align(original, n)
        orig_file.write_text(to_text(state["original"]), encoding="utf-8")
    if rephrased is not None:
        rephrased = align(rephrased, n)
        if rephrased != state["rephrased"]:
            state["rephrased"] = rephrased
            reph_file.write_text(to_text(rephrased), encoding="utf-8")
            latest = state["versions"][0] if state["versions"] else None
            if latest and latest["label"] == "Manual edit" and time.time() - latest["ts"] < 60:
                latest.update(text=rephrased, ts=time.time())
            else:
                add_version(job, "Manual edit", rephrased)
            write_versions(job)


def add_version(job, label, paragraphs):
    state = job["rephrase"]
    state["versions"].insert(0, {"id": f"v{int(time.time() * 1000)}", "ts": time.time(),
                                 "label": label, "text": list(paragraphs)})
    del state["versions"][MAX_VERSIONS:]
    write_versions(job)


def write_versions(job):
    files(job["dir"])[2].write_text(json.dumps(job["rephrase"]["versions"], ensure_ascii=False),
                                    encoding="utf-8")


def set_rephrased(job, paragraphs, label):
    state = job["rephrase"]
    state["rephrased"] = align(paragraphs, len(state["raw"]))
    files(job["dir"])[1].write_text(to_text(state["rephrased"]), encoding="utf-8")
    add_version(job, label, state["rephrased"])


def restore(job, version_id):
    """Bring back an old version as the newest one; nothing newer is deleted."""
    v = next((v for v in job["rephrase"]["versions"] if v["id"] == version_id), None)
    if not v:
        raise ValueError("That version no longer exists.")
    stamp = time.strftime("%H:%M:%S", time.localtime(v["ts"]))
    set_rephrased(job, v["text"], f"Restored {v['label']} ({stamp})")


def reset_original(job):
    save(job, original=job["rephrase"]["raw"])


# ---------------------------------------------------------------- rewriting

def ask(client, messages, temperature):
    resp = client.chat.completions(model=MODEL, messages=messages, temperature=temperature,
                                   reasoning_effort=None, max_tokens=4096)
    return strip_think(resp.choices[0].message.content)


def parse_numbered(text, n):
    """'[1] ... [2] ...' -> list of n paragraphs, or None if the numbering doesn't match."""
    parts = MARK.split(text or "")
    found = {int(parts[k]): parts[k + 1].strip() for k in range(1, len(parts) - 1, 2)}
    if sorted(found) != list(range(1, n + 1)):
        return None
    return [found[i] for i in range(1, n + 1)]


def rewrite_chunk(client, texts, previous, tone, target):
    """Rewrite several paragraphs in one call, so the model sees the whole thought.
    Returns (paragraphs or None, lost facts, invented facts)."""
    extra, temperature = TONES[tone]
    lo, hi = target
    user = ""
    if previous:
        user += f"The text just before this (already rewritten, for flow only; don't repeat it):\n{previous}\n\n"
    numbered = "\n\n".join(f"[{i}] {t}" for i, t in enumerate(texts, 1))
    user += (f"Rewrite these {len(texts)} paragraphs. Aim for {lo}-{hi} words in total.\n\n{numbered}")
    messages = [{"role": "system", "content": BASE_PROMPT + (f"\n{extra}" if extra else "")},
                {"role": "user", "content": user}]
    source = " ".join(texts)

    def check(out):
        paras = parse_numbered(out, len(texts))
        if paras is None:
            return None, [], [], 0
        joined = " ".join(paras)
        lost, invented = fact_diff(source, joined)
        return paras, lost, invented, len(joined.split())

    out = ask(client, messages, temperature)
    paras, lost, invented, n = check(out)
    problems = []
    if paras is None:
        problems.append(f"Return exactly {len(texts)} paragraphs, each starting with [1], [2] and so on")
    if lost:
        problems.append("Keep these exactly as written: " + ", ".join(lost))
    if invented:
        problems.append("Don't add: " + ", ".join(invented))
    if paras is not None and not lo <= n <= hi:
        problems.append(f"Your version had {n} words; it must be {lo}-{hi} words")
    if problems:  # one retry, saying exactly what went wrong
        retry = check(ask(client, messages + [{"role": "assistant", "content": out},
                                              {"role": "user", "content": ". ".join(problems) + ". Try again."}],
                          temperature))
        if retry[0] is not None:
            paras, lost, invented, n = retry
    return paras, lost, invented


def chunks_of(indexes, sources):
    chunk, size = [], 0
    for p in indexes:
        words = len(sources[p].split())
        if chunk and size + words > CHUNK_WORDS:
            yield chunk
            chunk, size = [], 0
        chunk.append(p)
        size += words
    if chunk:
        yield chunk


def run_rephrase(job, client, tone, progress):
    """Rewrite the transcript, a chunk of paragraphs per call (the previous chunk is passed along
    for flow). If a name or number changes in a paragraph, that paragraph keeps your wording."""
    state = job["rephrase"]
    # "Rephrase" and "Rephrase again" start from your (edited) original; tones from the current version.
    sources = list(state["original"] if tone in ("rephrase", "again") else state["rephrased"])
    out, flags, notes, previous = [""] * len(sources), {}, [], ""
    chunks = list(chunks_of([p for p, t in enumerate(sources) if t.strip()], sources))
    for k, chunk in enumerate(chunks, 1):
        progress(f"{LABELS[tone]}: part {k}/{len(chunks)} (sarvam-105b)…")
        texts = [sources[p] for p in chunk]
        base = sum(word_count(t, skip_fillers=tone in ("rephrase", "again")) for t in texts)
        ratio = (0.6, 0.8) if tone == "shorter" else (0.8, 1.2)
        target = (max(1, int(base * ratio[0])), max(2, round(base * ratio[1] + 0.49)))
        paras, lost, invented = rewrite_chunk(client, texts, previous, tone, target)
        if paras is None:
            for p in chunk:
                out[p] = sources[p]
                flags[str(p)] = {"lost": [], "invented": [], "message": "The rewrite came back in the "
                                 "wrong shape, so your text was kept. Try again."}
            continue
        for p, new in zip(chunk, paras):
            mine = {norm_word(w) for w in sources[p].split()}
            theirs = {norm_word(w) for w in new.split()}
            bad_lost = [t for t in lost if norm_word(t) in mine]
            bad_new = [t for t in invented if norm_word(t) in theirs]
            if bad_lost or bad_new:
                # Keep your wording for this paragraph and show what the rewrite changed.
                flags[str(p)] = {"lost": bad_lost, "invented": bad_new,
                                 "message": "The rewrite changed a name or number, so your wording was kept here."}
                new = sources[p]
            out[p] = new
        n = sum(len(out[p].split()) for p in chunk)
        if base >= 20 and not target[0] <= n <= target[1]:
            notes.append(f"Part {k} is {n} words; the target was {target[0]}-{target[1]}.")
        previous = " ".join(out[p] for p in chunk)[-1500:]
    state["flags"], state["notes"] = flags, notes
    set_rephrased(job, out, LABELS[tone])


# ---------------------------------------------------------------- audio

def voice_key(voice, language):
    """Cache key for a Sarvam voice (Fish keys come from fish.voice_key); mirrored in the page."""
    v = voice["type"]
    if v == "stock":
        v += f"|{voice['model']}|{voice['speaker']}"
    return f"{v}|{float(voice.get('pace', 1.0)):.2f}|{language}"


def sentence_file(text, vkey):
    return "sent_" + hashlib.sha1(f"{vkey}|{text}".encode("utf-8")).hexdigest()[:16] + ".wav"


def sarvam_speaker(client, job, voice, clone_langs, tts_langs, progress):
    """Says text with Sarvam: your cloned voice, or a stock bulbul voice."""
    folder, language = Path(job["dir"]), job["settings"]["language"]
    clone = voice["type"] == "clone"
    allowed = clone_langs if clone else tts_langs
    if language not in allowed:
        raise RuntimeError(f"'{language}' isn't supported for this voice. Supported: {', '.join(allowed)}.")
    pace = float(voice.get("pace", 1.0))
    ref = None
    if clone:
        refs = job.get("references")
        if not refs:
            progress("Picking a clean sample of your voice…")
            refs = pick_references(job["words"], Track(read_wav(folder / "base.wav")), job["duration"])
            job["references"] = refs
        ref = cut_wav(folder / "base.wav", refs[0][0], refs[0][1], folder / "reference0.wav")

    def say(text):
        if clone:
            resp = client.voice_cloning.convert(
                text=text, ref_audio=("reference.wav", ref, "audio/wav"), language_code=language,
                pace=pace, speech_sample_rate=RATE, output_audio_codec="wav", remove_background_noise=True)
            parts = [getattr(resp, "audio_b64", None) or resp.audio]
        else:
            resp = client.text_to_speech.convert(
                text=text, language_code=language, speaker=voice["speaker"], model=voice["model"],
                pace=pace, speech_sample_rate=24000, output_audio_codec="wav")  # same rate as classic mode
            parts = resp.audios
        samples = array.array("h")
        for b64 in parts:
            samples.extend(decode(base64.b64decode(b64)))
        return trim_silence(samples)

    model = "voice cloning" if clone else voice["model"]
    label = "Sarvam voice cloning" if clone else f"Sarvam {voice['model']} ({voice['speaker']})"
    return NS(key=voice_key(voice, language), label=label, provider="Sarvam", model=model, say=say)


def voice_clips(folder, texts, spk, force, progress, what="sentence"):
    """Each text's audio from the cache, or newly made. Returns ([(name, samples)], number made)."""
    out, made, done = [], 0, set()
    for n, text in enumerate(texts, 1):
        name = sentence_file(text, spk.key)
        if (text in force and text not in done) or not (folder / name).exists():
            progress(f"Voicing {what} {n}/{len(texts)} ({spk.label})…")
            write_wav(folder / name, spk.say(text))
            made += 1
            done.add(text)   # a sentence that appears twice is made once
        # Pauses are capped at join time (not when saving), so cached clips get it too.
        out.append((name, tighten_pauses(read_wav(folder / name), PAUSE_CAP)))
    return out, made


def join_clips(clips, paragraph_of=None):
    """Loudness-match clips to their median and join them with 0.25s / 0.6s gaps."""
    levels = sorted(active_db(c) for _, c in clips)
    target = levels[len(levels) // 2]
    out, spans = silence(0.3), []
    for k, (name, samples) in enumerate(clips):
        if k:
            same = paragraph_of is None or paragraph_of[k] == paragraph_of[k - 1]
            out.extend(silence(SENTENCE_GAP if same else PARAGRAPH_GAP_AUDIO))
        g = 10 ** (max(-10.0, min(10.0, target - active_db(samples))) / 20)
        start = len(out) / RATE
        out.extend(array.array("h", (clip16(x * g) for x in samples)))
        spans.append((round(start, 3), round(len(out) / RATE, 3)))
    out.extend(silence(0.5))
    return out, spans


def generate_audio(job, spk, force, progress):
    """Make (or reuse) each sentence's audio, then join with natural gaps and loudnorm."""
    folder, state = Path(job["dir"]), job["rephrase"]
    items = sentences(state["rephrased"])
    if not items:
        raise RuntimeError("There's no rephrased text to voice yet.")
    clips, made = voice_clips(folder, [t for _, t in items], spk, force, progress)
    progress("Joining sentences…")
    out, spans = join_clips(clips, [p for p, _ in items])
    timings = [{"p": p, "text": text, "file": name, "start": a, "end": b}
               for (p, text), (name, _), (a, b) in zip(items, clips, spans)]
    write_wav(folder / "rephrased_joined.wav", out)
    loudnorm(folder / "rephrased_joined.wav", folder / "rephrased.wav")
    run(["ffmpeg", "-y", "-v", "error", "-i", str(folder / "rephrased.wav"), "-c:a", "libmp3lame",
         "-b:a", "192k", str(folder / "rephrased.mp3")])
    write_srt(folder / "rephrased.srt", timings)
    loud, peak = measure_loudness(folder / "rephrased.wav")
    state["audio"] = {"vkey": spk.key, "voice_label": spk.label, "provider": spk.provider,
                      "model": spk.model, "sentences": timings, "made": made,
                      "duration": round(len(out) / RATE, 3), "loudness": loud, "true_peak": peak}
    return made, len(items)


def compare(job, speakers, progress, count=3):
    """The same first few sentences in each voice, side by side (files saved in the job folder)."""
    folder, state = Path(job["dir"]), job["rephrase"]
    texts = [t for _, t in sentences(state["rephrased"])][:count]
    if not texts:
        raise RuntimeError("There's no rephrased text to compare yet.")
    results, names = [], []
    for k, spk in enumerate(speakers):
        clips, _ = voice_clips(folder, texts, spk, set(), progress, what=f"compare sample")
        out, _ = join_clips(clips)
        name = f"compare_{k}_{spk.provider.split()[0].lower()}.wav"
        write_wav(folder / "compare_joined.wav", out)
        loudnorm(folder / "compare_joined.wav", folder / name)
        results.append({"file": name, "label": spk.label, "provider": spk.provider, "model": spk.model,
                        "sentences": [c[0] for c in clips]})
        names += [name] + [c[0] for c in clips]
    state["compare"] = {"texts": texts, "voices": results, "time": time.time()}
    return names


def silence(seconds):
    return array.array("h", bytes(2 * int(round(seconds * RATE))))


def write_srt(path, timings):
    lines = [f"{n}\n{srt_time(t['start'])} --> {srt_time(t['end'])}\n{t['text']}\n"
             for n, t in enumerate(timings, 1)]
    Path(path).write_text("\n".join(lines), encoding="utf-8")


# ---------------------------------------------------------------- video

def make_video(job, kind, orientation, progress):
    folder, audio = Path(job["dir"]), job["rephrase"].get("audio")
    if not audio:
        raise RuntimeError("Generate the audio first.")
    dur = audio["duration"]
    common = ["-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p",
              # Stereo: ffmpeg 9.1's AAC encoder can stall on mono audio at 192k.
              "-c:a", "aac", "-b:a", "192k", "-ac", "2", "-movflags", "+faststart"]
    if kind == "voiceover":
        progress("Putting the new voice over your video…")
        out = "rephrased_voiceover.mp4"
        # Loop the video if the audio is longer; -t trims it to the audio length either way.
        run(["ffmpeg", "-y", "-v", "error", "-stream_loop", "-1", "-i", str(folder / job["source"]),
             "-i", str(folder / "rephrased.wav"), "-map", "0:v:0", "-map", "1:a:0", "-t", f"{dur:.3f}",
             *common, str(folder / out)])
    else:
        progress("Making the captions video…")
        w, h = (1080, 1920) if orientation == "vertical" else (1920, 1080)
        out = f"rephrased_captions_{orientation}.mp4"
        # libass sizes text against a 288px-high canvas, so these values scale with the video.
        size, margin = (18, 30) if orientation == "vertical" else (16, 40)
        # Alignment=10 is "middle centre" (ffmpeg reads SRT styles with the old SSA numbering).
        style = (f"FontName=Arial,FontSize={size},Bold=1,PrimaryColour=&H00FFFFFF,BorderStyle=1,"
                 f"Outline=0,Shadow=0,Alignment=10,MarginL={margin},MarginR={margin},WrapStyle=0")
        # Run inside the job folder so the subtitles filter gets a plain relative path
        # (Windows drive letters need awkward escaping in filter arguments).
        run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c=0x16202c:s={w}x{h}:r=30:d={dur:.3f}",
             "-i", "rephrased.wav", "-vf", f"subtitles=rephrased.srt:force_style='{style}'",
             "-map", "0:v:0", "-map", "1:a:0", "-shortest", *common, out], cwd=folder)
    info = probe(folder / out)
    return out, info
