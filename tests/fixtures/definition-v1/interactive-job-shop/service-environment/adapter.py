"""Actual callback provider with cancellation completed by the next model step."""

from service_model import ServiceJobShopModel
from optpilot._callback_adapter_host import main

raise SystemExit(main(ServiceJobShopModel()))
