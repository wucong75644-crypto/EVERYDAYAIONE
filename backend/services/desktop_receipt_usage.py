"""Optional usage counters on the existing order, independent of credit settlement."""
from services.desktop_kie_models import KIE_CHATS
from services.model_cache_usage import token_count


DETAILS = {
    'cached_tokens': ('prompt_tokens_details', 'prompt_tokens'),
    'cache_creation_input_tokens': ('prompt_tokens_details', 'prompt_tokens'),
    'reasoning_tokens': ('completion_tokens_details', 'completion_tokens'),
}


METRICS = frozenset(('videos', 'images', 'prompt_tokens', 'completion_tokens', 'total_tokens',
                     'input_tokens', 'output_tokens', *DETAILS))
_PUBLIC_TOTALS = (METRICS - DETAILS.keys()) | {'kie_cost_micros', 'kie_carry_micros'}


def _within(value, total):
    return token_count(value) is not None and token_count(total) is not None and value <= total


def chat_metrics(completion):
    """Provider totals remain the sole basis of the existing employee tariff."""
    usage = dict(completion.usage)
    for key, (group, total) in DETAILS.items():
        value = completion.usage_details.get(group, {}).get(key)
        if _within(value, usage.get(total)):
            usage[key] = value
    return usage


def public_usage(metrics):
    """Preserve legacy fields and KIE microcredit receipts; omit absent details."""
    if not isinstance(metrics, dict):
        return {}
    usage = {k: v for k, v in metrics.items() if k in _PUBLIC_TOTALS and type(v) is int and v >= 0}
    for key, (group, total) in DETAILS.items():
        value = metrics.get(key)
        if _within(value, usage.get(total)):
            usage.setdefault(group, {})[key] = value
    return usage


def _number(key):
    # Keys come only from the fixed literals below. Guard before casting, so
    # a malformed historical receipt cannot disable the whole org report.
    return f"""CASE WHEN jsonb_typeof(usage->'{key}')='number'
        AND usage->>'{key}' ~ '^[0-9]{{1,16}}$'
        THEN (usage->>'{key}')::bigint END"""


# One row per order. Never join credits_history or add the running KIE carry.
# The numerator and denominator of the hit rate come from the same receipts.
_AGGREGATE = f"""
WITH receipts AS (
    SELECT user_id,alias,model_id,phase,actual,maximum,
           route='/api/v1/chat/completions' AND phase='confirmed' AS chat,
           {_number('total_tokens')} AS tokens,
           {_number('images')} AS images,
           {_number('videos')} AS videos,
           {_number('prompt_tokens')} AS prompt,
           {_number('completion_tokens')} AS output,
           {_number('cached_tokens')} AS hits,
           {_number('cache_creation_input_tokens')} AS writes,
           {_number('reasoning_tokens')} AS reasoning,
           {_number('kie_cost_micros')} AS cost
    FROM desktop_inference
    WHERE org_id=%s AND created_at>=%s AND created_at<%s
), measured AS (
    SELECT *, chat AND prompt BETWEEN 1 AND 9007199254740991 AND hits <= prompt AS comparable
    FROM receipts
)
SELECT user_id,alias,model_id,phase,count(*) requests,
       sum(actual) credits, sum(tokens) tokens, sum(images) images, sum(videos) videos,
       sum(prompt) FILTER (WHERE chat AND prompt <= 9007199254740991) prompt_tokens,
       sum(output) FILTER (WHERE chat AND output <= 9007199254740991) completion_tokens,
       sum(hits) FILTER (WHERE comparable) cached_tokens,
       sum(writes) FILTER (WHERE chat AND writes <= prompt AND prompt <= 9007199254740991)
           cache_creation_input_tokens,
       sum(reasoning) FILTER (WHERE chat AND reasoning <= output AND output <= 9007199254740991)
           reasoning_tokens,
       nullif(count(*) FILTER (WHERE chat), 0) AS chat_requests,
       count(*) FILTER (WHERE comparable) AS cache_reported_requests,
       sum(prompt) FILTER (WHERE comparable) AS cache_eligible_prompt_tokens,
       sum(cost) FILTER (WHERE chat AND model_id=ANY(%s) AND cost <= maximum::bigint*1000000)
           kie_cost_micros
FROM measured
GROUP BY user_id,alias,model_id,phase ORDER BY user_id,alias,model_id,phase
"""


def organization_usage(cur, org_id, since, until):
    """Called only after a fresh membership/role check under the org RLS scope."""
    cur.execute(_AGGREGATE, (org_id, since, until, list(KIE_CHATS)))
    rows = cur.fetchall()
    for row in rows:
        requests = row.pop('chat_requests')
        if not requests:
            row['cache_reported_requests'] = None
        row['cache_coverage'] = row['cache_reported_requests'] / requests if requests else None
        eligible = row['cache_eligible_prompt_tokens']
        row['cache_hit_rate'] = float(row['cached_tokens'] / eligible) if eligible else None
        micros = row['kie_cost_micros']
        row['kie_credits'] = None if micros is None else f'{micros / 1_000_000:.6f}'
    return rows
