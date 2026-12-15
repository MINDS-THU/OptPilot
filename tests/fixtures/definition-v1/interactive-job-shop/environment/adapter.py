"""Declared provider entrypoint: actual model plus the trusted private bootstrap."""
from model import JobShopModel
from optpilot._callback_adapter_host import main

raise SystemExit(main(JobShopModel()))
