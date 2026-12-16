<p align="center">
  <img src="logo.png" alt="Project Logo" width="200"/>
</p>

# Bambu Timelapse Downloader

A Python tool to automate downloading, upscaling, and making streamable timelapse videos from a Bambu 3D printer via FTPS.

> [!NOTE]
> Only tested on a Bambu Lab **P1S** with firmware **01.07**, in **LAN mode**. Other models, firmware versions or cloud mode may work, but haven't been tested.

---

## Features

- **Secure Download:** Downloads timelapse videos from your Bambu printer using FTPS.
- **Flexible Selection:** Download the latest or all available timelapse videos.
- **Watch Mode:** Continuously checks for new videos every 60 seconds and downloads them automatically.
- **Automatic Conversion:** By default, slows the video down to half speed (keeping every frame) and re-encodes it to a streamable H.264 MP4 on the CPU, which plays on practically every device. Use `--h265` for H.265/HEVC, `--gpu` for NVIDIA GPU encoding and `--upscale` for 1080p.
- **Clean-Up:** Deletes the video from the printer once it's fully handled (downloaded, converted and uploaded; unless `--do-not-delete`), deletes the downloaded original once it's converted, and deletes the converted file after a successful Telegram upload (unless `--keep-after-upload`). After a failed upload, the video stays on the printer so it can be retried.
- **Configurable:** Printer credentials are stored in a config file, not in the script.
- **Organized Output:** Stores videos in a `timelapse` subfolder by default.
- **Multiple Printers:** Checks any number of printers, each with its own output subfolder (see [Multiple printers](#multiple-printers)).

---

## Requirements

- Python 3.10+
- tqdm and python-telegram-bot (see `requirements.txt`)
- ffmpeg and ffprobe (with `libx264`; `libx265` for `--h265`; an NVIDIA GPU with NVENC only for `--gpu`)
- Bambu printer with FTP access

---

## Installation

Install Python dependencies with pip, through the same Python you run the script with:
```bash
python3 -m pip install -r requirements.txt
```

You also need ffmpeg (see [ffmpeg docs](https://ffmpeg.org/)). NVIDIA GPU support is only needed for `--gpu`.

### Windows

> [!NOTE]
> Untested: the Windows steps below are an educated guess, not a verified setup.

On Windows, `python3` often opens the Microsoft Store instead of running Python. Use the `py` launcher instead of `python3` in every command in this README, for example:
```bat
py -m pip install -r requirements.txt
py get_timelapse.py --watch
```
`run_me.sh` is a shell script and doesn't run on Windows without WSL or Git Bash; run the `py` command above instead.

---

## Setup

1. **Clone this repository.**

2. **Create a config file:**
   - Copy `config.json_template` to `config.json` and fill in your printer details:
     ```json
     {
       "printers": [
         { "name": "p1s", "printer_ip": "192.168.1.123", "access_code": "YOUR_ACCESS_CODE" }
       ]
     }
     ```
   - For more printers, add more entries to the list (see [Multiple printers](#multiple-printers)).
   - The older single-printer format (`"printer_ip"` and `"access_code"` at the top level) still works.

3. **Ensure ffmpeg is installed** (with NVIDIA GPU support only if you want `--gpu`).

---

## Usage

```bash
python3 get_timelapse.py [options]
```

### Options

- `--last`  
  Download only the latest timelapse video (default if no option given).

- `--all`  
  Download all available timelapse videos.

- `--out <folder>`  
  Output directory to save downloaded videos (default: ./timelapse).

- `--do-not-delete`  
  Do not delete remote file(s) from the printer. Without this flag, a video is deleted only once it's fully handled. Also works with `--watch` (see below).

- `--watch`  
  Continuously check for new timelapse files every 60 seconds and download them. See [Watch mode](#watch-mode).

- `--no-make-streamable`  
  Do **not** re-encode videos into a streamable MP4 (by default, conversion is ON).

- `--h265`  
  Encode as H.265/HEVC instead of H.264. Files are smaller, but some players (Firefox, some Telegram clients) can't play them.

- `--gpu`  
  Encode on an NVIDIA GPU (`h264_nvenc`, or `hevc_nvenc` with `--h265`) instead of the CPU. The CPU is the default.

- `--upscale`  
  Scale to 1080p while converting. This makes files bigger, not sharper.

- `--speed <factor>`  
  Playback speed of the converted video (default: `0.5`). `0.5` plays at half speed (twice as long), `1` keeps the original speed, `2` plays at double speed. Below 1, every frame is kept, so motion stays smooth; above 1, frames are dropped to keep the frame rate. Slower videos are longer and bigger, which counts towards the ~49 MB Telegram limit.

- `--keep-after-upload`  
  Keep the files after a successful Telegram upload.

- `--status-port <port>`  
  Expose an HTTP status endpoint on the given port. Useful with `--watch`
  for external monitoring (Uptime Kuma, Prometheus blackbox, etc.).
  Returns JSON `{state, last_check, last_success, last_error, current_file, current_printer}`
  where `state` is `starting | idle | working | error`. HTTP status is
  **200** normally and **503** when the last cycle errored (a printer
  unreachable, a failed download or a failed Telegram upload; `last_error`
  lists them), so a plain
  status-code monitor is sufficient (no JSON parsing required). Off by
  default. Listens on `127.0.0.1` only, so the monitor has to run on the
  same machine.

### Example Commands

Download the latest timelapse and make it streamable (default):
```bash
python3 get_timelapse.py
```

Download all timelapses and keep the originals on the printer:
```bash
python3 get_timelapse.py --all --do-not-delete
```

Download to a specific folder, convert to streamable, and run in watch mode:
```bash
python3 get_timelapse.py --all --watch --out /path/to/folder
```

Download without conversion:
```bash
python3 get_timelapse.py --no-make-streamable
```

Download and convert to H.265 on an NVIDIA GPU:
```bash
python3 get_timelapse.py --h265 --gpu
```

---

## Watch mode

`--watch` keeps a list of the videos it has handled in `.processed` inside the output folder, so it never processes the same video twice, also after a restart. That matters with `--do-not-delete`, where the videos stay on the printer (for example so Home Assistant can fetch them too).

- **First start** (no `.processed` yet): only the newest video is processed; the older ones on the printer are listed as handled.
- **After that:** every video that isn't on the list is processed, oldest first, including ones that finished while the script wasn't running.
- **Failed Telegram upload:** the video stays on the printer and isn't listed, so the next pass tries again.
- **One-off runs** (without `--watch`) don't read or write the list, so a test run can fetch the same video again.

> [!WARNING]
> If the Telegram upload keeps failing (for example because of a wrong bot token or channel ID), the video stays on the printer and never goes on the list. Every 60 seconds the script downloads and converts the same video again, and the log shows the failed upload each time. Fix the Telegram settings in `config.json`, or stop the script, until the upload works.

Delete `.processed` to start over.

---

## Multiple printers

List every printer in `config.json`:

```json
{
  "printers": [
    { "name": "p1s", "printer_ip": "192.168.1.123", "access_code": "YOUR_ACCESS_CODE" },
    { "name": "x1c", "printer_ip": "192.168.1.124", "access_code": "OTHER_ACCESS_CODE" }
  ],
  "telegram_bot_token": "YOUR_BOT_TOKEN",
  "telegram_channel_id": "@your_channel_or_chat_id"
}
```

- **`name`** is optional (default `printer1`, `printer2`, …). It may only contain letters, digits, `.`, `_` and `-`, and must be unique (not case-sensitive).
- **Each printer gets its own subfolder** in the output folder, for example `timelapse/p1s/`, with its own `.processed` list. Every Bambu printer names its videos `video_YYYY-MM-DD_HH-MM-SS`, so two printers can produce the same file name.
- **Printers are checked one after another** on each pass. A printer that's off or unreachable is logged and skipped; the others are still checked. With `--status-port`, the status is `error` if any printer failed, and `last_error` names the printer.
- **The Telegram caption starts with the printer name**, for example `p1s · Timelapse: 2026-12-16 15:19:00`.
- **The older single-printer format** keeps using the output folder itself, without a subfolder, so an existing `.processed` stays valid. If you switch to the `printers` list, move `timelapse/.processed` into the new printer subfolder, or the first watch run starts over there.

> [!NOTE]
> Multiple printers have only been tested against simulated printers, not on real hardware.

---

## ffmpeg Conversion

By default, after download, each video is re-encoded on the CPU to an H.264 MP4 at constant quality (CRF 23). The colour format is standard `yuv420p` and the index is at the start of the file, so playback can start while it loads:

```bash
ffmpeg -y -i input.avi -vf setpts=<1 / speed>*PTS,scale=out_range=tv,format=yuv420p -c:v libx264 -preset slow -crf 23 -movflags +faststart -video_track_timescale 90000 output_streamable.mp4
```

`--h265` uses `libx265 -crf 28` and adds `-tag:v hvc1` for Apple devices. `--gpu` uses `-hwaccel cuda` with `h264_nvenc` (or `hevc_nvenc`) at `-rc vbr -cq 23` (28 for H.265). Lower CRF/CQ numbers give better quality and bigger files.

The downloaded original is deleted as soon as the conversion succeeds. The converted file is deleted after a successful Telegram upload, unless you use `--keep-after-upload`; without Telegram, it's kept. If the conversion fails, the original is kept (and uploaded instead, if Telegram is set up).

### Hardware encoding: NVIDIA only

`--gpu` only supports NVIDIA cards (NVENC with CUDA decoding). Other hardware encoders are not supported:

| Hardware | ffmpeg encoder | Supported |
|---|---|---|
| NVIDIA | `h264_nvenc` / `hevc_nvenc` | Yes, with `--gpu` |
| Intel iGPU/Arc | `h264_qsv` (Windows/Linux), `h264_vaapi` (Linux) | No |
| AMD | `h264_amf` (Windows), `h264_vaapi` (Linux) | No |
| Apple Silicon/Mac | `h264_videotoolbox` | No |

On other hardware, leave out `--gpu`: the default CPU encoder works everywhere. A timelapse is short (one frame per layer), so the CPU usually finishes within seconds to a minute. Hardware encoders are faster but give slightly worse quality at the same file size. Each one needs its own options, so supporting them would mean replacing `--gpu` with something like `--hwenc nvenc|qsv|vaapi|videotoolbox`.

---

## Telegram Upload (Optional)

If you want each streamable video to be uploaded automatically to a Telegram channel:

1. Create a Telegram bot and get the bot token.
2. Add the bot to your channel/group and get the channel username (e.g. @your_channel) or chat ID.
3. Add these fields to your `config.json`:
   ```json
   {
     "telegram_bot_token": "YOUR_BOT_TOKEN",
     "telegram_channel_id": "@your_channel_or_chat_id"
   }
   ```

### How to Get Your Telegram Group Chat ID

1. **Invite [@ShowJsonBot](https://t.me/ShowJsonBot) to your group.**
2. **Send any message in the group.**
3. **The bot will reply with the full JSON, including the chat ID.**
4. **Use the value of `"id"` as your `telegram_channel_id` in `config.json`.**

If both fields are present, every converted (streamable) video will be uploaded to your Telegram channel automatically after processing.

If not set, Telegram upload is skipped.

---

## Notes

- Ensure your printer’s FTP server is accessible and credentials are correct (set in `config.json`).
- ffmpeg is required for conversion (see [ffmpeg docs](https://ffmpeg.org/)); NVIDIA GPU support only for `--gpu`.
- The script creates a `timelapse` folder for output by default.

---

## Support & Donations

If you found this project useful, consider supporting my work with a small donation: [ko-fi.com/yurymonzon](https://ko-fi.com/yurymonzon)
Your support is greatly appreciated!

---

## Attribution

Inspired by [SuiDog’s post on the Bambu Lab Forum](https://forum.bambulab.com/t/connecting-to-the-p1s-ftp-with-python/115179).

---

## License

MIT License

---