from django.conf import settings


class FrameAncestorsMiddleware:
    """Lets only this site and the listed sites show the page in a frame, and keeps the page out of caches."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        ancestors = " ".join(("'self'", *settings.APP.dashboard.frame_ancestors))
        response["Content-Security-Policy"] = f"frame-ancestors {ancestors}"
        response["Cache-Control"] = "no-store"
        return response
