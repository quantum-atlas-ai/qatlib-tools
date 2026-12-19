"""GitHub and Gitea repository identity shared by project and forge tools."""
from dataclasses import dataclass
import re
import subprocess
from urllib.parse import unquote, urlsplit


class RepoError(ValueError):
    """An incomplete API observation must not be reported as success."""


def _origin(url):
    p = urlsplit(url)
    return p.scheme, p.hostname, p.port or (443 if p.scheme == "https" else 80)


def _safe_url(url):
    p = urlsplit(url)
    if (not p.hostname or p.username or p.password or p.fragment
            or p.scheme != "https" and not (p.scheme == "http" and p.hostname in {"localhost", "127.0.0.1", "::1"})
            or any(part in {".", ".."} for part in unquote(p.path).split("/"))):
        raise RepoError("API URL requires HTTPS, a plain host and a non-traversing path")
    return p


@dataclass(frozen=True)
class RepoRef:
    platform: str
    web_host: str
    api_base: str
    owner: str
    repo: str

    def __post_init__(self):
        if self.platform not in {"github", "gitea"}:
            raise RepoError("platform must be github or gitea")
        for part in (self.owner, self.repo):
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", part) or part in {".", ".."}:
                raise RepoError("invalid repository name")
        web = _safe_url("https://" + self.web_host)
        api = _safe_url(self.api_base)
        if web.path or web.query or api.query:
            raise RepoError("invalid repository host/API base")
        allowed = {web.hostname}
        if self.platform == "github" and web.hostname == "github.com":
            allowed.add("api.github.com")
        if api.hostname not in allowed:
            raise RepoError("API base does not belong to repository host")

    @property
    def slug(self):
        return f"{self.owner}/{self.repo}"

    @property
    def web_url(self):
        return f"https://{self.web_host}/{self.slug}"

    @property
    def key(self):
        return self.platform, self.web_host.lower(), self.owner.lower(), self.repo.lower()

    @classmethod
    def parse(cls, value, *, platform=None, web_host=None, api_base=None):
        value = str(value).strip()
        if web_host == "api.github.com":
            web_host = "github.com"
        match = re.fullmatch(r"(?:[^@/]+@)?([^/:]+):([^:]+)", value) if "://" not in value else None
        if match:
            host, path = match.groups()
        elif "://" in value:
            parsed = urlsplit(value)
            if parsed.scheme not in {"https", "ssh"} or not parsed.hostname or parsed.query or parsed.fragment:
                raise RepoError("repository must be a complete HTTPS/SSH URL")
            if parsed.password or parsed.scheme == "https" and parsed.username:
                raise RepoError("credentials must not be embedded in repository URLs")
            host = parsed.hostname
            if parsed.port:
                host += ":" + str(parsed.port)
            path = parsed.path.strip("/")
            if host == "api.github.com" and path.startswith("repos/"):
                path = path[6:]
        else:
            if not platform and not web_host:
                raise RepoError("bare owner/repo requires an explicit platform or host")
            if web_host:
                host = web_host
            elif platform == "github":
                host = "github.com"
            else:
                host = "mirror.test"
            path = value
        host = host.lower()
        if host == "api.github.com":
            host = "github.com"
        if web_host and host != web_host.lower():
            raise RepoError("repository URL differs from explicit host")
        detected = "github" if host == "github.com" else ("gitea" if "://" not in value else None)
        if platform and detected and platform != detected:
            raise RepoError("platform contradicts repository URL")
        platform = platform or detected
        if platform is None:
            raise RepoError("unknown host; specify platform explicitly")
        parts = path.strip("/").removesuffix(".git").split("/")
        if len(parts) != 2:
            raise RepoError("repository URL must identify owner/repo exactly")
        base = api_base or ("https://api.github.com" if platform == "github" and host == "github.com"
                            else "https://" + host + ("/api/v1" if platform == "gitea" else "/api/v3"))
        return cls(platform, host, base.rstrip("/"), *parts)

    @classmethod
    def from_remote(cls, project, remote="origin", **kwargs):
        result = subprocess.run(["git", "remote", "get-url", remote], cwd=project,
                                capture_output=True, text=True, check=True, timeout=15)
        return cls.parse(result.stdout.strip(), **kwargs)
