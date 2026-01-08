import os
import re
import json
import time
import queue
import tempfile
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime

import tkinter as tk
from tkinter import ttk, messagebox, filedialog, simpledialog


APP_NAME = "Запис диктофона"

CONFIG_DIR = "Z:/"
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")


# -------------------- Автоінсталяція залежностей --------------------

REQUIRED_PIP_PACKAGES = ["numpy", "sounddevice", "soundfile"]

def run_pip_install(packages: list[str]) -> tuple[bool, str]:
    try:
        cmd = [sys.executable, "-m", "pip", "install", "--upgrade"] + packages
        p = subprocess.run(cmd, capture_output=True, text=True)
        log = (p.stdout or "") + "\n" + (p.stderr or "")
        return (p.returncode == 0, log.strip())
    except Exception as e:
        return (False, str(e))

def ensure_python_deps_or_exit():
    missing = []
    for pkg in REQUIRED_PIP_PACKAGES:
        try:
            __import__(pkg)
        except Exception:
            missing.append(pkg)

    if not missing:
        return

    root = tk.Tk()
    root.withdraw()

    msg = (
        "Не знайдено потрібні бібліотеки Python:\n"
        f"{', '.join(missing)}\n\n"
        "Спробувати встановити автоматично через pip?"
    )
    if not messagebox.askyesno(APP_NAME, msg, parent=root):
        root.destroy()
        sys.exit(1)

    ok, log = run_pip_install(missing)
    if not ok:
        messagebox.showerror(
            APP_NAME,
            "Не вдалося встановити бібліотеки через pip.\n\n"
            "Спробуй вручну:\n"
            f"  {sys.executable} -m pip install " + " ".join(missing) + "\n\n"
            "Технічний лог (скорочено):\n" + log[-2000:],
            parent=root
        )
        root.destroy()
        sys.exit(1)

    messagebox.showinfo(APP_NAME, "Бібліотеки встановлено. Перезапусти програму.", parent=root)
    root.destroy()
    sys.exit(0)

ensure_python_deps_or_exit()

import numpy as np
import sounddevice as sd
import soundfile as sf


# -------------------- Утиліти --------------------

def today_iso() -> str:
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Europe/Kyiv")
        return datetime.now(tz).date().isoformat()
    except Exception:
        return datetime.now().date().isoformat()

def now_hhmmss() -> str:
    return datetime.now().strftime("%H%M%S")

def sanitize_filename(name: str) -> str:
    name = (name or "").strip()
    name = re.sub(r"[<>:\"/\\|?*\x00-\x1F]", "_", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name or "Без_імені"

def ensure_unique_path(path: str) -> str:
    if not os.path.exists(path):
        return path
    base, ext = os.path.splitext(path)
    i = 2
    while True:
        candidate = f"{base} ({i}){ext}"
        if not os.path.exists(candidate):
            return candidate
        i += 1

def list_input_devices():
    devices = sd.query_devices()
    out = []
    for idx, d in enumerate(devices):
        if int(d.get("max_input_channels", 0)) > 0:
            out.append((idx, d.get("name", f"Device {idx}")))
    return out

def ffmpeg_exists() -> bool:
    try:
        p = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True)
        return p.returncode == 0
    except Exception:
        return False

def build_ffmpeg_filter(enable_processing: bool) -> str | None:
    if not enable_processing:
        return None
    return "dynaudnorm=f=150:g=15,alimiter=limit=0.98"

def temp_dir_for(settings_output_dir: str) -> str:
    return "c:/_temp"


# -------------------- Налаштування --------------------

@dataclass
class Settings:
    output_dir: str = os.path.join(os.path.expanduser("~"), "Recordings")
    sample_rate: int = 44100
    channels: int = 1

    device_index: int | None = None
    device_name: str | None = None

    mp3_bitrate: str = "192k"
    enable_processing: bool = True

    keep_temp_wav: bool = False  # якщо True — WAV не видаляємо після успішного MP3

    @staticmethod
    def load() -> "Settings":
        os.makedirs(CONFIG_DIR, exist_ok=True)
        if os.path.exists(CONFIG_PATH):
            try:
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                s = Settings()
                s.output_dir = data.get("output_dir", s.output_dir)
                s.sample_rate = int(data.get("sample_rate", s.sample_rate))
                s.channels = int(data.get("channels", s.channels))
                s.device_index = data.get("device_index", None)
                s.device_name = data.get("device_name", None)
                s.mp3_bitrate = data.get("mp3_bitrate", s.mp3_bitrate)
                s.enable_processing = bool(data.get("enable_processing", s.enable_processing))
                s.keep_temp_wav = bool(data.get("keep_temp_wav", s.keep_temp_wav))
                return s
            except Exception:
                return Settings()
        return Settings()

    def save(self) -> None:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        data = {
            "output_dir": self.output_dir,
            "sample_rate": self.sample_rate,
            "channels": self.channels,
            "device_index": self.device_index,
            "device_name": self.device_name,
            "mp3_bitrate": self.mp3_bitrate,
            "enable_processing": self.enable_processing,
            "keep_temp_wav": self.keep_temp_wav,
        }
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)


# -------------------- Запис у файл (аварійно-безпечний) --------------------

class FileRecorder:
    """
    Пише WAV одразу на диск.
    У разі падіння програми файл лишається в _temp.
    """
    def __init__(self, sample_rate: int, channels: int, device_index: int | None, wav_path: str):
        self.sample_rate = sample_rate
        self.channels = channels
        self.device_index = device_index
        self.wav_path = wav_path

        self._sf = None
        self._stream = None
        self._running = False

        self.level_queue: queue.Queue[int] = queue.Queue(maxsize=20)

    @property
    def running(self) -> bool:
        return self._running

    def start(self):
        if self._running:
            return

        os.makedirs(os.path.dirname(self.wav_path), exist_ok=True)

        # Відкриваємо WAV для запису (PCM16)
        self._sf = sf.SoundFile(
            self.wav_path,
            mode="w",
            samplerate=self.sample_rate,
            channels=self.channels,
            subtype="PCM_16"
        )

        self._running = True

        def callback(indata, frames, time_info, status):
            # indata float32 [-1..1] -> int16
            audio = np.clip(indata, -1.0, 1.0)
            audio_i16 = (audio * 32767.0).astype(np.int16)

            try:
                self._sf.write(audio_i16)
            except Exception:
                # Якщо запис у файл впав — зупиняємо стрім, щоб не робити вигляд що все ок
                self._running = False
                try:
                    if self._stream:
                        self._stream.abort()
                except Exception:
                    pass
                return

            rms = float(np.sqrt(np.mean(np.square(indata)))) if indata.size else 0.0
            level = int(max(0.0, min(1.0, rms * 4.0)) * 100)
            try:
                self.level_queue.put_nowait(level)
            except queue.Full:
                pass

        try:
            self._stream = sd.InputStream(
                samplerate=self.sample_rate,
                channels=self.channels,
                dtype="float32",
                callback=callback,
                device=self.device_index,
            )
            self._stream.start()
        except Exception as e:
            self._running = False
            try:
                if self._sf:
                    self._sf.close()
            except Exception:
                pass
            raise RuntimeError(f"Не вдалося відкрити мікрофон/потік: {e}") from e

    def stop(self):
        if not self._running:
            # навіть якщо callback вже “збився”, треба коректно закрити файл/стрім
            try:
                if self._stream:
                    self._stream.stop()
                    self._stream.close()
            except Exception:
                pass
            try:
                if self._sf:
                    self._sf.flush()
                    self._sf.close()
            except Exception:
                pass
            self._stream = None
            self._sf = None
            return

        self._running = False
        try:
            if self._stream:
                self._stream.stop()
                self._stream.close()
        finally:
            self._stream = None
        try:
            if self._sf:
                self._sf.flush()
                self._sf.close()
        finally:
            self._sf = None


# -------------------- Діалог налаштувань --------------------

class SettingsDialog(tk.Toplevel):
    def __init__(self, parent, settings: Settings):
        super().__init__(parent)
        self.title("Налаштування")
        self.resizable(False, False)
        self.settings = settings
        self.result = None

        pad = 10
        frm = ttk.Frame(self, padding=pad)
        frm.grid(row=0, column=0)

        ttk.Label(frm, text="Папка збереження:").grid(row=0, column=0, sticky="w")
        self.var_dir = tk.StringVar(value=self.settings.output_dir)
        ttk.Entry(frm, textvariable=self.var_dir, width=48).grid(row=1, column=0, sticky="we", pady=(4, 0))
        ttk.Button(frm, text="Обрати…", command=self.pick_dir).grid(row=1, column=1, padx=(8, 0))

        ttk.Label(frm, text="Частота (Hz):").grid(row=2, column=0, sticky="w", pady=(10, 0))
        self.var_sr = tk.StringVar(value=str(self.settings.sample_rate))
        ttk.Entry(frm, textvariable=self.var_sr, width=10).grid(row=2, column=1, sticky="w", pady=(10, 0))

        ttk.Label(frm, text="Канали (1 або 2):").grid(row=3, column=0, sticky="w", pady=(6, 0))
        self.var_ch = tk.StringVar(value=str(self.settings.channels))
        ttk.Entry(frm, textvariable=self.var_ch, width=10).grid(row=3, column=1, sticky="w", pady=(6, 0))

        ttk.Label(frm, text="MP3 bitrate:").grid(row=4, column=0, sticky="w", pady=(10, 0))
        self.var_br = tk.StringVar(value=self.settings.mp3_bitrate)
        ttk.Combobox(frm, textvariable=self.var_br, state="readonly",
                     values=["128k", "160k", "192k", "256k", "320k"], width=8).grid(row=4, column=1, sticky="w", pady=(10, 0))

        self.var_proc = tk.BooleanVar(value=self.settings.enable_processing)
        ttk.Checkbutton(frm, text="Вирівнювати/підсилювати гучність (рекомендовано)",
                        variable=self.var_proc).grid(row=5, column=0, columnspan=2, sticky="w", pady=(10, 0))

        self.var_keep = tk.BooleanVar(value=self.settings.keep_temp_wav)
        ttk.Checkbutton(frm, text="Не видаляти temp WAV після успішного MP3",
                        variable=self.var_keep).grid(row=6, column=0, columnspan=2, sticky="w", pady=(6, 0))

        btns = ttk.Frame(frm)
        btns.grid(row=7, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(btns, text="Зберегти", command=self.on_ok).grid(row=0, column=0, padx=(0, 8))
        ttk.Button(btns, text="Скасувати", command=self.on_cancel).grid(row=0, column=1)

        self.transient(parent)
        self.grab_set()
        self.protocol("WM_DELETE_WINDOW", self.on_cancel)

    def pick_dir(self):
        out = filedialog.askdirectory(initialdir=self.var_dir.get(), title="Оберіть папку для записів")
        if out:
            self.var_dir.set(out)

    def on_ok(self):
        try:
            sr = int(self.var_sr.get().strip())
            ch = int(self.var_ch.get().strip())
            if sr < 8000 or sr > 192000:
                raise ValueError("Частота має бути в межах 8000..192000.")
            if ch not in (1, 2):
                raise ValueError("Канали: тільки 1 або 2.")
            out_dir = self.var_dir.get().strip()
            if not out_dir:
                raise ValueError("Папка збереження порожня.")
            br = self.var_br.get().strip()
            if not re.fullmatch(r"\d+k", br):
                raise ValueError("Bitrate має бути типу 192k.")
        except Exception as e:
            messagebox.showerror("Налаштування", str(e), parent=self)
            return

        self.settings.output_dir = out_dir
        self.settings.sample_rate = sr
        self.settings.channels = ch
        self.settings.mp3_bitrate = br
        self.settings.enable_processing = bool(self.var_proc.get())
        self.settings.keep_temp_wav = bool(self.var_keep.get())

        self.result = True
        self.destroy()

    def on_cancel(self):
        self.result = None
        self.destroy()


# -------------------- GUI --------------------

class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_NAME)
        self.resizable(False, False)

        self.settings = Settings.load()

        self.recorder: FileRecorder | None = None
        self.current_pib: str | None = None
        self.record_start_ts: float | None = None
        self.current_wav_path: str | None = None

        self._devices: list[tuple[int, str]] = []

        self._build_ui()
        self._reload_devices(select_from_settings=True)
        self._update_labels()

        self.bind_all("<space>", self._on_space)

        # На старті — якщо є незавершені WAV
        self.after(200, self._check_leftover_temp_files)

        self._poll_level_meter()

    def _build_ui(self):
        pad = 10
        frm = ttk.Frame(self, padding=pad)
        frm.grid(row=0, column=0)

        ttk.Label(frm, text="Мікрофон:").grid(row=0, column=0, sticky="w")
        self.cmb_device = ttk.Combobox(frm, state="readonly", width=50)
        self.cmb_device.grid(row=0, column=1, sticky="we", padx=(6, 6))
        self.btn_refresh = ttk.Button(frm, text="⟳", width=3, command=self._reload_devices)
        self.btn_refresh.grid(row=0, column=2, sticky="e")
        self.cmb_device.bind("<<ComboboxSelected>>", self.on_device_selected)

        self.lbl_path = ttk.Label(frm, text="")
        self.lbl_path.grid(row=1, column=0, columnspan=3, sticky="w", pady=(8, 0))

        self.meter = ttk.Progressbar(frm, orient="horizontal", length=460, mode="determinate", maximum=100)
        self.meter.grid(row=2, column=0, columnspan=3, pady=(10, 6), sticky="we")

        self.lbl_status = ttk.Label(frm, text="Готово", font=("Segoe UI", 10))
        self.lbl_status.grid(row=3, column=0, columnspan=3, sticky="w")

        self.btn_record = ttk.Button(frm, text="● Запис", command=self.on_start_record)
        self.btn_record.grid(row=4, column=0, padx=(0, 8), pady=(10, 0))

        self.btn_stop = ttk.Button(frm, text="■ Стоп", command=self.on_stop_record, state="disabled")
        self.btn_stop.grid(row=4, column=1, padx=(0, 8), pady=(10, 0), sticky="w")

        self.btn_settings = ttk.Button(frm, text="⚙ Налаштування", command=self.on_settings)
        self.btn_settings.grid(row=4, column=2, pady=(10, 0), sticky="e")

        self.btn_recover = ttk.Button(frm, text="🛟 Відновити незбережені", command=self.on_recover)
        self.btn_recover.grid(row=5, column=0, columnspan=3, sticky="we", pady=(10, 0))

        self.lbl_hint = ttk.Label(frm, text="Space = старт/стоп. Запис пишеться у _temp одразу (захист від втрати).")
        self.lbl_hint.grid(row=6, column=0, columnspan=3, sticky="w", pady=(8, 0))

    def _update_labels(self, status_text: str | None = None):
        self.lbl_path.config(text=f"Папка збереження: {self.settings.output_dir}")
        if status_text is not None:
            self.lbl_status.config(text=status_text)
            return
        if self.recorder and self.recorder.running:
            elapsed = int(time.time() - (self.record_start_ts or time.time()))
            self.lbl_status.config(text=f"Запис йде… {elapsed} с (WAV у _temp)")
        else:
            self.lbl_status.config(text="Готово")

    def _reload_devices(self, select_from_settings=False):
        self._devices = list_input_devices()
        if not self._devices:
            self.cmb_device["values"] = ["(Не знайдено жодного мікрофона)"]
            self.cmb_device.current(0)
            self.cmb_device.config(state="disabled")
            return

        values = [f"{idx}: {name}" for idx, name in self._devices]
        self.cmb_device.config(state="readonly")
        self.cmb_device["values"] = values

        target_idx = None
        if select_from_settings and self.settings.device_index is not None:
            if any(i == self.settings.device_index for i, _ in self._devices):
                target_idx = self.settings.device_index

        if target_idx is None:
            target_idx = self._devices[0][0]

        for pos, (idx, _) in enumerate(self._devices):
            if idx == target_idx:
                self.cmb_device.current(pos)
                break

        self._commit_selected_device()

    def _commit_selected_device(self):
        pos = self.cmb_device.current()
        if pos < 0 or pos >= len(self._devices):
            return
        idx, name = self._devices[pos]
        self.settings.device_index = idx
        self.settings.device_name = name
        self.settings.save()

    def on_device_selected(self, event=None):
        if self.recorder and self.recorder.running:
            return
        self._commit_selected_device()
        self._update_labels("Мікрофон обрано.")

    def on_settings(self):
        if self.recorder and self.recorder.running:
            messagebox.showinfo(APP_NAME, "Зупиніть запис перед зміною налаштувань.")
            return
        dlg = SettingsDialog(self, self.settings)
        if dlg.result:
            self.settings.save()
            self._update_labels("Налаштування збережено.")
            self._check_leftover_temp_files()

    def _on_space(self, event):
        if self.recorder and self.recorder.running:
            self.on_stop_record()
        else:
            self.on_start_record()
        return "break"

    def on_start_record(self):
        if self.recorder and self.recorder.running:
            return

        if not ffmpeg_exists():
            messagebox.showerror(
                APP_NAME,
                "ffmpeg не знайдено.\nДодайте C:\\ffmpeg\\bin у PATH і перезапустіть програму.\n\nПеревірка: ffmpeg -version"
            )
            return

        if not self._devices:
            messagebox.showerror(APP_NAME, "Мікрофони не знайдені.")
            return

        pib = simpledialog.askstring(APP_NAME, "Введіть ПІБ кого записують:")
        pib = sanitize_filename(pib or "")
        if pib == "Без_імені":
            if not messagebox.askyesno(APP_NAME, "ПІБ порожній. Записати як 'Без_імені'?"):
                return

        os.makedirs(self.settings.output_dir, exist_ok=True)
        os.makedirs(temp_dir_for(self.settings.output_dir), exist_ok=True)

        self.current_pib = pib
        self._commit_selected_device()

        # Створюємо temp WAV, який переживе падіння
        d = today_iso()
        t = now_hhmmss()
        temp_name = sanitize_filename(f"INPROGRESS - {pib} - {d} - {t}.wav")
        wav_path = os.path.join(temp_dir_for(self.settings.output_dir), temp_name)
        wav_path = ensure_unique_path(wav_path)

        self.current_wav_path = wav_path
        self.recorder = FileRecorder(
            sample_rate=self.settings.sample_rate,
            channels=self.settings.channels,
            device_index=self.settings.device_index,
            wav_path=wav_path,
        )

        try:
            self.recorder.start()
        except Exception as e:
            messagebox.showerror(APP_NAME, str(e))
            self.recorder = None
            self.current_pib = None
            self.current_wav_path = None
            return

        self.record_start_ts = time.time()

        self.btn_record.config(state="disabled")
        self.btn_stop.config(state="normal")
        self.btn_settings.config(state="disabled")
        self.cmb_device.config(state="disabled")
        self.btn_refresh.config(state="disabled")
        self.btn_recover.config(state="disabled")

        self._update_labels(f"Запис стартував. Temp WAV: {os.path.basename(wav_path)}")

    def on_stop_record(self):
        if not (self.recorder and self.current_wav_path):
            return

        # зупиняємо потоковий запис (закриває WAV)
        self.recorder.stop()

        self.btn_record.config(state="normal")
        self.btn_stop.config(state="disabled")
        self.btn_settings.config(state="normal")
        self.cmb_device.config(state="readonly")
        self.btn_refresh.config(state="normal")
        self.btn_recover.config(state="normal")

        wav_path = self.current_wav_path

        # якщо файл раптом не створився/порожній
        if (not os.path.exists(wav_path)) or (os.path.getsize(wav_path) < 1024):
            self.meter["value"] = 0
            self._update_labels("Запис порожній/не створився. Перевірте мікрофон.")
            messagebox.showwarning(APP_NAME, "Запис порожній або WAV не створився. Перевірте мікрофон/доступ.")
            self._cleanup_after_stop()
            return

        # Пишемо MP3 у основну папку
        d = today_iso()
        base_name = sanitize_filename(f"{self.current_pib} - {d}")
        mp3_path = ensure_unique_path(os.path.join(self.settings.output_dir, base_name + ".mp3"))

        try:
            self._convert_wav_to_mp3(wav_path, mp3_path)
        except Exception as e:
            # ВАЖЛИВО: WAV лишається як аварійний
            messagebox.showerror(
                APP_NAME,
                f"MP3 не збережено (помилка конвертації).\n"
                f"Сирий WAV лишився у _temp:\n{wav_path}\n\nДеталі:\n{e}"
            )
            self._update_labels("Конвертація впала. WAV збережено у _temp.")
            self._cleanup_after_stop()
            self._check_leftover_temp_files()
            return

        # Успіх
        self._update_labels(f"Збережено: {os.path.basename(mp3_path)}")
        messagebox.showinfo(APP_NAME, f"Файл збережено:\n{mp3_path}")

        if not self.settings.keep_temp_wav:
            try:
                os.remove(wav_path)
            except Exception:
                pass

        self.meter["value"] = 0
        self._cleanup_after_stop()
        self._check_leftover_temp_files()

    def _cleanup_after_stop(self):
        self.recorder = None
        self.current_pib = None
        self.record_start_ts = None
        self.current_wav_path = None

    def _convert_wav_to_mp3(self, wav_path: str, mp3_path: str):
        af = build_ffmpeg_filter(self.settings.enable_processing)

        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", wav_path]
        if af:
            cmd += ["-af", af]
        cmd += ["-codec:a", "libmp3lame", "-b:a", self.settings.mp3_bitrate, mp3_path]

        p = subprocess.run(cmd, capture_output=True, text=True)
        if p.returncode != 0:
            raise RuntimeError(p.stderr.strip() or "Невідома помилка ffmpeg.")

    def _poll_level_meter(self):
        if self.recorder and self.recorder.running:
            last = None
            try:
                while True:
                    last = self.recorder.level_queue.get_nowait()
            except queue.Empty:
                pass
            if last is not None:
                self.meter["value"] = last
            self._update_labels()
        self.after(80, self._poll_level_meter)

    def _check_leftover_temp_files(self):
        td = temp_dir_for(self.settings.output_dir)
        count = 0
        if os.path.isdir(td):
            for fn in os.listdir(td):
                if fn.lower().endswith(".wav"):
                    count += 1
        if count > 0:
            self.btn_recover.config(text=f"🛟 Відновити незбережені ({count})", state="normal")
        else:
            self.btn_recover.config(text="🛟 Відновити незбережені", state="disabled")

    def on_recover(self):
        if not ffmpeg_exists():
            messagebox.showerror(APP_NAME, "ffmpeg не знайдено. Відновлення неможливе без ffmpeg.")
            return

        td = temp_dir_for(self.settings.output_dir)
        if not os.path.isdir(td):
            self._check_leftover_temp_files()
            return

        wavs = [os.path.join(td, f) for f in os.listdir(td) if f.lower().endswith(".wav")]
        if not wavs:
            self._check_leftover_temp_files()
            return

        if not messagebox.askyesno(APP_NAME, f"Знайдено {len(wavs)} WAV у _temp.\nКонвертувати у MP3?"):
            return

        ok = 0
        fail = 0
        for wav_path in wavs:
            # Назву mp3 беремо з WAV (без INPROGRESS) + дата/час вже там є
            base = os.path.splitext(os.path.basename(wav_path))[0]
            base = base.replace("INPROGRESS - ", "").strip()
            base = sanitize_filename(base)
            mp3_path = ensure_unique_path(os.path.join(self.settings.output_dir, base + ".mp3"))

            try:
                self._convert_wav_to_mp3(wav_path, mp3_path)
                ok += 1
                if not self.settings.keep_temp_wav:
                    try:
                        os.remove(wav_path)
                    except Exception:
                        pass
            except Exception:
                fail += 1

        self._check_leftover_temp_files()
        messagebox.showinfo(APP_NAME, f"Відновлення завершено.\nУспішно: {ok}\nПомилок: {fail}")


if __name__ == "__main__":
    App().mainloop()
