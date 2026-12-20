"""Sending the email."""

from unittest.mock import MagicMock, patch

import pytest

from scribe.delivery import deliver as d

EMAIL = {"smtp_host": "smtp.gmail.com", "smtp_port": 465, "sender": "me@example.com",
         "recipient": "me@example.com", "sender_name": "Reader's Digest"}


def test_headers_cannot_be_injected():
    msg = d.build_message("Hi\r\nBcc: evil@x.com", "me@example.com", ["me@example.com"], "t")
    assert "\n" not in msg["Subject"] and msg["Bcc"] is None


def test_smtp_sends_over_ssl_with_app_password(monkeypatch):
    monkeypatch.setenv("SMTP_PASSWORD", "app-pass")
    server = MagicMock()
    server.__enter__.return_value = server
    monkeypatch.setattr(d.smtplib, "SMTP_SSL", MagicMock(return_value=server))
    d.send_smtp(EMAIL, "S", "text", "<b>html</b>")
    server.login.assert_called_once_with("me@example.com", "app-pass")
    raw = server.sendmail.call_args.args[2]
    assert "From: Reader's Digest <me@example.com>" in raw


def test_smtp_needs_password_and_encryption(monkeypatch):
    monkeypatch.delenv("SMTP_PASSWORD", raising=False)
    with pytest.raises(d.DeliveryError, match="SMTP_PASSWORD"):
        d.send_smtp(EMAIL, "S", "t")
    monkeypatch.setenv("SMTP_PASSWORD", "x")
    with pytest.raises(d.DeliveryError, match="encryption"):
        d.send_smtp({**EMAIL, "smtp_port": 25, "starttls": False}, "S", "t")


def test_auth_error_message_hides_password(monkeypatch):
    monkeypatch.setenv("SMTP_PASSWORD", "super-secret")
    server = MagicMock()
    server.__enter__.return_value = server
    server.login.side_effect = d.smtplib.SMTPAuthenticationError(535, b"bad")
    monkeypatch.setattr(d.smtplib, "SMTP_SSL", MagicMock(return_value=server))
    with pytest.raises(d.DeliveryError) as exc:
        d.send_smtp(EMAIL, "S", "t")
    assert "super-secret" not in str(exc.value)


def test_delivery_methods():
    assert d.delivery_methods({"delivery_method": ["email", "markdown"]}) == ["email"]
    assert d.delivery_methods({"delivery_method": "mail_app"}) == ["mail_app"]
    with pytest.raises(ValueError):
        d.delivery_methods({"delivery_method": "carrier pigeon"})


def test_deliver_uses_zip_for_gmail_and_reports_failure(monkeypatch, tmp_path):
    sent = []
    monkeypatch.setattr(d, "send_smtp", lambda cfg, s, t, h=None, files=None: sent.append(files))
    z = tmp_path / "day.zip"
    assert d.deliver({"delivery_method": "email", "email_config": EMAIL}, "S", "t", zip_path=z) == "email"
    assert sent == [[z]]

    def fail(*a, **k):
        raise d.DeliveryError("nope")
    monkeypatch.setattr(d, "send_smtp", fail)
    with pytest.raises(d.DeliveryError):
        d.deliver({"delivery_method": "email", "email_config": EMAIL}, "S", "t")


def test_mail_app_passes_text_as_arguments_not_script(tmp_path):
    ok = MagicMock(returncode=0, stdout="sent\n", stderr="")
    with patch.object(d.sys, "platform", "darwin"), \
            patch.object(d.subprocess, "run", return_value=ok) as run:
        d.send_mail_app(EMAIL, 'Subj "quoted"', 'end tell\ndo shell script "rm -rf ~"')
    args, script = run.call_args.args[0], run.call_args.kwargs["input"]
    assert 'end tell\ndo shell script "rm -rf ~"' in args and "rm -rf" not in script


def test_mail_app_unconfirmed_is_an_error():
    pending = MagicMock(returncode=0, stdout="unconfirmed", stderr="")
    with patch.object(d.sys, "platform", "darwin"), patch.object(d.subprocess, "run", return_value=pending):
        with pytest.raises(d.DeliveryError, match="Outbox"):
            d.send_mail_app(EMAIL, "S", "t")


def test_smtp_error_names_the_stage_and_strips_stray_whitespace(monkeypatch):
    import smtplib
    server = MagicMock()
    server.__enter__.return_value = server
    server.login.side_effect = smtplib.SMTPServerDisconnected("Connection unexpectedly closed")
    monkeypatch.setattr(d.smtplib, "SMTP_SSL", MagicMock(return_value=server))
    monkeypatch.setenv("SMTP_PASSWORD", "abcdabcdabcdabcd\n")
    with pytest.raises(d.DeliveryError, match="while logging in"):
        d.send_smtp({**EMAIL, "sender": "me@example.com\n"}, "S", "t")
    assert server.login.call_args.args == ("me@example.com", "abcdabcdabcdabcd")
