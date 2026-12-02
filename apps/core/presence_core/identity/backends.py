from typing import Any

from django.contrib.auth.backends import ModelBackend
from django.http import HttpRequest


class GoogleOnlyBackend(ModelBackend):
    """Loads the signed-in person for each request; never authenticates credentials (ADR-0039).

    allauth logs a person in only after a Google sign-in, so `authenticate()` refuses everything,
    including a username and password.
    """

    def authenticate(self, request: HttpRequest | None, *args: Any, **credentials: Any) -> None:
        return None
