from scripts.render_xray_config import build_config, parse_vless


URI = (
    "vless://11111111-1111-4111-8111-111111111111@proxy.example:443?"
    "encryption=none&flow=xtls-rprx-vision&fp=firefox&pbk=publickey123&"
    "security=reality&sid=464954b8&sni=auth.example&spx=%2F&type=tcp&"
    "support-x25519mlkem768=true#generic"
)


def test_parse_vless_reality_uri() -> None:
    parsed = parse_vless(URI)

    assert parsed["address"] == "proxy.example"
    assert parsed["port"] == 443
    assert parsed["id"] == "11111111-1111-4111-8111-111111111111"
    assert parsed["server_name"] == "auth.example"
    assert parsed["fingerprint"] == "firefox"
    assert parsed["public_key"] == "publickey123"
    assert parsed["short_id"] == "464954b8"
    assert parsed["spider_x"] == "/"


def test_build_config_routes_proxy_traffic_to_vless() -> None:
    config = build_config(
        parse_vless(URI), proxy_user="local-user", proxy_password="local-pass"
    )

    inbound = config["inbounds"][0]
    assert inbound["protocol"] == "http"
    assert inbound["port"] == 10809
    assert inbound["settings"]["accounts"] == [
        {"user": "local-user", "pass": "local-pass"}
    ]
    assert config["routing"]["rules"][0]["outboundTag"] == "vless_reality"
    assert config["outbounds"][0]["streamSettings"]["security"] == "reality"


def test_parse_vless_rejects_non_reality_or_non_tcp() -> None:
    try:
        parse_vless(URI.replace("security=reality", "security=tls"))
    except ValueError as exc:
        assert "Reality" in str(exc)
    else:
        raise AssertionError("non-Reality URI was accepted")

    try:
        parse_vless(URI.replace("type=tcp", "type=ws"))
    except ValueError as exc:
        assert "TCP" in str(exc)
    else:
        raise AssertionError("non-TCP URI was accepted")
