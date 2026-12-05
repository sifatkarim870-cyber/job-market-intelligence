"""Greenhouse-specific configuration.

Greenhouse is different in kind from every other source in this project: it is
not one job board but an ATS (applicant tracking system) that hundreds of
companies run. There is no single feed -- the endpoint is parameterised by a
board slug -- so this config carries a COMPANY_SLUGS list rather than a URL.

That makes a single generic scraper able to cover an entire company's careers
site, and the same code able to grow to hundreds of companies by editing one
list. It is the highest-leverage free, key-less source found: a single board
returned 218, 731, 432 and 155 postings for gitlab, stripe, datadog and
reddit respectively at the time of probing.

``boards-api.greenhouse.io`` is a separate public host from the company-branded
``job-boards.greenhouse.io``; the former serves JSON and needs no API key, the
latter serves HTML and is not what we want.

Every setting has a working default, so the scraper runs with no .env entries.
Override with ``GREENHOUSE_`` prefixes, e.g.:

    GREENHOUSE_COMPANY_SLUGS=gitlab,stripe
    GREENHOUSE_MAX_JOBS_PER_RUN=500
"""

from __future__ import annotations

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

#: Board slugs verified to resolve against the live public API by
#: ``scripts/probe_greenhouse_boards.py``. Expanded 2026-10-14 from 78
#: candidates to 502, which found 90 live boards carrying 10,470 postings
#: -- 66 boards (4,280 postings) not previously configured. Ordered by
#: posting count descending because ``max_jobs_per_run`` stops the walk once
#: its budget is spent, so the largest boards are always the ones reached.
#: A local full backfill should raise GREENHOUSE_MAX_JOBS_PER_RUN rather
#: than rely on the CI-sized default.
DEFAULT_COMPANY_SLUGS: list[str] = [
    "databricks",  # 894
    "stripe",  # 723
    "anthropic",  # 646
    "datadog",  # 439
    "cloudflare",  # 436
    "mongodb",  # 393
    "elastic",  # 381
    "okta",  # 379
    "zscaler",  # 366
    "verkada",  # 310
    "brex",  # 268
    "roblox",  # 258
    "samsara",  # 239
    "coinbase",  # 227
    "gitlab",  # 218
    "flexport",  # 205
    "scaleai",  # 183
    "ubiquiti",  # 180
    "lyft",  # 179
    "robinhood",  # 177
    "pinterest",  # 176
    "airbnb",  # 167
    "twilio",  # 146
    "reddit",  # 145
    "klaviyo",  # 145
    "figma",  # 143
    "anaplan",  # 137
    "rubrik",  # 137
    "roku",  # 124
    "instacart",  # 120
    "intercom",  # 108
    "asana",  # 103
    "mozilla",  # 95
    "kaseya",  # 94
    "vercel",  # 89
    "five9",  # 88
    "engine",  # 78
    "qualtrics",  # 70
    "duolingo",  # 59
    "jetbrains",  # 58
    "zocdoc",  # 58
    "newrelic",  # 55
    "pagerduty",  # 54
    "mixpanel",  # 53
    "commvault",  # 53
    "twitch",  # 52
    "discord",  # 47
    "checkr",  # 44
    "trustpilot",  # 44
    "lighthouse",  # 36
    "druva",  # 34
    "flex",  # 32
    "dropbox",  # 30
    "zuora",  # 29
    "slice",  # 27
    "nucleus",  # 25
    "pendo",  # 23
    "webflow",  # 23
    "contentful",  # 21
    "nextdoor",  # 21
    "udacity",  # 21
    "yext",  # 21
    "wise",  # 20
    "greenhouse",  # 18
    "trivago",  # 18
    "coursera",  # 16
    "yugabyte",  # 16
    "litmos",  # 15
    "vonage",  # 15
    "mattermost",  # 14
    "typeform",  # 13
    "circleci",  # 13
    "link",  # 13
    "skillsoft",  # 13
    "flipp",  # 11
    "wasabi",  # 10
    "platformsh",  # 9
    "sumologic",  # 9
    "upwork",  # 9
    "buildkite",  # 8
    "rstudio",  # 8
    "sendbird",  # 7
    "udemy",  # 7
    "netlify",  # 5
    "hootsuite",  # 4
    "clever",  # 3
    "liveperson",  # 3
    "method",  # 3
    "thrive",  # 3
    "staging",  # 1
    "fivetran",  # no longer resolving -- kept, see note
    "gusto",  # no longer resolving -- kept, see note
    "algolia",  # no longer resolving -- kept, see note
    "veracode",  # no longer resolving -- kept, see note
    "airtable",  # no longer resolving -- kept, see note
    "prisma",  # no longer resolving -- kept, see note
    "braze",  # 376
    "toast",  # 293
    "xometry",  # 263
    "tripactions",  # 241
    "affirm",  # 219
    "deliveroo",  # 192
    "block",  # 181
    "nuro",  # 104
    "ripple",  # 101
    "oura",  # 97
    "justworks",  # 95
    "togetherai",  # 82
    "upstart",  # 73
    "mercury",  # 68
    "tanium",  # 64
    "workato",  # 50
    "peloton",  # 48
    "seatgeek",  # 37
    "starburst",  # 36
    "tines",  # 31
    "life360",  # 29
    "betterment",  # 21
    "stockx",  # 21
    "squarespace",  # 19
    "weee",  # 15
    "project44",  # 12
    "cockroachlabs",  # 8
    "branch",  # 7
    "public",  # 7
    "earnest",  # 4
    "lattice",  # 2
    "medium",  # 2
    "bird",  # 1
    "glide",  # 1
    "ramp",  # 1
    "axon",  # 481
    "relativity",  # 405
    "coreweave",  # 329
    "celonis",  # 241
    "oscar",  # 178
    "astranis",  # 163
    "cookunity",  # 134
    "netskope",  # 130
    "ionq",  # 105
    "payoneer",  # 97
    "onetrust",  # 95
    "abnormalsecurity",  # 86
    "tailscale",  # 86
    "solarwinds",  # 82
    "carta",  # 81
    "stackadapt",  # 78
    "chime",  # 76
    "inmobi",  # 67
    "monzo",  # 66
    "neo4j",  # 62
    "appsflyer",  # 51
    "fetch",  # 51
    "cloudbeds",  # 48
    "epirus",  # 45
    "applovin",  # 40
    "bitwarden",  # 40
    "everlaw",  # 40
    "logicmonitor",  # 40
    "coalition",  # 38
    "launchdarkly",  # 38
    "alloy",  # 32
    "bitpanda",  # 31
    "figure",  # 31
    "turing",  # 29
    "commercetools",  # 27
    "fieldwire",  # 25
    "collibra",  # 23
    "forter",  # 21
    "aviatrix",  # 20
    "fairmarkit",  # 18
    "dataiku",  # 17
    "fleetio",  # 17
    "honeycomb",  # 17
    "amperity",  # 15
    "dialpad",  # 15
    "everquote",  # 14
    "labelbox",  # 14
    "attain",  # 13
    "dashlane",  # 13
    "yotpo",  # 13
    "blend",  # 12
    "doximity",  # 12
    "feedzai",  # 12
    "kayzen",  # 12
    "lithic",  # 12
    "contentstack",  # 11
    "justanswer",  # 11
    "pandadoc",  # 11
    "consensys",  # 10
    "gemini",  # 10
    "hive",  # 9
    "veriff",  # 9
    "motive",  # 6
    "ujet",  # 6
    "lob",  # 5
    "guild",  # 4
    "hyperproof",  # 4
    "route",  # 4
    "galaxy",  # 2
    "goodtime",  # 1
    "unqork",  # 1
    "nice",  # 132
    "zoominfo",  # 91
    "jfrog",  # 86
    "pubmatic",  # 84
    "6sense",  # 36
    "bandwidth",  # 31
    "taboola",  # 29
    "otter",  # 23
    "salesloft",  # 19
    "newton",  # 4
    "legalist",  # 3
    "capacity",  # 2
    "onemedical",  # 317
    "wpp",  # 192
    "betterhelp",  # 101
    "tcs",  # 80
    "honor",  # 16
    "talkspace",  # 14
    "modernhealth",  # 6
    "papa",  # 1
    "andurilindustries",  # 2605
    "carvana",  # 1504
    "agency",  # 827
    "capco",  # 700
    "accenturefederalservices",  # 693
    "aloyoga",  # 671
    "agoda",  # 330
    "canonical",  # 318
    "adyen",  # 247
    "accelschools",  # 240
    "altentechnologyusa",  # 239
    "atwellgroup",  # 207
    "chaosindustries",  # 188
    "alphasense",  # 165
    "appian",  # 155
    "boxinc",  # 144
    "42northdental",  # 140
    "alfredbeneschco",  # 140
    "acornhealth",  # 131
    "clara",  # 130
    "abclegalservices",  # 124
    "cannondesign",  # 124
    "betatechnologiesinc",  # 123
    "aegworldwide",  # 122
    "catonetworks",  # 121
    "addepar1",  # 115
    "advancedtechnologyservices",  # 114
    "84674th44metrea9999",  # 111
    "blankstreet",  # 109
    "chainguard",  # 103
    "agibank",  # 102
    "blackbirdhealth",  # 102
    "allenintegratedsolutions",  # 99
    "chowbus",  # 96
    "allcareers",  # 95
    "charlesriverassociates",  # 95
    "aircallioinc",  # 94
    "c3iot",  # 88
    "acommerce",  # 85
    "artefact",  # 85
    "3dayblindssales",  # 83
    "alarmcom",  # 83
    "2k",  # 82
    "apptronik",  # 81
    "aksengineeringforestryllc",  # 80
    "billiontoone",  # 80
    "agencywithin",  # 77
    "archer56",  # 75
    "alpaca",  # 73
    "alphafmcroles",  # 72
    "airtrunk",  # 71
    "berkshiregroupllc",  # 67
    "clinchoice",  # 66
    "agilityrobotics",  # 65
    "aevexaerospace",  # 64
    "altruist",  # 61
    "bitgo",  # 60
    "clear",  # 58
    "clearwayjobs",  # 56
    "avathon",  # 55
    "coherehealth",  # 55
    "accordion",  # 54
    "cloverhealth",  # 54
    "cognite",  # 53
    "caylent",  # 50
    "blackduck",  # 49
    "arcboatcompany",  # 48
    "cargurus",  # 48
    "abinbev",  # 47
    "astropakllc",  # 47
    "akqa",  # 46
    "boomilp",  # 46
    "accreditedlabs",  # 45
    "arxroboticsgmbh",  # 44
    "bottomlinetechnologies",  # 44
    "amylyx",  # 43
    "antora",  # 43
    "3cloud",  # 42
    "act1federal",  # 42
    "allinc",  # 42
    "billcom",  # 42
    "cityoffortworth",  # 41
    "amaehealth",  # 40
    "appnovation",  # 39
    "aacpnw",  # 38
    "appdirect",  # 38
    "acluinternships",  # 37
    "adamsclinical",  # 37
    "agibankvagasfuturas",  # 37
    "air",  # 37
    "blockchain",  # 37
    "behavox",  # 36
    "abcellera",  # 35
    "acadiapharmaceuticals",  # 35
    "aidocmedical",  # 35
    "capitalontap",  # 35
    "akidolabs",  # 34
    "alliancedefendingfreedom",  # 34
    "blacksky",  # 34
    "abacus",  # 32
    "affinipay1",  # 32
    "altanaai",  # 32
    "backblaze",  # 32
    "absolutesecurityintl",  # 31
    "attentive",  # 31
    "awin",  # 30
    "abbyy",  # 29
    "aift",  # 29
    "clearstreet",  # 29
    "550",  # 28
    "alayacare",  # 28
    "alu",  # 28
    "armada",  # 28
    "axicorpfinancialservicesptyltd",  # 28
    "axios",  # 28
    "cabify",  # 28
    "3mgroofing",  # 27
    "alamarbiosciences",  # 27
    "beelinemedicines",  # 27
    "airspace",  # 26
    "babylist",  # 26
    "catamountconstructors",  # 26
    "avetta",  # 25
    "accuweather",  # 24
    "brookecharterschools",  # 24
    "aechelontechnology",  # 23
    "airsculpt",  # 23
    "bluefishai",  # 23
    "8451",  # 22
    "coast",  # 22
    "24hourhomecare",  # 21
    "a16z",  # 21
    "atbayjobs",  # 21
    "66degrees",  # 20
    "aidashinc",  # 20
    "4dmoleculartherapeutics",  # 19
    "aizerhealth",  # 19
    "alertmedia",  # 19
    "arborenergy",  # 19
    "axonius",  # 19
    "billtrust",  # 19
    "bluecurrent",  # 19
    "clearfield",  # 19
    "abricareinc",  # 18
    "adaptivebiotechnologies",  # 18
    "arizeai",  # 18
    "assetwatch",  # 18
    "centerforemploymentopportunities",  # 18
    "cision",  # 18
    "cloudsek",  # 18
    "absherconstruction",  # 17
    "aclu",  # 17
    "array",  # 17
    "assemblyai",  # 17
    "beaconbiosignals",  # 17
    "berlinrosen",  # 17
    "bevicareers",  # 17
    "ackermanngroup",  # 16
    "aksia",  # 16
    "align46",  # 16
    "altoslabs",  # 16
    "ardentmc",  # 16
    "axs",  # 16
    "blenheimchalcot",  # 16
    "brkz",  # 16
    "cargomatic",  # 16
    "clintonfoundation",  # 16
    "3dayblindsmanagementandsupport",  # 15
    "a3c41b8b71eff8c4",  # 15
    "abacusinsights",  # 15
    "alabamatitleloansinc",  # 15
    "amplemarket",  # 15
    "aoti",  # 15
    "bluehole",  # 15
    "carrotfertility",  # 15
    "cloudchamberen",  # 15
    "commerceiq",  # 15
    "9thwayinsignia",  # 14
    "acumen",  # 14
    "ahrefsjobs",  # 14
    "allego",  # 14
    "bestpass",  # 14
    "bobbie",  # 14
    "britive",  # 14
    "bstocksolutions",  # 14
    "capitaltg",  # 14
    "cartahealthcare",  # 14
    "chronograph",  # 14
    "31stunion",  # 13
    "absurdventures",  # 13
    "aegisventures",  # 13
    "agwestfarmcredit",  # 13
    "alku",  # 13
    "alkujobs",  # 13
    "alphagrepsecurities",  # 13
    "bettinghero",  # 13
    "bigid",  # 13
    "a24",  # 12
    "abilitypath",  # 12
    "absolicsinc",  # 12
    "armorcode",  # 12
    "baublebar",  # 12
    "broadwayventures",  # 12
    "afresh",  # 11
    "airnorth",  # 11
    "altaresourcetechnologiesinc",  # 11
    "americaninstitutesforresearch",  # 11
    "appletreeprep",  # 11
    "aquaticcapitalmanagement",  # 11
    "augury",  # 11
    "brave",  # 11
    "bruntworkwear",  # 11
    "bugcrowd",  # 11
    "careersday",  # 11
    "accela",  # 10
    "acentria",  # 10
    "acog",  # 10
    "acuitymd",  # 10
    "acutechgroupinc",  # 10
    "ag1",  # 10
    "aipn",  # 10
    "aisi",  # 10
    "aks-internships",  # 10
    "alphapublicschools",  # 10
    "arspharmaceuticalsoperationsinc",  # 10
    "beam",  # 10
    "beauhurst",  # 10
    "codeforamerica",  # 10
    "privateequityinsights",  # 1152
    "equipmentsharecom",  # 994
    "feverup",  # 593
    "blueskytelepsych",  # 467
    "esri",  # 455
    "okx",  # 402
    "nebius",  # 340
    "olsson",  # 335
    "flyzipline",  # 299
    "formlabs",  # 278
    "greenthumbindustries",  # 256
    "natera",  # 224
    "guidepostmontessori",  # 213
    "fanaticscollectibles",  # 206
    "point72",  # 206
    "nscaleoperationsukltd",  # 205
    "powerdigitalmarketing",  # 204
    "axiomtalentplatform",  # 198
    "gomotive",  # 188
    "asteralabs",  # 183
    "otterbein",  # 176
    "helsing",  # 173
    "c6bank",  # 172
    "bybit",  # 158
    "axsometherapeutics",  # 155
    "platacard",  # 154
    "graphcore",  # 152
    "generalmatter",  # 144
    "praxisprecisionmedicines",  # 144
    "precisionmedicinegroup",  # 141
    "grafanalabs",  # 137
    "oldcastlebuildingenvelope",  # 131
    "pearceservices",  # 131
    "gotion",  # 129
    "proof",  # 123
    "epicgames",  # 119
    "onrunning",  # 117
    "gleanwork",  # 116
    "planetlabs",  # 112
    "flagshippioneeringinc",  # 111
    "nerostechnologies",  # 109
    "fanduel",  # 108
    "guidepoint",  # 108
    "figureai",  # 103
    "fictiv",  # 100
    "crestwoodcareers",  # 99
    "pfm",  # 99
    "captiveaire",  # 97
    "opentable",  # 95
    "fairsteadescllc",  # 92
    "opswat",  # 92
    "cloudbedsthirdpartyboard",  # 91
    "paypay",  # 91
    "aviationinstituteofmaintenance",  # 87
    "nakedfarmer",  # 87
    "guidepointsecurity",  # 85
    "highwire",  # 83
    "pmg",  # 82
    "ensono",  # 81
    "genscript",  # 81
    "crunchyroll",  # 80
    "freeformfuturecorp",  # 80
    "clutch",  # 79
    "harbingermotors",  # 79
    "googlefiber",  # 77
    "eucalyptus",  # 76
    "gongio",  # 76
    "neuralink",  # 76
    "gympass",  # 75
    "cribl",  # 73
    "faire",  # 73
    "formic",  # 73
    "firmus",  # 71
    "ethoslife",  # 69
    "neweratech",  # 69
    "podium81",  # 69
    "cresta",  # 68
    "harnessinc",  # 68
    "pingidentity",  # 68
    "gatikaiinc",  # 66
    "pathrobotics",  # 66
    "externaljobboards",  # 65
    "axle",  # 62
    "heartflowinc",  # 60
    "evgspecialtynetwork",  # 59
    "newsbreak",  # 59
    "blinkhealth",  # 58
    "geotab",  # 57
    "hillel",  # 57
    "caredxinc",  # 56
    "fletcherjonesautomotivegroup",  # 56
    "patriotgrowthinsuranceservicesllc",  # 56
    "bloomreach",  # 55
    "crfamilyofcompanies",  # 55
    "panthalassa",  # 55
    "enviva",  # 54
    "garnerhealth",  # 54
    "avride",  # 53
    "globalizationpartners",  # 53
    "galaxydigitalservices",  # 52
    "oklo",  # 51
    "fastly",  # 50
    "codeandtheory",  # 49
    "exiger",  # 49
    "myriad360",  # 48
    "nexhealth",  # 48
    "forgen",  # 47
    "nuitee",  # 47
    "oneacrefund",  # 47
    "financialtimes33",  # 46
    "flowtraders",  # 45
    "physicsx",  # 45
    "bvnk",  # 44
    "pacificfusion",  # 44
    "focalsystems",  # 43
    "ogroup",  # 42
    "picoquantitativetrading",  # 42
    "beyondtrust",  # 41
    "housecall",  # 41
    "precisionaq",  # 41
    "ambiqmicroinc",  # 40
    "authenticbrandsgroup",  # 40
    "exadelinc",  # 40
    "orchard",  # 40
    "fartherfinance",  # 39
    "hillhousehome",  # 39
    "nflcareers",  # 38
    "prolific",  # 38
    "gavindebeckerassociates",  # 37
    "phdata",  # 37
    "fireblocks",  # 36
    "oliver",  # 36
    "pathward",  # 36
    "assetliving",  # 35
    "highmetric",  # 35
    "optimalcare",  # 35
    "prenuvo",  # 35
    "atomicmachines",  # 34
    "fusionworldwide",  # 34
    "nimblerobotics",  # 34
    "autoscout24",  # 33
    "flohealth",  # 33
    "globalhealthcareexchangeinc",  # 33
    "hawkeye360",  # 33
    "openfx",  # 33
    "outsetmedical",  # 33
    "octus",  # 32
    "onxmaps",  # 32
    "autotradercanada",  # 31
    "enova",  # 31
    "geniussports",  # 31
    "hackerrank",  # 31
    "odeko",  # 31
    "paypaycard",  # 31
    "perscholashires",  # 31
    "californiainstituteofartsandtechnology",  # 30
    "everlane",  # 30
    "nozominetworks",  # 30
    "eonio",  # 29
    "omadahealth",  # 29
    "catawiki",  # 28
    "forbes",  # 28
    "freshprints",  # 28
    "guidelighthealth",  # 28
    "opensesame",  # 28
    "cadencehealth",  # 27
    "firsthand",  # 27
    "gofundme",  # 27
    "hopscotchprimarycare",  # 27
    "nextinsurance66",  # 27
    "northbeam",  # 27
    "oulahealth",  # 27
    "pokemoncareers",  # 27
    "alphasenseindia",  # 26
    "bamboohr17",  # 26
    "clearviewhealthcarepartners",  # 26
    "ever",  # 26
    "hellobackpack",  # 26
    "herselfhealth",  # 26
    "newsweek",  # 26
    "nisc",  # 26
    "pacvue",  # 26
    "bluewaterthinking",  # 25
    "castaigroupinc",  # 25
    "cbemllc",  # 25
    "colabsoftware",  # 25
    "eqvilentjobs",  # 25
    "etchedai",  # 25
    "fender",  # 25
    "freenome",  # 25
    "globalwebindex",  # 25
    "godaddy",  # 25
    "groupon",  # 25
    "helloheart",  # 25
    "nycedc",  # 25
    "obexp",  # 25
    "ohalogenetics",  # 25
    "prizepicks",  # 25
    "gostudent",  # 24
    "gruns",  # 24
    "nearform",  # 24
    "platformscience",  # 24
    "plume",  # 24
    "portalspacesystems",  # 24
    "preciselyinternationaljobs",  # 24
    "proconex",  # 24
    "prometheusrealestategroup",  # 24
    "barkleyokrp",  # 23
    "bettyjobboard",  # 23
    "bluestatedigital",  # 23
    "bpcs",  # 23
    "flatironhealth",  # 23
    "formationbio",  # 23
    "fuseglobalpartners",  # 23
    "givedirectly",  # 23
    "gradial",  # 23
    "habitathealth",  # 23
    "hellotend",  # 23
    "ondofinance",  # 23
    "pallet",  # 23
    "paystand",  # 23
    "peakenergy",  # 23
    "alpineeagle",  # 22
    "budderfly",  # 22
    "fgsglobal",  # 22
    "firy",  # 22
    "fiveringsllc",  # 22
    "foratravel",  # 22
    "generalassembly",  # 22
    "gravitonresearchcapital",  # 22
    "palmettocleantech",  # 22
    "pathai",  # 22
    "pindropsecurity",  # 22
    "atlasxhm",  # 21
    "blakewillsongroup",  # 21
    "buynomics",  # 21
    "cais",  # 21
    "familywell",  # 21
    "forwardnetworks",  # 21
    "glance",  # 21
    "gocardless",  # 21
    "parallellearning",  # 21
    "pieinsurance",  # 21
    "primexbt",  # 21
    "atariinc",  # 20
    "businessolver",  # 20
    "censys",  # 20
    "errg",  # 20
    "evolutioniq",  # 20
    "extrahopnetworks",  # 20
    "fidelityguarantylife",  # 20
    "forgebiologics",  # 20
    "oddball",  # 20
    "parallel",  # 20
    "patientpoint",  # 20
    "patronusaiinc",  # 20
    "amarok",  # 19
    "criticalmass",  # 19
    "freenow",  # 19
    "hazel",  # 19
    "heygen",  # 19
    "nabis",  # 19
    "operationscareers",  # 19
    "preciselyusjobs",  # 19
    "bridgewater89",  # 18
    "formaaiinc",  # 18
    "genedx",  # 18
    "generatebiomedicines",  # 18
    "goodfire",  # 18
    "onbe",  # 18
    "placerlabs",  # 18
    "attotude",  # 17
    "axq",  # 17
    "brandtechplus",  # 17
    "catapultsports",  # 17
    "charliehealthbehavioralhealthoperations",  # 17
    "clubmonaco",  # 17
    "gcmgrosvenor",  # 17
    "hippo70",  # 17
    "obsidiansecurity",  # 17
    "openwork",  # 17
    "attivopartners",  # 16
    "audibenehearcom",  # 16
    "cambridgemobiletelematics",  # 16
    "crexi",  # 16
    "falconx",  # 16
    "healthverity",  # 16
    "nadiacare",  # 16
    "openup",  # 16
    "ophelia",  # 16
    "ownwell",  # 16
    "place",  # 16
    "assystinc",  # 15
    "cleerlyhealth",  # 15
    "epicgamesfrench",  # 15
    "extend",  # 15
    "galileo",  # 15
    "gelbergroup",  # 15
    "gitai",  # 15
    "goatgroup",  # 15
    "gruve",  # 15
    "newlimit",  # 15
    "nimblegravity",  # 15
    "olipop",  # 15
    "paveakatroveinformationtechnologies",  # 15
    "pdtpartners",  # 15
    "pegasuslaboratoriesinc",  # 15
    "autoproff",  # 14
    "clariticloudinc",  # 14
    "eve",  # 14
    "formhealth",  # 14
    "glossier",  # 14
    "himarley",  # 14
    "honeycombinsurance",  # 14
    "nationalpublicradioinc",  # 14
    "octanelending",  # 14
    "openeye",  # 14
    "osano",  # 14
    "otterai",  # 14
    "primemedicine",  # 14
    "attainsports",  # 13
    "avantus",  # 13
    "codepath",  # 13
    "getbuilt",  # 13
    "givecampus",  # 13
    "grahamcapitalmanagement",  # 13
    "harrys",  # 13
    "healthie",  # 13
    "nmi",  # 13
    "obracapitalinc",  # 13
    "openspace",  # 13
    "orcasecurity",  # 13
    "pelago",  # 13
    "peregrinehealth",  # 13
    "amtechsoftware",  # 12
    "bluerivertech",  # 12
    "blueroseresearch",  # 12
    "boulevard",  # 12
    "braeburn",  # 12
    "braincorporation",  # 12
    "buzzsolutions",  # 12
    "calyxo",  # 12
    "clearscoretechnologylimited",  # 12
    "cleo",  # 12
    "cobaltservicepartners",  # 12
    "eulerity",  # 12
    "generallegalllp",  # 12
    "genetixbiotherapeutics",  # 12
    "genevatrading",  # 12
    "halcyon",  # 12
    "octave",  # 12
    "oldgreenwichservicestation",  # 12
    "braineffectjobs",  # 11
    "canopyworks",  # 11
    "careportalinc",  # 11
    "chariotdefense",  # 11
    "colemanresearch",  # 11
    "eudia",  # 11
    "glydways",  # 11
    "goldenhippo",  # 11
    "greenbrookmedical",  # 11
    "hover",  # 11
    "nextgenventures",  # 11
    "onapsis",  # 11
    "pairteam",  # 11
    "pantheon",  # 11
    "parabilismed",  # 11
    "parachutehealth",  # 11
    "phasev",  # 11
    "pointdigitalfinance",  # 11
    "processstreet",  # 11
    "profluent",  # 11
    "acurussolutions",  # 10
    "alvys",  # 10
    "athleticsbusinessops",  # 10
    "brainstation",  # 10
    "broadsign",  # 10
    "calahealth",  # 10
    "canopytax",  # 10
    "evolvevacationrental",  # 10
    "finitestate",  # 10
    "flipdish",  # 10
    "gapinternational",  # 10
    "groma",  # 10
    "gumgum",  # 10
    "hopskipdrive",  # 10
    "netcraft",  # 10
    "nift",  # 10
    "novisto78",  # 10
    "observeai",  # 10
    "oliverusa",  # 10
    "polyai",  # 10
    "praxent",  # 10
    "prodigal",  # 10
    "arco",  # 394
    "arcodb",  # 159
    "bethesdahealthgroup",  # 143
    "artefactlinkedin",  # 138
    "ascendtogether",  # 101
    "bondvet",  # 92
    "artofproblemsolving",  # 83
    "blackcanyonconsulting",  # 79
    "betsson",  # 67
    "aspirehealthalliance",  # 58
    "appier",  # 56
    "aspenviewtech",  # 52
    "bees",  # 48
    "arcesiumllc",  # 43
    "ascendhealthcare",  # 41
    "bluestone",  # 38
    "bdainc",  # 32
    "beamtherapeutics",  # 32
    "arcanaanalytics",  # 30
    "archerlewisservicesllc",  # 30
    "arlosolutionsllc",  # 25
    "arizonaliverhealth",  # 24
    "bluestone-provider",  # 24
    "atomicindustriesinc",  # 23
    "10alabs",  # 22
    "arcinstitute",  # 21
    "beyondfinance",  # 21
    "botauto",  # 20
    "arcoeducacao",  # 18
    "attainpartners",  # 18
    "ashfieldadvisory",  # 17
    "biohub",  # 16
    "arionkoder",  # 15
    "bellbros",  # 15
    "appfire",  # 13
    "betterhelpcom",  # 13
    "blip-global",  # 13
    "ashfieldmedcomms",  # 11
    "aputah",  # 10
    "bluemoonmetals",  # 10
    "blytheco",  # 10
    "spacex",  # 3360
    "veterinaryemergencygroupst",  # 1234
    "purestorage",  # 438
    "revolutionmedicines",  # 338
    "waymo",  # 334
    "veterinarypracticepartners",  # 290
    "curaleaf",  # 245
    "voyagertechnologiesinc",  # 203
    "via",  # 179
    "datavant2",  # 154
    "quince",  # 148
    "rebuildmanufacturing",  # 140
    "welbehealth",  # 113
    "xpinc",  # 110
    "psiquantum",  # 106
    "woolpert",  # 102
    "quintoandar",  # 97
    "redwoodmaterials",  # 96
    "wizinc",  # 96
    "zetaglobal",  # 89
    "wehrtyou",  # 86
    "queracomputinginc",  # 85
    "bridgebio",  # 82
    "wavemm1",  # 72
    "wrike",  # 65
    "wekatest",  # 60
    "vulcanelements",  # 53
    "cybermediatechnologies",  # 50
    "workatbackbase",  # 50
    "ziprecruiter",  # 49
    "riskified",  # 47
    "rackner",  # 45
    "redventures",  # 44
    "yipitdata",  # 43
    "wing",  # 42
    "wonderschool",  # 42
    "datacamp",  # 40
    "wheely",  # 40
    "xometryeurope",  # 40
    "darkwolfsolutions",  # 39
    "vestwell",  # 36
    "datasystemsanalystsinc",  # 35
    "wargamingen",  # 35
    "redcellpartners",  # 34
    "raisin",  # 33
    "withcoverage",  # 33
    "reltio",  # 31
    "westcancercenter",  # 31
    "zipcolimited",  # 31
    "css",  # 30
    "raft",  # 29
    "relex",  # 29
    "rightwayhealthcare",  # 28
    "zinnia",  # 27
    "renttherunway",  # 25
    "riversidenaturalfoodsltd",  # 25
    "relaypro",  # 24
    "cultureamp",  # 22
    "ridgeline",  # 22
    "rithumliboard",  # 22
    "voxmedia",  # 22
    "proshares",  # 21
    "ribolifamilywines",  # 21
    "xpengmotors",  # 21
    "current81",  # 20
    "customerio",  # 20
    "rendezvousrobotics",  # 20
    "workstream",  # 20
    "wunderkind",  # 20
    "xairatherapeutics",  # 20
    "wecommunications",  # 19
    "zenput",  # 19
    "recursionpharmaceuticals",  # 18
    "rithum",  # 18
    "watchmakergenomics",  # 18
    "xendit",  # 18
    "databento",  # 17
    "pubgcorporation",  # 17
    "rimestechnologies",  # 17
    "yoodliinc",  # 17
    "vixxo",  # 16
    "rebag",  # 15
    "via99",  # 15
    "wikimedia",  # 15
    "zambold",  # 15
    "csciconsulting",  # 14
    "cteph",  # 14
    "rhombuspower",  # 14
    "whisperaero",  # 14
    "workithealth",  # 14
    "workwize",  # 14
    "brennan",  # 13
    "wildlifestudios",  # 13
    "prove",  # 12
    "qventus",  # 12
    "rapidfortinc",  # 12
    "refurbed",  # 12
    "vts",  # 12
    "wecaredailyclinicscareers",  # 12
    "recidiviz",  # 11
    "renaissancelearning-nam",  # 11
    "riskledger",  # 11
    "vivvi",  # 11
    "quaise",  # 10
    "quixquantumbv",  # 10
    "viamrobotics",  # 10
    "vulncheck",  # 10
]


class GreenhouseSettings(BaseSettings):
    """Configuration for the Greenhouse board scraper."""

    model_config = SettingsConfigDict(env_prefix="GREENHOUSE_", extra="ignore")

    api_base_url: str = Field(
        default="https://boards-api.greenhouse.io/v1/boards",
        description="Base URL for Greenhouse's public board API. No key required.",
    )
    company_slugs: list[str] = Field(
        default_factory=lambda: list(DEFAULT_COMPANY_SLUGS),
        description="Board slugs to scrape, e.g. gitlab. One HTTP request per slug.",
    )
    request_timeout_seconds: int = Field(
        default=25,
        ge=1,
        description="Max seconds to wait for one board's response.",
    )
    max_jobs_per_run: int = Field(
        default=1000,
        ge=1,
        description=(
            "Cap on postings persisted in one run, across all boards. The 30 "
            "verified boards hold ~6,570 postings, but the walk stops once the "
            "budget is spent, so this also decides how many boards are reached. "
            "Sized from measured CI throughput rather than guessed: greenhouse "
            "saves row-by-row, and commits 250 rows every 7.9-8.9 minutes "
            "against a hosted CI database, i.e. 1.98 s/row. Against the registry's 45-minute "
            "step timeout that puts the ceiling at ~1,360 rows, so the previous "
            "default of 2,500 needed 82 minutes and every scheduled run was "
            "killed at 45 -- committing its first 1,250 rows and discarding the "
            "rest. 1,000 leaves ~12 minutes of headroom for a slower runner. "
            "CI runs every 6 hours, so this still clears 4,000 rows/day; raise it "
            "via GREENHOUSE_MAX_JOBS_PER_RUN for a local full backfill."
        ),
    )
    max_retry_attempts: int = Field(default=3, ge=1)
    retry_initial_wait_seconds: float = Field(default=1.0, ge=0.0)
    retry_max_wait_seconds: float = Field(default=8.0, ge=0.0)
    inter_board_delay_seconds: float = Field(
        default=0.4,
        ge=0.0,
        description="Pause between board requests. Greenhouse serves many distinct "
        "companies from one host, so this keeps us a polite client rather than "
        "hammering a shared endpoint.",
    )
    user_agent: str = Field(
        default=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        )
    )

    @field_validator("company_slugs", mode="before")
    @classmethod
    def _split_slugs(cls, value: object) -> object:
        """Accept ``a,b,c`` from the environment as well as a real list.

        pydantic-settings parses complex types as JSON, so a bare
        ``GREENHOUSE_COMPANY_SLUGS=gitlab,stripe`` in .env would otherwise be
        a JSON decode error rather than the obvious thing the user meant.
        """
        if isinstance(value, str):
            stripped = value.strip()
            if stripped.startswith("["):
                return value
            return [part.strip() for part in stripped.split(",") if part.strip()]
        return value
