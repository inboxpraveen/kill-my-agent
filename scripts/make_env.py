"""Writes a .env with fresh secrets for a public server. It never overwrites one.

python3 scripts/make_env.py your-domain.example
"""

import os
import secrets
import sys
from pathlib import Path

if len(sys.argv) != 2:
    raise SystemExit(__doc__)
names = ["DB", "WORKER", "CHAOS", "PROVIDER", "REFEREE", "API"]
lines = [f"COMPOSE_FILE=compose.yaml{os.pathsep}compose.public.yaml"]
lines += [f"KMA_DOMAIN={sys.argv[1]}", f"KMA_OPERATOR_KEY={secrets.token_hex(24)}"]
lines += [f"KMA_{name}_PASSWORD={secrets.token_hex(24)}" for name in names]
lines += [f"KMA_PROVIDER_SECRET={secrets.token_hex(24)}"]
lines += ["", "# Fill these in to use a real model. Without them, a built-in stand-in answers."]
lines += ["KMA_MODEL_URL=", "KMA_MODEL_NAME=", "KMA_MODEL_KEY=", "KMA_DAILY_TOKENS=1000000", ""]
path = Path(__file__).parent.parent / ".env"
try:
    with path.open("x", encoding="utf-8", newline="\n") as file:
        path.chmod(0o600)
        file.write("\n".join(lines))
except FileExistsError:
    raise SystemExit(f"{path} already exists. Delete it yourself if you really want new secrets.") from None
print(f"Wrote {path}. Your operator key is in it.")
