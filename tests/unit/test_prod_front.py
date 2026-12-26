"""Production's front: where the prod edge finds it, whom it believes, and where it sends requests.

The suite runs no nginx, so these read the files a deploy ships. A wrong line in them is a 502 on the
site's name, or a caller who picks the address the sign-in throttle sees.
"""

import re
from pathlib import Path

REPO = Path(__file__).parents[2]
CONF = REPO / "deploy" / "nginx-prod.conf"
# What each server block listens on, the names it takes, and the app it sends them to.
ROUTES = {
    ("443 ssl", r"~^luxupt-bb\."): "http://172.28.48.11:11001",
    ("443 ssl", r"~^luxupt-(?!bb\.)[a-z0-9]+\."): "http://172.28.48.12:11000",
}
CATCH_ALL = ("443 ssl default_server", "_")


def _service(name: str) -> str:
    """One service's lines of compose.yml, comments left out."""
    text = (REPO / "compose.yml").read_text()
    found = re.search(rf"^  {name}:\n(.*?)(?=^  \S|^\S)", text, re.M | re.S)
    assert found, f"compose.yml has no service {name}"
    return re.sub(r"^\s*#.*\n", "", found.group(1), flags=re.M)


def _conf() -> str:
    return re.sub(r"#.*", "", CONF.read_text())


def _values(directive: str, block: str) -> list[str]:
    """Every value a directive is given, in order, its spaces collapsed."""
    found = re.findall(rf"(?<![^;{{}}\s]){directive}\s+([^;]+);", block)
    return [" ".join(value.split()) for value in found]


def _servers() -> dict[tuple[str, str], str]:
    blocks = re.findall(r"^    server \{\n(.*?)^    \}", _conf(), re.M | re.S)
    named = {(_values("listen", b)[0], _values("server_name", b)[0]): b for b in blocks}
    assert len(named) == len(blocks)
    return named


def test_the_prod_front_has_the_dev_fronts_number_on_the_edge() -> None:
    prod = re.search(r"prod-edge:\s+ipv4_address: 172\.30\.1\.(\d+)", _service("nginx"))
    dev = re.search(
        r"dev-edge:\s+ipv4_address: 172\.30\.0\.(\d+)", _service("nginx-dev")
    )

    assert prod
    assert dev
    assert prod.group(1) == dev.group(1)


def test_the_app_believes_the_address_the_front_has() -> None:
    front = re.search(r"\bapp:\s+ipv4_address: (\S+)", _service("nginx"))
    believed = re.search(r'FORWARDED_ALLOW_IPS: "([^"]+)"', _service("luxupt"))

    assert front
    assert believed
    assert front.group(1) == believed.group(1)


def test_the_prod_front_runs_the_committed_config() -> None:
    assert re.search(
        r"source: \./deploy/nginx-prod\.conf\n\s+target: /etc/nginx/nginx\.conf\n",
        _service("nginx"),
    )
    assert re.search(
        r"^PROD_FILES\s*:=.*\bdeploy/nginx-prod\.conf\b",
        (REPO / "Makefile").read_text(),
        re.M,
    )


def test_each_name_reaches_its_own_app() -> None:
    servers = _servers()

    assert set(servers) == {*ROUTES, CATCH_ALL}
    assert {
        key: ", ".join(_values("proxy_pass", block))
        for key, block in servers.items()
        if key != CATCH_ALL
    } == ROUTES
    assert _values("return", servers[CATCH_ALL]) == ["444"]
    # nginx takes the first pattern that matches, and this one matches every other site's name too
    assert list(servers)[-1] == ("443 ssl", r"~^luxupt-(?!bb\.)[a-z0-9]+\.")


def test_production_publishes_no_port_on_its_host() -> None:
    """The edge on prod-edge is the only way in: every request to a site comes by its name."""
    compose = re.sub(r"(^|\s)#.*", "", (REPO / "compose.yml").read_text())

    # any service, any spelling, and nothing brought in from another service or file
    assert re.findall(r"\b(?:ports|network_mode|extends|include)\b", compose) == []


def test_the_front_listens_on_443_alone() -> None:
    sites = ["443 ssl"] * len(ROUTES)
    assert sorted(_values("listen", _conf())) == [*sites, "443 ssl default_server"]
    assert _values("include", _conf()) == ["/etc/nginx/mime.types"]


def test_only_the_edge_names_the_client() -> None:
    edge = [b for key, b in _servers().items() if key[0] == "443 ssl"]

    for block in edge:
        assert _values("set_real_ip_from", block) == ["172.30.1.2"]
        assert _values("real_ip_header", block) == ["X-Forwarded-For"]
    # nowhere else, the http level included
    assert _conf().count("set_real_ip_from") == len(edge)
    assert _conf().count("real_ip_header") == len(edge)
    assert "real_ip_recursive" not in _conf()


def test_on_443_no_one_but_the_edge_is_served() -> None:
    assert re.search(
        r"map \$realip_remote_addr \$from_edge \{\s+172\.30\.1\.2 1;\s+default\s+0;\s+\}",
        _conf(),
    )
    for key, block in _servers().items():
        guarded = re.search(r"if \(\$from_edge = 0\) \{\s+return 444;\s+\}", block)
        assert bool(guarded) == (key[0] == "443 ssl")


def test_every_app_is_told_the_client_and_nothing_a_caller_chose() -> None:
    for key, block in _servers().items():
        if key == CATCH_ALL:
            continue
        port = key[0].split()[0]
        assert sorted(_values("proxy_set_header", block)) == [
            "Host $host",
            "X-Forwarded-For $remote_addr",
            "X-Forwarded-Host $host",
            f"X-Forwarded-Port {port}",
            "X-Forwarded-Proto https",
            "X-Real-IP $remote_addr",
        ]
    # and nothing at the http level, which a server block's own list would hide
    assert _conf().count("proxy_set_header") == 6 * len(ROUTES)


def test_the_front_waits_as_long_as_the_edge_and_keeps_no_copy() -> None:
    for directive in ("proxy_send_timeout", "proxy_read_timeout", "send_timeout"):
        assert _values(directive, _conf()) == ["300s"]
    assert _values("proxy_max_temp_file_size", _conf()) == ["0"]


def test_the_security_headers_are_left_to_the_app() -> None:
    assert "add_header" not in _conf()


def test_the_example_settings_name_the_port_each_address_is_reached_on() -> None:
    example = (REPO / ".env.example").read_text()

    for upstream in set(ROUTES.values()):
        address, port = upstream.removeprefix("http://").split(":")
        assert re.search(
            rf"APP_FRONT_ADDRESS={re.escape(address)}\b.*WEB_PORT={port}\b", example
        )
