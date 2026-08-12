"""
Music Downloader для Spotify, Яндекс.Музыки и SoundCloud
Требует установленных зависимостей: pip install spotdl scdl yandex-music mutagen requests
Также нужен FFmpeg в PATH.
"""

import subprocess
import os
import re
import shutil
import sys
import requests
import json
from yandex_music import Client
from mutagen import File
from mutagen.id3 import ID3, APIC, TIT2, TPE1, TALB, TDRC, TRCK
from mutagen.mp4 import MP4, MP4Cover
from mutagen.flac import FLAC, Picture


# ==================== ПРОВЕРКИ ====================

def check_ffmpeg():
    """Проверяет наличие FFmpeg в системе."""
    if shutil.which("ffmpeg") is None:
        print("❌ FFmpeg не найден!")
        print("   Скачайте с https://ffmpeg.org/download.html и добавьте папку bin в PATH.")
        return False
    return True


def check_tool(tool_name, install_cmd):
    """Проверяет наличие утилиты в PATH."""
    if shutil.which(tool_name) is None:
        print(f"❌ Утилита '{tool_name}' не найдена.")
        print(f"   Установите: {install_cmd}")
        return False
    return True


# ==================== АВТОРИЗАЦИЯ ЯНДЕКС ====================

def get_yandex_token():
    """
    Получает OAuth-токен для Яндекс.Музыки.
    Сохраняет его в файл token.json и переиспользует при следующих запусках.
    """
    token_file = 'token.json'

    # Пробуем прочитать сохранённый токен
    if os.path.exists(token_file):
        with open(token_file, 'r', encoding='utf-8') as f:
            data = json.load(f)
            token = data.get('access_token')
            if token:
                print("✅ Используем сохранённый токен.")
                return token

    # Пытаемся использовать Device Flow (если доступен)
    if hasattr(Client, 'device_auth'):
        print("🔄 Запускаем авторизацию через Device Flow...")
        try:
            token_obj = Client.device_auth()
            token = token_obj.access_token
            with open(token_file, 'w', encoding='utf-8') as f:
                json.dump({'access_token': token}, f)
            print("✅ Токен получен и сохранён в token.json")
            return token
        except Exception as e:
            print(f"❌ Ошибка при получении токена через Device Flow: {e}")

    # --- Ручной ввод токена (как fallback) ---
    print("Пожалуйста, получите OAuth-токен вручную:")
    print(
        "1. Перейдите по ссылке: https://oauth.yandex.ru/authorize?response_type=token&client_id=23cabbbdc6cd418abb4b39c32c41195d")
    print("2. Авторизуйтесь и скопируйте access_token из адресной строки.")
    token = input("Введите токен: ").strip()
    if not token:
        print("❌ Токен не введён.")
        return None

    with open(token_file, 'w', encoding='utf-8') as f:
        json.dump({'access_token': token}, f)
    print("✅ Токен сохранён в token.json")
    return token

# ==================== ФУНКЦИИ ЗАГРУЗКИ ====================

def download_spotify(url, output_dir='.'):
    """
    Скачивает с Spotify через spotDL. Источник – YouTube.
    """
    print(f"\n--- Скачивание с Spotify: {url} ---")
    if not check_tool("spotdl", "pip install spotdl"):
        return []

    abs_output = os.path.abspath(output_dir)
    os.makedirs(abs_output, exist_ok=True)

    command = [
        "spotdl", "download", url,
        "--output", abs_output,
        "--bitrate", "320k"
    ]
    try:
        subprocess.run(command, check=True, text=True)
    except subprocess.CalledProcessError as e:
        print(f"Ошибка spotDL: {e}")
        return []

    downloaded = []
    for f in os.listdir(abs_output):
        if f.lower().endswith(('.mp3', '.flac', '.m4a', '.opus', '.ogg', '.wav')):
            downloaded.append(os.path.join(abs_output, f))
    if not downloaded:
        print("⚠️ Не найдено скачанных файлов.")
    return downloaded


def download_track(track, output_dir, token):
    """
    Скачивает полную версию трека с Яндекс.Музыки с использованием прямого URL.
    Встраивает метаданные и обложку (поддерживает MP3, M4A, FLAC).
    """
    try:
        # --- 1. Метаданные ---
        title = track.title
        artists = ', '.join([artist.name for artist in track.artists])
        album = track.albums[0].title if track.albums else ''
        year = track.albums[0].year if track.albums and track.albums[0].year else ''
        track_number = track.track_number if hasattr(track, 'track_number') else ''

        # --- 2. Получение ссылок на скачивание ---
        download_info = track.get_download_info()
        if not download_info:
            raise Exception("Нет доступных вариантов для скачивания")

        # Выбираем лучший вариант
        best = None
        for info in download_info:
            codec = getattr(info, 'codec', 'mp3')
            bitrate = getattr(info, 'bitrate_in_kbps', 0)
            if best is None:
                best = (codec, bitrate, info)
            elif codec == 'mp3' and best[0] != 'mp3':
                best = (codec, bitrate, info)
            elif bitrate > best[1]:
                best = (codec, bitrate, info)

        if best is None:
            raise Exception("Не удалось определить доступный формат")

        codec, bitrate, info = best
        print(f"   Скачивание в {codec.upper()} {bitrate} kbps")

        # Получаем прямую ссылку
        if hasattr(info, 'get_direct_link'):
            direct_link = info.get_direct_link()
        elif hasattr(info, 'direct_link'):
            direct_link = info.direct_link
        else:
            raise Exception("Не удалось получить прямую ссылку")

        # Расширение файла
        ext = codec if codec != 'mp3' else 'mp3'
        if ext == 'aac':
            ext = 'm4a'

        # Имя файла
        filename = f"{artists} - {title}.{ext}"
        filename = re.sub(r'[<>:"/\\|?*]', '_', filename)
        filepath = os.path.join(output_dir, filename)

        # --- 3. Скачивание полного трека с токеном ---
        headers = {
            'Authorization': f'OAuth {token}',
            'User-Agent': 'YandexMusicDownloader/1.0'
        }
        response = requests.get(direct_link, headers=headers, stream=True)
        if response.status_code != 200:
            raise Exception(f"Ошибка скачивания: статус {response.status_code}")

        with open(filepath, 'wb') as f:
            for chunk in response.iter_content(chunk_size=8192):
                if chunk:
                    f.write(chunk)

        # Проверяем, что файл не пустой
        if os.path.getsize(filepath) == 0:
            raise Exception("Скачанный файл пустой")

        # --- 4. Встраивание метаданных и обложки ---
        try:
            # Получаем обложку
            cover_uri = None
            if track.albums and track.albums[0].cover_uri:
                cover_uri = track.albums[0].cover_uri
            elif hasattr(track, 'cover_uri') and track.cover_uri:
                cover_uri = track.cover_uri

            cover_data = None
            if cover_uri:
                cover_uri_clean = cover_uri.replace('%%', '%')
                for size in ['400x400', '200x200', '100x100']:
                    cover_url = f"https://avatars.yandex.net/get-music-content/{cover_uri_clean}/{size}"
                    try:
                        cover_resp = requests.get(cover_url, timeout=10)
                        if cover_resp.status_code == 200:
                            cover_data = cover_resp.content
                            break
                    except:
                        continue
                if not cover_data:
                    print("⚠️ Не удалось скачать обложку")

            # Встраиваем теги в зависимости от формата
            if ext == 'mp3':
                from mutagen.id3 import ID3, TIT2, TPE1, TALB, TDRC, TRCK, APIC
                try:
                    # Пытаемся открыть существующие теги или создаём новые
                    tags = ID3(filepath)
                except Exception:
                    # Если тегов нет, создаём пустой ID3
                    tags = ID3()
                tags.add(TIT2(encoding=3, text=title))
                tags.add(TPE1(encoding=3, text=artists))
                if album:
                    tags.add(TALB(encoding=3, text=album))
                if year:
                    tags.add(TDRC(encoding=3, text=str(year)))
                if track_number:
                    tags.add(TRCK(encoding=3, text=str(track_number)))
                if cover_data:
                    tags.add(APIC(encoding=3, mime='image/jpeg', type=3, desc='Cover', data=cover_data))
                tags.save(filepath)

            elif ext == 'm4a':
                audio = MP4(filepath)
                audio['\xa9nam'] = title
                audio['\xa9ART'] = artists
                if album:
                    audio['\xa9alb'] = album
                if year:
                    audio['\xa9day'] = str(year)
                if track_number:
                    audio['trkn'] = [(int(track_number), 0)]
                if cover_data:
                    audio['covr'] = [MP4Cover(cover_data, imageformat=MP4Cover.FORMAT_JPEG)]
                audio.save()

            elif ext == 'flac':
                audio = FLAC(filepath)
                audio['title'] = title
                audio['artist'] = artists
                if album:
                    audio['album'] = album
                if year:
                    audio['date'] = str(year)
                if track_number:
                    audio['tracknumber'] = str(track_number)
                if cover_data:
                    pic = Picture()
                    pic.type = 3
                    pic.mime = 'image/jpeg'
                    pic.data = cover_data
                    audio.add_picture(pic)
                audio.save()

            print(f"✅ Метаданные и обложка встроены в {filename}")

        except Exception as e:
            print(f"⚠️ Не удалось встроить метаданные: {e}")

        return [filepath]

    except Exception as e:
        print(f"❌ Ошибка при скачивании трека {title}: {e}")
        return []


def download_yandex(url, output_dir='.'):
    """
    Скачивает трек, альбом или плейлист с Яндекс.Музыки.
    """
    print(f"\n--- Скачивание с Яндекс.Музыки: {url} ---")

    YANDEX_TOKEN = get_yandex_token()
    if not YANDEX_TOKEN:
        print("❌ Не удалось получить токен.")
        return []

    try:
        client = Client(YANDEX_TOKEN).init()
    except Exception as e:
        print(f"❌ Ошибка авторизации: {e}")
        # Если токен невалиден, удаляем файл, чтобы при следующем запуске запросить новый
        if os.path.exists('token.json'):
            try:
                os.remove('token.json')
                print("   Старый токен удалён.")
            except PermissionError:
                print("   Не удалось удалить файл токена (занят), попробуйте удалить вручную.")
        return []

    abs_output = os.path.abspath(output_dir)
    os.makedirs(abs_output, exist_ok=True)
    downloaded_files = []

    try:
        if '/track/' in url:
            track_id = re.search(r'/track/(\d+)', url).group(1)
            track = client.tracks([track_id])[0]
            downloaded_files.extend(download_track(track, abs_output, YANDEX_TOKEN))
        elif '/album/' in url:
            album_id = re.search(r'/album/(\d+)', url).group(1)
            album = client.albums(album_id)
            for track in album.volumes[0]:
                downloaded_files.extend(download_track(track, abs_output, YANDEX_TOKEN))
        elif '/playlist/' in url:
            parts = url.split('/')
            user = parts[parts.index('users') + 1]
            playlist_id = parts[parts.index('playlists') + 1]
            playlist = client.users_playlists(playlist_id, user_id=user)
            for track in playlist.tracks:
                downloaded_files.extend(download_track(track, abs_output, YANDEX_TOKEN))
        else:
            print("❌ Не удалось распознать ссылку Яндекс.Музыки (поддерживаются трек, альбом, плейлист).")
            return []

        if not downloaded_files:
            print("⚠️ Не найдено скачанных файлов.")
        else:
            print(f"✅ Скачано {len(downloaded_files)} файлов.")
        return downloaded_files

    except Exception as e:
        print(f"❌ Ошибка при скачивании Яндекс.Музыки: {e}")
        return []


def download_soundcloud(url, output_dir='.'):
    """
    Скачивает с SoundCloud через scdl.
    """
    print(f"\n--- Скачивание с SoundCloud: {url} ---")
    if not check_tool("scdl", "pip install scdl"):
        return []

    abs_output = os.path.abspath(output_dir)
    os.makedirs(abs_output, exist_ok=True)

    command = [
        "scdl",
        "-l", url,
        "--path", abs_output,
        "-c"
    ]
    try:
        subprocess.run(command, check=True, text=True)
    except subprocess.CalledProcessError as e:
        print(f"Ошибка scdl: {e}")
        return []

    downloaded = []
    for f in os.listdir(abs_output):
        if f.lower().endswith(('.mp3', '.m4a', '.opus')):
            downloaded.append(os.path.join(abs_output, f))
    if not downloaded:
        print("⚠️ Не найдено скачанных файлов.")
    return downloaded


# ==================== ОПРЕДЕЛЕНИЕ СЕРВИСА ====================

def detect_service(url):
    if re.search(r'(spotify\.com|open\.spotify\.com)', url, re.IGNORECASE):
        return 'spotify'
    elif re.search(r'(music\.yandex\.ru|music\.yandex\.by|music\.yandex\.kz)', url, re.IGNORECASE):
        return 'yandex'
    elif re.search(r'(soundcloud\.com)', url, re.IGNORECASE):
        return 'soundcloud'
    else:
        return None


# ==================== ОСНОВНАЯ ФУНКЦИЯ ====================

def main():
    # Проверяем FFmpeg
    if not check_ffmpeg():
        return

    # Ввод данных
    url = input("Введите ссылку на трек, альбом или плейлист: ").strip()
    if not url:
        print("Ссылка не может быть пустой.")
        return

    output_dir = input("Папка для сохранения (Enter для Music/Output): ").strip()
    if not output_dir:
        output_dir = "./Output"

    os.makedirs(output_dir, exist_ok=True)

    service = detect_service(url)
    if not service:
        print("❌ Не удалось определить сервис. Поддерживаются: Spotify, Яндекс.Музыка, SoundCloud.")
        return

    # Запускаем скачивание
    if service == 'spotify':
        files = download_spotify(url, output_dir)
    elif service == 'yandex':
        files = download_yandex(url, output_dir)
    elif service == 'soundcloud':
        files = download_soundcloud(url, output_dir)
    else:
        files = []

    # Итог
    if files:
        print(f"\n✅ Скачано файлов: {len(files)}")
        for f in files:
            print(f"   {os.path.basename(f)}")
    else:
        print("\n❌ Не удалось скачать ни одного файла.")


# ==================== ТОЧКА ВХОДА ====================

if __name__ == "__main__":
    while True:
        main()
        answer = input("\nХотите скачать ещё одну ссылку? (y/n): ").strip().lower()
        if answer != 'y':
            print("Выход...")
            break