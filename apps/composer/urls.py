from django.urls import path

from . import views

app_name = "composer"

# The manual composer is gone (EXE-282). Posts are written on the Mac and
# reviewed on the LinkedIn posts and Tweets pages. What stays here: the Ideas
# board, the media stream the review pages play from, and tag creation.
urlpatterns = [
    # Ideas page (the ideas board)
    path("create/", views.create_landing, name="create_landing"),
    # Idea CRUD (HTMX endpoints)
    path("ideas/upload-media/", views.idea_upload_media, name="idea_upload_media"),
    path("ideas/create/", views.idea_create, name="idea_create"),
    path("ideas/<uuid:idea_id>/edit/", views.idea_edit, name="idea_edit"),
    path("ideas/<uuid:idea_id>/delete/", views.idea_delete, name="idea_delete"),
    path("ideas/<uuid:idea_id>/move/", views.idea_move, name="idea_move"),
    # The formats ticked on a card, and "Try again" for a format that wasn't written (EXE-282)
    path("ideas/<uuid:idea_id>/formats/", views.idea_formats, name="idea_formats"),
    path("ideas/<uuid:idea_id>/outputs/<str:fmt>/retry/", views.idea_output_retry, name="idea_output_retry"),
    path("ideas/<uuid:idea_id>/essay-pieces/<str:piece>/retry/", views.idea_piece_retry, name="idea_piece_retry"),
    # "Also write as": a written idea in one more format (EXE-282 phase 6)
    path("ideas/<uuid:idea_id>/also/<str:fmt>/", views.idea_also, name="idea_also"),
    path("ideas/board/", views.idea_board, name="idea_board"),
    # Idea groups (Kanban columns)
    path("ideas/groups/create/", views.idea_group_create, name="idea_group_create"),
    path("ideas/groups/<uuid:group_id>/delete/", views.idea_group_delete, name="idea_group_delete"),
    path("ideas/groups/reorder/", views.idea_group_reorder, name="idea_group_reorder"),
    # Media, played by the review pages
    path("compose/media-stream/<uuid:asset_id>/", views.media_stream, name="media_stream"),
    # Tags, used by the Ideas board
    path("tags/create/", views.tag_create, name="tag_create"),
]
