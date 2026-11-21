"""Trusted entrypoint check, executed only inside the disposable tool sandbox."""

import importlib
import importlib.util
import json
from pathlib import Path
import sys


def main():
    for entry in json.loads(sys.argv[1]):
        relative, function = entry.rsplit(":", 1)
        path = Path("inventory") / relative
        parts = Path(relative).with_suffix("").parts
        if all(part.isidentifier() for part in parts):
            module = importlib.import_module(".".join(parts))
        else:
            name = "_validated_artifact_" + str(abs(hash(relative)))
            spec = importlib.util.spec_from_file_location(name, path)
            if spec is None or spec.loader is None:
                raise RuntimeError("Cannot load entrypoint " + entry)
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
        if not callable(getattr(module, function, None)):
            raise RuntimeError("Entrypoint is not callable: " + entry)


if __name__ == "__main__":
    main()
