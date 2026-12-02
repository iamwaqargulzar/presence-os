from django.urls import path

from presence_core.identity import views

urlpatterns = [
    path("me", views.me),
    path("profiles", views.profiles),
    path("context", views.context),
    path("context/switch", views.switch_profile),
    path("tenants", views.tenants),
    path("invitations", views.invite),
    path("invitations/<uuid:invitation_id>/revoke", views.revoke_invitation),
    path("memberships/<uuid:membership_id>/remove", views.remove_membership),
]
