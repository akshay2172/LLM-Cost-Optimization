import os
import secrets

import uvicorn
from pydantic import TypeAdapter, ValidationError

from costs.capture import Accounting

from .api import create_app
from .contracts import Principal
from .limits import Limits
from .providers import DEMO, from_environment


def main():
    config = os.getenv("GATEWAY_KEYS_JSON")
    if config is None:
        token = secrets.token_urlsafe(32)
        keys = {token: Principal(tenant="local", app="demo", subject="student", authz_epoch=1)}
        deployments = {"demo": DEMO}
        print(
            "Local demo only. Paste this temporary token into /docs > Authorize:",
            flush=True,
        )
        print(token, flush=True)
    else:
        try:
            keys = TypeAdapter(dict[str, Principal]).validate_json(config)
        except ValidationError:
            raise SystemExit("Invalid GATEWAY_KEYS_JSON. See README.md.") from None
        deployments = from_environment()
    uvicorn.run(
        create_app(
            keys, deployments, accounting=Accounting.configured(), limits=Limits.configured()
        ),
        host="127.0.0.1",
        port=8000,
        access_log=False,
    )


if __name__ == "__main__":
    main()
