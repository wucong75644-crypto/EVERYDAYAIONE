"""Website files, real local registry and desktop HTTP routes. No remote storage calls."""
import base64
import hashlib
from pathlib import Path

from tests.test_desktop_workspace_storage import BASE, api, database, png  # noqa: F401


async def test_list_search_and_file_chunks(api):
    client, actor, other, ws = api
    root = Path(ws._executor(actor).workspace_root)
    nested = root / '商品' / '主图'
    nested.mkdir(parents=True)
    (root / 'a.txt').write_bytes(b'abc')
    for folder in (nested, root):
        (folder / '素材.png').write_bytes(png())
    for hidden in ('.private', 'staging', 'knowledge-private'):
        (root / hidden).mkdir()
        (root / hidden / '素材.png').write_bytes(png())
    (root / 'link').symlink_to(nested)
    first = (await client.get(BASE + '/list?limit=1')).json()
    assert first['path'] == '.'
    file = first['items'][0]
    assert file['name'] == 'a.txt' and file['sha256'] == hashlib.sha256(b'abc').hexdigest()
    content = BASE + '/assets/' + file['asset_id'] + '/content?offset=1&limit=2'
    response = await client.get(content)
    assert response.status_code == 200, response.text
    assert base64.b64decode(response.json()['data']) == b'bc'
    token = first['next_cursor']
    assert len(token) == 64
    next_url = BASE + '/list?cursor=' + token
    rest = (await client.get(next_url)).json()
    assert [x['name'] for x in rest['items']] == ['商品', '素材.png']
    assert rest['next_cursor'] is None
    assert (await client.get(next_url, params={'cursor': token, 'path': '商品'})).status_code == 400
    for headers in ({'X-Org-Id': other.org_id}, {'Authorization': 'Bearer ' + other.user_id}):
        assert (await client.get(content, headers=headers)).status_code == 404
        assert (await client.get(BASE + '/list', headers=headers)).json()['items'] == []
    result = (await client.get(BASE + '/search?q=素材')).json()['items']
    assert len({row['asset_id'] for row in result}) == 2
    assert {row['workspace_path'] for row in result} == {'素材.png', '商品/主图/素材.png'}
    filtered = (await client.get(BASE + '/search?q=素材&path=商品')).json()['items']
    assert filtered == [x for x in result if '/' in x['workspace_path']]
    for path in ('../', '/tmp', 'link', 'staging', '.private'):
        assert (await client.get(BASE + '/list', params={'path': path})).status_code in (400, 404)


async def test_missing_digest_deleted_and_replaced(api, database):
    client, actor, _, ws = api
    root = Path(ws._executor(actor).workspace_root)
    root.mkdir(parents=True, exist_ok=True)
    path = root / 'foo.png'
    path.write_bytes(png())
    item = (await client.get(BASE + '/list')).json()['items'][0]
    with database.pool.connection() as conn:
        conn.execute('UPDATE user_assets SET content_sha256=NULL WHERE id=%s', (item['asset_id'],))
    assert (await client.get(BASE + '/list')).json()['items'] == [item]
    path.write_bytes(png('red'))
    assert (await client.get(BASE + '/list')).json()['items'] == []
    assert (await client.get(BASE + '/assets')).json()['data'] == []
    path.write_bytes(png())
    with database.pool.connection() as conn:
        conn.execute("UPDATE user_assets SET status='deleted' WHERE id=%s", (item['asset_id'],))
    assert (await client.get(BASE + '/list')).json()['items'] == []
