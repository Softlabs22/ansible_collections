#!/usr/bin/env python3

import json
import traceback
from ansible.module_utils.basic import missing_required_lib
from ansible.module_utils.basic import AnsibleModule
from ansible_collections.softlabs.cloudflare.plugins.module_utils.rules_lists import (
    find_account,
    find_list,
    get_field,
    get_list_items,
    item_value_key,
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
module: cloudflare_rules_list
short_description: Cloudflare Rules Lists management module
version_added: "1.6.0"

description: >
  Module for managing Cloudflare account-wide lists, that can be used in various rules to match a set of IPs, ASNs or hostnames.
  With O(state=present) the list content is declarative: the items given replace all items in the list,
  comments included. Check mode and diff mode are supported.
requirements:
  - python-cloudflare >= 4.1.0

options:
    name:
        description: Name of the list
        required: true
        type: str
    account_name:
        description: Cloudflare account name where to create the list
        required: true
        type: str
    kind:
        description:
          - Kind of the list to create.
          - The kind of an existing list cannot be changed; the module fails if it differs.
        type: str
        required: false
        default: ip
        choices:
        - ip
        - asn
        - hostname
        - redirect
    description:
        description:
          - An informative summary of the list.
          - When omitted, the description of an existing list is left unchanged.
        type: str
        required: false
    items:
        description:
          - Items the list must contain. Required when O(state=present).
          - IP items are compared in canonical form, so V(192.0.2.1/32) matches V(192.0.2.1).
          - For redirect lists, give every redirect field explicitly; fields that Cloudflare fills
            with defaults are otherwise reported as a change on every run.
        type: list
        required: false
        elements: dict
    state:
        description: Desired list state
        choices: ['present', 'absent']
        default: present
        required: false
        type: str
    wait_timeout:
        description:
          - Seconds to wait for Cloudflare to finish the asynchronous item update.
          - The module fails if the operation reports an error or does not finish in time.
        type: int
        default: 300
        required: false
author:
    - Andrey Ignatov (andrey.ignatov@agcsoft.com)
'''

EXAMPLES = r'''
- name: Create an IP list
  softlabs.cloudflare.cloudflare_rules_list:
    account_name: "My Account"
    name: blocked_ips
    description: "Blocked IPs list"
    kind: ip
    items:
      - ip: 127.0.0.1
        comment: localhost
      - ip: 8.8.8.8
        comment: Google DNS

- name: Create a hostname list
  softlabs.cloudflare.cloudflare_rules_list:
    account_name: "My Account"
    name: support_hosts
    kind: hostname
    items:
      - hostname:
          url_hostname: example.com

- name: Delete a list
  softlabs.cloudflare.cloudflare_rules_list:
    account_name: "My Account"
    name: blocked_ips
    state: absent
'''

RETURN = r'''
rules_list:
  description:
    - List items after the run (the requested items when the module changed or would change the list).
    - When a write fails, the items read back from Cloudflare after the failure.
  returned: always
  type: list
  elements: dict
  sample:
    - ip: 127.0.0.1
      comment: localhost
      id: 06d263ad763242db8bafb8654cd2c453
      created_on: "2025-04-03T13:00:43Z"
      modified_on: "2025-04-03T13:00:43Z"
list_state:
  description:
    - State of the list read back from Cloudflare after a failed write.
    - V(requested) and V(unchanged) mean the items match the requested or the previous content,
      V(other) that they match neither, and V(absent) that the list does not exist.
  returned: when a write to Cloudflare failed
  type: str
  choices: [requested, unchanged, other, absent, unknown]
'''


def items_state(kind, items):
    """Map canonical value -> comment ('' when absent)."""
    return {item_value_key(kind, i): (i.get('comment') or '') for i in items}


def render_state(state):
    lines = []
    for key in sorted(state):
        value = json.loads(key)
        text = value if isinstance(value, str) else json.dumps(value, sort_keys=True)
        lines.append(f"{text}  # {state[key]}" if state[key] else f"{text}")
    return "\n".join(lines) + ("\n" if lines else "")


def run_module():
    module_args = dict(
        name=dict(type='str', required=True),
        account_name=dict(type='str', required=True),
        kind=dict(type='str', required=False, default='ip', choices=['ip', 'asn', 'hostname', 'redirect']),
        description=dict(type='str', required=False),
        items=dict(type='list', elements='dict', required=False),
        state=dict(type='str', required=False, default='present', choices=['present', 'absent']),
        wait_timeout=dict(type='int', required=False, default=300),
    )

    result = dict(
        changed=False,
        rules_list=[],
    )

    module = AnsibleModule(
        argument_spec=module_args,
        required_if=[('state', 'present', ['items'])],
        supports_check_mode=True
    )

    if not HAS_CLOUDFLARE:
        module.fail_json(
            msg=missing_required_lib('cloudflare'),
            exception=CLOUDFLARE_IMPORT_ERROR
        )

    params = module.params
    kind = params['kind']
    desired_items = params['items'] or []

    if params['state'] == 'present':
        for index, item in enumerate(desired_items):
            if item.get(kind) is None:
                module.fail_json(msg=f"Item #{index} has no '{kind}' key, which a list of kind '{kind}' requires", **result)
        keys = [item_value_key(kind, i) for i in desired_items]
        duplicates = sorted({k for k in keys if keys.count(k) > 1})
        if duplicates:
            module.fail_json(msg=f"Duplicate items in 'items': {', '.join(duplicates)}", **result)

    cf = Cloudflare()

    try:
        account = find_account(cf, params['account_name'])
    except Exception as e:
        module.fail_json(msg=f"Unable to fetch accounts from Cloudflare: {str(e)}", **result)
    if account is None:
        module.fail_json(msg=f"Account '{params['account_name']}' does not exist", **result)
    account_id = get_field(account, 'id')

    try:
        existing_list = find_list(cf, account_id, params['name'])
        existing_items = get_list_items(cf, account_id, get_field(existing_list, 'id')) if existing_list is not None else []
    except Exception as e:
        module.fail_json(msg=f"Unable to fetch lists from Cloudflare: {str(e)}", **result)
    list_id = get_field(existing_list, 'id')
    result['rules_list'] = existing_items

    if params['state'] == 'absent':
        if existing_list is None:
            module.exit_json(**result)
        result['changed'] = True
        result['rules_list'] = []
        if module._diff:
            result['diff'] = dict(before=render_state(items_state(get_field(existing_list, 'kind'), existing_items)), after='')
        if not module.check_mode:
            try:
                cf.rules.lists.delete(list_id, account_id=account_id)
            except Exception as e:
                fail_after_write(module, cf, account_id, 'delete', e, result,
                                 before=items_state(get_field(existing_list, 'kind'), existing_items))
        module.exit_json(**result)

    # state == present
    if existing_list is not None and get_field(existing_list, 'kind') != kind:
        module.fail_json(
            msg=f"List '{params['name']}' exists with kind '{get_field(existing_list, 'kind')}', not '{kind}'; "
                f"the kind of a list cannot be changed",
            **result,
        )

    before_state = items_state(kind, existing_items)
    after_state = items_state(kind, desired_items)
    items_changed = existing_list is None or before_state != after_state
    description_changed = (
        existing_list is not None
        and params['description'] is not None
        and params['description'] != (get_field(existing_list, 'description') or '')
    )
    result['changed'] = existing_list is None or items_changed or description_changed
    if items_changed:
        result['rules_list'] = desired_items
    if module._diff and result['changed']:
        result['diff'] = dict(
            before=render_state(before_state) if existing_list is not None else '',
            after=render_state(after_state),
        )

    if module.check_mode or not result['changed']:
        module.exit_json(**result)

    try:
        if existing_list is None:
            create_args = dict(account_id=account_id, kind=kind, name=params['name'])
            if params['description'] is not None:
                create_args['description'] = params['description']
            list_id = get_field(cf.rules.lists.create(**create_args), 'id')
            if desired_items:
                operation = cf.rules.lists.items.create(list_id=list_id, account_id=account_id, body=desired_items)
                wait_for_operation(cf, account_id, get_field(operation, 'operation_id'), params['wait_timeout'])
        else:
            if description_changed:
                cf.rules.lists.update(list_id, account_id=account_id, description=params['description'])
            if items_changed:
                operation = cf.rules.lists.items.update(list_id=list_id, account_id=account_id, body=desired_items)
                wait_for_operation(cf, account_id, get_field(operation, 'operation_id'), params['wait_timeout'])
    except Exception as e:
        action = 'create' if existing_list is None else 'update'
        fail_after_write(module, cf, account_id, action, e, result,
                         before=before_state if existing_list is not None else None, after=after_state)

    module.exit_json(**result)


def fail_after_write(module, cf_client, account_id, action, error, result, before=None, after=None):
    """Fail with the list's real content after a write error, never the requested or previous content."""
    name, kind = module.params['name'], module.params['kind']
    msg = f"Unable to {action} list '{name}': {error}."
    try:
        current = find_list(cf_client, account_id, name)
        current_items = get_list_items(cf_client, account_id, get_field(current, 'id')) if current is not None else []
    except Exception as read_error:
        result['rules_list'], result['list_state'] = [], 'unknown'
        module.fail_json(msg=msg + f" Its current content could not be read back ({read_error}); check it in Cloudflare.", **result)

    result['rules_list'] = current_items
    if current is None:
        result['list_state'] = 'absent'
        msg += " The list does not exist now."
    else:
        state = items_state(get_field(current, 'kind') or kind, current_items)
        if after is not None and state == after:
            result['list_state'] = 'requested'
            msg += f" The list now holds the requested {len(current_items)} item(s); only part of the change may have failed."
        elif before is not None and state == before:
            result['list_state'] = 'unchanged'
            msg += f" The list still holds its previous {len(current_items)} item(s)."
        else:
            result['list_state'] = 'other'
            previous = "" if before is None else " nor its previous content"
            msg += (f" The list now holds {len(current_items)} item(s), which is not the requested content{previous};"
                    f" they are returned in rules_list.")
    module.fail_json(msg=msg, **result)


def main():
    run_module()


if __name__ == '__main__':
    main()
