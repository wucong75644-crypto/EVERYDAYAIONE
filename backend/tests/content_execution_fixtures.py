"""Explicit whole-plan selection for tests whose intent is to use every block."""
from services.task_execution import content_objects as co


def compile_all_saved_blocks(state, name, arguments, reference):
    if name == 'generate_image' and 'block_ids' not in reference:
        _, document, item = co.load(state, reference)
        if document.text_format:
            reference = {**reference, 'block_ids': [b.id for b in (*document.shared_blocks, *item.blocks)]}
    return co.compile_input(state, name, arguments, reference)
