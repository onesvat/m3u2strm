import gzip
import json
from datetime import UTC, datetime
from xml.etree.ElementTree import Element, SubElement, tostring

from defusedxml.ElementTree import fromstring


def parse(xml):
    root = fromstring(xml)
    if root.tag != "tv":
        raise ValueError("XMLTV kök öğesi geçersiz.")
    return root


def fallback(settings):
    if not settings.epg_fallback:
        return None, {}
    content = settings.epg_fallback.read_bytes()
    root = parse(gzip.decompress(content) if content.startswith(b"\x1f\x8b") else content)
    mapping = json.loads(settings.epg_mapping.read_text()) if settings.epg_mapping else {}
    if not isinstance(mapping, dict) or not all(isinstance(value, str) for value in mapping.values()):
        raise ValueError("EPG kanal eşlemeleri geçersiz.")
    return root, mapping


def index(root, after=None, targets=None):
    result = {}
    if root is not None:
        for program in root.findall("programme"):
            if targets is not None and program.get("channel") not in targets:
                continue
            start = xml_time(program.get("start", ""))
            stop = xml_time(program.get("stop", "")) or start
            if start and program.findtext("title") and (after is None or stop > after):
                result.setdefault(program.get("channel"), []).append(program)
    return result


def channel_id(channel):
    return channel["epg_id"] or f"xtream.{channel['provider_id']}"


def generate(channels, provider=None, external=None, mapping=None):
    now = datetime.now(UTC).timestamp()
    mapping = mapping or {}
    primary = index(provider, after=now, targets={channel["epg_id"] for channel in channels if channel["epg_id"]})
    secondary = index(external, after=now,
                      targets={mapping.get(channel["key"], channel_id(channel)) for channel in channels})
    used = set()
    root = Element("tv", {"generator-info-name": "m3u2strm"})
    for channel in channels:
        output_id = channel_id(channel)
        if output_id in used:
            continue
        programs = primary.get(channel["epg_id"]) or secondary.get(mapping.get(channel["key"], output_id))
        if not programs:
            continue
        used.add(output_id)
        description = SubElement(root, "channel", {"id": output_id})
        SubElement(description, "display-name").text = channel["name"]
        for source in programs:
            attributes = {"channel": output_id, "start": source.attrib["start"]}
            if source.get("stop"):
                attributes["stop"] = source.attrib["stop"]
            program = SubElement(root, "programme", attributes)
            for tag in ("title", "sub-title", "desc", "category"):
                for entry in source.findall(tag):
                    if entry.text:
                        attrs = {"lang": entry.attrib["lang"]} if entry.get("lang") else {}
                        SubElement(program, tag, attrs).text = entry.text
    return (tostring(root, encoding="utf-8", xml_declaration=True), len(used))


def xml_time(value):
    try:
        parts = value.split()
        return datetime.strptime(" ".join(parts[:2]), "%Y%m%d%H%M%S %z").timestamp() if len(parts) > 1 else (
            datetime.strptime(parts[0], "%Y%m%d%H%M%S").replace(tzinfo=UTC).timestamp()
        )
    except (ValueError, IndexError):
        return 0


def upcoming(root, target, now):
    programs = index(root).get(target, [])
    result = []
    for program in programs:
        start = xml_time(program.get("start", ""))
        stop = xml_time(program.get("stop", ""))
        if start and (stop > now or start > now):
            result.append({"name": program.findtext("title"), "start": start, "stop": stop or None})
    return sorted(result, key=lambda item: item["start"])[:8]
