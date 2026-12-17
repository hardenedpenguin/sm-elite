"""Announcements: speak typed text with asl3-tts or piper, play saved sound files.

Speech is rendered as the service user into a temp folder Asterisk can read,
then played with ``rpt localplay`` (this node only) or ``rpt playback``
(this node and every connected link). Saving an announcement goes through the
root helper because the sounds folder belongs to root and asterisk.

asl3-tts 3.x has no ``piper`` binary; its Python ``asl-tts`` renders mu-law
itself with ``-f``. asl3-tts 1.x and 2.x ship ``/usr/bin/piper`` and a bash
``asl-tts`` that only runs as root or asterisk, so those keep the piper path.

Uploaded MP3 and WAV files are converted to 8 kHz mu-law by sox, still as the
service user and under resource limits, so the root helper only ever receives
raw mu-law audio.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import shutil
import stat
import tempfile
import unicodedata
from pathlib import Path
from typing import Awaitable, Callable

SOUND_EXTS = {".ulaw": 8000, ".ul": 8000, ".alaw": 8000, ".gsm": 1650, ".sln": 16000, ".wav": None, ".g722": 8000}
SAFE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,120}")
ANNOUNCE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
ANNOUNCE_DIR = "announcements"
SCOPES = {"local": "localplay", "links": "playback"}
# Prefer systemd RuntimeDirectory (/run/smelite/tts); /tmp only when not under systemd.
TEMP_DIR = Path(tempfile.gettempdir()) / "smelite-tts"
UPLOAD_TYPES = {".mp3": "mp3", ".wav": "wav"}
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_SECONDS = 600
POLITE_WAIT = 300
# Piper length scale: below 1.0 speaks faster, above 1.0 slower.
MIN_LENGTH_SCALE = 0.5
MAX_LENGTH_SCALE = 2.0
MAX_SPEAKERS = 1000
# sox decodes files from the browser, so it gets a CPU, memory, and output cap.
SOX_LIMITS = ("--cpu=60", f"--as={512 * 1024 * 1024}", f"--fsize={8000 * (MAX_SECONDS + 2)}")

log = logging.getLogger("smelite")


class SoundError(ValueError):
    """A sound request was refused."""


def clean_text(text: str, limit: int) -> str:
    text = "".join(ch if unicodedata.category(ch)[0] != "C" else " " for ch in text)
    text = " ".join(text.split())
    if not text:
        raise SoundError("type something to say")
    if len(text) > limit:
        raise SoundError(f"keep it under {limit} characters")
    return text


def tts_dir() -> Path:
    """Folder Asterisk can read for rendered speech.

    Under the packaged unit, systemd sets RUNTIME_DIRECTORY (mode 0755) to a
    service-owned path outside world-writable /tmp. Use that directory itself so
    UMask=0077 never leaves a 0700 child Asterisk cannot traverse. Fall back to
    TEMP_DIR for demo and tests (ensure_tts_dir still chmod's it to 0755).

    Systemd may put several colon-separated paths in RUNTIME_DIRECTORY when the
    unit lists multiple RuntimeDirectory= entries; use the first real path.
    """
    runtime = os.environ.get("RUNTIME_DIRECTORY", "").strip()
    if runtime:
        first = next((part for part in runtime.split(":") if part), "")
        if first:
            return Path(first)
    return TEMP_DIR


def _reject_symlink_components(path: Path) -> None:
    """Refuse any symlink in the path so chmod cannot follow a planted redirect."""
    parts = path.parts
    if not parts:
        raise SoundError(f"TTS folder {path} is not a usable directory")
    current = Path(parts[0])
    if current.is_symlink():
        raise SoundError(f"TTS folder {path} is a symlink; remove it and try again")
    for part in parts[1:]:
        current = current / part
        if current.is_symlink():
            raise SoundError(f"TTS folder {path} is a symlink; remove it and try again")


def ensure_tts_dir(path: Path) -> Path:
    """Create or reuse a real directory we own; never chmod through a symlink.

    A planted symlink at a predictable /tmp name used to make ``os.chmod``
    widen ``/var/lib/sm-elite`` to 0755. Refuse links and foreign owners.
    Open with ``O_NOFOLLOW`` and ``fchmod`` so a replace between check and chmod
    cannot retarget the mode change (relevant for the non-systemd /tmp fallback).
    """
    path = Path(path)
    if not path.exists():
        parent = path.parent
        _reject_symlink_components(parent)
        try:
            os.mkdir(path, 0o755)
        except FileExistsError:
            pass
        except OSError as exc:
            raise SoundError(f"TTS folder {path} could not be created: {exc.strerror}") from exc
    _reject_symlink_components(path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise SoundError(f"TTS folder {path} is not a usable directory") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise SoundError(f"TTS folder {path} is not a usable directory")
        if info.st_uid != os.geteuid():
            raise SoundError(f"TTS folder {path} is not owned by SM-Elite")
        # Always chmod: with UMask=0077 a fresh mkdir(0o755) is actually 0700.
        # Asterisk plays extensionless paths under this 0755 directory (0644 audio).
        os.fchmod(fd, 0o755)
    finally:
        os.close(fd)
    return path


class Sounds:
    def __init__(
        self,
        settings,
        helper: Callable[[list[str], bytes | None], Awaitable[str]],
        demo: bool = False,
        check_folder: Callable[[], Awaitable[None]] | None = None,
    ):
        self.dir = settings.sounds_dir
        self.check_folder = check_folder
        self.voices_dir = settings.voices_dir
        self.piper = settings.piper
        self.asl_tts = getattr(settings, "asl_tts", "/usr/bin/asl-tts")
        self.engine_choice = getattr(settings, "tts_engine", "auto")
        self.default_voice = getattr(settings, "tts_default_voice", "")
        self.presets = dict(getattr(settings, "tts_presets", {}) or {})
        self.sox = settings.sox
        self.max_chars = settings.tts_max_chars
        self.helper = helper
        self.demo = demo
        self._lock = asyncio.Lock()
        self._demo_saved: dict[str, float] = {"announcements/net-tonight": 6.2}

    def engine(self) -> str | None:
        """``asl-tts`` (asl3-tts 3.x), ``piper``, or None when neither can render."""
        asl_tts = os.access(self.asl_tts, os.X_OK) and _is_python(self.asl_tts)
        piper = os.access(self.piper, os.X_OK)
        if self.engine_choice == "asl-tts":
            return "asl-tts" if asl_tts else None
        if self.engine_choice == "piper":
            return "piper" if piper else None
        return "asl-tts" if asl_tts else "piper" if piper else None

    def tts_ready(self) -> bool:
        if self.demo:
            return True
        return self.engine() is not None and os.access(self.sox, os.X_OK) and bool(self.voices())

    def _installed(self) -> list[str]:
        if self.demo:
            return ["en_US-amy-low", "en_US-ryan-low"]
        try:
            models = sorted(self.voices_dir.glob("*.onnx"))
        except OSError:
            return []
        return [model.stem for model in models if model.with_name(model.name + ".json").exists()]

    def _presets(self, installed: list[str]) -> dict[str, str]:
        """asl3-tts presets (male, female, custom) whose voice is installed."""
        if self.demo or self.engine() != "asl-tts":
            return {}
        return {name: voice for name, voice in self.presets.items() if voice in installed}

    def speakers(self, voice: str) -> list[dict]:
        """Speakers of a multi-speaker voice as ``{"id", "label"}``; [] for one speaker."""
        if self.demo:
            return [{"id": "0", "label": "p225"}, {"id": "1", "label": "p226"}] if voice == "en_US-ryan-low" else []
        try:
            info = json.loads((self.voices_dir / f"{voice}.onnx.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(info, dict):
            return []
        id_map = info.get("speaker_id_map") or {}
        count = info.get("num_speakers") or len(id_map) or 1
        if not isinstance(count, int) or count < 2:
            return []
        if isinstance(id_map, dict) and id_map:
            pairs = sorted((sid, str(name)) for name, sid in id_map.items() if isinstance(sid, int))
            return [{"id": str(sid), "label": name} for sid, name in pairs]
        return [{"id": str(sid), "label": f"Speaker {sid}"} for sid in range(min(count, MAX_SPEAKERS))]

    def voice_options(self) -> list[dict]:
        """Voices for the Announce menu, the default first: ``{"id", "label", "speakers"}``."""
        installed = self._installed()
        presets = self._presets(installed)
        options = [
            {"id": name, "label": f"{name.title()} ({_voice_label(voice)})", "speakers": self.speakers(voice)}
            for name, voice in presets.items()
        ] + [{"id": voice, "label": _voice_label(voice), "speakers": self.speakers(voice)} for voice in installed]
        default = self.default_voice
        if default not in presets:
            default = self.presets.get(default, default)
        for index, option in enumerate(options):
            if option["id"] == default:
                options.insert(0, options.pop(index))
                break
        return options

    def voices(self) -> list[str]:
        return [option["id"] for option in self.voice_options()]

    def _voice_settings(self, voice: str, speaker: str | None, speed) -> tuple[str, str, str]:
        """Check a request's voice, speaker and speed; return (model voice, speaker id, length scale)."""
        installed = self._installed()
        presets = self._presets(installed)
        model_voice = presets.get(voice, voice)
        if voice not in presets and voice not in installed:
            raise SoundError("pick one of the installed voices")
        speaker = str(speaker or "").strip()
        if speaker and speaker not in {item["id"] for item in self.speakers(model_voice)}:
            raise SoundError("pick one of this voice's speakers")
        return model_voice, speaker, _length_scale(speed)

    def library(self) -> list[dict]:
        if self.demo:
            found = {"reboot": 2.3, "ip-address": 2.1, **self._demo_saved}
            return [self._entry(name, seconds) for name, seconds in sorted(found.items())]
        entries: dict[str, dict] = {}
        for folder in (self.dir, self.dir / ANNOUNCE_DIR):
            try:
                files = sorted(path for path in folder.iterdir() if path.is_file())
            except OSError:
                continue
            for path in files:
                rate = SOUND_EXTS.get(path.suffix.lower(), 0)
                if rate == 0:
                    continue
                name = path.relative_to(self.dir).with_suffix("").as_posix()
                if not SAFE_NAME.fullmatch(name) or ".." in name or name in entries:
                    continue
                seconds = round(path.stat().st_size / rate, 1) if rate else None
                entries[name] = self._entry(name, seconds)
        return list(entries.values())

    @staticmethod
    def _entry(name: str, seconds: float | None) -> dict:
        return {"name": name, "seconds": seconds, "saved": name.startswith(ANNOUNCE_DIR + "/")}

    def resolve(self, name: str) -> str:
        if not any(entry["name"] == name for entry in self.library()):
            raise SoundError("that sound is not in the library")
        return str(self.dir / name)

    async def speak(self, text: str, voice: str, speaker: str | None = None, speed=None) -> tuple[str, float]:
        """Render ``text`` and return (path without extension, seconds).

        ``speaker`` is a speaker id from ``speakers()``; ``speed`` is piper's
        length scale (below 1.0 is faster). Both default to the voice's own.
        """
        text = clean_text(text, self.max_chars)
        model_voice, speaker, length = self._voice_settings(voice, speaker, speed)
        if self.demo:
            return str(tts_dir() / "demo"), round(len(text) / 14, 1)
        engine = self.engine()
        if engine is None:
            raise SoundError("text-to-speech needs asl3-tts or piper on the node")
        if self._lock.locked():
            raise SoundError("another announcement is being prepared; try again in a moment")
        async with self._lock:
            folder = ensure_tts_dir(tts_dir())
            fd, base = tempfile.mkstemp(prefix="tts-", dir=folder)
            os.close(fd)
            os.unlink(base)
            wav, ulaw = base + ".wav", base + ".ul"
            try:
                model = self.voices_dir / f"{model_voice}.onnx"
                if engine == "asl-tts":
                    # Presets go by name so asl-tts applies their settings; other voices
                    # by path so asl-tts uses the voice listed from voices_dir.
                    argv = [self.asl_tts, "-i", "-", "-f", base, "-F", "ul",
                            "-v", voice if voice in self.presets else str(model)]
                    argv += ["-s", speaker] if speaker else []
                    argv += ["-l", length] if length else []
                    await self._run(argv, text.encode(), env={**os.environ, "PYTHONIOENCODING": "utf-8"})
                else:
                    argv = [self.piper, "--model", str(model), "--output_file", wav]
                    argv += ["--speaker", speaker] if speaker else []
                    argv += ["--length_scale", length] if length else []
                    await self._run(argv, text.encode())
                    await self._run([self.sox, wav, "-r", "8000", "-c", "1", "-t", "ul", ulaw])
                # Asterisk must read this; fchmod the real file (UMask would leave 0600).
                try:
                    ul_fd = os.open(ulaw, os.O_RDONLY | os.O_NOFOLLOW)
                except OSError as exc:
                    raise SoundError("TTS output is not a usable audio file") from exc
                try:
                    os.fchmod(ul_fd, 0o644)
                finally:
                    os.close(ul_fd)
            except BaseException:
                if os.path.exists(ulaw):
                    os.unlink(ulaw)
                raise
            finally:
                if os.path.exists(wav):
                    os.unlink(wav)
        seconds = round(os.path.getsize(ulaw) / 8000, 1)
        asyncio.get_running_loop().call_later(seconds + 120 + POLITE_WAIT, _remove, ulaw)
        return base, seconds

    async def save(self, name: str, text: str, voice: str, speaker: str | None = None, speed=None) -> dict:
        if not ANNOUNCE_NAME.fullmatch(name):
            raise SoundError("use lowercase letters, numbers, - and _ for the name (up to 40)")
        await self._check_folder()
        base, seconds = await self.speak(text, voice, speaker, speed)
        if self.demo:
            self._demo_saved[f"{ANNOUNCE_DIR}/{name}"] = seconds
        else:
            try:
                data = Path(base + ".ul").read_bytes()
            finally:
                _remove(base + ".ul")
            await self.helper(["sound-save", name], data)
        return self._entry(f"{ANNOUNCE_DIR}/{name}", seconds)

    def upload_ready(self) -> bool:
        return self.demo or os.access(self.sox, os.X_OK)

    async def upload(self, name: str, filename: str, data: bytes) -> dict:
        """Convert an uploaded MP3 or WAV file and save it as an announcement."""
        if not ANNOUNCE_NAME.fullmatch(name):
            raise SoundError("use lowercase letters, numbers, - and _ for the name (up to 40)")
        kind = UPLOAD_TYPES.get(Path(filename).suffix.lower())
        if kind is None:
            raise SoundError("upload an MP3 or WAV file")
        if not data:
            raise SoundError("that file is empty")
        if len(data) > MAX_UPLOAD_BYTES:
            raise SoundError(f"keep uploads under {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
        if self.demo:
            seconds = round(min(len(data) / 16000, MAX_SECONDS), 1)
            self._demo_saved[f"{ANNOUNCE_DIR}/{name}"] = seconds
            return self._entry(f"{ANNOUNCE_DIR}/{name}", seconds)
        if not self.upload_ready():
            raise SoundError("uploads need sox on the node")
        await self._check_folder()
        if self._lock.locked():
            raise SoundError("another sound is being prepared; try again in a moment")
        async with self._lock:
            with tempfile.TemporaryDirectory(prefix="smelite-upload-") as work:
                source = Path(work) / f"upload.{kind}"
                target = Path(work) / "upload.ul"
                source.write_bytes(data)
                limits = [prlimit, *SOX_LIMITS, "--"] if (prlimit := shutil.which("prlimit")) else []
                try:
                    await self._run([
                        *limits, self.sox, "-t", kind, str(source),
                        "-r", "8000", "-c", "1", "-t", "ul", str(target), "trim", "0", str(MAX_SECONDS + 1),
                    ], label="sox")
                except SoundError as exc:
                    log.warning("sound: could not convert upload %s: %s", name, exc)
                    raise SoundError(f"that file could not be read as {kind.upper()} audio") from exc
                audio = target.read_bytes() if target.exists() else b""
        if not audio:
            raise SoundError("sox could not read any audio from that file")
        if len(audio) > MAX_SECONDS * 8000:
            raise SoundError(f"keep uploads under {MAX_SECONDS // 60} minutes")
        await self.helper(["sound-save", name], audio)
        return self._entry(f"{ANNOUNCE_DIR}/{name}", round(len(audio) / 8000, 1))

    async def delete(self, name: str) -> None:
        short = name.removeprefix(ANNOUNCE_DIR + "/")
        if not ANNOUNCE_NAME.fullmatch(short):
            raise SoundError("only saved announcements can be deleted")
        if self.demo:
            self._demo_saved.pop(f"{ANNOUNCE_DIR}/{short}", None)
            return
        await self._check_folder()
        await self.helper(["sound-delete", short], None)

    async def _check_folder(self) -> None:
        if self.check_folder is not None and not self.demo:
            await self.check_folder()

    async def _run(
        self, argv: list[str], stdin: bytes | None = None, label: str = "", env: dict[str, str] | None = None,
    ) -> None:
        label = label or Path(argv[0]).name
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
        except OSError as exc:
            raise SoundError(f"{label} could not start: {exc.strerror}") from exc
        try:
            _, err = await asyncio.wait_for(proc.communicate(stdin or b""), timeout=90)
        except asyncio.TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise SoundError(f"{label} took too long") from exc
        if proc.returncode != 0:
            tail = err.decode(errors="replace").strip().splitlines()[-1:] or ["failed"]
            raise SoundError(f"{label}: {tail[0].removeprefix(label + ': ')[:200]}")


def _voice_label(voice: str) -> str:
    return re.sub(r"^[a-z]{2}_[A-Z]{2}-", "", voice).replace("-", " ")


def _length_scale(speed) -> str:
    """A length scale argument for piper or asl-tts, or "" for the voice's own."""
    if speed is None or str(speed).strip() == "":
        return ""
    try:
        value = float(speed)
    except (TypeError, ValueError):
        raise SoundError("pick a speed from the list") from None
    if not math.isfinite(value) or not MIN_LENGTH_SCALE <= value <= MAX_LENGTH_SCALE:
        raise SoundError(f"speed must be between {MIN_LENGTH_SCALE} and {MAX_LENGTH_SCALE}")
    return f"{value:g}"


def _is_python(path: str) -> bool:
    try:
        with open(path, "rb") as script:
            first = script.readline(128)
    except OSError:
        return False
    return first.startswith(b"#!") and b"python" in first


def _remove(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass
