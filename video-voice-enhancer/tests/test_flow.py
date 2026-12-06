"""End-to-end test with a fake Sarvam client. Run: python tests/test_flow.py

Makes a 12s test video (testsrc + a sine tone that switches on and off to fake speech),
then drives the whole app through Flask's test client: clean mode, stock voice, clone voice.
No real API calls are made.
"""

import base64
import io
import json
import math
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import app as appmod  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="vve_test_"))
appmod.JOBS_DIR = TMP / "jobs"                       # keep test jobs out of the real folder
appmod.DICT_ID_FILE = TMP / "dict_id"
appmod.get_api_key = lambda: "test-key-not-real"     # pretend a key exists

# Fake "speech": tone 0.5-3.0s, a 0.4s pause (should merge), 3.4-8.0s, then 9.0-11.5s.
# Expected segments: [0.5, 8.0] (7.5s, also the clone reference) and [9.0, 11.5].
TONE = "(between(t,0.5,3.0)+between(t,3.4,8.0)+between(t,9.0,11.5))*0.5*sin(2*PI*440*t)"
FAKE_CLIP_SECONDS = 3.5  # longer than the 3.0s gap after segment 2, so atempo must kick in


def make_video(path, vcodec_args):
    subprocess.run(["ffmpeg", "-y", "-v", "error",
                    "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=12",
                    "-f", "lavfi", "-i", f"aevalsrc='{TONE}':s=48000:d=12",
                    *vcodec_args, "-shortest", str(path)], check=True)


def tone_wav(seconds, rate=24000, freq=220):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * freq * i / rate)))
                               for i in range(int(seconds * rate))))
    return buf.getvalue()


def wav_seconds(data):
    with wave.open(io.BytesIO(data)) as w:
        return w.getnframes() / w.getframerate()


class FakeClient:
    """Mimics the parts of sarvamai.SarvamAI the app uses, and records the calls."""

    def __init__(self):
        self.calls = []
        clip = base64.b64encode(tone_wav(FAKE_CLIP_SECONDS)).decode()
        half = base64.b64encode(tone_wav(FAKE_CLIP_SECONDS / 2)).decode()

        def transcribe(**kw):
            self.calls.append(("transcribe", kw))
            assert kw["model"] == "saaras:v4" and kw["mode"] == "transcribe"
            assert wav_seconds(kw["file"][1]) <= 30, "REST STT only accepts < 30s"
            return NS(transcript="umm so I I love sequel and post gress", language_code="en-IN")

        def chat(**kw):
            self.calls.append(("chat", kw))
            # First line: a good cleanup. Second line: the AI swaps a product name -> must be rejected.
            out = "So I love SQL and PostgreSQL." if len(self.named("chat")) == 1 else "So I love MySQL and PostgreSQL."
            return NS(choices=[NS(message=NS(content="<think>pondering</think>" + out))])

        def tts(**kw):
            self.calls.append(("tts", kw))
            return NS(audios=[half, half])  # two parts, like long text can return

        def clone(**kw):
            self.calls.append(("clone", kw))
            return NS(audio=clip)

        def dict_create(**kw):
            self.calls.append(("dict_create", kw))
            return NS(dictionary_id="p_fake123")

        def dict_update(**kw):
            self.calls.append(("dict_update", kw))
            return NS(dictionary_id=kw["dict_id"])

        self.speech_to_text = NS(transcribe=transcribe)
        self.chat = NS(completions=chat)
        self.text_to_speech = NS(convert=tts)
        self.voice_cloning = NS(convert=clone)
        self.pronunciation_dictionary = NS(create=dict_create, update=dict_update)

    def named(self, name):
        return [kw for n, kw in self.calls if n == name]


def ffprobe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name:format=duration",
                          "-of", "json", str(path)], capture_output=True, check=True).stdout
    info = json.loads(out)
    return {s["codec_type"]: s["codec_name"] for s in info["streams"]}, float(info["format"]["duration"])


def wait(client, job_id, until, timeout=120):
    end = time.time() + timeout
    while time.time() < end:
        job = client.get(f"/api/job/{job_id}").get_json()
        if job["status"] == "error":
            raise AssertionError(f"Job failed: {job['error']}")
        if job["status"] in until:
            return job
        time.sleep(0.2)
    raise AssertionError(f"Timed out waiting for {until}; last state: {job['status']} / {job['progress']}")


def upload(client, video, **form):
    with open(video, "rb") as f:
        data = {"video": (f, f"my test video{Path(video).suffix}"), **form}
        res = client.post("/api/upload", data=data, content_type="multipart/form-data")
    assert res.status_code == 200, res.get_json()
    return res.get_json()["job_id"]


def check_video(path, name):
    streams, dur = ffprobe(path)
    assert streams.get("video") == "h264", f"{name}: video is {streams.get('video')}"
    assert streams.get("audio") == "aac", f"{name}: audio is {streams.get('audio')}"
    assert abs(dur - 12) < 0.3, f"{name}: duration {dur}"
    print(f"  ok  {name}: h264 + aac, {dur:.2f}s")


def srt_times(text):
    to_s = lambda h, m, s, ms: int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000
    pat = r"(\d+):(\d+):(\d+),(\d+) --> (\d+):(\d+):(\d+),(\d+)"
    return [(to_s(*m[:4]), to_s(*m[4:])) for m in re.findall(pat, text)]


def main():
    mp4, mkv = TMP / "test.mp4", TMP / "test.mkv"
    make_video(mp4, ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac"])
    # Theora can't be stream-copied into mp4, which forces the libx264 re-encode fallback.
    make_video(mkv, ["-c:v", "libtheora", "-c:a", "libvorbis"])
    fake = FakeClient()
    appmod.get_client = lambda: fake
    client = appmod.app.test_client()

    print("Page + guards")
    assert client.get("/").status_code == 200
    real_key = appmod.get_api_key
    appmod.get_api_key = lambda: ""
    with open(mp4, "rb") as f:
        res = client.post("/api/upload", data={"video": (f, "x.mp4"), "mode": "revoice"},
                          content_type="multipart/form-data")
    assert res.status_code == 400 and "SARVAM_API_KEY" in res.get_json()["error"]
    appmod.get_api_key = real_key
    print("  ok  re-voice without a key is refused with a clear message")

    print("Clean audio only (mp4, then theora .mkv to test the re-encode fallback)")
    for video in (mp4, mkv):
        job_id = upload(client, video, mode="clean")
        job = wait(client, job_id, {"done"})
        folder = appmod.JOBS_DIR / job_id
        check_video(folder / job["outputs"]["video"], f"clean {video.suffix}")
        assert "srt" not in job["outputs"]
    assert not fake.calls, "clean mode must not call the API"

    print("Transcribe")
    job_id = upload(client, mp4, mode="revoice", language="unknown", ai_cleanup="1",
                    word_fixes="post gress => PostgreSQL\nsequel => SQL")
    job = wait(client, job_id, {"review"})
    segs = job["segments"]
    print("  segments:", [(s["start"], s["end"]) for s in segs])
    assert len(segs) == 2, segs
    assert abs(segs[0]["start"] - 0.5) < 0.15 and abs(segs[0]["end"] - 8.0) < 0.15, "0.4s pause should merge"
    assert abs(segs[1]["start"] - 9.0) < 0.15 and abs(segs[1]["end"] - 11.5) < 0.15
    assert segs[0]["original"] == "umm so I I love sequel and post gress"
    assert segs[0]["text"] == "So I love SQL and PostgreSQL.", segs[0]["text"]  # think stripped
    assert segs[0]["flag"] is None
    assert segs[1]["text"] == "umm so I I love SQL and PostgreSQL", "changed name -> keep the original"
    assert "name or number" in segs[1]["flag"]
    assert job["settings"]["language"] == "en-IN", "auto-detect should take the detected language"
    stt = fake.named("transcribe")[0]
    assert stt["language_code"] == "unknown" and stt["keyterms"] == ["PostgreSQL", "SQL"]
    assert fake.named("chat")[0]["model"] == "sarvam-105b"
    print("  ok  2 segments, word fixes, AI cleanup, fact guard, keyterms, detected language")

    # File route only serves the job's own source and outputs.
    assert client.get(f"/api/job/{job_id}/file/{job['source']}").status_code == 200
    for bad in ["clean16.wav", "..%2Fapp.py", "final.mp4"]:
        assert client.get(f"/api/job/{job_id}/file/{bad}").status_code == 404, bad
    print("  ok  file route blocks other filenames")

    edited = [dict(segs[0], text="So I love SQL."), segs[1]]

    print("Re-voice with a Sarvam stock voice")
    res = client.post(f"/api/job/{job_id}/generate", json={"segments": edited, "voice": {
        "type": "stock", "model": "bulbul:v3", "speaker": "shubh", "pace": 1.1,
        "pronunciations": "SQL = sequel"}})
    assert res.status_code == 200, res.get_json()
    job = wait(client, job_id, {"done"})
    folder = appmod.JOBS_DIR / job_id
    check_video(folder / job["outputs"]["video"], "stock voice")
    tts = fake.named("tts")
    assert len(tts) == 2 and tts[0]["dict_id"] == "p_fake123" and tts[0]["text"] == "So I love SQL."
    assert tts[0]["speech_sample_rate"] == 24000 and tts[0]["output_audio_codec"] == "wav"
    dict_json = json.loads(fake.named("dict_create")[0]["file"][1])
    assert dict_json == {"pronunciations": {"en-IN": {"SQL": "sequel"}}}
    times = srt_times((folder / "subtitles.srt").read_text(encoding="utf-8"))
    print("  srt:", times)
    assert abs(times[0][0] - 0.5) < 0.15 and abs(times[0][1] - 4.0) < 0.15
    # Clip 2 is 3.5s with 3.0s of room, so it is sped up to fit exactly.
    assert abs(times[1][0] - 9.0) < 0.15 and abs(times[1][1] - 12.0) < 0.1
    assert "run longer" not in job["progress"], job["progress"]
    with wave.open(str(folder / "voice.wav")) as w:
        assert w.getframerate() == 24000 and abs(w.getnframes() / 24000 - job["duration"]) < 0.05
    print("  ok  dictionary created, atempo fit, srt timings, wav length = video length")

    print("Re-voice with my cloned voice")
    res = client.post(f"/api/job/{job_id}/generate", json={"segments": edited, "voice": {
        "type": "clone", "pace": 1.0, "pronunciations": "SQL = sequel"}})
    assert res.status_code == 200, res.get_json()
    job = wait(client, job_id, {"done"})
    check_video(folder / job["outputs"]["video"], "clone voice")
    clone = fake.named("clone")
    assert len(clone) == 2
    assert clone[0]["text"] == "So I love sequel.", "clone mode must substitute pronunciations in text"
    ref_len = wav_seconds(clone[0]["ref_audio"][1])
    assert 6 <= ref_len <= 15, ref_len
    assert "ref_text" not in clone[0], "ref_text is deprecated in the docs"
    assert not fake.named("dict_update"), "clone mode doesn't use dictionaries"
    print(f"  ok  reference clip {ref_len:.2f}s, pronunciation substituted in text")

    # One more stock run to prove we update the saved dictionary instead of creating another.
    client.post(f"/api/job/{job_id}/generate", json={"segments": edited, "voice": {
        "type": "stock", "model": "bulbul:v4-flash", "speaker": "shubh_enhi_ads", "pace": 1.0,
        "pronunciations": "SQL = sequel"}})
    wait(client, job_id, {"done"})
    assert len(fake.named("dict_create")) == 1 and len(fake.named("dict_update")) == 1
    print("  ok  dictionary updated, not re-created")

    print("\nAll tests passed.")


if __name__ == "__main__":
    try:
        main()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)  # delete the test jobs folder
