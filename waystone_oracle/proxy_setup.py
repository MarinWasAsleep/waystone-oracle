"""Configuration simple et sûre de proxys externes (HTTP/HTTPS uniquement).

Ce module est volontairement autonome (bibliothèque standard uniquement) et
n'effectue aucune requête réseau. Il sert de socle au dialogue d'accueil de
l'interface graphique et à la manipulation de ``egress_routes`` dans la
configuration.

Python ``urllib`` ne gère pas SOCKS : seuls les schémas ``http`` et ``https``
sont acceptés. Les mots de passe sont conservés dans les routes (nécessaires
pour s'authentifier) mais ne sont jamais renvoyés dans les erreurs, les
résumés ou les affichages (``mask_proxy``).
"""

from __future__ import annotations

import copy
import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, unquote

_SUPPORTED_SCHEMES = frozenset({"http", "https"})
_SOCKS_SCHEMES = frozenset({"socks", "socks4", "socks4a", "socks5", "socks5h"})
_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*)://(.*)$")
_DIGITS_RE = re.compile(r"^[0-9]+$")
_BAD_PERCENT_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_SESSION_PLACEHOLDER = "{session}"
_MAX_LINE_LENGTH = 4096

PROXY_FORMAT_EXAMPLES = """Formats de proxy acceptés (HTTP/HTTPS uniquement, SOCKS non supporté) :
  http://utilisateur:motdepasse@hote:port
  https://utilisateur:motdepasse@hote:port
  utilisateur:motdepasse@hote:port
  hote:port:utilisateur:motdepasse
  hote:port
  hote:port@utilisateur:motdepasse
Exemple : 203.0.113.10:8080:monutilisateur:monmotdepasse
Les lignes vides et les lignes commençant par # sont ignorées.
IPv6 : [2001:db8::1]:8080 ou http://utilisateur:motdepasse@[2001:db8::1]:8080
Le marqueur {session} dans l'utilisateur ou le mot de passe est conservé tel quel.
"""


def format_examples_lines() -> str:
    """Retourne l'aide texte (français) listant les formats de proxy acceptés."""
    return PROXY_FORMAT_EXAMPLES


def _has_forbidden_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in value)


def _encode_cred(value: str) -> str:
    """Encode un identifiant pour une URL, en préservant ``{session}`` littéral."""
    return _SESSION_PLACEHOLDER.join(
        quote(part, safe="") for part in value.split(_SESSION_PLACEHOLDER)
    )


def _valid_port(port: int) -> int:
    if isinstance(port, bool) or not isinstance(port, int):
        raise ValueError("Port invalide (attendu un entier entre 1 et 65535)")
    if not (1 <= port <= 65535):
        raise ValueError("Port invalide (attendu entre 1 et 65535)")
    return port


def _parse_port_text(port_text: str) -> int:
    text = port_text.strip() if isinstance(port_text, str) else ""
    if not text or not _DIGITS_RE.match(text):
        raise ValueError("Port invalide (attendu un nombre entre 1 et 65535)")
    port = int(text)
    if not (1 <= port <= 65535):
        raise ValueError("Port invalide (attendu entre 1 et 65535)")
    return port


@dataclass(frozen=True)
class ProxySpec:
    """Un proxy HTTP/HTTPS validé.

    ``host`` est stocké sans crochets (même pour une adresse IPv6) et en
    minuscules. ``username``/``password`` sont les identifiants bruts (non
    encodés) ; ``url`` produit l'URL canonique correctement encodée.
    """

    host: str
    port: int
    username: str = ""
    password: str = ""
    scheme: str = "http"

    def __post_init__(self) -> None:
        if not isinstance(self.host, str):
            raise ValueError("Hôte invalide")
        host = self.host.strip()
        if host.startswith("[") and host.endswith("]"):
            host = host[1:-1]
        if not host:
            raise ValueError("Hôte manquant")
        if _has_forbidden_chars(host) or any(ch in host for ch in "/@?#[]\\"):
            raise ValueError("Hôte invalide")
        if ":" in host:
            try:
                ipaddress.IPv6Address(host)
            except ValueError as exc:
                raise ValueError(
                    "Adresse IPv6 invalide (format attendu : [adresse]:port)"
                ) from exc
            host = host.lower()
        else:
            host = host.lower()

        port = _valid_port(self.port)

        if not isinstance(self.scheme, str):
            raise ValueError("Schéma proxy invalide (HTTP/HTTPS uniquement)")
        scheme = self.scheme.strip().lower()
        if scheme in _SOCKS_SCHEMES or scheme.startswith("socks"):
            raise ValueError("SOCKS non supporté (utilise HTTP/HTTPS)")
        if scheme not in _SUPPORTED_SCHEMES:
            shown = scheme[:24] or "?"
            raise ValueError(f"Schéma non supporté : {shown} (utilise HTTP/HTTPS)")

        for cred in (self.username, self.password):
            if not isinstance(cred, str):
                raise ValueError("Identifiants invalides")
            if _has_forbidden_chars(cred):
                raise ValueError(
                    "Les espaces et caractères de contrôle sont interdits dans les identifiants"
                )
        if bool(self.username) != bool(self.password):
            raise ValueError(
                "Identifiants incomplets (utilisateur et mot de passe requis)"
            )

        object.__setattr__(self, "host", host)
        object.__setattr__(self, "port", port)
        object.__setattr__(self, "scheme", scheme)

    @property
    def has_credentials(self) -> bool:
        return bool(self.username and self.password)

    @property
    def url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        auth = ""
        if self.username or self.password:
            auth = f"{_encode_cred(self.username)}:{_encode_cred(self.password)}@"
        return f"{self.scheme}://{auth}{host}:{self.port}"


@dataclass
class ProxyParseResult:
    specs: list[ProxySpec] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    duplicates: int = 0


def _split_host_port(hostport: str) -> tuple[str, str]:
    """Sépare ``host:port`` (ou ``[ipv6]:port``) ; lève ValueError sans fuite."""
    if not hostport:
        raise ValueError("Hôte et port manquants")
    if hostport.startswith("["):
        end = hostport.find("]")
        if end == -1:
            raise ValueError("Crochet IPv6 non fermé (format [adresse]:port)")
        host = hostport[1:end]
        rest = hostport[end + 1 :]
        if not rest.startswith(":"):
            raise ValueError("Port manquant après l'adresse IPv6")
        port_text = rest[1:]
        if not port_text or ":" in port_text:
            raise ValueError("Port invalide (attendu entre 1 et 65535)")
        return host, port_text
    colons = hostport.count(":")
    if colons == 0:
        raise ValueError("Port manquant (format hôte:port)")
    if colons > 1:
        raise ValueError(
            "Format hôte:port invalide (IPv6 entre crochets : [adresse]:port)"
        )
    host, port_text = hostport.split(":", 1)
    return host, port_text


def _try_host_port(text: str) -> tuple[str, int] | None:
    try:
        host, port_text = _split_host_port(text)
        port = _parse_port_text(port_text)
    except ValueError:
        return None
    if not host:
        return None
    return host, port


def _looks_like_strong_host(host: str) -> bool:
    host = host.lower()
    if ":" in host or "." in host:
        return True
    return host == "localhost"


def _unquote_cred(value: str) -> str:
    if _BAD_PERCENT_RE.search(value):
        raise ValueError("Encodage pourcent invalide dans les identifiants")
    try:
        return unquote(value, encoding="utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ValueError("Encodage des identifiants invalide") from exc


def _decode_url_credentials(userinfo: str | None) -> tuple[str, str]:
    if userinfo is None or userinfo == "":
        return "", ""
    if ":" in userinfo:
        raw_user, raw_pass = userinfo.split(":", 1)
    else:
        raise ValueError("Identifiants incomplets (utilisateur et mot de passe requis)")
    username = _unquote_cred(raw_user)
    password = _unquote_cred(raw_pass)
    if not username or not password:
        raise ValueError("Identifiants incomplets (utilisateur et mot de passe requis)")
    return username, password


def _split_raw_credentials(userinfo: str) -> tuple[str, str]:
    if ":" not in userinfo:
        raise ValueError("Identifiants incomplets (utilisateur et mot de passe requis)")
    username, password = userinfo.split(":", 1)
    if not username or not password:
        raise ValueError("Identifiants incomplets (utilisateur et mot de passe requis)")
    return username, password


def _format3_parts(raw: str) -> tuple[str, str, str, str] | None:
    """Retourne (host, port_text, user, pass) si ``raw`` ressemble à host:port:user:pass."""
    if raw.count(":") < 3:
        return None
    host, port_text, user, password = raw.split(":", 3)
    if not host or not user or not password:
        return None
    try:
        _parse_port_text(port_text)
    except ValueError:
        return None
    return host, port_text, user, password


def _parse_no_scheme(raw: str) -> ProxySpec:
    if "@" in raw:
        left, right = raw.rsplit("@", 1)

        # Format 3 dont le mot de passe contient un « @ » : on le reconnaît
        # quand la partie gauche contient déjà hôte:port:utilisateur:...
        if left.count(":") >= 3 and _format3_parts(raw) is not None:
            host, port_text, user, password = _format3_parts(raw)  # type: ignore[misc]
            return ProxySpec(
                host=host,
                port=_parse_port_text(port_text),
                username=user,
                password=password,
            )

        left_hp = _try_host_port(left)
        right_hp = _try_host_port(right)
        left_strong = left_hp is not None and _looks_like_strong_host(left_hp[0])
        right_strong = right_hp is not None and _looks_like_strong_host(right_hp[0])

        if left_hp is not None and left_strong and not right_strong and ":" in right:
            # Format 5 : host:port@user:pass
            host, port = left_hp
            username, password = _split_raw_credentials(right)
        elif right_hp is not None:
            # Format 2 : user:pass@host:port (rsplit gère un « @ » dans le mot de passe)
            host, port = right_hp
            username, password = _split_raw_credentials(left)
        elif left_hp is not None and ":" in right:
            # Format 5 avec un hôte court (ex. « proxy:8080@user:pass »)
            host, port = left_hp
            username, password = _split_raw_credentials(right)
        else:
            raise ValueError(
                "Format de proxy invalide (attendu user:pass@hôte:port ou hôte:port@user:pass)"
            )
        return ProxySpec(host=host, port=port, username=username, password=password)

    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            raise ValueError("Crochet IPv6 non fermé (format [adresse]:port)")
        host = raw[1:end]
        rest = raw[end + 1 :]
        if not rest.startswith(":"):
            raise ValueError("Port manquant après l'adresse IPv6")
        after = rest[1:]
        if ":" not in after:
            port = _parse_port_text(after)
            return ProxySpec(host=host, port=port)
        parts = after.split(":", 2)
        if len(parts) < 3:
            raise ValueError(
                "Format invalide (attendu [adresse]:port:utilisateur:motdepasse)"
            )
        port_text, username, password = parts
        if not username or not password:
            raise ValueError(
                "Identifiants incomplets (utilisateur et mot de passe requis)"
            )
        return ProxySpec(
            host=host,
            port=_parse_port_text(port_text),
            username=username,
            password=password,
        )

    colons = raw.count(":")
    if colons == 0:
        raise ValueError("Port manquant (format hôte:port)")
    if colons == 1:
        host, port_text = raw.split(":", 1)
        return ProxySpec(host=host, port=_parse_port_text(port_text))
    if colons == 2:
        raise ValueError(
            "Format invalide : mot de passe manquant (hôte:port:utilisateur:motdepasse)"
        )
    host, port_text, username, password = raw.split(":", 3)
    if not username or not password:
        raise ValueError("Identifiants incomplets (utilisateur et mot de passe requis)")
    return ProxySpec(
        host=host,
        port=_parse_port_text(port_text),
        username=username,
        password=password,
    )


def _parse_with_scheme(scheme: str, after_scheme: str) -> ProxySpec:
    scheme = scheme.lower()
    if scheme in _SOCKS_SCHEMES or scheme.startswith("socks"):
        raise ValueError("SOCKS non supporté (utilise HTTP/HTTPS)")
    if scheme not in _SUPPORTED_SCHEMES:
        raise ValueError(f"Schéma non supporté : {scheme[:24]} (utilise HTTP/HTTPS)")

    rest = after_scheme
    if rest.endswith("/"):
        rest = rest[:-1]
    if "@" in rest:
        userinfo, hostport = rest.rsplit("@", 1)
    else:
        userinfo, hostport = None, rest
    if not hostport:
        raise ValueError("Hôte et port manquants")
    if any(ch in hostport for ch in "/?#"):
        raise ValueError("Chemin ou paramètres non supportés dans l'URL du proxy")
    host, port_text = _split_host_port(hostport)
    port = _parse_port_text(port_text)
    username, password = _decode_url_credentials(userinfo)
    return ProxySpec(
        host=host,
        port=port,
        username=username,
        password=password,
        scheme=scheme,
    )


def parse_proxy_line(line: str) -> ProxySpec:
    """Analyse une ligne de proxy et retourne un :class:`ProxySpec` validé.

    Lève ``ValueError`` avec un message français clair (sans jamais inclure le
    mot de passe ni la ligne brute).
    """
    if not isinstance(line, str):
        raise ValueError("Ligne de proxy invalide")
    raw = line.strip()
    if not raw:
        raise ValueError("Ligne vide")
    if raw.startswith("#"):
        raise ValueError("Ligne de commentaire (aucun proxy)")
    if len(raw) > _MAX_LINE_LENGTH:
        raise ValueError("Ligne trop longue")
    if _has_forbidden_chars(raw):
        raise ValueError(
            "Les espaces et caractères de contrôle ne sont pas autorisés dans un proxy"
        )

    match = _SCHEME_RE.match(raw)
    if match:
        return _parse_with_scheme(match.group(1), match.group(2))
    return _parse_no_scheme(raw)


def parse_proxy_lines(text: str) -> ProxyParseResult:
    """Analyse un bloc multi-lignes de proxys (voir :func:`format_examples_lines`)."""
    result = ProxyParseResult()
    if not isinstance(text, str) or not text:
        return result
    seen: set[str] = set()
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        try:
            spec = parse_proxy_line(stripped)
        except ValueError as exc:
            result.errors.append(f"Ligne {lineno} : {exc}")
            continue
        canonical = spec.url
        if canonical in seen:
            result.duplicates += 1
            continue
        seen.add(canonical)
        result.specs.append(spec)
    return result


def _fallback_mask(text: str) -> str:
    if "://" in text:
        scheme, rest = text.split("://", 1)
        if "@" in rest:
            userinfo, host = rest.rsplit("@", 1)
            if ":" in userinfo:
                user = userinfo.split(":", 1)[0]
                return f"{scheme}://{user}:***@{host}"
        return text
    if "@" in text:
        left, right = text.rsplit("@", 1)
        if ":" in left:
            user = left.split(":", 1)[0]
            return f"{user}:***@{right}"
        if ":" in right:
            user = right.split(":", 1)[0]
            return f"{left}@{user}:***"
        return text
    if text.count(":") >= 3 and not text.startswith("["):
        parts = text.split(":", 3)
        return f"{parts[0]}:{parts[1]}:{parts[2]}:***"
    return text


def mask_proxy(proxy: str) -> str:
    """Masque le mot de passe d'un proxy pour l'affichage.

    Ne révèle jamais le mot de passe ; laisse les proxys sans authentification
    (et les chaînes vides/directes) inchangés.
    """
    if not isinstance(proxy, str):
        return ""
    if not proxy.strip():
        return proxy
    try:
        spec = parse_proxy_line(proxy)
    except ValueError:
        return _fallback_mask(proxy)
    if not spec.has_credentials:
        return proxy
    host = f"[{spec.host}]" if ":" in spec.host else spec.host
    return (
        f"{spec.scheme}://{_encode_cred(spec.username)}:***@{host}:{spec.port}"
    )


def _route_list(routes: Any) -> list[Any]:
    if isinstance(routes, (list, tuple)):
        return list(routes)
    return []


def _route_proxy_text(route: Any) -> str:
    if isinstance(route, str):
        return route.strip()
    if isinstance(route, Mapping):
        raw = route.get("proxy")
        if isinstance(raw, str):
            return raw.strip()
    return ""


def is_external_route(route: Any) -> bool:
    """True si la route correspond à un proxy externe non vide."""
    if isinstance(route, str):
        return bool(route.strip())
    if isinstance(route, Mapping):
        raw = route.get("proxy")
        return isinstance(raw, str) and bool(raw.strip())
    return False


def external_route_count(routes: list[Any] | None) -> int:
    """Nombre de routes utilisant un proxy externe (la route directe compte 0)."""
    return sum(1 for route in _route_list(routes) if is_external_route(route))


def needs_onboarding(config: Mapping[str, Any]) -> bool:
    """True si l'utilisateur n'a pas terminé l'accueil et n'a aucun proxy externe."""
    if not isinstance(config, Mapping):
        return True
    if bool(config.get("onboarding_completed", False)):
        return False
    return external_route_count(config.get("egress_routes")) == 0


def _is_direct_route(route: Any) -> bool:
    if isinstance(route, str):
        return not route.strip()
    if isinstance(route, Mapping):
        raw = route.get("proxy")
        if raw is None:
            return True
        if isinstance(raw, str):
            return not raw.strip()
    return False


def _explicit_route_id(route: Any) -> str:
    if isinstance(route, Mapping):
        raw = route.get("id")
        if isinstance(raw, str):
            return raw.strip()
    return ""


def _base_route_id(route: Any, idx: int) -> str:
    explicit = _explicit_route_id(route)
    if explicit:
        return explicit
    if is_external_route(route):
        return f"route-{idx + 1}"
    return "direct"


def _normalize_proxy(proxy: str) -> str:
    text = proxy.strip()
    if not text:
        return ""
    try:
        return parse_proxy_line(text).url
    except ValueError:
        if "://" not in text:
            text = "http://" + text
        scheme, rest = text.split("://", 1)
        rest = rest.rstrip("/")
        return f"{scheme.lower()}://{rest}"


def _copy_route_for_listing(item: Any, idx: int) -> Any:
    """Copie profonde en préservant le type d'origine (dict, str, ...)."""
    if isinstance(item, Mapping):
        return copy.deepcopy(dict(item))
    return copy.deepcopy(item)


def _convert_existing_for_add(item: Any, idx: int) -> Any:
    if isinstance(item, Mapping):
        return copy.deepcopy(dict(item))
    if isinstance(item, str):
        text = item.strip()
        if not text:
            return {"id": "direct", "proxy": ""}
        return {"id": f"route-{idx + 1}", "proxy": text}
    return copy.deepcopy(item)


def _ensure_direct_fallback(routes: list[Any]) -> list[Any]:
    """Ajoute la route directe de secours si des proxys existent et qu'elle manque."""
    out = list(routes)
    if external_route_count(out) == 0:
        return out
    if any(_is_direct_route(route) for route in out):
        return out
    out.append({"id": "direct", "proxy": "", "priority": 10})
    return out


def add_proxies_to_routes(
    existing_routes: list[Any] | None,
    specs: list[ProxySpec],
) -> tuple[list[dict[str, Any]], int]:
    """Ajoute des proxys validés aux routes existantes sans muter l'entrée.

    - Les routes existantes (dicts ou chaînes) sont copiées et converties en
      dicts en préservant ids, ordre et champs (priorité, dedicated, etc.).
    - Les proxys déjà présents (comparaison normalisée, HTTP par défaut) sont
      ignorés.
    - Les nouveaux ids sont ``isp-1``, ``isp-2``, ... sans collision.
    - Une route directe de secours est ajoutée si des proxys externes existent
      et qu'aucune route directe n'est déjà configurée.
    """
    source = _route_list(existing_routes)
    out: list[Any] = [
        _convert_existing_for_add(item, idx) for idx, item in enumerate(source)
    ]

    used_ids: set[str] = set()
    seen_proxies: set[str] = set()
    for idx, route in enumerate(out):
        used_ids.add(_base_route_id(route, idx))
        if is_external_route(route):
            normalized = _normalize_proxy(_route_proxy_text(route))
            if normalized:
                seen_proxies.add(normalized)

    next_isp = 1
    added = 0
    for spec in specs or []:
        canonical = spec.url
        normalized = _normalize_proxy(canonical)
        if normalized in seen_proxies:
            continue
        while True:
            candidate = f"isp-{next_isp}"
            next_isp += 1
            if candidate not in used_ids:
                break
        out.append(
            {
                "id": candidate,
                "proxy": canonical,
                "priority": 1,
                "dedicated": True,
            }
        )
        used_ids.add(candidate)
        seen_proxies.add(normalized)
        added += 1

    out = _ensure_direct_fallback(out)
    return out, added  # type: ignore[return-value]


def remove_external_route(
    existing_routes: list[Any] | None,
    route_id: str,
) -> tuple[list[Any], bool]:
    """Retire la route externe portant ``route_id`` (jamais la route directe)."""
    source = _route_list(existing_routes)
    copied = [
        _copy_route_for_listing(item, idx) for idx, item in enumerate(source)
    ]
    rid = route_id.strip() if isinstance(route_id, str) else ""
    if not rid or rid == "direct":
        return copied, False

    seen_ids: set[str] = set()
    for idx, item in enumerate(source):
        base = _base_route_id(item, idx)
        effective = base
        suffix = 2
        while effective in seen_ids:
            effective = f"{base}-{suffix}"
            suffix += 1
        seen_ids.add(effective)

        if effective != rid:
            continue
        if _explicit_route_id(item) == "direct":
            continue
        if not is_external_route(item):
            continue
        del copied[idx]
        return copied, True
    return copied, False


def external_route_summary(routes: list[Any] | None) -> str:
    """Résumé lisible des routes externes (ids uniquement, jamais d'identifiants)."""
    source = _route_list(routes)
    names: list[str] = []
    for idx, route in enumerate(source):
        if not is_external_route(route):
            continue
        name = _explicit_route_id(route)
        if not name:
            name = f"route-{idx + 1}"
        names.append(name)
    if not names:
        return "Aucune IP externe (connexion directe)"
    if len(names) == 1:
        return f"1 IP externe ({names[0]})"
    return f"{len(names)} IP externes ({', '.join(names)})"


def merge_routes_into_config(config: dict[str, Any], routes: list[Any]) -> None:
    """Écrit ``egress_routes`` et ``multi_ip_enabled`` dans ``config`` (mutation).

    Ne touche aucune autre clé. Ajoute une route directe de secours si des
    proxys externes sont configurés sans route directe.
    """
    copied = [
        _copy_route_for_listing(item, idx)
        for idx, item in enumerate(_route_list(routes))
    ]
    copied = _ensure_direct_fallback(copied)
    config["egress_routes"] = copied
    config["multi_ip_enabled"] = external_route_count(copied) > 0
