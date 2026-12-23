from secrets import compare_digest
from typing import Annotated

from fastapi import HTTPException, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

bearer = HTTPBearer(auto_error=False, scheme_name="IncidentBearer")


def incident_auth(settings):
    async def authorize(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Security(bearer)],
    ):
        token = settings.api_token
        if not token or not credentials or not compare_digest(
            credentials.credentials.encode(), token.get_secret_value().encode()
        ):
            raise HTTPException(401, "invalid_api_token", headers={"WWW-Authenticate": "Bearer"})

    return authorize
