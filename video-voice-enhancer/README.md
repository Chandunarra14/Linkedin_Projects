# Video Voice Enhancer

A local web app that cleans up a video's audio, fixes what you said, and re-voices it using the Sarvam AI API.

## Setup

1. **Install Python 3.10+** from https://www.python.org.
2. **Install ffmpeg:**
   - Windows: `winget install ffmpeg` (then open a new terminal)
   - Mac: `brew install ffmpeg`
3. **Install the Python packages:**
   ```
   pip install -r requirements.txt
   ```
4. **Add your API keys** to the `.env` file next to `app.py`:
   ```
   SARVAM_API_KEY=your_key_here
   FISH_API_KEY=your_fish_key_here
   ```
   - Sarvam: get a key at https://dashboard.sarvam.ai. Without it, only "Clean audio only" works.
   - Fish Audio (optional): get a key at https://fish.audio (API Keys page). Without it, the Fish option is hidden.
5. **Start the app:**
   ```
   python app.py
   ```
6. Open **http://127.0.0.1:5000** in your browser.

## The four modes

| Mode | What it does |
|---|---|
| **Natural edit (keep my real voice)** | Keeps your original recording. Only the words you change are re-spoken in your cloned voice, inside a short window. Long pauses and fillers are trimmed. |
| **Rephrase full transcript** | Rewrites everything you said into a smooth, confident script, then voices it in your cloned voice or a Sarvam voice. Optionally puts it on your video or on a captions background. |
| **Fix words + re-voice** | Re-voices every line with your cloned voice or a Sarvam voice. |
| **Clean audio only** | Noise reduction and volume leveling. No API key needed. |

## How Natural edit works

1. **Upload.** The app makes two copies of your audio:
   - Your **original audio with light cleanup**. This is what ends up in the video.
   - A **heavily cleaned copy**, used only for speech-to-text.

   It transcribes every word with its timing. Each word's start and end are moved to the quietest point within 40 ms, so cuts never land in the middle of a sound.
2. **Fix the words.** Your transcript is shown as words, grouped by sentence.
   - **Click** a word to hear it, with 0.3 s of context on each side.
   - **Double-click** a word to replace it, remove it, mark it "fix pronunciation", or keep the pause after it.
   - Yellow words are **"check this"**: their timing looks odd, so they may be misheard.
   - Struck-through words are **fillers** that will be cut.
   - Smart cleanup only **suggests** changes. You accept or reject each one.
3. **Pauses, fillers, pronunciation.** Set the pause rules, then click **Build preview**. For each edited word the app:
   - takes a window from the word before to the word after, widened to a natural pause if one is within 0.4 s;
   - makes 3 takes in your cloned voice, using an 8–15 s sample of your own voice from this video;
   - picks the take closest to the original in length, loudness and pitch;
   - fits it to the window, keeping any speed change within 0.85x–1.15x;
   - matches its loudness, lays your real room tone under it, and crossfades the edges.

   Pause and filler cuts remove the same moment from video and audio, with a 2-frame video crossfade and a 20 ms audio crossfade.
4. **Quality check.** Before you can export, the app shows:
   - for each patch: the change in length and loudness, before/after audio, and all 3 takes to switch between;
   - every cut, with Preview and Undo buttons;
   - for the whole video: loudness (target -16 LUFS), true peak (below -1.5 dBTP), and that video and audio lengths match within 1 frame;
   - a fresh speech-to-text of the edited audio, compared word by word with your transcript.

   Every warning has a **Fix** link that jumps to that word.
5. **Export.** H.264 video (preset medium, CRF 18) at the original frame rate and size, with AAC 192k audio. You also get an `.srt` file and an `edit_list.json` of every patch and cut.

## How Rephrase full transcript works

Models: speech-to-text **saaras:v4**, rewriting **sarvam-105b**, your voice **voice cloning**, stock voices **bulbul:v3** or **bulbul:v4-flash**. The page shows the model next to each button.

1. **Upload.** The app makes a word-level transcript, the same way Natural edit does, and groups it into paragraphs. A new paragraph starts after a full stop followed by a pause of 1.5 s or more, or after 5 sentences.
2. **Rephrase.** sarvam-105b rewrites the paragraphs, up to about 600 words per call, so it sees whole thoughts. It removes fillers, repeats and false starts, and keeps your points in order. Each call gets a word target within ±20% of your word count, not counting fillers.
3. **Fact check.** Every number and capitalised name in your text must survive, and no new ones may appear. If one is changed, the app retries once and says which word went wrong. If it's still wrong, that paragraph keeps your original wording and the word is highlighted.
4. **Edit both sides.** Original on the left, rephrased on the right, paragraph by paragraph.
   - Everything saves automatically, less than a second after you stop typing, to `original_edited.txt` and `rephrased.txt` in the job folder.
   - **Rephrase from my edited original** rewrites from your fixed text.
   - **Reset original** asks first, then brings back the transcript as first heard.
   - **Rephrase again**, **More casual**, **More professional** and **Shorter** (about 30% shorter) each make a new version.
5. **Versions.** The last 10 versions are kept with times: each rephrase, each tone change, and each burst of typing. Preview any version, or restore it. Restoring adds it as the newest version; nothing is deleted.
6. **Generate audio.** Each sentence is voiced on its own, then:
   - edge silence is trimmed, and pauses inside a sentence are capped at 0.35 s;
   - each sentence is matched in loudness to the others;
   - sentences are joined with 0.25 s gaps (0.6 s between paragraphs), and the whole track is set to -16 LUFS with true peak below -1.5 dBTP.

   Each sentence is cached by its text, voice and pace. Sentences you edit after the audio exists are marked **changed**, and **Regenerate changed sentences** remakes only those. Every sentence also has its own play and **Regenerate** buttons.

   Downloads: `.mp3`, `.wav`, the script as `.txt`, and an `.srt` timed to the sentences.
7. **Make a video (optional):**
   - **Voiceover on my video:** the new audio over your original video, trimmed or looped to fit. Your lips won't match.
   - **Audio + captions:** a plain background at 1080×1920 (vertical) or 1920×1080, with each sentence shown as a caption while it's spoken.

   Both use H.264 (CRF 18) with AAC 192k audio.

**Jobs survive a refresh or restart.** Each job is saved as `job.json` in its folder. The page remembers the last job (address `#job=<id>`, or **Reopen it** on the upload card). If the app stopped while a step was running, the job reopens with a message asking you to run that step again.

## Fish Audio (second voice provider)

Every place you pick a voice has a **Voice provider** dropdown: **Sarvam clone**, **Sarvam stock voice**, or **Fish Audio clone**. Natural edit offers the two clone options. Fish works in all three speech modes:
- **Fix words + re-voice:** each line in your Fish voice.
- **Natural edit:** each patched word gets 3 Fish takes, fitted and loudness-matched exactly like the Sarvam patches.
- **Rephrase full transcript:** sentence-by-sentence audio, cached by text + provider + voice + settings.

**Models**

| Model | Cost | Notes |
|---|---|---|
| `s3-pro-free` (default) | Free, under Fish's fair-use limits | Fish's current model. The old `s2.1-pro-free` is retired; Fish now routes it to this one. |
| `s3-pro` | $15 per 1M bytes of text (about 12 hours of speech) | Same model, paid, with no fair-use limits. Needs API credit. |
| `s2.1-pro` | Same price | Older model. The only one where temperature and top-p change the sound. |

**Your voice**
- The app builds a sample from up to 2 minutes of this video's **original** audio, cleaned lightly (highpass 80 Hz and loudness only, no noise reduction).
- It uses the word timings to cut out fillers and long pauses, then splits the speech into 15–28 s clips, each with its transcript.
- **Saved voice (default):** the app creates a private Fish voice from these clips once and stores its id in the job folder (`fish_sample/meta.json`). Later runs reuse it.
- **Reference clip:** sends the best clip and its transcript with every request instead.
- **Upload a voice sample:** a separate clean recording (1–3 minutes), cleaned the same way. It's split into clips and transcribed with saaras:v4, then saved in `voices/` so you can use it with any video.

**Settings**
- **Speed:** 0.7–1.3x.
- **Text normalisation:** reads numbers and dates naturally.
- **Temperature and top-p:** shown only for `s2.1-pro`. Fish says S3 Pro accepts them but ignores them.
- **Pronunciation fixes:** swapped into the text before sending. This matches Fish's own "alias" pronunciation rules; the Fish Python SDK doesn't support its dictionaries yet.

**Compare voices** (Rephrase screen) voices the same first 3 sentences with Sarvam clone and with Fish clone, side by side. The files are saved in the job folder.

**Limits and errors**
- On the $0 plan, Fish allows 5 requests at the same time. It publishes no numbers for the free model's fair-use limit.
- A rate-limit (429) or server error is retried 3 times with waits of 2, 5 and 10 s, then shown as a clear message. The app never switches to Sarvam on its own.
- A paid model with no credit (402) says so straight away.
- Every result shows which provider and model made it: the Rephrase audio, each Natural edit patch, the Fix words + re-voice result, and `edit_list.json`.

## What's different from what was asked, and why

- **No per-word confidence.** Sarvam's speech-to-text doesn't return a confidence score for each word. "Check this" flags words with suspicious timing instead: words that couldn't be timed, very short words, or unusually long words.
- **3 takes without a seed.** The voice-cloning API has no seed or temperature setting, so repeated calls aren't guaranteed to differ. The 3 takes are made different on purpose:
  - Take 1: natural pace.
  - Take 2: the server fits it to the window length.
  - Take 3: pace adjusted from take 1, using a second voice sample when there is one.

  Any speed change the server makes counts toward the 0.85–1.15x limit.
- **"Before a key point" isn't detected automatically.** There's no reliable way to spot that from audio. Click the pause marker, or tick "keep the pause after this word", to keep it.
- **Fact check limits.** After cleanup, the app checks that no number or capitalised word (names, companies, tools) was dropped, changed or added. If one was, the original line is kept and flagged. Job titles written in lowercase are protected only by the instruction to the AI, not by the code check. Scripts without capital letters, like Hindi or Tamil, get the number check only.
- **Patch loudness is approximate.** It's measured as the speech level in dB, not K-weighted LU. Whole-video loudness and true peak use ffmpeg's EBU R128 meter.
- **Audio crossfades are done in Python, not with ffmpeg's `acrossfade` filter.** It's the same equal-power fade, but this keeps each audio cut exactly as long as its 2-frame video crossfade, so lip sync can't drift.
- **Audio becomes mono, 48 kHz.** Stereo recordings are mixed down to mono.
- **Variable-frame-rate video** (common from phones) is converted to a constant rate at its average frame rate.
- **Sentences.** Verbatim transcripts sometimes have no punctuation, so any gap longer than the "between sentences" setting also counts as a sentence break.
- **Rephrase: rewritten in parts, not one paragraph at a time.** Rewriting each paragraph on its own made the model finish cut-off sentences with made-up lines and repeat points. Paragraphs are now rewritten together, numbered, so the side-by-side view still lines up. The ±20% length check applies to each part (about 600 words). If a part misses it, a note appears above the panels.
- **Rephrase: the fact check can't catch every new claim.** It catches changed or added names and numbers. A made-up sentence without either, like "it's lightweight and end-to-end", is blocked only by the instruction to the AI. Read the rephrased side before you publish.
- **Rephrase: "changed" means the text changed.** If you change the voice or pace, every sentence needs remaking. The page says so, and **Generate audio** remakes them all.
- **Rephrase videos have stereo audio.** ffmpeg 9.1's AAC encoder can freeze on mono audio at 192k, so the two Rephrase videos use stereo.
- **Fish: `s2.1-pro-free` no longer exists as its own model.** Fish routes it to `s3-pro-free`, so that's the default. The paid choices are `s3-pro` and `s2.1-pro`.
- **Fish: pronunciation fixes are text substitution.** Fish has pronunciation dictionaries, but the official Python SDK (1.11) can't send them, so the replacement is done in the text. That's what Fish's "alias" entries do too.
- **Fish: no "fit into N seconds" option.** Sarvam can stretch a Natural edit take to fit the gap; Fish can't. So the 3 Fish takes are:
  - natural speed;
  - speed set to fit the gap;
  - that speed again, with a different clip of your voice when using reference clips (otherwise a fresh take of the saved voice).

  Fish speed is generated, not stretched, so it doesn't count toward the 0.85–1.15x limit. The "never squeeze" rule still applies.
- **Fish: Fix words + re-voice uses whole lines for the voice sample.** That mode has no word timings, so fillers can't be cut out of the sample there. The other two modes cut them.
- **Lip-sync isn't built yet.** The toggle is there but disabled. This laptop has no NVIDIA GPU, so local models are slow or won't run. You need to pick an option first: a paid API (sync.so lipsync-2 or 2-pro, about $0.10–0.17 per patched word) or local Wav2Lip (free, but blurry and non-commercial only).

## Tests

No API calls are made. The tests use a fake Sarvam client and synthetic videos.

```
python tests/test_flow.py      # Clean audio only and Fix words + re-voice
python tests/test_natural.py   # Natural edit
python tests/test_rephrase.py  # Rephrase full transcript
python tests/test_fish.py      # Fish Audio in all modes (fake Fish client)
```

## Notes

- Your files are stored in `jobs/` on your machine. Delete that folder any time to free space.
- Uploaded voice samples are in `voices/`. Saved Fish voices stay in your Fish account (private) until you delete them on fish.audio.
