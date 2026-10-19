import os
import smtplib
import ssl
from email.message import EmailMessage
from urllib.parse import quote, urlsplit


class InvitationDeliveryError(RuntimeError):
    pass


def send_invitation_email(email: str, display_name: str, token: str) -> None:
    host = os.getenv("SMTP_HOST", "").strip()
    sender = os.getenv("SMTP_FROM", "").strip()
    if not host or not sender:
        raise InvitationDeliveryError("SMTP_HOST and SMTP_FROM must be configured")

    frontend_url = os.getenv("FRONTEND_BASE_URL", "").rstrip("/")
    if not frontend_url:
        raise InvitationDeliveryError("FRONTEND_BASE_URL must be configured")
    parsed_url = urlsplit(frontend_url)
    if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
        raise InvitationDeliveryError("FRONTEND_BASE_URL must be an absolute HTTP(S) URL")
    if (
        parsed_url.scheme != "https"
        and parsed_url.hostname not in ("localhost", "127.0.0.1", "::1")
    ):
        raise InvitationDeliveryError(
            "FRONTEND_BASE_URL must use HTTPS except for local development"
        )
    invitation_url = f"{frontend_url}/accept-invitation#token={quote(token, safe='')}"

    message = EmailMessage()
    message["Subject"] = "Your ClaimGuard invitation"
    message["From"] = sender
    message["To"] = email
    message.set_content(
        f"Hello {display_name},\n\n"
        "You have been invited to ClaimGuard. Use this one-time link within "
        f"24 hours to set your password:\n\n{invitation_url}\n\n"
        "If you were not expecting this invitation, you can ignore this email."
    )

    username = os.getenv("SMTP_USERNAME", "").strip()
    password = os.getenv("SMTP_PASSWORD", "")
    if bool(username) != bool(password):
        raise InvitationDeliveryError(
            "SMTP_USERNAME and SMTP_PASSWORD must either both be set or both be empty"
        )

    port = int(os.getenv("SMTP_PORT", "587"))
    use_ssl = os.getenv("SMTP_USE_SSL", "false").strip().lower() == "true"
    timeout = 10
    try:
        if use_ssl:
            with smtplib.SMTP_SSL(
                host, port, timeout=timeout, context=ssl.create_default_context()
            ) as client:
                if username:
                    client.login(username, password)
                client.send_message(message)
        else:
            with smtplib.SMTP(host, port, timeout=timeout) as client:
                client.ehlo()
                client.starttls(context=ssl.create_default_context())
                client.ehlo()
                if username:
                    client.login(username, password)
                client.send_message(message)
    except (OSError, smtplib.SMTPException) as error:
        raise InvitationDeliveryError("Could not deliver invitation email") from error
