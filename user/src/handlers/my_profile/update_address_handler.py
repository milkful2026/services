"""PATCH /users/me/addresses/{id}: edit one of the caller's addresses."""

from domain.exceptions import ValidationError
from handlers.my_profile.common import AddressRequest, parse_body, path_id, run


def handler(event: dict, context) -> dict:
    def _action(service, cognito_sub):
        address_id = path_id(event)
        if not address_id:
            raise ValidationError("Missing address id in path")
        request = parse_body(event, AddressRequest)
        return service.update_address(cognito_sub, address_id, request.to_address())

    return run(event, "update_address", _action)
