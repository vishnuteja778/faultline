"""The system under test: a small online shop made of fourteen HTTP services."""

# service -> services it calls, in order, while handling a request
DEPS: dict[str, list[str]] = {
    "gateway": ["catalog", "cart", "checkout"],  # picks one route per request
    "catalog": ["search", "pricing", "stock-db"],
    "cart": ["session-store", "pricing"],
    "checkout": ["cart", "inventory", "payment", "shipping"],
    "payment": ["fraud", "ledger"],
    "inventory": ["stock-db"],
    "shipping": ["rates"],
    "search": [],
    "pricing": [],
    "session-store": [],
    "stock-db": [],
    "fraud": [],
    "ledger": [],
    "rates": [],
}
SERVICES = list(DEPS)

# Typical time each service spends on its own work, in milliseconds
WORK_MS = {
    "gateway": 2, "catalog": 5, "cart": 4, "checkout": 6, "payment": 8, "inventory": 4,
    "shipping": 4, "search": 14, "pricing": 5, "session-store": 3, "stock-db": 7,
    "fraud": 18, "ledger": 9, "rates": 10,
}  # fmt: skip

ROUTE_WEIGHTS = {"catalog": 0.45, "cart": 0.2, "checkout": 0.35}


def callers(service: str) -> list[str]:
    return [s for s, deps in DEPS.items() if service in deps]
