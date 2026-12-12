# /// script
# requires-python = ">=3.12"
# dependencies = ["qrcode[pil]>=8.0"]
# ///
"""Write a QR code for the deployed app's URL, for the showcase poster and slides.

    uv run deploy/make_qr.py https://34-1-2-3.sslip.io                 # writes docs/ms5/qr.png
    uv run deploy/make_qr.py https://34-1-2-3.sslip.io --out poster.png

uv reads the dependency list above and installs qrcode in a throwaway environment, so this
needs no project of its own. The URL must be https (Google sign-in only works over https).
"""

import argparse
import sys
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_OUT = Path(__file__).resolve().parent.parent / "docs" / "ms5" / "qr.png"


def check_url(url: str) -> str:
    """The URL to encode, or ValueError if it isn't a plain https address."""
    parts = urlparse(url.strip())
    if parts.scheme != "https" or not parts.netloc:
        raise ValueError(f"expected an https:// URL, got {url!r}")
    return url.strip()


def make_qr(url: str, out: Path) -> Path:
    import qrcode
    from qrcode.constants import ERROR_CORRECT_M

    # Medium error correction still scans when a corner is covered or printed small.
    qr = qrcode.QRCode(error_correction=ERROR_CORRECT_M, box_size=12, border=4)
    qr.add_data(url)
    qr.make(fit=True)
    out.parent.mkdir(parents=True, exist_ok=True)
    qr.make_image(fill_color="black", back_color="white").save(out)
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("url", help="the app's public https URL")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help=f"PNG to write (default {DEFAULT_OUT.name})")
    args = parser.parse_args(argv)
    try:
        url = check_url(args.url)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    print(f"wrote {make_qr(url, args.out)} for {url}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
