"""Per-user webhooks: SSRF-safe delivery and the delivery queue (plain sync functions)."""
import http.client
import ipaddress
import json
import logging
import re
import socket
import ssl
from datetime import datetime
from urllib.parse import urlsplit

import webhooks  # host/webhooks.py (on sys.path via meetcloud/__init__.py)

from . import crypto

log = logging.getLogger("meetcloud.hooks")

MAX_ATTEMPTS = len(webhooks.RETRY_DELAYS) + 1
FORBIDDEN_HEADERS = {"host", "content-length", "transfer-encoding", "connection"}

_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_6TO4 = ipaddress.ip_network("2002::/16")


class BlockedURL(Exception):
    """Webhook URL refused; the message is a pt-BR reason safe to show to the user."""


def _is_blocked(ip):
    if isinstance(ip, ipaddress.IPv6Address) and (ip.ipv4_mapped or ip in _NAT64 or ip in _6TO4):
        return True
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT:
        return True
    return (not ip.is_global or ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
            or ip.is_reserved or ip.is_unspecified)


def _parse(url):
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise BlockedURL("URL inválida") from None
    if parts.scheme not in ("http", "https"):
        raise BlockedURL("só são aceitas URLs http e https")
    if not parts.hostname:
        raise BlockedURL("URL sem endereço")
    return parts, port or (443 if parts.scheme == "https" else 80)


_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/+-]{0,199}")
DELIVERY_TTL = 7 * 86400  # entregas concluídas/falhas guardam sala, URLs e links de 7 dias: somem depois disso


def valid_model(model):
    """Nome de modelo seguro para o curl: começa com letra/número (nada de @, < ou -) e só [A-Za-z0-9._:/+-]."""
    return isinstance(model, str) and _MODEL.fullmatch(model) is not None


_LDH_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def validate_account_url(url):
    """Extra rules for URLs handed to curl: no userinfo (secrets go in key/headers) and a strict host:
    an LDH DNS name, an IPv4 literal or a bracketed IPv6. Raises BlockedURL (pt-BR); returns (host, port)."""
    parts, port = _parse(url)
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise BlockedURL("a URL não pode conter usuário e senha; use a chave ou os cabeçalhos")
    host = parts.netloc.rpartition(":")[0] if parts.netloc.rpartition(":")[2].isdigit() and not parts.netloc.endswith("]") \
        else parts.netloc
    if host.startswith("["):
        try:
            if not host.endswith("]") or ipaddress.ip_address(host[1:-1]).version != 6:
                raise ValueError
        except ValueError:
            raise BlockedURL("endereço IPv6 inválido") from None
        return parts.hostname, port
    try:
        ipaddress.IPv4Address(host)
        return host, port
    except ValueError:
        pass
    if len(host) > 253 or not all(_LDH_LABEL.fullmatch(label) for label in host.split(".")):
        raise BlockedURL("nome de servidor inválido (use apenas letras, números, hífen e pontos)")
    return host, port


def check_url(url, *, resolve=socket.getaddrinfo, allow_private=False):
    """Returns the public IPs the host resolves to; raises BlockedURL if any is internal or special."""
    parts, port = _parse(url)
    host = parts.hostname
    try:
        literal = ipaddress.ip_address(host.split("%")[0])
        addresses = [str(literal)]
    except ValueError:
        try:
            infos = resolve(host, port, type=socket.SOCK_STREAM)
        except OSError:
            raise BlockedURL("não foi possível resolver o endereço") from None
        addresses = []
        for info in infos:
            ip = info[4][0].split("%")[0]
            if ip not in addresses:
                addresses.append(ip)
    if not addresses:
        raise BlockedURL("o endereço não resolve para nenhum IP")
    for address in addresses:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            raise BlockedURL("endereço inválido") from None
        if not allow_private and _is_blocked(ip):
            raise BlockedURL("endereço de rede interna ou reservada não é permitido")
    return addresses


class _Pinned(http.client.HTTPConnection):
    """Connects to a fixed IP while Host (and TLS SNI/verification) stay the hostname."""

    def __init__(self, ip, hostname, port, timeout):
        super().__init__(hostname, port, timeout=timeout)
        self._ip = ip

    def connect(self):
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)


class _PinnedTLS(_Pinned):
    def connect(self):
        super().connect()
        self.sock = ssl.create_default_context().wrap_socket(self.sock, server_hostname=self.host)


def _default_connect(scheme, ip, port, hostname, timeout):
    return (_PinnedTLS if scheme == "https" else _Pinned)(ip, hostname, port, timeout)


def send(method, url, headers, body, *, resolve=socket.getaddrinfo, connect=_default_connect, allow_private=False):
    """One HTTP request to the IP that passed the check; returns the status (3xx is not followed)."""
    ips = check_url(url, resolve=resolve, allow_private=allow_private)
    parts, port = _parse(url)
    target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    clean = {k: v for k, v in (headers or {}).items() if k.lower() not in FORBIDDEN_HEADERS}
    last = None
    for ip in ips:
        try:
            conn = connect(parts.scheme, ip, port, parts.hostname, webhooks.TIMEOUT)
        except OSError as error:
            last = error
            continue
        try:
            conn.request(method, target, body=body, headers=clean)
            response = conn.getresponse()
            response.read(0)
            return response.status
        finally:
            conn.close()
    raise last or OSError("sem conexão")


def _meeting_id(data):
    meeting = data.get("meeting") if isinstance(data, dict) else None
    mid = meeting.get("id") if isinstance(meeting, dict) else None
    return mid if isinstance(mid, str) else None


def emit(conn, user_id, event, data, *, now):
    """Queues one delivery per webhook of the user that matches the event (data's own timestamp wins).

    Each delivery records the meeting id (when the data has one) so deleting a meeting removes them."""
    body = None
    meeting_id = _meeting_id(data)
    for hook in conn.execute("SELECT id, events_json FROM webhooks WHERE user_id=? ORDER BY id", (user_id,)).fetchall():
        events = json.loads(hook["events_json"] or "[]")
        if "*" not in events and event not in events:
            continue
        if body is None:
            payload = webhooks.build_payload(event, data, now=datetime.fromtimestamp(now).astimezone())
            body = json.dumps(payload, ensure_ascii=False)
        conn.execute("INSERT INTO deliveries(user_id, webhook_id, event, body, attempts, next_at, status, meeting_id, "
                     "created_at) VALUES (?,?,?,?,0,?,'pending',?,?)",
                     (user_id, hook["id"], event, body, now, meeting_id, now))


def prune_deliveries(conn, *, now):
    """Apaga entregas 'done'/'failed' criadas há mais de 7 dias; devolve quantas."""
    return conn.execute("DELETE FROM deliveries WHERE status IN ('done', 'failed') AND created_at < ?",
                        (now - DELIVERY_TTL,)).rowcount


def _safe_url(url):
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}"


_send = send


def run_due(conn, settings, *, now, send=None):
    """Attempts the due deliveries; returns how many were attempted."""
    if send is None:
        def send(method, url, headers, body):
            return _send(method, url, headers, body, allow_private=settings.ALLOW_PRIVATE_WEBHOOKS_FOR_TESTS)
    rows = conn.execute("SELECT d.id, d.event, d.body, d.attempts, w.url, w.method, w.headers_enc, w.secret_enc "
                        "FROM deliveries d JOIN webhooks w ON w.id = d.webhook_id "
                        "WHERE d.status='pending' AND d.next_at <= ? ORDER BY d.id", (now,)).fetchall()
    for row in rows:
        outcome = None
        try:
            headers = json.loads(crypto.open_(settings.DATA_KEY, row["headers_enc"]) or "{}") if row["headers_enc"] else {}
            secret = crypto.open_(settings.DATA_KEY, row["secret_enc"]) if row["secret_enc"] else ""
            body = row["body"].encode("utf-8")
            signed = webhooks.signed_headers({"headers": headers, "secret": secret}, body)
            status = send((row["method"] or "POST").upper(), row["url"], signed, body)
            if 200 <= status < 300:
                conn.execute("UPDATE deliveries SET attempts=attempts+1, status='done' WHERE id=?", (row["id"],))
                continue
            outcome = f"HTTP {status}"
        except BlockedURL as error:
            outcome = f"bloqueado: {error}"
        except Exception as error:  # message may hold the URL/secrets: type only
            outcome = type(error).__name__
        attempts = row["attempts"] + 1
        if attempts >= MAX_ATTEMPTS:
            conn.execute("UPDATE deliveries SET attempts=?, status='failed' WHERE id=?", (attempts, row["id"]))
            log.warning("falha ao entregar %s para %s após %d tentativas: %s",
                        row["event"], _safe_url(row["url"]), attempts, outcome)
        else:
            conn.execute("UPDATE deliveries SET attempts=?, next_at=? WHERE id=?",
                         (attempts, now + webhooks.RETRY_DELAYS[attempts - 1], row["id"]))
    return len(rows)
