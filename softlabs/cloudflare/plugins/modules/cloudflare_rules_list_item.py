#!/usr/bin/env python3

import json
import traceback
from ansible.module_utils.basic import missing_required_lib
from ansible.module_utils.basic import AnsibleModule
from ansible_collections.softlabs.cloudflare.plugins.module_utils.rules_lists import (
    canonical_value,
    find_account,
    find_list,
    get_field,
    get_list_items,
    item_identity,
    strip_item_metadata,
    wait_for_operation,
)

try:
    from cloudflare import Cloudflare
except ImportError:
    Cloudflare = None
    HAS_CLOUDFLARE = False
    CLOUDFLARE_IMPORT_ERROR = traceback.format_exc()
else:
    HAS_CLOUDFLARE = True
    CLOUDFLARE_IMPORT_ERROR = None

__metaclass__ = type

DOCUMENTATION = r'''
module: cloudflare_rules_list_item
short_description: Cloudflare Rules List items management module
version_added: "1.7.0"

description: >
  Module for managing individual items (IPs, hostnames, ASNs) in Cloudflare account-wide lists.
  Other items of the list are left untouched. Check mode and diff mode are supported.
requirements:
  - python-cloudflare >= 4.1.0

options:
    list_name:
        description: Name of the list to manage. The list must already exist.
        required: true
        type: str
    account_name:
        description: Cloudflare account name where the list is configured
        required: true
        type: str
    kind:
        description:
          - Kind of the list to manage.
          - The module fails if it differs from the kind of the existing list.
        type: str
        required: false
        default: ip
        choices:
        - ip
        - asn
        - hostname
        - redirect
    item:
        description:
          - Item to add or remove from the list. Must contain the key named by O(kind).
          - IP items are matched in canonical form, so V(192.0.2.1/32) matches V(192.0.2.1).
            Hostname items are matched by C(url_hostname), redirect items by C(source_url).
          - The C(comment) is only managed when given; omit it to keep the existing comment.
            Likewise, only the hostname or redirect fields given are compared.
          - Cloudflare cannot edit an item in place, so a changed item is deleted and re-created;
            the value is briefly absent from the list while that happens.
        type: dict
        required: true
    state:
        description: Desired item state
        choices: ['present', 'absent']
        default: present
        required: false
        type: str
    wait_timeout:
        description:
          - Seconds to wait for each asynchronous Cloudflare item operation to finish.
          - The module fails if an operation reports an error or does not finish in time.
        type: int
        default: 300
        required: false
author:
    - Andrey Ignatov (andrey.ignatov@agcsoft.com)
'''

EXAMPLES = r'''
- name: Create a new item
  softlabs.cloudflare.cloudflare_rules_list_item:
    account_name: "My Account"
    list_name: "my_list"
    item:
      ip: 8.8.8.8
      comment: "Google DNS"

- name: Add a hostname
  softlabs.cloudflare.cloudflare_rules_list_item:
    account_name: "My Account"
    list_name: "my_hosts"
    kind: hostname
    item:
      hostname:
        url_hostname: example.com

- name: Delete an item
  softlabs.cloudflare.cloudflare_rules_list_item:
    account_name: "My Account"
    list_name: "my_list"
    item:
      ip: 8.8.8.8
    state: absent
'''

RETURN = r'''
item:
  description:
    - The item after the run, without its id and timestamps; empty when the item is absent.
    - When a write fails, the item as read back from Cloudflare after the failure.
  returned: always
  type: dict
  sample:
    ip: 8.8.8.8
    comment: Google DNS
item_state:
  description:
    - State of the item read back from Cloudflare after a failed write.
    - A failed replace whose delete went through re-creates the original item, so V(absent) means
      that the original item could not be restored.
  returned: when a write to Cloudflare failed
  type: str
  choices: [present, absent, unknown]
'''


def needs_update(kind, existing, desired):
    """True if a field given in the desired item differs from the existing item."""
    if desired.get('comment') is not None:
        if desired['comment'] != (existing.get('comment') or ''):
            return True
    want = canonical_value(kind, desired.get(kind))
    have = canonical_value(kind, existing.get(kind))
    if isinstance(want, dict) and isinstance(have, dict):
        # Only compare the fields that were specified; Cloudflare fills the rest with defaults.
        return any(have.get(k) != v for k, v in want.items())
    return want != have


def render_item(item):
    return json.dumps(item, sort_keys=True, indent=2) + "\n" if item else ''


def run_module():
    module_args = dict(
        list_name=dict(type='str', required=True),
        account_name=dict(type='str', required=True),
        kind=dict(type='str', required=False, default='ip', choices=['ip', 'asn', 'hostname', 'redirect']),
        item=dict(type='dict', required=True),
        state=dict(type='str', required=False, default='present', choices=['present', 'absent']),
        wait_timeout=dict(type='int', required=False, default=300),
    )

    result = dict(
        changed=False,
        item={},
    )

    module = AnsibleModule(
        argument_spec=module_args,
        supports_check_mode=True
    )

    if not HAS_CLOUDFLARE:
        module.fail_json(
            msg=missing_required_lib('cloudflare'),
            exception=CLOUDFLARE_IMPORT_ERROR
        )

    params = module.params
    kind = params['kind']
    desired = params['item']
    if desired.get(kind) is None:
        module.fail_json(msg=f"'item' has no '{kind}' key, which a list of kind '{kind}' requires", **result)
    if kind == 'hostname' and not (isinstance(desired[kind], dict) and desired[kind].get('url_hostname')):
        module.fail_json(msg="A hostname item needs 'hostname.url_hostname'", **result)
    if kind == 'redirect' and not (isinstance(desired[kind], dict) and desired[kind].get('source_url')):
        module.fail_json(msg="A redirect item needs 'redirect.source_url'", **result)

    cf = Cloudflare()

    try:
        account = find_account(cf, params['account_name'])
    except Exception as e:
        module.fail_json(msg=f"Unable to fetch accounts from Cloudflare: {str(e)}", **result)
    if account is None:
        module.fail_json(msg=f"Account '{params['account_name']}' does not exist", **result)
    account_id = get_field(account, 'id')

    try:
        rules_list = find_list(cf, account_id, params['list_name'])
        if rules_list is not None:
            list_items = get_list_items(cf, account_id, get_field(rules_list, 'id'))
    except Exception as e:
        module.fail_json(msg=f"Unable to fetch lists from Cloudflare: {str(e)}", **result)
    if rules_list is None:
        module.fail_json(msg=f"List '{params['list_name']}' does not exist", **result)
    if get_field(rules_list, 'kind') != kind:
        module.fail_json(
            msg=f"Wrong kind of list: '{params['list_name']}' is of kind '{get_field(rules_list, 'kind')}', "
                f"while '{kind}' was specified",
            **result,
        )
    list_id = get_field(rules_list, 'id')

    wanted = item_identity(kind, desired)
    existing = next((i for i in list_items if item_identity(kind, i) == wanted), None)
    if existing is not None:
        result['item'] = strip_item_metadata(existing)

    if params['state'] == 'present':
        create = existing is None
        replace = existing is not None and needs_update(kind, existing, desired)
        after = {k: v for k, v in desired.items() if v is not None}
        if replace and desired.get('comment') is None and existing.get('comment'):
            # The comment was not specified: carry the existing one over to the re-created item.
            after['comment'] = existing['comment']
        result['changed'] = create or replace
    else:
        create = replace = False
        after = {}
        result['changed'] = existing is not None

    if module._diff and result['changed']:
        result['diff'] = dict(before=render_item(result['item']), after=render_item(after))

    if not result['changed']:
        module.exit_json(**result)
    if module.check_mode:
        result['item'] = after
        module.exit_json(**result)

    action = 'create' if create else ('replace' if replace else 'delete')
    deleted = False
    try:
        if existing is not None:
            # absent, or replace: Cloudflare has no in-place item update.
            operation = cf.rules.lists.items.delete(
                list_id=list_id,
                account_id=account_id,
                extra_body={"items": [{"id": get_field(existing, 'id')}]},
            )
            wait_for_operation(cf, account_id, get_field(operation, 'operation_id'), params['wait_timeout'])
            deleted = True
        if create or replace:
            operation = cf.rules.lists.items.create(list_id=list_id, account_id=account_id, body=[after])
            wait_for_operation(cf, account_id, get_field(operation, 'operation_id'), params['wait_timeout'])
    except Exception as e:
        fail_after_write(module, cf, account_id, list_id, kind, wanted, existing, action, deleted, e, result)

    result['item'] = after
    module.exit_json(**result)


def find_item(cf_client, account_id, list_id, kind, identity):
    """Read the list back and return (item or None, read error or None)."""
    try:
        items = get_list_items(cf_client, account_id, list_id)
    except Exception as e:
        return None, e
    return next((i for i in items if item_identity(kind, i) == identity), None), None


def fail_after_write(module, cf_client, account_id, list_id, kind, identity, original, action, deleted, error, result):
    """Fail with the item's real state after a write error, never the state from before the run.

    A failed replace may leave the original item deleted and the new one not created. If the
    read-back confirms the item is absent, the original item is re-created, so a value in an
    allow/block list is not silently dropped.
    """
    list_name = module.params['list_name']
    msg = f"Unable to {action} item: {error}."
    if action == 'replace':
        msg += (" The original item had already been deleted when the re-create failed."
                if deleted else " The delete of the original item did not complete.")

    current, read_error = find_item(cf_client, account_id, list_id, kind, identity)
    if read_error is None and action == 'replace' and current is None:
        try:
            operation = cf_client.rules.lists.items.create(
                list_id=list_id, account_id=account_id, body=[strip_item_metadata(original)])
            wait_for_operation(cf_client, account_id, get_field(operation, 'operation_id'), module.params['wait_timeout'])
            msg += " The original item was re-created."
        except Exception as restore_error:
            msg += f" Re-creating the original item also failed: {restore_error}."
        current, read_error = find_item(cf_client, account_id, list_id, kind, identity)

    if read_error is not None:
        result['item'], result['item_state'] = {}, 'unknown'
        msg += f" The item's current state could not be read back ({read_error}); check list '{list_name}' in Cloudflare."
    elif current is None:
        result['item'], result['item_state'] = {}, 'absent'
        msg += f" The item is now ABSENT from list '{list_name}'."
    else:
        result['item'], result['item_state'] = strip_item_metadata(current), 'present'
        msg += f" The item is now present in list '{list_name}' as {json.dumps(result['item'], sort_keys=True)}."
    module.fail_json(msg=msg, **result)


def main():
    run_module()


if __name__ == '__main__':
    main()
