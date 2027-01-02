"""Shared IMAP BODYSTRUCTURE parsing, selective MIME planning, and decoding helpers."""
import base64
import binascii
from dataclasses import dataclass
import email
from email import utils as email_utils
import quopri


class BodyStructureFallback(Exception):
    """Raised when BODYSTRUCTURE is missing, malformed, unsupported, or incomplete."""


EXACT_SIZE_ENCODINGS = frozenset({"", "7bit", "8bit", "binary"})
DEFAULT_CALENDAR_MAX_BYTES = 65536


def lookup_fetch_item(data, *candidates):
    """Look up an IMAP fetch response item by bytes/str key (case-insensitive)."""
    if not isinstance(data, dict):
        return None
    for key in candidates:
        if key in data:
            return data[key]
    normalized = {
        (k.decode("latin-1") if isinstance(k, bytes) else str(k)).strip().upper()
        for k in candidates
    }
    for key, value in data.items():
        key_text = (key.decode("latin-1") if isinstance(key, bytes) else str(key)).strip().upper()
        if key_text in normalized:
            return value
    return None


def bs_text(value):
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("latin-1")
    if isinstance(value, str):
        return value
    raise BodyStructureFallback("unexpected non-scalar BODYSTRUCTURE value")


def parse_nonneg_int(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, bytes):
        value = value.decode("latin-1", errors="ignore")
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def parse_bs_params(raw_params):
    if raw_params is None:
        return {}
    if not isinstance(raw_params, (list, tuple)) or len(raw_params) % 2 != 0:
        raise BodyStructureFallback("malformed BODYSTRUCTURE parameter list")
    if not raw_params:
        return {}
    pairs = []
    for i in range(0, len(raw_params), 2):
        key = bs_text(raw_params[i])
        val = bs_text(raw_params[i + 1])
        pairs.append((key, val))
    decoded = email_utils.decode_params([("", "")] + pairs)[1:]
    result = {}
    for key, val in decoded:
        if isinstance(val, tuple):
            text = email_utils.unquote(email_utils.collapse_rfc2231_value(val))
        else:
            text = email_utils.unquote(str(val))
        result[key.lower()] = text
    return result


def estimate_decoded_size(encoded_octets, encoding):
    if (encoding or "").strip().lower() == "base64":
        return (encoded_octets * 3) // 4
    return encoded_octets


def max_encoded_bytes_for(limit, encoding):
    cte = (encoding or "").strip().lower()
    if cte == "base64":
        raw_b64 = ((limit + 2) // 3) * 4
        # Allow CRLF line wrapping as short as 16 base64 chars plus framing whitespace.
        return raw_b64 + ((raw_b64 + 15) // 16) * 2 + 16
    if cte == "quoted-printable":
        raw_qp = limit * 3
        # Allow soft line breaks (=\r\n) as short as 32 chars plus framing whitespace.
        return raw_qp + ((raw_qp + 31) // 32) * 3 + 16
    if cte in ("x-uuencode", "uuencode", "uue", "x-uue"):
        raw_uu = ((limit + 2) // 3) * 4
        lines = (limit + 44) // 45
        return raw_uu + lines * 3 + 512
    return limit


def _walk_parts(node, section, parts):
    if not isinstance(node, (list, tuple)) or len(node) < 2:
        raise BodyStructureFallback("malformed BODYSTRUCTURE node")

    if isinstance(node[0], list):
        for idx, child in enumerate(node[0], start=1):
            child_section = f"{section}.{idx}" if section else str(idx)
            _walk_parts(child, child_section, parts)
        return parts

    if len(node) < 7:
        raise BodyStructureFallback("incomplete single-part BODYSTRUCTURE")

    media_type = bs_text(node[0]).strip().lower()
    media_subtype = bs_text(node[1]).strip().lower()
    if not media_type or not media_subtype:
        raise BodyStructureFallback("missing media type in BODYSTRUCTURE")
    if media_type == "message" and media_subtype == "rfc822":
        raise BodyStructureFallback("nested message/rfc822 requires full-message fallback")

    body_params = parse_bs_params(node[2])
    encoding = bs_text(node[5]).strip().lower()
    encoded_octets = parse_nonneg_int(node[6])
    if encoded_octets is None:
        raise BodyStructureFallback("invalid body size in BODYSTRUCTURE")

    disp_idx = 9 if media_type == "text" else 8
    disp_type = ""
    disp_params = {}
    if len(node) > disp_idx and node[disp_idx] is not None:
        disp = node[disp_idx]
        if not isinstance(disp, (list, tuple)) or len(disp) < 2:
            raise BodyStructureFallback("malformed disposition in BODYSTRUCTURE")
        disp_type = bs_text(disp[0]).strip().lower()
        disp_params = parse_bs_params(disp[1])

    filename = disp_params.get("filename") or body_params.get("name") or ""
    parts.append({
        "section": section or "1",
        "media_type": media_type,
        "media_subtype": media_subtype,
        "content_type": f"{media_type}/{media_subtype}",
        "body_params": body_params,
        "encoding": encoding,
        "encoded_size": encoded_octets,
        "disposition_type": disp_type,
        "disposition_params": disp_params,
        "filename": filename,
    })
    return parts


def walk_bodystructure_parts(node):
    """Walk an IMAP BODYSTRUCTURE tree in depth-first MIME order.

    Returns ``(is_multipart, leaf_parts)``. Raises ``BodyStructureFallback`` on
    malformed nodes, invalid sizes, or nested ``message/rfc822`` parts.
    """
    if not isinstance(node, (list, tuple)) or len(node) < 2:
        raise BodyStructureFallback("malformed BODYSTRUCTURE node")
    is_multipart = isinstance(node[0], list)
    parts = _walk_parts(node, "", [])
    return is_multipart, parts


def walk_bodystructure_attachments(node, *, decode_header_fn, sanitize_str_fn):
    """Return attachment metadata entries for source_server from a BODYSTRUCTURE tree."""
    _is_multipart, parts = walk_bodystructure_parts(node)
    attachments = []
    for part in parts:
        disp_type = part["disposition_type"]
        filename = part["filename"]
        if "attachment" not in disp_type and not filename:
            continue

        name = decode_header_fn(filename) if filename else ""
        name = sanitize_str_fn(name).strip()
        if not name:
            name = f"attachment-{len(attachments)}"

        encoding = part["encoding"]
        encoded_octets = part["encoded_size"]
        size_exact = encoding in EXACT_SIZE_ENCODINGS
        exact_size = encoded_octets if size_exact else None
        estimated_size = None if size_exact else estimate_decoded_size(encoded_octets, encoding)
        attachments.append({
            "index": len(attachments),
            "section": part["section"],
            "name": name,
            "size": exact_size,
            "size_exact": size_exact,
            "estimated_size": estimated_size,
            "encoded_size": encoded_octets,
            "encoding": encoding,
            "content_type": part["content_type"],
        })
    return attachments


def decode_section_payload(raw, encoding):
    """Decode a raw IMAP BODY[section] payload according to Content-Transfer-Encoding."""
    if raw is None:
        return b""
    if isinstance(raw, str):
        raw = raw.encode("utf-8", errors="ignore")
    cte = (encoding or "").strip().lower()
    if cte == "quoted-printable":
        return quopri.decodestring(raw)
    if cte == "base64":
        compact = b"".join(raw.split())
        if not compact:
            return b""
        pad = (-len(compact)) % 4
        if pad:
            compact += b"=" * pad
        try:
            return base64.b64decode(compact)
        except (ValueError, binascii.Error):
            return raw
    if cte in ("x-uuencode", "uuencode", "uue", "x-uue"):
        msg = email.message.Message()
        msg["Content-Transfer-Encoding"] = cte
        msg.set_payload(raw.decode("latin-1"))
        decoded = msg.get_payload(decode=True)
        return decoded if isinstance(decoded, bytes) else raw
    return raw


@dataclass(frozen=True)
class SelectiveFetchPlan:
    """Plan of MIME sections to fetch via BODY.PEEK[section] for one email."""

    is_multipart: bool
    parts: tuple
    sections: tuple
    estimated_fetch_bytes: int
    body_section: str = None
    has_alternate_body: bool = False
    calendar_part: dict = None


def plan_selective_fetch(
    bodystructure,
    *,
    indexed_extensions,
    decode_header_fn,
    calendar_max_bytes=DEFAULT_CALENDAR_MAX_BYTES,
):
    """Classify MIME leaf parts from BODYSTRUCTURE and choose sections to fetch.

    Returns a ``SelectiveFetchPlan``, or ``None`` if ``bodystructure`` is
    missing, malformed, or requires full ``RFC822`` fallback (such as nested
    ``message/rfc822``).
    """
    if bodystructure is None:
        return None
    try:
        is_multipart, leaf_parts = walk_bodystructure_parts(bodystructure)
    except BodyStructureFallback:
        return None

    normalized_exts = {str(ext).lower() for ext in indexed_extensions}
    selected_sections = []
    selected_set = set()
    estimated_bytes = 0

    def _select(part):
        nonlocal estimated_bytes
        sec = part["section"]
        if sec not in selected_set:
            selected_set.add(sec)
            selected_sections.append(sec)
            estimated_bytes += part["encoded_size"]

    # Calendar invite: mirror _calendar_invite(msg), which only inspects the
    # first text/calendar part in walk order and rejects payloads > 65,536 bytes.
    calendar_part = None
    for part in leaf_parts:
        if part["content_type"] == "text/calendar":
            max_wire = max_encoded_bytes_for(calendar_max_bytes, part["encoding"])
            if 0 < part["encoded_size"] <= max_wire:
                calendar_part = part
                _select(part)
            break

    classified_parts = []
    body_section = None
    has_alternate_body = False

    if not is_multipart:
        if len(leaf_parts) != 1:
            return None
        only_part = leaf_parts[0]
        body_section = only_part["section"]
        _select(only_part)
        classified_parts.append({
            **only_part,
            "role": "primary_body",
            "decoded_filename": "",
            "extension": "",
        })
    else:
        for part in leaf_parts:
            disp_type = part["disposition_type"]
            filename = part["filename"]
            if "attachment" in disp_type or filename:
                if filename:
                    filename_str = decode_header_fn(filename)
                    ext = filename_str.lower().split(".")[-1]
                    if ext in normalized_exts:
                        role = "indexed_attachment"
                        _select(part)
                    else:
                        role = "unindexed_attachment"
                    classified_parts.append({
                        **part,
                        "role": role,
                        "decoded_filename": filename_str,
                        "extension": ext,
                    })
                else:
                    classified_parts.append({
                        **part,
                        "role": "unnamed_attachment",
                        "decoded_filename": "",
                        "extension": "",
                    })
                continue

            if part["content_type"] in ("text/plain", "text/html"):
                if body_section is None:
                    if part["encoded_size"] > 0:
                        body_section = part["section"]
                        _select(part)
                        role = "primary_body"
                    else:
                        role = "empty_body"
                else:
                    if part["encoded_size"] > 0:
                        has_alternate_body = True
                    role = "alternate_body"
                classified_parts.append({
                    **part,
                    "role": role,
                    "decoded_filename": "",
                    "extension": "",
                })
                continue

            role = "calendar" if part is calendar_part else "ignored"
            classified_parts.append({
                **part,
                "role": role,
                "decoded_filename": "",
                "extension": "",
            })

    return SelectiveFetchPlan(
        is_multipart=is_multipart,
        parts=tuple(classified_parts),
        sections=tuple(selected_sections),
        estimated_fetch_bytes=estimated_bytes,
        body_section=body_section,
        has_alternate_body=has_alternate_body,
        calendar_part=calendar_part,
    )
