def resolve_zone_id(client, zone_name, account_id=None):
    """Resolve exactly one zone, including pending zones during a migration."""
    filters = {"name": zone_name}
    scope = ""
    if account_id is not None:
        if not account_id.strip():
            raise ValueError("zone_account_id must not be empty")
        filters.update(account={"id": account_id}, match="all")
        scope = f" in account '{account_id}'"

    matches = [
        zone.id for zone in client.zones.list(**filters)
        if zone.name == zone_name
        and (account_id is None or getattr(zone.account, "id", None) == account_id)
    ]
    if not matches:
        raise ValueError(f"Zone '{zone_name}' does not exist{scope}")
    if len(matches) > 1:
        raise ValueError(f"Multiple zones named '{zone_name}' found{scope}. Check zone_account_id.")
    return matches[0]
