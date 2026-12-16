from django.urls import path

from . import essay_views, thought_views, views

app_name = "review"

urlpatterns = [
    path("", views.board, name="board"),
    path("items/<uuid:post_id>/", views.item, name="item"),
    path("items/<uuid:post_id>/live/", views.live, name="live"),
    path("items/<uuid:post_id>/captions.vtt", views.captions, name="captions"),
    path("items/<uuid:post_id>/message/", views.message, name="message"),
    path("items/<uuid:post_id>/edit/", views.edit, name="edit"),
    path("items/<uuid:post_id>/check/", views.item_check, name="item_check"),
    path("items/<uuid:post_id>/approve/", views.approve, name="approve"),
    path("items/<uuid:post_id>/schedule/", views.schedule, name="schedule"),
    path("items/<uuid:post_id>/unschedule/", views.unschedule, name="unschedule"),
    path("failures/dismiss/", views.dismiss_failure, name="dismiss_failure"),
    path("tweets/", views.tweets_page, name="tweets"),
    path("tweets/new/", views.tweets_new, name="tweets_new"),
    path("tweets/<uuid:tweet_id>/", views.tweet_card, name="tweet_card"),
    path("tweets/<uuid:tweet_id>/image/", views.tweet_image, name="tweet_image"),
    path("tweets/<uuid:tweet_id>/check/", views.tweet_check, name="tweet_check"),
    path("tweets/<uuid:tweet_id>/<str:action>/", views.tweet_action, name="tweet_action"),
    path("essays/", essay_views.essays_page, name="essays"),
    path("essays/<uuid:essay_id>/", essay_views.essay_page, name="essay"),
    path("essays/arguments/<uuid:argument_id>/", essay_views.argument_page, name="essay_argument"),
    path("essays/arguments/<uuid:argument_id>/preview/", essay_views.argument_preview, name="essay_argument_preview"),
    path(
        "essays/arguments/<uuid:argument_id>/<str:action>/", essay_views.argument_action, name="essay_argument_action"
    ),
    path("essays/<uuid:essay_id>/preview/", essay_views.essay_preview, name="essay_preview"),
    path("essays/<uuid:essay_id>/cartoon/", essay_views.essay_cartoon, name="essay_cartoon"),
    path("essays/<uuid:essay_id>/<str:action>/", essay_views.essay_action, name="essay_action"),
    path("thoughts/", thought_views.thoughts_page, name="thoughts"),
    path("thoughts/<uuid:idea_id>/", thought_views.thought_page, name="thought"),
    path("thoughts/<uuid:idea_id>/part/<str:part>/", thought_views.thought_part, name="thought_part"),
    path("thoughts/<uuid:idea_id>/teleprompter/", thought_views.thought_teleprompter, name="thought_teleprompter"),
    path("thoughts/<uuid:idea_id>/recording/", thought_views.thought_recording, name="thought_recording"),
    path(
        "thoughts/<uuid:idea_id>/script/<str:action>/",
        thought_views.thought_script_action,
        name="thought_script_action",
    ),
    path("show/", views.show_page, name="show"),
    path("show/board/", views.show_board, name="show_board"),
    path("show/cards/<uuid:card_id>/", views.show_card, name="show_card"),
    path("show/cards/<uuid:card_id>/move/", views.show_move, name="show_move"),
    path("show/cards/<uuid:card_id>/title/", views.show_pick_title, name="show_pick_title"),
    path("control/", views.control_page, name="control"),
    path("control/live/", views.control_live, name="control_live"),
    path("control/email/", views.control_email_page, name="control_email"),
    path("control/email/live/", views.control_email_live, name="control_email_live"),
    path("control/stall/", views.control_stall, name="control_stall"),
    path("control/goal-target/", views.control_goal_target, name="control_goal_target"),
    path("control/test/", views.control_test, name="control_test"),
    path("chat/live/", views.chat_live, name="chat_live"),
    path("chat/send/", views.chat_send, name="chat_send"),
]
