"""PATCH /users/me: change name and/or email (mobile can't change)."""

import json

from domain.exceptions import ValidationError
from handlers.my_profile.common import UpdateProfileRequest, parse_body, run


def handler(event: dict, context) -> dict:
    def _action(service, cognito_sub):
        body = json.loads(event.get("body") or "{}")
        if isinstance(body, dict) and "mobile" in body:
            # The mobile number is the login identity: never editable.
            raise ValidationError("Your mobile number can't be changed")
        request = parse_body(event, UpdateProfileRequest)
        return service.update_profile(
            cognito_sub, request.name, request.email, email_set="email" in request.model_fields_set
        )

    return run(event, "update_profile", _action)
