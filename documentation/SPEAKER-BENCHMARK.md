# Who said what: benchmark of 2026-12-23

**Choice: three speaker models vote on every word (pyannote + Nemotron 3 + MOSS).** Whisper's words stay. pyannote still decides how many people there are and supplies the voice prints. It is in the app as the speaker mode `vote`, beside pyannote word by word (`app/vote.py`).

Separate option, weaker evidence: in Italian, also take the words themselves from MOSS (see below).

| Words given to the wrong speaker | Today | Chosen | Change |
|---|---|---|---|
| Italian, all 8 slices | 10.8% | 2.9% | about 75% fewer |
| Italian, 2 fresh slices | 14.8% | 5.0% | about 65% fewer |
| English, all 4 slices | 3.2% | 2.6% | about 20% fewer |
| English, 2 fresh slices | 3.2% | 2.9% | small, within noise |

"Fresh" slices were scored only after the choice of the vote was fixed. The plan then was to use MOSS's words in Italian; that part was moved to a separate option afterwards, because Plaud's transcript cannot judge whose words are right.

## Results

First number: words given to the wrong speaker (lower is better). Second: words that are both right and with the right speaker, out of all reference words (higher is better).

| Option | Italian, all | Italian, fresh | English, all | English, fresh |
|---|---|---|---|---|
| Today: whole phrase to the majority speaker | 10.8 / 74.6 | 14.8 / 71.4 | 3.2 / 92.4 | 3.2 / 92.3 |
| pyannote, word by word | 4.7 / 79.7 | 7.2 / 77.8 | 3.4 / 92.2 | 3.8 / 91.7 |
| Nemotron timing, pyannote names | 3.7 / 80.6 | 5.2 / 79.5 | 5.9 / 89.8 | 6.3 / 89.3 |
| DiCoW v3.3 alone | 2.6 / 82.9 | 4.4 / 83.1 | 2.4 / 86.9 | 2.9 / 87.5 |
| MOSS alone | 2.9 / 86.7 | 3.9 / 87.5 | 9.9 / 84.8 | 4.4 / 91.2 |
| **Vote of three, Whisper's words** (chosen) | **2.9 / 81.3** | **5.0 / 79.6** | **2.6 / 92.9** | **2.9 / 92.5** |
| Vote of three, MOSS's words (option for Italian) | 3.2 / 86.4 | 5.2 / 86.3 | 2.7 / 91.6 | 3.1 / 92.5 |
| Vote of four (adds DiCoW), Whisper's words | 2.5 / 81.6 | 4.4 / 80.1 | 2.6 / 93.0 | 2.9 / 92.5 |

Per Italian recording, wrong speaker, today -> chosen: A 22.4 -> 4.6, B 3.4 -> 2.4, C 4.7 -> 1.5.

Other combinations, on the slices where they were run:

| Combination | Result |
|---|---|
| pyannote and Nemotron averaged | Italian fresh 6.4, English fresh 3.9: little better than pyannote alone |
| Vote pyannote / Nemotron / DiCoW | Italian fresh 6.2, English fresh 3.3: DiCoW follows pyannote's turns, so it repeats its mistakes |
| Whisper's words, MOSS's speakers, no vote | Italian fresh 3.9, but 27.6 on one English slice |
| DiCoW only fills turns Whisper left empty | speakers unchanged, more wrong words (Italian slices: word error up 3 to 7 points) |
| SE-DiCoW instead of DiCoW (2 Italian, 2 English slices) | slightly worse than DiCoW, more memory |
| Vote of three + Qwen4 on doubtful passages (7 slices) | worse: 307 wrong words became 392 |
| pyannote word by word + Qwen4 (2 slices) | no gain: 239 wrong words became 242 |

## Why this one

- **No single model is safe.** MOSS merged two people on one English slice (27.8% wrong). Nemotron swapped voices on another (17.4%). pyannote is 12.2% wrong on the worst Italian slice. With the vote no slice is above 8.7%, and in English none is above 4.1%.
- **MOSS may hear more in Italian (the separate option).** Its word error rate is lower than Whisper's on every one of the 8 Italian slices (16.6% against 21.1% overall). In English Whisper is better (8.0% against 15.7%). This only measures agreement with Plaud's transcript. Using MOSS's words would also give up the glossary hints and the exact word times Whisper has now.
- **Short turns survive more often.** Of the turns of 0.3 s or more that pyannote finds, 79% keep words of their own today, 86% to 88% with the vote.
- **The fresh Italian slices do not favour the vote over MOSS alone:** 3.9 for MOSS alone, 5.0 for the vote (2.9 each on all slices). The case for the vote is safety: MOSS's one failure, in English, was large and gave no warning.
- **The vote of four** gains up to 0.6 points in Italian for one more 3.6 GB model. It can be added later.
- **DiCoW alone** names speakers very well, but got stuck repeating itself on one slice and has a word error rate of about 25% on the fresh slices.
- **Changing only the assignment rule** (no new model) already gives most of the Italian gain, but is slightly worse than today in English.

## Cost on the RTX 3070 (8 GB), per 10 minutes of audio

| Part | Time | Peak GPU memory | Fits beside Qwen4 |
|---|---|---|---|
| pyannote (already used) | about 25 s with loading | capped at 3.2 GB | yes |
| Nemotron 3 | 1 to 2 s | 0.25 GB | yes |
| MOSS 0.9B | about 3 min alone, 2 min per slice when two run together | about 3 GB alone, 4.9 GB for two | **no** |
| DiCoW v3.3 / SE-DiCoW | about 25 s | 2.0 / 2.6 GB | yes / no |
| Qwen4 check | 16 to 151 s | its own 4.4 GB | - |

A one-hour meeting would take roughly 12 to 20 minutes more than today, and must wait until Qwen4 has unloaded. All models run locally. Licences: MOSS Apache 2.0, Nemotron OpenMDW 1.1, DiCoW CC BY 4.0.

## Method

- Four recordings, twelve slices of about 10 minutes (two hours in all). Italian: A (2 speakers), B (3), C (3). English: E (4 to 7 labelled speakers per slice). Tuning slices: A1 A2 B1 B2 C1 C2 E1 E2. Fresh slices: A3 C3 E3 E4.
- Whisper large-v3-turbo as in the app, except int8_float16 to fit beside Qwen4. DiCoW was fed pyannote's turns, never DiariZen.
- Vote: each model's speakers are renamed to pyannote's by shared talking time (Nemotron inside a moving 60 s window). Two of three win; if all differ, MOSS decides. A single word shorter than 0.4 s goes back to its neighbour unless it stands alone between pauses.
- Scripts and raw numbers: `data/diar-bench/` (not in git), `ledger.jsonl` and `final.json`.

## Limits

- **The reference is Plaud's transcript, not a human one.** It has its own mistakes and hardly shows overlapping speech, so recovered overlap words count as errors. Differences below about 1 point mean little.
- **English rests on one stage interview,** clearer than a real meeting. Treat the English result as weak evidence. The AMI meeting corpus (Edinburgh University, true labels, tens of MB per meeting) would settle it, with the owner's OK to download.
- Fresh slices come from the same recordings as the tuning slices, so they do not prove the result on new voices or rooms.
- MOSS runs in pieces of at most 10 minutes, joined through pyannote's names. **Checked afterwards on one full recording** (B, 22 minutes, 3 pieces, in the app): wrong speaker 3.3% with pyannote word by word, 2.7% with the vote; no loss at the two joins (4.8% -> 1.9% and 2.3% -> 2.3% in the 60 s around them, about 100 words each). It took 8.6 minutes, and the whole card peaked at 5.1 GB with the desktop. One recording, already used for tuning. Longer ones were not run with MOSS.
- Nemotron alone read a 3 h 15 recording in one go: 24 seconds, 0.95 GB.
- MOSS's run on slice E1 hit the time limit and misses the last 22 of 624 seconds, so its English rows are slightly pessimistic.
- Qwen4 was tried with one prompt and thinking off. That prompt made things worse; it does not prove Qwen4 can never help.
- Nemotron stops at 8 voices. pyannote sets the speakers, so this is not a cap, but beyond 8 the vote gets weaker. It was not tested.
- MOSS gives times per segment. Words that Whisper did not also hear get estimated times.
