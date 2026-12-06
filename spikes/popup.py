"""Compatibility shim — promoted to `src/vesper/clients/popup/` in Phase 2 Step 7."""

import sys

from vesper.clients.popup import main

if __name__ == "__main__":
    sys.exit(main())
