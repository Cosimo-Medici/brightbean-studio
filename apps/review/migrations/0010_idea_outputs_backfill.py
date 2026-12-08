"""Fill the formats of the ideas already on the board, and an output record for each idea already written (EXE-282).

* Every researched idea came from the Sunday research and was a LinkedIn idea:
  its origin is ``weekly``, and its suggested and selected formats are
  ``["linkedin"]``. A value already set is kept.
* Every card linked to a post gets a LinkedIn output linked to that post. It
  reads Writing while the card is in **Writing**, and Written otherwise.
* Every write request still open for a card with no post gets a LinkedIn output
  linked to that request: Queued while the request waits, Writing once the Mac
  claimed it.

Running it again creates no second row. Reversing it removes nothing: the
outputs and formats it filled are the state the hub keeps.
"""

from django.db import migrations

WRITING = "Writing"


def backfill(apps, schema_editor):
    ReviewIdea = apps.get_model("review", "ReviewIdea")
    IdeaOutput = apps.get_model("review", "IdeaOutput")
    Idea = apps.get_model("composer", "Idea")
    WorkspaceChatRequest = apps.get_model("review", "WorkspaceChatRequest")

    for row in ReviewIdea.objects.all().iterator():
        fields = []
        if not row.origin:
            row.origin = "weekly"
            fields.append("origin")
        if row.suggested_formats is None:
            row.suggested_formats = ["linkedin"]
            fields.append("suggested_formats")
        if row.formats is None:
            row.formats = ["linkedin"]
            fields.append("formats")
        if fields:
            row.save(update_fields=fields)

    for idea in Idea.objects.filter(post__isnull=False).select_related("group").iterator():
        if IdeaOutput.objects.filter(idea_id=idea.id, format="linkedin").exists():
            continue
        in_writing = bool(idea.group_id and idea.group.name == WRITING)
        IdeaOutput.objects.create(
            workspace_id=idea.workspace_id,
            idea_id=idea.id,
            format="linkedin",
            post_id=idea.post_id,
            status="writing" if in_writing else "written",
        )

    open_requests = WorkspaceChatRequest.objects.filter(
        idea__isnull=False, idea__post__isnull=True, status__in=("queued", "claimed")
    ).order_by("created_at")
    for request in open_requests.iterator():
        if IdeaOutput.objects.filter(idea_id=request.idea_id, format="linkedin").exists():
            continue
        IdeaOutput.objects.create(
            workspace_id=request.workspace_id,
            idea_id=request.idea_id,
            format="linkedin",
            request_id=request.id,
            status="writing" if request.status == "claimed" else "queued",
            created_by_id=request.created_by_id,
        )


class Migration(migrations.Migration):
    dependencies = [
        ("composer", "0024_platformpost_planned_at"),
        ("review", "0009_idea_formats_and_outputs"),
    ]

    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
