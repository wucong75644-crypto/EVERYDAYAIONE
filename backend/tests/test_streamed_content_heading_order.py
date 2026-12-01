"""Provider key order is irrelevant to the complete-Markdown contract."""
import copy
from jsonschema import Draft202012Validator
from services.adapters.dashscope.chat_adapter import DashScopeChatAdapter
from services.adapters.dashscope.responses import response_tools
from services.task_execution.content_block_contract import save_schema


def test_final_wire_examples_match_optional_index_schema():
    tool=save_schema();original=copy.deepcopy(tool)
    adapter=DashScopeChatAdapter(api_key='unused',model='qwen3.8-flash')
    body=adapter._request_body([],stream=True,reasoning_effort=None,thinking_mode='disabled',tools=[tool])
    for function in (body['tools'][0]['function'],response_tools([tool],())[0]):
        schema=function['parameters']
        for sample in schema['examples']:Draft202012Validator(schema).validate(sample)
        assert 'title' not in schema['$defs']['ContentItem']['required']
        assert 'title' not in schema['$defs']['ContentBlock']['required']
        assert 'text_format' not in schema['$defs']['ContentDocument']['properties']
        assert 'JSON字段只是承载位置' in function['description']
        assert '不依赖JSON字段顺序' in function['description']
    assert original==tool


def test_plain_text_and_title_last_remain_valid():
    schema=save_schema()['function']['parameters']
    for sample in ({'text':'普通一段话'}, {'document':{'items':[{'blocks':[
        {'text':'# 方案一\n\n## 画面要求\n\n正文','title':'可选搜索词'}],'title':'可选方案别名'}]}}):
        Draft202012Validator(schema).validate(sample)
