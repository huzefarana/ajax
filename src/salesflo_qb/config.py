import json
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from .domain import DataError


@dataclass
class Config:
    origin: str
    list_method: str
    detail_method: str
    cookies: dict[str, str]
    headers: dict[str, str]
    timeout: tuple[float, float] = (10, 30)
    browser_cookies: list[dict] = field(default_factory=list)

    @classmethod
    def read(cls, path: Path, *, use_saved_session=True):
        path = Path(path)
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            origin = value.get("origin", "https://santex.salesflo.com").rstrip("/")
            url = urlsplit(origin)
            if url.scheme != "https" or not url.netloc or url.username or url.password or url.path or url.query or url.fragment:
                raise ValueError()
            methods = [value.get(k, "").upper() for k in ("list_method", "detail_method")]
            if any(m not in ("GET", "POST") for m in methods):
                raise ValueError()
            for key in ("cookies", "headers"):
                data = value.get(key, {})
                if not isinstance(data, dict) or any(not isinstance(k, str) or not isinstance(v, str) or "\r" in k + v or "\n" in k + v for k, v in data.items()):
                    raise ValueError()
            # Host override could send a session to the wrong virtual host.
            if any(k.casefold() == "host" for k in value.get("headers", {})):
                raise ValueError()
            config = cls(origin, *methods, value.get("cookies", {}), value.get("headers", {}))
            from .salesflo.session_store import load_session, session_path
            if use_saved_session and session_path(path).exists():
                config.browser_cookies = load_session(path, origin)
                config.cookies = {}
                config.headers = {k: v for k, v in config.headers.items() if k.casefold() not in ('cookie', 'authorization')}
            return config
        except (ValueError, TypeError, AttributeError) as exc:
            if isinstance(exc, DataError):
                raise
            raise DataError("Invalid local config: HTTPS origin, confirmed list/detail GET/POST methods and string cookies/headers required") from exc
