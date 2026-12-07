"""Bounded tokenless tailnet discovery through the installed ControlGate route."""
import http.client
import ipaddress
import json
import re

from .binding import InstallationBindingError


def fail(code, message):
    raise InstallationBindingError(code, message)


def validate_binding(value):
    fields = {'schema_version', 'installation_id', 'incarnation', 'machine_identity',
              'ownership_marker', 'layout_kind', 'runtime_revision', 'policy_revision',
              'policy_digest', 'execution_capabilities'}
    if (not isinstance(value, dict) or set(value) != fields
            or type(value.get('schema_version')) is not int or value['schema_version'] != 1
            or not isinstance(value.get('layout_kind'), str)
            or value['layout_kind'] not in {'owner', 'managed'}):
        fail('installation_discovery_invalid', 'installation discovery envelope is invalid')
    lengths = {'installation_id': 32, 'incarnation': 32, 'machine_identity': 24,
               'ownership_marker': 24, 'runtime_revision': 24, 'policy_digest': 64}
    for key, length in lengths.items():
        if not isinstance(value.get(key), str) or not re.fullmatch('[0-9a-f]{' + str(length) + '}', value[key]):
            fail('installation_discovery_invalid', 'installation discovery identity is malformed')
    if (not isinstance(value['policy_revision'], str)
            or not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', value['policy_revision'])
            or not isinstance(value['execution_capabilities'], dict)
            or any(not isinstance(name, str) or not re.fullmatch(r'[a-z][a-z0-9_.-]{1,100}', name)
                   or type(version) is not int or not 1 <= version <= 65535
                   for name, version in value['execution_capabilities'].items())):
        fail('installation_discovery_invalid', 'installation policy or capability envelope is malformed')
    return value


def discover(bind, port, *, connection_factory=http.client.HTTPConnection):
    try:
        address = ipaddress.ip_address(bind)
    except ValueError:
        fail('installation_endpoint_invalid', 'installation endpoint must be an explicit tailnet IPv4 address')
    if (address.version != 4 or address not in ipaddress.ip_network('100.64.0.0/10')
            or type(port) is not int or not 1024 <= port <= 65535):
        fail('installation_endpoint_invalid', 'installation discovery endpoint is invalid')
    # Direct HTTPConnection deliberately avoids proxy environment, cookies,
    # redirects and controller bearer sharing. 401 remains an actual refusal.
    connection = connection_factory(str(address), port, timeout=5)
    try:
        connection.request('GET', '/hosting/installation', headers={'Accept': 'application/json'})
        response = connection.getresponse()
        if response.status != 200:
            fail('installation_discovery_unavailable', 'authenticated installation discovery was refused or unavailable')
        raw = response.read(65537)
        if len(raw) > 65536:
            fail('installation_discovery_invalid', 'installation discovery response is too large')
        value = json.loads(raw)
    except (OSError, ValueError, http.client.HTTPException):
        fail('installation_discovery_unavailable', 'bounded installation discovery is unavailable')
    finally:
        connection.close()
    if (not isinstance(value, dict) or set(value) != {'ok', 'installation_schema', 'binding', 'error'}
            or value['ok'] is not True or type(value['installation_schema']) is not int
            or value['installation_schema'] != 1 or value['error'] is not None):
        fail('installation_discovery_invalid', 'installation discovery did not return a full successful envelope')
    return validate_binding(value['binding'])
