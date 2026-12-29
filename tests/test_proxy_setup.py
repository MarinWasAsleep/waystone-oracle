"""Tests hors-ligne pour waystone_oracle.proxy_setup."""

from __future__ import annotations

import copy
import dataclasses

import pytest

from waystone_oracle.proxy_setup import (
    PROXY_FORMAT_EXAMPLES,
    ProxyParseResult,
    ProxySpec,
    add_proxies_to_routes,
    external_route_count,
    external_route_summary,
    format_examples_lines,
    is_external_route,
    mask_proxy,
    merge_routes_into_config,
    needs_onboarding,
    parse_proxy_line,
    parse_proxy_lines,
    remove_external_route,
)


# ---------------------------------------------------------------------------
# ProxySpec / URL canonique
# ---------------------------------------------------------------------------


def test_spec_url_http_no_auth():
    spec = ProxySpec("proxy.example.com", 8080)
    assert spec.scheme == "http"
    assert spec.username == "" and spec.password == ""
    assert spec.url == "http://proxy.example.com:8080"


def test_spec_url_https_with_auth():
    spec = ProxySpec("proxy.example.com", 443, "alice", "s3cret", "https")
    assert spec.url == "https://alice:s3cret@proxy.example.com:443"


def test_spec_is_frozen():
    spec = ProxySpec("host.example", 8080)
    with pytest.raises(dataclasses.FrozenInstanceError):
        spec.host = "other.example"  # type: ignore[misc]


def test_spec_ipv6_canonical_brackets_and_normalization():
    spec = ProxySpec("[2001:DB8::1]", 3128, "u", "p")
    assert spec.host == "2001:db8::1"
    assert spec.url == "http://u:p@[2001:db8::1]:3128"


def test_spec_uppercase_host_and_scheme_normalized():
    spec = ProxySpec("Proxy.Example.COM", 8080, scheme="HTTPS")
    assert spec.host == "proxy.example.com"
    assert spec.scheme == "https"
    assert spec.url == "https://proxy.example.com:8080"


@pytest.mark.parametrize("port", [0, -1, 65536, 100000])
def test_spec_rejects_out_of_range_port(port):
    with pytest.raises(ValueError, match="Port"):
        ProxySpec("host.example", port)


@pytest.mark.parametrize("port", [True, False, 80.0, "abc"])
def test_spec_rejects_bad_port_type(port):
    with pytest.raises(ValueError, match="Port"):
        ProxySpec("host.example", port)  # type: ignore[arg-type]


@pytest.mark.parametrize("host", ["", "   ", "bad host", "bad/host", "user@host", "a\x00b"])
def test_spec_rejects_bad_host(host):
    with pytest.raises(ValueError, match="Hôte"):
        ProxySpec(host, 8080)


def test_spec_rejects_invalid_ipv6():
    with pytest.raises(ValueError, match="IPv6"):
        ProxySpec("[not::an::ipv6::zz]", 8080)


@pytest.mark.parametrize("scheme", ["socks5", "socks4", "socks5h", "SOCKS"])
def test_spec_rejects_socks(scheme):
    with pytest.raises(ValueError, match="SOCKS non supporté"):
        ProxySpec("host.example", 1080, scheme=scheme)


def test_spec_rejects_unsupported_scheme():
    with pytest.raises(ValueError, match="HTTP/HTTPS"):
        ProxySpec("host.example", 21, scheme="ftp")


@pytest.mark.parametrize("username,password", [("alice", ""), ("", "secret"), ("a b", "x"), ("u", "p\tq")])
def test_spec_rejects_incomplete_or_whitespace_credentials(username, password):
    with pytest.raises(ValueError):
        ProxySpec("host.example", 8080, username, password)


# ---------------------------------------------------------------------------
# parse_proxy_line : formats acceptés / rejetés
# ---------------------------------------------------------------------------


def test_parse_url_http_with_auth():
    spec = parse_proxy_line("http://alice:secret@proxy.example.com:8080")
    assert spec == ProxySpec("proxy.example.com", 8080, "alice", "secret", "http")


def test_parse_url_https_without_auth():
    spec = parse_proxy_line("  https://proxy.example.com:8443  ")
    assert spec == ProxySpec("proxy.example.com", 8443, scheme="https")


def test_parse_url_trailing_slash_accepted():
    spec = parse_proxy_line("http://alice:secret@proxy.example.com:8080/")
    assert spec.url == "http://alice:secret@proxy.example.com:8080"


def test_parse_url_percent_encoded_credentials_decoded():
    spec = parse_proxy_line("http://u%40x:p%3Ass%23@host.example:8080")
    assert spec.username == "u@x"
    assert spec.password == "p:ss#"
    assert spec.url == "http://u%40x:p%3Ass%23@host.example:8080"


def test_parse_user_pass_at_host_port():
    spec = parse_proxy_line("bob:pw@proxy.example.com:3128")
    assert spec == ProxySpec("proxy.example.com", 3128, "bob", "pw")


def test_parse_user_pass_at_host_port_numeric_password():
    spec = parse_proxy_line("alice:1234@1.2.3.4:8080")
    assert spec == ProxySpec("1.2.3.4", 8080, "alice", "1234")


def test_parse_host_port_user_pass_with_colons_in_password():
    spec = parse_proxy_line("proxy.example.com:8080:alice:pa:ss:word")
    assert spec == ProxySpec("proxy.example.com", 8080, "alice", "pa:ss:word")


def test_parse_host_port_user_pass_with_at_and_colon_in_password():
    spec = parse_proxy_line("proxy.example.com:8080:alice:p@ss:w")
    assert spec == ProxySpec("proxy.example.com", 8080, "alice", "p@ss:w")


def test_parse_host_port_without_auth():
    spec = parse_proxy_line("proxy.example.com:8080")
    assert spec == ProxySpec("proxy.example.com", 8080)


def test_parse_host_port_at_user_pass():
    spec = parse_proxy_line("proxy.example.com:9000@user:pass")
    assert spec == ProxySpec("proxy.example.com", 9000, "user", "pass")


def test_parse_ip_port_at_user_pass_numeric_password():
    spec = parse_proxy_line("1.2.3.4:8080@alice:1234")
    assert spec == ProxySpec("1.2.3.4", 8080, "alice", "1234")


def test_parse_host_port_at_user_pass_with_colon_in_password():
    spec = parse_proxy_line("proxy.example.com:9000@user:pa:ss")
    assert spec == ProxySpec("proxy.example.com", 9000, "user", "pa:ss")


def test_parse_ipv6_url_and_bracket_forms():
    assert parse_proxy_line("http://alice:pw@[2001:db8::1]:8080") == ProxySpec(
        "2001:db8::1", 8080, "alice", "pw"
    )
    assert parse_proxy_line("[2001:db8::1]:8080") == ProxySpec("2001:db8::1", 8080)
    assert parse_proxy_line("[2001:db8::1]:8080:alice:pw") == ProxySpec(
        "2001:db8::1", 8080, "alice", "pw"
    )
    assert parse_proxy_line("[::1]:8080@alice:pw") == ProxySpec(
        "::1", 8080, "alice", "pw"
    )


@pytest.mark.parametrize(
    "line",
    [
        "http://::1:8080",
        "::1:8080",
        "http://[2001:db8::1:8080",
        "[2001:db8::1:8080",
    ],
)
def test_parse_rejects_malformed_ipv6(line):
    with pytest.raises(ValueError):
        parse_proxy_line(line)


def test_parse_format3_password_with_at_sign():
    spec = parse_proxy_line("host.example:8080:user:p@ss")
    assert spec.password == "p@ss"

    spec2 = parse_proxy_line("host.example:8080:user:p@ss:123")
    assert spec2 == ProxySpec("host.example", 8080, "user", "p@ss:123")


# ---------------------------------------------------------------------------
# Encodage / roundtrip des identifiants spéciaux et {session}
# ---------------------------------------------------------------------------


def test_special_char_credentials_roundtrip_spec_url_parse():
    spec = ProxySpec("host.example", 8080, "u@ser:name", "p@ss:w/rd?%#+&=", "https")
    url = spec.url
    assert url == (
        "https://u%40ser%3Aname:p%40ss%3Aw%2Frd%3F%25%23%2B%26%3D@host.example:8080"
    )
    parsed = parse_proxy_line(url)
    assert parsed == spec
    assert parsed.url == url


def test_special_char_raw_format2_roundtrip():
    raw = "user_name:p@ss:w/rd?%#+&@host.example:8080"
    spec = parse_proxy_line(raw)
    assert spec.username == "user_name"
    assert spec.password == "p@ss:w/rd?%#+&"
    reparsed = parse_proxy_line(spec.url)
    assert reparsed == spec


def test_percent_literal_in_raw_password_is_encoded_not_lost():
    spec = parse_proxy_line("host.example:8080:user:pa%40ss")
    assert spec.password == "pa%40ss"
    assert "%2540" in spec.url
    assert parse_proxy_line(spec.url) == spec


def test_session_placeholder_preserved_in_url_and_roundtrip():
    spec = ProxySpec(
        "gateway.example", 8080, "user-session-{session}", "pw-{session}"
    )
    assert spec.url == (
        "http://user-session-{session}:pw-{session}@gateway.example:8080"
    )
    assert parse_proxy_line(spec.url) == spec
    raw_spec = parse_proxy_line("gateway.example:8080:user-session-{session}:pw-{session}")
    assert raw_spec.url == spec.url


def test_other_braces_are_percent_encoded_but_session_placeholder_kept():
    spec = ProxySpec("host.example", 8080, "u{other}", "p{session}{x}")
    assert spec.url == "http://u%7Bother%7D:p{session}%7Bx%7D@host.example:8080"
    assert parse_proxy_line(spec.url) == spec


@pytest.mark.parametrize("scheme", ["socks5", "socks4", "socks4a", "socks5h", "SOCKS5"])
def test_parse_rejects_socks_with_friendly_message(scheme):
    with pytest.raises(ValueError) as excinfo:
        parse_proxy_line(f"{scheme}://user:secret@host.example:1080")
    assert str(excinfo.value) == "SOCKS non supporté (utilise HTTP/HTTPS)"
    assert "secret" not in str(excinfo.value)


def test_parse_rejects_unsupported_scheme():
    with pytest.raises(ValueError, match=r"Schéma non supporté.*HTTP/HTTPS"):
        parse_proxy_line("ftp://user:secret@host.example:21")


@pytest.mark.parametrize(
    "line",
    [
        "",
        "   ",
        "# comment",
        "hostonly",
        "host.example:",
        "host.example:abc",
        "host.example:0",
        "host.example:65536",
        ":8080",
        "http://host.example",
        "http://host.example:99999",
        "http://user@host.example:8080",
        "http://user:@host.example:8080",
        "http://:pass@host.example:8080",
        "http://:@host.example:8080",
        "http://host.example:8080/path",
        "http://host.example:8080?x=1",
        "http://host.example:8080#frag",
        "host.example:8080:user",
        "host.example:8080:user:",
        "host.example:8080::pass",
        "host:8080:user:pass word",
        "host.example:8080\tuser:pass",
        "user:pass@host",
        "user:pass@host:abc",
        "http://user:pa%ZZss@host.example:8080",
        "user:pass@host:8080:extra@junk",
    ],
)
def test_parse_rejects_malformed_lines(line):
    with pytest.raises(ValueError) as excinfo:
        parse_proxy_line(line)
    msg = str(excinfo.value)
    assert msg
    assert "secret" not in msg.lower()


def test_errors_never_leak_password():
    secret = "UltraSecretPassw0rd!"
    bad_lines = [
        f"http://user:{secret}@host.example:99999",
        f"http://user:{secret}@host.example",
        f"socks5://user:{secret}@host.example:1080",
        f"socks4://user:{secret}@host.example:1080",
        f"ftp://user:{secret}@host.example:21",
        f"host.example:99999:user:{secret}",
        f"host.example:8080:user",
        f"host.example:notaport:user:{secret}",
        f"user:{secret}@host.example:abc",
        f"user:{secret}@host.example",
        f"http://user:{secret}@host.example:8080/path",
        f"host.example:8080:user:{secret} with space",
        f"http://user:{secret}%ZZ@host.example:8080",
    ]
    for line in bad_lines:
        with pytest.raises(ValueError) as excinfo:
            parse_proxy_line(line)
        assert secret not in str(excinfo.value)
    result = parse_proxy_lines("\n".join(bad_lines))
    assert result.specs == []
    assert len(result.errors) == len(bad_lines)
    assert all(err.startswith("Ligne ") for err in result.errors)
    joined = "\n".join(result.errors)
    assert secret not in joined


# ---------------------------------------------------------------------------
# parse_proxy_lines : commentaires, erreurs numérotées, déduplication
# ---------------------------------------------------------------------------


def test_parse_lines_accepts_all_formats_and_preserves_order():
    text = """
    # proxys payants
    http://u1:p1@host1.example:8080

    https://host2.example:443
    u3:p3@host3.example:3128
    host4.example:9000:u4:p4
    host5.example:8000
    host6.example:7000@u6:p6
    """
    result = parse_proxy_lines(text)
    assert isinstance(result, ProxyParseResult)
    assert result.errors == []
    assert result.duplicates == 0
    assert [s.host for s in result.specs] == [
        "host1.example",
        "host2.example",
        "host3.example",
        "host4.example",
        "host5.example",
        "host6.example",
    ]
    assert result.specs[1].scheme == "https"
    assert result.specs[3].password == "p4"


def test_parse_lines_reports_numbered_french_errors():
    text = "http://host1.example:8080\n# commentaire\n\nsocks5://u:p@host2.example:1080\nbadline\n"
    result = parse_proxy_lines(text)
    assert len(result.specs) == 1
    assert len(result.errors) == 2
    assert result.errors[0] == "Ligne 4 : SOCKS non supporté (utilise HTTP/HTTPS)"
    assert result.errors[1].startswith("Ligne 5 : ")


def test_parse_lines_deduplicates_canonical_urls_and_counts():
    text = "\n".join(
        [
            "http://u:p@host.example:8080",
            "u:p@host.example:8080",
            "http://u:p@host.example:8080/",
            "host.example:8080",
            "host.example:8080",
            "https://u:p@host.example:8080",
        ]
    )
    result = parse_proxy_lines(text)
    assert [s.url for s in result.specs] == [
        "http://u:p@host.example:8080",
        "http://host.example:8080",
        "https://u:p@host.example:8080",
    ]
    assert result.duplicates == 3
    assert result.errors == []


def test_parse_lines_handles_empty_and_none_like_inputs():
    assert parse_proxy_lines("").specs == []
    assert parse_proxy_lines("   \n# only\n\n").errors == []
    assert parse_proxy_lines(None).specs == []  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# mask_proxy
# ---------------------------------------------------------------------------


def test_mask_proxy_url():
    assert mask_proxy("http://alice:secret@host.example:8080") == (
        "http://alice:***@host.example:8080"
    )


def test_mask_proxy_https_and_encoded_password():
    masked = mask_proxy("https://alice:S3cr%40tP%3Ass@host.example:443")
    assert masked == "https://alice:***@host.example:443"
    assert "S3cr" not in masked
    assert "P%3Ass" not in masked


def test_mask_proxy_raw_formats_hide_password():
    secret = "MySecretPass"
    for line in [
        f"alice:{secret}@host.example:8080",
        f"host.example:8080:alice:{secret}",
        f"host.example:8080@alice:{secret}",
        f"socks5://alice:{secret}@host.example:1080",
        f"https://alice:{secret}@host.example:8443",
    ]:
        masked = mask_proxy(line)
        assert secret not in masked
        assert "***" in masked
        assert "alice" in masked


def test_mask_proxy_password_with_special_chars_never_leaks():
    secret = "p@ss:w/rd#%"
    spec = ProxySpec("host.example", 8080, "alice", secret)
    masked = mask_proxy(spec.url)
    assert masked == "http://alice:***@host.example:8080"
    assert secret not in masked
    assert "p%40ss" not in masked


def test_mask_proxy_ipv6():
    assert mask_proxy("http://alice:secret@[2001:db8::1]:8080") == (
        "http://alice:***@[2001:db8::1]:8080"
    )


def test_mask_proxy_leaves_no_auth_and_direct_unchanged():
    for line in [
        "http://host.example:8080",
        "host.example:8080",
        "",
        "   ",
        "direct",
    ]:
        assert mask_proxy(line) == line


# ---------------------------------------------------------------------------
# Routes : détection, comptage, onboarding
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "route,expected",
    [
        ("http://u:p@host:8080", True),
        ("  host:8080  ", True),
        ({"id": "isp-1", "proxy": "http://host:8080"}, True),
        ({"id": "isp-1", "proxy": "  host:8080  "}, True),
        ("", False),
        ("   ", False),
        ({"id": "direct", "proxy": ""}, False),
        ({"id": "direct", "proxy": "   "}, False),
        ({"id": "direct", "proxy": None}, False),
        ({"id": "direct"}, False),
        (None, False),
        (123, False),
    ],
)
def test_is_external_route(route, expected):
    assert is_external_route(route) is expected


def test_external_route_count():
    routes = [
        "http://a:b@h1:1",
        {"id": "direct", "proxy": ""},
        "   ",
        {"id": "isp-2", "proxy": "http://h2:2"},
        {"id": "direct", "proxy": None},
        None,
    ]
    assert external_route_count(routes) == 2
    assert external_route_count(None) == 0
    assert external_route_count([]) == 0
    assert external_route_count([{"proxy": ""}, ""]) == 0


def test_needs_onboarding_new_empty_config():
    assert needs_onboarding({}) is True
    assert needs_onboarding({"onboarding_completed": False, "egress_routes": []}) is True
    assert needs_onboarding({"egress_routes": [{"id": "direct", "proxy": ""}]}) is True
    assert needs_onboarding({"egress_routes": None}) is True


def test_needs_onboarding_existing_proxy_user_skips_wizard():
    cfg = {
        "onboarding_completed": False,
        "egress_routes": [{"id": "isp-1", "proxy": "http://u:p@host:8080"}],
    }
    assert needs_onboarding(cfg) is False
    cfg_string = {"egress_routes": ["host:8080"]}
    assert needs_onboarding(cfg_string) is False


def test_needs_onboarding_completed_user_never_sees_wizard():
    assert needs_onboarding({"onboarding_completed": True, "egress_routes": []}) is False
    assert needs_onboarding({"onboarding_completed": True}) is False
    assert needs_onboarding({"onboarding_completed": True, "egress_routes": None}) is False


# ---------------------------------------------------------------------------
# add_proxies_to_routes
# ---------------------------------------------------------------------------


def test_add_proxies_to_empty_routes():
    specs = [
        ProxySpec("h1.example", 8080, "u1", "p1"),
        ProxySpec("h2.example", 8081, "u2", "p2", "https"),
    ]
    routes, added = add_proxies_to_routes(None, specs)
    assert added == 2
    assert routes == [
        {
            "id": "isp-1",
            "proxy": "http://u1:p1@h1.example:8080",
            "priority": 1,
            "dedicated": True,
        },
        {
            "id": "isp-2",
            "proxy": "https://u2:p2@h2.example:8081",
            "priority": 1,
            "dedicated": True,
        },
        {"id": "direct", "proxy": "", "priority": 10},
    ]


def test_add_proxies_avoids_id_collisions_and_preserves_existing_routes():
    existing = [
        {"id": "isp-1", "proxy": "http://old1:pass@h1:1", "priority": 3, "dedicated": False},
        {
            "id": "route-custom",
            "proxy": "http://old2:pass@h2:2",
            "priority": 5,
            "dedicated": True,
            "rotate_on_429": True,
            "extra": {"nested": [1, 2]},
        },
        {"id": "isp-3", "proxy": "http://old3:pass@h3:3", "priority": 2},
        {"id": "direct", "proxy": "", "priority": 10},
    ]
    original = copy.deepcopy(existing)
    specs = [
        ProxySpec("new1.example", 8080, "u1", "p1"),
        ProxySpec("new2.example", 8080, "u2", "p2"),
        ProxySpec("new3.example", 8080, "u3", "p3"),
    ]
    routes, added = add_proxies_to_routes(existing, specs)
    assert added == 3
    assert existing == original  # entrée non mutée
    assert routes[:4] == existing  # routes existantes copiées à l'identique, même ordre
    assert routes[0] is not existing[0]
    assert routes[1]["extra"] is not existing[1]["extra"]
    assert [r["id"] for r in routes] == [
        "isp-1",
        "route-custom",
        "isp-3",
        "direct",
        "isp-2",
        "isp-4",
        "isp-5",
    ]
    assert routes[4] == {
        "id": "isp-2",
        "proxy": "http://u1:p1@new1.example:8080",
        "priority": 1,
        "dedicated": True,
    }
    # la route directe existante reste à sa place, aucune autre ajoutée
    assert sum(1 for r in routes if r["proxy"] == "") == 1


def test_add_proxies_skips_duplicates_normalized():
    existing = [
        {"id": "isp-1", "proxy": "http://u1:p1@h1.example:8080/"},
        {"id": "isp-2", "proxy": "u2:p2@h2.example:8080"},
        {"id": "isp-3", "proxy": "http://u%40x:p%3Ass@h3.example:8080"},
        {"id": "direct", "proxy": ""},
    ]
    specs = [
        ProxySpec("h1.example", 8080, "u1", "p1"),
        ProxySpec("h2.example", 8080, "u2", "p2"),
        ProxySpec("h3.example", 8080, "u@x", "p:ss"),
        ProxySpec("h4.example", 8080, "u4", "p4"),
        ProxySpec("h4.example", 8080, "u4", "p4"),  # doublon dans specs
    ]
    routes, added = add_proxies_to_routes(existing, specs)
    assert added == 1
    new_routes = [r for r in routes if r["id"] not in {"isp-1", "isp-2", "isp-3", "direct"}]
    assert len(new_routes) == 1
    assert new_routes[0]["id"] == "isp-4"
    assert new_routes[0]["proxy"] == "http://u4:p4@h4.example:8080"


def test_add_proxies_default_http_scheme_matches_existing_without_scheme():
    existing = [{"id": "a", "proxy": "h.example:8080"}]
    routes, added = add_proxies_to_routes(
        existing, [ProxySpec("h.example", 8080, scheme="http")]
    )
    assert added == 0
    assert routes[0] == existing[0]
    assert routes[-1] == {"id": "direct", "proxy": "", "priority": 10}


def test_add_proxies_preserves_existing_direct_untouched():
    existing = [{"id": "direct", "proxy": "", "priority": 99, "note": "keep"}]
    routes, added = add_proxies_to_routes(existing, [ProxySpec("h.example", 8080)])
    assert added == 1
    assert routes[0] == {"id": "direct", "proxy": "", "priority": 99, "note": "keep"}
    assert sum(1 for r in routes if r.get("proxy") == "") == 1
    assert routes[1]["id"] == "isp-1"
    assert len(routes) == 2


def test_add_proxies_converts_existing_string_routes_semantically():
    existing = ["http://u:p@h1.example:8080", {"id": "named", "proxy": "h2.example:8080"}]
    routes, added = add_proxies_to_routes(existing, [ProxySpec("h3.example", 8080)])
    assert added == 1
    assert routes[0] == {"id": "route-1", "proxy": "http://u:p@h1.example:8080"}
    assert routes[1] == {"id": "named", "proxy": "h2.example:8080"}
    assert routes[2]["id"] == "isp-1"
    assert routes[3] == {"id": "direct", "proxy": "", "priority": 10}


def test_add_proxies_no_specs_no_existing_has_no_direct():
    assert add_proxies_to_routes(None, []) == ([], 0)
    assert add_proxies_to_routes([], []) == ([], 0)


def test_add_proxies_no_specs_only_direct_preserved():
    existing = [{"id": "direct", "proxy": "", "priority": 10}]
    routes, added = add_proxies_to_routes(existing, [])
    assert added == 0
    assert routes == existing
    assert routes is not existing


def test_add_proxies_existing_external_without_direct_gets_direct_when_duplicate():
    existing = [{"id": "isp-1", "proxy": "http://u:p@h.example:8080"}]
    routes, added = add_proxies_to_routes(
        existing, [ProxySpec("h.example", 8080, "u", "p")]
    )
    assert added == 0
    assert routes[0] == existing[0]
    assert routes[1] == {"id": "direct", "proxy": "", "priority": 10}


def test_add_proxies_preserves_session_placeholder_unencoded():
    existing = [{"id": "direct", "proxy": ""}]
    spec = ProxySpec("gateway.example", 8080, "user-session-{session}", "pw")
    routes, added = add_proxies_to_routes(existing, [spec])
    assert added == 1
    assert routes[1]["proxy"] == "http://user-session-{session}:pw@gateway.example:8080"
    assert "{" in routes[1]["proxy"] and "%7B" not in routes[1]["proxy"]


def test_add_proxies_does_not_expose_password_in_summary_or_mask():
    secret = "VerySecretPw123"
    routes, added = add_proxies_to_routes(
        None, [ProxySpec("h.example", 8080, "alice", secret)]
    )
    assert added == 1
    assert routes[0]["proxy"].endswith(f":{secret}@h.example:8080")
    summary = external_route_summary(routes)
    assert secret not in summary
    assert summary == "1 IP externe (isp-1)"
    assert secret not in mask_proxy(routes[0]["proxy"])


# ---------------------------------------------------------------------------
# remove_external_route
# ---------------------------------------------------------------------------


def test_remove_external_route_removes_matching_and_preserves_others():
    existing = [
        {"id": "isp-1", "proxy": "http://u1:p1@h1:1", "priority": 1, "dedicated": True},
        {"id": "isp-2", "proxy": "http://u2:p2@h2:2", "priority": 2},
        {"id": "direct", "proxy": "", "priority": 10},
    ]
    original = copy.deepcopy(existing)
    routes, removed = remove_external_route(existing, "isp-1")
    assert removed is True
    assert existing == original
    assert routes == existing[1:]
    assert routes is not existing


def test_remove_external_route_never_removes_direct():
    existing = [
        {"id": "direct", "proxy": "", "priority": 10},
        {"id": "isp-1", "proxy": "http://u:p@h:1"},
    ]
    routes, removed = remove_external_route(existing, "direct")
    assert removed is False
    assert routes == existing
    assert routes is not existing


def test_remove_external_route_proxy_less_with_other_id_not_removed():
    existing = [
        {"id": "fallback-custom", "proxy": "", "priority": 10},
        {"id": "other", "proxy": None},
        {"id": "isp-1", "proxy": "http://u:p@h:1"},
    ]
    routes, removed = remove_external_route(existing, "fallback-custom")
    assert removed is False
    assert routes == existing
    routes2, removed2 = remove_external_route(existing, "other")
    assert removed2 is False
    assert routes2 == existing


def test_remove_external_route_missing_id_or_none():
    existing = [{"id": "isp-1", "proxy": "http://u:p@h:1"}]
    routes, removed = remove_external_route(existing, "nope")
    assert removed is False
    assert routes == existing
    assert remove_external_route(None, "isp-1") == ([], False)
    assert remove_external_route(existing, "") == (existing, False)


def test_remove_external_route_never_removes_dict_id_direct_even_with_proxy():
    existing = [
        {"id": "direct", "proxy": "http://u:p@h:1"},
        {"id": "isp-1", "proxy": "http://u:p@h:2"},
    ]
    routes, removed = remove_external_route(existing, "direct")
    assert removed is False
    assert routes == existing


def test_remove_external_route_string_route_by_effective_id():
    existing = [
        {"id": "isp-1", "proxy": "http://u:p@h:1"},
        "http://u2:p2@h2:2",
        {"id": "direct", "proxy": ""},
    ]
    routes, removed = remove_external_route(existing, "route-2")
    assert removed is True
    assert routes == [
        {"id": "isp-1", "proxy": "http://u:p@h:1"},
        {"id": "direct", "proxy": ""},
    ]


def test_remove_external_route_effective_duplicate_ids():
    existing = [
        {"id": "dup", "proxy": "http://u1:p1@h1:1"},
        {"id": "dup", "proxy": "http://u2:p2@h2:2"},
    ]
    routes, removed = remove_external_route(existing, "dup-2")
    assert removed is True
    assert routes == [existing[0]]


# ---------------------------------------------------------------------------
# external_route_summary
# ---------------------------------------------------------------------------


def test_summary_none_and_direct_only():
    assert external_route_summary(None) == "Aucune IP externe (connexion directe)"
    assert external_route_summary([]) == "Aucune IP externe (connexion directe)"
    assert external_route_summary(
        [{"id": "direct", "proxy": ""}, {"id": "x", "proxy": None}, "  "]
    ) == "Aucune IP externe (connexion directe)"


def test_summary_three_external_routes_exact_format():
    routes = [
        {"id": "isp-1", "proxy": "http://u1:secret1@h1:1"},
        {"id": "isp-2", "proxy": "http://u2:secret2@h2:2"},
        {"id": "isp-3", "proxy": "http://u3:secret3@h3:3"},
        {"id": "direct", "proxy": ""},
    ]
    summary = external_route_summary(routes)
    assert summary == "3 IP externes (isp-1, isp-2, isp-3)"
    for secret in ("secret1", "secret2", "secret3", "http://"):
        assert secret not in summary


def test_summary_singular_and_missing_ids_and_strings():
    routes = [
        "host:8080",
        {"proxy": "http://u:p@h2:8080"},
        {"id": "custom", "proxy": "http://u:p@h3:8080"},
    ]
    summary = external_route_summary(routes)
    assert summary == "3 IP externes (route-1, route-2, custom)"
    assert external_route_summary(["http://u:secret@h:1"]) == "1 IP externe (route-1)"


# ---------------------------------------------------------------------------
# merge_routes_into_config
# ---------------------------------------------------------------------------


def test_merge_routes_enables_multi_ip_and_leaves_other_keys_alone():
    config = {"onboarding_completed": False, "multi_ip_enabled": False, "other": 42}
    routes = [
        {"id": "isp-1", "proxy": "http://u:p@h1:1", "priority": 1, "dedicated": True},
        {"id": "direct", "proxy": "", "priority": 10},
    ]
    merge_routes_into_config(config, routes)
    assert config["egress_routes"] == routes
    assert config["multi_ip_enabled"] is True
    assert config["onboarding_completed"] is False
    assert config["other"] == 42
    assert set(config) == {"onboarding_completed", "multi_ip_enabled", "other", "egress_routes"}


def test_merge_routes_adds_direct_fallback_for_external_routes():
    config = {"multi_ip_enabled": False}
    routes = ["http://u:p@h1:1"]
    merge_routes_into_config(config, routes)
    assert config["egress_routes"] == [
        "http://u:p@h1:1",
        {"id": "direct", "proxy": "", "priority": 10},
    ]
    assert config["multi_ip_enabled"] is True
    assert routes == ["http://u:p@h1:1"]  # entrée non mutée


def test_merge_routes_without_external_disables_multi_ip():
    config = {"multi_ip_enabled": True, "egress_routes": ["old"]}
    merge_routes_into_config(config, [{"id": "direct", "proxy": "", "priority": 10}])
    assert config["egress_routes"] == [{"id": "direct", "proxy": "", "priority": 10}]
    assert config["multi_ip_enabled"] is False

    config2 = {"multi_ip_enabled": True}
    merge_routes_into_config(config2, [])
    assert config2["egress_routes"] == []
    assert config2["multi_ip_enabled"] is False


def test_merge_routes_copies_routes_list_to_avoid_aliasing():
    config = {}
    routes = [{"id": "direct", "proxy": ""}]
    merge_routes_into_config(config, routes)
    routes.append({"id": "isp-1", "proxy": "http://u:p@h:1"})
    assert config["egress_routes"] == [{"id": "direct", "proxy": ""}]
    assert config["multi_ip_enabled"] is False


def test_merge_routes_with_empty_config_then_onboarding_completed_needed():
    config: dict = {}
    assert needs_onboarding(config) is True
    merge_routes_into_config(config, [])
    assert needs_onboarding(config) is True
    merge_routes_into_config(
        config, [{"id": "isp-1", "proxy": "http://u:p@h:1"}]
    )
    assert config["egress_routes"][-1] == {"id": "direct", "proxy": "", "priority": 10}
    assert needs_onboarding(config) is False


# ---------------------------------------------------------------------------
# Aide / exemples
# ---------------------------------------------------------------------------


def test_format_examples_lines_french_help_mentions_formats_and_http_only():
    text = format_examples_lines()
    assert text == PROXY_FORMAT_EXAMPLES
    assert "HTTP/HTTPS" in text
    assert "SOCKS non supporté" in text
    assert "http://utilisateur:motdepasse@hote:port" in text
    assert "hote:port:utilisateur:motdepasse" in text
    assert "hote:port" in text
    assert "hote:port@utilisateur:motdepasse" in text
    assert "utilisateur:motdepasse@hote:port" in text
    assert "IPv6" in text
