"""Read-only factory readiness over the existing private TLS registrar."""
from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import re
import ssl
import time
from urllib.parse import urlsplit

from app.infrastructure.it_ops import support


def _registrar_status(url: str, certificate: Path, pin: str) -> dict:
    unavailable = {"ready": False, "maintenance_ready": False}
    parsed = urlsplit(url)
    context = ssl.create_default_context(cafile=str(certificate))
    connection = http.client.HTTPSConnection(parsed.hostname, parsed.port or 443, timeout=4, context=context)
    try:
        connection.connect()
        actual = hashlib.sha256(connection.sock.getpeercert(binary_form=True)).hexdigest().upper()
        if not hmac.compare_digest(actual, pin.upper()):
            return unavailable
        connection.request('GET', '/health', headers={'Connection': 'close'})
        response = connection.getresponse()
        body = response.read(2049)
        if response.status != 200 or len(body) > 2048:
            return unavailable
        result = json.loads(body)
        ready = (isinstance(result, dict) and result.get('status') == 'ok'
                 and type(result.get('protocol')) is int and result['protocol'] == 1
                 and result.get('dynamic_sources') is True)
        return {"ready": ready, "maintenance_ready": bool(ready and type(result.get('maintenance_protocol')) is int
                                                          and result['maintenance_protocol'] == 1)}
    finally:
        connection.close()


def status(device: str | None = None) -> dict:
    from app.application.it_ops.helpnet_maintenance import source_status

    result = {'protocol': 1, 'ready': False, 'dynamic_sources': False, 'maintenance_registrar_ready': False,
              'registration_url': None, 'ssh_operator': None, 'registrar_cert_sha256': None,
              'error': 'configuration_unavailable', **source_status()}
    if device is not None:
        result['device'] = support.enrollment_state(device)
    try:
        raw_root = os.getenv('ELIRA_HELPNET_OPERATOR_ROOT')
        if not raw_root:
            return result
        root = Path(raw_root)
        options = json.loads((root / 'elira-support.json').read_text(encoding='utf-8-sig'))
        settings = json.loads((root / 'secrets/elira-runtime/settings.json').read_text(encoding='utf-8-sig'))
        if not isinstance(options, dict) or not isinstance(settings, dict):
            result['error'] = 'invalid_configuration'
            return result
        url, operator, pin = options['registration_url'], options['ssh_operator'], options['registrar_cert_sha256']
        if not isinstance(url, str):
            result['error'] = 'invalid_configuration'
            return result
        parsed = urlsplit(url)
        if (parsed.scheme != 'https' or parsed.hostname != '10.203.77.2' or parsed.port != 8743
                or parsed.path != '/register' or parsed.query or parsed.fragment or parsed.username
                or parsed.password or operator != '10.203.77.2' or not isinstance(pin, str)
                or not re.fullmatch(r'[A-Fa-f0-9]{64}', pin)):
            result['error'] = 'invalid_configuration'
            return result
        result.update(registration_url=url, ssh_operator=operator, registrar_cert_sha256=pin.upper())
        result['error'] = 'registrar_unavailable'
        registrar = _registrar_status(url, Path(settings['cert']), pin)
        if not registrar['ready']:
            return result
        result.update(ready=True, dynamic_sources=True, maintenance_registrar_ready=registrar['maintenance_ready'], error=None)
        state = result.get('device') or {}
        if state.get('state') == 'issued' and state.get('expires', 0) <= time.time():
            result.update(ready=False, error='grant_expired')
        return result
    except (OSError, ValueError, TypeError, KeyError, http.client.HTTPException):
        return result
