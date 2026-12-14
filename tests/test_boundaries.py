import secrets
from collections import OrderedDict
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.admin import auth
from app.config import Settings
from app.core.security import validate_admin_password, verify_password
from app.email_renderer.render import InvalidTemplate, render_message, validate_source
from app.schemas.send import SendRequest
from app.schemas.template import TemplateCreate


def test_bootstrap_secrets_and_password_limits():
    secret = secrets.token_hex(32)
    config = Settings(_env_file=None, secret_key=secret, session_secret_key="")
    config.validate_startup()
    assert config.effective_session_secret == secret
    for invalid in ("", "  ", "x" * 31):
        with pytest.raises(RuntimeError):
            Settings(_env_file=None, secret_key=invalid).validate_startup()
        with pytest.raises(RuntimeError):
            Settings(
                _env_file=None, secret_key=secret, session_secret_key=invalid or " "
            ).validate_startup()
    validate_admin_password("汉" * 24)
    for invalid in ("", " " * 12, "short", "汉" * 25):
        with pytest.raises(ValueError):
            validate_admin_password(invalid)
    assert not verify_password("a" * 73, "never-checked")


def test_login_throttle_has_expiry_and_bounded_memory(monkeypatch):
    clock = SimpleNamespace(monotonic=lambda: 1.0)
    monkeypatch.setattr(auth, "time", clock)
    monkeypatch.setattr(auth, "_attempts", OrderedDict())
    assert all(auth._allow_login("first") for _ in range(10))
    assert not auth._allow_login("first")
    assert auth._allow_login("second")
    clock.monotonic = lambda: 61.0
    assert auth._allow_login("first")
    for i in range(4100):
        assert auth._allow_login(str(i))
    assert len(auth._attempts) == 4096


def test_renderer_accepts_json_keys_conditionals_loops_and_text():
    subject, html, plain = render_message(
        "{{ user.name | upper }}",
        "{% if user.items is defined %}{% for item in user.items %}"
        "{{ loop.index }}/{{ loop.length }}.{{ item.label }};{% endfor %}{% endif %}",
        "{{ user.items[0].label }} {{ missing | default('ok') }}",
        {"user": {"name": "A&b", "items": [{"label": "<hello>"}, {"label": "B"}]}},
    )
    assert subject == "A&B"
    assert html == "1/2.&lt;hello&gt;;2/2.B;"
    assert plain == "<hello> ok"


@pytest.mark.parametrize(
    "source",
    [
        "{{ helper() }}",
        "{{ user._internal }}",
        "{{ title | safe }}",
        "{{ self }}",
        "{% include 'file.html' %}",
        "{% set a = 1 %}",
        "{{ 2 + 2 }}",
        "{% for x in rows %}{% for y in x %}{{ y }}{% endfor %}{% endfor %}",
        "{% for x in rows recursive %}{{ x }}{% endfor %}",
        "{% for x in rows %}x{% endfor %}" * 9,
        pytest.param("{{ name }}" * 1100, id="too-many-nodes"),
        pytest.param("a" * 512001, id="oversize-source"),
    ],
)
def test_unsupported_template_constructs_rejected_before_save(source):
    with pytest.raises(InvalidTemplate):
        validate_source(source, html=True)
    with pytest.raises(ValidationError):
        TemplateCreate(name="demo", subject="Title", body_html=source)


@pytest.mark.parametrize(
    ("subject", "body", "values"),
    [
        ("Hi", "{% for x in rows %}{{ x }}{% endfor %}", {"rows": list(range(257))}),
        ("Hi", "{% for x in rows %}{{ x }}{% endfor %}", {"rows": "not a list"}),
        ("Hi", "{{ name }}" * 8, {"name": "X" * 75000}),
        ("Hi", "{{ name }}", {"name": "汉" * 43000}),
        ("Hi", "{{ name }}", {"name": float("inf")}),
        ("Hi", "{{ name }}", {"name": "\x00"}),
        ("Hi", "{{ name }}", {"name": "\ud800"}),
        ("{{ name }}", "body", {"name": "X" * 501}),
        ("Hi {{ name }}", "body", {"name": "first\nsecond"}),
        ("{{ title }}", "body", {}),
    ],
)
def test_template_input_and_output_limits(subject, body, values):
    with pytest.raises(InvalidTemplate):
        render_message(subject, body, None, values)


@pytest.mark.parametrize(
    "change",
    [
        {"subject": "  "},
        {"subject": "first\nsecond"},
        {"subject": "大" * 501},
        {"body_html": "\x00"},
        {"body_text": "大" * 200000},
        {"scheduled_at": "2030-01-01T10:00:00"},
        {"webhook_url": "http://localhost/"},
        {"webhook_url": "http://127.0.0.1/"},
        {"webhook_url": "https://[::1]/"},
        {"webhook_url": "https://user:password@example.com/"},
        {"webhook_url": "https://example.com/#a"},
    ],
)
def test_invalid_message_fields(change):
    with pytest.raises(ValidationError):
        SendRequest.model_validate({"subject": "test", "to": ["test@example.com"]} | change)
