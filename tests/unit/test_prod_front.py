"""Production's front: where the prod edge finds it, whom it believes, and where it sends requests.

The suite runs no nginx, so these read the files a deploy ships. A wrong line in them is a 502 on the
site's name, or a caller who picks the address the sign-in throttle sees.
"""

import re
from pathlib import Path

REPO = Path(__file__).parents[2]
CONF = REPO / "deploy" / "nginx-prod.conf"
EDGE = "172.30.1.2"


def _service(name: str) -> str:
    """One service's lines of compose.yml, comments left out."""
    text = (REPO / "compose.yml").read_text()
    found = re.search(rf"^  {name}:\n(.*?)(?=^  \S|^\S)", text, re.M | re.S)
    assert found, f"compose.yml has no service {name}"
    return re.sub(r"^\s*#.*\n", "", found.group(1), flags=re.M)


def _servers() -> list[str]:
    """Each `server` block of the production config, comments left out."""
    text = re.sub(r"#.*", "", CONF.read_text())
    return re.findall(r"^    server \{\n(.*?)^    \}", text, re.M | re.S)


def _edge_servers() -> list[str]:
    return [s for s in _servers() if "listen 443" in s and "proxy_pass" in s]


def test_the_prod_front_has_the_dev_fronts_number_on_the_edge() -> None:
    prod = re.search(
        r"prod-edge:\s+ipv4_address: 172\.30\.1\.(\d+)", _service("nginx")
    )
    dev = re.search(
        r"dev-edge:\s+ipv4_address: 172\.30\.0\.(\d+)", _service("nginx-dev")
    )

    assert prod
    assert dev
    assert prod.group(1) == dev.group(1)


def test_the_prod_front_runs_the_committed_config() -> None:
    assert "./deploy/nginx-prod.conf" in _service("nginx")
    assert re.search(
        r"^PROD_FILES\s*:=.*\bdeploy/nginx-prod\.conf\b",
        (REPO / "Makefile").read_text(),
        re.M,
    )


def test_only_the_edge_names_the_client() -> None:
    assert _edge_servers()
    for server in _servers():
        trusted = re.findall(r"set_real_ip_from ([^;]+);", server)
        assert trusted == ([EDGE] if server in _edge_servers() else [])
        assert "real_ip_recursive" not in server


def test_an_edge_server_answers_no_one_but_the_edge() -> None:
    for server in _edge_servers():
        assert re.search(r"if \(\$from_edge = 0\) \{\s+return 444;", server)


def test_every_app_is_reached_by_address_and_told_the_client() -> None:
    proxying = [s for s in _servers() if "proxy_pass" in s]

    assert len(proxying) == 4
    for server in proxying:
        assert re.search(r"proxy_pass http://172\.28\.48\.1[12]:1100[01];", server)
        assert "proxy_set_header X-Forwarded-For $remote_addr;" in server
        assert "proxy_set_header X-Real-IP $remote_addr;" in server
