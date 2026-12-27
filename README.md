# spotify-playlist-downloader

Скачивает публичные плейлисты Spotify по ссылке. Spotify не отдаёт сами аудиофайлы, поэтому скрипт берёт список треков с публичной страницы плейлиста, ищет каждую песню на YouTube и сохраняет звук. Схема та же, что у `zvuk-playlist-downloader`: треки по одному, длинный таймаут и пауза между запросами.

Публичный embed показывает только начало списка. Скрипт дочитывает остальные треки тем же способом, что и веб-плеер Spotify, поэтому длинные плейлисты тоже скачиваются целиком.

Нужны `ffmpeg` и JavaScript-движок: Deno 2.3+ или Node.js 22+.

## Установка

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

На Windows активация: `.venv\Scripts\activate`.

`ffmpeg` должен быть в `PATH`. Deno или Node.js скрипт ищет сам: в `PATH`, в `~/.deno/bin`, в `~/.local/bin` и в `.tools` рядом с собой.

Для части роликов YouTube нужен генератор PO-токенов. Если уже стоит `~/bgutil-ytdlp-pot-provider`, скрипт подхватит его автоматически.

## Запуск

```bash
python main.py https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M
python main.py 37i9dQZF1DXcBWIGoYBM5M --numerate-songs
python main.py URL1 URL2 -o music --delay 10
python main.py URL --extra-sources ~/Music/old --extra-sources ~/Music/archive
```

Подходят ссылки `open.spotify.com/playlist/...`, в том числе с `/intl-ru/`, URI `spotify:playlist:...` и голый ID плейлиста. Токен Spotify не нужен: плейлист должен быть публичным.

Файлы пишутся в `downloads/<название плейлиста>/`. Уже скачанные треки пропускаются.

`--extra-sources` рекурсивно ищет непустые аудиофайлы в указанных папках. Если песня уже есть локально, скрипт копирует её в папку плейлиста и не скачивает. Если такой файл уже лежит в папке назначения, копирование не выполняется.

Для роликов с возрастным ограничением передайте cookies браузера, где вы уже вошли в YouTube:

```bash
python main.py URL --cookies-from-browser firefox
```

## Параметры

| Флаг | По умолчанию | Описание |
|------|--------------|----------|
| `-o`, `--output` | `downloads` | Каталог сохранения |
| `--timeout` | `120` | Таймаут HTTP, секунды |
| `--delay` | `8` | Пауза между запросами, секунды |
| `--numerate-songs` | — | Добавлять номер трека в имя файла |
| `--no-skip-existing` | — | Качать заново, даже если файл уже есть |
| `--extra-sources` | — | Папка с уже имеющимися песнями; флаг можно указать несколько раз |
| `--cookies` | — | Файл cookies YouTube в формате Netscape |
| `--cookies-from-browser` | — | Взять cookies из браузера, например `firefox` |
