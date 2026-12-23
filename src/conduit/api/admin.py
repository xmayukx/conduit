import hmac

from fastapi import HTTPException, Request


def require_admin(request: Request, token: str | None) -> None:
    """Active only with ADMIN_ENABLED and an ADMIN_TOKEN. Otherwise it looks absent (404).

    Guards everything that changes state outside the payment API itself: the mock provider
    switch and the reconciliation actions. The dashboard's server holds the token.
    """
    settings = request.app.state.settings
    if not (settings.admin_enabled and settings.admin_token):
        raise HTTPException(404, "Not Found")
    if not token or not hmac.compare_digest(token, settings.admin_token):
        raise HTTPException(401, "Bad admin token")
