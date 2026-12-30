"""A factual, turn-scoped view of requests and their actual media objects.

No prose classification lives here. Client quotes and model selections retain
their provenance; neither is promoted to a new upload or user authorization.
"""
from __future__ import annotations

import copy


async def bind_regeneration(db, snapshot, task):
    """Bind a replacement to its source before freezing this turn's request catalog."""
    if snapshot.get('catalog_version') != 2:
        return
    rows = snapshot.get('requests') or []
    # The scoped Actor RPC returns the current input followed by up to 11
    # earlier requests, newest first. Equal content only narrows the lookup.
    if len(rows) < 3 or rows[0].get('message_id') != snapshot.get('input_message_id'):
        return
    by_input = {}
    for row in rows[1:]:
        if row.get('task_id') and row.get('message_id') and row.get('source_sha256'):
            by_input.setdefault(row['source_sha256'], []).append(row)
    repeated = [peers for peers in by_input.values() if len(peers) > 1]
    if not repeated:
        return
    query = (db.table('tasks').select("id,request_params->>'_regenerated_input_id' AS original")
             .eq('conversation_id', task['conversation_id']).eq('user_id', task['user_id'])
             .eq('type', 'chat').eq("request_params->>'operation'", 'regenerate')
             .in_('id', [r['task_id'] for peers in repeated for r in peers]))
    query = query.eq('org_id', task['org_id']) if task.get('org_id') else query.is_('org_id', 'null')
    origins = {str(row['id']): row.get('original') for row in (await query.execute()).data}
    replaced = [task_id for peers in repeated for task_id in _superseded(peers, origins)]
    if replaced:
        snapshot['regenerated_source_tasks'] = replaced


def _superseded(peers, origins):
    # An explicit link joins siblings and descendants even if the original
    # message has aged out of the window. Independent resends have no link.
    links = {}
    for row in peers:
        parent = origins.get(row['task_id'])
        if parent:
            child = row['message_id']
            links.setdefault(parent, set()).add(child)
            links.setdefault(child, set()).add(parent)

    visited = set()
    for index, row in enumerate(peers):
        if row['message_id'] in visited:
            yield row['task_id']
        if row['task_id'] not in origins or row.get('task_status') != 'completed':
            continue
        if not origins[row['task_id']]:
            # Legacy regeneration had no parent ID. Older identical inputs
            # remain ambiguous until explicitly quoted.
            yield from (older['task_id'] for older in peers[index + 1:])
            break
        pending = [row['message_id']]
        while pending:
            message = pending.pop()
            if message not in visited:
                visited.add(message)
                pending.extend(links.get(message, ()))


def source_for(group, requests):
    creator = group.get('creation_task_id') or group['root_task_id']
    return next((row for row in requests if row.get('task_id', row['root_task_id']) == creator), None)


def project(snapshot, groups, resolution, *, planner_fields=True):
    requests = []
    source_rows = snapshot['requests']
    by_message = {row['message_id']: row for row in source_rows}
    by_image = {(image['source_message_id'], image['content_index']): image
                for image in snapshot.get('image_results', ())}

    def image_entry(image):
        if not planner_fields:
            return copy.deepcopy(image)
        reference = image['reference']
        return {**copy.deepcopy(image), 'target_fields': {'kind': 'image',
                'source_message_id': reference['message_id'], 'content_index': reference['content_index']}}

    def origin(reference):
        source = by_message.get(reference.get('message_id'))
        generated = by_image.get((reference.get('message_id'), reference.get('content_index')))
        if source is not None:
            available = any(i['reference']['content_index'] == reference.get('content_index') for i in source.get('images', ()))
            return {'kind': 'user_message' if available else 'reference_not_found_in_message',
                    'message_id': source['message_id'], 'turn_number': source.get('turn_number')}
        if generated is not None:
            return {'kind': generated.get('origin_kind', 'generated_result'), 'message_id': generated['source_message_id'],
                    'for_message_id': generated.get('generated_for_message_id'),
                    'turn_number': generated.get('original_turn', generated.get('generated_for_turn'))}
        return {'kind': 'history_not_in_recent_index'}

    saved = []
    for group in groups:
        row = source_for(group, source_rows)
        entry = {key: copy.deepcopy(value) for key, value in group.items() if key != 'item_inputs'}
        entry['source_request'] = ({'message_id': row['message_id'], 'turn_number': row.get('turn_number'),
                                    'text_excerpt': (row.get('text_excerpt') or '')[:200],
                                    'text_requires_read': row.get('text_requires_read', False) or len(row.get('text_excerpt') or '') > 200} if row else None)
        # Preserve user-authored titles. Historical labels are never statements
        # about the current turn; source_request is the authoritative provenance.
        if row and row.get('task_id') in snapshot.get('regenerated_source_tasks', ()):
            entry['superseded_by_regeneration'] = True
        entry['title_provenance'] = 'saved_document_title_not_current_turn'
        if row:
            entry['display_label'] = f"第{row['turn_number']}轮：{row['text_excerpt'][:100]}" if row.get('turn_number') else row['text_excerpt'][:100]
        else:
            entry['display_label'] = '历史保存稿；来源轮次未在最近索引中'
        entry['document_title'] = entry['title']
        entry['title'] = entry['display_label']
        for item in entry['items']:
            published = [i for i in snapshot.get('image_results', ()) if i.get('task_id') and i['task_id'] == item.get('image_task_id')]
            if published:
                item['operation_status'] = item.pop('image_status', None)
                item['result_status'] = 'published'
                item['published_results'] = copy.deepcopy(published)
        saved.append(entry)

    for row in source_rows:
        entry = copy.deepcopy(row)
        entry['images'] = [image_entry(i) for i in row.get('images', ())]
        entry['new_uploads'] = [image_entry(i) for i in row.get('images', ()) if not i.get('client_reference')]
        entry['quoted_images'] = [{**image_entry(i), 'reference_provenance': 'client_supplied_quote',
                                   'original_source': origin(i['client_reference'])}
                                  for i in row.get('images', ()) if i.get('client_reference')]
        entry['selected_images'] = [{**copy.deepcopy(i), 'reference_provenance': 'model_selection',
                                    'original_source': origin(i.get('reference', {}))}
                                   for i in row.get('selected_images', ())]
        entry['saved_contents'] = [{key: g[key] for key in ('artifact_id', 'revision', 'title')}
                                  for g in saved if (g.get('source_request') or {}).get('message_id') == row['message_id']]
        entry['generated_results'] = [copy.deepcopy(i) for i in snapshot.get('image_results', ())
                                      if i.get('generated_for_message_id') == row['message_id']]
        entry['chat_turn_status'] = entry.pop('task_status', None)
        requests.append(entry)

    current = next((r for r in requests if r['message_id'] == snapshot['input_message_id']), None)
    return {'recent_requests': requests, 'saved_groups': saved, 'current_turn': current}
