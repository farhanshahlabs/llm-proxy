"""Words that tell that a secret follows, in many languages: "salasanani on X", "Mein Passwort ist X", "X is the wifi
password", "use 4471 for the front door". One table for all patterns, so that a language is added in one place.

A word that tells is not enough: "the password is wrong" holds no secret. So the value has to read like one
(sanitize._password_like), or, for a password made of ordinary words, the sentence has to say whose or what for it is
("my wifi password is ...") and the words must not be the ones people use to talk about passwords (_ABOUT).

find(text, password_like) -> [(start, end, source)], asks_for(text) -> "password" | "code" | None (does this text ask for
a secret, so that a short answer to it is one?). Standard library only.
"""
import re

# language -> (words for a password, words for a code that is a number, "is" in that language). Endings are part of the word.
WORDS = {
    "en": (r"pass(?:word|phrase|code|wd)s?|pwd|psk|(?:wi-?fi|network|wlan) key|pw|p/w|(?<=the )pass|(?<=and )pass|(?<=with )pass|(?<=[,/] )pass|pass(?=[ ](?:is|was)[ ])", r"(?:pin|door|gate|alarm|access|entry|garage|lock|safe|security|"
           r"building|keypad|unlock|disarm)(?:[ \-]?(?:code|number|pin))|pin|passcode|combination", r"is|was|=|reads|will be|became"),
    "fi": (r"(?:[a-zåäö]+[ \-]?)?(?:salasana|tunnussana)[a-zåäö]{0,8}|verkkoavai[mn][a-zåäö]{0,6}|wifi-?avai[mn][a-zåäö]{0,6}",
           r"(?:ovi|portti|hälytys|hälyttimen |oven |portin |pin-?|avain|summeri|turva|pääsy|lukko|kassakaapin |autotallin )koodi[a-zåäö]{0,6}|tunnusluku[a-zåäö]{0,5}", r"on|oli|=|ovat"),
    "sv": (r"l[öo]senord(?:et|en)?", r"(?:port|dörr|larm|pin-?|lås|grind|garage|säkerhets)?kod(?:en)?", r"är|ar|var|=|blev"),
    "no": (r"passord(?:et)?|adgangskode[nr]?|kodeord(?:et)?", r"(?:dør|port|alarm|pin-?|lås)kode[nr]?", r"er|var|="),
    "de": (r"(?:[a-zäöü]+-?)?(?:pass|kenn)w[oö]rt(?:er|es)?|wlan-?schlüssel", r"(?:tür|tor|alarm|zugangs|pin-?|haus|garagen)code|geheimzahl|geheimnummer", r"ist|war|lautet|heißt|="),
    "nl": (r"wachtwoord(?:en)?", r"(?:deur|poort|alarm|pin|toegangs)code", r"is|was|="),
    "fr": (r"mots? de passe|mdp|cl[ée] wi-?fi", r"code (?:de la porte|du portail|d[’']entrée|d[’']accès|de l[’']alarme|secret|pin)|digicode", r"est|était|c[’']est|="),
    "es": (r"contrase[ñn]as?|clave(?: (?:de acceso|del? wi-?fi))?", r"c[óo]digo (?:de la puerta|del portal|de la alarma|de acceso|pin)|pin", r"es|era|="),
    "pt": (r"senhas?|palavra-passe", r"c[óo]digo (?:da porta|do port[ãa]o|do alarme|de acesso)|pin", r"é|e|era|="),
    "it": (r"password|parola d[’']ordine|chiave wi-?fi", r"codice (?:della porta|del cancello|dell[’']allarme|di accesso|pin)|pin", r"è|e[’']|era|="),
    "pl": (r"has[łl]o", r"kod do (?:drzwi|bramy|alarmu)|pin", r"to|jest|brzmi|="),
    "cs": (r"heslo", r"k[óo]d (?:od|k) (?:dveř[íi]m?|bráně|alarmu)|pin", r"je|bylo|="),
    "hu": (r"jelsz[óo](?:m|d)?", r"(?:kapu|riaszt[óo]|pin-?)k[óo]d", r"a|az|="),
    "et": (r"parool[a-z]{0,3}|salas[õo]na", r"(?:ukse|v[äa]rava|alarmi|pin-?)kood", r"on|oli|="),
    "tr": (r"[şs]ifre(?:m|si|niz)?|parola(?:m|s[ıi])?", r"kap[ıi] kodu|alarm kodu|pin kodu", r"=|olarak"),
    "ro": (r"parol[ăa]", r"codul (?:ușii|por[țt]ii|alarmei)|pin", r"este|e|="),
    "ru": (r"парол[а-я]{0,3}", r"код (?:от|для|двери|домофона|ворот)[а-я ]{0,20}|пин-?код", r"это|—|-|="),
    "uk": (r"парол[а-яіїє]{0,3}", r"код (?:від|для|дверей)[а-яіїє ]{0,20}", r"це|—|-|="),
    "el": (r"κωδικ[όο][ςσ]?(?: πρόσβασης)?", r"κωδικός (?:πόρτας|συναγερμού)", r"είναι|ειναι|="),
    "ar": (r"كلمة (?:المرور|السر)(?: الخاصة بي)?", r"رمز (?:الباب|الدخول|الإنذار)", r"هي|هو|="),
    "fa": (r"رمز عبور|گذرواژه", r"رمز در|کد در", r"است|="),
    "he": (r"ה?סי?סמ[הא]", r"קוד (?:הדלת|הכניסה|האזעקה)", r"היא|הוא|="),
    "hi": (r"पासवर्ड", r"दरवाज़े का कोड", r"है|="),
}
# Written without blanks between the words.
CJK = (r"密码|密碼|口令|パスワード|暗証番号|비밀번호|암호", r"(?:是|为|為|は|は、|는|은|이|=|:|：|\s){0,4}")

_BARE = r"([^\s\"'`“”„«»<>()\[\]{},;]{4,64})"
_VALUE = r"[\"'`“”„«(]*" + _BARE
_LETTER = r"[^\W\d_]"


def _rx(words, gap, is_, value):
    return re.compile(rf"(?i)(?<!{_LETTER})(?:{words})(?!{_LETTER}){gap}(?:[ \t]*(?:[:=]>?|->|→|\?)[ \t]*|[ \t]+[\-–—/|][ \t]+|['’]s[ \t]+|[ \t]+(?:{is_})[ \t]*:?[ \t]+){value}")


_GAP = r"(?:[ \t]+[^\s:=.;,]{1,24}){0,4}?"
_PASSWORDS = [(_rx(w, _GAP, i, _VALUE), re.compile(rf"(?i)(?<!{_LETTER})(?:{w})[ \t]+{_VALUE}")) for w, _c, i in WORDS.values()]
_CODES = [_rx(c, _GAP, i, r"[\"'`]*(\d{3,8})(?![\d\w]|[.,:/\-]\d)") for _w, c, i in WORDS.values()]
_CODE_BELOW = [re.compile(rf"(?im)^[ \t]*(?:[^\s:]+[ \t]+){{0,2}}(?:{c})[ \t]*:?[ \t]*\r?\n[ \t]*(\d{{3,8}})[ \t]*\r?$") for _w, c, _i in WORDS.values()]
_PASSWORD_CJK = re.compile(rf"(?:{CJK[0]}){CJK[1]}([!-~]{{4,64}})")
# "Sunflower77x is the wifi password", "Kesakuu24 on salasana"
# (The value begins at the first of its quotes, or right behind one: beginning at each quote of a long row would take minutes.)
_BEFORE = [re.compile(rf"(?i)(?:(?<!\S)[\"'`“”„«(]*|(?<=[\"'`“”„«(])){_BARE}[\"'`]?[ \t]+(?:{i})[ \t]+(?:[^\s:=.;,]{{1,16}}[ \t]+){{0,3}}?(?:{w})(?!{_LETTER})")
           for w, _c, i in WORDS.values()]

# "use 4471 for the front door", "4471 opens the gate", "press 4471# at the gate"
# A number that only counts or measures: "1500 lines", "costs 1200 euros", "Kauppakatu 5 metrin".
COUNTS = re.compile(r"(?i)[ \t\u00a0]?(?:%|€|\$|£|°|(?:lines?|rows?|columns?|cols|tests?|files?|bytes?|bits?|characters?|chars|tokens?|words?|pages?|items?|points?|times|percent|euros?|eur|usd|gbp|sek|dollars?|pounds?|"
                    r"cents?|users?|people|persons?|customers?|requests?|connections?|calls|messages?|entries|records?|years?|months?|weeks?|days?|hours?|hrs?|minutes?|mins?|seconds?|secs?|baud|rpm|dpi|fps|bpm|"
                    r"ms|px|v|w|kb|mb|gb|tb|kib|mib|gib|mm|cm|km|kg|hz|khz|mhz|ghz|kwh|wh|kw|mah|metres?|meters?|miles|litres?|liters?|kilometri\w*|metri\w*|rivi\w*|euroa|kertaa|kappaletta|kpl|tuntia|"
                    r"minuuttia|sekuntia|vuotta|prosenttia|rader|kronor|zeilen|uhr|mal|jahre|stunden|lignes|heures|años|líneas)(?![^\W_]))")
# Names of methods, formats and programs, and words that describe a value or stand in for one: never the value itself.
TECHNICAL = re.compile(r"(?i)^(?:(?:pbkdf2|hmac|sha-?\d|aes-?\d|rsa-?\d|[hrep]s(?:256|384|512)|ecdsa|x86|x64|amd64|arm64|armv\d|aarch64|utf-?\d|latin-?\d|oauth|saml|openid|kerberos|tls-?v?\d|ssl-?v?\d|wpa\d|"
                       r"802\.1\d*|\d+base-?t|bluetooth|websockets?|bcrypt|argon2|scrypt|base(?:32|58|64)|x509|ed25519|ssh-(?:rsa|dss|ed25519|ecdsa)|iso-?\d|python-?\d|node-?\d|html5|css3|es\d|http/?\d)(?![a-z]{4})[\w.+/\-]*|"
                       r"[a-z]+-(?:sensitive|insensitive|encoded|encrypted|hashed|signed|based|only|protected|specific|generated|separated|dependent|free|safe|less|driven|readable)|"
                       r"(?:base|sha|md|aes|utf)-?\d+-[a-z]+|\d{4}-\d\d-\d\d(?:-[a-z]+)?|"
                       r"(?:your|my|the|some|insert|enter|paste|replace)[_\-](?:[a-z]+[_\-])*(?:key|token|secret|password|value|here|id)(?:[_\-](?:here|value|goes[_\-]here))?|<[^>]*>|:[a-z]+(?:_[a-z]+)*)$")
# postgres:16.4-alpine, ubuntu:24.04: a version, not the password of the user postgres
_IMAGE_TAG = re.compile(r"(?i)^v?\d+(?:\.\d+)*(?:-(?:alpine|slim|bookworm|bullseye|buster|trixie|jammy|noble|focal|management|rc|beta|alpha|lts|latest)[\d.]*)*$")

_PLACE = r"(?:door|gate|alarm|lock|garage|safe|entrance|building|keypad|porch|house|shed|locker|ovi|ovelle|oveen|portti|portille|get[ ]in|hälytin|dörren|porten|larmet|tür|tor)"
_CODE_USE = [
    re.compile(rf"(?i)\b(?:use|enter|type|press|dial|punch in|key in|näppäile|syötä|slå|tryck|tippe|tapez|marca|digita)[ \t]+(?:the[ \t]+|code[ \t]+)*[*#]?(\d{{4,8}})[*#]?"
               rf"[ \t]+(?:for|to|at|on|in|i|på|an|für|pour|en|para|per)?[ \t]*(?:[^\s.,;]{{1,14}}[ \t]+){{0,4}}?{_PLACE}\b"),
    re.compile(rf"(?i)(?<![\w.,\-/])(\d{{4,8}})[#*]?[ \t]+(?:opens|unlocks|disarms|avaa|öppnar|öffnet)[ \t]+(?:[^\s.,;]{{1,14}}[ \t]+){{0,3}}?{_PLACE}\b"),
    re.compile(rf"(?i)\b{_PLACE}[ \t]+(?:opens|unlocks|avautuu)[ \t]+(?:with|by|koodilla)[ \t]+(?:code[ \t]+)?(\d{{4,8}})\b"),
]
_DOOR = r"(?:(?:front|back|side|main|garage|cellar|street|outer|inner)[ ]door|door|gate|alarm|garage|lock(?:er|box)?|safe|keypad|ovi|etuovi|takaovi|portti|hälytin|autotalli|ytterdörren|dörren|porten|larmet|haustür|tor|tür)(?:[ ](?:remote|opener|panel|system))?"
_CODE_USE += [
    # "the code to the front door changed, now it's 9914", "PIN for my card 9914", "2FA code 482913", "ovikoodi 9914"
    re.compile(rf"(?i)(?<![\w\-])(?:code|koodi|kod|koden)[ ](?:to|for|of|on|till|zum|zur|für)[ ][^\n.;:\d]{{0,30}}?{_DOOR}\b[^\n.;\d]{{0,40}}?(\d{{4,8}})(?![\w]|[.,:/\-]\d)"),
    re.compile(r"(?i)(?<![\w\-])(?:(?:2fa|two[ \-]factor|2[ \-]step|room|mfa|otp|sms|totp|verification|security|one[ \-]time|single[ \-]use|activation|unlock|recovery|backup|access|entry|door|gate|alarm|login|confirmation|authentication|pairing|"
               r"card|bank|keypad|user|master|panel|installer|duress|sim|debit|credit|intercom|buzzer|voicemail|meeting|conference)[ ](?:code|pin|passcode)|pin(?:[ ]code)?|pinkoodi|ovikoodi|porttikoodi|hälytyskoodi|avainkoodi|tunnusluku|portkod(?:en)?|dörrkod(?:en)?|larmkod(?:en)?|türcode|geheimzahl|digicode)"
               r"(?:[ ](?:for|to|of|on|is|was)[ ](?:[^\s\d.;:]{1,14}[ ]){1,4}?|[ ]|[ ]?[#:=\-][ ]?)(\d{4,8})(?![\w]|[.,:/\-]\d)"),
    re.compile(r"(?i)\b(?:unlocks?|unlocked|opens?|avautuu|disarms?)[ ](?:with|by|using)[ ](?:the[ ])?(?:code[ ]|pin[ ])?(\d{4,8})(?![\w]|[.,:/\-]\d)"),
    re.compile(r"(?i)\b(?:digicode|code[ ]d[’']entrée|türcode|door[ ]code|ovikoodi|portkod)[ \t]*(?:is|est|ist|on|är|[:=])?[ \t]*((?=[\dA-Z]*\d)(?-i:[\dA-Z*#]{4,8}))(?![\w])"),
    re.compile(rf"(?i)(?<![\w\-]){_DOOR}\b[^\n.;\d]{{0,24}}?\b(?:it[’']s|it[ ]is|now|to)[ ](\d{{4,8}})(?![\w]|[.,:/\-]\d)"),        # "we changed the alarm, it's 5580 now"
    re.compile(rf"(?i)(?<![\w\-]){_DOOR}[ \t]*(?:(?:[:=#\-–]|is\b|on\b)[ \t]*[*#]?(\d{{4,8}})|[ ](?!(?:19|20)\d\d\b)(\d{{4,6}}))[*#]?(?![\w]|[.,:/\-]\d|[ ]?(?:mm|cm|m|kg|€|eur|usd|\$))"),
    re.compile(r"(?i)(?<![^\W\d_])(?:(?:ovi|portti|hälytys|avain|summeri|pin-?)?koodi(?:lla|n|na|ksi)?|puk[12]?|pin[12])(?:[ ][a-zåäö]{2,12}){0,2}(?:[ ]on)?[ ]?[:=]?[ ]?(\d{4,8})(?![\w]|[.,:/\-]\d)"),
    re.compile(r"(?i)\b(?:combination|combo|opens?[ ]with|yhdistelmä|safe[ ]code|lock[ ]code)\b[^\n\d]{0,24}(\d{1,2}(?:[ ]?[\-/ .][ ]?\d{1,2}){2,5})(?![\w]|[.\-]\d)"),
]
# Keys in groups: ABCD-1234-EFGH beside a word that says so; five groups of five are always one. Codes to get back in.
_GROUPS = [re.compile(r"(?i)\b(?:licen[cs]e|product|activation|registration|serial|cd|gift[ ]?card|voucher|redeem|software|steam|windows|office|pairing|setup|homekit|key|lisenssi\w*|avain)\b[^\n]{0,30}?(?<![\w\-])"
                      r"((?-i:[A-Z0-9]{3,8}(?:-[A-Z0-9]{3,8}){2,8}))(?![\w\-])"),
           re.compile(r"(?<![\w\-])([A-Z0-9]{5}(?:-[A-Z0-9]{5}){4})(?![\w\-])")]
_GROUPS += [re.compile(r"(?<![\w\-])(\d{5}(?:-\d{5}){4,7})(?![\w\-])"),                               # Z-Wave keys and DSK
            re.compile(r"(?i)\b(?:homekit|matter|setup|pairing|smart[ ]?home)\b[^\n\d]{0,24}(\d{3}-\d\d-\d{3}|\d{4}-\d{3}-\d{4}|\d{11})(?![\w\-])"),
            re.compile(r"(?<![\w])(MT:[A-Z0-9.\-]{15,40})(?![\w])")]
_SPARE = re.compile(r"(?i)\b(?:backup|recovery|one[ \-]time|emergency|scratch|varmuus)[ \-]?(?:codes?|koodit)\b[^\n\w]{0,4}\s{0,2}((?:(?=[^\s,;]*\d)[\w\-]{4,24}[ \t]*[,;\n]?[ \t]*\r?\n?[ \t]*){1,24})")
_BASE32 = re.compile(r"(?i)\b(?:totp|otp|2fa|mfa|authenticator|secret|seed|setup[ ]key)\b[^\n]{0,24}?(?<![\w])((?-i:[A-Z2-7]{4}[ ]?(?:[A-Z2-7]{4}[ ]?){2,14}[A-Z2-7]{1,4}))(?![\w])")
_SSID = re.compile(r"(?i)\b(?:ssid|wi-?fi[ ](?:name|network)|wlan[ ]name|network[ ]name|verkon[ ]nimi)[ \t]*(?:is|on|[:=])?[ \t]*[\"'“]([^\W_][^\"'”\n]{1,31})[\"'”]")
_NETRC = re.compile(r"(?i)\bmachine[ \t\r\n]+\S+[ \t\r\n]+login[ \t\r\n]+\S+[ \t\r\n]+password[ \t\r\n]+(\S+)")
_SEED = re.compile(r"(?i)\b(?:seed|mnemonic|recovery|backup|wallet|secret)[ \t]*(?:words?|phrase|seed|phrases)?\b[^\n:]{0,24}(?::|is|are|-|=)?\s{0,3}"
                   r"((?:(?:\d{1,2}[.)][ \t]*)?[a-z]{3,8}[ \t,\n]+){11,23}(?:\d{1,2}[.)][ \t]*)?[a-z]{3,8})(?![a-z])")

# A user and the password beside it: "username matti password kissa", "matti@posti.fi, Kissa99", "root:kissa99", "as admin with X"
_USER_WORD = r"(?:user(?:[ ]?name)?|login|account|id|tunnus|käyttäjä(?:tunnus|nimi)?|användar(?:namn|e)|benutzer(?:name)?|usuario|utilisateur|utente)"
_PASS_WORD = r"(?:password|passwd|pass|pwd|pw|passphrase|salasana|l[öo]senord|passwort|kennwort|contraseña|clave|mot de passe|mdp|senha|wachtwoord)"
_BESIDE = re.compile(rf"(?i)(?<![\w\-]){_USER_WORD}[ \t]*[:=]?[ \t]+[\"']?[^\s\"',;/]{{2,64}}[\"']?[ \t]*[,;/|]?[ \t]*(?:and[ ]|with[ ]|ja[ ]|och[ ]|und[ ]|y[ ]|et[ ])?(?:the[ ]|his[ ]|her[ ])?{_PASS_WORD}[ \t]*[:=]?[ \t]+"
                     r"(?:is[ ]|on[ ])?[\"'`]?([^\s\"'`,;]{4,64})")
_FROM_TO = re.compile(rf"(?i)\b{_PASS_WORD}[ ](?:from[ ][\"'`]?([^\s\"'`]{{4,64}})[\"'`]?[ ])?(?:to|into)[ ][\"'`]?([^\s\"'`]{{4,64}})")
_KEY_IS = re.compile(r"(?i)(?<![\w\-])(?:api|access|secret|auth(?:entication)?|private|master|encryption|license|licence)[ ]key[ \t]*(?:is[ \t]|was[ \t]|[:=])[ \t]*[\"'`]?([^\s\"'`,;]{8,200})")
_TOKEN_THEN = re.compile(r"(?i)(?<![\w\-])(?:token|secret|api[ _\-]?key)[ \t]+[\"'`]?((?=[^\s\"'`]*\d)(?=[^\s\"'`]*[A-Za-z])[A-Za-z0-9_\-.]{10,200}|GOCSPX-[\w\-]{4,})(?![\w(\[=])")
_PAIR = [re.compile(r"(?i)(?<![\w\-])u(?:ser)?[:=][ ]?\S{2,64}[ ,;]{1,3}p(?:w|ass)?[:=][ ]?([^\s\"'`,;]{4,64})"),
         re.compile(r"(?i)(?<![\w.+\-])[\w.+\-]{1,64}@[\w\-]+(?:\.[\w\-]+)+[\"']?[ \t]*(?:[,:;/|]|and|with|\t)[ \t]*[\"'`]?([^\s\"'`,;]{6,64})"),
         re.compile(r"(?i)(?<![\w./:\-])(?:root|admin|administrator|user|pi|guest|sa|postgres|oracle|ubuntu|hass)[ \t]?[:/][ \t]?([^\s\"'`,;/]{6,64})(?![\w/])"),
         re.compile(r"(?i)(?<![\w./:\-])(?:root|admin|administrator)[ ]((?=(?:[^\s\"'`,;/]*\d){3})[^\s\"'`,;/]{6,64})(?![\w/])"),
         re.compile(r"(?i)\b(?:credentials?|creds?|login|log[ ]?in|sign[ ]?in|tunnukset|logins?|zugangsdaten|identifiants)[ \t]*(?:[:=]|are|is)?[ \t]*[^\s/|,:]{2,64}(?:[ \t]*[/|,:][ \t]*|[ ](?:and|ja|och|und|y|et)[ ])([^\s\"'`,;]{6,64})"),
         re.compile(r"(?i)\b(?:as|user)[ \t]+\S{2,64}[ \t]+(?:with|using)[ \t]+(?:password[ \t]+)?([^\s\"'`,;]{6,64})"),
         re.compile(r"(?i)\b(?:log(?:ged)?[ ]?(?:in|on)|sign(?:ed)?[ ]?in|authenticate|unlock(?:s|ed)?|connect)[^\n.;]{0,40}?[ \t](?:with|using|by)[ \t]+(?:the[ \t]+)?(?:password[ \t]+)?([^\s\"'`,;]{6,64})"),
         re.compile(r"(?i)\b(?:echo|printf)[ \t]+(?:-n[ \t]+)?[\"']?([^\s\"'|]{4,64})[\"']?[ \t]*\|[ \t]*(?:sudo[ \t]+(?:-\w+[ \t]+)*-S|passwd|base64|docker[ \t]+login|cryptsetup|gpg)"),
         re.compile(r"(?i)\bnet[ \t]+use\b[^\n]{0,80}?\\\\[^\s]+[ \t]+([^\s/\"']{4,64})")]
_ANYTHING = 7          # number of the patterns above from which the value needs no special look

_PLACES_OF_SECRETS = [
    re.compile(r"(?im)^[ \t$>]*(?:ftp|lftp|sftp|telnet)[ \t]+(?:-\w+[ \t]+)*[\w\-]+(?:\.[\w\-]+)+(?:[ \t]+\d{2,5})?[ \t]+[\w.@\-]{2,64}[ \t]+([^\s\"'`]{4,64})[ \t]*$"),          # ftp host 21 user password
    re.compile(r"(?i)\b(?:echo|printf)[ \t]+(?:-\w[ \t]+)*[\"']?([^\s\"'|$]{4,64})[\"']?[ \t]*>>?[ \t]*[^\s;|&]*(?:\.key|\.pass(?:wd|word)?|\.secret|\.token|\.psk|passwd|password|secret|token|credentials?|api_?key)\b"),
    re.compile(r"(?im)^(?=[^\n#]*\b(?:token|password|passwd|secret|api_?key)\b)[^\n#]*[ \t]#[ \t]*([^\s\"'`]{8,200})[ \t]*$")]                                            # token=$(cat file) # the value itself
_SAFE_WITH_LETTER = re.compile(r"(?i)\b(?:key[ ]?safe|key[ ]?box|lock[ ]?box|safe|keypad|padlock|avainsäilö|avainboksi|nyckelbox|nyckelskåp|schlüsselsafe|schlüsselbox)[ \t]*(?:code|koodi|kod)?[ \t]*(?:is|on|är|ist|[:=])?[ \t]*((?-i:\d{3,6}[A-Z]{1,2}|[A-Z]{1,2}\d{3,6}))(?![\w])")
_NETWORK = re.compile(r"(?i)\b(?:wi-?fi|wlan|ssid|hotspot|network|verkko)\b")

# A password made of ordinary words: "my wifi password is purple monkey dishwasher".
_OWNED = re.compile(r"(?i)\b(?:my|our|his|her|their|its|new|old|current|wi-?fi|login|admin|root|router|nas|guest|e-?mail|server|vpn|windows|laptop|computer|bank|"
                    r"wlan|network|database|db|user|account|main|master)[ \t]+(?:[^\s:=.;,]{1,14}[ \t]+){0,2}?(?:password|passphrase|passcode)[ \t]*(?:is|was|[:=])[ \t]+"
                    r"([a-z]+(?:[ \-][a-z]+){0,4})(?=[ \t]*(?:[.,;!?)\n]|$))")
_ABOUT = frozenset("""a about above access account added after again all allowed already also always an and any app are as asked at be because been before being below but by
    can cannot case changed characters checked compromised copied correct could created default deleted different disabled do does don down easy empty encrypted enabled
    entered every exactly expired expiring field file first for forgotten found from generated given good had has hashed have he held her here hidden his how i if ignored in
    incorrect inside instead invalid is it its just kept known last less letters like locked long longer lost mandatory masked matched me missing more most must my needed
    never new no none not nothing now null of off ok okay old on once one only optional or our out over passed pending placeholder plain policy printed protected provided
    random read redacted refused rejected removed required reset right rotated safe same saved secret secure see sensitive sent separate set shared she should shown simple so
    some something still stored string strong string text than that the their them then there these they this those to together too true false type typed undefined unique unknown
    unset until up updated used useless user users valid validated very via visible was we weak were what when where which who why will with without words working would written
    wrong yes yet you your yours""".split())
_QUOTED = re.compile(r"(?i)(?<![\w\-])[\"']?(?:[\w\-]*[_\- ])?(?:password|passphrase|passwd|salasana|passwort|lösenord)[\"']?[ \t]*[:=][ \t]*\"([^\"\n]{8,200})\"")
_DESCRIBES = re.compile(r"(?i)\b(?:pass(?:word|phrase)s?|account|user\w*|login|log ?in|sign|field|your|required?|must|should|characters?|optional|value|used|uses?|enter\w*|"
                        r"provid\w+|connect\w*|authenticat\w+|auth|server|database|config\w*|setting|string|key|token|secret|description|example|default|empty|leave|when|if|see|stored?)\b")

# Letters of other alphabets that look like Latin ones: for a key word that is written with one of them in it.
HOMOGLYPHS = {ord(a): b for a, b in zip("аеорсухікмтнвАЕОРСУХІКМТНВѕјԁ" + "οαερτυκνιχΟΑΕΡΤΥΚΝΙΧ", "aeopcyxikmthbAEOPCYXIKMTHBsjd" + "oaeptukvixOAEPTYKNIX")}
_MIXED = re.compile(r"[A-Za-z][\u0370-\u052f]|[\u0370-\u052f][A-Za-z]")
_LETTERS = re.compile(r"[^\W\d_]+")


def unmask(text):
    """The text with look-alike letters turned into Latin ones, in words that mix alphabets. Same length."""
    if text.isascii() or not _MIXED.search(text):
        return text
    return _LETTERS.sub(lambda m: m.group(0).translate(HOMOGLYPHS) if _MIXED.search(m.group(0)) else m.group(0), text)


# Looking for a few letters is much faster than a pattern: which languages can be in this text at all?
_PW_STEMS = {"en": ("pass", "pw", "p/w", "psk", " key"), "fi": ("sana", "avai"), "sv": ("senord",), "no": ("passord", "adgangskod", "kodeord"), "de": ("wort", "wört", "wlan-schl", "wlanschl"),
             "nl": ("wachtwoord",), "fr": ("de passe", "mdp", "wifi", "wi-fi"), "es": ("contrase", "clave"), "pt": ("senha", "palavra"), "it": ("password", "parola", "chiave"),
             "pl": ("hasł", "hasl"), "cs": ("heslo",), "hu": ("jelsz",), "et": ("parool", "salas"), "tr": ("ifre", "parola"), "ro": ("parol",), "ru": ("парол",), "uk": ("парол",),
             "el": ("κωδικ",), "ar": ("كلمة",), "fa": ("رمز", "گذر"), "he": ("סמ",), "hi": ("पास",)}
_CODE_STEMS = {"en": ("code", "pin", "number", "combination"), "fi": ("koodi", "tunnusl"), "sv": ("kod",), "no": ("kode",), "de": ("code", "geheim"), "nl": ("code",), "fr": ("code",),
               "es": ("digo", "pin"), "pt": ("digo", "pin"), "it": ("codice", "pin"), "pl": ("kod", "pin"), "cs": ("kod", "kód", "pin"), "hu": ("kod", "kód"), "et": ("kood",),
               "tr": ("kodu",), "ro": ("codul", "pin"), "ru": ("код",), "uk": ("код",), "el": ("κωδικ",), "ar": ("رمز",), "fa": ("رمز", "کد"), "he": ("קוד",), "hi": ("कोड",)}
_LANGS = list(WORDS)
_BY_LANG = {k: (_PASSWORDS[n], _CODES[n], _CODE_BELOW[n], _BEFORE[n], _PW_STEMS[k], _CODE_STEMS[k]) for n, k in enumerate(_LANGS)}


# "first half: ghp_abc...", "loput: ..."
_PIECE = re.compile(r"(?i)\b(?:(?:the[ ]rest|the[ ]remaining|loput|resten|der[ ]rest)\b|(?:first|second|third|1st|2nd|3rd|other|last|rest|remaining|next|ensimmäinen|eka|toinen|toka|loppu|första|andra|sista|erste[rn]?|zweite[rn]?|letzte[rn]?)[ \t]+"
                    r"(?:half|part|piece|bit|chunk|characters|puoli\w*|osa|pätkä|halva\w*|del(?:en)?|hälfte|teil)\b)[^:\n]{0,24}(?::|=|\bis\b|\bon\b|\bär\b|\bist\b)[ \t]*[\"'`]?([^\s\"'`,;]{6,80})")


def counted(text, end):
    """Does the number that ends here only count something ("1500 lines")?"""
    return COUNTS.match(text, end) is not None


def _is_code(v):
    """A piece of a program, a file or a link, not a password."""
    return bool(re.search(r"[()\[\]{}<>]|^_|://|^WIFI:|^[\d./:]+$|^[\w.\-]+:\d{2,5}$|^[A-Z][A-Z0-9_]{2,}=|^[\w\-]+\.(?:md|py|js|json|ya?ml|txt|html?|cfg|ini|sh|com|org|net|io|local|lan)$", v))


_HARDWARE = re.compile(r"(?i)\b(?:adapters?|cards?|routers?|dongles?|chips?(?:ets?)?|drivers?|interfaces?|modules?|extenders?|repeaters?|switch(?:es)?|standards?|models?|antennas?|controllers?|bands?|channels?|speeds?|latency|"
                       r"throughput|works?|supports?)\b")
_SAYS_PASSWORD = re.compile(r"(?i)\b(?:key|password|pw|pass|psk|avain|salasana)\b")


def _after_the_network(text, like):
    """The password beside the name of a network ("wifi: Kotiverkko / kissa1999"): every word of the line may be it."""
    for m in _NETWORK.finditer(text):
        if re.match(r":[A-Za-z]:", text[m.end():m.end() + 3]):
            continue                                       # WIFI:S:name;P:password;; has a rule of its own
        line = re.compile(r"[^\n]{0,112}").match(text, m.end()).group(0).split("WIFI:")[0]
        for w in re.finditer(r"(?:(?<=[/|,;])|(?<=[ \t:=]))[\"'`]?([^\s\"'`,;/|]{8,64})(?=[\s.,;\"'`]|$)", line):
            before = line[:w.start()]
            if len(before) > 48:
                break
            v = w.group(1).rstrip(".,:!?")
            if _HARDWARE.search(before) and not _SAYS_PASSWORD.search(before):
                break
            if like(v) and re.search(r"\d|[^\w.]", v[:-1]) and not _is_code(v) and not TECHNICAL.match(v):
                yield m.end() + w.start(1), m.end() + w.start(1) + len(v)
                break


def find(text, password_like):
    """[(start, end, source)] of the secrets that a telling word gives away. password_like(token) -> bool."""
    out = []

    def take(m, source):
        a, b = m.span(1)
        while b > a and text[b - 1] in ".,:!?":
            b -= 1
        out.append((a, b, "telling:" + source))

    def like(m):
        v = m.group(1).rstrip(".,:!?")
        return password_like(v) or bool(re.fullmatch(r"[A-ZÅÄÖ][a-zåäöñ]+(?:\.[A-ZÅÄÖ][a-zåäöñ]+)+\d+", v))      # Caballo.Azul9, not config.value2

    low = text.lower()
    digits = any(c.isdigit() for c in text)
    for (with_is, straight), code, below, before, pw_stems, code_stems in _BY_LANG.values():
        if any(x in low for x in pw_stems):
            for rx, source in ((with_is, "password"), (straight, "password"), (before, "password_before")):
                for m in rx.finditer(text):
                    if like(m):
                        take(m, source)
        if digits and any(x in low for x in code_stems):
            for rx in (code, below):
                for m in rx.finditer(text):
                    take(m, "code")
    if not text.isascii():
        for m in _PASSWORD_CJK.finditer(text):
            if like(m):
                take(m, "password")
    if "pass" in low or "sana" in low or "senord" in low:
        for m in _NETRC.finditer(text) if "machine" in low else ():
            take(m, "netrc")
        for m in _OWNED.finditer(text):
            words = re.split(r"[ \-]", m.group(1).lower())
            if not _ABOUT & set(words) and len(m.group(1)) >= 6:
                take(m, "password_words")
        for m in _QUOTED.finditer(text):
            if " " in m.group(1) and not _DESCRIBES.search(m.group(1)):
                take(m, "password_quoted")
    for m in _PIECE.finditer(text) if digits else ():
        v = m.group(1)
        if len(v) >= 8 and like(m) and re.search(r"[A-Z]", v) and re.search(r"[a-z]", v) and re.search(r"\d", v):
            take(m, "piece")
    for rx in _CODE_USE if digits else ():
        for m in rx.finditer(text):
            n = next(i for i in range(1, rx.groups + 1) if m.group(i) is not None)
            if counted(text, m.end(n)):
                continue
            v, before = m.group(n), text[max(0, m.start(n) - 12):m.start(n)]
            if re.search(r"(?i)\b(?:lock|alarm|gate|safe|tor)[ \t]*[:=]?[ \t]*$", before) and (v.endswith("000") or int(v) & (int(v) - 1) == 0 or int(v) % 3600 == 0 or
                                                                                  re.search(r"(?i)tor[ \t:=]*$", before) and v in ("9050", "9051", "9150")):
                continue                                   # lock: 30000, gate=2048, alarm: 86400 are settings
            out.append((m.start(n), m.end(n), "telling:code_use"))
    if "ssid" in low or "wifi" in low or "wi-fi" in low or "wlan" in low or "network" in low or "verkon" in low:
        for m in _SSID.finditer(text):
            if m.group(1).lower() not in ("name", "ssid", "my-network", "guest", "wifi"):
                a, b = m.span(1)
                out.append((a, b, "telling:ssid"))
    def code(v):
        return _is_code(v) or bool(TECHNICAL.match(v))

    for m in _BESIDE.finditer(text) if any(x in low for x in ("pass", "pw", "sana", "senord", "wort", "contrase", "clave", "mdp", "senha")) else ():
        if m.group(1).lower().strip(".:!?") not in _ABOUT and not code(m.group(1)):
            take(m, "beside_a_user")
    for m in _FROM_TO.finditer(text) if "pass" in low or "pw" in low else ():
        for n in (1, 2):
            if m.group(n) and password_like(m.group(n).rstrip(".,:!?")) and "(" not in m.group(n):
                out.append((m.start(n), m.start(n) + len(m.group(n).rstrip(".,:!?")), "telling:from_to"))
    if "key" in low or "token" in low or "secret" in low:
        for m in _KEY_IS.finditer(text):
            v = m.group(1)
            if v.lower().strip(".:!?") not in _ABOUT and not code(v) and (len(v) >= 12 or password_like(v)):
                take(m, "key")
        for m in _TOKEN_THEN.finditer(text):
            if (sum(c.isdigit() for c in m.group(1)) >= 3 or "GOCSPX" in m.group(1)) and not code(m.group(1)) and ("GOCSPX" in m.group(1) or password_like(m.group(1)) and "." not in m.group(1)):
                take(m, "key")
    for n, rx in enumerate(_PAIR):
        for m in rx.finditer(text):
            if n == 2 and _IMAGE_TAG.match(m.group(1).rstrip(".,:!?")):
                continue
            v = m.group(1).rstrip(".,:!?")
            if not code(v) and (n >= _ANYTHING or like(m) and (re.search(r"\d|[^\w.]", v[:-1]) or re.match(r"[A-ZÅÄÖ][a-zåäö]{6,}\d$", v))):
                take(m, "beside_a_user")
    for a, b in _after_the_network(text, password_like) if any(x in low for x in ("wifi", "wi-fi", "wlan", "ssid", "hotspot", "network", "verkko")) else ():
        out.append((a, b, "telling:beside_a_user"))
    for rx in _PLACES_OF_SECRETS if any(x in low for x in ("ftp", "telnet", "echo", "printf", "#")) else ():
        for m in rx.finditer(text):
            if like(m) and not code(m.group(1)) or rx is not _PLACES_OF_SECRETS[2] and re.fullmatch(r"\d{4,64}", m.group(1)):
                take(m, "beside_a_command")
    for m in _SAFE_WITH_LETTER.finditer(text) if digits else ():
        if not counted(text, m.start(1) + sum(c.isdigit() for c in m.group(1))):       # not "safe 500W"
            take(m, "code_use")
    for n, rx in enumerate(_GROUPS) if text.count("-") >= 2 or "MT:" in text or "atter" in text else ():
        for m in rx.finditer(text):
            if not TECHNICAL.match(m.group(1)) and not re.match(r"(?:CVE|CWE|RFC|ISO|IEC|PEP|GHSA|DSA|RHSA|USN|BUG|JIRA|FIPS|NIST|SP)-", m.group(1)) and re.search(r"\d", m.group(1)) and (n >= 2 or re.search(r"[A-Z]", m.group(1))) and not re.match(r"^\d{4}-\d\d-\d\d", m.group(1)):
                take(m, "key_in_groups")
    for m in _SPARE.finditer(text) if digits and "co" in low or "koodi" in low else ():
        for x in re.finditer(r"[\w\-]{4,24}", m.group(1)):
            out.append((m.start(1) + x.start(), m.start(1) + x.end(), "telling:spare_code"))
    for m in _BASE32.finditer(text) if any(x in low for x in ("otp", "2fa", "mfa", "authenticator", "secret", "seed", "setup key")) else ():
        if re.search(r"[2-7]", m.group(1)) or len(m.group(1)) >= 24:
            take(m, "totp_secret")
    for a, b, source in [x for x in out if x[2] in ("telling:code_use", "telling:code") and text[x[0]:x[1]].isdigit()]:
        for _ in range(4):                                 # "9914 (disarm), 9915 (arm)"
            m = re.compile(rf"[#*]?[ ]?(?:\([^)\n]{{0,24}}\))?(?:[ ]?(?:,|;|/|and|or|ja|tai|och|und|et|y))?[ ](?:[a-z]{{1,12}}[ ]){{0,2}}(\d{{{b - a}}})(?![\w]|[.,:/\-]\d)").match(text, b)
            if not m:
                break
            a, b = m.span(1)
            out.append((a, b, source))
    for m in _SEED.finditer(text) if any(x in low for x in ("seed", "mnemonic", "phrase", "recovery", "wallet", "words")) else ():
        words = re.findall(r"[a-z]+", m.group(1).lower())
        if len(words) in (12, 15, 18, 21, 24) and not {"the", "and", "for", "with", "that", "this", "are", "you", "from"} & set(words):
            take(m, "seed_words")
    return [(a, b, source) for a, b, source in out if not (text[a:b].isdigit() and source.startswith("telling:code") and counted(text, b))
            and not (source in ("telling:password", "telling:password_before", "telling:from_to", "telling:key") and TECHNICAL.match(text[a:b]))]


_ABOUT_ONE = re.compile(r"(?i)\b(?:which|whose|change|reset|rotate|forg[eo]t\w*|manager|where|how|should|shall|do you|did you|have you|would you|can i|store[ds]?|save[ds]?|vaihtaa|mihin|miten|haluatko)\b")
_ABOUT_A_PROGRAM = re.compile(r"(?i)\b(?:combinations?[ ]of|(?:password|code|pin)[ ](?:field|column|variable|parameter|attribute|class|function|length|rules?|policy|hash\w*)|gpio|led|esp\d+|arduino|raspberry|baud)\b")
_ANY_PASSWORD = re.compile(r"(?i)(?<!%s)(?:%s)(?!%s)|%s" % (_LETTER, "|".join(w for w, _c, _i in WORDS.values()), _LETTER, CJK[0]))
_ANY_CODE = re.compile(r"(?i)(?<!%s)(?:%s)(?!%s)|暗証番号" % (_LETTER, "|".join(c for _w, c, _i in WORDS.values()), _LETTER))
_ASKS = re.compile(r"(?i)[?？؟]|\b(?:what|which|enter|give|tell|send|provide|type|share|need|please|mikä|anna|kerro|syötä|vad|ange|skriv|was|wie|nenn|gib|bitte|quel|quelle|donnez|entrez|"
                   r"cuál|dime|introduce|qual|dimmi|inserisci|какой|введи\w*|скажи\w*|ما هي|请|输入|入力)\b")


_NO_ANSWER = frozenset("""yes yeah yep sure okay nope none nothing what which where when why how sorry thanks thank please later never hello maybe wait stop continue cancel skip next done help here
    joo juu kyllä selvä ei en kiitos myöhemmin nej tack inte nein danke später oui non merci plus gracias luego obrigado grazie""".split())
_IT_IS = re.compile(r"(?i)^(?:(?:it|that)(?:[ ]is|['’]s)|its|se on|det är|es ist|das ist|c['’]est|es|è|to|это|the (?:code|password|pin) is|(?:code|password|pin)[ ]?[:=]?)?[ \t:]*[\"'`]?([^\s\"'`]{3,64}?)[\"'`.!,]*$")


def is_question(text):
    """Is an answer to be expected? (Then a short text after it says little alone.)"""
    return bool(_ASKS.search(text[-400:]))


def answer(kind, text, password_like):
    """[(start, end)] of the secret in a short answer to a text that asked for one."""
    if len(text) > 200:
        return []
    out = [m.span() for m in re.finditer(r"(?<![\w.,\-])\d(?:[ \-]?\d){2,11}(?![\w]|[.,\-]\d)", text)] if kind == "code" else []
    for m in re.finditer(r"[^\s\"'`]{4,64}", text):
        if password_like(m.group(0).rstrip(".,!?;:")):
            out.append((m.start(), m.start() + len(m.group(0).rstrip(".,!?;:"))))
    m = _IT_IS.match(text.strip())
    if m and not out and len(m.group(1)) >= 4 and m.group(1).lower() not in _NO_ANSWER and kind == "password":
        a = text.index(m.group(1), text.index(m.group(0)) + m.start(1))
        out.append((a, a + len(m.group(1))))
    return out


def asks_for(text):
    """Does the end of this text ask for a password or a code? "maybe": it speaks of a password, but the answer may as well be
    the name of a device or a yes ("Which password do you want to change?")."""
    tail = text[-400:]
    if not _ASKS.search(tail) or _ABOUT_A_PROGRAM.search(tail):
        return None
    if _ANY_CODE.search(tail):
        return "code"
    if not _ANY_PASSWORD.search(tail):
        return None
    return "maybe" if _ABOUT_ONE.search(tail) else "password"
