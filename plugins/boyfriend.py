"""Extract public Boyfriend.tv video pages."""

from backend.plugins import player_config


class BoyfriendTVExtractor(player_config.PlayerConfigExtractor):
    DOMAIN = "boyfriend.tv"
    SITE_NAME = "Boyfriend.tv"
    HOMEPAGE_HOST = f"www.{DOMAIN}"
    URLS = [f"{DOMAIN}/videos/"]
    EXTRA_DOMAINS = ("boyfriendtv.com",)
