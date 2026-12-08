"""VRM activity checks for update handling."""


def busy_reason(window) -> str | None:
    if getattr(window, "_worker", None) is not None:
        return "VRM logging or baseline is running"
    archive = getattr(window, "_archive_thread", None)
    if archive is not None and archive.is_alive():
        return "VRM archiving is running"
    return None
