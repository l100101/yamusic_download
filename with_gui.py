#!/usr/bin/env python3
"""Yandex Music playlist downloader with a Tkinter GUI."""

import queue
import re
import threading
import traceback
from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import requests
from mutagen.easyid3 import EasyID3
from mutagen.id3 import ID3, APIC, ID3NoHeaderError
from mutagen.mp3 import MP3
from yandex_music import Client


MAX_WORKERS = 3


def safe_name(name: str, max_length: int = 100) -> str:
    name = re.sub(r'[\\/*?:"<>|]', "_", name)
    name = re.sub(r"[\x00-\x1f]", "", name).rstrip(" .")
    return (name or "Unknown")[:max_length]


def get_track_metadata(track):
    artists = track.artists or []
    albums = track.albums or []
    artist = artists[0].name if artists else "Unknown Artist"
    album = albums[0].title if albums else "Unknown Album"
    title = track.title or "Unknown Track"
    return safe_name(artist), safe_name(album), safe_name(title)


def add_tags(file_path: Path, track, log):
    """Write ID3 metadata and cover. Tag failures are logged, not fatal."""
    try:
        # Validate that Mutagen can parse the downloaded audio.
        MP3(file_path)

        try:
            tags = EasyID3(file_path)
        except ID3NoHeaderError:
            ID3().save(file_path)
            tags = EasyID3(file_path)

        tags["title"] = track.title or "Unknown Track"
        artists = track.artists or []
        tags["artist"] = ", ".join(
            artist.name for artist in artists if getattr(artist, "name", None)
        ) or "Unknown Artist"

        albums = track.albums or []
        if albums:
            album = albums[0]
            tags["album"] = album.title or "Unknown Album"
            if album.year:
                tags["date"] = str(album.year)

        tags.save()

        if track.cover_uri:
            cover_url = "https://" + track.cover_uri.replace("%%", "400x400")
            response = requests.get(cover_url, timeout=(5, 20))
            response.raise_for_status()

            id3 = ID3(file_path)
            id3.delall("APIC")
            id3.add(APIC(
                encoding=3,
                mime=response.headers.get("Content-Type", "image/jpeg").split(";")[0],
                type=3,
                desc="Cover",
                data=response.content,
            ))
            id3.save()
    except Exception as exc:
        log(f"Tag error [{getattr(track, 'id', 'unknown')}]: "
            f"{type(exc).__name__}: {exc}")


def download_track(short_track, root: Path, log, stop_event=None):
    if stop_event is not None and stop_event.is_set():
        raise CancelledError()

    track = short_track.track if getattr(short_track, "track", None) else short_track.fetch_track()
    if track is None:
        raise ValueError("Не удалось получить объект трека")

    artist, album, title = get_track_metadata(track)
    album_dir = root / artist / album
    album_dir.mkdir(parents=True, exist_ok=True)

    track_id = str(track.id)
    filename = f"{title}_{track_id}.mp3"
    file_path = album_dir / filename

    # Keep paths manageable on Windows.
    max_path_length = 240
    if len(str(file_path)) > max_path_length:
        available = max_path_length - len(str(album_dir)) - len(track_id) - len("_.mp3")
        if available < 1:
            raise ValueError(f"Слишком длинный путь: {file_path}")
        file_path = album_dir / f"{title[:available]}_{track_id}.mp3"

    if stop_event is not None and stop_event.is_set():
        raise CancelledError()
    if file_path.exists() and file_path.stat().st_size > 0:
        return "Пропущен (уже существует)", file_path

    track.download(str(file_path))
    if stop_event is not None and stop_event.is_set():
        if file_path.exists():
            try:
                file_path.unlink()
            except OSError:
                pass
        raise CancelledError()

    if not file_path.exists() or file_path.stat().st_size == 0:
        raise IOError(f"Файл не скачан или пуст: {file_path}")

    if stop_event is not None and stop_event.is_set():
        try:
            file_path.unlink()
        except OSError:
            pass
        raise CancelledError()

    add_tags(file_path, track, log)
    if stop_event is not None and stop_event.is_set():
        try:
            file_path.unlink()
        except OSError:
            pass
        raise CancelledError()
    return "Скачан", file_path


class DownloaderGUI:
    def __init__(self, root):
        self.root = root
        self.root.title("Yandex Music Downloader")
        self.root.geometry("760x620")
        self.root.minsize(650, 520)

        self.events = queue.Queue()
        self.worker_thread = None
        self.is_running = False
        self.stop_event = threading.Event()

        self.token_var = tk.StringVar()
        self.playlist_var = tk.StringVar(value="likes")
        self.folder_var = tk.StringVar(value=str(Path.home() / "Music" / "Yandex Music"))
        self.status_var = tk.StringVar(value="Готов к запуску")
        self.progress_var = tk.DoubleVar(value=0)

        self._build_ui()
        self.root.after(100, self._poll_events)

    def _paste_token(self, event=None):
        """Вставка токена из системного буфера обмена."""
        try:
            clipboard = self.root.clipboard_get()

            if self.token_entry.selection_present():
                self.token_entry.delete(
                    self.token_entry.index(tk.SEL_FIRST),
                    self.token_entry.index(tk.SEL_LAST)
                )

            self.token_entry.insert(tk.INSERT, clipboard)

        except tk.TclError:
            pass

        self.token_entry.focus_set()
        return "break"


    def _copy_token(self, event=None):
        """Копирование выделенного токена."""
        try:
            if self.token_entry.selection_present():
                selected = self.token_entry.selection_get()

                self.root.clipboard_clear()
                self.root.clipboard_append(selected)
                self.root.update_idletasks()

        except tk.TclError:
            pass

        return "break"


    def _cut_token(self, event=None):
        """Вырезание выделенного текста."""
        self._copy_token()

        try:
            if self.token_entry.selection_present():
                self.token_entry.delete(
                    tk.SEL_FIRST,
                    tk.SEL_LAST
                )
        except tk.TclError:
            pass

        return "break"


    def _select_all_token(self, event=None):
        """Выделение всего токена."""
        self.token_entry.focus_set()
        self.token_entry.selection_range(0, tk.END)
        self.token_entry.icursor(tk.END)

        return "break"


    def _show_token_menu(self, event):
        """Контекстное меню по правому клику."""
        self.token_entry.focus_set()

        try:
            self.token_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.token_menu.grab_release()


    def _toggle_token_visibility(self):
        """Показать или скрыть токен."""
        self.show_token = not self.show_token

        if self.show_token:
            self.token_entry.configure(show="")
            self.show_token_button.configure(text="Скрыть")
        else:
            self.token_entry.configure(show="•")
            self.show_token_button.configure(text="Показать")

    def _build_ui(self):
        main = ttk.Frame(self.root, padding=14)
        main.pack(fill="both", expand=True)
        main.columnconfigure(1, weight=1)
        main.rowconfigure(7, weight=1)

        ttk.Label(main, text="Токен Яндекс Музыки:").grid(
            row=0, column=0, sticky="w", pady=5
        )

        token_row = ttk.Frame(main)
        token_row.grid(row=0, column=1, sticky="ew", pady=5)
        token_row.columnconfigure(0, weight=1)

        self.token_entry = ttk.Entry(
            token_row,
            textvariable=self.token_var,
            show="•"
        )
        self.token_entry.grid(row=0, column=0, sticky="ew")

        self.show_token = False

        self.show_token_button = ttk.Button(
            token_row,
            text="Показать",
            width=11,
            command=self._toggle_token_visibility
        )
        self.show_token_button.grid(row=0, column=1, padx=(5, 0))

        # Обработка клавиатуры
        self.token_entry.bind("<Control-v>", self._paste_token)
        self.token_entry.bind("<Control-V>", self._paste_token)
        self.token_entry.bind("<Shift-Insert>", self._paste_token)

        self.token_entry.bind("<Control-c>", self._copy_token)
        self.token_entry.bind("<Control-C>", self._copy_token)

        self.token_entry.bind("<Control-x>", self._cut_token)
        self.token_entry.bind("<Control-X>", self._cut_token)

        self.token_entry.bind("<Control-a>", self._select_all_token)
        self.token_entry.bind("<Control-A>", self._select_all_token)

        # Контекстное меню
        self.token_menu = tk.Menu(self.root, tearoff=0)
        self.token_menu.add_command(
            label="Вставить",
            command=self._paste_token
        )
        self.token_menu.add_command(
            label="Копировать",
            command=self._copy_token
        )
        self.token_menu.add_command(
            label="Вырезать",
            command=self._cut_token
        )
        self.token_menu.add_separator()
        self.token_menu.add_command(
            label="Выделить всё",
            command=self._select_all_token
        )

        self.token_entry.bind("<Button-3>", self._show_token_menu)

        ttk.Label(main, text="Плейлист:").grid(row=1, column=0, sticky="w", pady=5)
        ttk.Entry(main, textvariable=self.playlist_var).grid(row=1, column=1, sticky="ew", pady=5)
        ttk.Label(
            main,
            text="Введите likes для понравившихся треков или точное название своего плейлиста.",
            wraplength=560,
        ).grid(row=2, column=1, sticky="w", pady=(0, 7))

        ttk.Label(main, text="Папка сохранения:").grid(row=3, column=0, sticky="w", pady=5)
        folder_row = ttk.Frame(main)
        folder_row.grid(row=3, column=1, sticky="ew", pady=5)
        folder_row.columnconfigure(0, weight=1)
        ttk.Entry(folder_row, textvariable=self.folder_var).grid(row=0, column=0, sticky="ew")
        ttk.Button(folder_row, text="Обзор…", command=self._choose_folder).grid(row=0, column=1, padx=(8, 0))

        controls = ttk.Frame(main)
        controls.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(10, 4))
        self.start_button = ttk.Button(controls, text="Начать скачивание", command=self._start)
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(
            controls,
            text="Остановить",
            command=self._stop,
            state="disabled",
        )
        self.stop_button.pack(side="left", padx=(8, 0))
        ttk.Label(controls, textvariable=self.status_var).pack(side="left", padx=12)

        self.progress = ttk.Progressbar(main, variable=self.progress_var, maximum=100, mode="determinate")
        self.progress.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(4, 10))

        ttk.Label(main, text="Журнал:").grid(row=6, column=0, columnspan=2, sticky="w")
        self.log_text = tk.Text(main, height=16, wrap="word", state="disabled")
        self.log_text.grid(row=7, column=0, columnspan=2, sticky="nsew", pady=(4, 0))
        scrollbar = ttk.Scrollbar(main, orient="vertical", command=self.log_text.yview)
        scrollbar.grid(row=7, column=2, sticky="ns", pady=(4, 0))
        self.log_text.configure(yscrollcommand=scrollbar.set)

    def _choose_folder(self):
        selected = filedialog.askdirectory(initialdir=self.folder_var.get() or str(Path.home()))
        if selected:
            self.folder_var.set(selected)

    def _append_log(self, text):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", text.rstrip() + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _log_from_worker(self, text):
        self.events.put(("log", text))

    def _start(self):
        token = self.token_var.get()

        if not token.strip():
            messagebox.showwarning(
                "Нет токена",
                "Введите токен Яндекс Музыки."
            )
            return
        playlist_name = self.playlist_var.get().strip()
        folder_text = self.folder_var.get().strip()

        if not token:
            messagebox.showwarning("Нет токена", "Введите токен Яндекс Музыки.")
            return
        if not playlist_name:
            messagebox.showwarning("Нет плейлиста", "Введите likes или название плейлиста.")
            return
        if not folder_text:
            messagebox.showwarning("Нет папки", "Выберите папку для сохранения.")
            return

        if self.is_running:
            return

        root_dir = Path(folder_text).expanduser()
        self.is_running = True
        self.stop_event = threading.Event()
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.progress_var.set(0)
        self.status_var.set("Подключение…")
        self._append_log(f"Запуск. Плейлист: {playlist_name}; папка: {root_dir}")

        self.worker_thread = threading.Thread(
            target=self._download_job,
            args=(token, playlist_name, root_dir),
            daemon=True,
        )
        self.worker_thread.start()

    def _stop(self):
        if not self.is_running:
            return
        self.stop_event.set()
        self.stop_button.configure(state="disabled")
        self.status_var.set("Останавливается…")
        self._append_log("Остановка скачивания...")

    def _download_job(self, token, playlist_name, root_dir):
        try:
            root_dir.mkdir(parents=True, exist_ok=True)
            client = Client(token).init()
            try:
                username = client.me.account.first_name
            except Exception:
                username = "аккаунт подтверждён"
            self.events.put(("log", f"Авторизация успешна: {username}"))

            if playlist_name.casefold() == "likes":
                tracks = client.users_likes_tracks().tracks
            else:
                playlists = client.users_playlists_list()
                playlist = next((p for p in playlists if p.title == playlist_name), None)
                if playlist is None:
                    raise ValueError(
                        f"Плейлист «{playlist_name}» не найден. "
                        "Проверьте точное название и доступ аккаунта."
                    )
                tracks = playlist.fetch_tracks()

            total = len(tracks)
            self.events.put(("init", total))
            self.events.put(("log", f"Треков в плейлисте: {total}"))

            if total == 0:
                self.events.put(("done", "В плейлисте нет треков."))
                return

            completed = 0
            failed = 0
            with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
                futures = {}
                for short_track in tracks:
                    if self.stop_event.is_set():
                        break
                    future = executor.submit(
                        download_track,
                        short_track,
                        root_dir,
                        self._log_from_worker,
                        self.stop_event,
                    )
                    futures[future] = short_track

                if self.stop_event.is_set():
                    for future in futures:
                        future.cancel()

                for future in as_completed(futures):
                    if self.stop_event.is_set():
                        for pending_future in futures:
                            pending_future.cancel()
                    if future.cancelled():
                        continue
                    try:
                        result, path = future.result()
                        self.events.put(("log", f"{result}: {path}"))
                    except CancelledError:
                        continue
                    except Exception as exc:
                        failed += 1
                        self.events.put(("log", f"Ошибка: {type(exc).__name__}: {exc}"))
                    completed += 1
                    self.events.put(("progress", completed, total))

            if self.stop_event.is_set():
                self.events.put(("stopped", f"Скачивание остановлено. Обработано: {completed}; ошибок: {failed}."))
            else:
                self.events.put(("done", f"Готово. Обработано: {completed}; ошибок: {failed}."))
        except Exception as exc:
            self.events.put(("fatal", f"{type(exc).__name__}: {exc}"))
            self.events.put(("log", traceback.format_exc()))
        finally:
            self.events.put(("finished",))

    def _poll_events(self):
        try:
            while True:
                event = self.events.get_nowait()
                kind = event[0]
                if kind == "log":
                    self._append_log(event[1])
                elif kind == "init":
                    total = event[1]
                    self.progress.configure(maximum=max(total, 1))
                    self.progress_var.set(0)
                    self.status_var.set(f"0 / {total}")
                elif kind == "progress":
                    done, total = event[1], event[2]
                    self.progress_var.set(done)
                    self.status_var.set(f"{done} / {total}")
                elif kind == "done":
                    self._append_log(event[1])
                    self.status_var.set("Завершено")
                elif kind == "stopped":
                    self._append_log(event[1])
                    self.status_var.set("Остановлено")
                elif kind == "fatal":
                    self._append_log("Критическая ошибка: " + event[1])
                    self.status_var.set("Ошибка")
                elif kind == "finished":
                    self.is_running = False
                    self.start_button.configure(state="normal")
                    self.stop_button.configure(state="disabled")
        except queue.Empty:
            pass
        self.root.after(100, self._poll_events)


def main():
    root = tk.Tk()
    DownloaderGUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
