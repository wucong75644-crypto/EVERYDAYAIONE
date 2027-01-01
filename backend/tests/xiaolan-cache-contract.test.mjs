import assert from 'node:assert/strict';
import test from 'node:test';
import {readFileSync} from 'node:fs';

function parseXiaolanUsage(u) {
  const d = u.prompt_tokens_details;
  const valid = x => Number.isFinite(x) && x >= 0 ? x : undefined;
  const read = valid(d?.cached_tokens ?? u.prompt_cache_hit_tokens ?? u.cached_tokens);
  const write = valid(d?.cache_write_tokens ?? d?.cache_creation_input_tokens ?? u.cache_creation_input_tokens) ?? 0;
  const {prompt_tokens:p, completion_tokens:o, total_tokens:t} = u;
  const r = read ?? 0;
  for (const n of [p,o,t,r,write]) assert.ok(Number.isSafeInteger(n) && n >= 0);
  assert.ok(r + write <= p && t >= p + o);
  return {input:p-r-write, output:o, cacheRead:r, cacheWrite:write,
    state:read === undefined ? 'unavailable' : 'available',
    contextTokens:p, totalTokens:t, cacheHitRate:read !== undefined && p ? r/p : null};
}

const base = {prompt_tokens:4771, completion_tokens:4, total_tokens:4775};
const large = {prompt_tokens:12000, completion_tokens:100, total_tokens:12100};
function check(name, usage, input, read, write) {
  test(name, () => {
    const result = parseXiaolanUsage(usage);
    assert.deepEqual(result, {input, output:usage.completion_tokens, cacheRead:read ?? 0,
      cacheWrite:write, state:read == null ? 'unavailable' : 'available',
      contextTokens:usage.prompt_tokens, totalTokens:usage.prompt_tokens + usage.completion_tokens,
      cacheHitRate:read == null ? null : read/usage.prompt_tokens});
  });
}
for (const [read,write,input] of [[0,4763,8],[4746,17,8],[0,0,4771]]) {
  check('read '+read+' write '+write, {...base,prompt_tokens_details:{
    cached_tokens:read,cache_creation_input_tokens:write}}, input,read,write);
}
check('unknown',base,4771,null,0);
check('read only',{...large,prompt_tokens_details:{cached_tokens:10000}},2000,10000,0);
check('aliases',{...large,prompt_cache_hit_tokens:10000,cache_creation_input_tokens:500},1500,10000,500);
test('overlap',()=>assert.throws(()=>parseXiaolanUsage({prompt_tokens:1000,completion_tokens:20,
  total_tokens:1020,prompt_tokens_details:{cached_tokens:900,cache_creation_input_tokens:500}})));
test('bad total',()=>assert.throws(()=>parseXiaolanUsage({prompt_tokens:1000,completion_tokens:100,total_tokens:1000})));
if (process.env.XL_CACHE_FIXTURES) {
  for (const row of JSON.parse(readFileSync(process.env.XL_CACHE_FIXTURES,'utf8'))) check(...row);
}
