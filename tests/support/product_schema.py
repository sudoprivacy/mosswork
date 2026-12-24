"""Expected product schema after applying all bundled migrations."""

from octop.infra.db import migrate

SCHEMA_HEAD = max(version for version, _ in migrate._discover("sqlite"))
