"""Official single-session video upload with a verified channel and pinned host."""
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from .contracts import ReachError, ReachResult, platform_for_url, validate_url, verify_youtube_channel, youtube_id


UPLOAD_WARNINGS = {
    'uploaded': '视频已上传，平台处理与最终公开状态尚未核验；实际可见范围以回执和频道页面为准。',
    'submitted': '已提交视频投稿，平台处理与审核状态尚未核验。',
    'backend_submitted': '执行服务报告提交完成，未返回帖子ID；需在平台核验发布及审核状态。',
}


def _matches_video_url(platform, url, remote_id):
    try:
        if not isinstance(url, str) or platform_for_url(url) != platform:
            return False
        if platform == 'youtube':
            return youtube_id(url) == remote_id
        return (platform == 'bilibili' and isinstance(remote_id, str)
                and urlsplit(url).path in (f'/video/{remote_id}', f'/video/{remote_id}/'))
    except ReachError:
        return False


def verify_upload_result(result, request, account_id):
    platform = request.platform
    stage, pattern = {
        'youtube': ('uploaded', r'[A-Za-z0-9_-]{11}'),
        'bilibili': ('submitted', r'BV[A-Za-z0-9]{10}'),
        'xiaohongshu': ('backend_submitted', ''),
    }[platform]
    receipt = result.receipt
    if (result.status not in {'partial', 'success'} or result.platform != platform or not isinstance(receipt, dict)
            or receipt.get('action') != 'upload_video' or receipt.get('stage') != stage
            or receipt.get('requested_visibility', request.visibility) != request.visibility
            or (platform != 'youtube' and receipt.get('visibility', request.visibility) != request.visibility)
            or ('url' in receipt and not _matches_video_url(platform, receipt['url'], receipt.get('remote_id')))
            or not account_id or receipt.get('account_id') != account_id
            or not isinstance(receipt.get('remote_id', ''), str)
            or not re.fullmatch(pattern, receipt.get('remote_id', ''))):
        raise ReachError('WRITE_UNCERTAIN', '视频提交回执无法核实，请核对原操作，不要重发')
    result.status = 'partial'
    if UPLOAD_WARNINGS[stage] not in result.warnings:
        result.warnings.append(UPLOAD_WARNINGS[stage])


async def youtube_upload(request, connection, http, media, *, after_identity=None):
    if not media or len(media) != 1 or media[0]['role'] != 'video':
        raise ReachError('MEDIA_REQUIRED', 'YouTube上传需选择一个视频文件')
    token = connection['secret'].get('access_token')
    if not token:
        raise ReachError('AUTH_REQUIRED', 'YouTube上传需要获授权的频道OAuth Token')
    headers = {'Authorization':'Bearer ' + token}
    identity = json.loads(await http.get('https://www.googleapis.com/youtube/v3/channels?part=id&mine=true', headers=headers))
    verify_youtube_channel(identity, connection['account_id'])
    if after_identity is not None:
        await after_identity()
    item = media[0]
    _, response_headers = await http.request('POST',
        'https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status',
        headers={**headers,'X-Upload-Content-Length':str(item['size']),'X-Upload-Content-Type':item['mime_type']},
        json={'snippet':{'title':request.title,'description':request.content,'tags':request.tags,
            'categoryId':str(request.category_id)},'status':{'privacyStatus':request.visibility}}, include_headers=True)
    location = response_headers.get('location', '')
    try:
        parsed = urlsplit(validate_url(location))
    except ReachError:
        raise ReachError('WRITE_UNCERTAIN', '上传服务没有返回可核验会话，请勿重新投稿') from None
    if parsed.scheme != 'https' or parsed.hostname != 'www.googleapis.com' or not parsed.path.startswith('/upload/youtube/'):
        raise ReachError('WRITE_UNCERTAIN', '上传会话指向非允许地址，已停止发送凭据')
    async def stream():
        with Path(item['path']).open('rb') as source:
            while chunk := source.read(65536):
                yield chunk
    data = json.loads(await http.request('PUT', location, content=stream(),
        headers={**headers,'Content-Length':str(item['size']),'Content-Type':item['mime_type']}))
    snippet = data.get('snippet', {}) if isinstance(data, dict) else None
    status = data.get('status', {}) if isinstance(data, dict) else None
    if (not isinstance(snippet, dict) or snippet.get('channelId', connection['account_id']) != connection['account_id']
            or not isinstance(status, dict) or status.get('uploadStatus') in ('failed', 'rejected', 'deleted')):
        raise ReachError('WRITE_UNCERTAIN', '上传响应与频道或提交状态不符，请核对原操作，不要重发')
    video_id = data.get('id', '')
    if not isinstance(video_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{11}', video_id):
        raise ReachError('WRITE_UNCERTAIN', '上传没有返回视频ID，请先核对频道')
    # API projects without a successful audit may force uploaded videos private.
    actual_visibility = status.get('privacyStatus', 'unknown')
    return ReachResult('youtube', 'youtube-api', status='partial',
        receipt={'action':'upload_video','remote_id':video_id,'account_id':connection['account_id'],
            'url':'https://www.youtube.com/watch?v=' + video_id,'stage':'uploaded',
            'requested_visibility':request.visibility,'visibility':actual_visibility},
        warnings=[UPLOAD_WARNINGS['uploaded']])
