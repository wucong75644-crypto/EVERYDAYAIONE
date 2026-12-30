"""Bootstrap must advertise only model-authorized, installed operations."""
from dataclasses import replace
from unittest.mock import Mock

from services.desktop_catalog import DESKTOP_CHATS, IMAGE_ALIASES, DesktopCatalog


def test_workspace_switches_follow_employee_grants_and_archive_schema():
    qwen = replace(DESKTOP_CHATS[0], vision=True)
    generation, edit = IMAGE_ALIASES['everydayai-image-sunburst']
    allowed = {generation, edit, qwen.model_id}
    ready = Mock(return_value=False)
    installed = Mock(return_value=True)

    def catalog(probe, **switches):
        return DesktopCatalog(chats=(qwen,), workspace_outputs_ready=probe, **switches,
                              workspace_ready=installed if probe else None,
                              allow=lambda o, u, m: u == 'employee' and m in allowed)

    def flags(source, user='employee'):
        caps = source('company', user)['capabilities']
        return tuple(caps[k] for k in ('workspace', 'workspace_chat', 'workspace_edit', 'workspace_outputs'))

    assert flags(catalog(None)) == (False, False, False, False)
    assert flags(catalog(ready, workspace_chat=False)) == (True, False, True, False)
    assert flags(catalog(ready, workspace_edit=False)) == (True, True, False, False)
    live = catalog(ready)
    assert flags(live) == (True, True, True, False)
    ready.return_value = True
    assert flags(live) == (True, True, True, True)
    assert flags(live, 'unsubscribed') == (True, False, False, False)
    installed.return_value = False
    assert flags(live) == (False, False, False, False)
    installed.return_value = True
    allowed.remove(edit)
    assert flags(live) == (True, True, False, True)
    allowed.clear()
    assert flags(live) == (True, False, False, False)
    ready.assert_called_with()
