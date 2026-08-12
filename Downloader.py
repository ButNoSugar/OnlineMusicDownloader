"""
Music Downloader для Spotify, Яндекс.Музыки и SoundCloud
Требует установленных зависимостей: pip install -r requirements.txt
Также нужен FFmpeg в PATH.
"""

import json
import os
import re
import shutil
import struct
import subprocess
import sys
from urllib.parse import urlparse

import requests
from mutagen.flac import FLAC, Picture
from mutagen.id3 import ID3, APIC, TALB, TDRC, TIT2, TPE1, TRCK
from mutagen.mp4 import MP4, MP4Cover
from yandex_music import Client

# ==================== КОНСТАНТЫ ====================

# Таймауты сетевых операций: (подключение, чтение)
HTTP_TIMEOUT = (10, 60)
COVER_TIMEOUT = (10, 15)

# Аудиоформаты, которые могут появиться в папке после работы spotdl/scdl
AUDIO_EXTENSIONS = ('.mp3', '.flac', '.m4a', '.opus', '.ogg', '.wav', '.aac')

# Приоритет кодеков при выборе качества на Яндекс.Музыке (больше — лучше)
CODEC_PRIORITY = {'flac': 3, 'mp3': 2, 'aac': 1}

# Размеры обложки от большего к меньшему
COVER_SIZES = ('1000x1000', '800x800', '400x400', '200x200')

# Зарезервированные имена файлов в Windows
WINDOWS_RESERVED_NAMES = frozenset(
    ['CON', 'PRN', 'AUX', 'NUL']
    + [f'COM{i}' for i in range(1, 10)]
    + [f'LPT{i}' for i in range(1, 10)]
)


# ==================== ВЫВОД В КОНСОЛЬ ====================

def _init_console():
    """
    Настраивает вывод в UTF-8 и подбирает набор символов-маркеров.

    В консоли Windows с кодовой страницей 866/1251 печать эмодзи падает с
    UnicodeEncodeError, поэтому при неподдерживаемой кодировке используются
    ASCII-маркеры.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, 'reconfigure', None)
        if reconfigure is not None:
            try:
                reconfigure(encoding='utf-8', errors='replace')
            except (OSError, ValueError):
                pass

    encoding = getattr(sys.stdout, 'encoding', None) or 'ascii'
    try:
        '✅❌⚠️🔄'.encode(encoding)
    except (UnicodeError, LookupError):
        return '[OK]', '[ERR]', '[!]', '[..]'
    return '✅', '❌', '⚠️', '🔄'


OK, ERR, WARN, WORK = _init_console()


# ==================== ПРОВЕРКИ ====================

def check_ffmpeg():
    """Проверяет наличие FFmpeg в системе."""
    if shutil.which("ffmpeg") is None:
        print(f"{ERR} FFmpeg не найден!")
        print("   Скачайте с https://ffmpeg.org/download.html и добавьте папку bin в PATH.")
        return False
    return True


def check_tool(tool_name, install_cmd):
    """Проверяет наличие утилиты в PATH."""
    if shutil.which(tool_name) is None:
        print(f"{ERR} Утилита '{tool_name}' не найдена.")
        print(f"   Установите: {install_cmd}")
        return False
    return True


# ==================== ИМЕНА ФАЙЛОВ ====================

def sanitize_filename(stem, ext, max_length=120):
    """
    Приводит имя файла к безопасному виду для всех ОС.

    Убирает запрещённые и управляющие символы, точки/пробелы по краям,
    экранирует зарезервированные имена Windows и ограничивает длину.
    """
    stem = re.sub(r'[<>:"/\\|?*]', '_', stem)
    stem = re.sub(r'[\x00-\x1f\x7f]', '', stem)
    stem = stem.strip(' .')
    stem = stem[:max_length].strip(' .')

    if not stem:
        stem = 'track'
    elif stem.split('.')[0].upper() in WINDOWS_RESERVED_NAMES:
        stem = f'_{stem}'

    return f'{stem}.{ext}'


# ==================== ОТСЛЕЖИВАНИЕ НОВЫХ ФАЙЛОВ ====================

def _scan_audio_files(directory):
    """Возвращает {путь: (размер, время изменения)} для аудиофайлов каталога."""
    snapshot = {}
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return snapshot

    for entry in entries:
        if entry.is_file() and entry.name.lower().endswith(AUDIO_EXTENSIONS):
            try:
                stat = entry.stat()
            except OSError:
                continue
            snapshot[entry.path] = (stat.st_size, stat.st_mtime)
    return snapshot


def _diff_audio_files(before, directory):
    """
    Возвращает файлы, появившиеся или изменившиеся после снимка `before`.

    Нужно, чтобы не выдавать за скачанное то, что лежало в папке раньше.
    """
    after = _scan_audio_files(directory)
    return sorted(path for path, meta in after.items() if before.get(path) != meta)


# ==================== АВТОРИЗАЦИЯ ЯНДЕКС ====================

def _token_path():
    """Путь к файлу токена в каталоге конфигурации пользователя."""
    custom = os.environ.get('YANDEX_MUSIC_TOKEN_FILE')
    if custom:
        return os.path.abspath(custom)

    if os.name == 'nt':
        base = os.environ.get('APPDATA') or os.path.expanduser('~')
    else:
        base = os.environ.get('XDG_CONFIG_HOME') or os.path.join(os.path.expanduser('~'), '.config')
    return os.path.join(base, 'OnlineMusicDownloader', 'token.json')


def _read_token_file(path):
    """Читает токен из файла, возвращает None при отсутствии или повреждении."""
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f).get('access_token')
    except (OSError, ValueError):
        return None


def _save_token(token):
    """Сохраняет токен с правами 0600 (на Unix — чтение только владельцем)."""
    path = _token_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump({'access_token': token}, f)
    return path


def _migrate_legacy_token():
    """
    Переносит token.json из текущего каталога в каталог конфигурации.

    Раньше токен писался в CWD с правами по умолчанию (на Unix обычно 0644),
    поэтому старый файл после переноса удаляется.
    """
    legacy = os.path.abspath('token.json')
    if not os.path.exists(legacy) or legacy == _token_path():
        return None

    token = _read_token_file(legacy)
    if not token:
        return None

    new_path = _save_token(token)
    try:
        os.remove(legacy)
        print(f"{OK} Токен перенесён в {new_path} (старый token.json удалён).")
    except OSError:
        print(f"{WARN} Токен скопирован в {new_path}, удалите старый {legacy} вручную.")
    return token


def get_yandex_token():
    """
    Получает OAuth-токен для Яндекс.Музыки.

    Порядок: переменная окружения YANDEX_MUSIC_TOKEN → сохранённый файл →
    ручной ввод. Полученный токен сохраняется для следующих запусков.
    """
    env_token = os.environ.get('YANDEX_MUSIC_TOKEN', '').strip()
    if env_token:
        print(f"{OK} Используем токен из переменной окружения YANDEX_MUSIC_TOKEN.")
        return env_token

    token = _read_token_file(_token_path()) or _migrate_legacy_token()
    if token:
        print(f"{OK} Используем сохранённый токен.")
        return token

    print("Пожалуйста, получите OAuth-токен вручную:")
    print(
        "1. Перейдите по ссылке: https://oauth.yandex.ru/authorize?response_type=token&client_id=23cabbbdc6cd418abb4b39c32c41195d")
    print("2. Авторизуйтесь и скопируйте access_token из адресной строки.")
    token = input("Введите токен: ").strip()
    if not token:
        print(f"{ERR} Токен не введён.")
        return None

    try:
        path = _save_token(token)
        print(f"{OK} Токен сохранён в {path}")
    except OSError as e:
        print(f"{WARN} Не удалось сохранить токен ({e}), он будет использован только в этом запуске.")
    return token


def _drop_saved_token():
    """Удаляет сохранённый токен после неудачной авторизации."""
    path = _token_path()
    if not os.path.exists(path):
        return
    try:
        os.remove(path)
        print("   Старый токен удалён.")
    except OSError:
        print(f"   Не удалось удалить {path}, попробуйте удалить вручную.")


# ==================== ЗАГРУЗКА: SPOTIFY ====================

def download_spotify(url, output_dir='.'):
    """
    Скачивает с Spotify через spotDL. Источник – YouTube.
    """
    print(f"\n--- Скачивание с Spotify: {url} ---")
    if not check_tool("spotdl", "pip install spotdl"):
        return []

    abs_output = os.path.abspath(output_dir)
    os.makedirs(abs_output, exist_ok=True)
    before = _scan_audio_files(abs_output)

    command = [
        "spotdl", "download", url,
        "--output", abs_output,
        "--bitrate", "320k"
    ]
    try:
        subprocess.run(command, check=True, text=True)
    except subprocess.CalledProcessError as e:
        print(f"Ошибка spotDL: {e}")
        return _diff_audio_files(before, abs_output)

    downloaded = _diff_audio_files(before, abs_output)
    if not downloaded:
        print(f"{WARN} Не найдено скачанных файлов.")
    return downloaded


# ==================== ЗАГРУЗКА: ЯНДЕКС.МУЗЫКА ====================

def select_best_download_info(download_info):
    """
    Выбирает лучший доступный вариант загрузки.

    Критерий детерминированный и не зависит от порядка вариантов в ответе API:
    сначала приоритет кодека (flac > mp3 > aac), затем битрейт.
    """
    if not download_info:
        return None
    return max(
        download_info,
        key=lambda info: (
            CODEC_PRIORITY.get((getattr(info, 'codec', '') or '').lower(), 0),
            getattr(info, 'bitrate_in_kbps', 0) or 0,
        ),
    )


def _extension_for_codec(codec):
    """Расширение файла для кодека Яндекс.Музыки."""
    codec = (codec or 'mp3').lower()
    if codec == 'aac':
        return 'm4a'
    if codec == 'flac':
        return 'flac'
    return 'mp3'


def _direct_link(info):
    """Получает прямую ссылку на файл из варианта загрузки."""
    if hasattr(info, 'get_direct_link'):
        return info.get_direct_link()
    if hasattr(info, 'direct_link'):
        return info.direct_link
    raise RuntimeError("Не удалось получить прямую ссылку")


def _detect_image_mime(data):
    """Определяет MIME обложки по сигнатуре файла."""
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    return None


def _image_dimensions(data):
    """
    Возвращает (ширина, высота, бит на пиксель) для PNG/JPEG.

    Нужно для тега обложки FLAC: часть плееров игнорирует картинку с нулевыми
    размерами. При ошибке разбора возвращает нули — теги всё равно валидны.
    """
    try:
        if data.startswith(b'\x89PNG\r\n\x1a\n'):
            width, height = struct.unpack('>II', data[16:24])
            bit_depth = data[24]
            channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(data[25], 3)
            return width, height, bit_depth * channels

        if data.startswith(b'\xff\xd8'):
            i = 2
            while i + 9 < len(data):
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker == 0xD8 or marker == 0x01 or 0xD0 <= marker <= 0xD7:
                    i += 2
                    continue
                length = int.from_bytes(data[i + 2:i + 4], 'big')
                # SOF-маркеры содержат размеры кадра (кроме DHT/JPG/DAC)
                if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                    height = int.from_bytes(data[i + 5:i + 7], 'big')
                    width = int.from_bytes(data[i + 7:i + 9], 'big')
                    return width, height, 24
                if length <= 0:
                    break
                i += 2 + length
    except (IndexError, struct.error, ValueError):
        pass
    return 0, 0, 0


def _fetch_cover(cover_uri):
    """
    Скачивает обложку максимального доступного размера.

    Возвращает (данные, mime) либо (None, None).
    """
    if not cover_uri:
        return None, None

    cover_uri_clean = cover_uri.replace('%%', '%')
    for size in COVER_SIZES:
        cover_url = f"https://avatars.yandex.net/get-music-content/{cover_uri_clean}/{size}"
        try:
            response = requests.get(cover_url, timeout=COVER_TIMEOUT)
        except requests.RequestException:
            continue
        if response.status_code != 200 or not response.content:
            continue

        mime = _detect_image_mime(response.content)
        if mime is None:
            continue
        return response.content, mime

    print(f"{WARN} Не удалось скачать обложку")
    return None, None


def _embed_tags(filepath, ext, meta, cover_data, cover_mime):
    """Встраивает метаданные и обложку в MP3 / M4A / FLAC."""
    title = meta['title']
    artists = meta['artists']
    album = meta['album']
    year = meta['year']
    track_number = meta['track_number']

    if ext == 'mp3':
        try:
            tags = ID3(filepath)
        except Exception:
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
            tags.add(APIC(encoding=3, mime=cover_mime, type=3, desc='Cover', data=cover_data))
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
            image_format = MP4Cover.FORMAT_PNG if cover_mime == 'image/png' else MP4Cover.FORMAT_JPEG
            audio['covr'] = [MP4Cover(cover_data, imageformat=image_format)]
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
            width, height, depth = _image_dimensions(cover_data)
            picture = Picture()
            picture.type = 3
            picture.mime = cover_mime
            picture.desc = 'Cover'
            picture.width = width
            picture.height = height
            picture.depth = depth
            picture.data = cover_data
            audio.add_picture(picture)
        audio.save()


def download_track(track, output_dir, token):
    """
    Скачивает полную версию трека с Яндекс.Музыки с использованием прямого URL.
    Встраивает метаданные и обложку (поддерживает MP3, M4A, FLAC).
    """
    # Присваивается до try, чтобы обработчик ошибок не падал сам
    title = getattr(track, 'title', '<неизвестный трек>')
    tmp_path = None

    try:
        # --- 1. Метаданные ---
        albums = getattr(track, 'albums', None) or []
        artists = ', '.join(artist.name for artist in (getattr(track, 'artists', None) or []))
        album = albums[0].title if albums else ''
        year = albums[0].year if albums and albums[0].year else ''
        track_number = getattr(track, 'track_number', '') or ''

        # --- 2. Выбор варианта загрузки ---
        download_info = track.get_download_info()
        best = select_best_download_info(download_info)
        if best is None:
            raise RuntimeError("Нет доступных вариантов для скачивания")

        codec = getattr(best, 'codec', 'mp3')
        bitrate = getattr(best, 'bitrate_in_kbps', 0)
        print(f"   Скачивание в {str(codec).upper()} {bitrate} kbps")

        direct_link = _direct_link(best)
        ext = _extension_for_codec(codec)

        filename = sanitize_filename(f"{artists} - {title}" if artists else title, ext)
        filepath = os.path.join(output_dir, filename)
        tmp_path = filepath + '.part'

        # --- 3. Скачивание во временный файл ---
        headers = {
            'Authorization': f'OAuth {token}',
            'User-Agent': 'YandexMusicDownloader/1.0'
        }
        with requests.get(direct_link, headers=headers, stream=True, timeout=HTTP_TIMEOUT) as response:
            if response.status_code != 200:
                raise RuntimeError(f"Ошибка скачивания: статус {response.status_code}")
            with open(tmp_path, 'wb') as f:
                for chunk in response.iter_content(chunk_size=8192):
                    if chunk:
                        f.write(chunk)

        if os.path.getsize(tmp_path) == 0:
            raise RuntimeError("Скачанный файл пустой")

        # Готовый файл появляется в каталоге только целиком
        os.replace(tmp_path, filepath)
        tmp_path = None

        # --- 4. Встраивание метаданных и обложки ---
        try:
            cover_uri = None
            if albums and albums[0].cover_uri:
                cover_uri = albums[0].cover_uri
            elif getattr(track, 'cover_uri', None):
                cover_uri = track.cover_uri

            cover_data, cover_mime = _fetch_cover(cover_uri)
            meta = {
                'title': title,
                'artists': artists,
                'album': album,
                'year': year,
                'track_number': track_number,
            }
            _embed_tags(filepath, ext, meta, cover_data, cover_mime)
            print(f"{OK} Метаданные и обложка встроены в {filename}")
        except Exception as e:
            print(f"{WARN} Не удалось встроить метаданные: {e}")

        return [filepath]

    except Exception as e:
        print(f"{ERR} Ошибка при скачивании трека {title}: {e}")
        return []

    finally:
        # Недокачанный файл не должен оставаться на диске
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def parse_yandex_url(url):
    """
    Разбирает ссылку Яндекс.Музыки.

    Возвращает ('track', id) / ('album', id) / ('playlist', (user, kind))
    либо (None, None), если ссылка не распознана.
    """
    path = urlparse(url).path

    match = re.search(r'/users/([^/]+)/playlists/([^/?#]+)', path)
    if match:
        return 'playlist', (match.group(1), match.group(2))

    # Проверяется раньше альбома: ссылка на трек имеет вид /album/<id>/track/<id>
    match = re.search(r'/track/(\d+)', path)
    if match:
        return 'track', match.group(1)

    match = re.search(r'/album/(\d+)', path)
    if match:
        return 'album', match.group(1)

    return None, None


def _album_tracks(album):
    """Треки альбома из всех томов (у многодисковых изданий их несколько)."""
    tracks = []
    for volume in (album.volumes or []):
        tracks.extend(volume)
    return tracks


def _playlist_tracks(playlist):
    """
    Треки плейлиста.

    playlist.tracks отдаёт объекты TrackShort без метаданных и без
    get_download_info(), поэтому полный Track нужно догружать отдельно.
    """
    tracks = []
    for item in (playlist.tracks or []):
        if hasattr(item, 'get_download_info'):
            tracks.append(item)
            continue

        track = getattr(item, 'track', None)
        if track is None and hasattr(item, 'fetch_track'):
            try:
                track = item.fetch_track()
            except Exception as e:
                print(f"{WARN} Не удалось получить трек плейлиста: {e}")
                continue
        if track is not None:
            tracks.append(track)
    return tracks


def download_yandex(url, output_dir='.'):
    """
    Скачивает трек, альбом или плейлист с Яндекс.Музыки.
    """
    print(f"\n--- Скачивание с Яндекс.Музыки: {url} ---")

    kind, identifier = parse_yandex_url(url)
    if kind is None:
        print(f"{ERR} Не удалось распознать ссылку Яндекс.Музыки (поддерживаются трек, альбом, плейлист).")
        return []

    token = get_yandex_token()
    if not token:
        print(f"{ERR} Не удалось получить токен.")
        return []

    try:
        client = Client(token).init()
    except Exception as e:
        print(f"{ERR} Ошибка авторизации: {e}")
        # Токен невалиден — удаляем, чтобы при следующем запуске запросить новый
        _drop_saved_token()
        return []

    abs_output = os.path.abspath(output_dir)
    os.makedirs(abs_output, exist_ok=True)

    try:
        if kind == 'track':
            tracks = client.tracks([identifier])
        elif kind == 'album':
            tracks = _album_tracks(client.albums_with_tracks(identifier))
        else:
            user, playlist_id = identifier
            tracks = _playlist_tracks(client.users_playlists(playlist_id, user_id=user))
    except Exception as e:
        print(f"{ERR} Ошибка при получении данных Яндекс.Музыки: {e}")
        return []

    if not tracks:
        print(f"{WARN} По ссылке не найдено ни одного трека.")
        return []

    downloaded_files = []
    for track in tracks:
        downloaded_files.extend(download_track(track, abs_output, token))

    if not downloaded_files:
        print(f"{WARN} Не найдено скачанных файлов.")
    else:
        print(f"{OK} Скачано {len(downloaded_files)} файлов.")
    return downloaded_files


# ==================== ЗАГРУЗКА: SOUNDCLOUD ====================

def download_soundcloud(url, output_dir='.'):
    """
    Скачивает с SoundCloud через scdl.
    """
    print(f"\n--- Скачивание с SoundCloud: {url} ---")
    if not check_tool("scdl", "pip install scdl"):
        return []

    abs_output = os.path.abspath(output_dir)
    os.makedirs(abs_output, exist_ok=True)
    before = _scan_audio_files(abs_output)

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
        return _diff_audio_files(before, abs_output)

    downloaded = _diff_audio_files(before, abs_output)
    if not downloaded:
        print(f"{WARN} Не найдено скачанных файлов.")
    return downloaded


# ==================== ОПРЕДЕЛЕНИЕ СЕРВИСА ====================

def normalize_url(url):
    """Добавляет схему https:// к ссылке, введённой без неё."""
    url = url.strip()
    if url and not re.match(r'^[a-zA-Z][a-zA-Z0-9+.\-]*://', url):
        return 'https://' + url
    return url


def detect_service(url):
    """Определяет сервис по ссылке. Возвращает None для нераспознанных URL."""
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ('http', 'https'):
        return None

    host = (parsed.hostname or '').lower()
    if host == 'spotify.com' or host.endswith('.spotify.com'):
        return 'spotify'
    if re.fullmatch(r'(.+\.)?music\.yandex\.(ru|by|kz|com|uz)', host):
        return 'yandex'
    if host == 'soundcloud.com' or host.endswith('.soundcloud.com'):
        return 'soundcloud'
    return None


# ==================== ОСНОВНАЯ ФУНКЦИЯ ====================

def main():
    """Один цикл работы. Возвращает True, если скачан хотя бы один файл."""
    if not check_ffmpeg():
        return False

    url = input("Введите ссылку на трек, альбом или плейлист: ").strip()
    if not url:
        print("Ссылка не может быть пустой.")
        return False

    url = normalize_url(url)
    service = detect_service(url)
    if not service:
        print(f"{ERR} Не удалось определить сервис. Поддерживаются: Spotify, Яндекс.Музыка, SoundCloud.")
        return False

    # Каталог создаётся только после того, как ссылка распознана,
    # иначе на неверной ссылке остаётся пустая папка
    output_dir = input("Папка для сохранения (Enter для Music/Output): ").strip()
    if not output_dir:
        output_dir = "./Output"

    if service == 'spotify':
        files = download_spotify(url, output_dir)
    elif service == 'yandex':
        files = download_yandex(url, output_dir)
    else:
        files = download_soundcloud(url, output_dir)

    if files:
        print(f"\n{OK} Скачано файлов: {len(files)}")
        for f in files:
            print(f"   {os.path.basename(f)}")
        return True

    print(f"\n{ERR} Не удалось скачать ни одного файла.")
    return False


def run():
    """Интерактивный цикл. Возвращает код завершения процесса."""
    had_failure = False
    while True:
        if not main():
            had_failure = True

        answer = input("\nХотите скачать ещё одну ссылку? (y/n): ").strip().lower()
        if answer != 'y':
            print("Выход...")
            break

    return 1 if had_failure else 0


# ==================== ТОЧКА ВХОДА ====================

if __name__ == "__main__":
    try:
        sys.exit(run())
    except KeyboardInterrupt:
        print("\nПрервано пользователем.")
        sys.exit(130)
    except EOFError:
        print("\nВвод завершён.")
        sys.exit(130)
