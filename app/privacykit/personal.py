"""Personal numbers and other values that identify somebody, in the forms people write them.

Two kinds of rules. A form that is hard to hit by chance (a check digit, a layout of its own) counts wherever it stands. A
form that could be anything ("8841-22", ten digits) counts only next to a word that says what it is. What has neither, a
model has to find; docs/CLOUD.md says which kinds these are.

find(text) -> [(start, end, kind, source)]. Standard library only.
"""
import re

from . import smarthome
from . import telling

_BLANK = r"[ \t\u00a0]"
_TO = rf"(?:{_BLANK}*(?:number|no\.?|nr\.?|num\.?|id|#|numero|nummer|numéro|número|tunnus)(?![^\W\d_]))?{_BLANK}*(?:(?:is|was|on|är|ist|est|es)(?![^\W\d_])|:|=|#)?{_BLANK}*[\"'`(]*"


def _luhn(digits):
    total = 0
    for i, c in enumerate(reversed(digits)):
        d = int(c) * (1 + i % 2)
        total += d - 9 if d > 9 else d
    return total % 10 == 0


# "500 GB Hard Drive", "Chapter 5 Long Road", "10 Best Way": a number and a word for a street that make no address
_NO_STREET = re.compile(r"(?i)^\d+[a-z]?,?[ ](?:.*\b(?:gb|tb|mb|hard|solid[ ]state|google|flash|usb|thumb|ssd|nvme|tape|disk|network|shared|cloud|optical|backup|external|internal|wheel|shared)[ ]drive|"
                        r"(?:way|one[ ]way|two[ ]way)[ ]street|(?:.*[ ])?(?:best|only|easy|easiest|easier|right|wrong|other|better|simple|simplest|fastest|quickest|different|possible|one|two|three|four)[ ]way|"
                        r"(?:.*[ ])?(?:click|first|second|third|last|market|work)[ ]place|(?:.*[ ])?(?:data|header|table|first|last|new|empty|top|bottom)[ ]row|(?:.*[ ])?(?:supreme|district|high|federal)[ ]court|"
                        r"(?:.*[ ])?(?:car|national|theme|skate|water)[ ]park|(?:.*[ ])?(?:click|press|then)[ ]close)\b")
_PART_OF_A_TEXT = re.compile(r"(?i)\b(?:chapter|step|section|part|page|figure|fig\.?|table|lesson|level|top|version|episode|season|volume|vol\.?|phase)[ ]$")
_MEMORY = re.compile(r"^[A-Z]\d[ ]\d[GTMK]B$")               # M2 1TB: a processor and its memory, and a postcode in Manchester


def _date(d, m):
    return 1 <= int(d) <= 31 and 1 <= int(m) <= 12


# ---- identity numbers
_SSN = re.compile(r"(?<![\w\-.])(?!000|666|9\d\d)\d{3}-(?!00)\d\d-(?!0000)\d{4}(?![\w\-]|\.\d)")
_SSN_NAMED = re.compile(rf"(?i)\b(?:ssn|social(?: security)?){_TO}(\d{{3}}[ \-]?\d\d[ \-]?\d{{4}})(?!\d)")
_SWEDISH = re.compile(r"(?<![\w\-.])(?:(?:19|20)\d\d|\d\d)(\d\d)(\d\d)([\-+])\d{4}(?![\w\-]|\.\d)")
_SWEDISH_NAMED = re.compile(rf"(?i)\b(?:person|samordnings)n(?:umme)?r\.?{_TO}((?:19|20)?\d{{6}}[\-+ ]?\d{{4}})(?!\d)")
_DANISH = re.compile(rf"(?i)\bcpr(?:-?n(?:umme)?r\.?)?{_TO}(\d{{6}}[\- ]?\d{{4}})(?!\d)")
_NORWEGIAN = re.compile(rf"(?i)\b(?:fødselsnummer|personnummer|f\.?nr){_TO}(\d{{6}}[ ]?\d{{5}})(?!\d)")
_GERMAN_TAX = re.compile(rf"(?i)\b(?:steuer-?(?:id|ident\w*|n(?:umme)?r\.?)|idnr\.?|tax id|tin){_TO}(\d{{2}}[ ]?\d{{3}}[ ]?\d{{3}}[ ]?\d{{3}})(?!\d)")
_NINO = re.compile(r"(?<![\w\-])[A-CEGHJ-PR-TW-Z][A-CEGHJ-NPR-TW-Z][ ]?\d\d[ ]?\d\d[ ]?\d\d[ ]?[A-D](?![\w\-])")
_NINO_NAMED = re.compile(rf"(?i)\b(?:n\.?i\.?|nino|national insurance){_TO}([a-z]{{2}}[ ]?\d\d[ ]?\d\d[ ]?\d\d[ ]?[a-d])(?![\w\-])")
_ITALIAN = re.compile(r"(?<![\w])[A-Z]{6}\d\d[A-EHLMPRST]\d\d[A-Z]\d{3}[A-Z](?![\w])")
_SPANISH = re.compile(r"(?<![\w\-])([XYZ]?)[ \-]?(\d{7,8})[ \-]?([A-HJ-NP-TV-Z])(?![\w\-])")
_BRAZILIAN = re.compile(r"(?<![\w\-.])\d{3}\.\d{3}\.\d{3}-\d\d(?![\w\-])")
_FINNISH_NAMED = re.compile(rf"(?i)\b(?:hetu|henkilötunnus|henkilötunnukse\w*|sotu){_TO}(\d{{6}}[\-+A-FU-Y]\d{{3}}[0-9A-Y])(?![\w])")
_FRENCH = re.compile(r"(?<![\w\-.])[12][ ]?\d\d[ ]?(?:0[1-9]|1[0-2]|2[AB0-9])[ ]?(?:\d\d|2[AB])[ ]?\d{3}[ ]?\d{3}[ ]?\d\d(?![\w\-])")
# A number of something that belongs to one person: letters and digits, at least four of them digits.
_NAMED = re.compile(rf"(?i)\b(?:passport|passin?|reisepass|passeport|pasaporte|passaporto|паспорт|driver['’]?s?{_BLANK}+licen[cs]e|driving licen[cs]e|ajokortti|körkort|führerschein|"
                    rf"id{_BLANK}?card|identity card|henkilökortti|personalausweis|national id|residence permit|tax(?:payer)?{_BLANK}+(?:id|number)|patient|medical record|mrn|"
                    rf"health insurance|nhs|medicare|customer|contract|subscriber|subscription|(?:electricity|gas|water){_BLANK}+meter|meter{_BLANK}+number|asiakas|sopimus|insurance(?:{_BLANK}+policy)?|policy|vakuutus|membership|loyalty|employee|student|opiskelija|kela(?:-?kort(?:ti|in)|[ ]card)?|sin|aadhaar|pan|cpf|dni|nie|nif|svnr|ahv|pesel|cnp|bsn)(?![^\W\d_])"
                    rf"{_TO}((?=(?:[\w]*[\-. /]?){{0,6}}\d)[A-Z0-9][A-Z0-9\-./ ]{{3,22}}[A-Z0-9])(?![\w])")
_NAMED_WORDS = ("pass", "pasap", "паспорт", "driv", "ajoko", "körk", "führer", "card", "kortti", "ausweis", "national", "permit", "tax", "patient", "medical", "mrn", "insur", "nhs",
                "medicare", "customer", "contract", "subscri", "meter", "asiakas", "sopimus", "policy", "vakuutus", "member", "loyal", "employ", "student", "opisk", "kela", "sin", "aadh", "pan", "cpf", "dni", "nie", "nif", "svnr", "ahv", "pesel", "cnp", "bsn")
_BORN = re.compile(rf"(?i)(?:\b(?:born|birthday|birth{_BLANK}?date|date of birth|dob|d\.o\.b\.?|syntynyt|syntymäaika|synt\.?|född|født|födelsedatum|geboren|geb\.?|geburtsdatum|née?|date de naissance|"
                   rf"nacid[oa]|fecha de nacimiento|nascid[oa]|(?-i:[Nn]at[oa])|data di nascita|geboortedatum)\b|род\w+)[^\n\d]{{0,24}}?"
                   rf"(\d{{1,2}}(?:st|nd|rd|th)?[.\-/ ]{{1,2}}(?:\d{{1,2}}|[^\W\d_]{{3,12}}\.?)[.,\-/ ]{{1,2}}(?:19|20)?\d\d|(?:19|20)\d\d[\-./]\d{{1,2}}[\-./]\d{{1,2}}|"
                   rf"[^\W\d_]{{3,12}}\.?[ ]\d{{1,2}}(?:st|nd|rd|th)?,?[ ](?:19|20)\d\d)(?!\d)")

# ---- cars, cards, codes
_PLATE = re.compile(rf"(?:(?i:licen[cs]e plate|number plate|plate|registration|rekisterinumero|rekisteritunnus|rekkari|regn(?:ummer|r)|registreringsnummer|kennzeichen|nummernschild|plaque|matrícula|targa)"
                    rf"(?i:{_TO})|\b(?i:(?:my|our|his|her|their|the)?{_BLANK}*(?:car|van|truck|motorbike|auto|autoni|bil|bilen|wagen)){_BLANK}+(?i:is|on|är|ist|:){_BLANK}*:?{_BLANK}*)"
                    r"((?!(?:BMW|VW|KIA|MG|GMC|RAM|SEAT|FIAT|MINI|AMG|DS|BYD|NIO)[ \-])(?:[A-ZÄÖÜ]{1,3}-[A-Z]{1,2}[ \-]?\d{1,4}[EH]?|[A-ZÅÄÖÜ]{1,3}[ \-]?\d{1,4}[ \-]?[A-Z]{0,3}|\d{1,4}[ \-]?[A-Z]{2,3}[ \-]?\d{0,3}))(?![\w])")
_ACCOUNT = re.compile(rf"(?i)\b(?:account|acct\.?|a/c|bank{_BLANK}account|konto(?:nummer|nr)?|tili(?:numero|nro)?|routing|aba|sort{_BLANK}code|compte|cuenta){_TO}(\d(?:[ \-]?\d){{5,17}})(?![\w]|[.\-/]\d)")
_VIN = re.compile(r"(?i)\b(?:vin|chassis|valmistenumero|fahrgestell\w*)\b[^\n\w]{0,4}(?:(?:number|no|nr|is|on)\b[ .:]*){0,2}((?-i:(?=[A-HJ-NPR-Z0-9]*\d)[A-HJ-NPR-Z0-9]{17}))(?![\w])")
_CVV = re.compile(rf"(?i)\b(?:cvv2?|cvc2?|cid|card{_BLANK}+(?:check|verification|security){_BLANK}+(?:code|number|value)|security{_BLANK}+code)[\"']?{_TO}(\d{{3,4}})(?!\d)")
_CARD_WORD = re.compile(r"(?i)\b(?:cvv2?|cvc2?|visa|mastercard|amex|(?:credit|debit|bank|payment)[ \-]?card|card[ \-]?(?:number|no)|luottokort\w+|kreditkart\w+)\b")
_EXPIRES = re.compile(r"(?i)\b(?:exp(?:ires|iry|\.)?|valid (?:thru|until|to)|good thru)[^\n\d]{0,12}(\d\d[ ]?/[ ]?(?:20)?\d\d)(?!\d|/)")
_CARD_DOTS = re.compile(r"(?<![\d\-.])\d{4}(?:\.\d{4}){2}\.\d{1,7}(?![\d])")
_IBAN_LOW = re.compile(r"(?i)(?<![\w])[a-z]{2}\d\d(?:[ ]?[a-z0-9]{4}){2,7}(?:[ ]?[a-z0-9]{1,3})?(?![\w])")
_PIN3 = re.compile(rf"(?i)\bpin(?:{_BLANK}+code)?{_BLANK}*(?:is|[:=]){_BLANK}*(\d{{3}})(?![\w]|[.,]\d)")
_BOARD = re.compile(r"(?i)gpio|esp(?:32|home|8266)|arduino|raspberry|platform:|\bled\b|\brelay\b|input|output")

# ---- ways to reach somebody
_CALL = rf"(?:call|phone|tel|telephone|mobile|cell|text|sms|whatsapp|signal|puh(?:elin(?:numero)?)?|gsm|soita|ring|mobil|handy|telefon\w*|portable|móvil|cellulare|fax|(?:phone|my) number)"
_PHONE_NAMED = re.compile(rf"(?i)\b{_CALL}\.?{_BLANK}*(?:me|us|him|her|them|number|no\.?|nr\.?)?{_BLANK}*(?:at|on|is|:|=)?{_BLANK}*[\"'(]*(\+?\d[\d \-./()]{{5,18}}\d)(?![\w])")
_PHONE_DOTS = re.compile(r"(?<![\w.\-])(?:\+?1[.\- ])?[2-9]\d\d\.[2-9]\d\d\.\d{4}(?![\w]|\.\d)")
_PHONE_00 = re.compile(r"(?<![\w.\-])00(?:2[07]|3[0-469]|4[013-9]|5[1-8]|6[0-6]|8[1246]|9[0-58]|35[0-9]|37[0-9]|38[0-9]|42[013]|97[0-9])\d{7,11}(?![\w]|[.\-]\d)")
SERVICE = re.compile(r"^\D*(?:0800|0808|0900|0600|0700|116\d\d\d|(?:\+?1[\D]*)?8(?:00|88|77|66|55|44|33)(?=\D|\d{7}$))")
_EMAIL_WORDS = re.compile(r"(?i)(?<![\w.+\-])([\w][\w.+\-]{0,63}[ \t]*(?:\(at\)|\[at\]|\{at\}|<at>|\(ät\)|\(a\)|\[@\]|\(@\))[ \t]*[\w\-]+(?:[ \t]*(?:\.|\(dot\)|\[dot\]|\{dot\}|\(piste\)|\(punkt\))[ \t]*[\w\-]+)+)")
_EMAIL_SPELT = re.compile(r"(?i)(?<![\w.+\-])([\w][\w.+\-]{0,63} (?:at|miuku|ät|arroba|chiocciola) (?!(?:dot|this|that|the|some|any|which|what|a|one|every|each|no|same|its|our|your) )[\w\-]+(?: (?:dot|piste|punkt|punto|point) (?!dot\b)[\w\-]+)+)(?![\w])")
_EMAIL_BIG_AT = re.compile(r"(?<![\w.+\-])([a-z0-9][\w.+\-]{1,63}[ ]AT[ ][a-z0-9][\w\-]*(?:\.[a-z0-9\-]+)*\.[a-z]{2,10})(?![\w])")
_GPS_COMMAS = re.compile(r"(?<![\w,.])(-?\d{1,2},\d{4,8}[ ]?[ ;/][ ]?-?\d{1,3},\d{4,8})(?![\w,])")
_ANSWER = re.compile(r"(?i)(?:answer to (?:the|my) (?:security|secret) question|security answer|secret answer|(?:mother['’]?s )?maiden name|äidin tyttönimi|name of my first pet|turvakysymyksen vastaus)[ ]?(?:is|was|on|[:=])[ ]?[\"']?([^\s\"'.,;]{2,40})")
_EMAIL_ANY = re.compile(r"(?<![\w.+\-@])([\w][\w.%+\-]{0,63}@(?:[\w](?:[\w\-]{0,61}[\w])?\.)+[^\W\d_]{2,24})(?![\w\-])")

# ---- names, where the form of the text says that it is one
_NAME = r"[A-ZÅÄÖÆØÜÉ][\w'’\-]+(?:[ ](?:(?:von|van|der|den|de|di|da|do|la|le|af|zu|ter|bin|al|av|du)[ ]){0,2}[A-ZÅÄÖÆØÜÉ][\w'’\-]*\.?){1,3}"
_ONE_NAME = r"[A-ZÅÄÖÆØÜÉ][a-zåäöæøüéß'’\-]+"
_NAMES = [
    re.compile(rf"(?<![\w])[\"']?({_NAME})[\"']?[ ]?[<(][^\s<>()@]{{1,64}}@[^\s<>()]+[>)]"),
    re.compile(rf"(?im)^[ \t>*\-]*(?:From|To|Cc|Bcc|Reply-To|Author|Committer|Signed-off-by|Reviewed-by|Co-authored-by|Attendees?|Contact|(?:Full[ ])?Name|Customer|Patient|Tenant|Recipient|Nimi|Asiakas|Potilas|Från|Till|Von|An|Kunde|Nom)"
               rf"[ \t]*:[ \t]*[\"']?(?-i:({_NAME}))"),
    re.compile(rf"\b(?:Dear|Hi|Hello|Hey|Hei|Moi|Terve|Hyvä|Hej|Hallo|Lieber?|Cher|Chère|Bonjour|Hola|Querid[oa]|Ciao|Car[oa])[ ](?:(?:Mr|Mrs|Ms|Miss|Dr|Prof|Herr|Frau|Herra|Rouva|Señora?|Monsieur|Madame)\.?[ ])?"
               rf"({_ONE_NAME}(?:[ ]{_ONE_NAME}){{0,2}})[ ]?(?=[,!:\n]|$)"),
    re.compile(rf"(?i:regards|sincerely|cheers|yours truly|many thanks|terveisin|terv\.?|hälsningar|mvh|grüßen|grüße|cordialement|saludos|atentamente),?[ ]*\r?\n\s{{0,4}}({_ONE_NAME}(?:[ ]{_ONE_NAME}){{0,2}})(?=\s|$)"),
    re.compile(rf"(?i:user\.name|author|maintainer|owner|full_?name|display_?name|real_?name|first_?name|last_?name|given_?name|surname|sukunimi|etunimi|koko_nimi)[\"']?[ \t]*(?:[:=]|[ ])[ \t]*[\"']({_ONE_NAME}(?:[ ]{_ONE_NAME}){{0,3}})[\"']"),
    re.compile(rf"(?i:my name is|my name[’']s|name is|i am called|nimeni on|jag heter|mitt namn är|ich hei(?:ß|ss)e|mein name ist|je m[’']appelle|me llamo|mi chiamo|meu nome é)[ ]({_ONE_NAME}(?:[ ]{_ONE_NAME}){{0,2}})(?![\w])")]
_NOT_NAMES = frozenset("""all team sir madam everyone everybody there claude chatgpt gpt world assistant friend friends folks guys support customer user admin dear both again you home github google microsoft apple anthropic
    openai gemini copilot siri alexa sara's reader colleagues mom dad mum santa kaikki alla zusammen tous todos inc ltd llc gmbh oy ab corporation foundation community contributors project the""".split())
# "- name: Install Poetry", "Dear Hiring Manager", "Author: Marketing Department": steps of a program, products and offices, not people
_NOT_NAMES |= frozenset("""install set setup run build check checkout deploy upload download test tests create update upgrade configure publish login start stop enable disable copy add remove restart ensure get fetch generate cache
    lint push pull release use print verify wait load save show send make clone compile bundle delete clean initialize validate apply ensure prepare export import sync scan sign tag notify trigger execute
    mac macbook imac big small visual studio code linux windows macos android ios server service services client image images docker kubernetes python java javascript node ruby rust golang terraform ansible jenkins postgres database
    manager hiring recruiter committee editor department dept team teams office officer staff owners marketing sales engineering finance operations platform product products project projects program
    dashboard panel page pipeline workflow job jobs report reports quarterly annual monthly weekly daily app application library framework package module plugin template example sample default
    system network cloud storage security customer customers client clients company corp corporation limited ltd group bank university school hospital institute association society agency
    services solutions software technologies technology systems labs studio studios media press news magazine journal blog official admin administrator bot automation unknown anonymous various authors""".split())
_LOGIN_NAMES = [re.compile(r"\b[ug]id=\d+\(([\w.\-]{2,40})\)"), re.compile(r"(?m)^[dlbcps\-][rwxsStT\-]{9}[.+@]?[ ]+\d+[ ]+([\w.\-]{2,40})[ ]+[\w.\-]+[ ]+\d"),
                re.compile(r"\b(?:adduser|useradd|deluser|userdel|usermod|passwd|chage)[ ](?:-{1,2}[\w\-]+(?:[ =](?!\w+$)[^\s\-]\S*)?[ ])*([a-z][\w.\-]{1,31})(?=[ ]*(?:$|[\n;&|]))")]
_SYSTEM_USERS = frozenset("""root staff wheel daemon bin sys nobody admin systemd www-data mail news backup man games lp sync postgres mysql redis mqtt mosquitto ubuntu debian pi user users everyone com nogroup
    messagebus sshd docker node app command name username someuser newuser myuser foo bar""".split())
_SHARE_LINKS = re.compile(r"(?i)https?://(?:hooks\.zapier\.com/hooks/|maker\.ifttt\.com/|(?:maps\.app\.)?goo\.gl/(?:maps/)?|1drv\.ms/|(?:www\.)?dropbox\.com/(?:s|scl|sh)/|we\.tl/|api\.telegram\.org/bot|calendar\.google\.com/calendar/ical/|"
                          r"[\w\-]+\.webhook\.office\.com/|wa\.me/|chat\.whatsapp\.com/|discord\.gg/|(?:www\.)?icloud\.com/[\w\-]+/|photos\.app\.goo\.gl/|ntfy\.sh/)([^\s\"'<>)]{4,400})")

# ---- names people give themselves, and devices named after them
_HANDLE = re.compile(r"(?i)\b(?:skype|telegram|twitter|instagram|insta|discord|snapchat|snap|facebook|tiktok|mastodon|wechat|threema|irc|xbox|psn|gamertag|nickname)\b(?:[ ](?:id|nick|name|user|username|is|handle)){0,2}[ :=]{1,3}@?"
                     r"((?=[\w.\-#]*[A-Za-z])[\w][\w.\-#]{3,40})(?![\w(/])")
_PROFILE = re.compile(r"(?i)\b(?:linkedin\.com/in|facebook\.com|instagram\.com|tiktok\.com|(?:twitter|x)\.com|t\.me|snapchat\.com/add|strava\.com/athletes|medium\.com|youtube\.com)/@?((?!(?:watch|embed|share|sharer|intent|home|login|search|explore|channel|"
                      r"playlist|results|help|about|legal|policies|groups|events|pages|hashtag|i|p|reel|company)\b)[\w][\w.\-%]{2,80})")
_OWNER = re.compile(r"(?<![\w])([A-ZÅÄÖ][a-zåäöéü]{2,20})['’]s?[ ](?:MacBook|iPhone|iPad|iMac|Mac|PC|Phone|phone|Laptop|laptop|Pixel|Galaxy|Watch|watch|AirPods|Kindle|Tablet|tablet|Computer|computer|TV)(?![\w])")
_OWNER_ID = re.compile(r"(?i)(?<![\w.\-])([a-zåäö]{3,20}?)s?[\-_](?:iphone|ipad|imac|macbook(?:[\-_]?(?:pro|air))?|mbp|laptop|airpods)(?![a-z])")
_NOBODY = frozenset("""my your our the this new old work home test demo living kitchen bedroom office kids guest family spare main second first gaming dev server shared public apple google samsung sony android ios
    a an any some every each child user admin default local remote smart it there here that what who let one everyone somebody company school business travel backup find lost missing buy best""".split())

# ---- addresses of streets: the word for "street" and a number beside it
_STREET = [
    re.compile(r"(?<![\w])((?:[A-ZÅÄÖÆØÜ][\w\-]*[ ]){0,2}[A-ZÅÄÖÆØÜ][\w\-]*(?:tie|katu|kuja|polku|väylä|raitti|kaari|aukio|tori|ranta|rinne|mäki|penger|bulevardi|vägen|gatan|gränden?|stigen|backen|torget|gata|vej|gade|"
               r"veien|vegen|gaten|straße|strasse|str\.|weg|allee|platz|gasse|damm|ufer|laan|straat|plein)[ ]\d{1,3}(?:[ ]?[A-Za-z](?![\w]))?(?:[ ]?(?:as\.?[ ]?)?\d{1,3}(?![\w.,]\d))?"
               r"(?:,?[ ](?:[A-Z]{1,2}-)?\d{4,5}[ ][A-ZÅÄÖ][\w\-]+)?)"),
    re.compile(r"(?<![\w])(\d{1,5}[A-Za-z]?,?[ ](?:(?:North|South|East|West|N\.?|S\.?|E\.?|W\.?)[ ])?(?:[A-Z][\w'’\-]*[ ]){1,3}(?:Street|St|Road|Rd|Avenue|Ave|Lane|Ln|Drive|Dr|Court|Ct|Boulevard|Blvd|Way|Close|Crescent|"
               r"Terrace|Place|Square|Gardens|Grove|Hill|Row|Mews|Park|Highway|Hwy|Parkway|Pkwy)(?![\w])\.?(?:,?[ ](?:Apt|Apartment|Unit|Suite|Flat|#)\.?[ ]?\w{1,6})?)"),
    re.compile(r"(?<![\w])((?:[A-Z][a-z'’\-]+[ ]){1,2}(?:Street|Road|Avenue|Lane|Drive|Boulevard|Crescent|Terrace|Close|Grove)[ ]\d{1,3}[A-Za-z]?)(?![\w]|[.,]\d)"),
    re.compile(r"(?<![\w])(\d{1,4}(?:[ ]?(?:bis|ter))?,?[ ](?:rue|avenue|av\.|boulevard|bd|chemin|place|quai|impasse|allée|route)[ ](?:(?:de|du|des|la|le|les)[ ]|l['’]|d['’])*[A-ZÀ-Ý][\w'’\-]*(?:[ ][A-ZÀ-Ý][\w'’\-]*){0,3}(?:,?[ ]\d{5}[ ][A-ZÀ-Ý][\w\-]+)?)"),
    re.compile(r"(?<![\w])((?:P\.?[ ]?O\.?[ ]?Box|Postbox|Postboks|Postfach|Apartado|PL)[ ]\d{1,6}(?:,?[ ]\d{4,5}[ ][A-ZÅÄÖ][\w\-]+)?)(?![\w])"),
    re.compile(r"(?<![\w])((?:[Rr]ue|[Aa]venue|[Bb]oulevard|[Cc]hemin|[Vv]ia|[Vv]iale|[Pp]iazza|[Cc]orso|[Cc]alle|C/|[Aa]venida|[Pp]laza|[Pp]aseo|[Rr]ua|[Pp]raça|[Tt]ravessa|ul\.|ulica|улица|ул\.)[ ]?(?:(?:de|du|des|la|le|les|della|del|dei|di|do|da|dos)[ ]|l['’])*"
               r"[A-ZÀ-ÝА-Я][\w'’\-]*(?:[ ][A-ZÀ-Ýa-zà-ÿА-Яа-я][\w'’\-]*){0,3},?[ ]\d{1,4}(?![\w]*\d))")]
_UK_POSTCODE = re.compile(r"(?<![\w\-])(?:[A-Z]{1,2}\d[A-Z\d]?)[ ]\d[ABD-HJLNP-UW-Z]{2}(?![\w\-])")
_NAME_AND_DAY = re.compile(r"(?:[A-ZÅÄÖ][a-zåäöé\-]+[ ]){1,2}[A-ZÅÄÖ][a-zåäöé\-]+,?[ ](?:\(|b\.[ ]?|s\.[ ]?|\*[ ]?)?(\d{1,2}[./]\d{1,2}[./](?:19[2-9]\d|200\d|201\d))(?!\d)")

# ---- places
_GPS_WORDS = re.compile(r"(?i)\blat(?:itude)?\b[ \t:=]*(-?\d{1,2}\.\d{2,15})[ \t,;/]{1,4}(?:lon|lng|long|longitude)\b[ \t:=]*(-?\d{1,3}\.\d{2,15})")
_GRID = re.compile(r"(?i)\b(?:etrs(?:89)?(?:[\-/ ]?tm35(?:fin)?)?|tm35(?:fin)?|epsg:?[ ]?3067|kkj|ykj|sweref(?:[ ]?99)?(?:[ ]?tm)?|utm(?:[ ]?zone)?(?:[ ]?\d\d[ ]?[a-z]?)?)\b[^\n\d]{0,12}(\d{6,7}(?:\.\d+)?[ ,;/]{1,3}[EN]?[ ]?\d{6,7}(?:\.\d+)?)(?!\d)")
_STEAM = re.compile(r"(?<!\d)7656119\d{10}(?!\d)|\bSTEAM_[01]:[01]:\d{4,12}\b|\[U:1:\d{4,12}\]")
_WKT = re.compile(r"(?i)\bPOINT[ ]?(?:Z[ ]?)?\([ ]?(-?\d{1,3}\.\d{2,15}[ ]-?\d{1,3}\.\d{2,15})")
_PLUS_CODE = re.compile(r"(?<![\w+])[23456789CFGHJMPQRVWX]{8}\+[23456789CFGHJMPQRVWX]{2,3}(?![\w+])|(?i:plus[ ]?code)[ :]*[23456789CFGHJMPQRVWX]{4}\+[23456789CFGHJMPQRVWX]{2,3}(?![\w+])")
_THREE_WORDS = re.compile(r"(?<![\w:/])///([a-z]{3,20}\.[a-z]{3,20}\.[a-z]{3,20})(?![\w.])")
_NUM = r"-?\d{1,3}\.\d"
_GPS_NE = re.compile(r"(\d{1,2}\.\d{2,15}[ ]?°?[ ]?[NS]\b[ ,;/]{0,3}\d{1,3}\.\d{2,15}[ ]?°?[ ]?[EWO]\b|\b[NS][ ]?\d{1,2}\.\d{2,15}[ ]?°?[ ,;/]{1,3}[EWO][ ]?\d{1,3}\.\d{2,15}[ ]?°?)")
_GPS_MINUTES = re.compile(r"(\b[NS]?[ ]?\d{1,2}[ ]?°[ ]?\d{1,2}\.\d{1,6}[ ]?['′][ ]?[NS]?[ ,;/]{0,3}[EWO]?[ ]?\d{1,3}[ ]?°[ ]?\d{1,2}\.\d{1,6}[ ]?['′][ ]?[EWO]?)")
_GPS_HOME = re.compile(rf"(?i)\b(?:home|house|cottage|cabin|we live|i live|lives?|address|location|located|koti|kotona|mökki|asun|asuu|hem|bor|wohn\w*|zuhause|parked|sijain\w+){_BLANK}*[^\n\d]{{0,24}}?"
                       rf"({_NUM}\d{{1,14}}{_BLANK}*[,;/ ]{_BLANK}*{_NUM}\d{{1,14}})(?![\w]|\.\d)")
_GPS_LINK = re.compile(rf"(?i)(?:[?&](?:q|ll|sll|cbll|center|destination|origin|daddr|saddr|query|to|from|lat_?lng|viewpoint|point|pt|loc)=(?:loc:)?|/@|/place/|/dir/|\bgeo:|/maps/(?:search/)?|#map=\d+/)"
                       rf"({_NUM}\d*(?:,|%2C|\+|/|,\+|,%20)-?\d{{1,3}}\.\d+)")
_GPS_LATLON = re.compile(r"(?i)[?&](?:lat|latitude|mlat)=(-?\d{1,3}\.\d+)&(?:[^\s&]{0,20}&){0,2}(?:lon|lng|long|longitude|mlon)=(-?\d{1,3}\.\d+)")
_MAC_PLAIN = re.compile(r"(?i)\b(?:mac(?:[ _\-]?addr(?:ess)?)?|bssid|hwaddr|ethernet|wlan|bluetooth|ble|device)\b[^\n0-9a-f:]{0,3}[:= ]{0,3}(?:is[ ])?[\"']?([0-9a-f]{12})(?![0-9a-z])")
_HOME_FOLDER = re.compile(r"(?i)(?:(?<![\w.])(?-i:/Users/|/home/)|(?<=file://)(?-i:/Users/|/home/)|\b[A-Z]:\\{1,4}(?:Users|Documents and Settings)\\{1,4}|\\Users\\)([^/\\\s\"'`<>|:*?$%{}()\[\],;]{2,40})(?=[/\\\s\"'`<>:,;)]|\.?$)")
_HOME_FOLDER_BLANK = re.compile(r"(?i)(?:\b[A-Z]:\\{1,4}(?:Users|Documents and Settings)|\\Users)\\{1,4}([^/\\\r\n\"'`<>|:*?$%{}]{1,40}[ ][^/\\\r\n\"'`<>|:*?$%{}]{1,40})(?=\\)")      # C:\Users\Matti Virtanen\
GENERIC_FOLDERS = frozenset("""shared public default administrator admin user users username you yourname your_username your-username me name root guest runner runneradmin ubuntu debian pi node vscode
    app dev developer docker homeassistant hass ha test tester demo example git jenkins vagrant ec2-user azureuser codespace somebody someone foo bar linuxbrew homebrew opc centos fedora
    appuser nonroot nobody service deploy www www-data container""".split())


def find(text):
    out = []

    def add(m, kind, source, group=0):
        a, b = m.span(group)
        while b > a and text[b - 1] in " .,;-/(":
            b -= 1
        if b > a:
            out.append((a, b, kind, "personal:" + source))

    low = text.lower()

    def has(*words):                                       # much faster than a pattern
        return any(w in low for w in words)

    if any(c.isdigit() for c in text):
        for m in _SSN.finditer(text):
            add(m, "secret", "us_ssn")
        for m in _SWEDISH.finditer(text):
            d = re.sub(r"\D", "", m.group(0))[-10:]
            if _date(m.group(2), m.group(1)) and _luhn(d):
                add(m, "secret", "personnummer")
        for m in _NINO.finditer(text):
            add(m, "secret", "uk_nino")
        for m in _ITALIAN.finditer(text):
            add(m, "secret", "codice_fiscale")
        for m in _SPANISH.finditer(text):
            n = int({"X": "0", "Y": "1", "Z": "2", "": ""}[m.group(1)] + m.group(2))
            if len(m.group(1) + m.group(2)) == 8 and "TRWAGMYFPDXBNJZSQVHLCKE"[n % 23] == m.group(3):
                add(m, "secret", "spanish_id")
        for m in _BRAZILIAN.finditer(text):
            add(m, "secret", "cpf")
        for m in _FRENCH.finditer(text):
            d = re.sub(r"\s", "", m.group(0)).replace("2A", "19").replace("2B", "18")
            if d.isdigit() and 97 - int(d[:13]) % 97 == int(d[13:]):
                add(m, "secret", "french_nir")
        for rx, name, words in (
                (_FINNISH_NAMED, "identity_code", ("hetu", "henkil", "sotu")), (_SSN_NAMED, "us_ssn", ("ssn", "social")), (_SWEDISH_NAMED, "personnummer", ("personn", "samordn")), (_DANISH, "cpr", ("cpr",)),
                (_NORWEGIAN, "fodselsnummer", ("fødsel", "personnummer", "nr")), (_GERMAN_TAX, "steuer_id", ("steuer", "idnr", "tax id", "tin")),
                (_NINO_NAMED, "uk_nino", ("ni", "n.i", "national ins")), (_CVV, "card_code", ("cv", "cid", "card", "security")),
                (_ACCOUNT, "account", ("account", "acct", "a/c", "konto", "tili", "routing", "aba", "sort", "compte", "cuenta")), (_VIN, "vin", ("vin", "chassis", "valmiste", "fahrgest")),
                (_BORN, "birth_date", ("born", "birth", "dob", "d.o.b", "synt", "född", "født", "födel", "geb", "né", "nacid", "nacim", "nascid", "nat", "род")),
                (_PLATE, "plate", ("plate", "registr", "rek", "regn", "kennz", "nummernsch", "plaque", "matr", "targa", "car", "van", "truck", "motorb", "auto", "bil", "wagen"))):
            for m in rx.finditer(text) if has(*words) else ():
                if name == "account" and (re.match(r"(?:19|20)\d\d-\d\d-\d\d", m.group(1)) or telling.counted(text, m.end(1))):
                    continue
                if name != "card_code" or not m.group(0).lower().startswith("cid") or has("card", "amex", "expir", "cvv", "cvc"):
                    add(m, "secret", name, 1)
        for m in _NAMED.finditer(text) if has(*_NAMED_WORDS) else ():
            v = m.group(1)
            first = re.match(r"[A-Za-z0-9\-./]*(?: [A-Z0-9\-./]*\d[A-Z0-9\-./]*)*", v)      # up to the words that go on after it
            v = first.group(0) if first else v
            lead = re.match(r"(?:[A-Za-z]{1,14}[ ]+)+(?=\S*\d)", v)
            if lead and not lead.group(0).isupper():       # "the customer paid 12500 euros"; but "customer HUS 445566"
                continue
            if telling.counted(text, m.start(1) + len(v.rstrip(" .,;-/"))):
                continue
            if re.match(r"(?i)(?:sin|pan)\b", m.group(0)) and ("." in v or sum(c.isdigit() for c in v) < 9 and not re.match(r"(?i)[a-z]{5}\d{4}[a-z]$", v)):
                continue                                   # sin(0.785), pan 1024
            if sum(c.isdigit() for c in v) >= 4 and not re.fullmatch(r"(?:19|20)\d\d(?:[\-./]\d\d?){0,2}", v):
                a = m.start(1)
                out.append((a, a + len(v.rstrip(" .,;-/")), "secret", "personal:named_number"))
        if "/" in text and _CARD_WORD.search(text):
            for m in _EXPIRES.finditer(text):
                add(m, "secret", "card_expiry", 1)
        for m in _PIN3.finditer(text) if "pin" in low else ():
            if not _BOARD.search(text[max(0, m.start() - 200):m.end() + 200]):
                add(m, "secret", "pin", 1)
        for m in _CARD_DOTS.finditer(text):
            if _luhn(re.sub(r"\D", "", m.group(0))):
                add(m, "card", "card_dots")
        for m in _PHONE_DOTS.finditer(text):
            if not SERVICE.match(m.group(0)):
                add(m, "phone", "phone_dots")
        for m in _PHONE_00.finditer(text):
            add(m, "phone", "phone_00")
        for m in _PHONE_NAMED.finditer(text):
            d = re.sub(r"\D", "", m.group(1))
            if 7 <= len(d) <= 15 and len(set(d)) >= 3 and not SERVICE.match(m.group(1)) and not re.match(r"^(?:19|20)\d\d[\-./]\d\d?[\-./]\d\d?", m.group(1)):
                add(m, "phone", "phone_named", 1)
        for rx in (_GPS_NE, _GPS_COMMAS, _GPS_MINUTES, _GPS_HOME, _GPS_LINK):
            for m in rx.finditer(text):
                if rx is _GPS_HOME and all(abs(float(x)) <= 1 for x in re.findall(_NUM + r"\d*", m.group(1))[:2]):
                    continue                               # "location: 0.25, 0.75 of the width"
                add(m, "gps", "place", 1)
        for rx in (_GPS_LATLON, _GPS_WORDS):
            for m in rx.finditer(text):
                add(m, "gps", "place", 1)
                add(m, "gps", "place", 2)
        for m in _WKT.finditer(text) if "point" in low else ():
            add(m, "gps", "place", 1)
        for m in _GRID.finditer(text):
            add(m, "gps", "map_grid", 1)
        for m in _STEAM.finditer(text):
            add(m, "structured", "steam_id")
        for m in _PLUS_CODE.finditer(text) if "+" in text else ():
            add(m, "gps", "plus_code")
        streets = []
        for rx in _STREET:
            for m in rx.finditer(text):
                if _NO_STREET.match(m.group(1)) or _PART_OF_A_TEXT.search(text[max(0, m.start(1) - 12):m.start(1)]) or telling.counted(text, m.end(1)):
                    continue
                streets.append(m.end(1))
                add(m, "address", "street", 1)
        for m in _UK_POSTCODE.finditer(text):
            if _MEMORY.match(m.group(0)) and not any(0 <= m.start() - s <= 40 for s in streets):
                continue
            add(m, "address", "postcode")
        for m in _NAME_AND_DAY.finditer(text):
            add(m, "secret", "birth_date", 1)
        for m in _MAC_PLAIN.finditer(text) if has("mac", "bssid", "hwaddr", "ethernet", "wlan", "bluetooth", "ble", "device") else ():
            if re.search(r"\d", m.group(1)) and (re.search(r"(?i)[a-f]", m.group(1)) or "mac" in m.group(0).lower()):
                add(m, "mac", "mac_plain", 1)
    for rx, possible in ((_EMAIL_WORDS, has("(", "[", "{", "<at")), (_EMAIL_BIG_AT, " AT " in text), (_EMAIL_SPELT, has(" dot ", " piste ", " punkt ", " punto ", " point ")),
                         (_EMAIL_ANY, "@" in text and not text.isascii())):
        for m in rx.finditer(text) if possible else ():
            if rx is not _EMAIL_ANY or not m.group(1).isascii():          # plain ones: sanitize._EMAIL with its exceptions
                add(m, "email", "email", 1)
    for n, rx in enumerate(_NAMES):
        for m in rx.finditer(text):
            words = re.findall(r"[^\W\d_][\w'’\-]*", m.group(1))
            if not any(w.lower() in _NOT_NAMES for w in words) and not all(w.isupper() for w in words) and smarthome.private_words(m.group(1)):
                add(m, "person", "name_in_its_place", 1)
    for rx in _LOGIN_NAMES if has("id=", "rwx", "rw-", "r--", "---", "user", "passwd", "chage") else ():
        for m in rx.finditer(text):
            if m.group(1).lower() not in _SYSTEM_USERS and not m.group(1).startswith("_"):
                add(m, "structured", "login_name", 1)
    for m in _ANSWER.finditer(text) if has("answer", "maiden", "tyttönimi", "first pet", "turvakys") else ():
        add(m, "secret", "security_answer", 1)
    for m in _SHARE_LINKS.finditer(text) if "://" in text else ():
        add(m, "secret", "share_link", 1)
    for m in _HANDLE.finditer(text) if has("skype", "telegr", "twitter", "insta", "discord", "snap", "facebook", "tiktok", "mastodon", "wechat", "threema", "irc", "matrix", "xbox", "psn", "gamertag", "nick", "handle") else ():
        v = m.group(1)
        if re.match(r"(?i)(?:bots?|api|app|web|sdk|react|story|client|webhook|login|oauth\d?|posts?|page|user|channel|group|message|dev|server)[\-_.]", v) and "@" not in m.group(0):
            continue                                       # "telegram bot_father", "facebook react-native"
        if re.search(r"[._\-#\d]|@", m.group(0)[len(m.group(0)) - len(v) - 1:]) and not re.search(r"\.(?:com|org|net|io|py|js|md|chat)$", v) and v.lower() not in _NOBODY:
            add(m, "structured", "handle", 1)
    for m in _PROFILE.finditer(text) if ".com/" in low or "t.me/" in low else ():
        add(m, "structured", "profile", 1)
    for rx in (_OWNER, _OWNER_ID):
        for m in rx.finditer(text) if has("mac", "phone", "pad", "pc", "laptop", "pixel", "galaxy", "watch", "airpods", "kindle", "tablet", "computer", "tv", "mbp") else ():
            if m.group(1).lower() not in _NOBODY:
                add(m, "person", "owner", 1)
    for m in _THREE_WORDS.finditer(text) if "///" in text else ():
        add(m, "gps", "three_words", 1)
    for m in _HOME_FOLDER_BLANK.finditer(text) if "\\" in text else ():
        if m.group(1).lower() not in ("all users", "default user"):
            add(m, "structured", "home_folder", 1)
    for m in _HOME_FOLDER.finditer(text):
        if m.group(1).lower() not in GENERIC_FOLDERS and not m.group(1).startswith(("_", ".", "__")):
            add(m, "structured", "home_folder", 1)
    return out


def lower_ibans(text):
    """[(start, the same in capitals)] of what looks like an IBAN in small letters; sanitize checks the sum."""
    return [(m.start(), m.group(0).upper()) for m in _IBAN_LOW.finditer(text) if not m.group(0).isupper()]
