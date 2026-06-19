"""AC2 equivalence test: MCP server path == direct Python call.

For a fixed ticker + date with vendor/network calls mocked at
``route_to_vendor`` (patched in the tool module where the name is bound),
the value returned by the MCP server's internal ``_call`` helper must equal
the value returned by a direct call to ``tool.func(**kwargs)`` — byte-for-byte,
no serialisation in between.

Two tools are exercised: ``get_indicators`` and ``get_fundamentals``.

Import note
-----------
The ``mcp`` SDK (``mcp.server.fastmcp``) is an optional extra
(``tradingagents[mcp]``) that may not be installed in the test environment.
We check via ``importlib.util.find_spec`` whether the real SDK is available.
If not, we insert minimal stubs into ``sys.modules`` before loading the server
module.  The stubs are installed unconditionally (they are no-ops that do not
interfere with real SDK behaviour) because the real SDK is detected by spec
lookup rather than by inspecting partial sys.modules state, which is fragile
under test-suite ordering.

The server module (``mcp_server/tradingagents_tools.py``) is loaded by file path under
a private name (``_tradingagents_tools_server``) to avoid any collision with the
``mcp`` package registered in sys.modules.
"""

from __future__ import annotations

import importlib
import importlib.util
import pathlib
import sys
import types
from unittest.mock import patch

import pytest

# ---------------------------------------------------------------------------
# Stub the mcp SDK when the real one is not installed
# ---------------------------------------------------------------------------


def _real_mcp_sdk_available() -> bool:
    """Return True only when the real mcp SDK (mcp.server.fastmcp) is present.

    ``find_spec`` raises ``ModuleNotFoundError`` when ``mcp`` resolves to the
    local ``mcp/`` namespace package (no ``__init__.py``) but ``mcp.server``
    does not exist under it.  We treat any exception as "not installed".
    """
    try:
        return importlib.util.find_spec("mcp.server.fastmcp") is not None
    except (ModuleNotFoundError, ValueError):
        return False


def _install_mcp_sdk_stub_if_needed() -> None:
    """Ensure mcp.server.fastmcp is importable, installing a stub if needed.

    Safe to call multiple times; subsequent calls are no-ops once the stub
    (or the real SDK) is registered in sys.modules.
    """
    if "mcp.server.fastmcp" in sys.modules:
        # Already registered — real SDK or our stub from a prior call.
        return

    if _real_mcp_sdk_available():
        # Real SDK is importable — nothing to do; the import inside the server
        # module will load it normally.
        return

    # Real SDK not available; install minimal stubs so the @mcp.tool() decorator
    # and FastMCP(...) call in the server module succeed without side-effects.
    class _FastMCP:
        def __init__(self, *args, **kwargs):
            pass

        def tool(self, func=None, **_kwargs):
            # Supports both @mcp.tool and @mcp.tool()
            if func is not None:
                return func

            def _decorator(f):
                return f

            return _decorator

        def run(self, *args, **kwargs):
            pass

    mcp_pkg = sys.modules.setdefault("mcp", types.ModuleType("mcp"))
    mcp_server = sys.modules.setdefault("mcp.server", types.ModuleType("mcp.server"))
    mcp_fastmcp = types.ModuleType("mcp.server.fastmcp")
    mcp_fastmcp.FastMCP = _FastMCP
    sys.modules["mcp.server.fastmcp"] = mcp_fastmcp
    # Wire sub-module attributes so attribute access also works
    mcp_pkg.server = mcp_server
    mcp_server.fastmcp = mcp_fastmcp


_install_mcp_sdk_stub_if_needed()


# ---------------------------------------------------------------------------
# Load the server module by file path to avoid sys.modules name collision
# ---------------------------------------------------------------------------


def _load_server_module():
    """Return the ``mcp_server/tradingagents_tools`` module, loading it if needed.

    Using a private name (``_tradingagents_tools_server``) prevents any
    collision with the ``mcp`` package already in sys.modules.  The module is
    cached in sys.modules so repeated imports within the same process are free.
    """
    _private_name = "_tradingagents_tools_server"
    if _private_name in sys.modules:
        return sys.modules[_private_name]

    _server_path = pathlib.Path(__file__).parent.parent / "mcp_server" / "tradingagents_tools.py"
    spec = importlib.util.spec_from_file_location(_private_name, _server_path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_private_name] = mod
    spec.loader.exec_module(mod)
    return mod


_server_mod = _load_server_module()


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

TICKER = "AAPL"
CURR_DATE = "2024-01-15"
INDICATOR = "rsi"
LOOK_BACK = 30

FAKE_INDICATORS = "RSI(14): 62.3\nDate: 2024-01-15"
FAKE_FUNDAMENTALS = "P/E: 28.4\nMarket Cap: 3T"


# ---------------------------------------------------------------------------
# Mock helper
# ---------------------------------------------------------------------------


def _mock_route(method, *args, **kwargs):
    """Deterministic stub that replaces the live vendor call."""
    if method == "get_indicators":
        return FAKE_INDICATORS
    if method == "get_fundamentals":
        return FAKE_FUNDAMENTALS
    raise ValueError(f"unexpected method in test stub: {method}")


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_get_indicators_mcp_equals_direct():
    """MCP _call('get_indicators', ...) == get_indicators.func(...) with mock.

    Patch target is where ``route_to_vendor`` is *bound* (the tool module),
    not the definition site — per the standard unittest.mock rule.  Both the
    direct path and the MCP server path call the same bound name, so a single
    patch covers both sides of the comparison and keeps the assertion meaningful.
    """
    with patch(
        "tradingagents.agents.utils.technical_indicators_tools.route_to_vendor",
        side_effect=_mock_route,
    ):
        from tradingagents.agents.utils import agent_utils

        direct_result = agent_utils.get_indicators.func(
            symbol=TICKER,
            indicator=INDICATOR,
            curr_date=CURR_DATE,
            look_back_days=LOOK_BACK,
        )

        mcp_result = _server_mod._call(
            "get_indicators",
            symbol=TICKER,
            indicator=INDICATOR,
            curr_date=CURR_DATE,
            look_back_days=LOOK_BACK,
        )

    assert mcp_result == direct_result, (
        f"MCP result differs from direct result:\n"
        f"  mcp={mcp_result!r}\n  direct={direct_result!r}"
    )


@pytest.mark.unit
def test_get_fundamentals_mcp_equals_direct():
    """MCP _call('get_fundamentals', ...) == get_fundamentals.func(...) with mock."""
    with patch(
        "tradingagents.agents.utils.fundamental_data_tools.route_to_vendor",
        side_effect=_mock_route,
    ):
        from tradingagents.agents.utils import agent_utils

        direct_result = agent_utils.get_fundamentals.func(
            ticker=TICKER,
            curr_date=CURR_DATE,
        )

        mcp_result = _server_mod._call(
            "get_fundamentals",
            ticker=TICKER,
            curr_date=CURR_DATE,
        )

    assert mcp_result == direct_result, (
        f"MCP result differs from direct result:\n"
        f"  mcp={mcp_result!r}\n  direct={direct_result!r}"
    )
