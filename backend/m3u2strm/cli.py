import argparse
import json
from pathlib import Path

import uvicorn

from .api import create_app
from .catalog import Catalog
from .config import Settings
from .importer import import_v1
from .migration import backup, compare, restore


def main():
    parser = argparse.ArgumentParser(prog="m3u2strm")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="v2 sunucusunu başlat")
    importer = commands.add_parser("import-v1", help="1.x seçimlerini önizle veya içe aktar")
    importer.add_argument("--filters", type=Path, required=True)
    importer.add_argument("--library", type=Path, required=True)
    importer.add_argument("--mapping", type=Path)
    importer.add_argument("--apply", action="store_true")

    for name in ("compare", "backup", "restore"):
        command = commands.add_parser(name)
        if name != "restore":
            command.add_argument("--staging", type=Path, required=True)
        command.add_argument("--current", type=Path, required=True)
        if name != "compare":
            command.add_argument("--backup-dir", type=Path, required=True)

    args = parser.parse_args()
    settings = Settings.from_env()
    try:
        if args.command == "serve":
            uvicorn.run(create_app(settings), host=settings.host, port=settings.port, access_log=False)
            return
        if args.command == "import-v1":
            catalog = Catalog(settings.config_dir / "catalog.db", settings)
            result = import_v1(catalog, args.filters, args.library, args.mapping, args.apply)
        elif args.command == "compare":
            result = compare(args.staging.resolve(strict=True), args.current.resolve(strict=True))
        elif args.command == "backup":
            result = backup(args.staging.resolve(strict=True), args.current.resolve(strict=True), args.backup_dir)
        else:
            result = restore(args.backup_dir.resolve(strict=True), args.current.resolve(strict=True))
    except (OSError, ValueError) as error:
        parser.exit(2, f"{error}\n")
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
