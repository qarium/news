# News

A multi-agent editorial pipeline that turns the daily news flow of a niche topic into
publication-ready materials: a short Telegram-style digest, a deep analytical longread and
the narrated audio version of the longread.

The pipeline is defined with [goga](https://github.com/qarium) and parameterized by topic
profiles — the same machinery serves IT (combined), AI, dev, DevOps, QA, design and
product topics.

## Quick start

```bash
pipx install goga

# build the pipeline image once: the goga runner plus ffmpeg for the audio stage
docker build -f .goga/Dockerfile -t news-goga:2.1 .

# run with a specific profile (default: ai)
goga pipeline generate -p <topic-name>

# examples
goga pipeline generate -p ai
goga pipeline generate -p qa

# the audio stage needs a Speechify key; pass it from your environment, never store it
# in the repository
goga pipeline generate -p ai -e SPEECHIFY_API_KEY="$SPEECHIFY_API_KEY"
```

Note: stages cannot be skipped with `-s` yet — a skipped stage leaves its workflow
assistants without a prompt and goga (2.1.4.dev3) refuses to compile; the pipeline runs whole.

Note: a full run (digest + article) involves many LLM calls, including web-search
assistants — it consumes a noticeable amount of tokens.

## How it works

The `generate` pipeline (`NewsGenerator`) runs a sequence of stages:

```
search ──► merge ──► draft ──► digest   (short post, ~1300–2300 chars)
                          └─► article   (longread, ~7000–11000 chars)
                                        └─► audio (narration script + MP3)
```

| Stage | What happens |
|-------|--------------|
| `search` | An analyst scans the news flow, deduplicates stories, drops the ones already covered by the previous issue (kept as marked updates only when materially new facts arrived), scores the rest (impact / practical value / industry resonance, with a penalty for advertorials) and picks the TOP-10. |
| `merge` | Stories are clustered by technological and market trends (not by company) into a coherent analytical reference. |
| `draft` | A ready-to-publish draft written for the topic's target audience. |
| `digest` | Interactive stage: pick a delivery style (strict or humorous style assistant), then an executive-editor gate runs an anti-slop audit. |
| `article` | Interactive stage: the longread team designs the architecture, researches the second layer of facts, grounds it in practice, adds tables/diagrams where the dossier earns them and assembles the final text. |
| `audio` | Interactive stage: the narration editor splits the approved article into per-section plain-text files (no TL;DR, intro phrase, numbers and abbreviations spelled out, stress marks), they are shown for approval, then synthesized with Speechify and stitched with the configured jingle into one MP3. |

Each stage is backed by a cast of assistants (fact-checker, hype-filter, narrative-designer,
angle-generator, quality-gatekeeper, style writers, managing editors and others). Assistants
are declared right in the pipeline stages (prompts, engagement timing, gates) — see
`.goga/pipelines/generate.yml`; the workflow (`.goga/workflows/generate.yml`) only wires their
delivery (codex models via env) and appends profile-driven focus (e.g. the topic's metrics
hint).

Every writer — the `draft`/`digest`/`article` stage agents, the style writers, the long-form
writer and the narration editor (on its transitions and reworded sentences) — first produces
the text and only then runs the [humanizer](.goga/skills/humanizer/SKILL.md) skill —
invoked by name (the Skill tool or `/humanizer`), not read from a file — as an editorial
pass on the finished draft, content patterns only (the project copy of the skill has its
formatting rules removed; formatting stays with the stage prompts). The pipeline image
registers `.goga/skills` with the agents via `goga connect --skills` (see the Dockerfile).

## Topic profiles

Profiles live in `.goga/profiles/`:

| Profile | Topic |
|---------|-------|
| `it` | combined IT news: development, testing, operations and AI — one issue for practitioners of every role |
| `ai` *(default)* | artificial intelligence |
| `dev` | programming languages and developer tools — for the working developer |
| `devops` | DevOps, administration and infrastructure operations |
| `qa` | QA testing and software quality assurance |
| `design` | digital product design (UI/UX) |
| `product` | product development and product management |

A profile sets the content/communication languages, the topic name, scoring hints
(key players, landmark events, metrics), an optional editorial charter
(`topic.editorial_focus`, injected into the search and merge prompts — `dev` and `it` use
it to keep finance and corporate news out of the practitioner issues), the target audience, the `audio`
block (intro and outro phrases, voice, speaking rate, music bed and output format) and the
agent groups
(`lead` / `analyst` / `writer` / `editor`) — each group carries its agent name and
launch env, so a topic can swap any agent and its context without touching the
workflow.

### Adding a new topic

1. Copy `.goga/profiles/_template.yml` to `.goga/profiles/<topic-name>.yml`
   (ASCII letters, digits, dots, hyphens).
2. Fill in at least `topic.name` and keep the `agents` block (the workflow
   renders every agent group from it); everything else falls back to neutral defaults.
3. Run the pipeline with the new profile (see below).

## Audio version

The `audio` stage turns the approved article into an MP3 next to it. The `narration-editor`
assistant writes the narration as plain-text files, one per section, into `article-audio/`
(`01-intro.txt`, `02-title.txt`, `03-<chapter>.txt`…): the TL;DR block is dropped, the
profile's `audio.intro` phrase opens the issue and `audio.outro` closes it, every number and
abbreviation is spelled out the way a narrator reads it, ambiguous words carry a stress mark
(combining acute, U+0301) and tables, lists and arrow chains become prose; a table or diagram
is never read out — it is dropped or compressed into a sentence or two that carry only its
conclusion. Headings are not read out either: after every sound sample the narrator opens the
block with a transition that carries the heading's point. The files are
shown for approval before anything is synthesized. Then `scripts/speechify.py` (standard
library only) synthesizes them chunk by chunk through
`POST https://api.speechify.ai/v1/audio/speech`, inserts the jingle between
the files and stitches the MPEG frames into `news.mp3`. The script never rewrites
the text: a file that still contains markdown is refused with its location, not repaired.
When a music bed is configured, ffmpeg then lays it under the whole issue: looped to the
duration, loudness-aligned to a constant level under the voice, faded in at the start; after
the last word it plays alone for three seconds and fades to silence.

The layout is `intro → jingle → the issue opening with the lede → jingle → chapter → … →
last chapter → jingle → outro`; `--dry-run` prints the exact sequence before anything is
synthesized. Synthesized chunks are cached in `article-audio/.cache/` by their text and voice
settings, so a re-run after an edit pays only for the chunks that changed.

Requirements:

- `SPEECHIFY_API_KEY` passed at launch (`-e`) from your environment or a secret store;
  it is never stored in the repository.
- `audio.voice_id` in the profile. The profiles use `tikhon`, shown as "Vladimir" in the
  catalog (ru-RU, male) — the id differs from the display name. To pick another voice, list
  the ids, names and previews of the content language:
  `curl -s "https://api.speechify.ai/v1/voices?type=shared&locale=ru&model=simba-3.5&limit=200" -H "Authorization: Bearer $SPEECHIFY_API_KEY" | jq -r '.voices[] | [.id, .display_name, .locale, .gender, .preview_audio] | @tsv'`.
- `audio.rate` in the profile sets the speaking rate the way the Speechify UI does: `1.0x`
  is the voice's own pace, `1.2x` is +20%, anywhere from `0.5x` to `100x`. Keywords
  (`x-slow`, `slow`, `medium`, `fast`, `x-fast`) and percentages (`+15%`) work too.
- `audio.jingle` in the profile is the sound between two sections (a project-relative
  MP3 path; the profiles use `fireball.mp3`); empty means the sections follow each other
  without a sound between them. It needs no preparation: with ffmpeg (the pipeline image) the
  script resamples it to the speech rate and levels it to the voice's loudness at run time,
  whatever its original level. Without ffmpeg it must already share the speech rate.
- The music bed — `audio.music` (a project-relative track path) and `audio.music_volume`
  (the bed's level under the voice, in dB; `-12dB`) — is mixed by ffmpeg at a constant,
  loudness-aligned level, which is why the pipeline image is built from `.goga/Dockerfile`
  instead of the plain goga image. Clear `audio.music` to drop the music.

## Output artifacts

Results are written to (git-ignored):

```
.artifacts/<slug>/<issue date YYYY-MM-DD>/digest.md
.artifacts/<slug>/<issue date YYYY-MM-DD>/article.md
.artifacts/<slug>/<issue date YYYY-MM-DD>/article-audio/          # narration: one plain-text file per section
.artifacts/<slug>/<issue date YYYY-MM-DD>/news.mp3               # audio version
```

## Repository layout

```
.
├── ruff.toml               # lint and format settings for scripts/ (96 columns, Python 3.12)
├── .goga/
│   ├── Dockerfile          # pipeline image: the goga runner plus ffmpeg (music bed)
│   ├── config.yml          # language, image and topic settings
│   ├── pipelines/          # pipeline stages: prompts and stage assistants (inline declarations)
│   ├── workflows/          # run agent + env, assistant delivery groups (from the profile's
│   │                       # agents block), master prompt, topic context, artifact paths
│   ├── profiles/           # topic profiles (it, ai, dev, devops, qa, design, product)
│   └── skills/             # agent skills — the Dockerfile connects them to the agents
│       └── humanizer/SKILL.md  # the writers' editorial pass, invoked by name (content only)
├── samples/                # the jingle and the music bed (MP3)
└── scripts/
    ├── check_telegram_markup.py  # bold spans the Telegram app would render raw
    └── speechify.py          # Speechify synthesis: chunks the narration, stitches, mixes the bed
```
