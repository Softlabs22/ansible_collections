# -*- coding: utf-8 -*-
# GNU General Public License v2.0+ (see LICENSE or https://www.gnu.org/licenses/old-licenses/gpl-2.0.txt)
"""Shared helpers for the Cloudflare Rules Lists modules.

Written against cloudflare (python SDK) 4.x, which returns plain dicts for some
endpoints (rules.lists.list, rules.lists.items.list) and pydantic models for
others (accounts.list, rules.lists.create, bulk_operations.get).
"""

import ipaddress
import json
import time

__metaclass__ = type

ITEMS_PAGE_SIZE = 500
ITEM_METADATA_KEYS = ('id', 'created_on', 'modified_on')


def get_field(obj, key, default=None):
    """Read a field from an SDK result that may be a dict or a model."""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def find_account(cf_client, account_name):
    for account in cf_client.accounts.list(name=account_name):
        if get_field(account, 'name') == account_name:
            return account
    return None


def find_list(cf_client, account_id, list_name):
    for rules_list in cf_client.rules.lists.list(account_id=account_id):
        if get_field(rules_list, 'name') == list_name:
            return rules_list
    return None


def get_list_items(cf_client, account_id, list_id):
    """Return every item of a list, following cursor pagination.

    The SDK's items.list() returns only the first page and drops result_info,
    so the raw response is used to read the 'after' cursor.
    """
    items = []
    cursor = None
    while True:
        kwargs = dict(list_id=list_id, account_id=account_id, per_page=ITEMS_PAGE_SIZE)
        if cursor:
            kwargs['cursor'] = cursor
        body = cf_client.rules.lists.items.with_raw_response.list(**kwargs).http_response.json()
        items.extend(body.get('result') or [])
        cursor = ((body.get('result_info') or {}).get('cursors') or {}).get('after')
        if not cursor:
            return items


def strip_item_metadata(item):
    return {k: v for k, v in item.items() if k not in ITEM_METADATA_KEYS}


def drop_none(value):
    if isinstance(value, dict):
        return {k: drop_none(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [drop_none(v) for v in value]
    return value


def canonical_ip(value):
    """Canonical text for an IP or CIDR: 192.0.2.1/32 -> 192.0.2.1, IPv6 compressed."""
    try:
        network = ipaddress.ip_network(str(value).strip(), strict=False)
    except ValueError:
        return str(value)
    if network.prefixlen == network.max_prefixlen:
        return str(network.network_address)
    return str(network)


def canonical_value(kind, value):
    if kind == 'ip':
        return canonical_ip(value)
    if kind == 'asn':
        try:
            return int(value)
        except (TypeError, ValueError):
            return value
    # hostname and redirect values are objects
    return drop_none(value)


def item_value_key(kind, item):
    """Hashable, canonical form of an item's whole value (comment excluded)."""
    return json.dumps(canonical_value(kind, item.get(kind)), sort_keys=True)


def item_identity(kind, item):
    """Hashable key identifying an item within a list.

    IPs and ASNs are identified by their value, hostnames by url_hostname and
    redirects by source_url; the remaining fields of those are attributes.
    """
    value = canonical_value(kind, item.get(kind))
    if kind == 'hostname' and isinstance(value, dict):
        value = value.get('url_hostname')
    elif kind == 'redirect' and isinstance(value, dict):
        value = value.get('source_url')
    return json.dumps(value, sort_keys=True)


def wait_for_operation(cf_client, account_id, operation_id, timeout):
    """Item create/replace/delete is asynchronous; wait so that errors are not lost."""
    if not operation_id:
        return
    deadline = time.monotonic() + timeout
    delay = 1
    while True:
        operation = cf_client.rules.lists.bulk_operations.get(operation_id, account_id=account_id)
        status = get_field(operation, 'status')
        if status == 'completed':
            return
        if status == 'failed':
            raise RuntimeError(f"bulk operation {operation_id} failed: {get_field(operation, 'error')}")
        if time.monotonic() >= deadline:
            raise RuntimeError(f"bulk operation {operation_id} still '{status}' after {timeout}s")
        time.sleep(delay)
        delay = min(delay * 2, 5)
