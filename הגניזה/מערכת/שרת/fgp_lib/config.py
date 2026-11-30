"""Endpoints, defaults and the site-type enum for the Friedberg portal."""

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

# The two sites share one WCF service; each is a host of its own.
SITES = {
    "genizah": {
        "host": "fgp.genizah.org",
        "site_type": 1,          # 'GenizahSite'
        "main_site_type": "GenizahSite",
    },
    "nachum": {
        "host": "nachumsite.genizah.org",
        "site_type": 2,          # 'NachumSite'
        "main_site_type": "NachumSite",
    },
}

SVC = "/WCFServices/AjaxWcfHelper.svc"
FRAMES = "/FgpFrames.aspx?mainSiteType=false&lang=eng"
FILEBYID = "/FunctionPages/filebyid.aspx"

# Metadata calls are slow (a few seconds is normal); image fetches answer in
# well under a second, so a long timeout there only buys stalled sockets on a
# keep-alive connection the server has quietly dropped.
DEFAULT_TIMEOUT = 120.0
IMAGE_TIMEOUT = 30.0

KEEPALIVE_MAX_REQUESTS = 200
KEEPALIVE_MAX_IDLE = 15.0

# Measured against fgp.genizah.org, 100-second windows, zero errors at every
# level: 2 workers 2.96 img/s, 4 -> 3.27, 8 -> 3.87, 12 -> 3.60, 16 -> 3.90.
# It plateaus at 8; past that the extra connections buy nothing against a
# public research server. (The sibling ktiv project measured the opposite
# shape against the NLI server, where anything above 4 got *slower* — so this
# number is per-server and must be re-measured, never inherited.)
DEFAULT_WORKERS = 8
DEFAULT_RATE = 20.0
DEFAULT_RETRIES = 5
