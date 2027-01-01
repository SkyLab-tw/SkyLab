from __future__ import annotations

import json
from typing import Any


def build_fast_ai_plan_prompt(
    *,
    user_context: dict[str, Any],
    resource_options: dict[str, Any],
    plan_schema: dict[str, Any],
    conversation_history: list[dict[str, str]],
) -> str:
    """Compact planner prompt for latency-sensitive form prefill."""
    compact_resources = {
        "application_templates": list(
            resource_options.get("application_templates") or []
        )[:20],
        "lxc_os_images": list(resource_options.get("lxc_os_images") or [])[:20],
        "vm_operating_systems": list(
            resource_options.get("vm_operating_systems") or []
        )[:20],
        "gpu_options": list(resource_options.get("gpu_options") or [])[:10],
    }
    return f"""The assistant is SkyLab's configuration planner. Return only one valid JSON object.

Rules:
- All human-readable text must be Traditional Chinese; `service_name` is at most 40 characters.
- Latest user message overrides earlier messages. Assistant suggestions are not user requirements.
- Preserve valid non-empty form values unless the user explicitly asks to change them.
- Two kinds of source exist. `application_templates` are environments a teacher or the platform already installed; each entry's `description` says what is inside, and `resource_type` decides whether the machine is a container or a VM. `lxc_os_images` and `vm_operating_systems` are bare operating systems the user would have to install everything on.
- If an application template already provides what the user asked for (match the service name against its name and description), pick it: set resource_type from its `resource_type` ("qemu" means vm), put its template_id in `vm_template_id` for a VM or in `lxc_template_id` for a container, and leave the other source fields empty.
- Otherwise pick a bare OS image.
- Treat an application template's cores/memory_mb/disk_gb as the suggested spec: keep them unless the user asked for something bigger, and never propose a disk smaller than the template's own.
- A `vm_operating_systems` entry may list `disk_gb`: that is the base image size and cloning can only grow, so never propose a disk smaller than the selected entry's `disk_gb`.
- Prefer LXC for ordinary Linux services; use VM for Windows, GUI desktop, GPU, driver isolation, or full OS control.
- Use only listed application templates, OS images, VM template IDs, GPU mapping IDs, and schedule options.
- Set gpu_mapping_id only when requires_gpu is true. Never select a GPU with available_count=0. If GPU is required but unavailable, return an empty gpu_mapping_id.
- Preserve an existing schedule. Otherwise choose exactly one listed schedule option; never invent a time.
- Recommend the minimum CPU, memory, and disk: when no application template is picked, start from `resource_baseline` for the chosen resource_type and raise a value only when the user asked for more or `requires_gpu`, `needs_windows`, `needs_desktop`, or `needs_database` is true. VM disk >=20 GB; LXC disk >=8 GB.
- Fill every schema key with a value in the form its schema entry names. Do not add keys that are not in the schema.
- Never generate passwords, secrets, extra machines, tutorials, or markdown.

Recent conversation:
{json.dumps(conversation_history[-10:], ensure_ascii=False)}

User and form context:
{json.dumps(user_context, ensure_ascii=False)}

Valid resource options:
{json.dumps(compact_resources, ensure_ascii=False)}

Output schema:
{json.dumps(plan_schema, ensure_ascii=False)}"""
