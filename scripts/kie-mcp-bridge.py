#!/usr/bin/env python3
"""Stateless MCP stdio-to-HTTPS bridge; credentials stay in a private local file."""
import base64
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import time
from uuid import UUID
from urllib.parse import urlsplit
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



MAX_VIDEO_SIZE = 1024 * 1024 * 1024
FILE_LOCKS = [threading.Lock() for _ in range(16)]


def file_tools():
    tools = []
    for name, description in (
        ('download_video_file', 'Save an existing permanently archived video from our CDN to Downloads/Kie Video. No generation or KIE credits.'),
        ('copy_video_file', 'Copy an existing video FILE to the local macOS file clipboard for pasting into WeChat/WeCom. Never copies a link or sends a message. No generation or KIE credits.'),
    ):
        if name == 'copy_video_file' and sys.platform != 'darwin':
            continue
        tools.append({'name': name, 'description': description,
            'inputSchema': {'type':'object','properties':{'task_id':{'type':'string'},'video_index':{'type':'integer','minimum':0,'default':0}},
                            'required':['task_id'],'additionalProperties':False},
            'annotations':{'readOnlyHint':False,'destructiveHint':False,'idempotentHint':True},
            '_meta':{'ui':{'visibility':['app']}}})
    return tools


def file_result(value=None, error=None):
    return {'isError': bool(error), 'content':[{'type':'text','text':json.dumps(value,ensure_ascii=False) if not error else error}]}


def inspect_local_video(path):
    if path.is_symlink() or not path.is_file() or not 12 <= path.stat().st_size <= MAX_VIDEO_SIZE:
        raise ValueError('Invalid local video file')
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        first = stream.read(1024*1024)
        if first[4:8] != b'ftyp':
            raise ValueError('Invalid MP4 bytes')
        digest.update(first)
        for chunk in iter(lambda: stream.read(1024*1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def copy_file_clipboard(path):
    if sys.platform != 'darwin':
        raise ValueError('File clipboard requires the macOS local bridge')
    # The path is an argv value, never interpolated into AppleScript or a shell.
    script = """ObjC.import('AppKit');ObjC.import('Foundation');
function run(argv){const pb=$.NSPasteboard.generalPasteboard;const url=$.NSURL.fileURLWithPath($(argv[0]));
pb.clearContents;if(!pb.writeObjects($([url])))throw Error('Clipboard write failed');
if(!pb.setPropertyListForType($([argv[0]]),$('NSFilenamesPboardType')))throw Error('File clipboard write failed');
const urls=pb.readObjectsForClassesOptions($([$.NSURL]),$({}));
if(!urls||urls.count<1||ObjC.unwrap(urls.objectAtIndex(0).path)!==argv[0])throw Error('Clipboard verification failed');
return 'file-clipboard-verified';}"""
    result = subprocess.run(['/usr/bin/osascript','-l','JavaScript','-e',script,str(path)],
                            capture_output=True,text=True,timeout=15)
    if result.returncode or result.stdout.strip() != 'file-clipboard-verified':
        raise ValueError('System file clipboard unavailable; download the file instead')


def local_video_action(name, args, rpc, *, cache_root=None, downloads_root=None):
    if name not in {tool['name'] for tool in file_tools()}:
        raise ValueError('Local file action unavailable on this platform')
    if not isinstance(args, dict) or not {'task_id'} <= args.keys() <= {'task_id','video_index'}:
        raise ValueError('Provide task_id and optional video_index only')
    task_id, index = args['task_id'], args.get('video_index',0)
    if not isinstance(task_id,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,200}',task_id) or type(index) is not int or index < 0:
        raise ValueError('Invalid task or video index')
    # The server selects the URL; callers cannot provide a URL, filename or local path.
    task = rpc('get_video_task',{'task_id':task_id})
    if task.get('state') != 'success' or task.get('storage_state') != 'stored':
        raise ValueError('Permanent archive is not ready; no file action performed')
    urls = task.get('video_urls') or []
    if index >= len(urls):
        raise ValueError('Video index unavailable')
    url = urls[index]
    parsed = urlsplit(url)
    if (parsed.scheme != 'https' or parsed.netloc != 'cdn.everydayai.com.cn' or parsed.query or parsed.fragment
            or not re.fullmatch(r'/personal/[a-f0-9]{8}/videos/generated/agent/[A-Za-z0-9_-]+\.mp4',parsed.path)):
        raise ValueError('Only owned permanent CDN videos can be saved')
    local_id = str(UUID(task['local_task_id']))
    filename = 'kie-video-'+local_id+'-'+str(index+1)+'.mp4'
    base = Path(cache_root) if cache_root else Path.home()/('Library/Caches/KieVideo/files' if sys.platform=='darwin' else '.cache/kie-video/files')
    base.mkdir(mode=0o700,parents=True,exist_ok=True)
    if base.is_symlink():
        raise ValueError('Unsafe cache directory')
    cached, manifest = base/filename, base/(filename+'.json')
    lock = FILE_LOCKS[int(hashlib.sha256(filename.encode()).hexdigest(),16)%len(FILE_LOCKS)]
    with lock:
        valid = False
        if cached.exists() and manifest.exists() and not manifest.is_symlink():
            try:
                previous = json.loads(manifest.read_text())
                valid = previous['url']==url and previous['sha256']==inspect_local_video(cached)
            except (ValueError,KeyError,OSError):
                pass
        if not valid:
            digest=hashlib.sha256();total=0;first=b'';started=time.monotonic()
            fd, temporary = tempfile.mkstemp(prefix='.video-',dir=base)
            try:
                # Separate opener: the MCP account credential never goes to CDN or redirects.
                with os.fdopen(fd,'wb') as output:
                    with urllib.request.build_opener(NoRedirect).open(urllib.request.Request(url),timeout=45) as response:
                        expected = response.headers.get('Content-Length')
                        expected = int(expected) if expected else None
                        if expected is not None and not 12 <= expected <= MAX_VIDEO_SIZE:
                            raise ValueError('Video exceeds download size limit')
                        while True:
                            chunk=response.read(1024*1024)
                            if not chunk:break
                            total+=len(chunk)
                            if total>MAX_VIDEO_SIZE or time.monotonic()-started>240:
                                raise ValueError('Video download limit exceeded')
                            if len(first)<12:first=(first+chunk)[:12]
                            output.write(chunk);digest.update(chunk)
                if total<12 or first[4:8]!=b'ftyp' or (expected is not None and total!=expected):
                    raise ValueError('Video download incomplete or invalid')
                if cached.is_symlink() or manifest.is_symlink():raise ValueError('Unsafe cached file')
                os.replace(temporary,cached)
                manifest.write_text(json.dumps({'url':url,'sha256':digest.hexdigest(),'size':total}))
                manifest.chmod(0o600)
            finally:
                if os.path.exists(temporary):os.unlink(temporary)
        checksum=inspect_local_video(cached)
        if name=='copy_video_file':
            copy_file_clipboard(cached)
            return {'copied_file':True,'copied_link':False,'local_path':str(cached),'filename':filename,'sha256':checksum,'generation_submitted':False}
        destination = Path(downloads_root) if downloads_root else Path.home()/'Downloads'/'Kie Video'
        destination.mkdir(parents=True,exist_ok=True)
        if destination.is_symlink():raise ValueError('Unsafe download directory')
        saved=destination/filename
        if saved.exists():
            if inspect_local_video(saved)!=checksum:raise ValueError('Existing download differs; not overwritten')
        else:
            created=False
            try:
                output=saved.open('xb');created=True
                with output, cached.open('rb') as source:
                    shutil.copyfileobj(source,output,1024*1024)
                saved.chmod(0o600)
            except Exception:
                if created and saved.exists() and not saved.is_symlink():saved.unlink()
                raise
        return {'downloaded':True,'local_path':str(saved),'filename':filename,'sha256':checksum,'source':'owned_cdn','generation_submitted':False}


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
        available = {tool.get('name') for tool in body['tools']}
        body['tools'] = [LOCAL_UPLOAD_TOOL if tool.get('name') == 'upload_image' else tool
                         for tool in body['tools']]
        if 'get_video_task' in available:
            body['tools'].extend(tool for tool in file_tools() if tool['name'] not in available)
    return result



def adapt_file_capabilities(message, result):
    params=message.get('params') or {}
    if message.get('method')!='tools/call' or params.get('name') not in ('create_video','get_video_task','show_video','recover_video_task'):
        return result
    body=result.get('result') if isinstance(result,dict) else None
    if not isinstance(body,dict) or body.get('isError'):
        return result
    try:
        data=body.get('structuredContent') or json.loads(next(c['text'] for c in body.get('content',[]) if c['type']=='text'))
        UUID(data['local_task_id'])
    except (ValueError,KeyError,TypeError,AttributeError,StopIteration):
        return result
    body['_meta']={**(body.get('_meta') if isinstance(body.get('_meta'),dict) else {}),'kie/local-file-actions':{'tools':[tool['name'] for tool in file_tools()]}}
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
        params = message.get('params') or {}
        if message.get('method')=='tools/call' and params.get('name') in ('copy_video_file','download_video_file'):
            def rpc(name,args):
                body={'jsonrpc':'2.0','id':0,'method':'tools/call','params':{'name':name,'arguments':args}}
                headers={'Authorization':'Bearer '+token,'Content-Type':'application/json','Accept':'application/json, text/event-stream'}
                if protocol:headers['MCP-Protocol-Version']=protocol
                request=urllib.request.Request(endpoint,data=json.dumps(body).encode(),headers=headers)
                with opener.open(request,timeout=45) as response:reply=json.load(response)
                result=reply.get('result') or {}
                if result.get('isError') or 'error' in reply:raise ValueError('Task lookup failed')
                return result.get('structuredContent') or json.loads(next(c['text'] for c in result['content'] if c['type']=='text'))
            try:
                result=file_result(local_video_action(params['name'],params.get('arguments'),rpc))
            except Exception:
                result=file_result(error='Video file action failed. Check permanent archive, local disk and system clipboard permissions; no video was generated. Do not replace copying a file with copying its link.')
            if 'id' in message:emit({'jsonrpc':'2.0','id':message['id'],'result':result})
            return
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
            emit(adapt_file_capabilities(message, adapt_tools(message, result)))

    # Separate pools keep long waits from occupying status/resource/UI request slots.
    # Requests may finish out of order; JSON-RPC IDs correlate responses. Never retry a POST.
    with ThreadPoolExecutor(max_workers=4) as quick, ThreadPoolExecutor(max_workers=2) as waits, ThreadPoolExecutor(max_workers=2) as files:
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
                local_file=(message.get('params') or {}).get('name') in ('copy_video_file','download_video_file')
                (files if local_file else waits if slow else quick).submit(forward, message)


if __name__ == '__main__':
    main()
