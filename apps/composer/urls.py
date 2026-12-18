from django.urls import path

from . import views

app_name = "composer"

# The manual composer is gone (EXE-282). Posts are written on the Mac and
# reviewed on the LinkedIn posts and Tweets pages. What stays here: the Ideas
# board, the media stream the review pages play from, and tag creation.
urlpatterns = [
    # Founder Thoughts, essays, and LinkedIn posts each have an Ideas board (EXE-328). The old Ideas address opens
    # the LinkedIn board. Tweets have no Ideas board (18 December 2026): its old address opens the Tweets page.
    path("create/", views.create_landing, name="create_landing"),
    path("ideas/thoughts/", views.ideas_board_page, {"pipeline": "thought"}, name="ideas_thoughts"),
    path("ideas/essays/", views.ideas_board_page, {"pipeline": "essay"}, name="ideas_essays"),
    path("ideas/linkedin/", views.ideas_board_page, {"pipeline": "linkedin"}, name="ideas_linkedin"),
    path("ideas/tweets/", views.tweets_ideas_gone, name="ideas_tweets_gone"),
    # Idea CRUD (HTMX endpoints)
    path("ideas/upload-media/", views.idea_upload_media, name="idea_upload_media"),
    path("ideas/create/", views.idea_create, name="idea_create"),
    path("ideas/<uuid:idea_id>/edit/", views.idea_edit, name="idea_edit"),
    path("ideas/<uuid:idea_id>/delete/", views.idea_delete, name="idea_delete"),
    path("ideas/<uuid:idea_id>/move/", views.idea_move, name="idea_move"),
    # "Try again" for a format that wasn't written (EXE-282)
    path("ideas/<uuid:idea_id>/outputs/<str:fmt>/retry/", views.idea_output_retry, name="idea_output_retry"),
    path("ideas/<uuid:idea_id>/essay-pieces/<str:piece>/retry/", views.idea_piece_retry, name="idea_piece_retry"),
    # "Also produce": a written idea as one more type (EXE-282 phase 6, EXE-328)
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
