"""POST /users/me/addresses: add an address (serviceability-checked)."""

from handlers.my_profile.common import AddressRequest, parse_body, run


def handler(event: dict, context) -> dict:
    def _action(service, cognito_sub):
        request = parse_body(event, AddressRequest)
        return service.add_address(cognito_sub, request.to_address(), request.make_default)

    return run(event, "add_address", _action)
