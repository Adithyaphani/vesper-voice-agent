"""CLI entrypoint for `python -m vesper.clients.popup`."""

import sys

from .app import main

if __name__ == "__main__":
    sys.exit(main())
