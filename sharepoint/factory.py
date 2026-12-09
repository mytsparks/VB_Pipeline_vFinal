from sharepoint.client import SharePointClient


def get_sharepoint_client(config):
    """The SharePoint client, or None when the Graph settings are not filled in."""
    if not config.sharepoint.configured:
        return None
    return SharePointClient(config.sharepoint)
