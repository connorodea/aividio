import socket

import pytest

from video_studio.providers import netguard
from video_studio.providers.base import ProviderError


def _resolve_to(monkeypatch, *ips):
    monkeypatch.setattr(
        netguard,
        "_resolve",
        lambda host, port, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in ips],
    )


def test_public_https_is_allowed(monkeypatch):
    _resolve_to(monkeypatch, "93.184.215.14")
    netguard.require_public_https("https://cdn.example/video.mp4")


@pytest.mark.parametrize("url", ["http://cdn.example/v.mp4", "file:///etc/passwd", "ftp://x/y", "https:///nohost"])
def test_non_https_or_hostless_is_refused(url):
    with pytest.raises(ProviderError) as err:
        netguard.require_public_https(url)
    assert err.value.retryable is False


@pytest.mark.parametrize(
    "ip",
    ["127.0.0.1", "10.0.0.5", "172.18.0.3", "192.168.1.1", "169.254.169.254", "::1", "fd00::1", "0.0.0.0"],  # noqa: S104 (a refused address, not a bind)
)
def test_private_loopback_and_metadata_addresses_are_refused(monkeypatch, ip):
    _resolve_to(monkeypatch, ip)
    with pytest.raises(ProviderError, match="non-public"):
        netguard.require_public_https("https://evil.example/x.mp4")


def test_any_private_answer_among_public_ones_is_refused(monkeypatch):
    _resolve_to(monkeypatch, "93.184.215.14", "10.1.2.3")
    with pytest.raises(ProviderError):
        netguard.require_public_https("https://mixed.example/x.mp4")


def test_unresolvable_host_is_retryable(monkeypatch):
    def boom(*a, **k):
        raise socket.gaierror("nope")

    monkeypatch.setattr(netguard, "_resolve", boom)
    with pytest.raises(ProviderError) as err:
        netguard.require_public_https("https://gone.example/x.mp4")
    assert err.value.retryable is True


@pytest.mark.parametrize("ip", ["64:ff9b::7f00:1", "64:ff9b::a9fe:a9fe", "64:ff9b::a00:1", "::127.0.0.1"])
def test_ipv6_forms_of_an_internal_ipv4_are_refused(monkeypatch, ip):
    monkeypatch.setattr(netguard, "_resolve", lambda *a, **k: [(10, 1, 6, "", (ip, 443))])
    with pytest.raises(ProviderError, match="non-public"):
        netguard.public_addresses("rebind.example", 443)


def test_nat64_of_a_public_ipv4_is_allowed(monkeypatch):
    monkeypatch.setattr(netguard, "_resolve", lambda *a, **k: [(10, 1, 6, "", ("64:ff9b::5db8:d70e", 443))])
    assert netguard.public_addresses("nat64.example", 443) == ["64:ff9b::5db8:d70e"]


def test_refusal_names_neither_the_host_nor_the_address(monkeypatch, caplog):
    monkeypatch.setattr(
        netguard,
        "_resolve",
        lambda host, port, **_k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.99.88.77", port))],
    )
    with pytest.raises(ProviderError, match="non-public") as err:
        netguard.public_addresses("sec9-priv-host.example.com", 443)
    assert "10.99.88.77" not in str(err.value) and "sec9-priv" not in str(err.value)
    assert err.value.retryable is False


@pytest.mark.parametrize(
    "url",
    [
        "https://cdn.example:SEC9badport/v.mp4",
        "https://cdn.example:99999/v.mp4",
        "https://[SEC9badipv6]/v.mp4",
        "https://user:SEC9secret@cdn.example/v.mp4",
        "sec9scheme://cdn.example/v.mp4",
    ],
)
def test_malformed_url_port_ipv6_and_credentials_are_refused_without_echo(url):
    with pytest.raises(ProviderError) as err:
        netguard.require_public_https(url)
    assert err.value.retryable is False
    assert "SEC9" not in str(err.value) and "sec9" not in str(err.value)
