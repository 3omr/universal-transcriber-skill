---
name: universal-transcriber
description: Autonomously audits a medical module's NotebookLM and local sources, then creates validated 5-section lecture transcripts with Egyptian Arabic clinical explanations, grounded past exams, and clinical cases. Supports single-lecture runs and multi-lecture native sub-agent orchestration. Use whenever the user says "اعمل تفريغ", "فرغ محاضرة", "فرغ التسجيلات", "اعمل كل التفريغات", "كل محاضرة في agent", "transcribe lecture", "audit module sources", or asks to generate study guides from audio, slides, and exam banks.
---

# Universal Medical Lecture Transcriber

Transforms medical lecture recordings, slides, question banks, and past exams into authoritative, structured 5-section study transcripts blending detailed **Egyptian Arabic explanations** with **English medical terminology**.

The Agent supervises source reconciliation, editorial review, and quality gates. The underlying CLI launcher deterministically executes conversions, OCR, NotebookLM queries, and validation passes.

---

## Project-Bound Execution Rules

- **Workspace authority**: Resolve the repository root with `git rev-parse --show-toplevel` and use that exact absolute path. Before running, verify `<root>/AGENTS.md`, `<root>/skills/universal-transcriber/SKILL.md`, and `<root>/modules/<module_id>/module.json`. Never use a sibling checkout, a profile copy, or a hard-coded workspace from another project.
- **Local & Remote data handling**: Inspect `Lecture/` and `Questions/`. If they contain no user data, check if the data was already uploaded to the configured NotebookLM. If present on NotebookLM, continue seamlessly in remote-only mode and do not upload placeholder files.
- **Notebook authority**: Read the selected module's `module.json` and use only its configured NotebookLM ID(s). Never fall back to another notebook because its title happens to match. If both local inputs and the configured notebook are empty, ask the user where the data is.
- **Explicit source manifests**: When the user names recordings or references, author one manifest with the exact ordered sources. A multipart lecture is one lecture unit and one run (e.g. `recording_sources: ["Part 1.mp3", "Part 2.mp3"]`). The student-facing title should not have technical chunk numbers. Preserve original filenames in the `الملفات المعتمدة` header.
- **Latency and recovery**: Run one audit and one draft. On phase validation errors, use the saved checkpoint and agent-side recovery response; do not restart the whole run or re-query completed phases. Never launch duplicate runs for the same lecture key.

---

## When to Use

- Transcribing single or multipart lecture audio recordings for a medical module.
- Running full-module batch transcriptions with native sub-agents.
- Auditing and synchronizing local slides, notes, and past exam PDFs with NotebookLM projects.
- Generating grounded exam questions (MCQs, written questions, and clinical cases) directly tied to past exam papers.

---

## The 5-Step Loop

Follow these five steps for every transcription task:

```mermaid
flowchart LR
  S1["1. Discover & Setup<br/>--list-modules / --sync-sources"] --> S2["2. Reconcile & Manifest<br/>Source classification"]
  S2 --> S3["3. Draft<br/>--draft-only pass"]
  S3 --> S4["4. Editorial Review<br/>Check OCR & Arabic tone"]
  S4 --> S5["5. Finalize & Land<br/>--finalize-draft commit"]
```

### 1. Discover & Setup

Identify the target module and verify source synchronization:

```bash
# Verify the external tooling first (nlm, poppler, ocrmypdf, libreoffice, ...)
python3 skills/universal-transcriber/scripts/run_transcription.py --doctor

# List available modules
python3 skills/universal-transcriber/scripts/run_transcription.py --workspace "$PWD" --list-modules

# Audit local and remote source synchronization (read-only)
python3 skills/universal-transcriber/scripts/run_transcription.py \
  --workspace "$PWD" --module <module_id> --sync-sources --audit-only
```

*For new module creation or initial source uploads, see [references/source-sync-and-manifest.md](references/source-sync-and-manifest.md).*

### 2. Reconcile & Manifest

You can either use the **automatic manifest generator** (`--auto-manifest "<lecture_name>"`) or author a custom manifest JSON (e.g. `/tmp/<lecture>-manifest.json`):

1. **Auto-Manifest (Recommended)**: Pass `--auto-manifest "<lecture_title>"` directly to `run_transcription.py`. The engine automatically matches slides, audio recordings, question banks, and past exams.
2. **Custom Manifest**:
   - **Audio**: Group ordered parts into a single lecture unit (e.g. `["Corrosive 1.m4a", "Corrosive 2.m4a"]`).
   - **Slides & References**: Pair corresponding slides and mark textbook references (`action: "auto"` or `"use_remote"`).
   - **Assessment Files**: Classify files under `Questions/` as `past_exam` (with verified `year`) or `question_bank`.
   - **Exam Style**: Include observed question patterns in `exam_style_profile`.

*Full manifest schema and examples: [references/source-sync-and-manifest.md](references/source-sync-and-manifest.md).*

### 2b. Build the Module's Exam Index — once, before any drafting

```bash
python3 skills/universal-transcriber/scripts/run_transcription.py \
  --workspace "$PWD" --module <module_id> --build-exam-index
```

This reads every paper in `Questions/` into `Questions/exam-index.json`: each
question with its options, its answer where the paper marks one, the file and
**section** it came from, and the year that section can honestly claim.

> [!IMPORTANT]
> **Take questions from the index, never from the raw papers.** Copy the stem,
> the options, the answer key and the years out of it; do not retype them and
> do not judge provenance by reading the `.txt`. The papers are OCR of scans —
> a question can be shredded past recognition, and two unrelated medical
> sentences share enough words to look like the same question. Every draft that
> re-decided this from raw text decided it differently.

Three rules the index encodes, and no filename can:

- **A year comes from the section, not the file.** `Radiology_Exams_2026.txt`
  holds `--- End 2022 ---` next to an unlabelled `--- Page 12 ---`. A question
  under the latter claims **no year** — it is `**[Question Bank]**`, whatever
  the file is called.
- **`--- Page 1 ---` on a single scanned paper is pagination, not provenance.**
  There the filename is the only statement of which paper it is.
- **A question asked in two years is one entry carrying both**, so a badge can
  claim both instead of under-claiming one.

Questions the scan destroyed are listed at the end of the run. **Repair them
once, in the index**, and add `"repaired_by_hand": "<what you read off the
page>"` to the entry — rebuilds carry those forward instead of discarding them.
A repair **replaces** the parsed entry and inherits every year that entry
carried, so fixing one copy of a question asked twice gives you both years.

> [!IMPORTANT]
> **Check the OCR before trusting a low question count.** If a paper indexes far
> fewer questions than it has, or the stems read as noise, the `.txt` beside it
> is bad OCR, not a bad parser. Re-run it at a resolution tesseract can read —
> `pdftoppm -r 400 -png` then `tesseract <page> - -l eng --psm 6` per page — and
> rebuild. One module's papers went from unusable to 603 indexed questions on
> this alone; `pdftotext` on a scan returns whatever layer is already embedded,
> which for a phone photo of an exam paper is often garbage.

### 3. Draft & Agent In-Flight Repair

**Default route — the verbatim transcript.** When the user says `فرغ` / `اعمل تفريغ`
without naming a backend, run `tinyasr`. It recognises the recording on this
machine in minutes, with an Egyptian Arabic decoder, and does not restructure a
word of what the doctor said. Install it once with `--install-tinyasr`.

```bash
python3 skills/universal-transcriber/scripts/run_transcription.py \
  --workspace "$PWD" --module <module_id> \
  --engine tinyasr --lecture "<lecture_name>"
```

The run writes `<lecture>.verbatim.md` and stops. Build the five sections from
that verbatim text yourself, against `references/drafting-and-editorial.md`, and
keep the `.verbatim.md` beside the finished transcript so every claim stays
checkable against a line of what was actually said — `الدكتور قال نصاً` is a
claim the finished transcript makes about its own source.

**NotebookLM is the backup, and the run switches by itself** when `tinyasr` is not
installed, the recording is only in the notebook, or it is hard to hear (clarity
under 65%). It then writes NotebookLM's text to `<lecture>.verbatim.md` and keeps
its own as `<lecture>.tinyasr.md`.

> [!IMPORTANT]
> **Read the header of every `.verbatim.md` before writing from it.**
> - `Unclear stretches`: `tinyasr` does not leave gaps where it could not hear, it
>   writes fluent sentences nobody said. Check those minutes against the slides
>   and never quote them as the doctor's words.
> - `Warning`: the recording is hard to hear and NotebookLM had no transcript of
>   it. Upload the recording, then run `--engine notebooklm-raw`.
> - Medical terms arrive in Arabic letters and often misheard. Restore them from
>   the slides.
>
> **Do not use the other backends unless the user names one** (`استخدم النوت بوك`,
> `استخدم النوت بوك بايبلاين`, `استخدم whisper`): `--engine notebooklm-raw`,
> `--engine notebooklm`, `--engine whisper`.

<details>
<summary>The five-section NotebookLM pipeline (only on explicit request)</summary>

Run the launcher in draft mode to execute preparation (conversions/OCR), upload
necessary files, query NotebookLM concurrently across all 5 sections, and produce
an evidence-rich `.draft.md`:

```bash
# Using Auto-Manifest (Fastest for single lecture):
python3 skills/universal-transcriber/scripts/run_transcription.py \
  --workspace "$PWD" --module <module_id> \
  --engine notebooklm --auto-manifest "<lecture_name>" --draft-only

# Or Transcribing ALL Pending Lectures in the Module in Batch:
python3 skills/universal-transcriber/scripts/run_transcription.py \
  --workspace "$PWD" --module <module_id> \
  --engine notebooklm --transcribe-all-pending --draft-only

# Or using Custom Manifest:
python3 skills/universal-transcriber/scripts/run_transcription.py \
  --workspace "$PWD" --module <module_id> \
  --engine notebooklm --source-manifest /tmp/<lecture>-manifest.json --draft-only
```

The engine queries all five sections **concurrently** and checkpoints each one
independently, so a phase that fails does not discard the phases that passed:
`📖 Chronological Guide`, `⭐ IMP Points`, `❓ MCQs`, `📝 Written Questions`, `🏥 Clinical Cases`.
The finished draft always assembles them in that order.

**No Wasteful LLM Retries**: If a phase query returns raw text containing minor
OCR artifacts (joined words, split letters) or duplicate questions from multiple
exam years, **do not make repeated queries to NotebookLM**. The Agent takes the
candidate response directly, repairs the OCR and merges/formats the questions
with canonical badges, and applies the repaired response immediately via
`--recovery-response` or direct draft editing.

</details>

### 3b. Figures

Slides reach NotebookLM as text, so every picture is lost by the time a
transcript is written. Render the deck's diagram pages and place them in the
Chronological Guide where the doctor showed them:

```bash
python3 skills/universal-transcriber/scripts/run_transcription.py \
  --workspace "$PWD" --module <module_id> \
  --extract-figures --lecture "<lecture_name>"
```

**Pictures are required, not optional.** If the deck has no images, there is no
deck, or its figures do not cover what the doctor described, source
openly-licensed images from the web for every visual entity (lesion, swelling,
sign, anatomy, radiological finding, operative step), save them beside the
extracted ones, and caption them as external with attribution. **Surgery is
strictest:** every swelling, lesion, ulcer, sign, or operation the doctor
describes gets its own picture, and a full surgery lecture or round never ships
with fewer than six. Check coverage before finalizing. Rules, licence limits,
and the caption format: [references/drafting-and-editorial.md](references/drafting-and-editorial.md#figures-carrying-the-pictures-into-the-transcript).

### 3c. Verify Provenance — a gate, not a courtesy

```bash
python3 skills/universal-transcriber/scripts/run_transcription.py \
  --workspace "$PWD" --module <module_id> \
  --verify-provenance "<lecture> <emoji>.md"
```

Every `**[Past Exams - YYYY]**` is held against the paper it names; the command
exits non-zero if a badge claims a year its sources do not support. **Run it
before finalizing, and fix what it reports** — drop the year, or cite the paper
that actually carries the question.

The section validators do not cover this. They check that a cited file exists
and that the year is one the evidence catalog knows, which a fabricated badge
satisfies: six clinical cases once shipped badged `**[Past Exams - 2022,
2023]**` on scenarios that were in no paper at all, and passed every phase
validator. A badge is a promise to a student revising by it.

> [!IMPORTANT]
> **Clinical cases are the usual offender.** Most papers here have no
> clinical-case section — they are MCQs and short essays. A vignette you built
> to tie the lecture together is `**[IMP]**`, sourced to the recording, and
> says so in the section. It is not a past-exam question because its *topic*
> came from one.

### 4. Editorial Review & Source Deduplication

Open and review the generated `.draft.md` before finalization:

- **Chronological Guide**: Verify complete preservation of the doctor's spoken explanations, sequence, student dialogues, corrections, and examples in natural Egyptian Arabic with direct English medical terms (never stiff MSA medical translations). Ensure unspoken book/slide clarifications are strictly isolated inside `> [!NOTE] إضافة من الكتاب/السلايد — لم يشرحها الدكتور في التسجيل` (never silently blended into the doctor's text), enumerations/numbers use scannable bullets, and `> [!IMPORTANT]` callouts reflect real doctor emphasis rather than decoration. Never summarize or compress this section.
- **IMP Points (Doctor-Only)**: Verify Section 2 contains only what the doctor actually emphasized, warned about, asked the class, and indicated for the exam across the five required `####` headings in Egyptian Arabic bullets — prune any textbook facts, slide additions, guideline updates, or summary tables not spoken by the doctor.
- **Lecture Scope & Question Relevance**: Cross-check every extracted question in MCQs, Written, and Cases against the Chronological Guide and lecture slides. Delete any out-of-scope question that belongs to another lecture/chapter and was not taught in this lecture, then re-index the remaining questions sequentially.
- **OCR Normalization, Duplicate Resolution & Dual Badges**: Restore damaged characters or split option labels (`- **a.**`). Merge identical questions across years into single blocks with ascending badges (e.g. `**[Past Exams - 2021, 2022, 2023]**`), and cross-check every Past Exams / Question Bank question against Section 2 (`IMP Points`) / the recording so any item the doctor also emphasized carries both badges side by side (e.g. `**[Past Exams - 2022, 2023]** **[IMP]**`). Do not rewrite source questions.
- **Answer Alignment**: Confirm `Correct Answer` matches the option letter and that the clinical explanation aligns.
- **Clean Single Copy**: Ensure redundant local files (e.g. unsupported `.ppsx` when `.pdf` is ready) and broken remote sources are deleted immediately so only one clean source exists both locally and on NotebookLM.

*Full editorial checklist: [references/drafting-and-editorial.md](references/drafting-and-editorial.md).*

### 5. Finalize & Land

Execute the finalization pass. The launcher validates all five sections, atomically writes the final transcript and updates `Index.md`, and removes the temporary draft:

```bash
python3 skills/universal-transcriber/scripts/run_transcription.py \
  --workspace "$PWD" --module <module_id> \
  --source-manifest /tmp/<lecture>-manifest.json --finalize-draft
```

Verify that the transcript exists under `modules/<module_id>/Transcripts/` and has a single row in `Index.md`.

---

## Multi-Lecture Delegation

When handling two or more lectures in one request:
1. Initialize the batch ledger using `scripts/batch_state.py`.
2. Spawn **one native sub-agent worker per lecture unit** (not per audio file).
3. Workers run `--engine tinyasr` and return their `.verbatim.md`, from which the sections are written (or `--draft-only` when the user has explicitly asked for the NotebookLM pipeline).
4. The primary agent performs editorial review, runs `--finalize-draft`, and commits the transcripts.

*Complete multi-agent specification: [references/multi-agent.md](references/multi-agent.md).*

---

## References

- [references/source-sync-and-manifest.md](references/source-sync-and-manifest.md) — Module sync, live inventory reconciliation, OCR/conversions, and JSON manifest schemas.
- [references/drafting-and-editorial.md](references/drafting-and-editorial.md) — 5-section transcript standard, Egyptian Arabic tone guidelines, figures (slide extraction and web sourcing), and validation gates.
- [references/exam-style.md](references/exam-style.md) — Past exam sampling, MCQ/written pattern capture, and duplicate merging rules.
- [references/multi-agent.md](references/multi-agent.md) — Sub-agent worker packet, ledger lifecycle, capacity scheduling, and fan-in acceptance.
- [references/modules.md](references/modules.md) — Directory layout, `module.json` schema, and module management CLI.
