from django.urls import path

from . import views

urlpatterns = [
    path("", views.page, name="cockpit"),
    path("state/", views.state),
    path("price/", views.price),
    path("do/<slug:name>/", views.action),
    path("switch/<slug:service>/<str:to>/", views.switch),
]
