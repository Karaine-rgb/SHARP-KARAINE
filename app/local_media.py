"""Where to look for a club's news: the national media of its country, in its language.

The country comes from the league name ("Spain - La Liga" -> Spain). For each country: the language, local-language search words for
injuries / suspensions / probable lineups / press conference, a few national outlets, and the value Tavily's `country` option expects
(it has no England or Scotland, only "united kingdom"). The outlet lists are suggestions from general knowledge, not verified against
each site's current domain or coverage - edit `COUNTRIES` to taste. A country that is not listed simply gets English searches and the
generic preferred-sites list."""
from __future__ import annotations

COUNTRIES: dict[str, dict] = {
    "england": {"name": "England", "tavily": "united kingdom", "lang": "en", "language": "English", "kw": None,
                "outlets": ["bbc.co.uk", "skysports.com", "theguardian.com", "telegraph.co.uk", "standard.co.uk", "mirror.co.uk", "football.london"]},
    "scotland": {"name": "Scotland", "tavily": "united kingdom", "lang": "en", "language": "English", "kw": None,
                 "outlets": ["bbc.co.uk", "dailyrecord.co.uk", "heraldscotland.com", "scotsman.com", "skysports.com"]},
    "spain": {"name": "Spain", "tavily": "spain", "lang": "es", "language": "Spanish", "kw": "bajas lesionados sancionados alineación probable rueda de prensa",
              "outlets": ["marca.com", "as.com", "mundodeportivo.com", "sport.es"]},
    "italy": {"name": "Italy", "tavily": "italy", "lang": "it", "language": "Italian", "kw": "formazioni probabili indisponibili infortunati squalificati conferenza stampa",
              "outlets": ["gazzetta.it", "corrieredellosport.it", "tuttosport.com", "tuttomercatoweb.com"]},
    "germany": {"name": "Germany", "tavily": "germany", "lang": "de", "language": "German", "kw": "Ausfälle verletzt gesperrt Aufstellung Pressekonferenz",
                "outlets": ["kicker.de", "bild.de", "sport1.de", "transfermarkt.de"]},
    "france": {"name": "France", "tavily": "france", "lang": "fr", "language": "French", "kw": "blessés suspendus absents composition probable conférence de presse",
               "outlets": ["lequipe.fr", "footmercato.net", "rmcsport.bfmtv.com", "maxifoot.fr"]},
    "netherlands": {"name": "Netherlands", "tavily": "netherlands", "lang": "nl", "language": "Dutch", "kw": "blessures geschorst opstelling persconferentie",
                    "outlets": ["vi.nl", "nos.nl", "telegraaf.nl", "ad.nl"]},
    "portugal": {"name": "Portugal", "tavily": "portugal", "lang": "pt", "language": "Portuguese", "kw": "lesões castigados onze provável conferência de imprensa",
                 "outlets": ["abola.pt", "record.pt", "ojogo.pt"]},
    "belgium": {"name": "Belgium", "tavily": "belgium", "lang": "nl", "language": "Dutch", "kw": "blessures geschorst opstelling persconferentie",
                "outlets": ["hln.be", "nieuwsblad.be", "sporza.be"]},
    "turkey": {"name": "Turkey", "tavily": "turkey", "lang": "tr", "language": "Turkish", "kw": "sakat cezalı eksikler muhtemel 11 basın toplantısı",
               "outlets": ["fanatik.com.tr", "fotomac.com.tr", "ntvspor.net", "sporx.com"]},
    "greece": {"name": "Greece", "tavily": "greece", "lang": "el", "language": "Greek", "kw": "τραυματίες τιμωρημένοι ενδεκάδα συνέντευξη τύπου",
               "outlets": ["sport24.gr", "gazzetta.gr", "novasports.gr"]},
    "austria": {"name": "Austria", "tavily": "austria", "lang": "de", "language": "German", "kw": "Ausfälle verletzt gesperrt Aufstellung Pressekonferenz",
                "outlets": ["laola1.at", "kicker.de", "krone.at"]},
    "switzerland": {"name": "Switzerland", "tavily": "switzerland", "lang": "de", "language": "German", "kw": "Ausfälle verletzt gesperrt Aufstellung Pressekonferenz",
                    "outlets": ["blick.ch", "nzz.ch", "kicker.de"]},
    "denmark": {"name": "Denmark", "tavily": "denmark", "lang": "da", "language": "Danish", "kw": "skader karantæne startopstilling pressemøde",
                "outlets": ["bold.dk", "tipsbladet.dk", "bt.dk"]},
    "sweden": {"name": "Sweden", "tavily": "sweden", "lang": "sv", "language": "Swedish", "kw": "skador avstängda startelva presskonferens",
               "outlets": ["fotbollskanalen.se", "aftonbladet.se", "expressen.se"]},
    "norway": {"name": "Norway", "tavily": "norway", "lang": "no", "language": "Norwegian", "kw": "skader suspendert startoppstilling pressekonferanse",
               "outlets": ["nettavisen.no", "vg.no", "fotballen.no"]},
    "poland": {"name": "Poland", "tavily": "poland", "lang": "pl", "language": "Polish", "kw": "kontuzje pauzujący skład konferencja prasowa",
               "outlets": ["sport.pl", "przegladsportowy.pl", "meczyki.pl"]},
    "brazil": {"name": "Brazil", "tavily": "brazil", "lang": "pt", "language": "Portuguese", "kw": "desfalques lesionados suspensos escalação provável coletiva",
               "outlets": ["ge.globo.com", "lance.com.br", "uol.com.br"]},
    "argentina": {"name": "Argentina", "tavily": "argentina", "lang": "es", "language": "Spanish", "kw": "lesionados suspendidos formación probable conferencia de prensa",
                  "outlets": ["ole.com.ar", "tycsports.com", "infobae.com"]},
    "mexico": {"name": "Mexico", "tavily": "mexico", "lang": "es", "language": "Spanish", "kw": "lesionados suspendidos alineación probable conferencia de prensa",
               "outlets": ["mediotiempo.com", "record.com.mx", "espn.com.mx"]},
    "usa": {"name": "USA", "tavily": "united states", "lang": "en", "language": "English", "kw": None, "outlets": ["mlssoccer.com", "espn.com", "theathletic.com"]},
}
ALIASES = {"united states": "usa", "us": "usa", "wales": "england", "northern ireland": "england", "holland": "netherlands", "türkiye": "turkey"}


def country_of(league_name: str | None) -> str | None:
    """'Spain - La Liga' -> 'spain' (None if the league name has no listed country)."""
    if not league_name:
        return None
    key = league_name.split(" - ")[0].strip().lower()
    key = ALIASES.get(key, key)
    return key if key in COUNTRIES else None


def media_for(league_name: str | None) -> dict | None:
    k = country_of(league_name)
    return {"key": k, **COUNTRIES[k]} if k else None


def local_queries(team: str, media: dict | None) -> dict:
    """Search wording for one team: a local-language query (Tavily country + language boost) and an English fallback."""
    if media and media.get("kw"):
        return {"local": f"{team} {media['kw']}", "english": f"{team} team news injuries suspensions manager press conference"}
    return {"local": None, "english": f"{team} team news injuries suspensions manager press conference"}


def prompt_guide(league_name: str | None, home: str, away: str) -> str:
    """The "where to look" paragraph for the Gemini prompt."""
    m = media_for(league_name)
    if not m:
        return ("Look for each club's news in its own country's national media and local press, in the local language, not only in English-language sources "
                "(find out which country each club is from).")
    lang = f"{m['language']}-language " if m["lang"] != "en" else ""
    kw = f" (search words in {m['language']}: {m['kw']})" if m.get("kw") else ""
    return (f"Both clubs are in {m['name']}. Get their team news from {lang}national and local media - for example {', '.join(m['outlets'][:5])}{kw} - "
            f"and name the outlet and date for each item. Read the local-language reports yourself and give me the facts in English.")
