from django.contrib.auth import views as auth_views
from django.urls import path, re_path

from . import views

app_name = "inventory"

urlpatterns = [
    path("", views.home, name="home"),
    path("panel/", views.panel, name="panel"),
    path(
        "panel/login/",
        auth_views.LoginView.as_view(template_name="inventory/panel_login.html"),
        name="panel_login",
    ),
    path("panel/logout/", auth_views.LogoutView.as_view(), name="panel_logout"),

    # Старый (одним запросом) — для обратной совместимости
    path("api/rent/",           views.api_rent,              name="api_rent"),

    # Выдача и возврат по пропуску; дополнительный маршрут метки зонта — для старого режима
    path("api/rent/card/",      views.api_rent_card,         name="api_rent_card"),
    path("api/rent/umbrella/",  views.api_rent_umbrella,     name="api_rent_umbrella"),

    path("api/active/",         views.api_active_handouts,   name="api_active"),
    path("api/objects/",        views.api_objects,           name="api_objects"),
    path("api/dryer/status/",   views.api_dryer_status,      name="api_dryer_status"),
    path("api/dryer/check/",    views.api_dryer_check,       name="api_dryer_check"),
    path("api/dryer/stop/",     views.api_dryer_stop,        name="api_dryer_stop"),

    # Телеметрия Arduino: POST {"temp": 25.0, "is_drying": true, "uid": "..."}
    re_path(r"^api/dryer/?$",    views.api_dryer_ping, name="api_dryer_ping_1"),
    re_path(r"^api/dry/?$",      views.api_dryer_ping, name="api_dryer_ping_2"),
    re_path(r"^api/humidity/?$", views.api_dryer_ping, name="api_dryer_ping_3"),
    re_path(r"^api/sensor/?$",   views.api_dryer_ping, name="api_dryer_ping_4"),
    re_path(r"^api/esp/?$",      views.api_dryer_ping, name="api_dryer_ping_5"),
]
