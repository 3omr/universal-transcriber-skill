import argparse
import contextlib
import gzip
import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).parents[1] / "skills" / "universal-transcriber" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import run_transcription
from engines import (
    NOTEBOOKLM_RAW,
    TINYASR,
    TRANSCRIPTION_ENGINES,
    EngineError,
    EngineUnavailable,
    RawTranscription,
    TranscriptionEngine,
    get_transcription_engine,
    tinyasr,
)
from engines.tinyasr import TinyAsrEngine, _Word, measure_clarity


def _words(texts, start=0.0, step=1.0):
    return [_Word(start + i * step, start + i * step + 0.5, t, False) for i, t in enumerate(texts)]


class FakeLibrary:
    """The C interface, answering each pass with the words prepared for its beam."""

    def __init__(self, careful, quick=None, load_error=b"", language_error=b""):
        self.pieces = {
            tinyasr.CAREFUL_BEAM: list(careful),
            tinyasr.QUICK_BEAM: list(careful if quick is None else quick),
        }
        self.load_error, self.language_error = load_error, language_error
        self.languages, self.freed, self.pushed = [], [], 0

    def tinyasr_load_file(self, _asr, _vad, error, _size):
        error.value = self.load_error
        return None if self.load_error else 1

    def tinyasr_set_threads(self, _models, threads):
        self.threads = threads

    def tinyasr_file_new(self, _models, language, beam, error, _size):
        self.languages.append(language)
        error.value = self.language_error
        return None if self.language_error else beam

    def tinyasr_file_push(self, _file, _chunk, samples):
        self.pushed += samples

    def tinyasr_file_finish(self, _file):
        pass

    def tinyasr_file_next(self, file):
        return json.dumps(self.pieces[file].pop(0)).encode() if self.pieces[file] else None

    def tinyasr_file_free(self, file):
        self.freed.append(file)

    def tinyasr_free(self, _models):
        self.freed.append("models")


PIECES = [
    [
        {"text": "الديفينيشن", "start": 0.0, "end": 1.0},
        {"text": "بتاعه،", "start": 1.0, "end": 2.0},
    ],
    [
        {"text": "تمام", "start": 65.0, "end": 66.0},
        {"text": "؟", "start": 66.0, "end": 66.1, "join": True},
    ],
]


class EngineTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.recording = self.root / "lecture.m4a"
        self.recording.write_bytes(b"audio")

    def _engine(self, library):
        return TinyAsrEngine(
            directory=self.root,
            library=library,
            audio_reader=lambda _path: iter([b"\0" * 64_000, b"\0" * 64_000]),
        )

    def test_it_is_the_default_transcription_engine(self) -> None:
        self.assertEqual(TRANSCRIPTION_ENGINES[0], TINYASR)
        self.assertEqual(get_transcription_engine().name, TINYASR)
        self.assertIsInstance(get_transcription_engine(), TranscriptionEngine)

    def test_the_transcript_is_verbatim_with_times(self) -> None:
        library = FakeLibrary(PIECES)
        result = self._engine(library).transcribe(self.recording)

        self.assertEqual(result.text, "الديفينيشن بتاعه،\nتمام؟")
        self.assertEqual(
            result.with_timestamps(), "[00:00:00] الديفينيشن بتاعه،\n[00:01:05] تمام؟"
        )
        self.assertEqual(result.duration, 2.0)
        self.assertEqual(library.languages, [b"ar-EG", b"ar-EG"])

    def test_everything_is_released_even_when_the_audio_cannot_be_read(self) -> None:
        def broken(_path):
            raise EngineError("ffmpeg could not read it")
            yield b""

        library = FakeLibrary(PIECES)
        engine = TinyAsrEngine(directory=self.root, library=library, audio_reader=broken)
        with self.assertRaisesRegex(EngineError, "ffmpeg"):
            engine.transcribe(self.recording)
        self.assertEqual(
            library.freed, [tinyasr.CAREFUL_BEAM, tinyasr.QUICK_BEAM, "models"]
        )

    def test_a_refused_language_or_model_gives_the_library_reason(self) -> None:
        with self.assertRaisesRegex(EngineError, "does not have the language"):
            self._engine(
                FakeLibrary(PIECES, language_error=b"this model does not have the language")
            ).transcribe(self.recording, language="fr")
        with self.assertRaisesRegex(EngineError, "corrupt"):
            self._engine(FakeLibrary(PIECES, load_error=b"corrupt")).transcribe(self.recording)

    def test_silence_is_an_error_not_an_empty_transcript(self) -> None:
        with self.assertRaisesRegex(EngineError, "no speech"):
            self._engine(FakeLibrary([])).transcribe(self.recording)

    def test_a_missing_install_names_the_command_that_fixes_it(self) -> None:
        engine = TinyAsrEngine(directory=self.root / "absent")
        self.assertFalse(engine.is_available())
        with self.assertRaisesRegex(EngineUnavailable, "--install-tinyasr"):
            engine.transcribe(self.recording)

    def test_a_missing_recording_is_reported(self) -> None:
        with self.assertRaisesRegex(EngineError, "Recording not found"):
            self._engine(FakeLibrary([])).transcribe(self.root / "absent.m4a")


class ClarityTests(unittest.TestCase):
    def test_two_passes_that_agree_are_clear_whatever_their_punctuation(self) -> None:
        texts = [f"w{i}" for i in range(100)]
        clarity, unclear = measure_clarity(_words(texts), _words([f"{t}،" for t in texts]))
        self.assertEqual((clarity, unclear), (1.0, ()))

    def test_only_the_stretch_they_disagree_on_is_unclear(self) -> None:
        careful = [f"w{i}" for i in range(480)]
        quick = [t if not 120 <= i < 360 else f"x{i}" for i, t in enumerate(careful)]
        clarity, unclear = measure_clarity(_words(careful), _words(quick))
        self.assertAlmostEqual(clarity, 0.5, places=1)
        self.assertEqual(unclear, ((120.0, 360.0),))

    def test_too_little_speech_is_not_judged(self) -> None:
        self.assertEqual(measure_clarity(_words(["a", "b"]), _words(["c"])), (None, ()))
        self.assertEqual(measure_clarity([], []), (None, ()))


class InstallTests(unittest.TestCase):
    def test_a_model_that_fails_its_checksum_is_not_unpacked(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            archive, target = Path(temporary) / "m.gz", Path(temporary) / "m"
            archive.write_bytes(gzip.compress(b"model"))
            with self.assertRaisesRegex(EngineError, "checksum"):
                tinyasr._unpack_model(archive, target, "0" * 64)
            self.assertFalse(target.exists())

            good = hashlib.sha256(archive.read_bytes()).hexdigest()
            tinyasr._unpack_model(archive, target, good)
            self.assertEqual(target.read_bytes(), b"model")

    def test_missing_build_tools_are_named(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(tinyasr.shutil, "which", return_value=None):
                with self.assertRaisesRegex(EngineUnavailable, "git, cargo, ffmpeg"):
                    tinyasr.install(Path(temporary) / "new")

    def test_an_unrecognised_directory_is_never_replaced(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            keep = Path(temporary) / "mine.txt"
            keep.write_text("x")
            with patch.object(tinyasr.shutil, "which", return_value="/bin/tool"):
                with self.assertRaisesRegex(EngineError, "not a complete"):
                    tinyasr.install(Path(temporary))
            self.assertTrue(keep.exists())


class FallbackTests(unittest.TestCase):
    """What the launcher does with the default engine's answer."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.recording = self.root / "DVT girls.m4a"
        self.verbatim = self.root / "DVT girls.verbatim.md"
        self.own_text = self.root / "DVT girls.tinyasr.md"

    def _run(self, local, remote, engine=TINYASR):
        answers = {TINYASR: local, NOTEBOOKLM_RAW: remote}
        self.asked = []

        def engine_for(name, _args, _context):
            self.asked.append(name)
            answer = answers[name]

            def transcribe(_recording, language=""):
                if isinstance(answer, Exception):
                    raise answer
                return answer

            stub = SimpleNamespace(
                is_available=lambda: answer is not None, transcribe=transcribe
            )
            return stub, f"install {name}"

        args = argparse.Namespace(engine=engine, output=None, timestamps=False, language="")
        context = SimpleNamespace(
            module=SimpleNamespace(paths=SimpleNamespace(verbatim=self.root))
        )
        self.errors = io.StringIO()
        with (
            patch.object(
                run_transcription, "_transcription_recording", return_value=self.recording
            ),
            patch.object(run_transcription, "_transcription_engine_for", engine_for),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(self.errors),
        ):
            return run_transcription._run_local_transcription(args, context)

    def _heard(self, text, clarity=None, unclear=()):
        return RawTranscription(
            self.recording, text, duration=200.0, clarity=clarity, unclear=unclear
        )

    def test_a_clear_recording_never_asks_notebooklm(self) -> None:
        self.assertEqual(self._run(self._heard("local", 0.8), self._heard("remote")), 0)
        self.assertEqual(self.asked, [TINYASR])
        self.assertIn("local", self.verbatim.read_text(encoding="utf-8"))
        self.assertIn("clarity 80%", self.verbatim.read_text(encoding="utf-8"))

    def test_unclear_stretches_are_listed_and_end_with_the_recording(self) -> None:
        self._run(self._heard("local", 0.8, ((120.0, 240.0),)), None)
        self.assertIn("2:00–3:20", self.verbatim.read_text(encoding="utf-8"))

    def test_a_hard_recording_uses_notebooklm_and_keeps_both(self) -> None:
        self.assertEqual(self._run(self._heard("local", 0.4), self._heard("remote")), 0)
        self.assertIn("remote", self.verbatim.read_text(encoding="utf-8"))
        self.assertIn("local", self.own_text.read_text(encoding="utf-8"))

    def test_a_hard_recording_without_notebooklm_is_kept_with_a_warning(self) -> None:
        missing = EngineError("No audio source matches")
        self.assertEqual(self._run(self._heard("local", 0.4), missing), 0)
        text = self.verbatim.read_text(encoding="utf-8")
        self.assertIn("**Warning:** The recording is hard to hear (clarity 40%", text)
        self.assertIn("No audio source matches", self.errors.getvalue())
        self.assertFalse(self.own_text.exists())

    def test_a_missing_install_falls_back(self) -> None:
        self.assertEqual(self._run(None, self._heard("remote")), 0)
        self.assertIn("remote", self.verbatim.read_text(encoding="utf-8"))

    def test_when_neither_works_both_reasons_are_given_and_nothing_is_written(self) -> None:
        self.assertEqual(self._run(None, None), 1)
        self.assertIn(f"install {TINYASR}", self.errors.getvalue())
        self.assertIn(f"install {NOTEBOOKLM_RAW}", self.errors.getvalue())
        self.assertFalse(self.verbatim.exists())

    def test_naming_notebooklm_raw_does_not_involve_the_local_engine(self) -> None:
        self._run(self._heard("local"), self._heard("remote"), engine=NOTEBOOKLM_RAW)
        self.assertEqual(self.asked, [NOTEBOOKLM_RAW])


if __name__ == "__main__":
    unittest.main()
