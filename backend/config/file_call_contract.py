"""Model-facing file selectors. Runtime resolution remains the authority."""

FILE_LISTING_GUIDANCE = (
    "列出多个文件供选择时，用「序号 | 文件名 | 文件编号」逐行展示。序号从1连续递增，文件编号原样复制该行的 file_id（fid_ 开头）。"
    "可缩短显示名、自由排序，展示序号不等于搜索序号。不从显示名拼路径。"
    "读取时核对同一行的完整相对路径。文件编号和资源引用不是路径。"
    "签名引用和调用示例 仅用于工具调用，不写进用户可见回复。"
)


def selector_parameters(name, parameters):
    """The same selector shapes for canonical tools and model validation."""
    import copy
    from services.agent.file_id import FID_PATTERN
    from services.file_resources import FileReferenceCodec
    if name != 'file_delete':
        return parameters
    result = copy.deepcopy(parameters)
    props = result['properties']
    names = ('resource_refs', 'file_ids', 'files')
    for key in names:
        field = props[key]
        scalar = {'type': 'string', 'minLength': 1}
        if key in {'file_id', 'file_ids'}:
            scalar['pattern'] = FID_PATTERN
        elif key in {'resource_ref', 'resource_refs'}:
            scalar['pattern'] = '^' + FileReferenceCodec.prefix
        description = field.get('description', '')
        props[key] = {'description': description, 'anyOf': [scalar, {'type': 'array', 'items': scalar}]}
    # Arrays omitted/empty alongside another real target retain their existing semantics.
    result['anyOf'] = [{'required': [key], 'properties': {key: {'anyOf': [
        {'type': 'string', 'minLength': 1}, {'type': 'array', 'minItems': 1}]}}} for key in names]
    result['examples'] = [{'resource_refs': ['fref1_example']}, {'file_ids': 'fid_a3f2b1c9'}]
    return result
