"""Prepare an owned archive for download, reusing OSS headers without regenerating bytes."""
from uuid import UUID, NAMESPACE_URL, uuid5

from services.handlers.native_video_storage import object_key, receipt
from services.oss_service import get_oss_service, _build_upload_headers
from services.workspace_coordination import finish_file_io


async def prepare(row, index):
    if row['state'] != 'success' or row['storage_state'] != 'stored':
        raise ValueError('Permanent archive is not ready')
    urls = row['archived_urls']
    if type(index) is not int or not 0 <= index < len(urls):
        raise ValueError('Invalid video index')
    task = {'id': str(uuid5(UUID(str(row['id'])),str(index))),
            'user_id': str(uuid5(NAMESPACE_URL,'everydayai:personal-kie-mcp')), 'org_id':None}
    oss=get_oss_service();key=object_key(task)
    if oss.get_url(key) != urls[index]:
        raise ValueError('Archive is not an owned task output')
    before=await finish_file_io(oss.bucket.head_object,key)
    saved=receipt(oss,task,key,before)
    filename='kie-video-'+str(row['id'])+'-'+str(index+1)+'.mp4'
    if not str(before.headers.get('content-disposition','')).lower().startswith('attachment;'):
        headers={**_build_upload_headers('video/mp4',filename),
                 **{k:v for k,v in before.headers.items() if k.lower().startswith('x-oss-meta-')}}
        await finish_file_io(oss.bucket.update_object_meta,key,headers)
        metadata=await finish_file_io(oss.bucket.head_object,key)
        if not str(metadata.headers.get('content-disposition','')).lower().startswith('attachment;'):
            raise ValueError('Attachment headers were not confirmed at origin')
        after=receipt(oss,task,key,metadata)
        if after['content_sha256']!=saved['content_sha256'] or after['size']!=saved['size']:
            raise ValueError('Stored video changed during header preparation')
    return {'url':saved['url'],'filename':filename,'size':saved['size'],'sha256':saved['content_sha256'],
            'source':'owned_cdn','generation_submitted':False,
            'resource':{'type':'resource_link','uri':saved['url'],'name':filename,'mimeType':'video/mp4'},
            'guidance':'Use the local bridge or host ui/download-file; CDN cached headers alone do not prove a browser download. Never open a playback page as a silent download fallback.'}
