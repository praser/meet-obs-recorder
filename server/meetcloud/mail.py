import logging

import httpx

log = logging.getLogger("meetcloud.mail")

SUBJECT = "Seu link de acesso ao Meet"


class MailError(Exception):
    """Falha no envio; a mensagem nunca contém a chave da API."""


def _body(link):
    return (
        "Olá!\n\n"
        f"Use o link abaixo para entrar no Meet. Ele vale por 15 minutos e só funciona uma vez:\n\n{link}\n\n"
        "Se você não pediu este acesso, ignore esta mensagem.\n"
    )


class Mailer:
    def send_login(self, email, link):
        raise NotImplementedError


class LogMailer(Mailer):
    """Só para testes locais: grava o link no log em vez de enviar."""

    def send_login(self, email, link):
        log.info("MAIL_DRY_RUN: link de acesso para %s: %s", email, link)


class ResendMailer(Mailer):
    def __init__(self, api_key, sender, *, transport=None):
        self._api_key = api_key
        self._sender = sender
        self._transport = transport

    def send_login(self, email, link):
        try:
            with httpx.Client(timeout=10, transport=self._transport) as client:
                resp = client.post(
                    "https://api.resend.com/emails",
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    json={"from": self._sender, "to": [email], "subject": SUBJECT, "text": _body(link)},
                )
        except httpx.HTTPError as exc:
            raise MailError(f"falha de rede ao falar com o Resend ({type(exc).__name__})") from None
        if resp.status_code >= 300:
            raise MailError(f"Resend respondeu HTTP {resp.status_code}")
