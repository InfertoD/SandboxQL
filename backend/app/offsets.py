"""Text positions. Python, pglast and PostgreSQL count code points; the browser's editor counts
UTF-16 units, where characters outside the BMP (such as emoji) take two."""


def utf16_offset(text: str, index: int) -> int:
    """Convert a code-point index into `text` to a UTF-16 offset."""
    return len(text[:index].encode("utf-16-le", "surrogatepass")) // 2
