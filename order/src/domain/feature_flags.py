"""Feature flag names this service reads (Unleash — see
shared/adapters/feature_flags.py), in one place."""

# MA-37: reserve one-time checkout lines' stock in Inventory before
# charging (released on failure, committed at the delivery cut-off).
# Off = the pre-MA-37 behaviour: no Inventory calls at all.
INVENTORY_INTEGRATION = "ma-37-inventory-integration"
