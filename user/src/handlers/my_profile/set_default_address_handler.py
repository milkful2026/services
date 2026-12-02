"""POST /users/me/addresses/{id}/default: make an address the default."""

from domain.exceptions import ValidationError
from handlers.my_profile.common import path_id, run


def handler(event: dict, context) -> dict:
    def _action(service, cognito_sub):
        address_id = path_id(event)
        if not address_id:
            raise ValidationError("Missing address id in path")
        return service.set_default_address(cognito_sub, address_id)

    return run(event, "set_default_address", _action)
