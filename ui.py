import json
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
import webbrowser

import webview

import models
import pipeline
import player
import updater
from config import APP, LANGUAGES, MAC, MODELS, PAUSES, WIN, load_config, save_config
from platform_utils import KeepAwake, open_folder, prepare_webview
from recorder import PCM, Recorder, input_devices, read_meta

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_MIC = "Predeterminado del sistema"
APPEARANCE = {"Según el sistema": "system", "Claro": "light", "Oscuro": "dark"}
DEFAULT_ROLES = ("Profesional", "Cliente")
SILENCE_LEVEL = 0.003
SILENCE_SECONDS = 30
SLOW_LAG = 300
UPDATE_INTERVAL = 6 * 3600
AUDIO_FILE_TYPES = (
    "Archivos de audio (*.mp3;*.wav;*.m4a;*.aac;*.flac;*.ogg;*.oga;*.opus;*.wma;*.aif;*.aiff;*.webm;*.mp4)",
    "Todos los archivos (*.*)",
)


def dark_mode():
    try:
        if MAC:
            r = subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"], capture_output=True, text=True)
            return "Dark" in r.stdout
        if WIN:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
                return winreg.QueryValueEx(k, "AppsUseLightTheme")[0] == 0
    except Exception:
        pass
    return False


def pairs(mapping):
    return [[label, value] for label, value in mapping.items()]


class Api:
    def __init__(self):
        self._cfg = load_config()
        self._window = None
        self._ready = False
        self._lock = threading.RLock()
        self._recorder = Recorder()
        self._live = None
        self._awake = KeepAwake()
        self._screen = "home"
        self._session_dir = None
        self._meta = None
        self._error = ""
        self._banner = ""
        self._banner_p = None
        self._alerts = []
        self._silent_since = None
        self._processing_started = 0
        self._quitting = False
        self._update = None
        self._update_path = None
        self._installed = False

    def init(self):
        self._ready = True
        alerts, self._alerts = self._alerts, []
        return {
            "cfg": self._cfg,
            "options": {
                "models": pairs(MODELS),
                "languages": pairs(LANGUAGES),
                "pauses": pairs(PAUSES),
                "appearance": pairs(APPEARANCE),
                "mics": input_devices(),
                "defaultMic": DEFAULT_MIC,
            },
            "screen": self._screen_payload(),
            "banner": self._banner,
            "bannerP": self._banner_p,
            "sessions": self._sessions(),
            "alerts": alerts,
            "update": self._update,
        }

    def choose_folder(self):
        start = self._cfg["folder"] if os.path.isdir(self._cfg["folder"]) else os.path.expanduser("~")
        picked = self._window.create_file_dialog(webview.FileDialog.FOLDER, directory=start)
        if not picked:
            return None
        self._cfg["folder"] = os.path.normpath(picked[0] if isinstance(picked, (list, tuple)) else picked)
        save_config(self._cfg)
        self._send({"type": "sessions", "sessions": self._sessions()})
        return self._cfg["folder"]

    def apply(self, cfg):
        with self._lock:
            old = self._cfg
            cfg = {**old, **cfg}
            cfg["roles"] = [(r or "").strip() or d for r, d in zip(cfg["roles"], DEFAULT_ROLES)]
            self._cfg = cfg
            save_config(cfg)
            if cfg["device"] != old["device"] and self._screen != "recording":
                self._open_mic()
            if self._meta and self._screen == "done" and any(cfg.get(k) != old.get(k) for k in ("roles", "pause_min", "mark_doubtful", "literal")):
                pipeline.write_txt(self._session_dir, cfg)
                self._send({"type": "screen", "screen": self._screen_payload()})
            if any(cfg.get(k) != old.get(k) for k in ("model", "literal", "language")):
                self._prepare_models()
            return cfg

    def start(self, name):
        with self._lock:
            if self._screen not in ("home", "done", "error"):
                return
            if self._recorder.stream is None:
                self._open_mic()
                if self._recorder.stream is None:
                    return
            try:
                self._session_dir = self._recorder.start(self._cfg["folder"], (name or "").strip())
            except OSError as e:
                self._alert(f"No se puede escribir en la carpeta de destino:\n{e}")
                return
            save_config(self._cfg)
            self._live = pipeline.Transcription(self._session_dir, self._recorder.rate, dict(self._cfg))
            self._awake.start()
            self._silent_since = None
            self._show("recording")

    def import_audio(self):
        with self._lock:
            if self._screen != "home":
                return
        picked = self._window.create_file_dialog(webview.FileDialog.OPEN, file_types=AUDIO_FILE_TYPES)
        if not picked:
            return
        path = picked[0] if isinstance(picked, (list, tuple)) else picked
        with self._lock:
            if self._screen == "home":
                self._process(None, audio_path=path)

    def pause(self):
        self._recorder.paused = not self._recorder.paused
        return self._recorder.paused

    def stop(self):
        with self._lock:
            if self._screen != "recording":
                return
            session_dir = self._recorder.stop()
            live, self._live = self._live, None
            if self._recorder.seconds < 1:
                live.cancel()
                live.proc.join(5)
                self._awake.stop()
                shutil.rmtree(session_dir, ignore_errors=True)
                self._alert("La grabación está vacía; no hay nada que procesar.")
                self._show("home")
                return
            self._process(session_dir, live)

    def recover(self, path=None):
        with self._lock:
            if self._screen not in ("home", "done", "error"):
                return
            pending = [s["path"] for s in self._sessions() if s["pending"]]
            if path in pending or (path is None and pending):
                self._process(path or pending[0])

    def retry(self):
        with self._lock:
            if self._screen == "error" and self._session_dir:
                self._process(self._session_dir)

    def swap(self):
        with self._lock:
            if self._screen == "done":
                self._meta = pipeline.swap_roles(self._session_dir, self._cfg)
                self._send({"type": "screen", "screen": self._screen_payload()})

    def rename(self, path, name):
        name = " ".join((name or "").split())[:80]
        with self._lock:
            try:
                meta = pipeline.rename(path, self._cfg, name)
            except (OSError, ValueError, TypeError, KeyError):
                return None
            if path == self._session_dir and self._meta:
                self._meta = meta
        self._send({"type": "sessions", "sessions": self._sessions()})
        return name

    def reset(self):
        with self._lock:
            if self._screen in ("done", "error"):
                self._show("home")

    def transcript(self, path=None):
        path = path or self._session_dir
        try:
            meta = read_meta(path)
        except (OSError, ValueError, TypeError):
            return None
        if meta.get("state") != "done":
            return None
        try:
            with open(os.path.join(path, pipeline.TXT), encoding="utf-8") as f:
                text = f.read()
        except OSError:
            text = ""
        mp3 = os.path.join(path, pipeline.MP3)
        return {
            "path": path,
            "folder": os.path.basename(path),
            "name": meta.get("name") or "",
            "started": meta.get("started"),
            "duration": meta.get("duration") or 0,
            "roles": self._cfg["roles"],
            "entries": pipeline.entries(meta, self._cfg),
            "text": text,
            "audio": player.url_for(mp3) if os.path.isfile(mp3) else None,
        }

    def download_txt(self, path=None):
        path = path or self._session_dir
        if not path:
            return "unavailable"
        source = os.path.join(path, pipeline.TXT)
        if not os.path.isfile(source):
            return "unavailable"
        picked = self._window.create_file_dialog(
            webview.FileDialog.SAVE, save_filename=pipeline.TXT, file_types=("Texto (*.txt)",),
        )
        if not picked:
            return None
        dest = picked[0] if isinstance(picked, (list, tuple)) else picked
        try:
            with self._lock:
                shutil.copyfile(source, dest)
        except shutil.SameFileError:
            pass
        except OSError:
            traceback.print_exc()
            return "error"
        return "saved"

    def open(self, path=None):
        target = path or (self._session_dir if self._screen == "done" else self._cfg["folder"])
        os.makedirs(target, exist_ok=True)
        open_folder(target)

    def quit(self):
        self._shutdown()
        self._window.destroy()

    def update_now(self):
        with self._lock:
            if not self._update or self._screen not in ("home", "done", "error"):
                return
            if not self._update_path:
                webbrowser.open(self._update["page"])
                return
            self._shutdown()
            self._install_update(True)
        self._window.destroy()

    def _install_update(self, relaunch):
        if self._update_path and not self._installed:
            self._installed = True
            try:
                updater.install(self._update_path, relaunch)
            except Exception:
                traceback.print_exc()

    def _update_loop(self):
        while not self._update_path:
            try:
                info = updater.check()
                if info:
                    self._update = {"version": info["version"], "page": info["page"], "ready": False, "manual": not info["asset"]}
                    if info["asset"]:
                        self._send({"type": "update", "update": {**self._update, "progress": 0}})
                        shown = [0]

                        def progress(p):
                            if int(p * 100) != shown[0]:
                                shown[0] = int(p * 100)
                                self._send({"type": "update", "update": {**self._update, "progress": p}})

                        self._update_path = updater.download(info, progress)
                    self._update["ready"] = True
                    self._send({"type": "update", "update": self._update})
                    if self._update_path:
                        return
            except Exception:
                traceback.print_exc()
                if self._update:
                    self._update.update(ready=True, manual=True)
                    self._send({"type": "update", "update": self._update})
            time.sleep(UPDATE_INTERVAL)

    def _send(self, msg):
        if self._ready and self._window:
            try:
                self._window.evaluate_js(f"colloquia.receive({json.dumps(msg, ensure_ascii=False)})")
            except Exception:
                traceback.print_exc()

    def _alert(self, text):
        if self._ready:
            self._send({"type": "alert", "text": text})
        else:
            self._alerts.append(text)

    def _screen_payload(self):
        p = {"name": self._screen}
        if self._session_dir:
            p["session"] = os.path.basename(self._session_dir)
        if self._screen == "done" and self._meta:
            found = pipeline.samples(self._meta)
            p["duration"] = self._meta["duration"]
            p["turns"] = len(self._meta["turns"])
            p["voices"] = [{"role": self._cfg["roles"][i], "quote": found.get(i)} for i in range(2)]
        elif self._screen == "error":
            p["message"] = self._error
        return p

    def _show(self, screen):
        self._screen = screen
        self._send({"type": "screen", "screen": self._screen_payload()})
        if screen in ("home", "done", "error"):
            self._send({"type": "sessions", "sessions": self._sessions()})

    def _sessions(self):
        folder = self._cfg["folder"]
        found = []
        if not os.path.isdir(folder):
            return found
        active = self._session_dir if self._screen in ("recording", "processing") else None
        for entry in os.listdir(folder):
            d = os.path.join(folder, entry)
            try:
                meta = read_meta(d)
            except (OSError, ValueError):
                continue
            state = meta.get("state")
            found.append(
                {
                    "path": d,
                    "folder": entry,
                    "name": meta.get("name") or "",
                    "started": meta.get("started"),
                    "duration": meta.get("duration") or 0,
                    "turns": len(meta.get("turns") or []),
                    "state": state,
                    "active": d == active,
                    "pending": d != active and state != "done" and os.path.exists(os.path.join(d, PCM)),
                }
            )
        return found

    def _open_mic(self):
        try:
            self._recorder.open(self._cfg["device"])
        except Exception as e:
            traceback.print_exc()
            self._alert(f"No se pudo abrir el micrófono:\n{e}")

    def _set_banner(self, text, p=None):
        self._banner, self._banner_p = text, p
        self._send({"type": "banner", "text": text, "p": p})

    def _prepare_models(self):
        model, literal = self._cfg["model"], models.wants_literal(self._cfg)

        def status(text, p):
            self._set_banner(text, p)

        def work():
            if models.missing(model, literal):
                status("Preparando modelos (solo la primera vez)…", None)
                try:
                    models.ensure(model, status, literal=literal)
                    self._set_banner("")
                except Exception as e:
                    traceback.print_exc()
                    self._set_banner(f"No se pudieron descargar los modelos ({e}). Se reintentará al procesar la reunión.")
                    return
            if models.needs_cuda():
                try:
                    models.ensure_cuda(status)
                    self._set_banner("")
                except Exception:
                    traceback.print_exc()
                    self._set_banner("")

        threading.Thread(target=work, daemon=True).start()

    def _process(self, session_dir, live=None, *, audio_path=None):
        self._session_dir = session_dir
        self._meta = None
        self._awake.start()
        self._processing_started = time.monotonic()
        self._show("processing")
        cfg = dict(self._cfg)

        def status(text, p):
            self._send({"type": "progress", "text": text, "p": p})

        def work():
            nonlocal session_dir
            if audio_path is not None:
                status("Preparando el archivo de audio…", None)
                try:
                    session_dir = pipeline.import_audio(audio_path, cfg["folder"])
                except Exception as e:
                    traceback.print_exc()
                    with self._lock:
                        self._awake.stop()
                        self._show("home")
                        self._alert(
                            "No se pudo importar el audio. Comprueba que el archivo se puede reproducir "
                            f"y que la carpeta de destino es accesible.\n\n{e}"
                        )
                    return
                with self._lock:
                    self._session_dir = session_dir
            try:
                if audio_path is not None:
                    status("Preparando los modelos…", None)
                    models.ensure(cfg["model"], status, literal=models.wants_literal(cfg))
                meta = pipeline.process(session_dir, cfg, status, live)
            except Exception as e:
                traceback.print_exc()
                with self._lock:
                    self._awake.stop()
                    self._error = str(e) or e.__class__.__name__
                    self._show("error")
                return
            with self._lock:
                self._awake.stop()
                self._meta = meta
                self._show("done")
                if meta.get("device") == "CPU" and meta.get("lag", 0) > SLOW_LAG and cfg["model"] not in ("auto", "parakeet-v3"):
                    self._alert(
                        "Este equipo transcribe más despacio de lo que se habla, así que parte de la reunión se ha "
                        "transcrito al terminar. Para que esté lista antes, elige el modelo Automático o Rápido en "
                        "Ajustes: en equipos sin gráfica es varias veces más rápido."
                    )

        threading.Thread(target=work, daemon=True).start()

    def _tick_loop(self):
        while True:
            time.sleep(0.08)
            if not self._ready:
                continue
            rec = self._recorder
            msg = {"type": "tick", "level": min(1.0, (rec.level * 40) ** 0.6)}
            if self._screen == "recording":
                if rec.paused or rec.level > SILENCE_LEVEL:
                    self._silent_since = None
                elif self._silent_since is None:
                    self._silent_since = time.monotonic()
                msg.update(
                    seconds=rec.seconds,
                    paused=rec.paused,
                    error=rec.error,
                    silent=bool(self._silent_since and time.monotonic() - self._silent_since > SILENCE_SECONDS),
                )
                live = self._live
                if live and live.alive():
                    msg.update(transcribed=live.seconds, note=live.note)
            elif self._screen == "processing":
                msg["elapsed"] = time.monotonic() - self._processing_started
            self._send(msg)

    def _on_closing(self):
        if self._quitting or self._screen not in ("recording", "processing"):
            self._shutdown()
            return True
        msg = {"type": "confirmQuit", "screen": self._screen, "importing": self._session_dir is None}
        threading.Thread(target=self._send, args=(msg,), daemon=True).start()
        return False

    def _shutdown(self):
        if self._quitting:
            return
        self._quitting = True
        if self._screen == "recording":
            self._recorder.stop()
            if self._live:
                self._live.cancel()
        self._awake.stop()
        self._recorder.close()


def main():
    prepare_webview()
    if WIN:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("io.github.arocafull00.colloquia")
    player.start()
    api = Api()
    cfg = api._cfg
    dark = cfg.get("appearance") == "dark" or (cfg.get("appearance", "system") == "system" and dark_mode())
    with open(os.path.join(HERE, "ui.html"), encoding="utf-8") as f:
        html = f.read()
    api._window = webview.create_window(
        APP,
        html=html,
        js_api=api,
        text_select=True,
        width=1040,
        height=720,
        min_size=(760, 560),
        background_color="#171716" if dark else "#f3f1ec",
    )
    api._window.events.closing += api._on_closing
    api._open_mic()
    api._prepare_models()
    threading.Thread(target=api._tick_loop, daemon=True).start()
    threading.Thread(target=api._update_loop, daemon=True).start()
    icon = os.path.join(HERE, "packaging", "colloquia.ico" if WIN else "colloquia.png")
    webview.start(icon=icon if os.path.exists(icon) else None)
    api._install_update(False)
    os._exit(0)


if __name__ == "__main__":
    sys.exit(main())
