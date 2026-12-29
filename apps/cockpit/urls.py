from django.urls import path

from . import views

urlpatterns = [
    path("", views.page, name="cockpit"),
    path("state/", views.state),
    path("start/", views.start),
    path("price/", views.set_price),
    path("chrome.png", views.screenshot),
]
