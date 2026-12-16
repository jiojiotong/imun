from .provider_base import CatalogProvider, ProviderNotConfigured
from .provider_netease import NeteaseCatalog
from .provider_qishui import QishuiCatalog
from .transport import UpstreamProviderError

PROVIDERS: dict[str, CatalogProvider] = {
    "netease": NeteaseCatalog(),
    "qishui": QishuiCatalog(),
}

__all__ = ["CatalogProvider", "ProviderNotConfigured", "UpstreamProviderError", "PROVIDERS"]
