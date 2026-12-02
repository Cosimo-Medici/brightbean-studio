from django.urls import path

from . import views

app_name = "review"

urlpatterns = [
    path("", views.board, name="board"),
    path("items/<uuid:post_id>/", views.item, name="item"),
    path("items/<uuid:post_id>/live/", views.live, name="live"),
    path("items/<uuid:post_id>/captions.vtt", views.captions, name="captions"),
    path("items/<uuid:post_id>/message/", views.message, name="message"),
    path("items/<uuid:post_id>/approve/", views.approve, name="approve"),
    path("chat/live/", views.chat_live, name="chat_live"),
    path("chat/send/", views.chat_send, name="chat_send"),
]
