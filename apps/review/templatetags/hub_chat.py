"""``{% hub_chat %}``: the workspace chat panel, rendered into every workspace page by ``base.html``."""

from django import template

from apps.members.decorators import membership_permissions

from .. import chat

register = template.Library()


def panel_context(request, workspace, *, oob=False):
    perms = membership_permissions(request)
    pending = chat.open_request(workspace)
    return {
        "request": request,
        "workspace": workspace,
        "chat_messages": chat.history(workspace),
        "chat_working": pending.status if pending else "",
        "chat_token": chat.state_token(workspace),
        "chat_change": chat.last_change_id(workspace),
        "can_send": perms.get("approve_posts", False),
        "oob": oob,
    }


@register.inclusion_tag("review/chat/panel.html", takes_context=True)
def hub_chat(context):
    request = context.get("request")
    workspace = getattr(request, "workspace", None) if request else None
    if workspace is None or not membership_permissions(request).get("create_posts", False):
        return {"show": False}
    return {"show": True, **panel_context(request, workspace)}
