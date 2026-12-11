"""Generate a self-signed TLS certificate so WebXR (Meta Quest 3) works over your LAN.

WebXR immersive sessions require a secure context. On the headset open https://<your-pc-ip>:8770,
accept the certificate warning once, then press "Enter VR".

    uv run python scripts/gen_cert.py                 # SANs: localhost, 127.0.0.1 + every local IPv4
    uv run python scripts/gen_cert.py --ip 192.168.1.50 --host nyx.lan
Then set in .env:
    NYX_SSL_CERTFILE=certs/neuronyx.pem
    NYX_SSL_KEYFILE=certs/neuronyx-key.pem
"""

from __future__ import annotations

import argparse
import datetime as dt
import ipaddress
import socket
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

ROOT = Path(__file__).resolve().parent.parent


def local_ips() -> set[str]:
    ips = {"127.0.0.1"}
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except socket.gaierror:
        pass
    return ips


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ip", action="append", default=[])
    parser.add_argument("--host", action="append", default=[])
    parser.add_argument("--days", type=int, default=825)
    args = parser.parse_args()

    key = ec.generate_private_key(ec.SECP256R1())
    hosts = ["localhost", socket.gethostname(), *args.host]
    ips = sorted(local_ips() | set(args.ip))
    san = [x509.DNSName(h) for h in dict.fromkeys(hosts)] + [x509.IPAddress(ipaddress.ip_address(ip)) for ip in ips]
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "NEURONYX local"), x509.NameAttribute(NameOID.ORGANIZATION_NAME, "NEURONYX")])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=args.days))
        .add_extension(x509.SubjectAlternativeName(san), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(key, hashes.SHA256())
    )
    out = ROOT / "certs"
    out.mkdir(exist_ok=True)
    (out / "neuronyx.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (out / "neuronyx-key.pem").write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    print(f"wrote certs/neuronyx.pem and certs/neuronyx-key.pem for: {', '.join(hosts + ips)}")


if __name__ == "__main__":
    main()
