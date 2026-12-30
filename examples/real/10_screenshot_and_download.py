"""Save a screenshot of a running domain, or download a storage volume.

Both are read-only streams: the daemon sends the bytes and the client writes them
to a new file in the current directory.

    python examples/real/10_screenshot_and_download.py screenshot vm shot.png
    python examples/real/10_screenshot_and_download.py download POOL VOLUME out.img
"""

import argparse
import re
import shutil
import sys
from pathlib import Path

from common import run

from libvirtpy.client import LibvirtClient


def screenshot(client: LibvirtClient, domain: str, target: Path) -> None:
    """Save a screenshot of a running domain.

    :param client: an open client.
    :param domain: the domain name; it must be running.
    :param target: the file to write.
    """
    with client.take_domain_screenshot(domain) as image, target.open("xb") as output:
        shutil.copyfileobj(image, output)
    print(f"saved the screen of {domain} ({image.reply}) to {target}")


def download(client: LibvirtClient, pool: str, volume: str, target: Path) -> None:
    """Copy a storage volume to a file.

    :param client: an open client.
    :param pool: the storage pool name.
    :param volume: the volume name.
    :param target: the file to write.
    """
    with client.download_pool_volume(pool, volume) as source, target.open("xb") as out:
        shutil.copyfileobj(source, out)
        size = out.tell()
    print(f"saved {pool}/{volume} to {target} ({size} bytes)")


def main() -> int:
    """Run the example.

    :returns: the exit status.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--uri", default="qemu:///system", help="libvirt URI")
    commands = parser.add_subparsers(dest="command", required=True)

    shot = commands.add_parser("screenshot", help="screenshot of a running domain")
    shot.add_argument("domain")
    shot.add_argument("target", type=_output_path)
    copy = commands.add_parser("download", help="copy a volume to a file")
    copy.add_argument("pool")
    copy.add_argument("volume")
    copy.add_argument("target", type=_output_path)
    arguments = parser.parse_args()

    def work() -> None:
        with LibvirtClient.open(arguments.uri, read_only=True) as client:
            if arguments.command == "screenshot":
                screenshot(client, arguments.domain, arguments.target)
            else:
                download(client, arguments.pool, arguments.volume, arguments.target)

    try:
        return run(work)
    except OSError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


def _output_path(filename: str) -> Path:
    """Validate a single output filename before connecting to libvirt.

    :param filename: the requested filename.
    :raises argparse.ArgumentTypeError: if the name is unsafe or unsupported.
    :return: the output path in the current directory.
    """
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,254}", filename):
        raise argparse.ArgumentTypeError(
            "use a filename in the current directory with letters, digits, "
            "underscores, dots or hyphens, starting with a letter, digit or underscore"
        )

    return Path.cwd() / filename


if __name__ == "__main__":
    sys.exit(main())
