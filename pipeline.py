import bisect
import gc
import glob
import json
import multiprocessing
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import wave
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime

import lameenc
import numpy as np
import psutil

import literal
import models
import sherpa_asr
import whisper_cpp
from config import CUDA_DIR, MAC, WIN

PACKAGES = getattr(sys, "_MEIPASS", os.path.join(sys.prefix, "Lib", "site-packages"))


def add_cuda_dirs():
    for d in glob.glob(os.path.join(PACKAGES, "nvidia", "*", "bin")) + glob.glob(os.path.join(CUDA_DIR, "nvidia", "*", "bin")):
        if d not in os.environ["PATH"]:
            os.add_dll_directory(d)
            os.environ["PATH"] = d + os.pathsep + os.environ["PATH"]


if WIN:
    add_cuda_dirs()
from recorder import PCM, read_meta, write_meta

RATE = 16000
MP3 = "sesion.mp3"
WAV = "sesion.wav"
TXT = "transcripcion.txt"
PARTIAL = ".transcripcion.jsonl"
CHUNK = 1 << 20
THREADS = max(1, min(8, (os.cpu_count() or 2) // 2))
DOUBTFUL = 0.45
MIN_SILENCE = 0.8
CHUNK_MIN = 30
CHUNK_MAX = 90
CUT_GAP = 0.5
VOICE_WIN = 1.0
VOICE_HOP = 0.25
VOICE_MIN = 0.5
VOICE_FIT = 1500
MIN_RUN = 0.4
SNAP_MAX = 0.6
VERBATIM_HINT = "Eh... mmm, pues... yo, yo quería, eh... el pe... el perro. Mmm, no, no sé. Ah, vale. Este... o sea, eh..."
MAIN_SHARE = 0.7
SLOW = 0.8
HALLUCINATIONS = ("amara.org", "subtítulos realizados", "subtítulos por la comunidad")
WORD_EDGES = re.compile(r"^(\s*)(.*?)([.,;:!?…»\"')\]]*)$", re.S)


def hms(t):
    t = int(t)
    return f"{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}"


def secs(t):
    return f"{t:.1f}".replace(".", ",") + " s"


def load_engine(name, threads=THREADS, workers=1):
    from faster_whisper import WhisperModel

    if models.is_sherpa(name):
        return sherpa_asr.Model.transducer(models.sherpa_path(name), threads), "CPU"
    if models.uses_whisper_cpp():
        return whisper_cpp.Model(models.whisper_cli(), models.ggml_path(name), THREADS), "GPU"
    path = models.whisper_path(name) or name
    if WIN and models.cuda_ready():
        add_cuda_dirs()
        try:
            model = WhisperModel(path, device="cuda", compute_type="float16", num_workers=workers)
            list(model.transcribe(np.zeros(RATE, np.float32), language="es")[0])
            return model, "GPU"
        except Exception as e:
            if workers > 1:
                raise
            print(f"GPU no disponible ({e}); usando CPU.")
    model = WhisperModel(path, device="cpu", compute_type="int8", cpu_threads=threads if workers > 1 else 0, num_workers=workers)
    return model, "CPU"


def write_wav(session_dir, rate, status, *, encode_mp3=False):
    pcm = os.path.join(session_dir, PCM)
    total = os.path.getsize(pcm) or 1
    done = 0
    with ExitStack() as files:
        src = files.enter_context(open(pcm, "rb"))
        wav = files.enter_context(wave.open(os.path.join(session_dir, WAV), "wb"))
        if encode_mp3:
            mp3 = files.enter_context(open(os.path.join(session_dir, MP3), "wb"))
            enc = mp3_encoder(rate)
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        while chunk := src.read(CHUNK):
            chunk = chunk[: len(chunk) // 2 * 2]
            wav.writeframes(chunk)
            if encode_mp3:
                mp3.write(enc.encode(chunk))
            done += len(chunk)
            status("Guardando MP3…", done / total)
        if encode_mp3:
            mp3.write(enc.flush())


def mp3_encoder(rate):
    enc = lameenc.Encoder()
    enc.set_bit_rate(64)
    enc.set_in_sample_rate(rate)
    enc.set_channels(1)
    enc.set_quality(2)
    return enc


class Whisper:
    def __init__(self, cfg, name, said=None, *, threads=THREADS, workers=1, engine=None):
        self.cfg, self.name = cfg, name
        self.model, self.device = engine or load_engine(name, threads, workers)
        self.said = said
        if said is None and models.wants_literal(cfg) and models.sherpa_path("literal"):
            self.said = sherpa_asr.Model.ctc(models.sherpa_path("literal"), threads)

    def words(self, audio, offset, status):
        main = status if self.said is None else lambda text, p: status(text, None if p is None else p * MAIN_SHARE)
        try:
            words = run_whisper(self.model, audio, self.cfg, main)
        except whisper_cpp.Unavailable as e:
            print(f"whisper.cpp no disponible ({e}); usando CPU.")
            from faster_whisper import WhisperModel

            models.ensure(self.name, status, cpp=False)
            self.model = WhisperModel(models.whisper_path(self.name), device="cpu", compute_type="int8")
            self.device = "CPU"
            words = run_whisper(self.model, audio, self.cfg, main)
        if self.said is not None:
            said = literal.heard(self.said, audio, lambda p: status("Transcribiendo…", MAIN_SHARE + (1 - MAIN_SHARE) * p))
            words = literal.annotate(words, said)
        return [[round(w[0] + offset, 3), round(w[1] + offset, 3), *w[2:]] for w in words]


def run_whisper(model, audio, cfg, status):
    duration = len(audio) / RATE or 1
    verbatim = cfg.get("verbatim", True)
    segments, _ = model.transcribe(
        audio,
        language=None if cfg["language"] == "auto" else cfg["language"],
        beam_size=5,
        vad_filter=True,
        vad_parameters=dict(threshold=0.3, min_silence_duration_ms=1000, speech_pad_ms=600) if verbatim else None,
        hotwords=VERBATIM_HINT if verbatim else None,
        word_timestamps=True,
        condition_on_previous_text=False,
    )
    words = []
    status("Transcribiendo…", 0)
    for seg in segments:
        if not any(h in seg.text.lower() for h in HALLUCINATIONS):
            words.extend([w.start, w.end, w.word, round(w.probability, 3)] for w in seg.words or [] if w.word.strip())
        status("Transcribiendo…", min(1.0, seg.end / duration))
    return words


def find_cut(audio, force):
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    vad = VadOptions(threshold=0.35, min_silence_duration_ms=int(CUT_GAP * 1000), speech_pad_ms=100)
    speech = get_speech_timestamps(audio, vad)
    if not speech:
        return len(audio)
    gaps = [(a["end"], b["start"]) for a, b in zip(speech, speech[1:])]
    if len(audio) - speech[-1]["end"] >= 2 * CUT_GAP * RATE:
        gaps.append((speech[-1]["end"], len(audio)))
    for a, b in gaps:
        if (a + b) // 2 >= CHUNK_MIN * RATE:
            return (a + b) // 2
    if not force:
        return None
    if not gaps:
        return len(audio)
    a, b = max(gaps, key=lambda g: g[1] - g[0])
    return (a + b) // 2


def resample(resampler, data, rate):
    import av

    frame = av.AudioFrame.from_ndarray(np.frombuffer(data, np.int16).reshape(1, -1), format="s16", layout="mono")
    frame.sample_rate = rate
    out = [f.to_ndarray().reshape(-1) for f in resampler.resample(frame)]
    return np.concatenate(out).astype(np.float32) / 32768 if out else np.zeros(0, np.float32)


def partial_key(cfg):
    return [cfg["model"], cfg["language"], cfg.get("verbatim", True), bool(models.wants_literal(cfg))]


def load_partial(session_dir, cfg, *, repair=False):
    chunks = []
    try:
        with open(os.path.join(session_dir, PARTIAL), "r+b" if repair else "rb") as f:
            valid_bytes = 0
            for line in f:
                if repair and not line.endswith(b"\n"):
                    break
                try:
                    chunk = json.loads(line)
                except ValueError:
                    break
                if chunk.get("key") != partial_key(cfg):
                    chunks.clear()
                    valid_bytes = 0
                    break
                chunks.append(chunk)
                valid_bytes += len(line)
            if repair:
                f.truncate(valid_bytes)
    except FileNotFoundError:
        pass
    return chunks


def save_chunk(out, cfg, end, words, model, device=None):
    record = {"key": partial_key(cfg), "end": end, "model": model, "words": words}
    if device:
        record["device"] = device
    out.write(json.dumps(record, ensure_ascii=False) + "\n")
    out.flush()


def import_ranges(pcm, start):
    # Look for a pause around each minute. Keep a short tail with the last chunk.
    while len(pcm) - start > CHUNK_MAX * RATE:
        lo, hi = start + 55 * RATE, start + 65 * RATE
        window = pcm[lo:hi].astype(np.float32) / 32768
        regions = speech_regions(window)
        ends = [0.0] + [end for _, end in regions]
        starts = [begin for begin, _ in regions] + [len(window) / RATE]
        pauses = [round((a + b) * RATE / 2) for a, b in zip(ends, starts) if b - a >= CUT_GAP]
        if pauses:
            cut = min(pauses, key=lambda t: abs(t - len(window) // 2))
        else:
            # Continuous speech: prefer the quietest 20 ms in the search window.
            frame = RATE // 50
            energy = np.mean(window.reshape(-1, frame) ** 2, axis=1)
            cut = int(energy.argmin()) * frame + frame // 2
        end = lo + cut
        yield start, end
        start = end
    if start < len(pcm):
        yield start, len(pcm)


def import_workers(count, name, cfg):
    sherpa = models.is_sherpa(name)
    if count < 2 or (not sherpa and models.uses_whisper_cpp()):
        return 1
    # CTranslate2 shares CPU weights. Each additional Sherpa recognizer has its own.
    gib = 1 << 30
    base = gib if sherpa else (4 if name == "large-v3" else 2) * gib
    extra = gib if sherpa else gib // 2
    if models.wants_literal(cfg):
        base += gib
        extra += gib
    spare = max(0, psutil.virtual_memory().available - gib - base)
    limit = min(count, THREADS // 2, 1 + spare // extra)
    if limit >= 2 and not sherpa and WIN and models.cuda_ready():
        try:
            memory = subprocess.check_output(
                ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                timeout=3, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            free_mib = min(int(line) for line in memory.splitlines())
        except (OSError, ValueError, subprocess.SubprocessError):
            return 1
        # Leave room for the desktop, weights and the decoder's working memory.
        weight_mib = 4096 if name == "large-v3" else 2048
        limit = min(limit, (free_mib - weight_mib - 1024) // 1536)
    if limit >= 4:
        return 4
    return 2 if limit >= 2 else 1


def transcribe_import(session_dir, cfg, send):
    def status(text, p):
        send("status", text, p)

    status("Preparando fragmentos de audio…", None)
    chunks = load_partial(session_dir, cfg, repair=True)
    start = chunks[-1]["end"] if chunks else 0
    pcm = np.memmap(os.path.join(session_dir, PCM), dtype=np.int16, mode="r")
    ranges = list(import_ranges(pcm, start))
    if not ranges:
        send("done", chunks[-1].get("device", "CPU"), 0)
        return
    name = models.ensure(cfg["model"], status, literal=models.wants_literal(cfg))
    workers = import_workers(len(ranges), name, cfg)
    try:
        device = recognize_import_ranges(session_dir, cfg, pcm, ranges, name, workers, send)
    except (RuntimeError, MemoryError) as e:
        if workers == 1:
            raise
        print(f"Falló la transcripción en paralelo ({e}); se reintenta con un solo fragmento.")
    else:
        send("done", device, 0)
        return
    gc.collect()
    chunks = load_partial(session_dir, cfg, repair=True)
    start = chunks[-1]["end"] if chunks else 0
    pending = [span for span in ranges if span[0] >= start]
    device = recognize_import_ranges(session_dir, cfg, pcm, pending, name, 1, send)
    send("done", device, 0)


def recognize_import_ranges(session_dir, cfg, pcm, ranges, name, workers, send):
    def status(text, p):
        send("status", text, p)

    threads = max(1, THREADS // workers)
    status("Cargando el modelo de transcripción…", None)
    first = Whisper(cfg, name, threads=threads, workers=workers)
    idle = queue.Queue()
    idle.put(first)
    # Each worker owns its Sherpa streams and model. faster-whisper has a native worker pool.
    shared = None if models.is_sherpa(name) else (first.model, first.device)
    for _ in range(1, workers):
        idle.put(Whisper(cfg, name, threads=threads, engine=shared))

    lock = threading.Lock()
    completed = reported = ranges[0][0]

    def recognize(bounds):
        lo, hi = bounds
        previous = 0

        def progress(text, fraction):
            nonlocal previous, completed, reported
            if not text.startswith("Transcribiendo"):
                status(text, fraction)
            elif fraction is not None:
                samples = max(previous, round((hi - lo) * min(1, fraction)))
                with lock:
                    completed += samples - previous
                    previous = samples
                    if completed - reported >= len(pcm) / 200 or completed == len(pcm):
                        reported = completed
                        send("progress", completed / len(pcm))

        engine = idle.get()
        try:
            audio = pcm[lo:hi].astype(np.float32) / 32768
            words = engine.words(audio, lo / RATE, progress)
            progress("Transcribiendo…", 1)
            return words
        finally:
            idle.put(engine)

    send("pos", completed / RATE)
    with open(os.path.join(session_dir, PARTIAL), "a", encoding="utf-8") as out, ThreadPoolExecutor(workers) as pool:
        # map yields in source order even when a later chunk finishes first.
        for (_, end), words in zip(ranges, pool.map(recognize, ranges)):
            save_chunk(out, cfg, end, words, name, first.device)
    return first.device


def live_transcribe(session_dir, rate, cfg, send, finish):
    import av

    name = models.ensure(cfg["model"], lambda text, p: send("status", text, p), literal=models.wants_literal(cfg))
    send("status", "Cargando el modelo de transcripción…", None)
    whisper = Whisper(cfg, name)
    speeds, switch = [], None

    def adapt(whisper):
        nonlocal switch
        if cfg["model"] != "auto" or whisper.name == models.FAST or whisper.device != "CPU" or models.needs_cuda():
            return whisper
        if switch is None and len(speeds) >= 2 and sum(speeds[-2:]) / 2 > SLOW:
            print(f"Transcripción lenta ({speeds[-1]:.2f}x); se cambia al modelo rápido.")
            switch = threading.Thread(target=models.ensure, args=(models.FAST, lambda *_: None), daemon=True)
            switch.start()
        elif switch is not None and not switch.is_alive() and models.sherpa_path(models.FAST):
            models.remember(models.FAST)
            return Whisper(cfg, models.FAST, whisper.said)
        return whisper
    chunks = load_partial(session_dir, cfg)
    pos = chunks[-1]["end"] if chunks else 0
    send("pos", pos / RATE)
    while not os.path.exists(os.path.join(session_dir, PCM)):
        time.sleep(0.5)
    resampler = av.AudioResampler(format="s16", layout="mono", rate=RATE)
    enc = mp3_encoder(rate)
    offset, received = 0, 0
    pending = np.zeros(0, np.float32)
    with (
        open(os.path.join(session_dir, PCM), "rb") as src,
        open(os.path.join(session_dir, MP3), "wb") as mp3,
        open(os.path.join(session_dir, PARTIAL), "w", encoding="utf-8") as out,
    ):
        for chunk in chunks:
            save_chunk(out, cfg, chunk["end"], chunk["words"], chunk.get("model", name))
        while True:
            final = finish.is_set()
            src.seek(offset)
            data = src.read(CHUNK * 8)
            data = data[: len(data) // 2 * 2]
            offset += len(data)
            if data:
                mp3.write(enc.encode(data))
                audio = resample(resampler, data, rate)
                skip = max(0, min(len(audio), pos - received))
                received += len(audio)
                pending = np.concatenate([pending, audio[skip:]])
                if final:
                    continue
            elif final:
                mp3.write(enc.flush())
                break
            cut = None
            if data and len(pending) >= CHUNK_MIN * RATE:
                cut = find_cut(pending, len(pending) >= CHUNK_MAX * RATE)
            if cut is None:
                if not data:
                    time.sleep(1)
                continue
            started = time.monotonic()
            words = whisper.words(pending[:cut], pos / RATE, lambda *_: None)
            speeds.append((time.monotonic() - started) / (cut / RATE))
            pos += cut
            pending = pending[cut:]
            save_chunk(out, cfg, pos, words, whisper.name)
            send("pos", pos / RATE)
            whisper = adapt(whisper)
        start, lag = pos / RATE, len(pending) / RATE
        total = start + lag or 1
        if len(pending):
            whisper = adapt(whisper)
            words = whisper.words(pending, start, lambda text, p: send("progress", (start + (p or 0) * lag) / total))
            save_chunk(out, cfg, pos + len(pending), words, whisper.name)
    send("done", whisper.device, lag)


def transcribe_child(session_dir, rate, cfg, queue, finish, imported):
    try:
        if WIN:
            import ctypes

            ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x4000)
        else:
            os.nice(5)
        def send(*msg):
            queue.put(msg)

        if imported:
            transcribe_import(session_dir, cfg, send)
        else:
            live_transcribe(session_dir, rate, cfg, send, finish)
    except Exception as e:
        traceback.print_exc()
        queue.put(("error", f"{e.__class__.__name__}: {e}"))


class Transcription:
    def __init__(self, session_dir, rate, cfg, *, imported=False):
        ctx = multiprocessing.get_context("spawn")
        self.cfg = cfg
        self.queue = ctx.Queue()
        self.finish = ctx.Event()
        self.proc = ctx.Process(target=transcribe_child, args=(session_dir, rate, cfg, self.queue, self.finish, imported), daemon=True)
        self.proc.start()
        self.lock = threading.Lock()
        self.seconds = 0.0
        self.note = "Preparando la transcripción…"
        self.error = None
        self.result = None

    def _handle(self, msg, status, total):
        kind, *rest = msg
        if kind == "pos":
            self.seconds, self.note = rest[0], None
            if status:
                status("Transcribiendo…", min(1.0, rest[0] / total))
        elif kind == "status":
            self.note = rest[0] + (f" {rest[1] * 100:.0f} %" if rest[1] is not None else "")
            if status:
                status(*rest)
        elif kind == "progress" and status:
            status("Transcribiendo…", rest[0])
        elif kind == "error":
            self.error = rest[0]
        elif kind == "done":
            self.result = rest

    def poll(self):
        if not self.lock.acquire(blocking=False):
            return
        try:
            while self.error is None and self.result is None:
                try:
                    self._handle(self.queue.get_nowait(), None, None)
                except queue.Empty:
                    break
        finally:
            self.lock.release()

    def alive(self):
        self.poll()
        return self.error is None and self.proc.is_alive()

    def wait(self, status, total, tick=None):
        self.finish.set()
        with self.lock:
            status("Transcribiendo…", min(1.0, self.seconds / total))
            while self.error is None and self.result is None:
                try:
                    self._handle(self.queue.get(timeout=0.5), status, total)
                except queue.Empty:
                    if not self.proc.is_alive():
                        raise RuntimeError("La transcripción se detuvo inesperadamente.")
                if tick:
                    tick()
        if self.error:
            raise RuntimeError(self.error)
        self.proc.join()
        return self.result

    def cancel(self):
        if self.proc.is_alive():
            self.proc.terminate()


def speech_regions(audio):
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    opts = VadOptions(threshold=0.35, min_silence_duration_ms=250, speech_pad_ms=80)
    return [(c["start"] / RATE, c["end"] / RATE) for c in get_speech_timestamps(audio, opts)]


def window_centers(regions):
    out = []
    for a, b in regions:
        n = max(1, round((b - a) / VOICE_HOP))
        step = (b - a) / n
        out.extend((a + step * (i + 0.5), a, b) for i in range(n))
    return out


def voice_embeddings(audio, centers, progress):
    import sherpa_onnx as so

    ext = so.SpeakerEmbeddingExtractor(so.SpeakerEmbeddingExtractorConfig(model=models.embedding_path(), num_threads=THREADS))
    out = []
    for i, (c, a, b) in enumerate(centers):
        lo, hi = max(a, c - VOICE_WIN / 2), min(b, c + VOICE_WIN / 2)
        if hi - lo < VOICE_MIN:
            lo, hi = max(0.0, c - VOICE_MIN / 2), c + VOICE_MIN / 2
        stream = ext.create_stream()
        stream.accept_waveform(RATE, audio[int(lo * RATE) : int(hi * RATE)])
        stream.input_finished()
        out.append(ext.compute(stream))
        if i % 20 == 0:
            progress(0.1 + 0.85 * i / len(centers))
    e = np.array(out, np.float32)
    e -= e.mean(0)
    return e / np.maximum(np.linalg.norm(e, axis=1, keepdims=True), 1e-9)


def split_two(e, keep=0.2):
    sim = e @ e.T
    n = len(sim)
    k = min(n - 1, max(2, int(keep * n)))
    idx = np.argpartition(-sim, k, axis=1)[:, :k]
    rows = np.arange(n)[:, None]
    a = np.zeros_like(sim)
    a[rows, idx] = sim[rows, idx]
    a = np.clip(np.maximum(a, a.T), 0, None)
    d = 1 / np.sqrt(np.maximum(a.sum(1), 1e-9))
    lap = np.eye(n, dtype=np.float32) - d[:, None] * a * d[None, :]
    return (np.linalg.eigh(lap)[1][:, 1] > 0).astype(int)


def diarize(audio, progress):
    centers = window_centers(speech_regions(audio))
    progress(0.1)
    if len(centers) < 4:
        return [(a, b, 0) for _, a, b in centers]
    e = voice_embeddings(audio, centers, progress)
    fit = np.linspace(0, len(e) - 1, min(len(e), VOICE_FIT)).astype(int)
    labels = split_two(e[fit])
    if labels.min() == labels.max():
        return [(a, b, 0) for _, a, b in centers]
    centroids = np.stack([e[fit][labels == k].mean(0) for k in (0, 1)])
    score = e @ centroids[1] - e @ centroids[0]
    smooth = score.copy()
    for i in range(1, len(centers) - 1):
        if centers[i - 1][1] == centers[i][1] == centers[i + 1][1]:
            smooth[i] = (score[i - 1] + 2 * score[i] + score[i + 1]) / 4
    spans = []
    for (c, a, b), v in zip(centers, smooth):
        lo, hi, spk = max(a, c - VOICE_HOP / 2), min(b, c + VOICE_HOP / 2), int(v > 0)
        if spans and spans[-1][2] == spk and lo - spans[-1][1] < 0.3:
            spans[-1][1] = hi
        else:
            spans.append([lo, hi, spk])
    progress(1.0)
    return [tuple(sp) for sp in spans]


def diarize_child(wav_path, queue):
    try:
        from faster_whisper import decode_audio

        last = [-1]

        def progress(p):
            if p - last[0] >= 0.01:
                last[0] = p
                queue.put(("progress", p))

        queue.put(("result", diarize(decode_audio(wav_path, sampling_rate=RATE), progress)))
    except Exception as e:
        queue.put(("error", f"{e.__class__.__name__}: {e}"))


class Diarization:
    def __init__(self, wav_path):
        ctx = multiprocessing.get_context("spawn")
        self.queue = ctx.Queue()
        self.proc = ctx.Process(target=diarize_child, args=(wav_path, self.queue), daemon=True)
        self.proc.start()
        self.progress = 0.0
        self.result = self.error = None

    def poll(self, status, timeout=0.0):
        got = False
        try:
            while self.result is None and self.error is None:
                kind, value = self.queue.get(timeout=timeout) if timeout and not got else self.queue.get_nowait()
                got = True
                if kind == "progress":
                    self.progress = value
                elif kind == "error":
                    self.error = value
                else:
                    self.result, self.progress = value, 1.0
        except queue.Empty:
            pass
        if got and self.error is None:
            status("Identificando voces…", self.progress)
        return got

    def wait(self, status):
        status("Identificando voces…", self.progress)
        while True:
            got = self.poll(status, 0.5)
            if self.error:
                raise RuntimeError(self.error)
            if self.result is not None:
                self.proc.join()
                return self.result
            if not got and not self.proc.is_alive():
                raise RuntimeError("La identificación de voces se detuvo inesperadamente.")


def detect_silences(audio):
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    speech = get_speech_timestamps(audio, VadOptions(threshold=0.35, min_silence_duration_ms=300, speech_pad_ms=60))
    gaps = []
    for a, b in zip(speech, speech[1:]):
        start, end = a["end"] / RATE, b["start"] / RATE
        if end - start >= MIN_SILENCE:
            gaps.append([round(start, 2), round(end, 2)])
    return gaps


def silences_before_words(meta):
    words, owners = [], []
    for ti, t in enumerate(meta["turns"]):
        for wi, w in enumerate(t["words"]):
            words.append(w)
            owners.append((ti, wi))
    gaps = [(words[k - 1][1] + words[k][0]) / 2 for k in range(1, len(words))]
    found = {}
    for start, end in meta.get("silences", []):
        mid = (start + end) / 2
        i = bisect.bisect_left(gaps, mid)
        near = [j for j in (i - 1, i) if 0 <= j < len(gaps)]
        if not near:
            continue
        j = min(near, key=lambda j: abs(gaps[j] - mid))
        if abs(gaps[j] - mid) <= (end - start) / 2 + 1.0:
            found.setdefault(owners[j + 1], []).append((start, end - start))
    return found


def assign_speakers(words, spans):
    if not spans:
        return [0] * len(words)
    starts = [s[0] for s in spans]
    labels = []
    for ws, we, *_ in words:
        idx = bisect.bisect_right(starts, we)
        best, best_overlap, best_dist = 0, 0.0, float("inf")
        for s, e, spk in spans[max(0, idx - 30) : idx + 1]:
            overlap = min(we, e) - max(ws, s)
            dist = max(s - we, ws - e, 0)
            if overlap > best_overlap or (best_overlap == 0 and overlap <= 0 and dist < best_dist):
                best, best_overlap, best_dist = spk, max(overlap, 0.0), dist
        labels.append(best)
    runs, i = [], 0
    while i < len(labels):
        j = i
        while j < len(labels) and labels[j] == labels[i]:
            j += 1
        runs.append((i, j))
        i = j
    for k in range(1, len(runs) - 1):
        a, b = runs[k]
        prev, nxt = labels[runs[k - 1][0]], labels[runs[k + 1][0]]
        if prev == nxt and words[b - 1][1] - words[a][0] < MIN_RUN:
            labels[a:b] = [prev] * (b - a)
    return snap_to_punctuation(words, labels)


def snap_to_punctuation(words, labels):
    def strong(i):
        return 0 <= i < len(words) and words[i][2].rstrip().endswith((".", "?", "!", "…"))

    for b in range(1, len(labels)):
        if labels[b] == labels[b - 1] or strong(b - 1):
            continue
        if strong(b - 2) and labels[max(b - 2, 0)] == labels[b - 1] and words[b - 1][1] - words[b - 1][0] < SNAP_MAX:
            labels[b - 1] = labels[b]
        elif strong(b) and (b + 1 >= len(labels) or labels[b + 1] == labels[b]) and words[b][1] - words[b][0] < SNAP_MAX:
            labels[b] = labels[b - 1]
    return labels


def build_turns(words, labels):
    turns = []
    for word, spk in zip(words, labels):
        if turns:
            last = turns[-1]
            sentence_end = last["words"][-1][2].rstrip().endswith((".", "?", "!", "…"))
            if last["speaker"] == spk and not (word[0] - last["end"] > 5 and sentence_end):
                last["words"].append(word)
                last["end"] = word[1]
                continue
        turns.append({"start": word[0], "end": word[1], "speaker": spk, "words": [word]})
    return turns


def plain(turn):
    return "".join(w[2] for w in turn["words"]).strip()


def render(turn, pauses, pause_min, mark_doubtful, show_said=False):
    out = []
    for wi, (start, end, text, prob, *said) in enumerate(turn["words"]):
        if wi:
            out.extend(f" (pausa {secs(d)})" for _, d in pauses.get(wi, []) if d >= pause_min)
        doubt, said = mark_doubtful and prob < DOUBTFUL, show_said and said
        if doubt or said:
            lead, core, tail = WORD_EDGES.match(text).groups()
            text = lead + core + ("[?]" if doubt else "") + (f" ⟨{said[0]}⟩" if said else "") + tail
        out.append(text)
    return "".join(out).strip()


def first_speaker(turns):
    for t in turns:
        if t["end"] - t["start"] >= 3:
            return t["speaker"]
    return turns[0]["speaker"] if turns else 0


def role_of(meta, speaker):
    role = 0 if speaker == meta["first_speaker"] else 1
    return 1 - role if meta.get("swap") else role


def samples(meta):
    found = {}
    for t in meta["turns"]:
        role, text = role_of(meta, t["speaker"]), plain(t)
        if role not in found and len(text.split()) >= 6:
            found[role] = text if len(text) <= 140 else text[:140].rsplit(" ", 1)[0] + "…"
    return found


def entries(meta, cfg):
    pause_min, doubtful, said = cfg.get("pause_min", 1.5), cfg.get("mark_doubtful", True), cfg.get("literal", True)
    silences = silences_before_words(meta) if pause_min > 0 else {}
    out = []
    for ti, t in enumerate(meta["turns"]):
        for start, d in silences.get((ti, 0), []):
            if d >= pause_min:
                out.append({"start": start, "end": start + d, "role": None, "text": f"(silencio {secs(d)})"})
        pauses = {wi: v for (i, wi), v in silences.items() if i == ti}
        out.append({"start": t["start"], "end": t["end"], "role": role_of(meta, t["speaker"]), "text": render(t, pauses, pause_min, doubtful, said)})
    return out


def write_txt(session_dir, cfg):
    meta = read_meta(session_dir)
    roles, pause_min, doubtful = cfg["roles"], cfg.get("pause_min", 1.5), cfg.get("mark_doubtful", True)
    started = datetime.fromisoformat(meta["started"])
    lines = [
        "Colloquia · Transcripción",
        f"Reunión: {meta['name'] or '—'}",
        f"Fecha: {started.strftime('%d/%m/%Y %H:%M')}",
        f"Duración: {hms(meta['duration'])}",
        f"Modelo: {meta['model']} ({meta['device']})",
        "",
    ]
    notation = []
    if pause_min > 0:
        notation.extend([
            f"  (pausa 2,3 s)          silencio de {secs(pause_min)} o más dentro de una intervención",
            f"  [00:01:02] (silencio)  silencio de {secs(pause_min)} o más entre intervenciones",
        ])
    if doubtful:
        notation.append("  palabra[?]             reconocida con poca seguridad: conviene escucharla en el MP3")
    if cfg.get("literal", True) and meta.get("said"):
        notation.append("  pintor ⟨pantor⟩        lo que se oye tal cual, cuando no coincide con la palabra reconocida")
    if pause_min > 0:
        notation.append("  Las duraciones son aproximadas (±0,5 s).")
    if notation:
        lines += ["Notación:", *notation, "", ""]
    for e in entries(meta, cfg):
        who = "" if e["role"] is None else f"{roles[e['role']]}: "
        lines += [f"[{hms(e['start'])}] {who}{e['text']}", ""]
    with open(os.path.join(session_dir, TXT), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def swap_roles(session_dir, cfg):
    meta = read_meta(session_dir)
    meta["swap"] = not meta.get("swap", False)
    write_meta(session_dir, meta)
    write_txt(session_dir, cfg)
    return meta


def rename(session_dir, cfg, name):
    meta = read_meta(session_dir)
    meta["name"] = name
    write_meta(session_dir, meta)
    if meta.get("state") == "done":
        write_txt(session_dir, cfg)
    return meta


def process(session_dir, cfg, status, live=None):
    from faster_whisper import decode_audio

    meta = read_meta(session_dir)
    imported = meta.get("source") == "import"
    meta["state"] = "processing"
    write_meta(session_dir, meta)
    try:
        models.ensure(cfg["model"], status, transcriber=False)
        if live is None or not live.alive():
            if live is not None:
                print(f"La transcripción durante la grabación falló ({live.error}); se repite.")
            live = Transcription(session_dir, meta["rate"], cfg, imported=imported)
        write_wav(session_dir, meta["rate"], status, encode_mp3=imported)
        meta["duration"] = os.path.getsize(os.path.join(session_dir, PCM)) / 2 / meta["rate"]
        diarization = Diarization(os.path.join(session_dir, WAV))
        try:
            device, lag = live.wait(status, meta["duration"], lambda: diarization.poll(status))
            chunks = load_partial(session_dir, live.cfg)
            words = [w for chunk in chunks for w in chunk["words"]]
            used = list(dict.fromkeys(chunk.get("model", live.cfg["model"]) for chunk in chunks))
            audio = decode_audio(os.path.join(session_dir, WAV), sampling_rate=RATE)
            silences = detect_silences(audio)
            del audio
            spans = diarization.wait(status)
        finally:
            if diarization.proc.is_alive():
                diarization.proc.terminate()
    finally:
        if live is not None:
            live.cancel()

    status("Generando texto…", None)
    turns = build_turns(words, assign_speakers(words, spans))
    meta.update(
        turns=turns,
        silences=silences,
        first_speaker=first_speaker(turns),
        swap=False,
        model=" + ".join(used) or live.cfg["model"],
        device=device,
        said=any(len(w) > 4 for w in words),
        lag=round(lag),
    )
    write_meta(session_dir, meta)
    write_txt(session_dir, cfg)

    os.remove(os.path.join(session_dir, PCM))
    os.remove(os.path.join(session_dir, PARTIAL))
    if not cfg["keep_wav"]:
        os.remove(os.path.join(session_dir, WAV))
    meta["state"] = "done"
    write_meta(session_dir, meta)
    return meta


def import_audio(path, folder):
    from faster_whisper import decode_audio

    from recorder import new_session_dir

    audio = decode_audio(path, sampling_rate=RATE)
    if not audio.size:
        raise ValueError("El archivo no contiene audio.")
    name = os.path.basename(path)
    session_dir = new_session_dir(folder, os.path.splitext(name)[0][:80])
    try:
        with open(os.path.join(session_dir, PCM), "wb") as f:
            (np.clip(audio, -1, 1) * 32767).astype(np.int16).tofile(f)
        write_meta(
            session_dir,
            {"state": "recorded", "source": "import", "name": name, "rate": RATE, "started": datetime.now().isoformat(timespec="seconds")},
        )
    except OSError:
        shutil.rmtree(session_dir, ignore_errors=True)
        raise
    return session_dir


def main(argv):
    import time

    from config import load_config

    if not argv or argv[0] in ("-h", "--help"):
        print(f"Uso: {os.path.basename(sys.argv[0])} <audio> [carpeta_salida]")
        return 0 if argv else 1
    cfg = load_config()
    out = argv[1] if len(argv) > 1 else cfg["folder"]
    t0 = time.time()
    last = [None]

    def show(text, p):
        line = f"{text} {p * 100:5.1f}%" if p is not None else text
        if line != last[0]:
            last[0] = line
            print(f"\r[{time.time() - t0:6.0f}s] {line:<70}", end="", flush=True)

    d = import_audio(argv[0], out)
    process(d, cfg, show)
    print(f"\nListo en {time.time() - t0:.0f} s → {d}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
