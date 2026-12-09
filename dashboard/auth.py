"""Who is using the page.

Azure sign-in puts the person's address in a header. That header is only trusted after DASHBOARD_TRUST_EASY_AUTH is
switched on, which is done once sign-in is enabled on the Container App. Until then nobody can use the page, so a
missing sign-in setup fails closed. DASHBOARD_DEV_USER is for testing on your own computer only.
"""
from django.conf import settings


def current_user(request) -> str:
    config = settings.APP.dashboard
    if config.trust_easy_auth:
        name = request.headers.get("X-MS-CLIENT-PRINCIPAL-NAME", "").strip()
        if name:
            return name
    return config.dev_user


def is_admin(user: str) -> bool:
    return bool(user) and user.lower() in settings.APP.dashboard.admins
