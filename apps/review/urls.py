from django.urls import path

from . import views

app_name = "review"

urlpatterns = [
    path("", views.board, name="board"),
    path("rules/", views.rules, name="rules"),
    path("rules/add/", views.rule_save, name="rule_add"),
    path("rules/<uuid:rule_id>/", views.rule_save, name="rule_save"),
    path("rules/<uuid:rule_id>/deactivate/", views.rule_deactivate, name="rule_deactivate"),
    path("items/<uuid:post_id>/", views.item, name="item"),
    path("items/<uuid:post_id>/status/", views.item_status, name="item_status"),
    path("items/<uuid:post_id>/captions.vtt", views.captions, name="captions"),
    path("items/<uuid:post_id>/feedback/", views.feedback, name="feedback"),
    path("items/<uuid:post_id>/comment/", views.comment, name="comment"),
    path("items/<uuid:post_id>/approve/", views.approve, name="approve"),
    path("items/<uuid:post_id>/reject/", views.reject, name="reject"),
]
