#!/usr/bin/env python3
"""Stateless MCP stdio-to-HTTPS bridge; credentials stay in a private local file."""
import base64
from concurrent.futures import ThreadPoolExecutor
import threading
import json
from pathlib import Path
import stat
import sys
import urllib.error
import urllib.request


MAX_IMAGE_SIZE = 10 * 1024 * 1024
IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.gif', '.webp'}
LOCAL_UPLOAD_TOOL = {
    'name': 'upload_local_image',
    'description': 'Upload a user-provided local image through the existing server OSS storage and return its public HTTPS url for create_video. The bridge reads the file; do not encode image data yourself. Use only an actual readable attachment path provided by the client/user, never invent one. JPEG/PNG/GIF/WebP, at most 10MB. Pass the returned url as image_url, end_image_url or an item of reference_image_urls. If upload fails, stop before create_video. No KIE credits; uploading publishes the image at its returned URL.',
    'inputSchema': {
        'type': 'object',
        'properties': {'local_path': {'type': 'string', 'description': 'Absolute path to the user-provided image on this MCP bridge host (Mac/Windows/Linux).'}},
        'required': ['local_path'],
        'additionalProperties': False,
    },
    'annotations': {'readOnlyHint': False, 'destructiveHint': False},
}


def prepare_local_upload(message):
    """Read on the client machine; only image bytes cross the remote MCP boundary."""
    params = message.get('params')
    if message.get('method') != 'tools/call' or not isinstance(params, dict) or params.get('name') != 'upload_local_image':
        return message
    args = params.get('arguments')
    if not isinstance(args, dict) or set(args) != {'local_path'} or not isinstance(args['local_path'], str):
        raise ValueError('Provide one absolute local_path to a user-provided image')
    path = Path(args['local_path']).expanduser()
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise ValueError('Image must be an existing regular local file with an absolute path; symlinks are not accepted')
    if path.suffix.lower() not in IMAGE_EXTENSIONS:
        raise ValueError('Supported local images: JPEG, PNG, GIF, WebP')
    if path.stat().st_size > MAX_IMAGE_SIZE:
        raise ValueError('Image exceeds 10MB')
    with path.open('rb') as file:
        content = file.read(MAX_IMAGE_SIZE + 1)
    if not content or len(content) > MAX_IMAGE_SIZE:
        raise ValueError('Image must be nonempty and at most 10MB')
    is_image = (content.startswith(b'\x89PNG\r\n\x1a\n') or content.startswith(b'\xff\xd8\xff')
                or content.startswith((b'GIF87a', b'GIF89a'))
                or (content.startswith(b'RIFF') and content[8:12] == b'WEBP'))
    if not is_image:
        raise ValueError('File content must be a JPEG, PNG, GIF or WebP image')
    return {**message, 'params': {**params, 'name': 'upload_image',
                                'arguments': {'image_data': base64.b64encode(content).decode('ascii')}}}


def adapt_tools(message, result):
    """Advertise local upload only when the connected server actually supports it."""
    if message.get('method') != 'tools/list' or not isinstance(result, dict):
        return result
    body = result.get('result')
    if isinstance(body, dict) and isinstance(body.get('tools'), list):
        body['tools'] = [LOCAL_UPLOAD_TOOL if tool.get('name') == 'upload_image' else tool
                         for tool in body['tools']]
    return result


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward the credential to a redirect destination.
        return None


def main():
    if len(sys.argv) != 3 or not sys.argv[1].startswith('https://'):
        raise SystemExit('Usage: kie-mcp-bridge.py HTTPS_URL PRIVATE_TOKEN_FILE')
    endpoint, filename = sys.argv[1:]
    path = Path(filename)
    if path.is_symlink() or not path.is_file() or stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise SystemExit('KIE MCP credential file must be private (0600)')
    token = path.read_text().strip()
    if len(token) < 32:
        raise SystemExit('KIE MCP credential is invalid')
    opener = urllib.request.build_opener(NoRedirect)
    protocol = None
    output_lock = threading.Lock()

    def emit(result):
        with output_lock:
            print(json.dumps(result, ensure_ascii=False), flush=True)

    def forward(message):
        nonlocal protocol
        try:
            outgoing = prepare_local_upload(message)
        except (ValueError, OSError):
            # No file paths, bytes or credentials in error responses/logs.
            if 'id' in message:
                emit({'jsonrpc': '2.0', 'id': message['id'], 'result': {
                    'isError': True, 'content': [{'type': 'text', 'text': 'Local image unavailable or invalid. Provide an existing regular JPEG/PNG/GIF/WebP file, at most 10MB, using an absolute path. Upload stopped; no video was created.'}]}})
            return
        headers = {'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json',
                   'Accept': 'application/json, text/event-stream'}
        if protocol:
            headers['MCP-Protocol-Version'] = protocol
        request = urllib.request.Request(endpoint, data=json.dumps(outgoing).encode(), headers=headers)
        try:
            with opener.open(request, timeout=70) as response:
                body = response.read()
                result = json.loads(body) if body else None
        except (OSError, ValueError):
            # No retries: a failed creation response can still mean the job was submitted.
            args = (message.get('params') or {}).get('arguments') or {}
            resume = ({'tool': 'recover_video_task', 'arguments': {'request_key': args['request_key']}}
                      if args.get('request_key') else
                      {'tool': 'get_video_task', 'arguments': {'task_id': args['task_id']}} if args.get('task_id') else None)
            result = {'jsonrpc': '2.0', 'id': message.get('id'), 'error': {
                'code': -32000, 'message': 'KIE MCP connection failed; result unknown, not generation failure. Recover the ORIGINAL task; never create a replacement. After three consecutive failures report outage and stop foreground waiting.',
                'data': {'state': 'unknown', 'next_action': 'recover_same_task', 'resume_call': resume}}}
        if message.get('method') == 'initialize' and isinstance(result, dict):
            protocol = result.get('result', {}).get('protocolVersion')
        if 'id' in message and result is not None:
            emit(adapt_tools(message, result))

    # Separate pools keep long waits from occupying status/resource/UI request slots.
    # Requests may finish out of order; JSON-RPC IDs correlate responses. Never retry a POST.
    with ThreadPoolExecutor(max_workers=4) as quick, ThreadPoolExecutor(max_workers=2) as waits:
        for line in sys.stdin:
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if not isinstance(message, dict):
                continue
            if message.get('method') in ('initialize', 'notifications/initialized'):
                forward(message)
            else:
                slow = (message.get('params') or {}).get('name') == 'wait_video_task'
                (waits if slow else quick).submit(forward, message)


if __name__ == '__main__':
    main()
