#!/usr/bin/env python3
"""Transcribe a recording locally with tinyasr, Telegram's speech recogniser.

The default way to get a lecture's words. The model is 31 MB, runs on the CPU
many times faster than the lecture was spoken, uploads nothing, and has a
decoder for Egyptian Arabic. Like the other transcription engines it returns
what the doctor said and stops; the Agent writes the five sections from it.

tinyasr is a Rust library with a C interface and no Python package, so it is
built once from source by ``--install-tinyasr`` and loaded with ctypes. The
source is pinned to one commit and the model files to their SHA-256: the
project is young, its C interface has changed between versions, and a moving
target would change every transcript without anyone asking for it.

Its failure mode is the reason for ``clarity``. On a distant or noisy microphone
it does not leave gaps, it writes fluent sentences nobody said. So every
recording is decoded twice, carefully and quickly: where the model is sure of
what it heard both passes agree, and where it is guessing they drift apart. The
launcher hands recordings with low clarity to notebooklm-raw.
"""

from __future__ import annotations

import ctypes
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path

from .base import (
    TINYASR,
    EngineError,
    EngineUnavailable,
    RawTranscription,
    TranscriptionSegment,
)

REPOSITORY = "https://github.com/dkaraush/tinyasr.git"
COMMIT = "c2e03f26442ab2e4b9e14c3919a85eede2f86d84"
# tinyasr_version() of that commit: the C interface declared below.
API_VERSION = 10
MODEL = "ar.tzf"
VAD = "silero_vad.onnx"
MODEL_SHA256 = {
    MODEL: "5fe1ead077de58c3ad899b9ca8f25bf64797872ca8f8a380d41a8ed927e8cbb4",
    VAD: "4f4fd094f7d05a852d037c5c190c91fd2c0b87047f4f788da63ad7322e7fbc13",
}
INSTALL_DIR_VARIABLE = "UNIVERSAL_TRANSCRIBER_TINYASR_DIR"
DEFAULT_LANGUAGE = "ar-EG"
CAREFUL_BEAM = 4
QUICK_BEAM = 1
# Clarity is the share of the careful pass's word pairs that the quick pass also
# heard. Calibrated on two-minute samples of 24 real lectures (December 2026):
# it tracked agreement with NotebookLM's transcript of the same audio with a
# rank correlation of 0.93, against 0.75 for words per minute. Below 0.65
# NotebookLM's text was generally the better one to read; above it, this one.
MINIMUM_CLARITY = 0.65
# A single stretch is only marked when it is as bad as the samples that read as
# invented text. At 0.65 a third of a usable lecture was marked, which teaches
# the reader to ignore the mark.
UNCLEAR_STRETCH_CLARITY = 0.5
CLARITY_WINDOW_SECONDS = 120
# A window of near-silence says nothing about how well the speech was heard.
MINIMUM_WINDOW_WORDS = 20
SAMPLE_RATE = 16_000
CHUNK_SECONDS = 60
MAX_THREADS = 4
INSTALL_HINT = (
    "The tinyasr engine is not installed. Run run_transcription.py "
    "--install-tinyasr once (downloads about 35 MB; needs git, a Rust "
    "toolchain from https://rustup.rs, and ffmpeg)."
)


def install_dir() -> Path:
    """Where this pinned version lives, outside the repo and every module."""
    override = os.environ.get(INSTALL_DIR_VARIABLE)
    if override:
        return Path(override).expanduser()
    return Path.home() / ".cache" / "universal-transcriber" / "tinyasr" / COMMIT[:12]


def library_name() -> str:
    if sys.platform == "win32":
        return "tinyasr.dll"
    return "libtinyasr.dylib" if sys.platform == "darwin" else "libtinyasr.so"


def is_installed(directory: Path | None = None) -> bool:
    directory = directory or install_dir()
    return all((directory / name).is_file() for name in (library_name(), MODEL, VAD))


def _run(command: list[str], cwd: Path) -> None:
    try:
        subprocess.run(
            command,
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or error.stdout or "").strip()[-800:]
        raise EngineError(f"`{' '.join(command[:3])}` failed: {detail}") from error


def _unpack_model(archive: Path, target: Path, expected_sha256: str) -> None:
    packed = archive.read_bytes()
    actual = hashlib.sha256(packed).hexdigest()
    if actual != expected_sha256:
        raise EngineError(
            f"{archive.name} does not match its pinned checksum (got {actual}). "
            "Nothing was installed."
        )
    target.write_bytes(gzip.decompress(packed))


def install(directory: Path | None = None) -> Path:
    """Fetch the pinned source, build the library, and unpack the Arabic model.

    Everything happens in a temporary directory that is moved into place last,
    so an interrupted install never leaves something that looks installed.
    """
    directory = directory or install_dir()
    if is_installed(directory):
        return directory
    missing = [tool for tool in ("git", "cargo", "ffmpeg") if not shutil.which(tool)]
    if missing:
        raise EngineUnavailable(f"Missing: {', '.join(missing)}. {INSTALL_HINT}")
    if directory.exists() and any(directory.iterdir()):
        raise EngineError(
            f"{directory} exists but is not a complete tinyasr install. "
            "Move it away and run --install-tinyasr again."
        )

    directory.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory.parent) as temporary:
        source = Path(temporary) / "source"
        built = Path(temporary) / "built"
        source.mkdir()
        built.mkdir()
        print(f"[{TINYASR}] Downloading the source and the Arabic model...")
        _run(["git", "init", "--quiet"], source)
        _run(["git", "remote", "add", "origin", REPOSITORY], source)
        # The repository carries 40 language models (2 GB). Only the blobs
        # named here are ever fetched.
        _run(
            ["git", "sparse-checkout", "set", "--no-cone", "/Cargo.toml", "/LICENSE"]
            + ["/README.md", "/src/"]
            + [f"/models/{name}.gz" for name in MODEL_SHA256],
            source,
        )
        _run(
            ["git", "fetch", "--quiet", "--depth", "1", "--filter=blob:none"]
            + ["origin", COMMIT],
            source,
        )
        _run(["git", "checkout", "--quiet", COMMIT], source)
        for name, expected in MODEL_SHA256.items():
            _unpack_model(source / "models" / f"{name}.gz", built / name, expected)
        print(f"[{TINYASR}] Building the library (about a minute)...")
        _run(
            ["cargo", "rustc", "--release", "--features", "c-api"]
            + ["--crate-type", "cdylib", "--target-dir", "target"],
            source,
        )
        shutil.copy2(source / "target" / "release" / library_name(), built)
        shutil.copy2(source / "LICENSE", built)
        if directory.exists():
            directory.rmdir()
        built.rename(directory)
    return directory


def _load_library(directory: Path) -> ctypes.CDLL:
    library = ctypes.CDLL(str(directory / library_name()))
    pointer, text, size = ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t
    signatures = {
        "tinyasr_version": (ctypes.c_uint32, []),
        "tinyasr_load_file": (pointer, [text, text, text, size]),
        "tinyasr_free": (None, [pointer]),
        "tinyasr_set_threads": (None, [pointer, ctypes.c_uint32]),
        "tinyasr_file_new": (pointer, [pointer, text, ctypes.c_uint32, text, size]),
        "tinyasr_file_push": (None, [pointer, pointer, size]),
        "tinyasr_file_finish": (None, [pointer]),
        "tinyasr_file_next": (text, [pointer]),
        "tinyasr_file_free": (None, [pointer]),
    }
    for name, (result, arguments) in signatures.items():
        function = getattr(library, name)
        function.restype = result
        function.argtypes = arguments
    version = library.tinyasr_version()
    if version != API_VERSION:
        raise EngineError(
            f"The tinyasr library in {directory} speaks interface {version}, "
            f"not {API_VERSION}. Move it away and run --install-tinyasr again."
        )
    return library


def _audio_chunks(recording: Path) -> Iterator[bytes]:
    """The recording as 16 kHz mono float32, a minute at a time."""
    command = ["ffmpeg", "-nostdin", "-v", "error", "-i", str(recording)]
    command += ["-vn", "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "f32le", "-"]
    # stderr goes to a file: a pipe nobody drains would block ffmpeg.
    with tempfile.TemporaryFile() as errors:
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors) as process:
            assert process.stdout is not None
            while chunk := process.stdout.read(CHUNK_SECONDS * SAMPLE_RATE * 4):
                yield chunk
        if process.returncode != 0:
            errors.seek(0)
            detail = errors.read().decode("utf-8", "replace").strip()[-400:]
            raise EngineError(f"ffmpeg could not read {recording.name}: {detail}")


@dataclass(frozen=True)
class _Word:
    start: float
    end: float
    text: str
    joined: bool


def _segment(words: list[_Word]) -> TranscriptionSegment | None:
    """One decoded piece, joined back into running text."""
    text = ""
    for word in words:
        text += word.text if word.joined or not text else f" {word.text}"
    if not text.strip():
        return None
    return TranscriptionSegment(start=words[0].start, end=words[-1].end, text=text)


def _comparable(words: list[_Word]) -> list[tuple[float, str]]:
    """Words with punctuation dropped: the passes may punctuate differently."""
    stripped = ((word.start, re.sub(r"\W", "", word.text)) for word in words)
    return [(start, text) for start, text in stripped if text]


def measure_clarity(
    careful: list[_Word], quick: list[_Word]
) -> tuple[float | None, tuple[tuple[float, float], ...]]:
    """How far the two passes agree, overall and which stretches fall short.

    None when there is too little speech to judge.
    """
    heard = _comparable(careful)
    check = _comparable(quick)
    agreed = compared = 0
    unclear: list[tuple[float, float]] = []
    last = heard[-1][0] if heard else 0.0
    for index in range(int(last // CLARITY_WINDOW_SECONDS) + 1):
        start = float(index * CLARITY_WINDOW_SECONDS)
        end = start + CLARITY_WINDOW_SECONDS
        window = [text for at, text in heard if start <= at < end]
        if len(window) < MINIMUM_WINDOW_WORDS:
            continue
        # The passes time a word slightly differently, so look a little wider.
        around = [text for at, text in check if start - 5 <= at < end + 5]
        pairs = set(pairwise(around))
        matches = sum(pair in pairs for pair in pairwise(window))
        agreed += matches
        compared += len(window) - 1
        if matches / (len(window) - 1) < UNCLEAR_STRETCH_CLARITY:
            if unclear and unclear[-1][1] == start:
                unclear[-1] = (unclear[-1][0], end)
            else:
                unclear.append((start, end))
    return (agreed / compared if compared else None), tuple(unclear)


class _Pass:
    """One decoding of the recording, fed a chunk at a time."""

    def __init__(self, library, models, language: str, beam: int) -> None:
        self._library = library
        error = ctypes.create_string_buffer(512)
        self._file = library.tinyasr_file_new(
            models, language.encode(), beam, error, len(error)
        )
        if not self._file:
            raise EngineError(f"tinyasr: {error.value.decode('utf-8', 'replace')}")
        self.words: list[_Word] = []
        self.segments: list[TranscriptionSegment] = []

    def push(self, chunk: bytes) -> None:
        self._library.tinyasr_file_push(self._file, chunk, len(chunk) // 4)
        self._drain()

    def finish(self) -> None:
        self._library.tinyasr_file_finish(self._file)
        self._drain()

    def _drain(self) -> None:
        while (payload := self._library.tinyasr_file_next(self._file)) is not None:
            words = [
                _Word(
                    float(word["start"]),
                    float(word["end"]),
                    str(word["text"]),
                    bool(word.get("join")),
                )
                for word in json.loads(payload)
            ]
            self.words += words
            segment = _segment(words) if words else None
            if segment:
                self.segments.append(segment)

    def close(self) -> None:
        self._library.tinyasr_file_free(self._file)


class TinyAsrEngine:
    """Verbatim local transcription. No restructuring, no summarising."""

    name = TINYASR

    def __init__(
        self, *, directory: Path | None = None, library=None, audio_reader=None
    ) -> None:
        self.directory = directory or install_dir()
        # Injected in tests, so the contract can be checked without a Rust
        # toolchain or a model.
        self._library = library
        self._audio_reader = audio_reader or _audio_chunks

    def is_available(self) -> bool:
        if self._library is not None:
            return True
        return is_installed(self.directory) and shutil.which("ffmpeg") is not None

    def transcribe(
        self, recording: Path | str, *, language: str = ""
    ) -> RawTranscription:
        path = Path(recording).expanduser()
        if not path.is_file():
            raise EngineError(f"Recording not found: {path}")
        if not self.is_available():
            raise EngineUnavailable(INSTALL_HINT)
        library = self._library or _load_library(self.directory)
        language = language or DEFAULT_LANGUAGE

        error = ctypes.create_string_buffer(512)
        models = library.tinyasr_load_file(
            os.fsencode(self.directory / MODEL),
            os.fsencode(self.directory / VAD),
            error,
            len(error),
        )
        if not models:
            raise EngineError(
                f"tinyasr could not load its model: {error.value.decode('utf-8', 'replace')}"
            )
        passes: list[_Pass] = []
        samples = 0
        try:
            # Half the logical cores: hyperthreads do not help, and the student
            # is using this computer.
            threads = max(1, min(MAX_THREADS, (os.cpu_count() or 2) // 2))
            library.tinyasr_set_threads(models, threads)
            for beam in (CAREFUL_BEAM, QUICK_BEAM):
                passes.append(_Pass(library, models, language, beam))
            for chunk in self._audio_reader(path):
                samples += len(chunk) // 4
                for decoding in passes:
                    decoding.push(chunk)
            for decoding in passes:
                decoding.finish()
        finally:
            for decoding in passes:
                decoding.close()
            library.tinyasr_free(models)

        careful, quick = passes
        if not careful.segments:
            raise EngineError(f"tinyasr heard no speech in {path.name}")
        clarity, unclear = measure_clarity(careful.words, quick.words)
        return RawTranscription(
            recording=path,
            text="\n".join(segment.text.strip() for segment in careful.segments),
            language=language,
            duration=samples / SAMPLE_RATE,
            model=f"{TINYASR}@{COMMIT[:12]}",
            segments=tuple(careful.segments),
            clarity=clarity,
            unclear=unclear,
        )


__all__ = [
    "COMMIT",
    "INSTALL_HINT",
    "MINIMUM_CLARITY",
    "TinyAsrEngine",
    "install",
    "install_dir",
    "is_installed",
    "measure_clarity",
]
