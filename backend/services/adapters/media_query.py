"""Observe a previously bound KIE order without issuing another generation."""

from core.config import get_settings
from core.database_guard import require_database_ready
from services.adapters.factory import get_image_model_config, get_video_model_config
from services.adapters.types import ModelProvider


async def query_bound_media(task: dict) -> str:
    """Accept a freshly reloaded task and expose only the original order's state."""
    lookup = {"image": get_image_model_config, "video": get_video_model_config}
    get_config = lookup.get(task.get("type"))
    config = get_config(task.get("model_id")) if get_config else None
    external = task.get("external_task_id")
    if (
        not config or config["provider"] != ModelProvider.KIE
        or not isinstance(external, str) or not external.strip() or external != external.strip()
        or external in {"unknown", str(task.get("id")), str(task.get("client_task_id"))}
    ):
        raise ValueError("Unbound media order")

    from services.adapters.kie import KieClient

    key = get_settings().kie_api_key
    if not key:
        raise ValueError("KIE query unavailable")
    async with KieClient(key) as client:
        require_database_ready()
        response = await client.query_task(external)
        if response.task_id != external or not response.state:
            raise ValueError("Unconfirmed media receipt")
        return response.state.value
