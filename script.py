#!/usr/bin/env python3

import traceback
import argparse
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
from mutagen.easyid3 import EasyID3
from mutagen.id3 import ID3, APIC
from mutagen.mp3 import MP3
from tqdm import tqdm
from yandex_music import Client


MAX_WORKERS = 3
from pathlib import Path

# Папка music рядом со скриптом
music_root = Path(__file__).resolve().parent / "music"
lock = threading.Lock()


def safe_name(name: str, max_length: int = 100) -> str:
    name = re.sub(r'[\\/*?:"<>|]', "_", name)
    name = re.sub(r'[\x00-\x1f]', "", name)
    name = name.rstrip(" .")

    if not name:
        name = "Unknown"

    return name[:max_length]
    
    
from mutagen.id3 import ID3, APIC, ID3NoHeaderError
from mutagen.easyid3 import EasyID3
from mutagen.mp3 import MP3
import requests


def add_tags(file_path, track):
    try:
        # Проверяем, что файл действительно является MP3
        audio = MP3(file_path)

        # Читаем ID3-теги, если они есть
        try:
            tags = EasyID3(file_path)

        except ID3NoHeaderError:
            # Если ID3-заголовка нет, создаём его
            ID3().save(file_path)

            tags = EasyID3(file_path)

        tags["title"] = track.title or "Unknown Track"

        artists = track.artists or []
        tags["artist"] = ", ".join(
            artist.name for artist in artists
        ) or "Unknown Artist"

        albums = track.albums or []

        if albums:
            album = albums[0]
            tags["album"] = album.title or "Unknown Album"

            if album.year:
                tags["date"] = str(album.year)

        tags.save()

        # Загружаем обложку
        if track.cover_uri:
            cover_url = (
                "https://"
                + track.cover_uri.replace("%%", "400x400")
            )

            response = requests.get(
                cover_url,
                timeout=(5, 20)
            )
            response.raise_for_status()

            # Добавляем обложку в ID3
            id3 = ID3(file_path)

            id3.add(
                APIC(
                    encoding=3,
                    mime="image/jpeg",
                    type=3,
                    desc="Cover",
                    data=response.content,
                )
            )

            id3.save()

    except Exception as e:
        with lock:
            print(
                f"\nTag error [{getattr(track, 'id', 'unknown')}]: "
                f"{type(e).__name__}: {e}"
            )
            
            
def get_track_metadata(track):
    artists = track.artists or []
    albums = track.albums or []

    artist = artists[0].name if artists else "Unknown Artist"
    album = albums[0].title if albums else "Unknown Album"
    title = track.title or "Unknown Track"

    return (
        safe_name(artist),
        safe_name(album),
        safe_name(title),
    )
    
# def download_track(short_track, progress):

    # try:
        # track = short_track.track if short_track.track else short_track.fetch_track()

        # artist = safe_name(track.artists[0].name)
        # album = safe_name(track.albums[0].title)
        # title = safe_name(track.title)

        # artist_dir = music_root / artist
        # album_dir = artist_dir / album

        # album_dir.mkdir(parents=True, exist_ok=True)

        # filename = f"{title}_{track.id}.mp3"
        # file_path = album_dir / filename

        # if file_path.exists():
            # progress.update(1)
            # return

        # track.download(file_path)

        # add_tags(file_path, track)

    # except Exception as e:
        # with lock:
            # print("Error:", e)

    # progress.update(1)

def download_track(short_track, progress):
    track = None
    file_path = None

    try:
        # Получаем полный объект трека
        track = (
            short_track.track
            if short_track.track
            else short_track.fetch_track()
        )

        if track is None:
            raise ValueError("Не удалось получить объект трека")

        # Получаем безопасные метаданные
        artist, album, title = get_track_metadata(track)

        artist_dir = music_root / artist
        album_dir = artist_dir / album

        # Создаём папку альбома
        album_dir.mkdir(parents=True, exist_ok=True)

        # Формируем имя файла
        track_id = str(track.id)

        filename = f"{title}_{track_id}.mp3"

        file_path = album_dir / filename

        # Ограничиваем длину полного пути
        max_path_length = 240

        if len(str(file_path)) > max_path_length:
            available_length = (
                max_path_length
                - len(str(album_dir))
                - len(track_id)
                - len("_.mp3")
            )

            if available_length < 1:
                raise ValueError(
                    f"Слишком длинный путь: {file_path}"
                )

            filename = (
                f"{title[:available_length]}_{track_id}.mp3"
            )

            file_path = album_dir / filename

        # Повторно проверяем директорию перед загрузкой
        album_dir.mkdir(parents=True, exist_ok=True)

        # Если файл уже скачан, пропускаем
        if file_path.exists() and file_path.stat().st_size > 0:
            return

        # Скачиваем
        track.download(str(file_path))

        # Проверяем результат загрузки
        if not file_path.exists():
            raise FileNotFoundError(
                f"Файл не создан: {file_path}"
            )

        if file_path.stat().st_size == 0:
            raise IOError(
                f"Скачан пустой файл: {file_path}"
            )

        # Добавляем теги
        add_tags(file_path, track)

    except Exception as e:
        with lock:
            print(
                f"\nError: {type(e).__name__}: {e}"
            )

            traceback.print_exc()

    finally:
        progress.update(1)
        
def main():

    parser = argparse.ArgumentParser()

    parser.add_argument("playlist", choices=("likes", "user"))
    parser.add_argument("--playlist-name")
    parser.add_argument("--token", required=True)

    args = parser.parse_args()

    client = Client(args.token).init()

    print("User:", client.me.account.first_name)

    if args.playlist == "likes":

        tracks = client.users_likes_tracks().tracks

    else:

        playlists = client.users_playlists_list()

        playlist = next(
            (p for p in playlists if p.title == args.playlist_name),
            None,
        )

        if playlist is None:
            print("Playlist not found")
            sys.exit(1)

        tracks = playlist.fetch_tracks()

    total = len(tracks)

    print("Tracks:", total)

    progress = tqdm(total=total, unit="track")

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:

        for short_track in tracks:
            executor.submit(download_track, short_track, progress)

    progress.close()

    print("Download finished")


if __name__ == "__main__":
    main()