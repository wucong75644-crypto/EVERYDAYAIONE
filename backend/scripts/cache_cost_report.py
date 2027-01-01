"""Aggregate a single tariff cohort from sanitized LLM_CACHE_USAGE receipts."""
import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path

GROUP = ('provider', 'model', 'protocol', 'source', 'task_kind')
TOKENS = ('prompt_tokens', 'completion_tokens', 'reasoning_tokens', 'cached_tokens',
          'cache_creation_input_tokens', 'uncached_tokens')
BILL = dict(ordinary='uncached_tokens', write='cache_creation_input_tokens',
            read='cached_tokens', output='completion_tokens')


def parse_rates(raw, fields=BILL):
    result = {}
    for model, prices in raw.items():
        values = {k: Decimal(str(prices[k])) for k in fields}
        if not all(v.is_finite() and v >= 0 for v in values.values()):
            raise ValueError("Invalid tariff")
        result[model] = values
    return result


def report(lines, rates, kie_rates=None):
    groups = defaultdict(Counter)
    invalid = 0
    for line in lines:
        if 'LLM_CACHE_USAGE ' not in line:
            continue
        try:
            event = json.loads(line.partition('LLM_CACHE_USAGE ')[2])
            key = tuple(event[k] for k in GROUP)
            if not all(isinstance(s, str) and re.fullmatch(r'[A-Za-z0-9_./-]{1,100}', s) for s in key):
                raise ValueError
            if not all(type(event[k]) is int and 0 <= event[k] < 2**53
                       for k in TOKENS if event.get(k) is not None):
                raise ValueError
            prompt = event.get('prompt_tokens')
            if prompt is not None and sum(event.get(k) or 0 for k in
                                          ('cached_tokens', 'cache_creation_input_tokens')) > prompt:
                raise ValueError
            if all(event.get(k) is not None for k in BILL.values()) and (
                    sum(event[BILL[k]] for k in ('ordinary', 'write', 'read')) != prompt):
                raise ValueError
            amount = event.get('kie_credits')
            if amount is not None and (key[0] != 'kie' or not isinstance(amount, str)
                                       or not re.fullmatch(r'[0-9]{1,12}(?:[.][0-9]{1,6})?', amount)):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            invalid += 1
            continue
        c = groups[key]
        c['receipts'] += 1
        for k in TOKENS:
            if event.get(k) is not None:
                c[k] += event[k]
                c[k+'_known'] += 1
        if amount is not None:
            c['kie_credits'] += Decimal(amount)
            c['credits_known'] += 1
        if event.get('cached_tokens') is not None and prompt:
            c['reported_reads'] += 1
            c['measured_input'] += event['prompt_tokens']
            c['measured_read'] += event['cached_tokens']
            c['zero_reads'] += int(event['cached_tokens'] == 0)
    rows = []
    for key, c in sorted(groups.items()):
        row = dict(zip(GROUP, key))
        row.update(c)
        row['hit_ratio'] = c['measured_read']/c['measured_input'] if c['measured_input'] else None
        row['coverage'] = c['reported_reads'] / c['receipts']
        price = rates.get(row['model'])
        if (price and row['provider'] == 'dashscope'
                and all(c[k+'_known'] == c['receipts'] for k in BILL.values())):
            costs = {k: c[field]*price[k]/1_000_000 for k, field in BILL.items()}
            row['estimated_cny'] = sum(costs.values())
            row['estimated_components_cny'] = costs
            row['vs_uncached_input_cny'] = (c['prompt_tokens']*price['ordinary']/1_000_000
                                             - sum(costs[k] for k in ('ordinary','write','read')))
            row['negative_savings'] = row['vs_uncached_input_cny'] < 0
        kie = (kie_rates or {}).get(row['model'])
        if (kie and row['provider'] == 'kie' and c['credits_known'] == c['receipts']
                and c['prompt_tokens_known'] == c['completion_tokens_known'] == c['receipts']):
            baseline = (c['prompt_tokens'] * kie['ordinary']
                        + c['completion_tokens'] * kie['output']) / 1_000_000
            row['estimated_uncached_credits'] = baseline
            row['vs_uncached_credits'] = baseline - c['kie_credits']
            row['negative_savings'] = row['vs_uncached_credits'] < 0
        rows.append(row)
    return dict(invalid=invalid, groups=rows)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rates', type=Path)
    parser.add_argument('--kie-rates', type=Path)
    args = parser.parse_args()
    path = args.rates
    kie = parse_rates(json.loads(args.kie_rates.read_text()), ('ordinary', 'output')) if args.kie_rates else {}
    rates = parse_rates(json.loads(path.read_text())) if path else {}
    print(json.dumps(report(sys.stdin, rates, kie), default=str, indent=2))
