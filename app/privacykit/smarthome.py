"""Fields of Home Assistant that hold private values by their nature: the names people gave to things, places and houses.

Home Assistant says itself what these fields are, so no model is needed. In a name only the words that aren't general ones
are hidden ("Sara's lamp" -> "__PERSON_1__'s lamp"), and then everywhere: the same word stands in the entity id
(light.saras_lamp), in the title of a page and in a sentence. What the word is about stays readable, so that a model can
still work on a dashboard. General words: ha_words.json, from Home Assistant's own program, and those in gatekeeper.py.

find(text) -> [(start, end, kind, source)], in_pair(key, value) the same for a value of a tool call. Standard library only.
"""
import json
import os
import re

from . import gatekeeper

with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "ha_words.json"), encoding="utf-8") as _f:
    _WORDS = set(json.load(_f)["words"].split())
_WORDS |= {w.casefold() for w in gatekeeper.ALLOW_WORDS} | set("""
    the and for with all any off out new old my our main big small left right upper lower inner outer north south day night morning evening today week month year total daily weekly monthly
    overview dashboard view page tab card cards list map home homes status state states system settings setting control controls info information general other misc test demo example sample default
    energy solar grid gas water electricity consumption usage production price prices cost costs weather forecast wind rain sun sunny cloudy outdoor indoor climate comfort air quality co2 pm25 voc
    average minimum maximum min max mean sum level status signal strength rssi linkquality uptime version update updates firmware count number time date timer schedule scene scenes script scripts
    automation automations notify notification notifications alert alerts alarm security presence people person persons family member members guests everyone nobody somebody away arrive leave
    music movie movies film netflix spotify radio game games gaming work working sleep sleeping reading dinner breakfast lunch cooking coffee cleaning party vacation holiday holidays relax bright dim
    white warm cold red green blue yellow orange purple color colour brightness mode modes auto manual eco boost turn toggle open close opened closed opening closing start stop started stopped
    remote button buttons lamp lamps bulb bulbs strip strips table floor wall ceiling stairs staircase desk bed sofa couch corner shelf mirror cabinet cupboard tv av hifi soundbar receiver
    amplifier console computer pc laptop server nas printer phone tablet watch charger charging car vehicle ev bike garage carport driveway gate mailbox letterbox bin trash waste recycling pool
    spa hot tub sauna boiler heatpump heat pump ventilation hood fan vent valve leak flood smoke fire co carbon monoxide motion door window contact vibration tilt lock keypad bell chime siren
    camera cameras video doorbell plant plants garden lawn irrigation sprinkler greenhouse balcony terrace unnamed unknown none null true false zone zones area areas floor floors device devices
    entity entities sensor sensors switch switches light lights cover covers when if then is not at on to in of by from after before while until set get show hide low high empty full battery
    sunset sunrise dusk dawn noon midnight leaving arriving left arrived coming going gone back enter entering exit wake waking wakeup asleep awake someone anyone everybody nobody detected
    detection detect trigger triggered reminder remind warn warning critical urgent check checks reset restart reboot backup restore night-light nightlight ambient accent reading dining living
    kids child children baby pet pets cat dog mail package parcel delivery visitor vacuuming mowing watering heating cooling drying washing dishwashing done finished ready running idle active
    inactive enabled disabled unavailable stale missing found lost next previous last first second third every daily hourly hour minute minutes hours days weeks weekend weekday monday tuesday
    wednesday thursday friday saturday sunday january february march april june july august september october november december spring summer autumn winter play pause volume louder quieter mute
    source channel track artist album playlist favorite favourites favorites quick actions action common all-off everything something nothing more less very too also only just please
    tell say ask let make give keep put take run wait send remind announce bedtime
    batteries lights_on power current voltage frequency temperature humidity pressure illuminance distance speed duration energy hub bridge gateway router coordinator stick antenna access point
""".split())
_BRANDS = set("""philips hue ikea tradfri aqara xiaomi mijia sonoff shelly tuya zigbee zigbee2mqtt zwave matter thread esphome esp32 esp8266 sonos google nest amazon alexa echo apple homekit
    homepod samsung lg sony panasonic bosch siemens miele roborock roomba irobot tado netatmo eve nanoleaf lifx yeelight fronius huawei sma enphase tesla easee zaptec daikin mitsubishi toshiba nibe
    ruuvi ruuvitag withings garmin plex jellyfin kodi chromecast android webos frigate reolink hikvision ubiquiti unifi mikrotik synology qnap raspberry pi docker mqtt modbus knx lovelace hacs""".split())
_CONTEXT = re.compile(r"friendly_name|entity_id|name_by_user|location_name|lovelace|homeassistant|home[ _\-]?assistant")
# "sections:" and "cards:" are in the files of many programs: they count only together with an entity of Home Assistant
_DASHBOARD = re.compile(r"(?m)^[ \t{\-]*[\"']?(?:views|cards|sections|badges|customize|automation|zone|title|alias)[\"']?[ \t]*:")
_ENTITY = re.compile(r"(?<![\w.])(?:light|switch|sensor|binary_sensor|climate|cover|media_player|person|device_tracker|camera|lock|automation|script|scene|fan|vacuum|alarm_control_panel|input_\w+|weather|calendar|zone|"
                     r"button|number|select|timer|counter|group|todo|water_heater|humidifier|siren|valve|update|notify)\.[a-z0-9_]+(?![\w(/])|[\"']?\bentit(?:y|ies)[\"']?[ \t]*:|\bplatform:[ \t]*\w")
_VIEWS = re.compile(r"(?m)^[ \t{\-]*[\"']?views[\"']?[ \t]*:")
_CARDS = re.compile(r"(?m)[\"'\s{,](?:cards|badges)[\"']?[ \t]*:")
_ZONE = re.compile(r"(?m)^[ \t]*zone:[ \t]*\n[ \t]*-[ \t]")
_NAMES = {"friendly_name", "name_by_user", "original_name", "area_name", "floor_name", "device_name", "location_name", "attribution_name"}
_NAMES_HERE = _NAMES | {"title", "alias", "name", "label", "subtitle", "heading"}          # only in a text that is about Home Assistant
_HOSTS = {"host", "hostname", "host_name", "server"}
_FIELD = re.compile(r"(?m)(?<![\w.\-])([\"']?)(" + "|".join(sorted(_NAMES_HERE | _HOSTS | {"user_id"}, key=len, reverse=True)) + r")\1[ \t]*[:=][ \t]*"
                    r"(?:\"((?:[^\"\\\n]|\\.){1,200})\"|'([^'\n]{1,200})'|([^\s\"'{\[|>!&*#][^\n#,}\]]{0,199}))")
_WORD = re.compile(r"[^\W\d_]+(?:['’]s(?![^\W_]))?")
_PLAIN_HOST = re.compile(r"(?i)^(?:localhost|core-[\w\-]+|homeassistant|supervisor|hassio|db|redis|mqtt|mosquitto|postgres|mariadb|mysql|influxdb|broker|0\.0\.0\.0|127\.[\d.]+|[\w\-]+\.(?:com|org|net|io))$")


def private_words(value):
    """[(start, end)] of the words of a name that aren't general ones."""
    out = []
    sentence = len(value.split()) > 3                      # "Lights off at bedtime when Oskar sleeps": names are written large
    for m in _WORD.finditer(value):
        word = re.sub(r"['’]s$", "", m.group(0))
        low = word.casefold()
        if sentence and word.islower():
            continue
        if len(word) < 3 or low in _WORDS or low in _BRANDS or low.rstrip("s") in _WORDS:
            continue
        out.append((m.start(), m.start() + len(word)))
    return out


def _of(key, value, here):
    if key in _NAMES or here and key in _NAMES_HERE:
        if "{{" in value or "{%" in value or value.startswith(("mdi:", "!")) or re.fullmatch(r"[a-z_]+\.[a-z0-9_]+", value):
            return []
        return [(a, b, "person", "field:" + key) for a, b in private_words(value)]
    if here and key in _HOSTS and not _PLAIN_HOST.match(value) and re.fullmatch(r"[\w][\w.\-]{2,100}", value) and not re.fullmatch(r"[\d.:]+", value):
        return [(0, len(value), "structured", "field:" + key)]
    if key == "user_id" and re.fullmatch(r"[0-9a-f]{32}", value):
        return [(0, len(value), "structured", "field:user_id")]
    return []


def about(text):
    return bool(_CONTEXT.search(text) or _ZONE.search(text) or _VIEWS.search(text) and _CARDS.search(text) or _DASHBOARD.search(text) and _ENTITY.search(text))


def find(text):
    out = []
    here = about(text)
    if not here and "user_id" not in text:
        return out
    for m in _FIELD.finditer(text):
        g = next(i for i in (3, 4, 5) if m.group(i) is not None)
        value = m.group(g).rstrip()
        out += [(m.start(g) + a, m.start(g) + b, kind, source) for a, b, kind, source in _of(m.group(2), value, here)]
    return out


def in_pair(key, value, here):
    """[(text, kind, source)] for a value of a tool call's arguments."""
    return [(value[a:b], kind, source) for a, b, kind, source in _of(key, value, here)]
