from django.core.exceptions import PermissionDenied

from .utils import NO_KABUPATEN_MESSAGE, get_user_kabupaten


class KabupatenRequiredMiddleware:
    """Deny non-superusers without a kabupaten everywhere except /accounts/ and media;
    /admin/ is superuser-only."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = request.user
        if user.is_authenticated and not user.is_superuser:
            if (get_user_kabupaten(user) is None
                    and not request.path.startswith(('/accounts/', '/static/', '/media/'))):
                raise PermissionDenied(NO_KABUPATEN_MESSAGE)
            if request.path.startswith('/admin/'):
                raise PermissionDenied("Halaman ini khusus superuser.")
        return self.get_response(request)
