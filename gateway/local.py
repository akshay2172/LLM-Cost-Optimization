"""Interactive, loopback-only launcher with a fresh gateway token each run."""

import argparse
import os
import secrets
from getpass import getpass
from pathlib import Path

import uvicorn

from costs.capture import Accounting

from .api import create_app
from .contracts import Principal
from .limits import Limits
from .optimization import Options
from .providers import DEMO, from_environment


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--openrouter", action="store_true", help="Enable the OpenRouter alias")
    parser.add_argument("--model", help="OpenRouter model ID")
    parser.add_argument(
        "--admin",
        action="store_true",
        help="Enable local tenant reporting, keys and sandbox controls",
    )
    args = parser.parse_args()
    if args.model and not args.openrouter:
        parser.error("--model requires --openrouter")
    if not (Path(__file__).resolve().parents[1] / "frontend/dist/index.html").is_file():
        parser.error("Run npm --prefix frontend ci and npm --prefix frontend run build first.")
    deployments = {"demo": DEMO}
    if args.openrouter:
        if not os.getenv("OPENROUTER_API_KEY"):
            os.environ["OPENROUTER_API_KEY"] = getpass("OpenRouter API key (hidden): ").strip()
        os.environ["GATEWAY_OPENROUTER_MODEL"] = (
            args.model
            or os.getenv("GATEWAY_OPENROUTER_MODEL")
            or "nvidia/nemotron-3-ultra-550b-a55b:free"
        )
        deployments["openrouter"] = from_environment()["openrouter"]
        print("OpenRouter model", deployments["openrouter"].model)
    token = secrets.token_urlsafe(32)
    user = Principal(tenant="local", app="console", subject="student", authz_epoch=1)
    app = create_app(
        {token: user},
        deployments,
        admin_key=token if args.admin else None,
        optimization=Options.configured(deployments),
        accounting=Accounting.configured(),
        limits=Limits.configured(),
    )
    print("Open http://127.0.0.1:8000/ and paste the temporary gateway token below.", flush=True)
    print(token, flush=True)
    uvicorn.run(app, host="127.0.0.1", port=8000, access_log=False)


if __name__ == "__main__":
    main()
