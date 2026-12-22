from django.urls import path

from . import identity, review, terminal, views

urlpatterns = [
    path("internal/terminal/<slug:action>", terminal.terminal),
    path("health/ready", views.ready),
    path("", views.home),
    path("auth/login", identity.login),
    path("auth/callback", identity.callback),
    path("auth/logout", identity.logout),
    path("console/<slug:area>", views.page),
    path("agents/<int:pk>", views.detail),
    path("runs/<uuid:pk>", views.trace),
    path("review/conversations", review.review_list),
    path("review/conversations/confirm", review.review_confirm),
    path("review/conversations/read", review.review_read),
    path("api/resources/connector-key", views.connector_key),
    path("api/resources/icons/<slug:kind>/<slug:version>", views.market_icon),
    path("api/resources/skill-library", views.skill_library),
    path("api/resources/market", views.market_page),
    path("api/resources/workspace", views.extra_resources, {"category": "workspace"}),
    path("api/resources/connectors", views.extra_resources, {"category": "connector"}),
    path("api/resources/preview-skill", views.market_install, {"operation": "preview-skill"}),
    path("api/resources/install-skill", views.market_install, {"operation": "install-skill"}),
    path("api/resources/create-skill", views.library_create_skill),
    path("api/agents/import", views.import_agent),
    path("api/agents", views.create),
    path("api/agents/<int:pk>/skill-library", views.skill_library),
    path("api/agents/<int:pk>/session", views.start),
    path("api/agents/<int:pk>/<slug:action>", views.change),
]
