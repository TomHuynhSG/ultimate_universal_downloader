"""Extract public aShemaleTube video pages."""

from backend.plugins import player_config


class AShemaleTubeExtractor(player_config.PlayerConfigExtractor):
    DOMAIN = "ashemaletube.com"
    SITE_NAME = "aShemaleTube"
    HOMEPAGE_HOST = f"www.{DOMAIN}"
    URLS = [f"{DOMAIN}/videos/"]
