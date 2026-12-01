#!/usr/bin/env python3
"""Send snapshots of one assigned simulator to a configured GamiBot service."""

import argparse
import hmac
from http.client import HTTPException
import ipaddress
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from urllib.error import URLError
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'
MAX_FRAME_BYTES = 5 * 1024 * 1024
INTERVAL_SECONDS = 3
TIMEOUT_SECONDS = 5
REQUEST_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}')
PERSONA_ID = re.compile(r'[a-z][a-z0-9_-]{0,39}')
PROVIDER_ID = re.compile(r'[1-9][0-9]{0,17}')
ANDROID_SERIAL = re.compile(r'emulator-[0-9]{4,6}')
IOS_UDID = re.compile(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}')
TOOL_ENV = {'PATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR', 'ANDROID_HOME', 'ANDROID_SDK_ROOT', 'ADB_SERVER_SOCKET', 'DEVELOPER_DIR'}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        return None


def _loopback(host):
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def live_session(env):
    base = env.get('GAMIBOT_LIVE_URL', '')
    secret = env.get('GAMIBOT_LIVE_TOKEN', '')
    try:
        secret_bytes = secret.encode('utf-8')
    except UnicodeError:
        return None
    if not base or not 32 <= len(secret_bytes) <= 1024 or '\r' in secret or '\n' in secret:
        return None
    try:
        parsed = urlsplit(base)
        local = env.get('GAMIBOT_LIVE_ALLOW_LOOPBACK_HTTP') == '1' and parsed.scheme == 'http' and _loopback(parsed.hostname or '')
        if (
            not (parsed.scheme == 'https' or local) or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment or parsed.port == 0
            or parsed.path not in ('', '/') or not re.fullmatch(r'[!-~]{1,500}', base) or '\\' in base
        ):
            return None
    except ValueError:
        return None

    correlation = env.get('GAMIBOT_CORRELATION', '')
    persona = env.get('PERSONA', '')
    run_id = env.get('GAMIBOT_LIVE_RUN_ID', '')
    job_id = env.get('GAMIBOT_LIVE_JOB_ID', '')
    if (not REQUEST_ID.fullmatch(correlation) or not PERSONA_ID.fullmatch(persona)
            or not PROVIDER_ID.fullmatch(run_id) or job_id and not PROVIDER_ID.fullmatch(job_id)):
        return None
    query = {'correlationId': correlation, 'persona': persona, 'runId': run_id}
    if job_id:
        query['jobId'] = job_id
    message = f'gamibot-live-v1\n{correlation}\n{persona}\n{run_id}'.encode('ascii')
    token = hmac.digest(secret_bytes, message, 'sha256').hex()
    return urlunsplit((parsed.scheme, parsed.netloc, '/api/ai-exploration/live-frame', urlencode(query), '')), token


def _run(args, env, output):
    return subprocess.run(args, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
                          env=env, timeout=TIMEOUT_SECONDS, check=False).returncode == 0


def _android_serial(source, env):
    serial = source.get('ANDROID_SERIAL', '')
    if serial:
        return serial if ANDROID_SERIAL.fullmatch(serial) else None
    result = subprocess.run(['adb', 'devices'], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, env=env, timeout=TIMEOUT_SECONDS, check=False)
    if result.returncode:
        return None
    attached = [line.split() for line in result.stdout.decode('utf-8', 'replace').splitlines()[1:]
                if line.strip() and not line.startswith('*')]
    if len(attached) == 1 and len(attached[0]) == 2:
        serial, state = attached[0]
        if state == 'device' and ANDROID_SERIAL.fullmatch(serial):
            return serial
    return None


def capture_frame(platform, env):
    tool_env = {key: env[key] for key in TOOL_ENV if key in env}
    try:
        if platform == 'android':
            serial = _android_serial(env, tool_env)
            if not serial:
                return None
            with tempfile.TemporaryFile() as output:
                if not _run(['adb', '-s', serial, 'exec-out', 'screencap', '-p'], tool_env, output):
                    return None
                output.seek(0)
                frame = output.read(MAX_FRAME_BYTES + 1)
        else:
            udid = env.get('UDID', '')
            if not IOS_UDID.fullmatch(udid):
                return None
            with tempfile.TemporaryDirectory(prefix='gamibot-live-') as directory:
                path = Path(directory) / 'screen.png'
                if not _run(['xcrun', 'simctl', 'io', udid, 'screenshot', '--type=png', str(path)], tool_env, subprocess.DEVNULL):
                    return None
                with path.open('rb') as output:
                    frame = output.read(MAX_FRAME_BYTES + 1)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if not 33 <= len(frame) <= MAX_FRAME_BYTES or not frame.startswith(PNG_SIGNATURE):
        return None
    return frame


def upload_frame(opener, url, token, frame):
    request = Request(url, data=frame, method='POST', headers={'Content-Type': 'image/png', 'Accept': 'application/json'})
    request.add_unredirected_header('Authorization', 'Bearer ' + token)
    try:
        with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            return 200 <= response.getcode() < 300
    except URLError as exc:
        if hasattr(exc, 'close'):
            exc.close()
        return False
    except (OSError, HTTPException):
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('platform', choices=('android', 'ios'))
    parser.add_argument('--ready-file', type=Path)
    parser.add_argument('--parent-pid', type=int)
    args = parser.parse_args()
    session = live_session(os.environ)
    if session is None:
        return
    url, token = session
    opener = build_opener(ProxyHandler({}), NoRedirect())
    while args.parent_pid is None or os.getppid() == args.parent_pid:
        started = time.monotonic()
        if args.ready_file is None or args.ready_file.is_file():
            frame = capture_frame(args.platform, os.environ)
            if frame is not None:
                upload_frame(opener, url, token, frame)
        time.sleep(max(0, INTERVAL_SECONDS - (time.monotonic() - started)))


if __name__ == '__main__':
    main()
