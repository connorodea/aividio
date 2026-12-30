import socket

import httpx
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


@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ConnectTimeout])
def test_download_tries_remaining_validated_addresses(tmp_path, monkeypatch, failure):
    addresses = ["2606:4700:4700::1111", "93.184.215.14"]
    lookups, sent = [], []
    now = [0.0]

    def resolve(host, port, **kwargs):
        lookups.append((host, port))
        return [(0, 1, 6, "", (ip, port)) for ip in addresses]

    def send(request):
        sent.append((request.url.host, request.headers["host"], request.extensions["sni_hostname"]))
        if len(sent) == 1:
            now[0] += 2
            raise failure("unavailable")
        assert 0 < request.extensions["timeout"]["connect"] <= 3
        return httpx.Response(200, content=b"clip")

    monkeypatch.setattr(netguard, "monotonic", lambda: now[0], raising=False)
    monkeypatch.setattr(netguard, "_resolve", resolve)
    with httpx.Client(transport=httpx.MockTransport(send), timeout=5) as client:
        dest = netguard.download_public_https_to_file(
            "https://cdn.example:8443/v", tmp_path / "v", max_bytes=4, client=client
        )
    assert lookups == [("cdn.example", 8443)]
    assert sent == [(ip, "cdn.example:8443", "cdn.example") for ip in addresses]
    assert dest.read_bytes() == b"clip"


@pytest.mark.parametrize("timeout", [httpx.Timeout(5.0), httpx.Timeout(30.0, connect=5.0)])
def test_download_stops_address_retries_at_original_deadline(tmp_path, monkeypatch, timeout):
    now = [10.0]
    ips = ["93.184.215.14", "1.1.1.1", "8.8.8.8"]
    _resolve_to(monkeypatch, *ips)
    monkeypatch.setattr(netguard, "monotonic", lambda: now[0], raising=False)
    sent = []

    def send(request):
        sent.append(request.url.host)
        now[0] += 3
        raise httpx.ConnectError("unavailable")

    with httpx.Client(transport=httpx.MockTransport(send), timeout=timeout) as client:
        with pytest.raises(ProviderError) as err:
            netguard.download_public_https_to_file("https://cdn.example/v", tmp_path / "v", max_bytes=4, client=client)
    assert err.value.retryable and sent == ips[:2]
    assert not (tmp_path / "v").exists()


def test_download_pins_each_hop_and_preserves_host_and_tls_name(tmp_path, monkeypatch):
    addresses = {"media.example": "93.184.215.14", "cdn.example": "2606:4700:4700::1111"}
    resolved = []
    sent = []

    def resolve(host, port, **kwargs):
        resolved.append((host, port))
        return [(0, socket.SOCK_STREAM, 6, "", (addresses[host], port))]

    def handle(request):
        sent.append(
            (
                request.url.host,
                request.url.port,
                request.url.raw_path,
                request.headers["host"],
                request.extensions.get("sni_hostname"),
            )
        )
        if len(sent) == 1:
            return httpx.Response(302, headers={"Location": "https://cdn.example:8443/dir/b?asset=2"})
        if len(sent) == 2:
            return httpx.Response(307, headers={"Location": "../final?asset=3"})
        return httpx.Response(200, content=b"media")

    monkeypatch.setattr(netguard, "_resolve", resolve)
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        dest = netguard.download_public_https_to_file(
            "https://media.example/a?asset=1", tmp_path / "asset", max_bytes=10, client=client
        )
    assert dest.read_bytes() == b"media"
    assert sent == [
        (addresses["media.example"], None, b"/a?asset=1", "media.example", "media.example"),
        (addresses["cdn.example"], 8443, b"/dir/b?asset=2", "cdn.example:8443", "cdn.example"),
        (addresses["cdn.example"], 8443, b"/final?asset=3", "cdn.example:8443", "cdn.example"),
    ]
    assert resolved == [("media.example", 443), ("cdn.example", 8443), ("cdn.example", 8443)]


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
