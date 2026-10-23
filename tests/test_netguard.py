import socket

import pytest

from video_studio.providers import netguard
from video_studio.providers.base import ProviderError


def _resolve_to(monkeypatch, *ips):
    monkeypatch.setattr(netguard.socket, "getaddrinfo",
                        lambda host, port, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
                                                      for ip in ips])


def test_public_https_is_allowed(monkeypatch):
    _resolve_to(monkeypatch, "93.184.215.14")
    netguard.require_public_https("https://cdn.example/video.mp4")


@pytest.mark.parametrize("url", ["http://cdn.example/v.mp4", "file:///etc/passwd", "ftp://x/y", "https:///nohost"])
def test_non_https_or_hostless_is_refused(url):
    with pytest.raises(ProviderError) as err:
        netguard.require_public_https(url)
    assert err.value.retryable is False


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.5", "172.18.0.3", "192.168.1.1", "169.254.169.254", "::1",
                                "fd00::1", "0.0.0.0"])  # noqa: S104 (a refused address, not a bind)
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

    monkeypatch.setattr(netguard.socket, "getaddrinfo", boom)
    with pytest.raises(ProviderError) as err:
        netguard.require_public_https("https://gone.example/x.mp4")
    assert err.value.retryable is True
