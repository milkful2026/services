"""DELETE /users/me/addresses/{id}: remove a non-default address."""

from domain.exceptions import ValidationError
from handlers.my_profile.common import path_id, run


def handler(event: dict, context) -> dict:
    def _action(service, cognito_sub):
        address_id = path_id(event)
        if not address_id:
            raise ValidationError("Missing address id in path")
        return service.delete_address(cognito_sub, address_id)

    return run(event, "delete_address", _action)
