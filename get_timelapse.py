import ftplib
from ftplib import all_errors
import ssl
import os
import json
from datetime import datetime
from tqdm import tqdm
import argparse
import time
import subprocess
from telegram import Bot
from telegram.error import TelegramError
import asyncio
import re
import shutil
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer


# --- Optional HTTP status endpoint (enable with --status-port) ---
# Lets external monitoring (Uptime Kuma, Prometheus blackbox, etc.) probe
# whether the watcher is healthy. Disabled unless --status-port is passed.

_STATE_LOCK = threading.Lock()
_STATE = {
    "state": "starting",   # starting | idle | working | error
    "last_check": None,    # ISO timestamp of last completed cycle
    "last_success": None,  # ISO timestamp of last cycle without errors
    "last_error": None,    # last error message
    "current_file": None,  # name of file currently being processed
    "current_printer": None,  # name of the printer being checked (multi-printer configs)
}


def _set_state(**kwargs):
    with _STATE_LOCK:
        _STATE.update(kwargs)


def _now_iso():
    return datetime.now().isoformat(timespec="seconds")


class _StatusHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.rstrip("/") not in ("", "/status", "/health"):
            self.send_response(404)
            self.end_headers()
            return
        with _STATE_LOCK:
            snapshot = dict(_STATE)
        body = json.dumps(snapshot).encode()
        # 503 when the last cycle errored, so a plain HTTP status-code
        # monitor is sufficient (no JSON parsing required).
        code = 503 if snapshot["state"] == "error" else 200
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        # Suppress access logs — the monitoring poll would spam stdout.
        pass


def _start_status_server(port):
    # Local only: the endpoint is not reachable from the network.
    server = HTTPServer(("127.0.0.1", port), _StatusHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Status server listening on http://127.0.0.1:{port}")


def check_ffmpeg_dependencies():
    """Check if ffmpeg and ffprobe are available in the system PATH."""
    ffmpeg_path = shutil.which('ffmpeg')
    ffprobe_path = shutil.which('ffprobe')
    
    if not ffmpeg_path or not ffprobe_path:
        print("Critical Dependency Error: FFmpeg tools not found")
        if not ffmpeg_path:
            print("- ffmpeg is not found in system PATH or script directory")
        if not ffprobe_path:
            print("- ffprobe is not found in system PATH or script directory")
        print("Please install FFmpeg and ensure it's in your system PATH or in the same directory as this script.")
        sys.exit(1)
    
    print(f"Dependencies found:\n- ffmpeg: {ffmpeg_path}\n- ffprobe: {ffprobe_path}")

def load_printers(config):
    """Read the printers from config.json.

    New format: a "printers" list of {"name", "printer_ip", "access_code"}. Each printer gets
    its own output subfolder named after it, because every Bambu printer names its videos
    video_YYYY-MM-DD_HH-MM-SS, so two printers can produce the same file name.
    Old format: top-level "printer_ip" and "access_code". That is one printer without a name,
    which keeps using the output folder itself, so an existing .processed stays valid.
    Exits with a message when the config is invalid.
    """
    if 'printers' in config:
        entries = config['printers']
        if not isinstance(entries, list) or not entries:
            sys.exit('config.json: "printers" must be a list with at least one printer')
        printers, seen = [], set()
        for number, entry in enumerate(entries, 1):
            if not isinstance(entry, dict) or not entry.get('printer_ip') or not entry.get('access_code'):
                sys.exit(f'config.json: printer {number} needs "printer_ip" and "access_code"')
            name = str(entry.get('name') or f'printer{number}')
            if not re.fullmatch(r'[A-Za-z0-9._-]+', name) or name in ('.', '..'):
                sys.exit(f'config.json: printer name "{name}" may only contain letters, digits, ".", "_" and "-"')
            if name.lower() in seen:  # Case-insensitive: folder names on macOS and Windows are too
                sys.exit(f'config.json: printer name "{name}" is used more than once')
            seen.add(name.lower())
            printers.append({'name': name, 'printer_ip': entry['printer_ip'],
                             'access_code': str(entry['access_code']), 'subdir': name})
        return printers
    if config.get('printer_ip') and config.get('access_code'):
        return [{'name': None, 'printer_ip': config['printer_ip'],
                 'access_code': str(config['access_code']), 'subdir': ''}]
    sys.exit('config.json: add a "printers" list, or "printer_ip" and "access_code"')

CONFIG_PATH = os.path.join(os.path.dirname(__file__), 'config.json')
with open(CONFIG_PATH, 'r') as f:
    config = json.load(f)
PRINTERS = load_printers(config)

# Check FFmpeg dependencies on script launch
check_ffmpeg_dependencies()

class ImplicitFTP_TLS(ftplib.FTP_TLS):
    """FTP_TLS subclass that automatically wraps sockets in SSL to support implicit FTPS."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._sock = None

    @property
    def sock(self):
        """Return the socket."""
        return self._sock

    @sock.setter
    def sock(self, value):
        """When modifying the socket, ensure that it is ssl wrapped."""
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value)
        self._sock = value

def parse_ftp_listing(line):
    """Parse a line from an FTP LIST command."""
    parts = line.split(maxsplit=8)
    if len(parts) < 9:
        return None
    return {
        'permissions': parts[0],
        'links': int(parts[1]),
        'owner': parts[2],
        'group': parts[3],
        'size': int(parts[4]),
        'month': parts[5],
        'day': int(parts[6]),
        'time_or_year': parts[7],
        'name': parts[8]
    }

def get_base_name(filename):
    return filename.rsplit('.', 1)[0]

def parse_date(item):
    """Parse the date and time from the FTP listing item."""
    try:
        # Use the current year as default to avoid deprecation warning
        current_year = datetime.now().year
        date_str = f"{item['month']} {item['day']} {item['time_or_year']}"
        
        # Try parsing with current year
        parsed_date = datetime.strptime(f"{current_year} {date_str}", "%Y %b %d %H:%M")
        
        # If the parsed date is in the future, use previous year
        if parsed_date > datetime.now():
            parsed_date = datetime.strptime(f"{current_year - 1} {date_str}", "%Y %b %d %H:%M")
        
        return parsed_date
    except ValueError:
        return None

def extract_datetime_from_filename(filename):
    # Matches video_YYYY-MM-DD_HH-MM-SS.*
    m = re.search(r'video_(\d{4}-\d{2}-\d{2})_(\d{2}-\d{2}-\d{2})', filename)
    if m:
        date_str = m.group(1)
        time_str = m.group(2).replace('-', ':')
        return f"Timelapse: {date_str} {time_str}"
    return "Timelapse"

# Utility function to get video duration using ffprobe
def get_video_duration(filename):
    try:
        result = subprocess.run([
            'ffprobe', '-v', 'error', '-show_entries', 'format=duration',
            '-of', 'default=noprint_wrappers=1:nokey=1', filename
        ], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        return float(result.stdout.strip())
    except Exception as e:
        print(f"Could not determine video duration for {filename}: {e}")
        return 999.0

def positive_float(value):
    """argparse type: a float above 0."""
    number = float(value)
    if not 0 < number < float('inf'):
        raise argparse.ArgumentTypeError(f'must be a finite number above 0, got {value}')
    return number

def build_ffmpeg_cmd(input_file, output_file, speed=1.0, scale_filter='', h265=False, gpu=False):
    """Build the ffmpeg command for the streamable MP4.

    speed is the playback speed: 0.5 plays at half speed (twice as long), 2.0 at double speed.
    It stretches the timestamps (setpts) and keeps every frame, so motion stays smooth.
    Defaults: H.264 (libx264) on the CPU, which plays on practically every device.
    h265=True switches to H.265/HEVC (smaller files, patchier playback support).
    gpu=True uses NVIDIA NVENC with CUDA decoding instead of the CPU encoder.
    Quality-based rate control (CRF / CQ) is used instead of a fixed bitrate.
    """
    cmd = ['ffmpeg', '-y']
    if gpu:
        cmd += ['-hwaccel', 'cuda']
    # The printer records full-range MJPEG (yuvj420p); convert to standard TV-range yuv420p,
    # the colour format every player supports.
    cmd += ['-i', input_file, '-vf', f'setpts={1 / speed:g}*PTS{scale_filter},scale=out_range=tv,format=yuv420p']

    if h265:
        if gpu:
            cmd += ['-c:v', 'hevc_nvenc', '-preset', 'p7', '-tune', 'hq', '-rc', 'vbr', '-cq', '28', '-b:v', '0']
        else:
            cmd += ['-c:v', 'libx265', '-preset', 'slow', '-crf', '28']
        cmd += ['-tag:v', 'hvc1']  # Needed for playback on Apple devices
    else:
        if gpu:
            cmd += ['-c:v', 'h264_nvenc', '-preset', 'p7', '-tune', 'hq', '-rc', 'vbr', '-cq', '23', '-b:v', '0']
        else:
            cmd += ['-c:v', 'libx264', '-preset', 'slow', '-crf', '23']

    cmd += [
        '-movflags', '+faststart',    # Index at the start, so playback starts while loading
        '-video_track_timescale', '90000',
        output_file
    ]
    return cmd

async def try_telegram_upload(config, file_path, caption=None):
    bot_token = config.get('telegram_bot_token')
    channel_id = config.get('telegram_channel_id')
    if not bot_token or not channel_id:
        print("Telegram upload skipped: Missing bot token or channel ID")
        return None  # Not configured: skipped, not failed
    
    # Validate file exists and is not empty
    if not os.path.exists(file_path):
        print(f"Error: File not found - {file_path}")
        return False
    
    if os.path.getsize(file_path) == 0:
        print(f"Error: File is empty - {file_path}")
        return False
    
    try:
        async with Bot(token=bot_token) as bot:
            with open(file_path, 'rb') as vid:
                await bot.send_video(chat_id=channel_id, video=vid, supports_streaming=True, caption=caption)
        print(f'Successfully uploaded to Telegram: {channel_id}')
        return True
    except TelegramError as e:
        print(f'Failed to upload to Telegram: {e}')
        return False

def main():
    parser = argparse.ArgumentParser(description="Download timelapse videos via FTP.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--last', action='store_true', help='Download the latest timelapse video (default)')
    group.add_argument('--all', action='store_true', help='Download all matching timelapse videos')
    parser.add_argument('--do-not-delete', action='store_true', help="Do not delete remote file(s) after download")
    default_timelapse_dir = os.path.join(os.path.dirname(__file__), 'timelapse')
    parser.add_argument('--out', default=default_timelapse_dir, help='Output folder to save videos (default: ./timelapse)')
    parser.add_argument('--watch', action='store_true', help='Continuously check every 60s and download new files')
    parser.add_argument('--no-make-streamable', action='store_true', help='Do NOT re-encode with ffmpeg into a streamable MP4 (default is ON)')
    parser.add_argument('--upscale', action='store_true', help='Upscale to 1080p when creating streamable file. Off by default.')
    parser.add_argument('--keep-after-upload', action='store_true', help='Keep streamable file after Telegram upload (default: delete after upload)')
    parser.add_argument('--h265', action='store_true', help='Encode as H.265/HEVC instead of H.264 (smaller files, but not every player supports it)')
    parser.add_argument('--gpu', action='store_true', help='Encode on an NVIDIA GPU (NVENC + CUDA) instead of the CPU (default: CPU)')
    # Old flag, kept so existing commands keep working: CPU is the default now.
    parser.add_argument('--no-gpu', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--speed', type=positive_float, default=0.5, help='Playback speed of the converted video, keeping every frame (e.g. 0.5 for half speed, 2.0 for double speed). Default is 0.5.')
    parser.add_argument('--test', action='store_true', help='Run test mode: process and upload test_video.avi')
    parser.add_argument('--status-port', type=int, default=None, help='Expose an HTTP status endpoint on this port (returns JSON; 200 normally, 503 on error). Useful with --watch for external monitoring (Uptime Kuma, etc.).')
    args = parser.parse_args()
    if args.gpu and args.no_gpu:
        parser.error('--gpu and --no-gpu cannot be used together')

    if args.status_port:
        _start_status_server(args.status_port)

    # Test mode implementation
    if args.test:
        # Specific test video file
        script_dir = os.path.dirname(__file__)
        test_video = os.path.join(script_dir, 'test_video.avi')
        
        if not os.path.exists(test_video):
            print(f'Test video not found: {test_video}')
            sys.exit(1)
        
        print(f'Testing with video: {test_video}')
        
        # Prepare output directory
        out_dir = args.out
        os.makedirs(out_dir, exist_ok=True)
        
        # Process video
        streamable_filename = os.path.splitext(test_video)[0] + '_streamable.mp4'
        
        scale_filter = ',scale=1920:1080' if args.upscale else ''
        ffmpeg_cmd = build_ffmpeg_cmd(test_video, streamable_filename, speed=args.speed,
                                      scale_filter=scale_filter, h265=args.h265, gpu=args.gpu)

        try:
            subprocess.run(ffmpeg_cmd, check=True)
            print(f'Created streamable video at {streamable_filename} (speed: {args.speed}x)')
            
            # Attempt Telegram upload
            caption = f'Test Video: {os.path.basename(test_video)} (Speed: {args.speed}x)'
            tg_success = asyncio.run(try_telegram_upload(config, streamable_filename, caption=caption))
            
            # Clean up
            if os.path.exists(streamable_filename):
                os.remove(streamable_filename)
            
            sys.exit(1 if tg_success is False else 0)
        
        except subprocess.CalledProcessError as e:
            print(f'Test mode failed: {e}')
            sys.exit(1)

    # Watch mode keeps a list of handled videos per printer, so a video that stays on the
    # printer (--do-not-delete) is not processed again, also after a restart. One-off runs
    # neither read nor write it, so a test run can fetch the same video again.
    def load_processed(processed_path):
        if not os.path.exists(processed_path):
            return None
        with open(processed_path, 'r') as f:
            return {line.strip() for line in f if line.strip()}

    def mark_processed(processed_path, name):
        if not args.watch:
            return
        with open(processed_path, 'a') as f:
            f.write(name + '\n')

    async def download_and_process(printer):
        """Check one printer and handle its videos. Returns an error message, or None.

        A failed download or Telegram upload doesn't stop the other videos: the error is
        collected and returned at the end, so the status endpoint reports the pass as failed.
        """
        name = printer['name']
        label = f'[{name}] ' if name else ''
        errors = []
        out_dir = os.path.join(args.out, printer['subdir']) if printer['subdir'] else args.out
        processed_path = os.path.join(out_dir, '.processed')
        ftp = None
        try:
            os.makedirs(out_dir, exist_ok=True)
            _set_state(current_printer=name, current_file=None)

            ftp = ImplicitFTP_TLS()
            ftp.set_pasv(True)
            print(f'{label}Connecting to {printer["printer_ip"]}...')
            try:
                ftp.connect(host=printer['printer_ip'], port=990, timeout=15, source_address=None)
                ftp.login('bblp', printer['access_code'])
                ftp.prot_p()
            except OSError as e:
                msg = f"{label}Network error during FTP connection: {e}"
                print(msg)
                return msg
            except all_errors as ex:
                msg = f"{label}FTP error during connection: {ex}"
                print(msg)
                return msg

            tldirlist = []
            tltndirlist = []
            try:
                ftp.cwd('/timelapse')
                ftp.retrlines('LIST', tldirlist.append)
                tldirlist = [parse_ftp_listing(line) for line in tldirlist if parse_ftp_listing(line)]
                ftp.cwd('/timelapse/thumbnail')
                ftp.retrlines('LIST', tltndirlist.append)
                tltndirlist = [parse_ftp_listing(line) for line in tltndirlist if parse_ftp_listing(line)]
            except all_errors as ex:
                msg = f"{label}FTP error during directory listing: {ex}"
                print(msg)
                return msg

            tldirlist_dict = {get_base_name(item['name']): item for item in tldirlist}
            tltndirlist_set = {get_base_name(item['name']) for item in tltndirlist}
            matching_files = [tldirlist_dict[base_name] for base_name in tldirlist_dict if base_name in tltndirlist_set]

            if not matching_files:
                print(f'{label}No matching files found.')
                return None

            matching_files.sort(key=lambda x: parse_date(x) or datetime.min, reverse=True)
            if args.watch:
                processed = load_processed(processed_path)
                if processed is None:
                    # First start: handle only the newest video, list the older ones as done.
                    files_to_download = [matching_files[0]]
                    for older in matching_files[1:]:
                        mark_processed(processed_path, older['name'])
                    if len(matching_files) > 1:
                        print(f'{label}First watch run: {len(matching_files) - 1} older video(s) listed as handled in {processed_path}')
                else:
                    # Everything not handled yet, oldest first.
                    files_to_download = [item for item in reversed(matching_files) if item['name'] not in processed]
                    if not files_to_download:
                        return None
            else:
                files_to_download = [matching_files[0]] if not args.all else matching_files

            total_size = sum(item["size"] for item in files_to_download)
            if args.all and len(files_to_download) > 1:
                total_pbar = tqdm(total=total_size, unit='B', unit_scale=True, desc='Total Progress')
            else:
                total_pbar = None

            def delete_remote(item):
                """Delete a handled video and its thumbnail from the printer, unless --do-not-delete.

                Called only once the video is fully handled, so a failed upload can be retried.
                Errors (for example a connection the printer closed during a long encode) are
                logged and otherwise ignored.
                """
                video_file_ftp_path = f'/timelapse/{item["name"]}'
                if args.do_not_delete:
                    print(f'Remote file retained: {video_file_ftp_path}')
                    return
                try:
                    ftp.delete(video_file_ftp_path)
                    print(f'Remote file deleted: {video_file_ftp_path}')
                except all_errors as e:
                    print(f'Failed to delete remote file {video_file_ftp_path}: {e}\n')
                    return

                video_base_name = get_base_name(item['name'])
                thumbnail_names = [tn['name'] for tn in tltndirlist if get_base_name(tn['name']) == video_base_name]
                if not thumbnail_names:
                    print(f'No corresponding remote thumbnail found for base name {video_base_name} to delete.\n')
                    return
                thumbnail_ftp_path = f'/timelapse/thumbnail/{thumbnail_names[0]}'
                try:
                    ftp.delete(thumbnail_ftp_path)
                    print(f'Remote thumbnail deleted: {thumbnail_ftp_path}\n')
                except all_errors as e:
                    print(f'Failed to delete remote thumbnail {thumbnail_ftp_path}: {e}\n')

            for item in files_to_download:
                print(f'{label}Processing: {item["name"]}')
                _set_state(current_file=item["name"])
                local_filename = os.path.join(out_dir, item["name"])
                file_size = item["size"]
                try:
                    with open(local_filename, 'wb') as f:
                        with tqdm(total=file_size, unit='B', unit_scale=True, desc=f"Downloading {item['name']}") as pbar:
                            def callback(data):
                                f.write(data)
                                pbar.update(len(data))
                                if total_pbar:
                                    total_pbar.update(len(data))
                            try:
                                ftp.retrbinary(f'RETR /timelapse/{item["name"]}', callback)
                            except all_errors as ex:
                                msg = f"{label}FTP error during download of {item['name']}: {ex}"
                                print(msg)
                                errors.append(msg)
                                continue
                    print(f'File downloaded: {local_filename}')
                except Exception as e:
                    msg = f"{label}Error writing file {local_filename}: {e}"
                    print(msg)
                    errors.append(msg)
                    continue

                # Check video duration before any processing
                try:
                    duration = get_video_duration(local_filename)
                except Exception as e:
                    print(f"Error getting video duration: {e}")
                    duration = 0

                if duration < 1.0:
                    print(f"Skipping processing: {local_filename} is too short ({duration:.2f}s)")
                    print(f'Local file retained: {local_filename}')
                    delete_remote(item)
                    mark_processed(processed_path, item['name'])
                    continue

                streamable_filename = None
                upload_filename = local_filename  # Default to original file

                if not args.no_make_streamable:
                    scale_filter = ',scale=1920:1080' if args.upscale else ''
                    streamable_filename = os.path.splitext(local_filename)[0] + '_streamable.mp4'
                    try:
                        ffmpeg_cmd = build_ffmpeg_cmd(local_filename, streamable_filename, speed=args.speed,
                                                      scale_filter=scale_filter, h265=args.h265, gpu=args.gpu)
                        print(f'Running ffmpeg to create streamable: {streamable_filename}')
                        subprocess.run(ffmpeg_cmd, check=True)
                        print(f'Streamable file created: {streamable_filename}')
                        # Match the README's "deletes original files after successful
                        # conversion" promise — drop the source .avi as soon as the
                        # encoded .mp4 exists, so users without Telegram configured
                        # don't keep ~3x disk per timelapse.
                        try:
                            os.remove(local_filename)
                            print(f'Original deleted after encode: {local_filename}')
                        except OSError as e:
                            print(f'Could not delete original {local_filename}: {e}')
                        max_telegram_size = 49 * 1024 * 1024  # 49 MB
                        file_size = os.path.getsize(streamable_filename)
                        if file_size > max_telegram_size:
                            print(f'WARNING: Streamable file {streamable_filename} ({file_size / (1024*1024):.2f}MB) is too large for Telegram (limit ~49MB).')
                            print(f'Skipping upload for this file. {streamable_filename} is kept for manual handling.')
                            streamable_filename = None
                            upload_filename = None  # Don't fall back to the original: bigger still, and already deleted
                        else:
                            upload_filename = streamable_filename
                    except (subprocess.CalledProcessError, FileNotFoundError, ValueError) as e:
                        print(f'Error processing video: {e}')
                        streamable_filename = None
                    except Exception as e:
                        print(f'Unexpected error during streamable creation: {e}')
                        streamable_filename = None

                # Attempt Telegram upload
                upload_success = None  # None: no upload attempted or Telegram not configured
                if upload_filename:
                    caption = extract_datetime_from_filename(os.path.basename(local_filename))
                    if name:
                        caption = f'{name} · {caption}'
                    try:
                        upload_success = await try_telegram_upload(config, upload_filename, caption=caption)
                    except Exception as e:
                        print(f"Error during Telegram upload: {e}")
                        upload_success = False
                    
                    # Clean up files after successful upload
                    if upload_success:
                        if not args.keep_after_upload:
                            try:
                                if streamable_filename and os.path.exists(streamable_filename):
                                    os.remove(streamable_filename)
                                if os.path.exists(local_filename):
                                    os.remove(local_filename)
                            except Exception as e:
                                print(f"Error during cleanup: {e}")
                        print(f'Uploaded and cleaned up: {upload_filename}')

                # Only a failed Telegram upload is retried: the video stays on the printer
                # and off the watch list, so the next watch pass (or run) finds it again.
                if upload_success is False:
                    msg = f'{label}Telegram upload failed for {item["name"]}; remote file kept for a retry'
                    print(msg)
                    errors.append(msg)
                else:
                    mark_processed(processed_path, item['name'])
                    delete_remote(item)

            if total_pbar:
                total_pbar.close()

        except Exception as ex:
            msg = f"{label}General error in download_and_process: {ex}"
            print(msg)
            return '; '.join(errors + [msg])
        finally:
            if ftp is not None:
                try:
                    if ftp.sock:
                        ftp.quit()
                        print('Disconnected. Enjoy =D')
                    else:
                        print('FTP connection was not fully established or already closed.')
                except all_errors as e:
                    print(f'Error during FTP quit/close: {e}. Connection might have already been terminated.')
                except Exception as e:
                    print(f'Unexpected error during FTP quit/close: {e}')
                if hasattr(ftp, '_sock') and ftp._sock is not None:
                    try:
                        ftp.close()
                    except all_errors:
                        pass
                    except Exception:
                        pass
        return '; '.join(errors) or None

    async def check_all_printers():
        """One pass over all printers, one after another. A printer that fails is logged and
        skipped; the others are still checked. The status reports an error if any printer failed."""
        _set_state(state="working", last_error=None)
        errors = []
        for printer in PRINTERS:
            error = await download_and_process(printer)
            if error:
                errors.append(error)
        if errors:
            _set_state(state="error", current_file=None, current_printer=None,
                       last_error='; '.join(errors), last_check=_now_iso())
        else:
            _set_state(state="idle", current_file=None, current_printer=None,
                       last_check=_now_iso(), last_success=_now_iso())

    if len(PRINTERS) > 1:
        print(f'Printers: {", ".join(p["name"] for p in PRINTERS)}')
    if args.watch:
        print('Entering watch mode. Checking for new files every 60 seconds...')
        while True:
            asyncio.run(check_all_printers())
            time.sleep(60)
    else:
        try:
            asyncio.run(check_all_printers())
        except Exception as e:
            print(f"Error occurred: {e}")

if __name__ == "__main__":
    main()
