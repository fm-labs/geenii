import smtplib
from email.message import EmailMessage

import pydantic

from geenii.flow.service.base import FlowService, register_service, service_method


class SmtpServiceConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    host: str
    port: int = 587
    username: str | None = None
    password: str | None = pydantic.Field(None, description="Use ${secrets.SMTP_PASSWORD}")
    starttls: bool = pydantic.Field(True, description="Upgrade the connection with STARTTLS (port 587)")
    ssl: bool = pydantic.Field(False, description="Connect with SSL/TLS right away (port 465)")
    sender: str | None = pydantic.Field(None, description="Default From address")
    timeout: float = 30.0


@register_service("smtp")
class SmtpService(FlowService):
    """Sends email through an SMTP server"""

    config_model = SmtpServiceConfig
    title = "Email (SMTP)"
    category = "communication"
    icon = "mail"
    thread_safe = False  # one SMTP connection

    # override in tests
    smtp_class: type[smtplib.SMTP] | None = None

    def open(self):
        c: SmtpServiceConfig = self.config
        cls = self.smtp_class or (smtplib.SMTP_SSL if c.ssl else smtplib.SMTP)
        self.smtp = cls(c.host, c.port, timeout=c.timeout)
        if c.starttls and not c.ssl:
            self.smtp.starttls()
        if c.username:
            self.smtp.login(c.username, c.password or "")

    def close(self):
        smtp = getattr(self, "smtp", None)
        if smtp is not None:
            try:
                smtp.quit()
            except smtplib.SMTPException:
                smtp.close()

    def values(self) -> dict:
        return {"host": self.config.host, "sender": self.config.sender}

    @service_method
    def send(
        self,
        to: str | list[str],
        subject: str,
        body: str,
        html: bool = False,
        sender: str | None = None,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
    ) -> dict:
        """Send an email. Returns the recipients."""
        msg = EmailMessage()
        msg["From"] = sender or self.config.sender or self.config.username or ""
        to_list = [to] if isinstance(to, str) else list(to)
        msg["To"] = ", ".join(to_list)
        if cc:
            msg["Cc"] = ", ".join(cc)
        msg["Subject"] = subject
        msg.set_content(body, subtype="html" if html else "plain")
        recipients = to_list + list(cc or []) + list(bcc or [])
        self.smtp.send_message(msg, to_addrs=recipients)
        return {"recipients": recipients}
