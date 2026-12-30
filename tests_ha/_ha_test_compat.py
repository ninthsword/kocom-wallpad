"""Expose shared test helpers from the official or legacy Home Assistant plugin."""

# Each compatibility environment installs exactly one of these plugins.
# pyright: reportMissingImports=false

try:
    from pytest_homeassistant import common
except ImportError:
    # Only local legacy environments still use this plugin.
    from pytest_homeassistant_custom_component import common

MockConfigEntry = common.MockConfigEntry
MockUser = common.MockUser
mock_restore_cache_with_extra_data = common.mock_restore_cache_with_extra_data

__all__ = ["MockConfigEntry", "MockUser", "mock_restore_cache_with_extra_data"]
